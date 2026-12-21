#!/usr/bin/env python3
"""Seed-derived north itinerary, shared by field production and the route driver.

The coarse plane orders reconstructible corridors, never authorises a write.
Every candidate's road legs pass network.build_segment and the ribbon writer.
An inter-continent leg is explicitly transport, not walking connectivity.
"""
from __future__ import annotations

import math
import copy
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import yaml
from scipy import ndimage as ndi
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree

HERE = Path(__file__).resolve().parent
JUMPSTART = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(JUMPSTART) not in sys.path:
    sys.path.append(str(JUMPSTART))
import worldseed

# Resolution and overlap are survey parameters, not seed-specific coordinates.
SEARCH_STEP_M = 32.0
SURVEY_MARGIN_M = 256.0
WAYPOINT_REFINE_RADIUS_M = 48.0
TERMINAL_ROOT_RADIUS_M = 96.0
# tools/seedscan/README.md: playable world disc radius, not a seed landmark.
WORLD_RADIUS_M = 10000.0


def phase_policy(name: str | None = None) -> dict:
    """Use the shipped preset chain, not a second tier/distance table.

A pre-boss phase builds in its current biome as well as earlier ones. Pre-Kall
is the explicit exception requested by the owner: stop before Deep North.
"""
    name = name or os.environ.get("VH_NORTH_PRESET", "pre-kall")
    presets = [yaml.safe_load(p.read_text()) for p in
               sorted((JUMPSTART / "presets").glob("*.yaml"))]
    chosen = next((p for p in presets if p.get("name") == name), None)
    if chosen is None:
        raise ValueError(f"unknown north phase {name!r}; use a shipped preset")
    normalize = lambda s: str(s).replace(" ", "").lower()
    allowed = {normalize(p["biome"]) for p in presets
               if int(p["tier"]) <= int(chosen["tier"])}
    if chosen["name"] == "pre-kall":
        if "defeated_fader" not in chosen.get("global_keys", []):
            raise ValueError("pre-kall preset does not declare defeated_fader")
        allowed.discard("deepnorth")
    return {"preset": name, "tier": int(chosen["tier"]),
            "global_keys": list(chosen.get("global_keys", [])),
            "allowed_biomes": sorted(allowed), "next_boss": chosen.get("boss")}


def coarse_route(grid: dict, spawn_xz, *, preset: str | None = None) -> dict:
    """Dijkstra over this seed's terrain, with explicit expensive sea travel.

Dry edges obey the existing network's construction-grade ceiling (25%).
Water can be selected only as a transport corridor: fine routing determines
whether a short gap is structural and the dock/hull machinery judges ferries.
The search is north of spawn, apart from one search-cell overlap. No crop in X.
"""
    policy = phase_policy(preset)
    stride = max(1, int(round(SEARCH_STEP_M / float(grid["step"]))))
    h = np.asarray(grid["height"])[::stride, ::stride]
    b = np.asarray(grid["biome"])[::stride, ::stride]
    step = float(grid["step"]) * stride
    if abs(step - SEARCH_STEP_M) > 1e-6:
        raise ValueError(f"north frontier requires an explicit {SEARCH_STEP_M:g}m coarse search; got {step:g}m")
    # Keep the scanner's ORIGINAL half-cell offset when decimating.
    half_cell = float(grid["step"]) / 2.0
    xs = -float(grid["extent"]) + np.arange(h.shape[1]) * step + half_cell
    zs = -float(grid["extent"]) + np.arange(h.shape[0]) * step + half_cell
    # Biome codes are the seed scanner/PatchScan wire enum, not Unity flags.
    names = {1: "meadows", 2: "swamp", 3: "mountain", 4: "blackforest",
             5: "plains", 6: "ashlands", 7: "deepnorth", 9: "mistlands"}
    permitted = np.isin(b, [k for k, v in names.items()
                            if v in policy["allowed_biomes"]])
    dry = h > 30.5
    water = ~dry
    allowed = (permitted | water) & np.isfinite(h) & (b != 255) & (b != 0)
    allowed &= zs[:, None] >= float(spawn_xz[1]) - step
    # Even water bearing a forbidden biome is not a licence to enter it.
    allowed &= (permitted | (b == 8))
    allowed &= xs[None, :]**2 + zs[:, None]**2 <= WORLD_RADIUS_M**2
    si = int(np.argmin(abs(zs - spawn_xz[1])))
    sj = int(np.argmin(abs(xs - spawn_xz[0])))
    if not allowed[si, sj] or not dry[si, sj]:
        raise ValueError(f"north search spawn cell {xs[sj], zs[si]} is not dry "
                         f"permitted terrain (height={h[si, sj]}, biome={b[si, sj]})")
    ids = np.arange(h.size).reshape(h.shape)
    rows, cols, costs = [], [], []
    smooth = ndi.gaussian_filter(h.astype(np.float64), sigma=1.0)
    # Imported lazily: field production must not import spec/site installations.
    import route as road_route
    for di, dj in ((-1, 0), (1, 0), (0, -1), (0, 1),
                   (-1, -1), (-1, 1), (1, -1), (1, 1)):
        a = (slice(max(0, di), h.shape[0] + min(0, di)),
             slice(max(0, dj), h.shape[1] + min(0, dj)))
        c = (slice(max(0, -di), h.shape[0] + min(0, -di)),
             slice(max(0, -dj), h.shape[1] + min(0, -dj)))
        length = step * math.hypot(di, dj)
        ground = dry[a] & dry[c]
        ok = allowed[a] & allowed[c]
        ok &= ~(ground & (abs(smooth[a] - smooth[c]) >
                          length * road_route.GRADE_CEILING))
        # No diagonal jumping over a forbidden biome or a cliff corner.
        if di and dj:
            ai, aj = np.indices(h[a].shape)
            ai += max(0, di)
            aj += max(0, dj)
            ok &= allowed[ai - di, aj] & allowed[ai, aj - dj]
        price = np.where(ground, length, length * 15.0)
        price += np.where(dry[a] != dry[c], 300.0, 0.0)
        rows.append(ids[a][ok]); cols.append(ids[c][ok]); costs.append(price[ok])
    graph = coo_matrix((np.concatenate(costs),
                        (np.concatenate(rows), np.concatenate(cols))),
                       shape=(h.size, h.size)).tocsr()
    dist, pred = dijkstra(graph, directed=True, indices=int(ids[si, sj]),
                          return_predecessors=True)
    coastal = dry & ndi.binary_dilation(water) & permitted & np.isfinite(dist.reshape(h.shape))
    coastal &= zs[:, None] > spawn_xz[1]
    if not coastal.any():
        raise ValueError("north search: 0 reachable permitted northern shore cells; "
                         f"phase={policy['preset']}, dry_cells={int(dry.sum())}")
    ci, cj = np.nonzero(coastal)
    order = np.lexsort((xs[cj], dist[ids[ci, cj]], -zs[ci]))
    ordered = [int(ids[ci[k], cj[k]]) for k in order]
    # A predecessor tree stores shared corridors once, not one duplicate path
    # per shore. Every eligible shore remains reconstructible and ordered.
    tree = {}
    origin = int(ids[si, sj])
    for shore in ordered:
        target = shore
        while target not in tree:
            i, j = divmod(target, h.shape[1])
            parent = None if target == origin else int(pred[target])
            if parent == -9999:
                raise ValueError("north search predecessor chain does not reach spawn")
            tree[target] = [float(xs[j]), float(zs[i]), bool(not dry[i, j]), parent]
            if parent is None:
                break
            target = parent
    result = {"schema_version": 1, "seed": grid["seed"], "phase": policy,
              "search_step_m": step, "corridor_tree": tree,
              "candidate_order": ordered,
              "frontier": {"coarse_cell_m": step, "reachable_shore_cells": len(ordered),
                           "selection": "first fully buildable shore in descending northing, construction cost, x order",
                           "not_a_fine_maximum_proof": True}}
    return {**result, **route_for_candidate(result, ordered[0])}


def route_for_candidate(coarse, candidate_id):
    """Reconstruct one corridor from the shared, seed-derived search tree."""
    tree = coarse["corridor_tree"]
    if candidate_id not in coarse["candidate_order"]:
        raise ValueError(f"north candidate {candidate_id} is outside the eligible coarse universe")
    chain, seen, target = [], set(), candidate_id
    while target is not None:
        if target in seen:
            raise ValueError("north corridor predecessor cycle")
        seen.add(target)
        row = tree[target]
        chain.append(row[:3])
        target = row[3]
    chain.reverse()
    return {"path": chain, "frontier": {**coarse["frontier"],
            "candidate_id": candidate_id, "coarse_northing_m": chain[-1][1]}}


def route_windows(route: dict) -> tuple:
    """Deterministic union tiles of ALL eligible predecessor corridors.

512m tiles with 256m overlap retain the landing/refinement and terminal survey
envelope, even at tile boundaries. The actual field producer charges the union
to its explicit budget; no stage-9 scan or unread-ground fallback is permitted.
"""
    points = (route["corridor_tree"].values() if "corridor_tree" in route
              else route["path"])
    tiles = sorted({(int(math.floor((p[0] + 256.0) / 512.0)),
                     int(math.floor((p[1] + 256.0) / 512.0))) for p in points})
    return tuple(worldseed.Window(
        f"north-search-{ix:+05d}-{iz:+05d}", ix*512.0 + 0.5,
        iz*512.0 + 0.5, 512, 1.0,
        "union coverage of every eligible 32m north frontier corridor")
        for ix, iz in tiles)


def require_search_coverage(coarse, fields):
    """Missing alternative coverage invalidates the search, not the candidate."""
    unaligned = [key for key, f in fields.items() if abs(f.step-1.0) < 1e-9
                 and (abs(f.cx-f.half+0.5-round(f.cx-f.half+0.5)) > 1e-6
                      or abs(f.cz-f.half+0.5-round(f.cz-f.half+0.5)) > 1e-6)]
    if unaligned:
        raise ValueError(f"north writer preview refuses old half-grid fields {unaligned}; "
                         "request a REAL lattice-aligned stage-4 rescan, never relabel existing bytes")
    for w in route_windows(coarse):
        f = fields.get(w.fid)
        if (f is None or abs(f.cx-w.cx) > 1e-6 or abs(f.cz-w.cz) > 1e-6
                or abs(f.half-w.half) > 1e-6 or abs(f.step-1.0) > 1e-9):
            raise ValueError(f"north alternative coverage absent/foreign: {w.fid}; "
                             "rerun the scoped stage-4 field producer under its declared budget")


def _aligned_fields(fields):
    return ((key, f) for key, f in fields.items()
            if abs(f.step - 1.0) < 1e-9
            and abs(f.x0 - round(f.x0)) < 1e-6
            and abs(f.z0 - round(f.z0)) < 1e-6)


def _aligned_field_index(fields):
    """Metadata dispatch owned by one preview; source samples remain live."""
    from roads.field_index import FieldEntry, FieldIndex
    ordered = sorted((f for _, f in _aligned_fields(fields)),
                     key=lambda f: (f.half, f.id))
    return FieldIndex([FieldEntry(f, rank, f.cx-f.half, f.cz-f.half,
                                  f.cx+f.half, f.cz+f.half)
                       for rank, f in enumerate(ordered)])


def _field_for(fields: dict, a, b, *, margin=32.0, index=None):
    if index is None:
        candidates = [f for _, f in _aligned_fields(fields)
                      if f.contains(*a, margin=margin)
                      and f.contains(*b, margin=margin)]
        selected = min(candidates, key=lambda f: (f.half, f.id)) if candidates else None
    else:
        entry = index.find(*a, margin=margin, x2=b[0], z2=b[1])
        selected = entry.field if entry is not None else None
    if selected is None:
        raise ValueError(f"north aligned 1m coverage missing for {a} -> {b} plus {margin}m; "
                         "rerun pipeline field with the coarse-derived north windows")
    return selected


def _road_masks(net, obstacles, claims, width, x0, z0, step, size):
    import poi
    forbidden, soft, _ = poi.masks(obstacles, x0, z0, step, size, width / 2.0)
    forbidden |= net.pad_forbid_mask(claims, x0, z0, step, size,
                                     net.routemod.footprint_half_m(width))
    return forbidden, soft


def _dry_point(fields: dict, p, allowed_biomes: set[str], *, blocked,
               radius=WAYPOINT_REFINE_RADIUS_M):
    f = _field_for(fields, p, p, margin=radius + 2.0)
    i, j = f.index(*p); r = int(math.ceil(radius / f.step))
    ii, jj = np.mgrid[max(0, i-r):min(f.n, i+r+1), max(0, j-r):min(f.n, j+r+1)]
    import field as fieldmod
    good_b = np.isin(f.biome[ii, jj], [k for k, v in fieldmod.BIOME_NAMES.items()
                                      if v.replace(" ", "").lower() in allowed_biomes])
    distance = (f.world(0, 0)[0] + jj*f.step - p[0])**2 + (f.world(0, 0)[1] + ii*f.step - p[1])**2
    valid = (f.h[ii, jj] > 30.5) & good_b & (distance <= radius**2)
    valid &= ~blocked(f, ii, jj)
    if not valid.any():
        raise ValueError(f"north endpoint {p}: 0 dry permitted 1m cells inside {radius}m")
    best = np.argmin(np.where(valid, distance, np.inf))
    return [float(v) for v in f.world(int(ii.flat[best]), int(jj.flat[best]))]


def _landing_point(fields, p, sea, permitted, *, blocked=None, onward=None):
    """A real shallow bank within the surveyed envelope; no manufactured coast."""
    import field as fieldmod
    f = _field_for(fields, p, p, margin=TERMINAL_ROOT_RADIUS_M + 2.0)
    i, j = f.index(*p)
    r = int(TERMINAL_ROOT_RADIUS_M)
    ii, jj = np.mgrid[max(0, i-r):min(f.n, i+r+1),
                      max(0, j-r):min(f.n, j+r+1)]
    xx, zz = f.x0 + jj*f.step, f.z0 + ii*f.step
    dist = np.hypot(xx-p[0], zz-p[1])
    codes = [k for k, v in fieldmod.BIOME_NAMES.items()
             if v.replace(" ", "").lower() in permitted]
    heights = f.h[ii, jj]
    dry = (heights > 30.5) & np.isin(f.biome[ii, jj], codes)
    if blocked is not None:
        dry &= ~blocked(f, ii, jj)
    good = (dist <= TERMINAL_ROOT_RADIUS_M) & (heights <= 31.0) & dry
    if onward is not None and f.contains(*onward, margin=1.0):
        row, col = f.index(*onward)
        row -= ii[0, 0]
        col -= jj[0, 0]
        if 0 <= row < dry.shape[0] and 0 <= col < dry.shape[1] and dry[row, col]:
            from scipy.ndimage import label
            components, _ = label(dry)
            # Prefer a walking connection. A later deck proof can still
            # serve an isolated bank if no connected shore is available.
            connected = good & (components == components[row, col])
            if connected.any():
                good = connected
    if not good.any():
        raise ValueError(f"north dock {p}: 0 natural shallow-bank cells "
                         f"(30.5 < h <= 31.0) inside {TERMINAL_ROOT_RADIUS_M:g}m; no forced terrain")
    # Prefer a natural step onto the dock. Where none exists the road may
    # still form a bench; the final emitted surface must pass _root_access.
    import north_transport as NT
    walkable = good & (np.abs(f.h[ii, jj] - NT._road_deck_y()) <= NT._ROOT_STEP_M)
    if walkable.any():
        good = walkable
    score = dist + np.hypot(xx-sea[0], zz-sea[1])
    k = int(np.argmin(np.where(good, score, np.inf)))
    return [float(xx.flat[k]), float(zz.flat[k])]


def derive_itinerary(coarse: dict, fields: dict, base: dict, net, *,
                     census=None,
                     excluded_attachments: set[tuple[str, int]] | None = None) -> dict:
    """Attach to a rooted, physically eligible base road, never a standing N0b."""
    from road_requirements import ground_grade_refusal, measure_ground_grade

    segments = base.get("segments", [])
    # Provisional RoadNet deliberately retains refused lines for Census.
    # Remove them before computing connectivity, not just before picking a
    # station: a refused connector must not root otherwise legal roads.
    eligible = [s for s in segments
                if not (s.get("rejected") or s.get("residual_infeasible"))
                and (s.get("writer_water") or {}).get("final_verdict") == "CLEAR"
                and (s.get("junction_datum") or {}).get("verdict") != "REFUSED"
                and ground_grade_refusal(measure_ground_grade(s), s["cls"]) is None]
    component, _ = net.orphan_components(eligible)
    if not component:
        raise ValueError("north itinerary: no connected root component among "
                         f"{len(eligible)}/{len(segments)} physically eligible base roads")
    rooted = set(component)
    path = coarse["path"]
    tree = cKDTree(np.asarray([p[:2] for p in path]))
    joins = []
    for sg in eligible:
        if sg["id"] not in rooted:
            continue
        xy = np.asarray([p[:2] for p in sg["nodes"]])
        distances, indices = tree.query(xy)
        for station, (distance, k) in enumerate(zip(distances, indices)):
            if sg.get("is_bridge") and sg["is_bridge"][station]:
                continue
            if distance <= SURVEY_MARGIN_M / 2.0 and not path[int(k)][2]:
                try:
                    _field_for(fields, xy[station], path[int(k)][:2], margin=50.0)
                except ValueError:
                    continue
                joins.append((int(k), -float(distance), sg["id"], sg, station))
    if not joins:
        raise ValueError("north itinerary: 0 physical rooted stations within the surveyed corridor")
    import poi
    source_pois = poi.load() + ([] if census is None else census.pois())
    source_width = net.WIDTH_M["trunk"]
    claims = net.pad_claims()

    def blocked(field, ii, jj):
        # Refinement windows are square and fully surveyed by _field_for.
        origin = field.world(ii[0, 0], jj[0, 0])
        return _road_masks(net, source_pois, claims, source_width, *origin,
                           field.step, ii.shape[0])[0]

    for k, _, _, root_sg, station in sorted(joins, key=lambda r: (r[0], r[1], r[2]), reverse=True):
        if excluded_attachments and (root_sg["id"], station) in excluded_attachments:
            continue
        root_xz = [float(round(v)) for v in root_sg["nodes"][station][:2]]
        forbidden, _ = _road_masks(net, source_pois, claims, source_width, *root_xz, 1.0, 1)
        if not forbidden[0, 0]:
            break
    else:
        raise ValueError(f"north attachment: none of {len(joins)} rooted station "
                         f"candidates remain after keep-outs and "
                         f"{len(excluded_attachments or ())} physical refusals")
    root = "north-root-junction"
    points = [[*root_xz, False]] + [list(p) for p in path[k:]]
    allowed = set(coarse["phase"]["allowed_biomes"])
    # Refine road/sea transition points against the real fine plane.
    for n, p in enumerate(points):
        if not p[2]:
            p[:2] = _dry_point(fields, p[:2], allowed, blocked=blocked)
    points[0][:2] = root_xz
    # Short wet runs remain potential structures, judged by the existing span gate.
    n = 0
    while n < len(points):
        if not points[n][2]:
            n += 1; continue
        end = n
        while end + 1 < len(points) and points[end+1][2]:
            end += 1
        if n > 0 and end+1 < len(points) and math.dist(points[n-1][:2], points[end+1][:2]) <= net.MAX_BRIDGE_SPAN_M:
            del points[n:end+1]
            continue
        n = end+1
    nodes = {root: {"xz": root_xz, "kind": "junction", "island": "north-generated",
                    "provenance": "a station of this run's generated rooted road network",
                    "level_y": float(root_sg["profile_y"][station])}}
    edges = []; terminals = {}; transport = []; last = root; pending = None
    def add_node(p):
        nid = f"north-node-{len(nodes):04d}"
        nodes[nid] = {"xz": list(p[:2]), "kind": "waypoint", "island": "north-generated",
                      "provenance": "coarse itinerary refined against this seed's 1m field"}
        return nid
    def add_road(a, b):
        f = _field_for(fields, nodes[a]["xz"], nodes[b]["xz"])
        sid = f"north-road-{len(edges):04d}"
        for nid in (a, b):
            nodes[nid]["patch"] = f.id
        edges.append({"id": sid, "a": a, "b": b, "cls": "trunk", "pri": 1,
                      "patch": f.id, "why": "generated north itinerary"})
        return sid
    def terminal(nid, sea, sid, onward=None):
        nodes[nid]["xz"] = _landing_point(fields, nodes[nid]["xz"], sea, allowed,
                                          blocked=blocked, onward=onward)
        import north_transport as NT
        nodes[nid]["level_y"] = NT._road_deck_y()
        tid = f"north-dock-{len(terminals):04d}"
        terminals[tid] = {"xz": list(nodes[nid]["xz"]), "sea_xz": list(sea),
                          "node_id": nid, "segment_id": sid, "final_departure": False}
        return tid
    i = 1
    while i < len(points):
        if points[i][2]:
            end = i
            while end+1 < len(points) and points[end+1][2]:
                end += 1
            if end+1 >= len(points):
                raise ValueError("north itinerary ends at sea, not a constructible shore")
            if not edges or edges[-1]["b"] != last:
                raise ValueError("north ferry departure has no physical road-ground approach")
            a = terminal(last, points[i][:2], edges[-1]["id"])
            arrival = add_node(points[end+1])
            onward = points[end+2] if end+2 < len(points) else None
            b = terminal(arrival, points[end][:2], "",
                         onward[:2] if onward and not onward[2] else None)
            transport.append({"id": f"north-ferry-{len(transport):04d}", "a": a, "b": b,
                              "sea_route": [p[:2] for p in points[i:end+1]]})
            last = arrival; pending = b; i = end+2; continue
        p = points[i]
        if math.dist(nodes[last]["xz"], p[:2]) < 4.0:
            i += 1; continue
        # One search edge per fine route keeps the survey/corridor bounds honest.
        nid = add_node(p); sid = add_road(last, nid)
        if pending:
            terminals[pending]["segment_id"] = sid; pending = None
        last = nid; i += 1
    if pending:
        raise ValueError(f"north arrival {pending} has 0m of constructible road beyond its dock")
    if not edges:
        raise ValueError("north itinerary has 0 generated road-ground legs")
    # The final departure sails towards the actual next biome's nearest coast.
    last_p = points[-1][:2]
    f = _field_for(fields, last_p, last_p, margin=64.0)
    ii, jj = np.nonzero((f.h < 27.0) & (f.biome != 255))
    if not len(ii):
        raise ValueError(f"north frontier {last_p}: 0 navigable departure cells in fine patch")
    xy = np.column_stack((f.x0 + jj*f.step, f.z0 + ii*f.step))
    dist = np.linalg.norm(xy-np.asarray(last_p), axis=1)
    # Prefer north-facing navigable water, but do not fabricate it if absent.
    candidates = np.nonzero((xy[:, 1] >= last_p[1]) & (dist >= 12.0))[0]
    if not len(candidates):
        raise ValueError(f"north frontier {last_p}: 0 north-facing navigable departure cells")
    sea = xy[candidates[np.argmin(dist[candidates])]].tolist()
    final = terminal(last, sea, edges[-1]["id"])
    terminals[final]["final_departure"] = True
    for edge in edges:
        edge["patch"] = _field_for(fields, nodes[edge["a"]]["xz"],
                                   nodes[edge["b"]]["xz"]).id
    return {"schema_version": 1, "seed": worldseed.seed(), "world": worldseed.world(),
            "provisional": True, "phase": coarse["phase"], "nodes": nodes,
            "required_connections": base["connection_requirements"],
            "road_edges": edges, "terminals": terminals, "transport": transport,
            "final_departure": final, "frontier": {**coarse["frontier"],
                "road_endpoint_xz": list(nodes[last]["xz"])},
            "attachment": {"node": root, "segment_id": root_sg["id"],
                           "station": station, "height_y": nodes[root]["level_y"]}}


