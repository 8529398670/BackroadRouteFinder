"""Self-hosted map tiles: the picture under the map, from this server instead
of OpenStreetMap's and OpenFreeMap's tile servers. Optional twice over: the
owner builds tiles only when the `pmtiles` command is installed and
routing.tiles_enabled is on, and each person picks "This server" or the
public map servers for themselves (PlannerPrefs.map_source, basemap.js).

The tiles are Protomaps' vector tiles (their own schema, drawn by the style
in static/vendor/protomaps/basemaps.js), cut from Protomaps' daily planet
build with `pmtiles extract`, which reads only the byte ranges an area needs:

- mapdata/<slug>.pmtiles: one downloaded area (a state, a country, the whole
  US), cut to Geofabrik's outline of it (<slug>.poly), every zoom up to
  routing.tiles_max_zoom. Joined maps need none of their own: the tile server
  takes each tile from whichever area holds it.
- mapdata/world.pmtiles: the whole world at zooms 0-6, for the zoomed-out view.
- mapdata/tiles-assets/: Protomaps' fonts and sprites, which the style names.

<name>.tiles.json beside each archive says which planet build it came from and
when. Everything here is public data, rebuilt at will, outside backups.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from pmtiles.tile import Compression, deserialize_directory, deserialize_header, find_tile, zxy_to_tileid

from app.routing import files, regions

SUFFIX = ".pmtiles"
INFO_SUFFIX = ".tiles.json"
WORLD = "world"
WORLD_MAX_ZOOM = 6
ASSETS_DIR = "tiles-assets"
# Protomaps' build index (newest last) and where each build is served.
BUILDS_URL = "https://build-metadata.protomaps.dev/builds.json"
BUILD_ROOT = "https://build.protomaps.com/"
# protomaps/basemaps-assets, pinned to one commit: fonts/ and sprites/v4/.
ASSETS_COMMIT = "028c18f713baecad011301ff7a69acc39bcc2ae7"
ASSETS_URL = f"https://codeload.github.com/protomaps/basemaps-assets/tar.gz/{ASSETS_COMMIT}"
ASSET_PARTS = ("fonts/", "sprites/v4/")


class TileError(Exception):
    pass


def can_build() -> bool:
    """Whether the `pmtiles` command, which cutting tiles needs, is installed."""
    return shutil.which("pmtiles") is not None


def archive_path(folder: Path, name: str) -> Path:
    return folder / f"{name}{SUFFIX}"


def info_path(folder: Path, name: str) -> Path:
    return folder / f"{name}{INFO_SUFFIX}"


def assets_dir(folder: Path) -> Path:
    return folder / ASSETS_DIR


def has_assets(folder: Path) -> bool:
    return (assets_dir(folder) / "sprites" / "v4" / "light.json").is_file()


def read_info(folder: Path, name: str) -> dict:
    try:
        data = json.loads(info_path(folder, name).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# --- reading -------------------------------------------------------------------

def tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """A tile's [south, west, north, east] in degrees."""
    import math

    n = 2 ** z
    west = x / n * 360 - 180
    east = (x + 1) / n * 360 - 180
    north = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    south = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
    return south, west, north, east


