# SPDX-License-Identifier: AGPL-3.0-only
"""Email reminders to verifiers about pending (unidentified) camera-trap series."""
from flask import current_app
from flask_mail import Message
from sqlalchemy import select, or_, func, distinct
from sqlalchemy.orm import sessionmaker

from app.extensions import mail, db
from app.models import Role, Institution
from app.camera_traps.access import allowed_institution_ids
from app.camera_traps.database import get_ct_engine
from app.camera_traps.models import (
    Observation, Photo, Identification, Location, location_institutions
)

# Per-user opt-outs live in the host application (biomon: app/utils/
# notification_prefs.py + a `notify_*` column on User). shared-ct must keep
# working in a host that has no such registry, so the import is soft and the
# fallback treats "no preference stored" as still subscribed.
try:
    from app.utils.notification_prefs import is_enabled as _notifications_enabled
except ImportError:  # pragma: no cover - host without the registry
    def _notifications_enabled(user, key):
        return bool(getattr(user, f'notify_{key}', True))

#: Key of this reminder in the host's notification registry.
NOTIFICATION_KEY = 'ct_pending'


def send_identification_reminders(dry_run=False):
    """Email every ct_verifier whose pending-series count is high enough.

    Iterates ct_verifier users that have an email, counts their pending series,
    and sends a reminder to those at or above the threshold. ``dry_run``
    counts and logs but sends nothing (``sent`` is then "would be sent").

    Returns:
        tuple[int, int]: (sent, skipped) — emails sent and users skipped.
    """
    ct_verifier_role = Role.query.filter_by(name='ct_verifier').first()
    if not ct_verifier_role:
        current_app.logger.info("Role ct_verifier not found, skipping reminders")
        return 0, 0

    users_with_email = [u for u in ct_verifier_role.users.all() if u.email]

    # Opted-out users are dropped before any counting: an unsubscribe must hold
    # even when the person has thousands of pending series.
    opted_out = [u for u in users_with_email
                 if not _notifications_enabled(u, NOTIFICATION_KEY)]
    if opted_out:
        current_app.logger.info(
            "Reminders: %d user(s) opted out of %s", len(opted_out), NOTIFICATION_KEY)
    users_with_email = [u for u in users_with_email
                        if _notifications_enabled(u, NOTIFICATION_KEY)]

    if not users_with_email:
        current_app.logger.info(
            "No subscribed users with role ct_verifier and an email")
        return 0, 0

    engine = get_ct_engine()
    Session = sessionmaker(bind=engine)

    sent = 0
    skipped = 0

    for user in users_with_email:
        ct_session = Session()
        try:
            breakdown = _pending_breakdown(ct_session, user)
            count = breakdown['total']
            if count >= 10:
                if not dry_run:
                    _send_reminder_email(user, count, breakdown)
                sent += 1
                current_app.logger.info(
                    f"Reminder {'would be sent' if dry_run else 'sent'}: "
                    f"{user.email} ({count} series)"
                )
            else:
                skipped += 1
        except Exception as e:
            current_app.logger.error(
                f"Error processing user {user.id} ({user.email}): {e}"
            )
        finally:
            ct_session.close()

    return sent, skipped


def _pending_query(ct_session, user, user_inst_ids, is_admin):
    """Pending series this user has not voted on and is allowed to see.

    Mirrors the logic of /api/identification-stats.
    """
    user_identified_photos = (
        ct_session.query(Identification.photo_id)
        .filter_by(user_id=user.id)
    )
    query = ct_session.query(Observation.id).filter(
        Observation.status == 'pending',
        ~Observation.photos.any(Photo.id.in_(user_identified_photos))
    )
    if is_admin:
        return query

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
    return (
        query
        .join(Location, Observation.location_id == Location.id)
        .filter(location_filter)
    )


def _count_pending_for_user(ct_session, user):
    """Count pending series still available for this user to identify."""
    return _pending_breakdown(ct_session, user)['total']


