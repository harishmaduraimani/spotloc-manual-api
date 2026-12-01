from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.bootstrap import get_global_free_allowance
from app.database.models import CreditBalance, CreditTransaction


def ensure_initial_credits(db: Session, user_id: str) -> CreditBalance:
    """
    Create a user's CreditBalance with the free allowance (default 20) ONCE.
    Idempotent: calling again (e.g., on login) will NEVER grant extra credits.
    """
    bal = db.get(CreditBalance, user_id)
    if bal is not None:
        return bal

    allowance = get_global_free_allowance(db)
    bal = CreditBalance(
        user_id=user_id,
        free_allowance=allowance,
        available_credits=allowance,
        reserved_credits=0,
        used_credits=0,
        bonus_credits=0,
        initial_grant_issued=True,
    )
    db.add(bal)
    db.add(
        CreditTransaction(
            user_id=user_id,
            tx_type="initial_grant",
            amount=allowance,
            balance_after=allowance,
            idempotency_key=f"initial_grant:{user_id}",
            note=f"Initial Free Explorer grant ({allowance} Reel credits)",
        )
    )
    db.flush()
    return bal


def get_credit_summary(db: Session, user_id: str) -> dict[str, Any]:
    bal = ensure_initial_credits(db, user_id)
    total_granted = bal.free_allowance + bal.bonus_credits
    return {
        "plan_label": "Free Explorer",
        "free_allowance": bal.free_allowance,
        "bonus_credits": bal.bonus_credits,
        "total_credits": total_granted,
        "available_credits": bal.available_credits,
        "reserved_credits": bal.reserved_credits,
        "used_credits": bal.used_credits,
        "display_label": f"Free Explorer – {bal.used_credits} of {total_granted} Reel saves used",
        # Backward-compatible aliases consumed by existing UI components
        "saved_reel_count": bal.used_credits,
        "reel_limit": total_granted,
        "remaining_saves": bal.available_credits,
    }


def _lock_credit_balance(db: Session, user_id: str) -> CreditBalance:
    """Lock CreditBalance row on PostgreSQL (FOR UPDATE) or fetch inside transaction on SQLite."""
    dialect = db.bind.dialect.name if db.bind is not None else "sqlite"
    stmt = select(CreditBalance).where(CreditBalance.user_id == user_id)
    if dialect == "postgresql":
        stmt = stmt.with_for_update()
    bal = db.scalar(stmt)
    if not bal:
        bal = ensure_initial_credits(db, user_id)
    return bal


def reserve_credit_for_job(db: Session, user_id: str, job_id: str) -> CreditBalance:
    """
    Atomically reserve 1 credit for a manual analysis job.
    Idempotent by job_id: prevents duplicate charges for the same job.
    Raises HTTP 402 if available_credits < 1.
    """
    idem_key = f"reserve:{job_id}"
    existing_tx = db.scalar(select(CreditTransaction).where(CreditTransaction.idempotency_key == idem_key))
    if existing_tx:
        return _lock_credit_balance(db, user_id)

    bal = _lock_credit_balance(db, user_id)
    if bal.available_credits < 1:
        total_granted = bal.free_allowance + bal.bonus_credits
        raise HTTPException(
            status_code=402,
            detail={
                "code": "free_limit_reached",
                "message": (
                    f"You have used all {total_granted} of your Free Explorer Reel credits. "
                    "Subscription plans are coming soon!"
                ),
            },
        )

    bal.available_credits -= 1
    bal.reserved_credits += 1
    db.add(
        CreditTransaction(
            user_id=user_id,
            job_id=job_id,
            tx_type="reserve",
            amount=-1,
            balance_after=bal.available_credits,
            idempotency_key=idem_key,
            note=f"Reserved 1 credit for manual analysis job {job_id}",
        )
    )
    db.flush()
    return bal


