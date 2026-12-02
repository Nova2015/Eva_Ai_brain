-- EVA Support Gmail — Slice 2
-- Stores the encrypted OAuth token for the single EVA support mailbox.

CREATE TABLE support_gmail_tokens (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  mailbox TEXT NOT NULL UNIQUE,
  encrypted_token_data TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_support_gmail_tokens_mailbox
  ON support_gmail_tokens(mailbox);
