from __future__ import annotations

import hashlib
import json
import logging
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

import location_processor
from app.api.deps import get_current_user
from app.core.security import (
    enforce_rate_limit,
    utc_now,
    validate_optional_instagram_url,
    validate_optional_maps_url,
)
from app.database.models import ManualAnalysisJob, SavedPlace, User
from app.database.session import get_db
from app.services.credit_service import (
    confirm_reserved_credit,
    get_credit_summary,
    refund_reserved_credit,
    reserve_credit_for_job,
)
from app.services.geocoding_service import resolve_manual_coordinates
from app.services.manual_gemini_service import run_manual_gemini_analysis

logger = logging.getLogger("spotloc.manual.reels")
router = APIRouter(prefix="/api/manual/reels", tags=["manual-reels"])


class ManualAnalyzeRequest(BaseModel):
    reel_url: str | None = Field(default=None, max_length=2048)
    caption: str | None = Field(default=None, max_length=4000)
    business_name: str | None = Field(default=None, max_length=200)
    branch_name: str | None = Field(default=None, max_length=160)
    full_address: str | None = Field(default=None, max_length=1000)
    street: str | None = Field(default=None, max_length=256)
    locality: str | None = Field(default=None, max_length=256)
    city: str | None = Field(default=None, max_length=128)
    state: str | None = Field(default=None, max_length=128)
    postal_code: str | None = Field(default=None, max_length=32)
    google_maps_url: str | None = Field(default=None, max_length=2048)
    landmarks: str | None = Field(default=None, max_length=1000)

    @field_validator("reel_url")
    @classmethod
    def check_reel_url(cls, v: str | None) -> str | None:
        return validate_optional_instagram_url(v)

    @field_validator("google_maps_url")
    @classmethod
    def check_maps_url(cls, v: str | None) -> str | None:
        return validate_optional_maps_url(v)


class ManualConfirmRequest(BaseModel):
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
    notes: str | None = Field(default=None, max_length=1000)
    user_confirmed: bool = True

    @field_validator("google_maps_url")
    @classmethod
    def check_maps_url(cls, v: str | None) -> str | None:
        return validate_optional_maps_url(v)


def _clean_str(v: str | None) -> str | None:
    if v is None:
        return None
    s = v.strip()
    return s if s else None


def _has_minimum_identifying_info(payload: dict[str, Any]) -> tuple[bool, list[str]]:
    """
    Validate that the user provided enough clues to identify a place
    BEFORE reserving a credit. Never require every field.
    """
    has_business = bool(payload.get("business_name"))
    has_caption_clue = bool(payload.get("caption") and len(payload["caption"]) >= 10)
    has_location_clue = any(
        bool(payload.get(k))
        for k in ("full_address", "street", "locality", "city", "postal_code", "google_maps_url", "landmarks")
    )

    if has_business or has_location_clue or has_caption_clue:
        # Still ensure a bare 1-word generic input without location or business isn't accepted
        if has_business or has_location_clue:
            return True, []
        if has_caption_clue and len(payload["caption"].split()) >= 3:
            return True, []

    return False, [
        "Please provide at least a business name, an address/locality/city, a Google Maps link, or a descriptive Reel caption."
    ]


