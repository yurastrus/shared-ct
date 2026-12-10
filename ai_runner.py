# SPDX-License-Identifier: AGPL-3.0-only
"""Flask-side helpers for the AI runner.

Flask imports nothing from services/biomon_ai/ — that lives in a separate venv.
This module only reads/writes the ai_* tables via the main CT engine.

Exports:
    is_ai_available()      — feature flag for the template (button and filter visibility)
    request_run()          — create a request in ai_run_queue (admin button)
    get_recent_requests()  — show recent requests with their statuses
    get_active_model()     — which classifier is currently active
"""

import logging
from typing import Optional

from flask import current_app
from sqlalchemy import inspect, text
from sqlalchemy.exc import ProgrammingError

from .database import get_ct_engine, get_ct_session
from .models import AIModel, AIModelLevel, AIRunQueue


_AI_TABLES = ('ai_models', 'ai_predictions', 'ai_run_queue')

# Process-lifetime cache — avoids querying information_schema on every request.
_tables_checked: bool = False
_tables_exist: bool = False


def is_ai_available() -> bool:
    """Return True if the AI runner is configured and reachable from Flask.

    Checks:
      1. config AI_RUNNER.ENABLED (always False on a dev machine)
      2. All 3 ai_* tables exist in ct_db (also False on servers where the
         camera-traps module is installed but the AI schema has not been applied)

    The table check is cached (runs once per process lifetime).
    """
    cfg = (current_app.config.get('CAMERA_TRAP_CONFIG') or {}).get('AI_RUNNER') or {}
    if not cfg.get('ENABLED', False):
        return False

    return _ai_tables_exist()


def _ai_tables_exist() -> bool:
    global _tables_checked, _tables_exist
    if _tables_checked:
        return _tables_exist

    try:
        engine = get_ct_engine()
        insp = inspect(engine)
        existing = set(insp.get_table_names())
        _tables_exist = all(t in existing for t in _AI_TABLES)
    except Exception as e:
        current_app.logger.warning(f"AI: cannot inspect ct_db schema: {e}")
        _tables_exist = False

    _tables_checked = True
    return _tables_exist


def _reset_cache():
    """Force a re-check of the tables (for tests)."""
    global _tables_checked, _tables_exist
    _tables_checked = False
    _tables_exist = False


# ─────────────────────────────────────────────────────────────────────
# Pause lease for the AI worker during uploads
# ─────────────────────────────────────────────────────────────────────
# Classification is a heavy cron job (loads a ~2 GB ViT, ~30 s, sustained CPU).
# When a large camera-trap upload runs it competed for DB/CPU/RAM and made
# uploads slow and error out. So Flask sets a short "pause lease" in
# ai_control.pause_until while an upload is in progress and keeps refreshing it;
# the worker skips its run while the lease is in the future. If the uploader
# process dies, the lease expires on its own and the worker resumes — no manual
# intervention and no stuck-forever pause.

AI_PAUSE_UPLOAD_TTL_MIN = 10    # lease while photos upload (refreshed by activity)
AI_PAUSE_GROUPING_TTL_MIN = 35  # lease covering background grouping (≥ 30-min stale threshold)

# Process-lifetime flag: once we learn ai_control is absent (AI schema not yet
# applied on this server), stop hammering the DB / log on every uploaded photo.
_ai_control_missing: bool = False


def _pause_enabled() -> bool:
    """Pausing is a no-op unless the AI runner is configured (is_ai_available,
    cached) AND the ai_control table exists. The missing-table flag avoids
    retrying a failing UPDATE on every uploaded photo (e.g. on a dev machine or
    in the window between code deploy and running scripts.init_ai_tables)."""
    if _ai_control_missing:
        return False
    return is_ai_available()


def pause_ai_classification(ttl_minutes: int = AI_PAUSE_UPLOAD_TTL_MIN,
                            reason: str = 'upload') -> None:
    """Set/extend the pause lease to NOW()+ttl. Idempotent; creates the singleton
    row if missing. NEVER raises into the caller — a failure here must not break
    an upload (the lease exists to *help* uploads, not add a failure mode)."""
    if not _pause_enabled():
        return
    global _ai_control_missing
    try:
        engine = get_ct_engine()
        with engine.begin() as conn:
            conn.execute(text("""
                INSERT INTO ai_control (id, pause_until, pause_reason, updated_at)
                VALUES (1, NOW() + (INTERVAL '1 minute' * :ttl), :reason, NOW())
                ON CONFLICT (id) DO UPDATE
                   SET pause_until  = EXCLUDED.pause_until,
                       pause_reason = EXCLUDED.pause_reason,
                       updated_at   = NOW()
            """), {'ttl': ttl_minutes, 'reason': reason})
    except ProgrammingError:
        _ai_control_missing = True
        current_app.logger.warning(
            "AI pause: ai_control table is missing — pausing disabled "
            "(run `python -m scripts.init_ai_tables` to enable)."
        )
    except Exception as e:
        current_app.logger.warning(f"AI pause: could not set lease: {e}")


