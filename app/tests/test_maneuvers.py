"""Maneuvers read from the map (maneuvers.py): roundabout exits, ramps off
and onto a highway, merging, on small maps built here."""
from __future__ import annotations

import dataclasses
import json
import math
import shutil
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.routing import build, classes, costs, graph as graph_module, maneuvers, router
from app.routing.osm_parse import JUNCTION_ROUNDABOUT, Ways, sign_label

LAT0, LON0 = 40.0, -83.0
M_LAT = 1 / 111_195.0
M_LON = 1 / (111_195.0 * math.cos(math.radians(LAT0)))


def at(east_m: float, north_m: float) -> tuple[float, float]:
    return LAT0 + north_m * M_LAT, LON0 + east_m * M_LON


class _Maker:
    """Collects ways for a test map: each a list of (node ref, east m, north m)."""

    def __init__(self) -> None:
        self.ways: list[tuple[list, str, int, int, str, str]] = []

    def add(self, points, highway: str, oneway: int = 0, junction: int = 0, name: str = "", sign: str = "") -> None:
        self.ways.append((points, highway, oneway, junction, name, sign))

    def build(self, folder: Path, name: str) -> graph_module.Graph:
        refs, lat, lon, starts = [], [], [], [0]
        road_class, kmh, category, oneway, junction, name_id, sign_id = [], [], [], [], [], [], []
        names = [""]

        def intern(label: str) -> int:
            if label not in names:
                names.append(label)
            return names.index(label)

        for points, highway, way_oneway, way_junction, way_name, way_sign in self.ways:
            for ref, east, north in points:
                la, lo = at(east, north)
                refs.append(ref)
                lat.append(la)
                lon.append(lo)
            starts.append(len(refs))
            road_class.append(classes.CLASS_INDEX[highway])
            kmh.append(classes.DEFAULT_KMH[highway])
            category.append(classes.CATEGORY_INDEX[classes.category_of(highway, "")])
            oneway.append(way_oneway)
            junction.append(way_junction)
            name_id.append(intern(way_name))
            sign_id.append(intern(way_sign))
        count = len(self.ways)
        ways = Ways(
            refs=np.array(refs, dtype=np.int64), lat=np.array(lat), lon=np.array(lon), starts=np.array(starts, dtype=np.int64),
            road_class=np.array(road_class, dtype=np.uint8), kmh=np.array(kmh, dtype=np.float32),
            oneway=np.array(oneway, dtype=np.int8), unpaved=np.zeros(count, dtype=bool),
            category=np.array(category, dtype=np.uint8), restricted=np.zeros(count, dtype=bool),
            name_id=np.array(name_id, dtype=np.int32), names=names, signals=np.array([], dtype=np.int64),
            stops=np.array([], dtype=np.int64), way_ids=np.arange(1, count + 1, dtype=np.int64),
            junction=np.array(junction, dtype=np.uint8), sign=np.array(sign_id, dtype=np.int32),
        )
        path = folder / f"{name}.graph"
        build.build(ways, path, "test", progress=lambda _line: None)
        return graph_module.load(path)


def _marks(graph: graph_module.Graph, start: tuple[float, float], end: tuple[float, float]) -> list[maneuvers.Mark]:
    router._cache.clear()  # plans are cached by map folder; some tests change the map in memory
    result = router.plan(graph, [at(*start), at(*end)], costs.Options(penalty=1.0), False, 200)
    return result.routes[0].summary.marks


# A roundabout of radius 40 m, driven counter-clockwise (south, east, north,
# west), with a two-way arm 400 m out from each of those four points.
RING_R = 40.0
ARM_M = 400.0
ARMS = {"south": (0, -1), "east": (1, 0), "north": (0, 1), "west": (-1, 0)}
RING_ORDER = ("south", "east", "north", "west")


def roundabout_map(folder: Path) -> graph_module.Graph:
    maker = _Maker()
    node = {arm: 10 + k for k, arm in enumerate(RING_ORDER)}
    for k, arm in enumerate(RING_ORDER):
        nxt = RING_ORDER[(k + 1) % 4]
        a0 = math.atan2(*ARMS[arm][::-1])
        a1 = math.atan2(*ARMS[nxt][::-1])
        if a1 < a0:
            a1 += 2 * math.pi
        middle = [(100 + 10 * k + j, RING_R * math.cos(a0 + (a1 - a0) * j / 4), RING_R * math.sin(a0 + (a1 - a0) * j / 4))
                  for j in range(1, 4)]
        dx, dy = ARMS[arm]
        nx, ny = ARMS[nxt]
        maker.add([(node[arm], dx * RING_R, dy * RING_R), *middle, (node[nxt], nx * RING_R, ny * RING_R)],
                  "tertiary", oneway=1, junction=JUNCTION_ROUNDABOUT, name="Circle")
    for k, arm in enumerate(RING_ORDER):
        dx, dy = ARMS[arm]
        maker.add([(node[arm], dx * RING_R, dy * RING_R), (200 + k, dx * ARM_M, dy * ARM_M)], "tertiary",
                  name=f"{arm.title()} Rd")
    return maker.build(folder, "roundabout")


def arm_end(arm: str) -> tuple[float, float]:
    dx, dy = ARMS[arm]
    return dx * (ARM_M - 20), dy * (ARM_M - 20)


