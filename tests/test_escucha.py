"""tadaa-escucha logic with a fake radio: bursts on one frequency."""
import itertools
import time

from tadaa.sniffer import escucha as esc


class FakeDriver:
    def __init__(self, burst_freq=868_300_000, hold_mode=False):
        self.hold_mode = hold_mode
        self.freq = 0
        self.n = itertools.count()
        self.burst_freq = burst_freq
        self.regs = {}
        self.t0 = time.monotonic()

    # what radio.configure / restart_rx / ensure_rx touch
    def reset(self): pass
    def write_register(self, a, v): self.regs[a] = v
    def read_register(self, a): return self.regs.get(a, 0)
    def write_patable(self, b): pass
    def strobe(self, s): pass
    def read_status_register(self, a): return 0x0D  # MARCSTATE RX
    def read_status_stable(self, a): return 0x0D
    def set_idle(self): pass
    def get_marcstate(self): return 0x0D
    def set_frequency_hz(self, f): self.freq = f

    def get_rssi(self):
        i = next(self.n)
        # bursts by wall time (not read count), so the test does not depend on CPU speed:
        # 50 ms on every 250 ms, never in the first 1.2 s where watch() measures the floor
        t = time.monotonic() - self.t0
        if self.freq == self.burst_freq and (t > 1.2 or self.hold_mode) and t % 0.25 < 0.05:
            return -60.0
        return -105.0 - (i % 3)


def test_watch_finds_bursts(monkeypatch):
    monkeypatch.setattr(esc.radio, "_wait_state", lambda *a, **k: None, raising=False)
    r = esc.watch(FakeDriver(), 868_300_000, 2.0)
    assert r["floor"] <= -104
    assert len(r["bursts"]) >= 1 and r["bursts"][0]["peak"] == -60.0


def test_hold_points_at_the_busy_frequency(monkeypatch):
    monkeypatch.setattr(esc.radio, "_wait_state", lambda *a, **k: None, raising=False)
    sweeps, h = esc.hold(FakeDriver(hold_mode=True), 868_100_000, 868_500_000, 100_000, 1.0)
    best = max(h, key=lambda r: r["peak"])
    assert sweeps >= 1 and best["mhz"] == 868.3




def test_afinar_visits_every_combination(monkeypatch):
    from tadaa.cc1101.config import SCAN_CONFIGS
    monkeypatch.setattr(esc.radio, "_wait_state", lambda *a, **k: None, raising=False)
    seen = []
    monkeypatch.setattr(esc.radio, "configure", lambda drv, cfg, **k: seen.append((cfg.deviation_hz, cfg.bandwidth_khz)))
    monkeypatch.setattr(esc.radio, "read_packet", lambda drv: None)
    res = esc.afinar(FakeDriver(), SCAN_CONFIGS[0], [19_000, 25_000], [162.0, 203.0], rounds=2, seconds_each=0.01)
    assert len(res) == 4 and len(seen) == 8
    assert all(r["pct"] is None for r in res)
