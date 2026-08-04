"""Real HTTP boundary: aiohttp server on loopback, temp registry/SQLite/token.

No mocks. Every test talks to an actual socket. Background loops run with
hour-long intervals so tests drive reconciliation through the deterministic
service hooks (``poll_registry_once``) instead of sleeping.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import aiohttp
import pytest
from conftest import REGISTRY_FIXTURE, source_entry, write_registry

from ghost_deck.server import DeckServer, serve_until_signal, start_server
from ghost_deck.service import DeckService
from ghost_deck.store import DeckStore

TOKEN = "test-token-abcdef0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

RUN_B = "run-00000000-0000-4000-8000-0000000000b1"
RUN_C = "run-00000000-0000-4000-8000-0000000000c1"


@dataclass
class Ctx:
    server: DeckServer
    registry: Path
    session: aiohttp.ClientSession
    base: str

    @property
    def service(self) -> DeckService:
        return self.server.service

    def url(self, path: str) -> str:
        return self.base + path


class Starter(Protocol):
    async def __call__(
        self,
        *,
        heartbeat: float = 3600.0,
        entries: dict[str, dict[str, object]] | None = None,
    ) -> Ctx: ...


@pytest.fixture()
async def start(tmp_path: Path) -> AsyncIterator[Starter]:
    started: list[tuple[Ctx, DeckStore]] = []

    async def _start(
        *,
        heartbeat: float = 3600.0,
        entries: dict[str, dict[str, object]] | None = None,
    ) -> Ctx:
        registry = tmp_path / "registry.json"
        if entries is None:
            shutil.copy(REGISTRY_FIXTURE, registry)
        else:
            write_registry(registry, entries)
        store = DeckStore.open(tmp_path / "state" / "deck.sqlite3")
        server = await start_server(
            store=store,
            registry_path=registry,
            token=TOKEN,
            port=0,
            poll_interval=3600.0,
            sweep_interval=3600.0,
            heartbeat=heartbeat,
        )
        session = aiohttp.ClientSession()
        ctx = Ctx(
            server=server,
            registry=registry,
            session=session,
            base=f"http://127.0.0.1:{server.port}",
        )
        started.append((ctx, store))
        return ctx

    yield _start

    for ctx, store in reversed(started):
        await ctx.session.close()
        await ctx.server.stop()
        store.close()


async def read_sse_block(resp: aiohttp.ClientResponse, timeout: float = 10.0) -> dict[str, str]:
    """One complete SSE block (event or comment), bounded by an outer timeout."""
    fields: dict[str, str] = {}
    async with asyncio.timeout(timeout):
        while True:
            raw = await resp.content.readline()
            if not raw:
                raise AssertionError("SSE stream ended unexpectedly")
            line = raw.decode("utf-8")
            if line in ("\n", "\r\n"):
                if fields:
                    return fields
                continue
            if line.startswith(":"):
                fields["comment"] = line[1:].strip()
            else:
                key, _, value = line.rstrip("\r\n").partition(":")
                fields[key] = value.lstrip(" ")


def snapshot_data(block: dict[str, str]) -> dict[str, Any]:
    assert block.get("event") == "snapshot", block
    data: dict[str, Any] = json.loads(block["data"])
    return data


# -- auth ---------------------------------------------------------------------

ENDPOINTS = [
    ("GET", "/v1/snapshot"),
    ("GET", "/v1/stream"),
    ("GET", "/v1/health"),
    ("POST", "/v1/sessions/some-uid/ack"),
]

BAD_AUTH_HEADERS: list[dict[str, str]] = [
    {},  # missing entirely
    {"Authorization": f"Bearer {TOKEN}x"},  # wrong token
    {"Authorization": f"Bearer x{TOKEN}"},
    {"Authorization": "Bearer"},  # malformed: no credential
    {"Authorization": f"Basic {TOKEN}"},  # wrong scheme
    {"Authorization": TOKEN},  # bare token
]


async def test_unauthenticated_requests_rejected_identically(start: Starter) -> None:
    ctx = await start()
    bodies: set[str] = set()

    for method, path in ENDPOINTS:
        for headers in BAD_AUTH_HEADERS:
            async with ctx.session.request(method, ctx.url(path), headers=headers) as resp:
                assert resp.status == 401, (method, path, headers)
                assert resp.headers["WWW-Authenticate"] == "Bearer"
                assert resp.headers["Cache-Control"] == "no-store"
                assert resp.content_type == "application/json"
                bodies.add(await resp.text())

    assert len(bodies) == 1  # indistinguishable rejections
    assert TOKEN not in next(iter(bodies))


async def test_correct_token_authorizes_every_endpoint(start: Starter) -> None:
    ctx = await start()

    async with ctx.session.get(ctx.url("/v1/health"), headers=AUTH) as resp:
        assert resp.status == 200
    async with ctx.session.get(ctx.url("/v1/snapshot"), headers=AUTH) as resp:
        assert resp.status == 200
    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        assert resp.status == 200
        assert snapshot_data(await read_sse_block(resp))["revision"] == 1
    async with ctx.session.post(ctx.url("/v1/sessions/no-such-uid/ack"), headers=AUTH) as resp:
        assert resp.status == 404  # authorized; the uid simply is not active
        assert (await resp.json())["result"] == "not_active"


async def test_unknown_path_is_404_only_with_valid_auth(start: Starter) -> None:
    ctx = await start()

    async with ctx.session.get(ctx.url("/v1/nope")) as resp:
        assert resp.status == 401  # auth first: unknown paths are not revealed
    async with ctx.session.get(ctx.url("/v1/nope"), headers=AUTH) as resp:
        assert resp.status == 404
        assert resp.headers["Cache-Control"] == "no-store"


async def test_token_never_appears_in_logs(
    start: Starter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    ctx = await start(entries={"done": source_entry(status="completed")})

    async with ctx.session.get(ctx.url("/v1/snapshot"), headers=AUTH) as resp:
        uid = (await resp.json())["slots"][0]["uid"]
    await ctx.session.post(ctx.url(f"/v1/sessions/{uid}/ack"), headers=AUTH)
    await ctx.session.get(ctx.url("/v1/snapshot"))  # failed auth attempt

    assert TOKEN not in caplog.text


# -- snapshot and health ------------------------------------------------------


async def test_snapshot_endpoint_shape_sanitization_and_headers(start: Starter) -> None:
    ctx = await start()  # full sanitized v0.6.0 fixture

    async with ctx.session.get(ctx.url("/v1/snapshot"), headers=AUTH) as resp:
        assert resp.status == 200
        assert resp.content_type == "application/json"
        assert resp.headers["Cache-Control"] == "no-store"
        payload = await resp.text()

    snapshot = json.loads(payload)
    assert snapshot["protocol_version"] == 1
    assert snapshot["revision"] == 1
    assert [slot["slot"] for slot in snapshot["slots"]] == [1, 2, 3, 4]
    assert snapshot["health"]["registry"] == "ok"
    # Sanitization holds across the wire: no prompts, paths, or raw payloads.
    assert "EXAMPLE-PROMPT-PREFIX" not in payload
    assert '"task"' not in payload
    assert "/home/example" not in payload
    assert "session_key" not in payload


async def test_health_is_narrow(start: Starter) -> None:
    ctx = await start()

    async with ctx.session.get(ctx.url("/v1/health"), headers=AUTH) as resp:
        assert resp.status == 200
        assert resp.headers["Cache-Control"] == "no-store"
        body = await resp.json()

    assert body == {
        "service": "ok",
        "protocol_version": 1,
        "revision": 1,
        "registry": "ok",
    }


# -- SSE ----------------------------------------------------------------------


async def test_sse_initial_snapshot_on_connect(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        assert resp.status == 200
        assert resp.headers["Content-Type"].startswith("text/event-stream")
        assert resp.headers["Cache-Control"] == "no-store"
        block = await read_sse_block(resp)

    data = snapshot_data(block)
    assert data["revision"] == 1
    assert block["id"] == "1"
    assert [slot["handle"] for slot in data["slots"]] == ["a"]


async def test_sse_revision_change_delivers_complete_snapshot(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        assert snapshot_data(await read_sse_block(resp))["revision"] == 1

        write_registry(
            ctx.registry,
            {"a": source_entry(), "b": source_entry(latest_run_id=RUN_B)},
        )
        assert ctx.service.poll_registry_once() is True

        data = snapshot_data(await read_sse_block(resp))
        assert data["revision"] == 2
        # Complete snapshot, never a delta: both sessions present.
        assert [slot["handle"] for slot in data["slots"]] == ["a", "b"]


async def test_sse_two_clients_receive_the_same_snapshot(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    async with (
        ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as first,
        ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as second,
    ):
        assert snapshot_data(await read_sse_block(first))["revision"] == 1
        assert snapshot_data(await read_sse_block(second))["revision"] == 1

        write_registry(
            ctx.registry,
            {"a": source_entry(), "b": source_entry(latest_run_id=RUN_B)},
        )
        ctx.service.poll_registry_once()

        block_first = await read_sse_block(first)
        block_second = await read_sse_block(second)
        assert block_first["data"] == block_second["data"]
        assert snapshot_data(block_first)["revision"] == 2


async def test_sse_heartbeat_while_quiet(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()}, heartbeat=0.05)

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        assert snapshot_data(await read_sse_block(resp))["revision"] == 1
        block = await read_sse_block(resp)

    assert block == {"comment": "heartbeat"}


async def test_noop_reconcile_emits_no_sse_event(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        assert snapshot_data(await read_sse_block(resp))["revision"] == 1

        # Touch the registry: new mtime, same content, no state change.
        info = os.stat(ctx.registry)
        os.utime(ctx.registry, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        assert ctx.service.poll_registry_once() is False

        # Now a real change: the very next event must be revision 2 — the
        # no-op reconcile put nothing on the stream in between.
        write_registry(
            ctx.registry,
            {"a": source_entry(), "b": source_entry(latest_run_id=RUN_B)},
        )
        assert ctx.service.poll_registry_once() is True
        assert snapshot_data(await read_sse_block(resp))["revision"] == 2


async def test_sse_reconnect_receives_current_state(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        assert snapshot_data(await read_sse_block(resp))["revision"] == 1

    # Disconnected while two revisions pass.
    write_registry(
        ctx.registry,
        {"a": source_entry(), "b": source_entry(latest_run_id=RUN_B)},
    )
    ctx.service.poll_registry_once()
    write_registry(
        ctx.registry,
        {
            "a": source_entry(),
            "b": source_entry(latest_run_id=RUN_B),
            "c": source_entry(latest_run_id=RUN_C),
        },
    )
    ctx.service.poll_registry_once()

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        data = snapshot_data(await read_sse_block(resp))

    assert data["revision"] == 3
    assert [slot["handle"] for slot in data["slots"]] == ["a", "b", "c"]


async def test_client_disconnect_leaves_server_healthy(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        await read_sse_block(resp)
    # Client gone; reconciliation and other clients are unaffected.
    write_registry(
        ctx.registry,
        {"a": source_entry(), "b": source_entry(latest_run_id=RUN_B)},
    )
    assert ctx.service.poll_registry_once() is True

    async with ctx.session.get(ctx.url("/v1/snapshot"), headers=AUTH) as snap:
        assert (await snap.json())["revision"] == 2
    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        assert snapshot_data(await read_sse_block(resp))["revision"] == 2


# -- ack ----------------------------------------------------------------------


async def test_first_ack_changes_revision_and_publishes(start: Starter) -> None:
    ctx = await start(entries={"done": source_entry(status="completed")})

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as stream:
        initial = snapshot_data(await read_sse_block(stream))
        uid = initial["slots"][0]["uid"]
        assert initial["slots"][0]["unread"] is True

        async with ctx.session.post(ctx.url(f"/v1/sessions/{uid}/ack"), headers=AUTH) as resp:
            assert resp.status == 200
            assert await resp.json() == {"uid": uid, "result": "acknowledged", "revision": 2}

        event = snapshot_data(await read_sse_block(stream))
        assert event["revision"] == 2
        assert event["slots"][0]["unread"] is False


async def test_repeat_ack_is_a_noop_without_new_revision(start: Starter) -> None:
    ctx = await start(entries={"done": source_entry(status="completed")})

    async with ctx.session.get(ctx.url("/v1/snapshot"), headers=AUTH) as resp:
        uid = (await resp.json())["slots"][0]["uid"]
    async with ctx.session.post(ctx.url(f"/v1/sessions/{uid}/ack"), headers=AUTH) as resp:
        assert (await resp.json())["result"] == "acknowledged"

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as stream:
        assert snapshot_data(await read_sse_block(stream))["revision"] == 2

        async with ctx.session.post(ctx.url(f"/v1/sessions/{uid}/ack"), headers=AUTH) as resp:
            assert resp.status == 200
            body = await resp.json()
            assert body["result"] == "already_acknowledged"
            assert body["revision"] == 2

        # Prove no event was emitted for the repeat ack: the next event on
        # the stream is the next real revision, not a duplicate.
        write_registry(
            ctx.registry,
            {
                "done": source_entry(status="completed"),
                "b": source_entry(latest_run_id=RUN_B),
            },
        )
        assert ctx.service.poll_registry_once() is True
        assert snapshot_data(await read_sse_block(stream))["revision"] == 3


async def test_ack_of_non_terminal_session_is_409(start: Starter) -> None:
    ctx = await start(entries={"busy": source_entry(status="running")})

    async with ctx.session.get(ctx.url("/v1/snapshot"), headers=AUTH) as resp:
        uid = (await resp.json())["slots"][0]["uid"]
    async with ctx.session.post(ctx.url(f"/v1/sessions/{uid}/ack"), headers=AUTH) as resp:
        assert resp.status == 409
        assert (await resp.json())["result"] == "not_terminal"


async def test_oversized_request_body_is_rejected(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    async with ctx.session.post(
        ctx.url("/v1/sessions/some-uid/ack"), headers=AUTH, data=b"x" * 4096
    ) as resp:
        assert resp.status == 413


# -- transport and startup ------------------------------------------------------


async def test_listens_on_ipv4_loopback_only(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    assert ctx.server._runner.addresses == [("127.0.0.1", ctx.server.port)]


async def test_start_server_bind_failure_cleans_up(tmp_path: Path) -> None:
    registry = tmp_path / "registry.json"
    write_registry(registry, {"a": source_entry()})
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]

    with DeckStore.open(tmp_path / "state" / "deck.sqlite3") as store:
        try:
            tasks_before = asyncio.all_tasks()
            with pytest.raises(OSError):
                await start_server(
                    store=store,
                    registry_path=registry,
                    token=TOKEN,
                    port=busy_port,
                    poll_interval=3600.0,
                    sweep_interval=3600.0,
                    heartbeat=3600.0,
                )
            # No leaked poll/sweep loops after the failed startup.
            assert asyncio.all_tasks() == tasks_before

            # The runner was cleaned up; the same store starts fine afterwards.
            server = await start_server(
                store=store,
                registry_path=registry,
                token=TOKEN,
                port=0,
                poll_interval=3600.0,
                sweep_interval=3600.0,
                heartbeat=3600.0,
            )
            await server.stop()
        finally:
            blocker.close()


async def test_serve_until_signal_startup_failure_restores_signal_handlers(
    tmp_path: Path,
) -> None:
    registry = tmp_path / "registry.json"
    write_registry(registry, {"a": source_entry()})
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]

    with DeckStore.open(tmp_path / "state" / "deck.sqlite3") as store:
        try:
            with pytest.raises(OSError):
                await serve_until_signal(
                    store=store,
                    registry_path=registry,
                    token=TOKEN,
                    port=busy_port,
                    poll_interval=1.0,
                    sweep_interval=1.0,
                    heartbeat=1.0,
                )
            loop = asyncio.get_running_loop()
            # remove_signal_handler returns True only when a handler was still
            # installed — both must already be gone after the failed startup.
            assert loop.remove_signal_handler(signal.SIGTERM) is False
            assert loop.remove_signal_handler(signal.SIGINT) is False
        finally:
            blocker.close()


# -- shutdown -----------------------------------------------------------------


async def test_stop_ends_streams_and_refuses_new_connections(start: Starter) -> None:
    ctx = await start(entries={"a": source_entry()})

    async with ctx.session.get(ctx.url("/v1/stream"), headers=AUTH) as resp:
        await read_sse_block(resp)
        await ctx.server.stop()
        # The handler ends the stream gracefully: EOF, not a hung socket.
        async with asyncio.timeout(10.0):
            remainder = await resp.content.read()
        assert b"event: snapshot" not in remainder

    with pytest.raises(aiohttp.ClientConnectorError):
        await ctx.session.get(ctx.url("/v1/health"), headers=AUTH)
