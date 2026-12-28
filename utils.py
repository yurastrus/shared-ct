# SPDX-License-Identifier: AGPL-3.0-only
import os
import uuid
import hashlib
import calendar
import exifread
from datetime import datetime, timedelta, date as _date
from werkzeug.utils import secure_filename
from PIL import Image
from sqlalchemy import bindparam, func, text

from flask import current_app
from .database import get_ct_session, close_ct_session, get_ct_engine
from .models import Location, Observation, Photo, UploadBatch, Identification
from .consensus import (weighted_close, WEIGHTED_THRESHOLD_DEFAULT,
                        AI_VOTE_FACTOR_DEFAULT, accepted_species, can_close, consensus_ctes, is_multi_species, tally_votes,
                        voters_to_outvote,
                        UNIDENTIFIABLE_MIN_VOTERS, UNIDENTIFIABLE_SPECIES_ID, OTHER_SPECIES_ID)


# Answers left out of the profile's "of them animals" line: empty, "Інший вид",
# car, motorbike, person, "Неможливо визначити", quad bike, and livestock
# (horse, cow, sheep, goat). Dogs and cats count: they roam on their own
# (owner, 2026-12-15), unlike routes.DOMESTIC_SPECIES_IDS, which drops them too.
# Wild groups ("Птах", "Оленячі", "Комахи"...) count. Fixed ct_db.species rows.
PROFILE_NOT_ANIMAL_IDS = (-1, OTHER_SPECIES_ID, -3, -4, -5, UNIDENTIFIABLE_SPECIES_ID, -26,
                          -7, -10, -11, -19)


def get_user_ct_stats(user_id, lang='uk'):
    """#31: personal CT statistics for a user (read-only).

    Uses a separate engine connection (context manager guarantees it is
    closed — does not touch the scoped ct_session). Returns a dict:
      series          — unique series in which the user made identifications,
      identifications — identifications counted per series: one per
                        (series, species) the user named, so a series with
                        two species counts twice and a 30-photo series once,
      animal_series   — series (of the above) in which the user named at
                        least one animal: a species or a group such as "Птах",
                        dogs and cats included; empty, people, vehicles,
                        livestock, "Інший вид" and "Неможливо визначити" do
                        not count (PROFILE_NOT_ANIMAL_IDS),
      species_count   — unique species (species_id > 0),
      top_species     — top-5 [{name, count}] by number of series.

    /identify copies one answer onto every photo of the series, so counting
    identification rows (or photos) inflated the number by the series length.
    """
    engine = get_ct_engine()
    with engine.connect() as conn:
        agg = conn.execute(text("""
            SELECT COUNT(*) AS idents,
                   COUNT(DISTINCT CASE WHEN species_id IS NOT NULL
                                       AND species_id NOT IN :not_animal
                                       THEN observation_id END) AS animals,
                   COUNT(DISTINCT observation_id) AS series,
                   COUNT(DISTINCT CASE WHEN species_id > 0 THEN species_id END) AS species
            FROM (
                SELECT DISTINCT p.observation_id, i.species_id
                FROM identifications i
                JOIN photos p ON p.id = i.photo_id
                WHERE i.user_id = :uid
            ) s
        """).bindparams(bindparam("not_animal", expanding=True)),
            {"uid": user_id, "not_animal": list(PROFILE_NOT_ANIMAL_IDS)}).fetchone()

        top_rows = conn.execute(text("""
            SELECT i.species_id AS sid, COUNT(DISTINCT p.observation_id) AS n
            FROM identifications i
            JOIN photos p ON p.id = i.photo_id
            WHERE i.user_id = :uid AND i.species_id > 0
            GROUP BY i.species_id
            ORDER BY n DESC
            LIMIT 5
        """), {"uid": user_id}).fetchall()

        top_species = []
        if top_rows:
            ids = [r.sid for r in top_rows]
            name_rows = conn.execute(text("""
                SELECT id, common_name_ua, common_name_en, scientific_name
                FROM species WHERE id IN :ids
            """).bindparams(bindparam("ids", expanding=True)), {"ids": ids}).fetchall()
            names = {}
            for nr in name_rows:
                names[nr.id] = ((nr.common_name_en if lang == 'en' else nr.common_name_ua)
                                or nr.scientific_name or f'#{nr.id}')
            top_species = [{'name': names.get(r.sid, f'#{r.sid}'), 'count': r.n} for r in top_rows]

    return {
        'series': (agg.series if agg else 0) or 0,
        'identifications': (agg.idents if agg else 0) or 0,
        'animal_series': (agg.animals if agg else 0) or 0,
        'species_count': (agg.species if agg else 0) or 0,
        'top_species': top_species,
    }


def get_institution_filter(user_inst_ids=None, is_admin=False, selected_inst_id=None, table_alias='l'):
    """Generate a SQL condition for filtering by access rights AND selected institutions."""
    prefix = f"{table_alias}." if table_alias else ""

    if is_admin:
        base_condition = "1=1"
        params = {}
    elif not user_inst_ids:
        base_condition = f"{prefix}visibility_level = 0"
        params = {}
    else:
        base_condition = f"""
            ({prefix}visibility_level = 0 OR EXISTS (
                SELECT 1 FROM location_institutions li_perm
                WHERE li_perm.location_id = {prefix}id
                AND li_perm.institution_id = ANY(:user_inst_ids)
            ))
        """
        params = {"user_inst_ids": user_inst_ids}

    if selected_inst_id:
        if isinstance(selected_inst_id, str):
            ids =[int(i) for i in selected_inst_id.split(',') if i.strip().isdigit()]
        elif isinstance(selected_inst_id, (int, float)):
            ids = [int(selected_inst_id)]
        else:
            ids =[int(i) for i in selected_inst_id if str(i).isdigit()]

        if ids:
            base_condition += f"""
                AND EXISTS (
                    SELECT 1 FROM location_institutions li_sel
                    WHERE li_sel.location_id = {prefix}id
                    AND li_sel.institution_id = ANY(:selected_inst_id)
                )
            """
            params['selected_inst_id'] = ids

    return base_condition, params


def can_access_location(ct_session, location_id, *, is_admin=False, user_inst_ids=()):
    """Whether a viewer may see the location with this id.

    The single rule used by every non-listing endpoint that takes a location (or
    a series, via its location) straight from the request: public locations
    (``visibility_level == 0``) are open, everything else needs one of the
    viewer's institutions. Mirrors get_institution_filter / can_view_photo_file,
    which apply the same rule to whole queries.

    Fails closed: an unknown location id is not accessible.
    """
    from .models import Location, location_institutions

    if is_admin:
        return ct_session.query(Location).filter(Location.id == location_id).count() > 0

    location = ct_session.query(Location).get(location_id)
    if location is None:
        return False
    if location.visibility_level == 0:
        return True
    if not user_inst_ids:
        return False
    return ct_session.query(location_institutions).filter(
        location_institutions.c.location_id == location_id,
        location_institutions.c.institution_id.in_(list(user_inst_ids)),
    ).count() > 0


