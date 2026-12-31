# 每日信号自动运行（当前生产说明）

> 截至 2026-12-31，`qlib-prod-daily` v10 和 `qlib-prod-website` v9 均于 12 月 30 日从 `8fc82fe5e` 部署。见 [quant-v1.6.1 验收记录](../07-code-review/2026-12-31-quant-v1.6.1-release-readiness.md)、[上版验收记录](../07-code-review/2026-12-24-quant-v1.6.0-release-readiness.md)及 [11 月历史记录](../07-code-review/2026-11-12-production-deployment-status.md)。
> 生产已切换为 CSI300 / CSI500 / CSI1000 三市场、每市场独立 100 万账户、分市场 TopK/DropN。
> ChiNext 日更与网页展示继续暂停。部署凭据与私有 workspace 信息不写入公开仓库。
> 安全边界与凭证加固见 `quant/docs/07-code-review/2026-11-10-security-hardening.md`。
> 调样日遇到官方成分日期滞后或新成分历史回填不全，见[2026-12-14 故障复盘与人工续跑手册](16-rebalance-recovery-20261214.md)。

## 当前架构

```text
T 18:00（北京时间）
  → 构建 T 日 PASS overlay
  → 分别运行 CSI300 / CSI500 / CSI1000 的冻结 profile
  → 要求数据日 T 相对最近完成交易日的 lag = 0
  → 生成下一交易日 U 的各市场 TopK ranking / chart / paper artifact
  → journal 冻结 payloads，提交三市场 paper state
  → 归档榜单和 T 日 NAV 快照，由 Modal 上传 Cloudflare Pages

T 23:00 `daily_postclose_check`：只读核对 T/U receipt 和状态，失败时报错并依平台配置告警
T 23:15 `daily_evening_retry`：需要恢复时只转发至同一 daily_cron，已有主跑则排队
U 07:00 `daily_readonly_check`：只读最终核对，不补建或重算
```

四项定时任务在北京时间周一至周五触发，按交易日历判断是否执行。Website 无独立定时任务。23:15 的恢复时间为到期重训预留运行窗口；19:30 没有自动补跑。若主跑仍在进行，恢复调用在单容器协调器排队。若回执已通过核验，返回 `ALREADY_COMPLETED`，不再计算或推进账户。07:00 只读检查通过后、下一轮 18:00 前是常规部署窗口；避免在同一轮发布与巡检之间改变源码身份。

## 中文失败告警与 Pages 复验（2026-12-25 更新）

12 月 24 日 18:30，生产上传后的公网清单比较失败，随后独立重建与公网一致。当时未记录实际返回的清单，无法确定底层原因。23:00 巡检发现 `DATA_READY`，23:15 恢复复用了已有数据，23:15:40 写入 `COMPLETED`，公网 15 份数据和 6 份索引复核一致。12 月 25 日 07:00 只读巡检返回 `OK`。本次恢复与次晨巡检均由旧版本完成。

以下规则在部署新版本后适用。四项调度仍向 Modal 抛出失败，保留原始异常链。中文摘要写入异常正文，邮件发送和展示由平台控制；容器被终止等无法执行 Python 异常处理的故障可能只有平台提示。

- **P2 可等待 23:15 自动恢复**：仅限行情日当天 23:15 前的自然主跑或晚间巡检。可识别的行情请求超时、Pages 请求超时或连接重置、HTTP 408/429/5xx、发布核验清单缺失或仍为旧日期可提示等待。23:00 对 Pages 故障要求日期与阶段匹配的 `DATA_READY` 回执中有 `retryable_pages=true`。该字段只供告警使用，恢复前清除，不参与发布成功判定。不要并发补跑。
- **行情故障补充规则（12 月 30 日更新）**：18:00 自然主跑在行情构建阶段请求超时，或 BaoStock 明确因登录网络故障整批失败且缺失行情未补齐时，若没有发布回执，协调器在 `provider_builds/evening_alert.json` 记录时间、行情日、榜单日、来源及当日失败记录文件名。23:00 缺少发布回执时，若该提示匹配、失败记录集合未变化且尚无当天行情归档回执，则沿用 P2 并显示原故障时间及来源。下一次协调器启动时清除此提示。提示不影响发布或恢复决策，巡检仍以失败状态触发通知。
- **P1 立即人工检查**：同日清单冲突、文件摘要不符、权限异常、无明确网络故障证据的行情缺失、其他质量门禁失败、无有效故障提示的回执缺失、未知故障以及 23:15 恢复或 07:00 巡检失败。先查协调器是否仍在运行，再按失败阶段检查原始日志和回执。07:00 不会补跑。
- **Pages**：上传后立即核验，失败后依次等待 5、10、20、40、60 秒，最多六轮，累计主动等待最多 135 秒。600 秒函数预算内，若剩余时间不足以覆盖下一次等待及估算的 60 秒核验余量，停止重试并报错。查 `[pages]` 的阶段、尝试次数、HTTP 信息、预期与实际日期及摘要前缀。仍需核对部署身份、清单、数据和索引后才能写入 `COMPLETED`。