# A motorway running east, two-way here so the little map holds together.
# An off-ramp leaves it on the right at x=1000 for a primary road north of it;
# a ramp from that road joins it again at x=3000.
def highway_map(folder: Path) -> graph_module.Graph:
    maker = _Maker()
    maker.add([(1, 0, 0), (2, 1000, 0), (3, 3000, 0), (4, 4000, 0)], "motorway", name="I-70")
    maker.add([(2, 1000, 0), (20, 1150, -40), (21, 1250, -100)], "motorway_link",
              sign=sign_label("12A", "SR 37", "Delaware"))
    maker.add([(21, 1250, -100), (22, 1250, -1500)], "primary", name="Lake Rd")
    maker.add([(22, 1250, -1500), (23, 2850, -1500), (24, 2850, -100)], "primary", name="Back Rd")
    maker.add([(24, 2850, -100), (25, 2900, -30), (3, 3000, 0)], "motorway_link", sign=sign_label("", "I-70 E", "Columbus"))
    return maker.build(folder, "highway")


class RoundaboutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = tempfile.TemporaryDirectory()
        cls.graph = roundabout_map(Path(cls.folder.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.folder.cleanup()

    def roundabout(self, leave: str) -> maneuvers.Mark:
        found = [m for m in _marks(self.graph, arm_end("south"), arm_end(leave)) if m.kind == "roundabout"]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_exit_counts(self) -> None:
        self.assertEqual(self.roundabout("east").exit, 1)
        self.assertEqual(self.roundabout("north").exit, 2)
        self.assertEqual(self.roundabout("west").exit, 3)

    def test_mark_is_where_it_is_entered_and_left(self) -> None:
        mark = self.roundabout("north")
        self.assertAlmostEqual(mark.lat, at(0, -RING_R)[0], places=5)
        self.assertAlmostEqual(mark.out_lat, at(0, RING_R)[0], places=5)

    def test_map_without_junctions_has_no_roundabout(self) -> None:
        old = dataclasses.replace(self.graph, seg_junction=None, seg_sign=None)
        marks = _marks(old, arm_end("south"), arm_end("north"))
        self.assertFalse([m for m in marks if m.kind == "roundabout"])


class HighwayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = tempfile.TemporaryDirectory()
        cls.graph = highway_map(Path(cls.folder.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.folder.cleanup()

    def test_off_ramp_with_its_sign(self) -> None:
        marks = _marks(self.graph, (100, 0), (1250, -1200))
        ramp = [m for m in marks if m.kind == "off_ramp"]
        self.assertEqual(len(ramp), 1)
        self.assertEqual((ramp[0].side, ramp[0].ref, ramp[0].toward), ("right", "12A", "SR 37, Delaware"))

    def test_on_ramp_then_merge(self) -> None:
        marks = _marks(self.graph, (2850, -1200), (3800, 0))
        kinds = [m.kind for m in marks]
        self.assertEqual(kinds, ["on_ramp", "merge"])
        self.assertEqual(marks[0].toward, "I-70 E, Columbus")
        self.assertEqual(marks[1].side, "left")

    def test_staying_on_the_highway_is_nothing(self) -> None:
        self.assertEqual(_marks(self.graph, (100, 0), (3800, 0)), [])

    def test_format_4_map_loads_and_still_finds_ramps(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.graph"
            shutil.copytree(self.graph.folder, path)
            meta = json.loads((path / "meta.json").read_text())
            meta["version"] = 4
            (path / "meta.json").write_text(json.dumps(meta))
            arrays = graph_module.ArrayDir(path)
            arrays.remove("seg_junction")
            arrays.remove("seg_sign")
            arrays.save()
            old = graph_module.load(path)
            self.assertIsNone(old.seg_junction)
            ramp = [m for m in _marks(old, (100, 0), (1250, -1200)) if m.kind == "off_ramp"]
            self.assertEqual(len(ramp), 1)
            self.assertEqual(ramp[0].ref, "")


class SamplesTest(unittest.TestCase):
    """legs_from_samples: a matched line's segments per point."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = tempfile.TemporaryDirectory()
        cls.graph = highway_map(Path(cls.folder.name))

    @classmethod
    def tearDownClass(cls) -> None:
        cls.folder.cleanup()

    def seg_between(self, a: int, b: int) -> int:
        g = self.graph
        for s in range(g.segment_count):
            if {int(g.seg_a[s]), int(g.seg_b[s])} == {a, b}:
                return s
        raise AssertionError("no such segment")

    def node_at(self, east: float, north: float) -> int:
        lat, lon = at(east, north)
        return int(np.argmin((np.asarray(self.graph.node_lat) - lat) ** 2 + (np.asarray(self.graph.node_lon) - lon) ** 2))

    def test_gap_makes_no_mark(self) -> None:
        g = self.graph
        start, ramp_at = self.node_at(0, 0), self.node_at(1000, 0)
        ramp_end = self.node_at(1250, -100)
        highway = self.seg_between(start, ramp_at)
        ramp = self.seg_between(ramp_at, ramp_end)
        joined = maneuvers.marks(g, maneuvers.legs_from_samples(g, np.array([highway] * 5 + [ramp] * 5), np.ones(10, bool), 20))
        self.assertEqual([m.kind for m in joined], ["off_ramp"])
        gap = maneuvers.marks(g, maneuvers.legs_from_samples(
            g, np.array([highway] * 5 + [0] * 2 + [ramp] * 5), np.array([True] * 5 + [False] * 2 + [True] * 5), 20))
        self.assertEqual(gap, [])


if __name__ == "__main__":
    unittest.main()
