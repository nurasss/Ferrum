-- W1 FR-AUTH-01 step 2: durable outbox for verification emails decoupled from registration tx.
-- Stores only random nonce (no plaintext verification token in DB).

CREATE TABLE IF NOT EXISTS email_verification_outbox (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    token_nonce BYTEA NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error TEXT,
    sent_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_email_verification_outbox_pending
    ON email_verification_outbox (next_attempt_at, id)
    WHERE sent_at IS NULL;