def heartbeat_ai_pause(ttl_minutes: int = AI_PAUSE_UPLOAD_TTL_MIN) -> None:
    """Refresh the lease ONLY if it is past its half-life. Called on every
    uploaded photo, so it must be near-free: the WHERE is a single-row PK lookup
    and an actual write happens at most ~once per (ttl/2) minutes. The lease row
    is already armed by create_batch → pause_ai_classification(), so a plain
    UPDATE (no upsert) is enough here."""
    if not _pause_enabled():
        return
    try:
        engine = get_ct_engine()
        with engine.begin() as conn:
            conn.execute(text("""
                UPDATE ai_control
                   SET pause_until = NOW() + (INTERVAL '1 minute' * :ttl),
                       updated_at  = NOW()
                 WHERE id = 1
                   AND (pause_until IS NULL
                        OR pause_until < NOW() + (INTERVAL '1 minute' * :half))
            """), {'ttl': ttl_minutes, 'half': ttl_minutes / 2.0})
    except Exception:
        # Best-effort heartbeat: create_batch already armed the lease, and the
        # TTL is the real backstop. Swallow to never disturb the upload.
        pass


def resume_ai_classification(force: bool = False) -> None:
    """Clear the pause lease so the worker can resume immediately.

    By default this is *conditional*: it clears only if no other upload batch is
    still active (uploading / ready_to_group / grouping). This prevents one
    finished upload from un-pausing classification while a concurrent upload is
    still running. The lease TTL remains the ultimate backstop for crashed or
    abandoned uploads — it expires on its own even if this is never called."""
    if not _pause_enabled():
        return
    try:
        engine = get_ct_engine()
        with engine.begin() as conn:
            if force:
                conn.execute(text(
                    "UPDATE ai_control SET pause_until=NULL, pause_reason=NULL, "
                    "updated_at=NOW() WHERE id=1"
                ))
            else:
                conn.execute(text("""
                    UPDATE ai_control
                       SET pause_until=NULL, pause_reason=NULL, updated_at=NOW()
                     WHERE id=1
                       AND NOT EXISTS (
                           SELECT 1 FROM upload_batches
                           WHERE status IN ('uploading', 'ready_to_group', 'grouping')
                       )
                """))
    except Exception as e:
        current_app.logger.warning(f"AI pause: could not clear lease: {e}")


def is_ai_paused() -> bool:
    """True if classification is currently paused (lease in the future). For
    admin/status display. Safe: returns False on any error."""
    if _ai_control_missing:
        return False
    try:
        engine = get_ct_engine()
        with engine.connect() as conn:
            return bool(conn.execute(text(
                "SELECT pause_until IS NOT NULL AND pause_until > NOW() "
                "FROM ai_control WHERE id = 1"
            )).scalar())
    except Exception:
        return False


def get_ai_pause_status() -> dict:
    """Detail for the admin live indicator: whether classification is paused,
    why, and how many seconds the lease still has. Safe: returns paused=False on
    any error (missing table, DB hiccup) so the indicator degrades gracefully.

    Shape: {'paused': bool, 'reason': str|None, 'seconds_left': int|None}."""
    off = {'paused': False, 'reason': None, 'seconds_left': None}
    if _ai_control_missing:
        return off
    try:
        engine = get_ct_engine()
        with engine.connect() as conn:
            row = conn.execute(text("""
                SELECT pause_reason,
                       (pause_until IS NOT NULL AND pause_until > NOW()) AS paused,
                       EXTRACT(EPOCH FROM (pause_until - NOW()))         AS secs_left
                  FROM ai_control WHERE id = 1
            """)).fetchone()
        if row is None or not row.paused:
            return off
        return {
            'paused': True,
            'reason': row.pause_reason,
            'seconds_left': int(row.secs_left) if row.secs_left is not None else None,
        }
    except Exception:
        return off


def request_run(user_id: int, n_observations: int) -> AIRunQueue:
    """Create a record in ai_run_queue with status 'pending'.

    The worker (cron) will pick it up on the next pass. Returns the created
    object (not detached from the session — the caller must commit OR use a
    separate context manager).
    """
    sess = get_ct_session()
    req = AIRunQueue(
        requested_by=user_id,
        n_observations=n_observations,
        status='pending',
    )
    sess.add(req)
    sess.commit()
    sess.refresh(req)
    return req


def get_recent_requests(limit: int = 5) -> list:
    """Return the most recent requests for status display on the admin page."""
    sess = get_ct_session()
    return (
        sess.query(AIRunQueue)
        .order_by(AIRunQueue.requested_at.desc())
        .limit(limit)
        .all()
    )


def get_active_model() -> Optional[AIModel]:
    """Return the currently active AI model, or None.

    None means the worker has not run yet or no model has been registered.
    """
    sess = get_ct_session()
    return sess.query(AIModel).filter_by(is_active=True).first()


