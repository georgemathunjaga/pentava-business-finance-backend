import httplib2
import pytest
from fastapi.testclient import TestClient
from googleapiclient.errors import HttpError

from pentava_finances import google_sheets, storage
from pentava_finances.device_tokens import issue_device_tokens
from pentava_finances.main import app
from pentava_finances.sheet_columns import resolve_columns

NEW_SHEET = google_sheets.TRANSACTION_HEADERS
# The website's own template: other names, in another order.
TEMPLATE = ["Transaction Code", "Transaction type", "Category", "Recipient", "Amount", "Currency",
            "Transaction Cost", "Fuliza Cost", "Transaction cost", "Date_Time", "Recorded By"]


class Sheets:
    """Stands in for Google: each tab is a list of rows."""

    def __init__(self):
        self.tabs = {"Transactions": [list(NEW_SHEET)]}
        self.appends = []
        self.users = set()

    def _tab(self, sheet_range):
        title, _, cells = sheet_range.rpartition("'!") if "'!" in sheet_range else (sheet_range[:-1], "", "")
        return self.tabs[title[1:]], cells

    def get(self, spreadsheet_id, sheet_range, user_id, *, formulas=False):
        self.users.add((spreadsheet_id, user_id))
        rows, cells = self._tab(sheet_range)
        if not cells:
            found = rows
        elif cells[0].isdigit():
            number = int(cells.split(":")[0])
            found = rows[number - 1:number]
        else:
            column = ord(cells[0]) - 65
            found = [[row[column]] if column < len(row) and row[column] is not None else [] for row in rows[1:]]
        return {"values": [["" if cell is None else str(cell) for cell in row] for row in found]}

    def append(self, spreadsheet_id, sheet_range, rows, user_id):
        self.appends.append(sheet_range)
        tab, cells = self._tab(sheet_range)
        start = ord(cells[0]) - 65
        tab.extend([None] * start + list(row) for row in rows)

    def update(self, spreadsheet_id, cells, user_id):
        for cell, value in cells.items():
            tab, at = self._tab(cell)
            row = tab[int(at[1:]) - 1]
            column = ord(at[0]) - 65
            row.extend([""] * (column + 1 - len(row)))
            row[column] = value


@pytest.fixture
def sheets(monkeypatch):
    fake = Sheets()
    monkeypatch.setattr(google_sheets, "get_sheet_values", fake.get)
    monkeypatch.setattr(google_sheets, "append_sheet_rows", fake.append)
    monkeypatch.setattr(google_sheets, "update_sheet_cells", fake.update)
    return fake


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("WEBHOOK_SECRET", "test-secret")
    monkeypatch.delenv("DEVICE_JWT_SECRET", raising=False)
    return TestClient(app)


SECRET = {"x-webhook-secret": "test-secret"}


def business(**overrides):
    return storage.create_business({
        "id": "biz_123", "name": "Amani Kitchen", "owner_id": "google_owner123",
        "currency": "KES", "spreadsheet_id": "sheet_abc", "sheet_name": "Transactions", **overrides,
    })


def phone(permissions=(), **overrides):
    device = storage.create_device({
        "id": "dev_1", "business_id": "biz_123", "user_id": "google_owner123",
        "status": "connected", "permissions": list(permissions), **overrides,
    })
    token = issue_device_tokens(device["id"], "biz_123", "google_owner123")["access_token"]
    return {"authorization": f"Bearer {token}"}


def payment(code="UAA1BB2CC3", **overrides):
    return {"date": "2026-11-17", "amount": 245.0, "type": "income", "category": "mpesa_business",
            "description": "JANE", "reference": code, **overrides}


def send(client, *events, headers):
    return client.post("/webhooks/inbound/bulk", json={"events": list(events)}, headers=headers)


def test_the_shared_secret_is_refused_when_unset_or_wrong(client, monkeypatch):
    body = {"business_id": "biz_123", "payload": {"amount": 100}}
    assert client.post("/webhooks/inbound", json=body, headers={"x-webhook-secret": "wrong"}).status_code == 401
    monkeypatch.delenv("WEBHOOK_SECRET")
    assert client.post("/webhooks/inbound", json=body, headers=SECRET).status_code == 503


def test_a_linked_phone_needs_no_secret(client, sheets, monkeypatch):
    monkeypatch.delenv("WEBHOOK_SECRET")
    business()
    response = client.post("/webhooks/inbound", json={"payload": payment()}, headers=phone())
    assert response.status_code == 200
    assert response.json()["appended"] == 1
    assert sheets.tabs["Transactions"][1] == [
        "2026-11-17", 245.0, "KES", "income", "mpesa_business", "JANE", "UAA1BB2CC3", "dev_1"]
    assert sheets.users == {("sheet_abc", "google_owner123")}