def _compute_fingerprint(user_id: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps({"u": user_id, "p": payload}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _serialize_job(job: ManualAnalysisJob, credits: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "job_id": job.job_id,
        "reel_url": job.reel_url,
        "status": job.status,
        "stage": job.stage,
        "credit_status": job.credit_status,
        "user_provided": job.user_input_json,
        "result": job.ai_result_json,
        "confirmed_place_id": job.confirmed_place_id,
        "error_code": job.error_code,
        "error_message": job.error_message,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }
    if credits is not None:
        out["credits"] = credits
    return out


@router.get("")
def list_manual_jobs(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(ManualAnalysisJob)
        .where(ManualAnalysisJob.user_id == user.user_id)
        .order_by(ManualAnalysisJob.created_at.desc())
        .limit(50)
    ).all()
    return [_serialize_job(r) for r in rows]


@router.post("/analyze", status_code=201)
def analyze_manual_reel(
    body: ManualAnalyzeRequest,
    idempotency_key: str | None = Header(default=None, alias="X-Idempotency-Key"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """
    Manual Entry Analysis Workflow:
    1. Validate user input (insufficient info returns 422 with ZERO credit charge).
    2. Check idempotency / duplicate submission protection.
    3. Reserve 1 credit transactionally (402 if 0 credits remaining).
    4. Send ONLY user-supplied details to Gemini Flash (ZERO Apify / Instagram fetching!).
    5. Geocode resolved address via Nominatim / user Google Maps URL.
    6. Auto-refund reserved credit if Gemini/system fails OR if info is too vague.
    7. Return structured result clearly distinguishing user-provided vs AI-suggested details.
    """
    enforce_rate_limit(db, f"manual-analyze:{user.user_id}", max_hits=30, period_seconds=3600)

    cleaned_input = {
        "reel_url": body.reel_url,
        "caption": _clean_str(body.caption),
        "business_name": _clean_str(body.business_name),
        "branch_name": _clean_str(body.branch_name),
        "full_address": _clean_str(body.full_address),
        "street": _clean_str(body.street),
        "locality": _clean_str(body.locality),
        "city": _clean_str(body.city),
        "state": _clean_str(body.state),
        "postal_code": _clean_str(body.postal_code),
        "google_maps_url": body.google_maps_url,
        "landmarks": _clean_str(body.landmarks),
    }

    ok, missing = _has_minimum_identifying_info(cleaned_input)
    if not ok:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "insufficient_information",
                "message": missing[0],
                "missing_details": missing,
            },
        )

    # 1. Explicit idempotency key check
    if idempotency_key:
        existing_idem = db.scalar(
            select(ManualAnalysisJob).where(
                ManualAnalysisJob.user_id == user.user_id,
                ManualAnalysisJob.idempotency_key == idempotency_key[:128],
            )
        )
        if existing_idem:
            return _serialize_job(existing_idem, get_credit_summary(db, user.user_id))

    # 2. Prevent accidental double-click duplicate submissions within 5 minutes
    fingerprint = _compute_fingerprint(user.user_id, cleaned_input)
    recent_cutoff = utc_now() - timedelta(minutes=5)
    existing_dup = db.scalar(
        select(ManualAnalysisJob)
        .where(
            ManualAnalysisJob.user_id == user.user_id,
            ManualAnalysisJob.submission_fingerprint == fingerprint,
            ManualAnalysisJob.status.in_(("analyzing", "awaiting_confirmation", "confirmed")),
            ManualAnalysisJob.created_at >= recent_cutoff,
        )
        .order_by(ManualAnalysisJob.created_at.desc())
    )
    if existing_dup:
        return _serialize_job(existing_dup, get_credit_summary(db, user.user_id))

    # 3. Create manual job & atomically reserve 1 credit
    job = ManualAnalysisJob(
        user_id=user.user_id,
        reel_url=cleaned_input["reel_url"],
        status="analyzing",
        stage="analyzing",
        credit_status="none",
        idempotency_key=idempotency_key[:128] if idempotency_key else None,
        submission_fingerprint=fingerprint,
        user_input_json=cleaned_input,
    )
    db.add(job)
    db.flush()

    reserve_credit_for_job(db, user.user_id, job.job_id)
    job.credit_status = "reserved"
    db.commit()

    # 4. Run manual-only Gemini analysis + Nominatim geocoding with guaranteed auto-refund on system error
    try:
        ai_res = run_manual_gemini_analysis(
            db=db,
            user_input=cleaned_input,
            user_id=user.user_id,
            job_id=job.job_id,
        )
        analysis = ai_res.analysis

        # If Gemini determines info is insufficient, refund credit immediately so user can refine input
        if not analysis.get("sufficient_information", True):
            refund_reserved_credit(db, user.user_id, job.job_id, "Insufficient location information provided")
            job.status = "needs_more_info"
            job.stage = "needs_more_info"
            job.credit_status = "refunded"
            missing_list = analysis.get("missing_details") or [
                "Please add a business name, street, locality, or city so SpotLoc can locate this place."
            ]
            job.error_code = "insufficient_information"
            job.error_message = " ".join(missing_list)
            job.ai_result_json = {
                "sufficient_information": False,
                "missing_details": missing_list,
                "user_provided": cleaned_input,
                "ai_suggested": None,
            }
            db.commit()
            db.refresh(job)
            return _serialize_job(job, get_credit_summary(db, user.user_id))

        # Merge user-supplied fields with AI suggestions while clearly distinguishing provenance
        biz = analysis.get("primary_business") or {}
        loc = analysis.get("location_analysis") or {}

        merged_for_geocode = {
            "primary_business": {
                "name": cleaned_input["business_name"] or biz.get("name"),
                "category": biz.get("category"),
                "instagram_username": biz.get("instagram_username"),
            },
            "location_analysis": {
                "original_address_text": cleaned_input["full_address"] or loc.get("original_address_text"),
                "building_number": loc.get("building_number"),
                "street": cleaned_input["street"] or loc.get("street"),
                "block": loc.get("block"),
                "locality": cleaned_input["locality"] or loc.get("locality"),
                "city": cleaned_input["city"] or loc.get("city"),
                "district": loc.get("district"),
                "state": cleaned_input["state"] or loc.get("state"),
                "country": loc.get("country") or "India",
                "postal_code": cleaned_input["postal_code"] or loc.get("postal_code"),
                "reconstructed_address": loc.get("reconstructed_address"),
            },
        }
        normalized = location_processor.normalize_address(merged_for_geocode)
        formatted_address = (
            cleaned_input["full_address"]
            or normalized.get("address")
            or loc.get("reconstructed_address")
            or loc.get("original_address_text")
            or ""
        )
        normalized["address"] = formatted_address

        coords = resolve_manual_coordinates(
            db=db,
            address_data=normalized,
            google_maps_url=cleaned_input["google_maps_url"],
            user_id=user.user_id,
            job_id=job.job_id,
        )

        postcode = cleaned_input["postal_code"] or loc.get("postal_code")
        postcode_conflict = bool(
            postcode
            and coords.get("display_name")
            and str(postcode) not in str(coords["display_name"])
        )

        business_name_final = cleaned_input["business_name"] or biz.get("name")
        branch_name_final = cleaned_input["branch_name"] or biz.get("branch_name")

        result_payload: dict[str, Any] = {
            "sufficient_information": True,
            "reel_url": cleaned_input["reel_url"],
            "user_provided": cleaned_input,
            "ai_suggested": {
                "business": {
                    "name": biz.get("name"),
                    "branch_name": biz.get("branch_name"),
                    "category": biz.get("category"),
                    "instagram_username": biz.get("instagram_username"),
                },
                "address": {
                    **loc,
                    "full_address": formatted_address,
                },
                "reasoning_summary": analysis.get("reasoning_summary"),
                "model": ai_res.model,
                "prompt_version": ai_res.prompt_version,
            },
            # Unified review structure (compatible with ReviewModal mapper)
            "business": {
                "name": business_name_final,
                "branch_name": branch_name_final,
                "category": biz.get("category") or "Place",
                "instagram_username": biz.get("instagram_username"),
            },
            "address": {
                **merged_for_geocode["location_analysis"],
                "full_address": formatted_address,
                "landmarks": cleaned_input["landmarks"] or loc.get("landmarks"),
                "google_maps_url": cleaned_input["google_maps_url"],
            },
            "coordinates": {
                "latitude": coords.get("latitude"),
                "longitude": coords.get("longitude"),
            },
            "geocoding": {
                "status": coords.get("geocoding_status"),
                "display_name": coords.get("display_name"),
                "provider": coords.get("provider") or "OpenStreetMap Nominatim",
                "match_precision": coords.get("match_precision"),
                "matched_query": coords.get("matched_query"),
            },
            "verification": {
                "business_verified": False,
                "address_verified": False,
                "coordinates_verified": False,
                "user_confirmed": False,
                "status": (
                    "needs_confirmation"
                    if postcode_conflict or not formatted_address or coords.get("latitude") is None
                    else "user_review_required"
                ),
                "postal_code_conflict": postcode_conflict,
            },
            "confidence": analysis.get("confidence") or {},
            "uncertainties": analysis.get("uncertainties") or [],
        }

        job.status = "awaiting_confirmation"
        job.stage = "awaiting_confirmation"
        job.ai_result_json = result_payload
        job.error_code = None
        job.error_message = None
        db.commit()
        db.refresh(job)
        return _serialize_job(job, get_credit_summary(db, user.user_id))

    except Exception as exc:
        logger.exception("Manual analysis failed for job %s (%s); issuing automatic credit refund", job.job_id, type(exc).__name__)
        refund_reserved_credit(db, user.user_id, job.job_id, f"System error: {type(exc).__name__}")
        job.status = "failed"
        job.stage = "failed"
        job.credit_status = "refunded"
        job.error_code = "analysis_system_error"
        job.error_message = (
            "SpotLoc's AI analyzer encountered a temporary error. "
            "Your credit has been automatically refunded — please try again."
        )
        db.commit()
        db.refresh(job)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "analysis_system_error",
                "message": job.error_message,
                "job_id": job.job_id,
                "credit_refunded": True,
                "credits": get_credit_summary(db, user.user_id),
            },
        ) from exc


