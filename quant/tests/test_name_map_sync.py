"""R07 behavioral tests: idempotent code->name mapping sync."""

import base64
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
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


def test_reuse_st_quotes_without_refetch_or_changing_risk(tmp_path, monkeypatch, capsys):
    import modal_qlib_cn_a10g as production

    calls, snapshots = [], []
    quotes = pd.DataFrame({"代码": ["sh600000", "sz000002"], "名称": ["浦发银行", "*ST测试"]})

    def primary():
        raise subprocess.TimeoutExpired("name-map", 75)

    def tencent():
        calls.append(1)
        return quotes

    monkeypatch.setitem(
        sys.modules, "akshare", SimpleNamespace(stock_zh_a_st_em=lambda: pd.DataFrame(), stock_zh_a_spot_tx=tencent)
    )
    risk = production._current_st_risk_snapshot(["SH600000", "SZ000002"], name_snapshots=snapshots)
    assert risk["top20_st"] == ["SZ000002"] and "浦发银行" not in str(risk)
    monkeypatch.setattr(name_map_sync, "fetch_code_name_map", primary)
    monkeypatch.setattr(production, "VOL_ROOT", tmp_path)
    monkeypatch.setattr(production, "vol", SimpleNamespace(commit=lambda: None))
    cache = tmp_path / "public_name_map.csv"
    cache.write_text("code,name\n600000,旧名称\n000001,停牌保留\n")
    production._update_code_name_map(None, name_snapshots=snapshots)
    assert cache.read_text() == "code,name\n000001,停牌保留\n000002,*ST测试\n600000,浦发银行\n"
    assert calls == [1]
    assert "timeout=75s reused=tencent refreshed=2 cached=1" in capsys.readouterr().out


@pytest.mark.parametrize("row", [("sh600000", "重复"), ("bad", "错误"), ("sz000001", None), ("000001", "<bad>")])
def test_reject_invalid_tencent_snapshot_without_partial_write(tmp_path, monkeypatch, row):
    import modal_qlib_cn_a10g as production

    cache = tmp_path / "public_name_map.csv"
    cache.write_text(NEW_CSV)
    monkeypatch.setattr(production, "VOL_ROOT", tmp_path)
    monkeypatch.setattr(production, "vol", SimpleNamespace(commit=lambda: pytest.fail("invalid snapshot")))
    monkeypatch.setattr(name_map_sync.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=b"bad csv"))
    frame = pd.DataFrame([("600000", "替换"), row], columns=["code", "name"])
    production._update_code_name_map(None, name_snapshots=[(frame, "code", "name")])
    assert cache.read_text() == NEW_CSV


def _snapshot(rows):
    return pd.DataFrame(rows, columns=["code", "name"]), "code", "name"


@pytest.fixture
def failed_primary(tmp_path, monkeypatch):
    import modal_qlib_cn_a10g as production

    def timeout():
        raise subprocess.TimeoutExpired("name-map", 75)

    monkeypatch.setattr(name_map_sync, "fetch_code_name_map", timeout)
    monkeypatch.setattr(production, "VOL_ROOT", tmp_path)
    monkeypatch.setattr(production, "vol", SimpleNamespace(commit=lambda: None))
    return production, tmp_path / "public_name_map.csv"


def test_latest_valid_name_per_code_and_bom_cache(failed_primary):
    production, cache = failed_primary
    cache.write_text("code,name\n600000,旧名称\n000001,停牌保留\n", encoding="utf-8-sig")
    snapshots = [
        _snapshot([("sh600000", "本轮更名"), ("sz000002", "较早名称")]),
        _snapshot([("sz000002", "最新名称")]),
        _snapshot([("600000", "不可采用"), ("bad", "整份无效")]),
    ]
    production._update_code_name_map(None, name_snapshots=snapshots)
    assert cache.read_text() == "code,name\n000001,停牌保留\n000002,最新名称\n600000,本轮更名\n"


@pytest.mark.parametrize("bad", [b"code,name\n60000", b"code,name\n600000,\xff", b'code,name\n600000,"unfinished'])
def test_corrupt_cache_rebuilt_from_broad_quotes(failed_primary, capsys, bad):
    production, cache = failed_primary
    cache.write_bytes(bad)
    rows = [(str(600000 + i), "沪市") for i in range(2500)]
    rows += [(f"{i:06}", "深市") for i in range(1, 2501)] + [("bj920001", "北市")]
    production._update_code_name_map(None, name_snapshots=[_snapshot(rows)])
    names = name_map_sync.read_cached_names(cache).names
    assert len(names) == 5001 and names["920001"] == "北市"
    log = capsys.readouterr().out
    assert "cache rejected" in log and "Tencent rejected" not in log


@pytest.mark.parametrize("size", [3, 5000])
def test_rebuild_rejects_small_or_single_market_response(failed_primary, size, capsys):
    production, cache = failed_primary
    cache.write_bytes(b"code,name\n60000")
    rows = [(str(600000 + i), "沪市") for i in range(size)]
    if size == 3:
        rows.extend([("sz000001", "深市"), ("bj920001", "北市")])
    production._update_code_name_map(None, name_snapshots=[_snapshot(rows)])
    assert cache.read_bytes() == b"code,name\n60000"
    assert name_map_sync.read_cached_names(cache).text is None
    assert "insufficient Tencent coverage" in capsys.readouterr().out


@pytest.mark.parametrize("timeout", [True, False])
def test_volume_error_while_reporting_failure_is_nonfatal(failed_primary, monkeypatch, capsys, timeout):
    production, cache = failed_primary

    def unavailable(*args, **kwargs):
        raise OSError("volume unavailable")

    if not timeout:
        monkeypatch.setattr(name_map_sync, "fetch_code_name_map", unavailable)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", unavailable)
        patch.setattr(Path, "read_text", unavailable)
        production._update_code_name_map(None)
        assert name_map_sync.read_cached_names(cache).text is None
    assert "缓存状态未知" in capsys.readouterr().out


def test_name_worker_double_failure_has_bounded_diagnostics(tmp_path, monkeypatch, capfd):
    import modal_qlib_cn_a10g as production

    (tmp_path / "akshare.py").write_text(
        "import time\ntime.sleep = lambda delay: None\n"
        "def stock_info_a_code_name():\n"
        "    exc = ConnectionResetError('verbose response')\n"
        "    exc.request = type('Request', (), {'url': 'https://example.org/path?query=hidden'})\n"
        "    raise exc\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setattr(production, "VOL_ROOT", tmp_path)
    production._update_code_name_map(None)
    out, err = capfd.readouterr()
    assert err.count("ConnectionResetError host=example.org") == 2
    assert "无可用名称缓存" in out
    assert all(word not in out + err for word in ("Traceback", "hidden", "verbose response", "CalledProcessError"))


def test_name_map_runs_on_all_daily_cron_paths():
    src = (Path(__file__).resolve().parents[2] / "quant/code/production/modal_qlib_cn_a10g.py").read_text()
    cron = src[src.index("def daily_cron(") : src.index("# ===================== 第六步")]
    # Same-day rerun fast paths AND the normal publish path refresh the map,
    # so an already-complete day can no longer skip the name update (R07).
    assert cron.count("_update_code_name_map(headers)") == 2
    assert "_update_code_name_map(headers, name_snapshots=name_snapshots)" in cron
    committed = cron.index("committed = journal.load(signal_date)")
    early_gate = cron.index("early = _early_gate(cal, signal_date)")
    assert committed < cron.index("_update_code_name_map(headers)", committed) < early_gate