def load_itinerary(path, *, provisional_ok=False) -> dict:
    doc = yaml.safe_load(Path(path).read_text()) or {}
    worldseed.require_scope("north itinerary", path, found_seed=doc.get("seed"),
                            found_world=doc.get("world"))
    if doc.get("schema_version") != 1 or not doc.get("road_edges") or not doc.get("terminals"):
        raise ValueError(f"{path}: north itinerary has no complete road/transport population")
    if not isinstance(doc.get("provisional"), bool):
        raise ValueError(f"{path}: provisional state is unread")
    if doc["provisional"] and not provisional_ok:
        raise ValueError(f"{path}: north itinerary is PROVISIONAL, not buildable")
    final = doc.get("final_departure")
    if final not in doc["terminals"] or not doc["terminals"][final].get("final_departure"):
        raise ValueError(f"{path}: final departure terminal is absent")
    edges = {e["id"]: e for e in doc["road_edges"]}
    if len(edges) != len(doc["road_edges"]):
        raise ValueError(f"{path}: duplicate north road ids")
    paired = set()
    for pair in doc.get("transport", []):
        if pair.get("a") == pair.get("b") or any(pair.get(k) not in doc["terminals"] for k in ("a", "b")):
            raise ValueError(f"{path}: ferry {pair.get('id')} is not a pair of distinct docks")
        for tid in (pair["a"], pair["b"]):
            if tid in paired:
                raise ValueError(f"{path}: terminal {tid} belongs to multiple voyages")
            paired.add(tid)
    for tid, terminal in doc["terminals"].items():
        if tid != final and tid not in paired:
            raise ValueError(f"{path}: terminal {tid} is a lone boat prop, not paired transport")
        if bool(terminal.get("final_departure")) != (tid == final):
            raise ValueError(f"{path}: final departure marker is not unique")
        edge = edges.get(terminal.get("segment_id"))
        nid = terminal.get("node_id")
        if edge is None or nid not in (edge["a"], edge["b"]):
            raise ValueError(f"{path}: terminal {tid} has no serving north road endpoint")
        node = (doc.get("nodes") or {}).get(nid)
        if node is None or list(node["xz"]) != list(terminal["xz"]):
            raise ValueError(f"{path}: terminal {tid} is not on its road node")
    if not doc["provisional"] and (
            doc.get("route_refusals") or doc.get("base_route_refusals")
            or set(doc.get("routed_road_ids") or []) != set(edges)):
        raise ValueError(f"{path}: final itinerary omits or refuses required road-ground")
    from roads.north_connectivity import require_connected_itinerary
    require_connected_itinerary(doc)
    return doc


def _north_route_builders(net, corr, raw):
    """Use canonical solo remedies, then keep their decisions on water rebuilds."""
    def first(*, trim=None):
        return net.adjacency_reroute(
            corr, lambda guidance: raw(trim=trim, extra_guidance=guidance))

    rec, joint, base_trim = net.build_past_drowned(first)
    worst = net.span_worst(rec)
    if worst > net.MAX_BRIDGE_SPAN_M:
        try:
            land, land_joint = raw(land_only=True, trim=base_trim)
            net.require_span_ceiling(land)
        except net.DrownedFootprint:
            raise
        except ValueError as exc:
            (rec, joint, base_trim), price = net.span_reprice(
                corr, lambda: net.build_past_drowned(first),
                first_worst=worst, land_exc=exc)
            rec["span_reprice"] = price
        else:
            land["land_only_retry"] = {
                "first_attempt_worst_span_m": worst,
                "length_penalty_m": round(land["length_m"] - rec["length_m"], 1),
                "why": "first route exceeded the canonical bridge span ceiling; "
                       "re-routed with water forbidden"}
            rec, joint = land, land_joint
    adjacency = rec.get("adjacency_reroute")
    drowned = rec.get("drowned_terminus")
    retry = rec.get("land_only_retry")
    price = rec.get("span_reprice")

    def rebuild(*, extra_forbid=None, extra_guidance=None, **kw):
        if adjacency is not None:
            prior = net.adjacency_guidance(corr, adjacency["hints"])
            extra_guidance = (prior if extra_guidance is None
                              else prior + extra_guidance)
        if retry is not None:
            kw["land_only"] = True
        rebuilt, rebuilt_joint = net.at_water_price(
            corr, None if price is None else price["factor"],
            lambda: raw(extra_forbid=extra_forbid,
                        extra_guidance=extra_guidance, **kw))
        for name, value in (("adjacency_reroute", adjacency),
                            ("drowned_terminus", drowned),
                            ("land_only_retry", retry), ("span_reprice", price)):
            if value is not None:
                rebuilt[name] = value
        return rebuilt, rebuilt_joint

    return rec, joint, net.tracked_build(net.keep_trim(rebuild, base_trim), None)


def _north_gate_diagnostic(net, rec, gate, fld, pois):
    """Return the failing instrument's binding, not an unrelated CLEAR reading."""
    if gate == "residual_infeasible":
        spans = rec["residual_infeasible"]
        return {"id": rec["id"], "verdict": "REFUSED",
                "why": spans[0]["why"], "residual_infeasible": spans}
    if gate == "write_gate":
        rec["write_gate"] = net.write_gate(rec, pois, worldseed.seed())
        return net.write_gate_rejection(rec)
    if gate == "profile_constraints":
        return net.profile_constraint_rejection(rec)
    if gate == "self_adjacency":
        return net.self_adjacency_rejection(rec)
    if gate == "terminal_landing":
        return net.terminal_landing_rejection(rec, fld)
    if gate == "uncensused":
        return rec["census"]
    if gate == "native_profile_prerequisite":
        # plan_refusal has already removed the invalid model. Rechecking it
        # here would replace the original validation error with "missing".
        status = rec["native_profile_status"]
        return {"id": rec["id"], "verdict": "PREREQUISITE",
                "why": status["why"], "native_profile_status": status}
    if gate == "span":
        return {"worst_span_m": net.span_worst(rec),
                "ceiling_m": net.MAX_BRIDGE_SPAN_M,
                "crossings": rec["crossings"]}
    raise ValueError(f"unclassified canonical north road gate {gate!r}")


def _held_bank_exit(road, joint):
    """Only a continuous fixed-height run back to a deck owns the dry lip."""
    level = joint["lo"][-1]
    for k in range(len(road["is_bridge"]) - 1, -1, -1):
        if joint["lo"][k] != level or joint["hi"][k] != level:
            return None
        if road["is_bridge"][k]:
            return level
    return None


def _retain_writer_profile(roads, joints, pads, fields, net, judged, cache):
    """Retry a lowered junction once, holding the worst affected solo profile."""
    candidates = []
    for road in roads:
        sid = road["id"]
        original = judged[sid]
        if (road["profile_y"] == original or joints[sid].get("pinned")
                or road.get("writer_water", {}).get("final_verdict") != "CLEAR"):
            continue
        reading = cache.get((sid, tuple(road["profile_y"])))
        if not reading or not reading["steps"] or reading["verdict"] != "REFUSED":
            continue
        y = np.asarray(original)
        if (np.any(y < joints[sid]["lo"]) or np.any(y > joints[sid]["hi"])
                or not np.any(y > road["profile_y"])):
            continue
        candidates.append((reading["steps"], sid))
    if not candidates:
        return None
    _, sid = max(candidates)
    y = np.asarray(judged[sid])
    # Use equality bounds, not pinned=True: this road must also receive
    # the new joint readings in its published native profile.
    retry = {**joints, sid: dict(joints[sid], lo=y.copy(), hi=y.copy(), y0=y)}
    trial = [dict(road) for road in roads]
    result = net.apply_junction_datums(trial, retry, pads)
    if result["refused"]:
        return None
    for old, road in zip(roads, trial):
        if "native_profile_model" not in road:
            return None
        if old["profile_y"] == road["profile_y"]:
            continue
        grade = net.road_requirements.measure_ground_grade(road)
        if net.road_requirements.ground_grade_refusal(grade, road["cls"]):
            return None
        key = (road["id"], tuple(road["profile_y"]))
        if key not in cache:
            cache[key] = net.writer_water(road, net._measurement_field(fields, road))
        reading = cache[key]
        if net.final_verdict(net.water_public(reading) | net.judged_public(reading)) != "CLEAR":
            return None
    for old, road in zip(roads, trial):
        old.clear()
        old.update(road)
    return result


def _joint_routed_profiles(base, segments, joints, fields, net, plan_state,
                           *, provisional):
    """Keep provisional base survey debt; never authorize it for construction."""
    participants = plan_state["pads"]
    base_ids = {s["id"] for s in base["segments"]}
    combined = base["segments"] + segments
    all_joints = {**plan_state["joints"], **joints}
    # A dry cap can overlap the last level run beyond a bridge. Fit it
    # before publishing shared readings: even a small offset can turn the
    # existing bank's outer slope into a new impassable terrain step.
    arrivals = {road["to"]: road for road in combined if "to" in road}
    for road in segments:
        incoming = arrivals.get(road.get("from"))
        if incoming is None or road["is_bridge"][0] or incoming["is_bridge"][-1]:
            continue
        level = _held_bank_exit(incoming, all_joints[incoming["id"]])
        if level is None:
            continue
        joint = all_joints[road["id"]]
        reach = joint["rung"] * np.asarray(joint["s"])
        lo = np.maximum(joint["lo"], level - reach)
        hi = np.minimum(joint["hi"], level + reach)
        if np.any(lo > hi):
            continue
        all_joints[road["id"]] = {**joint, "lo": lo, "hi": hi,
                                  "y0": np.clip(joint["y0"], lo, hi)}
    for seg in combined:
        sid = seg["id"]
        joint = all_joints[sid]
        # Do not buy joint feasibility with a grade the road gate will
        # reject. An already relaxed solo fit still faces the emitted-grade
        # check below; never allow it to climb further.
        ceiling = max(net.routemod.GRADE[seg["cls"]], joint["rung"])
        ladder = joint["ladder"]
        if any(rung > ceiling for rung in ladder):
            all_joints[sid] = {**joint, "ladder": [rung for rung in ladder if rung <= ceiling]}
    judged = {s["id"]: list(s["profile_y"]) for s in combined}
    jd = net.water_after_joint(
        combined, all_joints, participants, fields, judged,
        plan_state["water_cache"])
    if not jd["refused"]:
        retry = _retain_writer_profile(combined, all_joints, participants, fields, net,
                                       judged, plan_state["water_cache"])
        if retry is not None:
            jd = retry
    refused, base_refused, rejected_ids = [], [], set()

    def record(sid, kind, diagnostic):
        rec = {"id": sid, "kind": kind, "error": str(diagnostic),
               "diagnostic": diagnostic}
        if provisional and sid in base_ids:
            base_refused.append(rec)
        else:
            refused.append(rec)
            rejected_ids.add(sid)

    joint_refusals = {r["id"]: net.junction_rejection(r)
                      for r in jd["refused"]}
    for sg in combined:
        sid = sg["id"]
        if sid in joint_refusals:
            sg["junction_datum"] = {"verdict": "REFUSED", **joint_refusals[sid]}
            record(sid, "joint", joint_refusals[sid])
        else:
            sg.setdefault("junction_datum", {})["verdict"] = "JOINED"
        key = (sid, tuple(sg["profile_y"]))
        reading = plan_state["water_cache"].get(key)
        if reading is None:
            reading = net.writer_water(sg, net._measurement_field(fields, sg))
            plan_state["water_cache"][key] = reading
        public = {**net.water_public(reading), **net.judged_public(reading)}
        water = sg.setdefault("writer_water", {})
        water.update(public)
        water["after_junction"] = public
        water["final_verdict"] = net.final_verdict(public)
        if reading.get("collar") is False:
            sg["connection_collar"] = False
        else:
            sg.pop("connection_collar", None)
        if water["final_verdict"] == "REFUSED":
            record(sid, "writer", public)
        # A north junction can steepen an existing base road, too.
        grade = net.road_requirements.measure_ground_grade(sg)
        reason = net.road_requirements.ground_grade_refusal(grade, sg["cls"])
        if reason is not None:
            record(sid, "authored_grade", reason)
    base["segments"] = [s for s in base["segments"]
                        if s["id"] not in rejected_ids]
    base["north_junction_datum"] = {
        "refused": jd["refused"], "pads_missing": plan_state["pads_missing"],
        "participants": len(participants)}
    return ([s for s in segments if s["id"] not in rejected_ids],
            refused, base_refused)


def _require_source_footprint(seg: dict, source_xz) -> None:
    """Require actual levelled ground at the source, not nominal node identity.

    Any terrain run may cover the source: a looping road can genuinely join
    there away from its first station. The writer owns both the end-cap/bridge
    convention and the inclusive level edge; batter is not walking coverage.
    Joint datum, profile and writer-water gates still judge the resulting road.
    """
    import ribbon
    foot = ribbon.lateral_and_y(
        np.asarray([p[:2] for p in seg["nodes"]], dtype=np.float64),
        np.asarray(seg["profile_y"], dtype=np.float64),
        np.asarray(seg["is_bridge"], dtype=bool),
        float(source_xz[0]), float(source_xz[1]),
        terminal_caps=seg.get("terminal_caps"))
    half = ribbon.footprint_half_m(float(seg["width_m"]))
    if foot is None or foot[0] > half + ribbon.EDGE_EPS_M:
        raise ValueError(
            f"north road {seg['id']} would lose its physical source junction: "
            f"{list(source_xz)} outside its levelled footprint "
            f"(half-width {half:g} m, "
            f"distance {None if foot is None else foot[0]})")


class _DetachedNorthRoot(ValueError):
    """This first leg cannot reach its root on ground or a registered deck."""


def _require_root_candidate(seg, source_xz, crossings):
    try:
        _require_source_footprint(seg, source_xz)
    except ValueError as exc:
        # Real deck candidates still need the full post-joint deck proof.
        # A fixed profile datum alone also produces an abutment row, so
        # that row by itself cannot stand in for a crossing.
        if isinstance(crossings.get("contract"), dict):
            if any(c.get("crossing_id") and c.get("segment_id") in (None, seg["id"])
                   for c in seg.get("crossings", ())):
                return
            if (any(h.get("node") == seg["from"] for h in seg.get("abutments", ()))
                    and any((c.get(end) or {}).get("node") == seg["from"]
                            for c in crossings.get("declared", ())
                            for end in ("bank_a", "bank_b"))):
                return
        raise _DetachedNorthRoot(str(exc)) from exc


def _source_crossing_population(segments: list, crossings: dict, net) -> dict:
    """The detected population exported and used for source walking proof."""
    owners = {s["id"]: s for s in segments}
    detected = []
    for sg in segments:
        for raw in sg.get("crossings", []):
            if raw.get("segment_id") not in (None, sg["id"]):
                raise ValueError(
                    f"{raw.get('crossing_id')}: crossing owner is not {sg['id']}")
            detected.append(raw | {"segment_id": sg["id"]})
    retained, collapse = net.boardwalk.collapse_duplicate_declarations(detected)
    handoffs = [a | {"segment_id": sg["id"], "cls": sg.get("cls")}
                for sg in segments for a in sg.get("abutments", [])]
    corpus = {**crossings, "detected": retained,
              "abutment_handoffs": handoffs,
              "north_crossing_collapse": collapse}
    # Same declared-wins identity rule as boardwalk.crossing_corpus.
    by_id = {c["crossing_id"]: c
             for c in [*retained, *crossings.get("declared", [])]}
    return {"corpus": corpus, "by_id": by_id, "owners": owners,
            "collapse": collapse}


def _source_preview(fields, segments, net):
    """One lazy terrain/route model for an unchanged final-profile batch."""
    result = None

    def get():
        nonlocal result
        if result is None:
            started = time.monotonic()
            print(f"north source terrain start segments={len(segments)}", flush=True)
            planned, _ = planned_surface(fields, segments, net)
            routes = tuple({"seg": s["id"], "nodes": [p[:2] for p in s["nodes"]],
                            "levels": s["profile_y"],
                            "half_width_m": float(s["width_m"]) / 2.0}
                           for s in segments)
            result = planned, routes
            print(f"north source terrain complete segments={len(segments)} "
                  f"seconds={time.monotonic()-started:.3f}", flush=True)
        return result

    return get


def _require_forward_departure(seg, segments):
    """A shared junction is allowed; travelling back down its incoming line is not."""
    nodes = seg["nodes"]
    x, z = nodes[0][:2]
    dx, dz = nodes[1][0] - x, nodes[1][1] - z
    length = math.hypot(dx, dz)
    if not length:
        raise CandidateRefusal("source_retrace", {"id": seg["id"], "overlap_m": 0.})
    # A tight return within a single segment can buy fictitious grade
    # distance even when the first chord leaves the junction cleanly.
    ux, uz = dx, dz
    for station in range(1, len(nodes) - 1):
        a, b = nodes[station], nodes[station + 1]
        vx, vz = b[0] - a[0], b[1] - a[1]
        dot = ux * vx + uz * vz
        if dot < 0 and abs(ux * vz - uz * vx) <= -dot / 4:
            overlap = min(math.hypot(ux, uz), math.hypot(vx, vz))
            raise CandidateRefusal("source_retrace", {
                "id": seg["id"], "station": station, "overlap_m": overlap})
        ux, uz = vx, vz
    dx, dz = dx / length, dz / length

    def straight_run(points, origin):
        reach = 0.
        for point in points:
            u, v = point[0] - origin[0], point[1] - origin[1]
            along = u * dx + v * dz
            if along < reach or abs(u * dz - v * dx) > 1e-8:
                break
            reach = along
        return reach

    def cells(a, b):
        # Index whole chords, including those crossing a bucket boundary.
        i, j = math.floor(a[0] / bucket), math.floor(a[1] / bucket)
        k, l = math.floor(b[0] / bucket), math.floor(b[1] / bucket)
        for cx in range(min(i, k), max(i, k) + 1):
            for cz in range(min(j, l), max(j, l) + 1):
                yield cx, cz

    def side(a, b, p):
        return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])

    for prior in segments:
        if prior is seg or prior.get("to") != seg["from"]:
            continue
        end = prior["nodes"][-1]
        offset = math.hypot(end[0] - x, end[1] - z)
        half = seg["width_m"] / 2
        if offset > half:
            continue
        # A wide bend can return far behind the junction. Check both full
        # ground legs; deck crossings have separate clearance checks.
        bucket = max(1., seg["width_m"])
        index = {}
        bridges = seg.get("is_bridge")
        for i in range(len(nodes) - 1):
            if bridges is not None and bridges[i] and bridges[i + 1]:
                continue
            for cell in cells(nodes[i], nodes[i + 1]):
                index.setdefault(cell, []).append(i)
        incoming = prior["nodes"]
        bridges = prior.get("is_bridge")
        travelled = 0.
        for k in range(len(incoming) - 1, 0, -1):
            a, b = incoming[k], incoming[k - 1]
            chord = math.hypot(b[0] - a[0], b[1] - a[1])
            if bridges is not None and bridges[k] and bridges[k - 1]:
                travelled += chord
                continue
            for i in (i for cell in cells(a, b) for i in index.get(cell, ())):
                c, d = nodes[i], nodes[i + 1]
                start_side, end_side = side(c, d, a), side(c, d, b)
                # A resampling station can land exactly on either chord.
                # Parallel chords have no unique intersection to measure.
                if (start_side == end_side or start_side * end_side > 0
                        or side(a, b, c) * side(a, b, d) > 0):
                    continue
                # Snapped endpoints can meet inside the shared junction.
                back = travelled + chord * start_side / (start_side - end_side)
                if back > half:
                    raise CandidateRefusal("source_retrace", {
                        "id": seg["id"], "predecessor": prior["id"],
                        "crossing_back_m": back})
            travelled += chord
        distance = straight_run(reversed(prior["nodes"]), end)
        if not distance:
            continue
        along = (end[0] - x) * dx + (end[1] - z) * dz
        overlap = min(distance + along, straight_run(nodes, nodes[0])) - max(0., along)
        if overlap > (half if offset else 0.):
            raise CandidateRefusal("source_retrace", {
                "id": seg["id"], "predecessor": prior["id"], "overlap_m": overlap})


