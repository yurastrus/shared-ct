# SPDX-License-Identifier: AGPL-3.0-only
"""Camtrap DP export of camera-trap data (https://camtrap-dp.tdwg.org/, v1.0.2).

A Camtrap DP package is a Frictionless Data Package: ``datapackage.json``
(metadata) plus three CSV tables, here zipped together:

* ``deployments.csv`` — a camera at a place for a period. This is the effort:
  readers (camtrapdp, camtrapR, GBIF IPT) take trap-days from
  ``deploymentStart``/``deploymentEnd``.
* ``media.csv`` — one row per photo of every exported series.
* ``observations.csv`` — one event-level row per (series, species), built from
  the same records as the Darwin Core export (``get_ct_occurrence_data``), so
  consensus rules, filters and access rights cannot drift apart.

How biomon maps onto it
-----------------------
* **Event = series.** ``eventID`` is the series id, ``observationLevel`` is
  ``event``, ``mediaID`` is empty. Conflicting series in the human modes give
  one row per candidate species sharing an ``eventID``, as in Darwin Core.
* **Deployments.** biomon links photos to deployments by date overlap, not by
  a key (deployments_layer). Each series goes to the deployment of its
  location whose date range holds the series date; with several, the shortest
  range, then the latest start, then the lowest id. Series outside every
  deployment (a third of the archive in Dec 2026) are grouped per location
  into *inferred* deployments: a new one starts after a gap of more than
  ``INFERRED_GAP_DAYS`` without series (the coverage-calendar rule). Their
  range runs from the first to the last photo, so their effort is a lower
  bound; ``deploymentTags`` says ``source:inferredFromMedia``.
  Deployment ranges are taken from every series in scope, not only exported
  ones: a species filter must not shrink the effort, or every non-detection
  would vanish with it.
* **Time.** Camera clocks are stored as wall-clock values (the column says
  UTC, the value is the camera's local time). They are written with the
  offset of ``CAMTRAP_DP_TIMEZONE`` (default Europe/Kyiv, DST-aware).
  Identification timestamps are real server times and are written in UTC.
* **Media files** point to ``/photo-file/<id>/raw`` on the site. That needs a
  login, so ``filePublic`` is false. The stored file names (which carry exact
  coordinates) are never written.
"""
import csv
import io
import json
import re
import uuid
import zipfile
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

CAMTRAP_DP_VERSION = '1.0.2'
_BASE = f'https://raw.githubusercontent.com/tdwg/camtrap-dp/{CAMTRAP_DP_VERSION}'
PROFILE_URL = f'{_BASE}/camtrap-dp-profile.json'
SCHEMA_URLS = {
    'deployments': f'{_BASE}/deployments-table-schema.json',
    'media': f'{_BASE}/media-table-schema.json',
    'observations': f'{_BASE}/observations-table-schema.json',
}

DEFAULT_TIMEZONE = 'Europe/Kyiv'
INFERRED_GAP_DAYS = 15        # same as the coverage calendar / gap analysis
MIN_VALID_YEAR = 2010         # photos without EXIF carry a 1900 placeholder
# Fallback only: the value comes from locations.coordinate_uncertainty_m
# (coord_quality.py), 20 m for every point measured before that column.
COORDINATE_UNCERTAINTY_M = 20
COORDINATE_PRECISION = 0.00001  # locations.latitude is NUMERIC(10, 5)

DEPLOYMENT_FIELDS = [
    'deploymentID', 'locationID', 'locationName', 'latitude', 'longitude',
    'coordinateUncertainty', 'deploymentStart', 'deploymentEnd', 'setupBy',
    'cameraID', 'cameraModel', 'cameraDelay', 'cameraHeight', 'cameraDepth',
    'cameraTilt', 'cameraHeading', 'detectionDistance', 'timestampIssues',
    'baitUse', 'featureType', 'habitat', 'deploymentGroups', 'deploymentTags',
    'deploymentComments',
]
MEDIA_FIELDS = [
    'mediaID', 'deploymentID', 'captureMethod', 'timestamp', 'filePath',
    'filePublic', 'fileName', 'fileMediatype', 'exifData', 'favorite',
    'mediaComments',
]
OBSERVATION_FIELDS = [
    'observationID', 'deploymentID', 'mediaID', 'eventID', 'eventStart',
    'eventEnd', 'observationLevel', 'observationType', 'cameraSetupType',
    'scientificName', 'count', 'lifeStage', 'sex', 'behavior', 'individualID',
    'individualPositionRadius', 'individualPositionAngle', 'individualSpeed',
    'bboxX', 'bboxY', 'bboxWidth', 'bboxHeight', 'classificationMethod',
    'classifiedBy', 'classificationTimestamp', 'classificationProbability',
    'observationTags', 'observationComments',
]

