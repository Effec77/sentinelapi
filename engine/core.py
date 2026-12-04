"""SentinelAPI engine (showcase build): spec loading, link finding, planning, execution, validation.

Core principle: the AI suggests, fixed rules decide. Pass/fail is decided only by `validate()`.
"""

from __future__ import annotations

import re
import time
from typing import Any

import httpx
import jsonschema
import networkx as nx

BUDGET = 50
LATENCY_MS = 300


# ---------- spec loading ----------
def resolve_refs(node: Any, root: dict, seen: frozenset = frozenset()) -> Any:
    """Resolve local $refs recursively; cycles are left as {} instead of recursing forever."""
    if isinstance(node, dict):
        if "$ref" in node:
            ref = node["$ref"]
            if ref in seen:
                return {}
            target = root
            for part in ref.lstrip("#/").split("/"):
                target = target[part]
            return resolve_refs(target, root, seen | {ref})
        return {k: resolve_refs(v, root, seen) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve_refs(v, root, seen) for v in node]
    return node


def load_spec(spec: dict) -> list[dict]:
    if not str(spec.get("openapi", "")).startswith(("3.0", "3.1")):
        raise ValueError("Only OpenAPI 3.0/3.1 is supported")
    spec = resolve_refs(spec, spec)
    global_sec = bool(spec.get("security"))
    endpoints = []
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            params = op.get("parameters", [])
            body = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
            responses = {}
            for code, r in op.get("responses", {}).items():
                if code.isdigit():
                    responses[int(code)] = r.get("content", {}).get("application/json", {}).get("schema")
            endpoints.append({
                "operation_id": op.get("operationId") or f"{method}_{path}",
                "method": method.upper(),
                "path": path,
                "path_params": [p["name"] for p in params if p["in"] == "path"],
                "query_params": [p["name"] for p in params if p["in"] == "query"],
                "body_schema": body,
                "responses": responses,
                "requires_auth": bool(op.get("security", spec.get("security") if global_sec else None)),
            })
    return endpoints


def _fields(schema: dict | None) -> set[str]:
    if not schema:
        return set()
    if schema.get("type") == "array":
        schema = schema.get("items", {})
    return set(schema.get("properties", {}))


def _resource(path: str) -> str:
    return path.strip("/").split("/")[0]


# ---------- link finding ----------
def build_graph(endpoints: list[dict]) -> nx.DiGraph:
    g = nx.DiGraph()
    by_id = {e["operation_id"]: e for e in endpoints}
    for e in endpoints:
        g.add_node(e["operation_id"], method=e["method"], path=e["path"], auth=e["requires_auth"])

    def ok_schema(e):
        return next((s for c, s in e["responses"].items() if 200 <= c < 300), None)

    token_producer = next(
        (e for e in endpoints if e["method"] == "POST" and not e["requires_auth"]
         and _fields(ok_schema(e)) & {"token", "access_token"}), None)

    def add(p, c, field, conf, rule=False):
        if conf >= 0.6 and p != c and not g.has_edge(p, c):
            g.add_edge(p, c, field=field, confidence=conf, rule=rule)

    for prod in endpoints:
        out = _fields(ok_schema(prod))
        is_list = (ok_schema(prod) or {}).get("type") == "array"
        for cons in endpoints:
            if prod is token_producer and cons["requires_auth"]:
                add(prod["operation_id"], cons["operation_id"], "token", 1.0)
                continue
            # create -> {resourceId} on same resource
            if prod["method"] == "POST" and "id" in out and _resource(prod["path"]) == _resource(cons["path"]):
                for pp in cons["path_params"]:
                    if pp.lower().endswith("id"):
                        add(prod["operation_id"], cons["operation_id"], f"id→{pp}", 0.95)
            # exact field-name match (producers: collection reads and creators)
            if is_list or prod["method"] == "POST":
                ins = set(cons["path_params"]) | set(cons["query_params"]) | _fields(cons["body_schema"])
                for f in sorted((out & ins) - {"token"}):
                    if prod is not token_producer:
                        add(prod["operation_id"], cons["operation_id"], f, 0.9)
            # same resource family, state-changing producer
            if prod["method"] == "POST" and cons["method"] == "POST" and _resource(prod["path"]) == "cart" \
                    and _resource(cons["path"]) == "orders":
                add(prod["operation_id"], cons["operation_id"], "cart", 0.6)
    # business rule: stock_conservation
    if "create_order" in by_id and "get_product" in by_id:
        add("create_order", "get_product", "stock (rule)", 0.6, rule=True)
    return g


