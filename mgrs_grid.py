"""WGS84 MGRS grids, projected from metre-aligned UTM coordinates offline."""
from dataclasses import dataclass
from functools import lru_cache
import math
import re

import mgrs
from pyproj import Transformer

SPACING_OPTIONS_M = (100, 1000, 10000)
MIN_LATITUDE, MAX_LATITUDE = -80.0, 84.0
BANDS = 'CDEFGHJKLMNPQRSTUVWX'


def grid_regions(west, south, east, north):
    """Intersect MGRS grid zone designators, including Norway/Svalbard zones."""
    for index, band in enumerate(BANDS):
        bottom = -80 + index * 8
        top = 84 if band == 'X' else bottom + 8
        if top <= south or bottom >= north:
            continue
        for zone in range(1, 61):
            left, right = -180 + (zone - 1) * 6, -180 + zone * 6
            if band == 'V':
                if zone == 31:
                    right = 3
                elif zone == 32:
                    left = 3
            if band == 'X':
                if zone in (32, 34, 36):
                    continue
                if zone in (31, 33, 35, 37):
                    left, right = {31: (0, 9), 33: (9, 21), 35: (21, 33), 37: (33, 42)}[zone]
            if right > west and left < east:
                yield zone, band, (max(west, left), max(south, bottom), min(east, right), min(north, top))


@lru_cache(maxsize=120)
def utm_transformers(zone, northern):
    epsg = (32600 if northern else 32700) + zone
    return (Transformer.from_crs(4326, epsg, always_xy=True),
            Transformer.from_crs(epsg, 4326, always_xy=True))


def format_reference(reference, precision):
    match = re.fullmatch(r'(\d{1,2}[C-HJ-NP-X])([A-HJ-NP-Z]{2})(\d*)', reference)
    if match is None or len(match[3]) != precision * 2:
        raise ValueError('MGRS座標を変換できませんでした。')
    return f'{match[1]} {match[2]} {match[3][:precision]} {match[3][precision:]}'


def _clip(a, b, bounds):
    """Clip one sampled curve segment to its geographic grid zone rectangle."""
    west, south, east, north = bounds
    lower, upper = 0.0, 1.0
    for origin, delta, minimum, maximum in (
        (a[0], b[0] - a[0], west, east), (a[1], b[1] - a[1], south, north),
    ):
        if abs(delta) < 1e-14:
            if not minimum <= origin <= maximum:
                return None
        else:
            first, last = sorted(((minimum - origin) / delta, (maximum - origin) / delta))
            lower, upper = max(lower, first), min(upper, last)
            if lower >= upper:
                return None
    return tuple((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])) for t in (lower, upper))


@dataclass(frozen=True)
class MGRSGrid:
    spacing_m: int = 1000

    def __post_init__(self):
        if type(self.spacing_m) is not int or self.spacing_m not in SPACING_OPTIONS_M:
            raise ValueError('MGRSグリッドの間隔は100m、1km、10kmから選択してください。')

    @property
    def precision(self):
        return 5 - int(math.log10(self.spacing_m))

    def reference(self, latitude, longitude):
        return format_reference(mgrs.MGRS().toMGRS(latitude, longitude, MGRSPrecision=self.precision), self.precision)

    def features(self, bounds, label_spacing_m=1000):
        """Yield bounded line/label features in (longitude, latitude).

        Curve samples use fixed 500m UTM multiples, so overlapping pages share
        exactly the same geometry. Lines stay aligned to each zone's UTM origin;
        they are never re-centred on a page or approximated as true-north lines.
        Labels identify intersections (easting first, northing second). Dense
        grids keep every line while labelling less frequently for legibility.
        """
        converter = mgrs.MGRS()
        label_step = max(self.spacing_m, label_spacing_m)
        for zone, band, region in grid_regions(*bounds):
            west, south, east, north = region
            forward, inverse = utm_transformers(zone, south >= 0)
            emin, nmin, emax, nmax = forward.transform_bounds(*region, densify_pts=21)
            # A full sample of padding covers extrema between boundary samples.
            emin, nmin = math.floor(emin / 500) * 500 - 500, math.floor(nmin / 500) * 500 - 500
            emax, nmax = math.ceil(emax / 500) * 500 + 500, math.ceil(nmax / 500) * 500 + 500
            for axis in (0, 1):
                minimum, maximum = (emin, emax) if axis == 0 else (nmin, nmax)
                start, stop = (nmin, nmax) if axis == 0 else (emin, emax)
                for fixed in range(math.ceil(minimum / self.spacing_m) * self.spacing_m, maximum + 1, self.spacing_m):
                    points = [inverse.transform(fixed, value) if axis == 0 else inverse.transform(value, fixed)
                              for value in range(start, stop + 1, 500)]
                    for a, b in zip(points, points[1:]):
                        clipped = _clip(a, b, region)
                        if clipped:
                            yield 'line', clipped, fixed % 100000 == 0
            # Explicit zone/band boundaries prevent one zone's grid continuing
            # into another. Page borders themselves need no extra border line.
            for visible, a, b in (
                (west > bounds[0], (west, south), (west, north)),
                (east < bounds[2], (east, south), (east, north)),
                (south > bounds[1], (west, south), (east, south)),
                (north < bounds[3], (west, north), (east, north)),
            ):
                if visible:
                    yield 'line', (a, b), True
            for easting in range(math.ceil(emin / label_step) * label_step, emax + 1, label_step):
                for northing in range(math.ceil(nmin / label_step) * label_step, nmax + 1, label_step):
                    lon, lat = inverse.transform(easting, northing)
                    if west + 1e-9 < lon < east - 1e-9 and south + 1e-9 < lat < north - 1e-9:
                        # A 1cm offset avoids floating-point truncation to the
                        # preceding square at exact kilometre/100km boundaries.
                        reference = converter.UTMToMGRS(zone, 'N' if south >= 0 else 'S',
                                                       easting + 0.01, northing + 0.01, self.precision)
                        yield 'label', (lon, lat), format_reference(reference, self.precision)
