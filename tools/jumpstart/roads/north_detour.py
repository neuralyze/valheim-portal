"""Bounded post-junction recovery for a dry leg beside frozen ground."""
from __future__ import annotations

from itertools import chain, islice, product

import numpy as np

import field
import route
from crossing_contract import footprint_offsets, transverse_window
from profile_refit import accept_native_profile, refit_native_profile, require_native_profile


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


def _contour_passes(net, fld, corr, start, end, width, grade, datum, witness):
    """Search a local height band around the failed face, not just single bends."""
    from scipy.ndimage import distance_transform_edt, gaussian_filter1d, maximum_filter, minimum_filter

    src, dst = corr.cell_of(*start), corr.cell_of(*end)
    if src == dst:
        return
    step = corr.cell_m
    pad = int(np.ceil(128 / step))
    i, j = np.maximum(0, np.minimum(src, dst) - pad)
    u, v = np.minimum(corr.m, np.maximum(src, dst) + pad + 1)
    box = np.s_[i:u, j:v]
    h = corr.Hmin[box]
    ii, jj = np.ogrid[i:u, j:v]
    x, z = corr.cell_world(ii, jj)
    length = np.hypot(x - start[0], z - start[1])
    face = np.hypot(x - witness[0], z - witness[1])
    blocked = corr.forbid[box] | corr.water[box] | corr.wet[box] | corr.water_forbidden[box]
    if blocked[src[0]-i, src[1]-j] or blocked[dst[0]-i, dst[1]-j]:
        return

    def edge_cost(_key, _direction, _a, b, distance):
        r, c = b
        if i <= r < u and j <= c < v and allowed[r-i, c-j]:
            return distance * cost[r-i, c-j]
        return None

    sign = np.sign(h[dst[0]-i, dst[1]-j] - datum)
    radius = min(20., np.linalg.norm(np.subtract(start, witness)) - step * 2,
                 np.linalg.norm(np.subtract(end, witness)) - step * 2)
    clearance = distance_transform_edt(~blocked) * step if blocked.any() else None
    seen = set()
    # A clear centreline can still leave the batter against immutable ground.
    # Offer a full road-and-shoulder span plus two cells for the turn. Keep
    # the original narrow routes first; only the writer decides safety.
    setback = width + 2 * (route.SHOULDER_M + step)
    margins = (False, True) if clearance is not None else (False,)
    if clearance is not None:
        # Ease out of tight endpoints without losing the wider interior pass.
        # Only the extra setback tapers; blocked cells remain forbidden.
        margin = np.full(h.shape, setback)
        for (r, c), point in ((src, start), (dst, end)):
            gap = clearance[r-i, c-j]
            if gap < setback:
                reach = np.hypot(x - point[0], z - point[1])
                np.minimum(margin, gap + .5 * reach, out=margin)
    bands = ((.05 * sign, width / 2), (0., width), (-.05 * sign, width / 2))
    for wide, (slope, half) in product(margins, bands):
        size = 2 * int(np.ceil(half / step)) + 1
        target = datum + slope * length
        excess = np.maximum(maximum_filter(h, size) - target, target - minimum_filter(h, size))
        cost = 1. + .07 * (h - target)**2 + 3. * np.maximum(excess - 5., 0.)**2
        if clearance is not None:
            cost += 10. * np.maximum(0., width / 2 + step - clearance)
        allowed = ~blocked & (face >= radius) & np.isfinite(cost)
        if wide:
            allowed &= clearance >= margin
        path = corr._astar(src, dst, edge_cost=edge_cost)
        if not path or tuple(path) in seen:
            continue
        seen.add(tuple(path))
        smooth = gaussian_filter1d(np.asarray(path, dtype=float), 2. / step, axis=0)
        smooth[0], smooth[-1] = start, end
        stations, _ = route.resample(smooth.tolist(), net.STATION_M)
        if not net._bank_path_allowed(corr, stations, None):
            continue
        lo, hi, unread = transverse_window(fld, stations, width)
        if not unread and _grade_gap(np.asarray(stations)[None], lo[None], hi[None], grade, datum)[0] <= 1e-9:
            yield stations


