from __future__ import annotations

import importlib.util
from typing import Any

import location_processor
from app.services.credit_service import refund_reserved_credit
from app.database.session import get_session_factory
from app.services.manual_gemini_service import (
    ManualAIProvider,
    ManualAIResult,
    sanitize_manual_analysis,
    set_manual_ai_provider_override,
)
from app.tests.conftest import auth_headers, register_user


class FakeManualGemini(ManualAIProvider):
    provider_name = "gemini"

    def __init__(self, mode: str = "success") -> None:
        self.mode = mode
        self.calls = 0

    def analyze_manual_input(self, user_input: dict[str, Any]) -> ManualAIResult:
        self.calls += 1
        if self.mode == "error":
            raise RuntimeError("Simulated Gemini outage")

        if self.mode == "insufficient":
            raw = {
                "sufficient_information": False,
                "missing_details": ["Please include the business name and locality or city."],
                "primary_business": {},
                "location_analysis": {},
                "confidence": {},
            }
        else:
            raw = {
                "sufficient_information": True,
                "missing_details": [],
                "primary_business": {
                    "name": user_input.get("business_name") or "ABC Coffee House",
                    "branch_name": user_input.get("branch_name") or "T. Nagar Branch",
                    "category": "Cafe",
                    "instagram_username": "abccoffeehouse",
                },
                "location_analysis": {
                    "original_address_text": user_input.get("full_address") or "12 Pondy Bazaar, T. Nagar, Chennai",
                    "street": user_input.get("street") or "Pondy Bazaar Road",
                    "locality": user_input.get("locality") or "T. Nagar",
                    "city": user_input.get("city") or "Chennai",
                    "state": user_input.get("state") or "Tamil Nadu",
                    "country": "India",
                    "postal_code": user_input.get("postal_code") or "600017",
                    "reconstructed_address": "12, Pondy Bazaar Road, T. Nagar, Chennai, Tamil Nadu 600017, India",
                    "landmarks": user_input.get("landmarks") or "Near Pondy Bazaar",
                },
                "confidence": {
                    "business_identity": 0.95,
                    "branch_identity": 0.9,
                    "street_address": 0.85,
                    "locality": 0.95,
                    "city": 1.0,
                    "postal_code": 1.0,
                },
                "reasoning_summary": "Analyzed strictly from user-supplied business name and address fields.",
            }

        return ManualAIResult(
            analysis=sanitize_manual_analysis(raw),
            provider="gemini",
            model="gemini-3.1-flash-lite",
            prompt_version="manual-2.0.0",
            prompt_tokens=320,
            completion_tokens=180,
            total_tokens=500,
            estimated_cost_usd=0.000078,
            latency_ms=310,
        )


def _mock_geocode(_address_data, verbose=False):
    return {
        "latitude": 13.0418,
        "longitude": 80.2341,
        "geocoding_status": "coordinates_found",
        "display_name": "Pondy Bazaar, T. Nagar, Chennai, Tamil Nadu, 600017, India",
        "match_precision": "street",
        "matched_query": "Pondy Bazaar Road, T. Nagar, Chennai",
        "error": None,
    }


def test_apify_completely_disabled_and_auto_extraction_returns_403(client, monkeypatch):
    # 1. Verify apify_client is NOT even installed in the manual backend environment
    assert importlib.util.find_spec("apify_client") is None

    # 2. Verify health reports manual_mode=True and apify_enabled=False
    health = client.get("/health").json()
    assert health["manual_mode"] is True
    assert health["apify_enabled"] is False
    assert health["edition"] == "manual_launch"

    # 3. Verify public config locks automatic_extraction_enabled and apify_enabled to False
    pub = client.get("/api/config/public").json()
    assert pub["feature_flags"]["automatic_extraction_enabled"] is False
    assert pub["feature_flags"]["apify_enabled"] is False
    assert pub["feature_flags"]["payments_enabled"] is False

    # 4. Verify ALL automatic extraction endpoints return HTTP 403 even with valid auth
    u = register_user(client, "noapify@example.com", ip="10.10.0.1")
    hdrs = auth_headers(u["access_token"])

    assert client.post("/api/reels/analyze", headers=hdrs, json={"reel_url": "https://www.instagram.com/reel/ABC123/"}).status_code == 403
    assert client.post("/api/reel-jobs", headers=hdrs, json={"reel_url": "https://www.instagram.com/reel/ABC123/"}).status_code == 403
    assert client.get("/api/reel-jobs", headers=hdrs).status_code == 403
    assert client.get("/api/reel-jobs/fake-job-id", headers=hdrs).status_code == 403


