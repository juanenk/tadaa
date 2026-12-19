"""Relay daemon: receives packets via CC1101, filters, deduplicates and retransmits."""

from __future__ import annotations

import logging
import random
import time
from collections import deque

from tadaa.cc1101 import radio
from tadaa.cc1101.config import RadioConfig, SCAN_CONFIGS
from tadaa.cc1101.driver import CC1101Driver
from tadaa.cc1101.registers import StatusReg
from tadaa.packets.fcs import crc_kind
from tadaa.packets.tado import parse_tado
from tadaa.packets.ieee802154 import FrameType, MACFrame, parse_mac_frame
from tadaa.relay.attribution import ReplyTimer
from tadaa.relay.dedup import DeduplicationBuffer
from tadaa.relay.metrics import DUTY_WINDOW_S, TADO_ACK, TADO_MSG, RelayStats, addr_str
from tadaa.relay.settings import RelaySettings
from tadaa.relay import systemd

log = logging.getLogger(__name__)

__all__ = ["RelayDaemon", "RelayStats"]


#: Tado frames up to this length are the bridge's short calls (12 bytes), not messages.
TADO_CALL_MAX_LEN = 12

# Wake-up bursts, measured on 2026-12-17: before a message, the bridge sends ~80 ms
# of back-to-back 12-byte calls to the valve (control 0x25). Bytes 8-9 (LE) count
# down to the message in units of 16 bit times (0.32 ms at 50 kBd): 248, 235, 223
# ... 12, 0; the message starts ~0.8 ms after the call with 0 ends.
#: Countdown unit, in bit times.
COUNTDOWN_UNIT_BITS = 16
#: Gap between the end of the last call and the start of the message.
CALL_TO_MSG_S = 0.0008
#: Stop our burst this long before the bridge's message starts, to hear it.
BURST_GUARD_S = 0.001
#: Length of the shortest message seen after a burst (0x69 frames, 43 bytes).
MSG_MIN_LEN = 43
#: Make the valve wake this much before our copy of the message starts.
WAKE_MARGIN_S = 0.002
#: Lottery test: a draw holds for a device while its conversation goes on (frames
#: less than ARM_GAP_S apart), at most ARM_MAX_S.
ARM_GAP_S = 10.0
ARM_MAX_S = 60.0
#: The bridge repeats an unanswered message 2 and 3 s later (measured 2026-12-19).
#: A frame seen again sooner than RETRY_MIN_S is not a new try.
RETRY_MIN_S = 0.5
RETRY_MAX_S = 5.0
#: A message heard this soon after our burst's target time belongs to that burst.
BURST_MSG_S = 0.05


