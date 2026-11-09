"""
utils/scan_gateway.py

WebSocket gateway for the party scanner (utils/aba-scan.luau).

This is a separate server from the ABA lookup gateway so the two Roblox
scripts can stay connected at the same time.

protocol
────────
client → bot : {"action": "hello", "token": "..."}
bot → client : {"action": "scan", "id": 1, "users": ["Name", ...]}
client → bot : {"action": "scan_result", "id": 1, "results": [
                   {"user": "Name", "found": true, "leader": "...",
                    "type": "Ranked", "party": "...", "parent": "Lobbies"}
               ]}
bot → client : {"action": "ping"}   /   client → bot : {"action": "pong"}
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from aiohttp import WSMsgType, web

import config

logger = logging.getLogger("discord_app.scan_gateway")

PING_INTERVAL = 25
DEAD_AFTER = 90


class ScanOffline(Exception):
    """No scan client is currently connected."""


class ScanGateway:
    def __init__(self, host: str, port: int, path: str = "/scan", token: str = "") -> None:
        self.host = host
        self.port = port
        self.path = path
        self.token = token

        self._runner: web.AppRunner | None = None
        self._client: web.WebSocketResponse | None = None
        self._pending: dict[int, tuple[asyncio.Future, web.WebSocketResponse]] = {}
        self._next_id = 0
        self._last_recv = 0.0
        self._monitor: asyncio.Task | None = None

    async def start(self) -> None:
        if self._runner is not None:
            return

        app = web.Application()
        app.router.add_get(self.path, self._ws_handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        self._monitor = asyncio.create_task(self._monitor_loop())
        logger.info("scan gateway listening on ws://%s:%s%s", self.host, self.port, self.path)

    async def stop(self) -> None:
        if self._monitor:
            self._monitor.cancel()
            self._monitor = None
        if self._client and not self._client.closed:
            await self._client.close()
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        for fut, _ in self._pending.values():
            if not fut.done():
                fut.set_result({"status": "error", "error": "gateway shutting down"})
        self._pending.clear()

    @property
    def connected(self) -> bool:
        return self._client is not None and not self._client.closed

    async def scan(self, users: list[str], timeout: float = 5.0) -> dict[str, Any]:
        """Ask the Roblox client to look up each username in Inactive/Lobbies."""
        ws = self._client
        if ws is None or ws.closed:
            raise ScanOffline("no scan client connected")

        self._next_id += 1
        req_id = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = (fut, ws)
        try:
            await ws.send_str(json.dumps({
                "action": "scan",
                "id": req_id,
                "users": users,
            }))
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("scan gateway: client did not answer scan %s within %ss", req_id, timeout)
            return {"status": "timeout", "error": "scan client did not respond in time"}
        finally:
            self._pending.pop(req_id, None)

    async def _send(self, payload: dict) -> None:
        ws = self._client
        if ws is None or ws.closed:
            raise ScanOffline("no scan client connected")
        await ws.send_str(json.dumps(payload))

    async def _ws_handler(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(max_msg_size=2**20)
        await ws.prepare(request)

        connected_at = time.monotonic()
        old = self._client
        self._client = ws
        self._last_recv = time.monotonic()
        if old is not None and not old.closed:
            logger.info("scan gateway: displacing previous client")
            await old.close()

        logger.info("scan gateway: roblox client connected (%s)", request.remote)
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    self._last_recv = time.monotonic()
                    self._on_message(msg.data)
                elif msg.type == WSMsgType.ERROR:
                    logger.warning("scan gateway: ws error: %s", ws.exception())
                    break
        finally:
            if self._client is ws:
                self._client = None
            for req_id, (fut, owner) in list(self._pending.items()):
                if owner is ws:
                    self._pending.pop(req_id, None)
                    if not fut.done():
                        fut.set_result({
                            "status": "error",
                            "error": "scan client disconnected",
                        })
            logger.info(
                "scan gateway: roblox client disconnected (lived %.1fs)",
                time.monotonic() - connected_at,
            )
        return ws

    def _on_message(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except ValueError:
            logger.warning("scan gateway: dropping unparseable message")
            return
        if not isinstance(payload, dict):
            return

        action = payload.get("action")
        if action == "hello":
            if self.token and payload.get("token", "") != self.token:
                logger.warning("scan gateway: rejecting client with bad token")
                asyncio.create_task(self._close_client())
            else:
                logger.info("scan gateway: client hello accepted")
            return

        if action == "scan_result":
            try:
                req_id = int(payload.get("id"))
            except (TypeError, ValueError):
                return
            entry = self._pending.get(req_id)
            fut = entry[0] if entry is not None else None
            if fut is None or fut.done():
                logger.info("scan gateway: late result for scan %s ignored", req_id)
                return
            payload.setdefault("status", "ok")
            fut.set_result(payload)
            return

        if action != "pong":
            logger.warning("scan gateway: ignoring message with unknown action %r", action)

    async def _close_client(self) -> None:
        ws = self._client
        if ws is not None and not ws.closed:
            await ws.close()

    async def _monitor_loop(self) -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL)
            ws = self._client
            if ws is None or ws.closed:
                continue
            try:
                await self._send({"action": "ping"})
            except Exception:
                continue
            if time.monotonic() - self._last_recv > DEAD_AFTER:
                logger.info("scan gateway: dropping idle client (no data for %ss)", DEAD_AFTER)
                await ws.close()


gateway: ScanGateway | None = None


def get_gateway() -> ScanGateway:
    global gateway
    if gateway is None:
        gateway = ScanGateway(
            host=str(getattr(config, "SCAN_WS_HOST", "127.0.0.1")),
            port=int(getattr(config, "SCAN_WS_PORT", 8766)),
            token=str(getattr(config, "SCAN_WS_TOKEN", "")),
        )
    return gateway
