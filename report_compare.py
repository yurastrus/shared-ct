# SPDX-License-Identifier: AGPL-3.0-only
"""Comparison with past years for the camera-trap report (Beta).

Everything is computed live from ct_db with the counting rules of
``gap_analysis.fetch_gap_data``. The precomputed trend tables are not used:
they are refreshed on demand (found stale), mix summer and winter surveys and
ignore the consensus.

Windows
-------
Every year is read in the same calendar window. Summer and winter surveys use
different designs (systematic points against roads and trails), so they are
never mixed: a period that spans both is split into a cold window
(1 Nov - 30 Apr, one season even though it crosses New Year, "2025/26") and a
warm one (1 May - 31 Oct). The borders come from the survey dates on production
(Dec 2026): April belongs to winter surveys, October to summer ones.

Moved cameras
-------------
Positions often change between years, so a difference may show moved cameras
instead of a change in animals. Each year is therefore compared twice: over all
points, and over points matched with the report year (the same location, or two
locations within ``MATCH_RADIUS_M``; one to one).

The module states intervals, never trends: with overlapping bootstrap intervals
the only answer is "within the error".
"""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from math import asin, cos, radians, sin, sqrt
from statistics import median

from sqlalchemy import text

from . import gap_analysis as ga
from .consensus import consensus_ctes
from .coord_privacy import shown

COLD_FROM, COLD_TO = (11, 1), (4, 30)
WARM_FROM, WARM_TO = (5, 1), (10, 31)
MIN_SEASON_OVERLAP_DAYS = 28    # a shorter tail of the other season is dropped

MATCH_RADIUS_M = 100
SHOWN_YEARS = 5                 # columns of the species tables; charts show every year

BOOTSTRAP_N = 2000
BOOTSTRAP_SEED = 465430
MIN_CAMERAS_CI = 5              # fewer cameras: no interval, the year is marked
LOW_EFFORT_SHARE = 0.5          # of the median camera-days of the compared years

EARTH_RADIUS_M = 6371008.8


# ─── Distances ────────────────────────────────────────────────────────────────

def distance_m(a, b):
    """Great-circle distance between two (lat, lon) points, metres."""
    la1, lo1, la2, lo2 = (radians(float(v)) for v in (*a, *b))
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return 2 * EARTH_RADIUS_M * asin(min(1.0, sqrt(h)))


def distance_stats(points):
    """Nearest-neighbour distances (min, mean, max) and the largest distance, km.

    ``points`` are (lat, lon). None with fewer than two points.
    """
    points = list(points)
    if len(points) < 2:
        return None
    nearest = [float('inf')] * len(points)
    span = 0.0
    for i, a in enumerate(points):
        for j in range(i + 1, len(points)):
            d = distance_m(a, points[j])
            nearest[i] = min(nearest[i], d)
            nearest[j] = min(nearest[j], d)
            span = max(span, d)
    return {'n': len(points), 'min': min(nearest) / 1000, 'mean': sum(nearest) / len(nearest) / 1000,
            'max': max(nearest) / 1000, 'span': span / 1000}


def display_point(info, exact=True):
    """(lat, lon) the reader may know: the exact one or the shifted one."""
    if exact:
        return info['lat'], info['lon']
    return shown(False, info['lat'], info['lon'], info.get('lat_pub'), info.get('lon_pub'))


def location_distances(data, location_ids, exact=True):
    """distance_stats over the locations whose point was measured on site.

    Computed from the points the reader may see: distances between exact points
    next to shifted coordinates would help to undo the shift.
    """
    return distance_stats(display_point(data.locations[lid], exact) for lid in sorted(location_ids)
                          if lid in data.locations and data.locations[lid].get('precise', True))


# ─── Windows ──────────────────────────────────────────────────────────────────

@dataclass
class Window:
    kind: str                   # 'cold' or 'warm'
    start: date
    end: date
    stats: dict = field(default=None)   # None: no monitoring in this window
    low: bool = False

    @property
    def label(self):
        if self.start.year == self.end.year and self.kind == 'cold' and self.start.month >= COLD_FROM[0]:
            return f'{self.start.year}/{str(self.start.year + 1)[2:]}'
        if self.start.year == self.end.year:
            return str(self.start.year)
        return f'{self.start.year}/{str(self.end.year)[2:]}'