def test_a_phone_cannot_write_to_another_business(client, sheets):
    business()
    business(id="biz_other")
    response = client.post(
        "/webhooks/inbound", json={"business_id": "biz_other", "payload": payment()}, headers=phone())
    assert response.status_code == 403
    assert not sheets.appends


def test_a_revoked_phone_is_refused(client, sheets):
    business()
    assert send(client, payment(), headers=phone(status="revoked")).status_code == 401


def test_the_sender_cannot_choose_the_sheet_or_the_account(client, sheets):
    business()
    response = client.post("/webhooks/inbound", headers=SECRET, json={
        "business_id": "biz_123", "spreadsheet_id": "sheet_override", "user_id": "google_other",
        "sheet_name": "Elsewhere", "payload": payment()})
    assert response.status_code == 200
    assert sheets.users == {("sheet_abc", "google_owner123")}


def test_phones_stay_linked_when_the_server_restarts(client, sheets):
    business()
    headers = phone()
    from pentava_finances import device_tokens
    import importlib
    importlib.reload(device_tokens)
    assert send(client, payment(), headers=headers).status_code == 200


def test_sending_again_adds_nothing(client, sheets):
    business()
    headers = phone()
    first = send(client, payment("AAA1"), payment("AAA2"), payment("AAA1"), headers=headers).json()
    assert (first["appended"], first["already_there"]) == (2, 1)
    again = send(client, payment("aaa1"), payment("AAA3"), headers=headers).json()
    assert (again["appended"], again["already_there"]) == (1, 1)
    assert [row[6] for row in sheets.tabs["Transactions"][1:]] == ["AAA1", "AAA2", "AAA3"]
    assert len(sheets.appends) == 2


def test_payments_without_a_code_are_all_kept(client, sheets):
    business()
    assert send(client, payment(""), payment(""), headers=phone()).json()["appended"] == 2


def test_the_websites_template_gets_each_value_in_its_column(client, sheets):
    sheets.tabs["Transactions"] = [list(TEMPLATE)]
    business()
    send(client, payment(transaction_cost=13), headers=phone())
    row = dict(zip(TEMPLATE, sheets.tabs["Transactions"][1]))
    assert row["Transaction Code"] == "UAA1BB2CC3"
    assert row["Amount"] == 245.0
    assert row["Date_Time"] == "2026-11-17"
    assert row["Recipient"] == "JANE"
    assert row["Transaction Cost"] == 13
    assert row["Transaction cost"] is None


def test_the_owners_choice_of_columns_is_kept(client, sheets):
    headers = ["", "When", "Notes", "Sum", "Code", "Amount"]
    sheets.tabs["Transactions"] = [headers]
    business(column_mapping={"date": 1, "amount": 3, "reference": 4, "customer": -1})
    assert send(client, payment(), headers=phone()).status_code == 200
    assert sheets.tabs["Transactions"][1] == [None, "2026-11-17", None, 245.0, "UAA1BB2CC3", None]


def test_a_chosen_column_that_moved_is_found_again():
    mapping = resolve_columns(TEMPLATE)
    moved = [*TEMPLATE[::-1]]
    found = resolve_columns(moved, mapping)
    assert {key: moved[index] for key, index in found.items()} == {
        key: TEMPLATE[index] for key, index in mapping.items()}


def test_an_empty_tab_gets_headings_first(client, sheets):
    sheets.tabs["Transactions"] = []
    business()
    send(client, payment(), headers=phone())
    assert sheets.tabs["Transactions"][0] == NEW_SHEET
    assert sheets.tabs["Transactions"][1][6] == "UAA1BB2CC3"


@pytest.mark.parametrize("headers", [["Name", "Colour"], ["Date", "Amount", "", "Reference"]])
def test_a_sheet_that_does_not_fit_is_left_alone(client, sheets, headers):
    sheets.tabs["Transactions"] = [headers]
    business()
    assert send(client, payment(), headers=phone()).status_code == 422
    assert not sheets.appends


def test_errors_clearly_without_a_sheet_or_business(client, sheets):
    body = {"business_id": "biz_123", "payload": payment()}
    assert client.post("/webhooks/inbound", json=body, headers=SECRET).status_code == 422
    business(spreadsheet_id=None)
    response = client.post("/webhooks/inbound", json=body, headers=SECRET)
    assert response.status_code == 422
    assert "spreadsheet_id" in response.json()["detail"]


