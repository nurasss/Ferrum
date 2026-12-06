-- Identify IMAP mailboxes by (lower(imap_host), imap_port, email)
-- preserving exact login case while matching host case-insensitively.
ALTER TABLE mailboxes
    DROP CONSTRAINT IF EXISTS mailboxes_email_key;

CREATE UNIQUE INDEX IF NOT EXISTS mailboxes_identity_uq
    ON mailboxes (lower(imap_host), imap_port, email);
