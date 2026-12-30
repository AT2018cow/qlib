# Modal A10G 验证脚本：csi300 / Alpha158 日频 + ALSTM/GRU
#
# 用法（在仓库根目录执行，避免 `qlib/` 包被遮蔽）：
#   pip install modal
#   modal setup                                  # 登录
#   modal volume create qlib-cn-data             # 一次性
#   modal run modal_qlib_cn_a10g.py --model gru --smoke        # GPU冒烟，n_epochs=2
#   modal run modal_qlib_cn_a10g.py --model alstm --smoke
#   modal run modal_qlib_cn_a10g.py --model gru                # 全量 n_epochs=200/early_stop=10
#   modal run modal_qlib_cn_a10g.py --data-only                # 只下载/校验数据
#
# 设计要点：
# - qlib 的 pytorch 模型逻辑是 cuda:0 if available else cpu（见 qlib/contrib/model/pytorch_gru_ts.py），
#   同一份 yaml 本地 CPU 可跑，Modal 加 gpu="A10G" 自动加速，yaml 里 GPU:0 不用改。
# - 数据与 mlruns 都落到同一个 Volume 的不同子目录，避免容器销毁丢失。
# - 烟雾模式只缩 n_epochs/early_stop，不动数据区间，用于验证 CUDA + 数据链路。

import os
import sys

import modal
from pathlib import Path

# The Modal entrypoint is mounted at /root while the repository lives at
# /root/qlib.  Add the quant code root before importing helper packages such as
# data_ingest so container imports match local/CI behavior.
_QUANT_CODE = "/root/qlib/quant/code"


def _resolve_quant_code_root(entrypoint: str | Path, container_root: str | Path = "/root/qlib/quant/code") -> Path:
    """Resolve the trusted quant code root without fixed parent indexes."""
    candidates = [Path(container_root), *Path(entrypoint).resolve().parents]
    for candidate in candidates:
        try:
            if (candidate / "quant_bootstrap.py").is_file():
                return candidate
        except OSError:
            # A local sandbox may not be allowed to stat the known container
            # path.  Continue to the checkout ancestors; absence of every
            # readable candidate still fails clearly below.
            continue
    raise RuntimeError(f"cannot resolve quant code root for entrypoint {entrypoint}")


_RESOLVED_QUANT_CODE = _resolve_quant_code_root(__file__)
if str(_RESOLVED_QUANT_CODE) not in sys.path:
    sys.path.insert(0, str(_RESOLVED_QUANT_CODE))
from quant_bootstrap import ensure_quant_import_paths

ensure_quant_import_paths()

from image_filters import should_exclude_from_image
from qlib_runtime import (
    MODEL_CFG,
    cn_trading_calendar as _cn_trading_calendar,
    latest_trading_day as _latest_trading_day,
    load_and_patch_cfg as _runtime_load_and_patch_cfg,
)
from daily_pipeline import AlertContext, MAIN_TIMEOUT_SECONDS, BACKUP_TIMEOUT_SECONDS, SIGNAL_WORKER_TIMEOUT_SECONDS
from pages_publication import UPLOAD_TIMEOUT_SECONDS, verify_publish_receipt
import publication_volume as public_store
from qlib_audit_fixes import read_trading_calendar, purge_cfg_splits
from qlib_live_retrain import (
    configure_asof,
    should_retrain,
    cache_signature,
    retrain_due_calendar,
    RETRAIN_EVERY_SESSIONS,
    provider_training_fingerprint,
    apply_lgb_reproducibility,
    reconcile_model_cache_pair,
)
from board_execution import compute_limit_masks, research_exchange
from signal_publication_gate import (
    _csi1000_canonical_publication_decision,
    _publication_decision,
    validate_multi_market_publication,
)
from board_rules import (
    CHINEXT_REFORM,
    BENCH_CANDIDATES,
    POOL_BOARDS,
    EW_BENCH,
    board_aware_limited,
    build_custom_instruments,
    star_chn_backtest_guard,
)

DEPLOY_PROFILE = os.environ.get("QLIB_DEPLOY_PROFILE", "legacy")
PAGES_DIRECT_ENABLED = DEPLOY_PROFILE == "infi-prod"
if DEPLOY_PROFILE == "infi-prod":
    APP_NAME = "qlib-prod-daily"
    WEBSITE_APP_NAME = "qlib-prod-website"
    VOL_NAME = "qlib-prod-data"
    WEBSITE_SIM_VOLUME = "qlib-prod-website-simulation"
else:
    APP_NAME = "qlib-cn-daily-a10g"
    WEBSITE_APP_NAME = "qlib-website-nav"
    VOL_NAME = "qlib-cn-data"
    WEBSITE_SIM_VOLUME = "qlib-website-simulation"
VOL_ROOT = Path("/vol")
DATA_DIR = VOL_ROOT / "cn_data"  # 对应 yaml 的 provider_uri
OVERLAY_PROVIDER_ROOT = VOL_ROOT / "cn_data_overlay"
MLRUNS_DIR = VOL_ROOT / "mlruns"


def _load_and_patch_cfg(*args, **kwargs):
    """Compatibility wrapper that keeps launcher paths for research callers."""
    kwargs.setdefault("data_dir", str(DATA_DIR))
    kwargs.setdefault("mlruns_dir", str(MLRUNS_DIR))
    return _runtime_load_and_patch_cfg(*args, **kwargs)


vol = modal.Volume.from_name(VOL_NAME, create_if_missing=True)
# The 09:00 check must be able to verify receipts without any write capability.
vol_readonly = vol.with_mount_options(read_only=True)
# The data builder reads website holdings to keep retired names priced; it never
# writes the website account volume.
website_simulation = modal.Volume.from_name(WEBSITE_SIM_VOLUME, create_if_missing=True)
website_simulation_readonly = website_simulation.with_mount_options(read_only=True)
public_volume = None
public_volume_readonly = None
if PAGES_DIRECT_ENABLED:
    from pages_modal_runtime import publication_volume as public_volume, publication_readonly as public_volume_readonly
_DAILY_PUBLIC_MOUNTS = {str(public_store.ROOT): public_volume} if PAGES_DIRECT_ENABLED else {}
_READONLY_PUBLIC_MOUNTS = {str(public_store.ROOT): public_volume_readonly} if PAGES_DIRECT_ENABLED else {}
PROVIDER_MODE = os.environ.get("QLIB_PROVIDER_MODE", "overlay")

# GPU 容器自带 CUDA driver，默认 PyPI 的 torch wheel 即含 CUDA，无需手动指定 index-url
# （官方示例：modal.Image.debian_slim().pip_install("torch") + gpu="A10G" 即可）。
# numpy 必须锁 1.26.x：qlib 的 Cython 扩展（qlib/data/_libs/*.pyx）与 numpy 2.x
# 头文件不兼容（PyDataType_TYPEOBJ 等宏在 numpy 2.3+ 被移除，构建期报错）。
# 这与官方 Dockerfile 用的 numpy 1.23.5 组合一致；pandas 锁 2.2.x 避免 pandas 3.0 破坏 qlib 的 groupby/fillna 兼容。
image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("build-essential")
    # mlflow>=3.16 默认禁用 file:// 存储后端（maintenance mode），qlib 的
    # MLflowExpManager 用的就是 file:// uri，必须显式放行。
    .env(
        {
            "MLFLOW_ALLOW_FILE_STORE": "true",
            # Deployment profile selects the Modal app/volume names.  The value
            # is baked into the image so containers resolve the same names.
            "QLIB_DEPLOY_PROFILE": DEPLOY_PROFILE,
            # One self-hosted provider; the legacy chenditc selector is not a
            # runtime switch on the daily path.
            "QLIB_PROVIDER_MODE": "overlay",
            # Verified exactly (1,000/1,000 predictions, max abs diff 0.0) on
            # the 2026-11-10 provider with the cached csi1000 model.  Retrain
            # days still use the full training path.
            "QLIB_SIGNAL_SHORT_WINDOW": "1",
            # The image excludes .git, so setuptools_scm cannot infer a version from
            # tags.  A fixed build-time version avoids the setuptools_scm /
            # vcs-versioning resolver incompatibility seen on 2026-11-06.
            "SETUPTOOLS_SCM_PRETEND_VERSION": "0.0.0",
        }
    )
    .pip_install(
        "numpy==1.26.4",
        "cython",
        "pandas==2.2.3",
        "pyyaml",
        "ruamel.yaml",
        "fire",
        "lightgbm==4.7.0",
        "mlflow",
        "dill",
        "filelock",
        "tqdm",
        "loguru",
        "joblib",
        "pyarrow==19.0.1",
        "pydantic-settings",
        "redis",
        "python-redis-lock",
        "pymongo",
        "gym",
        "cvxpy",
        "matplotlib",
        "jupyter",
        "nbconvert",
        "setuptools-scm",
        # Pinned because the raw/hfq adapter uses AkShare's published decoder
        # and history URL; an unexpected version falls back to the public API.
        "akshare==1.18.94",
        "baostock",
    )
    .pip_install("torch")
    .run_commands(
        'python -c "import io; import pandas as pd; b=io.BytesIO(); '
        "pd.DataFrame({'x':[1]}).to_parquet(b); b.seek(0); assert pd.read_parquet(b).iloc[0,0] == 1\""
    )
    # 把当前仓库（含本文件同目录的 qlib/ + examples/）打进镜像，并在构建期编译
    # qlib/data/_libs/{rolling,expanding}.pyx（否则 ImportError: qlib.data._libs）。
    # copy=True：后续还有 run_commands 步骤，必须直接拷入镜像而非运行时挂载。
    # ignore：排除本地构建产物（.cpp/.so 是本地 pip install 生成的，随 numpy 版本绑定，
    #         带过去会编译失败）、.venv、.git、mlruns。
    .add_local_dir(
        ".",
        remote_path="/root/qlib",
        copy=True,
        ignore=lambda path: should_exclude_from_image(path) or str(path) == "modal_qlib_cn_a10g.py",
    )
    # --no-deps：上面已预装全部运行时依赖。若不带它，pip 会对 pyqlib 的未锁版本依赖
    # （如 numpy）重新解析并升级到 2.x，导致按 1.26 头文件编译的 Cython 扩展在运行时
    # 报 "numpy.core.multiarray failed to import"。非 editable 安装避免 namespace 歧义。
    .run_commands(
        "cd /root/qlib && python setup.py build_ext --inplace && pip install . --no-build-isolation --no-deps"
    )
    # 审计 PR 的 helper 模块随 add_local_dir 进了 /root/qlib/，但 Modal 入口脚本挂在
    # /root/ 运行（sys.path 首位是 /root）——必须复制到 /root/ 否则 ModuleNotFoundError。
    .run_commands(
        "cp /root/qlib/quant/code/execution/qlib_audit_fixes.py /root/qlib/quant/code/execution/qlib_live_retrain.py "
        "/root/qlib/quant/code/execution/board_rules.py /root/qlib/quant/code/execution/board_execution.py "
        "/root/qlib/quant/code/production/paper_portfolio.py /root/qlib/quant/code/execution/portfolio_performance.py "
        "/root/qlib/quant/code/production/github_commit.py /root/qlib/quant/code/research/stage_ab/csi1000_tuner_core.py "
        "/root/qlib/quant/code/production/csi1000_production_config.py /root/qlib/quant/code/production/csi1000_mvp_contract.py "
        "/root/qlib/quant/code/production/chart_series.py /root/qlib/quant/code/production/signal_publication_gate.py "
        "/root/qlib/quant/code/production/paper_accounting.py /root/qlib/quant/code/execution/execution_limits.py "
        "/root/qlib/quant/code/production/provider_archive.py /root/qlib/quant/code/production/publication_journal.py "
        "/root/qlib/quant/code/production/artifact_io.py /root/qlib/quant/code/production/coordinate_contract.py "
        "/root/qlib/quant/code/production/paper_execution_context.py /root/qlib/quant/code/execution/order_quantity.py "
        "/root/qlib/quant/code/production/portfolio_diagnostics.py "
        "/root/qlib/quant/code/execution/st_history.py /root/qlib/quant/code/execution/liquidity_contract.py "
        "/root/qlib/quant/code/production/name_map_sync.py "
        "/root/qlib/quant/code/production/daily_pipeline.py /root/qlib/quant/code/production/provider_cache.py "
        "/root/qlib/quant/code/production/qlib_runtime.py /root/qlib/quant/code/production/github_config.py "
        "/root/qlib/quant/code/production/provider_asset.py /root/qlib/quant/code/production/website_replay_core.py "
        "/root/qlib/quant/code/execution/research_identity.py /root/"
    )
)

app = modal.App(APP_NAME, image=image)

publish_pages = None
if PAGES_DIRECT_ENABLED:
    from pages_modal_runtime import uploader_image, volume_publish

    # Only the public export Volume is visible to the upload credential.
    pages_image = uploader_image(_RESOLVED_QUANT_CODE.parent)
    publish_pages = app.function(
        name="publish_pages",
        image=pages_image,
        volumes=_READONLY_PUBLIC_MOUNTS,
        secrets=[modal.Secret.from_name("pages-publish", required_keys=["CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"])],
        cpu=1,
        memory=2048,
        timeout=UPLOAD_TIMEOUT_SECONDS,
        max_containers=1,
        retries=0,
        restrict_modal_access=True,
        single_use_containers=True,
    )(volume_publish)

CPU_COUNT = 8


def _ensure_data(force: bool = False):
    """确保 Volume 里有最新 A 股数据（chenditc/investment_data 每日 release，qlib 格式）。

    - 官方 qlib 数据源已停服且只到 2020 年；chenditc 每日更新到最近交易日。
    - marker 文件 .chenditc 存在且非 force 时跳过（避免每次重下 1-2GB）。
    - 部署前清空旧数据（2020 版），防止 features 格式混用。
    """
    import shutil

    import requests

    from provider_archive import safe_extract_provider_archive

    marker = DATA_DIR / ".chenditc"
    if not force and marker.exists() and (DATA_DIR / "features").exists():
        print(f"[data] 已有 chenditc 数据（{marker.read_text().strip()}），跳过")
        return

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    url = "https://github.com/chenditc/investment_data/releases/latest/download/qlib_bin.tar.gz"
    zip_path = Path("/tmp/chenditc_qlib_bin.tar.gz")
    extract_dir = Path("/tmp/chenditc_extract")

    print(f"[data] 下载 {url} ...")
    with requests.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length", 0))
        downloaded = 0
        with zip_path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)
                downloaded += len(chunk)
                if total:
                    print(
                        f"\r[data] {downloaded / total * 100:.1f}% ({downloaded / 1e6:.0f}/{total / 1e6:.0f} MB)",
                        end="",
                    )
    print(f"\n[data] 下载完成: {zip_path.stat().st_size / 1e6:.0f} MB")

    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    try:
        root = Path(safe_extract_provider_archive(zip_path, extract_dir))
    except Exception:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise
    print(f"[data] 解压完成，内容: {sorted(p.name for p in root.iterdir() if p.is_dir())}")

    # 清空旧数据（features/calendars/instruments/缓存），避免两种格式混用
    # ⚠️ 这会连同 build_fund_factors 写入的基本面因子 bin 一起删除——
    #    force 更新后若需 --fund 模式，必须重跑 --build-fund
    if (DATA_DIR / "features").exists() and any(
        (p / "roe.day.bin").exists() for p in (DATA_DIR / "features").iterdir() if p.is_dir()
    ):
        print("[data] 警告：检测到基本面因子 bin，force 更新将一并清除，--fund 模式需重跑 --build-fund")
    for name in ["features", "calendars", "instruments", "features_cache", "dataset_cache"]:
        p = DATA_DIR / name
        if p.exists():
            shutil.rmtree(p)
            print(f"[data] 已删除旧 {name}")
    for name in ["features", "calendars", "instruments", "features_cache", "dataset_cache"]:
        src = root / name
        if src.exists():
            shutil.copytree(src, DATA_DIR / name)

    marker.write_text("chenditc daily release")
    # R27: data revision fingerprint — hash the tarball as a stable release identifier.
    # If the tarball changes but the calendar end date stays the same, historical data may have been revised.
    import hashlib as _hl

    tar_hash = _hl.sha256(zip_path.read_bytes()).hexdigest()[:16]
    (DATA_DIR / ".data_fingerprint").write_text(f"{tar_hash}\n")
    print(f"[data] 数据指纹: {tar_hash}")
    cal = DATA_DIR / "calendars" / "day.txt"
    if cal.exists():
        lines = cal.read_text().strip().splitlines()
        print(f"[data] 日历覆盖: {lines[0]} ~ {lines[-1]}，共 {len(lines)} 个交易日")
    inst = DATA_DIR / "instruments"
    if inst.exists():
        print(f"[data] instruments: {sorted(p.name for p in inst.iterdir())}")


# 兜底（仅当数据目录不可读时）


def _prepare_truncated_overlay(source: Path, asof: str) -> Path:
    """Derive a historical provider from a newer provider without look-ahead.

    The source already contains all historical bins.  We copy it to container
    scratch, truncate the calendar at ``asof``, and reconstruct the PIT
    membership effective at ``asof`` from the source instrument ranges: names
    added on the newer date are dropped; names whose last span ended at the
    frozen base date are extended through ``asof``.
    """
    import json
    import shutil

    source_manifest = json.loads((source / "manifest.json").read_text())
    base_end = (source_manifest.get("base") or {}).get("calendar_end")
    target = Path("/tmp/cn_data")
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    calendar_path = target / "calendars" / "day.txt"
    calendar = [line.strip() for line in calendar_path.read_text().splitlines() if line.strip()]
    if asof not in calendar:
        raise RuntimeError(f"requested asof {asof} not in provider calendar {calendar[0]} ~ {calendar[-1]}")
    calendar_path.write_text("\n".join(calendar[: calendar.index(asof) + 1]) + "\n")
    for name in ("csi300.txt", "csi500.txt", "csi1000.txt", "csi800.txt", "all.txt"):
        path = target / "instruments" / name
        if not path.is_file():
            continue
        ranges: dict[str, list[list[str]]] = {}
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            code, start, end = line.split("\t")
            if start > asof:
                continue
            if end > asof:
                end = asof
            elif base_end and end == base_end:
                end = asof
            ranges.setdefault(code, []).append([start, end])
        path.write_text(
            "\n".join(f"{code}\t{start}\t{end}" for code in sorted(ranges) for start, end in ranges[code]) + "\n"
        )
    print(f"[daily] 派生历史 provider {asof}（源 {source.name}，base PIT {base_end}）")
    return target


def _select_overlay_provider(asof: str | None = None):
    """Resolve the single self-hosted provider snapshot for a session.

    The archive receipt is authoritative; legacy directory snapshots remain
    readable frozen anchors.  The daily path no longer prefers chenditc: a
    missing provider is an error, not a silent source switch.
    """
    from data_ingest.store import list_snapshots, load_snapshot, materialize

    from csi1000_mvp_contract import sha256_file

    vol.reload()
    root = OVERLAY_PROVIDER_ROOT
    if not root.is_dir():
        if asof:
            raise RuntimeError(f"provider root missing: {root}")
        return None
    if asof:
        exact = load_snapshot(root, asof)
        if exact is not None:
            data_dir = materialize(exact, Path("/tmp/cn_data"), cache_root="/tmp/provider-cache")
            identity = exact.identity()
            print(
                f"[daily] 使用 provider {exact.kind} {exact.date}，日历 {exact.calendar_start} ~ "
                f"{exact.calendar_end}，digest={exact.digest[:16]}",
                flush=True,
            )
            return data_dir, identity
        snapshots = list_snapshots(root)
        covering = [
            snapshot for snapshot in snapshots.values() if snapshot.calendar_start <= asof <= snapshot.calendar_end
        ]
        if not covering:
            raise RuntimeError(f"requested provider missing: {root / str(asof)[:10]}")
        source = sorted(covering, key=lambda snapshot: snapshot.date)[-1]
        if source.kind == "archive":
            materialized = materialize(source, Path("/tmp/provider-truncate"), cache_root="/tmp/provider-cache")
        else:
            materialized = source.path
        target = _prepare_truncated_overlay(materialized, asof)
        identity = source.identity()
        identity.update(
            {
                "source_url": "overlay:cn_data_overlay:truncated",
                "calendar_end": asof,
                "calendar_sha256": sha256_file(target / "calendars" / "day.txt"),
                "overlay_source_asof": source.date,
                "overlay_truncated_to": asof,
            }
        )
        return target, identity
    snapshots = list_snapshots(root)
    if not snapshots:
        return None
    latest = sorted(snapshots.values(), key=lambda snapshot: snapshot.date)[-1]
    data_dir = materialize(latest, Path("/tmp/cn_data"), cache_root="/tmp/provider-cache")
    print(f"[daily] 使用 provider {latest.kind} {latest.date}，日历至 {latest.calendar_end}", flush=True)
    return data_dir, latest.identity()


def _runtime_cache_lineage() -> dict:
    """Stable fingerprints for code/dependencies that define cached-model semantics.

    Deliberately excludes the latest data date so a new daily bar does not force
    retraining. Historical value revisions remain a separate data-version audit.
    """
    import hashlib as _hashlib
    import importlib.metadata as _metadata
    import inspect as _inspect

    from qlib.contrib.data.handler import Alpha158
    import qlib_live_retrain as _live_mod
    import qlib_audit_fixes as _audit_mod

    def _source_sha(obj) -> str:
        path = _inspect.getsourcefile(obj)
        if not path:
            return "unknown"
        return _hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]

    def _version(pkg: str) -> str:
        try:
            return _metadata.version(pkg)
        except _metadata.PackageNotFoundError:
            return "unknown"

    return {
        "pyqlib": _version("pyqlib"),
        "lightgbm": _version("lightgbm"),
        "alpha158_source": _source_sha(Alpha158),
        "live_retrain_source": _source_sha(_live_mod),
        "audit_source": _source_sha(_audit_mod),
    }


@app.function(volumes={str(VOL_ROOT): vol}, cpu=4, memory=8192, timeout=1800)
def bench_years():
    """拉基准指数年度收益（用于把滚动超额换算成绝对收益图景）。"""
    import qlib
    from qlib.data import D

    qlib.init(provider_uri=str(DATA_DIR), region="cn")
    df = D.features(
        ["SH000905", "SH000852"], ["$close"], start_time="2021-01-01", end_time=_latest_trading_day(), freq="day"
    )
    out = {}
    for inst in ["SH000905", "SH000852"]:
        s = df.loc[:, "$close"].xs(inst, level=0 if df.index.names[0] == "instrument" else 1)
        if s.index.nlevels > 1:
            s = s.droplevel(-1)
        rets = {}
        for y in range(2021, 2027):
            sy = s[s.index.year == y]
            if len(sy) > 5:
                rets[str(y)] = round(float(sy.iloc[-1] / sy.iloc[0] - 1), 4)
        out[inst] = rets
    print(f"[bench] {out}")
    return out


@app.function(volumes={str(VOL_ROOT): vol}, cpu=8, memory=24576, timeout=2 * 3600)
def independent_recheck():
    """终审独立复算：不用主管道配置/purge helper，手工复现当前 Batch C w09。

    独立实现仍必须遵守与生产相同的 20 交易日标签成熟边界；否则验证集末端
    会读取测试期价格参与 LightGBM early stopping，失去独立审计意义。
    """
    from bisect import bisect_left, bisect_right

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.data.dataset import DatasetH
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-recheck"},
        },
    )

    # ---- 独立读取交易日历并手工推导成熟边界（刻意不调用 purge_cfg_splits）----
    calendar = [
        line.strip()[:10] for line in (DATA_DIR / "calendars" / "day.txt").read_text().splitlines() if line.strip()
    ]
    if not calendar or calendar != sorted(set(calendar)):
        raise RuntimeError("invalid trading calendar in independent recheck")
    horizon = 20

    def _last_matured_before(next_start: str) -> str:
        first_next = bisect_left(calendar, next_start)
        candidate = first_next - horizon - 1
        if candidate < 0 or first_next >= len(calendar):
            raise RuntimeError(f"insufficient calendar before {next_start}")
        if candidate + horizon >= first_next:
            raise AssertionError("maturity boundary calculation failed")
        return calendar[candidate]

    raw_train_end = "2022-09-30"
    raw_valid_end = "2022-12-31"
    valid_start = "2022-10-01"
    test_start = "2023-01-01"
    # Bootstrap: predictions include the trading day before test_start so the
    # first backtest day (test_start) has a signal (TopkDropout uses shift=1).
    _ti = bisect_left(calendar, test_start)
    if _ti < 1:
        raise RuntimeError(f"no trading day before test_start {test_start}")
    signal_start = calendar[_ti - 1]
    train_end = min(raw_train_end, _last_matured_before(valid_start))
    valid_end = min(raw_valid_end, _last_matured_before(test_start))
    if bisect_right(calendar, train_end) - 1 + horizon >= bisect_left(calendar, valid_start):
        raise AssertionError("train labels leak into validation")
    if bisect_right(calendar, valid_end) - 1 + horizon >= bisect_left(calendar, test_start):
        raise AssertionError("validation labels leak into test")

    # ---- 手写当前 lgb158 YAML + Alpha158 默认处理器；不经过 _load_and_patch_cfg ----
    task = {
        "model": {
            "class": "LGBModel",
            "module_path": "qlib.contrib.model.gbdt",
            "kwargs": {
                "loss": "mse",
                "colsample_bytree": 0.9,
                "learning_rate": 0.1,
                "subsample": 0.9,
                "lambda_l1": 205.6999,
                "lambda_l2": 580.9768,
                "max_depth": 8,
                "num_leaves": 250,
                "num_threads": 20,
            },
        },
        "dataset": {
            "class": "DatasetH",
            "module_path": "qlib.data.dataset",
            "kwargs": {
                "handler": {
                    "class": "Alpha158",
                    "module_path": "qlib.contrib.data.handler",
                    "kwargs": {
                        "start_time": "2015-01-01",
                        "end_time": "2023-03-31",
                        "fit_start_time": "2016-01-01",
                        "fit_end_time": train_end,
                        "instruments": "csi1000",
                        "label": ["Ref($close, -20)/$close - 1"],
                        # Alpha158 类默认 infer 处理器（YAML 未指定 processors，生产走类默认；
                        # review 2026-10-05：[] 与生产不符——ProcessInf/Fillna 处理 inf/nan 的方式
                        # 会影响 LGB 输入，必须镜像）。fit_start/fit_end 由 Alpha158.__init__
                        # 的 check_transform_proc 自动注入。
                        "infer_processors": [
                            {"class": "ProcessInf", "kwargs": {}},
                            {"class": "ZScoreNorm", "kwargs": {}},
                            {"class": "Fillna", "kwargs": {}},
                        ],
                        "learn_processors": [
                            {"class": "DropnaLabel"},
                            {"class": "CSZScoreNorm", "kwargs": {"fields_group": "label"}},
                        ],
                    },
                },
                "segments": {
                    "train": ["2016-01-01", train_end],
                    "valid": [valid_start, valid_end],
                    "test": [signal_start, "2023-03-31"],
                },
            },
        },
    }
    model: Model = init_instance_by_config(task["model"], accept_types=Model)
    dataset: DatasetH = init_instance_by_config(task["dataset"], accept_types=DatasetH)
    model.fit(dataset)
    pred = model.predict(dataset)

    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    strategy = {
        "class": "TopkDropoutStrategy",
        "module_path": "qlib.contrib.strategy",
        "kwargs": {"signal": pred, "topk": 20, "n_drop": 2, "forbid_all_trade_at_limit": False},
    }
    pm, _ = normal_backtest(
        strategy=strategy,
        executor=executor,
        start_time=test_start,
        end_time="2023-03-31",
        account=100000000,
        benchmark="SH000852",
        exchange_kwargs=research_exchange(test_start, "2023-03-31", codes="csi1000"),
    )
    rep = pm["1day"][0]
    excess = rep["return"] - rep["bench"] - rep["cost"]
    protocol = "board_aware_open_bootstrap_v5_repro"
    result = {
        "protocol": protocol,
        "excess_total": round(float(excess.sum()), 4),
        "daily_mean": round(float(excess.mean()), 6),
        "n_days": int(len(excess)),
        "train_end": train_end,
        "valid_end": valid_end,
        "anchor_status": "unanchored_pending_batch_c_rerun",
    }

    # Never compare a board-aware run with the old scalar-limit anchor.  Once a
    # Batch C artifact is committed under the exact same protocol, the
    # independent implementation becomes fail-closed again automatically.
    import json as _json

    _artifact = Path("/root/qlib/results/batch_c/rolling5y_c1000_nd2.json")
    if _artifact.is_file():
        _stored = _json.loads(_artifact.read_text())
        if _stored.get("protocol") == protocol:
            _w09 = next((w for w in _stored.get("windows", []) if w.get("window") == "w09"), None)
            if _w09 is None:
                raise RuntimeError("board-aware Batch C artifact missing w09")
            expected_excess = float(_w09["excess_total"])
            diff = abs(result["excess_total"] - expected_excess)
            result["anchor_status"] = "matched" if diff < 0.005 else "diverged"
            result["anchor_excess_total"] = expected_excess
            result["anchor_diff"] = round(diff, 6)
            if diff >= 0.005:
                raise RuntimeError("independent recheck diverges from board-aware Batch C w09")
        else:
            print(
                f"[recheck] 存档协议={_stored.get('protocol')} 与当前 {protocol} 不同；"
                "不使用旧收益锚点，需重跑 Batch C 后重新建立独立复算锚点"
            )
    print(f"[recheck] 独立实现: {result}")
    return result


