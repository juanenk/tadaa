"""IEEE 802.15.4 frame check sequence (FCS).

The FCS is a CRC-16 ITU-T (polynomial x^16+x^12+x^5+1, reflected, initial
value 0, a.k.a. CRC-16/KERMIT) over the MAC header and payload, sent
least-significant byte first in the last two bytes of the frame.
"""

from __future__ import annotations


def _table() -> list[int]:
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x8408 if c & 1 else c >> 1
        t.append(c)
    return t


_T = _table()


def crc16_kermit(data: bytes) -> int:
    crc = 0
    for b in data:
        crc = (crc >> 8) ^ _T[(crc ^ b) & 0xFF]
    return crc


def fcs_ok(frame: bytes) -> bool:
    """True if the last two bytes of *frame* are a valid 802.15.4 FCS."""
    if len(frame) < 5:
        return False
    return crc16_kermit(frame[:-2]) == int.from_bytes(frame[-2:], "little")


def add_fcs(body: bytes) -> bytes:
    """Return *body* followed by its FCS (used in tests)."""
    return body + crc16_kermit(body).to_bytes(2, "little")
