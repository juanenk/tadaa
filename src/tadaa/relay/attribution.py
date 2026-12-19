"""Who did the device answer: the original message or the relay's copy?

Each encrypted Tado message (0x69) is answered by a plaintext reply (0x42)
with the same sequence byte, a fixed time after the message ends. Our copy of
a message leaves 5-10 ms after the original ends (plus its own air time), so
the moment the reply arrives tells which of the two the device heard:

* reply heard while our copy is still queued: the device answered the
  original, so the copy is dropped ("cancel");
* reply at original end + latency: the copy was not needed ("direct");
* reply at copy end + latency: the relay saved the message ("saved");
* anything else: "unclear"; no reply heard at all after our copy: "noack"
  (the device did not get it, or answered while we were transmitting).

The latency is learned per responder from messages the relay did not copy.
It also shows whether our copy goes on the air just when the device answers
the original, which would cover that answer at the bridge ("overlap").

All times are monotonic seconds, taken when the radio hands over the packet.
"""

from __future__ import annotations

from collections import deque
from statistics import median

#: A reply must come within this time of the message (it comes in a few ms).
REPLY_WINDOW_S = 0.2
#: Distance from the expected time within which a reply is attributed.
TOLERANCE_S = 0.002
#: Latency samples kept per responder, and needed before attributing.
LAT_KEEP = 60
LAT_MIN = 5

OUTCOMES = ("saved", "direct", "unclear", "cancel", "noack", "overlap")


class _Msg:
    __slots__ = ("end", "peer", "responder", "queued", "copy", "done")

    def __init__(self, end: float, peer: str | None, responder: str) -> None:
        self.end = end              # when the original was received
        self.peer = peer            # the device the outcome is counted for
        self.responder = responder  # who is expected to answer (the message's destination)
        self.queued = False         # our copy is waiting in the queue
        self.copy: tuple[float, float] | None = None   # our copy on the air (start, end)
        self.done = False


class ReplyTimer:
    """Follows each message until its reply, see the module docstring."""

    def __init__(self, on_outcome=None) -> None:
        self._msgs: dict[tuple, _Msg] = {}
        self._lat: dict[str, deque] = {}
        #: callback(peer, outcome) for each attributed message
        self.on_outcome = on_outcome or (lambda peer, outcome: None)

    # ---------------------------------------------------------------- latency
    def latency(self, responder: str) -> float | None:
        """Median time from the end of a message to the end of its reply."""
        lat = self._lat.get(responder)
        return median(lat) if lat and len(lat) >= LAT_MIN else None

    def latency_info(self) -> dict[str, tuple[float, int]]:
        return {a: (round(median(v) * 1000, 2), len(v)) for a, v in self._lat.items() if v}

    # ---------------------------------------------------------------- events
    def on_msg(self, key: tuple, end: float, peer: str | None) -> None:
        """An encrypted message was received (a repeat starts a new attempt)."""
        self.expire(end)
        old = self._msgs.get(key)
        if old is not None and not old.done and old.copy is not None:
            self.on_outcome(old.peer, "noack")     # repeated: nobody answered that copy
        self._msgs[key] = _Msg(end, peer, key[1])

    def on_queued(self, key: tuple) -> None:
        m = self._msgs.get(key)
        if m is not None:
            m.queued = True

    def on_copy(self, key: tuple, start: float, end: float) -> None:
        m = self._msgs.get(key)
        if m is not None and not m.done:
            m.queued = False
            m.copy = (start, end)
            lat = self.latency(m.responder)
            if lat is not None and start < m.end + lat and end > m.end + lat - self._reply_air(m):
                self.on_outcome(m.peer, "overlap")

    def on_reply(self, key: tuple, at: float) -> bool:
        """A reply to the message `key` was received. True: drop our queued copy."""
        m = self._msgs.get(key)
        if m is None or m.done or at - m.end > REPLY_WINDOW_S or at < m.end:
            return False
        m.done = True
        if m.copy is None:
            self._lat.setdefault(m.responder, deque(maxlen=LAT_KEEP)).append(at - m.end)
            if m.queued:
                m.queued = False
                self.on_outcome(m.peer, "cancel")
                return True
            return False
        lat = self.latency(m.responder)
        if lat is None:
            outcome = "unclear"
        elif abs(at - (m.copy[1] + lat)) <= TOLERANCE_S:
            outcome = "saved"
        elif abs(at - (m.end + lat)) <= TOLERANCE_S:
            outcome = "direct"
        else:
            outcome = "unclear"
        self.on_outcome(m.peer, outcome)
        return False

    def expire(self, now: float) -> None:
        for key in [k for k, m in self._msgs.items() if now - m.end > REPLY_WINDOW_S]:
            m = self._msgs.pop(key)
            if not m.done and m.copy is not None:
                self.on_outcome(m.peer, "noack")

    @staticmethod
    def _reply_air(m: _Msg) -> float:
        return 0.006  # a 29-byte reply at 50 kBd, with preamble and sync
