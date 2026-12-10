# 旧发布产物归档与清理清单

正式发布从 Modal 的公开发布卷构建，Cloudflare Pages 提供站内 `/signals/`。GitHub 中这批历史文件来自切换基线提交 `2cbeecc77535bf004e5a015f1e94a13f110b1eeb`，覆盖截至 2026-12-07 的收益和截至 2026-12-08 的榜单。

[逐文件清单](../../data/publication_archive/20261208-inventory.csv)记录 794 个文件的旧路径、SHA-256、字节数、去向和新路径。原始文件的完整备份由发布卷迁移归档、本机独立副本和固定历史提交保留。清单归类如下。

| 去向 | 文件数 | 用途 |
| --- | ---: | --- |
| `website_fixture` | 242 | 三市场 18 个历史回补日期和 11 月 6 日人工覆盖样本，含完整榜单 sidecar、名称表、冻结日期索引、网站 NAV 兼容副本和一份旧 100M 账户样本 |
| `paper_nav_fixture` | 3 | CSI1000 的 11 月 3 日待结算样本，以及 11 月 4 日和 5 日工件中的两份纸面结算报告 |
| `archive_only` | 549 | 其余榜单和 sidecar、旧 100M 系列及 96 份历史网站模拟快照，按旧路径保存在完整归档 |

保留样本均复制原字节。测试文件位于 `quant/tests/fixtures/publication/`。其中 `website/` 用于离线 Pages 构建和三市场前端合同回归，`paper_nav/` 用于冻结的 canonical paper 审计。网站模拟 NAV 与 canonical paper 结算分别核对。旧 100M 样本保存在 `website/archive/`，离线构建也只打包顶层的 CSV 和 JSON。

## 本地入口

```bash
bash quant/website/build_site.sh /tmp/qlib-frozen-site
node --test quant/tests/test_publication_e2e.cjs
python -m pytest -q quant/tests
```

离线构建的缺省输入是冻结网站样本。正式发布以第二个参数传入 Modal 快照物化目录。历史影响审计要求完整历史输入目录，避免以较小的冻结样本代替一次全量历史审计。

## 提取历史归档

需要复现历史报告时，使用报告对应的 Git 提交或已核验的原始备份。下面的例子提取切换基线。较早的报告应改用与当时输入 SHA 匹配的提交。

```bash
archive_commit=2cbeecc77535bf004e5a015f1e94a13f110b1eeb
restored_dir=$(mktemp -d)
git archive "$archive_commit" -- quant/data/signals quant/data/website_simulation | tar -x -C "$restored_dir"
RESTORED_SIGNALS_DIR="$restored_dir/quant/data/signals"
python quant/code/audit/audit_repair_impact.py \
  --signals "$RESTORED_SIGNALS_DIR" --output "$restored_dir/repair-impact.json"
```

这里的历史提取只在操作者明确复现时使用。用于同一次对账的收益序列、成交账本和报告应来自同一份冻结证据。影响审计报告使用 `signal_archive/` 作为输入哈希的逻辑路径。

## 当前范围

本次完成归档清单和引用迁移。在省略两个旧目录的隔离副本中，Python 测试 1,317 项通过、2 项跳过，Node 测试 34 项通过，离线 Pages 构建成功。使用 12 月 9 日已发布的 Volume 快照本地重建，整站 SHA-256 与当期发布回执一致。

12 月 10 日首轮自然周期验收通过后，从当前分支移除清单中的 794 个旧文件。清理前，逐一校验了本机独立归档中的全部文件与工作树原件、清单 SHA-256 一致。冻结样本、归档和历史提交仍可用于离线复现。[生产验收](06-cron-setup.md#2026-12-09-部署后验收)
