#!/usr/bin/env bash
# End-to-end demo of the surplus-bond-lot pledge API.
#
# Usage:
#   ./scripts/demo-pledges.sh
#   BASE_URL=http://host:port ./scripts/demo-pledges.sh
#
# Self-contained: it seeds its own lots and batches, so it can run on a fresh
# database/volume alongside scripts/demo.sh (all codes are prefixed PLG-).
# Needs curl and jq.
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"

say() { printf '\n=== %s ===\n' "$*"; }
post() { curl -sS -X POST "$BASE_URL$1" -H 'Content-Type: application/json' -d "$2"; }
show() { printf '%s\n' "$1" | jq .; }

say "health"
curl -sS "$BASE_URL/health" | jq .

say "create bond lots (L-A has 12 lots; L-B is a late lot)"
post /bond-lots '{"code":"PLG-LA","bond_type":"T2103","lots":12,"earliest_delivery_date":"2026-02-01"}' | jq .
post /bond-lots '{"code":"PLG-LB","bond_type":"T2103","lots":4,"earliest_delivery_date":"2026-09-01"}' | jq .

say "create two pending batches of 5"
post /delivery-batches '{"code":"PLG-B1","delivery_date":"2026-03-15","required_lots":5,
  "costs_cents_per_lot":{"T2103":120}}' | jq .
post /delivery-batches '{"code":"PLG-B2","delivery_date":"2026-03-20","required_lots":5,
  "costs_cents_per_lot":{"T2103":110}}' | jq .

say "baseline trial: 12 usable lots -> vector (5, 5)"
BASELINE=$(post /trials '')
show "$BASELINE"

say "register a safe pledge of 2 lots (vector stays (5, 5); mix/cost may change)"
PLEDGE=$(post /pledges '{"pledge_no":"PLG-P1","bond_lot_code":"PLG-LA","lots":2}')
show "$PLEDGE"

say "resend the identical pledge -> same receipt, X-Idempotent-Replay: true"
post /pledges '{"pledge_no":"PLG-P1","bond_lot_code":"PLG-LA","lots":2}' | jq .

say "same pledge number with changed content -> rejected, nothing booked"
post /pledges '{"pledge_no":"PLG-P1","bond_lot_code":"PLG-LA","lots":3}' | jq .

say "pledging more surplus than available -> insufficient_pledge_surplus names the lot"
post /pledges '{"pledge_no":"PLG-P2","bond_lot_code":"PLG-LA","lots":11}' | jq .

say "a pledge that would cut a batch -> pledge_reduces_delivery names the earliest batch"
post /pledges '{"pledge_no":"PLG-P3","bond_lot_code":"PLG-LA","lots":3}' | jq .

say "trial now deducts the 2 pledged lots (10 available, still (5, 5))"
post /trials '' | jq '.batches[] | {batch_code, allocated_lots, shortfall_lots}'

say "bond lots show issued / pledged / available"
curl -sS "$BASE_URL/bond-lots" | jq '.[] | select(.code | startswith("PLG-"))'

say "发券: issue PLG-B1 while the pledge stays on the books"
post /issuances '{"batch_code":"PLG-B1","allocations":[{"bond_lot_code":"PLG-LA","lots":5}],
  "request_id":"plg-confirm-b1"}' | jq .

say "改期: bring PLG-LB forward so PLG-B2 gains a usable lot"
curl -sS -X PATCH "$BASE_URL/bond-lots/PLG-LB/earliest-delivery-date" \
  -H 'Content-Type: application/json' \
  -d '{"earliest_delivery_date":"2026-01-01"}' | jq .

say "re-check a pledge against the NEW ledger: LA now has only 5 free lots"
say "pledging all 5 leaves B2 with just LB's 4 lots -> rejected, earliest batch B2"
post /pledges '{"pledge_no":"PLG-P4","bond_lot_code":"PLG-LA","lots":5}' | jq .

say "release the whole pledge PLG-P1"
RELEASE=$(post /pledges/release '{"pledge_no":"PLG-P1"}')
show "$RELEASE"

say "re-send the release -> identical receipt, lots freed only once"
post /pledges/release '{"pledge_no":"PLG-P1"}' | jq .

say "final pledges and bond lots"
curl -sS "$BASE_URL/pledges" | jq .
curl -sS "$BASE_URL/bond-lots" | jq '.[] | select(.code | startswith("PLG-"))'
