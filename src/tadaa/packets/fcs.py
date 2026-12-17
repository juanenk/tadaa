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


# ---------------------------------------------------------------------------
# CC1101 / CC110L hardware CRC (what a Tado valve's own radio chip appends when
# its packet handler has CRC_EN set): CRC-16 polynomial 0x8005, initial value
# 0xFFFF, not reflected, over the length byte and the data, sent MSB first.
# ---------------------------------------------------------------------------

def crc16_cc1101(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x8005) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def crc_kind(frame: bytes) -> str | None:
    """Which checksum, if any, the last two bytes of *frame* are.

    *frame* is the packet as read from the FIFO, without the length byte.
    Returns "802154" (IEEE FCS), "cc1101" (chip CRC over length + data),
    "cc1101_nolen" (chip CRC over the data only) or None.
    """
    if len(frame) < 3:
        return None
    body, tail = frame[:-2], frame[-2:]
    if crc16_kermit(body) == int.from_bytes(tail, "little"):
        return "802154"
    be = int.from_bytes(tail, "big")
    if crc16_cc1101(bytes([len(frame)]) + body) == be:
        return "cc1101"
    if crc16_cc1101(body) == be:
        return "cc1101_nolen"
    return None