def can_view_photo_file(ct_session, system_filename, *, is_authenticated=False,
                        is_admin=False, user_inst_ids=()):
    """Decide whether the given viewer may be served the photo/thumbnail whose
    system_filename is passed.

    Mirrors get_institution_filter's access model so the media endpoints enforce
    the SAME rule as dashboards/gallery/exports:
      * a photo on a public location (visibility_level == 0) is open to everyone
        (this keeps the anonymous public gallery working);
      * otherwise it is restricted — only an admin, or a user whose institutions
        include one of the location's institutions, may view it.

    Returns True/False. Unknown filenames (no Photo row) and orphaned photos with
    no resolvable location return False (fail closed) — the endpoint should 404.
    """
    from .models import Photo, Observation, UploadBatch, Location, location_institutions

    photo = ct_session.query(Photo).filter(
        Photo.system_filename == system_filename
    ).first()
    if photo is None:
        return False

    # Resolve the owning location via the observation, falling back to the upload
    # batch (photos are served during upload before they are grouped).
    location = None
    if photo.observation_id is not None:
        obs = ct_session.query(Observation).get(photo.observation_id)
        if obs is not None:
            location = ct_session.query(Location).get(obs.location_id)
    if location is None and photo.upload_batch_id is not None:
        batch = ct_session.query(UploadBatch).get(photo.upload_batch_id)
        if batch is not None:
            location = ct_session.query(Location).get(batch.location_id)

    # Public location → anyone.
    if location is not None and location.visibility_level == 0:
        return True

    # Restricted (or orphaned) → require authentication + membership/admin.
    if not is_authenticated:
        return False
    if is_admin:
        return True
    if location is None or not user_inst_ids:
        return False

    member = ct_session.query(location_institutions).filter(
        location_institutions.c.location_id == location.id,
        location_institutions.c.institution_id.in_(list(user_inst_ids)),
    ).first()
    return member is not None


def is_allowed_upload_extension(filename, config=None):
    """True if `filename` has an allowed image extension.

    Uses CAMERA_TRAP_CONFIG['ALLOWED_EXTENSIONS'] when a config dict is given,
    otherwise the {jpg, jpeg} default. Pure/side-effect-free so it is unit-testable
    without an app or DB."""
    allowed = {'jpg', 'jpeg'}
    if config is not None:
        allowed = {e.lower() for e in config.get('ALLOWED_EXTENSIONS', allowed)}
    ext = os.path.splitext(filename or '')[1].lower().lstrip('.')
    return ext in allowed


# Sanity bounds for EXIF dates (Idea 1). A date outside these bounds means a
# reset or drifted camera clock → the timestamp is unreliable → return None,
# and process_single_photo will substitute a visible placeholder (1900-01-01 +
# offset), the same as for photos with no EXIF at all.
EXIF_MIN_VALID_DATE = datetime(2010, 1, 1)
EXIF_MAX_FUTURE_DRIFT = timedelta(hours=24)

# Upper bound for a batch clock correction. A camera that lost power falls back
# to its factory date (often 2000-01-01), so fixing it legitimately needs a
# shift of a quarter century; 50 years covers that and still rejects nonsense.
# Must stay in step with MAX_OFFSET_SECONDS in static/js/time_shift.js.
MAX_TIME_OFFSET_SECONDS = 50 * 366 * 24 * 3600


def parse_time_offset(value):
    """Validate a batch time offset coming from the client; return int seconds.

    None / '' mean "no shift" (0). Anything that is not a whole number of
    seconds within ±MAX_TIME_OFFSET_SECONDS raises ValueError, so a malformed
    request can never write a silently wrong captured_at.
    """
    if value is None or value == '':
        return 0
    if isinstance(value, bool):
        raise ValueError("time offset must be a number of seconds")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("time offset must be a whole number of seconds")
        value = int(value)
    elif isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            raise ValueError("time offset must be a whole number of seconds")
    elif not isinstance(value, int):
        raise ValueError("time offset must be a number of seconds")
    if abs(value) > MAX_TIME_OFFSET_SECONDS:
        raise ValueError("time offset is out of range")
    return value


def extract_datetime_from_exif(file_stream, offset=None):
    """Read date and time from the EXIF data of a file, including sub-seconds.

    `offset` (a timedelta) is the batch clock correction. It is added BEFORE the
    plausibility check, on purpose: a camera reset to 2000 reads as implausible,
    and the shift is exactly how the user makes it plausible again. Checking the
    raw value first would send that photo to the placeholder date regardless.

    Returns None if the tag is absent, cannot be parsed, OR the (shifted) date
    is implausible (earlier than EXIF_MIN_VALID_DATE or further than
    EXIF_MAX_FUTURE_DRIFT into the future).
    """
    try:
        file_stream.seek(0)
        # Read all required tags in one pass
        tags = exifread.process_file(file_stream, details=False, stop_tag='EXIF SubSecTimeOriginal')

        if 'EXIF DateTimeOriginal' in tags:
            date_str = str(tags['EXIF DateTimeOriginal'])
            # First parse the base time (up to seconds)
            dt_object = datetime.strptime(date_str, '%Y:%m:%d %H:%M:%S')

            # Check whether the sub-second tag is present
            if 'EXIF SubSecTimeOriginal' in tags:
                subsec_str = str(tags['EXIF SubSecTimeOriginal']).strip()
                if subsec_str.isdigit():
                    # SubSecTimeOriginal value represents fractional seconds.
                    # For example, '123' means 123 milliseconds.
                    # We need to convert this to microseconds for the timedelta object.
                    # String length matters: '5' -> 0.5s, '50' -> 0.50s, '500' -> 0.500s.
                    # Normalise to 6 digits (microseconds) by right-padding with zeros.
                    subsec_normalized = subsec_str.ljust(6, '0')
                    microseconds = int(subsec_normalized)

                    # Add microseconds to the datetime object
                    dt_object += timedelta(microseconds=microseconds)

            if offset:
                dt_object += offset

            # Sanity-guard: camera clock reset (e.g. year 2000) or drifted into the future
            if (dt_object < EXIF_MIN_VALID_DATE
                    or dt_object > datetime.now() + EXIF_MAX_FUTURE_DRIFT):
                current_app.logger.warning(
                    f"Implausible EXIF DateTimeOriginal {dt_object.isoformat()} "
                    f"(allowed {EXIF_MIN_VALID_DATE.date()} … now+"
                    f"{int(EXIF_MAX_FUTURE_DRIFT.total_seconds() // 3600)}h) — "
                    f"treating as missing"
                )
                return None

            return dt_object

    except Exception as e:
        current_app.logger.error(f"Could not read EXIF data with subseconds: {e}")

    return None

