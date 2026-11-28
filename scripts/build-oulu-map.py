"""Build the Oulu district map from official districts, Digiroad and the OSM review GPKG.

Use --filter-isolated-footways to reproduce the published filtered map.
"""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path

import fiona
import numpy as np
import osmium
from pyproj import Transformer
from shapely import (
    coverage_is_valid, coverage_simplify, distance, force_2d, get_coordinates, line_interpolate_point,
    line_locate_point, make_valid, points, total_bounds, transform, union_all,
)
from shapely.geometry import LineString, Point, mapping, shape
from shapely.ops import substring
from shapely.strtree import STRtree

ROAD_TYPES = {1, 2, 3, 4, 5, 6, 22}
CONTEXT_TYPES = ROAD_TYPES | {7, 10, 11, 13}
ROAD_SUPPLEMENT = Path(__file__).resolve().parents[1] / 'data/oulu-municipal-road-supplements.geojson'
SIDEWALK_LAYERS = ('jalkakaytavat_ajoratatagit', 'jalkakaytavat_erilliset',
                   'jalkakaytavat_erotellut')
MIN_ROADSIDE_SHARE = 0.60
MIN_STANDALONE_LENGTH_M = 80
NEARBY_SIDEWALK_M = 25
CONNECTION_TOLERANCE_M = 2
BUS_STOP_TOLERANCE_M = 6


def parts(geometry, kind):
    if geometry.is_empty:
        return
    if geometry.geom_type == kind:
        yield geometry
    elif hasattr(geometry, 'geoms'):
        for piece in geometry.geoms:
            yield from parts(piece, kind)


def read_districts(path, archive):
    districts = {}
    missing = {}
    with fiona.open(path) as layer:
        project = Transformer.from_crs(layer.crs, 3067, always_xy=True).transform
        for feature in layer:
            props = feature.properties
            name = props['Aj_kaupunginosa_nimi']
            if props['Aj_kaupunginosa_nro'] is None or not name:
                raise ValueError('Kaupunginosalta puuttuu tunnus tai nimi.')
            code = str(props['Aj_kaupunginosa_nro'])
            geometry = transform(force_2d(shape(feature.geometry)), project, interleaved=False)
            geometry = union_all(list(parts(make_valid(geometry), 'Polygon')))
            if geometry.is_empty:
                missing[code] = (name, props['Area'])
                continue
            if code in districts:
                old_name, old_geometry = districts[code]
                assert old_name == name
                geometry = old_geometry.union(geometry)
            districts[code] = (name, geometry)
    missing = {code: info for code, info in missing.items() if code not in districts}
    if missing:
        current = union_all([geometry for _, geometry in districts.values()])
        with fiona.open('zip://' + str(archive.resolve())) as layer:
            project = Transformer.from_crs(layer.crs, 3067, always_xy=True).transform
            for feature in layer:
                code = str(feature.properties['Aj_kaupung'])
                if code not in missing:
                    continue
                name, expected_area = missing[code]
                original = make_valid(shape(feature.geometry))
                assert abs(original.area - expected_area) / expected_area < .001
                geometry = transform(force_2d(original), project, interleaved=False)
                assert geometry.intersection(current).area / geometry.area < .001
                districts[code] = (name, geometry.difference(current))
        assert missing.keys() <= districts.keys()
    return sorted(districts.items(), key=lambda row: (row[1][0].casefold(), row[0])), missing


