"""Tado V3+ radio frames, as measured on 2026-12-17.

PHY: GFSK 50 kBaud, ~868.35-868.40 MHz, sync word 0xD391 (the CC1101/CC110L
default), variable length, CC1101 chip CRC (checked by our radio, CRC_OK).

Payload as read from the FIFO (length byte and CRC already removed), e.g.
``25 5c cd ab 39 9b 82 0e 7c 00 80 3f``:

  byte 0     frame control (0x25 seen so far)
  byte 1     sequence number (changes every frame)
  bytes 2-3  network (PAN) id, little-endian (0xABCD)
  bytes 4-5  destination short address, little-endian
  bytes 6-7  source short address, little-endian
  bytes 8-   payload (encrypted)

This follows the IEEE 802.15.4 order (seq, PAN, dst, src) with a one-byte
frame control; which of the two addresses is the sender is an educated guess
that the traffic statistics confirm or refute (the bridge is the address that
talks to everyone).
"""

from __future__ import annotations

from tadaa.packets.ieee802154 import FrameType, MACFrame

MIN_LEN = 8


def parse_tado(raw: bytes) -> MACFrame:
    if len(raw) < MIN_LEN:
        raise ValueError(f"tado frame too short ({len(raw)} bytes)")
    return MACFrame(
        frame_type=FrameType.DATA,
        security_enabled=True,
        frame_pending=False,
        ack_request=False,
        pan_id_compression=True,
        sequence_number=raw[1],
        dest_pan_id=int.from_bytes(raw[2:4], "little"),
        dest_addr=bytes(raw[4:6]),
        src_pan_id=None,
        src_addr=bytes(raw[6:8]),
        payload=bytes(raw[8:]),
        raw=bytes(raw),
    )