@app.function(volumes={str(VOL_ROOT): vol}, cpu=4, memory=8192, timeout=1800)
def verify_integrity(market: str = "csi500"):
    """资金安全复核（按池参数化；csi500 保持历史口径）：
    1) chenditc $change 是否近似"当日涨幅"（close/前收-1）；
    2) daily ranking 的保守审计过滤（TH_10=.095 / TH_20=.195 等）是否与 $change 口径一致；
    3) 最近 10 个交易日的过滤计数是否非空转。
    注意：这些 TH_* 是榜单/audit margin，不是 BoardAwareExchange 的成交涨跌停比例；
    回测执行使用精确 10/20/30/历史5% 比例并按 0.01 元价位计算涨跌停价。"""
    import numpy as np
    import pandas as pd

    import qlib
    from qlib.data import D

    _ensure_data()
    qlib.init(provider_uri=str(DATA_DIR), region="cn")
    end = _latest_trading_day()
    start = (pd.Timestamp(end) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")

    insts = D.instruments(market)
    inst_list = D.list_instruments(insts, start_time=start, end_time=end, as_list=True)
    print(f"[verify] {market} 区间内 {len(inst_list)} 只")

    df = D.features(
        inst_list, ["$close", "Ref($close,1)", "$change", "$open"], start_time=start, end_time=end, freq="day"
    )
    print(f"[verify] D.features 返回列: {list(df.columns)}")
    # 1) $change 定义验证
    chg_calc = df["$close"] / df["Ref($close,1)"] - 1
    merged = pd.concat([df["$change"], chg_calc.rename("calc")], axis=1).dropna()
    diff = (merged["$change"] - merged["calc"]).abs()
    print(
        f"[verify] $change vs close/prev_close-1：中位偏差={diff.median():.2e} "
        f"95分位={diff.quantile(0.95):.2e} 样本={len(merged)}"
    )
    if diff.quantile(0.95) < 1e-3:
        # 实测中位偏差 2.4e-5（复权/舍入噪声级别）；关键判据是下方逐日涨跌停计数 100% 一致
        print("[verify] ✅ $change 与 close/prev_close-1 一致，可用于 ranking/audit 过滤复核")
    else:
        print("[verify] ❌ $change 与当日涨幅不一致！ranking/audit 过滤口径需人工检查")

    # 2) 修复后的过滤口径 vs $change 口径（D.features index 为 (instrument, datetime)，按日期需 groupby level=1）
    limit_cnt_ref = (chg_calc.abs() >= limit_th).groupby(level=1).sum()
    limit_cnt_chg = (df["$change"].abs() >= limit_th).groupby(level=1).sum()
    cmp = pd.concat([limit_cnt_ref.rename("ref"), limit_cnt_chg.rename("change")], axis=1).fillna(0)
    print(f"[verify] 每日 |涨幅|≥{limit_th} 股票数（Ref口径 vs $change口径）：")
    print(cmp.to_string())
    agree = (cmp["ref"] == cmp["change"]).mean()
    print(f"[verify] 两口径逐日计数一致率={agree:.1%}")

    # 3) 另外验证日内振幅口径（旧错误逻辑）的误报规模
    amp = (df["$close"] / df["$open"] - 1).abs()
    amp_cnt = (amp >= limit_th).groupby(level=1).sum()
    cmp2 = pd.concat([cmp["change"], amp_cnt.rename("close_open误报")], axis=1).fillna(0)
    print("[verify] 正确口径 vs 旧错误口径（close/open 会误剔除日内大幅震荡但未涨停的股票）：")
    print(cmp2.to_string())


@app.function(volumes={str(VOL_ROOT): vol}, cpu=4, memory=8192, timeout=1800)
def debug_data():
    """诊断 chenditc features 存储格式 + 验证 QLib 能读出字段（动态取最新 5 个交易日）。"""
    import pandas as pd
    import qlib
    from qlib.data import D

    qlib.init(provider_uri=str(DATA_DIR), region="cn")
    # 1) features 下某股票的存储形态
    for name in ["sh600000", "sz000001"]:
        p = DATA_DIR / "features" / name
        print(f"[debug] {name}: is_dir={p.is_dir()}")
        if p.is_dir():
            files = list(p.iterdir())[:6]
            for f in files:
                print(f"   {f.name} size={f.stat().st_size}")
        else:
            print(f"   file size={p.stat().st_size}")
    # 2) QLib 实际读取（用最新交易日动态验证；$roe 等因子仅在 --build-fund 后存在，不在此验证）
    end = _latest_trading_day()
    start = (pd.Timestamp(end) - pd.Timedelta(days=7)).strftime("%Y-%m-%d")

    df = D.features(["SH600000"], ["$close", "$volume"], start_time=start, end_time=end, freq="day")
    print(f"[debug] D.features shape={df.shape} columns={list(df.columns)}")
    print(df.head().to_string())


@app.function(volumes={str(VOL_ROOT): vol}, cpu=4, memory=8192, timeout=1800)
def verify_universe(star: bool = True, chinext: bool = True, force: bool = False):
    """科创板+创业板自定义池验证（universe expansion 第一步，纯读不训练）：

    1. 从 Volume 数据的 instruments/all.txt 前缀过滤生成 star_chn.txt（fail-closed）
    2. 分板块报告池内股票数、上市区间、最新数据日
    3. 基准指数存在性扫描（SZ399006 创业板指 / SH000688 科创50 / SZ399102 创业板综）
    4. qlib 端到端读数验证（D.list_instruments + D.features 两条 688/300 样本）
    缺什么、少什么都会显式报告——这决定后续 batcha/b/c 能否在新池上跑。
    force=True 强制重下最新 chenditc 包（研究批 Volume 数据陈旧时用）。
    """
    import pandas as pd

    import qlib
    from qlib.data import D

    boards = tuple(b for b, on in (("star", star), ("chinext", chinext)) if on)
    if not boards:
        raise ValueError("至少选择一个板块")
    _ensure_data(force=force)
    all_txt = DATA_DIR / "instruments" / "all.txt"
    combined = "star_chn"  # 合并池（POOL_BOARDS 顺序的第一个；拆池文件仅用于判别实验）
    pool_txt = DATA_DIR / "instruments" / f"{combined}.txt"
    stats = build_custom_instruments(all_txt, pool_txt, boards=POOL_BOARDS[combined])
    print(f"[universe] 池文件已生成 {pool_txt}: {stats}")
    for pool_name, pool_boards in POOL_BOARDS.items():
        if pool_name == combined:
            continue
        p_txt = DATA_DIR / "instruments" / f"{pool_name}.txt"
        p_stats = build_custom_instruments(all_txt, p_txt, boards=pool_boards)
        print(f"[universe] 拆池文件 {p_txt}: {p_stats}")

    inst = pd.read_csv(pool_txt, sep="\t", header=None, names=["symbol", "start", "end"])
    cal_lines = (DATA_DIR / "calendars" / "day.txt").read_text().strip().splitlines()
    by_board: dict = {}
    for sym in inst["symbol"].unique():
        by_board.setdefault(sym[:2], []).append(sym)
    for sym, lst in sorted(by_board.items()):
        rows = inst[inst["symbol"].isin(lst)]
        print(
            f"[universe] {sym}* 共 {len(lst)} 只，最早上市 {rows['start'].min()}，"
            f"最新 span 止于 {rows['end'].max()}（数据日历止于 {cal_lines[-1]}）"
        )
    sample = inst["symbol"].drop_duplicates().tolist()
    print(f"[universe] 样本: {sample[:10]}")

    print("[universe] 基准指数存在性（features/<指数小写>/close.day.bin）:")
    for b in BENCH_CANDIDATES:
        p = DATA_DIR / "features" / b.lower() / "close.day.bin"
        values = None
        if p.is_file():
            try:
                values = _read_bin(p)[1]
            except Exception as e:  # pylint: disable=W0703
                print(f"[universe]   {b}: ⚠️ bin 不可读（{e}）")
        ok = values is not None and len(values) > 0
        print(f"[universe]   {b}: {'✅' if ok else '❌ 缺失/空'}")
        if ok:
            print(f"[universe]     最新 {values[-1]:.2f}，bar 数 {len(values)}")

    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-universe"},
        },
    )
    for pool_name in POOL_BOARDS:
        pool_inst = D.instruments(pool_name)
        listed = D.list_instruments(pool_inst, start_time="2024-01-01", end_time=cal_lines[-1], as_list=True)
        print(f"[universe] qlib D.list_instruments({pool_name}, 2024-01-01~{cal_lines[-1]}): {len(listed)} 只可交易")
        for sym in listed[:3]:
            df = D.features([sym], ["$close", "$volume"], start_time=cal_lines[-10], end_time=cal_lines[-1], freq="day")
            print(
                f"[universe]   {sym} 近10日读数: shape={df.shape}, 最新收盘 {df['$close'].iloc[-1] if len(df) else 'N/A'}"
            )
        if not listed:
            raise RuntimeError(f"{pool_name} 池在 2024 后无可交易记录——前缀过滤或数据范围有问题")
    for pool_name, bench in EW_BENCH.items():
        bp = DATA_DIR / "features" / bench.lower() / "close.day.bin"
        if bp.is_file():
            _, values = _read_bin(bp)
            print(f"[universe] 等权合成基准 {bench}({pool_name}) 已就绪: bar 数 {len(values)}，最新 {values[-1]:.4f}")
            if values[-1] <= 1.0:
                print(f"[universe] ⚠️ {bench} 收盘 ≤1（等权指数应随累积增长）——建议重跑 ::build_star_chn_bench")
        else:
            print(f"[universe] 等权合成基准 {bench}({pool_name}) 未构造——跑 ::build_star_chn_bench")
    vol.commit()
    return {"stats": stats, "n_listed_2024": len(listed), "calendar_end": cal_lines[-1]}


@app.function(volumes={str(VOL_ROOT): vol}, cpu=8, memory=32768, timeout=2 * 3600)
def build_star_chn_bench(which: str = "all"):
    """构造等权合成基准（写入 Volume，幂等覆盖）。

    动机：chenditc 只含中证系指数，无创业板指 SZ399006/科创50 SH000688——
    跨池基准（中证1000 等）会污染新池实验的超额归因。
    which: "all" = 三个池全建（默认）；或 "star_chn"/"chinext"/"star" 单池。
    口径与实现单一真源 = board_rules.build_ew_bench_files（生产 daily 路径复用同一函数，
    两侧不允许漂移）；数学核心 = board_rules.ew_index_matrix（有单测）。
    """
    from board_rules import build_ew_bench_files

    pools = tuple(EW_BENCH) if which == "all" else (which,)
    if any(p not in EW_BENCH for p in pools):
        raise ValueError(f"which 须为 all/{'/'.join(EW_BENCH)}: {which}")
    _ensure_data()
    out = {}
    for pool_name in pools:
        rep = build_ew_bench_files(DATA_DIR, pool_name)
        out[pool_name] = rep
        print(
            f"[bench] 合成等权基准 {rep['bench']}({pool_name}) 已写入: {rep['n_symbols']} 只成分"
            f"（缺 bin {rep['n_bins_missing']}），{rep['n_days_with_mean']}/{rep['n_cal']} 日有均值收益，"
            f"最新 {rep['latest']:.4f}"
        )
    vol.commit()
    return out


@app.function(volumes={str(VOL_ROOT): vol}, cpu=4, memory=8192, timeout=3600)
def prepare_data(force: bool = False, skip_health: bool = False):
    _ensure_data(force=force)
    if skip_health:
        # 研究批路径：健康检查为 5-10 分钟的全市场扫描，在 preemptible 容器上
        # 反复被平台抢占重启会耗尽 timeout；数据已就绪时训练回测不依赖它
        print("[data] skip_health=True，跳过健康检查（研究批路径）")
        vol.commit()
        return
    # 校验数据健康（对应 scripts/check_data_health.py 的核心调用）
    import subprocess

    r = subprocess.run(
        [
            "python",
            "/root/qlib/scripts/check_data_health.py",
            "check_data",
            "--qlib_dir",
            str(DATA_DIR),
        ],
        capture_output=True,
        text=True,
        cwd="/root/qlib",
    )
    print(r.stdout[-4000:])
    print(r.stderr[-2000:])
    if r.returncode != 0:
        raise RuntimeError(f"Data health subprocess failed: exit={r.returncode}")
    vol.commit()


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    gpu="A10G",
    timeout=4 * 3600,
)
def check_gpu():
    import torch

    import qlib

    print(f"qlib={getattr(qlib, '__version__', 'unknown')} file={qlib.__file__}")
    print(f"torch={torch.__version__} cuda_available={torch.cuda.is_available()}")
    if torch.cuda.is_available():
        print(f"gpu={torch.cuda.get_device_name(0)} capability={torch.cuda.get_device_capability(0)}")
    else:
        raise RuntimeError("A10G 未生效：torch.cuda.is_available() 为 False")


LGB_MODELS = {"lgb158", "lgb360"}


def _train_impl(
    model: str,
    smoke: bool,
    recent: bool,
    enhanced: bool,
    long_train: bool,
    fund: bool,
    label20: bool,
    rolling: bool,
    verify: bool,
    topk: int,
    experiment_name: str,
    market: str = None,
    nd: int = None,
):
    """train 共享实现（CPU/GPU 两个 wrapper 调用）。LGB 系模型无需 GPU。"""
    import qlib
    from qlib.model.trainer import task_train

    assert model in MODEL_CFG, f"model 须为 {list(MODEL_CFG)}"
    print(
        f"[train] {model} smoke={smoke} recent={recent} enhanced={enhanced} long_train={long_train} fund={fund} label20={label20} rolling={rolling} verify={verify} topk={topk}"
    )

    _ensure_data()
    cfg = _load_and_patch_cfg(
        MODEL_CFG[model],
        smoke=smoke,
        recent=recent,
        enhanced=enhanced,
        long_train=long_train,
        fund=fund,
        label20=label20,
        rolling=rolling,
        verify=verify,
        topk=topk,
        market=market,
        nd=nd,
    )
    print(f"[train] provider_uri={cfg['qlib_init']['provider_uri']} region={cfg['qlib_init']['region']}")

    qlib.init(**cfg["qlib_init"])
    recorder = task_train(cfg["task"], experiment_name=f"{experiment_name}-{model}")
    recorder.save_objects(config=cfg)
    print(f"[train] done recorder_id={recorder.info['id']} exp={experiment_name}-{model}")
    vol.commit()
    return {"recorder_id": recorder.info["id"], "model": model, "smoke": smoke}


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    gpu="A10G",
    timeout=4 * 3600,
)
def train(
    model: str = "gru",
    smoke: bool = True,
    recent: bool = False,
    enhanced: bool = False,
    long_train: bool = False,
    fund: bool = False,
    label20: bool = False,
    rolling: bool = False,
    verify: bool = False,
    topk: int = None,
    experiment_name: str = "qlib-cn-daily-a10g",
    market: str = None,
    nd: int = None,
):
    """GPU 版训练（GRU/ALSTM 等 RNN 模型）。"""
    import torch

    assert torch.cuda.is_available(), "GPU 未生效，先跑 check_gpu 排查 Image"
    return _train_impl(
        model, smoke, recent, enhanced, long_train, fund, label20, rolling, verify, topk, experiment_name, market, nd
    )


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=12 * 3600,
)
def train_cpu(
    model: str = "lgb158",
    smoke: bool = True,
    recent: bool = False,
    enhanced: bool = False,
    long_train: bool = False,
    fund: bool = False,
    label20: bool = False,
    rolling: bool = False,
    verify: bool = False,
    topk: int = None,
    experiment_name: str = "qlib-cn-daily-a10g",
    market: str = None,
    nd: int = None,
):
    """CPU 版训练（LGB/XGB/Linear 等非 GPU 模型），不挂载 GPU，避免浪费。"""
    assert model in LGB_MODELS, f"train_cpu 仅用于 CPU 模型 {LGB_MODELS}，{model} 请用 train"
    return _train_impl(
        model, smoke, recent, enhanced, long_train, fund, label20, rolling, verify, topk, experiment_name, market, nd
    )


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=8,
    memory=16384,
    timeout=7200,
)
def build_fund_factors(market: str = "csi500", start_year: int = 2021, max_stocks: int = None):
    """akshare 拉财报+估值 → 追加写入 QLib bin（features/{symbol}/{field}.day.bin）。

    字段（每日向前填充）：
      pe_ttm / pb        —— 日频估值（akshare stock_zh_valuation_baidu）
      roe / gross_margin / rev_growth / profit_growth —— 季度财报
      （akshare stock_financial_analysis_indicator，报告期+4个月近似披露延迟后生效）
    """
    import bisect
    from concurrent.futures import ThreadPoolExecutor

    import akshare as ak
    import numpy as np
    import pandas as pd

    _ensure_data()
    cal = [pd.Timestamp(x) for x in pd.read_csv(DATA_DIR / "calendars" / "day.txt", header=None)[0]]
    inst = pd.read_csv(
        DATA_DIR / "instruments" / f"{market}.txt", sep="\t", header=None, names=["symbol", "start", "end"]
    )
    symbols = inst["symbol"].unique().tolist()  # instruments 文件是成分变更区间记录（每股票多行），需去重
    if max_stocks is not None:
        symbols = symbols[:max_stocks]
    print(f"[fund] {market} 共 {len(symbols)} 只，唯一 {len(set(symbols))} 只，前8只: {symbols[:8]}，开始拉取...")

    FUND_COLS = ["roe", "gross_margin", "rev_growth", "profit_growth", "pe_ttm", "pb"]

    fail_cnt = {"fin": 0, "pe": 0, "pb": 0}

    def fetch_one(sym: str):
        code = sym[2:]
        df = pd.DataFrame()
        try:
            # start_year 必须传字符串（akshare 内部会 .isdigit()）
            fin = ak.stock_financial_analysis_indicator(symbol=code, start_year=str(start_year))
            fin = fin[["日期", "净资产收益率(%)", "销售毛利率(%)", "主营业务收入增长率(%)", "净利润增长率(%)"]].rename(
                columns={
                    "日期": "date",
                    "净资产收益率(%)": "roe",
                    "销售毛利率(%)": "gross_margin",
                    "主营业务收入增长率(%)": "rev_growth",
                    "净利润增长率(%)": "profit_growth",
                }
            )
            fin["date"] = pd.to_datetime(fin["date"]) + pd.DateOffset(months=4)  # 近似披露延迟
            df = fin
        except Exception:
            fail_cnt["fin"] += 1
        for indicator, col in [("市盈率(TTM)", "pe_ttm"), ("市净率", "pb")]:
            try:
                v = ak.stock_zh_valuation_baidu(symbol=code, indicator=indicator, period="全部")
                v = v[["date", "value"]].rename(columns={"value": col})
                v["date"] = pd.to_datetime(v["date"])
                df = pd.concat([df, v[[col, "date"]]], ignore_index=True) if not df.empty else v[[col, "date"]]
            except Exception:
                fail_cnt["pe" if col == "pe_ttm" else "pb"] += 1
        return sym, df

    all_rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_one, sym): sym for sym in symbols}
        from concurrent.futures import as_completed

        print(f"[fund] futs 数量: {len(futs)}")
        for i, fut in enumerate(as_completed(futs)):
            try:
                sym, df = fut.result(timeout=120)
            except Exception:
                continue
            if not df.empty:
                df = df.assign(symbol=sym)  # 用返回的 sym，不依赖 dict 查表
                all_rows.append(df)
            if (i + 1) % 50 == 0:
                print(f"[fund] 已处理 {i + 1}/{len(symbols)}")
    print(
        f"[fund] 拉取完成：{len(all_rows)} 只有数据；失败 财报={fail_cnt['fin']} 市盈率={fail_cnt['pe']} 市净率={fail_cnt['pb']}"
    )
    if not all_rows:
        raise RuntimeError("全部股票拉取失败，请检查 akshare 接口")
    df_all = pd.concat(all_rows, ignore_index=True)
    df_all["date"] = pd.to_datetime(df_all["date"])
    print(
        f"[fund] df_all: 行数={len(df_all)} symbol唯一数={df_all['symbol'].nunique()} "
        f"NaN数={df_all['symbol'].isna().sum()} "
        f"样例={list(df_all['symbol'].dropna().unique()[:8])}"
    )
    cal_np = np.array(cal, dtype="datetime64[ns]")
    dumped = 0
    # 清理上一版 bug 写出的无前缀目录（如 600004）
    for p in (DATA_DIR / "features").iterdir():
        if p.is_dir() and len(p.name) == 6 and p.name.isdigit():
            import shutil

            shutil.rmtree(p)
            print(f"[fund] 清理旧错误目录 {p.name}")
    n_stocks = 0
    for sym, sub in df_all.groupby("symbol"):
        code = sym.lower()  # QLib 目录约定：sh600000（与 chenditc 一致）
        sub = sub.set_index("date")
        series_map = {col: sub[col].dropna() for col in FUND_COLS if col in sub.columns}
        if not series_map:
            print(f"[fund] {sym} 无有效因子列: {list(sub.columns)} 行数={len(sub)}")
            continue
        n_stocks += 1
        feat_dir = DATA_DIR / "features" / code
        feat_dir.mkdir(parents=True, exist_ok=True)
        for col, s in series_map.items():
            # 生效日对齐到 >= 该日期的第一个交易日；超出日历末尾的丢弃
            s = s.sort_index()
            s = s[s.index <= cal[-1]]
            eff_idx = [bisect.bisect_left(cal_np, np.datetime64(t)) for t in s.index]
            s.index = pd.DatetimeIndex([cal[i] for i in eff_idx])
            # 在日历上向前填充
            s = s[~s.index.duplicated(keep="first")].reindex(cal).ffill().dropna()
            if s.empty:
                continue
            start_idx = bisect.bisect_left(cal_np, np.datetime64(s.index[0]))
            arr = np.hstack([start_idx, s.values.astype(np.float32)])
            (feat_dir / f"{col}.day.bin").write_bytes(arr.astype("<f").tobytes())
            dumped += 1
    print(f"[fund] dump 完成：{dumped} 个字段文件，{n_stocks} 只股票，写入 {DATA_DIR}/features")
    vol.commit()
    return {"fields_dumped": dumped, "stocks": n_stocks}


def _save_and_commit_signal(res: dict):
    """每日信号落地本地 quant/data/signals/ 并 git 提交推送（paper trading 留痕）。
    容错：git 不可用/推送失败时仅警告，不阻断主流程。"""
    import subprocess
    from datetime import datetime

    market = res.get("market", "csi1000")
    fallback = (
        f"signals/{res['date']}_top{res['topk']}_lgb158.csv"
        if market == "csi1000"
        else f"signals/{res['date']}_top{res['topk']}_lgb158_{market}.csv"
    )
    fname = Path(res.get("csv", fallback)).name
    local_dir = Path(__file__).resolve().parents[3] / "quant" / "data" / "signals"
    local_dir.mkdir(parents=True, exist_ok=True)
    local_path = local_dir / fname
    local_path.write_text(res["csv_content"])
    print(f"[signal] 已取回本地: {local_path}")

    repo = Path(__file__).resolve().parents[3]
    if not (repo / ".git").exists():
        print("[signal] 非 git 仓库，跳过提交")
        return
    try:
        subprocess.run(["git", "add", str(local_path.relative_to(repo))], cwd=repo, check=True)
        # 同日重跑（数据未更新）时信号无变化，git commit 会因 nothing-to-commit 失败——优雅跳过
        diff = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo)
        if diff.returncode != 0:
            subprocess.run(
                [
                    "git",
                    "commit",
                    "-q",
                    "-m",
                    f"chore(signal): paper-trading record {fname} ({datetime.now():%Y-%m-%d %H:%M})",
                ],
                cwd=repo,
                check=True,
            )
        else:
            print("[signal] 信号与上次一致（同日重跑/数据未更新），无需重复提交")
            return
        msg = f"signal: {fname.replace('_top20_lgb158.csv','')} daily top20 ({market})"
        r = subprocess.run(["git", "push", "fork", "main"], cwd=repo, capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            print(f"[signal] 已提交并推送 GitHub: {msg}")
        else:
            print(f"[signal] ⚠️ 推送失败（本地提交已保存）: {r.stderr.strip()[:120]}")
    except Exception as e:
        print(f"[signal] ⚠️ git 操作失败（信号文件已保存本地）: {e}")


def _board_listing_dates(provider_uri, symbols) -> dict:
    """从 instruments/all.txt 取各 symbol 的上市日（首个 span 的 start），仅取需要的行。

    用于"新股前 5 交易日无涨跌停"豁免。all.txt 不可读时返回空 dict 并告警——
    缺 listing 只会让豁免失效（保守方向：可能多剔除，不会放行不可交易信号），
    不得让每日信号崩溃。
    """
    import pandas as pd

    try:
        inst = pd.read_csv(
            Path(provider_uri) / "instruments" / "all.txt",
            sep="\t",
            header=None,
            names=["symbol", "start", "end"],
            usecols=[0, 1],
        )
    except Exception as e:  # pylint: disable=W0703
        print(f"[signal] ⚠️ all.txt 不可读，新股无涨跌停豁免失效（仅保守阈值剔除）: {e}")
        return {}
    inst["symbol"] = inst["symbol"].str.upper()
    wanted = {str(s).upper() for s in symbols}
    sub = inst[inst["symbol"].isin(wanted)]
    if sub.empty:
        return {}
    return sub.groupby("symbol")["start"].min().to_dict()


def _paper_state_path(market: str, lineage: str = "canonical") -> Path:
    """Return the persistent paper-state path for one explicit lineage."""
    if not lineage or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for ch in lineage):
        raise ValueError(f"invalid paper lineage: {lineage!r}")
    state_key = market if lineage == "canonical" else f"{market}__{lineage}"
    return VOL_ROOT / "paper_portfolio" / f"{state_key}.json"


def _paper_execution_context(data_dir, market, calendar, asof, *, lineage="canonical"):
    from paper_execution_context import build_paper_execution_context

    return build_paper_execution_context(
        data_dir,
        market,
        calendar,
        asof,
        lineage=lineage,
        state_path=_paper_state_path(market, lineage),
        listing_dates_fn=_board_listing_dates,
    )


def _reload_volume_strict(attempts: int = 3) -> None:
    """Reload the Volume or fail closed (R02).

    ``vol.reload()`` failures used to be swallowed with ``except Exception:
    pass``; a stale volume view could then silently advance a paper account
    from an outdated state.  A failed reload must block account advancement.
    """
    import time as _time

    last = None
    for attempt in range(attempts):
        try:
            vol.reload()
            return
        except Exception as exc:  # pylint: disable=W0703
            last = exc
            _time.sleep(2 * (attempt + 1))
    raise RuntimeError(
        f"volume reload failed; refusing to advance paper state: {type(last).__name__}: {last}"
    ) from last


def _apply_paper_portfolio(
    res: dict,
    usage_date: str,
    topk: int,
    nd: int,
    *,
    lineage: str = "canonical",
    verified_calendar=None,
    ranking_only: bool = False,
    name_snapshots=None,
) -> dict:
    """Propose the next persistent paper state without committing it.

    Cron publishes the immutable artifact first and only then writes state to
    the Modal Volume, preventing a failed GitHub push from advancing the
    account lineage.
    """
    import artifact_io as _json
    from paper_portfolio import PaperPortfolio
    from portfolio_diagnostics import portfolio_diagnostics
    from csi1000_mvp_contract import (
        REFERENCE_ST_POLICY,
        VERIFIED_ST_POLICY,
        require_reference_preopen,
    )

    market = res["market"]
    state_path = _paper_state_path(market, lineage)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    _reload_volume_strict()

    if state_path.exists():
        pp = PaperPortfolio.load(state_path)
        if pp.topk != topk or pp.nd != nd:
            raise RuntimeError(
                f"paper portfolio config drift for {market}: state topk/nd={pp.topk}/{pp.nd}, " f"requested={topk}/{nd}"
            )
    else:
        from csi1000_production_config import PAPER_INITIAL_CASH

        pp = PaperPortfolio(topk=topk, nd=nd, initial_cash=PAPER_INITIAL_CASH)

    if ranking_only and (
        pp.pending_signal is None
        or pp.pending_signal["signal_date"] > res["date"]
        or pp.pending_signal["execution_date"] <= res["date"]
        or pp.pending_signal["execution_date"] >= usage_date
    ):
        raise RuntimeError("ranking-only override requires an existing frozen pending order awaiting execution data")
    if ranking_only:
        pending = pp.pending_signal
        following = sorted(day for day in (verified_calendar or ()) if day > pending["signal_date"])
        if (
            pending["signal_date"] not in (verified_calendar or ())
            or not following
            or following[0] != pending["execution_date"]
        ):
            raise RuntimeError("frozen pending order does not satisfy the verified T+1 calendar")

    execution_report = None
    if pp.history and pp.history[-1].get("date") == res["date"]:
        # Same-day rerun after a successful prior publication/state commit:
        # reproduce the immutable artifact byte-for-byte from persisted history.
        execution_report = pp.history[-1]
    ctx = res.get("paper_context") or {}
    awaiting_execution_data = False
    if pp.pending_signal is not None:
        pending_date = pp.pending_signal["execution_date"]
        if pending_date > res["date"]:
            # The ranking publication gate permits a one-session stale provider.
            # In that case the prior order's execution bar is not available yet:
            # keep the old pending order unchanged and do not invent a new one.
            awaiting_execution_data = True
        else:
            if ctx.get("status") != "ready" or ctx.get("execution_date") != pending_date:
                raise RuntimeError(
                    f"paper execution context unavailable for {market} {pending_date}: {ctx.get('status')}"
                )
            if ctx.get("execution_st_policy") != (pp.pending_signal.get("metadata") or {}).get("execution_st_policy"):
                raise RuntimeError("paper execution ST policy drift across provider refresh")
            execution_report = pp.execute_pending(
                pending_date,
                ctx.get("open_prices", {}),
                buy_tradable=ctx.get("buy_tradable", {}),
                sell_tradable=ctx.get("sell_tradable", {}),
                close_prices=ctx.get("close_prices", {}),
                factors=ctx.get("factors", {}),
                strict_valuation=pending_date >= "2026-10-12",
                confirmed_halts=set(ctx.get("confirmed_halts", [])),
                halt_evidence=ctx.get("halt_evidence", {}),
            )

    planned = None
    st_risk = None
    if awaiting_execution_data:
        p = pp.pending_signal
        planned = {
            "signal_date": p["signal_date"],
            "execution_date": p["execution_date"],
            "sell": p.get("planned_sell", []),
            "buy": p.get("planned_buy", []),
            "status": "awaiting_execution_data",
        }
    elif pp.pending_signal is None:
        # Try verified ST first. Only a genuine transport outage permits the
        # explicit reference-mode fallback; bad schemas/empty source still fail.
        # Both paths require a real same-day preopen decision, never backdating.
        require_reference_preopen(usage_date, signal_data_date=res["date"])
        instruments = sorted(set(pp.positions).union(s for s, _ in res["ranking_full"]))
        st_risk = _current_st_risk_snapshot(instruments, name_snapshots=name_snapshots)
        if st_risk["status"] == "SOURCE_SNAPSHOT_AVAILABLE":
            st_risk["date"] = usage_date
            st_risk["signal_data_date"] = res["date"]
            policy = VERIFIED_ST_POLICY
            frozen_st = {
                "date": usage_date,
                "signal_data_date": res["date"],
                "status": st_risk["status"],
                "source": st_risk["source"],
                "fetched_at_cst": st_risk["fetched_at_cst"],
                "source_row_count": st_risk["source_row_count"],
                "st_symbols": st_risk["top20_st"],
            }
        elif st_risk.get("failure_kind") == "TRANSPORT":
            policy = REFERENCE_ST_POLICY
            frozen_st = None  # never invent a successful/empty ST source
            st_risk = {
                "status": "NOT_CHECKED_REFERENCE_ONLY",
                "date": usage_date,
                "source": st_risk.get("source", "akshare.stock_zh_a_st_em"),
                "scope": "transport outage; reference paper without ST restrictions",
                "failure_kind": "TRANSPORT",
                "detail": st_risk.get("detail", "ST_SOURCE_UNAVAILABLE")[:180],
                "top20_st": None,
                "top20_st_count": None,
                "selection_filter_applied": False,
                "tradeability_certified": False,
            }
            print(f"[risk] ST transport failed; reference-only paper mode for {usage_date}")
        else:
            raise RuntimeError(
                "ST response invalid; refusing to bypass risk source: "
                f"{st_risk.get('detail', 'SOURCE_INVALID_RESPONSE')}"
            )
        plan_created_at = require_reference_preopen(usage_date, signal_data_date=res["date"])
        planned = pp.plan_signal(
            signal_date=res["date"],
            execution_date=usage_date,
            ranking=[tuple(x) for x in res["ranking_full"]],
            metadata={
                "market": market,
                "model_fit_asof": res["model_fit_asof"],
                "train_end": res["train_end"],
                "valid_end": res["valid_end"],
                "topk": topk,
                "nd": nd,
                "paper_lineage": lineage,
                "production_lineage": res.get("production_lineage"),
                "execution_st_policy": policy,
                "reference_plan_created_at_cst": plan_created_at,
                "execution_st_snapshot": frozen_st,
            },
        )
    else:
        # Same-day reruns are idempotent.  Any other unresolved order lineage
        # blocks a new plan rather than silently overwriting state.
        p = pp.pending_signal
        if p["execution_date"] != usage_date or p["signal_date"] != res["date"]:
            raise RuntimeError(
                f"unresolved paper signal for {market}: {p['signal_date']}->{p['execution_date']}; "
                f"refusing new {res['date']}->{usage_date}"
            )
        planned = {
            "signal_date": p["signal_date"],
            "execution_date": p["execution_date"],
            "sell": p.get("planned_sell", []),
            "buy": p.get("planned_buy", []),
        }

    if usage_date >= "2026-10-12" and not verified_calendar:
        raise RuntimeError("independent exchange trading calendar must be captured for public paper")
    if st_risk is None:
        # An unchanged pending uses the originally frozen ST evidence; never
        # query today's list to retroactively annotate yesterday's order.
        prior = (pp.pending_signal or {}).get("metadata") or {}
        snapshot = prior.get("execution_st_snapshot") or {}
        if prior.get("execution_st_policy") == VERIFIED_ST_POLICY and (
            snapshot.get("status") == "SOURCE_SNAPSHOT_AVAILABLE"
        ):
            matches = snapshot.get("st_symbols", [])
            st_risk = {
                "status": "SOURCE_SNAPSHOT_AVAILABLE",
                "date": snapshot.get("date"),
                "signal_data_date": snapshot.get("signal_data_date"),
                "source": snapshot.get("source"),
                "source_row_count": snapshot.get("source_row_count"),
                "scope": "frozen preopen pending",
                "fetched_at_cst": snapshot.get("fetched_at_cst"),
                "top20_st": matches,
                "top20_st_count": len(matches),
                "selection_filter_applied": False,
                "tradeability_certified": False,
            }
        elif prior.get("execution_st_policy") == REFERENCE_ST_POLICY:
            st_risk = {
                "status": "NOT_CHECKED_REFERENCE_ONLY",
                "source": "PRIOR_PENDING",
                "date": pp.pending_signal["execution_date"],
                "failure_kind": "TRANSPORT",
                "scope": "prior reference-only pending",
                "top20_st": None,
                "top20_st_count": None,
                "selection_filter_applied": False,
                "tradeability_certified": False,
            }
        else:
            raise RuntimeError("missing explicit frozen ST policy in pending paper state")
    calendar_dates = sorted(str(d) for d in (verified_calendar or ()) if "2026-10-12" <= str(d) <= usage_date)
    artifact = {
        "state_version": 2,
        "trading_calendar": (
            {
                "source": "akshare.tool_trade_date_hist_sina",
                "through": usage_date,
                "dates": calendar_dates,
            }
            if verified_calendar
            else None
        ),
        "market": market,
        "paper_lineage": lineage,
        "production_lineage": res.get("production_lineage"),
        "execution_st_policy": (
            (pp.pending_signal or {}).get("metadata") or (execution_report or {}).get("metadata") or {}
        ).get("execution_st_policy"),
        "signal_data_date": res["date"],
        "usage_date": usage_date,
        "execution_report": execution_report,
        "pending_orders": planned,
        "cash": round(pp.cash, 2),
        "n_positions": len(pp.positions),
        "positions": pp.positions,
        "portfolio_risk": portfolio_diagnostics(
            pp.cash,
            pp.positions,
            calendar=sorted(verified_calendar or ()),
            data_date=res["date"],
            model_fit_asof=res["model_fit_asof"],
            last_execution_date=pp.last_execution_date,
            report=execution_report,
        ),
        "model_fit_asof": res["model_fit_asof"],
        "training_contract": res.get("training_contract"),
        "provider_calendar_end": (res.get("provider_identity") or {}).get("calendar_end"),
        "note": (
            "Orders are planned before the execution-day open and settled on a later "
            "data refresh using the recorded open. If provider data is stale, the prior "
            "pending order remains frozen and no new paper order is invented."
        ),
    }
    return {
        "artifact": artifact,
        "risk_st": st_risk,
        "artifact_json": _json.dumps(artifact, ensure_ascii=False, indent=2) + "\n",
        "state_path": str(state_path),
        "state_json": _json.dumps(pp.to_dict(), ensure_ascii=False, indent=2) + "\n",
    }


