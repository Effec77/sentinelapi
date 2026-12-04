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

## Using the website
1. **Connect API**: give a GitHub link or `.zip` of your API code, the running API's address and two test users.
2. **API map**: see which values each endpoint gives to the next.
3. **Run test**: write a goal, or pick a suggested one.
4. **Findings**: repeat and shrink, download as pytest, fix your code, then re-check.

The API needs an OpenAPI 3 description and an endpoint with operationId `login` that returns a `token`.
A `/__reset` route in the code is used, if present, to start every run from the same state.

AI planner: set `GEMINI_API_KEY` (and optionally `GEMINI_MODEL`) in `.env`. Without a key it falls back to the
rule-based planner and says so. With `LLM_MODE=replay`, answers are saved in `.llm_cache/` and reused offline.

## Command line (CLI)
Same engine as the website, no browser needed. On Windows use `.\sentinel.cmd`; anywhere use `uv run python -m cli`.
```powershell
.\sentinel.cmd scan target_api --base http://localhost:8001     # routes in the code vs the live API
.\sentinel.cmd run --goal "Users must not be able to see each other's orders"
.\sentinel.cmd check --report out                                 # every goal in sentinel.json; the release gate
```
Settings live in `sentinel.json` (API address, test users, goals, `fail_on`). Passwords can come from
`SENTINEL_USER_A_PASSWORD` / `SENTINEL_USER_B_PASSWORD` instead. Exit codes: `0` passed, `1` problems at or
above `fail_on` (release blocked), `2` SentinelAPI could not run.

## Automatic checks on every release
`.github/workflows/release-check.yml` runs on version tags (`v*`), published releases, pull requests and by hand.
It starts the API, runs `sentinel check`, puts the report in the run summary, and fails the job (blocking the
release) when a problem at or above `fail_on` is found. Run it by hand with `faults = F1,F2,F3,F4` to see it block.
