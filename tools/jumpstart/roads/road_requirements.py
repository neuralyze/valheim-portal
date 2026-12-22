"""Authored road obligations resolved over admitted native ground and real decks."""
from __future__ import annotations

import hashlib
import heapq
import math


def inventory(spec):
    """Retain removed edges as denominator evidence, not invented terrain."""
    edges = [dict(e) for e in spec.EDGES]
    excluded = {}
    for item in spec.FOREIGN_EDGES:
        e = item['edge']
        edges.append(dict(e))
        excluded[e['id']] = spec.NO_ROAD.get(e['id'], 'foreign measured nodes')
    for e in spec.UNREACHABLE_EDGES:
        edges.append(dict(e))
        excluded[e['id']] = spec.NO_ROAD.get(e['id'], 'absent measured nodes')
    ids = [e['id'] for e in edges]
    if len(ids) != len(set(ids)):
        raise ValueError('duplicate authored road requirement ID')
    return edges, excluded


def approaches(selected, nodes, crossings, widths):
    """Declare every legal same-island endpoint/bank alternative before anchors.

    Physical pair/class identity is independent of authored direction. No geometry
    here admits a line: every returned edge must pass the ordinary native router.
    """
    banks = {c[s]['node'] for c in crossings for s in ('bank_a', 'bank_b')
             if c.get(s, {}).get('node') in nodes}
    pairs = {}
    for e in selected:
        if nodes[e['a']]['island'] == nodes[e['b']]['island']:
            continue
        terminals = banks | {e['a'], e['b']}
        for a in sorted(terminals):
            for b in sorted(terminals):
                if a >= b or nodes[a]['island'] != nodes[b]['island']:
                    continue
                if a not in banks and b not in banks:
                    continue
                width = float(e.get('width_m') or widths[e['cls']])
                key = (a, b, e['cls'], str(width))
                digest = hashlib.sha256('\0'.join(key).encode()).hexdigest()[:20]
                row = dict(id='approach-' + digest, a=a, b=b, cls=e['cls'],
                           pri=e['pri'], width_m=width, requirement_approach=True,
                           patch=nodes[a]['patch'])
                if key not in pairs or row['pri'] < pairs[key]['pri']:
                    pairs[key] = row
    return [pairs[k] for k in sorted(pairs)]


def authored_population(spec):
    """Consumer normalization of the complete, unfiltered source inventory."""
    from crossing_contract import WIDTH_M
    edges, _excluded = inventory(spec)
    return [dict(id=e['id'], **{'from': e['a'], 'to': e['b']},
                 cls=e['cls'], width_m=float(e.get('width_m') or WIDTH_M[e['cls']]), pri=e['pri'])
            for e in edges]


def class_adequate(actual, required):
    """Existing native grade classes, in increasing permitted steepness."""
    from route import GRADE
    return actual in GRADE and required in GRADE and GRADE[actual] <= GRADE[required]


def measure_ground_grade(segment: dict) -> float | None:
    """Measure the final station profile, not the selected rung or rounded summary."""
    nodes, heights, bridge = (segment.get(key) for key in ('nodes', 'profile_y', 'is_bridge'))
    if not all(isinstance(values, (list, tuple)) for values in (nodes, heights, bridge)):
        return None
    if not (len(nodes) == len(heights) == len(bridge) >= 2):
        return None
    worst = 0.0
    try:
        x0, z0 = nodes[0]
        y0, deck0 = heights[0], bridge[0]
        if not math.isfinite(y0) or not isinstance(deck0, bool):
            return None
        for i in range(1, len(nodes)):
            x1, z1 = nodes[i]
            y1, deck1 = heights[i], bridge[i]
            run = math.hypot(x1 - x0, z1 - z0)
            if not (run > 0 and math.isfinite(run) and math.isfinite(y1)
                    and isinstance(deck1, bool)):
                return None
            if not (deck0 or deck1):
                worst = max(worst, abs(y1 - y0) / run)
            x0, z0, y0, deck0 = x1, z1, y1, deck1
    except (TypeError, ValueError, OverflowError):
        return None
    return worst if math.isfinite(worst) else None


