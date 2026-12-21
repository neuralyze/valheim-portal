#!/usr/bin/env python3
"""Seed-derived waterfront requirements, sharing road and full-hull predicates.

Install as roads/shores.py. No coordinates, fixture fields, applied-world ledger
or default-seed exception enter this planner. A failed requirement is a refusal,
not a portal substitution or permission to reuse a historical terminal.
"""
from __future__ import annotations

import math
from pathlib import Path
import sys

import numpy as np
from scipy import ndimage

HERE = Path(__file__).resolve().parent
for directory in (HERE.parent, HERE.parent / "blueprints",
                  HERE.parent / "crossings", HERE.parent / "settlements", HERE):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
import worldseed
import geography
import field as F
import route
import water as W
import assemble as A
from settlements import waterfront as WF

from crossing_contract import BANK_LEVEL_M, footprint_offsets
from shore_sampling import MissingGeneratedCoverage
from shore_scope import SEARCH_RADIUS_M, FOOTPRINT_MARGIN_M, request_windows
DECK_Y = geography.DECK_DATUM_Y
VESSEL = "VikingShip"
# Authored identities and travel needs, never authored positions.
REQUIREMENTS = (
    dict(node="harbour-south", id="harbour-temple-south", anchor="temple",
         kind="harbour", role="harbour_place", cls="trunk", width_tiles=3,
         south=True),
    dict(node="boathouse-strait", id="boathouse-temple-strait", anchor="brg-s1-e",
         kind="slip", role="boathouse_place", cls="spur", width_tiles=2),
    dict(node="dock-stathub", id="dock-stationhub", anchor="stathub",
         kind="jetty", role="dock_place", cls="spur", width_tiles=2),
    dict(node="ferry-east", id="ferry-terminal-east", anchor="eastlobe",
         kind="jetty", role="ferry_terminal_place", cls="spur", width_tiles=2),
    dict(node="harbour-vestvik", id="harbour-vestvik", anchor="vestvik",
         kind="jetty", role="harbour_place", cls="trunk", width_tiles=3),
    dict(node="dock-dockshore", id="dock-dockshore", anchor="dockshore",
         kind="jetty", role="dock_place", cls="trunk", width_tiles=3),
    dict(node="harbour-stenvik-port", id="harbour-stenvik-port", anchor="stenvik",
         kind="jetty", role="harbour_place", cls="trunk", width_tiles=3),
    dict(node="dock-northcape", id="dock-northcape", anchor="northcape",
         kind="jetty", role="dock_place", cls="trunk", width_tiles=3,
         large_ship=True),
)


FERRY_REQUIREMENT = dict(id="ferry-east-isle", a="ferry-terminal-east",
    b="ferry-terminal-eastisle", status="required",
    reason="paired dock+boat travel to a measured disconnected major eastern landcomponent")

_PREPARED_SCOPE = None
_PREPARED_SITES = ()



class ShoreSearchRefusal(SystemExit):
    """Measured shore alternatives cannot satisfy this site."""


class GeneratedSurface(WF.Surface):
    """Only the explicitly scoped field, with the shared rendered-height sampler."""
    def __init__(self, fields):
        from types import SimpleNamespace
        self.fields = fields
        self.field_names = ["this seed's explicit measured shore field"]
        self.applied = SimpleNamespace(delta_at=lambda x, z: 0.0)
        self._masks = {}
        from shore_sampling import GeneratedSampler
        self._sampler = GeneratedSampler(self.fields, self.field_names)

    def patch_for(self, x, z, margin=2.0):
        return self._sampler.patch_for(x, z, margin)

    def gen_sample(self, sx, sz):
        return self._sampler.gen_sample(sx, sz)

    def sample_points(self, points):
        return self._sampler.sample_points(points)

    def hull_depths(self, bearing, x, z, vessel):
        from types import SimpleNamespace
        hulls = WF.measured_hulls(self)
        margin = max(WF.VESSELS[vessel]["hull_l"], hulls[vessel].radius_m + 1.0)
        patch = self.patch_for(x, z, margin=margin)
        key = (patch.id, vessel)
        if key not in self._masks:
            self._masks[key] = WF.sea_mask(
                patch, WF.VESSELS[vessel]["draught_m"] + WF.KEEL_CLEARANCE_M)[1]
        return WF.hull_depths(SimpleNamespace(patch_for=lambda *a, **k: patch),
                              bearing, x, z, vessel, open_sea=self._masks[key],
                              hulls=hulls)


def load_fields(path=None):
    import yaml
    if path is None:
        source = geography.geography_path()
        doc = yaml.safe_load(source.read_text()) or {}
        worldseed.require_scope("shore geography", source, found_seed=doc.get("seed"),
                                found_world=doc.get("world"))
        path = (doc.get("provenance") or {}).get("height_field")
    if not path:
        raise SystemExit("REFUSING shore solve: geography must name its measured height_field; re-emit geography from this seed's requested PatchScan")
    F.require_seed(path, worldseed.seed())
    import hashlib
    import json
    source = Path(path).with_suffix(Path(path).suffix + ".source.json")
    if not source.is_file():
        raise SystemExit(f"REFUSING shore field: missing {source}; rerun roads.field.request for rendered Heightmap measurements")
    manifest = json.loads(source.read_text())
    with Path(path).open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if (manifest.get("schema_version") != 1 or manifest.get("seed") != worldseed.seed()
            or manifest.get("surface") != "heightmap"
            or manifest.get("lattice") != "PatchScan"
            or manifest.get("sha256") != digest):
        raise SystemExit(f"REFUSING shore field: {source} does not bind this seed's measured rendered Heightmap bytes; raw coarse/unaligned geometry is not authority")
    fields = W.load(path)
    bad = [fid for fid, f in fields.items() if abs(f.step - 1.0) > 1e-6
           or any(abs(v - round(v)) > 1e-6 for v in (f.x0, f.z0))]
    # Never select an overview as final geometry, even when its bbox contains us.
    fine = {fid: f for fid, f in fields.items() if fid not in bad}
    if not fine:
        raise SystemExit(f"REFUSING shore solve: {path} has no aligned 1m patches; rejected {bad}")
    return fine


def publication_path():
    return worldseed.waterfront_path()


def semantic_nodes():
    """Read existing producer publications without importing the road spec."""
    import yaml
    nodes = geography.load()
    import installation_sites
    installations = installation_sites.installation_xz(
        seed=worldseed.seed(), world=worldseed.world())
    from shore_sources import installation_footprints
    footprints = installation_footprints(installations)
    for nid in ("stathub", "dockshore"):
        nodes[nid] = dict(xz=installations[nid],
                         patch=worldseed.TRUNK_PRIMARY, island="spawn",
                         source_footprint=footprints[nid])
    path = worldseed.sites_path()
    doc = yaml.safe_load(path.read_text()) or {}
    worldseed.require_scope("shore settlement sites", path,
        found_seed=doc.get("seed"), found_world=doc.get("world"))
    for site in doc.get("sites") or []:
        nid = site.get("id", "").replace("-", "")
        if nid not in ("vestvik", "stenvik"):
            continue
        road = site.get("road") or {}
        if not road.get("roaded") or not road.get("topology_window"):
            raise SystemExit(f"REFUSING generated harbour: {nid} village has no road topology; its waterfront requirement remains unmet")
        nodes[nid] = dict(xz=tuple(site["xz"]), kind="town",
            patch=road["topology_window"], island=road["evidence"]["island"])
    return nodes

def _semantic_anchors(nodes):
    wanted = {r["anchor"] for r in REQUIREMENTS}
    return {k: dict(xz=list(v["xz"]), patch=v["patch"], island=v["island"],
                    **({"source_footprint": v["source_footprint"]}
                       if "source_footprint" in v else {}))
            for k, v in nodes.items() if k in wanted}