def _detours(net, fld, corr, start, end, width, grade, datum, witness):
    yield from _contour_passes(net, fld, corr, start, end, width, grade, datum, witness)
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


def _local_detours(net, fld, corr, nodes, width, grade, datum, witness):
    """Keep the existing run and turn only the part near the refused face."""
    points = np.asarray(nodes, dtype=np.float64)
    arc = np.r_[0., np.linalg.norm(np.diff(points, axis=0), axis=1).cumsum()]
    delta = points - witness
    distance = np.linalg.norm(delta, axis=1)
    closest = distance.argmin()

    def admissible(proposal):
        stations, _ = route.resample(proposal.tolist(), net.STATION_M)
        if not net._bank_path_allowed(corr, stations, None):
            return
        lo, hi, unread = transverse_window(fld, stations, width)
        if not unread and _grade_gap(np.asarray(stations)[None], lo[None], hi[None], grade, datum)[0] <= 1e-9:
            yield stations

    # Shift away from a single bad rim cell before trying broad bends.
    span = min(20., arc[closest], arc[-1] - arc[closest])
    if span > 0 and distance[closest] > 0:
        direction = delta[closest] / distance[closest]
        weight = np.cos(np.minimum(1., abs(arc - arc[closest]) / span) * np.pi / 2)**2
        weight[[0, -1]] = 0.
        for shift in (1., 2., .5):
            yield from admissible(points + shift * weight[:, None] * direction)
    nearby = arc[closest] + np.array([-6., -2., 0., 2., 6.])
    centres = np.unique(arc[np.abs(arc[:, None] - nearby).argmin(axis=0)])
    tangent = np.vstack((points[1] - points[0], points[2:] - points[:-2],
                         points[-1] - points[-2]))
    length = np.linalg.norm(tangent, axis=1)
    if not length.all():
        return
    normal = tangent[:, [1, 0]] * [1., -1.] / length[:, None]
    for shift, span, centre in product((-3., 3., -5., 5., -8., 8., -12., 12.),
                                       (24., 42., 64.), centres):
        weight = .5 * (1. + np.cos(np.pi * np.minimum(abs(arc - centre) / span, 1.)))
        weight[[0, -1]] = 0.
        yield from admissible(points + (shift * weight[:, None]) * normal)


def frozen_joints(roads):
    """Bind accepted profiles without taking ownership of their road records."""
    joints = {}
    for road in roads:
        model = require_native_profile(road)
        joints[road['id']] = dict(model['inputs'], cand=model['self_lattice'],
            native_basis=model['physical_basis'],
            y0=np.asarray(road['profile_y'], dtype=np.float64), pinned=True,
            ladder=[model['inputs']['rung']])
    return joints