def _daily_impl(
    model: str,
    topk: int,
    predict_date: str,
    enhanced: bool,
    long_train: bool,
    fund: bool,
    label20: bool,
    market: str = None,
    nd: int = None,
):
    """每日信号共享实现（CPU/GPU 两个 wrapper 调用）。LGB 系模型无需 GPU。"""
    import pandas as pd

    import qlib
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    assert model in MODEL_CFG, f"model 须为 {list(MODEL_CFG)}"
    _ensure_data()
    cfg = _load_and_patch_cfg(
        MODEL_CFG[model],
        smoke=False,
        recent=True,
        enhanced=enhanced,
        long_train=long_train,
        fund=fund,
        label20=label20,
        market=market,
        nd=nd,
    )
    qlib.init(**cfg["qlib_init"])
    task = cfg["task"]

    model_obj = init_instance_by_config(task["model"], accept_types=Model)
    dataset = init_instance_by_config(task["dataset"], accept_types=Dataset)
    model_obj.fit(dataset)

    pred = model_obj.predict(dataset)
    if predict_date is None:
        predict_date = pred.index.get_level_values(0).max()
    day = pred.loc[predict_date].dropna()
    top = day.sort_values(ascending=False).head(topk)

    # 排名 CSV 的保守过滤：使用 board_rules.TH_* 审计 margin（例如 9.5%/19.5%），
    # 仅用于避免展示接近涨跌停的候选；真正的成交可交易性由 BoardAwareExchange / paper masks 判定。
    from qlib.data import D

    day_df = D.features(
        [str(x) for x in day.index],
        ["$close", "Ref($close,1)"],
        start_time=predict_date,
        end_time=predict_date,
        freq="day",
    )
    if len(day_df) > 0 and ("Ref($close,1)" in day_df.columns):
        day_ret = (day_df["$close"] / day_df["Ref($close,1)"] - 1).dropna()
        listing_dates = _board_listing_dates(cfg["qlib_init"]["provider_uri"], day.index)
        limited = board_aware_limited(day_ret, str(predict_date)[:10], listing_dates=listing_dates)
        # D.features 返回 (instrument, datetime) 双层 index，day.index 是 instrument 单层：
        # board_aware_limited 返回 instrument 层集合；否则永远匹配不上（过滤静默失效）
        tradable = day.index[~day.index.isin(limited)]
        n_removed = len(day) - len(tradable)
        day = day.loc[tradable]
        top = day.sort_values(ascending=False).head(topk)
        print(f"[signal] 已剔除 {n_removed} 只涨/跌停股")

    horizon = "未来20日" if label20 else "未来2日"
    print(f"[signal] {predict_date} top{topk}（分数={horizon}收益率预测，越高越看好）:")
    for rank, (inst, score) in enumerate(top.items(), 1):
        print(f"  {rank:>2}. {inst}  score={score:.4f}")

    out = VOL_ROOT / "signals"
    out.mkdir(parents=True, exist_ok=True)
    # 池名进文件名，避免多池研究信号（csi300/500/1000/star_chn）互相覆盖
    pool_tag = f"_{market}" if market else ""
    csv = out / f"{str(predict_date)[:10]}_top{topk}_{model}{pool_tag}.csv"
    pd.DataFrame({"rank": range(1, len(top) + 1), "instrument": top.index, "score": top.values}).to_csv(
        csv, index=False
    )
    print(f"[signal] 已保存 {csv}")
    csv_content = csv.read_text()
    vol.commit()
    return {"date": str(predict_date), "topk": topk, "csv": str(csv), "n_stocks": len(top), "csv_content": csv_content}


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    gpu="A10G",
    timeout=8 * 3600,
)
def daily_signal(
    model: str = "gru",
    topk: int = 50,
    predict_date: str = None,
    enhanced: bool = False,
    long_train: bool = False,
    fund: bool = False,
    label20: bool = False,
    market: str = None,
    nd: int = None,
):
    """GPU 版每日信号（GRU/ALSTM 等 RNN 模型）。"""
    import torch

    assert torch.cuda.is_available(), "GPU 未生效，先跑 check_gpu 排查 Image"
    return _daily_impl(model, topk, predict_date, enhanced, long_train, fund, label20, market, nd)


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=12 * 3600,
)
def daily_signal_cpu(
    model: str = "lgb158",
    topk: int = 50,
    predict_date: str = None,
    enhanced: bool = False,
    long_train: bool = False,
    fund: bool = False,
    label20: bool = False,
    market: str = None,
    nd: int = None,
):
    """CPU 版每日信号（LGB 等非 GPU 模型），不挂载 GPU，避免浪费。"""
    assert model in LGB_MODELS, f"daily_signal_cpu 仅用于 CPU 模型 {LGB_MODELS}，{model} 请用 daily_signal"
    return _daily_impl(model, topk, predict_date, enhanced, long_train, fund, label20, market, nd)


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    gpu="A10G",
    timeout=12 * 3600,
)
def train_ensemble(topk: int = 50, n_drop: int = 2):
    """三模型集成：LGB + GRU + ALSTM 各自训练（Alpha158 + 20日标签 + long_train），
    预测分数 z-score 标准化后平均，作为信号跑回测（TopkDropout，每日微调）。"""
    import numpy as np
    import pandas as pd

    import qlib
    import torch
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    assert torch.cuda.is_available(), "GPU 未生效"
    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-ensemble"},
        },
    )

    preds = {}
    for name, yaml_key in [("lgb", "lgb158"), ("gru", "gru"), ("alstm", "alstm")]:
        # enhanced=True 统一 csi500 股票池（GRU/ALSTM yaml 默认 csi300）
        cfg = _load_and_patch_cfg(
            MODEL_CFG[yaml_key], smoke=False, recent=True, long_train=True, label20=True, enhanced=True
        )
        print(f"[ens] 训练 {name} (market=csi500) ...")
        model = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
        dataset = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        model.fit(dataset)
        p = model.predict(dataset)
        # 归一化 index：确保第 0 层是 datetime（与 LGB/GRU 顺序可能不同）
        if isinstance(p.index, pd.MultiIndex) and not pd.api.types.is_datetime64_any_dtype(p.index.levels[0]):
            p = p.swaplevel()
        p.index = p.index.set_names(["datetime", "instrument"])
        p = (p - p.mean()) / p.std()
        preds[name] = p
        print(
            f"[ens] {name} pred 覆盖 {p.index.get_level_values(0).min()} ~ {p.index.get_level_values(0).max()} 共 {len(p)} 行"
        )

    # 对齐到共同 index（取三个 pred 的交集日期），分数平均
    common_idx = preds["lgb"].index
    for name, p in preds.items():
        common_idx = common_idx.intersection(p.index)
    ens = pd.concat({k: v.reindex(common_idx) for k, v in preds.items()}, axis=1).mean(axis=1)
    ens = ens.sort_index()
    print(f"[ens] 集成信号：{len(ens)} 行，{ens.index.get_level_values(0).nunique()} 个交易日")

    # 回测（TopkDropout 每日微调，与 20 日标签最优配置一致）
    bt = {
        "start_time": "2026-01-01",
        "end_time": _latest_trading_day(),
        "account": 100000000,
        "benchmark": "SH000905",
        "exchange_kwargs": research_exchange("2026-01-01", _latest_trading_day(), codes="csi500"),
    }
    strategy = {
        "class": "TopkDropoutStrategy",
        "module_path": "qlib.contrib.strategy",
        "kwargs": {"signal": ens, "topk": topk, "n_drop": n_drop, "forbid_all_trade_at_limit": False},
    }
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    portfolio_metric_dict, indicator_dict = normal_backtest(strategy=strategy, executor=executor, **bt)
    for _freq, (report, _pos) in portfolio_metric_dict.items():
        print(f"[ens] === {_freq} 回测结果 ===")
        print(f"[ens] 策略收益:\n{risk_analysis(report['return']).to_string()}")
        print(f"[ens] 无成本超额:\n{risk_analysis(report['return'] - report['bench']).to_string()}")
        print(f"[ens] 有成本超额:\n{risk_analysis(report['return'] - report['bench'] - report['cost']).to_string()}")
    ens.name = "ensemble_signal"
    out = VOL_ROOT / "signals"
    out.mkdir(parents=True, exist_ok=True)
    latest = ens.index.get_level_values(0).max()
    day = ens.loc[latest].dropna().sort_values(ascending=False).head(topk)
    csv = out / f"{str(latest)[:10]}_top{topk}_ensemble.csv"
    pd.DataFrame({"rank": range(1, len(day) + 1), "instrument": day.index, "score": day.values}).to_csv(
        csv, index=False
    )
    print(f"[ens] 最新信号 {latest} top{topk} 已保存 {csv}")
    vol.commit()
    return {"signal_rows": len(ens), "latest_date": str(latest), "csv": str(csv)}


LGB_PARAM_SPACE = {
    "learning_rate": [0.02, 0.05, 0.08, 0.12],
    "num_leaves": [50, 100, 200, 300],
    "max_depth": [4, 6, 8, 10],
    "colsample_bytree": [0.6, 0.8, 1.0],
    "subsample": [0.7, 0.9, 1.0],
    "lambda_l1": [0.0, 10.0, 100.0],
    "lambda_l2": [0.0, 10.0, 100.0],
}


TUNE_WORKERS = 4  # 普通 modal run 模式（本地保持连接驱动 map），4 并发稳妥可控


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=16,
    memory=16384,
    timeout=2 * 3600,
    max_containers=TUNE_WORKERS,
)
def tune_one(params: dict, horizon: int = 20):
    """给定一组 LGB 超参，训练生产候选（Alpha158 + 20日标签 + csi1000 + long_train）。
    仅在 purge 后的 valid 段比较扣费后组合超额，Rank IC 作为诊断；test 不参与选参。
    供 --tune 并行搜索使用。LGB 是 CPU 模型，无需 GPU；max_containers=TUNE_WORKERS 限制并行数。
    容器会被 map 复用（一组容器跑多组参数），因此 init 用 skip_if_reg 防重复注册，
    Rank IC 用 dataset.prepare(DK_L) 拿 label——与 LGB 训练同路径；
    不要用 D.features（容器 fork 后会触发 LocalDatasetProvider 的
    inst_processors 参数冲突 TypeError）。"""
    import numpy as np
    import pandas as pd

    import qlib
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    if horizon != 20:
        raise ValueError("Production hyperparameter tuning is restricted to the 20-day Alpha158 target")
    _ensure_data()
    cfg = _load_and_patch_cfg(
        MODEL_CFG["lgb158"], smoke=False, recent=True, long_train=True, label20=True, market="csi1000", topk=20, nd=2
    )
    cfg["task"]["model"]["kwargs"].update(params)
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        skip_if_reg=True,
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-tune"},
        },
    )
    model = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
    dataset = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
    model.fit(dataset)
    pred = model.predict(dataset, segment="valid")
    if pred.empty:
        raise RuntimeError("Empty validation predictions in hyperparameter search")
    # 用 dataset.prepare 拿 label（与 LGB 训练同路径 DK_L，可靠）；不要用 D.features——
    # 容器 fork 后会触发 LocalDatasetProvider 的 inst_processors 参数冲突 TypeError
    from qlib.data.dataset.handler import DataHandlerLP

    label_df = dataset.prepare("valid", col_set=["feature", "label"], data_key=DataHandlerLP.DK_L)
    if isinstance(label_df, pd.DataFrame) and "label" in label_df.columns:
        label = label_df["label"]
        if isinstance(label, pd.DataFrame):
            label = label.iloc[:, 0]
    else:
        label = label_df.iloc[:, -1]
    df = pd.concat([pred.rename("pred"), label.rename("label")], axis=1).dropna()
    ic = df.groupby(level=0).apply(lambda g: g["pred"].rank().corr(g["label"].rank()) if len(g) > 10 else np.nan)
    rank_ic = float(ic.dropna().mean())
    # Portfolio objective must match the actual daily strategy, not merely IC.
    # Backtest ONLY on validation dates; test remains untouched for evaluation.
    from qlib.backtest import backtest as normal_backtest

    strategy = {
        "class": "TopkDropoutStrategy",
        "module_path": "qlib.contrib.strategy",
        "kwargs": {"signal": pred, "topk": 20, "n_drop": 2, "forbid_all_trade_at_limit": False},
    }
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    valid_start, valid_end = cfg["task"]["dataset"]["kwargs"]["segments"]["valid"]
    pm, _ = normal_backtest(
        strategy=strategy,
        executor=executor,
        start_time=valid_start,
        end_time=valid_end,
        account=100000000,
        benchmark="SH000852",
        exchange_kwargs=research_exchange(valid_start, valid_end, codes="csi1000"),
    )
    report = pm["1day"][0]
    if report.empty:
        raise RuntimeError("Empty validation portfolio report")
    excess = report["return"] - report["bench"] - report["cost"]
    if not bool(np.isfinite(excess.to_numpy()).all()):
        raise RuntimeError("Non-finite validation net excess")
    net_ann = float(excess.mean() * 238)
    print(f"[tune] params={params} validation_net_annual={net_ann:.4f} rank_ic={rank_ic:.4f}")
    return {"rank_ic": rank_ic, "excess_with_cost_annual": net_ann, "params": params}


def _sample_params(rng):
    return {k: rng.choice(v) for k, v in LGB_PARAM_SPACE.items()}


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=4,
    memory=8192,
    timeout=12 * 3600,
)
def tune_driver(n_trials: int = 40, horizon: int = 20):
    """云端超参搜索入口：内部并行 map N 组，Top10 与最优参数保存到 Volume（供 main 分支无 /vol 写权限时用）。
    用法：modal run modal_qlib_cn_a10g.py::tune_driver
    ⚠️ 用普通 modal run 保持本地连接；不要 --detach（本地断开后平台会取消未完成的输入，
    已被实证：两次 detach 均在约 10 分钟后输入被取消）。"""
    import json as _json

    _ensure_data()
    rng = __import__("random").Random(42)
    if n_trials < 1:
        raise ValueError("n_trials must be positive")
    params_list = [{}] + [_sample_params(rng) for _ in range(n_trials - 1)]
    print(f"[tune] 开始 {n_trials} 组搜索（{TUNE_WORKERS} 并发 CPU 容器，horizon={horizon}）...")
    results = list(tune_one.map([dict(p) for p in params_list], [horizon] * n_trials))
    results.sort(key=lambda r: r["excess_with_cost_annual"], reverse=True)
    tuning_dir = VOL_ROOT / "tuning"
    tuning_dir.mkdir(parents=True, exist_ok=True)
    with (tuning_dir / f"top10_h{horizon}.json").open("w") as f:
        _json.dump(results[:10], f, indent=2)
    with (tuning_dir / f"best_params_h{horizon}.json").open("w") as f:
        _json.dump(
            {
                "rank_ic": results[0]["rank_ic"],
                "excess_with_cost_annual": results[0]["excess_with_cost_annual"],
                "params": results[0]["params"],
                "horizon": horizon,
                "model": "lgb158",
                "market": "csi1000",
                "topk": 20,
                "n_drop": 2,
                "warning": "validation-selected candidate; independent OOS required before adoption",
            },
            f,
            indent=2,
        )
    print(f"[tune] === Top 10（共 {n_trials} 组）===")
    for i, r in enumerate(results[:10], 1):
        print(f"[tune] {i}. net_annual={r['excess_with_cost_annual']:.4f} " f"rank_ic={r['rank_ic']:.4f} {r['params']}")
    print(f"[tune] 结果已保存 {tuning_dir}")
    vol.commit()
    return results[:10]


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=12 * 3600,
)
def dual_horizon(topk: int = 50, n_drop: int = 2, best_params: dict = None):
    """多周期融合：LGB+Alpha360 的 20日标签模型 与 60日标签模型 分数平均。
    best_params 可用超参搜索结果覆盖模型超参。纯 LGB，CPU 容器即可。"""
    import numpy as np
    import pandas as pd

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-dual"},
        },
    )

    preds = {}
    for name, horizon in [("h20", 20), ("h60", 60)]:
        cfg = _load_and_patch_cfg(
            MODEL_CFG["lgb360"],
            smoke=False,
            recent=True,
            long_train=True,
            label20=horizon == 20,
            label60=horizon == 60,
        )
        if best_params:
            cfg["task"]["model"]["kwargs"].update(best_params)
        print(f"[dual] 训练 {name}（{horizon}日标签）...")
        model = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
        dataset = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        model.fit(dataset)
        p = model.predict(dataset)
        p = (p - p.mean()) / p.std()
        preds[name] = p
        print(f"[dual] {name} pred {len(p)} 行")

    common_idx = preds["h20"].index.intersection(preds["h60"].index)
    ens = pd.concat({k: v.reindex(common_idx) for k, v in preds.items()}, axis=1).mean(axis=1)
    ens = ens.sort_index()
    print(f"[dual] 融合信号：{len(ens)} 行，{ens.index.get_level_values(0).nunique()} 个交易日")

    bt = {
        "start_time": "2026-01-01",
        "end_time": _latest_trading_day(),
        "account": 100000000,
        "benchmark": "SH000905",
        "exchange_kwargs": research_exchange("2026-01-01", _latest_trading_day(), codes="csi500"),
    }
    strategy = {
        "class": "TopkDropoutStrategy",
        "module_path": "qlib.contrib.strategy",
        "kwargs": {"signal": ens, "topk": topk, "n_drop": n_drop, "forbid_all_trade_at_limit": False},
    }
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    portfolio_metric_dict, _ = normal_backtest(strategy=strategy, executor=executor, **bt)
    for _freq, (report, _pos) in portfolio_metric_dict.items():
        print(f"[dual] === {_freq} 回测 ===")
        print(f"[dual] 策略收益:\n{risk_analysis(report['return']).to_string()}")
        print(f"[dual] 无成本超额:\n{risk_analysis(report['return'] - report['bench']).to_string()}")
        print(f"[dual] 有成本超额:\n{risk_analysis(report['return'] - report['bench'] - report['cost']).to_string()}")

    out = VOL_ROOT / "signals"
    out.mkdir(parents=True, exist_ok=True)
    latest = ens.index.get_level_values(0).max()
    day = ens.loc[latest].dropna().sort_values(ascending=False).head(topk)
    csv = out / f"{str(latest)[:10]}_top{topk}_dual.csv"
    pd.DataFrame({"rank": range(1, len(day) + 1), "instrument": day.index, "score": day.values}).to_csv(
        csv, index=False
    )
    print(f"[dual] 最新信号已保存 {csv}")
    vol.commit()
    return {"latest_date": str(latest), "csv": str(csv)}


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=4 * 3600,
)
def p0_diagnostics():
    """P0 证据补强（训练 1 次，四项分析复用同一 pred）：
    - P0-3 分组单调性：每日按预测分 10 组的 20 日真实收益是否单调递增
    - P0-5 IC 衰减曲线：未来 1/5/10/20/40/60 日的 Rank IC
    - P0-4 分月归因：月度有成本超额分布（是否集中于个别月份）
    - P0-1 n_drop 网格：1/2/3/5 换手参数的有成本超额对比
    结果全部写入 /vol/p0_results/ 并 vol.commit()，供取回本地。
    配置：lgb360 + long_train + label20（固化最优配置）。"""
    import json

    import numpy as np
    import pandas as pd

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data import D
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    _ensure_data()
    END = _latest_trading_day()
    cfg = _load_and_patch_cfg(MODEL_CFG["lgb360"], smoke=False, recent=True, long_train=True, label20=True)
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-p0"},
        },
    )

    # ---------- 训练一次，取全 test 段预测 ----------
    model = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
    dataset = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
    model.fit(dataset)
    pred = model.predict(dataset)  # index (datetime, instrument)
    print(f"[p0] pred {len(pred)} 行，{pred.index.get_level_values(0).nunique()} 个交易日")

    # ---------- 拉收盘价，计算多周期前向收益（P0-3/5 共用） ----------
    insts = sorted(set(pred.index.get_level_values(1)))
    close = D.features(insts, ["$close"], start_time=pred.index.get_level_values(0).min(), end_time=END, freq="day")[
        "$close"
    ]
    # D.features 返回 (instrument, datetime)；换到与 pred 一致的 (datetime, instrument)
    close = close.swaplevel().sort_index()
    assert not close.reindex(pred.index).isna().all(), "close 与 pred 索引对齐失败"

    results = {}

    # ---------- P0-5 IC 衰减曲线 ----------
    ic_rows = {}
    for h in [1, 5, 10, 20, 40, 60]:
        fwd = close.groupby(level=1).shift(-h) / close - 1
        label = fwd.reindex(pred.index)
        df = pd.concat([pred.rename("pred"), label.rename("fwd")], axis=1).dropna()
        if df.empty or df.index.get_level_values(0).nunique() < 30:
            ic_rows[h] = None
            continue
        ic = (
            df.groupby(level=0)
            .apply(lambda g: g["pred"].rank().corr(g["fwd"].rank()) if len(g) > 10 else np.nan)
            .dropna()
        )
        ic_rows[h] = {
            "rank_ic": round(float(ic.mean()), 4),
            "icir": round(float(ic.mean() / ic.std() * np.sqrt(len(ic))), 3) if ic.std() > 0 else None,
            "n_days": int(len(ic)),
        }
    results["ic_decay"] = ic_rows
    print(f"[p0] P0-5 IC 衰减: {ic_rows}")

    # ---------- P0-3 分组单调性（每日截面 10 分组，20 日真实收益） ----------
    fwd20 = close.groupby(level=1).shift(-20) / close - 1
    df = pd.concat([pred.rename("pred"), fwd20.reindex(pred.index).rename("fwd")], axis=1).dropna()
    # 逐日按预测分 10 组（rank(method='first') 保证并列分数均匀分配）
    df["group"] = df.groupby(level=0)["pred"].transform(lambda x: pd.qcut(x.rank(method="first"), 10, labels=False))
    grp_mean = df.groupby("group")["fwd"].mean()  # 组号 0=最差 ~ 9=最好
    grp_std = df.groupby("group")["fwd"].std()
    # 分组序号即 rank，Pearson=Spearman；>0.9 视为单调
    mono = float(np.corrcoef(range(10), grp_mean.values)[0, 1])
    top_minus_bottom = float(grp_mean.iloc[-1] - grp_mean.iloc[0])
    results["group_monotonicity"] = {
        "group_mean_fwd20": {int(k): round(v, 5) for k, v in grp_mean.items()},
        "group_std_fwd20": {int(k): round(v, 5) for k, v in grp_std.items()},
        "spearman_groups_vs_return": round(mono, 4),
        "top_minus_bottom_20d": round(top_minus_bottom, 5),
        "verdict": "MONOTONIC" if mono > 0.9 else ("PARTIAL" if mono > 0.6 else "NON-MONOTONIC"),
    }
    print(f"[p0] P0-3 分组收益(组0最差~组9最好): {results['group_monotonicity']['group_mean_fwd20']}")
    print(f"[p0] P0-3 单调性 spearman={mono:.4f} 判定={results['group_monotonicity']['verdict']}")

    # ---------- 回测设置（P0-1/4 共用） ----------
    bt_kwargs = dict(
        start_time="2026-01-01",
        end_time=END,
        account=100000000,
        benchmark="SH000905",
        exchange_kwargs=research_exchange("2026-01-01", END, codes="csi500"),
    )
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }

    # ---------- P0-1 n_drop 网格 ----------
    ndrop_rows = {}
    report_nd2 = None
    for nd in [1, 2, 3, 5]:
        strategy = {
            "class": "TopkDropoutStrategy",
            "module_path": "qlib.contrib.strategy",
            "kwargs": {"signal": pred, "topk": 50, "n_drop": nd, "forbid_all_trade_at_limit": False},
        }
        pm, _ = normal_backtest(strategy=strategy, executor=executor, **bt_kwargs)
        rep = pm["1day"][0]
        if nd == 2:
            report_nd2 = rep  # 留给 P0-4 分月归因
        ra = risk_analysis(rep["return"] - rep["bench"] - rep["cost"])
        ndrop_rows[nd] = {
            "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
            "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
            "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
        }
        print(f"[p0] P0-1 n_drop={nd}: {ndrop_rows[nd]}")
    results["ndrop_grid"] = ndrop_rows

    # ---------- P0-4 分月归因（n_drop=2 基准） ----------
    excess = report_nd2["return"] - report_nd2["bench"] - report_nd2["cost"]
    monthly = excess.groupby(excess.index.to_period("M")).agg(["mean", "sum", "count"])
    monthly.columns = ["daily_mean_excess", "cum_excess", "n_days"]
    results["monthly_attribution"] = {str(k): {c: round(v, 5) for c, v in row.items()} for k, row in monthly.iterrows()}
    pos_months = int((monthly["cum_excess"] > 0).sum())
    results["monthly_attribution_summary"] = {
        "n_months": len(monthly),
        "positive_months": pos_months,
        "best_month": str(monthly["cum_excess"].idxmax()),
        "worst_month": str(monthly["cum_excess"].idxmin()),
        "concentration_top2_share": round(
            float(
                monthly["cum_excess"].nlargest(2).clip(lower=0).sum()
                / max(monthly["cum_excess"].clip(lower=0).sum(), 1e-9)
            ),
            3,
        ),
    }
    print(f"[p0] P0-4 分月超额: {results['monthly_attribution']}")
    print(f"[p0] P0-4 集中度(前2月占正超额比例)={results['monthly_attribution_summary']['concentration_top2_share']}")

    # ---------- 持久化到 Volume ----------
    out = VOL_ROOT / "p0_results"
    out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(ic_rows).T.to_csv(out / "ic_decay.csv")
    pd.DataFrame({"group_mean_fwd20": grp_mean, "group_std_fwd20": grp_std}).to_csv(out / "group_monotonicity.csv")
    monthly.to_csv(out / "monthly_attribution.csv")
    pd.DataFrame(ndrop_rows).T.to_csv(out / "ndrop_grid.csv")
    with (out / "summary.json").open("w") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    print(f"[p0] 全部结果已保存 {out}")
    vol.commit()
    return results


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=6 * 3600,
)
def p1_diagnostics():
    """P1 进攻批次（3 次训练 + 多次回测，统一 n_drop=3 / P0 修正参数）：
    - P1-7b 双 LGB 变体分数融合：lgb360(20日) + lgb158(20日) z-score 平均 vs 单模型
    - P0 升级项：40 日标签模型（IC 峰值 0.137）的收益验证
    - P1-7c 组合构造：等权 top30/50/70 网格（QLib 回测，含涨跌停约束）
      + 手动模拟"等权 vs 分数加权"对照（简化模拟，无涨跌停约束，仅内部对比）
    结果写入 /vol/p1_results/。"""
    import json

    import numpy as np
    import pandas as pd

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data import D
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    _ensure_data()
    END = _latest_trading_day()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-p1"},
        },
    )

    def train_predict(model_key, label40=False):
        cfg = _load_and_patch_cfg(
            MODEL_CFG[model_key], smoke=False, recent=True, long_train=True, label20=not label40, label40=label40
        )
        m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
        ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        m.fit(ds)
        p = m.predict(ds)
        return (p - p.mean()) / p.std()

    # ---------- 训练三个模型 ----------
    print("[p1] 训练 lgb360-20d ...")
    p360_20 = train_predict("lgb360")
    print("[p1] 训练 lgb158-20d ...")
    p158_20 = train_predict("lgb158")
    print("[p1] 训练 lgb360-40d ...")
    p360_40 = train_predict("lgb360", label40=True)
    # 融合（对齐 index 后平均）
    common = p360_20.index.intersection(p158_20.index)
    p_blend = ((p360_20.reindex(common) + p158_20.reindex(common)) / 2).sort_index()

    # ---------- QLib 回测（等权 TopkDropout，n_drop=3） ----------
    bt_kwargs = dict(
        start_time="2026-01-01",
        end_time=END,
        account=100000000,
        benchmark="SH000905",
        exchange_kwargs=research_exchange("2026-01-01", END, codes="csi500"),
    )
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }

    def bt(signal, topk=50, n_drop=3):
        strategy = {
            "class": "TopkDropoutStrategy",
            "module_path": "qlib.contrib.strategy",
            "kwargs": {"signal": signal, "topk": topk, "n_drop": n_drop, "forbid_all_trade_at_limit": False},
        }
        pm, _ = normal_backtest(strategy=strategy, executor=executor, **bt_kwargs)
        rep = pm["1day"][0]
        ra = risk_analysis(rep["return"] - rep["bench"] - rep["cost"])
        return {
            "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
            "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
            "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
        }, rep

    results = {"data_package": END, "n_drop": 3}

    # P1-7b 信号对比（top50 等权）
    r, rep_blend = bt(p_blend)
    results["blend_20d"] = r
    print(f"[p1] 7b 融合(158+360, 20日): {r}")
    r, _ = bt(p360_20)
    results["single_360_20d"] = r
    print(f"[p1] 7b 单360(20日): {r}")
    r, _ = bt(p158_20)
    results["single_158_20d"] = r
    print(f"[p1] 7b 单158(20日): {r}")
    # 40 日标签
    r, rep_40 = bt(p360_40)
    results["single_360_40d"] = r
    print(f"[p1] 40日标签: {r}")

    # P1-7c topk 网格（用最优信号；先以 360-20d 为基准网格，融合信号跑 top50 已有）
    topk_grid = {}
    for tk in [30, 50, 70]:
        r, _ = bt(p360_20, topk=tk)
        topk_grid[tk] = r
        print(f"[p1] 7c topk={tk}: {r}")
    results["topk_grid_360_20d"] = topk_grid

    # P1-7c 分数加权 vs 等权（手动模拟：每 20 交易日调仓，无涨跌停约束，仅内部对比）
    insts = sorted(set(p360_20.index.get_level_values(1)))
    close = D.features(insts, ["$close"], start_time=p360_20.index.get_level_values(0).min(), end_time=END, freq="day")[
        "$close"
    ]
    close = close.swaplevel().sort_index()  # (datetime, instrument)
    fwd20 = close.groupby(level=1).shift(-20) / close - 1

    def sim_weighted(pred, mode, topk=50, every=20, cost_one_side=0.002):
        dates = pred.index.get_level_values(0).unique().sort_values()
        reb_dates = dates[::every]
        prev_w = pd.Series(dtype=float)
        tot_ret, tot_cost, n = 0.0, 0.0, 0
        for d in reb_dates:
            day = pred.loc[d].dropna()
            top = day.sort_values(ascending=False).head(topk)
            if len(top) < 10:
                continue
            f = (
                fwd20.reindex(pd.MultiIndex.from_arrays([[d] * len(top), top.index], names=["datetime", "instrument"]))
                .droplevel("datetime")
                .dropna()
            )
            if len(f) < 10:
                continue
            if mode == "equal":
                w = pd.Series(1.0 / len(top), index=top.index).reindex(f.index)
            else:  # score：分数线性加权，min 映射 0.5 防负/零权
                s = (top - top.min()) / (top.max() - top.min() + 1e-9) + 0.5
                w = (s / s.sum()).reindex(f.index)
            w = w / w.sum()  # Re-normalize after excluding missing future prices
            gross = float((w * f).sum())
            universe = w.index.union(prev_w.index)
            turnover = float((w.reindex(universe, fill_value=0) - prev_w.reindex(universe, fill_value=0)).abs().sum())
            fee = turnover * cost_one_side
            tot_ret += gross - fee
            tot_cost += fee
            n += 1
            prev_w = w
        ann = tot_ret / max(n, 1) * (238 / every)
        return {"ann_portfolio_sim": round(ann, 4), "n_rebalance": n, "total_cost": round(tot_cost, 4)}

    sim_eq = sim_weighted(p360_20, "equal")
    sim_sc = sim_weighted(p360_20, "score")
    results["sim_equal_vs_score"] = {
        "equal": sim_eq,
        "score": sim_sc,
        "note": "手动模拟（每20日调仓、无涨跌停约束），仅内部对比可信",
    }
    print(f"[p1] 7c 手动模拟: 等权={sim_eq} 分数加权={sim_sc}")

    # ---------- 持久化 ----------
    out = VOL_ROOT / "p1_results"
    out.mkdir(parents=True, exist_ok=True)
    with (out / "summary.json").open("w") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    rep_blend.to_pickle(out / "report_blend_20d.pkl")
    rep_40.to_pickle(out / "report_360_40d.pkl")
    print(f"[p1] 全部结果已保存 {out}")
    vol.commit()
    return results


CHENDITC_HIST_URL = "https://github.com/chenditc/investment_data/releases/download/{tag}/qlib_bin.tar.gz"


def _read_bin(path):
    import numpy as np

    arr = np.fromfile(path, dtype="<f")
    return int(arr[0]), arr[1:]