def produce(field_path, *, placed_objects=None, pad_keepouts=None, known_pois=()):
    """Stage-9 pre-import producer, after actual stage-7/8 semantic placements."""
    global _PREPARED_SCOPE, _PREPARED_SITES
    import hashlib
    import yaml
    import json
    fields = load_fields(field_path)
    nodes = semantic_nodes()
    manifest = json.loads(Path(field_path).with_suffix(Path(field_path).suffix + ".source.json").read_text())
    if manifest.get("ferry_search_policy") != "east-major-components-rendered-complete-v2" or not manifest.get("coarse_grid"):
        raise SystemExit("REFUSING shore production: field request lacks its complete major-east-component ferry search scope; rerun the canonical field request")
    grid_path = Path(manifest["coarse_grid"])
    with grid_path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != manifest.get("coarse_grid_sha256"):
            raise SystemExit("REFUSING shore production: coarse request grid changed since this fine scan; rerun field.request_for_seed so every alternative is measured")
    grid = F._site_finder().load_grid(grid_path)
    worldseed.require_scope("shore coarse request grid", grid_path, found_seed=grid.get("seed"))
    if pad_keepouts is None:
        import ribbon
        pad_keepouts = ribbon.pad_keepouts_from_chain(
            [], [], planned=ribbon.planned_pad_claims(
                worldseed.world(), worldseed.seed()))
    from shore_connectivity import CompleteLand
    complete = CompleteLand.from_fields(fields, manifest)
    from shore_basis import checkpoint_basis
    from shore_progress import ShoreProgress
    progress = ShoreProgress(publication_path().with_suffix(".progress.json"),
        checkpoint_basis(field_path, manifest, nodes, REQUIREMENTS,
                         placed_objects=placed_objects, pad_keepouts=pad_keepouts,
                         known_pois=known_pois))
    try:
        from shore_road_preview import NativeShorePreview
        sites = derive(nodes, fields, ferry_search=manifest.get("ferry_search"),
                       complete=complete, progress=progress, pad_keepouts=pad_keepouts,
                       native_preview=NativeShorePreview(
                           native_writer=True, placed_objects=placed_objects,
                           pad_keepouts=pad_keepouts, known_pois=known_pois))
    except (Exception, SystemExit) as exc:
        progress({"phase": "failed", "error": str(exc)})
        raise
    with Path(field_path).open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    doc = dict(schema_version=1, seed=worldseed.seed(), world=worldseed.world(),
        derived_by="roads.shores.solve_site", field=str(Path(field_path).resolve()),
        field_sha256=digest, semantic_anchors=_semantic_anchors(nodes), sites=sites)
    path = publication_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    _PREPARED_SCOPE = worldseed.seed(), worldseed.world()
    _PREPARED_SITES = tuple(sites)
    progress({"phase": "done"})
    return doc


def load(*, required=True):
    """Hydrate only; no terrain scan/solve and no default-seed authority."""
    global _PREPARED_SCOPE, _PREPARED_SITES
    if not required:
        # Initial numeric imports acquire no new publication prerequisites and
        # cannot trip on an obsolete prior output before the producer can run.
        return list(_PREPARED_SITES) if _PREPARED_SCOPE == (
            worldseed.seed(), worldseed.world()) else []
    import hashlib
    import yaml
    path = publication_path()
    if not path.is_file():
        raise SystemExit(f"REFUSING: missing {path}; run roads/north.py network with its ordinary --field after placements/sites; no frozen waterfront fallback")
    doc = yaml.safe_load(path.read_text()) or {}
    worldseed.require_scope("derived waterfront", path,
        found_seed=doc.get("seed"), found_world=doc.get("world"))
    if doc.get("schema_version") != 1 or doc.get("derived_by") != "roads.shores.solve_site":
        raise SystemExit(f"REFUSING {path}: unsupported waterfront producer/schema")
    source = Path(doc.get("field") or "")
    F.require_seed(source, worldseed.seed())
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != doc.get("field_sha256"):
        raise SystemExit(f"REFUSING {path}: measured field changed; rerun the shore producer")
    nodes = semantic_nodes()
    expected = _semantic_anchors(nodes)
    if doc.get("semantic_anchors") != expected:
        raise SystemExit(f"REFUSING {path}: generated semantic anchors changed; rerun shore producer")
    sites = doc.get("sites") or []
    classes = {r["node"]: r["cls"] for r in REQUIREMENTS}
    classes[FERRY_REQUIREMENT["b"]] = classes["ferry-east"]
    if len(sites) != len(classes) or {s.get("node") for s in sites} != set(classes):
        raise SystemExit(f"REFUSING {path}: missing, duplicate or extra named waterfront requirements")
    require_pairs(sites)
    try:
        for site in sites:
            _require_site_road(site, classes[site["node"]])
    except ValueError as exc:
        raise SystemExit(f"REFUSING {path}: {exc}; rerun shore producer") from exc
    if any(site.get("pile_prefab", "wood_pole_log_4") not in A.JETTY_PILE_PREFABS
           for site in sites):
        raise SystemExit(f"REFUSING {path}: unmeasured waterfront pile prefab")
    if any(not site.get("rail_from") or site.get("rail_from") not in site.get("rail_post_prefabs", [])
           for site in sites):
        raise SystemExit(f"REFUSING {path}: missing actual physical-plan railpost prefab; rerun shore producer")
    _PREPARED_SCOPE = worldseed.seed(), worldseed.world()
    _PREPARED_SITES = tuple(sites)
    return sites


def _landing_levels(surf, root, bearing, width, levels):
    """Recover descent room where a stock cross-section misses the centre step.

    Keep the surveyed bearing catalogue: a higher level must not open an
    unrelated stretch of steep bank. Both the root and the mean across the
    road must still meet the same 35 cm access limit.
    """
    ground = surf.at(*root)[0]
    floor = max(levels)
    if math.isfinite(ground) and ground > floor + .35:
        ux, uz = A._unit(bearing)
        samples = [surf.at(root[0] + uz*t, root[1] - ux*t)[0]
                   for t in np.arange(-width/2, width/2 + .5, 1.)]
        mean = sum(samples) / len(samples)
        if abs(mean - floor) <= .35:
            level = math.floor((min(ground, mean) + .35) * 100.) / 100.
            if level > floor and abs(ground - level) <= .35:
                yield level
    yield from levels


def approach(surf, root, bearing, width_m, *, length_m=BANK_LEVEL_M, level_y=DECK_Y):
    """The existing straight reciprocal road approach, on measured dry ground.

    The first metre meets the deck within the player's 0.35m step limit; the
    following cross-sections must admit the road's 25% construction grade.
    Final road planning still runs its full profile, ownership and write gates.
    """
    ux, uz = A._unit(bearing)
    lx, lz = uz, -ux
    bench_lats = footprint_offsets(width_m)
    previous = level_y
    for along in np.arange(0.0, length_m + 0.5, 1.0):
        hs = [surf.at(root[0] - ux * along + lx * across,
                      root[1] - uz * along + lz * across)[0]
              for across in np.arange(-width_m / 2, width_m / 2 + 0.5, 1.0)]
        if not all(math.isfinite(h) and h > W.WATER_LEVEL for h in hs):
            return False
        # A level ribbon must meet every sample, not only its centreline.
        if max(hs) - min(hs) > 0.7:
            return False
        height = sum(hs) / len(hs)
        if abs(height - previous) > (0.35 if along == 0 else 0.25):
            return False
        previous = height
        # The constructor holds this whole level bench, including shoulders,
        # at the selected level. Shoulders may use the unchanged cut/fill
        # allowance instead of the carriageway's natural-relief rule.
        # Sample through the real surface so missing coverage stays explicit.
        for across in bench_lats:
            h = surf.at(root[0] - ux * along + lx * across,
                        root[1] - uz * along + lz * across)[0]
            if (not math.isfinite(h) or h < W.WATER_LEVEL
                    or abs(h - level_y) > route.CUT_FILL_MAX):
                return False
    # The ordinary ground ribbon has a round cap beyond its terminal root.
    # Those native integer samples are still road-owned terrain: a dry
    # root-to-entry strip cannot authorize filling water under the jetty.
    from ribbon import EDGE_EPS_M
    radius = route.footprint_half_m(width_m)
    for z in range(math.ceil(root[1] - radius - EDGE_EPS_M),
                   math.floor(root[1] + radius + EDGE_EPS_M) + 1):
        for x in range(math.ceil(root[0] - radius - EDGE_EPS_M),
                       math.floor(root[0] + radius + EDGE_EPS_M) + 1):
            dx, dz = x - root[0], z - root[1]
            if (dx * ux + dz * uz < -EDGE_EPS_M
                    or math.hypot(dx, dz) > radius + EDGE_EPS_M):
                continue
            h = surf.at(float(x), float(z))[0]
            if (not math.isfinite(h) or h < W.WATER_LEVEL
                    or abs(h - level_y) > route.CUT_FILL_MAX):
                return False
    return True


def _coverage(fld, anchor, radius=SEARCH_RADIUS_M):
    if not fld.contains(*anchor, margin=radius + FOOTPRINT_MARGIN_M):
        raise SystemExit(f"REFUSING shore search at {anchor}: {fld.id} does not cover the complete {radius:g}m search plus {FOOTPRINT_MARGIN_M:g}m hull/approach envelope; rerun field.request_for_seed with shores.request_windows, not a clipped search")


