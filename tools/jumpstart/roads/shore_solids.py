"""Check a generated dock's actual collider parts against its measured boat."""
from __future__ import annotations

import math

from accept.instruments import rotate
from accept.sections import harbours


def _piece_barriers(piece, geometry):
    parts = geometry.get(piece.prefab)
    if not parts:
        return [], "no_geometry"
    half_yaw = math.radians(piece.yaw) / 2.0
    quaternion = (0.0, math.sin(half_yaw), 0.0, math.cos(half_yaw))
    return harbours.barriers_for_placement(
        piece.prefab, (piece.x, piece.y, piece.z), quaternion, parts, rotate, {})


def boat_clearance(pieces, boat, *, hulls=None, geometry=None):
    """Conservative full-hull clearance at the exact emitted berth pose.

    Callers may share the operation's measured hull/geometry dictionaries. No
    process-global snapshot survives a new generation/build operation. Mesh
    bounds can prove separation, never prove an intersecting bound is clear.
    Ground depth, sea connectivity and structural support remain separate gates.
    """
    hulls = harbours.hull_table() if hulls is None else hulls
    geometry = harbours._corpus()[0] if geometry is None else geometry
    vessel = boat['prefab']
    hull = hulls.get(vessel)
    if (hull is None or not hull.separating_axes or hull.air_m is None
            or not math.isfinite(hull.air_m) or hull.air_m < 0):
        return dict(ok=False, blocked=[], missing_geometry=[vessel],
                    reason='complete measured hull and air draft required')
    height = float(boat['y'])
    band = (height - hull.draught_m, height + hull.air_m)
    pose = (float(boat['x']), float(boat['z']), float(boat['yaw']))
    blocked, missing = [], set()
    for index, piece in enumerate(pieces):
        barriers, source_pose = _piece_barriers(piece, geometry)
        if not barriers:
            missing.add(piece.prefab)
            continue
        for barrier in barriers:
            # The shared ledger helper forgives 1cm vertical overlap. Native
            # emitted coordinates do not: any positive overlap must reach SAT.
            overlap = min(barrier.y_hi, band[1]) - max(barrier.y_lo, band[0])
            if (overlap > 0.0 and harbours.swept_hull_near_polygon(
                    hull, pose, pose, barrier.poly)):
                blocked.append(dict(piece=index, prefab=piece.prefab,
                    role=piece.role, part=barrier.part,
                    tight=barrier.tight, collider_pose=source_pose,
                    y_lo=barrier.y_lo, y_hi=barrier.y_hi))
    return dict(ok=not blocked and not missing, blocked=blocked,
                missing_geometry=sorted(missing), vertical_band=list(band),
                boat_pose=list(pose), vessel=vessel)


def voyage_contact(sites, boat, *, hulls=None, geometry=None):
    """Return the first continuous hull-solid contact for a motion span."""
    hulls = harbours.hull_table() if hulls is None else hulls
    geometry = harbours._corpus()[0] if geometry is None else geometry
    hull = hulls.get(boat["prefab"])
    if (hull is None or not hull.separating_axes or hull.air_m is None
            or not math.isfinite(hull.air_m) or hull.air_m < 0):
        raise ValueError(f"{boat['prefab']}: complete measured hull and air draft required")
    keel, air = boat["y"] - hull.draught_m, boat["y"] + hull.air_m
    radius = hull.radius_m
    structures = []
    for site, pieces in sites:
        parts = []
        for piece in pieces:
            barriers, _ = _piece_barriers(piece, geometry)
            if not barriers:
                raise ValueError(f"{site}: missing voyage collider geometry for {piece.prefab}")
            for barrier in barriers:
                if min(barrier.y_hi, air) <= max(barrier.y_lo, keel):
                    continue
                xs, zs = zip(*barrier.poly)
                parts.append((min(xs)-radius, min(zs)-radius, max(xs)+radius, max(zs)+radius, barrier))
        if parts:
            xs1, zs1, xs2, zs2, _ = zip(*parts)
            structures.append((site, (min(xs1), min(zs1), max(xs2), max(zs2)), parts))

    def first_contact(a, b):
        x0, x1, z0, z1 = min(a[0], b[0]), max(a[0], b[0]), min(a[1], b[1]), max(a[1], b[1])
        for site, (left, bottom, right, top), parts in structures:
            if x0 > right or x1 < left or z0 > top or z1 < bottom:
                continue
            for left, bottom, right, top, barrier in parts:
                if x0 > right or x1 < left or z0 > top or z1 < bottom:
                    continue
                if harbours.swept_hull_near_polygon(hull, a, b, barrier.poly):
                    return f"{site} {barrier.prefab} {barrier.part}"
        return None

    return first_contact
