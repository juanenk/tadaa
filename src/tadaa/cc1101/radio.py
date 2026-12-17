"""Packet-level CC1101 operations shared by the relay and the sniffer.

Fixes three problems of the original code:

* Packets were read as soon as the first byte reached the RX FIFO, while
  the rest of the packet was still on the air (a 30-byte frame takes ~6 ms
  at 38.4 kBaud). ``read_packet`` now drains the FIFO as bytes arrive,
  never empties it before the packet is complete (CC1101 errata), and
  supports frames larger than the 64-byte FIFO.
* After a packet the chip went to IDLE (MCSM1 default) and only went back
  to RX after a retransmission: a duplicate left the radio deaf forever.
  ``configure`` makes the chip stay in RX, and ``ensure_rx`` recovers from
  any unexpected state (IDLE, FIFO overflow, TX underflow...).
* The frequency synthesizer was never calibrated (MCSM0 default).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from tadaa.cc1101.config import RadioConfig
from tadaa.cc1101.registers import (
    ConfigReg,
    StatusReg,
    Strobe,
    MarcState,
    FIFO_SIZE,
    IOCFG_SYNC_TO_EOP,
    MCSM0_AUTOCAL,
    MCSM1_STAY_IN_RX,
    PA_868_10DBM,
    PKTCTRL0_VARIABLE_LENGTH,
    PKTCTRL0_CRC_EN,
    PKTCTRL1_APPEND_STATUS,
    XTAL_FREQ_HZ,
)

#: Largest frame accepted (IEEE 802.15.4 aMaxPHYPacketSize).
MAX_FRAME_LEN = 127

#: States in which the chip is (or is about to be) receiving.
RX_STATES = {
    MarcState.RX, MarcState.RX_END, MarcState.RX_RST,
    MarcState.TXRX_SWITCH, MarcState.FS_LOCK, MarcState.IFADCON,
    MarcState.STARTCAL, MarcState.BWBOOST, MarcState.ENDCAL,
    MarcState.VCOON, MarcState.REGON, MarcState.VCOON_MC, MarcState.REGON_MC,
    MarcState.MANCAL,
}
#: States in which a transmission is still in progress.
TX_STATES = {MarcState.TX, MarcState.TX_END, MarcState.FSTXON, MarcState.RXTX_SWITCH}


def state_name(marcstate: int) -> str:
    try:
        return MarcState(marcstate).name
    except ValueError:
        return f"0x{marcstate:02X}"


@dataclass
class RxPacket:
    raw: bytes
    rssi_dbm: float
    lqi: int
    crc_ok: bool = False
    #: Demodulator's estimate of how far the sender is from our frequency (Hz).
    freq_off_hz: int = 0


class RxError(Exception):
    """A packet was lost; ``kind`` says why (overflow, timeout, bad_length)."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def configure(driver, cfg: RadioConfig, *, pa: int = PA_868_10DBM, reset: bool = True) -> None:
    """Program every register the relay depends on.

    Values not derived from *cfg* follow TI SmartRF Studio for 868 MHz,
    38.4 kBaud GFSK (IF, AGC, frequency compensation, synthesizer and test
    registers), instead of leaving the chip's power-on defaults.
    """
    if reset:
        driver.reset()
        time.sleep(0.002)  # crystal start-up after SRES

    w = driver.write_register
    w(ConfigReg.IOCFG0, IOCFG_SYNC_TO_EOP)
    w(ConfigReg.FIFOTHR, 0x07)
    w(ConfigReg.PKTLEN, MAX_FRAME_LEN)
    w(ConfigReg.PKTCTRL1, PKTCTRL1_APPEND_STATUS)
    # Chip CRC on: Tado's own radio is a CC110L, whose packet handler appends this CRC.
    # On RX the chip checks it (CRC_OK) and drops it; on TX it appends it again, so a
    # relayed frame is byte-identical on air. Harmless if a sender does not use it.
    w(ConfigReg.PKTCTRL0, PKTCTRL0_VARIABLE_LENGTH | PKTCTRL0_CRC_EN)
    w(ConfigReg.CHANNR, 0x00)
    w(ConfigReg.FSCTRL1, 0x06)
    w(ConfigReg.FSCTRL0, 0x00)

    driver.set_frequency_hz(cfg.frequency_hz)

    drate_m, drate_e = cfg.calc_data_rate_regs()
    w(ConfigReg.MDMCFG4, (cfg.calc_bandwidth_reg() << 4) | (drate_e & 0x0F))
    w(ConfigReg.MDMCFG3, drate_m)
    # Modulation bits + sync word qualifier (Tado: 30/32, the sync word sent twice).
    w(ConfigReg.MDMCFG2, cfg.modulation | (cfg.sync_mode & 0x07))
    w(ConfigReg.MDMCFG1, 0x22)  # 4 preamble bytes, CHANSPC_E=2
    w(ConfigReg.MDMCFG0, 0xF8)
    dev_m, dev_e = cfg.calc_deviation_regs()
    w(ConfigReg.DEVIATN, ((dev_e & 0x07) << 4) | (dev_m & 0x07))

    w(ConfigReg.MCSM1, MCSM1_STAY_IN_RX)
    w(ConfigReg.MCSM0, MCSM0_AUTOCAL)
    w(ConfigReg.FOCCFG, 0x16)
    w(ConfigReg.BSCFG, 0x6C)
    w(ConfigReg.AGCCTRL2, 0x43)
    w(ConfigReg.AGCCTRL1, 0x40)
    w(ConfigReg.AGCCTRL0, 0x91)
    w(ConfigReg.FREND1, 0x56)
    w(ConfigReg.FREND0, 0x10)
    w(ConfigReg.FSCAL3, 0xE9)
    w(ConfigReg.FSCAL2, 0x2A)
    w(ConfigReg.FSCAL1, 0x00)
    w(ConfigReg.FSCAL0, 0x1F)
    w(ConfigReg.TEST2, 0x81)
    w(ConfigReg.TEST1, 0x35)
    w(ConfigReg.TEST0, 0x09)

    w(ConfigReg.SYNC1, (cfg.sync_word >> 8) & 0xFF)
    w(ConfigReg.SYNC0, cfg.sync_word & 0xFF)

    driver.write_patable(bytes([pa]))

    driver.strobe(Strobe.SIDLE)
    driver.strobe(Strobe.SCAL)
    _wait_state(driver, {MarcState.IDLE}, 0.01)
    driver.strobe(Strobe.SFRX)
    driver.strobe(Strobe.SFTX)
    driver.strobe(Strobe.SRX)


