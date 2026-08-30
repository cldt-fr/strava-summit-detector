create extension if not exists postgis;

create table users (
    athlete_id          bigint primary key,
    firstname           text,
    lastname            text,
    profile_url         text,
    access_token        text not null,
    refresh_token       text not null,
    expires_at          bigint not null,
    scopes              text,
    write_descriptions  boolean not null default true,
    -- pending | running | done | error
    backfill_state      text not null default 'pending',
    -- epoch seconds; the `before` cursor of the next page to fetch
    backfill_cursor     bigint,
    backfill_seen       integer not null default 0,
    backfill_error      text,
    deauthorized_at     timestamptz,
    created_at          timestamptz not null default now()
);

create table allowed_athletes (
    athlete_id bigint primary key,
    note       text,
    added_at   timestamptz not null default now()
);

-- Reference points of interest, imported from OpenStreetMap.
create table pois (
    id              bigserial primary key,
    osm_type        text   not null default 'node',
    osm_id          bigint not null,
    kind            text   not null check (kind in ('peak', 'pass')),
    name            text   not null,
    ele             double precision not null,
    geog            geography(Point, 4326) not null,
    -- Deduplication / noise filtering happens at import time.
    is_active       boolean not null default true,
    inactive_reason text,
    imported_at     timestamptz not null default now(),
    unique (osm_type, osm_id)
);
create index pois_geog_idx on pois using gist (geog) where is_active;
create index pois_name_idx on pois (lower(name));

create table activities (
    id               bigint primary key,
    athlete_id       bigint not null references users(athlete_id) on delete cascade,
    name             text,
    sport_type       text,
    start_date       timestamptz,
    distance_m       double precision,
    elev_gain_m      double precision,
    -- Strava's summary polyline, used for the dashboard map and for the
    -- cheap pre-filter that avoids fetching streams for flat activities.
    polyline         text,
    -- pending | done | skipped | error
    status           text not null default 'pending',
    status_detail    text,
    processed_at     timestamptz,
    -- Exact text of the block we last wrote into the Strava description, so we
    -- can tell our own edit apart from the athlete's.
    description_block text,
    created_at       timestamptz not null default now()
);
create index activities_athlete_idx on activities (athlete_id, start_date desc);

-- Full GPS track, kept so thresholds can be re-tuned and every activity
-- re-analysed offline without spending a single Strava API call.
create table activity_tracks (
    activity_id bigint primary key references activities(id) on delete cascade,
    -- One vertex per stream sample, Z = altitude in metres. Index-aligned with `times`.
    geom        geometry(LineStringZ, 4326) not null,
    -- Seconds elapsed since activity start, one entry per vertex.
    times       integer[] not null,
    has_altitude boolean not null default true
);

create table ascents (
    id             bigserial primary key,
    athlete_id     bigint not null references users(athlete_id) on delete cascade,
    poi_id         bigint not null references pois(id) on delete cascade,
    activity_id    bigint not null references activities(id) on delete cascade,
    reached_at     timestamptz,
    min_distance_m double precision,
    alt_delta_m    double precision,   -- track high point minus POI elevation
    dwell_s        double precision,
    -- confirmed: passed every threshold. review: near miss, kept for tuning,
    -- excluded from the logbook and from the Strava description.
    confidence     text not null default 'confirmed',
    -- auto | accepted | rejected  (manual override from the dashboard)
    verdict        text not null default 'auto',
    created_at     timestamptz not null default now(),
    unique (activity_id, poi_id)
);
create index ascents_athlete_idx on ascents (athlete_id, poi_id);
create index ascents_activity_idx on ascents (activity_id);

-- Raw webhook events, kept for debugging and replay.
create table webhook_events (
    id          bigserial primary key,
    received_at timestamptz not null default now(),
    object_type text,
    object_id   bigint,
    aspect_type text,
    owner_id    bigint,
    payload     jsonb not null
);
create index webhook_events_recv_idx on webhook_events (received_at desc);
