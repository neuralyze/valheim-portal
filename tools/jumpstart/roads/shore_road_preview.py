"""Local measured shore approaches through the unmodified native road constructor.

This is not named-road, writer, census or saved-world acceptance. In particular,
source-pad preflight stops at its measured exterior handoff; it neither reads a
world ledger nor guesses the pad's eventual applied height.
"""
from __future__ import annotations

import copy
from contextlib import nullcontext
import importlib.util
import json
import math
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np

from crossing_contract import BANK_LEVEL_M, require_declared_bank, transverse_window
from crossing_physical import CoverageError
from crossing_search import TerminalSearch, reuse_dry_approach_paths
from arrival_geometry import fixed_landing_rejection
from native_profile_cache import NativeProfileFits
from shore_sampling import MissingGeneratedCoverage


def _plain(value):
    """Publish only normal YAML/JSON scalars, not NumPy profile scalars."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, np.ndarray):
        return _plain(value.tolist())
    if isinstance(value, np.generic):
        return value.item()
    return value


def _preview_node(node):
    # Geography owns the complete ranked history; the checkpoint basis
    # binds it. A local approach needs only the chosen bank and any gaps.
    measured = node.get("measured")
    if measured and "earlier_ranked_refusals" in measured:
        measured = dict(measured)
        measured["earlier_ranked_refusal_count"] = len(measured.pop("earlier_ranked_refusals"))
        node = dict(node, measured=measured)
    return copy.deepcopy(node)


class _MeasuredField:
    """Native frame/arrays, but every physical height comes from the real surface."""

    def __init__(self, field, surface):
        self._field = field
        self._surface = surface
        self.coverage_failure = None

    def __getattr__(self, name):
        return getattr(self._field, name)

    def _unread(self, message):
        self.coverage_failure = CoverageError(message)
        raise self.coverage_failure

    def bilinear(self, x, z):
        height = float(self._surface.at(float(x), float(z))[0])
        if not math.isfinite(height):
            self._unread(f"unread native shore approach at ({x}, {z})")
        return height

    def contains(self, x, z, margin=0.0):
        # The surface can dispatch to another measured inset. Its coverage,
        # not Field.bilinear's clamped rectangular fallback, is authoritative.
        self.bilinear(x, z)
        if margin:
            for dx, dz in ((-margin, -margin), (-margin, margin),
                           (margin, -margin), (margin, margin)):
                self.bilinear(x + dx, z + dz)
        return True

    def sample_many(self, xs, zs):
        points = np.column_stack((np.asarray(xs).ravel(), np.asarray(zs).ravel()))
        batch = getattr(self._surface, "sample_points", None)
        heights = (np.asarray(batch(points), dtype=np.float64) if batch is not None
                   else np.array([self.bilinear(x, z) for x, z in points]))
        if heights.shape != (len(points),):
            raise ValueError("shore sample_points must return one height per point")
        if not np.isfinite(heights).all():
            self._unread("unread batched native shore approach footprint")
        heights = heights.reshape(np.shape(xs))
        return heights, np.ones(heights.shape, dtype=bool)

    def _sample_dry_footprint(self, points):
        """Batch the dry fallback's center and ordered half-cell coverage probes."""
        margin = self.step / 2.0
        batch = getattr(self._surface, "sample_points", None)
        if batch is not None:
            offsets = ((0., 0.), (-margin, -margin), (-margin, margin),
                       (margin, -margin), (margin, margin))
            probes = points[:, None, :] + offsets
            probes[:, 0, :] = points  # contains() probes the original center.
            try:
                heights = np.asarray(batch(probes.reshape(-1, 2)), dtype=np.float64)
            except (MissingGeneratedCoverage, ValueError, OverflowError, IndexError):
                pass
            else:
                heights = heights.reshape(len(points), len(offsets))
                if np.isfinite(heights).all():
                    return np.ascontiguousarray(heights[:, 0])
        # A nonfinite value can precede a later dispatch error. Replay in
        # scalar order to preserve the first refusal and coverage diagnostics.
        heights = np.empty(len(points), dtype=np.float64)
        for i, (x, z) in enumerate(points):
            self.contains(x, z, margin=margin)
            heights[i] = self.bilinear(x, z)
        return heights


