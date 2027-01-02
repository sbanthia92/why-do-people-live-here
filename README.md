# Why Do People Live Here?

An automated X (Twitter) pipeline that researches places that seem impossible to live in, and why people stay, and posts a daily "Why do people live here?" explainer. Each post is grounded in source-verified facts, checked by two yes/no editorial gates, and rotated across regions and settlement categories to keep the feed varied.

## Getting started

1. Create a virtualenv and install: `pip install -e ".[dev]"`
2. Copy `.env.example` to `.env` and fill in your API keys. `DRY_RUN=true` is the default there.
3. Start the database: `docker compose up postgres -d`
4. Apply the schema: `psql $DATABASE_URL -f db/schema.sql`
5. Preview posts without publishing: `python -m scheduler.run_pipeline --posts 3`

Add `--parallel N` to research and assess N places at the same time; the daily run uses 1.

No Docker? `python scripts/run_local.py --posts 3` does steps 3–5 in one go: it starts an embedded Postgres in `.dryrun-pg/`, applies the schema and previews posts. It only needs `ANTHROPIC_API_KEY` in `.env`. Add `--publish` to post to X for real (see "Posting to X").

6. Run the tests: `pytest` (the integration tests start their own embedded Postgres)

A dry run prints each post and stores it with the candidate marked `approved`. The next real run (`DRY_RUN=false`) publishes approved candidates first, so a preview is not wasted.

## How it works

1. **Candidate selection** — `config/seed_categories.yaml` gives each of the four story types (extreme climate, island community, isolated, border oddity) a hand-picked list of Wikipedia article titles. A story type can also name Wikipedia categories to crawl (one subcategory level deep); none does today. A cheap structural filter drops thin articles before any LLM call; crawled articles must also have coordinates, which keeps out films, lists and concept pages. After editing the hand-picked lists, run `python scripts/verify_seed_places.py` to check every title exists, isn't a redirect or duplicate, and passes the filter.
2. **Research** — The full Wikipedia article plus passages Claude finds through three concurrent web searches (origin, livelihood, daily life; run on Claude Sonnet, the cheaper model, with Wikipedia and its mirrors blocked) are synthesised into a research brief in which every claim is tagged with its sources. The place's region (continent) is recorded here.
3. **Assessment** — Claude, acting as editor, answers two yes/no questions about the brief: is the central answer backed by a source independent of Wikipedia, and is there a real "why would anyone live there?" story, with an answer, about people who live there today. A place is posted only if both are yes. The reasons are recorded, along with notes for the writer.
4. **Content generation** — Claude writes from the brief alone: one short post (the account has X Premium) and a reply. The post is a punch-line hook built on the most surprising fact (the writer drafts three and picks the best; at most 100 characters), then "[Place], [one-line description]" with up to two numbered figures ("1. 298 coconut crabs per hectare (2010)"), a 2–3 sentence story, a question about the place, and "Follow for a new impossible place every day, and why people stay." Each figure must appear in the brief digit for digit, checked in code. The reply adds one fact that is not in the post (at most 240 characters), then the sources. Every draft then has to pass two checks. Length is checked in code the way X counts it: the post aims for 700 characters (a longer draft is sent back to be cut, and only the last try may run to 900), and hashtags, @mentions and links are refused. A separate fact check compares each claim in the post and the reply with the brief and reports any number, name, date or quotation the brief does not support. A draft that fails is sent back with the reasons, up to twice; if it still fails, the place is not posted.
5. **Publishing** — At a random minute between 8:30 and 9:30am Pacific (`POST_WINDOW`), the post goes to X via the v2 API with an AI-generated aerial picture, the map card, a satellite picture when the place has a striking one, and any photos. 5–10 minutes later (`REPLY_DELAY_MINUTES`) the reply goes under it, with the sources line (the Wikipedia article and the other outlets whose facts were used) and the "Would you live here?" poll. Every step is recorded in Postgres.

For the full component breakdown, data model and the trade-offs behind each decision, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Images

