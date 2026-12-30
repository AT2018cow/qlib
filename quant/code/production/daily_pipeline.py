"""Run independently recoverable signal and website publication stages."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo

from pages_publication import UPLOAD_TIMEOUT_SECONDS, PendingManifestError

SIGNAL_WORKER_TIMEOUT_SECONDS = 90 * 60
# CSI1000 full replay can exceed 60 minutes on a cold source identity.
WEBSITE_WORKER_TIMEOUT_SECONDS = 90 * 60
WEBSITE_STAGE_TIMEOUT_SECONDS = 4 * WEBSITE_WORKER_TIMEOUT_SECONDS + 30 * 60
MAIN_TIMEOUT_SECONDS = (
    3 * SIGNAL_WORKER_TIMEOUT_SECONDS + WEBSITE_STAGE_TIMEOUT_SECONDS + UPLOAD_TIMEOUT_SECONDS + 30 * 60
)
BACKUP_TIMEOUT_SECONDS = 2 * MAIN_TIMEOUT_SECONDS + 30 * 60


class PublicationAlert(RuntimeError):
    """Operator-facing exception for Modal scheduled failure notifications."""


@dataclass
class AlertContext:
    """Track the current invocation's stage and recovery options for failure messages."""

    origin: str
    stage: str = "交易日历及日期检查"
    session: str = ""
    usage: str = ""
    data_ready: bool = False
    retryable_pages: bool = False
    provider_alert: str = ""

    def inherit_provider_alert(self, record, now):
        """Accept only a known same-evening failure, never arbitrary stored error text."""
        if not isinstance(record, dict) or self.origin != "EVENING_CHECK":
            return
        at = record.get("failed_at")
        source = record.get("source")
        if (
            record.get("origin") == "NATURAL_SCHEDULE"
            and record.get("session_date") == self.session == now.date().isoformat()
            and record.get("usage_date") == self.usage
            and isinstance(at, str)
            and re.fullmatch(r"(?:1[89]|2[0-3]):[0-5][0-9]:[0-5][0-9]", at)
            and at <= now.strftime("%H:%M:%S")
            and isinstance(source, str)
            and re.fullmatch(r"BaoStock|行情源|中证 [0-9]{6}(?:cons|closeweight)\.xls", source)
        ):
            self.provider_alert = f"{at[:5]} {self.provider_message(source)}，尚无发布回执"

    @staticmethod
    def provider_source(exc):
        from requests.exceptions import Timeout
        from data_ingest.pipeline import BaoStockLoginFailure

        if isinstance(exc, BaoStockLoginFailure):
            return "BaoStock"
        if not isinstance(exc, Timeout):
            return None
        url = getattr(getattr(exc, "request", None), "url", "") or ""
        file = re.search(r"/([0-9]{6}(?:cons|closeweight)\.xls)\b", url)
        return f"中证 {file[1]}" if file else "行情源"

    @staticmethod
    def provider_message(source):
        if source == "BaoStock":
            return "BaoStock 登录连接失败，缺失行情未补齐"
        return f"{source}请求超时，行情构建未完成"

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, traceback):
        if not isinstance(exc, Exception) or isinstance(exc, PublicationAlert):
            return False
        raise PublicationAlert(self.summary(exc, datetime.now(ZoneInfo("Asia/Shanghai")))) from exc

    def diagnosis(self, exc):
        """Only explicitly recognized recoverable conditions can be P2."""
        if self.stage == "行情构建":
            source = self.provider_source(exc)
            if source:
                return self.provider_message(source), True
            if str(exc).startswith("coverage remains incomplete"):
                return "主备行情仍未补齐，请检查新浪和 BaoStock 错误记录", False
            if str(exc).startswith("rebalance ") and "requires current official constituent files" in str(exc):
                return "调样日官方成分日期不符，需核对当日名单", False
            if str(exc).startswith("overlay gate failed"):
                return "行情质量检查未通过，请核对 Provider 证据", False
        if self.stage == "Pages 发布":
            if str(exc).startswith("Cloudflare Pages credentials"):
                return "Cloudflare 凭据配置异常，请检查发布权限", False
            if isinstance(exc, PendingManifestError):
                return "公网发布清单缺失或仍为旧日期", True
            if isinstance(exc, HTTPError):
                return f"Pages 请求 HTTP {exc.code}", exc.code in (408, 429) or 500 <= exc.code < 600
            if isinstance(exc, (TimeoutError, ConnectionResetError)) or (
                isinstance(exc, URLError) and isinstance(exc.reason, (TimeoutError, ConnectionResetError))
            ):
                return "Pages 请求超时或连接重置", True
            if str(exc).startswith("public release manifest does not match"):
                return "公网清单与目标构建不一致，请核对日期和摘要", False
            if str(exc).startswith("public file differs"):
                return "公网文件摘要不一致，请核对冻结快照", False
        if isinstance(exc, DailyPipelineError):
            results = []
            for key, label in (("signals", "信号"), ("website", "网站收益")):
                ok = exc.stages.get(key, {}).get("status") == "SUCCEEDED"
                results.append(label + ("成功" if ok else "未完成"))
            return "、".join(results), False
        if self.stage == "发布回执检查" and self.data_ready:
            return "数据已就绪，Pages 发布尚未确认", self.retryable_pages
        if self.stage == "发布回执缺失":
            if self.provider_alert:
                return self.provider_alert, True
            return "未找到发布回执，请确认主任务是否仍在运行", False
        return f"{self.stage}失败", False

    def summary(self, exc, now):
        diagnosis, transient = self.diagnosis(exc)
        can_wait = (
            transient
            and self.origin in ("NATURAL_SCHEDULE", "EVENING_CHECK")
            and now.date().isoformat() == self.session
            and (now.hour, now.minute) < (23, 15)
        )
        level = "P2 可等待23:15自动恢复" if can_wait else "P1 立即人工检查"
        action = "请先核对日志及运行状态，勿重复提交。"
        if can_wait:
            action = "今晚23:15将检查并按需恢复，请勿重复提交。"
        elif self.origin == "SCHEDULED_RECOVERY":
            action = "23:15自动恢复失败；下一交易日07:00仅巡检，不补跑。请核对运行状态。"
        elif self.origin == "MORNING_CHECK":
            action = "07:00最终巡检失败，请在开盘前核对榜单与生产回执。"
        ready = "；DATA_READY：信号和网站收益已完成" if self.data_ready else ""
        prefix = {"SCHEDULED_RECOVERY": "23:15自动恢复：", "MORNING_CHECK": "07:00盘前巡检："}.get(self.origin, "")
        return (
            f"[{level}] {prefix}{diagnosis}\n"
            f"行情日={self.session or '待确认'} 榜单日={self.usage or '待确认'}；阶段={self.stage}{ready}\n"
            f"{action} 异常类型={type(exc).__name__}"
        )


