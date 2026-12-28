# SPDX-License-Identifier: AGPL-3.0-only
"""Series behind the photo gallery (/<lang>/camera-traps/gallery).

Two modes share one code path:
  favorites  photos starred by verifiers, whatever the state of their series;
  all        every closed series that still has photos on disk. A photo file
             exists while photos.status is 'completed' (the nightly cleanup
             sets 'archived' when it deletes the file), so that status is the
             whole test and no file system call is needed.

Species of a series come from consensus.py, the rule analytics and exports use.
"""
from datetime import timedelta

from sqlalchemy import bindparam, text

from .consensus import consensus_ctes

MODES = ('favorites', 'all')
PAGE_SIZE = 24
MAX_PAGE_SIZE = 60
HUMAN_SPECIES_ID = -5

PHOTO_CONDITION = {
    'favorites': "ph.is_favorite AND ph.status IN ('completed', 'pending', 'archived')",
    'all': "ph.status = 'completed'",
}


def _ctes(mode, inst_condition, inst_params, date_from=None, date_to=None):
    """(WITH clause ending in RankedConsensus, params). ``inst_condition``
    comes from get_institution_filter(..., table_alias='l')."""
    where = [f"({inst_condition})"]
    params = dict(inst_params)
    if mode == 'all':
        where.append("o.status IN ('completed', 'archived')")
    if date_from:
        where.append('o.series_start_time >= :date_from')
        params['date_from'] = date_from
    if date_to:
        where.append('o.series_start_time < :date_to')   # the end day is included
        params['date_to'] = date_to + timedelta(days=1)
    sql = f"""WITH Shown AS (
            SELECT o.id FROM observations o
            JOIN locations l ON l.id = o.location_id
            WHERE {' AND '.join(where)}
              AND o.id IN (SELECT ph.observation_id FROM photos ph
                           WHERE {PHOTO_CONDITION[mode]})
        ),""" + consensus_ctes("""FROM identifications i
              JOIN photos p ON p.id = i.photo_id
              JOIN Shown s ON s.id = p.observation_id
              WHERE i.species_id IS NOT NULL""")
    return sql, params


def _visible(see_special):
    """Extra condition on RankedConsensus rc for people who manage nothing:
    no service categories (empty, vehicle...), and in no case a series where a
    person was identified, even next to an animal."""
    if see_special:
        return ''
    return f""" AND rc.species_id > 0
        AND rc.observation_id NOT IN (SELECT observation_id FROM RankedConsensus
                                      WHERE accepted AND species_id = {HUMAN_SPECIES_ID})"""


def species_counts(session, mode, inst_condition, inst_params, see_special,
                   date_from=None, date_to=None):
    """{species_id: number of series} of the species the gallery can show."""
    ctes, params = _ctes(mode, inst_condition, inst_params, date_from, date_to)
    rows = session.execute(text(
        ctes + f""" SELECT rc.species_id, COUNT(*) FROM RankedConsensus rc
        WHERE rc.accepted{_visible(see_special)} GROUP BY rc.species_id"""), params)
    return {sp: n for sp, n in rows}


def series_page(session, mode, inst_condition, inst_params, see_special, species_id=0,
                date_from=None, date_to=None, offset=0, limit=PAGE_SIZE):
    """([(observation_id, [accepted species ids])], total), newest first.

    ``species_id`` 0 = all: each series once, under its primary species. A
    given species matches any accepted one and is then listed first.
    """
    ctes, params = _ctes(mode, inst_condition, inst_params, date_from, date_to)
    params.update(limit=limit, offset=offset)
    if species_id:
        match = 'rc.accepted AND rc.species_id = :species_id'
        params['species_id'] = species_id
    else:
        match = 'rc.rn = 1'
    rows = session.execute(text(
        ctes + f""", Matched AS (
            SELECT rc.observation_id, rc.species_id FROM RankedConsensus rc
            WHERE {match}{_visible(see_special)}
        ), Page AS (
            SELECT m.observation_id, m.species_id, o.series_start_time,
                   COUNT(*) OVER () AS total
            FROM Matched m JOIN observations o ON o.id = m.observation_id
            ORDER BY o.series_start_time DESC, o.id DESC
            LIMIT :limit OFFSET :offset
        )
        SELECT pg.observation_id, pg.species_id, pg.total, rc.species_id
        FROM Page pg JOIN RankedConsensus rc
          ON rc.observation_id = pg.observation_id AND rc.accepted
        ORDER BY pg.series_start_time DESC, pg.observation_id DESC, rc.rn"""),
        params).fetchall()
    series, total = {}, 0
    for obs_id, shown, total, accepted in rows:
        named = series.setdefault(obs_id, [shown])
        if accepted not in named and (see_special or accepted > 0):
            named.append(accepted)
    return list(series.items()), total


def series_photos(session, mode, observation_ids):
    """{observation_id: [photo rows in series order]}, only photos of the mode."""
    if not observation_ids:
        return {}
    rows = session.execute(text(f"""
        SELECT ph.id, ph.observation_id, ph.captured_at, ph.is_favorite
        FROM photos ph
        WHERE ph.observation_id IN :ids AND {PHOTO_CONDITION[mode]}
        ORDER BY ph.captured_at, ph.original_filename, ph.id
    """).bindparams(bindparam('ids', expanding=True)).columns(
        *_photo_columns()), {'ids': list(observation_ids)}).fetchall()
    out = {}
    for row in rows:
        out.setdefault(row.observation_id, []).append(row)
    return out


def _photo_columns():
    from .models import Photo
    return Photo.id, Photo.observation_id, Photo.captured_at, Photo.is_favorite


def first_identifiers(session, observation_ids):
    """{observation_id: user_id} of the earliest identification."""
    if not observation_ids:
        return {}
    rows = session.execute(text("""
        SELECT p.observation_id, i.user_id FROM identifications i
        JOIN photos p ON p.id = i.photo_id
        WHERE p.observation_id IN :ids ORDER BY i.created_at DESC, i.id DESC
    """).bindparams(bindparam('ids', expanding=True)), {'ids': list(observation_ids)})
    return {obs: user for obs, user in rows}   # the earliest row is written last