def _require_source_connection(seg: dict, source_xz, *, fields: dict,
                               segments: list, crossings: dict, net,
                               population: dict, preview=None) -> None:
    """Ground coverage OR a registered, buildable deck carrying the source.

    A bridge flag is not a surface. Detected spans must carry their solved
    bank-level handoff; declared joiners must name this source's real abutment.
    Deck pieces and all construction guards come from the canonical builder.
    """
    _require_forward_departure(seg, segments)
    try:
        _require_source_footprint(seg, source_xz)
        return
    except ValueError as exc:
        ground_refusal = str(exc)
    bw = net.boardwalk
    corpus = population["corpus"]
    candidates = []
    for raw in seg.get("crossings", []):
        cid = raw.get("crossing_id")
        # The segment owns these records before corpus export adds segment_id.
        # Never relabel an explicitly foreign crossing as this segment's.
        if raw.get("segment_id") not in (None, seg["id"]):
            continue
        retained_id = population["collapse"]["collapsed"].get(cid, cid)
        retained = population["by_id"].get(retained_id)
        owner = (population["owners"].get(retained.get("segment_id"))
                 if retained is not None else None)
        if (cid and owner is not None
                and any(h.get("crossing_id") == retained_id
                        for h in owner.get("bank_level", []))):
            candidates.append((retained, None))
    for raw in crossings.get("declared", []):
        cid = raw.get("crossing_id")
        if not cid or not any((raw.get(end) or {}).get("node") == seg["from"]
                              for end in ("bank_a", "bank_b")):
            continue
        # Abutments are node-owned, as fill_from_the_contract specifies.
        # Bind that node to THIS road's real end and millimetre profile datum;
        # no crossing_id is invented for the producer's node-owned handoff.
        for h in seg.get("abutments", []):
            if (h.get("node") == seg["from"]
                    and h.get("ribbon_end_xz") == list(seg["nodes"][0][:2])
                    and h.get("within_clamp") is True
                    and h.get("level_y") is not None
                    and abs(float(h["level_y"]) - float(seg["profile_y"][0]))
                    <= 1e-3):
                candidates.append((raw, h))
    if not candidates:
        raise ValueError(ground_refusal + "; no registered source deck handoff")
    if not isinstance(crossings.get("contract"), dict):
        raise ValueError(ground_refusal + "; registered source deck needs "
                         "the canonical crossing contract")
    if preview is None:
        preview = _source_preview(fields, segments, net)
    planned, routes = preview()
    surface = bw.asm.Bed.applied(
        lambda x, z: planned.at(x, z)[0],
        "north planning model: measured Heightmap plus ribbon.stamp planned "
        "terrain; not saved-world evidence")
    failures = []
    for raw, source_handoff in candidates:
        c, _ = bw.fill_from_the_contract(raw, corpus)
        missing = [src for src in bw.SPAN_FROM_CROSSING.values()
                   if src != "segment_id" and c.get(src) is None]
        if missing or any((c.get(end) or {}).get("xz") is None
                          or (c.get(end) or {}).get("ground_y") is None
                          for end in ("bank_a", "bank_b")):
            failures.append(f"{c.get('crossing_id')}: incomplete deck contract")
            continue
        if (source_handoff is not None
                and abs(float(source_handoff["level_y"])
                        - float(c["required_deck_y"])) > 1e-3):
            failures.append(f"{c['crossing_id']}: source handoff datum mismatch")
            continue
        span = {dst: c[src] for dst, src in bw.SPAN_FROM_CROSSING.items()
                if src != "segment_id"}
        span.update(segment=c.get("segment_id") or seg["id"],
                    bank_a=dict(c["bank_a"]),
                    bank_b=dict(c["bank_b"]),
                    terminal_banks=list(c.get("terminal_banks") or []))
        H = float(span["deck_y_REQUIRED"])
        for spacing in bw.BENT_SPACINGS_M:
            try:
                pieces = bw.build_pieces(span, surface, H,
                                         bent_spacing_m=spacing,
                                         routes=routes)
                pieces, _ = bw.trim_buried_overhang(span, pieces, surface, H)
                verdict = bw.asm.verify(pieces, surface,
                                        note=f"{span['crossing_id']} source")
                guards = bw.run_guards(span, pieces, verdict, surface, H)
                guards["carriageway"].extend(bw.route_carriageway_guard(
                    span, pieces, surface, routes))
            except (ValueError, SystemExit) as exc:
                failures.append(str(exc))
                break
            if verdict["ok"] and not any(guards.values()) and any(
                    p.prefab == "wood_floor" and bw.tile_covers(p, *source_xz)
                    for p in pieces):
                return
            failures.append(f"{span['crossing_id']}: {guards}; "
                            "source must lie on a surviving deck floor")
            if verdict["ok"]:
                break
    raise ValueError(ground_refusal + "; deck refused: " + "; ".join(failures))


def _terminal_deck(road):
    """A detected span can supply a later road's source only at its owned end."""
    levels = {row["crossing_id"] for row in road.get("bank_level", ())}
    for span in reversed(road.get("crossings", ())):
        if ("bank_b" in span.get("terminal_banks", ())
                and span["crossing_id"] in levels
                and span["bank_b"]["xz"] == list(road["nodes"][-1][:2])):
            return span
    return None


def _deck_landing(incoming, raw, crossings, net, preview, *, successor=None):
    bw = net.boardwalk
    span = {key: raw[src] for key, src in bw.SPAN_FROM_CROSSING.items()
            if src != "segment_id"}
    span.update(segment=incoming["id"], bank_a=raw["bank_a"], bank_b=raw["bank_b"],
                terminal_banks=raw["terminal_banks"], bed_min_y=raw["gap_min_y"],
                status=raw["status"], terrain_segments=[incoming["id"]])
    if raw.get("segment_id") not in (None, incoming["id"]):
        raise ValueError(f"{raw['crossing_id']}: predecessor deck has a different owner")
    if any(c["crossing_id"] == raw["crossing_id"] for c in crossings.get("declared", ())):
        raise ValueError(f"{raw['crossing_id']}: predecessor deck is not independently owned")
    terrain, routes = preview()
    surface = bw.asm.Bed.applied(lambda x, z: terrain.at(x, z)[0],
                                "north terminal deck on planned terrain")
    deck = bw.prepare_geometry(span, surface, routes=routes)
    if not deck["verdict"] or not deck["verdict"]["ok"] or any(deck["guards"].values()):
        raise ValueError(f"{raw['crossing_id']}: terminal deck refused: {deck['guards']}")
    lip = bw.deck_landfall(span, deck["pieces"])["bank_b"]
    if not lip["has_deck"]:
        raise ValueError(f"{raw['crossing_id']}: no surviving terminal walking floor")
    if successor is not None:
        _require_source_footprint(successor, lip["xz"])
    return tuple(lip["xz"])


def _dry_deck_contacts(corr, span, lip, half):
    a = span["bank_a"]["xz"]
    b = span["bank_b"]["xz"]
    run = math.dist(a, b)
    if run == 0:
        raise ValueError("terminal deck has no measured dry-side direction")
    ux, uz = (b[0] - a[0]) / run, (b[1] - a[1]) / run
    x, z = lip
    i0, j0 = corr.cell_of(x, z)
    radius = math.ceil(half / corr.cell_m)
    points = []
    for i in range(max(0, i0 - radius), min(corr.m, i0 + radius + 1)):
        for j in range(max(0, j0 - radius), min(corr.m, j0 + radius + 1)):
            if corr.wet[i, j] or corr.blocked(i, j):
                continue
            point = tuple(map(float, corr.cell_world(i, j)))
            dx, dz = point[0] - x, point[1] - z
            if dx*dx + dz*dz <= half*half and dx*ux + dz*uz >= -1e-9:
                points.append(point)
    return sorted(points, key=lambda point: (math.dist(point, lip), point))


def _route_deck_successor(incoming, span, prior, fields, crossings, net, corr, width, fit):
    import ribbon

    zones = set(net.boardwalk.span_zones(span))
    pads = net._PLAN_PAD_KEEPOUTS()
    local = [road for road in prior if zones.intersection(
        set(ribbon.segment_zones(road["nodes"], road["is_bridge"], road["width_m"]))
        | pads.approach_zones(road))]
    lip = _deck_landing(incoming, span, crossings, net, _source_preview(fields, local, net))
    bank = span["bank_b"]["xz"]
    refusals = []
    for contact in _dry_deck_contacts(corr, span, lip, ribbon.footprint_half_m(width)):
        try:
            road, joint = fit(contact, lip)
            _require_source_footprint(road, lip)
            reason = net.road_requirements.ground_grade_refusal(
                net.road_requirements.measure_ground_grade(road), road["cls"])
            if reason:
                raise ValueError(reason)
            if road["writer_water"]["final_verdict"] != "CLEAR":
                raise ValueError(str(road["writer_water"]["final_verdict"]))
            _deck_landing(incoming, span, crossings, net,
                          _source_preview(fields, [*local, road], net), successor=road)
        except ValueError as exc:
            refusals.append({"contact": contact, "why": str(exc)})
        else:
            return road, joint
    raise CandidateRefusal("terminal_deck_handoff", {
        "crossing": span["crossing_id"], "bank": bank, "lip": lip, "refusals": refusals})


def _north_corridor(doc, edge, fields, net, obstacles):
    import field as fieldmod
    import route

    corr = route.Corridor(fields[edge["patch"]], cell_m=1.0, grade_max=route.GRADE_CEILING,
                          bridge_entry_cost_m=300.0, bridge_per_m_cost=15.0)
    width = net.WIDTH_M[edge["cls"]]
    forbid, corr.soft = _road_masks(net, obstacles, net.pad_claims(), width,
                                    corr.x0, corr.z0, corr.cell_m, corr.m)
    permitted = [k for k, v in fieldmod.BIOME_NAMES.items()
                 if v.replace(" ", "").lower() in doc["phase"]["allowed_biomes"]]
    corr.forbid = forbid | ~np.isin(corr.Bi, permitted + [8])
    return corr


def _avoid_return_lane(corr, incoming, start, target, rejected):
    """Keep the common junction, but route around the approach behind it."""
    width = rejected["width_m"]
    # The width mask skips the junction itself. A short incoming run
    # can lie entirely inside it, leaving the reverse first step open.
    i, j = corr.cell_of(*rejected["nodes"][0][:2])
    u, v = corr.cell_of(*rejected["nodes"][1][:2])
    endpoints = (corr.cell_of(*start), corr.cell_of(*target), (i, j))
    for cell in ((u, v), (i + int(np.sign(u - i)), j + int(np.sign(v - j)))):
        if cell not in endpoints:
            corr.forbid[cell] = True
    radius = math.ceil(width / corr.cell_m)
    for point in reversed(incoming["nodes"]):
        if min(math.dist(point[:2], start), math.dist(point[:2], target)) <= width + corr.cell_m:
            continue
        i, j = corr.cell_of(*point[:2])
        rows = slice(max(0, i - radius), min(corr.m, i + radius + 1))
        cols = slice(max(0, j - radius), min(corr.m, j + radius + 1))
        if rows.stop <= rows.start or cols.stop <= cols.start:
            continue
        ii, jj = np.ogrid[rows, cols]
        corr.forbid[rows, cols] |= (ii - i)**2 + (jj - j)**2 <= radius**2


def _overlap_windows(fields, primary, a, b):
    """Only extend the search over matching samples of the same north survey."""
    if not primary.id.startswith("north-search-"):
        return
    for key, other in sorted(_aligned_fields(fields)):
        if (key != other.id or not key.startswith("north-search-")
                or other.id == primary.id or other.n != primary.n
                or not other.contains(*a, margin=32.) or not other.contains(*b, margin=32.)):
            continue
        dx, dz = int(other.x0 - primary.x0), int(other.z0 - primary.z0)
        if max(abs(dx), abs(dz)) >= primary.n:
            continue

        def overlap(x, z):
            return (slice(max(0, z), primary.n + min(0, z)),
                    slice(max(0, x), primary.n + min(0, x)))

        left, right = overlap(dx, dz), overlap(-dx, -dz)
        if (np.array_equal(primary.h[left], other.h[right])
                and np.array_equal(primary.biome[left], other.biome[right])):
            yield other


def _retry_frozen_links(doc, base, segments, original, refused, fields, net,
                        census, state, pois, obstacles, deck_sources):
    """Recover dry links without treating cut-off proposals as fixed ground."""
    from north_detour import frozen_joints, recover

    candidates = {road["id"]: road for road in segments}
    predecessors = {e["b"]: e["id"] for e in doc["road_edges"]}
    successors = {road["from"]: road for road in segments}
    survivors = {}
    for edge in doc["road_edges"]:
        sid, prior = edge["id"], predecessors.get(edge["a"])
        if sid in candidates and (prior is None or prior in survivors):
            survivors[sid] = candidates[sid]
    incoming = {road["to"]: road for road in survivors.values()}
    by_id = {}
    for failure in refused:
        by_id.setdefault(failure["id"], []).append(failure)
    suffix_refusals = []
    recovered = set()
    for edge in doc["road_edges"]:
        sid = edge["id"]
        prior = predecessors.get(edge["a"])
        if sid in candidates and sid not in survivors:
            if prior not in survivors:
                diagnostic = {"predecessor": prior}
                suffix_refusals.append({"id": sid, "kind": "source_predecessor",
                                        "error": str(diagnostic), "diagnostic": diagnostic})
                continue
            # The missing source was recovered. The old suffix was judged
            # without that road, so it must earn its joint again.
            road = candidates[sid]
            combined = [*base["segments"], *survivors.values(), road]
            try:
                joint = net.apply_junction_datums(combined, frozen_joints(combined), state["pads"])
            except ValueError as exc:
                suffix_refusals.append({"id": sid, "kind": "joint_retry_prerequisite",
                                        "error": str(exc), "diagnostic": {"why": str(exc)}})
                continue
            if not joint["refused"]:
                survivors[sid] = incoming[edge["b"]] = road
                continue
            diagnostics = [net.junction_rejection(r) for r in joint["refused"]]
            failures = [{"id": sid, "kind": "joint", "error": str(d), "diagnostic": d}
                        for d in diagnostics]
            suffix_refusals.extend(failures)
            by_id[sid] = failures
        errors = by_id.get(sid)
        if (not errors or len(errors) != 1 or sid in deck_sources
                or (prior is not None and prior not in survivors)
                or any(doc["nodes"][edge[end]]["kind"] != "waypoint" for end in ("a", "b"))):
            continue
        failure, = errors
        diagnostic = failure["diagnostic"]
        if failure["kind"] == "joint" and census is not None:
            binding = diagnostic.get("junction_binding")
            if not binding or not binding.get("xz") or binding.get("exact_interpolation") != "INFEASIBLE":
                continue
            blocker = binding["with"]
            if blocker not in survivors and not any(road["id"] == blocker for road in base["segments"]):
                continue
            # Avoid the measured conflict, but join at the actual source road.
            predecessor = incoming.get(edge["a"])
            if predecessor is None:
                predecessor = next((road for road in reversed(base["segments"])
                                    if road["to"] == edge["a"]), None)
            witness = binding["xz"]
        elif failure["kind"] == "writer":
            witness = diagnostic.get("worst_at")
            if (not witness or not diagnostic.get("steps") or diagnostic["drained"]
                    or diagnostic.get("water_fill_clips") or diagnostic.get("arrival_failures")):
                continue
            predecessor = incoming.get(edge["a"])
        else:
            continue
        if (predecessor is None or predecessor["to"] != edge["a"]
                or _terminal_deck(predecessor) is not None):
            continue
        fld = net._measurement_field(fields, edge)
        corr = _north_corridor(doc, edge, fields, net, obstacles)

        def check(road):
            _require_source_footprint(road, predecessor["nodes"][-1])
            _require_forward_departure(road, [predecessor])
            return (not net.plan_refusal(road, pois, worldseed.seed(), fld=fld, coverage=False)
                    and {edge["a"], edge["b"]} <= net._served_nodes(road))

        dock = next((t for t in doc["terminals"].values()
                     if t["node_id"] == edge["b"] and t["segment_id"] == sid), None)
        fixed = [*base["segments"], *survivors.values()]
        road = recover(net, fld, corr, edge, obstacles, census, state["pads"],
                       fixed, predecessor, original[sid], witness, check, dock=dock)
        outgoing = successors.get(edge["b"])
        if (road is None and dock is None and outgoing is not None
                and outgoing["id"] not in survivors and failure["kind"] == "joint"):
            def check_bend(candidate):
                _require_forward_departure(outgoing, [candidate])
                return check(candidate)

            road = recover(net, fld, corr, edge, obstacles, census, state["pads"],
                           fixed, predecessor, original[sid], witness, check_bend,
                           outgoing=outgoing)
        if road is None:
            continue
        road["write_gate"] = net.write_gate(road, pois, worldseed.seed())
        road["zones_carriageway"] = sorted([list(z) for z in net.zones_of_segment(road)])
        road["zdo_cost"] = len(road["zones_carriageway"])
        if failure["kind"] == "joint":
            road["junction_retry"] = binding
        else:
            road["protected_rim_retry"] = {"previous_steps": diagnostic["steps"], "worst_at": witness}
        survivors[sid] = incoming[edge["b"]] = road
        recovered.add(sid)
    return ([survivors[e["id"]] for e in doc["road_edges"] if e["id"] in survivors],
            [failure for failure in (*refused, *suffix_refusals) if failure["id"] not in recovered])


