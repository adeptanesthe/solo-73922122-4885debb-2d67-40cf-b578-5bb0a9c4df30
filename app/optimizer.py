"""Allocation optimiser for treasury-futures delivery batches.

The model is deliberately small and integer-only:

* a bond lot has an available number of lots, a bond type and the first date on
  which it can be delivered;
* a delivery batch has a delivery date, a demanded number of lots and an
  integer net cost (in cents) per lot for every eligible bond type;
* lots are splittable and may serve several batches, but a lot may not be
  used before its earliest delivery date and never beyond its remaining size.

Batches are optimised in delivery order (date, then batch code).  For that
order the objective is lexicographic:

1. maximise the lots delivered to the first batch;
2. with that fixed, maximise the second batch, and so on;
3. once the whole vector of delivered lots is fixed, minimise the total net
   cost.

This is implemented as one min-cost-flow run.  Each unit routed to batch ``j``
is given a negative "priority bonus" that is larger than the total cost and
total priority of every later batch.  Minimising the resulting weighted cost
therefore realises the lexicographic objective exactly, using Python integers
(no floating point anywhere).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable


@dataclass(frozen=True)
class Lot:
    code: str
    bond_type: str
    lots: int
    earliest_delivery_date: date


@dataclass(frozen=True)
class Batch:
    code: str
    delivery_date: date
    required_lots: int
    costs: dict[str, int]


@dataclass
class AllocationLine:
    lot_code: str
    bond_type: str
    lots: int
    cost_cents_per_lot: int
    cost_cents: int

    def as_dict(self) -> dict:
        return {
            "bond_lot_code": self.lot_code,
            "bond_type": self.bond_type,
            "lots": self.lots,
            "cost_cents_per_lot": self.cost_cents_per_lot,
            "cost_cents": self.cost_cents,
        }


@dataclass
class BatchPlan:
    batch: Batch
    allocated_lots: int
    allocations: list[AllocationLine] = field(default_factory=list)
    total_cost_cents: int = 0

    @property
    def shortfall_lots(self) -> int:
        return max(0, self.batch.required_lots - self.allocated_lots)


@dataclass
class TrialResult:
    plans: list[BatchPlan]
    total_cost_cents: int

    @property
    def total_required_lots(self) -> int:
        return sum(p.batch.required_lots for p in self.plans)

    @property
    def total_allocated_lots(self) -> int:
        return sum(p.allocated_lots for p in self.plans)

    @property
    def total_shortfall_lots(self) -> int:
        return sum(p.shortfall_lots for p in self.plans)

    def plan_for(self, batch_code: str) -> BatchPlan | None:
        for plan in self.plans:
            if plan.batch.code == batch_code:
                return plan
        return None


class _Edge:
    __slots__ = ("to", "rev", "cap", "cost")

    def __init__(self, to: int, rev: int, cap: int, cost: int) -> None:
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost


class _MinCostFlow:
    """Successive shortest augmenting paths (SPFA).

    The networks used here are tiny and are DAGs before residual edges are
    introduced, so SPFA keeps the implementation straightforward while still
    handling negative costs.
    """

    INF = 10**100

    def __init__(self, n: int) -> None:
        self.n = n
        self.graph: list[list[_Edge]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int, cost: int) -> _Edge:
        forward = _Edge(v, len(self.graph[v]), cap, cost)
        backward = _Edge(u, len(self.graph[u]), 0, -cost)
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def run(
        self,
        source: int,
        sink: int,
        max_flow: int | None = None,
        stop_at_non_negative: bool = False,
    ) -> tuple[int, int]:
        """Send flow and return ``(flow, weighted_cost)``.

        ``max_flow=None`` means "as much as beneficial".  With
        ``stop_at_non_negative`` augmenting stops as soon as the cheapest
        augmenting path no longer improves the objective.  With a numeric
        ``max_flow`` exactly that amount is attempted and negative paths are
        always followed.
        """

        total_flow = 0
        total_cost = 0
        n = self.n

        while True:
            if max_flow is not None and total_flow >= max_flow:
                break

            dist = [self.INF] * n
            prev_node = [-1] * n
            prev_edge = [None] * n
            in_queue = [False] * n

            dist[source] = 0
            queue: deque[int] = deque([source])
            in_queue[source] = True

            while queue:
                u = queue.popleft()
                in_queue[u] = False
                du = dist[u]
                for edge in self.graph[u]:
                    if edge.cap <= 0:
                        continue
                    nd = du + edge.cost
                    if nd < dist[edge.to]:
                        dist[edge.to] = nd
                        prev_node[edge.to] = u
                        prev_edge[edge.to] = edge
                        if not in_queue[edge.to]:
                            in_queue[edge.to] = True
                            queue.append(edge.to)

            if dist[sink] == self.INF:
                break
            if stop_at_non_negative and dist[sink] >= 0:
                break

            add = self.INF
            if max_flow is not None:
                add = max_flow - total_flow
            v = sink
            while v != source:
                edge = prev_edge[v]
                if edge is None:
                    raise RuntimeError("broken augmenting path")
                add = min(add, edge.cap)
                v = prev_node[v]

            v = sink
            while v != source:
                edge = prev_edge[v]
                reverse = self.graph[v][edge.rev]
                edge.cap -= add
                reverse.cap += add
                v = prev_node[v]

            total_flow += add
            total_cost += add * dist[sink]

        return total_flow, total_cost


def _solve_flows(
    lots: list[Lot],
    batches: list[Batch],
    supplies: list[int],
    caps: list[int],
    *,
    use_priority: bool,
    max_flow: int | None,
    stop_at_non_negative: bool,
) -> tuple[list[tuple[int, int, int, int]], int, int]:
    """Solve the flow network.

    Returns ``(used_edges, actual_cost, total_flow)`` where ``used_edges`` is a
    list of ``(lot_index, batch_index, lots, cost_per_lot)``.
    """

    n_lots = len(lots)
    n_batches = len(batches)
    source = 0
    lot_offset = 1
    batch_offset = lot_offset + n_lots
    sink = batch_offset + n_batches
    network = _MinCostFlow(sink + 1)

    for i, supply in enumerate(supplies):
        if supply > 0:
            network.add_edge(source, lot_offset + i, supply, 0)

    priorities = [0] * n_batches
    if use_priority and n_batches:
        total_supply = sum(supplies)
        max_abs_cost = max(
            (abs(cost) for batch in batches for cost in batch.costs.values()),
            default=0,
        )
        # A plan's total actual cost lies in [-C_max, C_max], so the
        # difference between two plans is at most 2*C_max.  The priority
        # weight is therefore strictly larger than any such difference.
        # ``base`` is strictly larger than the total number of lots, so the
        # priority of an earlier batch dominates the sum of all later
        # priorities: a one-lot gain for an earlier batch always wins.
        cost_bound = total_supply * max_abs_cost
        weight = 2 * cost_bound + 1
        base = total_supply + 2
        priorities = [
            weight * (base ** (n_batches - j)) for j in range(n_batches)
        ]

    edge_refs: list[tuple[int, int, _Edge, int, int]] = []
    for i, lot in enumerate(lots):
        if supplies[i] <= 0:
            continue
        for j, batch in enumerate(batches):
            if caps[j] <= 0:
                continue
            cost = batch.costs.get(lot.bond_type)
            if cost is None:
                continue
            if lot.earliest_delivery_date > batch.delivery_date:
                continue
            cap = min(supplies[i], caps[j])
            if cap <= 0:
                continue
            edge = network.add_edge(
                lot_offset + i,
                batch_offset + j,
                cap,
                cost - priorities[j],
            )
            edge_refs.append((i, j, edge, cap, cost))

    for j, cap in enumerate(caps):
        if cap > 0:
            network.add_edge(batch_offset + j, sink, cap, 0)

    total_flow, _weighted_cost = network.run(
        source,
        sink,
        max_flow=max_flow,
        stop_at_non_negative=stop_at_non_negative,
    )

    used: list[tuple[int, int, int, int]] = []
    actual_cost = 0
    for i, j, edge, original_cap, cost in edge_refs:
        amount = original_cap - edge.cap
        if amount > 0:
            used.append((i, j, amount, cost))
            actual_cost += amount * cost

    return used, actual_cost, total_flow


def optimize(lots: Iterable[Lot], batches: Iterable[Batch]) -> TrialResult:
    """Compute the lexicographic minimum-cost plan for the given batches.

    ``batches`` must already be in the required processing order
    (delivery date, then batch code).
    """

    lot_list = [lot for lot in lots if lot.lots > 0]
    batch_list = list(batches)

    supplies = [lot.lots for lot in lot_list]
    caps = [batch.required_lots for batch in batch_list]

    used, actual_cost, _ = _solve_flows(
        lot_list,
        batch_list,
        supplies,
        caps,
        use_priority=True,
        max_flow=None,
        stop_at_non_negative=True,
    )

    plans = [
        BatchPlan(batch=batch, allocated_lots=0, allocations=[], total_cost_cents=0)
        for batch in batch_list
    ]
    for lot_index, batch_index, amount, cost in used:
        lot = lot_list[lot_index]
        plan = plans[batch_index]
        plan.allocated_lots += amount
        plan.total_cost_cents += amount * cost
        plan.allocations.append(
            AllocationLine(
                lot_code=lot.code,
                bond_type=lot.bond_type,
                lots=amount,
                cost_cents_per_lot=cost,
                cost_cents=amount * cost,
            )
        )

    for plan in plans:
        plan.allocations.sort(key=lambda line: line.lot_code)

    return TrialResult(plans=plans, total_cost_cents=actual_cost)


def is_allocation_part_of_optimal(
    lots: Iterable[Lot],
    batches: Iterable[Batch],
    target_batch_index: int,
    submitted: dict[str, int],
    base_trial: TrialResult | None = None,
) -> tuple[bool, str, TrialResult]:
    """Check whether ``submitted`` is contained in *some* optimal plan.

    The submitted mapping is ``bond lot code -> lots`` for one batch.  It is
    considered valid when a completion of all other batches exists that keeps
    every batch's optimal delivered quantity and the globally minimal total
    cost.

    Returns ``(is_valid, reason, trial)``.
    """

    lot_list = [lot for lot in lots if lot.lots > 0]
    batch_list = list(batches)
    trial = base_trial if base_trial is not None else optimize(lot_list, batch_list)

    if not (0 <= target_batch_index < len(batch_list)):
        return False, "unknown_batch", trial

    target = batch_list[target_batch_index]
    target_plan = trial.plans[target_batch_index]

    lot_by_code = {lot.code: lot for lot in lot_list}
    submitted_total = 0
    submitted_cost = 0
    for lot_code, amount in submitted.items():
        lot = lot_by_code.get(lot_code)
        if lot is None or amount <= 0:
            return False, "unknown_or_empty_lot", trial
        if amount > lot.lots:
            return False, "insufficient_bond_lot", trial
        cost = target.costs.get(lot.bond_type)
        if cost is None:
            return False, "ineligible_bond_type", trial
        if lot.earliest_delivery_date > target.delivery_date:
            return False, "bond_not_deliverable_yet", trial
        submitted_total += amount
        submitted_cost += amount * cost

    if submitted_total > target_plan.allocated_lots:
        return False, "exceeds_optimal_lots", trial

    optimal_lots = [plan.allocated_lots for plan in trial.plans]
    remaining_supplies = [
        lot.lots - submitted.get(lot.code, 0) for lot in lot_list
    ]
    if any(supply < 0 for supply in remaining_supplies):
        return False, "insufficient_bond_lot", trial

    remaining_caps = optimal_lots.copy()
    remaining_caps[target_batch_index] -= submitted_total
    required_flow = sum(optimal_lots) - submitted_total

    _, completion_cost, completion_flow = _solve_flows(
        lot_list,
        batch_list,
        remaining_supplies,
        remaining_caps,
        use_priority=False,
        max_flow=required_flow,
        stop_at_non_negative=False,
    )

    if completion_flow != required_flow:
        return False, "no_optimal_completion", trial

    if submitted_cost + completion_cost != trial.total_cost_cents:
        return False, "not_cost_optimal", trial

    return True, "ok", trial