def read_roads(folder, supplement=ROAD_SUPPLEMENT):
    manifest = json.loads((folder / '564_manifest.json').read_text(encoding='utf-8'))
    roads, municipal, seen = [], [], set()

    def append_road(feature, in_scope):
        for line in parts(force_2d(shape(feature['geometry'])), 'LineString'):
            if line.length > 0:
                roads.append(line)
                municipal.append(in_scope)

    for page in manifest['pages']:
        raw = (folder / page['file']).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == page['sha256']
        batch = json.loads(raw)
        assert batch['crs']['properties']['name'].endswith('3067')
        assert batch['numberMatched'] == manifest['number_matched']
        assert len(batch['features']) == page['returned']
        for feature in batch['features']:
            props = feature['properties']
            link_id = props['link_id']
            assert link_id not in seen and props['kuntakoodi'] == 564
            assert props['hallinn_lk'] in {1, 2}
            seen.add(link_id)
            if props['link_tila'] != 3 or props['linkkityyp'] not in CONTEXT_TYPES:
                continue
            append_road(feature, props['hallinn_lk'] == 2 and props['linkkityyp'] in ROAD_TYPES)
    assert len(seen) == manifest['number_matched']
    # Digiroad supplies the geometries. The city’s maintenance map establishes scope.
    added = []
    if supplement is not None:
        verified = json.loads(supplement.read_text(encoding='utf-8'))
        assert verified['crs']['properties']['name'].endswith('3067')
        for feature in verified['features']:
            props = feature['properties']
            assert props['kuntakoodi'] == 564 and props['hallinn_lk'] == 3
            assert props['link_tila'] == 3 and props['linkkityyp'] in ROAD_TYPES
            if props['link_id'] in seen:
                continue
            append_road(feature, True)
            added.append(props['link_id'])
            seen.add(props['link_id'])
    return np.array(roads, dtype=object), np.array(municipal), added


def read_segments(path, step=3):
    """Split accepted sidewalk lines into short, locally directed pieces."""
    starts, ends, groups = [], [], []
    osm_ids, unmarked = [], set()
    for name in SIDEWALK_LAYERS:
        with fiona.open(path, layer=name) as source:
            assert source.crs.to_epsg() == 3067
            for feature in source:
                props = feature.properties
                osm_id = props['osm_id']
                if (name == 'jalkakaytavat_erilliset' and props['footway'] != 'sidewalk'
                        and json.loads(props['tags_json']).get('is_sidepath') != 'yes'):
                    unmarked.add(osm_id)
                for line in parts(shape(feature.geometry), 'LineString'):
                    group = len(osm_ids)
                    osm_ids.append(osm_id)
                    xy = np.asarray(line.coords)[:, :2]
                    for start, end in zip(xy[:-1], xy[1:]):
                        length = np.linalg.norm(end - start)
                        if length < .01:
                            continue
                        n = int(np.ceil(length / step))
                        knots = np.linspace(start, end, n + 1)
                        starts.extend(knots[:-1])
                        ends.extend(knots[1:])
                        groups.extend([group] * n)
    return np.array(starts), np.array(ends), np.array(groups), osm_ids, unmarked


def match_samples(roads, road_lengths, starts, ends):
    """Assign each piece to the best nearby aligned road."""
    middle = points((starts + ends) / 2)
    direction = ends - starts
    evidence_lengths = np.linalg.norm(direction, axis=1)
    direction /= evidence_lengths[:, None]
    sample, link = STRtree(roads).query(middle, predicate='dwithin', distance=22)
    candidates = roads[link]
    along = line_locate_point(candidates, middle[sample])
    tangent_start = line_interpolate_point(candidates, np.maximum(0, along - 3))
    tangent_end = line_interpolate_point(candidates, np.minimum(road_lengths[link], along + 3))
    tangent = get_coordinates(tangent_end) - get_coordinates(tangent_start)
    norm = np.linalg.norm(tangent, axis=1)
    alignment = np.abs(np.sum(tangent * direction[sample], axis=1)) / np.maximum(norm, 1e-9)
    snapped = line_interpolate_point(candidates, along)
    # A geometric crossing or the tip of a nearby link does not establish parallel coverage.
    valid = (alignment >= np.cos(np.deg2rad(35))) & (along > .05) & (along < road_lengths[link] - .05)
    score = distance(snapped, middle[sample]) + 12 * (1 - alignment)
    sample, link, score = sample[valid], link[valid], score[valid]
    order = np.lexsort((link, score, sample))
    sample, link = sample[order], link[order]
    keep = np.r_[True, sample[1:] != sample[:-1]] if len(sample) else np.array([], dtype=bool)
    return sample[keep], link[keep], evidence_lengths


