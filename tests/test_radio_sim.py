"""Radio-level tests against the time-accurate simulator (tests/sim.py)."""

import pytest

from tadaa.cc1101 import radio
from tadaa.cc1101.config import SCAN_CONFIGS
from tadaa.cc1101.driver import CC1101Driver
from tadaa.cc1101.registers import MarcState
from tadaa.packets.fcs import add_fcs, fcs_ok, crc16_kermit
from tadaa.relay import daemon as daemon_mod, dedup as dedup_mod, metrics as metrics_mod, stats as stats_mod
from tadaa.relay.daemon import RelayDaemon
from tadaa.relay.settings import RelaySettings

from sim import Clock, SimCC1101

# Most tests exercise the generic IEEE 802.15.4 path: use the upstream preset (16/16 sync).
CFG = next(c for c in SCAN_CONFIGS if c.name == "tado_primary_gfsk_38k4")
TADO_CFG = SCAN_CONFIGS[0]


def frame(seq=1, src=0x1001, dst=0x0000, pan=0x1A2B, payload=b"\x41\x60\x00\x00", ftype=1):
    fc = ftype | 0x40 | 0x0800 | 0x8000  # PAN compression, short dst, short src
    body = (fc.to_bytes(2, "little") + bytes([seq]) + pan.to_bytes(2, "little")
            + dst.to_bytes(2, "little") + src.to_bytes(2, "little") + payload)
    return add_fcs(body)


@pytest.fixture
def env(monkeypatch):
    clock = Clock()
    for mod in (radio, daemon_mod, dedup_mod, metrics_mod, stats_mod):
        monkeypatch.setattr(mod, "time", clock)
    monkeypatch.setattr(daemon_mod.random, "uniform", lambda a, b: a)
    sim = SimCC1101(clock=clock)
    drv = CC1101Driver(spi=sim)
    return clock, sim, drv


def run_until(clock, step, cond, limit_s=1.0):
    end = clock.t + limit_s
    while clock.t < end:
        step()
        if cond():
            return True
        clock.sleep(0.001)
    return False


# ------------------------------------------------------------------ FCS
def test_fcs_known_vector():
    # CRC-16/KERMIT check value for "123456789"
    assert crc16_kermit(b"123456789") == 0x2189


def test_fcs_detects_corruption():
    f = frame()
    assert fcs_ok(f)
    bad = bytearray(f)
    bad[5] ^= 0x01
    assert not fcs_ok(bytes(bad))


# ------------------------------------------------------------------ RX
def test_configure_leaves_chip_listening_and_staying_in_rx(env):
    clock, sim, drv = env
    radio.configure(drv, CFG)
    assert sim.state == MarcState.RX
    assert sim.regs[0x17] & 0x0C == 0x0C  # RXOFF_MODE = RX
    assert sim.regs[0x18] & 0x30 == 0x10  # FS_AUTOCAL on IDLE->RX/TX


def test_read_packet_waits_for_the_whole_packet(env):
    """The original code read the FIFO as soon as one byte arrived."""
    clock, sim, drv = env
    radio.configure(drv, CFG)
    f = frame(payload=bytes(range(30)))
    sim.send_on_air(f)
    got = []

    def step():
        p = radio.read_packet(drv)
        if p:
            got.append(p)

    assert run_until(clock, step, lambda: got)
    assert got[0].raw == f
    assert sim.state == MarcState.RX  # still listening afterwards


def test_read_packet_longer_than_fifo(env):
    clock, sim, drv = env
    radio.configure(drv, CFG)
    f = frame(payload=bytes(range(100)))
    assert len(f) > 64
    sim.send_on_air(f)
    got = []
    assert run_until(clock, lambda: got.append(radio.read_packet(drv)) if not got or got[-1] is None else None,
                     lambda: any(got))
    assert [p for p in got if p][0].raw == f


def test_bad_length_flushes_and_restarts(env):
    clock, sim, drv = env
    radio.configure(drv, CFG)
    sim.rx_fifo.extend([0xF0, 1, 2, 3])  # impossible length byte
    with pytest.raises(radio.RxError) as e:
        radio.read_packet(drv)
    assert e.value.kind == "bad_length"
    assert sim.state == MarcState.RX and not sim.rx_fifo


