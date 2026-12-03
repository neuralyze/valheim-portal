"""Find a minimum-earthwork transition around fixed settlement pad stamps."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from math import isfinite

import numpy as np
from scipy.optimize import linprog
from scipy.sparse import coo_matrix

from accept.instruments import GROUND_QUANTUM_M


Vertex = tuple[int, int]
Height = Callable[[Vertex], float | None]
IsFrozen = Callable[[Vertex], bool]
DIRECTIONS = ((-1, 0), (0, -1), (0, 1), (1, 0))
# Leave room for the compiler's binary32 payload, not a different rim limit.
_ENCODE_RESERVE_M = 1e-5
_NEXT_PAD_RESERVE_M = 5 * _ENCODE_RESERVE_M
_WRITE_EPS_M = 1e-6


@dataclass(frozen=True)
class Transition:
    heights: dict[Vertex, float]
    refusal: str | None = None
    vertex: Vertex | None = None
    edge: tuple[Vertex, Vertex] | None = None


def _future_intervals(variables, before, future, edge_floor):
    """Keep one free vertex between this apron and each future pad viable.

    A vertex we take today is frozen on the next write. If it is one or two
    cardinal edges from a future core, leave enough height budget for that
    core's datum. A previously steeper edge retains its measured allowance.
    Longer routes and all actual writes still need the native rim check.
    """
    def neighbours(point):
        level = before(point)
        if level is not None and isfinite(level):
            for dx, dz in DIRECTIONS:
                peer = (point[0] + dx, point[1] + dz)
                other = before(peer)
                if other is not None and isfinite(other):
                    yield peer, max(edge_floor, abs(level - other))

    intervals = {}
    for i, p in enumerate(variables):
        lo, hi = -float("inf"), float("inf")
        for q, cost in neighbours(p):
            if q in future:
                lo, hi = max(lo, future[q] - cost), min(hi, future[q] + cost)
            else:
                for r, tail in neighbours(q):
                    if r in future:
                        lo = max(lo, future[r] - cost - tail)
                        hi = min(hi, future[r] + cost + tail)
        if lo != -float("inf"):
            intervals[i] = lo + _NEXT_PAD_RESERVE_M, hi - _NEXT_PAD_RESERVE_M
    return intervals


def solve(
    stamps: Mapping[Vertex, float], *, radius_m: int, current: Height,
    generated: Height, frozen: IsFrozen, reserved: Mapping[Vertex, float],
    step_limit_m: float, exceeds_step_limit: Callable[[float, float], bool],
    clamp_m: float, dry_floor_m: float, future: Mapping[Vertex, float] | None = None,
) -> Transition:
    """Grade only unowned, unreserved apron vertices; fixed stamps do not move.

    Each cardinal edge must remain walkable or not worsen its previous step.
    The caller must compile the result and independently judge the decoded
    rim, previous ownership, road arrivals and the actual survey population.
    Only newly written apron vertices are constrained by nearby future pads;
    an unchanged vertex remains free for a later writer to use.
    No input is mutated on either return path.
    """
    if not stamps or radius_m < 1:
        raise ValueError("a foundation transition needs stamps and a positive radius")
    fixed = dict(stamps)
    before = cache(current)
    natural = cache(generated)

    for point, height in fixed.items():
        old = before(point)
        if old is None or not isfinite(old) or not isfinite(height):
            return Transition({}, "unread stamp height", vertex=point)
        if frozen(point):
            if abs(height - old) > 1e-6:
                return Transition({}, "stamp moves frozen terrain", vertex=point)
            fixed[point] = old
        datum = reserved.get(point)
        if datum is not None and abs(height - datum) > 0.001:
            return Transition({}, "stamp contradicts reserved datum", vertex=point)

    offsets = [(x, z) for x in range(-radius_m, radius_m + 1)
               for z in range(-radius_m, radius_m + 1)
               if 0 < x*x + z*z <= radius_m*radius_m]
    adjacent = {(x+dx, z+dz) for x, z in stamps for dx, dz in offsets}
    variables = sorted(p for p in adjacent if p not in fixed and p not in reserved
                       and not frozen(p))
    index = {p: i for i, p in enumerate(variables)}
    n = len(variables)
    coefficients, rows, columns, limits = [], [], [], []

    def row(terms, limit):
        for col, coefficient in terms:
            rows.append(len(limits))
            columns.append(col)
            coefficients.append(coefficient)
        limits.append(limit)

    bounds = []
    for i, point in enumerate(variables):
        gen, old = natural(point), before(point)
        if gen is None or old is None or not (isfinite(gen) and isfinite(old)):
            return Transition({}, "unread apron height", vertex=point)
        lower, upper = max(gen - clamp_m, dry_floor_m), gen + clamp_m
        if lower > upper:
            return Transition({}, "apron water and clamp conflict", vertex=point)
        bounds.append((lower, upper))
        row(((i, 1.), (n+i, -1.)), old)
        row(((i, -1.), (n+i, -1.)), -old)

    pairs = {tuple(sorted(((x, z), (x+dx, z+dz))))
             for x, z in (*fixed, *variables) for dx, dz in DIRECTIONS}
    strict_step = step_limit_m - _ENCODE_RESERVE_M
    # Leave half of the existing reader resolution and the encoder reserve
    # unused. The decoded rim gate, not this proposal, still decides.
    measured_step = step_limit_m + GROUND_QUANTUM_M / 2
    if exceeds_step_limit(measured_step, step_limit_m):
        measured_step = step_limit_m
    measured_step -= _ENCODE_RESERVE_M
    precision_rows = []
    for a, b in sorted(pairs):
        previous_a, previous_b = before(a), before(b)
        if (previous_a is None or previous_b is None
                or not (isfinite(previous_a) and isfinite(previous_b))):
            return Transition({}, "unread rim edge", edge=(a, b))
        old_step = abs(previous_a - previous_b)
        ia, ib = index.get(a), index.get(b)
        ha = fixed.get(a, previous_a) if ia is None else 0.
        hb = fixed.get(b, previous_b) if ib is None else 0.
        if ia is None and ib is None:
            step = abs(ha - hb)
            limit = max(step_limit_m, old_step)
            if exceeds_step_limit(step, limit):
                return Transition(
                    {}, f"immutable rim edge {a} to {b}: proposed step {step:.4f} m "
                    f"exceeds {limit:.4f} m allowed (previously {old_step:.4f} m)",
                    edge=(a, b))
            continue
        ceiling = max(strict_step, old_step)
        if measured_step > ceiling:
            precision_rows.append((len(limits), measured_step - ceiling))
        terms = tuple((i, v) for i, v in ((ia, 1.), (ib, -1.)) if i is not None)
        row(terms, ceiling-ha+hb)
        row(((i, -v) for i, v in terms), ceiling+ha-hb)

    if not variables:
        return Transition({})
    objective = np.r_[np.zeros(n), np.ones(n)]
    matrix = coo_matrix((coefficients, (rows, columns)),
                        shape=(len(limits), 2*n)).tocsr()
    bounds.extend([(0., None)] * n)
    future_intervals = None
    constrained = set()
    conflict = None
    while True:
        answer = linprog(objective, A_ub=matrix, b_ub=limits, bounds=bounds, method="highs")
        if answer.status == 2:
            if precision_rows:
                for i, extra in precision_rows:
                    limits[i] += extra
                    limits[i + 1] += extra
                precision_rows.clear()
                continue
            why = "infeasible apron intervals"
            if conflict is not None:
                p, value, lo, hi = conflict
                why += (f" while preserving a future pad near {p}: "
                        f"{value:.4f} m outside [{lo:.4f}, {hi:.4f}] m")
            return Transition({}, why)
        if not answer.success:
            raise RuntimeError(f"foundation transition did not solve: {answer.message}")
        written = {p: float(y) for p, y in zip(variables, answer.x[:n], strict=True)
                   if abs(y - before(p)) > _WRITE_EPS_M}
        if not written or not future:
            return Transition(written)
        if future_intervals is None:
            future_intervals = _future_intervals(variables, before, future, strict_step)
        retry = False
        for i, (lo, hi) in future_intervals.items():
            p = variables[i]
            value = written.get(p)
            if i in constrained or value is None or lo <= value <= hi:
                continue
            lower, upper = bounds[i]
            bounds[i] = lo, hi = max(lo, lower), min(hi, upper)
            if lo > hi:
                return Transition({}, f"future pad and apron bounds do not meet: "
                                      f"[{lo:.4f}, {hi:.4f}] m at {p}", vertex=p)
            conflict = p, value, lo, hi
            constrained.add(i)
            retry = True
        if not retry:
            return Transition(written)
