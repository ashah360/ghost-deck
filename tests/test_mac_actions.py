"""Navigation and acknowledgement actions: exact argv, bounded retries."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import aiohttp
import pytest
from aiohttp import web

from ghost_deck.mac.actions import (
    AckSender,
    CursorNavigator,
    cursor_deep_link,
    is_valid_bcid,
)

BCID = "bc-00000000-0000-4000-8000-000000000001"
TOKEN = "actions-test-token"


# -- bcId validation and the deep link ------------------------------------------------


def test_valid_bcid_shapes() -> None:
    assert is_valid_bcid(BCID)
    assert is_valid_bcid("bc-DEADBEEF-cafe-4a5b-8c6d-0123456789ab")  # hex case tolerated


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "bc-",
        "not-a-bcid",
        "00000000-0000-4000-8000-000000000001",  # missing the bc- prefix
        "bc-00000000-0000-4000-8000-00000000000",  # one hex digit short
        "bc-00000000-0000-4000-8000-000000000001x",  # trailing junk
        "bc-00000000-0000-4000-8000-0000000000zz",  # non-hex
        "bc-00000000 0000-4000-8000-000000000001",  # whitespace
        f"{BCID}&x=1",  # query smuggling
        f"{BCID}\n",  # control character
        "cursor://anysphere.cursor-deeplink/background-agent?bcId=" + BCID,
    ],
)
def test_invalid_bcid_shapes(value: str | None) -> None:
    assert not is_valid_bcid(value)


def test_deep_link_is_the_exact_verified_uri() -> None:
    assert cursor_deep_link(BCID) == (
        "cursor://anysphere.cursor-deeplink/background-agent?bcId=" + BCID
    )


def test_deep_link_refuses_an_invalid_bcid() -> None:
    with pytest.raises(ValueError):
        cursor_deep_link("bc-junk")


# -- navigation -------------------------------------------------------------------


class SpawnRecorder:
    def __init__(self, exit_code: int = 0, error: OSError | None = None) -> None:
        self.exit_code = exit_code
        self.error = error
        self.argv_calls: list[tuple[str, ...]] = []

    async def __call__(self, *argv: str) -> int:
        self.argv_calls.append(argv)
        if self.error is not None:
            raise self.error
        return self.exit_code


async def test_navigation_invokes_open_with_an_exact_argument_list() -> None:
    spawn = SpawnRecorder()
    navigator = CursorNavigator(spawn=spawn)

    assert await navigator.open_session(BCID) is True

    # An argument list handed to exec — by construction there is no shell to
    # interpret anything, and no browser fallback exists in the code path.
    assert spawn.argv_calls == [
        ("open", "cursor://anysphere.cursor-deeplink/background-agent?bcId=" + BCID)
    ]


async def test_navigation_refuses_invalid_bcid_before_spawning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    spawn = SpawnRecorder()
    navigator = CursorNavigator(spawn=spawn)

    assert await navigator.open_session("bc-nope") is False

    assert spawn.argv_calls == []
    assert "refusing navigation" in caplog.text


async def test_navigation_failure_is_visible_not_hidden(
    caplog: pytest.LogCaptureFixture,
) -> None:
    failing = CursorNavigator(spawn=SpawnRecorder(exit_code=1))
    assert await failing.open_session(BCID) is False
    assert "status 1" in caplog.text

    missing = CursorNavigator(spawn=SpawnRecorder(error=OSError("no such file")))
    assert await missing.open_session(BCID) is False
    assert "could not invoke open" in caplog.text


# -- acknowledgements ----------------------------------------------------------------


class AckServer:
    """Real loopback ack endpoint with scriptable status responses."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str | None]] = []  # (uid, auth header)
        self.responses: list[int] = []  # consumed per request; last repeats

    async def handle(self, request: web.Request) -> web.Response:
        self.requests.append((request.match_info["uid"], request.headers.get("Authorization")))
        status = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return web.json_response({"result": "scripted"}, status=status)


Start = Callable[[AckServer], Awaitable[str]]


@pytest.fixture()
async def start_ack_server() -> AsyncIterator[Start]:
    runners: list[web.AppRunner] = []

    async def _start(server: AckServer) -> str:
        app = web.Application()
        app.router.add_post("/v1/sessions/{uid}/ack", server.handle)
        runner = web.AppRunner(app, shutdown_timeout=0.25)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        runners.append(runner)
        assert runner.addresses
        return f"http://127.0.0.1:{runner.addresses[0][1]}"

    yield _start

    for runner in reversed(runners):
        await runner.cleanup()


async def no_sleep(_delay: float) -> None:
    return None


