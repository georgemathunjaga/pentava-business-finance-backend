import time
import uuid
from datetime import datetime, timezone
from typing import Any

import jwt as pyjwt
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .device_tokens import DEVICE_ACCESS_TTL, issue_device_tokens, verify_device_token
from .pairing import PAIRING_TTL, PairingSession, create_pairing_session, get_session
from .identity import User, require_user
from .app_data import PERMISSIONS as DATA_PERMISSIONS
from .invoices import PERMISSIONS as INVOICE_PERMISSIONS
from .transaction_events import transaction_event_stream
from .reports import compute_report, fetch_transactions
from .sheet_columns import FIELDS, SheetColumnsError

from .storage import (
    create_business,
    create_device,
    get_business,
    get_device,
    list_business_devices,
    list_user_businesses,
    revoke_device,
    update_business,
    update_device,
)

pairing_router = APIRouter(tags=["Pairing"])
businesses_router = APIRouter(prefix="/businesses", tags=["Businesses"])
bearer_scheme = HTTPBearer(auto_error=False)

# What the owner is asked to agree to on the phone.
DEVICE_PERMISSIONS = ["transactions:ingest", "sync:status", *INVOICE_PERMISSIONS, *DATA_PERMISSIONS]


# ── Auth helpers ──────────────────────────────────────────────────────────────

_require_web_user = require_user


def _require_device_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> dict:
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="A device access token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        return verify_device_token(credentials.credentials, "access")
    except pyjwt.InvalidTokenError as error:
        raise HTTPException(status_code=401, detail="Device token is invalid or expired.") from error


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Business models ───────────────────────────────────────────────────────────

class CreateBusinessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    owner_name: str | None = None
    email: str | None = None
    phone: str | None = Field(default=None, pattern=r"^\+?[0-9]{7,15}$")
    currency: str = "KES"
    timezone: str = "Africa/Nairobi"


class PatchBusinessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    currency: str | None = None
    week_starts_on: str | None = None
    spreadsheet_id: str | None = None
    sheet_name: str | None = None
    # The column of each field as chosen in Data setup, -1 to leave it out.
    column_mapping: dict[str, int] | None = None
    # The tabs that hold the invoices and the customers.
    record_tabs: dict[str, str] | None = None

    @field_validator("column_mapping")
    @classmethod
    def _known_columns(cls, value):
        if value and any(key not in FIELDS or not -1 <= index <= 18277 for key, index in value.items()):
            raise ValueError("Unknown column")
        return value

    @field_validator("record_tabs")
    @classmethod
    def _known_tabs(cls, value):
        if value and any(key not in ("invoices", "customers") or len(tab) > 100 for key, tab in value.items()):
            raise ValueError("Unknown tab")
        return value


# ── Business endpoints ────────────────────────────────────────────────────────

@businesses_router.post("", status_code=201)
async def create_business_endpoint(
    body: CreateBusinessRequest,
    user: User = Depends(_require_web_user),
) -> dict[str, Any]:
    business = {
        "id": f"biz_{uuid.uuid4().hex[:12]}",
        "name": body.name,
        "owner_id": user.id,
        "owner_name": body.owner_name,
        "email": body.email,
        "phone": body.phone,
        "currency": body.currency,
        "timezone": body.timezone,
        "week_starts_on": "monday",
        "role": "owner",
        "onboarding": {"moneychat": "pending", "sheets": "pending"},
    }
    return create_business(business)


@businesses_router.get("/{business_id}")
async def get_business_endpoint(
    business_id: str,
    user: User = Depends(_require_web_user),
) -> dict[str, Any]:
    biz = _assert_owned(business_id, user.id)
    return biz


@businesses_router.patch("/{business_id}")
async def patch_business_endpoint(
    business_id: str,
    body: PatchBusinessRequest,
    user: User = Depends(_require_web_user),
) -> dict[str, Any]:
    biz = _assert_owned(business_id, user.id)
    changes = body.model_dump(exclude_none=True)
    if any(key in changes and changes[key] != biz.get(key) for key in ("spreadsheet_id", "sheet_name")):
        # Columns chosen for another sheet say nothing about this one.
        biz.pop("column_mapping", None)
        biz.pop("record_tabs", None)
    biz.update(changes)
    return update_business(biz)


