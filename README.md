# JobCopilot

[![CI](https://github.com/NadhirCh/jobcopilot/actions/workflows/ci.yml/badge.svg)](https://github.com/NadhirCh/jobcopilot/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![Type checked: mypy strict](https://img.shields.io/badge/mypy-strict-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**A personal job-search assistant that reads every posting so you only read the right ones.**

- **Collects** postings from the public job boards of the companies you follow (Greenhouse, Lever,
  Ashby), without duplicates, every few hours on its own.
- **Scores** each one against your profile: an LLM reads the posting and extracts facts, then
  explicit rules decide (`apply` / `maybe` / `skip`), with a fit score and the rules that fired.
- **Drafts a cover letter** for the postings you mark interested, using only facts from your profile,
  and flags anything it cannot trace back to it.
- **Keeps you in charge:** you review the ranked list and decide. It never applies anywhere on its own.

![The review page: postings ranked by fit, with the reasons and the decision rules that fired](docs-public/images/review-page.png)

<sub>Screenshot with fictional companies and postings.</sub>

---

## Results

Scoring quality is measured against hand-labeled postings, never guessed: 30 real postings were
labeled before any model saw them, then split once into a dev set (20, to improve the prompt) and a
frozen test set (10, looked at only at milestones).

| Version | Dev accuracy | Main change |
|---|---|---|
| v1 | 65% | First prompt |
| v2 | 70% | Profile preferences applied strictly; role family checked first |
| v3 | 80% | Title seniority separated from years of experience asked; temperature 0 |
| v4 | 75% | When unsure between `skip` and `maybe`, choose `maybe` |
| **v5** | 85% | The LLM only extracts facts; code applies the decision rules |

**v5 on the held-out test set:** 90% decision agreement (100% on the clear-cut postings),
**no good posting wrongly skipped, no bad posting recommended**, with `gemini-3.5-flash-lite`
(v4: 80% on the same labels).

Versions are chosen by a rule fixed *before* the run: fewest good postings wrongly skipped, because a
wrongly skipped job is gone for good, while a wrong `maybe` costs a minute of reading.

**Read these numbers with care:** 10 test postings means one posting moves accuracy by 10 points,
and three labels were updated for v5 when the years-of-experience rule was set (from the posting
texts, not from model output; v4 is re-graded with the same labels). The protocol, the label
change, the full report and the lessons (including a case of prompt overfitting caught by the test
set) are in [docs-public/evaluation.md](docs-public/evaluation.md).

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
    end
    companies --> ingest
    search --> ingest
    sources --> ingest["Collect: normalize, filter, deduplicate"]
    manual["Add by hand: pasted text or job URL"] --> db
    ingest --> db[(PostgreSQL)]
    db --> scoring["LLM: extract facts"]
    profile --> scoring
    scoring --> rules["Rules in code: decision, fit, rules fired"]
    profile --> rules
    rules --> db
    worker["Worker, every 6 h"] -. runs .-> ingest
    db --> review["Review page: you decide"]
    review --> letter["Cover letter draft, grounding check"]
    profile --> letter
    scoring -. every call logged .-> llm[(llm_calls)]
```

1. **Collect.** For each company you follow, read its public job board. Each source is converted to
   one `Posting` model (HTML cleaned to text, contract and salary pulled out when available).
2. **Filter and store.** Keep postings in your locations and with relevant titles, so no LLM call is
   spent on irrelevant jobs. Stable ids and content fingerprints mean re-running inserts new
   postings, updates edited ones and leaves the rest alone.
3. **Score.** The LLM reads each posting next to your profile and extracts facts in a validated
   JSON schema: role match, level in the title, years asked, contract, location, salary, missing
   languages and skills. Code then applies the rules: a role that isn't yours, a senior title, a
   contract or salary you don't accept, or 3+ years above yours means `skip`; a stretch (an adjacent
   role, 1-2 years above, missing skills) means `maybe`; otherwise `apply`. The fit score (0-100)
   comes from the same facts, and the page shows which rules fired.
4. **Review.** A web page lists postings best score first. You mark each one interested, rejected or
   applied. A posting found elsewhere can be added by pasting its text or its job-board link.
5. **Draft.** For a posting you mark interested, the LLM drafts a cover letter in French or
   English (your choice) and lists every profile fact it used, each with an exact quote. Quotes
   and numbers that cannot be found in your profile (or the posting) are shown as warnings. Your
   name, email and phone are added locally as the signature: they are never sent to the model. You
   edit the draft and send it yourself.

A **worker** runs steps 1 to 3 every 6 hours on its own: new postings arrive in the database
already scored, and the day's best matches are saved to `data/daily/<date>.md`
(`python -m app.daily` prints them on demand).

## Design decisions

- **One posting per LLM call.** Batching would be cheaper per token, but answers would influence each
  other and one bad answer would spoil a batch. Single calls are independent, easy to retry, and each
  score is saved as soon as it is made, so an interrupted run resumes where it stopped.
- **Temperature 0.** The same posting gives the same answer, so two prompt versions can be compared
  fairly: a change in accuracy comes from the prompt, not from chance.
- **The LLM extracts, code decides.** A model answers narrow factual questions more reliably than
  "should I apply?", and rules in code are applied exactly, can be unit-tested, and say why a posting
  was skipped. The years-of-experience tolerance is a profile setting (`max_years_above`).
- **A frozen test set and fixed decision rules.** Labels are written before any model output is seen,
  and the rule for choosing between prompt versions is written before the run. Otherwise accuracy
  numbers drift toward what the prompt author wants to see.
- **Every LLM call goes through one function.** `call_llm` logs the prompt, the answer, the model,
  tokens and latency, including failed calls. It makes every call traceable and providers (Gemini,
  Claude, Groq) interchangeable and easy to fake in tests.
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
| Containers | Docker (non-root image), Docker Compose (app, worker and database, with health checks) |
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

docker compose up --build -d                    # database, worker and app on http://localhost:8000
uv run python -m app.ingest                     # collect and score now, without waiting
uv run python -m app.daily                      # the day's best (the worker also runs it every 6 h)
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
| `app/db.py` | SQLAlchemy tables: `postings`, `scores`, `letters`, `llm_calls`, `runs` |
| `app/sources/` | One client per source: Greenhouse, Lever, Ashby |
| `app/ingest.py` | Collection command: fetch, filter, deduplicate, store |
| `app/daily.py` | The daily list: collect, score the new postings, print and save the day's best |
| `app/worker.py` | Background worker: collects and scores on a schedule, each run logged in `runs` |
| `app/manual.py` | Add a posting by hand: pasted text, or a Greenhouse / Lever / Ashby job URL |
| `app/llm.py` | `call_llm`: the single entry point for LLM calls, each one logged; Gemini, Claude and Groq backends |
| `app/profile.py` | Loads the profile and removes contact details before it is sent to the LLM |
| `app/scoring.py` | Scoring prompt (fact extraction) and the scoring command |
| `app/decision.py` | Decision rules: facts + profile → decision, fit score and the rules that fired |
| `app/letters.py` | Cover letter prompt, grounding check, local signature and the letters command |
| `app/gold.py` | Loads the gold set, validates labels, freezes the dev/test split |
| `app/evaluate.py` | Scores the gold set and reports accuracy, confusion matrix, costly mistakes and latency |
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

## Limitations

- **Small gold set.** 30 labeled postings is enough to catch big mistakes, not to measure small
  gains. Labeling more is the next step for quality.
- **Coverage depends on your list.** Only companies listed in `config/companies.yaml` are read, and
  only if they use Greenhouse, Lever or Ashby. Other postings can be added by hand.
- **One user, one machine.** No accounts and no authentication: the page is meant for localhost or
  a private network.
- **Rules are tuned for one profile.** The thresholds (for example `max_years_above`) live in the
  profile, but the rule set itself reflects one candidate's way of deciding.

## License

[MIT](LICENSE)
