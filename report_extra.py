# SPDX-License-Identifier: AGPL-3.0-only
"""Second stage of the camera-trap report: calculations and texts (Beta).

* non-native species (``NON_NATIVE``);
* group size and young, from the verifiers' counts and tags;
* camera-days lost, by the cause in the deployment journal (``qc_*``);
* species not found: would the effort have been enough to record them.

The sections are written by ``report_ct.py``, the separate "to do" file by
``report_todo.py``. Nothing here judges a park or estimates abundance.

Detection probability
---------------------
The naive weekly probability of ``gap_analysis``: weeks with a record per
camera-week, over locations where the species is known. It is computed on the
whole platform (a species that was not found has no records of its own) and only
the resulting number is printed, never where the records come from. The value is
an upper bound, so it is applied to single cameras and not to the network as a
whole: a network-wide figure would assume the species lives at every camera.
"""
from collections import Counter, defaultdict
from datetime import date, timedelta
from statistics import median

from sqlalchemy import text

from . import gap_analysis as ga
from . import gap_metrics as gm
from .consensus import consensus_ctes

# Introduced in Ukraine by people. The golden jackal is left out on purpose: it
# spreads on its own. ct_db has no such column, hence the list of names.
NON_NATIVE = frozenset(n.lower() for n in (
    'Nyctereutes procyonoides', 'Procyon lotor', 'Myocastor coypus', 'Ondatra zibethicus',
    'Neogale vison', 'Neovison vison', 'Mustela vison', 'Cervus nippon', 'Dama dama',
    'Ovis musimon', 'Ovis aries musimon', 'Ovis gmelini musimon', 'Phasianus colchicus',
    'Branta canadensis', 'Alopochen aegyptiaca', 'Aix galericulata', 'Psittacula krameri',
))

TAG_JUVENILE, TAG_WITH_YOUNG = 10, 11       # behavior_types ids of ct_db
MIN_GROUP_SERIES = 5       # fewer series: no mean group size
MIN_ACTIVITY = 20          # records (months) or series (hours) for a sentence on activity
MIN_MONTH_EFFORT = 30      # camera-days for a month to take part in the comparison of months,
                           # and at least half of the median month
MIN_HOURS_SHARE = 40       # % of series in the busiest six hours (an even spread gives 25)
ESSAY_MIN_RECORDS = 5      # rarer species get a paragraph only when protected or non-native

GBIF_RADIUS_M = 25000
GBIF_MAX_UNCERTAINTY_M = 10000
CONFIDENCE = 0.95
MIN_P_UNITS = 10           # camera-weeks with a record, for a usable probability
MIN_P_LOCATIONS = 10        # fewer: one dense herd in one place would speak for the country

# In order of priority: a deployment may carry several flags, a day has one cause.
LOSS_CAUSES = (
    ('stolen', 'qc_stolen'), ('broken', 'qc_non_functional'), ('no_upload', 'qc_no_data_uploaded_by_pa'),
    ('hardware', 'qc_hardware_issue'), ('firmware', 'qc_firmware_issue'), ('sd', 'qc_sd_issue'),
    ('battery', 'qc_battery_issue'), ('settings', 'qc_settings_issue'), ('unusable', 'qc_data_not_usable'),
)
CAUSE_ORDER = tuple(k for k, _c in LOSS_CAUSES) + ('pending', 'unknown')


def is_non_native(latin):
    return (latin or '').strip().lower() in NON_NATIVE


# ─── Group size and young ─────────────────────────────────────────────────────

