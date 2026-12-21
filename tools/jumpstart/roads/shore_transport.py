"""Paired coast/boat search over explicitly requested seed-derived fine fields."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import copy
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


def _ranked_component_anchors(graph, xs, zs, order):
    """Select first ranks by exact native snap; return None for scalar input."""
    import route

    corr = graph.corr
    if (type(corr) is not route.Corridor or "cell_of" in vars(corr)
            or any(type(v) is not np.ndarray or v.ndim != 1 for v in (xs, zs, order))
            or xs.dtype != np.float64 or zs.dtype != np.float64
            or len(xs) != len(zs) or order.dtype.kind not in "iu"):
        return None
    if np.any((order < -len(xs)) | (order >= len(xs))):
        return None
    # Corridor.cell_of uses nearest-even rounding, including on half cells.
    i = np.rint((zs[order] - corr.z0) / corr.cell_m)
    j = np.rint((xs[order] - corr.x0) / corr.cell_m)
    if not np.all((0 <= i) & (i < corr.m) & (0 <= j) & (j < corr.m)):
        return None  # Keep the scalar exception at its original rank.
    i, j = i.astype(np.intp), j.astype(np.intp)
    pi, pj = graph.si[i, j], graph.sj[i, j]
    covered = np.flatnonzero(~(graph.dist[i, j] * corr.cell_m > graph.snap_m)
                             & graph.ok[pi, pj])
    labels = graph.lab[pi[covered], pj[covered]]
    _, first = np.unique(labels, return_index=True)
    return order[covered[np.sort(first)]]


def _scalar_component_anchors(graph, xs, zs, order):
    seen = set()
    for k in order:
        xy = float(xs[k]), float(zs[k])
        cell = _source_cell(graph, xy)
        if cell is not None:
            component = int(graph.lab[cell])
            if component not in seen:
                seen.add(component)
                yield xy


def _destination_anchors(graph, protected_graph, xs, zs, order):
    """Keep the original ranked anchors, then add newly split components."""
    emitted = set()
    graphs = (graph,) if protected_graph is graph else (graph, protected_graph)
    for candidate_graph in graphs:
        ranks = _ranked_component_anchors(candidate_graph, xs, zs, order)
        candidates = (_scalar_component_anchors(candidate_graph, xs, zs, order)
                      if ranks is None else ((float(xs[k]), float(zs[k])) for k in ranks))
        for xy in candidates:
            if xy not in emitted:
                emitted.add(xy)
                yield xy


def _inland_access(graph, protected_graph, xs, zs, order, roots):
    """Try short lowland exits, then every original component-wide search.

    The caller already measured the 25 m inland setback and survey radius.
    A local proposal is not a new component or an accepted road.
    """
    import route
    from scipy.spatial import cKDTree

    field = graph.corr.fld
    points = np.column_stack((xs[order], zs[order]))
    j, i = np.rint((points - [field.x0, field.z0]) / field.step).astype(int).T
    heights = field.h[i, j]
    # Prefer modest climbs on the first 25 m beyond the landing.
    seats = points[(heights >= 30.6) & (heights < 31. + 25.*route.GRADE['spur'])]
    if len(seats) and roots:
        distances, nearest = cKDTree(seats).query(roots, distance_upper_bound=50.)
        labels = _root_labels(graph, *np.asarray(roots).T)
        for k in np.flatnonzero(np.isfinite(distances)):
            anchor = tuple(seats[nearest[k]].tolist())
            cell = _source_cell(graph, anchor)
            if cell is not None and labels[k] == graph.lab[cell]:
                yield anchor, roots[k]
    for anchor in _destination_anchors(graph, protected_graph, xs, zs, order):
        yield anchor, None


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
    source = _source_cell(graph, anchor)
    if source is None:
        return np.zeros(xs.shape, dtype=bool)
    return _root_labels(graph, xs, zs) == graph.lab[source]


def _root_labels(graph, xs, zs):
    """Allowed snapped road component per root; zero is a valid label."""
    corr = graph.corr
    i = np.rint((zs - corr.z0) / corr.cell_m).astype(int)
    j = np.rint((xs - corr.x0) / corr.cell_m).astype(int)
    inside = (i >= 0) & (j >= 0) & (i < corr.m) & (j < corr.m)
    labels = np.full(xs.shape, -1, dtype=np.intp)
    ii, jj = i[inside], j[inside]
    pi, pj = graph.si[ii, jj], graph.sj[ii, jj]
    allowed = (graph.dist[ii, jj] * corr.cell_m <= graph.snap_m) & graph.ok[pi, pj]
    labels[inside] = np.where(allowed, graph.lab[pi, pj], -1)
    return labels


def _vessel_clearance(vessel):
    from settlements import waterfront as WF
    ship = WF.VESSELS[vessel]
    depth = ship["draught_m"] + WF.KEEL_CLEARANCE_M + WF.BERTH_MARGIN_FLOOR_M
    return depth, ship["hull_w"] / 2 + 0.75


def _water_clearance(field, vessel, radius_m, *, turn_radius=0.):
    """Build a conservative four-metre mask on this exact measured crop."""
    need, beam = _vessel_clearance(vessel)
    beam = max(beam, turn_radius)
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
    return _beam_mask(wet, beam)


def _clearance_patch(wet, beam):
    if wet.all():
        return True
    if not wet.any():
        return False
    near = ndimage.distance_transform_edt(wet) >= beam
    return ndimage.minimum_filter(near, size=5, mode="constant", cval=0)


def _clearance_bands(n, bands, work):
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count()
    workers = min(4, available or 1, len(bands)) if n >= 4_000_000 else 1
    if workers <= 1:
        for band in bands:
            work(band)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in pool.map(work, bands):
                pass


def _all_wet_clearance(out, stop_i, stop_j, beam):
    # SciPy's all-foreground EDT has a virtual dry sample at (-1, 0).
    # The minimum in each 5x5 window is at offset (-2, -2).
    cols = np.arange(1, stop_j, dtype=np.float64) * 4 - 2
    for i in range(1, stop_i):
        row = i * 4 - 1
        out[i, 1:stop_j] = np.sqrt(row * row + cols * cols) >= beam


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
        _all_wet_clearance(out, stop_i, stop_j, beam)
        return out

    tile = 512
    halo = math.ceil(beam) + 2  # threshold radius plus the five-sample minimum

    def row_band(i):
        ir = min(i + tile, height)
        a, b = max(0, i - halo), min(height, ir + halo)
        for j in range(0, width, tile):
            jr = min(j + tile, width)
            c, d = max(0, j - halo), min(width, jr + halo)
            valid = _clearance_patch(wet[a:b, c:d], beam)
            target = out[i // 4:(ir + 3) // 4, j // 4:(jr + 3) // 4]
            if isinstance(valid, bool):
                target.fill(valid)
            else:
                target[:] = valid[i-a:ir-a:4, j-c:jr-c:4]

    _clearance_bands(wet.size, range(0, height, tile), row_band)
    out[0, :] = out[:, 0] = False
    out[stop_i:, :] = out[:, stop_j:] = False
    return out


class _SharedClearance:
    """Solve-local, phase-independent tile reuse on one immutable 1 m field."""

    tile = 512

    def __init__(self, field, vessel, radius_m, *, turn_radius=0.):
        self.heights = field.heights
        self.need, self.beam = _vessel_clearance(vessel)
        self.beam = max(self.beam, turn_radius)
        self.halo = math.ceil(self.beam) + 2
        self.tiles = {}
        self.radius_sq = None if radius_m is None else radius_m ** 2
        if radius_m is not None:
            self.x_sq = field.world_x(np.arange(field.n)) ** 2
            self.z_sq = field.world_z(np.arange(field.n)) ** 2

    def _wet(self, a, b, c, d):
        ht = self.heights[a:b, c:d]
        wet = np.isfinite(ht) & (30.0 - ht >= self.need)
        if self.radius_sq is not None:
            wet &= self.z_sq[a:b, None] + self.x_sq[None, c:d] <= self.radius_sq
        return wet

    def mask(self, i0, j0, n):
        stop = (n + 1) // 4
        result = np.zeros(((n + 3) // 4,) * 2, dtype=bool)
        if stop <= 1:
            return result
        # An entirely wet crop has the original EDT virtual dry sample,
        # unlike an all-wet tile within an otherwise mixed crop.
        i1, j1 = i0 + n, j0 + n
        if all(self._wet(a, min(a + 64, i1), j0, j1).all()
               for a in range(i0, i1, 64)):
            _all_wet_clearance(result, stop, stop, self.beam)
            return result

        tile, halo = self.tile, self.halo
        world = len(self.heights)
        top, bottom = i0 + 4, i0 + stop * 4
        left, right = j0 + 4, j0 + stop * 4

        def band(y):
            yt = min(y + tile, world)
            i, ir = max(top, y + (i0-y) % 4), min(bottom, yt)
            a, b = max(0, y - halo), min(world, yt + halo)
            for x in range(left // tile * tile, right, tile):
                xt = min(x + tile, world)
                j, jr = max(left, x + (j0-x) % 4), min(right, xt)
                c, d = max(0, x - halo), min(world, xt + halo)
                dest = result[(i-i0)//4:(ir-i0+3)//4, (j-j0)//4:(jr-j0+3)//4]
                if not dest.size:
                    continue
                if i0 <= a and b <= i1 and j0 <= c and d <= j1:
                    # Only cache tiles with their full halo in the crop.
                    # A one-bit fine mask serves all sixteen sampling phases.
                    key = (y, x)
                    if key not in self.tiles:
                        valid = _clearance_patch(self._wet(a, b, c, d), self.beam)
                        self.tiles[key] = valid if isinstance(valid, bool) else np.packbits(
                            valid[y-a:yt-a, x-c:xt-c], axis=1, bitorder="little")
                    packed = self.tiles[key]
                    if isinstance(packed, bool):
                        dest.fill(packed)
                    else:
                        cols = np.arange(j-x, jr-x, 4)
                        dest[:] = (packed[i-y:ir-y:4, cols//8] >> (cols % 8)) & 1
                else:
                    a0, c0 = max(i0, a), max(j0, c)
                    valid = _clearance_patch(self._wet(a0, min(i1, b), c0, min(j1, d)),
                                             self.beam)
                    if isinstance(valid, bool):
                        dest.fill(valid)
                    else:
                        dest[:] = valid[i-a0:ir-a0:4, j-c0:jr-c0:4]

        _clearance_bands(n*n, range(top // tile * tile, bottom, tile), band)
        return result


class _WaterRouteRefusal(ValueError):
    """The measured proposal grid has no navigable path for this pair."""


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
            raise _WaterRouteRefusal(f"no measured navigable full-beam route cell within 96m of boat {point}")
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
    return _WaterRouteRefusal(f"no measured water route between {start} and {goal} inside complete requested {field.id}")


def _endpoint_plan(site, seed, world):
    boat = site["boat"]
    return dict(terminal_id=site["id"], seed=seed, world=world,
        final_departure=False, boats=[dict(prefab=boat["prefab"],
            pos=[boat["x"], boat["y"], boat["z"]], yaw_deg=boat["yaw"])])


_BERTH_ENVELOPE_M = 96
_BERTH_LEAD_LENGTHS_M = (4, 8, 12, 16, 24, 32, 48, 64, 80, 96)


def _heading(a, b):
    return math.degrees(math.atan2(b[0] - a[0], b[1] - a[1])) % 360


def _berth_connector(boat, surface, *, departure, solid_contact=None):
    """Reuse exact lead and pose checks across retries at one measured berth."""
    import north_transport as NT

    berth = [boat["x"], boat["z"]]
    yaw, vessel = boat["yaw"], boat["prefab"]

    @lru_cache(maxsize=8192)
    def pose_clear(x, z, bearing):
        return NT._hull_usable(surface.hull_depths(bearing, x, z, vessel), vessel)

    def stations_clear(points, first, last):
        previous = None
        for point, bearing in NT._route_stations(points, first, last):
            if not pose_clear(*point, bearing):
                return False
            if solid_contact is not None:
                pose = (*point, bearing)
                if previous != pose and solid_contact(previous or pose, pose) is not None:
                    return False
                previous = pose
        return True

    @lru_cache(maxsize=1)
    def measured_leads():
        leads = []
        for offset in range(-180, 180, 5):
            angle = (yaw + offset) % 360
            radians = math.radians(angle)
            sign = 1 if departure else -1
            ux, uz = sign * math.sin(radians), sign * math.cos(radians)
            for length in _BERTH_LEAD_LENGTHS_M:
                lead = [berth[0] + ux * length, berth[1] + uz * length]
                if departure:
                    clear = stations_clear((berth, lead), yaw, angle)
                else:
                    clear = stations_clear((lead, berth), angle, yaw)
                if clear:
                    leads.append((-length, abs(offset), -angle, lead))
        return sorted(leads)

    def joins(route, *, longest=False):
        leads = measured_leads()
        if not leads:
            return
        if longest:
            # Try the longest measured lead per heading first. The caller can
            # still fall back to every measured lead length.
            by_heading = {}
            for row in leads:
                by_heading.setdefault(row[2], row)
            leads = by_heading.values()
        indices = range(len(route)-1) if departure else range(len(route)-1, 0, -1)
        for i in indices:
            join = route[i]
            if math.dist(join, berth) > _BERTH_ENVELOPE_M:
                break
            adjacent = route[i+1 if departure else i-1]
            if adjacent == join:
                continue
            for _, _, _, lead in leads:
                if departure:
                    clear = stations_clear((berth, lead, join), yaw, _heading(join, adjacent))
                else:
                    clear = stations_clear((join, lead, berth), _heading(adjacent, join), yaw)
                if clear:
                    yield i, lead

    return joins


def _measure_pair(source, far, fields, surface, plans, propose, *,
                  solid_contact=None, join_both=False, try_alternate=None):
    """Prefer the original proposals; repair blocked berth approaches last."""
    import north_transport as NT

    a, b = source["boat"], far["boat"]
    start, goal = [a["x"], a["z"]], [b["x"], b["z"]]
    pair = dict(id="ferry-east-isle", a=source["id"], b=far["id"])
    connectors = {}

    def joins(departure, route, *, longest=False):
        if departure not in connectors:
            connectors[departure] = _berth_connector(
                a if departure else b, surface, departure=departure, solid_contact=solid_contact)
        return connectors[departure](route, longest=longest)

    def measure(route):
        proposal = dict(pair, sea_route=route)
        return proposal, NT.measure_passage(proposal, plans, fields, surface=surface,
                                            solid_contact=solid_contact)

    def repaired(route, refusal, used=()):
        # A local connector cannot repair an offshore failure. Each end can
        # change once in any proposal, avoiding loops between two bad berths.
        for departure, berth in ((False, goal), (True, start)):
            if departure in used or math.dist(refusal.position, berth) > _BERTH_ENVELOPE_M:
                continue
            for i, lead in joins(departure, route):
                candidate = ([start, lead, *route[i:]] if departure else
                             [*route[:i+1], lead, goal])
                try:
                    return measure(candidate)
                except NT.PassageRefusal as exc:
                    answer = repaired(candidate, exc, (*used, departure))
                    if answer is not None:
                        return answer
        return None

    try:
        return measure([start, goal])
    except NT.PassageRefusal:
        pass
    route = propose(start, goal)
    try:
        return measure(route)
    except NT.PassageRefusal as exc:
        if try_alternate is not None:
            alternative = try_alternate(exc)
            if alternative is not None:
                return alternative
        if join_both:
            # A differently faced berth can require changing both connectors.
            # Check independent local joins before a full expensive voyage.
            outgoing = [(math.dist(route[i], lead), i, lead)
                        for i, lead in joins(True, route, longest=True)]
            incoming = [(math.dist(route[i], lead), i, lead)
                        for i, lead in joins(False, route, longest=True)]
            incoming.sort()

            def routes_from(d, i, x):
                return ((d+e, i, j, x, y) for e, j, y in incoming if i < j)

            ranked = heapq.merge(*(routes_from(*row) for row in outgoing),
                                 key=lambda row: row[0])
            for _, i, j, x, y in ranked:
                try:
                    return measure([start, x, *route[i:j+1], y, goal])
                except NT.PassageRefusal:
                    continue
        answer = repaired(route, exc)
        if answer is not None:
            return answer
        raise


def _dock_contact(source, far, surface):
    """Use the same emitted parts that passed each selected berth's foundation gate."""
    import shores as S
    from shore_solids import voyage_contact

    @lru_cache(maxsize=1)
    def checker():
        bed = S.A.Bed.applied(lambda x, z: surface.at(x, z)[0],
                              "seed-scoped measured generated Heightmap")
        pieces = ((site["id"], S.waterfront_pieces(site, bed, level_y=S.deck_level(site)))
                  for site in (source, far))
        return voyage_contact(pieces, source["boat"], hulls=S.WF.measured_hulls(surface))

    def contact(a, b):
        return checker()(a, b)

    return contact