## 免费数据源排障速查

以下日志和续传规则以部署包含本次改动的代码为准。先查 Modal 的 `daily_cron` 和 `ensure_overlay` 调用状态，再按时间查看日志。单次请求异常不代表整次运行失败。任务仍在运行时不要重复提交。

| 日志 | 如何判断及处理 |
|---|---|
| `[overlay] materializing` → `base ready` | 正在加载昨日底座、解析交易日历。进入 `[csindex] fetching` 后才开始下载官方文件。 |
| `[csindex]` | 六份文件串行下载，每份最多尝试三次，连接/读取超时分别为 10/120 秒。403 不重试；408、429、服务端错误及传输异常依次等待 15、120 秒。`Retry-After` 不超过 60 秒时取其与本次退避的较大值，超过 60 秒则停止重试。单次 Provider 构建共享 300 秒退避预算（含成分日期回退，不含请求耗时）。`remaining` 为剩余预算；不足时不缩短等待，保留已验证的文件供后续恢复。 |
| `[sina] checkpoint`、`unsaved_batch`、`[overlay] sina ready` | `checkpoint` 表示已写入行情批次，`unsaved_batch` 表示本批没有可写入的行情。缺日期或有效后复权价格时，错误保留到补齐。429 触发共享冷却；等待会超过批次期限时停止请求。403 不由外层逐股重试重新发起。 |
| `[baostock] login` | 仅日常补行情的隔离子进程登录阶段对网络错误码 `10002001`–`10002008`、连接异常或超时退避 15、60 秒，最多三次登录。等待计入原有 10 分钟批次期限，剩余时间不足则停止；单次阻塞仍由父进程硬截止。认证、权限、解析错误不重试。逐股查询和历史回填不增加重试。 |
| `[overlay] baostock checked`、`BaoStock supplied raw series` | 分别表示补充行情和交叉校验的获取结果、缺失原始行情的补充数量。整批零行且有错误时也提交当天缓存的 `baostock_errors.json`，不覆盖已有行情；后续成功写入时更新错误文件。最终以调整证据检查和 Provider `PASS` 为准。 |
| `[baostock] history`、`[history]` | 区分已处理、下载失败、超时和通过重建校验的数量。`deadline_exceeded` 只统计有明确超时证据的项目；具体股票和原因见 `PipelineError`。只保留通过重建的历史。停牌跳过标记单独保存，补跑时须再次确认底座日及全部目标日的停牌证据。 |
| `[risk] ST` | `switching to backup` 表示开始切换，`verified source=...` 才表示取得快照。`reference-only` 是降级，不能解读为未发现 ST。 |
| `[names] primary`、`reused=tencent` | 名称主源失败后，逐份校验本轮 ST 备用源已取得的腾讯行情，逐股取最新有效名称，再用缓存补缺。`refreshed` 和 `cached` 分别是行情和缓存提供的去重代码数。不为名称另发腾讯请求。 |
| `[names] cache rejected`、`cache unreadable` | 前者表示旧表校验失败，后者表示读取异常。缓存支持 UTF-8 BOM。没有有效缓存时，重建至少需要 5000 个不同代码，且覆盖沪深京三市。无法取得有效名称表时不将坏表写入公开快照，网站构建可沿用此前快照中的名称表。 |
| `[names] market=...` | 网站构建按市场记录最新使用日的榜单 `ranking`、持仓及待买卖股票并集 `paper` 的名称覆盖数。`missing`、`codes` 为两组去重后的缺失数和代码；`paper=unavailable` 表示无法核对该组，不能解释为零缺失。名称缺失显示“名称待更新”，覆盖完整不代表更名信息实时。 |