def _dock_turns(net, corr, incoming, target, sea, width, grade, level):
    """Try the direct bench first, then approach along the local shore normal."""
    yield from _seaward_turns(net, corr, incoming, target, sea, width, grade, level)
    from scipy.ndimage import gaussian_filter

    start = np.asarray(incoming['nodes'][-1])
    end = np.asarray(target)
    datum = incoming['profile_y'][-1]
    bench = net.BANK_LEVEL_M
    run = abs(datum-level)/grade + 2*bench
    if np.linalg.norm(end-start) >= run:
        return
    i, j = corr.cell_of(*target)
    radius = 13
    if min(i, j, corr.m-1-i, corr.m-1-j) < radius:
        return
    patch = corr.Hmin[i-radius:i+radius+1, j-radius:j+radius+1]
    dz, dx = np.gradient(gaussian_filter(patch, 3.))
    inland = np.array([dx[radius, radius], dz[radius, radius]])
    norm = np.linalg.norm(inland)
    if norm < 1e-6:
        return
    inland /= norm
    corr.forbid_all_water = True
    angles = np.deg2rad(np.arange(-180, 180, 15))
    directions = np.column_stack((np.cos(angles), np.sin(angles)))
    controls = start + np.repeat(directions, 4, axis=0) * np.tile(
        [16., 25., 33., 42.], len(directions))[:, None]
    t = np.linspace(0., 1., 81)[None, :, None]
    offsets = footprint_offsets(width)
    offers = []
    for reach in (14., 28., 42.):
        curves = ((1-t)**3*start + 3*t*(1-t)**2*controls[:, None, :]
                  + 3*t*t*(1-t)*(end+reach*inland) + t**3*end)
        legs = np.linalg.norm(np.diff(curves, axis=1), axis=2)
        lengths = legs.sum(axis=1)
        valid = (lengths >= run) & (legs.min(axis=1) > .15)
        if not valid.any():
            continue
        curves = curves[valid]
        arc = np.insert(np.cumsum(legs[valid], axis=1), 0, 0., axis=1)
        lo, hi, inside = _rough_footprint(corr.fld, curves, offsets)
        # Reserve both flat terminals before spending any run on grade.
        reach_a = grade*np.maximum(0., arc-bench)
        reach_b = grade*np.maximum(0., arc[:, -1:] - arc-bench)
        floor = np.maximum(datum-reach_a, level-reach_b)
        ceiling = np.minimum(datum+reach_a, level+reach_b)
        gap = np.maximum(floor-(lo+route.CUT_FILL_MAX), hi-route.CUT_FILL_MAX-ceiling)
        for k in np.flatnonzero(inside & (gap.max(axis=1) <= 0.)):
            offers.append((arc[k, -1], curves[k]))
    for _, curve in sorted(offers, key=lambda item: item[0]):
        path = list(map(tuple, curve))
        if net._bank_path_allowed(corr, path, None):
            yield path


def _seaward_turns(net, corr, incoming, target, sea, width, grade, level):
    """Leave across the incoming road, earn the descent, then face the berth."""
    from scipy.ndimage import distance_transform_edt

    start = np.asarray(incoming['nodes'][-1])
    axis = start - incoming['nodes'][max(0, len(incoming['nodes']) - 5)]
    direction = np.subtract(target, start)
    outward = np.subtract(sea, target)
    if not all(np.any(v) for v in (axis, direction, outward)):
        return
    outward = outward / np.linalg.norm(outward)
    bench = [tuple(target - outward * q) for q in
             np.arange(net.BANK_LEVEL_M + net.STATION_M, 0, -corr.cell_m)]
    bench.append(tuple(target))
    corr.forbid_all_water = True
    if not net._bank_path_allowed(corr, bench, None):
        return
    gap = distance_transform_edt(~(corr.forbid | corr.water | corr.wet | corr.water_forbidden)) * corr.cell_m
    corr.guidance = np.maximum(0., width + corr.cell_m - gap) * 10.
    i, j = np.where(gap >= width)
    coords = np.column_stack(corr.cell_world(i, j))
    inbound = np.linalg.norm(coords - start, axis=1)
    outbound = np.linalg.norm(coords - target, axis=1)
    height = incoming['profile_y'][-1]
    reserve = 4 * width + corr.cell_m
    run = abs(height - level) / grade + net.BANK_LEVEL_M + reserve
    legal = (inbound + outbound >= run) & (inbound >= reserve) & (outbound >= reserve)
    side = (coords - start) @ np.array([direction[1], -direction[0]])
    score = (abs(corr.Hmin[i, j] - (height + np.sign(level - height) * inbound * grade))
             + .13 * abs(inbound + outbound - run) + .035 * abs(outbound - inbound))
    normal = np.array([-axis[1], axis[0]]) / np.linalg.norm(axis)
    for sign in (1, -1):
        valid = legal & (side * sign > 0)
        if not valid.any():
            continue
        turn = corr.cell_of(*coords[np.argmin(np.where(valid, score, np.inf))])
        last = corr._astar(turn, corr.cell_of(*bench[0]))
        if not last:
            continue
        # Both searches can use the same spur to reach the nominal turn.
        # Join at their first common cell instead of driving out and back.
        onward = {point: k for k, point in enumerate(last)}
        for lateral in (normal, -normal):
            for radius in (width, 2 * width):
                exit_point = start + lateral * radius
                if not net._bank_path_allowed(corr, [start, exit_point], None):
                    continue
                first = corr._astar(corr.cell_of(*exit_point), turn)
                if not first:
                    continue
                meet = next(k for k, point in enumerate(first) if point in onward)
                path = [tuple(start), *first[:meet], *last[onward[first[meet]]:-1], *bench]
                if (len(set(path)) == len(path)
                        and np.linalg.norm(np.diff(path, axis=0), axis=1).sum() >= run - reserve
                        and net._bank_path_allowed(corr, path, None)):
                    yield path


