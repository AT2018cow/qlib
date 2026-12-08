"""R07 behavioral tests: idempotent code->name mapping sync."""

import base64
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import name_map_sync
from name_map_sync import NAME_MAP_PATH, sync_code_name_map

REPO = "owner/repo"
BRANCH = "main"
NEW_CSV = "code,name\n600000,浦发银行\n"


class FakeGitHub:
    def __init__(self, existing=None, get_status=404, put_status=200):
        self.existing = existing
        self.get_status = get_status
        self.put_status = put_status
        self.puts = []

    def http_get(self, url):
        assert f"/contents/{NAME_MAP_PATH}" in url
        if self.get_status != 200:
            return self.get_status, None
        return 200, {
            "content": base64.b64encode(self.existing.encode()).decode(),
            "sha": "f" * 40,
        }

    def http_put(self, url, body):
        self.puts.append(body)
        return self.put_status


def test_changed_content_triggers_single_update():
    github = FakeGitHub(existing="code,name\n", get_status=200)
    status = sync_code_name_map(NEW_CSV, http_get=github.http_get, http_put=github.http_put, repo=REPO, branch=BRANCH)
    assert status == "updated"
    assert len(github.puts) == 1
    body = github.puts[0]
    assert base64.b64decode(body["content"]).decode() == NEW_CSV
    assert body["branch"] == BRANCH
    assert body["sha"] == "f" * 40


def test_identical_content_is_not_pushed():
    github = FakeGitHub(existing=NEW_CSV, get_status=200)
    status = sync_code_name_map(NEW_CSV, http_get=github.http_get, http_put=github.http_put, repo=REPO, branch=BRANCH)
    assert status == "unchanged"
    assert github.puts == []


def test_missing_file_is_created_without_sha():
    github = FakeGitHub(get_status=404)
    status = sync_code_name_map(NEW_CSV, http_get=github.http_get, http_put=github.http_put, repo=REPO, branch=BRANCH)
    assert status == "updated"
    assert "sha" not in github.puts[0]


def test_http_failures_raise_for_caller_downgrade():
    github = FakeGitHub(get_status=500)
    with pytest.raises(RuntimeError, match="HTTP 500"):
        sync_code_name_map(NEW_CSV, http_get=github.http_get, http_put=github.http_put, repo=REPO, branch=BRANCH)
    github = FakeGitHub(existing="old\n", get_status=200, put_status=409)
    with pytest.raises(RuntimeError, match="HTTP 409"):
        sync_code_name_map(NEW_CSV, http_get=github.http_get, http_put=github.http_put, repo=REPO, branch=BRANCH)


def test_hung_name_map_worker_is_killed_and_reaped(tmp_path, monkeypatch):
    pid_file = tmp_path / "worker.pid"
    (tmp_path / "akshare.py").write_text(
        "import os, time\n"
        "from pathlib import Path\n"
        "def stock_info_a_code_name():\n"
        "    Path(os.environ['NAME_MAP_TEST_PID']).write_text(str(os.getpid()))\n"
        "    time.sleep(30)\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("NAME_MAP_TEST_PID", str(pid_file))
    monkeypatch.setattr(name_map_sync, "NAME_MAP_FETCH_TIMEOUT_SECONDS", 2)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        name_map_sync.fetch_code_name_map()
    assert caught.value.timeout == 2
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_name_map_worker_retries_one_transient_failure(monkeypatch):
    attempts, delays = [], []

    def stock_info_a_code_name():
        attempts.append(True)
        if len(attempts) == 1:
            raise ConnectionResetError("upstream reset")
        return SimpleNamespace(to_csv=lambda **kwargs: NEW_CSV)

    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(stock_info_a_code_name=stock_info_a_code_name))
    monkeypatch.setattr(name_map_sync.time, "sleep", delays.append)
    assert name_map_sync._fetch_name_csv() == NEW_CSV
    assert len(attempts) == 2
    assert delays == [10]


def test_valid_worker_csv_updates_volume_once(tmp_path, monkeypatch):
    import modal_qlib_cn_a10g as production

    (tmp_path / "akshare.py").write_text(
        "from types import SimpleNamespace\n"
        "def stock_info_a_code_name():\n"
        "    print('optional upstream progress')\n"
        f"    return SimpleNamespace(to_csv=lambda **kwargs: {NEW_CSV!r})\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setattr(production, "VOL_ROOT", tmp_path)
    commits = []
    monkeypatch.setattr(production, "vol", SimpleNamespace(commit=lambda: commits.append(True)))

    production._update_code_name_map(None)
    production._update_code_name_map(None)

    assert (tmp_path / "public_name_map.csv").read_text(encoding="utf-8") == NEW_CSV
    assert commits == [True]


@pytest.mark.parametrize("bad_csv", ["code,name\n", "code,label\n600000,浦发银行\n", "code,name\nABC,浦发银行\n"])
def test_invalid_name_map_keeps_last_good_volume_copy(tmp_path, monkeypatch, capsys, bad_csv):
    import modal_qlib_cn_a10g as production

    cache = tmp_path / "public_name_map.csv"
    cache.write_text(NEW_CSV, encoding="utf-8")
    monkeypatch.setattr(production, "VOL_ROOT", tmp_path)
    monkeypatch.setattr(production, "vol", SimpleNamespace(commit=lambda: pytest.fail("invalid data was committed")))
    monkeypatch.setattr(
        name_map_sync.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout=bad_csv.encode()),
    )

    production._update_code_name_map(None)

    assert cache.read_text(encoding="utf-8") == NEW_CSV
    assert "沿用已有名称表" in capsys.readouterr().out


def test_name_map_runs_on_all_daily_cron_paths():
    src = (Path(__file__).resolve().parents[2] / "quant/code/production/modal_qlib_cn_a10g.py").read_text()
    cron = src[src.index("def daily_cron(") : src.index("# ===================== 第六步")]
    # Same-day rerun fast paths AND the normal publish path refresh the map,
    # so an already-complete day can no longer skip the name update (R07).
    assert cron.count("_update_code_name_map(headers)") >= 3
    committed = cron.index("committed = journal.load(signal_date)")
    early_gate = cron.index("early = _early_gate(cal, signal_date)")
    assert committed < cron.index("_update_code_name_map(headers)", committed) < early_gate
