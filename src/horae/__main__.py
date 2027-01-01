"""Command line entry point."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

from horae.config import Settings

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


def _serve() -> int:
    settings = Settings.from_env()
    if not settings.tokens and not settings.auth_disabled and not settings.access_file:
        print(
            "No API tokens configured. Set HORAE_TOKENS (create one with `horae token`), "
            "or set HORAE_AUTH_DISABLED=1 for local development.",
            file=sys.stderr,
        )
        return 2

    import uvicorn

    from horae.access import AccessError
    from horae.api import create_app

    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    try:
        app = create_app(settings)
    except AccessError as exc:
        print(exc, file=sys.stderr)
        return 2
    # Stream clients hold their connections open, so do not wait on them forever.
    uvicorn.run(app, host=settings.host, port=settings.port, timeout_graceful_shutdown=5)
    return 0


def _worker() -> int:
    import uvicorn

    from horae.worker.app import create_worker_app

    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    uvicorn.run(
        create_worker_app(),
        host=os.environ.get("HORAE_WORKER_HOST", "0.0.0.0"),
        port=int(os.environ.get("HORAE_WORKER_PORT", "8760")),
    )
    return 0


def _replay(args: argparse.Namespace) -> int:
    """Ask a running Horae to replay history, wait, and print the report."""
    import httpx

    url = os.environ.get("HORAE_URL", "http://127.0.0.1:8750").rstrip("/")
    token = os.environ.get("HORAE_TOKENS", "").split(",")[0].strip()
    body: dict = {"since": args.since, "until": args.until, "record": args.record}
    for key in ("series", "forecaster", "threshold", "min_buckets"):
        if getattr(args, key) is not None:
            body[key] = getattr(args, key)
    if args.inject:
        body["inject"] = {
            "per_series": args.per_series,
            "magnitude": args.magnitude,
            "duration": args.duration,
            "seed": args.seed,
        }
    with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
        response = http.post("/v1/replays", json=body)
        if response.status_code != 202:
            print(response.text, file=sys.stderr)
            return 1
        job = response.json()
        while job["status"] == "running":
            print(f"\r{job['progress']:.0%}", end="", file=sys.stderr, flush=True)
            time.sleep(1)
            job = http.get(f"/v1/replays/{job['id']}").json()
        print("\r", end="", file=sys.stderr)
    if job["status"] != "done":
        print(job["error"], file=sys.stderr)
        return 1
    report = job["report"]
    if not args.list:
        report.pop("anomaly_list", None)
        report.pop("fault_list", None)
    print(json.dumps(report, indent=2))
    return 0


def _eval(args: argparse.Namespace) -> int:
    """Run the evaluation cases on the configured LLM and print the results.
    Started by a person: nothing schedules this, and CI never runs it."""
    from horae import evals, llm

    cases = evals.load(args.role, args.only)
    if args.list:
        for case in cases:
            marks = [m for m in ("hostile", "held_out") if case.get(m)]
            print(f"{case['role']}/{case['name']}" + (f"  ({', '.join(marks)})" if marks else ""))
        return 0
    settings = Settings.from_env()
    try:
        # One call a case, so the hourly cap is the number of cases.
        provider = llm.build(settings.llm_backend, settings.llm_model, settings.ollama_url, len(cases))
    except llm.LLMError as exc:
        print(exc, file=sys.stderr)
        return 2
    if provider is None:
        print("No LLM is configured: set HORAE_LLM_BACKEND.", file=sys.stderr)
        return 2
    results = [evals.run(provider, case) for case in cases]
    status = provider.status()
    report = {"backend": status["backend"], "model": status["model"]} | evals.summary(results)
    print(json.dumps(report | {"results": results}, indent=2))
    return 0 if report["passed"] == report["cases"] else 1


def _eval_draft(args: argparse.Namespace) -> int:
    """Draft a case from a role a person corrected, or confirm one. A person
    starts it: the core never does, and nothing schedules it."""
    from pathlib import Path

    import httpx

    from horae import llm
    from horae.evals import casedraft, draft

    try:
        if args.command == "eval-confirm":
            path = draft.confirm(Path(args.draft), args.held_out)
            print(f"Confirmed; the case is {path}.")
            return 0
        url = os.environ.get("HORAE_URL", "http://127.0.0.1:8750").rstrip("/")
        token = os.environ.get("HORAE_TOKENS", "").split(",")[0].strip()
        with httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
            response = http.get("/v1/roles", params={"basis": "asserted", "limit": 10_000})
        if response.status_code != 200:
            print(response.text, file=sys.stderr)
            return 1
        roles = response.json()
        if args.list or not args.series:
            print(json.dumps(draft.waiting(roles), indent=2))
            return 0
        found = [r for r in draft.corrected(roles) if args.series in (r["series"], draft.decision(r)["id"])]
        if not found:
            print("No role a person corrected has that series or id.", file=sys.stderr)
            return 2
        settings = Settings.from_env()
        provider = llm.build(settings.llm_backend, settings.llm_model, settings.ollama_url, 1)
        if provider is None:
            print("No LLM is configured: set HORAE_LLM_BACKEND.", file=sys.stderr)
            return 2
        path = draft.draft(found[0], draft.asker(provider))
    except (casedraft.DraftFailed, llm.LLMError, OSError, ValueError) as exc:
        print(f"No: {exc}", file=sys.stderr)
        return 2
    print(f"Draft kept at {path}. Read it, then: horae eval-confirm {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="horae", description="The Horae eventing engine.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the Horae core")
    sub.add_parser("worker", help="run the model server (on the GPU machine)")
    t = sub.add_parser("token", help="print a new random bearer token")
    t.add_argument("--name", help="name it, and also print its entry for the access file")
    t.add_argument("--site", default="default", help="the site the token belongs to")
    t.add_argument("--roles", default="read", help="comma-separated: read, ingest, propose, execute, approve")
    t.add_argument(
        "--fronts", action="store_true", help="a client that fronts people, approving only by naming one"
    )
    r = sub.add_parser(
        "replay",
        help="run detection over stored history on a running Horae (HORAE_URL, HORAE_TOKENS)",
    )
    r.add_argument("--since", required=True, help="start of the range, ISO 8601")
    r.add_argument("--until", required=True, help="end of the range, ISO 8601")
    r.add_argument("--series", help="glob over series ids, e.g. 'reading:sensor.*'")
    r.add_argument("--forecaster", choices=["baseline", "timesfm"])
    r.add_argument("--threshold", type=float)
    r.add_argument("--min-buckets", type=int, dest="min_buckets")
    r.add_argument("--record", action="store_true", help="store the anomalies found")
    r.add_argument("--list", action="store_true", help="print each anomaly found")
    r.add_argument("--inject", action="store_true", help="add synthetic faults and measure detection")
    r.add_argument("--per-series", type=int, default=3, dest="per_series")
    r.add_argument("--magnitude", type=float, default=5.0)
    r.add_argument("--duration", type=int, default=12)
    r.add_argument("--seed", type=int, default=0)
    e = sub.add_parser(
        "eval",
        help="run the LLM's evaluation cases on the configured LLM: one call a case, at that cost",
    )
    e.add_argument("role", nargs="?", choices=["placing", "causes", "suggestion"])
    e.add_argument("--only", help="only cases whose name contains this")
    e.add_argument("--list", action="store_true", help="list the cases and call nothing")
    d = sub.add_parser(
        "eval-draft",
        help="draft a placing case from a role a person corrected, on a running Horae (HORAE_URL, "
        "HORAE_TOKENS): one call to the configured LLM, at that cost",
    )
    d.add_argument("series", nargs="?", help="the series, or its id as --list prints it")
    d.add_argument("--list", action="store_true", help="corrected roles with no case yet; calls no model")
    c = sub.add_parser("eval-confirm", help="confirm a drafted case you have read, so that it counts")
    c.add_argument("draft")
    c.add_argument("--held-out", action="store_true", help="keep it from anything that tunes the role")
    args = parser.parse_args(argv)

    if args.command == "eval":
        return _eval(args)
    if args.command in ("eval-draft", "eval-confirm"):
        return _eval_draft(args)

    if args.command == "token":
        from horae.access import AccessError, new_token

        try:
            token, entry = new_token(args.name, args.site, [r for r in args.roles.split(",") if r])
            if entry and args.fronts:
                entry["fronts"] = True
        except AccessError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(token)
        if entry:
            # The entry holds only the token's hash, so the file is not a secret.
            print('Add this to the "tokens" list in the access file:', file=sys.stderr)
            print(json.dumps(entry), file=sys.stderr)
        return 0
    if args.command == "worker":
        return _worker()
    if args.command == "replay":
        return _replay(args)
    return _serve()


if __name__ == "__main__":
    sys.exit(main())