def ground_grade_refusal(measured: float | None, required: str) -> str | None:
    from route import GRADE
    limit = GRADE.get(required)
    if measured is None or limit is None:
        return 'missing or invalid emitted ground grade evidence'
    # Match the numerical tolerance of the native profile judgement.
    if measured > limit + 1e-6:
        return f'emitted ground grade {100 * measured:.6g}% > {100 * limit:.6g}%'
    return None


def unpadded_resnap_refusal(seg: dict, *, emitted_nodes=None) -> str | None:
    """An emergency search snap is not the named terminal's level footprint.

    A pad has its own arrival gate. An owned bridge connector must reach
    the requested bank itself; its first eligible grid cell is inland.
    """
    reach = seg.get("terminal_reach")
    if reach is None:
        return None
    from route import footprint_half_m

    try:
        side, index = {"start": ("from", 0), "goal": ("to", -1)}[reach["end"]]
        node = seg[side]
        if reach["node"] != node:
            return "re-snapped terminal no longer names this road end"
        arrivals = seg.get("pad_edge", {}).get("arrival", {}).get("ends", {})
        if arrivals.get(node, {}).get("pads"):
            return None
        nodes = seg["nodes"] if emitted_nodes is None else emitted_nodes
        target = reach["snapped_xz"]
        owner = (seg.get("terminal_owners") or {}).get("a" if index == 0 else "b")
        if owner and owner.get("node") == node and owner.get("crossing_id"):
            if math.dist(owner["bank_xz"], reach["requested_xz"]) <= 1e-6:
                target = owner["bank_xz"]
        gap = math.dist(target, nodes[index])
        limit = footprint_half_m(float(seg["width_m"]))
    except (KeyError, TypeError, ValueError, IndexError):
        return "missing or invalid re-snapped terminal footprint evidence"
    if not math.isfinite(gap) or not math.isfinite(limit) or limit <= 0:
        return "missing or invalid re-snapped terminal footprint evidence"
    if gap > limit + 1e-6:
        return (f"{node}: re-snapped road ends {gap:.2f} m from its original "
                f"contact (level reach {limit:g} m)")
    return None


