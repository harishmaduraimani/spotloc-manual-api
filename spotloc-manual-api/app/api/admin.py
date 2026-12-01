from __future__ import annotations

import secrets
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import record_audit_log, require_admin
from app.core.config import get_settings
from app.core.security import utc_now
from app.database.bootstrap import get_global_free_allowance
from app.database.models import (
    ApiUsage,
    AppFeatureFlag,
    AuditLog,
    CreditBalance,
    CreditTransaction,
    ManualAnalysisJob,
    SavedPlace,
    SubscriptionPackage,
    User,
    UserReport,
)
from app.database.session import check_database_health, get_db
from app.services.credit_service import admin_grant_credits, ensure_initial_credits

router = APIRouter(prefix="/api/admin", tags=["admin"])

HARD_BLOCKED_FLAGS = {"automatic_extraction_enabled", "apify_enabled"}


class GrantCreditsRequest(BaseModel):
    amount: int = Field(ge=1, le=10000)
    reason: str = Field(min_length=3, max_length=300)


class FreeAllowanceUpdateRequest(BaseModel):
    free_reel_limit: int = Field(ge=1, le=1000)
    reason: str | None = Field(default="Admin free allowance update", max_length=300)


class SubscriptionPackageUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    price_inr: int | None = Field(default=None, ge=0, le=100000)
    reel_credits: int | None = Field(default=None, ge=1, le=100000)
    status: str | None = Field(default=None, pattern="^(ACTIVE|COMING_SOON)$")
    description: str | None = Field(default=None, max_length=300)


class FeatureFlagUpdateRequest(BaseModel):
    enabled: bool
    value_text: str | None = Field(default=None, max_length=256)


