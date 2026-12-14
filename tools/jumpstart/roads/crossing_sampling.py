"""Exact native Heightmap sampling for crossing geometry."""
from __future__ import annotations

from collections import OrderedDict, deque
from itertools import chain
import math
import sys

import numpy as np
from crossing_route_catalog import native_frame_binding

# Crossing lookups use uncentred bins for dispatch only, not game zones.
TILE_PITCH_M = 64.0


_QUERY_CHUNK = 8192
_MAX_VERIFIED_TILES = 128
_TILE_SIZE = int(TILE_PITCH_M)
_LOCAL_Z, _LOCAL_X = np.indices((_TILE_SIZE, _TILE_SIZE), dtype=np.float64)
_LOCAL_X = _LOCAL_X.ravel()
_LOCAL_Z = _LOCAL_Z.ravel()


def _raise_vertex(tiles, x, z, error_type):
    """Replay only a refused vertex to retain scalar diagnostics and precedence."""
    x, z = int(x), int(z)
    values = [f.at(x, z)
              for f, x0, x1, z0, z1 in
              tiles.get((math.floor(x/TILE_PITCH_M), math.floor(z/TILE_PITCH_M)), ())
              if x0-1e-6 <= x <= x1+1e-6 and z0-1e-6 <= z <= z1+1e-6]
    if not values or not all(math.isfinite(v) for v in values):
        raise error_type(f"unread rendered Heightmap vertex ({x}, {z})")
    if max(values)-min(values) > 1e-4:
        raise error_type(f"overlapping Heightmaps disagree at ({x}, {z}): {values}")
    raise error_type(f"rendered Heightmap changed during sampling at ({x}, {z})")


def _vertices(tiles, xs, zs, error_type):
    """Read each covering source, grouping work by tile rather than query."""
    count = xs.size
    first = np.empty(count, dtype=np.float64)
    low = np.full(count, np.inf)
    high = np.full(count, -np.inf)
    seen = np.zeros(count, dtype=bool)
    bad = np.zeros(count, dtype=bool)
    # Keep both float64 tile coordinates exactly, without the structured-row
    # sort used by unique(axis=0). Complex ordering is the same lexicographic
    # (x, z) ordering; assigning components avoids arithmetic on coordinates.
    keys = np.empty(count, dtype=np.complex128)
    keys.real = np.floor(xs/TILE_PITCH_M)
    keys.imag = np.floor(zs/TILE_PITCH_M)
    tile_keys, inverse = np.unique(keys, return_inverse=True)
    for group, tile in enumerate(tile_keys):
        positions = np.flatnonzero(inverse == group)
        vx, vz = xs[positions], zs[positions]
        for f, x0, x1, z0, z1 in tiles.get((int(tile.real), int(tile.imag)), ()):
            covered = ((x0-1e-6 <= vx) & (vx <= x1+1e-6)
                       & (z0-1e-6 <= vz) & (vz <= z1+1e-6))
            selected = positions[covered]
            if not selected.size:
                continue
            # np.rint, like Python round in Field.index, uses ties-to-even.
            # Do not assume exactly unit step or exactly integral origins.
            cols = np.rint((xs[selected]-f.x0)/f.step)
            rows = np.rint((zs[selected]-f.z0)/f.step)
            valid = ((rows >= 0) & (rows < f.n)
                     & (cols >= 0) & (cols < f.n))
            bad[selected[~valid]] = True
            selected = selected[valid]
            values = np.asarray(f.h[rows[valid].astype(np.intp),
                                      cols[valid].astype(np.intp)], dtype=np.float64)
            fresh = ~seen[selected]
            first[selected[fresh]] = values[fresh]
            seen[selected] = True
            bad[selected] |= ~np.isfinite(values)
            low[selected] = np.minimum(low[selected], values)
            high[selected] = np.maximum(high[selected], values)
    spread = np.zeros(count, dtype=np.float64)
    np.subtract(high, low, out=spread, where=np.isfinite(high) & np.isfinite(low))
    bad |= ~seen | (spread > 1e-4)
    refused = np.flatnonzero(bad)
    if refused.size:
        index = refused[0]
        _raise_vertex(tiles, xs[index], zs[index], error_type)
    return first


