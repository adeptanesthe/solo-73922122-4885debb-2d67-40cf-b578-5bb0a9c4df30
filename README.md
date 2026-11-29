# Treasury-futures bond delivery allocation ledger (offline API)

Offline FastAPI service that allocates **bond lots** to **treasury-futures
delivery batches**, computes a trial plan, and posts a confirmed issuance into
an SQLite ledger.

All money is stored and computed as **integer cents**. There is no floating
point anywhere.

## Business rules implemented

* A bond lot: code, bond type, number of lots, earliest delivery date.
* A delivery batch: code, delivery date, required lots, and a net cost per lot
  (integer cents) for each eligible bond type.
* A trial only schedules **pending** batches. Bond lots are splittable; only
  the still-unissued balance of a lot is usable, and a lot may only be delivered
  on or after its earliest delivery date.
* Batches are processed in order of **delivery date, then batch code**. The
  objective is lexicographic:
  1. maximise the delivered lots of the first batch,
  2. with that fixed, maximise the second batch, and so on,
  3. when the vector of delivered lots is fixed, minimise total cost.
* The trial returns, per batch, the bond lots used, the lots delivered and the
  shortfall. Shortfalls are reported, never hidden.
* The earliest delivery date of a bond lot can be corrected and the next trial
  reflects it.
* Confirming an issuance of one batch requires:
  * the allocation to cover the batch's **full** required lots (no shortfall),
  * every referenced lot to exist, be eligible, be deliverable by the delivery
    date and to still have enough unissued lots,
  * the allocation to be contained in **at least one optimal plan** computed
    from the current ledger; otherwise the request is rejected and nothing is
    written.
* Issued lots never participate in later allocations or trials.
* Resending the same confirmation returns the original receipt and posts
  nothing new.

Two scope decisions worth stating explicitly:

* The optimality check at posting time is evaluated against **all currently
  pending batches**, i.e. the same plan a default trial would produce. A
  `trial_id` on the confirmation is validated (it must exist and must have
  scheduled the batch) and recorded on the receipt, but it does not widen or
  narrow the optimality check.
* A resend is recognised by the client `request_id` **or** by an identical
  canonical request body (batch code plus the sorted list of lot allocations),
  so the same confirmation is idempotent even without a `request_id`.

## Layout

```text
app/
  main.py       FastAPI routes
  models.py     Pydantic request models
  service.py    ledger reads/writes, trial and issuance logic
  optimizer.py  min-cost-flow allocation optimiser (pure Python, integers)
  db.py         SQLite schema and connections
tests/          pytest suite (optimiser + API)
examples/       executable demo requests (curl + bash)
scripts/demo.sh one-shot demo against a running server
```

## Run with Docker Compose

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
```

The SQLite file lives in the named volume `ledger-data` at `/data/ledger.db`
(WAL mode, one connection per request, `BEGIN IMMEDIATE` write transactions).
OpenAPI docs: <http://127.0.0.1:8000/docs>.

A quick smoke test with a temporary database, without Docker:

```bash
LEDGER_DB_PATH=/tmp/ledger.db python3 -m uvicorn app.main:app --port 8000
```

To run the local test suite:

```bash
python3 -m pip install -r requirements.txt -r requirements-dev.txt
python3 -m pytest -q
```

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | liveness check |
| POST | `/bond-lots` | create a bond lot |
| GET | `/bond-lots` | list bond lots with issued/remaining lots |
| PATCH | `/bond-lots/{code}/earliest-delivery-date` | correct the earliest delivery date |
| POST | `/delivery-batches` | create a delivery batch with per-lot costs |
| GET | `/delivery-batches` | list delivery batches |
| POST | `/trials?batch_codes=...` | run a trial (all pending batches by default) |
| GET | `/trials/{trial_id}` | read a stored trial |
| POST | `/issuances` | confirm and post one batch issuance |
| GET | `/issuances` | list posted issuances |
| GET | `/issuances/{id}` | read one receipt |

### Example: create a bond lot

```bash
curl -s -X POST http://127.0.0.1:8000/bond-lots \
  -H 'Content-Type: application/json' \
  -d '{"code":"LOT-2303-A","bond_type":"T2103","lots":5,
       "earliest_delivery_date":"2026-02-01"}'