def test_ensure_rx_recovers_from_idle_and_underflow(env):
    clock, sim, drv = env
    radio.configure(drv, CFG)
    sim.state = MarcState.IDLE
    assert radio.ensure_rx(drv) == "IDLE"
    assert sim.state == MarcState.RX
    sim.state = MarcState.TXFIFO_UNDERFLOW
    assert radio.ensure_rx(drv) == "TXFIFO_UNDERFLOW"
    assert sim.state == MarcState.RX
    assert radio.ensure_rx(drv) is None


# ------------------------------------------------------------------ TX
def test_transmit_short_and_back_to_rx(env):
    clock, sim, drv = env
    radio.configure(drv, CFG)
    f = frame()
    radio.transmit(drv, f, baud=CFG.data_rate_baud)
    clock.sleep(0.01)
    drv.get_marcstate()
    assert sim.sent == [f]
    assert sim.state == MarcState.RX


def test_transmit_streams_frames_longer_than_fifo(env):
    clock, sim, drv = env
    radio.configure(drv, CFG)
    f = frame(payload=bytes(range(110)))
    radio.transmit(drv, f, baud=CFG.data_rate_baud)
    assert sim.sent == [f]


# ------------------------------------------------------------------ daemon end to end
def make_daemon(drv, **settings):
    d = RelayDaemon(drv, CFG, settings=RelaySettings(**settings))
    d.configure_radio()
    return d


def pump(clock, d, seconds):
    end = clock.t + seconds
    while clock.t < end:
        if not d._tick():
            clock.sleep(0.001)


def test_daemon_keeps_listening_after_a_duplicate(env):
    """The original relay went deaf after the first duplicate packet."""
    clock, sim, drv = env
    d = make_daemon(drv)
    a, b = frame(seq=1), frame(seq=2)
    t = clock.t
    sim.send_on_air(a, at=t + 0.001)
    sim.send_on_air(a, at=t + 0.050)   # retry with identical bytes
    sim.send_on_air(b, at=t + 0.100)
    pump(clock, d, 0.3)
    assert sim.sent == [a, b]
    c = d.stats.counters
    assert c["duplicates"] == 1 and c["relayed"] == 2


def test_daemon_does_not_relay_corrupted_frames_once_fcs_is_in_use(env):
    clock, sim, drv = env
    d = make_daemon(drv, fcs_mode="on")
    bad = bytearray(frame(seq=9))
    bad[-1] ^= 0xFF
    sim.send_on_air(bytes(bad))
    pump(clock, d, 0.1)
    assert sim.sent == []
    assert d.stats.counters["rx_fcs_bad"] == 1


def test_daemon_accepts_frames_with_chip_crc(env):
    """Tado's CC110L appends the chip CRC instead of an 802.15.4 FCS: CRC_OK counts as valid."""
    clock, sim, drv = env
    d = make_daemon(drv, fcs_mode="on")
    body = bytes.fromhex("25e5cdab3930820ef800803f")  # real Tado frame (chip CRC, no FCS)
    sim.send_on_air(body, crc_ok=True)
    pump(clock, d, 0.1)
    assert d.stats.counters["rx_fcs_bad"] == 0
    assert d.stats.crc_kinds["chip"] == 1
    assert len(sim.sent) == 1 and sim.sent[0] == body


def test_fcs_auto_mode_switches_on_with_fcs_traffic(env):
    clock, sim, drv = env
    d = make_daemon(drv, fcs_mode="auto")
    assert not d.fcs_enforced()
    for i in range(60):
        d.stats.note_fcs(True)
    assert d.fcs_enforced()


def test_daemon_paused_counts_but_does_not_send(env):
    clock, sim, drv = env
    d = make_daemon(drv, paused=True)
    sim.send_on_air(frame())
    pump(clock, d, 0.1)
    assert sim.sent == []
    assert d.stats.counters["skipped_paused"] == 1
    assert d.stats.to_dict()["devices"][0]["addr"] == "1001"


