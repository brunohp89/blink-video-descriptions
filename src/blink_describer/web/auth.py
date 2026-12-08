"""App password (second layer behind Cloudflare Access) and login rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field

_N, _R, _P = 2**15, 8, 1  # scrypt cost: ~0.1 s and 32 MB per check on a Pi 4


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=64 * 1024**2)
    salt_b64 = base64.b64encode(salt).decode()
    digest_b64 = base64.b64encode(digest).decode()
    return f"scrypt${_N}${_R}${_P}${salt_b64}${digest_b64}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest_b64)
        digest = hashlib.scrypt(
            password.encode(),
            salt=base64.b64decode(salt_b64),
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=64 * 1024**2,
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


@dataclass
class LoginLimiter:
    """After ``max_failures`` wrong passwords from one client, block it for a while.

    The block doubles at every further failure, up to ``max_block_s``.
    """

    max_failures: int = 5
    base_block_s: float = 60.0
    max_block_s: float = 3600.0
    _failures: dict[str, int] = field(default_factory=dict)
    _blocked_until: dict[str, float] = field(default_factory=dict)

    def retry_after(self, key: str, now: float | None = None) -> float:
        now = time.monotonic() if now is None else now
        return max(0.0, self._blocked_until.get(key, 0.0) - now)

    def failure(self, key: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count >= self.max_failures:
            block = min(self.base_block_s * 2 ** (count - self.max_failures), self.max_block_s)
            self._blocked_until[key] = now + block

    def success(self, key: str) -> None:
        self._failures.pop(key, None)
        self._blocked_until.pop(key, None)
