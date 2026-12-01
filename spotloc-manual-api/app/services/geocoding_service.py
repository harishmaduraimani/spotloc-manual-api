from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from typing import Any

from sqlalchemy.orm import Session

import location_processor
from app.core.config import get_settings
from app.core.security import extract_coords_from_maps_url, utc_now
from app.database.models import ApiUsage, GeocodeCache

_geocode_lock = threading.Lock()
_last_geocode_at = 0.0


def resolve_manual_coordinates(
    db: Session,
    address_data: dict[str, Any],
    google_maps_url: str | None = None,
    user_id: str | None = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """
    Resolve coordinates for a manual submission:
    1. If user supplied a Google Maps URL with explicit lat/lng in the URL, surface it clearly as user-supplied.
    2. Otherwise geocode the structured address via DB-cached OpenStreetMap Nominatim (never invents coordinates!).
    """
    global _last_geocode_at

    # 1. Explicit coordinates from user-provided Google Maps URL (zero external network request)
    url_lat, url_lng = extract_coords_from_maps_url(google_maps_url)
    if url_lat is not None and url_lng is not None:
        return {
            "latitude": url_lat,
            "longitude": url_lng,
            "geocoding_status": "coordinates_found",
            "display_name": address_data.get("address") or "Coordinates from user-provided Google Maps link",
            "match_precision": "user_maps_url",
            "matched_query": google_maps_url,
            "provider": "User Google Maps URL",
            "error": None,
        }

    address = (address_data.get("address") or "").strip()
    if not address:
        return {
            "latitude": None,
            "longitude": None,
            "geocoding_status": "not_attempted",
            "display_name": None,
            "match_precision": None,
            "matched_query": None,
            "provider": "OpenStreetMap Nominatim",
            "error": "No address available for geocoding",
        }

    key = "manual-geocode-v1:" + json.dumps(address_data, sort_keys=True, ensure_ascii=False)
    cached = db.get(GeocodeCache, key)
    if cached and isinstance(cached.result_json, dict):
        cached_result = dict(cached.result_json)
        if cached_result.get("latitude") is not None and cached_result.get("longitude") is not None:
            cached_result.setdefault("provider", "OpenStreetMap Nominatim")
            return cached_result
        if cached_result.get("geocoding_status") == "not_found" and cached.created_at:
            created = cached.created_at
            now = utc_now()
            if created.tzinfo is None:
                created = created.replace(tzinfo=now.tzinfo)
            if created >= now - timedelta(minutes=30):
                cached_result.setdefault("provider", "OpenStreetMap Nominatim")
                return cached_result

    settings = get_settings()
    started = time.monotonic()
    with _geocode_lock:
        delay = settings.nominatim_min_interval_seconds - (time.monotonic() - _last_geocode_at)
        if delay > 0:
            time.sleep(delay)
        result = location_processor.geocode_address(address_data, verbose=False)
        _last_geocode_at = time.monotonic()

    latency_ms = int((time.monotonic() - started) * 1000)
    result["provider"] = "OpenStreetMap Nominatim"

    if result.get("geocoding_status") in ("coordinates_found", "not_found"):
        existing = db.get(GeocodeCache, key)
        if existing:
            existing.result_json = result
            existing.created_at = utc_now()
        else:
            db.add(GeocodeCache(address_key=key, result_json=result, created_at=utc_now()))

    db.add(
        ApiUsage(
            user_id=user_id,
            job_id=job_id,
            provider="nominatim",
            operation="manual_geocode",
            latency_ms=latency_ms,
            success=result.get("geocoding_status") != "error",
        )
    )
    db.commit()
    return result