def graph_json(g: nx.DiGraph) -> dict:
    return {
        "nodes": [{"id": n, **d} for n, d in g.nodes(data=True)],
        "edges": [{"source": u, "target": v, **d} for u, v, d in g.edges(data=True)],
    }


# ---------- deterministic planner ----------
def plan(goal: str, endpoints: list[dict]) -> dict:
    g = goal.lower()
    if any(k in g for k in ("see each other", "access", "other user")):
        steps = [
            {"id": "login_a", "operation_id": "login", "actor": "user_a", "bindings": {}, "expect": [{"kind": "status"}, {"kind": "schema"}]},
            {"id": "add_item_a", "operation_id": "add_cart_item", "actor": "user_a",
             "bindings": {"body.productId": "{{steps.list_products.body[0].productId}}"}, "expect": [{"kind": "status"}]},
            {"id": "create_order_a", "operation_id": "create_order", "actor": "user_a", "bindings": {}, "expect": [{"kind": "status"}, {"kind": "schema"}]},
            {"id": "login_b", "operation_id": "login", "actor": "user_b", "bindings": {}, "expect": [{"kind": "status"}]},
            {"id": "get_order_as_b", "operation_id": "get_order", "actor": "user_b",
             "bindings": {"path.orderId": "{{steps.create_order_a.body.id}}"}, "expect": [{"kind": "access_denied"}]},
        ]
        actors = ["user_a", "user_b"]
    elif "stock" in g:
        steps = [
            {"id": "login", "operation_id": "login", "actor": "user_a", "bindings": {}, "expect": [{"kind": "status"}]},
            {"id": "list_products", "operation_id": "list_products", "actor": "user_a", "bindings": {}, "expect": [{"kind": "status"}]},
            {"id": "get_product_before", "operation_id": "get_product", "actor": "user_a",
             "bindings": {"path.productId": "{{steps.list_products.body[0].productId}}"}, "expect": [{"kind": "status"}],
             "record": {"stock_before": "stock"}},
            {"id": "add_item", "operation_id": "add_cart_item", "actor": "user_a",
             "bindings": {"body.productId": "{{steps.list_products.body[0].productId}}", "body.quantity": "2"}, "expect": [{"kind": "status"}]},
            {"id": "create_order", "operation_id": "create_order", "actor": "user_a", "bindings": {}, "expect": [{"kind": "status"}, {"kind": "schema"}]},
            {"id": "get_product_after", "operation_id": "get_product", "actor": "user_a",
             "bindings": {"path.productId": "{{steps.list_products.body[0].productId}}"},
             "expect": [{"kind": "value_delta", "field": "stock", "var": "stock_before", "delta": -2}]},
        ]
        actors = ["user_a"]
    else:  # G3 conformance walk in dependency order, logout last
        order = ["login", "list_products", "get_product", "add_cart_item", "create_order", "get_order", "search", "logout"]
        binds = {
            "get_product": {"path.productId": "{{steps.list_products.body[0].productId}}"},
            "add_cart_item": {"body.productId": "{{steps.list_products.body[0].productId}}"},
            "get_order": {"path.orderId": "{{steps.create_order.body.id}}"},
            "search": {"query.q": "key"},
        }
        steps = [{"id": op, "operation_id": op, "actor": "user_a", "bindings": binds.get(op, {}),
                  "expect": [{"kind": "status"}, {"kind": "schema"}]} for op in order]
        actors = ["user_a"]
    return {"goal": goal, "actors": actors, "steps": steps, "planner": "deterministic"}


# ---------- execution ----------
def sample_value(schema: dict) -> Any:
    """Request data: an example, else the first allowed value, else something matching the format or type."""
    if schema.get("examples"):
        return schema["examples"][0]
    if "example" in schema:
        return schema["example"]
    if schema.get("enum"):
        return schema["enum"][0]
    if schema.get("format") == "email":
        return f"test-{time.time_ns()}@example.test"
    return {"string": "test", "boolean": True, "array": [], "object": {}}.get(schema.get("type"), 1)


