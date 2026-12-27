"""Customers and invoices the owner keeps in their own sheet.

Two things the plain append endpoint cannot do: give a new sheet the tab and
headings a record needs, and change a record that is already there.
"""
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import google_sheets
from .identity import require_user
from .sheet_columns import column_letter, tab_range
from .webhooks import SHEET_ERRORS, raise_sheet_error, sheet_locks

router = APIRouter(prefix="/google/sheets/{spreadsheet_id}", tags=["Records"])


async def _owner(request: Request) -> str:
    return (await require_user(request)).id


class TabHeaders(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tab: str = Field(min_length=1, max_length=100)
    headers: list[str] = Field(min_length=1, max_length=60)


class RecordChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tab: str = Field(min_length=1, max_length=100)
    key_column: str = Field(min_length=1, max_length=100)
    key: str = Field(min_length=1, max_length=200)
    values: dict[str, str | int | float] = Field(min_length=1, max_length=20)


class ColumnChange(BaseModel):
    """One value put in one column of several rows, as when linking transactions to a customer."""
    model_config = ConfigDict(extra="forbid")
    tab: str = Field(min_length=1, max_length=100)
    key_column: str = Field(min_length=1, max_length=100)
    keys: list[str] = Field(min_length=1, max_length=1000)
    column: str = Field(min_length=1, max_length=100)
    value: str = Field(max_length=200)


def _plain(header: Any) -> str:
    return str(header).strip().lower()


def _ensure(spreadsheet_id: str, body: TabHeaders, owner: str) -> list[str]:
    sheets = google_sheets.get_spreadsheet(spreadsheet_id, owner).get("sheets", [])
    # Google treats tab names that differ only in case as the same name.
    titles = {_plain(sheet["properties"]["title"]): sheet["properties"]["title"] for sheet in sheets}
    tab = titles.get(_plain(body.tab))
    if tab is None:
        tab = body.tab
        google_sheets.add_sheet_tab(spreadsheet_id, tab, owner)
    rows = google_sheets.get_sheet_values(spreadsheet_id, tab_range(tab, "1:1"), owner).get("values", [])
    headers = list(rows[0]) if rows else []
    have = {_plain(header) for header in headers}
    missing = [header for header in body.headers if _plain(header) not in have]
    if missing:
        google_sheets.widen_sheet_tab(spreadsheet_id, tab, len(headers) + len(missing), owner)
        google_sheets.update_sheet_cells(
            spreadsheet_id,
            {tab_range(tab, f"{column_letter(len(headers) + i)}1"): header for i, header in enumerate(missing)},
            owner,
        )
    return headers + missing


def _change(spreadsheet_id: str, body: RecordChange, owner: str) -> None:
    values = google_sheets.get_sheet_values(spreadsheet_id, tab_range(body.tab), owner).get("values", [])
    headers = {_plain(header): i for i, header in reversed(list(enumerate(values[0] if values else [])))}
    missing = [name for name in (body.key_column, *body.values) if _plain(name) not in headers]
    if missing:
        raise HTTPException(422, f"Add these columns to the {body.tab} tab: {', '.join(missing)}.")
    at = headers[_plain(body.key_column)]
    matches = [
        number for number, row in enumerate(values[1:], start=2)
        if at < len(row) and str(row[at]).strip() == body.key
    ]
    if not matches:
        raise HTTPException(404, "That record is no longer in the sheet.")
    if len(matches) > 1:
        raise HTTPException(409, f"Two rows have the {body.key_column} {body.key}. Correct the sheet first.")
    number = matches[0]
    typed = google_sheets.get_sheet_values(
        spreadsheet_id, tab_range(body.tab, f"{number}:{number}"), owner, formulas=True,
    ).get("values", [[]])[0]
    # A sum the owner wrote into the sheet works itself out.
    cells = {
        tab_range(body.tab, f"{column_letter(headers[_plain(name)])}{number}"): value
        for name, value in body.values.items()
        if not (headers[_plain(name)] < len(typed) and str(typed[headers[_plain(name)]]).startswith("="))
    }
    if not cells:
        raise HTTPException(422, "Those cells hold formulas in the sheet, so they were left alone.")
    google_sheets.update_sheet_cells(spreadsheet_id, cells, owner)


def _set_column(spreadsheet_id: str, body: ColumnChange, owner: str) -> int:
    values = google_sheets.get_sheet_values(spreadsheet_id, tab_range(body.tab), owner).get("values", [])
    headers = {_plain(header): i for i, header in reversed(list(enumerate(values[0] if values else [])))}
    missing = [name for name in (body.key_column, body.column) if _plain(name) not in headers]
    if missing:
        raise HTTPException(422, f"Add these columns to the {body.tab} tab: {', '.join(missing)}.")
    at, letter = headers[_plain(body.key_column)], column_letter(headers[_plain(body.column)])
    keys = set(body.keys)
    rows = [
        (number, str(row[at]).strip()) for number, row in enumerate(values[1:], start=2)
        if at < len(row) and str(row[at]).strip() in keys
    ]
    # All or nothing, so the screen never reports a link that was only half made.
    if keys - {key for _, key in rows}:
        raise HTTPException(404, "Some of those records are no longer in the sheet. Refresh and try again.")
    google_sheets.update_sheet_cells(
        spreadsheet_id, {tab_range(body.tab, f"{letter}{number}"): body.value for number, _ in rows}, owner,
    )
    return len(rows)


@router.post("/records/column")
def set_column(spreadsheet_id: str, body: ColumnChange, owner: str = Depends(_owner)) -> dict[str, Any]:
    try:
        with sheet_locks[spreadsheet_id]:
            return {"success": True, "rows": _set_column(spreadsheet_id, body, owner)}
    except SHEET_ERRORS as error:
        raise_sheet_error(error)


@router.post("/headers")
def ensure_headers(spreadsheet_id: str, body: TabHeaders, owner: str = Depends(_owner)) -> dict[str, Any]:
    try:
        with sheet_locks[spreadsheet_id]:
            return {"success": True, "headers": _ensure(spreadsheet_id, body, owner)}
    except SHEET_ERRORS as error:
        raise_sheet_error(error)


@router.patch("/records")
def change_record(spreadsheet_id: str, body: RecordChange, owner: str = Depends(_owner)) -> dict[str, Any]:
    try:
        with sheet_locks[spreadsheet_id]:
            _change(spreadsheet_id, body, owner)
    except SHEET_ERRORS as error:
        raise_sheet_error(error)
    return {"success": True}
