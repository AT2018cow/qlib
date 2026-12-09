# AGENTS.md

## Setup
- `make prerequisite` first — builds Cython exts `qlib/data/_libs/{rolling,expanding}.pyx` in-place. If `ImportError: qlib.data._libs`, rebuild it. Skipped if `*.so` exist.
- Then `pip install -e .` (dev: `pip install -e .[dev]` or `make dev` for all extras incl. `rl,lint,docs,test,analysis`).
- Python 3.8–3.12. Mac: `brew install libomp` before lightgbm/source build (`--no-binary=:all:` on macOS).

## Data (required before run/test)
- Most tests self-provision via `qlib.tests.TestAutoData.setUpClass` (`GetData().qlib_data(..., exists_skip=True)`) into `~/.qlib/qlib_data/cn_data_simple`.
- Full/local check: `python scripts/get_data.py qlib_data --name qlib_data_simple --target_dir ~/.qlib/qlib_data/cn_data --interval 1d --region cn`
- RL tests also need: `python scripts/get_data.py download_data --file_name rl_data.zip --target_dir tests/.data/rl` (Linux only; `tests/conftest.py` ignores `rl/` on non-Linux).
- Every script using `qlib.data.D` must call `qlib.init(provider_uri=..., region=...)` first. Default client: `provider_uri=~/.qlib/qlib_data/cn_data`, `region=cn`. High-freq uses dict form `{"day": ..., "1min": ...}`.

## Run / verify
- Workflow: `cd examples && qrun benchmarks/LightGBM/workflow_config_lightgbm_Alpha158.yaml` — never run from a dir containing `qlib/` (shadows package). Alt: `python qlib/cli/run.py examples/benchmarks/LightGBM/workflow_config_lightgbm_Alpha158.yaml` from repo root. Configs support Jinja env vars + `BASE_CONFIG_PATH` inheritance.
- Tests: `cd tests && python -m pytest . -m "not slow"` (markers in `tests/pytest.ini`; slow suite: `-m "slow"` needs full data, ~hours). Single file: `cd tests && python -m pytest test_workflow.py -v`. macOS flake guard: `OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1`.
- Lint (CI order): `make black && make pylint && make flake8 && make mypy` (+ `make nbqa`, `make docs-gen` on ubuntu). Black line length is **120**: `black . -l 120 --check --diff --exclude qlib/_version.py`. Use the `make` targets — bare `pylint/flake8` use wrong flags (long `--disable=` / `--ignore=` lists live in `Makefile`).

## Architecture
- `qlib/__init__.py:init()` + `qlib/config.py:C` global config (`client`/`server` modes, `provider_uri`/`mount_path`/`region`/`exp_manager`).
- `qlib/data/` — `D` facade, `Local*Provider` + `FileStorage` (bin files) in `data.py`/`storage/`; ops in `ops.py` (`qlib.init(custom_ops=...)` to register); Cython hot paths in `data/_libs/`.
- `qlib/workflow/` — `task_train()` + `R` recorder (`MLflowExpManager`, `mlruns/`); `qlib/model/trainer.py` trains per-task.
- `qlib/backtest/` + `qlib/strategy/` + `qlib/contrib/strategy/` — executor/portfolio; `qlib/contrib/data/handler.py` = Alpha158/Alpha360 datasets.
- `qlib/model/` + `examples/benchmarks/*/` — per-model code + yaml configs; `qlib/rl/` needs `pip install -e .[rl]` (`tianshou<=0.4.10, torch, numpy<2.0`).
- `qlib/cli/run.py` (`qrun` entry, `fire`) and `scripts/get_data.py` (`fire.Fire(GetData)`).

## This fork's extension layer (`quant/` workspace)
- **Clean separation from upstream Qlib**: All custom code, docs, historical strategy data, website, and tests live under **`quant/`** (`quant/code/`, `quant/docs/`, `quant/data/`, `quant/website/`, `quant/tests/`), leaving `qlib/`, `docs/`, `scripts/`, `tests/`, `examples/` pure upstream Qlib.
- **Read the strategy handbook & handoffs first**: `quant/docs/00-strategy-handbook/STRATEGY_ATLAS.md` for the full strategy comparison & data guide; `quant/docs/05-round2-layered-search/60-csi1000-two-round-strategy-research-final-report-20261015.md` for the Round-1 & Round-2 retrospective; `quant/docs/04-mvp-and-website/` for MVP/website contracts.
- **Current CSI300 / CSI500 / CSI1000 production profiles**:
  - CSI300 (`csi300`): `59b93929_top10_drop1_10d` (`m01_59b93929` 10d + `Top10/Drop1`, lineage `59b93929_top10_drop1_10d_canonical_1m`)
  - CSI500 (`csi500`): `raw10d_c98856b4_top20_drop2_20d` (`m10_raw10d_c98856b4` 20d + `Top20/Drop2`, lineage `raw10d_c98856b4_top20_drop2_20d_canonical_1m`)
  - CSI1000 (`csi1000`): `c98856b4_top10_drop1` (`c98856b4` 20d + `Top10/Drop1`, lineage `c98856b4_top10_drop1_canonical_1m`)
  - Defined in `quant/code/production/csi1000_production_config.py`.