def _get_path(obj: Any, path: str) -> Any:
    for key, idx in re.findall(r"([^.\[\]]+)|\[(\d+)\]", path):
        obj = obj[int(idx)] if idx else obj[key]
    return obj


def validate(check: dict, ep: dict, status: int, body: Any, latency: float, actor: str, vars: dict) -> dict:
    kind = check["kind"]
    if kind == "status":
        declared = sorted(c for c in ep["responses"] if 200 <= c < 300)
        ok = status in declared
        return dict(kind=kind, expected=" or ".join(map(str, declared)), actual=str(status), passed=ok,
                    message="" if ok else f"returned {status}, but the API description declares {declared[0]}")
    if kind == "schema":
        schema = ep["responses"].get(next((c for c in ep["responses"] if 200 <= c < 300), 200))
        if not schema:
            return dict(kind=kind, expected="-", actual="-", passed=True, message="")
        try:
            jsonschema.validate(body, schema)
            return dict(kind=kind, expected="matches schema", actual="matches schema", passed=True, message="")
        except jsonschema.ValidationError as e:
            jp = "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in e.absolute_path)
            exp = e.schema.get("type", "?")
            act = type(e.instance).__name__.replace("str", "string")
            return dict(kind=kind, expected=f"{jp}: {exp}", actual=f"{jp}: {act} ({e.instance!r})", passed=False,
                        message=f"field {jp} should be {exp} but was {act}")
    if kind == "access_denied":
        ok = status in (401, 403, 404)
        return dict(kind=kind, expected="401/403/404", actual=str(status), passed=ok,
                    message="" if ok else f"user '{actor}' read data belonging to another user")
    if kind == "value_delta":
        before = vars[check["var"]]
        want = before + check["delta"]
        got = (body or {}).get(check["field"])
        ok = got == want
        return dict(kind=kind, expected=f"{check['field']} == {before} {check['delta']:+d} = {want}", actual=f"{check['field']} == {got}",
                    passed=ok, message="" if ok else f"{check['field']} should be {want} after the order, but is {got}")
    if kind == "latency":
        ok = latency < LATENCY_MS
        return dict(kind=kind, expected=f"< {LATENCY_MS} ms", actual=f"{latency:.0f} ms", passed=ok,
                    message="" if ok else f"took {latency:.0f} ms; the limit is {LATENCY_MS} ms")
    return dict(kind=kind, expected="-", actual="-", passed=True, message="")


CATEGORY = {
    "access_denied": ("broken_object_level_authorization", "critical", "One user can read another user's orders"),
    "schema": ("schema_violation", "high", "Response does not match the declared schema"),
    "value_delta": ("state_inconsistency", "high", "Placing an order does not reduce stock"),
    "status": ("contract_violation", "medium", "Wrong success status code"),
    "latency": ("slow_response", "medium", "Response is too slow"),
}


def summary(kind: str, step: dict, check: dict, n_steps: int) -> str:
    if kind == "access_denied":
        return ("Critical: one user can read another user's orders. user_a placed an order. user_b, a different "
                "logged-in user, then asked for that order using its id, and the shop returned the full order "
                "instead of refusing. This means any logged-in user can read any order just by changing the number "
                f"in the address. Repeat it with the {n_steps} steps listed above.")
    if kind == "schema":
        return (f"High: the '{step['operation_id']}' answer does not match the API description ({check['message']}). "
                "Clients that expect a number will break or compute wrong totals. "
                f"Repeat it with the {n_steps} steps listed above.")
    if kind == "value_delta":
        return (f"High: placing an order did not reduce product stock ({check['message']}). The shop can sell items "
                f"it does not have. Repeat it with the {n_steps} steps listed above.")
    if kind == "latency":
        return (f"Medium: '{step['operation_id']}' {check['message']}. Users will notice the delay. "
                f"Repeat it with the {n_steps} steps listed above.")
    return (f"Medium: '{step['operation_id']}' succeeded but {check['message']}. Clients that check for the "
            f"documented code may treat success as failure. Repeat it with the {n_steps} steps listed above.")


