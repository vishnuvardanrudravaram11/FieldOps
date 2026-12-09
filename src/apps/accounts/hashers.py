from django.contrib.auth.hashers import Argon2PasswordHasher


class FieldOpsArgon2PasswordHasher(Argon2PasswordHasher):
    """OWASP 2023 Argon2id profile (19 MiB, 2 iterations, parallelism 1).

    Exceeds PBKDF2-HMAC-SHA256 resistance against GPU/ASIC cracking via memory-hardness
    while bounding per-request RAM to 19 MiB so concurrent logins stay safe on 512 MiB
    containers.
    """

    time_cost = 2
    memory_cost = 19456
    parallelism = 1
