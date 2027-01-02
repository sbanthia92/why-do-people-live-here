# Architecture

How "Why Do People Live Here?" is built, why it is built that way, and what each choice costs.

The README is the user manual and `CLAUDE.md` is a short list of conventions. This document is the long-form reference: the components, how data moves between them, and the trade-offs behind the main decisions. It describes the code as it is, not as it might become.

## 1. What the system does

Once a day it posts one explainer about a place that seems impossible to live in, and why people stay, to X (Twitter): one short post (the account has X Premium) with a locator map, and 5–10 minutes later a reply with one extra fact, the sources and a poll.

The hard part is not posting. It is posting only things that are **true** and **interesting**, unattended. Most of the design serves those two goals, under two constraints: the account runs for close to nothing, and no server has to be kept alive.

## 2. System context

```mermaid
flowchart LR
    subgraph GH[GitHub]
        WF[Actions workflow<br/>post.yml, daily]
        DATA[(data branch<br/>JSON-lines state)]
        ISS[Issues<br/>preview / posted]
    end
    WF <--> DATA
    WF --> ISS
    WF -->|candidates, article text| WP[Wikipedia API]
    WF -->|brief, gates, writing, fact check| OPUS[Claude Opus]
    WF -->|3 web searches per place| SON[Claude Sonnet + web search]
    WF -->|posts, media upload| X[X API v2 / v1.1]
    WF -.optional photo.-> COM[Wikimedia Commons]
    OWNER((Owner)) -->|email from issue| ISS
```

There is no long-running service and no hosted database. Each run starts on a fresh runner, rebuilds its memory from the `data` branch, does its work, and writes the memory back.

## 3. The pipeline

```mermaid
flowchart TD
    A[Select candidate<br/>seed list + Wikipedia] --> B{Layer 1<br/>structural filter}
    B -- fail --> S1[skipped]
    B -- pass --> C[Research<br/>Wikipedia + 3 web searches → tagged brief]
    C --> D{Gate 1: corroborated?<br/>Gate 2: has an angle?}
    D -- either no --> S2[skipped]
    D -- both yes --> E[assessed]
    E --> F[Variety rule:<br/>pick ready candidate]
    F --> G[Write long post + reply]
    G --> H{Format check<br/>+ fact check}
    H -- fail, up to 2 rewrites --> G
    H -- still failing --> S3[skipped]
    H -- pass --> I[Images: map card,<br/>AI aerial picture, satellite, photos,<br/>facts card if fewer than 2]
    I -- no image --> S4[skipped]
    I --> J{DRY_RUN?}
    J -- yes --> K[approved<br/>preview issue]
    J -- no --> L[Wait for posting window<br/>post, then reply 5–10 min later]
    L --> M[posted<br/>issue with X link]
```

### 3.1 Components

| Stage | Module | Input → output | Model |
|---|---|---|---|
| Select | `pipeline/candidate_selector.py` | `config/seed_categories.yaml` → a `pending` row in `candidates` | none |
| Research | `pipeline/researcher.py` | candidate → `research` row (brief) + region, status `researched` | Sonnet (search), Opus (synthesis) |
| Assess | `pipeline/assessor.py` | brief → `assessments` row, status `assessed` or `skipped` | Opus |
| Write | `pipeline/content_generator.py` | brief + editor notes → list of posts | Opus (writer and fact checker) |
| Measure | `pipeline/xtext.py` | text → length as X counts it | none |
| Illustrate | `pipeline/map_card.py`, `pipeline/photos.py` | place → PNG card, plus up to two public-domain photos | Haiku (photo check) |
| Satellite | `pipeline/satellite.py` | place + post text → the most striking clear Sentinel-2 view as a JPEG, or nothing | Sonnet (picks the view) |
| Aerial | `pipeline/aerial.py` | place + brief → an AI-generated aerial picture, second on the post, or nothing | Haiku (country and features), Gemini (picture) |
| Facts card | `pipeline/facts_card.py` | brief → three or four checked figures → a second PNG card next to the map | Opus (pick), Opus (fact check) |
| Image check | `scripts/check_images.py`, `pipeline/photo_filter.py` | recently posted places → which photos pass the licence, size, shape and AI checks (read-only, run by hand) | Haiku (vision); Sonnet as the reference when comparing |
| Publish | `pipeline/publisher.py`, `pipeline/preview.py` | content → X posts, `posts` row, Markdown preview | none |
| Review | `pipeline/review.py` | rejected preview issues → candidates set to `skipped` | none |
| Orchestrate | `scheduler/run_pipeline.py` | counts, `DRY_RUN` → N posts | none |
| Cost | `pipeline/llm.py`, `pipeline/costs.py` | every request, search and X post → a cost row for its place | n/a |
| Cost store | `db/cost_store.py` | the run's cost rows → a separate private database (`COST_DATABASE_URL`), outside the repository | none |
| Report | `scripts/cost_report.py`, `scripts/send_report.py`, `.github/workflows/weekly-cost.yml` | cost database + posts → the cost report, emailed every Friday (or printed locally) | none |

Supporting code: `db/` (schema, pool, state export/import), `scripts/` (local runner, credential tools, seed verifier), `assets/` (profile art).

### 3.2 Candidate selection

Each story category in `seed_categories.yaml` (`extreme_climate`, `island_community`, `isolated`, `border_oddity`; 8.26) has two possible sources:

- **Hand-picked article titles** (195). All four types use only these since 27 December 2026 (8.29).
- **Wikipedia categories**, crawled one subcategory deep (up to 10 random subcategories). Still supported, but no type lists one.

A place planned in `config/schedule.yaml` is added by title (`add_place`) and is never picked at random before its day (3.7). Otherwise, categories are put in random order, with `border_oddity` weighted 0.75 (`CATEGORY_WEIGHTS`, 8.26) so it comes up about 1.5 times a week; the one used by the last post goes last. Within a category the sources and members are shuffled, and at most 10 unseen members are tried per source.

**Layer 1** is a free, no-LLM filter: the REST summary has a `description` (rules out disambiguation pages), the full text is at least 500 characters, and some section name contains Economy, History, Background or Origin. Crawled articles must also have coordinates, which removes films, lists and concept pages like "Company town". Hand-picked titles skip the coordinate check because a person already vetted them.

Every article tried is written to `candidates`, including failures (`skipped`), so it is never fetched twice. `wikipedia_url` is the unique key.

### 3.3 Research

For one place, in parallel:

1. Fetch the full Wikipedia text.
2. Run three Claude web searches, one per aspect: **origin**, **livelihood**, **daily life**. Each is limited to 3 searches. Wikipedia, its sister sites and known mirrors are blocked.

An Opus call then merges them into one **research brief**. Every sentence ends with source tags: `[W]` for Wikipedia, `[1]`, `[2]`… for numbered web passages. The brief must contain only what the sources say. The same call returns the continent (`region`).

