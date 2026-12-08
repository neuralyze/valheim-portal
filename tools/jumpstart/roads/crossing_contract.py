"""Shared physical policy for roads and their declared bridge handoffs."""

import math

import numpy as np
from field import Field
import route as routemod

# Moved verbatim from roads/network.py, not another set of eligibility defaults.
WIDTH_M = {"trunk": 6.0, "spur": 4.0, "mountain": 4.0}
BANK_LEVEL_M = 6.0
STATION_M = 2.0
SIMPLIFY_TOL_M = 1.0
TANGENT_MIN_NORM_M = 1e-9


def detected_deck_rejection(seg: dict) -> dict | None:
    """An explicitly incompatible pair of banks cannot carry a level deck."""
    for bank in seg.get("bank_level", ()):
        if bank["single_H_both_banks"] is False:
            low, high = bank["legal_interval"]
            return {
                "why": f"{bank['crossing_id']} has no common deck height: "
                       f"the banks require at least {low:.4f} m and allow "
                       f"at most {high:.4f} m",
                "crossing_id": bank["crossing_id"],
                "legal_deck_y_interval": bank["legal_interval"],
            }
    return None


def deck_ground_mask(bank, opposite):
    """Ground inside the trunk deck strip, excluding both bank join planes."""
    (ax, az), (bx, bz) = sorted((tuple(map(float, bank)), tuple(map(float, opposite))))
    dx, dz = bx-ax, bz-az
    span = math.hypot(dx, dz)
    ux, uz = dx/span, dz/span
    half = routemod.footprint_half_m(WIDTH_M["trunk"])

    def inside(x, z):
        # Test each open plane from its own origin. Comparing a normalized
        # projection to span can round the opposite bank inside the deck.
        px, pz = x - ax, z - az
        return (px * dx + pz * dz > 0.0
                and (bx - x) * dx + (bz - z) * dz > 0.0
                and abs(pz * ux - px * uz) <= half)

    return inside


def require_declared_bank(crossing: dict | None, nodes: dict, node_id: str) -> tuple[dict, dict, dict]:
    """Return the declared bank, opposite bank and evidence after remeasurement."""
    node = nodes[node_id]
    crossing_id = node.get("crossing")
    if (crossing is None or crossing.get("crossing_id") != crossing_id
            or crossing.get("owner") != "Crossings" or crossing.get("status") != "declared"):
        raise ValueError(f"{node_id}: missing declared Crossings bank owner")
    banks = (crossing["bank_a"], crossing["bank_b"])
    matched = [i for i, bank in enumerate(banks) if bank["node"] == node_id]
    if len(matched) != 1:
        raise ValueError(f"{node_id}: crossing does not own exactly one bank")
    bank, opposite = banks[matched[0]], banks[1 - matched[0]]
    other = nodes[opposite["node"]]
    proof = node.get("measured", {}).get("physical", {})
    if (not np.array_equal(bank.get("xz"), node["xz"])
            or float(bank["road_deck_y"]) != float(node["level_y"])
            or other.get("crossing") != crossing_id
            or not np.array_equal(opposite.get("xz"), other["xz"])
            or float(opposite["road_deck_y"]) != float(other["level_y"])
            or not proof.get("ok") or proof.get("status") != "verified"
            or not proof.get("source")):
        raise ValueError(f"{node_id}: declared bank geometry/datum/source mismatch")

    from road_requirements import ground_grade_refusal, measure_ground_grade

    # Old verified flags can coexist with 25% approaches. Judge the stations.
    approaches = proof.get("planned_approaches")
    if not isinstance(approaches, list) or len(approaches) != 2:
        raise ValueError(f"{node_id}: crossing proof lacks two trunk approaches; re-emit geography")
    reached = set()
    for approach in approaches:
        grade = measure_ground_grade(approach) if isinstance(approach, dict) else None
        if refusal := ground_grade_refusal(grade, "trunk"):
            raise ValueError(f"{node_id}: crossing proof {refusal}; re-emit geography")
        points, bridge = approach["nodes"], approach["is_bridge"]
        if len(points) < 3 or not bridge[-1] or any(bridge[:-1]):
            raise ValueError(f"{node_id}: crossing proof lacks a ground approach; re-emit geography")
        for side, owned in enumerate(banks):
            if (np.array_equal(points[-2], owned["xz"])
                    and np.array_equal(points[-1], banks[1 - side]["xz"])
                    and approach["profile_y"][-2] == owned["road_deck_y"]):
                reached.add(side)
    if len(reached) != 2:
        raise ValueError(f"{node_id}: trunk approaches do not serve both bank datums; re-emit geography")
    return bank, opposite, proof


def bank_level_mask(arcs, bank_arc: float) -> np.ndarray:
    """Station support for the whole interpolated declared bank-level run.

    Include roundoff-sized boundary differences and, when the boundary lies
    between stations, its outer bracket. Otherwise interpolation would start
    a slope inside the six-metre run. No physical allowance is relaxed.
    """
    arcs = np.asarray(arcs, dtype=np.float64)
    selected = np.abs(arcs-bank_arc) <= BANK_LEVEL_M+1e-9
    indices = np.flatnonzero(selected)
    if len(indices):
        first, last = indices[0], indices[-1]
        if first > 0 and bank_arc-arcs[first] < BANK_LEVEL_M-1e-9:
            selected[first-1] = True
        if last+1 < len(arcs) and arcs[last]-bank_arc < BANK_LEVEL_M-1e-9:
            selected[last+1] = True
    return selected


