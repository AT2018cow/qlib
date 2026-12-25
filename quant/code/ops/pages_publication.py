"""Build, upload and verify the static dashboard with Cloudflare Pages."""

import hashlib
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import publication_volume as store


PROJECT = "qliba158"
PUBLIC_URL = f"https://{PROJECT}.pages.dev"
PREVIEW_BRANCH = "modal-preview"
MARKETS = {"csi300": "_csi300", "csi500": "_csi500", "csi1000": ""}
RELEASE_FILE = "deployment-receipt.json"
UPLOAD_TIMEOUT_SECONDS = 600
VERIFY_DELAYS = (5, 10, 20, 40, 60)
# Two API reads, one manifest and three waves of eight parallel file reads.
_READ_TIMEOUT = 8
_VERIFY_RESERVE = 6 * _READ_TIMEOUT + 12


class PendingManifestError(ValueError):
    """The public manifest was absent or still advertised an earlier usage date."""


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _check_dates(session_date, usage_date):
    if any(date.fromisoformat(day).isoformat() != day for day in (session_date, usage_date)):
        raise ValueError("Pages dates must be ISO trading dates")
    if session_date >= usage_date:
        raise ValueError("Pages signal usage date must be after the valuation date")


def _public_paths(usage_date):
    for market, suffix in MARKETS.items():
        yield f"signals/{market}_forward_performance.json"
        for kind, extension in (
            ("top20_lgb158", "csv"),
            ("mvp_metadata", "json"),
            ("chart", "json"),
            ("paper_portfolio", "json"),
        ):
            yield f"signals/{usage_date}_{kind}{suffix}.{extension}"


def _index_path(suffix):
    return f"signals/available_dates_v2{suffix}.json"


def _signal_hash(files, usage_date):
    signal_files = {
        "quant/data/" + path: files[path]
        for path in _public_paths(usage_date)
        if path.startswith(f"signals/{usage_date}_")
    }
    return _sha256(json.dumps(signal_files, sort_keys=True, separators=(",", ":")).encode())


def build_release(
    site, *, session_date, usage_date, provider_digest="", signal_files_sha256="", commit="", snapshot_sha256=""
):
    """Bind three markets and both index versions to one frozen build."""
    _check_dates(session_date, usage_date)
    if not (re.fullmatch(r"[0-9a-f]{40}", commit) or re.fullmatch(r"[0-9a-f]{64}", snapshot_sha256)):
        raise ValueError("Pages release requires an immutable input identity")
    site = Path(site)
    digests = set()
    for market, suffix in MARKETS.items():
        index = json.loads((site / _index_path(suffix)).read_bytes())
        nav = json.loads((site / f"signals/{market}_forward_performance.json").read_bytes())
        metadata = json.loads((site / f"signals/{usage_date}_mvp_metadata{suffix}.json").read_bytes())
        publication = metadata["publication"]
        if index.get("version") != 2 or (index.get("dates") or [None])[0] != usage_date:
            raise ValueError(f"{market}: Pages signal index is not on {usage_date}")
        if (
            nav.get("market") != market
            or nav.get("schema_version") != 3
            or nav.get("status") != "active"
            or nav.get("latest_date") != session_date
        ):
            raise ValueError(f"{market}: Pages simulated account is not on {session_date}")
        digest = nav.get("provider_archive_sha256", "")
        if (
            metadata.get("market") != market
            or publication.get("status") != "PASS"
            or publication.get("publication_mode") != "CANONICAL_T1"
            or publication.get("lag_sessions") != 0
            or publication.get("signal_data_date") != session_date
            or publication.get("usage_date") != usage_date
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or metadata["provider"].get("calendar_end") != session_date
            or metadata["provider"].get("archive_sha256") != digest
            or (provider_digest and provider_digest != digest)
        ):
            raise ValueError(f"{market}: Pages signal and account do not match the expected production provider")
        digests.add(digest)
    if len(digests) != 1:
        raise ValueError("Pages markets have different provider archives")
    payloads = {path: (site / path).read_bytes() for path in _public_paths(usage_date)}
    if not all(payloads.values()):
        raise ValueError("Pages release contains an empty market artifact")
    files = {path: _sha256(data) for path, data in payloads.items()}
    if signal_files_sha256 and _signal_hash(files, usage_date) != signal_files_sha256:
        raise ValueError("Pages signal files differ from the production journal")
    release = {
        "schema_version": 2 if snapshot_sha256 else 1,
        "session_date": session_date,
        "usage_date": usage_date,
        "provider_digest": digests.pop(),
        "files": files,
    }
    if snapshot_sha256:
        inventory = {str(p.relative_to(site)): _sha256(p.read_bytes()) for p in site.rglob("*") if p.is_file()}
        release["build_sha256"] = _sha256(json.dumps(inventory, sort_keys=True).encode())
        release["snapshot_sha256"] = snapshot_sha256
        indexes = [
            path
            for suffix in MARKETS.values()
            for path in (f"signals/available_dates{suffix}.json", _index_path(suffix))
        ]
        release["indexes"] = {path: inventory[path] for path in indexes}
    else:
        release["commit"] = commit
    return release


