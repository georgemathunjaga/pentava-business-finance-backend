import json
from datetime import date, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from pentava_finances import boost_assessment, business_boost
from pentava_finances.identity import User, database, require_user
from pentava_finances.main import app


ROOT = "/businesses/boost-test/business-boost"
OWNER = User("test-owner", name="Synthetic Owner")


@pytest.fixture
def client(monkeypatch):
    app.dependency_overrides[require_user] = lambda: OWNER
    monkeypatch.setattr(business_boost, "get_business", lambda key: {
        "id": key, "owner_id": OWNER.id, "currency": "KES", "spreadsheet_id": "linked",
        "sheet_name": "Owner's transactions",
    } if key == "boost-test" else {"id": key, "owner_id": "different-owner"})
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(require_user)


def test_catalog_and_eligibility_boundaries(client):
    response = client.get(ROOT + "/lenders")
    assert response.status_code == 200
    assert len(response.json()["lenders"]) == 5
    assert client.get("/businesses/other/business-boost/assessment").status_code == 404
    assert client.post("/businesses/other/business-boost/eligibility", json={"amount": 5000}).status_code == 404
    assert client.post(ROOT + "/eligibility", json={"amount": 0}).status_code == 422
    for amount, expected in ((4999, False), (5000, True), (199999, True), (200000, False)):
        result = client.post(ROOT + "/eligibility", json={"amount": amount, "established": 1}).json()
        assert result["preliminary"] is True
        assert result["results"]["4g-capital"] == [True, expected]
        assert result["results"]["kcb"] == [None]


def test_assessment_uses_linked_source_and_reconciles(client, monkeypatch):
    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2026, 11, 22, tzinfo=tz)

    def sheet(spreadsheet_id, sheet_range, owner):
        assert (spreadsheet_id, sheet_range, owner) == ("linked", "'Owner''s transactions'", OWNER.id)
        values = [["Date_Time", "Transaction type", "Category", "Amount", "Currency", "Provider", "Reference"]]
        for month in ("08", "09", "10"):
            values += [
                [f"2026-{month}-21", "Income", "mpesa_business", 125000, "KES", "", f"MP-{month}"],
                [f"2026-{month}-22", "Debit", "Stock", 92000, "KES", "KCB", f"KC-{month}"],
            ]
        values += [
            ["2026-10-30", "Debit", "Stock", 44, "USD", "KCB", "CURRENCY"],
            ["2026-10-31", "Credit", "internal transfer", 50000, "KES", "KCB", "INTERNAL"],
            ["2026-11-01", "Credit", "stock", 1000, "KES", "KCB", "OUTSIDE"],
        ]
        return {"values": values}

    monkeypatch.setattr(business_boost, "datetime", Clock)
    monkeypatch.setattr(boost_assessment, "get_sheet_values", sheet)
    response = client.get(ROOT + "/assessment")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    result = response.json()
    assert (result["start"], result["end"], result["status"]) == ("2026-08-01", "2026-10-31", "ready")
    assert result["provider_counts"] == {"M-PESA": 3, "KCB": 3}
    assert result["omitted_count"] == 2
    assert sum(row["amount"] for row in result["records"] if row["direction"] == "expense") == 276000
    assert result["categories"] == [{"category": "Stock", "amount": 276000}]
    assert [month["net"] for month in result["months"]] == [33000] * 3
    assert result["assumptions"]["payment_budget"] == 8250
    assert result["assumptions"]["terms"]["12"]["capacity"] == 91000


def test_incomplete_and_negative_cash_flow():
    rows = [
        {"date": f"2026-{month}-01", "amount": 100, "direction": "income"}
        for month in ("08", "09", "10")
    ]
    def evaluate():
        return boost_assessment.assessment(rows, source="test", currency="KES", today=date(2026, 11, 22))
    assert evaluate()["status"] == "insufficient_data"
    rows += [{**row, "amount": 200, "direction": "expense"} for row in rows]
    result = evaluate()
    assert result["status"] == "ready"
    assert result["assumptions"]["terms"]["12"]["capacity"] == 0