```

### Example: correct the earliest delivery date

```bash
curl -s -X PATCH \
  http://127.0.0.1:8000/bond-lots/LOT-2303-B/earliest-delivery-date \
  -H 'Content-Type: application/json' \
  -d '{"earliest_delivery_date":"2026-02-15"}'
```

### Example: trial

Runs every pending batch:

```bash
curl -s -X POST http://127.0.0.1:8000/trials
```

Only some pending batches (they are still processed in delivery-date order):

```bash
curl -s -X POST 'http://127.0.0.1:8000/trials?batch_codes=BATCH-2603-2&batch_codes=BATCH-2603-1'
```

```json
{
  "trial_id": "…",
  "created_at": "2026-11-29T…",
  "pending_batch_codes": ["BATCH-2603-1", "BATCH-2603-2"],
  "batches": [
    {
      "batch_code": "BATCH-2603-1",
      "delivery_date": "2026-03-15",
      "required_lots": 5,
      "allocated_lots": 5,
      "shortfall_lots": 0,
      "total_cost_cents": 480,
      "allocations": [
        {"bond_lot_code": "LOT-2303-A", "bond_type": "T2103",
         "lots": 1, "cost_cents_per_lot": 120, "cost_cents": 120},
        {"bond_lot_code": "LOT-2305-B", "bond_type": "T2105",
         "lots": 4, "cost_cents_per_lot": 90, "cost_cents": 360}
      ]
    }
  ],
  "totals": {
    "required_lots": 9,
    "allocated_lots": 9,
    "shortfall_lots": 0,
    "total_cost_cents": 920
  }
}
```

### Example: confirm an issuance

```bash
curl -s -X POST http://127.0.0.1:8000/issuances \
  -H 'Content-Type: application/json' \
  -d '{
        "batch_code": "BATCH-2603-1",
        "allocations": [
          {"bond_lot_code": "LOT-2303-A", "lots": 1},
          {"bond_lot_code": "LOT-2305-B", "lots": 4}
        ],
        "trial_id": "<trial_id from above>",
        "request_id": "confirm-2603-1"
      }'
```

A fresh posting returns **201** with the receipt. Replaying the same body
(with or without the same `request_id`) returns **200**, the same receipt, and
the header `X-Idempotent-Replay: true`.

Errors are returned as:

```json
{"error": {"code": "no_optimal_plan_contains_allocation",
           "message": "…", "details": {…}}}
```

Nothing is written to the ledger when a confirmation is rejected.

## Error codes

| HTTP | code | meaning |
| --- | --- | --- |
| 404 | `unknown_bond_lot` | a referenced bond lot does not exist |
| 404 | `unknown_delivery_batch` | a referenced batch does not exist |
| 404 | `unknown_trial`, `unknown_issuance` | unknown stored identifier |
| 409 | `duplicate_bond_lot`, `duplicate_delivery_batch` | code already used |
| 409 | `batch_not_pending` | the batch is not pending (trial or issuance) |
| 409 | `batch_already_issued` | the batch was already issued and the request differs |
| 409 | `request_id_reused` | `request_id` reused for a different confirmation |
| 409 | `batch_not_in_trial` | the referenced trial did not schedule this batch |
| 409 | `insufficient_bond_lots` | more lots asked for than remain unissued |
| 409 | `ineligible_bond_type` | the bond type has no cost for this batch |
| 409 | `bond_not_deliverable_yet` | earliest delivery date is after the batch date |
| 409 | `allocation_shortfall` / `exceeds_required_lots` | allocation does not equal the required lots |
| 409 | `batch_shortfall` | the ledger cannot cover the batch under an optimal plan |
| 409 | `no_optimal_plan_contains_allocation` | the allocation is valid but not part of any optimal plan |
| 422 | `invalid_request` | schema validation failed |

Every rejected confirmation leaves the ledger untouched: the transaction is
rolled back before any write.

## Demo

`scripts/demo.sh` needs a clean database/volume. Start from scratch, then run
it: it creates lots and batches, runs a trial, posts and replays an issuance,
corrects a lot's earliest delivery date, shows a rejected non-optimal
confirmation, posts the second batch and prints the final ledger.

```bash
docker compose down -v && docker compose up --build -d
./scripts/demo.sh
# or against another base URL
BASE_URL=http://127.0.0.1:8000 ./scripts/demo.sh
```

`examples/requests.http` contains the same sequence as raw HTTP requests.