def _load_0911_package():
    """下载并解压 chenditc 09-11 历史数据包到 /tmp/v0911，返回根目录。"""
    import shutil

    import requests

    from provider_archive import safe_extract_provider_archive

    root = Path("/tmp/v0911")
    if (root / "features").exists():
        return root
    url = CHENDITC_HIST_URL.format(tag="2026-09-11")
    zip_path = Path("/tmp/chenditc_0911.tar.gz")
    print(f"[vcheck] 下载历史包 {url} ...")
    with requests.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        with zip_path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)
    extract = Path("/tmp/v0911_extract")
    if extract.exists():
        shutil.rmtree(extract)
    try:
        base = Path(safe_extract_provider_archive(zip_path, extract))
    except Exception:
        shutil.rmtree(extract, ignore_errors=True)
        raise
    shutil.move(str(base), str(root))
    print(f"[vcheck] 历史包解压完成: {root}")
    return root


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=6 * 3600,
)
def version_check_0911():
    """版本敏感性验证（历史包侧）：
    1) bin 级 diff：09-11 包 vs 当前 09-16 包的 factor/close 历史修订幅度
    2) 用 09-11 包训练 Alpha158/Alpha360（20日标签，long_train），回测统一区间 2026-01-01~09-11（n_drop=3）
    结果存 /vol/p1_results/version_check/。"""
    import json

    import numpy as np
    import pandas as pd

    # ---------- 第一层：数据 diff（纯文件级，无需 qlib init） ----------
    v0911 = _load_0911_package()
    cal11 = pd.read_csv(v0911 / "calendars" / "day.txt", header=None)[0].tolist()
    cal16 = pd.read_csv(DATA_DIR / "calendars" / "day.txt", header=None)[0].tolist()
    overlap_end_idx = cal16.index("2026-09-11")
    print(f"[vcheck] cal11={len(cal11)}天 cal16={len(cal16)}天 重叠至09-11={overlap_end_idx + 1}天")

    feat11 = v0911 / "features"
    feat16 = DATA_DIR / "features"
    stocks = sorted(p.name for p in feat16.iterdir() if p.is_dir())
    stocks = [s for s in stocks if (feat11 / s).is_dir()]

    factor_diff_stocks, close_diff_stocks = 0, 0
    factor_max, close_max_rel = 0.0, 0.0
    diff_dates_min, diff_dates_max = None, None
    detail = {}
    for s in stocks:
        f11, f16 = feat11 / s, feat16 / s
        if not (f11 / "factor.day.bin").exists() or not (f16 / "factor.day.bin").exists():
            continue
        s11, v11 = _read_bin(f11 / "factor.day.bin")
        s16, v16 = _read_bin(f16 / "factor.day.bin")
        n = min(len(v11), len(v16))
        # 对齐：各自起始索引不同，取日期重叠部分（简化：比较相同日历偏移的重叠窗）
        off = max(s11, s16)
        a11 = v11[off - s11 : off - s11 + min(n, overlap_end_idx - off)]
        a16 = v16[off - s16 : off - s16 + min(n, overlap_end_idx - off)]
        m = min(len(a11), len(a16))
        if m <= 0:
            continue
        d = np.abs(a11[:m] - a16[:m])
        finite_d = d[np.isfinite(d)]
        dmax = float(finite_d.max()) if finite_d.size else 0.0
        if dmax > 1e-4:
            factor_diff_stocks += 1
            factor_max = max(factor_max, dmax)
            bad = np.nonzero(d > 1e-4)[0]
            dmin_date, dmax_date = cal16[off + bad.min()], cal16[off + bad.max()]
            diff_dates_min = dmin_date if diff_dates_min is None else min(diff_dates_min, dmin_date)
            diff_dates_max = dmax_date if diff_dates_max is None else max(diff_dates_max, dmax_date)
            if len(detail) < 5:
                detail[s] = {"factor_max_diff": round(dmax, 6), "n_days_diff": int(len(bad))}
        # close 差异比较：所有两侧都有 close 的股票，覆盖完整重叠历史。
        want_close = (f11 / "close.day.bin").exists() and (f16 / "close.day.bin").exists()
        if want_close:
            s11c, v11c = _read_bin(f11 / "close.day.bin")
            s16c, v16c = _read_bin(f16 / "close.day.bin")
            offc = max(s11c, s16c)
            overlap_n = max(0, overlap_end_idx - offc + 1)
            c11 = v11c[offc - s11c : offc - s11c + overlap_n]
            c16 = v16c[offc - s16c : offc - s16c + overlap_n]
            mc = min(len(c11), len(c16))
            if mc > 0:
                rel = np.abs((c11[:mc] - c16[:mc]) / np.where(c16[:mc] != 0, c16[:mc], 1))
                finite_rel = rel[np.isfinite(rel)]
                rmax = float(finite_rel.max()) if finite_rel.size else 0.0
                if rmax > 1e-6:
                    close_diff_stocks += 1
                    close_max_rel = max(close_max_rel, rmax)
                    if s in detail:
                        detail[s]["close_max_rel_diff"] = round(rmax, 8)

    diff_result = {
        "n_stocks_compared": len(stocks),
        "factor_diff_stocks": factor_diff_stocks,
        "factor_max_abs_diff": round(factor_max, 6),
        "close_sample_diff_stocks": close_diff_stocks,
        "close_sample_max_rel_diff": round(close_max_rel, 8),
        "factor_diff_date_range": [diff_dates_min, diff_dates_max],
        "sample_detail": detail,
    }
    print(f"[vcheck] diff 结果: {json.dumps(diff_result, ensure_ascii=False)}")

    # ---------- 第二层：09-11 包训练+回测 ----------
    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    qlib.init(
        provider_uri=str(v0911),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-vcheck"},
        },
    )

    bt_kwargs = dict(
        start_time="2026-01-01",
        end_time="2026-09-11",
        account=100000000,
        benchmark="SH000905",
        exchange_kwargs=research_exchange("2026-01-01", "2026-09-11", codes="csi500"),
    )
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }

    matrix_0911 = {}
    for key in ["lgb158", "lgb360"]:
        cfg = _load_and_patch_cfg(MODEL_CFG[key], smoke=False, recent=True, long_train=True, label20=True)
        # recent 模式 END 取自 09-11 包自身日历（_latest_trading_day 读的是主包——手动覆写）
        dh = cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]
        dh["end_time"] = "2026-09-11"
        cfg["task"]["dataset"]["kwargs"]["segments"]["test"] = ["2026-01-01", "2026-09-11"]
        m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
        ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        m.fit(ds)
        pred = m.predict(ds)
        strategy = {
            "class": "TopkDropoutStrategy",
            "module_path": "qlib.contrib.strategy",
            "kwargs": {"signal": pred, "topk": 50, "n_drop": 3, "forbid_all_trade_at_limit": False},
        }
        pm, _ = normal_backtest(strategy=strategy, executor=executor, **bt_kwargs)
        ra = risk_analysis(pm["1day"][0]["return"] - pm["1day"][0]["bench"] - pm["1day"][0]["cost"])
        matrix_0911[key] = {
            "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
            "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
            "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
        }
        print(f"[vcheck] 09-11包 {key}: {matrix_0911[key]}")

    out = VOL_ROOT / "p1_results" / "version_check"
    out.mkdir(parents=True, exist_ok=True)
    result = {"data_diff": diff_result, "matrix_0911": matrix_0911, "bt_window": "2026-01-01~2026-09-11", "n_drop": 3}
    with (out / "vcheck_0911.json").open("w") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    vol.commit()
    return result


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=4 * 3600,
)
def version_check_0916():
    """版本敏感性验证（当前包侧）：09-16 包训练 Alpha158/Alpha360，回测统一区间 2026-01-01~09-11（n_drop=3）。"""
    import json

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-vcheck"},
        },
    )

    bt_kwargs = dict(
        start_time="2026-01-01",
        end_time="2026-09-11",
        account=100000000,
        benchmark="SH000905",
        exchange_kwargs=research_exchange("2026-01-01", "2026-09-11", codes="csi500"),
    )
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }

    matrix_0916 = {}
    preds = {}
    for key in ["lgb158", "lgb360"]:
        cfg = _load_and_patch_cfg(MODEL_CFG[key], smoke=False, recent=True, long_train=True, label20=True)
        m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
        ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        m.fit(ds)
        preds[key] = m.predict(ds)
    # 158 特征下 n_drop 网格（P0 的网格是在 Alpha360 上做的，特征终判为 158 后需重测）
    for nd in [1, 2, 3, 5]:
        strategy = {
            "class": "TopkDropoutStrategy",
            "module_path": "qlib.contrib.strategy",
            "kwargs": {"signal": preds["lgb158"], "topk": 50, "n_drop": nd, "forbid_all_trade_at_limit": False},
        }
        pm, _ = normal_backtest(strategy=strategy, executor=executor, **bt_kwargs)
        ra = risk_analysis(pm["1day"][0]["return"] - pm["1day"][0]["bench"] - pm["1day"][0]["cost"])
        matrix_0916[f"lgb158_ndrop{nd}"] = {
            "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
            "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
            "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
        }
        print(f"[vcheck] 09-16包 lgb158 n_drop={nd}: {matrix_0916[f'lgb158_ndrop{nd}']}")
    # 360 对照（n_drop=3）
    strategy = {
        "class": "TopkDropoutStrategy",
        "module_path": "qlib.contrib.strategy",
        "kwargs": {"signal": preds["lgb360"], "topk": 50, "n_drop": 3, "forbid_all_trade_at_limit": False},
    }
    pm, _ = normal_backtest(strategy=strategy, executor=executor, **bt_kwargs)
    ra = risk_analysis(pm["1day"][0]["return"] - pm["1day"][0]["bench"] - pm["1day"][0]["cost"])
    matrix_0916["lgb360_ndrop3"] = {
        "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
        "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
        "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
    }
    print(f"[vcheck] 09-16包 lgb360 n_drop=3: {matrix_0916['lgb360_ndrop3']}")

    out = VOL_ROOT / "p1_results" / "version_check"
    out.mkdir(parents=True, exist_ok=True)
    result = {"matrix_0916": matrix_0916, "bt_window": "2026-01-01~2026-09-11", "n_drop": 3}
    with (out / "vcheck_0916.json").open("w") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    vol.commit()
    return result


ROLLING5Y_WINDOWS = [
    # 2021Q1 ~ 2026Q3 共 22 个季度窗口；train 固定 2016 起（expanding），valid=前一季度
    (f"{y}-{q}", f"{y}-{q}-{d}")
    for y, q, d in []
]


def _gen_5y_windows():
    """生成 2021Q1~2026Q3 的 22 个季度窗口：
    每窗口 train [2016-01-01, T-2季度末] / valid [T-1季度] / test [T 季度]，expanding 训练。"""
    from datetime import date

    def qtr_end(y, m):  # 该季度最后一天
        me = {1: 3, 4: 6, 7: 9, 10: 12}[m]
        return date(y, me, {3: 31, 6: 30, 9: 30, 12: 31}[me])

    def qtr_start(y, m):
        return date(y, m, 1)

    quarters = [(y, m) for y in range(2021, 2027) for m in (1, 4, 7, 10)]
    quarters = [(y, m) for (y, m) in quarters if not (y >= 2026 and m >= 10)]  # 截至 2026Q3
    wins = []
    for y, m in quarters:
        py, pm = (y, m - 3) if m > 1 else (y - 1, 10)  # T-1 季度 = valid
        ppy, ppm = (py, pm - 3) if pm > 1 else (py - 1, 10)  # T-2 季度
        # train_end = T-2Q末（与 P2 一致）：train 末样本的 20 日标签只落到 valid 期，
        # 不会泄露 test 头部。此前版本的 train_end=valid_end 会让标签直接 peek test —— 真前视。
        wins.append(
            (
                "2016-01-01",
                str(qtr_end(ppy, ppm)),
                str(qtr_start(py, pm)),
                str(qtr_end(py, pm)),
                str(qtr_start(y, m)),
                str(qtr_end(y, m)),
            )
        )
    return wins


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=8,
    memory=24576,
    timeout=2 * 3600,
    max_containers=25,  # 23 窗口全部并行
)
def batch_c_window(args: dict):
    """批次C 窗口级 worker：单窗口 训练+回测（严格无前视）。"""
    import numpy as np
    import pandas as pd

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config
    from portfolio_performance import portfolio_performance

    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        skip_if_reg=True,
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-batchC"},
        },
    )

    tr_s, tr_e, va_s, va_e, te_s, te_e = args["segments"]
    cfg = _load_and_patch_cfg(MODEL_CFG["lgb158"], smoke=False, recent=False, long_train=False, label20=True)
    dh = cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]
    dh["start_time"] = "2015-01-01"
    dh["end_time"] = te_e
    dh["fit_start_time"] = tr_s
    dh["fit_end_time"] = tr_e
    dh["instruments"] = args["market"]
    seg = cfg["task"]["dataset"]["kwargs"]["segments"]
    seg["train"] = [tr_s, tr_e]
    seg["valid"] = [va_s, va_e]
    seg["test"] = [te_s, te_e]
    # Purge against the actual execution-test boundary first. TopkDropoutStrategy
    # trades day T from the previous trading step's signal, so prediction must
    # additionally include T-1 as a bootstrap row without making it part of validation.
    _cal = read_trading_calendar(DATA_DIR)
    purge_cfg_splits(cfg, _cal, horizon=20)
    from bisect import bisect_left as _bisect_left

    _te_i = _bisect_left(_cal, te_s)
    if _te_i < 1 or _te_i >= len(_cal):
        raise RuntimeError(f"no bootstrap/execution trading day around Batch C test start {te_s}")
    signal_start = _cal[_te_i - 1]
    seg["test"] = [signal_start, te_e]
    m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
    ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
    m.fit(ds)
    pred = m.predict(ds)
    if len(pred) == 0 or pred.index.get_level_values(0).nunique() < 20:
        return {"window": args["name"], "error": "insufficient predictions"}
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    strategy = {
        "class": "TopkDropoutStrategy",
        "module_path": "qlib.contrib.strategy",
        "kwargs": {"signal": pred, "topk": args["topk"], "n_drop": args["nd"], "forbid_all_trade_at_limit": False},
    }
    # 执行统一走 BoardAwareExchange；不再按股票池使用单一 0.095/0.195 标量。
    pm, _ = normal_backtest(
        strategy=strategy,
        executor=executor,
        start_time=te_s,
        end_time=te_e,
        account=100000000,
        benchmark=args["bench"],
        exchange_kwargs=research_exchange(te_s, te_e, codes=args["market"]),
    )
    rep = pm["1day"][0]
    excess = (rep["return"] - rep["bench"] - rep["cost"]).dropna()
    perf = portfolio_performance(
        rep,
        initial_cash=100000000,
        backtest_start=te_s,
    )
    legacy_excess_curve = excess.cumsum()
    return {
        "protocol": "board_aware_open_bootstrap_v5_repro",
        "metric_version": perf["metric_version"],
        "window": args["name"],
        "test": f"{te_s}~{te_e}",
        "strategy_cagr": perf["strategy_cagr"],
        "benchmark_cagr": perf["benchmark_cagr"],
        "relative_excess_cagr": perf["relative_excess_cagr"],
        "strategy_max_drawdown": perf["strategy_max_drawdown"],
        "benchmark_max_drawdown": perf["benchmark_max_drawdown"],
        "relative_max_drawdown": perf["relative_max_drawdown"],
        "sharpe": perf["sharpe"],
        "information_ratio": perf["information_ratio"],
        "annual_volatility": perf["annual_volatility"],
        "account_return_max_error": perf["account_return_max_error"],
        # Kept for independent_recheck / historical artifact compatibility.
        # This is the arithmetic sum of daily active returns, NOT CAGR.
        "excess_total": round(float(excess.sum()), 4),
        "excess_total_legacy_arithmetic": round(float(excess.sum()), 4),
        "excess_total_definition": "sum(return - bench - cost); legacy audit anchor, not CAGR",
        "daily_mean_active_return": round(float(excess.mean()), 6),
        "legacy_max_drawdown_excess_arithmetic": round(
            float((legacy_excess_curve - legacy_excess_curve.cummax()).min()), 4
        ),
        "n_days": int(len(excess)),
        "performance": perf,
    }


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=4,
    memory=8192,
    timeout=12 * 3600,
)
def batch_c(market: str = "csi1000", bench: str = "SH000852", topk: int = 20, nd: int = 2, tag: str = "c1000"):
    """批次C：候选配置 × 5 年滚动（2021Q1~2026Q3，23 个季度窗口，12 并行）。
    这是多重检验纪律下的唯一终审裁判。结果存 /vol/batch_c/。
    新池（chinext/star）用各自等权基准；成交约束统一由 BoardAwareExchange 按股票/日期处理。"""
    import json

    if market in EW_BENCH:
        pool_txt = DATA_DIR / "instruments" / f"{market}.txt"
        if not pool_txt.is_file():
            build_custom_instruments(DATA_DIR / "instruments" / "all.txt", pool_txt, boards=POOL_BOARDS[market])
        bench = EW_BENCH[market]
        if not (DATA_DIR / "features" / bench.lower() / "close.day.bin").is_file():
            raise FileNotFoundError(
                f"等权基准 {bench} 不在 Volume——先跑 modal run modal_qlib_cn_a10g.py::build_star_chn_bench"
            )
    _ensure_data()
    wins = _gen_5y_windows()
    if market in EW_BENCH:
        # guard 的是执行（test）区间起点——训练区间含改革前创业板数据没有交易约束问题
        star_chn_backtest_guard(wins[0][4])
    print(f"[batchC] {tag}: {market} top{topk}/nd{nd}，{len(wins)} 个窗口")
    latest = _latest_trading_day()
    jobs = []
    for i, (tr_s, tr_e, va_s, va_e, te_s, te_e) in enumerate(wins):
        if te_e > latest:  # 最后一窗口可能越过数据末日
            te_e = latest
        jobs.append(
            {
                "name": f"w{i+1:02d}",
                "segments": [tr_s, tr_e, va_s, va_e, te_s, te_e],
                "market": market,
                "bench": bench,
                "topk": topk,
                "nd": nd,
            }
        )
    results = list(batch_c_window.map(jobs))
    ok = [r for r in results if "error" not in r]
    errs = [r for r in results if "error" in r]
    excess_all = [r["excess_total_legacy_arithmetic"] for r in ok]
    relative_cagrs = [r["relative_excess_cagr"] for r in ok]
    strategy_cagrs = [r["strategy_cagr"] for r in ok]
    strategy_mdds = [r["strategy_max_drawdown"] for r in ok]
    sharpes = [r["sharpe"] for r in ok if r["sharpe"] is not None]
    import numpy as np

    pos = sum(1 for e in excess_all if e > 0)
    summary = {
        "protocol": "board_aware_open_bootstrap_v5_repro",
        "config": f"{market} top{topk}/nd{nd} bench={bench}",
        "n_windows": len(ok),
        "n_errors": len(errs),
        "mean_q_excess": round(float(np.mean(excess_all)), 4),
        "median_q_excess": round(float(np.median(excess_all)), 4),
        "best_q": round(max(excess_all), 4),
        "worst_q": round(min(excess_all), 4),
        "positive_windows": pos,
        "ann_excess_approx_legacy_arithmetic": round(float(np.mean(excess_all)) * 4, 4),
        "median_window_relative_excess_cagr": round(float(np.median(relative_cagrs)), 4),
        "median_window_strategy_cagr": round(float(np.median(strategy_cagrs)), 4),
        "median_window_strategy_max_drawdown": round(float(np.median(strategy_mdds)), 4),
        "median_window_sharpe": (round(float(np.median(sharpes)), 4) if sharpes else None),
        "continuous_account_cagr": None,
        "continuous_account_max_drawdown": None,
        "note": (
            "Batch C 每季度重置账户，因此不能从季度窗口拼出真实5年连续CAGR/MaxDD；"
            "ann_excess_approx_legacy_arithmetic 仅保留历史兼容。"
        ),
        "windows": results,
    }
    print(
        f"[batchC] {tag} 汇总: 均值季度超额={summary['mean_q_excess']} 正窗口={pos}/{len(ok)} "
        f"legacy年化≈{summary['ann_excess_approx_legacy_arithmetic']} "
        f"窗口中位relative CAGR={summary['median_window_relative_excess_cagr']} "
        f"最差季={summary['worst_q']}"
    )
    out = VOL_ROOT / "batch_c"
    out.mkdir(parents=True, exist_ok=True)
    with (out / f"rolling5y_{tag}.json").open("w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    vol.commit()
    return summary


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=12 * 3600,
)
def p2_rolling():
    """P2-13 滚动 walk-forward（Alpha158 + 20日标签 + top50 + n_drop=3）：
    7 个季度窗口，每个窗口只用截至当时的数据训练（严格无前视），回测该季度。
    拼接收益序列做 21 个月分月归因。
    回答的问题：+9.4% 是稳定水平，还是单窗口运气？"""
    import json

    import numpy as np
    import pandas as pd

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-p2"},
        },
    )

    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    quarterly = []
    report_parts = []
    _latest = _latest_trading_day()
    _windows = _gen_5y_windows()[-7:]
    for w_idx, (tr_s, tr_e, va_s, va_e, te_s, te_e) in enumerate(_windows, 1):
        if te_s > _latest:
            continue
        te_e = min(te_e, _latest)
        print(f"[p2] 窗口{w_idx}: train {tr_s}~{tr_e} valid {va_s}~{va_e} test {te_s}~{te_e}")
        cfg = _load_and_patch_cfg(MODEL_CFG["lgb158"], smoke=False, recent=False, long_train=False, label20=True)
        dh = cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]
        dh["start_time"] = "2015-01-01"
        dh["end_time"] = te_e
        dh["fit_start_time"] = tr_s
        dh["fit_end_time"] = tr_e
        seg = cfg["task"]["dataset"]["kwargs"]["segments"]
        seg["train"] = [tr_s, tr_e]
        seg["valid"] = [va_s, va_e]
        seg["test"] = [te_s, te_e]
        _cal = read_trading_calendar(DATA_DIR)
        purge_cfg_splits(cfg, _cal, horizon=20)
        from bisect import bisect_left as _bisect_left

        _te_i = _bisect_left(_cal, te_s)
        if _te_i < 1 or _te_i >= len(_cal):
            raise RuntimeError(f"no bootstrap/execution trading day around P2 test start {te_s}")
        seg["test"] = [_cal[_te_i - 1], te_e]
        m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
        ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        m.fit(ds)
        pred = m.predict(ds)
        if len(pred) == 0 or pred.index.get_level_values(0).nunique() < 20:
            print(f"[p2] 窗口{w_idx} 预测样本不足，跳过")
            continue
        strategy = {
            "class": "TopkDropoutStrategy",
            "module_path": "qlib.contrib.strategy",
            "kwargs": {"signal": pred, "topk": 50, "n_drop": 3, "forbid_all_trade_at_limit": False},
        }
        pm, _ = normal_backtest(
            strategy=strategy,
            executor=executor,
            start_time=te_s,
            end_time=te_e,
            account=100000000,
            benchmark="SH000905",
            exchange_kwargs=research_exchange(te_s, te_e, codes="csi500"),
        )
        rep = pm["1day"][0]
        ra = risk_analysis(rep["return"] - rep["bench"] - rep["cost"])
        quarterly.append(
            {
                "window": f"w{w_idx}",
                "test": f"{te_s}~{te_e}",
                "excess_with_cost_total": round(float((rep["return"] - rep["bench"] - rep["cost"]).sum()), 4),
                "excess_daily_mean": round(float((rep["return"] - rep["bench"] - rep["cost"]).mean()), 6),
                "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
                "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
            }
        )
        print(f"[p2] 窗口{w_idx} 季度超额(累计)={quarterly[-1]['excess_with_cost_total']}")
        report_parts.append(rep[["return", "bench", "cost"]])

    # 拼接 21 个月收益序列 → 分月归因
    if not report_parts:
        raise RuntimeError("P2: no valid test windows")
    full = pd.concat(report_parts).sort_index()
    excess = full["return"] - full["bench"] - full["cost"]
    monthly = excess.groupby(excess.index.to_period("M")).agg(["mean", "sum", "count"])
    monthly.columns = ["daily_mean_excess", "cum_excess", "n_days"]
    total_mean = float(excess.mean())
    ann = total_mean * 238
    pos_months = int((monthly["cum_excess"] > 0).sum())
    # rolling(3) 的前 2 个值是 NaN，须 fillna(0) 再取 max
    neg_streak = int((monthly["cum_excess"] < 0).astype(int).rolling(3).sum().fillna(0).max())
    results = {
        "config": "Alpha158 + 20d label + long-rolling train + top50 + n_drop=3",
        "n_windows": len(quarterly),
        "n_days": int(len(excess)),
        "overall": {
            "ann_excess_with_cost": round(ann, 4),
            "daily_mean": round(total_mean, 6),
            "positive_months": pos_months,
            "total_months": len(monthly),
            "worst_3m_streak_neg": neg_streak,
        },
        "quarterly": quarterly,
        "monthly": {str(k): {c: round(v, 5) for c, v in row.items()} for k, row in monthly.iterrows()},
    }
    print(
        f"[p2] 滚动总览: 年化超额={results['overall']['ann_excess_with_cost']} "
        f"正超额月份={pos_months}/{len(monthly)} 最差连续负月数={neg_streak}"
    )
    out = VOL_ROOT / "p2_results"
    out.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(quarterly).to_csv(out / "rolling_quarterly.csv", index=False)
    monthly.to_csv(out / "rolling_monthly.csv")
    with (out / "summary.json").open("w") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    full.to_pickle(out / "rolling_daily_report.pkl")
    print(f"[p2] 全部结果已保存 {out}")
    vol.commit()
    return results


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=4 * 3600,
)
def topk_grid(topks="10,20,30,50", n_drop: int = 3):
    """topk 网格（Alpha158 + 20日标签 + long_train，统一区间 2026-01-01~09-11）。
    P1-7c 的网格是在 Alpha360 上做的，特征终判为 158 后需重测；
    且 top10 从未测过（P0-3 显示只有头部组正收益——更小 topk 可能放大头部 alpha）。
    结果存 /vol/p1_results/topk_grid_158.json。"""
    import json

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-topk"},
        },
    )
    cfg = _load_and_patch_cfg(MODEL_CFG["lgb158"], smoke=False, recent=True, long_train=True, label20=True)
    m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
    ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
    m.fit(ds)
    pred = m.predict(ds)

    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    grid = {}
    for tk in [int(x) for x in topks.split(",")]:
        strategy = {
            "class": "TopkDropoutStrategy",
            "module_path": "qlib.contrib.strategy",
            "kwargs": {"signal": pred, "topk": tk, "n_drop": n_drop, "forbid_all_trade_at_limit": False},
        }
        pm, _ = normal_backtest(
            strategy=strategy,
            executor=executor,
            start_time="2026-01-01",
            end_time="2026-09-11",
            account=100000000,
            benchmark="SH000905",
            exchange_kwargs=research_exchange("2026-01-01", "2026-09-11", codes="csi500"),
        )
        rep = pm["1day"][0]
        ra = risk_analysis(rep["return"] - rep["bench"] - rep["cost"])
        grid[tk] = {
            "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
            "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
            "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
        }
        print(f"[topk] {tk}: {grid[tk]}")

    out = VOL_ROOT / "p1_results"
    out.mkdir(parents=True, exist_ok=True)
    with (out / "topk_grid_158.json").open("w") as f:
        json.dump({"window": "2026-01-01~2026-09-11", "n_drop": n_drop, "grid": grid}, f, indent=2)
    vol.commit()
    return grid


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=6 * 3600,
)
def batch_a():
    """批次A 粗筛（多重检验纪律：记录全部结果而非只记最优；差异<3pp视为噪声）：
    A1. topk×n_drop 耦合：top20×n_drop{1,2,3}（对照 top50×nd3）
    A2. 股票池：{csi300, csi500(基线), csi1000}×top20×nd2（基准指数按池匹配，含SH000852存在性检查）
    统一区间 2026-01-01~09-11；Alpha158+20日标签+2016起训练。
    结果存 /vol/batch_a/。"""
    import json

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data import D
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-batchA"},
        },
    )

    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    # csi1000 基准存在性检查
    bench1000 = D.features(["SH000852"], ["$close"], start_time="2026-01-01", end_time="2026-01-10", freq="day")
    print(f"[batchA] SH000852 数据存在: {len(bench1000) > 0}")

    def bt(signal, topk, nd, bench="SH000905"):
        _pool = {"SH000300": "csi300", "SH000905": "csi500", "SH000852": "csi1000"}[bench]
        strategy = {
            "class": "TopkDropoutStrategy",
            "module_path": "qlib.contrib.strategy",
            "kwargs": {"signal": signal, "topk": topk, "n_drop": nd, "forbid_all_trade_at_limit": False},
        }
        pm, _ = normal_backtest(
            strategy=strategy,
            executor=executor,
            start_time="2026-01-01",
            end_time="2026-09-11",
            account=100000000,
            benchmark=bench,
            exchange_kwargs=research_exchange("2026-01-01", "2026-09-11", codes=_pool),
        )
        rep = pm["1day"][0]
        ra = risk_analysis(rep["return"] - rep["bench"] - rep["cost"])
        return {
            "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
            "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
            "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
        }

    def train_predict(market="csi500", bench=None):
        cfg = _load_and_patch_cfg(MODEL_CFG["lgb158"], smoke=False, recent=True, long_train=True, label20=True)
        dh = cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]
        dh["instruments"] = market
        if bench:
            cfg["port_analysis_config"]["backtest"]["benchmark"] = bench
        m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
        ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        m.fit(ds)
        return m.predict(ds)

    results = {"window": "2026-01-01~2026-09-11", "note": "粗筛：差异<3pp视为噪声；终审以批次C滚动为准"}

    # A1: topk×n_drop 耦合（csi500 基线池）
    print("[batchA] A1: 训练 csi500 一次 ...")
    pred500 = train_predict("csi500")
    a1 = {}
    for tk, nd in [(20, 1), (20, 2), (20, 3), (50, 3)]:
        a1[f"top{tk}_nd{nd}"] = bt(pred500, tk, nd)
        print(f"[batchA] A1 top{tk}/nd{nd}: {a1[f'top{tk}_nd{nd}']}")
    results["a1_topk_ndrop"] = a1

    # A2: 股票池（top20/nd2 恒定，基准按池匹配）
    a2 = {}
    for market, bench in [("csi300", "SH000300"), ("csi500", "SH000905"), ("csi1000", "SH000852")]:
        if market == "csi500":
            pred = pred500
        else:
            print(f"[batchA] A2: 训练 {market} ...")
            pred = train_predict(market, bench)
        a2[market] = bt(pred, 20, 2, bench=bench)
        print(f"[batchA] A2 {market}: {a2[market]}")
    results["a2_market"] = a2

    out = VOL_ROOT / "batch_a"
    out.mkdir(parents=True, exist_ok=True)
    with (out / "results.json").open("w") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    vol.commit()
    return results


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=8 * 3600,
)
def batch_a_star_chn(market: str = "star_chn"):
    """批次A-新池粗筛（多重检验纪律：记录全部结果；差异<3pp视为噪声）：

    market: star_chn（合并池） / chinext / star（拆池判别实验：合并稀释 vs 真没 α）。
    一次训练（终审候选口径：LightGBM+Alpha158+20日标签+2016起 recent+long_train），
    固定窗口 2026-01-01~2026-09-11 上跑 top{10,20,50}×nd{1,2,3} 网格（9 组全记录）。
    基准 = 对应池等权合成指数（board_rules.EW_BENCH）；成交约束走 BoardAwareExchange。
    前置：Volume 已有 <market>.txt 池 + 对应等权基准（::build_star_chn_bench 一次建全）。
    对照行：csi1000+top20/nd2 单窗口批次A = +26.2%（等权口径不同，仅作池风格参考）。
    结果存 /vol/batch_a_<market>/。"""
    import json

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    if market not in EW_BENCH:
        raise ValueError(f"market 须为 {'/'.join(EW_BENCH)}: {market}")
    WINDOW = ("2026-01-01", "2026-09-11")
    BENCH = EW_BENCH[market]
    _ensure_data()
    all_txt = DATA_DIR / "instruments" / "all.txt"
    pool_txt = DATA_DIR / "instruments" / f"{market}.txt"
    if not pool_txt.is_file():
        build_custom_instruments(all_txt, pool_txt, boards=POOL_BOARDS[market])
    if not (DATA_DIR / "features" / BENCH.lower() / "close.day.bin").is_file():
        raise FileNotFoundError(
            f"等权基准 {BENCH} 不在 Volume——先跑 modal run modal_qlib_cn_a10g.py::build_star_chn_bench"
        )
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-batchA-star"},
        },
    )

    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }

    def bt(signal, topk, nd):
        strategy = {
            "class": "TopkDropoutStrategy",
            "module_path": "qlib.contrib.strategy",
            "kwargs": {"signal": signal, "topk": topk, "n_drop": nd, "forbid_all_trade_at_limit": False},
        }
        pm, _ = normal_backtest(
            strategy=strategy,
            executor=executor,
            start_time=WINDOW[0],
            end_time=WINDOW[1],
            account=100000000,
            benchmark=BENCH,
            exchange_kwargs=research_exchange(WINDOW[0], WINDOW[1], codes=market),
        )
        rep = pm["1day"][0]
        if rep.empty:
            raise RuntimeError(f"empty report top{topk}/nd{nd}")
        ra = risk_analysis(rep["return"] - rep["bench"] - rep["cost"])
        return {
            "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
            "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
            "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
        }

    print(f"[batchA*] 训练 {market}（{WINDOW[0]}~{WINDOW[1]} 窗口执行）...")
    cfg = _load_and_patch_cfg(
        MODEL_CFG["lgb158"], smoke=False, recent=True, long_train=True, label20=True, topk=20, nd=2, market=market
    )
    model = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
    dataset = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
    model.fit(dataset)
    pred = model.predict(dataset)
    n_day = pred.loc[WINDOW[0] : WINDOW[1]].index.get_level_values(0).nunique()
    n_inst = pred.loc[WINDOW[0] : WINDOW[1]].index.get_level_values(1).nunique()
    print(f"[batchA*] 预测覆盖 {n_day} 个交易日 / {n_inst} 只（窗口内）")

    results = {
        "window": f"{WINDOW[0]}~{WINDOW[1]}",
        "market": market,
        "bench": BENCH,
        "execution_protocol": "board_aware_open_v3",
        "note": "粗筛：差异<3pp视为噪声；只记 top3 候选；终审以批次C滚动为准",
        "universe": {"n_days": n_day, "n_instruments": n_inst},
    }
    grid = {}
    for tk in (10, 20, 50):
        for nd in (1, 2, 3):
            grid[f"top{tk}_nd{nd}"] = bt(pred, tk, nd)
            print(f"[batchA*] top{tk}/nd{nd}: {grid[f'top{tk}_nd{nd}']}")
    results["topk_nd_grid"] = grid
    ranked = sorted(grid.items(), key=lambda kv: kv[1]["excess_with_cost_annual"], reverse=True)
    results["top3"] = [k for k, _ in ranked[:3]]
    print(f"[batchA*] top3 候选: {results['top3']}")

    out = VOL_ROOT / f"batch_a_{market}"
    out.mkdir(parents=True, exist_ok=True)
    with (out / "results.json").open("w") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    vol.commit()
    return results


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=4 * 3600,
    max_containers=25,
)
def batch_b_one(spec: dict):
    """批次B worker：一个（起点/滑窗/超参）配置 = 一次训练 + 一次回测，16 任务全独立。

    注意：worker 内不经过 _load_and_patch_cfg(market=...)——那会并发重写池文件（Volume 竞态）；
    池文件与基准由 driver 预建，worker 只手动指定 handler instruments。
    """
    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.contrib.evaluate import risk_analysis
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    market, bench, tag = spec["market"], spec["bench"], spec["tag"]
    _ensure_data()
    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        skip_if_reg=True,
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-batchB"},
        },
    )
    cfg = _load_and_patch_cfg(MODEL_CFG["lgb158"], smoke=False, recent=True, long_train=True, label20=True)
    dh = cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]
    dh["instruments"] = market
    seg = cfg["task"]["dataset"]["kwargs"]["segments"]
    if spec.get("train_start"):  # B1/B2 expanding：自定义起点
        dh["start_time"] = f"{int(spec['train_start'])-1}-01-01"
        dh["fit_start_time"] = f"{spec['train_start']}-01-01"
        seg["train"] = [f"{spec['train_start']}-01-01", "2024-12-31"]
    elif spec.get("sliding"):  # B2 sliding：固定 6 年窗
        dh["start_time"] = "2017-01-01"
        dh["fit_start_time"] = "2018-01-01"
        seg["train"] = ["2018-01-01", "2024-12-31"]
    if spec.get("params"):  # B3 超参（默认 2016 起点，与串行版一致）
        cfg["task"]["model"]["kwargs"].update(spec["params"])
    m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
    ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
    m.fit(ds)
    pred = m.predict(ds)
    strategy = {
        "class": "TopkDropoutStrategy",
        "module_path": "qlib.contrib.strategy",
        "kwargs": {"signal": pred, "topk": 20, "n_drop": 2, "forbid_all_trade_at_limit": False},
    }
    # 执行统一走 BoardAwareExchange；不再按股票池使用单一 0.095/0.195 标量。
    pm, _ = normal_backtest(
        strategy=strategy,
        executor={
            "class": "SimulatorExecutor",
            "module_path": "qlib.backtest.executor",
            "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
        },
        start_time="2026-01-01",
        end_time="2026-09-11",
        account=100000000,
        benchmark=bench,
        exchange_kwargs=research_exchange("2026-01-01", "2026-09-11", codes=market),
    )
    rep = pm["1day"][0]
    if rep.empty:
        raise RuntimeError(f"[batchB-one] empty report {tag}")
    ra = risk_analysis(rep["return"] - rep["bench"] - rep["cost"])
    r = {
        "excess_with_cost_annual": round(float(ra.loc["annualized_return", "risk"]), 4),
        "ir": round(float(ra.loc["information_ratio", "risk"]), 3),
        "max_drawdown": round(float(ra.loc["max_drawdown", "risk"]), 4),
    }
    print(f"[batchB-one] {tag}: {r}")
    return {"tag": tag, **r}


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=8 * 3600,
)
def batch_b(lgb_trials: int = 12, market: str = "csi1000", bench: str = "SH000852"):
    """批次B（并行版，结果结构与串行版一致）：
    B1. 训练起点 {2011, 2013, 2016}；B2. expanding vs sliding（6 年滑窗）；
    B3. LGB 超参 12 组快搜（随机种子固定；默认 2016 起点，与串行版一致）。
    16 个任务相互独立（B2 expanding 即 B1 最优复用）→ 单次 .map() 8 并发。
    统一窗口 2026-01-01~2026-09-11。新池用各自等权基准；执行统一走 BoardAwareExchange。
    结果存 /vol/batch_b_<market>/（csi1000 保持 /vol/batch_b/，不覆盖旧结果）。"""
    import json
    import random

    if market in EW_BENCH:
        # driver 预建池文件（worker 不并发写，见 batch_b_one docstring）+ 基准存在性检查
        pool_txt = DATA_DIR / "instruments" / f"{market}.txt"
        if not pool_txt.is_file():
            build_custom_instruments(DATA_DIR / "instruments" / "all.txt", pool_txt, boards=POOL_BOARDS[market])
        bench = EW_BENCH[market]
        if not (DATA_DIR / "features" / bench.lower() / "close.day.bin").is_file():
            raise FileNotFoundError(
                f"等权基准 {bench} 不在 Volume——先跑 modal run modal_qlib_cn_a10g.py::build_star_chn_bench"
            )

    jobs = [{"market": market, "bench": bench, "tag": f"b1_{s}", "train_start": s} for s in ("2011", "2013", "2016")]
    jobs.append({"market": market, "bench": bench, "tag": "b2_sliding_6y", "sliding": True})
    rng = random.Random(7)  # 采样顺序与串行版一致
    for i in range(lgb_trials):
        jobs.append({"market": market, "bench": bench, "tag": f"b3_trial{i}", "params": dict(_sample_params(rng))})
    outs = list(batch_b_one.map(jobs))
    by_tag = {o["tag"]: {k: v for k, v in o.items() if k != "tag"} for o in outs}

    b1 = {s: by_tag[f"b1_{s}"] for s in ("2011", "2013", "2016")}
    best_start = max(b1, key=lambda k: b1[k]["excess_with_cost_annual"])
    b2 = {"expanding": b1[best_start], "sliding_6y": by_tag["b2_sliding_6y"]}
    b3 = {}
    for i, j in enumerate(jobs[4:]):
        b3[str(j["params"])] = by_tag[f"b3_trial{i}"]

    results = {
        "window": "2026-01-01~2026-09-11",
        "market": market,
        "bench": bench,
        "note": "粗筛：终审以批次C滚动为准",
        "parallel": {"n_jobs": len(jobs), "max_containers": 8},
        "b1_train_start": b1,
        "b2_window_mode": b2,
        "b2_note": f"expanding 即 B1 起点{best_start}的结果；sliding 固定 6 年窗",
        "b3_lgb_trials": b3,
        "b3_baseline_default_params": b1["2016"],
    }

    out = VOL_ROOT / ("batch_b" if market == "csi1000" else f"batch_b_{market}")
    out.mkdir(parents=True, exist_ok=True)
    with (out / "results.json").open("w") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    vol.commit()
    return results


