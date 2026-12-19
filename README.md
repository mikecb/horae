# Horae

[![CI](https://github.com/mikecb/horae/actions/workflows/ci.yml/badge.svg)](https://github.com/mikecb/horae/actions/workflows/ci.yml)

Horae watches a system, notices when something is off, works out the likely cause,
and tells you what is worth doing about it. It is named after the Greek goddesses
of the seasons and natural order.

It watches a whole estate at once: the systems an organization runs, the network
and buildings they sit in, and how each acts on the others. The engine is the same
for every kind of system; what is particular to one lives in a connector.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/architecture-dark.svg">
  <img alt="Events flow from your system through six stages in the Horae core, each served by a different kind of model, and out to a client that carries out approved steps." src="docs/images/architecture-light.svg">
</picture>

Each kind of model does one job. Learned models forecast and suggest; explicit maths
sets the probabilities and makes the choices. [How the parts fit together](docs/architecture.md)
explains the diagram.

## What it does

1. **Takes in events.** Sensor readings, state changes and logs arrive over HTTP or
   syslog.
2. **Notices anomalies.** Each signal is compared with a forecast of what it should
   be doing. A sustained departure is an anomaly.
3. **Proposes causes.** Things that happened just before, and optionally an LLM,
   suggest what might be behind it.
4. **Tests them.** Each candidate is weighed against history, against coincidence,
   and against "something nobody has thought of". The result is a probability.
5. **Recommends.** It suggests a test to settle the question, or a fix, ranked by
   the objectives you have set: limits that must never be crossed, targets to meet,
   and budgets to stay within.
6. **Acts, if you let it.** With your approval it can ask a client such as Home
   Assistant to carry out a plan, and it puts things back if anything goes wrong.

Three things it will not do:

- **Touch your system directly.** It holds no credentials for it. A client does the
  acting, and only what you approved.
- **Call an association a cause.** Watching shows what goes together. Only a
  deliberate test makes Horae say one thing causes another.
- **Let an LLM decide.** A model may suggest and explain. It never sets a
  probability or chooses an action.

## Try it

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
export HORAE_TOKENS=$(.venv/bin/horae token)
.venv/bin/horae serve
```

Or with containers: put `HORAE_TOKENS=<token>` in `.env`, then `docker compose up -d`.

The image is published to `ghcr.io/mikecb/horae`, so nothing needs building.

### Which image runs

Every image is built from `main` by `.github/workflows/image.yml`, and carries
signed build provenance and a signed bill of materials.

| Tag | What it is |
| --- | --- |
| `edge` | The newest build of `main` |
| `sha-<commit>` | The build of one commit |
| `latest`, `0.2.0` | A release: the image already built for the tagged commit, not a rebuild |

`compose.yaml` runs `latest` unless `HORAE_IMAGE` is set in `.env`.
`scripts/verified-pull.sh` sets it. It pulls a tag, checks that the image's
provenance says it was built in this repository, by that workflow, from
`main`, and only then pins the image's digest in `.env`:

```sh
scripts/verified-pull.sh --up        # the latest release
scripts/verified-pull.sh edge --up   # follow main
```

A TrueNAS custom app has no `.env`: TrueNAS keeps its compose configuration.
Name the app and the script pins the digest there instead, for every service
that runs this image, and TrueNAS redeploys the app:

```sh
sudo scripts/verified-pull.sh --truenas horae        # the app's name in TrueNAS
sudo scripts/verified-pull.sh edge --truenas horae
```

The script is all the NAS needs, not the repository. An app pinned to a
digest has no newer image for TrueNAS's own updates to find, so this is how
it moves; run again on the same digest, it changes nothing.

It needs `docker` and [`gh`](https://cli.github.com); TrueNAS does not ship
`gh`, so unpack its Linux release into a dataset and put that on `PATH`. To
check an image by hand:

```sh
gh attestation verify oci://ghcr.io/mikecb/horae@sha256:<digest> \
  --repo mikecb/horae \
  --signer-workflow mikecb/horae/.github/workflows/image.yml \
  --source-ref refs/heads/main
```

To release, raise `version` in `pyproject.toml` in a pull request, then tag
the merged commit `v<version>` and push the tag. The tag must match the
version and be on `main`, and the image for that commit must verify.

Send it a reading:

```sh
curl -H "Authorization: Bearer $HORAE_TOKENS" -H 'Content-Type: application/json' \
  -d '{"events":[{"time":"2026-11-29T14:03:11Z","source":"home_assistant",
       "entity":"sensor.living_room_temperature","value":21.4,"unit":"°C"}]}' \
  http://localhost:8750/v1/events