class VerifiedVertices:
    """Bounded reuse of fully read tiles from an immutable measurement."""

    def __init__(self):
        self._policy = self._tiles = None
        self._values = OrderedDict()

    def bind(self, tiles):
        policy = (_vertices, _vertices.__code__, _raise_vertex, _raise_vertex.__code__)
        if policy != self._policy or tiles is not self._tiles:
            self._values.clear()
            self._policy, self._tiles = policy, tiles
        return self._values


def _verified_vertices(tiles, xs, zs, error_type, cache):
    # The query order determines which coverage error is reported. A tile
    # with any missing or disagreeing vertices uses the original batch reader.
    tx, tz = np.floor(xs / TILE_PITCH_M), np.floor(zs / TILE_PITCH_M)
    if (tx.min() < -2**31 or tx.max() >= 2**31
            or tz.min() < -2**31 or tz.max() >= 2**31):
        return _vertices(tiles, xs, zs, error_type)
    # Signed x in the upper bits; biased z below it, preserving tile order.
    keys = (tx.astype(np.int64) << 32) | (tz.astype(np.int64) + 2**31)
    # Group once instead of rescanning all query indices for each tile.
    order = keys.argsort(kind="stable")
    sorted_keys = keys[order]
    cuts = np.flatnonzero(sorted_keys[1:] != sorted_keys[:-1]) + 1
    bindings = {}
    result = np.empty(xs.size, dtype=np.float64)
    start = 0
    for end in chain(cuts, (order.size,)):
        packed = int(sorted_keys[start])
        key = packed >> 32, (packed & 0xffffffff) - 2**31
        x0, z0 = key[0] * _TILE_SIZE, key[1] * _TILE_SIZE
        # Recheck mutable frame references each query, but bind a shared
        # covering frame set only once within this query.
        frames = tuple(entry[0] for entry in tiles.get(key, ()))
        identity = tuple(map(id, frames))
        if identity not in bindings:
            bindings[identity] = native_frame_binding(frames)
        binding = bindings[identity]
        if binding is None:
            return _vertices(tiles, xs, zs, error_type)
        stored = cache.get(key)
        if stored is not None and stored[0] == binding:
            values = stored[1]
            cache.move_to_end(key)
        else:
            try:
                values = _vertices(tiles, x0 + _LOCAL_X, z0 + _LOCAL_Z, error_type)
            except error_type:
                values = None
            cache[key] = binding, values
            cache.move_to_end(key)
            if len(cache) > _MAX_VERIFIED_TILES:
                cache.popitem(last=False)
        if values is None:
            return _vertices(tiles, xs, zs, error_type)
        positions = order[start:end]
        start = end
        cols = (xs[positions] - x0).astype(np.intp)
        rows = (zs[positions] - z0).astype(np.intp)
        result[positions] = values[rows * _TILE_SIZE + cols]
    return result


def generated_many(fields, tiles, xs, zs, error_type, *, vertices=None, numpy_sum=False):
    """Match PhysicalFields.generated on broadcast coordinates, in C order.

    ``fields`` must be its sorted tuple of exact native Field instances and
    ``tiles`` its immutable-frame index (including every overlapping source).
    Reuse is optional and restricted to bytes-backed native frames. The
    caller retains scalar dispatch for subclasses with custom ``at`` behavior.
    ``numpy_sum`` matches the scalar sum of NumPy-coordinate terms used by
    approach profiles instead of the compensated sum of Python floats.
    """
    xs, zs = np.broadcast_arrays(np.asarray(xs, dtype=np.float64),
                                 np.asarray(zs, dtype=np.float64))
    result = np.empty(xs.shape, dtype=np.float64)
    cache = vertices.bind(tiles) if vertices is not None and xs.size else None
    for start in range(0, xs.size, _QUERY_CHUNK):
        stop = min(start+_QUERY_CHUNK, xs.size)
        x, z = xs.flat[start:stop], zs.flat[start:stop]
        nonfinite = np.flatnonzero(~np.isfinite(x) | ~np.isfinite(z))
        # Scalar floor errors must not jump ahead of an earlier missing corner.
        end = int(nonfinite[0]) if nonfinite.size else x.size
        bx, bz = np.floor(x[:end]), np.floor(z[:end])
        tx, tz = x[:end]-bx, z[:end]-bz
        weights = np.column_stack(((1-tx)*(1-tz), tx*(1-tz),
                                   (1-tx)*tz, tx*tz))
        cx = bx[:, None] + np.array((0, 1, 0, 1))
        cz = bz[:, None] + np.array((0, 0, 1, 1))
        active = weights != 0
        heights = np.zeros(weights.shape, dtype=np.float64)
        if np.any(active):
            qx, qz = cx[active], cz[active]
            heights[active] = (_vertices(tiles, qx, qz, error_type) if cache is None
                               else _verified_vertices(tiles, qx, qz, error_type, cache))
        total = np.zeros(end, dtype=np.float64)
        # CPython 3.12+ sum(float...) compensates rounding error. Preserve it:
        # a one-ulp difference can change whether a footprint touches water.
        if not numpy_sum and sys.version_info >= (3, 12):
            correction = np.zeros(end, dtype=np.float64)
            with np.errstate(over="ignore", invalid="ignore"):
                for corner in range(4):
                    term = weights[:, corner]*heights[:, corner]
                    updated = total+term
                    correction += np.where(
                        np.abs(total) >= np.abs(term),
                        (total-updated)+term, (term-updated)+total)
                    total = updated
                corrected = (correction != 0) & np.isfinite(correction)
                total[corrected] += correction[corrected]
        else:
            for corner in range(4):
                total += weights[:, corner]*heights[:, corner]
        result.flat[start:start+end] = total
        if nonfinite.size:
            math.floor(float(x[end]))
            math.floor(float(z[end]))
    return result