def footprint_offsets(width_m: float, lat_step_m: float = 0.5) -> np.ndarray:
    """Exact mandatory lateral probes shared by sweeps and necessary proofs."""
    extent = routemod.footprint_half_m(width_m)
    count = int(math.floor(extent / lat_step_m + 1e-9))
    return np.unique(np.concatenate(
        [np.arange(-count, count+1)*lat_step_m, [-extent, extent]]))

def straighten(pts, s, a: int, b: int):
    """Replace stations a..b with a straight line between their endpoints.

    `Crossings` cannot build a curve mid-span and asked for a constant bearing
    across the span plus 6 m each side.  Done on the STATION list, not the
    corridor nodes, so station count and spacing survive and the profile indices
    stay valid.
    """
    ax, az = pts[a]
    bx, bz = pts[b]
    span = s[b] - s[a]
    out = list(pts)
    for k in range(a + 1, b):
        f = (s[k] - s[a]) / span if span > 0 else 0.0
        out[k] = (ax + (bx - ax) * f, az + (bz - az) * f)
    return out


def _rectangular_samples(fld, xs, zs):
    """Batch the native Field formula, including clamped but uncovered probes."""
    fx, fz = (xs - fld.x0) / fld.step, (zs - fld.z0) / fld.step
    if not (np.isfinite(fx).all() and np.isfinite(fz).all()):
        return None  # Keep scalar refusal ordering for invalid probes.
    j = np.clip(np.floor(fx), 0, fld.n - 2).astype(np.intp)
    i = np.clip(np.floor(fz), 0, fld.n - 2).astype(np.intp)
    tx, tz = fx - j, fz - i
    for weight in (tx, tz):
        weight[weight < 0.] = 0.
        weight[weight > 1.] = 1.
    h = fld.h
    # NumPy 1.x and 2.x promote the scalar expression differently. Match
    # Field.bilinear's weights and keep its multiplication and addition order.
    dtype = (h[0, 0] * 1.).dtype
    ux, uz = (1. - tx).astype(dtype, copy=False), (1. - tz).astype(dtype, copy=False)
    tx, tz = tx.astype(dtype, copy=False), tz.astype(dtype, copy=False)
    values = (h[i, j] * ux * uz + h[i, j + 1] * tx * uz
              + h[i + 1, j] * ux * tz + h[i + 1, j + 1] * tx * tz)
    covered = ((xs >= fld.cx - fld.half) & (xs <= fld.cx + fld.half)
               & (zs >= fld.cz - fld.half) & (zs <= fld.cz + fld.half))
    return values.astype(np.float64, copy=False), covered