def _shortcuts(net, corr, left, right, grade):
    """Bypass a folded waypoint, keeping enough actual run for the descent."""
    u, v = np.asarray(left['nodes']), np.asarray(right['nodes'])
    minimum = abs(left['profile_y'][0]-right['profile_y'][-1])/grade + net.BANK_LEVEL_M
    options = []
    for k in range(len(u)-2, max(1, len(u)-60), -2):
        for h in range(1, min(len(v)-1, 60), 2):
            gap = np.linalg.norm(u[k]-v[h])
            saved = net.STATION_M*(len(u)-1-k+h)-gap
            if gap > 40 or saved < 8:
                continue
            score = (gap-.5*saved if minimum < .6*(left['length_m']+right['length_m'])
                     else abs(saved-3*left['width_m'])+.2*gap)
            options.append((score, k, h))
    for _, k, h in sorted(options):
        path = route.resample(np.vstack((u[:k+1], v[h:])).tolist(), net.STATION_M)[0]
        path[0], path[-1] = left['nodes'][0], right['nodes'][-1]
        if (np.linalg.norm(np.diff(path, axis=0), axis=1).sum() >= minimum
                and net._bank_path_allowed(corr, path, None)):
            yield path
    # Short legs may have no usable chord after grade and mask checks.
    # Fit a new curve between their fixed ends instead of retaining the fold.
    if max(left['length_m'], right['length_m']) <= 2 * left['width_m']:
        yield from _detours(net, corr.fld, corr, left['nodes'][0], right['nodes'][-1],
                            left['width_m'], grade, left['profile_y'][0], left['nodes'][-1])


def _tangent_shortcuts(net, corr, left, right, grade):
    """Keep the usable climbing run around a fold by joining its two tangents."""
    u, v = np.asarray(left['nodes']), np.asarray(right['nodes'])
    start, end = left['profile_y'][0], right['profile_y'][-1]
    minimum = abs(start-end)/grade + net.BANK_LEVEL_M
    t = np.linspace(0., 1., 33)[:, None]
    offsets = np.linspace(-left['width_m']/2, left['width_m']/2, 7)

    def arc(points):
        return np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]

    def bend(k, h, scale):
        a = u[k]-u[k-1]
        b = v[h]-v[h-1] if h == len(v)-1 else v[h+1]-v[h]
        radius = np.linalg.norm(u[k]-v[h])*scale
        c = u[k]+a*(radius/np.linalg.norm(a))
        d = v[h]-b*(radius/np.linalg.norm(b))
        return (1-t)**3*u[k]+3*t*(1-t)**2*c+3*t*t*(1-t)*d+t**3*v[h]

    s, q = arc(u), arc(v)
    choices = []
    for k in range(max(1, len(u)-120), len(u)-1, 2):
        for h in range(1, min(len(v), 120), 2):
            gap = np.linalg.norm(u[k]-v[h])
            if not 4 <= gap <= 52 or s[-1]-s[k]+q[h]-gap < 6:
                continue
            for scale in (.25, .5, .8, 1.1):
                curve = bend(k, h, scale)
                length = s[k]+arc(curve)[-1]+q[-1]-q[h]
                if not minimum <= length <= s[-1]+q[-1]:
                    continue
                line = np.vstack((u[:k], curve, v[h+1:]))[None]
                lo, hi, inside = _rough_footprint(corr.fld, line, offsets)
                if not inside[0]:
                    continue
                deficit = max(_grade_gap(line, lo, hi, grade, start)[0],
                              _grade_gap(line[:, ::-1], lo[:, ::-1], hi[:, ::-1], grade, end)[0])
                if deficit <= .35:
                    choices.append((length+100*max(0., deficit), k, h, scale))
    for _, k, h, scale in sorted(choices):
        line = np.vstack((u[:k], bend(k, h, scale), v[h+1:]))
        path = route.resample(line.tolist(), net.STATION_M)[0]
        path[0], path[-1] = left['nodes'][0], right['nodes'][-1]
        if net._bank_path_allowed(corr, path, None) and not net._route_crosses_forbid(corr, path, None):
            yield path