def matched_runs(starts, ends, groups, matched):
    matched = np.sort(matched)
    breaks = np.flatnonzero((matched[1:] != matched[:-1] + 1)
                            | (groups[matched[1:]] != groups[matched[:-1]])) + 1
    for run in np.split(matched, breaks):
        if len(run):
            yield groups[run[0]], LineString([starts[run[0]], *ends[run]])


def read_footway_context(path, unmarked):
    originals, crossings, cycleways = {}, [], []
    with fiona.open(path, layer='osm_jalankulku_pyora') as source:
        assert source.crs.to_epsg() == 3067
        for feature in source:
            props = feature.properties
            if props['osm_id'] in unmarked:
                originals[props['osm_id']] = shape(feature.geometry)
            elif props['footway'] == 'crossing' and (props['foot'] or props['access']) != 'destination':
                crossings.append(shape(feature.geometry))
            if (props['highway'] == 'cycleway'
                    or (props['highway'] == 'path' and props['bicycle'] == 'designated')):
                cycleways.append(shape(feature.geometry))
    return originals, crossings, cycleways


def read_bus_stops(path, bounds):
    to_lonlat = Transformer.from_crs(3067, 4326, always_xy=True)
    west, south, east, north = to_lonlat.transform_bounds(*bounds)
    selected = osmium.filter.TagFilter(('highway', 'bus_stop'), ('public_transport', 'platform'))
    nodes = osmium.FileProcessor(path, entities=osmium.osm.NODE).with_filter(selected)
    coordinates = [(node.location.lon, node.location.lat) for node in nodes
                   if west <= node.location.lon <= east and south <= node.location.lat <= north
                   and (node.tags.get('highway') == 'bus_stop' or node.tags.get('bus') == 'yes')]
    to_metres = Transformer.from_crs(4326, 3067, always_xy=True).transform
    return transform(points(np.asarray(coordinates).reshape(-1, 2)), to_metres, interleaved=False)


def line_endpoints(geometry):
    return [Point(coordinate) for line in parts(geometry, 'LineString')
            for coordinate in (line.coords[0], line.coords[-1])]


def near(tree, geometry, metres):
    return len(tree.query(geometry, predicate='dwithin', distance=metres)) > 0


def bus_stop_links(originals, cycleways, stops):
    cycle_tree, stop_tree = STRtree(cycleways), STRtree(stops)
    connectors = set()
    for osm_id, geometry in originals.items():
        if geometry.length > MIN_STANDALONE_LENGTH_M:
            continue
        ends = line_endpoints(geometry)
        if len(ends) == 2 and any(
                near(stop_tree, stop_end, BUS_STOP_TOLERANCE_M)
                and near(cycle_tree, bike_end, CONNECTION_TOLERANCE_M)
                and not near(cycle_tree, stop_end, CONNECTION_TOLERANCE_M)
                for stop_end, bike_end in (ends, ends[::-1])):
            connectors.add(osm_id)
    return connectors


