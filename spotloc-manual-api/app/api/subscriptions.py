from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.database.models import SubscriptionPackage, User
from app.database.session import get_db

router = APIRouter(prefix="/api/subscriptions", tags=["subscriptions"])

SUBSCRIPTIONS_COMING_SOON_DETAIL = {
    "code": "subscriptions_coming_soon",
    "message": "SpotLoc subscription plans are coming soon. Continue exploring places with your free Reel credits.",
}


@router.get("/packages")
def list_subscription_packages(db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = db.scalars(
        select(SubscriptionPackage).order_by(SubscriptionPackage.sort_order.asc())
    ).all()
    return {
        "payments_enabled": False,
        "notice": "SpotLoc subscription plans are coming soon. Continue exploring places with your free Reel credits.",
        "packages": [
            {
                "package_code": p.package_code,
                "display_name": p.display_name,
                "price_inr": p.price_inr,
                "price_display": f"₹{p.price_inr}",
                "currency": p.currency,
                "reel_credits": p.reel_credits,
                "status": p.status,
                "purchase_enabled": False,  # Hard-disabled in Manual Launch Edition
                "description": p.description,
            }
            for p in rows
        ],
    }


@router.post("/purchase")
@router.post("/checkout")
@router.post("/order")
@router.post("/upgrade")
def block_paid_subscription_purchase(_user: User = Depends(get_current_user)) -> None:
    """Strictly prevent any frontend or API attempt to purchase credits or activate paid plans."""
    raise HTTPException(status_code=403, detail=SUBSCRIPTIONS_COMING_SOON_DETAIL)
