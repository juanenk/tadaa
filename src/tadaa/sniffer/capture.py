"""Packet capture for the CC1101 radio."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from tadaa.cc1101.config import RadioConfig
from tadaa.cc1101 import radio
from tadaa.cc1101.registers import (
    ConfigReg,
    StatusReg,
    MarcState,
    PKTCTRL0_VARIABLE_LENGTH,
)


@dataclass
class CapturedPacket:
    """A single captured over-the-air packet."""

    timestamp: float
    raw: bytes
    rssi_dbm: float
    lqi: int

    # ------------------------------------------------------------------
    # Display helpers
    # ------------------------------------------------------------------

    def hex_dump(self) -> str:
        """Return *raw* bytes as an uppercase space-separated hex string."""
        return " ".join(f"{b:02X}" for b in self.raw)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "timestamp": self.timestamp,
            "hex": self.hex_dump(),
            "rssi_dbm": self.rssi_dbm,
            "lqi": self.lqi,
            "length": len(self.raw),
        }


class PacketCapture:
    """Configure the CC1101 and capture incoming packets into a buffer.

    Parameters
    ----------
    driver:
        A :class:`~tadaa.cc1101.driver.CC1101Driver` instance.
    config:
        Radio configuration describing frequency, modulation, etc.
    """

    #: IOCFG0 value: GDO0 asserts when a sync word is received and de-asserts
    #: when the packet is received (CRC OK) or RX FIFO overflows.
    _IOCFG0_SYNC = 0x06

    #: PKTCTRL1 value: append two status bytes (RSSI + LQI/CRC) after payload.
    _PKTCTRL1_APPEND_STATUS = 0x04

    #: Maximum packet length register value (variable-length mode ceiling).
    _PKTLEN_MAX = 0xFF

    def __init__(self, driver, config: RadioConfig) -> None:
        self._driver = driver
        self._config = config
        self.buffer: List[CapturedPacket] = []
        self.lost = 0

    # ------------------------------------------------------------------
    # Radio setup
    # ------------------------------------------------------------------

    def configure_radio(self) -> None:
        """Program the CC1101 for *self._config* (same setup as the relay)."""
        radio.configure(self._driver, self._config)

    # ------------------------------------------------------------------
    # Packet reception
    # ------------------------------------------------------------------

    def receive_packet(self, timeout_s: float = 1.0) -> Optional[CapturedPacket]:
        """Block until a packet is received or *timeout_s* elapses.

        Returns the captured packet, or None on timeout. Packets lost on the
        way (FIFO overflow, incomplete) are counted in ``self.lost``.
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                pkt = radio.read_packet(self._driver)
            except radio.RxError:
                self.lost += 1
                continue
            if pkt is None:
                time.sleep(0.001)
                continue
            return CapturedPacket(
                timestamp=time.time(),
                raw=pkt.raw,
                rssi_dbm=pkt.rssi_dbm,
                lqi=pkt.lqi,
            )
        return None

    # ------------------------------------------------------------------
    # Capture loop
    # ------------------------------------------------------------------

    def run(
        self,
        duration_s: float = 60.0,
        log_path: Optional[Path] = None,
    ) -> List[CapturedPacket]:
        """Capture packets for *duration_s* seconds.

        Configures the radio, enters RX mode, and captures until the
        time budget is exhausted.  Optionally writes a JSON-lines log to
        *log_path*.

        Parameters
        ----------
        duration_s:
            How long to capture (seconds).
        log_path:
            If given, each packet is appended as a JSON line to this file.

        Returns
        -------
        list[CapturedPacket]
            All packets captured during the session.
        """
        self.configure_radio()

        log_file = None
        if log_path is not None:
            log_file = open(log_path, "a", encoding="utf-8")

        try:
            deadline = time.monotonic() + duration_s
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                pkt = self.receive_packet(timeout_s=min(remaining, 1.0))
                if pkt is not None:
                    self.buffer.append(pkt)
                    if log_file is not None:
                        log_file.write(json.dumps(pkt.to_dict()) + "\n")
                        log_file.flush()
        finally:
            if log_file is not None:
                log_file.close()
            self._driver.set_idle()

        return self.buffer

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save_capture(self, path: Path) -> None:
        """Write all buffered packets to *path* as a JSON array.

        Parameters
        ----------
        path:
            Destination file path.
        """
        with open(path, "w", encoding="utf-8") as fh:
            json.dump([pkt.to_dict() for pkt in self.buffer], fh, indent=2)