def fetch_groups(conn, cond, params, start, end, species_ids):
    """[(series, species, location, day, animals, young)] of verified series.

    ``animals`` is the median of what the verifiers counted (the lower of the two
    middle ones), so that one typing error does not become the largest group.
    ``young``: at least one verifier tagged a juvenile or an adult with juveniles.
    """
    if not species_ids:
        return []
    ctes = consensus_ctes("""FROM identifications i
            JOIN photos p ON p.id = i.photo_id
            WHERE p.observation_id IN (SELECT id FROM obs)""")
    rows = conn.execute(text(f"""
        WITH obs AS (
            SELECT o.id, o.location_id, DATE(o.series_start_time) AS d
            FROM observations o
            JOIN locations l ON l.id = o.location_id
            WHERE o.status IN ('completed', 'archived') AND l.is_valid IS NOT FALSE AND {cond}
              AND DATE(o.series_start_time) BETWEEN :start AND :end
        ),
        {ctes},
        Sizes AS (
            SELECT observation_id, species_id,
                   PERCENTILE_DISC(0.5) WITHIN GROUP (ORDER BY GREATEST(COALESCE(quantity, 1), 1)) AS animals
            FROM ObservationVotes GROUP BY observation_id, species_id
        ),
        Young AS (
            SELECT DISTINCT p.observation_id, i.species_id
            FROM photos p
            JOIN identifications i ON i.photo_id = p.id
            JOIN identification_behaviors ib ON ib.identification_id = i.id
            WHERE p.observation_id IN (SELECT id FROM obs) AND ib.behavior_type_id = ANY(:young)
        )
        SELECT obs.id, rc.species_id, obs.location_id, obs.d, s.animals, (y.observation_id IS NOT NULL)
        FROM obs
        JOIN RankedConsensus rc ON rc.observation_id = obs.id AND rc.accepted
        JOIN Sizes s ON s.observation_id = obs.id AND s.species_id = rc.species_id
        LEFT JOIN Young y ON y.observation_id = obs.id AND y.species_id = rc.species_id
        WHERE rc.species_id = ANY(:ids)
    """), dict(params, start=start, end=end, ids=sorted(species_ids),
               young=[TAG_JUVENILE, TAG_WITH_YOUNG])).fetchall()
    return [tuple(r) for r in rows]


def summarize_groups(rows):
    """{species: series, mean, max, share in groups, series / locations / months with young}."""
    per = defaultdict(list)
    for _oid, sid, lid, d, animals, young in rows:
        per[sid].append((int(animals), bool(young), lid, d))
    out = {}
    for sid, items in per.items():
        sizes = [n for n, _y, _l, _d in items]
        with_young = [(lid, d) for _n, y, lid, d in items if y]
        out[sid] = {
            'series': len(items),
            'mean': sum(sizes) / len(sizes) if len(sizes) >= MIN_GROUP_SERIES else None,
            'max': max(sizes),
            'grouped': sum(1 for n in sizes if n > 1),
            'young_series': len(with_young),
            'young_locations': len({lid for lid, _d in with_young}),
            'young_months': sorted({d.month for _l, d in with_young}),
        }
    return out


# ─── Lost camera-days ─────────────────────────────────────────────────────────

def fetch_deployments(conn, cond, params):
    cols = ', '.join(f'd.{c}' for _k, c in LOSS_CAUSES)
    rows = conn.execute(text(f"""
        SELECT d.location_id, l.name, d.name, d.start_date, d.end_date, d.study_year, {cols}
        FROM deployments d
        JOIN locations l ON l.id = d.location_id
        WHERE l.is_valid IS NOT FALSE AND {cond}
    """), params).fetchall()
    return [{'location_id': r[0], 'location': r[1], 'name': r[2], 'start': r[3], 'end': r[4], 'year': r[5],
             'causes': [k for (k, _c), v in zip(LOSS_CAUSES, r[6:]) if v]} for r in rows]


