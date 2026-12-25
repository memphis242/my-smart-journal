-- FTS5 otherwise keeps the words of deleted and edited entries in old index segments.
-- The setting is stored in the index; the rebuild drops segments that already hold such words.
INSERT INTO search_index(search_index, rank) VALUES('secure-delete', 1);
INSERT INTO search_index(search_index) VALUES('rebuild');
