# JobCopilot

[![CI](https://github.com/NadhirCh/jobcopilot/actions/workflows/ci.yml/badge.svg)](https://github.com/NadhirCh/jobcopilot/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Type checked: mypy strict](https://img.shields.io/badge/mypy-strict-blue)

**A personal job-search assistant.** JobCopilot collects job postings from company job boards and
public APIs, scores each one against your profile with an LLM (Google Gemini by default, Anthropic
Claude supported), with reasons and red flags, and drafts a cover letter for the postings *you* approve.

It is a copilot, not an autopilot: it never applies anywhere on its own. You stay in the loop for every
decision.

Everything personal (your profile, your target companies, your search settings, your API keys) stays
on your machine in git-ignored files. The repository only contains code and templates.

---

## How it works

```
 config/companies.yaml ─┐                  ┌─► Greenhouse ─┐
 config/search.yaml ────┼─► app.ingest ────┼─► Lever ──────┼─► normalized Posting ─► filters ─► PostgreSQL
                        │                  ├─► Ashby ──────┤     (stable id,         (location,    (postings)
                        │                  └─► France ─────┘      content hash)      job title)        │
                        │                      Travail                                                 ▼
 config/profile.yaml ───┴──────────────────────────────────────────────► LLM scoring ─► (scores) ─► review ─► letter
                                                                          every call logged in llm_calls
```

1. **Collect.** For each company in your list, JobCopilot reads its public job board (Greenhouse, Lever
   or Ashby). It can also search France Travail, the French public employment service, by keywords.
2. **Normalize.** Every source has its own format; each one is converted to the same `Posting` model:
   HTML cleaned to text, contract type and salary pulled to the top when the source provides them.
3. **Filter.** Only postings in your locations (or remote in your regions) and with relevant job titles
   are kept. This keeps the database focused and avoids paying for LLM calls on irrelevant jobs.
4. **Store without duplicates.** Each posting has a stable id and a fingerprint of its content.
   Re-running the collection inserts new postings, updates edited ones and leaves the rest untouched.
5. **Score.** An LLM compares each posting with your profile and returns a fit score (0-100), a
   decision (apply / maybe / skip), the best matching track, its reasons and red flags. The answer is
   validated against a schema; a posting is re-scored only if its content or the prompt changes.
6. **Review.** A web page lists the postings best score first, with the model's reasons and red flags.
   You mark each one interested, rejected or applied; JobCopilot never applies anywhere by itself.
   A posting found elsewhere can be added by hand: paste its text, or give the link of a Greenhouse,
   Lever or Ashby job page (fetched through their public API; no other site is scraped).
7. **Draft** *(planned)*: for the postings you mark interested, JobCopilot drafts a cover letter using
   only facts from your profile.

## Tech stack

| Area | Technologies |
|---|---|
| Language | Python 3.12, fully type-annotated (mypy `--strict`) |
| API | FastAPI, Uvicorn |
| Data | PostgreSQL 17, SQLAlchemy 2 (typed ORM), Alembic (migrations) |
| Validation and settings | Pydantic v2, pydantic-settings |
| HTTP | httpx (timeouts, retries, mock transport in tests) |
| LLM | Google Gemini API (`google-genai` SDK) by default, Anthropic Claude API (`anthropic` SDK) as an alternative, behind one interface |
| Packaging | uv, with every dependency version pinned in `uv.lock` |
| Containers | Docker (non-root image), Docker Compose (app + database with health check) |
| Quality | Ruff (lint and format), mypy, pytest |
| CI and security | GitHub Actions; pre-commit hooks; gitleaks secret scanning on every commit and on the full git history in CI |

## Engineering highlights

- **Evaluation-first LLM work.** Before writing any prompt, a gold set of real postings is labeled by
  hand, then split once into a dev set (to iterate on) and a frozen test set (used only at milestones).
  Scoring quality is measured, not guessed.
- **Every LLM call is observable.** All model calls go through a single function, `call_llm`, which
  records the prompt, response, model actually used, tokens, latency and cost in dollars, including
  failed calls. Providers are interchangeable behind a small interface, which also makes them easy to
  fake in tests.
- **Reliable structured output.** The model must answer with JSON matching a Pydantic schema (enforced
  natively by Gemini); invalid answers are rejected and counted as failures, never silently defaulted.
  Prompts are versioned so results stay comparable across iterations.
- **Robust ingestion.** One failing job board does not stop the run; errors are collected and reported.
  Deduplication relies on deterministic ids (UUIDv5) and SHA-256 content fingerprints, backed by a
  unique constraint in the database.
- **Tests without network.** Every source is tested against fake HTTP responses (`httpx.MockTransport`).
  A test applies all migrations to an empty database and fails if they do not match the models.
- **Reproducible environments.** `docker compose up` from a clean clone gives a running API and database;
  migrations run automatically before the API starts.
- **Privacy by design.** Personal data lives in git-ignored files, is never baked into the Docker image,
  and secrets are blocked before they can reach a commit.

---

## Getting started

### Prerequisites

- [Docker](https://docs.docker.com/get-docker/) with Docker Compose
- [uv](https://docs.astral.sh/uv/getting-started/installation/) (it installs the right Python version for you)

### 1. Clone and install

```bash
git clone https://github.com/NadhirCh/jobcopilot.git
cd jobcopilot
uv sync                        # creates .venv with the exact versions from uv.lock
uv run pre-commit install      # optional: runs the checks before each commit
```

### 2. Add your personal information (stays local)

JobCopilot can only give you relevant results if it knows who you are and what you are looking for.
This information goes in three files that **you create from the templates**. They are git-ignored:
they never leave your machine, except when sent to the LLM provider you configure.

```bash
cp config/profile.example.yaml   config/profile.yaml     # who you are
cp config/companies.example.yaml config/companies.yaml   # where to look
cp config/search.example.yaml    config/search.yaml      # what to keep
cp .env.example .env                                     # API keys
```

| File | What to put in it |
|---|---|
| `config/profile.yaml` | Your experience, skills, education, the kinds of roles you want (*tracks*), locations, contract types, minimum salary and dealbreakers. It is the only source of truth about you: cover letters will never claim anything that is not in it. |
| `config/companies.yaml` | The companies you want to follow, with their job board (`greenhouse`, `lever` or `ashby`) and board token. The template explains how to find a token. |
| `config/search.yaml` | Your **domain**: accepted locations, remote regions, job-title keywords to include or exclude, and (optionally) France Travail keywords and region. |
| `.env` | `GOOGLE_API_KEY` (for scoring) and, optionally, France Travail API credentials. |

**Matching rules in `search.yaml`:** terms are case-insensitive whole words (`data` matches
"Data Engineer" but not "Database"); end a term with `*` to match any ending (`develop*` matches
"developer"). An empty list means "keep everything".

**LLM provider.** Scoring uses Google Gemini by default: create a key at
[Google AI Studio](https://aistudio.google.com/apikey) and put it in `GOOGLE_API_KEY`. The default model
is `gemini-3.5-flash-lite` (cheap and fast); change it with `LLM_MODEL`. To use Anthropic Claude
instead, set `LLM_PROVIDER=anthropic`, a Claude model in `LLM_MODEL`, and `ANTHROPIC_API_KEY` (or run
`ant auth login`).

**France Travail is optional.** To use it, create an application on
[francetravail.io](https://francetravail.io), subscribe it to the *Offres d'emploi v2* API, put its
credentials in `.env` and set `france_travail.enabled: true` in `config/search.yaml`.

### 3. Start the database and the API

```bash
docker compose up --build
```

This starts PostgreSQL (published on `localhost:5433`) and the API (`localhost:8000`). Database
migrations are applied automatically before the API starts.

- <http://localhost:8000> → the review page (see step 6)
- <http://localhost:8000/health> → `{"status":"ok"}`
- <http://localhost:8000/docs> → interactive API documentation

### 4. Collect postings

In a second terminal:

```bash
uv run python -m app.ingest                     # every source in your config
uv run python -m app.ingest --dry-run           # see what would be collected, write nothing
uv run python -m app.ingest --source ashby      # a single source
uv run python -m app.ingest --company stripe    # a single company
```

Example output with the template configuration (`--dry-run`):

```
GitLab                     231 postings,    2 kept
OpenAI                     884 postings,    8 kept
Linear                      30 postings,    4 kept
...
Fetched: 3024 | kept: 14 | new: 0 | updated: 0 | unchanged: 0
```

Run it again whenever you like: only new or edited postings are written.

### 5. Score postings

```bash
uv run python -m app.scoring --dry-run           # how many postings, estimated cost
uv run python -m app.scoring --limit 20          # score 20 postings (the default)
uv run python -m app.scoring --company Stripe    # one company only
uv run python -m app.scoring --all               # every posting not scored yet
```

Each line shows the fit score, the decision and the posting. Start small (`--limit 5`), read the
results, then score the rest. After 3 failures in a row the command stops, to protect your quota.

### 6. Review your matches

Open <http://localhost:8000>. Postings are listed best score first, filtered by decision (apply and
maybe by default), status, minimum score, company or title. Select one to read the model's reasons,
red flags and the full description, then mark it:

| Status | Meaning |
|---|---|
| `interested` | Worth a cover letter |
| `rejected` | Not for you |
| `applied` | You applied yourself (a note for you: JobCopilot never applies) |

Keyboard: `j` / `k` to move, `i` interested, `r` rejected, `a` applied. Each posting shows its latest
score; if the posting changed after it was scored, the page says so.

**Add a posting found elsewhere** with **+ Add a posting**: paste its text (title, company and
description), or give the link of a Greenhouse, Lever or Ashby job page. It can be scored right away.
Adding the same posting twice, or one that the collection later finds, never creates a duplicate.
From the terminal:

```bash
uv run python -m app.manual --url https://jobs.lever.co/<company>/<job-id> --score
uv run python -m app.manual --title "Backend Engineer" --company "<Company>" --file posting.txt
```

The same data is available as a JSON API (`/api/postings`, `/api/postings/{id}`,
`/api/postings/{id}/status`, `/api/postings/manual`, `/api/stats`), documented at <http://localhost:8000/docs>.

To query the database directly:

```bash
docker compose exec db psql -U jobcopilot
```

```sql
SELECT company, count(*) FROM postings GROUP BY company ORDER BY 2 DESC;
SELECT company, title, url FROM postings WHERE title ILIKE '%python%';

-- Best matches, with the model's reasons
SELECT s.score, s.decision, p.company, p.title, s.reasons, s.red_flags, p.url
FROM scores s JOIN postings p ON p.id = s.posting_id
ORDER BY s.score DESC LIMIT 20;

-- What scoring cost so far
SELECT count(*), sum(cost_usd) FROM llm_calls WHERE purpose LIKE 'score:%';
```

Or connect any SQL client (DBeaver, pgAdmin, VS Code) to `localhost:5433`, database, user and password
`jobcopilot`.

### 7. Measure scoring quality on your gold set

Scoring quality is measured against your own judgment:

1. Save about 30 real postings as text files in `data/gold/postings/` (`001.txt`, `002.txt`, …: URL on
   the first line, then `Title : …`, `Company : …`, `Location : …` lines, a blank line and the text),
   mixing clear matches, clear mismatches and borderline cases.
2. Label each one yourself in `data/gold/labels.csv`, **before** any model sees it:
   `id,decision,fit,main_reason,red_flags,hesitated`. Decision is `apply`, `maybe` (or `maybe_apply`)
   or `skip`; fit is `low`, `medium`, `high` or a number 0-100; hesitated is `true` or `false`.
3. Check the labels, then freeze the dev/test split once (20/10, stratified by decision):
   ```bash
   uv run python -m app.gold check
   uv run python -m app.gold split
   ```
4. Evaluate:
   ```bash
   uv run python -m app.evaluate --split dev --dry-run     # estimated cost
   uv run python -m app.evaluate --split dev               # improve the prompt against this one
   uv run python -m app.evaluate --split test --milestone  # held-out set, only at milestones
   ```
   The report shows decision accuracy (overall, and separately where you hesitated), a confusion
   matrix, the costly mistakes (a good job skipped, a bad job recommended), fit-band agreement and
   bias, cost and latency, and every disagreement with both your reason and the model's. A JSON copy
   is saved in `data/eval/runs/`.

Never change a label after seeing the model's answer, and only look at test results at milestones:
otherwise the measurement stops meaning anything.

`data/` is git-ignored: postings belong to the companies that published them, and your labels are
personal.

---

## Development

Run the API on your machine instead of in Docker (the database still runs in Docker):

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

## Project structure

| Path | Role |
|---|---|
| `app/main.py` | FastAPI application; serves the review page |
| `app/api.py` | Review API: list and filter scored postings, read one, record your decision |
| `app/static/index.html` | The review page (plain HTML and JavaScript, no build step) |
| `app/config.py` | Settings from environment variables and `.env` (pydantic-settings) |
| `app/user_config.py` | Loads your `companies.yaml` and `search.yaml`; location and title filters |
| `app/models.py` | Domain models: `Posting`, `Score` |
| `app/db.py` | SQLAlchemy tables: `postings`, `scores`, `llm_calls` |
| `app/sources/` | One client per source: Greenhouse, Lever, Ashby, France Travail |
| `app/ingest.py` | Collection command: fetch, filter, deduplicate, store |
| `app/manual.py` | Add a posting by hand: pasted text, or a Greenhouse / Lever / Ashby job URL |
| `app/llm.py` | `call_llm`: the single entry point for LLM calls (Gemini or Claude), each one logged with its cost |
| `app/profile.py` | Loads your profile and removes contact details before it is sent to the LLM |
| `app/scoring.py` | Scoring prompt, output schema and the scoring command |
| `migrations/` | Alembic database migrations |
| `config/*.example.yaml` | Templates for your personal files |
| `app/gold.py` | Loads your gold set, validates labels, freezes the dev/test split |
| `app/evaluate.py` | Scores the gold set and reports accuracy, confusion matrix, costly mistakes, cost and latency |
| `tests/` | pytest suite (no network, no database server needed) |

## Privacy and security

- **Never committed:** `config/*.yaml` (except the templates), `.env`, `data/`, PDFs.
- **Never in the Docker image:** `config/`, `.env`, `data/` (see `.dockerignore`).
- **Secrets:** a gitleaks pre-commit hook blocks commits containing API keys, and CI scans the whole git
  history on every push.
- **What leaves your machine:** requests to the job boards you list, and, when scoring, your profile and
  each posting sent to the LLM provider you chose. Contact details (name, email, phone, LinkedIn, GitHub)
  are removed from the profile first.
- **Gemini free tier:** Google states that free-tier data may be used to improve its products. Use a
  paid-tier key if you do not want your profile used that way.
