"""The two tests of the relay: who answered (reply timing) and the per-message lottery."""

import pytest

from tadaa.relay.attribution import ReplyTimer

from test_radio_sim import _ack, _call, _long, _tado_daemon, env, run_until  # noqa: F401  (fixture)

LAT = 0.0085   # reply end - message end, as measured on a valve


def _timer():
    out = []
    t = ReplyTimer(on_outcome=lambda peer, o: out.append((peer, o)))
    return t, out


def _learn(t, n=6, resp="3924"):
    for i in range(n):
        k = ("a9eb", resp, 200 + i)
        t.on_msg(k, 10.0 + i, resp)
        t.on_reply(k, 10.0 + i + LAT)


def test_latency_learned_from_uncopied_messages():
    t, out = _timer()
    assert t.latency("3924") is None
    _learn(t)
    assert t.latency("3924") == pytest.approx(LAT)
    assert t.latency_info()["3924"] == (8.5, 6)
    assert out == []


def test_reply_to_our_copy_is_saved_and_to_original_is_direct():
    t, out = _timer()
    _learn(t)
    k = ("a9eb", "3924", 1)
    t.on_msg(k, 100.0, "3924"); t.on_queued(k)
    t.on_copy(k, 100.006, 100.0145)
    t.on_reply(k, 100.0145 + LAT + 0.0005)            # answers our copy
    k2 = ("a9eb", "3924", 2)
    t.on_msg(k2, 200.0, "3924"); t.on_queued(k2)
    t.on_copy(k2, 200.020, 200.0285)
    t.on_reply(k2, 200.0 + LAT)                        # it had heard the bridge
    k3 = ("a9eb", "3924", 3)
    t.on_msg(k3, 300.0, "3924"); t.on_queued(k3)
    t.on_copy(k3, 300.020, 300.0285)
    t.on_reply(k3, 300.060)                            # neither
    # the first copy was on the air while a reply to the original would be
    assert out == [("3924", "overlap"), ("3924", "saved"), ("3924", "direct"), ("3924", "unclear")]


def test_reply_heard_before_copy_cancels_it_and_missing_reply_is_noack():
    t, out = _timer()
    _learn(t)
    k = ("a9eb", "3924", 1)
    t.on_msg(k, 100.0, "3924"); t.on_queued(k)
    assert t.on_reply(k, 100.0 + LAT) is True          # drop the queued copy
    k2 = ("a9eb", "3924", 2)
    t.on_msg(k2, 200.0, "3924"); t.on_queued(k2)
    t.on_copy(k2, 200.020, 200.0285)
    t.expire(201.0)
    assert out == [("3924", "cancel"), ("3924", "noack")]


def test_copy_on_air_when_the_device_answers_is_an_overlap():
    t, out = _timer()
    _learn(t)
    k = ("a9eb", "3924", 1)
    t.on_msg(k, 100.0, "3924"); t.on_queued(k)
    t.on_copy(k, 100.005, 100.013)                     # the reply would end at 100.0085
    assert out == [("3924", "overlap")]


def _msg(seq, dst, src):
    return _long(0x69, seq, dst, src, bytes(21))


def _prime(d):
    """Other valves first, so a9eb is clearly the bridge."""
    for v in ("fc83", "3930"):
        d.process_packet(_msg(1, v, "a9eb"), -80.0, crc_ok=True)
        d.process_packet(_ack(1, "a9eb", v), -80.0, crc_ok=True)


def test_daemon_drops_copy_when_the_reply_is_heard_first(env):
    clock, sim, drv = env
    d = _tado_daemon(drv)
    _prime(d)
    d._pending.clear()
    before = d.stats.counters["skipped_answered"]
    assert d.process_packet(_msg(7, "3924", "a9eb"), -80.0, crc_ok=True) == "queued"
    d.process_packet(_ack(7, "a9eb", "3924"), -80.0, crc_ok=True)   # before our copy left
    assert not any(p[2][0] == 0x69 for p in d._pending)
    assert d.stats.counters["skipped_answered"] == before + 1
    dev = next(x for x in d.stats.to_dict()["devices"] if x["addr"] == "3924")
    assert dev["at_cancel"] == 1


def test_daemon_times_the_reply_to_its_copy(env):
    clock, sim, drv = env
    d = _tado_daemon(drv)
    _prime(d)
    d._timer._lat["3924"] = __import__("collections").deque([LAT] * 6)
    d._pending.clear()
    d.process_packet(_msg(9, "3924", "a9eb"), -80.0, crc_ok=True)
    assert run_until(clock, d._send_due, lambda: not d._pending, limit_s=0.2)
    copy_end = d._timer._msgs[("a9eb", "3924", 9)].copy[1]
    clock.t = copy_end + LAT
    d.process_packet(_ack(9, "a9eb", "3924"), -80.0, crc_ok=True)
    dev = next(x for x in d.stats.to_dict()["devices"] if x["addr"] == "3924")
    assert dev["at_saved"] == 1
    assert dev["lat_ms"] == 8.5


class _Rng:
    def __init__(self, *vals):
        self.vals = list(vals)

    def random(self):
        return self.vals.pop(0)


