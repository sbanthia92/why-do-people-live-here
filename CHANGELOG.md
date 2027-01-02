# Changelog

All notable changes to this project will be documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

### Added
- An AI-generated aerial picture is now the second image on every post, after the map and before the satellite picture and photos. Google's Gemini image model (`gemini-nano-banana-3`, 16:9) draws it from the place's name, country and main geographic features, and the reply says so under the sources: "Aerial view imagined with AI, based on real facts about the place." Needs the `GEMINI_API_KEY` secret; without it, if the request fails, or with `AERIAL_IMAGES=false`, the post goes out as before. New dependency: `google-genai`.

### Added
- A posting schedule: `config/schedule.yaml` names the place for each day (30 days from 27 December 2026) and 54 spares in order, ranked by how strong the story and pictures are. The daily run follows it, falls back to missed days and then the spares, and only then to the queue and a random pick. Random picks leave places planned for later days alone.

### Added
- Satellite pictures: when a place has a clear, striking view from space, the post leads with it and the map comes second. Views come from free Copernicus Sentinel-2 scenes of the last three years; clouds over the place are measured, and Claude Sonnet picks the best view or none. The credit the Copernicus terms ask for is always drawn on the picture. A place with no good view is posted as before. On by default; `SATELLITE_IMAGES=false` turns it off. New dependencies: `rasterio`, `mgrs`, `numpy`.

### Changed
- Narrower theme: places that seem impossible to live in, and why people stay. The story types are now extreme climate, island community, isolated and border oddity; ghost towns, company towns and the resettlement list are gone (seven resettlement places that fit moved). 127 places were added and empty places, staff-only stations and duplicate halves of split towns removed, leaving about 247 not yet posted. A place is only posted if people live there today. Border places come up about once or twice a week.
- The post opens with a punch line: one or two very short sentences, at most 100 characters (was 130), that set up what a reader expects and then break it. The story says why people stay, and the follow line is now "Follow for a new impossible place every day, and why people stay."

### Added
- Map cards show what is odd about a place: country borders, the place's country shaded (an enclave is shaded as its own country, not the one around it), and a close-up in the corner when the place is on an exclave, enclave or small island too small to see at the map's scale. The writer can add a short label for the map ("Cut off from Angola by a strip of DR Congo", at most 70 characters), fact-checked with the post and saved in a new `posts.map_note` column. Country outlines come from Natural Earth's public-domain 1:10m data (`scripts/add_country_borders.py`).
- Border oddities are picked more often when new places are researched (weight 2), and six border places were added: Saint Martin, Tornio, Haparanda, Leticia, Kerkrade, Herzogenrath.

### Changed
- Shorter posts built to get a reaction. The main post now aims for 700 characters (900 at most on the last try): a short hook (at most 130 characters; the writer drafts three and picks the best), the place line, at most two numbered figures, a 2–3 sentence story with one vivid detail, and a question about the place's story, then the follow line. "Would you live here?" is no longer in the main post; it stays as the reply's poll. The sources line moved to the end of the reply. The writer is told to keep its best material for the post, not the reply. Previews approved before this change are posted as they were written.

### Removed
- 91 weaker places from `config/seed_categories.yaml`, and the crawled `Road-inaccessible_communities` category, after a review of every unposted place. Lamu and Scoraig, which came only from that category, are now listed by hand. About 154 places are left to post, and no story type crawls Wikipedia any more.
- The daily `Reply ideas` email is gone: its workflow, `pipeline/reply_finder.py`, `scripts/reply_ideas.py` and the `suggested_posts` table (dropped by `db/schema.sql`). Reply scouting is now done outside this repository. The weekly cost email and its SMTP secrets are unchanged.

