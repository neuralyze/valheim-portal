"""Paired coast/boat search over explicitly requested seed-derived fine fields."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import lru_cache
import heapq
import math
import os

import numpy as np
from scipy import ndimage


def _source_cell(graph, anchor):
    """The exact allowed source cell used by the road-reach predicate."""
    corr = graph.corr
    ai, aj = corr.cell_of(*anchor)
    source = int(graph.si[ai, aj]), int(graph.sj[ai, aj])
    if (graph.dist[ai, aj] * corr.cell_m > graph.snap_m
            or not graph.ok[source]):
        return None
    return source


def _source_components(graph, anchor, complete):
    """Measured dry components in the router's actual allowed source cell."""
    source = _source_cell(graph, anchor)
    if source is None:
        return ()
    corr, (i, j) = graph.corr, source
    field = corr.fld
    # A fillable corridor cell can have a submerged centre. Its original fine
    # samples, not that centre or the survey's largest island, define its land.
    components = {
        complete.at(field.x0 + col * field.step, field.z0 + row * field.step)
        for row in range(i * corr.dec, (i + 1) * corr.dec)
        for col in range(j * corr.dec, (j + 1) * corr.dec)}
    return tuple(sorted(components - {0}))


def _source_reach(graph, anchor, xs, zs):
    """RoadGraph's exact allowed/snap/strong-component rules, rooted at anchor.

    The largest component is not necessarily the destination island. Reusing its
    label as a ferry test would mark every smaller legitimate destination absent.
    """
    corr = graph.corr
    source = _source_cell(graph, anchor)
    if source is None:
        return np.zeros(xs.shape, dtype=bool)
    target_label = graph.lab[source]
    i = np.rint((zs - corr.z0) / corr.cell_m).astype(int)
    j = np.rint((xs - corr.x0) / corr.cell_m).astype(int)
    inside = (i >= 0) & (j >= 0) & (i < corr.m) & (j < corr.m)
    reached = np.zeros(xs.shape, dtype=bool)
    ii, jj = i[inside], j[inside]
    pi, pj = graph.si[ii, jj], graph.sj[ii, jj]
    reached[inside] = ((graph.dist[ii, jj] * corr.cell_m <= graph.snap_m)
        & graph.ok[pi, pj] & (graph.lab[pi, pj] == target_label))
    return reached


def _water_clearance(field, vessel, radius_m):
    """Build a conservative four-metre mask on this exact measured crop."""
    from settlements import waterfront as WF
    need = WF.VESSELS[vessel]["draught_m"] + WF.KEEL_CLEARANCE_M + WF.BERTH_MARGIN_FLOOR_M
    wet = np.empty(field.heights.shape, dtype=bool)
    if radius_m is not None:
        xs2 = field.world_x(np.arange(field.n)) ** 2
    for first in range(0, field.n, 256):
        last = min(first + 256, field.n)
        heights = field.heights[first:last]
        wet[first:last] = np.isfinite(heights) & (30.0 - heights >= need)
        if radius_m is not None:
            zs2 = field.world_z(np.arange(first, last)) ** 2
            wet[first:last] &= xs2[None, :] + zs2[:, None] <= radius_m**2
    beam = WF.VESSELS[vessel]["hull_w"] / 2 + 0.75
    return _beam_mask(wet, beam)


