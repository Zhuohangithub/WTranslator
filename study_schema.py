"""v1.2 的增量表。按父表在前的顺序迁移，原词库和例句列保持不变。"""
DATA_TABLES = (
    "vocab", "sentences", "usage_tags", "word_relations", "analysis_jobs",
    "writing_tasks", "writing_figures", "writing_attempts",
)

STUDY_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_tags (
    vocab_id INTEGER NOT NULL REFERENCES vocab(id),
    sentence_id INTEGER NOT NULL DEFAULT 0,
    domain TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT '',
    locked INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'auto',
    PRIMARY KEY(vocab_id, sentence_id)
);
CREATE TABLE IF NOT EXISTS word_relations (
    id INTEGER PRIMARY KEY,
    vocab_id INTEGER NOT NULL REFERENCES vocab(id),
    sense TEXT NOT NULL, kind TEXT NOT NULL, term TEXT NOT NULL,
    pos TEXT NOT NULL, meaning TEXT NOT NULL, collocation TEXT NOT NULL,
    contrast TEXT NOT NULL,
    UNIQUE(vocab_id, sense, kind, term COLLATE NOCASE, pos)
);
CREATE TABLE IF NOT EXISTS analysis_jobs (
    id INTEGER PRIMARY KEY,
    vocab_id INTEGER NOT NULL REFERENCES vocab(id),
    sentence_id INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'auto',
    state TEXT NOT NULL DEFAULT 'pending',
    failure TEXT NOT NULL DEFAULT '',
    UNIQUE(vocab_id, sentence_id)
);
CREATE INDEX IF NOT EXISTS idx_jobs_queue ON analysis_jobs(state, origin, id);

CREATE TABLE IF NOT EXISTS writing_tasks (
    id INTEGER PRIMARY KEY,
    segment_key TEXT NOT NULL UNIQUE,
    pmcid TEXT NOT NULL, doi TEXT NOT NULL, journal TEXT NOT NULL,
    title TEXT NOT NULL, year INTEGER NOT NULL, section TEXT NOT NULL,
    source_json TEXT NOT NULL,
    original TEXT NOT NULL, chinese TEXT NOT NULL, draft TEXT NOT NULL DEFAULT '',
    issue TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_writing_recent ON writing_tasks(archived, updated_at DESC);
CREATE TABLE IF NOT EXISTS writing_figures (
    task_id INTEGER NOT NULL REFERENCES writing_tasks(id),
    figure_id TEXT NOT NULL, label TEXT NOT NULL,
    original TEXT NOT NULL, chinese TEXT NOT NULL,
    resource TEXT NOT NULL, thumbnail BLOB NOT NULL,
    PRIMARY KEY(task_id, figure_id)
);
CREATE TABLE IF NOT EXISTS writing_attempts (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES writing_tasks(id),
    version INTEGER NOT NULL, body TEXT NOT NULL,
    score INTEGER NOT NULL, grade TEXT NOT NULL, model TEXT NOT NULL,
    prompt_json TEXT NOT NULL, feedback_json TEXT NOT NULL,
    comparison_json TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    UNIQUE(task_id, version)
);
"""
