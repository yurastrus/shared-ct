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
* unverified series are counted and reported, never silently dropped;
* people, vehicles, dogs and livestock are reported apart from the species, as
  totals only: never images, never location names.

Layout: a title page of its own, then one Heading 1 with every section below
it, so that the file merges with the PAM report or a Chronicle volume in Word
(``REPORT_FORMAT.md``). The comparison with past years is ``report_compare.py``.

The report states data; interpretation is the author's job. Generic parts
(boundaries, maps, DOCX, jobs) are in ``report_kit.py``.
"""
from collections import Counter, defaultdict
from datetime import date, datetime

from sqlalchemy import text

from . import gap_analysis as ga
from . import report_compare as rc
from . import report_extra as rx
from . import report_kit as rk
from .consensus import consensus_ctes

MAX_SPECIES_MAPS = 12      # most recorded species with their own map (plus every Red Book one)
TOP_CHART_SPECIES = 15
SEASON_SPECIES = 6
DIEL_SPECIES = 6
INDEX_SPECIES = 8          # panels of the multi-year chart
COMMON_SPECIES = 10        # rows of the year-against-year table (plus Red Book ones)
COMMON_MIN_LOCATIONS = 3   # in at least one of the years

# Service categories and domestic animals (species ids of ct_db), by group.
PRESENCE_GROUPS = (
    ('people', (-5,)),
    ('vehicles', (-3, -4, -26, -31)),      # car, motorbike, quad bike, heavy machinery
    ('dogs', (8,)),
    ('cats', (39,)),
    ('livestock', (-7, -10, -11, -19)),    # horse, cow, sheep, goat
)
PRESENCE_COLORS = {'people': '#c62828', 'vehicles': '#37474f', 'dogs': '#ef6c00', 'cats': '#6a1b9a',
                   'livestock': '#2e7d32'}
MAP_WIDTH_IN = 6.7
MAP_ASPECT = 1.3           # width / height of every map in the report
SPECIES_MAP_WIDTH_CM = 13.5   # two maps with captions fit on a page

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
# is filled from data anyway. ``[[key]]`` becomes a cross-reference (report_kit).
T = {
    'uk': {
        'title': 'Звіт фотопасткового моніторингу',
        'h_main': 'Фотопастковий моніторинг',
        'period': 'Період: {start} – {end}',
        'mode_multi': 'Режим: порівняння з минулими роками (дані з {year} року)',
        'mode_single': 'Режим: лише звітний період, без порівняння з минулими роками',
        'mode_unavailable': 'Режим: лише звітний період (даних за минулі роки для порівняння немає)',
        'generated': 'Згенеровано {date} на платформі biomon. Чернетка: числа обчислено автоматично, тлумачення додає автор.',
        'territory': 'Територія: {name}',
        'no_boundary': 'Межі території не задано; карти центровано за локаціями.',
        'h_summary': 'Основні факти',
        'summary_table': 'Основні показники за звітний період',
        'h_rules': 'Як рахувалися дані',
        'rules': [
            'Реєстрація: один вид на одній локації за одну календарну добу. Кілька серій однієї тварини за день дають одну реєстрацію.',
            'Враховано лише перевірені серії (статус «завершено» або «архів»). Вид серії визначено консенсусом верифікаторів: головний вид і кожен вид, який назвали більше половини людей.',
            'Камеро-доба: день, коли камера працювала, за правилом календаря покриття (розгортання і дні з серіями, прогалини до {gap} діб заповнено). Дні лише з неперевіреними серіями не рахуються.',
            'Частота: реєстрації на 100 камеро-діб, сумарно по всіх локаціях. Порівнювати її між видами можна лише обережно, бо імовірність виявлення різна.',
            'Частка локацій: відсоток локацій із видом серед усіх локацій, де в періоді працювала камера.',
            'Відстань між сусідніми локаціями: від кожної локації з видом до найближчої іншої локації з цим видом (найменша, середня і найбільша). Найбільша відстань: між двома найвіддаленішими локаціями з видом. Відстані залежать від розташування камер, тому поруч наведено такі самі відстані для всієї мережі. Це відстані між камерами, а не між тваринами.',
            'Свійські тварини, люди, транспорт і неточні визначення (наприклад «птах», «куницеві») у таблиці видів не входять.',
        ],
        'rule_shifted': 'Координати локацій зсунуто на 100 м для захисту камер; відстані обчислено за зсунутими точками.',
        'rule_centroid': 'Локацій без точних координат: {n}. Вони входять у всі підсумки, але не в карти й відстані.',
        'facts': [
            ('n_locations', 'Локацій із зусиллям у періоді'),
            ('n_inside', 'З них у межах території'),
            ('camera_days', 'Камеро-діб'),
            ('spacing', 'Відстань між сусідніми камерами, км (мін / сер / макс)'),
            ('span', 'Найбільша відстань між камерами, км'),
            ('n_series_verified', 'Перевірених серій'),
            ('n_series_pending', 'Неперевірених серій (не враховано)'),
            ('n_records', 'Реєстрацій диких тварин'),
            ('n_species', 'Видів'),
            ('n_mammals', 'з них ссавців'),
            ('n_birds', 'з них птахів'),
            ('n_redbook', 'Видів Червоної книги України (2021)'),
            ('n_nonnative', 'Чужорідних видів'),
        ],
        'pending_note': 'Неперевірені серії становлять {share:.0f}% усіх серій періоду: поки їх не переглянуто, кількість реєстрацій занижена.',
        'main_species': 'Види з перевіреними реєстраціями перелічено в табл. [[tab_species]]. Найчастіше траплялися: {names}.',
        'main_redbook': 'Види Червоної книги України ({n}): {names} (табл. [[tab_redbook]]).',
        'main_compare': 'Порівняння з минулими роками подано в табл. [[tab_years]] і наступних.',
        'main_new': 'Уперше за час спостережень фотопастками зареєстровано: {names}.',
        'h_effort': 'Зусилля і якість даних',
        'effort_intro': 'Розташування камер показано на рис. [[fig_effort]], роботу кожної локації в табл. [[tab_effort]], розподіл зусилля за місяцями на рис. [[fig_months]].',
        'effort_intro_nomap': 'Роботу кожної локації показано в табл. [[tab_effort]], розподіл зусилля за місяцями на рис. [[fig_months]].',
        'effort_map': 'Локації фотопасток. Розмір кружка пропорційний кількості камеро-діб.',
        'effort_table': 'Зусилля і реєстрації по локаціях',
        'effort_cols': ['Локація', 'Широта', 'Довгота', 'Перша доба', 'Остання доба', 'Камеро-діб', 'Реєстрацій', 'Видів'],
        'effort_month': 'Камеро-доби по місяцях',
        'camera_days_axis': 'Камеро-діб',
        'h_species': 'Видовий склад',
        'species_table': 'Види, зареєстровані фотопастками',
        'lead_cols': ['Вид', 'Латинська назва', 'ЧКУ', 'Локацій', 'Частка локацій, %', 'Між сусідніми локаціями, км: мін / сер / макс', 'Найбільша відстань, км'],
        'rate_cols': ['Реєстра-цій', 'На 100 камеро-діб'],
        'network_row': 'Усі камери (мережа)',
        'undefined': 'не визначається',
        'cat': {'mammals': 'Ссавці', 'birds': 'Птахи', 'other': 'Інші'},
        'top_chart': 'Найчастіше зареєстровані види',
        'records_axis': 'Реєстрацій',
        'no_records': 'За обраний період перевірених реєстрацій немає.',
        'h_redbook': 'Рідкісні види (Червона книга України)',
        'redbook_none': 'Видів Червоної книги України серед реєстрацій немає.',
        'redbook_table': 'Види Червоної книги України (наказ Мінприроди №29 від 19.01.2021)',
        'redbook_cols': ['Реєстра-цій', 'Перша', 'Остання'],
        'found': '{name} ({latin}): {n} з {total} локацій ({share}%).',
        'found_dist': ' Відстань між сусідніми локаціями з видом: найменша {min} км, середня {mean} км, найбільша {max} км; між найвіддаленішими локаціями {span} км.',
        'found_one': ' Відстань між локаціями не визначається.',
        'found_net': 'Для порівняння, відстань між сусідніми камерами всієї мережі: найменша {min} км, середня {mean} км, найбільша {max} км; між найвіддаленішими камерами {span} км.',
        'h_maps': 'Поширення',
        'maps_intro': 'Карти подано для всіх видів Червоної книги, чужорідних видів і {n} інших найчастіше зареєстрованих видів. Зафарбований кружок: вид зареєстровано (розмір відповідає кількості реєстрацій). Порожній кружок: камера працювала, але вид не зареєстровано. Відсутність реєстрації не доводить відсутності виду.',
        'species_map': '{name} ({latin}): реєстрації по локаціях',
        'legend_with': 'вид зареєстровано',
        'legend_without': 'камера була, вид не зареєстровано',
        'biotope_table': 'Локації, зусилля і види за біотопами',
        'biotope_cols': ['Біотоп', 'Локацій', 'Камеро-діб', 'Видів', 'Реєстра-цій', 'На 100 камеро-діб', 'Види Червоної книги'],
        'biotope_note': 'Локація може належати до кількох біотопів, тому суми за рядками перевищують загальні числа.',
        'h_activity': 'Сезонна і добова активність',
        'activity_intro': 'Графіки стосуються лише звітного періоду.',
        'season_chart': 'Реєстрації на 100 камеро-діб по місяцях',
        'rate_axis': 'На 100 камеро-діб',
        'diel_chart': 'Розподіл перевірених серій за годиною доби (час камери)',
        'series_axis': 'Серій',
        'hour_axis': 'Година',
        'h_compare': 'Порівняння з минулими роками',
        'cmp_intro': [
            'Кожен рік узято в тому самому календарному вікні. Літні й зимові обліки не змішано, бо в них різне розташування камер; зимовий сезон, що переходить через Новий рік, вважається одним сезоном (наприклад 2025/26). Рік без моніторингу позначено рискою, а не нулем.',
            'Камери між роками часто переставляють, тому різниця може показувати зміну місць, а не зміну у тварин. Через це поруч із рядком «усі точки» є рядок «спільні точки»: локації, які збігаються між минулим і звітним роком (та сама локація або дві локації не далі {radius} м одна від одної, кожна входить лише в одну пару). У ньому перше число стосується минулого року, а друге звітного на тих самих точках.',
            'Інтервали 95% обчислено бутстрепом: камери вибирали з повторенням {n} разів. Якщо інтервали двох років перекриваються, висновок один: різниця в межах похибки.',
        ],
        'season_cold': 'Зимовий сезон',
        'season_warm': 'Літній сезон',
        'cmp_window': 'Вікно порівняння: {start} – {end} і ті самі дати в попередні роки.',
        'cmp_window_full': 'Зимовий сезон узято цілим, тому числа звітного року тут можуть відрізнятися від решти звіту.',
        'cmp_no_past': 'Даних за минулі роки в цьому сезоні немає, тож порівнювати немає з чим.',
        'cmp_no_now': 'У звітному році в цьому сезоні перевірених даних немає, тож порівнювати немає з чим.',
        'years_table': 'Зусилля по роках. {season}',
        'years_cols': ['Рік', 'Локацій', 'Камеро-діб', 'Місяців з даними', 'Діб лише з неперевіреними серіями', 'Видів', 'Між сусідніми камерами, км: мін / сер / макс', 'Спільних точок зі звітним роком'],
        'low_note': '* рік із малим зусиллям: менше половини медіани камеро-діб порівнюваних років або менше {n} камер. Числа цих років ненадійні.',
        'cmp_loc_table': 'Локації з видом по роках (у дужках частка локацій, %). {season}',
        'cmp_rate_table': 'Реєстрації на 100 камеро-діб по роках. {season}',
        'cmp_dist_table': 'Відстані між локаціями з видом по роках, км. {season}',
        'cmp_dist_note': 'У клітинці: між сусідніми локаціями мін / сер / макс, нижче найбільша відстань між двома локаціями. Види, які хоча б в одному з років знайдено щонайменше на двох локаціях.',
        'zero_note': 'Нуль: камери працювали, але вид не зареєстровано.',
        'cmp_cols': ['Вид', 'Точки'],
        'all_points': 'усі',
        'matched_points': 'спільні',
        'matched_note': 'Рядок «спільні»: минулий рік → звітний рік на тих самих точках. Його подано для видів, які хоча б в одному з років траплялися щонайменше на {n} локаціях, якщо спільні точки є.',
        'of': 'з',
        'index_chart': 'Реєстрації на 100 камеро-діб із 95% інтервалом. Порожній кружок: рік із малим зусиллям. {season}',
        'verdict_table': 'Звітний рік ({now}) проти {prev} для поширених видів. {season}',
        'verdict_cols': ['Вид', '{prev}: частота (95% інтервал)', '{now}: частота (95% інтервал)', 'Усі точки', 'Спільні точки ({n})'],
        'verdict': {'within': 'різниця в межах похибки', 'higher': 'вища, інтервали не перекриваються',
                    'lower': 'нижча, інтервали не перекриваються', 'not_before': 'раніше не зареєстровано',
                    'not_now': 'у звітному році не зареєстровано', 'few': 'замало камер для інтервалу', 'none': '–'},
        'verdict_note': 'Якщо за всіма точками різниця є, а на спільних точках її немає, найімовірніша причина в тому, що камери стояли в інших місцях.',
        'h_new': 'Нові й не зареєстровані цього разу види',
        'new_species': 'Зареєстровано вперше від початку даних ({since}): {names}.',
        'new_none': 'Видів, яких не було в даних від {since}, у звітному періоді немає.',
        'new_caution': '«Уперше» означає вперше на фотопастках платформи, а не вперше для території. Що більше камеро-діб, то більше видів виявляють.',
        'missing_table': 'Види попередніх років, не зареєстровані у звітному періоді',
        'missing_cols': ['Вид', 'Латинська назва', 'ЧКУ', 'Реєстрацій раніше', 'Локацій раніше', 'Остання реєстрація'],
        'missing_note': 'Відсутність реєстрації не доводить, що вид зник: перевірте зусилля і кількість реєстрацій у минулі роки.',
        'missing_none': 'Усі види попередніх років зареєстровано і у звітному періоді.',
        'h_presence': 'Люди, транспорт, собаки і худоба',
        'presence_intro': 'Лише зведені числа за перевіреними серіями, без зображень людей і без назв локацій. Серед людей є й працівники, які обслуговують камери. Розподіл у часі показано на рис. [[fig_presence]].',
        'presence_none': 'Людей, транспорту, собак і худоби серед перевірених серій періоду немає.',
        'presence_table': 'Люди, транспорт і свійські тварини на фотопастках',
        'presence_cols': ['Група', 'Локацій', 'Частка локацій, %', 'Камеро-діб із фіксацією', 'Частка камеро-діб, %', 'Серій'],
        'presence_groups': {'people': 'Люди', 'vehicles': 'Транспорт', 'dogs': 'Собаки', 'cats': 'Коти', 'livestock': 'Худоба і коні'},
        'presence_weekend': 'Людей зафіксовано у {weekend}% камеро-діб вихідних і у {weekday}% камеро-діб буднів.',
        'presence_chart': 'Люди, транспорт, собаки і худоба: частка камеро-діб за місяцями і днями тижня, серії за годиною доби',
        'share_axis': '% камеро-діб',
        'weekdays': ['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'нд'],
        'outside_note': '{n} з {total} локацій лежать поза межами території.',
        'units': ('м', 'км'),
        'table_word': 'Таблиця',
        'figure_word': 'Рис.',
    },
    'en': {
        'title': 'Camera-trap monitoring report',
        'h_main': 'Camera-trap monitoring',
        'period': 'Period: {start} – {end}',
        'mode_multi': 'Mode: comparison with past years (data from {year})',
        'mode_single': 'Mode: report period only, no comparison with past years',
        'mode_unavailable': 'Mode: report period only (no data of past years to compare with)',
        'generated': 'Generated {date} on the biomon platform. Draft: numbers are computed automatically; interpretation is the author\'s.',
        'territory': 'Territory: {name}',
        'no_boundary': 'No territory boundary given; maps are centred on the locations.',
        'h_summary': 'Main facts',
        'summary_table': 'Key figures of the report period',
        'h_rules': 'How the data were counted',
        'rules': [
            'Record: one species at one location on one calendar day. Several series of the same animal on a day make one record.',
            'Only verified series (status completed or archived) are counted. The species of a series follow the verifiers\' consensus: the top species and every species named by more than half of the people.',
            'Camera-day: a day the camera was running, by the coverage-calendar rule (deployments and days with series, gaps up to {gap} days filled). Days with only unverified series do not count.',
            'Rate: records per 100 camera-days, summed over all locations. Compare it between species with care: detectability differs.',
            'Share of locations: locations with the species among all locations where a camera ran in the period.',
            'Distance between neighbouring locations: from each location with the species to the nearest other location with it (minimum, mean and maximum). Largest distance: between the two locations farthest apart. Distances depend on where the cameras stand, so the same distances are given for the whole network. They are distances between cameras, not between animals.',
            'Domestic animals, people, vehicles and coarse labels (e.g. "bird", "mustelid") are not in the species table.',
        ],
        'rule_shifted': 'Coordinates are shifted by 100 m to protect the cameras; distances are computed from the shifted points.',
        'rule_centroid': 'Locations without precise coordinates: {n}. They count in all totals but not in maps and distances.',
        'facts': [
            ('n_locations', 'Locations with effort in the period'),
            ('n_inside', 'of them inside the territory'),
            ('camera_days', 'Camera-days'),
            ('spacing', 'Distance between neighbouring cameras, km (min / mean / max)'),
            ('span', 'Largest distance between cameras, km'),
            ('n_series_verified', 'Verified series'),
            ('n_series_pending', 'Unverified series (not counted)'),
            ('n_records', 'Records of wild animals'),
            ('n_species', 'Species'),
            ('n_mammals', 'of them mammals'),
            ('n_birds', 'of them birds'),
            ('n_redbook', 'Red Data Book of Ukraine (2021) species'),
            ('n_nonnative', 'Non-native species'),
        ],
        'pending_note': 'Unverified series are {share:.0f}% of all series of the period: until they are reviewed, record counts are too low.',
        'main_species': 'Species with verified records are listed in Table [[tab_species]]. Most often recorded: {names}.',
        'main_redbook': 'Red Data Book of Ukraine species ({n}): {names} (Table [[tab_redbook]]).',
        'main_compare': 'The comparison with past years starts at Table [[tab_years]].',
        'main_new': 'Recorded by camera traps for the first time: {names}.',
        'h_effort': 'Effort and data quality',
        'effort_intro': 'Camera positions are shown in Fig. [[fig_effort]], the work of each location in Table [[tab_effort]], effort by month in Fig. [[fig_months]].',
        'effort_intro_nomap': 'The work of each location is shown in Table [[tab_effort]], effort by month in Fig. [[fig_months]].',
        'effort_map': 'Camera-trap locations. Circle size is proportional to camera-days.',
        'effort_table': 'Effort and records per location',
        'effort_cols': ['Location', 'Latitude', 'Longitude', 'First day', 'Last day', 'Camera-days', 'Records', 'Species'],
        'effort_month': 'Camera-days per month',
        'camera_days_axis': 'Camera-days',
        'h_species': 'Species list',
        'species_table': 'Species recorded by camera traps',
        'lead_cols': ['Species', 'Scientific name', 'RDBU', 'Locations', 'Share of locations, %', 'Between neighbouring locations, km: min / mean / max', 'Largest distance, km'],
        'rate_cols': ['Records', 'Per 100 camera-days'],
        'network_row': 'All cameras (network)',
        'undefined': 'not defined',
        'cat': {'mammals': 'Mammals', 'birds': 'Birds', 'other': 'Other'},
        'top_chart': 'Most recorded species',
        'records_axis': 'Records',
        'no_records': 'No verified records in the selected period.',
        'h_redbook': 'Rare species (Red Data Book of Ukraine)',
        'redbook_none': 'No Red Data Book of Ukraine species among the records.',
        'redbook_table': 'Red Data Book of Ukraine species (Ministry order No. 29 of 19.01.2021)',
        'redbook_cols': ['Records', 'First', 'Last'],
        'found': '{name} ({latin}): {n} of {total} locations ({share}%).',
        'found_dist': ' Distance between neighbouring locations with the species: minimum {min} km, mean {mean} km, maximum {max} km; between the farthest locations {span} km.',
        'found_one': ' Distance between locations is not defined.',
        'found_net': 'For reference, the distance between neighbouring cameras of the whole network: minimum {min} km, mean {mean} km, maximum {max} km; between the farthest cameras {span} km.',
        'h_maps': 'Distribution',
        'maps_intro': 'Maps are given for every Red Data Book species, every non-native species and the {n} most recorded of the others. Filled circle: species recorded (size follows the number of records). Hollow circle: a camera ran there but the species was not recorded. No record does not prove absence.',
        'species_map': '{name} ({latin}): records per location',
        'legend_with': 'species recorded',
        'legend_without': 'camera there, species not recorded',
        'biotope_table': 'Locations, effort and species by habitat',
        'biotope_cols': ['Habitat', 'Locations', 'Camera-days', 'Species', 'Records', 'Per 100 camera-days', 'Red Data Book species'],
        'biotope_note': 'A location may belong to several habitats, so the rows add up to more than the totals.',
        'h_activity': 'Seasonal and diel activity',
        'activity_intro': 'The charts cover the report period only.',
        'season_chart': 'Records per 100 camera-days by month',
        'rate_axis': 'Per 100 camera-days',
        'diel_chart': 'Verified series by hour of day (camera clock)',
        'series_axis': 'Series',
        'hour_axis': 'Hour',
        'h_compare': 'Comparison with past years',
        'cmp_intro': [
            'Every year is read in the same calendar window. Summer and winter surveys are not mixed, because their cameras are placed differently; a winter season crossing New Year is one season (e.g. 2025/26). A year without monitoring is a dash, not a zero.',
            'Cameras are often moved between years, so a difference may show moved cameras rather than a change in animals. Next to the row "all" there is therefore a row "matched": locations that coincide between the past and the report year (the same location, or two locations at most {radius} m apart, each used in one pair only). In it the first number is the past year and the second the report year at the same points.',
            'The 95% intervals come from a bootstrap: cameras were resampled {n} times. If the intervals of two years overlap, the only conclusion is that the difference is within the error.',
        ],
        'season_cold': 'Winter season',
        'season_warm': 'Summer season',
        'cmp_window': 'Comparison window: {start} – {end} and the same dates in earlier years.',
        'cmp_window_full': 'The winter season is taken whole, so the report-year numbers here may differ from the rest of the report.',
        'cmp_no_past': 'There are no data of past years in this season, so there is nothing to compare with.',
        'cmp_no_now': 'There are no verified data of the report year in this season, so there is nothing to compare.',
        'years_table': 'Effort by year. {season}',
        'years_cols': ['Year', 'Locations', 'Camera-days', 'Months with data', 'Days with only unverified series', 'Species', 'Between neighbouring cameras, km: min / mean / max', 'Points matched with the report year'],
        'low_note': '* low-effort year: under half the median camera-days of the compared years, or fewer than {n} cameras. Its numbers are unreliable.',
        'cmp_loc_table': 'Locations with the species by year (share of locations in brackets, %). {season}',
        'cmp_rate_table': 'Records per 100 camera-days by year. {season}',
        'cmp_dist_table': 'Distances between locations with the species by year, km. {season}',
        'cmp_dist_note': 'In a cell: between neighbouring locations min / mean / max, below it the largest distance between two locations. Species found at two or more locations in at least one of the years.',
        'zero_note': 'Zero: cameras ran but the species was not recorded.',
        'cmp_cols': ['Species', 'Points'],
        'all_points': 'all',
        'matched_points': 'matched',
        'matched_note': 'Row "matched": past year → report year at the same points. It is given for species recorded at {n} or more locations in at least one of the years, if there are matched points.',
        'of': 'of',
        'index_chart': 'Records per 100 camera-days with a 95% interval. Hollow circle: low-effort year. {season}',
        'verdict_table': 'Report year ({now}) against {prev} for common species. {season}',
        'verdict_cols': ['Species', '{prev}: rate (95% interval)', '{now}: rate (95% interval)', 'All points', 'Matched points ({n})'],
        'verdict': {'within': 'difference within the error', 'higher': 'higher, intervals do not overlap',
                    'lower': 'lower, intervals do not overlap', 'not_before': 'not recorded before',
                    'not_now': 'not recorded in the report year', 'few': 'too few cameras for an interval', 'none': '–'},
        'verdict_note': 'If all points show a difference and the matched points do not, the likeliest reason is that the cameras stood elsewhere.',
        'h_new': 'New species and species not recorded this time',
        'new_species': 'Recorded for the first time since the data begin ({since}): {names}.',
        'new_none': 'The report period has no species missing from the data since {since}.',
        'new_caution': '"First time" means first on the camera traps of the platform, not first for the territory. More camera-days find more species.',
        'missing_table': 'Species of earlier years not recorded in the report period',
        'missing_cols': ['Species', 'Scientific name', 'RDBU', 'Earlier records', 'Earlier locations', 'Last record'],
        'missing_note': 'No record does not prove that the species is gone: check the effort and the number of earlier records.',
        'missing_none': 'Every species of earlier years was recorded in the report period too.',
        'h_presence': 'People, vehicles, dogs and livestock',
        'presence_intro': 'Aggregated numbers from verified series only, without images of people and without location names. People include staff servicing the cameras. Fig. [[fig_presence]] shows the distribution in time.',
        'presence_none': 'There are no people, vehicles, dogs or livestock among the verified series of the period.',
        'presence_table': 'People, vehicles and domestic animals on camera traps',
        'presence_cols': ['Group', 'Locations', 'Share of locations, %', 'Camera-days with the group', 'Share of camera-days, %', 'Series'],
        'presence_groups': {'people': 'People', 'vehicles': 'Vehicles', 'dogs': 'Dogs', 'cats': 'Cats', 'livestock': 'Livestock and horses'},
        'presence_weekend': 'People were recorded on {weekend}% of weekend camera-days and {weekday}% of weekday camera-days.',
        'presence_chart': 'People, vehicles, dogs and livestock: share of camera-days by month and weekday, series by hour of day',
        'share_axis': '% of camera-days',
        'weekdays': ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'],
        'outside_note': '{n} of {total} locations lie outside the territory.',
        'units': ('m', 'km'),
        'table_word': 'Table',
        'figure_word': 'Fig.',
    },
}


for _lang, _texts in rx.TEXTS.items():
    T[_lang].update(_texts)


# ─── Data ─────────────────────────────────────────────────────────────────────

def _inst_condition(institution_id):
    return ("EXISTS (SELECT 1 FROM location_institutions li_r "
            "WHERE li_r.location_id = l.id AND li_r.institution_id = :report_inst)",
            {'report_inst': int(institution_id)})


def species_meta(conn, species_ids):
    """{id: names, class, order, Red Data Book category} for the tables."""
    if not species_ids:
        return {}
    rows = conn.execute(text("""
        SELECT id, category, "class", order_rank, family, redbook2021,
               common_name_ua, common_name_en, scientific_name
        FROM species WHERE id = ANY(:ids)
    """), {'ids': sorted(species_ids)}).fetchall()
    return {sid: {'id': sid, 'category': cat, 'class': cls, 'order': order_rank, 'family': family,
                  'redbook': rb, 'name_uk': uk or sci, 'name_en': en or sci, 'latin': sci}
            for sid, cat, cls, order_rank, family, rb, uk, en, sci in rows}


def collect_comparison(conn, institution_id, start, end, report, *, first_year=None, max_gap_days=15,
                       exclude_species_ids=(), exact=True):
    """Comparison with past years (report_compare.py) plus names of every species in it, or None."""
    cond, params = _inst_condition(institution_id)
    comparison = rc.collect(conn, cond, params, start, end, {r['id'] for r in report['species']},
                            first_year=first_year, exclude_species_ids=exclude_species_ids,
                            max_gap_days=max_gap_days, exact=exact)
    if comparison:
        ids = set(comparison['missing']) | {
            sid for s in comparison['sections'] for win in s['windows'] if win.stats
            for sid in win.stats['records']}
        comparison['names'] = species_meta(conn, ids)
    return comparison


def comparison_years(conn, institution_id, start, end):
    """Past years with data in the comparison windows (empty: nothing to compare with)."""
    cond, params = _inst_condition(institution_id)
    return rc.first_years(conn, cond, params, start, end)


def collect(conn, institution_id, start, end, max_gap_days=15, exclude_species_ids=(), exact=True):
    """Everything the one-period report prints, as plain Python structures.

    ``exact=False``: the reader may not know the camera positions, so points,
    maps and distances use the shifted coordinates (coord_privacy.py).
    """
    cond, params = _inst_condition(institution_id)
    data = ga.fetch_gap_data(conn, cond, params, start_date=start, end_date=end,
                             taxon='all', exclude_species_ids=exclude_species_ids,
                             max_gap_days=max_gap_days)

    species_ids = sorted(data.species)
    meta = species_meta(conn, species_ids)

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

    # Diel activity and people/vehicles/domestic animals: accepted species per
    # verified series, by location, day and start hour.
    presence_ids = [sid for _key, ids in PRESENCE_GROUPS for sid in ids]
    consensus_sql = consensus_ctes(
        """FROM identifications i
            JOIN photos p ON p.id = i.photo_id
            WHERE p.observation_id IN (SELECT id FROM obs)""")
    rows = conn.execute(text(f"""
        WITH obs AS (
            SELECT o.id, o.location_id, DATE(o.series_start_time) AS d,
                   EXTRACT(HOUR FROM o.series_start_time)::int AS h
            FROM observations o
            JOIN locations l ON l.id = o.location_id
            WHERE o.status IN ('completed', 'archived')
              AND l.is_valid IS NOT FALSE AND {cond}
              AND DATE(o.series_start_time) BETWEEN :start AND :end
        ),
        {consensus_sql}
        SELECT rc.species_id, obs.h, obs.location_id, obs.d, COUNT(DISTINCT obs.id)
        FROM obs
        JOIN RankedConsensus rc ON rc.observation_id = obs.id AND rc.accepted
        WHERE rc.species_id = ANY(:ids)
        GROUP BY 1, 2, 3, 4
    """), dict(p, ids=species_ids + presence_ids)).fetchall()
    diel = defaultdict(lambda: [0] * 24)
    presence = []
    for sid, h, lid, d, n in rows:
        if sid in data.species:
            diel[sid][h] += n
        if sid in presence_ids:
            presence.append((sid, lid, d, h, n))

    report = summarize(data, meta, diel, n_verified, n_pending, presence, exact)
    report['extra'] = rx.collect(conn, cond, params, data, start, end)
    return report


def collect_not_found(conn, report, comparison, exclude_species_ids=()):
    """Fill ``report['not_found']`` (report_extra.py); needs the comparison, if there is one."""
    report['not_found'] = rx.collect_not_found(conn, report, comparison, species_meta, exclude_species_ids)


def summarize_presence(rows, data):
    """People, vehicles, dogs, livestock as totals: no location leaves this function.

    ``rows`` are (species_id, location_id, date, hour, series). A day counts once
    per location and group, whatever the number of series.
    """
    effort_month, effort_weekday = Counter(), [0] * 7
    for days in data.effort_days.values():
        for d in days:
            effort_month[(d.year, d.month)] += 1
            effort_weekday[d.weekday()] += 1
    groups = []
    for key, ids in PRESENCE_GROUPS:
        # a verified series is always a camera-day, so the shares stay below 100%
        own = [r for r in rows if r[0] in ids and r[2] in data.effort_days.get(r[1], ())]
        if not own:
            continue
        location_days = {(lid, d) for _s, lid, d, _h, _n in own}
        by_month, by_weekday, by_hour = Counter(), [0] * 7, [0] * 24
        for _lid, d in location_days:
            by_month[(d.year, d.month)] += 1
            by_weekday[d.weekday()] += 1
        for _s, _lid, _d, h, n in own:
            by_hour[h] += n
        groups.append({'key': key, 'n_locations': len({lid for lid, _d in location_days}),
                       'days': len(location_days), 'series': sum(by_hour), 'by_month': dict(by_month),
                       'by_weekday': by_weekday, 'by_hour': by_hour})
    return {'groups': groups, 'n_locations': sum(1 for v in data.effort_days.values() if v),
            'camera_days': sum(effort_weekday), 'effort_month': dict(effort_month),
            'effort_weekday': effort_weekday}


def summarize_biotopes(data, meta):
    """Rows of the habitat table; empty when under half of the working locations have a habitat."""
    working = [lid for lid, days in data.effort_days.items() if days]
    tagged = [lid for lid in working if data.biotopes.get(lid)]
    if not working or len(tagged) * 2 < len(working):
        return []
    of = defaultdict(set)
    for lid in tagged:
        for bid in data.biotopes[lid]:
            of[bid].add(lid)
    out = []
    for bid, lids in of.items():
        camera_days = sum(len(data.effort_days[lid]) for lid in lids)
        records = Counter()
        for lid in lids:
            for sid, days in data.detections.get(lid, {}).items():
                if sid in data.species:
                    records[sid] += len(days)
        name_uk, name_en = data.biotope_names.get(bid, ('', ''))
        out.append({'name_uk': name_uk or name_en, 'name_en': name_en or name_uk, 'n_locations': len(lids),
                    'camera_days': camera_days, 'n_species': len(records), 'records': sum(records.values()),
                    'rate': 100.0 * sum(records.values()) / camera_days if camera_days else None,
                    'redbook': sorted(sid for sid in records if meta.get(sid, {}).get('redbook'))})
    return sorted(out, key=lambda b: (-b['camera_days'], b['name_uk']))


def summarize(data, meta, diel, n_verified, n_pending, presence=(), exact=True):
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
        lat, lon = rc.display_point(info, exact)
        loc_rows.append({
            'id': lid, 'name': info['name'], 'lat': lat, 'lon': lon,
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
            'distances': rc.location_distances(data, locations_of[sid], exact),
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
        # distances between all working cameras: the reference for the species
        'network': rc.location_distances(data, [r['id'] for r in loc_rows], exact),
        'biotopes': summarize_biotopes(data, meta),
        'presence': summarize_presence(presence, data),
        'exact': exact,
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
            'n_nonnative': sum(1 for r in species_rows if rx.is_non_native(r['latin'])),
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
            ax.scatter(xs, ys, s=20, facecolors='white', edgecolors='#424242', linewidths=0.9,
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
    ax.legend(fontsize=7, ncol=3, frameon=False, loc='lower left', bbox_to_anchor=(0, 1.0))
    ax.set_ylim(bottom=0)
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
    if v == 0:
        return '0'
    out = f'{v:.2f}' if v < 10 else f'{v:.1f}'
    return out.replace('.', ',') if lang != 'en' else out


def _names_for(w, species):
    """Latin names in italics, Red Data Book species in red, everywhere in the text."""
    w.set_names(latin=[r['latin'] for r in species],
                red=[n for r in species if r['redbook'] for n in (r['latin'], r['name_uk'], r['name_en'])])


# ─── Document ─────────────────────────────────────────────────────────────────

LEAD_WIDTHS = [2.95, 2.9, 1.75, 1.5, 1.35, 2.3, 1.65]      # the seven columns shared with PAM


def _fmt_km(v, lang):
    """Kilometres with one decimal; '<0,1' instead of a zero."""
    if v < 0.05:
        return '<0.1' if lang == 'en' else '<0,1'
    return _num(f'{v:.1f}', lang)


def _num(s, lang):
    return s if lang == 'en' else s.replace('.', ',')


def _pct(part, whole, lang):
    if not whole:
        return '–'
    v = 100.0 * part / whole
    if 0 < v < 0.05:
        return _num('<0.1', lang)
    return f'{v:.0f}' if v >= 9.95 or v == 0 else _num(f'{v:.1f}', lang)


def _dist_cell(d, lang, undefined):
    return ' / '.join(_fmt_km(d[k], lang) for k in ('min', 'mean', 'max')) if d else undefined


def _span_cell(d, lang):
    return _fmt_km(d['span'], lang) if d else '–'


def _redbook(row, lang):
    return REDBOOK_LABELS[lang].get(row['redbook'], row['redbook']) if row.get('redbook') else ''


def _lead_cells(row, total, lang, t):
    """Shared leading columns of the species tables (same order in the PAM report)."""
    return (species_label(row, lang), row['latin'], _redbook(row, lang), row['n_locations'],
            _pct(row['n_locations'], total, lang), _dist_cell(row['distances'], lang, t['undefined']),
            _span_cell(row['distances'], lang))


def _name_list(rows, lang):
    return ', '.join(f"{species_label(r, lang)} ({r['latin']})" for r in rows)


def write_docx(report, path, *, lang, institution_name, start, end, boundary=None,
               boundary_name=None, tiles=None, progress=None, max_gap_days=15,
               comparison=None, compare_requested=False):
    """Write the DOCX for a computed ``report`` (output of ``collect``).

    ``comparison`` is the output of ``report_compare.collect``; None gives a
    strictly one-period report. ``compare_requested`` only decides how the title
    page explains a missing comparison.
    """
    lang = 'en' if lang == 'en' else 'uk'
    t = T[lang]
    progress = progress or (lambda *a, **k: None)
    w = rk.DocxWriter(table_word=t['table_word'], figure_word=t['figure_word'], ref_prefix='ct_')
    known = {r['id']: r for r in report['species']}
    if comparison:
        known = {**comparison.get('names', {}), **known}
    absent = [r for r in report.get('not_found') or () if r.get('id') not in known]
    _names_for(w, list(known.values()) + absent)
    ctx = {'lang': lang, 't': t, 'known': known, 'boundary': boundary, 'tiles': tiles,
           'start': start, 'end': end, 'progress': progress, 'max_gap_days': max_gap_days,
           'comparison': comparison, 'verdicts': defaultdict(list)}
    points = [(r['lon'], r['lat']) for r in _mapped(report)]
    ctx['points'] = points
    ctx['extent'] = rk.map_extent(boundary, points, aspect=MAP_ASPECT)

    # Title page: on its own page, to be deleted when the report goes into another document.
    if comparison:
        mode = t['mode_multi'].format(year=comparison['since'].year if comparison.get('since') else start.year)
    else:
        mode = t['mode_unavailable' if compare_requested else 'mode_single']
    subtitle = [institution_name, t['period'].format(start=_fmt_date(start), end=_fmt_date(end))]
    if boundary is None:
        subtitle.append(t['no_boundary'])
    elif boundary_name:
        subtitle.append(t['territory'].format(name=boundary_name))
    w.title(t['title'], subtitle + [mode])
    w.para(t['generated'].format(date=date.today().strftime('%d.%m.%Y')), italic=True, size=11)
    w.page_break()

    w.heading(t['h_main'])
    _write_summary(w, report, comparison, ctx)
    _write_effort(w, report, ctx)
    progress(40)
    _write_redbook(w, report, ctx)
    _write_nonnative(w, report, ctx)
    _write_species(w, report, ctx)
    _write_groups(w, report, ctx)
    progress(50)
    if report['species']:
        _write_maps(w, report, ctx)
        _write_activity(w, report, ctx)
    progress(85)
    if comparison:
        _write_comparison(w, report, comparison, ctx)
    progress(93)
    _write_not_found(w, report, ctx)
    _write_essays(w, report, ctx)
    _write_presence(w, report, ctx)
    progress(95)
    w.save(path)
    report['verdicts'] = dict(ctx['verdicts'])          # for the "to do" file
    return path


def _write_summary(w, report, comparison, ctx):
    t, lang = ctx['t'], ctx['lang']
    facts = dict(report['facts'])
    inside = rk.points_inside(ctx['boundary'], ctx['points'])
    if inside is not None:
        facts['n_inside'] = inside
    net = report['network']
    facts['spacing'] = _dist_cell(net, lang, t['undefined'])
    facts['span'] = _span_cell(net, lang)
    w.heading(t['h_summary'], level=2)
    w.table(t['summary_table'], None, [(label, facts[key]) for key, label in t['facts'] if key in facts],
            col_widths_cm=[11, 4.5], key='tab_facts')
    species = report['species']
    if not species:
        w.para(t['no_records'])
    else:
        w.para(t['main_species'].format(names=_name_list(species[:3], lang)))
        red = sorted((r for r in species if r['redbook']), key=rk.systematic_key)
        if red:
            w.para(t['main_redbook'].format(n=len(red), names=_name_list(red, lang)))
    if comparison:
        w.para(t['main_compare'])
        new = [ctx['known'][s] for s in comparison['new'] if s in ctx['known']]
        if new:
            w.para(t['main_new'].format(names=_name_list(sorted(new, key=rk.systematic_key), lang)))
    ctx['inside'] = inside


def _write_effort(w, report, ctx):
    t, lang, points = ctx['t'], ctx['lang'], ctx['points']
    facts, inside = report['facts'], ctx['inside']
    w.heading(t['h_effort'], level=2)
    has_map = bool(points)
    w.para(t['effort_intro' if has_map else 'effort_intro_nomap'])
    total_series = facts['n_series_verified'] + facts['n_series_pending']
    if total_series and facts['n_series_pending'] / total_series >= 0.01:
        w.para(t['pending_note'].format(share=100.0 * facts['n_series_pending'] / total_series))
    if inside is not None and points and inside < len(points):
        w.para(t['outside_note'].format(n=len(points) - inside, total=len(points)))
    if has_map:
        w.figure(effort_map(report, ctx['extent'], ctx['tiles'], ctx['boundary'], t), t['effort_map'],
                 key='fig_effort')
    w.table(t['effort_table'], t['effort_cols'], [
        (r['name'], _coord_cell(r, 'lat'), _coord_cell(r, 'lon'), _fmt_date(r['first']), _fmt_date(r['last']),
         r['camera_days'], r['records'], r['n_species'])
        for r in report['locations']
    ], col_widths_cm=[4.2, 1.7, 1.7, 2.0, 2.0, 1.7, 2.0, 1.2], font_size=9, key='tab_effort')
    months = month_keys(ctx['start'], ctx['end'])
    multi = len({y for y, _m in months}) > 1
    w.figure(bar_chart([month_label(k, lang, multi) for k in months],
                       [report['effort_month'].get(k, 0) for k in months],
                       t['camera_days_axis'], horizontal=False, height=2.6), t['effort_month'], key='fig_months')
    _write_losses(w, report, ctx)
    w.heading(t['h_rules'], level=3)
    rules = [r.format(gap=ctx['max_gap_days']) for r in t['rules']]
    if not report.get('exact', True):
        rules.append(t['rule_shifted'])
    n_vague = sum(1 for r in report['locations'] if not r['precise'])
    if n_vague:
        rules.append(t['rule_centroid'].format(n=n_vague))
    w.bullets(rules)


def _write_redbook(w, report, ctx):
    t, lang = ctx['t'], ctx['lang']
    w.heading(t['h_redbook'], level=2)
    red = sorted((r for r in report['species'] if r['redbook']), key=rk.systematic_key)
    if not red:
        w.para(t['redbook_none'])
        return
    total, net = report['facts']['n_locations'], report['network']

    def km(d):
        return {k: _fmt_km(d[k], lang) for k in ('min', 'mean', 'max', 'span')}
    for r in red:
        line = t['found'].format(name=species_label(r, lang), latin=r['latin'], n=r['n_locations'], total=total,
                                 share=_pct(r['n_locations'], total, lang))
        line += t['found_dist'].format(**km(r['distances'])) if r['distances'] else t['found_one']
        w.para(line)
    if net:
        w.para(t['found_net'].format(**km(net)))
    w.table(t['redbook_table'], t['lead_cols'] + t['redbook_cols'], [
        _lead_cells(r, total, lang, t) + (r['records'], _fmt_date(r['first']), _fmt_date(r['last'])) for r in red
    ], col_widths_cm=[2.25, 2.3, 1.7, 1.3, 1.35, 2.05, 1.65, 1.2, 1.6, 1.6], font_size=9,
        red_rows=range(len(red)), name_cols=(0, 1), key='tab_redbook')


def _write_species(w, report, ctx):
    t, lang, species = ctx['t'], ctx['lang'], report['species']
    w.heading(t['h_species'], level=2)
    if not species:
        w.para(t['no_records'])
        return
    total, net, facts = report['facts']['n_locations'], report['network'], report['facts']
    rows, groups, reds = [], [], []
    for cat in CATEGORY_ORDER + tuple(sorted({r['category'] for r in species} - set(CATEGORY_ORDER))):
        group = sorted((r for r in species if r['category'] == cat), key=rk.systematic_key)
        if not group:
            continue
        groups.append(len(rows))
        rows.append((t['cat'].get(cat, cat),) + ('',) * 8)
        for r in group:
            if r['redbook']:
                reds.append(len(rows))
            rows.append(_lead_cells(r, total, lang, t) + (r['records'], _fmt_rate(r['rate'], lang)))
    rows.append((t['network_row'], '', '', total, 100 if total else '–', _dist_cell(net, lang, t['undefined']),
                 _span_cell(net, lang), facts['n_records'],
                 _fmt_rate(100.0 * facts['n_records'] / facts['camera_days'] if facts['camera_days'] else None, lang)))
    w.table(t['species_table'], t['lead_cols'] + t['rate_cols'], rows, col_widths_cm=LEAD_WIDTHS + [1.2, 1.4],
            font_size=9, group_rows=groups, red_rows=reds, name_cols=(0, 1), key='tab_species')
    top = species[:TOP_CHART_SPECIES]
    w.figure(bar_chart([species_label(r, lang) for r in top], [r['records'] for r in top],
                       t['records_axis']), t['top_chart'], key='fig_top')


def _write_maps(w, report, ctx):
    t, lang, species = ctx['t'], ctx['lang'], report['species']
    red = sorted((r for r in species if r['redbook']), key=rk.systematic_key)
    alien = sorted((r for r in species if not r['redbook'] and rx.is_non_native(r['latin'])), key=rk.systematic_key)
    common = [r for r in species if not r['redbook'] and r not in alien][:MAX_SPECIES_MAPS]
    w.heading(t['h_maps'], level=2)
    if ctx['points']:
        w.para(t['maps_intro'].format(n=len(common)))
        for i, row in enumerate(red + alien + common):
            w.figure(species_map(report, row, ctx['extent'], ctx['tiles'], ctx['boundary'], t),
                     t['species_map'].format(name=species_label(row, lang), latin=row['latin']),
                     width_cm=SPECIES_MAP_WIDTH_CM, key=f"fig_map_{row['id']}")
            ctx['progress'](50 + 30 * (i + 1) / len(red + alien + common))
    if report['biotopes']:
        w.table(t['biotope_table'], t['biotope_cols'], [
            (b['name_en' if lang == 'en' else 'name_uk'], b['n_locations'], b['camera_days'], b['n_species'],
             b['records'], _fmt_rate(b['rate'], lang),
             ', '.join(species_label(ctx['known'][s], lang) for s in b['redbook']))
            for b in report['biotopes']
        ], col_widths_cm=[3.6, 1.7, 1.9, 1.4, 1.5, 1.9, 5.0], font_size=9, note=t['biotope_note'],
            key='tab_biotopes')


def _write_activity(w, report, ctx):
    t, lang, species = ctx['t'], ctx['lang'], report['species']
    w.heading(t['h_activity'], level=2)
    w.para(t['activity_intro'])
    w.figure(season_chart(report, species[:SEASON_SPECIES], month_keys(ctx['start'], ctx['end']), lang, t),
             t['season_chart'], key='fig_season')
    diel_rows = [r for r in species if sum(r['diel'])][:DIEL_SPECIES]
    if diel_rows:
        w.figure(diel_chart(diel_rows, lang, t), t['diel_chart'], key='fig_diel')


# ─── Second stage (calculations in report_extra.py) ───────────────────────────

def _write_nonnative(w, report, ctx):
    t, lang = ctx['t'], ctx['lang']
    w.heading(t['h_nonnative'], level=2)
    rows = sorted((r for r in report['species'] if rx.is_non_native(r['latin'])), key=rk.systematic_key)
    if not rows:
        w.para(t['nonnative_none'])
        w.para(t['nonnative_note'])
        return
    total = report['facts']['n_locations']
    w.table(t['nonnative_table'], t['lead_cols'] + t['redbook_cols'], [
        _lead_cells(r, total, lang, t) + (r['records'], _fmt_date(r['first']), _fmt_date(r['last'])) for r in rows
    ], col_widths_cm=[2.25, 2.3, 1.7, 1.3, 1.35, 2.05, 1.65, 1.2, 1.6, 1.6], font_size=9, name_cols=(0, 1),
        note=t['nonnative_note'], key='tab_nonnative')


def _months_text(months, lang):
    return ', '.join(MONTHS[lang][m - 1] for m in months)


def _write_groups(w, report, ctx):
    t, lang = ctx['t'], ctx['lang']
    groups = (report.get('extra') or {}).get('groups') or {}
    shown = sorted((r for r in report['species'] if r['id'] in groups and
                    (groups[r['id']]['mean'] is not None or groups[r['id']]['young_series'])), key=rk.systematic_key)
    if not shown:
        return
    w.heading(t['h_groups'], level=2)
    w.para(t['groups_intro'])
    rows = []
    for r in shown:
        g = groups[r['id']]
        rows.append((species_label(r, lang), g['series'], '–' if g['mean'] is None else _num(f"{g['mean']:.1f}", lang),
                     g['max'], '–' if g['mean'] is None else _pct(g['grouped'], g['series'], lang),
                     g['young_series'], g['young_locations'], _months_text(g['young_months'], lang)))
    w.table(t['groups_table'], t['groups_cols'], rows, col_widths_cm=[3.4, 1.4, 1.9, 1.8, 1.9, 1.9, 1.9, 2.8],
            font_size=9, red_rows=[i for i, r in enumerate(shown) if r['redbook']], name_cols=(0,),
            note=t['groups_note'].format(n=rx.MIN_GROUP_SERIES), key='tab_groups', center_from=1)


def _write_losses(w, report, ctx):
    t, lang = ctx['t'], ctx['lang']
    x = (report.get('extra') or {}).get('losses')
    if not x:
        return
    w.heading(t['h_losses'], level=3)
    if not x['planned']:
        w.para(t['losses_none'])
    elif not x['causes']:
        w.para(t['losses_all_ok'].format(planned=x['planned']))
    else:
        w.para(t['losses_intro'].format(planned=x['planned'], lost=x['lost'], share=_pct(x['lost'], x['planned'], lang)))
        w.table(t['losses_table'], t['losses_cols'], [
            (t['causes'][c['key']], '' if c['key'] in ('pending', 'unknown') else c['flagged'], c['locations'], c['days'])
            for c in x['causes']
        ], col_widths_cm=[6.0, 3.6, 3.6, 3.6], font_size=11, note=t['losses_note'], key='tab_losses')
    if x['planned'] and x['unlisted']:
        w.para(t['losses_unlisted'].format(n=len(x['unlisted'])))
    if x['undated']:
        w.para(t['losses_undated'].format(n=len(x['undated'])))
    if x['breaks']:
        w.para(t['losses_breaks'].format(days=sum(x['breaks'].values()), n=len(x['breaks'])))


def _write_not_found(w, report, ctx):
    t, lang, rows = ctx['t'], ctx['lang'], report.get('not_found')
    if rows is None:
        return
    past = bool(ctx['comparison'])
    w.heading(t['h_notfound'], level=2)
    if not rows:
        w.para(t['notfound_none' if past else 'notfound_none_gbif'])
        return
    w.para(t['notfound_intro'].format(sources=t['notfound_src_both' if past else 'notfound_src_gbif'].format(
        km=rx.GBIF_RADIUS_M // 1000)))
    order = sorted(rows, key=lambda r: (not r.get('last'), r['p'] is None, rk.systematic_key(r)))
    body = []
    for r in order:
        known_p = r['p'] is not None
        cells = [species_label(r, lang), r['latin'], _redbook(r, lang) if r.get('listed', True) else '–', _fmt_date(r.get('last')) or '–', r['gbif'],
                 _num(f"{100 * r['p']:.1f}", lang) if known_p else '–', r['weeks'] if known_p else '–',
                 _confidence(r['typical']) if known_p else '–',
                 f"{r['enough']} {t['of']} {r['cameras']}" if known_p else '–']
        body.append(cells if past else cells[:3] + cells[4:])
    cols = list(t['notfound_cols'])
    widths = [2.7, 2.9, 1.7, 1.75, 1.4, 1.7, 1.6, 1.5, 1.75]
    if not past:
        del cols[3], widths[3]
    w.table(t['notfound_table'], cols, body, col_widths_cm=widths, font_size=9,
            red_rows=[i for i, r in enumerate(order) if r.get('redbook')], name_cols=(0, 1),
            note=t['notfound_note'].format(n=rx.MIN_P_LOCATIONS), key='tab_notfound', center_from=3)


def _confidence(v):
    """Percent of a probability below one: never rounded up to 100."""
    return '>99' if v > 0.99 else f'{100 * v:.0f}'


def _write_essays(w, report, ctx):
    """One short paragraph per species, each sentence only when the data carry it."""
    t, lang = ctx['t'], ctx['lang']
    rows = sorted((r for r in report['species'] if r['redbook'] or rx.is_non_native(r['latin'])
                   or r['records'] >= rx.ESSAY_MIN_RECORDS), key=rk.systematic_key)
    if not rows:
        return
    groups = (report.get('extra') or {}).get('groups') or {}
    new = set((ctx['comparison'] or {}).get('new') or ())
    total = report['facts']['n_locations']
    w.heading(t['h_essays'], level=2)
    w.para(t['essays_intro'].format(n=rx.ESSAY_MIN_RECORDS, share=rx.MIN_HOURS_SHARE))
    for r in rows:
        text_ = t['es_main'].format(name=species_label(r, lang), latin=r['latin'], n=r['n_locations'], total=total,
                                    share=_pct(r['n_locations'], total, lang), records=r['records'],
                                    rate=_fmt_rate(r['rate'], lang))
        if r['id'] in new:
            text_ += t['es_new']
        month = rx.peak_month(r['by_month'], report['effort_month'])
        if month:
            text_ += t['es_month'].format(month=t['months_in'][month[0] - 1], rate=_fmt_rate(month[1], lang))
        hours = rx.busiest_hours(r['diel'])
        if hours:
            text_ += t['es_hours'].format(h0=hours[0], h1=hours[1], share=f'{hours[2]:.0f}')
        g = groups.get(r['id'])
        if g and g['max'] > 1:
            text_ += (t['es_group'].format(mean=_num(f"{g['mean']:.1f}", lang), max=g['max']) if (g['mean'] or 0) >= 1.05
                      else t['es_group_max'].format(max=g['max']))
        if g and g['young_series']:
            text_ += t['es_young'].format(n=g['young_series'], months=_months_text(g['young_months'], lang))
        for v in ctx['verdicts'].get(r['id'], ()):
            text_ += t['es_compare'].format(season=v['season'], now=v['now'], prev=v['prev'], verdict=v['verdict'],
                                            matched=t['es_same'] if v['matched'] == v['verdict'] else
                                            t['es_other'].format(matched=v['matched']), r0=_fmt_rate(v['r0'], lang), r1=_fmt_rate(v['r1'], lang))
        w.para(text_)


# ─── Comparison with past years ───────────────────────────────────────────────

def _year_head(win):
    return win.label + ('*' if win.low else '')


def _pair_cells(win, report_win, sid):
    """(past locations, report locations, past rate, report rate, pairs) at matched points."""
    pairs = win.stats.get('matched') or []
    if not pairs:
        return None
    now_ids, past_ids = [a for a, _b in pairs], [b for _a, b in pairs]
    now, past = report_win.stats['records'].get(sid, {}), win.stats['records'].get(sid, {})
    n_past, n_now = sum(1 for x in past_ids if x in past), sum(1 for x in now_ids if x in now)
    if not n_past and not n_now:
        return None
    return (n_past, n_now, rc.rate(win.stats, sid, past_ids), rc.rate(report_win.stats, sid, now_ids), len(pairs))


def _write_comparison(w, report, comparison, ctx):
    t, lang = ctx['t'], ctx['lang']
    w.heading(t['h_compare'], level=2)
    for p in t['cmp_intro']:
        w.para(p.format(radius=rc.MATCH_RADIUS_M, n=rc.BOOTSTRAP_N))
    first = True
    for section in comparison['sections']:
        win = section['windows'][-1]
        season = f"{t['season_' + win.kind]} {win.label}"
        w.heading(season, level=3)
        w.para(t['cmp_window'].format(start=_fmt_date(win.start), end=_fmt_date(win.end)))
        if win.start < ctx['start'] or win.end > ctx['end']:
            w.para(t['cmp_window_full'])
        if not section['comparable']:
            w.para(t['cmp_no_past' if section['has_data'] else 'cmp_no_now'])
            continue
        _write_season(w, section['windows'], t['season_' + win.kind] + '.', ctx, main=first)
        first = False
    _write_new_and_missing(w, report, comparison, ctx)


def _write_season(w, windows, season, ctx, main):
    t, lang, known = ctx['t'], ctx['lang'], ctx['known']
    suffix = '' if main else f'_{windows[-1].kind}'
    now = windows[-1]
    low = any(x.low for x in windows)
    low_note = t['low_note'].format(n=rc.MIN_CAMERAS_CI) if low else ''
    rows = []
    for win in windows:
        s = win.stats
        if not s:
            rows.append((win.label,) + ('–',) * 7)
            continue
        rows.append((_year_head(win), len(s['cameras']), s['camera_days'], s['months'], s['pending_days'],
                     len(s['records']), _dist_cell(s['distances'], lang, t['undefined']),
                     '' if win is now else len(s['matched'])))
    w.table(t['years_table'].format(season=season), t['years_cols'], rows,
            col_widths_cm=[1.8, 1.7, 1.8, 1.7, 2.4, 1.3, 3.4, 2.9], font_size=10, note=low_note or None,
            key='tab_years' + suffix)

    shown = windows[-rc.SHOWN_YEARS:]
    sids = {sid for x in shown if x.stats for sid in x.stats['records'] if sid in known}
    order = sorted((known[s] for s in sids), key=rk.systematic_key)
    if not order:
        w.para(t['no_records'])
        return
    year_heads = [_year_head(x) for x in shown]
    year_w = (17.0 - 3.6 - 1.7) / len(shown)
    # Matched points say something only about a species seen at several locations.
    widespread = {s for s in sids if any(len(x.stats['records'].get(s, {})) >= COMMON_MIN_LOCATIONS
                                         for x in shown if x.stats)}
    loc_rows, rate_rows, reds = [], [], []
    for row in order:
        sid = row['id']
        locs, rates, m_locs, m_rates, matched = [], [], [], [], False
        for win in shown:
            if not win.stats:
                for cells in (locs, rates, m_locs, m_rates):
                    cells.append('–')
                continue
            n = len(win.stats['records'].get(sid, {}))
            locs.append(f"{n} ({_pct(n, len(win.stats['cameras']), lang)})" if n else '0')
            rates.append(_fmt_rate(rc.rate(win.stats, sid), lang))
            pair = _pair_cells(win, now, sid) if win is not now and sid in widespread else None
            matched = matched or pair is not None
            m_locs.append(f"{pair[0]} → {pair[1]} {t['of']} {pair[4]}" if pair else '')
            m_rates.append(f"{_fmt_rate(pair[2], lang)} → {_fmt_rate(pair[3], lang)}" if pair else '')
        if row.get('redbook'):
            reds.append(len(loc_rows))
        name = species_label(row, lang)
        loc_rows.append((name, t['all_points'], *locs))
        rate_rows.append((name, t['all_points'], *rates))
        if matched:
            loc_rows.append(('', t['matched_points'], *m_locs))
            rate_rows.append(('', t['matched_points'], *m_rates))
    widths = [3.6, 1.7] + [year_w] * len(shown)
    note = ' '.join(x for x in (t['matched_note'].format(n=COMMON_MIN_LOCATIONS), low_note) if x)
    for title, body, key in ((t['cmp_loc_table'], loc_rows, 'tab_cmp_loc'),
                             (t['cmp_rate_table'], rate_rows, 'tab_cmp_rate')):
        w.table(title.format(season=season), t['cmp_cols'] + year_heads, body, col_widths_cm=widths, font_size=9,
                red_rows=reds, name_cols=(0,), note=note, key=key + suffix, center_from=2)

    # Distances: the network first, then species with at least one defined distance.
    def dist(d):
        return f"{_dist_cell(d, lang, '')}\n{_fmt_km(d['span'], lang)}" if d else t['undefined']
    rows = [(t['network_row'], *('–' if not x.stats else dist(x.stats['distances']) for x in shown))]
    reds = []
    for row in order:
        per = [x.stats['species_distances'].get(row['id']) if x.stats else None for x in shown]
        if not any(per):
            continue
        if row.get('redbook'):
            reds.append(len(rows))
        rows.append((species_label(row, lang), *(
            '–' if not x.stats else dist(d) if row['id'] in x.stats['records'] else '0' for x, d in zip(shown, per))))
    w.table(t['cmp_dist_table'].format(season=season), t['cmp_cols'][:1] + year_heads, rows,
            col_widths_cm=[3.6] + [(17.0 - 3.6) / len(shown)] * len(shown), font_size=9, group_rows=(0,),
            red_rows=reds, name_cols=(0,), note=t['cmp_dist_note'] + ' ' + t['zero_note'], key='tab_cmp_dist' + suffix, center_from=1)

    # Common species: chart over all years and the comparison with one past year.
    common = common_species(windows, known)
    if not common:
        return
    ids = [r['id'] for r in common]
    intervals = {x.label: rc.bootstrap_intervals(x.stats, ids) for x in windows if x.stats}
    w.figure(index_chart(windows, common[:INDEX_SPECIES], intervals, lang, t),
             t['index_chart'].format(season=season), key='fig_index' + suffix)
    prev = rc.reference_window(windows)
    pairs = prev.stats.get('matched') or []
    now_ids, past_ids = [a for a, _b in pairs], [b for _a, b in pairs]
    m_now = rc.bootstrap_intervals(now.stats, ids, now_ids)
    m_prev = rc.bootstrap_intervals(prev.stats, ids, past_ids)

    def with_ci(value, ci):
        if value is None:
            return '–'
        return _fmt_rate(value, lang) + (f' ({_fmt_rate(ci[0], lang)}–{_fmt_rate(ci[1], lang)})' if ci else '')
    rows, reds = [], []
    for row in common:
        sid = row['id']
        r0, r1 = rc.rate(prev.stats, sid), rc.rate(now.stats, sid)
        c0, c1 = intervals[prev.label][sid], intervals[now.label][sid]
        v_all = t['verdict'][rc.verdict(r0, c0, r1, c1)]
        # With a handful of matched cameras even "not recorded" says nothing.
        v_match = t['verdict']['few' if len(pairs) < rc.MIN_CAMERAS_CI else rc.verdict(
            rc.rate(prev.stats, sid, past_ids), m_prev[sid], rc.rate(now.stats, sid, now_ids), m_now[sid])]
        if row.get('redbook'):
            reds.append(len(rows))
        rows.append((species_label(row, lang), with_ci(r0, c0), with_ci(r1, c1), v_all, v_match))
        ctx['verdicts'][sid].append({'season': season.rstrip('.'), 'now': now.label, 'prev': prev.label,
                                     'r0': r0, 'r1': r1, 'verdict': v_all, 'matched': v_match})
    fmt = {'prev': _year_head(prev), 'now': _year_head(now), 'n': len(pairs), 'season': season}
    w.table(t['verdict_table'].format(**fmt), [c.format(**fmt) for c in t['verdict_cols']], rows,
            col_widths_cm=[3.4, 3.2, 3.2, 3.6, 3.6], font_size=10, red_rows=reds, name_cols=(0,),
            note=' '.join(x for x in (t['verdict_note'], low_note) if x), key='tab_verdict' + suffix,
            center_from=1)


def common_species(windows, known):
    """Species common enough for an interval: recorded at COMMON_MIN_LOCATIONS locations in some year."""
    total, most = Counter(), Counter()
    for win in windows:
        for sid, per in (win.stats or {'records': {}})['records'].items():
            if sid in known:
                total[sid] += sum(per.values())
                most[sid] = max(most[sid], len(per))
    ids = [s for s, _n in total.most_common() if most[s] >= COMMON_MIN_LOCATIONS]
    keep = set(ids[:COMMON_SPECIES]) | {s for s in ids if known[s].get('redbook')}
    return [known[s] for s in ids if s in keep]


def index_chart(windows, rows, intervals, lang, t):
    """Small multiples: rate and 95% interval per year; gaps for years without monitoring."""
    cols = 2
    nrows = (len(rows) + 1) // cols
    fig = rk.new_figure(6.7, 1.75 * nrows + 0.3)
    x = list(range(len(windows)))
    for i, row in enumerate(rows):
        ax = fig.add_subplot(nrows, cols, i + 1)
        sid = row['id']
        ys = [rc.rate(win.stats, sid) if win.stats else float('nan') for win in windows]
        ax.plot(x, ys, color='#90a4ae', linewidth=1, zorder=2)
        for xi, y, win in zip(x, ys, windows):
            if not win.stats:
                continue
            ci = intervals[win.label][sid]
            if ci:
                ax.vlines(xi, ci[0], ci[1], color='#1565c0', linewidth=1.4, zorder=3)
            ax.plot([xi], [y], marker='o', markersize=4.5, color='#1565c0', zorder=4,
                    markerfacecolor='white' if win.low else '#1565c0')
        ax.set_title(species_label(row, lang), fontsize=8)
        ax.set_xticks(x)
        ax.set_xticklabels([win.label for win in windows], fontsize=6.5)
        ax.set_xlim(-0.4, len(windows) - 0.6)
        ax.set_ylim(bottom=0)
        ax.tick_params(axis='y', labelsize=6.5)
        if i % cols == 0:
            ax.set_ylabel(t['rate_axis'], fontsize=6.5)
        for side in ('top', 'right'):
            ax.spines[side].set_visible(False)
    fig.tight_layout()
    return rk.figure_png(fig)


def _write_new_and_missing(w, report, comparison, ctx):
    t, lang, known = ctx['t'], ctx['lang'], ctx['known']
    if not comparison.get('since'):
        return
    w.heading(t['h_new'], level=3)
    since = _fmt_date(comparison['since'])
    new = sorted((known[s] for s in comparison['new'] if s in known), key=rk.systematic_key)
    if new:
        w.para(t['new_species'].format(since=since, names=_name_list(new, lang)))
        w.para(t['new_caution'])
    else:
        w.para(t['new_none'].format(since=since))
    missing = sorted((known[s] for s in comparison['missing'] if s in known), key=rk.systematic_key)
    if not missing:
        w.para(t['missing_none'])
        return
    rows = []
    for r in missing:
        m = comparison['missing'][r['id']]
        rows.append((species_label(r, lang), r['latin'], _redbook(r, lang), m['records'], m['n_locations'],
                     _fmt_date(m['last'])))
    w.table(t['missing_table'], t['missing_cols'], rows, col_widths_cm=[4.0, 4.2, 2.4, 2.1, 2.0, 2.3], font_size=10,
            red_rows=[i for i, r in enumerate(missing) if r.get('redbook')], name_cols=(0, 1),
            note=t['missing_note'], key='tab_missing')


# ─── People, vehicles, dogs, livestock ────────────────────────────────────────

def _write_presence(w, report, ctx):
    t, lang, p = ctx['t'], ctx['lang'], report['presence']
    w.heading(t['h_presence'], level=2)
    if not p['groups']:
        w.para(t['presence_none'])
        return
    w.para(t['presence_intro'])
    w.table(t['presence_table'], t['presence_cols'], [
        (t['presence_groups'][g['key']], g['n_locations'], _pct(g['n_locations'], p['n_locations'], lang),
         g['days'], _pct(g['days'], p['camera_days'], lang), g['series']) for g in p['groups']
    ], col_widths_cm=[3.8, 2.0, 2.6, 3.2, 3.0, 2.0], font_size=11, key='tab_presence')
    people = next((g for g in p['groups'] if g['key'] == 'people'), None)
    weekend, weekday = sum(p['effort_weekday'][5:]), sum(p['effort_weekday'][:5])
    if people and weekend and weekday:
        w.para(t['presence_weekend'].format(weekend=_pct(sum(people['by_weekday'][5:]), weekend, lang),
                                            weekday=_pct(sum(people['by_weekday'][:5]), weekday, lang)))
    w.figure(presence_chart(p, month_keys(ctx['start'], ctx['end']), lang, t), t['presence_chart'],
             key='fig_presence')


def presence_chart(p, months, lang, t):
    fig = rk.new_figure(6.7, 5.4)
    axes = [fig.add_subplot(3, 1, i + 1) for i in range(3)]
    multi = len({y for y, _m in months}) > 1

    def share(part, whole):
        return 100.0 * part / whole if whole else float('nan')
    for g in p['groups']:
        style = dict(marker='o', markersize=3, linewidth=1.4, color=PRESENCE_COLORS[g['key']],
                     label=t['presence_groups'][g['key']])
        axes[0].plot(range(len(months)), [share(g['by_month'].get(k, 0), p['effort_month'].get(k, 0))
                                          for k in months], **style)
        axes[1].plot(range(7), [share(a, b) for a, b in zip(g['by_weekday'], p['effort_weekday'])], **style)
        axes[2].plot(range(24), g['by_hour'], **style)
    axes[0].set_xticks(range(len(months)))
    axes[0].set_xticklabels([month_label(k, lang, multi) for k in months], fontsize=7,
                            rotation=90 if len(months) > 14 else 0)
    axes[1].set_xticks(range(7))
    axes[1].set_xticklabels(t['weekdays'], fontsize=7)
    axes[2].set_xticks(range(0, 24, 3))
    axes[2].set_xlabel(t['hour_axis'], fontsize=7)
    for ax, label in zip(axes, (t['share_axis'], t['share_axis'], t['series_axis'])):
        ax.set_ylabel(label, fontsize=7)
        ax.set_ylim(bottom=0)
        ax.tick_params(labelsize=7)
        for side in ('top', 'right'):
            ax.spines[side].set_visible(False)
    axes[0].legend(fontsize=7, ncol=len(p['groups']), frameon=False, loc='upper left',
                   bbox_to_anchor=(0, 1.3))
    fig.tight_layout()
    return rk.figure_png(fig)
