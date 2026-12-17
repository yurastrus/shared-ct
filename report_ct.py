# SPDX-License-Identifier: AGPL-3.0-only
"""Camera-trap report for one institution and period, as a DOCX (Beta).

A Chronicle-of-Nature-like summary built on the platform's own counting rules,
so the numbers agree with the rest of the module:

* records and camera-days come from ``gap_analysis.fetch_gap_data``: one record
  is one species at one location on one calendar day, from verified series
  only, with every species the consensus accepted (``consensus.py``); a
  camera-day follows the coverage-calendar rule of that module;
* domestic animals, people and coarse labels are left out (``s.id > 0`` and
  ``DOMESTIC_SPECIES_IDS``);
* unverified series are counted and reported, never silently dropped.

The report states data; interpretation is the author's job. Generic parts
(boundaries, maps, DOCX, jobs) are in ``report_kit.py``.
"""
from collections import Counter, defaultdict
from datetime import date, datetime

from sqlalchemy import text

from . import gap_analysis as ga
from . import report_kit as rk
from .consensus import consensus_ctes

MAX_SPECIES_MAPS = 12      # most recorded species with their own map (plus every Red Book one)
TOP_CHART_SPECIES = 15
SEASON_SPECIES = 6
DIEL_SPECIES = 6
MAP_WIDTH_IN = 6.7
MAP_ASPECT = 1.3           # width / height of every map in the report

CATEGORY_ORDER = ('mammals', 'birds', 'other')

REDBOOK_LABELS = {
    'uk': {'extinct': 'зниклий', 'extinct_in_wild': 'зниклий в природі', 'endangered': 'зникаючий',
           'vulnerable': 'вразливий', 'rare': 'рідкісний', 'not_evaluated': 'неоцінений',
           'data_deficient': 'недостатньо відомий'},
    'en': {'extinct': 'extinct', 'extinct_in_wild': 'extinct in the wild', 'endangered': 'endangered',
           'vulnerable': 'vulnerable', 'rare': 'rare', 'not_evaluated': 'not evaluated',
           'data_deficient': 'data deficient'},
}

MONTHS = {
    'uk': ('січ', 'лют', 'бер', 'кві', 'тра', 'чер', 'лип', 'сер', 'вер', 'жов', 'лис', 'гру'),
    'en': ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'),
}

