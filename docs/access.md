# Sites, tokens and roles

Who may do what, and how unrelated systems are kept apart in one instance. Back to the
[README](../README.md).

## The simple case

With nothing configured beyond `HORAE_TOKENS`, there is one site and every token may
do everything. That is all a single home needs.

## Roles

Every token carries roles, and each API route needs one.

| Role | Allows | Give it to |
|---|---|---|
| `read` | Reading anything Horae holds or has concluded, and the event stream | Dashboards, agents |
| `ingest` | Sending events, history, entities and relations; registering as a connector | Connectors |
| `propose` | Posing questions, adding hypotheses, asking for an investigation, reporting a test, running a replay | Agents, people |
| `execute` | Registering what it can carry out, claiming an action that is due and reporting what happened | A connector that carries out actions |
| `approve` | Deciding on recommendations, approving and cancelling plans, rollback, halt and resume, setting objectives | People |

A request with no valid token gets 401. A valid token without the role gets 403.

**Do not give an autonomous agent `approve`.** The point of the roles is that nothing
approves a plan it will then carry out. A client that fronts a person, such as the Home
Assistant integration, may hold both `approve` and `execute`, because the approval it
sends is a person's click. The audit log records which token did what.

An agent from outside connects through the [MCP adapter](agents.md), which has no tool
for anything that needs `approve` even if its token holds it.

A route that has not been assigned a role is refused, so a new endpoint is closed
until someone decides who it is for.

## Sites

A site is a boundary of causation: things in different sites cannot cause each other.
Your home's network and heating are one site. A second property is another. A work
cloud account is another. If you would ever want one question to span two sites, make
them one site.

Each site has its own database files and its own everything else: log templates,
anomalies, hypotheses, objectives, plans, audit log and event stream. A token belongs
to exactly one site, and the site is taken from the token, never from the request. The
same entity name in two sites is two different things.

Sites share only the code, the domain packs, and model servers that keep no state.

## The access file

Further sites and limited tokens are declared in a JSON file named by
`HORAE_ACCESS_FILE`.

```json
{
  "sites": {
    "rental": {},
    "work": {"syslog_udp_port": 5515, "retention_days": 90}
  },
  "tokens": [
    {"name": "dashboard", "site": "default", "roles": ["read"], "sha256": "9f2c…"},
    {"name": "rental-ha", "site": "rental", "roles": ["read", "ingest", "propose", "execute", "approve"], "sha256": "41aa…"},
    {"name": "work-agent", "site": "work", "roles": ["read", "propose"], "sha256": "c07e…"}
  ]
}
```

- **Sites.** The site named `default` always exists and keeps its data where it has
  always been. Each other site's data goes in `sites/<name>/` under the data
  directory. A site may override most settings; it may not change where data lives or
  how clients connect.
- **Syslog** is off for every site but the default unless the site names ports of its
  own, since two sites cannot listen on one port.
- **Tokens** in `HORAE_TOKENS` are the owner's: every role, on the default site.
  Tokens in the file have exactly the roles listed.
- **A token is stored as its hash**, so the file is not a secret. `token` in place of
  `sha256` is accepted for convenience, and then the file is one.

Make a token and its entry with:

```sh
horae token --name work-agent --site work --roles read,propose
```

The token is printed once, to standard output. The entry to paste into the file is
printed after it. Horae reads the file at start-up, so restart after changing it.

`GET /v1/whoami` tells a client its name, site and roles.

## Feed readers

The platform's other systems read Horae's [feeds](feeds.md) as service clients of the
identity provider, not with Horae tokens. The access file grants a client one site's
feeds:

```json
{"feed_readers": [{"client": "aletheia-rental", "site": "rental", "feeds": ["readings"]}]}
```

`HORAE_FEED_READERS` does the same for the default site. Such a client may read the
feeds it is granted and nothing else; a Horae token with `read` reads every feed of
its site.

## Memory

Each site runs its own stores, and each has its own memory cap
(`HORAE_DUCKDB_MEMORY_LIMIT`, 512 MB by default). On a small machine, lower it per
site in the access file when adding sites.