def shift_years(d, k):
    try:
        return d.replace(year=d.year + k)
    except ValueError:                       # 29 February
        return d.replace(year=d.year + k, day=28)


def _season_instances(start, end):
    """[(kind, season start, season end)] of every season touching the period."""
    out = []
    for y in range(start.year - 1, end.year + 1):
        out.append(('warm', date(y, *WARM_FROM), date(y, *WARM_TO)))
        out.append(('cold', date(y, *COLD_FROM), date(y + 1, *COLD_TO)))
    return [(k, s, e) for k, s, e in out if s <= end and e >= start]


def base_windows(start, end, today=None):
    """Windows of the report year.

    A period inside one season is taken as it is. A longer one gives one window
    per season: for each kind the season overlapping the period most (the later
    one on a tie). The cold season is taken whole, also the months before the
    period, so that a calendar year 2025 is compared by winter 2024/25 and
    summer 2025. A season still running is cut at ``today`` in every year.
    """
    today = today or date.today()
    inst = _season_instances(start, end)
    if len(inst) == 1:
        windows = [Window(inst[0][0], start, end)]
    else:
        best = {}
        for kind, s, e in inst:
            days = (min(e, end) - max(s, start)).days + 1
            if kind not in best or days >= best[kind][0]:
                best[kind] = (days, s, e)
        keep = {k: v for k, v in best.items() if v[0] >= MIN_SEASON_OVERLAP_DAYS}
        if not keep:
            k = max(best, key=lambda x: best[x][0])
            keep = {k: best[k]}
        windows = [Window(k, s, e) if k == 'cold' else Window(k, max(s, start), min(e, end))
                   for k, (_n, s, e) in keep.items()]
    for w in windows:
        if w.start <= today < w.end:
            w.end = today
    return sorted(windows, key=lambda w: w.start)


def past_window(window, k):
    """The same window ``k`` years earlier."""
    end = shift_years(window.end, -k)
    if (window.end + timedelta(days=1)).day == 1 and window.end.month == 2:
        end = date(end.year, 3, 1) - timedelta(days=1)     # end of February stays the end
    return Window(window.kind, shift_years(window.start, -k), end)


def windows_with_data(window, days, first_year=None):
    """[Window] from the first year with data to the report year, gaps included.

    ``days`` are dates with verified series. Years before ``first_year`` (by the
    window's start) are left out. The second value is the set of labels with data.
    """
    if not days:
        return [window], set()
    out, monitored = [window], set()
    if any(window.start <= d <= window.end for d in days):
        monitored.add(window.label)
    floor = max(min(days).year - 1, first_year or 0)
    k, pending = 1, []
    while shift_years(window.start, -k).year >= floor:
        w = past_window(window, k)
        pending.append(w)
        if any(w.start <= d <= w.end for d in days):
            monitored.add(w.label)
            out = pending[::-1] + out        # years without monitoring in between stay
            pending = []
        k += 1
    return out, monitored


# ─── One year ─────────────────────────────────────────────────────────────────

def year_stats(data, exact=True):
    """Pure: numbers of one window from its GapData."""
    cameras = {lid: len(days) for lid, days in data.effort_days.items() if days}
    records = defaultdict(dict)
    for lid, per in data.detections.items():
        for sid, days in per.items():
            if sid in data.species and days:
                records[sid][lid] = len(days)
    return {
        'cameras': cameras,
        'camera_days': sum(cameras.values()),
        'pending_days': sum(len(v) for v in data.pending_days.values()),
        'months': len({(d.year, d.month) for v in data.effort_days.values() for d in v}),
        'records': dict(records),
        'species': dict(data.species),
        # exact points: only for matching, never printed
        'points': {lid: (data.locations[lid]['lat'], data.locations[lid]['lon'])
                   if data.locations[lid].get('precise', True) else None
                   for lid in cameras if lid in data.locations},
        'distances': location_distances(data, cameras, exact),
        'species_distances': {sid: location_distances(data, per, exact) for sid, per in records.items()},
    }


