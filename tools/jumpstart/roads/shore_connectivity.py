"""Component-complete identity on the measured rendered playable world.

Coarse labels and clipped local labels NEVER certify disconnection. Production
requires the entire playable domain at 1m, requested by shore_scope before any
scan. Local graphs receive slices of these actual rendered component labels.
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage

PATCH_ID = "shore-connectivity-world"


class CompleteLand:
    def __init__(self, field, radius_m):
        self.field = field
        self.radius_m = float(radius_m)
        if (abs(field.step-1.0) > 1e-9
                or any(abs(v-round(v)) > 1e-6 for v in (field.x0, field.z0))
                or not field.contains(-self.radius_m, -self.radius_m)
                or not field.contains(self.radius_m, self.radius_m)):
            raise SystemExit("REFUSING rendered component identity: incomplete playable-domain 1m coverage; rerun the canonical field request")
        # Chunking avoids materializing a whole-world float64 coordinate mesh.
        land = np.empty(field.heights.shape, dtype=bool)
        xs2 = field.world_x(np.arange(field.n)) ** 2
        for first in range(0, field.n, 256):
            last = min(first+256, field.n)
            zs2 = field.world_z(np.arange(first, last)) ** 2
            playable = xs2[None, :] + zs2[:, None] <= self.radius_m ** 2
            heights = field.heights[first:last]
            block = land[first:last]
            np.isfinite(heights, out=block)
            if not np.all(block, where=playable):
                raise SystemExit("REFUSING rendered component identity: unread playable-domain heights")
            np.greater(heights, 30.0, out=block)
            np.logical_and(block, playable, out=block)
        # Conservative 8-connectivity never calls diagonally touching rendered
        # land two islands; actual road/capsule feasibility is measured separately.
        self.labels, count = ndimage.label(land, structure=np.ones((3, 3), dtype=bool))
        del block, land
        # bincount casts labels to native integers; bound that scratch to a
        # row block rather than copying the entire rendered world at once.
        counts = np.zeros(count + 1, dtype=np.int64)
        for first in range(0, field.n, 256):
            counts += np.bincount(self.labels[first:first+256].ravel(), minlength=count + 1)
        self.area_m2 = counts.astype(np.float64)
        self.area_m2[0] = 0.0
        self._objects = None
        self._shorelines = {}

    def bounds(self, label):
        if self._objects is None:
            self._objects = ndimage.find_objects(self.labels)
        return self._objects[int(label)-1]

    def shoreline(self, label):
        label = int(label)
        if label not in self._shorelines:
            sl = self.bounds(label)
            mask = self.labels[sl] == label
            ii, jj = np.nonzero(mask & ~ndimage.binary_erosion(mask,
                structure=np.ones((3, 3), dtype=bool), border_value=0))
            ii += sl[0].start
            jj += sl[1].start
            self._shorelines[label] = np.column_stack(
                (self.field.world_x(jj), self.field.world_z(ii)))
        return self._shorelines[label]

    @classmethod
    def from_fields(cls, fields, receipt):
        from north_itinerary import WORLD_RADIUS_M
        contract = receipt.get("rendered_connectivity") or {}
        if (contract.get("schema_version") != 1
                or contract.get("patch") != PATCH_ID
                or contract.get("radius_m") != WORLD_RADIUS_M
                or contract.get("connectivity") != 8
                or PATCH_ID not in fields):
            raise SystemExit("REFUSING ferry identity: missing complete rendered-world connectivity request; rerun roads/field.py request, never promote cropped/coarse labels")
        import hashlib
        digest = hashlib.sha256(memoryview(fields[PATCH_ID].heights).cast("B")).hexdigest()
        if digest != contract.get("height_sha256"):
            raise SystemExit("REFUSING ferry identity: rendered world differs from the world that nominated the shore request")
        return cls(fields[PATCH_ID], WORLD_RADIUS_M)

    def at(self, x, z):
        if x*x + z*z > self.radius_m*self.radius_m:
            return 0
        return int(self.labels[self.field.index(x, z)])

    def labels_for(self, field):
        if abs(field.step-1.0) > 1e-9:
            raise SystemExit("REFUSING component projection onto a non-1m field")
        dx, dz = field.x0-self.field.x0, field.z0-self.field.z0
        if abs(dx-round(dx)) > 1e-6 or abs(dz-round(dz)) > 1e-6:
            raise SystemExit("REFUSING component projection: different Heightmap lattice")
        dx, dz = int(round(dx)), int(round(dz))
        out = np.zeros((field.n, field.n), dtype=self.labels.dtype)
        i0, j0 = max(0, -dz), max(0, -dx)
        i1, j1 = min(field.n, self.field.n-dz), min(field.n, self.field.n-dx)
        if i0 < i1 and j0 < j1:
            out[i0:i1, j0:j1] = self.labels[dz+i0:dz+i1, dx+j0:dx+j1]
        # Samples outside the complete square are necessarily outside the
        # playable disc, not unsurveyed holes inside its component population.
        return out


def selftest():
    import water as W
    n = 201
    ax = np.arange(n)-100
    xx, zz = np.meshgrid(ax, ax)
    # Two arms look disconnected in a cropped central ferry rectangle; a real
    # dry connection passes outside that rectangle across the top of the world.
    h = np.where(((abs(xx) >= 35) & (abs(xx) <= 50) & (abs(zz) <= 70))
                 | ((zz >= 55) & (zz <= 70) & (abs(xx) <= 50)), 35.0, 20.0).astype(np.float32)
    field = W.Field("constructed-complete", 0, 0, 100.5, 1, n, h,
                    np.ones((n, n), dtype=np.uint8))
    complete = CompleteLand(field, 95)
    assert complete.at(-40, 0) == complete.at(40, 0) != 0
    cropped = h[75:126, 40:161]
    local, _ = ndimage.label(cropped > 30.0)
    assert local[25, 20] != local[25, 100]
    disconnected = h.copy()
    disconnected[(zz >= 55) & (abs(xx) < 35)] = 20.0
    from dataclasses import replace
    separate = CompleteLand(replace(field, heights=disconnected), 95)
    assert separate.at(-40, 0) != separate.at(40, 0)
    try:
        CompleteLand(replace(field, half=50.5, n=101, heights=h[50:151, 50:151],
                             biomes=np.ones((101, 101), dtype=np.uint8)), 95)
    except SystemExit:
        pass
    else:
        raise AssertionError("cropped field certified global disconnection")
    return 0


def candidate_landings(complete, source_xz, min_area_m2):
    """Nominate every actual major eastern rendered component, not coarse IDs."""
    from scipy.spatial import cKDTree
    source_label = complete.at(*source_xz)
    if source_label == 0:
        raise SystemExit("REFUSING ferry topology request: actual spawn has no rendered land component")

    source_points = complete.shoreline(source_label)
    source_cx = float(source_points[:, 0].mean())
    east = source_points[source_points[:, 0] >= source_cx]
    tree = cKDTree(east)
    out = []
    for label in np.flatnonzero(complete.area_m2 >= min_area_m2):
        label = int(label)
        if label == source_label:
            continue
        points = complete.shoreline(label)
        if float(points[:, 0].mean()) <= source_cx:
            continue
        distances, indices = tree.query(points)
        k = int(np.argmin(distances))
        out.append(dict(rendered_component=label, rendered_source_component=source_label,
            area_m2=float(complete.area_m2[label]), min_area_m2=float(min_area_m2),
            probe_xz=points[k].tolist(), source_shore_xz=east[int(indices[k])].tolist(),
            measured_gap_m=float(distances[k])))
    out.sort(key=lambda c: (c["measured_gap_m"], -c["area_m2"], c["rendered_component"]))
    return out


def component_catalog(complete, spawn_xz, min_area_m2, biome_names, allowed_biomes):
    """Actual rendered components and their measured coast gap to actual spawn.

    All substantial components survive as roles/outliers. Allowed area filters
    trunk nomination, not the component population; no endgame landmass becomes
    secondary merely by being globally large. Nothing here certifies a bridge.
    """
    from scipy.spatial import cKDTree
    source = complete.at(*spawn_xz)
    if source == 0:
        raise SystemExit("REFUSING rendered trunk nomination: spawn is not on measured rendered land")
    normalize = lambda value: str(value).replace(" ", "").lower()
    allowed = set(map(normalize, allowed_biomes))
    codes = [int(k) for k, name in biome_names.items() if normalize(name) in allowed]
    raw_source = complete.shoreline(source)
    raw_tree = cKDTree(raw_source)
    labels = set(map(int, np.flatnonzero(complete.area_m2 >= min_area_m2)))
    labels.add(source)
    rows = []
    native_shores = {}
    for label in sorted(labels):
        if label == 0:
            continue
        sl = complete.bounds(label)
        mask = complete.labels[sl] == label
        biomes = complete.field.biomes[sl][mask]
        hist = np.bincount(biomes, minlength=256)
        code = int(np.argmax(hist))
        biome = biome_names.get(code, "Unknown")
        xs = complete.field.world_x(np.arange(sl[1].start, sl[1].stop))
        zs = complete.field.world_z(np.arange(sl[0].start, sl[0].stop))
        area = float(complete.area_m2[label])
        row = dict(label=label, name=normalize(biome)+str(label), biome=biome,
            cells=int(area), area_m2=area,
            allowed_area_m2=float(sum(int(hist[k]) for k in codes)),
            biome_area_m2={biome_names.get(k, str(k)): int(n)
                           for k, n in enumerate(hist) if n},
            x0=float(xs[0]), x1=float(xs[-1]), z0=float(zs[0]), z1=float(zs[-1]),
            cx=float(np.dot(xs, mask.sum(axis=0))/area),
            cz=float(np.dot(zs, mask.sum(axis=1))/area),
            measurement="complete-rendered-heightmap", identity_patch=complete.field.id)
        # Same h>30.5 criterion as geography's native land mask; no new
        # freeboard rule. Prefer the maximal allowed native inland distance,
        # with centroid distance and row-major order as deterministic ties.
        legal = (mask & (complete.field.heights[sl] > 30.5)
                 & np.isin(complete.field.biomes[sl], codes))
        row["root_xz"] = None
        row["root_inland_m"] = None
        if legal.any():
            inland = ndimage.distance_transform_edt(np.pad(legal, 1))[1:-1, 1:-1]
            depth = float(inland.max())
            ii, jj = np.nonzero(legal & (inland == depth))
            k = int(np.argmin((xs[jj]-row["cx"])**2 + (zs[ii]-row["cz"])**2))
            row["root_xz"] = [float(xs[jj[k]]), float(zs[ii[k]])]
            row["root_inland_m"] = depth
            ii, jj = np.nonzero(legal & ~ndimage.binary_erosion(legal,
                structure=np.ones((3, 3), dtype=bool), border_value=0))
            native_shores[label] = np.column_stack((xs[jj], zs[ii]))
        rows.append(row)
    source_native = native_shores.get(source)
    native_tree = None if source_native is None else cKDTree(source_native)
    for row in rows:
        label = row["label"]
        if label == source:
            row.update(shore_gap_m=0.0, shore_gap_lower_bound_m=0.0)
            continue
        points = native_shores.get(label)
        native = points is not None and native_tree is not None
        if not native:
            points, source_points, tree = complete.shoreline(label), raw_source, raw_tree
            # The measured outlier is retained, but cannot be a road trunk.
            row["root_xz"] = None
        else:
            source_points, tree = source_native, native_tree
        distances, source_indices = tree.query(points)
        k = int(np.argmin(distances))
        gap = float(distances[k])
        row.update(shore_gap_m=gap,
            shore_gap_lower_bound_m=max(0.0, gap-2*np.sqrt(2)*complete.field.step),
            source_shore_xz=source_points[int(source_indices[k])].tolist(),
            shore_xz=points[k].tolist(),
            gap_basis="native-allowed-h>30.5" if native else "outlier-only-raw-coast")
    return rows, source


def nomination_selftest(policy, field_type, biome_names):
    """Constructed rendered geometry, not a replay of any world/site fixture."""
    n = 601
    ax = np.arange(n)-300
    xx, zz = np.meshgrid(ax, ax)
    def make(remote=False):
        h = np.full((n, n), 20.0, np.float32)
        b = np.full((n, n), 8, np.uint8)
        source = (xx >= -120) & (xx <= -80) & (abs(zz) <= 30)
        neighbour = ((xx >= -70) & (xx <= -10) &
                     ((zz >= 180) & (zz <= 230) if remote else abs(zz) <= 25))
        endgame = (xx >= -150) & (xx <= -50) & (zz >= 32) & (zz <= 110)
        skerry = (xx >= -78) & (xx <= -77) & (abs(zz) <= 1)
        for mask, code in ((source, 1), (neighbour, 4), (endgame, 7), (skerry, 1)):
            h[mask], b[mask] = 35.0, code
        field = field_type("constructed-complete", 0, 0, 300.5, 1, n, h, b)
        return CompleteLand(field, 290), source, neighbour, endgame
    complete, _, neighbour, endgame = make()
    spawn = (-100.0, 0.0)
    catalog, source = component_catalog(complete, spawn, 1000, biome_names,
                                         ["meadows", "blackforest"])
    catalog.sort(key=lambda c: -c["area_m2"])
    nearest = complete.at(-40, 0)
    biggest = int(complete.labels[endgame][0])
    assert biggest != source and catalog[0]["label"] == biggest
    nomination = policy.trunk_nomination(catalog, spawn, source,
        min_area_m2=1000, bridge_max_span_m=96)
    assert nomination["primary"]["component_id"] == source
    assert nomination["primary"]["root_xz"] == list(spawn)
    assert nomination["secondary"]["component_id"] == nearest != biggest
    root = nomination["secondary"]["root_xz"]
    assert complete.at(*root) == nearest
    assert complete.field.height_at(*root) > 30.5
    assert nomination["secondary"]["root_inland_m"] > 1
    assert not nomination["joined"] and all(not r["joined"] for r in nomination["candidates"])
    windows = policy.windows_for_components(catalog, spawn, source,
        min_area_m2=1000, bridge_max_span_m=96, physical_margin_m=32,
        half_max_m=10, budget_bytes=10**8)
    primary = next(w for w in windows if w.fid == policy.TRUNK_PRIMARY)
    secondary = next(w for w in windows if w.fid == policy.TRUNK_SECONDARY)
    # Explicitly setting a tiny outlier cap must NOT truncate a required trunk.
    assert primary.half > 10 and secondary.half > 10
    for row in nomination["candidates"]:
        x, z = row["shore_xz"]
        assert abs(x-primary.cx)+32 <= primary.half
        assert abs(z-primary.cz)+32 <= primary.half
    assert any(w.fid.startswith("outlier-deepnorth") for w in windows)
    # The primary rectangle contains MORE unrelated endgame land than spawn
    # land. Its receipt root/id must survive a consumer's default-largest rule.
    i0, j0 = complete.field.index(primary.cx-primary.half, primary.cz-primary.half)
    i1, j1 = complete.field.index(primary.cx+primary.half, primary.cz+primary.half)
    counts = np.bincount(complete.labels[i0:i1+1, j0:j1+1].ravel())
    counts[0] = 0
    assert int(np.argmax(counts)) != nomination["primary"]["component_id"]
    # Only distant allowed land is NOT a secondary road trunk.
    remote, _, _, _ = make(remote=True)
    far, far_source = component_catalog(remote, spawn, 1000, biome_names,
                                         ["meadows", "blackforest"])
    absent = policy.trunk_nomination(far, spawn, far_source,
        min_area_m2=1000, bridge_max_span_m=96)
    assert absent["secondary"] is None and not absent["joined"]
    # Coarse labels can merge the true channel; never accept that catalog.
    try:
        policy.windows_for_components([dict(label=source, area_m2=10**8)],
            spawn, source, min_area_m2=1000, bridge_max_span_m=96,
            physical_margin_m=32)
    except SystemExit as exc:
        assert "coarse" in str(exc)
    else:
        raise AssertionError("coarse merged source label regained trunk authority")
    try:
        policy.windows_for_components(catalog, spawn, source,
            min_area_m2=1000, bridge_max_span_m=96, physical_margin_m=32,
            budget_bytes=1)
    except SystemExit as exc:
        assert "NOTHING IS DROPPED SILENTLY" in str(exc)
    else:
        raise AssertionError("required rendered role silently dropped for budget")
    return dict(primary_component=source, secondary_component=nearest,
                larger_endgame_component=biggest, windows=len(windows),
                primary_contains_larger_unrelated_component=True,
                absent_distant_secondary=True, joined=False)