def _refit_ends(road, start, end):
    model = require_native_profile(road)
    proposal = refit_native_profile(road, [
        dict(s=0., h=start, slack=0.),
        dict(s=model['inputs']['s'][-1], h=end, slack=0.)])
    if not proposal['feasible']:
        return False
    accept_native_profile(road, proposal)
    return True


def _shortcut_road(net, corr, edge, left, right, obstacles, census, validate, *,
                   inland=False, paths=None):
    grade = route.GRADE[edge['cls']]
    level = left['profile_y'][0]
    corr.forbid_all_water = True

    def fit(t, s, lo, hi, free, ladder, **opts):
        if free[0] or not lo[0] <= level <= hi[0]:
            raise ValueError('shortcut source outside native bounds')
        lo, hi, held = lo.copy(), hi.copy(), opts['held'].copy()
        lo[0] = hi[0] = level
        held[0] = True
        return route.fit_ladder(t, s, lo, hi, free, [grade], **{**opts, 'held': held})

    offers = islice(_shortcuts(net, corr, left, right, grade) if paths is None else paths, 48)
    if inland:
        offers = chain(islice(_tangent_shortcuts(net, corr, left, right, grade), 48), offers)
    for path in offers:
        try:
            joint = {}
            road = net._build_with_chord_clearance(
                corr.fld, edge, corr, obstacles, census=census, joint=joint,
                _profile_fit=fit, _route_search=lambda grid, start, end: path)
            if (road['crossings'] or any(road['is_bridge'])
                    or not np.array_equal(road['nodes'][0], left['nodes'][0])
                    or not np.array_equal(road['nodes'][-1], right['nodes'][-1])
                    or not _refit_ends(road, level, right['profile_y'][-1])):
                continue
            road['patch'] = corr.fld.id
            if not validate(road):
                continue
            water = net.writer_water(road, corr.fld)
            public = net.water_public(water) | net.judged_public(water)
            if net.final_verdict(public) != 'CLEAR':
                continue
            road['writer_water'] = dict(public, final_verdict='CLEAR')
            if water.get('collar') is False:
                road['connection_collar'] = False
            return road
        except ValueError:
            continue
    return None


