-- insightstream-migration: transactional
-- Historical fetched_at values are import times, not collection evidence.
-- No data backfill, offer deletion, or platform remapping.
ALTER TABLE public.content_availability ADD COLUMN source_url text;
CREATE TABLE public.content_availability_fetch_state (
    content_id integer NOT NULL REFERENCES public.content(id),
    source_name text NOT NULL CHECK (source_name = 'tmdb'),
    region_code text NOT NULL CHECK (region_code ~ '^[A-Z]{2}$'),
    last_attempted_at timestamptz NOT NULL,
    last_successful_at timestamptz,
    last_applied_at timestamptz,
    last_changed_at timestamptz,
    last_snapshot_sha256 text,
    last_request_signature text,
    source_url text,
    successful_empty boolean,
    last_status text NOT NULL CHECK (last_status IN ('success', 'empty', 'failed', 'incomplete')),
    retryable boolean NOT NULL DEFAULT false,
    failure_class text,
    consecutive_failure_count integer NOT NULL DEFAULT 0 CHECK (consecutive_failure_count >= 0),
    PRIMARY KEY (content_id, source_name, region_code),
    CHECK (last_snapshot_sha256 IS NULL OR last_snapshot_sha256 ~ '^[0-9a-f]{64}$'),
    CHECK (last_request_signature IS NULL OR last_request_signature ~ '^[0-9a-f]{64}$'),
    CHECK (last_status NOT IN ('success', 'empty') OR
        (last_successful_at IS NOT NULL AND last_applied_at IS NOT NULL
         AND last_snapshot_sha256 IS NOT NULL AND last_request_signature IS NOT NULL
         AND successful_empty IS NOT NULL AND source_url IS NOT NULL
         AND NOT retryable AND failure_class IS NULL AND consecutive_failure_count = 0)),
    CHECK (last_status NOT IN ('success', 'empty') OR successful_empty = (last_status = 'empty'))
);