CHENDITC_LATEST_URL = "https://github.com/chenditc/investment_data/releases/latest/download/qlib_bin.tar.gz"


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    # 2026-10-08 production retrain-day profiling peaked at ~9.1 GiB RSS.
    # 16 GiB preserves substantial headroom while avoiding a 32 GiB request.
    memory=16384,
    # The coordinator budgets three sequential workers plus the website stage.
    timeout=SIGNAL_WORKER_TIMEOUT_SECONDS,
    # Production has one canonical signal lineage. Queue accidental overlapping
    # manual/cron invocations instead of running duplicate heavy containers.
    max_containers=1,
    nonpreemptible=True,  # 每日信号是生产职责：抢占会导致当天无信号；保留可靠性优先语义
    retries=0,  # 由 07:30 补跑恢复，不把每个 90min 任务再扩成三倍预算。
)
def daily_standalone(
    topk: int = 10,
    nd: int = 1,
    market: str = "csi1000",
    csi1000_profile: str = None,
    paper_lineage: str = "canonical",
    overlay_asof: str = "",
):
    """Run one market's signal with a process-tree resource receipt."""
    import json
    import time
    import uuid

    from resource_sampler import ResourceSampler

    sampler = ResourceSampler(interval=2.0)
    sampler.start()
    try:
        result = _daily_standalone_impl(
            topk=topk,
            nd=nd,
            market=market,
            csi1000_profile=csi1000_profile,
            paper_lineage=paper_lineage,
            overlay_asof=overlay_asof,
        )
    except Exception as exc:
        resources = sampler.stop()
        try:
            path = VOL_ROOT / "metrics" / "signal_failures" / f"{market}-{int(time.time())}-{uuid.uuid4().hex[:8]}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "status": "FAILED",
                        "market": market,
                        "error_type": type(exc).__name__,
                        "error": str(exc)[:2000],
                        "resources": resources,
                    },
                    indent=2,
                    sort_keys=True,
                    allow_nan=False,
                )
                + "\n"
            )
            vol.commit()
        except Exception as record_exc:  # noqa: BLE001 - do not mask the signal error
            print(f"[daily] ⚠️ could not persist failure metrics: {record_exc}", flush=True)
        raise
    result["resources"] = sampler.stop()
    return result


def _daily_standalone_impl(
    topk: int = 10,
    nd: int = 1,
    market: str = "csi1000",
    csi1000_profile: str = None,
    paper_lineage: str = "canonical",
    overlay_asof: str = "",
):
    """每日信号：唯一自建 provider → 本地训练/推理 → top-k 信号。"""
    import hashlib
    import json
    import os
    import pickle

    import qlib
    from qlib.data import D
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    # ---- 1) 单一自建 provider：archive 优先，directory 仅作冻结历史 ----
    selected = _select_overlay_provider(overlay_asof or None)
    if selected is None:
        raise RuntimeError("no self-hosted provider snapshot is available; refusing a silent chenditc fallback")
    data_dir, provider_identity = selected
    cal_lines = (data_dir / "calendars" / "day.txt").read_text().strip().splitlines()
    print(
        f"[daily] 数据就绪（{provider_identity.get('provider_kind', 'provider')}）：日历 {cal_lines[0]} ~ "
        f"{cal_lines[-1]}（{len(cal_lines)} 个交易日），digest={provider_identity['archive_sha256'][:12]}"
    )

    # ---- 1b) 新池（chinext/star）：容器本地数据没有合成等权基准（chenditc 包不含），
    # 训练前必须用 board_rules.build_ew_bench_files 构建并与 Volume 研究路径共用同一实现 ----
    if market in EW_BENCH:
        from board_rules import build_ew_bench_files

        rep = build_ew_bench_files(data_dir, market)
        print(
            f"[daily] 合成基准 {rep['bench']} 已构建: {rep['n_symbols']} 只成分"
            f"（缺 bin {rep['n_bins_missing']}），最新 {rep['latest']:.4f}"
        )

    # ---- 2) 训练终审候选 ----
    if market in ("csi1000", "csi500", "csi300"):
        from csi1000_production_config import (
            CANONICAL_PAPER_LINEAGE,
            CANONICAL_PAPER_LINEAGES_BY_MARKET,
            CANONICAL_PROFILE,
            CANONICAL_PROFILES_BY_MARKET,
        )

        csi1000_profile = csi1000_profile or CANONICAL_PROFILES_BY_MARKET.get(market, CANONICAL_PROFILE)
        if paper_lineage == "canonical":
            paper_lineage = CANONICAL_PAPER_LINEAGES_BY_MARKET.get(market, CANONICAL_PAPER_LINEAGE)
    elif csi1000_profile is not None:
        raise ValueError("csi1000_profile is valid only for market in ('csi1000', 'csi500', 'csi300')")

    try:
        from qlib.workflow import R

        R.end_exp()
    except Exception:
        pass
    qlib.init(
        provider_uri=str(data_dir),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": "file:/tmp/mlruns", "default_exp_name": "qlib-cn-daily"},
        },
    )
    cfg = _load_and_patch_cfg(
        MODEL_CFG["lgb158"],
        smoke=False,
        recent=True,
        long_train=True,
        label20=True,
        topk=topk,
        nd=nd,
        market=market,
        provider_dir=str(data_dir),
        csi1000_profile=csi1000_profile,
    )
    production_lineage = cfg.get("_csi1000_production_manifest")
    calendar = read_trading_calendar(data_dir)
    asof = calendar[-1]
    pit_universe = None
    _expected_pit_counts = {"csi1000": 1000, "csi500": 500, "csi300": 300}
    if market in _expected_pit_counts:
        from csi1000_mvp_contract import pit_universe_snapshot

        pit_universe = pit_universe_snapshot(
            data_dir / "instruments" / f"{market}.txt",
            asof,
            expected_count=_expected_pit_counts[market],
        )
        print(
            f"[daily] {market.upper()} PIT universe PASS: {pit_universe['member_count']} members "
            f"asof={pit_universe['asof']} sha={pit_universe['membership_sha256'][:12]}"
        )
    # Today is a feature/prediction date, NEVER a training/validation label date.
    profile_horizon = int((production_lineage or {}).get("label_horizon", 20))
    configure_asof(cfg, calendar, asof, horizon=profile_horizon)
    runtime_lineage = _runtime_cache_lineage()
    signature = cache_signature(cfg, horizon=profile_horizon, runtime_lineage=runtime_lineage)
    cache_dir = VOL_ROOT / "live_models"
    cache_dir.mkdir(parents=True, exist_ok=True)
    model_file = cache_dir / f"{signature}.pkl"
    meta_file = cache_dir / f"{signature}.json"
    cache_state = reconcile_model_cache_pair(model_file, meta_file)
    if cache_state == "recovered_partial":
        # A Modal Volume commit can be interrupted between the pickle and JSON
        # becoming durable. This cache is reconstructible, so invalidate the
        # orphan and take the normal bootstrap/retrain path. The new complete
        # pair is committed together after model.fit below.
        print("[daily] 检测到不完整模型缓存（pkl/json 单边缺失），已失效并强制重训")
    saved = json.loads(meta_file.read_text()) if cache_state == "complete" else None
    if saved is not None and saved.get("signature") != signature:
        raise RuntimeError("Model cache signature mismatch")
    # R27: compare the current provider prefix against exactly the history that
    # the cached model could have seen. A newly appended bar is outside the
    # saved fit_asof cutoff and therefore does not invalidate the cache.
    cached_data_fingerprint = None
    data_revision = False
    if saved is not None:
        cached_data_fingerprint = provider_training_fingerprint(data_dir, market, saved["fit_asof"])
        data_revision = saved.get("data_fingerprint") != cached_data_fingerprint
        if data_revision:
            print(
                f"[daily] 历史数据指纹变化：cached={saved.get('data_fingerprint')} "
                f"current={cached_data_fingerprint}，强制重训"
            )
    # 重训节律（两池同步）：①无缓存 → bootstrap；②历史训练前缀发生修订 → 重训；
    # ③全局锚定时钟 due（origin=2026-09-18 bar，
    # 每 20 个交易日两池同日重训、fit 窗口完全一致）——若本 bar 已 fit（同日重跑）则跳过，
    # 避免无谓重训（review 2026-10-02：due 不看已 fit bar 会让 due 日重跑必重训 ~15 分钟）；
    # ③自 20-session 自愈兜底（错过 due 日时各池按自身节律恢复，下一全局 due 日重新对齐）
    train_now = (
        saved is None
        or data_revision
        or saved.get("production_lineage") != production_lineage
        or saved.get("horizon") != profile_horizon
        or (retrain_due_calendar(calendar, asof, interval=RETRAIN_EVERY_SESSIONS) and saved["fit_asof"] != asof)
        or should_retrain(calendar, asof, saved["fit_asof"], interval=RETRAIN_EVERY_SESSIONS)
    )
    if train_now:
        model_obj = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
        dataset = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        model_obj.fit(dataset)
        try:
            from qlib.workflow import R

            R.end_exp()
        except Exception:
            pass
        snapshot = {
            "signature": signature,
            "fit_asof": asof,
            "horizon": profile_horizon,
            "train": list(cfg["task"]["dataset"]["kwargs"]["segments"]["train"]),
            "valid": list(cfg["task"]["dataset"]["kwargs"]["segments"]["valid"]),
            "fit_start": cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]["fit_start_time"],
            "fit_end": cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]["fit_end_time"],
            "runtime_lineage": runtime_lineage,
            "data_fingerprint": provider_training_fingerprint(data_dir, market, asof),
            "production_lineage": production_lineage,
        }
        tmp_model = cache_dir / f".{signature}.{os.getpid()}.tmp"
        tmp_meta = cache_dir / f".{signature}.{os.getpid()}.json.tmp"
        try:
            with tmp_model.open("wb") as f:
                pickle.dump(model_obj, f, protocol=pickle.HIGHEST_PROTOCOL)
            snapshot["model_sha256"] = hashlib.sha256(tmp_model.read_bytes()).hexdigest()
            tmp_meta.write_text(json.dumps(snapshot, indent=2))
            os.replace(tmp_model, model_file)
            os.replace(tmp_meta, meta_file)
            vol.commit()
        finally:
            tmp_model.unlink(missing_ok=True)
            tmp_meta.unlink(missing_ok=True)
        saved = snapshot
        print(f"[daily] 模型已重训，训练结束={saved['train'][-1]} 验证结束={saved['valid'][-1]}")
    else:
        # Re-create the handler on fresh features but fit its processors ONLY on
        # the original model's training window. Otherwise daily refitting of
        # feature normalization changes the cached model's input distribution.
        if (
            saved.get("horizon") != profile_horizon
            or not saved.get("model_sha256")
            or saved.get("fit_end") != saved.get("train", [None, None])[-1]
            or saved.get("runtime_lineage") != runtime_lineage
            or saved.get("data_fingerprint") != cached_data_fingerprint
            or saved.get("production_lineage") != production_lineage
        ):
            raise RuntimeError("Invalid cached model split metadata")
        if hashlib.sha256(model_file.read_bytes()).hexdigest() != saved["model_sha256"]:
            raise RuntimeError("Corrupt cached model; refusing unsafe inference")
        opts = cfg["task"]["dataset"]["kwargs"]
        opts["segments"]["train"] = saved["train"]
        opts["segments"]["valid"] = saved["valid"]
        opts["handler"]["kwargs"]["fit_start_time"] = saved["fit_start"]
        opts["handler"]["kwargs"]["fit_end_time"] = saved["fit_end"]
        # Today's only test row has no matured label and is never used in fit.
        # Alpha158 features are causal and its infer processors are empty, so a
        # bounded lookback is sufficient.  The equivalence probe must pass
        # before this is enabled in production; retrain days use the full path.
        opts["segments"]["test"] = [asof, asof]
        opts["handler"]["kwargs"]["end_time"] = asof
        if os.environ.get("QLIB_SIGNAL_SHORT_WINDOW", "0") == "1":
            lookback = int(os.environ.get("QLIB_SIGNAL_LOOKBACK_SESSIONS", "180"))
            asof_index = calendar.index(asof)
            opts["handler"]["kwargs"]["start_time"] = calendar[max(0, asof_index - lookback)]
            print(
                f"[daily] short-window inference: {opts['handler']['kwargs']['start_time']}..{asof} "
                f"({min(lookback, asof_index)} sessions)",
                flush=True,
            )
        dataset = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
        with model_file.open("rb") as f:
            model_obj = pickle.load(f)
        print(f"[daily] 复用模型，训练日期={saved['fit_asof']}，距今未满 {RETRAIN_EVERY_SESSIONS} 交易日")

    training_contract = {
        "fit_asof": saved["fit_asof"],
        "horizon": saved["horizon"],
        "train_start": saved["train"][0],
        "train_end": saved["train"][1],
        "valid_start": saved["valid"][0],
        "valid_end": saved["valid"][1],
    }
    label_maturity = None
    if market in _expected_pit_counts:
        from csi1000_mvp_contract import validate_label_maturity

        label_maturity = validate_label_maturity(calendar, training_contract, asof)
        print(
            f"[daily] {label_maturity['horizon_sessions']}-session label maturity PASS: "
            f"train_end={label_maturity['train_end']} "
            f"valid_end={label_maturity['valid_end']} fit_asof={label_maturity['fit_asof']}"
        )

    pred = model_obj.predict(dataset, segment="test")
    if pred.empty:
        raise RuntimeError(f"No inference predictions for {asof}")
    predict_date = pred.index.get_level_values(0).max()
    if str(predict_date)[:10] != asof:
        raise RuntimeError(f"Inference date {predict_date} != latest bar {asof}")
    day = pred.loc[predict_date].dropna()
    if market in _expected_pit_counts and len(day) < int(0.9 * _expected_pit_counts[market]):
        raise RuntimeError(
            f"{market} inference coverage collapsed: {len(day)}/{_expected_pit_counts[market]} " "finite predictions"
        )
    from csi1000_tuner_core import deterministic_score_order

    # Freeze score desc / instrument asc at the production boundary.  The
    # unfiltered vector drives paper decisions; display filtering below does
    # not alter the portfolio planner input.
    ranking_order = deterministic_score_order(day.items())
    if pit_universe is not None:
        active_members = set(pit_universe["active_members"])
        outside_pit = sorted(str(inst) for inst in day.index if str(inst) not in active_members)
        if outside_pit:
            raise RuntimeError(f"CSI1000 prediction contains non-PIT members at {asof}: {outside_pit[:10]}")
    ranking_full = [[str(inst), float(day.loc[inst])] for inst in ranking_order]
    try:
        vol.reload()
    except Exception:
        pass
    paper_context = _paper_execution_context(
        data_dir,
        market,
        calendar,
        asof,
        lineage=paper_lineage,
    )
    print("[daily] ranking CSV + stateful paper-order context prepared")
    # PC04 v2: the public CSV and the paper planner share the same raw model
    # TopK.  T-close limit state is an informational annotation only; it must
    # never remove a name or backfill from rank topk+1.
    top = day.reindex(ranking_order[:topk])
    limit_annotations = None
    day_df = D.features(
        [str(x) for x in day.index],
        ["$close", "Ref($close,1)"],
        start_time=predict_date,
        end_time=predict_date,
        freq="day",
    )
    if len(day_df) > 0 and ("Ref($close,1)" in day_df.columns):
        day_ret = (day_df["$close"] / day_df["Ref($close,1)"] - 1).dropna()
        listing_dates = _board_listing_dates(data_dir, day.index)
        limited = board_aware_limited(day_ret, str(predict_date)[:10], listing_dates=listing_dates)
        annotated = sorted(str(inst) for inst in day.index if inst in limited)
        limit_annotations = {"informational_only": True, "instruments": annotated}
        print(f"[daily] T 收盘涨跌停提示 {len(annotated)} 只（不删榜、不补位）")

    # ---- 4) 组装 CSV 内容返回 ----
    csv_content = "rank,instrument,score\n" + "\n".join(
        f"{i},{inst},{score}" for i, (inst, score) in enumerate(top.items(), 1)
    )
    print(
        f"[daily] {predict_date} top{topk}（{market}，"
        f"{int((production_lineage or {}).get('label_horizon', 20))}日横截面相对强弱评分）:"
    )
    for rank, (inst, score) in enumerate(top.items(), 1):
        print(f"  {rank:>2}. {inst}  score={score:.4f}")

    # ---- 4b) 走势 JSON：每只入选股近 60 个交易日收盘价（网站 K 线数据源）----
    # ⚠️ 停牌日值为 NaN：json.dumps 默认输出裸 NaN 是非法 JSON，浏览器 JSON.parse 会整体失败
    # （2026-10-02 实证：创业板 chart 全灭）——必须 sanitize 成 null
    from chart_series import align_bin_values_to_calendar_tail

    chart = {"dates": cal_lines[-60:], "stocks": {}}
    for inst in top.index:
        close_bin = data_dir / "features" / str(inst).lower() / "close.day.bin"
        if close_bin.exists():
            start_index, values = _read_bin(close_bin)
            chart["stocks"][str(inst)] = align_bin_values_to_calendar_tail(
                start_index=start_index,
                values=values,
                calendar_length=len(cal_lines),
                window=60,
            )
    chart_json = json.dumps(chart, ensure_ascii=False)

    return {
        "date": str(predict_date)[:10],
        "topk": topk,
        "n_stocks": len(top),
        "csv_content": csv_content,
        "data_calendar_end": cal_lines[-1],
        "ranking_only": True,
        "rebalance_applied": False,
        "ranking_full": ranking_full,
        "paper_context": paper_context,
        "market": market,
        "model_fit_asof": saved["fit_asof"],
        "train_end": saved["train"][-1],
        "valid_end": saved["valid"][-1],
        "training_contract": training_contract,
        "label_maturity": label_maturity,
        "pit_universe": pit_universe,
        "provider_identity": provider_identity,
        "display_top20": [str(inst) for inst in top.index],
        "t_close_limit_annotations": limit_annotations,
        "retrained_today": train_now,
        "production_lineage": production_lineage,
        "chart_json": chart_json,
    }