def match_points(points_a, points_b, radius_m=MATCH_RADIUS_M):
    """[(id in a, id in b)]: the same location first, then nearest pairs within the radius.

    One to one. A location without a measured point (None) can only match itself.
    """
    pairs = [(lid, lid) for lid in points_a if lid in points_b]
    used_a, used_b = {a for a, _b in pairs}, {b for _a, b in pairs}
    near = []
    for a, pa in points_a.items():
        for b, pb in points_b.items():
            if a in used_a or b in used_b or pa is None or pb is None:
                continue
            d = distance_m(pa, pb)
            if d <= radius_m:
                near.append((d, a, b))
    for _d, a, b in sorted(near):
        if a not in used_a and b not in used_b:
            pairs.append((a, b))
            used_a.add(a)
            used_b.add(b)
    return sorted(pairs)


def rate(stats, sid, location_ids=None):
    """Records per 100 camera-days over the given cameras (all by default)."""
    cams = stats['cameras'] if location_ids is None else {
        lid: stats['cameras'][lid] for lid in location_ids if lid in stats['cameras']}
    days = sum(cams.values())
    if not days:
        return None
    per = stats['records'].get(sid, {})
    return 100.0 * sum(per.get(lid, 0) for lid in cams) / days


def bootstrap_intervals(stats, species_ids, location_ids=None, n=BOOTSTRAP_N, seed=BOOTSTRAP_SEED):
    """{species: (low, high)}: 95% percentile interval of the rate, cameras resampled.

    Cameras, not days, are the unit: days at one camera are not independent.
    None with fewer than MIN_CAMERAS_CI cameras, or without records (every
    resample would give zero, an interval of false certainty).
    """
    import numpy as np
    ids = sorted(lid for lid in (stats['cameras'] if location_ids is None else location_ids)
                 if lid in stats['cameras'])
    out = {sid: None for sid in species_ids}
    if len(ids) < MIN_CAMERAS_CI:
        return out
    days = np.array([stats['cameras'][lid] for lid in ids], dtype=float)
    rng = np.random.default_rng(seed)
    weights = rng.multinomial(len(ids), [1.0 / len(ids)] * len(ids), size=n)
    total = weights @ days
    for sid in species_ids:
        per = stats['records'].get(sid, {})
        rec = np.array([per.get(lid, 0) for lid in ids], dtype=float)
        if rec.sum():
            lo, hi = np.percentile(100.0 * (weights @ rec) / total, [2.5, 97.5])
            out[sid] = (float(lo), float(hi))
    return out


def verdict(prev_rate, prev_ci, rate_now, ci_now):
    """'within' / 'higher' / 'lower', or why no answer: 'not_before', 'not_now', 'few', 'none'."""
    if prev_rate is None or rate_now is None:
        return 'none'
    if not prev_rate and not rate_now:
        return 'none'
    if not prev_rate:
        return 'not_before'
    if not rate_now:
        return 'not_now'
    if prev_ci is None or ci_now is None:
        return 'few'
    if prev_ci[0] <= ci_now[1] and ci_now[0] <= prev_ci[1]:
        return 'within'
    return 'higher' if ci_now[0] > prev_ci[1] else 'lower'


def mark_low_effort(windows):
    """Set ``low`` where a year has under half the median camera-days or too few cameras."""
    totals = [w.stats['camera_days'] for w in windows if w.stats]
    if not totals:
        return
    limit = LOW_EFFORT_SHARE * median(totals)
    for w in windows:
        w.low = bool(w.stats) and (w.stats['camera_days'] < limit
                                   or len(w.stats['cameras']) < MIN_CAMERAS_CI)


def add_matches(windows):
    """Pairs (report-year location, past location) for every past year with data."""
    report = windows[-1].stats
    for w in windows[:-1]:
        if w.stats and report:
            w.stats['matched'] = match_points(report['points'], w.stats['points'])


def reference_window(windows):
    """The past year the report year is tested against: the latest without low effort, else the latest."""
    past = [w for w in windows[:-1] if w.stats]
    good = [w for w in past if not w.low]
    return (good or past or [None])[-1]


# ─── Reading ct_db ────────────────────────────────────────────────────────────