def _between_turns(net, corr, incoming, outgoing, width, grade):
    """Rank dry bends with room for the descent and both neighbouring ribbons."""
    from scipy.ndimage import distance_transform_edt
    from scipy.spatial import cKDTree

    start, end = np.asarray(incoming['nodes'][-1]), np.asarray(outgoing['nodes'][0])
    distance = np.linalg.norm(end-start)
    if not 0 < distance <= 96:
        return
    run = abs(incoming['profile_y'][-1]-outgoing['profile_y'][0])/grade + net.BANK_LEVEL_M
    # A straight grade may fit even when it doubles back across the approach.
    run = max(run, distance)
    direction = (end-start)/distance
    normal = np.array([-direction[1], direction[0]])
    prior, following = cKDTree(incoming['nodes']), cKDTree(outgoing['nodes'])
    wet = distance_transform_edt(~(corr.water | corr.wet | corr.water_forbidden))*corr.cell_m
    corr.forbid_all_water = True
    t = np.linspace(0., 1., 81)[:, None]
    radii = np.arange(12., 53., 8.)
    offers = []
    for sign in (1, -1):
        angles = np.deg2rad(np.arange(0, 131, 10))[:, None]
        vectors = -np.cos(angles)*direction + sign*np.sin(angles)*normal
        controls = end + (vectors[:, None, :]*radii[None, :, None]).reshape(-1, 2)
        tail = 3*t*t*(1-t)*controls[:, None, :] + t**3*end
        for angle in np.deg2rad(np.arange(-20, 101, 10)):
            axis = np.cos(angle)*direction + sign*np.sin(angle)*normal
            for radius in radii:
                paths = (1-t)**3*start + 3*t*(1-t)**2*(start+radius*axis) + tail
                legs = np.linalg.norm(np.diff(paths, axis=1), axis=2)
                for k in np.flatnonzero((legs.sum(axis=1) >= run) & (legs.min(axis=1) > .15)):
                    path = paths[k]
                    arc = np.r_[0., legs[k].cumsum()]
                    back = prior.query(path)[0]
                    ahead = following.query(path[arc < arc[-1]-1.5*width])[0]
                    if min(back[arc > 1.5*width].min(initial=np.inf), ahead.min(initial=np.inf)) < width-.5:
                        continue
                    cells = (path-[corr.x0, corr.z0])/corr.cell_m
                    if cells.min() < 0 or cells.max() >= corr.m:
                        continue
                    j, i = cells.astype(np.intp).T
                    gap = wet[i, j]
                    clearance = back[arc > 2*width+net.STATION_M].min(initial=np.inf)
                    score = (abs(arc[-1]-round(run+width+net.STATION_M))
                             + 4*max(0., 2*width-1-clearance)
                             + 8*max(0., 2*width+1-gap.min())
                             + np.maximum(0., 2*width+4-gap).mean())
                    offers.append((score, radius*axis, controls[k]))
    for _, offset, control in sorted(offers, key=lambda item: item[0]):
        path = ((1-t)**3*start + 3*t*(1-t)**2*(start+offset)
                + 3*t*t*(1-t)*control + t**3*end).tolist()
        if net._bank_path_allowed(corr, path, None):
            yield path


def _departure_arcs(net, corr, incoming, failed):
    """Turn clear of the incoming lane while keeping the surveyed dock run."""
    points = np.asarray(failed['nodes'], dtype=float)
    start = points[0]
    width = failed['width_m']
    for point in reversed(incoming['nodes']):
        axis = np.subtract(point, start)
        distance = np.linalg.norm(axis)
        if distance >= width:
            axis /= distance
            break
    else:
        return
    normal = np.array([-axis[1], axis[0]])
    t = np.linspace(0., 1., 33)[:, None]
    for k in range(15, min(48, len(points)-1), 3):
        end = points[k]
        tangent = points[k+1]-end
        length = np.linalg.norm(tangent)
        if not length:
            continue
        radius = np.linalg.norm(end-start)*.55
        control = end-tangent*(radius/length)
        for angle in np.deg2rad((45, 75, 105, 135, -45, -75, -105, -135)):
            first = start+radius*(np.cos(angle)*axis+np.sin(angle)*normal)
            curve = (1-t)**3*start+3*t*(1-t)**2*first+3*t*t*(1-t)*control+t**3*end
            path = np.vstack((curve, points[k+1:])).tolist()
            if net._bank_path_allowed(corr, path, None):
                yield path


