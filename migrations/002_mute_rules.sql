-- Per-athlete rules: activities of these sport types are muted (hidden from
-- the home feed) as soon as they arrive.
create table mute_rules (
    athlete_id bigint not null references users(athlete_id) on delete cascade,
    sport_type text   not null,
    created_at timestamptz not null default now(),
    primary key (athlete_id, sport_type)
);

-- Set once, when we mute an activity. Never cleared: if the athlete unmutes it
-- by hand afterwards, the rule must not silently undo their decision.
alter table activities add column muted_at timestamptz;
