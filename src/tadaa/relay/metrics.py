"""Relay counters, per-device table and duty-cycle accounting."""

from __future__ import annotations

import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field

from tadaa.packets.ieee802154 import FrameType, MACFrame

MAX_DEVICES = 64
MAX_LINKS = 256
DUTY_WINDOW_S = 3600.0
FCS_WINDOW = 500
RECENT_FRAMES = 60       # raw frames kept for diagnosis (sent to the panel)
RECENT_MAX_BYTES = 128

COUNTER_NAMES = (
    "rx_packets",      # complete packets read from the radio
    "rx_invalid",      # not a parseable 802.15.4 frame
    "rx_fcs_bad",      # parseable but bad FCS (while the FCS is enforced)
    "rx_overflow",     # packets lost: RX FIFO overflow
    "rx_timeout",      # packets lost: did not finish arriving
    "rx_bad_length",   # packets lost: impossible length byte (noise)
    "duplicates",      # already relayed in the last 5 s
    "relayed",         # retransmitted
    "skipped_paused",
    "skipped_pan",
    "skipped_strong",
    "skipped_duty",
    "skipped_duty_calls",
    "skipped_other",
    "skipped_ab",      # A/B test: hour with relaying off
    "skipped_ack",
    "skipped_stale",   # queued too long waiting for a free channel
    "skipped_late_call",  # wake-up call heard too late to re-create its burst
    "bursts",          # wake-up bursts re-created
    "burst_frames",    # calls sent in those bursts (also counted in relayed)
    "burst_calls_merged",  # calls of a burst already being re-created
    "tx_errors",
    "recoveries",      # radio found outside RX and put back
    "reinits",         # radio fully re-initialised (silence watchdog)
    "errors",          # unexpected exceptions in the loop
)


def addr_str(addr: bytes | None) -> str | None:
    """MAC addresses are little-endian on air; show them big-endian in hex."""
    if addr is None:
        return None
    return int.from_bytes(addr, "little").to_bytes(len(addr), "big").hex()


@dataclass
class Device:
    addr: str
    first_seen: float
    last_seen: float = 0.0
    rx: int = 0            # frames sent by this device that the relay heard
    relayed: int = 0       # of those, retransmitted
    to_rx: int = 0         # frames addressed to it that the relay heard
    last_to: float = 0.0   # when one of those was last heard (wall time)
    msg_to: int = 0        # of those, real messages (longer than a wake-up call)
    msg_from: int = 0      # messages (not calls) sent by this device
    beacons: int = 0
    rssi_avg: float | None = None
    rssi_last: float | None = None
    lqi_last: int | None = None
    pan: str | None = None

    def to_dict(self) -> dict:
        return {
            "addr": self.addr,
            "first_seen": round(self.first_seen),
            "last_seen": round(self.last_seen),
            "rx": self.rx,
            "relayed": self.relayed,
            "to_rx": self.to_rx,
            "last_to": round(self.last_to),
            "msg_to": self.msg_to,
            "msg_from": self.msg_from,
            "beacons": self.beacons,
            "rssi_avg": None if self.rssi_avg is None else round(self.rssi_avg, 1),
            "rssi_last": self.rssi_last,
            "lqi_last": self.lqi_last,
            "pan": self.pan,
        }


