"""Bounded post-junction recovery for a dry leg beside frozen ground."""
from __future__ import annotations

import copy
from itertools import product

import numpy as np

import field
import route
from crossing_contract import footprint_offsets, transverse_window
from profile_refit import require_native_profile


def _grade_gap(points, low_ground, high_ground, grade, datum):
    lower = np.maximum(high_ground - route.CUT_FILL_MAX, field.WATER_LEVEL + route.ROAD_FREEBOARD_M)
    upper = low_ground + route.CUT_FILL_MAX
    source_gap = np.maximum(lower[:, 0] - datum, datum - upper[:, 0])
    lower[:, 0] = upper[:, 0] = datum
    reach = np.insert(np.cumsum(np.linalg.norm(np.diff(points, axis=1), axis=2), axis=1), 0, 0, axis=1) * grade
    forward = np.maximum.accumulate(lower + reach, axis=1) - reach
    backward = np.maximum.accumulate((lower - reach)[:, ::-1], axis=1)[:, ::-1] + reach
    return np.maximum.reduce((source_gap, (np.maximum(forward, backward) - upper).max(axis=1),
                              field.WATER_LEVEL - low_ground.min(axis=1)))


def _rough_footprint(fld, points, offsets):
    tangents = np.concatenate((points[:, 1:2] - points[:, :1], points[:, 2:] - points[:, :-2],
                               points[:, -1:] - points[:, -2:-1]), axis=1)
    normals = tangents[..., [1, 0]] * [1, -1] / np.maximum(np.linalg.norm(tangents, axis=2)[..., None], 1e-10)
    window = points[:, :, None] + normals[:, :, None] * offsets[None, None, :, None]
    x, z = (window - [fld.x0, fld.z0]).transpose(3, 0, 1, 2) / fld.step
    inside = ((x >= 0) & (z >= 0) & (x < fld.n - 1) & (z < fld.n - 1)).all(axis=(1, 2))
    i = np.clip(np.floor(z).astype(np.intp), 0, fld.n - 2)
    j = np.clip(np.floor(x).astype(np.intp), 0, fld.n - 2)
    x, z = x - j, z - i
    h = fld.h
    y = (h[i, j] * (1-x) * (1-z) + h[i, j+1] * x * (1-z)
         + h[i+1, j] * (1-x) * z + h[i+1, j+1] * x * z)
    return y.min(axis=2), y.max(axis=2), inside


def _detours(net, fld, corr, start, end, width, grade, datum, witness):
    # This portfolio is local, not an infeasibility proof. Rank only, then
    # measure the actual emitted stations against native constraints.
    params = list(product(range(0, 360, 10), range(0, 360, 20), (12, 24, 36, 48, 64), (12, 24, 36, 48, 64)))
    a, b = np.asarray(start), np.asarray(end)
    t = np.linspace(0., 1., 161)[None, :, None]
    offsets = footprint_offsets(width)
    offers = []
    for first in range(0, len(params), 128):
        p = np.asarray(params[first:first+128]); u, v = np.deg2rad(p[:, :2]).T
        c = a + np.column_stack((np.cos(u), np.sin(u))) * p[:, 2, None]
        d = b - np.column_stack((np.cos(v), np.sin(v))) * p[:, 3, None]
        paths = a*(1-t)**3 + c[:, None]*3*(1-t)**2*t + d[:, None]*3*(1-t)*t**2 + b*t**3
        lo, hi, inside = _rough_footprint(fld, paths, offsets)
        gap = _grade_gap(paths, lo, hi, grade, datum)
        separation = np.linalg.norm(paths - witness, axis=2).min(axis=1)
        for i in np.flatnonzero(inside & (gap <= .25)):
            offers.append((float(gap[i]), -float(separation[i]), first + int(i)))
    for _, _, index in sorted(offers):
        u, v, l1, l2 = params[index]
        angles = np.deg2rad([u, v])
        c, d = np.array([a, b]) + np.column_stack((np.cos(angles), np.sin(angles))) * [[l1], [-l2]]
        path = (a*(1-t)**3 + c*3*(1-t)**2*t + d*3*(1-t)*t**2 + b*t**3)[0]
        stations, _ = route.resample(list(map(tuple, path)), net.STATION_M)
        lo, hi, unread = transverse_window(fld, stations, width)
        if unread or _grade_gap(np.asarray(stations)[None], lo[None], hi[None], grade, datum)[0] > 1e-9:
            continue
        # Check the actual emitted chords, not just the original curve.
        if net._bank_path_allowed(corr, stations, None):
            yield stations


