"""Cloudflare publication checks exercised without pushing a deployment."""

import json
from pathlib import Path

import pytest

import pages_publication as pages


SESSION = "2026-12-07"
USAGE = "2026-12-08"
DIGEST = "d" * 64
COMMIT = "e" * 40


def make_site(root):
    (root / "signals").mkdir(parents=True)
    for path in pages._public_paths(USAGE):
        (root / path).write_text("fixture data\n")
    for market, suffix in pages.MARKETS.items():
        entries = {
            f"available_dates{suffix}.json": {"version": 1, "dates": [USAGE]},
            f"available_dates_v2{suffix}.json": {"version": 2, "dates": [USAGE]},
            f"{market}_forward_performance.json": {
                "market": market,
                "schema_version": 3,
                "status": "active",
                "latest_date": SESSION,
                "provider_archive_sha256": DIGEST,
            },
            f"{USAGE}_mvp_metadata{suffix}.json": {
                "market": market,
                "publication": {
                    "status": "PASS",
                    "publication_mode": "CANONICAL_T1",
                    "lag_sessions": 0,
                    "signal_data_date": SESSION,
                    "usage_date": USAGE,
                },
                "provider": {"calendar_end": SESSION, "archive_sha256": DIGEST},
            },
        }
        for filename, payload in entries.items():
            (root / "signals" / filename).write_text(json.dumps(payload))


def test_build_release_rejects_one_stale_market_and_mismatched_provider(tmp_path):
    make_site(tmp_path)
    kwargs = {"commit": COMMIT, "session_date": SESSION, "usage_date": USAGE}
    release = pages.build_release(tmp_path, **kwargs)
    assert len(release["files"]) == 15
    with pytest.raises(ValueError, match="expected production provider"):
        pages.build_release(tmp_path, provider_digest="f" * 64, **kwargs)
    with pytest.raises(ValueError, match="differ from the production journal"):
        pages.build_release(tmp_path, signal_files_sha256="f" * 64, **kwargs)
    path = tmp_path / "signals/csi500_forward_performance.json"
    nav = json.loads(path.read_text())
    path.write_text(json.dumps({**nav, "latest_date": "2026-12-04"}))
    with pytest.raises(ValueError, match="csi500: Pages simulated account"):
        pages.build_release(tmp_path, **kwargs)


def test_public_check_detects_tampered_strategy_data_and_allows_ui_only_release(tmp_path, monkeypatch):
    make_site(tmp_path)
    release = pages.build_release(tmp_path, commit=COMMIT, session_date=SESSION, usage_date=USAGE)
    receipt = {"status": "PUBLISHED", "url": pages.PUBLIC_URL, "deployment_id": "deployment", "release": release}
    monkeypatch.setattr(pages, "_read", lambda url: (tmp_path / url.removeprefix(f"{pages.PUBLIC_URL}/")).read_bytes())
    (tmp_path / pages.RELEASE_FILE).write_text(json.dumps({**release, "commit": "3" * 40}))
    pages.verify_publish_receipt(receipt, SESSION, USAGE, DIGEST)
    (tmp_path / f"signals/{USAGE}_top20_lgb158_csi500.csv").write_text("tampered\n")
    with pytest.raises(ValueError, match="public file differs"):
        pages.verify_publish_receipt(receipt, SESSION, USAGE, DIGEST)


def test_preview_branch_cannot_be_configured_as_production(monkeypatch):
    wrong_project = {"success": True, "result": {"production_branch": pages.PREVIEW_BRANCH}}
    monkeypatch.setattr(pages, "_read", lambda *args: json.dumps(wrong_project).encode())
    with pytest.raises(ValueError, match="production branch is not main"):
        pages._canonical("a" * 32, "mock-token")


def canonical_deployment():
    return {
        "id": "deployment",
        "url": f"https://aabbccdd.{pages.PROJECT}.pages.dev",
        "environment": "production",
        "deployment_trigger": {"metadata": {"branch": "main", "commit_message": f"qlib static build {DIGEST}"}},
        "latest_stage": {"name": "deploy", "status": "success"},
    }