def get_classification_stats() -> dict:
    """Return overall classification progress statistics for the admin page.

    Returns:
        {'classified': N, 'remaining': M}
          classified — observations with predictions from the active model (any status)
          remaining  — pending observations WITHOUT predictions that have at least
                       one live (non-archived) photo — i.e. real AI candidates.

    If no active model exists yet → both figures are 0.
    """
    from sqlalchemy import text
    sess = get_ct_session()
    active = sess.query(AIModel).filter_by(is_active=True).first()
    if active is None:
        return {'classified': 0, 'remaining': 0}

    classified = sess.execute(text("""
        SELECT COUNT(DISTINCT observation_id) FROM ai_predictions
        WHERE model_id = :mid
    """), {'mid': active.id}).scalar() or 0

    remaining = sess.execute(text("""
        SELECT COUNT(*) FROM observations o
        WHERE o.status = 'pending'
          AND NOT EXISTS (
              SELECT 1 FROM ai_predictions ap
              WHERE ap.observation_id = o.id AND ap.model_id = :mid
          )
          -- Selectivity (as in worker pick_pending_observations): do not count
          -- series that already have a better/equal local classification.
          AND NOT EXISTS (
              SELECT 1 FROM ai_predictions ap2
              JOIN ai_models m2 ON m2.id = ap2.model_id
              LEFT JOIN ai_model_levels l2 ON l2.id = m2.level_id
              WHERE ap2.observation_id = o.id
                AND COALESCE(l2.accuracy_rank, 0) >= (
                    SELECT COALESCE(l.accuracy_rank, 0)
                    FROM ai_models m
                    LEFT JOIN ai_model_levels l ON l.id = m.level_id
                    WHERE m.id = :mid
                )
          )
          AND EXISTS (
              SELECT 1 FROM photos p
              WHERE p.observation_id = o.id
                AND p.status IN ('grouped', 'pending', 'completed')
          )
    """), {'mid': active.id}).scalar() or 0

    return {'classified': int(classified), 'remaining': int(remaining)}


def get_species_with_ai_predictions(
    lang_code: str = 'uk',
    user_id: Optional[int] = None,
    user_inst_ids: Optional[list] = None,
    is_admin: bool = False,
    scope_institution_id: Optional[int] = None,
    scope_institution_ids: Optional[list] = None,
) -> list:
    """The species items of get_ai_filter_options (see there)."""
    return get_ai_filter_options(
        lang_code=lang_code, user_id=user_id, user_inst_ids=user_inst_ids,
        is_admin=is_admin, scope_institution_id=scope_institution_id,
        scope_institution_ids=scope_institution_ids,
    )['items']


def _no_ai_options() -> dict:
    return {'items': [], 'group_counts': {}}


