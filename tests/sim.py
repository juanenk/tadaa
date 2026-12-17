"""Time-accurate CC1101 simulator for tests.

Unlike ``conftest.FakeSpiDev`` (which hands over a whole packet at once),
bytes arrive in the RX FIFO at the real data rate, the chip follows its
state machine (MCSM1 RXOFF/TXOFF, overflow, underflow) and a virtual clock
replaces ``time.monotonic``/``time.sleep``, so tests are fast and exact.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from tadaa.cc1101.registers import MarcState

SPI_BYTE_S = 16e-6          # ~500 kHz SPI
PREAMBLE_SYNC_BYTES = 6


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def time(self) -> float:
        return 1_700_000_000.0 + self.t

    def sleep(self, s: float) -> None:
        self.t += max(s, 0.0)

    def strftime(self, *a, **k) -> str:
        return "sim"


@dataclass
class AirPacket:
    start: float
    raw: bytes
    rssi_raw: int = 0xD0   # -98/2-74 ... any value
    delivered: int = 0     # bytes of (len+raw) already put in the FIFO
    done: bool = False
    heard: bool | None = None
    crc_ok: bool = False   # chip CRC_OK bit the receiver reports (sender used the CC1101 CRC)


@dataclass
class SimCC1101:
    clock: Clock
    baud: int = 38_400
    regs: dict[int, int] = field(default_factory=dict)
    state: int = MarcState.IDLE
    rx_fifo: bytearray = field(default_factory=bytearray)
    tx_fifo: bytearray = field(default_factory=bytearray)
    air: list[AirPacket] = field(default_factory=list)
    sent: list[bytes] = field(default_factory=list)
    tx_end: float | None = None
    tx_data_start: float = 0.0
    tx_len: int = 0
    tx_buf: bytearray = field(default_factory=bytearray)
    present: bool = True
    xfers: int = 0

    def __post_init__(self) -> None:
        self._reset()

    # -------------------------------------------------------------- public helpers
    def send_on_air(self, raw: bytes, at: float | None = None, rssi_raw: int = 0xD0, crc_ok: bool = False) -> AirPacket:
        p = AirPacket(start=self.clock.t if at is None else at, raw=raw, rssi_raw=rssi_raw, crc_ok=crc_ok)
        self.air.append(p)
        return p

    def byte_s(self) -> float:
        return 8 / self.baud

    # -------------------------------------------------------------- spidev API
    mode = 0
    max_speed_hz = 0

    def open(self, *_):
        pass

    def close(self):
        pass

    def xfer2(self, data: list[int]) -> list[int]:
        self.xfers += 1
        self.clock.t += SPI_BYTE_S * len(data)
        self._advance()
        if not self.present:
            return [0] * len(data)
        hdr = data[0]
        addr = hdr & 0x3F
        read = bool(hdr & 0x80)
        burst = bool(hdr & 0x40)
        status = 0x0F
        if len(data) == 1:
            self._strobe(addr)
            return [status]
        if addr == 0x3F:
            if read:
                out = []
                for _ in range(len(data) - 1):
                    if self.rx_fifo:
                        out.append(self.rx_fifo.pop(0))
                    else:
                        out.append(0xEE)  # garbage when read empty
                return [status] + out
            for b in data[1:]:
                if self.state in (MarcState.TX,) and self.tx_end is not None:
                    self.tx_buf.append(b)
                else:
                    self.tx_fifo.append(b)
            return [status] + [0] * (len(data) - 1)
        if addr == 0x3E:
            return [status] + [0] * (len(data) - 1)
        if read and burst and addr >= 0x30:
            return [status, self._status_reg(addr)]
        if read:
            return [status, self.regs.get(addr, 0)]
        self.regs[addr] = data[1]
        return [status, 0]

    # -------------------------------------------------------------- internals
    def _reset(self) -> None:
        self.regs = {0x17: 0x30, 0x18: 0x04, 0x06: 0xFF}
        self.state = MarcState.IDLE
        self.rx_fifo.clear()
        self.tx_fifo.clear()

    def _rxoff(self) -> int:
        return (self.regs.get(0x17, 0x30) >> 2) & 0x3

    def _txoff(self) -> int:
        return self.regs.get(0x17, 0x30) & 0x3

    def _strobe(self, s: int) -> None:
        if s == 0x30:
            self._reset()
        elif s == 0x34:  # SRX
            if self.state in (MarcState.IDLE, MarcState.RX):
                self.state = MarcState.RX
        elif s == 0x35:  # STX
            if self.state in (MarcState.IDLE, MarcState.RX):
                self._start_tx()
        elif s == 0x36:  # SIDLE
            self.state = MarcState.IDLE
            self.tx_end = None
        elif s == 0x3A:  # SFRX
            if self.state in (MarcState.IDLE, MarcState.RXFIFO_OVERFLOW):
                self.rx_fifo.clear()
                if self.state == MarcState.RXFIFO_OVERFLOW:
                    self.state = MarcState.IDLE
        elif s == 0x3B:  # SFTX
            if self.state in (MarcState.IDLE, MarcState.TXFIFO_UNDERFLOW):
                self.tx_fifo.clear()
                if self.state == MarcState.TXFIFO_UNDERFLOW:
                    self.state = MarcState.IDLE

    def _start_tx(self) -> None:
        if not self.tx_fifo:
            self.state = MarcState.TXFIFO_UNDERFLOW
            return
        self.tx_len = self.tx_fifo[0]
        self.tx_buf = bytearray(self.tx_fifo)
        self.tx_fifo.clear()
        self.state = MarcState.TX
        self.tx_data_start = self.clock.t + 0.0008 + PREAMBLE_SYNC_BYTES * self.byte_s()
        self.tx_end = self.tx_data_start + (1 + self.tx_len) * self.byte_s()

    def _tx_sent(self) -> int:
        return max(0, min(self.tx_len + 1, int((self.clock.t - self.tx_data_start) / self.byte_s())))

    def _status_reg(self, addr: int) -> int:
        if addr == 0x30:
            return 0x00
        if addr == 0x31:
            return 0x14
        if addr == 0x35:
            return int(self.state)
        if addr == 0x3B:
            return min(len(self.rx_fifo), 0x7F) | (0x80 if self.state == MarcState.RXFIFO_OVERFLOW else 0)
        if addr == 0x3A:
            if self.state == MarcState.TX:
                return min(len(self.tx_buf) - self._tx_sent(), 0x7F)
            return min(len(self.tx_fifo), 0x7F) | (0x80 if self.state == MarcState.TXFIFO_UNDERFLOW else 0)
        if addr == 0x38:
            return 0x01 if self._receiving() else 0x00
        return 0

    def _receiving(self) -> bool:
        return any(p.heard and not p.done for p in self.air)

    def _advance(self) -> None:
        now = self.clock.t
        if self.state == MarcState.TX and self.tx_end is not None:
            # Streaming: underflow if the radio needs a byte that was not written yet.
            if len(self.tx_buf) < self.tx_len + 1 and self._tx_sent() >= len(self.tx_buf):
                self.state = MarcState.TXFIFO_UNDERFLOW
                self.tx_end = None
                return
            if now >= self.tx_end:
                self.sent.append(bytes(self.tx_buf[1:1 + self.tx_len]))
                self.tx_end = None
                self.state = MarcState.RX if self._txoff() == 3 else MarcState.IDLE
        bs = self.byte_s()
        for p in self.air:
            if p.done:
                continue
            first_byte_at = p.start + PREAMBLE_SYNC_BYTES * bs
            if p.heard is None:
                if now < first_byte_at:
                    continue
                p.heard = self.state == MarcState.RX
                if not p.heard:
                    p.done = True
                    continue
            if self.state != MarcState.RX:
                p.done = True  # receiver left RX mid-packet: lost
                continue
            data = bytes([len(p.raw)]) + p.raw
            arrived = min(len(data), int((now - first_byte_at) / bs) + 1)
            while p.delivered < arrived:
                self._push(data[p.delivered])
                p.delivered += 1
                if self.state == MarcState.RXFIFO_OVERFLOW:
                    p.done = True
                    break
            if not p.done and p.delivered == len(data) and now >= first_byte_at + len(data) * bs:
                self._push(p.rssi_raw)
                self._push((0x80 if p.crc_ok else 0) | 0x30)
                p.done = True
                if self.state == MarcState.RX and self._rxoff() == 0:
                    self.state = MarcState.IDLE

    def _push(self, b: int) -> None:
        if len(self.rx_fifo) >= 64:
            self.state = MarcState.RXFIFO_OVERFLOW
            return
        self.rx_fifo.append(b)
