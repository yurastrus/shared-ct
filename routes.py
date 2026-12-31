# SPDX-License-Identifier: AGPL-3.0-only
from flask import render_template, g, flash, redirect, url_for, jsonify, request, current_app, send_from_directory, abort, Response
from datetime import datetime, date, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from dateutil.relativedelta import relativedelta
from flask_login import login_required, current_user
from app.camera_traps.domain import _, _l
from sqlalchemy import func, distinct, extract, select, text, or_, case, cast, Date, bindparam
from sqlalchemy.exc import SQLAlchemyError, IntegrityError
import io
import csv
import json
import os
from functools import lru_cache

from . import camera_traps_bp
from .forms import UploadForm, IdentificationForm
from .background_tasks import cleanup_old_photos
from .utils import (process_photo_batch, check_consensus_for_observation,
                    reopen_observation, return_for_identification, calculate_total_effort, get_institution_filter,
                    can_view_photo_file, can_access_location, sort_series_photos)
from .database import get_ct_session, close_ct_session
from .models import Location, Species, Photo, Observation, Identification, BehaviorType, Biotope, SpeciesYearlyTrend, SpeciesTrendTest, LocationMonthlyActivity, UploadBatch
from .models import ServiceVisit, BatteryType, VisitPurpose, LocationStats, location_institutions, identification_behaviors, location_biotopes
from .models import Deployment, LocationMergeLog, TerritoryCentroid
from .models import CameraTimestampProfile
from app.models import User, Institution
from .decorators import role_required
from . import access as ct_access
from . import coord_quality
from .coord_privacy import CoordView
from .data_export import get_ct_occurrence_data, _build_qc_exclusion_cond
from .daily_analytics import fetch_raw_daily_data, calculate_activity_curve, generate_csv_export, calculate_overlap_matrix
from .activity_heatmap import fetch_heatmap_data, fetch_date_range
from .validity import (valid_location_id_subquery, VALID_LOCATION_SQL,
                       MIN_VALID_CAPTURE_YEAR, plausible_years)
from .consensus import consensus_ctes, tally_votes, accepted_species, voters_to_outvote
from . import gallery as ct_gallery
from .service_forecast import forecast_service, INACTIVE_PURPOSE_IDS
from .service_plan import load_service_plan as load_ct_service_plan
from . import deployment_photos

#
# --- MODULE STATIC FILES ---
#
@camera_traps_bp.route('/ct-static/<path:filename>')
def serve_ct_static(lang_code, filename):
    static_dir = os.path.join(os.path.dirname(__file__), 'static')
    return send_from_directory(static_dir, filename)


#
# --- MODULE START PAGE (card hub) ---
#
@camera_traps_bp.route('/')
def overview(lang_code):
    """Module start page with entry cards for all sections."""
    # Cards are rendered based on the user's role
    if current_user.is_authenticated:
        can_identify = current_user.has_role('ct_verifier')
        # Manager cards only for someone who manages at least one institution
        # here; a manager role without any managed institution has nothing to do.
        can_upload   = ct_access.manages_any(current_user)
        can_manage   = can_upload
        is_admin     = current_user.has_role('admin')
        # Export card only for someone who can export at least one institution
        # (same rule as the PAM hub): the analyst role alone, e.g. while the data
        # agreement is unsigned, leaves nothing to download.
        can_export   = is_admin or (current_user.has_role('analyst')
                                    and bool(ct_access.export_institution_ids(current_user)))
    else:
        can_identify = can_upload = can_manage = can_export = is_admin = False

    from .report_routes import can_open_report
    return render_template(
        'overview.html',
        can_report=can_open_report(current_user),
        can_identify=can_identify,
        can_upload=can_upload,
        can_manage=can_manage,
        can_export=can_export,
        is_admin=is_admin,
    )


#
# --- ADMIN PANEL (technical actions) ---
#
@camera_traps_bp.route('/admin')
@login_required
@role_required('admin')
def admin_panel(lang_code):
    """Admin panel page: recalculate analytics, clean photos, etc."""
    from .ai_runner import (
        is_ai_available, get_recent_requests, get_active_model,
        get_classification_stats,
    )

    ai_available   = is_ai_available()
    ai_max_per_run = (
        current_app.config.get('CAMERA_TRAP_CONFIG', {})
        .get('AI_RUNNER', {})
        .get('MAX_PER_RUN', 100)
    )

    ai_recent = []
    ai_model  = None
    ai_stats  = {'classified': 0, 'remaining': 0}
    if ai_available:
        try:
            ai_recent = get_recent_requests(limit=5)
            ai_model  = get_active_model()
            ai_stats  = get_classification_stats()
        except Exception as e:
            current_app.logger.warning(f"AI: cannot load admin status: {e}")
        finally:
            close_ct_session()

    # Storage and batch health metrics (both functions manage their own ct-session
    # and close it in their own finally; get_cleanup_statistics may raise an
    # exception, get_batch_statistics returns {} — catching both cases).
    storage_stats = {}
    batch_stats = {}
    disk_usage = {}
    try:
        from .background_tasks import (
            get_cleanup_statistics, get_batch_statistics, get_storage_disk_usage,
        )
        storage_stats = get_cleanup_statistics() or {}
        batch_stats = get_batch_statistics() or {}
        disk_usage = get_storage_disk_usage() or {}
    except Exception as e:
        current_app.logger.warning(f"CT admin: cannot load storage/batch stats: {e}")

    # Counter of series flagged for re-review (Idea 6) — badge.
    flagged_count = 0
    ct_session = get_ct_session()
    try:
        flagged_count = ct_session.query(func.count(Observation.id)).filter(
            Observation.flagged.is_(True)
        ).scalar() or 0
    except Exception as e:
        current_app.logger.warning(f"CT admin: cannot load flagged count: {e}")
    finally:
        close_ct_session()

    # Biotope auto-assignment (landcover → biotope). The button is only usable
    # when Earth Engine is available (package + service-account key); otherwise
    # the whole section renders disabled. The class→biotope mapping itself is
    # managed directly in the DB (biotope_landcover_map), not in this UI. This is
    # best-effort: any failure leaves the section hidden rather than breaking the
    # admin page.
    gee_available = False
    try:
        from .biotope_autoassign import (
            gee_landcover_available, DEFAULT_RADIUS_M, DEFAULT_TOP_N,
        )
        gee_available = gee_landcover_available()
    except Exception as e:
        current_app.logger.warning(f"CT admin: cannot load biotope auto-assign context: {e}")
        DEFAULT_RADIUS_M, DEFAULT_TOP_N = 100, 3

    return render_template(
        'admin.html',
        ai_available=ai_available,
        ai_max_per_run=ai_max_per_run,
        ai_recent=ai_recent,
        ai_model=ai_model,
        ai_stats=ai_stats,
        storage_stats=storage_stats,
        batch_stats=batch_stats,
        disk_usage=disk_usage,
        flagged_count=flagged_count,
        gee_available=gee_available,
        biotope_autoassign_radius=DEFAULT_RADIUS_M,
        biotope_autoassign_top_n=DEFAULT_TOP_N,
    )


@camera_traps_bp.route('/admin/ai/pause-status', methods=['GET'])
@login_required
@role_required('admin')
def admin_ai_pause_status(lang_code):
    """Live AI-pause state for the admin indicator (polled ~every 30 s).
    Lightweight single-row read; always 200 with a JSON body so the client JS
    can render 'unknown' on any backend hiccup."""
    from .ai_runner import get_ai_pause_status
    try:
        return jsonify(get_ai_pause_status()), 200
    except Exception as e:
        current_app.logger.warning(f"AI pause-status: {e}")
        return jsonify({'paused': False, 'reason': None, 'seconds_left': None}), 200


# Store the author in a header inside the existing flag_note text column.
_FLAG_AUTHOR_PREFIX = 'ct-flag-author-v1:'


def species_label(species_id, species, lang):
    """Name of an identification's species for display.

    The service categories with long-standing translations keep them; any
    other species, real (> 0) or a general category such as "Bird" (-18) or
    "Not identifiable" (-6), takes its name from the species reference.
    (Until 2026-11-29 the photo viewer showed every negative id except -1 as
    "Other species", so a "Bird" vote read as "Other species".)
    """
    fixed = {
        -1: _('Пусто (немає тварин)'),
        -2: _('Інший вид'),
        -3: _('Автомобіль'),
        -4: _('Мотоцикл'),
        -5: _('Людина'),
    }
    if species_id in fixed:
        return fixed[species_id]
    if species is None:
        return _('Невідомо')
    name = species.common_name_en if lang == 'en' else species.common_name_ua
    return name or species.scientific_name


def _split_flag_note(value):
    """Read the author and comment, including older plain-text comments."""
    if value and value.startswith(_FLAG_AUTHOR_PREFIX):
        header, separator, note = value.partition('\n')
        if separator:
            try:
                author = json.loads(header.removeprefix(_FLAG_AUTHOR_PREFIX))
            except ValueError:
                pass
            else:
                if isinstance(author, str) and author:
                    return author, note or None
    return None, value


@camera_traps_bp.route('/observation/<int:obs_id>/flag', methods=['POST'])
@login_required
@role_required('ct_verifier')
def flag_observation(lang_code, obs_id):
    """Flag a series for re-review (Idea 6). note is optional.

    Answers JSON to a script that asks for it (gallery), otherwise redirects.
    """
    wants_json = request.accept_mimetypes.best == 'application/json'
    ct_session = get_ct_session()
    try:
        obs = ct_session.query(Observation).get(obs_id)
        # obs_id is client-supplied: only a series the user may see.
        if not obs or not _can_access_observation(ct_session, obs):
            if wants_json:
                return jsonify({'success': False, 'error': _('Серію не знайдено.')}), 404
            flash(_('Серію не знайдено.'), 'danger')
        else:
            obs.flagged = True
            note = (request.form.get('note') or '').strip()
            author = json.dumps(current_user.username, ensure_ascii=False)
            obs.flag_note = f'{_FLAG_AUTHOR_PREFIX}{author}\n{note}'
            ct_session.commit()
            if wants_json:
                return jsonify({'success': True,
                                'message': _('Серію позначено на повторний розгляд.')})
            flash(_('Серію позначено на повторний розгляд.'), 'success')
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error flagging observation {obs_id}: {e}")
        if wants_json:
            return jsonify({'success': False, 'error': _('Помилка позначення серії.')}), 500
        flash(_('Помилка позначення серії.'), 'danger')
    finally:
        close_ct_session()
    return redirect(request.referrer or url_for('camera_traps.dashboard', lang_code=g.lang_code))


@camera_traps_bp.route('/observation/<int:obs_id>/unflag', methods=['POST'])
@login_required
@role_required('admin')
def unflag_observation(lang_code, obs_id):
    """Remove the re-review flag (Idea 6). Admin only: while the flag is on,
    the nightly cleanup keeps the series' photos, so removing it decides
    whether they may be deleted."""
    ct_session = get_ct_session()
    try:
        obs = ct_session.query(Observation).get(obs_id)
        if not obs:
            flash(_('Серію не знайдено.'), 'danger')
        else:
            obs.flagged = False
            obs.flag_note = None
            ct_session.commit()
            flash(_('Позначку знято.'), 'success')
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error unflagging observation {obs_id}: {e}")
        flash(_('Помилка зняття позначки.'), 'danger')
    finally:
        close_ct_session()
    return redirect(request.referrer or url_for('camera_traps.dashboard', lang_code=g.lang_code))


@camera_traps_bp.route('/observation/<int:obs_id>/return', methods=['POST'])
@login_required
@role_required('admin')
def return_observation(lang_code, obs_id):
    """Return a series for identification: it needs more people to close."""
    ct_session = get_ct_session()
    try:
        obs = ct_session.query(Observation).get(obs_id)
        if not obs:
            flash(_('Серію не знайдено.'), 'danger')
        else:
            note = obs.flag_note
            needed = return_for_identification(obs, ct_session)
            if needed is None:
                flash(_('Фото цієї серії вже видалено, повернути її не можна.'), 'danger')
            else:
                ct_session.commit()
                current_app.logger.info(
                    f"Observation {obs_id} returned for identification by "
                    f"{current_user.username}, closes from {needed} voters; flag: {note!r}")
                flash(_('Серію повернуто на визначення. Вона завершиться, коли її '
                        'визначать щонайменше %(n)s людей (разом із попередніми).',
                        n=needed), 'success')
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error returning observation {obs_id}: {e}")
        flash(_('Помилка повернення серії.'), 'danger')
    finally:
        close_ct_session()
    return redirect(url_for('camera_traps.admin_flagged_list', lang_code=g.lang_code))


@camera_traps_bp.route('/admin/flagged/return-selected', methods=['POST'])
@login_required
@role_required('admin')
def return_flagged_observations(lang_code):
    """Return the ticked series of the flagged list for identification.

    ``obs_ids``: one value per ticked card. The rest keep their flags and
    comments. All or nothing, in one transaction.
    """
    ids = {int(x) for x in request.form.getlist('obs_ids')
           if x.isascii() and x.isdigit()}
    ct_session = get_ct_session()
    try:
        returned = []
        for obs in ct_session.query(Observation).filter(
                Observation.id.in_(ids), Observation.flagged.is_(True)).all():
            note = obs.flag_note
            needed = return_for_identification(obs, ct_session)
            if needed is not None:
                returned.append((obs.id, needed, note))
        ct_session.commit()
        # The comments leave the page together with the flags; the log keeps them.
        for obs_id, needed, note in returned:
            current_app.logger.info(
                f"Observation {obs_id} returned for identification by "
                f"{current_user.username} (selected list), closes from {needed} "
                f"voters; flag: {note!r}")
        if returned:
            flash(_('Повернуто на визначення серій: %(n)s.', n=len(returned)), 'success')
        else:
            flash(_('Немає серій, які можна повернути.'), 'warning')
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error returning flagged observations: {e}")
        flash(_('Помилка повернення серій.'), 'danger')
    finally:
        close_ct_session()
    return redirect(url_for('camera_traps.admin_flagged_list', lang_code=g.lang_code))


@camera_traps_bp.route('/admin/flagged')
@login_required
@role_required('admin')
def admin_flagged_list(lang_code):
    """List of series flagged for re-review (Idea 6, admin)."""
    ct_session = get_ct_session()
    try:
        flagged = (
            ct_session.query(Observation)
            .filter(Observation.flagged.is_(True))
            .order_by(Observation.series_start_time.desc())
            .all()
        )
        votes = {}
        for obs_id, user_id, species_id, quantity in ct_session.query(
                Photo.observation_id, Identification.user_id,
                Identification.species_id, Identification.quantity,
        ).join(Identification, Identification.photo_id == Photo.id).filter(
                Photo.observation_id.in_([o.id for o in flagged])).distinct():
            votes.setdefault(obs_id, []).append((user_id, species_id, quantity))
        species = {s.id: s for s in ct_session.query(Species).filter(
            Species.id.in_({v[1] for vs in votes.values() for v in vs}))}
        items = []
        for obs in flagged:
            author, note = _split_flag_note(obs.flag_note)
            tally, voters = tally_votes(votes.get(obs.id, []))
            first_photo = (
                ct_session.query(Photo)
                .filter(Photo.observation_id == obs.id)
                .order_by(Photo.captured_at, Photo.original_filename, Photo.id)
                .first()
            )
            items.append({
                'id': obs.id,
                'location_name': obs.location.name if obs.location else '',
                'series_start_time': obs.series_start_time,
                'flag_note': note,
                'flag_author': author,
                'thumb_id': first_photo.id if first_photo else None,
                # "Fox 2, Badger 1": what people answered, most votes first
                'answers': [(_gallery_species_name(species.get(sp)), count) for sp, (count, _q)
                            in sorted(tally.items(), key=lambda kv: -kv[1][0])],
                'can_return': obs.status in ('completed', 'pending'),
                'new_voters': voters_to_outvote(tally, voters) - voters,
            })
        return render_template('flagged_list.html', items=items)
    finally:
        close_ct_session()


@camera_traps_bp.route('/admin/ai/accuracy')
@login_required
@role_required('admin')
def ai_calibration(lang_code):
    """AI calibration dashboard: per-species accuracy on verified series.

    Based on ai_predictions.was_correct (Idea 4), recorded at the time of
    consensus, counted per series (one AI answer per series). ?min=N —
    minimum sample size (series) per species (default 1, because
    verified AI series are still scarce; reliability is visible in the 'sample'
    column).
    """
    from .database import get_ct_engine

    min_samples = request.args.get('min', default=1, type=int)
    if min_samples < 1:
        min_samples = 1

    rows_data = []
    try:
        engine = get_ct_engine()
        with engine.connect() as conn:
            # One sample per SERIES, not per frame (owner, 2026-11-19): the
            # series' AI answer is picked by the shared rule
            # (ai_runner.SERIES_PICK_ORDER_SQL) and scored against consensus.
            # Per frame, the empty frames before and after a bear counted as
            # AI errors although they really are empty. was_correct is the
            # same on every frame of one (series, model, species), so
            # bool_or just reads it; the score is that species' best frame.
            from .ai_runner import SERIES_PICK_ORDER_SQL
            rows = conn.execute(text(f"""
                WITH agg AS (
                    SELECT p.observation_id, p.model_id, p.prediction_species_id,
                           COUNT(*) AS n_frames,
                           MAX(p.prediction_score) AS best_score,
                           BOOL_OR(p.was_correct) AS correct
                    FROM ai_predictions p
                    -- One pass (an IN over the verified series read the table
                    -- twice, ~470 ms on prod; this ~280 ms). was_correct is
                    -- set on every species-mapped frame of a verified series;
                    -- unmapped labels never get it but still compete in the
                    -- pick, so they stay in. Unverified series end up with
                    -- correct NULL and drop out below.
                    WHERE p.was_correct IS NOT NULL
                       OR p.prediction_species_id IS NULL
                    GROUP BY p.observation_id, p.model_id, p.prediction_species_id
                ),
                win AS (
                    SELECT DISTINCT ON (agg.observation_id)
                           agg.prediction_species_id, agg.best_score, agg.correct
                    FROM agg
                    JOIN ai_models m ON m.id = agg.model_id
                    LEFT JOIN ai_model_levels lvl ON lvl.id = m.level_id
                    ORDER BY agg.observation_id, {SERIES_PICK_ORDER_SQL}
                ),
                per_species AS (
                    SELECT prediction_species_id AS species_id,
                           COUNT(*) AS total,
                           COUNT(*) FILTER (WHERE correct) AS correct,
                           AVG(best_score) FILTER (WHERE correct) AS mean_score_correct,
                           AVG(best_score) FILTER (WHERE correct = FALSE) AS mean_score_wrong
                    FROM win
                    WHERE correct IS NOT NULL
                    GROUP BY prediction_species_id
                    HAVING COUNT(*) >= :min_samples
                )
                SELECT ps.species_id, s.scientific_name, s.common_name_ua,
                       s.common_name_en, ps.total, ps.correct,
                       ps.mean_score_correct, ps.mean_score_wrong
                FROM per_species ps
                JOIN species s ON s.id = ps.species_id
                ORDER BY ps.total DESC, ps.correct DESC, ps.species_id
            """), {'min_samples': min_samples}).mappings().fetchall()

        for r in rows:
            total = r['total'] or 0
            correct = r['correct'] or 0
            name = r['scientific_name']
            if lang_code == 'uk' and r['common_name_ua']:
                name = f"{r['common_name_ua']} ({r['scientific_name']})"
            elif lang_code == 'en' and r['common_name_en']:
                name = f"{r['common_name_en']} ({r['scientific_name']})"
            rows_data.append({
                'species_name': name,
                'total': total,
                'correct': correct,
                'accuracy': round(correct / total * 100, 1) if total else 0.0,
                'mean_score_correct': (round(r['mean_score_correct'], 3)
                                       if r['mean_score_correct'] is not None else None),
                'mean_score_wrong': (round(r['mean_score_wrong'], 3)
                                     if r['mean_score_wrong'] is not None else None),
            })
    except Exception as e:
        current_app.logger.warning(f"AI calibration query failed: {e}")

    return render_template('ai_calibration.html',
                           rows=rows_data, min_samples=min_samples)


@camera_traps_bp.route('/admin/ai/run', methods=['POST'])
@login_required
@role_required('admin')
def admin_ai_run(lang_code):
    """Create a request in ai_run_queue. The worker (cron) will pick it up within 2–3 min."""
    from .ai_runner import is_ai_available, request_run

    if not is_ai_available():
        flash(_('AI-класифікатор не доступний.'), 'danger')
        return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))

    # Validate N
    try:
        n = int(request.form.get('n_observations', 100))
    except (TypeError, ValueError):
        flash(_('Некоректна кількість серій.'), 'danger')
        return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))

    max_per_run = (
        current_app.config.get('CAMERA_TRAP_CONFIG', {})
        .get('AI_RUNNER', {})
        .get('MAX_PER_RUN', 100)
    )
    upper_bound = max_per_run * 5   # up to 5× the nightly limit for a single run
    if not (1 <= n <= upper_bound):
        flash(
            _('Кількість серій має бути від 1 до %(max)d.') % {'max': upper_bound},
            'danger',
        )
        return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))

    try:
        req = request_run(user_id=current_user.id, n_observations=n)
        flash(
            _('Запит №%(id)d додано в чергу. Worker оброблятиме до %(n)d серій. '
              'Перевір статус нижче через 1-3 хвилини.') % {'id': req.id, 'n': n},
            'success',
        )
    except Exception as e:
        current_app.logger.error(f"AI: failed to create run request: {e}", exc_info=True)
        flash(_('Помилка створення запиту. Перевір логи сервера.'), 'danger')
    finally:
        close_ct_session()

    return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))


#
# --- ANALYTICS DASHBOARD ---
#
# `locations=` on the dashboard has THREE states, not two:
#   ''      — no location filter at all: every accessible location, including
#             ones added after the URL was bookmarked;
#   'none'  — the user deselected every marker: no locations;
#   '1,2,3' — exactly these.
# Without the sentinel the first two are the same string, which had two
# consequences: deselecting every marker showed ALL data, and the page spelled
# out all ~900 ids in the query string just to be able to say "all" — a ~5 kB
# URL that also froze the location set into every bookmark.
NO_LOCATIONS_SENTINEL_ID = -1


def parse_location_ids(raw):
    """Parse the dashboard `locations` parameter into a list of ids.

    Returns [] for "no filter" and [NO_LOCATIONS_SENTINEL_ID] for an explicit
    empty selection — an id no row can carry, so it narrows every downstream
    query to nothing without each of them having to know about the sentinel.
    """
    raw = (raw or '').strip()
    if raw.lower() == 'none':
        return [NO_LOCATIONS_SENTINEL_ID]
    return [int(i) for i in raw.split(',') if i.isdigit()]


@camera_traps_bp.route('/dashboard')
def dashboard(lang_code):
    """Render the dashboard with main statistics, FILTERED BY DATE, LOCATIONS AND BIOTOPES."""
    ct_session = get_ct_session()
    try:

        # Dates
        start_date_str = request.args.get('start_date', '2020-08-01')
        end_date_str = request.args.get('end_date', date.today().strftime('%Y-%m-%d'))
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            start_date_str, end_date_str = '2020-08-01', date.today().strftime('%Y-%m-%d')
            start_date, end_date = datetime.strptime(start_date_str, '%Y-%m-%d').date(), date.today()
        
        # Locations and Biotopes
        biotope_ids_str_list = request.args.getlist('biotopes')
        # Convert lists of strings to lists of integers
        biotope_ids = [int(id) for id in biotope_ids_str_list if id.isdigit()]
        location_ids = parse_location_ids(request.args.get('locations', ''))

        # QC exclusion filter (opt-in). Only authenticated users may apply it;
        # for anonymous users the parameter is ignored so it cannot be forced
        # via a hand-crafted URL. Validation happens inside the whitelist helper.
        qc_exclude = (
            [f for f in request.args.get('qc_exclude', '').split(',') if f]
            if current_user.is_authenticated else []
        )
        # ORM queries join the Observation model → table alias 'observations'.
        qc_cond = _build_qc_exclusion_cond(qc_exclude, obs_alias='observations')

        # Fetch biotope list to pass to the template
        biotopes_list = ct_session.query(Biotope).order_by(Biotope.name_ua).all()

        user_inst_ids = ct_access.allowed_institution_ids(current_user)
        is_admin = current_user.is_authenticated and current_user.has_role('admin')

        # Combined "Institution / Ecoregion" filter (same as on the species-dashboard).
        institutions_list = get_accessible_institutions(is_admin)
        ecoregions = build_ecoregions(institutions_list, g.lang_code)
        selected_scope, selected_inst_ids = resolve_scope(
            request.args.get('scope', ''), institutions_list,
            current_app.config['CAMERA_TRAP_CONFIG'].get('CT_DEFAULT_SCOPE', ''))

        # Pass table_alias='locations' (no .replace needed)
        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=selected_inst_ids, table_alias='locations'
        )
        inst_condition_orm = text(inst_condition)

        # Resolved institution IDs for the map/chart API (JS passes them as institution_id).
        effective_inst_ids = [i for i in (selected_inst_ids or []) if i > 0]

        # The seven counters below used to be seven independent statements, each
        # rebuilding the same joins and filters, so page latency was their sum.
        # They are now grouped by the base they actually share. Measured on prod
        # before the change; the grouping follows the measurements, not tidiness:
        #   1/2/6 (photos ⋈ observations ⋈ locations)       −47 % … −67 %
        #   3/4   (the same plus identifications)           −45 % … −48 %
        #   5, 7  left alone: different base, different shape
        # Merging 3/4 the obvious way (two count(DISTINCT) over the join) was
        # tried first and made the wide windows 60 % SLOWER — two distinct sorts
        # over the full join. De-duplicating once in a subquery wins instead.

        def _scope(query):
            """Apply every filter the page's controls imply, in one place."""
            query = query.filter(inst_condition_orm).params(**inst_params)
            if location_ids:
                query = query.filter(Location.id.in_(location_ids))
            if biotope_ids:
                # A location can carry up to six biotopes (314 of 914 do on
                # prod), so joining location_biotopes multiplied every row: with
                # a three-biotope filter the photo counter read 1,504,083
                # instead of 808,460. Membership test, not a join.
                query = query.filter(Location.id.in_(
                    select(location_biotopes.c.location_id).where(
                        location_biotopes.c.biotope_id.in_(biotope_ids))))
            # Every query below already joins Location, so the validity rule can
            # be read off the joined row instead of re-running
            # valid_location_id_subquery() as a second scan of the table. Same
            # rule, one scan less per counter.
            query = query.filter(Location.is_valid.is_(True))
            if qc_cond:
                query = query.filter(text(qc_cond))
            return query

        # 1, 2, 6 — photos, locations, capture days. One pass, three aggregates.
        photo_stats = _scope(
            ct_session.query(
                func.count(Photo.id),
                func.count(distinct(Observation.location_id)),
                func.count(func.distinct(func.date(Photo.captured_at))),
            ).join(Observation, Photo.observation_id == Observation.id)
            .join(Location, Observation.location_id == Location.id)
            .filter(Photo.captured_at.between(start_date, end_date))
        ).one()
        total_photos = photo_stats[0] or 0
        total_locations = photo_stats[1] or 0
        unique_capture_days = photo_stats[2] or 0

        # 3, 4 — identified observations and distinct species. The inner DISTINCT
        # collapses the identifications fan-out once; counting over the result is
        # then cheap, where two count(DISTINCT) over the raw join are not.
        identified = _scope(
            ct_session.query(
                Observation.id.label('observation_id'),
                Identification.species_id.label('species_id'),
                Observation.status.in_(['completed', 'archived']).label('counts_for_species'),
            ).join(Photo, Photo.observation_id == Observation.id)
            .join(Identification, Identification.photo_id == Photo.id)
            .join(Location, Observation.location_id == Location.id)
            .filter(Photo.captured_at.between(start_date, end_date),
                    Identification.species_id > 0)
        ).distinct().subquery()

        species_stats = ct_session.query(
            func.count(distinct(identified.c.observation_id)),
            func.count(distinct(identified.c.species_id)).filter(
                identified.c.counts_for_species),
        ).one()
        total_observations = species_stats[0] or 0
        identified_species_count = species_stats[1] or 0

        # 5 — series nobody has identified yet. Anti-join over observations
        # alone, so it shares no base with the counters above.
        pending_observations = _scope(
            ct_session.query(func.count(Observation.id))
            .join(Location, Observation.location_id == Location.id)
            .filter(Observation.series_start_time.between(start_date,
                                                          end_date + timedelta(days=1)),
                    ~Observation.photos.any(Photo.identifications.any()))
        ).scalar() or 0

        # 7 — top contributors is NOT computed here. It cost 725 ms of the
        # page's ~1.9 s: an unavoidable scan of every identification in the
        # window joined to every photo in it, linear in the data and growing.
        # The panel now loads from /api/stats/top-contributors after the page
        # renders, so the numbers above appear without waiting for it.
        # --- END OF DB QUERIES ---

        stats = {
            'total_photos': total_photos,
            'total_locations': total_locations,
            'total_observations': total_observations,
            'identified_species_count': identified_species_count,
            'pending_observations': pending_observations,
            'unique_capture_days': unique_capture_days,
        }
        
        return render_template('dashboard.html',
                             stats=stats,
                             start_date=start_date_str,
                             end_date=end_date_str,
                             biotopes=biotopes_list,
                             selected_locations=request.args.get('locations', ''),
                             selected_biotopes=biotope_ids,
                             institutions=institutions_list,
                             ecoregions=ecoregions,
                             selected_scope=selected_scope,
                             effective_inst_ids=effective_inst_ids,
                             qc_exclude=qc_exclude,
                             is_admin=is_admin)

    except Exception as e:
        current_app.logger.error(f"Error in dashboard: {str(e)}")
        stats = {'total_photos': 0, 'total_locations': 0, 'total_identifications': 0, 'identified_species_count': 0}
        flash(_('Помилка завантаження статистики.'), 'warning')
        return render_template('dashboard.html', stats=stats, start_date='2020-08-01', end_date=date.today().strftime('%Y-%m-%d'), biotopes=[], selected_locations='', selected_biotopes=[], institutions=[], ecoregions={}, selected_scope='global:', effective_inst_ids=[], qc_exclude=[], is_admin=False)
    finally:
        close_ct_session()


#
# --- SHARED "INSTITUTION / ECOREGION" FILTER HELPERS ---
#
def get_accessible_institutions(is_admin):
    """Institutions within access scope: admin — all; authenticated — own; anonymous — none."""
    if is_admin:
        return Institution.query.order_by(Institution.name_uk).all()
    if current_user.is_authenticated:
        return sorted(ct_access.allowed_institutions(current_user), key=lambda i: i.name_uk or '')
    return []


def build_ecoregions(institutions, lang):
    """{ecoregion_uk: localised_name} for the given institutions."""
    ecoregions = {}
    for inst in institutions:
        if inst.ecoregion_uk:
            display = inst.ecoregion_uk if lang != 'en' else (inst.ecoregion_en or inst.ecoregion_uk)
            ecoregions[inst.ecoregion_uk] = display
    return ecoregions


def resolve_scope(scope_arg, accessible_institutions, default_scope=''):
    """
    Parse the combined `scope` filter ('institution:<id>' | 'ecoregion:<key>'
    | 'global:') into a set of institutions for get_institution_filter().

    Returns (normalized_scope, selected_inst_ids):
      - global         → (None) — no additional narrowing (all accessible);
      - institution:id → [id];
      - ecoregion:key  → list of institutions in that ecoregion (within access),
                         or [-1] if none (guaranteed empty result).

    default_scope (#49): scope applied when scope_arg is empty
    (value from CAMERA_TRAP_CONFIG['CT_DEFAULT_SCOPE']). An ecoregion default
    is ignored if it is not accessible to the user (silent fallback to global)
    so an empty page is never shown. An explicit scope_arg always takes priority.
    """
    scope_arg = (scope_arg or '').strip()
    # #49: when the URL has no scope — apply the default from config (CT_DEFAULT_SCOPE).
    # Use the ecoregion default only if it is accessible to the user; otherwise silently
    # fall back to "all" (global) so an empty page is never shown.
    if not scope_arg and default_scope:
        ds = (default_scope or '').strip()
        if ds.startswith('ecoregion:'):
            key = ds.split(':', 1)[1]
            if any(i.ecoregion_uk == key for i in accessible_institutions):
                scope_arg = ds
        elif ds:
            scope_arg = ds
    if ':' in scope_arg:
        scope_type, scope_id = scope_arg.split(':', 1)
    else:
        scope_type, scope_id = 'global', ''

    if scope_type == 'institution' and scope_id.isdigit():
        return f'institution:{scope_id}', [int(scope_id)]
    if scope_type == 'ecoregion' and scope_id:
        ids = [i.id for i in accessible_institutions if i.ecoregion_uk == scope_id]
        return f'ecoregion:{scope_id}', (ids or [-1])
    return 'global:', None


#
# --- FULL CONTRIBUTORS LIST ---
#
def query_contributor_stats(ct_session, today, inst_condition_orm, inst_params,
                            location_ids=None, biotope_ids=None, species_id=None):
    """
    Return contribution statistics per user with rolling windows anchored to
    `today`. Metric — number of unique observations (distinct observation_id)
    in which the user made an identification.

    IMPORTANT: windows are counted by IDENTIFICATION TIME (`Identification.created_at`,
    when the user processed the series), NOT by photo capture time
    (`Photo.captured_at`, when the camera recorded the animal — that may be long ago).

    Windows (rolling from `today`):
      - d_today : today
      - d_week  : last 7 days
      - d_month : last calendar month
      - d_year  : last calendar year
      - total   : all time

    Access is filtered via `inst_condition_orm`/`inst_params`
    (result of get_institution_filter), so the function does not resolve
    permissions itself. Returns a list of Rows sorted by d_week desc,
    then total desc.

    Optional `species_id` narrows results to identifications of that species only.
    """
    start_today = datetime.combine(today, datetime.min.time())
    start_week = datetime.combine(today - timedelta(days=6), datetime.min.time())
    start_month = datetime.combine(today - relativedelta(months=1), datetime.min.time())
    start_year = datetime.combine(today - relativedelta(years=1), datetime.min.time())

    def _window(threshold):
        return func.count(distinct(
            case((Identification.created_at >= threshold, Photo.observation_id))
        ))

    query = ct_session.query(
        Identification.user_id,
        _window(start_today).label('d_today'),
        _window(start_week).label('d_week'),
        _window(start_month).label('d_month'),
        _window(start_year).label('d_year'),
        func.count(distinct(Photo.observation_id)).label('total'),
    ).join(Photo, Identification.photo_id == Photo.id)\
        .join(Observation).join(Location)\
        .filter(inst_condition_orm).params(**inst_params)\
        .filter(Location.id.in_(valid_location_id_subquery()))

    if location_ids:
        query = query.filter(Location.id.in_(location_ids))
    if biotope_ids:
        query = query.join(Location.biotopes).filter(Biotope.id.in_(biotope_ids))
    if species_id:
        query = query.filter(Identification.species_id == species_id)

    # Default order is last week's activity; ties go to all-time total.
    return query.group_by(Identification.user_id)\
        .order_by(text('d_week DESC'), text('total DESC'), Identification.user_id)\
        .all()


def query_verification_forecast(ct_session, inst_condition_orm, inst_params, today):
    """Estimate days to clear the visible queue using seven complete Kyiv days."""
    kyiv = ZoneInfo('Europe/Kyiv')
    start, end = (
        datetime.combine(day, datetime.min.time(), kyiv)
        .astimezone(timezone.utc).replace(tzinfo=None)
        for day in (today - timedelta(days=7), today)
    )
    visible = (
        ct_session.query(Observation.id, Observation.status)
        .join(Location)
        .filter(inst_condition_orm, Location.id.in_(valid_location_id_subquery()))
        .params(**inst_params)
        .subquery()
    )
    remaining = ct_session.query(func.count()).select_from(visible).filter(
        visible.c.status == 'pending'
    ).scalar()
    last_votes = (
        ct_session.query(Photo.observation_id, func.max(Identification.created_at).label('last_vote'))
        .join(Photo, Photo.id == Identification.photo_id)
        .join(visible, visible.c.id == Photo.observation_id)
        .filter(visible.c.status.in_(('completed', 'archived')), Identification.created_at >= start)
        .group_by(Photo.observation_id)
        .subquery()
    )
    completed = ct_session.query(func.count()).select_from(last_votes).filter(
        last_votes.c.last_vote < end
    ).scalar()
    days = (remaining * 7 + completed - 1) // completed if completed else None
    return {'remaining': remaining, 'completed': completed, 'days': days}


@camera_traps_bp.route('/contributors')
def contributors(lang_code):
    """
    Full list of contributors with contribution statistics for rolling periods
    (today / week / month / year / all time).

    Visibility:
      - anonymous / regular user — username + statistics only;
      - manager / admin — full name (User.full_name).
    Combined `scope` filter ('institution:<id>' | 'ecoregion:<key>' | 'global:')
    is limited to the user's access.
    """
    ct_session = get_ct_session()
    try:
        today = date.today()

        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        is_manager = current_user.is_authenticated and current_user.has_role('manager')
        user_inst_ids = ct_access.allowed_institution_ids(current_user) \
            if current_user.is_authenticated else []

        accessible_institutions = get_accessible_institutions(is_admin)
        ecoregions = build_ecoregions(accessible_institutions, g.lang_code)

        selected_scope, selected_inst_ids = resolve_scope(
            request.args.get('scope', ''), accessible_institutions,
            current_app.config['CAMERA_TRAP_CONFIG'].get('CT_DEFAULT_SCOPE', ''))

        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=selected_inst_ids, table_alias='locations'
        )
        inst_condition_orm = text(inst_condition)

        # --- Species filter ---
        selected_species_id = request.args.get('species_id', type=int)

        # Build species list (same pattern as species_dashboard, routes.py line ~730)
        species_list = []
        species_q = ct_session.query(Species)\
            .join(Identification, Species.id == Identification.species_id)\
            .join(Photo, Identification.photo_id == Photo.id)\
            .join(Observation, Photo.observation_id == Observation.id)\
            .join(Location, Observation.location_id == Location.id)\
            .filter(
                inst_condition_orm,
                Identification.species_id > 0,
                Location.id.in_(valid_location_id_subquery()),
            ).params(**inst_params)\
            .distinct()\
            .order_by(Species.common_name_ua)
        for s in species_q:
            display_name = s.scientific_name
            if g.lang_code == 'uk' and s.common_name_ua:
                display_name = f"{s.common_name_ua} ({s.scientific_name})"
            elif g.lang_code == 'en' and s.common_name_en:
                display_name = f"{s.common_name_en} ({s.scientific_name})"
            species_list.append({'id': s.id, 'text': display_name})

        rows = query_contributor_stats(
            ct_session, today, inst_condition_orm, inst_params,
            species_id=selected_species_id,
        )

        # --- Fetch names from the main database ---
        contributors = []
        if rows:
            user_ids = [r.user_id for r in rows]
            users = User.query.filter(User.id.in_(user_ids)).all()
            if is_manager:
                name_map = {u.id: u.full_name for u in users}
            else:
                name_map = {u.id: u.username for u in users}
            for r in rows:
                contributors.append({
                    'name': name_map.get(r.user_id, f"Користувач (ID: {r.user_id})"),
                    'd_today': r.d_today or 0,
                    'd_week': r.d_week or 0,
                    'd_month': r.d_month or 0,
                    'd_year': r.d_year or 0,
                    'total': r.total or 0,
                })

        forecast = query_verification_forecast(
            ct_session, inst_condition_orm, inst_params, datetime.now(ZoneInfo('Europe/Kyiv')).date(),
        ) if contributors else None

        return render_template(
            'contributors.html',
            contributors=contributors,
            forecast=forecast,
            institutions=accessible_institutions,
            ecoregions=ecoregions,
            selected_scope=selected_scope,
            is_admin=is_admin,
            show_full_name=is_manager,
            available_species=species_list,
            selected_species_id=selected_species_id,
        )
    except Exception as e:
        current_app.logger.error(f"Error in contributors: {str(e)}")
        flash(_('Помилка завантаження списку учасників.'), 'warning')
        return render_template(
            'contributors.html', contributors=[], institutions=[],
            ecoregions={}, selected_scope='global:', is_admin=False,
            show_full_name=False, available_species=[], selected_species_id=None,
        )
    finally:
        close_ct_session()


def query_institution_stats(ct_session, today, inst_condition_orm, inst_params,
                            restrict_inst_ids=None):
    """Verification statistics per INSTITUTION with rolling windows.

    Mirror of query_contributor_stats but grouped by institution instead of user.
    Metric — distinct observations that received an identification within the
    window, counted by Identification.created_at (processing time). A location may
    belong to several institutions (M2M via location_institutions), so an
    observation can count toward each of them.

    `restrict_inst_ids` limits the resulting ROWS to those institutions. The
    location-level access filter alone is not enough: a location shared with a
    co-owning institution would otherwise also produce a row for it.
    """
    start_today = datetime.combine(today, datetime.min.time())
    start_week = datetime.combine(today - timedelta(days=6), datetime.min.time())
    start_month = datetime.combine(today - relativedelta(months=1), datetime.min.time())
    start_year = datetime.combine(today - relativedelta(years=1), datetime.min.time())

    def _window(threshold):
        return func.count(distinct(
            case((Identification.created_at >= threshold, Photo.observation_id))
        ))

    query = ct_session.query(
        location_institutions.c.institution_id.label('institution_id'),
        _window(start_today).label('d_today'),
        _window(start_week).label('d_week'),
        _window(start_month).label('d_month'),
        _window(start_year).label('d_year'),
        func.count(distinct(Photo.observation_id)).label('total'),
    ).select_from(Identification)\
        .join(Photo, Identification.photo_id == Photo.id)\
        .join(Observation, Photo.observation_id == Observation.id)\
        .join(Location, Observation.location_id == Location.id)\
        .join(location_institutions, location_institutions.c.location_id == Location.id)\
        .filter(inst_condition_orm).params(**inst_params)\
        .filter(Location.id.in_(valid_location_id_subquery()))
    if restrict_inst_ids is not None:
        query = query.filter(
            location_institutions.c.institution_id.in_(restrict_inst_ids))
    return query.group_by(location_institutions.c.institution_id)\
        .order_by(func.count(distinct(Photo.observation_id)).desc())\
        .all()


def query_institution_series_counts(ct_session, inst_condition_orm, inst_params,
                                    restrict_inst_ids=None):
    """Per-institution series counts (all-time, access-scoped):
    {institution_id: {'total', 'completed', 'pending'}}.

    total     — all observations in the institution's locations;
    completed — status in ('completed', 'archived');
    pending   — series with no identifications yet (mirrors the dashboard's
                ~Observation.photos.any(Photo.identifications.any()) definition,
                run as a separate grouped query since it needs an EXISTS filter).
    """
    def _restrict(q):
        if restrict_inst_ids is None:
            return q
        return q.filter(
            location_institutions.c.institution_id.in_(restrict_inst_ids))

    base = ct_session.query(
        location_institutions.c.institution_id.label('institution_id'),
        func.count(distinct(Observation.id)).label('total'),
        func.count(distinct(case(
            (Observation.status.in_(['completed', 'archived']), Observation.id)
        ))).label('completed'),
    ).select_from(Observation)\
        .join(Location, Observation.location_id == Location.id)\
        .join(location_institutions, location_institutions.c.location_id == Location.id)\
        .filter(inst_condition_orm).params(**inst_params)\
        .filter(Location.id.in_(valid_location_id_subquery()))\
        .group_by(location_institutions.c.institution_id)
    base = _restrict(base).all()

    pending = ct_session.query(
        location_institutions.c.institution_id.label('institution_id'),
        func.count(distinct(Observation.id)).label('pending'),
    ).select_from(Observation)\
        .join(Location, Observation.location_id == Location.id)\
        .join(location_institutions, location_institutions.c.location_id == Location.id)\
        .filter(~Observation.photos.any(Photo.identifications.any()))\
        .filter(inst_condition_orm).params(**inst_params)\
        .filter(Location.id.in_(valid_location_id_subquery()))\
        .group_by(location_institutions.c.institution_id)
    pending = _restrict(pending).all()

    counts = {}
    for r in base:
        counts[r.institution_id] = {'total': r.total or 0, 'completed': r.completed or 0, 'pending': 0}
    for r in pending:
        counts.setdefault(r.institution_id, {'total': 0, 'completed': 0, 'pending': 0})
        counts[r.institution_id]['pending'] = r.pending or 0
    return counts


@camera_traps_bp.route('/institution-stats')
@login_required
def institution_stats(lang_code):
    """Verification statistics aggregated per institution (rolling today / week /
    month / year / all-time), plus system-wide totals: total photos, total series,
    pending series (no identifications yet) and completed series. Sibling of the
    contributors page but grouped by institution instead of by person.

    Open to every authenticated user, each within their own access scope:
    an admin sees all institutions; a user with N accessible institutions sees
    exactly those N rows and totals computed over their locations only; a user
    with no institution assigned sees the publicly visible locations."""
    ct_session = get_ct_session()
    try:
        today = date.today()
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user) \
            if current_user.is_authenticated else []

        # Non-admins with institutions are pinned to those institutions: both the
        # locations that feed the totals and the rows of the table itself. Without
        # the pin the default access filter would also let public locations of
        # other institutions in.
        restrict_inst_ids = None if is_admin or not user_inst_ids else user_inst_ids
        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=restrict_inst_ids,
            table_alias='locations'
        )
        inst_condition_orm = text(inst_condition)

        rows = query_institution_stats(
            ct_session, today, inst_condition_orm, inst_params,
            restrict_inst_ids=restrict_inst_ids,
        )
        series_counts = query_institution_series_counts(
            ct_session, inst_condition_orm, inst_params,
            restrict_inst_ids=restrict_inst_ids,
        )

        # Map institution_id -> localised name (institutions live in the main DB).
        name_map = {}
        inst_ids = [r.institution_id for r in rows if r.institution_id]
        if inst_ids:
            for i in Institution.query.filter(Institution.id.in_(inst_ids)).all():
                name_map[i.id] = (i.name_en or i.name_uk) if g.lang_code == 'en' else (i.name_uk or i.name_en)

        institutions_stats = []
        for r in rows:
            c = series_counts.get(r.institution_id, {'total': 0, 'completed': 0, 'pending': 0})
            total_series = c['total']
            pct_verified = round(c['completed'] * 100.0 / total_series, 1) if total_series else 0
            pct_pending = round(c['pending'] * 100.0 / total_series, 1) if total_series else 0
            # "In progress" = has identifications but not yet completed/archived.
            # Derived as the remainder so the three percentages always sum to 100.
            pct_in_progress = round(100.0 - pct_verified - pct_pending, 1) if total_series else 0
            institutions_stats.append({
                'id': r.institution_id,
                # Detail page only for institutions the viewer has access to.
                'can_open': bool(r.institution_id) and (
                    is_admin or r.institution_id in user_inst_ids),
                'name': name_map.get(r.institution_id, f"#{r.institution_id}"),
                'd_today': r.d_today or 0,
                'd_week': r.d_week or 0,
                'd_month': r.d_month or 0,
                'd_year': r.d_year or 0,
                'total': r.total or 0,
                'pct_verified': pct_verified,
                'pct_in_progress': pct_in_progress,
                'pct_pending': pct_pending,
            })

        # --- System-wide totals (access-scoped, all-time) ---
        def _scoped(q):
            return q.filter(inst_condition_orm).params(**inst_params)\
                    .filter(Location.id.in_(valid_location_id_subquery()))

        total_photos = _scoped(
            ct_session.query(func.count(Photo.id))
            .join(Observation, Photo.observation_id == Observation.id)
            .join(Location, Observation.location_id == Location.id)
        ).scalar() or 0

        total_series = _scoped(
            ct_session.query(func.count(distinct(Observation.id)))
            .join(Location, Observation.location_id == Location.id)
        ).scalar() or 0

        completed_series = _scoped(
            ct_session.query(func.count(distinct(Observation.id)))
            .join(Location, Observation.location_id == Location.id)
            .filter(Observation.status.in_(['completed', 'archived']))
        ).scalar() or 0

        pending_series = _scoped(
            ct_session.query(func.count(Observation.id))
            .join(Location, Observation.location_id == Location.id)
            .filter(~Observation.photos.any(Photo.identifications.any()))
        ).scalar() or 0

        totals = {
            'photos': total_photos,
            'series': total_series,
            'completed': completed_series,
            'pending': pending_series,
            'in_progress': total_series - completed_series - pending_series,
        }
        forecast = query_verification_forecast(
            ct_session, inst_condition_orm, inst_params, datetime.now(ZoneInfo('Europe/Kyiv')).date(),
        ) if institutions_stats else None

        return render_template(
            'institution_stats.html',
            institutions_stats=institutions_stats,
            totals=totals,
            forecast=forecast,
        )
    except Exception as e:
        current_app.logger.error(f"Error in institution_stats: {str(e)}")
        flash(_('Помилка завантаження статистики установ.'), 'warning')
        return render_template('institution_stats.html', institutions_stats=[], totals=None)
    finally:
        close_ct_session()


@camera_traps_bp.route('/institution-stats/<int:institution_id>')
@login_required
def institution_verification_stats(lang_code, institution_id):
    """Verification activity of one institution: table by people or by species
    (rolling windows) and charts below (by month, week of year, weekday, hour,
    weekday x hour, speed from upload to first and closing vote, verifiers per
    closed series, open queue by votes). Aggregation: verification_stats.py.

    Access follows institution access, not just login: an admin opens any
    institution, everyone else only one of their own
    (ct_access.allowed_institution_ids); otherwise 404, so the page does not
    reveal which institutions exist."""
    from .verification_stats import (fetch_votes, fetch_series, build_verification_stats,
                                     PERIOD_OPTIONS, DEFAULT_PERIOD, GROUP_MODES)
    is_admin = current_user.has_role('admin')
    user_inst_ids = ct_access.allowed_institution_ids(current_user)
    if not is_admin and institution_id not in user_inst_ids:
        abort(404)
    institution = Institution.query.get(institution_id)
    if institution is None:
        abort(404)
    inst_name = (institution.name_en or institution.name_uk) if g.lang_code == 'en'         else (institution.name_uk or institution.name_en)

    mode = request.args.get('group', 'user')
    if mode not in GROUP_MODES:
        mode = 'user'
    period = request.args.get('period', default=DEFAULT_PERIOD, type=int)
    if period not in PERIOD_OPTIONS:
        period = DEFAULT_PERIOD
    show_full_name = is_admin or current_user.has_role('manager')

    ct_session = get_ct_session()
    try:
        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=[institution_id], table_alias='locations')
        inst_condition_orm = text(inst_condition)
        votes = fetch_votes(ct_session, inst_condition_orm, inst_params)
        series = fetch_series(ct_session, inst_condition_orm, inst_params)
        stats = build_verification_stats(
            votes, series, datetime.now(timezone.utc), period_days=period, mode=mode)

        group_ids = {r['group_id'] for r in stats['rows']}
        if mode == 'user':
            users = User.query.filter(User.id.in_([i for i in group_ids if i is not None])).all()                 if group_ids else []
            name_map = {u.id: ((u.full_name or u.username) if show_full_name else u.username)
                        for u in users}

            def group_name(gid):
                return name_map.get(gid) or _('Користувач (ID: %(id)s)', id=gid)
        else:
            ids = [i for i in group_ids if i is not None]
            species = ct_session.query(Species).filter(Species.id.in_(ids)).all() if ids else []
            name_map = {}
            for s in species:
                common = s.common_name_en if g.lang_code == 'en' else s.common_name_ua
                name_map[s.id] = common or s.scientific_name

            def group_name(gid):
                if gid is None:
                    return _('Інший вид')
                return name_map.get(gid) or _('Вид (ID: %(id)s)', id=gid)

        for row in stats['rows']:
            row['name'] = group_name(row['group_id'])
        for item in stats['top']:
            item['name'] = group_name(item['group_id'])
        for item in stats['timeline']['series']:
            item['name'] = group_name(item['group_id'])

        return render_template(
            'institution_verification_stats.html',
            institution_id=institution_id, inst_name=inst_name, stats=stats,
            mode=mode, period=period, period_options=PERIOD_OPTIONS,
            show_full_name=show_full_name,
        )
    except Exception as e:
        current_app.logger.error(f"Error in institution_verification_stats: {str(e)}")
        flash(_('Помилка завантаження статистики верифікацій.'), 'warning')
        return redirect(url_for('camera_traps.institution_stats', lang_code=g.lang_code))
    finally:
        close_ct_session()



#
# --- VERIFIER EXPERTISE (agreement with the final series decision) ---
#
# Only series that reached a final decision are used (status 'completed' or
# 'archived'). The final species of a series comes from the canonical consensus
# rule shared with analytics and export (see consensus.py and
# the ObservationConsensus CTE in daily_analytics.py): the species with the most
# distinct voters wins, ties broken by the largest reported quantity.
#
# NB on the metric. MIN_IDENTIFICATIONS is 2 on production and ~92% of finished
# series carry exactly two votes, so a verifier is normally half of the very
# decision they are compared against — plain agreement is inflated by
# construction. Hence the primary figure is leave-one-out (LOO): the decision is
# recomputed WITHOUT the evaluated person's vote and their vote is compared to
# that. Series whose remainder has no winner (a tie, or no other voter at all)
# drop out of the LOO denominator instead of being guessed at.
#
# The same numbers are grouped two ways (the `mode` switch): by verifier ("who
# is accurate") or by species ("which species get misidentified"). Both are
# marginals of one confusion matrix, so a single pass produces either.
#

_expertise_range_cache = {'data': None, 'timestamp': None, 'ttl_hours': 6}

EXPERTISE_MODES = ('users', 'species')


def get_expertise_date_ranges(ct_session):
    """Extent of the page's two independent time axes, as
    {'verified': (first, last), 'observed': (first, last)}.

    They answer different questions and their extents differ by years:
      * verified — when a person pressed the identification
        (Identification.created_at): the axis of somebody's work;
      * observed — when the series was photographed
        (Observation.series_start_time): the axis the rest of biomon filters on
        (dashboard, trends, export), and the one to quote about a dataset.

    Cached in-process for `ttl_hours`: the bounds only shift as new data
    arrives, and a full scan of `identifications` is too expensive per request.
    """
    now = datetime.now()
    cache = _expertise_range_cache
    if (cache['data'] is not None and cache['timestamp'] is not None
            and (now - cache['timestamp']).total_seconds() < cache['ttl_hours'] * 3600):
        return cache['data']

    finished = Observation.status.in_(['completed', 'archived'])

    verified_row = ct_session.query(
        func.min(Identification.created_at),
        func.max(Identification.created_at),
    ).select_from(Identification)        .join(Photo, Identification.photo_id == Photo.id)        .join(Observation, Photo.observation_id == Observation.id)        .filter(finished)        .first()

    observed_row = ct_session.query(
        func.min(Observation.series_start_time),
        func.max(Observation.series_start_time),
    ).select_from(Observation).filter(finished).first()

    def _span(row):
        first = row[0].date() if row and row[0] else date(2020, 8, 1)
        last = row[1].date() if row and row[1] else date.today()
        return first, last

    cache['data'] = {'verified': _span(verified_row), 'observed': _span(observed_row)}
    cache['timestamp'] = now
    return cache['data']


def fetch_expertise_votes(ct_session, inst_condition_orm, inst_params):
    """One row per (series, verifier, species) over finished series in scope.

    Returns rows of (obs_id, user_id, species_id, quantity, voted_at).

    Identifications are stored per photo, but the decision is made per series:
    both writers (submit_identification, verification_import) put the same
    species on every photo of the series, and the identification queue never
    shows a series to someone who already voted on it. The grouping therefore
    collapses to exactly one row per person per series.

    `observed_at` is the series capture time, carried along so the page can
    filter on it without a second query. It is functionally dependent on the
    series, hence the aggregate.

    Deliberately NOT filtered by date: the final decision of a series must not
    depend on the reporting period, otherwise the same series would resolve to
    different species under different filters. Both date filters are applied
    later — the verification window to the vote being evaluated, the
    observation window to the series as a whole.
    """
    return ct_session.query(
        Photo.observation_id.label('obs_id'),
        Identification.user_id.label('user_id'),
        Identification.species_id.label('species_id'),
        func.max(Identification.quantity).label('quantity'),
        func.min(Identification.created_at).label('voted_at'),
        func.min(Observation.series_start_time).label('observed_at'),
    ).select_from(Identification)\
        .join(Photo, Identification.photo_id == Photo.id)\
        .join(Observation, Photo.observation_id == Observation.id)\
        .join(Location, Observation.location_id == Location.id)\
        .filter(Observation.status.in_(['completed', 'archived']))\
        .filter(inst_condition_orm).params(**inst_params)\
        .filter(Location.id.in_(valid_location_id_subquery()))\
        .group_by(Photo.observation_id, Identification.user_id,
                  Identification.species_id)\
        .all()


def _rank_species(votes):
    """[(species_id, voters, max_quantity), ...] ordered by the canonical rule.

    Each vote tuple is (user_id, species_id, quantity) and is already one
    distinct voter for that species, so counting tuples counts voters.
    """
    tally = {}
    for _uid, species_id, quantity in votes:
        if species_id is None:
            continue
        entry = tally.setdefault(species_id, [0, 0])
        entry[0] += 1
        entry[1] = max(entry[1], quantity or 0)
    return sorted(((sp, v[0], v[1]) for sp, v in tally.items()),
                  key=lambda r: (r[1], r[2]), reverse=True)


def final_species(votes):
    """Final species of a series, or None when nothing can win."""
    ranked = _rank_species(votes)
    return ranked[0][0] if ranked else None


def loo_species(votes, user_id):
    """Winner among everyone except `user_id`, or None when undecidable.

    None means the remainder produces a tie or holds no vote at all — such a
    series carries no verdict independent of this person, so the caller must
    drop it rather than guess.
    """
    ranked = _rank_species([v for v in votes if v[0] != user_id])
    if not ranked:
        return None
    if len(ranked) > 1 and ranked[0][1:] == ranked[1][1:]:
        return None  # tie on both voters and quantity
    return ranked[0][0]


def accepted_set(votes, primary):
    """Accepted species of a series (consensus.py rule) as a set."""
    per_species, voters = tally_votes(v for v in votes if v[1] is not None)
    return set(accepted_species(per_species, voters, primary))


def loo_accepted(votes, user_id):
    """Accepted species among everyone except `user_id`, or None (undecidable)."""
    primary = loo_species(votes, user_id)
    if primary is None:
        return None
    return accepted_set([v for v in votes if v[0] != user_id], primary)


def wilson_interval(hits, total, z=1.96):
    """95% Wilson score interval for a proportion, in percent.

    Wilson rather than the normal approximation because the counts are small
    and the rates sit near 100%, where the normal interval runs past 100 and
    stops meaning anything.
    """
    if not total:
        return None, None
    p = hits / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    margin = (z / denom) * ((p * (1 - p) / total + z * z / (4 * total * total)) ** 0.5)
    return (round(max(0.0, centre - margin) * 100, 1),
            round(min(1.0, centre + margin) * 100, 1))


def compute_expertise_stats(vote_rows, start_dt=None, end_dt=None, mode='users',
                            species_id=None, user_id=None, include_special=False,
                            obs_start_dt=None, obs_end_dt=None):
    """Agreement statistics keyed either by verifier or by species.

    vote_rows — output of fetch_expertise_votes (the whole scope, undated).

    Two independent time windows, applied at different levels:
      * start_dt/end_dt — when the identification was made: restricts which
        votes are *evaluated*, never how a series was decided;
      * obs_start_dt/obs_end_dt — when the series was photographed: selects
        which series enter the sample at all, so a series is in or out as a
        whole and its decision keeps every vote it ever had.

    Every vote feeds two different tallies, the two marginals of a confusion
    matrix:
      * recall — keyed by the FINAL species of the series: when the answer was
        X, did the vote say X;
      * precision — keyed by the species the vote NAMED: when someone said X,
        was X the final answer.

    mode='species' groups both by species and always reports the pair.
    mode='users' groups by verifier; there precision only means something once
    a species filter narrows the set, otherwise it repeats recall by definition
    and is left empty.

    species_id / user_id narrow the rows in the complementary mode (a species
    in 'users' mode, a verifier in 'species' mode).

    include_special=False keeps service-category votes (negative species id:
    empty frame, human, vehicle) in the decision but reports no row for them:
    agreeing that a frame is empty is easy and would inflate every score. It
    does NOT drop such votes from the tally — "one said roe, one said empty" is
    the most common real disagreement and must stay visible as a miss on the
    animal's row. "Other species" (a NULL species) carries no comparable answer
    and is always dropped.
    """
    by_obs = {}
    observed_at = {}
    for row in vote_rows:
        if row.species_id is None:
            continue
        by_obs.setdefault(row.obs_id, []).append(
            (row.user_id, row.species_id, row.quantity or 0, row.voted_at))
        observed_at.setdefault(row.obs_id, getattr(row, 'observed_at', None))

    stats = {}
    undecidable = 0
    total_series = 0
    by_species = (mode == 'species')

    def _naive(moment):
        """Drop the tzinfo so the vote can be compared with the window bounds.

        `identifications.created_at` is timestamptz on production and comes back
        aware, in the connection's timezone; the filter bounds are built from
        plain dates. Comparing the two raises TypeError, which the route would
        swallow into an empty page.
        """
        return moment.replace(tzinfo=None) if moment.tzinfo is not None else moment

    def _slot(key):
        return stats.setdefault(key, {
            'n': 0, 'hits': 0, 'loo_n': 0, 'loo_hits': 0,
            'said': 0, 'said_hits': 0,
        })

    for obs_id, rows in by_obs.items():
        # Capture-time window: the series is in the sample or it is not.
        shot_at = observed_at.get(obs_id)
        if shot_at is not None:
            shot_at = _naive(shot_at)
            if obs_start_dt is not None and shot_at < obs_start_dt:
                continue
            if obs_end_dt is not None and shot_at > obs_end_dt:
                continue

        votes = [(uid, sp, q) for uid, sp, q, _at in rows]
        final = final_species(votes)
        if final is None:
            continue
        # A series whose answer is a service category is not an identification
        # anyone can be graded on.
        if not include_special and final < 0:
            continue
        total_series += 1

        # Since 2026-10 a series may hold several accepted species and a
        # verifier may name several. The unit stays (verifier, species):
        #   recall    — for every ACCEPTED species F: did this verifier name F;
        #   LOO       — ... and do the others, without this verifier, accept F;
        #   precision — for every species S the verifier named: is S accepted.
        # With one species per verifier this is exactly the old arithmetic
        # (accepted = {final}; "named final and others accept final" equals
        # "agreed with the others' winner", because a vote for the others'
        # winner always makes it the final species too).
        accepted = accepted_set(votes, final)
        accepted_order = [final] + sorted(a for a in accepted if a != final)
        named = {}
        first_vote = {}
        for uid, sp, _q, voted_at in rows:
            named.setdefault(uid, set()).add(sp)
            if voted_at is not None and (uid not in first_vote or voted_at < first_vote[uid]):
                first_vote[uid] = voted_at

        for uid, said_species in named.items():
            if user_id is not None and uid != user_id:
                continue
            voted_at = first_vote.get(uid)
            if voted_at is not None:
                moment = _naive(voted_at)
                if start_dt is not None and moment < start_dt:
                    continue
                if end_dt is not None and moment > end_dt:
                    continue

            # --- recall block: keyed by the series' accepted species ---
            loo = None
            loo_done = False
            for target in accepted_order:
                if not (by_species or species_id is None or target == species_id):
                    continue
                if not include_special and target < 0:
                    continue  # a service category is not graded (primary < 0 skipped above)
                slot = _slot(target if by_species else uid)
                slot['n'] += 1
                slot['hits'] += 1 if target in said_species else 0
                if not loo_done:
                    loo, loo_done = loo_accepted(votes, uid), True
                if loo is None:
                    undecidable += 1
                else:
                    slot['loo_n'] += 1
                    slot['loo_hits'] += 1 if (target in said_species and target in loo) else 0

            # --- precision block: keyed by the species the vote named ---
            for sp in sorted(said_species):
                if not include_special and sp < 0:
                    continue  # no row for "empty"; the miss is already on the animal
                if by_species or (species_id is not None and sp == species_id):
                    slot = _slot(sp if by_species else uid)
                    slot['said'] += 1
                    slot['said_hits'] += 1 if sp in accepted else 0

    return stats, {'series': total_series, 'undecidable': undecidable}


def build_expertise_rows(stats, label_for, min_n=1):
    """Turn the raw tallies into display rows ordered by confidence.

    label_for(key) -> displayed name.

    Ordered by the LOWER bound of the LOO interval, not by the LOO share
    itself: six series at 100% would otherwise sit above eleven thousand at
    97.5%, and the head of the table would be nothing but tiny samples. The
    share stays the headline column; the bound only decides who is shown first.
    Rows with no LOO denominator sink to the bottom instead of posing as
    flawless.
    """
    rows = []
    for key, s in stats.items():
        if s['n'] < min_n and s['said'] < min_n:
            continue
        ci_low, ci_high = wilson_interval(s['loo_hits'], s['loo_n'])
        rows.append({
            'key': key,
            'name': label_for(key),
            'n': s['n'],
            'raw_pct': round(s['hits'] * 100.0 / s['n'], 1) if s['n'] else None,
            'loo_n': s['loo_n'],
            'loo_pct': round(s['loo_hits'] * 100.0 / s['loo_n'], 1) if s['loo_n'] else None,
            'loo_misses': s['loo_n'] - s['loo_hits'],
            'ci_low': ci_low,
            'ci_high': ci_high,
            'said': s['said'],
            'said_pct': round(s['said_hits'] * 100.0 / s['said'], 1) if s['said'] else None,
        })
    rows.sort(key=lambda r: (r['loo_pct'] is not None, r['ci_low'] or 0,
                             r['loo_pct'] or 0, r['loo_n']),
              reverse=True)
    return rows


@camera_traps_bp.route('/expertise')
@login_required
@role_required('manager')
def expertise(lang_code):
    """Verifier expertise: how often a call matched the final decision of the
    series. Manager and admin — the page names individuals and their error
    rate. A manager sees only the votes on their own institutions' locations;
    an admin sees everything.

    Two views of the same tally, switched by `mode`:
      users   — rows are verifiers, optionally narrowed to one species;
      species — rows are species, optionally narrowed to one verifier.

    Filters: two independent date windows (when the identification was made and
    when the series was photographed, each defaulting to the whole record),
    species / verifier, institution or ecoregion.
    """
    ct_session = get_ct_session()
    try:
        is_admin = current_user.has_role('admin')
        # A manager reads the verifiers' record on the institutions they manage,
        # not on every one they can see.
        user_inst_ids = ct_access.manage_institution_ids(current_user)

        mode = request.args.get('mode', 'users')
        if mode not in EXPERTISE_MODES:
            mode = 'users'

        accessible_institutions = (get_accessible_institutions(is_admin) if is_admin else
                                   sorted(ct_access.manage_institutions(current_user),
                                          key=lambda i: i.name_uk or ''))
        ecoregions = build_ecoregions(accessible_institutions, g.lang_code)
        selected_scope, selected_inst_ids = resolve_scope(
            request.args.get('scope', ''), accessible_institutions,
            current_app.config['CAMERA_TRAP_CONFIG'].get('CT_DEFAULT_SCOPE', ''))

        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=selected_inst_ids,
            table_alias='locations')
        inst_condition_orm = text(inst_condition)

        # --- Two date windows, each defaulting to the whole record: from the
        # oldest entry of that axis to today. Today rather than the newest
        # entry, so a range typed by hand never looks truncated. ---
        ranges = get_expertise_date_ranges(ct_session)
        today = date.today()

        def _parse(arg, fallback):
            raw = request.args.get(arg, '')
            if raw:
                try:
                    return datetime.strptime(raw, '%Y-%m-%d').date()
                except ValueError:
                    pass
            return fallback

        def _window(prefix, axis):
            first, _last = ranges[axis]
            start = _parse(f'{prefix}start_date', first)
            end = _parse(f'{prefix}end_date', today)
            if start > end:
                start, end = end, start
            return (start, end,
                    datetime.combine(start, datetime.min.time()),
                    datetime.combine(end, datetime.max.time()))

        start_date, end_date, start_dt, end_dt = _window('', 'verified')
        obs_start_date, obs_end_date, obs_start_dt, obs_end_dt = _window('obs_', 'observed')

        # The narrowing filter belongs to the other axis: a species while rows
        # are people, a person while rows are species.
        selected_species_id = request.args.get('species_id', type=int) if mode == 'users' else None
        selected_user_id = request.args.get('user_id', type=int) if mode == 'species' else None
        include_special = request.args.get('include_special') == '1'
        min_n = request.args.get('min', default=1, type=int)
        if min_n < 1:
            min_n = 1

        vote_rows = fetch_expertise_votes(ct_session, inst_condition_orm, inst_params)

        # --- Filter dropdowns, built from the same scoped vote set ---
        species_list = []
        verifier_list = []
        if mode == 'users':
            species_ids = {r.species_id for r in vote_rows if r.species_id and r.species_id > 0}
            if species_ids:
                for s in ct_session.query(Species)\
                        .filter(Species.id.in_(species_ids))\
                        .order_by(Species.common_name_ua):
                    species_list.append({'id': s.id, 'text': _gallery_species_name(s, with_scientific=True)})
        else:
            voter_ids = {r.user_id for r in vote_rows}
            if voter_ids:
                for u in User.query.filter(User.id.in_(voter_ids)).all():
                    verifier_list.append({'id': u.id, 'text': u.full_name or u.username})
                verifier_list.sort(key=lambda v: v['text'] or '')

        stats, totals = compute_expertise_stats(
            vote_rows, start_dt=start_dt, end_dt=end_dt, mode=mode,
            species_id=selected_species_id, user_id=selected_user_id,
            include_special=include_special,
            obs_start_dt=obs_start_dt, obs_end_dt=obs_end_dt)

        # --- Labels for the rows ---
        if mode == 'users':
            name_map = {}
            if stats:
                for u in User.query.filter(User.id.in_(list(stats.keys()))).all():
                    name_map[u.id] = u.full_name or u.username
            label_for = lambda key: name_map.get(key, f"ID {key}")
        else:
            species_map = {}
            if stats:
                for s in ct_session.query(Species).filter(Species.id.in_(list(stats.keys()))):
                    species_map[s.id] = _gallery_species_name(s, with_scientific=True)
            label_for = lambda key: species_map.get(key, f"#{key}")

        rows = build_expertise_rows(stats, label_for, min_n=min_n)

        return render_template(
            'expertise.html',
            mode=mode,
            rows=rows,
            totals=totals,
            institutions=accessible_institutions,
            ecoregions=ecoregions,
            selected_scope=selected_scope,
            available_species=species_list,
            available_verifiers=verifier_list,
            selected_species_id=selected_species_id,
            selected_user_id=selected_user_id,
            start_date=start_date.strftime('%Y-%m-%d'),
            end_date=end_date.strftime('%Y-%m-%d'),
            obs_start_date=obs_start_date.strftime('%Y-%m-%d'),
            obs_end_date=obs_end_date.strftime('%Y-%m-%d'),
            range_verified=[d.strftime('%Y-%m-%d') for d in ranges['verified']],
            range_observed=[d.strftime('%Y-%m-%d') for d in ranges['observed']],
            include_special=include_special,
            min_n=min_n,
        )
    except Exception as e:
        current_app.logger.error(f"Error in expertise: {str(e)}")
        flash(_('Помилка завантаження статистики експертності.'), 'warning')
        return render_template(
            'expertise.html', mode='users', rows=[], totals=None, institutions=[],
            ecoregions={}, selected_scope='global:', available_species=[],
            available_verifiers=[], selected_species_id=None, selected_user_id=None,
            start_date='', end_date='', obs_start_date='', obs_end_date='',
            range_verified=None, range_observed=None,
            include_special=False, min_n=1,
        )
    finally:
        close_ct_session()


#
# --- UPLOAD STATISTICS (admin) ---
#
# How many PHOTOS each user uploaded, over rolling windows + a daily totals chart.
#
# Source of truth — `upload_batches`: created_at ≈ real upload time,
# uploaded_by_id = who uploaded; photos link via Photo.upload_batch_id.
# The oldest seed import (photos with NULL upload_batch_id — a single day at
# launch, before batch-tracking) is backfilled from the observation:
# created_at = grouping time (≤~48 min after upload), uploaded_by_id. This keeps
# 100% photo coverage while using true upload timestamps for ~99.4% of photos.
#
ALLOWED_UPLOAD_CHART_DAYS = (30, 90, 365)


def _is_postgres(ct_session):
    """True when the CT session is bound to PostgreSQL (prod); False on the
    SQLite test database. Used to keep timezone/date SQL portable."""
    try:
        return ct_session.get_bind().dialect.name == 'postgresql'
    except Exception:
        return False


def _upload_event_exprs(ct_session):
    """Return (uploader_id, upload_time) SQL expressions for the combined
    batch-with-observation-backfill source.

    On PostgreSQL the naive UTC UploadBatch.created_at is coerced to timestamptz
    with timezone('UTC', …) so it COALESCEs cleanly with the timestamptz
    Observation.created_at. On SQLite (tests) datetimes are naive ISO text, so
    the raw columns are used directly."""
    uploader = func.coalesce(UploadBatch.uploaded_by_id, Observation.uploaded_by_id)
    batch_time = func.timezone('UTC', UploadBatch.created_at) \
        if _is_postgres(ct_session) else UploadBatch.created_at
    upload_time = func.coalesce(batch_time, Observation.created_at)
    return uploader, upload_time


def _upload_day_col(upload_time, ct_session):
    """Date-truncation of upload_time, portable across PostgreSQL and SQLite."""
    if _is_postgres(ct_session):
        return cast(func.timezone('UTC', upload_time), Date)
    return func.date(upload_time)


def _upload_base_query(ct_session, columns, inst_condition_orm, inst_params):
    """Base photo query joined to its upload batch (optional), observation and
    location, with the standard institution + valid-location filtering."""
    return (
        ct_session.query(*columns)
        .select_from(Photo)
        .outerjoin(UploadBatch, Photo.upload_batch_id == UploadBatch.id)
        .join(Observation, Photo.observation_id == Observation.id)
        .join(Location, Observation.location_id == Location.id)
        .filter(inst_condition_orm).params(**inst_params)
        .filter(Location.id.in_(valid_location_id_subquery()))
    )


def _join_upload_institutions(query, restrict_inst_ids):
    institution_id = location_institutions.c.institution_id
    query = query.outerjoin(location_institutions, location_institutions.c.location_id == Location.id)
    if restrict_inst_ids is not None:
        query = query.filter(institution_id.in_(restrict_inst_ids))
    return query


def query_upload_stats(ct_session, today, inst_condition_orm, inst_params, *,
                       by_institution=False, restrict_inst_ids=None):
    """Count photos by upload time over the rolling periods for each group."""
    uploader, upload_time = _upload_event_exprs(ct_session)
    group = location_institutions.c.institution_id if by_institution else uploader
    start_today = datetime.combine(today, datetime.min.time())
    start_week = datetime.combine(today - timedelta(days=6), datetime.min.time())
    start_month = datetime.combine(today - relativedelta(months=1), datetime.min.time())
    start_year = datetime.combine(today - relativedelta(years=1), datetime.min.time())

    def _window(threshold):
        return func.count(case((upload_time >= threshold, Photo.id)))

    query = _upload_base_query(
        ct_session,
        [
            group.label('institution_id' if by_institution else 'user_id'),
            _window(start_today).label('d_today'),
            _window(start_week).label('d_week'),
            _window(start_month).label('d_month'),
            _window(start_year).label('d_year'),
            func.count(Photo.id).label('total'),
        ],
        inst_condition_orm, inst_params,
    )
    if by_institution:
        query = _join_upload_institutions(query, restrict_inst_ids)
    return query.group_by(group)\
        .order_by(func.count(Photo.id).desc())\
        .all()


def query_upload_daily(ct_session, today, days, inst_condition_orm, inst_params, *,
                       by_institution=False, restrict_inst_ids=None):
    """Return gap-filled daily photo totals and counts per group."""
    uploader, upload_time = _upload_event_exprs(ct_session)
    start_date = today - timedelta(days=days - 1)
    start_dt = datetime.combine(start_date, datetime.min.time())
    day_col = _upload_day_col(upload_time, ct_session)
    group = location_institutions.c.institution_id if by_institution else uploader
    query = _upload_base_query(
        ct_session,
        [day_col.label('day'), group.label('group_id'), func.count(Photo.id).label('count')],
        inst_condition_orm, inst_params,
    ).filter(upload_time >= start_dt)
    if by_institution:
        query = _join_upload_institutions(query, restrict_inst_ids)

    daily = {}
    for i in range(days):
        day = (start_date + timedelta(days=i)).isoformat()
        daily[day] = {'day': day, 'count': 0, 'breakdown': []}

    rows = query.group_by(day_col, group).order_by(func.count(Photo.id).desc(), group)
    for row in rows:
        bucket = daily.get(str(row.day))
        if bucket is not None:
            bucket['count'] += row.count
            bucket['breakdown'].append({'group_id': row.group_id, 'count': row.count})

    if by_institution:
        # Shared locations contribute to each institution, but only once to the bar.
        totals = _upload_base_query(
            ct_session, [day_col.label('day'), func.count(Photo.id).label('count')],
            inst_condition_orm, inst_params,
        ).filter(upload_time >= start_dt).group_by(day_col)
        for row in totals:
            if str(row.day) in daily:
                daily[str(row.day)]['count'] = row.count
    return list(daily.values())


@camera_traps_bp.route('/upload-stats')
@login_required
@role_required('admin')
def upload_stats(lang_code):
    """Admin upload statistics grouped by user or institution."""
    by_institution = request.args.get('group') == 'institution'
    group = 'institution' if by_institution else 'user'
    ct_session = get_ct_session()
    try:
        today = date.today()
        is_admin = True  # gated by @role_required('admin')

        accessible_institutions = get_accessible_institutions(is_admin)
        ecoregions = build_ecoregions(accessible_institutions, g.lang_code)

        selected_scope, selected_inst_ids = resolve_scope(
            request.args.get('scope', ''), accessible_institutions,
            current_app.config['CAMERA_TRAP_CONFIG'].get('CT_DEFAULT_SCOPE', ''))

        user_inst_ids = ct_access.allowed_institution_ids(current_user) \
            if current_user.is_authenticated else []
        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=selected_inst_ids, table_alias='locations'
        )
        inst_condition_orm = text(inst_condition)

        days = request.args.get('days', default=30, type=int)
        if days not in ALLOWED_UPLOAD_CHART_DAYS:
            days = 30

        grouping = {'by_institution': by_institution, 'restrict_inst_ids': selected_inst_ids}
        rows = query_upload_stats(ct_session, today, inst_condition_orm, inst_params, **grouping)
        daily = query_upload_daily(
            ct_session, today, days, inst_condition_orm, inst_params, **grouping,
        )

        id_field = 'institution_id' if by_institution else 'user_id'
        if by_institution:
            name_map = {
                inst.id: (inst.name_en or inst.name_uk) if g.lang_code == 'en' else inst.name_uk
                for inst in accessible_institutions
            }
        else:
            user_ids = {r.user_id for r in rows}
            user_ids.update(entry['group_id'] for day in daily for entry in day['breakdown'])
            users = User.query.filter(User.id.in_(user_ids)).all()
            name_map = {u.id: (u.full_name or u.username) for u in users}

        def group_name(group_id):
            if group_id in name_map:
                return name_map[group_id]
            if by_institution:
                if group_id is None:
                    return _('Без установи')
                return _('Установа (ID: %(id)s)', id=group_id)
            if group_id is None:
                return _('Невідомий користувач')
            return _('Користувач (ID: %(id)s)', id=group_id)

        uploaders = [
            {
                'name': group_name(getattr(r, id_field)),
                'd_today': r.d_today or 0,
                'd_week': r.d_week or 0,
                'd_month': r.d_month or 0,
                'd_year': r.d_year or 0,
                'total': r.total or 0,
            }
            for r in rows
        ]
        for day in daily:
            for entry in day['breakdown']:
                entry['name'] = group_name(entry.pop('group_id'))

        return render_template(
            'upload_stats.html',
            uploaders=uploaders,
            daily=daily,
            days=days,
            group=group,
            chart_day_options=ALLOWED_UPLOAD_CHART_DAYS,
            institutions=accessible_institutions,
            ecoregions=ecoregions,
            selected_scope=selected_scope,
            is_admin=is_admin,
        )
    except Exception as e:
        current_app.logger.error(f"Error in upload_stats: {str(e)}")
        flash(_('Помилка завантаження статистики завантажень.'), 'warning')
        return render_template(
            'upload_stats.html', uploaders=[], daily=[], days=30, group=group,
            chart_day_options=ALLOWED_UPLOAD_CHART_DAYS,
            institutions=[], ecoregions={}, selected_scope='global:', is_admin=True,
        )
    finally:
        close_ct_session()


#
# --- SPECIES DETAIL ANALYSIS PAGE ---
#
@camera_traps_bp.route('/analysis/species-dashboard')
def species_dashboard(lang_code):
    """Species trend detail analysis page with institution filtering."""
    ct_session = get_ct_session()
    try:
        MIN_OBSERVATIONS = 30
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user)

        # Species list with a minimum number of observations
        species_q = ct_session.query(Identification.species_id)\
            .join(Photo, Identification.photo_id == Photo.id)\
            .join(Observation, Photo.observation_id == Observation.id)\
            .filter(Observation.status.in_(['completed', 'archived']),
                    Identification.species_id > 0,
                    Observation.location_id.in_(valid_location_id_subquery()))

        if not is_admin and user_inst_ids:
            allowed_locs = select(location_institutions.c.location_id).where(
                location_institutions.c.institution_id.in_(user_inst_ids))
            species_q = species_q.filter(Observation.location_id.in_(allowed_locs))

        species_subq = species_q.group_by(Identification.species_id)\
            .having(func.count(distinct(Photo.observation_id)) >= MIN_OBSERVATIONS)\
            .subquery()

        species_query = ct_session.query(Species)\
            .join(species_subq, Species.id == species_subq.c.species_id)\
            .order_by(Species.common_name_ua).all()

        species_list = []
        for s in species_query:
            display_name = s.scientific_name
            if g.lang_code == 'uk' and s.common_name_ua:
                display_name = f"{s.common_name_ua} ({s.scientific_name})"
            elif g.lang_code == 'en' and s.common_name_en:
                display_name = f"{s.common_name_en} ({s.scientific_name})"
            species_list.append({'id': s.id, 'text': display_name})

        all_years = ct_session.query(SpeciesYearlyTrend.year)\
            .filter(SpeciesYearlyTrend.scope_type == 'global')\
            .distinct().order_by(SpeciesYearlyTrend.year).all()
        # plausible_years: a stale analytics table may still hold a 1900 row
        # from photos without EXIF (the recalculation now drops them).
        available_years = plausible_years(y[0] for y in all_years)
        start_year = available_years[0] if available_years else date.today().year - 5
        end_year = available_years[-1] if available_years else date.today().year

        # Institutions and ecoregions for the filter
        if is_admin:
            institutions = Institution.query.order_by(Institution.name_uk).all()
        elif current_user.is_authenticated:
            institutions = sorted(ct_access.allowed_institutions(current_user),
                                  key=lambda i: i.name_uk or '')
        else:
            institutions = []

        lang = g.lang_code
        ecoregions = {}
        for inst in institutions:
            if inst.ecoregion_uk:
                display = inst.ecoregion_uk if lang != 'en' else (inst.ecoregion_en or inst.ecoregion_uk)
                ecoregions[inst.ecoregion_uk] = display

        return render_template('species_dashboard.html',
                               available_species=species_list,
                               available_years=available_years,
                               start_year=start_year,
                               end_year=end_year,
                               institutions=institutions,
                               ecoregions=ecoregions,
                               is_admin=is_admin)
    except Exception:
        current_app.logger.error("Error loading species dashboard", exc_info=True)
        flash(_("Помилка завантаження сторінки аналізу."), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    finally:
        close_ct_session()
#
# --- TWO-REGION COMPARISON PAGE ---
#
@camera_traps_bp.route('/analysis/comparison')
def comparison_dashboard(lang_code):
    """Statistics comparison page for two regions/institutions."""
    ct_session = get_ct_session()
    try:
        is_admin = current_user.is_authenticated and current_user.has_role('admin')

        if is_admin:
            institutions = Institution.query.order_by(Institution.name_uk).all()
        elif current_user.is_authenticated:
            institutions = sorted(ct_access.allowed_institutions(current_user), key=lambda i: i.name_uk or '')
        else:
            institutions = []

        lang = g.lang_code
        ecoregions = {}
        for inst in institutions:
            if inst.ecoregion_uk:
                display = inst.ecoregion_uk if lang != 'en' else (inst.ecoregion_en or inst.ecoregion_uk)
                ecoregions[inst.ecoregion_uk] = display

        biotopes_list = ct_session.query(Biotope).order_by(Biotope.name_ua).all()

        return render_template('comparison.html',
                               institutions=institutions,
                               ecoregions=ecoregions,
                               biotopes=biotopes_list,
                               is_admin=is_admin,
                               start_date='2020-08-01',
                               end_date=date.today().strftime('%Y-%m-%d'))
    except Exception:
        current_app.logger.error("Error loading comparison dashboard", exc_info=True)
        flash(_("Помилка завантаження сторінки порівняння."), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    finally:
        close_ct_session()

#
# --- BEHAVIOURAL ANALYSIS PAGE ---
#
@camera_traps_bp.route('/analysis/behavior')
def behavior_analysis(lang_code):
    """Behaviour tag analysis page. Accessible to all."""
    ct_session = get_ct_session()
    try:
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        if is_admin:
            institutions = Institution.query.order_by(Institution.name_uk).all()
        elif current_user.is_authenticated:
            institutions = sorted(ct_access.allowed_institutions(current_user), key=lambda i: i.name_uk or '')
        else:
            institutions = []

        lang = g.lang_code
        ecoregions = {}
        for inst in institutions:
            if inst.ecoregion_uk:
                display = inst.ecoregion_uk if lang != 'en' else (inst.ecoregion_en or inst.ecoregion_uk)
                ecoregions[inst.ecoregion_uk] = display

        biotopes_list = ct_session.query(Biotope).order_by(Biotope.name_ua).all()

        # Manager = authenticated user with at least one institution
        is_manager = ct_access.has_module_access(current_user)

        # Only species with at least one behaviour tag
        species_q = (
            ct_session.query(Species)
            .join(Identification, Identification.species_id == Species.id)
            .join(identification_behaviors,
                  identification_behaviors.c.identification_id == Identification.id)
            .filter(Species.is_active == True)
        )
        # For regular users (not admin, not manager) hide
        # "technical" species (motorcycle, car, person, etc.) — their id < 0
        if not (is_admin or is_manager):
            species_q = species_q.filter(Species.id > 0)

        species_with_behaviors = (
            species_q.distinct().order_by(Species.common_name_ua).all()
        )
        species_list = []
        for s in species_with_behaviors:
            display = s.common_name_ua if lang != 'en' else (s.common_name_en or s.common_name_ua)
            if s.scientific_name:
                display = f"{display} ({s.scientific_name})"
            species_list.append({'id': s.id, 'text': display})

        return render_template(
            'behavior_analysis.html',
            species_list=species_list,
            biotopes=biotopes_list,
            institutions=institutions,
            ecoregions=ecoregions,
            is_admin=is_admin,
            start_date='2020-08-01',
            end_date=date.today().strftime('%Y-%m-%d'),
        )
    except Exception:
        current_app.logger.error("Error loading behavior analysis", exc_info=True)
        flash(_("Помилка завантаження сторінки аналізу поведінки."), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/behavior/data')
def api_behavior_data(lang_code):
    """API: all data for the three behaviour charts in a single request."""
    ct_session = get_ct_session()
    try:
        species_id = request.args.get('species_id', type=int)
        if not species_id:
            return jsonify({'error': 'species_id required'}), 400

        start_date_str = request.args.get('start_date', '2020-08-01')
        end_date_str   = request.args.get('end_date', date.today().strftime('%Y-%m-%d'))
        try:
            start_dt = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_dt   = datetime.strptime(end_date_str,   '%Y-%m-%d').date()
        except ValueError:
            start_dt = date(2020, 8, 1)
            end_dt   = date.today()

        # Institution filter
        raw_inst = request.args.get('institution_id', '').split(',')
        selected_inst_ids = [int(i) for i in raw_inst if i.strip().isdigit()]

        ecoregion = request.args.get('ecoregion', '').strip()
        if ecoregion and not selected_inst_ids:
            eco_insts = Institution.query.filter_by(ecoregion_uk=ecoregion).all()
            selected_inst_ids = [i.id for i in eco_insts]

        is_admin    = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user)

        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin,
            selected_inst_id=selected_inst_ids,
            table_alias='locations'
        )

        raw_biotope = request.args.get('biotope_id', '')
        biotope_ids = [int(raw_biotope)] if raw_biotope.isdigit() else []

        # Base identification query
        base_q = (
            ct_session.query(Identification)
            .join(Photo, Photo.id == Identification.photo_id)
            .join(Observation, Observation.id == Photo.observation_id)
            .join(Location, Location.id == Observation.location_id)
            .filter(
                Identification.species_id == species_id,
                Observation.status.in_(['completed', 'archived']),
                Photo.captured_at.between(start_dt, end_dt),
                Location.id.in_(valid_location_id_subquery()),
                text(inst_condition),
            )
            .params(**inst_params)
        )
        if biotope_ids:
            base_q = base_q.join(Location.biotopes).filter(Biotope.id.in_(biotope_ids))

        identification_ids = [row.id for row in base_q.all()]

        if not identification_ids:
            return jsonify({
                'behavior_distribution': [],
                'seasonal_behaviors': [],
                'group_size_histogram': [],
                'total_identifications': 0,
            })

        lang = g.lang_code

        # Chart 1: behaviour distribution
        behavior_counts = (
            ct_session.query(
                BehaviorType.id,
                BehaviorType.name_ua,
                BehaviorType.name_en,
                func.count(func.distinct(Photo.observation_id)).label('obs_count')
            )
            .join(identification_behaviors,
                  identification_behaviors.c.behavior_type_id == BehaviorType.id)
            .join(Identification,
                  Identification.id == identification_behaviors.c.identification_id)
            .join(Photo, Photo.id == Identification.photo_id)
            .filter(Identification.id.in_(identification_ids))
            .group_by(BehaviorType.id, BehaviorType.name_ua, BehaviorType.name_en)
            .order_by(func.count(func.distinct(Photo.observation_id)).desc())
            .all()
        )
        behavior_distribution = [
            {
                'behavior_id': row.id,
                'label': row.name_ua if lang != 'en' else (row.name_en or row.name_ua),
                'count': row.obs_count,
            }
            for row in behavior_counts
        ]

        # Chart 2: seasonal structure (by month)
        seasonal_rows = (
            ct_session.query(
                extract('month', Photo.captured_at).label('month'),
                BehaviorType.id.label('behavior_id'),
                BehaviorType.name_ua,
                BehaviorType.name_en,
                func.count(func.distinct(Photo.observation_id)).label('obs_count')
            )
            .join(identification_behaviors,
                  identification_behaviors.c.behavior_type_id == BehaviorType.id)
            .join(Identification,
                  Identification.id == identification_behaviors.c.identification_id)
            .join(Photo, Photo.id == Identification.photo_id)
            .filter(Identification.id.in_(identification_ids))
            .group_by(
                extract('month', Photo.captured_at),
                BehaviorType.id, BehaviorType.name_ua, BehaviorType.name_en,
            )
            .order_by('month', BehaviorType.id)
            .all()
        )
        seasonal_behaviors = [
            {
                'month': int(row.month),
                'behavior_id': row.behavior_id,
                'label': row.name_ua if lang != 'en' else (row.name_en or row.name_ua),
                'count': row.obs_count,
            }
            for row in seasonal_rows
        ]

        # Chart 3: individual-count histogram
        from collections import Counter
        qty_rows = (
            ct_session.query(
                func.max(Identification.quantity).label('qty'),
                Photo.observation_id
            )
            .join(Photo, Photo.id == Identification.photo_id)
            .filter(
                Identification.id.in_(identification_ids),
                Identification.quantity.isnot(None),
                Identification.quantity > 0,
            )
            .group_by(Photo.observation_id)
            .all()
        )
        qty_counter = Counter()
        for row in qty_rows:
            qty_counter[int(row.qty)] += 1
        group_size_histogram = [
            {'quantity': qty, 'frequency': freq}
            for qty, freq in sorted(qty_counter.items())
        ]

        # Number of identifications with no behaviour tag
        tagged_count = (
            ct_session.query(
                func.count(func.distinct(identification_behaviors.c.identification_id))
            )
            .filter(identification_behaviors.c.identification_id.in_(identification_ids))
            .scalar()
        ) or 0
        untagged_count = len(identification_ids) - tagged_count

        return jsonify({
            'behavior_distribution': behavior_distribution,
            'seasonal_behaviors': seasonal_behaviors,
            'group_size_histogram': group_size_histogram,
            'total_identifications': len(identification_ids),
            'untagged_count': untagged_count,
        })
    except Exception:
        current_app.logger.error("Error in api_behavior_data", exc_info=True)
        return jsonify({'error': 'Internal error'}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/behavior/species-with-behaviors')
def api_behavior_species(lang_code):
    """API: list of species with at least one behaviour tag."""
    ct_session = get_ct_session()
    try:
        lang = g.lang_code
        rows = (
            ct_session.query(
                Species.id,
                Species.common_name_ua,
                Species.common_name_en,
                Species.scientific_name,
            )
            .join(Identification, Identification.species_id == Species.id)
            .join(identification_behaviors,
                  identification_behaviors.c.identification_id == Identification.id)
            .filter(Species.is_active == True)
            .distinct()
            .order_by(Species.common_name_ua)
            .all()
        )
        result = []
        for s in rows:
            display = s.common_name_ua if lang != 'en' else (s.common_name_en or s.common_name_ua)
            if s.scientific_name:
                display = f"{display} ({s.scientific_name})"
            result.append({'id': s.id, 'text': display})
        return jsonify(result)
    finally:
        close_ct_session()

#
# --- IDENTIFICATION PAGE ---
#

# Cache for species ranking
# Domestic animals are stored as ordinary species rows (real species like
# Canis familiaris/Felis catus, or negative-id placeholders like cow/sheep/
# goat/horse) with no dedicated DB category, so list their IDs explicitly.
DOMESTIC_SPECIES_IDS = {8, 39, -19, -11, -10, -7}


def build_identify_species_groups(all_options, lang_code, species_ranking):
    """Group active Species rows for the /identify species picker.

    Routes by taxonomic category, not by ID sign, so negative-id placeholders
    (e.g. "Сова", "Куницеві") land in their real category (birds/mammals)
    instead of an undifferentiated "special options" bucket. Domestic animals
    get their own group between mammals and birds. Every group is sorted by
    identification frequency (species_ranking), most-used first.

    Returns (grouped_species, empty_choices).
    """
    # 'domestic' sits between 'mammals' and 'birds' so its group renders
    # between them in the template, which iterates this dict in order.
    grouped_species = {'mammals': [], 'domestic': [], 'birds': [], 'other': []}
    empty_choices = []

    for s in all_options:
        display_name = s.scientific_name
        if lang_code == 'uk' and s.common_name_ua:
            # For special options whose scientific name can be 'empty', 'vehicle', etc.
            # we don't want to show it in brackets if a Ukrainian name is available.
            if s.id < 0:
                display_name = s.common_name_ua
            else:
                display_name = f"{s.common_name_ua} ({s.scientific_name})"
        elif lang_code == 'en' and s.common_name_en:
            if s.id < 0:
                display_name = s.common_name_en
            else:
                display_name = f"{s.common_name_en} ({s.scientific_name})"

        choice = (s.id, display_name)

        if s.id == -1:  # Special handling for "Empty"
            empty_choices.append(choice)
        elif s.id in DOMESTIC_SPECIES_IDS:  # Domestic animals — own group
            grouped_species['domestic'].append(choice)
        elif s.category in grouped_species:  # mammals / birds / other
            grouped_species[s.category].append(choice)
        else:  # Unknown category — add to 'other'
            grouped_species['other'].append(choice)

    for category in grouped_species:
        grouped_species[category].sort(
            key=lambda x: species_ranking.get(x[0], 0),
            reverse=True
        )

    return grouped_species, empty_choices


_species_ranking_cache = {
    'data': None,
    'timestamp': None,
    'ttl_hours': 24
}

def get_species_ranking():
    """Return a species ranking by identification frequency, with caching."""
    global _species_ranking_cache
    
    now = datetime.now()
    
    # Check whether the cache is still valid
    if (_species_ranking_cache['data'] is not None and
        _species_ranking_cache['timestamp'] is not None and
        (now - _species_ranking_cache['timestamp']).total_seconds() < _species_ranking_cache['ttl_hours'] * 3600):
        return _species_ranking_cache['data']

    # Refresh the cache
    ct_session = get_ct_session()
    try:
        # Count the number of identifications for each species
        species_counts = ct_session.query(
            Species.id,
            func.count(distinct(Observation.id)).label('observation_count')
        ).select_from(Species)\
         .join(Identification, Species.id == Identification.species_id)\
         .join(Photo, Identification.photo_id == Photo.id)\
         .join(Observation, Photo.observation_id == Observation.id)\
         .filter(
             Species.id > 0,
             Observation.status.in_(['completed', 'archived'])
        )\
         .group_by(Species.id)\
         .all()
        
        # Build a lookup dict for fast access
        ranking = {species_id: count for species_id, count in species_counts}

        # Store in cache
        _species_ranking_cache['data'] = ranking
        _species_ranking_cache['timestamp'] = now
        
        current_app.logger.info(f"Species ranking cache updated with {len(ranking)} species")
        return ranking
        
    except Exception as e:
        current_app.logger.error(f"Error updating species ranking cache: {e}")
        return {}
    finally:
        close_ct_session()

# Cache for behaviour-tag ranking (same pattern as species ranking)
_behavior_ranking_cache = {
    'data': None,
    'timestamp': None,
    'ttl_hours': 24
}

def get_behavior_ranking():
    """Behaviour-tag ranking by usage frequency (with caching)."""
    global _behavior_ranking_cache

    now = datetime.now()

    # Check whether the cache is still valid
    if (_behavior_ranking_cache['data'] is not None and
        _behavior_ranking_cache['timestamp'] is not None and
        (now - _behavior_ranking_cache['timestamp']).total_seconds() < _behavior_ranking_cache['ttl_hours'] * 3600):
        return _behavior_ranking_cache['data']

    # Refresh the cache
    ct_session = get_ct_session()
    try:
        # Number of series (observations) in which each tag was used
        behavior_counts = ct_session.query(
            BehaviorType.id,
            func.count(distinct(Observation.id)).label('observation_count')
        ).select_from(BehaviorType)\
         .join(identification_behaviors,
               identification_behaviors.c.behavior_type_id == BehaviorType.id)\
         .join(Identification,
               Identification.id == identification_behaviors.c.identification_id)\
         .join(Photo, Identification.photo_id == Photo.id)\
         .join(Observation, Photo.observation_id == Observation.id)\
         .filter(Observation.status.in_(['completed', 'archived']))\
         .group_by(BehaviorType.id)\
         .all()

        ranking = {behavior_id: count for behavior_id, count in behavior_counts}

        _behavior_ranking_cache['data'] = ranking
        _behavior_ranking_cache['timestamp'] = now

        current_app.logger.info(f"Behavior ranking cache updated with {len(ranking)} behaviors")
        return ranking

    except Exception as e:
        current_app.logger.error(f"Error updating behavior ranking cache: {e}")
        return {}
    finally:
        close_ct_session()

def _identify_proposal_choices(ct_session):
    """Pending species proposals for the picker; [] before the table exists."""
    from .species_proposals import identify_choices
    try:
        with ct_session.begin_nested():
            return identify_choices(ct_session)
    except SQLAlchemyError as e:
        current_app.logger.warning(f"species proposals unavailable: {e}")
        return []


@camera_traps_bp.route('/identify', methods=['GET'])
@login_required
@role_required('ct_verifier')
def identify(lang_code):
    ct_session = get_ct_session()
    try:
        form = IdentificationForm()
        can_review = ct_access.manages_any(current_user)
        is_admin = current_user.has_role('admin')

        # Institutions and ecoregions for the scope filter
        if is_admin:
            institutions = Institution.query.order_by(Institution.name_uk).all()
        else:
            institutions = sorted(ct_access.allowed_institutions(current_user), key=lambda i: i.name_uk or '')
        lang = g.lang_code
        ecoregions = {}
        for inst in institutions:
            if inst.ecoregion_uk:
                display = inst.ecoregion_uk if lang != 'en' else (inst.ecoregion_en or inst.ecoregion_uk)
                ecoregions[inst.ecoregion_uk] = display
        
        # --- START OF NEW DYNAMIC LOGIC ---

        # 1. Fetch all active options from the DB in a single query
        all_options = ct_session.query(Species).filter(Species.is_active==True).all()

        # 2. Group them by category (mammals/domestic/birds/other), sorted by
        # identification frequency within each group.
        species_ranking = get_species_ranking()
        grouped_species, empty_choices = build_identify_species_groups(
            all_options, g.lang_code, species_ranking
        )
        # Species proposed by verifiers and not yet reviewed (a few rows).
        proposal_choices = _identify_proposal_choices(ct_session)

        # --- END OF NEW LOGIC ---

        # Populate behaviour choices: tags with a fixed digit key first, in key
        # order, so the keys never move; the rest by usage frequency (ties keep
        # alphabetical order — stable sort).
        behavior_ranking = get_behavior_ranking()
        behavior_types = ct_session.query(BehaviorType).order_by(BehaviorType.name_ua).all()
        behavior_types.sort(key=lambda bt: (bt.hotkey is None, bt.hotkey or 0,
                                            -behavior_ranking.get(bt.id, 0)))
        form.behaviors.choices = [(bt.id, bt.get_name(g.lang_code)) for bt in behavior_types]
        behavior_hotkeys = {bt.id: bt.hotkey % 10 for bt in behavior_types if bt.hotkey}

        # AI filter: list of species with AI predictions (only if AI is available).
        # Takes into account the user's access to locations and already-made
        # identifications — counts in brackets ("(42)") shrink as work progresses.
        from .ai_runner import is_ai_available, get_ai_filter_options
        ai_available = is_ai_available()
        ai_species_list = []
        ai_group_counts = {}
        if ai_available:
            try:
                user_inst_ids_list = ct_access.allowed_institution_ids(current_user)
                ai_options = get_ai_filter_options(
                    lang_code=g.lang_code,
                    user_id=current_user.id,
                    user_inst_ids=user_inst_ids_list,
                    is_admin=is_admin,
                )
                ai_species_list = ai_options['items']
                ai_group_counts = ai_options['group_counts']
            except Exception as e:
                current_app.logger.warning(f"AI: cannot load species list: {e}")

        # If start_obs_id is passed, send it to the template (for JS initialization).
        start_obs_id = request.args.get('start_obs_id', type=int)

        # Pass the dynamically populated lists to the template
        return render_template('identification.html',
                             form=form,
                             grouped_species=grouped_species,
                             empty_choices=empty_choices,
                             proposal_choices=proposal_choices,
                             can_review=can_review,
                             institutions=institutions,
                             ecoregions=ecoregions,
                             ai_available=ai_available,
                             ai_species_list=ai_species_list,
                             ai_group_counts=ai_group_counts,
                             start_obs_id=start_obs_id,
                             behavior_hotkeys=behavior_hotkeys,
                             # "Download series as GIF": every ct_verifier and up
                             # (since 2026-12-09; analyst+ before). Frames are
                             # thumbnails the page already shows, encoded in the
                             # browser. Restrict again: put a higher role here.
                             can_export_gif=current_user.has_role('ct_verifier'))
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/identify/ai-species', methods=['GET'])
@login_required
@role_required('ct_verifier')
def identify_ai_species_list(lang_code):
    """JSON list of AI species with counts, optionally narrowed to a scope.

    Called by the front end when `#scope-select` changes on /identify, to
    cascade-update `#ai-species-select` (shows only species that have a
    pending AI prediction in locations of the selected institution/ecoregion,
    with up-to-date counts).

    Query params (mutually exclusive):
      - scope_institution_id: int — narrow to a single institution
      - scope_ecoregion: str — narrow to an ecoregion (uk key)

    If neither scope is provided, returns the full list (respecting the
    user's access rights), equivalent to what is rendered on the page.
    """
    ct_session = get_ct_session()
    try:
        scope_institution_id = request.args.get('scope_institution_id', type=int)
        scope_ecoregion = request.args.get('scope_ecoregion', '') or None

        is_admin = current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user)

        # Guard: non-admins must not access other institutions' species lists.
        if scope_institution_id is not None and not is_admin:
            if scope_institution_id not in user_inst_ids:
                return jsonify({'ai_available': True, 'items': []}), 200

        from .ai_runner import is_ai_available, get_ai_filter_options
        ai_available = is_ai_available()
        if not ai_available:
            return jsonify({'ai_available': False, 'items': []}), 200

        # Resolve an ecoregion scope to its institution IDs HERE — the
        # institutions table lives in the main DB (Institution model), not in
        # ct_db, so the ai_runner helper (CT engine only) cannot do this lookup.
        scope_institution_ids = None
        if scope_ecoregion and scope_institution_id is None:
            eco_inst_ids = [
                i.id for i in
                Institution.query.filter_by(ecoregion_uk=scope_ecoregion).all()
            ]
            if not is_admin:
                eco_inst_ids = [i for i in eco_inst_ids if i in user_inst_ids]
            if not eco_inst_ids:
                # No accessible institution in this ecoregion → empty list.
                return jsonify({'ai_available': True, 'items': []}), 200
            scope_institution_ids = eco_inst_ids

        try:
            options = get_ai_filter_options(
                lang_code=g.lang_code,
                user_id=current_user.id,
                user_inst_ids=user_inst_ids,
                is_admin=is_admin,
                scope_institution_id=scope_institution_id,
                scope_institution_ids=scope_institution_ids,
            )
        except Exception as e:
            current_app.logger.warning(f"AI: cannot load species list: {e}")
            options = {'items': [], 'group_counts': {}}

        return jsonify({'ai_available': True, **options}), 200
    finally:
        close_ct_session()


@camera_traps_bp.route('/upload', methods=['GET', 'POST'])
@login_required
@role_required('manager')
def upload(lang_code):
    ct_session = get_ct_session()
    try:
        form = UploadForm()
        
        user_inst_ids = ct_access.manage_institution_ids(current_user)
        is_admin = current_user.has_role('admin')

        # --- START OF NEW SECURE LOGIC ---
        if is_admin:
            # Administrators see all locations for upload
            locations = ct_session.query(Location).order_by(Location.name).all()
        elif user_inst_ids:
            # Managers see ONLY locations belonging to their institutions.
            # Public locations (visibility_level=0) are excluded unless tied to an institution.
            locations = ct_session.query(Location)\
                .join(location_institutions, Location.id == location_institutions.c.location_id)\
                .filter(location_institutions.c.institution_id.in_(user_inst_ids))\
                .order_by(Location.name).distinct().all()
        else:
            # Manager with no institution assigned sees no locations
            locations = []
        # --- END OF NEW SECURE LOGIC ---

        form.location.choices = [(-1, _('-- Будь ласка, виберіть --'))] + [(loc.id, loc.name) for loc in locations] + [(0, _('*** СТВОРИТИ НОВЕ МІСЦЕ ***'))]
        
        # Fetch institutions of the current user (this code is correct as-is)
        if is_admin:
            institutions_list = Institution.query.order_by(Institution.name_uk).all()
        else:
            institutions_list = ct_access.manage_institutions(current_user)

        # This block is preserved as-is; it is used for JavaScript-side filtering
        all_loc_inst_records = ct_session.query(location_institutions).all()
        loc_to_inst = {}
        for record in all_loc_inst_records:
            if record.location_id not in loc_to_inst:
                loc_to_inst[record.location_id] = []
            loc_to_inst[record.location_id].append(record.institution_id)
        
        locations_data = []
        for loc in locations:
            locations_data.append({
                'id': loc.id,
                'name': loc.name,
                'latitude': float(loc.latitude),
                'longitude': float(loc.longitude),
                'institution_ids': loc_to_inst.get(loc.id, [])
            })
        
        geoserver_url = current_app.config['GEOSERVER_URL']

        return render_template('upload.html',
                               form=form,
                               locations_data=locations_data,
                               geoserver_url=geoserver_url,
                               institutions=institutions_list)
    finally:
        close_ct_session()

# Minimum free disk space (on the photo-storage filesystem) required to START a
# new upload batch. An already-running upload is NOT affected — the check fires
# only at batch creation, so an in-progress upload finishes even if space then
# drops below this. Mirrored in the upload_fast page (button gate).
MIN_UPLOAD_FREE_MB = 500
MIN_UPLOAD_FREE_BYTES = MIN_UPLOAD_FREE_MB * 1024 * 1024

# Second, softer gate, well above the hard block: while free space is below this,
# uploads keep running but full-size originals are refused — only the thumbnail
# is stored. Originals are what actually fills the volume (a raw frame is ~100x a
# thumbnail), so dropping them buys weeks of intake instead of stopping data
# collection dead at MIN_UPLOAD_FREE_MB. Enforced server-side per photo (the disk
# can fill mid-batch); the page also disables the checkbox so the browser
# compresses before sending instead of wasting the upload.
MIN_ORIGINALS_FREE_GB = 20
MIN_ORIGINALS_FREE_BYTES = MIN_ORIGINALS_FREE_GB * 1024 * 1024 * 1024

# Batches already logged as originals-blocked, so a 10k-photo upload writes one
# warning instead of 10k. Per worker process and bounded; losing an entry only
# costs a duplicate log line.
_originals_blocked_batches = set()


def originals_allowed():
    """Whether full-size originals may still be written to the photo storage.

    Returns (allowed, free_bytes). free_bytes is None when the storage path is
    not configured or not reachable — that degrades to allowed, matching the
    create_batch gate: never false-block an upload on a failed measurement.
    """
    from .background_tasks import get_storage_disk_usage
    free = (get_storage_disk_usage() or {}).get('free_bytes')
    if free is None:
        return True, None
    return free >= MIN_ORIGINALS_FREE_BYTES, free


def _batch_access_error(batch_id, location_id=None):
    """Return ``None`` if the current user may write to this upload batch,
    else a ``(json, status)`` error. The batch must exist, belong to the given
    location (when the caller names one) and sit on a location the user manages.
    """
    from .models import UploadBatch
    ct_session = get_ct_session()
    try:
        batch = ct_session.query(UploadBatch).get(batch_id) if batch_id else None
        if batch is None:
            return jsonify({'error': _('Batch не знайдено')}), 404
        if location_id is not None and int(location_id) != batch.location_id:
            return jsonify({'error': _('Локація не відповідає batch')}), 400
        if not _user_can_manage_location(ct_session, batch.location_id):
            return jsonify({'error': _('Ви не керуєте цією локацією.')}), 403
        return None
    finally:
        close_ct_session()


def _location_manage_error(location_id):
    """``None`` if the current user manages ``location_id``, else a 403 reply."""
    ct_session = get_ct_session()
    try:
        if _user_can_manage_location(ct_session, int(location_id)):
            return None
    finally:
        close_ct_session()
    current_app.logger.warning(
        f"[ct-manage] refused user={current_user.id} location_id={location_id!r} (not managed)")
    return jsonify({'success': False, 'error': _('Ви не керуєте цією локацією.')}), 403


@camera_traps_bp.route('/api/create-batch', methods=['POST'])
@login_required
@role_required('manager')
def create_batch(lang_code):
    """Create a new batch for file upload."""
    try:
        data = request.get_json(silent=True) or {}
        location_id = data.get('location_id')
        total_files = data.get('total_files', 0)

        if not location_id:
            current_app.logger.warning(
                f"[ct-upload] create-batch rejected (no location_id) user={current_user.id}")
            return jsonify({'error': _('Location ID is required')}), 400

        refused = _location_manage_error(location_id)
        if refused:
            return refused

        # Optional clock correction for the whole batch (/upload-fast). Validated
        # here so a malformed value is refused before any photo is written.
        from .utils import parse_time_offset
        try:
            time_offset_seconds = parse_time_offset(data.get('time_offset_seconds'))
        except ValueError:
            current_app.logger.warning(
                f"[ct-upload] create-batch rejected (bad time offset) user={current_user.id} "
                f"value={data.get('time_offset_seconds')!r}")
            return jsonify({'error': _('Некоректний зсув часу')}), 400

        # Storage guard: refuse to start a NEW upload when free space is below the
        # minimum (an in-progress upload is unaffected — this only runs here). If
        # free space can't be determined, allow the upload rather than false-block.
        from .background_tasks import get_storage_disk_usage
        _free = (get_storage_disk_usage() or {}).get('free_bytes')
        if _free is not None and _free < MIN_UPLOAD_FREE_BYTES:
            current_app.logger.warning(
                f"[ct-upload] create-batch BLOCKED (low storage) user={current_user.id} "
                f"location_id={location_id} free_mb={_free // (1024 * 1024)} min_mb={MIN_UPLOAD_FREE_MB}")
            return jsonify({
                'error': _('Недостатньо місця у сховищі — потрібно щонайменше %(min)s МБ вільного простору.',
                           min=MIN_UPLOAD_FREE_MB)
            }), 507

        from .utils import create_upload_batch
        batch_id = create_upload_batch(int(location_id), current_user.id, total_files,
                                       time_offset_seconds=time_offset_seconds)
        current_app.logger.info(
            f"[ct-upload] create-batch OK user={current_user.id} location_id={location_id} "
            f"total_files={total_files} batch={batch_id} time_offset_s={time_offset_seconds}")

        # Pause AI classification while this upload runs (lease-based; refreshed
        # by process-single heartbeats and cleared after grouping). Best-effort —
        # never blocks the upload. See ai_runner.pause_ai_classification.
        from .ai_runner import pause_ai_classification
        pause_ai_classification()

        return jsonify({
            'success': True,
            'batch_id': batch_id,
            'time_offset_seconds': time_offset_seconds,
            'message': _('Batch створено успішно')
        }), 201
        
    except Exception as e:
        current_app.logger.exception(
            f"[ct-upload] create-batch FAILED user={getattr(current_user, 'id', '?')} "
            f"location_id={locals().get('location_id')!r} total_files={locals().get('total_files')!r}")
        return jsonify({'error': _('Помилка створення batch') + f' [{type(e).__name__}]'}), 500

@camera_traps_bp.route('/upload/process-single', methods=['POST'])
@login_required
@role_required('manager')
def process_single_upload(lang_code):
    """Process a single file as part of a batch."""
    try:
        location_id = request.form.get('location_id')
        batch_id = request.form.get('batch_id')
        uploaded_file = request.files.get('file')
        save_original = request.form.get('save_original', 'true').lower() == 'true'

        # Second storage gate (see MIN_ORIGINALS_FREE_GB): keep accepting photos
        # but stop writing full-size originals once the volume is low. The page
        # normally prevents this, so reaching it means the disk dropped mid-batch
        # or the client ignored the gate — either way the server decides.
        if save_original:
            _allowed, _free = originals_allowed()
            if not _allowed:
                save_original = False
                if batch_id not in _originals_blocked_batches:
                    if len(_originals_blocked_batches) > 500:
                        _originals_blocked_batches.clear()
                    _originals_blocked_batches.add(batch_id)
                    current_app.logger.warning(
                        f"[ct-upload] originals BLOCKED (low storage) user={current_user.id} "
                        f"batch={batch_id} free_gb={_free / (1024 ** 3):.1f} "
                        f"min_gb={MIN_ORIGINALS_FREE_GB} — storing thumbnails only")

        if not all([location_id, batch_id, uploaded_file]):
            current_app.logger.warning(
                f"[ct-upload] process-single rejected (missing params) user={current_user.id} "
                f"location_id={location_id!r} batch={batch_id!r} has_file={bool(uploaded_file)}")
            return jsonify({'error': _('Відсутні обов\'язкові параметри')}), 400

        if not uploaded_file.filename:
            current_app.logger.warning(
                f"[ct-upload] process-single rejected (empty filename) user={current_user.id} batch={batch_id!r}")
            return jsonify({'error': _('Файл не передано')}), 400

        refused = _batch_access_error(batch_id, location_id)
        if refused:
            return refused

        from .utils import process_single_photo
        photo_id = process_single_photo(
            uploaded_file,
            int(location_id),
            current_user.id,
            batch_id,
            save_original=save_original
        )

        # Keep the AI-pause lease alive while the upload is in progress. Throttled
        # (writes at most ~once per half-TTL) so it is near-free per photo.
        from .ai_runner import heartbeat_ai_pause
        heartbeat_ai_pause()

        return jsonify({
            'success': True,
            'photo_id': photo_id,
            'message': _('Файл успішно завантажено')
        }), 200
        
    except ValueError as e:
        # Expected/validation errors (e.g. bad filename pattern, duplicate) — the
        # client auto-retries transient ones, so log at debug to avoid flooding.
        current_app.logger.debug(
            f"[ct-upload] process-single ValueError user={getattr(current_user, 'id', '?')} "
            f"batch={locals().get('batch_id')!r} file={getattr(locals().get('uploaded_file'), 'filename', '?')!r}: {e}")
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.exception(
            f"[ct-upload] process-single FAILED user={getattr(current_user, 'id', '?')} "
            f"batch={locals().get('batch_id')!r} location_id={locals().get('location_id')!r} "
            f"file={getattr(locals().get('uploaded_file'), 'filename', '?')!r}")
        return jsonify({'error': _('Помилка обробки файлу') + f' [{type(e).__name__}]'}), 500

@camera_traps_bp.route('/api/finalize-batch', methods=['POST'])
@login_required
@role_required('manager')
def finalize_batch(lang_code):
    """Finalise the batch and group photos into series."""
    try:
        data = request.json
        batch_id = data.get('batch_id')
        
        if not batch_id:
            return jsonify({'error': _('Необхідний ID для batch')}), 400

        refused = _batch_access_error(batch_id)
        if refused:
            return refused

        from .utils import group_batch_into_series
        grouped_photos = group_batch_into_series(batch_id)
        
        return jsonify({
            'success': True,
            'grouped_photos': grouped_photos,
            'message': _('Batch успішно завершено та згруповано в серії')
        }), 200
        
    except ValueError as e:
        current_app.logger.warning(
            f"[ct-upload] finalize-batch rejected user={getattr(current_user, 'id', '?')} "
            f"batch={locals().get('batch_id')!r}: {e}")
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.exception(
            f"[ct-upload] finalize-batch FAILED user={getattr(current_user, 'id', '?')} "
            f"batch={locals().get('batch_id')!r}")
        return jsonify({'error': _('Помилка завершення batch') + f' [{type(e).__name__}]'}), 500

@camera_traps_bp.route('/api/batch-status/<batch_id>')
@login_required
@role_required('manager')
def get_batch_status_api(lang_code, batch_id):
    """Return the batch status."""
    try:
        refused = _batch_access_error(batch_id)
        if refused:
            return refused
        from .utils import get_batch_status
        status = get_batch_status(batch_id)
        
        if not status:
            current_app.logger.warning(
                f"[ct-upload] batch-status not found user={getattr(current_user, 'id', '?')} batch={batch_id!r}")
            return jsonify({'error': _('Batch не знайдено')}), 404

        return jsonify(status), 200

    except Exception as e:
        current_app.logger.exception(
            f"[ct-upload] batch-status FAILED user={getattr(current_user, 'id', '?')} batch={batch_id!r}")
        return jsonify({'error': _('Помилка отримання статусу batch') + f' [{type(e).__name__}]'}), 500

# ═════════════════════════════════════════════════════════════════════════════
# /upload-fast — parallel path for large photo sets (10k–100k+).
# Co-exists with the legacy /upload. Shares create-batch /
# process-single / batch-status. Differs in:
#   • separate page with a parallel JS uploader and polling finalisation
#   • finalize-batch-async — returns 202, grouping runs in a background thread
#   • uploaded-files endpoint for resumable recovery
# ═════════════════════════════════════════════════════════════════════════════

@camera_traps_bp.route('/upload-fast', methods=['GET'])
@login_required
@role_required('manager')
def upload_fast(lang_code):
    """New upload page (Beta). Location-selection logic is identical to
    legacy `upload`; only the template and finalisation step differ."""
    ct_session = get_ct_session()
    try:
        form = UploadForm()
        user_inst_ids = ct_access.manage_institution_ids(current_user)
        is_admin = current_user.has_role('admin')

        if is_admin:
            locations = ct_session.query(Location).order_by(Location.name).all()
        elif user_inst_ids:
            locations = ct_session.query(Location)\
                .join(location_institutions, Location.id == location_institutions.c.location_id)\
                .filter(location_institutions.c.institution_id.in_(user_inst_ids))\
                .order_by(Location.name).distinct().all()
        else:
            locations = []

        form.location.choices = (
            [(-1, _('-- Будь ласка, виберіть --'))]
            + [(loc.id, loc.name) for loc in locations]
            + [(0, _('*** СТВОРИТИ НОВЕ МІСЦЕ ***'))]
        )

        if is_admin:
            institutions_list = Institution.query.order_by(Institution.name_uk).all()
        else:
            institutions_list = ct_access.manage_institutions(current_user)

        all_loc_inst_records = ct_session.query(location_institutions).all()
        loc_to_inst = {}
        for record in all_loc_inst_records:
            loc_to_inst.setdefault(record.location_id, []).append(record.institution_id)

        # Per-location stats for the map filters: total uploaded photos and the
        # capture-date span (placeholder 1900 dates excluded so they read as
        # "undated"). One grouped query over observations.
        loc_ids = [loc.id for loc in locations]
        stats_map = {}
        if loc_ids:
            _min_valid = datetime(2010, 1, 1)
            stat_rows = ct_session.query(
                Observation.location_id,
                func.sum(Observation.photo_count),
                func.min(case((Observation.series_start_time >= _min_valid,
                               Observation.series_start_time))),
                func.max(case((Observation.series_end_time >= _min_valid,
                               Observation.series_end_time))),
            ).filter(Observation.location_id.in_(loc_ids))\
             .group_by(Observation.location_id).all()
            for lid, n, dmin, dmax in stat_rows:
                stats_map[lid] = (int(n or 0), dmin, dmax)

        max_photo_count = 0
        locations_data = []
        for loc in locations:
            n, dmin, dmax = stats_map.get(loc.id, (0, None, None))
            cnt = n or (loc.photo_count or 0)
            if cnt > max_photo_count:
                max_photo_count = cnt
            locations_data.append({
                'id': loc.id,
                'name': loc.name,
                'latitude': float(loc.latitude),
                'longitude': float(loc.longitude),
                'institution_ids': loc_to_inst.get(loc.id, []),
                'photo_count': cnt,
                'date_start': dmin.date().isoformat() if dmin else None,
                'date_end': dmax.date().isoformat() if dmax else None,
            })

        # Storage gate for the upload button: if free space is below the minimum,
        # the page still opens but the button is shown disabled with a message.
        # (The authoritative check is server-side in create_batch.)
        from .background_tasks import get_storage_disk_usage
        _free = (get_storage_disk_usage() or {}).get('free_bytes')
        upload_allowed = (_free is None) or (_free >= MIN_UPLOAD_FREE_BYTES)
        free_mb = int(_free // (1024 * 1024)) if _free is not None else None

        # Second gate: uploading still works, but the "keep originals" checkbox
        # is disabled so the browser compresses instead of sending full frames
        # the server would refuse to keep anyway.
        keep_originals_allowed = (_free is None) or (_free >= MIN_ORIGINALS_FREE_BYTES)

        return render_template(
            'upload_fast.html',
            form=form,
            locations_data=locations_data,
            max_photo_count=max_photo_count,
            geoserver_url=current_app.config['GEOSERVER_URL'],
            institutions=institutions_list,
            upload_allowed=upload_allowed,
            free_mb=free_mb,
            min_free_mb=MIN_UPLOAD_FREE_MB,
            keep_originals_allowed=keep_originals_allowed,
            min_originals_free_gb=MIN_ORIGINALS_FREE_GB,
        )
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/finalize-batch-async', methods=['POST'])
@login_required
@role_required('manager')
def finalize_batch_async(lang_code):
    """Move the batch to 'ready_to_group' and start background grouping.
    Returns 202 Accepted with batch_id; the client polls /api/batch-status."""
    try:
        data = request.json or {}
        batch_id = data.get('batch_id')
        if not batch_id:
            return jsonify({'error': _('Необхідний ID для batch')}), 400

        refused = _batch_access_error(batch_id)
        if refused:
            return refused

        ct_session = get_ct_session()
        try:
            from .models import UploadBatch
            batch = ct_session.query(UploadBatch).get(batch_id)
            if not batch:
                return jsonify({'error': _('Batch не знайдено')}), 404
            if batch.status not in ('uploading', 'failed'):
                # 'failed' is allowed as a retry; 'completed' / 'grouping' / 'ready_to_group' are not
                return jsonify({
                    'error': _("Batch у стані '%(s)s', фіналізація неможлива",
                               s=batch.status)
                }), 409
            batch.status = 'ready_to_group'
            batch.error_message = None
            ct_session.commit()
        finally:
            close_ct_session()

        from .fast_upload import start_async_grouping
        start_async_grouping(batch_id)

        return jsonify({
            'success': True,
            'batch_id': batch_id,
            'message': _('Групування запущено у фоні. Очікуйте...')
        }), 202

    except Exception as e:
        current_app.logger.exception(
            f"[ct-upload] finalize-async FAILED user={getattr(current_user, 'id', '?')} "
            f"batch={locals().get('batch_id')!r}")
        return jsonify({'error': _('Помилка фіналізації batch') + f' [{type(e).__name__}]'}), 500


@camera_traps_bp.route('/api/batch/<batch_id>/uploaded-files', methods=['GET'])
@login_required
@role_required('manager')
def batch_uploaded_files(lang_code, batch_id):
    """List of (original_filename, captured_at) for files already uploaded in this batch.
    Used by upload_fast.html for resumable uploads: on session restore the JS
    skips files that are already on the server."""
    refused = _batch_access_error(batch_id)
    if refused:
        return refused
    ct_session = get_ct_session()
    try:
        rows = ct_session.query(Photo.original_filename, Photo.captured_at)\
            .filter(Photo.upload_batch_id == batch_id).all()
        return jsonify({
            'batch_id': batch_id,
            'count': len(rows),
            'files': [
                {'original_filename': fn,
                 'captured_at': ts.isoformat() if ts else None}
                for fn, ts in rows
            ]
        }), 200
    except Exception as e:
        current_app.logger.error(f"Error listing batch files: {e}")
        return jsonify({'error': _('Помилка отримання списку файлів')}), 500
    finally:
        close_ct_session()


# ═════════════════════════════════════════════════════════════════════════════
# /upload-video — video clips, cut into frames in the browser.
#
# Camera traps shoot video as well as stills, and until now those observations
# were simply lost: the module accepts JPEG only. A clip is cut at one frame per
# second, so ten seconds of footage becomes a ten-photo series and 70 MB becomes
# roughly 3 MB.
#
# The cutting happens in the browser (static/js/video_slice.js). For AVI/MJPG it
# needs no decoding at all — every frame in the stream is already a complete
# JPEG — which keeps whole clips off the wire and off a disk that is 93% full.
# A format the browser cannot open is reported as unsupported rather than
# half-processed.
#
# Frames then go through the ordinary process-single / finalize-batch-async path;
# nothing on /upload or /upload-fast is touched. The one thing this page adds is
# the capture time, which video frames cannot carry themselves. See
# video_upload.py for why the server, and not the client, decides what it is.
# ═════════════════════════════════════════════════════════════════════════════

# Open to managers since 2026-11-03. Most clips now get their time from the
# file header or from the operator's own eyes on the first frame, shown side by
# side before anything is written, so a wrong time is no longer invisible.
# Frames go only to locations the user manages (_batch_access_error).
@camera_traps_bp.route('/upload-video', methods=['GET'])
@login_required
@role_required('manager')
def upload_video(lang_code):
    """Video upload page. Location selection mirrors upload_fast exactly."""
    from .video_upload import list_profiles

    ct_session = get_ct_session()
    try:
        form = UploadForm()
        locations, locations_data, institutions_list = _accessible_locations(ct_session)

        form.location.choices = (
            [(-1, _('-- Будь ласка, виберіть --'))]
            + [(loc.id, loc.name) for loc in locations]
            + [(0, _('*** СТВОРИТИ НОВЕ МІСЦЕ ***'))]
        )

        # The shared helper leaves coordinates out; the map on this page needs
        # them, so they are added here rather than widening the helper and
        # touching the pages that already use it.
        coordinates = {loc.id: (float(loc.latitude), float(loc.longitude))
                       for loc in locations}
        for entry in locations_data:
            lat, lon = coordinates.get(entry['id'], (None, None))
            entry['latitude'] = lat
            entry['longitude'] = lon

        from .background_tasks import get_storage_disk_usage
        _free = (get_storage_disk_usage() or {}).get('free_bytes')
        upload_allowed = (_free is None) or (_free >= MIN_UPLOAD_FREE_BYTES)

        return render_template(
            'upload_video.html',
            form=form,
            locations_data=locations_data,
            institutions=institutions_list,
            geoserver_url=current_app.config['GEOSERVER_URL'],
            camera_profiles=list_profiles(),
            upload_allowed=upload_allowed,
            free_mb=int(_free // (1024 * 1024)) if _free is not None else None,
            min_free_mb=MIN_UPLOAD_FREE_MB,
        )
    finally:
        close_ct_session()


def _frames_from_request(field='frames'):
    """The frames of one clip, in order, as raw bytes."""
    files = request.files.getlist(field)
    if not files:
        raise ValueError(_('Кадри не передано'))
    return [f.read() for f in files]


@camera_traps_bp.route('/api/video/calibrate', methods=['POST'])
@login_required
@role_required('manager')
def video_calibrate(lang_code):
    """Teach the reader a camera model from frames plus what the operator reads.

    The operator types the date and time they can see; everything else — which
    digits look like what, whether fields are zero-padded, whether seconds are
    printed at all — is worked out from the frames.
    """
    from .video_upload import (CODE_OVERLAY_UNSUPPORTED, VideoUploadError,
                               calibrate, save_profile)

    try:
        name = (request.form.get('name') or '').strip()
        if not name:
            return jsonify({'error': _('Вкажіть назву камери')}), 400

        date_order = request.form.get('date_order', 'ymd')
        hour_format = request.form.get('hour_format', '24')
        year_width = int(request.form.get('year_width', 4))

        stamps = []
        for raw in request.form.getlist('timestamps'):
            try:
                stamps.append(datetime.fromisoformat(raw))
            except ValueError:
                return jsonify({'error': _('Невірний формат дати й часу')}), 400

        clips = [_frames_from_request(f'clip{index}') for index in range(len(stamps))]

        profile = calibrate(clips, stamps, date_order, hour_format,
                            year_width, name=name)
        profile_id = save_profile(name, profile, current_user.id)

        # Digits this camera has not shown yet would read as unknown later, so
        # the page can ask for one more clip now instead of letting a clip fail
        # in the middle of a long upload.
        missing = sorted(set('0123456789') - set(profile.templates))

        return jsonify({
            'success': True,
            'profile_id': profile_id,
            'layout': profile.layout,
            'padded': profile.padded,
            'has_seconds': profile.has_seconds,
            'missing_digits': missing,
        }), 200

    except VideoUploadError as e:
        if getattr(e, 'code', None) == CODE_OVERLAY_UNSUPPORTED:
            return jsonify({'error': _(
                'Ця камера друкує час просто поверх зображення, а не на окремій '
                'смузі. Така розкладка поки не читається.')}), 400
        return jsonify({'error': str(e)}), 400
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception:
        current_app.logger.exception(
            f"[ct-video] calibrate FAILED user={getattr(current_user, 'id', '?')}")
        return jsonify({'error': _('Помилка калібрування')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/video/read-clip', methods=['POST'])
@login_required
@role_required('manager')
def video_read_clip(lang_code):
    """Read one clip's capture time and hand back a signed token for its frames.

    Nothing is written here. The page shows the operator the strip of pixels the
    reading came from next to the date it produced, so a wrong date order is
    caught by eye before any row reaches the database.
    """
    from .video_upload import (VideoUploadError, issue_clip_token, load_profile,
                               read_clip)

    try:
        batch_id = request.form.get('batch_id')
        filename = request.form.get('filename', '')
        profile_id = request.form.get('profile_id')
        if not batch_id or not profile_id:
            return jsonify({'error': _('Відсутні обов\'язкові параметри')}), 400

        step_seconds = float(request.form.get('step_seconds', 1.0))
        frames = _frames_from_request()

        profile = load_profile(int(profile_id))
        result = read_clip(frames, profile, filename, step_seconds)

        result['token'] = issue_clip_token(
            batch_id, filename, datetime.fromisoformat(result['start']),
            step_seconds, result['card_index'], result['offsets'])
        result['success'] = True
        return jsonify(result), 200

    except (VideoUploadError, ValueError) as e:
        return jsonify({'error': str(e)}), 400
    except Exception:
        current_app.logger.exception(
            f"[ct-video] read-clip FAILED user={getattr(current_user, 'id', '?')} "
            f"batch={request.form.get('batch_id')!r}")
        return jsonify({'error': _('Помилка читання часу зйомки')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/video/metadata', methods=['POST'])
@login_required
@role_required('manager')
def video_read_metadata(lang_code):
    """What a clip's container header says about when it was taken.

    The browser sends the header only (the moov box of an MP4/MOV, or the head
    of an AVI). Nothing is written: the page shows the result next to the first
    frame and the operator confirms or corrects it.
    """
    from .video_metadata import MAX_HEADER_BYTES, container_times

    header = request.files.get('header')
    if header is None:
        return jsonify({'error': _('Відсутні обов\'язкові параметри')}), 400
    data = header.read(MAX_HEADER_BYTES + 1)
    try:
        return jsonify(container_times(data)), 200
    except Exception:
        current_app.logger.exception(
            f"[ct-video] metadata FAILED user={getattr(current_user, 'id', '?')}")
        return jsonify({'container': None, 'created': None, 'duration': None,
                        'plausible': False}), 200


@camera_traps_bp.route('/api/video/sign-clip', methods=['POST'])
@login_required
@role_required('manager')
def video_sign_clip(lang_code):
    """Sign a start time the operator confirmed (from metadata or typed in).

    The counterpart of read-clip for clips whose time is not read off the
    pixels. Frames are then dated start + k * step, exactly as for a clip read
    from its strip.
    """
    from .video_upload import (CODE_IMPLAUSIBLE_START, START_SOURCES,
                               VideoUploadError, issue_clip_token, operator_start)

    try:
        batch_id = request.form.get('batch_id')
        filename = request.form.get('filename', '')
        source = request.form.get('source', 'manual')
        if not batch_id or not filename or source not in START_SOURCES:
            return jsonify({'error': _('Відсутні обов\'язкові параметри')}), 400

        step_seconds = float(request.form.get('step_seconds', 1.0))
        start = operator_start(request.form.get('start', ''))

        current_app.logger.info(
            f"[ct-video] sign-clip user={current_user.id} batch={batch_id} "
            f"file={filename!r} start={start.isoformat()} source={source}")

        return jsonify({
            'success': True,
            'start': start.isoformat(timespec='seconds'),
            'offsets': [],
            'card_index': None,
            'token': issue_clip_token(batch_id, filename, start, step_seconds, None),
        }), 200

    except VideoUploadError as e:
        if getattr(e, 'code', None) == CODE_IMPLAUSIBLE_START:
            return jsonify({'error': _(
                'Неправдоподібний час початку: рік раніше 2005 або дата в '
                'майбутньому. Перевірте годинник камери.')}), 400
        return jsonify({'error': str(e)}), 400
    except ValueError as e:
        return jsonify({'error': str(e)}), 400


@camera_traps_bp.route('/api/video/process-frame', methods=['POST'])
@login_required
@role_required('manager')
def video_process_frame(lang_code):
    """Store one frame of a clip, with the capture time its token dictates."""
    from .video_upload import VideoUploadError, frame_capture_time

    try:
        location_id = request.form.get('location_id')
        batch_id = request.form.get('batch_id')
        token = request.form.get('token')
        clip_name = request.form.get('filename', '')
        uploaded_file = request.files.get('file')

        if not all([location_id, batch_id, token, uploaded_file]):
            return jsonify({'error': _('Відсутні обов\'язкові параметри')}), 400

        denied = _batch_access_error(batch_id, location_id)
        if denied is not None:
            return denied

        frame_index = int(request.form.get('frame_index', 0))
        captured_at = frame_capture_time(token, batch_id, clip_name, frame_index)

        from .utils import process_single_photo
        photo_id = process_single_photo(
            uploaded_file,
            int(location_id),
            current_user.id,
            batch_id,
            save_original=request.form.get('save_original', 'true').lower() == 'true',
            captured_at_override=captured_at,
        )

        from .ai_runner import heartbeat_ai_pause
        heartbeat_ai_pause()

        return jsonify({'success': True, 'photo_id': photo_id,
                        'captured_at': captured_at.isoformat()}), 200

    except (VideoUploadError, ValueError) as e:
        return jsonify({'error': str(e)}), 400
    except Exception:
        current_app.logger.exception(
            f"[ct-video] process-frame FAILED user={getattr(current_user, 'id', '?')} "
            f"batch={request.form.get('batch_id')!r}")
        return jsonify({'error': _('Помилка обробки кадру')}), 500


# ═════════════════════════════════════════════════════════════════════════════
# EXTERNAL DEEPFAUNE CLASSIFICATION IMPORT (CSV) — per location.
# Overlays the best local results (MDR) onto ALREADY uploaded photos. Does not
# touch server-side DF+MDS predictions (separate ai_models by level_id). Logic
# lives in classification_import.py. Two-step UX: preview (dry-run) → run (commit).
# ═════════════════════════════════════════════════════════════════════════════
def _accessible_locations(ct_session):
    """Return locations accessible to the current user, plus JS-filter data
    keyed by institution. Shared logic with upload/upload_fast."""
    user_inst_ids = ct_access.manage_institution_ids(current_user)
    is_admin = current_user.has_role('admin')
    if is_admin:
        locations = ct_session.query(Location).order_by(Location.name).all()
        institutions_list = Institution.query.order_by(Institution.name_uk).all()
    elif user_inst_ids:
        locations = ct_session.query(Location)\
            .join(location_institutions, Location.id == location_institutions.c.location_id)\
            .filter(location_institutions.c.institution_id.in_(user_inst_ids))\
            .order_by(Location.name).distinct().all()
        institutions_list = ct_access.manage_institutions(current_user)
    else:
        locations, institutions_list = [], []

    loc_to_inst = {}
    for record in ct_session.query(location_institutions).all():
        loc_to_inst.setdefault(record.location_id, []).append(record.institution_id)

    locations_data = [{
        'id': loc.id,
        'name': loc.name,
        'institution_ids': loc_to_inst.get(loc.id, []),
    } for loc in locations]
    return locations, locations_data, institutions_list


@camera_traps_bp.route('/import-classification', methods=['GET'])
@login_required
@role_required('manager')
def import_classification(lang_code):
    ct_session = get_ct_session()
    try:
        from .classification_import import get_import_levels
        locations, locations_data, institutions_list = _accessible_locations(ct_session)
        location_choices = [(-1, _('-- Будь ласка, виберіть локацію --'))] + \
                           [(loc.id, loc.name) for loc in locations]
        levels = [
            {'id': lv.id, 'code': lv.code, 'name': lv.name}
            for lv in get_import_levels(ct_session)
        ]
        # Verifiers for the "manual verifications (level 4)" mode: system users
        # who may identify (ct_verifier and above).
        verifiers = sorted(
            (u for u in User.query.all() if u.has_role('ct_verifier')),
            key=lambda u: u.full_name.lower()
        )
        verifier_choices = [(u.id, u.full_name) for u in verifiers]
        return render_template(
            'import_classification.html',
            location_choices=location_choices,
            level_choices=levels,
            verifier_choices=verifier_choices,
            locations_data=locations_data,
            institutions=institutions_list,
        )
    finally:
        close_ct_session()


def _read_uploaded_csv():
    """Parse the uploaded CSV from request.files['file'].
    Returns (rows, errors). rows=None means a fatal error (errors[0] contains the message)."""
    from .classification_import import parse_deepfaune_csv
    f = request.files.get('file')
    if not f or not f.filename:
        return None, [_('Файл не передано')]
    return parse_deepfaune_csv(f.stream)


@camera_traps_bp.route('/import-classification/preview', methods=['POST'])
@login_required
@role_required('manager')
def import_classification_preview(lang_code):
    from .classification_import import preview_import
    location_id = request.form.get('location_id', type=int)
    if not location_id or location_id <= 0:
        return jsonify({'error': _('Оберіть локацію')}), 400
    refused = _location_manage_error(location_id)
    if refused:
        return refused
    rows, errors = _read_uploaded_csv()
    if rows is None:
        return jsonify({'error': errors[0]}), 400
    ct_session = get_ct_session()
    try:
        stats = preview_import(ct_session, location_id, rows)
        stats['parse_errors'] = errors[:20]
        stats['parse_error_count'] = len(errors)
        return jsonify(stats), 200
    except Exception as e:
        current_app.logger.exception(f"import-classification preview failed: {e}")
        return jsonify({'error': _('Помилка прев’ю імпорту')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/import-classification/run', methods=['POST'])
@login_required
@role_required('manager')
def import_classification_run(lang_code):
    from .classification_import import run_import, get_import_levels
    location_id = request.form.get('location_id', type=int)
    level_id = request.form.get('level_id', type=int)
    if not location_id or location_id <= 0:
        return jsonify({'error': _('Оберіть локацію')}), 400
    refused = _location_manage_error(location_id)
    if refused:
        return refused
    if not level_id:
        return jsonify({'error': _('Оберіть рівень моделі')}), 400
    rows, errors = _read_uploaded_csv()
    if rows is None:
        return jsonify({'error': errors[0]}), 400
    ct_session = get_ct_session()
    try:
        # Validate: the level must be among those allowed for import.
        allowed_level_ids = {lv.id for lv in get_import_levels(ct_session)}
        if level_id not in allowed_level_ids:
            return jsonify({'error': _('Недопустимий рівень моделі')}), 400
        report = run_import(ct_session, location_id, rows, level_id, user_id=current_user.id)
        ct_session.commit()
        report['success'] = True
        report['parse_error_count'] = len(errors)
        return jsonify(report), 200
    except Exception as e:
        ct_session.rollback()
        current_app.logger.exception(f"import-classification run failed: {e}")
        return jsonify({'error': _('Помилка імпорту класифікації')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/import-classification/verification/preview', methods=['POST'])
@login_required
@role_required('manager')
def import_verification_preview(lang_code):
    """Dry-run preview for the human-verification import (level 4)."""
    from .verification_import import preview_verification_import
    location_id = request.form.get('location_id', type=int)
    if not location_id or location_id <= 0:
        return jsonify({'error': _('Оберіть локацію')}), 400
    refused = _location_manage_error(location_id)
    if refused:
        return refused
    rows, errors = _read_uploaded_csv()
    if rows is None:
        return jsonify({'error': errors[0]}), 400
    ct_session = get_ct_session()
    try:
        stats = preview_verification_import(ct_session, location_id, rows)
        stats['parse_errors'] = errors[:20]
        stats['parse_error_count'] = len(errors)
        return jsonify(stats), 200
    except Exception as e:
        current_app.logger.exception(f"verification import preview failed: {e}")
        return jsonify({'error': _('Помилка прев’ю імпорту')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/import-classification/verification/run', methods=['POST'])
@login_required
@role_required('manager')
def import_verification_run(lang_code):
    """Import human-verified DeepFaune classifications as identifications,
    credited to the chosen verifier. Only pending series are written."""
    from .verification_import import run_verification_import
    location_id = request.form.get('location_id', type=int)
    verifier_id = request.form.get('verifier_id', type=int)
    if not location_id or location_id <= 0:
        return jsonify({'error': _('Оберіть локацію')}), 400
    refused = _location_manage_error(location_id)
    if refused:
        return refused
    if not verifier_id:
        return jsonify({'error': _('Оберіть верифікатора')}), 400
    verifier = User.query.get(verifier_id)
    if verifier is None or not verifier.has_role('ct_verifier'):
        return jsonify({'error': _('Недопустимий верифікатор')}), 400
    rows, errors = _read_uploaded_csv()
    if rows is None:
        return jsonify({'error': errors[0]}), 400
    ct_session = get_ct_session()
    try:
        report = run_verification_import(ct_session, location_id, rows, verifier_id)
        ct_session.commit()
        report['success'] = True
        report['parse_error_count'] = len(errors)
        return jsonify(report), 200
    except Exception as e:
        ct_session.rollback()
        current_app.logger.exception(f"verification import run failed: {e}")
        return jsonify({'error': _('Помилка імпорту верифікацій')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/photo/<int:photo_id>')
@camera_traps_bp.route('/observation/<int:observation_id>/photo/<int:photo_index>')
@login_required
def view_photo(lang_code, photo_id=None, observation_id=None, photo_index=None):
    ct_session = get_ct_session()
    try:
        observation = None
        
        # Step 1: Identify the Observation
        if observation_id:
            observation = ct_session.query(Observation).get(observation_id)
        elif photo_id:
            temp_photo = ct_session.query(Photo).get(photo_id)
            if temp_photo:
                observation = temp_photo.observation
        
        if not observation:
            flash(_('Спостереження або фотографію не знайдено.'), 'danger')
            return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))

        # Step 2: Retrieve and sort the photo list
        photos_sorted = sort_series_photos(observation.photos)
        
        if not photos_sorted:
             flash(_('У цьому спостереженні немає фотографій.'), 'warning')
             return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))

        # Step 3: Determine the current photo index
        current_photo_index = 0
        if photo_index is not None:
            if 0 <= photo_index < len(photos_sorted):
                current_photo_index = photo_index
        elif photo_id:
            # Find the index of the photo with the requested ID in the sorted list
            for i, p in enumerate(photos_sorted):
                if p.id == photo_id:
                    current_photo_index = i
                    break
        
        # Retrieve the final, correct photo object from the sorted list
        photo = photos_sorted[current_photo_index]

        # Step 4: Anonymise verifiers. Labels are numbered by first identification
        # across the whole observation, so "Verifier 1" is the same person on every
        # photo of the series, but the name is never sent to the template.
        first_ident = {}
        for p in photos_sorted:
            for ident in p.identifications:
                prev = first_ident.get(ident.user_id)
                if prev is None or ident.id < prev:
                    first_ident[ident.user_id] = ident.id
        label_by_user = {
            uid: _('Верифікатор %(n)d', n=n)
            for n, (uid, _first) in enumerate(
                sorted(first_ident.items(), key=lambda kv: kv[1]), start=1)
        }
        for ident in photo.identifications:
            ident.verifier_label = label_by_user[ident.user_id]
            ident.species_label = species_label(
                ident.species_id, ident.species, g.lang_code)

        # Step 5: Prepare navigation data for the series
        series_photos = []
        for idx, p in enumerate(photos_sorted):
            series_photos.append({
                'id': p.id,
                'index': idx,
                'sequence_number': p.sequence_number,
                'captured_at': p.captured_at.strftime('%H:%M:%S'),
                'is_current': idx == current_photo_index
            })
        
        return render_template('photo_viewer.html', 
                             photo=photo, 
                             observation=observation,
                             series_photos=series_photos,
                             rights_holder=photo_rights_holder(
                                 ct_session, observation.location_id),
                             current_photo_index=current_photo_index)
    except Exception as e:
        current_app.logger.error(f"Error in view_photo: {e}", exc_info=True) # exc_info added for better diagnostics
        flash(_('Помилка завантаження фотографії.'), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    finally:
        close_ct_session()

# --- DASHBOARD API ---
@camera_traps_bp.route('/api/stats/top-species')
def stats_top_species(lang_code):
    """Return chart data based on consensus across completed observations."""
    session = None
    try:
        session = get_ct_session()
        conn = session.connection()

        start_date_str = request.args.get('start_date', '2020-08-01')
        end_date_str = request.args.get('end_date', date.today().strftime('%Y-%m-%d'))
        # institution_id may arrive as multiple values (e.g. ecoregion → set of institutions)
        # OR as a comma-separated string. Collect into a list, as in stats_locations.
        raw_inst_ids = request.args.getlist('institution_id')
        if not raw_inst_ids:
            raw_inst_ids = request.args.get('institution_id', '').split(',')
        selected_inst_ids = [int(i) for i in raw_inst_ids if str(i).isdigit()]

        params = {
            'start_date': start_date_str,
            'end_date': end_date_str
        }

        biotope_ids_str = request.args.get('biotopes', '')
        location_ids = parse_location_ids(request.args.get('locations', ''))
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()]

        user_inst_ids =ct_access.allowed_institution_ids(current_user)
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        # Pass table_alias='l' for raw SQL
        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=selected_inst_ids, table_alias='l'
        )
        params.update(inst_params)

        # --- Step 2: SQL query with consensus logic ---
        
        # Narrow to the requested observations FIRST, then compute consensus over
        # only those. The earlier shape ran the GROUP BY + ROW_NUMBER over the
        # whole identifications ⋈ photos table and applied the filters afterwards,
        # so a one-day chart cost the same as an all-time one (measured: 700 ms
        # either way). Filtering first makes the cost follow the window —
        # 49 ms for a day, 351 ms for all time. Same rewrite as commit 3fa2a60
        # did for get_species_with_ai_predictions.
        eligible_cte_head = """
            WITH EligibleObservations AS (
                SELECT o.id
                FROM observations o
                JOIN locations l ON o.location_id = l.id
        """

        # species_id breaks ties that the vote count and quantity leave open.
        # Without it ROW_NUMBER picks arbitrarily and the chart changes between
        # runs whenever two species tie (11 such observations in the 2025 window
        # alone). DESC means a real species outranks the negative pseudo-rows
        # ('empty', 'not identifiable'), which the `s.id > 0` filter would
        # otherwise drop the observation for. Every ACCEPTED species of a series
        # counts (several since multi-species identification, see consensus.py).
        consensus_cte_tail = """
            ),""" + consensus_ctes(
            """FROM identifications i
                JOIN photos p ON i.photo_id = p.id
                JOIN EligibleObservations eo ON eo.id = p.observation_id""",
            'vote_count DESC, max_quantity DESC, species_id DESC') + "\n"

        query_base = """
            SELECT
                s.id, s.scientific_name, s.common_name_ua, s.common_name_en,
                COUNT(rc.observation_id) as observation_count
            FROM RankedConsensus rc
            JOIN species s ON s.id = rc.species_id
        """

        # Conditions on observations/locations; they all live inside the CTE now.
        conditions = [
            "o.status IN ('completed', 'archived')",
            # Sargable range instead of DATE(o.series_start_time) BETWEEN ...:
            # wrapping the column in a function makes idx_observations_series_start
            # unusable. The end date stays inclusive of the whole day.
            "o.series_start_time >= CAST(:start_date AS date)",
            "o.series_start_time < (CAST(:end_date AS date) + 1)",
            "l." + VALID_LOCATION_SQL,
            inst_condition
        ]

        # QC exclusion (opt-in, authenticated users only). Whitelisted literals,
        # no bind params needed. Correlates on the observations alias 'o'.
        qc_exclude = (
            [f for f in request.args.get('qc_exclude', '').split(',') if f]
            if current_user.is_authenticated else []
        )
        qc_cond = _build_qc_exclusion_cond(qc_exclude, obs_alias='o')
        if qc_cond:
            conditions.append(qc_cond)

        # `IN :param` bound to a plain tuple only works because psycopg2 happens
        # to render tuples as (1,2,3); any other driver raises. Declared as
        # expanding bind params it is SQLAlchemy that does the expansion, so the
        # statement is portable and can be exercised in tests.
        expanding_binds = []
        if biotope_ids:
            # EXISTS, not a join: 314 of 914 locations carry more than one biotope
            # (up to six), so joining location_biotopes multiplied the observation
            # rows and COUNT() counted the same observation once per matching
            # biotope. On a three-biotope filter that inflated the chart by ~26 %
            # and changed which species appeared in it.
            conditions.append("""EXISTS (
                SELECT 1 FROM location_biotopes lb
                WHERE lb.location_id = l.id AND lb.biotope_id IN :biotope_ids
            )""")
            params['biotope_ids'] = list(biotope_ids)
            expanding_binds.append(bindparam('biotope_ids', expanding=True))

        if location_ids:
            conditions.append("l.id IN :location_ids")
            params['location_ids'] = list(location_ids)
            expanding_binds.append(bindparam('location_ids', expanding=True))

        eligible_where = " WHERE " + " AND ".join(conditions)
        # s.id > 0 stays on the outer query: it selects which consensus winners
        # count as species, and must not narrow the consensus vote itself.
        outer_where = " WHERE rc.accepted AND s.id > 0"
        group_by_clause = " GROUP BY s.id, s.scientific_name, s.common_name_ua, s.common_name_en"
        order_by_clause = " ORDER BY observation_count DESC, s.scientific_name ASC"
        limit_clause = " LIMIT 15"

        final_query = (eligible_cte_head + eligible_where + consensus_cte_tail
                       + query_base + outer_where + group_by_clause
                       + order_by_clause + limit_clause)
        
        stmt = text(final_query)
        if expanding_binds:
            stmt = stmt.bindparams(*expanding_binds)
        result = conn.execute(stmt, params).mappings().fetchall()
        
        # --- Step 3: Process results ---
        labels = []
        data = []
        for row in result:
            display_name = row['scientific_name']
            if g.lang_code == 'uk' and row['common_name_ua']:
                display_name = row['common_name_ua']
            elif g.lang_code == 'en' and row['common_name_en']:
                display_name = row['common_name_en']
            
            labels.append(display_name)
            data.append(row['observation_count'])
            
        return jsonify({'labels': labels, 'data': data})

    except Exception as e:
        current_app.logger.error(f"Error fetching top species stats: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load chart data'}), 500
    finally:
        if session:
            close_ct_session()

@camera_traps_bp.route('/api/stats/top-contributors')
def stats_top_contributors(lang_code):
    """Top 10 verifiers by identified series, for the dashboard side panel.

    Split out of the dashboard route because it cost 725 ms of that page's
    ~1.9 s and the cost is structural: every identification in the window
    joined to every photo in it, growing linearly with the data. Nothing here
    is faster than it was — the page simply stops waiting for it.

    Takes the same filters as the page so the panel always matches the cards
    beside it. `biotopes` arrives comma-separated, as on /api/stats/locations
    (the map and this panel are both fed by the same JS); the dashboard FORM
    posts one parameter per biotope instead, hence getlist() there and split()
    here.
    """
    ct_session = get_ct_session()
    try:
        start_date_str = request.args.get('start_date', '2020-08-01')
        end_date_str = request.args.get('end_date', date.today().strftime('%Y-%m-%d'))
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return jsonify({'error': 'Invalid date'}), 400

        raw_inst_ids = request.args.getlist('institution_id')
        if not raw_inst_ids:
            raw_inst_ids = request.args.get('institution_id', '').split(',')
        selected_inst_ids = [int(i) for i in raw_inst_ids if str(i).isdigit()]

        user_inst_ids = ct_access.allowed_institution_ids(current_user)
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=selected_inst_ids,
            table_alias='locations')

        biotope_ids = [int(i) for i in request.args.get('biotopes', '').split(',')
                       if i.isdigit()]
        location_ids = parse_location_ids(request.args.get('locations', ''))

        qc_exclude = (
            [f for f in request.args.get('qc_exclude', '').split(',') if f]
            if current_user.is_authenticated else []
        )
        qc_cond = _build_qc_exclusion_cond(qc_exclude, obs_alias='observations')

        # De-duplicate (user, observation) pairs first, then count. See the
        # dashboard for why this is not count(DISTINCT ...) over the join.
        pairs = (
            ct_session.query(
                Identification.user_id.label('user_id'),
                Photo.observation_id.label('observation_id'),
            ).join(Photo, Identification.photo_id == Photo.id)
            .join(Observation, Photo.observation_id == Observation.id)
            .join(Location, Observation.location_id == Location.id)
            .filter(Photo.captured_at.between(start_date, end_date))
            .filter(text(inst_condition)).params(**inst_params)
        )
        if location_ids:
            pairs = pairs.filter(Location.id.in_(location_ids))
        if biotope_ids:
            pairs = pairs.filter(Location.id.in_(
                select(location_biotopes.c.location_id).where(
                    location_biotopes.c.biotope_id.in_(biotope_ids))))
        pairs = pairs.filter(Location.is_valid.is_(True))
        if qc_cond:
            pairs = pairs.filter(text(qc_cond))

        rows = (
            ct_session.query(pairs.distinct().subquery().c.user_id,
                             func.count().label('observation_count'))
            .group_by('user_id').order_by(func.count().desc()).limit(10).all()
        )

        if not rows:
            return jsonify([])

        # Usernames live in the main database, not ct_db.
        users = User.query.filter(User.id.in_([r.user_id for r in rows])).all()
        user_map = {user.id: user.username for user in users}
        return jsonify([
            {'username': user_map.get(row.user_id, f"Користувач (ID: {row.user_id})"),
             'observation_count': row.observation_count}
            for row in rows
        ])
    except Exception as e:
        current_app.logger.error(f"Error in stats_top_contributors: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load contributors'}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/stats/locations')
def stats_locations(lang_code):
    ct_session = get_ct_session()
    try:
        start_date_str = request.args.get('start_date', '2020-08-01')
        end_date_str = request.args.get('end_date', date.today().strftime('%Y-%m-%d'))
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        
        # Fetch institution IDs (can arrive as a list or a comma-separated string)
        raw_inst_ids = request.args.getlist('institution_id')
        if not raw_inst_ids:
            raw_inst_ids = request.args.get('institution_id', '').split(',')
        selected_inst_ids = [int(i) for i in raw_inst_ids if str(i).isdigit()]

        user_inst_ids = ct_access.allowed_institution_ids(current_user)
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        
        # Apply the filter, specifying the correct alias 'locations' upfront
        inst_condition, inst_params = get_institution_filter(
            user_inst_ids, is_admin, selected_inst_id=selected_inst_ids, table_alias='locations'
        )
        
        biotope_ids_str = request.args.get('biotopes', '')
        biotope_ids = [int(id) for id in biotope_ids_str.split(',') if id.isdigit()]

        # Use inst_condition as-is, without substitution
        query = ct_session.query(
            Location.id, Location.name, Location.latitude, Location.longitude,
            Location.latitude_public, Location.longitude_public,
            func.count(Photo.id).label('photo_count')
        ).join(Observation, Location.id == Observation.location_id)\
        .join(Photo, Observation.id == Photo.observation_id)\
        .filter(Photo.captured_at.between(start_date, end_date))\
        .filter(text(inst_condition)).params(**inst_params)
        
        if biotope_ids:
            # Membership, not a join: a location can belong to several biotopes
            # (314 of 914 do on prod, up to six), and joining location_biotopes
            # multiplied the rows behind count(Photo.id). With three biotopes
            # selected, 194 of 575 markers showed 2–3x their real photo count
            # and the map totalled 1,504,083 photos against 808,460 in the
            # database. Same defect the dashboard carried.
            query = query.filter(Location.id.in_(
                select(location_biotopes.c.location_id).where(
                    location_biotopes.c.biotope_id.in_(biotope_ids))))

        query = query.filter(Location.id.in_(valid_location_id_subquery()))
        # A map: territory centroids (camera position unknown) stay off it.
        query = query.filter(text(coord_quality.precise_sql('locations')))

        # QC exclusion (opt-in, authenticated users only). ORM query joins the
        # Observation model → correlate the subquery on the 'observations' alias.
        qc_exclude = (
            [f for f in request.args.get('qc_exclude', '').split(',') if f]
            if current_user.is_authenticated else []
        )
        qc_cond = _build_qc_exclusion_cond(qc_exclude, obs_alias='observations')
        if qc_cond:
            query = query.filter(text(qc_cond))

        res = query.group_by(Location.id).all()
        coords = CoordView(ct_session, current_user)
        data = []
        for l in res:
            lat, lon = coords.point(l.id, l.latitude, l.longitude,
                                    l.latitude_public, l.longitude_public)
            data.append({'id': l.id, 'name': l.name, 'lat': lat, 'lon': lon,
                         'photo_count': l.photo_count})
        return jsonify(data)
    except Exception as e:
        current_app.logger.error(f"Error in stats_locations: {e}", exc_info=True)
        return jsonify({'error': 'Error'}), 500
    finally:
        close_ct_session()

# --- API FOR THE SPECIES DETAIL ANALYSIS PAGE ---
def _serialize_mann_kendall(mk_row):
    """Turn a SpeciesTrendTest row into the JSON payload for the trend page.

    Numbers are returned raw (formatted client-side); ``verdict`` is the
    localized human-readable trend direction so the template needs no branching.
    """
    verdicts = {
        'increasing': _("зростаючий тренд"),
        'decreasing': _("спадний тренд"),
        'no_trend': _("статистично значущого тренду немає"),
    }
    return {
        'trend': mk_row.trend,
        'verdict': verdicts.get(mk_row.trend, mk_row.trend),
        'tau': float(mk_row.mk_tau) if mk_row.mk_tau is not None else None,
        'p': float(mk_row.mk_p) if mk_row.mk_p is not None else None,
        'sen_slope': float(mk_row.sen_slope) if mk_row.sen_slope is not None else None,
        'n_years': mk_row.n_years,
    }


@camera_traps_bp.route('/api/stats/species-dynamics')
def api_species_dynamics(lang_code):
    """API for fetching chart data from pre-computed analytics tables."""
    ct_session = get_ct_session()
    try:
        species_id = request.args.get('species_id', type=int)
        start_year = request.args.get('start_year', type=int)
        end_year = request.args.get('end_year', type=int)
        scope_type = request.args.get('scope_type', 'global')
        scope_id = request.args.get('scope_id', '')

        if not all([species_id, start_year, end_year]):
            return jsonify({'error': 'Species ID, start year, and end year are required'}), 400
        # Never chart placeholder years (1900 = photo without EXIF).
        start_year = max(start_year, MIN_VALID_CAPTURE_YEAR)

        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user)

        # Check access rights for the requested scope
        if not is_admin:
            if scope_type == 'institution':
                if not scope_id or int(scope_id) not in user_inst_ids:
                    return jsonify({'error': 'Access denied'}), 403
            elif scope_type == 'ecoregion':
                user_ecoregions = {
                    inst.ecoregion_uk for inst in ct_access.allowed_institutions(current_user)
                    if inst.ecoregion_uk
                } if current_user.is_authenticated else set()
                if scope_id not in user_ecoregions:
                    return jsonify({'error': 'Access denied'}), 403
            elif scope_type == 'global' and user_inst_ids:
                # For non-admins with global scope — filter seasonal data by their locations,
                # but use the global scope for trends (best available approximation)
                pass

        # Location filter for seasonal data
        loc_filter = None
        if scope_type == 'institution' and scope_id:
            loc_filter = select(location_institutions.c.location_id).where(
                location_institutions.c.institution_id == int(scope_id))
        elif scope_type == 'ecoregion' and scope_id:
            eco_inst_ids = [i.id for i in Institution.query.filter_by(ecoregion_uk=scope_id).all()]
            if eco_inst_ids:
                loc_filter = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id.in_(eco_inst_ids))
        elif scope_type == 'global' and not is_admin and user_inst_ids:
            loc_filter = select(location_institutions.c.location_id).where(
                location_institutions.c.institution_id.in_(user_inst_ids))
        elif scope_type == 'global' and not is_admin:
            # No institution (anonymous, self-registered, or rights waiting for an
            # agreement): public locations only, as in the other scope filters.
            # Without this the seasonal chart summed every location.
            loc_filter = select(Location.id).where(Location.visibility_level == 0)

        # 1. Seasonal activity
        seasonal_q = ct_session.query(
            LocationMonthlyActivity.year,
            LocationMonthlyActivity.month,
            func.sum(LocationMonthlyActivity.detection_count).label('observation_count')
        ).filter(
            LocationMonthlyActivity.species_id == species_id,
            LocationMonthlyActivity.year.between(start_year, end_year)
        )
        if loc_filter is not None:
            seasonal_q = seasonal_q.filter(LocationMonthlyActivity.location_id.in_(loc_filter))
        seasonal_q = seasonal_q.group_by(LocationMonthlyActivity.year, LocationMonthlyActivity.month)\
            .order_by(LocationMonthlyActivity.year, LocationMonthlyActivity.month).all()

        seasonal_data = [{'year': r.year, 'month': r.month, 'count': r.observation_count}
                         for r in seasonal_q]

        # 2. Annual trend (pre-computed for the scope)
        yearly_q = ct_session.query(SpeciesYearlyTrend).filter(
            SpeciesYearlyTrend.species_id == species_id,
            SpeciesYearlyTrend.year.between(start_year, end_year),
            SpeciesYearlyTrend.scope_type == scope_type,
            SpeciesYearlyTrend.scope_id == scope_id
        ).order_by(SpeciesYearlyTrend.year).all()

        yearly_data = [{
            'year': r.year,
            'mean_dr_index': float(r.mean_dr_index),
            'lower_ci': float(r.lower_ci),
            'upper_ci': float(r.upper_ci)
        } for r in yearly_q]

        # 3. Mann–Kendall trend test (pre-computed for this scope, if available).
        # A row exists ONLY when there were enough years of data, so "row → show,
        # no row → show nothing" keeps the page from breaking on thin scopes.
        #
        # Defensive: the precompute table may not exist yet (fresh deploy before
        # `python -m scripts.init_trend_tests` / before the first recalculation).
        # A missing/failed lookup must NOT break the whole trend page — it just
        # means "no Mann–Kendall block". Roll back so the failed query does not
        # poison the scoped session's transaction.
        mann_kendall = None
        try:
            mk_row = ct_session.query(SpeciesTrendTest).filter(
                SpeciesTrendTest.species_id == species_id,
                SpeciesTrendTest.scope_type == scope_type,
                SpeciesTrendTest.scope_id == scope_id
            ).first()
            mann_kendall = _serialize_mann_kendall(mk_row) if mk_row else None
        except SQLAlchemyError:
            ct_session.rollback()
            current_app.logger.warning(
                "species_trend_tests unavailable (table missing or query failed) — "
                "skipping Mann–Kendall block. Run scripts.init_trend_tests and "
                "recalculate analytics to enable it.",
                exc_info=True,
            )

        return jsonify({
            'seasonal_activity': seasonal_data,
            'yearly_trend': yearly_data,
            'mann_kendall': mann_kendall,
        })
    except Exception as e:
        current_app.logger.error(f"Error in api_species_dynamics: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    finally:
        close_ct_session()
        
# --- API FOR THE REGION COMPARISON PAGE ---
@camera_traps_bp.route('/api/stats/comparison')
def api_comparison(lang_code):
    """Return statistics, species RAI, and ecological indices for two selected regions."""
    import math

    ct_session = get_ct_session()
    try:
        start_date_str = request.args.get('start_date', '2020-08-01')
        end_date_str = request.args.get('end_date', date.today().strftime('%Y-%m-%d'))
        try:
            start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Invalid date format'}), 400

        biotope_ids_str = request.args.get('biotopes', '')
        biotope_ids = [int(x) for x in biotope_ids_str.split(',') if x.isdigit()]

        left_scope_type = request.args.get('left_scope_type', '')
        left_scope_id = request.args.get('left_scope_id', '')
        right_scope_type = request.args.get('right_scope_type', '')
        right_scope_id = request.args.get('right_scope_id', '')

        if not left_scope_id or not right_scope_id:
            return jsonify({'error': 'Both scopes must be selected'}), 400

        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user)

        def check_scope_access(scope_type, scope_id):
            if is_admin:
                return True
            if scope_type == 'institution':
                return str(scope_id).isdigit() and int(scope_id) in user_inst_ids
            elif scope_type == 'ecoregion':
                user_ecos = {i.ecoregion_uk for i in ct_access.allowed_institutions(current_user) if i.ecoregion_uk}
                return scope_id in user_ecos
            return False

        if not check_scope_access(left_scope_type, left_scope_id):
            return jsonify({'error': 'Access denied to left scope'}), 403
        if not check_scope_access(right_scope_type, right_scope_id):
            return jsonify({'error': 'Access denied to right scope'}), 403

        def get_scope_label(scope_type, scope_id):
            if scope_type == 'institution' and str(scope_id).isdigit():
                inst = Institution.query.get(int(scope_id))
                if inst:
                    return inst.name_uk if g.lang_code != 'en' else (inst.name_en or inst.name_uk)
            elif scope_type == 'ecoregion':
                return scope_id
            return scope_id

        def get_scope_location_ids(scope_type, scope_id):
            if scope_type == 'institution' and str(scope_id).isdigit():
                q = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id == int(scope_id))
            elif scope_type == 'ecoregion':
                eco_inst_ids = [i.id for i in Institution.query.filter_by(ecoregion_uk=scope_id).all()]
                if not eco_inst_ids:
                    return []
                q = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id.in_(eco_inst_ids))
            else:
                return []
            return [r[0] for r in ct_session.execute(q).fetchall()]

        left_loc_ids = get_scope_location_ids(left_scope_type, left_scope_id)
        right_loc_ids = get_scope_location_ids(right_scope_type, right_scope_id)

        if not left_loc_ids and not right_loc_ids:
            return jsonify({'error': 'No locations found for selected scopes'}), 404

        # Filter biotopes by location
        if biotope_ids:
            bio_q = select(Location.id).join(Location.biotopes).filter(Biotope.id.in_(biotope_ids))
            bio_loc_ids = {r[0] for r in ct_session.execute(bio_q).fetchall()}
            left_loc_ids = [l for l in left_loc_ids if l in bio_loc_ids]
            right_loc_ids = [r for r in right_loc_ids if r in bio_loc_ids]

        start_ym = start_date.year * 100 + start_date.month
        end_ym = end_date.year * 100 + end_date.month

        def get_scope_data(loc_ids):
            if not loc_ids:
                return {}, 0, 0

            ym_expr = LocationMonthlyActivity.year * 100 + LocationMonthlyActivity.month

            species_rows = ct_session.query(
                LocationMonthlyActivity.species_id,
                func.sum(LocationMonthlyActivity.detection_count).label('total')
            ).filter(
                LocationMonthlyActivity.location_id.in_(loc_ids),
                LocationMonthlyActivity.species_id > 0,
                ym_expr >= start_ym,
                ym_expr <= end_ym
            ).group_by(LocationMonthlyActivity.species_id).all()
            species_counts = {r.species_id: int(r.total) for r in species_rows}

            trap_rows = ct_session.query(
                LocationMonthlyActivity.location_id,
                LocationMonthlyActivity.year,
                LocationMonthlyActivity.month,
                func.max(LocationMonthlyActivity.trap_days).label('td')
            ).filter(
                LocationMonthlyActivity.location_id.in_(loc_ids),
                ym_expr >= start_ym,
                ym_expr <= end_ym
            ).group_by(
                LocationMonthlyActivity.location_id,
                LocationMonthlyActivity.year,
                LocationMonthlyActivity.month
            ).all()

            total_trap_days = int(sum(r.td for r in trap_rows)) if trap_rows else 0
            active_locs = len({r.location_id for r in trap_rows})
            return species_counts, total_trap_days, active_locs

        left_counts, left_trap_days, left_locs = get_scope_data(left_loc_ids)
        right_counts, right_trap_days, right_locs = get_scope_data(right_loc_ids)

        # Raw identifications for Venn analysis (catches rare species absent from the pre-computed table)
        def get_all_species_ids(loc_ids):
            if not loc_ids:
                return set()
            rows = ct_session.query(func.distinct(Identification.species_id)).join(
                Photo, Identification.photo_id == Photo.id
            ).join(
                Observation, Photo.observation_id == Observation.id
            ).filter(
                Observation.location_id.in_(loc_ids),
                Observation.location_id.in_(valid_location_id_subquery()),
                Observation.status.in_(['completed', 'archived']),
                Identification.species_id > 0,
                Photo.captured_at >= start_date,
                Photo.captured_at < end_date + timedelta(days=1)
            ).all()
            return {r[0] for r in rows}

        left_all_spp = get_all_species_ids(left_loc_ids)
        right_all_spp = get_all_species_ids(right_loc_ids)

        # species_map for ALL species (pre-computed + raw)
        all_ids_for_names = set(left_counts.keys()) | set(right_counts.keys()) | left_all_spp | right_all_spp
        species_map = {}
        if all_ids_for_names:
            for s in ct_session.query(Species).filter(Species.id.in_(all_ids_for_names)).all():
                if g.lang_code == 'uk' and s.common_name_ua:
                    species_map[s.id] = s.common_name_ua
                elif g.lang_code == 'en' and s.common_name_en:
                    species_map[s.id] = s.common_name_en
                else:
                    species_map[s.id] = s.scientific_name

        def compute_rai(counts, trap_days):
            if not trap_days:
                return {}
            return {sid: (cnt / trap_days) * 100 for sid, cnt in counts.items()}

        left_rai = compute_rai(left_counts, left_trap_days)
        right_rai = compute_rai(right_counts, right_trap_days)

        def diversity_indices(rai_dict):
            if not rai_dict:
                return {'shannon': None, 'simpson': None, 'pielou': None}
            total = sum(rai_dict.values())
            if total == 0:
                return {'shannon': None, 'simpson': None, 'pielou': None}
            props = [v / total for v in rai_dict.values()]
            shannon = -sum(p * math.log(p) for p in props if p > 0)
            simpson = 1 - sum(p ** 2 for p in props)
            s = len(props)
            pielou = (shannon / math.log(s)) if s > 1 else None
            return {
                'shannon': round(shannon, 3),
                'simpson': round(simpson, 3),
                'pielou': round(pielou, 3) if pielou is not None else None
            }

        # Venn: based on raw identifications (more complete than the pre-computed table)
        left_only_spp = left_all_spp - right_all_spp
        right_only_spp = right_all_spp - left_all_spp
        shared_spp = left_all_spp & right_all_spp
        union_spp = left_all_spp | right_all_spp

        # Jaccard and Sørensen — presence/absence based (raw data)
        jaccard = round(len(shared_spp) / len(union_spp), 3) if union_spp else 0
        sorensen_denom = len(left_all_spp) + len(right_all_spp)
        sorensen = round(2 * len(shared_spp) / sorensen_denom, 3) if sorensen_denom else 0

        # Bray-Curtis and Morisita-Horn — abundance based (pre-computed RAI)
        rai_union = set(left_counts.keys()) | set(right_counts.keys())
        sum_min = sum(min(left_counts.get(s, 0), right_counts.get(s, 0)) for s in rai_union)
        sum_all = sum(left_counts.get(s, 0) for s in rai_union) + sum(right_counts.get(s, 0) for s in rai_union)
        bray_curtis = round(1 - (2 * sum_min / sum_all), 3) if sum_all else 0

        n_a = sum(left_counts.values()) or 1
        n_b = sum(right_counts.values()) or 1
        da = sum(v ** 2 for v in left_counts.values()) / (n_a ** 2) if n_a else 0
        db = sum(v ** 2 for v in right_counts.values()) / (n_b ** 2) if n_b else 0
        mh_num = 2 * sum(left_counts.get(s, 0) * right_counts.get(s, 0) for s in rai_union)
        mh_den = (da + db) * n_a * n_b
        morisita_horn = round(mh_num / mh_den, 3) if mh_den else 0

        # Bar chart: top-30 by total RAI
        sorted_species = sorted(rai_union,
                                key=lambda s: (left_rai.get(s, 0) + right_rai.get(s, 0)),
                                reverse=True)
        species_list = []
        for sid in sorted_species[:30]:
            species_list.append({
                'id': sid,
                'name': species_map.get(sid, f'Species {sid}'),
                'left_count': left_counts.get(sid, 0),
                'right_count': right_counts.get(sid, 0),
                'left_rai': round(left_rai.get(sid, 0), 3),
                'right_rai': round(right_rai.get(sid, 0), 3)
            })

        left_only_names = sorted(species_map.get(s, f'Species {s}') for s in left_only_spp)
        right_only_names = sorted(species_map.get(s, f'Species {s}') for s in right_only_spp)
        shared_names = sorted(species_map.get(s, f'Species {s}') for s in shared_spp)

        return jsonify({
            'left_label': get_scope_label(left_scope_type, left_scope_id),
            'right_label': get_scope_label(right_scope_type, right_scope_id),
            'left': {
                'trap_days': left_trap_days,
                'species_count': len(left_all_spp),
                'total_detections': sum(left_counts.values()),
                'active_locations': left_locs,
                **diversity_indices(left_rai)
            },
            'right': {
                'trap_days': right_trap_days,
                'species_count': len(right_all_spp),
                'total_detections': sum(right_counts.values()),
                'active_locations': right_locs,
                **diversity_indices(right_rai)
            },
            'species': species_list,
            'similarity': {
                'jaccard': jaccard,
                'sorensen': sorensen,
                'bray_curtis': bray_curtis,
                'morisita_horn': morisita_horn,
                'shared_count': len(shared_spp),
                'left_only_count': len(left_only_spp),
                'right_only_count': len(right_only_spp),
                'left_only_species': left_only_names[:20],
                'right_only_species': right_only_names[:20],
                'shared_species': shared_names[:20]
            }
        })

    except Exception as e:
        current_app.logger.error(f"Error in api_comparison: {e}", exc_info=True)
        return jsonify({'error': 'Internal server error'}), 500
    finally:
        close_ct_session()

def _can_access_observation(ct_session, observation):
    """Whether the current user may work with this series.

    A series inherits its location's visibility. Observations with no location
    are treated as inaccessible for non-admins (fail closed) — they cannot be
    attributed to an institution.
    """
    if current_user.has_role('admin'):
        return True
    if observation.location_id is None:
        return False
    return can_access_location(
        ct_session, observation.location_id,
        is_admin=False,
        user_inst_ids=ct_access.allowed_institution_ids(current_user))


# Upper bound on species in one answer: a real frame rarely holds more than
# three, and the cap keeps a malformed request from writing photos x N rows.
MAX_SPECIES_PER_ANSWER = 10
EMPTY_SPECIES_ID = -1
OTHER_SPECIES_ID = -2


def _validate_identification_entries(entries):
    """Error message for an invalid list of species entries, or None."""
    if not entries:
        return _('Оберіть вид.')
    if len(entries) > MAX_SPECIES_PER_ANSWER:
        return _('Забагато видів в одній відповіді.')
    species = [e['species_id'] for e in entries]
    if species.count(OTHER_SPECIES_ID) > 1:
        # Proposals are stored as "Other species": the (photo, user, species)
        # key allows one of them per answer.
        return _('В одній відповіді може бути лише один вид поза списком.')
    if len(set(species)) != len(species):
        return _('Один вид указано двічі.')
    if EMPTY_SPECIES_ID in species and len(species) > 1:
        return _('«Пусто» не можна поєднувати з іншими видами.')
    if any(e['quantity'] < 1 for e in entries):
        return _('Кількість має бути не менше 1.')
    return None


# --- IDENTIFICATION AND UPLOAD API ---
@camera_traps_bp.route('/api/submit-identification', methods=['POST'])
@login_required
@role_required('ct_verifier')
def submit_identification(lang_code):
    ct_session = get_ct_session()
    try:
        try:
            data = request.json
            observation_id = int(data['observation_id'])
            # Several species per series (2026-10): `entries` is a list of
            # {species_id, quantity, behaviors}. A request without it is the
            # one-species form and becomes a single entry.
            raw_entries = data.get('entries')
            if raw_entries is None:
                raw_entries = [{'species_id': data['species_id'],
                                'quantity': data.get('quantity', 1),
                                'behaviors': data.get('behaviors', [])}]
            entries = [{'species_id': int(e['species_id']),
                        'quantity': int(e.get('quantity', 1)),
                        'behaviors': [int(b) for b in (e.get('behaviors') or [])],
                        # A species proposed from this page (species_proposals.py).
                        'proposal_id': int(e['proposal_id']) if e.get('proposal_id') else None}
                       for e in raw_entries]
            is_favorite = bool(data.get('is_favorite', False))
            current_photo_index = int(data.get('current_photo_index', 0))
            # #47: optional comment field; back-end guard — truncate to 200 chars
            comment = (data.get('comment') or '').strip()[:200] or None
            # The verifier stepped back to a series they already submitted and
            # is correcting it: their own identifications are replaced, not skipped.
            replace = bool(data.get('replace', False))
        except (ValueError, TypeError, KeyError, AttributeError):
            return jsonify({'success': False, 'error': _('Неправильний формат даних.')}), 400

        if any(e['proposal_id'] for e in entries):
            from .species_proposals import resolve_entries
            entry_error = resolve_entries(ct_session, entries)
            if entry_error:
                return jsonify({'success': False, 'error': entry_error}), 400

        entry_error = _validate_identification_entries(entries)
        if entry_error:
            return jsonify({'success': False, 'error': entry_error}), 400

        observation = ct_session.query(Observation).get(observation_id)
        if not observation:
            return jsonify({'success': False, 'error': _('Серію не знайдено.')}), 404

        # SEC: observation_id is client-supplied. Without this check a verifier
        # could write identifications for series on locations they may not even
        # view — which matters now that anyone can register and be approved for
        # public locations only.
        if not _can_access_observation(ct_session, observation):
            return jsonify({'success': False,
                            'error': _('Немає доступу до цієї серії.')}), 403

        # A moderator's vote closes a series; that power belongs to the managers
        # of the series' own institution, not to every manager who can see it.
        is_moderator = (current_user.has_role('manager') and
                        _user_can_manage_location(ct_session, observation.location_id))

        photos_sorted = sort_series_photos(observation.photos)

        if replace:
            # Only the caller's own rows are touched. If their old vote had
            # closed the series, reopen it so consensus is recomputed from the
            # corrected votes instead of keeping a verdict they just withdrew.
            own = ct_session.query(Identification).filter(
                Identification.user_id == current_user.id,
                Identification.photo_id.in_([p.id for p in photos_sorted])
            ).all()
            # identification_count counts people per photo, not species rows.
            for photo in {old.photo for old in own}:
                photo.identification_count = max(
                    0, (photo.identification_count or 0) - 1)
            for old in own:
                ct_session.delete(old)
            if own:
                ct_session.flush()
                reopen_observation(observation_id, db_session=ct_session)

        moderator_override = is_moderator and observation.status == 'completed'

        all_behavior_ids = {b for e in entries for b in e['behaviors']}
        behaviors_by_id = {
            b.id: b for b in ct_session.query(BehaviorType)
            .filter(BehaviorType.id.in_(all_behavior_ids)).all()
        } if all_behavior_ids else {}
        # Validate the index
        if current_photo_index >= len(photos_sorted):
            current_photo_index = 0  # Fallback to first photo

        # Photos the caller already answered, in one query rather than one per photo.
        answered_photo_ids = {
            pid for (pid,) in ct_session.query(Identification.photo_id).filter(
                Identification.user_id == current_user.id,
                Identification.photo_id.in_([p.id for p in photos_sorted]))
        }

        for i, photo in enumerate(photos_sorted):
            # Set is_favorite only for the current photo. A correction never
            # clears a favourite: the flag is shared, and the form on a
            # re-opened series does not know which photo was starred before.
            if is_favorite and i == current_photo_index:
                photo.is_favorite = True
            elif not is_favorite and not replace and i == current_photo_index:
                photo.is_favorite = False

            # A photo the caller already answered is left alone, exactly as
            # before multi-species: a double click or a stale second tab must
            # not add species to an answer. Changing an answer goes through
            # `replace`, which removed the old rows above.
            if photo.id in answered_photo_ids:
                continue
            photo.identification_count += 1  # people per photo, not species rows
            for entry in entries:
                new_id = Identification(
                    photo_id=photo.id,
                    user_id=current_user.id,
                    species_id=entry['species_id'],
                    quantity=entry['quantity'],
                    comment=comment,
                    proposal_id=entry['proposal_id'],
                )
                new_id.behaviors.extend(
                    behaviors_by_id[b] for b in entry['behaviors'] if b in behaviors_by_id)
                ct_session.add(new_id)
                
        ct_session.flush()
        
        check_consensus_for_observation(
            observation_id, 
            db_session=ct_session,
            moderator_override=moderator_override,
            moderator_user_id=current_user.id,
        )

        identified_today = _count_identified_series_today(
            ct_session, current_user.id, data.get('time_zone'))
        ct_session.commit()
        return jsonify({
            'success': True,
            'message': _('Ідентифікацію для серії успішно збережено!'),
            'identified_today': identified_today,
        }), 201
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error saving series identification: {e}")
        return jsonify({'success': False, 'error': _('Помилка бази даних.')}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/location/<int:location_id>')
@login_required
def get_location_details(lang_code, location_id):
    """API for fetching details of a specific location, including its biotopes.

    SEC: the id comes straight from the URL, so the location's own visibility is
    enforced here — without it any logged-in account (registration is public)
    could read the name, coordinates and description of a restricted location.
    """
    ct_session = get_ct_session()
    try:
        location = ct_session.query(Location).get(location_id)
        if not location:
            return jsonify({'error': _('Локацію не знайдено.')}), 404

        if not can_access_location(
                ct_session, location_id,
                is_admin=current_user.has_role('admin'),
                user_inst_ids=ct_access.allowed_institution_ids(current_user)):
            # 404, not 403: a restricted location should not be discoverable.
            return jsonify({'error': _('Локацію не знайдено.')}), 404
        
        biotope_ids = [biotope.id for biotope in location.biotopes]
        inst_rows = ct_session.execute(
            select(location_institutions.c.institution_id)
            .where(location_institutions.c.location_id == location_id)
        ).fetchall()
        institution_ids = [row.institution_id for row in inst_rows]
        lat, lon = CoordView(ct_session, current_user).point(
            location.id, location.latitude, location.longitude,
            location.latitude_public, location.longitude_public)

        return jsonify({
            'id': location.id,
            'name': location.name,
            'latitude': lat,
            'longitude': lon,
            'biotope_ids': biotope_ids,
            'description': location.description or '',
            'institution_ids': institution_ids,
            'coordinate_uncertainty_m': location.coordinate_uncertainty_m,
            'coordinate_category': location.coordinate_category,
        }), 200
        
    except Exception as e:
        current_app.logger.error(f"Error fetching location details: {e}")
        return jsonify({'error': _('Помилка отримання даних локації.')}), 500
    finally:
        close_ct_session()

# Sort options for /api/next-observation-for-identification, shared between
# normal mode and review mode (moderators previously had exclusive access to
# sorting; now every user can pick the same options in either mode).
IDENTIFY_SORT_OPTIONS = {
    'priority_random', 'random', 'date_desc', 'date_asc',
    'photo_count_desc', 'photo_count_asc',
}


def _identify_voted_subq(status_filter, extra_filters=()):
    """Series that already carry at least one identification, as a subquery of
    observation ids — the first tier of 'priority_random'.

    It answers "has anyone voted here", not "how many" — see _apply_identify_sort
    for why the count was dropped. DISTINCT over the join is therefore enough,
    with no aggregate at all.

    PERF: `extra_filters` carries the SAME narrowing predicates the outer query
    uses (institution/ecoregion scope, AI-species filter). Without them this
    subquery runs over every pending series in the database — a full scan of
    photos (0.8M rows) joined to identifications (0.6M) on every /identify
    request. Only predicates that reference Observation qualify: the subquery
    joins Observation but not Location, and the outer query has already applied
    the location visibility filter, so leaving that one out cannot change which
    rows the LEFT JOIN can match.
    """
    q = (
        select(Photo.observation_id.label('observation_id'))
        .select_from(Identification)
        .join(Photo, Photo.id == Identification.photo_id)
        .join(Observation, Observation.id == Photo.observation_id)
        .where(status_filter)
    )
    for f in extra_filters:
        q = q.where(f)
    return q.distinct().subquery()


def _series_photo_probe(column):
    """`column` of one photo of the outer query's series, as a correlated scalar.

    Identifications are written to every photo of a series (submit-identification
    copies the rows across), so one photo answers "has anyone voted here" and
    "have I voted here". PERF: asking the whole series instead meant joining all
    photos (0.8M rows) to all identifications on every /identify request, about
    0.5 s on production; one index probe per candidate series is ~0.05 s.
    """
    return (select(column)
            .where(Photo.observation_id == Observation.id)
            .correlate(Observation)
            .limit(1)
            .scalar_subquery())


def _identify_tier_expr():
    """Per-series tier of the default queue, higher first, as one correlated
    scalar: 2 = somebody named an animal (anything but 'Empty'), 1 = only
    'Empty' votes, 0 = no votes yet.

    Why three tiers (2026-11-19): with two, 77% of the "voted" tier on
    production (17,369 of ~22.4k series) carried a single 'Empty' vote, so the
    priority mostly served empty frames, and series with an animal that one
    more vote would close (or a disagreement would settle) were lost among
    them. NULL species counts as an animal: it is not a confirmed 'Empty'.
    """
    return select(func.coalesce(func.max(case(
        (func.coalesce(Identification.species_id, 0) != EMPTY_SPECIES_ID, 2),
        else_=1)), 0)).where(
        Identification.photo_id == _series_photo_probe(Photo.id)
    ).scalar_subquery()


def _apply_identify_sort(query, sort_by, status_filter, extra_filters=(),
                         voted_expr=None):
    """Apply one of IDENTIFY_SORT_OPTIONS to `query`.

    'priority_random' (the default) orders by coarse tiers with random order
    inside each. Normal mode passes `_identify_tier_expr` (animal votes, then
    only-'Empty' votes, then untouched); review mode has two tiers, voted
    and untouched.

    It used to rank finer than that — by number of distinct voters, then by
    photo count among voted series — and that is what broke "Пропустити". Both
    of those keys sort BEFORE random(), so random() only decided ties. On
    production the top rank (4 votes, 9 photos) was held by exactly one series,
    so `LIMIT 1` returned that same series every time and the skip button could
    not move off it until somebody else voted. Two coarse tiers put random()
    first in practice, which is what makes skipping work at all.

    `voted_expr`, when given, is a cheap per-series rank (bool or int, higher
    first) used instead of the voted-series subquery.
    """
    if sort_by == 'date_desc':
        return query.order_by(Observation.series_start_time.desc())
    elif sort_by == 'date_asc':
        return query.order_by(Observation.series_start_time.asc())
    elif sort_by == 'photo_count_desc':
        return query.order_by(Observation.photo_count.desc())
    elif sort_by == 'photo_count_asc':
        return query.order_by(Observation.photo_count.asc())
    elif sort_by == 'random':
        return query.order_by(func.random())
    else:  # 'priority_random'
        if voted_expr is not None:
            return query.order_by(voted_expr.desc(), func.random())
        voted_subq = _identify_voted_subq(status_filter, extra_filters)
        query = query.outerjoin(
            voted_subq, voted_subq.c.observation_id == Observation.id)
        return query.order_by(
            voted_subq.c.observation_id.isnot(None).desc(), func.random())


@camera_traps_bp.route('/api/next-observation-for-identification', methods=['GET'])
@login_required
@role_required('ct_verifier')
def next_observation_for_identification(lang_code):
    """Find the next series for identification."""
    ct_session = get_ct_session()
    try:
        review_mode = request.args.get('review', 'false').lower() == 'true'
        review_user_id = request.args.get('review_user_id', type=int)
        review_species_id = request.args.get('review_species_id', type=int)
        sort_by = request.args.get('sort_by', 'priority_random')
        if sort_by not in IDENTIFY_SORT_OPTIONS:
            sort_by = 'priority_random'
        scope_institution_id = request.args.get('scope_institution_id', type=int)
        scope_ecoregion = request.args.get('scope_ecoregion', '')
        # Text, not int: the same parameter also carries the group filters
        # ('not_empty', 'animals'). observations_subq_for_ai_filter sorts it out.
        ai_filter = request.args.get('ai_species_id') or None
        start_obs_id = request.args.get('start_obs_id', type=int)  # open a specific series first
        # The page prefetches the next series while the current one is still on
        # screen, so it asks for "anything but the series I am showing now".
        exclude_obs_ids = [i for i in request.args.getlist('exclude_obs_id', type=int)][:5]

        # Check access rights for review mode
        if review_mode and not ct_access.manages_any(current_user):
            return jsonify({'error': _('Недостатньо прав для режиму перегляду')}), 403

        # If start_obs_id is passed, return that specific series (e.g. from the flagged page).
        if start_obs_id is not None:
            observation = ct_session.query(Observation).get(start_obs_id)
            if observation is None:
                return jsonify({'message': _('Серію не знайдено.')}), 404
            # Check access (admin sees everything; others only their own institutions/public)
            if not _can_access_observation(ct_session, observation):
                return jsonify({'message': _('Немає доступу до цієї серії.')}), 403
            photos_sorted = sort_series_photos(observation.photos)
            photos_data = []
            for i, photo in enumerate(photos_sorted):
                photos_data.append({
                    'id': photo.id,
                    'thumbnail_url': photo_thumb_url(photo.id, _external=True),
                    'captured_at': photo.captured_at.strftime('%d.%m.%Y %H:%M:%S'),
                    'debug_index': i,
                })
            response_data = {
                'observation_id': observation.id,
                'location_name': observation.location.name if observation.location else '',
                'rights_holder': photo_rights_holder(ct_session, observation.location_id),
                'photos': photos_data
            }
            # The caller's own earlier answer, so the form can be pre-filled when
            # they step back to correct it.
            # One entry per species (a verifier may have named several); the
            # rows are copied onto every photo, so the first photo's are enough.
            mine_rows = (ct_session.query(Identification)
                         .filter(Identification.user_id == current_user.id,
                                 Identification.photo_id.in_([p.id for p in photos_sorted]))
                         .order_by(Identification.id).all())
            mine_entries = []
            seen_species = set()
            for row in mine_rows:
                if row.species_id in seen_species:
                    continue
                seen_species.add(row.species_id)
                mine_entries.append({
                    'species_id': row.species_id,
                    # Still "Other species": the page re-selects the proposal.
                    'proposal_id': (row.proposal_id
                                    if row.species_id == OTHER_SPECIES_ID else None),
                    'quantity': row.quantity,
                    'comment': row.comment or '',
                    'behavior_ids': [b.id for b in row.behaviors],
                })
            if mine_entries:
                response_data['my_identification'] = mine_entries[0]
                response_data['my_identifications'] = mine_entries
            try:
                from .ai_runner import is_ai_available, get_observation_ai_prediction
                if is_ai_available():
                    ai_pred = get_observation_ai_prediction(observation.id, lang_code=g.lang_code)
                    if ai_pred is not None:
                        response_data['ai_prediction'] = ai_pred
            except Exception as e:
                current_app.logger.warning(f"AI: cannot load prediction for obs {observation.id}: {e}")
            return jsonify(response_data)

        user_identified_photos = ct_session.query(Identification.photo_id).filter_by(user_id=current_user.id)

        user_inst_ids = ct_access.allowed_institution_ids(current_user)
        is_admin = current_user.has_role('admin')

        if not is_admin:
            if user_inst_ids:
                allowed_location_ids = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id.in_(user_inst_ids)
                )
                location_filter = or_(
                    Location.visibility_level == 0,
                    Location.id.in_(allowed_location_ids)
                )
            else:
                location_filter = (Location.visibility_level == 0)

        # Additional scope filter (selected institution or ecoregion)
        scope_location_subq = None
        if scope_institution_id:
            if is_admin or scope_institution_id in user_inst_ids:
                scope_location_subq = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id == scope_institution_id
                )
        elif scope_ecoregion:
            eco_inst_ids = [i.id for i in Institution.query.filter_by(ecoregion_uk=scope_ecoregion).all()]
            if not is_admin:
                eco_inst_ids = [i for i in eco_inst_ids if i in user_inst_ids]
            if eco_inst_ids:
                scope_location_subq = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id.in_(eco_inst_ids)
                )

        # AI filter: show only series where AI identified the selected species
        # (from the WINNING model — highest accuracy_rank per series). Works
        # silently: if AI has not been used yet, the parameter is ignored.
        ai_observation_subq = None
        if ai_filter is not None:
            from .ai_runner import (ai_filter_predicate, is_ai_available,
                                    observations_subq_for_ai_filter)
            if is_ai_available():
                ai_observation_subq = observations_subq_for_ai_filter(ai_filter)

        # PERF: the same narrowing predicates are handed to the first-tier
        # subquery of 'priority_random' (see _identify_voted_subq). Only
        # predicates that reference Observation itself qualify — that subquery
        # joins Observation but not Location, and the outer query has already
        # applied the location visibility filter, so leaving it out cannot
        # change the result.
        identify_extra_filters = []
        if scope_location_subq is not None:
            identify_extra_filters.append(Observation.location_id.in_(scope_location_subq))
        if ai_observation_subq is not None:
            identify_extra_filters.append(ai_filter_predicate(Observation.id, ai_observation_subq))

        if review_mode:
            # In review mode show both pending and completed with identifications
            query = ct_session.query(Observation).filter(
                Observation.status.in_(['pending', 'completed']),
                Observation.photos.any(Photo.identifications.any()),
                ~Observation.photos.any(Photo.id.in_(user_identified_photos))
            )

            if not is_admin:
                # Review is moderation: only series of institutions the user
                # manages, not everything they can see.
                query = query.filter(
                    Observation.location_id.in_(_managed_location_ids_select()))

            if scope_location_subq is not None:
                query = query.filter(Observation.location_id.in_(scope_location_subq))

            if ai_observation_subq is not None:
                query = query.filter(ai_filter_predicate(Observation.id, ai_observation_subq))

            if exclude_obs_ids:
                query = query.filter(Observation.id.notin_(exclude_obs_ids))

            # Add user filter
            if review_user_id:
                query = query.filter(
                    Observation.photos.any(
                        Photo.identifications.any(Identification.user_id == review_user_id)
                    )
                )

            # Add species filter
            if review_species_id:
                query = query.filter(
                    Observation.photos.any(
                        Photo.identifications.any(Identification.species_id == review_species_id)
                    )
                )

            query = _apply_identify_sort(
                query, sort_by, Observation.status.in_(['pending', 'completed']),
                identify_extra_filters,
            )
            observation = query.first()

        else:
            # Normal mode — pending only, series this user has not answered.
            # One photo per series is enough, see _series_photo_probe.
            query = ct_session.query(Observation).filter(
                Observation.status == 'pending',
                ~select(Identification.id).where(
                    Identification.user_id == current_user.id,
                    Identification.photo_id == _series_photo_probe(Photo.id),
                ).exists()
            )

            if exclude_obs_ids:
                query = query.filter(Observation.id.notin_(exclude_obs_ids))

            if not is_admin:
                query = query.join(Location, Observation.location_id == Location.id)\
                    .filter(location_filter)

            if scope_location_subq is not None:
                query = query.filter(Observation.location_id.in_(scope_location_subq))

            if ai_observation_subq is not None:
                query = query.filter(ai_filter_predicate(Observation.id, ai_observation_subq))

            query = _apply_identify_sort(query, sort_by, Observation.status == 'pending',
                                         identify_extra_filters,
                                         voted_expr=_identify_tier_expr())
            # PERF: the three-tier rank pushes the planner's cost estimate over
            # jit_optimize_above_cost, and JIT then spends ~100 ms compiling a
            # query that runs ~270 ms (measured on production 2026-11-19,
            # scripts/probe_identify_tiers.py). Without JIT the three tiers
            # cost the same as the old two. SET LOCAL ends with the transaction.
            if ct_session.get_bind().dialect.name == 'postgresql':
                ct_session.execute(text('SET LOCAL jit = off'))
            observation = query.first()
        
        if not observation:
            if review_mode:
                message = _('Немає серій для перегляду, які б відповідали критеріям.')
            else:
                message = _('Вітаємо! Ви ідентифікували всі доступні серії фотографій.')
            return jsonify({'message': message}), 404
        
        photos_sorted = sort_series_photos(observation.photos)
        photos_data = []
        for i, photo in enumerate(photos_sorted):
            photos_data.append({
                'id': photo.id,
                'thumbnail_url': photo_thumb_url(photo.id, _external=True),
                'captured_at': photo.captured_at.strftime('%d.%m.%Y %H:%M:%S'),
                'debug_index': i,
            })   

        # Debug logging
        current_app.logger.info(f"Photos order for observation {observation.id}:")
        for i, photo_info in enumerate(photos_data):
            current_app.logger.info(f"  Index {i}: photo {photo_info['id']} - {photo_info['captured_at']}")   
        
        existing_identifications = []
        if review_mode:
            user_identifications = {}
            
            # Iterate photos in chronological order
            for photo in photos_sorted:
                for ident in photo.identifications:
                    user_id = ident.user_id
                    known = user_identifications.get(user_id)
                    # A verifier may have named several species: one entry per
                    # species, the rows are copies across the series' photos.
                    if known is not None and ident.species_id in known['_species']:
                        continue
                    if known is None or ident.photo_id == known['_photo_id']:
                        # We are guaranteed to take the identification from the earliest photo
                        user = User.query.get(ident.user_id) if known is None else None
                        species = (ct_session.query(Species).get(ident.species_id)
                                   if ident.species_id else None)
                        species_name = species_label(ident.species_id, species, g.lang_code)

                        if known is not None:
                            # Further species of the same verifier: one line,
                            # each species with its own count.
                            known['species_name'] = (
                                f"{known['species_name']} ×{known['quantity']}"
                                if len(known['_species']) == 1 else known['species_name'])
                            known['species_name'] += f" + {species_name} ×{ident.quantity}"
                            known['_species'].add(ident.species_id)
                            known['_multi'] = True
                            continue
                        user_identifications[user_id] = {
                            'username': user.username if user else f"User {ident.user_id}",
                            'species_name': species_name,
                            'quantity': ident.quantity,
                            'comment': ident.comment or '',
                            'created_at': ident.created_at.strftime('%d.%m.%Y %H:%M'),
                            '_species': {ident.species_id},
                            '_photo_id': ident.photo_id,
                        }

            existing_identifications = []
            for entry in user_identifications.values():
                multi = entry.pop('_multi', False)
                entry.pop('_species')
                entry.pop('_photo_id')
                if multi:
                    entry['quantity'] = None  # counts are inside species_name
                existing_identifications.append(entry)
        
        response_data = {
            'observation_id': observation.id,
            'location_name': observation.location.name,
            'rights_holder': photo_rights_holder(ct_session, observation.location_id),
            'photos': photos_data,
            # True when this series already has someone else's identification
            # (in normal mode the query excludes series this user touched, so any
            # identification present is from another user). Lets the front end keep
            # the "(N) already identified" counter accurate on submit without a
            # round trip.
            # One query, not a lazy load of identifications per photo.
            'has_other_identifications': ct_session.query(Identification.id).filter(
                Identification.photo_id.in_([p.id for p in photos_sorted])
            ).first() is not None,
        }

        # AI prediction for this observation (if present): pass to the front end
        # so JS can pre-fill the species and show the confidence badge.
        try:
            from .ai_runner import is_ai_available, get_observation_ai_prediction
            if is_ai_available():
                ai_pred = get_observation_ai_prediction(observation.id, lang_code=g.lang_code)
                if ai_pred is not None:
                    response_data['ai_prediction'] = ai_pred
        except Exception as e:
            current_app.logger.warning(f"AI: cannot load prediction for obs {observation.id}: {e}")

        if review_mode:
            response_data['existing_identifications'] = existing_identifications
            response_data['review_mode'] = True

        return jsonify(response_data)
    finally:
        close_ct_session()

def _location_quality(ct_session, data, institution_ids):
    """Coordinate quality of a location being created or edited (coord_quality.py).

    Request keys: ``centroid_id`` (a territory_centroids row: the camera
    position is unknown) or ``coordinate_uncertainty_m`` (whole metres, the
    point was measured on site). Neither: 20 m, exact, as before the columns.

    Returns (fields, None) or (None, error message). ``fields`` holds the
    columns to set; for a centroid also latitude/longitude, taken from the
    row and never from the browser.
    """
    centroid_id = data.get('centroid_id')
    if centroid_id not in (None, ''):
        try:
            centroid = ct_session.get(TerritoryCentroid, int(centroid_id))
        except (TypeError, ValueError):
            centroid = None
        if centroid is None:
            return None, _('Центр території не знайдено.')
        if institution_ids and centroid.institution_id not in institution_ids:
            return None, _('Центр території належить іншій установі.')
        return {
            'latitude': centroid.latitude, 'longitude': centroid.longitude,
            'coordinate_uncertainty_m': int(centroid.uncertainty_m),
            'coordinate_category': coord_quality.CATEGORY_CENTROID,
        }, None
    raw = data.get('coordinate_uncertainty_m')
    if raw in (None, ''):
        uncertainty = coord_quality.LEGACY_UNCERTAINTY_M
    else:
        try:
            uncertainty = coord_quality.parse_uncertainty(raw)
        except (TypeError, ValueError):
            return None, _('Точність координат має бути цілим числом метрів від 1 до %(max)s.',
                           max=coord_quality.MAX_UNCERTAINTY_M)
    return {'coordinate_uncertainty_m': uncertainty,
            'coordinate_category': coord_quality.CATEGORY_EXACT}, None


@camera_traps_bp.route('/api/territory-centroids')
@login_required
@role_required('manager')
def api_territory_centroids(lang_code):
    """Territory centroids of the given institutions, for the new-location forms.

    Centres of protected areas are public knowledge, so any manager may list
    any institution's; the location itself is still checked on create.
    """
    ct_session = get_ct_session()
    try:
        ids = [int(i) for i in request.args.getlist('institution_id') if str(i).isdigit()]
        if not ids:
            return jsonify({'centroids': []})
        try:
            rows = ct_session.query(TerritoryCentroid).filter(
                TerritoryCentroid.institution_id.in_(ids)).order_by(
                TerritoryCentroid.institution_id, TerritoryCentroid.area_km2.desc().nullslast(),
                TerritoryCentroid.part_name).all()
        except Exception:
            # Table not created yet (scripts.init_coord_quality): no centroids, no error.
            ct_session.rollback()
            current_app.logger.warning('[ct] territory_centroids unreadable', exc_info=True)
            return jsonify({'centroids': []})
        return jsonify({'centroids': [{
            'id': r.id, 'institution_id': r.institution_id, 'name': r.part_name,
            'latitude': float(r.latitude), 'longitude': float(r.longitude),
            'uncertainty_m': int(r.uncertainty_m),
            'area_km2': float(r.area_km2) if r.area_km2 is not None else None,
        } for r in rows]})
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/create-location', methods=['POST'])
@login_required
@role_required('manager')
def create_location(lang_code):
    ct_session = get_ct_session()
    try:
        data = request.json
        name = data.get('name')
        lat = data.get('latitude')
        lon = data.get('longitude')
        description = data.get('description')
        institution_id = data.get('institution_id')

        if not all([name, lat, lon]):
            current_app.logger.warning(
                f"[ct-upload] create-location rejected (missing fields) user={current_user.id} "
                f"name={name!r} lat={lat!r} lon={lon!r}")
            return jsonify({'success': False, 'message': _('Назва та координати є обов\'язковими.')}), 400

        if institution_id in (None, ''):
            current_app.logger.warning(
                f"[ct-upload] create-location rejected (no institution) user={current_user.id} "
                f"name={name!r}")
            return jsonify({'success': False,
                            'message': _('Оберіть установу або проєкт для нового місця.')}), 400
        try:
            institution_id = int(institution_id)
        except (TypeError, ValueError):
            return jsonify({'success': False,
                            'message': _('Обрана установа або проєкт не існує.')}), 400
        if Institution.query.filter_by(id=institution_id).first() is None:
            return jsonify({'success': False,
                            'message': _('Обрана установа або проєкт не існує.')}), 400

        try:
            lat_f, lon_f = float(lat), float(lon)
        except (TypeError, ValueError):
            current_app.logger.warning(
                f"[ct-upload] create-location rejected (bad coords) user={current_user.id} "
                f"name={name!r} lat={lat!r} lon={lon!r}")
            return jsonify({'success': False,
                            'message': _('Координати мають бути числами (напр. 49.85 / 23.65).')}), 400

        # Called from the upload pages: the new place must belong to an
        # institution the user manages (an admin may pick any existing one).
        if not current_user.has_role('admin'):
            inst_ok = ct_access.can_manage_institutions(current_user, [institution_id])
            if not inst_ok:
                current_app.logger.warning(
                    f"[ct-upload] create-location refused user={current_user.id} "
                    f"institution_id={institution_id!r} (not managed)")
                return jsonify({'success': False,
                                'message': _('Оберіть установу, якою ви керуєте.')}), 403

        quality, quality_error = _location_quality(ct_session, data, [institution_id])
        if quality_error:
            return jsonify({'success': False, 'message': quality_error}), 400
        if quality['coordinate_category'] == coord_quality.CATEGORY_CENTROID:
            lat, lon = quality.pop('latitude'), quality.pop('longitude')
            lat_f, lon_f = float(lat), float(lon)

        # Two cameras cannot share a measured point, but several cameras of one
        # territory with unknown positions all hang on its centroid.
        existing = None
        if quality['coordinate_category'] == coord_quality.CATEGORY_EXACT:
            existing = ct_session.query(Location).filter(
                func.round(Location.latitude, 5) == round(lat_f, 5),
                func.round(Location.longitude, 5) == round(lon_f, 5),
                Location.coordinate_category == coord_quality.CATEGORY_EXACT,
            ).first()
        if existing:
            current_app.logger.info(
                f"[ct-upload] create-location duplicate user={current_user.id} "
                f"lat={lat_f} lon={lon_f} existing_id={existing.id} existing_name={existing.name!r}")
            return jsonify({'success': False, 'message': _('Місце з такими координатами вже існує: ') + existing.name}), 409

        new_location = Location(
            name=name,
            latitude=lat,
            longitude=lon,
            description=description,
            created_by_id=current_user.id,
            **quality
        )
        ct_session.add(new_location)
        ct_session.flush()

        ct_session.execute(
            location_institutions.insert().values(
                location_id=new_location.id,
                institution_id=institution_id
            )
        )

        ct_session.commit()
        current_app.logger.info(
            f"[ct-upload] create-location OK user={current_user.id} id={new_location.id} "
            f"name={new_location.name!r} lat={lat_f} lon={lon_f} institution_id={institution_id} "
            f"uncertainty={quality['coordinate_uncertainty_m']} category={quality['coordinate_category']}")
        return jsonify({'success': True, 'message': _('Нове місце успішно створено!'), 'location': {'id': new_location.id, 'name': new_location.name}}), 201
    except Exception as e:
        ct_session.rollback()
        current_app.logger.exception(
            f"[ct-upload] create-location FAILED user={getattr(current_user, 'id', '?')} "
            f"name={locals().get('name')!r} lat={locals().get('lat')!r} lon={locals().get('lon')!r} "
            f"institution_id={locals().get('institution_id')!r}")
        return jsonify({'success': False,
                        'message': _('Помилка створення місця.') + f' [{type(e).__name__}]'}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/upload/process', methods=['POST'])
@login_required
@role_required('ct_verifier')
def process_upload(lang_code):
    """Accept uploaded files and pass them for processing."""
    location_id = request.form.get('location_id')
    uploaded_files = request.files.getlist('file')
    if not location_id or location_id in ['-1', '0']:
        return jsonify({'error': _('Неправильно вказане місце.')}), 400
    if not uploaded_files or all(not f.filename for f in uploaded_files):
        return jsonify({'error': _('Файли не були передані.')}), 400
    try:
        process_photo_batch(uploaded_files, int(location_id), current_user)
        return jsonify({'success': True, 'message': _('Файли успішно оброблені!')}), 200
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        current_app.logger.error(f"An unexpected error occurred during upload: {e}")
        return jsonify({'error': _('Сталася невідома помилка під час обробки файлів.')}), 500

@camera_traps_bp.route('/admin/run-cleanup', methods=['POST'])
@login_required
@role_required('admin')
def manual_cleanup(lang_code):
    """Route for manually triggering the old-photo cleanup process."""
    try:
        current_app.logger.info(f"Manual cleanup task triggered by admin: {current_user.username}")
        result = cleanup_old_photos()
        
        if result['success']:
            photos_count = result['photos_deleted']
            observations_count = result['observations_archived']
            
            if photos_count > 0:
                flash(_(f'Очищення завершено успішно. Видалено {photos_count} фотографій з {observations_count} спостережень.'), 'success')
            else:
                flash(_('Очищення завершено. Файлів для видалення не знайдено.'), 'info')
        else:
            flash(_(f'Помилка очищення: {result["error"]}'), 'danger')
            
    except Exception as e:
        current_app.logger.error(f"Manual cleanup task failed. Error: {e}")
        flash(_('Під час процесу очищення сталася несподівана помилка. Перевірте логи.'), 'danger')

    return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))

def _authorize_ct_photo_or_404(system_filename):
    """SEC: enforce the location's visibility_level before serving a photo file.

    Public locations (visibility_level == 0) stay open to anonymous users so the
    public gallery keeps working; photos of restricted locations require an admin
    or a member of the location's institution. Denied/unknown files 404 (a 404,
    not 403, so the endpoint does not confirm which filenames exist)."""
    ct_session = get_ct_session()
    try:
        allowed = can_view_photo_file(
            ct_session,
            system_filename,
            is_authenticated=current_user.is_authenticated,
            is_admin=current_user.is_authenticated and current_user.has_role('admin'),
            user_inst_ids=ct_access.allowed_institution_ids(current_user),
        )
    finally:
        close_ct_session()
    if not allowed:
        abort(404)


# ── Photo files by id (since 2026-12-07) ─────────────────────────────────────
# A stored file is named <lat>_<lon>_<time>_<batch>_NN.JPG, so a URL carrying
# that name shows the camera's exact position to anyone who sees the photo
# (coord_privacy.py hides the point everywhere else). Pages and JSON therefore
# link photos by id; the name stays on disk and in photos.system_filename.
# The by-name routes below answer only admins and managers (who see exact
# points anyway); for everyone else they 404 like an unknown file.

def photo_thumb_url(photo_id, **kwargs):
    return url_for('camera_traps.serve_photo_file', lang_code=g.lang_code,
                   photo_id=photo_id, kind='thumb', **kwargs)


def photo_raw_url(photo_id, **kwargs):
    return url_for('camera_traps.serve_photo_file', lang_code=g.lang_code,
                   photo_id=photo_id, kind='raw', **kwargs)


@camera_traps_bp.route('/photo-file/<int:photo_id>/<any(thumb, raw):kind>')
def serve_photo_file(lang_code, photo_id, kind):
    ct_session = get_ct_session()
    try:
        filename = ct_session.query(Photo.system_filename).filter(Photo.id == photo_id).scalar()
    finally:
        close_ct_session()
    if not filename:
        abort(404)
    _authorize_ct_photo_or_404(filename)
    return _send_photo_file(filename, kind, photo_id)


def _send_photo_file(filename, kind, photo_id):
    config = current_app.config['CAMERA_TRAP_CONFIG']
    thumb_dir = os.path.join(config['UPLOAD_PATH'], 'pending_photos', 'thumbnails')
    # Flask puts the file's own name into Content-Disposition, and the browser's
    # "Save as" offers it: the stored name starts with the exact lat/lon.
    download_name = f'photo_{photo_id}' + (os.path.splitext(filename)[1].lower() or '.jpg')
    # Private cache for an hour: the photo viewer (phones on mobile data) asks
    # for the same frame again on every navigation. "private" because access
    # depends on the user; the ETag still lets the browser revalidate after that.
    cache = dict(max_age=3600)
    if kind == 'thumb':
        resp = send_from_directory(thumb_dir, filename, download_name=download_name, **cache)
    else:
        raw_dir = os.path.join(config['UPLOAD_PATH'], 'pending_photos', 'raw')
        # The original may be deleted already (archive); fall back to the thumbnail.
        # send_from_directory 404s if that is missing too.
        if os.path.exists(os.path.join(raw_dir, filename)):
            resp = send_from_directory(raw_dir, filename, download_name=download_name, **cache)
        else:
            resp = send_from_directory(thumb_dir, filename, download_name=download_name, **cache)
    resp.cache_control.public = False
    resp.cache_control.private = True
    return resp


def _by_name_allowed_or_404():
    if not ct_access.manages_any(current_user):
        abort(404)


@camera_traps_bp.route('/thumbnails/<path:filename>')
def serve_thumbnail(lang_code, filename):
    _by_name_allowed_or_404()
    _authorize_ct_photo_or_404(filename)
    config = current_app.config['CAMERA_TRAP_CONFIG']
    thumbnail_dir = os.path.join(config['UPLOAD_PATH'], 'pending_photos', 'thumbnails')
    return send_from_directory(thumbnail_dir, filename)

@camera_traps_bp.route('/photos/raw/<path:filename>')
def serve_raw_photo(lang_code, filename):
    _by_name_allowed_or_404()
    _authorize_ct_photo_or_404(filename)
    config = current_app.config['CAMERA_TRAP_CONFIG']
    raw_dir = os.path.join(config['UPLOAD_PATH'], 'pending_photos', 'raw')
    thumb_dir = os.path.join(config['UPLOAD_PATH'], 'pending_photos', 'thumbnails')

    # Build the full path to the original raw file
    full_raw_path = os.path.join(raw_dir, filename)

    # Check whether this file exists on disk
    if os.path.exists(full_raw_path):
        # If it exists, serve it as before
        return send_from_directory(raw_dir, filename)
    else:
        # If the raw file is missing, try serving the thumbnail as a fallback.
        # send_from_directory will automatically return 404 if the thumbnail
        # with this filename does not exist either.
        return send_from_directory(thumb_dir, filename)

# ═════════════════════════════════════════════════════════════════════════════
# CLEANUP (new, since 2026-05-25) — replaces the old manual_batch_cleanup.
# Two-phase: POST /admin/cleanup/analyze → JS shows report → POST execute.
# Polling /admin/cleanup/task/<id> for progress of both phases.
# ═════════════════════════════════════════════════════════════════════════════

@camera_traps_bp.route('/admin/cleanup/analyze', methods=['POST'])
@login_required
@role_required('admin')
def cleanup_analyze(lang_code):
    """Start an asynchronous dry-run. Returns report_id for polling."""
    try:
        config = current_app.config.get('CAMERA_TRAP_CONFIG', {})
        threshold_hours = int(config.get('STALE_BATCH_HOURS', 0))
        probe_seconds = int(config.get('ACTIVE_PROBE_SECONDS', 10))
        from .cleanup import analyze_cleanup
        report_id = analyze_cleanup(
            triggered_by=current_user.id,
            threshold_hours=threshold_hours,
            probe_seconds=probe_seconds,
        )
        return jsonify({
            'success': True,
            'report_id': report_id,
            'message': _('Аналіз запущено. Очікуйте...'),
        }), 202
    except Exception as e:
        current_app.logger.exception(f"cleanup_analyze failed: {e}")
        return jsonify({'error': _('Помилка запуску аналізу')}), 500


@camera_traps_bp.route('/admin/cleanup/execute/<report_id>', methods=['POST'])
@login_required
@role_required('admin')
def cleanup_execute(lang_code, report_id):
    """Execute cleanup based on a completed report. Re-checks active batches."""
    try:
        config = current_app.config.get('CAMERA_TRAP_CONFIG', {})
        probe_seconds = int(config.get('ACTIVE_PROBE_SECONDS', 10))
        from .cleanup import start_execute
        start_execute(report_id=report_id, probe_seconds=probe_seconds)
        return jsonify({
            'success': True,
            'report_id': report_id,
            'message': _('Виконання запущено у фоні.'),
        }), 202
    except ValueError as e:
        # 'not found' / 'expired' / 'wrong status'
        msg = str(e)
        if 'not found' in msg:
            return jsonify({'error': msg}), 404
        if 'expired' in msg:
            return jsonify({'error': msg}), 410
        return jsonify({'error': msg}), 409
    except Exception as e:
        current_app.logger.exception(f"cleanup_execute failed: {e}")
        return jsonify({'error': _('Помилка запуску виконання')}), 500


@camera_traps_bp.route('/admin/cleanup/task/<report_id>', methods=['GET'])
@login_required
@role_required('admin')
def cleanup_task_status(lang_code, report_id):
    """Polling endpoint: return current state of an analyze/execute task."""
    try:
        from .cleanup import get_log
        data = get_log(report_id)
        if data is None:
            return jsonify({'error': _('Запис не знайдено')}), 404
        return jsonify(data), 200
    except Exception as e:
        current_app.logger.exception(f"cleanup_task_status failed: {e}")
        return jsonify({'error': _('Помилка отримання статусу')}), 500

@camera_traps_bp.route('/admin/recalculate-consensus', methods=['POST'])
@login_required
@role_required('admin')
def recalculate_consensus(lang_code):
    """Recalculate consensus for all pending observations according to the current configuration."""
    try:
        current_app.logger.info(f"Consensus recalculation triggered by admin: {current_user.username}")
        from .utils import migrate_pending_observations_to_single_identification
        completed_count = migrate_pending_observations_to_single_identification()
        flash(_(f'Перерахунок завершено. Оновлено {completed_count} спостережень.'), 'success')
    except Exception as e:
        current_app.logger.error(f"Consensus recalculation failed: {e}")
        flash(_('Помилка перерахунку консенсусу. Перевірте логи.'), 'danger')

    return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))

@camera_traps_bp.route('/api/review-filters')
@login_required
@role_required('manager')
def get_review_filters(lang_code):
    """Return the list of users and species for review filters."""
    ct_session = get_ct_session()
    try:
        from app.models import User  # Main database

        # Fetch user_ids from CT DB, then look up users in the main DB
        user_ids_query = ct_session.query(Identification.user_id).distinct().all()
        user_ids = [uid[0] for uid in user_ids_query]
        
        users = User.query.filter(User.id.in_(user_ids)).order_by(User.username).all()
        users_data = [{'id': u.id, 'username': u.username} for u in users]
        
        # Species from CT DB — this works correctly
        species_query = ct_session.query(Species)\
        .join(Identification, Species.id == Identification.species_id)\
        .distinct().order_by(Species.common_name_ua).all()
        
        species = []
        for s in species_query:
            display_name = s.scientific_name
            if g.lang_code == 'uk' and s.common_name_ua:
                display_name = f"{s.common_name_ua} ({s.scientific_name})"
            elif g.lang_code == 'en' and s.common_name_en:
                display_name = f"{s.common_name_en} ({s.scientific_name})"
            species.append({'id': s.id, 'name': display_name})
        
        return jsonify({'users': users_data, 'species': species})
        
    except Exception as e:
        current_app.logger.error(f"Error getting review filters: {e}")
        return jsonify({'error': 'Failed to load filters'}), 500
    finally:
        close_ct_session()

def photo_rights_holder(ct_session, location_id, lang=None):
    """Institution(s) owning a location, for the photo copyright notice.

    Photos belong to the park that runs the camera, not to the platform, so
    every page that shows a photo has to name that park. Locations are M2M with
    institutions (``location_institutions`` in ct_db, names in the main DB), so
    a shared location yields several names joined by a comma. ``None`` means the
    location carries no institution — the caller then shows a generic notice
    rather than an empty one.
    """
    if not location_id:
        return None
    lang = lang or getattr(g, 'lang_code', 'uk')
    inst_ids = [
        row.institution_id
        for row in ct_session.query(location_institutions)
        .filter(location_institutions.c.location_id == location_id).all()
    ]
    if not inst_ids:
        return None
    names = [
        inst.label(lang) for inst in Institution.query
        .filter(Institution.id.in_(inst_ids))
        .order_by(Institution.name_uk).all()
    ]
    return ', '.join(n for n in names if n) or None


def _gallery_species_name(species, with_scientific=False):
    """Localised display name for a species, incl. negative-id special
    categories (Human, Empty, Vehicle, …). ``with_scientific`` appends the
    Latin name in parentheses — used for the filter dropdown, not photo
    captions."""
    if species is None:
        return _('Невідомий вид')
    common = species.common_name_ua if g.lang_code == 'uk' else \
        (species.common_name_en if g.lang_code == 'en' else None)
    if not common:
        return species.scientific_name
    # Special categories (id < 0) carry no meaningful scientific name.
    if species.id < 0 or not with_scientific:
        return common
    return f"{common} ({species.scientific_name})"


def _gallery_filters():
    """Filters of the gallery page and its API, read from the query string.

    ``see_special``: people who manage an institution also see the service
    categories (empty, human, vehicle).
    """
    is_admin = current_user.is_authenticated and current_user.has_role('admin')
    institutions = get_accessible_institutions(is_admin)
    scope, inst_ids = resolve_scope(request.args.get('scope', ''), institutions)
    condition, params = get_institution_filter(
        ct_access.allowed_institution_ids(current_user), is_admin,
        selected_inst_id=inst_ids, table_alias='l')

    def day(name):
        try:
            return date.fromisoformat(request.args.get(name, ''))
        except ValueError:
            return None

    mode = request.args.get('mode')
    return {
        'institutions': institutions,
        'scope': scope,
        'query': {
            'mode': mode if mode in ct_gallery.MODES else 'favorites',
            'inst_condition': condition, 'inst_params': params,
            'date_from': day('date_from'), 'date_to': day('date_to'),
            'see_special': (current_user.is_authenticated
                            and ct_access.manages_any(current_user)),
        },
    }


def _gallery_species_options(ct_session, query):
    """[{id, text}] for the species select: only species that have series."""
    counts = ct_gallery.species_counts(ct_session, **query)
    rows = (ct_session.query(Species).filter(Species.id.in_(list(counts)))
            .order_by(Species.common_name_ua).all()) if counts else []
    return [{'id': 0, 'text': _('-- Всі види --')}] + [
        {'id': s.id, 'text': f'{_gallery_species_name(s, with_scientific=True)} · {counts[s.id]}'}
        for s in rows]


@camera_traps_bp.route('/gallery')
def gallery(lang_code):
    """Photo gallery: favourite photos, or every closed series that still has
    its photos. Series are listed under their consensus species (gallery.py)."""
    ct_session = get_ct_session()
    try:
        filters = _gallery_filters()
        query = filters['query']
        return render_template(
            'gallery.html',
            available_species=_gallery_species_options(ct_session, query),
            selected_species=request.args.get('species_id', 0, type=int),
            mode=query['mode'],
            date_from=query['date_from'], date_to=query['date_to'],
            institutions=filters['institutions'],
            ecoregions=build_ecoregions(filters['institutions'], g.lang_code),
            selected_scope=filters['scope'],
            can_flag=current_user.is_authenticated and current_user.has_role('ct_verifier'),
            can_manage_favorites=query['see_special'])

    except Exception as e:
        current_app.logger.error(f"Error loading gallery: {e}")
        flash(_('Помилка завантаження галереї.'), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/gallery/species')
def get_gallery_species(lang_code):
    """Species options for the current mode, scope and dates."""
    ct_session = get_ct_session()
    try:
        return jsonify({'species': _gallery_species_options(
            ct_session, _gallery_filters()['query'])})
    except Exception as e:
        current_app.logger.error(f"Error getting gallery species: {e}")
        return jsonify({'error': 'Server error'}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/gallery/photos')
def get_gallery_photos(lang_code):
    """A page of gallery series with their photos, newest first.

    Query: species_id (0 = all), mode, scope, date_from, date_to, offset, limit.
    """
    ct_session = get_ct_session()
    try:
        species_id = request.args.get('species_id', type=int)
        if species_id is None:
            return jsonify({'error': 'Species ID is required'}), 400
        query = _gallery_filters()['query']
        see_special = query['see_special']
        offset = max(request.args.get('offset', 0, type=int), 0)
        limit = min(max(request.args.get('limit', ct_gallery.PAGE_SIZE, type=int), 1),
                    ct_gallery.MAX_PAGE_SIZE)
        page, total = ct_gallery.series_page(
            ct_session, species_id=species_id, offset=offset, limit=limit, **query)
        if not page:
            return jsonify({'message': _('За цими умовами фото немає.')}), 404

        ids = [obs_id for obs_id, _species in page]
        observations = {o.id: o for o in ct_session.query(Observation)
                        .filter(Observation.id.in_(ids))}
        species = {s.id: s for s in ct_session.query(Species).filter(
            Species.id.in_({sp for _obs, named in page for sp in named}))}
        photos = ct_gallery.series_photos(ct_session, query['mode'], ids)

        # Attribution shown only to managers: earliest identification author.
        authors = {}
        if see_special:
            first = ct_gallery.first_identifiers(ct_session, ids)
            names = {u.id: u.username for u in
                     User.query.filter(User.id.in_(set(first.values())))} if first else {}
            authors = {obs_id: names.get(uid) for obs_id, uid in first.items()}
        can_flag = current_user.is_authenticated and current_user.has_role('ct_verifier')

        rights = {}
        series = []
        for obs_id, named in page:
            obs = observations[obs_id]
            if obs.location_id not in rights:
                rights[obs.location_id] = photo_rights_holder(ct_session, obs.location_id)
            item = {
                'observation_id': obs_id,
                'location_name': obs.location.name,
                'rights_holder': rights[obs.location_id],
                'species_name': ', '.join(_gallery_species_name(species.get(sp)) for sp in named),
                'photos': [{
                    'id': p.id,
                    'raw_url': photo_raw_url(p.id, _external=True),
                    'captured_at': p.captured_at.strftime('%d.%m.%Y %H:%M:%S'),
                    'is_favorite': bool(p.is_favorite),
                } for p in photos.get(obs_id, [])],
            }
            if authors.get(obs_id):
                item['added_by'] = authors[obs_id]
            if can_flag:
                item['flagged'] = bool(obs.flagged)
            series.append(item)
        return jsonify({'series': series, 'total_series': total, 'offset': offset})

    except Exception as e:
        current_app.logger.error(f"Error getting gallery photos: {e}")
        return jsonify({'error': 'Server error'}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/gallery/remove-favorite', methods=['POST'])
@login_required
@role_required('manager')
def remove_from_favorites(lang_code):
    """API for removing a photo from favourites (managers only)."""
    ct_session = get_ct_session()
    
    try:
        data = request.json
        photo_id = data.get('photo_id')
        
        if not photo_id:
            return jsonify({'success': False, 'error': 'Photo ID is required'}), 400

        photo = ct_session.query(Photo).get(photo_id)
        if not photo:
            return jsonify({'success': False, 'error': 'Photo not found'}), 404

        # Only a manager of the photo's own institution curates its favourites.
        photo_location_id = (photo.observation.location_id if photo.observation
                             else photo.upload_batch.location_id if photo.upload_batch
                             else None)
        if not _user_can_manage_location(ct_session, photo_location_id):
            return jsonify({'success': False,
                            'error': _('Ви не керуєте цією локацією.')}), 403

        photo.is_favorite = False
        ct_session.commit()
        
        current_app.logger.info(f"Photo {photo_id} removed from favorites by user {current_user.username}")
        
        return jsonify({
            'success': True, 
            'message': _('Фото видалено з вибраного')
        })

    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error removing photo from favorites: {e}")
        return jsonify({'success': False, 'error': 'Server error'}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/location/<int:location_id>/coverage')
@login_required
@role_required('manager')
def ct_location_coverage(lang_code, location_id):
    """Camera-trap coverage calendar by day (#38).

    Coverage = "camera was operating": days within deployment intervals
    (start..end) ∪ days with photos, with gaps ≤ COVERAGE_MAX_GAP_DAYS filled
    (photos are trigger-based, so gaps between them don't imply camera downtime).
    Intensity (for shading #43) — photo count per day.
    """
    ct_session = get_ct_session()
    try:
        location = ct_session.query(Location).get(location_id)
        if not location:
            flash(_('Локацію не знайдено.'), 'danger')
            return redirect(url_for('camera_traps.manage_locations', lang_code=g.lang_code))

        # Access: admin sees everything; otherwise the location must belong to the user's institution
        if not current_user.has_role('admin'):
            user_inst_ids = ct_access.manage_institution_ids(current_user)
            allowed = False
            if user_inst_ids:
                allowed = ct_session.execute(
                    select(location_institutions.c.location_id).where(
                        location_institutions.c.location_id == location_id,
                        location_institutions.c.institution_id.in_(user_inst_ids),
                    ).limit(1)
                ).first()
            if not allowed:
                flash(_('Немає доступу до цієї локації.'), 'danger')
                return redirect(url_for('camera_traps.manage_locations', lang_code=g.lang_code))

        cfg = current_app.config.get('CAMERA_TRAP_CONFIG', {})
        max_gap = cfg.get('COVERAGE_MAX_GAP_DAYS', 10)
        good_photos = cfg.get('COVERAGE_GOOD_PHOTOS', 1)

        # 1) Days within deployment intervals (camera was physically present)
        deps = ct_session.query(Deployment.start_date, Deployment.end_date).filter(
            Deployment.location_id == location_id,
            Deployment.start_date.isnot(None),
            Deployment.end_date.isnot(None),
        ).all()
        deployment_days = set()
        for s, e in deps:
            if s and e and e >= s:
                for k in range((e - s).days + 1):
                    deployment_days.add(s + timedelta(days=k))

        # 2) Photos per day (exclude 1900 placeholder dates from photos without EXIF)
        photo_rows = ct_session.query(
            func.date(Photo.captured_at).label('day'),
            func.count(Photo.id).label('cnt'),
        ).join(Observation, Photo.observation_id == Observation.id).filter(
            Observation.location_id == location_id
        ).group_by(func.date(Photo.captured_at)).all()
        photo_counts = {}
        for r in photo_rows:
            d = r.day
            if isinstance(d, datetime):
                d = d.date()
            elif isinstance(d, str):  # SQLite returns DATE() as a string
                d = datetime.strptime(d, '%Y-%m-%d').date()
            if d and d.year >= 2010:
                photo_counts[d] = r.cnt

        mode = request.args.get('mode', 'all')
        if mode not in ('all', 'aggregated'):
            mode = 'all'
        from .utils import build_ct_coverage_calendar, fill_day_gaps
        covered = deployment_days | fill_day_gaps(set(photo_counts), max_gap)
        coverage = build_ct_coverage_calendar(covered, photo_counts,
                                               good_photos=good_photos, mode=mode)

        return render_template(
            'ct_location_coverage.html',
            location_id=location_id,
            location_name=location.name,
            coverage=coverage,
            good_photos=good_photos,
            max_gap=max_gap,
        )
    finally:
        close_ct_session()


@camera_traps_bp.route('/manage-locations')
@login_required
@role_required('manager')
def manage_locations(lang_code):
    """Render the combined location management and maintenance log page."""
    ct_session = get_ct_session()
    try:
        is_admin = current_user.has_role('admin')
        user_inst_ids = ct_access.manage_institution_ids(current_user)

        # Filter locations by institution, same logic as in upload
        if is_admin:
            locations_objects = ct_session.query(Location).order_by(Location.name).all()
        elif user_inst_ids:
            locations_objects = (
                ct_session.query(Location)
                .join(location_institutions, Location.id == location_institutions.c.location_id)
                .filter(location_institutions.c.institution_id.in_(user_inst_ids))
                .order_by(Location.name).distinct().all()
            )
        else:
            locations_objects = []

        biotopes = ct_session.query(Biotope).order_by(Biotope.name_ua).all()
        battery_types = ct_session.query(BatteryType).order_by(BatteryType.name_ua).all()
        visit_purposes = ct_session.query(VisitPurpose).order_by(VisitPurpose.name_ua).all()

        # Fetch location–institution links in a single query
        loc_ids = [loc.id for loc in locations_objects]
        if loc_ids:
            inst_rows = ct_session.execute(
                select(location_institutions.c.location_id, location_institutions.c.institution_id)
                .where(location_institutions.c.location_id.in_(loc_ids))
            ).fetchall()
            loc_inst_map = {}
            for row in inst_rows:
                loc_inst_map.setdefault(row.location_id, []).append(row.institution_id)
        else:
            loc_inst_map = {}

        # Institutions for the filter — only those present in visible locations
        used_inst_ids = set()
        for ids in loc_inst_map.values():
            used_inst_ids.update(ids)
        if is_admin and used_inst_ids:
            filter_institutions = Institution.query.filter(
                Institution.id.in_(used_inst_ids)
            ).order_by(Institution.name_uk).all()
        elif used_inst_ids:
            filter_institutions = [i for i in ct_access.manage_institutions(current_user) if i.id in used_inst_ids]
        else:
            filter_institutions = []

        locations_data = []
        for loc in locations_objects:
            locations_data.append({
                'id': loc.id,
                'name': loc.name,
                'latitude': float(loc.latitude),
                'longitude': float(loc.longitude),
                'biotope_ids': [b.id for b in loc.biotopes],
                'institution_ids': loc_inst_map.get(loc.id, []),
                'is_valid': bool(loc.is_valid),
                'invalid_note': loc.invalid_note or ''
            })

        geoserver_url = current_app.config['GEOSERVER_URL']

        # Managers with institutions can also edit/create locations
        can_edit = is_admin or bool(user_inst_ids)

        # List of institutions for the location creation form
        if is_admin:
            user_institutions = Institution.query.order_by(Institution.name_uk).all()
        else:
            user_institutions = ct_access.manage_institutions(current_user)

        return render_template('manage_locations.html',
                               locations=locations_data,
                               biotopes=biotopes,
                               battery_types=battery_types,
                               visit_purposes=visit_purposes,
                               geoserver_url=geoserver_url,
                               can_edit=can_edit,
                               user_institutions=user_institutions,
                               is_admin=is_admin,
                               filter_institutions=filter_institutions)

    except Exception as e:
        current_app.logger.error(f"Error loading location management page: {e}", exc_info=True)
        flash(_("Помилка завантаження сторінки управління локаціями."), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    finally:
        close_ct_session()

@camera_traps_bp.route('/location/<int:location_id>/validity', methods=['POST'])
@login_required
@role_required('manager')
def set_location_validity(lang_code, location_id):
    """Set a location's data-validity flag (manager+).

    Marking a location invalid (is_valid=False) excludes its data from
    dashboards and exports immediately, and from the precomputed analytics
    tables on the next recalculation. Accepts form or JSON `is_valid`
    (true/false) and an optional `note`.

    Managers may only toggle locations that belong to one of their
    institutions; admins (and quality_control) may toggle any location.
    """
    # The page's fetch() posts a JSON body (Content-Type: application/json) but
    # sets neither Accept nor X-Requested-With, so request.is_json must be part
    # of the check — otherwise the route falls through to a 302 HTML redirect and
    # the client's r.json() throws, surfacing a bogus "Error." after a successful
    # commit.
    wants_json = request.is_json \
        or request.accept_mimetypes.best == 'application/json' \
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    ct_session = get_ct_session()
    try:
        loc = ct_session.query(Location).get(location_id)
        if not loc:
            if wants_json:
                return jsonify({'error': _('Локацію не знайдено.')}), 404
            flash(_('Локацію не знайдено.'), 'danger')
            return redirect(request.referrer or url_for('camera_traps.manage_locations', lang_code=g.lang_code))

        # Managers may only toggle locations within their institutions.
        if not _user_can_access_location(ct_session, location_id):
            if wants_json:
                return jsonify({'error': _('Немає доступу до цієї локації.')}), 403
            flash(_('Немає доступу до цієї локації.'), 'danger')
            return redirect(request.referrer or url_for('camera_traps.manage_locations', lang_code=g.lang_code))

        body = request.get_json(silent=True) or {}
        raw = request.form.get('is_valid')
        if raw is None:
            raw = body.get('is_valid')
        # Absent → default to valid (idempotent "restore"); explicit false marks invalid.
        is_valid = True if raw is None else str(raw).strip().lower() in ('1', 'true', 'on', 'yes')
        note = (request.form.get('note') or body.get('note') or '').strip() or None

        loc.is_valid = is_valid
        loc.invalid_note = None if is_valid else note
        ct_session.commit()

        msg = _('Локацію позначено валідною.') if is_valid else \
            _('Локацію позначено невалідною — її дані виключено з дашбордів і експорту.')
        if wants_json:
            return jsonify({'success': True, 'is_valid': is_valid,
                            'invalid_note': loc.invalid_note, 'message': msg}), 200
        flash(msg, 'success')
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error setting validity for location {location_id}: {e}")
        if wants_json:
            return jsonify({'error': _('Помилка зміни валідності локації.')}), 500
        flash(_('Помилка зміни валідності локації.'), 'danger')
    finally:
        close_ct_session()
    return redirect(request.referrer or url_for('camera_traps.manage_locations', lang_code=g.lang_code))


# ── Deployments ──────────────────────────────────────────────────────────────
DEPLOYMENT_STR_FIELDS = ['name', 'study_season', 'study_design', 'camera_id',
                         'camera_model', 'serial_number']
DEPLOYMENT_INT_FIELDS = ['study_year', 'n_days_working', 'n_photos']
DEPLOYMENT_DATE_FIELDS = ['start_date', 'end_date']
DEPLOYMENT_TIME_FIELDS = ['start_time', 'end_time']
DEPLOYMENT_TEXT_FIELDS = ['qc_local_datetime_issue', 'qc_comment']
DEPLOYMENT_BOOL_FIELDS = [
    'qc_non_functional', 'qc_stolen', 'qc_hardware_issue', 'qc_firmware_issue',
    'qc_settings_issue', 'qc_battery_issue', 'qc_sd_issue', 'qc_no_data_uploaded_by_pa',
    'qc_uploaded_data_is_not_raw', 'qc_no_gps_coordinates', 'qc_no_species_captured',
    'qc_placement_incorrect', 'qc_poor_placement', 'qc_feeding_location',
    'qc_installation_incorrect', 'qc_lapse_photos_missed', 'qc_installation_photos_missed',
    'qc_deinstallation_photos_missed', 'qc_distance_reference_photos_missed',
    'qc_datetime_photos_missed', 'qc_local_datetime_not_set', 'qc_data_not_usable',
    'qc_used_brf',
]


def _deployment_to_dict(dep):
    d = {
        'id': dep.id,
        'location_id': dep.location_id,
        'n_days_calc': dep.n_days_calc,
        'history_unknown': dep.history_unknown,
    }
    for f in DEPLOYMENT_STR_FIELDS + DEPLOYMENT_INT_FIELDS + DEPLOYMENT_TEXT_FIELDS:
        d[f] = getattr(dep, f)
    for f in DEPLOYMENT_BOOL_FIELDS:
        d[f] = getattr(dep, f)
    for f in DEPLOYMENT_DATE_FIELDS:
        v = getattr(dep, f)
        d[f] = v.isoformat() if v else None
    for f in DEPLOYMENT_TIME_FIELDS:
        v = getattr(dep, f)
        d[f] = v.strftime('%H:%M') if v else None
    return d


def _apply_deployment_fields(dep, data):
    """Apply submitted fields to a deployment (shared by create/update).
    Raises ValueError on invalid date/number format."""
    from datetime import datetime as _dt
    for f in DEPLOYMENT_STR_FIELDS:
        if f in data:
            val = data.get(f)
            val = val.strip() if isinstance(val, str) and val.strip() else None
            if f == 'name' and not val:
                continue
            setattr(dep, f, val)
    for f in DEPLOYMENT_INT_FIELDS:
        if f in data:
            v = data.get(f)
            setattr(dep, f, int(v) if v not in (None, '', []) else None)
    for f in DEPLOYMENT_TEXT_FIELDS:
        if f in data:
            v = data.get(f)
            setattr(dep, f, v.strip() if isinstance(v, str) and v.strip() else None)
    for f in DEPLOYMENT_BOOL_FIELDS:
        if f in data:
            v = data.get(f)
            setattr(dep, f, None if v is None else bool(v))
    for f in DEPLOYMENT_DATE_FIELDS:
        if f in data:
            v = data.get(f)
            setattr(dep, f, _dt.strptime(v, '%Y-%m-%d').date() if v else None)
    for f in DEPLOYMENT_TIME_FIELDS:
        if f in data:
            v = data.get(f)
            setattr(dep, f, _dt.strptime(v, '%H:%M').time() if v else None)


def _managed_location_ids_select():
    """SELECT of location ids linked to an institution the current user manages."""
    return select(location_institutions.c.location_id).where(
        location_institutions.c.institution_id.in_(
            ct_access.manage_institution_ids(current_user)))


def _user_can_manage_location(ct_session, location_id):
    """Admin → always; otherwise the user must manage one of the location's
    institutions. Seeing the location is not enough since 2026-10-27."""
    if current_user.has_role('admin'):
        return True
    managed = ct_access.manage_institution_ids(current_user)
    if not managed or location_id is None:
        return False
    return ct_session.execute(
        select(location_institutions.c.location_id).where(
            (location_institutions.c.location_id == location_id) &
            (location_institutions.c.institution_id.in_(managed))
        ).limit(1)
    ).fetchone() is not None


def _user_can_access_location(ct_session, location_id):
    """admin/quality_control → always; manager → only if they manage one of the
    location's institutions (seeing it is not enough since 2026-10-27)."""
    if current_user.has_role('admin') or current_user.has_role('quality_control'):
        return True
    user_inst_ids = ct_access.manage_institution_ids(current_user)
    if not user_inst_ids:
        return False
    access = ct_session.execute(
        select(location_institutions.c.location_id).where(
            (location_institutions.c.location_id == location_id) &
            (location_institutions.c.institution_id.in_(user_inst_ids))
        ).limit(1)
    ).fetchone()
    return access is not None


@camera_traps_bp.route('/manage-deployments')
@login_required
@role_required('manager', 'quality_control')
def manage_deployments(lang_code):
    """Deployment management page: location map + deployments table/form."""
    ct_session = get_ct_session()
    try:
        is_admin = current_user.has_role('admin')
        is_full_access = is_admin or current_user.has_role('quality_control')
        user_inst_ids = ct_access.manage_institution_ids(current_user)

        if is_full_access:
            locations_objects = ct_session.query(Location).order_by(Location.name).all()
        elif user_inst_ids:
            locations_objects = (
                ct_session.query(Location)
                .join(location_institutions, Location.id == location_institutions.c.location_id)
                .filter(location_institutions.c.institution_id.in_(user_inst_ids))
                .order_by(Location.name).distinct().all()
            )
        else:
            locations_objects = []

        loc_ids = [loc.id for loc in locations_objects]

        # Location–institution links (for the filter)
        if loc_ids:
            inst_rows = ct_session.execute(
                select(location_institutions.c.location_id, location_institutions.c.institution_id)
                .where(location_institutions.c.location_id.in_(loc_ids))
            ).fetchall()
            loc_inst_map = {}
            for row in inst_rows:
                loc_inst_map.setdefault(row.location_id, []).append(row.institution_id)
        else:
            loc_inst_map = {}

        used_inst_ids = set()
        for ids in loc_inst_map.values():
            used_inst_ids.update(ids)
        if is_full_access and used_inst_ids:
            filter_institutions = Institution.query.filter(
                Institution.id.in_(used_inst_ids)).order_by(Institution.name_uk).all()
        elif used_inst_ids:
            filter_institutions = [i for i in ct_access.manage_institutions(current_user) if i.id in used_inst_ids]
        else:
            filter_institutions = []

        # Deployments for visible locations. Admin / quality_control also see deployments
        # without GPS (location_id IS NULL); regular managers — only those with a location.
        dep_q = ct_session.query(Deployment)
        if is_full_access:
            cond = Deployment.location_id.is_(None)
            if loc_ids:
                cond = Deployment.location_id.in_(loc_ids) | cond
            deps = dep_q.filter(cond).order_by(Deployment.location_id.nullslast(),
                                               Deployment.start_date).all()
        elif loc_ids:
            deps = (dep_q.filter(Deployment.location_id.in_(loc_ids))
                    .order_by(Deployment.location_id, Deployment.start_date).all())
        else:
            deps = []
        dep_count_map = {}
        for dep in deps:
            dep_count_map[dep.location_id] = dep_count_map.get(dep.location_id, 0) + 1

        locations_data = []
        for loc in locations_objects:
            locations_data.append({
                'id': loc.id,
                'name': loc.name,
                'latitude': float(loc.latitude),
                'longitude': float(loc.longitude),
                'institution_ids': loc_inst_map.get(loc.id, []),
                'deployment_count': dep_count_map.get(loc.id, 0),
            })

        deployments_data = [{
            'id': dep.id,
            'location_id': dep.location_id,
            'name': dep.name,
            'study_year': dep.study_year,
            'study_season': dep.study_season,
            'start_date': dep.start_date.isoformat() if dep.start_date else None,
            'end_date': dep.end_date.isoformat() if dep.end_date else None,
            'camera_id': dep.camera_id,
            'qc_data_not_usable': dep.qc_data_not_usable,
        } for dep in deps]

        years = sorted({dep.study_year for dep in deps if dep.study_year}, reverse=True)

        return render_template('manage_deployments.html',
                               locations=locations_data,
                               deployments_data=deployments_data,
                               geoserver_url=current_app.config['GEOSERVER_URL'],
                               filter_institutions=filter_institutions,
                               years=years,
                               is_admin=is_full_access,  # quality_control also sees everything
                               can_edit_locations=current_user.has_role('manager'),  # manage-locations is manager-only
                               bool_fields=DEPLOYMENT_BOOL_FIELDS)
    except Exception as e:
        current_app.logger.error(f"Error loading deployment management page: {e}", exc_info=True)
        flash(_("Помилка завантаження сторінки управління деплойментами."), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/deployment/<int:deployment_id>')
@login_required
@role_required('manager', 'quality_control')
def api_get_deployment(lang_code, deployment_id):
    ct_session = get_ct_session()
    try:
        dep = ct_session.query(Deployment).get(deployment_id)
        if not dep:
            return jsonify({'error': _('Деплоймент не знайдено.')}), 404
        if not _user_can_access_location(ct_session, dep.location_id):
            return jsonify({'error': _('Немає доступу.')}), 403
        return jsonify(_deployment_to_dict(dep))
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/update-deployment/<int:deployment_id>', methods=['POST'])
@login_required
@role_required('manager', 'quality_control')
def update_deployment(lang_code, deployment_id):
    """Update deployment fields. Managers may only edit deployments for their institution's locations."""
    ct_session = get_ct_session()
    try:
        dep = ct_session.query(Deployment).get(deployment_id)
        if not dep:
            return jsonify({'success': False, 'error': _('Деплоймент не знайдено.')}), 404
        if not _user_can_access_location(ct_session, dep.location_id):
            return jsonify({'success': False, 'error': _('Немає доступу до цього деплойменту.')}), 403

        data = request.json or {}
        if 'name' in data and not (data.get('name') or '').strip():
            return jsonify({'success': False, 'error': _('Назва деплойменту обов\'язкова.')}), 400

        _apply_deployment_fields(dep, data)
        ct_session.commit()
        return jsonify({'success': True, 'message': _('Деплоймент оновлено успішно!'),
                        'deployment': _deployment_to_dict(dep)})
    except ValueError:
        ct_session.rollback()
        return jsonify({'success': False, 'error': _('Невірний формат дати/числа.')}), 400
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error updating deployment {deployment_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка збереження даних.')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/deployment/create', methods=['POST'])
@login_required
@role_required('manager', 'quality_control')
def api_create_deployment(lang_code):
    """Create a new deployment for the selected location."""
    ct_session = get_ct_session()
    try:
        data = request.json or {}
        location_id = data.get('location_id')
        if not location_id:
            return jsonify({'success': False, 'error': _('Не вказано локацію.')}), 400
        location_id = int(location_id)
        if not _user_can_access_location(ct_session, location_id):
            return jsonify({'success': False, 'error': _('Немає доступу до цієї локації.')}), 403
        if not ct_session.query(Location).get(location_id):
            return jsonify({'success': False, 'error': _('Локацію не знайдено.')}), 404

        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'success': False, 'error': _('Назва деплойменту обов\'язкова.')}), 400

        dep = Deployment(location_id=location_id, name=name, created_by_id=current_user.id)
        _apply_deployment_fields(dep, data)
        ct_session.add(dep)
        ct_session.commit()
        return jsonify({'success': True, 'message': _('Деплоймент створено успішно!'),
                        'deployment': _deployment_to_dict(dep)})
    except ValueError:
        ct_session.rollback()
        return jsonify({'success': False, 'error': _('Невірний формат дати/числа.')}), 400
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error creating deployment: {e}", exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка збереження даних.')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/deployment/<int:deployment_id>/delete', methods=['POST'])
@login_required
@role_required('manager', 'quality_control')
def delete_deployment(lang_code, deployment_id):
    """Delete a deployment. Managers may only delete deployments for their institution's locations."""
    ct_session = get_ct_session()
    try:
        dep = ct_session.query(Deployment).get(deployment_id)
        if not dep:
            return jsonify({'success': False, 'error': _('Деплоймент не знайдено.')}), 404
        if not _user_can_access_location(ct_session, dep.location_id):
            return jsonify({'success': False, 'error': _('Немає доступу до цього деплойменту.')}), 403
        location_id = dep.location_id
        ct_session.delete(dep)
        ct_session.commit()
        return jsonify({'success': True, 'message': _('Деплоймент видалено.'),
                        'location_id': location_id})
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error deleting deployment {deployment_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка видалення.')}), 500
    finally:
        close_ct_session()


# Export: (column header as in the original Excel → Deployment model attribute)
DEPLOYMENT_EXPORT_QC = [
    ('qc_non_functional', 'qc_non_functional'),
    ('qc_stolen', 'qc_stolen'),
    ('qc_hardware_issue', 'qc_hardware_issue'),
    ('qc_firmware_issue', 'qc_firmware_issue'),
    ('qc_settings_issue', 'qc_settings_issue'),
    ('qc_battery_issue', 'qc_battery_issue'),
    ('qc_sd_issue', 'qc_sd_issue'),
    ('qc_no_data_uploaded_by_PA', 'qc_no_data_uploaded_by_pa'),
    ('qc_uploaded_data_is_not_raw', 'qc_uploaded_data_is_not_raw'),
    ('qc_no_GPS_coordinates', 'qc_no_gps_coordinates'),
    ('qc_no_species_captured', 'qc_no_species_captured'),
    ('qc_placement_incorrect', 'qc_placement_incorrect'),
    ('qc_poor_placement', 'qc_poor_placement'),
    ('qc_feeding_location', 'qc_feeding_location'),
    ('qc_installation_incorrect', 'qc_installation_incorrect'),
    ('qc_lapse_photos_missed', 'qc_lapse_photos_missed'),
    ('qc_installation_photos_missed', 'qc_installation_photos_missed'),
    ('qc_deinstallation_photos_missed', 'qc_deinstallation_photos_missed'),
    ('qc_distance_reference_photos_missed', 'qc_distance_reference_photos_missed'),
    ('qc_datetime_photos_missed', 'qc_datetime_photos_missed'),
    ('qc_local_datetime_not_set', 'qc_local_datetime_not_set'),
    ('qc_local_datetime_issue', 'qc_local_datetime_issue'),
    ('qc_data_not_usable', 'qc_data_not_usable'),
    ('qc_used_brf', 'qc_used_brf'),
    ('qc_comment', 'qc_comment'),
]


def _resolve_export_location_ids(ct_session, is_admin, user_inst_ids, institution_id):
    """Return a list of location_ids respecting the user's role and an optional institution filter."""
    if institution_id:
        if not is_admin and institution_id not in user_inst_ids:
            return None  # no access
        target = [institution_id]
    elif is_admin:
        target = None  # all locations
    else:
        target = user_inst_ids
    if target is None:
        return [lid for (lid,) in ct_session.query(Location.id).all()]
    rows = ct_session.execute(
        select(location_institutions.c.location_id)
        .where(location_institutions.c.institution_id.in_(target)).distinct()
    ).fetchall()
    return [r[0] for r in rows]


@camera_traps_bp.route('/export-deployments')
@login_required
@role_required('manager', 'quality_control')
def export_deployments(lang_code):
    """Export deployments to Excel respecting filters (institution, year).
    File structure mirrors the original ARD Excel plus institution name and ecoregion."""
    import io
    import pandas as pd

    ct_session = get_ct_session()
    try:
        is_admin = current_user.has_role('admin')
        is_full_access = is_admin or current_user.has_role('quality_control')
        user_inst_ids = ct_access.manage_institution_ids(current_user)

        institution_id = request.args.get('institution_id', type=int)
        year = request.args.get('year', type=int)

        loc_ids = _resolve_export_location_ids(ct_session, is_full_access, user_inst_ids, institution_id)
        if loc_ids is None:
            flash(_('Немає доступу до цієї установи.'), 'danger')
            return redirect(url_for('camera_traps.manage_deployments', lang_code=lang_code))

        q = ct_session.query(Deployment).filter(Deployment.location_id.in_(loc_ids)) if loc_ids else None
        deps = []
        if loc_ids:
            if year:
                q = q.filter(Deployment.study_year == year)
            deps = q.order_by(Deployment.study_year, Deployment.location_id, Deployment.name).all()

        # Locations (coordinates) + location → institution map
        locs = {l.id: l for l in ct_session.query(Location).filter(Location.id.in_(loc_ids)).all()} if loc_ids else {}
        loc_inst = {}
        if loc_ids:
            for row in ct_session.execute(
                select(location_institutions.c.location_id, location_institutions.c.institution_id)
                .where(location_institutions.c.location_id.in_(loc_ids))
            ).fetchall():
                loc_inst.setdefault(row.location_id, row.institution_id)  # first institution

        inst_ids = set(loc_inst.values())
        inst_map = {i.id: i for i in Institution.query.filter(Institution.id.in_(inst_ids)).all()} if inst_ids else {}

        uk = (lang_code == 'uk')

        def inst_name(inst):
            if not inst:
                return None
            return inst.name_uk if uk else (inst.name_en or inst.name_uk)

        def region_name(inst):
            if not inst:
                return None
            return inst.ecoregion_uk if uk else (inst.ecoregion_en or inst.ecoregion_uk)

        rows = []
        for dep in deps:
            loc = locs.get(dep.location_id)
            inst = inst_map.get(loc_inst.get(dep.location_id))
            row = {
                'study_area_id': inst.code if inst else None,
                'study_area_name_EN': inst_name(inst),
                'region_name_EN': region_name(inst),
                'study_year': dep.study_year,
                'study_season': dep.study_season,
                'study_design': dep.study_design,
                'camera_id': dep.camera_id,
                'latitude': float(loc.latitude) if loc else None,
                'longitude': float(loc.longitude) if loc else None,
                'start_date': dep.start_date.isoformat() if dep.start_date else None,
                'start_time': dep.start_time.strftime('%H:%M') if dep.start_time else None,
                'end_date': dep.end_date.isoformat() if dep.end_date else None,
                'end_time': dep.end_time.strftime('%H:%M') if dep.end_time else None,
                'n_days_working': dep.n_days_working,
                'n_photos': dep.n_photos,
                'camera_model': dep.camera_model,
                'serial_number': dep.serial_number,
                'deployment_id': dep.name,
            }
            for header, attr in DEPLOYMENT_EXPORT_QC:
                row[header] = getattr(dep, attr)
            rows.append(row)

        columns = ['study_area_id', 'study_area_name_EN', 'region_name_EN', 'study_year',
                   'study_season', 'study_design', 'camera_id', 'latitude', 'longitude',
                   'start_date', 'start_time', 'end_date', 'end_time', 'n_days_working',
                   'n_photos', 'camera_model', 'serial_number', 'deployment_id'] + \
                  [h for h, _a in DEPLOYMENT_EXPORT_QC]

        df = pd.DataFrame(rows, columns=columns)
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine='openpyxl') as writer:
            df.to_excel(writer, sheet_name='deployments', index=False)
        buf.seek(0)

        parts = ['deployments']
        if institution_id and inst_map:
            code = next(iter(inst_map.values())).code
            if code:
                parts.append(str(code))
        if year:
            parts.append(str(year))
        filename = '_'.join(parts) + '.xlsx'

        return Response(
            buf.getvalue(),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': f'attachment;filename={filename}'}
        )
    except Exception as e:
        current_app.logger.error(f"Error exporting deployments: {e}", exc_info=True)
        flash(_('Помилка експорту.'), 'danger')
        return redirect(url_for('camera_traps.manage_deployments', lang_code=lang_code))
    finally:
        close_ct_session()


# Derived QC fields (computed on the fly, as in the R location-analysis script).
# Critical / non-critical — for sort order and chart colouring.
QUALITY_FIELDS_CRITICAL = [
    'qc_summary', 'qc_data_not_usable', 'qc_no_gps_coordinates', 'qc_feeding_location',
    'qc_installation_incorrect', 'qc_placement_incorrect', 'qc_hardware_issue',
    'qc_no_data_uploaded_by_pa', 'qc_uploaded_data_is_not_raw', 'qc_lapse_photos_missed',
    'qc_local_datetime_not_set', 'qc_sd_issue', 'qc_battery_issue', 'qc_non_functional',
]
QUALITY_FIELDS_NONCRITICAL = [
    'qc_poor_placement', 'qc_no_species_captured', 'qc_min_days_not_reached',
    'qc_installation_photos_missed', 'qc_deinstallation_photos_missed',
    'qc_distance_reference_photos_missed', 'qc_datetime_photos_missed',
    'qc_settings_issue', 'qc_firmware_issue', 'qc_stolen',
]

# QC filter order as in the original Excel (+ derived summary fields at the end).
QC_FILTER_ORDER = [
    'qc_non_functional', 'qc_stolen', 'qc_hardware_issue', 'qc_firmware_issue',
    'qc_settings_issue', 'qc_battery_issue', 'qc_sd_issue', 'qc_no_data_uploaded_by_pa',
    'qc_uploaded_data_is_not_raw', 'qc_no_gps_coordinates', 'qc_no_species_captured',
    'qc_placement_incorrect', 'qc_poor_placement', 'qc_feeding_location',
    'qc_installation_incorrect', 'qc_lapse_photos_missed', 'qc_installation_photos_missed',
    'qc_deinstallation_photos_missed', 'qc_distance_reference_photos_missed',
    'qc_datetime_photos_missed', 'qc_local_datetime_not_set', 'qc_data_not_usable',
    'qc_summary', 'qc_min_days_not_reached',
]


def _b(v):
    """Treat None as False for quality logic (where we need to check whether there is a problem)."""
    return bool(v) if v is not None else False


def _kor(*vals):
    """Three-valued OR (as in R). True dominates; in the absence of True, NA yields NA."""
    has_na = False
    for v in vals:
        if v is True:
            return True
        if v is None:
            has_na = True
    return None if has_na else False


def _kand(a, b):
    """Three-valued AND. False dominates; in the absence of False, NA yields NA."""
    if a is False or b is False:
        return False
    if a is None or b is None:
        return None
    return True


@camera_traps_bp.route('/data-quality')
@login_required
@role_required('manager', 'quality_control')
def data_quality(lang_code):
    """Data quality assessment page: map + interactive QC charts.
    Derived fields are computed as in R script 01_Camera_trap_location_analysis."""
    ct_session = get_ct_session()
    try:
        is_admin = current_user.has_role('admin')
        is_full_access = is_admin or current_user.has_role('quality_control')
        user_inst_ids = ct_access.manage_institution_ids(current_user)
        # _resolve_export_location_ids takes is_admin — pass True for quality_control so
        # it gets ALL locations (full access).
        loc_ids = _resolve_export_location_ids(ct_session, is_full_access, user_inst_ids, None)
        if not loc_ids:
            loc_ids = []

        # Admin / quality_control also see deployments without GPS (location_id IS NULL).
        dep_q = ct_session.query(Deployment)
        if is_full_access:
            cond = Deployment.location_id.is_(None)
            if loc_ids:
                cond = Deployment.location_id.in_(loc_ids) | cond
            deps = dep_q.filter(cond).all()
        else:
            deps = dep_q.filter(Deployment.location_id.in_(loc_ids)).all() if loc_ids else []
        locs = {l.id: l for l in ct_session.query(Location).filter(Location.id.in_(loc_ids)).all()} \
            if loc_ids else {}
        loc_inst = {}
        if loc_ids:
            for row in ct_session.execute(
                select(location_institutions.c.location_id, location_institutions.c.institution_id)
                .where(location_institutions.c.location_id.in_(loc_ids))
            ).fetchall():
                loc_inst.setdefault(row.location_id, row.institution_id)
        inst_map = {i.id: i for i in Institution.query.filter(
            Institution.id.in_(set(loc_inst.values()))).all()} if loc_inst else {}
        uk = (lang_code == 'uk')

        records = []
        for dep in deps:
            loc = locs.get(dep.location_id)
            inst = inst_map.get(loc_inst.get(dep.location_id))
            lat = float(loc.latitude) if loc and loc.latitude is not None else None
            lon = float(loc.longitude) if loc and loc.longitude is not None else None

            n_days = dep.n_days_calc
            if n_days is None and dep.start_date and dep.end_date:
                n_days = (dep.end_date - dep.start_date).days

            qc_no_gps = (lat is None or lon is None)  # always True/False
            # Three-valued logic (as in R): NA OR NA = NA; NA OR TRUE = TRUE; FALSE OR FALSE = FALSE.
            data_not_usable = _kor(
                dep.qc_data_not_usable,
                qc_no_gps,
                dep.qc_feeding_location,
                dep.qc_hardware_issue,
                _kand(dep.qc_installation_incorrect, dep.qc_no_species_captured),
                _kand(dep.qc_placement_incorrect,    dep.qc_no_species_captured),
                _kand(dep.qc_poor_placement,         dep.qc_no_species_captured),
            )
            qc_summary = _kor(
                data_not_usable, dep.qc_no_data_uploaded_by_pa,
                dep.qc_sd_issue, dep.qc_stolen, dep.qc_non_functional,
            )
            min_days_not_reached = None
            if n_days is not None and dep.study_season:
                if dep.study_season == 'Winter':
                    min_days_not_reached = n_days < 100
                elif dep.study_season == 'Summer':
                    min_days_not_reached = n_days < 60

            # For map marker status, treat None as "no problem" (None != True).
            if qc_summary is True:
                status = 'issue'
            elif dep.study_season == 'Summer':
                status = 'normal_summer'
            else:
                status = 'normal_winter'

            rec = {
                'id': dep.id, 'name': dep.name, 'location_id': dep.location_id,
                'lat': lat, 'lon': lon, 'status': status,
                'region': (inst.ecoregion_uk if uk else (inst.ecoregion_en or inst.ecoregion_uk)) if inst else None,
                'study_area': (inst.name_uk if uk else (inst.name_en or inst.name_uk)) if inst else None,
                'study_area_id': inst.code if inst else None,
                'study_year': dep.study_year, 'study_season': dep.study_season,
                'study_design': dep.study_design, 'camera_model': dep.camera_model,
                'camera_id': dep.camera_id, 'n_days_working': n_days, 'n_photos': dep.n_photos,
                # derived QC fields
                'qc_no_gps_coordinates': qc_no_gps,
                'qc_data_not_usable': data_not_usable,
                'qc_summary': qc_summary,
                'qc_min_days_not_reached': min_days_not_reached,
            }
            for f in DEPLOYMENT_BOOL_FIELDS:
                if f not in rec:  # don't overwrite derived fields
                    rec[f] = dep.__getattribute__(f)
            records.append(rec)

        # Categorical filter options
        def distinct(key):
            return sorted({r[key] for r in records if r[key] not in (None, '')},
                          key=lambda x: str(x))
        filter_options = {
            'region': distinct('region'),
            'study_area': distinct('study_area'),
            'study_year': sorted({r['study_year'] for r in records if r['study_year']}, reverse=True),
            'study_season': distinct('study_season'),
            'study_design': distinct('study_design'),
            'camera_model': distinct('camera_model'),
        }

        return render_template('data_quality.html',
                               records=records,
                               filter_options=filter_options,
                               qc_fields=QC_FILTER_ORDER,
                               geoserver_url=current_app.config['GEOSERVER_URL'])
    except Exception as e:
        current_app.logger.error(f"Error loading data quality page: {e}", exc_info=True)
        flash(_("Помилка завантаження сторінки якості даних."), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/update-location/<int:location_id>', methods=['POST'])
@login_required
@role_required('manager')
def update_location(lang_code, location_id):
    """API for updating location data. Managers may only update locations of their own institutions."""
    ct_session = get_ct_session()
    try:
        is_admin = current_user.has_role('admin')

        # Check access to the location by institution
        if not is_admin:
            user_inst_ids = ct_access.manage_institution_ids(current_user)
            if not user_inst_ids:
                return jsonify({'success': False, 'error': _('Немає доступу.')}), 403
            access = ct_session.execute(
                select(location_institutions.c.location_id).where(
                    (location_institutions.c.location_id == location_id) &
                    (location_institutions.c.institution_id.in_(user_inst_ids))
                ).limit(1)
            ).fetchone()
            if not access:
                return jsonify({'success': False, 'error': _('Немає доступу до цієї локації.')}), 403

        data = request.json
        location = ct_session.query(Location).get(location_id)
        if not location:
            return jsonify({'success': False, 'error': _('Локацію не знайдено.')}), 404

        if 'name' in data and not (data.get('name') or '').strip():
            return jsonify({'success': False, 'error': _('Вкажіть назву локації.')}), 400
        # A manager's save rewrites only their own institution rows, so an empty
        # list would strip the location from every institution they manage.
        if not is_admin and data.get('institution_ids') == []:
            return jsonify({'success': False, 'error': _('Оберіть установу.')}), 400

        location.name = data.get('name', location.name)
        location.latitude = data.get('latitude', location.latitude)
        location.longitude = data.get('longitude', location.longitude)
        location.description = data.get('description', location.description)

        # Coordinate quality only when the form sends it (older clients do not).
        if 'centroid_id' in data or 'coordinate_uncertainty_m' in data:
            inst_for_check = data.get('institution_ids')
            if inst_for_check is None:
                inst_for_check = [r[0] for r in ct_session.execute(
                    select(location_institutions.c.institution_id).where(
                        location_institutions.c.location_id == location_id)).fetchall()]
            quality, quality_error = _location_quality(
                ct_session, data, [int(i) for i in inst_for_check if str(i).isdigit()])
            if quality_error:
                return jsonify({'success': False, 'error': quality_error}), 400
            for key, value in quality.items():
                setattr(location, key, value)

        biotope_ids = data.get('biotope_ids', [])
        selected_biotopes = ct_session.query(Biotope).filter(Biotope.id.in_(biotope_ids)).all()
        location.biotopes = selected_biotopes

        # Update institutions
        new_inst_ids = data.get('institution_ids')
        if new_inst_ids is not None:
            if not is_admin:
                if not all(i_id in user_inst_ids for i_id in new_inst_ids):
                    return jsonify({'success': False, 'error': _('Немає доступу.')}), 403
                ct_session.execute(
                    location_institutions.delete().where(
                        (location_institutions.c.location_id == location_id) &
                        (location_institutions.c.institution_id.in_(user_inst_ids))
                    )
                )
            else:
                ct_session.execute(
                    location_institutions.delete().where(
                        location_institutions.c.location_id == location_id
                    )
                )
            if new_inst_ids:
                ct_session.execute(
                    location_institutions.insert(),
                    [{'location_id': location_id, 'institution_id': i_id} for i_id in new_inst_ids]
                )

        ct_session.commit()
        return jsonify({'success': True, 'message': _('Дані локації оновлено успішно!')})
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error updating location {location_id}: {e}")
        return jsonify({'success': False, 'error': _('Помилка збереження даних.')}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/location/create', methods=['POST'])
@login_required
@role_required('manager')
def api_create_location_admin(lang_code):
    """API for creating a new location. Managers may only create locations for their own institutions."""
    ct_session = get_ct_session()
    try:
        is_admin = current_user.has_role('admin')
        user_inst_ids = ct_access.manage_institution_ids(current_user)

        data = request.json
        name = (data.get('name') or '').strip()
        description = (data.get('description') or '').strip()
        lat = data.get('lat')
        lon = data.get('lon')
        biotope_ids = data.get('biotope_ids', [])
        institution_ids = [int(i) for i in (data.get('institution_ids') or []) if i]

        if not name:
            return jsonify({'success': False, 'error': _('Вкажіть назву локації.')}), 400
        if lat is None or lon is None:
            return jsonify({'success': False, 'error': _('Вкажіть координати.')}), 400

        # An institution is mandatory: a location outside every institution of
        # its creator disappears from their list at once (since 2026-11-02).
        if not institution_ids:
            return jsonify({'success': False, 'error': _('Оберіть установу.')}), 400

        # Validation: managers can only assign their own institutions
        if not is_admin:
            if not all(i_id in user_inst_ids for i_id in institution_ids):
                return jsonify({'success': False, 'error': _('Немає доступу до цієї установи.')}), 403

        quality, quality_error = _location_quality(ct_session, data, institution_ids)
        if quality_error:
            return jsonify({'success': False, 'error': quality_error}), 400
        if quality['coordinate_category'] == coord_quality.CATEGORY_CENTROID:
            lat, lon = quality.pop('latitude'), quality.pop('longitude')

        new_location = Location(
            name=name,
            description=description or None,
            latitude=lat,
            longitude=lon,
            created_by_id=current_user.id,
            **quality
        )
        if biotope_ids:
            selected_biotopes = ct_session.query(Biotope).filter(Biotope.id.in_(biotope_ids)).all()
            new_location.biotopes = selected_biotopes

        ct_session.add(new_location)
        ct_session.flush()
        location_id = new_location.id

        if institution_ids:
            ct_session.execute(
                location_institutions.insert(),
                [{'location_id': location_id, 'institution_id': i_id} for i_id in institution_ids]
            )

        ct_session.commit()

        current_app.logger.info(
            f"User {current_user.username} created CT location '{name}' (id={location_id}, inst={institution_ids})"
        )
        return jsonify({'success': True, 'message': _('Локацію створено успішно!'), 'location_id': location_id}), 201

    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error creating CT location: {e}", exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка сервера при створенні локації.')}), 500
    finally:
        close_ct_session()


# Tables whose rows are data tied to a location: any row blocks deletion.
_LOCATION_DATA_TABLES = (
    (Observation, Observation.location_id, 'has_data',
     _l('На локацію вже завантажено дані, видалити її не можна.')),
    (UploadBatch, UploadBatch.location_id, 'has_data',
     _l('На локацію вже завантажено дані, видалити її не можна.')),
    (Deployment, Deployment.location_id, 'has_deployments',
     _l('Для локації є розгортання. Спершу видаліть їх.')),
    (ServiceVisit, ServiceVisit.location_id, 'has_service_log',
     _l('Для локації є записи журналу обслуговування, видалити її не можна.')),
    (LocationMergeLog, LocationMergeLog.main_location_id, 'has_merge_log',
     _l('Локація брала участь в об\'єднанні локацій, видалити її не можна.')),
)


@camera_traps_bp.route('/api/location/<int:location_id>/delete', methods=['POST'])
@login_required
@role_required('manager')
def api_delete_location(lang_code, location_id):
    """Delete a location created by mistake (since 2026-11-02).

    Refused once anything is tied to it: observations, upload batches,
    deployments, service visits or a merge record. Precomputed per-location
    stats are derived, so they go with it.
    """
    ct_session = get_ct_session()
    try:
        location = ct_session.query(Location).get(location_id)
        if not location:
            return jsonify({'success': False, 'error': _('Локацію не знайдено.')}), 404
        if not _user_can_manage_location(ct_session, location_id):
            return jsonify({'success': False, 'error': _('Немає доступу до цієї локації.')}), 403

        for model, column, code, message in _LOCATION_DATA_TABLES:
            if ct_session.query(column).filter(column == location_id).limit(1).first() is not None:
                return jsonify({'success': False, 'code': code, 'error': str(message)}), 409

        name = location.name
        ct_session.query(LocationStats).filter(LocationStats.location_id == location_id).delete()
        ct_session.query(LocationMonthlyActivity).filter(
            LocationMonthlyActivity.location_id == location_id).delete()
        location.biotopes = []
        ct_session.execute(location_institutions.delete().where(
            location_institutions.c.location_id == location_id))
        ct_session.delete(location)
        ct_session.commit()

        current_app.logger.info(
            f"User {current_user.username} deleted CT location '{name}' (id={location_id})")
        return jsonify({'success': True, 'message': _('Локацію видалено.')})
    except IntegrityError:
        # A reference this guard does not know about: keep the location.
        ct_session.rollback()
        return jsonify({'success': False, 'code': 'referenced',
                        'error': _('Локація має пов\'язані дані, видалити її не можна.')}), 409
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error deleting CT location {location_id}: {e}", exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка сервера при видаленні локації.')}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/admin/delete-unfavorited-originals', methods=['POST'])
@login_required
@role_required('admin')
def manual_delete_originals(lang_code):
    """Route for manually triggering deletion of original files not marked as favourite."""
    try:
        current_app.logger.info(f"Manual deletion of unfavorited originals triggered by admin: {current_user.username}")

        # Import the helper
        from .background_tasks import delete_unfavorited_raw_files
        
        result = delete_unfavorited_raw_files()
        
        if result.get('success'):
            flash(_(result.get('message', 'Процес видалення файлів успішно завершено.')), 'success')
        else:
            flash(_(f"Помилка під час видалення: {result.get('error', 'Невідома помилка.')}"), 'danger')
            
    except Exception as e:
        current_app.logger.error(f"Manual deletion task failed. Error: {e}")
        flash(_('Під час процесу видалення файлів сталася несподівана помилка. Перевірте логи.'), 'danger')

    return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))

@camera_traps_bp.route('/admin/run-analytics', methods=['POST'])
@login_required
@role_required('admin')
def manual_run_analytics(lang_code):
    """
    Start a FULL analytics recalculation in the background and return immediately.

    Previously the recalculation (~3 min) ran synchronously and exceeded
    gunicorn --timeout → worker killed → 500. Now start_async_analytics
    launches a threading thread while the client polls /admin/analytics/status.

    Responds in two ways:
      • AJAX (Accept: application/json) → 202/409 JSON (for polling UI);
      • regular form POST → flash + redirect (graceful fallback without JS).
    """
    from .analytics_calculator import start_async_analytics

    wants_json = request.accept_mimetypes.best == 'application/json' \
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    # Admin-panel checkbox "Discard invalid locations" (default ON). Absent param
    # is treated as ON so direct/no-JS calls keep invalid locations out; the UI
    # posts an explicit 'false' only when the admin unchecks the box.
    _raw_excl = request.form.get('exclude_invalid_locations')
    if _raw_excl is None:
        _json = request.get_json(silent=True) or {}
        _raw_excl = _json.get('exclude_invalid_locations')
    exclude_invalid = True if _raw_excl is None else \
        str(_raw_excl).strip().lower() in ('1', 'true', 'on', 'yes')

    try:
        current_app.logger.info(
            f"Manual analytics recalculation triggered by admin: {current_user.username} "
            f"(exclude_invalid_locations={exclude_invalid})"
        )
        started = start_async_analytics(
            triggered_by=current_user.id,
            exclude_invalid_locations=exclude_invalid,
        )

        if started:
            if wants_json:
                return jsonify({'success': True, 'status': 'running',
                                'message': _('Перерахунок аналітики запущено у фоні.')}), 202
            flash(_('Перерахунок аналітики запущено у фоні. Це може зайняти кілька '
                    'хвилин — статус оновиться на цій сторінці.'), 'info')
        else:
            if wants_json:
                return jsonify({'success': False, 'status': 'running',
                                'message': _('Перерахунок аналітики вже виконується.')}), 409
            flash(_('Перерахунок аналітики вже виконується. Зачекайте завершення.'), 'warning')

    except Exception as e:
        current_app.logger.error(f"Manual analytics recalculation failed to start: {e}", exc_info=True)
        if wants_json:
            return jsonify({'error': _('Не вдалося запустити перерахунок аналітики.')}), 500
        flash(_('Не вдалося запустити перерахунок аналітики. Перевірте логи.'), 'danger')

    return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))


@camera_traps_bp.route('/admin/analytics/status', methods=['GET'])
@login_required
@role_required('admin')
def analytics_status(lang_code):
    """Polling endpoint: return current state of the background analytics recalculation."""
    from .analytics_calculator import get_analytics_status
    try:
        return jsonify(get_analytics_status()), 200
    except Exception as e:
        current_app.logger.exception(f"analytics_status failed: {e}")
        return jsonify({'error': _('Помилка отримання статусу')}), 500


@camera_traps_bp.route('/admin/biotopes/auto-assign', methods=['POST'])
@login_required
@role_required('admin')
def biotope_auto_assign(lang_code):
    """Start background landcover → biotope assignment. Returns 202/409/503 JSON.

    Additive only: existing biotopes on a location are never removed. Guarded by
    GEE availability so it cannot be triggered where Earth Engine is unusable.
    """
    from .biotope_autoassign import (
        gee_landcover_available, start_async_assign,
        DEFAULT_RADIUS_M, DEFAULT_TOP_N,
    )

    wants_json = request.accept_mimetypes.best == 'application/json' \
        or request.headers.get('X-Requested-With') == 'XMLHttpRequest'

    if not gee_landcover_available():
        msg = _('Google Earth Engine недоступний на цьому сервері — '
                'автопризначення біотопів вимкнено.')
        if wants_json:
            return jsonify({'success': False, 'error': msg}), 503
        flash(msg, 'warning')
        return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))

    payload = request.get_json(silent=True) or {}

    def _int_param(name, default, lo, hi):
        raw = request.form.get(name, payload.get(name))
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, val))

    radius_m = _int_param('radius_m', DEFAULT_RADIUS_M, 10, 5000)
    top_n = _int_param('top_n', DEFAULT_TOP_N, 1, 10)
    _raw_only = request.form.get('only_missing_locations',
                                 payload.get('only_missing_locations'))
    only_missing = str(_raw_only).strip().lower() in ('1', 'true', 'on', 'yes')

    try:
        current_app.logger.info(
            f"Biotope auto-assign triggered by {current_user.username} "
            f"(radius={radius_m}m, top_n={top_n}, only_missing={only_missing})"
        )
        started = start_async_assign(
            radius_m=radius_m, top_n=top_n, only_missing_locations=only_missing,
        )
        if started:
            if wants_json:
                return jsonify({'success': True, 'status': 'running',
                                'message': _('Автопризначення біотопів запущено у фоні.')}), 202
            flash(_('Автопризначення біотопів запущено у фоні. Статус оновиться на цій сторінці.'), 'info')
        else:
            if wants_json:
                return jsonify({'success': False, 'status': 'running',
                                'message': _('Автопризначення біотопів вже виконується.')}), 409
            flash(_('Автопризначення біотопів вже виконується. Зачекайте завершення.'), 'warning')
    except Exception as e:
        current_app.logger.error(f"Biotope auto-assign failed to start: {e}", exc_info=True)
        if wants_json:
            return jsonify({'error': _('Не вдалося запустити автопризначення біотопів.')}), 500
        flash(_('Не вдалося запустити автопризначення біотопів. Перевірте логи.'), 'danger')

    return redirect(url_for('camera_traps.admin_panel', lang_code=g.lang_code))


@camera_traps_bp.route('/admin/biotopes/auto-assign/status', methods=['GET'])
@login_required
@role_required('admin')
def biotope_auto_assign_status(lang_code):
    """Polling endpoint: current state of the background biotope assignment."""
    from .biotope_autoassign import get_autoassign_status
    try:
        return jsonify(get_autoassign_status()), 200
    except Exception as e:
        current_app.logger.exception(f"biotope_auto_assign_status failed: {e}")
        return jsonify({'error': _('Помилка отримання статусу')}), 500



@camera_traps_bp.route('/data-export')
@login_required
@role_required('analyst')
def ct_data_export(lang_code):
    """
    Page for preparing and exporting data from the camera-traps module.
    Access: any user with camera-trap export granted for at least one
    institution; admin — no restrictions.
    """
    g.lang_code = lang_code
    try:
        is_admin = current_user.has_role('admin')
        name_col = Institution.name_en if lang_code == 'en' else Institution.name_uk
        if is_admin:
            user_institutions = Institution.query.order_by(name_col).all()
        else:
            sort_key = (lambda i: i.name_en or i.name_uk) if lang_code == 'en' else (lambda i: i.name_uk)
            user_institutions = sorted(ct_access.export_institutions(current_user), key=sort_key)
        sign_url = None
        if not is_admin and not user_institutions \
                and 'agreements.sign' in current_app.view_functions:
            sign_url = url_for('agreements.sign', lang_code=lang_code)  # host biomon only
        return render_template('ct_data_export.html',
                               user_institutions=user_institutions,
                               is_admin=is_admin,
                               sign_url=sign_url)
    except Exception as e:
        current_app.logger.error(f"Error loading CT Data export page: {e}", exc_info=True)
        flash('Помилка завантаження сторінки експорту.', 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=lang_code))

@camera_traps_bp.route('/api/get-taxonomic-filters')
@login_required
def api_get_ct_taxonomic_filters(lang_code):
    """API for fetching dynamic taxonomic filters for camera traps."""
    session = None
    try:
        session = get_ct_session()
        conn = session.connection()

        p = {
            'class': request.args.get('class'),
            'order': request.args.get('order'),
            'family': request.args.get('family'),
            'genus': request.args.get('genus'),
        }

        filter_type = request.args.get('filter_type', 'species_only')
        
        def fetch_distinct(column, filter_by):
            conditions = [f"s.{column} IS NOT NULL"]
            if filter_type == 'species_only':
                conditions.append("s.id > 0")
            params = {}
            for key, value in filter_by.items():
                if value:
                    # Map request parameter names to model column names
                    db_column = 'class' if key == 'class' else 'order_rank' if key == 'order' else key
                    conditions.append(f"s.{db_column} = :{key}")
                    params[key] = value
            
            where_clause = "WHERE " + " AND ".join(conditions)
            # Quote the "class" column name to avoid an SQL keyword conflict
            query_column = '"class"' if column == 'class' else column
            query = text(f"SELECT DISTINCT s.{query_column} FROM species s {where_clause} ORDER BY s.{query_column}")
            return [row[0] for row in conn.execute(query, params).fetchall()]

        def fetch_distinct_species(conn, lang_code, filters):
            conditions = []
            if filter_type == 'species_only':
                conditions.append("s.id > 0")
            params = {}
            for key, value in filters.items():
                if value:
                    db_column = '"class"' if key == 'class' else 'order_rank' if key == 'order' else key
                    conditions.append(f"s.{db_column} = :{key}")
                    params[key] = value

            where_clause = "WHERE " + " AND ".join(conditions) if conditions else ""
            query = text(f"""
                SELECT s.id, s.scientific_name, s.common_name_ua, s.common_name_en
                FROM species s {where_clause} ORDER BY s.scientific_name
            """)
            result = conn.execute(query, params).fetchall()
            
            species_list = []
            for row in result:
                display_name = row.scientific_name
                if lang_code == 'uk' and row.common_name_ua:
                    display_name = f"{row.common_name_ua} ({row.scientific_name})"
                elif lang_code == 'en' and row.common_name_en:
                    display_name = f"{row.common_name_en} ({row.scientific_name})"
                species_list.append({'id': row.id, 'text': display_name})
            return species_list

        response_data = {
            'classes': fetch_distinct('class', {}),
            'orders': fetch_distinct('order_rank', {'class': p['class']}),
            'families': fetch_distinct('family', {'class': p['class'], 'order': p['order']}),
            'genera': fetch_distinct('genus', {'class': p['class'], 'order': p['order'], 'family': p['family']}),
        }
        
        species_filters = {k: v for k, v in p.items() if v}
        response_data['species'] = fetch_distinct_species(conn, lang_code, species_filters)
        
        return jsonify(response_data)
    except Exception as e:
        current_app.logger.error(f"Error fetching CT taxonomic filters: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load filter data'}), 500
    finally:
        if session:
            session.close()

def _get_export_institution_ids():
    """
    Return the institution_ids for the current request, respecting access rights.
    - admin: may select any; if not provided — None (no restriction).
    - others: intersection of requested and those with camera-trap export
      granted; if not provided — all of those.
    """
    is_admin = current_user.has_role('admin')
    allowed_ids = None if is_admin else set(ct_access.export_institution_ids(current_user))

    raw = request.args.get('institution_ids', '')
    if raw:
        requested = [int(x) for x in raw.split(',') if x.strip().isdigit()]
        if is_admin:
            return requested if requested else None
        # Filter to those that are in the export-allowed set
        valid = [i for i in requested if i in allowed_ids]
        return valid if valid else list(allowed_ids)
    else:
        # Nothing passed — admin: no restriction; others: all export-allowed
        return None if is_admin else list(allowed_ids)


def _export_forbidden():
    """True for a non-admin with camera-trap export in no institution at all.

    Such a request must get nothing. Before 2026-12-14 the empty institution
    list reached the SQL builder as "no filter" and exported every
    institution's records (seen when the host withholds rights until an
    agreement is signed, but true for any analyst without export flags).
    """
    if current_user.has_role('admin'):
        return False
    return not ct_access.export_institution_ids(current_user)


def _no_export_message():
    return _('Немає установ, з яких вам дозволено експортувати дані фотопасток.')


@camera_traps_bp.route('/api/data-preview')
@login_required
@role_required('analyst')
def api_ct_data_preview(lang_code):
    """API for previewing camera-trap occurrence data."""
    if _export_forbidden():
        return jsonify({'error': _no_export_message()}), 403
    try:
        filters = {
            'species_ids': [int(sid) for sid in request.args.get('species_ids', '').split(',') if sid],
            'genus': request.args.get('genus'),
            'family': request.args.get('family'),
            'order': request.args.get('order'),
            'class': request.args.get('class'),
            'start_date': request.args.get('start_date'),
            'end_date': request.args.get('end_date'),
            'aggregation': request.args.get('aggregation', 'none'),
            'aggregation_minutes': request.args.get('aggregation_minutes', 5),
            'institution_code': request.args.get('institution_code', 'RSNR'),
            'filter_type': request.args.get('filter_type', 'species_only'),
            'export_mode': request.args.get('export_mode', 'consensus'),
            'institution_ids': _get_export_institution_ids(),
            'qc_exclude': [f for f in request.args.get('qc_exclude', '').split(',') if f],
        }

        result = get_ct_occurrence_data(filters, limit=20)

        return jsonify({
            'preview_data': result['data'],
            'total_count': result['total_count']
        })
    except Exception as e:
        current_app.logger.error(f"Error previewing CT data: {e}", exc_info=True)
        return jsonify({'error': 'Помилка на сервері при підготовці даних.'}), 500

@camera_traps_bp.route('/api/data-download')
@login_required
@role_required('analyst')
def api_ct_data_download(lang_code):
    """Download camera-trap occurrence data as a CSV file."""
    if _export_forbidden():
        return _no_export_message(), 403
    try:
        filters = {
            'species_ids': [int(sid) for sid in request.args.get('species_ids', '').split(',') if sid],
            'genus': request.args.get('genus'),
            'family': request.args.get('family'),
            'order': request.args.get('order'),
            'class': request.args.get('class'),
            'start_date': request.args.get('start_date'),
            'end_date': request.args.get('end_date'),
            'aggregation': request.args.get('aggregation', 'none'),
            'aggregation_minutes': request.args.get('aggregation_minutes', 5),
            'institution_code': request.args.get('institution_code', 'WNBO-CT'),
            'filter_type': request.args.get('filter_type', 'species_only'),
            'export_mode': request.args.get('export_mode', 'consensus'),
            'institution_ids': _get_export_institution_ids(),
            'qc_exclude': [f for f in request.args.get('qc_exclude', '').split(',') if f],
        }
        
        result = get_ct_occurrence_data(filters, limit=None)
        data = result['data']

        if not data:
            # Return a response that JavaScript can handle.
            return "Дані за вибраними критеріями не знайдено.", 404

        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=data[0].keys())
        writer.writeheader()
        writer.writerows(data)
        output.seek(0)
        
        return Response(
            output, 
            mimetype="text/csv", 
            headers={"Content-Disposition": "attachment;filename=ct_occurrence_data.csv"}
        )
    except Exception as e:
        current_app.logger.error(f"Error downloading CT data: {e}", exc_info=True)
        return "Помилка на сервері при генерації файлу.", 500
    
@camera_traps_bp.route('/api/data-download-camtrap-dp')
@login_required
@role_required('analyst')
def api_ct_data_download_camtrap_dp(lang_code):
    """Download the same records as a Camtrap DP package (zip), camtrap_dp.py.

    Same filters and access rules as the Darwin Core CSV; aggregation is
    ignored (Camtrap DP events are series). Metadata fields come from the
    form (dp_*).
    """
    import tempfile
    from flask import send_file
    from .camtrap_dp import NoData, fetch_and_build
    args = request.args
    if _export_forbidden():
        return _no_export_message(), 403
    if not args.get('start_date') or not args.get('end_date'):
        return _('Вкажіть дати початку й завершення.'), 400
    try:
        institution_ids = _get_export_institution_ids()
        filters = {
            'species_ids': [int(sid) for sid in args.get('species_ids', '').split(',') if sid.strip().isdigit()],
            'genus': args.get('genus'),
            'family': args.get('family'),
            'order': args.get('order'),
            'class': args.get('class'),
            'start_date': args.get('start_date'),
            'end_date': args.get('end_date'),
            'aggregation': 'none',
            'institution_code': args.get('institution_code', 'WNBO-CT'),
            'filter_type': args.get('filter_type', 'species_only'),
            'export_mode': args.get('export_mode', 'consensus'),
            'institution_ids': institution_ids,
            'qc_exclude': [f for f in args.get('qc_exclude', '').split(',') if f],
        }
        institutions = []
        if institution_ids:
            for inst in Institution.query.filter(Institution.id.in_(institution_ids)).order_by(Institution.id):
                institutions.append({'name': inst.name_en or inst.name_uk, 'code': inst.code})
        meta = {
            'title': args.get('dp_title', ''),
            'project_title': args.get('dp_project_title', ''),
            'description': args.get('dp_description', ''),
            'sampling_design': args.get('dp_sampling_design', 'auto'),
            'data_license': args.get('dp_data_license', 'CC-BY-4.0'),
            'media_license': args.get('dp_media_license', 'CC-BY-NC-4.0'),
            'institutions': institutions,
            'contact_name': current_user.full_name,
            'contact_email': current_user.email or '',
            'site_url': request.url_root.rstrip('/'),
        }
        placeholder = 987654321
        url_tpl = url_for('camera_traps.serve_photo_file', lang_code=lang_code,
                          photo_id=placeholder, kind='raw', _external=True)

        out = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
        try:
            counts = fetch_and_build(
                out, filters, meta, lambda pid: url_tpl.replace(str(placeholder), str(pid)))
        except NoData:
            out.close()
            return _("Дані за вибраними критеріями не знайдено."), 404
        current_app.logger.info(f"Camtrap DP export by user {current_user.id}: {counts}")
        out.seek(0)
        codes = '-'.join(i['code'] for i in institutions if i.get('code')) or 'all'
        name = f"camtrap-dp_{codes}_{filters['start_date']}_{filters['end_date']}.zip"
        return send_file(out, mimetype='application/zip', as_attachment=True, download_name=name)
    except Exception as e:
        current_app.logger.error(f"Error building Camtrap DP package: {e}", exc_info=True)
        return _("Помилка на сервері при генерації файлу."), 500


def _count_identified_series_today(ct_session, user_id, time_zone):
    """Count the user's series since local midnight, with UTC as the fallback."""
    zone = timezone.utc
    if isinstance(time_zone, str) and time_zone:
        try:
            zone = ZoneInfo(time_zone)
        except (ValueError, ZoneInfoNotFoundError):
            pass
    today = datetime.now(zone).date()
    midnight = datetime.combine(today, datetime.min.time(), tzinfo=zone)
    since = midnight.astimezone(timezone.utc).replace(tzinfo=None)
    return ct_session.query(func.count(distinct(Photo.observation_id)))\
        .select_from(Identification)\
        .join(Photo, Photo.id == Identification.photo_id)\
        .filter(Identification.user_id == user_id, Identification.created_at >= since)\
        .scalar()


@camera_traps_bp.route('/api/identification-stats')
@login_required
@role_required('ct_verifier')
def api_get_identification_stats(lang_code):
    """Return the current user's remaining queue and personal activity."""
    ct_session = get_ct_session()
    try:
        identified_today = _count_identified_series_today(
            ct_session, current_user.id, request.args.get('time_zone'))
        if request.args.get('activity_only') == '1':
            return jsonify({'identified_today': identified_today})

        scope_institution_id = request.args.get('scope_institution_id', type=int)
        scope_ecoregion = request.args.get('scope_ecoregion', '')
        ai_filter = request.args.get('ai_species_id') or None

        # IDs of photos already identified by this user.
        user_identified_photos = ct_session.query(Identification.photo_id)\
                                             .filter_by(user_id=current_user.id)

        user_inst_ids = ct_access.allowed_institution_ids(current_user)
        is_admin = current_user.has_role('admin')

        if not is_admin:
            if user_inst_ids:
                allowed_location_ids = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id.in_(user_inst_ids)
                )
                location_filter = or_(
                    Location.visibility_level == 0,
                    Location.id.in_(allowed_location_ids)
                )
            else:
                location_filter = (Location.visibility_level == 0)

        # Additional scope filter (selected institution or ecoregion)
        scope_location_subq = None
        if scope_institution_id:
            if is_admin or scope_institution_id in user_inst_ids:
                scope_location_subq = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id == scope_institution_id
                )
        elif scope_ecoregion:
            eco_inst_ids = [i.id for i in Institution.query.filter_by(ecoregion_uk=scope_ecoregion).all()]
            if not is_admin:
                eco_inst_ids = [i for i in eco_inst_ids if i in user_inst_ids]
            if eco_inst_ids:
                scope_location_subq = select(location_institutions.c.location_id).where(
                    location_institutions.c.institution_id.in_(eco_inst_ids)
                )

        # AI filter: count only series where the winning model (highest accuracy_rank)
        # identified the selected species. Silently ignored if AI is not yet active.
        ai_observation_subq = None
        if ai_filter is not None:
            from .ai_runner import (ai_filter_predicate, is_ai_available,
                                    observations_subq_for_ai_filter)
            if is_ai_available():
                ai_observation_subq = observations_subq_for_ai_filter(ai_filter)

        # Count observations in 'pending' status that do NOT contain
        # any photo already identified by this user.
        query = ct_session.query(Observation.id)\
                                    .filter(
                                        Observation.status == 'pending',
                                        ~Observation.photos.any(Photo.id.in_(user_identified_photos))
                                    )

        if not is_admin:
            query = query.join(Location, Observation.location_id == Location.id)\
                .filter(location_filter)

        if scope_location_subq is not None:
            query = query.filter(Observation.location_id.in_(scope_location_subq))

        if ai_observation_subq is not None:
            query = query.filter(ai_filter_predicate(Observation.id, ai_observation_subq))

        # PERF: both numbers come from ONE pass. Running query.count() and then
        # the same query again with an extra EXISTS meant scanning the whole
        # pending set twice (measured 174 ms + 396 ms on prod, unscoped); the
        # aggregate below computes the subset with a FILTER clause instead.
        #
        # `already_identified_count` is the subset of the remaining series that
        # ALREADY carry someone else's identification (≥1 identification exists).
        # Because `query` excludes any series this user has touched, every
        # identification here is from another user — so these are series the
        # current user could still add their vote to.
        has_other_ident = Observation.photos.any(Photo.identifications.any())
        counts = query.with_entities(
            func.count(Observation.id),
            func.count(Observation.id).filter(has_other_ident),
        ).one()
        remaining_count = counts[0] or 0
        already_identified_count = counts[1] or 0

        return jsonify({
            'remaining_count': remaining_count,
            'already_identified_count': already_identified_count,
            'identified_today': identified_today,
        })

    except Exception as e:
        current_app.logger.error(f"Error getting identification stats for user {current_user.id}: {e}")
        return jsonify({'error': 'Failed to load statistics'}), 500
    finally:
        close_ct_session()

# ── SERVICE LOG PAGE ─────────────────────────────────────────────────────────

@camera_traps_bp.route('/service-log')
@login_required
@role_required('manager')
def service_log(lang_code):
    """Redirect to the combined location-management page."""
    return redirect(url_for('camera_traps.manage_locations', lang_code=lang_code))


@camera_traps_bp.route('/service-plan')
@login_required
@role_required('manager')
def service_plan(lang_code):
    """Field map and visit list for the current manager's institutions."""
    today = date.today()
    managed_ids = None if ct_access.is_admin(current_user) else ct_access.manage_institution_ids(current_user)
    try:
        items = load_ct_service_plan(get_ct_session(), lang_code, today, managed_ids=managed_ids)
    finally:
        close_ct_session()
    used_ids = {inst_id for item in items for inst_id in item['inst_ids']}
    institutions = Institution.query.filter(Institution.id.in_(used_ids)).order_by(Institution.name_uk).all()
    inst_list = [{'id': inst.id, 'name': (inst.name_en if lang_code == 'en' else None) or inst.name_uk}
                 for inst in institutions]
    return render_template('ct_service_plan.html', items=items, institutions=inst_list,
                           today=today.isoformat())


@camera_traps_bp.route('/api/locations-with-status')
@login_required
@role_required('manager')
def api_get_locations_with_status(lang_code):
    """
    Return a list of locations with their predicted service status.
    Accounts for inactive cameras and picks the worst-case forecast.
    Filtered by the current user's institutions (admin sees all).
    """
    ct_session = get_ct_session()
    try:
        is_admin = current_user.has_role('admin')
        user_inst_ids = ct_access.manage_institution_ids(current_user)

        if is_admin:
            locations = ct_session.query(Location).all()
        elif user_inst_ids:
            locations = (
                ct_session.query(Location)
                .join(location_institutions, Location.id == location_institutions.c.location_id)
                .filter(location_institutions.c.institution_id.in_(user_inst_ids))
                .distinct().all()
            )
        else:
            return jsonify([])
        response_data = []
        
        for loc in locations:
            last_visit = ct_session.query(ServiceVisit)\
                .filter(ServiceVisit.location_id == loc.id)\
                .order_by(ServiceVisit.visit_datetime.desc())\
                .first()

            status = 'unknown'
            days_since_visit = None
            predicted_photos = None
            status_reason = _("Немає даних про обслуговування")

            if last_visit:
                # Check 1: is the camera still active?
                if last_visit.visit_purpose_id in INACTIVE_PURPOSE_IDS:
                    status = 'inactive'
                    status_reason = last_visit.visit_purpose.get_name(g.lang_code)
                    days_since_visit = (datetime.now().date() - last_visit.visit_datetime.date()).days
                
                else:
                    rate = loc.stats.avg_photos_per_day if loc.stats else None
                    forecast = forecast_service(last_visit.visit_datetime.date(), date.today(),
                                                rate if rate and rate > 0 else None)
                    days_since_visit = forecast['days_since_visit']
                    predicted_photos = forecast['predicted_photos']
                    status = forecast['status']
                    if forecast['status_by_photos']:
                        status_reason = _("Прогноз за кількістю фото")
                    else:
                        status_reason = _("Прогноз за часом")

            response_data.append({
                'id': loc.id,
                'name': loc.name,
                'latitude': float(loc.latitude),
                'longitude': float(loc.longitude),
                'status': status,
                'last_visit_date': last_visit.visit_datetime.strftime('%d.%m.%Y') if last_visit else '---',
                'days_since_visit': days_since_visit,
                'predicted_photos': predicted_photos,
                'status_reason': status_reason
            })
            
        return jsonify(response_data)

    except Exception as e:
        current_app.logger.error(f"Error fetching locations with status: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load location status data'}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/location/<int:location_id>/service-history')
@login_required
@role_required('manager')
def api_get_service_history(lang_code, location_id):
    """Return the service-visit history for a specific location."""
    ct_session = get_ct_session()
    try:
        # Access check: admin sees all; manager sees only their own institutions.
        is_admin = current_user.has_role('admin')
        if not is_admin:
            user_inst_ids = ct_access.manage_institution_ids(current_user)
            if not user_inst_ids:
                return jsonify({'error': _('Немає доступу.')}), 403
            access = ct_session.execute(
                select(location_institutions.c.location_id).where(
                    (location_institutions.c.location_id == location_id) &
                    (location_institutions.c.institution_id.in_(user_inst_ids))
                ).limit(1)
            ).fetchone()
            if not access:
                return jsonify({'error': _('Немає доступу до цієї локації.')}), 403

        visits = ct_session.query(ServiceVisit)\
            .filter(ServiceVisit.location_id == location_id)\
            .order_by(ServiceVisit.visit_datetime.desc())\
            .limit(20).all()

        # The page is managers-only and this route checked the location, so
        # whoever sees the history may see the deployment photos too.
        photo_map = (deployment_photos.photos_by_visit(ct_session, [v.id for v in visits])
                     if deployment_photos.table_exists(ct_session) else {})

        history_data = []
        for v in visits:
            # Resolve the username from the main database.
            user = User.query.get(v.user_id)
            username = user.username if user else f"User ID: {v.user_id}"
            
            history_data.append({
                'id': v.id,
                'visit_datetime': v.visit_datetime.strftime('%d.%m.%Y %H:%M'),
                'visit_datetime_raw': v.visit_datetime.strftime('%Y-%m-%dT%H:%M'),
                'purpose': v.visit_purpose.get_name(g.lang_code),
                'visit_purpose_id': v.visit_purpose_id,
                'user': username,
                'is_operational': v.is_camera_operational,
                'battery_info': v.battery_type.get_name(g.lang_code) if v.battery_type else _('Не замінювались'),
                'battery_type_id': v.battery_type_id,
                'sd_card_changed': v.sd_card_changed,
                'photos_on_card': v.photos_on_card,
                'comments': v.comments,
                'is_own': v.user_id == current_user.id,
                'can_edit': is_admin or v.user_id == current_user.id,
                'photos': [deployment_photos.photo_json(p, g.lang_code) for p in photo_map.get(v.id, [])],
            })
        
        return jsonify(history_data)
        
    except Exception as e:
        current_app.logger.error(f"Error fetching service history for location {location_id}: {e}", exc_info=True)
        return jsonify({'error': 'Failed to load history'}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/service-log/create', methods=['POST'])
@login_required
@role_required('manager')
def api_create_service_visit(lang_code):
    """Create a new service-visit record."""
    ct_session = get_ct_session()
    try:
        data = request.json

        # Validate and extract request data.
        location_id = data.get('location_id')
        visit_purpose_id = data.get('visit_purpose_id')
        visit_datetime_str = data.get('visit_datetime')

        if not all([location_id, visit_purpose_id, visit_datetime_str]):
            return jsonify({'success': False, 'error': _('Не всі обов\'язкові поля заповнені.')}), 400

        # Location-by-institution access check.
        if not current_user.has_role('admin'):
            user_inst_ids = ct_access.manage_institution_ids(current_user)
            if not user_inst_ids:
                return jsonify({'success': False, 'error': _('Немає доступу.')}), 403
            access = ct_session.execute(
                select(location_institutions.c.location_id).where(
                    (location_institutions.c.location_id == int(location_id)) &
                    (location_institutions.c.institution_id.in_(user_inst_ids))
                ).limit(1)
            ).fetchone()
            if not access:
                return jsonify({'success': False, 'error': _('Немає доступу до цієї локації.')}), 403

        # Type conversion.
        visit_datetime = datetime.fromisoformat(visit_datetime_str)
        
        # Optional fields.
        battery_type_id = data.get('battery_type_id')
        battery_type_id = int(battery_type_id) if battery_type_id else None
        
        photos_on_card = data.get('photos_on_card')
        photos_on_card = int(photos_on_card) if photos_on_card else None

        # Convert 'true'/'false'/''/None strings to Python booleans.
        is_operational_str = data.get('is_camera_operational')
        if is_operational_str == 'true':
            is_camera_operational = True
        elif is_operational_str == 'false':
            is_camera_operational = False
        else:
            is_camera_operational = None

        # Create the record and persist it.
        new_visit = ServiceVisit(
            location_id=int(location_id),
            user_id=current_user.id,
            visit_datetime=visit_datetime,
            visit_purpose_id=int(visit_purpose_id),
            battery_type_id=battery_type_id,
            is_camera_operational=is_camera_operational,
            sd_card_changed=bool(data.get('sd_card_changed', False)),
            photos_on_card=photos_on_card,
            comments=data.get('comments', '').strip() or None
        )
        
        ct_session.add(new_visit)
        ct_session.commit()
        
        current_app.logger.info(f"User {current_user.username} created new service visit for location {location_id}")
        
        return jsonify({
            'success': True, 
            'message': _('Запис успішно додано до журналу!'),
            'visit_id': new_visit.id,
        }), 201

    except (ValueError, TypeError) as e:
        ct_session.rollback()
        current_app.logger.warning(f"Invalid data for service visit creation: {e}")
        return jsonify({'success': False, 'error': _('Передано некоректні дані.')}), 400
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error creating service visit: {e}", exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка сервера при збереженні запису.')}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/service-visit/<int:visit_id>/delete', methods=['POST'],
                       endpoint='api_delete_service_visit', defaults={'delete': True})
@camera_traps_bp.route('/api/service-visit/<int:visit_id>/update', methods=['POST'])
@login_required
@role_required('manager')
def api_update_service_visit(lang_code, visit_id, delete=False):
    """Edit or delete an existing service-visit record."""
    ct_session = get_ct_session()
    try:
        visit = ct_session.query(ServiceVisit).get(visit_id)
        if not visit:
            return jsonify({'success': False, 'error': _('Запис не знайдено.')}), 404

        is_admin = current_user.has_role('admin')

        if not is_admin:
            # Ownership check.
            if visit.user_id != current_user.id:
                return jsonify({'success': False, 'error': _('Недостатньо прав для редагування цього запису.')}), 403
            # Check access to the location by institution
            user_inst_ids = ct_access.manage_institution_ids(current_user)
            if not user_inst_ids:
                return jsonify({'success': False, 'error': _('Немає доступу.')}), 403
            access = ct_session.execute(
                select(location_institutions.c.location_id).where(
                    (location_institutions.c.location_id == visit.location_id) &
                    (location_institutions.c.institution_id.in_(user_inst_ids))
                ).limit(1)
            ).fetchone()
            if not access:
                return jsonify({'success': False, 'error': _('Немає доступу до цієї локації.')}), 403

        if delete:
            loc_id = visit.location_id
            ct_session.delete(visit)
            ct_session.commit()
            # Photo rows went with the visit (ON DELETE CASCADE); the files follow.
            deployment_photos.remove_files(deployment_photos.photos_root(), loc_id, visit_id)
            current_app.logger.info("User %s deleted CT service visit %s", current_user.username, visit_id)
            return jsonify({'success': True})

        data = request.json
        visit_datetime_str = data.get('visit_datetime')
        visit_purpose_id = data.get('visit_purpose_id')

        if not all([visit_datetime_str, visit_purpose_id]):
            return jsonify({'success': False, 'error': _("Не всі обов'язкові поля заповнені.")}), 400

        visit.visit_datetime = datetime.fromisoformat(visit_datetime_str)
        visit.visit_purpose_id = int(visit_purpose_id)

        battery_type_id = data.get('battery_type_id')
        visit.battery_type_id = int(battery_type_id) if battery_type_id else None

        is_operational_str = data.get('is_camera_operational')
        if is_operational_str == 'true':
            visit.is_camera_operational = True
        elif is_operational_str == 'false':
            visit.is_camera_operational = False
        else:
            visit.is_camera_operational = None

        visit.sd_card_changed = bool(data.get('sd_card_changed', False))

        photos_on_card = data.get('photos_on_card')
        visit.photos_on_card = int(photos_on_card) if photos_on_card else None

        visit.comments = (data.get('comments') or '').strip() or None

        ct_session.commit()
        current_app.logger.info(f"User {current_user.username} updated CT service visit {visit_id}")
        return jsonify({'success': True, 'message': _('Запис оновлено успішно!')})

    except (ValueError, TypeError) as e:
        ct_session.rollback()
        return jsonify({'success': False, 'error': _('Некоректні дані.')}), 400
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error("Error changing CT service visit %s: %s", visit_id, e, exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка сервера.')}), 500
    finally:
        close_ct_session()

# ─── Deployment photos of a service visit ────────────────────────────────
# See deployment_photos.py. Adding and removing: the author of the visit or an
# admin (as editing the visit). Viewing: managers of the location and admins.

def _visit_photo_edit_error(ct_session, visit_id):
    """None if the current user may change photos of this visit, else a response."""
    visit = ct_session.get(ServiceVisit, visit_id)
    if not visit:
        return None, (jsonify({'success': False, 'error': _('Запис не знайдено.')}), 404)
    if not _user_can_manage_location(ct_session, visit.location_id):
        return None, (jsonify({'success': False, 'error': _('Немає доступу до цієї локації.')}), 403)
    if not current_user.has_role('admin') and visit.user_id != current_user.id:
        return None, (jsonify({'success': False,
                               'error': _('Недостатньо прав для редагування цього запису.')}), 403)
    return visit, None


def _photos_unavailable():
    return jsonify({'success': False, 'error': _('Фото візитів ще не ввімкнено на сервері.')}), 503


@camera_traps_bp.route('/api/service-visit/<int:visit_id>/photos', methods=['POST'])
@login_required
@role_required('manager')
def api_upload_visit_photo(lang_code, visit_id):
    """Attach one photo (multipart field ``photo``) to a service visit."""
    ct_session = get_ct_session()
    try:
        if not deployment_photos.table_exists(ct_session):
            return _photos_unavailable()
        visit, error = _visit_photo_edit_error(ct_session, visit_id)
        if error:
            return error
        upload = request.files.get('photo')
        if not upload:
            return jsonify({'success': False, 'error': _('Файл не передано.')}), 400
        data = upload.read(deployment_photos.MAX_UPLOAD_BYTES + 1)
        photo = deployment_photos.add_photo(
            ct_session, visit_id=visit_id, location_id=visit.location_id, user_id=current_user.id,
            data=data, original_name=upload.filename, root=deployment_photos.photos_root())
        ct_session.commit()
        current_app.logger.info("User %s added deployment photo %s to CT visit %s",
                                current_user.username, photo['id'], visit_id)
        row = deployment_photos.get_photo(ct_session, photo['id'])
        return jsonify({'success': True, 'photo': deployment_photos.photo_json(row, lang_code)}), 201
    except deployment_photos.PhotoError as e:
        ct_session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error("Error uploading photo for CT visit %s: %s", visit_id, e, exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка сервера.')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/api/service-visit-photo/<int:photo_id>/delete', methods=['POST'])
@login_required
@role_required('manager')
def api_delete_visit_photo(lang_code, photo_id):
    ct_session = get_ct_session()
    try:
        if not deployment_photos.table_exists(ct_session):
            return _photos_unavailable()
        row = deployment_photos.get_photo(ct_session, photo_id)
        if not row:
            return jsonify({'success': False, 'error': _('Фото не знайдено.')}), 404
        _visit, error = _visit_photo_edit_error(ct_session, row.visit_id)
        if error:
            return error
        deployment_photos.delete_photo_row(ct_session, photo_id)
        ct_session.commit()
        deployment_photos.remove_files(deployment_photos.photos_root(), row.location_id,
                                       row.visit_id, row.file_key)
        current_app.logger.info("User %s deleted CT deployment photo %s", current_user.username, photo_id)
        return jsonify({'success': True})
    except Exception as e:
        ct_session.rollback()
        current_app.logger.error("Error deleting CT visit photo %s: %s", photo_id, e, exc_info=True)
        return jsonify({'success': False, 'error': _('Помилка сервера.')}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/service-visit-photo/<int:photo_id>/<any(thumb, full):size>')
@login_required
def visit_photo_file(lang_code, photo_id, size):
    """Serve a deployment photo to a manager of its location (or an admin)."""
    from flask import send_file
    ct_session = get_ct_session()
    try:
        if not deployment_photos.table_exists(ct_session):
            abort(404)
        row = deployment_photos.get_photo(ct_session, photo_id)
        if not row or not _user_can_manage_location(ct_session, row.location_id):
            abort(404)
        path = deployment_photos.file_path(deployment_photos.photos_root(), row.location_id,
                                           row.visit_id, row.file_key, size)
    finally:
        close_ct_session()
    if not os.path.isfile(path):
        abort(404)
    response = send_file(path, mimetype='image/jpeg', max_age=7 * 24 * 3600)
    response.cache_control.private = True
    response.cache_control.public = False
    return response


@camera_traps_bp.route('/api/run-stats-calculation', methods=['POST'])
@login_required
@role_required('manager')  # managers and admins
def run_stats_calculation(lang_code):
    """Trigger a full statistics recalculation for all locations."""
    try:
        from .service_analytics import update_all_location_stats
        
        # Run with force=True since the user explicitly triggered this action.
        update_all_location_stats(force_run=True)
        
        return jsonify({'success': True, 'message': _('Перерахунок статистики успішно завершено! Карта буде оновлена.')})
        
    except Exception as e:
        current_app.logger.error(f"Manual stats calculation failed: {e}", exc_info=True)
        return jsonify({'success': False, 'error': _('Під час перерахунку сталася помилка.')}), 500
    
# Global cache for the species list used in filter dropdowns.
# Structure: {'data': [...], 'timestamp': datetime object}
_species_list_cache = {
    'data': None,
    'timestamp': None
}

# Cache for the observed date range (min/max series_start_time).
# The query is fast but runs on every page load, so cache for 24 h.
_heatmap_date_range_cache = {
    'data': None,   # (min_date_str, max_date_str) or None
    'timestamp': None
}


def get_cached_heatmap_date_range():
    """Return (min_date_str, max_date_str) of verified observations, cached 24 h."""
    global _heatmap_date_range_cache
    now = datetime.now()
    cached = _heatmap_date_range_cache

    if (cached['data'] is not None and
            cached['timestamp'] is not None and
            (now - cached['timestamp']).total_seconds() < 86400):
        return cached['data']

    ct_session = get_ct_session()
    try:
        min_d, max_d = fetch_date_range(ct_session)
        if min_d and max_d:
            result = (str(min_d), str(max_d))
        else:
            today = date.today()
            result = (
                (today.replace(year=today.year - 1)).strftime('%Y-%m-%d'),
                today.strftime('%Y-%m-%d'),
            )
        _heatmap_date_range_cache['data'] = result
        _heatmap_date_range_cache['timestamp'] = now
        return result
    finally:
        close_ct_session()

# Minimum number of verified registrations a species must have to appear in the
# daily-activity filter dropdown. Species below this threshold never yield a
# meaningful activity curve, so they are hidden from the list.
MIN_DETECTIONS_FOR_ACTIVITY = 30

def get_cached_species_for_filter():
    """Return the species list for filter dropdowns, cached for 7 days.

    Only species with at least MIN_DETECTIONS_FOR_ACTIVITY verified registrations
    are included, so the dropdown lists species the activity chart can plot.
    """
    global _species_list_cache
    now = datetime.now()
    CACHE_TTL_DAYS = 7

    # Check whether the cache exists and is still fresh.
    if (_species_list_cache['data'] is not None and 
        _species_list_cache['timestamp'] is not None and 
        (now - _species_list_cache['timestamp']).days < CACHE_TTL_DAYS):
        return _species_list_cache['data']

    # Cache is absent or stale — query the database.
    ct_session = get_ct_session()
    try:
        # Species ids with at least MIN_DETECTIONS_FOR_ACTIVITY verified
        # registrations. A registration is the consensus-winning species of a
        # completed/archived observation — the same definition used by
        # fetch_raw_daily_data, so the dropdown matches what the chart plots.
        count_sql = text("WITH " + consensus_ctes(
            "FROM identifications i JOIN photos p ON i.photo_id = p.id") + """
            SELECT rc.species_id
            FROM observations o
            JOIN RankedConsensus rc ON o.id = rc.observation_id AND rc.accepted
            WHERE o.status IN ('completed', 'archived')
              AND o.location_id IN (SELECT id FROM locations WHERE is_valid IS NOT FALSE)
            GROUP BY rc.species_id
            HAVING COUNT(*) >= :min_detections
        """)
        eligible_ids = {
            row[0] for row in ct_session.execute(
                count_sql, {'min_detections': MIN_DETECTIONS_FOR_ACTIVITY}
            ).fetchall()
        }

        # Select only species that actually occur (id > 0),
        # ordered by Ukrainian common name if available, otherwise by Latin name.
        species_query = ct_session.query(Species)\
            .filter(Species.id > 0)\
            .order_by(Species.common_name_ua, Species.scientific_name)\
            .all()

        species_list = []
        for s in species_query:
            # Skip species without enough verified registrations to plot a curve.
            if s.id not in eligible_ids:
                continue

            # Build the display name from available translations.
            name_ua = s.common_name_ua if s.common_name_ua else s.scientific_name
            name_en = s.common_name_en if s.common_name_en else s.scientific_name
            scientific = s.scientific_name
            
            # Store all name variants so the template can pick the right language.
            species_list.append({
                'id': s.id,
                'name_ua': f"{name_ua} ({scientific})",
                'name_en': f"{name_en} ({scientific})",
                'scientific': scientific
            })

        # Update the cache.
        _species_list_cache['data'] = species_list
        _species_list_cache['timestamp'] = now
        
        current_app.logger.info(f"Species list cache updated: {len(species_list)} species.")
        return species_list

    except Exception as e:
        current_app.logger.error(f"Error caching species list: {e}")
        return []
    finally:
        close_ct_session()

@camera_traps_bp.route('/analysis/species-detailed')
def species_detailed(lang_code):
    """Species detailed analysis page with available-species filtering."""
    ct_session = get_ct_session()
    try:
        # 1. Access rights.
        user_inst_ids = ct_access.allowed_institution_ids(current_user)
        is_admin = current_user.is_authenticated and current_user.has_role('admin')

        # Build the location filter (table alias 'locations').
        inst_condition, inst_params = get_institution_filter(user_inst_ids, is_admin, table_alias='locations')

        # 2. Fetch only species present at accessible locations,
        #    using a JOIN to filter by permitted locations.
        species_query = ct_session.query(Species)\
            .join(Identification, Species.id == Identification.species_id)\
            .join(Photo, Identification.photo_id == Photo.id)\
            .join(Observation, Photo.observation_id == Observation.id)\
            .join(Location, Observation.location_id == Location.id)\
            .filter(
                Species.id > 0,
                Observation.status.in_(['completed', 'archived']),
                Location.id.in_(valid_location_id_subquery()),
                text(inst_condition)  # institution filter
            ).params(**inst_params).distinct()

        species_objects = species_query.order_by(Species.common_name_ua, Species.scientific_name).all()

        species_list = []
        for s in species_objects:
            name_ua = s.common_name_ua if s.common_name_ua else s.scientific_name
            name_en = s.common_name_en if s.common_name_en else s.scientific_name
            species_list.append({
                'id': s.id,
                'name_ua': f"{name_ua} ({s.scientific_name})",
                'name_en': f"{name_en} ({s.scientific_name})"
            })
        
        # Default date range.
        today = date.today()
        default_start = (today - timedelta(days=365)).strftime('%Y-%m-%d')
        default_end = today.strftime('%Y-%m-%d')

        return render_template(
            'species_detailed.html',
            species_list=species_list,
            start_date=request.args.get('start_date', default_start),
            end_date=request.args.get('end_date', default_end)
        )
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/stats/distribution-map')
def api_distribution_map(lang_code):
    session = get_ct_session()
    conn = session.connection()
    try:
        species_id = request.args.get('species_id', type=int)
        start_date_str = request.args.get('start_date')
        end_date_str = request.args.get('end_date')

        if not all([species_id, start_date_str, end_date_str]):
            return jsonify({'error': 'Missing parameters'}), 400
            
        # Access control.
        user_inst_ids = ct_access.allowed_institution_ids(current_user)
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        
        # Important: use alias 'l' because it is referenced in the SQL below.
        inst_condition, inst_params = get_institution_filter(user_inst_ids, is_admin, table_alias='l')

        # QC exclusion (opt-in, authenticated users only). Correlates on alias 'o'.
        qc_exclude = (
            [f for f in request.args.get('qc_exclude', '').split(',') if f]
            if current_user.is_authenticated else []
        )
        qc_pred = _build_qc_exclusion_cond(qc_exclude, obs_alias='o')
        qc_clause = ('\n                AND ' + qc_pred) if qc_pred else ''

        params = {
            'species_id': species_id,
            'start_date': start_date_str,
            'end_date': end_date_str
        }
        params.update(inst_params)  # add institution parameters (:user_inst_ids)

        # Consensus CTE.
        consensus_cte = "WITH " + consensus_ctes(
            "FROM identifications i JOIN photos p ON i.photo_id = p.id") + "\n"

        # Main query with the institution filter applied. Every accepted species
        # of a series is a detection of that species.
        query_sql = f"""
            SELECT
                l.id, l.name, l.latitude, l.longitude,
                l.latitude_public, l.longitude_public,
                COUNT(o.id) as det_count
            FROM observations o
            JOIN RankedConsensus rc ON o.id = rc.observation_id AND rc.accepted
            JOIN locations l ON o.location_id = l.id
            WHERE
                rc.species_id = :species_id
                AND o.status IN ('completed', 'archived')
                AND DATE(o.series_start_time) BETWEEN :start_date AND :end_date
                AND l.{VALID_LOCATION_SQL}
                AND {coord_quality.precise_sql('l')}
                AND ({inst_condition}){qc_clause}
            GROUP BY l.id, l.name, l.latitude, l.longitude,
                     l.latitude_public, l.longitude_public
        """
        
        final_query = consensus_cte + query_sql
        detections_result = conn.execute(text(final_query), params).mappings().fetchall()

        if not detections_result:
            return jsonify({'summary': {'total_detections': 0, 'total_locations': 0, 'avg_rai': 0}, 'locations': []})

        # Build the result set.
        locations_map = {}
        target_location_ids = []
        total_detections = 0
        
        coords = CoordView(session, current_user)
        for row in detections_result:
            loc_id = row['id']
            count = row['det_count']
            lat, lon = coords.point(loc_id, row['latitude'], row['longitude'],
                                    row['latitude_public'], row['longitude_public'])
            locations_map[loc_id] = {
                'id': loc_id, 'name': row['name'], 
                'lat': lat, 'lon': lon,
                'detections': count, 'effort': 0, 'rai': 0.0
            }
            target_location_ids.append(loc_id)
            total_detections += count

        # Effort calculation (trap-days).
        # Fetch active dates only for locations where the species was detected.
        dates_query = session.query(
            Location.id,
            func.date(Photo.captured_at).label('cap_date')
        ).join(Observation, Location.id == Observation.location_id)\
         .join(Photo, Observation.id == Photo.observation_id)\
         .filter(
             Location.id.in_(target_location_ids),
             Photo.captured_at.between(
                 datetime.strptime(start_date_str, '%Y-%m-%d').date(), 
                 datetime.strptime(end_date_str, '%Y-%m-%d').date()
             )
         ).distinct().order_by(Location.id, 'cap_date').all()

        loc_dates = {}
        for row in dates_query:
            lid = row.id
            if lid not in loc_dates: loc_dates[lid] = []
            loc_dates[lid].append(row.cap_date)

        MAX_GAP_DAYS = 15
        
        for lid, dates in loc_dates.items():
            if not dates: continue
            
            effort_days = 0
            if len(dates) == 1:
                effort_days = 1
            else:
                calculated_days = 1
                prev_date = dates[0]
                for i in range(1, len(dates)):
                    curr_date = dates[i]
                    diff = (curr_date - prev_date).days
                    if diff <= MAX_GAP_DAYS:
                        calculated_days += diff
                    else:
                        calculated_days += 1
                    prev_date = curr_date
                effort_days = calculated_days

            if lid in locations_map:
                locations_map[lid]['effort'] = effort_days
                if effort_days > 0:
                    locations_map[lid]['rai'] = round(locations_map[lid]['detections'] / effort_days, 4)

        final_locations = list(locations_map.values())
        
        avg_rai = 0
        if final_locations:
            total_rai = sum(loc['rai'] for loc in final_locations)
            avg_rai = round(total_rai / len(final_locations), 4)

        response = {
            'summary': {
                'total_detections': total_detections,
                'total_locations': len(final_locations),
                'avg_rai': avg_rai
            },
            'locations': final_locations
        }
        
        return jsonify(response)

    except Exception as e:
        current_app.logger.error(f"Error in distribution map API: {e}", exc_info=True)
        return jsonify({'error': 'Server error calculating map data'}), 500
    finally:
        # Close the session since we opened a raw connection.
        close_ct_session()


@camera_traps_bp.route('/api/stats/daily-activity')
def api_daily_activity(lang_code):
    ct_session = get_ct_session()
    try:
        start_date_str = request.args.get('start_date')
        end_date_str = request.args.get('end_date')
        species_ids_str = request.args.get('species_ids', '')
        scope_type = request.args.get('scope_type', 'global')
        scope_id = request.args.get('scope_id', '')

        # Read the CI flag.
        compute_ci_param = request.args.get('compute_ci', 'false').lower() == 'true'

        # CI is available only for authenticated users.
        compute_ci = compute_ci_param and current_user.is_authenticated

        try:
            bw_adjust = float(request.args.get('bw_adjust', 0.25))
            if bw_adjust < 0: bw_adjust = 0  # minimum 0
            if bw_adjust > 1.0: bw_adjust = 1.0
        except ValueError:
            bw_adjust = 0.1

        if not all([start_date_str, end_date_str, species_ids_str]):
            return jsonify({'error': 'Missing parameters'}), 400

        species_ids = [int(x) for x in species_ids_str.split(',') if x.isdigit()]
        if not species_ids: return jsonify({'error': 'No valid species'}), 400

        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()

        # ── Scope filter (institution / ecoregion) ───────────────────────────────
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user)

        # Access control: non-admins may only query within their own institutions.
        if not is_admin:
            if scope_type == 'institution':
                if not scope_id or int(scope_id) not in user_inst_ids:
                    return jsonify({'error': 'Access denied'}), 403
            elif scope_type == 'ecoregion':
                user_ecoregions = {
                    inst.ecoregion_uk for inst in ct_access.allowed_institutions(current_user)
                    if inst.ecoregion_uk
                } if current_user.is_authenticated else set()
                if scope_id not in user_ecoregions:
                    return jsonify({'error': 'Access denied'}), 403

        # Resolve location_ids list; None means "all locations".
        location_ids = None
        if scope_type == 'institution' and scope_id:
            loc_subq = ct_session.query(location_institutions.c.location_id).filter(
                location_institutions.c.institution_id == int(scope_id)
            ).distinct().all()
            location_ids = [row[0] for row in loc_subq]
        elif scope_type == 'ecoregion' and scope_id:
            eco_inst_ids = [i.id for i in Institution.query.filter_by(ecoregion_uk=scope_id).all()]
            if eco_inst_ids:
                loc_subq = ct_session.query(location_institutions.c.location_id).filter(
                    location_institutions.c.institution_id.in_(eco_inst_ids)
                ).distinct().all()
                location_ids = [row[0] for row in loc_subq]
        elif scope_type == 'global' and not is_admin and user_inst_ids:
            # Non-admin in "global" mode: restrict to their accessible locations.
            loc_subq = ct_session.query(location_institutions.c.location_id).filter(
                location_institutions.c.institution_id.in_(user_inst_ids)
            ).distinct().all()
            location_ids = [row[0] for row in loc_subq]

        # Scope was specified but no locations matched — return empty response.
        if location_ids is not None and not location_ids:
            return jsonify({
                'total_effort': 0, 'species_data': {}, 'species_names': {},
                'ci_computed': compute_ci, 'overlap_matrix': None
            })

        # QC exclusion (opt-in, authenticated users only). Applied to detections
        # only; effort/trap-days are intentionally left unchanged this iteration.
        qc_exclude = (
            [f for f in request.args.get('qc_exclude', '').split(',') if f]
            if current_user.is_authenticated else []
        )

        total_effort = calculate_total_effort(ct_session, start_date, end_date, location_ids=location_ids)
        raw_data = fetch_raw_daily_data(ct_session, start_date_str, end_date_str, species_ids, location_ids=location_ids, qc_exclude=qc_exclude)

        results = {}
        species_info = {}
        overlap_matrix = None

        for sp_id in species_ids:
            sp_raw_data = raw_data.get(sp_id, {})
            total_points = sum(len(v) for v in sp_raw_data.values())

            # Allow curves with as few as 2 data points when CI is disabled (just shows peaks).
            min_points = 5 if compute_ci else 2
            if total_points < min_points: continue

            # Pass compute_ci and bw_adjust to the curve calculator.
            stats_rai = calculate_activity_curve(
                sp_raw_data, total_effort, mode='rai',
                n_boot=1000 if compute_ci else 0,
                compute_ci=compute_ci,
                bw_adjust=bw_adjust
            )

            stats_pct = calculate_activity_curve(
                sp_raw_data, total_effort, mode='percent',
                n_boot=1000 if compute_ci else 0,
                compute_ci=compute_ci,
                bw_adjust=bw_adjust
            )

            if stats_rai and stats_pct:
                results[sp_id] = {'rai': stats_rai, 'percent': stats_pct}

                # Species display name.
                species = ct_session.query(Species).get(sp_id)
                name = species.scientific_name
                if g.lang_code == 'uk' and species.common_name_ua:
                    name = species.common_name_ua
                elif g.lang_code == 'en' and species.common_name_en:
                    name = species.common_name_en
                species_info[sp_id] = name
        # Compute the overlap matrix only when data for 2 or more species is available.
        if len(results) >= 2:
            from .daily_analytics import calculate_overlap_matrix  # lazy import
            overlap_matrix = calculate_overlap_matrix(results)
        
        for sp_id in results:
            for mode in ['rai', 'percent']:
                if 'boot_matrix' in results[sp_id][mode]:
                    del results[sp_id][mode]['boot_matrix']

        return jsonify({
            'total_effort': total_effort,
            'species_data': results,
            'species_names': species_info,
            'ci_computed': compute_ci,
            'overlap_matrix': overlap_matrix
        })

    except Exception as e:
        current_app.logger.error(f"Error in daily activity API: {e}", exc_info=True)
        return jsonify({'error': 'Server error'}), 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/api/stats/daily-activity/download')
@login_required
def api_daily_activity_download(lang_code):
    """
    Generate a CSV export of the daily-activity data.
    Respects bw_adjust (0 = raw data) and compute_ci (False = fast, no confidence intervals).
    """
    ct_session = get_ct_session()
    try:
        start_date_str = request.args.get('start_date')
        end_date_str = request.args.get('end_date')
        species_ids_str = request.args.get('species_ids', '')
        scope_type = request.args.get('scope_type', 'global')
        scope_id = request.args.get('scope_id', '')

        # 1. Read smoothing parameters.
        try:
            bw_adjust = float(request.args.get('bw_adjust', 0.25))
            if bw_adjust < 0: bw_adjust = 0
            if bw_adjust > 1.0: bw_adjust = 1.0
        except ValueError:
            bw_adjust = 0.1

        # 2. Read the CI parameter.
        # Default False unless the client explicitly passed 'true'.
        compute_ci_param = request.args.get('compute_ci', 'false').lower() == 'true'
        compute_ci = compute_ci_param  # @login_required, so no further auth check needed

        if not all([start_date_str, end_date_str, species_ids_str]):
            return "Missing parameters", 400

        species_ids = [int(x) for x in species_ids_str.split(',') if x.isdigit()]
        start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()

        # ── Scope filter (same logic as api_daily_activity) ──────────────────────
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user)
        if not is_admin:
            if scope_type == 'institution':
                if not scope_id or int(scope_id) not in user_inst_ids:
                    return "Access denied", 403
            elif scope_type == 'ecoregion':
                user_ecoregions = {
                    inst.ecoregion_uk for inst in ct_access.allowed_institutions(current_user)
                    if inst.ecoregion_uk
                }
                if scope_id not in user_ecoregions:
                    return "Access denied", 403

        location_ids = None
        if scope_type == 'institution' and scope_id:
            location_ids = [r[0] for r in ct_session.query(location_institutions.c.location_id).filter(
                location_institutions.c.institution_id == int(scope_id)
            ).distinct().all()]
        elif scope_type == 'ecoregion' and scope_id:
            eco_inst_ids = [i.id for i in Institution.query.filter_by(ecoregion_uk=scope_id).all()]
            if eco_inst_ids:
                location_ids = [r[0] for r in ct_session.query(location_institutions.c.location_id).filter(
                    location_institutions.c.institution_id.in_(eco_inst_ids)
                ).distinct().all()]
        elif scope_type == 'global' and not is_admin:
            if user_inst_ids:
                location_ids = [r[0] for r in ct_session.query(location_institutions.c.location_id).filter(
                    location_institutions.c.institution_id.in_(user_inst_ids)
                ).distinct().all()]
            else:
                # SEC: previously an unrestricted aggregate over every location.
                # An account with no institutions (every self-registered one)
                # gets public locations only, like everywhere else.
                location_ids = [r[0] for r in ct_session.query(Location.id).filter(
                    Location.visibility_level == 0
                ).all()]

        if location_ids is not None and not location_ids:
            # Scope specified but empty — return an empty CSV.
            return Response("", mimetype="text/csv")

        # Fetch and process data.
        total_effort = calculate_total_effort(ct_session, start_date, end_date, location_ids=location_ids)
        raw_data = fetch_raw_daily_data(ct_session, start_date_str, end_date_str, species_ids, location_ids=location_ids)
        
        results = {}
        species_info = {}
        
        for sp_id in species_ids:
            sp_raw_data = raw_data.get(sp_id, {})
            # Allow a low point count for exports without CI.
            min_points = 5 if compute_ci else 1
            if sum(len(v) for v in sp_raw_data.values()) < min_points: 
                continue
            
            # Run the curve calculation.
            # When compute_ci=False, n_boot=0 and the bootstrap loop is skipped — fast path.
            stats_rai = calculate_activity_curve(
                sp_raw_data, total_effort, mode='rai', 
                n_boot=1000 if compute_ci else 0, 
                compute_ci=compute_ci, 
                bw_adjust=bw_adjust
            )
            
            if stats_rai:
                results[sp_id] = {'rai': stats_rai}
                
                species = ct_session.query(Species).get(sp_id)
                name = species.scientific_name
                if g.lang_code == 'uk' and species.common_name_ua:
                    name = species.common_name_ua
                elif g.lang_code == 'en' and species.common_name_en:
                    name = species.common_name_en
                species_info[sp_id] = name
        
        csv_content = generate_csv_export(results, species_info)
        
        filename_prefix = "daily_activity_raw" if bw_adjust == 0 else "daily_activity_kde"
        filename = f"{filename_prefix}_{start_date_str}_{end_date_str}.csv"

        return Response(
            csv_content,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment;filename={filename}"}
        )

    except Exception as e:
        current_app.logger.error(f"Error exporting CSV: {e}", exc_info=True)
        return "Export error", 500
    finally:
        close_ct_session()

@camera_traps_bp.route('/analysis/daily-activity')
def daily_activity_page(lang_code):
    """Daily-activity analysis page."""
    try:
        # Default dates: 1 January of the current year through today.
        today = date.today()
        default_start = (today - timedelta(days=365)).strftime('%Y-%m-%d')
        default_end = today.strftime('%Y-%m-%d')

        # Load the species list using the caching helper.
        species_list = get_cached_species_for_filter()

        # Build institutions and ecoregions for the scope filter (same logic as species_dashboard).
        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        if is_admin:
            institutions = Institution.query.order_by(Institution.name_uk).all()
        elif current_user.is_authenticated:
            institutions = sorted(ct_access.allowed_institutions(current_user),
                                  key=lambda i: i.name_uk or '')
        else:
            institutions = []

        lang = g.lang_code
        ecoregions = {}
        for inst in institutions:
            if inst.ecoregion_uk:
                display = inst.ecoregion_uk if lang != 'en' else (inst.ecoregion_en or inst.ecoregion_uk)
                ecoregions[inst.ecoregion_uk] = display

        return render_template(
            'daily_activity.html',
            species_list=species_list,
            default_start=default_start,
            default_end=default_end,
            institutions=institutions,
            ecoregions=ecoregions,
            is_admin=is_admin,
        )
    except Exception as e:
        current_app.logger.error(f"Error loading daily activity page: {e}", exc_info=True)
        flash(_("Помилка завантаження сторінки."), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))


@camera_traps_bp.route('/api/stats/activity-heatmap')
def api_activity_heatmap(lang_code):
    """JSON API: 24-hour × 12-month activity heatmap for one species."""
    ct_session = get_ct_session()
    try:
        species_id_str = request.args.get('species_id', '')
        scope_type = request.args.get('scope_type', 'global')
        scope_id = request.args.get('scope_id', '')
        start_date_str = request.args.get('start_date', '')
        end_date_str = request.args.get('end_date', '')

        start_date = None
        end_date = None
        if start_date_str:
            try:
                start_date = datetime.strptime(start_date_str, '%Y-%m-%d').date()
            except ValueError:
                pass
        if end_date_str:
            try:
                end_date = datetime.strptime(end_date_str, '%Y-%m-%d').date()
            except ValueError:
                pass

        if not species_id_str or not species_id_str.isdigit():
            return jsonify({'error': 'Missing or invalid species_id'}), 400

        species_id = int(species_id_str)

        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        user_inst_ids = ct_access.allowed_institution_ids(current_user)

        # Access control mirrors api_daily_activity.
        if not is_admin:
            if scope_type == 'institution':
                if not scope_id or int(scope_id) not in user_inst_ids:
                    return jsonify({'error': 'Access denied'}), 403
            elif scope_type == 'ecoregion':
                user_ecoregions = {
                    inst.ecoregion_uk for inst in ct_access.allowed_institutions(current_user)
                    if inst.ecoregion_uk
                } if current_user.is_authenticated else set()
                if scope_id not in user_ecoregions:
                    return jsonify({'error': 'Access denied'}), 403

        location_ids = None
        if scope_type == 'institution' and scope_id:
            loc_subq = ct_session.query(location_institutions.c.location_id).filter(
                location_institutions.c.institution_id == int(scope_id)
            ).distinct().all()
            location_ids = [row[0] for row in loc_subq]
        elif scope_type == 'ecoregion' and scope_id:
            eco_inst_ids = [i.id for i in Institution.query.filter_by(ecoregion_uk=scope_id).all()]
            if eco_inst_ids:
                loc_subq = ct_session.query(location_institutions.c.location_id).filter(
                    location_institutions.c.institution_id.in_(eco_inst_ids)
                ).distinct().all()
                location_ids = [row[0] for row in loc_subq]
        elif scope_type == 'global' and not is_admin and user_inst_ids:
            loc_subq = ct_session.query(location_institutions.c.location_id).filter(
                location_institutions.c.institution_id.in_(user_inst_ids)
            ).distinct().all()
            location_ids = [row[0] for row in loc_subq]

        if location_ids is not None and not location_ids:
            empty = [[0] * 12 for _ in range(24)]
            return jsonify({'matrix': empty, 'max_count': 0, 'total': 0, 'species_name': ''})

        species = ct_session.query(Species).get(species_id)
        if not species:
            return jsonify({'error': 'Species not found'}), 404

        if g.lang_code == 'uk' and species.common_name_ua:
            species_name = species.common_name_ua
        elif g.lang_code == 'en' and species.common_name_en:
            species_name = species.common_name_en
        else:
            species_name = species.scientific_name

        # QC exclusion (opt-in, authenticated users only).
        qc_exclude = (
            [f for f in request.args.get('qc_exclude', '').split(',') if f]
            if current_user.is_authenticated else []
        )

        result = fetch_heatmap_data(
            ct_session, species_id,
            location_ids=location_ids,
            start_date=start_date,
            end_date=end_date,
            qc_exclude=qc_exclude,
        )
        result['species_name'] = species_name

        return jsonify(result)

    except Exception as e:
        current_app.logger.error(f"Error in activity heatmap API: {e}", exc_info=True)
        return jsonify({'error': 'Server error'}), 500
    finally:
        close_ct_session()


@camera_traps_bp.route('/analysis/activity-heatmap')
def activity_heatmap_page(lang_code):
    """Activity heatmap page: 24-hour × 12-month grid per species."""
    try:
        species_list = get_cached_species_for_filter()
        default_start, default_end = get_cached_heatmap_date_range()

        is_admin = current_user.is_authenticated and current_user.has_role('admin')
        if is_admin:
            institutions = Institution.query.order_by(Institution.name_uk).all()
        elif current_user.is_authenticated:
            institutions = sorted(ct_access.allowed_institutions(current_user), key=lambda i: i.name_uk or '')
        else:
            institutions = []

        lang = g.lang_code
        ecoregions = {}
        for inst in institutions:
            if inst.ecoregion_uk:
                display = inst.ecoregion_uk if lang != 'en' else (inst.ecoregion_en or inst.ecoregion_uk)
                ecoregions[inst.ecoregion_uk] = display

        return render_template(
            'activity_heatmap.html',
            species_list=species_list,
            institutions=institutions,
            ecoregions=ecoregions,
            is_admin=is_admin,
            default_start=default_start,
            default_end=default_end,
        )
    except Exception as e:
        current_app.logger.error(f"Error loading activity heatmap page: {e}", exc_info=True)
        flash(_("Помилка завантаження сторінки."), 'danger')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
