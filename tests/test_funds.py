"""Synthetic end-to-end phone, journal and adapter checks. No external services."""

import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from ledger_inbox.adapters.ledgers import DirectoryLedgerSink
from ledger_inbox.adapters.recognizers import MockRecognizer, OpenAICompatibleRecognizer
from ledger_inbox.config import Settings
from ledger_inbox.domain import LedgerEntry
from ledger_inbox.funds import validate_trade
from ledger_inbox.security import new_api_key
from ledger_inbox.worker import Worker
from tests.helpers import image_bytes
from tests.test_api import make_client

TRADE = {
    "executed": True,
    "transaction_type": "investment",
    "currency": "CNY",
    "amount_minor": 12300,
    "account": "demo",
    "occurred_at": "2025-04-01T12:00:00+08:00",
    "trade": {
        "side": "buy",
        "instrument": "510500",
        "quantity": "100",
        "unit_price": "1.230",
        "fee_minor": 10,
        "execution_id": "demo-1",
    },
}
PAYMENT = {
    "transaction_type": "expense",
    "currency": "CNY",
    "amount_minor": 400,
    "category": "food",
    "merchant": "demo",
    "confidence": 0.99,
    "occurred_at": "2025-04-01T12:00:00+08:00",
}


@pytest.fixture
def setup(tmp_path):
    client, db, key, _ = make_client(tmp_path)
    client.headers["X-Ledger-Inbox-Key"] = key
    worker = Worker(
        db,
        MockRecognizer(),
        DirectoryLedgerSink(tmp_path / "sink"),
        Settings(data_dir=tmp_path),
    )
    return client, worker


def upload(client, worker, color="green", manual=False):
    response = client.post(
        "/v1/ingest/images",
        headers={"X-Manual-Review": str(manual)},
        files={"image": ("demo.png", image_bytes(color), "image/png")},
    )
    assert response.status_code == 202
    event_id = response.json()["event_id"]
    if not response.json()["duplicate"]:
        worker.run_once()
    return client.get("/v1/events/" + event_id).json()


def review(client, event, entry=TRADE, action="record_trade", **kwargs):
    return client.post(
        "/v1/events/" + event["id"] + "/review",
        json={"action": action, "expected_version": event["version"], "entry": entry},
        **kwargs,
    )


def test_phone_mixed_bookkeeping(setup, tmp_path):
    client, worker = setup
    assert client.get("/").status_code == 200
    assert client.get("/mobile.js").status_code == 200
    assert client.get("/mobile.css").status_code == 200
    event = upload(client, worker)
    assert review(client, event, TRADE, "approve").status_code == 422
    assert review(client, event).json()["status"] == "trade_recorded"
    assert worker.run_once() is None
    assert not (tmp_path / "sink").exists()
    assert upload(client, worker)["id"] == event["id"]
    assert review(client, event).status_code == 409
    event = upload(client, worker, "red")
    assert review(client, event, PAYMENT, "approve").json()["status"] == "recognized"
    assert client.get("/v1/funds").json()["totals"][0]["expense"] == "0.00"
    assert worker.run_once()["status"] == "completed"
    assert len(list((tmp_path / "sink").glob("*.json"))) == 1
    sale = {
        **TRADE,
        "amount_minor": 6150,
        "trade": {
            **TRADE["trade"],
            "quantity": "50",
            "side": "sell",
            "execution_id": "demo-2",
            "fee_minor": None,
        },
    }
    assert review(client, upload(client, worker, "blue"), sale).status_code == 200
    data = client.get("/v1/funds").json()
    assert data["totals"] == [
        {
            "currency": "CNY",
            "expense": "4.00",
            "refund": "0.00",
            "income": "0.00",
            "daily_net": "-4.00",
            "trade_cash": "-61.60",
            "unknown_fees": 1,
        }
    ]
    assert data["positions"] == [
        {"instrument": "510500", "account": "DEMO", "quantity": "50"}
    ]
    assert len(data["recent"]) == 3
    assert "demo-1" not in str(data)


def test_conflicting_ids_and_concurrent_duplicate(setup):
    client, worker = setup
    events = [upload(client, worker, color) for color in ("red", "yellow")]
    with ThreadPoolExecutor(2) as executor:
        responses = list(executor.map(lambda event: review(client, event), events))
    assert sorted(r.status_code for r in responses) == [200, 422]
    event = events[next(n for n, r in enumerate(responses) if r.status_code != 200)]
    corrected = {**TRADE, "trade": {**TRADE["trade"], "execution_id": "different"}}
    assert review(client, event, corrected).status_code == 422
    assert review(client, event, {**TRADE, "account": "different"}).status_code == 200
    assert len(client.get("/v1/funds").json()["positions"]) == 2


def test_tenant_isolation_and_auth(setup):
    client, worker = setup
    event = upload(client, worker)
    key = new_api_key()
    worker.database.create_tenant("two", key)
    other = {"X-Ledger-Inbox-Key": key}
    assert review(client, event, headers=other).status_code == 404
    assert review(client, event).status_code == 200
    assert client.get("/v1/funds", headers=other).json() == dict(
        totals=[], positions=[], recent=[]
    )
    client.headers.clear()
    assert client.get("/v1/funds").status_code == 401
    client.headers.update(other)
    assert review(client, upload(client, worker)).status_code == 200


