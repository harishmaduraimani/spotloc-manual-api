from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.database.models import (
    AdminAccount,
    AppFeatureFlag,
    SubscriptionPackage,
    User,
)
from app.database.session import Base, get_engine, get_session_factory

logger = logging.getLogger("spotloc.manual.bootstrap")


def init_database() -> None:
    engine = get_engine()
    Base.metadata.create_all(bind=engine)
    with get_session_factory()() as db:
        seed_subscription_packages(db)
        seed_feature_flags(db)
        sync_bootstrap_admins(db)


def seed_subscription_packages(db: Session) -> None:
    settings = get_settings()
    defaults = [
        {
            "package_code": "free",
            "display_name": "FREE",
            "price_inr": 0,
            "currency": "INR",
            "reel_credits": settings.free_reel_limit,
            "status": "ACTIVE",
            "purchase_enabled": False,
            "sort_order": 1,
            "description": f"{settings.free_reel_limit} Reel saves",
        },
        {
            "package_code": "starter",
            "display_name": "STARTER",
            "price_inr": 99,
            "currency": "INR",
            "reel_credits": 100,
            "status": "COMING_SOON",
            "purchase_enabled": False,
            "sort_order": 2,
            "description": "100 Reel credits",
        },
        {
            "package_code": "pro",
            "display_name": "PRO",
            "price_inr": 199,
            "currency": "INR",
            "reel_credits": 250,
            "status": "COMING_SOON",
            "purchase_enabled": False,
            "sort_order": 3,
            "description": "250 Reel credits",
        },
        {
            "package_code": "premium",
            "display_name": "PREMIUM",
            "price_inr": 499,
            "currency": "INR",
            "reel_credits": 500,
            "status": "COMING_SOON",
            "purchase_enabled": False,
            "sort_order": 4,
            "description": "500 Reel credits",
        },
    ]
    changed = False
    for pkg in defaults:
        if not db.get(SubscriptionPackage, pkg["package_code"]):
            db.add(SubscriptionPackage(**pkg))
            changed = True
    if changed:
        db.commit()


def seed_feature_flags(db: Session) -> None:
    settings = get_settings()
    defaults = [
        ("free_reel_limit", True, str(settings.free_reel_limit), "Default free credits granted to new users"),
        ("creator_guide_enabled", True, None, "Show Creator Location Guide card on Home screen"),
        ("subscription_portal_enabled", True, None, "Show Coming Soon Subscription Portal"),
        ("mascot_enabled", True, None, "Enable Pinny animated SpotLoc mascot"),
        ("sound_effects_enabled", True, None, "Enable subtle notification chimes"),
        ("automatic_extraction_enabled", False, "disabled", "Hard-disabled in Manual Launch Edition"),
    ]
    changed = False
    for key, enabled, val_text, desc in defaults:
        if not db.get(AppFeatureFlag, key):
            db.add(
                AppFeatureFlag(
                    flag_key=key,
                    enabled=enabled,
                    value_text=val_text,
                    description=desc,
                )
            )
            changed = True
    if changed:
        db.commit()


def get_global_free_allowance(db: Session) -> int:
    flag = db.get(AppFeatureFlag, "free_reel_limit")
    if flag and flag.value_text:
        try:
            val = int(flag.value_text)
            if val >= 0:
                return val
        except ValueError:
            pass
    return get_settings().free_reel_limit


def sync_bootstrap_admins(db: Session) -> None:
    settings = get_settings()
    if not settings.admin_emails:
        return
    changed = False
    for email in settings.admin_emails:
        user = db.scalar(select(User).where(User.email == email))
        if not user:
            continue
        if user.role != "admin":
            user.role = "admin"
            changed = True
        admin_row = db.scalar(select(AdminAccount).where(AdminAccount.user_id == user.user_id))
        if not admin_row:
            db.add(
                AdminAccount(
                    user_id=user.user_id,
                    permission_level="superadmin",
                    is_active=True,
                    granted_by="env_bootstrap",
                )
            )
            changed = True
        elif not admin_row.is_active:
            admin_row.is_active = True
            changed = True
    if changed:
        db.commit()
