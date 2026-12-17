"""tadaa-escucha logic with a fake radio: bursts on one frequency."""
import itertools

from tadaa.sniffer import escucha as esc


class FakeDriver:
    def __init__(self, burst_freq=868_300_000):
        self.freq = 0
        self.n = itertools.count()
        self.burst_freq = burst_freq
        self.regs = {}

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
        if self.freq == self.burst_freq and i % 500 < 20:
            return -60.0
        return -105.0 - (i % 3)


def test_watch_finds_bursts(monkeypatch):
    monkeypatch.setattr(esc.radio, "_wait_state", lambda *a, **k: None, raising=False)
    r = esc.watch(FakeDriver(), 868_300_000, 1.5)
    assert r["floor"] <= -104
    assert len(r["bursts"]) >= 1 and r["bursts"][0]["peak"] == -60.0


def test_hold_points_at_the_busy_frequency(monkeypatch):
    monkeypatch.setattr(esc.radio, "_wait_state", lambda *a, **k: None, raising=False)
    sweeps, h = esc.hold(FakeDriver(), 868_100_000, 868_500_000, 100_000, 1.0)
    best = max(h, key=lambda r: r["peak"])
    assert sweeps >= 1 and best["mhz"] == 868.3