@pytest.mark.parametrize(
    "changes",
    [
        {"currency": "USD"},
        {"executed": False},
        {"amount_minor": True},
        {"amount_minor": 1},
        {"account": ""},
        {"occurred_at": "2025-01-01T12:00:00Z"},
        {"quantity": "0.1"},
        {"quantity": "1e2"},
        {"fee_minor": True},
        {"side": "pending"},
        {"execution_id": ""},
        {"unit_price": "NaN"},
        {"instrument": "UNKNOWN"},
    ],
)
def test_invalid_trade_fields_rejected(changes):
    payload = {**TRADE, "trade": TRADE["trade"].copy()}
    for k, v in changes.items():
        (payload["trade"] if k in payload["trade"] else payload)[k] = v
    with pytest.raises(ValueError):
        validate_trade(payload)


def test_fractional_gold_and_zero_fee(setup):
    client, worker = setup
    gold = {
        **TRADE,
        "trade": {
            **TRADE["trade"],
            "instrument": "GOLD_G",
            "quantity": "0.250",
            "unit_price": "492",
            "fee_minor": 0,
        },
    }
    assert review(client, upload(client, worker), gold).status_code == 200
    data = client.get("/v1/funds").json()
    assert data["positions"][0]["quantity"] == "0.25"
    assert data["recent"][0]["fee"] == "0.00"
    assert data["totals"][0]["unknown_fees"] == 0


def test_adapter_recognizes_trade_and_manual_hold(monkeypatch, setup):
    client, worker = setup
    replies = iter(
        [{**TRADE, "category": None, "confidence": 1, "needs_review": False}, PAYMENT]
    )

    def post(url, **kwargs):
        schema = kwargs["json"]["response_format"]["json_schema"]["schema"]
        assert "trade" in schema["properties"]
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": json.dumps(next(replies))}}]},
        )

    monkeypatch.setattr(httpx, "post", post)
    worker.recognizer = OpenAICompatibleRecognizer(worker.settings)
    event = upload(client, worker)
    assert event["status"] == "needs_review"
    assert event["recognition"]["entry"]["trade"] == TRADE["trade"]
    assert review(client, event).status_code == 200
    assert upload(client, worker, "red", True)["status"] == "needs_review"


@pytest.mark.parametrize(
    "shadow_fields",
    [{"note": "理财申购"}, {"merchant": "证券"}, {"account": "积存金"}],
)
def test_investment_clue_only_in_shadow_stops_payment(
    setup, tmp_path, monkeypatch, shadow_fields
):
    client, worker = setup
    worker.recognizer = OpenAICompatibleRecognizer(
        Settings(data_dir=tmp_path, shadow_model="verifier")
    )
    replies = iter(
        [PAYMENT, {**PAYMENT, **shadow_fields}, PAYMENT, {**PAYMENT, "note": "lunch"}]
    )

    def extract(context, model):
        payload = next(replies)
        return LedgerEntry.from_dict(payload), json.dumps(payload)

    monkeypatch.setattr(worker.recognizer, "_extract", extract)
    event = upload(client, worker)
    assert event["status"] == "needs_review"
    assert "investment_check" in event["recognition"]["entry"]["review_reasons"]
    assert "delivery" not in event
    assert worker.run_once() is None
    assert not (tmp_path / "sink").exists()
    assert upload(client, worker, "red")["status"] == "completed"


def test_wealth_misclassified_as_spending_is_held(setup):
    client, worker = setup
    worker.recognizer.recognize = lambda _: LedgerEntry.from_dict(
        {**PAYMENT, "merchant": "理财申购"}
    )
    assert upload(client, worker)["status"] == "needs_review"
    assert worker.run_once() is None


def test_currencies_transfers_and_ambiguous_writes(setup):
    client, worker = setup
    for n, (kind, code) in enumerate(
        [("expense", "JPY"), ("income", "USD"), ("transfer", "USD"), ("refund", "JPY")]
    ):
        worker.recognizer.recognize = lambda _, kind=kind, code=code: (
            LedgerEntry.from_dict(
                {**PAYMENT, "currency": code, "transaction_type": kind}
            )
        )
        assert upload(client, worker, (n, 100, 100))["status"] == "completed"
    worker.ledger_sink.deliver = lambda *args, **kwargs: None
    assert upload(client, worker, "yellow")["status"] == "delivery_unknown"
    assert worker.run_once() is None
    data = client.get("/v1/funds").json()
    assert len(data["recent"]) == 4
    assert [(r["currency"], r["daily_net"]) for r in data["totals"]] == [
        ("JPY", "0"),
        ("USD", "4.00"),
    ]


def test_month_export_is_scoped_exact_and_safe_for_spreadsheets(setup):
    client, worker = setup
    payment = {**PAYMENT, "occurred_at": "2025-02-28T18:30:00Z", "merchant": "  =1+1"}
    assert review(client, upload(client, worker), payment, "approve").status_code == 200
    worker.run_once()
    assert review(client, upload(client, worker, "red")).status_code == 200
    assert client.get("/v1/funds?month=2025-02").json()["recent"] == []
    assert client.get("/v1/funds?month=2025-14").status_code == 422
    data = client.get("/v1/funds.csv?month=2025-03").content.decode("utf-8-sig")
    assert "'=1+1" in data and "510500" not in data
    assert "510500" in client.get("/v1/funds.csv").text
    client.headers.clear()
    assert client.get("/v1/funds.csv").status_code == 401


def test_recheck_original_before_confirming(setup):
    from pathlib import Path

    client, worker = setup
    event = upload(client, worker)
    Path(worker.database.get_event(event["id"])["image_path"]).write_bytes(
        image_bytes("yellow")
    )
    assert review(client, event).status_code == 409
    assert client.get("/v1/funds").json()["recent"] == []
