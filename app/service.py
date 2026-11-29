"""Application services: ledger reads/writes, trials and issuance posting."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from datetime import date, datetime, timezone
from typing import Any, Iterable

from . import optimizer
from .models import ConfirmationRequest


class ApiError(Exception):
    """A domain error that is rendered as a structured JSON response."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}

    def body(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            }
        }


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_id() -> str:
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Ledger reads
# ---------------------------------------------------------------------------


def _lot_row(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM bond_lots WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise ApiError(404, "unknown_bond_lot", f"bond lot {code!r} does not exist", {"bond_lot_code": code})
    return row


def _batch_row(conn: sqlite3.Connection, code: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM delivery_batches WHERE code = ?", (code,)
    ).fetchone()
    if row is None:
        raise ApiError(
            404,
            "unknown_delivery_batch",
            f"delivery batch {code!r} does not exist",
            {"batch_code": code},
        )
    return row


def _batch_costs(conn: sqlite3.Connection, code: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT bond_type, cost_cents_per_lot FROM batch_costs "
        "WHERE batch_code = ? ORDER BY bond_type",
        (code,),
    ).fetchall()
    return {row["bond_type"]: row["cost_cents_per_lot"] for row in rows}


def lot_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "code": row["code"],
        "bond_type": row["bond_type"],
        "lots": row["lots"],
        "issued_lots": row["issued_lots"],
        "remaining_lots": row["lots"] - row["issued_lots"],
        "earliest_delivery_date": row["earliest_delivery_date"],
        "created_at": row["created_at"],
    }


