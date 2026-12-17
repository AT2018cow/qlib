"""Regression coverage for the static Pages ranking index."""

import csv
import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

from website.build_index import build_index

ROOT = Path(__file__).resolve().parents[2]


def write_signal(folder, day, codes):
    with (folder / (day + "_top20_lgb158.csv")).open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["rank", "instrument", "score"])
        for rank, code in enumerate(codes, 1):
            writer.writerow([rank, code, 0.1])


def test_index_only_includes_published_csi1000_dates_and_required_names(tmp_path):
    with (tmp_path / "code_name_map.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["code", "name"])
        writer.writerows([["600001", "测试甲"], ["000002", "测试乙"], ["688001", "无关名称"]])
    write_signal(tmp_path, "2026-10-08", ["SH600001"])
    write_signal(tmp_path, "2026-09-30", ["SZ000002"])
    write_signal(tmp_path, "2026-09-24", ["SH600001"])
    (tmp_path / "2026-10-07_chinext_top20.csv").write_text("old pool\n")
    (tmp_path / "2026-10-06_chart.json").write_text("{}")
    (tmp_path / "2026-99-99_top20_lgb158.csv").write_text("invalid date\n")
    index = build_index(tmp_path)
    assert index == {
        "version": 2,
        "dates": ["2026-10-08", "2026-09-30", "2026-09-24"],
        "comparison_date": None,
        "backfill_dates": [],
        "names": {"000002": "测试乙", "600001": "测试甲"},
    }
    output = tmp_path / "out" / "available_dates_v2.json"
    legacy_output = output.with_name("available_dates.json")
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "quant" / "website" / "build_index.py"),
            "--signals",
            str(tmp_path),
            "--output",
            str(output),
            "--legacy-output",
            str(legacy_output),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(output.read_text()) == index
    assert json.loads(legacy_output.read_text()) == {"version": 1, "dates": index["dates"], "names": index["names"]}


def test_name_coverage_includes_off_ranking_holdings_and_pending_orders(tmp_path, capsys):
    day = "2026-12-18"
    write_signal(tmp_path, day, ["SH600000", "SZ000001"])
    (tmp_path / "code_name_map.csv").write_text("code,name\n600000,榜单\n000001,<bad>\n000002,持仓\n000003,待买\n")
    paper = {
        "usage_date": day,
        "market": "csi1000",
        "positions": {"SZ000002": {}, "SZ000004": {}},
        "pending_orders": {"buy": ["SZ000003"], "sell": ["SZ000004"]},
    }
    path = tmp_path / f"{day}_paper_portfolio.json"
    path.write_text(json.dumps(paper))
    for version in (1, 2):
        assert build_index(tmp_path, version=version)["names"] == {"600000": "榜单", "000002": "持仓", "000003": "待买"}
    log = capsys.readouterr().out
    assert log.count("[names]") == 1
    assert "ranking=1/2 paper=2/3 missing=2 codes=000001,000004" in log
    path.write_text(json.dumps({**paper, "market": "csi500"}))
    assert build_index(tmp_path)["names"] == {"600000": "榜单"}
    assert "paper=unavailable" in capsys.readouterr().out


def test_index_keeps_one_calendar_year_and_its_previous_comparison(tmp_path):
    day = date(2024, 2, 29)
    for _ in range(370):
        write_signal(tmp_path, day.isoformat(), ["SH600001"])
        day -= timedelta(days=1)
    (tmp_path / "2023-02-28_mvp_metadata.json").write_text('{"data_mode":"BACKFILL_RESEARCH"}')
    (tmp_path / "2023-02-27_mvp_metadata.json").write_text('{"data_mode":"BACKFILL_RESEARCH"}')
    index = build_index(tmp_path)
    assert len(index["dates"]) == 367
    assert index["dates"][0] == "2024-02-29"
    assert index["dates"][-1] == "2023-02-28"
    assert index["comparison_date"] == "2023-02-27"
    assert index["backfill_dates"] == ["2023-02-28"]
    assert index["names"] == {}


def test_legacy_index_keeps_only_24_visible_dates_and_one_comparison(tmp_path):
    day = date(2026, 1, 1)
    for i in range(26):
        write_signal(tmp_path, day.isoformat(), ["SH600001" if i < 24 else "SH600025"])
        day -= timedelta(days=30)
    (tmp_path / "code_name_map.csv").write_text("code,name\n600001,旧版可见\n600025,只用于对比\n", encoding="utf-8")
    legacy = build_index(tmp_path, version=1)
    current = build_index(tmp_path)
    assert legacy["version"] == 1
    assert len(legacy["dates"]) == 25
    assert legacy["dates"][-1] == (date(2026, 1, 1) - timedelta(days=24 * 30)).isoformat()
    assert legacy["names"] == {"600001": "旧版可见"}
    assert len(current["dates"]) == 13


def test_index_sanitizes_hostile_name_values(tmp_path):
    """R04: names from the external CSV must never publish markup/control chars."""
    with (tmp_path / "code_name_map.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["code", "name"])
        writer.writerows(
            [
                ["600001", "测试甲"],
                ["600002", "<img src=x onerror=alert(1)>"],
                ["600003", 'bad"quote'],
                ["600004", "控\x07制"],
                ["600005", "x" * 41],
                ["bad-code", "非法代码"],
            ]
        )
    write_signal(tmp_path, "2026-10-08", ["SH600001", "SH600002", "SH600003", "SH600004", "SH600005"])
    index = build_index(tmp_path)
    assert index["names"] == {"600001": "测试甲"}


def test_index_fails_closed_without_signals(tmp_path):
    output = tmp_path / "available_dates.json"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "quant" / "website" / "build_index.py"),
            "--signals",
            str(tmp_path),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert not output.exists()


def test_index_supports_csi500_and_csi300_pools(tmp_path):
    with (tmp_path / "code_name_map.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["code", "name"])
        writer.writerows([["688578", "艾力斯"], ["688521", "芯原股份"]])
    with (tmp_path / "2026-10-15_top20_lgb158_csi500.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["rank", "instrument", "score"])
        writer.writerow([1, "SH688578", 0.36])
    with (tmp_path / "2026-10-15_top20_lgb158_csi300.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["rank", "instrument", "score"])
        writer.writerow([1, "SH688521", 0.56])
    (tmp_path / "2026-10-15_mvp_metadata_csi500.json").write_text('{"data_mode":"BACKFILL_RESEARCH"}')
    (tmp_path / "2026-10-15_mvp_metadata_csi300.json").write_text('{"data_mode":"LIVE_PAPER"}')
    assert build_index(tmp_path, market="csi500") == {
        "version": 2,
        "dates": ["2026-10-15"],
        "comparison_date": None,
        "backfill_dates": ["2026-10-15"],
        "names": {"688578": "艾力斯"},
    }
    assert build_index(tmp_path, market="csi300") == {
        "version": 2,
        "dates": ["2026-10-15"],
        "comparison_date": None,
        "backfill_dates": [],
        "names": {"688521": "芯原股份"},
    }
