"""SentinelAPI backend: in-memory store, background runs, SSE event stream."""

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent


def _load_env() -> None:
    """Read KEY=value lines from .env into the environment (real environment variables win)."""
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text("utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


_load_env()

from engine.ai_planner import PlannerError, ai_plan, check_plan, unsafe_examples  # noqa: E402
from engine.core import build_graph, graph_json, load_spec, plan, run_journey, validate  # noqa: E402
from engine.export import pytest_for  # noqa: E402
from engine.repo_scan import RepoError, compare, download_github, read_zip, scan  # noqa: E402

log = logging.getLogger("sentinelapi")
SHOPLITE = "http://localhost:8001"
WEB = ROOT / "web" / "index.html"
DEMO_ACTORS = {"user_a": {"email": "alice@shoplite.test", "password": "alice123"},
               "user_b": {"email": "bob@shoplite.test", "password": "bob123"}}

app = FastAPI(title="SentinelAPI")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"], allow_methods=["*"], allow_headers=["*"])

PROJECTS: dict[str, dict] = {}
RUNS: dict[str, dict] = {}
SCANS: dict[str, dict] = {}


@app.get("/")
def index():
    return FileResponse(WEB)


# ---------- projects ----------
async def _fetch_spec(base_url: str) -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{base_url}/openapi.json")
        return r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


async def _make_project(name: str, base_url: str, spec: dict, actors: dict, code: dict | None) -> dict:
    try:
        endpoints = load_spec(spec)
    except (ValueError, KeyError) as e:
        raise HTTPException(422, f"The API description for {name} could not be read: {e}") from e
    async with httpx.AsyncClient(timeout=3) as c:
        try:
            switches = (await c.get(f"{base_url}/__faults")).status_code == 200
        except httpx.HTTPError:
            switches = False  # not every API has bug switches; the UI hides the panel
    routes = (code or {}).get("routes", [])
    has_reset = switches or any(r["path"] == "/__reset" for r in routes)
    pid = uuid.uuid4().hex[:8]
    PROJECTS[pid] = {"id": pid, "name": name, "base_url": base_url, "endpoints": endpoints, "auth": "Bearer token",
                     "graph": graph_json(build_graph(endpoints)), "actors": actors, "fault_switches": switches,
                     "reset_path": "/__reset" if has_reset else None,
                     "code": code and {**{k: v for k, v in code.items() if k != "spec"}, "compare": compare(routes, endpoints)}}
    return project(pid)


@app.post("/api/projects/demo")
async def demo_project():
    spec = await _fetch_spec(SHOPLITE)
    if spec is None:
        raise HTTPException(503, "ShopLite is not running on port 8001. Start it with ./dev.ps1")
    return await _make_project("ShopLite", SHOPLITE, spec, DEMO_ACTORS, None)


class ScanIn(BaseModel):
    github_url: str | None = None
    sample: bool = False


def _save_scan(source: str, files: list[tuple[str, str]]) -> dict:
    result = scan(files)
    if not result["routes"] and not result["spec"]:
        raise HTTPException(422, f"No API routes or OpenAPI file were found in {source}. "
                                 "Supported: FastAPI, Flask and Express route code, or an openapi.json file.")
    sid = uuid.uuid4().hex[:8]
    SCANS[sid] = {"id": sid, "source": source, **result}
    return {k: v for k, v in SCANS[sid].items() if k != "spec"}


@app.post("/api/scans")
async def scan_repo(body: ScanIn):
    if body.sample:
        folder = ROOT / "target_api"
        files = [(f"shoplite/{p.name}", p.read_text("utf-8")) for p in folder.glob("*.py")]
        return _save_scan("sample repo (ShopLite source)", files)
    if not body.github_url:
        raise HTTPException(422, "Give a GitHub link, upload a .zip, or choose the sample repo")
    try:
        files = read_zip(await download_github(body.github_url))
    except RepoError as e:
        log.warning("repo import failed for %s: %s", body.github_url, e)
        raise HTTPException(422, str(e)) from e
    return _save_scan(body.github_url.strip(), files)


@app.post("/api/scans/zip")
async def scan_zip(request: Request, filename: str = "upload.zip"):
    data = await request.body()
    if len(data) > 30 * 1024 * 1024:
        raise HTTPException(413, "The .zip is larger than 30 MB. Zip only the API folder.")
    try:
        files = read_zip(data)
    except RepoError as e:
        raise HTTPException(422, str(e)) from e
    return _save_scan(filename, files)


class Login(BaseModel):
    email: str
    password: str


class ConnectIn(BaseModel):
    scan_id: str
    base_url: str
    user_a: Login
    user_b: Login


@app.post("/api/projects")
async def connect_project(body: ConnectIn):
    s = SCANS.get(body.scan_id)
    if not s:
        raise HTTPException(404, "Scan not found; import the repo again")
    base = body.base_url.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise HTTPException(422, f"'{base}' is not a web address. Use the form http://localhost:8001")
    spec = await _fetch_spec(base) or s["spec"]
    if spec is None:
        raise HTTPException(502, f"No API description at {base}/openapi.json and none in the repo. Is the API running?")
    actors = {"user_a": body.user_a.model_dump(), "user_b": body.user_b.model_dump()}
    name = "ShopLite" if s["source"].startswith("sample") else s["source"].rstrip("/").split("/")[-1].removesuffix(".zip")
    return await _make_project(name, base, spec, actors, s)


@app.get("/api/projects/{pid}")
def project(pid: str):
    p = PROJECTS.get(pid)
    if not p:
        raise HTTPException(404, "Project not found")
    return {k: v for k, v in p.items() if k != "actors"}


def _proj(pid: str) -> dict:
    project(pid)
    return PROJECTS[pid]


# ---------- request builder (Postman-style) ----------
class SendIn(BaseModel):
    operation_id: str
    actor: str | None = None
    path_params: dict[str, str] = {}
    query: dict[str, str] = {}
    body: dict | list | None = None


@app.post("/api/projects/{pid}/send")
async def send(pid: str, body: SendIn):
    p = _proj(pid)
    ep = next((e for e in p["endpoints"] if e["operation_id"] == body.operation_id), None)
    if ep is None:
        raise HTTPException(404, f"Endpoint {body.operation_id} is not in the API description")
    if ep["method"] in {"PUT", "PATCH", "DELETE"}:
        raise HTTPException(403, f"{ep['method']} is blocked by the safety rules (no changing or deleting data)")
    if body.actor and body.actor not in p["actors"]:
        raise HTTPException(422, f"Unknown test user {body.actor}")
    path = ep["path"]
    for k, v in body.path_params.items():
        path = path.replace("{" + k + "}", v)
    headers = {}
    async with httpx.AsyncClient(base_url=p["base_url"], timeout=10) as c:
        try:
            if body.actor and ep["requires_auth"]:
                login = next((e for e in p["endpoints"] if e["operation_id"] == "login"), None)
                if login is None:
                    raise HTTPException(422, "This API has no 'login' endpoint, so requests cannot be sent as a user")
                lr = await c.post(login["path"], json=p["actors"][body.actor])
                if lr.status_code != 200:
                    raise HTTPException(502, f"Logging in as {body.actor} failed with status {lr.status_code}")
                headers["Authorization"] = f"Bearer {lr.json()['token']}"
            t0 = time.perf_counter()
            r = await c.request(ep["method"], path, params=body.query or None, headers=headers,
                                json=body.body if ep["body_schema"] or ep["operation_id"] == "login" else None)
            ms = (time.perf_counter() - t0) * 1000
        except httpx.HTTPError as e:
            raise HTTPException(502, f"Could not reach {p['base_url']}{path}: {e.__class__.__name__}") from e
    try:
        rbody = r.json()
    except ValueError:
        rbody = r.text
    checks = [validate({"kind": k}, ep, r.status_code, rbody, ms, body.actor or "", {})
              for k in (("status", "schema", "latency") if r.status_code < 300 else ("status", "latency"))]
    return {"request": {"method": ep["method"], "url": p["base_url"] + path, "query": body.query,
                        "headers": {"Authorization": "Bearer ***"} if headers else {}, "body": body.body},
            "response": {"status": r.status_code, "body": rbody, "content_type": r.headers.get("content-type")},
            "latency_ms": round(ms, 1), "checks": checks}


# ---------- bug switches ----------
class FaultsIn(BaseModel):
    faults: list[str]


@app.get("/api/projects/{pid}/faults")
async def get_faults(pid: str):
    p = _proj(pid)
    if not p["fault_switches"]:
        raise HTTPException(404, "This API has no bug switches")
    async with httpx.AsyncClient(timeout=5) as c:
        return (await c.get(f"{p['base_url']}/__faults")).json()


@app.post("/api/projects/{pid}/faults")
async def set_faults(pid: str, body: FaultsIn):
    p = _proj(pid)
    if not p["fault_switches"]:
        raise HTTPException(404, "This API has no bug switches")
    async with httpx.AsyncClient(timeout=5) as c:
        r = await c.post(f"{p['base_url']}/__faults", json={"faults": body.faults})
    if r.status_code != 200:
        raise HTTPException(502, f"ShopLite refused the bug switch change: {r.text}")
    return r.json()


# ---------- safety ----------
@app.get("/api/projects/{pid}/safety")
def safety(pid: str):
    p = _proj(pid)
    out = [{"name": name, "errors": check_plan(bad, p["endpoints"], list(p["actors"]))} for name, bad in unsafe_examples()]
    return [{**o, "blocked": bool(o["errors"])} for o in out]


# ---------- runs ----------
class RunIn(BaseModel):
    project_id: str
    goal: str
    planner: str = "deterministic"


async def _reset(p: dict) -> None:
    if p["reset_path"]:
        async with httpx.AsyncClient(timeout=5) as c:
            (await c.post(p["base_url"] + p["reset_path"])).raise_for_status()


@app.post("/api/runs")
async def create_run(body: RunIn):
    p = _proj(body.project_id)
    rid = uuid.uuid4().hex[:8]
    run = {"id": rid, "project_id": p["id"], "goal": body.goal, "status": "running", "events": [], "steps": [],
           "findings": [], "plan": None}
    RUNS[rid] = run

    async def emit(name, data):
        run["events"].append((name, data))
        if name == "step.completed":
            run["steps"].append(data)
        if name == "finding.created":
            run["findings"].append(data)

    async def go():
        await emit("run.started", {"run_id": rid, "goal": body.goal})
        actors = list(p["actors"])
        checker, fallback = [], None
        try:
            if body.planner == "llm":
                try:
                    journey, checker = await ai_plan(body.goal, p["endpoints"], actors)
                except PlannerError as e:
                    log.warning("AI planner fell back to rules for run %s: %s", rid, e)
                    fallback = str(e)
                    journey = plan(body.goal, p["endpoints"])
            else:
                journey = plan(body.goal, p["endpoints"])
            if journey["planner"] == "deterministic":
                errors = check_plan(journey, p["endpoints"], actors)
                checker.append({"attempt": "rules", "steps": len(journey["steps"]), "errors": errors})
                if errors:
                    raise RuntimeError("the rule-based plan failed the checker: " + "; ".join(errors))
            run["plan"] = journey
            await emit("plan.ready", {"planner": journey["planner"], "steps": journey["steps"], "users": journey["actors"],
                                      "checker": checker, "fallback": fallback})
            await _reset(p)
            await asyncio.sleep(0.4)

            async def slow_emit(name, data):
                await emit(name, data)
                if name == "step.completed":
                    await asyncio.sleep(0.45)  # pacing so the live console is watchable

            res = await run_journey(journey, p["endpoints"], p["base_url"], p["actors"], slow_emit)
            res.pop("finding_list")
            run["status"] = "completed"
            await emit("run.completed", res)
        except Exception as e:  # noqa: BLE001 - any failure must reach the UI, not vanish in a background task
            log.exception("run %s failed", rid)
            run["status"] = "failed"
            await emit("run.completed", {"error": f"{e.__class__.__name__}: {e}", "steps": len(run["steps"]),
                                         "passed": 0, "failed": 0, "findings": 0})

    asyncio.create_task(go())
    return {"run_id": rid}


@app.get("/api/runs/{rid}")
def get_run(rid: str):
    r = RUNS.get(rid)
    if not r:
        raise HTTPException(404, "Run not found")
    return {k: v for k, v in r.items() if k != "events"}


def _finding(rid: str, idx: int) -> tuple[dict, dict, dict]:
    run = RUNS.get(rid)
    if not run or idx >= len(run["findings"]) or idx < 0:
        raise HTTPException(404, f"Finding {idx} of run {rid} not found")
    return run, run["findings"][idx], PROJECTS[run["project_id"]]


async def _noop(name, data):
    return None


@app.post("/api/runs/{rid}/findings/{idx}/confirm")
async def confirm(rid: str, idx: int, repeats: int = 3):
    """Repeat the failure to label it constant or random, then shrink it to the fewest steps."""
    run, f, p = _finding(rid, idx)
    if not p["reset_path"]:
        raise HTTPException(422, "This API has no reset route, so repeated runs would not start from the same state")
    steps = {s["id"]: s for s in run["plan"]["steps"]}
    tries = 0

    async def reproduces(ids: list[str]) -> bool:
        nonlocal tries
        tries += 1
        await _reset(p)
        journey = {**run["plan"], "steps": [steps[i] for i in ids]}
        try:
            res = await run_journey(journey, p["endpoints"], p["base_url"], p["actors"], _noop)
        except (KeyError, IndexError, TypeError, ValueError):
            return False  # removing a step broke a later one: this smaller version does not reproduce the bug
        # Same step, same rule and same wrong value; a different failure (e.g. 401 after dropping login) does not count.
        return any(x["failed_step"] == f["failed_step"] and x["check"]["kind"] == f["check"]["kind"]
                   and x["check"]["actual"] == f["check"]["actual"] for x in res["finding_list"])

    repeats = max(1, min(repeats, 10))
    seen = 0
    for _ in range(repeats):
        seen += await reproduces(f["steps_needed"])
    minimal = list(f["steps_needed"])
    by_id = {e["operation_id"]: e for e in p["endpoints"]}
    if seen:
        # Only read (GET) steps are tried for removal. Steps that change data, like placing the order,
        # are what the check is about: dropping one can leave the same wrong value for a different reason.
        for sid in f["steps_needed"][:-1]:
            if by_id[steps[sid]["operation_id"]]["method"] != "GET":
                continue
            trial = [x for x in minimal if x != sid]
            if await reproduces(trial):
                minimal = trial
    await _reset(p)
    label = "Happens every time" if seen == repeats else "Random" if seen else "Could not repeat"
    f["confirmed"] = {"repeats": repeats, "seen": seen, "label": label, "minimal_steps": minimal,
                      "removed": [x for x in f["steps_needed"] if x not in minimal], "runs_used": tries}
    return f["confirmed"]


@app.get("/api/runs/{rid}/findings/{idx}/test.py")
def export_test(rid: str, idx: int):
    run, f, p = _finding(rid, idx)
    ids = (f.get("confirmed") or {}).get("minimal_steps") or f["steps_needed"]
    code = pytest_for(f, ids, run["plan"]["steps"], run["steps"], p["endpoints"], p["base_url"], p["reset_path"])
    name = f"test_{f['category']}.py"
    return PlainTextResponse(code, headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/runs/{rid}/events")
async def events(rid: str):
    if rid not in RUNS:
        raise HTTPException(404, "Run not found")

    async def stream():
        i = 0
        while True:
            evs = RUNS[rid]["events"]
            while i < len(evs):
                name, data = evs[i]
                i += 1
                yield f"event: {name}\ndata: {json.dumps(data)}\n\n"
                if name == "run.completed":
                    return
            await asyncio.sleep(0.1)

    return StreamingResponse(stream(), media_type="text/event-stream")