def test_lottery_relays_some_conversations_and_counts_both_halves(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, lottery_test=True)
    d._rng = _Rng(0.9, 0.9, 0.1)    # fc83 and 3930 (priming) off, then 3924 on
    _prime(d)
    clock.sleep(20)
    d._pending.clear()
    assert d.process_packet(_msg(5, "3924", "a9eb"), -80.0, crc_ok=True) == "queued"
    d.process_packet(_ack(5, "a9eb", "3924"), -80.0, crc_ok=True)
    assert d.stats.counters["skipped_lottery"] == 4   # priming: 2 messages + 2 replies
    clock.sleep(20)
    d._rng = _Rng(0.9)
    assert d.process_packet(_msg(6, "3924", "a9eb"), -80.0, crc_ok=True) == "lottery_off"
    clock.sleep(1)
    # its repeat keeps the draw of its message, even after the conversation draw expired
    d._arms["3924"][1] -= 100
    assert d.process_packet(_long(0x69, 6, "3924", "a9eb", bytes(20) + b"\x01"), -80.0, crc_ok=True) == "lottery_off"
    clock.sleep(20)
    dev = next(x for x in d.stats.to_dict()["devices"] if x["addr"] == "3924")
    assert (dev["lt1_msgs"], dev["lt1_tx"], dev["lt1_ok"]) == (1, 1, 1)
    assert (dev["lt0_msgs"], dev["lt0_tx"], dev["lt0_ok"]) == (1, 2, 0)


def test_copy_unanswered_before_a_quick_repeat_is_noack():
    t, out = _timer()
    k = ("a9eb", "3924", 1)
    t.on_msg(k, 100.0, "3924"); t.on_queued(k); t.on_copy(k, 100.008, 100.016)
    t.on_msg(k, 100.05, "3924")
    assert out == [("3924", "noack")]


# ------------------------------------------------------------------ retries
MSG = bytes.fromhex("69ec632439853107c51b00eba9713107c51b00") + bytes(24)


def _try(d, sim, clock, count=248, msg=MSG):
    """One try of the bridge: calls, then the message. Returns (calls, copies) we sent."""
    a = len(sim.sent)
    d.process_packet(_call(count), -80.0, crc_ok=True)
    if d._burst is not None:
        run_until(clock, d._send_due, lambda: d._burst is None, limit_s=0.2)
    else:
        clock.sleep(0.08)
    b = len(sim.sent)
    clock.sleep(0.010)
    out = d.process_packet(msg, -80.0, crc_ok=True)
    if d._pending:
        run_until(clock, d._send_due, lambda: not d._pending, limit_s=0.2)
    return b - a, len(sim.sent) - b, out


def test_repeated_message_is_copied_after_its_burst(env):
    """It is identical to the first try: it must not be dropped as a duplicate."""
    clock, sim, drv = env
    d = _tado_daemon(drv, help_addrs=["3924"])
    assert _try(d, sim, clock)[1] == 1
    clock.sleep(2.9)
    calls, copies, _ = _try(d, sim, clock)      # same calls and message as before
    assert calls > 5 and copies == 1


def test_retry_only_stays_silent_until_the_bridge_repeats(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, help_addrs=["3924"], retry_only=True)
    assert _try(d, sim, clock) == (0, 0, "first_try")
    clock.sleep(2.9)
    calls, copies, _ = _try(d, sim, clock)
    assert calls > 5 and copies == 1
    reply = _ack(0x63, "a9eb", "3924")
    assert d.process_packet(reply, -80.0, crc_ok=True) == "queued"   # and its reply


def test_retry_only_ignores_answered_messages(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, help_addrs=["3924"], retry_only=True)
    _try(d, sim, clock)
    assert d.process_packet(_ack(0x63, "a9eb", "3924"), -80.0, crc_ok=True) == "first_try"
    clock.sleep(2.9)
    other = bytes([MSG[0], MSG[1], 0x64]) + MSG[3:]
    assert _try(d, sim, clock, msg=other) == (0, 0, "first_try")


def test_retry_only_lottery_counts_only_repeated_messages(env):
    clock, sim, drv = env
    d = _tado_daemon(drv, help_addrs=["3924"], retry_only=True, lottery_test=True)
    for v in ("3930", "fc83"):                       # so the bridge is known
        d.process_packet(_ack(1, "a9eb", v), -80.0, crc_ok=True)
    for draw, seq, sent in ((0.9, 0x63, 0), (0.1, 0x70, 1)):
        d._rng = type("R", (), {"random": lambda self, x=draw: x})()
        m = bytes([MSG[0], MSG[1], seq]) + MSG[3:]
        _try(d, sim, clock, msg=m)
        clock.sleep(2.9)
        calls, copies, _ = _try(d, sim, clock, msg=m)
        assert copies == sent and (calls > 0) == bool(sent)
        clock.sleep(30)
    _try(d, sim, clock, msg=bytes([MSG[0], MSG[1], 0x80]) + MSG[3:])   # not repeated
    d.stats._close_old(0, force=True)
    t = d.stats.devices["3924"].tests
    assert (t["lt1_msgs"], t["lt1_tx"], t["lt0_msgs"], t["lt0_tx"]) == (1, 2, 1, 2)
