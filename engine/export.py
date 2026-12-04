"""Turn a confirmed finding into a stand-alone pytest file a developer can keep.

The test replays the recorded requests and asserts the rule that failed, so it fails while the bug
exists and passes once it is fixed.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit


def pytest_for(finding: dict, step_ids: list[str], plan_steps: list[dict], run_steps: list[dict],
               endpoints: list[dict], base_url: str, reset_path: str | None) -> str:
    plan_by_id = {s["id"]: s for s in plan_steps}
    sent_by_id = {s["step"]: s for s in run_steps}
    ep_by_id = {e["operation_id"]: e for e in endpoints}
    kind = finding["check"]["kind"]
    name = re.sub(r"\W+", "_", finding["category"]).strip("_")
    lines = [
        f'"""Regression test exported by SentinelAPI.',
        "",
        f"Bug: {finding['title']} ({finding['severity']}).",
        "Fails while the bug exists; passes once it is fixed. Run with: pytest this_file.py",
        '"""',
        "import httpx",
        "import jsonschema" if kind == "schema" else "",
        "",
        f"BASE_URL = {base_url!r}",
        "",
        "",
        f"def test_{name}_{finding['failed_step']}():",
        "    client = httpx.Client(base_url=BASE_URL, timeout=10)",
        "    tokens, saved = {}, {}",
    ]
    if reset_path:
        lines.append(f"    client.post({reset_path!r}).raise_for_status()  # start from a clean demo state")
    for sid in step_ids:
        step, sent = plan_by_id[sid], sent_by_id[sid]
        req = sent["request"]
        path = urlsplit(req["url"]).path
        headers = "headers={'Authorization': 'Bearer ' + tokens[%r]}, " % step["actor"] if "Authorization" in req["headers"] else ""
        params = f"params={req['query']!r}, " if req["query"] else ""
        body = f"json={req['body']!r}, " if req["body"] is not None else ""
        lines += ["", f"    # {sid}: {step['actor']} calls {req['method']} {path}",
                  f"    r = client.request({req['method']!r}, {path!r}, {headers}{params}{body})".replace(", )", ")")]
        if step["operation_id"] == "login":
            lines.append(f"    tokens[{step['actor']!r}] = r.json()['token']")
        for var, field in (step.get("record") or {}).items():
            lines.append(f"    saved[{var!r}] = r.json()[{field!r}]")
    ep = ep_by_id[finding["operation_id"]]
    lines.append("")
    if kind == "access_denied":
        lines.append("    assert r.status_code in (401, 403, 404), f'another user could read this data (status {r.status_code})'")
    elif kind == "status":
        want = min(c for c in ep["responses"] if 200 <= c < 300)
        lines.append(f"    assert r.status_code == {want}, f'expected {want} as documented, got {{r.status_code}}'")
    elif kind == "schema":
        code = next(c for c in ep["responses"] if 200 <= c < 300)
        lines.append(f"    jsonschema.validate(r.json(), {ep['responses'][code]!r})")
    elif kind == "latency":
        lines.append("    assert r.elapsed.total_seconds() < 0.3, 'response took 300 ms or longer'")
    elif kind == "value_delta":
        c = next(x for x in plan_by_id[finding["failed_step"]]["expect"] if x["kind"] == "value_delta")
        lines.append(f"    assert r.json()[{c['field']!r}] == saved[{c['var']!r}] + ({c['delta']}), "
                     f"'{c['field']} did not change by {c['delta']}'")
    return "\n".join(line for i, line in enumerate(lines) if line or lines[i - 1]) + "\n"