SAMPLING_DESIGNS = ('simpleRandom', 'systematicRandom', 'clusteredRandom',
                    'experimental', 'targeted', 'opportunistic')

# Licences offered on the export page: (id, title, path).
LICENSES = {
    'CC0-1.0': ('CC0 1.0', 'https://creativecommons.org/publicdomain/zero/1.0/'),
    'CC-BY-4.0': ('CC BY 4.0', 'https://creativecommons.org/licenses/by/4.0/'),
    'CC-BY-NC-4.0': ('CC BY-NC 4.0', 'https://creativecommons.org/licenses/by-nc/4.0/'),
}

# ─── Species → observationType / scientificName ───────────────────────────────
# Negative species ids are the shared pseudo-species of ct_db (both hosts).
SPECIES_EMPTY = -1
SPECIES_OTHER = -2
SPECIES_HUMAN = -5
SPECIES_UNIDENTIFIABLE = -6
VEHICLE_SPECIES = frozenset({-3, -4, -26})   # car, motorbike, quadbike
# Domestic groups whose ct_db taxonomy stops above species level.
DOMESTIC_NAMES = {-7: 'Equus caballus', -10: 'Bos taurus', -11: 'Ovis aries',
                  -19: 'Capra hircus'}

# Behaviour tags that are really sex / age and have their own columns.
SEX_TAGS = {'Male': 'male', 'Female': 'female'}
LIFE_STAGE_TAGS = {'Juvenile': 'juvenile'}
SETUP_TAG = 'Photo traps maintenance'

VERIFICATION_TEXT = {
    'human_consensus': 'Verified by expert consensus.',
    'human_agreed_pending': ('All verifiers so far named this taxon, but the series has not '
                             'yet reached the consensus threshold; it may still change.'),
    'human_conflict': ('Competing identification: the series has not reached expert '
                       'consensus. Rows sharing this eventID are the candidates.'),
    'ai': 'Automatic identification, not verified by a person.',
}


def observation_type(species_id):
    if species_id == SPECIES_EMPTY:
        return 'blank'
    if species_id == SPECIES_HUMAN:
        return 'human'
    if species_id in VEHICLE_SPECIES:
        return 'vehicle'
    if species_id == SPECIES_UNIDENTIFIABLE:
        return 'unknown'
    return 'animal'


def resolve_taxon(species_id, row):
    """(scientificName, taxonRank) for an animal row, ('', '') if none.

    Real species keep their name. Pseudo-species (negative ids: "Canid",
    "Small passerines") become the lowest rank ct_db knows for them, so a
    Camtrap DP reader gets a real taxon (Canidae) instead of "canid".
    """
    if observation_type(species_id) not in ('animal', 'human'):
        return '', ''
    if species_id in DOMESTIC_NAMES:
        return DOMESTIC_NAMES[species_id], 'species'
    if species_id > 0 or species_id == SPECIES_HUMAN:
        name = (row.get('scientific_name') or '').strip()
        words = len(name.split())
        rank = {1: 'genus', 2: 'species', 3: 'subspecies'}.get(words, '')
        return name, rank
    for col, rank in (('genus', 'genus'), ('family', 'family'),
                      ('order_rank', 'order'), ('class', 'class')):
        value = (row.get(col) or '').strip()
        if value:
            return value, rank
    return '', ''


# ─── Time ─────────────────────────────────────────────────────────────────────