class NativeShorePreview:
    """One lazy private native kernel per solve/derive/produce scope.

    Large immutable field/corridor arrays are borrowed, never deep-copied. Only
    small semantic node/context dictionaries and a candidate mask are owned.
    The object is sequential, like the solve scope that owns it.
    """

    def __init__(self, *, native_writer=False, placed_objects=None, pad_keepouts=None,
                 known_pois=()):
        self._kernel = None
        self._spec = None
        self._native_writer = native_writer
        self._native_patches = {}
        self._placed_objects = placed_objects
        self._pad_keepouts = pad_keepouts
        self._known_pois = [copy.copy(poi) for poi in known_pois]
        self._known_masks = {}
        self.last_source_refusal = None

    def _prepare(self):
        if self._kernel is not None:
            return self._kernel
        path = Path(__file__).with_name("network.py")
        module_spec = importlib.util.spec_from_file_location(
            "_shore_native_network", path)
        if module_spec is None or module_spec.loader is None:
            raise ImportError(f"native shore constructor unavailable: {path}")
        kernel = importlib.util.module_from_spec(module_spec)
        kernel._tool_data_import = True
        # network's ordinary import path setup must not accumulate per kernel.
        old_path = sys.path[:]
        try:
            module_spec.loader.exec_module(kernel)
        finally:
            sys.path[:] = old_path
        self._spec = kernel.specmod
        kernel.specmod = SimpleNamespace(**vars(self._spec))
        self._kernel = kernel
        return kernel

    def _require_source_bank(self, source_id, source):
        crossing_id = source.get("crossing")
        if source.get("kind") != "abutment" or not crossing_id:
            return
        self._prepare()
        crossing = next((edge for edge in self._spec.DECLARED_CROSSINGS
                         if edge["crossing_id"] == crossing_id), None)
        require_declared_bank(crossing, {**self._spec.NODES, source_id: source}, source_id)

    def _route_protections(self, kernel, corridor, width_m):
        claims = () if self._pad_keepouts is None else self._pad_keepouts.routing_claims
        pad_mask = kernel.pad_forbid_mask(
            claims, corridor.x0, corridor.z0, corridor.cell_m, corridor.m,
            kernel.routemod.footprint_half_m(float(width_m)))
        observed = None
        if self._known_pois:
            key = (corridor.x0, corridor.z0, corridor.cell_m, corridor.m, float(width_m))
            if key not in self._known_masks:
                hard, soft, _ = kernel.poimod.masks(
                    self._known_pois, corridor.x0, corridor.z0, corridor.cell_m,
                    corridor.m, float(width_m) / 2.0)
                self._known_masks[key] = hard, soft
            observed = self._known_masks[key]
        return pad_mask, observed

    def _protected_anchor_graph(self, graph, width_m):
        """Nominate inland anchors in pockets split by actual route keep-outs."""
        if self._pad_keepouts is None and not self._known_pois:
            return graph
        corr = graph.corr
        mask, observed = self._route_protections(self._prepare(), corr, width_m)
        if observed is not None:
            mask |= observed[0]
        if corr.forbid is not None:
            mask |= corr.forbid
        if not np.any(mask & graph.ok):
            return graph
        mask |= ~graph.ok
        return type(graph)(corr.fld, forbid=mask, cls=graph.cls)

    def _street_exits(self, graph, source_id, source, root, width_m):
        """Offer only dry, unreserved cells overlapping a measured walkable street."""
        kernel = self._prepare()
        path = kernel.worldseed.plan_path(kernel.SEED)
        if not path.is_file():
            return
        plan = json.loads(path.read_bytes())
        town = plan["towns"].get(source_id)
        if (not town or plan["seed"] != kernel.SEED or plan["world"] != kernel.WORLD
                or math.dist(town["centre"], source["xz"]) >= .01):
            return
        corr = graph.corr
        mask, observed = self._route_protections(kernel, corr, width_m)
        choices = {}
        for street in town["streets"]:
            if not street["walkable"]:
                continue
            points, _ = kernel.routemod.resample(street["nodes"], corr.cell_m)
            for point in points:
                if not corr.fld.contains(*point):
                    continue
                cell = corr.cell_of(*point)
                if (not graph.ok[cell] or corr.wet[cell] or corr.blocked(*cell)
                        or mask[cell] or (observed is not None and observed[0][cell])):
                    continue
                xz = corr.cell_world(*cell)
                if math.dist(point, xz) <= width_m / 2:
                    choices.setdefault(xz, street["name"])
        for xz in sorted(choices, key=lambda p: (math.dist(p, root), p)):
            yield dict(street=choices[xz], node=source_id, handoff_xz=list(xz))

    def __call__(self, *, graph, surf, source_id, source_node, terminal_id,
                 root, bearing, width_m, level_y, source_approach=None):
        old_path = sys.path[:]
        self.last_source_refusal = None
        try:
            with (reuse_dry_approach_paths() if self._native_writer else nullcontext(),
                  self._prepare().routemod.reuse_self_lattices()
                  if self._native_writer else nullcontext()):
                def evaluate(approach, deferred=None):
                    self.last_source_refusal = None
                    return self._evaluate(
                        graph=graph, surf=surf, source_id=source_id,
                        source_node=source_node, terminal_id=terminal_id,
                        root=root, bearing=bearing, width_m=width_m, level_y=level_y,
                        source_approach=approach, deferred=deferred)

                if (self._native_writer and source_approach is None
                        and source_node.get("kind") == "town"
                        and source_node.get("level_y") is None):
                    # Try another street before expensive earthwork at a bad
                    # departure. Retain every deferred option for full recovery.
                    deferred = []
                    for exit_point in self._street_exits(graph, source_id, source_node, root, width_m):
                        result = evaluate(exit_point, deferred)
                        if result is not None:
                            return result
                    for exit_point in deferred:
                        result = evaluate(exit_point)
                        if result is not None:
                            return result
                return evaluate(source_approach)
        finally:
            sys.path[:] = old_path

    def _source_resnap(self, kernel, record, source_id, origin, expected, width_m):
        """Allow a reachable ordinary-source snap only with its own intact pad spur."""
        reach = record.get("terminal_reach") or {}
        moved = reach.get("moved_to_xz")
        if (reach.get("end") != "start" or reach.get("node") != source_id
                or not np.array_equal(reach.get("requested_xz"), origin)
                or not np.array_equal(reach.get("snapped_xz"), expected)
                or moved is None
                or not np.array_equal(moved, (record.get("search_contacts") or {}).get("a"))):
            return expected
        end = ((record.get("pad_edge") or {}).get("arrival") or {}).get("ends", {}).get(source_id, {})
        if (end.get("mode") != "spur" or not end.get("added_stations")
                or end.get("blocked_by") is not None or end.get("standoff_m", 0.0)):
            return expected
        pads = kernel.terminal_pads(source_id, kernel.routemod.footprint_half_m(width_m))
        if not pads or end.get("pads") != [str(p["site_id"]) for p in pads]:
            return expected
        if self._native_writer:
            readings = record["native_profile_model"]["inputs"]["arrival_readings"]
            if not any(row["station"] == 0 and row["pad"] in end["pads"]
                       for row in readings):
                return expected
        return moved

    @staticmethod
    def _source_attachment(kernel, record, points, source_id, node_xz, expected, tolerance):
        # The searched line starts AFTER any spur prepended at its source.
        arrival = (record.get("pad_edge") or {}).get("arrival") or {}
        end = (arrival.get("ends") or {}).get(source_id) or {}
        station = int(end.get("added_stations", 0))
        if not 0 <= station < len(points):
            return dict(why="source spur station is outside the road", station=station)
        gap = math.dist(points[station], expected)
        if gap > tolerance:
            return dict(why="no attachment at the recorded source station",
                        station=station, gap_m=gap, tolerance_m=tolerance)
        if end.get("blocked_by") is not None:
            return dict(why="the arrival spur stops short of its pad",
                        blocked_by=end["blocked_by"], gap_after_m=end.get("gap_after_m"))
        if not station:
            return None
        direction = np.asarray(node_xz, dtype=float) - np.asarray(expected, dtype=float)
        distance = math.hypot(*direction)
        if distance <= tolerance or end.get("gap_before_m") is None:
            return dict(why="source spur has no pad-edge ray", distance_m=distance)
        direction /= distance
        rel = points[:station] - expected
        along = rel @ direction
        lateral = rel[:, 0] * direction[1] - rel[:, 1] * direction[0]
        reach = (float(end["gap_before_m"]) - kernel.ARRIVAL_EPS_M
                 - float(end.get("standoff_m", 0.0)))
        max_lateral = float(np.abs(lateral).max())
        if (max_lateral > tolerance or float(along.min()) <= tolerance
                or np.any(np.diff(along) >= 0.0)
                or abs(float(along[0]) - reach) > 0.005 + tolerance):
            return dict(why="the spur leaves the pad ray or stops short",
                        max_lateral_m=max_lateral, first_station_along_m=float(along[0]),
                        pad_edge_along_m=reach, tolerance_m=tolerance)
        return None

    def _evaluate(self, *, graph, surf, source_id, source_node, terminal_id,
                  root, bearing, width_m, level_y, source_approach=None, deferred=None):
        kernel = self._prepare()
        matches = [edge for edge in self._spec.TERMINAL_EDGES
                   if edge["a"] == source_id and edge["b"] == terminal_id]
        if len(matches) != 1:
            raise ValueError(f"expected one canonical serving edge for "
                             f"{source_id!r} -> {terminal_id!r}; got {len(matches)}")
        edge = copy.deepcopy(matches[0])
        if float(edge.get("width_m", kernel.WIDTH_M[edge["cls"]])) != float(width_m):
            raise ValueError("shore width disagrees with canonical serving edge")
        root = tuple(map(float, root))
        angle = math.radians(float(bearing))
        entry = (root[0] - BANK_LEVEL_M * math.sin(angle),
                 root[1] - BANK_LEVEL_M * math.cos(angle))
        source = _preview_node(source_node)
        source_snapshot = dict(source)
        source.setdefault("kind", "extremity")
        source.setdefault("patch", graph.corr.fld.id)
        source.setdefault("island", source["patch"])
        edge["patch"] = graph.corr.fld.id
        source_level = source.get("level_y")
        goal = tuple(map(float, source["xz"]))
        if source_approach is not None:
            goal = tuple(map(float, source_approach["handoff_xz"]))
            # Preserve the semantic node/centre. Its pad does not own an
            # invented datum at the exterior measured road endpoint.
            source.pop("level_y", None)
            source_level = None
        terminal = dict(xz=root, kind="waterfront_terminal", owner="Crossings",
                        level_y=float(level_y), island=source["island"],
                        patch=source["patch"], jetty_bearing_deg=float(bearing),
                        arrive_bearing_deg=(float(bearing) + 180.0) % 360.0)
        nodes = {source_id: source, terminal_id: terminal}
        # A real declared source abutment keeps its exact opposite-bank owner.
        declared = [copy.deepcopy(c) for c in self._spec.DECLARED_CROSSINGS
                    if c["crossing_id"] == source.get("crossing")]
        for crossing in declared:
            for side in ("bank_a", "bank_b"):
                node_id = crossing[side]["node"]
                if node_id not in nodes:
                    nodes[node_id] = _preview_node(self._spec.NODES[node_id])
        kernel.specmod.NODES = nodes
        kernel.specmod.DECLARED_CROSSINGS = declared
        # Every candidate replaces ALL native mutable solve context. Never
        # inherit a previous root, far access anchor, pad claim or datum.
        kernel._NODE_ANCHORS = {source_id: goal} if source_approach is not None else {}
        kernel._ARRIVAL_STARTS = {}
        kernel._PAD_CLAIMS = (
            copy.deepcopy(self._pad_keepouts.routing_claims)
            if self._pad_keepouts is not None else [])
        kernel._PAD_DATUMS = {}
        kernel._PLAN_PAD_KEEPOUTS = (
            (lambda: self._pad_keepouts)
            if self._native_writer and self._pad_keepouts is not None else None)
        kernel._PLAN_PATCHES = kernel.writer_patches if self._native_writer else None
        kernel._PLAN_KEEPOUTS = kernel.writer_keepouts if self._native_writer else None
        kernel._PLAN_PLACED_OBJECTS = (
            self._placed_objects if self._native_writer else None)
        kernel._GEN_PATCHES = self._native_patches if self._native_writer else {}
        field = _MeasuredField(graph.corr.fld, surf)
        corridor = copy.copy(graph.corr)
        corridor.forbid = np.logical_not(graph.ok)
        if graph.corr.forbid is not None:
            corridor.forbid |= graph.corr.forbid
        pad_mask, observed = self._route_protections(kernel, corridor, width_m)
        corridor.forbid |= pad_mask
        fixed = getattr(graph, "_fixed_shore_masks", None)
        if fixed is not None and fixed[0] is graph.ok and fixed[1] is graph.corr.forbid:
            _, _, opaque, pois, half = fixed
            if opaque is not None:
                pad_mask |= opaque
        else:
            fixed = None
        if observed is not None:
            hard, soft = observed
            corridor.forbid |= hard
            if fixed is not None:
                pad_mask |= hard
            arrival_forbid = getattr(corridor, "arrival_forbid", None)
            corridor.arrival_forbid = (
                hard.copy() if arrival_forbid is None else arrival_forbid | hard)
            corridor.soft = (
                soft.copy() if corridor.soft is None
                else np.maximum(corridor.soft, soft))
        if fixed is not None:
            corridor._shore_path_masks = ((corridor.forbid, pad_mask),)
            corridor._shore_generator_pois = pois, max(half, float(width_m) / 2.0)
        corridor.last_terminal = None
        # Keep the caller's guidance, POI/physical masks and native water/span
        # model. Only the native constructor decides whether water is bridged.
        landing, _ = kernel.routemod.resample([root, entry], 1.0)
        low, high, off = transverse_window(field, landing, float(width_m))
        if off:
            raise CoverageError("unread fixed native shore landing footprint")
        if (np.any(low < kernel.WATER_LEVEL)
                or np.any(np.maximum(abs(low - level_y), abs(high - level_y))
                          > kernel.routemod.CUT_FILL_MAX)
                or not kernel._bank_path_allowed(corridor, [root, entry], None, shore=True)):
            return None
        ordinary_origin = None
        try:
            if source_approach is not None or (
                    source.get("kind") == "abutment" and source.get("crossing")):
                expected_source = np.asarray(goal, dtype=float)
            else:
                origin = kernel.search_xz(
                    source_id, corridor, width_m=float(width_m), fld=field)
                expected_source = np.asarray(
                    corridor.cell_world(*corridor.nearest_allowed(*origin)),
                    dtype=float)
                if (tuple(origin) == goal and source_level is None
                        and source["kind"] not in ("abutment", "waterfront_terminal")
                        and not source.get("crossing")):
                    ordinary_origin = origin
        except ValueError:
            return None
        profile_fit = (NativeProfileFits(kernel.routemod.fit_ladder)
                       if self._native_writer else None)
        # One contact owns its edge-cost snapshot across native rebuilds.
        terminal_search = TerminalSearch() if self._native_writer else None
        contact_cache = {} if self._native_writer else None

        def build(*, _terminal_search=terminal_search, _bank_extension=None, **kwargs):
            old_path = sys.path[:]
            try:
                joint = {}
                # The contact cache assumes one search and one bank geometry.
                # A contour retry must neither consume nor replace ordinary fits.
                ordinary = _terminal_search is terminal_search and not _bank_extension
                trial_edge = dict(edge, _bank_extension=_bank_extension) if _bank_extension else edge
                record = kernel.build_segment(
                    field, trial_edge, corridor, self._known_pois,
                    census=None, joint=joint, _profile_fit=profile_fit,
                    _terminal_search=_terminal_search,
                    _contact_cache=contact_cache if ordinary else None, **kwargs)
                return record, joint
            finally:
                sys.path[:] = old_path

        recovery = None

        def rejection(record, *, ring_contact=None):
            if field.coverage_failure is not None:
                raise field.coverage_failure
            why = kernel.plan_refusal(
                record, self._known_pois, kernel.SEED, fld=field, coverage=False)
            if why == "native_profile_prerequisite":
                raise RuntimeError(
                    f"native shore profile prerequisite for {record['id']}: "
                    f"{record['native_profile_status']['why']}")
            if why is not None:
                return why
            if (record["residual_infeasible"] or record["poi_hard_violations"]
                    or any(not bank["within_clamp"] for bank in record["abutments"])):
                return "physical_profile"
            points = np.asarray(record["nodes"], dtype=float)
            # Output xz is rounded to centimetres, not a new attachment.
            tolerance = math.sqrt(2.0) * 0.005 + 1e-8
            if fixed_landing_rejection(reversed(points), root, bearing, BANK_LEVEL_M) is not None:
                return "fixed_landing"
            if not any(bank["node"] == terminal_id and bank["level_y"] == float(level_y)
                       and bank["level_run_m"] == BANK_LEVEL_M
                       for bank in record["abutments"]):
                return "held_landing"
            expected = expected_source
            if recovery is not None and record is recovery[0]:
                expected = recovery[2]
            elif ring_contact is not None:
                expected = ring_contact
            elif ordinary_origin is not None:
                expected = self._source_resnap(
                    kernel, record, source_id, ordinary_origin, expected, float(width_m))
            self.last_source_refusal = self._source_attachment(
                kernel, record, points, source_id, source["xz"], expected, tolerance)
            if self.last_source_refusal is not None:
                return "source_attachment"
            return None

        def recover_fold(initial, reader):
            # A resnapped pad exit and an owned bank can trap a descending
            # road against its own approach. Keep the bank and try the same
            # pad's measured ring, pricing both the fold and inland wet rims.
            road, _ = initial
            grade = kernel.routemod.GRADE[road["cls"]]
            bank = kernel._read_bank_contacts(road)
            worst = (road.get("self_adjacency") or {}).get("worst_before")
            if (ordinary_origin is None or not bank or "b" not in bank or not worst
                    or road["grade_max_measured"] <= grade + 1e-6
                    or rejection(road) is not None):
                return None
            snapped = self._source_resnap(
                kernel, road, source_id, ordinary_origin, expected_source, float(width_m))
            if np.array_equal(snapped, expected_source):
                return None
            readings = road["native_profile_model"]["inputs"]["arrival_readings"]
            arrival = next(row for row in readings if row["station"] == 0)
            pad = arrival["pad"]
            contacts = kernel._pad_arrival_candidates(
                edge, "a", dict(pad=pad, datum_y=arrival["datum"]),
                corridor, field, width_m, None)
            if not contacts:
                return None
            half = kernel.routemod.footprint_half_m(width_m)
            discs = [(*worst["xz"][0], 2*half)]
            discs.extend((x, z, 2*half) for x, z, _ in reader(road, field)["_seeds"]
                         if math.dist((x, z), root) > 4*half)
            guidance = np.where(kernel.adjacency_mask(corridor, discs), 3., 0.)
            for contact in contacts:
                ends = {"a": contact, "b": bank["b"]}
                state = {}
                try:
                    trial = kernel._build_with_chord_clearance(
                        field, edge, corridor, self._known_pois, census=None,
                        joint=state, _search_ends=ends, _profile_fit=profile_fit,
                        _route_search=terminal_search, extra_guidance=guidance)
                    kernel._fit_pad_arrivals(trial, state)
                except ValueError:
                    if field.coverage_failure is not None:
                        raise field.coverage_failure
                    continue
                if (trial["grade_max_measured"] > grade + 1e-6
                        or rejection(trial, ring_contact=contact) is not None):
                    continue
                spur = trial["pad_edge"]["arrival"]["ends"][source_id]
                if (spur.get("mode") != "spur" or not spur.get("added_stations")
                        or spur.get("pads") != [pad] or spur.get("standoff_m", 0.)
                        or not any(row["station"] == 0 and row["pad"] == pad
                                   for row in trial["native_profile_model"]["inputs"]["arrival_readings"])
                        or not all(np.array_equal(trial["search_contacts"][end], point)
                                   for end, point in (("a", contact), ("b", bank["b"]["xz"])))):
                    continue
                if reader(trial, field)["verdict"] != "CLEAR":
                    continue
                trial["bank_contacts"] = dict(
                    geometry_sha256=kernel._bank_contact_geometry(trial), selected=ends)
                return trial, state, contact
            return None

        try:
            if not self._native_writer:
                record, joint = build()
            else:
                # The first build can raise with a measured, reroutable
                # conflict. Let the native solver see that refusal too.
                old_path = sys.path[:]
                try:
                    def search(guidance):
                        return build(extra_guidance=guidance)

                    initial = kernel.adjacency_reroute(
                        corridor, search, checkpoint_ready=lambda: field.coverage_failure is None)
                    reader = kernel._preview_water_reader()
                    recovery = recover_fold(initial, reader)
                    if recovery is None:
                        record, joint = kernel._retry_authored_grade(
                            corridor, initial, search, rejection)
                        if rejection(record) is not None:
                            return None
                    else:
                        record, joint, _ = recovery
                    if deferred is not None:
                        reading = reader(record, field)
                        if field.coverage_failure is not None:
                            raise field.coverage_failure
                        if reading["pad_steps"] and reading["_judged"]["steps"]:
                            deferred.append(source_approach)
                            return None
                    record, joint = kernel.water_route(
                        field, corridor, record, joint,
                        build=build, refusal=rejection,
                        _read_water=reader)
                    if field.coverage_failure is not None:
                        raise field.coverage_failure
                finally:
                    sys.path[:] = old_path
                if kernel.final_verdict(record["writer_water"]) != "CLEAR":
                    return None
        except CoverageError:
            raise
        except ValueError:
            if field.coverage_failure is not None:
                raise field.coverage_failure
            return None
        if field.coverage_failure is not None:
            raise field.coverage_failure
        if rejection(record) is not None:
            return None
        points = np.asarray(record["nodes"], dtype=float)
        arrival = (record.get("pad_edge") or {}).get("arrival") or {}
        source_station = (arrival.get("ends") or {}).get(source_id, {}).get("added_stations", 0)
        record["preflight_scope"] = {
            "kind": "local measured approach preflight",
            "source_node": source_snapshot,
            "terminal_node": terminal,
            "source_handoff": copy.deepcopy(source_approach),
            "placed_objects": (None if self._placed_objects is None
                               else len(self._placed_objects)),
            "authority_pending": ["full named road", "source pad applied datum/arrival",
                                  "native writer", "census", "saved world"],
            "pad_context": "current graph masks; no world ledger or applied pad datum read"}
        return _plain(dict(length_m=record["length_m"], grade_max=record["grade_max_measured"],
                    source_level_y=source_level, arrival_level_y=float(level_y),
                    stations=len(points), nodes=record["nodes"], width_m=float(width_m),
                    entry_xz=list(entry), source_snap_m=math.dist(points[source_station], goal),
                    water_reroute_rounds=len(record.get("writer_water", {}).get("tried", [])),
                    routing={"mode": "native_mixed", "refusal": None,
                             "scope": "local measured approach preflight"},
                           native_approach=record))
