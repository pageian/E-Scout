"""Coordinate systems and the analysis grid."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from pyproj import Transformer
from rasterio.transform import from_origin
from affine import Affine

# All NS GIS services publish NAD83(CSRS) / UTM 20N. Analysis happens here;
# WGS84 is only for input/output coordinates.
WORK_CRS = "EPSG:2961"
WGS84 = "EPSG:4326"

_to_work = Transformer.from_crs(WGS84, WORK_CRS, always_xy=True)
_to_wgs = Transformer.from_crs(WORK_CRS, WGS84, always_xy=True)


def lonlat_to_xy(lon: float, lat: float) -> tuple[float, float]:
    return _to_work.transform(lon, lat)


def xy_to_lonlat(x: float, y: float) -> tuple[float, float]:
    return _to_wgs.transform(x, y)


def parse_latlon(s: str) -> tuple[float, float]:
    """'44.87,-64.21' -> (lat, lon)."""
    parts = [p.strip() for p in s.split(",")]
    if len(parts) != 2:
        raise ValueError(f"expected LAT,LON, got {s!r}")
    lat, lon = float(parts[0]), float(parts[1])
    if not (43 <= lat <= 47.5 and -67 <= lon <= -59.5):
        raise ValueError(f"{s!r} is not in Nova Scotia (expected LAT,LON order)")
    return lat, lon


@dataclass(frozen=True)
class Grid:
    """A north-up raster grid in WORK_CRS."""

    xmin: float
    ymin: float
    xmax: float
    ymax: float
    res: float

    @classmethod
    def around(cls, bounds: tuple[float, float, float, float], res: float, buffer: float) -> "Grid":
        xmin, ymin, xmax, ymax = bounds
        xmin = math.floor((xmin - buffer) / res) * res
        ymin = math.floor((ymin - buffer) / res) * res
        xmax = math.ceil((xmax + buffer) / res) * res
        ymax = math.ceil((ymax + buffer) / res) * res
        return cls(xmin, ymin, xmax, ymax, res)

    @property
    def width(self) -> int:
        return int(round((self.xmax - self.xmin) / self.res))

    @property
    def height(self) -> int:
        return int(round((self.ymax - self.ymin) / self.res))

    @property
    def shape(self) -> tuple[int, int]:
        return (self.height, self.width)

    @property
    def transform(self) -> Affine:
        return from_origin(self.xmin, self.ymax, self.res, self.res)

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        return (self.xmin, self.ymin, self.xmax, self.ymax)

    def cell_center(self, row: int, col: int) -> tuple[float, float]:
        return (self.xmin + (col + 0.5) * self.res, self.ymax - (row + 0.5) * self.res)

    def rowcol(self, x: float, y: float) -> tuple[int, int]:
        return int((self.ymax - y) // self.res), int((x - self.xmin) // self.res)

    def bbox_lonlat(self) -> tuple[float, float, float, float]:
        xs = np.array([self.xmin, self.xmax, self.xmin, self.xmax])
        ys = np.array([self.ymin, self.ymin, self.ymax, self.ymax])
        lon, lat = _to_wgs.transform(xs, ys)
        return float(min(lon)), float(min(lat)), float(max(lon)), float(max(lat))