def batch_payload(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    return {
        "code": row["code"],
        "delivery_date": row["delivery_date"],
        "required_lots": row["required_lots"],
        "status": row["status"],
        "costs_cents_per_lot": _batch_costs(conn, row["code"]),
        "created_at": row["created_at"],
        "issued_at": row["issued_at"],
    }


def list_lots(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM bond_lots ORDER BY code").fetchall()
    return [lot_payload(row) for row in rows]


def list_batches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM delivery_batches ORDER BY delivery_date, code"
    ).fetchall()
    return [batch_payload(conn, row) for row in rows]


# ---------------------------------------------------------------------------
# Ledger writes
# ---------------------------------------------------------------------------


def create_lot(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    existing = conn.execute(
        "SELECT 1 FROM bond_lots WHERE code = ?", (payload["code"],)
    ).fetchone()
    if existing is not None:
        raise ApiError(
            409,
            "duplicate_bond_lot",
            f"bond lot {payload['code']!r} already exists",
            {"bond_lot_code": payload["code"]},
        )
    conn.execute(
        "INSERT INTO bond_lots "
        "(code, bond_type, lots, issued_lots, earliest_delivery_date, created_at) "
        "VALUES (?, ?, ?, 0, ?, ?)",
        (
            payload["code"],
            payload["bond_type"],
            payload["lots"],
            payload["earliest_delivery_date"].isoformat(),
            utc_now(),
        ),
    )
    return lot_payload(_lot_row(conn, payload["code"]))


def create_batch(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    code = payload["code"]
    existing = conn.execute(
        "SELECT 1 FROM delivery_batches WHERE code = ?", (code,)
    ).fetchone()
    if existing is not None:
        raise ApiError(
            409,
            "duplicate_delivery_batch",
            f"delivery batch {code!r} already exists",
            {"batch_code": code},
        )
    conn.execute(
        "INSERT INTO delivery_batches "
        "(code, delivery_date, required_lots, status, created_at) "
        "VALUES (?, ?, ?, 'pending', ?)",
        (
            code,
            payload["delivery_date"].isoformat(),
            payload["required_lots"],
            utc_now(),
        ),
    )
    for bond_type, cost in payload["costs_cents_per_lot"].items():
        conn.execute(
            "INSERT INTO batch_costs (batch_code, bond_type, cost_cents_per_lot) "
            "VALUES (?, ?, ?)",
            (code, bond_type, cost),
        )
    return batch_payload(conn, _batch_row(conn, code))


def update_lot_earliest_date(
    conn: sqlite3.Connection, code: str, earliest: date
) -> dict[str, Any]:
    _lot_row(conn, code)
    conn.execute(
        "UPDATE bond_lots SET earliest_delivery_date = ? WHERE code = ?",
        (earliest.isoformat(), code),
    )
    return lot_payload(_lot_row(conn, code))


# ---------------------------------------------------------------------------
# Trials
# ---------------------------------------------------------------------------


def _pending_batch_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM delivery_batches WHERE status = 'pending' "
        "ORDER BY delivery_date, code"
    ).fetchall()


def _build_inputs(
    conn: sqlite3.Connection, batch_rows: Iterable[sqlite3.Row]
) -> tuple[list[optimizer.Lot], list[optimizer.Batch]]:
    lots = [
        optimizer.Lot(
            code=row["code"],
            bond_type=row["bond_type"],
            lots=row["lots"] - row["issued_lots"],
            earliest_delivery_date=date.fromisoformat(row["earliest_delivery_date"]),
        )
        for row in conn.execute("SELECT * FROM bond_lots ORDER BY code").fetchall()
    ]
    batches = [
        optimizer.Batch(
            code=row["code"],
            delivery_date=date.fromisoformat(row["delivery_date"]),
            required_lots=row["required_lots"],
            costs=_batch_costs(conn, row["code"]),
        )
        for row in batch_rows
    ]
    return lots, batches


def _result_payload(trial: optimizer.TrialResult) -> dict[str, Any]:
    return {
        "batches": [
            {
                "batch_code": plan.batch.code,
                "delivery_date": plan.batch.delivery_date.isoformat(),
                "required_lots": plan.batch.required_lots,
                "allocated_lots": plan.allocated_lots,
                "shortfall_lots": plan.shortfall_lots,
                "total_cost_cents": plan.total_cost_cents,
                "allocations": [line.as_dict() for line in plan.allocations],
            }
            for plan in trial.plans
        ],
        "totals": {
            "required_lots": trial.total_required_lots,
            "allocated_lots": trial.total_allocated_lots,
            "shortfall_lots": trial.total_shortfall_lots,
            "total_cost_cents": trial.total_cost_cents,
        },
    }


def run_trial(
    conn: sqlite3.Connection, batch_codes: list[str] | None = None
) -> dict[str, Any]:
    if batch_codes:
        wanted = list(dict.fromkeys(batch_codes))
        rows_by_code = {
            row["code"]: row for row in _pending_batch_rows(conn)
        }
        missing = [code for code in wanted if code not in rows_by_code]
        if missing:
            raise ApiError(
                409,
                "batch_not_pending",
                "trial only schedules pending delivery batches",
                {"batch_codes": missing},
            )
        batch_rows = sorted(
            (rows_by_code[code] for code in wanted),
            key=lambda row: (row["delivery_date"], row["code"]),
        )
    else:
        batch_rows = _pending_batch_rows(conn)

    lots, batches = _build_inputs(conn, batch_rows)
    result = optimizer.optimize(lots, batches)
    trial_id = _new_id()
    created_at = utc_now()
    payload = {
        "trial_id": trial_id,
        "created_at": created_at,
        "pending_batch_codes": [batch.code for batch in batches],
        **_result_payload(result),
    }
    conn.execute(
        "INSERT INTO trials (id, created_at, result_json) VALUES (?, ?, ?)",
        (trial_id, created_at, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )
    return payload


def get_trial(conn: sqlite3.Connection, trial_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM trials WHERE id = ?", (trial_id,)).fetchone()
    if row is None:
        raise ApiError(
            404, "unknown_trial", f"trial {trial_id!r} does not exist", {"trial_id": trial_id}
        )
    return json.loads(row["result_json"])


# ---------------------------------------------------------------------------
# Issuance confirmation
# ---------------------------------------------------------------------------


def _canonical_request(payload: ConfirmationRequest) -> dict[str, Any]:
    return {
        "batch_code": payload.batch_code,
        "allocations": [
            {"bond_lot_code": item.bond_lot_code, "lots": item.lots}
            for item in sorted(payload.allocations, key=lambda i: i.bond_lot_code)
        ],
    }


def _request_key(payload: ConfirmationRequest, canonical: dict[str, Any]) -> str:
    if payload.request_id:
        return "client:" + payload.request_id
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return "auto:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _body_key(canonical: dict[str, Any]) -> str:
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


_REASON_TO_CODE = {
    "unknown_or_empty_lot": "unknown_bond_lot",
    "insufficient_bond_lot": "insufficient_bond_lots",
    "ineligible_bond_type": "ineligible_bond_type",
    "bond_not_deliverable_yet": "bond_not_deliverable_yet",
    "exceeds_optimal_lots": "exceeds_optimal_lots",
    "no_optimal_completion": "no_optimal_plan_contains_allocation",
    "not_cost_optimal": "no_optimal_plan_contains_allocation",
}


def _receipt_payload(
    *,
    issuance_id: str,
    batch: sqlite3.Row,
    allocations: list[dict[str, Any]],
    total_cost_cents: int,
    trial_id: str | None,
    issued_at: str,
) -> dict[str, Any]:
    return {
        "issuance_id": issuance_id,
        "batch_code": batch["code"],
        "delivery_date": batch["delivery_date"],
        "required_lots": batch["required_lots"],
        "allocated_lots": sum(item["lots"] for item in allocations),
        "shortfall_lots": 0,
        "total_cost_cents": total_cost_cents,
        "allocations": allocations,
        "trial_id": trial_id,
        "issued_at": issued_at,
    }


def _load_replay(
    conn: sqlite3.Connection, request_key: str, canonical: dict[str, Any]
) -> dict[str, Any] | None:
    body_key = _body_key(canonical)
    row = conn.execute(
        "SELECT * FROM issuances WHERE request_key = ? OR body_key = ? "
        "ORDER BY CASE WHEN request_key = ? THEN 0 ELSE 1 END LIMIT 1",
        (request_key, body_key, request_key),
    ).fetchone()
    if row is None:
        return None
    if row["body_key"] != body_key:
        raise ApiError(
            409,
            "request_id_reused",
            "the request_id was already used for a different confirmation",
            {"issuance_id": row["id"]},
        )
    # Return the receipt exactly as it was stored, so a resend is byte-for-byte
    # the original receipt.
    return json.loads(row["response_json"])


def confirm_issuance(
    conn: sqlite3.Connection, payload: ConfirmationRequest
) -> tuple[dict[str, Any], bool]:
    """Validate and post one batch issuance.

    Returns ``(receipt, replayed)``.  Raises :class:`ApiError` without writing
    anything when validation fails.
    """

    canonical = _canonical_request(payload)
    request_key = _request_key(payload, canonical)

    replay = _load_replay(conn, request_key, canonical)
    if replay is not None:
        return replay, True

    batch_row = _batch_row(conn, payload.batch_code)
    if batch_row["status"] != "pending":
        raise ApiError(
            409,
            "batch_already_issued",
            "the delivery batch has already been issued",
            {
                "batch_code": payload.batch_code,
                "issued_at": batch_row["issued_at"],
            },
        )

    if payload.trial_id is not None:
        trial_row = conn.execute(
            "SELECT result_json FROM trials WHERE id = ?", (payload.trial_id,)
        ).fetchone()
        if trial_row is None:
            raise ApiError(
                404,
                "unknown_trial",
                f"trial {payload.trial_id!r} does not exist",
                {"trial_id": payload.trial_id},
            )
        trial_payload = json.loads(trial_row["result_json"])
        if payload.batch_code not in trial_payload.get("pending_batch_codes", []):
            raise ApiError(
                409,
                "batch_not_in_trial",
                "the delivery batch is not part of the referenced trial",
                {
                    "trial_id": payload.trial_id,
                    "batch_code": payload.batch_code,
                },
            )

    pending_rows = _pending_batch_rows(conn)
    lots, batches = _build_inputs(conn, pending_rows)
    batch_index = next(
        (index for index, batch in enumerate(batches) if batch.code == payload.batch_code),
        None,
    )
    if batch_index is None:
        raise ApiError(
            409,
            "batch_not_pending",
            "the delivery batch is not pending",
            {"batch_code": payload.batch_code},
        )

    lot_by_code = {lot.code: lot for lot in lots}
    submitted: dict[str, int] = {}
    submitted_total = 0
    submitted_cost = 0
    target = batches[batch_index]

    for item in payload.allocations:
        lot = lot_by_code.get(item.bond_lot_code)
        if lot is None:
            raise ApiError(
                404,
                "unknown_bond_lot",
                f"bond lot {item.bond_lot_code!r} does not exist",
                {"bond_lot_code": item.bond_lot_code},
            )
        if item.lots > lot.lots:
            raise ApiError(
                409,
                "insufficient_bond_lots",
                "the bond lot does not have enough unissued lots",
                {
                    "bond_lot_code": item.bond_lot_code,
                    "requested_lots": item.lots,
                    "remaining_lots": lot.lots,
                },
            )
        cost = target.costs.get(lot.bond_type)
        if cost is None:
            raise ApiError(
                409,
                "ineligible_bond_type",
                "the bond type is not eligible for this delivery batch",
                {
                    "bond_lot_code": item.bond_lot_code,
                    "bond_type": lot.bond_type,
                },
            )
        if lot.earliest_delivery_date > target.delivery_date:
            raise ApiError(
                409,
                "bond_not_deliverable_yet",
                "the bond lot cannot be delivered by the batch delivery date",
                {
                    "bond_lot_code": item.bond_lot_code,
                    "earliest_delivery_date": lot.earliest_delivery_date.isoformat(),
                    "delivery_date": target.delivery_date.isoformat(),
                },
            )
        submitted[item.bond_lot_code] = item.lots
        submitted_total += item.lots
        submitted_cost += item.lots * cost

    if submitted_total < target.required_lots:
        raise ApiError(
            409,
            "allocation_shortfall",
            "the confirmed allocation must cover the full required lots",
            {
                "required_lots": target.required_lots,
                "allocated_lots": submitted_total,
                "shortfall_lots": target.required_lots - submitted_total,
            },
        )
    if submitted_total > target.required_lots:
        raise ApiError(
            409,
            "exceeds_required_lots",
            "the confirmed allocation exceeds the required lots",
            {
                "required_lots": target.required_lots,
                "allocated_lots": submitted_total,
            },
        )

    trial = optimizer.optimize(lots, batches)
    plan = trial.plans[batch_index]
    if plan.allocated_lots < target.required_lots:
        raise ApiError(
            409,
            "batch_shortfall",
            "the pending ledger cannot cover this batch under an optimal plan",
            {
                "required_lots": target.required_lots,
                "allocated_lots": plan.allocated_lots,
                "shortfall_lots": plan.shortfall_lots,
            },
        )

    valid, reason, _ = optimizer.is_allocation_part_of_optimal(
        lots, batches, batch_index, submitted, base_trial=trial
    )
    if not valid:
        raise ApiError(
            409,
            _REASON_TO_CODE.get(reason, "no_optimal_plan_contains_allocation"),
            "the confirmed allocation is not part of at least one optimal plan; "
            "the ledger was left unchanged",
            {
                "reason": reason,
                "bond_lot_codes": sorted(submitted),
                "total_cost_cents": submitted_cost,
                "optimal_total_cost_cents": trial.total_cost_cents,
            },
        )

    issuance_id = _new_id()
    issued_at = utc_now()
    allocations = [
        {
            "bond_lot_code": item.bond_lot_code,
            "bond_type": lot_by_code[item.bond_lot_code].bond_type,
            "lots": item.lots,
            "cost_cents_per_lot": target.costs[lot_by_code[item.bond_lot_code].bond_type],
            "cost_cents": item.lots
            * target.costs[lot_by_code[item.bond_lot_code].bond_type],
        }
        for item in sorted(payload.allocations, key=lambda i: i.bond_lot_code)
    ]
    total_cost = sum(item["cost_cents"] for item in allocations)

    receipt = _receipt_payload(
        issuance_id=issuance_id,
        batch=batch_row,
        allocations=allocations,
        total_cost_cents=total_cost,
        trial_id=payload.trial_id,
        issued_at=issued_at,
    )
    # Store and return the exact same serialisation so a replay produces a
    # byte-for-byte identical response body.
    response_json = json.dumps(receipt, ensure_ascii=False, sort_keys=True)

    try:
        conn.execute(
            "INSERT INTO issuances "
            "(id, request_key, body_key, request_json, response_json, batch_code, "
            " trial_id, total_cost_cents, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                issuance_id,
                request_key,
                _body_key(canonical),
                json.dumps(canonical, sort_keys=True),
                response_json,
                payload.batch_code,
                payload.trial_id,
                total_cost,
                issued_at,
            ),
        )
    except sqlite3.IntegrityError:
        # Another writer committed between the replay check and the insert.
        # Re-check: an identical confirmation becomes a replay, anything else
        # is a real conflict.
        replay = _load_replay(conn, request_key, canonical)
        if replay is not None:
            return replay, True
        raise ApiError(
            409,
            "batch_already_issued",
            "the delivery batch has already been issued",
            {"batch_code": payload.batch_code},
        )
    for item in allocations:
        conn.execute(
            "INSERT INTO issuance_allocations "
            "(issuance_id, bond_lot_code, lots, cost_cents_per_lot, cost_cents) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                issuance_id,
                item["bond_lot_code"],
                item["lots"],
                item["cost_cents_per_lot"],
                item["cost_cents"],
            ),
        )
        conn.execute(
            "UPDATE bond_lots SET issued_lots = issued_lots + ? WHERE code = ?",
            (item["lots"], item["bond_lot_code"]),
        )
    conn.execute(
        "UPDATE delivery_batches SET status = 'issued', issued_at = ? WHERE code = ?",
        (issued_at, payload.batch_code),
    )
    # Return the canonical stored form, so the first response and a replay are
    # identical (including key order).
    return json.loads(response_json), False


def list_issuances(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM issuances ORDER BY created_at, id"
    ).fetchall()
    return [json.loads(row["response_json"]) for row in rows]


def get_issuance(conn: sqlite3.Connection, issuance_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM issuances WHERE id = ?", (issuance_id,)
    ).fetchone()
    if row is None:
        raise ApiError(
            404,
            "unknown_issuance",
            f"issuance {issuance_id!r} does not exist",
            {"issuance_id": issuance_id},
        )
    return json.loads(row["response_json"])
