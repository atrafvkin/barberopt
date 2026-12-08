import re
from collections import OrderedDict
from hashlib import sha256
from threading import Lock
from time import monotonic

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

password_hasher = PasswordHasher()
token_pattern = re.compile(r"[A-Za-z0-9_-]{43}")


def verify_password(digest: str, password: str) -> bool:
    try:
        return password_hasher.verify(digest, password)
    except (InvalidHashError, VerificationError):
        return False


def hash_token(token: str) -> str:
    return sha256(token.encode("ascii")).hexdigest()


def token_digest(token: str | None) -> str | None:
    if token is None or token_pattern.fullmatch(token) is None:
        return None
    return sha256(token.encode("ascii")).hexdigest()


def validate_new_password(password: str) -> None:
    if not 12 <= len(password) <= 256:
        raise ValueError("use a password between 12 and 256 characters")


class LoginLimiter:
    """Bound the login work per peer in the local, single-process server."""

    def __init__(self, attempts: int = 15, window_seconds: int = 60) -> None:
        self.attempts = attempts
        self.window_seconds = window_seconds
        self.peers: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self.lock = Lock()

    def allow(self, peer: str) -> bool:
        with self.lock:
            now = monotonic()
            start, count = self.peers.pop(peer, (now, 0))
            if now - start >= self.window_seconds:
                start, count = now, 0
            self.peers[peer] = (start, count + 1)
            if len(self.peers) > 2048:
                self.peers.popitem(last=False)
            return count < self.attempts
