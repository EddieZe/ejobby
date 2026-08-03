# AI Tool Usage

## Tools I Used

- **Claude Code (Opus 5)** — spec authoring: turned a component/endpoint outline into the
  full SDD document set (requirements, architecture, data model, design, decisions).

## What Helped Most

1. **Turning a rough outline into a traceable spec set.** I supplied a component list,
   an ASCII architecture diagram, the endpoint list, and the job lifecycle state machine.
   AI expanded that into numbered, testable requirements (FR-1…FR-13) cross-referenced
   from the design doc, so every endpoint traces back to a requirement and forward to an
   acceptance test.

2. **Surfacing the gaps in the requirements.** Rather than guessing, it flagged four
   forks that would have caused rework if assumed wrong — worker model (custom consumer
   vs. Celery), auth, retry semantics, and API framework — plus open questions I hadn't
   considered (result size limits, retention policy, JWT identity source).

## What I Had to Fix

Concurrency is where AI advice is most often subtly wrong, and the assignment asks
specifically about it — but the fixes I actually had to push for were broader:

- **Unnecessary network calls.** The dashboard re-fetched the entire job list on every
  poll, even when nothing had changed. I had it gate the list request on a change signal
  from the stats endpoint, and lengthened the polling interval. On an idle queue that
  went from a full list fetch every tick to none at all.
- **A silently truncated job list.** The table loaded only the first 100 jobs, with no
  indication that more existed and no way to reach them. I asked for a loaded-of-total
  count on the tab, plus lazy loading as you scroll.

## What AI Struggled With

Mostly it did the job, provided detailed prompts iterated in small steps. The
friction was in verification rather than generation: it produces confident, plausible
code and documentation that still needs checking — and once that blocked me outright.

It shipped a change that crashed every job while the whole test suite passed, because the
tests it had written did not cover the worker at all. Jobs simply stopped running and
nothing reported it; I only found out by submitting one and noticing it never left
`pending`. 

None of it was hard to correct once found — finding it was the work.