**中证文件续传：** 三市场串行下载。首次下载或强制刷新中断时，`cn_data_overlay/ingest_cache/<T>/ingest-cache-v2/csindex-*.json` 保留本轮已校验文件。重跑核对交易日、URL、1 小时有效期和 SHA-256，重新解析文件，仅补缺失或无效项。仅 T 日成分文件可单独复用；月度权重允许较早日期，核验指数代码、行数、成分代码唯一性及权重数值。整组写入 `memberships.json` 后清理本轮单文件。成分和权重分别保留实际获取时间，普通日整组有效期从最早文件起算。调样日仍须全部市场具备当日成分证据，完整同日证据不受普通有效期限制。

**恢复与验收：** 失败时查私有卷 `provider_builds/<T>/failed-*.json`（若已生成），按[人工续跑手册](16-rebalance-recovery-20261214.md)复用缓存。成功以 `postclose_status/<U>.json` 的 `COMPLETED` 和公网核验为准。

## 生产协议

| 市场 | Profile | 标签 | 组合 | 1M lineage |
|---|---|---|---|---|
| CSI300 | `59b93929_top10_drop1_10d` | 10d | Top10/Drop1 | `59b93929_top10_drop1_10d_canonical_1m` |
| CSI500 | `raw10d_c98856b4_top20_drop2_20d` | 20d | Top20/Drop2 | `raw10d_c98856b4_top20_drop2_20d_canonical_1m` |
| CSI1000 | `c98856b4_top10_drop1` | 20d | Top10/Drop1 | `c98856b4_top10_drop1_canonical_1m` |

- 信号：T 日收盘形成，供下一交易日 U 开盘使用；买入 5bp / 卖出 15bp，最低 5 元，委托数量遵循板块和日期相关规则；
- 重训：固定 20-session 时钟，原点 `2026-09-18`；新谱系首次运行或缓存缺失时先 bootstrap；
- 账户：三市场各自独立 100 万生产 paper；`2026-10-08`–`2026-11-02` 为 point-in-time 回补，`2026-11-03` 起为前向 paper。网站另有自 `2026-10-08` 开盘开始的独立因果重建账户，首日使用 `2026-09-30` 收盘评分；两条账户链不拼接；
- freshness：使用日 U 对应的上一真实交易日 T 必须有完整收盘数据；交易日历不可验证或数据滞后时 fail closed；
- paper：三市场状态分别按 journal 链提交，不继承旧 100M 账户，不跨市场共享现金/持仓；
- 历史记录：同日 artifact 不做事后重写；旧 100M 账户只读归档。

历史 1M 全周期与 2025–2026 扩展指标见下列文档；旧执行合同证据范围以[策略手册](../00-strategy-handbook/STRATEGY_ATLAS.md)和其引用的审计记录为准：

- `quant/docs/08-current-window-backtest/19-g2-1m-account-replay-20261103.md`
- `quant/docs/08-current-window-backtest/20-g2-1m-2026-holdout-20261103.md`

## 部署

生产部署需要单独授权。部署前检查干净的提交与远端一致，并从 `modal_qlib_cn_a10g.py` 确认 `QLIB_DEPLOY_PROFILE` 选中生产分支；该 selector 与 Modal 授权 profile 不是同一概念。以下变量须由操作者先在本地设置，勿把私有 profile 或凭据写入仓库。

```bash
: "${QLIB_DEPLOY_PROFILE:?请设置源码中的生产 selector}"
: "${QUANT_MODAL_PROFILE:?请设置已授权的 Modal profile}"
: "${QUANT_MODAL_ENVIRONMENT:?请设置生产 Modal environment}"

# 使用同一 checkout 和 selector，先 Website，后 Daily。
env QLIB_DEPLOY_PROFILE="$QLIB_DEPLOY_PROFILE" .venv/bin/modal deploy \
  --profile "$QUANT_MODAL_PROFILE" --env "$QUANT_MODAL_ENVIRONMENT" \
  quant/code/ops/website_simulation_modal.py
env QLIB_DEPLOY_PROFILE="$QLIB_DEPLOY_PROFILE" .venv/bin/modal deploy \
  --profile "$QUANT_MODAL_PROFILE" --env "$QUANT_MODAL_ENVIRONMENT" \
  quant/code/production/modal_qlib_cn_a10g.py
```

