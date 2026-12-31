"""SQLite schema shared by Store connections and migrations."""

SCHEMA = """
-- The directory part of a path is stored once per distinct prefix: a corpus
-- of 100k files in 100 directories wrote every folder name 1000 times over.
CREATE TABLE IF NOT EXISTS dirs (
    dir_id INTEGER PRIMARY KEY,
    path   TEXT NOT NULL UNIQUE
);
-- The file row itself: basename + dir reference. Content hashes are 32-byte
-- BLOBs, not 64-character hex strings - the hash is data, not prose.
CREATE TABLE IF NOT EXISTS file_rows (
    id         INTEGER PRIMARY KEY,
    dir_id     INTEGER NOT NULL REFERENCES dirs(dir_id),
    name       TEXT NOT NULL,
    char_mask  INTEGER,
    size       INTEGER NOT NULL,
    mtime      REAL NOT NULL,
    sha256     BLOB NOT NULL,
    kind       TEXT NOT NULL,
    doc_date   TEXT,
    doc_date_checked_year INTEGER NOT NULL DEFAULT 0,
    doc_date_checked_hash BLOB,
    indexed_at REAL NOT NULL,
    text_hash  BLOB,
    UNIQUE(dir_id, name)
);
-- Name-only/media files have no text hash; omit their NULL keys. Existing
-- full indexes are deliberately left in place by IF NOT EXISTS.
CREATE INDEX IF NOT EXISTS idx_files_text_hash ON file_rows(text_hash) WHERE text_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_files_mtime ON file_rows(mtime);
CREATE INDEX IF NOT EXISTS idx_files_size ON file_rows(size);
-- The `files` view and its INSTEAD OF triggers are created by
-- _migrate_v12, which is the only place that knows whether `files` is
-- still a legacy table or already the view.

CREATE TABLE IF NOT EXISTS file_texts (
    hash       BLOB PRIMARY KEY,
    raw_len    INTEGER NOT NULL,
    block_size INTEGER NOT NULL DEFAULT 0,
    offsets    BLOB NOT NULL DEFAULT x'',
    data       BLOB NOT NULL
);
-- A chunk is a span into its file's text, never a copy of it. The text lives
-- once per *content*: two byte-identical documents share one `file_texts` row.
CREATE TABLE IF NOT EXISTS chunks (
    id      INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES file_rows(id) ON DELETE CASCADE,
    ord     INTEGER NOT NULL,
    start   INTEGER NOT NULL,
    len     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_id);
-- One vector per file, one bit per dimension: 48 bytes at 384 dims. The sign
-- pattern is what the KNN scan multiplies against a float query vector.
CREATE TABLE IF NOT EXISTS file_vectors (
    file_id INTEGER PRIMARY KEY REFERENCES file_rows(id) ON DELETE CASCADE,
    dim     INTEGER NOT NULL,
    bits    BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    id         INTEGER PRIMARY KEY,
    path       TEXT UNIQUE NOT NULL,
    file_id    INTEGER,
    sha256     BLOB,
    width      INTEGER,
    height     INTEGER,
    size       INTEGER,
    mtime      REAL,
    thumb      BLOB,
    ocr_text   TEXT,
    ocr_engine TEXT,
    phash      INTEGER,
    indexed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_images_sha ON images(sha256);
CREATE INDEX IF NOT EXISTS idx_images_phash ON images(phash);
CREATE INDEX IF NOT EXISTS idx_images_file ON images(file_id);
CREATE TABLE IF NOT EXISTS vectors (
    id         INTEGER PRIMARY KEY,
    owner_type TEXT NOT NULL,
    owner_id   INTEGER NOT NULL,
    dim        INTEGER NOT NULL,
    vec        BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vectors_owner ON vectors(owner_type, owner_id);
CREATE TABLE IF NOT EXISTS recent_searches (
    q TEXT NOT NULL,
    at REAL NOT NULL
);
    CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
-- Frecency: how often a file was opened and when. One row per file, written on
-- /api/open; ranking reads it as a bonus, so a file you actually use floats up
-- without ever outranking an exact name match.
CREATE TABLE IF NOT EXISTS usage (
    file_id   INTEGER PRIMARY KEY REFERENCES file_rows(id) ON DELETE CASCADE,
    opens     INTEGER NOT NULL DEFAULT 0,
    last_open REAL NOT NULL DEFAULT 0
);

-- The personal layer: what makes this install *yours*. kensaku keeps pinned
-- files, saved searches and a personal dictionary; these are the same three
-- things, in the same file as the index, so they survive a reinstall of the
-- application and never leave the machine.
CREATE TABLE IF NOT EXISTS pins (
    file_id  INTEGER PRIMARY KEY REFERENCES file_rows(id) ON DELETE CASCADE,
    added_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS saved (
    id        INTEGER PRIMARY KEY,
    query     TEXT NOT NULL,
    label     TEXT NOT NULL DEFAULT '',
    created   REAL NOT NULL,
    used      INTEGER NOT NULL DEFAULT 0,
    last_used REAL NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_saved_query ON saved(query);
CREATE TABLE IF NOT EXISTS aliases (
    alias  TEXT PRIMARY KEY,
    expand TEXT NOT NULL
);
-- Tags are the user's own words about a file ("invoice", "tax 2025"). Any
-- number per file; the filters are an AND so two tags narrow, not widen.
CREATE TABLE IF NOT EXISTS tags (
    file_id  INTEGER NOT NULL REFERENCES file_rows(id) ON DELETE CASCADE,
    tag      TEXT NOT NULL,
    added_at REAL NOT NULL,
    PRIMARY KEY (file_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag);
-- A note is a sentence a human wrote about a file. kensaku has no answer to
-- "why did I keep this?" — this is ours, stored beside the index like the
-- rest of the personal layer.
CREATE TABLE IF NOT EXISTS notes (
    file_id  INTEGER PRIMARY KEY REFERENCES file_rows(id) ON DELETE CASCADE,
    text     TEXT NOT NULL,
    added_at REAL NOT NULL
);
-- A tag can wear a colour: the row's dot in the UI and the drawer chip use
-- it, and the colour travels with the tag, not the file.
CREATE TABLE IF NOT EXISTS tag_colors (
    tag    TEXT PRIMARY KEY,
    color  TEXT NOT NULL
);
-- A collection is a named set of files, like a playlist: "Project X", "To
-- read". Membership is many-to-many; the order is the moment a file joined.
CREATE TABLE IF NOT EXISTS collections (
    id      INTEGER PRIMARY KEY,
    name    TEXT NOT NULL UNIQUE,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS collection_files (
    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
    file_id       INTEGER NOT NULL REFERENCES file_rows(id) ON DELETE CASCADE,
    added_at      REAL NOT NULL,
    PRIMARY KEY (collection_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_collection_files_file ON collection_files(file_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_collections_name
    ON collections(name COLLATE NOCASE);
-- Code definitions, extracted at index time. kensaku parses with tree-sitter
-- and finds functions, classes and structs; this is the same feature without a
-- parser dependency: a per-language pattern table that only fires on lines that
-- look like a definition.
CREATE TABLE IF NOT EXISTS symbols (
    id      INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES file_rows(id) ON DELETE CASCADE,
    name    TEXT NOT NULL,
    lowered TEXT NOT NULL,
    kind    TEXT NOT NULL,
    line    INTEGER NOT NULL,
    text    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(lowered);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id);
"""
