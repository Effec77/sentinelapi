"""Read a code repository (GitHub URL or .zip) and find the API routes written in it.

Nothing from the repository is executed or written to disk: files are read from the zip in memory.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path, PurePosixPath

import httpx

MAX_ZIP_BYTES = 30 * 1024 * 1024
MAX_FILE_BYTES = 512 * 1024
MAX_FILES = 3000
SKIP_DIRS = {"node_modules", ".venv", "venv", ".git", "dist", "build", "__pycache__", ".next"}
CODE_EXT = {".py", ".js", ".ts", ".mjs", ".cjs", ".json"}

# FastAPI / Flask 2 style: @app.get("/path") or @router.post('/path')
PY_VERB = re.compile(r"@(\w+)\.(get|post|put|patch|delete)\(\s*[\"']([^\"']+)[\"']")
# Flask style: @app.route("/path", methods=["GET", "POST"])
PY_ROUTE = re.compile(r"@(\w+)\.route\(\s*[\"']([^\"']+)[\"'](?:[^)]*methods\s*=\s*\[([^\]]*)\])?")
# Express style: app.get('/path', ...) or router.post("/path", ...)
JS_VERB = re.compile(r"\b(app|router|server)\.(get|post|put|patch|delete)\(\s*[\"'`]([^\"'`]+)[\"'`]")
PY_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(\w+)")


class RepoError(Exception):
    """A repository could not be fetched or read. The message says what to do next."""


def normalize(path: str) -> str:
    """Make '/orders/{orderId}', '/orders/:id' and '/orders/<int:id>' compare equal."""
    path = re.sub(r"\{[^}]+\}|:\w+|<[^>]+>", "{}", path)
    return path.rstrip("/") or "/"


def parse_github_url(url: str) -> tuple[str, str, str | None]:
    m = re.fullmatch(r"https?://(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/tree/([\w./-]+))?/?", url.strip())
    if not m:
        raise RepoError(f"'{url}' is not a GitHub repository link. Use the form https://github.com/owner/repo")
    return m.group(1), m.group(2), m.group(3)


async def download_github(url: str) -> bytes:
    owner, repo, branch = parse_github_url(url)
    ref = f"refs/heads/{branch}" if branch else "HEAD"
    zip_url = f"https://codeload.github.com/{owner}/{repo}/zip/{ref}"
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
            async with c.stream("GET", zip_url) as r:
                if r.status_code == 404:
                    raise RepoError(f"GitHub repo {owner}/{repo} was not found. Check the link, and note private repos are not supported.")
                r.raise_for_status()
                data = bytearray()
                async for chunk in r.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_ZIP_BYTES:
                        raise RepoError(f"Repo {owner}/{repo} is larger than 30 MB. Upload a .zip of just the API folder instead.")
                return bytes(data)
    except httpx.HTTPError as e:
        raise RepoError(f"Could not download {owner}/{repo} from GitHub ({e.__class__.__name__}). Check your internet connection.") from e


def read_zip(data: bytes) -> list[tuple[str, str]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise RepoError("The uploaded file is not a valid .zip archive.") from e
    files = []
    for info in zf.infolist():
        p = PurePosixPath(info.filename)
        if info.is_dir() or p.suffix not in CODE_EXT or info.file_size > MAX_FILE_BYTES:
            continue
        if SKIP_DIRS & set(p.parts):
            continue
        # GitHub zips wrap everything in one top folder (repo-branch/); drop it so paths read naturally.
        name = str(PurePosixPath(*p.parts[1:])) if len(p.parts) > 1 else str(p)
        files.append((name, zf.read(info).decode("utf-8", errors="replace")))
        if len(files) >= MAX_FILES:
            break
    return files


def read_folder(root: str) -> list[tuple[str, str]]:
    base = Path(root)
    if not base.is_dir():
        raise RepoError(f"'{root}' is not a folder. Give a folder, a .zip file or a GitHub link.")
    files = []
    for p in base.rglob("*"):
        rel = p.relative_to(base)
        if p.is_file() and p.suffix in CODE_EXT and not (SKIP_DIRS & set(rel.parts)) and p.stat().st_size <= MAX_FILE_BYTES:
            files.append((rel.as_posix(), p.read_text("utf-8", errors="replace")))
            if len(files) >= MAX_FILES:
                break
    return files


def scan(files: list[tuple[str, str]]) -> dict:
    routes, frameworks, spec = [], set(), None
    for name, text in files:
        if name.endswith(".json"):
            if spec is None and '"openapi"' in text[:2000]:
                try:
                    doc = json.loads(text)
                    if str(doc.get("openapi", "")).startswith("3."):
                        spec = {"file": name, "doc": doc}
                except ValueError:
                    pass  # a .json file that is not valid JSON is simply not a spec
            continue
        if re.search(r"^\s*(from|import)\s+fastapi", text, re.M):
            frameworks.add("FastAPI")
        if re.search(r"^\s*(from|import)\s+flask", text, re.M):
            frameworks.add("Flask")
        if re.search(r"require\(['\"]express['\"]\)|from ['\"]express['\"]", text):
            frameworks.add("Express")
        lines = text.splitlines()
        for i, line in enumerate(lines):
            found = []
            if m := PY_VERB.search(line):
                found.append((m.group(2).upper(), m.group(3)))
            elif m := PY_ROUTE.search(line):
                methods = re.findall(r"\w+", m.group(3) or "GET")
                found += [(x.upper(), m.group(2)) for x in methods]
            elif m := JS_VERB.search(line):
                found.append((m.group(2).upper(), m.group(3)))
            for method, path in found:
                handler = next((d.group(1) for d in map(PY_DEF.match, lines[i + 1:i + 6]) if d), None)
                routes.append({"method": method, "path": path, "file": name, "line": i + 1, "handler": handler})
    return {"files_scanned": len(files), "frameworks": sorted(frameworks), "routes": routes,
            "spec_file": spec["file"] if spec else None, "spec": spec["doc"] if spec else None}


def compare(routes: list[dict], endpoints: list[dict]) -> dict:
    """Code routes vs the live API description: what matches, what is hidden, what is missing."""
    live = {(e["method"], normalize(e["path"])): e for e in endpoints}
    code = {(r["method"], normalize(r["path"])): r for r in routes}
    return {
        "matched": [{**code[k], "operation_id": live[k]["operation_id"]} for k in code if k in live],
        "undocumented": [code[k] for k in code if k not in live],
        "not_in_code": [{"method": live[k]["method"], "path": live[k]["path"], "operation_id": live[k]["operation_id"]}
                        for k in live if k not in code],
    }
