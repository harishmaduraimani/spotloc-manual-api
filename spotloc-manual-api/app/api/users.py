from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, record_audit_log
from app.core.security import utc_now_iso, verify_password
from app.database.models import (
    AppFeatureFlag,
    CreditTransaction,
    ManualAnalysisJob,
    SavedPlace,
    User,
    UserPreference,
    UserProfile,
    UserReport,
)
from app.database.session import get_db
from app.services.credit_service import get_credit_summary

router = APIRouter(tags=["users"])


class ProfileUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    city: str | None = Field(default=None, max_length=120)
    country: str | None = Field(default=None, max_length=120)
    timezone: str | None = Field(default=None, max_length=64)


class PreferenceUpdateRequest(BaseModel):
    nearby_notifications_enabled: bool
    proximity_radius_m: int = Field(default=1000, ge=100, le=10000)
    mascot_enabled: bool | None = None
    sound_effects_enabled: bool | None = None


class DeleteAccountRequest(BaseModel):
    password: str = Field(min_length=10, max_length=128)


class UserReportRequest(BaseModel):
    category: str = Field(default="general", max_length=64)
    job_id: str | None = Field(default=None, max_length=64)
    message: str = Field(min_length=5, max_length=2000)


def _get_or_create_pref(db: Session, user_id: str) -> UserPreference:
    pref = db.get(UserPreference, user_id)
    if not pref:
        pref = UserPreference(user_id=user_id)
        db.add(pref)
        db.commit()
        db.refresh(pref)
    return pref


def _get_or_create_profile(db: Session, user_id: str) -> UserProfile:
    prof = db.get(UserProfile, user_id)
    if not prof:
        prof = UserProfile(user_id=user_id)
        db.add(prof)
        db.commit()
        db.refresh(prof)
    return prof


@router.get("/api/config/public")
def get_public_config(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Return non-sensitive frontend feature flags (automatic extraction is always false)."""
    flags = db.scalars(select(AppFeatureFlag)).all()
    flag_map = {f.flag_key: f.enabled for f in flags}
    # Hard guardrail: automatic extraction & Apify are ALWAYS false in Manual Launch Edition
    flag_map["automatic_extraction_enabled"] = False
    flag_map["apify_enabled"] = False
    flag_map["payments_enabled"] = False
    return {
        "edition": "manual_launch",
        "manual_mode": True,
        "feature_flags": flag_map,
    }


@router.get("/api/me")
def get_me(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    credits = get_credit_summary(db, user.user_id)
    profile = _get_or_create_profile(db, user.user_id)
    db.commit()
    return {
        "user_id": user.user_id,
        "email": user.email,
        "role": user.role,
        "plan": user.plan,
        "subscription_status": user.subscription_status,
        "email_verified": user.email_verified,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "profile": {
            "display_name": profile.display_name,
            "city": profile.city,
            "country": profile.country,
            "timezone": profile.timezone,
        },
        "credits": credits,
        "saved_reel_count": credits["saved_reel_count"],
        "reel_limit": credits["reel_limit"],
        "remaining_saves": credits["remaining_saves"],
    }


@router.patch("/api/me")
def update_me(
    body: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    profile = _get_or_create_profile(db, user.user_id)
    if body.display_name is not None:
        profile.display_name = body.display_name.strip() or None
    if body.city is not None:
        profile.city = body.city.strip() or None
    if body.country is not None:
        profile.country = body.country.strip() or None
    if body.timezone is not None:
        profile.timezone = body.timezone.strip() or "Asia/Kolkata"
    db.commit()
    db.refresh(profile)
    return {
        "user_id": user.user_id,
        "email": user.email,
        "profile": {
            "display_name": profile.display_name,
            "city": profile.city,
            "country": profile.country,
            "timezone": profile.timezone,
        },
    }


@router.get("/api/me/credits")
def get_my_credits(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    summary = get_credit_summary(db, user.user_id)
    txs = db.scalars(
        select(CreditTransaction)
        .where(CreditTransaction.user_id == user.user_id)
        .order_by(CreditTransaction.created_at.desc())
        .limit(50)
    ).all()
    db.commit()
    return {
        **summary,
        "transactions": [
            {
                "tx_id": t.tx_id,
                "tx_type": t.tx_type,
                "amount": t.amount,
                "balance_after": t.balance_after,
                "job_id": t.job_id,
                "place_id": t.place_id,
                "note": t.note,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
            for t in txs
        ],
    }


@router.get("/api/me/export")
def export_my_data(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    profile = _get_or_create_profile(db, user.user_id)
    credits = get_credit_summary(db, user.user_id)
    places = db.scalars(
        select(SavedPlace).where(SavedPlace.user_id == user.user_id).order_by(SavedPlace.created_at.desc())
    ).all()
    jobs = db.scalars(
        select(ManualAnalysisJob)
        .where(ManualAnalysisJob.user_id == user.user_id)
        .order_by(ManualAnalysisJob.created_at.desc())
        .limit(100)
    ).all()
    record_audit_log(db, action="user.data_export", actor_user_id=user.user_id, request=request)
    db.commit()
    return {
        "exported_at": utc_now_iso(),
        "edition": "manual_launch",
        "account": {"user_id": user.user_id, "email": user.email, "plan": user.plan},
        "profile": {
            "display_name": profile.display_name,
            "city": profile.city,
            "country": profile.country,
        },
        "credits": credits,
        "saved_places": [
            {
                "place_id": p.place_id,
                "business_name": p.business_name,
                "branch_name": p.branch_name,
                "address": p.address,
                "latitude": p.latitude,
                "longitude": p.longitude,
                "reel_url": p.reel_url,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in places
        ],
        "manual_jobs": [
            {
                "job_id": j.job_id,
                "status": j.status,
                "credit_status": j.credit_status,
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
            for j in jobs
        ],
    }


@router.delete("/api/me", status_code=204)
def delete_account(
    body: DeleteAccountRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    valid, _ = verify_password(body.password, user.password_hash)
    if not valid:
        raise HTTPException(status_code=401, detail="Password is incorrect.")
    record_audit_log(db, action="user.account_deleted", actor_user_id=user.user_id, request=request)
    db.delete(user)
    db.commit()


@router.get("/api/preferences")
def get_preferences(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pref = _get_or_create_pref(db, user.user_id)
    return {
        "nearby_notifications_enabled": pref.nearby_notifications_enabled,
        "proximity_radius_m": pref.proximity_radius_m,
        "mascot_enabled": pref.mascot_enabled,
        "sound_effects_enabled": pref.sound_effects_enabled,
    }


@router.patch("/api/preferences")
def update_preferences(
    body: PreferenceUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pref = _get_or_create_pref(db, user.user_id)
    pref.nearby_notifications_enabled = body.nearby_notifications_enabled
    pref.proximity_radius_m = body.proximity_radius_m
    if body.mascot_enabled is not None:
        pref.mascot_enabled = body.mascot_enabled
    if body.sound_effects_enabled is not None:
        pref.sound_effects_enabled = body.sound_effects_enabled
    db.commit()
    db.refresh(pref)
    return {
        "nearby_notifications_enabled": pref.nearby_notifications_enabled,
        "proximity_radius_m": pref.proximity_radius_m,
        "mascot_enabled": pref.mascot_enabled,
        "sound_effects_enabled": pref.sound_effects_enabled,
    }


@router.post("/api/reports", status_code=201)
def submit_user_report(
    body: UserReportRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    report = UserReport(
        user_id=user.user_id,
        job_id=body.job_id,
        category=body.category.strip(),
        message=body.message.strip(),
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return {"report_id": report.report_id, "status": report.status}
