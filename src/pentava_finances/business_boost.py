"""Authenticated financing assessments and applicant credit lookup."""
import hashlib
import hmac
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool

from .boost_assessment import NAIROBI, SHEET_COLUMNS, assessment, saved_transactions, sheet_transactions
from .config import GoogleConfigurationError
from .google_auth import GoogleNotConnectedError
from .identity import User, require_user
from .storage import get_business, list_business_devices


router = APIRouter(prefix="/businesses/{business_id}/business-boost", tags=["Business Boost"])
LENDERS = json.loads(Path(__file__).with_name("boost-lenders.json").read_text(encoding="utf-8"))


def owned_business(business_id: str, user: User = Depends(require_user)):
    business = get_business(business_id)
    if not business or user.device_id or business["owner_id"] != user.id:
        raise HTTPException(404, "Business not found.")
    return business


class EligibilityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: int = Field(ge=1, le=1_000_000_000_000)
    kcb: int | None = Field(default=None, ge=0, le=1200)
    equity: int | None = Field(default=None, ge=0, le=1200)
    coop: int | None = Field(default=None, ge=0, le=1200)
    established: Literal[0, 1] | None = None
    statements: Literal[0, 1] | None = None
    permit: Literal[0, 1] | None = None


@router.get("/lenders")
def lender_directory(response: Response, _: dict = Depends(owned_business), user: User = Depends(require_user)):
    response.headers["Cache-Control"] = "no-store"
    return {"lenders": LENDERS, "crb_available": bool(spin_settings() and bound_subject(user.id))}


@router.post("/eligibility")
def eligibility(body: EligibilityRequest, _: dict = Depends(owned_business)):
    answers = body.model_dump()
    results = {}
    for lender in LENDERS:
        checked = []
        for check in lender["checks"]:
            value = answers[check["field"]]
            checked.append(None if value is None else check["minimum"] <= value <= check.get("maximum", value))
        results[lender["id"]] = checked
    return {"preliminary": True, "results": results}


@router.get("/assessment")
def live_assessment(
    response: Response, columns: str | None = Query(default=None, max_length=300),
    business: dict = Depends(owned_business), user: User = Depends(require_user),
):
    response.headers["Cache-Control"] = "no-store"
    spreadsheet = business.get("spreadsheet_id")
    if spreadsheet:
        source = "Linked Google Sheet"
        try:
            mapping = json.loads(columns) if columns else {}
            if not isinstance(mapping, dict) or any(
                field not in SHEET_COLUMNS or type(index) is not int or not 0 <= index <= 18277
                for field, index in mapping.items()
            ):
                raise ValueError("Invalid column mapping")
        except ValueError as error:
            raise HTTPException(422, "The transaction column mapping is invalid.") from error
        rows = sheet_transactions(spreadsheet, business.get("sheet_name") or "Transactions", user, mapping)
    else:
        source = "MoneyChat transaction storage"
        rows = saved_transactions(business["id"], user)
    try:
        result = assessment(rows, source=source, currency=business.get("currency") or "KES",
                            today=datetime.now(NAIROBI).date())
    except (GoogleNotConnectedError, GoogleAuthError) as error:
        raise HTTPException(409, "Reconnect Google Sheets to read this business’s transactions.") from error
    except (GoogleConfigurationError, HttpError) as error:
        raise HTTPException(502, "The linked Google Sheet could not be read.") from error
    except ValueError as error:
        raise HTTPException(422, "Review the column mapping in the linked transaction sheet.") from error
    if not spreadsheet and result["status"] == "empty" and not result["omitted_count"]:
        if not any(device.get("status") != "revoked" for device in list_business_devices(business["id"])):
            result["status"] = "unlinked"
    return result


class CrbRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identity_number: SecretStr
    consent: StrictBool


def spin_settings():
    auth_url = os.getenv("SPIN_MOBILE_AUTH_URL", "")
    summary_url = os.getenv("SPIN_MOBILE_METROPOL_SUMMARY_URL", "")
    key = os.getenv("SPIN_MOBILE_CONSUMER_KEY", "")
    secret = os.getenv("SPIN_MOBILE_CONSUMER_SECRET", "")
    if all((auth_url, summary_url, key, secret)) and all(
        urlsplit(url).scheme == "https" and urlsplit(url).hostname and not urlsplit(url).username
        for url in (auth_url, summary_url)
    ):
        return auth_url, summary_url, key, secret
    return None


def bound_subject(user_id: str) -> str | None:
    # Provision this binding from a verified identity. A Google login alone
    # does not establish ownership of the national ID entered in the form.
    if not os.getenv("SPIN_MOBILE_SUBJECT_HMAC_KEY"):
        return None
    try:
        bindings = json.loads(os.getenv("SPIN_MOBILE_VERIFIED_SUBJECTS", "{}"))
        value = bindings.get(user_id)
        return value if isinstance(value, str) and len(value) == 64 else None
    except (ValueError, AttributeError):
        return None


def subject_digest(user_id: str, identity_number: str) -> str:
    key = os.environ["SPIN_MOBILE_SUBJECT_HMAC_KEY"].encode()
    return hmac.new(key, f"{user_id}:{identity_number}".encode(), hashlib.sha256).hexdigest()


@router.post("/crb")
async def crb_score(
    body: CrbRequest, response: Response, _: dict = Depends(owned_business), user: User = Depends(require_user),
):
    response.headers["Cache-Control"] = "no-store"
    if not body.consent:
        raise HTTPException(422, "Consent is required for the credit bureau lookup.")
    settings = spin_settings()
    bound = bound_subject(user.id)
    if not settings or not bound:
        raise HTTPException(503, "Live CRB checks are unavailable for this account.")
    number = body.identity_number.get_secret_value().strip()
    if not number.isascii() or not number.isdigit() or not 1 <= len(number) <= 20:
        raise HTTPException(422, "Enter a valid national ID number.")
    if not hmac.compare_digest(subject_digest(user.id, number), bound):
        raise HTTPException(403, "Use the verified ID associated with your account.")
    auth_url, summary_url, key, secret = settings
    try:
        async with httpx.AsyncClient(timeout=6) as client:
            auth = await client.post(auth_url, json={"consumer_key": key, "consumer_secret": secret})
            auth.raise_for_status()
            token = auth.json()["token"]
            if not isinstance(token, str) or not token:
                raise ValueError("missing token")
            report = await client.post(
                summary_url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                json={"search_type": "Metropol", "identity_number": number, "identifier": "National ID",
                      "consent": "1", "consent_collected_by": user.name or user.id},
            )
            report.raise_for_status()
            payload = report.json()
            data = payload["data"]
            if payload.get("code") != "200.001" or data.get("has_error"):
                raise ValueError("unsuccessful score response")
            score = data.get("credit_score")
            if score is not None and (type(score) is not int or not 200 <= score <= 900):
                raise ValueError("unexpected score")
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(502, "The credit bureau lookup could not be completed.") from None
    return {"status": "no_score" if score is None else "score", "score": score, "bureau": "Metropol"}