@dataclass
class RelayStats:
    started_at: float = field(default_factory=lambda: time.time())
    counters: Counter = field(default_factory=Counter)
    last_rx_at: float | None = None
    last_relay_at: float | None = None
    last_rssi: float | None = None
    last_error: str | None = None
    last_error_at: float | None = None
    last_recovery: str | None = None
    last_tick_at: float = field(default_factory=lambda: time.time())
    radio_state: str = "init"
    chip: str | None = None
    radio_config: dict = field(default_factory=dict)
    devices: dict[str, Device] = field(default_factory=dict)
    links: dict[str, list[int]] = field(default_factory=dict)
    pans: Counter = field(default_factory=Counter)
    frame_types: Counter = field(default_factory=Counter)
    _air: deque = field(default_factory=deque, repr=False)   # (time, seconds)
    _fcs: deque = field(default_factory=lambda: deque(maxlen=FCS_WINDOW), repr=False)
    crc_kinds: Counter = field(default_factory=Counter)
    _recent: deque = field(default_factory=lambda: deque(maxlen=RECENT_FRAMES), repr=False)
    #: last valid long frames (the real messages, not the bridge's call bursts)
    _recent_long: deque = field(default_factory=lambda: deque(maxlen=150), repr=False)
    #: frequency offsets (Hz) of the last frames with a valid checksum
    _foff: deque = field(default_factory=lambda: deque(maxlen=200), repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # ------------------------------------------------------------ counters
    def inc(self, name: str, n: int = 1) -> None:
        with self._lock:
            self.counters[name] += n

    def error(self, text: str) -> None:
        with self._lock:
            self.counters["errors"] += 1
            self.last_error = text[:300]
            self.last_error_at = time.time()

    # ------------------------------------------------------------ FCS
    def note_fcs(self, ok: bool) -> None:
        with self._lock:
            self._fcs.append(ok)

    def note_raw(self, raw: bytes, rssi_dbm: float, kind: str | None, freq_off_hz: int = 0) -> None:
        """Every received frame, parseable or not: checksum kind + a short history for diagnosis."""
        with self._lock:
            self.crc_kinds[kind or "none"] += 1
            self._recent.append((round(time.time(), 4), round(rssi_dbm, 1), kind, len(raw), freq_off_hz,
                                 raw[:RECENT_MAX_BYTES].hex()))
            if kind and rssi_dbm > -100:
                self._foff.append(freq_off_hz)
            if kind and len(raw) > 12:
                self._recent_long.append((round(time.time(), 2), round(rssi_dbm, 1), raw[:40].hex()))

    def fcs_ratio(self) -> tuple[float | None, int]:
        with self._lock:
            n = len(self._fcs)
            return (sum(self._fcs) / n if n else None), n

    # ------------------------------------------------------------ duty cycle
    def add_airtime(self, seconds: float, now: float | None = None) -> None:
        with self._lock:
            self._air.append((now or time.monotonic(), seconds))

    def airtime_last_hour(self, now: float | None = None) -> float:
        now = now or time.monotonic()
        with self._lock:
            while self._air and self._air[0][0] < now - DUTY_WINDOW_S:
                self._air.popleft()
            return sum(s for _, s in self._air)

    # ------------------------------------------------------------ devices
    def track(self, frame: MACFrame, rssi: float, lqi: int, now: float) -> str | None:
        """Record a valid frame; return the source address (if any)."""
        src = addr_str(frame.src_addr)
        dst = addr_str(frame.dest_addr)
        pan = f"{frame.src_pan_id:04x}" if frame.src_pan_id is not None else (
            f"{frame.dest_pan_id:04x}" if frame.dest_pan_id is not None else None)
        msg = frame.raw is not None and len(frame.raw) > 12  # not a 12-byte wake-up call
        with self._lock:
            self.frame_types[frame.frame_type.name] += 1
            if pan:
                self.pans[pan] += 1
            if src and src != "ffff":
                d = self._device(src, now)
                d.rx += 1
                d.msg_from += msg
                d.last_seen = now
                d.rssi_last = round(rssi, 1)
                d.lqi_last = lqi
                d.rssi_avg = rssi if d.rssi_avg is None else d.rssi_avg * 0.9 + rssi * 0.1
                if pan:
                    d.pan = pan
                if frame.frame_type == FrameType.BEACON:
                    d.beacons += 1
            if dst and dst != "ffff":
                t = self._device(dst, now)
                t.to_rx += 1
                t.msg_to += msg
                t.last_to = now
            if src:
                key = f"{src}>{dst or 'ffff'}"
                if key not in self.links and len(self.links) >= MAX_LINKS:
                    self.links.pop(min(self.links, key=lambda k: self.links[k][0]))
                self.links.setdefault(key, [0, 0])[0] += 1
        return src

    def mark_relayed(self, frame: MACFrame) -> None:
        src = addr_str(frame.src_addr)
        dst = addr_str(frame.dest_addr)
        with self._lock:
            if src and src in self.devices:
                self.devices[src].relayed += 1
            key = f"{src}>{dst or 'ffff'}"
            if key in self.links:
                self.links[key][1] += 1

    def _device(self, addr: str, now: float) -> Device:
        d = self.devices.get(addr)
        if d is None:
            if len(self.devices) >= MAX_DEVICES:
                oldest = min(self.devices.values(), key=lambda x: x.last_seen)
                del self.devices[oldest.addr]
            d = self.devices[addr] = Device(addr=addr, first_seen=now)
        return d

    # ------------------------------------------------------------ export
    def to_dict(self) -> dict:
        now = time.time()
        air = self.airtime_last_hour()
        ratio, n = self.fcs_ratio()
        with self._lock:
            c = {k: self.counters.get(k, 0) for k in COUNTER_NAMES}
            uptime = now - self.started_at
            h, m, s = int(uptime // 3600), int(uptime % 3600 // 60), int(uptime % 60)
            return {
                "version": 2,
                "time": round(now),
                "started_at": round(self.started_at),
                "uptime": f"{h}h {m}m {s}s",
                "uptime_seconds": int(uptime),
                "counters": c,
                # Old field names, kept for anything that already reads them.
                "packets_relayed": c["relayed"],
                "packets_dropped": c["duplicates"],
                "errors": c["errors"],
                "last_packet_rssi": self.last_rssi,
                "last_rx_at": _r(self.last_rx_at),
                "last_relay_at": _r(self.last_relay_at),
                "last_tick_at": _r(self.last_tick_at),
                "last_error": self.last_error,
                "last_error_at": _r(self.last_error_at),
                "last_recovery": self.last_recovery,
                "radio_state": self.radio_state,
                "chip": self.chip,
                "radio_config": self.radio_config,
                "duty": {
                    "airtime_s_last_hour": round(air, 3),
                    "pct_last_hour": round(air / DUTY_WINDOW_S * 100, 3),
                },
                "fcs": {"valid_ratio": None if ratio is None else round(ratio, 3), "sample": n,
                        "kinds": dict(self.crc_kinds)},
                "recent_frames": [{"t": t, "rssi": r, "crc": k, "len": n, "foff": fo, "hex": h}
                                  for t, r, k, n, fo, h in self._recent],
                "recent_long": [{"t": t, "rssi": r, "hex": h} for t, r, h in self._recent_long],
                "freq_offset": ({"n": len(self._foff), "avg_hz": round(sum(self._foff) / len(self._foff)),
                                 "min_hz": min(self._foff), "max_hz": max(self._foff)} if self._foff else None),
                "pans": dict(self.pans.most_common(8)),
                "frame_types": dict(self.frame_types),
                "devices": [d.to_dict() for d in
                            sorted(self.devices.values(), key=lambda x: -x.last_seen)],
                "links": [{"src": k.split(">")[0], "dst": k.split(">")[1], "rx": v[0], "relayed": v[1]}
                          for k, v in sorted(self.links.items(), key=lambda kv: -kv[1][0])],
            }


def _r(t: float | None) -> int | None:
    return None if t is None else round(t)
