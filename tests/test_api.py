"""API tests: trials, date corrections, confirmation and idempotency."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def make_lot(client, code, bond_type, lots, earliest):
    response = client.post(
        "/bond-lots",
        json={
            "code": code,
            "bond_type": bond_type,
            "lots": lots,
            "earliest_delivery_date": earliest,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def make_batch(client, code, delivery_date, required_lots, costs):
    response = client.post(
        "/delivery-batches",
        json={
            "code": code,
            "delivery_date": delivery_date,
            "required_lots": required_lots,
            "costs_cents_per_lot": costs,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def seed(client):
    make_lot(client, "L-CHEAP", "T2103", 5, "2026-02-01")
    make_lot(client, "L-DEAR", "T2105", 5, "2026-02-01")
    make_batch(client, "B-FIRST", "2026-03-15", 5, {"T2103": 100, "T2105": 900})
    make_batch(client, "B-SECOND", "2026-03-20", 5, {"T2103": 100, "T2105": 900})


def test_trial_lists_allocations_and_shortfall(client):
    seed(client)
    response = client.post("/trials")
    assert response.status_code == 201
    body = response.json()
    assert [b["batch_code"] for b in body["batches"]] == ["B-FIRST", "B-SECOND"]
    assert body["batches"][0]["allocated_lots"] == 5
    assert body["batches"][1]["allocated_lots"] == 5
    assert body["totals"]["total_cost_cents"] == 5000
    first = body["batches"][0]["allocations"]
    assert first[0]["bond_lot_code"] == "L-CHEAP"
    assert body["trial_id"]

    stored = client.get(f"/trials/{body['trial_id']}")
    assert stored.status_code == 200
    assert stored.json() == body


def test_trial_reports_shortfall_and_skips_issued_batches(client):
    seed(client)
    make_lot(client, "L-LATE", "T2103", 5, "2026-12-01")
    # L-LATE cannot serve either batch yet; supply is the two 5-lot lots.
    trial = client.post("/trials").json()
    assert trial["totals"]["allocated_lots"] == 10
    assert trial["totals"]["shortfall_lots"] == 0

    confirm = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 5}],
        },
    )
    assert confirm.status_code == 201, confirm.text

    trial_after = client.post("/trials").json()
    assert [b["batch_code"] for b in trial_after["batches"]] == ["B-SECOND"]
    assert trial_after["batches"][0]["allocated_lots"] == 5

    # Trying to schedule an issued batch explicitly is rejected.
    rejected = client.post("/trials", params={"batch_codes": ["B-FIRST"]})
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "batch_not_pending"


def test_trial_reports_shortfall_when_supply_is_insufficient(client):
    make_lot(client, "ONLY", "T2103", 2, "2026-01-01")
    make_batch(client, "B1", "2026-03-01", 5, {"T2103": 100})
    make_batch(client, "B2", "2026-03-02", 5, {"T2103": 100})
    body = client.post("/trials").json()
    assert [b["allocated_lots"] for b in body["batches"]] == [2, 0]
    assert [b["shortfall_lots"] for b in body["batches"]] == [3, 5]
    assert body["totals"]["shortfall_lots"] == 8


def test_correcting_earliest_delivery_date_unlocks_allocation(client):
    make_lot(client, "L1", "T2103", 5, "2026-06-01")
    make_batch(client, "B1", "2026-03-01", 5, {"T2103": 100})
    before = client.post("/trials").json()
    assert before["batches"][0]["allocated_lots"] == 0
    assert before["batches"][0]["shortfall_lots"] == 5

    patched = client.patch(
        "/bond-lots/L1/earliest-delivery-date",
        json={"earliest_delivery_date": "2026-01-01"},
    )
    assert patched.status_code == 200
    assert patched.json()["earliest_delivery_date"] == "2026-01-01"
    assert patched.json()["remaining_lots"] == 5

    after = client.post("/trials").json()
    assert after["batches"][0]["allocated_lots"] == 5
    assert after["batches"][0]["shortfall_lots"] == 0


def test_patch_unknown_lot_returns_404(client):
    response = client.patch(
        "/bond-lots/NOPE/earliest-delivery-date",
        json={"earliest_delivery_date": "2026-01-01"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_bond_lot"


def test_confirm_posts_issuance_and_excludes_issued_lots(client):
    seed(client)
    response = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 5}],
            "request_id": "confirm-1",
        },
    )
    assert response.status_code == 201, response.text
    receipt = response.json()
    assert receipt["batch_code"] == "B-FIRST"
    assert receipt["allocated_lots"] == 5
    assert receipt["shortfall_lots"] == 0
    assert receipt["total_cost_cents"] == 500
    assert receipt["issuance_id"]

    lots = {lot["code"]: lot for lot in client.get("/bond-lots").json()}
    assert lots["L-CHEAP"]["issued_lots"] == 5
    assert lots["L-CHEAP"]["remaining_lots"] == 0

    batches = {b["code"]: b for b in client.get("/delivery-batches").json()}
    assert batches["B-FIRST"]["status"] == "issued"
    assert batches["B-SECOND"]["status"] == "pending"

    assert client.get(f"/issuances/{receipt['issuance_id']}").json() == receipt
    assert len(client.get("/issuances").json()) == 1


def test_resending_same_confirmation_returns_original_receipt(client):
    seed(client)
    payload = {
        "batch_code": "B-FIRST",
        "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 5}],
        "request_id": "confirm-1",
    }
    first = client.post("/issuances", json=payload)
    assert first.status_code == 201
    second = client.post("/issuances", json=payload)
    assert second.status_code == 200
    assert second.headers["X-Idempotent-Replay"] == "true"
    assert second.json() == first.json()

    # Same confirmation without the client request id is still the same body.
    third = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 5}],
        },
    )
    assert third.status_code == 200
    assert third.json() == first.json()

    lots = {lot["code"]: lot for lot in client.get("/bond-lots").json()}
    assert lots["L-CHEAP"]["issued_lots"] == 5
    assert len(client.get("/issuances").json()) == 1


def test_request_id_reused_for_different_body_is_rejected(client):
    seed(client)
    first = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 5}],
            "request_id": "same-id",
        },
    )
    assert first.status_code == 201
    clash = client.post(
        "/issuances",
        json={
            "batch_code": "B-SECOND",
            "allocations": [{"bond_lot_code": "L-DEAR", "lots": 5}],
            "request_id": "same-id",
        },
    )
    assert clash.status_code == 409
    assert clash.json()["error"]["code"] == "request_id_reused"


def test_issuing_an_already_issued_batch_with_new_allocation_is_rejected(client):
    seed(client)
    first = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 5}],
        },
    )
    assert first.status_code == 201
    second = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "L-DEAR", "lots": 5}],
        },
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "batch_already_issued"
    assert len(client.get("/issuances").json()) == 1


def test_confirmation_must_be_full(client):
    seed(client)
    response = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 4}],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "allocation_shortfall"
    assert client.get("/issuances").json() == []
    lots = {lot["code"]: lot for lot in client.get("/bond-lots").json()}
    assert lots["L-CHEAP"]["issued_lots"] == 0


def test_confirmation_requires_existing_lots_and_enough_quantity(client):
    seed(client)
    missing = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "GHOST", "lots": 5}],
        },
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "unknown_bond_lot"

    too_many = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 6}],
        },
    )
    assert too_many.status_code == 409
    assert too_many.json()["error"]["code"] == "insufficient_bond_lots"

    short = client.post(
        "/issuances",
        json={
            "batch_code": "B-FIRST",
            "allocations": [
                {"bond_lot_code": "L-CHEAP", "lots": 5},
                {"bond_lot_code": "L-DEAR", "lots": 1},
            ],
        },
    )
    assert short.status_code == 409
    assert short.json()["error"]["code"] == "exceeds_required_lots"


def test_confirmation_rejects_ineligible_bond_type_and_early_delivery(client):
    make_lot(client, "EARLY", "T2103", 5, "2026-01-01")
    make_lot(client, "LATE", "T2103", 5, "2026-09-01")
    make_lot(client, "OTHER", "T9999", 5, "2026-01-01")
    make_batch(client, "B1", "2026-03-01", 5, {"T2103": 100})

    early = client.post(
        "/issuances",
        json={"batch_code": "B1", "allocations": [{"bond_lot_code": "LATE", "lots": 5}]},
    )
    assert early.status_code == 409
    assert early.json()["error"]["code"] == "bond_not_deliverable_yet"

    wrong_type = client.post(
        "/issuances",
        json={"batch_code": "B1", "allocations": [{"bond_lot_code": "OTHER", "lots": 5}]},
    )
    assert wrong_type.status_code == 409
    assert wrong_type.json()["error"]["code"] == "ineligible_bond_type"

    assert client.get("/issuances").json() == []


def test_confirmation_outside_optimal_plan_leaves_ledger_unchanged(client):
    make_lot(client, "A", "T1", 5, "2026-01-01")
    make_lot(client, "B", "T2", 5, "2026-01-01")
    make_batch(client, "X", "2026-03-01", 5, {"T1": 10, "T2": 1000})
    make_batch(client, "Y", "2026-03-02", 5, {"T1": 10, "T2": 100})

    # X has to take the T1 lot; taking B (T2) forces the expensive type onto Y.
    rejected = client.post(
        "/issuances",
        json={"batch_code": "X", "allocations": [{"bond_lot_code": "B", "lots": 5}]},
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "no_optimal_plan_contains_allocation"
    assert rejected.json()["error"]["details"]["reason"] == "not_cost_optimal"
    assert client.get("/issuances").json() == []
    lots = {lot["code"]: lot for lot in client.get("/bond-lots").json()}
    assert lots["B"]["issued_lots"] == 0

    accepted = client.post(
        "/issuances",
        json={"batch_code": "X", "allocations": [{"bond_lot_code": "A", "lots": 5}]},
    )
    assert accepted.status_code == 201, accepted.text


def test_confirmation_with_any_optimal_tie_break_is_accepted(client):
    make_lot(client, "A", "T1", 5, "2026-01-01")
    make_lot(client, "B", "T2", 5, "2026-01-01")
    make_batch(client, "X", "2026-03-01", 5, {"T1": 10, "T2": 10})
    make_batch(client, "Y", "2026-03-02", 5, {"T1": 10, "T2": 10})
    response = client.post(
        "/issuances",
        json={"batch_code": "X", "allocations": [{"bond_lot_code": "B", "lots": 5}]},
    )
    assert response.status_code == 201, response.text


def test_confirmation_for_uncoverable_batch_is_rejected(client):
    make_lot(client, "A", "T1", 3, "2026-01-01")
    make_batch(client, "X", "2026-03-01", 5, {"T1": 10})
    response = client.post(
        "/issuances",
        json={"batch_code": "X", "allocations": [{"bond_lot_code": "A", "lots": 3}]},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "allocation_shortfall"


def test_trial_id_must_cover_the_batch(client):
    seed(client)
    trial = client.post("/trials", params={"batch_codes": ["B-FIRST"]}).json()
    response = client.post(
        "/issuances",
        json={
            "batch_code": "B-SECOND",
            "allocations": [{"bond_lot_code": "L-CHEAP", "lots": 5}],
            "trial_id": trial["trial_id"],
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "batch_not_in_trial"


def test_partial_lot_issuance_leaves_remaining_lots_for_later_batches(client):
    make_lot(client, "A", "T1", 5, "2026-01-01")
    make_batch(client, "X", "2026-03-01", 3, {"T1": 10})
    make_batch(client, "Y", "2026-03-02", 4, {"T1": 10})

    trial = client.post("/trials").json()
    assert [(b["batch_code"], b["allocated_lots"]) for b in trial["batches"]] == [
        ("X", 3),
        ("Y", 2),
    ]

    posted = client.post(
        "/issuances",
        json={"batch_code": "X", "allocations": [{"bond_lot_code": "A", "lots": 3}]},
    )
    assert posted.status_code == 201, posted.text

    lot = client.get("/bond-lots").json()[0]
    assert lot["issued_lots"] == 3
    assert lot["remaining_lots"] == 2

    second = client.post(
        "/issuances",
        json={"batch_code": "Y", "allocations": [{"bond_lot_code": "A", "lots": 4}]},
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "insufficient_bond_lots"

    second_ok = client.post(
        "/issuances",
        json={"batch_code": "Y", "allocations": [{"bond_lot_code": "A", "lots": 2}]},
    )
    assert second_ok.status_code == 409
    assert second_ok.json()["error"]["code"] == "allocation_shortfall"


def test_float_quantity_is_rejected(client):
    response = client.post(
        "/bond-lots",
        json={
            "code": "F",
            "bond_type": "T1",
            "lots": 1.5,
            "earliest_delivery_date": "2026-01-01",
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_request"