def chip_info(driver) -> tuple[int, int]:
    """Return (PARTNUM, VERSION). A CC1101 answers (0x00, 0x14 or 0x04)."""
    return (driver.read_status_register(StatusReg.PARTNUM),
            driver.read_status_register(StatusReg.VERSION))


def chip_present(driver) -> bool:
    part, version = chip_info(driver)
    # 0x00/0xFF everywhere = nothing on the SPI bus.
    return part == 0x00 and version not in (0x00, 0xFF)


def ensure_rx(driver) -> str | None:
    """Make sure the chip is listening.

    Returns None if it already was, otherwise the name of the state it was
    stuck in (after flushing both FIFOs and strobing SRX).
    """
    st = driver.get_marcstate()
    if st in RX_STATES:
        return None
    restart_rx(driver)
    return state_name(st)


def restart_rx(driver) -> None:
    driver.strobe(Strobe.SIDLE)
    _wait_state(driver, {MarcState.IDLE}, 0.005)
    driver.strobe(Strobe.SFRX)
    driver.strobe(Strobe.SFTX)
    driver.strobe(Strobe.SRX)


def read_packet(driver, *, timeout_s: float = 0.06, max_len: int = MAX_FRAME_LEN,
                poll_s: float = 0.0003) -> RxPacket | None:
    """Read one complete packet from the RX FIFO.

    Returns None when the FIFO is empty. Raises RxError when a packet was
    started but lost (the FIFO is flushed and RX restarted in that case).
    The timeout covers the air time of a maximum-size frame (~28 ms at
    38.4 kBaud) with margin.
    """
    n, overflow = driver.get_rx_fifo_status()
    if overflow:
        restart_rx(driver)
        raise RxError("overflow")
    if n == 0:
        return None

    length = driver.read_rx_fifo(1)[0]
    if length == 0 or length > max_len:
        restart_rx(driver)
        raise RxError("bad_length")

    need = length + 2  # payload + RSSI + LQI/CRC_OK status bytes
    buf = bytearray()
    deadline = time.monotonic() + timeout_s
    while len(buf) < need:
        n, overflow = driver.get_rx_fifo_status()
        if overflow:
            restart_rx(driver)
            raise RxError("overflow")
        remaining = need - len(buf)
        if n >= remaining:
            take = remaining          # whole packet received: safe to drain
        else:
            take = n - 1              # errata: never empty the FIFO mid-packet
        if take > 0:
            buf += driver.read_rx_fifo(take)
            continue
        if time.monotonic() > deadline:
            restart_rx(driver)
            raise RxError("timeout")
        time.sleep(poll_s)

    raw = bytes(buf[:length])
    rssi = driver.rssi_to_dbm(buf[length])
    lqi = buf[length + 1] & 0x7F
    crc_ok = bool(buf[length + 1] & 0x80)
    fe = driver.read_status_register(StatusReg.FREQEST)
    fe = fe - 256 if fe > 127 else fe
    return RxPacket(raw=raw, rssi_dbm=rssi, lqi=lqi, crc_ok=crc_ok,
                    freq_off_hz=round(fe * XTAL_FREQ_HZ / 2**14))


