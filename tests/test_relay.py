import json

import pytest

from tadaa.cc1101.driver import CC1101Driver
from tadaa.packets.fcs import add_fcs
from tadaa.relay.daemon import RelayDaemon, RelayStats
from tadaa.relay.metrics import addr_str
from tadaa.relay.settings import RelaySettings

from tadaa.cc1101.config import SCAN_CONFIGS

# These tests use generic IEEE 802.15.4 frames: the upstream preset, which accepts their FCS.
LEGACY = next(c for c in SCAN_CONFIGS if c.name == "tado_primary_gfsk_38k4")
PACKET = add_fcs(b"\x41\x88\x05\x34\x12\x01\x00\x02\x00\xAA\xBB")


def test_relay_stats_initial():
    stats = RelayStats()
    d = stats.to_dict()
    assert d["counters"]["relayed"] == 0
    assert d["packets_relayed"] == 0  # old name still there


def test_process_new_packet_is_queued(fake_spi):
    daemon = RelayDaemon(CC1101Driver(spi=fake_spi), LEGACY)
    assert daemon.process_packet(PACKET, rssi_dbm=-70.0) == "queued"


def test_process_duplicate(fake_spi):
    daemon = RelayDaemon(CC1101Driver(spi=fake_spi), LEGACY)
    daemon.process_packet(PACKET, rssi_dbm=-70.0)
    assert daemon.process_packet(PACKET, rssi_dbm=-70.0) == "duplicate"
    assert daemon.stats.counters["duplicates"] == 1


def test_invalid_frame(fake_spi):
    daemon = RelayDaemon(CC1101Driver(spi=fake_spi), LEGACY)
    assert daemon.process_packet(b"\x01", rssi_dbm=-70.0) == "invalid"


def test_tracks_devices_with_readable_addresses(fake_spi):
    daemon = RelayDaemon(CC1101Driver(spi=fake_spi), LEGACY)
    daemon.process_packet(PACKET, rssi_dbm=-70.0)
    devs = {d["addr"]: d for d in daemon.stats.to_dict()["devices"]}
    assert "0002" in devs and devs["0002"]["rx"] == 1
    assert devs["0002"]["pan"] == "1234"
    assert devs["0001"]["to_rx"] == 1


def test_strong_signal_skip(fake_spi):
    daemon = RelayDaemon(CC1101Driver(spi=fake_spi), LEGACY, settings=RelaySettings(rssi_skip_dbm=-50))
    assert daemon.process_packet(PACKET, rssi_dbm=-40.0) == "strong"


def test_addr_str_is_big_endian():
    assert addr_str(b"\x01\x10") == "1001"
    assert addr_str(None) is None


def test_device_table_is_bounded():
    from tadaa.packets.ieee802154 import parse_mac_frame
    from tadaa.relay.metrics import MAX_DEVICES
    stats = RelayStats()
    for i in range(MAX_DEVICES + 20):
        body = b"\x41\x88\x05\x34\x12\x01\x00" + i.to_bytes(2, "little") + b"\xAA"
        stats.track(parse_mac_frame(body), -70, 50, now=float(i))
    assert len(stats.devices) <= MAX_DEVICES


# ------------------------------------------------------------------ settings
def test_settings_validation():
    s = RelaySettings()
    with pytest.raises(ValueError):
        s.update({"duty_limit_pct": 5})
    with pytest.raises(ValueError):
        s.update({"pan_ids": ["zz"]})
    with pytest.raises(ValueError):
        s.update({"nope": 1})
    assert s.update({"pan_ids": ["0x1A2B"], "paused": True})["pan_ids"] == ["1a2b"]


def test_settings_persist(tmp_path):
    p = tmp_path / "s.json"
    s = RelaySettings.load(p)
    s.update({"paused": True, "rssi_skip_dbm": -45})
    assert json.loads(p.read_text())["paused"] is True
    s2 = RelaySettings.load(p)
    assert s2.paused is True and s2.rssi_skip_dbm == -45