def wall_clock(value):
    """Camera time as stored, without the misleading UTC label."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return datetime.combine(value, time())


def fmt_local(value, tz):
    """ISO 8601 with the offset of ``tz`` at that moment (DST-aware)."""
    if value is None:
        return ''
    return wall_clock(value).replace(tzinfo=tz).isoformat(timespec='seconds')


def fmt_utc(value):
    """A real instant (server timestamp) in UTC with a ``Z``."""
    if value is None:
        return ''
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


# ─── Deployments ──────────────────────────────────────────────────────────────

QC_TAG_FLAGS = (
    'qc_non_functional', 'qc_stolen', 'qc_hardware_issue', 'qc_firmware_issue',
    'qc_settings_issue', 'qc_battery_issue', 'qc_sd_issue', 'qc_no_data_uploaded_by_pa',
    'qc_uploaded_data_is_not_raw', 'qc_no_gps_coordinates', 'qc_no_species_captured',
    'qc_placement_incorrect', 'qc_poor_placement', 'qc_feeding_location',
    'qc_installation_incorrect', 'qc_lapse_photos_missed', 'qc_installation_photos_missed',
    'qc_deinstallation_photos_missed', 'qc_distance_reference_photos_missed',
    'qc_datetime_photos_missed', 'qc_local_datetime_not_set', 'qc_data_not_usable',
    'qc_used_brf',
)


def _as_date(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], '%Y-%m-%d').date()


def assign_deployments(series, real_deployments, window_start=None, window_end=None,
                       gap_days=INFERRED_GAP_DAYS):
    """Attach every series to a deployment, inventing deployments where needed.

    Args:
        series: dicts with ``id``, ``location_id``, ``start``, ``end``
            (wall-clock datetimes).
        real_deployments: dicts with ``id``, ``location_id``, ``name``,
            ``start_date``, ``end_date``, optional ``start_time``/``end_time``
            and the other deployment columns.
        window_start / window_end: the export period (dates), inclusive.
        gap_days: series further apart than this start a new inferred deployment.

    Returns:
        (deployments, series_to_deployment): deployments are dicts with
        ``deploymentID``, ``location_id``, ``start``, ``end`` (wall-clock),
        ``inferred`` and ``source`` (the real deployment dict or None), sorted
        by location and start; only deployments holding series are returned.
    """
    by_loc = defaultdict(list)
    for d in real_deployments:
        s, e = _as_date(d.get('start_date')), _as_date(d.get('end_date'))
        if s is None or e is None or e < s:
            continue
        by_loc[d['location_id']].append((s, e, d))
    for lst in by_loc.values():
        # Most specific first: shortest range, then latest start, then lowest id.
        lst.sort(key=lambda t: ((t[1] - t[0]).days, -t[0].toordinal(), t[2]['id']))

    assigned = defaultdict(list)   # real deployment id -> [series]
    orphans = defaultdict(list)    # location id -> [series]
    for sr in series:
        day = sr['start'].date()
        for s, e, d in by_loc.get(sr['location_id'], ()):
            if s <= day <= e:
                assigned[d['id']].append(sr)
                break
        else:
            orphans[sr['location_id']].append(sr)

    ws = datetime.combine(window_start, time()) if window_start else None
    we = datetime.combine(window_end, time(23, 59, 59)) if window_end else None

    out = []
    series_map = {}
    real_by_id = {d['id']: d for lst in by_loc.values() for _, _, d in lst}

    names = defaultdict(int)
    for dep_id in assigned:
        names[(real_by_id[dep_id].get('name') or '').strip()] += 1

    for dep_id, members in assigned.items():
        d = real_by_id[dep_id]
        start = datetime.combine(_as_date(d['start_date']), d.get('start_time') or time())
        end = datetime.combine(_as_date(d['end_date']), d.get('end_time') or time(23, 59, 59))
        if ws:
            start = max(start, ws)
        if we:
            end = min(end, we)
        # A deployment always covers its own photos (start_time may be later
        # than the first photo of the first day, a series may cross midnight).
        start = min([start] + [m['start'] for m in members])
        end = max([end] + [max(m['end'], m['start']) for m in members])
        name = (d.get('name') or '').strip()
        dep_key = name if name and names[name] == 1 else f'dep{dep_id}'
        out.append({'deploymentID': dep_key, 'location_id': d['location_id'],
                    'start': start, 'end': end, 'inferred': False, 'source': d})
        for m in members:
            series_map[m['id']] = dep_key

    for loc_id, members in orphans.items():
        members.sort(key=lambda m: (m['start'], m['id']))
        group = []
        for m in members:
            if group and (m['start'].date() - max(g['end'] for g in group).date()).days > gap_days:
                out.append(_inferred(loc_id, group, series_map))
                group = []
            group.append(m)
        if group:
            out.append(_inferred(loc_id, group, series_map))

    out.sort(key=lambda d: (d['location_id'], d['start'], d['deploymentID']))
    return out, series_map


def _inferred(loc_id, group, series_map):
    start = min(m['start'] for m in group)
    end = max(max(m['end'], m['start']) for m in group)
    dep_key = f'loc{loc_id}-{start:%Y%m%d}'
    for m in group:
        series_map[m['id']] = dep_key
    return {'deploymentID': dep_key, 'location_id': loc_id, 'start': start, 'end': end,
            'inferred': True, 'source': None}


def deployment_row(dep, location, tz, habitat=''):
    src = dep['source'] or {}
    groups, tags, comments = [], [], []
    if dep['inferred']:
        tags.append('source:inferredFromMedia')
        comments.append('No deployment record in biomon: the range runs from the first to '
                        'the last photo, so the camera may have run longer.')
    else:
        tags.append('source:biomonDeployment')
        for key, col in (('studyYear', 'study_year'), ('season', 'study_season'),
                         ('studyDesign', 'study_design')):
            if src.get(col) not in (None, ''):
                groups.append(f'{key}:{src[col]}')
        tags.extend(f'qc:{f[3:]}' for f in QC_TAG_FLAGS if src.get(f))
        if (src.get('qc_local_datetime_issue') or '').strip():
            tags.append('qc:local_datetime_issue')
        for col in ('qc_local_datetime_issue', 'qc_comment'):
            if (src.get(col) or '').strip():
                comments.append(src[col].strip())
    timestamp_issues = ''
    if not dep['inferred']:
        bad_clock = bool(src.get('qc_local_datetime_not_set')
                         or (src.get('qc_local_datetime_issue') or '').strip())
        timestamp_issues = 'true' if bad_clock else 'false'
    return {
        'deploymentID': dep['deploymentID'],
        'locationID': str(dep['location_id']),
        'locationName': location.get('name') or '',
        'latitude': round(float(location['lat']), 5),
        'longitude': round(float(location['lon']), 5),
        'coordinateUncertainty': location.get('uncertainty_m') or COORDINATE_UNCERTAINTY_M,
        'deploymentStart': fmt_local(dep['start'], tz),
        'deploymentEnd': fmt_local(dep['end'], tz),
        'cameraID': src.get('camera_id') or src.get('serial_number') or '',
        'cameraModel': src.get('camera_model') or '',
        'timestampIssues': timestamp_issues,
        'habitat': habitat,
        'deploymentGroups': ' | '.join(groups),
        'deploymentTags': ' | '.join(tags),
        'deploymentComments': ' '.join(comments),
    }


def media_offset(photo, series, tolerance_s=60):
    """Seconds to add to a photo's own time so it agrees with its series.

    Some series had their clock corrected by hand after upload (98 series in
    Dec 2026, mostly a whole year) while their photos kept the camera time.
    The series time is the one every other export uses, so a photo set that
    falls outside its series by more than ``tolerance_s`` is moved as a block
    (first photo onto the series start). Needs ``first_in_series`` /
    ``last_in_series`` on the photo.
    """
    first, last = wall_clock(photo.get('first_in_series')), wall_clock(photo.get('last_in_series'))
    if first is None or last is None:
        return 0
    tol = timedelta(seconds=tolerance_s)
    if first >= series['start'] - tol and last <= max(series['end'], series['start']) + tol:
        return 0
    return int((series['start'] - first).total_seconds())


# ─── Observations ─────────────────────────────────────────────────────────────

def observation_row(row, deployment_id, series, user_map, behaviors, last_vote_at):
    """One Camtrap DP observation from a ``get_ct_occurrence_data`` raw row.

    Args:
        series: the series dict (``start``, ``end``).
        behaviors: [(behaviour name, voters)] for this series and species.
        last_vote_at: newest identification time for it (real UTC), or None.
    """
    sid = row['species_id']
    otype = observation_type(sid)
    name, _rank = resolve_taxon(sid, row)
    kind = row.get('row_kind') or 'human_consensus'

    count = ''
    if otype in ('animal', 'human') and row.get('max_quantity'):
        count = max(1, int(row['max_quantity']))

    tags = [f'verification:{kind}']
    sexes, stages, behaviour = set(), set(), []
    setup = ''
    for label, _voters in sorted(behaviors, key=lambda b: (-b[1], b[0])):
        if label in SEX_TAGS:
            sexes.add(SEX_TAGS[label])
            tags.append(f'sex:{SEX_TAGS[label]}')
        elif label in LIFE_STAGE_TAGS:
            stages.add(LIFE_STAGE_TAGS[label])
            tags.append(f'lifeStage:{LIFE_STAGE_TAGS[label]}')
        else:
            behaviour.append(label)
            if label == SETUP_TAG:
                setup = 'setup'
    # Sex and life stage describe every individual of the row: only safe for one.
    single = count == 1

    if kind == 'ai':
        method, probability = 'machine', row.get('ai_confidence')
        classified_by = row.get('ai_model_name') or 'AI model'
        when = ''
    else:
        method, probability = 'human', None
        ids = [int(u) for u in (row.get('identifier_user_ids') or '').split('|') if u]
        classified_by = ' | '.join(user_map.get(u, f'User #{u}') for u in ids)
        when = fmt_utc(last_vote_at)

    start = series['start']
    end = max(series['end'], start)
    return {
        'observationID': f"{row['observation_id']}_{sid}",
        'deploymentID': deployment_id,
        'mediaID': '',
        'eventID': str(row['observation_id']),
        'eventStart': start,
        'eventEnd': end,
        'observationLevel': 'event',
        'observationType': otype,
        'cameraSetupType': setup,
        'scientificName': name,
        'count': count,
        'lifeStage': stages.pop() if single and len(stages) == 1 else '',
        'sex': sexes.pop() if single and len(sexes) == 1 else '',
        'behavior': ' | '.join(behaviour),
        'classificationMethod': method,
        'classifiedBy': classified_by,
        'classificationTimestamp': when,
        'classificationProbability': ('' if probability is None
                                      else round(min(max(float(probability), 0.0), 1.0), 3)),
        'observationTags': ' | '.join(tags),
        'observationComments': VERIFICATION_TEXT.get(kind, ''),
    }


def taxonomic_entry(species_id, row, species_info):
    name, rank = resolve_taxon(species_id, row)
    if not name:
        return None
    entry = {'scientificName': name}
    if rank:
        entry['taxonRank'] = rank
    for key, col in (('kingdom', 'kingdom'), ('phylum', 'phylum'), ('class', 'class'),
                     ('order', 'order_rank'), ('family', 'family'), ('genus', 'genus')):
        if (row.get(col) or '').strip():
            entry[key] = row[col].strip()
    info = species_info.get(species_id) or {}
    vernacular = {}
    if info.get('common_name_ua'):
        vernacular['ukr'] = info['common_name_ua']
    if info.get('common_name_en'):
        vernacular['eng'] = info['common_name_en']
    if vernacular:
        entry['vernacularNames'] = vernacular
    return entry


# ─── datapackage.json ─────────────────────────────────────────────────────────

def media_type(filename):
    ext = (filename or '').rsplit('.', 1)[-1].lower()
    return {'png': 'image/png', 'gif': 'image/gif', 'tif': 'image/tiff',
            'tiff': 'image/tiff'}.get(ext, 'image/jpeg')


def package_name(codes, start, end):
    base = '-'.join(['biomon-camera-traps', *(codes or ['all']),
                     start.isoformat(), end.isoformat()])
    return re.sub(r'[^a-z0-9._-]+', '-', base.lower()).strip('-')


def spatial_extent(points):
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    if min(lats) == max(lats) and min(lons) == max(lons):
        return {'type': 'Point', 'coordinates': [lons[0], lats[0]]}
    w, e, s, n = min(lons), max(lons), min(lats), max(lats)
    return {'type': 'Polygon',
            'coordinates': [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}


def auto_sampling_design(deployments):
    """Camtrap DP samplingDesign from the deployments' study_design values."""
    designs = [(d['source'] or {}).get('study_design') or '' for d in deployments]
    designs = [x.lower() for x in designs if x]
    if not designs:
        return 'opportunistic'
    systematic = sum('systematic' in x for x in designs)
    return 'systematicRandom' if systematic * 2 > len(designs) else 'targeted'


