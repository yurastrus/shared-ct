# shared-ct

A reusable Flask blueprint for camera trap–based wildlife monitoring. It handles the full workflow from photo upload to species identification, analytics, and data export. Designed to run as a Git submodule inside a host Flask application (see [biomon](https://github.com/yurastrus/biomon)).

## Architecture

The module is a self-contained Flask blueprint registered at `/<lang>/camera-traps`. It owns its own PostgreSQL database (`ct_db`), SQLAlchemy session, and all templates and static assets.

```
shared-ct/
├── __init__.py              ← Blueprint definition and database init hook
├── models.py                ← 27 SQLAlchemy ORM models (ct_db)
├── routes.py                ← 52 Flask endpoints
├── database.py              ← Engine and scoped-session singletons
├── decorators.py            ← @role_required (viewer → manager → admin)
├── forms.py                 ← WTForms: UploadForm, IdentificationForm
├── utils.py                 ← Photo processing, consensus calculation
├── fast_upload.py           ← Async grouping for large batches (10 k–100 k+)
├── background_tasks.py      ← Scheduled cleanup and batch statistics
├── cleanup.py               ← Two-phase orphan cleanup (analyse → execute)
├── data_export.py           ← Occurrence data export with QC filters
├── analytics_calculator.py  ← Monthly activity and yearly trends (background)
├── daily_analytics.py       ← Activity curves (scipy KDE), overlap matrix
├── service_analytics.py     ← Per-location statistics (LocationStats)
├── ai_runner.py             ← AI model registry, queue, feature-flag helpers
├── classification_import.py ← Import external DeepFaune CSV results
├── deployment_import.py     ← Idempotent Excel import for deployments
├── notifications.py         ← Email reminders to verifiers
├── templates/               ← 24 Jinja2 templates
└── static/                  ← JS, CSS, images for the module
```

### Database

The module uses a dedicated PostgreSQL database configured via the `CT_DATABASE_URL` environment variable:

| Env var | Database | Managed by |
|---|---|---|
| `CT_DATABASE_URL` | `ct_db` | `models.py` (`Base.metadata.create_all`) |

The engine and session are initialised once at app startup via `init_ct_database()`, called from `__init__.py`. A scoped session (`get_ct_session()`) is used by routes; `data_export.py` uses `engine.connect()` directly for bulk reads.

### Role hierarchy

Access control is enforced by the `@role_required` decorator. Higher roles inherit all permissions of lower ones:

```
admin
└── manager → ct_verifier, analyst, viewer
    ├── ct_verifier → viewer
    └── analyst     → ct_verifier, viewer
```

### Manager rights are per institution (since 2026-10-27)

The `manager` role only opens the manager pages. *Where* someone manages is a
per-institution flag in the host (`can_manage_ct` in biomon's
`user_institutions`). Every manager action asks `access.manage_institution_ids`
(or `routes._user_can_manage_location` for one location), never
`allowed_institution_ids`, which means "can see". A host without the method
(e.g. `/var/www/myproject`) falls back to the old meaning: a manager manages
everything they can see.

## Database models

### Core tables

| Model | Purpose |
|---|---|
| `Location` | Camera trap site: name, coordinates, biotopes, visibility level |
| `Deployment` | Active camera season at a location: dates, camera ID, 22 QC flags |
| `Observation` | Photo series: start/end time, consensus result, flagged status |
| `Photo` | Individual photo: capture time, status, upload batch link |
| `Species` | Taxonomy: scientific name, Ukrainian/English common names, kingdom→genus |
| `Identification` | User's species vote on an observation: species, quantity, behaviours |
| `BehaviorType` | Bilingual behaviour tags |
| `UploadBatch` | Batch metadata: status, total files, processed files |

### Reference and lookup tables

| Model | Purpose |
|---|---|
| `Biotope` | Habitat type (bilingual) |
| `BatteryType` | Battery type with `is_rechargeable` flag (bilingual) |
| `VisitPurpose` | Service visit reason (bilingual) |
| `UserProfile` | Per-user CT stats: identification count, accuracy score |

### Analytics tables (background-populated)

| Model | Purpose |
|---|---|
| `LocationMonthlyActivity` | Species × location × year × month (detection count, trap days) |
| `SpeciesYearlyTrend` | Annual trend + CI per scope (global / institution / ecoregion) |
| `LocationStats` | Per-location totals: photos, species, observation counts by type |
| `CalculationLog` | Status tracker (idle / running / completed / failed) for async jobs |

### Service tables

| Model | Purpose |
|---|---|
| `ServiceVisit` | Maintenance log: location, user, datetime, purpose, battery, SD card |
| `LocationMergeLog` | Audit log for location merges |

### AI classification tables (optional)

| Model | Purpose |
|---|---|
| `AIModel` | Registry: name, version, config, active flag, level |
| `AIModelLevel` | Detector ensemble level (code: `DF` / `MDS` / `DF+MDS` / `MDR`, accuracy rank) |
| `AIPrediction` | Per-photo prediction: label, score, bounding box, `was_correct` |
| `AILabelMap` | Raw classifier label → `species_id` mapping (editable at runtime) |
| `AIRunQueue` | Manual AI run requests: n observations, status, duration |

### Cleanup and association tables

| Table | Purpose |
|---|---|
| `CleanupLog` | Audit log for orphan-cleanup operations (analysis and execution phases) |
| `identification_behaviors` | Identification ↔ BehaviorType (M2M) |
| `location_biotopes` | Location ↔ Biotope (M2M) |
| `location_institutions` | Location ↔ Institution (cross-db, no FK) |

## Flask routes

All routes are prefixed with `/<lang>/camera-traps`. `<lang>` is a two-letter locale code (`uk` or `en`).

### Navigation and dashboard

| Method | Path | Description |
|---|---|---|
| `GET` | `/` | Module overview (card hub) |
| `GET` | `/dashboard` | Main dashboard: pending observations, summary stats |
| `GET` | `/ct-static/<filename>` | Serve module static files |

### Photo upload

| Method | Path | Description |
|---|---|---|
| `GET` | `/upload` | Upload form |
| `POST` | `/upload` | Submit upload form |
| `GET` | `/upload-fast` | Fast async upload UI (for large batches) |
| `POST` | `/api/create-batch` | Create a new upload batch |
| `POST` | `/upload/process-single` | Process one photo (called by the JS pool) |
| `POST` | `/api/finalize-batch` | Synchronous batch grouping |
| `POST` | `/api/finalize-batch-async` | Start background grouping (202) |
| `GET` | `/api/batch-status/<id>` | Poll grouping status |
| `GET` | `/api/batch/<id>/uploaded-files` | List uploaded files (for resumable upload) |

### Identification and review

| Method | Path | Description |
|---|---|---|
| `GET` | `/identify` | List of pending observation series |
| `GET` | `/api/identify/ai-species` | Filter observations by AI prediction |
| `POST` | `/api/submit-identification` | Submit a species vote |
| `GET` | `/api/next-observation-for-identification` | Fetch the next pending series |
| `POST` | `/observation/<id>/flag` | Flag a series for re-review |
| `POST` | `/observation/<id>/unflag` | Unflag a series |
| `POST` | `/observation/<id>/return` | Admin: put a series back into the identification queue (see below) |
| `POST` | `/admin/flagged/return-selected` | Admin: the same for the ticked series of the list (`obs_ids`, repeated) |

The identification view and the photo viewer (`/photo/<photo_id>`) each include a client-side colour-invert toggle (☀ button). State persists across photo navigation via `sessionStorage`.

### Photos and gallery

| Method | Path | Description |
|---|---|---|
| `GET` | `/photo/<photo_id>` | Single photo detail |
| `GET` | `/observation/<obs_id>/photo/<index>` | Photo by index within a series |
| `GET` | `/gallery` | Photo gallery: `mode=favorites` (default) or `mode=all` (every closed series whose photos are on disk), filters `scope`, `date_from`, `date_to`, `species_id` |
| `GET` | `/api/gallery/species` | Species options with series counts for the same filters |
| `GET` | `/thumbnails/<path>` | Serve cached thumbnails |
| `GET` | `/photos/raw/<path>` | Serve original images |

### Analytics and data

| Method | Path | Description |
|---|---|---|
| `GET` | `/analysis/species-dashboard` | Species-level trends and heatmaps |
| `GET` | `/analysis/species-detailed` | Per-species detail page |
| `GET` | `/analysis/comparison` | Multi-species comparison |
| `GET` | `/analysis/behavior` | Behaviour tag analysis |
| `GET` | `/analysis/daily-activity` | Daily activity curves (KDE) |
| `GET` | `/analysis/activity-heatmap` | 24 h × 12-month activity heatmap per species |
| `GET` | `/api/stats/activity-heatmap` | Heatmap data (JSON) |
| `GET` | `/data-export` | Occurrence data export with QC filters |
| `GET` | `/data-quality` | QC metrics and deployment health |
| `POST` | `/api/stats/top-species` | Species list with detection counts |
| `POST` | `/api/stats/locations` | Per-location statistics |
| `POST` | `/api/stats/species-dynamics` | Time-series detection data |
| `POST` | `/api/stats/comparison` | Comparison dataset |
| `POST` | `/api/stats/distribution-map` | Geographic distribution |
| `POST` | `/api/stats/daily-activity` | Daily activity raw data |
| `POST` | `/api/data-preview` | Export preview |
| `POST` | `/api/data-download` | Export download |
| `POST` | `/api/run-stats-calculation` | Trigger per-location stats recalculation |

### Location and deployment management

| Method | Path | Description |
|---|---|---|
| `GET` | `/manage-locations` | Location CRUD page |
| `GET` | `/manage-deployments` | Deployment CRUD page |
| `GET` | `/location/<id>/coverage` | Temporal coverage chart |
| `POST` | `/api/location/<id>` | Location detail (JSON) |
| `POST` | `/api/update-location/<id>` | Update location |
| `POST` | `/api/location/create` | Create location |
| `POST` | `/api/deployment/<id>` | Deployment detail (JSON) |
| `POST` | `/api/update-deployment/<id>` | Update deployment |
| `POST` | `/api/deployment/create` | Create deployment |
| `POST` | `/api/deployment/<id>/delete` | Delete deployment |
| `GET` | `/export-deployments` | Export deployments as CSV |

### Service log

| Method | Path | Description |
|---|---|---|
| `GET` | `/service-log` | Maintenance visit log |
| `POST` | `/api/locations-with-status` | Locations with last service date |
| `POST` | `/api/location/<id>/service-history` | Visit timeline for a location |
| `POST` | `/api/service-log/create` | Record a new visit |
| `POST` | `/api/service-visit/<id>/update` | Update a visit record |

### Import

| Method | Path | Description |
|---|---|---|
| `GET` | `/import-classification` | Import external classification results (CSV) |
| `POST` | `/import-classification/preview` | Preview import |
| `POST` | `/import-classification/run` | Execute import |

### Admin

| Method | Path | Description |
|---|---|---|
| `GET` | `/admin` | Admin panel (cleanup, analytics, AI queue) |
| `POST` | `/admin/ai/run` | Queue an AI classification run |
| `GET` | `/admin/ai/accuracy` | AI accuracy per species |
| `GET` | `/admin/flagged` | Flagged series list |
| `POST` | `/admin/cleanup/analyze` | Dry-run orphan cleanup |
| `POST` | `/admin/cleanup/execute/<id>` | Execute orphan cleanup |
| `GET` | `/admin/cleanup/task/<id>` | Cleanup task status |
| `POST` | `/admin/run-analytics` | Trigger analytics recalculation |
| `GET` | `/admin/analytics/status` | Analytics job status |
| `POST` | `/admin/recalculate-consensus` | Re-run consensus calculation |

## Translations / i18n

The module ships an autonomous Babel domain — `camera_traps` — independent of the host application's `messages` domain.

| Item | Value |
|---|---|
| Domain name | `camera_traps` |
| Catalog files | `translations/<locale>/LC_MESSAGES/camera_traps.po/.mo` |
| Extraction config | `babel.cfg` (covers this directory only) |
| Runtime lookup | `domain.py` — `flask_babel.Domain`; falls back to the host `messages` domain when a string is not found |

The blueprint's `__init__.py` injects `_` / `gettext` / `ngettext` into every template via a context processor, so templates use the standard `{{ _('…') }}` syntax without changes.

To update translations (run from the **biomon repo root**):

```bash
# 1. Extract
venv/Scripts/pybabel extract -F app/camera_traps/babel.cfg -k _l -k lazy_gettext -D camera_traps -o app/camera_traps/messages.pot .

# 2. Merge
venv/Scripts/pybabel update -i app/camera_traps/messages.pot -d app/camera_traps/translations -D camera_traps

# 3. Translate new msgstr in translations/en/LC_MESSAGES/camera_traps.po and remove #, fuzzy markers.
#    The uk catalog needs no changes (msgids are already in Ukrainian).

# 4. Compile (-f required)
venv/Scripts/pybabel compile -f -d app/camera_traps/translations -D camera_traps
```

Replace `venv/Scripts/` with `venv/bin/` on Linux.

## Field service plan

`/<lang>/camera-traps/service-plan` shows the service map and a visit list
with institution and status filters, navigation, coordinate copying and KML
export. It uses the service map's existing thresholds (180/300 days or an
estimated 5,000/10,000 photos), plus the deployment end date when earlier.
An explicit non-operational visit is flagged for follow-up. Photo counts
are estimates based on historical location statistics. Equipment details
come from deployment and visit records, with battery and SD replacement
dates carried through routine visits. CT does not estimate remaining battery
days or SD capacity from these records.

### Integrating CT and PAM service plans

The host can concatenate rows from `camera_traps.service_plan.load_service_plan`
and `pam.routes.load_pam_service_plan` using the same reporting date. The CT
loader takes a CT SQLAlchemy session owned by the caller. Pass each module's
manager institution IDs independently, an empty list for no scope, or
`None` for an authorized administrator. The host must resolve permissions
before calling the loaders.

Both return JSON-serializable rows. Use `key` (`ct:<id>` or `pam:<id>`) for
selection and `module` for display and module-specific detail. `id` is the
module's local location ID, `inst_ids` contains main-app institution IDs,
coordinates are decimal degrees, and `visit_by_iso` is a nullable ISO date
for sorting. The shared statuses are `ok`, `warning`, `critical`, `overdue`,
`stopped`, `removed`, `inactive`, `no_log` and `unknown`. Dates formatted
for display use `DD.MM.YYYY`. Optional equipment fields may be null. The
`last_recording` field holds the latest photo date for CT and the recording
date reported by the forecast for PAM.

## Integration with biomon

This repository is used as a Git submodule inside [biomon](https://github.com/yurastrus/biomon) at `app/camera_traps/`. The host application registers the blueprint and provides:

- **Auth and roles** — `current_user`, role checks, and `User` / `Institution` from the main database.
- **Extensions** — the `Mail` instance used by `notifications.py` comes from the host app's `extensions.py`.
- **Environment variables** — `CT_DATABASE_URL` and `CAMERA_TRAP_UPLOAD_PATH` are read from the host's `.env`.
- **Templates** — `ct_base.html` extends the host app's `base.html`.

For full installation steps, environment variable reference, and deployment instructions, see the [biomon README](https://github.com/yurastrus/biomon#readme).

## Downloadable report (Beta, since 2026-12-01)

`/<lang>/camera-traps/report` builds a DOCX for one institution and a year or
any dates: overview and counting rules, effort map and table, species table
with Red Data Book of Ukraine status, RDBU table, one map per main species,
seasonal and diel charts.

- **Access**, the same rule as in the PAM report: analysts, managers and admins
  (`REPORT_MIN_ROLE` in `report_routes.py`; admin only before). Below admin the
  institutions offered are those the user has camera-trap access to
  (`access.allowed_institution_ids`), checked again when the job starts.
  Coordinates, on the preview map and in the DOCX, are exact only for an admin
  and a manager of that institution, shifted by 100 m for the rest.
- `report_figures.py`: every map and chart, an identical copy of the PAM file
  (see `REPORT_FORMAT.md`, "Figures").
- `report_kit.py`: territory boundaries from the host's `geodata` database
  (optional; partner layers first, then the DZK register by name), KML/KMZ
  upload (one report only), maps on OSM tiles fetched by the server (cache in
  `instance/report_tiles`, white background offline, `REPORT_BASEMAP=False`
  turns tiles off), DOCX writer, file-based job store (`instance/ct_reports`).
- `report_ct.py`: numbers from `gap_analysis.fetch_gap_data` (record =
  species-location-day of verified series, consensus species; camera-day by
  the coverage-calendar rule), so they agree with the gap-analysis page.
- The PAM module has its own independent copy (`shared-pam report_kit.py`).
- Needs `python-docx`, `matplotlib`, `shapely`, `Pillow`, `requests`.

## Blurred location coordinates (since 2026-12-07)

A camera's exact position on a public map invites theft, so every location
carries a second point, `latitude_public` / `longitude_public`: the true point
moved exactly `BLUR_DISTANCE_M` (100 m) in a random direction. Logic in
`coord_privacy.py`.

- **Stored, not drawn per request.** A ct_db trigger
  (`ct_blur_location_coords`) fills the point on INSERT and draws a new one
  only when `latitude`/`longitude` change. An edit of the public columns alone
  is ignored; setting them to NULL makes the trigger draw again. Every write
  path is covered, myproject included.
- **Exact** for an admin and for a person who manages an institution the
  location belongs to (`access.manage_institution_ids`). **Shifted** for
  everyone else: anonymous visitors, verifiers, managers of other
  institutions. Public locations are no exception.
- **Shifted where shown:** dashboard map (`/api/stats/locations`), species
  distribution map, `/api/location/<id>`, gap-analysis points. Manager pages
  (upload, locations, deployments, service plan) list managed locations only,
  so they stay exact. The data download (DwC) is exact: it is limited to the
  institutions the person may export from.
- **Analytics stay exact:** grid cells, kernels, distances use the true point;
  only what reaches the browser is shifted (`CoordView` per request).
- A missing shifted point falls back to 2 decimals (~1 km), never the exact one.
- Changing the distance: edit `BLUR_DISTANCE_M`, then
  `python -m scripts.init_coord_blur --apply --recompute` (in biomon). Anyone
  who saved the old points can intersect two circles, so change it rarely.

**Deploy:** `scripts.init_coord_blur --apply` BEFORE the code (the model
declares the columns), then this submodule → pointers in biomon and myproject.
Until myproject has the code it still shows exact points.

### Photos linked by id (since 2026-12-07)

Stored files are named `<lat>_<lon>_<time>_<batch>_NN.JPG` (unchanged, also
for new uploads), so a URL with that name gives the exact point away. Pages and
JSON link photos as `/<lang>/camera-traps/photo-file/<id>/<thumb|raw>`
(`photo_thumb_url`, `photo_raw_url` in routes.py; same visibility check, raw
falls back to the thumbnail). The by-name routes `/thumbnails/<name>` and
`/photos/raw/<name>` answer only admins and managers (404 for everyone else).
Never put `system_filename` into a template or a JSON response.

## Camtrap DP export (since 2026-12-14)

The data export page has a second download next to the Darwin Core CSV:
**Camtrap DP** ([TDWG standard](https://camtrap-dp.tdwg.org/), v1.0.2), a zip with
`datapackage.json`, `deployments.csv`, `media.csv` and `observations.csv`. Readers:
the `camtrapdp` R package, camtrapR, the GBIF IPT. Route
`GET /<lang>/camera-traps/api/data-download-camtrap-dp`, code in `camtrap_dp.py`.

- **Same records as Darwin Core.** Observations come from
  `get_ct_occurrence_data(..., return_rows=True)`, so filters, consensus modes and
  access rights are shared. Aggregation is ignored: one event = one series
  (`observationLevel = event`, `eventID` = series id, `observationID` =
  `<series>_<species>`). `observationTags` carries `verification:human_consensus |
  human_agreed_pending | human_conflict | ai`.
- **Deployments = effort.** A series goes to the deployment of its location whose
  date range holds it (shortest range, then latest start, then lowest id, when they
  overlap). Series outside every deployment are grouped per location into inferred
  deployments (new one after a gap > 15 days, as in the coverage calendar), tagged
  `source:inferredFromMedia`; their range is first to last photo, a lower bound.
  Deployment ranges use all series in scope, not only exported ones, so a species
  filter does not shrink effort. Real deployments are clipped to the export period
  and widened to cover their own photos.
- **Time.** Camera clocks are stored as wall-clock values labelled UTC; they are
  written with the offset of `CAMERA_TRAP_CONFIG['CAMTRAP_DP_TIMEZONE']` (default
  Europe/Kyiv, DST-aware). Identification times are real instants, written in UTC.
- **Pseudo-species** (negative ids) become real taxa where ct_db knows one (Canid →
  Canidae, family); domestic groups get species names (Capra hircus...). Empty →
  `blank`, human → `human`, car/motorbike/quadbike → `vehicle`, not identifiable →
  `unknown`. Male/Female/Juvenile tags fill `sex`/`lifeStage` only for single animals;
  "Photo traps maintenance" sets `cameraSetupType = setup`.
- **Media** point to `/photo-file/<id>/raw` (login needed, `filePublic = false`).
  Stored file names (with coordinates) are never written. Photos of a series whose
  clock was corrected after upload are moved with it (`mediaComments` says so).
- **Metadata** (title, project, sampling design, data and media licences) come from
  the form; the contact is the exporting user, rights holders the selected
  institutions.
- **Check on real data (read only):** `venv/Scripts/python -m scripts.preview_camtrap_dp
  <institution_id|all> <start> <end> [export_mode] [filter_type]`, then
  `frictionless validate datapackage.json` on the unzipped package. UI harness:
  `scripts/camtrap_dp_ui_harness.py` (port 5087, `/__login`).
- **Size:** the whole archive (Dec 2026: 989 deployments, 888k media, 149k
  observations) is a 16 MB zip and took ~2 min over an SSH tunnel; single
  institutions take seconds.

## Deployment photos on service visits (since 2026-12-15)

Any service visit, whatever its purpose, can carry up to 10 photos of the spot
and the device, so a person who did not install it can find it. Code:
`deployment_photos.py` (storage, image processing, SQL) and
`static/js/visit_photos.js` (thumbnails, viewer, uploads). The other module
keeps its own copy of both (submodules never import each other).

- **Table** `service_visit_photos` (FK to `service_visits` ON DELETE CASCADE),
  created by `scripts.init_deployment_photos` in the host app. Without it the
  pages show no photos and the upload routes answer 503 (re-checked every minute).
- **Files**: `<DEPLOYMENT_PHOTOS_PATH>/camera_traps/<location_id>/<visit_id>/<key>.jpg`
  plus `<key>_thumb.jpg`. Without the config key the root sits next to the
  module's data folder (`<volume>/deployment_photos`).
- Every upload is re-encoded: orientation applied, at most 2048 px, no EXIF
  (phone photos carry GPS). The browser shrinks it first to save the field signal.
- **Rights**: adding and deleting as editing the visit (author or admin);
  viewing for managers of the location and admins (the photos show the exact spot).
- Routes: `POST /<lang>/camera-traps/api/service-visit/<id>/photos`, `POST /<lang>/camera-traps/api/service-visit-photo/<id>/delete`,
  `GET /<lang>/camera-traps/service-visit-photo/<id>/<thumb|full>`. The create route returns `visit_id`.
- The service plan rows carry `photos` (newest 8 of the location, newest visit first).

## Coordinate quality of locations (since 2026-12-17)

Every location carries `coordinate_uncertainty_m` (whole metres, > 0) and
`coordinate_category` (`exact` or `territory_centroid`); `coord_quality.py`
holds the rule, `scripts/init_coord_quality.py` the DDL. All locations that
existed before got **20 m and `exact`**, the value the exports always wrote,
so every filter passes them and no result changed.

**Why.** Photo sets from national parks often come without camera positions.
They can still feed trends, diel activity, seasons and institution totals,
where only the institution matters, but must stay out of anything placed by
the point.

**Rule.** A location is used where position matters only when
`coordinate_category = 'exact'` AND `coordinate_uncertainty_m <= limit`
(`is_precise` / `precise_sql`). The limit is a quarter of the spatial unit,
not the unit itself, because a centroid can sit far from the real camera:
`SPATIAL_MAX_UNCERTAINTY_M` = 1 km / 4 = 250 m.

| Reader | Limit |
| --- | --- |
| gap page (grid, kernel, cell, biotopes) and the SDM atlas on top of it | 250 m (`fetch_gap_data(max_uncertainty_m=)`) |
| dashboard location map (`/api/stats/locations`), species map (`/api/stats/distribution-map`) | 250 m |
| biotope auto-assignment | the sampling radius (100 m) |
| SDM `read_camera_locations` (shared-sdm, literal copy of the rule) | 250 m |
| DOCX report | totals keep every location; maps skip imprecise ones; the effort table marks centroids with `≈` |
| DwC CSV, Camtrap DP | every location, uncertainty from the column; centroids get their own `georeferenceSources` text, column set unchanged |
| trends, diel activity, seasons, consensus, GBIF study area | every location (unchanged) |

**Territory centroids.** `territory_centroids` (ct_db) holds one point per
institution territory or per isolated part of it, built from the boundaries in
geodata by `scripts/build_territory_centroids.py` (dry run by default): parts =
polygons closer than 5 km merged, slivers under 1 km² skipped; point = centroid
if inside the part, else the nearest point of the part; uncertainty = distance
to the farthest point of the part, rounded up to 100 m. Institutions without a
boundary in geodata (projects, steppe reserves) have none. Locations copy the
values when created and never reference the row, so a rebuild moves nothing.

**Forms.** `/upload-fast`, `/upload-video` (new place) and `/manage-locations`
(create and edit) carry `_coord_quality_fields.html` + `static/js/coord_quality.js`:
presets (smartphone 20 m, handheld GPS 10 m, map 50 m), manual whole metres, or
"camera position unknown: centre of the territory". For a centroid the server
takes latitude, longitude and uncertainty from the table, never from the
browser, and checks that the centroid belongs to the location's institution.
The duplicate-point check (409) applies only to `exact` points: several cameras
of one territory hang on the same centroid, one location per camera, so camera
days are not merged. Old clients that send no quality keys keep 20 m / exact.
The legacy `/upload` page has no block and creates 20 m / exact locations.

**Deploy.** `scripts.init_coord_quality --apply` BEFORE the code (the model
declares the columns); then `scripts.build_territory_centroids --apply`;
then shared-ct, shared-pam, shared-sdm pointers in biomon and myproject.
Check on a schema-only copy of prod: `scripts.check_coord_quality_schema`.

## License: GNU AGPL-3.0

Copyright (C) 2025–2026 Iurii Strus.

This program is free software: you can redistribute it and/or modify it under
the terms of the **GNU Affero General Public License, version 3** as published
by the Free Software Foundation. See the [LICENSE](LICENSE) file for the full
text (`SPDX-License-Identifier: AGPL-3.0-only`).

Because this is an AGPL-licensed network application: if you run a modified
version of this module on a server and let users interact with it over a
network, you must also make the complete corresponding source code of your
modified version available to those users (AGPL §13).

## Returning a series for identification

A verifier flags a wrongly identified series (on `/identify` or in the gallery); an admin presses ↻ on
`/admin/flagged`. `utils.return_for_identification` reopens it, removes the flag and sets
`observations.min_voters` = people who voted + people behind the leading species + 1
(`consensus.voters_to_outvote`). Votes are kept. Pages rank species by head count, so that is the smallest
number at which the newcomers can outvote the old answer; until then `closing_decision` keeps the series open,
afterwards the usual closing rule decides. Archived series (photos deleted) cannot be returned.
Column: `min_voters INTEGER NULL`; the model declares it, so add it before deploying the code.
