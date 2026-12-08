# SPDX-License-Identifier: AGPL-3.0-only
"""
Species proposals: a verifier on /identify names a species missing from the
list; an admin approves, merges or rejects it (2026-12).

A proposal is never a species by itself. A vote naming it is stored as
"Other species" (-2) with identifications.proposal_id, so consensus, exports,
cleanup and every other reader of `species` see nothing new: "Other species"
never closes a series, so the series simply waits in the queue.

Resolution (admin, /<lang>/camera-traps/admin/species):
  approve  a new species is created from the proposal (species editor form,
           taxonomy filled from GBIF when a Latin name was given);
  merge    the proposal is an existing species the verifier did not find;
  reject   votes stay "Other species".
Approve and merge rewrite the proposal's votes to the real species and
recount consensus for the series still pending. Completed series are not
recounted (the rule for weighted consensus: closed series stay closed).

Cost on /identify: one query on a table of a few rows; submit queries
proposals only when an entry carries one.
"""
from datetime import datetime

import requests
from flask import current_app, flash, g, jsonify, redirect, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import distinct, func

from . import camera_traps_bp
from .database import close_ct_session, get_ct_session
from .decorators import role_required
from .domain import _, _l
from .models import Identification, Observation, Photo, Species, SpeciesProposal

OTHER_SPECIES_ID = -2
CATEGORIES = ('mammals', 'birds', 'other')
CATEGORY_LABELS = {'mammals': _l('Ссавці'), 'birds': _l('Птахи'), 'other': _l('Інше')}
MAX_NAME = 200
# Open proposals per person: enough for real gaps, not for a typo spree.
MAX_OPEN_PER_USER = 5
GBIF_MATCH_URL = 'https://api.gbif.org/v1/species/match'
GBIF_RANKS = (('kingdom', 'kingdom'), ('phylum', 'phylum'), ('class', 'class'),
              ('order', 'order_rank'), ('family', 'family'), ('genus', 'genus'))


# ── pure helpers ────────────────────────────────────────────────────────────

def clean_name(raw):
    """Collapse whitespace; None for empty."""
    return ' '.join((raw or '').split()) or None


def name_key(raw):
    """Comparison key: case, spaces and apostrophe variants folded."""
    s = (clean_name(raw) or '').lower()
    for ch in '’ʼ`':
        s = s.replace(ch, "'")
    return s.replace('ё', 'е')


def parse_proposal(data):
    """Request JSON -> (values, error). Pure."""
    data = data or {}
    ua = clean_name(data.get('common_name_ua'))
    sci = clean_name(data.get('scientific_name'))
    category = (data.get('category') or '').strip()
    if not ua and not sci:
        return None, _('Вкажіть українську або латинську назву.')
    if (ua and len(ua) > MAX_NAME) or (sci and len(sci) > MAX_NAME):
        return None, _('Назва задовга.')
    if category not in CATEGORIES:
        return None, _('Оберіть групу.')
    if sci:
        sci = sci[0].upper() + sci[1:].lower()  # "vulpes Vulpes" -> "Vulpes vulpes"
    if ua:
        ua = ua[0].upper() + ua[1:]  # "крук" -> "Крук", as in the species list
    return {'common_name_ua': ua, 'scientific_name': sci, 'category': category}, None


def matches(values, ua, sci):
    """True when either name of `values` equals the given names (folded)."""
    keys = {name_key(ua), name_key(sci)} - {''}
    return any(name_key(values.get(f)) in keys
               for f in ('common_name_ua', 'scientific_name') if values.get(f))


def species_label(species, lang_code):
    common = species.common_name_en if lang_code == 'en' else species.common_name_ua
    if species.id is not None and species.id < 0:
        return common or species.scientific_name
    return f'{common} ({species.scientific_name})' if common else species.scientific_name


