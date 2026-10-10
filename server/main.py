"""SentinelAPI backend (showcase build): in-memory store, background runs, SSE event stream."""

import asyncio
import json
import uuid
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from engine.core import build_graph, graph_json, load_spec, plan, run_journey

SHOPLITE = "http://localhost:8001"
WEB = Path(__file__).resolve().parent.parent / "web" / "index.html"

app = FastAPI(title="SentinelAPI")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"], allow_methods=["*"], allow_headers=["*"])

PROJECTS: dict[str, dict] = {}
RUNS: dict[str, dict] = {}


@app.get("/")
def index():
    return FileResponse(WEB)


@app.post("/api/projects/demo")
async def demo_project():
    async with httpx.AsyncClient() as c:
        try:
            spec = (await c.get(f"{SHOPLITE}/openapi.json")).json()
        except httpx.HTTPError:
            raise HTTPException(503, "ShopLite is not running on port 8001")
    endpoints = load_spec(spec)
    g = build_graph(endpoints)
    pid = "demo"
    PROJECTS[pid] = {"id": pid, "name": "ShopLite", "base_url": SHOPLITE, "endpoints": endpoints,
                     "auth": "Bearer token", "graph": graph_json(g),
                     "actors": {"user_a": {"email": "alice@shoplite.test", "password": "alice123"},
                                "user_b": {"email": "bob@shoplite.test", "password": "bob123"}}}
    return project(pid)


@app.get("/api/projects/{pid}")
def project(pid: str):
    p = PROJECTS.get(pid) or HTTPException(404, "Project not found")
    if isinstance(p, HTTPException):
        raise p
    return {k: v for k, v in p.items() if k != "actors"}


@app.get("/api/projects/{pid}/graph")
def graph(pid: str):
    return project(pid)["graph"]


class RunIn(BaseModel):
    project_id: str
    goal: str
    planner: str = "deterministic"


@app.post("/api/runs")
async def create_run(body: RunIn):
    p = PROJECTS.get(body.project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    rid = uuid.uuid4().hex[:8]
    run = {"id": rid, "goal": body.goal, "status": "running", "events": [], "steps": [], "findings": [], "plan": None}
    RUNS[rid] = run

    async def emit(name, data):
        run["events"].append((name, data))
        if name == "step.completed":
            run["steps"].append(data)
        if name == "finding.created":
            run["findings"].append(data)

    async def go():
        await emit("run.started", {"run_id": rid, "goal": body.goal})
        async with httpx.AsyncClient() as c:
            await c.post(f"{SHOPLITE}/__reset")
        journey = plan(body.goal, p["endpoints"])
        # No LLM key in the showcase build: AI requests fall back to the rule-based planner.
        journey["requested"] = body.planner
        run["plan"] = journey
        await emit("plan.ready", {"planner": journey["planner"], "steps": journey["steps"], "users": journey["actors"]})
        await asyncio.sleep(0.4)

        async def slow_emit(name, data):
            await emit(name, data)
            if name == "step.completed":
                await asyncio.sleep(0.45)  # pacing so the live console is watchable

        try:
            res = await run_journey(journey, p["endpoints"], p["base_url"], p["actors"], slow_emit)
            res.pop("finding_list")
            run["status"] = "completed"
            await emit("run.completed", res)
        except Exception as e:  # noqa: BLE001
            run["status"] = "failed"
            await emit("run.completed", {"error": str(e), "steps": len(run["steps"]), "passed": 0, "failed": 0, "findings": 0})

    asyncio.create_task(go())
    return {"run_id": rid}


@app.get("/api/runs/{rid}")
def get_run(rid: str):
    r = RUNS.get(rid)
    if not r:
        raise HTTPException(404, "Run not found")
    return {k: v for k, v in r.items() if k != "events"}


@app.get("/api/runs/{rid}/findings")
def findings(rid: str):
    return get_run(rid)["findings"]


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