def _read(url, headers=None):
    request = Request(
        url, headers={"Cache-Control": "no-cache", "User-Agent": "Qlib-Pages-Publisher/1.0", **(headers or {})}
    )
    with urlopen(request, timeout=_READ_TIMEOUT) as response:
        if url.endswith("/" + RELEASE_FILE):
            print(
                f"[pages] manifest HTTP={response.status} type={response.headers.get_content_type()} "
                f"cache={response.headers.get('CF-Cache-Status', '-')} age={response.headers.get('Age', '-')}",
                flush=True,
            )
        return response.read()


def _verify_public(release, base):
    """Require the exact market files and the usage date advertised by the indexes."""
    expected = {**release["files"], **release.get("indexes", {})}
    urls = list(dict.fromkeys([*expected, *(_index_path(suffix) for suffix in MARKETS.values())]))
    with ThreadPoolExecutor(max_workers=8) as pool:
        for path, payload in zip(urls, pool.map(lambda path: _read(f"{base}/{path}"), urls)):
            if path in expected:
                if _sha256(payload) != expected[path]:
                    raise ValueError(f"public file differs from Pages release: {path}")
            else:
                index = json.loads(payload)
                if index.get("version") != 2 or (index.get("dates") or [None])[0] != release["usage_date"]:
                    raise ValueError(f"public date index does not advertise {release['usage_date']}: {path}")


def verify_publish_receipt(
    receipt, session_date, usage_date, provider_digest, signal_files_sha256="", snapshot_sha256=""
):
    """Validate a stored production receipt without credentials or write access."""
    release = (receipt or {}).get("release", {})
    files = release.get("files", {})
    if (
        (receipt or {}).get("status") != "PUBLISHED"
        or (receipt or {}).get("url") != PUBLIC_URL
        or not (receipt or {}).get("deployment_id")
        or release.get("schema_version") != (2 if snapshot_sha256 else 1)
        or (not snapshot_sha256 and not re.fullmatch(r"[0-9a-f]{40}", release.get("commit", "")))
        or (
            snapshot_sha256
            and (
                release.get("snapshot_sha256") != snapshot_sha256
                or not re.fullmatch(r"[0-9a-f]{64}", release.get("build_sha256", ""))
                or set(release.get("indexes", {}))
                != {
                    f"signals/available_dates{version}{suffix}.json"
                    for version in ("", "_v2")
                    for suffix in MARKETS.values()
                }
                or not all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in release["indexes"].values())
            )
        )
        or release.get("session_date") != session_date
        or release.get("usage_date") != usage_date
        or release.get("provider_digest") != provider_digest
        or set(files) != set(_public_paths(usage_date))
        or not all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in files.values())
        or (signal_files_sha256 and _signal_hash(files, usage_date) != signal_files_sha256)
    ):
        raise ValueError("Pages release receipt does not match this production session")
    _verify_public(release, PUBLIC_URL)