# Report prose. Kept here rather than in the gettext catalogue: the report is
# built in a background thread without a request locale, and every sentence
# is filled from data anyway.
T = {
    'uk': {
        'title': 'Звіт фотопасткового моніторингу',
        'period': 'Період: {start} – {end}',
        'generated': 'Згенеровано {date} на платформі biomon. Чернетка: числа обчислено автоматично, тлумачення додає автор.',
        'territory': 'Територія: {name}',
        'no_boundary': 'Межі території не задано; карти центровано за локаціями.',
        'h_summary': 'Загальні відомості',
        'h_rules': 'Як рахувалися дані',
        'rules': [
            'Реєстрація: один вид на одній локації за одну календарну добу. Кілька серій однієї тварини за день дають одну реєстрацію.',
            'Враховано лише перевірені серії (статус «завершено» або «архів»). Вид серії визначено консенсусом верифікаторів: головний вид і кожен вид, який назвали більше половини людей.',
            'Камеро-доба: день, коли камера працювала, за правилом календаря покриття (розгортання і дні з серіями, прогалини до {gap} діб заповнено). Дні лише з неперевіреними серіями не рахуються.',
            'Частота: реєстрації на 100 камеро-діб, сумарно по всіх локаціях. Порівнювати її між видами можна лише обережно: імовірність виявлення різна.',
            'Свійські тварини, люди, транспорт і неточні визначення (наприклад «птах», «куницеві») у таблиці видів не входять.',
        ],
        'facts': [
            ('n_locations', 'Локацій із зусиллям у періоді'),
            ('n_inside', 'З них у межах території'),
            ('camera_days', 'Камеро-діб'),
            ('n_series_verified', 'Перевірених серій'),
            ('n_series_pending', 'Неперевірених серій (не враховано)'),
            ('n_records', 'Реєстрацій диких тварин'),
            ('n_species', 'Видів'),
            ('n_mammals', 'з них ссавців'),
            ('n_birds', 'з них птахів'),
            ('n_redbook', 'Видів Червоної книги України (2021)'),
        ],
        'pending_note': 'Неперевірені серії становлять {share:.0f}% усіх серій періоду: поки їх не переглянуто, кількість реєстрацій занижена.',
        'h_effort': 'Зусилля',
        'effort_map': 'Локації фотопасток. Розмір кружка пропорційний кількості камеро-діб.',
        'effort_table': 'Зусилля і реєстрації по локаціях',
        'effort_cols': ['Локація', 'Широта', 'Довгота', 'Перша доба', 'Остання доба', 'Камеро-діб', 'Реєстрацій', 'Видів'],
        'effort_month': 'Камеро-доби по місяцях',
        'camera_days_axis': 'Камеро-діб',
        'h_species': 'Видовий склад',
        'species_table': 'Види, зареєстровані фотопастками',
        'species_cols': ['№', 'Вид', 'Латинська назва', 'ЧКУ', 'Реєстрацій', 'Локацій', 'На 100 камеро-діб'],
        'cat': {'mammals': 'Ссавці', 'birds': 'Птахи', 'other': 'Інші'},
        'top_chart': 'Найчастіше зареєстровані види',
        'records_axis': 'Реєстрацій',
        'no_records': 'За обраний період перевірених реєстрацій немає.',
        'h_redbook': 'Види Червоної книги України',
        'redbook_none': 'Видів Червоної книги України серед реєстрацій немає.',
        'redbook_table': 'Види Червоної книги України (наказ Мінприроди №29 від 19.01.2021)',
        'redbook_cols': ['Вид', 'Латинська назва', 'Категорія', 'Реєстрацій', 'Локацій', 'Перша', 'Остання'],
        'h_maps': 'Поширення видів',
        'maps_intro': 'Карти для {n} найчастіше зареєстрованих видів і всіх видів Червоної книги. Сірі кружки: локації без реєстрацій виду.',
        'species_map': '{name} ({latin}): реєстрації по локаціях',
        'legend_with': 'реєстрації виду',
        'legend_without': 'локація без реєстрацій',
        'h_season': 'Сезонна динаміка',
        'season_chart': 'Реєстрації на 100 камеро-діб по місяцях',
        'rate_axis': 'На 100 камеро-діб',
        'h_diel': 'Добова активність',
        'diel_chart': 'Розподіл перевірених серій за годиною доби (час камери)',
        'series_axis': 'Серій',
        'hour_axis': 'Година',
        'outside_note': '{n} з {total} локацій лежать поза межами території.',
        'units': ('м', 'км'),
        'table_word': 'Таблиця',
        'figure_word': 'Рис.',
    },
    'en': {
        'title': 'Camera-trap monitoring report',
        'period': 'Period: {start} – {end}',
        'generated': 'Generated {date} on the biomon platform. Draft: numbers are computed automatically; interpretation is the author\'s.',
        'territory': 'Territory: {name}',
        'no_boundary': 'No territory boundary given; maps are centred on the locations.',
        'h_summary': 'Overview',
        'h_rules': 'How the data were counted',
        'rules': [
            'Record: one species at one location on one calendar day. Several series of the same animal on a day make one record.',
            'Only verified series (status completed or archived) are counted. The species of a series follow the verifiers\' consensus: the top species and every species named by more than half of the people.',
            'Camera-day: a day the camera was running, by the coverage-calendar rule (deployments and days with series, gaps up to {gap} days filled). Days with only unverified series do not count.',
            'Rate: records per 100 camera-days, summed over all locations. Compare it between species with care: detectability differs.',
            'Domestic animals, people, vehicles and coarse labels (e.g. "bird", "mustelid") are not in the species table.',
        ],
        'facts': [
            ('n_locations', 'Locations with effort in the period'),
            ('n_inside', 'of them inside the territory'),
            ('camera_days', 'Camera-days'),
            ('n_series_verified', 'Verified series'),
            ('n_series_pending', 'Unverified series (not counted)'),
            ('n_records', 'Records of wild animals'),
            ('n_species', 'Species'),
            ('n_mammals', 'of them mammals'),
            ('n_birds', 'of them birds'),
            ('n_redbook', 'Red Data Book of Ukraine (2021) species'),
        ],
        'pending_note': 'Unverified series are {share:.0f}% of all series of the period: until they are reviewed, record counts are too low.',
        'h_effort': 'Effort',
        'effort_map': 'Camera-trap locations. Circle size is proportional to camera-days.',
        'effort_table': 'Effort and records per location',
        'effort_cols': ['Location', 'Latitude', 'Longitude', 'First day', 'Last day', 'Camera-days', 'Records', 'Species'],
        'effort_month': 'Camera-days per month',
        'camera_days_axis': 'Camera-days',
        'h_species': 'Species',
        'species_table': 'Species recorded by camera traps',
        'species_cols': ['No.', 'Species', 'Scientific name', 'RDBU', 'Records', 'Locations', 'Per 100 camera-days'],
        'cat': {'mammals': 'Mammals', 'birds': 'Birds', 'other': 'Other'},
        'top_chart': 'Most recorded species',
        'records_axis': 'Records',
        'no_records': 'No verified records in the selected period.',
        'h_redbook': 'Red Data Book of Ukraine species',
        'redbook_none': 'No Red Data Book of Ukraine species among the records.',
        'redbook_table': 'Red Data Book of Ukraine species (Ministry order No. 29 of 19.01.2021)',
        'redbook_cols': ['Species', 'Scientific name', 'Category', 'Records', 'Locations', 'First', 'Last'],
        'h_maps': 'Species distribution',
        'maps_intro': 'Maps of the {n} most recorded species and of every Red Data Book species. Grey circles: locations without records of the species.',
        'species_map': '{name} ({latin}): records per location',
        'legend_with': 'records of the species',
        'legend_without': 'location without records',
        'h_season': 'Seasonal pattern',
        'season_chart': 'Records per 100 camera-days by month',
        'rate_axis': 'Per 100 camera-days',
        'h_diel': 'Diel activity',
        'diel_chart': 'Verified series by hour of day (camera clock)',
        'series_axis': 'Series',
        'hour_axis': 'Hour',
        'outside_note': '{n} of {total} locations lie outside the territory.',
        'units': ('m', 'km'),
        'table_word': 'Table',
        'figure_word': 'Fig.',
    },
}


