-- Yatterra distributed control-plane persistence base schema.
--
-- All timestamps in this schema are produced by the database clock (now()).
-- Lease expiry and claim eligibility must always be judged by PostgreSQL now(),
-- never by an application host clock.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    name text NOT NULL,
    checksum text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- jobs / job_steps / job_events
-- ---------------------------------------------------------------------------
CREATE TABLE jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind text NOT NULL CHECK (length(btrim(kind)) > 0),
    idempotency_key text CHECK (idempotency_key IS NULL OR length(idempotency_key) > 0),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'retry_wait', 'succeeded', 'failed', 'dead', 'cancelled')),
    priority integer NOT NULL DEFAULT 0,
    run_after timestamptz NOT NULL DEFAULT now(),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    lease_owner text,
    lease_token uuid,
    lease_until timestamptz,
    error text,
    result jsonb,
    cancel_requested boolean NOT NULL DEFAULT false,
    cancel_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    CONSTRAINT jobs_running_has_lease CHECK (
        status <> 'running'
        OR (lease_owner IS NOT NULL AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
    ),
    CONSTRAINT jobs_terminal_has_finished_at CHECK (
        status NOT IN ('succeeded', 'failed', 'dead', 'cancelled')
        OR finished_at IS NOT NULL
    )
);

-- One active job per idempotency_key: completed/terminal jobs release the key.
CREATE UNIQUE INDEX jobs_active_idempotency_key_uniq
    ON jobs (idempotency_key)
    WHERE idempotency_key IS NOT NULL
      AND status IN ('queued', 'running', 'retry_wait');

CREATE INDEX jobs_idempotency_key_idx
    ON jobs (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- Claim path: eligible rows ordered by priority then availability.
CREATE INDEX jobs_claim_idx
    ON jobs (priority DESC, run_after ASC, created_at ASC, id ASC)
    WHERE status IN ('queued', 'retry_wait');

-- Reap path: running rows whose lease has expired.
CREATE INDEX jobs_reap_idx
    ON jobs (lease_until)
    WHERE status = 'running';

CREATE INDEX jobs_kind_status_idx
    ON jobs (kind, status);

CREATE TABLE job_steps (
    id bigserial PRIMARY KEY,
    job_id uuid NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    step_key text NOT NULL CHECK (length(btrim(step_key)) > 0),
    status text NOT NULL DEFAULT 'succeeded' CHECK (status IN ('succeeded', 'failed')),
    result jsonb,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (job_id, step_key)
);

CREATE TABLE job_events (
    id bigserial PRIMARY KEY,
    job_id uuid NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    event_type text NOT NULL CHECK (length(btrim(event_type)) > 0),
    data jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX job_events_job_id_idx
    ON job_events (job_id, id);

-- ---------------------------------------------------------------------------
-- outbox / consumer_inbox
-- ---------------------------------------------------------------------------
CREATE TABLE outbox (
    id bigserial PRIMARY KEY,
    event_key text NOT NULL UNIQUE,
    topic text NOT NULL CHECK (length(btrim(topic)) > 0),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    headers jsonb NOT NULL DEFAULT '{}'::jsonb,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'inflight', 'retry_wait', 'published', 'dead')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts >= 1),
    available_at timestamptz NOT NULL DEFAULT now(),
    lease_owner text,
    lease_token uuid,
    lease_until timestamptz,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    finished_at timestamptz,
    CONSTRAINT outbox_inflight_has_lease CHECK (
        state <> 'inflight'
        OR (lease_owner IS NOT NULL AND lease_token IS NOT NULL AND lease_until IS NOT NULL)
    ),
    CONSTRAINT outbox_terminal_has_finished_at CHECK (
        state NOT IN ('published', 'dead')
        OR finished_at IS NOT NULL
    )
);

CREATE INDEX outbox_claim_idx
    ON outbox (available_at ASC, id ASC)
    WHERE state IN ('pending', 'retry_wait');

CREATE INDEX outbox_reap_idx
    ON outbox (lease_until)
    WHERE state = 'inflight';

CREATE TABLE consumer_inbox (
    consumer text NOT NULL CHECK (length(btrim(consumer)) > 0),
    message_key text NOT NULL CHECK (length(btrim(message_key)) > 0),
    status text NOT NULL DEFAULT 'processed'
        CHECK (status IN ('processing', 'processed', 'failed')),
    result jsonb,
    error text,
    processed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (consumer, message_key)
);

-- ---------------------------------------------------------------------------
-- api_idempotency / singleton_lease
-- ---------------------------------------------------------------------------
CREATE TABLE api_idempotency (
    idem_key text NOT NULL CHECK (length(idem_key) > 0),
    method text NOT NULL CHECK (length(btrim(method)) > 0),
    endpoint text NOT NULL CHECK (length(btrim(endpoint)) > 0),
    request_hash text,
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'completed')),
    response_status integer,
    response_body jsonb,
    response_headers jsonb,
    lease_until timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    PRIMARY KEY (idem_key, method, endpoint)
);

CREATE INDEX api_idempotency_created_idx
    ON api_idempotency (created_at);

CREATE TABLE singleton_lease (
    name text PRIMARY KEY CHECK (length(btrim(name)) > 0),
    owner text NOT NULL,
    token uuid NOT NULL DEFAULT gen_random_uuid(),
    lease_until timestamptz NOT NULL,
    acquired_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX singleton_lease_until_idx
    ON singleton_lease (lease_until);