async def run_journey(journey: dict, endpoints: list[dict], base_url: str, actors: dict[str, dict],
                      emit, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    by_id = {e["operation_id"]: e for e in endpoints}
    step_ids = [s["id"] for s in journey["steps"]]
    results: dict[str, Any] = {}
    sessions: dict[str, str] = {}
    vars: dict[str, Any] = {}
    findings, passed, failed, sent = [], 0, 0, 0
    outcome = "completed"
    async with httpx.AsyncClient(base_url=base_url, follow_redirects=False, timeout=10, transport=transport) as client:

        async def resolve(expr: str):
            nonlocal sent
            m = re.fullmatch(r"\{\{steps\.([\w]+)\.body(.*)\}\}", expr)
            if not m:
                return expr
            sid, path = m.groups()
            if sid not in results and sid not in step_ids and sid in by_id and by_id[sid]["method"] == "GET":
                sent += 1  # lookup: evidence, not a step
                results[sid] = (await client.get(by_id[sid]["path"])).json()
            return _get_path(results[sid], path.lstrip("."))

        for i, step in enumerate(journey["steps"], 1):
            ep = by_id.get(step["operation_id"])
            if ep is None or ep["method"] in {"PUT", "PATCH", "DELETE"} or sent >= BUDGET:
                outcome = "incomplete"
                break  # safety rules: only known ops, no destructive verbs, request budget
            await emit("step.started", {"index": i, "step": step["id"]})
            path, query, body, headers = ep["path"], {}, {}, {}
            if step["operation_id"] == "login":
                body = dict(actors[step["actor"]])
            elif ep["body_schema"]:
                for f, s in ep["body_schema"].get("properties", {}).items():
                    body[f] = sample_value(s)
            for key, expr in step["bindings"].items():
                where, name = key.split(".", 1)
                val = await resolve(expr)
                if where == "path":
                    path = path.replace("{" + name + "}", str(val))
                elif where == "query":
                    query[name] = val
                else:
                    body[name] = int(val) if isinstance(val, str) and val.isdigit() else val
            if ep["requires_auth"] and step["actor"] in sessions:
                headers["Authorization"] = f"Bearer {sessions[step['actor']]}"
            t0 = time.perf_counter()
            r = await client.request(ep["method"], path, params=query or None,
                                     json=body if ep["body_schema"] or step["operation_id"] == "login" else None, headers=headers)
            sent += 1
            latency = (time.perf_counter() - t0) * 1000
            try:
                rbody = r.json()
            except ValueError:
                rbody = r.text
            results[step["id"]] = rbody
            if step["operation_id"] == "login" and isinstance(rbody, dict) and "token" in rbody:
                sessions[step["actor"]] = rbody["token"]
            for var, field in step.get("record", {}).items():
                vars[var] = rbody[field]
            checks = [validate(c, ep, r.status_code, rbody, latency, step["actor"], {**vars, **c}) for c in step["expect"]]
            ok = all(c["passed"] for c in checks)
            passed += ok
            failed += not ok
            shown_headers = {k: ("Bearer ***" if k == "Authorization" else v) for k, v in headers.items()}
            req = {"method": ep["method"], "url": base_url + path, "query": query, "headers": shown_headers, "body": body or None}
            resp = {"status": r.status_code, "body": rbody}
            await emit("step.completed", {"index": i, "step": step["id"], "operation_id": ep["operation_id"], "actor": step["actor"],
                                          "method": ep["method"], "path": path, "status": r.status_code,
                                          "latency_ms": round(latency, 1), "result": "PASS" if ok else "FAIL",
                                          "checks": checks, "request": req, "response": resp})
            for c in checks:
                if not c["passed"]:
                    cat, sev, title = CATEGORY[c["kind"]]
                    needed = [s["id"] for s in journey["steps"][:i]]
                    f = {"category": cat, "severity": sev, "title": title, "failed_step": step["id"],
                         "operation_id": ep["operation_id"], "steps_needed": needed,
                         "check": {k: c[k] for k in ("kind", "expected", "actual", "message")},
                         "evidence": {"request": req, "response": resp},
                         "summary": summary(c["kind"], step, c, len(needed))}
                    findings.append(f)
                    await emit("finding.created", f)
    return {"steps": passed + failed, "passed": passed, "failed": failed, "findings": len(findings),
            "status": outcome, "finding_list": findings}
