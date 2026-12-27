import pytest
from fastapi.testclient import TestClient

from pentava_finances import google_sheets
from pentava_finances.main import app
from pentava_finances.records import _owner


@pytest.fixture
def tabs(monkeypatch):
    """Each tab is a list of rows, standing in for the owner's spreadsheet."""
    tabs = {"Transactions": [["Date"]]}

    def split(sheet_range):
        title, _, cells = sheet_range.partition("'!")
        return tabs[title.strip("'")], cells

    def get(spreadsheet_id, sheet_range, user_id, *, formulas=False):
        rows, cells = split(sheet_range)
        if cells:
            number = int(cells.split(":")[0])
            rows = rows[number - 1:number]
        return {"values": [list(row) for row in rows]}

    def update(spreadsheet_id, cells, user_id):
        for cell, value in cells.items():
            rows, at = split(cell)
            number, column = int(at[1:]), ord(at[0]) - 65
            rows.extend([] for _ in range(number - len(rows)))
            row = rows[number - 1]
            row.extend([""] * (column + 1 - len(row)))
            row[column] = value

    monkeypatch.setattr(google_sheets, "get_sheet_values", get)
    monkeypatch.setattr(google_sheets, "update_sheet_cells", update)
    monkeypatch.setattr(google_sheets, "add_sheet_tab", lambda _, title, __: tabs.setdefault(title, []))
    monkeypatch.setattr(google_sheets, "widen_sheet_tab", lambda *_: None)
    monkeypatch.setattr(google_sheets, "get_spreadsheet", lambda *_: {
        "sheets": [{"properties": {"title": title}} for title in tabs]})
    return tabs


@pytest.fixture
def client():
    app.dependency_overrides[_owner] = lambda: "google_owner123"
    yield TestClient(app)
    app.dependency_overrides.clear()


def ensure(client, tab, *headers):
    return client.post("/google/sheets/abc/headers", json={"tab": tab, "headers": list(headers)})


def change(client, key, **values):
    return client.patch("/google/sheets/abc/records", json={
        "tab": "invoices", "key_column": "Invoice Number", "key": key,
        "values": {name.replace("_", " "): value for name, value in values.items()},
    })


def test_a_new_sheet_gets_the_tab_and_headings(client, tabs):
    response = ensure(client, "Customers", "Customer ID", "Customer Name")
    assert response.status_code == 200
    assert tabs["Customers"] == [["Customer ID", "Customer Name"]]


def test_existing_headings_and_rows_stay_where_they_are(client, tabs):
    tabs["Invoices"] = [["Total Amount", "Invoice number"], [5, "INV-1"]]
    response = ensure(client, "invoices", "Invoice Number", "Total Amount", "Sent On")
    assert response.json()["headers"] == ["Total Amount", "Invoice number", "Sent On"]
    assert tabs["Invoices"] == [["Total Amount", "Invoice number", "Sent On"], [5, "INV-1"]]
    assert "invoices" not in tabs


def test_marking_one_invoice_changes_only_its_row(client, tabs):
    tabs["invoices"] = [["Invoice Number", "Status"], ["INV-1", "Unpaid"], ["INV-2", "Unpaid"]]
    assert change(client, "INV-2", Status="Paid").status_code == 200
    assert tabs["invoices"][1:] == [["INV-1", "Unpaid"], ["INV-2", "Paid"]]


def test_refuses_rather_than_guessing(client, tabs):
    tabs["invoices"] = [["Invoice Number", "Status"], ["INV-1", "Unpaid"], ["INV-1", "Unpaid"], ["INV-3", "=A1"]]
    assert change(client, "INV-9", Status="Paid").status_code == 404
    assert change(client, "INV-1", Status="Paid").status_code == 409
    assert change(client, "INV-3", Sent_On="today").status_code == 422
    assert change(client, "INV-3", Status="Paid").status_code == 422
    assert tabs["invoices"][3] == ["INV-3", "=A1"]


def test_linking_several_transactions_writes_only_their_customer(client, tabs):
    tabs["Transactions"] = [["Reference", "Customer ID"], ["A1"], ["B2"], ["C3", "CUS-9"]]
    body = {"tab": "Transactions", "key_column": "Reference", "column": "Customer ID", "value": "CUS-1"}
    response = client.post("/google/sheets/abc/records/column", json={**body, "keys": ["A1", "B2"]})
    assert response.json()["rows"] == 2
    assert tabs["Transactions"][1:] == [["A1", "CUS-1"], ["B2", "CUS-1"], ["C3", "CUS-9"]]
    response = client.post("/google/sheets/abc/records/column", json={**body, "keys": ["C3", "gone"]})
    assert response.status_code == 404
    assert tabs["Transactions"][3] == ["C3", "CUS-9"]


def test_phone_invoices_never_read_the_transactions_tab(monkeypatch):
    from pentava_finances import invoices
    monkeypatch.setattr(invoices, "get_business", lambda _: {
        "sheet_name": "Transactions", "record_tabs": {"customers": "transactions", "invoices": "Bills"}})
    assert invoices._tab("biz", "customers", "Customers") == "Customers"
    assert invoices._tab("biz", "invoices", "invoices") == "Bills"
