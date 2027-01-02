# CLAUDE.md

Guidance for Claude Code in this repository. The README is the user-facing manual; this file records how the project is built, the decisions behind it, and the conventions to keep.

## What this is

An automated X (Twitter) account that posts one "Why do people live here?" explainer a day about a place that seems impossible to live in, and why people stay. Pipeline: pick a place from Wikipedia → research it → two yes/no editorial gates → write and fact-check the post → publish to X with a map card. Runs daily on GitHub Actions; state lives on a `data` git branch.

## Commands

```bash
pip install -e ".[dev]"                          # install (Python >=3.11)
pytest                                           # all tests; integration tests start their own embedded Postgres
ruff check .                                     # lint (line length 100, target py311)
python scripts/run_local.py --posts 3            # dry-run preview, embedded Postgres in .dryrun-pg/, needs only ANTHROPIC_API_KEY
python scripts/run_local.py --publish            # post to X for real (asks for confirmation)
python scripts/run_local.py --shared             # use the repo's `data` branch as state (fetch before, push after)
python -m scheduler.run_pipeline --posts 3       # against $DATABASE_URL (apply db/schema.sql first)
python scripts/verify_seed_places.py             # after editing hand-picked places in config/seed_categories.yaml
python scripts/x_check.py                        # verify X credentials without posting
python scripts/x_authorize.py                    # get a token for a different X account (PIN flow)
```

## Layout

- `pipeline/candidate_selector.py` — reads `config/seed_categories.yaml` (Wikipedia categories crawled one subcategory deep, and/or hand-picked `places`), structural filter, variety rotation.
- `pipeline/schedule.py` + `config/schedule.yaml` — which place goes out on which day, then spares in order; followed before the queue and any random pick.
- `pipeline/researcher.py` — Wikipedia article + three concurrent Claude web searches (origin, livelihood, daily life) → research brief with every claim tagged by source; records region.
- `pipeline/assessor.py` — the two yes/no gates.
- `pipeline/content_generator.py` — writing, X-length check, fact check, rewrite loop.
- `pipeline/xtext.py` — X's character counting.
- `pipeline/map_card.py` + `pipeline/data/natural_earth.json.gz` — locator card image.
- `pipeline/facts_card.py` — key-facts card next to the map: figures picked from the brief, digits matched in code, then the posts' fact check; drawn with the map card's palette; saved in `posts.facts`.
- `pipeline/photos.py` — up to two photos added to the first post after the cards: searches the article and the exact Commons category, applies the licence rules in `pipeline/image_sourcer.py` and the checks in `pipeline/photo_filter.py` (size and shape, not-a-photo names, Haiku check that a photo shows the place and no recognisable person; `--compare` runs Sonnet alongside), `scripts/check_images.py` + `.github/workflows/image-check.yml` — read-only report of the photos that pass every check for recent posts.
- `pipeline/satellite.py` — satellite picture added when the view is striking: finds clear Sentinel-2 scenes on a public AWS bucket, cuts out views at three distances, Sonnet picks one or none, draws the name, scale bar and credit.
- `pipeline/aerial.py` — AI-generated aerial picture on every post, after the map (Gemini `gemini-nano-banana-3`, needs `GEMINI_API_KEY`), disclosed in the reply; called from `scheduler/run_pipeline.py` just before publishing; never raises.
- `pipeline/publisher.py` — X v2 API via tweepy.
- `pipeline/preview.py` — preview / posted issue bodies.
- `pipeline/llm.py` — model names, token/cost accounting.
- `pipeline/costs.py` — per-place cost ledger; `db/cost_store.py` copies it at the end of a run to a separate private database (`COST_DATABASE_URL` secret), never into the repository; `scripts/cost_report.py` builds the report, and `.github/workflows/weekly-cost.yml` + `scripts/send_report.py` email it every Friday (never printed in the public log).
- `scheduler/run_pipeline.py` — orchestrates a run, resumption, `--posts`, `--parallel`.
- `db/schema.sql` (idempotent, applied every run, contains migrations), `db/client.py`, `db/state.py` (JSON-lines export/import of tables).
- `assets/` — profile picture and banner, drawn by `assets/make_profile_images.py`.
- `.github/workflows/post.yml` (daily run), `ci.yml` (ruff + tests on 3.11 and 3.12); `scripts/close_posted_issues.py` (closes open "Posted:" + `posted` issues, reading poll votes first) runs as the last step of `post.yml` on Sundays, 6am–6pm Pacific only, so notifications never come at night.

