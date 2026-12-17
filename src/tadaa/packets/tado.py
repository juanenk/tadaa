"""Tado V3+ radio frames, as measured on 2026-12-17.

PHY: GFSK 50 kBaud, ~868.385 MHz, 4 preamble bytes, sync word 0xD391 sent
twice (CC1101 30/32 sync mode), variable length, CC1101 chip CRC.

Two header layouts have been seen (the chip already strips the length byte
and the CRC):

Short (12 bytes, frame control 0x25), e.g. ``25 e5 cd ab 39 30 82 0e f8 00 80 3f``:
  control, sequence, network id (2), destination (2), source (2), payload.
  The short addresses are sent big-endian.

Long (frame control with bit 0x40, e.g. 0x42, 0x69), e.g.
``42 ee af 30 39 85 31 07 c5 1b 00 eb a9 71 31 07 c5 1b 00 04 0d ...``:
  control, sequence, one more byte, destination (8), source (8), payload.
  The 8-byte addresses are little-endian and start with the IEEE block
  00:1B:C5:07:31 (Tado's).  Their low 16 bits are the device's short
  address, so 00:1b:c5:07:31:85:39:30 is the same device as short 3930.

The encrypted messages (control 0x69, 40 bytes) shorten the source to its 5
low bytes (the common 00:1B:C5 is left out): ``69 ec 5a | 60 f5 49 31 07 c5 1b 00
| eb a9 71 31 07 | 24 encrypted bytes``. The replies (0x42) are not encrypted:
``04 0d xx yy 35 0c 80 3f`` + CRC-16/KERMIT, with the message's sequence byte.

Every device is therefore identified by its 16-bit short address. The order
(destination before source) follows IEEE 802.15.4; signal strengths agree
with it (the bridge's frames all arrive at the same level).
"""

from __future__ import annotations

from tadaa.packets.ieee802154 import FrameType, MACFrame

MIN_LEN = 8
LONG_FLAG = 0x40
LONG_HDR = 19  # control + seq + 1 + 8 + 8
ENCRYPTED_MSG = 0x69
SHORT_SRC_HDR = 16  # control + seq + 1 + 8 + 5
TADO_OUI_LE = bytes.fromhex("c51b00")  # 00:1B:C5, last 3 bytes of a little-endian address


def _short(b: bytes) -> bytes:
    """Little-endian 2-byte form (what MACFrame and addr_str expect)."""
    return bytes(b)


def parse_tado(raw: bytes) -> MACFrame:
    if len(raw) < MIN_LEN:
        raise ValueError(f"tado frame too short ({len(raw)} bytes)")
    fc = raw[0]
    if fc & LONG_FLAG:
        if len(raw) < LONG_HDR:
            raise ValueError(f"tado long frame too short ({len(raw)} bytes)")
        dst, src, pan, payload = raw[3:5], raw[11:13], None, raw[LONG_HDR:]
        # Only trust the addresses if they carry Tado's IEEE block; a layout we
        # do not know yet is still relayed, but creates no devices.
        full = raw[8:11] == TADO_OUI_LE and raw[16:19] == TADO_OUI_LE
        short_src = fc == ENCRYPTED_MSG and raw[8:11] == TADO_OUI_LE
        if short_src and not full:
            payload = raw[SHORT_SRC_HDR:]
        elif not full:
            dst = src = None
    else:
        # big-endian on air -> reverse into the little-endian form
        dst, src = raw[4:6][::-1], raw[6:8][::-1]
        pan, payload = int.from_bytes(raw[2:4], "little"), raw[8:]
    frame = MACFrame(
        frame_type=FrameType.DATA,
        security_enabled=True,
        frame_pending=False,
        ack_request=False,
        pan_id_compression=True,
        sequence_number=raw[1],
        dest_pan_id=pan,
        dest_addr=None if dst is None else bytes(dst),
        src_pan_id=None,
        src_addr=None if src is None else bytes(src),
        payload=bytes(payload),
        raw=bytes(raw),
    )
    return frame


def long_address(raw: bytes, which: str = "src") -> str | None:
    """The 8-byte address of a long frame as 00:1b:c5:..., or None."""
    if not raw or not raw[0] & LONG_FLAG or len(raw) < LONG_HDR:
        return None
    b = raw[11:19] if which == "src" else raw[3:11]
    return ":".join(f"{x:02x}" for x in reversed(b))
