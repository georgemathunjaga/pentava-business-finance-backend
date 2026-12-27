import os
import secrets
import time
import uuid

import jwt

from .storage import _data_dir


def _secret() -> str:
    """DEVICE_JWT_SECRET, or one made once and kept with the data, so that linked
    phones stay linked when the server restarts."""
    configured = os.getenv("DEVICE_JWT_SECRET")
    if configured:
        return configured
    path = _data_dir() / "device_jwt_secret"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    return path.read_text().strip()


_ALGORITHM = "HS256"

DEVICE_ACCESS_TTL = 900          # 15 minutes
DEVICE_REFRESH_TTL = 90 * 24 * 3600  # 90 days without use


def issue_device_tokens(device_id: str, business_id: str, user_id: str) -> dict:
    now = int(time.time())
    access = jwt.encode(
        {
            "sub": device_id,
            "device_id": device_id,
            "business_id": business_id,
            "user_id": user_id,
            "scope": "transactions:ingest sync:status",
            "type": "access",
            "iat": now,
            "exp": now + DEVICE_ACCESS_TTL,
        },
        _secret(),
        algorithm=_ALGORITHM,
    )
    refresh = jwt.encode(
        {
            "sub": device_id,
            "device_id": device_id,
            "business_id": business_id,
            "user_id": user_id,
            "type": "refresh",
            "jti": uuid.uuid4().hex,
            "iat": now,
            "exp": now + DEVICE_REFRESH_TTL,
        },
        _secret(),
        algorithm=_ALGORITHM,
    )
    return {
        "access_token": access,
        "refresh_token": refresh,
        "expires_in": DEVICE_ACCESS_TTL,
    }


def verify_device_token(token: str, token_type: str = "access") -> dict:
    """Decode and verify a device token. Raises jwt.InvalidTokenError on failure."""
    payload = jwt.decode(token, _secret(), algorithms=[_ALGORITHM])
    if payload.get("type") != token_type:
        raise jwt.InvalidTokenError(f"Expected {token_type!r} token, got {payload.get('type')!r}")
    return payload