def recover(net, fld, corr, edge, obstacles, census, pads, fixed, incoming, failed, witness, check,
            *, dock=None, outgoing=None, folded_dock=False):
    """Return a fully joint- and writer-judged replacement, or retain refusal."""
    if any(failed['is_bridge']) or failed.get('arrival_contracts'):
        return None
    if any(not ((dock and a['node'] == edge['b']) or
                ((dock or outgoing) and a['node'] == edge['a']
                 and a['level_y'] == incoming['profile_y'][-1]))
           for a in failed.get('abutments', ())):
        return None
    if type(fld) is not field.Field or incoming['nodes'][-1] != failed['nodes'][0]:
        return None
    datum = incoming['profile_y'][-1]
    grade = route.GRADE[edge['cls']]
    width = failed['width_m']
    if not dock and not 0 < np.linalg.norm(np.subtract(failed['nodes'][-1], failed['nodes'][0])) <= 96:
        return None

    def fit(t, s, lo, hi, free, ladder, **opts):
        if free[0] or not lo[0] <= datum <= hi[0]:
            raise ValueError('predecessor height is outside the candidate bounds')
        lo, hi = lo.copy(), hi.copy()
        lo[0] = hi[0] = datum
        held = opts['held'].copy()
        held[0] = True
        return route.fit_ladder(t, s, lo, hi, free, [grade], **{**opts, 'held': held})

    if outgoing is not None:
        if (outgoing['is_bridge'][0] or failed['nodes'][-1] != outgoing['nodes'][0]
                or outgoing['from'] != edge['b']):
            return None
        fixed = [*fixed, outgoing]

    # The native solver validates pinned profiles but does not republish
    # those records. Only the new candidate can change during the trial.
    try:
        held_joints = frozen_joints(fixed)
    except ValueError:
        return None
    nodes = failed['nodes']
    if outgoing is not None:
        offers = islice(_between_turns(net, corr, incoming, outgoing, width, grade), 96)
    elif dock and folded_dock:
        offers = _departure_arcs(net, corr, incoming, failed)
    elif dock:
        offers = _dock_turns(net, corr, incoming, dock['xz'], dock['sea_xz'], width, grade,
                             net.specmod.NODES[edge['b']]['level_y'])
    else:
        whole = _detours(net, fld, corr, nodes[0], nodes[-1], width, grade, datum, witness)
        local = _local_detours(net, fld, corr, nodes, width, grade, datum, witness)
        # Reserve room for all three additional wide contour offers.
        offers = chain(islice(whole, 35), islice(local, 27))
    for points in offers:
        try:
            joint = {}
            if dock or outgoing is not None:
                def align(grid, start, end):
                    if (np.linalg.norm(np.subtract(start, points[0])) > grid.cell_m
                            or np.linalg.norm(np.subtract(end, points[-1])) > grid.cell_m
                            or net._route_crosses_forbid(grid, points, None)):
                        raise ValueError('dock turn lost its endpoints or clearance')
                    return points
                candidate = net._build_with_chord_clearance(
                    fld, edge, corr, obstacles, census=census, joint=joint, _route_search=align,
                    _profile_fit=fit if outgoing is not None else None)
                target = outgoing['nodes'][0] if outgoing is not None else dock['xz']
                if (not np.array_equal(candidate['nodes'][-1], target)
                        or not np.array_equal(candidate['nodes'][0], incoming['nodes'][-1])):
                    continue
            else:
                candidate = net.build_segment(fld, edge, corr, obstacles, land_only=True, fixed_pts=points,
                                              census=census, joint=joint, _profile_fit=fit)
                if not np.array_equal(candidate['nodes'], points):
                    continue
            if candidate['crossings'] or any(candidate['is_bridge']):
                continue
            candidate['patch'] = fld.id
            if outgoing is not None:
                if not _refit_ends(candidate, datum, outgoing['profile_y'][0]):
                    continue
                joint = dict(frozen_joints([candidate])[candidate['id']], pinned=False)
            if not check(candidate):
                continue
            joint['ladder'] = [g for g in joint['ladder'] if g <= grade]
            if not joint['ladder'] or joint['rung'] not in joint['ladder']:
                continue
            result = net.apply_junction_datums([*fixed, candidate], {**held_joints, candidate['id']: joint}, pads)
            if result['refused']:
                continue
            if outgoing is not None and (
                    abs(candidate['profile_y'][0] - datum) > 1e-6
                    or abs(candidate['profile_y'][-1] - outgoing['profile_y'][0]) > 1e-6):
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
