"""Business Boost cash flow from one authorized transaction source."""
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from .google_sheets import get_sheet_values
from .identity import User, database
from .transactions import _decrypt_record


NAIROBI = timezone(timedelta(hours=3))
TERMS = (12, 18, 24)
BUDGET_SHARE = Decimal("0.25")
ANNUAL_RATE = Decimal("0.15")
DISPLAY_LIMIT = 100


def month_start(day: date, months_back: int = 0) -> date:
    year, month = divmod(day.year * 12 + day.month - 1 - months_back, 12)
    return date(year, month + 1, 1)


def transaction_date(value) -> date | None:
    text = str(value or "").strip()
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return (stamp.astimezone(NAIROBI) if stamp.tzinfo else stamp).date()
    except ValueError:
        try:
            return datetime.strptime(text.split(" ")[0], "%d/%m/%Y").date()
        except ValueError:
            return None


def normalized(value) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def provider_name(source, category) -> str:
    explicit = normalized(source)
    tag = normalized(category)
    for key, aliases in (
        ("M-PESA", ("mpesa", "m pesa", "safaricom")),
        ("KCB", ("kcb",)),
        ("Equity Bank", ("equity",)),
        ("Co-op Bank", ("co op", "coop", "co operative", "cooperative")),
        ("NCBA", ("ncba",)),
    ):
        if any(value == alias or value.startswith(alias + " ")
               for alias in aliases for value in (explicit, tag)):
            return key
    if explicit in ("bank", "bank transfer") or tag in ("bank", "bank transfer"):
        return "Bank (unspecified)"
    return str(source).strip() if explicit and explicit != "google sheets" else "Uncategorized provider"


SHEET_COLUMNS = {
    "date": ("date", "date time", "transaction date", "timestamp"),
    "amount": ("amount", "amount kes", "value", "transaction amount"),
    "currency": ("currency", "currency code"),
    "direction": ("type", "transaction type", "direction", "money in out"),
    "category": ("category", "message type"),
    "description": ("description", "recipient", "customer", "customer name"),
    "reference": ("reference", "transaction code", "transaction reference", "transaction id", "ref"),
    "recorded_by": ("recorded by", "device", "device id"),
    "source": ("source", "provider", "bank", "sender"),
}


def sheet_transactions(spreadsheet_id: str, sheet: str, owner: User, mapping: dict):
    tab = sheet.replace("'", "''")
    values = get_sheet_values(spreadsheet_id, f"'{tab}'", owner.id).get("values", [])
    if not values:
        return
    headers, *rows = values
    keys = [normalized(header) for header in headers]
    recognized = {alias for aliases in SHEET_COLUMNS.values() for alias in aliases}
    indexes = {}
    for field, aliases in SHEET_COLUMNS.items():
        configured = mapping.get(field, -1)
        if 0 <= configured < len(keys) and (keys[configured] in aliases or keys[configured] not in recognized):
            indexes[field] = configured
        else:
            indexes[field] = next((keys.index(alias) for alias in aliases if alias in keys), -1)
    if any(indexes[field] < 0 for field in ("amount", "date", "direction")):
        raise ValueError("The linked sheet needs mapped date, amount, and transaction direction columns.")
    assigned = [index for index in indexes.values() if index >= 0]
    if len(set(assigned)) != len(assigned):
        raise ValueError("The linked sheet contains overlapping column assignments.")
    for row in rows:
        if not any(str(value or "").strip() for value in row):
            continue
        yield {field: row[index] if 0 <= index < len(row) else "" for field, index in indexes.items()}


def saved_transactions(business_id: str, owner: User):
    with database() as db:
        cursor = db.execute("SELECT * FROM records WHERE owner=? ORDER BY created DESC, id DESC", (owner.id,))
        for row in cursor:
            payload = _decrypt_record(dict(row), owner)["payload"]
            if payload.get("business_id") != business_id:
                continue
            yield {
                **payload,
                "date": (payload.get("occurred_at") or payload.get("date") or payload.get("timestamp")
                         or payload.get("Date_Time") or payload.get("date_time")),
                "amount": payload.get("amount", payload.get("Amount")),
                "direction": (payload.get("direction") or payload.get("type")
                              or payload.get("transaction_type") or payload.get("Transaction type")),
                "currency": payload.get("currency") or payload.get("Currency"),
                "category": payload.get("category") or payload.get("Category"),
                "description": (payload.get("counterparty_name") or payload.get("description")
                                or payload.get("Recipient")),
                "reference": (payload.get("reference") or payload.get("transaction_reference")
                              or payload.get("Transaction Code")),
                "recorded_by": payload.get("recorded_by") or payload.get("device_id"),
            }