- **Single self-hosted provider pipeline (2026-11-11)**: the daily provider is built from the frozen `cn_data_overlay/2026-11-06` anchor and published as a content-addressed archive `cn_data_overlay/archives/<date>/<sha256>.tar.gz` plus a PASS `receipt.json`. Signal and website workers materialize that archive to local scratch (one sequential read + extract) instead of copying 36k small files from the Volume. `ensure_chenditc_provider` is manual historical recovery only; the daily path no longer auto-selects chenditc. Legacy directory snapshots are read-only frozen anchors and are sealed once.
  - Cron (Asia/Shanghai weekdays): 18:00 `daily_cron` (single coordinator, `max_containers=1`), 23:00 `daily_postclose_check` (read-only, no secret), 23:15 `daily_evening_retry` (read-only, no secret, forwards only to `daily_cron`), next trading day 07:00 `daily_readonly_check` (read-only, no secret). Daily/manual publication entries forward to `daily_cron`; do not add an independent heavy path. See [the production runbook](quant/docs/01-foundation-and-fixes/06-cron-setup.md) for deployment and natural-cycle acceptance.
  - **Production vs research lineage**: production signals/website use the self-hosted overlay archive; research backtests/strategy selection still default to chenditc `qlib-cn-data/cn_data` (frozen snapshot or latest, depending on the module). When research must reproduce production, pass the overlay archive/receipt explicitly; never splice chenditc and overlay series or accounts. See `quant/docs/09-data-source/02-production-vs-research-data-lineage.md`.
  - Provider build: 2 CPU / 8 GiB, `timeout=90 min`, nonpreemptible=False. Do not lower memory to 4 GiB: a local mini build observed 4.81 GiB process-tree RSS. An 11-11 archive passed on an earlier deployment after an interrupted build reused cached raw batches; a clean full new-date build remains to be measured. Raw batches checkpoint under `ingest_cache/`; gate + qlib smoke run locally before the archive receipt is written.
  - Website workers: deployed full/smoke/retrain is 8 CPU / 16 GiB; the separate fail-closed incremental worker is 4 CPU / 12 GiB. It may run only after all three markets have valid ancestor prefixes and must never silently execute a full replay. It may reuse a previously completed immutable FULL result only after revalidating input identity, series, and ledger hashes (lost-response recovery). See `quant/docs/07-code-review/2026-11-12-production-deployment-status.md` for the v26 evidence and remaining validation.
