"""Verification activity of one institution: who verifies, which species, when.

Backs ``GET /<lang>/camera-traps/institution-stats/<id>`` (linked from the
institution names on /institution-stats). The page is meant to show how and
when verification happens in an institution and where it could be sped up.

Unit of work: a *vote* = one person's verification of one series
(observation). Identifications are copied onto every photo of a series and a
person may name several species, so the raw rows are first collapsed to
(series, person, species) with the earliest timestamp, then to
(series, person). Times are counted by identification time
(``Identification.created_at``), not by capture time, and shown in Kyiv time.

The SQL side (``fetch_*``) only reads; everything else is pure Python so the
aggregation is tested without a database.
"""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from sqlalchemy import func

from .models import Identification, Location, Observation, Photo
from .validity import valid_location_id_subquery

LOCAL_TZ = ZoneInfo('Europe/Kyiv')

# Period of the analytics charts, in days; 0 = all time.
PERIOD_OPTIONS = (90, 365, 0)
DEFAULT_PERIOD = 365
GROUP_MODES = ('user', 'species')
TOP_GROUPS_IN_TIMELINE = 6
TOP_GROUPS_BAR = 15
CLOSED_STATUSES = ('completed', 'archived')

# Upload -> first vote / -> closing vote, upper bounds in days.
LAG_BUCKETS = ((1, '<1'), (7, '1-7'), (30, '7-30'), (90, '30-90'), (365, '90-365'), (None, '>365'))


# --------------------------------------------------------------------------
# Database reads
# --------------------------------------------------------------------------

def _scoped(query, inst_condition_orm, inst_params):
    return query.join(Location, Observation.location_id == Location.id)\
        .filter(inst_condition_orm).params(**inst_params)\
        .filter(Location.id.in_(valid_location_id_subquery()))


def fetch_votes(ct_session, inst_condition_orm, inst_params):
    """Rows (observation_id, user_id, species_id, first_at) for the scope."""
    first_at = func.min(Identification.created_at)
    query = ct_session.query(
        Photo.observation_id, Identification.user_id, Identification.species_id,
        first_at.label('first_at'),
    ).select_from(Identification)\
        .join(Photo, Identification.photo_id == Photo.id)\
        .join(Observation, Photo.observation_id == Observation.id)
    query = _scoped(query, inst_condition_orm, inst_params)
    return query.group_by(
        Photo.observation_id, Identification.user_id, Identification.species_id,
    ).all()


def fetch_series(ct_session, inst_condition_orm, inst_params):
    """Rows (id, created_at, status) of every series in the scope."""
    query = ct_session.query(Observation.id, Observation.created_at, Observation.status)
    return _scoped(query, inst_condition_orm, inst_params).all()


# --------------------------------------------------------------------------
# Pure aggregation
# --------------------------------------------------------------------------

