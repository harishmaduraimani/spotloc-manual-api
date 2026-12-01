from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.security import validate_optional_instagram_url, validate_optional_maps_url
from app.database.models import SavedPlace, User
from app.database.session import get_db
from app.services.credit_service import deduct_credit_direct_save, get_credit_summary

router = APIRouter(tags=["places"])

AUTO_EXTRACTION_DISABLED_DETAIL = {
    "code": "automatic_extraction_disabled",
    "message": (
        "Automatic Reel extraction is disabled in SpotLoc Early Access / Manual Launch Edition. "
        "Please use POST /api/manual/reels/analyze with manually entered place details."
    ),
}


class SavePlaceRequest(BaseModel):
    reel_url: str | None = Field(default=None, max_length=2048)
    business_name: str = Field(min_length=1, max_length=200)
    branch_name: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=128)
    instagram_username: str | None = Field(default=None, max_length=128)
    address: str = Field(min_length=1, max_length=1000)
    street: str | None = Field(default=None, max_length=256)
    locality: str | None = Field(default=None, max_length=256)
    city: str | None = Field(default=None, max_length=128)
    state: str | None = Field(default=None, max_length=128)
    postal_code: str | None = Field(default=None, max_length=32)
    google_maps_url: str | None = Field(default=None, max_length=2048)
    landmarks: str | None = Field(default=None, max_length=1000)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    verification_status: str = Field(
        default="user_confirmed",
        pattern="^(needs_confirmation|user_confirmed|user_review_required)$",
    )
    user_confirmed: bool = True
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("reel_url")
    @classmethod
    def check_reel_url(cls, v: str | None) -> str | None:
        return validate_optional_instagram_url(v)

    @field_validator("google_maps_url")
    @classmethod
    def check_maps_url(cls, v: str | None) -> str | None:
        return validate_optional_maps_url(v)


class PatchPlaceRequest(BaseModel):
    business_name: str | None = Field(default=None, min_length=1, max_length=200)
    branch_name: str | None = Field(default=None, max_length=160)
    category: str | None = Field(default=None, max_length=128)
    instagram_username: str | None = Field(default=None, max_length=128)
    address: str | None = Field(default=None, min_length=1, max_length=1000)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    google_maps_url: str | None = Field(default=None, max_length=2048)
    landmarks: str | None = Field(default=None, max_length=1000)
    verification_status: str | None = Field(
        default=None,
        pattern="^(needs_confirmation|user_confirmed|user_review_required)$",
    )
    user_confirmed: bool | None = None
    notes: str | None = Field(default=None, max_length=1000)

    @field_validator("google_maps_url")
    @classmethod
    def check_maps_url(cls, v: str | None) -> str | None:
        return validate_optional_maps_url(v)


