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
from typing import NamedTuple
from urllib.parse import urlsplit

NAME_MAP_PATH = "quant/data/signals/code_name_map.csv"
DEFAULT_MESSAGE = "chore(signal): update code->name mapping (cron)"
NAME_MAP_FETCH_TIMEOUT_SECONDS = 75
_RETRY_DELAY_SECONDS = 10
# A stand-alone rebuild needs a broad A-share universe, not a single quote page.
_MIN_REBUILD_CODES = 5000


def failure_summary(exc: Exception) -> str:
    """Keep transport diagnostics single-line, without URLs or request parameters."""
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"timeout={exc.timeout:g}s"
    if isinstance(exc, subprocess.CalledProcessError):
        return f"worker_exit={exc.returncode}"
    url = getattr(getattr(exc, "request", None), "url", None)
    host = urlsplit(url).hostname if url else None
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return type(exc).__name__ + (f" host={host}" if host else "") + (f" HTTP={status}" if status else "")


def _fetch_name_csv() -> str:
    import akshare as ak

    try:
        frame = ak.stock_info_a_code_name()
    except Exception as exc:  # noqa: BLE001 - one retry for upstream failures
        print(
            f"[names] primary attempt=1/2 {failure_summary(exc)} retry_in={_RETRY_DELAY_SECONDS}s",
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
    return name_csv, len(_parse_names(name_csv))


def _parse_names(name_csv: str) -> dict[str, str]:
    rows = csv.DictReader(io.StringIO(name_csv), strict=True)
    if rows.fieldnames != ["code", "name"]:
        raise ValueError("invalid stock name map columns")
    codes = {}
    for row in rows:
        code = row.get("code") or ""
        if None in row or not re.fullmatch(r"[0-9]{6}", code) or not (row.get("name") or "").strip() or code in codes:
            raise ValueError("invalid or duplicate stock name map row")
        codes[code] = row["name"].strip()
    if not codes:
        raise ValueError("empty stock name map")
    return codes


class CachedNames(NamedTuple):
    text: str | None
    names: dict[str, str]
    status: str


def read_cached_names(path: Path) -> CachedNames:
    """Omit unusable optional display data so Pages can retain its previous name map."""
    try:
        data = path.read_text(encoding="utf-8-sig")
        return CachedNames(data, _parse_names(data), "沿用已有名称表")
    except FileNotFoundError:
        return CachedNames(None, {}, "无可用名称缓存")
    except (ValueError, csv.Error) as exc:
        print(f"[names] cache rejected: {failure_summary(exc)}", flush=True)
        return CachedNames(None, {}, "缓存不可用")
    except OSError as exc:
        print(f"[names] cache unreadable: {failure_summary(exc)}", flush=True)
        return CachedNames(None, {}, "缓存状态未知")


def _tencent_names(snapshot) -> dict[str, str]:
    """Validate the entire response before any of its names can be used."""
    frame, code_col, name_col = snapshot
    fresh = {}
    for raw, name in frame[[code_col, name_col]].itertuples(index=False, name=None):
        match = re.fullmatch(r"(?:SH|SZ|BJ)?([0-9]{6})", str(raw).strip().upper())
        if not match or match[1] in fresh or not isinstance(name, str):
            raise ValueError("invalid or duplicate Tencent code/name")
        name = name.strip()
        if (
            not name
            or len(name) > 40
            or name.lower() in {"nan", "none", "null", "-", "--"}
            or re.search(r"""[<>&"'\x00-\x1f]""", name)
        ):
            raise ValueError("invalid Tencent name")
        fresh[match[1]] = name
    if not fresh:
        raise ValueError("empty Tencent names")
    return fresh


def refresh_names(cache_path: Path, snapshots) -> tuple[str, int]:
    """Try the bounded primary, then take each code's latest validated quote name."""
    try:
        return fetch_code_name_map()
    except Exception as exc:
        if not snapshots:
            raise
        fresh = {}
        # Snapshots are appended in fetch order. Invalid frames contribute no rows.
        for snapshot in snapshots:
            try:
                fresh.update(_tencent_names(snapshot))
            except (ValueError, TypeError, KeyError) as invalid:
                print(f"[names] Tencent rejected: {invalid}", flush=True)
        if not fresh:
            raise
        cached = read_cached_names(cache_path)
        if not cached.names and (
            len(fresh) < _MIN_REBUILD_CODES
            or not any(code.startswith("6") for code in fresh)
            or not any(code.startswith(("0", "3")) for code in fresh)
            or not any(code.startswith(("4", "8", "92")) for code in fresh)
        ):
            print(f"[names] insufficient Tencent coverage for rebuild: codes={len(fresh)}", flush=True)
            raise
        names = {**cached.names, **fresh}
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(("code", "name"))
        writer.writerows(sorted(names.items()))
        print(
            f"[names] primary={failure_summary(exc)} reused=tencent refreshed={len(fresh)} cached={len(names)-len(fresh)}",
            flush=True,
        )
        return output.getvalue(), len(names)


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
    try:
        with redirect_stdout(sys.stderr):
            name_csv = _fetch_name_csv()
    except Exception as exc:
        print(f"[names] primary failed: {failure_summary(exc)}", file=sys.stderr, flush=True)
        sys.exit(1)
    sys.stdout.buffer.write(name_csv.encode("utf-8"))