def create_thumbnail(source, thumbnail_path):
    """Create a thumbnail for an image. source can be a file path or a file stream.

    Returns True if the thumbnail file was written, False on ANY failure
    (unreadable source, disk full, etc.). The caller MUST treat False as "the
    file is not on disk" — historically this swallowed the error and returned
    silently, so on a full disk the write failed but the caller went on to
    create the Photo DB row anyway → an orphan (DB row, no file) that jams AI
    classification forever. See also _verify_files_on_disk().
    """
    try:
        size = current_app.config['CAMERA_TRAP_CONFIG']['THUMBNAIL_SIZE']
        with Image.open(source) as img:
            img.thumbnail(size)
            img.save(thumbnail_path, "JPEG", quality=85)
        return True
    except Exception as e:
        # Use the .name attribute if source is a stream, otherwise source itself
        source_name = getattr(source, 'name', source)
        current_app.logger.error(f"Failed to create thumbnail for {source_name}: {e}")
        return False


def _verify_files_on_disk(paths):
    """Raise IOError if any of `paths` is missing or empty (0 bytes).

    The safety gate before a Photo DB row is created: a row must NEVER exist
    unless its file(s) genuinely landed on disk. Guards against disk-full
    (ENOSPC) and any silently-swallowed write error — otherwise the photo
    becomes an orphan (DB says 'uploaded', no file), which the AI worker skips
    forever (series stuck 'pending') and the archival cleanup never touches.
    """
    for p in paths:
        try:
            if os.path.getsize(p) > 0:
                continue
        except OSError:
            pass  # missing file → getsize raises → fall through to the error
        raise IOError(
            f"File was not written to disk (disk full?): {os.path.basename(p)}"
        )

def create_upload_batch(location_id, user_id, total_files=None,
                        time_offset_seconds=0):
    """Create a new batch for file uploads.

    `time_offset_seconds` is the clock correction applied to every photo of the
    batch (see UploadBatch.time_offset_seconds). Validate it with
    parse_time_offset before passing it in."""
    ct_session = get_ct_session()

    try:
        batch_id = str(uuid.uuid4())

        batch = UploadBatch(
            id=batch_id,
            location_id=location_id,
            uploaded_by_id=user_id,
            status='uploading',
            total_files=total_files or 0,
            time_offset_seconds=time_offset_seconds or 0,
        )

        ct_session.add(batch)
        ct_session.commit()

        current_app.logger.info(f"Created upload batch {batch_id} for user {user_id}")
        return batch_id

    except Exception as e:
        current_app.logger.error(f"Error creating upload batch: {e}")
        ct_session.rollback()
        raise
    finally:
        close_ct_session()