def _reverse_arrival(site, surface, occupied, *, offset=0.):
    """Offer the opposite facing only at a clear, measured arrival berth."""
    import north_transport as NT
    import shores as S
    from shore_solids import boat_clearance

    boat = dict(site["boat"], yaw=(site["boat"]["yaw"] + 180) % 360)
    if offset:
        ux, uz = S.A._unit(site["bearing"])
        boat["x"] = float(S.A.fmt(boat["x"] + offset * ux))
        boat["z"] = float(S.A.fmt(boat["z"] + offset * uz))
        boat["bed_y"] = surface.at(boat["x"], boat["z"])[0]
    depths = surface.hull_depths(boat["yaw"], boat["x"], boat["z"], boat["prefab"])
    if not NT._hull_usable(depths, boat["prefab"]):
        return None
    bed = S.A.Bed.applied(lambda x, z: surface.at(x, z)[0],
                          "seed-scoped measured generated Heightmap")
    pieces = S.waterfront_pieces(site, bed, level_y=S.deck_level(site))
    clearance = boat_clearance(pieces, boat, hulls=S.WF.measured_hulls(surface))
    if not clearance["ok"]:
        return None
    boat.update(berth_depth_m=depths[0], hull_samples=depths[3], connected=depths[2])
    alternate = dict(site, boat=boat, boat_clearance=clearance,
                     occupied_bounds=S.occupied_bounds(pieces, boat))
    return alternate if S.clears_sites(alternate, occupied) else None