def unsupported_footways(runs, originals, crossings, stop_links=()):
    """Find unmarked ways supported only by incidental or isolated street matches."""
    matched_length = {osm_id: sum(line.length for line in lines) for osm_id, lines in runs.items()}
    shares = {osm_id: matched_length[osm_id] / geometry.length
              for osm_id, geometry in originals.items() if osm_id in runs and geometry.length > 0}
    aligned = {osm_id for osm_id, share in shares.items() if share >= MIN_ROADSIDE_SHARE}
    anchors = {osm_id for osm_id in runs if osm_id not in shares
               or (osm_id in aligned and matched_length[osm_id] >= MIN_STANDALONE_LENGTH_M)}
    anchor_tree = STRtree([line for osm_id in anchors for line in runs[osm_id]])
    crossing_tree = STRtree(crossings)
    # Only an aligned piece can continue another short street-side way.
    aligned_ids = sorted(aligned - anchors)
    aligned_runs = [(osm_id, line) for osm_id in aligned_ids for line in runs[osm_id]]
    aligned_tree = STRtree([line for _, line in aligned_runs])

    supported = anchors | set(stop_links)
    connections = defaultdict(set)
    for osm_id in aligned_ids:
        ends = line_endpoints(originals[osm_id])
        if any(near(crossing_tree, end, CONNECTION_TOLERANCE_M) for end in ends) or any(
                near(anchor_tree, line, NEARBY_SIDEWALK_M) for line in runs[osm_id]):
            supported.add(osm_id)
        for end in ends:
            if not any(line.distance(end) <= CONNECTION_TOLERANCE_M for line in runs[osm_id]):
                continue
            for index in aligned_tree.query(end, predicate='dwithin', distance=CONNECTION_TOLERANCE_M):
                other = aligned_runs[index][0]
                if other != osm_id:
                    connections[osm_id].add(other)
                    connections[other].add(osm_id)

    visited = set()
    for osm_id in aligned_ids:
        if osm_id in visited:
            continue
        component, pending = {osm_id}, [osm_id]
        while pending:
            new = connections[pending.pop()] - component
            component.update(new)
            pending.extend(new)
        visited.update(component)
        if (component & supported
                or sum(matched_length[member] for member in component) >= MIN_STANDALONE_LENGTH_M):
            supported.update(component)

    supported_tree = STRtree([line for osm_id in supported for line in runs[osm_id]])
    for osm_id in shares.keys() - aligned:
        # A bend at a junction can be mostly off-axis. Keep it if its two
        # source ends both connect to street sidewalks or mapped crossings.
        ends = line_endpoints(originals[osm_id])
        if len(ends) == 2 and not ends[0].equals(ends[1]) and all(
                near(supported_tree, end, CONNECTION_TOLERANCE_M)
                or near(crossing_tree, end, CONNECTION_TOLERANCE_M) for end in ends):
            supported.add(osm_id)
    return shares.keys() - supported


def project_coverage(roads, municipal, starts, ends, sample, link, evidence_lengths):
    """Project accepted pieces onto municipal roads, once per section."""
    city = municipal[link]
    diagnostics = {
        'evidence_m': float(evidence_lengths.sum()),
        'matched_m': float(evidence_lengths[sample].sum()),
        'matched_municipal_m': float(evidence_lengths[sample[city]].sum()),
    }
    sample, link = sample[city], link[city]
    a = line_locate_point(roads[link], points(starts[sample]))
    b = line_locate_point(roads[link], points(ends[sample]))
    intervals = defaultdict(list)
    for index, first, last in zip(link, np.minimum(a, b), np.maximum(a, b)):
        if last - first > .01:
            intervals[int(index)].append((float(first), float(last)))
    return intervals, diagnostics, sample[np.abs(b - a) > .01]


