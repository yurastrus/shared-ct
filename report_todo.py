# SPDX-License-Identifier: AGPL-3.0-only
"""«Що доробити»: the working file that goes with the camera-trap report (Beta).

A separate DOCX, so that the report itself can be sent out: this one names
locations and lists what is missing in the data and what the author has to
explain. It holds no coordinates and nothing about people. Every item comes
from the numbers of the report (``report_ct.collect``); nothing is judged.
"""
from datetime import date

from . import report_ct as R
from . import report_extra as rx
from . import report_kit as rk

FEW_CAMERA_DAYS = 30
MAX_ROWS = 25

TEXTS = {
    'uk': {
        'title': 'Що доробити',
        'about': 'Робочий файл до звіту фотопасток. Не частина звіту: у ньому перелічено, чого бракує в даних і що варто пояснити в тексті.',
        'nothing': 'Нічого не знайдено: дані повні за всіма перевірками.',
        'h_check': 'Перевірити фото',
        'pending': 'Неперевірених серій: {n}. Поки їх не переглянуто, реєстрацій у звіті менше, ніж насправді.',
        'pending_table': 'Неперевірені серії по локаціях', 'pending_cols': ['Локація', 'Серій'],
        'rare': 'Види, на яких тримається мало даних: для кожного не більше двох діб із реєстрацією. Помилка в одній серії змінить висновок, тож перегляньте ці серії ще раз.',
        'rare_table': 'Серії для повторного перегляду', 'rare_cols': ['Вид', 'Локація', 'Дата', '№ серії'],
        'h_journal': 'Доповнити журнал розгортань',
        'unlisted': 'Локації працювали, але запису в журналі за цей період немає: {names}.',
        'no_journal': 'За цей період у журналі немає жодного розгортання з датами. Без нього звіт не може назвати ні втрат, ні їхніх причин.',
        'undated': 'Розгортання без дати початку або кінця: {names}.',
        'losses_table': 'Локації з втраченими камеро-добами', 'losses_cols': ['Локація', 'Причина', 'Діб'],
        'unknown': 'Причину не записано на {n} локаціях: додайте її в журнал, якщо вона відома.',
        'breaks': 'Перерви в роботі без запису в журналі (діб): {names}.',
        'h_places': 'Доповнити дані про локації',
        'centroid': 'Немає точних координат, тому локацій немає на картах і у відстанях: {names}.',
        'biotope': 'Не вказано біотоп: {names}.',
        'outside': 'Локацій поза межами території: {n}. Перевірте координати або межі.',
        'h_effort': 'Зважити на зусилля',
        'few': 'Менше {n} камеро-діб за період: {names}. Відсутність виду на цих точках майже нічого не означає.',
        'short': 'Для цих видів зусилля замале на всіх камерах, тож не пишіть, що їх немає: {names}. У дужках тижні, потрібні одній камері.',
        'h_text': 'Пояснити в тексті',
        'differ': '{name}: {season} {now} {r1} на 100 камеро-діб, у {prev} було {r0} ({verdict}; спільні точки: {matched}). Можливі причини: справжня зміна, інші місця камер, погода, підгодівля, полювання.',
        'new': 'Уперше на фотопастках установи: {names}. Підтвердьте визначення і вкажіть обставини.',
        'alien': 'Чужорідні види: {names}. Опишіть, чи вживають щодо них заходів.',
        'more': ' та ще {n}',
    },
    'en': {
        'title': 'To do',
        'about': 'Working file for the camera-trap report. Not a part of the report: it lists what the data lack and what the text should explain.',
        'nothing': 'Nothing found: the data are complete by every check.',
        'h_check': 'Check photos',
        'pending': 'Unverified series: {n}. Until they are reviewed the report has fewer records than there really are.',
        'pending_table': 'Unverified series per location', 'pending_cols': ['Location', 'Series'],
        'rare': 'Species resting on few data: at most two record days each. One wrong series would change the conclusion, so look at these series again.',
        'rare_table': 'Series to look at again', 'rare_cols': ['Species', 'Location', 'Date', 'Series No.'],
        'h_journal': 'Complete the deployment journal',
        'unlisted': 'Locations that worked but have no journal entry for this period: {names}.',
        'no_journal': 'The journal has no deployment with dates in this period. Without it the report can name neither losses nor their causes.',
        'undated': 'Deployments without a start or end date: {names}.',
        'losses_table': 'Locations with lost camera-days', 'losses_cols': ['Location', 'Cause', 'Days'],
        'unknown': 'The cause is not recorded at {n} locations: add it to the journal if it is known.',
        'breaks': 'Breaks in work without a journal entry (days): {names}.',
        'h_places': 'Complete the data on locations',
        'centroid': 'No precise coordinates, so the locations are not on the maps or in the distances: {names}.',
        'biotope': 'No habitat given: {names}.',
        'outside': 'Locations outside the territory: {n}. Check the coordinates or the boundary.',
        'h_effort': 'Mind the effort',
        'few': 'Fewer than {n} camera-days in the period: {names}. No record of a species at these points means almost nothing.',
        'short': 'For these species the effort was too small at every camera, so do not write that they are absent: {names}. In brackets, the weeks one camera needs.',
        'h_text': 'Explain in the text',
        'differ': '{name}: {season} {now} {r1} per 100 camera-days, against {r0} in {prev} ({verdict}; matched points: {matched}). Possible reasons: a real change, other camera places, weather, feeding, hunting.',
        'new': 'First time on the camera traps of the institution: {names}. Confirm the identification and describe the circumstances.',
        'alien': 'Non-native species: {names}. Describe whether anything is done about them.',
        'more': ' and {n} more',
    },
}