class _SweepPrefixes:
    """Recent exact probe rows within one bank's native transverse sweeps.

    The caller has exclusive use of the coordinates and outputs: the native
    sweep creates the matrices and only reduces the sampled values. Errors are
    never cached. Revalidate only frames that can cover the saved probes.
    """

    def __init__(self):
        self._policy = None
        self._recent = deque(maxlen=4)

    def sample(self, tiles, native, xs, zs):
        policy = (id(tiles), TILE_PITCH_M, _QUERY_CHUNK, generated_many,
                  generated_many.__code__, _verified_vertices,
                  _verified_vertices.__code__, _vertices, _vertices.__code__,
                  _raise_vertex, _raise_vertex.__code__, VerifiedVertices.bind,
                  VerifiedVertices.bind.__code__)
        if policy != self._policy:
            self._recent.clear()
            self._policy = policy
        if not xs.size or xs.size * 25 > 512 * 1024:
            return native(xs, zs)

        # Compare whole rows as bits: a similar centre or tangent can still
        # move the last shoulder probe outside measured ground or into water.
        row_type = np.dtype((np.void, xs.shape[1] * xs.itemsize))
        x, z = xs.view(row_type).ravel(), zs.view(row_type).ravel()
        count = len(x)
        reused = 0
        for old_x, old_z, values, covered, frames, binding in self._recent:
            end = min(len(old_x), count)
            if old_x.dtype != row_type or end <= reused:
                continue
            equal = (x[:end] == old_x[:end]) & (z[:end] == old_z[:end])
            first_difference = int(np.argmin(equal))
            prefix = end if equal[first_difference] else first_difference
            if prefix <= reused or native_frame_binding(frames) != binding:
                continue
            if prefix == count:
                return values[:count], covered[:count]
            reused, cached = prefix, values
        if reused:
            suffix, suffix_covered = native(xs[reused:], zs[reused:])
            values = np.empty(xs.shape, dtype=np.float64)
            values[:reused], values[reused:] = cached[:reused], suffix
            covered = np.empty(xs.shape, dtype=bool)
            covered[:reused], covered[reused:] = True, suffix_covered
        else:
            values, covered = native(xs, zs)
        # The native sampler reads only the integer corners of these probes.
        # Include every overlapping frame in their bounding tiles.
        left = math.floor(math.floor(xs.min()) / TILE_PITCH_M)
        right = math.floor(math.ceil(xs.max()) / TILE_PITCH_M)
        bottom = math.floor(math.floor(zs.min()) / TILE_PITCH_M)
        top = math.floor(math.ceil(zs.max()) / TILE_PITCH_M)
        if (right - left + 1) * (top - bottom + 1) <= 64:
            frames = tuple({id(frame): frame
                            for iz in range(bottom, top + 1) for ix in range(left, right + 1)
                            for frame, *_ in tiles.get((ix, iz), ())}.values())
            binding = native_frame_binding(frames)
            if binding is not None:
                self._recent.appendleft((x, z, values, covered, frames, binding))
        return values, covered