def to_local(value):
    """Kyiv-time datetime. Naive values (SQLite) are taken as UTC."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(LOCAL_TZ)


def _window_starts(now_local):
    today = datetime.combine(now_local.date(), datetime.min.time(), tzinfo=LOCAL_TZ)
    return {
        'd_today': today,
        'd_week': today - timedelta(days=6),
        'd_month': today - relativedelta(months=1),
        'd_year': today - relativedelta(years=1),
    }


def _window_counts(times, starts):
    row = {key: sum(1 for t in times if t >= start) for key, start in starts.items()}
    row['total'] = len(times)
    return row


def _lag_bucket(days):
    for upper, label in LAG_BUCKETS:
        if upper is None or days < upper:
            return label
    return LAG_BUCKETS[-1][1]


def _median_days(values):
    return round(median(values), 1) if values else None


def build_verification_stats(votes, series, now, *, period_days=DEFAULT_PERIOD, mode='user'):
    """Aggregate raw votes into the table and charts of the page.

    ``votes``: iterable of (observation_id, user_id, species_id, first_at).
    ``series``: iterable of (observation_id, created_at, status).
    Group ids in the result are raw user / species ids; the caller names them.
    """
    mode = mode if mode in GROUP_MODES else 'user'
    now_local = to_local(now)
    starts = _window_starts(now_local)
    period_start = now_local - timedelta(days=period_days) if period_days else None

    pair_time = {}                 # (obs, user) -> first vote time
    species_time = {}              # (obs, species) -> first time anyone named it
    species_users = defaultdict(set)
    pair_species = defaultdict(set)
    for obs_id, user_id, species_id, first_at in votes:
        t = to_local(first_at)
        if t is None:
            continue
        key = (obs_id, user_id)
        if key not in pair_time or t < pair_time[key]:
            pair_time[key] = t
        skey = (obs_id, species_id)
        if skey not in species_time or t < species_time[skey]:
            species_time[skey] = t
        species_users[species_id].add(user_id)
        pair_species[key].add(species_id)

    # ---- table (all time, rolling windows) ----
    rows = []
    if mode == 'user':
        by_user = defaultdict(list)
        for (_obs, user_id), t in pair_time.items():
            by_user[user_id].append(t)
        for user_id, times in by_user.items():
            row = _window_counts(times, starts)
            days = {t.date() for t in times}
            row.update({
                'group_id': user_id,
                'active_days': len(days),
                'per_day': round(len(times) / len(days), 1),
                'last': max(times).strftime('%Y-%m-%d'),
            })
            rows.append(row)
    else:
        by_species = defaultdict(list)
        for (_obs, species_id), t in species_time.items():
            by_species[species_id].append(t)
        for species_id, times in by_species.items():
            row = _window_counts(times, starts)
            row.update({
                'group_id': species_id,
                'verifiers': len(species_users[species_id]),
                'last': max(times).strftime('%Y-%m-%d'),
            })
            rows.append(row)
    rows.sort(key=lambda r: (-r['total'], str(r['group_id'])))

    # ---- charts (selected period) ----
    def in_period(t):
        return period_start is None or t >= period_start

    period_pairs = {k: t for k, t in pair_time.items() if in_period(t)}
    if mode == 'user':
        group_events = [(user_id, t) for (_obs, user_id), t in period_pairs.items()]
    else:
        group_events = [(sp, t) for (_obs, sp), t in species_time.items() if in_period(t)]

    group_totals = Counter(g for g, _t in group_events)
    top = [g for g, _n in group_totals.most_common(TOP_GROUPS_IN_TIMELINE)]

    months = sorted({t.strftime('%Y-%m') for _g, t in group_events})
    month_labels = _month_range(months[0], months[-1]) if months else []
    stacks = {g: Counter() for g in top}
    other = Counter()
    for g, t in group_events:
        (stacks[g] if g in stacks else other)[t.strftime('%Y-%m')] += 1
    timeline = {
        'labels': month_labels,
        'series': [{'group_id': g, 'data': [stacks[g][m] for m in month_labels]} for g in top],
        'other': [other[m] for m in month_labels] if sum(other.values()) else None,
    }

    week = [0] * 53
    weekday = [0] * 7
    hour = [0] * 24
    heat = [[0] * 24 for _ in range(7)]
    days_active = set()
    for t in period_pairs.values():
        week[t.isocalendar()[1] - 1] += 1
        weekday[t.weekday()] += 1
        hour[t.hour] += 1
        heat[t.weekday()][t.hour] += 1
        days_active.add(t.date())

    top_bar = [{'group_id': g, 'count': n} for g, n in group_totals.most_common(TOP_GROUPS_BAR)]

    # ---- speed: upload -> first vote, upload -> closing vote ----
    first_vote = {}
    last_vote = {}
    voters = defaultdict(set)
    for (obs_id, user_id), t in pair_time.items():
        if obs_id not in first_vote or t < first_vote[obs_id]:
            first_vote[obs_id] = t
        if obs_id not in last_vote or t > last_vote[obs_id]:
            last_vote[obs_id] = t
        voters[obs_id].add(user_id)

    first_lags, close_lags = [], []
    first_hist, close_hist = Counter(), Counter()
    verifiers_per_closed = Counter()
    queue = Counter()
    for obs_id, created_at, status in series:
        n_voters = len(voters.get(obs_id, ()))
        if status not in CLOSED_STATUSES:
            queue[min(n_voters, 3)] += 1
        uploaded = to_local(created_at)
        t_first = first_vote.get(obs_id)
        if t_first is not None and in_period(t_first) and uploaded is not None:
            lag = max((t_first - uploaded).total_seconds() / 86400, 0)
            first_lags.append(lag)
            first_hist[_lag_bucket(lag)] += 1
        t_last = last_vote.get(obs_id)
        if status in CLOSED_STATUSES and t_last is not None and in_period(t_last):
            verifiers_per_closed[min(n_voters, 5)] += 1
            if uploaded is not None:
                lag = max((t_last - uploaded).total_seconds() / 86400, 0)
                close_lags.append(lag)
                close_hist[_lag_bucket(lag)] += 1

    lag_labels = [label for _u, label in LAG_BUCKETS]
    multi_species = sum(1 for k in period_pairs if len(pair_species[k]) > 1)

    return {
        'mode': mode,
        'rows': rows,
        'summary': {
            'votes': len(period_pairs),
            'series': len({obs for obs, _u in period_pairs}),
            'verifiers': len({u for _obs, u in period_pairs}),
            'active_days': len(days_active),
            'per_active_day': round(len(period_pairs) / len(days_active), 1) if days_active else 0,
            'multi_species': multi_species,
            'median_first_days': _median_days(first_lags),
            'median_close_days': _median_days(close_lags),
            'queue_total': sum(queue.values()),
        },
        'timeline': timeline,
        'week': week,
        'weekday': weekday,
        'hour': hour,
        'heat': heat,
        'heat_max': max((max(r) for r in heat), default=0),
        'top': top_bar,
        'lag_labels': lag_labels,
        'first_hist': [first_hist[label] for label in lag_labels],
        'close_hist': [close_hist[label] for label in lag_labels],
        'verifiers_per_closed': [verifiers_per_closed[n] for n in range(1, 6)],
        'queue': [queue[n] for n in range(4)],
    }


def _month_range(first, last):
    """Every 'YYYY-MM' from first to last inclusive."""
    year, month = map(int, first.split('-'))
    end = tuple(map(int, last.split('-')))
    out = []
    while (year, month) <= end:
        out.append(f'{year:04d}-{month:02d}')
        month += 1
        if month > 12:
            year, month = year + 1, 1
    return out
