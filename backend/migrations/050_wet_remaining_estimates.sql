CREATE TABLE IF NOT EXISTS wet_remaining_estimates (
    check_id bigint PRIMARY KEY REFERENCES dryness_checks(id) ON DELETE CASCADE,
    slip_code text NOT NULL REFERENCES drying_slips(slip_code) ON DELETE CASCADE,
    job_id bigint NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS wet_remaining_estimates_slip_idx
    ON wet_remaining_estimates (slip_code, check_id);

ALTER TABLE dryness_checks
    ADD COLUMN IF NOT EXISTS estimate_job_id bigint REFERENCES jobs(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS estimate_status text,
    ADD COLUMN IF NOT EXISTS remaining_p50_minutes integer,
    ADD COLUMN IF NOT EXISTS remaining_p90_minutes integer,
    ADD COLUMN IF NOT EXISTS estimate_evidence jsonb,
    ADD COLUMN IF NOT EXISTS estimated_at timestamptz;

ALTER TABLE drying_slips
    ADD COLUMN IF NOT EXISTS active_wet_check_id bigint,
    ADD COLUMN IF NOT EXISTS remaining_job_id bigint,
    ADD COLUMN IF NOT EXISTS remaining_status text,
    ADD COLUMN IF NOT EXISTS remaining_p50_minutes integer,
    ADD COLUMN IF NOT EXISTS remaining_p90_minutes integer,
    ADD COLUMN IF NOT EXISTS remaining_evidence jsonb,
    ADD COLUMN IF NOT EXISTS remaining_estimated_at timestamptz;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'dryness_checks_estimate_status_check'
    ) THEN
        ALTER TABLE dryness_checks
            ADD CONSTRAINT dryness_checks_estimate_status_check
            CHECK (estimate_status IS NULL OR estimate_status IN
                   ('queued', 'succeeded', 'failed', 'stale'));
    END IF;
END $$;