**Satellite pictures (on by default, when the view is worth it).** Some places are strangest from above: a ring of islets in open ocean, a village in a crater. `pipeline/satellite.py` looks for one before each post, and when it finds one it goes after the AI-generated aerial picture and the map (first, before the map, when there is no aerial picture). It reads the last three years of [Copernicus Sentinel-2](https://sentinels.copernicus.eu/) scenes from a free public store on AWS (no account or key), keeps scenes that were taken in daylight and are clear of cloud over the place itself, and cuts out views 8, 16 and 32 km from top to bottom on the two clearest days. Claude Sonnet then picks the most striking view, or none: it is told to refuse ordinary towns, plain country, snow and anything unclear. A place with no good view is posted as before, and so is any place where the search fails or takes over three minutes. The Copernicus terms allow this use as long as the source is named, so "Contains modified Copernicus Sentinel data [year]" is always drawn on the picture, with the place's name and a scale bar. The scene used is recorded in the post's issue. One pixel is 10 metres, so single buildings are not visible, and nothing marks where the village is. Set the `SATELLITE_IMAGES` repository variable (or environment variable) to `false` to turn it off.

**Map cards (on by default).** The main post carries a locator card drawn by `pipeline/map_card.py`: a regional map centred on the place, reaching at least 2,500 km so the surrounding continent and its large cities are in view, in light blue and green, with distance rings, country borders with the place's own country shaded, a small globe, the coordinates, and the nearest major city with its distance. When the place sits on a piece of land too small to see at that scale (an exclave, an enclave, a small island), a close-up of it goes in the corner. When the writer finds something odd that a map shows, it adds a short label across the foot of the map ("Cut off from Angola by a strip of DR Congo"), fact-checked with the post. It is drawn from [Natural Earth](https://www.naturalearthdata.com/) coastlines, country outlines and city data, which are in the public domain, so there is no photograph and no licence to get wrong. The card also gets a text description for screen readers. A place with no coordinates on Wikipedia gets no card. Set `MAP_CARDS=false` to turn the cards off.

**Never without an image, and two where possible.** Posts with two or more images have had far more views than posts with one or none, so the first post aims for two images. When a place has no photo that passes the checks below, the key-facts card goes next to the map as the second image, even though the card is otherwise off. A place that ends up with no image at all (no coordinates, no photo, too few checked figures) is not posted: it is skipped and the next place in the queue is used. Each post's issue says how many images it carried, for example "Images on the first post: 2 (map card, facts card)". Set `REQUIRE_IMAGE=false` to turn this rule off.

**Key-facts card (off by default, except as the fallback second image).** The first post now lists up to two figures as numbered lines in its text, so the card is switched off unless a place has no usable photo (see above). With `FACTS_CARD=true`, the first post always carries a second card next to the map drawn by `pipeline/facts_card.py`: the place's three or four most striking figures, such as a price, a count or a record temperature. Each figure is picked from the research brief, must appear in the brief exactly as written, and must pass the same fact check as the posts; at most one figure is a year; a place with fewer than three such figures gets no card. Set the `FACTS_CARD` repository variable (or environment variable) to `true` to turn it on. The cards drawn for a run can be downloaded from the run's `map-cards` artifact.

**Photos (on by default, when a place has any).** After the cards, the first post carries up to three photos of the place, drawn by `pipeline/photos.py` from the Wikipedia article and the Commons category named exactly like it. Many places have none that pass, and are posted with the cards alone. Set the `POST_IMAGES` repository variable (or environment variable) to `false` to turn photos off. A photo is used only if an AI check (Claude Haiku) says it is a real photograph of this place with no recognisable person in it, it is at least 800x500 pixels and not a thin strip, and, by Commons' own metadata, it:

- is hosted on Wikimedia Commons (local Wikipedia uploads can be public domain in the US only, or non-free);
- is CC0 or public domain, with no attribution required;
- has no rights warning (personality rights, trademarks and the like);
- is a JPEG or PNG photo, not marked non-free.

**AI-generated aerial picture (on by default, first on the post).** For every post, `pipeline/aerial.py` asks Google's Gemini image model (`gemini-nano-banana-3`) for a 16:9 photorealistic aerial view of the place. The prompt uses the place's name plus its country and main geographic features, which Claude Haiku picks out of the research brief. It goes first, the map second, then a satellite picture and any photos, four images at most. The picture is imagined and looks real, so the reply under the post always says so, after the sources line: "Aerial view imagined with AI, based on real facts about the place." Its description for screen readers says it too. It needs a paid `GEMINI_API_KEY` (about $0.03 a picture). Without the key, if the request fails, or with `AERIAL_IMAGES=false`, the post goes out with its other images as before.

To see how many safe photos your recent places actually have, start the `Image check` workflow from the Actions tab (or run `python scripts/check_images.py --state-dir <checkout of the data branch>`). For each place it lists the photos in the Wikipedia article and in the Commons category named exactly like the article (never a shorter name, which can be a different place), and keeps only photos that pass the licence rules above, are at least 800x500 pixels and not a thin strip, are not named like a flag, map or logo (in several languages), and that an AI check says is a real photograph of that place. The AI check sends each remaining photo (up to 12 per place) to Claude Haiku, the cheapest model, which is estimated at about a fortieth of a cent a photo (see the PR for the estimate); it needs the `ANTHROPIC_API_KEY` secret and is skipped without it, and `--no-ai` skips it locally. To make sure the cheap model is good enough, the workflow's `compare_models` option (on by default) also runs Claude Sonnet on the same photos and ends the report with where the two disagree: photos Haiku accepted that Sonnet rejected (a wrong photo could get through) and photos Haiku rejected that Sonnet would have accepted (a good photo lost). That roughly doubles the cost of a run, so turn it off once you trust Haiku. The report lists what each accepted photo shows and why the others were rejected, and attaches small copies of the accepted ones as a downloadable artifact. It posts nothing, and its log shows token counts, not dollars.

Attribution licences (CC BY, CC BY-SA) are refused. Posting to X grants X a licence to pass the image on, which a CC licence does not let you give, and under the older CC versions any slip in the credit ends the licence at once, which some rights holders charge for. With CC0 and public-domain files neither problem arises. No credit is required for these files, so the post carries none; the `posted` issue and the database record each file's Commons page and the licence it had.

What this cannot rule out: a file whose Commons licence is wrong (someone uploaded a photo that was not theirs), or a rights issue Commons has not flagged. Both are rare, and the second is mostly about photos of people, but they are why photos stay off by default.

## Variety

- **Story category** — the most recently posted category is tried last, so two posts in a row only share a story type when nothing else is available. When new places are picked, border oddities (exclaves, enclaves, divided towns) are tried early more often, because a map can show their story at a glance.
- **Region** — among queued places, one on a different continent from the last post goes first.

## The schedule

`config/schedule.yaml` says which place goes out on which day (Pacific time), followed by an ordered list of spares. Each run posts that day's place. If it was already posted, or fails research, a gate or the fact check, the run tries any earlier day that was missed, then the spares in order. Only when nothing on the schedule can be posted does it fall back to the queue and a random pick, and a random pick never uses up a place planned for a later day. To change a day, swap the titles in the file; titles must match `config/seed_categories.yaml` exactly (a test checks this). An empty file turns the schedule off.

## The queue

Places that have been researched and passed both gates wait in a queue. After the schedule, every run posts from the queue before researching anything new, so research is never wasted; new places are researched only when the queue is empty. A run with `parallel` above 1 researches several at once, and those not posted stay queued. To post several at once, start the **Daily post** workflow by hand with `posts` set to the number you want: it takes them from the queue first.

## Resuming

Each candidate carries a status (`pending → researched → assessed → approved/posted`, or `skipped`). A run that fails part-way leaves the candidate where it stopped, and the next run continues from there instead of redoing the work. A place previewed by a dry run is `approved`; the next real run posts exactly the text that was previewed. Each run tries up to five candidates before giving up.

## Posting to X

X's API is pay-per-use: you buy credits and each request draws on them. At the time of writing a plain post costs $0.015 and a post containing a link costs $0.20, so the long post and its reply are about $0.03 a day. Check [X's pricing page](https://docs.x.com/x-api/getting-started/pricing) for current rates.

1. In the X developer console, open your app, set **Read and write** in its user authentication settings (type: Web App, Automated App or Bot; any callback URL), and buy credits.
2. Generate the API key and secret, and put them in `.env` as `X_API_KEY` and `X_API_SECRET`.
3. Get an access token for the account that should post:
   - **Posting from the developer account itself:** generate the access token and secret on the same page (after step 1, or they stay read-only) and put them in `.env` as `X_ACCESS_TOKEN` and `X_ACCESS_SECRET`.
   - **Posting from a different account:** run `python scripts/x_authorize.py`, open the link it prints while logged in as that account, authorize, and type the PIN back in. It saves that account's token to `.env` without showing it.
4. Check them without posting anything: `python scripts/x_check.py`. It prints the account the posts would go out as.
5. Post one for real: `python scripts/run_local.py --publish`. It asks for confirmation first, and publishes places you have already previewed before preparing new ones.

Two settings affect cost and appearance, both off by default:

- `SOURCE_LINK=true` makes the sources line link to the Wikipedia article instead of naming it. The main post is then charged at the link rate.
- `POST_IMAGES=false` stops attaching CC0 and public-domain photos (see "Images").
- `AERIAL_IMAGES=false` stops the AI-generated aerial picture (see "Images").
- `SATELLITE_IMAGES=false` stops the satellite picture (see "Images").
- `REQUIRE_IMAGE=false` lets a post go out with no image, and stops adding the key-facts card as the fallback second image (see "Images").
- `POLL=false` leaves the "Would you live here?" poll off the reply. It is on by default: the reply carries a 24-hour X poll (Yes, tomorrow / Yes, for a year / Only if paid / Absolutely not). X does not allow a poll on a post with images, so it can't go on the main post. If X refuses the poll, the reply goes out without it and the post's issue says so.
- `POST_WINDOW` (default `08:30-09:30`, in `POST_TIMEZONE`, default `America/Los_Angeles`): a real post waits for a random minute in this window. A run that starts after it posts at once; `off` never waits. The daily workflow sets it only for its scheduled runs (repository variable `POST_WINDOW` to change it), so a run started by hand posts at once. Locally, `run_local.py --publish --now` skips the wait.
- `REPLY_DELAY_MINUTES` (default `5-10`): how long after the main post the reply goes out.

To see the next post without publishing it while `PUBLISH_TO_X` is on, start the Daily post workflow by hand with **preview** ticked (`gh workflow run post.yml -f preview=true`). It files a preview issue, and that exact text is what the next real run posts.

The main post is recorded as posted before the wait for the reply, so if the run dies or the reply fails, the place is not posted a second time.

## What a run costs

Every run ends by printing its Claude token use and an estimated cost. The web searches are the bulk of it, which is why they run on Claude Sonnet while the brief, the editor's gates and the writing stay on Claude Opus.

The cost of each place is also saved: Claude tokens, Anthropic's per-search fee and X's per-post charge, by stage. They are estimates from prices kept in the code. Costs are never shown in a post or a preview, and they are **not stored in this repository at all**: each run copies them to a separate private Postgres database. Public Actions logs show tokens, not dollars.

One-time setup, with [Neon](https://neon.com) (a free hosted Postgres; the data is a few rows a day). The labels in their console may differ a little:

1. Sign up at neon.com and create a project. Any region works.
2. In the project, open **Connect** and copy the connection string. Turn **connection pooling off**, so the string is for the direct connection (its host has no `-pooler` in it). It looks like `postgresql://user:password@ep-xxxx.region.aws.neon.tech/neondb?sslmode=require`. A `channel_binding=require` at the end is fine: it is ignored.
3. Add it as a repository **secret** (not a variable) named `COST_DATABASE_URL`: Settings, Secrets and variables, Actions, Secrets, New repository secret.
4. Put the same string in your local `.env` as `COST_DATABASE_URL=...` (that file is not committed).
5. Check the connection: run `python scripts/cost_report.py`. It should print "No costs have been recorded yet". If it shows an error, read it, but do not share the string.

Until step 3, costs are not saved. The string contains a password: if it leaks, reset the password in Neon.

### The weekly cost report, by email

Every Friday morning the `Weekly cost report` workflow reads the cost database and **emails** you the last 7 days: spend, cost per post, where the money went by stage, a link to each post, and money spent on places that were not posted. This repository is public, so the report is never printed in a log, filed as an issue or attached to a run: it only goes to your inbox. It is scheduled for 10:07 UTC, which in practice arrives around 9am Pacific: GitHub only schedules in UTC and has been starting this repository's scheduled runs 6 to 10 hours late, so the arrival time varies (about 8am to 1pm Pacific), and it shifts an hour with daylight saving. You can also start the workflow by hand from the Actions tab.

Setup, with [Resend](https://resend.com) (any SMTP provider works; Resend's key can only send mail, which is why I suggest it over a Gmail app password, which can also read your mailbox):

1. In Resend, create a **new API key just for this project**, with sending access only. Don't reuse another app's key, so each can be revoked on its own.
2. Add these repository **secrets** (Settings, Secrets and variables, Actions, Secrets):

   | Secret | Value |
   |---|---|
   | `SMTP_HOST` | `smtp.resend.com` |
   | `SMTP_USERNAME` | `resend` |
   | `SMTP_PASSWORD` | the API key |
   | `SMTP_FROM` | an address on a domain you have verified in Resend, such as `Cost report <reports@yourdomain.com>`, or Resend's shared test sender `onboarding@resend.dev`. The test sender may only deliver to your own Resend account email, so make `REPORT_EMAIL_TO` that address. |
   | `REPORT_EMAIL_TO` | the address that should receive the report |

3. Optional: a repository **variable** `SMTP_PORT` (default 587, which upgrades the connection with STARTTLS; 465 uses TLS from the start). The connection is never unencrypted.
4. Start the workflow once by hand to check it. Its log only says whether the email was sent (or the kind of error), never the report or your settings. If a secret is missing it skips with a warning naming which one.

You can also run `python scripts/cost_report.py --pull` on your own computer (with `COST_DATABASE_URL` in `.env`) to print the report. If the database cannot be reached at the end of a daily run, that run's costs are lost. Runs started with plain `python scripts/run_local.py` keep their costs in the local database only.

## Where the pipeline keeps its memory

The pipeline has to remember which places it has posted or rejected, what is queued, and the last post's region. That state lives in Postgres while a run is in progress; what differs is where it rests between runs.

- **In the repository (the daily workflow).** The state is saved as JSON-lines files, one per table, committed to a branch called `data`. Each run loads them into a throwaway embedded Postgres, does its work, and commits the result back. Nothing to sign up for, nothing that expires, and `git log data` shows what happened each day.
- **On your machine (the default for `scripts/run_local.py`).** An embedded Postgres in `.dryrun-pg/`. Delete the folder to start over.
- **Shared between the two.** `python scripts/run_local.py --shared` fetches the `data` branch before the run and commits and pushes it afterwards, so a post published from your machine is known to the daily workflow and the other way round.
- **A hosted Postgres**, if you prefer one: set `DATABASE_URL`, apply `db/schema.sql`, and run `python -m scheduler.run_pipeline`.

The saved state leaves out the full Wikipedia article text, which is only needed while a place is being researched.

## Deployment

`.github/workflows/post.yml` runs the pipeline daily, and can be triggered by hand. It is started at 7:45am Pacific by a daily Claude job (see "Starting the daily post on time" below), because GitHub's own scheduled runs have been starting 15 to 21 hours late. There is no GitHub cron, so if the Claude job misses a day, no post goes out that day. It has two modes.

**Preview mode (the default).** Nothing is sent to X. Each post is filed as a GitHub issue labelled `preview` and assigned to the repository owner, so GitHub emails it to them; it also appears on the run's summary page. The issue shows every post with its character count, the editor's two yes/no verdicts with their reasons, and the web sources used. This mode needs only:

- Secret: `ANTHROPIC_API_KEY`
- Secret (optional): `GEMINI_API_KEY`, for the AI-generated aerial picture that leads each post (see "Images")
- Variable: `WIKIMEDIA_CONTACT` (an email or URL; Wikimedia asks for a contact in the User-Agent)

**Rejecting a preview.** Each preview issue says how: add the `rejected` label to it. The next run skips that place (it will not be posted, now or later). Places you don't touch are posted as before. A place that has already gone out is not affected.

### Starting the daily post on time

GitHub starts scheduled workflows when it has capacity, and for this repository that has meant 15 to 21 hours late, with some days skipped. Runs started through the API (`workflow_dispatch`) start within about a minute, so a daily job in Claude calls the API every day at 7:45am America/Los_Angeles, so the post is out around 8am all year. It runs:

```bash
gh api -X POST repos/<owner>/<repo>/actions/workflows/post.yml/dispatches \
  -f ref=main -f 'inputs[scheduled]=true'
```

and then checks that a new "Daily post" run appeared. It needs no token of its own: it uses the GitHub access Claude already has. To pause or move it, edit the job in Claude.

With `scheduled=true` the run does nothing if a run in the last 12 hours already ran the pipeline (say, the job fired twice), so two posts never go out a few hours apart. A run you start by hand from the Actions tab leaves `scheduled` off and always runs.

If the Claude job misses a day, nothing posts that day; start the workflow by hand from the Actions tab if you want that day's post.

**Publishing mode.** Set the repository variable `PUBLISH_TO_X` to `true`. This also needs:

- Secrets: `X_API_KEY`, `X_API_SECRET`, `X_ACCESS_TOKEN`, `X_ACCESS_SECRET`

In publishing mode, places that were previewed and not yet posted go out first, with the previewed text. Each published post is filed as an issue labelled `posted`, with a link to it on X, so the owner is still emailed about what went out.

If `ANTHROPIC_API_KEY` is missing the run skips with a warning instead of failing. If the Anthropic account is out of credits, the run fails with a one-line explanation.

`.github/workflows/ci.yml` runs ruff and the tests (Python 3.11 and 3.12) on every pull request and on pushes to `main`. It needs no secrets.

On Sundays the daily post run (7:45am Pacific) also closes the open "Posted:" issues (title starting "Posted:", label `posted`) as completed, so the issue list shows only real issues. Preview and rejected issues and pull requests are left alone. For a post with a poll it first reads the votes from X (using the same four X secrets, a few post reads a week) and adds them to the closing comment; an issue whose poll is still open waits until the next Sunday. It is a step of `post.yml`, so it needs no schedule of its own, and it only acts between 6am and 6pm Pacific, so its notification emails never arrive at night.
