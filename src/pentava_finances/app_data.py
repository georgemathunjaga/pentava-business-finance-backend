"""What a linked phone may read: the customers, invoices, transactions and totals the website shows.

Nothing here writes to the sheet. Amounts are in cents, like the invoice calls.
"""
from datetime import date
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.concurrency import run_in_threadpool

from . import google_sheets
from .boost_assessment import transaction_date
from .invoices import _allowed, _items, _minor, _owed, _reader, _tab, _table
from .reports import compute_report
from .sheet_columns import SheetColumnsError, resolve_columns, tab_range
from .webhooks import SHEET_ERRORS, Destination, destination_of, raise_sheet_error

router = APIRouter(prefix="/moneychat/data", tags=["App data"])

PERMISSIONS = ("records:read",)
NOT_BILLED = {"draft", "cancelled", "canceled", "void"}
DIRECTIONS = {"income": "income", "in": "income", "credit": "income",
              "expense": "expense", "out": "expense", "debit": "expense"}


def _records(to: Destination, business_id: str, kind: str, default: str) -> list:
    """The rows of the invoices or customers tab, as readers. A tab not made yet has none."""
    tab = _tab(business_id, kind, default)
    book = google_sheets.get_spreadsheet(to.spreadsheet_id, to.owner_id)
    titles = {str(sheet["properties"]["title"]).lower() for sheet in book.get("sheets", [])}
    if tab.lower() not in titles:
        return []
    headers, rows = _table(to, tab)
    return [_reader(headers, row) for row in rows]


def _transactions(to: Destination) -> list[dict[str, Any]]:
    """Every payment in the sheet, newest first."""
    values = google_sheets.get_sheet_values(to.spreadsheet_id, tab_range(to.sheet_name), to.owner_id).get("values", [])
    if not values:
        return []
    columns = resolve_columns(values[0], to.columns)
    if "date" not in columns or "amount" not in columns:
        raise SheetColumnsError("The sheet has no date or amount column. Review the columns in Data setup.")
    linked = next((i for i, name in enumerate(values[0]) if str(name).strip().lower() == "customer id"), -1)

    found = []
    for row in values[1:]:
        def cell(index: int) -> str:
            return str(row[index]).strip() if 0 <= index < len(row) else ""

        def field(key: str) -> str:
            return cell(columns.get(key, -1))

        if not any(str(value).strip() for value in row):
            continue
        day = transaction_date(field("date"))
        found.append({
            "date": day.isoformat() if day else field("date") or None,
            "amount_minor": _minor(field("amount")),
            "currency": (field("currency") or to.currency).upper(),
            "direction": DIRECTIONS.get(field("direction").lower(), "unknown"),
            "category": field("category") or None,
            "description": field("customer") or None,
            "reference": field("reference") or None,
            "customer_id": cell(linked) or None,
        })
    return sorted(found, key=lambda item: item["date"] or "", reverse=True)


def _invoice(read, names: dict[str, str], currency: str) -> dict[str, Any]:
    total, paid, owed = _owed(read)
    due, issued = transaction_date(read("due date")), transaction_date(read("issue date"))
    status = read("status") or "Unpaid"
    if due and due < date.today() and owed > 0 and status.lower() not in NOT_BILLED | {"paid"}:
        status = "Overdue"
    return {
        "number": read("invoice number"),
        "customer_id": read("customer id") or None,
        "customer": names.get(read("customer id")) or read("customer id") or None,
        "items": _items(read("items")),
        "currency": (read("currency") or currency).upper(),
        "total_minor": total,
        "paid_minor": paid,
        "balance_minor": owed,
        "status": status,
        "issued": issued.isoformat() if issued else None,
        "due": due.isoformat() if due else None,
    }


def _customers_by_id(to: Destination, business_id: str) -> dict[str, dict[str, Any]]:
    """Rows sharing a Customer ID are one customer, as on the website."""
    customers: dict[str, dict[str, Any]] = {}
    wanted = {"name": ("customer name",), "phone": ("phone number", "phone"), "email": ("email", "email address"),
              "contact_person": ("contact person",), "type": ("customer type",), "status": ("status",)}
    for read in _records(to, business_id, "customers", "Customers"):
        key = read("customer id")
        if not key:
            continue
        customer = customers.setdefault(key, {"id": key, **{field: None for field in wanted}})
        for field, headings in wanted.items():
            customer[field] = customer[field] or read(*headings) or None
    return customers


def _invoice_list(to: Destination, business_id: str, customers: dict) -> list[dict[str, Any]]:
    names = {key: customer["name"] for key, customer in customers.items()}
    return [_invoice(read, names, to.currency)
            for read in _records(to, business_id, "invoices", "invoices") if read("invoice number")]


