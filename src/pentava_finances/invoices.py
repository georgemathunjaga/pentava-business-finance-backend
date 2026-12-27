"""Unpaid invoices for a linked phone, and marking one paid.

The phone compares its payments with these itself, so no payment is sent here
until the owner has agreed that it settles an invoice.
"""
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from googleapiclient.errors import HttpError
from pydantic import BaseModel, ConfigDict, Field

from . import google_sheets
from .boost_assessment import transaction_date
from .identity import device_from_bearer
from .sheet_columns import column_letter, tab_range
from .storage import get_business
from .transaction_events import notify_transaction_received
from .webhooks import SHEET_ERRORS, Destination, destination_of, raise_sheet_error, sheet_locks

router = APIRouter(prefix="/moneychat/invoices", tags=["Invoices"])

PERMISSIONS = ("invoices:read", "invoices:settle")
CLOSED = {"paid", "cancelled", "canceled", "void", "draft"}


def _minor(value: Any) -> int:
    text = re.sub(r"(?i)kes|ksh|[,\s]", "", str(value or ""))
    try:
        amount = Decimal(text or "0")
    except InvalidOperation:
        return 0
    return int((amount * 100).to_integral_value()) if amount.is_finite() else 0


def _has_tab(to: Destination, tab: str) -> bool:
    book = google_sheets.get_spreadsheet(to.spreadsheet_id, to.owner_id)
    return any(str(sheet["properties"]["title"]).lower() == tab.lower() for sheet in book.get("sheets", []))


def _table(to: Destination, tab: str) -> tuple[dict[str, int], list[list[Any]]]:
    """The headings and rows of a tab. A tab not made yet has neither."""
    try:
        values = google_sheets.get_sheet_values(to.spreadsheet_id, tab_range(tab), to.owner_id).get("values", [])
    except HttpError as error:
        # Google answers 400 to a range on a tab that is not there.
        if not error.resp or error.resp.status != 400 or _has_tab(to, tab):
            raise
        return {}, []
    if not values:
        return {}, []
    headers = {str(header).strip().lower(): i for i, header in reversed(list(enumerate(values[0])))}
    return headers, values[1:]


def _reader(headers: dict[str, int], row: list[Any]):
    def read(*names: str) -> str:
        for name in names:
            index = headers.get(name, -1)
            if 0 <= index < len(row) and str(row[index]).strip():
                return str(row[index]).strip()
        return ""
    return read


def _tab(business_id: str, kind: str, default: str) -> str:
    business = get_business(business_id) or {}
    chosen = (business.get("record_tabs") or {}).get(kind) or default
    # Never the transactions tab: linked transactions there would be read as customers.
    transactions = business.get("sheet_name") or "Transactions"
    return default if chosen.strip().lower() == transactions.strip().lower() else chosen


def _owed(read) -> tuple[int, int, int]:
    """Total, paid and still owed, in cents."""
    total, paid = _minor(read("total amount")), _minor(read("amount paid"))
    return total, paid, _minor(read("balance due")) if read("balance due") else total - paid


def _items(text: str) -> str:
    try:
        items = json.loads(text)
        return ", ".join(str(item["description"]) for item in items if item.get("description"))[:200]
    except (ValueError, TypeError, KeyError, AttributeError):
        return text[:200]


def _codes(read) -> list[str]:
    return [code for code in re.split(r"[^A-Za-z0-9-]+", read("payment references")) if code]


def _open_invoices(to: Destination, business_id: str) -> dict[str, Any]:
    headers, rows = _table(to, _tab(business_id, "invoices", "invoices"))
    unpaid = []
    used: list[str] = []
    for row in rows:
        read = _reader(headers, row)
        used += _codes(read)
        total, _, owed = _owed(read)
        if read("invoice number") and owed > 0 and read("status").lower() not in CLOSED:
            unpaid.append((read, total, owed))
    if not unpaid:
        return {"items": [], "used_references": used}
    headers, rows = _table(to, _tab(business_id, "customers", "Customers"))
    customers = {}
    for row in rows:
        read = _reader(headers, row)
        customers.setdefault(read("customer id"), (read("customer name"), read("phone number", "phone")))
    found = []
    for read, total, owed in unpaid:
        name, phone = customers.get(read("customer id"), ("", ""))
        issued, due = transaction_date(read("issue date")), transaction_date(read("due date"))
        found.append({
            "number": read("invoice number"),
            "customer": name or read("customer id"),
            "phone": phone or None,
            "items": _items(read("items")),
            "currency": (read("currency") or to.currency).upper(),
            "total_minor": total,
            "balance_minor": owed,
            "issued": issued.isoformat() if issued else None,
            "due": due.isoformat() if due else None,
        })
    return {"items": found, "used_references": used}