def _shore_candidates(fld, anchor, *, landing_half_m, south=False,
                      component=None, component_mask=None):
    _coverage(fld, anchor)
    if component_mask is None:
        land = fld.heights > W.WATER_LEVEL
        labels, _ = ndimage.label(land, structure=ndimage.generate_binary_structure(2, 1))
        if component is None:
            i, j = fld.index(*anchor)
            component = int(labels[i, j])
            if not component:
                raise SystemExit(f"REFUSING shore solve: semantic anchor {anchor} has no dry land component on {fld.id}")
        mask = labels == component
    else:
        if component_mask.shape != fld.heights.shape:
            raise SystemExit("REFUSING shore component mask on a different measured lattice")
        labels = mask = component_mask
    # Roots may sit landward of the water boundary so their whole ground
    # cap fits. Keep the measured component and search radius, rather than
    # limiting the population to cells directly adjacent to water.
    wet = fld.heights < W.WATER_LEVEL
    shore = (mask & (ndimage.distance_transform_edt(
        ~wet, sampling=fld.step) <= landing_half_m + fld.step)
        if wet.any() else np.zeros(mask.shape, dtype=bool))
    ii, jj = np.nonzero(shore)
    xs, zs = fld.world_x(jj), fld.world_z(ii)
    distances = np.hypot(xs - anchor[0], zs - anchor[1])
    keep = distances <= SEARCH_RADIUS_M
    if south:
        keep &= zs < anchor[1]
    # Gather the retained indices once. Filtering both axes per root made
    # replay of even a completely exhausted ferry shore quadratic.
    indices = np.flatnonzero(keep)
    order = indices[np.lexsort((xs[indices], zs[indices], distances[indices]))]
    return list(zip(xs[order].tolist(), zs[order].tolist())), labels


def _boat_pose(root, bearing, length, kind, width_m, vessel=VESSEL):
    vf = WF.VESSELS[vessel]
    ux, uz = A._unit(bearing)
    lx, lz = uz, -ux
    along = length * 0.6
    off = 0.0 if kind == "slip" else -(width_m / 2 + vf["hull_w"] / 2 + 0.75)
    return (float(A.fmt(root[0] + ux * along + lx * off)),
            float(A.fmt(root[1] + uz * along + lz * off)))


def emitted_pieces(pieces):
    """Support is evaluated on the exact native command coordinates, not floats
    the command formatter will subsequently move."""
    from dataclasses import replace
    return [replace(p, x=float(A.fmt(p.x)), y=float(A.fmt(p.y)),
                    z=float(A.fmt(p.z)), yaw=float(A.fmt(p.yaw)))
            for p in pieces]


def waterfront_pieces(spec, bed, *, level_y=DECK_Y):
    """Regenerate one selected design, on the exact poses the native wire emits."""
    pile_prefab = spec.get("pile_prefab", "wood_pole_log_4")
    if pile_prefab not in A.JETTY_PILE_PREFABS:
        raise ValueError(f"{spec['id']}: unmeasured waterfront pile prefab {pile_prefab!r}")
    if spec["kind"] == "slip":
        pieces = A.slip(spec["root"], spec["bearing"], spec["length_m"],
                        spec["inner_width_m"], level_y, bed,
                        name=spec["id"], pile_prefab=pile_prefab)
    else:
        pieces = A.jetty(spec["root"], spec["bearing"], spec["length_m"],
                         level_y, bed, width_tiles=spec.get("width_tiles", 2),
                         name=spec["id"], pile_prefab=pile_prefab)
    pieces = emitted_pieces(pieces)
    A.refuse_on_seating(pieces, bed, spec["id"])
    A.refuse_on_colocated(pieces, spec["id"])
    return pieces


class FoundationRefusal(ValueError):
    def __init__(self, site, attempts):
        self.attempts = attempts
        super().__init__(f"{site}: measured pile foundations refused: {attempts}")


def select_foundation(spec, bed, *, level_y=DECK_Y):
    """Try timber, then stone, then iron only after seating or support refusal.

    A persisted choice is binding, never authority for skipping physical checks
    or silently substituting another foundation on changed applied ground.
    """
    choices = ((spec["pile_prefab"],) if "pile_prefab" in spec
               else A.JETTY_PILE_PREFABS)
    attempts = []
    for pile_prefab in choices:
        try:
            pieces = waterfront_pieces(dict(spec, pile_prefab=pile_prefab), bed, level_y=level_y)
        except A.SeatingRefusal as exc:
            attempts.append(dict(pile_prefab=pile_prefab, seating_refusal=str(exc)))
            continue
        verdict = A.verify(pieces, bed, note=spec["id"])
        if verdict["ok"]:
            return pile_prefab, pieces, verdict
        attempts.append(dict(pile_prefab=pile_prefab,
                             failures=verdict["failures"],
                             no_in_water_violations=verdict["no_in_water_violations"],
                             safety_factor=verdict["safety_factor"]))
    raise FoundationRefusal(spec["id"], attempts)


def occupied_bounds(pieces, boat):
    """Measured body, boarding-space and rotated full-hull service envelope."""
    boxes = [piece.aabb() for piece in pieces]
    xs = [v[axis][0] for v in boxes for axis in (0, 1)]
    zs = [v[axis][2] for v in boxes for axis in (0, 1)]
    vf = WF.VESSELS[boat["prefab"]]
    ux, uz = A._unit(boat["yaw"])
    lx, lz = uz, -ux
    for along in (-vf["hull_l"]/2, vf["hull_l"]/2):
        for across in (-vf["hull_w"]/2, vf["hull_w"]/2):
            xs.append(boat["x"] + ux*along + lx*across)
            zs.append(boat["z"] + uz*along + lz*across)
    return [min(xs), max(xs), min(zs), max(zs)]


def rail_metadata(pieces):
    prefabs = sorted({p.prefab for p in pieces if p.role.endswith("/rail_post")})
    if len(prefabs) != 1:
        raise SystemExit(f"REFUSING generated rail contract: expected one actual physical railpost prefab, found {prefabs}")
    return dict(rail_from=prefabs[0], rail_post_prefabs=prefabs)


def clears_sites(candidate, sites):
    a = candidate["occupied_bounds"]
    for site in sites:
        b = site["occupied_bounds"]
        if min(a[1], b[1]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[2], b[2]):
            return False
    return True


class _ApproachSamples:
    """Adapt a sampler, not its terrain, to the shared physical router.

    GeneratedSurface chooses each integer corner by its own smallest-patch
    policy. PhysicalFields' ordinary constructor instead requires agreeing
    overlapping road.Field vertices; rebuilding it from these water.Fields
    would silently replace that surface and its dispatch contract.
    """
    def __init__(self, sampler):
        self.sampler = sampler

    def generated(self, x, z):
        from crossing_physical import CoverageError
        if not self.contains(x, z):
            raise CoverageError(f"unread shore approach sample ({x}, {z})")
        value = float(self.sampler.bilinear(x, z))
        if not math.isfinite(value):
            raise CoverageError(f"nonfinite shore approach sample ({x}, {z})")
        return value

    def contains(self, x, z):
        return self.sampler.contains(x, z)

    def sample_many(self, xs, zs):
        from crossing_physical import CoverageError
        xs, zs = np.broadcast_arrays(np.asarray(xs, dtype=np.float64),
                                     np.asarray(zs, dtype=np.float64))
        bulk = getattr(self.sampler, "sample_many", None)
        if bulk is None:
            heights = np.array([self.generated(float(x), float(z))
                for x, z in zip(xs.flat, zs.flat)], dtype=np.float64).reshape(xs.shape)
            covered = np.ones(xs.shape, dtype=bool)
        else:
            heights, covered = bulk(xs, zs)
            heights = np.asarray(heights, dtype=np.float64)
            covered = np.asarray(covered, dtype=bool)
        if (heights.shape != xs.shape or covered.shape != xs.shape
                or not covered.all() or not np.isfinite(heights).all()):
            raise CoverageError("unread/nonfinite full-width shore approach footprint")
        return heights, covered


class _SurfaceApproachSampler:
    """Keep the exact scalar and optional batch semantics of the supplied shore."""
    def __init__(self, surface):
        self.surface = surface

    def bilinear(self, x, z):
        return self.surface.at(x, z)[0]

    def contains(self, x, z):
        # Surface.at refuses missing lattice corners instead of clamping them.
        return math.isfinite(self.bilinear(x, z))

    def sample_many(self, xs, zs):
        batch = getattr(self.surface, "sample_points", None)
        points = np.column_stack((xs.ravel(), zs.ravel()))
        heights = (np.asarray(batch(points), dtype=np.float64) if batch is not None
                   else np.array([self.bilinear(float(x), float(z))
                                  for x, z in points], dtype=np.float64))
        heights = heights.reshape(xs.shape)
        return heights, np.isfinite(heights)