def lost_days(deployments, data, start, end, today=None):
    """Pure: camera-days the journal promises and the data do not show, by cause.

    A day is lost when a deployment covers it and it is not a camera-day. It
    counts once per location, with the first cause of ``LOSS_CAUSES`` among the
    deployments covering it; a day with only unverified series is ``pending``.
    """
    end = min(end, today or date.today())
    dated, undated = [], []
    for dep in deployments:
        if dep['start'] and dep['end'] and dep['end'] >= dep['start']:
            if dep['start'] <= end and dep['end'] >= start:
                dated.append(dep)
        elif dep['year'] is None or start.year <= dep['year'] <= end.year:
            undated.append(dep)
    planned = defaultdict(lambda: defaultdict(set))       # location -> day -> causes
    flagged = Counter()
    for dep in dated:
        flagged.update(dep['causes'])
        d, last = max(dep['start'], start), min(dep['end'], end)
        while d <= last:
            planned[dep['location_id']][d].update(dep['causes'])
            d += timedelta(days=1)
    lost, places, by_location = Counter(), defaultdict(set), defaultdict(Counter)
    n_planned = 0
    for lid, days in planned.items():
        effort, pending = data.effort_days.get(lid, set()), data.pending_days.get(lid, set())
        n_planned += len(days)
        for d, causes in days.items():
            if d in effort:
                continue
            cause = 'pending' if d in pending else next((k for k, _c in LOSS_CAUSES if k in causes), 'unknown')
            lost[cause] += 1
            places[cause].add(lid)
            by_location[lid][cause] += 1
    working = {lid for lid, days in data.effort_days.items() if days}
    # Breaks between working days at locations the journal does not know.
    breaks = {}
    for lid in working - set(planned):
        days = data.effort_days[lid]
        n = (max(days) - min(days)).days + 1 - len(days)
        n -= sum(1 for d in data.pending_days.get(lid, ()) if min(days) < d < max(days))
        if n > 0:
            breaks[lid] = n
    return {
        'n_deployments': len(dated), 'planned': n_planned, 'lost': sum(lost.values()),
        'causes': [{'key': k, 'flagged': flagged.get(k, 0), 'locations': len(places.get(k, ())),
                    'days': lost.get(k, 0)} for k in CAUSE_ORDER if lost.get(k) or flagged.get(k)],
        'by_location': {lid: dict(c) for lid, c in by_location.items()},
        'names': {dep['location_id']: dep['location'] for dep in dated},
        'undated': undated, 'unlisted': sorted(working - set(planned)), 'breaks': breaks,
    }


# ─── Species not found ────────────────────────────────────────────────────────

