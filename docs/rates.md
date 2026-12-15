# Rates

How Horae judges a drain or a fill, and says when it will reach its limit. Back to the [README](../README.md).

This is the first detector of step 2 of the ecosystem model ([design](../design.md),
4.10). A battery, a tank, a filter or a meter is [placed](placing.md) as a `drain`
or a `fill`. Its level is meant to move, so judging the level against a forecast
says little. What can be wrong is the rate, and what is worth knowing ahead is when
it gets where it is going.

It is a report. It opens no anomaly and raises no question yet.

## What is worked out

Every half hour, for each series placed as a drain or a fill, from its history hour
by hour over `HORAE_HISTORY_DAYS`:

- **Movement** in the series' own direction: down for a drain, up for a fill. A
  reset (a jump back of at least five typical steps) is not movement and is left out,
  so a meter that starts again each midnight still has a daily rate.
- **The rate of each whole day**, counted back from the latest hour. A day with fewer
  than 18 known hours does not count.
- **Status.** With a week of earlier days, the latest day is compared with them:
  `fast` or `slow` if it is more than six robust standard deviations from the median
  day, else `ok`. Before that, `learning`. The spread on each side is the wider of
  the robust spread and the one that side's tail shows, so a series that is busy two
  days in seven is not flagged on each of them.
- **The limit**, where one is known: 0 or 100 for a percentage; otherwise the level
  it was reset from before, if that happened at least twice and from about the same
  level. A series reset at the same hour each time is reset by the clock and is
  heading for nothing. One that has gone past the level it was reset from, and was
  not reset, has shown that level was no limit, and is given none.
- **Hours to the limit**: the distance left, divided by a fast day's rate (the 90th
  percentile), the median day's and a slow day's (the 10th): soonest, expected,
  latest. It is a band from what was seen, not a probability.

```sh
curl -H "Authorization: Bearer $TOKEN" http://localhost:8750/v1/rates
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8750/v1/rates?status=fast'
```

Those out of the ordinary come first, then the nearest to their limit. Rates are in
the series' unit per day. `since` is when a series came to its present status.

## How far to trust it

Measured on synthetic tanks with a daily cycle of use and hour-to-hour noise. The
tests in `tests/test_rates.py` hold each of these to a slightly looser bound:

| | Result |
|---|---|
| A day at three times the usual use | found in at least 98% |
| A day at twice the usual use | found in about 83% |
| A day with no use at all | found in about 96% |
| An ordinary day called fast or slow | 4 in 12,000 series: steady, busy weekends, days varying by 20% and by 50%. Under 0.1% |
| Expected time to empty, two to ten days out | median error 8%; within 25% of what happened in 91% |
| What happened fell between soonest and latest | 94% |

What it does not do:

- It needs a week of days before it judges, and two resets before it trusts a limit
  that is not a percentage.
- It knows no drivers. A tank that empties faster in cold weather is `fast` on the
  first cold day. Explaining that is the envelope's and the hypotheses' work.
- A change that builds over many days moves the median with it and is not flagged.
- A limit taken from two resets can be wrong: a glitch that looks like a reset counts
  as one. It is dropped only once the series passes it.
- A series must first be placed as a drain or a fill. One the LLM proposed as a
  drain but whose history does not yet show it is not judged.

## Not built yet

Opening an anomaly when a rate is out of the ordinary, publishing the time to a
limit as a projection for Aletheia, and the detectors for rhythm and "never".
Silence is in [heartbeats](heartbeats.md).