def routed_waterfront_approach(graph, sampler, root, bearing, goal, width_m, *,
                               level_y=DECK_Y, report=None):
    """Necessary dry-footprint route, with the owned six-metre landing intact.

    ``sampler`` supplies bilinear/contains and optionally sample_many returning
    (heights, coverage). No fields are substituted. Nodes run root -> exact
    entry -> the normal searched goal cell, not an authored point inside a pad.
    The final native searched constructor must still check every writer gate.
    """
    import copy
    from crossing_physical import CoverageError, PhysicalFields
    ux, uz = A._unit(bearing)
    root = tuple(map(float, root))
    entry = (root[0] - ux * BANK_LEVEL_M, root[1] - uz * BANK_LEVEL_M)
    physical = _ApproachSamples(sampler)
    evidence = {} if report is None else report
    try:
        # Match Corridor.search's allowed-goal snap without mutating the graph
        # or losing the caller's current masks/guidance.
        corr = copy.copy(graph.corr)
        corr.forbid = ~graph.ok
        goal_cell = corr.nearest_allowed(*goal)
        searched_goal = corr.cell_world(*goal_cell)
        routed = PhysicalFields.routed_approach(
            physical, graph, dict(xz=root), searched_goal, level_y,
            width_m=width_m, fixed_prefix=[root, entry], probe_m=1.0,
            report=evidence)
        if routed is None:
            return None
        # Keep the exact geometry swept inside canonical feedback. Its profile
        # stations retain native spacing; the physical sweep is independently
        # dense. Resampling again could introduce an unmeasured wet corner.
        return dict(routed, nodes=np.asarray(routed["nodes"], dtype=float).tolist(),
                    root_xz=list(root), entry_xz=list(entry), width_m=float(width_m),
                    source_snap_m=math.dist(goal, searched_goal))
    except CoverageError:
        raise
    except (ValueError, IndexError):
        evidence.update(refusal="no allowed measured shore approach")
        return None


def road_preview(graph, surf, node, root, bearing, width_m, *, level_y=DECK_Y,
                 source_approaches=None, native_preview=None,
                 source_id=None, terminal_id=None):
    """Local measured approach preflight, not the final native named road.

    Canonical installation pads hand off at eligible rooted exterior contacts;
    their semantic centre and its datum are not exterior road endpoints.
    Ordinary sources retain their existing real level_y constraint.
    With real serving context, the native constructor decides dry, ford and
    bridge feasibility, including its freeboard and held-profile bounds.
    Context-free dry routing remains available to that constructor's own
    dry continuation; a dry clamp/grade fit alone cannot authorize a site.
    """
    if source_approaches is not None:
        choices = [(tuple(approach["handoff_xz"]), approach)
                   for approach in source_approaches]
        # The exterior ring is ordered relative to the installation centre.
        # Try the dock-facing side first, retaining every alternate exit.
        choices.sort(key=lambda choice: math.dist(choice[0], root))
        source_level = None
    else:
        choices = [(tuple(node["xz"]), None)]
        source_level = node.get("level_y")
    if native_preview is not None and source_id is not None and terminal_id is not None:
        # A dry clamp/grade fit is not the native freeboard/crossing contract.
        # Contextual selection must pass the real constructor in either mode.
        # Its dry continuation calls this helper without native context.
        for _goal, approach_metadata in choices:
            preview = native_preview(
                graph=graph, surf=surf, source_id=source_id, source_node=node,
                terminal_id=terminal_id, root=root, bearing=bearing,
                width_m=width_m, level_y=level_y,
                source_approach=approach_metadata)
            if preview is not None:
                if approach_metadata is not None:
                    preview["source_approach"] = approach_metadata
                return preview
        return None
    sampler = _SurfaceApproachSampler(surf)
    for goal, approach_metadata in choices:
        evidence = {}
        routed = routed_waterfront_approach(
            graph, sampler, root, bearing, goal, width_m,
            level_y=level_y, report=evidence)
        if routed is not None:
            preview = _profile_road_preview(
                surf, sampler, routed, width_m, level_y, source_level, evidence)
            if preview is not None:
                if approach_metadata is not None:
                    preview["source_approach"] = approach_metadata
                return preview
    return None


def _profile_road_preview(surf, sampler, routed, width_m, level_y, level, evidence):
    from types import SimpleNamespace
    from crossing_physical import CoverageError
    from crossing_contract import transverse_window
    try:
        nodes = list(reversed(routed["nodes"]))
        points = np.asarray(nodes, dtype=float)
        arcs = np.r_[0., np.cumsum(np.linalg.norm(np.diff(points, axis=0), axis=1))]
        terrain = np.array([surf.at(*p)[0] for p in points])
        physical = _ApproachSamples(sampler)
        wet = []
        low, high, off = transverse_window(
            SimpleNamespace(bilinear=physical.generated, contains=physical.contains,
                            sample_many=physical.sample_many),
            points, width_m, wet_at=wet)
        if off:
            raise CoverageError("unread profiled shore approach footprint")
        if wet:
            return None
        s = np.asarray(arcs)
        lo, hi = high - route.CUT_FILL_MAX, low + route.CUT_FILL_MAX
        target = s >= s[-1] - BANK_LEVEL_M - 1e-6
        source = s <= BANK_LEVEL_M + 1e-6
        if level is not None and np.any(source & target) and abs(level-level_y) > 1e-6:
            return None
        if np.any((level_y < lo[target]) | (level_y > hi[target])):
            return None
        if level is not None and np.any((level < lo[source]) | (level > hi[source])):
            return None
        lo[target] = hi[target] = float(level_y)
        if level is not None:
            lo[source] = hi[source] = float(level)
        fit = route.fit_profile(terrain, s, grade_max=route.GRADE_CEILING, lo=lo, hi=hi)
        if fit["infeasible_spans"]:
            return None
        return dict(length_m=float(s[-1]), grade_max=fit["grade_max"],
                    source_level_y=level, arrival_level_y=float(level_y),
                    stations=len(points), nodes=nodes, width_m=float(width_m),
                    entry_xz=routed["entry_xz"], source_snap_m=routed["source_snap_m"],
                    water_reroute_rounds=routed["water_reroute_rounds"],
                    routing=evidence)
    except CoverageError:
        raise
    except (ValueError, IndexError):
        return None


def _station_datum(node, pad_keepouts):
    """Rank exits by the planned pad height, never infer a held bank from it."""
    if node.get("level_y") is not None:
        return node["level_y"]
    footprint = node.get("source_footprint")
    if not footprint or pad_keepouts is None:
        return None
    site = footprint["owner"].rsplit("#", 1)[-1]
    for pad in pad_keepouts.routing_claims:
        if (pad.get("planned") and pad["role"] == "installation_pad"
                and pad["site_id"] == site
                and (pad["x"], pad["z"]) == tuple(footprint["xz"])):
            return pad["datum_y"]


def _station_passes(ordered, approaches, width, grade, datum):
    """Try one independent exit per landing area before the exhaustive pass."""
    # A low pad needs a short transition UP to road freeboard, not a long
    # descent. Adjacent landings can reach different sides of that transition.
    if datum < W.WATER_LEVEL + route.ROAD_FREEBOARD_M:
        for index, pair in ordered("complete"):
            yield index, pair, approaches
        return
    sampled = set()
    spacing = 3 * width
    runway = max(0., datum - DECK_Y) / grade + BANK_LEVEL_M
    for index, (root, reached) in ordered("scout"):
        if not reached:
            continue
        cell = (math.floor(root[0] / spacing), math.floor(root[1] / spacing))
        if cell in sampled:
            continue
        sampled.add(cell)
        # When even the longest chord is too short, a detour is inevitable.
        # Prefer a perpendicular launch off the pad over gaining a few metres
        # at a corner where both shoulders have to clear the foundation.
        def rank(approach):
            x, z = approach["handoff_xz"]
            distance = math.dist((x, z), root)
            if distance >= runway:
                return (0, distance - runway)
            cx, cz = approach["semantic_xz"]
            return (1, min(abs(x - cx), abs(z - cz)), -distance)

        choice = min(approaches, key=rank)
        yield index, (root, reached), [choice]
    for index, pair in ordered("complete"):
        yield index, pair, approaches