```

The API is on port 8750. Every endpoint is documented interactively at `/v1/docs`.

In practice you will not send readings by hand. A *connector* does it for one system.
The Home Assistant integration, [horae-ha](https://github.com/mikecb/horae-ha), is the
first; [the connector guide](docs/connectors/README.md) says how to build another.

## Guides

| Guide | Covers |
|---|---|
| [How the parts fit together](docs/architecture.md) | The diagram above, the five kinds of model and what each may not do |
| [Detection](docs/detection.md) | Series, anomalies, replaying history to tune detection, the optional forecast server |
| [Long history](docs/history.md) | Hourly and daily summaries kept for years, local days, and sending years of history at once |
| [Placing](docs/placing.md) | What each signal is and how it should behave: roles from packs, from the shape of its history, or from a person |
| [Rates](docs/rates.md) | Drains and fills judged on how fast they move, and when each reaches its limit |
| [Heartbeats](docs/heartbeats.md) | Signals that have gone quiet for longer than their own history of gaps makes ordinary |
| [Hypotheses](docs/hypotheses.md) | Asking what causes an effect, reading the probabilities, how candidates are proposed, LLM backends |
| [Settling](docs/settling.md) | How a question ends: explained, expected, coincidence or unanswerable |
| [Deciding and acting](docs/deciding.md) | Recommendations, objectives, deliberate tests, approved actions and their safeguards |
| [Planning ahead](docs/planning.md) | World models, schedules chosen against objectives, and the JEPA experiment |
| [Sites, tokens and roles](docs/access.md) | Keeping unrelated systems apart, and limiting what each client may do |
| [Agents](docs/agents.md) | Letting an AI agent read, propose and carry out, but never approve, over the Model Context Protocol |
| [Event stream](docs/stream.md) | Hearing about changes without polling |
| [Feeds for the platform](docs/feeds.md) | What Aletheia and the platform's other systems read from Horae, and who may read it |
| [Configuration](docs/configuration.md) | Every setting and its default |
| [Design](design.md) | Why it is built this way, and what is and is not built |
| [Connectors](docs/connectors/README.md) | The contract for linking a system to Horae, the kit for building one, and the [Home Assistant brief](docs/connectors/home-assistant.md) |

## Status

Everything in the list above is built and tested, with these caveats:

- It has not yet run on real data, or on the small machine it is meant for.
- The forecast server for TimesFM has only been tested against a stand-in model.
  Without it, Horae uses a simpler built-in forecaster.
- Of the LLM backends, only Claude Code has been run against the real service.
- Acting is off by default and limited to simple on/off devices.
- Planning has only been run on synthetic buildings, and the JEPA only on those.
- The learned decision model has only been run against a stand-in for Clef and Jev.
- Acting, planning, the JEPA and the learned decision model are frozen: they stay as
  built and get no new work. Horae's job is to explain anomalies and project what can
  go wrong next. The [design](design.md) says why (2.1) and what is proposed in their
  place (4.10).
- Of that proposal, [placing](docs/placing.md), [rates](docs/rates.md),
  [heartbeats](docs/heartbeats.md) and [settling](docs/settling.md) are built.
  Placing changes nothing until `HORAE_PLACING=on`, settling nothing until
  `HORAE_SETTLING=on`, and rates and heartbeats only report.

## Develop

```sh
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format .
```

Changes go in by pull request to `main`. CI runs lint, the tests on Python 3.11 to
3.13, and a build and smoke test of the container image. `pre-commit install` runs
the lint and formatting before each commit.

## Licence

MIT. See [LICENSE](LICENSE).
