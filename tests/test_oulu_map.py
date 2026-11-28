import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from shapely.geometry import LineString, Point

spec = spec_from_file_location(
    'build_oulu_map', Path(__file__).resolve().parents[1] / 'scripts' / 'build-oulu-map.py')
oulu_map = module_from_spec(spec)
spec.loader.exec_module(oulu_map)


class FootwaySupport(unittest.TestCase):
    def test_drops_both_a_partial_match_and_an_isolated_parallel_way(self):
        partial = LineString([(0, 0), (35, 0)])
        isolated = LineString([(0, 100), (74, 100)])
        originals = {1: LineString([(0, 0), (35, 0), (35, 80)]), 2: isolated}
        self.assertEqual(oulu_map.unsupported_footways({1: [partial], 2: [isolated]}, originals, []), {1, 2})

    def test_keeps_a_curve_attached_to_a_sidewalk_and_a_crossing(self):
        street = LineString([(-90, 0), (0, 0)])
        curve = LineString([(0, 0), (10, 0), (10, 20)])
        crossing = LineString([(10, 20), (20, 20)])
        matched = LineString([(0, 0), (10, 0)])
        runs = {1: [street], 2: [matched]}
        originals = {1: street, 2: curve}
        self.assertEqual(oulu_map.unsupported_footways(runs, originals, [crossing]), set())
        self.assertEqual(oulu_map.unsupported_footways(runs, originals, []), {2})

    def test_keeps_contiguous_short_ways_without_a_required_tag(self):
        first = LineString([(0, 0), (42, 0)])
        second = LineString([(42, 0), (84, 0)])
        runs = {1: [first], 2: [second]}
        self.assertEqual(oulu_map.unsupported_footways(runs, {1: first, 2: second}, []), set())

    def test_short_bus_stop_link_needs_the_cycleway_at_the_other_end(self):
        access = LineString([(0, 0), (12, 0)])
        stop = Point(0, 2)
        cycleway = LineString([(12, -20), (12, 20)])
        originals, runs = {1: access}, {1: [access]}
        links = oulu_map.bus_stop_links(originals, [cycleway], [stop])
        self.assertEqual(links, {1})
        self.assertEqual(oulu_map.unsupported_footways(runs, originals, [], links), set())
        self.assertEqual(oulu_map.bus_stop_links(originals, [], [stop]), set())
        self.assertEqual(oulu_map.bus_stop_links(originals, [cycleway], []), set())
        self.assertEqual(oulu_map.bus_stop_links(originals, [access], [stop]), set())