The tags are the central device in the design. They let the assessor judge corroboration by reading the brief, and they confine the writer to material that has a source.

### 3.4 The two gates

The assessor reads only the brief and answers two yes/no questions, writing its reason before each verdict:

1. **corroborated** — is the central answer (why the place exists, or what keeps people there) supported by a web source as well as `[W]`?
2. **has_angle** — do people live there today, would a general reader find that surprising, and does the brief explain why they stay?

Both must be yes. It also writes `writer_notes`: the strongest material and anything disputed.

### 3.5 Writing and fact checking

The writer sees only the brief and the editor's notes. It returns the parts of one post (8.22, 8.24) and a short reply: three candidate hooks and the best of them, a punch line (at most 100 characters, aiming for 70) that sets up what the reader expects and breaks it with the most surprising fact, and that a stranger understands with no context; "[Place], [one-line description]"; up to two numbered figures from the brief; a 2–3 sentence history told as a small story; a closing question about the place's story; and a reply of at most 240 characters with one extra fact that is not in the post. The strongest material goes in the post, never the reply. Code lays the post out and adds "Follow for a new impossible place every day, and why people stay."; the sources line goes at the end of the reply. The figures used to be drawn on a key-facts card; as text they can be read without opening an image.

Each draft then faces two checks (the format check also requires every numbered figure to appear in the brief as a whole number, exactly as written, and allows at most two such lines):

- **Format, in code:** the main post at most 700 characters by X's counting rules (links count as 23, some symbols as 2); on the last try only, up to 900. The hook at most 100. The closing question ends in "?", is at most 140 characters, and is not "Would you live here?" (that is the poll). The reply's written fact at most 240 and not empty. No hashtag, @mention or link in either.
- **Fact check, a separate model call:** the post's body (post 1) and the reply (post 2) together. Every number, date, name, quotation and causal claim is compared with the brief. Anything unsupported, overstated ("about" dropped, "is said to" made flat), disputed, or widened in scope is returned: "whole" or "all" where the brief says some, or a statistic without the area or year the brief gives for it. The writer is told to keep both ("the 2011 census counted 27,458 vacant houses in Bhilai Nagar").

A failing draft goes back to the writer with the specific problems, at most twice. If it still fails, the place is `skipped`.

### 3.6 Publishing

`run_publish` assembles the images, posts, replies and keeps the record:

