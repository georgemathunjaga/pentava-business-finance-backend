"""Which column of a transaction sheet holds which field.

Mirrors FIELDS, autoMap and resolveMapping in the website's setup/sheets.js, so
a payment is written to the same columns the website reads it from.
"""
import re
from typing import Any

# key: (the template's heading, other headings it goes by)
FIELDS: dict[str, tuple[str, tuple[str, ...]]] = {
    "reference": ("Transaction Code", ("transaction code", "reference", "transaction reference", "transaction id", "ref")),
    "direction": ("Transaction type", ("transaction type", "direction", "type", "money in / out")),
    "category": ("Category", ("category", "message type", "type of transaction")),
    "customer": ("Recipient", ("recipient", "customer", "description", "customer name")),
    "amount": ("Amount", ("amount", "amount kes", "amount (kes)", "value", "transaction amount")),
    "currency": ("Currency", ("currency", "curr")),
    "transactionCost": ("Transaction Cost", ("transaction cost",)),
    "fulizaCost": ("Fuliza Cost", ("fuliza cost",)),
    "additionalTransactionCost": ("Transaction cost", ("transaction cost",)),
    "date": ("Date_Time", ("date time", "date", "transaction date", "timestamp")),
    "recordedBy": ("Recorded By", ("recorded by", "device", "device id")),
}
REQUIRED = {"date": "date", "reference": "transaction code", "amount": "amount"}


class SheetColumnsError(ValueError):
    """The sheet's headings do not say where a payment should go."""


def _plain(value: Any) -> str:
    return re.sub(r"[_-]+", " ", str(value).strip().lower())


def _is_exact(header: Any, key: str) -> bool:
    return str(header).strip() == FIELDS[key][0]


def _is_alias(header: Any, key: str) -> bool:
    return _plain(header) in FIELDS[key][1]


def resolve_columns(headers: list[Any], mapping: dict[str, int] | None = None) -> dict[str, int]:
    """The column of each field that has one. [mapping] is what the owner chose;
    a chosen column that has since moved is found again by its heading."""
    found: dict[str, int] = {}
    used: set[int] = set()
    unresolved = []
    for key in FIELDS:
        if not mapping:
            unresolved.append(key)
            continue
        index = mapping.get(key, -1)
        if index < 0:
            continue  # The owner left this field out.
        header = headers[index] if index < len(headers) else ""
        custom = str(header).strip() and not any(
            _is_exact(header, other) or _is_alias(header, other) for other in FIELDS
        )
        if (_is_exact(header, key) or custom) and index not in used:
            found[key] = index
            used.add(index)
        else:
            unresolved.append(key)
    for matches in (_is_exact, _is_alias):
        for key in unresolved:
            if key in found:
                continue
            index = next((i for i, header in enumerate(headers) if i not in used and matches(header, key)), None)
            if index is not None:
                found[key] = index
                used.add(index)
    return found


def writable_columns(headers: list[Any], mapping: dict[str, int] | None) -> dict[str, int]:
    """Like resolve_columns, but refuses a sheet a payment cannot be written to."""
    columns = resolve_columns(headers, mapping)
    missing = [label for key, label in REQUIRED.items() if key not in columns]
    if missing:
        raise SheetColumnsError(
            f"The sheet has no column for the {', '.join(missing)}. Review the columns in Data setup."
        )
    named = [i for i, header in enumerate(headers) if str(header).strip()]
    # Google starts a new table at an empty heading, which would shift the row.
    if len(named) != named[-1] - named[0] + 1:
        raise SheetColumnsError("Give every column of the sheet a heading, with no empty ones between them.")
    return columns


def column_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def tab_range(tab: str, cells: str | None = None) -> str:
    title = "'" + tab.replace("'", "''") + "'"
    return title if cells is None else f"{title}!{cells}"
