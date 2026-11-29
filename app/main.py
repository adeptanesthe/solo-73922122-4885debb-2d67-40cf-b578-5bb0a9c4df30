"""FastAPI entry point for the offline bond-delivery allocation ledger."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import db, service
from .models import (
    BondLotCreate,
    BondLotEarliestDateUpdate,
    ConfirmationRequest,
    DeliveryBatchCreate,
    PledgeRegistrationRequest,
    PledgeReleaseRequest,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="Treasury Futures Bond Delivery Ledger",
    version="1.1.0",
    description=(
        "Offline API for allocating splittable bond lots to treasury-futures "
        "delivery batches. All money is integer cents; no floating point."
    ),
    lifespan=lifespan,
)


@app.exception_handler(service.ApiError)
async def api_error_handler(_: Request, exc: service.ApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.body())


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    # Pydantic can place raw exception objects (e.g. a ValueError) inside the
    # ``ctx`` of an error; coerce them to strings so the body is JSON-safe.
    safe_errors = json.loads(
        json.dumps(exc.errors(), default=lambda obj: str(obj))
    )
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "invalid_request",
                "message": "the request body or parameters are invalid",
                "details": {"errors": safe_errors},
            }
        },
    )


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    with db.connection() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"status": "ok"}


@app.post("/bond-lots", status_code=201, tags=["bond lots"])
def create_bond_lot(payload: BondLotCreate) -> dict[str, Any]:
    with db.connection() as conn, db.write_transaction(conn):
        return service.create_lot(conn, payload.model_dump())


@app.get("/bond-lots", tags=["bond lots"])
def get_bond_lots() -> list[dict[str, Any]]:
    with db.connection() as conn:
        return service.list_lots(conn)


@app.patch("/bond-lots/{code}/earliest-delivery-date", tags=["bond lots"])
def correct_bond_lot_earliest_date(
    code: str, payload: BondLotEarliestDateUpdate
) -> dict[str, Any]:
    with db.connection() as conn, db.write_transaction(conn):
        return service.update_lot_earliest_date(
            conn, code, payload.earliest_delivery_date
        )


@app.post("/delivery-batches", status_code=201, tags=["delivery batches"])
def create_delivery_batch(payload: DeliveryBatchCreate) -> dict[str, Any]:
    with db.connection() as conn, db.write_transaction(conn):
        return service.create_batch(conn, payload.model_dump())


@app.get("/delivery-batches", tags=["delivery batches"])
def get_delivery_batches() -> list[dict[str, Any]]:
    with db.connection() as conn:
        return service.list_batches(conn)


@app.post("/trials", status_code=201, tags=["trials"])
def create_trial(
    batch_codes: list[str] | None = Query(
        default=None,
        description=(
            "Optional pending batch codes to schedule. Omit to schedule every "
            "pending batch."
        ),
    ),
) -> dict[str, Any]:
    with db.connection() as conn, db.write_transaction(conn):
        return service.run_trial(conn, batch_codes)


@app.get("/trials/{trial_id}", tags=["trials"])
def read_trial(trial_id: str) -> dict[str, Any]:
    with db.connection() as conn:
        return service.get_trial(conn, trial_id)


@app.post("/issuances", status_code=201, tags=["issuances"])
def confirm_issuance(payload: ConfirmationRequest) -> dict[str, Any]:
    with db.connection() as conn, db.write_transaction(conn):
        receipt, replayed = service.confirm_issuance(conn, payload)
    response = JSONResponse(status_code=200 if replayed else 201, content=receipt)
    response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
    return response


@app.get("/issuances", tags=["issuances"])
def get_issuances() -> list[dict[str, Any]]:
    with db.connection() as conn:
        return service.list_issuances(conn)


@app.get("/issuances/{issuance_id}", tags=["issuances"])
def get_issuance(issuance_id: str) -> dict[str, Any]:
    with db.connection() as conn:
        return service.get_issuance(conn, issuance_id)


@app.post("/pledges", status_code=201, tags=["pledges"])
def register_pledge(payload: PledgeRegistrationRequest):
    with db.connection() as conn, db.write_transaction(conn):
        receipt, replayed = service.register_pledge(conn, payload)
    response = JSONResponse(status_code=200 if replayed else 201, content=receipt)
    response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
    return response


@app.post("/pledges/release", status_code=201, tags=["pledges"])
def release_pledge(payload: PledgeReleaseRequest):
    with db.connection() as conn, db.write_transaction(conn):
        receipt, replayed = service.release_pledge(conn, payload)
    response = JSONResponse(status_code=200 if replayed else 201, content=receipt)
    response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
    return response


@app.get("/pledges", tags=["pledges"])
def list_pledges() -> list[dict[str, Any]]:
    with db.connection() as conn:
        return service.list_pledges(conn)


@app.get("/pledges/{pledge_no}", tags=["pledges"])
def get_pledge(pledge_no: str) -> dict[str, Any]:
    with db.connection() as conn:
        return service.get_pledge(conn, pledge_no)