- **Aerial picture** (8.30, on unless `AERIAL_IMAGES=false`): made by `pipeline/aerial.py` before `run_publish` and passed to it. It is the second image, after the map, and counts towards the image rule below.
- **Satellite picture** (8.27, on unless `SATELLITE_IMAGES=false`): when `pipeline/satellite.py` finds a clear and striking view, it goes third, after the map and the aerial picture, or first when there is no aerial picture. It counts towards the image rule below. Its scene and credit are saved in `posts.image_credit` next to any photos'. It never raises and gives up after three minutes, so it cannot stop a post.
- **Images:** a map card (on by default): borders from Natural Earth's 1:10m countries, the place's own country shaded, a close-up in the corner when the piece of land the place is on (an exclave, an enclave, a small island) would be hidden under its dot, and the writer's map label across the foot when it wrote one (8.25). Next to it, with `FACTS_CARD=true`, a **key-facts card** (off by default since the figures moved into the first post's text) with the place's three or four most striking figures. After the cards come up to three **photos** of the place (on by default, `POST_IMAGES=false` turns them off), found and checked by `pipeline/photos.py` with the same four checks as the image check (6.4): only CC0 and public-domain Commons files, and never one with a recognisable person in it. Many places have no photo that passes. No credit line is posted; each file's Commons page and licence are saved in `posts.image_credit` and listed in the post's issue. X allows four images on a post.
- **Image rule** (8.20, on unless `REQUIRE_IMAGE=false`): the first post aims for two images. With fewer than two (map card and photos counted), the key-facts card is added as the second image even though it is switched off; its figures are picked then, if a preview has not already saved them, and go through the same three checks. A post with no image at all is not sent: `NoImageError` marks the place `skipped` (a place without coordinates, photos or enough checked facts will not gain them) and the run moves to the next in the queue. Two failures are temporary instead, and stop the run with the place still queued: Wikipedia unreachable for the map when nothing else gives an image, and every upload to X failing (`ImageUploadError`, raised before anything is posted). An image that fails to upload while others succeed is left off. The post's issue records how many images it carried and what each was ("Images on the first post: 2 (map card, facts card)").
- **Sources line** (written at the end of the reply by `content_generator.reply_with_sources`): it names the Wikipedia article and then up to three other outlets whose facts the writer says it used, the most-used first ("Sources: Wikipedia, “Kivalina, Alaska”; Anchorage Daily News; US Army Corps of Engineers"). The writer returns source numbers from the brief's tags; `pipeline/attribution.py` picks the sites (skipping sites that carry other people's pages: Weebly, Fandom, an internet provider's personal pages, any `/~name` address), and Claude Haiku gives each its usual name from the page title and address. A name that is unusable, or a failed call, falls back to a name built from the address. Names carry no dots, so X does not turn them into links. Outlets are dropped from the end while the reply is over 400 characters; the article always stays.
- **Posting time** (8.23): a real post waits until a random minute in `POST_WINDOW` (default `08:30-09:30` in `POST_TIMEZONE`, default America/Los_Angeles). Inside the window it picks a minute before the window closes; after it, or with `off`, it posts at once. The workflow passes the window only to scheduled runs (the Claude job's dispatch with `scheduled=true`); a run started by hand gets `off`. Dry runs never wait.
- **Reply:** after the main post is recorded, the run waits `REPLY_DELAY_MINUTES` (default 5–10, random) and posts the reply under it. A reply X refuses is logged, never raised: the main post is already public. Its ID goes in `posts.reply_post_id`.
- **Poll** (8.21, on unless `POLL=false`): the reply carries an X poll, with "Would you live here?" added under its text and four fixed options for 24 hours. A poll can't share a post with images, so it can't go on the main post. If X refuses the reply with its poll, it is sent once more without the poll or the question, and the post's issue says the poll was refused. The poll's post ID goes in `posts.poll_post_id` and in the issue as a hidden `<!-- poll-post-id: ... -->` line.
- **Post:** `tweepy` to the X v2 API; media upload uses v1.1, the only place it exists.
- **Record:** a `posts` row and the candidate set to `posted` (or `approved` for a dry run), written right after the main post and before the wait for the reply; then the reply and poll IDs; then a Markdown preview file.

If the main post fails, nothing was published and the error propagates. If the reply fails, or the run dies while waiting for it, the place is still recorded as posted.

A preview from before the long-post format (a thread, with no `reply_text`) is not reused: the place is written again in the new format before it is posted.

### 3.7 Orchestration

`_post_one` produces one post:

1. Follow the schedule (`pipeline/schedule.py`, 8.28): today's place, then earlier days that were missed, then the spares, until one is posted or 5 have been tried. Each is added to `candidates` if new, then prepared and published like any other. If nothing is posted this way, go on.
2. Look up the last post's region and story category.
3. While the ready queue (`assessed`, plus `approved` in a real run) has a candidate, try to publish one: a different continent than the last post first, then a different story type, then the oldest. A queued place is never passed over to research a new one.
4. Only when the queue is empty, prepare up to `--parallel` new candidates concurrently (resume unfinished ones first), then look again. Stop after 5 candidates prepared. Prepared candidates not used stay in the queue for later posts.

## 4. State machine

A candidate carries its progress in `candidates.status`:

```mermaid
stateDiagram-v2
    [*] --> pending: passes layer 1
    [*] --> skipped: fails layer 1
    pending --> researched: brief written
    pending --> skipped: no article text / refusal
    researched --> assessed: both gates yes
    researched --> skipped: a gate says no
    assessed --> approved: dry run completed
    assessed --> posted: real run
    assessed --> skipped: writing failed, no image, or owner rejected
    approved --> posted: real run reuses previewed text
    approved --> skipped: no image, or owner rejected
    posted --> [*]
    skipped --> [*]
```

Because every stage writes its result and status before the next begins, a crashed run resumes where it stopped and never repeats paid work.

## 5. Data model

Seven tables, defined in `db/schema.sql`:

| Table | Holds | Notes |
|---|---|---|
| `candidates` | place, URL (unique), story category, region, status, layer 1 result | the state machine above |
| `research` | web sources (JSONB), brief | `wikipedia_extract` is not saved to state |
| `assessments` | both verdicts, both reasons, writer notes, `passed` | |
| `posts` | main post text, thread parts (JSONB, posts before the long-post format only), the reply (`reply_text`, `reply_post_id`), outlets named in the sources line (`sources`, JSONB), the facts card's figures (`facts`, JSONB), image, X post ID, the post with the poll (`poll_post_id`, the reply), the map card's label (`map_note`), `dry_run` | dry-run rows are the "previewed text" |
| `variety_log` | region and story category of each real post | see 8.4 |
| `costs` | one row per place, stage and model: requests, tokens, dollars. Lives only in the run's throwaway database, then is copied to the private cost database. Never saved in the repository | see 6.3 and 8.17 |

Related tables are children of `candidates` with `ON DELETE CASCADE`. `schema.sql` is **idempotent and re-applied on every run**, so a migration is just an extra `UPDATE` or `DROP IF EXISTS` at the bottom (for example the 0–10 score migration and the `exclave` → `border_oddity` rename).

## 6. State and deployment

### 6.1 Where memory lives

```mermaid
sequenceDiagram
    participant W as Workflow runner
    participant D as data branch
    participant P as Embedded Postgres
    W->>D: fetch, check out as ./state
    W->>P: start throwaway pgserver, apply schema
    W->>P: import_state (TRUNCATE, load JSON-lines)
    W->>P: apply schema again (migrations hit loaded rows)
    W->>P: run pipeline
    W->>D: export_state (one .jsonl per table, ordered by id)
    W->>D: commit and push (even if the run failed)
```

Postgres exists only while a run is in progress. Between runs the truth is a set of text files, one per table, one row per line, ordered by id, so a day's activity is a handful of added lines in `git log data`.

`scripts/run_local.py` offers three homes for state: a persistent `.dryrun-pg/` directory (default), `--state-dir` (what the workflow uses), and `--shared` (the same `data` branch, fetched before and pushed after). `scheduler/run_pipeline.py` can instead use any `DATABASE_URL`, and `docker-compose.yml` and the `Dockerfile` support that path.

### 6.2 The daily workflow

`.github/workflows/post.yml`:

- Started at 7:45am America/Los_Angeles by a daily Claude job calling the `workflow_dispatch` API with `scheduled=true`, using Claude's GitHub access; also dispatched by hand with a post count. See 8.16.
- A run with `scheduled=true` lists this workflow's completed runs from the last 12 hours and stops if any of them got to the "Run pipeline" step (success or failure, via the Actions API, `actions: read`), so a job that fires twice never posts twice.
- No GitHub cron. If the Claude job misses a day, nothing is posted that day.
- `concurrency: daily-post` so two runs never choose the same candidate or push state over each other.
- **Preview mode by default.** Without `PUBLISH_TO_X=true` nothing goes to X; each post becomes a GitHub issue labelled `preview`, assigned to the owner, which GitHub emails.
- **Publishing mode** (`PUBLISH_TO_X=true` plus four X secrets) posts for real and files `posted` issues with the X link.
- Before the pipeline runs, a step lists the `preview` issues labelled `rejected`. `run_local.py --rejected-issues` marks those places `skipped` (only if still `assessed` or `approved`), using a hidden marker with the Wikipedia URL at the end of each preview file.
- State is saved with `if: always()`, so a post that went out before an error is not forgotten.
- A missing `GEMINI_API_KEY` only leaves out the aerial picture (8.30).
- A missing `ANTHROPIC_API_KEY` skips the run with a warning; exhausted Anthropic credits end the run with one readable error and state still saved.
- **Weekly clean-up.** The last step of `post.yml` (`issues: write`) runs `scripts/close_posted_issues.py` on Sundays, in the dispatched run at 7:45am Pacific. It only acts on a Sunday between 6am and 6pm in America/Los_Angeles, because closing an issue emails the owner and a late GitHub run of the old separate workflow once landed at 1am Pacific. Folding it into the daily post means it needs no schedule of its own; a missed Sunday loses nothing, since the next one closes those issues too. Then `scripts/close_posted_issues.py` closes every open issue titled "Posted:" with the `posted` label as completed, with a comment. `preview`/`rejected` issues and pull requests are skipped. Nothing in the pipeline reads `posted` issues, so closing them changes no state; the rejected-preview lookup lists `preview` issues in every state. Before closing an issue with a poll marker it reads the poll's votes from X (`GET /2/tweets` with the poll expansion, one request per 100 posts, with the four X secrets) and puts them in the closing comment; an issue whose poll is still open, or all poll issues when X can't be read, wait a week. Without the X secrets the issues are closed without votes.

### 6.3 Where costs are kept, and the cost report

The repository is public, so anything in it (the `data` branch, issues, run logs) can be read by anyone. **Nothing about costs is saved in the repository, in the clear or encrypted.**

- **Saving.** During a run, costs are recorded in the throwaway database like everything else. At the end, `scripts/run_local.py` copies them to a separate hosted Postgres whose address is the `COST_DATABASE_URL` **secret** (`db/cost_store.py`). `costs` is not part of the saved state, so no copy reaches the `data` branch. If the secret is not set, costs are not saved at all. A failure to reach the database never stops the rest of the state being saved, and the log message names only the kind of error, never the address.
- **Encryption.** The connection must use TLS (`sslmode=require` or stricter; a URL that opts out is refused, and one with no setting gets TLS). Encryption at rest is the database provider's: confirm it in their security documentation, since this repository cannot check it.
- **Reading.** `scripts/cost_report.py` reads the costs from the database and the posts from the `data` branch, matches them by Wikipedia URL, and builds the report: spend, posts and cost per post, spend by stage, a row per post with its cost and a link to it on X, and money spent on places that were not posted. It can be run locally (`--pull`, with `COST_DATABASE_URL` in `.env`).
- **Weekly email.** `.github/workflows/weekly-cost.yml` runs on Fridays (10:07 UTC, chosen so that with GitHub's usual 6 to 10 hour delay it arrives around 9am Pacific) and by hand. It checks that its secrets are set (skipping with a warning that names the missing ones), checks out the `data` branch for the posts, builds the report **into a file**, and `scripts/send_report.py` emails it over SMTP (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `REPORT_EMAIL_TO`; any provider; STARTTLS, or TLS on port 465; never unencrypted). The report is never printed, filed as an issue or attached, because the repository is public. Both scripts print only success or the kind of error. The report passes through the mail provider.
- **Logs.** Public Actions logs show tokens and request counts, not dollars: when `GITHUB_ACTIONS` is set the usage summary leaves dollars out.
- **Local runs.** A run without `--state-dir` keeps its costs in the local `.dryrun-pg/` database on the owner's machine and does not copy them to the cost database, so they are not in the report.

### 6.4 The image check

`.github/workflows/image-check.yml` is started by hand. It takes the places posted in the last N days from the `data` branch and, for each, lists the photos in the Wikipedia article and in the Commons category **named exactly like the article** (a shorter name can be a different place: a "Livingston" category held a Scottish hospital). A photo is accepted only if it passes, in order:

1. **Licence:** the same rules as `pipeline/image_sourcer.py` (it calls that module's own check): hosted on Commons, CC0 or public domain, no attribution, no rights warning, JPEG or PNG.
2. **Size and shape** (`pipeline/photo_filter.py`): at least 800x500 pixels, and a width to height ratio between 0.6 and 2.2, so thin strips (X crops them badly) and tiny files fail. No map location is required, since most photos have none.
3. **Name:** a file or description that says flag, coat of arms, map, logo, icon or similar (including Ukrainian, Spanish, German and other spellings) is dropped without cost.
4. **AI check:** Claude Haiku looks at the photo with its name, description and where it came from, and says whether it is a real photograph, whether it shows this place (yes, no or unsure; only yes is accepted), and whether anyone in it could be recognised (a clear face rejects the photo; distant figures and crowds do not). It exists because a licence check cannot tell that an article's only photo is of another town. At most 12 photos per place are sent. Without `ANTHROPIC_API_KEY`, or with `--no-ai`, this step is skipped and the report says so. Haiku has no server-side fallback after a safety refusal, so `pipeline/llm.py` leaves the `fallbacks` setting off for it; a photo whose check is refused or fails is simply not accepted.

**Is the cheap model good enough?** With `--compare` (the workflow's `compare_models` option, on by default) Claude Sonnet judges the same photos as a reference. The Haiku answer still decides, but the report ends with where the two differ. The two kinds of disagreement cost different things: a photo Haiku accepts and Sonnet rejects is a wrong photo that could be posted (the expensive error), and one Haiku rejects and Sonnet accepts is a good photo lost (a cheap error, since a place needs few). If Haiku lets wrong photos through, the options are to run Sonnet only on the photos Haiku accepts (a two-step check) or to use Sonnet throughout.

It prints the accepted photos with what each shows, why the rest were rejected, and token counts (never dollars: the log is public). Small copies of the accepted photos are attached as a downloadable artifact. It posts nothing and changes no state. The same checks are meant to be reused when posts can carry several photos; production posts do not use them yet, and photos stay off by default.

### 6.5 CI

`ci.yml` runs `ruff`, the test suite on Python 3.11 and 3.12, and a check that no hand-picked place is listed twice. It needs no secrets: Claude, Wikipedia and X are faked, and integration tests use a real embedded Postgres.

## 7. Cross-cutting concerns

**LLM access (`pipeline/llm.py`).** Two entry points: `parse` (Opus, structured output validated by a Pydantic model) and `web_search_citations` (Sonnet with the web search tool, returning cited passages). Both share a semaphore of six in-flight requests per event loop, record tokens per model, and enable the server-side fallback beta so a refused request can be retried on a fallback model. A remaining refusal raises `LLMRefusalError`, which the orchestrator turns into a skipped candidate. A search turn that pauses is resumed up to three times.

**Cost visibility.** Every Claude request, web search and X post is added to a ledger keyed by place (`pipeline/costs.py`; a context variable keeps places researched in parallel apart) and saved to the `costs` table when a stage finishes, even if the stage fails. Costs never appear in a post, a reply, a preview issue, the repository or a public log (see 6.3). The end-of-run usage line shows dollars on a local run and tokens only on Actions.

**Wikimedia etiquette.** All requests send a User-Agent with a contact address (or get a 403), and HTTP 429 responses are retried after `Retry-After`, capped at 60 seconds.

**Failure containment.** Network errors in the selector skip an article instead of failing the run. Model refusals and unusable drafts skip the candidate. A failed image is left off, but a post with no image at all is not sent (3.6). A reply failure leaves the main post without its reply rather than risking a duplicate post.

**Safety against accidental posting.** Nothing publishes unless `DRY_RUN=false`, which only `--publish` (with a typed confirmation) or `PUBLISH_TO_X=true` set. Tests fake X entirely.

## 8. Design decisions and trade-offs

Each entry says what was chosen, what it buys, and what it costs.

### 8.1 Two yes/no gates instead of a score

- **Chosen:** corroborated and has_angle, both required (replaced a weighted 0–10 score, PR #6).
- **Why:** the score was a soft judgement with placeholder weights, and totals clustered at 9–10 even after the rubric was tightened. Binary questions with a written reason are easier to audit and harder to drift.
- **Cost:** no ranking. A marginal place and an excellent one both pass, and there is no "best of today's candidates" step. The gate only protects the floor, not the ceiling.

### 8.2 Independent corroboration, with Wikipedia and mirrors blocked

- **Chosen:** web search excludes Wikipedia, Wikidata, DBpedia and known mirrors; gate 1 needs support from outside Wikipedia.
- **Why:** Wikipedia is the seed. If a mirror counted as a second source, a claim could corroborate itself.
- **Cost:** the blocklist is a hand-maintained list of domains. A new mirror it does not know about would slip through. Some places have good coverage only on Wikipedia and are rejected, which narrows the pool toward places with press coverage.

### 8.3 The brief is the only truth

- **Chosen:** the writer works from the brief alone, and the fact checker compares drafts to the brief, not to the world.
- **Why:** it makes accuracy a checkable property of a text rather than a hope about model memory. Source tags make the chain from claim to source visible.
- **Cost:** errors in the brief pass through. If the synthesis mistranscribes a source, or a web page is wrong, the fact check will approve the repeated error. The check guards against the writer inventing, not against the brief being wrong. It also costs more calls: one per draft, and up to three drafts.

### 8.4 Model split: Sonnet for search, Opus for judgement

- **Chosen:** Sonnet runs web search; Opus does synthesis, gates, writing and fact check (PR #9).
- **Why:** search reads tens of thousands of tokens per call and is most of the cost (about $0.24 of research per place on Sonnet). Finding and quoting sources needs less judgement than deciding what is true.
- **Cost:** the weaker model decides which sources the rest of the pipeline sees. A poor search result cannot be repaired downstream. The price table in `llm.py` is hand-maintained and goes stale.

### 8.5 Basic web search tool

- **Chosen:** `web_search_20250305`, not the newer version.
- **Why:** the newer tool ran searches in a code sandbox where failed attempts consumed the search budget, and its text came back without citations, so no sources could be extracted.
- **Cost:** pinned to an older tool version that may be retired. Revisit if citations are fixed upstream.

### 8.6 Three narrow searches rather than one broad one

- **Chosen:** origin, livelihood and daily life as separate concurrent searches.
- **Why:** narrow questions return faster and between them cover more, which is what the corroboration gate needs.
- **Cost:** three times the search fee and some duplicated sources (deduplicated by URL and snippet afterwards).

### 8.7 Writer decides length, capped at two (replaced by 8.22)

- **Chosen (until December 2026):** one post, or a hook and one reply. The closing reply with the sources made three posts in all. The cap was four until November 2026.
- **Why:** with a cap of five, every thread came back as five, and with four most came back as four. A cap forces choosing what to leave out. Most readers see only the first post, so the hook carries the most weight, and each post costs money on X.
- **Cost:** rich places lose more material: the reply has 280 characters for the whole answer. The reply cannot spill into the sources post; an allowance like that would be used every time.

### 8.8 Fact check on every draft, with a bounded rewrite loop

- **Chosen:** up to two rewrites, then drop the place (PR #19).
- **Why:** unattended posting needs a hard stop on unsupported claims. Dropping the place is cheaper than a public error.
- **Cost:** a model checking a model. A false positive wastes a rewrite; a false negative posts. A second Opus call per draft adds cost and latency. Failed places are marked `skipped` permanently, even if a different draft might have passed.

### 8.9 No hosted database; state as git files

- **Chosen:** JSON-lines per table on a `data` branch, loaded into a throwaway embedded Postgres each run (PR #7).
- **Why:** nothing to sign up for, nothing that expires or goes cold, every change reviewable in `git log`, and the same code runs locally and in CI. Earlier options (throwaway container, Actions cache, a `DATABASE_URL` secret) lost history or needed an account.
- **Cost:**
  - Whole-database rewrite each run, so it is fine at hundreds of rows and will not scale to millions.
  - Concurrency is by convention. The workflow's `concurrency` group serialises Actions, but a local `--shared` run at the same time as the workflow can produce a non-fast-forward push.
  - Article text is dropped from saved state, so a `researched` candidate resumed on a later run has its brief but not its extract. That is fine, since the brief is the only thing downstream uses.
  - Postgres is used mainly for its SQL and JSONB. A lighter store (SQLite) would work, but the Postgres code was already written and `jsonb_populate_recordset` makes the import a single statement.
  - The `data` branch holds plaintext history of every brief. That is public if the repository is.

### 8.10 Preview-first, and "what was previewed is what gets posted"

- **Chosen:** dry runs store content and mark the candidate `approved`; a real run publishes that exact text first.
- **Why:** previews are not wasted, and what the owner read is what goes out. Preview mode is the default, so nothing posts by accident.
- **Cost:** `approved` is still automatic, so a preview you ignore is posted by the next real run. The owner can veto by adding the `rejected` label to the issue, but there is no required approval step. Requiring one would stop the account posting on days the owner doesn't look. Rejection is keyed on the Wikipedia URL in a hidden marker, so editing that line out of an issue body disables it, and it only takes effect on the next run.

### 8.11 Variety by ordering the queue

- **Chosen:** places already researched and assessed form a queue, and a run posts from it before researching anything new. Variety only orders the queue: a different continent than the last post first, then a different story type, then the oldest. Parallel batches are spread across story types. Until December 2026 a same-continent candidate was parked and new places were researched instead; the owner preferred to use up research already paid for, and to be able to post several from the queue in one run.
- **Why:** an account that posts five islands in a row loses its audience, but research costs money and a queued place should not wait indefinitely.
- **Cost:** it is a soft rule. When the queue holds only places on the last post's continent or of its story type, one of them is posted anyway, so two posts in a row can share a continent or a story type. "Region" is a continent, which is coarse. `variety_log` is written on each real post but the rule reads from `posts` joined to `candidates`, so the table is currently write-only.

### 8.12 Map cards over photos

- **Chosen:** a locator card drawn from public-domain Natural Earth data, on by default. The map reaches at least 2,500 km in every direction and is drawn in light blue and green, with the text panel dark; city names that would overlap are left off (the nearest major city never is). At 1,200 km an island off Chile showed only a strip of coast that could have been anywhere. Photos are an add-on after the cards, never a replacement, limited to CC0 and public-domain Commons files with no recognisable person (PR #21, #31).
- **Why:** no licence risk, consistent look, alt text we author ourselves. Posting to X grants X a sublicensable licence that CC BY and CC BY-SA cannot pass on, and attribution slips under older CC versions terminate the licence.
- **Cost:** a map is less evocative than a photo. Places without Wikipedia coordinates get no card. Mislabelled Commons files remain a residual risk: the licence check trusts the label an uploader gave, and the owner accepted that when turning photos on (November 2026). The photo checks are model judgements and can be wrong in both directions. A previewed post's photos are searched again when it is published, so they can differ from the preview. The card depends on installed fonts (DejaVu on the runner, Arial on macOS), so cards differ slightly by machine.

### 8.13 Naming the source instead of linking it

- **Chosen:** the sources line (in the closing reply until December 2026, now in the main post) says "Source: Wikipedia, “Title”" with no URL (`SOURCE_LINK=false`).
- **Why:** X is pay-per-use, about $0.015 for a plain post and about $0.20 with a link.
- **Cost:** readers must search for the source. Until the footer named the other outlets, it said only "Wikipedia" even when most facts came from elsewhere, so a reader checking Wikipedia could not find them (it happened with Bhilai's vacant-house count). The outlet list is the writer's own report of what it used and is not independently checked. The first live run named ten outlets from their web addresses ("Alaska; Iseralaska; Army; Weebly"), which told a reader nothing, so the list is capped at three and named by a model; a model can still misname an unfamiliar site.

### 8.14 A post whose reply fails counts as posted

- **Chosen:** the main post is recorded as posted before the wait for its reply; if the reply fails, the place stays posted. (For threads, before December 2026: if reply 3 failed, the place was recorded as posted.)
- **Why:** the main post is public. Retrying it would publish it twice.
- **Cost:** a post can stay up without its reply and poll. There is no repair step.

### 8.15 Resumable by construction

- **Chosen:** every stage persists before the next starts; up to five candidates are prepared per run; failed runs still save state.
- **Why:** expensive work (research is most of the money) is never repeated, and a crash after a post never causes a repeat.
- **Cost:** more states to reason about. While researching or assessing, a temporary API error (5xx, rate limit, timeout, dropped connection, a Wikipedia error) leaves that candidate as it was and the run moves to the next one, so the place is retried on a later run. A request the API rejects outright (a non-credit 400) skips the place, since retrying would fail the same way. Out-of-credits and bad-key errors stop the run, because every later call would fail too. A temporary error while *writing* a post (after the place is ready) still ends the run.

### 8.16 Scheduling around GitHub's delay

- **Chosen:** a daily Claude job calls `workflow_dispatch` (with `scheduled=true`) at 7:45am America/Los_Angeles, so research and writing are done before the posting window (8.23) in both winter and summer. There is no GitHub cron. The scheduled run skips itself if any run already ran the pipeline in the last 12 hours.
- **Why:** GitHub's scheduled runs kept getting later. At first a cron at 09:17 UTC landed near 14:30 (about five hours late; 6 to 10½ hours from 28 Oct to 9 Nov). By December runs started 15 to 21 hours late (21:20 to 06:34 UTC) and 9 Dec did not run at all. Dispatched runs start within about a minute. The first plan (PR #116) used cron-job.org at 14:25 UTC; the owner preferred not to add another outside service and token, and Claude already has GitHub access that can dispatch workflows. A late GitHub cron was kept as a backup at first, then removed at the owner's request (Dec 18): a missed day is acceptable, and the backup and its skip check were extra moving parts. Alternatives: cron-job.org or Cloudflare (another account and an expiring token).
- **Cost:** depends on the daily Claude job running; Claude says runs between 6 and 9am Pacific can start a little late. If it fails, no post goes out that day. The 12-hour check costs a few Actions API calls per scheduled run. The scheduled run skips if a hand-started run in the last 12 hours ran the pipeline.

### 8.17 Cost recorded per place, in a private database outside the repository

- **Chosen:** each place has cost rows by stage (web search, search fee, brief, gates, writing, fact check, x posting). The cost of a post is the sum over its place, including research done days earlier. Rows are copied at the end of each run to a separate private Postgres, reached through the `COST_DATABASE_URL` secret.
- **Why:** per-run cost is misleading: a day with a ready candidate costs a few cents, a day that researches several costs dollars, but the research was for later posts. And the owner wants spend completely outside the codebase while the repository stays public so it can be shown.
- **Alternatives:** encrypting the rows into files on the `data` branch (it was built first, then replaced: the figures were unreadable but still in the repository, a lost key lost the history, and dashboards would have been awkward); making the repository private (simplest, but it hides the project); an Actions artifact (readable by any signed-in GitHub user on a public repository); a database on the owner's machine (the daily run happens on GitHub, so the data would still have to travel).
- **Cost:**
  - **Two more accounts to keep:** a hosted database, with whatever limits and inactivity rules its plan has, and a mail provider for the weekly report. The SMTP password is a secret that can send mail as the report address; use a send-only key. If it is unreachable at the end of a run, that run's costs are lost: they are not kept anywhere else.
  - The connection string is a secret with write access to that database. Keep it out of the repository, chat and logs.
  - Local runs without `--state-dir` do not reach the cost database.
  - Run logs from before this change still show dollar estimates, and can be deleted from the repository's Actions page.
  - The figures are estimates: token prices and the search fee are constants in `pipeline/llm.py`, and X's per-post rates are constants in `pipeline/costs.py`. They go stale when prices change. The X figure assumes every part of a thread was sent. X media upload is not counted.
  - Posts made before tracking began have no cost rows and are listed without a cost.

### 8.18 A key-facts card, with three checks on every figure

- **Status:** switched off by default in November 2026. The owner found the same figures easier to read as lines of text in the first post than on an image, and text saves two Opus calls a post. The first post now carries up to three numbered figures, held to the exact-digits check in code and to the posts' fact check. `FACTS_CARD=true` brings the card back.
- **Chosen:** after a post is written, a model picks up to six striking figures from the brief. It is told today's date and to skip predictions and deadlines that have passed. A figure reaches the card only if (1) it and its caption are short enough to draw, (2) every number in it appears in the brief as a whole number, exactly as written, checked in code ("80" inside "280" does not count, and a figure the brief spells out in words is dropped), and (3) the same fact check the posts go through finds it supported. Only the first year or date among them is kept (the model flags years, and a bare year with a caption starting "year" counts too), so the card is not a timeline. Three or four survivors make a card; fewer means no card. All captions on a card are drawn at one size. The figures are saved with the post (`posts.facts`), so a previewed post is published with the same card.
- **Why:** public-domain photos of remote places are scarce and rarely show daily life, while every brief already holds concrete, sourced figures. A drawn card has no licence risk and is always about the right place.
- **Cost:** a wrong figure on an image is a public error that cannot be edited, which is why there are three checks, but two of them are model judgements, and an error in the brief itself still passes (8.3). Two more Opus calls per post (an estimated 3 to 5 cents, not measured). The card can repeat a figure the thread already gives. The cards' colours changed with it (black and greys, with yellow, orange and red accents), which also changed the map card and the profile art drawn from the same palette.

### 8.19 Reply ideas are emailed, not posted (removed Dec 2026)

- **Removed:** the owner turned the job off in Dec 2026. Reply scouting moved to Grok scheduled tasks outside this repository, which overlapped with it, and its top picks were sometimes off-topic. The workflow, `pipeline/reply_finder.py`, `scripts/reply_ideas.py` and the `suggested_posts` table are gone. The record below is kept for history.

- **Chosen:** a daily job that finds up to 3 popular geography posts and emails a drafted, fact-checked reply for each; the owner posts by hand.
- **Why:** the account's posts get very few views, and replying under bigger posts is the usual way to be found. X's rules forbid automated replies, so a person has to send them. Email keeps the drafts out of the public repository and its logs.
- **Alternatives:** posting the replies automatically (breaks X's rules and risks the account); filing them as issues (public); reading more posts (each read is billed, so the cap is 50 a day in code).
- **Cost:** about 50 X reads a day (an estimated $0.25 at $0.005 a read, a constant in `pipeline/costs.py` that may be out of date) plus, per tried post, one Sonnet search and two Opus calls. These costs are not in the per-place cost database, only in the email. The search wording is a guess and may return few posts about places; tune it with `REPLY_IDEAS_QUERY`. The fact check proves only that the reply matches what the search found. The job pushes to `data` too, so it shares the daily post's concurrency group; if a third run queues in that group, GitHub cancels the waiting one. The schedule depends on GitHub's delay and on daylight saving: the cron has to be moved by an hour in summer (6.6), and a 12-hour search window means a post can be most of a day old by the time the owner replies.

### 8.20 Never post without an image; aim for two

- **Chosen:** the map card stays the first image. When a place has fewer than two images, the key-facts card is added as the fallback second image, although it is switched off otherwise. A place with no image at all is skipped (issue #100). `REQUIRE_IMAGE=false` turns both off.
- **Why:** the audit of all 56 posts on 6 December 2026 found a median of 36 views for posts with two or more images, 15 with one, and 6 with none (none of the 9 posts without an image reached more than 8). It is the clearest signal the account has. Two images are a target, not a requirement: the facts card's checks are not loosened to reach it (8.18).
- **Cost:** the audit shows a correlation, not a cause: places that have photos may be more striking anyway. Two more Opus calls (an estimated 3 to 5 cents) for each place with no usable photo, which is most of them. Places without coordinates, photos or three checked figures are no longer posted. The count recorded in the post's issue is the images planned; one that fails to upload is in the run log, not the count.

### 8.21 A "Would you live here?" poll on the reply

- **Chosen:** the reply posted 5–10 minutes after the main post carries the poll (issue #102), with four fixed options for 24 hours; the main post ends with the question as text. Until December 2026 it was on the closing sources reply of a thread. Votes are read back once a week by the clean-up job and written into the post's issue.
- **Why:** the 6 December 2026 audit found 4 likes and no reposts, bookmarks or quotes across 56 posts: X has no interaction to amplify. A poll is a one-tap way to engage. Putting it on the reply costs no extra post. X refuses a poll on a post with images (the `poll` and `media` fields of `POST /2/tweets` exclude each other), and the owner chose to keep the images on the main post (posts with two images had about six times the views of posts with none). Fixed options need no extra Claude call and nothing new to fact-check; options written for each place can come later if polls get votes.
- **Cost:** X's documentation does not say whether a reply can carry a poll; this is untested until the first real post. A refused poll falls back to the reply without it, and the issue records the refusal. Reading votes costs a few post reads a week. The poll sits in the reply, which a reader sees only by opening the post.

### 8.22 One long post and a short reply, instead of a thread

- **Chosen:** the account has X Premium, so a place is one long post: hook, place and description, up to three numbered figures, a 2–4 sentence history, the sources and the closing lines, aiming for 1,200 characters (1,500 at most, on the last try). Then a reply of at most 240 characters with one extra fact, posted 5–10 minutes later.
- **Why:** owner's decision (December 2026). Few readers opened threads past the first post; a long post keeps everything, including the sources, in one place, and the late reply puts the post back in front of people who have already seen it. Hashtags, @mentions and links are refused in code to keep the tone factual and the cost at the plain-post rate.
- **Cost:** X shows only about the first 280 characters before "Show more", so the hook carries the post. Whether X's API accepts posts over 280 characters for a Premium account was not tested before the change; the first real post will show it (a refused post fails the run with the place still queued). Waiting for the reply keeps the Actions job running 5–10 minutes longer. Old thread previews in the queue are written again, at the cost of one more writing and fact-check call each.

### 8.24 A short post that ends on a question, with the sources in the reply

- **Chosen:** the main post aims for 700 characters (900 on the last try): a short hook (the writer drafts three and picks one), the place line, at most two figures, a 2–3 sentence story and a question about the place. The sources line moved to the reply, after its extra fact. "Would you live here?" left the main post; it stays as the reply's poll.
- **Why:** owner's decision (December 2026), after outside feedback and a comparison with a much larger geography account. The 1,200-character posts read like Wikipedia; hooks were often dense or needed context ("a railway rivalry that stopped mattering two years later"); the best fact sometimes sat in the reply, which few people see; and "Would you live here?" gave no reason to answer. A question tied to the story gives readers something to argue about. The question is fact-checked with the post.
- **Cost:** less room for figures and history, and the sources are one click further away. Previews already approved in the old format are posted as written. Hashtags and @mentions stay refused: hashtags add little reach on X now, and X's automation rules forbid unsolicited mentions.

### 8.25 Map cards that show the oddity, and more border oddities

- **Chosen:** the map card draws country borders (Natural Earth 1:10m admin-0 outlines, public domain, outer rings only, rounded to about 100 m) and shades the place's country; the smallest outline holding the place wins, so an enclave like Llívia is shaded as Spain, not France. When the piece of land the place is on is smaller than a twelfth of the map's radius, a close-up of that piece (6 to 400 km across, with a scale bar) goes in the map's top-left corner. The writer may add a `map_note` of at most 70 characters ("Cut off from Angola by a strip of DR Congo"), fact-checked with the post as post 3, drawn across the foot of the map, added to the alt text and saved in `posts.map_note` so a previewed post gets the same card. New research tries `border_oddity` with weight 2 (first among five story types 2 times in 5 instead of 1 in 5), and six border places were added.
- **Why:** owner's decision (December 2026), after comparing with a much larger geography account whose best posts are one odd fact plus a map that proves it. At the 2,500 km scale (8.12), an exclave such as Cabinda sat under the place's dot, so the map proved nothing.
- **Cost:** the map data file grew from 0.3 MB to 2.9 MB, and a card takes about a second to draw. Natural Earth leaves out the smallest enclaves (Baarle's), and a place just outside an outline (some coastal villages) gets no shading or close-up. Places already queued or pending are not reordered; the weighting applies only when new places are picked.

### 8.26 A narrower theme: impossible places, and why people stay

- **Chosen:** four story types instead of seven. `ghost_town`, `company_town` and `colonial_resettlement` are gone; the seven resettlement places that fit moved to other types. Empty places, staff-only stations and the second half of split towns were taken off the lists, and 127 places were added, for 284 hand-picked (about 247 not yet posted). The angle gate now asks that people live there today. `border_oddity` went from weight 2 (8.25) to 0.75, about 1.5 posts a week. The hook is a punch line of at most 100 characters (was 130), and the follow line names the theme.
- **Why:** owner's decision (23 December 2026). The account had few views, and ghost towns nobody lives in did not answer its own question. Borders alone would have lasted about a month. The crawled ghost-town category also produced mostly films and lists.
- **Cost:** two of the three crawled story types are gone, so the lists must be topped up by hand; only `isolated` still found places itself (until 8.29). A shorter hook leaves less room for context, so the place line has to carry it. The stricter gate may skip more researched places.

### 8.27 A satellite picture first, when the view is striking

- **Chosen:** before each post, look for a Copernicus Sentinel-2 view of the place. Scenes of the last three years are listed from the public `sentinel-cogs` bucket on AWS, for the place's own tile and its neighbours (tiles overlap). Scenes that do not cover the place, are over 40% cloud or have the sun below 20° are dropped. For the 24 least cloudy, the scene's own land-cover layer gives the cloud and shadow over the place at 8, 16 and 32 km from top to bottom; a view with over 3%, or partly outside the scene, is dropped. The two clearest scenes are drawn, exposed for the view rather than with the scene's fixed exposure (which turned deserts white). Sonnet sees up to six small views with the post's text and picks one or none. The name, a scale bar and the credit are drawn on it, and it goes in front of the map.
- **Why:** owner's decision (26 December 2026), after a comparison with a larger geography account and three hand-made samples. Half of the eight posts before it had no photo, because few photos of remote places are free of conditions (8.12). Satellite scenes cover almost every place.
- **Licence:** the Copernicus notice allows reproduction, publication and adaptation if the source is named, so the credit is part of the drawing code. This is the only image that needs a credit; CC BY photos are still refused.
- **Cost:** one Sonnet call with up to six 800-pixel images, an estimated cent or so a post, and 10 to 25 seconds. `rasterio`, `mgrs` and `numpy` are new dependencies. Pixels are 10 metres, so most small towns are specks and should be refused; whether Sonnet is strict enough is a judgement to watch in the first posts. Nothing marks the village or a border, because the coordinates and outlines at hand are not exact enough at this scale. The view is chosen again when a preview is published, so the picture can differ from the previewed one. The bucket is a public service with no guarantee; without it, posts go out as before.

### 8.28 A dated schedule before random picks

- **Chosen:** `config/schedule.yaml` gives each day a place and lists spares in order. The run follows it before the queue and the random pick. Later days' places are kept out of random picks.
- **Why:** a December 2026 review of all 263 unposted places found that random picks would use only about 3 of the 30 best in the next 30 days, and about 13 weak ones. The owner asked to decide which place goes out when.
- **Alternatives:** a score per place in `seed_categories.yaml` (no control over the date); putting the places in the `candidates` queue on the `data` branch (hidden from review, and its order is set by the variety rule).
- **Cost:** variety is now the job of whoever edits the file: the run does not check that neighbouring days differ. A place that fails its checks costs its research and moves a spare up. A day missed altogether is posted only when a later day's place fails, or once the dates run out.

### 8.29 Weak places removed, and nothing crawled

- **Chosen:** 91 hand-picked places with a thin story, or one a stronger place tells better, were taken out of `seed_categories.yaml`. So was the only crawled category, `Road-inaccessible_communities`; the two strong places that came only from it (Lamu, Scoraig) are now listed by hand. 195 places are left, about 154 not yet posted.
- **Why:** owner's decision (27 December 2026) after the review in 8.28. The crawled category mostly gave Sydney-area suburbs.
- **Cost:** no story type finds places by itself any more. The lists last about five months at one post a day, then must be topped up by hand.

### 8.30 An AI-generated aerial picture after the map, disclosed in the reply

- **Chosen:** once a post is written, Haiku takes the country and two to four physical features from the research brief, and Gemini (`gemini-nano-banana-3`, 16:9, 1K) draws a photorealistic aerial view from them. The map leads the post, then this picture, then the satellite picture, facts card and photos, up to four. `run_publish` adds "Aerial view imagined with AI, based on real facts about the place." under the sources line in the reply, and the alt text says it is AI-generated. A preview is saved without that line, since publishing it makes a new picture. With no aerial picture, the older order holds: satellite picture, then map (8.27). The step never raises, and gives up after 200 seconds.
- **Why:** owner's decision (1 January 2027) after seeing samples of three recent places. Two of those three had led with only a map.
- **Cost:** about $0.03 a picture plus a fraction of a cent for Haiku, recorded as the stages "aerial image" and "aerial details". The samples looked like real photographs, but the buildings and land are invented and nothing checks them, which is why the line can't be switched off. The owner preferred it to a label in the picture's corner. Few people open the reply, it arrives 5 to 10 minutes after the post, and a picture shared on its own, or a reply X refuses, carries no visible notice. A place that is previewed and then posted gets a new picture, so the posted one differs from the previewed one. X's own "made with AI" flag is not set: `tweepy` 4.17 can't send it.

### 8.23 A posting window, waited for inside the run

- **Chosen:** the run starts at 7:45am Pacific as before, does its research and writing, then waits until a random minute between 8:30 and 9:30am Pacific (`POST_WINDOW`). After the window it posts at once.
- **Why:** owner's choice of posting time. Waiting inside the run needs no change to the Claude job that starts it, and research (several minutes, sometimes failing over to the next candidate) is finished well before the window. A random minute avoids posting at exactly the same time every day.
- **Previews:** a hand-started run with the `preview` input files a preview issue and posts nothing, even with `PUBLISH_TO_X` on. Its run title ends in "(preview)", and the scheduled run's 12-hour check leaves such runs out, so a preview in the evening does not stop the next morning's post. The previewed place becomes `approved` and is what the next real run posts.
- **Cost:** the Actions job stays open for up to about 1¾ hours each day (free on a public repository). While it waits, other runs in the `daily-post` concurrency group queue behind it.

## 9. Known gaps and risks

These come from reading the code and are worth deciding on, not necessarily fixing.

1. **Approval is optional.** Anything that passes the gates is eligible to post unless the owner adds the `rejected` label to its preview issue before the next run (issue #41). Ignoring a preview means it is posted.
2. **Brief errors are invisible to the fact check** (8.3). The weakest link is the synthesis step and the search results it reads.
3. **Wikipedia is both the seed and a source tag.** Gate 1 enforces one independent source, not two. A single weak web page is enough.
4. **`variety_log` is unused for decisions** (8.11).
5. **Writing and publishing errors still end the run.** Temporary API errors during research and assessment are now handled per candidate (issue #45), but the same error while writing a post or fact-checking it is not. State is still saved, and the next run resumes.
6. **Blocklist and tool versions are pinned by hand** (8.2, 8.5), as is the model price table.
7. **State rewrite and push race** (8.9) if a local shared run overlaps the workflow.
8. **Cost figures are estimates** (8.17). Prices are hand-kept constants and X media upload is not counted. If the cost database is unreachable at the end of a run, that run's costs are lost.
9. **Single platform, single account.** `publisher.py` talks to X directly.

## 10. Extension points

| To add… | Touch |
|---|---|
| A story category | `config/seed_categories.yaml` (then `scripts/verify_seed_places.py`); no code change |
| A table or column | `db/schema.sql` as an idempotent statement; add the table to `TABLES` in `db/state.py` |
| A publishing platform | an interface in `pipeline/publisher.py`; its own length rules next to `pipeline/xtext.py` |
| A new editorial rule | a gate in `pipeline/assessor.py` (a field on `Assessment` and its prompt) |
| A new brief source | `pipeline/researcher.py`: add its text to the synthesis input and give it a tag |
| A new cost category | `pipeline/costs.py` (`add`) at the point the cost happens; the report picks up new stages by name |
| Required approval (not just veto) | `pipeline/review.py`, `.github/workflows/post.yml`, `scheduler/run_pipeline.py` |

The full list of planned work, with rationale, is in `CLAUDE.md` under "Potential next features".
