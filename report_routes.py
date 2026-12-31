# SPDX-License-Identifier: AGPL-3.0-only
"""Routes of the downloadable camera-trap report (Beta).

The page picks an institution, a period (a year or any dates) and a territory
boundary (from the geodata database, a KML/KMZ upload or none), then builds a
DOCX in a background thread and offers it for download.

Access, the same rule as in the PAM report: ``REPORT_MIN_ROLE`` (analyst, so
managers and admins too; admin only until 2026-12-31). Below admin, the
institutions on offer are those the user has camera-trap access to
(``access.allowed_institution_ids``), checked again on the server when the job
starts. Camera coordinates are exact only for an admin and a manager of that
institution, shifted for the rest (``coord_privacy``).
"""
import os
from datetime import date, datetime

from flask import (abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   send_file, url_for)
from flask_login import current_user, login_required
from sqlalchemy import text

from app.models import Institution

from . import camera_traps_bp
from . import access as ct_access
from . import report_ct
from . import report_kit as rk
from . import report_todo
from . import coord_privacy
from .database import get_ct_engine
from .decorators import role_required
from .domain import _

REPORT_MIN_ROLE = 'analyst'
REPORT_ROLES = ('analyst', 'manager', 'admin')      # a host may have no role hierarchy
MIN_REPORT_YEAR = 2010


def _is_admin():
    return current_user.is_authenticated and current_user.has_role('admin')


def can_open_report(user):
    """Whether to show the hub card; the routes check for themselves."""
    if not getattr(user, 'is_authenticated', False) or not any(user.has_role(r) for r in REPORT_ROLES):
        return False
    return ct_access.is_admin(user) or ct_access.has_module_access(user)


def _guard(view):
    """login_required before role_required: the latter redirects anonymous users nowhere."""
    return login_required(role_required(REPORT_MIN_ROLE)(view))


def _report_institutions():
    """Institutions the user may build a report for, sorted by Ukrainian name."""
    if _is_admin():
        return Institution.query.order_by(Institution.name_uk).all()
    ids = set(ct_access.allowed_institution_ids(current_user) or ())
    if not ids:
        return []
    return Institution.query.filter(Institution.id.in_(ids)).order_by(Institution.name_uk).all()


def _institution_or_none(inst_id):
    for inst in _report_institutions():
        if inst.id == inst_id:
            return inst
    return None


def _inst_name(inst, lang):
    return (inst.name_en if lang == 'en' and inst.name_en else inst.name_uk) or inst.code


def _store():
    return rk.JobStore(os.path.join(current_app.instance_path, 'ct_reports'))


def _parse_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date() if value else None
    except ValueError:
        return None


@camera_traps_bp.route('/report')
def report_page(lang_code):
    return _guard(_render_report_page)(lang_code)


def _render_report_page(lang_code):
    institutions = _report_institutions()
    if not institutions:
        flash(_('Немає установ, для яких можна сформувати звіт.'), 'warning')
        return redirect(url_for('camera_traps.dashboard', lang_code=g.lang_code))
    return render_template(
        'ct_report.html',
        institutions=[{'id': i.id, 'name': _inst_name(i, g.lang_code)} for i in institutions],
        geodata=rk.geodata_available(current_app),
        docx_ok=rk.docx_available(),
        current_year=date.today().year,
        max_kml_mb=rk.MAX_KML_BYTES // (1024 * 1024),
    )


@camera_traps_bp.route('/api/report/options')
def api_report_options(lang_code):
    return _guard(_report_options)(lang_code)