def _iso_session(value, label):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError(f"{label} must be YYYY-MM-DD: {value!r}")
    return value


def _calendar_sessions(calendar):
    sessions = sorted({_iso_session(str(day)[:10], "trading calendar") for day in calendar})
    if not sessions:
        raise ValueError("verified trading calendar is empty")
    return sessions


def resolve_postclose_dates(calendar, *, now, session_override="", usage_override=""):
    """Resolve the single T-close -> U-open date contract.

    Returns ``(session_date, usage_date)`` for a trading day, or ``None`` when
    the current local date is a weekday holiday.  Manual recovery must supply
    both dates and they must be adjacent real sessions.  The scheduled path is
    rejected before 18:00 Asia/Shanghai so a same-day open cannot be mistaken
    for a completed close.
    """
    from datetime import datetime, time
    from zoneinfo import ZoneInfo

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("postclose clock must be timezone-aware")
    sessions = _calendar_sessions(calendar)
    if session_override or usage_override:
        if not session_override or not usage_override:
            raise ValueError("manual recovery requires both session_date and usage_date")
        session_date = _iso_session(str(session_override)[:10], "session_date")
        usage_date = _iso_session(str(usage_override)[:10], "usage_date")
        if session_date not in sessions or usage_date not in sessions:
            raise ValueError("manual recovery dates must be real trading sessions")
        index = sessions.index(session_date)
        if index + 1 >= len(sessions) or sessions[index + 1] != usage_date:
            raise ValueError("manual recovery dates must be adjacent trading sessions")
        return session_date, usage_date
    local = now.astimezone(ZoneInfo("Asia/Shanghai"))
    session_date = local.date().isoformat()
    if session_date not in sessions:
        return None
    if local.time() < time(18, 0):
        raise ValueError("postclose publication cannot start before 18:00 Asia/Shanghai")
    index = sessions.index(session_date)
    if index + 1 >= len(sessions):
        raise ValueError("postclose publication has no next trading session")
    return session_date, sessions[index + 1]