def process_single_photo(file, location_id, user_id, batch_id, save_original=True,
                         captured_at_override=None):
    """
    Process a single file and save it with status 'uploaded'.
    Grouping into series happens later.

    `captured_at_override` is for frames cut out of a video. Such a frame carries
    no EXIF of its own — it never had any — but its capture time is known, having
    been read from the timestamp the camera burns into the image (see
    video_upload.py). Passing it here keeps video frames out of the 1900-01-01
    placeholder path they would otherwise land in.

    Race-safety (fixed 2026-05-24, after /upload-fast Beta):
      • processed_files is updated with an atomic UPDATE ... RETURNING —
        instead of read-modify-write, which lost increments under
        4 parallel workers (fixed 0.4% "missing" counter increments
        across 900 photos).
      • Duplicate check is wrapped in pg_advisory_xact_lock on the
        triplet (location_id, original_filename, captured_at) —
        two parallel attempts to upload THE SAME photo are now
        serialised; different photos are still processed in parallel.
      • Files written to disk before a failed commit are now deleted
        in except — no orphaned JPEGs left in raw/ or thumbnails/.
    """
    ct_session = get_ct_session()

    # Paths — declared at the top level for cleanup in except.
    raw_path = None
    thumb_path = None

    try:
        config = current_app.config['CAMERA_TRAP_CONFIG']
        location = ct_session.query(Location).get(location_id)
        if not location:
            raise ValueError("Invalid Location ID")

        # Ensure the required directories exist
        raw_folder = os.path.join(config['UPLOAD_PATH'], 'pending_photos', 'raw')
        thumb_folder = os.path.join(config['UPLOAD_PATH'], 'pending_photos', 'thumbnails')

        os.makedirs(raw_folder, exist_ok=True)
        os.makedirs(thumb_folder, exist_ok=True)

        if not file or not file.filename:
            raise ValueError("Empty file")

        # SEC: enforce the extension allow-list (config value was defined but never
        # applied). Without it, a non-image extension (.svg/.html) is stored as-is
        # and — because the raw-photo endpoint serves by extension-guessed type —
        # would execute same-origin (stored XSS). JPEG-only pipeline, so this does
        # not reject any legitimate upload.
        if not is_allowed_upload_extension(file.filename, config):
            raise ValueError(f"Disallowed file extension: {file.filename!r}")

        # ─── ATOMIC INCREMENT of processed_files ──────────────────────────
        # Instead of ORM read-modify-write (race-prone with 4 parallel
        # workers) — a single SQL: UPDATE ... RETURNING. Transactionally
        # isolated: if we fail below and rollback, the increment rolls
        # back with everything else.
        # Bonus: returns a unique 1-based photo number within the batch —
        # used as a seconds-offset for the placeholder captured_at when
        # there is no EXIF (previously all such photos got the same offset
        # → duplicate conflicts).
        # The same statement also returns the batch clock correction, so the
        # shift costs no extra query per photo.
        new_count_row = ct_session.execute(
            text(
                "UPDATE upload_batches "
                "SET processed_files = COALESCE(processed_files, 0) + 1 "
                "WHERE id = :b "
                "RETURNING processed_files, time_offset_seconds"
            ),
            {"b": batch_id},
        ).first()
        if new_count_row is None:
            raise ValueError(f"Batch {batch_id} not found")
        photo_offset = int(new_count_row[0])
        time_offset = int(new_count_row[1] or 0)

        # The shift corrects a wrong camera clock, so it applies to EXIF time
        # only. A video frame's time is read from the burned-in stamp and
        # already final; a photo with no EXIF gets the placeholder unshifted.
        if captured_at_override is not None:
            captured_at = captured_at_override
        else:
            captured_at = extract_datetime_from_exif(
                file, offset=timedelta(seconds=time_offset) if time_offset else None)

        if captured_at is None:
            placeholder_date = datetime(1900, 1, 1)
            captured_at = placeholder_date + timedelta(seconds=photo_offset)
            current_app.logger.warning(
                f"Could not read EXIF datetime for '{file.filename}'. "
                f"Falling back to placeholder time: {captured_at}"
            )

        # 1. Build the original filename
        original_filename = secure_filename(file.filename)
        if not original_filename:
            original_filename = f"photo_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"

        # ─── ADVISORY LOCK on (location, filename, time) ──────────────────
        # Serialise processing of photos with the same duplicate key
        # (lock key — the same one checked by the preflight below).
        # Two parallel workers with the same (location, filename,
        # captured_at) will now wait for each other → the first INSERTs,
        # the second detects a duplicate and correctly raises ValueError.
        # Different (location, filename, captured_at) → different lock keys →
        # no blocking, parallelism preserved.
        # SQLite does not have pg_advisory_xact_lock — in tests we simply
        # skip it (unit tests are single-threaded, no race condition).
        _key_src = (
            f"{location.id}|{original_filename}|{captured_at.isoformat()}"
        )
        _h = hashlib.md5(_key_src.encode('utf-8')).digest()
        try:
            ct_session.execute(
                text("SELECT pg_advisory_xact_lock(:k1, :k2)"),
                {
                    "k1": int.from_bytes(_h[0:4], 'big', signed=True),
                    "k2": int.from_bytes(_h[4:8], 'big', signed=True),
                },
            )
        except Exception:
            # SQLite or another engine without advisory locks — race condition
            # remains, but it does not reproduce in tests (single thread).
            pass

        # 2. Duplicate check — now race-safe inside the advisory lock
        existing_photo = ct_session.query(Photo).join(Observation).filter(
            Observation.location_id == location.id,
            Photo.captured_at == captured_at,
            Photo.original_filename == original_filename
        ).first()

        if not existing_photo:
            existing_photo = ct_session.query(Photo).join(UploadBatch).filter(
                UploadBatch.location_id == location.id,
                Photo.captured_at == captured_at,
                Photo.original_filename == original_filename
            ).first()

        if existing_photo:
            raise ValueError(
                f"Duplicate photo detected. File '{original_filename}' for location '{location.name}' "
                f"at {captured_at} already exists."
            )

        # 3. Build the system filename
        lat_str = str(location.latitude).replace('.', '_')
        lon_str = str(location.longitude).replace('.', '_')
        timestamp_str = captured_at.strftime('%Y%m%d_%H%M%S_%f')

        base_name = f"{lat_str}_{lon_str}_{timestamp_str}_{batch_id[:8]}"
        ext = os.path.splitext(original_filename)[1] or '.jpg'

        # === FILENAME UNIQUENESS CHECK ===
        # Inside the advisory lock no competing worker with the same key can
        # reach this point — so the counter is guaranteed to be collision-free.
        counter = 1
        while True:
            system_filename = f"{base_name}_{counter:02d}{ext}"
            raw_path = os.path.join(raw_folder, system_filename)
            thumb_path = os.path.join(thumb_folder, system_filename)

            disk_exists = os.path.exists(raw_path) or os.path.exists(thumb_path)

            if not disk_exists:
                db_exists = ct_session.query(Photo.id).filter_by(system_filename=system_filename).first()
                if not db_exists:
                    break

            counter += 1
        # ========================================================

        # Save files
        file.seek(0)

        file.seek(0)

        if save_original:
            # Scenario 1: user explicitly wants to keep the original (checkbox ticked)
            file.save(raw_path)
            # Create thumbnail from the already-saved local file (faster)
            create_thumbnail(raw_path, thumb_path)
        else:
            # Scenario 2: browser is expected to have compressed the file already (checkbox not ticked)
            try:
                with Image.open(file) as img:
                    target_size = config['THUMBNAIL_SIZE']
                    is_correct_res = img.width <= target_size[0] and img.height <= target_size[1]
                    is_jpeg = img.format == 'JPEG'

                file.seek(0)

                if is_correct_res and is_jpeg:
                    file.save(thumb_path)
                else:
                    create_thumbnail(file, thumb_path)
                    current_app.logger.warning(f"File {system_filename} was compressed by the server (client sent a mismatched file)")

            except Exception as e:
                current_app.logger.error(f"Image validation error for {original_filename}: {e}")
                file.seek(0)
                create_thumbnail(file, thumb_path)

        # ─── VERIFY FILES ACTUALLY LANDED ON DISK ─────────────────────────
        # Before creating the DB row, confirm the file(s) exist and are
        # non-empty. On a full disk the writes above can fail (create_thumbnail
        # swallows the error; a partial file.save may leave a 0-byte file), and
        # without this check a Photo row would be created with no file behind it
        # — an orphan that jams AI classification and never gets cleaned up
        # (root cause of the 2026-07-08 disk-full incident). A failure here
        # propagates to the except below → rollback (incl. the processed_files
        # increment) + removal of any partial files → no orphan row.
        required_paths = [raw_path, thumb_path] if save_original else [thumb_path]
        _verify_files_on_disk(required_paths)

        # Create database record
        photo = Photo(
            upload_batch_id=batch_id,
            original_filename=original_filename,
            system_filename=system_filename,
            captured_at=captured_at,
            status='uploaded'
        )
        ct_session.add(photo)

        # processed_files was already atomically incremented at the top of this
        # function — do NOT update it again here (previously there was another
        # read-modify-write at this point).

        ct_session.commit()

        return photo.id

    except Exception as e:
        current_app.logger.error(f"Error processing file {file.filename}: {e}")
        ct_session.rollback()
        # Clean up disk files if commit failed — to avoid leaving orphaned
        # JPEGs in raw/ and thumbnails/.
        for _p in (raw_path, thumb_path):
            if _p:
                try:
                    if os.path.exists(_p):
                        os.remove(_p)
                except Exception:
                    pass
        raise ValueError(f"Failed to process file {file.filename}: {str(e)}")
    finally:
        close_ct_session()


# Order of photos inside a series. EXIF time has whole-second resolution and
# burst cameras shoot 2-3 frames in the same second, so captured_at alone
# leaves ties — and the DB returns tied rows in heap order, which the parallel
# /upload-fast pool makes random. The camera's file counter (IMG_0152,
# I_00271a/b/c) holds the real order within a second. Plain string comparison
# matches PostgreSQL `COLLATE "C"` (code-point order), so the viewers and the
# grouping SQL (SERIES_PHOTO_ORDER_SQL) agree with each other and with
# sequence_number.
SERIES_PHOTO_ORDER_SQL = 'captured_at, original_filename COLLATE "C", id'


