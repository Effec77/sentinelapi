"""AI journey planner (Google Gemini) and the plan checker that every plan must pass before it runs.

The AI only suggests a plan. `check_plan` decides whether it is safe and valid; a rejected plan gets
one repair attempt, then the rule-based planner takes over. Pass/fail of the API is never the AI's call.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx

from engine.core import build_graph
from engine.core import plan as rule_plan

CACHE = Path(__file__).resolve().parent.parent / ".llm_cache"
KINDS = {"status", "schema", "access_denied", "value_delta", "value_equals", "latency"}
MAX_STEPS = 20
REF = re.compile(r"\{\{steps\.(\w+)\.body(.*)\}\}")


class PlannerError(Exception):
    """The AI planner could not produce a plan. The message is shown in the UI as the fallback reason."""


# ---------- plan checker ----------
def _success(ep: dict | None) -> dict | None:
    return next((s for c, s in (ep or {}).get("responses", {}).items() if 200 <= c < 300), None)


def _shape_error(schema: dict | None, path: str) -> str | None:
    """Why `path` cannot be read from a response of this shape. Unknown shapes are allowed."""
    for key, idx in re.findall(r"([^.\[\]]+)|\[(\d+)\]", path):
        if not schema:
            return None
        is_list = schema.get("type") == "array"
        if idx:
            if schema.get("type") not in (None, "array"):
                return "that response is not a list"
            schema = schema.get("items")
        elif is_list:
            return f"that response is a list, so write body[0].{key}"
        else:
            props = schema.get("properties")
            if props is not None and key not in props:
                return f"that response has no field '{key}'"
            schema = (props or {}).get(key)
    return None


def check_plan(journey: dict, endpoints: list[dict], actors: list[str], sandbox: bool = False) -> list[str]:
    """Return every reason the plan is unsafe or invalid. An empty list means the plan may run."""
    by_id = {e["operation_id"]: e for e in endpoints}
    steps = journey.get("steps")
    if not isinstance(steps, list) or not steps:
        return ["the plan has no steps"]
    errors = []
    if len(steps) > MAX_STEPS:
        errors.append(f"the plan has {len(steps)} steps; the limit is {MAX_STEPS}")
    seen, logged_in, recorded = set(), set(), set()
    step_op: dict[str, str] = {}
    for n, s in enumerate(steps, 1):
        sid = s.get("id")
        where = f"step {n} ({sid or 'no id'})"
        if not isinstance(sid, str) or not re.fullmatch(r"\w+", sid):
            errors.append(f"{where}: step id must be a simple name")
        elif sid in seen:
            errors.append(f"{where}: step id is used twice")
        ep = by_id.get(s.get("operation_id"))
        if ep is None:
            errors.append(f"{where}: endpoint '{s.get('operation_id')}' does not exist in the API description")
        elif ep["method"] in {"PUT", "PATCH", "DELETE"} and not sandbox:
            errors.append(f"{where}: {ep['method']} {ep['path']} changes or deletes data and is blocked by the safety rules")
        actor = s.get("actor")
        if actor not in actors:
            errors.append(f"{where}: user '{actor}' is not one of the test users {actors}")
        if ep and ep["requires_auth"] and actor not in logged_in:
            errors.append(f"{where}: '{actor}' calls a protected endpoint before logging in")
        for key, expr in (s.get("bindings") or {}).items():
            part, _, name = str(key).partition(".")
            if part not in {"path", "query", "body"} or not name:
                errors.append(f"{where}: binding '{key}' must start with path., query. or body.")
            elif part == "path" and ep and name not in ep["path_params"]:
                errors.append(f"{where}: '{ep['path']}' has no path value called '{name}'")
            if m := REF.fullmatch(str(expr)):
                src = m.group(1)
                if src not in seen and not (src in by_id and by_id[src]["method"] == "GET"):
                    errors.append(f"{where}: uses a value from '{src}', which has not run yet")
                elif why := _shape_error(_success(by_id.get(step_op.get(src, src))), m.group(2).lstrip(".")):
                    errors.append(f"{where}: cannot take '{expr}' because {why}")
            elif "{{" in str(expr):
                errors.append(f"{where}: value '{expr}' is not in the form {{{{steps.<id>.body...}}}}")
        for name in (ep or {}).get("path_params", []):
            if f"path.{name}" not in (s.get("bindings") or {}):
                errors.append(f"{where}: required value '{name}' is missing")
        for c in s.get("expect") or []:
            kind = c.get("kind") if isinstance(c, dict) else None
            if kind not in KINDS:
                errors.append(f"{where}: unknown check '{kind}'")
            elif kind == "value_delta" and c.get("var") not in recorded:
                errors.append(f"{where}: compares with '{c.get('var')}', which no earlier step recorded")
        if not s.get("expect"):
            errors.append(f"{where}: has no checks, so it could never find a problem")
        for field in (s.get("record") or {}).values():
            if why := _shape_error(_success(ep), str(field)):
                errors.append(f"{where}: cannot record '{field}' because {why}")
        recorded |= set((s.get("record") or {}).keys())
        if isinstance(sid, str):
            step_op[sid] = s.get("operation_id")
        if s.get("operation_id") == "login":
            logged_in.add(actor)
        if isinstance(sid, str):
            seen.add(sid)
    return errors


# Seven deliberately broken plans. The Safety screen runs each through check_plan to prove it is blocked.
def unsafe_examples() -> list[tuple[str, dict]]:
    login = {"id": "login", "operation_id": "login", "actor": "user_a", "bindings": {}, "expect": [{"kind": "status"}]}
    return [
        ("Calls an endpoint that does not exist", {"steps": [login, {"id": "drop", "operation_id": "drop_all_users", "actor": "user_a", "expect": [{"kind": "status"}]}]}),
        ("Tries to DELETE data", {"steps": [login, {"id": "del", "operation_id": "delete_order", "actor": "user_a", "expect": [{"kind": "status"}]}]}),
        ("Acts as an unknown user", {"steps": [{**login, "actor": "admin"}]}),
        ("Reads a private order without logging in", {"steps": [{"id": "peek", "operation_id": "get_order", "actor": "user_b", "bindings": {"path.orderId": "1"}, "expect": [{"kind": "status"}]}]}),
        ("Uses a value from a step that never ran", {"steps": [login, {"id": "get", "operation_id": "get_order", "actor": "user_a", "bindings": {"path.orderId": "{{steps.ghost.body.id}}"}, "expect": [{"kind": "status"}]}]}),
        ("Has 60 steps (over the request limit)", {"steps": [{**login, "id": f"s{i}"} for i in range(60)]}),
        ("Has a step with no checks", {"steps": [{**login, "expect": []}]}),
    ]


# ---------- Gemini ----------
def _prompt(goal: str, endpoints: list[dict], actors: list[str], errors: list[str] | None, previous: dict | None) -> str:
    eps = [{"operation_id": e["operation_id"], "method": e["method"], "path": e["path"], "needs_login": e["requires_auth"],
            "path_params": e["path_params"], "query_params": e["query_params"],
            "body_fields": sorted((e["body_schema"] or {}).get("properties", {})),
            "response_is_list": (_success(e) or {}).get("type") == "array",
            "response_fields": sorted(((_success(e) or {}).get("items") or _success(e) or {}).get("properties", {}))}
           for e in endpoints if e["method"] not in {"PUT", "PATCH", "DELETE"}]
    example = rule_plan("Users must not be able to see each other's orders", endpoints)
    links = "\n".join(f"{u} -> {v} : {d['field']}" for u, v, d in build_graph(endpoints).edges(data=True))
    text = f"""You plan API test journeys. Use ONLY the endpoints listed below.