@dataclass
class Archive:
    """One .pmtiles file, mapped from disk. Directories are parsed once each."""
    name: str
    path: Path
    mtime: float
    size: int
    header: dict
    _mapping: object = None
    _handle: object = None
    _dirs: dict = field(default_factory=dict)

    @classmethod
    def open(cls, name: str, path: Path) -> Archive:
        import mmap

        handle = path.open("rb")
        try:
            mapping = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
            header = deserialize_header(mapping[0:127])
        except Exception:
            handle.close()
            raise
        st = path.stat()
        return cls(name=name, path=path, mtime=st.st_mtime, size=st.st_size, header=header, _mapping=mapping, _handle=handle)

    def close(self) -> None:
        try:
            self._mapping.close()  # type: ignore[union-attr]
            self._handle.close()  # type: ignore[union-attr]
        except (OSError, AttributeError, ValueError):
            pass

    @property
    def bbox(self) -> list[float]:
        h = self.header
        return [h["min_lat_e7"] / 1e7, h["min_lon_e7"] / 1e7, h["max_lat_e7"] / 1e7, h["max_lon_e7"] / 1e7]

    @property
    def min_zoom(self) -> int:
        return int(self.header["min_zoom"])

    @property
    def max_zoom(self) -> int:
        return int(self.header["max_zoom"])

    @property
    def gzipped(self) -> bool:
        return self.header["tile_compression"] == Compression.GZIP

    def may_hold(self, z: int, x: int, y: int) -> bool:
        if not self.min_zoom <= z <= self.max_zoom:
            return False
        s, w, n, e = tile_bounds(z, x, y)
        south, west, north, east = self.bbox
        return s <= north and n >= south and w <= east and e >= west

    def _directory(self, offset: int, length: int) -> list:
        key = (offset, length)
        entries = self._dirs.get(key)
        if entries is None:
            entries = deserialize_directory(self._mapping[offset:offset + length])  # type: ignore[index]
            if len(self._dirs) > 256:
                self._dirs.clear()
            self._dirs[key] = entries
        return entries

    def get(self, z: int, x: int, y: int) -> bytes | None:
        h = self.header
        tile_id = zxy_to_tileid(z, x, y)
        offset, length = h["root_offset"], h["root_length"]
        for _depth in range(4):
            entry = find_tile(self._directory(offset, length), tile_id)
            if entry is None:
                return None
            if entry.run_length == 0:
                offset, length = h["leaf_directory_offset"] + entry.offset, entry.length
                continue
            start = h["tile_data_offset"] + entry.offset
            return bytes(self._mapping[start:start + entry.length])  # type: ignore[index]
        return None


class TileSet:
    """Every .pmtiles archive in mapdata/, reread when the folder changes."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.archives: dict[str, Archive] = {}
        self.errors: dict[str, str] = {}
        self._seen: float = -1.0
        self._checked: float = 0.0
        self._lock = threading.Lock()

    def rescan(self) -> None:
        with self._lock:
            self._rescan()

    def close(self) -> None:
        with self._lock:
            for archive in self.archives.values():
                archive.close()
            self.archives = {}

    def _rescan(self) -> None:
        try:
            self._seen = self.folder.stat().st_mtime
        except OSError:
            self._seen = 0.0
        found = {}
        if self.folder.is_dir():
            for path in sorted(self.folder.glob(f"*{SUFFIX}")):
                found[path.name.removesuffix(SUFFIX)] = path
        for name in list(self.archives):
            old = self.archives[name]
            path = found.get(name)
            try:
                changed = path is None or path.stat().st_mtime != old.mtime
            except OSError:
                changed = True
            if changed:
                old.close()
                del self.archives[name]
        self.errors = {}
        for name, path in found.items():
            if name in self.archives:
                continue
            try:
                self.archives[name] = Archive.open(name, path)
            except Exception as error:  # noqa: BLE001 -- a bad file is reported, not fatal
                self.errors[name] = str(error) or type(error).__name__

    def _fresh(self) -> None:
        """Rereads the folder when a file was added, replaced or removed (each
        build renames its archive into place, which touches the folder)."""
        now = time.monotonic()
        if now - self._checked < 2:
            return
        self._checked = now
        try:
            seen = self.folder.stat().st_mtime
        except OSError:
            seen = 0.0
        if seen != self._seen:
            self._rescan()

    def areas(self) -> list[Archive]:
        """Area archives, smallest first (the world last of all)."""
        with self._lock:
            self._fresh()
            return sorted((a for a in self.archives.values() if a.name != WORLD), key=lambda a: a.size)

    def world(self) -> Archive | None:
        with self._lock:
            self._fresh()
            return self.archives.get(WORLD)

    def available(self) -> bool:
        return bool(self.areas()) or self.world() is not None

    def tile(self, z: int, x: int, y: int) -> tuple[bytes, bool] | None:
        """The tile and whether it is gzipped, or None where no archive has it.
        Zoomed out the world's tile wins: an area's tile there holds only that
        area's part of the picture."""
        world = self.world()
        if world is not None and z <= world.max_zoom:
            data = world.get(z, x, y)
            return (data, world.gzipped) if data is not None else None
        for archive in self.areas():
            if archive.may_hold(z, x, y):
                data = archive.get(z, x, y)
                if data is not None:
                    return data, archive.gzipped
        return None

    def version(self) -> str:
        """Changes whenever any archive does: tile URLs carry it."""
        stamps = sorted(f"{a.name}:{int(a.mtime)}" for a in list(self.archives.values()))
        import hashlib

        return hashlib.sha256(";".join(stamps).encode()).hexdigest()[:12]

    def summary(self) -> dict:
        areas = self.areas()
        world = self.world()
        boxes = [a.bbox for a in areas]
        bounds = [min(b[1] for b in boxes), min(b[0] for b in boxes), max(b[3] for b in boxes), max(b[2] for b in boxes)] if boxes \
            else [-180.0, -85.05, 180.0, 85.05]
        zooms = [a.max_zoom for a in areas] + ([world.max_zoom] if world else [])
        return {
            "version": self.version(),
            "areas": [a.name for a in areas],
            "world": world is not None,
            "bounds": bounds,
            "maxzoom": max(zooms) if zooms else 0,
            "assets": has_assets(self.folder),
        }


