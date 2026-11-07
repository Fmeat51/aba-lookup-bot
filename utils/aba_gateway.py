"""
utils/aba_gateway.py

WebSocket gateway between the discord bot and the ABA lookup script
(utils/aba-lookup.luau) running in a roblox client.

The roblox client connects out to this server, the bot pushes lookup
requests through it and waits for the result.

protocol
────────
client → bot : {"action": "hello", "token": "..."}                on connect
bot → client : {"action": "lookup", "id": 123, "user": "name or id"}
client → bot : {"action": "result", "id": 123, "status": "ok|timeout|error",
                "data": {...}?, "error": "..."?}
                (large results are split client-side into result_start /
                 result_chunk* / result_end and reassembled here)
bot → client : {"action": "cancel", "id": 123}                (bot timed out)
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

logger = logging.getLogger("discord_app.aba_gateway")

PING_INTERVAL = 25      # seconds between app-level pings
DEAD_AFTER = 90         # drop the client if nothing was received for this long


class GatewayOffline(Exception):
    """No roblox client is currently connected to the gateway."""


class AbaGateway:
    def __init__(self, host: str, port: int, path: str = "/aba", token: str = "") -> None:
        self.host = host
        self.port = port
        self.path = path
        self.token = token

        self._runner: web.AppRunner | None = None
        self._client: web.WebSocketResponse | None = None
        # req_id -> (future, client that received the request)
        self._pending: dict[int, tuple[asyncio.Future, web.WebSocketResponse]] = {}
        self._buffers: dict[int, dict] = {}   # chunked-result reassembly
        self._next_id = 0
        self._last_recv = 0.0
        self._monitor: asyncio.Task | None = None

    # ── lifecycle ───────────────────────────────────────────────────────────
    async def start(self) -> None:
        """Start the websocket server (idempotent)."""
        if self._runner is not None:
            return

        app = web.Application()
        app.router.add_get(self.path, self._ws_handler)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()
        self._monitor = asyncio.create_task(self._monitor_loop())
        logger.info("aba gateway listening on ws://%s:%s%s", self.host, self.port, self.path)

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
        self._buffers.clear()

    @property
    def connected(self) -> bool:
        return self._client is not None and not self._client.closed

    # ── requests ────────────────────────────────────────────────────────────
    async def request(self, user: str, timeout: float = 15.0) -> dict[str, Any]:
        """
        Ask the roblox client to look up a user.

        Returns the raw response payload dict:
          {"status": "ok", "data": {...}}
          {"status": "timeout"}
          {"status": "timeout", "error": "..."}   (gateway-side wait timeout)
          {"status": "error",  "error": "..."}

        Raises GatewayOffline when no client is connected.
        """
        ws = self._client
        if ws is None or ws.closed:
            raise GatewayOffline("no roblox client connected")

        self._next_id += 1
        req_id = self._next_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = (fut, ws)

        try:
            logger.info("aba gateway: sending lookup %s (%r)", req_id, user)
            await ws.send_str(json.dumps({"action": "lookup", "id": req_id, "user": user}))
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("aba gateway: client did not answer lookup %s within %ss", req_id, timeout)
            # tell the client to drop the job if it is still queued
            try:
                await self._send({"action": "cancel", "id": req_id})
            except Exception:
                pass
            return {"status": "timeout", "error": "client did not respond in time"}
        finally:
            self._pending.pop(req_id, None)

    # ── internals ───────────────────────────────────────────────────────────
    async def _send(self, payload: dict) -> None:
        ws = self._client
        if ws is None or ws.closed:
            raise GatewayOffline("no roblox client connected")
        await ws.send_str(json.dumps(payload))

    async def _ws_handler(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse(max_msg_size=2**23)  # lookups can be big
        await ws.prepare(request)

        connected_at = time.monotonic()
        old = self._client
        self._client = ws
        self._last_recv = time.monotonic()
        if old is not None and not old.closed:
            logger.info("aba gateway: displacing previous client")
            await old.close()

        logger.info("aba gateway: roblox client connected (%s)", request.remote)

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    self._last_recv = time.monotonic()
                    await self._on_message(msg.data)
                elif msg.type == WSMsgType.ERROR:
                    logger.warning("aba gateway: ws error: %s", ws.exception())
                    break
        finally:
            if self._client is ws:
                self._client = None
            # don't leave the bot waiting on requests this client never answered
            for req_id, (fut, owner) in list(self._pending.items()):
                if owner is ws:
                    self._pending.pop(req_id, None)
                    if not fut.done():
                        fut.set_result({"status": "error",
                                        "error": "roblox client disconnected during lookup"})
            self._buffers.clear()
            logger.info("aba gateway: roblox client disconnected (lived %.1fs)",
                        time.monotonic() - connected_at)

        return ws

    async def _on_message(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except ValueError:
            logger.warning("aba gateway: dropping unparseable message (%d bytes): %s",
                           len(raw), raw[:120])
            return
        if not isinstance(payload, dict):
            return

        action = payload.get("action")

        if action == "hello":
            if self.token and payload.get("token", "") != self.token:
                logger.warning("aba gateway: rejecting client with bad token")
                await self._close_client()
            else:
                logger.info("aba gateway: client hello accepted")
            return

        # ── chunked results (large payloads are split by the client) ────────
        if action == "result_start":
            try:
                req_id = int(payload.get("id"))
                total = int(payload.get("total", 0))
            except (TypeError, ValueError):
                return
            self._buffers[req_id] = {"total": total, "parts": {}}
            logger.info("aba gateway: result %s incoming (%s chunks)", req_id, total)
            return

        if action == "result_chunk":
            try:
                req_id = int(payload.get("id"))
                index = int(payload.get("index"))
            except (TypeError, ValueError):
                return
            buffer = self._buffers.get(req_id)
            if buffer is not None:
                buffer["parts"][index] = str(payload.get("data", ""))
            return

        if action == "result_end":
            try:
                req_id = int(payload.get("id"))
            except (TypeError, ValueError):
                return
            buffer = self._buffers.pop(req_id, None)
            if buffer is None:
                return
            try:
                payload = json.loads("".join(
                    buffer["parts"][i] for i in sorted(buffer["parts"])
                ))
            except ValueError:
                logger.warning("aba gateway: result for request %s was incomplete or corrupt", req_id)
                self._resolve(req_id, {"status": "error",
                                       "error": "client sent a corrupt/incomplete result"})
                return
            action = "result"

        if action == "result":
            try:
                req_id = int(payload.get("id"))
            except (TypeError, ValueError):
                return
            entry = self._pending.get(req_id)
            fut = entry[0] if entry is not None else None
            if fut is None or fut.done():
                logger.info("aba gateway: late result for request %s ignored (status=%s)",
                            req_id, payload.get("status"))
            else:
                logger.info("aba gateway: result for request %s (status=%s)",
                            req_id, payload.get("status"))
            self._resolve(req_id, payload)
            return

        if action != "pong":
            logger.warning("aba gateway: ignoring message with unknown action %r", action)
        # liveness is tracked via _last_recv

    def _resolve(self, req_id: int, payload: dict) -> None:
        entry = self._pending.pop(req_id, None)
        if entry is not None:
            fut, _ = entry
            if not fut.done():
                fut.set_result(payload)

    async def _close_client(self) -> None:
        ws = self._client
        if ws is not None and not ws.closed:
            await ws.close()

    async def _monitor_loop(self) -> None:
        """App-level keepalive: ping the client, drop it if it goes quiet."""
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
                logger.info("aba gateway: dropping idle client (no data for %ss)", DEAD_AFTER)
                await ws.close()


gateway: AbaGateway | None = None


def get_gateway() -> AbaGateway:
    """Module-level singleton so the connection survives cog reloads."""
    global gateway
    if gateway is None:
        gateway = AbaGateway(
            host=str(getattr(config, "ABA_WS_HOST", "0.0.0.0")),
            port=int(getattr(config, "ABA_WS_PORT", 8765)),
            token=str(getattr(config, "ABA_WS_TOKEN", "")),
        )
    return gateway