def test_daemon_pan_filter(env):
    clock, sim, drv = env
    d = make_daemon(drv, pan_ids=["1a2b"], isolate_foreign=False)
    sim.send_on_air(frame(seq=1, pan=0x9999))
    sim.send_on_air(frame(seq=2, pan=0x1A2B), at=clock.t + 0.05)
    pump(clock, d, 0.2)
    assert len(sim.sent) == 1
    assert d.stats.counters["skipped_pan"] == 1


def test_daemon_isolates_foreign_network(env):
    """Once the home PAN is learned, frames of another network are never relayed."""
    clock, sim, drv = env
    d = make_daemon(drv)
    d.stats.pans["1a2b"] = 60  # home network already heard
    sim.send_on_air(frame(seq=1, src=0x7D82, dst=0xAB0F, pan=0xCDB2))
    sim.send_on_air(frame(seq=2), at=clock.t + 0.05)
    pump(clock, d, 0.2)
    assert len(sim.sent) == 1
    assert d.stats.counters["skipped_foreign"] == 1
    devs = {x["addr"]: x for x in d.stats.to_dict()["devices"]}
    assert devs["7d82"]["pan"] == "cdb2" and devs["ab0f"]["pan"] == "cdb2"
    assert d.stats.to_dict()["home_pans"] == ["1a2b"]


def test_daemon_foreign_not_isolated_before_learning(env):
    """With too little traffic heard there is no home network yet: relay all."""
    clock, sim, drv = env
    d = make_daemon(drv)
    sim.send_on_air(frame(seq=1, pan=0xCDB2))
    pump(clock, d, 0.1)
    assert len(sim.sent) == 1
    assert d.stats.counters["skipped_foreign"] == 0


def test_daemon_isolation_off(env):
    clock, sim, drv = env
    d = make_daemon(drv, isolate_foreign=False)
    d.stats.pans["1a2b"] = 60
    sim.send_on_air(frame(seq=1, pan=0xCDB2))
    pump(clock, d, 0.1)
    assert len(sim.sent) == 1


def test_daemon_duty_cycle_limit(env):
    clock, sim, drv = env
    d = make_daemon(drv, duty_limit_pct=0.05)  # 1.8 s per hour
    d.stats.add_airtime(1.8)
    sim.send_on_air(frame())
    pump(clock, d, 0.1)
    assert sim.sent == []
    assert d.stats.counters["skipped_duty"] == 1


def test_daemon_recovers_radio_stuck_in_idle(env):
    clock, sim, drv = env
    d = make_daemon(drv)
    sim.state = MarcState.IDLE
    d._check_state()
    assert sim.state == MarcState.RX
    assert d.stats.counters["recoveries"] == 1


def test_daemon_reinitialises_after_long_silence(env):
    clock, sim, drv = env
    d = make_daemon(drv, no_rx_reinit_s=60)
    clock.sleep(61)
    d._check_silence()
    assert d.stats.counters["reinits"] == 1


def test_daemon_refuses_to_start_without_chip(env):
    clock, sim, drv = env
    sim.present = False
    d = RelayDaemon(drv, CFG)
    with pytest.raises(RuntimeError, match="No CC1101"):
        d.configure_radio()


def test_daemon_waits_for_channel_to_be_free_before_sending(env):
    clock, sim, drv = env
    d = make_daemon(drv)
    a = frame(seq=1)
    b = frame(seq=2, payload=bytes(40))
    t = clock.t
    sim.send_on_air(a, at=t)
    # b starts right after a, before the 5 ms jitter expires
    sim.send_on_air(b, at=t + (6 + 1 + len(a)) * 8 / 38400 + 0.0005)
    pump(clock, d, 0.3)
    assert a in sim.sent and b in sim.sent


def test_parse_tado_real_frame():
    from tadaa.packets.tado import parse_tado
    from tadaa.relay.metrics import addr_str
    f = parse_tado(bytes.fromhex("25e5cdab3930820ef800803f"))
    assert f.sequence_number == 0xE5 and f.dest_pan_id == 0xABCD
    assert addr_str(f.dest_addr) == "3930" and addr_str(f.src_addr) == "820e"


