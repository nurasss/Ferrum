-- W1 FR-AUTH-01 step 3: atomic reservation / lease for multi-worker outbox processing.

ALTER TABLE email_verification_outbox
    ADD COLUMN IF NOT EXISTS lease_owner TEXT,
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ;

DROP INDEX IF EXISTS idx_email_verification_outbox_pending;

CREATE INDEX IF NOT EXISTS idx_email_verification_outbox_pending
    ON email_verification_outbox (next_attempt_at, lease_expires_at, id)
    WHERE sent_at IS NULL;