def _join(items, t):
    items = list(items)
    # semicolons: location names have commas in them
    return '; '.join(items[:MAX_ROWS]) + (t['more'].format(n=len(items) - MAX_ROWS) if len(items) > MAX_ROWS else '')


def build_items(report, lang, n_outside=0, new=()):
    """Pure: [(section key, [('text', str) | ('table', caption, header, rows, widths)])], empty sections left out."""
    t, rt = TEXTS[lang], R.T[lang]
    x = report['extra']
    losses = x['losses']
    names = {**losses['names'], **{r['id']: r['name'] for r in report['locations']}}
    by_id = {r['id']: r for r in report['species']}

    def place(lid):
        return names.get(lid) or f'#{lid}'

    check = []
    if x['pending']:
        rows = sorted(((place(lid), n) for lid, n in x['pending'].items()), key=lambda r: (-r[1], r[0]))
        check.append(('text', t['pending'].format(n=sum(n for _l, n in rows))))
        check.append(('table', t['pending_table'], t['pending_cols'], rows[:MAX_ROWS], [12.0, 3.0]))
    rare = sorted((by_id[sid] for sid in x['series_of'] if sid in by_id), key=rk.systematic_key)
    if rare:
        check.append(('text', t['rare']))
        check.append(('table', t['rare_table'], t['rare_cols'], [
            (R.species_label(r, lang), place(lid), R._fmt_date(d), str(oid))
            for r in rare for oid, lid, d in x['series_of'][r['id']]], [4.5, 7.0, 2.6, 2.4]))

    journal = []
    if losses['unlisted'] and not losses['planned']:
        journal.append(('text', t['no_journal']))
    elif losses['unlisted']:
        journal.append(('text', t['unlisted'].format(names=_join(map(place, losses['unlisted']), t))))
    if losses['undated']:
        journal.append(('text', t['undated'].format(names=_join((d['name'] or d['location'] for d in losses['undated']), t))))
    if losses['by_location']:
        rows = [(place(lid), rt['causes'][cause], n) for lid, causes in losses['by_location'].items()
                for cause, n in causes.items()]
        rows.sort(key=lambda r: (-r[2], r[0]))
        journal.append(('table', t['losses_table'], t['losses_cols'], rows[:MAX_ROWS], [8.0, 5.5, 2.0]))
    unknown = sum(1 for causes in losses['by_location'].values() if 'unknown' in causes)
    if unknown:
        journal.append(('text', t['unknown'].format(n=unknown)))
    if losses['breaks']:
        rows = sorted(losses['breaks'].items(), key=lambda r: -r[1])
        journal.append(('text', t['breaks'].format(names=_join((f'{place(lid)} ({n})' for lid, n in rows), t))))

    places = []
    vague = [r['name'] for r in report['locations'] if not r['precise']]
    if vague:
        places.append(('text', t['centroid'].format(names=_join(vague, t))))
    if x['no_biotope']:
        places.append(('text', t['biotope'].format(names=_join(map(place, x['no_biotope']), t))))
    if n_outside:
        places.append(('text', t['outside'].format(n=n_outside)))

    effort = []
    few = [f"{r['name']} ({r['camera_days']})" for r in report['locations'] if r['camera_days'] < FEW_CAMERA_DAYS]
    if few:
        effort.append(('text', t['few'].format(n=FEW_CAMERA_DAYS, names=_join(few, t))))
    short = [f"{R.species_label(r, lang)} ({r['weeks']})" for r in
             sorted(report.get('not_found') or (), key=rk.systematic_key) if r['p'] is not None and not r['enough']]
    if short:
        effort.append(('text', t['short'].format(names=_join(short, t))))

    words = []
    same = {rt['verdict'][k] for k in ('higher', 'lower')}
    for sid, verdicts in (report.get('verdicts') or {}).items():
        for v in verdicts:
            if sid in by_id and (v['verdict'] in same or v['matched'] in same):
                words.append(('text', t['differ'].format(
                    name=R.species_label(by_id[sid], lang), season=v['season'], now=v['now'], prev=v['prev'],
                    r0=R._fmt_rate(v['r0'], lang), r1=R._fmt_rate(v['r1'], lang), verdict=v['verdict'],
                    matched=v['matched'])))
    fresh = [by_id[s] for s in new if s in by_id]
    if fresh:
        words.append(('text', t['new'].format(names=R._name_list(sorted(fresh, key=rk.systematic_key), lang))))
    alien = [r for r in report['species'] if rx.is_non_native(r['latin'])]
    if alien:
        words.append(('text', t['alien'].format(names=R._name_list(sorted(alien, key=rk.systematic_key), lang))))
    return [(key, items) for key, items in (('h_check', check), ('h_journal', journal), ('h_places', places),
                                            ('h_effort', effort), ('h_text', words)) if items]