def get_ai_filter_options(
    lang_code: str = 'uk',
    user_id: Optional[int] = None,
    user_inst_ids: Optional[list] = None,
    is_admin: bool = False,
    scope_institution_id: Optional[int] = None,
    scope_institution_ids: Optional[list] = None,
) -> dict:
    """{'items': [...], 'group_counts': {...}} for the /identify AI filter.

    ``group_counts`` gives the same pending counts for the options that are not
    a single species (added 03.11.2026, they used to show no number):
    ``''`` ("any") — every candidate series, with or without a prediction;
    ``not_empty`` / ``animals`` — summed over the species items by the rules of
    observations_subq_for_ai_group. Each series has one winning prediction, so
    the sums count every series once.

    ``items``: [{id, text}] for species that have **pending for
    this user** AI predictions from the active model. That is:
      - observation.status='pending'
      - the user has not yet identified any photo in this series
      - the location is accessible to the user (admin — all; otherwise
        visibility_level=0 OR the location belongs to the user's institutions)

    display_name includes the pending series count in parentheses, e.g.
    "Козуля (Capreolus capreolus) (42)".

    If user_id=None — returns all species without a user filter
    (for tests / debug).

    The `scope_institution_id` / `scope_institution_ids` parameters further
    narrow the list to locations belonging to the chosen institution(s). Both
    are mutually exclusive — if both are passed, the single-institution
    `scope_institution_id` takes precedence.

    `scope_institution_ids` is an already-resolved, access-checked list of
    institution IDs (e.g. an ecoregion expanded to its institutions). The
    resolution is done by the caller, which has access to the main-DB
    `Institution` model — this module only has the CT engine, and the
    `institutions` table lives in the main DB, NOT in ct_db (querying it here
    would raise `relation "institutions" does not exist`).
    """
    from sqlalchemy import bindparam, text as sql_text
    sess = get_ct_session()
    # Previously filtered by the active model. Now we take the prediction from
    # the model with the HIGHEST accuracy_rank per observation (e.g. an imported
    # MDR beats the server DF+MDS where both exist). If no model exists —
    # AI is not yet configured.
    if sess.query(AIModel.id).first() is None:
        return _no_ai_options()

    # Build the access clause (same logic as next_observation_for_identification).
    if is_admin:
        access_clause = ""
        access_params = {}
    elif user_inst_ids:
        access_clause = """
            AND (l.visibility_level = 0 OR EXISTS (
                SELECT 1 FROM location_institutions li
                WHERE li.location_id = l.id
                  AND li.institution_id IN :inst_ids
            ))
        """
        access_params = {'inst_ids': tuple(user_inst_ids)}
    else:
        access_clause = "AND l.visibility_level = 0"
        access_params = {}

    user_clause = ""
    user_params = {}
    if user_id is not None:
        user_clause = """
            AND NOT EXISTS (
                SELECT 1 FROM photos pu
                JOIN identifications i ON i.photo_id = pu.id
                WHERE pu.observation_id = o.id AND i.user_id = :uid
            )
        """
        user_params = {'uid': user_id}

    # Scope filter: narrow down to a specific institution or ecoregion.
    # Implemented as a subquery on location_institutions/institutions —
    # same semantics as next_observation_for_identification.
    scope_clause = ""
    scope_params = {}
    if scope_institution_id is not None:
        if is_admin or (user_inst_ids and scope_institution_id in user_inst_ids):
            scope_clause = """
                AND EXISTS (
                    SELECT 1 FROM location_institutions li_sc
                    WHERE li_sc.location_id = l.id
                      AND li_sc.institution_id = :scope_inst_id
                )
            """
            scope_params = {'scope_inst_id': scope_institution_id}
        else:
            # User has no access to this institution — return empty.
            return _no_ai_options()
    elif scope_institution_ids is not None:
        # Pre-resolved, access-checked list of institutions (e.g. an ecoregion
        # expanded to its institutions by the caller). An empty list means no
        # accessible institution matched → no results.
        if not scope_institution_ids:
            return _no_ai_options()
        scope_clause = """
            AND EXISTS (
                SELECT 1 FROM location_institutions li_sc
                WHERE li_sc.location_id = l.id
                  AND li_sc.institution_id IN :scope_inst_ids
            )
        """
        scope_params = {'scope_inst_ids': tuple(scope_institution_ids)}

    # win — one answer per observation by SERIES_PICK_ORDER_SQL: the model with
    # the highest accuracy_rank (tie-break: newer model.id; no level = lowest),
    # then the species on the most frames, 'empty' only if every frame is.
    # PERF: the candidate series are selected FIRST, and the winning-prediction
    # pass then reads only their rows. The previous shape built `win` over every
    # pending prediction in the database (~0.6M rows, a DISTINCT ON that spilled
    # to disk: "external merge Disk: 15 MB", re-run once per parallel worker) and
    # only afterwards threw most of it away with the access/scope/user filters.
    # Restricting the input first cut a scoped call from 467 ms to 136 ms on
    # prod; = ANY(ARRAY(...)) rather than IN (...) is what makes the planner use
    # idx_ai_pred_observation instead of hashing the whole table.
    sql = sql_text(f"""
        WITH cand AS (
            SELECT o.id
            FROM observations o
            JOIN locations l ON l.id = o.location_id
            WHERE o.status = 'pending'
              {user_clause}
              {access_clause}
              {scope_clause}
        ),
        agg AS (
            SELECT ap.observation_id, ap.model_id, ap.prediction_species_id,
                   COUNT(*) AS n_frames, MAX(ap.prediction_score) AS best_score,
                   {UNDEFINED_AGG_SQL} AS is_undefined
            FROM ai_predictions ap
            WHERE ap.observation_id = ANY(ARRAY(SELECT id FROM cand))
            GROUP BY ap.observation_id, ap.model_id, ap.prediction_species_id
        ),
        win AS (
            SELECT DISTINCT ON (agg.observation_id)
                   agg.observation_id,
                   agg.model_id,
                   agg.prediction_species_id AS species_id,
                   agg.is_undefined
            FROM agg
            JOIN ai_models m ON m.id = agg.model_id
            LEFT JOIN ai_model_levels lvl ON lvl.id = m.level_id
            ORDER BY agg.observation_id, {SERIES_PICK_ORDER_SQL}
        ),
        -- 'undefined' winners take the hint's fallback species (2026-12-09).
        {UNDEFINED_FALLBACK_CTES},
        -- PERF: count per species BEFORE joining species. The planner expects
        -- ~300 prediction rows here and gets ~400k, and with species joined to
        -- `win` directly it picked a nested loop that re-read all ~52k series
        -- once per species (~+130 ms on prod, 2026-11-19). `win` is one row
        -- per series, so COUNT(*) equals the old COUNT(DISTINCT observation_id).
        per_species AS (
            SELECT species_id AS prediction_species_id, COUNT(*) AS pending_count
            FROM win_eff
            GROUP BY species_id
        )
        SELECT s.id,
               s.common_name_ua,
               s.common_name_en,
               s.scientific_name,
               s.kingdom,
               per_species.pending_count,
               (SELECT COUNT(*) FROM cand) AS cand_total
        FROM per_species
        -- LEFT: a label with no species (prediction_species_id NULL) still
        -- counts as "not empty" (2026-12-08), it just has no list item.
        LEFT JOIN species s ON s.id = per_species.prediction_species_id
        ORDER BY s.common_name_ua
    """)

    # IN-clause with a dynamic list requires an expanding bindparam.
    expanding = []
    if 'inst_ids' in access_params:
        expanding.append(bindparam('inst_ids', expanding=True))
    if 'scope_inst_ids' in scope_params:
        expanding.append(bindparam('scope_inst_ids', expanding=True))
    if expanding:
        sql = sql.bindparams(*expanding)

    rows = sess.execute(sql, {
        **user_params,
        **access_params,
        **scope_params,
    }).fetchall()

    result = []
    group_counts = {'': 0, AI_GROUP_NOT_EMPTY: 0, AI_GROUP_ANIMALS: 0}
    for s in rows:
        if isinstance(s.cand_total, int):
            group_counts[''] = s.cand_total
        if s.id is None:
            # A DeepFaune label not mapped to a species: the AI did answer, and
            # not "empty", so "Будь-який" - "Пусто" = "Не пусто" holds.
            group_counts[AI_GROUP_NOT_EMPTY] += s.pending_count
            continue
        if s.scientific_name != AI_EMPTY_SCIENTIFIC_NAME:
            group_counts[AI_GROUP_NOT_EMPTY] += s.pending_count
            if s.kingdom == 'Animalia' and s.scientific_name != AI_NON_ANIMAL_SCIENTIFIC_NAME:
                group_counts[AI_GROUP_ANIMALS] += s.pending_count
        if lang_code == 'en':
            name = s.common_name_en or s.common_name_ua or s.scientific_name
        else:
            name = s.common_name_ua or s.common_name_en or s.scientific_name
        if s.id > 0 and s.scientific_name:
            name = f"{name} ({s.scientific_name})"
        # Append the pending count in parentheses.
        name = f"{name} ({s.pending_count})"
        result.append({'id': s.id, 'text': name})
    return {'items': result, 'group_counts': group_counts if result else {}}