def build_datapackage(meta, deployments, locations, taxa, tz_name):
    """The ``datapackage.json`` dict. ``meta`` comes from the export form."""
    starts = [d['start'].date() for d in deployments]
    ends = [d['end'].date() for d in deployments]
    t_start, t_end = min(starts), max(ends)
    points = [(float(locations[d['location_id']]['lat']),
               float(locations[d['location_id']]['lon'])) for d in deployments]

    institutions = meta.get('institutions') or []
    inst_names = [i['name'] for i in institutions if i.get('name')]
    codes = [i['code'] for i in institutions if i.get('code')]
    title = (meta.get('title') or '').strip() or (
        f"Camera trap data of {', '.join(inst_names) or 'biomon'}, "
        f"{t_start.isoformat()} to {t_end.isoformat()}")

    contributors = []
    for org in institutions:
        if org.get('name'):
            contributors.append({'title': org['name'], 'role': 'rightsHolder',
                                 'organization': org['name']})
    if meta.get('contact_name'):
        contact = {'title': meta['contact_name'], 'role': 'contact'}
        if meta.get('contact_email'):
            contact['email'] = meta['contact_email']
        contributors.append(contact)
    contributors.append({'title': 'biomon', 'role': 'publisher',
                         'path': meta.get('site_url') or 'https://biomon.app'})

    def licence(key, scope):
        key = key if key in LICENSES else 'CC-BY-4.0'
        lic_title, path = LICENSES[key]
        return {'name': key, 'title': lic_title, 'path': path, 'scope': scope}

    design = meta.get('sampling_design')
    if design not in SAMPLING_DESIGNS:
        design = auto_sampling_design(deployments)
    n_inferred = sum(1 for d in deployments if d['inferred'])

    description = (
        'Camera trap data exported from biomon (biodiversity monitoring platform). '
        'Each event is one photo series; species come from verifiers on the platform '
        '(observationTags "verification:..." says whether a record reached expert '
        'consensus, is still pending, is contested, or is an unverified AI '
        f'identification). Timestamps are camera clock times written with the offset of '
        f'{tz_name}. ')
    if n_inferred:
        description += (
            f'{n_inferred} of {len(deployments)} deployments have no deployment record in '
            'biomon and were inferred from photo dates (deploymentTags '
            '"source:inferredFromMedia"); their effort is a lower bound. ')
    description += ('Media files need a biomon login with access to the data '
                    '(filePublic = false).')
    if (meta.get('description') or '').strip():
        description = meta['description'].strip() + '\n\n' + description

    resources = []
    for name in ('deployments', 'media', 'observations'):
        resources.append({'name': name, 'path': f'{name}.csv', 'profile': 'tabular-data-resource',
                          'format': 'csv', 'mediatype': 'text/csv', 'encoding': 'UTF-8',
                          'schema': SCHEMA_URLS[name]})

    pkg = {
        'resources': resources,
        'profile': PROFILE_URL,
        'name': package_name(codes, t_start, t_end),
        'id': str(uuid.uuid4()),
        'created': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'title': title,
        'contributors': contributors,
        'description': description,
        'version': '1.0',
        'keywords': ['camera traps', 'biodiversity monitoring', 'Ukraine'],
        'homepage': meta.get('site_url') or 'https://biomon.app',
        'sources': [{'title': 'biomon', 'path': meta.get('site_url') or 'https://biomon.app'}],
        'licenses': [licence(meta.get('data_license'), 'data'),
                     licence(meta.get('media_license'), 'media')],
        'project': {
            'id': '-'.join(codes) or 'biomon',
            'title': (meta.get('project_title') or '').strip() or title,
            'description': 'Camera trap monitoring coordinated on biomon.',
            'samplingDesign': design,
            'captureMethod': ['activityDetection'],
            'individualAnimals': False,
            'observationLevel': ['event'],
        },
        'coordinatePrecision': COORDINATE_PRECISION,
        'spatial': spatial_extent(points),
        'temporal': {'start': t_start.isoformat(), 'end': t_end.isoformat()},
        'taxonomic': sorted(taxa, key=lambda t: t['scientificName']),
    }
    if codes:
        pkg['project']['acronym'] = '-'.join(codes)
    return pkg


