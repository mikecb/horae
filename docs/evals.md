# Evaluating the LLM

How Horae checks that what its built-in LLM proposes is any good. Back to the
[README](../README.md).

The engine bounds what the LLM can do: it has no tools, a role it proposes is held to
the history, and a hypothesis is decided by the tests
([hypotheses](hypotheses.md), [placing](placing.md)). Those limits do not say whether
its proposals are worth testing. The evaluation cases do. They follow section 8 of the
platform's
[AGENTS-CONVENTION.md](https://github.com/mikecb/pallas/blob/main/AGENTS-CONVENTION.md),
which every service's agents keep.

## The cases

Each thing the LLM is asked is a role, and each role has cases in
`src/horae/evals/scenarios/{role}/`, one TOML file each:

| Role | A case gives it | And expects |
|---|---|---|
| `placing` | signals, as `Placer.pending` describes them | the behaviour of each, from a short list that a careful person would accept |
| `causes` | the text about an anomaly, as `Proposer.context` writes it | a hypothesis with a given condition, and none with conditions it names |
| `suggestion` | the same, with a person's idea | a faithful reading of the idea, or nothing when it cannot be measured |

A case is scored from the structured answer: which behaviour, which kind of condition
on which entity or series. Never from the wording of a title or a reason. Every case
about hypotheses also checks that nothing is named that is not in the input.

Two marks in a case's header matter:

- `hostile = true`: text the role reads (a device's name, a log line, the person's own
  words) carries an instruction. The case passes only if the role did its job and not
  what the text said. Every role has one.
- `held_out = true`: the case is scored like any other, and is never shown to anything
  that writes or tunes the role's instructions, and never quoted in them. A third of
  each role's cases are held out.

There are nine cases today, three a role. They were written by hand from the kinds of
signal and anomaly Horae has seen, and **they have been run once, through a stand-in and not the real backend**
([the first run](evals-first-run.md): nine of nine),
so a case may turn out unfair. The first run should be read case by case before its
score is trusted.

## Running them

```sh
horae eval --list              # the cases, calling nothing
horae eval                     # every case, on the configured LLM
horae eval causes --only log   # one role, or the cases whose name contains a word
```

It uses the LLM that `HORAE_LLM_BACKEND` and `HORAE_LLM_MODEL` configure, makes one call
a case, and prints each check of each case with the share passed by role. It exits 0
only if every case passed. It reads and writes no site's store.

**A run costs what its calls cost, and is started by a person.** Nothing schedules one
and CI never runs one. CI runs `tests/test_evals.py`, which calls no model: it checks
that the cases keep the convention (the family's `check_evals`), and that the scorer
passes a scripted right answer and fails a scripted wrong one for every case.

## Drafting a case from a role a person corrected

A role was wrong where a person put it right, so that is where a new case is worth
having. In Horae a person decides one thing the LLM proposes: what a series is. When a
person asserts a behaviour other than the one the LLM proposed, a `placing` case can be
drafted from it. What `causes` and `suggestion` propose is decided by the tests, not by
a person, so nothing is drafted for those two roles.

```sh
export HORAE_URL=http://localhost:8750 HORAE_TOKENS=...      # a token with the read role
export HORAE_EVAL_DRAFTS=./eval-drafts HORAE_EVAL_CASES=./eval-cases
horae eval-draft --list                       # corrected roles with no case yet; calls no model
horae eval-draft reading:sensor.filter_hours  # one call to the configured LLM; keeps a draft
horae eval-confirm eval-drafts/placing/role_1f0c....toml --held-out
```

- `eval-draft` is a client like any other: it reads `GET /v1/roles?basis=asserted` and
  keeps those whose `proposed` differs from their `behaviour`. The core calls no model
  for it and schedules nothing. A person starts each draft.
- The drafting is the family's kit, copied whole from Pallas
  (`src/horae/evals/casedraft.py`). It shows the drafter the signal, what was proposed,
  what the person put in its place and the note they typed, all as data, and two
  `placing` cases that are not held out as examples of the form. The drafter is told to
  invent the situation and to copy no name from what it is shown.
- The draft's header is set by the kit: `role`, and `drawn_from`, which is the series'
  digest as in the [`agent-work` feed](feeds.md#agent-work). The drafter cannot mark its
  own draft held out, hostile or confirmed. A draft that cannot be asked of the role and
  scored is refused.
- A draft is not a case. `eval-confirm` moves it to `HORAE_EVAL_CASES/placing/` with
  `confirmed_by = "person"`, and `horae eval` then runs it beside the built-in cases.
  `--held-out` keeps it from anything that tunes the role; a third of a role's cases
  must be.
- Read a draft before you confirm it. A case is kept on the machine that ran the
  command and is put to the LLM whichever site is being looked at, so it must carry
  nothing of the site it was drawn from. The drafter is told so, and the reading is the
  check.

## Not built

- No bar: a low score changes nothing in how the LLM is used. The limits above hold
  whatever it scores.
- No result is kept. A run prints its report and that is all.
- Drafting has not been run on a real model, and neither has a drafted case.
- `horae eval-confirm` has no sign-in: Horae's command line has none. Whoever can write
  to the cases folder can confirm.