#: species.id of DeepFaune's "empty" label.
AI_EMPTY_SPECIES_ID = -1

#: The ONE rule for "what did the AI say about this series" (2026-11-19).
#: Predictions are per photo, and a series mixes frames with the animal and
#: empty frames before and after it. Within the most accurate model (highest
#: accuracy_rank, then newer model id) the series is 'empty' only when EVERY
#: frame is empty; otherwise it is the species on the most frames, ties broken
#: by the best single-frame score, then by species id.
#:
#: Before, the hint took the single highest-scoring frame, so an empty frame
#: (score 1.0) beat 14 bear frames (0.99) and the hint said "Empty" on 1393
#: series with an animal; the filter took an arbitrary frame of the winning
#: model, so the same series could land under the bear or under "empty"; the
#: export used the hint's rule and wrote such series out as empty.
#:
#: SQL form: ORDER BY of a DISTINCT ON / ROW_NUMBER over rows aggregated per
#: (observation, model, species) with columns n_frames and best_score, the
#: model joined as ``m`` and its level as ``lvl``. Keep in step with
#: pick_series_prediction() and _winning_prediction_subq().
SERIES_PICK_ORDER_SQL = f"""
    COALESCE(lvl.accuracy_rank, 0) DESC, m.id DESC,
    (COALESCE(agg.prediction_species_id, 0) = {AI_EMPTY_SPECIES_ID}),
    agg.n_frames DESC, agg.best_score DESC NULLS LAST,
    agg.prediction_species_id DESC NULLS LAST"""


def pick_series_prediction(rows):
    """Python form of SERIES_PICK_ORDER_SQL for one series.

    ``rows``: (prediction, accuracy_rank) pairs, a prediction having
    model_id, prediction_species_id, prediction_score. Returns the
    best-scoring frame of the chosen species, or None for no rows.
    """
    rows = list(rows)
    if not rows:
        return None

    def model_key(pair):
        pred, rank = pair
        return (rank or 0, pred.model_id)

    best_model = max(model_key(pair) for pair in rows)
    groups = {}
    for pair in rows:
        if model_key(pair) == best_model:
            groups.setdefault(pair[0].prediction_species_id, []).append(pair[0])

    def score(pred):
        return pred.prediction_score if pred.prediction_score is not None else -1.0

    def group_key(item):
        species_id, preds = item
        return (species_id != AI_EMPTY_SPECIES_ID, len(preds),
                max(score(p) for p in preds),
                species_id is not None, species_id or 0)

    _species, preds = max(groups.items(), key=group_key)
    return max(preds, key=score)


def get_observation_ai_prediction(
    observation_id: int,
    lang_code: str = 'uk',
) -> Optional[dict]:
    """Return the best AI prediction for an observation, or None.

    The species is chosen by pick_series_prediction (see SERIES_PICK_ORDER_SQL):
    most accurate model, then the species on the most frames, 'empty' only when
    every frame is empty. The score is that species' best frame. If
    prediction_species_id IS NULL, the label is looked up in ai_label_map
    (the mapping may be newer than the prediction); still no mapping → return
    only the raw label.

    Return structure:
        {
            'species_id':       int or None,
            'species_label':    str (localised common name for lang_code, no
                                Latin; falls back to the raw model label, e.g.
                                'roe deer', when the prediction is not mapped
                                to a Species row),
            'score':            float (0..1),
            'animal_count':     int,
        }
    """
    from sqlalchemy import func
    from .models import AIPrediction

    sess = get_ct_session()

    preds = (
        sess.query(AIPrediction, func.coalesce(AIModelLevel.accuracy_rank, 0))
        .join(AIModel, AIModel.id == AIPrediction.model_id)
        .outerjoin(AIModelLevel, AIModelLevel.id == AIModel.level_id)
        .filter(AIPrediction.observation_id == observation_id)
        .all()
    )
    row = pick_series_prediction(preds)
    if row is None:
        return None
    # Same test as UNDEFINED_AGG_SQL: the winning (model, no species) group
    # holds an 'undefined' answer, even when its best frame is another label.
    winner_undefined = row.prediction_species_id is None and any(
        p.model_id == row.model_id and p.prediction_species_id is None
        and (p.prediction_label or '').strip().lower() == AI_UNDEFINED_LABEL
        for p, _rank in preds)

    # #35: individual count for the series = MAX(animal_count) within the WINNING
    # model (same model_id) across all photos in the series. ai_predictions is
    # per-photo, so two individuals could appear on only one frame; we take the
    # maximum (NULL is ignored by SQL MAX). If all are NULL → fall back to
    # row.animal_count.
    max_count = (
        sess.query(func.max(AIPrediction.animal_count))
        .filter(
            AIPrediction.observation_id == observation_id,
            AIPrediction.model_id == row.model_id,
        )
        .scalar()
    )

    # Species label shown in the badge: the common name in the interface
    # language, never the scientific (Latin) name. The raw model label is used
    # only when the prediction has no mapping to our Species reference.
    label = row.prediction_label
    species_id = row.prediction_species_id
    score = row.prediction_score
    if winner_undefined:
        # 'undefined' tells the verifier nothing: show the best meaningful
        # frame answer instead (hint only; filter and export keep the series answer).
        frames = (sess.query(AIPrediction.base_label, AIPrediction.base_score,
                             AIPrediction.top1_label, AIPrediction.top1_score)
                  .filter(AIPrediction.observation_id == observation_id,
                          AIPrediction.model_id == row.model_id)
                  .all())
        fallback = undefined_hint_fallback(frames)
        if fallback is not None:
            label, score = fallback
    if species_id is None and label:
        # Safety net: the label may have got its mapping after the prediction
        # was written (May 2026: "cow", "equid" stayed NULL until a backfill).
        species_id = sess.execute(
            text("SELECT species_id FROM ai_label_map WHERE label = :label"),
            {'label': label.strip().lower()},
        ).scalar()
    if species_id is not None:
        srow = sess.execute(
            text("""
                SELECT common_name_ua, common_name_en, scientific_name
                FROM species
                WHERE id = :sid
            """),
            {'sid': species_id},
        ).fetchone()
        if srow is not None:
            if lang_code == 'en':
                name = srow.common_name_en or srow.common_name_ua
            else:
                name = srow.common_name_ua or srow.common_name_en
            label = name or srow.scientific_name or label

    try:
        boxes = get_observation_ai_boxes(observation_id, row.model_id, lang_code)
    except Exception:  # the boxes are a viewing aid: never cost the hint itself
        # Module logger, not current_app: callable outside an app context.
        logging.getLogger(__name__).exception(
            f"AI: cannot load boxes for obs {observation_id}")
        boxes = {}

    return {
        'species_id':    species_id,
        'species_label': label,
        'score':         score,
        'animal_count':  max_count if max_count is not None else row.animal_count,
        'boxes':         boxes,
    }