### Changed
- The late GitHub cron backup for the daily post is removed. The daily Claude job at 7:45am Pacific is the only thing that starts it; if it misses a day, nothing posts that day.
- Numbers with only zeros after the decimal point are shown as whole numbers in the post, the reply and the facts card ("6.0 km" becomes "6 km"). It is applied just before posting, so a place previewed with "6.0" goes out as "6".
- One long post instead of a thread (the account has X Premium). The main post is a one-sentence hook with the most surprising fact, then "[Place], [one-line description]" with up to three numbered figures, a 2–4 sentence history, the sources line ("Sources: Wikipedia, “Title”; Outlet; ...") and "Would you live here? / Follow for a new remote or extreme place every day." It aims for 1,200 characters: a longer draft is sent back to be cut, and only the last try may run to 1,500. Outlets are dropped from the sources line before the post goes over 1,200. Hashtags, @mentions and links are refused in code.
- A short reply (at most 240 characters) with one extra fact that is not in the main post is written and fact-checked with it, and posted under it 5–10 minutes later (`REPLY_DELAY_MINUTES`). The main post is recorded as posted before that wait, so a failed run never posts it twice; a failed reply is logged and the run carries on. The reply's text and ID are saved in new `posts.reply_text` and `posts.reply_post_id` columns, and its link is in the post's issue.
- The "Would you live here?" poll moved to that reply: X does not allow a poll on a post with images, and the main post carries the map and photos.
- Posting time: a real post now goes out at a random minute between 8:30 and 9:30am Pacific (`POST_WINDOW`, `POST_TIMEZONE`). The daily run still starts at 7:45am, researches and writes, then waits. A run that starts after the window or by hand posts at once. `scripts/run_local.py --publish --now` skips the wait.
- Places previewed in the old thread format are written again in the new format before they are posted.
- The daily workflow has a `preview` input: a hand-started run with it ticked files a preview issue and posts nothing to X, even with `PUBLISH_TO_X` on. Preview runs are titled "Daily post (preview)" and don't count in the skip checks, so they never stop the next morning's real post.