def _fairway_arrival(source, far, surface, occupied, propose, radius, measure):
    """Leave and approach parallel to the pier; make the turns in open water."""
    from north_transport import PassageRefusal

    def lead(site):
        boat = site["boat"]
        angle = math.radians(site["bearing"])
        run = min(_BERTH_ENVELOPE_M, 8 * math.ceil(3 * radius / 8))
        return [boat["x"] + math.sin(angle) * run, boat["z"] + math.cos(angle) * run]

    start = lead(source)
    # The regular berth is 60% along the jetty. Keep the boarding point
    # alongside the same deck, with at least one full deck tile beyond it.
    angle = math.radians(far["bearing"])
    along = ((far["boat"]["x"] - far["root"][0]) * math.sin(angle)
             + (far["boat"]["z"] - far["root"][1]) * math.cos(angle))
    for offset in range(0, math.floor(far["length_m"] - along) - 1, 2):
        arrival = _reverse_arrival(far, surface, occupied, offset=offset)
        if arrival is None:
            continue
        end = lead(arrival)
        try:
            channel = propose(start, end)
            # Replace the snapped cells within a turning radius of either
            # lead. The entire replacement is checked, including both turns.
            trim = math.ceil(radius / 4.)
            return arrival, measure(arrival, [start, *channel[trim:-trim], end])
        except (_WaterRouteRefusal, PassageRefusal):
            continue
    return None