class InvoicePayment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invoice_number: str = Field(min_length=1, max_length=200)
    reference: str = Field(pattern=r"^[A-Za-z0-9-]{4,40}$")
    amount_minor: int = Field(gt=0, le=10**14)


def _settle(to: Destination, business_id: str, payment: InvoicePayment) -> dict[str, Any]:
    tab = _tab(business_id, "invoices", "invoices")
    with sheet_locks[to.spreadsheet_id]:
        headers, rows = _table(to, tab)
        needed = ("invoice number", "total amount", "amount paid", "balance due", "status", "payment references")
        missing = [name.title() for name in needed if name not in headers]
        if missing:
            raise HTTPException(422, f"Add these columns to the invoices sheet: {', '.join(missing)}.")
        matches = []
        for number, row in enumerate(rows, start=2):
            read = _reader(headers, row)
            used = {code.casefold() for code in _codes(read)}
            wanted = read("invoice number") == payment.invoice_number
            if payment.reference.casefold() in used:
                if wanted:
                    return {"status": "already_recorded", "balance_minor": _owed(read)[2]}
                raise HTTPException(409, "That payment is already on another invoice.")
            if wanted:
                matches.append((number, read))
        if not matches:
            raise HTTPException(404, "That invoice is no longer in the sheet.")
        if len(matches) > 1:
            raise HTTPException(409, "Two invoices have that number. Correct the sheet first.")
        number, read = matches[0]
        total, paid, owed = _owed(read)
        if owed <= 0 or read("status").lower() in CLOSED:
            raise HTTPException(409, "That invoice is not waiting for a payment.")
        if payment.amount_minor > owed:
            raise HTTPException(409, "The payment is more than the invoice still needs.")
        left = owed - payment.amount_minor
        references = ", ".join(filter(None, (read("payment references"), payment.reference)))
        cells = {
            "amount paid": (paid + payment.amount_minor) / 100,
            "balance due": left / 100,
            "status": "Partially Paid" if left else "Paid",
            "payment references": references,
        }
        # A sum the owner wrote into the sheet works itself out.
        written = google_sheets.get_sheet_values(
            to.spreadsheet_id, tab_range(tab, f"{number}:{number}"), to.owner_id, formulas=True,
        ).get("values", [[]])[0]
        if headers["amount paid"] < len(written) and str(written[headers["amount paid"]]).startswith("="):
            raise HTTPException(422, "Amount Paid is a formula in the sheet, so it was left alone.")
        google_sheets.update_sheet_cells(
            to.spreadsheet_id,
            {
                tab_range(tab, f"{column_letter(headers[name])}{number}"): value
                for name, value in cells.items()
                if not (headers[name] < len(written) and str(written[headers[name]]).startswith("="))
            },
            to.owner_id,
        )
    return {"status": "partially_paid" if left else "paid", "balance_minor": left}


def _allowed(authorization: str | None, permission: str) -> str:
    if not authorization:
        raise HTTPException(401, "A linked phone is needed.")
    user, device = device_from_bearer(authorization)
    if permission not in (device.get("permissions") or ()):
        raise HTTPException(403, "Link this phone again to let it work with invoices.")
    return user.business_id


@router.get("/open")
async def open_invoices(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    business_id = _allowed(authorization, "invoices:read")
    destination = destination_of(business_id)
    try:
        return await run_in_threadpool(_open_invoices, destination, business_id)
    except SHEET_ERRORS as error:
        raise_sheet_error(error)


@router.post("/payments")
async def record_payment(body: InvoicePayment, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    business_id = _allowed(authorization, "invoices:settle")
    destination = destination_of(business_id)
    try:
        result = await run_in_threadpool(_settle, destination, business_id, body)
    except SHEET_ERRORS as error:
        raise_sheet_error(error)
    notify_transaction_received(business_id)
    return result