def series_photo_key(photo):
    return (photo.captured_at, photo.original_filename or '', photo.id or 0)


def sort_series_photos(photos):
    """Photos of one series in shooting order (see SERIES_PHOTO_ORDER_SQL)."""
    return sorted(photos, key=series_photo_key)


def group_batch_into_series(batch_id):
    """
    Group all photos from the batch into observation series.
    Called after all files in the batch have been uploaded.
    """
    ct_session = get_ct_session()

    try:
        config = current_app.config['CAMERA_TRAP_CONFIG']

        # Fetch the batch
        batch = ct_session.query(UploadBatch).get(batch_id)
        if not batch:
            raise ValueError(f"Batch {batch_id} not found")

        if batch.status != 'uploading':
            raise ValueError(f"Batch {batch_id} is not in uploading status")

        batch.status = 'processing'
        ct_session.flush()

        # Fetch all photos from the batch ordered by time
        photos = sort_series_photos(ct_session.query(Photo).filter(
            Photo.upload_batch_id == batch_id,
            Photo.status == 'uploaded'
        ).all())

        if not photos:
            raise ValueError(f"No uploaded photos found in batch {batch_id}")

        current_observation = None
        series_window = timedelta(seconds=config['SERIES_TIME_WINDOW'])

        for photo in photos:
            try:
                # Check if we can add to the current series
                if (current_observation and
                    current_observation.location_id == batch.location_id and
                    photo.captured_at <= current_observation.series_end_time + series_window):

                    # Add to current series
                    current_observation.series_end_time = photo.captured_at
                    current_observation.photo_count = (current_observation.photo_count or 0) + 1

                else:
                    # Create a new series
                    current_observation = Observation(
                        location_id=batch.location_id,
                        series_start_time=photo.captured_at,
                        series_end_time=photo.captured_at,
                        uploaded_by_id=batch.uploaded_by_id,
                        photo_count=1,
                        status='pending'
                    )
                    ct_session.add(current_observation)
                    ct_session.flush()

                # Attach photo to the observation
                photo.observation_id = current_observation.id
                photo.status = 'pending'

                # Set sequence_number within the observation
                photo.sequence_number = current_observation.photo_count

            except Exception as e:
                current_app.logger.error(f"Error processing photo {photo.id} in batch {batch_id}: {e}")
                continue

        # Update location counters
        location = ct_session.query(Location).get(batch.location_id)
        if location:
            location.photo_count = ct_session.query(Photo).join(Observation).filter(
                Observation.location_id == location.id,
                Photo.status.in_(['pending', 'completed', 'needs_review'])
            ).count()

        # Finalise the batch
        batch.status = 'completed'
        batch.completed_at = datetime.utcnow()

        ct_session.commit()

        grouped_photos = len([p for p in photos if p.observation_id])
        current_app.logger.info(
            f"Successfully grouped {grouped_photos} photos from batch {batch_id} "
            f"for location {batch.location.name}"
        )

        return grouped_photos

    except Exception as e:
        current_app.logger.error(f"Error grouping batch {batch_id} into series: {e}")
        batch.status = 'failed'
        batch.error_message = str(e)
        ct_session.rollback()
        raise
    finally:
        close_ct_session()

def get_batch_status(batch_id):
    """Return the status of the batch."""
    ct_session = get_ct_session()

    try:
        batch = ct_session.query(UploadBatch).get(batch_id)
        if not batch:
            return None

        return {
            'id': batch.id,
            'status': batch.status,
            'total_files': batch.total_files,
            'processed_files': batch.processed_files,
            'created_at': batch.created_at.isoformat(),
            'completed_at': batch.completed_at.isoformat() if batch.completed_at else None,
            'error_message': batch.error_message,
            'time_offset_seconds': batch.time_offset_seconds or 0,
        }

    except Exception as e:
        current_app.logger.error(f"Error getting batch status {batch_id}: {e}")
        return None
    finally:
        close_ct_session()

def process_photo_batch(files, location_id, user):
    """
    DEPRECATED: Use process_single_photo + group_batch_into_series instead.
    """
    current_app.logger.warning(
        "process_photo_batch is deprecated. Use process_single_photo + group_batch_into_series instead."
    )

    # Create the batch
    batch_id = create_upload_batch(location_id, user.id, len(files))

    try:
        # Process files one by one
        for file in files:
            process_single_photo(file, location_id, user.id, batch_id)

        # Group into series
        group_batch_into_series(batch_id)

    except Exception as e:
        current_app.logger.error(f"Error in deprecated process_photo_batch: {e}")
        raise

_LOAD = object()   # closing_decision: "fetch it yourself"


def closing_decision(observation_id, user_identifications, db_session, config=None,
                     weights=_LOAD, ai=_LOAD, min_voters=None):
    """(winner, accepted species) when the series closes now, else None.

    ``min_voters``: observations.min_voters of the series, set when an admin
    returned it for identification; it raises MIN_IDENTIFICATIONS.

    One place for the closing rule, used for every vote, the moderator check
    and the admin recount. CONSENSUS_MODE 'weighted' (default since
    2026-11-23): consensus.weighted_close with people's records from
    verifier_species_weights and DeepFaune's series answer. When that table
    is absent or empty (a host that has not run init_verifier_weights), or
    CONSENSUS_MODE is 'majority', the earlier majority rule (can_close).
    MIN_IDENTIFICATIONS stays a floor in both modes; the majority rule never
    closes with fewer than two people.

    ``weights`` / ``ai``: preloaded for bulk callers (the admin recount);
    by default fetched for this series.
    """
    if config is None:
        config = current_app.config.get('CAMERA_TRAP_CONFIG', {})
    per_species, voters = tally_votes(user_identifications)
    min_ids = config.get('MIN_IDENTIFICATIONS', 3)
    if voters < max(min_ids, min_voters or 0):
        return None
    if config.get('CONSENSUS_MODE', 'weighted') == 'weighted':
        from . import ct_settings
        from .verifier_weights import load_weights, series_ai_answers
        pairs = {(u, s) for u, s, _q in user_identifications}
        if weights is _LOAD:
            weights = load_weights(db_session, [u for u, _s in pairs])
        if weights is not None:
            if ai is _LOAD:
                ai = series_ai_answers(db_session, [observation_id]).get(observation_id)
            winner = weighted_close(
                pairs, lambda u, sp: weights.get((u, sp), 0.0), ai,
                threshold=ct_settings.weighted_threshold(db_session, config),
                ai_factor=ct_settings.ai_vote_factor(db_session, config))
            if winner is None:
                return None
            return winner, accepted_species(per_species, voters, winner)
    # Majority rule: never fewer than two people, whatever MIN_IDENTIFICATIONS
    # says. MIN 1 exists for the weighted rule (one very reliable person plus
    # DeepFaune); under the majority rule it would let any single vote close
    # a series, e.g. while the weights table is missing.
    if voters < max(min_ids, 2):
        return None
    if not can_close(per_species, voters, is_multi_species(user_identifications)):
        return None
    winner = max(per_species.items(), key=lambda x: x[1][0])[0]
    return winner, accepted_species(per_species, voters, winner)