def _load_latest_to_local():
    """下载最新 chenditc 包并解压到 /tmp/cn_data（daily_standalone 和 backfill 共用）。"""
    import shutil

    import requests

    from provider_archive import safe_extract_provider_archive

    data_dir = Path("/tmp/cn_data")
    if data_dir.exists():
        shutil.rmtree(data_dir)
    zip_path = Path("/tmp/chenditc_latest.tar.gz")
    extract = Path("/tmp/chenditc_extract")
    with requests.get(CHENDITC_LATEST_URL, stream=True, timeout=600) as r:
        r.raise_for_status()
        with zip_path.open("wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)
    if extract.exists():
        shutil.rmtree(extract)
    try:
        base = Path(safe_extract_provider_archive(zip_path, extract))
    except Exception:
        shutil.rmtree(extract, ignore_errors=True)
        raise
    shutil.move(str(base), str(data_dir))
    return data_dir


# ===================== 每日定时任务（Modal Cron，云端全自动） =====================
# 部署：  modal secret create github-push GITHUB_TOKEN=<你的PAT>   # 一次性
#         modal deploy modal_qlib_cn_a10g.py                        # 部署（含 cron）
# 停止：  modal app stop <app名> 或 modal delete <app名>
# 说明：  每个交易日早上 07:00（北京，周一~周五）云端自动：下载最新数据 → 训练终审候选
#         → 生成 top20 信号 → 经 GitHub API 直接写入仓库（无需 git 二进制/本地机器）
from github_config import GITHUB_REPO, SIGNAL_BRANCH


def _current_st_risk_snapshot(instruments: list[str], *, name_snapshots=None) -> dict:
    """Best-effort current risk-warning snapshot; never masquerades as fill certification.

    The canonical strategy is frozen, so this observation does NOT add a new ST
    selection filter.  It is published only as an explicit research-MVP risk
    boundary.  Source failure is surfaced as UNAVAILABLE rather than silently
    claiming the names are clean.

    Primary source is the Eastmoney ST board.  Its ``push2`` endpoint is
    occasionally IP-rate-limited, so a Tencent full-A-share name list is used
    as an independent fallback and filtered for names containing ``ST``.  Both
    sources are validated for non-empty, well-formed six-digit codes; only a
    transport outage on all sources permits the reference-only policy.
    """
    import re
    import time
    from datetime import datetime
    from zoneinfo import ZoneInfo

    import akshare as ak
    from requests.exceptions import (
        ConnectionError as RequestsConnectionError,
        Timeout as RequestsTimeout,
        HTTPError as RequestsHTTPError,
    )

    wanted = [str(x).upper() for x in instruments]
    primary_source = "akshare.stock_zh_a_st_em"
    backup_source = "akshare.stock_zh_a_spot_tx"

    def _failure_kind(exc: Exception) -> str:
        # Fail-open applies exclusively to transport failure. A malformed
        # response, missing codes or unknown HTTP status is NOT a legitimate
        # reason to ignore exchange risk on a public paper series.
        if isinstance(exc, (RequestsConnectionError, RequestsTimeout)):
            return "TRANSPORT"
        if isinstance(exc, RequestsHTTPError) and getattr(getattr(exc, "response", None), "status_code", None) in (
            502,
            503,
            504,
        ):
            return "TRANSPORT"
        return "INVALID_RESPONSE"

    def _normalize_code(value) -> str:
        text = str(value).strip()
        match = re.fullmatch(r"(?:[A-Za-z]{2})?(\d{6})(?:\.0)?", text)
        if match is None:
            raise RuntimeError(f"ST source returned invalid security code: {value!r}")
        return match.group(1)

    def _primary_codes() -> list[str]:
        frame = ak.stock_zh_a_st_em()
        code_col = next(
            (col for col in frame.columns if str(col).strip().lower() in ("代码", "证券代码", "code")),
            None,
        )
        if code_col is None:
            raise RuntimeError(f"ST source has no code column: {list(frame.columns)}")
        # A successful HTTP response is not automatically a trustworthy
        # snapshot: reject empty/partial/error payloads rather than
        # classifying unknown securities as ST-free.
        if frame.empty or frame[code_col].isna().any():
            raise RuntimeError("ST source returned empty or missing-code rows")
        return sorted({_normalize_code(value) for value in frame[code_col].tolist()})

    def _backup_codes() -> list[str]:
        fetcher = getattr(ak, "stock_zh_a_spot_tx", None)
        if fetcher is None:
            raise RuntimeError("backup ST source is unavailable")
        frame = fetcher()
        code_col = next(
            (col for col in frame.columns if str(col).strip().lower() in ("code", "代码", "证券代码")),
            None,
        )
        name_col = next(
            (col for col in frame.columns if str(col).strip().lower() in ("name", "名称", "股票名称", "证券简称")),
            None,
        )
        if code_col is None or name_col is None:
            raise RuntimeError(f"backup ST source missing code/name columns: {list(frame.columns)}")
        if frame.empty:
            raise RuntimeError("backup ST source returned empty rows")
        names = frame[name_col].astype(str).str.upper()
        st_rows = frame[names.str.contains("ST", na=False)]
        if st_rows.empty:
            raise RuntimeError("backup ST source returned no ST rows")
        codes = sorted({_normalize_code(value) for value in st_rows[code_col].tolist()})
        # Keep display data local to this cycle, outside risk metadata and paper state.
        if name_snapshots is not None:
            name_snapshots.append((frame, code_col, name_col))
        return codes

    sources = [(primary_source, _primary_codes)]
    if getattr(ak, "stock_zh_a_spot_tx", None) is not None:
        sources.append((backup_source, _backup_codes))

    failures: dict[str, dict[str, str]] = {}
    for source_name, fetcher in sources:
        if failures:
            print(f"[risk] ST switching to backup source={source_name}", flush=True)
        for attempt in (1, 2):
            try:
                codes = fetcher()
                st_codes = set(codes)
                matches = sorted(inst for inst in wanted if inst[2:] in st_codes)
                print(f"[risk] ST verified source={source_name} codes={len(codes)} matches={len(matches)}", flush=True)
                return {
                    "status": "SOURCE_SNAPSHOT_AVAILABLE",
                    "source": source_name,
                    "scope": "current risk-warning board snapshot",
                    "fetched_at_cst": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
                    "source_row_count": len(codes),
                    "top20_st": matches,
                    "top20_st_count": len(matches),
                    "selection_filter_applied": False,
                    "tradeability_certified": False,
                }
            except Exception as exc:  # pylint: disable=W0703
                kind = _failure_kind(exc)
                failures[source_name] = {
                    "kind": kind,
                    "detail": f"{type(exc).__name__}: {str(exc)[:180]}",
                }
                print(
                    f"[risk] ST source={source_name} attempt={attempt}/2 {kind}: "
                    f"{type(exc).__name__}: {str(exc)[:180]}"
                )
                if kind != "TRANSPORT":
                    break
                if attempt == 1:
                    time.sleep(5)

    failure_kind = (
        "INVALID_RESPONSE"
        if any(failure["kind"] == "INVALID_RESPONSE" for failure in failures.values())
        else "TRANSPORT"
    )
    detail = "; ".join(f"{source}:{failure['kind']}:{failure['detail']}" for source, failure in failures.items())[:500]
    return {
        "status": "UNAVAILABLE",
        "failure_kind": failure_kind,
        "source": primary_source,
        "scope": "current risk-warning board snapshot",
        "top20_st": [],
        "top20_st_count": None,
        "selection_filter_applied": False,
        "tradeability_certified": False,
        "detail": detail,
    }


def _is_one_session_provider_lag(detail: str) -> bool:
    """Return True only for a single-session upstream data lag.

    A missing provider release is an upstream availability event, not a cron
    computation failure.  The canonical T-close -> T+1-open contract still
    forbids publishing a stale signal, so the scheduled run must skip without
    advancing paper state and wait for the provider to backfill the session.
    Multi-session lags remain hard failures and require investigation.
    """
    return "got lag=1" in detail or "数据滞后 1 个交易日" in detail


def _skip_stale_data(signal_date: str, data_date: str, detail: str) -> dict:
    print(f"[cron] SKIPPED_STALE_DATA: {detail}")
    print("[cron] 上游缺少一个交易日的数据：不发布陈旧信号、不推进 paper state；" "等待数据源补发后回补该交易日")
    return {
        "status": "SKIPPED_STALE_DATA",
        "signal_date": signal_date,
        "data_date": data_date,
        "detail": detail,
    }


def _early_gate(cal, signal_date: str) -> str:
    """Gate 前移的预判定（成本优化，语义最小化）。

    唯一的零成本跳过路径：日历可用且确认 signal_date 非 A 股交易日——
    节假日无需下载 567MB 数据和跑两池推理（10-01~10-07 每天约 $0.5-1 纯浪费）。
    返回 "skip" 或 "proceed"。

    fail-open 语义（关键约束）：
    - cal=None（akshare 失败，含重试后仍失败）→ "proceed"——日历失败 ≠ 今天不是交易日，
      在降级模式下跳过会漏发信号（比浪费一次跑批严重得多）；照常跑两池，
      由 _publication_decision 的降级口径（fallback_days ≤12 publish / >12 raise）裁决。
    - 即：gate 前移只改变了"日历可用时的节假日"这一种情形的成本，其余一切路径行为不变。
    """
    if cal is None:
        return "proceed"
    return "skip" if signal_date not in cal else "proceed"


def _trading_days() -> list[str]:
    return sorted(_cn_trading_calendar())


def _previous_trading_day(day: str) -> str | None:
    prior = [item for item in _trading_days() if item < day]
    return prior[-1] if prior else None


def _next_trading_day(day: str) -> str | None:
    later = [item for item in _trading_days() if item > day]
    return later[0] if later else None


_CODE_SOURCE_SHA: str | None = None


def _code_source_sha() -> str:
    """Executable extension identity; construction failure blocks publication."""
    global _CODE_SOURCE_SHA
    if _CODE_SOURCE_SHA is None:
        from research_identity import source_manifest

        value = str(source_manifest("training")["sha256"])
        if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
            raise RuntimeError("code source identity is not a lowercase SHA256")
        _CODE_SOURCE_SHA = value
    return _CODE_SOURCE_SHA


def _paper_holding_symbols() -> tuple[set[str], set[str]]:
    """Symbols held or pending in the three canonical paper accounts.

    Retired index members must keep quotes until the paper account actually
    sells them; current membership alone is not a sufficient universe.
    """
    import json

    from csi1000_production_config import CANONICAL_PAPER_LINEAGES_BY_MARKET

    held: set[str] = set()
    pending: set[str] = set()
    for market, lineage in CANONICAL_PAPER_LINEAGES_BY_MARKET.items():
        path = _paper_state_path(market, lineage)
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        for symbol in payload.get("positions") or {}:
            held.add(str(symbol).upper())
        signal = payload.get("pending_signal") or {}
        for key in ("planned_buy", "planned_sell"):
            for symbol in signal.get(key) or []:
                pending.add(str(symbol).upper())
    return held | pending, held | pending


def _website_holding_symbols(root: Path) -> tuple[set[str], set[str]]:
    """Read the latest completed website account state (read-only mount)."""
    import json

    if not root.is_dir():
        return set(), set()
    states: dict[str, tuple[float, Path]] = {}
    for path in root.glob("*/*/csi*/full/final_state.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        market = path.parents[1].name
        if market not in states or mtime > states[market][0]:
            states[market] = (mtime, path)
    symbols: set[str] = set()
    for _, path in states.values():
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        symbols.update(str(symbol).upper() for symbol in (payload.get("positions") or {}))
        signal = payload.get("pending_signal") or {}
        for key in ("planned_buy", "planned_sell"):
            symbols.update(str(symbol).upper() for symbol in signal.get(key) or [])
    return symbols, symbols


def _ensure_overlay_for(trade_date: str) -> None:
    """Ensure the production provider for one date exists, building it if needed."""
    if not OVERLAY_PROVIDER_ROOT.is_dir():
        # Local unit tests and non-Volume callers have no production overlay mount.
        return
    from data_ingest.store import load_snapshot

    target = load_snapshot(OVERLAY_PROVIDER_ROOT, str(trade_date)[:10])
    if target is not None:
        return
    print(f"[overlay] {trade_date} missing; building the production provider archive", flush=True)
    ensure_overlay.remote(trade_date)


def _provider_failure_record(trade_date: str, exc: Exception, resources: dict, context: dict) -> None:
    import json
    import time
    import uuid

    from data_ingest.manifest import write_json

    path = VOL_ROOT / "provider_builds" / trade_date / f"failed-{int(time.time())}-{uuid.uuid4().hex[:8]}.json"
    payload = {
        "schema_version": 1,
        "status": "FAILED",
        "date": trade_date,
        "error_type": type(exc).__name__,
        "error": str(exc)[:2000],
        "failed_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "resources": resources,
        "context": context,
    }
    try:
        write_json(path, json.loads(json.dumps(payload, allow_nan=False)))
        vol.commit()
    except Exception as record_exc:  # noqa: BLE001 - failure path must not mask the build error
        print(f"[overlay] ⚠️ failed to persist failure record: {type(record_exc).__name__}: {record_exc}", flush=True)


@app.function(
    volumes={str(VOL_ROOT): vol, "/simulation": website_simulation_readonly},
    cpu=2,
    memory=8192,
    timeout=90 * 60,
    max_containers=1,
    nonpreemptible=False,
    retries=0,
)
def ensure_overlay(trade_date: str, refresh_memberships: bool = False):
    """Build one gate-passed provider archive in local scratch and publish it.

    The actual build lives in ``provider_build.build_provider_archive`` so the
    isolated read-only probe exercises the same code.  The Volume receives one
    archive, its manifest/calendar, and an immutable PASS receipt -- never a
    36k-file provider tree.
    """
    from provider_build import build_provider_archive

    vol.reload()
    paper_extra, paper_required = _paper_holding_symbols()
    website_extra, website_required = _website_holding_symbols(Path("/simulation"))
    extra_symbols = paper_extra | website_extra
    required_symbols = paper_required | website_required
    print(
        f"[overlay] holdings universe: extras={len(extra_symbols)} required={len(required_symbols)}",
        flush=True,
    )
    return build_provider_archive(
        OVERLAY_PROVIDER_ROOT,
        trade_date,
        commit_fn=vol.commit,
        extra_symbols=extra_symbols,
        required_symbols=required_symbols,
        refresh_memberships=refresh_memberships,
        require_qlib_smoke=True,
        failure_record_fn=_provider_failure_record,
        journal_root=VOL_ROOT,
        simulation_root=Path("/simulation"),
    )


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=4,
    memory=8192,
    timeout=1800,
    max_containers=1,
    retries=0,
)
def ensure_chenditc_provider(asof: str):
    """Download one chenditc release and cache it for all daily consumers.

    Returns ``READY`` only when the extracted provider's calendar ends exactly
    at ``asof``.  A stale/late release is reported as ``STALE``; the caller then
    uses the gate-passed overlay path instead.
    """
    import hashlib
    import shutil
    from pathlib import Path

    import requests

    from provider_archive import safe_extract_provider_archive
    from provider_cache import (
        CACHE_DIRNAME,
        calendar_end,
        install_provider,
        latest_release,
        select_cached_provider,
    )

    vol.reload()
    asof = str(asof)[:10]
    root = VOL_ROOT / CACHE_DIRNAME
    cached = select_cached_provider(asof, root)
    if cached is not None:
        return {**cached, "status": "READY"}

    release = latest_release()
    if str(release.get("tag", ""))[:10] < asof:
        return {
            "status": "STALE",
            "asof": asof,
            "calendar_end": str(release.get("tag", ""))[:10],
            "release": release.get("tag"),
            "published_at": release.get("published_at"),
            "reason": "release_tag_older_than_asof",
        }
    digest = release["digest"]
    digest_hex = release["digest_hex"]
    archive = Path("/tmp") / f"chenditc-{digest_hex[:16]}.tar.gz"
    extract = Path("/tmp") / f"chenditc-{digest_hex[:16]}"
    if extract.exists():
        shutil.rmtree(extract)
    written = 0
    actual = hashlib.sha256()
    with requests.get(release["url"], stream=True, timeout=(30, 180)) as response:
        response.raise_for_status()
        with archive.open("wb") as stream:
            for chunk in response.iter_content(8 * 1024 * 1024):
                actual.update(chunk)
                stream.write(chunk)
                written += len(chunk)
    if written != release["size"] or "sha256:" + actual.hexdigest() != digest:
        raise ValueError("chenditc release size/SHA256 mismatch")
    provider = Path(safe_extract_provider_archive(archive, extract))
    end = calendar_end(provider)
    if end != asof:
        return {
            "status": "STALE",
            "asof": asof,
            "calendar_end": end,
            "release": release["tag"],
            "published_at": release.get("published_at"),
        }
    descriptor = install_provider(
        provider,
        root,
        digest=digest,
        release=release["tag"],
        published_at=release.get("published_at"),
        source_url=release["url"],
        size=release["size"],
    )
    vol.commit()
    print(
        f"[provider] chenditc {asof} cached release={release['tag']} "
        f"digest={digest_hex[:16]} size={written // 1024**2}MiB",
        flush=True,
    )
    return {**descriptor, "status": "READY"}


def _asset_digest(value) -> str:
    """Normalize a provider digest to the website receipt's ``sha256:`` form."""
    text = str(value or "")
    return text if text.startswith("sha256:") else f"sha256:{text}"


def _postclose_marker_valid(
    marker, session_date: str, usage_date: str, *, verify_github: bool = True, verify_pages: bool = True
):
    """Verify a v2 postclose marker against provider/journal/website receipts.

    The production path verifies the public Volume, website and Pages without
    any token. ``verify_github`` is used only for the legacy profile.
    A legacy ``preopen_status`` marker is historical evidence only and is never
    accepted as completion for a v2 run.
    """
    import os

    from csi1000_mvp_contract import sha256_file
    from data_ingest.manifest import canonical_json, sha256_text
    from data_ingest.rebalance import snapshot_rebalance_error
    from data_ingest.store import load_snapshot
    from publication_journal import FilesystemStorage, PublicationJournal

    if not isinstance(marker, dict) or marker.get("schema_version") != 2:
        return False, "marker is not postclose schema v2"
    status = marker.get("status")
    if status != "COMPLETED" and not (PAGES_DIRECT_ENABLED and not verify_pages and status == "DATA_READY"):
        return False, "marker is not COMPLETED"
    if marker.get("session_date") != session_date or marker.get("usage_date") != usage_date:
        return False, "marker T/U dates changed"
    if marker.get("provider_calendar_end") != session_date:
        return False, "marker provider calendar is not the session date"
    if marker.get("journal_signal_date") != usage_date:
        return False, "marker journal signal date is not the usage date"
    if marker.get("website_latest_date") != session_date:
        return False, "marker website latest date is not the session date"
    snapshot = load_snapshot(OVERLAY_PROVIDER_ROOT, session_date)
    if snapshot is None:
        return False, "provider snapshot is missing"
    rebalance_error = snapshot_rebalance_error(snapshot, lambda day: load_snapshot(OVERLAY_PROVIDER_ROOT, day))
    if rebalance_error is not None:
        return False, rebalance_error
    provider = marker.get("provider") or {}
    snapshot_digest = _asset_digest(snapshot.digest)
    if _asset_digest(provider.get("digest")) != snapshot_digest:
        return False, "provider digest changed"
    if provider.get("calendar_end") != snapshot.calendar_end:
        return False, "provider calendar identity changed"
    current_release = _code_source_sha()
    if marker.get("release_source_sha256") != current_release:
        return False, "release source identity changed"
    if marker.get("code_source_sha256") != current_release:
        return False, "code source identity changed"
    storage = FilesystemStorage(VOL_ROOT, reload_fn=vol.reload, commit_fn=vol.commit)
    journal = PublicationJournal(storage)
    record = journal.load(usage_date)
    if record is None or record.get("stage") != "VOLUME_COMMITTED":
        return False, "signal journal is not VOLUME_COMMITTED"
    signal = marker.get("signal") or {}
    if signal.get("record_sha256") != sha256_text(canonical_json(record)):
        return False, "signal journal record changed"
    signal_files_sha256 = sha256_text(canonical_json(record["files"]))
    if PAGES_DIRECT_ENABLED and signal.get("files_sha256") != signal_files_sha256:
        return False, "Pages signal hashes differ from the journal"
    try:
        files, _states = journal.read_payloads(record)
        for market, entry in record["states"].items():
            path = VOL_ROOT / entry["path"]
            if not path.is_file() or sha256_file(path) != entry["sha256"]:
                return False, f"{market} paper state differs from journal post-state"
        if PAGES_DIRECT_ENABLED:
            frozen, public_files = public_store.read_snapshot(
                public_store.ROOT, session_date, usage_date, expected_digest=marker["public_snapshot"]["digest"],
            )
            if (
                frozen != marker["public_snapshot"]
                or frozen["kind"] != "daily"
                or frozen["provider_digest"] != snapshot_digest.removeprefix("sha256:")
                or frozen["source"] != current_release
                or any(public_files.get(Path(path).name) != content for path, content in files.items())
            ):
                return False, "public Volume snapshot differs from provider, release or signal journal"
        elif verify_github:
            token = os.environ.get("GITHUB_TOKEN")
            if not token:
                return False, "GITHUB_TOKEN unavailable for artifact verification"
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
            missing = journal.plan_completion(record, _github_existing_files(list(files), headers))
            if missing:
                return False, f"{len(missing)} published artifacts are missing"
    except Exception as exc:  # noqa: BLE001 - marker verification boundary
        return False, f"journal verification failed: {type(exc).__name__}: {exc}"
    try:
        status_fn = modal.Function.from_name(WEBSITE_APP_NAME, "status")
        result = status_fn.remote(current_release, snapshot_digest, session_date)
    except Exception as exc:  # noqa: BLE001 - cross-app receipt boundary
        return False, f"website receipt check failed: {type(exc).__name__}: {exc}"
    if not isinstance(result, dict) or result.get("status") not in (
        "PUBLISHED",
        "ALREADY_PUBLISHED",
        "RECOVERED_AFTER_PUBLICATION",
    ):
        return False, f"website receipt is not published: {result!r}"
    if _asset_digest(result.get("asset_digest")) != snapshot_digest:
        return False, "website receipt asset differs"
    if result.get("source_sha256") != current_release:
        return False, "website receipt release identity differs"
    if result.get("website_semantic_sha256") != marker.get("website_semantic_sha256"):
        return False, "website receipt semantic identity differs from marker"
    if result.get("account_contract_sha256") != marker.get("account_contract_sha256"):
        return False, "website receipt account contracts differ from marker"
    if result.get("latest_date") != session_date:
        return False, "website receipt latest date is not the session date"
    if PAGES_DIRECT_ENABLED and any(
        public_store.sha256(public_files[f"{market}_website_performance.json"].encode())
        != (result.get("markets") or {}).get(market, {}).get("series_sha256")
        for market in public_store.MARKETS
    ):
        return False, "public Volume NAV differs from the verified website receipt"
    if PAGES_DIRECT_ENABLED and verify_pages:
        try:
            verify_publish_receipt(
                marker.get("pages"), session_date, usage_date, snapshot_digest.removeprefix("sha256:"),
                signal_files_sha256, frozen["digest"],
            )
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            return False, f"public Pages verification failed: {exc}"
    return True, "receipts verified"


def _write_preopen_marker(status_path: Path, payload: dict) -> None:
    from data_ingest.manifest import write_json

    write_json(status_path, payload)
    vol.commit()


def _seal_pages_inputs(marker, journal, record):
    """Freeze exactly the public part of two already committed business receipts."""
    session, usage = marker["session_date"], marker["usage_date"]
    provider = _asset_digest(marker["provider"]["digest"])
    release = marker["release_source_sha256"]
    status = modal.Function.from_name(WEBSITE_APP_NAME, "status").remote(
        release, provider, session, include_publication_payload=True,
    )
    if (
        status.get("status") not in ("PUBLISHED", "ALREADY_PUBLISHED", "RECOVERED_AFTER_PUBLICATION")
        or status.get("source_sha256") != release
        or status.get("asset_digest") != provider
        or status.get("latest_date") != session
        or status.get("website_semantic_sha256") != marker["website_semantic_sha256"]
        or status.get("account_contract_sha256") != marker["account_contract_sha256"]
    ):
        raise RuntimeError("cannot seal public data without the matching validated website receipt")
    files, _ = journal.read_payloads(record)
    expected_paths = {f"quant/data/signals/{name}" for name in public_store.signal_names(usage)}
    if set(files) != expected_paths:
        raise ValueError("journal has an unexpected public signal file set")
    nav = status["publication_payload"]
    if set(nav) != set(public_store.MARKETS) or any(
        public_store.sha256(content.encode()) != status["markets"][market]["series_sha256"]
        for market, content in nav.items()
    ):
        raise ValueError("website returned NAV not bound to the validated receipt")
    path = VOL_ROOT / "public_name_map.csv"
    try:
        _, existing = public_store.read_snapshot(public_store.ROOT, session, usage)
        name_map = existing.get(public_store.NAME_MAP)
    except FileNotFoundError:
        from name_map_sync import read_cached_names

        name_map = read_cached_names(path).text
    frozen = public_store.append_day(
        public_store.ROOT, session, usage, provider.removeprefix("sha256:"), release,
        {Path(path).name: value for path, value in files.items()}, nav, name_map=name_map,
    )
    public_volume.commit()
    return frozen


def _complete_pages(marker, status_path, alert):
    import time

    session_date = marker["session_date"]
    usage_date = marker["usage_date"]
    provider_digest = _asset_digest(marker["provider"]["digest"]).removeprefix("sha256:")
    alert.data_ready = marker.get("status") == "DATA_READY"
    # Never let the evening check downgrade a credential or integrity failure
    # just because the business data had already been frozen.
    if marker.get("retryable_pages"):
        alert.stage = "清除上次发布告警标记"
        marker = dict(marker)
        marker.pop("retryable_pages")
        _write_preopen_marker(status_path, marker)
    alert.stage = "Pages 发布"
    try:
        pages = publish_pages.remote(
            session_date, usage_date, provider_digest, signal_files_sha256=marker["signal"]["files_sha256"],
            snapshot_sha256=marker["public_snapshot"]["digest"],
        )
    except Exception as exc:
        if alert.data_ready and alert.diagnosis(exc)[1]:
            alert.stage = "记录发布故障"
            _write_preopen_marker(status_path, {**marker, "retryable_pages": True})
            alert.stage = "Pages 发布"
        raise
    if pages.get("status") != "PUBLISHED":
        raise RuntimeError("Pages upload returned no verified production receipt")
    completed = {
        **marker,
        "status": "COMPLETED",
        "pages": pages,
        "stages": {**marker["stages"], "pages": "SUCCEEDED"},
        "completed_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    alert.stage = "写入最终发布回执"
    _write_preopen_marker(status_path, completed)
    release = pages["release"]
    print(f"[cron] {usage_date} public Pages verified at {release.get('build_sha256')}", flush=True)
    return completed


_INVOCATION_ORIGINS = frozenset({"NATURAL_SCHEDULE", "SCHEDULED_RECOVERY", "OPERATOR_OVERRIDE"})


def _validate_invocation_origin(invocation_origin: str) -> str:
    """Return a supported publication invocation origin or fail closed."""
    if invocation_origin not in _INVOCATION_ORIGINS:
        raise ValueError(f"unsupported invocation origin: {invocation_origin!r}")
    return invocation_origin


def _resolve_invocation_origin(
    invocation_origin: str,
    *,
    allow_lag: bool,
    signal_date_override: str,
    data_asof_override: str,
    refresh_provider: bool,
) -> str:
    """Derive direct manual calls and reject contradictory natural claims."""
    has_manual_arguments = bool(allow_lag or signal_date_override or data_asof_override or refresh_provider)
    if not invocation_origin:
        return "OPERATOR_OVERRIDE" if has_manual_arguments else "NATURAL_SCHEDULE"
    origin = _validate_invocation_origin(invocation_origin)
    if origin == "NATURAL_SCHEDULE" and has_manual_arguments:
        raise ValueError("NATURAL_SCHEDULE cannot carry operator-only date, lag, or provider-refresh arguments")
    return origin


def _signal_date_audit_message(signal_date: str, invocation_origin: str) -> str:
    """Build an unambiguous audit message for a coordinator-resolved date."""
    origin = _validate_invocation_origin(invocation_origin)
    event = {
        "NATURAL_SCHEDULE": "RESOLVED_USAGE_DATE",
        "SCHEDULED_RECOVERY": "SCHEDULED_RECOVERY",
        "OPERATOR_OVERRIDE": "OPERATOR_OVERRIDE",
    }[origin]
    return f"[cron] {event} signal_date={signal_date} origin={origin}"


def _provider_failure_files(session_date):
    """Identify later provider failures without relying on Volume timestamp precision."""
    folder = VOL_ROOT / "provider_builds" / session_date
    try:
        return sorted(p.name for p in folder.iterdir() if p.name.startswith("failed-") and p.suffix == ".json")
    except FileNotFoundError:
        return []


def _run_preopen_cycle(
    allow_lag: bool = False,
    signal_date_override: str = "",
    data_asof_override: str = "",
    refresh_provider: bool = False,
    *,
    invocation_origin: str,
    alert: AlertContext,
):
    """Single serialized T-close -> U-open publication coordinator.

    The 18:00 schedule and every manual/23:15 recovery entry reach this
    function through ``daily_cron`` (max_containers=1).  Provider, signal and
    website stages are independently idempotent; the v2 marker is written only
    after all three produced verifiable receipts.
    """
    import json
    import time
    import uuid
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from daily_pipeline import resolve_postclose_dates, run_daily_pipeline
    from publication_journal import FilesystemStorage, PublicationJournal
    from resource_sampler import ResourceSampler

    invocation_origin = _validate_invocation_origin(invocation_origin)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    # Only the serialized coordinator owns this advisory state. Invalidate it
    # before even resolving dates: a later attempt may itself fail at that step.
    hint = VOL_ROOT / "provider_builds" / "evening_alert.json"
    vol.reload()
    if hint.is_file():
        try:
            hint.unlink()
            vol.commit()
        except Exception as exc:
            # A diagnostic file must never block the actual recovery.
            print(f"[cron] cannot clear provider alert: {type(exc).__name__}", flush=True)
    calendar = _trading_days()
    dates = resolve_postclose_dates(
        calendar,
        now=now,
        session_override=data_asof_override,
        usage_override=signal_date_override,
    )
    if dates is None:
        return {"status": "SKIPPED_NON_TRADING_DAY", "session_date": now.date().isoformat()}
    session_date, usage_date = dates
    alert.session, alert.usage = dates
    alert.stage = "生产快照及回执检查"
    release_sha = _code_source_sha()
    status_path = VOL_ROOT / "postclose_status" / f"{usage_date}.json"
    if PAGES_DIRECT_ENABLED:
        public_volume.reload()
        public_store.check_next(public_store.ROOT, session_date, usage_date)
    if status_path.is_file():
        try:
            prior = json.loads(status_path.read_text())
        except Exception:
            prior = None
        valid, reason = _postclose_marker_valid(prior, session_date, usage_date, verify_pages=False)
        if valid:
            if PAGES_DIRECT_ENABLED:
                print(f"[cron] {usage_date} data receipts verified; checking Pages without recalculation", flush=True)
                return {"status": "COMPLETED", "marker": _complete_pages(prior, status_path, alert)}
            print(f"[cron] postclose marker verified ({reason}); retry skipped", flush=True)
            return {
                "status": "ALREADY_COMPLETED",
                "session_date": session_date,
                "usage_date": usage_date,
                "prior": prior,
            }
        print(f"[cron] postclose marker not sufficient ({reason}); continuing recovery", flush=True)

    alert.stage = "行情构建"
    try:
        provider = ensure_overlay.remote(session_date, refresh_memberships=refresh_provider)
    except Exception as exc:
        source = alert.provider_source(exc)
        if source and invocation_origin == "NATURAL_SCHEDULE" and not status_path.exists():
            from data_ingest.manifest import write_json

            failed = datetime.now(ZoneInfo("Asia/Shanghai"))
            try:
                vol.reload()  # Include the provider worker's committed failure record.
                write_json(
                    hint,
                    {
                        "origin": invocation_origin,
                        "session_date": session_date,
                        "usage_date": usage_date,
                        "failed_at": failed.strftime("%H:%M:%S"),
                        "source": source,
                        "provider_failures": _provider_failure_files(session_date),
                    },
                )
                vol.commit()
            except Exception as record_exc:
                print(f"[cron] cannot persist provider alert: {type(record_exc).__name__}", flush=True)
        raise
    if provider.get("status") not in ("PUBLISHED", "EXISTS", "SEALED"):
        raise RuntimeError(f"provider stage returned no PASS receipt: {provider}")
    print(
        f"[cron] provider {provider['status']} {session_date} digest={str(provider.get('digest'))[:16]}",
        flush=True,
    )

    alert.stage = "信号及网站收益计算"
    sampler = ResourceSampler(interval=2.0)
    sampler.start()
    try:
        result = run_daily_pipeline(
            lambda: _run_daily_signal_cycle(
                allow_lag,
                signal_date_override=usage_date,
                data_asof_override=session_date,
                invocation_origin=invocation_origin,
            ),
            lambda: _update_website_returns(expected_provider_end=session_date),
            sampler=sampler,
        )
    except Exception as exc:
        resources = sampler.stop()
        _write_preopen_marker(
            status_path,
            {
                "schema_version": 2,
                "status": "FAILED",
                "session_date": session_date,
                "usage_date": usage_date,
                "provider_calendar_end": session_date,
                "journal_signal_date": usage_date,
                "provider": provider,
                "error_type": type(exc).__name__,
                "error": str(exc)[:2000],
                "resources": resources,
                "failed_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        raise
    resources = sampler.stop()

    alert.stage = "账户日志及公开快照核对"
    storage = FilesystemStorage(VOL_ROOT, reload_fn=vol.reload, commit_fn=vol.commit)
    journal = PublicationJournal(storage)
    record = journal.load(usage_date)
    if record is None or record.get("stage") != "VOLUME_COMMITTED":
        raise RuntimeError("signals completed without a VOLUME_COMMITTED journal record")
    website_stage = (result.get("stages") or {}).get("website") or {}
    website_result = website_stage.get("result") or {}
    from data_ingest.manifest import canonical_json, sha256_text, write_json
    from research_identity import (
        account_contract_manifest,
        website_semantic_manifest,
    )
    from website_simulation import account_contract_for_market

    semantic_sha = website_result.get("website_semantic_sha256") or website_semantic_manifest()["sha256"]
    account_shas = website_result.get("account_contract_sha256") or {
        market: account_contract_manifest(account_contract_for_market(market))["sha256"]
        for market in ("csi300", "csi500", "csi1000")
    }
    marker = {
        "schema_version": 2,
        "status": "DATA_READY" if PAGES_DIRECT_ENABLED else "COMPLETED",
        "session_date": session_date,
        "usage_date": usage_date,
        "provider_calendar_end": provider.get("calendar_end"),
        "website_latest_date": website_result.get("latest_date") or session_date,
        "journal_signal_date": usage_date,
        # Legacy aliases remain readable; the canonical names above are used
        # by every new check and by the implementation report.
        "signal_date": usage_date,
        "data_asof": session_date,
        "provider": {
            "status": provider.get("status"),
            "digest": provider.get("digest"),
            "calendar_end": provider.get("calendar_end"),
            "receipt_sha256": provider.get("receipt_sha256"),
        },
        "signal": {
            "record_sha256": sha256_text(canonical_json(record)),
            "files_sha256": sha256_text(canonical_json(record["files"])),
            "stage": record.get("stage"),
            "github_commit": record.get("github_commit"),
        },
        "website": {
            "status": website_result.get("status"),
            "source_sha256": website_result.get("source_sha256") or release_sha,
            "asset_digest": website_result.get("asset_digest") or provider.get("digest"),
        },
        "release_source_sha256": release_sha,
        "code_source_sha256": release_sha,
        "website_semantic_sha256": semantic_sha,
        "account_contract_sha256": account_shas,
        "stages": {name: stage.get("status") for name, stage in (result.get("stages") or {}).items()},
        "resources": resources,
        "data_ready_at_utc" if PAGES_DIRECT_ENABLED else "completed_at_utc": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
        ),
    }
    metrics_path = VOL_ROOT / "metrics" / usage_date / f"{int(time.time())}-{uuid.uuid4().hex[:8]}.json"
    write_json(
        metrics_path,
        {
            "session_date": session_date,
            "usage_date": usage_date,
            "provider": provider,
            "resources": resources,
            "stages": result.get("stages") or {},
        },
    )
    if PAGES_DIRECT_ENABLED:
        marker["public_snapshot"] = _seal_pages_inputs(marker, journal, record)
    _write_preopen_marker(status_path, marker)
    if PAGES_DIRECT_ENABLED:
        marker = _complete_pages(marker, status_path, alert)
    print(f"[cron] ✅ {usage_date} publication receipts verified and postclose marker written", flush=True)
    return {**result, "marker": marker, "provider": provider}


def _evening_overrides(now=None):
    """Single T-close -> U-open resolver for manual/retry entries."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from daily_pipeline import resolve_postclose_dates

    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    return resolve_postclose_dates(_trading_days(), now=now)


@app.function(
    volumes={str(VOL_ROOT): vol, **_DAILY_PUBLIC_MOUNTS},
    schedule=modal.Cron("0 18 * * 1-5", timezone="Asia/Shanghai"),  # T 收盘后：T 数据 -> T NAV -> U 榜单
    # ⚠️ 此 schedule 行曾被重构编辑意外吞掉（2026-09-28 gate 上线时），导致 09-29 静默无调度——
    #    任何触碰此装饰器的编辑后必须运行 tests/test_cron_gate.py 的守护测试。
    secrets=[] if PAGES_DIRECT_ENABLED else [modal.Secret.from_name(_GH_SECRET_NAME := "github-push")],
    timeout=MAIN_TIMEOUT_SECONDS,
    nonpreemptible=True,  # 调度入口：被抢占则当天任务丢失；自身运行时间短，3x 成本增量极小
    # ⚠️ R02 序列化契约：max_containers=1 使 Modal 平台串行执行 daily_cron——23:15 补跑转发
    #    的调用必须排队等待当前运行结束，两个容器永不重叠。严禁提高此值：Volume 没有原子
    #    CAS，跨容器互斥只能由平台单执行保证；若必须并发，先引入外部锁服务并暂停自动发布。
    max_containers=1,
    retries=0,  # 23:15 入口负责恢复；不对最长 10.5h 的整条流水线叠加自动重试。
)
def daily_cron(
    allow_lag: bool = False,
    signal_date_override: str = "",
    data_asof_override: str = "",
    refresh_provider: bool = False,
    invocation_origin: str = "",
):
    """18:00 T-close primary publication (single self-hosted provider).

    The scheduler supplies no operator-only arguments, so an omitted origin is
    natural.  Backward-compatible direct calls with date/lag/refresh arguments
    are derived as operator overrides; an explicit contradictory natural claim
    fails before the coordinator performs any production work.
    """
    origin = _resolve_invocation_origin(
        invocation_origin,
        allow_lag=allow_lag,
        signal_date_override=signal_date_override,
        data_asof_override=data_asof_override,
        refresh_provider=refresh_provider,
    )
    with AlertContext(origin) as alert:
        return _run_preopen_cycle(
            allow_lag,
            signal_date_override=signal_date_override,
            data_asof_override=data_asof_override,
            refresh_provider=refresh_provider,
            invocation_origin=origin,
            alert=alert,
        )


def _readonly_verify(session_date: str, usage_date: str, alert: AlertContext):
    """Shared no-secret/no-write verification for 23:00 and next-day 07:00."""
    import json

    alert.stage = "发布回执检查"
    marker_path = VOL_ROOT / "postclose_status" / f"{usage_date}.json"
    vol.reload()
    if PAGES_DIRECT_ENABLED:
        public_volume_readonly.reload()
    if not marker_path.is_file():
        alert.stage = "发布回执缺失"
        if alert.origin == "EVENING_CHECK":
            from datetime import datetime
            from zoneinfo import ZoneInfo

            builds = VOL_ROOT / "provider_builds"
            hint = builds / "evening_alert.json"
            try:
                record = json.loads(hint.read_text())
                if (
                    isinstance(record, dict)
                    and record.get("provider_failures") == _provider_failure_files(session_date)
                    and not (OVERLAY_PROVIDER_ROOT / "archives" / session_date / "receipt.json").exists()
                ):
                    alert.inherit_provider_alert(record, datetime.now(ZoneInfo("Asia/Shanghai")))
            except (OSError, ValueError):
                pass  # Missing or ambiguous evidence retains the normal P1 alert.
        raise RuntimeError(
            f"[alert] postclose marker {usage_date} is missing "
            f"(session_date={session_date}, usage_date={usage_date})"
        )
    try:
        marker = json.loads(marker_path.read_text())
    except Exception as exc:
        raise RuntimeError(f"[alert] postclose marker {usage_date} is unreadable: {exc}") from exc
    valid, reason = _postclose_marker_valid(marker, session_date, usage_date, verify_github=False)
    if not valid:
        # Report only what the marker actually records; do not launch extra verification calls.
        alert.data_ready = (
            PAGES_DIRECT_ENABLED and isinstance(marker, dict) and marker.get("schema_version") == 2
            and marker.get("status") == "DATA_READY" and marker.get("session_date") == session_date
            and marker.get("usage_date") == usage_date and marker.get("provider_calendar_end") == session_date
            and marker.get("website_latest_date") == session_date and marker.get("journal_signal_date") == usage_date
            and marker.get("stages") == {"signals": "SUCCEEDED", "website": "SUCCEEDED"}
        )
        alert.retryable_pages = alert.data_ready and marker.get("retryable_pages") is True
        raise RuntimeError(
            f"[alert] postclose publication incomplete for usage_date={usage_date} "
            f"session_date={session_date}: {reason}"
        )
    return {
        "status": "OK",
        "session_date": session_date,
        "usage_date": usage_date,
        "provider_digest": _asset_digest((marker.get("provider") or {}).get("digest")),
        "journal_commit": (marker.get("signal") or {}).get("github_commit"),
        "release_source_sha256": marker.get("release_source_sha256"),
        "website_semantic_sha256": marker.get("website_semantic_sha256"),
        "account_contract_sha256": marker.get("account_contract_sha256"),
        "pages_deployment_id": (marker.get("pages") or {}).get("deployment_id"),
    }


@app.function(
    volumes={str(VOL_ROOT): vol_readonly, **_READONLY_PUBLIC_MOUNTS},
    cpu=1,
    memory=1024,
    timeout=5 * 60,
    schedule=modal.Cron("0 23 * * 1-5", timezone="Asia/Shanghai"),
    max_containers=1,
    retries=0,
)
def daily_postclose_check():
    """23:00 read-only alert: fail if the evening T/U receipts are incomplete.

    No publication secret, no write, no provider/training/signal/website
    worker.  A failure raises so the configured Modal email notifies the
    operator while there is still time for the 23:15 queued recovery.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from daily_pipeline import resolve_postclose_dates

    with AlertContext("EVENING_CHECK") as alert:
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        dates = resolve_postclose_dates(_trading_days(), now=now)
        if dates is None:
            return {"status": "SKIPPED_NON_TRADING_DAY", "session_date": now.date().isoformat()}
        session_date, usage_date = dates
        alert.session, alert.usage = dates
        return _readonly_verify(session_date, usage_date, alert)


@app.function(
    volumes={str(VOL_ROOT): vol_readonly, **_READONLY_PUBLIC_MOUNTS},
    cpu=1,
    memory=1024,
    timeout=BACKUP_TIMEOUT_SECONDS,
    schedule=modal.Cron("15 23 * * 1-5", timezone="Asia/Shanghai"),
    max_containers=1,
    retries=0,
)
def daily_evening_retry():
    """23:15 idempotent recovery, queued on the same single daily_cron entry.

    Read-only mount and no publication secret: this function can only inspect
    markers and forward to the coordinator.  It never runs a heavy stage.
    """
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from daily_pipeline import resolve_postclose_dates

    with AlertContext("SCHEDULED_RECOVERY") as alert:
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        dates = resolve_postclose_dates(_trading_days(), now=now)
        if dates is None:
            return {"status": "SKIPPED_NON_TRADING_DAY", "session_date": now.date().isoformat()}
        session_date, usage_date = dates
        alert.session, alert.usage = dates
        alert.stage = "自动恢复回执检查"
        if PAGES_DIRECT_ENABLED:
            public_volume_readonly.reload()
        marker_path = VOL_ROOT / "postclose_status" / f"{usage_date}.json"
        if marker_path.is_file():
            try:
                marker = json.loads(marker_path.read_text())
            except Exception:
                marker = None
            valid, reason = _postclose_marker_valid(marker, session_date, usage_date, verify_github=False)
            if valid:
                print(f"[cron] postclose already complete for {usage_date} ({reason}); retry skipped", flush=True)
                return {
                    "status": "ALREADY_COMPLETED",
                    "session_date": session_date,
                    "usage_date": usage_date,
                }
            print(f"[cron] postclose marker not sufficient ({reason}); queueing recovery", flush=True)
        alert.stage = "自动恢复协调器调用"
        return daily_cron.remote(
            allow_lag=False,
            signal_date_override=usage_date,
            data_asof_override=session_date,
            refresh_provider=True,
            invocation_origin="SCHEDULED_RECOVERY",
        )


@app.function(
    volumes={str(VOL_ROOT): vol_readonly, **_READONLY_PUBLIC_MOUNTS},
    cpu=1,
    memory=1024,
    timeout=5 * 60,
    schedule=modal.Cron("0 7 * * 1-5", timezone="Asia/Shanghai"),
    max_containers=1,
    retries=0,
)
def daily_readonly_check():
    """07:00 next-morning final read-only verification of U/T receipts.

    This function has no publication secret and mounts the production Volume
    read-only.  It raises on any missing/mismatched receipt so Modal marks the
    scheduled run failed and the operator sees an explicit stale/aborted state
    2.5 hours before the open.  It never starts another heavy path.
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from daily_pipeline import resolve_check_dates

    with AlertContext("MORNING_CHECK") as alert:
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        dates = resolve_check_dates(_trading_days(), now=now)
        if dates is None:
            return {"status": "SKIPPED_NON_TRADING_DAY", "usage_date": now.date().isoformat()}
        session_date, usage_date = dates
        alert.session, alert.usage = dates
        return _readonly_verify(session_date, usage_date, alert)


def _update_website_returns(expected_provider_end: str | None = None):
    """Call the deployed website worker only when both code identities agree."""
    import sys

    # The serialized production entry runs from /root; identity must be loaded
    # from its original tree so its default repository root remains correct.
    try:
        from research_identity import source_manifest
    except ModuleNotFoundError:
        sys.path.insert(0, "/root/qlib/quant/code/execution")
        from research_identity import source_manifest

    expected_source = source_manifest("training")["sha256"]
    worker = modal.Function.from_name(WEBSITE_APP_NAME, "daily")
    result = worker.remote(
        expected_source_sha256=expected_source,
        expected_provider_end=expected_provider_end or "",
    )
    if (
        not isinstance(result, dict)
        or result.get("status") not in ("PUBLISHED", "ALREADY_PUBLISHED", "RECOVERED_AFTER_PUBLICATION")
        or result.get("source_sha256") != expected_source
    ):
        raise RuntimeError("website publication did not return a matching successful receipt")
    return result


def _run_daily_signal_cycle(
    allow_lag: bool = False,
    signal_date_override: str | None = None,
    data_asof_override: str | None = None,
    *,
    invocation_origin: str,
):
    """云端全自动每日信号：三市场 canonical 与独立 paper state。

    ``allow_lag`` is an explicit operator override for a single-session
    upstream data lag.  It publishes the ranking only; the existing paper
    pending order is frozen and no new paper order is invented.  Scheduled
    cron calls use the default ``False`` and remain fail-closed.

    每次发布（R01 多市场快照校验 + R02 事务日志）：
      - quant/data/signals/<date>_top20_lgb158[_csi500|_csi300].csv
      - quant/data/signals/<date>_chart[_csi500|_csi300].json
      - quant/data/signals/<date>_paper_portfolio[_csi500|_csi300].json
      - quant/data/signals/<date>_mvp_metadata[_csi500|_csi300].json

    Volume journal 先冻结全部载荷及哈希，再落盘三池状态；任何中断均按
    冻结载荷恢复。旧 profile 保留 GitHub 提交阶段，生产不写 GitHub。
    跨运行互斥由装饰器 max_containers=1 的平台单执行保证（本函数内不得引入
    Volume 文件锁等非原子互斥）；journal 是串行执行内的单写者状态机。
    ChiNext 日更暂时停用；研究函数和历史 artifacts 保留，待新模型重新通过
    production gate 后再显式恢复 scheduled publication。"""
    import os
    import uuid
    from datetime import date, datetime
    from zoneinfo import ZoneInfo

    # ---- gate 前移：先拿日历做零成本预判定，非交易日直接 return ----
    # CSI1000 canonical 已冻结为严格 T-close -> T+1-open，因此交易日历不可验证时
    # 直接 fail closed，不再为暂停的卫星池保留 generic fail-open 调度。
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if signal_date_override:
        signal_date = str(signal_date_override)[:10]
        today = date.fromisoformat(signal_date)
        print(_signal_date_audit_message(signal_date, invocation_origin))
    else:
        _validate_invocation_origin(invocation_origin)
        signal_date = today.isoformat()
    try:
        cal = _cn_trading_calendar()
    except Exception as e:  # pylint: disable=W0703
        raise RuntimeError("CSI1000 Stage-B canonical requires a verified trading calendar") from e

    # ---- R02: 先恢复/校验中断的 publication，再决定今天的流程 ----
    # 平台已以 max_containers=1 串行化本函数（含 08:00 补跑转发的调用），
    # 因此这里无需、也不允许再加任何跨容器锁；invocation_id 仅作审计标识。
    from csi1000_production_config import (
        CANONICAL_ND_BY_MARKET,
        CANONICAL_PAPER_LINEAGE,
        CANONICAL_PAPER_LINEAGES_BY_MARKET,
        CANONICAL_PROFILE,
        CANONICAL_PROFILES_BY_MARKET,
        CANONICAL_TOPK_BY_MARKET,
        profile_manifest,
    )
    from publication_journal import FilesystemStorage, PublicationJournal

    invocation_id = uuid.uuid4().hex
    headers = None
    if not PAGES_DIRECT_ENABLED:
        token = os.environ["GITHUB_TOKEN"]
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    storage = FilesystemStorage(VOL_ROOT, reload_fn=vol.reload, commit_fn=vol.commit)
    journal = PublicationJournal(storage)
    try:
        storage.reload()
    except Exception as exc:  # pylint: disable=W0703
        raise RuntimeError("volume reload failed; refusing to publish or advance paper state") from exc

    # ---- R02/B06: 严格跨日哈希链（在恢复写入/任何 paper 副作用之前）----
    journal.verify_chain_integrity()

    incomplete = journal.incomplete_records()
    if incomplete:
        candidate = incomplete[0]
        print(
            f"[cron] 发现未完成 publication {candidate['signal_date']}"
            f"（stage={candidate['stage']}），先按冻结载荷恢复"
        )
        record = journal.load(candidate["signal_date"])
        if record is not None and record["stage"] != "VOLUME_COMMITTED":
            _complete_journal_publication(record, journal, headers)
        elif record is not None:
            _verify_committed_record(record, journal, headers)
        if candidate["signal_date"] == signal_date:
            _update_code_name_map(headers)
            from daily_pipeline import existing_publication_result

            return existing_publication_result(record, journal, recovered=True)

    # ---- R02/B06: 严格跨日哈希链 + 账户状态锚点校验 ----
    # 必须在任何 paper 状态加载、训练、发布副作用之前执行；任一市场偏离
    # 逐条连续链（含未锚定的现存状态）立即 fail-closed。
    journal.check_paper_state_entry(
        {
            market: str(_paper_state_path(market, CANONICAL_PAPER_LINEAGES_BY_MARKET[market]).relative_to(VOL_ROOT))
            for market in ("csi1000", "csi500", "csi300")
        }
    )

    committed = journal.load(signal_date)
    if committed is not None and committed["stage"] == "VOLUME_COMMITTED":
        _verify_committed_record(committed, journal, headers)
        _update_code_name_map(headers)
        print(f"[cron] {signal_date} publication 已提交且校验一致；无需重复运行")
        from daily_pipeline import existing_publication_result

        return existing_publication_result(committed, journal)

    early = _early_gate(cal, signal_date)
    if early == "skip":
        print(f"[cron] {signal_date} 非 A 股交易日（假日），gate 前移零成本跳过；最近排名见最近一份已发布信号")
        return {"status": "SKIPPED_NON_TRADING_DAY", "signal_date": signal_date}

    print(f"[cron] {signal_date} 为交易日——启动 CSI1000/500/300 canonical")

    try:
        res = daily_standalone.remote(
            topk=CANONICAL_TOPK_BY_MARKET["csi1000"],
            nd=CANONICAL_ND_BY_MARKET["csi1000"],
            market="csi1000",
            csi1000_profile=CANONICAL_PROFILE,
            paper_lineage=CANONICAL_PAPER_LINEAGE,
            overlay_asof=data_asof_override or "",
        )
        res_csi500 = daily_standalone.remote(
            topk=CANONICAL_TOPK_BY_MARKET["csi500"],
            nd=CANONICAL_ND_BY_MARKET["csi500"],
            market="csi500",
            csi1000_profile=CANONICAL_PROFILES_BY_MARKET["csi500"],
            paper_lineage=CANONICAL_PAPER_LINEAGES_BY_MARKET["csi500"],
            overlay_asof=data_asof_override or "",
        )
        res_csi300 = daily_standalone.remote(
            topk=CANONICAL_TOPK_BY_MARKET["csi300"],
            nd=CANONICAL_ND_BY_MARKET["csi300"],
            market="csi300",
            csi1000_profile=CANONICAL_PROFILES_BY_MARKET["csi300"],
            paper_lineage=CANONICAL_PAPER_LINEAGES_BY_MARKET["csi300"],
            overlay_asof=data_asof_override or "",
        )
    except Exception as csi_err:  # pylint: disable=W0703
        raise RuntimeError(
            "CSI1000/500/300 canonical daily_standalone failed: " f"{type(csi_err).__name__}: {str(csi_err)[:300]}"
        ) from csi_err
    data_date = res["date"]
    print(f"[cron] 数据日历至 {data_date}")
    print(f"[cron] 信号日期 {signal_date}（基于数据日 {data_date} 的收盘数据）")

    # 完整发布判定（交易日 gate + 数据新鲜度，交易日口径，见 _publication_decision docstring）：
    # 此处 skip 分支只在日历口径差异时兜底触发；主路径已在上方预判定
    fallback_days = (today - datetime.strptime(data_date, "%Y-%m-%d").date()).days
    action, detail = _publication_decision(cal, data_date, signal_date, fallback_days)
    print(f"[cron] {detail}")
    if action == "skip":
        return {"status": "SKIPPED_NON_TRADING_DAY", "signal_date": signal_date}
    if action == "raise":
        if _is_one_session_provider_lag(detail):
            if not allow_lag:
                return _skip_stale_data(signal_date, data_date, detail)
            print("[cron] OPERATOR_OVERRIDE lag=1: publishing ranking only; paper pending stays frozen")
            detail = "⚠️ OPERATOR_OVERRIDE lag=1 ranking-only; paper pending frozen: " f"{detail}"
            action = "publish"
        else:
            raise RuntimeError(detail)

    # CSI1000 Stage-B winner is stricter than the legacy generic gate:
    # it must preserve the frozen T-close -> T+1-open contract exactly.
    csi_action, csi_detail = _csi1000_canonical_publication_decision(cal, res["date"], signal_date)
    print(f"[cron] {csi_detail}")
    if csi_action == "skip":
        return {"status": "SKIPPED_NON_TRADING_DAY", "signal_date": signal_date}
    if csi_action == "raise":
        if _is_one_session_provider_lag(csi_detail):
            if not allow_lag:
                return _skip_stale_data(signal_date, data_date, csi_detail)
            print("[cron] OPERATOR_OVERRIDE lag=1: publishing ranking only; paper pending stays frozen")
            csi_detail = "⚠️ OPERATOR_OVERRIDE lag=1 ranking-only; paper pending frozen: " f"{csi_detail}"
            csi_action = "publish"
        else:
            raise RuntimeError(csi_detail)

    # R01: each market must independently prove lag=0 freshness, matching
    # provider calendar end and an identical immutable snapshot (archive +
    # calendar SHA256).  Runs before any artifact/paper/volume work.
    multi_action, multi_detail = validate_multi_market_publication(
        {"csi1000": res, "csi500": res_csi500, "csi300": res_csi300},
        signal_date,
        cal,
        allow_lag=allow_lag,
    )
    print(f"[cron] {multi_detail}")
    if multi_action == "skip":
        return {"status": "SKIPPED_NON_TRADING_DAY", "signal_date": signal_date}
    if multi_action == "raise":
        if not allow_lag and _is_one_session_provider_lag(multi_detail):
            return _skip_stale_data(signal_date, data_date, multi_detail)
        raise RuntimeError(multi_detail)

    ranking_only = sum(1 for day in cal if data_date < day < signal_date) == 1

    # R28: build stateful paper artifacts only after the data/publication gate
    # has passed.  State is proposed now but persisted only after immutable
    # GitHub publication succeeds.
    paper_proposals = {}
    name_snapshots = []
    paper_enabled = cal is not None and signal_date in cal
    if not paper_enabled:
        print("[cron] ⚠️ 交易日历不可确认，排名按既有 fail-open 规则发布，但 paper orders/state 不推进")
    files = {}
    files[f"quant/data/signals/{signal_date}_top20_lgb158.csv"] = res["csv_content"]
    files[f"quant/data/signals/{signal_date}_chart.json"] = res["chart_json"]
    files[f"quant/data/signals/{signal_date}_top20_lgb158_csi500.csv"] = res_csi500["csv_content"]
    files[f"quant/data/signals/{signal_date}_chart_csi500.json"] = res_csi500["chart_json"]
    files[f"quant/data/signals/{signal_date}_top20_lgb158_csi300.csv"] = res_csi300["csv_content"]
    files[f"quant/data/signals/{signal_date}_chart_csi300.json"] = res_csi300["chart_json"]
    if paper_enabled:
        # Winner-only state: never inherit the pre-promotion baseline account
        # or its pending orders. Public artifact names stay canonical.
        paper_proposals["csi1000"] = _apply_paper_portfolio(
            res,
            signal_date,
            topk=CANONICAL_TOPK_BY_MARKET["csi1000"],
            nd=CANONICAL_ND_BY_MARKET["csi1000"],
            lineage=CANONICAL_PAPER_LINEAGE,
            verified_calendar=cal,
            ranking_only=ranking_only,
            name_snapshots=name_snapshots,
        )
        files[f"quant/data/signals/{signal_date}_paper_portfolio.json"] = paper_proposals["csi1000"]["artifact_json"]

        from csi1000_mvp_contract import build_mvp_metadata, dumps_metadata

        # Use the exact observation frozen with the pending order; never run
        # a second ST query with possibly different contents or time of day.
        risk = {
            "st": paper_proposals["csi1000"]["risk_st"],
            "execution_st_policy": paper_proposals["csi1000"]["artifact"]["execution_st_policy"],
            "usage_day_suspension": {
                "status": "NOT_INDEPENDENTLY_VERIFIED_PREOPEN",
                "scope": signal_date,
                "selection_filter_applied": False,
                "tradeability_certified": False,
                "note": (
                    "Execution-day suspension cannot be certified from the prior close package. "
                    "Paper settlement waits for the later provider refresh and records blocked orders."
                ),
            },
            "tradeability_certified": False,
        }
        mvp_metadata = build_mvp_metadata(
            signal_csv=res["csv_content"],
            ranking_full=res["ranking_full"],
            signal_data_date=res["date"],
            usage_date=signal_date,
            provider=res["provider_identity"],
            pit_universe=res["pit_universe"],
            label_maturity=res["label_maturity"],
            production_lineage=res["production_lineage"],
            expected_lineage=profile_manifest(CANONICAL_PROFILE),
            paper=paper_proposals["csi1000"]["artifact"],
            risk=risk,
            publication_detail=csi_detail,
            market="csi1000",
            t_close_limit_annotations=res.get("t_close_limit_annotations"),
        )
        files[f"quant/data/signals/{signal_date}_mvp_metadata.json"] = dumps_metadata(mvp_metadata)

        for extra_mkt, extra_res in (("csi500", res_csi500), ("csi300", res_csi300)):
            extra_profile = CANONICAL_PROFILES_BY_MARKET[extra_mkt]
            extra_lineage = CANONICAL_PAPER_LINEAGES_BY_MARKET[extra_mkt]
            paper_proposals[extra_mkt] = _apply_paper_portfolio(
                extra_res,
                signal_date,
                topk=CANONICAL_TOPK_BY_MARKET[extra_mkt],
                nd=CANONICAL_ND_BY_MARKET[extra_mkt],
                lineage=extra_lineage,
                verified_calendar=cal,
                ranking_only=ranking_only,
                name_snapshots=name_snapshots,
            )
            files[f"quant/data/signals/{signal_date}_paper_portfolio_{extra_mkt}.json"] = paper_proposals[extra_mkt][
                "artifact_json"
            ]
            extra_risk = {
                "st": paper_proposals[extra_mkt]["risk_st"],
                "execution_st_policy": paper_proposals[extra_mkt]["artifact"]["execution_st_policy"],
                "usage_day_suspension": dict(risk["usage_day_suspension"]),
                "tradeability_certified": False,
            }
            extra_meta = build_mvp_metadata(
                signal_csv=extra_res["csv_content"],
                ranking_full=extra_res["ranking_full"],
                signal_data_date=extra_res["date"],
                usage_date=signal_date,
                provider=extra_res["provider_identity"],
                pit_universe=extra_res["pit_universe"],
                label_maturity=extra_res["label_maturity"],
                production_lineage=extra_res["production_lineage"],
                expected_lineage=profile_manifest(extra_profile),
                paper=paper_proposals[extra_mkt]["artifact"],
                risk=extra_risk,
                publication_detail=multi_detail,
                market=extra_mkt,
                t_close_limit_annotations=extra_res.get("t_close_limit_annotations"),
            )
            files[f"quant/data/signals/{signal_date}_mvp_metadata_{extra_mkt}.json"] = dumps_metadata(extra_meta)

    # ---- R02 critical section: freeze intent -> publish -> persist ----
    # Serialized by max_containers=1; no cross-container lock is acquired here.
    import hashlib

    state_entries = {}
    for market, proposal in paper_proposals.items():
        state_path = Path(proposal["state_path"])
        prior = state_path.read_bytes() if state_path.exists() else None
        state_entries[market] = {
            "path": str(state_path.relative_to(VOL_ROOT)),
            "prior_sha256": hashlib.sha256(prior).hexdigest() if prior is not None else None,
            "content": proposal["state_json"],
        }
    record = journal.load(signal_date)
    if record is None:
        from daily_pipeline import publication_context

        journal.prepare(
            signal_date,
            invocation_id,
            files,
            state_entries,
            publication_context=publication_context(files, signal_date),
        )
        record = journal.load(signal_date)
    if record["stage"] != "VOLUME_COMMITTED":
        _complete_journal_publication(record, journal, headers)
    else:
        _verify_committed_record(record, journal, headers)

    _update_code_name_map(headers, name_snapshots=name_snapshots)
    print(f"[cron] ✅ {signal_date} 三池 canonical 已按 journal 发布并提交")
    return {
        "status": "PUBLISHED_OPERATOR_OVERRIDE" if ranking_only else "PUBLISHED",
        "signal_date": signal_date,
        "data_date": data_date,
        "publication_mode": "OPERATOR_OVERRIDE" if ranking_only else "CANONICAL_T1",
    }


def _github_existing_files(paths, headers):
    """Return current repo bytes per artifact path (None when absent).

    # 同日重跑按文件幂等：与冻结哈希一致的已发布文件保留；缺失的按冻结载荷补发；
    # 内容不同的走 BLOCKED_MANUAL_RECOVERY，绝不改写不可变历史。
    """
    import base64

    import requests

    result = {}
    for path in paths:
        api = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path}"
        exist = requests.get(api, headers=headers, timeout=30)
        if exist.status_code == 200:
            result[path] = base64.b64decode(exist.json()["content"])
        elif exist.status_code == 404:
            result[path] = None
        else:
            raise RuntimeError(f"Cannot check existing artifact {path}: HTTP {exist.status_code}")
    return result


def _complete_journal_publication(record, journal, headers):
    """Idempotently finish PREPARED/GITHUB_PUBLISHED stages from frozen payloads (R02).

    Runs inside the platform-serialized daily_cron (max_containers=1); content
    is never regenerated here: payloads were hashed and frozen at PREPARED
    time; already published bytes must match those hashes or the run fails
    closed with BLOCKED_MANUAL_RECOVERY.
    """
    import os

    from github_commit import push_files

    files, states = journal.read_payloads(record)
    if headers is not None:
        published = _github_existing_files(list(files), headers)
        missing = journal.plan_completion(record, published)
        print(
            f"[cron] journal {record['signal_date']}: stage={record['stage']}, "
            f"published={len(files) - len(missing)}/{len(files)}"
        )
        if missing:
            commit_sha = push_files(
                token=os.environ["GITHUB_TOKEN"],
                repo=GITHUB_REPO,
                branch=SIGNAL_BRANCH,
                files={path: files[path] for path in missing},
                message=(
                    f"chore(signal): {record['signal_date']} repair/publish " f"{len(missing)} signal artifacts (cron)"
                ),
            )
            record = journal.mark(record, "GITHUB_PUBLISHED", github_commit=commit_sha)
            print(f"[cron] ✅ 已推送 {len(missing)} 个 canonical 文件: {record['signal_date']}")
        elif record["stage"] == "PREPARED":
            record = journal.mark(record, "GITHUB_PUBLISHED")

    current = {}
    for market, entry in record["states"].items():
        p = VOL_ROOT / entry["path"]
        current[market] = p.read_bytes() if p.exists() else None
    journal.plan_state_writes(record, current)
    for market, entry in record["states"].items():
        p = VOL_ROOT / entry["path"]
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.cron.tmp")
        tmp.write_bytes(states[market]["content"].encode())
        os.replace(tmp, p)
    vol.commit()
    journal.mark(record, "VOLUME_COMMITTED")
    print(f"[cron] ✅ paper state 已按冻结载荷提交: " f"{', '.join(sorted(record['states']))}")


def _verify_committed_record(record, journal, headers):
    """Verify a VOLUME_COMMITTED record against GitHub AND the Volume states.

    GitHub artifacts must match the frozen hashes (missing files are restored
    byte-identically from the frozen payloads).  Volume states must match the
    committed post-state or a legitimate later journal chain link (R02/B05);
    a missing or diverged account state fails closed.
    """
    import os

    from github_commit import push_files

    files, _states = journal.read_payloads(record)
    if headers is not None:
        published = _github_existing_files(list(files), headers)
        missing = journal.plan_completion(record, published)
        if missing:
            push_files(
                token=os.environ["GITHUB_TOKEN"],
                repo=GITHUB_REPO,
                branch=SIGNAL_BRANCH,
                files={path: files[path] for path in missing},
                message=(
                    f"chore(signal): {record['signal_date']} restore " f"{len(missing)} missing immutable artifacts (cron)"
                ),
            )
            print(f"[cron] ⚠️ 已恢复 {len(missing)} 个缺失的已发布文件: {record['signal_date']}")
    current = {}
    for market, entry in record["states"].items():
        p = VOL_ROOT / entry["path"]
        current[market] = p.read_bytes() if p.exists() else None
    journal.verify_committed_states(record, current)


def _update_code_name_map(headers, *, name_snapshots=()):
    """Daily code->name mapping refresh (R07).

    Refresh after committing the signal journal. If the upstream fetch fails
    or times out, keep the cached mapping for the public snapshot.
    """
    from subprocess import TimeoutExpired
    from name_map_sync import failure_summary, read_cached_names, refresh_names, sync_code_name_map

    path = VOL_ROOT / "public_name_map.csv"
    try:
        name_csv, count = refresh_names(path, name_snapshots if headers is None else ())
        if headers is None:
            if not path.is_file() or path.read_bytes() != name_csv.encode("utf-8"):
                tmp = path.with_suffix(".tmp")
                tmp.write_text(name_csv, encoding="utf-8")
                tmp.replace(path)
                vol.commit()
                print(f"[cron] ✅ 名称映射已更新（{count} 只）", flush=True)
            else:
                print("[cron] 名称映射无变化，沿用已有名称表", flush=True)
            return

        import requests

        def _get(url):
            response = requests.get(url, headers=headers, timeout=30)
            payload = None
            if response.status_code == 200:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
            return response.status_code, payload

        def _put(url, body):
            return requests.put(url, headers=headers, timeout=30, json=body).status_code

        status = sync_code_name_map(
            name_csv,
            http_get=_get,
            http_put=_put,
            repo=GITHUB_REPO,
            branch=SIGNAL_BRANCH,
        )
        if status == "updated":
            print(f"[cron] ✅ 名称映射已更新（{count} 只）")
        else:
            print("[cron] 名称映射无变化，沿用已有名称表")
    except TimeoutExpired as exc:
        fallback = "沿用已有名称表" if headers is not None else read_cached_names(path).status
        print(f"[cron] ⚠️ 名称映射抓取超时（{exc.timeout:g} 秒），{fallback}", flush=True)
    except Exception as e:  # pylint: disable=W0703
        fallback = "沿用已有名称表" if headers is not None else read_cached_names(path).status
        print(f"[cron] ⚠️ 名称映射更新失败，{fallback}（{failure_summary(e)}）", flush=True)


@app.function(
    timeout=BACKUP_TIMEOUT_SECONDS,  # 含最多一个主跑的排队等待及本次运行。
    nonpreemptible=True,  # 手动补跑被抢占会丢当天兜底
    max_containers=1,
)
def daily_repair_manual():
    """Manual legacy repair entrypoint (no schedule).

    The primary publication moved to 18:00 with a 23:15 queued retry; this function is
    retained only for explicit operator recovery.
    """
    return daily_cron.remote(invocation_origin="OPERATOR_OVERRIDE")


@app.function(
    volumes={str(VOL_ROOT): vol},
    timeout=900,
    nonpreemptible=True,
)
def attest_paper_state_bootstrap(note: str = "", approve: bool = False):
    """R02/B06 一次性 bootstrap 锚定：人工审阅现存 Volume 账户状态后写入锚点。

    仅用于从"无 journal 历史"的旧部署迁移到 journal 发布流程之前（一次性）。
    运行方式（人工、需显式批准）：

        modal run modal_qlib_cn_a10g.py::attest_paper_state_bootstrap \
            --approve --note "<审阅记录>"

    输出每个市场状态的 SHA256 供存档审阅；未加 --approve 时拒绝执行。
    锚点只对"尚无 journal 记录"的状态路径生效，绝不用于覆盖已断链的历史。
    """
    import hashlib

    from csi1000_production_config import CANONICAL_PAPER_LINEAGES_BY_MARKET
    from publication_journal import FilesystemStorage, PublicationJournal

    if not approve:
        print("[attest] 拒绝执行：请独立审阅后显式传入 --approve")
        return {"status": "REFUSED_WITHOUT_APPROVE", "anchored": 0}
    vol.reload()
    storage = FilesystemStorage(VOL_ROOT, reload_fn=vol.reload, commit_fn=vol.commit)
    journal = PublicationJournal(storage)
    anchors = {}
    for market in ("csi1000", "csi500", "csi300"):
        path = str(_paper_state_path(market, CANONICAL_PAPER_LINEAGES_BY_MARKET[market]).relative_to(VOL_ROOT))
        raw = storage.read(path)
        if raw is None:
            print(f"[attest] {market}: state 不存在，跳过（按新建账户处理）")
            continue
        anchors[path] = hashlib.sha256(raw).hexdigest()
    if not anchors:
        print("[attest] Volume 上未发现任何 canonical paper state，无需锚定")
        return {"status": "NO_STATE", "anchored": 0}
    merged = journal.write_anchors(
        anchors, note=note or "pre-journal paper state bootstrap", holder="operator-attestation"
    )
    for path in sorted(anchors):
        print(f"[attest] anchor {path} sha256={merged[path]['sha256']}")
    return {
        "status": "ANCHORED",
        "anchored": len(anchors),
        "anchors": {path: merged[path]["sha256"] for path in sorted(anchors)},
    }


# ===================== 第六步：重训频率对比实验（freq 5/20/60） =====================


@app.function(
    volumes={str(VOL_ROOT): vol_readonly},
    cpu=1,
    memory=1024,
    timeout=BACKUP_TIMEOUT_SECONDS,
    max_containers=1,
    retries=0,
)
def daily_evening_manual():
    """Explicit evening recovery; queued on the single daily_cron coordinator."""
    overrides = _evening_overrides()
    if overrides is None:
        return {"status": "SKIPPED_NON_TRADING_DAY"}
    session_date, usage_date = overrides
    return daily_cron.remote(
        allow_lag=False,
        signal_date_override=usage_date,
        data_asof_override=session_date,
        refresh_provider=True,
        invocation_origin="OPERATOR_OVERRIDE",
    )


@app.function(
    volumes={str(VOL_ROOT): vol_readonly},
    cpu=1,
    memory=1024,
    timeout=BACKUP_TIMEOUT_SECONDS,
    max_containers=1,
    retries=0,
)
def daily_evening_retry_manual():
    """Alias of the explicit evening recovery; no independent heavy path."""
    return daily_evening_manual.local()


@app.function(
    volumes={str(VOL_ROOT): vol_readonly},
    cpu=1,
    memory=1024,
    timeout=BACKUP_TIMEOUT_SECONDS,
    max_containers=1,
    retries=0,
)
def daily_cron_manual(signal_date_override: str, data_asof_override: str):
    """Controlled operator backfill, serialized on daily_cron.

    ``signal_date_override`` is the usage date and ``data_asof_override`` is
    the provider session date.  Both are mandatory and must be adjacent real
    trading sessions; the coordinator validates them before any work.
    """
    return daily_cron.remote(
        allow_lag=False,
        signal_date_override=signal_date_override,
        data_asof_override=data_asof_override,
        refresh_provider=True,
        invocation_origin="OPERATOR_OVERRIDE",
    )


@app.function(volumes={str(VOL_ROOT): vol}, cpu=2, memory=4096, timeout=600)
def reanchor_paper_state_backfill(note: str = "", approve: bool = False):
    """Re-anchor canonical states after an intentional pre-journal backfill.

    This is *only* valid before the first journaled publication of the path
    being re-anchored.  It refuses if that canonical 1M path already has journal
    history, preserves the superseded anchors for audit, and requires explicit
    operator approval.  Legacy 100M journal history is left untouched.
    """
    import hashlib
    import json as _json
    from datetime import datetime, timezone

    from csi1000_production_config import CANONICAL_PAPER_LINEAGES_BY_MARKET
    from publication_journal import ANCHOR_FILE, FilesystemStorage, PublicationJournal

    if not approve:
        print("[reanchor] 拒绝执行：请独立审阅后显式传入 --approve")
        return {"status": "REFUSED_WITHOUT_APPROVE", "anchored": 0}
    vol.reload()
    storage = FilesystemStorage(VOL_ROOT, reload_fn=vol.reload, commit_fn=vol.commit)
    journal = PublicationJournal(storage)
    old = journal.load_anchors()
    current = {}
    for market in ("csi1000", "csi500", "csi300"):
        path = str(_paper_state_path(market, CANONICAL_PAPER_LINEAGES_BY_MARKET[market]).relative_to(VOL_ROOT))
        if journal._path_records(path):
            raise RuntimeError(f"journal history already exists for {path}; refusing to rewrite its bootstrap anchor")
        raw = storage.read(path)
        if raw is None:
            print(f"[reanchor] {market}: state 不存在，跳过")
            continue
        current[path] = hashlib.sha256(raw).hexdigest()
    if not current:
        print("[reanchor] Volume 上未发现任何 canonical paper state")
        return {"status": "NO_STATE", "anchored": 0}

    now = datetime.now(timezone.utc).isoformat()
    anchors = dict(old)
    superseded = []
    for path, sha in current.items():
        prior = old.get(path)
        if prior is not None and prior.get("sha256") != sha:
            superseded.append(
                {
                    **prior,
                    "path": path,
                    "superseded_at": now,
                    "superseded_by": sha,
                    "reason": note or "pre-journal backfill re-anchor",
                }
            )
        anchors[path] = {
            "sha256": sha,
            "note": note or "pre-journal backfill re-anchor",
            "attested_at": now,
            "holder": "operator-reanchor",
        }
    payload = {
        "anchors": anchors,
        "updated_at": now,
        "superseded": superseded,
    }
    storage.write(ANCHOR_FILE, _json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode())
    storage.commit()
    for path in sorted(current):
        print(f"[reanchor] anchor {path} sha256={current[path]}")
    return {
        "status": "REANCHORED",
        "anchored": len(current),
        "superseded": len(superseded),
        "anchors": {path: current[path] for path in sorted(current)},
    }


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=8,
    memory=24576,
    timeout=2 * 3600,
    max_containers=25,
)
def freq_window(args: dict):
    """频率实验窗口 worker：在重训日训练（purge 边界）→ 预测并回测执行区间。
    时序与 cron 生产一致：重训日 T 收盘后训练，信号用于 [T+1, T'] 的交易（T'=下一重训日）。"""
    from bisect import bisect_left

    import numpy as np
    import pandas as pd

    import qlib
    from qlib.backtest import backtest as normal_backtest
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    from qlib_audit_fixes import last_matured_sample, purge_cfg_splits, read_trading_calendar

    qlib.init(
        provider_uri=str(DATA_DIR),
        region="cn",
        skip_if_reg=True,
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": f"file:{MLRUNS_DIR}", "default_exp_name": "qlib-cn-freq"},
        },
    )
    cal = read_trading_calendar(DATA_DIR)
    horizon = args.get("horizon", 20)
    asof_i = bisect_left(cal, args["retrain_asof"])
    # —— 分割构造：configure_asof 的泛化（允许 asof 为历史重训日）——
    valid_end_i = asof_i - horizon - 1  # valid 末样本标签成熟于 T 前
    valid_start_i = valid_end_i - args.get("valid_sessions", 252) + 1
    if valid_start_i <= 0 or valid_end_i <= 0:
        raise RuntimeError(f"insufficient history at {args['retrain_asof']}")
    valid_start = cal[valid_start_i]
    train_end = last_matured_sample(cal, valid_start, horizon)
    cfg = _load_and_patch_cfg(
        MODEL_CFG["lgb158"],
        smoke=False,
        recent=True,
        long_train=True,
        label20=True,
        topk=args["topk"],
        nd=args["nd"],
        market=args["market"],
    )
    dk = cfg["task"]["dataset"]["kwargs"]
    seg = dk["segments"]
    handler = dk["handler"]["kwargs"]
    seg["train"] = ["2016-01-01", train_end]
    seg["valid"] = [valid_start, cal[valid_end_i]]
    seg["test"] = [args["eval_start"], args["eval_end"]]
    handler["start_time"] = "2015-01-01"
    handler["end_time"] = args["eval_end"]  # 特征必须覆盖整个执行区间
    handler["fit_start_time"] = "2016-01-01"
    handler["fit_end_time"] = train_end
    purge_cfg_splits(cfg, cal, horizon=horizon)  # 硬断言所有跨段边界无泄漏
    m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
    ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
    m.fit(ds)
    pred = m.predict(ds, segment="test")
    if pred.empty:
        raise RuntimeError(f"empty predictions {args['eval_start']}~{args['eval_end']}")
    executor = {
        "class": "SimulatorExecutor",
        "module_path": "qlib.backtest.executor",
        "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True},
    }
    strategy = {
        "class": "TopkDropoutStrategy",
        "module_path": "qlib.contrib.strategy",
        "kwargs": {"signal": pred, "topk": args["topk"], "n_drop": args["nd"], "forbid_all_trade_at_limit": False},
    }
    bench = "SH000852" if args["market"] == "csi1000" else "SH000905"
    pm, _ = normal_backtest(
        strategy=strategy,
        executor=executor,
        start_time=args["eval_start"],
        end_time=args["eval_end"],
        account=100000000,
        benchmark=bench,
        exchange_kwargs=research_exchange(args["eval_start"], args["eval_end"], codes=args["market"]),
    )
    rep = pm["1day"][0]
    excess = rep["return"] - rep["bench"] - rep["cost"]
    if excess.empty:
        raise RuntimeError("empty excess series")
    return {
        "freq": args["freq"],
        "eval_start": args["eval_start"],
        "daily": [round(float(v), 8) for v in excess.tolist()],
        "n_days": int(len(excess)),
    }


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=4,
    memory=8192,
    timeout=8 * 3600,
)
def freq_driver(freqs="60,20", eval_from="2021-01-04", market="csi1000", topk=20, nd=2):
    """第六步主函数：重训频率对比。区间划分（日历索引，无缝衔接）：
    重训点 i 执行区间 = [cal[i+1], cal[i+freq]]；相邻区间无重叠无遗漏。
    结果存 /vol/freq_experiment/。"""
    import json as _json
    from bisect import bisect_left

    import numpy as np

    from qlib_audit_fixes import read_trading_calendar

    _ensure_data(force=True)  # 确保最新数据（infi Volume 可能是旧版）
    cal = read_trading_calendar(DATA_DIR)
    start_i = bisect_left(cal, eval_from)
    results = {}
    for freq in [int(x) for x in freqs.split(",")]:
        jobs = []
        i = start_i
        while i < len(cal) - 1:
            eval_end = cal[min(i + freq, len(cal) - 1)]
            jobs.append(
                {
                    "freq": freq,
                    "retrain_asof": cal[i],
                    "eval_start": cal[i + 1],
                    "eval_end": eval_end,
                    "market": market,
                    "topk": topk,
                    "nd": nd,
                }
            )
            i += freq
        print(f"[freq] freq={freq}: {len(jobs)} 个重训点（首重训日 {jobs[0]['retrain_asof']}）")
        outs = list(freq_window.map(jobs))
        daily, errs = [], 0
        for o in outs:
            if o.get("daily"):
                daily.extend(o["daily"])
            else:
                errs += 1
        x = np.array(daily)
        cum = np.cumsum(x)
        mdd = float((cum - np.maximum.accumulate(cum)).min())
        results[str(freq)] = {
            "n_retrains": len(jobs),
            "n_errors": errs,
            "n_days": len(x),
            "ann_excess": round(float(x.mean() * 238), 4) if len(x) else None,
            "ir": round(float(x.mean() / x.std(ddof=1) * np.sqrt(238)), 3) if len(x) > 1 else None,
            "max_drawdown": round(mdd, 4),
            "positive_days": int((x > 0).sum()),
            "positive_ratio": round(float((x > 0).mean()), 3) if len(x) else None,
        }
        print(
            f"[freq] freq={freq}: 年化={results[str(freq)]['ann_excess']} "
            f"IR={results[str(freq)]['ir']} MDD={results[str(freq)]['max_drawdown']} "
            f"正日比例={results[str(freq)]['positive_ratio']} 错误窗口={errs}"
        )
    out = VOL_ROOT / "freq_experiment"
    out.mkdir(parents=True, exist_ok=True)
    with (out / "results.json").open("w") as f:
        _json.dump({"window": f"{eval_from}~{cal[-1]}", "market": market, "results": results}, f, indent=2)
    vol.commit()
    return results


@app.function(volumes={str(VOL_ROOT): vol}, cpu=CPU_COUNT, memory=32768, timeout=2 * 3600)
def seed_backfill_state(
    market: str = "csi1000",
    paper_lineage: str = "csi1000",
    topk: int = 10,
    nd: int = 1,
    end_date: str = "2026-10-30",
):
    """Seed the 1M paper state at ``end_date`` from the October backfill.

    Replays the frozen backfill signal with the production execution contract,
    then persists the final cash/positions so the next live session continues
    the same account. No model is trained here.
    """
    import json as _json
    import sys as _sys

    import pandas as pd
    import qlib
    from qlib.backtest import collect_data

    for _p in ("/root/qlib/quant/code/execution", "/root"):
        if _p not in _sys.path:
            _sys.path.insert(0, _p)
    from paper_portfolio import PaperPortfolio

    data_dir = _load_latest_to_local()
    qlib.init(provider_uri=str(data_dir), region="cn")
    signal_path = VOL_ROOT / "signals" / f"{market}_backfill_signal.parquet"
    if not signal_path.is_file():
        raise RuntimeError(f"missing backfill signal: {signal_path}")
    signal = pd.read_parquet(signal_path)
    benchmark = {"csi1000": "SH000852", "csi500": "SH000905", "csi300": "SH000300"}[market]
    result = {}
    decisions = list(
        collect_data(
            strategy={
                "class": "DeterministicTopkDropoutStrategy",
                "module_path": "deterministic_strategy",
                "kwargs": {
                    "signal": signal["score"],
                    "topk": topk,
                    "n_drop": nd,
                    "forbid_all_trade_at_limit": False,
                },
            },
            executor={
                "class": "SimulatorExecutor",
                "module_path": "qlib.backtest.executor",
                "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True, "track_data": True},
            },
            start_time="2026-10-08",
            end_time=end_date,
            account=1_000_000,
            benchmark=benchmark,
            exchange_kwargs=research_exchange("2026-10-08", end_date, codes=market),
            return_value=result,
        )
    )
    pos = decisions[-1].strategy.trade_position
    pp = PaperPortfolio(topk=topk, nd=nd, initial_cash=1_000_000)
    pp.cash = float(pos.get_cash())
    pp.positions = {}
    for code in sorted(pos.get_stock_list(), key=str):
        shares = float(pos.get_stock_amount(code))
        price = float(pos.get_stock_price(code))
        if shares <= 0 or price <= 0:
            continue
        pp.positions[str(code)] = {
            "shares": shares,
            "entry_price": price,
            "last_price": price,
            "entry_date": end_date,
            "cost_basis": shares * price,
            "holding_days": 1,
        }
    pp.last_execution_date = end_date
    pp.pending_signal = None
    pp.history = []
    state = pp.to_dict()
    path = VOL_ROOT / "paper_portfolio" / f"{market}__{paper_lineage}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    vol.commit()
    summary = {
        "market": market,
        "paper_lineage": paper_lineage,
        "cash": pp.cash,
        "n_positions": len(pp.positions),
        "positions": {k: {"shares": v["shares"], "last_price": v["last_price"]} for k, v in pp.positions.items()},
        "state_path": str(path),
    }
    print("[seed]", _json.dumps(summary, ensure_ascii=False))
    return summary


@app.function(volumes={str(VOL_ROOT): vol}, cpu=CPU_COUNT, memory=32768, timeout=2 * 3600)
def emit_backfill_artifacts(
    market: str = "csi1000",
    paper_lineage: str = "csi1000",
    topk: int = 10,
    nd: int = 1,
    profile: str = "csi1000",
    end_date: str = "2026-10-30",
):
    """Emit paper and MVP sidecar artifacts for the October backfill.

    These are explicitly ``PASS_BACKFILL`` artifacts, not real-time
    publications.  They let the dashboard show the historical account,
    holdings, rebalance plan and data/fit dates without pretending the files
    were published live.
    """
    import json as _json
    import sys as _sys

    import pandas as pd
    import qlib
    from qlib.backtest import collect_data
    from qlib.backtest.decision import Order

    for _p in ("/root/qlib/quant/code/execution", "/root", "/root/qlib/quant/code/production"):
        if _p not in _sys.path:
            _sys.path.insert(0, _p)
    from csi1000_production_config import profile_manifest
    from qlib_audit_fixes import read_trading_calendar

    data_dir = _load_latest_to_local()
    qlib.init(provider_uri=str(data_dir), region="cn")
    cal = read_trading_calendar(data_dir)
    signal_path = VOL_ROOT / "signals" / f"{market}_backfill_signal.parquet"
    signal = pd.read_parquet(signal_path)["score"]
    benchmark = {"csi1000": "SH000852", "csi500": "SH000905", "csi300": "SH000300"}[market]
    manifest = profile_manifest(profile)
    result = {}
    suffix = "" if market == "csi1000" else f"_{market}"

    def _snapshot(pos, orders):
        sell = [str(o.stock_id) for o in orders if o.direction == Order.SELL]
        buy = [str(o.stock_id) for o in orders if o.direction != Order.SELL]
        positions = {}
        for code in sorted(pos.get_stock_list(), key=str):
            shares = float(pos.get_stock_amount(code))
            price = float(pos.get_stock_price(code))
            if shares > 0 and price > 0:
                positions[str(code)] = {"shares": shares, "last_price": price}
        return {
            "cash": float(pos.get_cash()),
            "positions": positions,
            "sell": sell,
            "buy": buy,
        }

    # ``collect_data`` yields each decision *before* that day executes, and the
    # strategy object is reused.  Snapshot the live position at the following
    # yield (end of the previous day) instead of reading every decision's
    # position after the loop, which would stamp the final day's holdings onto
    # every historical date.
    snapshots = {}
    pending = None
    for decision in collect_data(
        strategy={
            "class": "DeterministicTopkDropoutStrategy",
            "module_path": "deterministic_strategy",
            "kwargs": {"signal": signal, "topk": topk, "n_drop": nd, "forbid_all_trade_at_limit": False},
        },
        executor={
            "class": "SimulatorExecutor",
            "module_path": "qlib.backtest.executor",
            "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True, "track_data": True},
        },
        start_time="2026-10-08",
        end_time=end_date,
        account=1_000_000,
        benchmark=benchmark,
        exchange_kwargs=research_exchange("2026-10-08", end_date, codes=market),
        return_value=result,
    ):
        usage = str(decision.start_time)[:10]
        if pending is not None:
            snapshots[pending[0]] = _snapshot(decision.strategy.trade_position, pending[1])
        pending = (usage, list(decision.get_decision()))
    if pending is not None:
        snapshots[pending[0]] = _snapshot(decision.strategy.trade_position, pending[1])

    written = []
    for usage in sorted(snapshots):
        idx = cal.index(usage)
        signal_date = cal[idx - 1]
        snap = snapshots[usage]
        sell = snap["sell"]
        buy = snap["buy"]
        positions = snap["positions"]
        paper = {
            "state_version": 2,
            "market": market,
            "paper_lineage": paper_lineage,
            "production_lineage": manifest,
            "execution_st_policy": "ST_IGNORED_REFERENCE_ONLY",
            "signal_data_date": signal_date,
            "usage_date": usage,
            "model_fit_asof": "2026-09-30" if usage < "2026-10-27" else "2026-10-26",
            "execution_report": None,
            "pending_orders": {
                "signal_date": signal_date,
                "execution_date": usage,
                "sell": sell,
                "buy": buy,
            },
            "cash": snap["cash"],
            "n_positions": len(positions),
            "positions": positions,
            "data_mode": "BACKFILL_RESEARCH",
        }
        csv_path = VOL_ROOT / "signals" / f"{usage}_top{topk}_lgb158{suffix}.csv"
        csv_rows = pd.read_csv(csv_path)
        top_codes = [str(x) for x in csv_rows["instrument"].tolist()]
        meta = {
            "contract_version": "csi1000_mvp_daily_v1",
            "market": market,
            "publication": {
                "status": "PASS_BACKFILL",
                "usage_date": usage,
                "signal_data_date": signal_date,
            },
            "signal_lineage": {"display_top20_instruments": top_codes},
            "production_lineage": manifest,
            "pit_universe": {
                "status": "PASS",
                "member_count": {"csi1000": 1000, "csi500": 500, "csi300": 300}[market],
                "asof": signal_date,
            },
            "label_maturity": {
                "status": "PASS",
                "horizon_sessions": int(manifest["label_horizon"]),
                "signal_data_date": signal_date,
            },
            "provider": {"calendar_end": signal_date},
            "risk": {
                "tradeability_certified": False,
                "st": {"status": "NOT_CHECKED_REFERENCE_ONLY"},
                "usage_day_suspension": {"status": "NOT_INDEPENDENTLY_VERIFIED_PREOPEN"},
                "execution_st_policy": "ST_IGNORED_REFERENCE_ONLY",
            },
            "paper": paper,
            "data_mode": "BACKFILL_RESEARCH",
        }
        (VOL_ROOT / "signals" / f"{usage}_paper_portfolio{suffix}.json").write_text(
            _json.dumps(paper, indent=2, ensure_ascii=False) + "\n"
        )
        (VOL_ROOT / "signals" / f"{usage}_mvp_metadata{suffix}.json").write_text(
            _json.dumps(meta, indent=2, ensure_ascii=False) + "\n"
        )
        written.append(usage)
    vol.commit()
    print(f"[emit] {market}: {len(written)} paper+metadata artifacts")
    return {"market": market, "days": written}


@app.function(
    volumes={str(VOL_ROOT): vol},
    cpu=CPU_COUNT,
    memory=32768,
    timeout=4 * 3600,
    nonpreemptible=True,
)
def backfill_signals(
    dates: str = "2026-09-16,2026-09-17",
    topk: int = 20,
    nd: int = 2,
    market: str = "csi1000",
    csi1000_profile: str = None,
    end_date: str = "2026-10-30",
):
    """生产同源回放（推荐的历史信号生成方式）：

    与 daily_standalone 的 20-session 缓存策略同一套数学（qlib_live_retrain.configure_asof
    + should_retrain + fit 窗口锁定），回放整段历史得到"假如 cron 从首日起就运行"的信号序列：
    - lineage 起点 = 请求的首个使用日：以该日前一交易日为 asof 训练（严格无前视）
    - 之后每 20 个交易日在 lineage 内重训，其余日复用同一模型逐日预测
    - 每日榜单 = 模型在该日数据 bar（=使用日前一收）上的排名 + 板块感知涨跌停过滤
    与 per-date 版 backfill_signals 的区别：模型谱系与生产一致（9 日 < 20 session →
    只训 1 次而非 9 次），信号不因每日换模型而抖动。结果写 /vol/signals/（池后缀命名）。
    """
    import json as _json
    from bisect import bisect_left

    import qlib
    import pandas as pd
    from qlib.data import D
    from qlib.data.dataset import Dataset
    from qlib.model.base import Model
    from qlib.utils import init_instance_by_config

    from qlib_audit_fixes import read_trading_calendar
    from qlib_live_retrain import configure_asof, should_retrain, retrain_due_calendar, RETRAIN_EVERY_SESSIONS
    from board_rules import board_aware_limited

    data_dir = _load_latest_to_local()
    if market in EW_BENCH:
        from board_rules import build_ew_bench_files

        rep = build_ew_bench_files(data_dir, market)
        print(f"[lineage] 合成基准 {rep['bench']} 已构建: {rep['n_symbols']} 只成分，最新 {rep['latest']:.4f}")
    cal = read_trading_calendar(data_dir)
    from csi1000_production_config import profile_manifest

    if csi1000_profile:
        profile = profile_manifest(csi1000_profile)
        horizon = int(profile.get("label_horizon", 20))
        topk = int(profile.get("topk", topk))
        nd = int(profile.get("nd", nd))
    else:
        profile = None
        horizon = 20
    qlib.init(
        provider_uri=str(data_dir),
        region="cn",
        exp_manager={
            "class": "MLflowExpManager",
            "module_path": "qlib.workflow.expm",
            "kwargs": {"uri": "file:/tmp/mlruns", "default_exp_name": "qlib-cn-backfill"},
        },
    )

    want = sorted(d.strip() for d in dates.split(","))
    for d in want:
        if bisect_left(cal, d) >= len(cal) or cal[bisect_left(cal, d)] != d:
            raise RuntimeError(f"{d} not in calendar")
    if bisect_left(cal, end_date) >= len(cal) or cal[bisect_left(cal, end_date)] != end_date:
        raise RuntimeError(f"end_date {end_date} not in calendar")
    first_i, last_i = bisect_left(cal, want[0]), bisect_left(cal, want[-1])

    suffix = "" if market == "csi1000" else f"_{market}"
    out = VOL_ROOT / "signals"
    out.mkdir(parents=True, exist_ok=True)

    model_obj, snapshot, prev_fit_bar = None, None, None
    results = {}
    score_frames = []
    for i in range(first_i, last_i + 1):
        usage_day, data_bar = cal[i], cal[i - 1]
        # 同源节律（与 daily_standalone 完全一致）：无模型 → bootstrap；全局锚定 due
        # （origin=2026-09-18 bar，两池同相位）；20-session 自愈兜底
        need_train = (
            prev_fit_bar is None
            or retrain_due_calendar(cal, data_bar, interval=RETRAIN_EVERY_SESSIONS)
            or should_retrain(cal, data_bar, prev_fit_bar, interval=RETRAIN_EVERY_SESSIONS)
        )
        if need_train:
            cfg = _load_and_patch_cfg(
                MODEL_CFG["lgb158"],
                smoke=False,
                recent=True,
                long_train=True,
                label20=(horizon == 20),
                topk=topk,
                nd=nd,
                market=market,
                provider_dir=str(data_dir),
                csi1000_profile=csi1000_profile,
            )
            # 截断日历使 asof=末位：configure_asof 的生产守卫（asof==latest bar）对回放同样成立
            configure_asof(cfg, cal[:i], data_bar, horizon=horizon)
            snapshot = {
                "train": list(cfg["task"]["dataset"]["kwargs"]["segments"]["train"]),
                "valid": list(cfg["task"]["dataset"]["kwargs"]["segments"]["valid"]),
                "fit_start": cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]["fit_start_time"],
                "fit_end": cfg["task"]["dataset"]["kwargs"]["handler"]["kwargs"]["fit_end_time"],
            }
            m = init_instance_by_config(cfg["task"]["model"], accept_types=Model)
            ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)
            m.fit(ds)
            model_obj, prev_fit_bar = m, data_bar
            print(f"[lineage] {usage_day}: 重训（数据截至 {data_bar}，train 止 {snapshot['train'][-1]}）")
        else:
            # 复用模型：处理器拟合窗口锁定在重训日快照（与 daily_standalone 缓存路径一致）
            opts = cfg["task"]["dataset"]["kwargs"]
            opts["segments"]["train"] = snapshot["train"]
            opts["segments"]["valid"] = snapshot["valid"]
            opts["segments"]["test"] = [data_bar, data_bar]
            opts["handler"]["kwargs"]["fit_start_time"] = snapshot["fit_start"]
            opts["handler"]["kwargs"]["fit_end_time"] = snapshot["fit_end"]
            opts["handler"]["kwargs"]["end_time"] = data_bar
            ds = init_instance_by_config(cfg["task"]["dataset"], accept_types=Dataset)

        pred = model_obj.predict(ds, segment="test")
        if pred.empty:
            raise RuntimeError(f"empty predictions for {usage_day}")
        day = pred.loc[data_bar].dropna()
        score_frames.append(
            pd.DataFrame(
                {"score": day.to_numpy(dtype=float)},
                index=pd.MultiIndex.from_product(
                    [[pd.Timestamp(data_bar)], day.index], names=["datetime", "instrument"]
                ),
            )
        )
        day_df = D.features(
            [str(x) for x in day.index], ["$close", "Ref($close,1)"], start_time=data_bar, end_time=data_bar, freq="day"
        )
        if len(day_df) > 0 and ("Ref($close,1)" in day_df.columns):
            day_ret = (day_df["$close"] / day_df["Ref($close,1)"] - 1).dropna()
            listing = _board_listing_dates(data_dir, day.index)
            limited = board_aware_limited(day_ret, str(data_bar)[:10], listing_dates=listing)
            day = day.loc[day.index[~day.index.isin(limited)]]
        top = day.sort_values(ascending=False).head(topk)
        csv_content = "rank,instrument,score\n" + "\n".join(
            f"{k_},{inst},{score}" for k_, (inst, score) in enumerate(top.items(), 1)
        )
        # 走势 JSON：与生产语义一致——dates 与 values 都以数据 bar（=使用日前一交易日）结尾。
        # ⚠️ 不能用 values[-60:]：那是数据集末尾（09-30）的 60 个 bar，对历史回放日会
        #    日期错位 + 前视泄露（2026-10-02 review 实锤：09-17 榜 chart 末值 = 09-30 收盘）。
        #    生产 daily_standalone 无此问题（数据包末 bar == asof 天然对齐）；回放必须按
        #    日历索引切片。NaN→null sanitize（裸 NaN 会让浏览器 JSON.parse 整体失败）。
        lo = max(0, i - 60)
        chart = {"dates": cal[lo:i][-60:], "stocks": {}}
        for inst in top.index:
            close_bin = data_dir / "features" / str(inst).lower() / "close.day.bin"
            if close_bin.exists():
                start, values = _read_bin(close_bin)
                series = []
                for j in range(lo, i):  # 日历索引 j < i = 数据 bar（使用日前一交易日）
                    v = None
                    k_ = j - start
                    if 0 <= k_ < len(values):
                        raw = float(values[k_])
                        v = None if raw != raw else round(raw, 4)
                    series.append(v)
                chart["stocks"][str(inst)] = series
        chart_json = _json.dumps(chart, ensure_ascii=False)
        (out / f"{usage_day}_top{topk}_lgb158{suffix}.csv").write_text(csv_content)
        (out / f"{usage_day}_chart{suffix}.json").write_text(chart_json)
        results[usage_day] = {"csv_content": csv_content, "chart_json": chart_json, "topk": topk, "n_stocks": len(top)}
        print(f"[lineage] {usage_day}: top{topk} {len(top)} 只已生成")

    # ---- 连续账户回补：9/30 收盘初始化 1M，10/8 开盘首笔，end_date 收盘结束 ----
    signal = pd.concat(score_frames).sort_index()
    signal_path = out / f"{market}_backfill_signal.parquet"
    signal.to_parquet(signal_path)
    bt_start, bt_end = cal[cal.index("2026-10-08")], cal[cal.index(end_date)]
    benchmark = {"csi1000": "SH000852", "csi500": "SH000905", "csi300": "SH000300"}[market]
    from qlib.backtest import collect_data

    import sys as _sys

    for _p in ("/root/qlib/quant/code/execution", "/root"):
        if _p not in _sys.path:
            _sys.path.insert(0, _p)
    from portfolio_performance import portfolio_performance

    result = {}
    decisions = list(
        collect_data(
            strategy={
                "class": "DeterministicTopkDropoutStrategy",
                "module_path": "deterministic_strategy",
                "kwargs": {
                    "signal": signal,
                    "topk": topk,
                    "n_drop": nd,
                    "forbid_all_trade_at_limit": False,
                },
            },
            executor={
                "class": "SimulatorExecutor",
                "module_path": "qlib.backtest.executor",
                "kwargs": {"time_per_step": "day", "generate_portfolio_metrics": True, "track_data": True},
            },
            start_time=bt_start,
            end_time=bt_end,
            account=1_000_000,
            benchmark=benchmark,
            exchange_kwargs=research_exchange(bt_start, bt_end, codes=market),
            return_value=result,
        )
    )
    report = result["portfolio_dict"]["1day"][0]
    perf = portfolio_performance(report, initial_cash=1_000_000, backtest_start=bt_start)
    points = [{"date": "2026-09-30", "nav": 1.0, "daily_return": 0.0, "cumulative_return": 0.0}]
    account = report["account"].astype(float)
    prev = 1_000_000.0
    for day, value in account.items():
        nav = float(value) / 1_000_000.0
        points.append(
            {
                "date": str(day)[:10],
                "nav": round(nav, 8),
                "daily_return": round(float(value) / prev - 1.0, 8),
                "cumulative_return": round(nav - 1.0, 8),
            }
        )
        prev = float(value)
    backfill = {
        "kind": "backfill_research",
        "market": market,
        "profile": csi1000_profile,
        "horizon": horizon,
        "topk": topk,
        "nd": nd,
        "start": "2026-09-30",
        "end": end_date,
        "first_trade": "2026-10-08",
        "initial_cash": 1_000_000,
        "points": points,
        "metrics": perf,
        "n_decisions": len(decisions),
        "signal_sha256": __import__("hashlib").sha256(signal_path.read_bytes()).hexdigest(),
    }
    (out / f"{market}_backfill_performance.json").write_text(
        __import__("json").dumps(backfill, indent=2, ensure_ascii=False)
    )
    vol.commit()
    return {"results": results, "backfill": backfill}


@app.local_entrypoint()
def main(
    model: str = "gru",
    smoke: bool = False,
    recent: bool = False,
    data_only: bool = False,
    force_data: bool = False,
    daily: bool = False,
    topk: int = 20,
    nd: int = 2,
    market: str = "csi1000",
    predict_date: str = None,
    enhanced: bool = False,
    long_train: bool = False,
    fund: bool = False,
    label20: bool = False,
    rolling: bool = False,
    build_fund: bool = False,
    fund_market: str = "csi500",
    fund_max_stocks: int = None,
    ensemble: bool = False,
    topk_bt: int = 50,
    n_drop_bt: int = 2,
    verify: bool = False,
    tune: int = 0,
    tune_horizon: int = 20,
    dual: bool = False,
    best: bool = False,
    p0: bool = False,
    p1: bool = False,
    vcheck: bool = False,
    p2: bool = False,
    batcha: bool = False,
    batchb: bool = False,
    batchc: bool = False,
):
    """入口：
    modal run modal_qlib_cn_a10g.py --model gru [--smoke] [--recent] [--enhanced] [--long-train] [--fund] [--label20] [--force-data] [--data-only]
    modal run modal_qlib_cn_a10g.py --daily [--model lgb360] [--topk 50] [--label20] [--predict-date <最新交易日>]
    modal run modal_qlib_cn_a10g.py --build-fund [--fund-market csi500] [--fund-max-stocks 100]
    modal run modal_qlib_cn_a10g.py --ensemble [--topk-bt 50] [--n-drop-bt 2]
    modal run modal_qlib_cn_a10g.py --tune 40 [--tune-horizon 20]
    modal run modal_qlib_cn_a10g.py --dual
    modal run modal_qlib_cn_a10g.py --best              # 固化最优配置训练+回测
    modal run modal_qlib_cn_a10g.py --best --daily      # 固化最优配置出每日信号
    --best: 固化最优配置 = lgb360 + recent + long_train + label20（见 docs/experiments/），
        可与 --daily 组合出信号；被 --tune/--dual/--ensemble/--build-fund 覆盖时优先执行后者
    --recent: 训练 2021-2024/验证 2025/回测 2026-01~最新交易日，降换手+固定seed（预测未来用）
    --enhanced: csi500 股票池 + early_stop 放宽到 30（V2 增强）
    --long-train: 训练区间延长到 2016-2024（覆盖完整牛熊周期，需配合 --recent）
    --fund: 使用 Alpha158+基本面因子（先跑 --build-fund 生成因子 bin；force 更新数据后需重跑）
    --label20: 标签换成 20 日收益（与基本面因子周期匹配）
    --build-fund: akshare 拉财报/估值，生成基本面因子 bin 到 Volume
    --ensemble: 三模型集成（LGB+GRU+ALSTM，20日标签分数平均）训练+回测+输出信号
    --verify: walk-forward 验证（训练 2016-2023/验证 2024/回测 2025~今 约 1.7 年）
    --tune N: LGB 超参随机搜索 N 组（并行），输出按 Rank IC 排序
    --dual: 多周期融合（20日+60日标签 LGB 分数平均）回测+信号
    --topk N: 自定义持仓数（默认 50）"""
    assert model in MODEL_CFG, f"model 须为 {list(MODEL_CFG)}"
    if p0:
        # P0 证据补强：训练1次完成分组单调性/IC衰减/分月归因/n_drop网格
        # 结果存 /vol/p0_results/，取回：modal volume get qlib-cn-data p0_results ./p0_results
        prepare_data.remote(force=force_data)
        res = p0_diagnostics.remote()
        import json as _json

        print(_json.dumps(res, indent=2, ensure_ascii=False))
        return
    if p1:
        # P1 进攻批次：双变体融合 / 40日标签 / 组合构造（topk网格+分数加权）
        # 结果存 /vol/p1_results/，取回：modal volume get qlib-cn-data p1_results ./p1_results
        prepare_data.remote(force=force_data)
        res = p1_diagnostics.remote()
        import json as _json

        print(_json.dumps(res, indent=2, ensure_ascii=False))
        return
    if batcha:
        # 批次A 粗筛：topk×n_drop 耦合 + 股票池
        prepare_data.remote(force=force_data, skip_health=True)
        res = batch_a.remote()
        import json as _json

        print(_json.dumps(res, indent=2, ensure_ascii=False))
        return
    if batchb:
        # 批次B：训练起点 + 窗口模式 + LGB 超参快搜
        prepare_data.remote(force=force_data, skip_health=True)
        res = batch_b.remote()
        import json as _json

        print(_json.dumps(res, indent=2, ensure_ascii=False))
        return
    if batchc:
        # 批次C 终审：两个候选 × 5年滚动（2021-2026，23 窗口，8 并行）
        prepare_data.remote(force=force_data, skip_health=True)
        res1 = batch_c.remote(market="csi1000", bench="SH000852", topk=20, nd=2, tag="c1000_nd2")
        res2 = batch_c.remote(market="csi500", bench="SH000905", topk=20, nd=3, tag="c500_nd3")
        import json as _json

        print("[batchC] === csi1000 主候选 ===")
        print(_json.dumps({k: v for k, v in res1.items() if k != "windows"}, indent=2, ensure_ascii=False))
        print("[batchC] === csi500 对照 ===")
        print(_json.dumps({k: v for k, v in res2.items() if k != "windows"}, indent=2, ensure_ascii=False))
        return
    if p2:
        # P2-13 滚动 walk-forward + 21个月分月归因
        prepare_data.remote(force=force_data, skip_health=True)
        res = p2_rolling.remote()
        import json as _json

        print(_json.dumps(res, indent=2, ensure_ascii=False))
        return
    if vcheck:
        # 版本敏感性验证：数据diff + 2×2 特征矩阵（两数据包统一回测区间）
        prepare_data.remote(force=force_data, skip_health=True)
        res_0911 = version_check_0911.remote()
        res_0916 = version_check_0916.remote()
        import json as _json

        print("[vcheck] === 09-11 包 ===")
        print(_json.dumps(res_0911, indent=2, ensure_ascii=False))
        print("[vcheck] === 09-16 包 ===")
        print(_json.dumps(res_0916, indent=2, ensure_ascii=False))
        print("2x2 矩阵（有成本年化超额，区间 2026-01-01~09-11，n_drop=3）：")
        for k in ["lgb158", "lgb360"]:
            print(
                f"  {k}: 09-11包={res_0911['matrix_0911'][k]['excess_with_cost_annual']}  "
                f"09-16包={res_0916['matrix_0916'][f'{k}_ndrop3']['excess_with_cost_annual']}"
            )
        return
    if best:
        # 终审固化配置：
        # LGB + Alpha158 + 20日标签 + 2016起 expanding + csi1000 + top10 + nd1（当前生产候选 c98856b4_top10_drop1）
        # 注意：--daily 时 topk/nd/market 生效；--best 单独跑完整训练+回测时回测参数同此
        model, recent, long_train, label20 = "lgb158", True, True, True
        topk, nd, market = 10, 1, (market if market else "csi1000")
        print(f"[best] 终审固化配置：lgb158 + Alpha158 + 20日标签 + {market} + top10 + nd1")
    if build_fund:
        res = build_fund_factors.remote(market=fund_market, max_stocks=fund_max_stocks)
        print(res)
        return
    if tune > 0:
        # 纯 CPU 流程：不调用 check_gpu（避免挂载 GPU 浪费）
        # 结果打印在本地，持久化到 Volume 请用云端入口 tune_driver（本地无 /vol 路径）
        prepare_data.remote(force=force_data)
        rng = __import__("random").Random(42)
        params_list = [{}] + [_sample_params(rng) for _ in range(tune - 1)]
        results = list(tune_one.map([dict(p) for p in params_list], [tune_horizon] * tune))
        results.sort(key=lambda r: r["excess_with_cost_annual"], reverse=True)
        print(f"[tune] === Top 10（共 {tune} 组）===")
        for i, r in enumerate(results[:10], 1):
            print(
                f"[tune] {i}. net_annual={r['excess_with_cost_annual']:.4f} "
                f"rank_ic={r['rank_ic']:.4f} {r['params']}"
            )
        print(
            f"[tune] 验证期候选（需独立样本外复验）: "
            f"net_annual={results[0]['excess_with_cost_annual']:.4f} "
            f"rank_ic={results[0]['rank_ic']:.4f} params={results[0]['params']}"
        )
        return
    if dual:
        # 纯 LGB，CPU 容器
        prepare_data.remote(force=force_data)
        res = dual_horizon.remote(topk=topk_bt, n_drop=n_drop_bt)
        print(res)
        return
    if ensemble:
        # 含 GRU/ALSTM，需要 GPU
        check_gpu.remote()
        prepare_data.remote(force=force_data)
        res = train_ensemble.remote(topk=topk_bt, n_drop=n_drop_bt)
        print(res)
        return
    if data_only:
        prepare_data.remote(force=force_data)
        return
    if daily:
        # --best --daily → 自包含单容器：每次全量下载最新数据（必然最新，--force-data 不再需要），
        # 训练终审候选 → 信号返回 → 本地入库+git 推送。Volume 仅供研究批（并行 map）使用。
        res = daily_standalone.remote(topk=topk, nd=nd, market=market)
        print(f"[daily] 数据日历至: {res['data_calendar_end']}  信号日期: {res['date']}")
        _save_and_commit_signal(res)
        return
    prepare_data.remote(force=force_data)
    if model in LGB_MODELS:
        # LGB 系训练：CPU 容器，不挂 GPU
        res = train_cpu.remote(
            model=model,
            smoke=smoke,
            recent=recent,
            enhanced=enhanced,
            long_train=long_train,
            fund=fund,
            label20=label20,
            rolling=rolling,
            verify=verify,
            topk=topk,
            market=market,
            nd=nd,
        )
    else:
        check_gpu.remote()
        res = train.remote(
            model=model,
            smoke=smoke,
            recent=recent,
            enhanced=enhanced,
            long_train=long_train,
            fund=fund,
            label20=label20,
            rolling=rolling,
            verify=verify,
            topk=topk,
            market=market,
            nd=nd,
        )
    print(res)
    print("取回 mlruns：modal volume get qlib-cn-data /vol/mlruns ./mlruns_out")
