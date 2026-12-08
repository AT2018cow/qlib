"""Bounded stock-name lookup and idempotent legacy GitHub sync (R07)."""

from __future__ import annotations

import base64
import csv
import io
import re
import subprocess
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

NAME_MAP_PATH = "quant/data/signals/code_name_map.csv"
DEFAULT_MESSAGE = "chore(signal): update code->name mapping (cron)"
NAME_MAP_FETCH_TIMEOUT_SECONDS = 75
_RETRY_DELAY_SECONDS = 10


def _fetch_name_csv() -> str:
    import akshare as ak

    try:
        frame = ak.stock_info_a_code_name()
    except Exception as exc:  # noqa: BLE001 - one retry for upstream failures
        print(
            f"[cron] 名称映射拉取失败（第 1 次，{type(exc).__name__}），{_RETRY_DELAY_SECONDS} 秒后重试",
            file=sys.stderr,
            flush=True,
        )
        time.sleep(_RETRY_DELAY_SECONDS)
        frame = ak.stock_info_a_code_name()
    return frame.to_csv(index=False)


def fetch_code_name_map() -> tuple[str, int]:
    """Validate stock names and codes before the caller can replace its cache."""
    # Both attempts and their backoff run in one child. On timeout run() kills
    # and reaps it even when an upstream HTTP request never returns.
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve())],
        stdout=subprocess.PIPE,
        check=True,
        timeout=NAME_MAP_FETCH_TIMEOUT_SECONDS,
    )
    name_csv = result.stdout.decode("utf-8")
    rows = csv.DictReader(io.StringIO(name_csv), strict=True)
    if rows.fieldnames != ["code", "name"]:
        raise ValueError("invalid stock name map columns")
    codes = set()
    for row in rows:
        code = row.get("code") or ""
        if None in row or not re.fullmatch(r"[0-9]{6}", code) or not (row.get("name") or "").strip() or code in codes:
            raise ValueError("invalid or duplicate stock name map row")
        codes.add(code)
    if not codes:
        raise ValueError("empty stock name map")
    return name_csv, len(codes)


def sync_code_name_map(
    name_csv: str,
    *,
    http_get,
    http_put,
    repo: str,
    branch: str,
    path: str = NAME_MAP_PATH,
    message: str = DEFAULT_MESSAGE,
) -> str:
    """Publish ``name_csv`` as the repo's name map.  Returns "updated" or "unchanged".

    ``http_get(url) -> (status_code, json_or_None)``
    ``http_put(url, json_body) -> status_code``
    """
    api = f"https://api.github.com/repos/{repo}/contents/{path}"
    status, payload = http_get(api)
    if status == 200:
        if not isinstance(payload, dict) or "content" not in payload:
            raise RuntimeError("name-map check returned malformed payload")
        old_csv = base64.b64decode(payload["content"]).decode()
        old_sha = payload.get("sha")
    elif status == 404:
        old_csv, old_sha = None, None
    else:
        raise RuntimeError(f"Cannot check name map: HTTP {status}")
    if old_csv == name_csv:
        return "unchanged"
    body = {
        "message": message,
        "content": base64.b64encode(name_csv.encode()).decode(),
        "branch": branch,
    }
    if old_sha:
        body["sha"] = old_sha
    push_status = http_put(api, body)
    if push_status not in (200, 201):
        raise RuntimeError(f"name-map push failed: HTTP {push_status}")
    return "updated"


if __name__ == "__main__":
    # Keep library progress output separate from the CSV returned to the parent.
    with redirect_stdout(sys.stderr):
        name_csv = _fetch_name_csv()
    sys.stdout.buffer.write(name_csv.encode("utf-8"))
