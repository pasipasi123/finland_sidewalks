"""Build the Oulu district map from official districts, Digiroad and the OSM review GPKG."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path

import fiona
import numpy as np
from pyproj import Transformer
from shapely import (
    coverage_is_valid, coverage_simplify, force_2d, line_interpolate_point,
    line_locate_point, make_valid, points, transform, union_all,
)
from shapely.geometry import LineString, mapping, shape
from shapely.ops import substring
from shapely.strtree import STRtree

ROAD_TYPES = {1, 2, 3, 4, 5, 6, 22}
CONTEXT_TYPES = ROAD_TYPES | {7, 10, 11, 13}
SIDEWALK_LAYERS = ('jalkakaytavat_ajoratatagit', 'jalkakaytavat_erilliset',
                   'jalkakaytavat_erotellut')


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


def read_roads(folder):
    manifest = json.loads((folder / '564_manifest.json').read_text(encoding='utf-8'))
    roads, municipal, seen = [], [], set()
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
            for line in parts(force_2d(shape(feature['geometry'])), 'LineString'):
                if line.length > 0:
                    roads.append(line)
                    municipal.append(props['hallinn_lk'] == 2 and props['linkkityyp'] in ROAD_TYPES)
    assert len(seen) == manifest['number_matched']
    return np.array(roads, dtype=object), np.array(municipal)


def read_segments(path, step=3):
    """Split accepted sidewalk lines into short, locally directed pieces."""
    starts, ends, groups = [], [], []
    for name in SIDEWALK_LAYERS:
        with fiona.open(path, layer=name) as source:
            assert source.crs.to_epsg() == 3067
            for feature in source:
                for line in parts(shape(feature.geometry), 'LineString'):
                    group = len(starts)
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
    return np.array(starts), np.array(ends), np.array(groups)


def match_coverage(roads, municipal, road_lengths, starts, ends):
    """Assign a piece to one nearby aligned road, then project onto that road."""
    middle = points((starts + ends) / 2)
    direction = ends - starts
    evidence_lengths = np.linalg.norm(direction, axis=1)
    direction /= evidence_lengths[:, None]
    sample, link = STRtree(roads).query(middle, predicate='dwithin', distance=22)
    candidates = roads[link]
    along = line_locate_point(candidates, middle[sample])
    tangent_start = line_interpolate_point(candidates, np.maximum(0, along - 3))
    tangent_end = line_interpolate_point(candidates, np.minimum(road_lengths[link], along + 3))
    tangent = np.array([[b.x - a.x, b.y - a.y] for a, b in zip(tangent_start, tangent_end)])
    norm = np.linalg.norm(tangent, axis=1)
    alignment = np.abs(np.sum(tangent * direction[sample], axis=1)) / np.maximum(norm, 1e-9)
    snapped = line_interpolate_point(candidates, along)
    distance = np.array([p.distance(middle[i]) for p, i in zip(snapped, sample)])
    # A geometric crossing or the tip of a nearby link does not establish parallel coverage.
    valid = (alignment >= np.cos(np.deg2rad(35))) & (along > .05) & (along < road_lengths[link] - .05)
    score = distance + 12 * (1 - alignment)
    sample, link, score = sample[valid], link[valid], score[valid]
    order = np.lexsort((link, score, sample))
    sample, link = sample[order], link[order]
    keep = np.r_[True, sample[1:] != sample[:-1]] if len(sample) else np.array([], dtype=bool)
    sample, link = sample[keep], link[keep]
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
    roads, municipal = read_roads(args.digiroad)
    road_lengths = np.array([road.length for road in roads])
    starts, ends, groups = read_segments(args.sidewalks)
    intervals, checks, matched = match_coverage(roads, municipal, road_lengths, starts, ends)
    covered = [substring(roads[index], a, b) for index, pairs in intervals.items()
               for a, b in merge_intervals(pairs)]
    total = district_lengths(roads[municipal], polygons, tree)
    numerator = district_lengths(covered, polygons, tree)
    assert len(districts) >= 90 and 1000 < total.sum() / 1000 < 1200
    assert (numerator <= total + .01).all() and numerator.sum() > 0
    checks['road_total_m'] = float(road_lengths[municipal].sum())
    checks['road_in_districts_m'] = float(total.sum())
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
    # Merge consecutive pieces only within their original sidewalk line.
    matched = np.sort(matched)
    breaks = np.flatnonzero((matched[1:] != matched[:-1] + 1)
                            | (groups[matched[1:]] != groups[matched[:-1]])) + 1
    lines = [geojson(LineString([starts[run[0]], *ends[run]]).simplify(.2))['coordinates']
             for run in np.split(matched, breaks) if len(run)]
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
    parser.add_argument('--output', type=Path, default=Path('web/oulu/districts.json'))
    build(parser.parse_args())
