# SentinelAPI

Autonomous API reliability agent. **The AI suggests, fixed rules decide.**
It reads an OpenAPI description, maps how endpoints feed each other, plans multi-user journeys from a plain-language goal, runs them, and reports bugs with exact reproduction steps.

> Showcase build. The full spec is in `../SENTINELAPI_BUILD_SPEC.md`. Still to do: LLM planner + verifier, SQLite store, React/Vite UI, baselines, pytest suite.

## Run (Windows)
```powershell
uv sync
./dev.ps1        # or: make dev
```
Open http://localhost:8000. ShopLite (demo target) runs on :8001 with faults `F1,F2,F3,F4`.

## Demo script
1. Overview → **Load demo project** (9 endpoints).
2. API Map → explain the links (token, productId, id→orderId, dashed stock rule).
3. Run Console → G1 → watch step 5 `get_order_as_b` fail (critical: broken object-level authorization).
4. Findings → read the summary and steps to reproduce.
5. Run G2 → stock not reduced, total is a string, 200 instead of 201.
