"""Immutable cutover baseline and daily public snapshots."""

import json

import pytest

import publication_volume as store


def _signal_files(day):
    return {name: f"fixture {name}\n" for name in store.signal_names(day)}


def _nav(day, digest):
    return {
        market: json.dumps(
            {
                "market": market,
                "schema_version": 3,
                "status": "active",
                "latest_date": day,
                "provider_archive_sha256": digest,
            },
        )
        + "\n"
        for market in store.MARKETS
    }


def _history(root):
    files = _signal_files("2026-12-08")
    files.update(_signal_files("2026-12-07"))
    for market, data in _nav("2026-12-07", "a" * 64).items():
        files[f"{market}_website_performance.json"] = data
    files["code_name_map.csv"] = "code,name\n600000,测试\n"
    return store.seed(root, files, "b" * 40, "2026-12-07", "2026-12-08")


def test_append_retries_are_idempotent_and_never_overwrite(tmp_path):
    _history(tmp_path)
    files = _signal_files("2026-12-09")
    nav = _nav("2026-12-08", "c" * 64)
    args = ("2026-12-08", "2026-12-09", "c" * 64, "d" * 64)
    first = store.append_day(tmp_path, *args, files, nav)
    assert first == store.append_day(tmp_path, *args, files, nav)
    tampered = {key: "changed" for key in files}
    with pytest.raises(ValueError, match="immutable"):
        store.append_day(tmp_path, *args, tampered, nav)
    with pytest.raises(ValueError, match="expected session"):
        store.append_day(tmp_path, "2026-12-09", "2026-12-10", "c" * 64, "d" * 64, _signal_files("2026-12-10"), nav)


def test_materialize_keeps_history_and_never_uses_future_or_corrupt_content(tmp_path):
    archive = tmp_path / "archive"
    seed = _history(archive)
    day = store.append_day(
        archive,
        "2026-12-08",
        "2026-12-09",
        "c" * 64,
        "d" * 64,
        _signal_files("2026-12-09"),
        _nav("2026-12-08", "c" * 64),
    )
    for receipt, session, usage in ((seed, "2026-12-07", "2026-12-08"), (day, "2026-12-08", "2026-12-09")):
        output = tmp_path / usage
        assert store.materialize(archive, output, session, usage) == receipt
        assert all((output / name).is_file() for name in store.signal_names("2026-12-07"))
        assert (output / "csi500_website_performance.json").read_text() == _nav(session, receipt["provider_digest"])[
            "csi500"
        ]
    assert not (tmp_path / "2026-12-08" / store.signal_names("2026-12-09")[0]).exists()
    path = archive / "days" / "2026-12-09.json"
    path.write_text(path.read_text().replace("fixture", "corrupt", 1))
    with pytest.raises(ValueError, match="digest"):
        store.materialize(archive, tmp_path / "corrupt", "2026-12-08", "2026-12-09")


def test_seed_rejects_non_public_paths_and_incomplete_three_market_day(tmp_path):
    with pytest.raises(ValueError, match="public filename"):
        store.seed(tmp_path, {"../paper_state.json": "private"}, "b" * 40, "2026-12-07", "2026-12-08")
    with pytest.raises(ValueError, match="three markets"):
        store.seed(tmp_path, {}, "b" * 40, "2026-12-07", "2026-12-08")


def test_missing_intermediate_archive_is_not_silently_skipped(tmp_path):
    _history(tmp_path)
    for session, usage in (("2026-12-08", "2026-12-09"), ("2026-12-09", "2026-12-10")):
        store.append_day(tmp_path, session, usage, "c" * 64, "d" * 64, _signal_files(usage), _nav(session, "c" * 64))
    (tmp_path / "days" / "2026-12-09.json").unlink()
    with pytest.raises(FileNotFoundError, match="2026-12-09"):
        store.materialize(tmp_path, tmp_path / "site", "2026-12-09", "2026-12-10")