def _moderator_agrees(observation_id, user_identifications, moderator_user_id, db_session):
    """True when the series still closes with the moderator's vote counted and
    every species the moderator named is among the accepted ones."""
    if moderator_user_id is None:
        return False
    named = {sp for uid, sp, _q in user_identifications if uid == moderator_user_id}
    if not named:
        return False
    # The series is already closed: judge the moderator against the result it
    # was closed with (the majority reading every page uses), not against
    # today's weighted rule, so a confirming vote never reopens a finished
    # series (owner, 2026-11-23: finished series are left as they are).
    config = dict(current_app.config.get('CAMERA_TRAP_CONFIG', {}), CONSENSUS_MODE='majority')
    decision = closing_decision(observation_id, user_identifications, db_session, config)
    if decision is None:
        return False
    return named <= set(decision[1])


def check_consensus_for_observation(observation_id, db_session, moderator_override=False,
                                    moderator_user_id=None):
    """Close a pending series once its votes reach consensus.

    `moderator_override`: a moderator voted on an already closed series
    (review mode). The series is reopened only when the moderator disagrees
    with the accepted result. Until 2026-11-19 any moderator vote reopened it
    without a recount, so a vote that merely confirmed the result left a
    unanimous series stuck in the queue (series 126127: three 'Empty' votes,
    pending).
    """
    try:
        observation = db_session.query(Observation).get(observation_id)
        if not observation:
            return

        config = current_app.config.get('CAMERA_TRAP_CONFIG', {})

        user_identifications = db_session.query(
            Identification.user_id,
            Identification.species_id,
            Identification.quantity,
        ).join(Photo).filter(
            Photo.observation_id == observation_id
        ).distinct().all()

        if moderator_override and observation.status == 'completed':
            if _moderator_agrees(observation_id, user_identifications,
                                 moderator_user_id, db_session):
                return
            observation.status = 'pending'
            for photo in observation.photos:
                photo.status = 'pending'
            db_session.flush()
            return

        if observation.status != 'pending':
            return

        # Votes are people: one verifier may name several species, and each
        # answer is copied onto every photo of the series.
        decision = closing_decision(observation_id, user_identifications, db_session, config,
                                    min_voters=observation.min_voters)
        if decision is not None:
            winner_species, accepted = decision
            mark_observation_complete(
                observation_id, db_session=db_session,
                winner_species_id=winner_species,
                accepted_species_ids=accepted)
            current_app.logger.info(f"Completed observation {observation_id}")

        # Keep people's records fresh (background, throttled, never raises).
        try:
            from .verifier_weights import maybe_refresh_async
            maybe_refresh_async(db_session)
        except Exception as refresh_exc:
            current_app.logger.warning(f"verifier weights refresh skipped: {refresh_exc}")

    except Exception as e:
        current_app.logger.error(f"Error in check_consensus_for_observation {observation_id}: {e}")
        raise

def reopen_observation(observation_id, db_session):
    """Undo mark_observation_complete: series and photos back to 'pending'.

    Used when a verifier replaces their own vote on a series that their earlier
    vote had helped to close. The AI correctness flag was derived from the old
    winner, so it is cleared; consensus sets it again if the series re-closes.
    """
    observation = db_session.query(Observation).get(observation_id)
    if not observation or observation.status != 'completed':
        return
    observation.status = 'pending'
    for photo in observation.photos:
        photo.status = 'pending'
    try:
        from .models import AIPrediction
        for pred in db_session.query(AIPrediction).filter(
                AIPrediction.observation_id == observation_id).all():
            pred.was_correct = None
    except Exception as ai_exc:
        # Installations without the AI schema have no ai_predictions table.
        current_app.logger.warning(
            f"was_correct reset skipped for obs {observation_id}: {ai_exc}")
    db_session.flush()


def return_for_identification(observation, db_session):
    """Put a series back into the identification queue; the new min_voters.

    For a series whose accepted species looks wrong (admin list of flagged
    series). Votes are kept, but the series cannot close until enough new
    people have voted to outvote the old answer (consensus.voters_to_outvote).
    The re-review flag is answered by this, so it is removed. Returns None for
    an archived series: its photos are gone, nobody could identify them.
    """
    if observation.status not in ('completed', 'pending'):
        return None
    votes = db_session.query(
        Identification.user_id, Identification.species_id, Identification.quantity,
    ).join(Photo).filter(Photo.observation_id == observation.id).distinct().all()
    observation.min_voters = voters_to_outvote(*tally_votes(votes))
    observation.flagged = False
    observation.flag_note = None
    reopen_observation(observation.id, db_session)
    db_session.flush()
    return observation.min_voters


def mark_observation_complete(observation_id, db_session, winner_species_id=None,
                              accepted_species_ids=None):
    """Mark an observation as complete.

    If winner_species_id (consensus species) is provided, records the
    correctness of AI predictions for this series (Idea 4):
      was_correct = prediction_species_id is one of the accepted species
                    (accepted_species_ids; just the winner when not given),
      None — if AI did not identify a species (prediction_species_id IS NULL).
    """
    try:
        # Use the passed db_session
        observation = db_session.query(Observation).get(observation_id)
        if observation:
            for photo in observation.photos:
                photo.status = 'completed'
            observation.status = 'completed'

            # Record AI correctness at the moment of consensus (Idea 4).
            # Wrapped separately: on installations without the AI schema
            # (ai_predictions does not exist) this must not abort the
            # consensus itself.
            if winner_species_id is not None:
                accepted = set(accepted_species_ids or [winner_species_id])
                try:
                    from .models import AIPrediction
                    preds = db_session.query(AIPrediction).filter(
                        AIPrediction.observation_id == observation_id
                    ).all()
                    for pred in preds:
                        if pred.prediction_species_id is None:
                            pred.was_correct = None  # AI did not identify a species → undetermined
                        else:
                            pred.was_correct = (
                                pred.prediction_species_id in accepted
                            )
                except Exception as ai_exc:
                    current_app.logger.warning(
                        f"was_correct skip for obs {observation_id}: {ai_exc}"
                    )

            current_app.logger.info(f"Observation {observation_id} marked as complete")
    except Exception as e:
        current_app.logger.error(f"Error marking observation complete: {e}")
        raise  # Re-raise the exception

