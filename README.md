# Summit Log

Automatic summit and mountain-pass detection for Strava activities.

Every time an activity lands on Strava, this service works out which named
summits and passes the track actually crossed, records them in a personal
logbook, and appends them to the activity description:

![A Strava activity with the detected passes appended to its description](docs/strava-description.png)

Self-hosted, one `docker compose up`, and every detection threshold is tunable
against your own data.

![Dashboard: totals, map of every summit and pass reached, recent activities](docs/dashboard.jpg)

Borderline detections are not silently dropped. Each one opens on a map with a
synchronised elevation profile — the dashed line is the summit's official
elevation, so the gap you are judging is visible rather than abstract:

![Verification modal: GPS track on a map above an elevation profile, with detection details and accept or reject buttons](docs/review-modal.jpg)

## Contents

- [How detection works](#how-detection-works)
- [Architecture](#architecture)
- [Getting started](#getting-started)
- [Operating it](#operating-it)
- [Re-tuning the thresholds](#re-tuning-the-thresholds)
- [Muting activities by sport type](#muting-activities-by-sport-type)
- [Known limitations](#known-limitations)
- [Development](#development)
- [Licence and attribution](#licence-and-attribution)

## How detection works

The hard part is not the plumbing, it is deciding what counts as *reaching* a
summit. A GPS point 25 metres from a peak proves nothing: the bypass trail
often runs that close, a hundred metres below the top.

A summit is recorded when **all three** conditions hold:

| Criterion | Default | Why it is there |
|---|---|---|
| Track-to-summit distance | ≤ 50 m | Measured **segment by segment**, not point by point. At 1 Hz a fast ski descent leaves ~15 m between samples, and a ridge traverse can cross a summit with no single sample close to it. |
| Highest point of the track nearby | ≥ summit elevation − 20 m | This is the criterion that separates the summit from the trail below it. |
| Time spent inside the radius | ≥ 30 s | Separates *stood on it* from *walked past it*. |

A **pass** is crossed, not summited: within 40 m and ±30 m of elevation, with no
dwell requirement.

Detections that miss exactly one condition are stored with
`confidence = 'review'`. They do **not** enter the logbook and are **never**
written to Strava — they exist so you can see whether the thresholds are wrong
for your hardware. A barometric altimeter reading 30 m low turns genuine
summits into near misses, and without seeing them you would never know.

Each one can be settled in the web UI, on a map with a synchronised elevation
profile (see [Operating it](#operating-it)).

### Reference data

Summits and passes come from OpenStreetMap: `natural=peak`, `natural=saddle`
and `mountain_pass=yes`. Only nodes carrying **both a name and an elevation**
are kept — without an elevation the altitude criterion cannot run at all, and
an unnamed point cannot appear in a logbook. Duplicates (same name within
150 m, a common OSM artefact) are deactivated, keeping the highest.

OSM has no prominence data, so minor bumps are not filtered out by prominence.
In practice the name-and-elevation requirement removes most of the noise; if
your area is still noisy, computing prominence from an SRTM/Copernicus DEM is
the natural next step.

## Architecture

```
Strava ──webhook──▶ api (FastAPI) ──▶ Redis (2 queues) ──▶ worker
                        │                                    │
                        │                            PostGIS │  (OSM peaks,
                        └──────── dashboard ─────────────────┘   GPS tracks)
```

1. **Webhook.** Strava allows exactly one subscription per application, so
   `owner_id` is the only routing key to the right athlete. The endpoint
   persists the raw event, pushes a job and returns 200 in milliseconds —
   Strava drops deliveries that take more than two seconds, and never replays
   them.
2. **Pre-filter.** The `summary_polyline` Strava hands out for free is tested
   against PostGIS. No POI within 600 m of the track? The activity is filed
   without downloading streams, saving two API calls. This is what makes a
   full-history backfill fit inside the daily quota.
3. **Analysis.** Otherwise `latlng` / `altitude` / `time` streams are fetched,
   the full track is stored, and detection runs vectorised in NumPy against
   the candidate POIs selected by a PostGIS `ST_DWithin` index scan.
4. **Writing back.** The block is appended to the Strava description after a
   single newline, anchored by a zero-width space (`U+200B`) — invisible to
   the reader, reliable to locate. The athlete's own text is never parsed,
   reformatted or touched.

### Why the full tracks are stored

Keeping every GPS track (as a `LineStringZ` plus a parallel time array) means
thresholds can be changed and **every activity re-analysed without spending a
single Strava API call**. That is the difference between thresholds you can
actually tune and thresholds you are stuck with.

### API budget

Strava's limits — 200 requests / 15 min and 2 000 / day — are **per
application**, not per athlete. The budget is counted in Redis and shared by
every worker:

- the real-time queue is drained before the backfill queue, so a webhook never
  waits behind a multi-hour history import;
- backfill jobs are additionally capped at a fraction of the daily budget
  (`BACKFILL_BUDGET_RATIO`), so a new athlete's history cannot starve the
  real-time path;
- a job that runs out of budget is requeued, not dropped;
- Strava's own `X-RateLimit-Usage` header ratchets the counter upwards, so
  calls made outside this process are accounted for.

Jobs are *moved* to a processing list rather than popped, and orphans are
recovered at startup: a worker killed mid-job (a deploy, a reboot) would
otherwise lose that job silently.

## Getting started

### 1. Create a Strava application

At [strava.com/settings/api](https://www.strava.com/settings/api): note the
`Client ID` and `Client Secret`, and set **Authorization Callback Domain** to
your bare domain — `summits.example.com`, with no scheme, no path, no trailing
slash. Anything else makes the OAuth redirect fail with
`redirect_uri invalid`.

### 2. Configure

```bash
cp .env.example .env
openssl rand -hex 32   # SESSION_SECRET
openssl rand -hex 16   # STRAVA_WEBHOOK_VERIFY_TOKEN, POSTGRES_PASSWORD
```

Required: `PUBLIC_BASE_URL`, `STRAVA_CLIENT_ID`, `STRAVA_CLIENT_SECRET`,
`ALLOWED_ATHLETE_IDS` (the numbers in the Strava profile URLs allowed to
connect), `SESSION_SECRET`, `POSTGRES_PASSWORD`.

Access is allowlist-based by design. Opening it to the public would mean
sharing one application-wide API quota between strangers, and becoming a data
controller for other people's activities.

### 3. Start

```bash
docker network create summit-proxy   # skip if PROXY_NETWORK already exists
docker compose up -d --build
```

The database schema is applied automatically at API startup.

### 4. Put it behind a reverse proxy

The `summit-app` container exposes port 8000 on `PROXY_NETWORK` and
`127.0.0.1:${APP_PORT}` for local debugging. Point your proxy at it and issue a
certificate. The webhook requires public, valid HTTPS — a self-signed
certificate will not do.

With nginx-proxy-manager: a proxy host for your domain, forwarding to
`summit-app` port `8000`, websockets on, Let's Encrypt certificate.

### 5. Import the reference data

```bash
docker compose run --rm importer
```

Regions are processed one at a time — downloaded, parsed, deleted — so peak
disk usage is the size of the largest single extract, not their sum. Widen
`OSM_REGIONS` as you travel:

```bash
docker compose run --rm importer python scripts/import_osm.py --regions europe/italy,europe/spain
docker compose run --rm importer python scripts/import_osm.py --regions planet   # ~80 GB transient
```

**After importing a new region, re-run the pre-filter.** Activities previously
filed as "no POI near track" are not revisited on their own, and since their
streams were never downloaded, `reprocess.py` cannot see them either:

```bash
docker compose exec worker python scripts/rescan.py --dry-run
docker compose exec worker python scripts/rescan.py
```

It replays the pre-filter against the stored summary polylines — free — and
queues only the activities that now have a summit nearby.

### 6. Subscribe to the webhook

Only once the domain answers over HTTPS: Strava calls the URL immediately to
validate it.

```bash
docker compose exec api python scripts/manage_webhook.py create
docker compose exec api python scripts/manage_webhook.py view
```

### 7. Connect

Open your domain and sign in with Strava. Grant `activity:write` if you want
descriptions updated — without it the logbook still works, and the feature is
switched off automatically rather than failing on every activity.

The full-history backfill starts on its own, in the background, throttled and
resumable.

## Operating it

```bash
# Is everything wired up? (database, PostGIS, detection rules)
docker compose exec api python scripts/selftest.py

# Allowlist management
docker compose exec api python scripts/allow.py list
docker compose exec api python scripts/allow.py add 1234567 --note "a friend"

# Re-analyse every stored track after a threshold change — zero API calls
docker compose exec worker python scripts/reprocess.py

# Re-run the pre-filter after importing a new region
docker compose exec worker python scripts/rescan.py

# Rewrite Strava descriptions after a format change, or after enabling
# description writing on an account whose history was already analysed
docker compose exec worker python scripts/sync_descriptions.py --dry-run
docker compose exec worker python scripts/sync_descriptions.py

# Health, queue depths, quota consumption
curl https://summits.example.com/statusz
```

`/statusz` returns 503 while no POI has been imported, and exposes queue depths
and Strava budget usage. **Point a monitor at it**: a refresh token that stops
working is silent otherwise — the service keeps answering while quietly
processing nothing.

### Settling borderline detections

The **Review** page lists every near miss. Each row opens a modal showing:

- the full GPS track on a map, with the detected points marked;
- an elevation profile underneath, with a dashed horizontal line at the
  summit's official elevation — the gap is the whole question;
- a cursor synchronised both ways: hovering the profile moves the marker on
  the map and reads out altitude and distance, and vice versa;
- three scales — 200 m and 500 m around the point, or the whole outing.

Accepting or rejecting a point immediately pushes the corrected block back to
the Strava description, so the logbook and Strava cannot drift apart.

### Missed webhooks

Strava never replays a lost event. Every `CATCHUP_INTERVAL_MIN` minutes the
worker re-reads each athlete's recent activities and picks up whatever an
outage dropped.

## Re-tuning the thresholds

Every threshold lives in `.env`. The workflow is:

1. Read the Review page. Group the near misses by which criterion they failed.
2. Adjust the relevant threshold in `.env` and restart the worker.
3. `docker compose exec worker python scripts/reprocess.py` — free, no API
   calls, because the tracks are stored.
4. Compare, and iterate.

A worked example: eight near misses within 50 m and above 30 s of dwell, all
reading 20–50 m below the summit, is not eight failed ascents — it is an
altimeter offset, and `PEAK_ALT_TOLERANCE_M` is too tight.

## Muting activities by sport type

Indoor rowing and weight training rarely deserve a slot in anyone's feed. Tick
the sport types you want muted in **Settings**, and matching activities are
hidden from the home feed the moment they arrive.

Two deliberate constraints:

- **Muting is not privacy.** `hide_from_home` is the only visibility control
  the Strava API exposes. A muted activity no longer surfaces in your
  followers' feeds, but it stays visible on your profile. Setting an activity
  to followers-only or private is not possible from a third-party application
  — the `UpdatableActivity` schema has no such field.
- **The rule fires once, on creation only.** Never on an edit, and never on an
  activity already marked as handled. Unmute something by hand and the rule
  will not quietly put it back — an application that keeps reversing your
  choices is worse than no rule at all.

Existing history is left alone; the rules apply going forward.

## Known limitations

- **Strava privacy zones** truncate the start and end of tracks, so a summit
  close to home can become undetectable. The service does not compensate and
  does not guess.
- **No prominence filtering.** OSM has no prominence data; see
  [Reference data](#reference-data).
- **Shared outings.** Two friends on the same hike produce two separate
  ascents; there is no notion of a shared outing.
- **Descriptions already published** are not removed when an account is
  deleted; revoke access from your Strava settings as well.
- **The web interface is in French.** Code, comments, configuration and this
  documentation are in English; the UI strings are not yet externalised.
- **Visibility cannot be changed via the API**, only muting; see
  [Muting activities by sport type](#muting-activities-by-sport-type).

## Development

```bash
python -m pytest tests -q                            # or: python tests/test_detection.py
docker compose exec api python scripts/selftest.py   # detection against real PostGIS
```

`tests/test_detection.py` covers the geometry and the description splicing
with no database. `scripts/selftest.py` inserts a synthetic summit and a
synthetic track, runs the real engine against the real database, and cleans up
after itself — run it after any change to the thresholds or the SQL.

Migrations are plain SQL files in `migrations/`, applied in filename order at
API startup and tracked in a `schema_migrations` table. The schema is small
enough that a reviewable SQL file beats a migration framework.

Layout:

```
app/detection/   geometry, detection rules, description block splicing
app/strava/      API client, OAuth, token refresh, shared rate-limit budget
app/routes/      webhook, OAuth callback, dashboard and JSON endpoints
app/tasks.py     job handlers
app/worker.py    queue loop and periodic catch-up
scripts/         one-shot operational tools
```

Issues and pull requests are welcome. Please run the tests, and keep the
detection rules explainable: a threshold that cannot be justified against real
near misses does not belong.

## Licence and attribution

MIT — see [LICENSE](LICENSE).

Summit and pass data © [OpenStreetMap](https://www.openstreetmap.org/copyright)
contributors, licensed under the ODbL. Activity data from Strava; deployments
must keep the "Powered by Strava" attribution shown in the interface, as
required by the [Strava API agreement](https://www.strava.com/legal/api).

This project is not affiliated with Strava.
