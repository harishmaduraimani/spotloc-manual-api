from __future__ import annotations

import abc
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import requests
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.database.models import ApiUsage

logger = logging.getLogger("spotloc.manual.gemini")


class ManualBusinessSuggestion(BaseModel):
    name: str | None = None
    branch_name: str | None = None
    category: str | None = None
    instagram_username: str | None = None


class ManualAddressSuggestion(BaseModel):
    original_address_text: str | None = None
    building_number: str | None = None
    street: str | None = None
    block: str | None = None
    locality: str | None = None
    city: str | None = None
    district: str | None = None
    state: str | None = None
    country: str | None = None
    postal_code: str | None = None
    reconstructed_address: str | None = None
    landmarks: str | None = None


class ManualConfidenceSchema(BaseModel):
    business_identity: float = 0.0
    branch_identity: float = 0.0
    street_address: float = 0.0
    locality: float = 0.0
    city: float = 0.0
    postal_code: float = 0.0

    @field_validator("*", mode="before")
    @classmethod
    def _clamp(cls, v: Any) -> float:
        try:
            num = float(v)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(1.0, num))


class ManualAIAnalysisSchema(BaseModel):
    sufficient_information: bool = True
    missing_details: list[str] = Field(default_factory=list)
    primary_business: ManualBusinessSuggestion = Field(default_factory=ManualBusinessSuggestion)
    location_analysis: ManualAddressSuggestion = Field(default_factory=ManualAddressSuggestion)
    confidence: ManualConfidenceSchema = Field(default_factory=ManualConfidenceSchema)
    uncertainties: list[str] = Field(default_factory=list)
    reasoning_summary: str | None = None


@dataclass
class ManualAIResult:
    analysis: dict[str, Any]
    provider: str
    model: str
    prompt_version: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    latency_ms: int = 0


def build_manual_prompt(user_input: dict[str, Any]) -> str:
    """Build strict Gemini prompt analyzing ONLY user-supplied manual fields."""
    safe_payload = {
        "reel_url_reference_only": user_input.get("reel_url"),
        "reel_caption_or_text": user_input.get("caption"),
        "business_name": user_input.get("business_name"),
        "branch_name": user_input.get("branch_name"),
        "full_address": user_input.get("full_address"),
        "street": user_input.get("street"),
        "locality": user_input.get("locality"),
        "city": user_input.get("city"),
        "state": user_input.get("state"),
        "postal_code": user_input.get("postal_code"),
        "google_maps_url": user_input.get("google_maps_url"),
        "landmarks": user_input.get("landmarks"),
    }

    return f"""
You are SpotLoc Manual Launch Location Intelligence Assistant.

STRICT RULES:
1. Analyze ONLY the user-supplied JSON information below.
2. NEVER fetch, scrape, or invent Instagram captions, tags, media, or external facts.
3. NEVER invent an address, building number, street, postal code, or GPS coordinates.
4. Distinguish clearly what is explicitly provided vs. normalized from user clues.
5. If the user provided enough clues to identify a business or locality/address, set "sufficient_information": true.
6. If the input is too vague to identify any business or place location (e.g., generic praise like "best coffee ever" with no business name or locality/address), set "sufficient_information": false and list specific "missing_details" the user should add.
7. NEVER claim that the business or address is externally verified.
8. Return ONLY valid JSON matching the exact schema below.

USER-SUPPLIED INFORMATION:
{json.dumps(safe_payload, ensure_ascii=False, indent=2)}

REQUIRED JSON OUTPUT:
{{
  "sufficient_information": true,
  "missing_details": [],
  "primary_business": {{
    "name": null,
    "branch_name": null,
    "category": null,
    "instagram_username": null
  }},
  "location_analysis": {{
    "original_address_text": null,
    "building_number": null,
    "street": null,
    "block": null,
    "locality": null,
    "city": null,
    "district": null,
    "state": null,
    "country": null,
    "postal_code": null,
    "reconstructed_address": null,
    "landmarks": null
  }},
  "confidence": {{
    "business_identity": 0.0,
    "branch_identity": 0.0,
    "street_address": 0.0,
    "locality": 0.0,
    "city": 0.0,
    "postal_code": 0.0
  }},
  "uncertainties": [],
  "reasoning_summary": null
}}
"""


def recover_json_object(raw_text: str) -> dict[str, Any]:
    if not raw_text or not raw_text.strip():
        raise RuntimeError("Gemini returned an empty response.")

    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    candidates = [cleaned]
    first = cleaned.find("{")
    last = cleaned.rfind("}")
    if first != -1 and last != -1 and last > first:
        extracted = cleaned[first : last + 1]
        if extracted not in candidates:
            candidates.append(extracted)

    repaired = [re.sub(r",\s*([}\]])", r"\1", c) for c in candidates]
    for cand in candidates + repaired:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    raise RuntimeError("Gemini returned malformed JSON that could not be recovered.")


