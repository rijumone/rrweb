-- Holding table for rows from the old single-blob `sessions` table.
-- Same columns as the old table; import_legacy.sh loads a data-only dump into it.
CREATE TABLE IF NOT EXISTS legacy_sessions (
    id         varchar PRIMARY KEY,
    site_id    varchar,
    domain     varchar,
    user_agent varchar,
    path       varchar,
    created_at timestamp,
    events     json
);
