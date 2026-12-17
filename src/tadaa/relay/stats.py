"""Local HTTP endpoint of the relay daemon.

GET  /stats     counters, radio state, devices, links, duty cycle
GET  /health    200 if healthy, 503 with the reasons otherwise
GET  /settings  run-time settings
POST /settings  change settings (JSON); only from this machine
"""

from __future__ import annotations

import time

from aiohttp import web

from tadaa.relay.metrics import RelayStats
from tadaa.relay.settings import RelaySettings

#: The loop is considered hung if it has not ticked for this long (s).
LOOP_STALE_S = 15
#: Unhealthy if nothing has been received for this long (s).
NO_RX_UNHEALTHY_S = 900


def health(stats: RelayStats, now: float | None = None) -> tuple[bool, list[str]]:
    now = now or time.time()
    problems = []
    if now - stats.last_tick_at > LOOP_STALE_S:
        problems.append(f"loop stalled for {int(now - stats.last_tick_at)} s")
    last = stats.last_rx_at or stats.started_at
    if now - last > NO_RX_UNHEALTHY_S:
        problems.append(f"nothing received for {int(now - last)} s")
    if stats.radio_state not in ("RX", "RX_END", "RX_RST", "TXRX_SWITCH", "init"):
        problems.append(f"radio in state {stats.radio_state}")
    return not problems, problems


async def handle_stats(request: web.Request) -> web.Response:
    stats: RelayStats = request.app["relay_stats"]
    data = stats.to_dict()
    settings: RelaySettings | None = request.app.get("relay_settings")
    if settings is not None:
        data["settings"] = settings.to_dict()
    ok, problems = health(stats)
    data["healthy"] = ok
    data["problems"] = problems
    return web.json_response(data)


async def handle_health(request: web.Request) -> web.Response:
    ok, problems = health(request.app["relay_stats"])
    return web.json_response({"status": "ok" if ok else "unhealthy", "problems": problems},
                             status=200 if ok else 503)


async def handle_get_settings(request: web.Request) -> web.Response:
    return web.json_response(request.app["relay_settings"].to_dict())


async def handle_post_settings(request: web.Request) -> web.Response:
    if request.remote not in ("127.0.0.1", "::1"):
        return web.json_response({"error": "only from localhost"}, status=403)
    try:
        changes = await request.json()
        if not isinstance(changes, dict):
            raise ValueError("expected a JSON object")
        new = request.app["relay_settings"].update(changes)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(new)


def create_stats_app(stats: RelayStats, settings: RelaySettings | None = None) -> web.Application:
    app = web.Application()
    app["relay_stats"] = stats
    app.router.add_get("/stats", handle_stats)
    app.router.add_get("/health", handle_health)
    if settings is not None:
        app["relay_settings"] = settings
        app.router.add_get("/settings", handle_get_settings)
        app.router.add_post("/settings", handle_post_settings)
    return app
