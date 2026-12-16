-- Halts are either automatic (session only, cleared by a new day) or manual
-- (set by a person, kept across days until a person clears them).

ALTER TABLE halts ADD COLUMN kind TEXT NOT NULL DEFAULT 'auto' CHECK (kind IN ('auto', 'manual'));

CREATE INDEX idx_halts_kind ON halts (kind, cleared_at);