def _beam_mask(wet, beam):
    """Threshold the distance field without storing a fine-grid distance array."""
    height, width = wet.shape
    coarse_h, coarse_w = (height + 3) // 4, (width + 3) // 4
    out = np.zeros((coarse_h, coarse_w), dtype=bool)
    # A five-sample minimum with constant zero rejects the outer two cells.
    stop_i, stop_j = (height + 1) // 4, (width + 1) // 4
    if stop_i <= 1 or stop_j <= 1:
        return out
    if wet.all():
        # SciPy's all-foreground EDT has one virtual feature at (-1, 0).
        # The minimum in each 5x5 window is at offset (-2, -2).
        rows = np.arange(1, stop_i, dtype=np.float64) * 4 - 1
        cols = np.arange(1, stop_j, dtype=np.float64) * 4 - 2
        for i, row in enumerate(rows, 1):
            out[i, 1:stop_j] = np.sqrt(row * row + cols * cols) >= beam
        return out

    tile = 512
    halo = math.ceil(beam) + 2  # threshold radius plus the five-sample minimum

    def row_band(i):
        ir = min(i + tile, height)
        a, b = max(0, i - halo), min(height, ir + halo)
        for j in range(0, width, tile):
            jr = min(j + tile, width)
            c, d = max(0, j - halo), min(width, jr + halo)
            patch = wet[a:b, c:d]
            target = out[i // 4:(ir + 3) // 4, j // 4:(jr + 3) // 4]
            if patch.all():
                target.fill(True)
            elif patch.any():
                near = ndimage.distance_transform_edt(patch) >= beam
                valid = ndimage.minimum_filter(near, size=5, mode="constant", cval=0)
                target[:] = valid[i-a:ir-a:4, j-c:jr-c:4]

    bands = range(0, height, tile)
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    workers = min(4, available or 1, len(bands)) if wet.size >= 4_000_000 else 1
    if workers == 1:
        for i in bands:
            row_band(i)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in pool.map(row_band, bands):
                pass
    out[0, :] = out[:, 0] = False
    out[stop_i:, :] = out[:, stop_j:] = False
    return out


def _water_route(field, components, start, goal):
    """Propose a measured-water path; the swept-hull gate still decides."""
    step = 4.0
    n, m = components.shape

    def snap(point):
        i = int(round((point[1] - field.z0) / step))
        j = int(round((point[0] - field.x0) / step))
        r = 24  # the existing 96m terminal/hull survey envelope
        rows, cols = np.nonzero(components[max(0, i-r):min(n, i+r+1),
                                          max(0, j-r):min(m, j+r+1)])
        if not len(rows):
            raise ValueError(f"no measured navigable full-beam route cell within 96m of boat {point}")
        rows += max(0, i-r); cols += max(0, j-r)
        k = int(np.argmin((rows-i)**2 + (cols-j)**2))
        return int(rows[k]), int(cols[k])

    source, target = snap(start), snap(goal)
    # Every allowed diagonal has an equivalent two-step cardinal walk
    # (both orthogonal neighbours must be wet). Labels can reject, not route.
    if components[source] != components[target]:
        raise _no_water_route(field, start, goal)
    q = [(0.0, 0.0, source)]
    distances = {source: 0.0}; previous = {}
    while q:
        _, distance, node = heapq.heappop(q)
        if distance != distances.get(node):
            continue
        if node == target:
            path = [node]
            while path[-1] != source:
                path.append(previous[path[-1]])
            return [[field.x0 + j*step, field.z0 + i*step]
                    for i, j in reversed(path)]
        i, j = node
        for di, dj in ((-1, 0), (1, 0), (0, -1), (0, 1),
                       (-1, -1), (-1, 1), (1, -1), (1, 1)):
            ni, nj = i+di, j+dj
            if not (0 <= ni < n and 0 <= nj < m and components[ni, nj]):
                continue
            if di and dj and not (components[i, nj] and components[ni, j]):
                continue
            candidate = distance + step * (math.sqrt(2) if di and dj else 1)
            nxt = ni, nj
            if candidate < distances.get(nxt, math.inf):
                distances[nxt] = candidate; previous[nxt] = node
                heuristic = step * math.hypot(ni-target[0], nj-target[1])
                heapq.heappush(q, (candidate+heuristic, candidate, nxt))
    raise _no_water_route(field, start, goal)


def _no_water_route(field, start, goal):
    return ValueError(f"no measured water route between {start} and {goal} inside complete requested {field.id}")


def _endpoint_plan(site, seed, world):
    boat = site["boat"]
    return dict(terminal_id=site["id"], seed=seed, world=world,
        final_departure=False, boats=[dict(prefab=boat["prefab"],
            pos=[boat["x"], boat["y"], boat["z"]], yaw_deg=boat["yaw"])])


def solve_pair(nodes, fields, search, complete, *, occupied=(), progress=None,
               native_preview=None, pad_keepouts=None):
    """Both endpoint/road populations use component-complete rendered identity.

    Local labels never certify separation; every destination's identity and
    major-landmass area come from the complete measured playable world.
    """
    import shores as S
    import north_transport as NT
    import worldseed
    if native_preview is None:
        from shore_road_preview import NativeShorePreview
        native_preview = NativeShorePreview(pad_keepouts=pad_keepouts)
    source_label = complete.at(*nodes["eastlobe"]["xz"])
    if source_label == 0:
        raise SystemExit("REFUSING ferry: generated east-lobe anchor has no rendered component")
    if not search:
        raise SystemExit("REFUSING ferry-east-isle: this seed's whole-world component survey has no eastern disconnected landmass meeting the existing major-landmass area floor; required east travel remains physically unmet (no tiny-rock or portal substitute)")
    source_req = dict(next(r for r in S.REQUIREMENTS if r["node"] == "ferry-east"))
    failures = []
    propose_water_route = _water_router(complete.field, S.VESSEL, radius_m=complete.radius_m)
    for requirement in search:
        fid = requirement["search_patch"]
        if fid not in fields:
            raise SystemExit(f"REFUSING ferry-east-isle: missing required fine alternative {fid}; rerun field.request_for_seed, never omit this destination")
        field = fields[fid]
        probe = tuple(requirement["probe_xz"])
        S._coverage(field, probe)
        fine_label = int(requirement["rendered_component"])
        if fine_label == source_label:
            failures.append(dict(component=fine_label,
                reason="complete rendered world connects the two shores outside the local search; no disconnected ferry destination"))
            continue
        if (fine_label >= len(complete.area_m2)
                or complete.area_m2[fine_label] < requirement["min_area_m2"]):
            failures.append(dict(component=fine_label, reason="not an actual major rendered landmass"))
            continue
        projected = complete.labels_for(field)
        destination = projected == fine_label
        inland = ndimage.distance_transform_edt(destination)
        ii, jj = np.nonzero(inland >= 25.0)
        xs, zs = field.world_x(jj), field.world_z(ii)
        valid = np.hypot(xs-probe[0], zs-probe[1]) <= S.SEARCH_RADIUS_M
        indices = np.nonzero(valid)[0]
        if not len(indices):
            failures.append(dict(component=fine_label,
                reason="complete rendered destination has no 25m inland road seat in its requested facing-shore envelope"))
            continue
        order = indices[np.argsort(np.hypot(xs[indices]-probe[0], zs[indices]-probe[1]), kind="stable")]
        far_graph = S.geography.RoadGraph(S.F.Field(field.id, field.cx, field.cz,
            field.half, field.step, field.n, field.heights, field.biomes), cls="spur")
        anchors, seen = [], set()
        for k in order:
            ci, cj = far_graph.corr.cell_of(float(xs[k]), float(zs[k]))
            gi, gj = far_graph.si[ci, cj], far_graph.sj[ci, cj]
            if (far_graph.dist[ci, cj]*far_graph.corr.cell_m > far_graph.snap_m
                    or not far_graph.ok[gi, gj]):
                continue
            road_component = int(far_graph.lab[gi, gj])
            if road_component not in seen:
                seen.add(road_component)
                anchors.append((fine_label, (float(xs[k]), float(zs[k]))))
        for fine_label, inland_anchor in anchors:
            far_id = "ferry-eastisle-inland"
            far_nodes = dict(nodes, **{far_id: dict(xz=inland_anchor,
                patch=fid, island=f"ferry-component-{fine_label}",
                kind="extremity", level_y=field.height_at(*inland_anchor))})
            far_req = dict(node="ferry-terminal-eastisle", id="ferry-terminal-eastisle",
                anchor=far_id, kind="jetty", role="ferry_terminal_place",
                cls="spur", width_tiles=2, survey_patch=fid,
                search_center=list(probe))
            src_req = dict(source_req)
            selected = {}
            last = []

            def accept_source(source):
                if not S.clears_sites(source, occupied):
                    return False
                def accept_far(far):
                    if not S.clears_sites(far, [*occupied, source]):
                        return False
                    start = [source["boat"]["x"], source["boat"]["z"]]
                    goal = [far["boat"]["x"], far["boat"]["z"]]
                    plans = {s["id"]: _endpoint_plan(s, worldseed.seed(), worldseed.world())
                             for s in (source, far)}
                    # The proposal changes, not the measured terrain or hull.
                    # Bound the mask cache to this pair rather than the search.
                    surface = S.GeneratedSurface(fields)
                    # Try the shortest chord first; if blocked, search measured
                    # water around the obstacle, then judge its complete sweep.
                    proposals = [[start, goal]]
                    for pass_index in (0, 1):
                        try:
                            route = proposals[0] if pass_index == 0 else propose_water_route(start, goal)
                            pair = dict(id="ferry-east-isle", a=source["id"], b=far["id"],
                                        sea_route=route)
                            proof = NT.measure_passage(pair, plans, fields,
                                                      surface=surface)
                        except (SystemExit, ValueError) as exc:
                            last[:] = [str(exc)]
                            continue
                        source["pair_requirement"] = dict(pair, status="measured", measurement=proof)
                        far["access_anchor"] = dict(node=far_id, xz=list(inland_anchor),
                            patch=fid, island=far_nodes[far_id]["island"], kind="extremity",
                            level_y=far_nodes[far_id]["level_y"])
                        far["destination_component"] = dict(requirement,
                            fine_label=fine_label, inland_anchor_xz=list(inland_anchor))
                        selected.update(source=source, far=far)
                        return True
                    return False
                try:
                    S.solve_site(far_req, far_nodes, fields, component=fine_label,
                                 accept=accept_far, complete=complete,
                                 graph_factory=lambda _field, cls: far_graph,
                                 progress=progress, native_preview=native_preview,
                                 pad_keepouts=pad_keepouts)
                    return True
                except SystemExit as exc:
                    last[:] = [str(exc)]
                    return False
            try:
                S.solve_site(src_req, nodes, fields, accept=accept_source,
                             complete=complete, progress=progress,
                             native_preview=native_preview, pad_keepouts=pad_keepouts)
                return [selected["source"], selected["far"]]
            except SystemExit as exc:
                failures.append(dict(component=fine_label, fine_component=fine_label,
                                     reason=str(exc), last_passage_refusal=last))
    raise SystemExit(f"REFUSING ferry-east-isle: every measured major-landmass/shore/boat/passage alternative failed: {failures}; paired transport requirement retained, not replaced by portal")


def selftest():
    """Constructed physical berth/passage arms using the production hull gate."""
    import shores as S
    import north_transport as NT
    from shore_connectivity import CompleteLand
    import route
    # Two separate fine land components share a fillable coarse source cell.
    # Neither the submerged centre nor a largest-island choice may erase one.
    tiny_h = np.full((41, 41), 20.0, dtype=np.float32)
    tiny_h[20, 20] = tiny_h[23, 23] = 35.0
    tiny = S.W.Field("source-cell", 0, 0, 20.5, 1, 41, tiny_h,
                     np.ones((41, 41), dtype=np.uint8))
    complete = CompleteLand(tiny, 18.0)
    native = S.F.Field(tiny.id, tiny.cx, tiny.cz, tiny.half, tiny.step,
                       tiny.n, tiny.heights, tiny.biomes)
    corr = route.Corridor(native, cell_m=4.0, grade_max=route.GRADE["spur"])
    graph = S.geography.RoadGraph(native, cls="spur",
        forbid=np.zeros((corr.m, corr.m), dtype=bool))
    expected = {complete.at(0.0, 0.0), complete.at(3.0, 3.0)}
    assert len(expected) == 2 and 0 not in expected
    assert complete.at(1.0, 1.0) == 0
    assert _source_components(graph, (1.0, 1.0), complete) == tuple(sorted(expected))
    blocked_graph = S.geography.RoadGraph(native, cls="spur",
        forbid=np.ones((corr.m, corr.m), dtype=bool))
    assert _source_components(blocked_graph, (1.0, 1.0), complete) == ()
    n = 401
    ax = np.arange(n) - 200
    xx, zz = np.meshgrid(ax, ax)
    heights = np.where(abs(xx) >= 70, 34.0, 20.0).astype(np.float32)
    field = S.W.Field("paired-constructed", 0, 0, 200.5, 1, n, heights,
                     np.ones((n, n), dtype=np.uint8))
    surface = S.GeneratedSurface({field.id: field})
    def site(tid, x, yaw):
        return dict(id=tid, boat=dict(prefab=S.VESSEL, x=x, y=30.0, z=0.0, yaw=yaw))
    a, b = site("ferry-terminal-east", -30, 90), site("ferry-terminal-eastisle", 30, 270)
    plans = {s["id"]: _endpoint_plan(s, "constructed", "constructed") for s in (a, b)}
    pair = dict(id="ferry-east-isle", a=a["id"], b=b["id"],
                sea_route=[[-30.0, 0.0], [30.0, 0.0]])
    proof = NT.measure_passage(pair, plans, {field.id: field}, surface=surface)
    assert proof["min_depth_m"] >= proof["required_depth_m"]
    from dataclasses import replace
    shoal = heights.copy()
    shoal[(abs(xx) < 8) & (abs(zz) < 25)] = 29.0
    blocked = replace(field, heights=shoal)
    try:
        NT.measure_passage(pair, plans, {field.id: blocked},
                           surface=S.GeneratedSurface({field.id: blocked}))
    except SystemExit as exc:
        assert "blocked" in str(exc)
    else:
        raise AssertionError("paired boats hid a grounded full-hull voyage")
    proposal = water_route(blocked, (-30, 0), (30, 0), S.VESSEL)
    assert proposal and any(abs(p[1]) >= 25 for p in proposal)
    # Both boats without a measured connected route never satisfy the contract.
    try:
        S.require_pairs([dict(a, pair_requirement=dict(pair, status="required")), b])
    except SystemExit:
        pass
    else:
        raise AssertionError("unmeasured ferry pair authorized")
    print("paired shore physical geometry regressions passed")
    return 0


def water_route(field, start, goal, vessel, *, radius_m=None):
    """Propose one route on already complete measured coverage."""
    return _water_router(field, vessel, radius_m=radius_m)(start, goal)


def _water_router(field, vessel, *, radius_m):
    """Reuse exact crop masks within one solve on immutable measured terrain.

    Keep crop origin and extent in the key: both the sampling phase and the
    conservative edge filter change across crops. Keep only the coarse
    component grid, never fine distance arrays or endpoint verdicts.
    """
    @lru_cache(maxsize=8)
    def crop(i0, j0, n):
        view = replace(field, cx=field.x0+j0+(n-1)/2,
            cz=field.z0+i0+(n-1)/2, half=n/2, n=n,
            heights=field.heights[i0:i0+n, j0:j0+n],
            biomes=field.biomes[i0:i0+n, j0:j0+n])
        components, _ = ndimage.label(_water_clearance(view, vessel, radius_m))
        return view, components

    def propose(start, goal):
        padding = 128.0
        while True:
            j0 = max(0, int(math.floor((min(start[0], goal[0])-padding-field.x0))))
            i0 = max(0, int(math.floor((min(start[1], goal[1])-padding-field.z0))))
            j1 = min(field.n-1, int(math.ceil((max(start[0], goal[0])+padding-field.x0))))
            i1 = min(field.n-1, int(math.ceil((max(start[1], goal[1])+padding-field.z0))))
            n = min(field.n, max(j1-j0+1, i1-i0+1))
            j0, i0 = min(j0, field.n-n), min(i0, field.n-n)
            try:
                view, components = crop(i0, j0, n)
                return _water_route(view, components, start, goal)
            except ValueError:
                if n == field.n:
                    raise
                padding *= 2

    return propose