def test_bulk_rejects_empty_or_oversized_event_lists(client, sheets):
    business()
    assert send(client, headers=phone()).status_code == 422
    assert send(client, *[{"amount": 1}] * 2001, headers=phone()).status_code == 422


# ── Reports read the same columns ────────────────────────────────────────────

def test_reports_follow_the_columns(sheets, monkeypatch):
    from pentava_finances import reports
    monkeypatch.setattr(reports, "get_sheet_values", sheets.get)
    sheets.tabs["Transactions"] = [
        TEMPLATE, ["A1", "Income", "sales", "JANE", "1,500", "KES", "", "", "", "2026-11-17", "dev"]]
    row, = reports.fetch_transactions("sheet_abc", "Transactions", "google_owner123")
    assert (row["amount"], row["type"], row["date"], row["description"]) == (1500.0, "income", "2026-11-17", "JANE")


# ── Invoices ─────────────────────────────────────────────────────────────────

INVOICES = ["Invoice Number", "Customer ID", "Issue Date", "Due Date", "Items", "Total Amount",
            "Amount Paid", "Balance Due", "Status", "Payment References"]
BOTH = ("invoices:read", "invoices:settle")


@pytest.fixture
def invoices(sheets):
    business()
    sheets.tabs["Customers"] = [["Customer ID", "Customer Name", "Phone Number"], ["CUS-1", "Jane Wanjiru", "0712345678"]]
    sheets.tabs["invoices"] = [
        INVOICES,
        ["INV-1", "CUS-1", "2026-11-01", "2026-11-30", '[{"description":"Cement","quantity":3}]', "4,500", 0, "4,500", "Unpaid", ""],
        ["INV-2", "CUS-1", "2026-11-01", "2026-11-30", "Sand", 900, 900, 0, "Paid", "OLD1"],
        ["INV-3", "CUS-9", "2026-11-01", "2026-11-30", "Nails", 200, 0, 200, "Cancelled", ""],
    ]
    return sheets.tabs["invoices"]


def settle(client, headers, number="INV-1", reference="PAY1", amount=450000):
    return client.post("/moneychat/invoices/payments", headers=headers, json={
        "invoice_number": number, "reference": reference, "amount_minor": amount})


def test_only_unpaid_invoices_are_listed(client, invoices):
    response = client.get("/moneychat/invoices/open", headers=phone(BOTH))
    assert response.json()["used_references"] == ["OLD1"]
    assert response.json()["items"] == [{
        "number": "INV-1", "customer": "Jane Wanjiru", "phone": "0712345678", "items": "Cement",
        "currency": "KES", "total_minor": 450000, "balance_minor": 450000,
        "issued": "2026-11-01", "due": "2026-11-30"}]


def test_a_sheet_without_an_invoices_tab_owes_nothing(client, invoices, sheets, monkeypatch):
    def get(spreadsheet_id, sheet_range, user_id, *, formulas=False):
        if "invoices" in sheet_range and "invoices" not in sheets.tabs:
            raise HttpError(httplib2.Response({"status": 400}), b"Unable to parse range")
        return sheets.get(spreadsheet_id, sheet_range, user_id, formulas=formulas)

    monkeypatch.setattr(google_sheets, "get_sheet_values", get)
    monkeypatch.setattr(google_sheets, "get_spreadsheet", lambda *_: {
        "sheets": [{"properties": {"title": title}} for title in sheets.tabs]})
    del sheets.tabs["invoices"]
    response = client.get("/moneychat/invoices/open", headers=phone(BOTH))
    assert response.json() == {"items": [], "used_references": []}
    # A tab that is there and still cannot be read is not the same thing.
    sheets.tabs["Invoices"] = []
    monkeypatch.setattr(google_sheets, "get_sheet_values", lambda *_, **__: (_ for _ in ()).throw(
        HttpError(httplib2.Response({"status": 400}), b"")))
    assert client.get("/moneychat/invoices/open", headers=phone(BOTH)).status_code == 422


def test_a_phone_linked_before_invoices_must_ask_again(client, invoices):
    assert client.get("/moneychat/invoices/open", headers=phone()).status_code == 403
    assert client.get("/moneychat/invoices/open").status_code == 401
    assert settle(client, phone(("invoices:read",))).status_code == 403


