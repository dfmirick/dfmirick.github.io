"""
tiles.py
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import math
import os
import shutil
import sys
import time
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import mapbox_vector_tile
import numpy as np
import shapely
from PIL import Image

try:
    import cairocffi as cairo
except OSError:
    # Homebrew's cairo is not on the default library path on macOS, so the script restarts once with that path added.
    if sys.platform != "darwin" or "DYLD_FALLBACK_LIBRARY_PATH" in os.environ:
        raise
    os.execve(sys.executable, [sys.executable, *sys.argv], {**os.environ, "DYLD_FALLBACK_LIBRARY_PATH": "/opt/homebrew/lib:/usr/local/lib"})

RENDER_PATH = Path(__file__).resolve().parent
MAP_PATH = RENDER_PATH.parent
# The cache keeps the source tiles, so that a re-render after a style change skips the download.
CACHE_PATH = RENDER_PATH / ".cache"
LOGGER = logging.getLogger(__name__)

# A size that ends in _px is in canvas pixels, and a size that ends in _css is in CSS pixels at the render zoom.
TILE_CSS = 256  # Every tile set shares this grid, so that the sets differ only in sharpness.
BLEED_PX = 2  # Each tile carries this much of its neighbours, so that rotated tiles meet without seams.
BAND_ROWS = 4  # Rendering a few tile rows at a time bounds the memory that the script needs.
DOWNLOAD_PAD_CSS = 400  # The data beyond the drawn area keeps the water rings that lie near its edge whole.
WIDTH_SCALE = 1.35  # This factor turns the preset's widths, which are poster points, into CSS px at zoom 15.5.
EMPTY_CELL_COLOR = "#a1a1aa"  # The overview greys out the grid cells without a tile, so that the edge of the tiled area stands out.

TILEJSON_URL = "https://tiles.openfreemap.org/planet"
USER_AGENT = "map-background-renderer/1.0"

# Each area layer of the preset covers the OpenMapTiles features that this table lists.
AREA_GROUPS = {
    "landuse": ("landuse", {"residential"}),
    "industrial": ("landuse", {"industrial", "commercial", "retail", "railway", "quarry", "garages"}),
    "park": ("park", None),
    "cemetery": ("landuse", {"cemetery"}),
    "institution": ("landuse", {"school", "university", "college", "hospital", "kindergarten", "library"}),
    "recreation": ("landuse", {"pitch", "track", "playground", "stadium", "theme_park", "zoo"}),
    "airport": ("aeroway", {"aerodrome"}),
    "grass": ("landcover", {"grass", "farmland"}),
    "wood": ("landcover", {"wood"}),
    "wetland": ("landcover", {"wetland"}),
    "bare": ("landcover", {"sand", "rock"}),
}
# The roads run from smallest to largest, so that major roads draw on top.
ROAD_ORDER = ["path", "service", "minor", "tertiary", "major", "motorway"]

_ROAD_GROUPS = {
    "motorway": "motorway",
    "trunk": "major",
    "primary": "major",
    "secondary": "major",
    "tertiary": "tertiary",
    "minor": "minor",
    "busway": "minor",
    "raceway": "minor",
    "service": "service",
    "track": "service",
    "path": "path",
    "pedestrian": "path",
    "bridleway": "path",
    "footway": "path",
    "cycleway": "path",
    "steps": "path",
}


# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Zoom:
    """The zoom and scale that the tiles render at, with the zoom counted as MapLibre counts it, where the world is 512 CSS px wide at level 0."""

    level: float
    scale: int  # Each CSS pixel covers this many canvas pixels, and a scale of 2 keeps lines sharp on 2x screens.

    @property
    def world_css(self) -> float:
        return 512 * 2**self.level

    @property
    def tile_px(self) -> int:
        return TILE_CSS * self.scale

    @property
    def source_level(self) -> int:
        # A web map loads the source tiles of this level at this zoom, up to OpenFreeMap's most detailed level of 14.
        return max(0, min(14, math.floor(self.level)))

    @property
    def source_tile_css(self) -> float:
        return self.world_css / 2**self.source_level

    def get_point_css(self, lng: float, lat: float) -> tuple[float, float]:
        """Project a longitude and latitude to world CSS pixels with the web mercator projection."""
        s = math.sin(math.radians(lat))
        return (lng + 180) / 360 * self.world_css, (0.5 - math.log((1 + s) / (1 - s)) / (4 * math.pi)) * self.world_css

    def get_curve_value(self, stops: list[tuple[float, float]], base: float = 1.0) -> float:
        """Evaluate a MapLibre ``interpolate`` expression at this zoom."""
        if self.level <= stops[0][0]:
            return stops[0][1]
        for (z0, v0), (z1, v1) in zip(stops, stops[1:]):
            if self.level <= z1:
                t = (self.level - z0) / (z1 - z0) if base == 1 else (base ** (self.level - z0) - 1) / (base ** (z1 - z0) - 1)
                return v0 + (v1 - v0) * t
        return stops[-1][1]

    def get_width_px(self, width: float) -> float:
        """Turn a preset width into canvas pixels, thinner below zoom 15.5 and a little thicker above it."""
        return width * WIDTH_SCALE * self.get_curve_value([(11, 0.35), (15.5, 1), (18, 1.6)], 1.6) * self.scale


class Features:
    """The source geometry in canvas pixels, grouped by the way that the preset draws it."""

    def __init__(self, zoom: Zoom, origin_css: tuple[float, float]) -> None:
        self.zoom = zoom
        self.origin_css = origin_css
        self._groups: defaultdict[str, list] = defaultdict(list)

    def add_source_tile(self, tx: int, ty: int, tile: dict) -> None:
        """Add one decoded source tile, cut to its own extent so that neighbouring tiles do not overlap."""
        ox_css, oy_css = self.origin_css
        size_css = self.zoom.source_tile_css
        scale = self.zoom.scale

        def to_canvas(geom, extent):
            def move(coords):
                x_px = ((tx + coords[:, 0] / extent) * size_css - ox_css) * scale + BLEED_PX
                y_px = ((ty + coords[:, 1] / extent) * size_css - oy_css) * scale + BLEED_PX
                return np.column_stack([x_px, y_px])

            return shapely.transform(geom, move)

        for layer_name, layer in tile.items():
            extent = layer.get("extent", 4096)
            box = shapely.box(0, 0, extent, extent)
            # An outline drops its parts along the tile edge, where the tile cuts the shape rather than the shape ending.
            edge = box.exterior.buffer(extent * 0.0004)
            for feature in layer["features"]:
                for group, is_area_group in self._get_groups(layer_name, feature["properties"]):
                    geom = shapely.geometry.shape(feature["geometry"])
                    is_area = geom.geom_type in ("Polygon", "MultiPolygon")
                    if is_area != is_area_group:
                        continue
                    if is_area and not geom.is_valid:
                        geom = shapely.make_valid(geom)
                    geom = geom.intersection(box)
                    if geom.geom_type == "GeometryCollection":
                        # Clipping can leave stray points or lines, so the loop keeps only the parts of the feature's own kind.
                        kinds = ("Polygon", "MultiPolygon") if is_area else ("LineString", "MultiLineString")
                        geom = shapely.union_all([part for part in shapely.get_parts(geom) if part.geom_type in kinds])
                    if geom.is_empty:
                        continue
                    if is_area:
                        self._groups[f"{group}:fill"].append(to_canvas(geom, extent))
                        outline = geom.boundary.difference(edge)
                        if not outline.is_empty:
                            self._groups[f"{group}:outline"].append(to_canvas(outline, extent))
                    else:
                        self._groups[group].append(to_canvas(geom, extent))

    def get_geoms(self, group: str) -> list:
        """Get the geometry of one group, such as ``road:major`` or ``building:fill``."""
        return self._groups.get(group, [])

    @staticmethod
    def _get_groups(layer_name: str, props: dict) -> Iterator[tuple[str, bool]]:
        is_tunnel = props.get("brunnel") == "tunnel"
        feature_class = props.get("class")
        for group, (source_layer, classes) in AREA_GROUPS.items():
            if source_layer == layer_name and (classes is None or feature_class in classes):
                yield group, True
        if layer_name == "water" and not is_tunnel:
            yield "water", True
        elif layer_name == "waterway" and not is_tunnel and feature_class != "river":
            # The water layer already draws a river, and its centre line would run down the middle of it.
            yield "waterway", False
        elif layer_name == "building":
            yield "building", True
        elif layer_name == "aeroway" and feature_class in ("runway", "taxiway"):
            yield f"runway:{feature_class}", False
        elif layer_name == "transportation" and feature_class in ("rail", "transit"):
            if not is_tunnel:
                yield "rail", False
        elif layer_name == "transportation":
            road = "major" if feature_class == "motorway" and props.get("ramp") == 1 else _ROAD_GROUPS.get(feature_class)
            if road is None:
                return
            if is_tunnel:
                yield f"road:{road}:tunnel", False
                return
            is_driveway = road == "service" and props.get("service") == "driveway"
            yield ("road:service:driveway" if is_driveway else f"road:{road}"), False
            if props.get("brunnel") == "bridge":
                yield f"road:{road}:bridge", False


# ---------------------------------------------------------------------------


@dataclass(kw_only=True)
class Op:
    """One drawing step, composited as a single layer so that overlapping shapes and crossing lines do not darken."""

    geoms: list
    opacity: float
    use_clip: bool = False  # Clipping a huge shape such as the water to each band keeps drawing fast.

    def __post_init__(self) -> None:
        self.geoms = np.array(self.geoms, dtype=object)
        self.bounds_px = shapely.bounds(self.geoms) if len(self.geoms) else np.zeros((0, 4))

    def draw(self, ctx: cairo.Context, band_px: tuple[float, float, float, float]) -> None:
        """Draw the parts of this step that reach a band of the canvas."""
        x0, y0, x1, y1 = band_px
        pad_px = 64  # The pad is wider than any line, so that lines just outside the band still reach into it.
        b = self.bounds_px
        is_near = (b[:, 0] <= x1 + pad_px) & (b[:, 2] >= x0 - pad_px) & (b[:, 1] <= y1 + pad_px) & (b[:, 3] >= y0 - pad_px)
        geoms = self.geoms[is_near]
        if not len(geoms):
            return
        if self.use_clip:
            geoms = shapely.clip_by_rect(geoms, x0 - pad_px, y0 - pad_px, x1 + pad_px, y1 + pad_px)
        ctx.push_group()
        self._draw_content(ctx, geoms)
        ctx.pop_group_to_source()
        ctx.paint_with_alpha(self.opacity)

    def _draw_content(self, ctx: cairo.Context, geoms: np.ndarray) -> None:
        raise NotImplementedError


@dataclass(kw_only=True)
class Fill(Op):
    """Fill areas with a colour or a repeating pattern."""

    source: tuple[float, float, float] | cairo.Pattern

    def _draw_content(self, ctx: cairo.Context, geoms: np.ndarray) -> None:
        if isinstance(self.source, cairo.Pattern):
            ctx.set_source(self.source)
        else:
            ctx.set_source_rgb(*self.source)
        # orient_polygons gives every polygon the same winding, so that overlapping polygons fill as one shape.
        ctx.set_fill_rule(cairo.FILL_RULE_WINDING)
        for geom in geoms:
            _add_path(ctx, shapely.orient_polygons(geom))
        ctx.fill()


@dataclass(kw_only=True)
class Stroke(Op):
    """Draw lines that can be dashed, or doubled with clear space between them."""

    color: str
    width_px: float
    dash: str | list[float] = "solid"
    gap_px: float = 0.0

    def _draw_content(self, ctx: cairo.Context, geoms: np.ndarray) -> None:
        ctx.set_source_rgb(*_get_rgb(self.color))
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND if self.dash == "dotted" else cairo.LINE_CAP_BUTT)
        ctx.set_dash(_get_dash_px(self.dash, self.width_px) if isinstance(self.dash, str) else self.dash)
        for geom in geoms:
            _add_path(ctx, geom)
        if self.gap_px > 0:
            ctx.set_line_width(self.gap_px + 2 * self.width_px)
            ctx.stroke_preserve()
            ctx.set_operator(cairo.OPERATOR_CLEAR)
            ctx.set_line_width(self.gap_px)
            ctx.stroke()
            ctx.set_operator(cairo.OPERATOR_OVER)
        else:
            ctx.set_line_width(self.width_px)
            ctx.stroke()


# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    """Parse the arguments."""
    parser = argparse.ArgumentParser(description="Render the homepage's background map into WebP tiles.")
    parser.add_argument("--preset", type=Path, default=RENDER_PATH / "preset.json", help="Cartology preset that styles the map")
    parser.add_argument("--route", type=Path, default=MAP_PATH / "route.json", help="route that the map covers, as [lng, lat] pairs")
    parser.add_argument("--out", type=Path, default=MAP_PATH / "tiles", help="folder that receives one tile set per scale")
    parser.add_argument("--zoom", type=float, default=13, help="zoom level at which the tiles are drawn")
    parser.add_argument("--margin-css", type=float, default=1500, help="distance in CSS px around the route that the tiles cover") # 1500 covers a 2560x1440 screen.
    parser.add_argument("--quality", type=int, default=80, help="WebP quality from 1 to 100, where 100 is lossless") # 100 saves lossless tiles.
    parser.add_argument("--scales", type=int, nargs="+", default=[1, 2], help="pixel scales of the tile sets to render") # map.js picks between the 1x and 2x tiles.
    parser.add_argument("--overview", type=Path, default=RENDER_PATH / "overview.jpg", help="image of the whole stitched map, for a check by eye")

    args = parser.parse_args()
    check_args(args)
    return args


def check_args(args: argparse.Namespace) -> None:
    """Check the arguments."""
    if not args.preset.is_file():
        raise SystemExit(f"Invalid {args.preset=}")
    if not args.route.is_file():
        raise SystemExit(f"Invalid {args.route=}")
    if not 0 <= args.zoom <= 22:
        raise SystemExit(f"Invalid {args.zoom=}")
    if args.margin_css <= 0:
        raise SystemExit(f"Invalid {args.margin_css=}")
    if not 1 <= args.quality <= 100:
        raise SystemExit(f"Invalid {args.quality=}")
    if not set(args.scales) <= {1, 2}:
        raise SystemExit(f"Invalid {args.scales=}")
    if args.overview.suffix.lower() not in (".jpg", ".jpeg", ".webp"):
        raise SystemExit(f"Invalid {args.overview=}")


def _get_rgb(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.lstrip("#")
    return tuple(int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))


def _get_dash_px(dash: str, width_px: float) -> list[float]:
    # As in MapLibre, dash lengths are multiples of the line width.
    return {
        "dotted": [0.01 * width_px, 2.6 * width_px],
        "dashed": [4 * width_px, 3 * width_px],
        "dash-dot": [5 * width_px, 2.5 * width_px, 0.01 * width_px, 2.5 * width_px],
    }.get(dash, [])


def _add_path(ctx: cairo.Context, geom) -> None:
    if geom.is_empty:
        return
    if geom.geom_type.startswith("Multi") or geom.geom_type == "GeometryCollection":
        for part in geom.geoms:
            _add_path(ctx, part)
        return
    if geom.geom_type == "Polygon":
        rings, is_closed = [geom.exterior, *geom.interiors], True
    elif geom.geom_type in ("LineString", "LinearRing"):
        rings, is_closed = [geom], False
    else:
        return
    for ring in rings:
        coords = shapely.get_coordinates(ring)
        if len(coords) < 2:
            continue
        ctx.move_to(*coords[0])
        for x_px, y_px in coords[1:]:
            ctx.line_to(x_px, y_px)
        if is_closed:
            ctx.close_path()


def _make_pattern(kind: str, color: str, spacing: float, width: float, scale: int) -> cairo.SurfacePattern | None:
    # The pattern draws at full strength, and the layer's opacity applies when the whole fill is composited.
    size_px = max(4, round(spacing * 3)) * scale
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, size_px, size_px)
    ctx = cairo.Context(surf)
    ctx.set_source_rgb(*_get_rgb(color))
    if kind == "hatch":
        ctx.set_line_width(max(0.6, width * 1.4) * scale)
        for offset_px in (-size_px, 0, size_px):
            ctx.move_to(offset_px, size_px)
            ctx.line_to(offset_px + size_px, 0)
        ctx.stroke()
    elif kind == "dots":
        ctx.arc(size_px / 2, size_px / 2, max(0.55, width * 1.2) * scale, 0, 2 * math.pi)
        ctx.fill()
    else:
        return None
    pattern = cairo.SurfacePattern(surf)
    pattern.set_extend(cairo.EXTEND_REPEAT)
    return pattern


def _make_noise(width_px: float, height_px: float, cell_px: float, seed: int) -> Callable[[np.ndarray], np.ndarray]:
    # A smooth random field in [-1, 1], which is called value noise, makes the wobble of neighbouring rings agree.
    grid = np.random.default_rng(seed).uniform(-1, 1, (int(height_px / cell_px) + 3, int(width_px / cell_px) + 3))

    def noise(coords):
        gx = np.clip(coords[:, 0] / cell_px, 0, grid.shape[1] - 2.001)
        gy = np.clip(coords[:, 1] / cell_px, 0, grid.shape[0] - 2.001)
        ix, iy = gx.astype(int), gy.astype(int)
        fx, fy = gx - ix, gy - iy
        sx, sy = fx * fx * (3 - 2 * fx), fy * fy * (3 - 2 * fy)
        top = grid[iy, ix] * (1 - sx) + grid[iy, ix + 1] * sx
        bottom = grid[iy + 1, ix] * (1 - sx) + grid[iy + 1, ix + 1] * sx
        return top * (1 - sy) + bottom * sy

    return noise


def _make_water_ops(features: Features, preset: dict, zoom: Zoom, canvas_size_px: tuple[int, int]) -> list[Op]:
    water, palette = preset["water"], preset["palette"]
    if not water["enabled"]:
        return []
    shape = shapely.union_all(features.get_geoms("water:fill"))
    if shape.is_empty:
        return []
    ops: list[Op] = [Fill(geoms=[shape], source=_get_rgb(palette["water"]), opacity=1, use_clip=True)]

    # Each ring is a true distance band from the shore, so the rings keep their shape at sharp corners.
    simple = shape.simplify(0.4 * zoom.scale)
    wobble_px = water["jitter"] * water["spacing"] * zoom.scale
    noise_x = _make_noise(*canvas_size_px, water["jitterScale"] * zoom.scale, seed=1)
    noise_y = _make_noise(*canvas_size_px, water["jitterScale"] * zoom.scale, seed=2)
    distance_px, step_px = 0.0, water["spacing"] * 1.3 * zoom.scale
    for i in range(water["rings"] if zoom.level >= 12 else 0):
        distance_px += step_px
        step_px *= water["growth"]
        opacity = water["opacity"] * water["falloff"] ** (i + 1)
        if opacity < 0.01:
            break
        inner = simple.buffer(-distance_px, quad_segs=6)
        if inner.is_empty:
            break
        ring = shapely.segmentize(inner.boundary, 3 * zoom.scale)
        if wobble_px > 0:
            ring = shapely.transform(ring, lambda c: c + wobble_px * np.column_stack([noise_x(c), noise_y(c)]))
        ops.append(Stroke(geoms=[ring], color=palette["waterLines"], width_px=water["lineWidth"] * WIDTH_SCALE * zoom.scale, opacity=opacity, use_clip=True))

    ops.append(Stroke(geoms=[shape.boundary], color=palette["waterLines"], width_px=zoom.get_width_px(water["shoreWidth"]), opacity=water["opacity"], use_clip=True))
    return ops


def _make_ops(features: Features, preset: dict, zoom: Zoom, canvas_size_px: tuple[int, int]) -> list[Op]:
    # The layers draw from the ground up, so that the roads sit on top of the areas, water and buildings.
    layers = preset["layers"]
    ops: list[Op] = []

    def is_shown(layer):
        return layer["show"] and zoom.level >= layer.get("minzoom", 0)

    def add_stroke(geoms, color, width_px, opacity, dash="solid", gap_px=0.0):
        if geoms and opacity > 0 and width_px > 0:
            ops.append(Stroke(geoms=geoms, color=color, width_px=width_px, opacity=opacity, dash=dash, gap_px=gap_px))

    def add_area(name, layer):
        fills = features.get_geoms(f"{name}:fill")
        if layer.get("fillOpacity", 0) > 0 and fills:
            ops.append(Fill(geoms=fills, source=_get_rgb(layer["fill"]), opacity=layer["fillOpacity"]))
        pattern = layer.get("pattern", "none") != "none" and _make_pattern(layer["pattern"], layer["patternColor"], layer["patternSpacing"], layer["patternWidth"], zoom.scale)
        if pattern and fills:
            ops.append(Fill(geoms=fills, source=pattern, opacity=layer["patternOpacity"]))
        if layer.get("outline") and layer.get("outlineWidth", 0) > 0:
            add_stroke(features.get_geoms(f"{name}:outline"), layer["outlineColor"], zoom.get_width_px(layer["outlineWidth"]), layer["outlineOpacity"], layer["outlineDash"])

    for name in AREA_GROUPS:
        if is_shown(layers[name]):
            add_area(name, layers[name])

    ops += _make_water_ops(features, preset, zoom, canvas_size_px)

    waterway = layers["waterway"]
    if is_shown(waterway):
        add_stroke(features.get_geoms("waterway"), waterway["color"], zoom.get_width_px(waterway["width"]), waterway["opacity"], waterway["dash"])

    if is_shown(layers["building"]):
        add_area("building", layers["building"])

    runway = layers["runway"]
    if is_shown(runway):
        geoms = features.get_geoms("runway:runway") + (features.get_geoms("runway:taxiway") if runway["taxiways"] else [])
        add_stroke(geoms, runway["color"], zoom.get_width_px(runway["width"]), runway["opacity"], runway["dash"])

    # Tunnels are faint and dashed, so that they read as underground.
    for name in ROAD_ORDER:
        road = layers[name]
        if is_shown(road):
            add_stroke(features.get_geoms(f"road:{name}:tunnel"), road["color"], zoom.get_width_px(road["width"]), road["opacity"] * 0.35, "dashed")

    rail = layers["rail"]
    if is_shown(rail):
        add_stroke(features.get_geoms("rail"), rail["color"], zoom.get_width_px(rail["width"]), rail["opacity"], rail["dash"])
        if rail.get("ties"):
            ties_px = zoom.get_width_px(rail["width"] * 3.2)
            add_stroke(features.get_geoms("rail"), rail["color"], ties_px, rail["opacity"], [0.12 * ties_px, 2.2 * ties_px])

    bridge = layers["bridge"]
    for name in ROAD_ORDER:
        road = layers[name]
        if not is_shown(road):
            continue
        if is_shown(bridge):
            # A pale band under bridges lifts them off the water.
            add_stroke(features.get_geoms(f"road:{name}:bridge"), bridge["color"], zoom.get_width_px(road["width"] + bridge["width"] * 5), bridge["opacity"])
        geoms = features.get_geoms(f"road:{name}")
        if name == "service" and road.get("driveways"):
            geoms = geoms + features.get_geoms("road:service:driveway")
        gap_px = zoom.get_curve_value([(11, 1.5), (15.5, 4), (18, 7)]) * zoom.scale if name == "motorway" and road.get("double") else 0
        add_stroke(geoms, road["color"], zoom.get_width_px(road["width"]), road["opacity"], road["dash"], gap_px)
    return ops


def _render_band(ops: list[Op], paper: str, width_px: int, y0_px: int, y1_px: int) -> np.ndarray:
    surf = cairo.ImageSurface(cairo.FORMAT_RGB24, width_px, y1_px - y0_px)
    ctx = cairo.Context(surf)
    ctx.set_source_rgb(*_get_rgb(paper))
    ctx.paint()
    # Drawing in whole-canvas coordinates keeps the patterns aligned from band to band.
    ctx.translate(0, -y0_px)
    for op in ops:
        op.draw(ctx, (0, y0_px, width_px, y1_px))
    surf.flush()
    bgra = np.ndarray((y1_px - y0_px, surf.get_stride() // 4, 4), np.uint8, surf.get_data())
    return np.ascontiguousarray(bgra[:, :width_px, 2::-1])


def _fetch_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except OSError:
            if attempt == 3:
                raise
            time.sleep(1 + attempt * 2)
    raise AssertionError("unreachable")


def render_tile_set(zoom: Zoom, preset: dict, args: argparse.Namespace, use_overview: bool) -> None:
    """Render the tiles at one scale, with the manifest that map.js reads, into a folder such as ``tiles/2x``."""
    start = time.monotonic()
    tile_px = zoom.tile_px

    # Lay a tile grid over the corridor that the camera can see from the route.
    route = shapely.LineString([zoom.get_point_css(lng, lat) for lng, lat in json.loads(args.route.read_text())])
    # The route crosses itself at the Longfellow rotary, and GEOS buffers such a line short unless the line is split there first.
    corridor = shapely.node(route).buffer(args.margin_css)
    min_x_css, min_y_css, max_x_css, max_y_css = corridor.bounds
    col0, row0 = math.floor(min_x_css / TILE_CSS), math.floor(min_y_css / TILE_CSS)
    cols, rows = math.ceil(max_x_css / TILE_CSS) - col0, math.ceil(max_y_css / TILE_CSS) - row0
    origin_css = (col0 * TILE_CSS, row0 * TILE_CSS)
    canvas_size_px = (cols * tile_px + 2 * BLEED_PX, rows * tile_px + 2 * BLEED_PX)
    LOGGER.info("Grid of %dx%d tiles at %dx, canvas %dx%d px", cols, rows, zoom.scale, *canvas_size_px)

    # Read the source tiles under the grid.
    template = json.loads(_fetch_bytes(TILEJSON_URL))["tiles"][0]
    version = template.split("/")[-4]
    if CACHE_PATH.exists():
        for stale in CACHE_PATH.iterdir():
            if stale.name != version:
                shutil.rmtree(stale)
    level, size_css = zoom.source_level, zoom.source_tile_css
    tx0, ty0 = math.floor((origin_css[0] - DOWNLOAD_PAD_CSS) / size_css), math.floor((origin_css[1] - DOWNLOAD_PAD_CSS) / size_css)
    tx1 = math.floor((origin_css[0] + cols * TILE_CSS + DOWNLOAD_PAD_CSS) / size_css)
    ty1 = math.floor((origin_css[1] + rows * TILE_CSS + DOWNLOAD_PAD_CSS) / size_css)
    features = Features(zoom, origin_css)
    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            path = CACHE_PATH / version / f"{level}_{tx}_{ty}.pbf"
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(_fetch_bytes(template.format(z=level, x=tx, y=ty)))
            data = path.read_bytes()
            if data[:2] == b"\x1f\x8b":
                data = gzip.decompress(data)
            features.add_source_tile(tx, ty, mapbox_vector_tile.decode(data, default_options={"y_coord_down": True}))
    LOGGER.info("Read %d source tiles (%.0fs)", (tx1 - tx0 + 1) * (ty1 - ty0 + 1), time.monotonic() - start)

    # Style the features.
    ops = _make_ops(features, preset, zoom, canvas_size_px)
    LOGGER.info("Styled (%.0fs)", time.monotonic() - start)

    # Render a few rows at a time, and keep only the tiles that the camera can reach.
    out = args.out / f"{zoom.scale}x"
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.webp"):
        old.unlink()
    save_options = {"lossless": True, "quality": 100, "method": 6} if args.quality == 100 else {"quality": args.quality, "method": 6}
    # The overview has one pixel per CSS pixel, which keeps the file small.
    overview = Image.new("RGB", (cols * TILE_CSS, rows * TILE_CSS), EMPTY_CELL_COLOR) if use_overview else None
    tile_names, total_bytes = [], 0
    for band_row0 in range(0, rows, BAND_ROWS):
        band_row1 = min(rows, band_row0 + BAND_ROWS)
        y0_px = band_row0 * tile_px
        pixels = _render_band(ops, preset["palette"]["paper"], canvas_size_px[0], y0_px, band_row1 * tile_px + 2 * BLEED_PX)
        for row in range(band_row0, band_row1):
            for col in range(cols):
                x_css, y_css = origin_css[0] + col * TILE_CSS, origin_css[1] + row * TILE_CSS
                if not corridor.intersects(shapely.box(x_css, y_css, x_css + TILE_CSS, y_css + TILE_CSS)):
                    continue
                top_px = (row - band_row0) * tile_px
                crop = pixels[top_px : top_px + tile_px + 2 * BLEED_PX, col * tile_px : (col + 1) * tile_px + 2 * BLEED_PX]
                path = out / f"{col}_{row}.webp"
                Image.fromarray(crop).save(path, "WEBP", **save_options)
                total_bytes += path.stat().st_size
                tile_names.append(f"{col}_{row}")
                if use_overview:
                    # The overview reads each tile back from its file, so that it shows the tiles as the site serves them.
                    with Image.open(path) as tile:
                        inner = tile.crop((BLEED_PX, BLEED_PX, BLEED_PX + tile_px, BLEED_PX + tile_px))
                        overview.paste(inner.resize((TILE_CSS, TILE_CSS), Image.LANCZOS), (col * TILE_CSS, row * TILE_CSS))
        LOGGER.info("Rendered rows %d/%d (%.0fs)", band_row1, rows, time.monotonic() - start)

    # Write the manifest that map.js reads, with every size in CSS pixels.
    manifest = {
        "zoom": zoom.level,
        "worldSize": zoom.world_css,
        "origin": origin_css,
        "tileSize": TILE_CSS,
        "bleed": BLEED_PX / zoom.scale,
        "paper": preset["palette"]["paper"],
        "tiles": tile_names,
        "source": version,
        "generated": time.strftime("%Y-%m-%d"),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, separators=(",", ":")))
    LOGGER.info("Wrote %d tiles, %.1f MB, to %s", len(tile_names), total_bytes / 1e6, out)

    if use_overview:
        # Save the tiles stitched together as one lossy image.
        overview.save(args.overview, quality=80)
        LOGGER.info("Wrote the overview, %.1f MB, to %s", args.overview.stat().st_size / 1e6, args.overview)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = parse_args()
    preset = json.loads(args.preset.read_text())

    # Render a tile set at each scale, and stitch the sharpest set into the overview.
    for scale in sorted(set(args.scales)):
        render_tile_set(Zoom(args.zoom, scale), preset, args, use_overview=scale == max(args.scales))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