def _measure_docked_pair(source, far, fields, surface, occupied, propose, seed, world,
                         *, fairway=None):
    """Retain the structural pose unless a new boat facing passes a full voyage."""
    import north_transport as NT

    # Connector retries traverse the same offshore channel. Cache only exact
    # poses and directed spans within this pair, never across terrain or docks.
    depths = lru_cache(maxsize=16384)(surface.hull_depths)
    surface = copy(surface)
    surface.hull_depths = depths
    contact = lru_cache(maxsize=16384)(_dock_contact(source, far, surface))
    nominal = None
    destination = far

    def propose_once(start, goal):
        nonlocal nominal
        if nominal is None:
            nominal = propose(start, goal)
        return nominal

    def endpoint_plans(arrival):
        return {s["id"]: _endpoint_plan(s, seed, world) for s in (source, arrival)}

    def try_alternate(exc):
        nonlocal destination
        if fairway is not None:
            def measure(arrival, route):
                pair = dict(id="ferry-east-isle", a=source["id"], b=arrival["id"], sea_route=route)
                return pair, NT.measure_passage(pair, endpoint_plans(arrival), fields,
                                                surface=surface, solid_contact=contact)

            repaired = _fairway_arrival(source, far, surface, [*occupied, source],
                                         *fairway, measure)
            if repaired is not None:
                destination, answer = repaired
                return answer
        # Reversing at the same berth cannot fix an offshore obstruction.
        if all(math.dist(exc.position, (s["boat"]["x"], s["boat"]["z"])) > _BERTH_ENVELOPE_M
               for s in (source, far)):
            return None
        alternate = _reverse_arrival(far, surface, [*occupied, source])
        if alternate is None:
            return None
        try:
            answer = _measure_pair(source, alternate, fields, surface, endpoint_plans(alternate),
                                   propose_once, solid_contact=contact, join_both=True)
        except NT.PassageRefusal:
            return None
        destination = alternate
        return answer

    pair, proof = _measure_pair(source, far, fields, surface, endpoint_plans(far), propose_once,
                               solid_contact=contact, try_alternate=try_alternate)
    return destination, pair, proof


