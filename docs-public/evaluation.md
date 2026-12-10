# Measuring scoring quality

An LLM that ranks job postings is only useful if it agrees with *you*. JobCopilot measures that
agreement on a **gold set**: real postings that you label by hand before any model sees them.

## The protocol

1. **Collect about 30 real postings** as text files in `data/gold/postings/` (`001.txt`, `002.txt`, …):
   URL on the first line, then `Title : …`, `Company : …`, `Location : …` lines, a blank line and the
   text. Mix clear matches, clear mismatches and borderline cases.
2. **Label each one yourself** in `data/gold/labels.csv`, **before** running any model:

   ```
   id,decision,fit,main_reason,red_flags,hesitated
   ```

   `decision` is `apply`, `maybe` (or `maybe_apply`) or `skip`; `fit` is `low`, `medium`, `high` or a
   number 0-100; `hesitated` is `true` when you were not sure yourself.
3. **Check the labels and freeze the split once** (20 dev / 10 test, stratified by decision):

   ```bash
   uv run python -m app.gold check
   uv run python -m app.gold split
   ```

4. **Iterate on the dev set only:**

   ```bash
   uv run python -m app.evaluate --split dev --dry-run     # count and setup check, no LLM call
   uv run python -m app.evaluate --split dev
   ```

5. **Look at the test set only at milestones**, once per prompt you want to keep:

   ```bash
   uv run python -m app.evaluate --split test --milestone
   ```

Two rules keep the numbers meaningful:

- **Never change a label after seeing the model's answer.** If a label really was wrong, write down the
  change and its reason, and treat earlier results as optimistic.
- **Never tune a prompt on the test set.** It exists to tell you how the prompt does on postings it was
  not tuned for.

`data/` is git-ignored: the postings belong to the companies that published them, and your labels are
personal.

## The report

- **Decision accuracy**, overall and split between the postings you were sure about and the ones where
  you hesitated.
- A **confusion matrix** (your decision against the model's).
- **Costly mistakes**, counted apart: a posting you would apply to that the model skips (you never see
  it), and a posting you would skip that the model recommends.
- **Fit-band agreement and bias**: does the model score higher or lower than you on average?
- **Latency** per posting, from the `llm_calls` log.
- **Every disagreement**, with your reason next to the model's.

A JSON copy of each run is saved in `data/eval/runs/`, so prompt versions can be compared later.

## Results so far

Model `gemini-3.5-flash-lite`, temperature 0, one posting per call. Gold set of 30 postings (20 dev,
10 test).

| Prompt | Dev accuracy | What changed |
|---|---|---|
| v1 | 65% | First prompt |
| v2 | 70% | Profile preferences applied strictly; role family checked first; `maybe` kept for real uncertainty |
| v3 | 80% | Title seniority separated from years of experience asked; temperature 0 |
| v4 | 75% | When unsure between `skip` and `maybe`, choose `maybe` |
| **v5** | 85% | The LLM only extracts facts (role match, title level, years asked, contract, location, salary, missing skills); rules in `app/decision.py` decide |

Dev numbers are recomputed with the current labels. One dev label was corrected after the first runs
(an end-of-studies internship labeled `apply`, against the profile's own "no internship" rule), which
makes the v1 to v3 numbers slightly optimistic.

**Label change for the years rule (v5).** The profile owner set an explicit rule: 3 or more years of
experience asked above theirs is a `skip`. It was applied to every gold posting from the years
written in the posting text (not from model output): three labels became `skip` (two dev, one
test). The old labels are kept, and v4 is re-graded below with the new ones.

**v4 was kept** over v3 although v3 scored higher on dev. The rule, written down *before* the run, was: fewest
good postings wrongly skipped, with at least 65% accuracy. A wrong `skip` hides a job for good; a
wrong `maybe` costs a minute of reading.

**Held-out test set (run once per version):**

| Metric | v4 | **v5** |
|---|---|---|
| Decision accuracy | 80% (70% before the label change) | **90% (9/10)** |
| When the labeler was sure | 100% | 100% |
| When the labeler hesitated | 33% | 67% (3 postings) |
| Good postings wrongly skipped | 0 | 0 |
| Bad postings recommended | 0 | 0 |
| Fit-band agreement | 90% | 90% |

**v5 is kept:** no good posting wrongly skipped on dev or test, and higher accuracy. Its only test
disagreement is a borderline posting labeled `maybe` that it rated `apply`. With 10 test postings,
the gap with v4 is one posting.

### Lessons

- The model decides like its user on clear cases; borderline cases stay hard, for the model as for the
  person who labeled them.
- **Overfitting happens even with prompts.** A preference added to fix one dev posting made the model
  miss a test posting. A rule should not be written for a single example.
- Models easily confuse "senior in the title" with "years of experience asked": the prompt has to tell
  them apart explicitly.
- With 20 + 10 postings, one posting moves accuracy by 5 or 10 points: look at which postings changed,
  not only at the number.
- Running the same evaluation twice by mistake gave the same 20 decisions: run-to-run noise is low.
- **Splitting extraction from decision** removed most errors: each wrong answer now points to one
  wrong fact (for example a description asking for "a senior profile" read as a senior title) or
  to a rule, and a rule change can be replayed on stored facts without a single new LLM call.
- When the rules and the labels disagree, decide which one is right, then change it everywhere and
  write it down; never only for the postings the model got wrong.
