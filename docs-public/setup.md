# Setup and usage guide

The [README](../README.md) has the quick start. This page covers every command and option.

- [Install](#install)
- [Configure](#configure)
- [Run](#run)
- [Collect](#collect)
- [Score](#score)
- [Review](#review)
- [Add a posting by hand](#add-a-posting-by-hand)
- [Draft a cover letter](#draft-a-cover-letter)
- [Query the database](#query-the-database)
- [Develop](#develop)

## Install

Prerequisites: [Docker](https://docs.docker.com/get-docker/) with Docker Compose, and
[uv](https://docs.astral.sh/uv/getting-started/installation/) (it installs the right Python version).

```bash
git clone https://github.com/NadhirCh/jobcopilot.git
cd jobcopilot
uv sync                        # creates .venv with the exact versions from uv.lock
uv run pre-commit install      # optional: runs the checks before each commit
```

## Configure

JobCopilot can only give relevant results if it knows who you are and what you are looking for. This
goes in files that **you create from the templates**. They are git-ignored: they never leave your
machine, except when sent to the LLM provider you configure.

```bash
cp config/profile.example.yaml   config/profile.yaml     # who you are
cp config/companies.example.yaml config/companies.yaml   # where to look
cp config/search.example.yaml    config/search.yaml      # what to keep
cp .env.example .env                                     # API keys
```

| File | What to put in it |
|---|---|
| `config/profile.yaml` | Your experience, skills, education, the kinds of roles you want (*tracks*), locations, contract types, minimum salary and dealbreakers. It is the only source of truth about you: cover letters will never claim anything that is not in it. |
| `config/companies.yaml` | The companies to follow, with their job board (`greenhouse`, `lever` or `ashby`) and board token. The template explains how to find a token. |
| `config/search.yaml` | Your **domain**: accepted locations, remote regions, job-title keywords to include or exclude, and (optionally) France Travail keywords and region. |
| `.env` | The LLM key (`GOOGLE_API_KEY` by default, or `GROQ_API_KEY`) and, optionally, France Travail API credentials. |

**Matching rules in `search.yaml`:** terms are case-insensitive whole words (`data` matches
"Data Engineer" but not "Database"); end a term with `*` to match any ending (`develop*` matches
"developer"). An empty list means "keep everything".

**LLM provider.** Scoring uses Google Gemini by default: create a key at
[Google AI Studio](https://aistudio.google.com/apikey) and put it in `GOOGLE_API_KEY`. The default model
is `gemini-3.5-flash-lite` (cheap and fast); change it with `LLM_MODEL`. To use Anthropic Claude
instead, set `LLM_PROVIDER=anthropic`, a Claude model in `LLM_MODEL`, and `ANTHROPIC_API_KEY` (or run
`ant auth login`).

**Groq (free tier).** Create a key at [console.groq.com](https://console.groq.com/keys), then set
`LLM_PROVIDER=groq`, `LLM_MODEL=openai/gpt-oss-120b` and `GROQ_API_KEY` in `.env`. Answers are very
fast, but the free tier has small per-minute and daily token limits: a short limit is waited out
automatically, and a run stops cleanly when the daily quota is used up (rerun the next day). The
cost logged in `llm_calls` is the paid-tier price; on the free tier nothing is charged. Measure a
new model on your dev set (`app.evaluate`) before relying on its decisions.

**A different provider for letters.** `LETTER_PROVIDER` (and optionally `LETTER_MODEL`) sends cover
letters to another provider than scoring, for example scoring on Gemini and letters on Groq:

```bash
LLM_PROVIDER=gemini
LETTER_PROVIDER=groq
```

Both keys must then be in `.env`. Without `LETTER_PROVIDER`, letters use `LLM_PROVIDER` and
`LLM_MODEL`.

**France Travail is optional.** Create an application on [francetravail.io](https://francetravail.io),
subscribe it to the *Offres d'emploi v2* API, put its credentials in `.env` and set
`france_travail.enabled: true` in `config/search.yaml`.

## Run

```bash
docker compose up --build
```

This starts PostgreSQL (published on `localhost:5433`) and the app (`localhost:8000`). Database
migrations are applied automatically before the app starts.

- <http://localhost:8000>: the review page
- <http://localhost:8000/docs>: interactive API documentation ([summary](api.md))
- <http://localhost:8000/health>: `{"status":"ok"}`

The commands below run on your machine (in a second terminal) and need the database to be up.

## Collect

```bash
uv run python -m app.ingest                     # every source in your config
uv run python -m app.ingest --dry-run           # see what would be collected, write nothing
uv run python -m app.ingest --source ashby      # a single source
uv run python -m app.ingest --company stripe    # one company, by its board token
```

Example output with the template configuration (`--dry-run`):

```
GitLab                     231 postings,    2 kept
OpenAI                     884 postings,    8 kept
Linear                      30 postings,    4 kept
...
Fetched: 3024 | kept: 14 | new: 0 | updated: 0 | unchanged: 0
```

Run it again whenever you like: only new or edited postings are written. One failing job board does
not stop the run; its error is reported at the end.

## Score

```bash
uv run python -m app.scoring --dry-run           # how many postings, estimated cost
uv run python -m app.scoring --limit 20          # score 20 postings (the default)
uv run python -m app.scoring --company Stripe    # one company, by its name
uv run python -m app.scoring --all               # every posting not scored yet
uv run python -m app.scoring --all --delay 4     # wait 4 s between calls (free-tier rate limits)
```

Each line shows the fit score, the decision and the posting. Start small (`--limit 5`), read the
results, then score the rest. Each score is saved as soon as it is made, so an interrupted run picks
up where it stopped. The command stops at once when the provider reports a quota or rate limit
(HTTP 429), and after 3 failures in a row otherwise; every failed call is still logged in
`llm_calls`. If the database is not running, it says so before making any LLM call. A posting is
scored again only if its content or the prompt version changes.

## Review

Open <http://localhost:8000>. Postings are listed best score first, filtered by decision (`apply` and
`maybe` by default), status, minimum score, company or title. Select one to read the model's reasons,
red flags and the full description, then mark it:

| Status | Meaning |
|---|---|
| `interested` | Worth a cover letter |
| `rejected` | Not for you |
| `applied` | You applied yourself (a note for you: JobCopilot never applies) |

Keyboard: `j` / `k` to move, `i` interested, `r` rejected, `a` applied. Each posting shows its latest
score; if the posting changed after it was scored, the page says so.

## Add a posting by hand

For a posting found elsewhere (word of mouth, a company's own careers page), use **+ Add a posting**
on the review page: paste its text (title, company and description), or give the link of a
Greenhouse, Lever or Ashby job page. It can be scored right away. Adding the same posting twice, or one
that the collection later finds, never creates a duplicate.

From the terminal:

```bash
uv run python -m app.manual --url https://jobs.lever.co/<company>/<job-id> --score
uv run python -m app.manual --title "Backend Engineer" --company "<Company>" --file posting.txt
```

Only those three job boards are fetched, through their public APIs. Any other site needs the pasted
text: JobCopilot does not scrape web pages and never logs in anywhere.

## Draft a cover letter

Mark a posting **interested** (`i` on the review page), then use **Draft a cover letter** in its
detail panel, after choosing the language (**Français** by default, or **English**): one LLM
call, about $0.003 on Gemini (free on Groq's free tier). The draft appears in an editable text
box, with **Save edits** and **Copy**; **Redraft** writes a new one (earlier drafts are kept in the
database).

How the draft stays honest:

- It is written only from your profile and the posting, in the language you chose, framed by the
  track that matched the posting best when it was scored.
- The model lists every fact about you that it used, with an exact quote from your profile. After
  the call, each quote is looked up in your profile, and each number in the letter is looked up in
  your profile and the posting. Anything not found appears under **Check before sending**, and so
  does a letter written in another language than the one asked.
- Your name, email and phone are never sent to the model: they are added locally as the signature.

From the terminal:

```bash
uv run python -m app.letters --posting <posting id>        # draft one letter and print it
uv run python -m app.letters --all-interested --dry-run    # how many letters, estimated cost
uv run python -m app.letters --all-interested              # every interested posting without one
uv run python -m app.letters --posting <posting id> --language en   # in English (default: fr)
```

A letter is never sent anywhere: copy it, read it, edit it, and apply yourself.

## Query the database

```bash
docker compose exec db psql -U jobcopilot
```

```sql
SELECT company, count(*) FROM postings GROUP BY company ORDER BY 2 DESC;

-- Best matches, with the model's reasons
SELECT s.score, s.decision, p.company, p.title, s.reasons, s.red_flags, p.url
FROM scores s JOIN postings p ON p.id = s.posting_id
ORDER BY s.score DESC LIMIT 20;

-- What scoring cost so far
SELECT count(*), sum(cost_usd) FROM llm_calls WHERE purpose LIKE 'score:%';
```

Or connect any SQL client (DBeaver, pgAdmin, VS Code) to `localhost:5433`, with database, user and
password `jobcopilot`.

## Develop

Run the app on your machine instead of in Docker (the database still runs in Docker):

```bash
docker compose up -d db              # PostgreSQL only
uv run alembic upgrade head          # create or update the tables
uv run uvicorn app.main:app --reload
```

Checks (the same ones run in CI):

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

Changing the database schema: edit `app/db.py`, then

```bash
uv run alembic revision --autogenerate -m "describe the change"   # review the generated file
uv run alembic upgrade head
```