def ab_off_hour(t: float) -> bool:
    """A/B test: odd UTC hours are the ones without relaying."""
    return int(t // 3600) % 2 == 1


def is_tado_call(raw: bytes) -> bool:
    return len(raw) == TADO_CALL_MAX_LEN and raw[0] == 0x25


def msg_key(raw: bytes, frame: MACFrame) -> tuple | None:
    """(source, destination, sequence) of an encrypted Tado message, else None."""
    if len(raw) <= TADO_CALL_MAX_LEN or raw[0] != TADO_MSG:
        return None
    src, dst = addr_str(frame.src_addr), addr_str(frame.dest_addr)
    return (src, dst, raw[2]) if src and dst else None


def reply_key(raw: bytes, frame: MACFrame) -> tuple | None:
    """Key of the message a plaintext reply (0x42) answers, else None."""
    if len(raw) < 29 or raw[0] != TADO_ACK or raw[19:21] != b"\x04\x0d":
        return None
    src, dst = addr_str(frame.src_addr), addr_str(frame.dest_addr)
    return (dst, src, raw[2]) if src and dst else None


class _Try:
    """A message being followed to know whether it is repeated."""

    __slots__ = ("last", "count", "answered")

    def __init__(self, at: float) -> None:
        self.last = at          # last time it was heard
        self.count = 1          # times heard
        self.answered = False


class _Burst:
    """A wake-up burst the relay is re-creating."""

    def __init__(self, raw: bytes, frame: MACFrame, msg_at: float, target: str | None) -> None:
        self.template = bytearray(raw)
        self.frame = frame
        self.key = (raw[1], bytes(raw[4:6]))  # sequence + destination
        self.msg_at = msg_at                   # monotonic time the bridge's message starts
        self.target = target
        self.sent = 0

class RelayDaemon:
    """Receive-filter-deduplicate-retransmit daemon for CC1101.

    Args:
        driver:       Initialised CC1101Driver instance.
        config:       RadioConfig to program the chip with (defaults to the
                      primary Tado GFSK preset).
        settings:     Run-time settings (pause, duty limit, filters).
        dedup_ttl_s:  Deduplication window in seconds.
    """

    JITTER_MIN_S = 0.005
    JITTER_MAX_S = 0.010
    #: Drop a queued retransmission if the channel stayed busy this long.
    STALE_S = 0.08
    STATE_CHECK_S = 0.5
    WATCHDOG_S = 10.0
    SUMMARY_S = 300.0
    MAX_CONSECUTIVE_ERRORS = 50
    #: FCS "auto" mode: enforce once this share of frames carries a valid FCS.
    FCS_AUTO_MIN_RATIO = 0.2
    FCS_AUTO_MIN_SAMPLE = 50

    def __init__(
        self,
        driver: CC1101Driver,
        config: RadioConfig | None = None,
        settings: RelaySettings | None = None,
        dedup_ttl_s: float = 5.0,
    ) -> None:
        self._driver = driver
        self._config = config or SCAN_CONFIGS[0]
        self.settings = settings or RelaySettings()
        self._dedup = DeduplicationBuffer(ttl_seconds=dedup_ttl_s)
        self.stats = RelayStats()
        self.stats.radio_config = {
            "name": self._config.name,
            "frequency_hz": self._config.frequency_hz,
            "data_rate_baud": self._config.data_rate_baud,
            "sync_word": f"0x{self._config.sync_word:04X}",
            "sync_mode": self._config.sync_mode,
        }
        self._pending: deque[tuple[float, float, bytes, MACFrame]] = deque()
        self._burst: _Burst | None = None
        self._last_burst: _Burst | None = None
        #: Measured time a transmission takes beyond its air time (SPI, calibration).
        self._tx_extra = 0.001
        # Tests of the relay: who answered (see attribution.py) and the lottery.
        self._timer = ReplyTimer(on_outcome=lambda peer, o: self.stats.note_test(peer, "at_" + o))
        self.stats.latency_source = self._timer.latency_info
        self._arms: dict[str, list] = {}
        self._tries: dict[tuple, _Try] = {}
        self._bridge_short: str | None = None
        self._rng = random.Random()
        self._running = False
        self._last_reinit = time.monotonic()

    # ------------------------------------------------------------------
    # Packet processing
    # ------------------------------------------------------------------

    def fcs_enforced(self) -> bool:
        mode = self.settings.fcs_mode
        if mode == "on":
            return True
        if mode == "off":
            return False
        ratio, n = self.stats.fcs_ratio()
        return n >= self.FCS_AUTO_MIN_SAMPLE and ratio is not None and ratio >= self.FCS_AUTO_MIN_RATIO

    def process_packet(self, raw: bytes, rssi_dbm: float, lqi: int = 0, crc_ok: bool = False,
                       freq_off_hz: int = 0, rx_at: float | None = None) -> str:
        """Decide what to do with one received packet.

        Returns the outcome: "queued", or the reason it was not relayed
        ("invalid", "fcs_bad", "duplicate", "paused", "pan", "strong",
        "ack", "duty").
        """
        st = self.stats
        rx_at = time.monotonic() if rx_at is None else rx_at
        now_wall = time.time()
        st.inc("rx_packets")
        st.last_rx_at = now_wall
        st.last_rssi = rssi_dbm
        # Tado only uses the chip CRC: a 16-bit FCS that happens to match on a corrupted
        # frame (1 in 65536, so a few a day with this much traffic) must not count.
        kind = "chip" if crc_ok else (None if self._config.sync_mode == 3 else crc_kind(raw))
        st.note_raw(raw, rssi_dbm, kind, freq_off_hz)

        ok = kind is not None
        try:
            # Tado frames (chip CRC) have their own header; anything else is
            # read as IEEE 802.15.4 (kept for other setups and the tests).
            frame = parse_tado(raw) if kind == "chip" else parse_mac_frame(raw)
        except (ValueError, IndexError):
            st.inc("rx_invalid")
            return "invalid"

        st.note_fcs(ok)
        if not ok and self.fcs_enforced():
            st.inc("rx_fcs_bad")
            return "fcs_bad"

        # Only frames with a valid checksum create devices: noise never does.
        if ok or self.settings.fcs_mode == "off":
            st.track(frame, rssi_dbm, lqi, now_wall)
        s = self.settings
        mkey = msg_key(raw, frame) if ok else None
        rkey = reply_key(raw, frame) if ok else None
        retry: tuple | None = None    # the unanswered message this frame tries again
        if ok:
            if is_tado_call(raw):
                self._bridge_short = addr_str(frame.src_addr)
                retry = self._waiting_for(addr_str(frame.dest_addr), rx_at)
            elif mkey is not None:
                self._timer.on_msg(mkey, rx_at, self._peer(mkey[0], mkey[1]))
                if self._note_try(mkey, rx_at):
                    retry = mkey
            elif rkey is not None:
                if rkey in self._tries:
                    self._tries[rkey].answered = True
                if self._timer.on_reply(rkey, rx_at):
                    self._drop_copy(rkey)
        # Our burst told the valve to listen for our copy, so the copy must follow.
        promised = mkey is not None and self._promised(mkey[1], rx_at)

        # A repeated message is identical to the first one, and so may be its calls:
        # dropping it as a duplicate would leave the valve waiting for our copy.
        if self._dedup.is_duplicate(raw) and retry is None and not promised:
            st.inc("duplicates")
            return "duplicate"
        if s.paused:
            st.inc("skipped_paused")
            return "paused"
        if s.ab_test and ab_off_hour(time.time()):
            st.inc("skipped_ab")
            return "ab_off"
        pan = frame.dest_pan_id if frame.dest_pan_id is not None else frame.src_pan_id
        if s.isolate_foreign and pan is not None:
            home = s.pan_ids or self.stats.home_pans()
            if home and f"{pan:04x}" not in home:
                st.inc("skipped_foreign")
                return "foreign"
        if s.pan_ids:
            if pan is None or f"{pan:04x}" not in s.pan_ids:
                st.inc("skipped_pan")
                return "pan"
        if s.help_addrs:
            src, dst = addr_str(frame.src_addr), addr_str(frame.dest_addr)
            if src is None and dst is None:
                pass  # layout we cannot read: relay it rather than risk losing it
            elif dst == "ffff" and s.help_broadcasts:
                pass
            elif src not in s.help_addrs and dst not in s.help_addrs:
                st.inc("skipped_other")
                return "other"
        if s.retry_only and self._config.sync_mode == 3:
            # Replies are only relayed for messages that had to be repeated.
            again = rkey is not None and rkey in self._tries and self._tries[rkey].count > 1
            if retry is None and not promised and not again:
                st.inc("skipped_first")
                return "first_try"
        if s.lottery_test:
            # With retry_only, only repeated messages enter the draw. They are tagged
            # at the first call of the retry, before our burst can deafen the relay.
            tag = retry if s.retry_only else mkey
            known = tag or mkey or (rkey if s.retry_only else None)
            arm = self.stats.arm_of(known) if known else None
            if arm is None:
                peer = self._peer(addr_str(frame.src_addr), addr_str(frame.dest_addr))
                arm = self._arm(peer, rx_at) if peer else None
            if arm is not None and tag:
                self.stats.set_arm(tag, arm)
            if arm is False:
                st.inc("skipped_lottery")
                return "lottery_off"
        regen = s.regen_bursts and self._config.sync_mode == 3 and is_tado_call(raw)
        if regen and self._burst is not None and self._burst.key == (raw[1], bytes(raw[4:6])):
            st.inc("burst_calls_merged")
            return "burst"
        if frame.frame_type == FrameType.ACK and not s.relay_acks:
            st.inc("skipped_ack")
            return "ack"
        if s.rssi_skip_dbm is not None and rssi_dbm > s.rssi_skip_dbm:
            st.inc("skipped_strong")
            return "strong"
        air = radio.airtime_s(len(raw), self._config.data_rate_baud)
        if not s.duty_unlimited:
            limit = s.duty_limit_pct / 100 * DUTY_WINDOW_S
            # The bridge's short wake-up calls come by the thousand per hour; they may
            # only use part of the budget, so the real messages (long frames: orders
            # and replies, a few per minute) are still relayed when calls are dropped.
            call = self._config.sync_mode == 3 and len(raw) <= TADO_CALL_MAX_LEN
            if call:
                limit *= s.calls_share_pct / 100
            if st.airtime_last_hour() + air > limit:
                st.inc("skipped_duty_calls" if call else "skipped_duty")
                return "duty"

        now = time.monotonic()
        if regen:
            self._start_burst(raw, frame, now)
            return "queued"
        # The message that follows a re-created burst goes out after the shortest
        # delay, so it arrives when our countdown told the valve to listen.
        if self._promised(addr_str(frame.dest_addr), now):
            due = now + self.JITTER_MIN_S
        else:
            due = now + random.uniform(self.JITTER_MIN_S, self.JITTER_MAX_S)
        self._pending.append((due, now, raw, frame))
        if mkey is not None:
            self._timer.on_queued(mkey)
        return "queued"

    # ------------------------------------------------------------------
    # Retries
    # ------------------------------------------------------------------

    def _note_try(self, key: tuple, now: float) -> bool:
        """Follow a message; True if it is a repeat of one nobody answered."""
        for k in [k for k, t in self._tries.items() if now - t.last > RETRY_MAX_S]:
            del self._tries[k]
        t = self._tries.get(key)
        if t is None:
            self._tries[key] = _Try(now)
            return False
        if now - t.last < RETRY_MIN_S:
            return False
        t.count += 1
        t.last = now
        return t.count > 1 and not t.answered

    def _waiting_for(self, dst: str | None, now: float) -> tuple | None:
        """The last unanswered message to *dst*: a call to it now announces its repeat."""
        found = [(t.last, k) for k, t in self._tries.items()
                 if k[1] == dst and not t.answered and RETRY_MIN_S <= now - t.last <= RETRY_MAX_S]
        return max(found)[1] if found else None

    def _promised(self, dst: str | None, now: float) -> bool:
        """Our last burst announced a message to *dst* for about now."""
        lb = self._last_burst
        return (lb is not None and lb.sent > 0 and lb.target is not None and lb.target == dst
                and 0 <= now - lb.msg_at < BURST_MSG_S)

    # ------------------------------------------------------------------
    # Relay tests
    # ------------------------------------------------------------------

    def _peer(self, src: str | None, dst: str | None) -> str | None:
        """The device of a conversation: the party that is not the bridge."""
        bridge = {self.stats.bridge, self._bridge_short}
        if dst and dst != "ffff" and dst not in bridge:
            return dst
        if src and src != "ffff" and src not in bridge:
            return src
        return None

    def _arm(self, peer: str, now: float) -> bool:
        a = self._arms.get(peer)
        if a is not None and now - a[2] < ARM_GAP_S and now - a[1] < ARM_MAX_S:
            a[2] = now
            return a[0]
        arm = self._rng.random() < 0.5
        self._arms[peer] = [arm, now, now]
        return arm

    def _drop_copy(self, key: tuple) -> None:
        """The reply to the original was heard: our queued copy is not needed."""
        keep = deque(p for p in self._pending if msg_key(p[2], p[3]) != key)
        if len(keep) != len(self._pending):
            self.stats.inc("skipped_answered")
            self._pending = keep

    # ------------------------------------------------------------------
    # Wake-up bursts
    # ------------------------------------------------------------------
    # Echoing each call 5-10 ms late, as for other frames, did three things wrong:
    # the countdown pointed 5-10 ms too early, the half-duplex radio missed every
    # other call (so the copy had holes where a valve could sniff and hear nothing),
    # and a late call could be on the air just when the bridge sent the message,
    # so the relay missed the very message the valve was woken for. Instead, the
    # first call heard starts our own burst: back-to-back calls with the countdown
    # recomputed for each one, aimed at our copy of the message, ending just before
    # the bridge's message so the relay is listening for it.

    def _unit_s(self) -> float:
        return COUNTDOWN_UNIT_BITS / self._config.data_rate_baud

    def _start_burst(self, raw: bytes, frame: MACFrame, rx_at: float) -> None:
        count = int.from_bytes(raw[8:10], "little")
        msg_at = rx_at + count * self._unit_s() + CALL_TO_MSG_S
        self._burst = _Burst(raw, frame, msg_at, addr_str(frame.dest_addr))
        self.stats.inc("bursts")

    def _send_burst(self) -> bool:
        b = self._burst
        baud = self._config.data_rate_baud
        air = radio.airtime_s(len(b.template), baud)
        now = time.monotonic()
        tx_end = now + air + self._tx_extra
        if tx_end + BURST_GUARD_S > b.msg_at:
            self._last_burst, self._burst = b, None
            if b.sent == 0:
                self.stats.inc("skipped_late_call")
            return True
        s = self.settings
        if not s.duty_unlimited:
            limit = s.duty_limit_pct / 100 * DUTY_WINDOW_S * s.calls_share_pct / 100
            if self.stats.airtime_last_hour() + air > limit:
                self.stats.inc("skipped_duty_calls")
                self._last_burst, self._burst = b, None
                return True
        # Our copy of the message leaves JITTER_MIN after the bridge's ends.
        copy_at = b.msg_at + radio.airtime_s(MSG_MIN_LEN, baud) + self.JITTER_MIN_S
        count = round((copy_at - WAKE_MARGIN_S - tx_end) / self._unit_s())
        b.template[8:10] = max(0, min(0xFFFF, count)).to_bytes(2, "little")
        try:
            radio.transmit(self._driver, bytes(b.template), baud=baud)
        except RuntimeError as exc:
            self.stats.inc("tx_errors")
            self.stats.error(f"TX: {exc}")
            self._last_burst, self._burst = b, None
            return True
        extra = time.monotonic() - now - air
        self._tx_extra = min(0.005, max(0.0, 0.8 * self._tx_extra + 0.2 * extra))
        b.sent += 1
        self.stats.add_airtime(air)
        self.stats.inc("relayed")
        self.stats.inc("burst_frames")
        self.stats.last_relay_at = time.time()
        self.stats.mark_relayed(b.frame)
        return True

    def _send_due(self) -> bool:
        """Transmit the first queued frame if it is due and the channel is free."""
        if self._burst is not None:
            return self._send_burst()
        if not self._pending:
            return False
        due, queued_at, raw, frame = self._pending[0]
        now = time.monotonic()
        if now - queued_at > self.STALE_S:
            self._pending.popleft()
            self.stats.inc("skipped_stale")
            return True
        if now < due or self._receiving():
            return False
        self._pending.popleft()
        try:
            radio.transmit(self._driver, raw, baud=self._config.data_rate_baud)
        except RuntimeError as exc:
            self.stats.inc("tx_errors")
            self.stats.error(f"TX: {exc}")
            log.warning("TX failed: %s", exc)
            return True
        air = radio.airtime_s(len(raw), self._config.data_rate_baud)
        key = msg_key(raw, frame)
        if key is not None:
            end = time.monotonic()
            self._timer.on_copy(key, end - air, end)
        self.stats.add_airtime(air)
        self.stats.inc("relayed")
        self.stats.last_relay_at = time.time()
        self.stats.mark_relayed(frame)
        log.debug("Relayed %d-byte frame", len(raw))
        return True

    def _receiving(self) -> bool:
        """GDO0 (IOCFG0=0x06) is high while a packet is being received."""
        return bool(self._driver.read_status_register(StatusReg.PKTSTATUS) & 0x01)

    # ------------------------------------------------------------------
    # Radio setup and supervision
    # ------------------------------------------------------------------

    def configure_radio(self) -> None:
        part, version = radio.chip_info(self._driver)
        self.stats.chip = f"PARTNUM=0x{part:02X} VERSION=0x{version:02X}"
        if not radio.chip_present(self._driver):
            raise RuntimeError(
                f"No CC1101 answers on SPI ({self.stats.chip}). Check the board and that SPI is enabled.")
        radio.configure(self._driver, self._config)
        self._pending.clear()
        self._burst = None
        self.stats.radio_state = radio.state_name(self._driver.get_marcstate())
        log.info("Radio configured: %s @ %.3f MHz (%s)", self._config.name,
                 self._config.frequency_hz / 1e6, self.stats.chip)

    def _check_state(self) -> None:
        stuck = radio.ensure_rx(self._driver)
        if stuck is not None:
            self.stats.inc("recoveries")
            self.stats.last_recovery = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {stuck}"
            log.warning("Radio was in %s, back to RX", stuck)
        self.stats.radio_state = radio.state_name(self._driver.get_marcstate())

    def _check_silence(self) -> None:
        limit = self.settings.no_rx_reinit_s
        last = self.stats.last_rx_at or self.stats.started_at
        mono = time.monotonic()
        if time.time() - last > limit and mono - self._last_reinit > limit:
            self._last_reinit = mono
            self.stats.inc("reinits")
            log.warning("Nothing received for %d s: re-initialising the radio", limit)
            self.configure_radio()

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def run(self) -> None:
        """Block until ``stop()``, relaying packets as they arrive."""
        self.configure_radio()
        self._running = True
        systemd.notify("READY=1")
        log.info("RelayDaemon started")

        next_state = next_wd = next_summary = 0.0
        consecutive = 0
        try:
            while self._running:
                try:
                    worked = self._tick()
                    now = time.monotonic()
                    if now >= next_state:
                        next_state = now + self.STATE_CHECK_S
                        self._check_state()
                        self._timer.expire(time.monotonic())
                        self._check_silence()
                    if now >= next_wd:
                        next_wd = now + self.WATCHDOG_S
                        systemd.notify("WATCHDOG=1")
                    if now >= next_summary:
                        if next_summary:
                            self._log_summary()
                        next_summary = now + self.SUMMARY_S
                    self.stats.last_tick_at = time.time()
                    consecutive = 0
                    if not worked:
                        time.sleep(0.001)
                except Exception as exc:  # noqa: BLE001
                    consecutive += 1
                    self.stats.error(repr(exc))
                    log.error("Error in RX loop (%d in a row): %r", consecutive, exc)
                    if consecutive >= self.MAX_CONSECUTIVE_ERRORS:
                        raise RuntimeError("Too many consecutive errors, giving up") from exc
                    time.sleep(min(5.0, 0.05 * 2 ** consecutive))
        finally:
            try:
                self._driver.strobe(radio.Strobe.SIDLE)
            except Exception:  # noqa: BLE001
                pass
            systemd.notify("STOPPING=1")
            log.info("RelayDaemon stopped")

    def _tick(self) -> bool:
        try:
            pkt = radio.read_packet(self._driver)
        except radio.RxError as exc:
            self.stats.inc(f"rx_{exc.kind}")
            return True
        if pkt is not None:
            self.process_packet(pkt.raw, pkt.rssi_dbm, pkt.lqi, pkt.crc_ok, pkt.freq_off_hz,
                                rx_at=time.monotonic())
            return True
        return self._send_due()

    def stop(self) -> None:
        """Signal the run loop to exit."""
        self._running = False

    def _log_summary(self) -> None:
        d = self.stats.to_dict()
        c = d["counters"]
        log.info("rx=%d relayed=%d dup=%d invalid=%d recoveries=%d duty=%.2f%% devices=%d",
                 c["rx_packets"], c["relayed"], c["duplicates"], c["rx_invalid"] + c["rx_fcs_bad"],
                 c["recoveries"], d["duty"]["pct_last_hour"], len(d["devices"]))