def _shortcut_folds(doc, segments, joints, fields, net, census, pads, pois, obstacles,
                    sources, lines, deck_sources, returns):
    """Bypass folds only across private, generated routing waypoints."""
    from collections import Counter
    from copy import deepcopy
    from north_detour import _shortcut_road, frozen_joints

    def conflicts(group):
        trial = deepcopy(group)
        profiles = frozen_joints(trial)
        for profile in profiles.values():
            profile["pinned"] = False
        return net.apply_junction_datums(trial, profiles, pads)["refused"]

    edges = doc["road_edges"]
    if len(segments) < 4:
        return
    protected = {doc["attachment"]["node"]}
    protected.update(t["node_id"] for t in doc["terminals"].values())
    degree = Counter(n for e in edges for n in (e["a"], e["b"]))
    by_id = {e["id"]: e for e in edges}
    candidates = []
    for i in range(1, len(segments)-2):
        before, left, right, after = segments[i-1:i+3]
        mid = left["to"]
        if (mid != right["from"] or mid in protected or degree[mid] != 2
                or doc["nodes"][mid]["kind"] != "waypoint"
                or doc["nodes"][mid].get("island") != "north-generated"
                or left["from"] in protected or right["to"] in protected
                or before["to"] != left["from"] or after["from"] != right["to"]
                or left["cls"] != right["cls"]
                or any(r["id"] in deck_sources or r.get("arrival_contracts")
                       or r.get("crossings") or any(r["is_bridge"]) for r in (left, right))):
            continue
        candidates.append((i, right["id"]))
    if not candidates:
        return
    try:
        pairs = {frozenset(r["binding"]["segments"]) for r in conflicts(segments)}
    except ValueError:
        # Incomplete native records still go to the authoritative joint gate.
        return
    eligible = {rid for _, rid in candidates}

    def bypass(corr, left, right, after):
        # Protect the departure in reverse so the new arrival cannot
        # borrow the next leg's run. Never mutate the validation masks.
        from copy import copy
        grid = copy(corr)
        grid.forbid = corr.forbid.copy()
        grid.forbid_all_water = True
        start, end = left["nodes"][0], right["nodes"][-1]
        _avoid_return_lane(grid, dict(after, nodes=after["nodes"][::-1]), end, start,
                           dict(right, nodes=right["nodes"][::-1]))
        path = grid._astar(grid.cell_of(*start), grid.cell_of(*end))
        if path and len(path) >= 2:
            path = [start, *path[1:-1], end]
            if (net._bank_path_allowed(corr, path, None)
                    and not net._route_crosses_forbid(corr, path, None)):
                yield path

    # Work downstream: a replacement can itself be the incoming leg
    # of the next fold. Account for every row removed by earlier splices.
    removed = 0
    for position, expected in candidates:
        i = position - removed
        if i+2 >= len(segments) or segments[i+1]["id"] != expected:
            continue
        before, left, right, after = segments[i-1:i+3]
        lid, rid = left["id"], right["id"]
        if rid not in returns and frozenset((lid, rid)) not in pairs:
            continue
        middle = None
        if lid in returns:
            # Neither pair alone can satisfy both joins. Both interior
            # waypoints must independently qualify for removal.
            if i < 2 or rid not in returns or lid not in eligible or before["id"] in returns:
                continue
            if (before["to"] != left["from"] or segments[i-2]["to"] != before["from"]
                    or before["patch"] != left["patch"] or left["patch"] != right["patch"]
                    or before.get("abutments") or left.get("abutments")
                    or right.get("abutments") or len(right["nodes"]) < 2):
                continue
            i -= 1
            before, left, middle = segments[i-1:i+2]
            lid = left["id"]
        if lid not in by_id or rid not in by_id:
            continue
        edge = dict(by_id[rid], a=left["from"])
        if left["patch"] != right["patch"]:
            # Cross a survey seam only on a window covering the entire
            # replacement and agreeing with both original measurements.
            ends = left["nodes"][0], right["nodes"][-1]
            def covering(patch):
                primary = fields[patch]
                if all(primary.contains(*p, margin=32.) for p in ends):
                    yield primary.id
                for other in _overlap_windows(fields, primary, *ends):
                    yield other.id

            options = set(covering(left["patch"]))
            patch = next((p for p in covering(right["patch"]) if p in options), None)
            if patch is None:
                continue
            edge["patch"] = patch
        corr = _north_corridor(doc, edge, fields, net, obstacles)

        def valid(road):
            _require_forward_departure(road, [before])
            if after["id"] not in returns:
                _require_forward_departure(after, [road])
            _require_source_footprint(road, sources[lid])
            return ({edge["a"], edge["b"]} <= net._served_nodes(road)
                    and not net.plan_refusal(road, pois, worldseed.seed(), fld=corr.fld, coverage=False)
                    and not net.road_requirements.ground_grade_refusal(
                        net.road_requirements.measure_ground_grade(road), road["cls"])
                    and not conflicts([before, road, after]))

        # Carry the actual incoming datum into the native bank-level run.
        # Do not turn the generated waypoint into a permanent height pin.
        source = net.specmod.NODES[edge["a"]]
        if middle is not None:
            road = _shortcut_road(net, corr, edge, left, right, obstacles, census, valid,
                                  paths=bypass(corr, left, right, after))
        else:
            net.specmod.NODES[edge["a"]] = dict(source, patch=edge["patch"],
                                                level_y=left["profile_y"][0])
            try:
                road = _shortcut_road(net, corr, edge, left, right, obstacles, census, valid)
            finally:
                net.specmod.NODES[edge["a"]] = source
        # Inland waypoints need exact contact, not a level dock apron.
        # Keep the source height in the fitter while releasing only the
        # temporary bank run; never release an authored height or a deck.
        if (road is None and middle is None and source["kind"] == "waypoint"
                and source.get("island") == "north-generated" and "level_y" not in source
                and not left.get("abutments") and _terminal_deck(before) is None):
            road = _shortcut_road(net, corr, edge, left, right, obstacles, census, valid,
                                  inland=True)
        if road is None:
            continue
        road["write_gate"] = net.write_gate(road, pois, worldseed.seed())
        road["zones_carriageway"] = sorted(map(list, net.zones_of_segment(road)))
        road["zdo_cost"] = len(road["zones_carriageway"])
        obsolete = [left] if middle is None else [left, middle]
        segments[i:i+len(obsolete)+1] = [road]
        removed += len(obsolete)
        if after["id"] in returns:
            try:
                _require_forward_departure(after, [road])
            except CandidateRefusal as failure:
                returns[after["id"]] = dict(id=after["id"], kind=failure.stage,
                                            diagnostic=failure.reason, error=str(failure))
            else:
                returns.pop(after["id"])
        by_id[rid].update(edge)
        sources[rid] = sources[lid]
        replaced = {rid}
        for old in obsolete:
            sid = old["id"]
            replaced.add(sid)
            edges.remove(by_id.pop(sid))
            doc["nodes"].pop(old["to"])
            net.specmod.NODES.pop(old["to"], None)
            sources.pop(sid)
            joints.pop(sid)
            returns.pop(sid, None)
        joints[rid] = dict(frozen_joints([road])[rid], pinned=False)
        lines[:] = [line for line in lines if line["id"] not in replaced]
        lines.append(dict(id=rid, patch=road["patch"], nodes=road["nodes"]))
        returns.pop(rid, None)


def _retry_folded_exits(doc, segments, joints, fields, net, census, pads, pois,
                        obstacles, sources, lines, deck_sources, returns):
    """Keep the approach (including any bridge) and refit only its dry exit."""
    from north_detour import frozen_joints, recover

    edges = {edge["id"]: edge for edge in doc["road_edges"]}
    docks = {t["node_id"]: t for t in doc["terminals"].values()}
    for i in range(1, len(segments)):
        failed = segments[i]
        sid = failed["id"]
        if sid not in returns or sid in deck_sources:
            continue
        edge = edges[sid]
        dock = docks.get(edge["b"])
        if dock is not None:
            # A ferry ends the land chain. Its incoming road need not be
            # adjacent in publication order when another branch shares the join.
            fixed = [r for r in segments if r is not failed and edge["a"] in (r["from"], r["to"])]
            before = next((r for r in reversed(fixed) if r["to"] == edge["a"]), None)
            if before is None or any(r["from"] == edge["b"] for r in segments):
                continue
            after = None
        else:
            if i+1 == len(segments):
                continue
            before, after = segments[i-1], segments[i+1]
            if after["from"] != edge["b"] or after["id"] in deck_sources:
                continue
            fixed = [before]
        if before["to"] != edge["a"] or _terminal_deck(before) is not None:
            continue
        corr = _north_corridor(doc, edge, fields, net, obstacles)

        def valid(road):
            _require_source_footprint(road, sources[sid])
            _require_forward_departure(road, fixed)
            if after is not None:
                _require_forward_departure(after, [road])
            return ({edge["a"], edge["b"]} <= net._served_nodes(road)
                    and not net.plan_refusal(road, pois, worldseed.seed(), fld=corr.fld, coverage=False))

        road = recover(net, corr.fld, corr, edge, obstacles, census, pads,
                       fixed, before, failed, failed["nodes"][0], valid, outgoing=after,
                       dock=dock, folded_dock=dock is not None)
        if road is None:
            continue
        road["write_gate"] = net.write_gate(road, pois, worldseed.seed())
        road["zones_carriageway"] = sorted(map(list, net.zones_of_segment(road)))
        road["zdo_cost"] = len(road["zones_carriageway"])
        segments[i] = road
        joints[sid] = dict(frozen_joints([road])[sid], pinned=False)
        lines[:] = [line for line in lines if line["id"] != sid]
        lines.append(dict(id=sid, patch=road["patch"], nodes=road["nodes"]))
        returns.pop(sid)


def append_routes(doc: dict, fields: dict, base: dict, crossings: dict, net, census,
                  *, plan_state: dict) -> tuple[dict, dict]:
    """Measure every north road by the existing router/writer gates, then merge.

No ferry is inserted into the walking component graph as a pretend bridge.
"""
    import poi
    pois = poi.load()
    obstacles = pois + ([] if census is None else census.pois())
    net.carriageway_from_disk(base)
    pinned = {doc["attachment"]["node"]} | {t["node_id"] for t in doc["terminals"].values()}
    for nid, node in doc["nodes"].items():
        if nid not in pinned:
            node.pop("level_y", None)
    net.specmod.NODES.update(doc["nodes"])
    segments = []; refused = []; lines = []
    joints = {}
    required_sources = {}
    arrivals = {}
    deck_sources = {}
    returns = {}
    for edge_index, edge in enumerate(doc["road_edges"], 1):
        print(f"north route start {edge_index}/{len(doc['road_edges'])} "
              f"{edge['id']}", flush=True)
        f = net._measurement_field(fields, edge)
        for nid in (edge["a"], edge["b"]):
            net.specmod.NODES[nid]["patch"] = f.id
        corr = _north_corridor(doc, edge, fields, net, obstacles)
        searched = []
        try:
            def fit(contact=None, lip=None):
                def raw_north(**kw):
                    if contact is not None and kw.get("fixed_pts") is None:
                        i, j = corr.cell_of(*contact)
                        forbidden = kw.get("extra_forbid")
                        if forbidden is not None and forbidden[i, j]:
                            raise ValueError("water remedy excludes the measured deck contact")
                        kw["search_from"] = contact
                    j = {}
                    try:
                        rec = net.build_segment(f, edge, corr, obstacles, census=census,
                                                joint=j, line_out=searched, **kw)
                    except ValueError as exc:
                        # Adjacency retries preserve the failed road's endpoints,
                        # not the requested dock. Don't anchor them off the dock.
                        failed = net._refused_adjacency_candidate(exc)
                        if failed is not None and (gap := detached_landing(failed[0])):
                            raise ValueError(f"detached_landing: {gap}; {exc}") from None
                        raise
                    rec["patch"] = f.id
                    return rec, j

                def detached_landing(rec):
                    if edge["b"] not in pinned:
                        return None
                    import ribbon
                    target = doc["nodes"][edge["b"]]["xz"]
                    gap = math.dist(rec["nodes"][-1][:2], target)
                    if gap > ribbon.footprint_half_m(rec["width_m"]) + ribbon.EDGE_EPS_M:
                        return {"target": target, "end": rec["nodes"][-1], "gap_m": gap}
                    return None

                def refusal(rec):
                    reason = net.plan_refusal(rec, pois, worldseed.seed(), fld=f, coverage=False)
                    if reason:
                        return reason
                    if not {edge["a"], edge["b"]} <= net._served_nodes(rec):
                        return "released_endpoints"
                    if detached_landing(rec):
                        return "detached_landing"
                    # A dry trim cannot relinquish the junction to win on water
                    # score. Possible deck connections still need post-joint proof.
                    try:
                        if lip is not None:
                            _require_source_footprint(rec, lip)
                        elif not rec.get("crossings"):
                            _require_root_candidate(rec, doc["nodes"][edge["a"]]["xz"], crossings)
                    except ValueError:
                        return "detached_deck_lip" if lip is not None else "detached_source"
                    return None

                sg, joint, rebuild = _north_route_builders(net, corr, raw_north)
                sg, joint = net.water_route(f, corr, sg, joint, build=rebuild, refusal=refusal)
                sg["patch"] = f.id
                sg["write_gate"] = net.write_gate(sg, pois, worldseed.seed())
                why = net.plan_refusal(sg, pois, worldseed.seed(), fld=f, coverage=False)
                water = net.writer_water(sg, f)
                public_water = {**net.water_public(water), **net.judged_public(water)}
                sg["writer_water"] = {**sg.get("writer_water", {}), **public_water,
                                       "final_verdict": net.final_verdict(public_water)}
                if water.get("collar") is False:
                    sg["connection_collar"] = False
                released = set((edge["a"], edge["b"])) - net._served_nodes(sg)
                if why:
                    raise CandidateRefusal(why, _north_gate_diagnostic(net, sg, why, f, pois))
                if released:
                    raise CandidateRefusal("released_endpoints", {
                        "nodes": sorted(released), "water": public_water})
                if detached := detached_landing(sg):
                    raise CandidateRefusal("detached_landing", detached)
                return sg, joint

            incoming = arrivals.get(edge["a"])
            span = _terminal_deck(incoming) if incoming is not None else None
            if incoming is None and edge["a"] == doc["attachment"]["node"]:
                incoming = next((r for r in base["segments"] if r.get("to") == edge["a"]), None)

            folded = None

            def fit_departure():
                nonlocal folded
                road, profile = fit()
                if incoming is None:
                    return road, profile
                try:
                    _require_forward_departure(road, [incoming])
                    return road, profile
                except CandidateRefusal:
                    _avoid_return_lane(corr, incoming, doc["nodes"][edge["a"]]["xz"],
                                       doc["nodes"][edge["b"]]["xz"], road)
                road, profile = fit()
                try:
                    _require_forward_departure(road, [incoming])
                except CandidateRefusal as exc:
                    folded = (road, profile, f, exc)
                    raise
                return road, profile

            if span is None:
                try:
                    sg, joint = fit_departure()
                except ValueError:
                    primary = f
                    source, target = (doc["nodes"][edge[k]]["xz"] for k in ("a", "b"))
                    for f in _overlap_windows(fields, primary, source, target):
                        searched = []
                        edge["patch"] = f.id
                        for nid in (edge["a"], edge["b"]):
                            net.specmod.NODES[nid]["patch"] = f.id
                        corr = _north_corridor(doc, edge, fields, net, obstacles)
                        try:
                            sg, joint = fit_departure()
                        except ValueError:
                            continue
                        break
                    else:
                        f = primary if folded is None else folded[2]
                        edge["patch"] = f.id
                        for nid in (edge["a"], edge["b"]):
                            net.specmod.NODES[nid]["patch"] = f.id
                        if folded is None:
                            raise
                        sg, joint, _, failure = folded
                        returns[edge["id"]] = dict(id=edge["id"], kind=failure.stage,
                                                    diagnostic=failure.reason, error=str(failure))
            else:
                sg, joint = _route_deck_successor(
                    incoming, span, [*base["segments"], *segments], fields,
                    crossings, net, corr, net.WIDTH_M[edge["cls"]], fit)
                deck_sources[sg["id"]] = incoming["id"]
            source = tuple(doc["nodes"][edge["a"]]["xz"])
            if edge["a"] == doc["attachment"]["node"]:
                _require_root_candidate(sg, source, crossings)
            required_sources[sg["id"]] = source
            actual_end = list(sg["nodes"][-1][:2])
            # Endpoints are solver output, not frozen coarse wishes. Carry the
            # measured legal arrival into the next road and every dock contract.
            doc["nodes"][edge["b"]]["xz"] = actual_end
            for terminal in doc["terminals"].values():
                if terminal["node_id"] == edge["b"]:
                    terminal["xz"] = list(actual_end)
            sg["zones_carriageway"] = sorted([list(z) for z in net.zones_of_segment(sg)])
            sg["zdo_cost"] = len(sg["zones_carriageway"])
            segments.append(sg)
            arrivals[sg["to"]] = sg
            joints[sg["id"]] = joint
        except _DetachedNorthRoot:
            raise
        except ValueError as exc:
            rec = {"id": edge["id"], "error": str(exc)}
            if isinstance(exc, CandidateRefusal):
                rec.update(kind=exc.stage, diagnostic=exc.reason)
            elif isinstance(exc, net.DrownedFootprint):
                rec.update(kind="drowned_footprint", diagnostic={
                    "stations": list(exc.stations), "station_count": exc.n,
                    "eligible_trims": net.drowned_trims(exc)})
            refused.append(rec)
        if searched:
            lines.append({"id": edge["id"], "patch": f.id, "nodes": searched})
        print(f"north route complete {edge_index}/{len(doc['road_edges'])} "
              f"{edge['id']} routed={len(segments)} refused={len(refused)}", flush=True)
    base_refused = []
    if segments:
        _shortcut_folds(doc, segments, joints, fields, net, census, plan_state["pads"],
                        pois, obstacles, required_sources, lines, deck_sources, returns)
        if returns:
            _retry_folded_exits(doc, segments, joints, fields, net, census, plan_state["pads"],
                                pois, obstacles, required_sources, lines, deck_sources, returns)
        if returns:
            refused.extend(returns.values())
            segments = [s for s in segments if s["id"] not in returns]
    if segments:
        print(f"north joint start roads={len(segments)}", flush=True)
        original = segments
        segments, joint_refused, base_refused = _joint_routed_profiles(
            base, segments, joints, fields, net, plan_state,
            provisional=census is None)
        if joint_refused:
            segments, joint_refused = _retry_frozen_links(
                doc, base, segments, {r["id"]: r for r in original}, joint_refused,
                fields, net, census, plan_state, pois, obstacles, deck_sources)
        refused.extend(joint_refused)
        print(f"north joint complete roads={len(segments)} "
              f"north_refusals={len(joint_refused)} base_refusals={len(base_refused)}",
              flush=True)
        source_segments = [*base["segments"], *segments]
        source_population = _source_crossing_population(
            source_segments, crossings, net)
        source_preview = _source_preview(fields, source_segments, net)
        # A walking leg cannot restart from the nominal end of a rejected one.
        # Root and ferry arrival nodes have no incoming road edge.
        walking_predecessors = {e["b"]: e["id"] for e in doc["road_edges"]}
        connected = []
        connected_by_id = {}
        for source_index, sg in enumerate(segments, 1):
            try:
                predecessor = walking_predecessors.get(sg["from"])
                if predecessor is not None and predecessor not in connected_by_id:
                    raise CandidateRefusal("source_predecessor", {"predecessor": predecessor})
                # Source decks must see final joint profiles and survivors.
                if (incoming_id := deck_sources.get(sg["id"])) is None:
                    _require_source_connection(
                        sg, required_sources[sg["id"]], fields=fields,
                        segments=source_segments, crossings=crossings, net=net,
                        population=source_population, preview=source_preview)
                else:
                    incoming = connected_by_id.get(incoming_id)
                    span = _terminal_deck(incoming) if incoming is not None else None
                    if span is None:
                        raise ValueError(f"{sg['id']}: predecessor {incoming_id} lost its terminal deck")
                    _deck_landing(incoming, span, crossings, net, source_preview, successor=sg)
                connected.append(sg)
                connected_by_id[sg["id"]] = sg
            except CandidateRefusal as exc:
                refused.append({"id": sg["id"], "error": str(exc),
                                "kind": exc.stage, "diagnostic": exc.reason})
            except ValueError as exc:
                refused.append({"id": sg["id"], "error": str(exc)})
            print(f"north source complete {source_index}/{len(segments)} "
                  f"{sg['id']} connected={len(connected)} "
                  f"refused={source_index-len(connected)}", flush=True)
        segments = connected
    doc["base_route_refusals"] = base_refused
    if census is None:
        doc["provisional"] = True
    base["segments"].extend(segments)
    base.setdefault("unroutable", []).extend(refused)
    base.setdefault("census_lines", []).extend(lines)
    base["zones_write"] = net.write_zones(base["segments"])
    all_segments = base["segments"]
    base.setdefault("totals", {}).update({
        "segments": len(all_segments),
        "length_m": round(sum(s["length_m"] for s in all_segments), 1),
        "paved_m2": round(sum(s["terrain_stations"] * s["station_m"] * s["width_m"]
                               for s in all_segments), 1),
        "zones_touched": len({tuple(z) for s in all_segments for z in s["zones_carriageway"]}),
        "worst_grade": max((s["grade_max_measured"] for s in all_segments), default=0.0),
        "unroutable_edges": len(base.get("unroutable") or [])})
    base.setdefault("node_provenance", {}).update({nid: {
        "xz": n["xz"], "kind": n.get("kind"), "source": str(worldseed.north_path()),
        "verbatim": True, "cites": n.get("provenance", "generated north itinerary")}
        for nid, n in doc["nodes"].items()})
    survey_lines = transport_survey_lines(doc, fields)
    base["census_lines"].extend(survey_lines)
    if census is not None:
        import precensus
        wanted = net.census_wanted(segments, [], census)
        for line in survey_lines:
            cells = [list(c) for c in precensus.cells_for_band(line["nodes"], precensus.BAND_HALF_M)
                     if not census.has_cell(c)]
            wanted["legs"].append({"id": line["id"], "patch": line["patch"], "cells": cells})
            wanted["cells"].extend(cells)
        old = base.get("census_wanted") or {}
        grade_refusals = {**(old.get("grade_refusals") or {}), **wanted["grade_refusals"]}
        terminal_refusals = {**(old.get("terminal_refusals") or {}),
                             **wanted["terminal_refusals"]}
        base["census_wanted"] = {**old, "legs": (old.get("legs") or []) + wanted["legs"],
            "cells": sorted({tuple(c) for c in (old.get("cells") or []) + wanted["cells"]}),
            "grade_refusals": grade_refusals,
            "terminal_refusals": terminal_refusals,
            "servable_unrouted": (old.get("servable_unrouted") or []) + wanted.get("servable_unrouted", [])}
        # Unread ground or a refused northern road keeps the itinerary
        # unbuildable; no partial ferry build.
        doc["provisional"] = bool(
            base["census_wanted"]["cells"] or wanted["grade_refusals"]
            or wanted["terminal_refusals"] or refused)
    doc["route_refusals"] = refused
    doc["routed_road_ids"] = [s["id"] for s in segments]
    doc["frontier"]["road_endpoint_xz"] = list(doc["terminals"][doc["final_departure"]]["xz"])
    base["north_itinerary"] = str(worldseed.north_path())
    population = _source_crossing_population(base["segments"], crossings, net)
    crossings.update(population["corpus"])
    base["totals"]["detected_crossings"] = len(crossings["detected"])
    net.carriageway_to_disk(base)
    return base, crossings