def proposal_label(p):
    if p.common_name_ua and p.scientific_name:
        return f'{p.common_name_ua} ({p.scientific_name})'
    return p.common_name_ua or p.scientific_name


def gbif_taxonomy(scientific_name, timeout=5):
    """GBIF backbone match -> {column: value} for the species form, or {}.

    Only an exact or fuzzy match at species rank is used; anything else (a
    genus, no match, GBIF down) leaves the form for the admin to fill.
    """
    if not scientific_name:
        return {}
    try:
        resp = requests.get(GBIF_MATCH_URL, timeout=timeout,
                            params={'name': scientific_name, 'kingdom': 'Animalia'})
        resp.raise_for_status()
        m = resp.json()
    except (requests.RequestException, ValueError) as e:
        current_app.logger.warning(f'GBIF match failed for {scientific_name!r}: {e}')
        return {}
    if m.get('matchType') in (None, 'NONE', 'HIGHERRANK') or m.get('rank') != 'SPECIES':
        return {}
    out = {col: m[key] for key, col in GBIF_RANKS if m.get(key)}
    if m.get('canonicalName'):
        out['scientific_name'] = m['canonicalName']
    return out


# ── data access ─────────────────────────────────────────────────────────────

def pending_proposals(session):
    return (session.query(SpeciesProposal)
            .filter(SpeciesProposal.status == 'pending')
            .order_by(SpeciesProposal.created_at, SpeciesProposal.id).all())


def identify_choices(session):
    """[(radio value, label, category)] of pending proposals for /identify."""
    return [(f'p{p.id}', proposal_label(p), p.category) for p in pending_proposals(session)]


def resolve_entries(session, entries):
    """Entries carrying proposal_id -> species_id set from the proposal.

    pending / rejected: "Other species"; approved / merged (a stale page):
    the real species. Returns an error message, or None. Mutates `entries`.
    """
    ids = {e['proposal_id'] for e in entries if e.get('proposal_id')}
    if not ids:
        return None
    found = {p.id: p for p in session.query(SpeciesProposal)
             .filter(SpeciesProposal.id.in_(ids)).all()}
    for e in entries:
        pid = e.get('proposal_id')
        if not pid:
            continue
        p = found.get(pid)
        if p is None:
            return _('Запропонований вид не знайдено.')
        if p.status in ('approved', 'merged') and p.species_id:
            e['species_id'] = p.species_id
        else:
            e['species_id'] = OTHER_SPECIES_ID
    return None


def vote_counts(session, proposal_ids):
    """{proposal_id: (series, people, example observation id)}."""
    if not proposal_ids:
        return {}
    rows = (session.query(Identification.proposal_id,
                          func.count(distinct(Photo.observation_id)),
                          func.count(distinct(Identification.user_id)),
                          func.max(Photo.observation_id))
            .join(Photo, Photo.id == Identification.photo_id)
            .filter(Identification.proposal_id.in_(proposal_ids))
            .group_by(Identification.proposal_id).all())
    return {pid: (series, people, example) for pid, series, people, example in rows}


def similar_species(proposal, species_rows):
    """Existing species with the same Ukrainian or Latin name (any state)."""
    return [s for s in species_rows
            if matches({'common_name_ua': s.common_name_ua,
                        'scientific_name': s.scientific_name},
                       proposal.common_name_ua, proposal.scientific_name)]