def _verified_days(conn, cond, params, end):
    """Dates with verified series at the institution's valid locations."""
    rows = conn.execute(text(f"""
        SELECT DISTINCT DATE(o.series_start_time)
        FROM observations o
        JOIN locations l ON l.id = o.location_id
        WHERE o.status IN ('completed', 'archived') AND l.is_valid IS NOT FALSE AND {cond}
          AND l.latitude IS NOT NULL AND l.longitude IS NOT NULL
          AND o.series_start_time >= :floor AND DATE(o.series_start_time) <= :end
    """), dict(params, floor=date(ga.MIN_VALID_YEAR, 1, 1), end=end)).fetchall()
    return {ga._as_date(r[0]) for r in rows}


def first_years(conn, cond, params, start, end, today=None):
    """Years a comparison may start from; empty when there is nothing to compare with."""
    days = _verified_days(conn, cond, params, end)
    years = set()
    for base in base_windows(start, end, today):
        windows, monitored = windows_with_data(base, days)
        if base.label in monitored:
            years.update(w.start.year for w in windows[:-1] if w.label in monitored)
    return sorted(years)


def _earlier_species(conn, cond, params, since, before):
    """{species_id: {'last', 'days', 'locations'}} of species recorded in [since, before)."""
    consensus_sql = consensus_ctes(
        """FROM identifications i
            JOIN photos p ON p.id = i.photo_id
            WHERE p.observation_id IN (SELECT id FROM obs)""")
    rows = conn.execute(text(f"""
        WITH obs AS (
            SELECT o.id, o.location_id, DATE(o.series_start_time) AS d
            FROM observations o
            JOIN locations l ON l.id = o.location_id
            WHERE o.status IN ('completed', 'archived') AND l.is_valid IS NOT FALSE AND {cond}
              AND DATE(o.series_start_time) >= :since AND DATE(o.series_start_time) < :before
        ),
        {consensus_sql}
        SELECT rc.species_id, MAX(obs.d), COUNT(DISTINCT (obs.location_id, obs.d)),
               COUNT(DISTINCT obs.location_id)
        FROM obs
        JOIN RankedConsensus rc ON rc.observation_id = obs.id AND rc.accepted
        JOIN species s ON s.id = rc.species_id
        WHERE s.id > 0 AND s.category = ANY(:categories)
        GROUP BY 1
    """), dict(params, since=since, before=before, categories=list(ga.TAXON_GROUPS['all']))).fetchall()
    return {sid: {'last': ga._as_date(last), 'records': n, 'n_locations': locs}
            for sid, last, n, locs in rows}


def collect(conn, cond, params, start, end, current_species, *, first_year=None, exclude_species_ids=(),
            max_gap_days=15, exact=True, today=None):
    """Comparison block of the report, or None when no past year has data.

    ``current_species``: species ids recorded in the report period itself, for
    the lists of new and missing species (those use the whole period and
    everything before it, not the seasonal windows).
    """
    days = _verified_days(conn, cond, params, end)
    sections = []
    for base in base_windows(start, end, today):
        windows, monitored = windows_with_data(base, days, first_year)
        if len(windows) < 2 or base.label not in monitored:
            sections.append({'windows': [base], 'comparable': False,
                             'has_data': base.label in monitored})
            continue
        for w in windows:
            if w.label in monitored:
                data = ga.fetch_gap_data(conn, cond, params, start_date=w.start, end_date=w.end,
                                         taxon='all', exclude_species_ids=exclude_species_ids,
                                         max_gap_days=max_gap_days)
                stats = year_stats(data, exact)
                w.stats = stats if stats['camera_days'] else None
        mark_low_effort(windows)
        add_matches(windows)
        comparable = bool(windows[-1].stats and any(w.stats for w in windows[:-1]))
        sections.append({'windows': windows, 'comparable': comparable,
                         'has_data': bool(windows[-1].stats)})
    if not any(s['comparable'] for s in sections):
        return None
    since = date(first_year or ga.MIN_VALID_YEAR, 1, 1)
    excluded = set(exclude_species_ids or ())
    earlier = {sid: v for sid, v in _earlier_species(conn, cond, params, since, start).items()
               if sid not in excluded}
    before = [d for d in days if since <= d < start]
    return {
        'sections': sections,
        'since': min(before) if before else None,
        'new': sorted(set(current_species) - set(earlier)) if before else [],
        'missing': {sid: v for sid, v in earlier.items() if sid not in current_species},
    }
