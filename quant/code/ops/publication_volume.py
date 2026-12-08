"""Versioned public inputs for Pages. Never mount or serialize private account state here."""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path

MARKETS = {"csi300": "_csi300", "csi500": "_csi500", "csi1000": ""}
KINDS = ("top20_lgb158.csv", "mvp_metadata.json", "chart.json", "paper_portfolio.json")
NAME_MAP = "code_name_map.csv"
ROOT = Path("/publication")
VOLUME_NAME = "qlib-prod-publication"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("publication requires an ISO date")
    return value


def _hex(value, size=64):
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{size}}}", value):
        raise ValueError("invalid publication identity")
    return value


def signal_names(day):
    _day(day)
    return tuple(
        f"{day}_{stem}{suffix}.{ext}"
        for suffix in MARKETS.values()
        for stem, ext in (item.split(".") for item in KINDS)
    )


def _classify(name):
    if name == NAME_MAP or any(name == f"{market}_website_performance.json" for market in MARKETS):
        return None
    if isinstance(name, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}_.+", name) and name in signal_names(name[:10]):
        return name[:10]
    raise ValueError(f"unexpected public filename: {name!r}")


def _market_files(files, session, provider):
    for market in MARKETS:
        nav = json.loads(files[f"{market}_website_performance.json"])
        if (
            nav.get("latest_date") != session
            or nav.get("market") != market
            or nav.get("schema_version") != 3
            or nav.get("status") != "active"
            or nav.get("provider_archive_sha256") != provider
        ):
            raise ValueError(f"{market} NAV differs from the expected session/provider")


def _validate(payload):
    meta, files = payload["identity"], payload["files"]
    session, usage = _day(meta["session_date"]), _day(meta["usage_date"])
    if session >= usage or meta["version"] != 1 or meta["kind"] not in ("baseline", "daily"):
        raise ValueError("invalid public snapshot envelope")
    baseline = meta["kind"] == "baseline"
    _hex(meta["source"], 40 if baseline else 64)
    _hex(meta["provider_digest"])
    by_day = {}
    for name, data in files.items():
        day = _classify(name)
        if not isinstance(data, str) or not data.strip():
            raise ValueError(f"missing public content: {name}")
        if day is not None:
            by_day.setdefault(day, set()).add(name)
    if (
        usage not in by_day
        or any(
            day > usage or (not baseline and day != usage) or names != set(signal_names(day))
            for day, names in by_day.items()
        )
        or not all(f"{market}_website_performance.json" in files for market in MARKETS)
    ):
        raise ValueError("public snapshot must bind whole dates and NAV for all three markets")
    _market_files(files, session, meta["provider_digest"])


def _write(path, identity, files):
    payload = {"identity": identity, "files": files}
    _validate(payload)
    digest = sha256(_json(payload))
    data = _json({"digest": digest, **payload}) + b"\n"
    path = Path(path)
    if path.is_file():
        if path.read_bytes() != data:
            raise ValueError(f"immutable public snapshot conflict for {path.name}")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    return {**identity, "digest": digest}


def _read(path, *, kind, day=None):
    envelope = json.loads(path.read_bytes())
    digest = _hex(envelope.pop("digest"))
    if sha256(_json(envelope)) != digest:
        raise ValueError(f"public snapshot digest mismatch: {path.name}")
    _validate(envelope)
    identity = envelope["identity"]
    if identity["kind"] != kind or (day is not None and identity["usage_date"] != day):
        raise ValueError(f"public snapshot storage identity mismatch: {path.name}")
    return {**identity, "digest": digest}, envelope["files"]


def seed(root, files, commit, session, usage):
    """Import only previously public bytes from one pinned Git commit."""
    nav = json.loads(files.get("csi1000_website_performance.json", "{}"))
    for field in files:
        _classify(field)
    if not nav:
        raise ValueError("baseline needs NAV for all three markets")
    return _write(
        Path(root) / "baseline.json",
        dict(
            version=1,
            kind="baseline",
            source=commit,
            session_date=session,
            usage_date=usage,
            provider_digest=nav["provider_archive_sha256"],
        ),
        files,
    )