def transport_survey_lines(doc, fields):
    """Generate/census terminal search boxes AND real sea lanes before building."""
    out = []
    for tid, terminal in doc["terminals"].items():
        x, z = terminal["xz"]
        f = _field_for(fields, [x, z], [x, z], margin=98.0)
        nodes = []
        for row, dz in enumerate(range(-96, 97, 16)):
            ends = (-96.0, 96.0) if row % 2 == 0 else (96.0, -96.0)
            nodes.extend([[x + dx, z + dz] for dx in ends])
        out.append({"id": f"north-terminal-survey-{tid}", "patch": f.id, "nodes": nodes})
    for pair in doc["transport"]:
        for k, (a, b) in enumerate(zip(pair["sea_route"], pair["sea_route"][1:])):
            f = _field_for(fields, a, b)
            out.append({"id": f"north-sea-survey-{pair['id']}-{k:04d}",
                        "patch": f.id, "nodes": [a, b]})
    return out




def file_identity(path):
    path = Path(path).resolve()
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {"path": str(path), "sha256": digest}


def planned_surface(fields, segments, net):
    """Writer raster preview over scoped integer fields; never a deck echo."""
    import ribbon
    import north_transport as NT
    from dataclasses import replace
    from types import SimpleNamespace
    if segments and net is None:
        raise ValueError("planned road terrain requires the production writer providers")
    field_index = _aligned_field_index(fields)
    transport_fields = {key: NT.W.Field(f.id, f.cx, f.cz, f.half, f.step, f.n, f.h, f.biome)
                        for key, f in _aligned_fields(fields)}
    scoped = NT.ScopedFields(transport_fields, worldseed.seed(), source="scoped stage-4 field")
    compiled = []
    pads = (net._PLAN_PAD_KEEPOUTS() if net is not None and net._PLAN_PAD_KEEPOUTS is not None
            else ribbon.PadKeepOut([], []))
    for terrain_index, sg in enumerate(segments, 1):
        zones = sorted(set(ribbon.segment_zones(sg["nodes"], sg["is_bridge"], sg["width_m"]))
                       | pads.approach_zones(sg))
        if not zones:
            continue
        patches = scoped_writer_patches(fields, zones, index=field_index)
        comps, _ = ribbon.stamp(sg, patches, zones, pads,
                                poi_keepouts=net.writer_keepouts(zones),
                                placed_objects=net._PLAN_PLACED_OBJECTS)
        compiled.append(comps)
        print(f"north terrain complete {terrain_index}/{len(segments)} "
              f"{sg['id']} zones={len(zones)}", flush=True)

    class Planned(NT.WF.Surface):
        def __init__(self):
            self.fields = scoped
            self.field_names = [scoped.source]
            self._patches = {}
            self._masks = {}

        def at(self, x, z):
            f = _field_for(fields, [x, z], [x, z], margin=1.0, index=field_index)
            generated = f.bilinear(x, z)
            # Later stamps replace claimed samples; road profiles are not added.
            def vertex(sx, sz):
                y = pads.finished_y(sx, sz)
                if y is not None:
                    return y
                value = f.at(sx, sz)
                for comps in compiled:
                    comp = comps.get(ribbon.tcdata.zone_of(sx, sz))
                    if comp is None:
                        continue
                    gx, gy = ribbon.tcdata.vertex_mask_index(*comp.centre, sx, sz)
                    if comp.modified_height[gy*ribbon.tcdata.PITCH + gx]:
                        value = f.at(sx, sz) + ribbon.delta_at(comps, sx, sz)
                return value
            x0, z0 = math.floor(x), math.floor(z)
            tx, tz = x-x0, z-z0
            y = sum(w*vertex(x0+dx, z0+dz) for dx, dz, w in (
                (0, 0, (1-tx)*(1-tz)), (1, 0, tx*(1-tz)),
                (0, 1, (1-tx)*tz), (1, 1, tx*tz)) if w)
            return y, generated, y-generated

        def hull_depths(self, bearing, x, z, vessel):
            hulls = NT.WF.measured_hulls(self)
            margin = max(NT.WF.VESSELS[vessel]["hull_l"], hulls[vessel].radius_m + 1.0)
            f = self.patch_for(x, z, margin=margin)
            if f.id not in self._patches:
                heights = f.heights.copy()
                for comps in compiled:
                    for comp in comps.values():
                        for k, modified in enumerate(comp.modified_height):
                            if not modified:
                                continue
                            gy, gx = divmod(k, ribbon.tcdata.PITCH)
                            sx, sz = ribbon.tcdata.sample_world(*comp.centre, gx, gy)
                            if f.contains(sx, sz, margin=1.0):
                                i, j = f.index(sx, sz)
                                heights[i, j] = self.at(sx, sz)[0]
                # Planned foundations also change water connectivity, including
                # cells no road claims. Use the pad writer's own stamp predicate.
                for _, cx, cz, hw, hd in pads.unlaid:
                    for sz in range(max(math.floor(cz-hd)-1, int(f.z0)),
                                    min(math.ceil(cz+hd)+1, int(f.z0)+f.n-1)+1):
                        for sx in range(max(math.floor(cx-hw)-1, int(f.x0)),
                                        min(math.ceil(cx+hw)+1, int(f.x0)+f.n-1)+1):
                            y = pads.finished_y(sx, sz)
                            if y is not None:
                                i, j = f.index(sx, sz)
                                heights[i, j] = y
                self._patches[f.id] = replace(f, heights=heights)
            patch = self._patches[f.id]
            key = (f.id, vessel)
            if key not in self._masks:
                self._masks[key] = NT.WF.sea_mask(
                    patch, NT.WF.VESSELS[vessel]["draught_m"] + NT.WF.KEEL_CLEARANCE_M)[1]
            return NT.WF.hull_depths(SimpleNamespace(patch_for=lambda *a, **kw: patch),
                                    bearing, x, z, vessel, open_sea=self._masks[key],
                                    hulls=hulls)
    return Planned(), scoped


def scoped_writer_patches(fields, zones, *, index=None):
    """Writer-shaped patches read ONLY measured integer lattice vertices.

    Field geometry is fixed for this preview, but no source height is cached.
    """
    import ribbon
    if index is None:
        index = _aligned_field_index(fields)
    def generated(x, z):
        f = _field_for(fields, [x, z], [x, z], margin=0.0, index=index)
        return f.at(x, z)
    return {f"z_{x}_{z}": ribbon._flat_patch(x, z, generated) for x, z in zones}


class CandidateRefusal(ValueError):
    def __init__(self, stage, reason):
        super().__init__(str(reason))
        self.stage = stage
        self.reason = reason


def _berth_exit(plan):
    """Project one dock length ahead along the measured ship's bow."""
    boat, = plan["boats"]
    x, _, z = boat["pos"]
    yaw = math.radians(boat["yaw_deg"])
    return [x + 16.0 * math.sin(yaw), z + 16.0 * math.cos(yaw)]


def _offshore_routes(pair, plans):
    """Keep offshore waypoints fixed; extend the approach past a headland."""
    start, end = map(_berth_exit, plans)
    via = pair["sea_route"][1:-1]
    yield [start, *via, end]
    targets = (via[0], via[-1]) if via else (end, start)
    for reach in (32., 64., 120., 180., 240., 300., 360., 420., 480.):
        if not via and reach > math.dist(start, end):
            break
        bends = []
        for tip, target, plan in zip((start, end), targets, plans):
            x, _, z = plan["boats"][0]["pos"]
            direction = (tip[0] - x, tip[1] - z)
            # Follow the bow, then parallel the coast until abreast of
            # the original lane. Never move a berth or skip a sea marker.
            outer = [p + reach * d / 16. for p, d in zip(tip, direction)]
            if not via:
                bends.append([outer])
                continue
            axis = int(abs(direction[1]) > abs(direction[0]))
            turn = list(target)
            turn[axis] = outer[axis]
            bends.append([outer, turn] if math.dist(outer, turn) > 1. else [outer])
        yield [start, *bends[0], *via, end]
        yield [start, *via, *reversed(bends[1]), end]
        yield [start, *bends[0], *via, *reversed(bends[1]), end]


def _channel_routes(pair, plans, surface):
    """Propose direct-lane detours only. The full swept hull still decides."""
    if len(pair["sea_route"]) != 2:
        return
    from types import SimpleNamespace
    from scipy import ndimage
    import shore_transport as shore

    start, end = map(_berth_exit, plans)
    roots = [p["root_xz"] for p in plans]
    # Two dock lengths of search room on either side of the crossing.
    x0, z0 = (math.floor(min(axis) - 192) for axis in zip(*roots))
    x1, z1 = (math.ceil(max(axis) + 192) for axis in zip(*roots))
    xs, zs = np.arange(x0, x1, 4), np.arange(z0, z1, 4)
    covered = np.zeros((len(zs), len(xs)), dtype=bool)
    for f in surface.fields.values():
        left, right = xs.searchsorted([f.x0 + 1, f.x0 + f.n - 1])
        bottom, top = zs.searchsorted([f.z0 + 1, f.z0 + f.n - 1])
        covered[bottom:top, left:right] = True
    need, beam = shore._vessel_clearance(plans[0]["boats"][0]["prefab"])
    for i, j in zip(*np.nonzero(covered)):
        covered[i, j] = 30.0 - surface.at(int(xs[j]), int(zs[i]))[0] >= need
    distance = ndimage.distance_transform_edt(covered) * 4
    crop = SimpleNamespace(x0=x0, z0=z0, id=pair["id"])
    previous = None
    for margin in (12, 8, 4, 0):
        components, _ = ndimage.label(distance >= beam + margin)
        try:
            route = shore._water_route(crop, components, start, end)
        except shore._WaterRouteRefusal:
            continue
        if route == previous:
            continue
        previous = route
        points = [start]
        for point in (*route, end):
            if math.dist(points[-1], point) > 0.01:
                points.append(point)
        if len(points) >= 2:
            yield points


def select_voyage_vessel(doc, pair, fields, *, surface):
    """Choose one measured hull for BOTH berths and the continuous sea lane.

    Roads and their finished raster are already fixed. A failed hull retries
    only this voyage, never reroutes every road or rejects a higher frontier
    before the other measured hulls have been tried.
    """
    import north_transport as NT
    failures = []
    for vessel in NT.vessel_candidates(False):
        trial = {**doc, "terminals": dict(doc["terminals"])}
        for tid in (pair["a"], pair["b"]):
            trial["terminals"][tid] = {**doc["terminals"][tid], "vessel": vessel}
        try:
            plans = [NT.plan_terminal(trial, tid, fields, surface=surface)
                     for tid in (pair["a"], pair["b"])]
            try:
                report = NT.measure_passage(pair, plans, fields, surface=surface)
            except NT.PassageRefusal:
                from itertools import chain
                for route in chain(_offshore_routes(pair, plans),
                                   _channel_routes(pair, plans, surface)):
                    try:
                        report = NT.measure_passage({**pair, "sea_route": route}, plans,
                                                    fields, surface=surface)
                    except NT.PassageRefusal:
                        continue
                    pair["sea_route"] = route
                    break
                else:
                    raise
        except (ValueError, SystemExit) as exc:
            failures.append({"vessel": vessel, "reason": str(exc)})
            continue
        for plan in plans:
            doc["terminals"][plan["terminal_id"]].update(
                vessel=vessel, pile_prefab=plan["pile_prefab"])
        return plans, report
    raise ValueError(f"{pair['id']}: no measured vessel supports both berths and "
                     f"the swept sea passage: {json.dumps(failures, sort_keys=True)}")


def _departure_bearings(terminal, surface):
    """Refining the bank can leave the coarse waypoint pointing across land."""
    root = terminal["xz"]
    f = surface.patch_for(*root, margin=34.)
    i, j = f.index(*root)
    window = np.s_[i-32:i+33, j-32:j+33]
    dz, dx = np.nonzero((f.heights[window] < 27.) & (f.biomes[window] != 255))
    x, z = f.world_x(j+dx-32), f.world_z(i+dz-32)
    distances = np.hypot(x-root[0], z-root[1])
    valid = np.flatnonzero((z >= root[1]) & (distances >= 12.) & (distances <= 32.))
    seen = set()
    for k in valid[np.argsort(distances[valid], kind="stable")]:
        angle = round(math.degrees(math.atan2(x[k]-root[0], z[k]-root[1]))/10)
        if angle not in seen:
            seen.add(angle)
            yield [float(x[k]), float(z[k])]
    yield terminal["sea_xz"]


def select_departure_vessel(doc, fields, *, surface):
    """A LARGE Odin ship, with the actual road root, dock and lighthouse."""
    import north_transport as NT
    tid = doc["final_departure"]
    failures = []
    terminal = doc["terminals"][tid]
    bearings = ([terminal["sea_xz"]] if terminal.get("lighthouse_pad")
                else _departure_bearings(terminal, surface))
    for sea in bearings:
        for vessel in NT.vessel_candidates(True):
            trial = {**doc, "terminals": {**doc["terminals"],
                     tid: {**terminal, "sea_xz": sea, "vessel": vessel}}}
            try:
                plan = NT.plan_terminal(trial, tid, fields, surface=surface)
            except NT.LighthouseGroundRequired:
                terminal["sea_xz"] = sea
                raise
            except (ValueError, SystemExit) as exc:
                failures.append({"sea": sea, "vessel": vessel, "reason": str(exc)})
                continue
            terminal.update(sea_xz=sea, vessel=vessel, pile_prefab=plan["pile_prefab"])
            return plan
    raise ValueError(f"{tid}: no measured LARGE Odin ship supports the berth, "
                     f"dock and lighthouse: {json.dumps(failures, sort_keys=True)}")


def select_transport_vessels(doc, fields, *, surface):
    """Independent voyage choices, followed by the whole-itinerary predicate."""
    import north_transport as NT
    plans = {}
    for pair in doc["transport"]:
        selected, _ = select_voyage_vessel(doc, pair, fields, surface=surface)
        plans.update((p["terminal_id"], p) for p in selected)
    final = select_departure_vessel(doc, fields, surface=surface)
    plans[final["terminal_id"]] = final
    ordered = [plans[tid] for tid in doc["terminals"]]
    passages = NT.measure_passages(doc, ordered, fields, surface=surface)
    return ordered, passages


def _route_from_rooted_attachment(candidate, fields, base, crossings, net, census, state):
    """Retry a proven detached first leg before routing any of its successors."""
    refused = []
    excluded = set()
    original_nodes = net.specmod.NODES.copy()
    while True:
        try:
            doc = derive_itinerary(candidate, fields, base, net, census=census,
                                   excluded_attachments=excluded)
        except ValueError as exc:
            if not refused:
                raise CandidateRefusal("landing", exc) from exc
            raise CandidateRefusal("road", json.dumps({
                "attachment_refusals": refused, "exhausted": str(exc)},
                sort_keys=True)) from exc
        try:
            base, crossings = append_routes(doc, fields, base, crossings, net, census,
                                            plan_state=state)
        except _DetachedNorthRoot as exc:
            attachment = doc["attachment"]
            excluded.add((attachment["segment_id"], attachment["station"]))
            refused.append({**attachment, "reason": str(exc)})
            net.specmod.NODES.clear()
            net.specmod.NODES.update(original_nodes)
            continue
        except ValueError as exc:
            raise CandidateRefusal("road", exc) from exc
        if refused:
            doc["attachment_refusals"] = refused
        if doc["route_refusals"]:
            raise CandidateRefusal("road", json.dumps(doc["route_refusals"], sort_keys=True))
        from roads.north_connectivity import require_connected_itinerary
        try:
            require_connected_itinerary(doc)
        except ValueError as exc:
            raise CandidateRefusal("road", exc) from exc
        return doc, base, crossings


def _departure_ground(doc, fields, segments, net, foot):
    """Reserve dry ground in the final road's surveyed area, never in transport."""
    import ribbon
    terminal = doc["terminals"][doc["final_departure"]]
    road = next(s for s in segments if s["id"] == terminal["segment_id"])
    root = terminal["xz"]
    f = _field_for(fields, root, root, margin=96.)
    i, j = f.index(*root)
    h = f.h[i-94:i+95, j-94:j+95]
    rx, rz = math.ceil(foot.size_x/2)+1, math.ceil(foot.size_z/2)+1
    apron = math.ceil(ribbon.tcdata.CLAMP_M / ribbon.BATTER_GRADE)+1
    size = (2*rz+1, 2*rx+1)
    low, high = ndi.minimum_filter(h, size), ndi.maximum_filter(h, size)
    relief = high-low
    zz, xx = np.ogrid[-94:95, -94:95]
    allowed = ((low > ribbon.WATER_LEVEL_M+.5) & (relief <= 2*ribbon.tcdata.CLAMP_M)
               & (abs(xx)+rx+apron <= 94) & (abs(zz)+rz+apron <= 94))
    # Preserve every other carriageway, deck and graded approach.
    for sg in segments:
        clearance = math.ceil(ribbon.footprint_half_m(sg["width_m"])) + apron
        for x, z in sg["nodes"]:
            u, v = round(x-root[0])+94, round(z-root[1])+94
            if -rx-clearance <= u <= 188+rx+clearance and -rz-clearance <= v <= 188+rz+clearance:
                allowed[max(0,v-rz-clearance):v+rz+clearance+1,
                        max(0,u-rx-clearance):u+rx+clearance+1] = False
    score = np.where(allowed, relief+.01*np.hypot(xx, zz), np.inf)
    failures = []
    for _ in range(32):
        a, b = np.unravel_index(score.argmin(), score.shape)
        if not np.isfinite(score[a,b]):
            break
        score[max(0,a-3):a+4, max(0,b-3):b+4] = np.inf
        x, z = f.world(i+int(a)-94, j+int(b)-94)
        pad = dict(x=int(x), z=int(z), rx=rx, rz=rz, apron=apron,
                   y=(float(low[a,b])+float(high[a,b]))/2)
        trial = dict(road, lighthouse_pad=pad)
        try:
            verdict = net.writer_water(trial, net._measurement_field(fields, road))
        except ValueError as exc:
            failures.append(str(exc))
            continue
        public = net.water_public(verdict) | net.judged_public(verdict)
        final = net.final_verdict(public)
        if final != "CLEAR":
            failures.append(public)
            continue
        road.update(lighthouse_pad=pad, writer_water={
            **public, "after_junction": public, "final_verdict": final})
        if verdict.get("collar") is False:
            road["connection_collar"] = False
        else:
            road.pop("connection_collar", None)
        terminal["lighthouse_pad"] = pad
        return
    raise ValueError(f"no writable lighthouse seat: {len(failures)} attempts; {failures[:3]}")


def _evaluate_candidate(coarse, candidate_id, fields, base, crossings, net, census, state):
    """Candidate transaction: rejected roads never enter the selected plan."""
    try:
        candidate = {**coarse, **route_for_candidate(coarse, candidate_id)}
    except ValueError as exc:
        raise CandidateRefusal("landing", exc) from exc
    doc, base, crossings = _route_from_rooted_attachment(
        candidate, fields, base, crossings, net, census, state)
    import north_transport as NT
    try:
        surface, scoped = planned_surface(fields, base["segments"], net)
        try:
            plans, passages = select_transport_vessels(doc, scoped, surface=surface)
        except NT.LighthouseGroundRequired as exc:
            _departure_ground(doc, fields, base["segments"], net, exc.foot)
            base["zones_write"] = net.write_zones(base["segments"])
            surface, scoped = planned_surface(fields, base["segments"], net)
            plans, passages = select_transport_vessels(doc, scoped, surface=surface)
    except (ValueError, SystemExit) as exc:
        raise CandidateRefusal("transport", exc) from exc
    doc["construction_feasibility"] = {
        "surface": "ribbon.stamp over scoped integer stage-4 field; planned, not saved-world proof",
        "terminals": [p["terminal_id"] for p in plans], "passages": passages,
        "lighthouse": any(p["lighthouse"] for p in plans)}
    return doc, base, crossings


def evaluate_candidate(coarse, candidate_id, fields, base, crossings, net, census, state):
    """Keep production and acceptance replay on identical read-only providers."""
    import ribbon
    saved = (net.SEED, net.WORLD, net._PLAN_PATCHES, net._PLAN_KEEPOUTS,
             net._PLAN_PAD_KEEPOUTS, net._PLAN_PLACED_OBJECTS)
    pads = ribbon.pad_keepouts_from_chain(
        [], [], planned=ribbon.planned_pad_claims(worldseed.world(), worldseed.seed()))
    try:
        net.SEED, net.WORLD = worldseed.seed(), worldseed.world()
        net._PLAN_PATCHES = lambda _fld, zones: scoped_writer_patches(fields, zones)
        net._PLAN_KEEPOUTS = net.writer_keepouts
        net._PLAN_PAD_KEEPOUTS = lambda: pads
        net._PLAN_PLACED_OBJECTS = None if census is None else census.placed_positions()
        return _evaluate_candidate(coarse, candidate_id, fields, base, crossings, net, census, state)
    finally:
        (net.SEED, net.WORLD, net._PLAN_PATCHES, net._PLAN_KEEPOUTS,
         net._PLAN_PAD_KEEPOUTS, net._PLAN_PLACED_OBJECTS) = saved