def test_parse_tado_long_frame_uses_the_same_short_address():
    from tadaa.packets.tado import parse_tado, long_address
    from tadaa.relay.metrics import addr_str
    raw = bytes.fromhex("42eeaf3039853107c51b00eba9713107c51b00040daca2350c803f68f0")
    f = parse_tado(raw)
    assert addr_str(f.dest_addr) == "3930" and addr_str(f.src_addr) == "a9eb"
    assert long_address(raw, "dst") == "00:1b:c5:07:31:85:39:30"


def test_noise_creates_no_devices(env):
    clock, sim, drv = env
    d = make_daemon(drv)  # default fcs_mode "on"
    sim.send_on_air(bytes.fromhex("b451b209f813ad639358a88878d59bb1"))  # random bytes, no CRC
    pump(clock, d, 0.1)
    assert d.stats.devices == {} and sim.sent == []


def test_tado_config_ignores_lucky_802154_fcs(env):
    """With the Tado config only the chip CRC counts, even if a corrupted frame's last bytes match an FCS."""
    clock, sim, drv = env
    d = RelayDaemon(drv, TADO_CFG, settings=RelaySettings(fcs_mode="on"))
    d.configure_radio()
    sim.send_on_air(bytes(frame(seq=3)))  # valid 802.15.4 FCS, no chip CRC
    pump(clock, d, 0.1)
    assert d.stats.crc_kinds["802154"] == 0 and sim.sent == [] and d.stats.devices == {}


def test_parse_tado_unknown_long_layout_has_no_addresses():
    from tadaa.packets.tado import parse_tado
    f = parse_tado(bytes.fromhex("69ec0d04001bc5073171aabbccddeeff00112233445566"))
    assert f.src_addr is None and f.dest_addr is None


def _tado_daemon(drv, **settings):
    d = RelayDaemon(drv, TADO_CFG, settings=RelaySettings(**settings))
    d.configure_radio()
    return d


def test_calls_use_only_part_of_the_duty_budget(env):
    """Over half the budget, short calls are dropped but long messages still go out."""
    clock, sim, drv = env
    d = _tado_daemon(drv)
    d.stats.add_airtime(0.6 * 0.9 / 100 * 3600)   # 60 % of the budget already used
    call = bytes.fromhex("25e5cdab3930820ef800803f")
    msg = bytes.fromhex("42eeaf3039853107c51b00eba9713107c51b00040daca2350c803f")
    assert d.process_packet(call, -80.0, crc_ok=True) == "duty"
    assert d.process_packet(msg, -80.0, crc_ok=True) == "queued"
    assert d.stats.counters["skipped_duty_calls"] == 1


def test_duty_unlimited_setting(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, duty_unlimited=True)
    d.stats.add_airtime(3600)  # far over any limit
    assert d.process_packet(bytes.fromhex("25e5cdab3930820ef800803f"), -80.0, crc_ok=True) == "queued"


def test_help_only_selected_devices(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, help_addrs=["3924"])
    to_helped = bytes.fromhex("25e5cdab3924820ef800803f")
    to_other = bytes.fromhex("25e6cdab3930820ef800803f")
    broadcast = bytes.fromhex("25e7cdabffff820ef800803f")
    reply = bytes.fromhex("42eeafeba9713107c51b002439853107c51b00040daca2350c803f")  # 3924 -> a9eb
    assert d.process_packet(to_helped, -80.0, crc_ok=True) == "queued"
    assert d.process_packet(to_other, -80.0, crc_ok=True) == "other"
    assert d.process_packet(broadcast, -80.0, crc_ok=True) == "queued"
    assert d.process_packet(reply, -80.0, crc_ok=True) == "queued"


def _call(count, seq=0x64, dst="3924"):
    return bytes.fromhex(f"25{seq:02x}cdab{dst}820e") + count.to_bytes(2, "little") + b"\x80\x3f"


