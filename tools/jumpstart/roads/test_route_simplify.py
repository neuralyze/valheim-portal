"""Road polyline simplification must preserve native corner decisions."""
import unittest

from route import simplify


class RoadSimplificationTests(unittest.TestCase):
    def test_long_alternating_route_keeps_every_corner(self):
        nodes = [(float(i), float(i % 2)) for i in range(1400)]
        self.assertEqual(simplify(nodes, tol_m=.1), nodes)

    def test_tolerance_boundary_and_closed_path(self):
        nodes = [(0., 0.), (1., 1.), (2., 0.)]
        self.assertEqual(simplify(nodes, tol_m=1.), [nodes[0], nodes[-1]])
        self.assertEqual(simplify(nodes, tol_m=.999), nodes)
        loop = [(0., 0.), (1., 0.), (0., 0.), (0., 1.), (0., 0.)]
        self.assertEqual(simplify(loop, tol_m=.25), loop)