def select_frontier(coarse, evaluate):
    """No top-N cap: exhaust eligible shores or return the first full success."""
    rejected = []
    for candidate_index, candidate_id in enumerate(coarse["candidate_order"], 1):
        print(f"north frontier start {candidate_index}/{len(coarse['candidate_order'])} "
              f"candidate={candidate_id}", flush=True)
        try:
            result = evaluate(candidate_id)
        except CandidateRefusal as exc:
            rejected.append({"candidate_id": candidate_id, "stage": exc.stage, "reason": str(exc)})
            print(f"north frontier refused {candidate_index}/{len(coarse['candidate_order'])} "
                  f"candidate={candidate_id} stage={exc.stage} "
                  f"reason_excerpt={str(exc)[:320]!r}", flush=True)
            continue
        print(f"north frontier accepted {candidate_index}/{len(coarse['candidate_order'])} "
              f"candidate={candidate_id}", flush=True)
        return result, rejected
    raise CandidateRefusal("exhausted", json.dumps({
        "eligible_candidates": len(coarse["candidate_order"]), "rejected": rejected,
        "search_step_m": coarse["search_step_m"],
        "not_a_fine_maximum_proof": True}, sort_keys=True))


def validate_frontier_evidence(doc, coarse):
    """Structural contract; acceptance must also independently replay failures."""
    search = doc.get("frontier_search") or {}
    selected = doc.get("frontier", {}).get("candidate_id")
    order = coarse["candidate_order"]
    if selected not in order:
        raise ValueError("selected frontier is outside the eligible 32m coarse search")
    rejected = search.get("rejected") or []
    if [r.get("candidate_id") for r in rejected] != order[:order.index(selected)]:
        raise ValueError("north rejection evidence is not the complete ordered higher-candidate prefix")
    if any(r.get("stage") not in ("landing", "road", "transport") or not r.get("reason")
           for r in rejected):
        raise ValueError("north higher-candidate rejection has no measured failure")
    expected = route_for_candidate(coarse, selected)["frontier"]
    if any(doc["frontier"].get(k) != expected[k] for k in
           ("coarse_northing_m", "coarse_cell_m", "candidate_id")):
        raise ValueError("north selected frontier differs from reconstructed coarse corridor")
    for row in search.get("inputs", {}).values():
        if file_identity(row["path"]) != row:
            raise ValueError(f"north search input changed: {row['path']}")
    required = {"field", "grid", "locations", "planner", "transport", "writer",
                "network", "hull_geometry", "waterfront", "dock_geometry"}
    if not doc.get("provisional"):
        required |= {"census", "lighthouse_body", "lighthouse_manifest"}
    if not required <= set(search.get("inputs", {})):
        raise ValueError("north rejection evidence lacks scoped source/input identities")
    import north_transport as NT
    expected_sources = {"planner": __file__, "transport": HERE / "north_transport.py",
                        "writer": HERE / "ribbon.py", "network": HERE / "network.py",
                        "hull_geometry": JUMPSTART / "accept" / "sections" / "harbours.py",
                        "waterfront": NT.WF.__file__, "dock_geometry": NT.A.__file__}
    for key, path in expected_sources.items():
        if search["inputs"][key] != file_identity(path):
            raise ValueError(f"north rejection source identity is not the active {key}")
    if doc.get("height_source", {}).get("identity") != search["inputs"]["field"]:
        raise ValueError("north frontier and road/dock plans cite different raw terrain fields")
    if (search.get("eligible_candidates") != len(order)
            or search.get("search_step_m") != SEARCH_STEP_M
            or coarse["search_step_m"] != SEARCH_STEP_M
            or search.get("not_a_fine_maximum_proof") is not True):
        raise ValueError("north frontier evidence misstates its bounded 32m search universe")
    return True


def replay_frontier_rejection(record, coarse, fields, net, census, search):
    """Re-run a claimed rejection, not merely its serialized failed flag."""
    initial = search["replay"]
    state = copy.deepcopy(initial["state"])
    state.update(fields=fields, water_cache={})
    nodes = copy.deepcopy(net.specmod.NODES)
    try:
        evaluate_candidate(coarse, record["candidate_id"], fields,
                           copy.deepcopy(initial["base"]), copy.deepcopy(initial["crossings"]),
                           net, census, state)
    except CandidateRefusal as exc:
        if exc.stage != record["stage"] or str(exc) != record["reason"]:
            raise ValueError("higher-candidate rejection does not reproduce its measured stage/reason") from exc
        return True
    finally:
        net.specmod.NODES.clear()
        net.specmod.NODES.update(nodes)
    raise ValueError("claimed rejected higher frontier is buildable on independent replay")


def search_survey_lines(coarse, fields):
    """Census the union once; final fallback must not borrow unread objects."""
    out = []
    for w in route_windows(coarse):
        f = fields[w.fid]
        nodes = []
        # Census bands whole 16m cells. Retain an extra cell before the
        # field boundary so ground_of never clamps an unread outer cell.
        # Coarse stations retain >192m of terminal/landing envelope.
        for k, z in enumerate(range(int(f.z0)+32, int(f.z0)+f.n-32, 16)):
            xx = (f.x0+32, f.x0+f.n-33)
            nodes.extend([[x, float(z)] for x in (xx if k % 2 == 0 else xx[::-1])])
        out.append({"id": f"north-search-survey-{w.fid}", "patch": f.id, "nodes": nodes})
    return out


def _survey_bands(lines):
    """Reuse one exact raster for identical whole-cell translations of a sweep."""
    import precensus

    template = None
    for line in lines:
        nodes = line["nodes"]
        if not nodes:
            yield []
            continue
        if template is None:
            template = nodes
            cells = precensus.cells_for_band(nodes, precensus.BAND_HALF_M)
            yield cells
            continue
        dx = nodes[0][0] - template[0][0]
        dz = nodes[0][1] - template[0][1]
        if (dx % precensus.CELL_M or dz % precensus.CELL_M
                or len(nodes) != len(template)
                or any(x + dx != u or z + dz != v
                       for (x, z), (u, v) in zip(template, nodes))):
            yield precensus.cells_for_band(nodes, precensus.BAND_HALF_M)
            continue
        di, dj = int(dx / precensus.CELL_M), int(dz / precensus.CELL_M)
        yield [(i + di, j + dj) for i, j in cells]


