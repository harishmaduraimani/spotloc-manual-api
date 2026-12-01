from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import HTTPException, Request
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings

_argon2 = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=2,
    hash_len=32,
    salt_len=16,
)

ALLOWED_INSTAGRAM_HOSTS = {
    "instagram.com",
    "www.instagram.com",
    "m.instagram.com",
    "instagr.am",
    "www.instagr.am",
}

ALLOWED_MAPS_HOSTS = {
    "maps.google.com",
    "www.google.com",
    "google.com",
    "maps.app.goo.gl",
    "goo.gl",
    "g.page",
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def hash_password(password: str) -> str:
    return _argon2.hash(password)


def verify_password(password: str, encoded: str) -> tuple[bool, bool]:
    if not encoded or not isinstance(encoded, str):
        return False, False
    if encoded.startswith("$argon2"):
        try:
            _argon2.verify(encoded, password)
            return True, _argon2.check_needs_rehash(encoded)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False, False
    if ":" in encoded:
        try:
            salt_hex, digest_hex = encoded.split(":", 1)
            digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 310_000)
            if hmac.compare_digest(f"{salt_hex}:{digest.hex()}", f"{salt_hex}:{digest_hex}"):
                return True, True
        except (ValueError, TypeError):
            return False, False
    return False, False


def hash_opaque_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_opaque_token(nbytes: int = 36) -> str:
    return secrets.token_urlsafe(nbytes)


def _sign_hmac(message: str) -> str:
    secret = get_settings().secret_key.encode("utf-8")
    return hmac.new(secret, message.encode("utf-8"), hashlib.sha256).hexdigest()


def issue_access_token(
    user_id: str,
    session_id: str | None = None,
    role: str = "user",
    ttl_seconds: int | None = None,
) -> str:
    ttl = ttl_seconds if ttl_seconds is not None else get_settings().access_token_ttl_seconds
    payload = {
        "uid": user_id,
        "sid": session_id,
        "role": role,
        "ed": "manual",
        "iat": int(time.time()),
        "exp": int(time.time()) + ttl,
    }
    encoded_bytes = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).rstrip(b"=")
    body = f"m2.{encoded_bytes.decode('ascii')}"
    return f"{body}.{_sign_hmac(body)}"


def decode_access_token(token: str) -> dict[str, Any]:
    if not token or "." not in token:
        raise ValueError("Invalid token format")
    parts = token.split(".")
    if len(parts) != 3 or parts[0] not in {"m2", "v2"}:
        raise ValueError("Malformed token")
    body = f"{parts[0]}.{parts[1]}"
    if not hmac.compare_digest(parts[2], _sign_hmac(body)):
        raise ValueError("Invalid token signature")
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    if int(payload.get("exp", 0)) < int(time.time()):
        raise ValueError("Token expired")
    return {
        "user_id": payload["uid"],
        "session_id": payload.get("sid"),
        "role": payload.get("role", "user"),
        "exp": int(payload["exp"]),
    }


def validate_optional_instagram_url(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().rstrip(".")
    match = re.search(r"/(reel|reels|p)/([A-Za-z0-9_-]+)", parsed.path)
    if parsed.scheme not in {"http", "https"} or host not in ALLOWED_INSTAGRAM_HOSTS or not match:
        raise ValueError("Enter a valid public Instagram Reel URL or leave it blank.")
    kind = "reel" if match.group(1) in {"reel", "reels"} else "p"
    return f"https://www.instagram.com/{kind}/{match.group(2)}/"


def validate_optional_maps_url(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or host not in ALLOWED_MAPS_HOSTS:
        raise ValueError("Enter a valid Google Maps URL or leave it blank.")
    return raw


def extract_coords_from_maps_url(maps_url: str | None) -> tuple[float | None, float | None]:
    """Safely parse explicit @lat,lng or q=lat,lng coordinates from a user-supplied Google Maps URL (no outbound HTTP call)."""
    if not maps_url:
        return None, None
    for pattern in (
        r"@(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)",
        r"[?&](?:q|ll|query)=(-?\d{1,2}\.\d+),(-?\d{1,3}\.\d+)",
        r"!3d(-?\d{1,2}\.\d+)!4d(-?\d{1,3}\.\d+)",
    ):
        m = re.search(pattern, maps_url)
        if m:
            lat, lng = float(m.group(1)), float(m.group(2))
            if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0:
                return lat, lng
    return None, None


def get_client_ip(request: Request) -> str:
    settings = get_settings()
    if settings.trust_proxy:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            first_ip = xff.split(",")[0].strip()
            if first_ip:
                return first_ip
        real_ip = request.headers.get("x-real-ip")
        if real_ip and real_ip.strip():
            return real_ip.strip()
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(
    db: Session,
    bucket_key: str,
    max_hits: int,
    period_seconds: int,
) -> None:
    from app.database.models import RateLimitEntry

    now_ts = int(time.time())
    cutoff_ts = now_ts - period_seconds
    db.execute(
        delete(RateLimitEntry).where(
            RateLimitEntry.bucket_key == bucket_key,
            RateLimitEntry.hit_ts <= cutoff_ts,
        )
    )
    current_count = db.scalar(
        select(func.count())
        .select_from(RateLimitEntry)
        .where(
            RateLimitEntry.bucket_key == bucket_key,
            RateLimitEntry.hit_ts > cutoff_ts,
        )
    ) or 0
    if current_count >= max_hits:
        db.commit()
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again shortly.",
        )
    db.add(RateLimitEntry(bucket_key=bucket_key, hit_ts=now_ts))
    db.commit()