def test_wake_up_burst_is_recreated_with_fresh_countdowns(env):
    """One call starts our own burst; every copy points at our copy of the message."""
    clock, sim, drv = env
    d = _tado_daemon(drv, help_addrs=["3924"])
    unit = 16 / 50_000
    t0 = clock.monotonic()
    assert d.process_packet(_call(248), -80.0, crc_ok=True) == "queued"
    msg_at = t0 + 248 * unit + daemon_mod.CALL_TO_MSG_S
    # more calls of the same burst are not echoed one by one
    assert d.process_packet(_call(235), -80.0, crc_ok=True) == "burst"
    run_until(clock, d._send_due, lambda: d._burst is None, limit_s=0.2)
    counts = [int.from_bytes(f[8:10], "little") for f in sim.sent]
    assert len(counts) >= 10, counts                      # back-to-back, no holes
    assert counts == sorted(counts, reverse=True) and len(set(counts)) == len(counts)
    assert all(f[:8] == _call(0)[:8] for f in sim.sent)  # same call, only the count changes
    assert clock.monotonic() <= msg_at                    # listening again for the message
    # the last copy (it ended just now) wakes the valve just before our copy of the message
    copy_at = msg_at + radio.airtime_s(43, 50_000) + d.JITTER_MIN_S
    wake = clock.monotonic() + counts[-1] * unit
    assert copy_at - daemon_mod.WAKE_MARGIN_S - 0.002 < wake < copy_at
    assert d.stats.counters["bursts"] == 1 and d.stats.counters["burst_frames"] == len(counts)


def test_message_after_a_burst_goes_out_without_extra_delay(env, monkeypatch):
    clock, sim, drv = env
    monkeypatch.setattr(daemon_mod.random, "uniform", lambda a, b: b)
    d = _tado_daemon(drv, help_addrs=["3924"])
    d.process_packet(_call(24), -80.0, crc_ok=True)
    run_until(clock, d._send_due, lambda: d._burst is None, limit_s=0.05)
    clock.sleep(0.010)
    msg = bytes.fromhex("69ec632439853107c51b00eba9713107c51b00") + bytes(24)
    assert d.process_packet(msg, -80.0, crc_ok=True) == "queued"
    assert d._pending[-1][0] - d._pending[-1][1] == pytest.approx(d.JITTER_MIN_S)


def test_late_call_is_not_echoed_over_the_message(env):
    clock, sim, drv = env
    d = _tado_daemon(drv)
    d.process_packet(_call(0), -80.0, crc_ok=True)
    run_until(clock, d._send_due, lambda: d._burst is None, limit_s=0.05)
    assert sim.sent == [] and d.stats.counters["skipped_late_call"] == 1


def test_bursts_can_be_echoed_as_before(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, regen_bursts=False)
    assert d.process_packet(_call(248), -80.0, crc_ok=True) == "queued"
    run_until(clock, d._send_due, lambda: bool(sim.sent))
    assert sim.sent == [_call(248)]


