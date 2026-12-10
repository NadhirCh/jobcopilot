# JSON API

The review page is built on a small JSON API. It is served by the same app, and its interactive
documentation (OpenAPI) is at <http://localhost:8000/docs> while the app runs.

Every posting is shown with its **latest score**: if a posting was scored by several prompt versions,
the most recent one wins. `score_outdated` is `true` when the posting changed after it was scored.

## Endpoints

| Method | Path | What it does |
|---|---|---|
| `GET` | `/api/postings` | List postings, best score first, then unscored ones |
| `GET` | `/api/postings/{id}` | One posting, with its full description |
| `POST` | `/api/postings/{id}/status` | Record your decision: `{"status": "interested"}` |
| `POST` | `/api/postings/manual` | Add a posting by hand (pasted text or a job-board URL) |
| `GET` | `/api/postings/{id}/letter` | The latest cover letter draft (`404` if none) |
| `POST` | `/api/postings/{id}/letter` | Draft a new cover letter: one LLM call, only for postings marked interested |
| `PUT` | `/api/postings/{id}/letter` | Save your edits on the latest draft: `{"body": "..."}` |
| `GET` | `/api/stats` | Counts per decision and per status, and the last automatic collection (`last_run`) |
| `GET` | `/health` | `{"status": "ok"}` |

### `GET /api/postings`

| Parameter | Default | Meaning |
|---|---|---|
| `decision` | all | `apply`, `maybe`, `skip` or `unscored`; repeat it to combine (`?decision=apply&decision=maybe`) |
| `status` | all | `new`, `interested`, `rejected` or `applied`; repeatable |
| `min_score` | `0` | Keep postings scored at least this much (0-100) |
| `company` | | Exact company name, case-insensitive |
| `q` | | Text to find in the title |
| `since` | | Only postings first seen at or after this time (ISO 8601, e.g. `2026-12-10T07:00:00Z`; a plain date means midnight UTC) |
| `limit` / `offset` | `50` / `0` | Pagination (`limit` at most 200) |

The answer is `{"total": 123, "items": [...]}`. Each item has the posting's id, title, company,
location, URL, source and status, plus `score`, `decision`, `track`, `reasons`, `red_flags`,
`prompt_version` and `score_outdated` (all `null` or empty if the posting is not scored yet).

### `POST /api/postings/manual`

```json
{ "url": "https://jobs.lever.co/acme/1234-abcd", "score": true }
```

```json
{ "title": "Backend Engineer", "company": "Acme", "location": "Paris",
  "description": "The text of the posting…", "score": false }
```

- **Pasted text** (`description`) needs a `title` and a `company`. Pasting the same text twice gives
  the same posting.
- **A URL alone** must be a Greenhouse, Lever or Ashby job page: it is fetched through the board's
  public API and gives the same posting as the collection would, so there is no duplicate. Any other
  site needs the pasted text (no scraping).
- **`score`** (default `true`) scores the posting right away: one LLM call. If scoring fails, the
  posting is still saved and `score_error` says why.

| Answer | When |
|---|---|
| `201` | New posting: `{"posting": {...}, "created": true, "score_error": null}` |
| `200` | Already known: same body, `"created": false` |
| `422` | Missing fields, an unsupported URL without text, or a job no longer on its Ashby board |
| `502` | The job board could not be reached or answered with an error (for example a closed Greenhouse or Lever job) |

### Cover letters

`POST /api/postings/{id}/letter` takes an optional body `{"language": "fr"}` or
`{"language": "en"}` (French if omitted). It answers `201` with the letter, `409` if the posting is not marked
interested (no LLM call is made), `404` if the posting does not exist, and `502` if the model call
or its answer failed (the call is still logged in `llm_calls`).

A letter has:

| Field | Meaning |
|---|---|
| `body` | Your edited version if you saved one, else the draft |
| `draft` / `edited` | The draft as written, and whether you saved edits |
| `language`, `track`, `prompt_version`, `model` | How it was written |
| `claims` | Each fact about you that the letter uses, with its quote from your profile |
| `issues` | Quotes or numbers that could not be found in your profile or the posting: check them |
| `posting_changed` | `true` if the posting was edited after the letter was drafted |