# ─── Data ─────────────────────────────────────────────────────────────────────

def _inst_condition(institution_id):
    return ("EXISTS (SELECT 1 FROM location_institutions li_r "
            "WHERE li_r.location_id = l.id AND li_r.institution_id = :report_inst)",
            {'report_inst': int(institution_id)})


def collect(conn, institution_id, start, end, max_gap_days=15, exclude_species_ids=()):
    """Everything the report prints, as plain Python structures."""
    cond, params = _inst_condition(institution_id)
    data = ga.fetch_gap_data(conn, cond, params, start_date=start, end_date=end,
                             taxon='all', exclude_species_ids=exclude_species_ids,
                             max_gap_days=max_gap_days)

    species_ids = sorted(data.species)
    meta = {}
    if species_ids:
        rows = conn.execute(text("""
            SELECT id, category, "class", order_rank, family, redbook2021
            FROM species WHERE id = ANY(:ids)
        """), {'ids': species_ids}).fetchall()
        for sid, cat, cls, order_rank, family, rb in rows:
            meta[sid] = {'category': cat, 'class': cls, 'order': order_rank,
                         'family': family, 'redbook': rb}

    p = dict(params, start=start, end=end)
    row = conn.execute(text(f"""
        SELECT COUNT(*) FILTER (WHERE o.status IN ('completed', 'archived')) AS verified,
               COUNT(*) FILTER (WHERE o.status NOT IN ('completed', 'archived')) AS pending
        FROM observations o
        JOIN locations l ON l.id = o.location_id
        WHERE l.is_valid IS NOT FALSE AND {cond}
          AND DATE(o.series_start_time) BETWEEN :start AND :end
    """), p).first()
    n_verified, n_pending = (row.verified or 0, row.pending or 0) if row else (0, 0)

    # Diel activity: accepted species per verified series, by start hour.
    consensus_sql = consensus_ctes(
        """FROM identifications i
            JOIN photos p ON p.id = i.photo_id
            WHERE p.observation_id IN (SELECT id FROM obs)""")
    rows = conn.execute(text(f"""
        WITH obs AS (
            SELECT o.id, EXTRACT(HOUR FROM o.series_start_time)::int AS h
            FROM observations o
            JOIN locations l ON l.id = o.location_id
            WHERE o.status IN ('completed', 'archived')
              AND l.is_valid IS NOT FALSE AND {cond}
              AND DATE(o.series_start_time) BETWEEN :start AND :end
        ),
        {consensus_sql}
        SELECT rc.species_id, obs.h, COUNT(DISTINCT obs.id)
        FROM obs
        JOIN RankedConsensus rc ON rc.observation_id = obs.id AND rc.accepted
        WHERE rc.species_id = ANY(:ids)
        GROUP BY 1, 2
    """), dict(p, ids=species_ids or [0])).fetchall()
    diel = defaultdict(lambda: [0] * 24)
    for sid, h, n in rows:
        if h is not None and 0 <= h < 24:
            diel[sid][h] += n

    return summarize(data, meta, diel, n_verified, n_pending)


