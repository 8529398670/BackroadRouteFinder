"""Map tiles from this server (app/routing/tiles.py, app/routes/tiles.py):
which archive a tile comes from, what is sent, and the build steps queued."""
from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import Writer

from app.routing import maps, tiles
from app.tests.route_support import RoutesTestCase


def write_archive(path: Path, found: dict[tuple[int, int, int], bytes], bbox: tuple[float, float, float, float],
                  min_zoom: int, max_zoom: int) -> None:
    """A small .pmtiles of gzipped tiles; bbox is south, west, north, east."""
    south, west, north, east = bbox
    with path.open("wb") as out:
        writer = Writer(out)
        for (z, x, y), data in sorted(found.items(), key=lambda item: zxy_to_tileid(*item[0])):
            writer.write_tile(zxy_to_tileid(z, x, y), gzip.compress(data))
        writer.finalize({
            "tile_type": TileType.MVT, "tile_compression": Compression.GZIP,
            "min_zoom": min_zoom, "max_zoom": max_zoom,
            "min_lon_e7": int(west * 1e7), "min_lat_e7": int(south * 1e7),
            "max_lon_e7": int(east * 1e7), "max_lat_e7": int(north * 1e7),
            "center_zoom": min_zoom, "center_lon_e7": 0, "center_lat_e7": 0,
        }, {"name": path.stem})


# Columbus, Ohio at zoom 10 is tile 272/388; its parent at 6 is 17/24.
OHIO = (38.4, -84.8, 42.0, -80.5)


class TileSetTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        write_archive(self.folder / "world.pmtiles", {(0, 0, 0): b"world0", (6, 17, 24): b"world6"},
                      (-85, -180, 85, 180), 0, 6)
        write_archive(self.folder / "ohio.pmtiles", {(6, 17, 24): b"ohio6", (10, 272, 388): b"ohio10"}, OHIO, 0, 15)
        self.tiles = tiles.TileSet(self.folder)
        self.addCleanup(self.tiles.close)
        self.tiles.rescan()

    def test_zoomed_out_comes_from_the_world(self) -> None:
        data, gzipped = self.tiles.tile(6, 17, 24)
        self.assertTrue(gzipped)
        self.assertEqual(gzip.decompress(data), b"world6")

    def test_zoomed_in_comes_from_the_area(self) -> None:
        data, _ = self.tiles.tile(10, 272, 388)
        self.assertEqual(gzip.decompress(data), b"ohio10")

    def test_nothing_outside_every_area(self) -> None:
        self.assertIsNone(self.tiles.tile(10, 0, 0))
        self.assertIsNone(self.tiles.tile(10, 273, 388))

    def test_summary_and_version_follow_the_files(self) -> None:
        summary = self.tiles.summary()
        self.assertEqual(summary["areas"], ["ohio"])
        self.assertTrue(summary["world"])
        self.assertEqual(summary["maxzoom"], 10)       # the deepest tile written
        before = summary["version"]
        (self.folder / "ohio.pmtiles").unlink()
        self.tiles.rescan()
        self.assertEqual(self.tiles.summary()["areas"], [])
        self.assertNotEqual(self.tiles.version(), before)

    def test_a_broken_file_is_reported_not_fatal(self) -> None:
        (self.folder / "bad.pmtiles").write_bytes(b"not a pmtiles file")
        self.tiles.rescan()
        self.assertIn("bad", self.tiles.errors)
        self.assertIsNotNone(self.tiles.tile(10, 272, 388))


class PolyTest(unittest.TestCase):
    def test_outer_rings_and_holes(self) -> None:
        text = "area\n1\n 0 0\n 4 0\n 4 4\n 0 4\nEND\n!1\n 1 1\n 2 1\n 2 2\nEND\n2\n 10 10\n 11 10\n 11 11\nEND\nEND\n"
        shape = tiles.poly_to_geojson(text)["geometry"]
        self.assertEqual(shape["type"], "MultiPolygon")
        self.assertEqual(len(shape["coordinates"]), 2)
        self.assertEqual(len(shape["coordinates"][0]), 2)       # the outer ring and its hole
        self.assertEqual(shape["coordinates"][0][0][0], shape["coordinates"][0][0][-1])

    def test_an_empty_outline_is_refused(self) -> None:
        with self.assertRaises(tiles.TileError):
            tiles.poly_to_geojson("area\nEND\n")

    def test_outline_sits_beside_the_extract(self) -> None:
        self.assertEqual(tiles.poly_url("ohio"), "https://download.geofabrik.de/north-america/us/ohio.poly")
        self.assertEqual(tiles.poly_url("us"), "https://download.geofabrik.de/north-america/us.poly")


class StepsTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfg = SimpleNamespace(app_dir=Path(directory.name),
                                   file=SimpleNamespace(routing=SimpleNamespace(tiles_enabled=True)))
        self.folder = Path(directory.name) / "mapdata"
        self.folder.mkdir()

    def test_world_and_fonts_come_first_time_only(self) -> None:
        self.assertEqual(maps.tiles_step(self.cfg, ["ohio"]), ["manage", "build-tiles", "--assets", "--world", "--state=ohio"])
        (self.folder / "world.pmtiles").write_bytes(b"x")
        (self.folder / "tiles-assets" / "sprites" / "v4").mkdir(parents=True)
        (self.folder / "tiles-assets" / "sprites" / "v4" / "light.json").write_text("{}")
        self.assertEqual(maps.tiles_step(self.cfg, ["ohio"]), ["manage", "build-tiles", "--state=ohio"])
        self.assertIsNone(maps.tiles_step(self.cfg, []))

    def test_off_or_without_pmtiles_nothing_is_wanted(self) -> None:
        with mock.patch.object(tiles, "can_build", return_value=True):
            self.assertTrue(maps.wants_tiles(self.cfg))
            self.cfg.file.routing.tiles_enabled = False
            self.assertFalse(maps.wants_tiles(self.cfg))
        self.cfg.file.routing.tiles_enabled = True
        with mock.patch.object(tiles, "can_build", return_value=False):
            self.assertFalse(maps.wants_tiles(self.cfg))


class TileRoutesTest(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.folder = self.cfg.app_dir / "mapdata"
        self.folder.mkdir(exist_ok=True)
        self.addCleanup(self.app.state.tiles.close)

    def fill(self) -> None:
        write_archive(self.folder / "world.pmtiles", {(0, 0, 0): b"world0"}, (-85, -180, 85, 180), 0, 6)
        write_archive(self.folder / "ohio.pmtiles", {(10, 272, 388): b"ohio10"}, OHIO, 0, 15)
        fonts = self.folder / "tiles-assets" / "fonts" / "Noto Sans Regular"
        fonts.mkdir(parents=True)
        (fonts / "0-255.pbf").write_bytes(b"glyphs")
        sprites = self.folder / "tiles-assets" / "sprites" / "v4"
        sprites.mkdir(parents=True)
        (sprites / "light.json").write_text("{}")
        self.app.state.tiles.rescan()

    def test_nothing_built_is_a_404(self) -> None:
        response = self.client.get("/tiles/tiles.json")
        self.assertEqual(response.status_code, 404)

    def test_tilejson_and_tiles(self) -> None:
        self.fill()
        summary = self.client.get("/tiles/tiles.json").json()
        self.assertEqual(summary["areas"], ["ohio"])
        self.assertTrue(summary["assets"])
        response = self.client.get("/tiles/10/272/388.mvt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertEqual(response.content, b"ohio10")    # the client undoes the gzip
        self.assertIn("public", response.headers["cache-control"])
        self.assertEqual(self.client.get("/tiles/10/0/0.mvt").status_code, 204)
        self.assertEqual(self.client.get("/tiles/3/99/0.mvt").status_code, 404)

    def test_fonts_and_sprites(self) -> None:
        self.fill()
        response = self.client.get("/tiles/fonts/Noto%20Sans%20Regular/0-255.pbf")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"glyphs")
        self.assertEqual(self.client.get("/tiles/fonts/Other,Noto%20Sans%20Regular/0-255.pbf").status_code, 200)
        self.assertEqual(self.client.get("/tiles/sprites/v4/light.json").status_code, 200)
        self.assertEqual(self.client.get("/tiles/fonts/..%2F..%2Fsecret/0-255.pbf").status_code, 404)
        self.assertEqual(self.client.get("/tiles/sprites/v4/..%2Flight.json").status_code, 404)

    def test_map_source_is_saved_on_its_own(self) -> None:
        response = self.request_as_user("POST", "/api/planner/map-source", {"map_source": "self"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["prefs"]["map_source"], "self")
        self.assertEqual(self.request_as_user("GET", "/api/planner/prefs").json()["prefs"]["map_source"], "self")

    def request_as_user(self, method: str, path: str, body: dict | None = None):
        return self.client.request(method, path, headers={"authorization": f"Bearer {self.user_key}"},
                                   content=json.dumps(body) if body is not None else None)


if __name__ == "__main__":
    unittest.main()
