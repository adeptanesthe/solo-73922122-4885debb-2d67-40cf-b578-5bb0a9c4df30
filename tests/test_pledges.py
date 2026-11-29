"""API tests for surplus-bond-lot pledges: booking, release and idempotency."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import db
from app.main import app


def make_lot(client, code, bond_type, lots, earliest="2026-02-01"):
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


def pledge(client, pledge_no, lot, lots):
    return client.post(
        "/pledges",
        json={"pledge_no": pledge_no, "bond_lot_code": lot, "lots": lots},
    )


def release(client, pledge_no):
    return client.post("/pledges/release", json={"pledge_no": pledge_no})


def lots_by_code(client):
    return {lot["code"]: lot for lot in client.get("/bond-lots").json()}


def test_successful_pledge_is_booked_and_hidden_from_trials(client):
    make_lot(client, "L1", "T1", 10)
    make_batch(client, "B1", "2026-03-01", 5, {"T1": 100})
    make_batch(client, "B2", "2026-03-02", 3, {"T1": 100})

    response = pledge(client, "P-1", "L1", 2)
    assert response.status_code == 201, response.text
    receipt = response.json()
    assert receipt["pledge_no"] == "P-1"
    assert receipt["bond_lot_code"] == "L1"
    assert receipt["lots"] == 2
    assert receipt["status"] == "active"
    # Booking snapshots the deliverable vector before and after the deduction;
    # both vectors stay equal when the pledge is safe.
    assert receipt["ledger_at_booking"]["before"] == [
        {
            "batch_code": "B1",
            "delivery_date": "2026-03-01",
            "required_lots": 5,
            "optimal_deliverable_lots": 5,
            "shortfall_lots": 0,
        },
        {
            "batch_code": "B2",
            "delivery_date": "2026-03-02",
            "required_lots": 3,
            "optimal_deliverable_lots": 3,
            "shortfall_lots": 0,
        },
    ]
    assert receipt["ledger_at_booking"]["after"] == receipt["ledger_at_booking"]["before"]

    lot = lots_by_code(client)["L1"]
    assert lot["pledged_lots"] == 2
    assert lot["remaining_lots"] == 10
    assert lot["available_lots"] == 8

    # Trials and issuance must deduct pledged lots: 8 usable lots now, so the
    # second batch only gets 3 of its required... 5+3=8 exactly, still full.
    trial = client.post("/trials").json()
    assert [b["allocated_lots"] for b in trial["batches"]] == [5, 3]

    # GET helpers expose the stored receipt with the current lifecycle state.
    stored = client.get("/pledges/P-1").json()
    assert stored["pledge_id"] == receipt["pledge_id"]
    assert stored["status"] == "active"
    assert stored["released_at"] is None
    assert [item["pledge_no"] for item in client.get("/pledges").json()] == ["P-1"]


def test_pledge_must_be_positive_integer_lots(client):
    make_lot(client, "L1", "T1", 10)
    for bad in (0, -1, 1.5):
        response = client.post(
            "/pledges",
            json={"pledge_no": "P-X", "bond_lot_code": "L1", "lots": bad},
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "invalid_request"


def test_pledge_validation_rejects_missing_extra_and_blank_fields(client):
    make_lot(client, "L1", "T1", 10)
    for body in (
        {},
        {"pledge_no": "P", "bond_lot_code": "L1", "lots": 1, "extra": 2},
        {"pledge_no": "   ", "bond_lot_code": "L1", "lots": 1},
    ):
        response = client.post("/pledges", json=body)
        assert response.status_code == 422, (body, response.text)
        # The error body must always be JSON-serialisable (regression guard for
        # pydantic value_error ctx objects).
        assert response.json()["error"]["code"] == "invalid_request"
    assert client.post("/pledges/release", json={}).status_code == 422


def test_resending_identical_pledge_returns_first_receipt(client):
    make_lot(client, "L1", "T1", 10)
    make_batch(client, "B1", "2026-03-01", 5, {"T1": 100})
    body = {"pledge_no": "P-1", "bond_lot_code": "L1", "lots": 2}

    first = client.post("/pledges", json=body)
    assert first.status_code == 201
    second = client.post("/pledges", json=body)
    assert second.status_code == 200
    assert second.headers["X-Idempotent-Replay"] == "true"
    assert second.json() == first.json()

    lot = lots_by_code(client)["L1"]
    assert lot["pledged_lots"] == 2
    assert len(client.get("/pledges").json()) == 1


def test_same_pledge_no_with_changed_content_is_rejected(client):
    make_lot(client, "L1", "T1", 10)
    make_lot(client, "L2", "T1", 10)
    make_batch(client, "B1", "2026-03-01", 5, {"T1": 100})

    first = pledge(client, "P-1", "L1", 1)
    assert first.status_code == 201

    changed_lot = pledge(client, "P-1", "L2", 1)
    assert changed_lot.status_code == 409
    assert changed_lot.json()["error"]["code"] == "pledge_no_reused"

    changed_qty = client.post(
        "/pledges",
        json={"pledge_no": "P-1", "bond_lot_code": "L1", "lots": 2},
    )
    assert changed_qty.status_code == 409
    assert changed_qty.json()["error"]["code"] == "pledge_no_reused"

    # The original pledge is untouched and nothing was double-booked.
    lot = lots_by_code(client)["L1"]
    assert lot["pledged_lots"] == 1
    assert lots_by_code(client)["L2"]["pledged_lots"] == 0
    assert len(client.get("/pledges").json()) == 1


def test_pledge_unknown_lot_returns_404(client):
    response = pledge(client, "P-1", "GHOST", 1)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_bond_lot"


def test_insufficient_surplus_points_out_the_lot_and_changes_nothing(client):
    make_lot(client, "L1", "T1", 5)
    make_batch(client, "B1", "2026-03-01", 2, {"T1": 100})

    response = pledge(client, "P-1", "L1", 6)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "insufficient_pledge_surplus"
    assert error["details"]["bond_lot_code"] == "L1"
    assert error["details"]["requested_lots"] == 6
    assert error["details"]["available_lots"] == 5
    assert lots_by_code(client)["L1"]["pledged_lots"] == 0
    assert client.get("/pledges").json() == []


def test_surplus_excludes_already_issued_and_pledged_lots(client):
    make_lot(client, "L1", "T1", 10)
    make_batch(client, "B1", "2026-03-01", 4, {"T1": 100})
    # Issue 4, then pledge 3 of the remaining 6.
    issued = client.post(
        "/issuances",
        json={"batch_code": "B1", "allocations": [{"bond_lot_code": "L1", "lots": 4}]},
    )
    assert issued.status_code == 201, issued.text
    assert pledge(client, "P-1", "L1", 3).status_code == 201

    lot = lots_by_code(client)["L1"]
    assert lot["issued_lots"] == 4
    assert lot["pledged_lots"] == 3
    assert lot["available_lots"] == 3

    # Only 3 unissued-unpledged lots remain: asking for 4 fails.
    rejected = pledge(client, "P-2", "L1", 4)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "insufficient_pledge_surplus"
    assert rejected.json()["error"]["details"]["available_lots"] == 3


def test_pledge_that_reduces_delivery_points_out_earliest_affected_batch(client):
    # One splittable lot of 6, two batches of 5: baseline vector is (5, 1).
    make_lot(client, "L1", "T1", 6)
    make_batch(client, "B-EARLY", "2026-03-01", 5, {"T1": 100})
    make_batch(client, "B-LATER", "2026-03-10", 5, {"T1": 100})

    # Pledging 2 leaves 4 lots: B-EARLY drops from 5 to 4 — it is the earliest
    # affected batch even though B-LATER also loses one lot.
    response = pledge(client, "P-1", "L1", 2)
    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "pledge_reduces_delivery"
    earliest = error["details"]["earliest_affected_batch"]
    assert earliest["batch_code"] == "B-EARLY"
    assert earliest["before_lots"] == 5
    assert earliest["after_lots"] == 4
    assert [b["optimal_deliverable_lots"] for b in error["details"]["before"]] == [5, 1]
    assert [b["optimal_deliverable_lots"] for b in error["details"]["after"]] == [4, 0]

    # Nothing was written.
    assert lots_by_code(client)["L1"]["pledged_lots"] == 0
    assert client.get("/pledges").json() == []
    # The ledger still plans the original vector.
    trial = client.post("/trials").json()
    assert [b["allocated_lots"] for b in trial["batches"]] == [5, 1]


def test_pledge_keeps_deliverable_quantities_even_when_mix_and_cost_change(client):
    # Two bond types with different costs.  The pledge takes lots of the cheap
    # type; every batch still gets its full quantity, just via a costlier mix.
    make_lot(client, "CHEAP", "T1", 5)
    make_lot(client, "DEAR", "T2", 6)
    make_batch(client, "B1", "2026-03-01", 5, {"T1": 10, "T2": 100})
    make_batch(client, "B2", "2026-03-02", 5, {"T1": 10, "T2": 100})

    # Baseline: the five cheap lots all go to B1; B2 uses five dear lots.
    before = client.post("/trials").json()
    assert before["totals"]["total_cost_cents"] == 550

    # Pledge 1 cheap lot.  B1 can still take 5 (4 cheap + 1 dear), B2 still 5
    # (the extra dear lot absorbs the swap).
    response = pledge(client, "P-1", "CHEAP", 1)
    assert response.status_code == 201, response.text

    after = client.post("/trials").json()
    assert [b["allocated_lots"] for b in after["batches"]] == [5, 5]
    # Allocation detail and cost are allowed to change.
    assert after["totals"]["total_cost_cents"] != before["totals"]["total_cost_cents"]


def test_issuance_cannot_use_pledged_lots(client):
    make_lot(client, "L1", "T1", 10)
    make_lot(client, "L2", "T1", 10)
    make_batch(client, "B1", "2026-03-01", 5, {"T1": 100})
    make_batch(client, "B2", "2026-03-02", 5, {"T1": 100})
    # Pledging 5 of L1 is safe thanks to L2's spare capacity.
    assert pledge(client, "P-1", "L1", 5).status_code == 201

    # B1 is fully covered; it may consume the five unpledged lots on L1.
    posted = client.post(
        "/issuances",
        json={"batch_code": "B1", "allocations": [{"bond_lot_code": "L1", "lots": 5}]},
    )
    assert posted.status_code == 201, posted.text
    lot = lots_by_code(client)["L1"]
    assert lot["issued_lots"] == 5
    assert lot["pledged_lots"] == 5
    assert lot["available_lots"] == 0

    # Trying to deliver B2 out of L1 touches pledged lots and is rejected;
    # L2 alone can still cover B2, so the ledger itself is not in shortfall.
    rejected = client.post(
        "/issuances",
        json={"batch_code": "B2", "allocations": [{"bond_lot_code": "L1", "lots": 5}]},
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "insufficient_bond_lots"
    assert client.get("/issuances").json().__len__() == 1


def test_release_returns_lots_and_is_idempotent(client):
    make_lot(client, "L1", "T1", 15)
    make_batch(client, "B1", "2026-03-01", 5, {"T1": 100})
    make_batch(client, "B2", "2026-03-02", 5, {"T1": 100})
    # 10 lots must stay usable for the two batches, so at most 5 can be pledged.
    assert pledge(client, "P-1", "L1", 5).status_code == 201
    assert lots_by_code(client)["L1"]["available_lots"] == 10

    first = release(client, "P-1")
    assert first.status_code == 201, first.text
    receipt = first.json()
    assert receipt["pledge_no"] == "P-1"
    assert receipt["released_lots"] == 5
    assert receipt["status"] == "released"

    lot = lots_by_code(client)["L1"]
    assert lot["pledged_lots"] == 0
    assert lot["available_lots"] == 15

    # Re-sending the release frees nothing a second time.
    second = release(client, "P-1")
    assert second.status_code == 200
    assert second.headers["X-Idempotent-Replay"] == "true"
    assert second.json() == receipt
    assert lots_by_code(client)["L1"]["pledged_lots"] == 0

    stored = client.get("/pledges/P-1").json()
    assert stored["status"] == "released"


def test_release_of_unknown_pledge_returns_404(client):
    response = release(client, "NOPE")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_pledge"


def test_released_lots_participate_in_trials_again_and_can_be_repledged(client):
    make_lot(client, "L1", "T1", 11)
    make_batch(client, "B1", "2026-03-01", 5, {"T1": 100})
    make_batch(client, "B2", "2026-03-02", 5, {"T1": 100})

    assert pledge(client, "P-1", "L1", 1).status_code == 201
    assert release(client, "P-1").status_code == 201

    trial = client.post("/trials").json()
    assert [b["allocated_lots"] for b in trial["batches"]] == [5, 5]

    again = pledge(client, "P-2", "L1", 1)
    assert again.status_code == 201
    assert lots_by_code(client)["L1"]["pledged_lots"] == 1


def test_interleaved_pledge_issuance_reschedule_and_release(client):
    # Issuance (发券) and date corrections (改期) must keep booking while a
    # pledge trial is conceptually in flight, and the pledge guard always
    # re-evaluates against the current ledger.
    make_lot(client, "L1", "T1", 13)
    make_lot(client, "L2", "T1", 4, earliest="2026-09-01")
    make_batch(client, "B1", "2026-03-01", 5, {"T1": 100})
    make_batch(client, "B2", "2026-03-02", 5, {"T1": 100})

    # Initially L2 is too late: 13 usable lots, vector (5, 5).
    assert [b["allocated_lots"] for b in client.post("/trials").json()["batches"]] == [5, 5]

    # A pledge of 2 keeps (5, 5) intact (11 usable lots still cover both).
    assert pledge(client, "P-1", "L1", 2).status_code == 201

    # 发券: issue B1 against the currently available lots.
    issued = client.post(
        "/issuances",
        json={"batch_code": "B1", "allocations": [{"bond_lot_code": "L1", "lots": 5}]},
    )
    assert issued.status_code == 201, issued.text
    # L1: 13 total, 5 issued, 2 pledged -> 6 available.
    assert lots_by_code(client)["L1"]["available_lots"] == 6

    # 改期: bring L2 forward so it becomes deliverable for B2.
    patched = client.patch(
        "/bond-lots/L2/earliest-delivery-date",
        json={"earliest_delivery_date": "2026-01-01"},
    )
    assert patched.status_code == 200

    trial = client.post("/trials").json()
    assert trial["batches"][0]["batch_code"] == "B2"
    # B2 sees 6 free lots on L1 + 4 on L2; it is fully covered.
    assert trial["batches"][0]["allocated_lots"] == 5

    # Re-pledging against the *new* ledger is safe while spare capacity keeps
    # B2 at 5 lots; one more lot would cut B2 down to 4 and is rejected.
    assert pledge(client, "P-2", "L1", 5).status_code == 201
    rejected = pledge(client, "P-3", "L1", 1)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "pledge_reduces_delivery"
    assert (
        rejected.json()["error"]["details"]["earliest_affected_batch"]["batch_code"]
        == "B2"
    )

    # Releasing the original pledge restores two lots; P-2 stays on the books.
    assert release(client, "P-1").status_code == 201
    lot = lots_by_code(client)["L1"]
    assert lot["pledged_lots"] == 5
    assert lot["available_lots"] == 3


def test_pledged_state_survives_restart(tmp_path, monkeypatch):
    db_path = tmp_path / "ledger.db"
    monkeypatch.setenv("LEDGER_DB_PATH", str(db_path))

    with TestClient(app) as first_client:
        make_lot(first_client, "L1", "T1", 12)
        make_batch(first_client, "B1", "2026-03-01", 5, {"T1": 100})
        make_batch(first_client, "B2", "2026-03-02", 5, {"T1": 100})
        assert pledge(first_client, "P-1", "L1", 2).status_code == 201

    # Simulate a process restart: a brand-new client reopens the same SQLite
    # file and must keep allocating with the pledged lots deducted.
    with TestClient(app) as second_client:
        lot = lots_by_code(second_client)["L1"]
        assert lot["pledged_lots"] == 2
        assert lot["available_lots"] == 10

        stored = second_client.get("/pledges/P-1")
        assert stored.status_code == 200
        assert stored.json()["status"] == "active"

        # 10 usable lots still cover both batches fully: vector (5, 5).
        trial = second_client.post("/trials").json()
        assert [b["allocated_lots"] for b in trial["batches"]] == [5, 5]

        # Releasing after restart still works and frees the lots once.
        assert release(second_client, "P-1").status_code == 201
        assert lots_by_code(second_client)["L1"]["pledged_lots"] == 0
        assert release(second_client, "P-1").status_code == 200
        assert lots_by_code(second_client)["L1"]["pledged_lots"] == 0


def test_legacy_database_without_pledged_column_is_migrated(tmp_path, monkeypatch):
    import sqlite3

    db_path = tmp_path / "legacy.db"
    # Hand-build a database in the pre-pledge shape.
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE bond_lots (code TEXT PRIMARY KEY, bond_type TEXT NOT NULL, "
        "lots INTEGER NOT NULL, issued_lots INTEGER NOT NULL DEFAULT 0, "
        "earliest_delivery_date TEXT NOT NULL, created_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO bond_lots VALUES ('OLD', 'T1', 5, 0, '2026-01-01', 'now')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("LEDGER_DB_PATH", str(db_path))
    with TestClient(app) as client:
        lot = lots_by_code(client)["OLD"]
        assert lot["pledged_lots"] == 0
        assert lot["available_lots"] == 5
        response = pledge(client, "P-OLD", "OLD", 2)
        assert response.status_code == 201, response.text
        assert lots_by_code(client)["OLD"]["pledged_lots"] == 2