async def drain(sender: AckSender) -> None:
    while sender._tasks:  # noqa: SLF001 - observing quiescence in tests
        await asyncio.sleep(0.005)


async def test_ack_posts_once_with_bearer_auth(start_ack_server: Start) -> None:
    server = AckServer()
    server.responses = [200]
    base = await start_ack_server(server)
    async with aiohttp.ClientSession() as session:
        sender = AckSender(base, TOKEN, session, sleep=no_sleep)
        assert sender.enqueue("uid-1") is True
        await drain(sender)

    assert server.requests == [("uid-1", f"Bearer {TOKEN}")]


async def test_ack_retry_is_bounded_and_succeeds_after_transient_5xx(
    start_ack_server: Start,
) -> None:
    server = AckServer()
    server.responses = [500, 503, 200]
    base = await start_ack_server(server)
    async with aiohttp.ClientSession() as session:
        sender = AckSender(base, TOKEN, session, sleep=no_sleep)
        sender.enqueue("uid-1")
        await drain(sender)

    assert [uid for uid, _auth in server.requests] == ["uid-1"] * 3


async def test_ack_gives_up_after_bounded_attempts(
    start_ack_server: Start, caplog: pytest.LogCaptureFixture
) -> None:
    server = AckServer()
    server.responses = [500]
    base = await start_ack_server(server)
    async with aiohttp.ClientSession() as session:
        sender = AckSender(base, TOKEN, session, attempts=3, sleep=no_sleep)
        sender.enqueue("uid-1")
        await drain(sender)

    assert len(server.requests) == 3
    assert "gave up after 3 attempts" in caplog.text


@pytest.mark.parametrize("status", [404, 409, 401])
async def test_ack_never_retries_a_definitive_answer(
    start_ack_server: Start, status: int
) -> None:
    server = AckServer()
    server.responses = [status]
    base = await start_ack_server(server)
    async with aiohttp.ClientSession() as session:
        sender = AckSender(base, TOKEN, session, sleep=no_sleep)
        sender.enqueue("uid-1")
        await drain(sender)

    assert len(server.requests) == 1


async def test_duplicate_acks_coalesce_while_in_flight(start_ack_server: Start) -> None:
    server = AckServer()
    server.responses = [200]
    base = await start_ack_server(server)
    async with aiohttp.ClientSession() as session:
        sender = AckSender(base, TOKEN, session, sleep=no_sleep)
        assert sender.enqueue("uid-1") is True
        assert sender.enqueue("uid-1") is False  # already in flight
        await drain(sender)
        # Completed: a fresh press may acknowledge again (idempotent server-side).
        assert sender.enqueue("uid-1") is True
        await drain(sender)

    assert len(server.requests) == 2


async def test_pending_acks_are_bounded(start_ack_server: Start) -> None:
    server = AckServer()
    server.responses = [500]
    base = await start_ack_server(server)
    async with aiohttp.ClientSession() as session:
        # Sleeps park retries so tasks stay pending while we overfill.
        sender = AckSender(base, TOKEN, session, max_pending=2, sleep=asyncio.sleep)
        assert sender.enqueue("uid-1") is True
        assert sender.enqueue("uid-2") is True
        assert sender.enqueue("uid-3") is False  # dropped, logged, unread survives
        await sender.aclose()

    assert not sender._tasks  # noqa: SLF001


async def test_aclose_cancels_in_flight_acks(start_ack_server: Start) -> None:
    server = AckServer()
    server.responses = [500]
    base = await start_ack_server(server)
    async with aiohttp.ClientSession() as session:
        sender = AckSender(base, TOKEN, session, sleep=asyncio.sleep)
        sender.enqueue("uid-1")
        await asyncio.sleep(0.05)  # let the first attempt happen
        await sender.aclose()

    assert not sender._tasks  # noqa: SLF001


async def test_network_failure_retries_without_raising() -> None:
    # A closed port: connection refused on every attempt.
    async with aiohttp.ClientSession() as session:
        sender = AckSender("http://127.0.0.1:9", TOKEN, session, attempts=2, sleep=no_sleep)
        sender.enqueue("uid-1")
        await drain(sender)
    # Reaching here without an exception is the assertion; unread survives.


async def test_uid_is_quoted_into_the_path(start_ack_server: Start) -> None:
    server = AckServer()
    server.responses = [200]
    base = await start_ack_server(server)
    async with aiohttp.ClientSession() as session:
        sender = AckSender(base, TOKEN, session, sleep=no_sleep)
        sender.enqueue("uid/with?odd#chars")
        await drain(sender)

    assert [uid for uid, _auth in server.requests] == ["uid/with?odd#chars"]