def airtime_s(frame_len: int, baud: int, preamble_bytes: int = 4) -> float:
    """On-air time of one transmitted frame: preamble + sync + length + payload + chip CRC."""
    return (preamble_bytes + 4 + 1 + frame_len + 2) * 8 / baud  # sync counted twice (30/32 mode)


def transmit(driver, raw: bytes, *, baud: int, poll_s: float = 0.0005) -> None:
    """Send one frame and return to RX. Raises RuntimeError on failure.

    The chip is put in IDLE first (anything half-received is discarded),
    so STX is unconditional. Frames longer than the FIFO are streamed in.
    """
    if not raw or len(raw) > MAX_FRAME_LEN:
        raise ValueError(f"frame length {len(raw)} out of range")
    driver.strobe(Strobe.SIDLE)
    _wait_state(driver, {MarcState.IDLE}, 0.005)
    driver.strobe(Strobe.SFRX)
    driver.strobe(Strobe.SFTX)

    data = bytes([len(raw)]) + raw
    first = data[:FIFO_SIZE]
    rest = data[FIFO_SIZE:]
    driver.write_tx_fifo(first)
    driver.strobe(Strobe.STX)

    deadline = time.monotonic() + airtime_s(len(raw), baud) * 2 + 0.05
    while rest:
        n, underflow = driver.get_tx_fifo_status()
        if underflow:
            restart_rx(driver)
            raise RuntimeError("TX FIFO underflow")
        free = FIFO_SIZE - n - 1
        if free > 0:
            driver.write_tx_fifo(rest[:free])
            rest = rest[free:]
        elif time.monotonic() > deadline:
            restart_rx(driver)
            raise RuntimeError("TX stalled")
        else:
            time.sleep(poll_s)

    # Wait until the chip is seen transmitting (after calibration), then until
    # it leaves TX. TXOFF_MODE sends it back to RX by itself.
    started = len(data) > FIFO_SIZE
    start_deadline = time.monotonic() + 0.01
    while True:
        st = driver.get_marcstate()
        if st == MarcState.TXFIFO_UNDERFLOW:
            restart_rx(driver)
            raise RuntimeError("TX FIFO underflow")
        if st in TX_STATES:
            started = True
        elif started:
            if st not in RX_STATES:
                restart_rx(driver)
            return
        elif time.monotonic() > start_deadline:
            restart_rx(driver)
            raise RuntimeError(f"TX did not start (state {state_name(st)})")
        if time.monotonic() > deadline:
            restart_rx(driver)
            raise RuntimeError(f"TX did not finish (state {state_name(st)})")
        time.sleep(poll_s)


def _wait_state(driver, states: set[int], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if driver.get_marcstate() in states:
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.0002)