def sanitize_manual_analysis(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw.get("missing_details"), list):
        raw["missing_details"] = []
    else:
        raw["missing_details"] = [str(x) for x in raw["missing_details"] if x is not None]

    if not isinstance(raw.get("uncertainties"), list):
        raw["uncertainties"] = []
    else:
        raw["uncertainties"] = [str(x) for x in raw["uncertainties"] if x is not None]

    validated = ManualAIAnalysisSchema.model_validate(raw)
    result = validated.model_dump()
    # Hard truth guardrail: AI suggestions are NEVER marked verified
    result["verification"] = {
        "business_verified": False,
        "address_verified": False,
        "coordinates_verified": False,
        "user_confirmed": False,
        "status": "user_review_required",
    }
    return result


class ManualAIProvider(abc.ABC):
    provider_name: str = "gemini"

    @abc.abstractmethod
    def analyze_manual_input(self, user_input: dict[str, Any]) -> ManualAIResult:
        """Analyze ONLY user-supplied manual Reel & business details."""


class GeminiManualProvider(ManualAIProvider):
    provider_name = "gemini"

    def __init__(self) -> None:
        s = get_settings()
        self.api_key = s.gemini_api_key
        self.model = s.gemini_model
        self.timeout_seconds = s.gemini_timeout_seconds
        self.max_retries = s.gemini_max_retries
        self.prompt_version = s.prompt_version
        self.input_cost_per_1m = s.gemini_input_cost_per_1m_usd
        self.output_cost_per_1m = s.gemini_output_cost_per_1m_usd

    def _estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return round(
            (prompt_tokens / 1_000_000.0) * self.input_cost_per_1m
            + (completion_tokens / 1_000_000.0) * self.output_cost_per_1m,
            8,
        )

    def analyze_manual_input(self, user_input: dict[str, Any]) -> ManualAIResult:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is missing from server environment.")
        if "\n" in self.api_key or "\r" in self.api_key:
            raise RuntimeError("GEMINI_API_KEY contains invalid newline characters.")

        prompt = build_manual_prompt(user_input)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
        }
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
                "maxOutputTokens": 2048,
            },
        }

        last_err: Exception | None = None
        for attempt in range(1, max(1, self.max_retries) + 1):
            started = time.monotonic()
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=self.timeout_seconds)
                latency_ms = int((time.monotonic() - started) * 1000)

                if resp.status_code in {429, 500, 502, 503, 504} and attempt < self.max_retries:
                    time.sleep(min(2.0 ** attempt, 6.0))
                    continue

                if not resp.ok:
                    try:
                        err_msg = resp.json().get("error", {}).get("message") or resp.text[:400]
                    except ValueError:
                        err_msg = resp.text[:400]
                    raise RuntimeError(f"Gemini API returned HTTP {resp.status_code}: {err_msg}")

                body = resp.json()
                candidates = body.get("candidates") or []
                if not candidates:
                    raise RuntimeError("Gemini returned no candidates.")
                parts = candidates[0].get("content", {}).get("parts", [])
                text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()

                parsed = recover_json_object(text)
                clean = sanitize_manual_analysis(parsed)

                usage = body.get("usageMetadata") or {}
                p_tok = int(usage.get("promptTokenCount") or 0)
                c_tok = int(usage.get("candidatesTokenCount") or 0)
                t_tok = int(usage.get("totalTokenCount") or (p_tok + c_tok))

                return ManualAIResult(
                    analysis=clean,
                    provider="gemini",
                    model=self.model,
                    prompt_version=self.prompt_version,
                    prompt_tokens=p_tok,
                    completion_tokens=c_tok,
                    total_tokens=t_tok,
                    estimated_cost_usd=self._estimate_cost(p_tok, c_tok),
                    latency_ms=latency_ms,
                )
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                last_err = exc
                if attempt < self.max_retries:
                    time.sleep(min(2.0 ** attempt, 5.0))
                    continue
                raise RuntimeError(f"Gemini request failed: {type(exc).__name__}") from exc
            except Exception as exc:
                last_err = exc
                raise

        assert last_err is not None
        raise last_err


# Overridable factory hook for clean unit testing
_provider_override: ManualAIProvider | None = None


def set_manual_ai_provider_override(provider: ManualAIProvider | None) -> None:
    global _provider_override
    _provider_override = provider


def get_manual_ai_provider() -> ManualAIProvider:
    if _provider_override is not None:
        return _provider_override
    return GeminiManualProvider()


def run_manual_gemini_analysis(
    db: Session,
    user_input: dict[str, Any],
    user_id: str,
    job_id: str,
    provider: ManualAIProvider | None = None,
) -> ManualAIResult:
    ai = provider or get_manual_ai_provider()
    started = time.monotonic()
    try:
        res = ai.analyze_manual_input(user_input)
    except Exception:
        latency_ms = int((time.monotonic() - started) * 1000)
        db.add(
            ApiUsage(
                user_id=user_id,
                job_id=job_id,
                provider=ai.provider_name,
                operation="manual_analyze",
                model_name=getattr(ai, "model", None),
                latency_ms=latency_ms,
                success=False,
            )
        )
        db.commit()
        raise

    db.add(
        ApiUsage(
            user_id=user_id,
            job_id=job_id,
            provider=res.provider,
            operation="manual_analyze",
            model_name=res.model,
            prompt_tokens=res.prompt_tokens,
            completion_tokens=res.completion_tokens,
            total_tokens=res.total_tokens,
            latency_ms=res.latency_ms,
            estimated_cost_usd=res.estimated_cost_usd,
            success=True,
        )
    )
    db.commit()
    return res