部署前必须核对 selector 实际解析到生产 App/Volume，不能仅以变量非空代替核对。部署后只读核对两个 App 的版本和提交、Daily 四个 cron、Website 无 cron、函数资源与 `daily_cron` 单容器限制；之后按自然运行结果核验 provider receipt、三市场 journal/paper state、website receipt 和网页更新。若 23:00 检查时主任务仍在运行，23:15 恢复会排队；不得绕开协调器并发重跑。

### Pages 从 Modal Volume 直接发布

本节描述 Volume 发布链路。隔离预览、一次性补发、App 切换和切换后的自然运行分别验收。

生产侧只向 Modal 写每日榜单和收益，不再自动写 GitHub。GitHub 保留代码、冻结研究证据和网页合同测试。现有网站开发工作流只构建冻结夹具，不上传公网。Cloudflare 仍托管正式站，其现有项目、域名和历史日历不变。

- `qlib-prod-data` 仍保存 Provider、信号 journal 和独立 paper state。`qlib-prod-website-simulation` 仍保存网站模拟的结果、账本和续算祖先。模型、执行和收益计算合同不变。
- `qlib-prod-publication` 只保存网站可公开的数据。固定历史基线后，每个交易日一个不可变快照，包含三市场 12 个 signal sidecar 和 3 条 NAV 曲线，绑定 Provider、发布源码、前一交易日快照和实际字节。名称主源的两次尝试及重试等待共用 75 秒预算，到期终止抓取，按上述顺序复用本轮腾讯行情或缓存。只有校验通过的新表才替换缓存。缺多市场文件、缺档或摘要偏离均停止发布。
- `publish_pages` 只读公开卷，用已随 App 部署的代码构建和上传，不克隆仓库，不挂载 Provider 或账户卷。网站保留最近一年及首日比较需要的前一交易日，旧数据留在归档。上传前后核对同一份不可变快照、三个市场的实际文件和 v1/v2 六个日期索引。协调器仅在公网验证通过后把 `DATA_READY` 改为 `COMPLETED`。仅上传失败时，23:15 复验并从冻结快照重传。
- 上传函数单独引用 `pages-publish`，包含 `CLOUDFLARE_ACCOUNT_ID` 和仅授权 `Cloudflare Pages: Edit` 的 `CLOUDFLARE_API_TOKEN`。两个生产计算入口和巡检不需要 GitHub PAT。现有 Secret 保留至正式验收及回滚窗口结束。

#### 正式站验证与恢复

1. [上传函数](../../code/ops/pages_publication.py)拒绝用较早使用日覆盖更新的公网回执或市场索引。公网回执已与本轮构建一致时跳过上传，仍执行验证。
2. 部署专属域名可能由 Cloudflare Access 保护，返回登录重定向。保持保护开启。通过 Cloudflare API 检查生产部署 ID、URL 格式、生产环境、`main` 分支、包含构建摘要的提交消息及部署成功状态。
3. 从正式站读取 `deployment-receipt.json`，比对发布清单、15 个数据文件和 6 个日期索引的摘要。再次查询 API，确认同一部署 ID 及元数据仍有效。仅看到上传成功或页面可打开不足以确认发布完成。
4. 若信号与网站已完成而 Pages 核验失败，保留 `DATA_READY` 和冻结快照。核对上述三步及最近一次任务状态；通过原协调器恢复，只在需要时上传。不要改写历史快照、重复推进账户或用人工数据绕过验证。以 `COMPLETED` 及随后巡检结果验收。

#### 历史基线和预览

从最后一份已通过旧链路业务验收的 GitHub 提交生成基线。T 为收益估值日，U 为榜单使用日。先准备 SHA 固定的源文件清单、原始 Git 数据压缩包和完整基线 JSON，在本机留一份独立备份。基线必须覆盖切换前最后一次生产，不可漏掉并发 cron 新写入的日期。

```bash
.venv/bin/python quant/code/ops/prepare_publication_baseline.py \
  --commit "$CUTOFF_GIT_SHA" --session-date "$PAGES_SESSION_DATE" \
  --usage-date "$PAGES_USAGE_DATE" --output "$PAGES_BASELINE_DIR"
```

