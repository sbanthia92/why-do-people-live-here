-- Database schema for why-do-people-live-here

CREATE TABLE IF NOT EXISTS candidates (
    id               SERIAL PRIMARY KEY,
    place_name       TEXT NOT NULL,
    wikipedia_url    TEXT NOT NULL UNIQUE,
    region           TEXT,           -- continent or broad geographic area
    story_category   TEXT,           -- e.g. 'ghost_town', 'company_town', 'colonial_resettlement'
    status           TEXT NOT NULL DEFAULT 'pending',
                                     -- pending | researched | assessed | approved | posted | skipped
    layer1_passed    BOOLEAN,
    created_at       TIMESTAMPTZ DEFAULT now(),
    updated_at       TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS research (
    id                SERIAL PRIMARY KEY,
    candidate_id      INTEGER REFERENCES candidates(id) ON DELETE CASCADE,
    wikipedia_extract TEXT,
    web_sources       JSONB,          -- array of {url, snippet, source_name}
    raw_research      TEXT,           -- full synthesised research text passed to the assessor
    researched_at     TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS assessments (
    id                  SERIAL PRIMARY KEY,
    candidate_id        INTEGER REFERENCES candidates(id) ON DELETE CASCADE,
    corroborated        BOOLEAN NOT NULL,   -- central answer backed by an independent source
    corroborated_reason TEXT,
    has_angle           BOOLEAN NOT NULL,   -- a real "why would anyone live there?" story
    has_angle_reason    TEXT,
    writer_notes        TEXT,               -- what the writer should build on or avoid
    passed              BOOLEAN NOT NULL,   -- both gates yes
    assessed_at         TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS posts (
    id            SERIAL PRIMARY KEY,
    candidate_id  INTEGER REFERENCES candidates(id) ON DELETE CASCADE,
    post_text     TEXT NOT NULL,      -- caption / first tweet
    thread_parts  JSONB,              -- null if single post; array of strings if thread
    image_url     TEXT,               -- Wikimedia Commons URL used
    image_credit  TEXT,
    x_post_id     TEXT,               -- returned by X API after posting
    posted_at     TIMESTAMPTZ DEFAULT now(),
    dry_run       BOOLEAN DEFAULT false
);

CREATE TABLE IF NOT EXISTS variety_log (
    id             SERIAL PRIMARY KEY,
    posted_at      TIMESTAMPTZ DEFAULT now(),
    region         TEXT NOT NULL,
    story_category TEXT NOT NULL
);

-- What each place costs, one row per stage and model. A place's cost can span several runs.
CREATE TABLE IF NOT EXISTS costs (
    id            SERIAL PRIMARY KEY,
    candidate_id  INTEGER REFERENCES candidates(id) ON DELETE CASCADE,
    stage         TEXT NOT NULL,     -- web search | search fee | brief | gates | writing | fact check | x posting
    model         TEXT,
    requests      INTEGER NOT NULL DEFAULT 0,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    usd           NUMERIC(10, 4) NOT NULL,
    recorded_at   TIMESTAMPTZ DEFAULT now()
);

-- The outlets a post's facts came from, named in its closing reply. Safe to re-run.
ALTER TABLE posts ADD COLUMN IF NOT EXISTS sources JSONB;
-- The figures drawn on a post's key-facts card, as [{"figure", "caption"}]. Safe to re-run.
ALTER TABLE posts ADD COLUMN IF NOT EXISTS facts JSONB;
-- The reply that carries the "Would you live here?" poll, null when it went out
-- without one. Safe to re-run.
ALTER TABLE posts ADD COLUMN IF NOT EXISTS poll_post_id TEXT;
-- The short reply posted a few minutes after a long post, and its ID on X. Null for posts
-- from before the long-post format (those are threads in thread_parts). Safe to re-run.
ALTER TABLE posts ADD COLUMN IF NOT EXISTS reply_text TEXT;
ALTER TABLE posts ADD COLUMN IF NOT EXISTS reply_post_id TEXT;

-- Migration from the earlier 0-10 scoring, which the two yes/no gates replaced.
-- Safe to re-run: candidates that passed the old scoring count as assessed.
DROP TABLE IF EXISTS scores;
UPDATE candidates SET status = 'assessed' WHERE status = 'scored';

-- The "exclave" story type was renamed: its list also holds divided towns, leased
-- territories and other border oddities that are not exclaves. Safe to re-run.
UPDATE candidates SET story_category = 'border_oddity' WHERE story_category = 'exclave';
UPDATE variety_log SET story_category = 'border_oddity' WHERE story_category = 'exclave';

-- X posts already suggested for a reply by the daily reply-ideas job, so none is suggested
-- twice. Only the post's id: no text and no drafted reply, because this state is public.
-- status: 'suggested' (emailed) or 'dropped' (no draft passed, so not tried again). Safe to re-run.
CREATE TABLE IF NOT EXISTS suggested_posts (
    id            SERIAL PRIMARY KEY,
    x_post_id     TEXT NOT NULL UNIQUE,
    status        TEXT NOT NULL,
    suggested_at  TIMESTAMPTZ DEFAULT now()
);