def resolve(authored, selected_ids, excluded, segments, crossings, widths,
            served_nodes, deck_width, *, only=(), pri=(), no_road=None,
            failures=(), refusal_of=None):
    """Resolve ordered directional parts AFTER final joint/water closure.

    PLANNED is necessary plan resolution, never construction/save admission.
    Widths come from the physical road and actual declared deck handoffs.
    """
    selected_ids = set(selected_ids)
    failure_by_id = {r['id']: r.get('why', r.get('error', 'native refusal'))
                     for r in failures}
    physical = []
    handoffs = {}
    for seg in segments:
        refusal = refusal_of(seg) if refusal_of is not None else None
        if refusal is not None:
            failure_by_id[seg['id']] = refusal
            continue
        if (seg.get('residual_infeasible')
                or seg.get('verdict') == 'REFUSED' or seg.get('status') == 'REFUSED'
                or seg.get('terminal_profile_refusal', {}).get('verdict') == 'REFUSED'):
            failure_by_id[seg['id']] = 'native physical/profile refusal'
            continue
        if seg.get('rejected') or seg.get('writer_water', {}).get('final_verdict') == 'REFUSED':
            continue
        if seg.get('junction_datum', {}).get('verdict') == 'REFUSED':
            continue
        if seg.get('census', {}).get('verdict') == 'PROVISIONAL':
            continue
        if refusal := unpadded_resnap_refusal(seg):
            failure_by_id[seg['id']] = refusal
            continue
        served = set(served_nodes(seg))
        a, b = seg['from'], seg['to']
        if a not in served or b not in served:
            continue
        width = float(seg.get('width_m', widths[seg['cls']]))
        grade = measure_ground_grade(seg)
        if grade is None:
            failure_by_id[seg['id']] = 'missing or invalid emitted ground grade evidence'
            continue
        physical.append((seg, a, b, width, grade))
        for n in (a, b):
            handoffs.setdefault(n, set()).add(width)
    decks = []
    for c in crossings:
        if c.get('status') != 'declared' or c.get('owner') != 'Crossings':
            continue
        a, b = (c[s]['node'] for s in ('bank_a', 'bank_b'))
        width = deck_width({n: handoffs[n] for n in (a, b) if n in handoffs})
        if a not in handoffs or b not in handoffs or width is None:
            continue
        decks.append((c, a, b, float(width)))
    rows = []
    for e in authored:
        row = dict(id=e['id'], **{'from': e['a'], 'to': e['b']},
                   cls=e['cls'], width_m=float(e.get('width_m') or widths[e['cls']]), pri=e['pri'],
                   status='REFUSED', parts=[])
        rows.append(row)
        if e['id'] in excluded:
            row['why'] = excluded[e['id']]
            continue
        if e['id'] not in selected_ids:
            row['why'] = 'unselected by --only/--pri; explicit partial-run debt'
            continue
        adj = {}
        grade_refusals = {}
        def add(a, b, part, cost):
            adj.setdefault(a, []).append((b, part, cost))
        for seg, a, b, width, grade in physical:
            if width < row['width_m'] or not class_adequate(seg['cls'], e['cls']):
                continue
            if reason := ground_grade_refusal(grade, e['cls']):
                grade_refusals[seg['id']] = reason
                continue
            new = int(seg['id'].startswith('approach-'))
            for u, v, reverse in ((a, b, False), (b, a, True)):
                add(u, v, dict(kind='road', id=seg['id'], **{'from': u, 'to': v},
                               reverse=reverse), (new, float(seg['length_m'])))
        for c, a, b, width in decks:
            if width < row['width_m']:
                continue
            for u, v in ((a, b), (b, a)):
                add(u, v, dict(kind='declared_crossing', id=c['crossing_id'],
                               **{'from': u, 'to': v}), (0, float(c['span_m'])))
        heap = [(0, 0.0, (), e['a'], [])]
        best = {}
        while heap:
            new, length, tie, node, parts = heapq.heappop(heap)
            score = (new, length, tie)
            if node in best:
                continue
            best[node] = score
            if node == e['b']:
                row.update(status='PLANNED', parts=parts)
                break
            for dest, part, cost in sorted(adj.get(node, []), key=lambda x: (x[0], x[1]['id'])):
                if dest not in best:
                    heapq.heappush(heap, (new + cost[0], length + cost[1],
                                         tie + (part['id'] + ':' + dest,), dest,
                                         parts + [part]))
        if row['status'] == 'REFUSED':
            refusals = failure_by_id | grade_refusals
            row['why'] = refusals.get(e['id'],
                'no admitted adequate-width physical ground/deck path; missing, unserved or refused parts')
            row['physical_refusals'] = dict(sorted(refusals.items()))
    scope = dict(complete=not (only or pri), basis='complete_unfiltered_authored_population',
                 only=list(only or ()), pri=list(pri or ()),
                 authored_ids=[e['id'] for e in authored], selected_ids=sorted(selected_ids),
                 excluded_inputs=[dict(id=k, why=v) for k, v in sorted(excluded.items())],
                 no_road=dict(no_road or {}))
    return rows, scope


def complete_approaches(selected, nodes, crossings, widths, *,
                        prepared, resolve_current, route, close):
    """Exhaust finite, predeclared candidates against FINAL native admission.

    A reused path can disappear in joint/water closure. Re-resolve only after
    that same closure, route every still-untried alternative for the resulting
    debt, and close the combined native population again. No retry counter or
    initial PLANNED result can hide an untried bank.
    Recomputed candidates select IDs only. Route the rows prepared before
    anchors so field bindings and refusals survive final native closure.
    """
    by_id = {edge['id']: edge for edge in prepared}
    attempted = set()
    while True:
        close()
        rows = resolve_current()
        pending = {r['id'] for r in rows if r['status'] == 'REFUSED'}
        candidates = approaches([e for e in selected if e['id'] in pending],
                                nodes, crossings, widths)
        untried = [e for e in candidates if e['id'] not in attempted]
        if not untried:
            return rows
        for edge in untried:
            attempted.add(edge['id'])
            route(by_id[edge['id']])
