"""Constructed sampler boundaries and query-work regressions; not world evidence."""
from __future__ import annotations

import numpy as np

import field as fieldmod
from crossing_physical import PhysicalFields, CoverageError


def _field(name, x0, z0, n, cls=fieldmod.Field):
    z, x = np.mgrid[z0:z0+n, x0:x0+n]
    return cls(name, x0+(n-1)/2, z0+(n-1)/2, n/2, 1.0, n,
               (40.0+0.25*x+0.5*z).astype(np.float32),
               np.ones((n, n), dtype=np.uint8))


def _physical(*fields):
    return PhysicalFields({f.id: f for f in fields},
                          {"constructed": True}, keepout_discs=())


def _query_work():
    """Geometry reads measure work, without a machine-dependent time limit."""
    reads = [0]

    class CountedField(fieldmod.Field):
        @property
        def x0(self):
            reads[0] += 1
            return super().x0

        @property
        def z0(self):
            reads[0] += 1
            return super().z0

    def work(unrelated):
        fields = [_field("local", -1, -1, 3, CountedField)]
        for k in range(unrelated):
            fields.append(_field(f"remote-{k}", 1024+64*(k % 64),
                                 1024+64*(k // 64), 3, CountedField))
        physical = _physical(*fields)
        reads[0] = 0  # Index construction may inspect every immutable frame.
        height = physical.generated(0.25, 0.5)
        covered = physical.contains(0.25, 0.5)
        return height, covered, reads[0]

    small, large = work(0), work(512)
    return {"case": "unrelated_windows_do_not_multiply_query_work",
            "small_geometry_reads": small[2], "large_geometry_reads": large[2],
            "matches_expected": (small[:2] == large[:2] == (40.3125, True)
                                 and large[2] <= small[2]+16)}


def _overlap_interpolation():
    physical = _physical(_field("world", -64, -64, 129),
                         _field("edge", 64, -1, 3))
    point = (64.5, -0.25)
    height = physical.generated(*point)
    return {"case": "bilinear_corners_can_cross_a_window_and_tile_boundary",
            "height": height,
            "matches_expected": height == 56.0 and physical.contains(*point)}


def _changed_overlap(nonfinite):
    world, edge = _field("world", -64, -64, 129), _field("edge", 64, -1, 3)
    physical = _physical(world, edge)
    initial = physical.vertex(64, 0)
    edge.h[1, 0] = np.nan if nonfinite else edge.h[1, 0]+1.0
    refused = False
    try:
        physical.vertex(64, 0)
    except CoverageError:
        refused = True
    return {"case": "nonfinite_overlap_refuses" if nonfinite else
                    "a_changed_overlap_cannot_hide_behind_a_cached_height",
            "matches_expected": initial == 56.0 and refused}


def _hole():
    physical = _physical(_field("corner-a", 0, 0, 1),
                         _field("corner-b", 1, 1, 1))
    covered = physical.contains(0.5, 0.5)
    refused = False
    try:
        physical.generated(0.5, 0.5)
    except CoverageError:
        refused = True
    return {"case": "shared_tile_membership_does_not_fill_unread_corners",
            "matches_expected": not covered and refused}


def _negative_boundary():
    physical = _physical(_field("negative-edge", -64, -1, 3))
    height = physical.vertex(-64.0-0.5e-6, 0)
    refused = False
    try:
        physical.vertex(-64.0-2e-6, 0)
    except CoverageError:
        refused = True
    return {"case": "negative_tile_edge_preserves_native_vertex_tolerance",
            "matches_expected": height == 24.0 and refused}


def _zone_patch_fields():
    import ribbon

    base = _field("base", -96, -32, 65)
    edge = _field("edge", -96, -32, 2)
    base.h[1, 1] = edge.h[1, 1] = -0.0
    physical = _physical(base, edge)
    baseline = ribbon._flat_patch(-1, 0, physical.vertex)
    batch = physical.patches([(-1, 0)])["z_-1_0"]
    same_bits = np.array_equal(np.asarray(batch.heights).view(np.uint64),
                               np.asarray(baseline.heights).view(np.uint64))
    edge.h[0, 1] += 0.5
    base.h[1, 0] = np.nan
    physical = _physical(base, edge)
    first_error = "overlapping Heightmaps disagree at (-95.0, -32.0): [0.25, 0.75]"
    try:
        physical.patches([(-1, 0)])
    except CoverageError as exc:
        first_error_preserved = str(exc) == first_error
    else:
        first_error_preserved = False
    return {"case": "native_zone_patch_keeps_signed_zero_and_first_coverage_error",
            "matches_expected": batch == baseline and same_bits and first_error_preserved}


def sampling_cases():
    return [_query_work(), _overlap_interpolation(), _changed_overlap(False),
            _changed_overlap(True), _hole(), _negative_boundary(), _zone_patch_fields()]