def test_twenty_free_credits_granted_once_never_regranted_on_login(client):
    reg = register_user(client, "credits20@example.com", ip="10.10.0.2")
    assert reg["user"]["credits"]["available_credits"] == 20
    assert reg["user"]["credits"]["used_credits"] == 0
    assert reg["user"]["credits"]["display_label"] == "Free Explorer – 0 of 20 Reel saves used"

    # Log in 3 separate times -> credits MUST remain 20 (never 40 or 60!)
    for i in range(3):
        login = client.post(
            "/api/auth/login",
            json={"email": "credits20@example.com", "password": "StrongPass1234!"},
            headers={"X-Forwarded-For": f"10.10.1.{i + 1}"},
        )
        assert login.status_code == 200
        assert login.json()["user"]["credits"]["available_credits"] == 20
        assert login.json()["user"]["credits"]["total_credits"] == 20


def test_manual_analyze_review_confirm_and_user_isolation(client, monkeypatch):
    monkeypatch.setattr(location_processor, "geocode_address", _mock_geocode)
    fake_ai = FakeManualGemini(mode="success")
    set_manual_ai_provider_override(fake_ai)

    # Guard outbound requests so any accidental Apify or Instagram fetch fails the test!
    import requests
    orig_get, orig_post = requests.get, requests.post

    def guarded_request(fn):
        def _wrapper(url, *args, **kwargs):
            low = str(url).lower()
            assert "apify.com" not in low, f"Apify call attempted: {url}"
            assert "instagram.com" not in low, f"Instagram fetch attempted: {url}"
            return fn(url, *args, **kwargs)
        return _wrapper

    monkeypatch.setattr(requests, "get", guarded_request(orig_get))
    monkeypatch.setattr(requests, "post", guarded_request(orig_post))

    u1 = register_user(client, "manual1@example.com", ip="10.11.0.1")
    u2 = register_user(client, "manual2@example.com", ip="10.11.0.2")
    h1, h2 = auth_headers(u1["access_token"]), auth_headers(u2["access_token"])

    # Submit manual details (without Apify)
    analyze_resp = client.post(
        "/api/manual/reels/analyze",
        headers={**h1, "X-Idempotency-Key": "manual-sub-001"},
        json={
            "reel_url": "https://www.instagram.com/reel/DVTFZO1Enh5/",
            "caption": "Loved the filter coffee at ABC Coffee House near Pondy Bazaar, T. Nagar!",
            "business_name": "ABC Coffee House",
            "branch_name": "T. Nagar",
            "locality": "T. Nagar",
            "city": "Chennai",
            "state": "Tamil Nadu",
            "postal_code": "600017",
            "landmarks": "Near Pondy Bazaar",
        },
    )
    assert analyze_resp.status_code == 201, analyze_resp.text
    job = analyze_resp.json()
    assert job["status"] == "awaiting_confirmation"
    assert job["credit_status"] == "reserved"
    assert job["credits"]["available_credits"] == 19
    assert job["credits"]["reserved_credits"] == 1
    # Must distinguish user-provided vs AI-suggested and never mark verified automatically
    assert job["user_provided"]["business_name"] == "ABC Coffee House"
    assert job["result"]["ai_suggested"]["business"]["category"] == "Cafe"
    assert job["result"]["coordinates"]["latitude"] == 13.0418
    assert job["result"]["verification"]["business_verified"] is False
    assert job["result"]["verification"]["user_confirmed"] is False

    # Re-sending same X-Idempotency-Key MUST NOT double-charge
    dup_resp = client.post(
        "/api/manual/reels/analyze",
        headers={**h1, "X-Idempotency-Key": "manual-sub-001"},
        json={"business_name": "ABC Coffee House", "city": "Chennai"},
    )
    assert dup_resp.status_code == 201
    assert dup_resp.json()["job_id"] == job["job_id"]
    assert dup_resp.json()["credits"]["available_credits"] == 19

    # User 2 CANNOT inspect or confirm User 1's manual job
    assert client.get(f"/api/manual/reels/{job['job_id']}", headers=h2).status_code == 404
    assert (
        client.post(
            f"/api/manual/reels/{job['job_id']}/confirm",
            headers=h2,
            json={"business_name": "Stolen", "address": "Stolen", "user_confirmed": True},
        ).status_code
        == 404
    )

    # User 1 confirms & saves the place
    confirm_resp = client.post(
        f"/api/manual/reels/{job['job_id']}/confirm",
        headers=h1,
        json={
            "business_name": "ABC Coffee House",
            "branch_name": "T. Nagar Branch",
            "category": "Cafe",
            "address": "12, Pondy Bazaar Road, T. Nagar, Chennai, Tamil Nadu 600017",
            "latitude": 13.0418,
            "longitude": 80.2341,
            "user_confirmed": True,
        },
    )
    assert confirm_resp.status_code == 201, confirm_resp.text
    confirmed = confirm_resp.json()
    place_id = confirmed["place_id"]
    assert confirmed["credits"]["available_credits"] == 19
    assert confirmed["credits"]["reserved_credits"] == 0
    assert confirmed["credits"]["used_credits"] == 1
    assert confirmed["credits"]["display_label"] == "Free Explorer – 1 of 20 Reel saves used"

    # Confirming the same job a second time is idempotent (no duplicate place or credit deduction)
    confirm_again = client.post(
        f"/api/manual/reels/{job['job_id']}/confirm",
        headers=h1,
        json={"business_name": "ABC Coffee House", "address": "12 Pondy Bazaar", "user_confirmed": True},
    )
    assert confirm_again.status_code == 201
    assert confirm_again.json()["place_id"] == place_id
    assert confirm_again.json()["credits"]["used_credits"] == 1

    # User 2 CANNOT see, edit, or delete User 1's saved place
    assert client.get("/api/places", headers=h2).json() == []
    assert client.patch(f"/api/places/{place_id}", headers=h2, json={"business_name": "Hacked"}).status_code == 404
    assert client.delete(f"/api/places/{place_id}", headers=h2).status_code == 404


