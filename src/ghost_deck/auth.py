"""Bearer-token authentication for the loopback snapshot API.

The token is a single secret shared with the Mac renderer. It is generated
from 32 random bytes on first startup and stored in an app-owned private
config file (directory ``0700``, file ``0600``). The default location is
under XDG config, never under ``~/.hermes``; tests and operators may point
``--token-file`` elsewhere.

Permission handling mirrors :mod:`ghost_deck.store`: a directory Deck
creates is born private, and the token *file* — which is always app-owned
data — is re-tightened to ``0600`` on every load. A pre-existing parent
directory is never chmodded: repairing a caller-supplied parent such as
``/tmp`` or ``$HOME`` would be dangerous.

The token value is never logged. Comparison is constant-time
(:func:`secrets.compare_digest`), and missing, malformed, and incorrect
credentials are indistinguishable to the client.
"""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

#: The token is derived from this many random bytes (encoded url-safe).
TOKEN_BYTES = 32

#: One header-safe, URL-safe credential (RFC 3986 unreserved characters).
#: Generated tokens (base64url) always match; operator-supplied tokens must
#: too, so a token can never smuggle whitespace, control characters, or
#: header-breaking punctuation into an ``Authorization`` line.
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~-]+\Z")


class TokenFileError(RuntimeError):
    """The token file exists but cannot be used. The message is actionable."""


def default_token_path() -> Path:
    """Production token location: XDG config dir, never under ``~/.hermes``."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "ghost-deck" / "token"


def ensure_token(path: Path) -> str:
    """Load the API token, generating and persisting one on first startup.

    A directory this call creates is normalized to ``0700``; a pre-existing
    directory is left untouched (never chmod a parent Deck does not own).
    The token file itself is created ``0600`` and re-tightened to ``0600``
    whenever it is read.
    """
    directory = path.parent
    try:
        directory.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        pass
    else:
        os.chmod(directory, 0o700)

    try:
        raw = path.read_text("utf-8")
    except FileNotFoundError:
        token = secrets.token_urlsafe(TOKEN_BYTES)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # A concurrent first startup won the creation race; use its token.
            return ensure_token(path)
        try:
            os.write(fd, (token + "\n").encode("ascii"))
        finally:
            os.close(fd)
        return token

    token = raw.strip()
    if not token:
        raise TokenFileError(
            f"token file {path} is empty; delete it and restart ghost-deck to "
            "generate a fresh token"
        )
    if not _TOKEN_PATTERN.fullmatch(token):
        raise TokenFileError(
            f"token file {path} must contain a single URL-safe token "
            "(characters A-Z a-z 0-9 . _ ~ - only, one line); fix the file or "
            "delete it and restart ghost-deck to generate a fresh token"
        )
    os.chmod(path, 0o600)
    return token


def token_matches(authorization: str | None, expected: str) -> bool:
    """Whether an ``Authorization`` header value carries the expected token.

    Constant-time on the token value. A missing header, a non-Bearer scheme,
    an empty credential, and a wrong token all return ``False`` through the
    same comparison, so rejections are indistinguishable.
    """
    scheme, _, value = (authorization or "").partition(" ")
    candidate = value.strip() if scheme.lower() == "bearer" else ""
    return secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))