class _FerryCoast:
    """Order proposals, never certify passage or discard an inland sea."""

    def __init__(self, complete, vessel):
        field = complete.field
        need, beam = _vessel_clearance(vessel)
        stride = max(1, round(4. / field.step))
        self.pitch = stride * field.step
        self.origin = np.array([field.x0, field.z0])
        wet = field.heights[::stride, ::stride] <= 30. - need
        axis = np.arange(0, field.n, stride)
        x2 = field.world_x(axis)**2
        z2 = field.world_z(axis)**2
        for start in range(0, len(axis), 256):
            wet[start:start+256] &= z2[start:start+256, None] + x2 <= complete.radius_m**2
        labels, _ = ndimage.label(ndimage.binary_erosion(wet, iterations=max(1, int(beam/self.pitch))))
        sizes = np.bincount(labels.ravel())
        self.sea = labels == sizes[1:].argmax()+1 if len(sizes) > 1 else wet

    def order(self, field, roots, anchor, width):
        import route
        from scipy.spatial import cKDTree

        points = np.asarray(roots)
        j, i = np.rint((points-self.origin)/self.pitch).astype(int).T
        margin = math.ceil(96/self.pitch)
        top, left = max(0, i.min()-margin), max(0, j.min()-margin)
        rows, cols = np.nonzero(self.sea[top:i.max()+margin+1, left:j.max()+margin+1])
        if not len(rows):
            return roots
        water = np.column_stack((cols+left, rows+top))*self.pitch + self.origin
        distance, _ = cKDTree(water).query(points)
        x, z = points.T
        i = np.rint((z-field.z0)/field.step).astype(int)
        j = np.rint((x-field.x0)/field.step).astype(int)
        height = field.heights[i, j]
        radius = route.footprint_half_m(width)
        # A dry cap with gentle crossfall near deep water is a better first
        # proposal than the nearest point on a cliff or an enclosed lake.
        low, high = height.copy(), height.copy()
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            step = int(radius / field.step)
            h = field.heights[i+step*dz, j+step*dx]
            low = np.minimum(low, h)
            high = np.maximum(high, h)
        cost = (distance + 18*np.abs(height-31.) + 5*(high-low)
                + 30*(low < 30.) + .04*np.linalg.norm(points-anchor, axis=1))
        return [roots[k] for k in np.argsort(cost, kind="stable")]