def summarize(data, meta, diel, n_verified, n_pending):
    """Pure: tables and series for the report from GapData and species metadata."""
    camera_days = sum(len(days) for days in data.effort_days.values())
    records = Counter()
    locations_of = defaultdict(set)
    first_last = {}
    by_month = defaultdict(Counter)            # species -> (year, month) -> records
    for lid, per in data.detections.items():
        for sid, days in per.items():
            if sid not in data.species:
                continue
            records[sid] += len(days)
            locations_of[sid].add(lid)
            for d in days:
                by_month[sid][(d.year, d.month)] += 1
            lo, hi = min(days), max(days)
            old = first_last.get(sid)
            first_last[sid] = (min(lo, old[0]), max(hi, old[1])) if old else (lo, hi)

    effort_month = Counter()
    for days in data.effort_days.values():
        for d in days:
            effort_month[(d.year, d.month)] += 1

    loc_rows = []
    for lid, info in data.locations.items():
        days = data.effort_days.get(lid, set())
        per = data.detections.get(lid, {})
        recs = sum(len(v) for sid, v in per.items() if sid in data.species)
        if not days and not recs:
            continue
        loc_rows.append({
            'id': lid, 'name': info['name'], 'lat': info['lat'], 'lon': info['lon'],
            'first': min(days) if days else None, 'last': max(days) if days else None,
            'camera_days': len(days), 'records': recs,
            'n_species': sum(1 for sid in per if sid in data.species),
            # A territory centroid counts in every total but is not drawn on a map
            # (coord_quality.py).
            'precise': info.get('precise', True),
        })
    loc_rows.sort(key=lambda r: r['name'] or '')

    species_rows = []
    for sid, n in records.items():
        info = data.species[sid]
        m = meta.get(sid, {})
        species_rows.append({
            'id': sid, 'name_uk': info['name_uk'], 'name_en': info['name_en'],
            'latin': info['scientific'], 'category': m.get('category') or 'other',
            'class': m.get('class'), 'order': m.get('order'), 'family': m.get('family'),
            'redbook': m.get('redbook'), 'records': n,
            'n_locations': len(locations_of[sid]),
            'rate': (100.0 * n / camera_days) if camera_days else None,
            'first': first_last[sid][0], 'last': first_last[sid][1],
            'locations': {lid: len(data.detections[lid][sid]) for lid in locations_of[sid]},
            'by_month': dict(by_month[sid]),
            'diel': list(diel.get(sid, [0] * 24)),
        })
    species_rows.sort(key=lambda r: (-r['records'], r['latin']))

    return {
        'locations': loc_rows,
        'species': species_rows,
        'effort_month': dict(effort_month),
        'facts': {
            'n_locations': len(loc_rows),
            'camera_days': camera_days,
            'n_series_verified': n_verified,
            'n_series_pending': n_pending,
            'n_records': sum(records.values()),
            'n_species': len(species_rows),
            'n_mammals': sum(1 for r in species_rows if r['category'] == 'mammals'),
            'n_birds': sum(1 for r in species_rows if r['category'] == 'birds'),
            'n_redbook': sum(1 for r in species_rows if r['redbook']),
        },
    }


def month_keys(start, end):
    """[(year, month)] covering the period."""
    out = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


# ─── Figures ──────────────────────────────────────────────────────────────────