def _pending_breakdown(ct_session, user):
    """Split the user's pending series by where they come from.

    Returns a dict:
      ``total``         distinct series, the number the letter used to show;
      ``institutions``  ``[(name, count), ...]`` for each of the user's
                        camera-trap institutions with at least one series,
                        largest first;
      ``other``         series at locations tied to none of those institutions
                        (public locations). For an admin the rows cover every
                        institution and ``other`` is locations with none.

    A location may belong to several of the user's institutions, so the
    institution rows can add up to more than ``total``.
    """
    is_admin = user.has_role('admin')
    # Camera-trap access only: somebody granted PAM alone must not be reminded
    # about photo series they cannot see.
    user_inst_ids = allowed_institution_ids(user)

    base = _pending_query(ct_session, user, user_inst_ids, is_admin)
    obs_ids = base.subquery()

    total = ct_session.query(func.count(distinct(obs_ids.c.id))).scalar() or 0

    # An admin sees every location, so the rows are every institution that has
    # pending series and ``other`` is what belongs to no institution at all.
    if is_admin:
        user_inst_ids = [i for (i,) in ct_session.query(
            distinct(location_institutions.c.institution_id)).all()]

    institutions = []
    other = total
    if user_inst_ids:
        per_inst = (
            ct_session.query(
                location_institutions.c.institution_id,
                func.count(distinct(Observation.id)),
            )
            .join(Observation,
                  Observation.location_id == location_institutions.c.location_id)
            .filter(Observation.id.in_(select(obs_ids.c.id)))
            .filter(location_institutions.c.institution_id.in_(user_inst_ids))
            .group_by(location_institutions.c.institution_id)
            .all()
        )
        counts = {inst_id: n for inst_id, n in per_inst if n}
        if counts:
            names = {i.id: i.label('uk') for i in
                     Institution.query.filter(Institution.id.in_(counts)).all()}
            institutions = sorted(
                ((names.get(i, f'#{i}'), n) for i, n in counts.items()),
                key=lambda row: (-row[1], row[0]),
            )

        own_location_ids = select(location_institutions.c.location_id).where(
            location_institutions.c.institution_id.in_(user_inst_ids))
        other = (
            ct_session.query(func.count(distinct(Observation.id)))
            .filter(Observation.id.in_(select(obs_ids.c.id)))
            .filter(Observation.location_id.notin_(own_location_ids))
            .scalar()
        ) or 0

    return {
        'total': total,
        'institutions': institutions,
        'other': other,
        'is_admin': is_admin,
    }


def _breakdown_lines(breakdown):
    """Text rows of the per-source table in the letter."""
    lines = [f"  {name}: {n}" for name, n in breakdown['institutions']]
    if breakdown['other']:
        label = ('Локації без установи'
                 if breakdown.get('is_admin') else 'Публічні локації')
        lines.append(f"  {label}: {breakdown['other']}")
    lines.append(f"  Всього: {breakdown['total']}")
    if sum(n for _, n in breakdown['institutions']) + breakdown['other'] \
            > breakdown['total']:
        lines.append("  (деякі локації належать кільком установам, тому вони "
                     "враховані в кількох рядках, а у «Всього» лише раз)")
    return lines


def _send_reminder_email(user, count, breakdown=None):
    site_url = current_app.config.get('SITE_URL', 'http://localhost:5000')
    identify_url = f"{site_url}/uk/camera-traps/identify"
    profile_url = f"{site_url}/uk/profile"
    name = user.full_name

    series_word = _pluralize_uk(count, 'серія', 'серії', 'серій')

    msg = Message(
        subject=_encode_subject(f"У вас {count} {series_word} фото для ідентифікації, biomon"),
        recipients=[user.email],
    )
    # The opt-out instructions are spelled out click by click on purpose: there
    # is no one-click unsubscribe link (that would need a signed token and a
    # public route), so the letter has to be enough to find the checkbox.
    if breakdown:
        table = "\n".join(_breakdown_lines(breakdown))
        intro = (f"У системі фотопасток є {count} {series_word} фотографій, "
                 f"що очікують на вашу ідентифікацію:\n\n{table}\n")
    else:
        intro = (f"У системі фотопасток є {count} {series_word} фотографій, "
                 f"що очікують на вашу ідентифікацію.\n")
    msg.body = f"""Вітаю, {name}!

{intro}
Перейдіть за посиланням, щоб розпочати:
{identify_url}

---
Це автоматичне тижневе нагадування від системи biomon.

Не хочете отримувати ці листи? Це можна вимкнути самостійно:
1. Зайдіть на сайт і увійдіть у свій обліковий запис.
2. Відкрийте «Мій профіль»: {profile_url}
3. У розділі «Сповіщення» зніміть галочку про нагадування щодо фотопасток
   і натисніть «Зберегти налаштування сповіщень».
Після цього нагадування більше не надходитимуть; доступ до системи та ваші
права лишаються без змін, і галочку можна повернути будь-коли.

Якщо у вас є питання, зверніться до адміністратора.
"""
    mail.send(msg)


def _pluralize_uk(n, form1, form2, form5):
    """Return the correct Ukrainian noun form for a numeral (1 / 2-4 / 5+ rule)."""
    n = abs(n) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        return form5
    if n1 == 1:
        return form1
    if 2 <= n1 <= 4:
        return form2
    return form5


def _encode_subject(subject, max_chunk=30):
    """RFC 2047 subject split at word boundaries, each space leading a chunk.

    Header() splits long Cyrillic subjects wherever the byte budget ends and
    leaves a space at the end of an encoded word; some mail clients trim it and
    show "дляідентифікації". Here every chunk starts with its space instead, so
    nothing a client trims carries meaning. An ASCII result passes Flask-Mail's
    sanitize_subject unchanged.
    """
    import base64
    words = subject.split(' ')
    chunks, cur = [], words[0]
    for w in words[1:]:
        if len(cur) + 1 + len(w) > max_chunk:
            chunks.append(cur)
            cur = ' ' + w
        else:
            cur += ' ' + w
    chunks.append(cur)
    return ' '.join(
        '=?utf-8?b?' + base64.b64encode(c.encode('utf-8')).decode('ascii') + '?='
        for c in chunks
    )