将 `baseline.json` 写至新建独立 Volume 的根目录并核对摘要，压缩包和 `inventory.json` 放在迁移归档路径。已有文件不覆盖。现有 App 和生产数据卷无需写入。仅前台调用固定预览入口，不能把预览别名配置成生产分支。调用前为镜像构建、排队、10 分钟函数预算及回执下载预留启动器超时。

```bash
.venv/bin/modal run --profile "$QUANT_MODAL_PROFILE" --env "$QUANT_MODAL_ENVIRONMENT" \
  --write-result "$PAGES_PREVIEW_RECEIPT" quant/code/ops/preview_pages_modal.py::preview \
  --session-date "$PAGES_SESSION_DATE" --usage-date "$PAGES_USAGE_DATE" \
  --snapshot-sha256 "$PAGES_SNAPSHOT_SHA256"
```

预览验收三市场排名、收益、两个版本的日期索引及同站样式，确认正式别名没有移动。演练上游中断和仅上传失败的情况时，分别验证私有 journal 恢复及公开快照重传，不用手动重跑代替自然验收。

#### 正式切换和回退

上一周期 07:00 巡检结束后、下一次 18:00 主跑前，在两个 App 都空闲时核对旧链路最新 T/U、三市场账户状态、历史基线摘要和已验收预览一致。从同一固定代码提交先部署 Website，再部署 Daily。首轮验收检查无新增 GitHub 数据提交、Volume 快照完整、网站三个市场更新，以及 23:00、23:15 和次日 07:00 的真实自然任务。上线前不删除旧 Git 文件。上线后另行审核冻结测试、研究及历史文档依赖，才从当前跟踪树移除冗余生产数据，不重写历史。

预览或上传失败时不切换正式站。正式站回退至已验收的 Pages 部署不回退模拟账户或 Provider。首轮 Volume-only 已推进以后，若需要撤回生产 Apps，应先核对新 journal 和封存数据之后再定回退起点，不反滚账户状态或直接补写漏掉的 Git 历史。

在 Modal 工作区之外保留基线备份和后续日快照。运行后可用 `modal volume get` 将 `/days` 下载到新的日期化本机备份目录。保留 `baseline.json` 和快照 JSON 原字节，在恢复前核对摘要及交易日链。不把 Cloudflare 的部署记录当历史归档。

旧目录的逐文件去向、冻结样本和离线入口见[发布归档与清理清单](07-publication-archive-inventory-20261209.md)。

#### 2026-12-08 预览验证记录

- 从 Git 提交 `2cbeecc77535bf004e5a015f1e94a13f110b1eeb` 导入 T=2026-12-07、U=2026-12-08 的基线。重新下载独立 Volume 迁移压缩包，逐一比对 794 个路径的 SHA-256。本机另存压缩包与清单。
- 隔离预览使用固定快照 `85786b52c040bf8efe073822eef113f4d74ee029c63c417156ad54dfa61a789c`，每市场 44 个日期。公网逐文件验证 15 个榜单/收益文件、六个 v1/v2 日期索引，另抽查六个历史榜单并确认 CSS 和 JS 字节。预览未改动正式别名。Chromium 交互检查因本机缺少系统库未运行，不能作为浏览器验收证据。
- 使用相同预览产物一次性补发正式 Pages，独立回读 21 个发布文件及三市场历史样本。此次没有部署 App 或修改 cron。12 月 8 日 07:00 的旧版自然巡检返回 `OK`，三市场账户合同和 Provider 摘要与已导入基线吻合。
- 本次切换不移除 Git 旧数据。继续沿用相同的 Provider、策略、账户合同与网站续算身份。App 部署成功及首次新链路自然运行分开验收。

#### 2026-12-09 部署后验收

当时的 Daily v3（`6f4335fc0`）为名称表更新设置了总超时。

12 月 9 日 18:00 自然主跑于 18:21:30 写入 `COMPLETED` 回执，完成当日估值和 12 月 10 日榜单发布。23:00 巡检返回 `OK`，23:15 返回 `ALREADY_COMPLETED` 并跳过补跑，12 月 10 日 07:00 巡检返回 `OK`。公开 Volume 快照、前序摘要、Pages 回执以及公网 15 个三市场榜单和收益文件、6 个日期索引均核对一致。信号已提交到 Volume，发布回执中的 GitHub 提交字段为空。验收通过后按清单移除了当前分支上的旧发布副本。