def _map_figure(extent, tiles, boundary, draw, units=('m', 'km')):
    fig = rk.new_figure(MAP_WIDTH_IN, MAP_WIDTH_IN / MAP_ASPECT)
    ax = fig.add_axes([0, 0, 1, 1])
    rk.draw_map(ax, extent, tiles=tiles, boundary=boundary, units=units)
    draw(ax)
    return rk.figure_png(fig)


def _coord_cell(row, key):
    """Coordinate for the effort table; '≈' marks a territory centroid."""
    value = f"{row[key]:.5f}"
    return value if row.get('precise', True) else '≈' + value


def _mapped(report):
    """Locations placed on maps: only points measured on site (coord_quality.py)."""
    return [r for r in report['locations'] if r.get('precise', True)]


def effort_map(report, extent, tiles, boundary, t):
    locs = _mapped(report)

    def draw(ax):
        xy = [rk.to_mercator(r['lon'], r['lat']) for r in locs]
        if not xy:
            return
        xs, ys = zip(*xy)
        sizes = rk.point_sizes([r['camera_days'] for r in locs])
        ax.scatter(xs, ys, s=sizes, c='#1565c0', alpha=0.75, edgecolors='white',
                   linewidths=0.8, zorder=4)
        vmax = max(r['camera_days'] for r in locs) or 1
        handles = []
        for v in sorted({max(1, round(vmax / 4)), max(1, round(vmax / 2)), vmax}):
            handles.append(ax.scatter([], [], s=rk.point_sizes([v, vmax])[0], c='#1565c0',
                                      alpha=0.75, edgecolors='white', label=str(v)))
        ax.legend(handles=handles, title=t['camera_days_axis'], loc='upper left', fontsize=7,
                  title_fontsize=7, framealpha=0.85, labelspacing=1.2, borderpad=0.8)
    return _map_figure(extent, tiles, boundary, draw, t['units'])


def species_map(report, row, extent, tiles, boundary, t):
    locs = _mapped(report)

    def draw(ax):
        hit = row['locations']
        empty = [rk.to_mercator(r['lon'], r['lat']) for r in locs if r['id'] not in hit]
        if empty:
            xs, ys = zip(*empty)
            ax.scatter(xs, ys, s=14, facecolors='white', edgecolors='#757575', linewidths=0.8,
                       zorder=3, label=t['legend_without'])
        with_rec = [r for r in locs if r['id'] in hit]
        if with_rec:
            xs, ys = zip(*[rk.to_mercator(r['lon'], r['lat']) for r in with_rec])
            vals = [hit[r['id']] for r in with_rec]
            ax.scatter(xs, ys, s=rk.point_sizes(vals), c='#c62828', alpha=0.8,
                       edgecolors='white', linewidths=0.8, zorder=4, label=t['legend_with'])
        ax.legend(loc='upper left', fontsize=7, framealpha=0.85)
    return _map_figure(extent, tiles, boundary, draw, t['units'])


def bar_chart(labels, values, xlabel, horizontal=True, height=None):
    fig = rk.new_figure(6.7, height or max(2.2, 0.28 * len(labels) + 0.8))
    ax = fig.add_subplot(111)
    if horizontal:
        pos = list(range(len(labels)))[::-1]
        ax.barh(pos, values, color='#1565c0')
        ax.set_yticks(pos)
        ax.set_yticklabels(labels, fontsize=8)
        ax.set_xlabel(xlabel, fontsize=8)
        for p_, v in zip(pos, values):
            ax.text(v, p_, f' {v}', va='center', fontsize=7)
    else:
        ax.bar(range(len(labels)), values, color='#1565c0')
        ax.set_xticks(range(len(labels)))
        ax.set_xticklabels(labels, fontsize=7, rotation=90 if len(labels) > 14 else 0)
        ax.set_ylabel(xlabel, fontsize=8)
    ax.tick_params(labelsize=7)
    for side in ('top', 'right'):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    return rk.figure_png(fig)


def month_label(key, lang, multi_year):
    y, m = key
    name = MONTHS[lang][m - 1]
    return f'{name} {str(y)[2:]}' if multi_year else name