def general_main(argv=None):
    """Pipeline front door: base network, derived itinerary, measured north."""
    import argparse
    import json
    import field as fieldmod

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--field", required=True)
    ap.add_argument("--grid", required=True)
    ap.add_argument("--locations", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--itinerary", help="stage 9 provisional itinerary, required at final routing")
    ap.add_argument("--preset", default=os.environ.get("VH_NORTH_PRESET", "pre-kall"))
    ap.add_argument("--provisional", action="store_true")
    ap.add_argument("--census")
    worldseed.add_arguments(ap)
    args = ap.parse_args(argv)
    seed, world = worldseed.apply(args)
    import network as net
    import poi
    import precensus
    fieldmod.require_field(args.field, seed)
    fieldmod.require_seed(args.field, seed)
    sf = fieldmod._site_finder()
    grid = sf.load_grid(Path(args.grid))
    worldseed.require_scope("north coarse grid", args.grid, found_seed=grid.get("seed"))
    loc = json.loads(Path(args.locations).read_text())
    worldseed.require_scope("north location dump", args.locations, found_seed=poi.dump_seed(loc))
    if args.provisional == bool(args.census):
        ap.error("choose exactly one of --provisional and --census")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    old_argv = sys.argv
    plan_state = {}
    try:
        sys.argv = [str(HERE / "network.py"), "plan", "--field", args.field,
                    "--out", str(out), "--seed", seed, "--world", world]
        sys.argv += (["--provisional"] if args.provisional else ["--census", args.census])
        rc = net.main(plan_state=plan_state)
    finally:
        sys.argv = old_argv
    if rc:
        return rc
    names = worldseed.road_plan_names(seed)
    base = yaml.safe_load((out / names["segments"]).read_text())
    crossings = yaml.safe_load((out / names["crossings"]).read_text())
    fields = plan_state["fields"]
    census = None if args.provisional else precensus.require(Path(args.census), world=world, seed=seed)
    spawn = next((p for p in loc.get("locations", []) if p.get("name") == "StartTemple"), None)
    if spawn is None:
        raise ValueError("north itinerary: location dump has no StartTemple")
    coarse = coarse_route(grid, (float(spawn["x"]), float(spawn["z"])), preset=args.preset)
    require_search_coverage(coarse, fields)
    survey = search_survey_lines(coarse, fields)
    survey_cells = sorted({c for band in _survey_bands(survey) for c in band})
    if not args.provisional:
        if not args.itinerary:
            ap.error("final routing requires --itinerary from the pre-census stage")
        previous = load_itinerary(args.itinerary, provisional_ok=True)
        if previous["phase"] != coarse["phase"]:
            raise ValueError("north itinerary phase differs from the field/provisional route phase")
        if previous.get("height_source", {}).get("identity") != file_identity(args.field):
            raise ValueError("north alternative coverage field differs from the scoped provisional survey")
        unread = [list(c) for c in survey_cells if not census.has_cell(c)]
        if unread:
            raise ValueError(f"north alternative coverage census unread: {len(unread)} cells; "
                             "complete the stage-10 scoped union survey before selecting a frontier")
    initial_state = {k: copy.deepcopy(v) for k, v in plan_state.items()
                     if k not in ("fields", "water_cache")}
    replay = {"base": copy.deepcopy(base), "crossings": copy.deepcopy(crossings),
              "state": initial_state}
    original_nodes = copy.deepcopy(net.specmod.NODES)
    def evaluate(candidate_id):
        net.specmod.NODES.clear()
        net.specmod.NODES.update(copy.deepcopy(original_nodes))
        state = copy.deepcopy(initial_state)
        state.update(fields=fields, water_cache={})
        return evaluate_candidate(coarse, candidate_id, fields, copy.deepcopy(replay["base"]),
                                  copy.deepcopy(replay["crossings"]), net, census, state)
    try:
        (doc, base, crossings), rejected = select_frontier(coarse, evaluate)
    except CandidateRefusal as exc:
        refusal_path = out / f"north-frontier-refusal.{seed}.yaml"
        refusal_path.write_text(yaml.safe_dump({"seed": seed, "world": world,
            "phase": coarse["phase"], "stage": exc.stage,
            "measurements": json.loads(str(exc))}, sort_keys=False))
        print(f"REFUSED north frontier: {exc}", file=sys.stderr)
        return 4
    finally:
        net.specmod.NODES.clear()
        net.specmod.NODES.update(original_nodes)
    itinerary_path = (out / worldseed.north_path(seed).name if args.provisional
                      else worldseed.north_path(seed))
    inputs = {"field": args.field, "grid": args.grid, "locations": args.locations,
              "planner": __file__, "transport": HERE / "north_transport.py",
              "writer": HERE / "ribbon.py", "network": HERE / "network.py",
              "hull_geometry": JUMPSTART / "accept" / "sections" / "harbours.py"}
    if args.census:
        # Later build/census fixed points may refresh the live census path.
        # Replay must retain the exact reading that judged these candidates.
        import shutil
        identity = file_identity(args.census)
        snapshot = out / "north-frontier-inputs" / f"census-{identity['sha256']}.json"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        if not snapshot.exists():
            shutil.copyfile(args.census, snapshot)
        if file_identity(snapshot)["sha256"] != identity["sha256"]:
            raise ValueError("north frontier census changed while freezing replay inputs")
        inputs["census"] = snapshot
    from library import materialise
    import north_transport as NT
    body = materialise.locate_by_filename(NT.LIGHTHOUSE_BODY)
    if body is not None:
        inputs["lighthouse_body"] = body
    inputs["lighthouse_manifest"] = materialise.DATA / "library_manifest.json"
    inputs["waterfront"] = NT.WF.__file__
    inputs["dock_geometry"] = NT.A.__file__
    inputs["settlement_plan"] = worldseed.plan_path(seed)
    directory, pattern, _ = worldseed.installations_read(world)
    for index, installation in enumerate(sorted(directory.glob(pattern))):
        inputs[f"installation_{index:04d}"] = installation
    doc["frontier_search"] = {"search_step_m": SEARCH_STEP_M,
        "eligible_candidates": len(coarse["candidate_order"]), "rejected": rejected,
        "inputs": {k: file_identity(p) for k, p in inputs.items()},
        "replay": replay, "not_a_fine_maximum_proof": True}
    base.setdefault("census_lines", []).extend(survey)
    if args.provisional:
        wanted = base.setdefault("census_wanted", {})
        wanted.setdefault("legs", []).extend(
            {"id": line["id"], "patch": line["patch"],
             "cells": [list(c) for c in band]}
            for line, band in zip(survey, _survey_bands(survey), strict=True))
        wanted["cells"] = sorted(set(survey_cells) | {tuple(c) for c in wanted.get("cells", [])})
        doc["provisional"] = True
    doc["height_source"] = {"field": str(Path(args.field).resolve()),
                            "identity": file_identity(args.field), "resolution_m": 1.0}
    doc["required_connections"] = base["connection_requirements"]
    doc["coarse_grid"] = str(Path(args.grid).resolve())
    doc["location_dump"] = str(Path(args.locations).resolve())
    base["north_itinerary"] = str(itinerary_path)
    for line in net.emit(out, {"segments": yaml.safe_dump(net.plain(base), sort_keys=False),
                               "crossings": yaml.safe_dump(net.plain(crossings), sort_keys=False)},
                         dry_run=False):
        print(line)
    itinerary_path.parent.mkdir(parents=True, exist_ok=True)
    itinerary_path.write_text(yaml.safe_dump(net.plain(doc), sort_keys=False))
    print(f"north: {len(doc['road_edges'])} required roads, {len(doc['routed_road_ids'])} routed; "
          f"{len(doc['transport'])} paired ferries, final departure {doc['final_departure']}; "
          f"{len(doc['route_refusals'])} refused")
    if doc.get("base_route_refusals"):
        print(f"north: {len(doc['base_route_refusals'])} base joint/writer "
              f"refusals retained for census; provisional survey only, "
              f"NOT construction authorization")
    if doc["route_refusals"] and not args.provisional:
        for rec in doc["route_refusals"]:
            print(f"REFUSED {rec['id']}: {rec['error']}", file=sys.stderr)
        return 4
    return 0


def _measured_vessel_regression(kind):
    """Real berths, dock supports and continuous voyages over a numeric bed."""
    import field as F
    import north_transport as NT
    from unittest.mock import patch
    n = 385
    heights = np.full((n, n), 26.0, np.float32)
    xx, zz = np.meshgrid(np.arange(n)-n//2, np.arange(n)-n//2)
    if kind in ("depth", "retry"):
        # Both endpoint centres float for a canoe; a deeper/wider hull does
        # not get to replace its own measured draught with that canoe's.
        heights[xx > 8] = 27.85
    elif kind == "beam":
        # The east-west lane is deep, but a wide beam clips the north bank.
        heights[(abs(xx) <= 8) & (zz == -13)] = NT.W.WATER_LEVEL
    elif kind == "egress":
        heights[(abs(xx+48) <= 1) & (abs(zz+16) <= 1)] = NT.W.WATER_LEVEL
    elif kind == "channel":
        heights[(abs(xx+20) <= 4) & (zz <= 28)] = NT.W.WATER_LEVEL
        heights[(abs(xx-20) <= 4) & (zz >= 0)] = NT.W.WATER_LEVEL
    elif kind == "direct_headland":
        heights[(abs(xx) <= 5) & (zz <= 12)] = NT.W.WATER_LEVEL
    elif kind in ("headland", "return_headland"):
        side = -1 if kind == "headland" else 1
        heights[(abs(xx-side*24) <= 5) & (zz <= 12)] = NT.W.WATER_LEVEL
    elif kind in ("journey", "blocked"):
        # Endpoint berths remain deep. Only the actual sea journey sees this
        # shoal, which cannot be evaded by checking the two spawn poses.
        heights[abs(xx) <= 1] = 27.85 if kind == "journey" else 28.5
    nodes, edges, terminals = {}, [], {}
    for index, x in enumerate((-48.0, 48.0, 0.0)):
        z = -48.0 if index < 2 else 100.0
        a, b = f"approach-{index}", f"root-{index}"
        sid, tid = f"road-{index}", f"north-dock-{index:04d}"
        nodes[a], nodes[b] = {"xz": [x, z-16]}, {"xz": [x, z]}
        edges.append({"id": sid, "a": a, "b": b})
        terminals[tid] = {"xz": [x, z], "sea_xz": [x, z+24],
                          "node_id": b, "segment_id": sid,
                          "final_departure": index == 2}
        # A real six-metre approach bench, not a single artificially raised
        # vertex under the root. The dock's root rails must stand on land.
        bench = (abs(xx-x) <= 3) & (zz >= z-16) & (zz <= z)
        if kind == "freeboard":
            import route
            nodes[b]["level_y"] = NT.W.WATER_LEVEL + route.ROAD_FREEBOARD_M
            heights[bench] = nodes[b]["level_y"]
        else:
            heights[bench] = NT.A.DECK_Y
    pair = {"id": "measured-ferry", "a": "north-dock-0000",
            "b": "north-dock-0001",
            "sea_route": [[-48.0, -16.0], [48.0, -16.0]]}
    if kind == "egress":
        pair["sea_route"].insert(1, [0.0, 12.0])
    if kind in ("headland", "return_headland"):
        pair["sea_route"].insert(1, [0.0, 24.0])
    doc = {"schema_version": 1, "seed": "Contract", "world": "Contract",
           "provisional": False, "nodes": nodes, "road_edges": edges,
           "terminals": terminals, "transport": [pair],
           "final_departure": "north-dock-0002"}
    raw = F.Field("measured-vessels", 0.0, 0.0, n/2, 1.0, n,
                  heights, np.ones((n, n), np.uint8))
    with worldseed.scope("Contract", "Contract"):
        surface, fields = planned_surface({raw.id: raw}, [], None)
        roots = {tid: list(t["xz"]) for tid, t in terminals.items()}
        def fixed(vessel, tid):
            trial = copy.deepcopy(doc)
            trial["terminals"][tid]["vessel"] = vessel
            return NT.plan_terminal(trial, tid, fields, surface=surface)
        if kind == "depth":
            # One deep endpoint is not permission to put the same deeper
            # vessel at its shallow peer. The first endpoint really fits.
            fixed("Karve", pair["a"])
            try:
                fixed("Karve", pair["b"])
            except (ValueError, SystemExit):
                pass
            else:
                return False
        elif kind in ("beam", "journey"):
            broad = [fixed("Karve", pair[end]) for end in ("a", "b")]
            try:
                NT.measure_passage(pair, broad, fields, surface=surface)
            except (ValueError, SystemExit):
                pass
            else:
                return False
        elif kind == "mismatched":
            unlike = [fixed("DoubleRowingCanoe", pair["a"]),
                      fixed("Karve", pair["b"])]
            try:
                NT.measure_passage(pair, unlike, fields, surface=surface)
            except (ValueError, SystemExit):
                return True
            return False
        if kind == "retry":
            # Change only enumeration order, not any physics/result provider:
            # every registered hull is attempted using its actual dimensions.
            # This catches a first-boat failure incorrectly rejecting a shore.
            order = list(reversed(NT.vessel_candidates(False)))
            visited = []
            def evaluate(candidate_id):
                visited.append(candidate_id)
                return select_voyage_vessel(doc, pair, fields, surface=surface)
            with patch.object(NT, "vessel_candidates", return_value=order):
                (plans, report), rejected = select_frontier(
                    {"candidate_order": [11, 12], "search_step_m": SEARCH_STEP_M},
                    evaluate)
            if visited != [11] or rejected:
                return False
        else:
            try:
                plans, report = select_voyage_vessel(doc, pair, fields, surface=surface)
            except ValueError as exc:
                return kind == "blocked" and "swept sea passage" in str(exc) and all(
                    "vessel" not in t for t in terminals.values())
            if kind == "blocked":
                return False
        if kind == "channel":
            if max(p[1] for p in pair["sea_route"]) <= 28.0:
                return False
            if report != NT.measure_passage(pair, plans, fields, surface=surface):
                return False
        if kind == "direct_headland":
            if max(p[1] for p in pair["sea_route"]) <= 12.0:
                return False
            if report != NT.measure_passage(pair, plans, fields, surface=surface):
                return False
        if kind == "egress":
            if pair["sea_route"][1:-1] != [[0.0, 12.0]]:
                return False
            if report != NT.measure_passage(pair, plans, fields, surface=surface):
                return False
        if kind in ("headland", "return_headland"):
            if [0.0, 24.0] not in pair["sea_route"]:
                return False
            if report != NT.measure_passage(pair, plans, fields, surface=surface):
                return False
        if kind == "freeboard":
            for plan in plans:
                node = terminals[plan["terminal_id"]]["node_id"]
                floors = [p["pos"][1] + NT.A.facts()["wood_floor"].hi[1]
                          for p in plan["pieces"] if p["prefab"] == "wood_floor"]
                if not floors or any(abs(y - nodes[node]["level_y"]) > 1e-4 for y in floors):
                    return False
        vessel = plans[0]["boats"][0]["prefab"]
        return (vessel in NT.WF.VESSELS
                and all(p["boats"][0]["prefab"] == vessel for p in plans)
                and all(doc["terminals"][pair[end]]["vessel"] == vessel
                        for end in ("a", "b"))
                and report["vessel"] == vessel and report["swept_vertices"] > 0
                and report["min_depth_m"] >= report["required_depth_m"]
                and all(t["xz"] == roots[tid] for tid, t in terminals.items()))


def _root_attachment_regression(kind):
    """An unbuildable connector cannot root the next passable road."""
    from unittest.mock import patch
    import network as net
    import poi

    n = 401
    heights = np.full((n, n), 40.0, np.float32)
    heights[270:272] = 30.75
    heights[272:] = 25.0
    field = net.fieldmod.Field("north-root", 0, 0, 200.5, 1.0, n, heights,
                               np.ones((n, n), np.uint8))

    def road(sid, a, b, lo, hi):
        return {"id": sid, "from": a, "to": b, "cls": "trunk", "width_m": 6.0,
                "nodes": [[0.0, lo], [0.0, hi]], "profile_y": [40.0, 40.0],
                "is_bridge": [False, False], "writer_water": {"final_verdict": "CLEAR"}}

    source = road("source", net.ORPHAN_ROOT, "p1", -64.0, -32.0)
    connector = road("connector", "p1", "p2", -32.0, 0.0)
    farther = road("farther", "p2", "p3", 0.0, 32.0)
    if kind == "writer":
        connector["writer_water"]["final_verdict"] = "REFUSED"
    elif kind == "grade":
        connector["profile_y"][-1] = 44.0
        farther["profile_y"] = [44.0, 44.0]
    coarse = {"path": [[0.0, z, False] for z in (-64., -32., 0., 32., 70.)],
              "phase": {"allowed_biomes": ["meadows"]}, "frontier": {}}
    base = {"segments": [source, connector, farther], "connection_requirements": []}
    with patch.object(poi, "load", return_value=[]), \
            patch.object(net, "pad_claims", return_value=[]):
        excluded = {("farther", 1)} if kind == "withheld" else None
        doc = derive_itinerary(coarse, {field.id: field}, base, net,
                               excluded_attachments=excluded)
    expected = ("farther", 0 if kind == "withheld" else 1) \
        if kind in ("clear", "withheld") else ("source", 1)
    assert (doc["attachment"]["segment_id"], doc["attachment"]["station"]) == expected, doc["attachment"]
    return doc["terminals"][doc["final_departure"]]["xz"] == [0.0, 70.0]


def _joint_field_role_regression(source_xz=(0.0, 0.0), *, blocked=None, overlap=None,
                                 turn_back=False, short_approach=False, check_trims=False):
    """A real joint/writer pass joins canonical north fields to a role-named base."""
    from unittest.mock import patch
    import network as net
    import poi
    f = net.fieldmod.Field(
        "trunk-primary", 0.0, 0.0, 160.5, 1.0, 321,
        np.full((321, 321), 40.0, np.float32),
        np.ones((321, 321), np.uint8))
    nodes = {nid: {"xz": xz, "island": "spawn", "patch": f.id,
                   "kind": "road_junction"}
             for nid, xz in (("numeric-a", list(source_xz)),
                             ("numeric-b", [32.0, 0.0]))}
    saved = (copy.deepcopy(net.specmod.NODES), net._PLAN_PATCHES,
             net._PLAN_KEEPOUTS, net._PLAN_PAD_KEEPOUTS)
    try:
        net._PLAN_PATCHES = net._PLAN_KEEPOUTS = net._PLAN_PAD_KEEPOUTS = None
        net.specmod.NODES.update(nodes)
        doc = {
            "attachment": {"node": "numeric-a"}, "nodes": copy.deepcopy(nodes),
            "terminals": {"end": {"node_id": "numeric-b", "xz": [32.0, 0.0]}},
            "road_edges": [{"id": "numeric-north", "a": "numeric-a",
                            "b": "numeric-b", "patch": f.id,
                            "cls": "trunk", "pri": 1}],
            "phase": {"allowed_biomes": ["meadows"]}, "frontier": {},
            "final_departure": "end", "transport": []}
        fields = {f.id: f}
        if turn_back:
            doc["nodes"]["numeric-b"]["xz"] = [-60., 0.]
            doc["terminals"]["end"]["xz"] = [-60., 0.]
        if overlap:
            from dataclasses import replace
            f = replace(f, id="north-search-first")
            f.biome[:, 170:183] = 2
            other = net.fieldmod.Field(
                "north-search-second", 0., 100., f.half, f.step, f.n,
                f.h.copy(), np.ones_like(f.biome))
            other.biome[:221] = f.biome[100:]
            if overlap == "foreign":
                other.biome[100, 176] = 1
            fields.update({f.id: f, other.id: other})
            doc["road_edges"][0]["patch"] = f.id
        if blocked is not None:
            for nid, x in (("numeric-c", 56.), ("numeric-d", 88.)):
                doc["nodes"][nid] = {**nodes["numeric-b"], "xz": [x, 0.]}
            gap_patch = f.id
            if blocked:
                gap_patch = "excluded-biome"
                fields[gap_patch] = net.fieldmod.Field(
                    gap_patch, f.cx, f.cz, f.half, f.step, f.n, f.h,
                    np.full_like(f.biome, 2))
            for sid, a, b, patch_id in (
                    ("numeric-gap", "numeric-b", "numeric-c", gap_patch),
                    ("numeric-tail", "numeric-c", "numeric-d", f.id)):
                doc["road_edges"].append(
                    {"id": sid, "a": a, "b": b, "patch": patch_id, "cls": "trunk", "pri": 1})
            # Keep the terminal survey box inside the exact field.
            doc["terminals"]["end"] = {"node_id": "numeric-c", "xz": [56., 0.]}
        base, _ = net._ww_leg(
            f, net._ww_corridor(f), (-6.0 if short_approach else -32.0, 0.0), (0.0, 0.0))()
        base.update(id="numeric-base", patch="mainland", cls="trunk", pri=1,
                    station_m=1.0, terrain_stations=len(base["nodes"]),
                    grade_max_measured=0.0, zones_carriageway=[],
                    abutments=[], **{"from": "numeric-source", "to": "numeric-a"})
        _, joint = net._jd_fixture(
            base["id"], base["nodes"], base["profile_y"])
        state = {"pads": [], "pads_missing": [],
                 "joints": {base["id"]: joint}, "water_cache": {}}
        # Empty environmental populations; routing, joint fitting and the
        # terrain writer remain the real implementations over the numeric bed.
        water_route = net.water_route
        trims = {}

        def measure_trims(field, corridor, road, joint, *, build, refusal):
            for end in ("a", "b"):
                for stations in (1, 5):
                    candidate, _ = build(trim={end: stations})
                    trims[end, stations] = refusal(candidate)
            # A failed owner fit can carry geometry past the ordinary return
            # path. A water retry must not start from an already lost landing.
            for stations in (1, 5):
                candidate, state = build(trim={"b": stations})
                candidate["profile_constraints"] = {"bindings": [
                    dict(station=1, xz=candidate["nodes"][1], lower_y=35., upper_y=34.)]}
                error = net._OwnProfileRefusal("conflicting bench", candidate=(candidate, state))
                assert net._refused_adjacency_candidate(error) is not None
                with patch.object(net, "build_segment", side_effect=error):
                    try:
                        build(trim={"b": stations})
                    except ValueError as exc:
                        retryable = net._refused_adjacency_candidate(exc) is not None
                        assert retryable == (stations == 1), (stations, retryable)
                    else:
                        raise AssertionError("failed bench was accepted")
            return water_route(field, corridor, road, joint, build=build, refusal=refusal)

        with patch.object(poi, "load", return_value=[]), \
                patch.object(net, "pad_claims", return_value=[]), \
                patch.object(net, "water_route", measure_trims if check_trims else water_route):
            result, _ = append_routes(
                doc, fields, {"segments": [base]}, {}, net, None,
                plan_state=state)
        if check_trims:
            assert trims == {("a", 1): None, ("b", 1): None,
                             ("a", 5): "detached_source", ("b", 5): "detached_landing"}, trims
        roads = {s["id"]: s for s in result["segments"]}
        if turn_back:
            road = roads.get("numeric-north")
            if short_approach:
                return (not doc["route_refusals"] and road is not None
                        and road["nodes"][0] == [0., 0.] and road["nodes"][-1] == [-60., 0.]
                        and road["nodes"][1][1] != 0.
                        and road["writer_water"]["final_verdict"] == "CLEAR")
            return (not doc["route_refusals"] and road is not None
                    and road["nodes"][0] == [0., 0.] and road["nodes"][-1] == [-60., 0.]
                    and min(abs(z - base["nodes"][-1][1]) for x, z in road["nodes"]
                            if -28. <= x <= -12.) >= road["width_m"]
                    and road["writer_water"]["final_verdict"] == "CLEAR")
        if overlap == "foreign":
            return "numeric-north" not in roads and bool(doc["route_refusals"])
        if overlap:
            return (not doc["route_refusals"] and roads["numeric-north"]["patch"] == other.id
                    and max(z for x, z in roads["numeric-north"]["nodes"]) > 160.
                    and roads["numeric-north"]["writer_water"]["final_verdict"] == "CLEAR")
        if blocked is not None:
            prefix = {"numeric-base", "numeric-north"}
            if not blocked:
                return set(roads) == prefix | {"numeric-gap", "numeric-tail"} and not doc["route_refusals"]
            misses = {row["id"]: row for row in doc["route_refusals"]}
            if "numeric-gap" not in misses:
                raise AssertionError("excluded biome failed to refuse the walking predecessor")
            return (set(roads) == prefix and set(misses) == {"numeric-gap", "numeric-tail"}
                    and misses["numeric-tail"]["kind"] == "source_predecessor"
                    and misses["numeric-tail"]["diagnostic"] == {"predecessor": "numeric-gap"})
        return (set(roads) == {"numeric-base", "numeric-north"}
                and doc["nodes"]["numeric-a"]["xz"] == list(source_xz)
                and all(_require_source_footprint(s, source_xz) is None
                        for s in roads.values())
                and all(s["writer_water"]["final_verdict"] == "CLEAR"
                        for s in roads.values())
                and doc["route_refusals"] == [])
    finally:
        net.specmod.NODES.clear()
        net.specmod.NODES.update(saved[0])
        net._PLAN_PATCHES, net._PLAN_KEEPOUTS, net._PLAN_PAD_KEEPOUTS = saved[1:]


def _north_drowned_regression(kind):
    """A real transverse wet footprint stays trimmed through later rebuilds."""
    import network as net
    sea = {"terminal": net._dt_terminus, "interior": net._dt_notch,
           "dry": net._dt_dry}[kind]
    corr = net._ww_corridor(net._ww_field(sea))
    raw = net._dt_leg(sea)
    original = raw()[0] if kind == "dry" else None
    shortest = None
    if kind == "terminal":
        # Find the minimum physically successful CANONICAL trim independently
        # of the recovery helper's ordering, including preceding wet attempts.
        for count in sorted(net.WATER_TRIM_STATIONS):
            for end in ("a", "b"):
                try:
                    candidate, _ = raw(trim={end: count})
                except net.DrownedFootprint as exc:
                    if not exc.stations:
                        return False
                    continue
                shortest = candidate
                break
            if shortest is not None:
                break
    try:
        rec, _, rebuild = _north_route_builders(net, corr, raw)
        # A later water remedy may request less trim, but cannot resurrect the
        # drowned stations removed by the initial canonical recovery.
        again, _ = rebuild(**({"trim": {"b": 1}} if kind == "terminal" else {}))
    except net.DrownedFootprint as exc:
        return kind == "interior" and bool(exc.stations)
    if kind == "dry":
        preserved = (rec["nodes"][0] == original["nodes"][0]
                     and rec["nodes"][-1] == original["nodes"][-1]
                     and rec["length_m"] == original["length_m"])
    else:
        preserved = shortest is not None and rec["nodes"] == shortest["nodes"]
    return (kind != "interior" and preserved
            and min(rec["_footprint_min"]) >= net.WATER_LEVEL
            and min(again["_footprint_min"]) >= net.WATER_LEVEL
            and again["nodes"] == rec["nodes"])


def _joint_phase_regression(kind, provisional):
    """Measure protected-disc, datum and grade failures across both phases."""
    import network as net
    f = net.fieldmod.Field(
        "trunk-primary", 0.0, 0.0, 64.5, 1.0, 129,
        np.full((129, 129), 40.0, np.float32),
        np.ones((129, 129), np.uint8))
    base_height = 42.0 if kind == "base_writer" else 40.0
    bank_exit = kind == "bank_exit"
    north_height = (43.8 if kind == "base_grade" else
                    42.0 if kind in ("north_writer", "base_joint") else 40.0)
    if bank_exit:
        north_height = base_height + 0.09
    base, bj = net._jd_fixture(
        "numeric-base", [(float(x), 0.0) for x in range(-32, 1)],
        [base_height] * 33, t=[40.0] * 33, pri=3,
        rung=net.routemod.GRADE["trunk"] if kind == "base_grade" else 0.08,
        pin=(0, 0, base_height) if kind == "base_grade" else
        (32, 32, base_height) if kind == "base_joint" else None)
    north, nj = net._jd_fixture(
        "numeric-north", [(float(x), 0.0) for x in range(33)],
        [north_height] * 33, t=[40.0] * 33, pri=1,
        pin=(0, 0, north_height) if kind in ("base_joint", "base_grade") else None)
    base.update(patch="mainland", **{"from": "numeric-source", "to": "numeric-split"})
    north.update(patch=f.id, **{"from": "numeric-split", "to": "numeric-end"})
    if bank_exit:
        base["is_bridge"][16:29] = [True] * 13
        bj["lo"][16:] = bj["hi"][16:] = base_height
    state = {"pads": [], "pads_missing": [], "joints": {base["id"]: bj},
             "water_cache": {}}
    saved = net._PLAN_PATCHES, net._PLAN_KEEPOUTS, net._PLAN_PAD_KEEPOUTS
    try:
        net._PLAN_PATCHES = net._PLAN_PAD_KEEPOUTS = None
        discs = ([(-16.0, 6.0, 3.0)] if kind == "base_writer" else
                 [(16.0, 6.0, 3.0)] if kind == "north_writer" else [])
        net._PLAN_KEEPOUTS = lambda zones: discs
        doc = {"segments": [base]}
        kept, refused, debt = _joint_routed_profiles(
            doc, [north], {north["id"]: nj}, {f.id: f}, net, state,
            provisional=provisional)
        if bank_exit:
            return (not refused and not debt and kept == [north]
                    and abs(north["profile_y"][0] - base["profile_y"][-1]) < 1e-9)
        north_fails = kind == "north_writer"
        expected_id = "numeric-north" if north_fails else "numeric-base"
        diagnostic_kind = {"base_joint": "joint", "base_grade": "joint"}.get(
            kind, "writer")
        records = debt if provisional and not north_fails else refused
        matching = [r for r in records
                    if r["id"] == expected_id and r["kind"] == diagnostic_kind]
        if not matching:
            return False
        diagnostic = matching[0]["diagnostic"]
        if kind == "base_grade":
            req = net.road_requirements
            measured = req.measure_ground_grade(base)
            tried = diagnostic["junction_binding"]["rungs_tried"]
            return (tried[base["id"]] == [net.routemod.GRADE["trunk"]]
                    and req.ground_grade_refusal(measured, base["cls"]) is None
                    and base["junction_datum"]["verdict"] == "REFUSED"
                    and base["profile_y"] == [base_height] * 33
                    and bool(doc["segments"]) == provisional
                    and kept == [north]
                    and (not refused if provisional else not debt))
        measured_failure = (diagnostic["junction_spread_m"] > 1.0
                            if diagnostic_kind == "joint"
                            else diagnostic["steps"] > 0
                            and diagnostic["keepout_steps"] > 0)
        base_retained = any(s["id"] == "numeric-base" for s in doc["segments"])
        north_retained = any(s["id"] == "numeric-north" for s in kept)
        return (measured_failure
                and base_retained == (provisional or north_fails)
                and north_retained == (not north_fails)
                and (not refused if provisional and not north_fails else not debt)
                and (base["junction_datum"]["verdict"] == "REFUSED"
                     if kind == "base_joint" else
                     (north if north_fails else base)["writer_water"]["final_verdict"]
                     == "REFUSED"))
    finally:
        net._PLAN_PATCHES, net._PLAN_KEEPOUTS, net._PLAN_PAD_KEEPOUTS = saved


def _north_final_grade_regression(provisional):
    """A dry north road earns frontier eligibility only at its authored grade."""
    from unittest.mock import patch
    import network as net

    for grade in (.11, .12):
        size = 129
        field = net.fieldmod.Field(
            "north-grade", 0., 0., size / 2, 1., size,
            np.empty((size, size), np.float32), np.ones((size, size), np.uint8))
        field.h[:] = 40. + grade * (field.x0 + np.arange(size))
        x = np.arange(33, dtype=float)
        road, joint = net._jd_fixture(
            "numeric-north", [(v, 0.) for v in x], 40. + grade * x, rung=grade)
        road.update(patch=field.id, **{"from": "root", "to": "frontier"})
        state = {"pads": [], "pads_missing": [], "joints": {}, "water_cache": {}}
        with patch.multiple(net, _PLAN_PATCHES=None, _PLAN_PAD_KEEPOUTS=None,
                            _PLAN_KEEPOUTS=lambda _zones: []):
            kept, refused, debt = _joint_routed_profiles(
                {"segments": []}, [road], {road["id"]: joint},
                {field.id: field}, net, state, provisional=provisional)
        if debt or road["writer_water"]["final_verdict"] != "CLEAR":
            return False
        if grade == .11:
            if not kept or refused:
                return False
        elif kept or [(r["id"], r["kind"], r["error"]) for r in refused] != [
                (road["id"], "authored_grade", "emitted ground grade 12% > 11%")]:
            return False
    return True


def _source_connection_regression(kind):
    """Real numeric routing and deck assembly, judged by the source gate itself."""
    import network as net
    f = net.fieldmod.Field(
        "numeric-source", 0.0, 0.0, 64.5, 1.0, 129,
        np.full((129, 129), 40.0, np.float32),
        np.ones((129, 129), np.uint8))
    corr = net.routemod.Corridor(f, cell_m=1.0, grade_max=0.08,
                                 roughness_weight=0.0)
    road, _ = net._ww_leg(f, corr, (0.0, 0.0), (32.0, 0.0))()
    # Retain nominal shared topology even for the physically detached cases.
    road.update(id="numeric-source-road", **{"from": "shared-source"})
    source, expected = {
        "snap": ((-0.38, -0.38), True),
        "shift2": ((-2.0, 0.0), True),
        "diagonal": ((-2.0, -2.0), True),
        "cap_edge": ((-4.0, 0.0), True),
        "side_edge": ((16.0, 4.0), True),
        "interior": ((16.0, 0.0), True),
        "outside_edge": ((-4.001, 0.0), False),
        "detached": ((-6.0, 0.0), False),
        "far_detached": ((-35.0, 0.0), False),
        "all_bridge": ((0.0, 0.0), False),
        "bridge_fan": ((18.0, 0.0), False),
        "registered_deck": ((0.0, 0.0), True),
        "missing_handoff": ((0.0, 0.0), False),
        "infeasible_deck": ((0.0, 0.0), False),
        "detached_deck": ((-6.0, 0.0), False),
        "foreign_deck": ((0.0, 0.0), False),
        "declared_wrong_handoff": ((0.0, 0.0), False),
        "declared_deck": ((0.0, 0.0), True),
        "declared_wrong_endpoint": ((0.0, 0.0), False),
        "declared_wrong_datum": ((0.0, 0.0), False),
        "declared_unclamped": ((0.0, 0.0), False),
        "unsupported_deck": ((0.0, 0.0), False),
        "overlap_covered": ((0.0, 0.0), True),
        "overlap_gap": ((0.0, 0.0), False),
        "overlap_missing_handoff": ((0.0, 0.0), False),
    }[kind]
    deck_case = kind in ("registered_deck", "missing_handoff",
                         "infeasible_deck", "detached_deck", "foreign_deck",
                         "declared_wrong_handoff", "unsupported_deck",
                         "declared_deck", "declared_wrong_endpoint",
                         "declared_wrong_datum", "declared_unclamped",
                         "overlap_covered", "overlap_gap",
                         "overlap_missing_handoff")
    if kind == "all_bridge" or deck_case:
        road["is_bridge"] = [True] * len(road["nodes"])
    elif kind == "bridge_fan":
        road["is_bridge"] = [p[0] >= 16.0 for p in road["nodes"]]
    crossing_doc = {"contract": {"deck_datum_y": 40.0, "bank_level_run_m": 6.0}}
    structural_refusal = True
    if deck_case:
        road["crossings"] = [{
            "crossing_id": "numeric-source-x01",
            "status": "detected", "span_m": 32.0,
            "required_deck_y": 40.0, "legal_deck_y_interval": [40.0, 40.0],
            "ribbon_width_m": 6.0, "single_H_both_banks": True,
            "bank_level_run_m": 6.0, "why_terrain_failed": "numeric deck",
            "water_surface_y": 30.0,
            "bank_a": {"xz": [0.0, 0.0], "ground_y": 40.0},
            "bank_b": {"xz": [32.0, 0.0], "ground_y": 40.0},
        }]
        road["bank_level"] = ([] if kind == "missing_handoff" else [
            {"crossing_id": "numeric-source-x01", "level_at_y": 40.0}])
        if kind == "infeasible_deck":
            road["crossings"][0]["legal_deck_y_interval"] = [35.0, 35.0]
        if kind == "foreign_deck":
            road["crossings"][0]["segment_id"] = "foreign-road"
        if kind.startswith("declared_"):
            crossing = road["crossings"].pop()
            crossing["bank_a"].update(node=road["from"], road_deck_y=40.0)
            crossing["bank_b"].update(node=road["to"], road_deck_y=40.0)
            # Exercise the canonical bank-node/contract fills, not hand-added
            # crossing IDs or pre-filled deck authority in the fixture.
            for key in ("required_deck_y", "single_H_both_banks",
                        "ribbon_width_m", "bank_level_run_m",
                        "legal_deck_y_interval"):
                crossing.pop(key)
            crossing_doc.update(
                declared=[crossing],
                contract={"deck_datum_y": 40.0, "bank_level_run_m": 6.0})
            road["abutments"] = [
                {"node": node, "end": end, "level_y": 40.0,
                 "level_run_m": 6.0, "within_clamp": True,
                 "ribbon_width_m": 6.0, "ribbon_end_xz": list(xz)}
                for node, end, xz in (
                    (road["from"], "a", road["nodes"][0][:2]),
                    (road["to"], "b", road["nodes"][-1][:2]))]
            source_handoff = road["abutments"][0]
            if kind == "declared_wrong_handoff":
                source_handoff["node"] = "unrelated-source"
            elif kind == "declared_wrong_endpoint":
                source_handoff["ribbon_end_xz"] = [8.0, 0.0]
            elif kind == "declared_wrong_datum":
                source_handoff["level_y"] = 39.0
            elif kind == "declared_unclamped":
                source_handoff["within_clamp"] = False
        if kind == "unsupported_deck":
            # Eighty-metre piles on a real numeric bed: the real support
            # solver must refuse, independently of the other deck guards.
            f.h.fill(-40.0)
            crossing = road["crossings"][0]
            for bank in ("bank_a", "bank_b"):
                crossing[bank]["ground_y"] = -40.0
            bw = net.boardwalk
            span = {dst: crossing[src]
                    for dst, src in bw.SPAN_FROM_CROSSING.items()
                    if src != "segment_id"}
            span.update(segment=road["id"], bank_a=crossing["bank_a"],
                        bank_b=crossing["bank_b"], terminal_banks=[])
            bed = bw._fixture_bed(f.bilinear, "unsupported north source")
            for spacing in bw.BENT_SPACINGS_M:
                pieces = bw.build_pieces(
                    span, bed, 40.0, bent_spacing_m=spacing)
                pieces, _ = bw.trim_buried_overhang(span, pieces, bed, 40.0)
                structural_refusal &= not bw.asm.verify(
                    pieces, bed, note="numeric unsupported source")["ok"]
    segments = [road]
    if kind.startswith("overlap_"):
        a, b = ((8.0, 0.0), (32.0, 0.0)) if kind == "overlap_gap" else (
            (0.0, 0.0), (24.0, 0.0))
        earlier, _ = net._ww_leg(f, corr, a, b)()
        earlier.update(id="numeric-earlier-road",
                       **{"from": "earlier-a", "to": "earlier-b"})
        earlier["is_bridge"] = [True] * len(earlier["nodes"])
        retained = copy.deepcopy(road["crossings"][0])
        retained.update(crossing_id="numeric-earlier-x01",
                        span_m=earlier["length_m"])
        retained["bank_a"]["xz"] = list(a)
        retained["bank_b"]["xz"] = list(b)
        earlier["crossings"] = [retained]
        earlier["bank_level"] = ([] if kind == "overlap_missing_handoff" else [
            {"crossing_id": retained["crossing_id"], "level_at_y": 40.0}])
        segments.insert(0, earlier)
    population_matches = True
    before = copy.deepcopy((road["nodes"], road["profile_y"], road["is_bridge"]))
    if kind in ("snap", "detached", "registered_deck", "declared_deck"):
        # A held root datum is not deck ownership. Conversely, a genuine
        # crossing must reach the post-joint structure/footprint judge.
        precheck = road if kind != "detached" else {
            **road, "abutments": [{"node": road["from"]}]}
        try:
            _require_root_candidate(precheck, source, crossing_doc)
        except _DetachedNorthRoot:
            if kind != "detached":
                return False
        else:
            if kind == "detached":
                return False
    try:
        population = _source_crossing_population(segments, crossing_doc, net)
        if kind.startswith("overlap_"):
            # Real corridor census, not a manually supplied collapse map.
            population_matches = (
                population["collapse"]["collapsed"].get("numeric-source-x01")
                == "numeric-earlier-x01"
                and len(population["corpus"]["detected"]) == 1
                and population["corpus"]["detected"][0]["segment_id"]
                == "numeric-earlier-road")
        _require_source_connection(
            road, source, fields={f.id: f}, segments=segments,
            crossings=crossing_doc, net=net, population=population)
        covered = True
    except ValueError:
        covered = False
    return (covered == expected and structural_refusal and population_matches
            and (road["nodes"], road["profile_y"], road["is_bridge"]) == before)


def _outboard_deck_contacts_regression():
    """A usable deck can land farther inland than the road's half-width."""
    import field
    import route

    f = field.Field("north-outboard", 0., 0., 16.5, 1., 33,
                    np.full((33, 33), 40., np.float32),
                    np.ones((33, 33), np.uint8))
    corr = route.Corridor(f, cell_m=1.0)
    ij = corr.cell_of(8., 0.)
    x, z = lip = tuple(corr.cell_world(*ij))
    corr.forbid = np.zeros_like(corr.wet)
    corr.forbid[ij] = True
    span = {"bank_a": {"xz": (x - 24., z)}, "bank_b": {"xz": (x - 8., z)}}
    contacts = _dry_deck_contacts(corr, span, lip, 4.)
    return ((x, z + 1.) in contacts and lip not in contacts
            and all(px >= x and math.dist((px, pz), lip) <= 4.
                    for px, pz in contacts))


def _north_native_prerequisite_regression():
    """Keep the canonical reason when a measured road lost its native model."""
    import network as net

    road = dict(id="north-profile-prerequisite", nodes=[(0., 0.), (2., 0.)],
                profile_y=[35., 35.], crossings=[], width_m=6.,
                **{"from": "north-test-a", "to": "north-test-b"})
    gate = net.plan_refusal(road, [], worldseed.seed(), fld=None, coverage=False)
    if gate != "native_profile_prerequisite":
        return False
    refusal = CandidateRefusal(gate, _north_gate_diagnostic(net, road, gate, None, []))
    return (refusal.stage == "native_profile_prerequisite"
            and refusal.reason["verdict"] == "PREREQUISITE"
            and refusal.reason["native_profile_status"]["verdict"] == "UNPROVEN"
            and "model" in refusal.reason["why"].lower())


def _north_residual_regression():
    """A physically impossible interval remains a structured road refusal."""
    import network as net

    spans = net.routemod.profile_residual_spans(
        np.array([0., 2.]), .11, lo=np.array([35., 36.]), hi=np.array([35., 36.]))
    if spans != [(0, 1)]:
        return False
    witness = {"stations": [0, 1], "xz_from": [0., 0.], "xz_to": [2., 0.],
               "length_m": 2., "why": "no slope-limited profile exists"}
    road = {"id": "north-residual", "residual_infeasible": [witness]}
    gate = net.plan_refusal(road, [], worldseed.seed(), fld=None, coverage=False)
    refusal = CandidateRefusal(gate, _north_gate_diagnostic(net, road, gate, None, []))
    return (refusal.stage == "residual_infeasible"
            and refusal.reason["verdict"] == "REFUSED"
            and refusal.reason["residual_infeasible"] == [witness])


def selftest():
    """Deterministic known-bad cases; no scans, server, ledger or world writes."""
    import copy
    import tempfile
    cases = []
    def case(name, fn):
        try:
            ok = bool(fn())
        except Exception as exc:
            print(f"BAD {name}: {exc}")
            cases.append(False)
            return
        print(f"{'OK' if ok else 'BAD'} {name}")
        cases.append(ok)
    case("north refusal retains the missing native model prerequisite",
         _north_native_prerequisite_regression)
    case("north refusal retains the infeasible terrain interval", _north_residual_regression)
    for kind in ("writer", "grade", "clear", "withheld"):
        case(f"north root respects base road eligibility ({kind})",
             lambda kind=kind: _root_attachment_regression(kind))
    case("joint north writer resolves the base road's field role",
         _joint_field_role_regression)
    case("water remedies retain source and pinned landing footprints",
         lambda: _joint_field_role_regression(check_trims=True))
    case("fractional source joins through real routing, joint and writer gates",
         lambda: _joint_field_role_regression((0.38, 0.38)))
    case("north road turns clear rather than retracing its incoming road",
         lambda: _joint_field_role_regression(turn_back=True))
    case("short approach does not force a reverse first step inside the junction",
         lambda: _joint_field_role_regression(turn_back=True, short_approach=True))
    for overlap in ("matching", "foreign"):
        case(f"north detour around a clipped biome barrier ({overlap})",
             lambda overlap=overlap: _joint_field_role_regression(overlap=overlap))
    for blocked in (False, True):
        case(f"north walking chain preserves its real predecessor (blocked={blocked})",
             lambda blocked=blocked: _joint_field_role_regression(blocked=blocked))
    for kind in ("snap", "shift2", "diagonal", "cap_edge", "side_edge",
                 "interior", "outside_edge", "detached", "far_detached",
                 "all_bridge", "bridge_fan", "registered_deck",
                 "missing_handoff", "infeasible_deck", "detached_deck",
                 "foreign_deck", "declared_wrong_handoff", "unsupported_deck",
                 "declared_deck", "declared_wrong_endpoint",
                 "declared_wrong_datum", "declared_unclamped",
                 "overlap_covered", "overlap_gap", "overlap_missing_handoff"):
        case(f"source physical connection {kind}",
             lambda kind=kind: _source_connection_regression(kind))
    case("an outboard deck can hand off farther from the nominal bank",
         _outboard_deck_contacts_regression)
    for kind in ("terminal", "interior", "dry"):
        case(f"north canonical drowned-footprint recovery {kind}",
             lambda kind=kind: _north_drowned_regression(kind))
    for kind in ("base_writer", "base_joint", "base_grade", "north_writer"):
        for provisional in (True, False):
            case(f"{kind} keeps measured refusal with provisional={provisional}",
                 lambda kind=kind, provisional=provisional:
                 _joint_phase_regression(kind, provisional))
    for provisional in (True, False):
        case(f"dry exit stays flush with the held bridge bank with provisional={provisional}",
             lambda provisional=provisional: _joint_phase_regression("bank_exit", provisional))
        case(f"dry north frontier grade remains binding with provisional={provisional}",
             lambda provisional=provisional: _north_final_grade_regression(provisional))
    case("pre-kall uses actual preset Fader key and excludes Deep North",
         lambda: "defeated_fader" in phase_policy("pre-kall")["global_keys"]
         and "deepnorth" not in phase_policy("pre-kall")["allowed_biomes"])
    case("pre-eikthyr does not inherit later biomes",
         lambda: phase_policy("pre-eikthyr")["allowed_biomes"] == ["meadows"])
    def frontier_case():
        h = np.zeros((17, 17), np.float32)
        b = np.full((17, 17), 8, np.uint8)
        h[7:16, 6:11] = 35.0
        b[7:14, 6:11] = 1
        b[14:16, 6:11] = 7
        grid = dict(seed="Contract", step=32, extent=256, height=h, biome=b)
        r = coarse_route(grid, (0.0, 0.0), preset="pre-kall")
        return r["frontier"]["coarse_northing_m"] == 176.0 and all(
            p[1] < 208.0 for p in r["path"])
    case("higher forbidden Deep North shore cannot win the frontier search", frontier_case)
    def windows_case():
        r = {"path": [[0.0, float(z), False] for z in range(0, 1025, 32)]}
        windows = route_windows(r)
        return len(windows) > 1 and all(any(
            abs(x-w.cx) + 96 <= w.half and abs(z-w.cz) + 96 <= w.half
            for w in windows) for x, z, _ in r["path"])
    case("north corridor is not truncated to the old spawn-window extent", windows_case)
    def measured_fallback(kind):
        import field as F
        import route as R
        import north_transport as NT
        search = {"candidate_order": [11, 12], "search_step_m": SEARCH_STEP_M}
        def raster(height, n=257):
            return F.Field("constructed", 0.0, 0.0, n/2.0, 1.0, n,
                           np.full((n, n), height, np.float32),
                           np.ones((n, n), np.uint8))
        def evaluate(candidate_id):
            first = candidate_id == 11
            try:
                if kind == "lighthouse":
                    from types import SimpleNamespace
                    f = raster(50.0)
                    if first:
                        f.h[:] += np.arange(f.n, dtype=np.float32)[None, :] * 0.5
                    surface, _ = planned_surface({f.id: f}, [], None)
                    seat = NT.lighthouse_seat(surface, [0.0, 0.0], 0.0,
                                              SimpleNamespace(size_x=8.0, size_z=8.0))
                    if seat is None:
                        raise ValueError("real lighthouse footprint has no dry level seat")
                    return seat
                if kind == "landing":
                    f = raster(35.0 if first else 30.75)
                    return _landing_point({f.id: f}, [0.0, 0.0], [0.0, 24.0], {"meadows"})
                if kind == "road":
                    corr = R.Corridor(raster(35.0, n=65), cell_m=1.0)
                    corr.forbid = np.zeros((corr.m, corr.m), bool)
                    if first:
                        corr.forbid[:, 32] = True
                    path = corr._astar((32, 2), (32, 62))
                    if path is None:
                        raise ValueError("measured A* has no path through the protected wall")
                    return path
                if kind == "dock":
                    f = raster(NT.A.DECK_Y-1.0 if first else NT.A.DECK_Y)
                    NT._root_access(f.at(0.0, 0.0), NT.A.DECK_Y, "constructed dock")
                    return candidate_id
                f = raster(29.0 if first else 20.0)
                wf = NT.W.Field(f.id, f.cx, f.cz, f.half, f.step, f.n, f.h, f.biome)
                surface = NT.WF.Surface.__new__(NT.WF.Surface)
                surface.fields, surface.field_names = {f.id: wf}, ["constructed measured raster"]
                depths = NT.WF.hull_depths(surface, 0.0, 0.0, 0.0, "VikingShip")
                if not NT._hull_usable(depths, "VikingShip"):
                    raise ValueError(f"measured full-hull depths fail: {depths[:4]}")
                return depths[:4]
            except (ValueError, SystemExit) as exc:
                raise CandidateRefusal("road" if kind == "road" else
                                       "landing" if kind == "landing" else "transport", exc) from exc
        selected, failures = select_frontier(search, evaluate)
        return bool(selected) and [r["candidate_id"] for r in failures] == [11]
    for kind in ("landing", "road", "dock", "hull", "lighthouse"):
        case(f"real {kind} predicate rejects the highest shore and permits the later shore",
             lambda kind=kind: measured_fallback(kind))
    for kind, label in (
            ("freeboard", "both emitted docks meet their road freeboard benches"),
            ("depth", "a measured shallower Odin hull must fit BOTH ferry endpoints"),
            ("beam", "a measured narrower hull survives a real sea-lane beam obstruction"),
            ("journey", "deep endpoint berths cannot excuse a shallower sea journey"),
            ("egress", "leave measured berths bow-first around a shallow coastal marker"),
            ("channel", "navigate opposing headlands through a measured winding channel"),
            ("direct_headland", "round a headland between two berths without an intermediate waypoint"),
            ("headland", "round a departure headland without dropping the offshore waypoint"),
            ("return_headland", "round an arrival headland and remeasure the published voyage"),
            ("blocked", "all measured hulls refuse a shoal on the actual voyage"),
            ("mismatched", "different feasible boats at each endpoint are not one usable ferry"),
            ("retry", "failed earlier hulls cannot skip a physically feasible higher shore")):
        case(label, lambda kind=kind: _measured_vessel_regression(kind))
    def exhausted():
        search = {"candidate_order": list(range(65)), "search_step_m": SEARCH_STEP_M}
        visited = []
        def evaluate(candidate_id):
            visited.append(candidate_id)
            raise CandidateRefusal("road", f"measured refusal {candidate_id}")
        try:
            select_frontier(search, evaluate)
        except CandidateRefusal as exc:
            evidence = json.loads(str(exc))
            return (exc.stage == "exhausted" and visited == search["candidate_order"]
                    and [r["candidate_id"] for r in evidence["rejected"]] == visited
                    and evidence["not_a_fine_maximum_proof"])
        return False
    case("all candidates fail with explicit reasons, without a top-N retry cap", exhausted)
    def alternative_coverage():
        from types import SimpleNamespace
        search = {"path": [[0.0, 0.0, False], [1536.0, 2048.0, False]]}
        windows = route_windows(search)
        fields = {w.fid: SimpleNamespace(cx=w.cx, cz=w.cz, half=w.half, step=w.step)
                  for w in windows}
        require_search_coverage(search, fields)
        for foreign in ("absent", "foreign", "old-half-grid"):
            bad = copy.deepcopy(fields)
            if foreign == "foreign":
                bad[windows[-1].fid].cz += 512.0
            elif foreign == "old-half-grid":
                bad[windows[-1].fid].cx += 0.5
            else:
                bad.pop(windows[-1].fid)
            try:
                require_search_coverage(search, bad)
            except ValueError:
                continue
            return False
        return True
    case("absent or foreign alternative fine coverage refuses the entire search", alternative_coverage)
    def reconstructible():
        search = {"candidate_order": [2, 3], "frontier": {"coarse_cell_m": 32.0},
                  "corridor_tree": {1: [0.0, 0.0, False, None],
                                    2: [0.0, 64.0, False, 1],
                                    3: [512.0, 32.0, False, 1]}}
        return (route_for_candidate(search, 3)["path"] == [
            [0.0, 0.0, False], [512.0, 32.0, False]]
            and any(w.cx > 500.0 for w in route_windows(search)))
    case("shared predecessor tree preserves and covers an alternative corridor", reconstructible)
    valid = {"schema_version": 1, "seed": "Contract", "world": "Contract",
             "attachment": {"node": "a", "segment_id": "trunk"},
             "provisional": False, "nodes": {"a": {"xz": [0, 0]}, "b": {"xz": [0, 10]}},
             "road_edges": [{"id": "r", "a": "a", "b": "b", "patch": "fine"}],
             "routed_road_ids": ["r"], "route_refusals": [], "transport": [],
             "terminals": {"final": {"xz": [0, 10], "node_id": "b", "segment_id": "r",
                                      "sea_xz": [0, 20], "final_departure": True}},
             "final_departure": "final"}
    def rejected(change):
        doc = copy.deepcopy(valid); change(doc)
        with tempfile.TemporaryDirectory() as tmp, worldseed.scope("Contract", "Contract"):
            path = Path(tmp) / "itinerary.yaml"
            path.write_text(yaml.safe_dump(doc))
            try:
                load_itinerary(path)
            except (ValueError, SystemExit):
                return True
        return False
    case("complete trunk to final departure is readable", lambda: not rejected(lambda d: None))
    case("unattached trunk cannot authorize a northern route",
         lambda: rejected(lambda d: d["attachment"].update(node="detached")))
    case("foreign itinerary refuses instead of borrowing fixture geography",
         lambda: rejected(lambda d: d.update(seed="Foreign")))
    case("provisional itinerary cannot be built",
         lambda: rejected(lambda d: d.update(provisional=True)))
    case("unresolved base survey debt cannot become a final itinerary",
         lambda: rejected(lambda d: d.update(
             base_route_refusals=[{"id": "base", "kind": "writer"}])))
    case("unread provisional declaration fails closed",
         lambda: rejected(lambda d: d.pop("provisional")))
    case("missing final departure is not accepted as an empty transport job",
         lambda: rejected(lambda d: d.update(final_departure="missing")))
    case("lone nonfinal dock is not a ferry",
         lambda: rejected(lambda d: d["terminals"].update(other={
             "xz": [0, 0], "node_id": "a", "segment_id": "r", "final_departure": False})))
    case("missing required road-ground cannot shrink the population",
         lambda: rejected(lambda d: d.update(routed_road_ids=[])))
    case("road-to-dock intent away from its endpoint refuses",
         lambda: rejected(lambda d: d["terminals"]["final"].update(xz=[20, 10])))
    case("self-paired ferry refuses",
         lambda: rejected(lambda d: d.update(transport=[{"id": "bad", "a": "final", "b": "final"}])))
    return 0 if all(cases) else 1


if __name__ == "__main__":
    raise SystemExit(selftest() if sys.argv[1:] == ["selftest"] else general_main())