def test_automatic_credit_refund_on_system_error_and_insufficient_info(client, monkeypatch):
    u = register_user(client, "refundtest@example.com", ip="10.12.0.1")
    hdrs = auth_headers(u["access_token"])

    # 1. Pre-validation insufficient info -> 422, ZERO credit deduction
    bad = client.post("/api/manual/reels/analyze", headers=hdrs, json={"caption": "wow"})
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "insufficient_information"
    assert client.get("/api/me", headers=hdrs).json()["credits"]["available_credits"] == 20

    # 2. Gemini system error -> 503 + automatic credit refund back to 20!
    set_manual_ai_provider_override(FakeManualGemini(mode="error"))
    err = client.post(
        "/api/manual/reels/analyze",
        headers=hdrs,
        json={"business_name": "Test Bistro", "city": "Chennai"},
    )
    assert err.status_code == 503
    detail = err.json()["detail"]
    assert detail["credit_refunded"] is True
    assert detail["credits"]["available_credits"] == 20
    assert detail["credits"]["reserved_credits"] == 0
    failed_job_id = detail["job_id"]

    # Calling refund a second time for the same job MUST NOT double-refund (stays 20, not 21!)
    with get_session_factory()() as db:
        second_refund = refund_reserved_credit(db, u["user"]["user_id"], failed_job_id, "duplicate check")
        assert second_refund is False
    assert client.get("/api/me", headers=hdrs).json()["credits"]["available_credits"] == 20

    # 3. Gemini reports insufficient information -> auto-refunded so user can refine input
    set_manual_ai_provider_override(FakeManualGemini(mode="insufficient"))
    vague = client.post(
        "/api/manual/reels/analyze",
        headers=hdrs,
        json={"caption": "Best coffee in the whole city love this vibe so much!"},
    )
    assert vague.status_code == 201
    assert vague.json()["status"] == "needs_more_info"
    assert vague.json()["credit_status"] == "refunded"
    assert vague.json()["credits"]["available_credits"] == 20


