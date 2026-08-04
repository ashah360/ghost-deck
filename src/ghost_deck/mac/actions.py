"""Key actions: Cursor deep-link navigation and bounded acknowledgements.

Navigation uses the physically verified deep link
``cursor://anysphere.cursor-deeplink/background-agent?bcId=<bcId>`` invoked
through ``open`` with an argument list — never a shell, and never a browser
fallback. The bcId shape is validated before the URI is built, so nothing
unvetted can reach ``open``'s argv; an invalid id is a visible, logged no-op.

Acknowledgements are fire-and-forget POSTs to the server's idempotent
``/v1/sessions/{uid}/ack``. Retries are bounded and purely in-memory: a
process crash simply leaves the session unread on the server, and the next
key press acknowledges it again. There is no durable queue and no unbounded
buffering — a full pending set drops new acks with a log line.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from urllib.parse import quote

import aiohttp

_LOG = logging.getLogger("ghost_deck.mac.actions")

#: Verified navigation path: opens/selects the exact native Cursor agent.
DEEP_LINK_PREFIX = "cursor://anysphere.cursor-deeplink/background-agent?bcId="

#: The observed Cursor session id shape: ``bc-`` plus a UUID. Anything else
#: is refused before a URI is ever constructed.
_BCID_PATTERN = re.compile(
    r"bc-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\Z"
)

ACK_ATTEMPTS = 4
ACK_RETRY_INITIAL = 0.5
ACK_REQUEST_TIMEOUT = 5.0
MAX_PENDING_ACKS = 16


def is_valid_bcid(value: str | None) -> bool:
    """Whether ``value`` is a navigable Cursor session id."""
    return value is not None and _BCID_PATTERN.fullmatch(value) is not None


def cursor_deep_link(bcid: str) -> str:
    """The exact deep-link URI for a validated bcId."""
    if not is_valid_bcid(bcid):
        raise ValueError("not a valid Cursor session id")
    return DEEP_LINK_PREFIX + bcid


async def _spawn_open(*argv: str) -> int:
    """Run one command from an argument list; never a shell."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    return await process.wait()


class CursorNavigator:
    """Opens Cursor deep links via ``open``. Failure is logged, never hidden."""

    def __init__(self, spawn: Callable[..., Awaitable[int]] = _spawn_open) -> None:
        self._spawn = spawn

    async def open_session(self, bcid: str) -> bool:
        if not is_valid_bcid(bcid):
            _LOG.warning("refusing navigation: session id has an unexpected shape")
            return False
        uri = cursor_deep_link(bcid)
        try:
            code = await self._spawn("open", uri)
        except OSError as exc:
            _LOG.error("could not invoke open for the Cursor deep link: %s", exc)
            return False
        if code != 0:
            _LOG.error("open exited with status %d for the Cursor deep link", code)
            return False
        return True


class AckSender:
    """Bounded in-memory acknowledgement dispatch against the snapshot API."""

    def __init__(
        self,
        base_url: str,
        token: str,
        session: aiohttp.ClientSession,
        *,
        attempts: int = ACK_ATTEMPTS,
        retry_initial: float = ACK_RETRY_INITIAL,
        request_timeout: float = ACK_REQUEST_TIMEOUT,
        max_pending: int = MAX_PENDING_ACKS,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._session = session
        self._attempts = attempts
        self._retry_initial = retry_initial
        self._request_timeout = request_timeout
        self._max_pending = max_pending
        self._sleep = sleep
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def enqueue(self, uid: str) -> bool:
        """Start one bounded delivery for ``uid``. Duplicates coalesce."""
        if uid in self._tasks:
            return False
        if len(self._tasks) >= self._max_pending:
            _LOG.warning("ack queue full; dropping ack for uid=%s", uid)
            return False
        task = asyncio.get_running_loop().create_task(self._deliver(uid), name=f"deck-ack-{uid}")
        self._tasks[uid] = task
        task.add_done_callback(lambda _finished: self._tasks.pop(uid, None))
        return True

    async def aclose(self) -> None:
        """Cancel any in-flight deliveries; unread state simply survives."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _deliver(self, uid: str) -> None:
        url = f"{self._base_url}/v1/sessions/{quote(uid, safe='')}/ack"
        timeout = aiohttp.ClientTimeout(total=self._request_timeout)
        for attempt in range(self._attempts):
            try:
                async with self._session.post(url, headers=self._headers, timeout=timeout) as resp:
                    if resp.status < 500:
                        # 200: acknowledged (or already). 404/409/401: retrying
                        # cannot help within this process; the key simply stays
                        # unread for another press.
                        level = logging.INFO if resp.status == 200 else logging.WARNING
                        _LOG.log(level, "ack uid=%s status=%d", uid, resp.status)
                        return
                    _LOG.warning("ack uid=%s got %d; retrying", uid, resp.status)
            except (TimeoutError, aiohttp.ClientError) as exc:
                _LOG.warning("ack uid=%s failed (%s); retrying", uid, type(exc).__name__)
            if attempt + 1 < self._attempts:
                await self._sleep(self._retry_initial * (2**attempt))
        _LOG.warning("ack uid=%s gave up after %d attempts", uid, self._attempts)