# --- building ------------------------------------------------------------------

def latest_planet(timeout: int = 30) -> tuple[str, str]:
    """The newest Protomaps planet build: its URL and its date (YYYYMMDD)."""
    request = urllib.request.Request(BUILDS_URL, headers={"User-Agent": files.USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 -- fixed https URL
            builds = json.loads(response.read())
    except (OSError, ValueError) as error:
        raise TileError(f"could not read Protomaps' build list: {error}") from None
    keys = [b.get("key", "") for b in builds if isinstance(b, dict)]
    keys = [k for k in keys if re.fullmatch(r"\d{8}\.pmtiles", k)]
    if not keys:
        raise TileError("Protomaps' build list names no planet")
    key = max(keys)
    return BUILD_ROOT + key, key.removesuffix(SUFFIX)


def planet(setting: str) -> tuple[str, str]:
    """routing.tiles_planet: "latest", or a planet's own https:// address."""
    if setting == "latest":
        return latest_planet()
    match = re.search(r"(\d{8})\.pmtiles$", setting)
    return setting, match.group(1) if match else ""


def poly_url(slug: str) -> str:
    """Geofabrik's outline of an area, beside its extract."""
    return regions.url_of(slug).removesuffix("-latest.osm.pbf") + ".poly"


def poly_to_geojson(text: str) -> dict:
    """An Osmosis .poly file as a GeoJSON MultiPolygon: each section is a ring,
    one whose name starts with "!" a hole in the polygon before it."""
    lines = [line.strip() for line in text.splitlines()]
    polygons: list[list[list[list[float]]]] = []
    i = 1  # the first line is the file's name
    while i < len(lines):
        name = lines[i]
        i += 1
        if name == "END" or name == "":
            continue
        ring: list[list[float]] = []
        while i < len(lines) and lines[i] != "END":
            parts = lines[i].split()
            if len(parts) >= 2:
                ring.append([float(parts[0]), float(parts[1])])
            i += 1
        i += 1
        if len(ring) < 3:
            continue
        if ring[0] != ring[-1]:
            ring.append(ring[0])
        if name.startswith("!") and polygons:
            polygons[-1].append(ring)
        else:
            polygons.append([ring])
    if not polygons:
        raise TileError("the area's outline has no polygon")
    return {"type": "Feature", "properties": {}, "geometry": {"type": "MultiPolygon", "coordinates": polygons}}


def fetch_text(url: str, timeout: int = 60) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": files.USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 -- Geofabrik over https
        return response.read().decode("utf-8", "replace")


_PERCENT = re.compile(r"(\d{1,3})%")


def run_extract(argv: list[str], progress=print) -> None:
    """Runs `pmtiles extract`, passing its output on with a "(N%)" the Map
    data screen's progress bar reads. Its progress bar redraws with \\r, so
    the output is split on both line ends and shown at most every 5%."""
    try:
        process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)  # noqa: S603 -- fixed command
    except OSError as error:
        raise TileError(f"could not run pmtiles: {error}") from None
    assert process.stdout is not None
    buffer = b""
    last = -5
    while True:
        chunk = process.stdout.read1(4096) if hasattr(process.stdout, "read1") else process.stdout.read(4096)
        if not chunk:
            break
        buffer += chunk
        parts = re.split(rb"[\r\n]", buffer)
        buffer = parts.pop()
        for raw in parts:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            match = _PERCENT.search(line)
            if match:
                share = int(match.group(1))
                if share - last >= 5 or share == 100:
                    last = share
                    progress(f"  extracting ({share}%)")
                continue
            progress("  " + line)
    if buffer.strip():
        progress("  " + buffer.decode("utf-8", "replace").strip())
    code = process.wait()
    if code != 0:
        raise TileError(f"pmtiles extract stopped with exit code {code}")


def _swap_in(partial: Path, target: Path) -> None:
    os.replace(partial, target)


def build_area(folder: Path, slug: str, planet_setting: str, max_zoom: int, progress=print) -> dict:
    """Cuts one area's tiles out of the planet into mapdata/<slug>.pmtiles."""
    if not can_build():
        raise TileError("the pmtiles command is not installed (https://github.com/protomaps/go-pmtiles)")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    source, build = planet(planet_setting)
    progress(f"outline of {regions.name_of(slug)}: {poly_url(slug)}")
    try:
        outline = poly_to_geojson(fetch_text(poly_url(slug)))
    except OSError as error:
        raise TileError(f"could not download the area's outline: {error}") from None
    region = folder / f"{slug}.outline.geojson"
    region.write_text(json.dumps(outline))
    target = archive_path(folder, slug)
    partial = target.with_name(target.name + ".part")
    partial.unlink(missing_ok=True)
    progress(f"cutting {regions.name_of(slug)} out of {source}, zooms 0-{max_zoom}")
    started = time.time()
    try:
        run_extract(["pmtiles", "extract", source, str(partial), f"--region={region}", f"--maxzoom={max_zoom}",
                     "--download-threads=4"], progress)
        _swap_in(partial, target)
    finally:
        partial.unlink(missing_ok=True)
        region.unlink(missing_ok=True)
    info = {"planet": build, "source": source, "max_zoom": max_zoom, "built_at": _now(),
            "seconds": round(time.time() - started), "bytes": target.stat().st_size}
    info_path(folder, slug).write_text(json.dumps(info))
    return info


def build_world(folder: Path, planet_setting: str, progress=print) -> dict:
    """The whole world, zoomed out (0-6), into mapdata/world.pmtiles."""
    if not can_build():
        raise TileError("the pmtiles command is not installed (https://github.com/protomaps/go-pmtiles)")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    source, build = planet(planet_setting)
    target = archive_path(folder, WORLD)
    partial = target.with_name(target.name + ".part")
    partial.unlink(missing_ok=True)
    progress(f"cutting the world, zooms 0-{WORLD_MAX_ZOOM}, out of {source}")
    try:
        run_extract(["pmtiles", "extract", source, str(partial), f"--maxzoom={WORLD_MAX_ZOOM}", "--download-threads=4"], progress)
        _swap_in(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    info = {"planet": build, "source": source, "max_zoom": WORLD_MAX_ZOOM, "built_at": _now(), "bytes": target.stat().st_size}
    info_path(folder, WORLD).write_text(json.dumps(info))
    return info


def fetch_assets(folder: Path, progress=print) -> int:
    """Protomaps' fonts and sprites into mapdata/tiles-assets/ (a pinned
    commit of protomaps/basemaps-assets); returns how many files."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    archive = folder / "tiles-assets.tar.gz"
    progress(f"downloading {ASSETS_URL}")
    try:
        files.download(ASSETS_URL, archive, progress=progress)
    except OSError as error:
        raise TileError(f"could not download the map's fonts and sprites: {error}") from None
    target = assets_dir(folder)
    partial = folder / (ASSETS_DIR + ".part")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(mode=0o700)
    count = 0
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                # <repo>-<commit>/fonts/..., only regular files under the parts kept.
                _top, _, inner = member.name.partition("/")
                if not member.isfile() or not any(inner.startswith(p) for p in ASSET_PARTS):
                    continue
                path = (partial / inner).resolve()
                if partial.resolve() not in path.parents or ".." in Path(inner).parts:
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    continue
                with source, path.open("wb") as out:
                    shutil.copyfileobj(source, out)
                count += 1
        old = folder / (ASSETS_DIR + ".old")
        shutil.rmtree(old, ignore_errors=True)
        if target.exists():
            target.rename(old)
        partial.rename(target)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
        archive.unlink(missing_ok=True)
    return count


def remove_area(folder: Path, slug: str) -> None:
    archive_path(folder, slug).unlink(missing_ok=True)
    info_path(folder, slug).unlink(missing_ok=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
