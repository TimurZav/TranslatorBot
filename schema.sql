CREATE TABLE IF NOT EXISTS my_english_jobs (
    id uuid PRIMARY KEY,
    owner_id bigint NOT NULL,
    request_id bigint NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    queued_at timestamptz,
    message_id bigint,
    lease uuid,
    available_at timestamptz NOT NULL DEFAULT now(),
    attempts integer NOT NULL DEFAULT 0,
    status text NOT NULL DEFAULT 'preview'
        CHECK (status IN ('preview','queued','added','duplicate','failed')),
    UNIQUE (owner_id, request_id)
);
CREATE INDEX IF NOT EXISTS my_english_pending
    ON my_english_jobs(owner_id, available_at) WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS my_english_owner (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    owner_id bigint NOT NULL CHECK (owner_id > 0),
    linked_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS my_english_media (
    job_id uuid PRIMARY KEY REFERENCES my_english_jobs(id) ON DELETE CASCADE,
    image bytea,
    sound bytea
);