def test_custom_transaction_columns(client, monkeypatch):
    monkeypatch.setattr(boost_assessment, "get_sheet_values", lambda *args: {
        "values": [["When paid", "Charge", "In or out"], ["2026-10-01", 200, "debit"]],
    })
    assert client.get(ROOT + "/assessment").status_code == 422
    response = client.get(ROOT + "/assessment", params={
        "columns": json.dumps({"date": 0, "amount": 1, "direction": 2}),
    })
    assert response.status_code == 200
    assert client.get(ROOT + "/assessment", params={"columns": '{"spreadsheet_id":7}'}).status_code == 422


def test_moneychat_storage_is_scoped_to_owner_and_business(client, monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(business_boost, "get_business", lambda key: {
        "id": key, "owner_id": OWNER.id, "currency": "KES",
    })
    assert client.get(ROOT + "/assessment").json()["status"] == "unlinked"
    month = boost_assessment.month_start(datetime.now(boost_assessment.NAIROBI).date(), 1)
    with database() as db:
        for record_id, owner_id in (("visible", OWNER.id), ("wrong-business", OWNER.id), ("wrong-owner", "another-owner")):
            db.execute("INSERT INTO records VALUES (?,?,?,?,?)", (record_id, owner_id, "fixture", record_id, 1))

    def decrypt(record, owner):
        assert record["owner"] == owner.id == OWNER.id
        business = "boost-test" if record["id"] == "visible" else "different-business"
        return {"payload": {"business_id": business, "Date_Time": month.isoformat(), "Transaction type": "in",
                           "source": "mpesa", "amount_minor": 50050, "Transaction Code": record["id"]}}

    monkeypatch.setattr(boost_assessment, "_decrypt_record", decrypt)
    result = client.get(ROOT + "/assessment").json()
    assert result["source"] == "MoneyChat transaction storage"
    assert result["status"] == "insufficient_data"
    assert [(record["reference"], record["amount"]) for record in result["records"]] == [("visible", 500.50)]


def test_crb_consent_binding_and_provider_outcomes(client, monkeypatch):
    url = "https://sandbox.example.test"
    monkeypatch.setenv("SPIN_MOBILE_AUTH_URL", url + "/auth")
    monkeypatch.setenv("SPIN_MOBILE_METROPOL_SUMMARY_URL", url + "/summary")
    monkeypatch.setenv("SPIN_MOBILE_CONSUMER_KEY", "test-key")
    monkeypatch.setenv("SPIN_MOBILE_CONSUMER_SECRET", "test-secret")
    monkeypatch.setenv("SPIN_MOBILE_SUBJECT_HMAC_KEY", "synthetic-binding-key")
    national_id = "12345678"
    monkeypatch.setenv("SPIN_MOBILE_VERIFIED_SUBJECTS", json.dumps({OWNER.id:
        business_boost.subject_digest(OWNER.id, national_id)}))
    assert client.get(ROOT + "/lenders").json()["crb_available"] is True
    calls = []
    outcome = {"credit_score": 760, "identity_number": national_id}

    def provider(request):
        calls.append(request.url.path)
        if request.url.path == "/auth":
            return httpx.Response(200, json={"token": "test-token"})
        assert request.headers["Authorization"] == "Bearer test-token"
        body = json.loads(request.content)
        assert body["identity_number"] == national_id
        assert body["consent"] == "1"
        return httpx.Response(200, json={"code": "200.001", "data": outcome})

    original = httpx.AsyncClient
    monkeypatch.setattr(business_boost.httpx, "AsyncClient",
                        lambda **kwargs: original(transport=httpx.MockTransport(provider), **kwargs))
    assert client.post(ROOT + "/crb", json={"identity_number": national_id, "consent": False}).status_code == 422
    assert client.post(ROOT + "/crb", json={"identity_number": "99999999", "consent": True}).status_code == 403
    assert not calls
    response = client.post(ROOT + "/crb", json={"identity_number": national_id, "consent": True})
    assert response.json() == {"status": "score", "score": 760, "bureau": "Metropol"}
    assert national_id not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    outcome.clear()
    assert client.post(ROOT + "/crb", json={"identity_number": national_id, "consent": True}).json()["status"] == "no_score"
    outcome["has_error"] = True
    assert client.post(ROOT + "/crb", json={"identity_number": national_id, "consent": True}).status_code == 502