def positive_amount(row) -> Decimal | None:
    try:
        if row.get("amount_minor") is not None:
            amount = Decimal(str(row["amount_minor"])) / 100
        else:
            raw = str(row.get("amount", "")).strip().replace(",", "")
            amount = Decimal(re.sub(r"(?i)^(kes|ksh)\s*|\s*(kes|ksh)$", "", raw))
        if amount.is_finite() and 0 < amount <= 1_000_000_000_000:
            return amount.quantize(Decimal(".01"))
    except (InvalidOperation, ValueError):
        pass
    return None


def assessment(rows, *, source: str, currency: str, today: date):
    end = month_start(today)
    start = month_start(today, 3)
    months = {
        month_start(today, offset).isoformat()[:7]: {
            "total_income": Decimal(0), "total_expenses": Decimal(0),
            "income_count": 0, "expense_count": 0,
        }
        for offset in (3, 2, 1)
    }
    spending = Counter()
    providers = Counter()
    parsed = []
    omitted = 0
    for row in rows:
        day = transaction_date(row.get("date"))
        if day is not None and not start <= day < end:
            continue
        direction = normalized(row.get("direction") or row.get("type"))
        direction = {"credit": "income", "debit": "expense", "money in": "income",
                     "money out": "expense", "in": "income", "out": "expense"}.get(direction, direction)
        amount = positive_amount(row)
        if (day is None or amount is None or direction not in ("income", "expense")
                or str(row.get("currency") or currency).strip().upper() != currency):
            omitted += 1
            continue
        # Self transfers do not add income or spending to the business.
        category = str(row.get("category") or "").strip() or "Uncategorized"
        if normalized(category) in ("internal transfer", "own account transfer", "self transfer"):
            omitted += 1
            continue
        provider = provider_name(row.get("source"), category)
        month = months[day.isoformat()[:7]]
        month["total_income" if direction == "income" else "total_expenses"] += amount
        month[direction + "_count"] += 1
        if direction == "expense":
            spending[category] += amount
        providers[provider] += 1
        parsed.append({
            "provider": provider, "date": day.isoformat(), "amount": float(amount),
            "currency": currency, "direction": direction, "category": category,
            "name": str(row.get("description") or "")[:200],
            "reference": str(row.get("reference") or "")[:100],
            "recordedBy": str(row.get("recorded_by") or "")[:100],
        })

    series = [
        {"month": month, **data, "net": data["total_income"] - data["total_expenses"]}
        for month, data in months.items()
    ]
    ready = currency == "KES" and all(row["income_count"] and row["expense_count"] for row in series)
    weakest = min(series, key=lambda month: month["net"])
    budget = int(max(Decimal(0), weakest["net"]) * BUDGET_SHARE) if ready else None
    options = {}
    if budget is not None:
        rate = ANNUAL_RATE / 12
        for term in TERMS:
            factor = rate / (1 - (1 + rate) ** -term)
            options[str(term)] = {
                "capacity": int(budget / factor / 1000) * 1000,
                "payment_factor": float(factor),
            }

    shown = Counter()
    records = []
    for row in sorted(parsed, key=lambda item: item["date"], reverse=True):
        provider = row["provider"]
        if shown[provider] < DISPLAY_LIMIT:
            records.append(row)
            shown[provider] += 1
    return {
        "source": source, "currency": currency, "start": start.isoformat(),
        "end": (end - timedelta(days=1)).isoformat(), "omitted_count": omitted,
        "months": series, "records": records, "provider_counts": dict(providers),
        "categories": [{"category": name, "amount": float(amount)} for name, amount in spending.most_common()],
        "assumptions": {"annual_rate": float(ANNUAL_RATE), "budget_share": float(BUDGET_SHARE),
                        "payment_budget": budget, "terms": options},
        "status": "empty" if not parsed else "ready" if ready else "insufficient_data",
    }