def test_ab_test_relays_only_in_even_hours(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, ab_test=True, regen_bursts=False)
    while int(clock.time() // 3600) % 2:
        clock.sleep(600)
    assert d.process_packet(_call(248, seq=1), -80.0, crc_ok=True) == "queued"
    clock.sleep(3600)
    assert d.process_packet(_call(248, seq=2), -80.0, crc_ok=True) == "ab_off"
    assert d.stats.counters["skipped_ab"] == 1


def test_messages_are_counted_apart_from_calls(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, paused=True)
    d.process_packet(_call(248), -80.0, crc_ok=True)
    d.process_packet(bytes.fromhex("69ec632439853107c51b00eba9713107c51b00") + bytes(24), -80.0, crc_ok=True)
    d.process_packet(bytes.fromhex("42eeafeba9713107c51b002439853107c51b00040daca2350c803f"), -80.0, crc_ok=True)
    v = d.stats.devices["3924"]
    assert (v.to_rx, v.msg_to, v.msg_from) == (2, 1, 1)


def _long(ctl, seq, dst, src, payload):
    """A long Tado frame; addresses as short hex, sent as 8-byte little-endian."""
    lo = lambda a: bytes.fromhex(a)[::-1] + bytes.fromhex("713107c51b00")  # noqa: E731
    return bytes([ctl, 0xEC if ctl == 0x69 else 0xEE, seq]) + lo(dst) + lo(src) + payload


def _ack(seq, dst, src, q=0xB0):
    return _long(0x42, seq, dst, src, bytes([0x04, 0x0D, q, 0x00, 0x35, 0x0C, 0x80, 0x3F, 0, 0]))


def test_exchanges_count_repeats_and_replies(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, paused=True)
    msg = lambda seq, dst, src: _long(0x69, seq, dst, src, bytes(21))  # noqa: E731
    # other valves, so a9eb is clearly the bridge
    for v in ("fc83", "3930"):
        d.process_packet(msg(1, v, "a9eb"), -80.0, crc_ok=True)
        d.process_packet(_ack(1, "a9eb", v), -80.0, crc_ok=True)
    # 3924: first message answered at once; second one repeated twice and never answered
    d.process_packet(msg(5, "3924", "a9eb"), -80.0, crc_ok=True)
    d.process_packet(_ack(5, "a9eb", "3924", q=0xC3), -80.0, crc_ok=True)
    d.process_packet(msg(6, "3924", "a9eb"), -80.0, crc_ok=True)
    clock.sleep(1)
    d.process_packet(msg(6, "3924", "a9eb"), -80.0, crc_ok=True)
    # 3924 talks first: the bridge answers
    d.process_packet(msg(0x40, "a9eb", "3924"), -80.0, crc_ok=True)
    d.process_packet(_ack(0x40, "3924", "a9eb"), -80.0, crc_ok=True)
    clock.sleep(20)
    v = d.stats.to_dict()["devices"]
    v = next(x for x in v if x["addr"] == "3924")
    assert (v["dn_msgs"], v["dn_tx"], v["dn_ok"]) == (2, 3, 1)
    assert (v["up_msgs"], v["up_tx"], v["up_ok"]) == (1, 1, 1)
    assert v["ack_q_last"] == 0xC3


def test_parse_tado_encrypted_message_with_short_source():
    from tadaa.packets.tado import parse_tado
    from tadaa.relay.metrics import addr_str
    f = parse_tado(bytes.fromhex("69ec5a60f5493107c51b00eba9713107d06a3594a841dce200153fddc82c837d086783b44bc6e871"))
    assert (addr_str(f.src_addr), addr_str(f.dest_addr), len(f.payload)) == ("a9eb", "f560", 24)


def test_real_exchanges_are_counted():
    from tadaa.packets.tado import parse_tado
    from tadaa.relay.metrics import RelayStats
    frames = [(0, "69ec589b39853107c51b00eba97131073896617e1e787f57bfe1dd04d8685a869536877bc4df5575"),
              (0, "42ee58eba9713107c51b009b39853107c51b00040d9400350c803f4f53"),
              (3, "69ec5a60f5493107c51b00eba9713107d06a3594a841dce200153fddc82c837d086783b44bc6e871"),
              (3, "42ee5aeba9713107c51b0060f5493107c51b00040dad00350c803f062f"),
              (4, "69ec5c7d0f723107c51b00eba97131071c69d0dd4bced759b4f31942d9e32d9146300e08ec7aae98"),
              (7, "69ec5c7d0f723107c51b00eba97131071c69d0dd48ced759b4f31942d9e32d9146300e08ec7aae98"),
              (7, "42ee5ceba9713107c51b007d0f723107c51b00040db000350c803fa483"),
              (60, "69ec5d7d0f723107c51b00eba9713107241463d0d7855e099e523539a2eb8c22fad7448c7340f22a")]
    st = RelayStats()
    for t, h in frames:
        st.track(parse_tado(bytes.fromhex(h)), -80, 0, 1000 + t)
    d = st.devices
    assert (d["399b"].dn_msgs, d["399b"].dn_ok) == (1, 1)
    assert (d["f560"].dn_msgs, d["f560"].dn_ok) == (1, 1)
    assert (d["0f7d"].dn_msgs, d["0f7d"].dn_tx, d["0f7d"].dn_ok) == (1, 2, 1)   # repeated once, then answered
