"""Constructed physical-query work invariant; not measured-world evidence."""
import numpy as np
import field as fieldmod
from geography import RoadGraph
from crossing_physical import PhysicalFields


def empty_bank_cases():
    class CountedFields(PhysicalFields):
        def vertex(self, x, z):
            self.vertex_reads += 1
            return super().vertex(x, z)

    fine = fieldmod.Field('constructed-empty-bank', 0.0, 0.0, 512.5, 1.0, 1025,
        np.full((1025,1025),40.0,dtype=np.float32),
        np.ones((1025,1025),dtype=np.uint8))
    graphs = []
    for n in (9, 17, 25):
        coarse = fieldmod.Field('constructed-goals', 0.0, 0.0, n*8.0, 16.0, n,
            np.full((n,n),40.0,dtype=np.float32),np.ones((n,n),dtype=np.uint8))
        graphs.append(RoadGraph(coarse,forbid=np.zeros((n,n),dtype=bool)))
    outcomes = []
    for far in graphs:
        physical = CountedFields({fine.id:fine},
            {'constructed':True,'surface':'heightmap'},keepout_discs=())
        physical.vertex_reads = 0
        physical.bind_approach_graphs(graphs[0],far)
        proof = physical.candidate({'id':'constructed-empty-bank'},
            {'xz':[0.0,-2.0]},{'xz':[0.0,22.0]},30.6)
        outcomes.append((proof, physical.vertex_reads))
    # The tiny far component may now exhaust first. Above that scheduling
    # cap the same near-side refusal must do the same work on either island.
    tiny, a, b = outcomes
    return [dict(case='empty_bank_cannot_multiply_work_by_opposite_island_size',
        small_vertex_reads=a[1],large_vertex_reads=b[1],
        tiny_vertex_reads=tiny[1],
        near_refusals=a[0]['banks'][0].get('refusal_counts'),
        matches_expected=all(p['status']=='refused' and p['near_paths']==0
            and p['routed_pairs_tested']==0 for p,_ in outcomes)
            and tiny[1] <= a[1] == b[1])]