def _canonical(account_id, token):
    payload = json.loads(
        _read(
            f"https://api.cloudflare.com/client/v4/accounts/{account_id}/pages/projects/{PROJECT}",
            {"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
    )
    if not payload.get("success") or payload["result"].get("production_branch") != "main":
        raise ValueError("Cloudflare Pages production branch is not main")
    return payload["result"].get("canonical_deployment") or {}


def _read_release(base):
    try:
        payload = _read(f"{base}/{RELEASE_FILE}")
    except HTTPError as exc:
        if exc.code != 404:
            raise
        print("[pages] manifest HTTP=404", flush=True)
        return None
    # Existing Pages projects serve index.html for unmatched routes without a 404 page.
    if payload.lstrip().lower().startswith(b"<!doctype html>"):
        print("[pages] manifest returned HTML", flush=True)
        return None
    manifest = json.loads(payload)
    if not isinstance(manifest, dict):
        raise ValueError("invalid public release manifest")
    return manifest


def _verify_manifest(expected, actual):
    if actual == expected:
        return
    day = (actual or {}).get("usage_date")
    digest = (actual or {}).get("build_sha256")
    try:
        valid_day = isinstance(day, str) and date.fromisoformat(day).isoformat() == day
    except ValueError:
        valid_day = False
    short = digest[:12] if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) else "-"
    detail = (
        f"public release manifest does not match the uploaded build: expected_date={expected['usage_date']} "
        f"actual_date={day if valid_day else '-'} expected_build={expected.get('build_sha256', '-')[:12]} "
        f"actual_build={short}"
    )
    if actual is None or (valid_day and short != "-" and day < expected["usage_date"]):
        raise PendingManifestError(detail)
    raise ValueError(detail)


def _build_message(release):
    return f"qlib static build {release['build_sha256']}"


def _verify_canonical(current, release):
    """Bind the production alias to Wrangler's build even when Access protects deployment URLs."""
    metadata = (current.get("deployment_trigger") or {}).get("metadata") or {}
    stage = current.get("latest_stage") or {}
    if (
        not current.get("id")
        or not re.fullmatch(rf"https://[0-9a-f]+\.{PROJECT}\.pages\.dev", current.get("url") or "")
        or current.get("environment") != "production"
        or metadata.get("branch") != "main"
        or metadata.get("commit_message") != _build_message(release)
        or stage.get("name") != "deploy"
        or stage.get("status") != "success"
    ):
        raise ValueError("Cloudflare canonical deployment metadata differs from the verified production build")


def upload_site(site, release, *, preview, env, account, token, deadline=None):
    """Direct Upload with a pinned public readback and no data-date regression."""
    if deadline is None:
        deadline = time.monotonic() + UPLOAD_TIMEOUT_SECONDS
    branch = PREVIEW_BRANCH if preview else "main"
    base = f"https://{PREVIEW_BRANCH}.{PROJECT}.pages.dev" if preview else PUBLIC_URL
    _canonical(account, token)  # guard against preview branch becoming production
    deployed = _read_release(base)
    if not preview:
        if deployed and deployed.get("usage_date", "") > release["usage_date"]:
            raise ValueError("refusing to replace a newer public Pages release")
        for suffix in MARKETS.values():
            index = json.loads(_read(f"{base}/{_index_path(suffix)}"))
            if (index.get("dates") or ["0000-00-00"])[0] > release["usage_date"]:
                raise ValueError("refusing to replace a newer public Pages release")
    if deployed != release:
        subprocess.run(
            [
                "wrangler",
                "pages",
                "deploy",
                str(site),
                f"--project-name={PROJECT}",
                f"--branch={branch}",
                "--commit-message",
                _build_message(release),
                "--skip-caching",
            ],
            cwd=site.parent,
            env={
                **env,
                "CLOUDFLARE_ACCOUNT_ID": account,
                "CLOUDFLARE_API_TOKEN": token,
                "WRANGLER_SEND_METRICS": "false",
            },
            check=True,
            timeout=120,
        )
    for attempt in range(1, len(VERIFY_DELAYS) + 2):
        try:
            stage = "deployment"
            current = {} if preview else _canonical(account, token)
            if not preview:
                _verify_canonical(current, release)
            stage = "manifest"
            _verify_manifest(release, _read_release(base))
            stage = "files"
            _verify_public(release, base)
            if not preview:
                stage = "deployment_recheck"
                confirmed = _canonical(account, token)
                _verify_canonical(confirmed, release)
                if confirmed["id"] != current["id"]:
                    raise ValueError("Cloudflare production deployment changed during public verification")
            return {
                "status": "PREVIEWED" if preview else "PUBLISHED",
                "url": base,
                "deployment_id": current.get("id"),
                "release": release,
            }
        except (OSError, ValueError) as exc:
            delay = VERIFY_DELAYS[attempt - 1] if attempt <= len(VERIFY_DELAYS) else None
            remaining = deadline - time.monotonic()
            reason = type(exc).__name__
            if isinstance(exc, HTTPError):
                reason = f"HTTP={exc.code}"
            elif stage == "manifest" and str(exc).startswith("public release manifest does not match"):
                reason = str(exc)
            if delay is None:
                action = "attempts_exhausted"
            elif remaining < delay + _VERIFY_RESERVE:
                action = "insufficient_time"
            else:
                action = f"retry_in={delay}s"
            print(
                f"[pages] verify={attempt}/{len(VERIFY_DELAYS)+1} stage={stage} reason={reason} "
                f"remaining={remaining:.1f}s {action}",
                flush=True,
            )
            if delay is None or remaining < delay + _VERIFY_RESERVE:
                raise
            time.sleep(delay)


def publish_pages(
    session_date: str,
    usage_date: str,
    provider_digest: str = "",
    preview: bool = False,
    signal_files_sha256: str = "",
    snapshot_sha256: str = "",
    *,
    root=store.ROOT,
    checkout="/root/pages_checkout",
):
    """Build baked code with the read-only Volume snapshot; never fetch data or code from GitHub."""
    deadline = time.monotonic() + UPLOAD_TIMEOUT_SECONDS
    _check_dates(session_date, usage_date)
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    token = os.environ["CLOUDFLARE_API_TOKEN"]
    if not re.fullmatch(r"[0-9a-f]{32}", account) or not token:
        raise ValueError("Cloudflare Pages credentials are invalid")
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "SSL_CERT_FILE") if key in os.environ}
    with TemporaryDirectory(prefix="pages-publish-") as temp:
        signals = Path(temp) / "signals"
        snapshot = store.materialize(root, signals, session_date, usage_date, expected_digest=snapshot_sha256)
        if (provider_digest and provider_digest != snapshot["provider_digest"]) or (
            not preview and not snapshot_sha256
        ):
            raise ValueError("Pages upload needs the approved Volume snapshot identity")
        site = Path(temp) / "site"
        subprocess.run(
            ["bash", "quant/website/build_site.sh", str(site), str(signals)],
            cwd=checkout,
            env=env,
            check=True,
            timeout=120,
        )
        release = build_release(
            site,
            session_date=session_date,
            usage_date=usage_date,
            provider_digest=snapshot["provider_digest"],
            signal_files_sha256=signal_files_sha256,
            snapshot_sha256=snapshot["digest"],
        )
        (site / RELEASE_FILE).write_text(json.dumps(release, sort_keys=True) + "\n", encoding="utf-8")
        return upload_site(site, release, preview=preview, env=env, account=account, token=token, deadline=deadline)