def test_subscription_portal_coming_soon_and_purchase_blocked(client):
    u = register_user(client, "subtest@example.com", ip="10.13.0.1")
    hdrs = auth_headers(u["access_token"])

    pkgs = client.get("/api/subscriptions/packages").json()
    assert pkgs["payments_enabled"] is False
    assert "coming soon" in pkgs["notice"].lower()
    codes = {p["package_code"]: p for p in pkgs["packages"]}
    assert codes["free"]["price_inr"] == 0 and codes["free"]["reel_credits"] == 20 and codes["free"]["status"] == "ACTIVE"
    assert codes["starter"]["price_inr"] == 99 and codes["starter"]["reel_credits"] == 100 and codes["starter"]["status"] == "COMING_SOON"
    assert codes["pro"]["price_inr"] == 199 and codes["pro"]["reel_credits"] == 250 and codes["pro"]["status"] == "COMING_SOON"
    assert codes["premium"]["price_inr"] == 499 and codes["premium"]["reel_credits"] == 500 and codes["premium"]["status"] == "COMING_SOON"
    assert all(p["purchase_enabled"] is False for p in pkgs["packages"])

    # Every purchase/checkout/upgrade endpoint MUST return HTTP 403
    for path in (
        "/api/subscriptions/purchase",
        "/api/subscriptions/checkout",
        "/api/subscriptions/order",
        "/api/subscriptions/upgrade",
    ):
        resp = client.post(path, headers=hdrs, json={"package_code": "pro"})
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "subscriptions_coming_soon"


def test_twenty_credit_limit_enforcement_and_admin_controls(client):
    regular = register_user(client, "heavyuser@example.com", ip="10.14.0.1")
    admin = register_user(client, "admin@spotloc.app", ip="10.14.0.2")
    h_reg = auth_headers(regular["access_token"])
    h_adm = auth_headers(admin["access_token"])

    # Exhaust all 20 free saves
    for i in range(20):
        r = client.post(
            "/api/places",
            headers=h_reg,
            json={
                "business_name": f"Place {i + 1}",
                "address": f"{i + 1} Anna Salai, Chennai",
                "user_confirmed": True,
            },
        )
        assert r.status_code == 201, r.text

    # 21st save MUST be blocked with 402 free_limit_reached
    blocked = client.post(
        "/api/places",
        headers=h_reg,
        json={"business_name": "Place 21", "address": "21 Anna Salai", "user_confirmed": True},
    )
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["code"] == "free_limit_reached"

    # Regular user is blocked from admin endpoints (403)
    assert client.get("/api/admin/overview", headers=h_reg).status_code == 403

    # Admin inspects overview & grants +5 bonus free credits to the user
    ov = client.get("/api/admin/overview", headers=h_adm).json()
    assert ov["users"]["total"] == 2
    assert ov["credits"]["total_used"] == 20
    assert ov["config"]["apify_enabled"] is False

    uid = regular["user"]["user_id"]
    grant = client.post(
        f"/api/admin/users/{uid}/credits/grant",
        headers=h_adm,
        json={"amount": 5, "reason": "Early Access loyal tester"},
    )
    assert grant.status_code == 200
    assert grant.json()["available_credits"] == 5

    # Now 21st save succeeds!
    ok21 = client.post(
        "/api/places",
        headers=h_reg,
        json={"business_name": "Place 21", "address": "21 Anna Salai", "user_confirmed": True},
    )
    assert ok21.status_code == 201

    # Admin adjusts global free allowance and toggles a frontend flag
    allow = client.patch(
        "/api/admin/config/free-allowance",
        headers=h_adm,
        json={"free_reel_limit": 25, "reason": "Launch promo"},
    )
    assert allow.status_code == 200 and allow.json()["free_reel_limit"] == 25

    flag_ok = client.patch(
        "/api/admin/feature-flags/creator_guide_enabled",
        headers=h_adm,
        json={"enabled": True},
    )
    assert flag_ok.status_code == 200

    # Admin CANNOT enable automatic extraction / Apify even via feature flags -> 403!
    flag_blocked = client.patch(
        "/api/admin/feature-flags/automatic_extraction_enabled",
        headers=h_adm,
        json={"enabled": True},
    )
    assert flag_blocked.status_code == 403