- **Security hardening**: the Cloudflare Pages token is scoped to the upload function; local `.env`/key/node_modules files are excluded from the Modal image; the public site serves CSP/HSTS/X-Frame headers. Legacy GitHub publishing used a Contents-only PAT. See `quant/docs/07-code-review/2026-11-10-security-hardening.md`.
- **ChiNext is paused in production**: research code/history remain, but scheduled daily publication and the public website entry are disabled until a new model passes a separately versioned validation gate.
- **STAR is not rejected**: its corrected prediction reproducibility gate has not passed, so alpha is unknown. Repair reproducibility/data lineage before interpreting profitability.
- **Current account/execution contract**: each market has an independent 1M scheduled paper account; its 2026-10-08–2026-11-02 history is point-in-time backfill and 2026-11-03 onward is forward paper. The website separately reconstructs three independent 1M causal simulation accounts from the 2026-10-08 open, using the 2026-09-30 close for the first signal; never splice these accounts together or treat either as broker fills. Both use T-close scoring -> next-session-open execution, per-market TopK/DropN (CSI300/CSI1000 Top10/Drop1, CSI500 Top20/Drop2), board/date-aware CNY tick limits, 5bp buy / 15bp sell with CNY 5 minimum, no 5% high-open overlay, 20-session retrain, deterministic LightGBM.
- `quant/code/production/modal_qlib_cn_a10g.py` contains the production daily path and historical research helpers. Scheduled production retains the three markets' public rankings and simulated returns as immutable Modal Volume snapshots and publishes them to Cloudflare Pages. The browser reads the site's own `/signals/`. See [the archive inventory](quant/docs/01-foundation-and-fixes/07-publication-archive-inventory-20261209.md) for the legacy Git copies and offline fixtures.
- **Provider/storage modules**: `quant/code/production/provider_build.py` (Modal-free local build + archive publish, shared by production and isolated probes), `quant/code/data_ingest/store.py` (deterministic archive, receipt, materialize, seal, prune dry-run), `quant/code/data_ingest/cache.py` (resumable memberships/Sina/BaoStock/history batches), `quant/code/data_ingest/sina.py` (one history + one hfq-factor request per symbol, timeouts/deadline), `quant/code/data_ingest/baostock_source.py` (killable serial subprocess + full-history backfill), `quant/code/data_ingest/history.py` (new-member adjusted-history reconstruction), `quant/code/ops/resource_sampler.py` (process-tree/cgroup metrics; unreadable = unavailable, never zero).
- `quant/code/execution/qlib_audit_fixes.py` / `quant/code/execution/qlib_live_retrain.py` contain audited label-maturity/purge and 20-session retrain logic. Re-run `pytest -q quant/tests` after any change.
- `quant/code/execution/board_rules.py` / `quant/code/execution/board_execution.py` contain STAR/ChiNext board-aware rules and universe utilities. Preserve date-sensitive limit rules and listing-day exemptions.
- Public-repository rule: do not add access credentials, private workspace/profile names, account details, personal filesystem paths, or other unnecessary identity information to docs, logs, fixtures, or examples.

## Modal usage
- Use an authorized local Modal profile; repository documentation intentionally does not name private workspaces or credential objects.
- `modal run` is for temporary research runs; `modal deploy quant/code/production/modal_qlib_cn_a10g.py` updates the scheduled production app.
- **OpenCode Modal hard rule (applies to every future experiment guide): never pass the `--detach` option to `modal run` for experiments launched through OpenCode.** In the operator's OpenCode environment, detached Modal invocations can be interrupted/cancelled when the calling tool times out; detaching is NOT an approved way to protect a long job. Use a foreground, attached `modal run <script> ...` until it returns an actual final exit status.
- **Timeout gate before launch:** account for image build, queueing, every worker, finalization, and result retrieval; configure the OpenCode command/tool timeout to exceed the credible worst-case wall time. Run in a persistent foreground tool session; capture genuine CLI output and exit status using `set -o pipefail` and `modal run <script> ... 2>&1 | tee <redacted-local-log>`. If the OpenCode tool's timeout cannot cover the run, **STOP and request an approved long-lived foreground execution method or a separately reviewed bounded-batch plan**. Do not substitute `--detach`, `nohup`, shell `&`, or untracked background jobs.
- Keep the launcher attached until it exits; distinguish a command timeout/connection loss from a completed experiment, inspect the Modal app and immutable research artifacts before resuming, and retain app ID, actual logs, command, timestamps, status, source/code SHA, and scoped billing evidence for the reviewer. Never claim a PASS solely from a launch acknowledgement.
- This prohibition applies to **Modal's CLI option**, not to `git checkout --detach <sha>`, which is permitted for a clean, frozen experimental checkout. Before authoring or updating ANY Modal experiment instructions, check for and remove detached Modal invocations.
- Workspace-scoped volumes are isolated. Prepare data/benchmarks in the same authorized workspace that will execute the experiment.
- Isolated provider probes must mount the production Volume read-only and write only to a dedicated probe Volume. The full 36k-file directory seal is latency-bound; use the parallel archive reader (observed 213 s) and never reintroduce a sequential directory copy as the daily path.
- Do not print, paste, or commit deployment credentials. Configure them through the platform's secret-management UI/CLI outside the repository.

## Path discipline
- Do not encode a developer-specific checkout path in scripts or docs. Resolve the repository root from the current checkout or tool workdir.
- Run project tests from the repository root, or set `PYTHONPATH` to the current checkout dynamically.
- Tool file-read APIs take file paths, not shell pipelines.
## Conventions / gotchas
- Docstrings: Numpydoc style (`docs/developer/code_standard_and_dev_guide.rst`).
- `make clean` deletes `*.so/*.cpp/mlruns/build/dist`; use it before rebuilds, not casually.
- `qlib/_version.py` is generated by `setuptools_scm` — excluded from black, never edit.
- Known quirk: set `group_key=False` in `groupby` for pandas 1.5→2.0 compat.
- Logging via `qlib/log.py:get_module_logger`; don't `disable_existing_loggers`.
