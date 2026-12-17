"""Listen for radio energy, independent of sync word or data rate.

Two measurements, both only with the RSSI register:

* hold:  sweeps a band over and over for some minutes and keeps, per
  frequency, the strongest level seen and how often it rose well above the
  noise ("max hold"). Shows WHERE something transmits.
* watch: stays on one frequency and logs every burst above the noise with its
  duration and peak. Shows WHETHER and HOW OFTEN something transmits there,
  and the burst length hints at the data rate.
"""

from __future__ import annotations

import statistics
import time

from tadaa.cc1101 import radio
from tadaa.cc1101.config import RadioConfig
from tadaa.cc1101.registers import ConfigReg, MOD_GFSK

# A sync word that noise will rarely match, 30/32 bits, so the chip stays in RX
# measuring RSSI instead of filling its FIFO with false packets.
_QUIET_SYNC = 0x0000


def _setup(driver, freq_hz: int) -> None:
    cfg = RadioConfig(name="escucha", frequency_hz=freq_hz, data_rate_baud=38_400,
                      modulation=MOD_GFSK, deviation_hz=20_000, sync_word=_QUIET_SYNC,
                      bandwidth_khz=100.0)
    radio.configure(driver, cfg)
    driver.write_register(ConfigReg.MDMCFG2, MOD_GFSK | 0x03)  # 30/32 sync bits
    radio.restart_rx(driver)


def _tune(driver, freq_hz: int) -> None:
    driver.set_idle()
    driver.set_frequency_hz(freq_hz)
    radio.restart_rx(driver)  # SIDLE->SRX recalibrates (FS_AUTOCAL)


def hold(driver, start_hz: int, end_hz: int, step_hz: int, seconds: float, margin_db: float = 12.0):
    freqs = list(range(start_hz, end_hz + 1, step_hz))
    _setup(driver, freqs[0])
    peak = {f: -200.0 for f in freqs}
    hits = {f: 0 for f in freqs}
    levels = {f: [] for f in freqs}
    sweeps = 0
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        for f in freqs:
            _tune(driver, f)
            time.sleep(0.0012)
            for _ in range(4):
                v = driver.get_rssi()
                levels[f].append(v)
                peak[f] = max(peak[f], v)
        sweeps += 1
    out = []
    for f in freqs:
        floor = statistics.median(levels[f])
        n = sum(1 for v in levels[f] if v > floor + margin_db)
        out.append({"mhz": round(f / 1e6, 3), "floor": round(floor, 1), "peak": round(peak[f], 1),
                    "hits": n})
    return sweeps, out


def watch(driver, freq_hz: int, seconds: float, margin_db: float = 12.0):
    _setup(driver, freq_hz)
    # Noise floor from the first second.
    sample = []
    t_end = time.monotonic() + 1.0
    while time.monotonic() < t_end:
        sample.append(driver.get_rssi())
    floor = statistics.median(sample)
    thr = floor + margin_db
    bursts = []
    cur = None
    reads = 0
    t0 = time.monotonic()
    last_check = t0
    deadline = t0 + seconds
    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        v = driver.get_rssi()
        reads += 1
        if v > thr:
            if cur is None:
                cur = {"t": round(now - t0, 3), "start": now, "peak": v}
            cur["peak"] = max(cur["peak"], v)
            cur["end"] = now
        elif cur is not None and now - cur["end"] > 0.002:
            cur["ms"] = round((cur["end"] - cur["start"]) * 1000, 1)
            cur["peak"] = round(cur["peak"], 1)
            del cur["start"], cur["end"]
            bursts.append(cur)
            cur = None
        if now - last_check > 0.2:
            radio.ensure_rx(driver)
            last_check = now
    return {"mhz": round(freq_hz / 1e6, 3), "floor": round(floor, 1), "threshold": round(thr, 1),
            "reads_per_s": round(reads / seconds), "bursts": bursts}


def probar(driver, freqs, rates, syncs, seconds_each: float, bandwidth_khz: float = 200.0):
    """Try radio settings and count frames whose checksum is valid.

    A valid chip CRC (CRC_OK) or 802.15.4 FCS cannot come from noise, so the
    combination that yields them is the one Tado really uses.
    """
    from tadaa.packets.fcs import crc_kind

    results = []
    for f in freqs:
        for baud, dev in rates:
            for sync in syncs:
                cfg = RadioConfig(name="probar", frequency_hz=f, data_rate_baud=baud,
                                  modulation=MOD_GFSK, deviation_hz=dev, sync_word=sync,
                                  bandwidth_khz=bandwidth_khz)
                radio.configure(driver, cfg)
                n = good = 0
                kinds: dict[str, int] = {}
                samples = []
                deadline = time.monotonic() + seconds_each
                while time.monotonic() < deadline:
                    try:
                        pkt = radio.read_packet(driver)
                    except radio.RxError:
                        continue
                    if pkt is None:
                        time.sleep(0.0005)
                        continue
                    n += 1
                    kind = "chip" if pkt.crc_ok else crc_kind(pkt.raw)
                    if kind:
                        good += 1
                        kinds[kind] = kinds.get(kind, 0) + 1
                        if len(samples) < 4:
                            samples.append({"rssi": round(pkt.rssi_dbm, 1), "hex": pkt.raw[:48].hex()})
                results.append({"mhz": round(f / 1e6, 4), "baud": baud, "dev": dev, "sync": f"{sync:04X}",
                                "pkts": n, "valid": good, "kinds": kinds, "samples": samples})
                print(f"  {f / 1e6:.4f} MHz {baud:>6} bd sync {sync:04X}: {n:>4} paquetes, {good:>3} validos", flush=True)
    return results


def afinar(driver, base: RadioConfig, devs, bws, rounds: int, seconds_each: float):
    """Fine-tune deviation and bandwidth around a known-good config.

    Traffic comes in bursts, so the combinations are visited in several short
    rounds and their counts added up. Score: share of frames received above
    -95 dBm whose chip CRC is valid (bit errors are what we want to reduce).
    """
    from dataclasses import replace

    combos = [(dv, bw) for dv in devs for bw in bws]
    acc = {c: {"strong": 0, "valid": 0, "long_valid": 0} for c in combos}
    for _ in range(rounds):
        for dv, bw in combos:
            radio.configure(driver, replace(base, deviation_hz=dv, bandwidth_khz=bw))
            a = acc[(dv, bw)]
            deadline = time.monotonic() + seconds_each
            while time.monotonic() < deadline:
                try:
                    pkt = radio.read_packet(driver)
                except radio.RxError:
                    continue
                if pkt is None:
                    time.sleep(0.0005)
                    continue
                if pkt.rssi_dbm < -95:
                    continue
                a["strong"] += 1
                if pkt.crc_ok:
                    a["valid"] += 1
                    if len(pkt.raw) > 12:
                        a["long_valid"] += 1
    out = []
    for (dv, bw), a in acc.items():
        pct = round(100 * a["valid"] / a["strong"], 1) if a["strong"] else None
        out.append({"dev": dv, "bw": bw, **a, "pct": pct})
        print(f"  desviacion {dv / 1000:>4.0f} kHz  ancho {bw:>5.0f} kHz: {a['valid']:>4} validos de {a['strong']:>4}"
              f" ({pct if pct is not None else '-'} %), largos {a['long_valid']}", flush=True)
    return out