def solve_site(requirement, nodes, fields, *, graph_factory=None, surface=None,
               component=None, anchor_override=None, accept=None, complete=None, occupied=(),
               progress=None, native_preview=None, pad_keepouts=None,
               resume_scope=None, search_notes=None, ferry_coast=None, _ferry_roots=None):
    """Search ALL measured same-component shoreline samples, not a pinned seed."""
    # A resume scope binds the entire deterministic search, including any
    # supplied graph factory. Callers with an unbound graph must omit it.
    from shore_road_preview import NativeShorePreview
    if native_preview is None:
        native_preview = NativeShorePreview(pad_keepouts=pad_keepouts)
    native_writer = isinstance(native_preview, NativeShorePreview) and native_preview._native_writer
    if requirement.get("large_ship") and not requirement.get("vessel"):
        import north_transport
        failures = []
        for vessel in north_transport.vessel_candidates(True):
            try:
                return solve_site(dict(requirement, vessel=vessel), nodes, fields,
                    graph_factory=graph_factory, surface=surface, component=component,
                    anchor_override=anchor_override, accept=accept, complete=complete, occupied=occupied,
                    progress=progress, native_preview=native_preview,
                    pad_keepouts=pad_keepouts, resume_scope=resume_scope,
                    search_notes=search_notes, ferry_coast=ferry_coast)
            except SystemExit as exc:
                failures.append(dict(vessel=vessel, reason=str(exc)))
        raise SystemExit(f"REFUSING {requirement['id']}: every measured large Odin vessel/shore alternative failed: {failures}")
    anchor_id = requirement["anchor"]
    import time
    started = time.monotonic()
    if progress is not None:
        progress({"requirement_id": requirement["id"], "phase": "preparing",
                  "counters": {}, "vessel": requirement.get("vessel", VESSEL)})
    if anchor_override is None and anchor_id not in nodes:
        raise SystemExit(f"REFUSING {requirement['id']}: required generated semantic anchor {anchor_id} is absent; its travel/site requirement remains unmet")
    node = nodes[anchor_id]
    if native_writer:
        # This prerequisite is independent of the prospective dock geometry.
        # A refused bank must not look like thousands of bad landings.
        try:
            native_preview._require_source_bank(anchor_id, node)
        except ValueError as exc:
            raise ShoreSearchRefusal(
                f"REFUSING {requirement['id']}: {exc}; required site remains unmet") from exc
    anchor = tuple(anchor_override or node["xz"])
    core = worldseed.resolve(fields, node["patch"])
    survey_id = requirement.get("survey_patch") or "shore-" + worldseed.FUNCTION_OF.get(core.id, core.id)
    fld = fields.get(survey_id)
    if fld is None:
        if requirement.get("survey_patch"):
            raise SystemExit(f"REFUSING {requirement['id']}: missing measured {survey_id}; rerun field.request_for_seed with shore_scope.request_windows")
        # Topology may already name the expanded measurement. Its actual
        # coverage below, not another synthetic prefix, authorizes the search.
        fld = core
    search_center = tuple(requirement.get("search_center", anchor))
    _coverage(fld, search_center)
    # RoadGraph is the production corridor/POI/grade instrument, not Euclidean
    # proximity pretending that a cliff or a protected location can be paved.
    factory = graph_factory or geography.RoadGraph
    graph = factory(F.Field(fld.id, fld.cx, fld.cz, fld.half, fld.step, fld.n,
                            fld.heights, fld.biomes), cls=requirement["cls"])
    from shore_transport import _source_components, _source_reach
    component_mask = None
    source_contact = None
    if complete is not None:
        if component is None and anchor_override is None and node.get("source_footprint"):
            from shore_sources import footprint_contact
            source_contact = footprint_contact(complete, node["source_footprint"])
            components = (source_contact["component"],)
        else:
            measured_component = complete.at(*anchor) if component is None else component
            components = (measured_component,) if measured_component else ()
            if not components and component is None:
                components = _source_components(graph, anchor, complete)
        if not components:
            raise ShoreSearchRefusal(f"REFUSING {requirement['id']}: neither semantic anchor nor its allowed router source cell has a land component on complete rendered world")
        if _ferry_roots is None:
            labels = complete.labels_for(fld)
            component_mask = (labels == components[0] if len(components) == 1 else
                              np.isin(labels, components))
    width = requirement["width_tiles"] * 2.0
    if _ferry_roots is None:
        candidates, _ = _shore_candidates(fld, search_center,
                                          landing_half_m=route.footprint_half_m(width),
                                          south=requirement.get("south", False),
                                          component=component, component_mask=component_mask)
    else:
        # Only solve_pair supplies these, from the same measured component,
        # centre, footprint, and field. Local misses precede the full list.
        candidates = _ferry_roots
    if not candidates:
        raise ShoreSearchRefusal(f"REFUSING {requirement['id']}: no measured shoreline on the required land component within {SEARCH_RADIUS_M:g}m of {anchor_id}; site requirement retained")
    if ferry_coast is not None:
        candidates = ferry_coast.order(fld, candidates, anchor, width)
        if component is None:
            from shore_transport import _departure_order
            candidates = _departure_order(graph, fld, candidates, anchor, width)
    surf = surface or GeneratedSurface(fields)
    xs, zs = np.asarray(candidates).T
    source_approaches = None
    if source_contact is not None:
        from shore_sources import footprint_approaches
        graph, source_approaches = footprint_approaches(
            graph, node["source_footprint"], source_contact, width,
            complete=complete, pad_keepouts=pad_keepouts)
        reachable = np.zeros(xs.shape, dtype=bool)
        source_labels = set()
        for source_approach in source_approaches:
            handoff = source_approach["handoff_xz"]
            label = int(graph.lab[graph.corr.cell_of(*handoff)])
            if label not in source_labels:
                reachable |= _source_reach(graph, handoff, xs, zs)
                source_labels.add(label)
    else:
        reachable = _source_reach(graph, anchor, xs, zs)
    vessel = requirement.get("vessel", VESSEL)
    need = WF.VESSELS[vessel]["draught_m"] + WF.KEEL_CLEARANCE_M + WF.BERTH_MARGIN_FLOOR_M
    inner = WF.VESSELS[vessel]["hull_w"] + 2 * 0.75
    bed = A.Bed.applied(lambda x, z: surf.at(x, z)[0], "seed-scoped measured generated Heightmap")
    rejected = {"road": 0, "approach": 0, "water": 0, "hull": 0, "support": 0,
                "aim_evaluations": 0}
    notes = {} if search_notes is None else search_notes
    levels = (DECK_Y,)
    if native_writer:
        from road_requirements import ground_grade_refusal, measure_ground_grade
        build_preview = native_preview

        def checked_preview(**query):
            result = build_preview(**query)
            if result is None:
                return None
            record = result["native_approach"]
            why = ground_grade_refusal(measure_ground_grade(record), requirement["cls"])
            if why is not None:
                notes["road_grade"] = f"{record['id']}: {why}"
                return None
            return result

        # Put the authored-grade check inside the contact receipt so that
        # resumption does not replay a physically rejected road proposal.
        native_preview = checked_preview

        # Only the prospective dock datum varies. The native constructor
        # still holds any already owned source bank or pad handoff.
        floor = W.WATER_LEVEL + route.ROAD_FREEBOARD_M
        if floor > DECK_Y:
            owned_source = (node.get("level_y") is not None or node.get("crossing")
                            or node.get("source_footprint"))
            levels = (DECK_Y, floor) if owned_source else (floor, DECK_Y)
    road_cache = {}
    from shore_rays import ShoreRays
    checkpoint_roots = getattr(progress, "search_roots", None)
    checkpoint_lengths = None
    resumable = resume_scope is not None and checkpoint_roots is not None and surface is None

    def ordered(phase):
        roots = zip(candidates, reachable)
        if not resumable:
            return enumerate(roots, 1)
        return checkpoint_roots([resume_scope, requirement, node, anchor, fld.id,
                                 [site["occupied_bounds"] for site in occupied], phase],
                                roots, rejected, notes)

    if resumable:
        checkpoint_contact = getattr(progress, "preview_contact", None)
        checkpoint_lengths = getattr(progress, "search_lengths", None)
        if checkpoint_contact is not None and native_writer:
            from functools import partial
            native_preview = partial(checkpoint_contact, native_preview)
    if (native_writer and source_approaches and requirement["kind"] == "jetty"
            and ferry_coast is None and (datum := _station_datum(node, pad_keepouts)) is not None):
        passes = _station_passes(ordered, source_approaches, width,
                                 route.GRADE[requirement["cls"]], datum)
    else:
        passes = ((i, pair, source_approaches) for i, pair in ordered("complete"))
    for root_index, (root, reached), exits in passes:
        if not reached:
            rejected["road"] += 1
            continue
        # Jetty station zero straddles the root at every heading. A slip
        # uses offset fingers, so only judge it by the actual pieces below.
        if occupied and requirement["kind"] != "slip" and any(
                left < root[0] < right and bottom < root[1] < top
                for left, right, bottom, top in (s["occupied_bounds"] for s in occupied)):
            rejected["hull"] += 1
            continue
        rays = (ShoreRays(surf, root, A._unit, W.WATER_LEVEL,
                          batch=surf.sample_points)
                if type(surf) is GeneratedSurface else None)
        # The fixed landing does not change with jetty length. Share only
        # within this immutable generated root, never across custom/live reads.
        landing_cache = {} if rays is not None else None
        level_cache = {}

        def landing_levels(bearing):
            if not native_writer:
                return levels
            if rays is None:
                return _landing_levels(surf, root, bearing, width, levels)
            if bearing not in level_cache:
                level_cache[bearing] = tuple(_landing_levels(surf, root, bearing, width, levels))
            return level_cache[bearing]

        lengths = range(24 if requirement["kind"] in ("slip", "harbour") else 20, 98, 2)
        if rays is not None and checkpoint_lengths is not None:
            lengths = checkpoint_lengths(lengths, rejected, notes)
        for length in lengths:
            if rays is not None:
                aims = rays.aims(length, need)
                rejected["water"] += 72 - len(aims)
            else:
                # Custom/live surfaces keep their original sampling semantics.
                aims = []
                for bearing in range(0, 360, 5):
                    ux, uz = A._unit(bearing)
                    hs = [surf.at(root[0] + ux * t, root[1] + uz * t)[0]
                          for t in range(length + 1)]
                    wet = [h < W.WATER_LEVEL for h in hs]
                    if not all(wet[len(wet) // 2:]) or W.WATER_LEVEL - hs[-1] < need:
                        rejected["water"] += 1
                        continue
                    score = sum(wet) / len(wet) * 10 + min(W.WATER_LEVEL - hs[-1], 8)
                    aims.append((-score, bearing))
            rejected["aim_evaluations"] += 72
            if progress is not None:
                progress({"requirement_id": requirement["id"], "phase": "search",
                    "root_index": root_index, "root_total": len(candidates),
                    "root": list(root), "length": length, "bearing": None,
                    "elapsed_seconds": round(time.monotonic() - started, 1),
                    "counters": rejected})
            for bearing, level in ((b, y) for _, b in sorted(aims) for y in landing_levels(b)):
                if progress is not None:
                    progress({"requirement_id": requirement["id"], "phase": "search",
                        "root_index": root_index, "root_total": len(candidates),
                        "root": list(root), "length": length, "bearing": bearing,
                        "vessel": vessel,
                        "elapsed_seconds": round(time.monotonic() - started, 1),
                        "counters": rejected})
                landing_key = bearing, level
                landing_ok = None if landing_cache is None else landing_cache.get(landing_key)
                if landing_ok is None:
                    landing_ok = approach(surf, root, bearing, width, level_y=level)
                    if landing_cache is not None:
                        landing_cache[landing_key] = landing_ok
                if not landing_ok:
                    rejected["approach"] += 1
                    continue
                key = root, bearing, level, exits is source_approaches
                if key in road_cache and road_cache[key] is None:
                    rejected["road"] += 1
                    continue
                # A fully measured berth refusal cannot be rescued by a road.
                # Leave unread or live hulls in the original road-first order.
                measured_hull = rays is not None and key not in road_cache
                if measured_hull:
                    bx, bz = _boat_pose(root, bearing, length, requirement["kind"], width, vessel)
                    try:
                        depths = surf.hull_depths(bearing, bx, bz, vessel)
                    except MissingGeneratedCoverage:
                        measured_hull = False
                    else:
                        if depths and not (depths[2] and depths[3] and depths[0] >= need):
                            rejected["hull"] += 1
                            continue
                geometry = dict(requirement, root=list(root), bearing=float(bearing),
                                length_m=float(length), inner_width_m=inner)
                structure = None
                bounds = None
                try:
                    if measured_hull and depths:
                        # No road can recover this fixed design's measured
                        # seating or support. Missing dock samples are not a
                        # result; in that case retain the road-first check.
                        try:
                            structure = select_foundation(geometry, bed, level_y=level)
                        except MissingGeneratedCoverage:
                            pass
                        if occupied and structure is not None:
                            bounds = occupied_bounds(structure[1], dict(
                                prefab=vessel, x=bx, z=bz, yaw=float(bearing)))
                            if not clears_sites({"occupied_bounds": bounds}, occupied):
                                rejected["hull"] += 1
                                continue
                    if key not in road_cache:
                        road_cache[key] = road_preview(
                            graph, surf, node, root, bearing, width, level_y=level,
                            source_approaches=exits,
                            native_preview=native_preview, source_id=anchor_id,
                            terminal_id=requirement.get("node"))
                    if road_cache[key] is None:
                        rejected["road"] += 1
                        continue
                    if not measured_hull:
                        bx, bz = _boat_pose(root, bearing, length, requirement["kind"], width, vessel)
                        depths = surf.hull_depths(bearing, bx, bz, vessel)
                    if not (depths and depths[2] and depths[3] and depths[0] >= need):
                        rejected["hull"] += 1
                        continue
                    if structure is None:
                        structure = select_foundation(geometry, bed, level_y=level)
                    pile_prefab, pieces, verdict = structure
                except FoundationRefusal as exc:
                    rejected["support"] += 1
                    notes["foundation"] = str(exc)
                    continue
                candidate = dict(requirement, root=list(root), bearing=float(bearing),
                            length_m=float(length), inner_width_m=inner,
                            pile_prefab=pile_prefab,
                            island=node["island"], patch=fld.id,
                            measurement_patch=fld.id,
                            arrive_bearing_deg=(bearing + 180) % 360,
                            width_m=width, boat=dict(prefab=vessel, x=bx, z=bz,
                                y=W.WATER_LEVEL, yaw=float(bearing),
                                berth_depth_m=depths[0], deep_enough=True,
                                hull_samples=depths[3], connected=True,
                                bed_y=surf.at(bx, bz)[0]),
                            structural=verdict, anchor_xz=list(anchor),
                            why=f"seed-derived {requirement['kind']} serving generated {anchor_id}; measured component, reciprocal road approach, full hull and structural support",
                            sign_text=f"{requirement['id']} - {anchor_id}",
                            aim=dict(root=list(root), bearing=float(bearing),
                                     root_ground_y=surf.at(*root)[0]))
                from shore_solids import boat_clearance
                clearance = boat_clearance(pieces, candidate["boat"],
                                           hulls=WF.measured_hulls(surf))
                if not clearance["ok"]:
                    rejected["hull"] += 1
                    notes["boat"] = str(dict(pile_prefab=pile_prefab, boat_clearance=clearance))
                    continue
                candidate["boat_clearance"] = clearance
                candidate["road_preview"] = road_cache[key]
                candidate["occupied_bounds"] = bounds or occupied_bounds(pieces, candidate["boat"])
                if bounds is None and not clears_sites(candidate, occupied):
                    rejected["hull"] += 1
                    continue
                candidate.update(rail_metadata(pieces))
                if complete is not None:
                    candidate["rendered_component"] = complete.at(*root)
                    candidate["rendered_identity_patch"] = complete.field.id
                if source_contact is not None:
                    candidate["source_contact"] = source_contact
                if accept is not None and not accept(candidate):
                    continue
                return candidate
    raise ShoreSearchRefusal(f"REFUSING {requirement['id']}: all {len(candidates)} measured shore candidates fail production road/approach/water/hull/support criteria: {rejected}; required site remains unmet"
                     + (f"\nLast road-grade refusal: {notes['road_grade']}"
                        if "road_grade" in notes else "")
                     + (f"\nLast foundation refusal: {notes['foundation']}"
                        if "foundation" in notes else "")
                     + (f"\nLast structure/hull refusal: {notes['boat']}"
                        if "boat" in notes else ""))


def derive(nodes, fields, *, ferry_search, complete, progress=None,
           native_preview=None, pad_keepouts=None):
    from shore_transport import solve_pair
    if native_preview is None:
        from shore_road_preview import NativeShorePreview
        native_preview = NativeShorePreview(native_writer=True, pad_keepouts=pad_keepouts)
    completed = progress.load_completed() if progress is not None else {}
    # The checkpoint binds the search inputs, not the physical validity of its
    # payload. Check the emitted roads before cached sites constrain later
    # searches or become the producer's published sites.
    if completed:
        try:
            for requirement in REQUIREMENTS:
                if requirement["node"] == "ferry-east":
                    for site in completed.get("ferry-east-isle", ()):
                        _require_site_road(site, requirement["cls"])
                elif requirement["id"] in completed:
                    _require_site_road(completed[requirement["id"]], requirement["cls"])
        except ValueError as exc:
            raise ShoreSearchRefusal(f"REFUSING invalid completed shore checkpoint: {exc}") from exc
    sites = []
    for requirement in REQUIREMENTS:
        if requirement["node"] == "ferry-east":
            continue
        site = completed.get(requirement["id"])
        if site is None:
            site = solve_site(requirement, nodes, fields, complete=complete,
                occupied=sites,
                progress=progress, native_preview=native_preview,
                pad_keepouts=pad_keepouts, resume_scope="ordinary-shore")
            if progress is not None:
                progress.complete_requirement(requirement["id"], site)
        elif (site.get("id") != requirement["id"]
              or not site.get("structural", {}).get("ok")
              or not clears_sites(site, sites)):
            raise SystemExit(f"REFUSING invalid completed shore checkpoint: {requirement['id']}")
        sites.append(site)
    pair = completed.get("ferry-east-isle")
    if pair is None:
        pair = solve_pair(nodes, fields, ferry_search, complete, occupied=sites,
                          progress=progress, native_preview=native_preview,
                          pad_keepouts=pad_keepouts)
        require_pairs(sites + pair)
        if progress is not None:
            progress.complete_requirement("ferry-east-isle", pair)
    sites.extend(pair)
    require_pairs(sites)
    return sites


def deck_level(site):
    """The measured shore road's held datum, not the generic crossing datum."""
    preview = site.get("road_preview") or {}
    level = preview.get("arrival_level_y")
    if type(level) not in (float, int) or not math.isfinite(level) or level <= W.WATER_LEVEL:
        raise ValueError(f"{site['id']}: missing or invalid measured shore-deck datum")
    return float(level)


def _require_site_road(site, road_class):
    from profile_contract import NativeProfileModelError, read_native_profile_model
    from road_requirements import ground_grade_refusal, measure_ground_grade
    deck_level(site)
    record = site["road_preview"].get("native_approach") or {}
    why = ground_grade_refusal(measure_ground_grade(record), road_class)
    if why is not None:
        raise ValueError(f"{site['id']}: {why}")
    try:
        read_native_profile_model(record)
    except NativeProfileModelError as exc:
        raise ValueError(f"{site['id']}: {exc}") from exc


def road_nodes(sites):
    out = {s["node"]: dict(xz=tuple(s["root"]), island=s["island"], patch=s["patch"],
        measurement_patch=s["measurement_patch"],
        pile_prefab=s.get("pile_prefab", "wood_pole_log_4"),
        kind="waterfront_terminal", owner="Crossings", level_y=deck_level(s),
        arrive_bearing_deg=s["arrive_bearing_deg"], jetty_bearing_deg=s["bearing"],
        ribbon_width_m=s["width_m"], keep_clear=[], provenance=s["why"], why=s["why"])
        for s in sites}
    for site in sites:
        preview = site.get("road_preview", {}).get("native_approach", {})
        handoff = preview.get("preflight_scope", {}).get("source_handoff")
        if handoff and handoff.get("street"):
            out[site["node"]]["street_handoff"] = handoff
        if site.get("access_anchor"):
            anchor = dict(site["access_anchor"])
            nid = anchor.pop("node")
            anchor["xz"] = tuple(anchor["xz"])
            anchor["provenance"] = "measured inland road seat of the paired destination's actual landcomponent"
            out[nid] = anchor
    return out


def require_pairs(sites):
    by_id = {s.get("id"): s for s in sites}
    requirement = FERRY_REQUIREMENT
    source = by_id.get(requirement["a"], {})
    destination = by_id.get(requirement["b"], {})
    pair = source.get("pair_requirement") or {}
    measurement = pair.get("measurement")
    route = pair.get("sea_route")
    boats = [site.get("boat") or {} for site in (source, destination)]
    endpoints = [[boat.get("x"), boat.get("z")] for boat in boats]
    # The receipt measures the route with the actual boat position at each end.
    keys = ("id", "a", "b")
    if (source.get("node") != "ferry-east" or destination.get("node") != requirement["b"]
            or any(pair.get(key) != requirement[key] for key in keys)
            or pair.get("status") != "measured"
            or not isinstance(route, list) or len(route) < 2
            or not isinstance(measurement, dict)
            or any(measurement.get(key) != pair[key] for key in keys)
            or measurement.get("vessel") not in WF.VESSELS
            or any(boat.get("prefab") != measurement["vessel"] for boat in boats)
            or any(None in point for point in endpoints)
            or measurement.get("waypoints") != [endpoints[0], *route, endpoints[1]]):
        raise SystemExit(f"REFUSING waterfront construction: required paired dock+boat transport remains unmet: {pair or FERRY_REQUIREMENT}; no portal-only substitution or one-ended ferry is authorized")


def _resume_regressions(plan):
    """Exercise the REAL native matcher on emitted geometry; fake only live I/O."""
    import copy
    import hashlib
    from types import SimpleNamespace
    import north_transport as NT
    from ledger import replay as R
    rows = [row for op in plan["ops"] for row in R.north_spawn_rows(op["wire"])]
    class Census:
        def __init__(self, rows):
            self.rows = copy.deepcopy(rows)
        def within(self, prefab, x, z, radius):
            return [(i, row) for i, row in enumerate(self.rows)
                    if row["prefab"] == prefab and math.hypot(row["pos"][0]-x, row["pos"][2]-z) <= radius+0.01]
        def count(self, prefab, x, z, radius):
            return len(self.within(prefab, x, z, radius)), "constructed census"
    def detailed(server, prefab, x, y, z, radius, *, strict=False):
        lines = [f"Id: 0:{i+1} -Prefab: {row['prefab']} Position: ({' '.join(map(str, row['pos']))}) Rotation: ({' '.join(map(str, row['rot']))})"
                 for i, row in server.within(prefab, x, z, radius)]
        return "\n".join(lines), 1, []
    def present(server, rec):
        p = rec["params"]
        return bool(server.within(p["prefab"], p["pos"][0], p["pos"][2],
                                  p["guard_radius_m"])), {}
    old = R.bounded_detailed, R.already_present
    R.bounded_detailed, R.already_present = detailed, present
    try:
        server = Census(rows)
        builder = SimpleNamespace(srv=server,
            blob=lambda data, **kwargs: hashlib.sha256(data).hexdigest())
        assert all(not op["params"].get("plan_ref") for op in plan["ops"])
        assert NT.reconciled_operations(builder, plan) == [], "modern standing deck was resent without a legacy op_key"
        server.rows.pop(0)
        pending = NT.reconciled_operations(builder, plan)
        assert len(pending) == 1 and pending[0]["wire"] == [plan["ops"][0]["wire"][0]]
    finally:
        R.bounded_detailed, R.already_present = old


def selftest():
    """Constructed geometry regressions; no save, field file or world execution."""
    class Plane:
        def __init__(self, fn):
            self.fn = fn
        def at(self, x, z):
            h = self.fn(x, z)
            return h, h, 0.0
    assert approach(Plane(lambda x, z: DECK_Y + max(0, -z) * 0.1), (0, 0), 0, 4)
    assert not approach(Plane(lambda x, z: DECK_Y + max(0, -z) * 0.4), (0, 0), 0, 4)
    assert not approach(Plane(lambda x, z: 29 if abs(x) > 1 else DECK_Y), (0, 0), 0, 4)
    assert not approach(Plane(lambda x, z: DECK_Y + 1.336), (0, 0), 0, 4)
    # A complete component-labelled field: the closest opposite-bank shore is
    # not a candidate of the source component, and south means actual south.
    n = 1400
    ax = np.arange(n) - n / 2
    xx, zz = np.meshgrid(ax, ax)
    heights = np.where((xx >= -40) & (xx <= 40) & (abs(zz) < 100), DECK_Y, 20.0)
    heights[(xx >= 50) & (xx <= 60) & (abs(zz) < 100)] = DECK_Y
    fld = W.Field("constructed", -0.5, -0.5, n / 2, 1, n, heights,
                  np.ones((n, n), dtype=np.uint8))
    candidates, _ = _shore_candidates(
        fld, (0, 0), landing_half_m=route.footprint_half_m(4.), south=True)
    assert candidates and all(x <= 40 and z < 0 for x, z in candidates)
    try:
        _coverage(fld, (600, 0))
    except SystemExit as exc:
        assert "complete" in str(exc)
    else:
        raise AssertionError("clipped survey accepted")
    try:
        require_pairs([dict(pair_requirement=dict(id="ferry-east-isle", status="unmet"))])
    except SystemExit as exc:
        assert "paired dock+boat" in str(exc)
    else:
        raise AssertionError("unmet named ferry silently removed")
    # Real router, rendered sampler, hull footprint and assembled pile/deck
    # support on a constructed coast. Only the fixture's absent POIs are
    # injected; no fake road/hull/support verdict participates.
    def fixture_graph(field, cls):
        corr = route.Corridor(field, cell_m=4.0, grade_max=route.GRADE[cls])
        return geography.RoadGraph(field, cls=cls,
            forbid=np.zeros((corr.m, corr.m), dtype=bool))

    # Two dry road tongues meet real berths; their wider support columns
    # reach seabed outside the tongues. The second berth lets a wet-centre
    # source reach a different six-metre landing, not its own short cap.
    # Elevated inland soil is not another level landing or a buried pier.
    def coast(fid, half):
        n = int(half * 2)
        ax = -half + 0.5 + np.arange(n)
        xx, zz = np.meshgrid(ax, ax)
        radius = route.footprint_half_m(4.)
        dx = np.minimum(abs(xx), abs(xx - 30.))
        tongue = DECK_Y - 0.8 * np.maximum(dx - (radius + 1.), 0.)
        cap = DECK_Y - 0.8 * np.maximum(np.hypot(dx, zz) - radius, 0.)
        h = np.maximum(25., np.where(zz <= -BANK_LEVEL_M,
            DECK_Y + 0.1 * (-zz - BANK_LEVEL_M),
            np.where(zz <= 0., tongue, cap)))
        return W.Field(fid, 0, 0, half, 1, n, h.astype(np.float32),
                       np.ones((n, n), dtype=np.uint8))
    fields = {"trunk-primary": coast("trunk-primary", 200.5),
              "shore-trunk-primary": coast("shore-trunk-primary", 800.5)}
    requirement = dict(next(r for r in REQUIREMENTS if r["node"] == "dock-stathub"))
    nodes = {"stathub": dict(xz=(0, -40), patch="trunk-primary", island="spawn")}
    from shore_road_preview import NativeShorePreview
    native_preview = NativeShorePreview()
    first = solve_site(requirement, nodes, fields, graph_factory=fixture_graph,
                       native_preview=native_preview)
    # A rooted town may already publish the expanded measured routing frame.
    # Changing the frame label must not request a nonexistent second expansion.
    expanded_nodes = {"stathub": dict(nodes["stathub"],
                                      patch="shore-trunk-primary")}
    expanded = solve_site(requirement, expanded_nodes, fields,
                          graph_factory=fixture_graph, native_preview=native_preview)
    assert (expanded["root"], expanded["bearing"], expanded["length_m"]) == (
        first["root"], first["bearing"], first["length_m"])
    assert expanded["structural"]["ok"]
    # An over-water installation is served from dry samples in the router's
    # allowed source cell, whose own centre can also be submerged.
    from shore_connectivity import CompleteLand
    complete = CompleteLand(fields["shore-trunk-primary"], 750.0)
    water_nodes = {"stathub": dict(nodes["stathub"], xz=(0.0, 4.0))}
    assert complete.at(*water_nodes["stathub"]["xz"]) == 0
    served = solve_site(requirement, water_nodes, fields,
                        graph_factory=fixture_graph, complete=complete,
                        native_preview=native_preview)
    assert served["rendered_component"] == complete.at(0.0, -40.0) != 0
    assert served["structural"]["ok"]
    # A raised patch under the first jetty's bent is a real seating refusal,
    # not failure of the named shore requirement: search must try alternatives.
    from dataclasses import replace
    obstructed = {}
    ux, uz = A._unit(first["bearing"])
    for key, source in fields.items():
        xs = source.world_x(np.arange(source.n))[None, :]
        zs = source.world_z(np.arange(source.n))[:, None]
        h = source.heights.copy()
        dx, dz = xs - first["root"][0], zs - first["root"][1]
        along, lateral = dx * ux + dz * uz, dx * uz - dz * ux
        h[(abs(lateral) <= requirement["width_tiles"] + 1)
          & (along >= 2) & (along <= 6)] = DECK_Y + 0.4
        obstructed[key] = replace(source, heights=h)
    obstruction = GeneratedSurface(obstructed)
    bed = A.Bed.applied(lambda x, z: obstruction.at(x, z)[0], "raised shore bent")
    try:
        A.jetty(tuple(first["root"]), first["bearing"], first["length_m"],
                DECK_Y, bed, width_tiles=requirement["width_tiles"])
    except SystemExit as exc:
        assert "seating re-test" in str(exc)
    else:
        raise AssertionError("constructed shore did not reject its buried jetty")
    alternative = solve_site(requirement, nodes, obstructed,
                             graph_factory=fixture_graph, native_preview=native_preview)
    assert alternative["structural"]["ok"]
    assert (alternative["root"], alternative["bearing"]) != (
        first["root"], first["bearing"])
    nodes["stathub"]["xz"] = (100, -40)
    second = solve_site(requirement, nodes, fields, graph_factory=fixture_graph,
                        native_preview=native_preview)
    assert first["root"] != second["root"]
    assert first["structural"]["ok"] and first["boat"]["connected"]
    assert first["boat"]["berth_depth_m"] >= (
        WF.VESSELS[VESSEL]["draught_m"] + WF.KEEL_CLEARANCE_M + WF.BERTH_MARGIN_FLOOR_M)
    assert not clears_sites(first, [first]) and clears_sites(second, [first])
    from shore_build import plan_site
    planned = plan_site(first, GeneratedSurface(fields))
    assert not any(op["op"] == "terrain_write" for op in planned["ops"])
    # Coarse values may nominate survey scope; they cannot become final geometry.
    bad = {"trunk-primary": fields["trunk-primary"]}
    try:
        solve_site(requirement, nodes, bad, graph_factory=fixture_graph,
                   native_preview=native_preview)
    except SystemExit:
        pass
    else:
        raise AssertionError("missing fine shore survey accepted")
    try:
        solve_site(dict(requirement, survey_patch="unread-explicit-survey"),
                   nodes, fields, graph_factory=fixture_graph,
                   native_preview=native_preview)
    except SystemExit:
        pass
    else:
        raise AssertionError("an explicit unread survey fell back to another frame")
    original = worldseed.Window("trunk-primary", 0, 0, 200.5, 1, "constructed")
    requests = request_windows((original,))
    assert requests[0] == original and requests[1].fid == "shore-trunk-primary"
    assert requests[1].half - original.half == SEARCH_RADIUS_M + FOOTPRINT_MARGIN_M
    preview_graph = fixture_graph(F.Field(
        fields["trunk-primary"].id, 0, 0, 200.5, 1, 401,
        fields["trunk-primary"].heights, fields["trunk-primary"].biomes), "spur")
    too_short = dict(xz=(0.0, -9.0), level_y=DECK_Y+3.625)
    assert road_preview(preview_graph, GeneratedSurface(fields), too_short,
                        (0.0, 0.0), 0.0, 4.0) is None
    from shore_transport import selftest as transport_selftest
    assert transport_selftest() == 0
    from shore_connectivity import selftest as connectivity_selftest
    assert connectivity_selftest() == 0
    _resume_regressions(planned)
    assert first["rail_from"] in first["rail_post_prefabs"]
    assert WF.fabric_save_anchor([]) is None
    assert WF.fabric_save_anchor(planned["ops"])["params"]["prefab"] == first["boat"]["prefab"]
    # Source lies in the original core; its only genuine shore lies OUTSIDE it
    # but INSIDE the promised measured shore envelope. No graph stitching.
    wide = fields["shore-trunk-primary"]
    zrows = wide.world_z(np.arange(wide.n))[:, None]
    shifted_h = np.broadcast_to(np.where(zrows <= 300,
        DECK_Y+(300-zrows)*0.1, np.maximum(25.0, DECK_Y-(zrows-300)*0.8)).astype(np.float32),
        wide.heights.shape).copy()
    wide = replace(wide, heights=shifted_h)
    clipped = replace(fields["trunk-primary"], heights=shifted_h[600:1001, 600:1001])
    outside = solve_site(requirement,
        {"stathub": dict(xz=(0, 140), patch="trunk-primary", island="spawn")},
        {"trunk-primary": clipped, "shore-trunk-primary": wide},
        graph_factory=fixture_graph, native_preview=native_preview)
    assert not clipped.contains(*outside["root"])
    assert outside["patch"] == outside["measurement_patch"] == wide.id
    assert wide.contains(*outside["anchor_xz"]) and wide.contains(*outside["root"])
    print("shore geometry regressions passed")
    return 0


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("op", choices=("produce", "selftest"))
    ap.add_argument("--field")
    worldseed.add_arguments(ap)
    args = ap.parse_args(argv)
    if args.op == "selftest":
        return selftest()
    worldseed.apply(args)
    if not args.field:
        ap.error("produce requires the existing pipeline --field")
    produce(args.field)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