# ─── Writing ──────────────────────────────────────────────────────────────────

def _csv_bytes(fields, rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction='ignore', lineterminator='\n')
    w.writeheader()
    for r in rows:
        w.writerow({k: ('' if r.get(k) is None else r.get(k)) for k in fields})
    return buf.getvalue().encode('utf-8')


class NoData(Exception):
    """Nothing to export for these filters."""


def build_package(out, *, series, real_deployments, locations, habitats, occurrence,
                  behaviors, last_votes, species_info, photos, media_url, meta,
                  window_start=None, window_end=None, tz_name=DEFAULT_TIMEZONE):
    """Write the zipped package into the binary file object ``out``.

    Pure apart from writing ``out``: every input is already read from the
    database (``fetch_inputs``), so tests can feed it by hand.

    Args:
        series: [{id, location_id, start, end}] for every series in scope.
        real_deployments: deployment dicts of those locations.
        locations: {location_id: {name, lat, lon}}.
        habitats: {location_id: 'Forest, Meadow'}.
        occurrence: ``get_ct_occurrence_data(..., return_rows=True)`` result.
        behaviors: {(series_id, species_id): [(label, voters)]}.
        last_votes: {(series_id, species_id): datetime}.
        species_info: {species_id: {common_name_ua, common_name_en}}.
        photos: iterable of {id, observation_id, original_filename, captured_at,
            is_favorite, first_in_series, last_in_series}, ordered by time (may be
            a streamed cursor).
        media_url: callable(photo_id) -> URL.
        meta: form metadata (see build_datapackage).

    Returns:
        dict of row counts.
    """
    tz = ZoneInfo(tz_name)
    series = [s for s in series
              if s['start'] is not None and s['start'].year >= MIN_VALID_YEAR
              and s['location_id'] in locations]
    by_id = {s['id']: s for s in series}

    obs_rows, taxa, skipped = [], {}, 0
    rows = occurrence['rows']
    used_series = {r['observation_id'] for r in rows if r['observation_id'] in by_id}
    # Deployments come from all series in scope; but a location that has no
    # exported observation at all is still effort, so it stays too.
    deployments, series_map = assign_deployments(
        series, real_deployments, window_start, window_end)
    if not deployments:
        raise NoData()

    for r in rows:
        sr = by_id.get(r['observation_id'])
        if sr is None:
            skipped += 1   # placeholder date or location gone: no deployment to hang it on
            continue
        key = (r['observation_id'], r['species_id'])
        o = observation_row(r, series_map[sr['id']], sr, occurrence.get('user_map') or {},
                            behaviors.get(key, ()), last_votes.get(key))
        o['eventStart'] = fmt_local(o['eventStart'], tz)
        o['eventEnd'] = fmt_local(o['eventEnd'], tz)
        obs_rows.append(o)
        entry = taxonomic_entry(r['species_id'], r, species_info)
        if entry:
            taxa.setdefault(entry['scientificName'], entry)

    dep_rows = [deployment_row(d, locations[d['location_id']], tz,
                               habitats.get(d['location_id'], ''))
                for d in deployments]

    n_media = 0
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('deployments.csv', _csv_bytes(DEPLOYMENT_FIELDS, dep_rows))
        zf.writestr('observations.csv', _csv_bytes(OBSERVATION_FIELDS, obs_rows))
        with zf.open('media.csv', 'w') as raw:
            text_out = io.TextIOWrapper(raw, encoding='utf-8', newline='')
            w = csv.DictWriter(text_out, fieldnames=MEDIA_FIELDS, lineterminator='\n')
            w.writeheader()
            for p in photos:
                dep = series_map.get(p['observation_id'])
                if dep is None or p['observation_id'] not in used_series:
                    continue
                shift = media_offset(p, by_id[p['observation_id']])
                taken = wall_clock(p['captured_at']) + timedelta(seconds=shift)
                comment = (f'Timestamp moved by {shift} s to match its series, whose clock '
                           'was corrected after upload.') if shift else ''
                w.writerow({
                    'mediaID': str(p['id']),
                    'deploymentID': dep,
                    'captureMethod': 'activityDetection',
                    'timestamp': fmt_local(taken, tz),
                    'filePath': media_url(p['id']),
                    'filePublic': 'false',
                    'fileName': p.get('original_filename') or '',
                    'fileMediatype': media_type(p.get('original_filename')),
                    'exifData': '',
                    'favorite': 'true' if p.get('is_favorite') else 'false',
                    'mediaComments': comment,
                })
                n_media += 1
            text_out.flush()
            text_out.detach()
        pkg = build_datapackage(meta, deployments, locations, list(taxa.values()), tz_name)
        zf.writestr('datapackage.json', json.dumps(pkg, ensure_ascii=False, indent=2))

    return {'deployments': len(dep_rows), 'inferred_deployments':
            sum(1 for d in deployments if d['inferred']), 'media': n_media,
            'observations': len(obs_rows), 'skipped_observations': skipped,
            'taxa': len(taxa)}