### Added
- "Would you live here?" poll (issue #102): the closing reply of every thread ends with the question and carries an X poll (Yes, tomorrow / Yes, for a year / Only if paid / Absolutely not) open for 24 hours. The thread stays the same length. If X refuses a poll on a reply, that reply is sent again without the poll and the post's issue says so. The Sunday clean-up reads each closed poll's votes from X and puts them in the issue's closing comment; an issue whose poll is still running waits a week. The poll's post ID is saved in a new `posts.poll_post_id` column. `POLL=false` turns it off.
- Image rule: a post is never sent without an image, and aims for two. When a place has no usable photo, the key-facts card goes next to the map as the second image, even though the card is otherwise off. A place with no map, photo or checked facts is skipped and the next one in the queue is posted. Each post's issue now says how many images it carried and what they were. `REQUIRE_IMAGE=false` turns this off.
- Reply ideas by email: a daily workflow (`Reply ideas`) searches X for popular posts about remote towns, maps and geography (at most 50 posts read a day, enforced in code), keeps only posts from the last 12 hours, drops replies, reposts, the account's own posts and posts suggested before, and emails up to 3 of the most liked, each with a drafted reply of at most 280 characters holding one fact-checked fact and no link. The owner replies by hand: nothing is posted to X, no issue is filed, and the log shows counts only. Suggested posts are remembered in a new `suggested_posts` table on the `data` branch.
- Weekly clean-up of posted records: every week a workflow closes the open "Posted:" issues (label `posted`) as completed, with a short comment, so the issue list shows only real issues. Preview and rejected issues and pull requests are never touched.
- Photos on posts: after the map and facts cards, the first post carries up to two photos of the place when it has any that Wikimedia Commons labels CC0 or public domain, and that pass the size, name and AI checks. A photo with a recognisable person in it is never used. On by default; `POST_IMAGES=false` turns it off. Each file's Commons page is listed in the post's issue.
- Key-facts card: the first post now carries a second image next to the map with the place's three or four most striking figures, each checked against the research brief. On by default; `FACTS_CARD=false` turns it off.
- New colours for the map card, the facts card, the profile picture and the banner: black and greys with yellow, orange and red accents, and the banner's lettering is centred. The files in `assets/` are redrawn; upload them to X to change the profile.
- Weekly cost report by email: every Friday a workflow reads the private cost database and emails the last 7 days (spend, cost per post, spend by stage, a link to each post, spend on places not posted) over SMTP, e.g. via Resend. The report is never printed in the log or filed as an issue.
- Cost per place: every Claude request, web search and X post is saved against its place. Costs are kept in a separate private database (the `COST_DATABASE_URL` secret) and are never saved in the repository, encrypted or not. `python scripts/cost_report.py --pull` prints spend, cost per post, spend by stage, a link to each post, and spend on places that were not posted. Costs are never shown in a post, and public Actions logs no longer show dollar estimates.
- Image check: a hand-started workflow (`Image check`) and `scripts/check_images.py` that list, for recently posted places, the photos that pass the licence rules, a size and shape check (at least 800x500, not a thin strip), a not-a-flag-or-map name check, and an AI check (Claude Haiku) that the photo is a real photograph of that place. `--compare` also runs Claude Sonnet on the same photos and reports where the two disagree. Only the Commons category named exactly like the article is used. Read-only: it posts nothing.
- Reject a previewed place from its GitHub issue: add the `rejected` label to a `preview` issue and the next run marks that place `skipped` instead of posting it. Places that were already posted are not affected.
- `docs/ARCHITECTURE.md`: components, data flow, state model, and the design decisions and trade-offs behind them.
- Map cards: the first post of each thread carries a locator card drawn from public-domain Natural Earth data, with a text description for screen readers.
- Fact check: every draft is compared claim by claim with its research brief, and sent back to the writer if a number, name, date or quotation is not supported. A draft that still fails after two rewrites is not posted.
- The closing reply ends with an invitation to follow.
- In publishing mode each post is filed as an issue labelled `posted`, linking to it on X.
- Profile picture and banner for the X account in `assets/`, with the script that draws them.
- Every run prints its Claude token use and an estimated cost.
- State kept in the repository: the daily workflow loads the pipeline's memory from files on the `data` branch and commits it back after each run. No hosted database is needed, including for posting to X.
- `scripts/run_local.py --shared` uses the same `data` branch from a local machine, and `--state-dir` uses any directory.
- `scripts/x_check.py` verifies X credentials without posting.
- `SOURCE_LINK` setting: the closing reply names the source in text by default, because X charges far more for a post containing a link.
- Post length is measured the way X counts it (links as 23 characters, some symbols double).
- Daily workflow preview mode: without X credentials, each post is filed as a GitHub issue (assigned to the owner, so it is emailed) with its scores and sources. Posting to X now requires the `PUBLISH_TO_X` variable.
- CI workflow: ruff and the test suite on Python 3.11 and 3.12 for every pull request.
- A candidate that scores 0 on contrast/surprise gets a single post at most.
- Research, scoring, content generation, publishing and the scheduler: the pipeline now runs end to end, with a dry-run mode and `--posts N` for previews.
- Web research runs three focused searches per place concurrently, and `--parallel N` researches and scores several places at once.
- `scripts/run_local.py` previews posts against an embedded Postgres, with no Docker needed; `--publish` posts to X for real.
- Optional photo attachment (`POST_IMAGES=true`, off by default).
- Hand-picked place lists in `config/seed_categories.yaml` for story types Wikipedia's categories don't cover, and `scripts/verify_seed_places.py` to check them.
- Candidates resume from the step they stopped at; dry-run previews are published by the next real run.
- Variety rule: story category rotation, and deferral of candidates from the same region as the last post.
- Integration tests that run the whole pipeline against an embedded Postgres.

### Changed
- Closing the "Posted:" issues is now a step of the Sunday daily post (about 6:25am Pacific) instead of a separate GitHub-scheduled workflow, so its notification emails no longer arrive at night. GitHub had started the Monday run 21 hours late, at 1am Pacific.
- The daily post is started at 7:45am Pacific by a daily Claude job calling GitHub's `workflow_dispatch` API (no cron-job.org, no extra token), because GitHub's own schedule had drifted to 15 to 21 hours late. The GitHub cron stays as a backup at 18:17 UTC and does nothing if a dispatched run succeeded in the last 23 hours. The scheduled run does nothing if a run already ran the pipeline in the last 12 hours, so a late backup and the morning run never both post.
- Runs post from the queue of places already researched first. A place on the same continent as the last post is no longer parked while new places are researched: variety now only decides the order within the queue. New places are researched only when the queue is empty. To post several from the queue at once, start the Daily post workflow by hand with `posts` set.
- The first post lists up to three figures as numbered lines between its opening line and the question. Each figure must appear in the research brief digit for digit (checked in code) and pass the fact check.
- The key-facts card is off by default, replaced by those lines; `FACTS_CARD=true` turns it back on. With the card gone a post can carry up to three photos.
- `POST_IMAGES` now defaults to on and adds photos next to the cards; it used to be off and only replaced a missing map card with the article's lead image. The closing reply no longer carries a photo credit.
- Threads are shorter: a hook and one reply, then the sources reply, three posts in all (was up to four plus the sources reply). The reply is no longer numbered.
- Map card: the map reaches at least 2,500 km (was 1,200) so the surrounding continent and its large cities are in view, is drawn in light blue and green, marks the place in red, and no longer prints city names on top of each other.
- Key-facts card: at most one of its figures is a year, so the card leans on counts, prices and distances; and all captions on a card are drawn at one size.
- The closing reply no longer names internet providers and wiki hosts that carry other people's pages (Zianet, Fandom, Geocities, addresses with `/~name`), as it already skipped Weebly and WordPress.
- Photos (`POST_IMAGES=true`) are limited to Wikimedia Commons files that are CC0 or public domain, need no attribution and carry no rights warning; CC BY and CC BY-SA are no longer used. The photo credit no longer contains links, so the closing reply is not charged at X's link rate.
- The `exclave` story type is now `border_oddity`: its list also holds divided towns and leased territories, and the label is printed on the map card. Existing state is renamed when the schema is applied.
- The daily workflow is scheduled for 09:17 UTC again, to land at about 14:30 UTC: GitHub starts it roughly five hours late whatever the minute.
- Pillow is now a dependency (it draws the map cards).
- The daily workflow runs at 14:17 UTC (was 09:17), which is daytime for audiences in the Americas, Europe and India.
- Web search runs on Claude Sonnet 5.5 instead of Opus 5.5, roughly halving its price per token; the brief, gates and writing stay on Opus.
- Web search blocks Wikipedia mirrors and derivatives (Kiddle, Grokipedia, Wikiwand and others), which would otherwise count as independent corroboration.
- The daily workflow no longer uses the Actions cache or a `DATABASE_URL` secret, and runs at 09:17 UTC instead of on the hour.
- The 0–10 score is replaced by two yes/no gates: independently corroborated, and a real "why would anyone live there?" story. The writer decides the length; threads are capped at four posts.
- A place previewed by a dry run is posted with exactly the previewed text, not a fresh draft.
- If a thread fails after its first post, the place is still recorded as posted so the hook is not published twice.
- `scripts/dry_run.py` is now `scripts/run_local.py`.
- Scoring rubric is stricter: 1 is the normal score and each 2 has an explicit test, so totals spread out instead of clustering at 9–10.
- Thread hooks open with the surprising fact and end on the question; threads default to three posts and grow only when the material warrants.
- A batch of candidates prepared in parallel is spread across story types.
- Seed config format: each story category now has `categories` and/or `places`. Removed ten categories that don't exist on Wikipedia or are empty.
- Category crawl descends one subcategory level and requires coordinates, so non-place articles are rejected.
- The 500-character minimum applies to the full article text instead of the lead paragraph.
- The daily workflow uses a persistent `DATABASE_URL` secret instead of a throwaway Postgres container, and takes the Wikimedia contact from a repository variable.

### Fixed
- When X refuses a post or an image upload, the log now says why: the HTTP status, X's error codes and messages, and the start of its response (up to 500 characters), on the first post, on the "Thread stopped at post N" line and on image upload failures. Before, it showed only "403 Forbidden". Keys, tokens and request headers are never logged.
- The closing reply names at most three outlets, by their usual names ("Anchorage Daily News", not "Adn"), and skips website hosts such as Weebly. The first live run listed ten names built from web addresses.
- Key-facts card: a figure must appear in the brief as a whole number ("80" no longer passes because of "280"), and predictions or deadlines that have already passed are not picked.
- The closing reply now names the outlets a post's facts came from, not only Wikipedia ("Sources: Wikipedia, “Bhilai”; Question of Cities; Britannica"), so readers check the right place. No links are added.
- Statistics keep their scope: the writer must give the area and year the brief gives for a figure, and the fact check rejects claims that widen it ("whole", "all", a figure for one area presented as another).
- A `channel_binding=require` setting in the cost database URL (Neon adds it) is ignored instead of being sent to the server, which would have refused the connection.
- A temporary API error (server error, rate limit, timeout) while researching one place no longer ends the whole run: that place is left for a later run and the next candidate is tried. A request the API rejects outright skips the place; running out of credits or a bad API key still stops the run.
- The map card names the nearest major city in its panel but did not always label it on the map, where only the five largest cities in view were shown.
- An empty Anthropic credit balance was logged as "web search unavailable" and then crashed with a traceback. It now stops the run with one clear line, and the state is still saved.
- Wikipedia requests were rejected with HTTP 403 because no User-Agent was sent.
- Article titles containing commas or parentheses were double-encoded and returned 404.
- Rate-limited requests (HTTP 429) are retried after the delay Wikimedia asks for.
- A section named "Origin" now satisfies the section check.

## [0.1.0] - 2026-06-18

### Added
- Initial repo scaffold: pipeline modules, scheduler, DB schema, seed categories, Docker setup, and GitHub Actions workflow.