def fetch_gbif_nearby(conn, points, radius_m=GBIF_RADIUS_M):
    """Mammals with GBIF records near the cameras; [] when the cache was never filled."""
    if not points or conn.execute(text("SELECT to_regclass('gbif_cell_counts')")).scalar() is None:
        return []
    from .gbif_cache import gbif_year_window
    y0, y1 = gbif_year_window()
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    rows = conn.execute(text("""
        SELECT t.scientific_name, t.name_uk, t.name_en, t.ct_species_id, c.e_km, c.n_km, SUM(c.n_records)
        FROM gbif_cell_counts c JOIN gbif_taxa t ON t.taxon_key = c.taxon_key
        WHERE c.year BETWEEN :y0 AND :y1 AND (c.uncertainty_m IS NULL OR c.uncertainty_m <= :unc)
          AND c.e_km BETWEEN :x0 AND :x1 AND c.n_km BETWEEN :n0 AND :n1
        GROUP BY 1, 2, 3, 4, 5, 6
    """), {'y0': y0, 'y1': y1, 'unc': GBIF_MAX_UNCERTAINTY_M,
           'x0': int((min(xs) - radius_m) // 1000), 'x1': int((max(xs) + radius_m) // 1000),
           'n0': int((min(ys) - radius_m) // 1000), 'n1': int((max(ys) + radius_m) // 1000)}).fetchall()
    out = {}
    for latin, uk, en, sid, e, n, count in rows:
        x, y = e * 1000 + 500, n * 1000 + 500
        if min((x - px) ** 2 + (y - py) ** 2 for px, py in points) > radius_m ** 2:
            continue
        item = out.setdefault(latin, {'latin': latin, 'name_uk': uk or latin, 'name_en': en or latin,
                                      'id': sid, 'gbif': 0})
        item['gbif'] += int(count)
    return sorted(out.values(), key=lambda r: r['latin'])


def platform_probabilities(conn, exclude_species_ids=()):
    """{species: weekly detection probability} over the whole platform."""
    data = ga.fetch_gap_data(conn, 'TRUE', {}, taxon='mammals', exclude_species_ids=exclude_species_ids)
    places = Counter(sid for per in data.detections.values() for sid, days in per.items() if days)
    probs = ga.species_detection_probabilities(data, ga.UNIT_WEEK, min_units=MIN_P_UNITS)
    return {sid: p for sid, p in probs.items() if places[sid] >= MIN_P_LOCATIONS}


def not_found(candidates, probabilities, camera_days):
    """Pure: rows of the table; ``camera_days`` is the effort of every working camera."""
    weeks = [n / ga.UNIT_LENGTH_DAYS[ga.UNIT_WEEK] for n in camera_days if n]
    out = []
    for c in candidates:
        p = probabilities.get(c.get('id'))
        row = dict(c, p=p, weeks=None, typical=None, enough=None, cameras=len(weeks))
        if p is not None and weeks:
            row['weeks'] = gm.units_for_confidence(p, CONFIDENCE)
            row['typical'] = gm.detection_confidence(p, median(weeks))
            row['enough'] = sum(1 for w in weeks if gm.detection_confidence(p, w) >= CONFIDENCE)
        out.append(row)
    return out


def collect_not_found(conn, report, comparison, meta_of, exclude_species_ids=()):
    """Mammals not recorded in the period but known here: earlier records, or GBIF nearby.

    Without ``comparison`` (one-period report) earlier records are not used.
    """
    found = {r['id'] for r in report['species']}
    found_latin = {r['latin'].lower() for r in report['species']}
    missing = dict(comparison['missing']) if comparison else {}
    nearby = [g for g in report['extra']['gbif'] if g['id'] not in found and g['latin'].lower() not in found_latin
              and g['id'] not in set(exclude_species_ids or ())]
    meta = meta_of(conn, set(missing) | {g['id'] for g in nearby if g['id']})
    items = {}
    for sid, m in missing.items():
        if meta.get(sid, {}).get('category') == 'mammals':
            items[meta[sid]['latin'].lower()] = dict(meta[sid], last=m['last'], gbif=0)
    for g in nearby:
        base = dict({'category': 'mammals', 'class': 'Mammalia', 'order': None, 'family': None, 'redbook': None,
                     'last': None, 'listed': g['id'] in meta}, **g)
        if g['id'] in meta:
            base.update(meta[g['id']])
        items.setdefault(base['latin'].lower(), base)['gbif'] = g['gbif']
    if not items:
        return []
    probs = platform_probabilities(conn, exclude_species_ids) if any(i.get('id') for i in items.values()) else {}
    return not_found(list(items.values()), probs, [r['camera_days'] for r in report['locations']])


# ─── Everything of one period ─────────────────────────────────────────────────

def collect(conn, cond, params, data, start, end):
    p = dict(params)
    rows = fetch_groups(conn, cond, p, start, end, data.species)
    pending = conn.execute(text(f"""
        SELECT o.location_id, COUNT(*) FROM observations o
        JOIN locations l ON l.id = o.location_id
        WHERE l.is_valid IS NOT FALSE AND {cond} AND o.status NOT IN ('completed', 'archived')
          AND DATE(o.series_start_time) BETWEEN :start AND :end
        GROUP BY o.location_id
    """), dict(p, start=start, end=end)).fetchall()
    points = [(info['x'], info['y']) for lid, info in data.locations.items()
              if data.effort_days.get(lid) and info.get('precise', True)]
    return {
        'groups': summarize_groups(rows),
        'losses': lost_days(fetch_deployments(conn, cond, p), data, start, end),
        'gbif': fetch_gbif_nearby(conn, points),
        'pending': {lid: n for lid, n in pending},
        'no_biotope': sorted(lid for lid, days in data.effort_days.items() if days and not data.biotopes.get(lid)),
        'series_of': _series_of(rows),
    }


def _series_of(rows, limit=2):
    """{species: [(series, location, day)]} of species with at most ``limit`` record days."""
    per = defaultdict(list)
    for oid, sid, lid, d, _n, _y in rows:
        per[sid].append((oid, lid, d))
    return {sid: sorted(v, key=lambda x: (x[2], x[0])) for sid, v in per.items()
            if len({(lid, d) for _o, lid, d in v}) <= limit}


# ─── Species paragraphs: what the data allow to say ───────────────────────────

def peak_month(by_month, effort_month):
    """(month, rate) of the highest rate among months with enough effort, or None."""
    if sum(by_month.values()) < MIN_ACTIVITY:
        return None
    records, effort = Counter(), Counter()
    for (_y, m), n in by_month.items():
        records[m] += n
    for (_y, m), n in effort_month.items():
        effort[m] += n
    floor = max(MIN_MONTH_EFFORT, median(effort.values()) / 2) if effort else 0
    months = [m for m, n in effort.items() if n >= floor]
    if len(months) < 4:
        return None
    best = max(months, key=lambda m: (records[m] / effort[m], -m))
    return best, 100.0 * records[best] / effort[best]


def busiest_hours(diel, width=6):
    """(first hour, end hour, share of series) of the busiest ``width`` hours, or None."""
    total = sum(diel)
    if total < MIN_ACTIVITY:
        return None
    sums = [sum(diel[(h + k) % 24] for k in range(width)) for h in range(24)]
    h = max(range(24), key=lambda i: (sums[i], -i))
    share = 100.0 * sums[h] / total
    return (h, (h + width) % 24, share) if share >= MIN_HOURS_SHARE else None


TEXTS = {
    'uk': {
        'h_nonnative': 'Чужорідні види',
        'nonnative_none': 'Чужорідних видів серед перевірених реєстрацій немає.',
        'nonnative_note': 'До чужорідних віднесено види, завезені в Україну людиною (єнотовидна собака, єнот-полоскун, ондатра, нутрія, американська норка, лань, плямистий олень, муфлон, фазан та інші). Шакал сюди не входить, бо розселюється сам.',
        'nonnative_table': 'Чужорідні види на фотопастках',
        'h_groups': 'Розмір груп і молодняк',
        'groups_intro': 'Розмір групи дорівнює кількості тварин, яку верифікатори побачили в одній серії (табл. [[tab_groups]]). Це нижня межа, бо частина групи могла не потрапити в кадр. Та сама група потрапляє в багато серій, тому суму серій не можна читати як кількість тварин.',
        'groups_table': 'Розмір груп і серії з молодняком',
        'groups_cols': ['Вид', 'Серій', 'Тварин у серії, середнє', 'Найбільше в серії', 'Серій із 2 і більше, %', 'Серій із молодняком', 'Локацій із молодняком', 'Місяці з молодняком'],
        'groups_note': 'Середнє подано від {n} серій. Кілька верифікаторів: узято медіану їхніх чисел. Молодняк: серії, де бодай один верифікатор поставив тег «Молода особина» або «Дорослий з потомством»; без тегу молодняк міг лишитися непозначеним.',
        'h_losses': 'Втрачені камеро-доби',
        'losses_none': 'У журналі розгортань немає записів за цей період, тому причини втрат назвати не можна.',
        'losses_breaks': 'За самими даними, між першою і останньою робочою добою є перерви загалом на {days} діб на {n} локаціях без записів у журналі. Чи стояла тоді камера, невідомо.',
        'losses_intro': 'За журналом розгортань камери мали працювати {planned} діб, з них без придатних даних {lost} ({share}%). Причини подано в табл. [[tab_losses]].',
        'losses_all_ok': 'За журналом розгортань камери мали працювати {planned} діб, і за всі ці доби є придатні дані.',
        'losses_table': 'Втрачені камеро-доби за причинами з журналу розгортань',
        'losses_cols': ['Причина', 'Розгортань із позначкою', 'Локацій із втратами', 'Втрачено камеро-діб'],
        'losses_note': 'Доба має одну причину. Якщо камера зупинилася раніше, у журналі зазвичай стоїть фактична дата кінця, тому доби після зупинки сюди не потрапляють, і втрати від батарей чи карток занижені.',
        'losses_unlisted': 'Локацій, які працювали, але не мають запису в журналі за цей період: {n}.',
        'losses_undated': 'Розгортань без дат: {n}. Їхні доби врахувати не можна.',
        'causes': {'stolen': 'Камеру вкрадено', 'broken': 'Камера не працювала', 'no_upload': 'Дані не передано',
                   'hardware': 'Несправність обладнання', 'firmware': 'Збій прошивки', 'sd': 'Карта пам\'яті',
                   'battery': 'Батареї', 'settings': 'Неправильні налаштування', 'unusable': 'Дані непридатні',
                   'pending': 'Є лише неперевірені серії', 'unknown': 'Причину не записано'},
        'h_notfound': 'Види, яких не виявлено',
        'notfound_intro': 'У табл. [[tab_notfound]] зібрано ссавців, яких у звітному періоді не зареєстровано, хоча вони {sources}. Таблиця показує, чи вистачило б зусилля, щоб їх помітити.',
        'notfound_src_both': 'траплялися на фотопастках установи раніше або мають записи в GBIF не далі {km} км від камер',
        'notfound_src_gbif': 'мають записи в GBIF не далі {km} км від камер',
        'notfound_none': 'Ссавців, які траплялися тут раніше або відомі поруч за даними GBIF і яких не зареєстровано цього разу, немає.',
        'notfound_none_gbif': 'Ссавців, відомих поруч за даними GBIF і не зареєстрованих у звітному періоді, немає (або дані GBIF не завантажено).',
        'notfound_table': 'Незареєстровані ссавці: чи вистачило зусилля',
        'notfound_cols': ['Вид', 'Латинська назва', 'ЧКУ', 'Остання реєстрація тут', 'Записів GBIF поруч', 'Імовірність за камеро-тиждень, %', 'Тижнів на камеру для 95%', 'На типовій камері, %', 'Камер із достатнім зусиллям'],
        'notfound_note': 'Імовірність: частка камеро-тижнів із реєстрацією на локаціях платформи, де вид є. Оцінка завищена, бо локації без реєстрацій не враховано, тож справжнє потрібне зусилля більше. «На типовій камері»: імовірність помітити вид за медіанне зусилля камери, якщо він там буває. Риска: на платформі замало реєстрацій для оцінки (менше {n} локацій). У стовпці «ЧКУ» риска означає, що виду немає в довіднику платформи, тож категорію перевірте самі. Висока імовірність не доводить відсутності виду на території, а лише робить пропуск на цих точках малоймовірним.',
        'h_essays': 'Коротко про види',
        'essays_intro': 'Абзаци складено автоматично з чисел звіту. Подано види Червоної книги, чужорідні й ті, що мають щонайменше {n} реєстрацій. Місяць найвищої частоти названо за достатнього зусилля, години активності тоді, коли на шість годин припадає щонайменше {share}% серій.',
        'es_main': '{name} ({latin}): {n} з {total} локацій ({share}%), реєстрацій {records}, тобто {rate} на 100 камеро-діб.',
        'es_month': ' Найвища частота {month} ({rate} на 100 камеро-діб).',
        'es_hours': ' На проміжок {h0}:00–{h1}:00 припадає {share}% серій.',
        'es_group': ' У серії в середньому {mean} ос., найбільше {max}.',
        'es_group_max': ' Найбільше в одній серії: {max} ос.',
        'es_young': ' Серій із молодняком {n} ({months}).',
        'es_new': ' Раніше на фотопастках установи цього виду не було.',
        'es_compare': ' {season} {now}: частота {r1} проти {r0} у {prev} ({verdict}{matched}).',
        'es_same': ', на спільних точках так само', 'es_other': '; на спільних точках: {matched}',
        'months_in': ('у січні', 'у лютому', 'у березні', 'у квітні', 'у травні', 'у червні', 'у липні',
                      'у серпні', 'у вересні', 'у жовтні', 'у листопаді', 'у грудні'),
    },
    'en': {
        'h_nonnative': 'Non-native species',
        'nonnative_none': 'No non-native species among the verified records.',
        'nonnative_note': 'Non-native: species brought to Ukraine by people (raccoon dog, raccoon, muskrat, coypu, American mink, fallow deer, sika deer, mouflon, pheasant and others). The golden jackal is not included, because it spreads on its own.',
        'nonnative_table': 'Non-native species on camera traps',
        'h_groups': 'Group size and young',
        'groups_intro': 'Group size is the number of animals verifiers saw in one series (Table [[tab_groups]]). It is a lower bound, because part of a group may stay out of the frame. The same group appears in many series, so their sum is not a number of animals.',
        'groups_table': 'Group size and series with young',
        'groups_cols': ['Species', 'Series', 'Animals per series, mean', 'Most in a series', 'Series with 2 or more, %', 'Series with young', 'Locations with young', 'Months with young'],
        'groups_note': 'The mean is given from {n} series on. Several verifiers: the median of their counts. Young: series where at least one verifier set the tag "Juvenile" or "Adult with juveniles"; untagged young are missed.',
        'h_losses': 'Lost camera-days',
        'losses_none': 'The deployment journal has no entries for this period, so the causes of losses cannot be named.',
        'losses_breaks': 'The data alone show breaks of {days} days in total between the first and the last working day at {n} locations without a journal entry. Whether a camera stood there is unknown.',
        'losses_intro': 'By the deployment journal the cameras should have run for {planned} days; {lost} of them ({share}%) have no usable data. Table [[tab_losses]] gives the causes.',
        'losses_all_ok': 'By the deployment journal the cameras should have run for {planned} days, and all of these days have usable data.',
        'losses_table': 'Lost camera-days by cause in the deployment journal',
        'losses_cols': ['Cause', 'Deployments with the flag', 'Locations with losses', 'Camera-days lost'],
        'losses_note': 'A day has one cause. When a camera stopped early, the journal usually holds the actual end date, so the days after the stop are not here and losses to batteries or cards are too low.',
        'losses_unlisted': 'Locations that worked but have no journal entry for this period: {n}.',
        'losses_undated': 'Deployments without dates: {n}. Their days cannot be counted.',
        'causes': {'stolen': 'Camera stolen', 'broken': 'Camera not working', 'no_upload': 'Data not handed over',
                   'hardware': 'Hardware fault', 'firmware': 'Firmware fault', 'sd': 'Memory card',
                   'battery': 'Batteries', 'settings': 'Wrong settings', 'unusable': 'Data not usable',
                   'pending': 'Only unverified series', 'unknown': 'Cause not recorded'},
        'h_notfound': 'Species not found',
        'notfound_intro': 'Table [[tab_notfound]] lists mammals not recorded in the report period although they {sources}. It shows whether the effort was enough to notice them.',
        'notfound_src_both': 'were on the camera traps of the institution earlier or have GBIF records within {km} km of the cameras',
        'notfound_src_gbif': 'have GBIF records within {km} km of the cameras',
        'notfound_none': 'There are no mammals recorded here earlier, or known nearby from GBIF, that were not recorded this time.',
        'notfound_none_gbif': 'There are no mammals known nearby from GBIF that were not recorded in the period (or GBIF data are not loaded).',
        'notfound_table': 'Mammals not recorded: was the effort enough',
        'notfound_cols': ['Species', 'Scientific name', 'RDBU', 'Last record here', 'GBIF records nearby', 'Probability per camera-week, %', 'Weeks per camera for 95%', 'At a typical camera, %', 'Cameras with enough effort'],
        'notfound_note': 'Probability: share of camera-weeks with a record at the platform\'s locations where the species occurs. It is too high, because locations without records are left out, so the effort really needed is larger. "At a typical camera": chance to notice the species with the median effort of a camera, if it visits the place. Dash: too few records on the platform for an estimate (under {n} locations). In the column RDBU a dash means that the species is not on the species list of the platform, so check its category yourself. A high probability does not prove absence from the territory; it only makes a miss at these points unlikely.',
        'h_essays': 'Species in brief',
        'essays_intro': 'The paragraphs are put together automatically from the numbers of the report. They cover Red Data Book species, non-native species and those with at least {n} records. The month with the highest rate is named when the effort allows it, the active hours when six hours hold at least {share}% of the series.',
        'es_main': '{name} ({latin}): {n} of {total} locations ({share}%), {records} records, or {rate} per 100 camera-days.',
        'es_month': ' The rate was highest {month} ({rate} per 100 camera-days).',
        'es_hours': ' {share}% of the series fall between {h0}:00 and {h1}:00.',
        'es_group': ' {mean} animals per series on average, {max} at most.',
        'es_group_max': ' Most animals in one series: {max}.',
        'es_young': ' Series with young: {n} ({months}).',
        'es_new': ' Not on the camera traps of the institution before.',
        'es_compare': ' {season} {now}: rate {r1} against {r0} in {prev} ({verdict}{matched}).',
        'es_same': ', the same at matched points', 'es_other': '; at matched points: {matched}',
        'months_in': ('in January', 'in February', 'in March', 'in April', 'in May', 'in June', 'in July',
                      'in August', 'in September', 'in October', 'in November', 'in December'),
    },
}