#: DeepFaune label for a frame whose class score is under its threshold.
AI_UNDEFINED_LABEL = 'undefined'


#: Frame answers that say nothing about what is in the frame.
_NON_MEANINGFUL_LABELS = (AI_UNDEFINED_LABEL, 'empty')


def undefined_hint_fallback(frames):
    """(label, score) shown instead of a series answer 'undefined', or None.

    ``frames``: one model's per-photo rows with base_label, base_score,
    top1_label, top1_score. Tier 1: a frame's answer is its base label, or its
    top-1 when the base label is 'undefined' (as on the boxes). Tier 2, only
    when tier 1 has nothing: the frames' top-1 labels. Within a tier, labels
    other than 'undefined' and 'empty' compete: most frames, then best score,
    then label. SQL form: UNDEFINED_FALLBACK_CTES; keep the two in step.
    """
    def pick(pairs):
        groups = {}
        for label, score in pairs:
            label = (label or '').strip().lower()
            if not label or label in _NON_MEANINGFUL_LABELS:
                continue
            n, best = groups.get(label, (0, -1.0))
            groups[label] = (n + 1, max(best, score if score is not None else -1.0))
        if not groups:
            return None
        label, (_n, best) = max(groups.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[0]))
        return label, (best if best >= 0 else None)

    frames = list(frames)
    tier1 = []
    for f in frames:
        if not f.base_label or f.base_label.strip().lower() == AI_UNDEFINED_LABEL:
            tier1.append((f.top1_label, f.top1_score))
        else:
            tier1.append((f.base_label, f.base_score))
    return pick(tier1) or pick((f.top1_label, f.top1_score) for f in frames)


#: SQL form of undefined_hint_fallback for many series at once. Expects a CTE
#: ``win`` (observation_id, model_id, species_id, is_undefined): the winning
#: (model, species) of each series. Defines ``win_eff`` (observation_id,
#: species_id): the winner's species, or for an unmapped 'undefined' winner the
#: species of the fallback label (NULL when that label has none). Used by the
#: /identify AI filter and its list counts, so they agree with the hint.
UNDEFINED_FALLBACK_CTES = """
    win_eff AS (
        -- Correlated subquery, evaluated only for unmapped 'undefined' winners
        -- (~3k of ~120k series): with `win` read once it is streamed, not
        -- materialised (a join version cost +250 ms on prod, 2026-12-09).
        -- Each frame gives two rows in one pass: tier 1 (base label, or top-1
        -- when the base label is 'undefined') and tier 2 (top-1).
        SELECT win.observation_id,
               CASE WHEN win.species_id IS NULL AND win.is_undefined THEN (
                   SELECT lm.species_id
                   FROM (
                       SELECT v.tier, lower(btrim(v.label)) AS label,
                              COUNT(*) AS n, MAX(v.score) AS best
                       FROM ai_predictions ap
                       CROSS JOIN LATERAL (VALUES
                           (1, CASE WHEN ap.base_label IS NULL
                                      OR lower(btrim(ap.base_label)) IN ('', 'undefined')
                                    THEN ap.top1_label ELSE ap.base_label END,
                               CASE WHEN ap.base_label IS NULL
                                      OR lower(btrim(ap.base_label)) IN ('', 'undefined')
                                    THEN ap.top1_score ELSE ap.base_score END),
                           (2, ap.top1_label, ap.top1_score)
                       ) AS v(tier, label, score)
                       WHERE ap.observation_id = win.observation_id
                         AND ap.model_id = win.model_id
                       GROUP BY v.tier, lower(btrim(v.label))
                   ) g
                   LEFT JOIN ai_label_map lm ON lm.label = g.label
                   WHERE g.label IS NOT NULL AND g.label NOT IN ('', 'undefined', 'empty')
                   ORDER BY g.tier, g.n DESC, g.best DESC NULLS LAST, g.label DESC
                   LIMIT 1)
               ELSE win.species_id END AS species_id
        FROM win
    )"""

