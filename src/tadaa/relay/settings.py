"""Relay settings that can be changed at run time (from the web, via the agent).

They are kept in a small JSON file so they survive restarts.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field, fields
from pathlib import Path

log = logging.getLogger(__name__)

FCS_MODES = ("auto", "on", "off")


@dataclass
class RelaySettings:
    #: Keep listening and counting, but do not retransmit anything.
    paused: bool = False
    #: Stop retransmitting when the air time of the last hour reaches this
    #: percentage (EU 868.0-868.6 MHz limit: 1 %).
    duty_limit_pct: float = 0.9
    #: Share of that budget the bridge's short calls may use (the rest is kept
    #: for real messages).
    calls_share_pct: int = 50
    #: Testing only: ignore the limit (over 1 % is not allowed in the EU band).
    duty_unlimited: bool = False
    #: Do not retransmit frames received stronger than this (dBm): if the
    #: relay hears them that well, the bridge does too. None = relay all.
    rssi_skip_dbm: float | None = None
    #: Only relay frames of these PAN IDs (hex, e.g. "1a2b"). Empty = all.
    pan_ids: list[str] = field(default_factory=list)
    #: Never relay frames of another network (a PAN ID other than the home
    #: one(s): pan_ids, or else the ones learned from the traffic).
    isolate_foreign: bool = True
    #: Only relay frames to or from these devices (short addresses, e.g. "3924").
    #: Empty = relay everything.
    help_addrs: list[str] = field(default_factory=list)
    #: With help_addrs: also relay the bridge's broadcasts (wake-up bursts).
    help_broadcasts: bool = True
    #: Re-create the bridge's wake-up bursts instead of echoing single calls,
    #: with each countdown rewritten for the moment it is sent (see daemon).
    regen_bursts: bool = True
    #: A/B test: relay only in even UTC hours, listen only in odd ones, to
    #: compare how the valves fare with and without the relay.
    ab_test: bool = False
    #: Lottery test: for each conversation with a device (a message, its repeats
    #: and replies), draw whether to relay it, and compare both halves.
    lottery_test: bool = False
    #: Stay silent on the first try of each message; help only when it is repeated
    #: because nobody answered. Relaying first tries made the valves miss the
    #: bridge (lottery of 2026-12-18/19: 86-93 % answered, against 97 % without).
    retry_only: bool = False
    #: on: relay only frames with a valid checksum (chip CRC or 802.15.4 FCS).
    #: auto: require it once the traffic shows it carries one. off: relay all.
    fcs_mode: str = "on"
    #: Relayed ACKs arrive 5-10 ms late, after the 802.15.4 ACK wait time.
    relay_acks: bool = False
    #: Re-initialise the radio if nothing is received for this long (s).
    no_rx_reinit_s: int = 600

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _path: Path | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict:
        with self._lock:
            return {f.name: copy.copy(getattr(self, f.name))
                    for f in fields(self) if not f.name.startswith("_")}

    def update(self, changes: dict) -> dict:
        """Validate and apply *changes*; raise ValueError on bad input."""
        clean: dict = {}
        for k, v in changes.items():
            if k in ("paused", "relay_acks", "duty_unlimited", "help_broadcasts", "regen_bursts", "ab_test", "isolate_foreign", "lottery_test", "retry_only"):
                if not isinstance(v, bool):
                    raise ValueError(f"{k} must be true/false")
                clean[k] = v
            elif k == "duty_limit_pct":
                v = float(v)
                if not 0.05 <= v <= 1.0:
                    raise ValueError("duty_limit_pct must be between 0.05 and 1.0")
                clean[k] = v
            elif k == "calls_share_pct":
                v = int(v)
                if not 10 <= v <= 100:
                    raise ValueError("calls_share_pct must be between 10 and 100")
                clean[k] = v
            elif k == "rssi_skip_dbm":
                if v is None or v == "":
                    clean[k] = None
                else:
                    v = float(v)
                    if not -100 <= v <= 0:
                        raise ValueError("rssi_skip_dbm must be between -100 and 0")
                    clean[k] = v
            elif k == "pan_ids":
                if not isinstance(v, list) or len(v) > 8:
                    raise ValueError("pan_ids must be a list (max 8)")
                ids = [str(x).lower().removeprefix("0x") for x in v]
                if not all(re.fullmatch(r"[0-9a-f]{4}", x) for x in ids):
                    raise ValueError("pan_ids must be 4 hex digits each")
                clean[k] = ids
            elif k == "help_addrs":
                if not isinstance(v, list) or len(v) > 16:
                    raise ValueError("help_addrs must be a list (max 16)")
                ids = sorted({str(x).lower() for x in v})
                if not all(re.fullmatch(r"[0-9a-f]{4}", x) for x in ids):
                    raise ValueError("help_addrs must be 4 hex digits each")
                clean[k] = ids
            elif k == "fcs_mode":
                if v not in FCS_MODES:
                    raise ValueError(f"fcs_mode must be one of {FCS_MODES}")
                clean[k] = v
            elif k == "no_rx_reinit_s":
                v = int(v)
                if not 60 <= v <= 86400:
                    raise ValueError("no_rx_reinit_s must be between 60 and 86400")
                clean[k] = v
            else:
                raise ValueError(f"unknown setting {k!r}")
        with self._lock:
            for k, v in clean.items():
                setattr(self, k, v)
        self.save()
        return self.to_dict()

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path | None) -> "RelaySettings":
        s = cls()
        if path is None:
            return s
        s._path = Path(path)
        if s._path.is_file():
            try:
                data = json.loads(s._path.read_text(encoding="utf-8"))
                s.update({k: v for k, v in data.items() if k in s.to_dict()})
            except (ValueError, OSError) as exc:
                log.error("Ignoring bad settings file %s: %s", path, exc)
        return s

    def save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            log.error("Cannot save settings to %s: %s", self._path, exc)