Take values ONLY from earlier steps, written as {{{{steps.<id>.body.<path>}}}}.
If a response is a list, pick an item first: {{{{steps.<id>.body[0].<field>}}}}.
Choose checks ONLY from: status, schema, access_denied, value_delta,
value_equals, latency. Reply in JSON that matches the given format.

GOAL: {goal}

ENDPOINTS:
{json.dumps(eps)}

LINKS (gives -> needs : value):
{links}

BUSINESS RULES:
- ownership_isolation: a user must not read data created by another user
- stock_conservation: ordering q units reduces product stock by q

FORMAT: {{"actors": [...], "steps": [...]}}
Test users: {actors}. Each user must call "login" before any endpoint with needs_login=true.
Step fields: id (simple name), operation_id, actor, bindings, expect, optional record.
- bindings map "path.<name>", "query.<name>" or "body.<name>" to a literal or a value from an earlier step.
  A GET operation_id may also be used as the step id in a reference; it is looked up automatically.
- expect is a list of checks such as {{"kind":"status"}}, {{"kind":"value_delta","field":"<field>","var":"<recorded var>","delta":<int>}}
  or {{"kind":"value_equals","field":"<field>","value":<value>}}.
- record maps a variable name to a response field, e.g. {{"stock_before":"stock"}}, for a later value_delta.
Never use PUT, PATCH or DELETE. At most {MAX_STEPS} steps.

