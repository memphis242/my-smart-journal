CREATE TABLE streams (
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    parent_id TEXT REFERENCES streams(id) ON DELETE RESTRICT,
    data TEXT NOT NULL CHECK (json_valid(data))
);
CREATE INDEX streams_by_parent ON streams(parent_id);
