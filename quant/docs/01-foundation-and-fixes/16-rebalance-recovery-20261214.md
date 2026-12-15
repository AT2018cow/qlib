# 2026-12-14 调样日故障复盘与人工续跑手册

**已恢复，接受低频人工干预风险。** 生产 Daily / Website v3（`6f4335f`），北京时间。T 为收盘估值日，U 为下一交易日的榜单使用日。本次 T=2026-12-14、U=2026-12-15。沿用[现行调度与发布合同](06-cron-setup.md)，保留超时、校验和自动恢复策略。若普通交易日也反复发生，或影响次日开盘前发布，再评估分批回填、自动续跑和错误记录改进。

## 经过与结论

| 时间 | 生产日志、缓存与回执证据 |
|---|---|
| 18:00 主跑 | 定期调样生效日，三个指数的官方成分文件均标为 12-11。Provider 拒绝沿用旧名单，未进入信号阶段。 |
| 20:21 首次人工补跑 | 独立回读三份官方文件均已更新至 12-14。经 `daily_cron_manual` 重新进入协调器，通过成分日期校验。 |
| 20:37:41–20:48:04 | 当日 BaoStock 行情检查 146/146 完成。另需回填 58 只新成分股的完整历史；仅 35 只写入缓存，报 `no frozen base features and no usable controlled history`，明细为 `no cached history`。 |
| 20:48:41 再次人工补跑 | 同一 T/U 复用缓存。20:49:00 仅请求剩余 23 只，20:54:47 日志确认 `history_backfill=58`。 |
| 21:05:31 | Provider 和质量门禁均为 `PASS`，发布回执 `COMPLETED`。公网三市场 v1/v2 索引最新榜单均为 12-15，模拟收益均更新至 12-14。 |

**两次停止原因不同。** 首次是取到的官方数据滞后，[调样日校验](../../code/data_ingest/pipeline.py)按设计拒绝旧名单。第二次最可能是历史回填批次超时：[Provider](../../code/production/provider_build.py) 给整个 BaoStock 串行批次 600 秒，每只股票需查询原始行情和后复权收盘价。首次回填开始至报错约 10 分 23 秒，剩余 23 只另用约 6 分钟。[隔离子进程](../../code/data_ingest/baostock_source.py)记录的逐股错误没有随 `fetch_history()` 的历史结果返回，因此无法仅凭 `no cached history` 确认超时，也不能排除网络或源端异常。

## 人工恢复（适用于同一交易日的 Provider 阶段失败）

1. **确认现场。** 核对授权 profile、environment、`qlib-prod-daily` 部署版本与 `qlib-prod-data` 卷。按交易日历确定 T/U，不能简单加一天。查看 Daily 日志及卷中 `postclose_status/<U>.json`。Provider 早期失败可能没有回执；已完成则转验收，`DATA_READY` 则按[发布恢复流程](06-cron-setup.md)核查 Pages。确认主跑、补跑均已终止且无排队任务，避免与 23:15 自动恢复重复提交。
2. **按错误决定是否重试。** 见 `requires current official constituent files` 时，用[官方成分读取器](../../code/data_ingest/csindex.py)核对三份文件内部日期均为 T、数量分别为 300/500/1000；仍滞后则等待。见 `no cached history` 时，对照日志中的待回填数与 `cn_data_overlay/ingest_cache/<T>/ingest-cache-v2/history.json.gz` 内 `symbols` 的实际覆盖。保留缓存和原始证据，不手填行情、不放宽校验。跨多日缺口须另查逐日成分证据。
3. **调用已部署的人工入口。** 在仓库根目录设置已授权的 `QUANT_MODAL_PROFILE`、`QUANT_MODAL_ENVIRONMENT`，以及本次实际 `SESSION_DATE`（T）、`USAGE_DATE`（U），日期格式 `YYYY-MM-DD`。以下操作会推进生产账户并发布公网。使用能覆盖排队、计算、上传和回执获取的持久前台会话；仅调用一次并等待结果。调用 ID 仅留在私有运维记录中。

```bash
MODAL_PROFILE="${QUANT_MODAL_PROFILE:?}" QUANT_MODAL_ENVIRONMENT="${QUANT_MODAL_ENVIRONMENT:?}" \
SESSION_DATE="${SESSION_DATE:?}" USAGE_DATE="${USAGE_DATE:?}" .venv/bin/python -u - <<'PY'
import os
import modal

env = os.environ["QUANT_MODAL_ENVIRONMENT"]
def deployed(name):
    return modal.Function.from_name("qlib-prod-daily", name, environment_name=env)

for name in ("daily_cron", "daily_cron_manual", "daily_evening_retry", "ensure_overlay"):
    stats = deployed(name).get_current_stats()
    if stats.num_running_inputs or stats.backlog:
        raise SystemExit(f"{name} 正在运行或排队，停止提交")

call = deployed("daily_cron_manual").spawn(
    data_asof_override=os.environ["SESSION_DATE"],
    signal_date_override=os.environ["USAGE_DATE"],
)
print("call_id:", call.object_id)
result = call.get()
print("status:", result.get("status"))
if result.get("status") not in {"COMPLETED", "ALREADY_COMPLETED"}:
    raise SystemExit("请核查日志及回执")
PY
```

4. **判断是否续跑。** [人工入口](../../code/production/modal_qlib_cn_a10g.py)经单容器 `daily_cron` 串行处理，`allow_lag=False`、`refresh_provider=True`。若客户端断线，先在同一授权环境用 `modal.FunctionCall.from_id(call_id).get()` 取回原调用结果并核对回执。若确认再次因历史不全失败且缓存有进展，可按上述步骤用相同 T/U 续跑缺项。若无进展、同一批股票持续失败或错误改变，停止重复提交，另查源端、网络和数据质量。
5. **验收。** 核对 `cn_data_overlay/archives/<T>/receipt.json` 及其 `gate` 均为 `PASS`；`postclose_status/<U>.json` 的 T/U 正确、状态为 `COMPLETED`，`signals`、`website`、`pages` 均为 `SUCCEEDED`，Pages 回执为 `PUBLISHED`。再从正式站 `/signals/` 回读三市场 `available_dates{,_v2}` 索引（CSI1000 无后缀，另两者为 `_csi300`、`_csi500`）和 `<market>_forward_performance.json`，分别核对最新日期 U 和 T。保留后续自然巡检，单独核对其结果。

**值守要点：** 23:00 和次交易日 07:00 只检查，不补建。若 18:00 因名单滞后失败、23:15 唯一一次自动恢复又遇到回填不全，仍需人工续跑。调样日晚间应关注补跑结果，不等到次日开盘才检查。
