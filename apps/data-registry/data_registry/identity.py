import secrets
import time
import uuid


def project_public_id(identity: uuid.UUID) -> str:
    """Derive 64 random bits from UUIDv4 without its version or variant fields."""
    return (identity.bytes[:6] + identity.bytes[-2:]).hex()


def new_transfer_id() -> str:
    """Generate RFC 9562 UUIDv7 using the supported Python 3.12 runtime."""
    timestamp = time.time_ns() // 1_000_000
    randomness = secrets.randbits(74)
    rand_a, rand_b = divmod(randomness, 1 << 62)
    bits = timestamp << 80 | 7 << 76 | rand_a << 64 | 2 << 62 | rand_b
    return str(uuid.UUID(int=bits))