def resolve_check_dates(calendar, *, now):
    """Resolve the next-morning U/T identity without inventing a new session."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("check clock must be timezone-aware")
    sessions = _calendar_sessions(calendar)
    usage_date = now.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
    if usage_date not in sessions:
        return None
    index = sessions.index(usage_date)
    if index == 0:
        raise ValueError("next-morning check has no previous trading session")
    return sessions[index - 1], usage_date


def publication_context(files, usage_date):
    """Recover publication provenance from hash-verified frozen metadata."""
    publications = [
        json.loads(content)["publication"]
        for path, content in files.items()
        if "_mvp_metadata" in path and path.endswith(".json")
    ]
    if not publications:
        return {
            "publication_mode": "UNKNOWN_LEGACY",
            "usage_date": usage_date,
            "signal_data_date": None,
            "lag_sessions": None,
            "same_day_revision_policy": "EXPLICIT_VERSIONED_AMENDMENT_ONLY",
        }
    dates = {p.get("signal_data_date") for p in publications}
    modes = {
        (
            "OPERATOR_OVERRIDE"
            if p.get("status") == "PASS_OPERATOR_OVERRIDE"
            or p.get("publication_mode") == "OPERATOR_OVERRIDE"
            or "OPERATOR_OVERRIDE" in str(p.get("canonical_freshness_gate", ""))
            else "CANONICAL_T1"
        )
        for p in publications
    }
    if len(dates) != 1 or len(modes) != 1 or any(p.get("usage_date") != usage_date for p in publications):
        raise ValueError("frozen market publication provenance disagrees")
    for day in (usage_date, *dates):
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
            raise ValueError("frozen publication date missing/invalid")
    if next(iter(dates)) >= usage_date:
        raise ValueError("frozen publication cannot use same-day/future data")
    mode = modes.pop()
    lags = set()
    for p in publications:
        lag = p.get("lag_sessions")
        if lag is None:
            match = re.search(r"lag\s*=\s*(\d+)", str(p.get("canonical_freshness_gate", "")))
            lag = int(match.group(1)) if match else (1 if mode == "OPERATOR_OVERRIDE" else 0)
        if type(lag) is not int or lag != (1 if mode == "OPERATOR_OVERRIDE" else 0):
            raise ValueError("frozen publication lag/mode mismatch")
        lags.add(lag)
    return {
        "publication_mode": mode,
        "usage_date": usage_date,
        "signal_data_date": dates.pop(),
        "lag_sessions": lags.pop(),
        "same_day_revision_policy": "EXPLICIT_VERSIONED_AMENDMENT_ONLY",
    }


def existing_publication_result(record, journal, *, recovered=False):
    files, _ = journal.read_payloads(record)
    context = publication_context(files, record["signal_date"])
    if record.get("publication_context") is not None and record["publication_context"] != context:
        raise ValueError("journal provenance differs from immutable metadata")
    status = "RECOVERED" if recovered else "ALREADY_PUBLISHED"
    if context["publication_mode"] != "CANONICAL_T1":
        status += "_OPERATOR_OVERRIDE" if context["publication_mode"] == "OPERATOR_OVERRIDE" else "_UNVERIFIED_LEGACY"
    return {"status": status, "signal_date": record["signal_date"], **context}


class DailyPipelineError(RuntimeError):
    """Expose partial completion without hiding a failed daily stage."""

    def __init__(self, stages):
        self.stages = stages
        failed = ", ".join(
            name for name, result in stages.items() if result["status"] not in ("SUCCEEDED", "SKIPPED_NON_TRADING_DAY")
        )
        super().__init__(f"daily publication stages failed: {failed}")

    def __reduce__(self):
        return type(self), (self.stages,)


def run_daily_pipeline(signal_runner, website_runner, *, sampler=None):
    """Attempt both stages; their own journals make subsequent runs idempotent.

    ``sampler`` is an optional object exposing ``stage(name)`` as a context
    manager (see ``ops/resource_sampler.py``).  Its per-stage wall/CPU numbers
    are attached to the stage receipt; no metric is fabricated when a stage
    fails or sampling is unavailable.
    """
    from contextlib import nullcontext

    stages = {}
    first_error = None
    for name, runner in (("signals", signal_runner), ("website", website_runner)):
        stage = sampler.stage(name) if sampler is not None else nullcontext()
        try:
            with stage:
                result = runner()
            outcome = result.get("status") if isinstance(result, dict) else None
            incomplete = outcome == "SKIPPED_STALE_DATA" or any(
                marker in str(outcome) for marker in ("OPERATOR_OVERRIDE", "UNVERIFIED_LEGACY")
            )
            if not incomplete and outcome not in (
                "PUBLISHED",
                "ALREADY_PUBLISHED",
                "RECOVERED",
                "SKIPPED_NON_TRADING_DAY",
            ):
                raise ValueError(f"{name} returned no recognized successful publication receipt")
            status = (
                "INCOMPLETE_STALE_DATA"
                if incomplete
                else ("SKIPPED_NON_TRADING_DAY" if outcome == "SKIPPED_NON_TRADING_DAY" else "SUCCEEDED")
            )
            stages[name] = {"status": status, "result": result}
            if incomplete and first_error is None:
                first_error = RuntimeError(f"{name} has no fresh canonical publication: {outcome}")
            print(f"[daily] {name}: {status}", flush=True)
        except Exception as exc:
            first_error = first_error or exc
            stages[name] = {"status": "FAILED", "error_type": type(exc).__name__}
            print(f"[daily] {name}: FAILED ({type(exc).__name__})", flush=True)
        finally:
            if sampler is not None:
                stages.setdefault(name, {})["resources"] = sampler.summary().get("stages", [])[-1:]
    if first_error is not None:
        raise DailyPipelineError(stages) from first_error
    return {"status": "COMPLETED", "stages": stages}
