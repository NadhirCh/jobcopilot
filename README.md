# JobCopilot

[![CI](https://github.com/NadhirCh/jobcopilot/actions/workflows/ci.yml/badge.svg)](https://github.com/NadhirCh/jobcopilot/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Type checked: mypy strict](https://img.shields.io/badge/mypy-strict-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**A personal job-search assistant that reads every posting so you only read the right ones.**

- **Collects** postings from company job boards (Greenhouse, Lever, Ashby) and the French public
  employment service, without duplicates.
- **Scores** each one against your profile with an LLM: a fit score, a decision, the reasons and the
  red flags.
- **Drafts a cover letter** for the postings you mark interested, using only facts from your profile,
  and flags anything it cannot trace back to it.
- **Keeps you in charge:** you review the ranked list and decide. It never applies anywhere on its own.

![The review page: postings ranked by fit, with the model's reasons and red flags](docs-public/images/review-page.png)

<sub>Screenshot with fictional companies and postings.</sub>

---

## Results

Scoring quality is measured against hand-labeled postings, never guessed: 30 real postings were
labeled before any model saw them, then split once into a dev set (20, to improve the prompt) and a
frozen test set (10, looked at only at milestones).

| Prompt | Dev accuracy | Main change |
|---|---|---|
| v1 | 65% | First prompt |
| v2 | 70% | Profile preferences applied strictly; role family checked first |
| v3 | 80% | Title seniority separated from years of experience asked; temperature 0 |
| **v4** | 75% | When unsure between `skip` and `maybe`, choose `maybe` |

**v4 on the held-out test set:** 70% decision agreement (100% on the clear-cut postings),
**no good posting wrongly skipped, no bad posting recommended**, for about **$0.002 per posting** with
`gemini-3.5-flash-lite`.

v4 was kept over v3 by a rule fixed *before* the run: a wrongly skipped job is gone for good, while a
wrong `maybe` costs a minute of reading. The protocol, the full report and the lessons (including a
case of prompt overfitting caught by the test set) are in [docs-public/evaluation.md](docs-public/evaluation.md).

## How it works

```mermaid
flowchart LR
    subgraph config["Your files (git-ignored)"]
        companies[companies.yaml]
        search[search.yaml]
        profile[profile.yaml]
    end
    subgraph sources[Public sources]
        gh[Greenhouse]
        lv[Lever]
        ab[Ashby]
        ft[France Travail]
    end
    companies --> ingest
    search --> ingest
    sources --> ingest["Collect: normalize, filter, deduplicate"]
    manual["Add by hand: pasted text or job URL"] --> db
    ingest --> db[(PostgreSQL)]
    db --> scoring["LLM scoring: score, decision, reasons, red flags"]
    profile --> scoring
    scoring --> db
    db --> review["Review page: you decide"]
    review --> letter["Cover letter draft, grounding check"]
    profile --> letter
    scoring -. every call logged with its cost .-> llm[(llm_calls)]
```

1. **Collect.** For each company you follow, read its public job board; optionally search France
   Travail by keywords. Each source is converted to one `Posting` model (HTML cleaned to text, contract
   and salary pulled out when available).
2. **Filter and store.** Keep postings in your locations and with relevant titles, so no money is
   spent scoring irrelevant jobs. Stable ids and content fingerprints mean re-running inserts new
   postings, updates edited ones and leaves the rest alone.
3. **Score.** The LLM compares each posting with your profile and answers in a validated JSON schema:
   fit (0-100), decision (`apply` / `maybe` / `skip`), best matching track, reasons and red flags.
4. **Review.** A web page lists postings best score first. You mark each one interested, rejected or
   applied. A posting found elsewhere can be added by pasting its text or its job-board link.
5. **Draft.** For a posting you mark interested, the LLM drafts a cover letter in French or
   English (your choice) and lists every profile fact it used, each with an exact quote. Quotes
   and numbers that cannot be found in your profile (or the posting) are shown as warnings. Your name, email and
   phone are added locally as the signature: they are never sent to the model. You edit the draft
   and send it yourself.

## Design decisions

- **One posting per LLM call.** Batching would be cheaper per token, but answers would influence each
  other and one bad answer would spoil a batch. Single calls are independent, easy to retry, and each
  score is saved as soon as it is made, so an interrupted run resumes where it stopped.
- **Temperature 0.** The same posting gives the same answer, so two prompt versions can be compared
  fairly: a change in accuracy comes from the prompt, not from chance.
- **A frozen test set and fixed decision rules.** Labels are written before any model output is seen,
  and the rule for choosing between prompt versions is written before the run. Otherwise accuracy
  numbers drift toward what the prompt author wants to see.
- **Every LLM call goes through one function.** `call_llm` logs the prompt, the answer, the model,
  tokens, latency and cost, including failed calls. It makes costs visible and providers (Gemini,
  Claude) interchangeable and easy to fake in tests.
- **Public APIs only, no scraping.** Job boards are read through the public APIs of Greenhouse, Lever
  and Ashby. Any other posting is added by pasting its text. Nothing logs in anywhere.
- **Grounded letters, checked by code.** "Use only facts from the profile" is a prompt rule, so
  it is also checked after the call: the model must quote the profile for every fact it uses, and
  the quotes are looked up. A letter with an invented fact is not blocked, but it is flagged.
- **A copilot, not an autopilot.** Applying stays a human action: the tool ranks, explains and drafts,
  and the user decides.
- **Plain HTML for the review page.** One file, no build step and no framework: the page is a thin
  client over a typed JSON API ([reference](docs-public/api.md)), and posting text is always inserted as
  text, never as HTML.

## Tech stack

| Area | Technologies |
|---|---|
| Language | Python 3.12, fully type-annotated (mypy `--strict`) |
| API and page | FastAPI, Uvicorn, plain HTML and JavaScript |
| Data | PostgreSQL 17, SQLAlchemy 2 (typed ORM), Alembic (migrations) |
| Validation and settings | Pydantic v2, pydantic-settings |
| HTTP | httpx (timeouts, retries, mock transport in tests) |
| LLM | Google Gemini (`google-genai`) by default; Anthropic Claude (`anthropic`) or Groq (free tier) as alternatives, behind one interface |
| Packaging | uv, with every dependency version pinned in `uv.lock` |
| Containers | Docker (non-root image), Docker Compose (app and database with a health check) |
| Quality | Ruff, mypy, pytest (no network and no database server needed), pre-commit |
| CI and security | GitHub Actions; gitleaks secret scanning on every commit and on the full history in CI |

## Quick start

Prerequisites: [Docker](https://docs.docker.com/get-docker/) and
[uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
git clone https://github.com/NadhirCh/jobcopilot.git && cd jobcopilot
uv sync

# Your personal files, from the templates (git-ignored)
cp config/profile.example.yaml   config/profile.yaml     # who you are
cp config/companies.example.yaml config/companies.yaml   # where to look
cp config/search.example.yaml    config/search.yaml      # what to keep
cp .env.example .env                                     # GOOGLE_API_KEY for scoring

docker compose up --build -d                    # database and app on http://localhost:8000
uv run python -m app.ingest                     # collect postings
uv run python -m app.scoring --limit 20         # score 20 of them (about $0.04)
```

Then open <http://localhost:8000> to review your matches.

| Guide | Contents |
|---|---|
| [Setup and usage](docs-public/setup.md) | Every configuration file and command option, adding postings by hand, SQL queries, development |
| [Measuring scoring quality](docs-public/evaluation.md) | Building your own gold set, the evaluation report, results and lessons |
| [JSON API](docs-public/api.md) | Endpoints behind the review page |

## Project structure

| Path | Role |
|---|---|
| `app/main.py` | FastAPI application; serves the review page |
| `app/api.py` | Review API: list and filter postings, read one, record a decision, add one by hand |
| `app/static/index.html` | The review page (plain HTML and JavaScript, no build step) |
| `app/config.py` | Settings from environment variables and `.env` (pydantic-settings) |
| `app/user_config.py` | Loads `companies.yaml` and `search.yaml`; location and title filters |
| `app/models.py` | Domain models: `Posting`, `Score` |
| `app/db.py` | SQLAlchemy tables: `postings`, `scores`, `letters`, `llm_calls` |
| `app/sources/` | One client per source: Greenhouse, Lever, Ashby, France Travail |
| `app/ingest.py` | Collection command: fetch, filter, deduplicate, store |
| `app/manual.py` | Add a posting by hand: pasted text, or a Greenhouse / Lever / Ashby job URL |
| `app/llm.py` | `call_llm`: the single entry point for LLM calls, each one logged with its cost |
| `app/profile.py` | Loads the profile and removes contact details before it is sent to the LLM |
| `app/scoring.py` | Scoring prompt, output schema and the scoring command |
| `app/letters.py` | Cover letter prompt, grounding check, local signature and the letters command |
| `app/gold.py` | Loads the gold set, validates labels, freezes the dev/test split |
| `app/evaluate.py` | Scores the gold set and reports accuracy, confusion matrix, costly mistakes, cost and latency |
| `migrations/` | Alembic database migrations |
| `config/*.example.yaml` | Templates for your personal files |
| `docs-public/` | Guides and the screenshot |
| `tests/` | pytest suite |

## Privacy and security

- **Never committed:** `config/*.yaml` (except the templates), `.env`, `data/`. A gitleaks pre-commit
  hook blocks commits containing API keys, and CI scans the whole git history on every push.
- **Never in the Docker image:** `config/`, `.env`, `data/` (see `.dockerignore`). The app container
  reads `config/` through a read-only mount at run time.
- **What leaves your machine:** requests to the job boards you list and, when scoring, your profile and
  each posting, sent to the LLM provider you chose. Contact details (name, email, phone, LinkedIn,
  GitHub) are removed from the profile first.
- **Gemini free tier:** Google states that free-tier data may be used to improve its products. Use a
  paid-tier key if you do not want your profile used that way.

## License

[MIT](LICENSE)