def _list_customers(to: Destination, business_id: str) -> dict[str, Any]:
    customers = _customers_by_id(to, business_id)
    totals: dict[str, dict[str, dict[str, int]]] = {key: {} for key in customers}

    def add(customer_id, currency, name, value):
        if customer_id not in totals:
            return
        entry = totals[customer_id].setdefault(currency, {
            "money_in_minor": 0, "money_out_minor": 0, "invoiced_minor": 0, "paid_minor": 0, "owed_minor": 0})
        entry[name] += value

    for item in _transactions(to):
        name = {"income": "money_in_minor", "expense": "money_out_minor"}.get(item["direction"])
        if name:
            add(item["customer_id"], item["currency"], name, item["amount_minor"])
    for invoice in _invoice_list(to, business_id, customers):
        if invoice["status"].lower() in NOT_BILLED:
            continue
        for name, source in (("invoiced_minor", "total_minor"), ("paid_minor", "paid_minor"),
                             ("owed_minor", "balance_minor")):
            add(invoice["customer_id"], invoice["currency"], name, invoice[source])
    return {"items": [
        {**customer, "totals": [{"currency": code, **values} for code, values in totals[key].items()]}
        for key, customer in customers.items()]}


def _list_invoices(to: Destination, business_id: str) -> dict[str, Any]:
    return {"items": _invoice_list(to, business_id, _customers_by_id(to, business_id))}


def _list_transactions(to: Destination, limit: int, offset: int, customer_id: str | None,
                       start: date | None, end: date | None) -> dict[str, Any]:
    items = _transactions(to)
    if customer_id:
        items = [item for item in items if item["customer_id"] == customer_id]
    if start:
        items = [item for item in items if (item["date"] or "") >= start.isoformat()]
    if end:
        items = [item for item in items if item["date"] and item["date"][:10] <= end.isoformat()]
    after = offset + limit
    return {"items": items[offset:after], "total": len(items), "next_offset": after if after < len(items) else None}


def _summary(to: Destination, business_id: str, period: str) -> dict[str, Any]:
    rows = [{"date": item["date"] or "", "amount": item["amount_minor"], "type": item["direction"],
             "category": (item["category"] or "uncategorised").lower()} for item in _transactions(to)]
    report = compute_report(rows, period=period, currency=to.currency)
    totals = report["summary"]
    owed: dict[str, dict[str, int]] = {}
    for invoice in _invoice_list(to, business_id, {}):
        if invoice["status"].lower() in NOT_BILLED or invoice["balance_minor"] <= 0:
            continue
        entry = owed.setdefault(invoice["currency"], {"owed_minor": 0, "overdue_minor": 0})
        entry["owed_minor"] += invoice["balance_minor"]
        if invoice["status"] == "Overdue":
            entry["overdue_minor"] += invoice["balance_minor"]
    return {
        "period": period,
        "currency": to.currency,
        "money_in_minor": int(totals["total_income"]),
        "money_out_minor": int(totals["total_expenses"]),
        "net_minor": int(totals["net"]),
        "income_count": totals["income_count"],
        "expense_count": totals["expense_count"],
        "expenses_by_category": [{"category": row["category"], "amount_minor": int(row["amount"])}
                                 for row in report["by_category"]],
        "trend": [{"date": point["date"], "money_in_minor": int(point["income"]),
                   "money_out_minor": int(point["expense"])} for point in report["trend"]],
        "invoices_owed": [{"currency": code, **values} for code, values in owed.items()],
    }


async def _read(authorization: str | None, work) -> dict[str, Any]:
    """Runs work(destination, business_id) for the business the phone is linked to."""
    business_id = _allowed(authorization, PERMISSIONS[0])
    destination = destination_of(business_id)
    try:
        return await run_in_threadpool(work, destination, business_id)
    except SheetColumnsError as error:
        raise HTTPException(422, str(error)) from error
    except SHEET_ERRORS as error:
        raise_sheet_error(error)


@router.get("/customers")
async def customers(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    return await _read(authorization, _list_customers)


@router.get("/invoices")
async def all_invoices(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    return await _read(authorization, _list_invoices)


@router.get("/transactions")
async def transactions(
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    customer_id: str | None = None,
    start: date | None = Query(None, alias="from"),
    end: date | None = Query(None, alias="to"),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    return await _read(authorization, lambda to, _: _list_transactions(to, limit, offset, customer_id, start, end))


@router.get("/summary")
async def summary(
    period: str = Query("month", pattern="^(today|week|month|year|all)$"),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    return await _read(authorization, lambda to, business_id: _summary(to, business_id, period))