#: is_undefined column for an ``agg`` grouped by (observation, model, species).
#: Plain equality, no lower(): stored labels are lower-case and trimmed (all
#: 843k rows on 2026-12-09), and lower() on every row cost ~100 ms.
UNDEFINED_AGG_SQL = "bool_or(ap.prediction_label = 'undefined')"


def _ai_box_coords(bbox):
    """(x1, y1, x2, y2) of a stored bbox_json, or None when there is no box.

    DeepFaune writes the best detector box in pixels of the file it classified
    (the 960 px thumbnail in practice), and (0, 0, 0, 0) when it found nothing:
    those, and anything malformed or degenerate, are not boxes.
    """
    if not isinstance(bbox, dict):
        return None
    try:
        x1, y1, x2, y2 = (float(bbox[k]) for k in ('x1', 'y1', 'x2', 'y2'))
    except (KeyError, TypeError, ValueError):
        return None
    if not (x2 > x1 and y2 > y1) or min(x1, y1) < 0:
        return None
    return x1, y1, x2, y2


def ai_boxes_from_rows(rows, names):
    """Boxes to draw on /identify, keyed by photo id (as a string, for JSON).

    ``rows``: predictions of one model, each with photo_id, bbox_json,
    base_label, base_score, top1_label. ``names``: raw label → display name.
    The caption is the per-photo classifier answer and its score (the box is
    one frame, so the series answer would be the wrong thing to print on it);
    below the threshold DeepFaune says 'undefined', then its top-1 is shown.
    """
    out = {}
    for r in rows:
        coords = _ai_box_coords(r.bbox_json)
        if coords is None:
            continue
        label = r.base_label
        if not label or label == AI_UNDEFINED_LABEL:
            label = r.top1_label or label
        out[str(r.photo_id)] = {
            'x1': coords[0], 'y1': coords[1], 'x2': coords[2], 'y2': coords[3],
            'label': names.get(label.strip().lower(), label) if label else None,
            'score': r.base_score,
        }
    return out


def get_observation_ai_boxes(observation_id: int, model_id: int,
                             lang_code: str = 'uk') -> dict:
    """Detector boxes of one series from one model (the winning one), see ai_boxes_from_rows."""
    from sqlalchemy import bindparam
    from .models import AIPrediction

    sess = get_ct_session()
    rows = (sess.query(AIPrediction.photo_id, AIPrediction.bbox_json,
                       AIPrediction.base_label, AIPrediction.base_score,
                       AIPrediction.top1_label)
            .filter(AIPrediction.observation_id == observation_id,
                    AIPrediction.model_id == model_id,
                    AIPrediction.bbox_json.isnot(None))
            .all())
    rows = [r for r in rows if _ai_box_coords(r.bbox_json) is not None]
    if not rows:
        return {}

    labels = sorted({l.strip().lower() for r in rows
                     for l in (r.base_label, r.top1_label) if l})
    names = {}
    if labels:
        stmt = text("""
            SELECT m.label, s.common_name_ua, s.common_name_en, s.scientific_name
            FROM ai_label_map m JOIN species s ON s.id = m.species_id
            WHERE m.label IN :labels
        """).bindparams(bindparam('labels', expanding=True))
        for m in sess.execute(stmt, {'labels': labels}):
            if lang_code == 'en':
                name = m.common_name_en or m.common_name_ua
            else:
                name = m.common_name_ua or m.common_name_en
            names[m.label] = name or m.scientific_name or m.label
    return ai_boxes_from_rows(rows, names)


#: Group filters offered on /identify alongside the individual species.
#: Values travel in the same ``ai_species_id`` query parameter, which is why
#: they are strings that cannot be confused with a numeric id.
AI_GROUP_NOT_EMPTY = 'not_empty'
AI_GROUP_ANIMALS = 'animals'
AI_GROUP_FILTERS = (AI_GROUP_NOT_EMPTY, AI_GROUP_ANIMALS)

#: DeepFaune labels that are not an animal. Stored in ``species`` with negative
#: ids alongside the real taxa, and distinguishable by having no ``kingdom`` —
#: that is the rule used below, rather than a hard-coded list of ids, so a label
#: added by a future model is classified correctly without touching this file.
#:
#: ``Homo sapiens`` is the exception: taxonomically an animal, but not what a
#: wildlife survey is looking for, so "animals only" excludes it explicitly.
AI_NON_ANIMAL_SCIENTIFIC_NAME = 'Homo sapiens'
AI_EMPTY_SCIENTIFIC_NAME = 'empty'