def transverse_window(fld, pts, width_m: float, lat_step_m: float = 0.5,
                      *, wet_at: list | None = None
                      ) -> tuple[np.ndarray, np.ndarray,
                                 list[tuple[int, float, float, float]]]:
    """Per-station MIN and MAX generated height across the LEVEL road surface.

    WHY THIS EXISTS, and it is the fourth instance of one defect: a quantity
    certified over one object and consumed as though it were about another.
    `fit_profile` was being handed `t`, the generated height ON THE
    CENTRELINE, and its `+/-cut_fill_max` box was therefore a statement about
    a LINE.  `TerrainComp::ApplyToHeightmap` clamps PER SAMPLE against that
    sample's own generated height, and the ribbon writes a LEVEL bench out to
    `route.footprint_half_m(width)` -- 4.0 m either side on a 6 m trunk.  On a
    cross slope the outermost shoulder sample therefore carries about half the
    transverse relief ON TOP OF whatever cut the profile already owes.

    MEASURED on N4-mid2-terminus, 2026-09-18, by `ribbon.py`'s rasteriser
    after the router had passed the leg: 112 carriageway samples past the
    +/-8 m clamp in the best of three routing variants (239 and 120 in the
    other two), of which 71 were in the carriageway band and **every single
    one sat at lat 3.99-4.12 m** -- the outermost shoulder sample line, not
    one of them on the paved +/-3.0 m.  First breach at arc 24.0 m of
    3,038.4 m and the last at 2,802.8 m, so there was no prefix worth
    terminating at either.  The leg's own routing record read
    `stations_over_clamp: 0`, truthfully, about stations.

    THE CONSTRAINT THIS MAKES EXPRESSIBLE.  For one profile value `y` to be
    writable across a station's whole footprint:

        y <= min(generated over footprint) + clamp
        y >= max(generated over footprint) - clamp

    which is a per-station [lo, hi] pair -- exactly the shape `fit_profile`
    already solves exactly by interval propagation.  Nothing new is modelled;
    the existing solver is finally given the right bounds.  It also makes the
    impossible case a PROOF rather than a surprise: where the footprint's own
    relief exceeds `2 * clamp`, lo > hi and the propagation reports an empty
    interval, which is the honest statement "no profile at any gradient can
    carry a level bench here".

    Sampled at `lat_step_m = 0.5` m -- HALF the 1 m lattice the ribbon is
    written on, so no written sample can hide between two probes.  The
    endpoints of the sweep are INCLUSIVE of `+/-e` because the sample at
    exactly `e` IS written: `ribbon.EDGE_EPS_M` exists because one float ULP
    at `lat = 4.000000000000001` once dropped that sample out of the
    carriageway and left a 1 m wide, 1.76 m deep trench under a batter.

    The normal is taken from the CENTRAL difference of the neighbouring
    stations, which is the tangent the ribbon itself rasterises against, and
    falls back to the one-sided difference at the two ends.
    """
    lats = footprint_offsets(width_m, lat_step_m)
    P = np.asarray(pts, dtype=np.float64)
    tang = np.empty_like(P)
    tang[1:-1] = P[2:] - P[:-2]
    tang[0] = P[1] - P[0]
    tang[-1] = P[-1] - P[-2]
    norm = np.hypot(tang[:, 0], tang[:, 1])
    norm[norm < TANGENT_MIN_NORM_M] = 1.0
    # left normal of (dx, dz) is (dz, -dx)
    nx = tang[:, 1] / norm
    nz = -tang[:, 0] / norm
    lo = np.empty(len(P))
    hi = np.empty(len(P))
    # UNREAD IS NOT CLEAR, AND `Field.bilinear` CANNOT SAY SO: it CLAMPS its
    # sample indices to the patch, so a probe that walks off the window comes
    # back as the edge height instead of as a refusal.  On a footprint sweep
    # that is silent and load-bearing -- the outermost shoulder is the sample
    # this whole function exists for, and it is the first one to leave the
    # patch.  `field.py`'s own request manifest is the DENOMINATOR here: two
    # Fresh42 fields on this host carry the SAME seed name and the SAME seed
    # hash and cover 26 windows and 9, and `require_seed` accepts both.
    # Counted and returned rather than raised, so the caller can name the
    # station and the offset rather than the whole segment.
    off = []
    bulk = getattr(fld, "sample_many", None)
    native = (bulk is None and type(fld) is Field and type(fld.h) is np.ndarray
              and fld.h.dtype in (np.float32, np.float64)
              and fld.n >= 2 and fld.step > 0 and (wet_at is None or type(wet_at) is list)
              and "bilinear" not in vars(fld) and "contains" not in vars(fld))
    sampled = bulk is not None
    if sampled or native:
        all_xs = P[:, 0, None] + nx[:, None]*lats
        all_zs = P[:, 1, None] + nz[:, None]*lats
        if sampled:
            all_hs, covered = bulk(all_xs, all_zs)
        elif (batch := _rectangular_samples(fld, all_xs, all_zs)) is not None:
            all_hs, covered = batch
            sampled = True
    if sampled:
        # Only native arrays and an ordinary collector have no observable
        # per-row dispatch.  Keep custom samplers/collections on the old loop.
        if (type(all_hs) is np.ndarray
                and all_hs.dtype == np.dtype(np.float64)
                and all_hs.flags.c_contiguous
                and all_hs.ndim == 2
                and all_hs.shape == all_xs.shape
                and all_hs.shape[1] > 0
                and type(covered) is np.ndarray
                and covered.dtype == np.dtype(np.bool_)
                and covered.shape == all_xs.shape
                and (wet_at is None or type(wet_at) is list)):
            all_hs.min(axis=1, out=lo)
            all_hs.max(axis=1, out=hi)
            stations, offsets = np.nonzero(~covered)
            off.extend((int(i), float(lats[j]), float(all_xs[i, j]),
                        float(all_zs[i, j])) for i, j in zip(stations, offsets))
            if wet_at is not None:
                stations, offsets = np.nonzero(all_hs < routemod.WATER_LEVEL)
                wet_at.extend((float(all_xs[i, j]), float(all_zs[i, j]), int(i))
                              for i, j in zip(stations, offsets))
            return lo, hi, off
    for i in range(len(P)):
        if sampled:
            xs, zs, hs = all_xs[i], all_zs[i], all_hs[i]
            off.extend((i, float(lats[j]), float(xs[j]), float(zs[j]))
                       for j in np.flatnonzero(~covered[i]))
        else:
            xs = P[i, 0] + nx[i] * lats
            zs = P[i, 1] + nz[i] * lats
            hs = np.array([fld.bilinear(float(x), float(z))
                           for x, z in zip(xs, zs)], dtype=np.float64)
            for x, z, lat in zip(xs, zs, lats):
                if not fld.contains(float(x), float(z)):
                    off.append((i, float(lat), float(x), float(z)))
        if wet_at is not None:
            wet_at.extend((float(x), float(z), i) for x, z, h in zip(xs, zs, hs)
                          if h < routemod.WATER_LEVEL)
        lo[i] = hs.min()
        hi[i] = hs.max()
    return lo, hi, off
