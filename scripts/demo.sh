#!/usr/bin/env bash
# End-to-end demo of the bond-delivery ledger API.
#
# Usage:
#   ./scripts/demo.sh                        # uses http://127.0.0.1:8000
#   BASE_URL=http://host:port ./scripts/demo.sh
#
# The script needs curl and jq. It does not reset the server; run it against a
# fresh database/volume (e.g. `docker compose down -v && docker compose up`).
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

say() { printf '\n=== %s ===\n' "$*"; }
post() { curl -sS -X POST "$BASE_URL$1" -H 'Content-Type: application/json' -d "$2"; }
patch() { curl -sS -X PATCH "$BASE_URL$1" -H 'Content-Type: application/json' -d "$2"; }
show() { printf '%s\n' "$1" | jq .; }

say "health"
curl -sS "$BASE_URL/health" | jq .

say "create bond lots"
post /bond-lots '{"code":"LOT-2303-A","bond_type":"T2103","lots":5,"earliest_delivery_date":"2026-02-01"}' | jq .
post /bond-lots '{"code":"LOT-2305-B","bond_type":"T2105","lots":4,"earliest_delivery_date":"2026-03-01"}' | jq .
post /bond-lots '{"code":"LOT-2305-C","bond_type":"T2105","lots":3,"earliest_delivery_date":"2026-06-01"}' | jq .

say "create delivery batches"
post /delivery-batches '{"code":"BATCH-2603-1","delivery_date":"2026-03-15","required_lots":5,
  "costs_cents_per_lot":{"T2103":120,"T2105":90}}' | jq .
post /delivery-batches '{"code":"BATCH-2603-2","delivery_date":"2026-03-20","required_lots":4,
  "costs_cents_per_lot":{"T2103":110,"T2105":100}}' | jq .

say "trial (LOT-2305-C is still too late: not used)"
TRIAL_1=$(post /trials '')
show "$TRIAL_1"
TRIAL_1_ID=$(printf '%s' "$TRIAL_1" | jq -r .trial_id)

say "confirm BATCH-2603-1 exactly as the trial proposes"
FIRST_ALLOC=$(printf '%s' "$TRIAL_1" | jq -c '[.batches[0].allocations[]
  | {bond_lot_code: .bond_lot_code, lots: .lots}]')
CONFIRM_BODY=$(jq -cn --arg batch "BATCH-2603-1" --argjson alloc "$FIRST_ALLOC" \
  --arg trial "$TRIAL_1_ID" \
  '{batch_code:$batch, allocations:$alloc, trial_id:$trial, request_id:"confirm-2603-1"}')
post /issuances "$CONFIRM_BODY" | jq .

say "replay the same confirmation (same receipt, nothing new posted)"
post /issuances "$CONFIRM_BODY" | jq .

say "correct LOT-2305-C so it becomes deliverable on 2026-03-20"
patch /bond-lots/LOT-2305-C/earliest-delivery-date \
  '{"earliest_delivery_date":"2026-03-20"}' | jq .

say "trial again (only BATCH-2603-2 is pending, LOT-2305-C is now usable)"
TRIAL_2=$(post /trials '')
show "$TRIAL_2"

say "a confirmation that is not part of any optimal plan is rejected"
post /issuances '{"batch_code":"BATCH-2603-2",
  "allocations":[{"bond_lot_code":"LOT-2303-A","lots":4}]}' | jq .
say "and the ledger is unchanged"
curl -sS "$BASE_URL/bond-lots" | jq .

say "post the final issuance using the trial proposal"
SECOND_ALLOC=$(printf '%s' "$TRIAL_2" | jq -c '[.batches[0].allocations[]
  | {bond_lot_code: .bond_lot_code, lots: .lots}]')
SECOND_BODY=$(jq -cn --argjson alloc "$SECOND_ALLOC" \
  '{batch_code:"BATCH-2603-2", allocations:$alloc, request_id:"confirm-2603-2"}')
post /issuances "$SECOND_BODY" | jq .

say "issuances"
curl -sS "$BASE_URL/issuances" | jq .

say "final bond lots"
curl -sS "$BASE_URL/bond-lots" | jq .

say "final delivery batches"
curl -sS "$BASE_URL/delivery-batches" | jq .
