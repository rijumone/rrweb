-- Moves recordings from legacy_sessions (one ever-growing JSON array per
-- browser) into the new layout: one `sessions` row per visit and the events in
-- append-only `session_events` batches.
--
-- A browser's recording is split into a new visit where rrweb starts a fresh
-- page (Meta event, type 4) after more than :gap_ms of silence, the same rule
-- the backend uses for live traffic. The first visit keeps the legacy id, so
-- old links still resolve; later ones get "<legacy id>-2", "-3", ...
--
-- Safe to re-run: legacy sessions whose id already exists in `sessions` are
-- skipped. Runs in one transaction and aborts if any event count differs.

\set ON_ERROR_STOP on
\if :{?gap_ms}
\else
  \set gap_ms 1800000
\endif

BEGIN;

CREATE TEMP TABLE legacy_events ON COMMIT DROP AS
SELECT s.id AS legacy_id,
       t.ord,
       t.ev,
       (t.ev->>'type')::int                AS typ,
       (t.ev->>'timestamp')::numeric::bigint AS ts
FROM legacy_sessions s
CROSS JOIN LATERAL json_array_elements(
    CASE WHEN json_typeof(s.events) = 'array' THEN s.events ELSE '[]'::json END
) WITH ORDINALITY AS t(ev, ord)
WHERE NOT EXISTS (SELECT 1 FROM sessions x WHERE x.id = s.id);

CREATE TEMP TABLE legacy_visit_events ON COMMIT DROP AS
SELECT legacy_id, ord, ev, typ, ts, visit_no,
       CASE WHEN visit_no = 1 THEN legacy_id ELSE legacy_id || '-' || visit_no END AS vid
FROM (
    SELECT *,
           sum(CASE WHEN ord = 1 OR (typ = 4 AND ts - prev_ts > :gap_ms) THEN 1 ELSE 0 END)
               OVER (PARTITION BY legacy_id ORDER BY ord) AS visit_no
    FROM (
        SELECT *, lag(ts) OVER (PARTITION BY legacy_id ORDER BY ord) AS prev_ts
        FROM legacy_events
    ) a
) b;

-- One sessions row per visit.
INSERT INTO sessions (id, client_session_id, site_id, domain, user_agent, path,
                      created_at, last_event_ts, event_count)
SELECT v.vid,
       s.id,
       s.site_id,
       s.domain,
       s.user_agent,
       CASE WHEN v.visit_no = 1 THEN s.path
            ELSE coalesce(nullif(split_part(regexp_replace(v.href, '^[a-z]+://[^/]+', ''), '?', 1), ''), s.path)
       END,
       CASE WHEN v.visit_no = 1 OR v.first_ts IS NULL THEN s.created_at
            ELSE to_timestamp(v.first_ts / 1000.0) AT TIME ZONE 'UTC'
       END,
       v.last_ts,
       v.n
FROM (
    SELECT legacy_id, visit_no, vid,
           min(ts) AS first_ts,
           max(ts) AS last_ts,
           count(*) AS n,
           (array_agg(ev->'data'->>'href' ORDER BY ord) FILTER (WHERE typ = 4))[1] AS href
    FROM legacy_visit_events
    GROUP BY legacy_id, visit_no, vid
) v
JOIN legacy_sessions s ON s.id = v.legacy_id;

-- Legacy sessions with no events still get a (empty) row.
INSERT INTO sessions (id, client_session_id, site_id, domain, user_agent, path,
                      created_at, last_event_ts, event_count)
SELECT s.id, s.id, s.site_id, s.domain, s.user_agent, s.path, s.created_at, NULL, 0
FROM legacy_sessions s
WHERE CASE WHEN json_typeof(s.events) = 'array' THEN json_array_length(s.events) ELSE 0 END = 0
  AND NOT EXISTS (SELECT 1 FROM sessions x WHERE x.id = s.id);

-- Events, in order, in batches of up to 500.
INSERT INTO session_events (session_id, received_at, events)
SELECT vid,
       to_timestamp(min(ts) / 1000.0) AT TIME ZONE 'UTC',
       json_agg(ev ORDER BY ord)
FROM (
    SELECT *, (row_number() OVER (PARTITION BY vid ORDER BY ord) - 1) / 500 AS chunk
    FROM legacy_visit_events
) c
GROUP BY vid, chunk
ORDER BY vid, chunk;

DO $$
DECLARE
    legacy_n   bigint;
    migrated_n bigint;
    sessions_n bigint;
    visits_n   bigint;
BEGIN
    SELECT count(*), count(DISTINCT legacy_id) INTO legacy_n, sessions_n FROM legacy_events;
    SELECT count(DISTINCT vid) INTO visits_n FROM legacy_visit_events;
    SELECT coalesce(sum(json_array_length(e.events)), 0) INTO migrated_n
    FROM session_events e
    WHERE e.session_id IN (SELECT DISTINCT vid FROM legacy_visit_events);

    IF legacy_n <> migrated_n THEN
        RAISE EXCEPTION 'event count mismatch: % legacy vs % migrated, rolling back', legacy_n, migrated_n;
    END IF;
    RAISE NOTICE 'migrated % events from % legacy sessions into % visits', legacy_n, sessions_n, visits_n;
END $$;

COMMIT;
