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
signal and anomaly Horae has seen, and **they have not yet been run on a real model**,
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

## Not built

- No bar: a low score changes nothing in how the LLM is used. The limits above hold
  whatever it scores.
- No result is kept. A run prints its report and that is all.
- Cases are not yet drafted from proposals that were overruled (`earlier_decisions`
  shows those to the role instead, see the [`agent-work` feed](feeds.md#agent-work)).
  When they are, the drafter will not be the role judged, and a person confirms each.
