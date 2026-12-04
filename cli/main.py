"""SentinelAPI command line: the same engine as the website, for terminals and release pipelines.

    sentinel scan <folder | file.zip | GitHub link> [--base URL]
    sentinel run  --goal "..." [--config sentinel.json] [--planner rules|ai] [--fail-on high]
    sentinel check [--config sentinel.json] [--report out/]     # every saved goal; the release gate
    sentinel compare [--config sentinel.json]                   # against two simpler testers

Exit codes: 0 = passed, 1 = problems at or above --fail-on, 2 = SentinelAPI itself could not run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx

from engine.ai_planner import PlannerError, ai_plan, check_plan, explain
from engine.baselines import one_at_a_time, plain_agent
from engine.core import load_spec, plan, run_journey
from engine.repo_scan import RepoError, compare, download_github, read_folder, read_zip, scan

SEVERITY = {"medium": 1, "high": 2, "critical": 3}
DEFAULT_CONFIG = "sentinel.json"


class UsageError(Exception):
    """Bad input or an unreachable API: printed as one clear line, exit code 2."""


# ---------- output ----------
COLOR = sys.stdout.isatty() and not os.getenv("NO_COLOR")


def paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if COLOR else text


def bold(t): return paint(t, "1")
def dim(t): return paint(t, "2")
def red(t): return paint(t, "31")
def green(t): return paint(t, "32")
def orange(t): return paint(t, "38;5;208")


def say(*parts: str) -> None:
    print(*parts, flush=True)


# ---------- config ----------
def load_config(path: str | None) -> dict:
    p = Path(path or DEFAULT_CONFIG)
    if not p.exists():
        if path:
            raise UsageError(f"Config file {p} was not found.")
        return {}
    try:
        cfg = json.loads(p.read_text("utf-8"))
    except ValueError as e:
        raise UsageError(f"Config file {p} is not valid JSON: {e}") from e
    unknown = set(cfg) - {"base_url", "users", "reset_path", "planner", "fail_on", "goals", "sandbox"}
    if unknown:
        raise UsageError(f"Config file {p} has unknown keys {sorted(unknown)}.")
    return cfg


def settings(args, cfg: dict) -> dict:
    s = {
        "base_url": (args.base or cfg.get("base_url") or "").rstrip("/"),
        "users": cfg.get("users") or {},
        "reset_path": cfg.get("reset_path"),
        "planner": args.planner or cfg.get("planner", "rules"),
        "fail_on": args.fail_on or cfg.get("fail_on", "high"),
        "sandbox": bool(args.sandbox or cfg.get("sandbox", False)),
    }
    if not s["base_url"]:
        raise UsageError("No API address. Pass --base http://host:port or set base_url in sentinel.json.")
    if s["planner"] not in {"rules", "ai"}:
        raise UsageError(f"--planner must be 'rules' or 'ai', not '{s['planner']}'.")
    if s["fail_on"] not in {*SEVERITY, "none"}:
        raise UsageError(f"--fail-on must be one of critical, high, medium, none; not '{s['fail_on']}'.")
    # Passwords may come from the environment so a CI secret never has to live in the repo.
    for actor in ("user_a", "user_b"):
        env = os.getenv(f"SENTINEL_{actor.upper()}_PASSWORD")
        if env and actor in s["users"]:
            s["users"][actor]["password"] = env
    if set(s["users"]) != {"user_a", "user_b"}:
        raise UsageError("Two test users are needed: set users.user_a and users.user_b (email, password) in sentinel.json.")
    return s


async def fetch_endpoints(base_url: str) -> list[dict]:
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(f"{base_url}/openapi.json")
            r.raise_for_status()
            spec = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise UsageError(f"Could not read {base_url}/openapi.json ({e.__class__.__name__}). Is the API running?") from e
    try:
        return load_spec(spec)
    except (ValueError, KeyError) as e:
        raise UsageError(f"The API description at {base_url}/openapi.json could not be read: {e}") from e


# ---------- one goal ----------
async def run_goal(goal: str, s: dict, endpoints: list[dict], quiet: bool = False) -> dict:
    actors = list(s["users"])
    fallback = None
    if s["planner"] == "ai":
        try:
            journey, _ = await ai_plan(goal, endpoints, actors)
        except PlannerError as e:
            fallback = str(e)
            journey = plan(goal, endpoints)
    else:
        journey = plan(goal, endpoints)
    errors = check_plan(journey, endpoints, actors, s["sandbox"])
    if errors:
        raise UsageError(f"The plan for '{goal}' failed the safety checker: {errors[0]}")
    if s["reset_path"]:
        async with httpx.AsyncClient(timeout=10) as c:
            (await c.post(s["base_url"] + s["reset_path"])).raise_for_status()

    if not quiet:
        say("")
        say(bold(goal))
        planner = "AI" if journey["planner"] == "llm" else "rules"
        say(dim(f"  planned by {planner}, {len(journey['steps'])} steps, checker passed") + (orange(f"  ({fallback})") if fallback else ""))

    async def emit(name, data):
        if name == "step.completed" and not quiet:
            mark = green("PASS") if data["result"] == "PASS" else red("FAIL")
            say(f"  {mark}  {data['actor']:<7} {data['method']:<5} {data['path']:<22} {data['status']}  {dim(str(data['latency_ms']) + ' ms')}")

    t0 = time.perf_counter()
    res = await run_journey(journey, endpoints, s["base_url"], s["users"], emit, sandbox=s["sandbox"],
                            explain=explain if s["planner"] == "ai" else None)
    res["goal"] = goal
    res["planner"] = journey["planner"]
    res["fallback"] = fallback
    res["seconds"] = round(time.perf_counter() - t0, 2)
    return res


def print_findings(findings: list[dict]) -> None:
    for f in sorted(findings, key=lambda f: -SEVERITY[f["severity"]]):
        sev = f["severity"].upper()
        say(f"\n  {red(sev) if f['severity'] != 'medium' else orange(sev)}  {bold(f['title'])}")
        say(f"     expected {f['check']['expected']}, got {red(f['check']['actual'])}")
        say(dim(f"     steps: {' -> '.join(f['steps_needed'])}"))


def blocking(findings: list[dict], fail_on: str) -> list[dict]:
    if fail_on == "none":
        return []
    return [f for f in findings if SEVERITY[f["severity"]] >= SEVERITY[fail_on]]


# ---------- commands ----------
async def cmd_scan(args) -> int:
    src = args.source
    if src.startswith(("http://", "https://")):
        files = read_zip(await download_github(src))
    elif src.endswith(".zip"):
        try:
            files = read_zip(Path(src).read_bytes())
        except FileNotFoundError as e:
            raise UsageError(f"Zip file {src} was not found.") from e
    else:
        files = read_folder(src)
    result = scan(files)
    say(bold(f"Scanned {src}"))
    say(f"  {result['files_scanned']} files, {len(result['routes'])} routes, framework: {', '.join(result['frameworks']) or 'unknown'}")
    for r in result["routes"]:
        say(f"  {r['method']:<6} {r['path']:<28} {dim(r['file'] + ':' + str(r['line']))}")
    if args.base:
        cmp = compare(result["routes"], await fetch_endpoints(args.base.rstrip("/")))
        say("")
        say(bold("Code against the live API"))
        say(f"  {green(str(len(cmp['matched'])))} match   {orange(str(len(cmp['undocumented'])))} hidden   {len(cmp['not_in_code'])} missing from code")
        for r in cmp["undocumented"]:
            say(f"  {orange('hidden')}  {r['method']:<6} {r['path']:<24} {dim(r['file'] + ':' + str(r['line']))}")
        for r in cmp["not_in_code"]:
            say(f"  missing {r['method']:<6} {r['path']}")
    if not result["routes"] and not result["spec"]:
        raise UsageError(f"No API routes or OpenAPI file were found in {src}.")
    return 0


async def cmd_run(args) -> int:
    s = settings(args, load_config(args.config))
    endpoints = await fetch_endpoints(s["base_url"])
    res = await run_goal(args.goal, s, endpoints, quiet=args.json)
    stop = blocking(res["finding_list"], s["fail_on"])
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print_findings(res["finding_list"])
        say("")
        say(summary_line(res["passed"], res["failed"], len(res["finding_list"]), stop, s["fail_on"],
                         res["status"] == "incomplete"))
    return 1 if stop else 2 if res["status"] == "incomplete" else 0


async def cmd_check(args) -> int:
    cfg = load_config(args.config)
    s = settings(args, cfg)
    goals = cfg.get("goals") or []
    if not goals:
        raise UsageError("No goals to check. Add a \"goals\" list to sentinel.json.")
    endpoints = await fetch_endpoints(s["base_url"])
    say(bold(f"SentinelAPI release check: {len(goals)} goals against {s['base_url']}"))
    results = [await run_goal(g, s, endpoints) for g in goals]
    findings = [f | {"goal": r["goal"]} for r in results for f in r["finding_list"]]
    print_findings(findings)
    stop = blocking(findings, s["fail_on"])
    passed, failed = sum(r["passed"] for r in results), sum(r["failed"] for r in results)
    say("")
    incomplete = any(r.get("status") == "incomplete" for r in results)
    say(summary_line(passed, failed, len(findings), stop, s["fail_on"], incomplete))
    if args.report:
        out = Path(args.report)
        out.mkdir(parents=True, exist_ok=True)
        report = {"base_url": s["base_url"], "fail_on": s["fail_on"], "release_allowed": not stop and not incomplete,
                  "passed": passed, "failed": failed, "goals": [{k: v for k, v in r.items() if k != "finding_list"} for r in results],
                  "findings": findings}
        (out / "sentinel-report.json").write_text(json.dumps(report, indent=2), "utf-8")
        (out / "sentinel-report.md").write_text(markdown_report(report), "utf-8")
        say(dim(f"Report written to {out / 'sentinel-report.json'} and {out / 'sentinel-report.md'}"))
    return 1 if stop else 2 if incomplete else 0


async def cmd_compare(args) -> int:
    """SentinelAPI next to the two testers from the report, on the same API."""
    cfg = load_config(args.config)
    s = settings(args, cfg)
    goals = cfg.get("goals") or []
    endpoints = await fetch_endpoints(s["base_url"])

    async def reset():
        if s["reset_path"]:
            async with httpx.AsyncClient(timeout=10) as c:
                (await c.post(s["base_url"] + s["reset_path"])).raise_for_status()

    await reset()
    single = await one_at_a_time(endpoints, s["base_url"], s["users"]["user_a"])
    found = set()
    for goal in goals:
        res = await run_goal(goal, s, endpoints, quiet=True)
        found |= {f["category"] for f in res["finding_list"]}
    say(bold("Comparison on " + s["base_url"]))
    say(f"  one-at-a-time tester: {single['requests']} requests, {len(single['problems'])} failed calls")
    for p in single["problems"]:
        say(dim(f"      {p}"))
    await reset()
    try:
        agent = await plain_agent("Find bugs in this API", endpoints, s["base_url"], s["users"])
        say(f"  plain AI agent:       {agent['requests']} requests, {len(agent['problems'])} problems claimed")
        for p in agent["problems"]:
            say(dim(f"      {p}"))
    except PlannerError as e:
        say(orange(f"  plain AI agent:       not run ({e})"))
    say(f"  SentinelAPI:          {len(found)} kinds of problem: {', '.join(sorted(found)) or 'none'}")
    return 0


def summary_line(passed: int, failed: int, n: int, stop: list, fail_on: str, incomplete: bool = False) -> str:
    head = f"{passed} steps passed, {failed} failed, {n} problems."
    if stop:
        return red(bold(f"FAILED  {head} {len(stop)} at or above '{fail_on}': release blocked."))
    if incomplete:
        return orange(bold(f"INCOMPLETE  {head} A run stopped before its last step: release not cleared."))
    return green(bold(f"PASSED  {head} Nothing at or above '{fail_on}': release allowed."))


def markdown_report(r: dict) -> str:
    verdict = "✅ Release allowed" if r["release_allowed"] else "❌ Release blocked"
    lines = [f"## SentinelAPI release check: {verdict}", "",
             f"API `{r['base_url']}` · {r['passed']} steps passed, {r['failed']} failed · blocking level: **{r['fail_on']}**", "",
             "| Goal | Steps | Problems |", "|---|---|---|"]
    lines += [f"| {g['goal']} | {g['passed']}/{g['steps']} passed | {g['findings']} |" for g in r["goals"]]
    if r["findings"]:
        lines += ["", "| Severity | Problem | Expected | Actual |", "|---|---|---|---|"]
        lines += [f"| {f['severity']} | {f['title']} | `{f['check']['expected']}` | `{f['check']['actual']}` |" for f in r["findings"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="sentinel", description="SentinelAPI: test API journeys from the terminal.")
    sub = p.add_subparsers(dest="cmd", required=True)

    sc = sub.add_parser("scan", help="find API routes in a folder, .zip or GitHub repo")
    sc.add_argument("source", help="folder, .zip file or https://github.com/owner/repo")
    sc.add_argument("--base", help="running API address, to compare code against the live API")

    for name, helptext in (("run", "run one goal"), ("check", "run every goal in sentinel.json; the release gate"),
                           ("compare", "compare with a one-at-a-time tester and a plain AI agent")):
        c = sub.add_parser(name, help=helptext)
        if name == "run":
            c.add_argument("--goal", required=True, help="plain-language goal, e.g. \"Users must not see each other's orders\"")
            c.add_argument("--json", action="store_true", help="print the result as JSON")
        elif name == "check":
            c.add_argument("--report", help="folder to write sentinel-report.json and .md into")
        c.add_argument("--sandbox", action="store_true", help="allow PUT, PATCH and DELETE on a throwaway server")
        c.add_argument("--config", help=f"settings file (default: {DEFAULT_CONFIG} if present)")
        c.add_argument("--base", help="API address, overrides base_url")
        c.add_argument("--planner", choices=["rules", "ai"], help="journey planner (default: rules)")
        c.add_argument("--fail-on", choices=["critical", "high", "medium", "none"], help="lowest severity that fails (default: high)")

    args = p.parse_args(argv)
    env = Path(__file__).resolve().parent.parent / ".env"
    if env.exists():  # same file the web app reads; real environment variables win
        for line in env.read_text("utf-8-sig").splitlines():
            key, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())
    handler = {"scan": cmd_scan, "run": cmd_run, "check": cmd_check, "compare": cmd_compare}[args.cmd]
    try:
        return asyncio.run(handler(args))
    except (UsageError, RepoError) as e:
        print(red(f"error: {e}"), file=sys.stderr)
        return 2
    except httpx.HTTPError as e:
        print(red(f"error: request to the API failed ({e.__class__.__name__}: {e}). Is it running?"), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