@businesses_router.get("/{business_id}/transaction-events")
async def business_transaction_events(
    business_id: str,
    user: User = Depends(_require_web_user),
):
    _assert_owned(business_id, user.id)
    return transaction_event_stream(business_id)


@businesses_router.get("/{business_id}/onboarding")
async def get_onboarding(
    business_id: str,
    user: User = Depends(_require_web_user),
) -> dict[str, Any]:
    _assert_owned(business_id, user.id)
    devices = list_business_devices(business_id)
    moneychat_linked = len(devices) > 0
    next_step = "sheets_setup" if moneychat_linked else "moneychat_link"
    return {
        "account_complete": True,
        "moneychat_linked": moneychat_linked,
        "sheet_configured": False,
        "next_step": next_step,
    }


@businesses_router.get("/{business_id}/reports")
async def get_business_reports(
    business_id: str,
    period: str = "month",
    spreadsheet_id: str | None = None,
    sheet_name: str = "Transactions",
    user: User = Depends(_require_web_user),
) -> dict[str, Any]:
    biz = _assert_owned(business_id, user.id)

    sid = spreadsheet_id or biz.get("spreadsheet_id")
    if not sid:
        raise HTTPException(
            status_code=422,
            detail="No spreadsheet linked to this business. Pass spreadsheet_id or link one via PATCH /businesses/{id}.",
        )

    if period not in ("today", "week", "month", "year", "all"):
        raise HTTPException(status_code=422, detail="period must be one of: today, week, month, year, all")

    sname = sheet_name or biz.get("sheet_name", "Transactions")

    from .google_auth import GoogleNotConnectedError
    from .config import GoogleConfigurationError
    from googleapiclient.errors import HttpError
    from google.auth.exceptions import GoogleAuthError

    try:
        own_sheet = (sid, sname) == (biz.get("spreadsheet_id"), biz.get("sheet_name") or "Transactions")
        transactions = fetch_transactions(sid, sname, user.id, biz.get("column_mapping") if own_sheet else None)
    except SheetColumnsError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except GoogleNotConnectedError:
        raise HTTPException(status_code=401, detail="Google account is not connected.")
    except GoogleConfigurationError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except GoogleAuthError:
        raise HTTPException(status_code=401, detail="Google credentials are invalid.")
    except HttpError as e:
        status = e.resp.status if e.resp else 502
        raise HTTPException(status_code=status, detail="Could not read the spreadsheet.")

    return compute_report(transactions, period=period, currency=biz.get("currency", "KES"))


@businesses_router.get("/{business_id}/devices")
async def list_devices_endpoint(
    business_id: str,
    user: User = Depends(_require_web_user),
) -> dict[str, Any]:
    _assert_owned(business_id, user.id)
    return {"items": list_business_devices(business_id)}


@businesses_router.delete("/{business_id}/devices/{device_id}", status_code=204)
async def revoke_device_endpoint(
    business_id: str,
    device_id: str,
    user: User = Depends(_require_web_user),
) -> None:
    _assert_owned(business_id, user.id)
    device = get_device(device_id)
    if not device or device.get("business_id") != business_id:
        raise HTTPException(status_code=404, detail="Device not found.")
    revoke_device(device_id)


def _assert_owned(business_id: str, user_id: str) -> dict[str, Any]:
    biz = get_business(business_id)
    if not biz or biz.get("owner_id") != user_id:
        raise HTTPException(status_code=404, detail="Business not found.")
    return biz


# ── Pairing models ────────────────────────────────────────────────────────────

class CreatePairingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: str = Field(default="link_device", pattern="^(link_device|website_signin)$")
    business_id: str = Field(min_length=1)
    device_label: str = Field(default="Phone", min_length=1, max_length=100)


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1)
    scan_token: str = Field(min_length=1)


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scan_token: str = Field(min_length=1)
    device: dict[str, Any]


class RejectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scan_token: str = Field(min_length=1)


class RefreshDeviceTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: str = Field(min_length=1)
    refresh_token: str = Field(min_length=1)


# ── Pairing endpoints ─────────────────────────────────────────────────────────

@pairing_router.post("/moneychat/pairing-sessions", status_code=201)
async def create_pairing_session_endpoint(
    body: CreatePairingRequest,
    user: User = Depends(_require_web_user),
) -> dict[str, Any]:
    biz = _assert_owned(body.business_id, user.id)
    session = create_pairing_session(
        purpose=body.purpose,
        business_id=body.business_id,
        user_id=user.id,
        device_label=body.device_label,
        business_name=biz.get("name", ""),
    )
    path = "connect" if body.purpose == "link_device" else "signin"
    qr_payload = f"moneychat://{path}?session_id={session.id}&token={session.scan_token}"
    return {
        "id": session.id,
        "status": session.status,
        "qr_payload": qr_payload,
        "expires_at": datetime.fromtimestamp(session.expires_at, tz=timezone.utc).isoformat(),
        "poll_after_seconds": 2,
    }


@pairing_router.post("/moneychat/pairing-sessions/resolve")
async def resolve_pairing_session(body: ResolveRequest) -> dict[str, Any]:
    """Phone scans QR — sees the business details before deciding to approve."""
    session = _get_active_session(body.session_id)
    if session.status != "pending":
        raise HTTPException(status_code=409, detail="Pairing session already used.", headers={"X-Error-Code": "PAIRING_ALREADY_USED"})
    if session.scan_token != body.scan_token:
        raise HTTPException(status_code=403, detail="Invalid scan token.")

    session.status = "scanned"
    session.scanned_at = time.time()

    biz = get_business(session.business_id)
    return {
        "session_id": session.id,
        "purpose": session.purpose,
        "business": {
            "id": session.business_id,
            "name": biz.get("name", "") if biz else session.business_name,
        },
        "requested_permissions": DEVICE_PERMISSIONS,
        "expires_at": datetime.fromtimestamp(session.expires_at, tz=timezone.utc).isoformat(),
    }


@pairing_router.post("/moneychat/pairing-sessions/{session_id}/approve")
async def approve_pairing_session(
    session_id: str, body: ApproveRequest,
) -> dict[str, Any]:
    """Phone approves after showing the user the verified business details."""
    session = _get_active_session(session_id)
    if session.status != "scanned":
        raise HTTPException(status_code=409, detail="Session must be in scanned state to approve.", headers={"X-Error-Code": "PAIRING_ALREADY_USED"})
    if session.scan_token != body.scan_token:
        raise HTTPException(status_code=403, detail="Invalid scan token.")

    dev_info = body.device
    device = {
        "id": f"dev_{uuid.uuid4().hex[:12]}",
        "business_id": session.business_id,
        "user_id": session.user_id,
        "name": session.device_label,
        "installation_id": dev_info.get("installation_id"),
        "platform": dev_info.get("platform"),
        "app_version": dev_info.get("app_version"),
        "status": "connected",
        "permissions": DEVICE_PERMISSIONS,
        "linked_at": _now_iso(),
        "last_seen_at": _now_iso(),
    }
    create_device(device)

    credentials = issue_device_tokens(
        device_id=device["id"],
        business_id=session.business_id,
        user_id=session.user_id,
    )

    session.status = "linked"
    session.device_id = device["id"]
    session._credentials = credentials

    biz = get_business(session.business_id)

    return {
        "status": "linked",
        "business_id": session.business_id,
        "device": {"id": device["id"], "name": device["name"]},
        "device_credentials": credentials,
        "sync_config": {
            "spreadsheet_id": biz.get("spreadsheet_id") if biz else None,
            "sheet_name": biz.get("sheet_name", "Transactions") if biz else "Transactions",
            "user_id": session.user_id,
            "currency": biz.get("currency", "KES") if biz else "KES",
            "webhook_url": "/webhooks/inbound",
        },
    }