def confirm_reserved_credit(db: Session, user_id: str, job_id: str, place_id: str) -> CreditBalance:
    """
    Finalize a previously reserved credit when the user confirms and saves the place.
    Idempotent by job_id: prevents duplicate consumption.
    """
    idem_key = f"confirm:{job_id}"
    existing_tx = db.scalar(select(CreditTransaction).where(CreditTransaction.idempotency_key == idem_key))
    if existing_tx:
        return _lock_credit_balance(db, user_id)

    bal = _lock_credit_balance(db, user_id)
    if bal.reserved_credits > 0:
        bal.reserved_credits -= 1
    bal.used_credits += 1
    db.add(
        CreditTransaction(
            user_id=user_id,
            job_id=job_id,
            place_id=place_id,
            tx_type="consume_confirm",
            amount=0,  # Already deducted from available_credits during reserve
            balance_after=bal.available_credits,
            idempotency_key=idem_key,
            note=f"Confirmed saved place {place_id} for manual job {job_id}",
        )
    )
    db.flush()
    return bal


def refund_reserved_credit(db: Session, user_id: str, job_id: str, reason: str) -> bool:
    """
    Automatically refund a reserved credit on system error, insufficient info, or user cancellation.
    Idempotent by job_id: prevents duplicate refunds!
    Returns True if a refund was issued, False if already refunded or never reserved.
    """
    reserve_tx = db.scalar(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == f"reserve:{job_id}")
    )
    if not reserve_tx:
        return False

    confirm_tx = db.scalar(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == f"confirm:{job_id}")
    )
    if confirm_tx:
        return False

    refund_key = f"refund:{job_id}"
    existing_refund = db.scalar(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == refund_key)
    )
    if existing_refund:
        return False

    bal = _lock_credit_balance(db, user_id)
    if bal.reserved_credits > 0:
        bal.reserved_credits -= 1
    bal.available_credits += 1
    db.add(
        CreditTransaction(
            user_id=user_id,
            job_id=job_id,
            tx_type="refund",
            amount=1,
            balance_after=bal.available_credits,
            idempotency_key=refund_key,
            note=f"Automatic credit refund: {reason[:240]}",
        )
    )
    db.flush()
    return True


def deduct_credit_direct_save(db: Session, user_id: str, place_id: str) -> CreditBalance:
    """Deduct 1 credit atomically when saving a place directly via POST /api/places without a prior reserved job."""
    idem_key = f"direct_save:{place_id}"
    if db.scalar(select(CreditTransaction).where(CreditTransaction.idempotency_key == idem_key)):
        return _lock_credit_balance(db, user_id)

    bal = _lock_credit_balance(db, user_id)
    if bal.available_credits < 1:
        total_granted = bal.free_allowance + bal.bonus_credits
        raise HTTPException(
            status_code=402,
            detail={
                "code": "free_limit_reached",
                "message": (
                    f"You have used all {total_granted} of your Free Explorer Reel credits. "
                    "Subscription plans are coming soon!"
                ),
            },
        )

    bal.available_credits -= 1
    bal.used_credits += 1
    db.add(
        CreditTransaction(
            user_id=user_id,
            place_id=place_id,
            tx_type="direct_save",
            amount=-1,
            balance_after=bal.available_credits,
            idempotency_key=idem_key,
            note=f"Saved place {place_id} directly",
        )
    )
    db.flush()
    return bal


def admin_grant_credits(
    db: Session,
    user_id: str,
    amount: int,
    admin_user_id: str,
    reason: str,
    grant_id: str,
) -> CreditBalance:
    """Grant additional free credits to a user via Admin Dashboard."""
    bal = _lock_credit_balance(db, user_id)
    bal.bonus_credits += amount
    bal.available_credits += amount
    db.add(
        CreditTransaction(
            user_id=user_id,
            tx_type="admin_grant",
            amount=amount,
            balance_after=bal.available_credits,
            idempotency_key=f"admin_grant:{grant_id}",
            note=f"Admin ({admin_user_id}) granted +{amount} credits: {reason[:200]}",
        )
    )
    db.flush()
    return bal