def test_a_payment_settles_an_invoice_once(client, invoices):
    headers = phone(BOTH)
    assert settle(client, headers, amount=200000).json() == {"status": "partially_paid", "balance_minor": 250000}
    assert settle(client, headers, amount=200000).json() == {"status": "already_recorded", "balance_minor": 250000}
    assert settle(client, headers, reference="PAY2", amount=250000).json()["status"] == "paid"
    assert invoices[1][6:] == [4500.0, 0.0, "Paid", "PAY1, PAY2"]


def test_a_payment_that_does_not_fit_changes_nothing(client, invoices):
    headers = phone(BOTH)
    before = [list(row) for row in invoices]
    assert settle(client, headers, amount=450001).status_code == 409
    assert settle(client, headers, reference="OLD1").status_code == 409
    assert settle(client, headers, number="INV-3", amount=100).status_code == 409
    assert settle(client, headers, number="INV-9").status_code == 404
    assert invoices == before


def test_the_owners_formulas_are_left_alone(client, invoices, sheets, monkeypatch):
    def get(spreadsheet_id, sheet_range, user_id, *, formulas=False):
        found = sheets.get(spreadsheet_id, sheet_range, user_id)
        if formulas:
            found["values"][0][7] = "=F2-G2"
        return found
    monkeypatch.setattr(google_sheets, "get_sheet_values", get)
    assert settle(client, phone(BOTH)).status_code == 200
    assert invoices[1][7] == "4,500"
    assert invoices[1][8] == "Paid"


def test_a_new_sheet_forgets_the_old_columns(client, monkeypatch):
    from pentava_finances.identity import User, require_user
    business(column_mapping={"date": 3}, record_tabs={"invoices": "Bills"})
    app.dependency_overrides[require_user] = lambda: User(id="google_owner123")
    try:
        path = "/businesses/biz_123"
        assert client.patch(path, json={"name": "Amani"}).json()["column_mapping"] == {"date": 3}
        assert client.patch(path, json={"column_mapping": {"nonsense": 1}}).status_code == 422
        changed = client.patch(path, json={"spreadsheet_id": "sheet_new"}).json()
        assert "column_mapping" not in changed and "record_tabs" not in changed
    finally:
        app.dependency_overrides.clear()


# ── What the app may read ────────────────────────────────────────────────────

def test_the_app_reads_customers_invoices_transactions_and_totals(client, invoices, sheets, monkeypatch):
    monkeypatch.setattr(google_sheets, "get_spreadsheet", lambda *_: {
        "sheets": [{"properties": {"title": title}} for title in sheets.tabs]})
    sheets.tabs["Transactions"] = [
        ["Date", "Amount", "Currency", "Type", "Category", "Description", "Reference", "Customer ID"],
        ["2026-11-02", "1,500", "KES", "income", "sales", "JANE", "A1", "CUS-1"],
        ["2026-11-03", "200", "KES", "expense", "fuel", "SHELL", "A2", ""],
    ]
    sheets.tabs["Customers"].append(["CUS-1", "", ""])
    headers = phone(("records:read",))

    customer, = client.get("/moneychat/data/customers", headers=headers).json()["items"]
    assert customer["name"] == "Jane Wanjiru"
    assert customer["totals"] == [{"currency": "KES", "money_in_minor": 150000, "money_out_minor": 0,
                                   "invoiced_minor": 540000, "paid_minor": 90000, "owed_minor": 450000}]
    listed = client.get("/moneychat/data/invoices", headers=headers).json()["items"]
    assert [item["number"] for item in listed] == ["INV-1", "INV-2", "INV-3"]
    page = client.get("/moneychat/data/transactions?limit=1", headers=headers).json()
    assert (page["total"], page["next_offset"], page["items"][0]["reference"]) == (2, 1, "A2")
    mine = client.get("/moneychat/data/transactions?customer_id=CUS-1", headers=headers).json()
    assert [item["reference"] for item in mine["items"]] == ["A1"]
    totals = client.get("/moneychat/data/summary?period=all", headers=headers).json()
    assert (totals["money_in_minor"], totals["money_out_minor"], totals["net_minor"]) == (150000, 20000, 130000)
    assert totals["invoices_owed"][0]["owed_minor"] == 450000


def test_reading_needs_its_own_permission(client, invoices):
    for path in ("customers", "invoices", "transactions", "summary"):
        assert client.get(f"/moneychat/data/{path}", headers=phone(BOTH)).status_code == 403
        assert client.get(f"/moneychat/data/{path}").status_code == 401