@pairing_router.get("/moneychat/pairing-sessions/{session_id}")
async def poll_pairing_session(
    session_id: str,
    user: User = Depends(_require_web_user),
) -> dict[str, Any]:
    """Browser polls this until status becomes linked/rejected/expired."""
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Pairing session not found.")
    if session.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to view this session.")

    result: dict[str, Any] = {"id": session.id, "status": session.status}
    if session.device_id:
        device = get_device(session.device_id)
        result["device"] = {
            "id": session.device_id,
            "name": device.get("name", "") if device else session.device_label,
        }
        result["next_step"] = "sheets_setup"
    return result


@pairing_router.post("/moneychat/pairing-sessions/{session_id}/reject")
async def reject_pairing_session(
    session_id: str, body: RejectRequest,
) -> dict[str, Any]:
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Pairing session not found.")
    if session.scan_token != body.scan_token:
        raise HTTPException(status_code=403, detail="Invalid scan token.")
    session.status = "rejected"
    return {"status": "rejected"}


@pairing_router.delete("/moneychat/pairing-sessions/{session_id}", status_code=204)
async def cancel_pairing_session(
    session_id: str,
    user: User = Depends(_require_web_user),
) -> None:
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Pairing session not found.")
    if session.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to cancel this session.")
    session.status = "cancelled"


# ── Device token refresh ──────────────────────────────────────────────────────

@pairing_router.post("/moneychat/device-sessions/refresh")
async def refresh_device_token(body: RefreshDeviceTokenRequest) -> dict[str, Any]:
    try:
        payload = verify_device_token(body.refresh_token, "refresh")
    except pyjwt.InvalidTokenError as error:
        raise HTTPException(status_code=401, detail="Refresh token is invalid or expired.") from error

    if payload.get("device_id") != body.device_id:
        raise HTTPException(status_code=403, detail="Device ID does not match the token.")

    device = get_device(body.device_id)
    if not device or device.get("status") == "revoked":
        raise HTTPException(status_code=401, detail="Device has been revoked.")

    update_device(body.device_id, {"last_seen_at": _now_iso()})

    return issue_device_tokens(
        device_id=payload["device_id"],
        business_id=payload["business_id"],
        user_id=payload["user_id"],
    )


# ── Website sign-in via MoneyChat QR ─────────────────────────────────────────

class CreateSignInSessionRequest(BaseModel):
    return_to: str | None = Field(default="/auth/callback")


@pairing_router.post("/auth/moneychat/sessions", status_code=201)
async def create_signin_session(body: CreateSignInSessionRequest) -> dict[str, Any]:
    """Website shows a QR code that the authenticated MoneyChat phone owner scans to sign in."""
    session = create_pairing_session(
        purpose="website_signin",
        business_id="",
        user_id="",
        device_label="browser",
    )
    qr_payload = f"moneychat://signin?session_id={session.id}&token={session.scan_token}"
    return {
        "id": session.id,
        "qr_payload": qr_payload,
        "expires_at": datetime.fromtimestamp(session.expires_at, tz=timezone.utc).isoformat(),
    }


@pairing_router.get("/auth/moneychat/sessions/{session_id}")
async def poll_signin_session(session_id: str) -> dict[str, Any]:
    """Browser polls until the phone owner has approved the sign-in."""
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Sign-in session not found.")
    result: dict[str, Any] = {"status": session.status}
    if session.status == "linked":
        result["next_step"] = "business_setup"
    return result


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_active_session(session_id: str) -> PairingSession:
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Pairing session not found.")
    if session.is_expired() or session.status == "expired":
        raise HTTPException(
            status_code=410,
            detail="Pairing session has expired.",
            headers={"X-Error-Code": "PAIRING_EXPIRED"},
        )
    if session.status in ("cancelled", "rejected"):
        raise HTTPException(
            status_code=409,
            detail="Pairing session was cancelled or rejected.",
            headers={"X-Error-Code": "PAIRING_ALREADY_USED"},
        )
    return session
