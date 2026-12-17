import time

import pytest

from tadaa.relay.metrics import RelayStats
from tadaa.relay.settings import RelaySettings
from tadaa.relay.stats import create_stats_app, health


@pytest.fixture
def relay_stats():
    stats = RelayStats()
    stats.counters["relayed"] = 42
    stats.counters["duplicates"] = 3
    stats.last_rssi = -68.5
    stats.last_rx_at = time.time()
    stats.radio_state = "RX"
    return stats


@pytest.mark.asyncio
async def test_stats_endpoint(aiohttp_client, relay_stats):
    client = await aiohttp_client(create_stats_app(relay_stats, RelaySettings()))
    resp = await client.get("/stats")
    assert resp.status == 200
    data = await resp.json()
    assert data["counters"]["relayed"] == 42
    assert data["packets_relayed"] == 42
    assert data["healthy"] is True
    assert data["settings"]["duty_limit_pct"] == 0.9


@pytest.mark.asyncio
async def test_health_ok(aiohttp_client, relay_stats):
    client = await aiohttp_client(create_stats_app(relay_stats))
    resp = await client.get("/health")
    assert resp.status == 200
    assert (await resp.json())["status"] == "ok"


@pytest.mark.asyncio
async def test_health_reports_deaf_radio(aiohttp_client, relay_stats):
    relay_stats.last_rx_at = time.time() - 3600
    client = await aiohttp_client(create_stats_app(relay_stats))
    resp = await client.get("/health")
    assert resp.status == 503
    assert "nothing received" in (await resp.json())["problems"][0]


def test_health_reports_stuck_state(relay_stats):
    relay_stats.radio_state = "TXFIFO_UNDERFLOW"
    ok, problems = health(relay_stats)
    assert not ok and "TXFIFO_UNDERFLOW" in problems[0]


@pytest.mark.asyncio
async def test_post_settings(aiohttp_client, relay_stats):
    settings = RelaySettings()
    client = await aiohttp_client(create_stats_app(relay_stats, settings))
    resp = await client.post("/settings", json={"paused": True})
    assert resp.status == 200
    assert settings.paused is True
    resp = await client.post("/settings", json={"duty_limit_pct": 50})
    assert resp.status == 400