def _serialize_place(p: SavedPlace) -> dict[str, Any]:
    loc_dict = dict(p.location_json) if isinstance(p.location_json, dict) else {}
    loc_dict.setdefault("reel_url", p.reel_url)
    loc_dict.setdefault("business_name", p.business_name)
    loc_dict.setdefault("branch_name", p.branch_name)
    loc_dict.setdefault("category", p.category)
    loc_dict.setdefault("address", p.address)
    loc_dict.setdefault("latitude", p.latitude)
    loc_dict.setdefault("longitude", p.longitude)
    loc_dict.setdefault("google_maps_url", p.google_maps_url)
    loc_dict.setdefault("landmarks", p.landmarks)
    loc_dict["user_confirmed"] = bool(p.user_confirmed)
    loc_dict["verification_status"] = p.verification_status

    return {
        "place_id": p.place_id,
        "reel_id": p.place_id,  # Alias for seamless SpotLoc mobile UI compatibility
        "manual_job_id": p.manual_job_id,
        "reel_url": p.reel_url or "",
        "business_name": p.business_name,
        "branch_name": p.branch_name,
        "category": p.category or "Place",
        "instagram_username": p.instagram_username,
        "address": p.address,
        "street": p.street,
        "locality": p.locality,
        "city": p.city,
        "state": p.state,
        "postal_code": p.postal_code,
        "google_maps_url": p.google_maps_url,
        "landmarks": p.landmarks,
        "latitude": p.latitude,
        "longitude": p.longitude,
        "location_json": json.dumps(loc_dict),
        "location": loc_dict,
        "verification_status": p.verification_status,
        "user_confirmed": bool(p.user_confirmed),
        "notes": p.notes,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


# ---------------------------------------------------------------------------
# STRICT SERVER-SIDE BLOCK ON ALL AUTOMATIC EXTRACTION ENDPOINTS (HTTP 403)
# ---------------------------------------------------------------------------
@router.post("/api/reels/analyze")
def blocked_auto_analyze(_user: User = Depends(get_current_user)) -> None:
    raise HTTPException(status_code=403, detail=AUTO_EXTRACTION_DISABLED_DETAIL)


@router.post("/api/reel-jobs")
def blocked_create_auto_job(_user: User = Depends(get_current_user)) -> None:
    raise HTTPException(status_code=403, detail=AUTO_EXTRACTION_DISABLED_DETAIL)


@router.get("/api/reel-jobs")
def blocked_list_auto_jobs(_user: User = Depends(get_current_user)) -> None:
    raise HTTPException(status_code=403, detail=AUTO_EXTRACTION_DISABLED_DETAIL)


@router.get("/api/reel-jobs/{job_id}")
def blocked_get_auto_job(job_id: str, _user: User = Depends(get_current_user)) -> None:
    raise HTTPException(status_code=403, detail=AUTO_EXTRACTION_DISABLED_DETAIL)


# ---------------------------------------------------------------------------
# SAVED PLACES (Private per user_id)
# ---------------------------------------------------------------------------
@router.get("/api/places")
@router.get("/api/reels")
def list_places(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(SavedPlace)
        .where(SavedPlace.user_id == user.user_id)
        .order_by(SavedPlace.created_at.desc())
    ).all()
    return [_serialize_place(r) for r in rows]


@router.post("/api/places", status_code=201)
@router.post("/api/reels/save", status_code=201)
def create_place(
    body: SavePlaceRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if not body.user_confirmed:
        raise HTTPException(status_code=400, detail="Please confirm the location details before saving.")

    values = body.model_dump()
    values["verification_status"] = "user_confirmed"
    values["user_confirmed"] = True

    place = SavedPlace(
        user_id=user.user_id,
        reel_url=body.reel_url,
        business_name=body.business_name.strip(),
        branch_name=(body.branch_name or "").strip() or None,
        category=(body.category or "Place").strip(),
        instagram_username=(body.instagram_username or "").strip().lstrip("@") or None,
        address=body.address.strip(),
        street=(body.street or "").strip() or None,
        locality=(body.locality or "").strip() or None,
        city=(body.city or "").strip() or None,
        state=(body.state or "").strip() or None,
        postal_code=(body.postal_code or "").strip() or None,
        google_maps_url=body.google_maps_url,
        landmarks=(body.landmarks or "").strip() or None,
        latitude=body.latitude,
        longitude=body.longitude,
        location_json=values,
        verification_status="user_confirmed",
        user_confirmed=True,
        notes=(body.notes or "").strip() or None,
    )
    db.add(place)
    db.flush()

    deduct_credit_direct_save(db, user.user_id, place.place_id)
    db.commit()
    db.refresh(place)

    credits = get_credit_summary(db, user.user_id)
    return {
        **_serialize_place(place),
        "credits": credits,
        **credits,
    }


@router.patch("/api/places/{place_id}")
@router.patch("/api/reels/{place_id}")
def update_place(
    place_id: str,
    body: PatchPlaceRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    row = db.scalar(
        select(SavedPlace).where(
            SavedPlace.place_id == place_id,
            SavedPlace.user_id == user.user_id,
        )
    )
    if not row:
        raise HTTPException(status_code=404, detail="Saved place not found.")

    loc = dict(row.location_json) if isinstance(row.location_json, dict) else {}
    for attr in (
        "business_name",
        "branch_name",
        "category",
        "instagram_username",
        "address",
        "latitude",
        "longitude",
        "google_maps_url",
        "landmarks",
        "notes",
    ):
        val = getattr(body, attr)
        if val is not None:
            clean_val = val.strip() if isinstance(val, str) else val
            setattr(row, attr, clean_val)
            loc[attr] = clean_val

    if body.user_confirmed is not None:
        row.user_confirmed = bool(body.user_confirmed)
        loc["user_confirmed"] = row.user_confirmed
        if row.user_confirmed:
            row.verification_status = "user_confirmed"
    if body.verification_status is not None and not (body.user_confirmed is True):
        row.verification_status = body.verification_status
    loc["verification_status"] = row.verification_status

    row.location_json = loc
    db.commit()
    db.refresh(row)
    return _serialize_place(row)


@router.delete("/api/places/{place_id}", status_code=204)
@router.delete("/api/reels/{place_id}", status_code=204)
def delete_place(
    place_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    row = db.scalar(
        select(SavedPlace).where(
            SavedPlace.place_id == place_id,
            SavedPlace.user_id == user.user_id,
        )
    )
    if not row:
        raise HTTPException(status_code=404, detail="Saved place not found.")
    db.delete(row)
    db.commit()