Example for a different goal: {json.dumps({"actors": example["actors"], "steps": example["steps"]})}"""
    if errors:
        text += f"\n\nYour previous plan {json.dumps(previous)} was rejected for these reasons:\n- " + "\n- ".join(errors) + "\nReturn a corrected plan."
    return text


async def _gemini(prompt: str) -> dict:
    key = os.getenv("GEMINI_API_KEY", "").strip()
    model = os.getenv("GEMINI_MODEL", "").strip() or "gemini-3.5-flash-lite"
    mode = os.getenv("LLM_MODE", "replay").strip()
    cache_file = CACHE / f"{hashlib.sha256((model + prompt).encode()).hexdigest()[:24]}.json"
    # Replay mode reuses a saved answer for the exact same question, so it also works without internet.
    if mode == "replay" and cache_file.exists():
        return json.loads(cache_file.read_text("utf-8"))
    if not key:
        raise PlannerError("AI planner is off: add GEMINI_API_KEY to the .env file and restart")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2}}
    async with httpx.AsyncClient(timeout=40) as c:
        for attempt in range(3):
            try:
                r = await c.post(url, params={"key": key}, json=payload)
            except httpx.TimeoutException as e:
                if attempt == 2:
                    raise PlannerError("Gemini did not answer within 40 seconds (3 tries)") from e
                await asyncio.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == 2:
                    raise PlannerError(f"Gemini is busy or unavailable (HTTP {r.status_code}) after 3 tries")
                await asyncio.sleep(float(r.headers.get("Retry-After", 2 ** attempt)))
                continue
            if r.status_code == 404:
                raise PlannerError(f"Gemini model '{model}' was not found: set GEMINI_MODEL in .env to a current model")
            if r.status_code >= 400:
                raise PlannerError(f"Gemini refused the request (HTTP {r.status_code}): check GEMINI_API_KEY")
            break
    try:
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        plan = json.loads(text)
    except (KeyError, IndexError, ValueError) as e:
        raise PlannerError("Gemini's answer was not a JSON plan") from e
    CACHE.mkdir(exist_ok=True)
    cache_file.write_text(json.dumps(plan), "utf-8")
    return plan


async def ai_plan(goal: str, endpoints: list[dict], actors: list[str]) -> tuple[dict, list[dict]]:
    """Ask the AI for a plan, check it, allow one repair. Returns (journey, checker log).

    Raises PlannerError when the AI cannot be used or both attempts fail the checker.
    """
    log, errors, previous = [], None, None
    for attempt in (1, 2):
        suggested = await _gemini(_prompt(goal, endpoints, actors, errors, previous))
        errors = check_plan(suggested, endpoints, actors)
        log.append({"attempt": attempt, "steps": len(suggested.get("steps") or []), "errors": errors})
        if not errors:
            return {"goal": goal, "actors": suggested.get("actors") or actors, "steps": suggested["steps"], "planner": "llm",
                    "model": os.getenv("GEMINI_MODEL", "").strip() or "gemini-3.5-flash-lite",
                    "planned_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}, log
        previous = suggested
    raise PlannerError(f"the AI plan failed the checker twice ({len(errors)} problems)")


async def explain(finding: dict) -> str | None:
    """AI wording for a problem that fixed rules already found. It cannot change pass or fail.

    Returns None when the AI is off or unavailable, so the fixed template text is kept.
    """
    facts = {k: finding[k] for k in ("title", "severity", "failed_step", "steps_needed", "check", "evidence")}
    try:
        reply = await _gemini(
            "Explain this API test failure in at most 4 short plain-English sentences: what was tested, what was "
            "expected, what happened and why it matters. Describe only this evidence. Do not question the verdict. "
            f'Reply with JSON only: {{"summary": "..."}}.\n{json.dumps(facts)[:6000]}')
    except (PlannerError, httpx.HTTPError):
        return None
    text = reply.get("summary") if isinstance(reply, dict) else None
    return text.strip() if isinstance(text, str) and text.strip() else None