def baseline_identity(root):
    return _read(Path(root) / "baseline.json", kind="baseline")[0]


def check_next(root, session, usage):
    """Locate the sealed preceding trading session before advancing paper state."""
    root = Path(root)
    base = baseline_identity(root)
    if _day(usage) <= base["usage_date"] or not (base["usage_date"] <= _day(session) < usage):
        raise ValueError("requested daily publication overlaps the imported baseline")
    if session == base["usage_date"]:
        return base
    return _read(root / "days" / f"{session}.json", kind="daily", day=session)[0]


def append_day(root, session, usage, provider_digest, release_code, signals, nav, *, name_map=None):
    """Seal all twelve frozen signal files and three validated NAV series at once."""
    previous = check_next(root, session, usage)
    if set(signals) != set(signal_names(usage)) or set(nav) != set(MARKETS):
        raise ValueError("daily public snapshot needs complete signal and NAV files for all three markets")
    files = {**signals, **{f"{market}_website_performance.json": nav[market] for market in MARKETS}}
    if name_map:
        files[NAME_MAP] = name_map
    return _write(
        Path(root) / "days" / f"{usage}.json",
        dict(
            version=1,
            kind="daily",
            source=release_code,
            session_date=session,
            usage_date=usage,
            provider_digest=provider_digest,
            previous=previous["digest"],
        ),
        files,
    )


def read_snapshot(root, session, usage, *, expected_digest=""):
    root = Path(root)
    _day(session)
    _day(usage)
    base, files = _read(root / "baseline.json", kind="baseline")
    if usage == base["usage_date"]:
        receipt = base
    elif usage > base["usage_date"]:
        receipt, files = _read(root / "days" / f"{usage}.json", kind="daily", day=usage)
    else:
        raise ValueError("requested publication predates the sealed baseline")
    if receipt["session_date"] != session or (expected_digest and receipt["digest"] != expected_digest):
        raise ValueError("public snapshot differs from the expected identity")
    return receipt, files


def materialize(root, output, session, usage, *, expected_digest=""):
    """Rebuild active Pages inputs from verified snapshots only, never from Git."""
    root, output = Path(root), Path(output)
    selected, selected_files = read_snapshot(root, session, usage, expected_digest=expected_digest)
    base, files = _read(root / "baseline.json", kind="baseline")
    latest = date.fromisoformat(usage)
    year = latest.year - 1
    cutoff = date(year, latest.month, min(latest.day, calendar.monthrange(year, latest.month)[1])).isoformat()
    days = {}
    cursor, content = selected, selected_files
    while cursor["kind"] == "daily":
        days[cursor["usage_date"]] = content
        if cursor["usage_date"] < cutoff:
            break  # keep the comparison session, not the entire archive
        predecessor = cursor["session_date"]
        if predecessor == base["usage_date"]:
            prior, content = base, files
        else:
            prior, content = _read(root / "days" / f"{predecessor}.json", kind="daily", day=predecessor)
        if cursor.get("previous") != prior["digest"]:
            raise ValueError(f"public snapshot predecessor digest mismatch: {cursor['usage_date']}")
        cursor = prior
    available = sorted({key for name in files if (key := _classify(name))} | days.keys())
    recent = {day for day in available if day >= cutoff}
    previous = max((day for day in available if day < cutoff), default=None)
    if previous:
        recent.add(previous)
    public = {name: data for name, data in files.items() if _classify(name) in recent or name == NAME_MAP}
    for day in sorted(recent & days.keys()):
        day_files = days[day]
        public.update({name: data for name, data in day_files.items() if _classify(name) or name == NAME_MAP})
    for market in MARKETS:
        name = f"{market}_website_performance.json"
        public[name] = selected_files[name]

    output.mkdir(parents=True, exist_ok=False)
    for name, data in public.items():
        (output / name).write_bytes(data.encode())
    return selected