def write_docx(report, path, *, lang, institution_name, start, end, boundary=None, comparison=None):
    """Write the file. Call after ``report_ct.write_docx``, which leaves the year verdicts in ``report``."""
    lang = 'en' if lang == 'en' else 'uk'
    t, rt = TEXTS[lang], R.T[lang]
    points = [(r['lon'], r['lat']) for r in R._mapped(report)]
    inside = rk.points_inside(boundary, points)
    w = rk.DocxWriter(table_word=rt['table_word'], figure_word=rt['figure_word'], ref_prefix='ct_todo_')
    R._names_for(w, report['species'])
    w.title(t['title'], [institution_name, rt['period'].format(start=R._fmt_date(start), end=R._fmt_date(end)),
                         date.today().strftime('%d.%m.%Y')])
    w.para(t['about'], italic=True, size=11)
    sections = build_items(report, lang, n_outside=len(points) - inside if inside is not None else 0,
                           new=(comparison or {}).get('new') or ())
    if not sections:
        w.para(t['nothing'])
    for key, items in sections:
        w.heading(t[key])
        for item in items:
            if item[0] == 'text':
                w.para(item[1])
            else:
                _kind, caption, header, rows, widths = item
                w.table(caption, header, rows, col_widths_cm=widths, font_size=10)
    w.save(path)
    return path