def resolve_proposal(session, proposal, species_id, status, admin_id):
    """Approve or merge: rewrite the proposal's votes, recount pending series.

    A person who named both the proposal and that species on the same photo
    keeps one row (the UNIQUE (photo, user, species) key). Returns
    (rewritten votes, recounted series). Caller commits.
    """
    from .utils import check_consensus_for_observation

    rows = (session.query(Identification)
            .filter(Identification.proposal_id == proposal.id,
                    Identification.species_id == OTHER_SPECIES_ID).all())
    taken = set()
    if rows:
        taken = set(session.query(Identification.photo_id, Identification.user_id)
                    .filter(Identification.species_id == species_id,
                            Identification.photo_id.in_({r.photo_id for r in rows})).all())
    photo_ids = {r.photo_id for r in rows}
    for r in rows:
        if (r.photo_id, r.user_id) in taken:
            session.delete(r)
        else:
            r.species_id = species_id
    proposal.status = status
    proposal.species_id = species_id
    proposal.resolved_by = admin_id
    proposal.resolved_at = datetime.utcnow()
    session.flush()

    recounted = 0
    if photo_ids:
        obs_ids = [o for (o,) in session.query(distinct(Photo.observation_id))
                   .join(Observation, Observation.id == Photo.observation_id)
                   .filter(Photo.id.in_(photo_ids), Observation.status == 'pending').all()]
        for obs_id in obs_ids:
            check_consensus_for_observation(obs_id, db_session=session)
            recounted += 1
    return len(rows), recounted


def reject_proposal(proposal, admin_id):
    proposal.status = 'rejected'
    proposal.resolved_by = admin_id
    proposal.resolved_at = datetime.utcnow()


# ── routes ──────────────────────────────────────────────────────────────────

@camera_traps_bp.route('/api/species-proposals', methods=['POST'])
@login_required
@role_required('ct_verifier')
def propose_species(lang_code):
    """Propose a species from /identify.

    The existing species or an open proposal with the same name is returned
    instead of a duplicate, so the page selects that one.
    """
    values, error = parse_proposal(request.get_json(silent=True))
    if error:
        return jsonify({'success': False, 'error': error}), 400
    session = get_ct_session()
    try:
        for s in session.query(Species).filter(Species.is_active.is_(True)).all():
            if matches(values, s.common_name_ua, s.scientific_name):
                return jsonify({'success': True, 'status': 'exists', 'species_id': s.id,
                                'label': species_label(s, g.lang_code)})
        for p in pending_proposals(session):
            if matches(values, p.common_name_ua, p.scientific_name):
                return jsonify({'success': True, 'status': 'proposal', 'reused': True,
                                'proposal_id': p.id, 'value': f'p{p.id}',
                                'label': proposal_label(p), 'category': p.category})
        open_count = session.query(SpeciesProposal).filter(
            SpeciesProposal.status == 'pending',
            SpeciesProposal.proposed_by == current_user.id).count()
        if open_count >= MAX_OPEN_PER_USER:
            return jsonify({'success': False, 'error': _(
                'У вас уже %(n)s видів чекають на перевірку адміністратором.',
                n=open_count)}), 400
        p = SpeciesProposal(proposed_by=current_user.id, status='pending', **values)
        session.add(p)
        session.commit()
        return jsonify({'success': True, 'status': 'proposal', 'reused': False,
                        'proposal_id': p.id, 'value': f'p{p.id}',
                        'label': proposal_label(p), 'category': p.category}), 201
    except Exception as e:
        session.rollback()
        current_app.logger.error(f'species proposal failed: {e}')
        return jsonify({'success': False, 'error': _('Помилка бази даних.')}), 500
    finally:
        close_ct_session()


def _back():
    return redirect(url_for('camera_traps.species_admin_list', lang_code=g.lang_code)
                    + '#proposals')


@camera_traps_bp.route('/admin/species/proposals/<int:proposal_id>/merge', methods=['POST'])
@login_required
@role_required('admin')
def species_proposal_merge(lang_code, proposal_id):
    session = get_ct_session()
    try:
        p = session.get(SpeciesProposal, proposal_id)
        species = session.get(Species, request.form.get('species_id', type=int) or 0)
        if p is None or p.status != 'pending':
            flash(_('Пропозицію вже розглянуто або не знайдено.'), 'warning')
            return _back()
        if species is None:
            flash(_('Оберіть вид, з яким об\'єднати.'), 'danger')
            return _back()
        votes, recounted = resolve_proposal(session, p, species.id, 'merged', current_user.id)
        session.commit()
        flash(_('«%(p)s» об\'єднано з «%(s)s»: голосів %(v)s, перераховано серій %(r)s.',
                p=proposal_label(p), s=species_label(species, g.lang_code),
                v=votes, r=recounted), 'success')
        return _back()
    except Exception as e:
        session.rollback()
        current_app.logger.error(f'species proposal merge failed: {e}')
        flash(_('Помилка бази даних.'), 'danger')
        return _back()
    finally:
        close_ct_session()


