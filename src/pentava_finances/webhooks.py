"""Payments sent by MoneyChat, written straight to the business's Google Sheet.

A linked phone signs in with its own device token and can only ever write to the
business it was linked to. The shared WEBHOOK_SECRET is for copies of MoneyChat
from before that: unset it once those have been updated.
"""
import hmac
import os
import threading
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, NamedTuple

from fastapi import APIRouter, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from pydantic import BaseModel, ConfigDict, Field

from . import google_sheets
from .config import GoogleConfigurationError
from .google_auth import GoogleNotConnectedError
from .identity import device_from_bearer
from .sheet_columns import SheetColumnsError, column_letter, tab_range, writable_columns
from .storage import get_business
from .transaction_events import notify_transaction_received

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])

MAX_BULK_EVENTS = 2000

# One writer at a time for each spreadsheet: a write first reads what is there.
# This holds for the backend's single worker.
sheet_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


class Destination(NamedTuple):
    spreadsheet_id: str
    sheet_name: str
    owner_id: str
    currency: str
    columns: dict[str, int] | None


def _verify_secret(secret_header: str | None) -> None:
    webhook_secret = os.getenv("WEBHOOK_SECRET", "")
    if not webhook_secret:
        raise HTTPException(status_code=503, detail="Webhook secret is not configured.")
    if not secret_header or not hmac.compare_digest(secret_header.encode(), webhook_secret.encode()):
        raise HTTPException(status_code=401, detail="Invalid webhook secret.")


def _sender(
    authorization: str | None, secret: str | None, business_id: str | None, device_id: str | None,
) -> tuple[str | None, str | None]:
    """The business and device a request is allowed to write for."""
    if authorization:
        user, _ = device_from_bearer(authorization)
        if business_id and business_id != user.business_id:
            raise HTTPException(status_code=403, detail="This phone is linked to another business.")
        return user.business_id, user.device_id
    _verify_secret(secret)
    return business_id, device_id


def destination_of(business_id: str | None) -> Destination:
    """Only the owner's own choice in Data setup says where payments go."""
    business = get_business(business_id) if business_id else None
    if not business:
        raise HTTPException(status_code=422, detail="Could not write to sheet: business not found")
    if not business.get("spreadsheet_id"):
        raise HTTPException(
            status_code=422,
            detail="Could not write to sheet: no spreadsheet_id is linked to this business yet",
        )
    return Destination(
        business["spreadsheet_id"],
        business.get("sheet_name") or "Transactions",
        business["owner_id"],
        business.get("currency") or "KES",
        business.get("column_mapping"),
    )


def raise_sheet_error(error: Exception) -> None:
    """Says whether trying again can help: 422 needs the owner, 502 does not."""
    if isinstance(error, SheetColumnsError):
        raise HTTPException(status_code=422, detail=str(error)) from error
    if isinstance(error, (GoogleNotConnectedError, GoogleAuthError)):
        raise HTTPException(status_code=422, detail="Reconnect Google Sheets in FandFlow.") from error
    if isinstance(error, GoogleConfigurationError):
        raise HTTPException(status_code=503, detail=str(error)) from error
    if isinstance(error, HttpError):
        status = error.resp.status if error.resp else 502
        if status in (400, 401, 403, 404):
            raise HTTPException(status_code=422, detail="Google could not open the linked sheet.") from error
        raise HTTPException(status_code=502, detail="Google Sheets is not answering. Try again shortly.") from error
    raise error


SHEET_ERRORS = (SheetColumnsError, GoogleNotConnectedError, GoogleAuthError, GoogleConfigurationError, HttpError)


def _fields(payload: dict[str, Any], currency: str, device_id: str | None) -> dict[str, Any]:
    return {
        "date": payload.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "amount": payload.get("amount", ""),
        "currency": payload.get("currency") or currency,
        "direction": payload.get("type", "expense"),
        "category": payload.get("category", ""),
        "customer": payload.get("description") or payload.get("note", ""),
        "reference": payload.get("reference", ""),
        "recordedBy": payload.get("recorded_by") or device_id or "",
        "transactionCost": payload.get("transaction_cost"),
        "fulizaCost": payload.get("fuliza_cost"),
    }


def _code(reference: Any) -> str:
    return str(reference or "").strip().casefold()


def write_payments(to: Destination, events: list[dict[str, Any]], device_id: str | None) -> tuple[int, int]:
    """Appends the payments the sheet does not have yet, going by their
    transaction code. Answers how many were added and how many were there."""
    with sheet_locks[to.spreadsheet_id]:
        def read(cells: str) -> list[list[Any]]:
            return google_sheets.get_sheet_values(
                to.spreadsheet_id, tab_range(to.sheet_name, cells), to.owner_id,
            ).get("values", [])

        first = read("1:1")
        headers = first[0] if first else []
        empty = not any(str(header).strip() for header in headers)
        rows: list[list[Any]] = []
        if empty:
            headers = list(google_sheets.TRANSACTION_HEADERS)
            rows.append(headers)
        columns = writable_columns(headers, None if empty else to.columns)

        seen: set[str] = set()
        if not empty:
            letter = column_letter(columns["reference"])
            seen = {_code(row[0]) for row in read(f"{letter}2:{letter}") if row}
        start = next(i for i, header in enumerate(headers) if str(header).strip())
        added = 0
        for event in events:
            fields = _fields(event, to.currency, device_id)
            code = _code(fields["reference"])
            if code and code in seen:
                continue
            seen.add(code)
            # None leaves the owner's own columns alone.
            row: list[Any] = [None] * len(headers)
            for key, index in columns.items():
                row[index] = fields.get(key)
            rows.append(row[start:])
            added += 1
        if added:
            google_sheets.append_sheet_rows(
                to.spreadsheet_id,
                tab_range(to.sheet_name, f"{column_letter(start)}:{column_letter(len(headers) - 1)}"),
                rows,
                to.owner_id,
            )
        return added, len(events) - added


async def _receive(
    business_id: str | None, events: list[dict[str, Any]], device_id: str | None,
) -> dict[str, Any]:
    destination = destination_of(business_id)
    try:
        added, already = await run_in_threadpool(write_payments, destination, events, device_id)
    except SHEET_ERRORS as error:
        raise_sheet_error(error)
    if added and business_id:
        notify_transaction_received(business_id)
    return {
        "status": "ok",
        "id": f"msg_{uuid.uuid4().hex[:16]}",
        "appended": added,
        "already_there": already,
    }


class InboundMessage(BaseModel):
    # Older copies of MoneyChat also send where to write; that is ignored.
    model_config = ConfigDict(extra="ignore")
    business_id: str | None = None
    device_id: str | None = None
    payload: dict[str, Any]


@router.post("/inbound", status_code=200)
async def inbound_webhook(
    body: InboundMessage,
    x_webhook_secret: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    business_id, device_id = _sender(authorization, x_webhook_secret, body.business_id, body.device_id)
    return await _receive(business_id, [body.payload], device_id)


class BulkInboundMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    business_id: str | None = None
    device_id: str | None = None
    events: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_BULK_EVENTS)


@router.post("/inbound/bulk", status_code=200)
async def inbound_webhook_bulk(
    body: BulkInboundMessage,
    x_webhook_secret: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Adds many payments in a single Sheets call."""
    business_id, device_id = _sender(authorization, x_webhook_secret, body.business_id, body.device_id)
    return await _receive(business_id, body.events, device_id)
