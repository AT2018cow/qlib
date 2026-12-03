"""Chromium screenshot and geometry QA of checked-out website assets.

Only generated fixture signals are used. This is NOT an audit of the live
GitHub Pages URL or production paper account.
"""

from __future__ import annotations

import csv
import json
import re
import shutil
import subprocess
import sys
import threading
from datetime import date, timedelta
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "artifacts" / "website-visual-qa"


def business_dates(count: int, latest):
    dates = []
    day = latest
    while len(dates) < count:
        if day.weekday() < 5:
            dates.append(day)
        day -= timedelta(days=1)
    return list(reversed(dates))


def make_fixture(root: Path):
    shutil.copytree(ROOT / "quant" / "website", root, dirs_exist_ok=True)
    signals = root / "signals"
    signals.mkdir(exist_ok=True)
    latest = date(2026, 12, 3)
    days = business_dates(60, latest)
    codes = ["SH688146", "SH605376", "SZ301175"] + ["SH60" + str(i).zfill(4) for i in range(17)]
    stocks = {}
    for i, code in enumerate(codes):
        prices = [round(8 + i * 0.18 + j * (0.024 if i % 2 else -0.014), 3) for j in range(60)]
        if i == 0:
            prices[24:27] = [None, None, None]
        if i == 18:
            prices = [None] * 60  # insufficient valid closes
        if i == 19:
            prices = [None] * 60
            prices[-8], prices[-1] = 15, 16  # two isolated prices, no drawable segment
        stocks[code] = prices
    chart = {"dates": [d.isoformat() for d in days], "stocks": stocks}
    with (signals / "code_name_map.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(["code", "name"])
        for i, code in enumerate(codes):
            writer.writerow([code[2:], ("测试样例股票" if i == 0 else "示例名称") + str(i + 1)])
        writer.writerow(["609998", "仍在持仓样例"])
        writer.writerow(["609999", "计划调出样例"])
    # The older ranking contains two codes absent from the latest one: one is
    # the actual Drop1 sell, the other stays held outside the current Top 10.
    previous_codes = codes[:-2] + ["SH609998", "SH609999"]
    for offset, selected in ((0, days[-1]), (1, days[-2]), (3, days[-4])):
        key = selected.isoformat()
        selected_codes = previous_codes if offset else codes
        for mkt, sfx, pit_cnt in (("csi1000", "", 1000), ("csi500", "_csi500", 500), ("csi300", "_csi300", 300)):
            with (signals / f"{key}_top20_lgb158{sfx}.csv").open("w", newline="") as file:
                writer = csv.writer(file)
                writer.writerow(["rank", "instrument", "score"])
                for i, code in enumerate(selected_codes):
                    writer.writerow([i + 1, code, round(0.15 - i * 0.004, 6)])
            (signals / f"{key}_chart{sfx}.json").write_text(json.dumps(chart))
            paper = {
                "market": mkt,
                "signal_data_date": days[-2 - offset].isoformat(),
                "model_fit_asof": days[-2 - offset].isoformat(),
            }
            if offset == 0:
                lineage = {
                    "profile": "stage_b_winner",
                    "candidate_id": "a" * 64,
                    "model_config_sha256": "b" * 64,
                }
                paper.update(
                    {
                        "paper_lineage": "stage_b_winner_canonical",
                        "production_lineage": lineage,
                        "usage_date": key,
                    }
                )
                paper["positions"] = {code: {"shares": 1} for code in previous_codes if code != "SH688146"}
                paper["pending_orders"] = {
                    "signal_date": days[-2].isoformat(),
                    "execution_date": key,
                    "sell": ["SH609999"],
                    "buy": ["SH688146"],
                }
                metadata = {
                    "contract_version": "csi1000_mvp_daily_v1",
                    "market": mkt,
                    "publication": {
                        "status": "PASS",
                        "signal_data_date": paper["signal_data_date"],
                        "usage_date": key,
                    },
                    "provider": {"calendar_end": paper["signal_data_date"]},
                    "pit_universe": {
                        "status": "PASS",
                        "asof": paper["signal_data_date"],
                        "member_count": pit_cnt,
                    },
                    "label_maturity": {
                        "status": "PASS",
                        "horizon_sessions": 20,
                        "signal_data_date": paper["signal_data_date"],
                    },
                    "production_lineage": lineage,
                    "signal_lineage": {"display_top20_instruments": codes},
                    "risk": {
                        "tradeability_certified": False,
                        "st": {
                            "status": "SOURCE_SNAPSHOT_AVAILABLE",
                            "top20_st": [],
                            "top20_st_count": 0,
                        },
                        "usage_day_suspension": {
                            "status": "NOT_INDEPENDENTLY_VERIFIED_PREOPEN",
                        },
                    },
                }
                (signals / f"{key}_mvp_metadata{sfx}.json").write_text(json.dumps(metadata))
            (signals / f"{key}_paper_portfolio{sfx}.json").write_text(json.dumps(paper))
    unrecognized_account = {
        "start_date": "2026-09-30",
        "status": "awaiting_first_valuation",
        "latest_date": None,
        "cumulative_return": None,
        "points": [],
    }
    for mkt, sfx in (("csi1000", ""), ("csi500", "_csi500"), ("csi300", "_csi300")):
        (signals / f"{mkt}_forward_performance.json").write_text(json.dumps(unrecognized_account))
        subprocess.run(
            [
                sys.executable,
                str(ROOT / "quant" / "website" / "build_index.py"),
                "--signals",
                str(signals),
                "--market",
                mkt,
                "--output",
                str(signals / f"available_dates_v2{sfx}.json"),
                "--legacy-output",
                str(signals / f"available_dates{sfx}.json"),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
    performance_path = signals / "csi300_forward_performance.json"
    return performance_path


def inspect_viewport(browser, base_url, width: int):
    page = browser.new_page(viewport={"width": width, "height": 900}, device_scale_factor=1)
    errors = []
    signals_requests = []
    statuses = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: signals_requests.append(request.url) if "/signals/" in request.url else None)
    page.on(
        "response",
        lambda response: statuses.append((response.url, response.status)) if "/signals/" in response.url else None,
    )
    page.add_init_script(
        """
        const nativeFetch = window.fetch.bind(window);
        const loadOldest = new Promise(resolve => { window.releaseOldestRanking = resolve; });
        const loadForward = new Promise(resolve => { window.releaseForward = resolve; });
        window.fetch = (url, opts) => {
          if (String(url).endsWith('2026-11-30_top20_lgb158_csi300.csv')) {
            return loadOldest.then(() => nativeFetch(url, opts));
          }
          if (String(url).endsWith('csi300_forward_performance.json')) {
            return loadForward.then(() => nativeFetch(url, opts));
          }
          return nativeFetch(url, opts);
        };
        """
    )
    page.goto(base_url + "/index.html", wait_until="domcontentloaded")
    page.locator("#signal-rows tr").first.wait_for(state="attached", timeout=20000)
    assert page.locator("#signal-rows tr").count() == 20
    page.wait_for_function("document.getElementById('stat-lineage')?.textContent === '定型优选策略'")
    expect(page.locator("#forward-return")).to_have_text("待开始")
    page.evaluate("window.releaseForward()")
    expect(page.locator("#forward-return")).to_have_text("数据异常")
    assert len(signals_requests) == 7, signals_requests
    assert all(status == 200 for _, status in statuses), statuses
    assert not any("code_name_map.csv" in url for url in signals_requests)
    initial_requests = len(signals_requests)
    actual = page.evaluate(
        """() => ({
      overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - window.innerWidth,
      table: getComputedStyle(document.querySelector('.table-wrap')).display,
      cards: getComputedStyle(document.querySelector('.mobile-cards')).display,
      background: getComputedStyle(document.body).backgroundColor,
      chartWidth: document.querySelector('.stock-card .sparkline-svg')?.getBoundingClientRect().width,
    })"""
    )
    assert actual["overflow"] <= 1, f"{width}px horizontal overflow: {actual}"
    assert actual["background"] == "rgb(12, 18, 27)", actual
    assert (actual["table"] == "none") == (width <= 860), actual
    assert (actual["cards"] == "grid") == (width <= 860), actual
    assert not errors, errors
    assert page.locator("#stat-lineage").inner_text() == "定型优选策略"
    # These must be actual visible labels, not title-only tooltips on touchscreens.
    ranking = page.locator("#ranking")
    header = ranking.locator(".ranking-head")
    calendar_toggle = header.locator("#calendar-toggle")
    calendar = page.locator("#ranking-calendar")
    performance = page.locator("#performance")
    ranking_box = ranking.bounding_box()
    toggle_box = calendar_toggle.bounding_box()
    header_box = header.bounding_box()
    title_box = header.locator("#ranking-title").bounding_box()
    performance_box = performance.bounding_box()
    assert ranking_box and toggle_box and header_box and title_box and performance_box
    padd = header.evaluate("el => parseFloat(getComputedStyle(el).paddingRight)")
    assert abs(toggle_box["x"] + toggle_box["width"] - header_box["x"] - header_box["width"] + padd) < 1
    if width <= 700:
        assert abs(toggle_box["x"] - title_box["x"]) < 1
        assert toggle_box["y"] >= title_box["y"] + title_box["height"]
    else:
        assert abs(toggle_box["y"] + toggle_box["height"] / 2 - title_box["y"] - title_box["height"] / 2) < 1
    assert toggle_box["y"] + toggle_box["height"] <= header_box["y"] + header_box["height"]
    assert ranking_box["y"] + ranking_box["height"] <= performance_box["y"] + 1
    expect(calendar_toggle).to_contain_text("2026.12.03")
    expect(calendar_toggle).to_contain_text("最新")
    expect(calendar).to_be_hidden()
    # The status is a ranking comparison, never a paper-account holding.
    assert page.locator("#signal-rows tr").first.locator(".tag").inner_text() == "持平"
    assert page.locator("#mobile-cards .stock-card").first.locator(".tag").inner_text() == "持平"
    assert "持有" not in page.locator("#signal-rows").inner_text()
    # Drop1 is not "sell everything that left the Top 10": one planned sell is
    # shown explicitly, and the other ranked-out name is marked as still held.
    rebalance = page.locator("#rebalance")
    rebalance.wait_for(state="visible", timeout=20000)
    assert rebalance.locator("h3").inner_text() == "本期调仓"
    assert page.evaluate("document.getElementById('rebalance').previousElementSibling.id === 'mobile-cards'")
    trade_text = rebalance.text_content()
    assert "计划调出" in trade_text and "SH609999" in trade_text
    assert "计划调入" in trade_text and "SH688146" in trade_text
    assert "持仓中不在本期 Top 10" in trade_text and "SH609998" in trade_text
    assert "未触发 Drop1" in trade_text
    assert page.locator("#rebalance a[href='https://stockpage.10jqka.com.cn/609999/']").count() == 1
    assert "最多调出 1 只" in page.locator("#rebalance-note").inner_text()
    assert page.locator(".trade-column").nth(0).inner_text().startswith("计划调入")
    assert page.locator(".trade-column").nth(1).inner_text().startswith("计划调出")
    trade_colors = page.evaluate("[...document.querySelectorAll('.trade-title')].map(el => getComputedStyle(el).color)")
    assert trade_colors == ["rgb(139, 189, 255)", "rgb(139, 189, 255)"], trade_colors
    if width <= 860:
        stock_rows = page.locator("#mobile-cards .stock-card")
        assert stock_rows.count() == 20
        assert stock_rows.nth(18).locator(".spark-empty").is_visible()
        assert "有效数据不足" in stock_rows.nth(18).locator(".spark").inner_text()
        assert "价格不连续" in stock_rows.nth(19).locator(".spark").inner_text()
        assert stock_rows.first.locator(".sparkline-svg").is_visible()
    else:
        stock_rows = page.locator("#signal-rows tr")
        assert stock_rows.nth(18).locator(".spark-empty").is_visible()
        assert "有效数据不足" in stock_rows.nth(18).locator(".spark").inner_text()
        assert "价格不连续" in stock_rows.nth(19).locator(".spark").inner_text()
        assert stock_rows.first.locator(".sparkline-svg").is_visible()
    OUT.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(OUT / f"dashboard-fixture-invalid-{width}.png"), full_page=True)
    if width == 390:
        page.evaluate(
            """() => {
            const bottom = document.querySelector('#calendar-toggle').getBoundingClientRect().bottom;
            window.scrollTo({top: scrollY + bottom - innerHeight + 60, behavior: 'instant'});
        }"""
        )
        calendar_toggle.click()
        expect(calendar).to_have_attribute("data-above", "")
        anchor = calendar_toggle.bounding_box()
        popup = calendar.bounding_box()
        assert anchor and popup and popup["y"] >= 0
        assert abs(popup["y"] + popup["height"] - anchor["y"] + 8) < 1
        calendar_toggle.press("Escape")
    header.evaluate("el => el.scrollIntoView({block: 'start', behavior: 'instant'})")
    calendar_toggle.press("Enter")
    expect(calendar_toggle).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#calendar-month")).to_have_value("2026-12")
    expect(page.locator('#calendar-days [data-date="2026-12-03"]')).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#calendar-days button")).to_have_count(2)
    expect(page.locator("#calendar-newer")).to_be_disabled()
    panel_box = calendar.bounding_box()
    toggle_box = calendar_toggle.bounding_box()
    assert toggle_box and panel_box and panel_box["x"] >= 0 and panel_box["x"] + panel_box["width"] <= width
    assert abs(panel_box["y"] - toggle_box["y"] - toggle_box["height"] - 8) < 1
    if width <= 700:
        assert abs(panel_box["x"] - toggle_box["x"]) < 1
    else:
        assert abs(panel_box["x"] + panel_box["width"] - toggle_box["x"] - toggle_box["width"]) < 1
    if width in (1440, 390, 320):
        calendar.screenshot(path=str(OUT / f"calendar-{width}.png"))
    page.locator("#calendar-older").press("Escape")
    expect(calendar).to_be_hidden()
    expect(calendar_toggle).to_be_focused()
    calendar_toggle.click()
    page.locator("#calendar-older").click()
    expect(page.locator("#calendar-month")).to_have_value("2026-11")
    expect(page.locator("#calendar-older")).to_be_disabled()
    expect(page.locator("#calendar-latest")).to_be_enabled()
    assert len(signals_requests) == initial_requests
    date_button = page.locator('#calendar-days [data-date="2026-11-30"]')
    scroll_before = page.evaluate("window.scrollY")
    date_button.click()
    expect(calendar).to_be_hidden()
    expect(calendar_toggle).to_be_focused()
    expect(page.locator("#signal-rows tr").first).to_be_hidden()
    expect(page.locator("#mobile-cards .stock-card").first).to_be_hidden()
    expect(rebalance).to_be_hidden()
    expect(page.locator("#artifact-status")).to_contain_text("2026.11.30")
    page.evaluate("window.releaseOldestRanking()")
    page.wait_for_function("document.getElementById('stat-lineage')?.textContent === '历史 / 未核验'")
    expect(page.locator("#stat-date")).to_have_text("2026.11.30")
    assert page.locator("#signal-rows tr").first.locator(".tag").inner_text() == "无对照"
    assert page.locator("#rebalance").is_hidden(), "the oldest visible date has no comparison date"
    assert abs(page.evaluate("window.scrollY") - scroll_before) <= 1, "date switch moved the viewport"
    after_history = len(signals_requests)
    assert after_history == initial_requests + 4, signals_requests
    metadata_404s = [
        url for url, status in statuses if re.search(r"_mvp_metadata(_csi500|_csi300)?\.json$", url) and status == 404
    ]
    assert len(metadata_404s) == 1, statuses
    if width in (390, 320):
        page.screenshot(path=str(OUT / f"dashboard-fixture-historical-{width}.png"), full_page=True)
    calendar_toggle.click()
    expect(page.locator("#calendar-month")).to_have_value("2026-11")
    expect(date_button).to_have_attribute("aria-pressed", "true")
    page.locator("#calendar-latest").click()
    page.wait_for_function("document.getElementById('stat-lineage')?.textContent === '定型优选策略'")
    assert len(signals_requests) == after_history, "previously loaded context should be cached"
    page.close()
    return {
        **actual,
        "first_load_data_requests": initial_requests,
        "after_history_data_requests": after_history,
        "data_404s": len(metadata_404s),
    }


def main():
    with TemporaryDirectory() as temp:
        root = Path(temp) / "site"
        performance_path = make_fixture(root)
        handler = partial(SimpleHTTPRequestHandler, directory=str(root))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = "http://127.0.0.1:" + str(server.server_port)
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                for width in (1440, 1024, 768, 390, 320):
                    actual = inspect_viewport(browser, url, width)
                    print(f"PASS {width}px: {actual}")
                # A slow chart must not hold the first real Top20 off screen.
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.add_init_script(
                    """
                    const nativeFetch = window.fetch.bind(window);
                    window.fetch = (url, opts) => /_chart(_csi500|_csi300)?\\.json/.test(String(url))
                      ? new Promise(resolve => setTimeout(() => resolve(nativeFetch(url, opts)), 1200))
                      : nativeFetch(url, opts);
                """
                )
                page.goto(url + "/index.html", wait_until="domcontentloaded")
                page.locator("#signal-rows tr").first.wait_for(state="attached")
                assert page.locator("#stat-lineage").inner_text() == "核验中"
                assert "走势加载中" in page.locator(".stock-card").first.locator(".spark").inner_text()
                page.wait_for_function("document.getElementById('stat-lineage')?.textContent === '定型优选策略'")
                assert page.locator(".stock-card").first.locator(".sparkline-svg").is_visible()
                page.close()
                print("PASS delayed chart: Top20 visible before lineage/chart response")

                # A separate synthetic active-series example covers chart layout.
                pool_index = json.loads((root / "signals" / "available_dates_v2_csi300.json").read_text())
                latest_date, previous_date = pool_index["dates"][:2]
                start_date = "2026-10-08"
                profile = "59b93929_top10_drop1_10d"
                trading_dates = [start_date, previous_date, latest_date]
                navs = [1.0, 1.02, 0.988]
                points = []
                for day, nav, previous_nav in zip(trading_dates, navs, [1.0, *navs[:-1]]):
                    points.append(
                        {
                            "date": day,
                            "data_mode": "CAUSAL_SIMULATION",
                            "nav": nav,
                            "daily_return": nav / previous_nav - 1,
                            "cumulative_return": nav - 1,
                            "portfolio_value_close": nav * 1000000,
                            "cost": 0,
                            "cash": 0,
                        }
                    )
                active = {
                    "schema_version": 3,
                    "market": "csi300",
                    "data_mode": "CAUSAL_SIMULATION",
                    "execution_st_policy": "ST_HISTORY_UNVERIFIED_REFERENCE_ONLY",
                    "account_identity": {
                        "market": "csi300",
                        "profile": profile,
                        "paper_lineage": profile + "_website_oct08_v2",
                        "initial_cash": 1000000,
                        "topk": 10,
                        "nd": 1,
                        "horizon": 10,
                    },
                    "initial_cash": 1000000,
                    "initial_nav": 1,
                    "start_date": start_date,
                    "inception_date": start_date,
                    "status": "active",
                    "latest_date": latest_date,
                    "cumulative_return": -0.012,
                    "total_fees": 0,
                    "source_manifest_sha256": "a" * 64,
                    "provider_archive_sha256": "b" * 64,
                    "trading_dates": trading_dates,
                    "points": points,
                    "fit_receipts": [
                        {
                            "profile": profile,
                            "fit_asof": "2026-09-30",
                            "signal_end": previous_date,
                            "model_sha256": "c" * 64,
                            "data_prefix_sha256": "d" * 64,
                            "training_contract": {
                                "horizon": 10,
                                "asof": "2026-09-30",
                                "train_end": "2026-07-31",
                                "valid_end": "2026-08-31",
                            },
                        },
                    ],
                }
                performance_path.write_text(json.dumps(active))
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.goto(url + "/index.html")
                page.locator("#signal-rows tr").first.wait_for(state="attached")
                expect(page.locator("#forward-return")).to_have_text("-1.20%")
                assert page.locator(".performance-svg").count() == 1
                line_fill = page.locator(".performance-line").evaluate("(el) => getComputedStyle(el).fill")
                assert line_fill == "none", f"Performance curve must not render as filled polygon: {line_fill}"
                page.screenshot(path=str(OUT / "dashboard-fixture-active-390.png"), full_page=True)
                # Selecting the previous ranking date must show that date's
                # settled return and truncate the curve, not keep the latest.
                page.locator("#calendar-toggle").click()
                page.locator('#calendar-days [data-date="2026-12-02"]').click()
                page.wait_for_function("document.getElementById('forward-return')?.textContent === '+2.00%'")
                assert page.locator("#forward-latest").inner_text().startswith("估值日")
                assert page.locator(".performance-svg").count() == 1
                page.close()
                for width in (1440, 320):
                    page = browser.new_page(viewport={"width": width, "height": 900})
                    page.goto(url + "/methodology.html")
                    overflow = page.evaluate("document.documentElement.scrollWidth - innerWidth")
                    assert overflow <= 1, f"Methodology overflow at {width}px: {overflow}"
                    page.screenshot(path=str(OUT / f"methodology-{width}.png"), full_page=True)
                    page.close()
                # Missing index is explicit and does not fan out to weekday probes.
                (root / "signals" / "available_dates_v2_csi300.json").unlink()
                page = browser.new_page(viewport={"width": 390, "height": 844})
                requests = []
                page.on("request", lambda request: requests.append(request.url) if "/signals/" in request.url else None)
                page.goto(url + "/index.html")
                assert "日期索引暂不可用" in page.locator('[role="alert"]').inner_text()
                assert len(requests) <= 2, requests
                assert not any("_top20_lgb158.csv" in item for item in requests)
                page.close()
                print("PASS missing index: visible failure, no archive probe storm")
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)


if __name__ == "__main__":
    main()