def season_chart(report, rows, months, lang, t):
    fig = rk.new_figure(6.7, 3.2)
    ax = fig.add_subplot(111)
    effort = report['effort_month']
    multi = len({y for y, _m in months}) > 1
    x = list(range(len(months)))
    for row in rows:
        ys = []
        for key in months:
            e = effort.get(key, 0)
            ys.append(100.0 * row['by_month'].get(key, 0) / e if e else float('nan'))
        ax.plot(x, ys, marker='o', markersize=3, linewidth=1.4, label=species_label(row, lang))
    ax.set_xticks(x)
    ax.set_xticklabels([month_label(k, lang, multi) for k in months], fontsize=7,
                       rotation=90 if len(months) > 14 else 0)
    ax.set_ylabel(t['rate_axis'], fontsize=8)
    ax.tick_params(labelsize=7)
    ax.legend(fontsize=7, ncol=2, frameon=False)
    for side in ('top', 'right'):
        ax.spines[side].set_visible(False)
    fig.tight_layout()
    return rk.figure_png(fig)


def diel_chart(rows, lang, t):
    n = len(rows)
    cols = 2
    nrows = (n + 1) // cols
    fig = rk.new_figure(6.7, 1.9 * nrows + 0.3)
    for i, row in enumerate(rows):
        ax = fig.add_subplot(nrows, cols, i + 1)
        ax.bar(range(24), row['diel'], color='#6a1b9a', width=0.85)
        ax.set_title(species_label(row, lang), fontsize=8)
        ax.set_xticks([0, 6, 12, 18, 23])
        ax.tick_params(labelsize=7)
        ax.set_xlim(-0.6, 23.6)
        for side in ('top', 'right'):
            ax.spines[side].set_visible(False)
        if i % cols == 0:
            ax.set_ylabel(t['series_axis'], fontsize=7)
        if i >= n - cols:
            ax.set_xlabel(t['hour_axis'], fontsize=7)
    fig.tight_layout()
    return rk.figure_png(fig)


def species_label(row, lang):
    return row['name_en'] if lang == 'en' else row['name_uk']


def _fmt_date(d):
    return d.strftime('%d.%m.%Y') if d else ''


def _fmt_rate(v, lang='uk'):
    """Rate with the decimal separator of the report language (comma in Ukrainian)."""
    if v is None:
        return ''
    out = f'{v:.2f}' if v < 10 else f'{v:.1f}'
    return out.replace('.', ',') if lang != 'en' else out


def _names_for(w, species):
    """Latin names in italics, Red Data Book species in red, everywhere in the text."""
    w.set_names(latin=[r['latin'] for r in species],
                red=[n for r in species if r['redbook'] for n in (r['latin'], r['name_uk'], r['name_en'])])


# ─── Document ─────────────────────────────────────────────────────────────────

