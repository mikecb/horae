# Settling

How a question ends. Back to the [README](../README.md).

This is step 3 of the ecosystem model ([design](../design.md), 4.10). When an
anomaly is investigated, Horae opens a question (a rival set, see
[hypotheses](hypotheses.md)) and re-tests it every hour. Until now nothing closed
one: a question stayed open, and kept its recommendations open, long after the
anomaly was over and whatever the tests said. Settling gives each an outcome once
the evidence it already has allows one.

By default it only reports (`HORAE_SETTLING=shadow`).

## The outcomes

Every hour, after the re-test, each open question that was opened for an anomaly is
looked at:

| Outcome | When |
|---|---|
| `explained` | A cause is supported, and no anomaly is open on the series |
| `expected` | The series' [role](placing.md) says that what was seen is how it behaves: it is placed as `none`, or as a drain or a fill whose [rate](rates.md) is ordinary |
| `coincidence` | No proposed cause did better than chance ("coincidence" is supported), the anomaly has ended, and nothing new has arrived for `HORAE_SETTLE_QUIET_DAYS` |
| `unanswerable` | No cause is left that the data can speak to (each is refuted, untestable or too slow, or none was proposed), the anomaly has ended, and nothing new has arrived for the same time |

"Something new" is a hypothesis added or an anomaly on the series. A question with
a cause still being tested stays open, and so does one whose drain or fill is fast
or slow. A question a person asked themselves (one with no anomaly behind it, or
with an end date) is never settled for them.

Settling decides nothing about a hypothesis. Whether a cause is supported is the
Bayesian comparison's verdict; settling reads it and says whether more testing can
change the answer. So its mistakes are that comparison's: a cause wrongly supported
gives a question wrongly explained.

Each question carries `outcome`, `outcome_why` and `outcome_at`. While it is open,
`outcome` is how it would end and `outcome_why` also says why one with no outcome
stays open.

```sh
curl -H "Authorization: Bearer $TOKEN" http://localhost:8750/v1/settling
```

gives how many questions have ended and how, how many would, why the rest stay
open, and the share that end explained or expected. That share is the measure the
design sets for building further: it was 8 supported in 279.

## Modes

| `HORAE_SETTLING` | What happens |
|---|---|
| `off` | Nothing |
| `shadow` (default) | Each open question is given the outcome it would end with. None is closed |
| `on` | A question with an outcome is closed: it is no longer re-tested and its open recommendations are withdrawn. Its hypotheses and evidence are kept |

With `on`, when the same series breaks again the one question about it is opened
again with what it had learned, and a note says so. No second question is started.
A person can reopen a question (`PATCH /v1/rival-sets/{id}` with `status: open`); it
is then left alone for the quiet period.

## What it does not do

- "Expected" rests only on roles. The design's fuller meaning, a model that predicts
  the reading from its drivers, is not built, so an envelope is never `expected`.
- `coincidence` is not in the design's list. It is kept apart from `expected` so
  that the share above is not flattered: it says nothing was found, not that
  nothing was wrong.
- A cause that is testable and never decided keeps its question open for ever.
- The design's `superseded` is not a state: a recurrence reopens the question.
- It runs hourly, so a question ends up to an hour after it could.