## Key decisions (and why)

### Editorial quality
- **Two yes/no gates replaced the 0–10 score** (PR #6). A place posts only if (1) the central answer is backed by a source independent of Wikipedia, and (2) there is a real "why would anyone live there?" story that the brief answers. The weighted score was a soft judgement with placeholder weights, and totals clustered at 9–10 even after a stricter rubric (PR #4).
- **Wikipedia and its mirrors are blocked from web search** (Kiddle, Grokipedia, Wikiwand, ...). A mirror counted as "independent" would let Wikipedia corroborate itself and pass gate 1.
- **One short post plus a self-reply** (Dec 2026, the account has X Premium; was a 1,200-character long post with the sources, before that a thread). Layout: punch-line hook (≤ 100 characters, aim 70: sets up what the reader expects, then breaks it, surprise last; writer drafts three and picks one), "[Place], [one-line description]", up to 2 numbered figures, 2–3 sentence story, a question about the place's story (not "Would you live here?", which is the reply's poll) + "Follow for a new impossible place every day, and why people stay." Aim 700 characters (`TARGET_POST_LENGTH`; 900 allowed on the last rewrite only). The reply is one extra fact (≤ 240 characters) not in the post, fact-checked with it, then "Sources: ...". Best material goes in the post, never the reply. No hashtags, @mentions or links (checked in code).
- **Fact check on every draft** (PR #19): each claim is compared with the brief; any unsupported number, name, date or quotation sends it back, up to twice. Still failing → place not posted. The writer works from the brief only.
- **Hooks** are the single most surprising, counterintuitive fact; X shows only ~280 characters before "Show more".

### Cost
- **Web search runs on Sonnet (`claude-sonnet-5-5`); brief, gates, writing and fact check on Opus (`claude-opus-5-5`)** (PR #9). Search reads tens of thousands of tokens per call and is most of the cost (~$0.24 for one place's research on Sonnet).
- **Every run prints token use and estimated cost** (excludes Anthropic's per-search fee).
- **X is pay-per-use**: ~$0.015 per plain post, ~$0.20 per post with a link (Oct 2026). So the sources line **names** the source article instead of linking (`SOURCE_LINK=false` default), and the photo credit has no links.

### Publishing behaviour
- **What was previewed is what gets posted.** A dry-run preview marks the candidate `approved`; the next real run publishes that exact text first. The owner can veto a preview by adding the `rejected` label to its issue (`pipeline/review.py`); the next run marks that place `skipped`. Rejection is a veto, not a required approval.
- **The main post is recorded as posted before the 5–10 minute wait for its reply** (`REPLY_DELAY_MINUTES`), so it is never published twice; a failed reply is logged, never raised.
- **Posting window** (`POST_WINDOW`, default `08:30-09:30` America/Los_Angeles): the 7:45am run researches and writes, then waits for a random minute in the window; after the window it posts at once. The workflow sets it only for scheduled runs (`off` for hand-started ones); `run_local.py --publish --now` skips it.
- **Zero decimals dropped** (`xtext.tidy_numbers`, owner's request): "6.0 km" → "6 km" in the post, reply and facts card, applied in `run_publish` after the digit and fact checks (the brief keeps "6.0").
- **Old thread previews** (no `posts.reply_text`) are rewritten in the long-post format before posting.
- **Candidates resume**: `pending → researched → assessed → approved/posted`, or `skipped`. A failed run continues from where it stopped. Up to five candidates tried per run.
- **Poll on the self-reply** (issue #102, `POLL`, on by default): a 24-hour X poll with four fixed options. A poll can't share a post with images (X API), and the owner chose images on the main post over the poll there. If X refuses it, the reply is re-sent without it and the issue says so. Votes are read back by the Sunday clean-up into the issue's closing comment; the poll's post ID is in `posts.poll_post_id`.
- **Sources line** at the end of the reply names the Wikipedia article plus the other outlets the writer used (at most three, most-used first, dropped from the end to keep the reply under 400 characters, named by Haiku from each source's title and address in `pipeline/attribution.py` with an address-based fallback; no links; saved in `posts.sources`).

### Images and licensing
- **Image order: map, AI aerial picture, then everything else** (1 Jan 2027, owner's decision after seeing three samples; `AERIAL_IMAGES`, on by default). The picture looks real but is invented, so the reply says "Aerial view imagined with AI, based on real facts about the place." under the sources (`aerial.REPLY_NOTE`; the owner preferred that to a label on the picture) and the alt text says it too: never make that optional, and never call it an enhanced photo, because no photo is behind it. Without an aerial picture the satellite picture leads, then the map.
- **Satellite picture only when clear and striking** (Dec 26 2026, owner's decision after seeing three samples; `SATELLITE_IMAGES`, on by default). Copernicus Sentinel-2 may be published and changed if credited, so the credit is drawn on the picture in code: never make it optional. This is the one exception to the no-attribution image rule; the owner was not convinced by CC BY photos, so those stay refused. No village marker or border line is drawn: Wikipedia's coordinates and Natural Earth's borders can be off by more than the picture forgives.
- **Map cards on by default** (`MAP_CARDS`), drawn from public-domain Natural Earth data: no licence risk, has alt text, skipped when Wikipedia has no coordinates. The nearest major city is always labelled (PR #21). The map reaches at least 2,500 km and is drawn light (blue water, green land): a closer view of an island showed only an unrecognisable strip of coast. Since Dec 2026 it also draws 1:10m country borders, shades the place's country (smallest outline wins, so enclaves are right), adds a close-up in the corner when the place's piece of land is tiny at that scale, and draws the writer's optional `map_note` (≤ 70 characters, fact-checked as post 3, saved in `posts.map_note`). Country data added by `scripts/add_country_borders.py`.
- **Figures go in the main post as up to two numbered lines**, after the place line: the owner finds data easier to read than narrative, and text needs no image. Each must appear in the brief as a whole number, checked in code (`_format_problem`), before the fact check.
- **Never post without an image; aim for two** (issue #100, `REQUIRE_IMAGE`, on by default). The Dec 2026 audit of 56 posts: median 36 views with 2+ images, 15 with one, 6 with none. With fewer than two images the key-facts card is added as the fallback second image; a place with no image is `skipped`. Two is a target: never loosen the facts checks to reach it.
- **Key-facts card off by default** (`FACTS_CARD=true` turns it on), replaced by those lines, except as the fallback second image. When on: three or four figures from the brief, each passing a length check, an exact-digits-in-brief check and the fact check; fewer than three → no card. A wrong figure on an image can't be edited, so don't loosen these checks.
- **Photos on by default as an add-on** (`POST_IMAGES`), up to three after the map card, never instead of it; many places have none that pass. **No photo with a recognisable person**: the account posts places, not people, and there is no exception for portraits of a community. Since PR #31, only Wikimedia Commons files that are CC0 or public domain, `AttributionRequired: false`, no `Restrictions`, JPEG/PNG, not non-free. **CC BY / CC BY-SA are refused**: posting to X grants X a sublicensable licence a CC licence can't pass on, and attribution slips under older CC versions terminate the licence. Remaining risk: mislabelled Commons files.
- **Profile art** is drawn from the same Natural Earth data, so nothing to license.

### Reply ideas (removed Dec 2026)
- The daily reply-ideas email job was removed: reply scouting is done by Grok outside this repository. Automated replies break X's rules, so never add a code path that posts replies from here.

### Variety
- **Schedule first** (Dec 26 2026, owner's request): `config/schedule.yaml` names each day's place; missed days, then spares, are the fallback. Keep neighbouring days on different story types and continents, with one or two border places a week. The rules below apply only when the schedule has nothing to post.
- Most recently posted story category is tried last.
- **Theme (Dec 23 2026, owner's decision): "impossible places, and why people stay".** Four story types: `extreme_climate`, `island_community`, `isolated`, `border_oddity`. `ghost_town`, `company_town` and `colonial_resettlement` were dropped (fitting resettlement places moved). People must live there today: the angle gate refuses empty places and rotating-staff stations. For a town split by a border, list one side only.
- `border_oddity` is weighted 0.75 when picking new places (`CATEGORY_WEIGHTS` in `candidate_selector.py`), about 1.5 a week: there are only ~55 unposted, and the owner wants one or two a week.
- **Queue first**: assessed (and previewed `approved`) places form a queue; a run posts from it before researching anything new. Variety only orders the queue (other continent first, then other story type, then oldest), so a same-continent place is posted rather than researching another.
- Parallel batches are spread across story types.
- The `exclave` category was renamed `border_oddity` (it also holds divided towns, leased territories); `db/schema.sql` migrates old rows.

### Candidate sourcing
- Hand-picked place lists exist for story types Wikipedia categories cover badly (195 places, ~154 unposted on 27 Dec 2026). Ten nonexistent/empty categories were removed.
- **Weak places removed** (27 Dec 2026, owner's decision after a review of every unposted place): 91 hand-picked places, and the crawled `Road-inaccessible_communities` category, which mostly gave Sydney-area suburbs. Don't add them back. Nothing is crawled now, so the lists must be topped up by hand.
- Crawled articles must have coordinates (keeps out films, lists, concept pages); 500-char minimum on the full article text.
- Wikipedia requests need a User-Agent with a contact (`WIKIMEDIA_USER_AGENT` / `WIKIMEDIA_CONTACT`) or they get 403; 429s are retried after `Retry-After`; titles with commas/parentheses must not be double-encoded.

### State and deployment
- **No hosted database** (PR #7). State is JSON-lines files (one per table, ordered by id) on the `data` branch. Each workflow run loads them into a throwaway embedded Postgres (`pgserver`), runs, and commits back — even on failure, since a post may already have gone out. Full article text is left out of saved state. Earlier approaches (throwaway container, Actions cache, `DATABASE_URL` secret) were dropped because they lost history or needed signup.
- **Schema changes go in `db/schema.sql` as idempotent migrations**, because it is re-applied on every run after state is loaded.
- **Daily workflow is preview mode by default**: posts are filed as GitHub issues labelled `preview`, assigned to the owner (so GitHub emails them). `PUBLISH_TO_X=true` + the four X secrets switches to publishing; each published post is filed as a `posted` issue with its X link.
- **The daily post is started by a daily job in Claude**: it calls `workflow_dispatch` with `scheduled=true` at 7:45am America/Los_Angeles, using Claude's GitHub access (no outside service or token; the owner preferred this to cron-job.org). GitHub's cron had drifted to 15 to 21 hours late by Dec 2026, with a day skipped. There is no GitHub cron backup (owner: needless infrastructure); a missed Claude run means no post that day. A `scheduled=true` run skips itself if any run reached "Run pipeline" in the last 12 hours (needs `actions: read`), so a double-fired job never posts twice. The Friday cost report still relies on GitHub's cron and its delay.
- Missing `ANTHROPIC_API_KEY` → run skips with a warning. Out of Anthropic credits → one clear error line, state still saved.
- Workflow and Dockerfile run Python 3.11; CI tests 3.11 and 3.12.

## Environment gotchas

- **Hidden `.pth` on macOS**: the repo is under an iCloud-synced Desktop, and macOS can mark `.venv/lib/python3.12/site-packages/__editable__.*.pth` hidden; Python then skips it and `import pipeline` fails outside the repo root. Fix: `chflags nohidden` on that file. Scripts in `scripts/` add the repo root to `sys.path` to avoid depending on the install.
- Map cards render with DejaVu fonts on the GitHub runner (installed by the workflow) and Arial on macOS.
- `.env` holds real keys and is gitignored; `.env.example` defaults to `DRY_RUN=true`.

## Conventions

- **Branches**: `phase/N-short-name` for feature phases, `fix/...` for fixes, `docs/...` for docs. Never commit to `main` directly; open a PR.
- **Commits / PR titles**: Conventional Commits (`feat:`, `fix:`, `docs:`), plain-English subject.
- **PR bodies**: "What this does", details, "Testing" (test count, ruff, any real API runs with numbers), and **"Not yet exercised"** listing what has not actually been run. Be explicit about anything only tested with fakes.
- **Update `CHANGELOG.md`** (Keep a Changelog, `[Unreleased]`) and the README for user-visible changes.
- **Keep `docs/ARCHITECTURE.md` current.** A PR that changes the pipeline stages, the status flow, `db/schema.sql`, the state/deployment setup, or a decision recorded there must update that document in the same PR: the affected section, and the trade-offs entry if a decision changed. List it under "Testing" in the PR body.
- **Writing style** for docs, prompts and PRs: plain, concrete language; say what something does and why; no hype.
- **Tests**: Claude, Wikipedia and X are faked; integration tests use a real embedded Postgres. Run `pytest` and `ruff check .` before every PR.
- **Never post to X from a test or by accident**: anything that publishes goes through `--publish` (with confirmation) or `PUBLISH_TO_X=true`.

## Potential next features

Ideas not built yet, roughly in order of value. Each says why and where it would go. Confirm with the owner before starting one; keep the conventions above (phase branch, PR with "Not yet exercised", CHANGELOG, tests with fakes).

1. **Require approval before posting.** Rejecting a preview with a label is built; this would flip the default so a preview is only eligible once the owner adds an `approved` label. Costs a missed post on days the owner doesn't look, so decide whether that is wanted. Touches `pipeline/review.py`, `.github/workflows/post.yml`, `scheduler/run_pipeline.py`.
2. **Engagement feedback.** Fetch impressions, likes and reposts for posted threads a few days later and store them in a new table. Use them to report which story categories and hook styles work, and later to weight category rotation. Check X's per-read pricing first. Touches `pipeline/publisher.py`, `db/schema.sql` (new idempotent table), `db/state.py`.
3. **Duplicate detection by Wikidata ID.** The same place can come in under different titles (redirects, alternate names) or from two seed lists. Resolve each candidate to its Wikidata QID and skip any QID already posted or queued. Touches `pipeline/candidate_selector.py`, `db/schema.sql`.
4. **Wikidata facts in the brief.** Population, elevation, founding date and climate figures from Wikidata as structured, sourced claims, so the fact check has more to compare numbers against. Touches `pipeline/researcher.py`.
5. **Candidate pool report.** Count unused candidates per story category each run and warn (in the run log and the preview issue) when one is running low, so seed lists can be topped up before rotation degrades. Touches `scheduler/run_pipeline.py`, `pipeline/candidate_selector.py`.
6. **Second platform (Bluesky or Mastodon).** Both have free posting APIs and allow links, so the source could be linked there. Needs a small publisher interface so X stays the default and each platform has its own length rules. Touches `pipeline/publisher.py`, `pipeline/xtext.py`, workflow secrets.
7. **Archive site on GitHub Pages.** A static page built from `posts.jsonl` on the `data` branch: a map of every place posted, with the thread text and sources. Free hosting, gives the X bio one link. New `site/` build step in the workflow.
8. **Fact-check regression set.** A handful of saved briefs with known-good and known-bad drafts, run against the real model on demand (not in CI), to check the gates and fact check still behave after a model or prompt change. New `evals/` directory and script.
9. **Cost dashboard.** Per-place costs are in the private cost database and read with `cost_report.py`. The report is emailed weekly. A chart page (spend over time, cost per post) must not be published from the public repository; build it from the database, or behind a login.
10. **Outside trigger for the cost report.** The daily post is now dispatched by a daily Claude job; the Friday cost report still depends on GitHub's cron delay. The same dispatch call would fix its timing. Touches `weekly-cost.yml`.
11. **Corrections.** A script to record a reader-reported error against a posted place and post a correction reply under the thread (through `--publish`-style confirmation). New `scripts/correct.py`, a `corrections` table.
