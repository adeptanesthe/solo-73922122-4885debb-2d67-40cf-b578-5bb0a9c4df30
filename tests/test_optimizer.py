"""Unit tests for the allocation optimiser (no HTTP involved)."""

from __future__ import annotations

from datetime import date

import pytest

from app.optimizer import (
    Batch,
    Lot,
    is_allocation_part_of_optimal,
    optimize,
)


def plan_summary(result):
    return [
        (plan.batch.code, plan.allocated_lots, plan.shortfall_lots)
        for plan in result.plans
    ]


def test_earlier_batch_wins_even_when_later_batch_is_cheaper():
    lots = [Lot("A", "T", 5, date(2026, 1, 1))]
    batches = [
        Batch("X", date(2026, 3, 1), 3, {"T": 900}),
        Batch("Y", date(2026, 3, 2), 5, {"T": 100}),
    ]
    result = optimize(lots, batches)
    assert plan_summary(result) == [("X", 3, 0), ("Y", 2, 3)]


def test_cost_breaks_ties_once_lots_are_maximised():
    lots = [
        Lot("A", "T1", 5, date(2026, 1, 1)),
        Lot("B", "T2", 5, date(2026, 1, 1)),
    ]
    batches = [
        Batch("X", date(2026, 3, 1), 5, {"T1": 10, "T2": 100}),
        Batch("Y", date(2026, 3, 2), 5, {"T1": 10, "T2": 100}),
    ]
    result = optimize(lots, batches)
    assert result.total_cost_cents == 550
    assert result.plans[0].allocations[0].lot_code == "A"


def test_lots_cannot_be_delivered_before_earliest_date():
    lots = [Lot("A", "T", 5, date(2026, 4, 1))]
    batches = [
        Batch("X", date(2026, 3, 1), 5, {"T": 100}),
        Batch("Y", date(2026, 4, 2), 5, {"T": 100}),
    ]
    result = optimize(lots, batches)
    assert plan_summary(result) == [("X", 0, 5), ("Y", 5, 0)]


def test_ineligible_bond_type_is_not_used():
    lots = [
        Lot("A", "T1", 5, date(2026, 1, 1)),
        Lot("B", "T2", 5, date(2026, 1, 1)),
    ]
    batches = [
        Batch("X", date(2026, 3, 1), 5, {"T2": 100}),
        Batch("Y", date(2026, 3, 2), 5, {"T1": 100}),
    ]
    result = optimize(lots, batches)
    assert plan_summary(result) == [("X", 5, 0), ("Y", 5, 0)]
    assert {line.lot_code for line in result.plans[0].allocations} == {"B"}


def test_splitting_a_lot_across_batches():
    lots = [Lot("A", "T", 6, date(2026, 1, 1))]
    batches = [
        Batch("X", date(2026, 3, 1), 4, {"T": 100}),
        Batch("Y", date(2026, 3, 2), 4, {"T": 100}),
    ]
    result = optimize(lots, batches)
    assert plan_summary(result) == [("X", 4, 0), ("Y", 2, 2)]
    assert result.total_cost_cents == 600


def test_empty_supply_reports_full_shortfall():
    result = optimize([], [Batch("X", date(2026, 3, 1), 3, {"T": 100})])
    assert plan_summary(result) == [("X", 0, 3)]


def test_allocation_must_be_cost_optimal():
    lots = [
        Lot("A", "T1", 5, date(2026, 1, 1)),
        Lot("B", "T2", 5, date(2026, 1, 1)),
    ]
    batches = [
        Batch("X", date(2026, 3, 1), 5, {"T1": 10, "T2": 1000}),
        Batch("Y", date(2026, 3, 2), 5, {"T1": 10, "T2": 100}),
    ]
    trial = optimize(lots, batches)
    ok, reason, _ = is_allocation_part_of_optimal(
        lots, batches, 0, {"A": 5}, trial
    )
    assert (ok, reason) == (True, "ok")

    ok, reason, _ = is_allocation_part_of_optimal(
        lots, batches, 0, {"B": 5}, trial
    )
    assert (ok, reason) == (False, "not_cost_optimal")


def test_allocation_may_take_any_optimal_tie_break():
    lots = [
        Lot("A", "T1", 5, date(2026, 1, 1)),
        Lot("B", "T2", 5, date(2026, 1, 1)),
    ]
    # Both bond types cost the same for X, so any split of X's five lots is
    # optimal as long as Y can still be filled.
    batches = [
        Batch("X", date(2026, 3, 1), 5, {"T1": 10, "T2": 10}),
        Batch("Y", date(2026, 3, 2), 5, {"T1": 10, "T2": 10}),
    ]
    trial = optimize(lots, batches)
    for submitted in ({"A": 5}, {"B": 5}, {"A": 2, "B": 3}):
        ok, reason, _ = is_allocation_part_of_optimal(
            lots, batches, 0, submitted, trial
        )
        assert ok, (submitted, reason)


def test_allocation_beyond_optimal_quantity_is_rejected():
    lots = [Lot("A", "T", 5, date(2026, 1, 1))]
    batches = [
        Batch("X", date(2026, 3, 1), 3, {"T": 10}),
        Batch("Y", date(2026, 3, 2), 5, {"T": 10}),
    ]
    trial = optimize(lots, batches)
    assert plan_summary(trial) == [("X", 3, 0), ("Y", 2, 3)]
    ok, reason, _ = is_allocation_part_of_optimal(
        lots, batches, 0, {"A": 4}, trial
    )
    assert not ok
    assert reason in {"exceeds_optimal_lots", "not_cost_optimal"}
