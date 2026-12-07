# SPDX-License-Identifier: AGPL-3.0-only
"""Blurred coordinates of camera-trap locations (since 2026-12-07).

Why: a camera's exact position shown on a public map is an invitation to
steal it. Every location therefore carries a second, shifted point,
``latitude_public`` / ``longitude_public``: the true point moved exactly
:data:`BLUR_DISTANCE_M` metres in a random direction.

The shifted point is **stored**, not computed per request, so it does not
jump between page loads (averaging many jittered answers would give the true
point back). A ct_db trigger (``ct_blur_location_coords``, created by
``scripts/init_coord_blur.py``) fills it on INSERT and draws a new one only
when the true coordinates change, so every write path is covered: both hosts
(biomon, myproject), imports, scripts, manual SQL.

Who sees what:

* exact: an admin, and a person who **manages** an institution the location
  belongs to (``access.manage_institution_ids``). Public locations are no
  exception.
* shifted: everybody else, anonymous visitors and verifiers included.
* data downloads (DwC/GBIF export) keep exact coordinates: they are already
  limited to the institutions the person may export from.

Analytics that do not show coordinates (gap-analysis grid, distances, kernels)
keep computing on the exact point; only what reaches the browser is shifted.

Changing the distance: edit :data:`BLUR_DISTANCE_M`, then
``python -m scripts.init_coord_blur --apply --recompute`` (recreates the trigger
function with the new distance and draws new shifted points for all locations).
Note that anyone who saved the old shifted points can intersect the two circles,
so do not change it back and forth.
"""
from sqlalchemy import select

from . import access

#: Distance between the true and the shown point, metres. Baked into the
#: trigger function by scripts/init_coord_blur.py; rerun it after a change.
BLUR_DISTANCE_M = 100

#: Fallback when a shifted point is missing (trigger not installed yet, a test
#: database): round to 2 decimals, about 1 km. Never the exact point.
FALLBACK_DECIMALS = 2

TABLE = 'locations'
LAT, LON = 'latitude', 'longitude'
LAT_PUB, LON_PUB = 'latitude_public', 'longitude_public'
FUNCTION = 'ct_blur_location_coords'
TRIGGER = 'trg_ct_blur_location_coords'


def ddl_statements(distance_m=BLUR_DISTANCE_M):
    """SQL that adds the columns and (re)creates the trigger. Idempotent."""
    d = float(distance_m)
    if not 1 <= d <= 100000:
        raise ValueError('blur distance must be 1..100000 m')
    return [
        f'ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {LAT_PUB} NUMERIC(10, 5)',
        f'ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS {LON_PUB} NUMERIC(10, 5)',
        _function_sql(d, LAT, LON, LAT_PUB, LON_PUB, FUNCTION),
        f"COMMENT ON FUNCTION {FUNCTION}() IS 'blur distance {d:g} m'",
        f'DROP TRIGGER IF EXISTS {TRIGGER} ON {TABLE}',
        f'CREATE TRIGGER {TRIGGER} BEFORE INSERT OR UPDATE ON {TABLE} '
        f'FOR EACH ROW EXECUTE FUNCTION {FUNCTION}()',
    ]


def _function_sql(d, lat, lon, lat_pub, lon_pub, name):
    # A shifted column set to NULL (or a new row) gets a fresh point; a changed
    # true point gets a fresh one; any other UPDATE keeps the stored one, so
    # nobody "moves" the public point by hand without moving the real one.
    return f"""
CREATE OR REPLACE FUNCTION {name}() RETURNS trigger AS $$
DECLARE
    bearing double precision;
BEGIN
    IF TG_OP = 'INSERT'
       OR NEW.{lat} IS DISTINCT FROM OLD.{lat}
       OR NEW.{lon} IS DISTINCT FROM OLD.{lon}
       OR NEW.{lat_pub} IS NULL OR NEW.{lon_pub} IS NULL THEN
        IF NEW.{lat} IS NULL OR NEW.{lon} IS NULL THEN
            NEW.{lat_pub} := NULL;
            NEW.{lon_pub} := NULL;
        ELSE
            bearing := random() * 2 * pi();
            NEW.{lat_pub} := NEW.{lat}::double precision + {d} * cos(bearing) / 111320.0;
            NEW.{lon_pub} := NEW.{lon}::double precision + {d} * sin(bearing)
                / (111320.0 * cos(radians(NEW.{lat}::double precision)));
        END IF;
    ELSE
        NEW.{lat_pub} := OLD.{lat_pub};
        NEW.{lon_pub} := OLD.{lon_pub};
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql"""


def fallback(lat, lon):
    if lat is None or lon is None:
        return None, None
    return round(float(lat), FALLBACK_DECIMALS), round(float(lon), FALLBACK_DECIMALS)


def shown(exact, lat, lon, lat_pub, lon_pub):
    """The (lat, lon) floats to send: exact or shifted. Never exact by accident."""
    if exact:
        return (None if lat is None else float(lat), None if lon is None else float(lon))
    if lat_pub is None or lon_pub is None:
        return fallback(lat, lon)
    return float(lat_pub), float(lon_pub)


class CoordView:
    """Decides, per location, whether ``user`` gets the exact point.

    Build one per request: ``CoordView(session, current_user)``. Pass
    ``institution_ids`` to use another list than the managed one.
    """

    def __init__(self, session, user, institution_ids=None):
        self._session = session
        self.all_exact = access.is_admin(user)
        self._inst_ids = (set(int(i) for i in institution_ids) if institution_ids is not None
                          else set(access.manage_institution_ids(user)))
        self._loc_ids = None

    @property
    def exact_location_ids(self):
        if self._loc_ids is None:
            if self.all_exact or not self._inst_ids:
                self._loc_ids = set()
            else:
                from .models import location_institutions as li
                rows = self._session.execute(
                    select(li.c.location_id).where(li.c.institution_id.in_(self._inst_ids)))
                self._loc_ids = {r[0] for r in rows}
        return self._loc_ids

    def exact(self, location_id):
        return self.all_exact or location_id in self.exact_location_ids

    def point(self, location_id, lat, lon, lat_pub, lon_pub):
        return shown(self.exact(location_id), lat, lon, lat_pub, lon_pub)
