---
name: sentinel
description: Test a running API for real bugs with the SentinelAPI CLI (users seeing each other's data, wrong stock or totals, answers that break the API description, slow responses). Use when the user asks to test, check, scan or security-test an API, find API bugs, or check if an API is safe to release; also after changing API code, to confirm a fix.
---

# SentinelAPI

SentinelAPI sends real requests to a running API, following a plain-language goal, and reports every rule the API broke with proof (what was sent, what came back, why it is wrong).

Run every command from the project root. On Windows use `.\sentinel.cmd`; elsewhere `uv run python -m cli`.

## Commands

| Need | Command |
| --- | --- |
| Find the API routes in code | `.\sentinel.cmd scan <folder, .zip or GitHub URL> --base <api url>` |
| Test one goal | `.\sentinel.cmd run --goal "<goal in plain words>" --json` |
| Test every saved goal (release check) | `.\sentinel.cmd check --report sentinel-out` |

Settings (API address, test users, saved goals) are in `sentinel.json`.

Exit codes: `0` no serious bug, `1` serious bug found (release blocked), `2` the tool could not run (API down, bad settings).

## How to work

1. Check the API is up: `curl -s <base_url>/openapi.json`. If it is down, tell the user how to start it; do not guess results.
2. Run `check` (or `run --goal ... --json` for one goal).
3. For each finding, tell the user in plain words: which rule broke, the request that showed it, what came back.
4. If asked to fix: open the route the finding names, fix the root cause, then run the same command again and show it now passes.
5. Never report a pass if the command exited `2`. Say the tool could not run, and why.