@camera_traps_bp.route('/admin/species/proposals/<int:proposal_id>/reject', methods=['POST'])
@login_required
@role_required('admin')
def species_proposal_reject(lang_code, proposal_id):
    session = get_ct_session()
    try:
        p = session.get(SpeciesProposal, proposal_id)
        if p is None or p.status != 'pending':
            flash(_('Пропозицію вже розглянуто або не знайдено.'), 'warning')
            return _back()
        reject_proposal(p, current_user.id)
        session.commit()
        flash(_('«%(p)s» відхилено. Голоси лишаються «Інший вид».',
                p=proposal_label(p)), 'success')
        return _back()
    except Exception as e:
        session.rollback()
        current_app.logger.error(f'species proposal reject failed: {e}')
        flash(_('Помилка бази даних.'), 'danger')
        return _back()
    finally:
        close_ct_session()


def admin_list_context(session):
    """Pending proposals with their vote counts and look-alike species."""
    pending = pending_proposals(session)
    if not pending:
        return {'proposals': [], 'merge_targets': []}
    counts = vote_counts(session, [p.id for p in pending])
    all_species = session.query(Species).all()
    from app.models import User
    users = {u.id: u.username for u in User.query.filter(
        User.id.in_({p.proposed_by for p in pending})).all()}
    items = [{
        'p': p,
        'label': proposal_label(p),
        'category_label': CATEGORY_LABELS.get(p.category, p.category),
        'author': users.get(p.proposed_by, f'#{p.proposed_by}'),
        'series': counts.get(p.id, (0, 0, None))[0],
        'people': counts.get(p.id, (0, 0, None))[1],
        'example_obs': counts.get(p.id, (0, 0, None))[2],
        'similar': [(s.id, species_label(s, g.lang_code), s.is_active)
                    for s in similar_species(p, all_species)],
    } for p in pending]
    targets = sorted(((s.id, species_label(s, g.lang_code)) for s in all_species
                      if s.is_active and s.id not in (-1, OTHER_SPECIES_ID)),
                     key=lambda t: t[1].lower())
    return {'proposals': items, 'merge_targets': targets}


def approve_after_save(proposal_id, species_id):
    """Called by the species editor after it created the species."""
    session = get_ct_session()
    try:
        p = session.get(SpeciesProposal, proposal_id)
        if p is None or p.status != 'pending':
            return None
        result = resolve_proposal(session, p, species_id, 'approved', current_user.id)
        session.commit()
        return result
    except Exception:
        session.rollback()
        raise
    finally:
        close_ct_session()


def proposal_prefill(proposal_id):
    """(proposal, {column: value}) for the new-species form, or (None, {})."""
    session = get_ct_session()
    try:
        p = session.get(SpeciesProposal, proposal_id)
        if p is None or p.status != 'pending':
            return None, {}
        values = {'scientific_name': p.scientific_name, 'common_name_ua': p.common_name_ua,
                  'category': p.category, 'kingdom': 'Animalia'}
        if p.category in ('mammals', 'birds'):
            values['phylum'] = 'Chordata'
            values['class'] = 'Mammalia' if p.category == 'mammals' else 'Aves'
        values.update(gbif_taxonomy(p.scientific_name))
        # A detached copy for the template.
        info = {'id': p.id, 'label': proposal_label(p)}
        return info, values
    finally:
        close_ct_session()