def _departure_order(graph, field, roots, anchor, width):
    """Diversify first attempts along dry shores, retaining every alternative."""
    import route

    corr = graph.corr
    cell = _source_cell(graph, anchor)
    if cell is None:
        return roots
    dry = graph.ok & ~corr.wet & ~corr.water
    labels, _ = ndimage.label(dry, structure=np.ones((3, 3)))
    points = np.asarray(roots)
    j, i = np.rint((points - [corr.x0, corr.z0])/corr.cell_m).astype(int).T
    preferred = dry[i, j] & (labels[i, j] == labels[cell])
    j, i = np.rint((points - [field.x0, field.z0])/field.step).astype(int).T
    radius = route.footprint_half_m(width)
    cells = math.floor(radius / field.step)
    for dx in range(-cells, cells+1):
        for dz in range(-cells, cells+1):
            if math.hypot(dx, dz)*field.step <= radius:
                preferred &= field.heights[i+dz, j+dx] >= 30.
    # Approximate the descent envelope along the chord. This is a proposal
    # score only: the real road may curve or require a bridge.
    span = np.linalg.norm(points-anchor, axis=1)
    score = np.zeros(len(points))
    for fraction in np.linspace(0., 1., 36):
        samples = fraction*points + (1.-fraction)*np.asarray(anchor)
        j, i = np.rint((samples - [field.x0, field.z0])/field.step).astype(int).T
        height = field.heights[i, j]
        drop = np.maximum(0., (1.-fraction)*span - 6.)*route.GRADE[graph.cls]
        score += np.maximum(np.abs(height-31.) - drop, 0.) + 4.*(height < 30.)
    score += .015*np.arange(len(points)) + .025*span
    first, rest, seen = [], [], set()
    for k in np.argsort(score, kind="stable"):
        sector = tuple(points[k] // 24.)
        if preferred[k] and sector not in seen:
            first.append(roots[k])
            seen.add(sector)
        else:
            rest.append(roots[k])
    return first + rest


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
    hull = S.WF.measured_hulls(S.GeneratedSurface(fields))[S.VESSEL]
    fairway = (_water_router(complete.field, S.VESSEL, radius_m=complete.radius_m,
                              turn_radius=hull.radius_m + .75), hull.radius_m)
    coast = _FerryCoast(complete, S.VESSEL)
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
        width_tiles = 2
        protected_graph = native_preview._protected_anchor_graph(far_graph, width_tiles * 2.0)
        # The search centre and measured island are fixed across nominations.
        # Only the unprotected graph judges initial reach, even when pads
        # nominate two distinct anchors in the same original component.
        roots, _ = S._shore_candidates(field, probe, component_mask=destination,
            landing_half_m=S.route.footprint_half_m(width_tiles * 2.0))
        reachable_labels = set(np.unique(_root_labels(far_graph, *np.asarray(roots).T))) if roots else set()
        if not roots:
            failures.append(dict(component=fine_label, reason="no destination shoreline"))
            continue
        ranked = coast.order(field, roots, probe, width_tiles * 2.)
        source_scope = ["ferry-source", requirement, [site["occupied_bounds"] for site in occupied]]
        selected = {}
        source_notes = {}

        def accept_source(source):
            offered = False
            for inland_anchor, local_root in _inland_access(
                    far_graph, protected_graph, xs, zs, order, ranked):
                cell = _source_cell(far_graph, inland_anchor)
                if cell is None or far_graph.lab[cell] not in reachable_labels:
                    continue
                far_id = "ferry-eastisle-inland"
                far_nodes = dict(nodes, **{far_id: dict(xz=inland_anchor,
                    patch=fid, island=f"ferry-component-{fine_label}",
                    kind="extremity", level_y=field.height_at(*inland_anchor))})
                far_req = dict(node="ferry-terminal-eastisle", id="ferry-terminal-eastisle",
                    anchor=far_id, kind="jetty", role="ferry_terminal_place",
                    cls=source_req["cls"], width_tiles=width_tiles, survey_patch=fid,
                    search_center=list(probe))
                far_notes = {}
                def accept_far(far):
                    # Persist with exhausted roots/lengths. Even an occupancy
                    # refusal could change when the departure moves.
                    far_notes["offered_to_pair"] = True
                    if not S.clears_sites(far, [*occupied, source]):
                        return False
                    surface = S.GeneratedSurface(fields)
                    try:
                        far, pair, proof = _measure_docked_pair(
                            source, far, fields, surface, occupied, propose_water_route,
                            worldseed.seed(), worldseed.world(), fairway=fairway)
                    except (NT.PassageRefusal, _WaterRouteRefusal) as exc:
                        far_notes["passage"] = str(exc)
                        return False
                    source["pair_requirement"] = dict(pair, status="measured", measurement=proof)
                    far["access_anchor"] = dict(node=far_id, xz=list(inland_anchor),
                        patch=fid, island=far_nodes[far_id]["island"], kind="extremity",
                        level_y=far_nodes[far_id]["level_y"])
                    far["destination_component"] = dict(requirement,
                        fine_label=fine_label, inland_anchor_xz=list(inland_anchor))
                    selected.update(source=source, far=far)
                    return True
                try:
                    S.solve_site(far_req, far_nodes, fields, component=fine_label,
                                 accept=accept_far, complete=complete,
                                 graph_factory=lambda _field, cls: far_graph,
                                 progress=progress, native_preview=native_preview,
                                 pad_keepouts=pad_keepouts,
                                 resume_scope=[source_scope, inland_anchor, local_root, source["root"], source["bearing"],
                                               source["length_m"], source["occupied_bounds"],
                                               S.deck_level(source)],
                                 search_notes=far_notes, _ferry_roots=[local_root] if local_root else roots,
                                 ferry_coast=None if local_root else coast)
                    return True
                except S.ShoreSearchRefusal as exc:
                    offered |= far_notes.get("offered_to_pair", False)
                    source_notes["passage"] = far_notes.get("passage", str(exc))
            if not offered:
                # No destination reached a departure-dependent test. Changing
                # the departure cannot fix a locally unreachable island.
                raise S.ShoreSearchRefusal(source_notes.get("passage", "no reachable destination shoreline"))
            return False

        try:
            S.solve_site(source_req, nodes, fields, accept=accept_source, occupied=occupied,
                         complete=complete, progress=progress,
                         native_preview=native_preview, pad_keepouts=pad_keepouts,
                         resume_scope=source_scope, search_notes=source_notes,
                         ferry_coast=coast)
            return [selected["source"], selected["far"]]
        except S.ShoreSearchRefusal as exc:
            failures.append(dict(component=fine_label, reason=str(exc),
                                 last_passage_refusal=[source_notes["passage"]]
                                 if "passage" in source_notes else []))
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
    from shore_solids import voyage_contact
    pile = S.A.Placed("stone_pillar", 0., a["boat"]["y"], 0., 0., "dock/pile")
    solid_contact = voyage_contact([("test pier", [pile])], a["boat"],
                                   hulls=S.WF.measured_hulls(surface))
    try:
        NT.measure_passage(pair, plans, {field.id: field}, surface=surface,
                           solid_contact=solid_contact)
    except NT.PassageRefusal as exc:
        assert "test pier stone_pillar" in str(exc)
    else:
        raise AssertionError("a depth-clear voyage passed through a dock pile")
    detour = [[-30., 0.], [-30., 24.], [30., 24.], [30., 0.]]
    actual, _ = _measure_pair(a, b, {field.id: field}, surface, plans,
                              lambda *_: detour, solid_contact=solid_contact)
    assert actual["sea_route"] == detour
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

    # A berth that fits a boat pointing down the channel need not admit a
    # sideways entry or exit. Keep the deeper offshore route and bend only
    # its connector; the complete sweep must still pass in both directions.
    channel_heights = np.where((zz >= -14) & (abs(xx) > 4), 29.0, 20.0).astype(np.float32)
    channel = replace(field, heights=channel_heights)
    measured = {channel.id: channel}
    open_sea = [-104., -91.]
    berth = [0., 0.]
    nominal = [open_sea, [-24., -42.], [-24., 0.], berth]
    for departure in (False, True):
        start, goal, route = (berth, open_sea, nominal[::-1]) if departure else (open_sea, berth, nominal)
        near = site("source", start[0], 180 if departure else 45)
        far = site("destination", goal[0], 225 if departure else 0)
        near["boat"]["z"], far["boat"]["z"] = start[1], goal[1]
        terminals = {s["id"]: _endpoint_plan(s, "constructed", "constructed") for s in (near, far)}
        measured_surface = S.GeneratedSurface(measured)
        try:
            NT.measure_passage(dict(id="test", a=near["id"], b=far["id"], sea_route=route),
                               terminals, measured, surface=measured_surface)
        except NT.PassageRefusal as exc:
            assert math.dist(exc.position, berth) < 40
        else:
            raise AssertionError("sideways travel passed a narrow berth")
        fixed, checked = _measure_pair(near, far, measured, measured_surface, terminals, lambda *_: route)
        assert fixed["sea_route"] != route
        assert checked["waypoints"][0] == start and checked["waypoints"][-1] == goal
        assert checked["min_depth_m"] >= checked["required_depth_m"]
        assert checked["swept_vertices"] > 0

    # A missing generated voyage sample must stop the paired search, not
    # count as a negative candidate that an immutable checkpoint can skip.
    from unittest.mock import patch
    complete = CompleteLand(field, 195.0)
    nodes = {"eastlobe": {"xz": (-100., 0.)}}
    search = [dict(search_patch=field.id, probe_xz=[100., 0.],
                   rendered_component=complete.at(100., 0.), min_area_m2=1.)]
    missing_surface = S.GeneratedSurface({})
    visited = []

    def measured_endpoints(requirement, _nodes, _fields, *, accept, **_options):
        side = a if requirement["node"] == "ferry-east" else b
        visited.append(side["id"])
        x = side["boat"]["x"]
        candidate = dict(side, root=(x, 0.), bearing=0., length_m=20.,
                          occupied_bounds=[x-1., x+1., -1., 1.],
                          road_preview=dict(arrival_level_y=S.DECK_Y))
        if not accept(candidate):
            raise AssertionError("unread voyage became a normal ferry candidate refusal")

    with (patch.object(S, "_coverage"),  # This fixture supplies endpoints, not shore search.
          patch.object(S, "solve_site", side_effect=measured_endpoints),
          patch.object(S, "GeneratedSurface", return_value=missing_surface)):
        try:
            from shore_road_preview import NativeShorePreview
            solve_pair(nodes, {field.id: field}, search, complete,
                       native_preview=NativeShorePreview())
        except S.MissingGeneratedCoverage:
            assert visited == [a["id"], b["id"]]
        else:
            raise AssertionError("unread voyage became a normal ferry candidate outcome")
    # Shift both sampling phases and crop edges across the same mixed tiles.
    terrain = np.full((81, 81), 18., dtype=np.float32)
    terrain[25:32, 26:63] = 31.
    terrain[45, 49] = np.nan
    coast = replace(field, cx=0, cz=0, half=40.5, n=81, heights=terrain,
                    biomes=field.biomes[:81, :81])
    for radius in (None, 36.5):
        grid = _SharedClearance(coast, S.VESSEL, radius)
        grid.tile = 16
        for i0, j0, size in ((0, 0, 81), (3, 7, 59), (2, 1, 68),
                             (11, 9, 60), (2, 2, 17)):
            view = replace(coast, cx=coast.x0 + j0 + (size-1)/2,
                           cz=coast.z0 + i0 + (size-1)/2, half=size/2, n=size,
                           heights=terrain[i0:i0+size, j0:j0+size],
                           biomes=coast.biomes[i0:i0+size, j0:j0+size])
            np.testing.assert_array_equal(grid.mask(i0, j0, size),
                                          _water_clearance(view, S.VESSEL, radius))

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
    return _water_router(field, vessel, radius_m=radius_m, shared=False)(start, goal)


def _water_router(field, vessel, *, radius_m, shared=True, turn_radius=0.):
    """Cache exact crop components and share only their invariant interiors."""
    # A fractional origin may round differently when reconstructing a crop.
    shared = (shared and field.step == 1 and field.n >= 2048
              and float(field.x0).is_integer() and float(field.z0).is_integer())
    grid = _SharedClearance(field, vessel, radius_m, turn_radius=turn_radius) if shared else None

    @lru_cache(maxsize=8)
    def crop(i0, j0, n):
        view = replace(field, cx=field.x0+j0+(n-1)/2,
            cz=field.z0+i0+(n-1)/2, half=n/2, n=n,
            heights=field.heights[i0:i0+n, j0:j0+n],
            biomes=field.biomes[i0:i0+n, j0:j0+n])
        mask = (grid.mask(i0, j0, n) if grid is not None and n >= 2048
                else _water_clearance(view, vessel, radius_m, turn_radius=turn_radius))
        components, _ = ndimage.label(mask)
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
            except _WaterRouteRefusal:
                if n == field.n:
                    raise
                padding *= 2

    return propose