@router.get("/overview")
def admin_overview(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    now = utc_now()
    day_ago = now - timedelta(days=1)
    week_ago = now - timedelta(days=7)
    month_ago = now - timedelta(days=30)

    total_users = db.scalar(select(func.count()).select_from(User)) or 0
    new_today = db.scalar(select(func.count()).select_from(User).where(User.created_at >= day_ago)) or 0
    new_month = db.scalar(select(func.count()).select_from(User).where(User.created_at >= month_ago)) or 0

    dau = db.scalar(select(func.count()).select_from(User).where(User.last_active_at >= day_ago)) or 0
    wau = db.scalar(select(func.count()).select_from(User).where(User.last_active_at >= week_ago)) or 0
    mau = db.scalar(select(func.count()).select_from(User).where(User.last_active_at >= month_ago)) or 0

    total_manual_jobs = db.scalar(select(func.count()).select_from(ManualAnalysisJob)) or 0
    job_status_rows = db.execute(
        select(ManualAnalysisJob.status, func.count(ManualAnalysisJob.job_id)).group_by(ManualAnalysisJob.status)
    ).all()
    jobs_by_status = {st: int(cnt) for st, cnt in job_status_rows}
    successful_analyses = (
        jobs_by_status.get("awaiting_confirmation", 0) + jobs_by_status.get("confirmed", 0)
    )
    failed_analyses = jobs_by_status.get("failed", 0)

    total_saved_places = db.scalar(select(func.count()).select_from(SavedPlace)) or 0

    # Credit consumption totals
    credits_row = db.execute(
        select(
            func.coalesce(func.sum(CreditBalance.used_credits), 0),
            func.coalesce(func.sum(CreditBalance.reserved_credits), 0),
            func.coalesce(func.sum(CreditBalance.available_credits), 0),
            func.coalesce(func.sum(CreditBalance.bonus_credits), 0),
        )
    ).one()

    refund_count = (
        db.scalar(
            select(func.count())
            .select_from(CreditTransaction)
            .where(CreditTransaction.tx_type == "refund")
        )
        or 0
    )

    # Gemini usage & estimated costs (never exposes API keys)
    api_rows = db.execute(
        select(
            ApiUsage.provider,
            func.count(ApiUsage.api_usage_id),
            func.coalesce(func.sum(ApiUsage.prompt_tokens), 0),
            func.coalesce(func.sum(ApiUsage.completion_tokens), 0),
            func.coalesce(func.sum(ApiUsage.total_tokens), 0),
            func.coalesce(func.sum(ApiUsage.estimated_cost_usd), 0.0),
        ).group_by(ApiUsage.provider)
    ).all()
    api_usage = {
        prov: {
            "calls": int(calls),
            "prompt_tokens": int(ptok),
            "completion_tokens": int(ctok),
            "total_tokens": int(ttok),
            "estimated_cost_usd": round(float(cost), 6),
        }
        for prov, calls, ptok, ctok, ttok, cost in api_rows
    }

    open_reports = (
        db.scalar(select(func.count()).select_from(UserReport).where(UserReport.status == "open")) or 0
    )

    return {
        "generated_at": now.isoformat(),
        "edition": "manual_launch",
        "database_healthy": check_database_health(),
        "config": get_settings().safe_summary(),
        "free_allowance_current": get_global_free_allowance(db),
        "users": {
            "total": total_users,
            "new_today": new_today,
            "new_30d": new_month,
            "dau": dau,
            "wau": wau,
            "mau": mau,
        },
        "manual_submissions": {
            "total": total_manual_jobs,
            "successful": successful_analyses,
            "failed": failed_analyses,
            "by_status": jobs_by_status,
            "total_saved_places": total_saved_places,
        },
        "credits": {
            "total_used": int(credits_row[0]),
            "total_reserved": int(credits_row[1]),
            "total_available": int(credits_row[2]),
            "total_bonus_granted": int(credits_row[3]),
            "automatic_refunds": int(refund_count),
        },
        "api_usage": api_usage,
        "open_reports": open_reports,
    }


@router.get("/users")
def admin_list_users(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    total = db.scalar(select(func.count()).select_from(User)) or 0
    users = db.scalars(select(User).order_by(User.created_at.desc()).limit(limit).offset(offset)).all()

    items = []
    for u in users:
        bal = ensure_initial_credits(db, u.user_id)
        items.append(
            {
                "user_id": u.user_id,
                "email": u.email,
                "role": u.role,
                "plan": u.plan,
                "free_allowance": bal.free_allowance,
                "bonus_credits": bal.bonus_credits,
                "available_credits": bal.available_credits,
                "reserved_credits": bal.reserved_credits,
                "used_credits": bal.used_credits,
                "last_active_at": u.last_active_at.isoformat() if u.last_active_at else None,
                "created_at": u.created_at.isoformat() if u.created_at else None,
            }
        )
    db.commit()
    return {"total": total, "limit": limit, "offset": offset, "items": items}


@router.post("/users/{user_id}/credits/grant")
def admin_grant_user_credits(
    user_id: str,
    body: GrantCreditsRequest,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    grant_id = secrets.token_urlsafe(12)
    bal = admin_grant_credits(
        db=db,
        user_id=user_id,
        amount=body.amount,
        admin_user_id=admin.user_id,
        reason=body.reason,
        grant_id=grant_id,
    )
    record_audit_log(
        db,
        action="admin.grant_credits",
        actor_user_id=admin.user_id,
        target_type="user",
        target_id=user_id,
        request=request,
        details={"amount": body.amount, "reason": body.reason, "new_available": bal.available_credits},
    )
    db.commit()
    return {
        "user_id": user_id,
        "email": target.email,
        "granted": body.amount,
        "available_credits": bal.available_credits,
        "bonus_credits": bal.bonus_credits,
        "used_credits": bal.used_credits,
    }


@router.patch("/config/free-allowance")
def admin_update_free_allowance(
    body: FreeAllowanceUpdateRequest,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    previous = get_global_free_allowance(db)
    flag = db.get(AppFeatureFlag, "free_reel_limit")
    if not flag:
        flag = AppFeatureFlag(
            flag_key="free_reel_limit",
            enabled=True,
            value_text=str(body.free_reel_limit),
            description="Default free credits granted to new users",
            updated_by=admin.user_id,
        )
        db.add(flag)
    else:
        flag.value_text = str(body.free_reel_limit)
        flag.updated_by = admin.user_id

    free_pkg = db.get(SubscriptionPackage, "free")
    if free_pkg:
        free_pkg.reel_credits = body.free_reel_limit
        free_pkg.description = f"{body.free_reel_limit} Reel saves"

    record_audit_log(
        db,
        action="admin.update_free_allowance",
        actor_user_id=admin.user_id,
        target_type="config",
        target_id="free_reel_limit",
        request=request,
        details={"previous": previous, "updated": body.free_reel_limit, "reason": body.reason},
    )
    db.commit()
    return {"previous": previous, "free_reel_limit": body.free_reel_limit}


@router.get("/subscriptions/plans")
def admin_list_plans(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(select(SubscriptionPackage).order_by(SubscriptionPackage.sort_order.asc())).all()
    return [
        {
            "package_code": p.package_code,
            "display_name": p.display_name,
            "price_inr": p.price_inr,
            "reel_credits": p.reel_credits,
            "status": p.status,
            "purchase_enabled": False,
            "description": p.description,
        }
        for p in rows
    ]


@router.patch("/subscriptions/plans/{package_code}")
def admin_update_plan(
    package_code: str,
    body: SubscriptionPackageUpdateRequest,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    pkg = db.get(SubscriptionPackage, package_code)
    if not pkg:
        raise HTTPException(status_code=404, detail="Subscription package not found.")

    if body.display_name is not None:
        pkg.display_name = body.display_name.strip()
    if body.price_inr is not None:
        pkg.price_inr = body.price_inr
    if body.reel_credits is not None:
        pkg.reel_credits = body.reel_credits
    if body.status is not None and package_code != "free":
        pkg.status = body.status
    if body.description is not None:
        pkg.description = body.description.strip()
    # Paid purchases remain strictly disabled in Manual Launch Edition
    pkg.purchase_enabled = False

    record_audit_log(
        db,
        action="admin.update_subscription_package",
        actor_user_id=admin.user_id,
        target_type="subscription_package",
        target_id=package_code,
        request=request,
        details=body.model_dump(exclude_none=True),
    )
    db.commit()
    db.refresh(pkg)
    return {
        "package_code": pkg.package_code,
        "display_name": pkg.display_name,
        "price_inr": pkg.price_inr,
        "reel_credits": pkg.reel_credits,
        "status": pkg.status,
        "purchase_enabled": False,
        "description": pkg.description,
    }


@router.get("/errors")
def admin_view_errors_and_reports(
    limit: int = Query(default=50, ge=1, le=200),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    failed_jobs = db.scalars(
        select(ManualAnalysisJob)
        .where(ManualAnalysisJob.status.in_(("failed", "needs_more_info")))
        .order_by(ManualAnalysisJob.updated_at.desc())
        .limit(limit)
    ).all()
    reports = db.scalars(
        select(UserReport).order_by(UserReport.created_at.desc()).limit(limit)
    ).all()
    return {
        "failed_analyses": [
            {
                "job_id": j.job_id,
                "user_id": j.user_id,
                "status": j.status,
                "credit_status": j.credit_status,
                "error_code": j.error_code,
                "error_message": j.error_message,
                "updated_at": j.updated_at.isoformat() if j.updated_at else None,
            }
            for j in failed_jobs
        ],
        "user_reports": [
            {
                "report_id": r.report_id,
                "user_id": r.user_id,
                "job_id": r.job_id,
                "category": r.category,
                "message": r.message,
                "status": r.status,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in reports
        ],
    }


@router.get("/feature-flags")
def admin_list_feature_flags(
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(select(AppFeatureFlag).order_by(AppFeatureFlag.flag_key.asc())).all()
    return [
        {
            "flag_key": f.flag_key,
            "enabled": False if f.flag_key in HARD_BLOCKED_FLAGS else f.enabled,
            "value_text": f.value_text,
            "description": f.description,
            "locked": f.flag_key in HARD_BLOCKED_FLAGS,
        }
        for f in rows
    ]


@router.patch("/feature-flags/{flag_key}")
def admin_update_feature_flag(
    flag_key: str,
    body: FeatureFlagUpdateRequest,
    request: Request,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if flag_key in HARD_BLOCKED_FLAGS and body.enabled:
        raise HTTPException(
            status_code=403,
            detail="Automatic extraction and Apify cannot be enabled in Manual Launch Edition.",
        )

    flag = db.get(AppFeatureFlag, flag_key)
    if not flag:
        flag = AppFeatureFlag(
            flag_key=flag_key,
            enabled=body.enabled,
            value_text=body.value_text,
            updated_by=admin.user_id,
        )
        db.add(flag)
    else:
        flag.enabled = False if flag_key in HARD_BLOCKED_FLAGS else body.enabled
        if body.value_text is not None:
            flag.value_text = body.value_text
        flag.updated_by = admin.user_id

    record_audit_log(
        db,
        action="admin.update_feature_flag",
        actor_user_id=admin.user_id,
        target_type="feature_flag",
        target_id=flag_key,
        request=request,
        details={"enabled": flag.enabled, "value_text": flag.value_text},
    )
    db.commit()
    return {
        "flag_key": flag.flag_key,
        "enabled": flag.enabled,
        "value_text": flag.value_text,
        "locked": flag.flag_key in HARD_BLOCKED_FLAGS,
    }


@router.get("/audit-logs")
def admin_audit_logs(
    limit: int = Query(default=50, ge=1, le=200),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)).all()
    return [
        {
            "audit_id": r.audit_id,
            "actor_user_id": r.actor_user_id,
            "action": r.action,
            "target_type": r.target_type,
            "target_id": r.target_id,
            "details": r.details_json,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
