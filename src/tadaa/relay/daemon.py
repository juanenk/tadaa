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
from tadaa.relay.dedup import DeduplicationBuffer
from tadaa.relay.metrics import DUTY_WINDOW_S, RelayStats, addr_str
from tadaa.relay.settings import RelaySettings
from tadaa.relay import systemd

log = logging.getLogger(__name__)

__all__ = ["RelayDaemon", "RelayStats"]


#: Tado frames up to this length are the bridge's short calls (12 bytes), not messages.
TADO_CALL_MAX_LEN = 12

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
                       freq_off_hz: int = 0) -> str:
        """Decide what to do with one received packet.

        Returns the outcome: "queued", or the reason it was not relayed
        ("invalid", "fcs_bad", "duplicate", "paused", "pan", "strong",
        "ack", "duty").
        """
        st = self.stats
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

        if self._dedup.is_duplicate(raw):
            st.inc("duplicates")
            return "duplicate"
        if s.paused:
            st.inc("skipped_paused")
            return "paused"
        if s.pan_ids:
            pan = frame.dest_pan_id if frame.dest_pan_id is not None else frame.src_pan_id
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
        due = now + random.uniform(self.JITTER_MIN_S, self.JITTER_MAX_S)
        self._pending.append((due, now, raw, frame))
        return "queued"

    def _send_due(self) -> bool:
        """Transmit the first queued frame if it is due and the channel is free."""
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
        self.stats.add_airtime(radio.airtime_s(len(raw), self._config.data_rate_baud))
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
            self.process_packet(pkt.raw, pkt.rssi_dbm, pkt.lqi, pkt.crc_ok, pkt.freq_off_hz)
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