def _recount_pending_weighted(ct_session, config):
    """Admin recount under the weighted rule: every pending series with enough
    people, judged by closing_decision with records and AI answers loaded
    once. Only pending series are read, so finished ones are never touched."""
    from .verifier_weights import load_weights, series_ai_answers
    rows = ct_session.execute(text("""
        SELECT DISTINCT p.observation_id, i.user_id, i.species_id, i.quantity, o.min_voters
        FROM identifications i
        JOIN photos p ON p.id = i.photo_id
        JOIN observations o ON o.id = p.observation_id
        WHERE o.status = 'pending'
    """)).fetchall()
    by_obs, floors = {}, {}
    for obs_id, user_id, species_id, quantity, min_voters in rows:
        floors[obs_id] = min_voters
        by_obs.setdefault(obs_id, []).append((user_id, species_id, quantity))
    min_ids = config.get('MIN_IDENTIFICATIONS', 3)
    candidates = {o: v for o, v in by_obs.items()
                  if len({u for u, _s, _q in v}) >= min_ids}
    weights = load_weights(ct_session, {u for v in candidates.values() for u, _s, _q in v})
    ai_answers = series_ai_answers(ct_session, candidates)
    completed_count = 0
    for obs_id, votes in candidates.items():
        decision = closing_decision(obs_id, votes, ct_session, config,
                                    weights=weights, ai=ai_answers.get(obs_id),
                                    min_voters=floors[obs_id])
        if decision is None:
            continue
        mark_observation_complete(obs_id, db_session=ct_session,
                                  winner_species_id=decision[0],
                                  accepted_species_ids=decision[1])
        completed_count += 1
    ct_session.commit()
    current_app.logger.info(
        f"Weighted recount: closed {completed_count} of {len(candidates)} pending series")
    return completed_count


def migrate_pending_observations_to_single_identification():
    """
    Optimised version — one query instead of hundreds.
    """
    ct_session = get_ct_session()

    try:
        config = current_app.config.get('CAMERA_TRAP_CONFIG', {})
        min_identifications = config.get('MIN_IDENTIFICATIONS', 3)

        if config.get('CONSENSUS_MODE', 'weighted') == 'weighted':
            from .verifier_weights import weights_available
            if weights_available(ct_session):
                return _recount_pending_weighted(ct_session, config)

        # Majority rule (CONSENSUS_MODE 'majority', or no weights table).
        # Same rule as check_consensus_for_observation, for every pending series
        # in one query: enough verifiers, and the top species named by more
        # than half of them. (Until 2026-10 this compared identification ROWS,
        # photos x people, with the voters of that one species: any species
        # with MIN_IDENTIFICATIONS voters closed the series, even when another
        # species had more.)
        rows = ct_session.execute(text(
            "WITH " + consensus_ctes(
                """FROM identifications i JOIN photos p ON i.photo_id = p.id
                   JOIN observations o ON o.id = p.observation_id
                   WHERE o.status = 'pending'""") + """
            SELECT observation_id, species_id, rn, accepted, vote_count, voters
            FROM RankedConsensus
            WHERE voters >= :min_ids
              -- returned by an admin: more people are needed (closing_decision)
              AND NOT EXISTS (SELECT 1 FROM observations ob
                              WHERE ob.id = RankedConsensus.observation_id
                                AND ob.min_voters > RankedConsensus.voters)
              AND observation_id IN (
                  SELECT observation_id FROM RankedConsensus
                  WHERE rn = 1 AND vote_count * 2 > voters)
              -- consensus.can_close: where someone named several species, a
              -- species at exactly half keeps the series open.
              AND observation_id NOT IN (
                  SELECT observation_id FROM RankedConsensus
                  WHERE vote_count * 2 = voters
                    AND observation_id IN (
                        SELECT observation_id FROM ObservationVotes
                        GROUP BY observation_id, user_id HAVING COUNT(*) > 1))
              -- consensus.can_close: "not identifiable" needs five verifiers
              AND observation_id NOT IN (
                  SELECT observation_id FROM RankedConsensus
                  WHERE rn = 1 AND species_id = :unidentifiable
                    AND voters < :unidentifiable_min)
              -- consensus.other_species_accepted: never close on "Other species"
              AND observation_id NOT IN (
                  SELECT observation_id FROM RankedConsensus
                  WHERE species_id = :other AND accepted)
            ORDER BY observation_id, rn
        """), {'min_ids': min_identifications,
               'other': OTHER_SPECIES_ID,
               'unidentifiable': UNIDENTIFIABLE_SPECIES_ID,
               'unidentifiable_min': UNIDENTIFIABLE_MIN_VOTERS}).fetchall()

        series = {}
        for obs_id, species_id, rn, accepted, votes, total_users in rows:
            entry = series.setdefault(obs_id, {'winner': None, 'accepted': [],
                                               'votes': votes, 'voters': total_users})
            if rn == 1:
                entry['winner'] = species_id
            if accepted:
                entry['accepted'].append(species_id)

        completed_count = 0
        for obs_id, entry in series.items():
            mark_observation_complete(obs_id, db_session=ct_session,
                                      winner_species_id=entry['winner'],
                                      accepted_species_ids=entry['accepted'])
            completed_count += 1
            current_app.logger.info(
                f"Completed observation {obs_id}: {entry['votes']}/{entry['voters']} "
                f"votes for species {entry['winner']}")

        ct_session.commit()
        return completed_count

    except Exception as e:
        ct_session.rollback()
        current_app.logger.error(f"Error in optimized consensus migration: {e}")
        raise
    finally:
        close_ct_session()

def calculate_total_effort(session, start_date, end_date, location_ids=None):
    """
    Calculate the total number of trap-days (sum of active days across all locations)
    for the given period.

    Args:
        location_ids: optional list of Location.id to restrict effort to specific
                      locations (for filtering by institution/ecoregion).
                      None means "all locations" (old default behaviour).

    Logic is based on photo presence. If the gap between photos is less than
    MAX_GAP_DAYS, the period is considered active.
    """
    # Fetch activity dates for all locations that had observations
    dates_query = session.query(
        Location.id,
        func.date(Photo.captured_at).label('cap_date')
    ).join(Observation, Location.id == Observation.location_id)\
     .join(Photo, Observation.id == Photo.observation_id)\
     .filter(
         Photo.captured_at.between(start_date, end_date)
     )

    if location_ids is not None:
        dates_query = dates_query.filter(Location.id.in_(location_ids))

    # Exclude admin-invalidated locations so the RAI effort denominator stays
    # consistent with the (already filtered) detection numerator.
    dates_query = dates_query.filter(Location.is_valid.is_(True))

    dates_query = dates_query.distinct().order_by(Location.id, 'cap_date').all()

    loc_dates = {}
    for row in dates_query:
        lid = row.id
        if lid not in loc_dates:
            loc_dates[lid] = []
        loc_dates[lid].append(row.cap_date)

    MAX_GAP_DAYS = 15
    total_effort_days = 0

    for lid, dates in loc_dates.items():
        if not dates:
            continue

        effort_days = 0
        if len(dates) == 1:
            effort_days = 1
        else:
            # Count days between first and last photo, accounting for gaps
            calculated_days = 1
            prev_date = dates[0]
            for i in range(1, len(dates)):
                curr_date = dates[i]
                diff = (curr_date - prev_date).days

                # If the gap is small, add all days in the interval
                if diff <= MAX_GAP_DAYS:
                    calculated_days += diff
                else:
                    # If the gap is large, treat the camera as inactive during that time
                    # and add only 1 day for the fact of a photo
                    calculated_days += 1
                prev_date = curr_date
            effort_days = calculated_days

        total_effort_days += effort_days

    return total_effort_days