def _report_options(lang_code):
    """Years with data and boundary choices for one institution."""
    inst = _institution_or_none(request.args.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': 'forbidden'}), 403
    with get_ct_engine().connect() as conn:
        years = [int(r[0]) for r in conn.execute(text("""
            SELECT DISTINCT EXTRACT(YEAR FROM o.series_start_time)::int AS y
            FROM observations o
            JOIN location_institutions li ON li.location_id = o.location_id
            WHERE li.institution_id = :inst AND o.series_start_time IS NOT NULL
            ORDER BY y DESC
        """), {'inst': inst.id}).fetchall() if r[0] and r[0] >= MIN_REPORT_YEAR]
    groups, suggested = [], None
    if rk.geodata_available(current_app):
        try:
            groups = rk.list_boundaries(current_app, g.lang_code)
            suggested = rk.suggest_boundary(groups, [inst.name_en, inst.name_uk, inst.code])
        except Exception as exc:
            current_app.logger.warning(f"Report boundaries unavailable: {exc}")
            groups = []
    return jsonify({'years': years, 'groups': groups, 'suggested': suggested,
                    'geodata': bool(groups)})


@camera_traps_bp.route('/api/report/compare-years')
def api_report_compare_years(lang_code):
    return _guard(_compare_years)(lang_code)


def _compare_years(lang_code):
    """Past years the chosen period can be compared with (empty: the switch is disabled)."""
    inst = _institution_or_none(request.args.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': 'forbidden'}), 403
    start, end = _period_from_form(request.args)
    if start is None:
        return jsonify({'years': []})
    with get_ct_engine().connect() as conn:
        return jsonify({'years': report_ct.comparison_years(conn, inst.id, start, end)})


@camera_traps_bp.route('/api/report/boundaries/search')
def api_report_boundary_search(lang_code):
    return _guard(_boundary_search)(lang_code)


def _boundary_search(lang_code):
    try:
        return jsonify({'items': rk.search_dzk(current_app, request.args.get('q', ''))})
    except Exception as exc:
        current_app.logger.warning(f"DZK search failed: {exc}")
        return jsonify({'items': []})


@camera_traps_bp.route('/api/report/boundaries/preview')
def api_report_boundary_preview(lang_code):
    return _guard(_boundary_preview)(lang_code)


def _boundary_preview(lang_code):
    """Simplified GeoJSON of a boundary ref, for the preview map."""
    try:
        geom, name = rk.load_boundary(current_app, request.args.get('ref', ''),
                                      simplify=rk.PREVIEW_TOLERANCE_DEG)
    except Exception as exc:
        current_app.logger.warning(f"Boundary preview failed: {exc}")
        geom, name = None, None
    if geom is None:
        return jsonify({'error': 'not found'}), 404
    return jsonify({'name': name, 'geometry': rk.geometry_to_geojson(geom)})


@camera_traps_bp.route('/api/report/kml-preview', methods=['POST'])
def api_report_kml_preview(lang_code):
    return _guard(_kml_preview)(lang_code)


def _kml_preview(lang_code):
    upload = request.files.get('kml')
    try:
        geom = rk.parse_kml(upload.read() if upload else b'')
    except rk.BoundaryFileError as exc:
        return jsonify({'error': _('Файл не містить придатного полігона (%(e)s).', e=str(exc))}), 400
    return jsonify({'geometry': rk.geometry_to_geojson(geom.simplify(rk.PREVIEW_TOLERANCE_DEG))})


@camera_traps_bp.route('/api/report/locations')
def api_report_locations(lang_code):
    return _guard(_report_locations)(lang_code)


def _report_locations(lang_code):
    """Valid locations of the institution, for the preview map."""
    inst = _institution_or_none(request.args.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': 'forbidden'}), 403
    with get_ct_engine().connect() as conn:
        rows = conn.execute(text("""
            SELECT l.name, l.latitude, l.longitude, l.latitude_public, l.longitude_public
            FROM locations l
            JOIN location_institutions li ON li.location_id = l.id
            WHERE li.institution_id = :inst AND l.is_valid IS NOT FALSE
        """), {'inst': inst.id}).fetchall()
    exact = ct_access.can_manage_institutions(current_user, [inst.id])
    out = []
    for r in rows:
        if r.latitude is None or r.longitude is None:
            continue
        lat, lon = coord_privacy.shown(exact, r.latitude, r.longitude, r.latitude_public, r.longitude_public)
        out.append({'name': r.name, 'lat': lat, 'lon': lon})
    return jsonify({'locations': out})


def _period_from_form(form):
    if form.get('period') == 'dates':
        start, end = _parse_date(form.get('start_date')), _parse_date(form.get('end_date'))
    else:
        try:
            year = int(form.get('year', ''))
        except ValueError:
            return None, None
        if year < MIN_REPORT_YEAR or year > date.today().year:
            return None, None
        start, end = date(year, 1, 1), date(year, 12, 31)
    if not start or not end or start > end or start.year < MIN_REPORT_YEAR:
        return None, None
    return start, end


@camera_traps_bp.route('/api/report/start', methods=['POST'])
def api_report_start(lang_code):
    return _guard(_report_start)(lang_code)


def _report_start(lang_code):
    if not rk.docx_available():
        return jsonify({'error': _('На цьому сервері не встановлено пакет python-docx, тому звіт сформувати не можна.')}), 503
    form = request.form
    inst = _institution_or_none(form.get('institution_id', type=int))
    if inst is None:
        return jsonify({'error': _('Немає доступу до цієї установи.')}), 403
    start, end = _period_from_form(form)
    if start is None:
        return jsonify({'error': _('Неправильний період.')}), 400

    boundary_mode = form.get('boundary_mode', 'none')
    boundary_geojson, boundary_ref, boundary_name = None, None, None
    if boundary_mode == 'kml':
        upload = request.files.get('kml')
        try:
            geom = rk.parse_kml(upload.read() if upload else b'')
        except rk.BoundaryFileError as exc:
            return jsonify({'error': _('Файл не містить придатного полігона (%(e)s).', e=str(exc))}), 400
        boundary_geojson = rk.geometry_to_geojson(geom)
        boundary_name = (upload.filename or 'KML').rsplit('.', 1)[0][:120]
    elif boundary_mode == 'layer':
        boundary_ref = form.get('boundary_ref', '')
        if rk._parse_ref(boundary_ref) is None or not rk.geodata_available(current_app):
            return jsonify({'error': _('Невідомі межі.')}), 400

    # A form without the field keeps the default, comparison on.
    compare = form.get('compare', '1') == '1'
    first_year = form.get('first_year', type=int)
    if first_year is not None and not MIN_REPORT_YEAR <= first_year <= start.year:
        return jsonify({'error': _('Неправильний перший рік порівняння.')}), 400

    lang = 'en' if g.lang_code == 'en' else 'uk'
    store = _store()
    job_id = store.create(current_user.id, meta={'institution_id': inst.id})
    inst_name = _inst_name(inst, lang)
    stem = (f"CT_report_{rk.safe_filename(inst.code or inst.name_en or str(inst.id))}_"
            f"{start.isoformat()}_{end.isoformat()}")
    store.update(job_id, filename=f'{stem}_single.docx')
    app = current_app._get_current_object()
    cfg = app.config.get('CAMERA_TRAP_CONFIG', {})
    max_gap = cfg.get('COVERAGE_MAX_GAP_DAYS', 15)
    from .routes import DOMESTIC_SPECIES_IDS
    user_agent = app.config.get('REPORT_TILE_USER_AGENT', 'biomon-report/1.0 (+https://biomon.app)')
    tile_dir = os.path.join(app.instance_path, 'report_tiles')

    inst_id = inst.id
    # Whoever does not manage the institution never gets exact camera positions (coord_privacy.py).
    exact = ct_access.can_manage_institutions(current_user, [inst_id])

    def build(progress):
        boundary, name = None, boundary_name
        if boundary_ref:
            boundary, name = rk.load_boundary(app, boundary_ref)
        elif boundary_geojson:
            boundary = rk.geometry_from_geojson(boundary_geojson)
        progress(5)
        with get_ct_engine().connect() as conn:
            report = report_ct.collect(conn, inst_id, start, end, max_gap_days=max_gap,
                                       exclude_species_ids=DOMESTIC_SPECIES_IDS, exact=exact)
            progress(15)
            comparison = None
            if compare:
                comparison = report_ct.collect_comparison(
                    conn, inst_id, start, end, report, first_year=first_year, max_gap_days=max_gap,
                    exclude_species_ids=DOMESTIC_SPECIES_IDS, exact=exact)
            progress(20)
            report_ct.collect_not_found(conn, report, comparison, DOMESTIC_SPECIES_IDS)
        if comparison:
            store.update(job_id, filename=f'{stem}_multiyear.docx')
        progress(25)
        tiles = rk.TileFetcher(tile_dir, user_agent,
                               enabled=app.config.get('REPORT_BASEMAP', True))
        report_ct.write_docx(report, store.output_path(job_id), lang=lang,
                             institution_name=inst_name, start=start, end=end,
                             boundary=boundary, boundary_name=name, tiles=tiles,
                             progress=progress, max_gap_days=max_gap,
                             comparison=comparison, compare_requested=compare)
        # The companion file must never cost the user the report itself.
        try:
            report_todo.write_docx(report, store.output_path(job_id, 'todo'), lang=lang, institution_name=inst_name,
                                   start=start, end=end, boundary=boundary, comparison=comparison)
            store.update(job_id, todo_filename=f"{stem.replace('CT_report_', 'CT_todo_', 1)}.docx")
        except Exception as exc:  # noqa: BLE001
            app.logger.error(f'Report job {job_id}: "to do" file failed: {exc}', exc_info=True)

    rk.run_job(app, store, job_id, build)
    return jsonify({'job_id': job_id}), 202


def _own_job(job_id):
    state = _store().read(job_id)
    if state is None or state.get('user_id') != current_user.id:
        return None
    return state


@camera_traps_bp.route('/api/report/status/<job_id>')
def api_report_status(lang_code, job_id):
    return _guard(_report_status)(lang_code, job_id)


def _report_status(lang_code, job_id):
    state = _own_job(job_id)
    if state is None:
        return jsonify({'error': 'not found'}), 404
    return jsonify({**{k: state.get(k) for k in ('status', 'progress', 'message')},
                    'todo': bool(state.get('todo_filename'))})


@camera_traps_bp.route('/api/report/download/<job_id>')
def api_report_download(lang_code, job_id):
    return _guard(_report_download)(lang_code, job_id)


def _report_download(lang_code, job_id):
    state = _own_job(job_id)
    store = _store()
    todo = request.args.get('file') == 'todo'
    path = store.output_path(job_id, 'todo' if todo else '') if state else None
    if state is None or state.get('status') != 'done' or not os.path.exists(path):
        abort(404)
    return send_file(path, as_attachment=True, download_name=state.get('todo_filename' if todo else 'filename') or 'report.docx',
                     mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