def recover(net, fld, corr, edge, obstacles, census, pads, fixed, incoming, failed, witness, check):
    """Return a fully joint- and writer-judged replacement, or retain refusal."""
    if any(failed['is_bridge']) or failed.get('abutments') or failed.get('arrival_contracts'):
        return None
    if type(fld) is not field.Field or incoming['nodes'][-1] != failed['nodes'][0]:
        return None
    datum = incoming['profile_y'][-1]
    grade = route.GRADE[edge['cls']]
    width = failed['width_m']
    if not 0 < np.linalg.norm(np.subtract(failed['nodes'][-1], failed['nodes'][0])) <= 96:
        return None

    def fit(t, s, lo, hi, free, ladder, **opts):
        if free[0] or not lo[0] <= datum <= hi[0]:
            raise ValueError('predecessor height is outside the candidate bounds')
        lo, hi = lo.copy(), hi.copy()
        lo[0] = hi[0] = datum
        held = opts['held'].copy()
        held[0] = True
        return route.fit_ladder(t, s, lo, hi, free, [grade], **{**opts, 'held': held})

    # Trial records are private: the solver cannot change the present plan.
    held_roads = []
    held_joints = {}
    try:
        for road in fixed:
            model = require_native_profile(road)
            y = np.asarray(road['profile_y'], dtype=np.float64)
            held_joints[road['id']] = dict(model['inputs'], cand=model['self_lattice'],
                native_basis=model['physical_basis'], y0=y, lo=y.copy(), hi=y.copy(), held=np.ones(y.shape, dtype=bool),
                ladder=[model['inputs']['rung']])
            held_roads.append(road)
    except ValueError:
        return None
    for ordinal, points in enumerate(_detours(net, fld, corr, failed['nodes'][0], failed['nodes'][-1], width, grade, datum, witness)):
        if ordinal == 32:
            break
        try:
            joint = {}
            candidate = net.build_segment(fld, edge, corr, obstacles, land_only=True, fixed_pts=points,
                                          census=census, joint=joint, _profile_fit=fit)
            if not np.array_equal(candidate['nodes'], points) or candidate['crossings'] or any(candidate['is_bridge']):
                continue
            candidate['patch'] = fld.id
            if not check(candidate):
                continue
            joint['ladder'] = [g for g in joint['ladder'] if g <= grade]
            if not joint['ladder'] or joint['rung'] not in joint['ladder']:
                continue
            trials = copy.deepcopy(held_roads)
            result = net.apply_junction_datums([*trials, candidate], {**held_joints, candidate['id']: joint}, pads)
            if result['refused'] or any(a['profile_y'] != b['profile_y'] for a, b in zip(trials, held_roads, strict=True)):
                continue
            require_native_profile(candidate)
            measured = net.road_requirements.measure_ground_grade(candidate)
            if net.road_requirements.ground_grade_refusal(measured, edge['cls']):
                continue
            if not check(candidate):
                continue
            reading = net.writer_water(candidate, fld)
            public = net.water_public(reading) | net.judged_public(reading)
            if net.final_verdict(public) != 'CLEAR':
                continue
        except ValueError:
            continue
        candidate['writer_water'] = {**public, 'final_verdict': 'CLEAR'}
        candidate.setdefault('junction_datum', {})['verdict'] = 'JOINED'
        if reading.get('collar') is False:
            candidate['connection_collar'] = False
        return candidate
    return None
