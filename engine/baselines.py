"""The two testers SentinelAPI is compared with (report section 5.13).

- one_at_a_time: calls every endpoint once as a single user and accepts any success code.
- plain_agent: the same AI model with one tool, "send a request". No graph, no fixed checks,
  at most 30 requests. It decides by itself what is a problem.
"""

from __future__ import annotations

import json

import httpx

from engine.ai_planner import _gemini
from engine.core import sample_value

AGENT_LIMIT = 30


async def one_at_a_time(endpoints: list[dict], base_url: str, user: dict) -> dict:
    calls, problems = [], []
    async with httpx.AsyncClient(base_url=base_url, timeout=10, follow_redirects=False) as c:
        headers = {}
        login = await c.post("/auth/login", json=user)
        if login.status_code == 200:
            headers["Authorization"] = f"Bearer {login.json()['token']}"
        # logout goes last so it does not cancel the token the other calls use
        for e in sorted(endpoints, key=lambda e: e["operation_id"] == "logout"):
            if e["method"] in {"PUT", "PATCH", "DELETE"}:
                continue
            path = e["path"]
            for name in e["path_params"]:
                path = path.replace("{" + name + "}", "1")
            body = None
            if e["body_schema"]:
                body = {k: sample_value(s) for k, s in e["body_schema"].get("properties", {}).items()}
            if e["operation_id"] in {"login", "register"}:
                body = dict(user)
            r = await c.request(e["method"], path, json=body, headers=headers if e["requires_auth"] else {})
            calls.append({"operation_id": e["operation_id"], "status": r.status_code})
            if r.status_code >= 300:
                problems.append(f"{e['operation_id']} returned {r.status_code}")
    return {"tester": "one-at-a-time", "requests": len(calls), "problems": problems, "calls": calls}


async def plain_agent(goal: str, endpoints: list[dict], base_url: str, users: dict) -> dict:
    """Raises engine.ai_planner.PlannerError when the AI cannot be used."""
    history: list[dict] = []
    eps = [{"method": e["method"], "path": e["path"]} for e in endpoints]
    async with httpx.AsyncClient(base_url=base_url, timeout=10, follow_redirects=False) as c:
        while len(history) < AGENT_LIMIT:
            reply = await _gemini(
                f"You are testing a web API. Goal: {goal}\nBase address: {base_url}\n"
                f"Test users: {json.dumps(users)}\nEndpoints: {json.dumps(eps)}\n"
                f"Requests so far: {json.dumps(history)[-12000:]}\n"
                'Reply with JSON only. To send a request: {"method": "...", "path": "...", "body": null, "token": null}. '
                'When finished: {"done": true, "problems": ["..."]}.')
            if reply.get("done"):
                return {"tester": "plain AI agent", "requests": len(history), "problems": reply.get("problems", [])}
            path = str(reply.get("path", ""))
            if not path.startswith("/") or path.startswith("//"):
                history.append({"error": f"'{path}' is not a path on this server"})
                continue
            method = str(reply.get("method", "GET")).upper()
            if method not in {"GET", "POST"}:  # kept so a comparison run cannot destroy data
                history.append({"error": f"{method} is not allowed"})
                continue
            headers = {"Authorization": f"Bearer {reply['token']}"} if reply.get("token") else {}
            r = await c.request(method, path, json=reply.get("body"), headers=headers)
            history.append({"method": method, "path": path, "status": r.status_code, "answer": r.text[:600]})
    return {"tester": "plain AI agent", "requests": len(history), "problems": [], "note": "stopped at the request limit"}