def _winning_prediction_subq():
    """One row per series: the prediction of the most accurate model.

    A series can carry predictions from several models (DF+MDS plus an imported
    MDR run). Only the most accurate one counts as the winner, so the /identify
    filter shows exactly the series the species reference lists. Tie-break on
    the newer model id keeps the choice deterministic — without it the winner
    depends on the plan, and the same filter can return different series twice
    in a row.
    """
    from sqlalchemy import Integer, column

    # Same rule as SERIES_PICK_ORDER_SQL: frames counted per species first,
    # so a series is not 'empty' because one arbitrary frame was. An unmapped
    # 'undefined' winner takes the hint's fallback species (2026-12-09), so
    # the filter lists the series under the species the hint names.
    sql = text(f"""
        WITH agg AS (
            SELECT ap.observation_id, ap.model_id, ap.prediction_species_id,
                   COUNT(*) AS n_frames, MAX(ap.prediction_score) AS best_score,
                   {UNDEFINED_AGG_SQL} AS is_undefined
            FROM ai_predictions ap
            GROUP BY ap.observation_id, ap.model_id, ap.prediction_species_id
        ),
        win AS (
            SELECT DISTINCT ON (agg.observation_id)
                   agg.observation_id, agg.model_id,
                   agg.prediction_species_id AS species_id, agg.is_undefined
            FROM agg
            JOIN ai_models m ON m.id = agg.model_id
            LEFT JOIN ai_model_levels lvl ON lvl.id = m.level_id
            ORDER BY agg.observation_id, {SERIES_PICK_ORDER_SQL}
        ),
        {UNDEFINED_FALLBACK_CTES}
        SELECT observation_id, species_id FROM win_eff
    """).columns(column('observation_id', Integer), column('species_id', Integer))
    return sql.subquery('ai_win')


def observations_subq_for_ai_group(group: str):
    """select(observation_id) for a group filter rather than a single species.

    ``not_empty`` — anything the winning model did label, minus the empty frames;
                    a label with no species counts too (2026-12-08).
    ``animals``   — the same, minus vehicles, motorbikes, quad bikes, people and
                    "not identifiable"; i.e. what a survey actually wants to see.

    Both are expressed through the taxonomy (``kingdom``), not through a list of
    ids, because the list of DeepFaune labels grows with each model version and a
    hard-coded list silently misclassifies whatever was added last.
    """
    from sqlalchemy import or_, select
    from .models import Species

    if group not in AI_GROUP_FILTERS:
        raise ValueError(f'unknown AI group filter: {group!r}')

    win = _winning_prediction_subq()
    if group == AI_GROUP_NOT_EMPTY:
        # Everything the AI did not call empty, labels with no species included
        # (2026-12-08): "Будь-який" - "Пусто" = "Не пусто". A series with no
        # prediction at all is not here: the AI gave no answer.
        return select(win.c.observation_id).outerjoin(
            Species, Species.id == win.c.species_id
        ).where(or_(win.c.species_id.is_(None),
                    Species.scientific_name != AI_EMPTY_SCIENTIFIC_NAME))

    return select(win.c.observation_id).join(
        Species, Species.id == win.c.species_id
    ).where(
        Species.scientific_name != AI_EMPTY_SCIENTIFIC_NAME,
        Species.kingdom == 'Animalia',
        Species.scientific_name != AI_NON_ANIMAL_SCIENTIFIC_NAME,
    )


def observations_subq_for_ai_filter(value):
    """Dispatch the ``ai_species_id`` parameter to the right subquery.

    The parameter carries either a numeric species id or one of
    ``AI_GROUP_FILTERS``, so callers do not have to know which is which.
    Returns None for anything unrecognised, which the routes treat as "no AI
    filter" — an unparseable filter must not silently narrow the queue to
    nothing.
    """
    if value is None or value == '':
        return None
    if isinstance(value, str) and value in AI_GROUP_FILTERS:
        return observations_subq_for_ai_group(value)
    try:
        return observations_subq_for_ai_species(int(value))
    except (TypeError, ValueError):
        return None


def observations_subq_for_ai_species(ai_species_id: int):
    """SQLAlchemy select(observation_id) for series where the WINNING prediction
    (model with the highest accuracy_rank, tie-break — newer model.id) identified
    species ai_species_id.

    Consistent with get_species_with_ai_predictions / get_observation_ai_prediction:
    if a series has predictions from multiple models (DF+MDS + imported MDR),
    only the most accurate one is considered the "winner" — so the AI filter on
    /identify shows exactly the series listed in the species reference."""
    from sqlalchemy import select

    win = _winning_prediction_subq()
    return select(win.c.observation_id).where(win.c.species_id == ai_species_id)


def ai_filter_predicate(observation_id_col, ai_subq):
    """WHERE clause "this series is in the AI filter", planned as a hash lookup.

    A bare ``id IN (ai_subq)`` is pulled up into a semi-join, and Postgres
    estimates ai_subq at ONE row (DISTINCT ON over an aggregate, then a CASE
    filter: no statistics reach it). It then picks a nested loop that compares
    every pending series with every row of the list: 13k series x 95k "empty"
    series = 366M comparisons, 11 s per /identify request for institution 18
    (production, 2026-12-10). COALESCE keeps the sublink from being pulled up,
    so it runs once as a hashed SubPlan: 0.56 s for the same request.
    """
    from sqlalchemy import false, func

    return func.coalesce(observation_id_col.in_(ai_subq), false())