# ─── Reading ct_db ────────────────────────────────────────────────────────────

def fetch_and_build(out, filters, meta, media_url, tz_name=None):
    """Read ct_db for ``filters`` (the Darwin Core export filters) and write the package."""
    from flask import current_app
    from sqlalchemy import text
    from .data_export import get_ct_occurrence_data, _build_qc_exclusion_cond
    from .database import get_ct_engine

    tz_name = tz_name or current_app.config.get('CAMERA_TRAP_CONFIG', {}).get(
        'CAMTRAP_DP_TIMEZONE', DEFAULT_TIMEZONE)
    occ_filters = dict(filters, aggregation='none')
    occurrence = get_ct_occurrence_data(occ_filters, return_rows=True)

    params = {'start_date': filters.get('start_date'), 'end_date': filters.get('end_date'),
              'min_ts': f'{MIN_VALID_YEAR}-01-01'}
    inst_cond = ''
    inst_ids = filters.get('institution_ids')
    if inst_ids is not None and not list(inst_ids):
        inst_cond = 'AND FALSE'  # empty list = no institution, never "everything"
    elif inst_ids:
        inst_cond = """AND EXISTS (SELECT 1 FROM location_institutions li
                                   WHERE li.location_id = l.id
                                     AND li.institution_id = ANY(:inst_ids))"""
        params['inst_ids'] = list(filters['institution_ids'])
    qc_pred = _build_qc_exclusion_cond(filters.get('qc_exclude', []))
    qc_cond = ('AND ' + qc_pred) if qc_pred else ''

    engine = get_ct_engine()
    with engine.connect() as conn:
        series = [
            {'id': r[0], 'location_id': r[1], 'start': wall_clock(r[2]), 'end': wall_clock(r[3])}
            for r in conn.execute(text(f"""
                SELECT o.id, o.location_id, o.series_start_time, o.series_end_time
                FROM observations o
                JOIN locations l ON l.id = o.location_id
                WHERE l.is_valid IS NOT FALSE
                  AND DATE(o.series_start_time) BETWEEN :start_date AND :end_date
                  AND o.series_start_time >= :min_ts
                  {inst_cond} {qc_cond}
            """), params)]
        loc_ids = sorted({s['location_id'] for s in series})
        if not loc_ids:
            raise NoData()

        locations = {r[0]: {'name': r[1], 'lat': r[2], 'lon': r[3], 'uncertainty_m': r[4]}
                     for r in conn.execute(text(
                         'SELECT id, name, latitude, longitude, coordinate_uncertainty_m '
                         'FROM locations WHERE id = ANY(:ids)'), {'ids': loc_ids})}
        habitats = defaultdict(list)
        for lid, name in conn.execute(text("""
                SELECT lb.location_id, COALESCE(b.name_en, b.name_ua)
                FROM location_biotopes lb JOIN biotopes b ON b.id = lb.biotope_id
                WHERE lb.location_id = ANY(:ids) ORDER BY 1, 2"""), {'ids': loc_ids}):
            habitats[lid].append(name)
        habitats = {k: ', '.join(v) for k, v in habitats.items()}

        real_deployments = [dict(r) for r in conn.execute(text("""
            SELECT * FROM deployments
            WHERE location_id = ANY(:ids)
              AND start_date IS NOT NULL AND end_date IS NOT NULL
              AND end_date >= start_date"""), {'ids': loc_ids}).mappings()]

        obs_ids = sorted({r['observation_id'] for r in occurrence['rows']})
        behaviors, last_votes = defaultdict(list), {}
        if obs_ids:
            for oid, sid, label, voters in conn.execute(text("""
                    SELECT p.observation_id, i.species_id, b.name_en, COUNT(DISTINCT i.user_id)
                    FROM identifications i
                    JOIN photos p ON p.id = i.photo_id
                    JOIN identification_behaviors ib ON ib.identification_id = i.id
                    JOIN behavior_types b ON b.id = ib.behavior_type_id
                    WHERE p.observation_id = ANY(:ids)
                    GROUP BY 1, 2, 3"""), {'ids': obs_ids}):
                behaviors[(oid, sid)].append((label, voters))
            for oid, sid, ts in conn.execute(text("""
                    SELECT p.observation_id, i.species_id, MAX(i.created_at)
                    FROM identifications i JOIN photos p ON p.id = i.photo_id
                    WHERE p.observation_id = ANY(:ids)
                    GROUP BY 1, 2"""), {'ids': obs_ids}):
                last_votes[(oid, sid)] = ts

        species_ids = sorted({r['species_id'] for r in occurrence['rows']})
        species_info = {}
        if species_ids:
            species_info = {r[0]: {'common_name_ua': r[1], 'common_name_en': r[2]}
                            for r in conn.execute(text("""
                                SELECT id, common_name_ua, common_name_en FROM species
                                WHERE id = ANY(:ids)"""), {'ids': species_ids})}

        photos = conn.execution_options(stream_results=True, yield_per=5000).execute(text("""
            SELECT p.id, p.observation_id, p.original_filename, p.captured_at, p.is_favorite,
                   MIN(p.captured_at) OVER w AS first_in_series,
                   MAX(p.captured_at) OVER w AS last_in_series
            FROM photos p
            WHERE p.observation_id = ANY(:ids)
            WINDOW w AS (PARTITION BY p.observation_id)
            ORDER BY p.captured_at, p.original_filename, p.id"""), {'ids': obs_ids or [0]}).mappings()

        return build_package(
            out, series=series, real_deployments=real_deployments, locations=locations,
            habitats=habitats, occurrence=occurrence, behaviors=behaviors,
            last_votes=last_votes, species_info=species_info, photos=photos,
            media_url=media_url, meta=meta,
            window_start=_as_date(filters.get('start_date')),
            window_end=_as_date(filters.get('end_date')), tz_name=tz_name)