@pytest.mark.parametrize(
    "defect", ["id", "url", "environment", "branch", "commit_message", "status", "name", "changed", "file"]
)
def test_public_match_alone_cannot_confirm_production(tmp_path, monkeypatch, defect):
    current = canonical_deployment()
    if defect in ("branch", "commit_message"):
        current["deployment_trigger"]["metadata"][defect] = "other"
    elif defect in ("status", "name"):
        current["latest_stage"][defect] = "other"
    elif defect in current:
        current[defect] = ""
    release = {"usage_date": USAGE, "build_sha256": DIGEST, "files": {"signals/bad.csv": DIGEST}}
    calls = iter(range(20))

    def canonical(*args):
        if defect == "changed":
            return {**current, "id": str(next(calls))}
        return current

    monkeypatch.setattr(pages, "_canonical", canonical)
    monkeypatch.setattr(pages, "_read_release", lambda base: release)
    monkeypatch.setattr(pages, "_read", lambda url: b'{"dates": []}')
    monkeypatch.setattr(pages.time, "sleep", lambda delay: None)
    monkeypatch.setattr(pages.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected re-upload"))
    if defect == "changed":
        monkeypatch.setattr(pages, "_verify_public", lambda *args: None)
    message = {"changed": "changed during", "file": "public file"}.get(defect, "metadata differs")
    with pytest.raises(ValueError, match=message):
        pages.upload_site(tmp_path, release, preview=False, env={}, account="", token="")


@pytest.mark.parametrize("stale,budget", [(0, 600), (5, 600), (6, 600), (6, 62)])
def test_manifest_retry_window(tmp_path, monkeypatch, capsys, stale, budget):
    release = {"usage_date": USAGE, "build_sha256": DIGEST}
    old = {"usage_date": SESSION, "build_sha256": "a" * 64, "private": "never-log-this"}
    reads = iter([release] + [old] * stale + [release])
    sleeps = []
    verified = []
    monkeypatch.setattr(pages, "_canonical", lambda *args: canonical_deployment())
    monkeypatch.setattr(pages, "_read_release", lambda base: next(reads))
    monkeypatch.setattr(pages, "_read", lambda url: b'{"dates": []}')
    monkeypatch.setattr(pages, "_verify_public", lambda r, base: verified.append(r))
    monkeypatch.setattr(pages.time, "sleep", sleeps.append)
    monkeypatch.setattr(pages.time, "monotonic", lambda: sum(sleeps))

    def upload():
        return pages.upload_site(tmp_path, release, preview=False, env={}, account="", token="", deadline=budget)

    if stale == 6:
        with pytest.raises(pages.PendingManifestError):
            upload()
        assert not verified
    else:
        assert upload()["status"] == "PUBLISHED"
        assert verified == [release]
    assert sleeps == ([5, 10, 20, 40, 60][:stale] if budget == 600 else [])
    log = capsys.readouterr().out
    if stale:
        assert f"expected_date={USAGE} actual_date={SESSION}" in log and "never-log-this" not in log
    if budget == 62:
        assert "insufficient_time" in log


@pytest.mark.parametrize("day", [USAGE, "2026-12-09", "invalid"])
def test_conflicting_manifest_is_not_pending(day):
    with pytest.raises(ValueError) as error:
        pages._verify_manifest({"usage_date": USAGE, "build_sha256": DIGEST}, {"usage_date": day})
    assert not isinstance(error.value, pages.PendingManifestError)


@pytest.mark.parametrize("preview", [False, True])
def test_pages_first_upload_and_lost_response_recovery(tmp_path, monkeypatch, preview):
    payloads = {}
    uploads = []
    preview_base = f"https://{pages.PREVIEW_BRANCH}.{pages.PROJECT}.pages.dev"
    base = preview_base if preview else pages.PUBLIC_URL
    canonical = canonical_deployment()
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a" * 32)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "mock-token")
    monkeypatch.setattr(pages, "_canonical", lambda *args: canonical)
    website = tmp_path / "fixture"
    make_site(website)
    inputs = {name: (website / "signals" / name).read_text() for name in pages.store.signal_names(USAGE)}
    for market in pages.MARKETS:
        inputs[f"{market}_website_performance.json"] = (
            website / "signals" / f"{market}_forward_performance.json"
        ).read_text()
    archive = tmp_path / "archive"
    frozen = pages.store.seed(archive, inputs, COMMIT, SESSION, USAGE)

    def read(url):
        assert url.startswith(base + "/"), "deployment-specific URLs require Cloudflare Access"
        path = url.removeprefix(base + "/")
        if path == pages.RELEASE_FILE and path not in payloads:
            return b"<!DOCTYPE html>"  # existing SPA fallback at the same commit
        if path.startswith("signals/available_dates_") and path not in payloads:
            return json.dumps({"dates": ["2026-12-07"]}).encode()
        return payloads[path]

    def command(args, *, env, **kwargs):
        if args[0] != "wrangler":
            assert "CLOUDFLARE_API_TOKEN" not in env
        assert args[0] != "git", "publishing must work while GitHub is unavailable"
        if args[0] == "bash":
            assert (Path(args[-1]) / "csi500_website_performance.json").read_text() == inputs[
                "csi500_website_performance.json"
            ]
            make_site(Path(args[-2]))
        if args[0] == "wrangler":
            assert env["CLOUDFLARE_API_TOKEN"] == "mock-token"
            assert f"--branch={pages.PREVIEW_BRANCH if preview else 'main'}" in args
            site = Path(args[3])
            payloads.update({str(p.relative_to(site)): p.read_bytes() for p in site.rglob("*") if p.is_file()})
            canonical["deployment_trigger"]["metadata"]["commit_message"] = args[args.index("--commit-message") + 1]
            uploads.append(args)

    monkeypatch.setattr(pages, "_read", read)
    monkeypatch.setattr(pages.subprocess, "run", command)
    for _ in range(2):
        result = pages.publish_pages(
            SESSION, USAGE, DIGEST, preview=preview, root=archive, snapshot_sha256=frozen["digest"]
        )
        assert result["status"] == ("PREVIEWED" if preview else "PUBLISHED")
        assert result["release"]["snapshot_sha256"] == frozen["digest"]
    assert len(uploads) == 1
    if not preview:
        pages.verify_publish_receipt(result, SESSION, USAGE, DIGEST, snapshot_sha256=frozen["digest"])
        with pytest.raises(ValueError, match="approved Volume snapshot"):
            pages.publish_pages(SESSION, USAGE, DIGEST, root=archive)