# ── Camera trap coverage calendar (#38) ──────────────────────────────────────
#
# Day coverage = "camera was active". CT photos are trigger-based, so
# "days with photos" underestimates coverage. Therefore:
# covered_days = union of deployment intervals (start..end) ∪ gap-filled
# days with photos (for locations/deployments without dates).
# Cell intensity (for gradient shading #43) = number of photos per day.


def fill_day_gaps(days, max_gap_days):
    """Return a set of dates: input days plus gaps filled between adjacent
    dates when the gap is <= max_gap_days (camera was present, animals just
    did not trigger it).

    days: iterable[date]; max_gap_days: int (0 = no gap filling).
    """
    days = sorted({d for d in days if d is not None})
    if not days:
        return set()
    out = set(days)
    if max_gap_days and max_gap_days > 0:
        for a, b in zip(days, days[1:]):
            gap = (b - a).days
            if 1 < gap <= max_gap_days + 1:
                for k in range(1, gap):
                    out.add(a + timedelta(days=k))
    return out


def _apply_coverage_intensity(months, value_of, include):
    """cell['intensity'] ∈ [0,1] linearly scaled min→max (#43). include(cell) → in scale,
    otherwise None. All equal values → 1.0."""
    vals = [value_of(c) for mo in months for wk in mo['weeks']
            for c in wk if c and include(c)]
    if vals:
        lo, hi = min(vals), max(vals)
        span = (hi - lo) or 1.0
    else:
        lo, span = 0, 1.0
    for mo in months:
        for wk in mo['weeks']:
            for c in wk:
                if not c:
                    continue
                c['intensity'] = ((value_of(c) - lo) / span) if include(c) else None


def build_ct_coverage_calendar(covered_days, photo_counts, good_photos=1, mode='all'):
    """Month-by-month camera trap coverage calendar. Pure function (no DB access).

    mode='all' (default): all years month by month. mode='aggregated': a single
    synthetic year (12 months) where each (month, day) aggregates all years +
    cell['years'] = number of years with data.

    covered_days: set[date] — days when the camera was active.
    photo_counts: {date: int} — number of photos per day (for intensity/gradient).
    good_photos: threshold for "good" in photos/day.

    Returns a dict like PAM build_coverage_calendar:
        months[], total_photos, active_camera_days, days_with_photos, day_range.
    cell = {day, date, covered(bool), photos(int), level: good|partial|missing}
      level: missing — camera not active; partial — active, 0..<good photos;
             good — active and >= good_photos photos.
    """
    covered_days = {d for d in (covered_days or set()) if d is not None}
    photo_counts = {d: c for d, c in (photo_counts or {}).items() if d is not None}

    all_days = covered_days | set(photo_counts)
    if not all_days:
        return {'months': [], 'total_photos': 0, 'active_camera_days': 0,
                'days_with_photos': 0, 'day_range': None, 'mode': mode}

    first, last = min(all_days), max(all_days)
    total_photos = sum(photo_counts.values())
    cal = calendar.Calendar(firstweekday=0)

    def _level(covered, photos):
        if not covered:
            return 'missing'
        return 'good' if photos >= good_photos else 'partial'

    if mode == 'aggregated':
        # Aggregate by (month, day) across all years.
        agg = {}  # (m, d) -> {'cov_years': set, 'photos': int, 'years': set}
        for d in covered_days:
            a = agg.setdefault((d.month, d.day),
                               {'cov_years': set(), 'photos': 0, 'years': set()})
            a['cov_years'].add(d.year)
            a['years'].add(d.year)
        for d, cnt in photo_counts.items():
            a = agg.setdefault((d.month, d.day),
                               {'cov_years': set(), 'photos': 0, 'years': set()})
            a['photos'] += cnt
            a['years'].add(d.year)
        months = []
        for m in range(1, 13):
            weeks = []
            for week in cal.monthdatescalendar(2000, m):  # 2000 is a leap year
                row = []
                for d in week:
                    if d.month != m:
                        row.append(None)
                        continue
                    a = agg.get((m, d.day))
                    covered = bool(a and a['cov_years'])
                    photos = a['photos'] if a else 0
                    row.append({'day': d.day, 'date': d, 'covered': covered,
                                'photos': photos,
                                'years': len(a['years']) if a else 0,
                                'level': _level(covered, photos)})
                weeks.append(row)
            months.append({'year': 2000, 'month': m, 'label': f'{m:02d}', 'weeks': weeks})
        _apply_coverage_intensity(months, lambda c: c['photos'], lambda c: c['covered'])
        return {
            'months': months, 'total_photos': total_photos,
            'active_camera_days': len(covered_days),
            'days_with_photos': len(photo_counts),
            'day_range': (first, last), 'mode': 'aggregated',
            'years': sorted({d.year for d in all_days}),
        }

    months = []
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        weeks = []
        for week in cal.monthdatescalendar(y, m):
            row = []
            for d in week:
                if d.month != m:
                    row.append(None)
                    continue
                covered = d in covered_days
                photos = photo_counts.get(d, 0)
                row.append({'day': d.day, 'date': d, 'covered': covered,
                            'photos': photos, 'level': _level(covered, photos)})
            weeks.append(row)
        months.append({'year': y, 'month': m, 'label': f'{y}-{m:02d}', 'weeks': weeks})
        m += 1
        if m > 12:
            m, y = 1, y + 1

    _apply_coverage_intensity(months, lambda c: c['photos'], lambda c: c['covered'])
    return {
        'months': months,
        'total_photos': total_photos,
        'active_camera_days': len(covered_days),
        'days_with_photos': len(photo_counts),
        'day_range': (first, last),
        'mode': 'all',
    }
