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

### Pledges of surplus bond lots

A seller may lock surplus (still unissued) bond lots as collateral.

* `POST /pledges` books one pledge identified by a client `pledge_no`, against
  one `bond_lot_code`, for a positive integer number of `lots`.
* At booking time the service applies the original allocation rules to the
  ledger **as it currently stands** and compares the optimal deliverable lots
  of every pending batch before and after hypothetically deducting the pledged
  lots. A pledge is registered only when **every pending batch keeps the same
  optimal deliverable quantity**; the allocation detail and total cost are
  allowed to change.
  * When the lot does not have enough unissued, unpledged surplus lots the
    request is rejected with `insufficient_pledge_surplus` and the error
    details name the bond lot.
  * When the deduction would lower a batch's deliverable lots the request is
    rejected with `pledge_reduces_delivery`; the details name the **earliest
    affected batch** (processing order: delivery date, then batch code) and
    include the full before/after vectors. Both rejection kinds roll back and
    leave the ledger untouched.
* While a pledge trial is in flight there is no locking: bond issuance
  (发券) and earliest-delivery-date corrections (改期) keep posting. Every
  pledge request re-runs the comparison against the current ledger, so a
  ledger change is always re-checked on the new book.
* Pledged lots are deducted from every trial allocation and every confirmed
  issuance (`available_lots = lots - issued_lots - pledged_lots`). They only
  become usable again after release.
* `POST /pledges/release` releases a **whole** pledge by `pledge_no`. The
  release is idempotent: resending it returns the original release receipt and
  frees the lots only once.
* Pledge registration is idempotent on `pledge_no`: resending the exact
  original request returns the first receipt (`X-Idempotent-Replay: true`);
  reusing the same `pledge_no` with a different lot or quantity is rejected
  with `pledge_no_reused` and books nothing.
* Pledge state lives in the same SQLite database. After a restart the service
  keeps allocating with the still-pledged lots deducted.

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
| POST | `/pledges` | register a pledge of surplus bond lots |
| POST | `/pledges/release` | release a whole pledge by pledge number (idempotent) |
| GET | `/pledges` | list pledges with their current status |
| GET | `/pledges/{pledge_no}` | read one pledge |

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

### Example: register a pledge

```bash
curl -s -X POST http://127.0.0.1:8000/pledges \
  -H 'Content-Type: application/json' \
  -d '{
        "pledge_no": "pledge-2026-0001",
        "bond_lot_code": "LOT-2303-A",
        "lots": 2
      }'
```

A first booking returns **201**; resending the identical body returns **200**
with the same receipt and `X-Idempotent-Replay: true`. The receipt snapshots
the deliverable vector used for the safety check:

```json
{
  "pledge_id": "…",
  "pledge_no": "pledge-2026-0001",
  "bond_lot_code": "LOT-2303-A",
  "lots": 2,
  "status": "active",
  "created_at": "2026-11-29T…",
  "ledger_at_booking": {
    "before": [ {"batch_code": "BATCH-2603-1", "delivery_date": "2026-03-15",
                 "required_lots": 5, "optimal_deliverable_lots": 5,
                 "shortfall_lots": 0} ],
    "after":  [ {"batch_code": "BATCH-2603-1", "delivery_date": "2026-03-15",
                 "required_lots": 5, "optimal_deliverable_lots": 5,
                 "shortfall_lots": 0} ]
  }
}
```

### Example: release a pledge

```bash
curl -s -X POST http://127.0.0.1:8000/pledges/release \
  -H 'Content-Type: application/json' \
  -d '{"pledge_no": "pledge-2026-0001"}'
```

The first release returns **201** and frees the lots; sending the same request
again returns **200**, the identical receipt, and changes nothing.

```bash
# inspect pledge status and the bond lot's available (unpledged) lots
curl -s http://127.0.0.1:8000/pledges/pledge-2026-0001
curl -s http://127.0.0.1:8000/bond-lots
```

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
| 404 | `unknown_pledge` | the pledge number does not exist |
| 409 | `pledge_no_reused` | the pledge number was already registered with different content |
| 409 | `insufficient_pledge_surplus` | not enough unissued, unpledged surplus lots on the bond lot |
| 409 | `pledge_reduces_delivery` | the pledge would lower a pending batch's optimal deliverable lots |
| 409 | `pledge_already_released` | the pledge is already released |
| 422 | `invalid_request` | schema validation failed |

Every rejected confirmation leaves the ledger untouched: the transaction is
rolled back before any write.

## Demo

`scripts/demo.sh` needs a clean database/volume. Start from scratch, then run
it: it creates lots and batches, runs a trial, posts and replays an issuance,
corrects a lot's earliest delivery date, shows a rejected non-optimal
confirmation, posts the second batch and prints the final ledger.

`scripts/demo-pledges.sh` exercises the pledge lifecycle against the same
seed data: a safe pledge is booked and shown in trials, an over-large pledge
is rejected (insufficient surplus), a delivery-reducing pledge is rejected
with the earliest affected batch named, the release is posted and replayed,
and a same-number/different-content registration is refused.

```bash
docker compose down -v && docker compose up --build -d
./scripts/demo.sh
# or against another base URL
BASE_URL=http://127.0.0.1:8000 ./scripts/demo.sh
```

`examples/requests.http` contains the same sequence as raw HTTP requests.