def write_docx(report, path, *, lang, institution_name, start, end, boundary=None,
               boundary_name=None, tiles=None, progress=None, max_gap_days=15):
    """Write the DOCX for a computed ``report`` (output of ``collect``)."""
    lang = 'en' if lang == 'en' else 'uk'
    t = T[lang]
    progress = progress or (lambda *a, **k: None)
    w = rk.DocxWriter(table_word=t['table_word'], figure_word=t['figure_word'])
    _names_for(w, report['species'])
    facts = dict(report['facts'])
    points = [(r['lon'], r['lat']) for r in _mapped(report)]
    inside = rk.points_inside(boundary, points)
    if inside is not None:
        facts['n_inside'] = inside

    subtitle = [institution_name, t['period'].format(start=_fmt_date(start), end=_fmt_date(end))]
    subtitle.append(t['territory'].format(name=boundary_name) if boundary is not None and boundary_name
                    else ('' if boundary is not None else t['no_boundary']))
    w.title(t['title'], [s for s in subtitle if s])
    w.para(t['generated'].format(date=date.today().strftime('%d.%m.%Y')), italic=True, size=11)

    # 1. Overview
    w.heading(t['h_summary'])
    w.table(t['h_summary'].split('. ', 1)[-1], None,
            [(label, facts[key]) for key, label in t['facts'] if key in facts],
            col_widths_cm=[11, 4])
    total_series = facts['n_series_verified'] + facts['n_series_pending']
    if total_series and facts['n_series_pending'] / total_series >= 0.01:
        w.para(t['pending_note'].format(share=100.0 * facts['n_series_pending'] / total_series))
    if inside is not None and points and inside < len(points):
        w.para(t['outside_note'].format(n=len(points) - inside, total=len(points)))
    w.heading(t['h_rules'], level=2)
    w.bullets([r.format(gap=max_gap_days) for r in t['rules']])
    progress(30)

    extent = rk.map_extent(boundary, points, aspect=MAP_ASPECT)

    # 2. Effort
    w.heading(t['h_effort'])
    if _mapped(report):
        w.figure(effort_map(report, extent, tiles, boundary, t), t['effort_map'])
    progress(40)
    w.table(t['effort_table'], t['effort_cols'], [
        (r['name'], _coord_cell(r, 'lat'), _coord_cell(r, 'lon'), _fmt_date(r['first']), _fmt_date(r['last']),
         r['camera_days'], r['records'], r['n_species'])
        for r in report['locations']
    ], col_widths_cm=[4.2, 1.7, 1.7, 2.0, 2.0, 1.6, 1.6, 1.2], font_size=9)
    months = month_keys(start, end)
    multi = len({y for y, _m in months}) > 1
    w.figure(bar_chart([month_label(k, lang, multi) for k in months],
                       [report['effort_month'].get(k, 0) for k in months],
                       t['camera_days_axis'], horizontal=False, height=2.6), t['effort_month'])

    # 3. Species
    w.heading(t['h_species'])
    species = report['species']
    if not species:
        w.para(t['no_records'])
    else:
        rows, n, groups, reds = [], 0, [], []
        for cat in CATEGORY_ORDER + tuple(sorted({r['category'] for r in species} - set(CATEGORY_ORDER))):
            group = sorted((r for r in species if r['category'] == cat), key=rk.systematic_key)
            if not group:
                continue
            groups.append(len(rows))
            rows.append(('', t['cat'].get(cat, cat), '', '', '', '', ''))
            for r in group:
                n += 1
                if r['redbook']:
                    reds.append(len(rows))
                rows.append((n, species_label(r, lang), r['latin'],
                             REDBOOK_LABELS[lang].get(r['redbook'], '') if r['redbook'] else '',
                             r['records'], r['n_locations'], _fmt_rate(r['rate'], lang)))
        w.table(t['species_table'], t['species_cols'], rows,
                col_widths_cm=[0.9, 4.2, 4.2, 2.2, 1.7, 1.5, 2.0], font_size=10,
                group_rows=groups, red_rows=reds, name_cols=(1, 2))
        top = species[:TOP_CHART_SPECIES]
        w.figure(bar_chart([species_label(r, lang) for r in top], [r['records'] for r in top],
                           t['records_axis']), t['top_chart'])
    progress(50)

    # 4. Red Book
    w.heading(t['h_redbook'])
    red = [r for r in species if r['redbook']]
    if not red:
        w.para(t['redbook_none'])
    else:
        w.table(t['redbook_table'], t['redbook_cols'], [
            (species_label(r, lang), r['latin'], REDBOOK_LABELS[lang].get(r['redbook'], r['redbook']),
             r['records'], r['n_locations'], _fmt_date(r['first']), _fmt_date(r['last']))
            for r in sorted(red, key=rk.systematic_key)
        ], col_widths_cm=[3.6, 3.8, 2.4, 1.7, 1.5, 2.0, 2.0], font_size=10,
            red_rows=range(len(red)), name_cols=(0, 1))

    # 5. Maps per species
    if species:
        mapped = species[:MAX_SPECIES_MAPS] + [r for r in red if r not in species[:MAX_SPECIES_MAPS]]
        w.heading(t['h_maps'])
        w.para(t['maps_intro'].format(n=min(MAX_SPECIES_MAPS, len(species))))
        for i, row in enumerate(mapped):
            w.figure(species_map(report, row, extent, tiles, boundary, t),
                     t['species_map'].format(name=species_label(row, lang), latin=row['latin']))
            progress(50 + 35 * (i + 1) / len(mapped))

        # 6. Season
        w.heading(t['h_season'])
        w.figure(season_chart(report, species[:SEASON_SPECIES], months, lang, t), t['season_chart'])

        # 7. Diel
        diel_rows = [r for r in species if sum(r['diel'])][:DIEL_SPECIES]
        if diel_rows:
            w.heading(t['h_diel'])
            w.figure(diel_chart(diel_rows, lang, t), t['diel_chart'])
    progress(95)
    w.save(path)
    return path
