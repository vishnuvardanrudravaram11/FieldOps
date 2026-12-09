import os
import threading

from django.contrib.auth.hashers import Argon2PasswordHasher


def _parse_max_concurrent() -> int:
    raw = os.environ.get("ARGON2_MAX_CONCURRENT", "4")
    try:
        return max(1, int(str(raw).strip()))
    except ValueError:
        return 4


_ARGON2_SEMAPHORE: threading.BoundedSemaphore | None = None
_ARGON2_SEMAPHORE_LIMIT: int | None = None
_ARGON2_SEMAPHORE_LOCK = threading.Lock()


def get_argon2_semaphore() -> threading.BoundedSemaphore:
    """Return a BoundedSemaphore capping concurrent Argon2id native RAM allocations."""
    global _ARGON2_SEMAPHORE, _ARGON2_SEMAPHORE_LIMIT
    limit = _parse_max_concurrent()
    if _ARGON2_SEMAPHORE is None or _ARGON2_SEMAPHORE_LIMIT != limit:
        with _ARGON2_SEMAPHORE_LOCK:
            if _ARGON2_SEMAPHORE is None or _ARGON2_SEMAPHORE_LIMIT != limit:
                _ARGON2_SEMAPHORE = threading.BoundedSemaphore(limit)
                _ARGON2_SEMAPHORE_LIMIT = limit
    return _ARGON2_SEMAPHORE


class FieldOpsArgon2PasswordHasher(Argon2PasswordHasher):
    """OWASP 2023 Argon2id profile (19 MiB, 2 iterations, parallelism 1).

    Exceeds PBKDF2-HMAC-SHA256 resistance against GPU/ASIC cracking via memory-hardness
    while bounding concurrent native Argon2id memory via ``ARGON2_MAX_CONCURRENT`` so
    higher Gunicorn thread counts stay safe inside 512 MiB containers.
    """

    time_cost = 2
    memory_cost = 19456
    parallelism = 1

    def encode(self, password, salt):
        with get_argon2_semaphore():
            return super().encode(password, salt)

    def verify(self, password, encoded):
        with get_argon2_semaphore():
            return super().verify(password, encoded)