@router.get("/{job_id}")
def get_manual_job(
    job_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    job = db.scalar(
        select(ManualAnalysisJob).where(
            ManualAnalysisJob.job_id == job_id,
            ManualAnalysisJob.user_id == user.user_id,
        )
    )
    if not job:
        raise HTTPException(status_code=404, detail="Manual analysis job not found.")
    return _serialize_job(job, get_credit_summary(db, user.user_id))


@router.post("/{job_id}/confirm", status_code=201)
def confirm_manual_job(
    job_id: str,
    body: ManualConfirmRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Save the place ONLY after explicit user confirmation and finalize the reserved credit."""
    if not body.user_confirmed:
        raise HTTPException(status_code=400, detail="Please confirm the location details before saving.")

    job = db.scalar(
        select(ManualAnalysisJob).where(
            ManualAnalysisJob.job_id == job_id,
            ManualAnalysisJob.user_id == user.user_id,
        )
    )
    if not job:
        raise HTTPException(status_code=404, detail="Manual analysis job not found.")

    if job.status == "confirmed" and job.confirmed_place_id:
        existing_place = db.get(SavedPlace, job.confirmed_place_id)
        credits = get_credit_summary(db, user.user_id)
        return {
            "place_id": job.confirmed_place_id,
            "reel_id": job.confirmed_place_id,
            "job_id": job.job_id,
            "status": "confirmed",
            "business_name": existing_place.business_name if existing_place else body.business_name,
            "credits": credits,
            **credits,
        }

    if job.status != "awaiting_confirmation":
        raise HTTPException(
            status_code=409,
            detail=f"This manual job cannot be confirmed from status '{job.status}'.",
        )

    loc_payload = body.model_dump()
    loc_payload["reel_url"] = job.reel_url
    loc_payload["verification_status"] = "user_confirmed"
    loc_payload["user_confirmed"] = True

    place = SavedPlace(
        user_id=user.user_id,
        manual_job_id=job.job_id,
        reel_url=job.reel_url,
        business_name=body.business_name.strip(),
        branch_name=_clean_str(body.branch_name),
        category=_clean_str(body.category) or "Place",
        instagram_username=_clean_str(body.instagram_username),
        address=body.address.strip(),
        street=_clean_str(body.street),
        locality=_clean_str(body.locality),
        city=_clean_str(body.city),
        state=_clean_str(body.state),
        postal_code=_clean_str(body.postal_code),
        google_maps_url=body.google_maps_url,
        landmarks=_clean_str(body.landmarks),
        latitude=body.latitude,
        longitude=body.longitude,
        location_json=loc_payload,
        verification_status="user_confirmed",
        user_confirmed=True,
        notes=_clean_str(body.notes),
    )
    db.add(place)
    db.flush()

    confirm_reserved_credit(db, user.user_id, job.job_id, place.place_id)
    job.status = "confirmed"
    job.stage = "confirmed"
    job.credit_status = "consumed"
    job.confirmed_place_id = place.place_id
    db.commit()
    db.refresh(place)

    credits = get_credit_summary(db, user.user_id)
    return {
        "place_id": place.place_id,
        "reel_id": place.place_id,
        "job_id": job.job_id,
        "status": "confirmed",
        "business_name": place.business_name,
        "branch_name": place.branch_name,
        "address": place.address,
        "latitude": place.latitude,
        "longitude": place.longitude,
        "created_at": place.created_at.isoformat() if place.created_at else None,
        "credits": credits,
        **credits,
    }


@router.post("/{job_id}/cancel")
def cancel_manual_job(
    job_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Cancel an unconfirmed manual analysis job and refund the reserved credit (idempotent)."""
    job = db.scalar(
        select(ManualAnalysisJob).where(
            ManualAnalysisJob.job_id == job_id,
            ManualAnalysisJob.user_id == user.user_id,
        )
    )
    if not job:
        raise HTTPException(status_code=404, detail="Manual analysis job not found.")

    if job.status == "confirmed":
        raise HTTPException(status_code=409, detail="Confirmed places cannot be canceled; delete the saved place instead.")

    refunded = refund_reserved_credit(db, user.user_id, job.job_id, "User canceled before confirmation")
    job.status = "canceled"
    job.stage = "canceled"
    if refunded:
        job.credit_status = "refunded"
    db.commit()
    return {
        "job_id": job.job_id,
        "status": job.status,
        "credit_refunded": refunded,
        "credits": get_credit_summary(db, user.user_id),
    }