def merge_intervals(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + 0.75:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def district_lengths(lines, polygons, tree):
    """Allocate metres once even when a line follows a shared district boundary."""
    lengths = np.zeros(len(polygons))
    for line in lines:
        remaining = line
        for i in sorted(tree.query(line, predicate='intersects')):
            piece = remaining.intersection(polygons[i])
            if piece.length > 0:
                lengths[i] += piece.length
                remaining = remaining.difference(polygons[i])
            if remaining.is_empty:
                break
    return lengths


def build(args):
    districts, missing = read_districts(args.districts, args.archive)
    polygons = np.array([info[1] for _, info in districts], dtype=object)
    tree = STRtree(polygons)
    roads, municipal, added_road_links = read_roads(args.digiroad)
    road_lengths = np.array([road.length for road in roads])
    starts, ends, groups, osm_ids, unmarked = read_segments(args.sidewalks)
    sample, link, evidence_lengths = match_samples(roads, road_lengths, starts, ends)
    rejected = set()
    if args.filter_isolated_footways:
        originals, crossings, cycleways = read_footway_context(args.sidewalks, unmarked)
        runs = defaultdict(list)
        for group, line in matched_runs(starts, ends, groups, sample):
            runs[osm_ids[group]].append(line)
        stops = read_bus_stops(args.osm_pbf, total_bounds(polygons))
        stop_links = bus_stop_links({osm_id: originals[osm_id] for osm_id in runs if osm_id in originals},
                                    cycleways, stops)
        rejected = unsupported_footways(runs, originals, crossings, stop_links)
    keep = ~np.isin(np.asarray(osm_ids)[groups[sample]], list(rejected))
    intervals, checks, matched = project_coverage(
        roads, municipal, starts, ends, sample[keep], link[keep], evidence_lengths)
    if args.filter_isolated_footways:
        checks['unsupported_footways'] = len(rejected)
        checks['unsupported_evidence_m'] = float(evidence_lengths[sample[~keep]].sum())
        checks['bus_stop_links'] = len(stop_links)
    covered = [substring(roads[index], a, b) for index, pairs in intervals.items()
               for a, b in merge_intervals(pairs)]
    total = district_lengths(roads[municipal], polygons, tree)
    numerator = district_lengths(covered, polygons, tree)
    assert len(districts) >= 90 and 1000 < total.sum() / 1000 < 1200
    assert (numerator <= total + .01).all() and numerator.sum() > 0
    checks['road_total_m'] = float(road_lengths[municipal].sum())
    checks['road_in_districts_m'] = float(total.sum())
    checks['municipal_road_supplements'] = added_road_links
    # Common boundaries are simplified together when the source is a valid polygon coverage.
    simplified = (coverage_simplify(polygons, 15) if coverage_is_valid(polygons)
                  else [polygon.simplify(12, preserve_topology=True) for polygon in polygons])
    project = Transformer.from_crs(3067, 4326, always_xy=True).transform

    def coordinates(sequence):
        return [round(value, 6) for value in sequence] if isinstance(sequence[0], (float, int)) else [
            coordinates(item) for item in sequence
        ]

    def geojson(geometry):
        feature = mapping(transform(geometry, project, interleaved=False))
        return {**feature, 'coordinates': coordinates(feature['coordinates'])}

    features = []
    for i, (code, (name, _)) in enumerate(districts):
        geometry = simplified[i]
        centre = max(parts(geometry, 'Polygon'), key=lambda part: part.area).representative_point()
        features.append({'id': code, 'name': name, 'streetM': round(float(total[i]), 1),
                         'coveredM': round(float(numerator[i]), 1),
                         'percent': round(float(100 * numerator[i] / total[i]), 1) if total[i] > .1 else None,
                         'label': geojson(centre)['coordinates'][::-1], 'geometry': geojson(geometry)})
    data = {'districts': features, 'checks': checks,
            'archive_boundaries': {code: name for code, (name, _) in missing.items()},
            'streetM': round(float(total.sum()), 1), 'coveredM': round(float(numerator.sum()), 1),
            'percent': round(float(100 * numerator.sum() / total.sum()), 1)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    lines = [geojson(line.simplify(.2))['coordinates']
             for _, line in matched_runs(starts, ends, groups, matched)]
    line_data = {'type': 'MultiLineString', 'coordinates': lines}
    args.output.with_name('sidewalks.json').write_text(
        json.dumps(line_data, separators=(',', ':')) + '\n', encoding='utf-8')
    print(f"{len(features)} kaupunginosaa, {total.sum()/1000:.2f} km katuja, "
          f"{numerator.sum()/1000:.2f} km peittoa, {data['percent']:.1f} %")
    print(checks)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--districts', type=Path, default=Path('data/cache/oulu-kaupunginosat.gml'))
    parser.add_argument('--archive', type=Path, default=Path('data/cache/oulu-districts-2018.zip'))
    parser.add_argument('--digiroad', type=Path, default=Path('data/exports/digiroad_kuusi_kaupunkia/raw'))
    parser.add_argument('--sidewalks', type=Path, default=Path('data/exports/oulu_analyysi.gpkg'))
    parser.add_argument('--osm-pbf', type=Path, default=Path('data/raw/finland.osm.pbf'),
                        help='OSM snapshot for bus stop context in the optional filter.')
    parser.add_argument('--output', type=Path, default=Path('web/oulu/districts.json'))
    parser.add_argument('--filter-isolated-footways', action='store_true',
                        help='Apply the published map’s filter for isolated and partly aligned footways.')
    build(parser.parse_args())
