# 445 文件整包耗时 3h02m 与 risk_profile 计数口径：只读分析 + 补丁草案

- 分析对象：`production` 分支 `9ab52b9`（= `be2d395` 叠在 `4fb510a` 上；`9ab52b9` 只重签指纹基线，无代码变化）
- 对照版本：`4fb510a`（该分支的父提交）、`02f58a6`（`prod-02f58a6`，更早的生产点）
- 结论性质：只读代码 + 本地可复现实验；**未部署、未改 data/、未连生产库**
- 本目录产物：`patches/0001-lease-ttl-and-claim-guard.patch`、`patches/0002-count-scope.patch`、`prod-evidence.sql`、`recheck_counts.py`

---

## 0. 结论先行

### 问题 1：每片 49s → 138s，新版本没有“每片新增重活”

1. **新版（`4fb510a → 9ab52b9`）对分片执行路径零改动。** 逐函数比对函数体 md5，以下全部一致：
   `_execute_persisted_chunks`、`_plan_scan_chunks`、`_execute_scan_in_chunks`、`_absorb_chunk_issues`、`_merge_issue_payloads`、`call_scanner`。
2. 任务里点名的四个嫌疑，实测都解释不了 90s/片：
   - `scan_chunks` 写入：79~89 片整单总计 **< 1 秒**（本地 WAL 实测，见 §2.2）。
   - `findings.aggregate`：**不在分片循环里**，只在交付/报告页执行；3482 条实测 **39ms**。
   - `progress bridge`：只在**网页异步扫描**启动（`modules/scan.py:1127`）；本单 `api_scan_1798388311289_6` 走 API 队列路径，**根本没启动 bridge**。
   - `compute_chunk_budget`：只决定**租约 TTL / 心跳停止判据**（`modules/api.py:1408`、`825-903`），不参与 HTTP 超时；HTTP 超时仍是 `compute_dynamic_timeout`（`modules/scanner.py:503-506`），与旧版逐字一致。
3. 在“机器 load 0.12、引擎并不忙”这个前提下，代码里只剩两个能造成“空等/重复算”的机制（需生产数据二选一或叠加）：
   - **A. 重启后租约空等**：心跳把租约 TTL 续成 `chunk_budget + 90 ≈ 1545s`（`modules/api.py:880`）；进程一重启，`_resume_orphaned_scans` 必须等到 `lease_expires_at < now` 才续跑（`modules/api.py:1793-1795`）。**每次重启最多空等约 26 分钟**。3h02m 与 64m 相差 2h02m ≈ 4~5 次重启的空等，且与“load 0.12”完全吻合。
   - **B. 双执行者抢单**：`claim_scan` 只判 `scan_status='pending'`（`modules/scan_chunks.py:151`）。API 扫描整单一直停在 `pending`，于是**任何进程都能无条件抢单并 bump epoch**，把正在跑的执行者瞬间 fence 掉；引擎并发=1 时，同一批片被重复送进引擎，表现为总时长成倍。
4. 最小修复：`patches/0001-lease-ttl-and-claim-guard.patch`
   - 租约 TTL 与片预算解耦（300s；心跳仍每 5s 续，60 倍余量），重启后最多 5 分钟续跑，而不是 26 分钟；
   - `claim_scan` 增加“租约空闲 / 已过期 / 本来就是自己”条件，禁止无条件抢单。
5. **仍需生产侧取证才能定性**：每片真实墙钟分布、`attempts`、引擎自报 `elapsed`、重启时间点。字段与命令见 §3。

### 问题 2：3482 / 1443 / 1461 是三个不同分母，不是算错

| 数字 | 来自哪个字段 / 哪一步 | 集合口径 |
|---|---|---|
| **3482** | `results.issues` 条数（= `scans.issue_count`） | 引擎**原始**条目；分片合并时已按 `(file, line, rule_id)` 去重一次（`modules/api.py:1152-1158`） |
| **2021** | 3482 − 1461 | `report_verdict` 判为 `excluded`：`ai_source='ai_false_positive'` 且 `ai_confidence>=80`（`modules/report_verdict.py:128-135, 211-215`） |
| **1461** | `must_count + should_count`（= 报告页 `visible_issues_count`） | **复核后可见**集合；不含复核未采纳 |
| **1443** | `finding_unique` | 对 1461 条按**稳定指纹**去重（`modules/findings.py:54-76, 104-120, 179-192`），合并 18 条完全重复 |

- 1461 **不是**从 3482 直接去重来的，1443 **也不是** `unique(file, rule)`：代码里的去重键是指纹
  `sha1(normalize(file) | line | normalize(rule) | normalize(title) | normalize(description))[:16]`。
- 真正的问题在**文案与作用域**，不在算法：
  1. 报告页把 1461 标成“原始”（`templates/report.html:487`），而页面别处的“原始”指 3482（`total_issues`）——这是误读来源。
  2. 报告页 `finding_total/unique` 作用域是“必须修+建议改”，API `grouping.total/unique` 作用域是“全部 issues”（`modules/api.py:334`）——同名指标两个 scope。
  3. `risk_profile.counts` 在可见集合上**又剔除了一次风格类**（`modules/scoring.py:1421-1425`），合计可能 ≠ `finding_total`，但没有字段说明差在哪。
- 统一口径 + 修复：`patches/0002-count-scope.patch`（展示顺序固定为 `原始 → 复核未采纳 → 可见 → 指纹去重`，API 带 `scope/visible_total/excluded_total/dedupe_key`，risk_profile 带 `input_issues/filtered_out`）。

---

## 1. 版本基线核对

```
origin/production = 9ab52b99c14bc946d8b9ba28125eaeb761d7948e
父提交          = be2d395（feat(trust+security) 结果可信度 1-6 + 安全 7-13）
再上一提交      = 4fb510a（chore: 忽略 SQLite WAL/SHM 侧文件）
更早生产点      = 02f58a6（prod-02f58a6）
```

- `9ab52b9` 相对 `be2d395` 只有 `scripts/site_files_baseline.json` 指纹重签，**无运行时代码变化**。因此“新版”实际就是 `be2d395`。
- `git diff 4fb510a 9ab52b9` 只改：`api.py`（限流/上传加固/增量基线/响应聚合）、`findings.py`（新增）、`redaction.py`（新增）、`scoring.py`（risk_profile）、`scan.py`（报告页聚合 + 反馈接口）、`db.py`（2 个迁移/1 个索引）、`result_retention.py`（error_logs 保留）、`app.py`（脱敏/去重路由）。
- 关键函数函数体 md5 一致（`4fb510a` vs `9ab52b9`）：

```
_execute_persisted_chunks   95444b89cb0de61d7783b6f00525eac4
_plan_scan_chunks           e45a384cee7884d57293262721ec96dc
_execute_scan_in_chunks     2d36e41f63fb7f77359ae5533b6ad37c
_absorb_chunk_issues        1ae76707259c47c547dbd3aa9c56ff07
_merge_issue_payloads       27d35ab26f86f250f3b2c4586c8f21a1
call_scanner                b04b376d5367a3ad9ab3c95cff9d4013
```

- `scan_chunks` 持久化 / 租约 / `compute_chunk_budget` **不是本批新增**：`modules/scan_chunks.py` 首次出现在 `fe352a8`，`compute_chunk_budget` 首次出现在 `5726017`。若“上轮 64m”跑的是 `02f58a6`（该版本没有 `scan_chunks.py`、没有 `compute_chunk_budget`），那它们才算“新”，但实测成本仍然 < 1s（§2.2）。

---

## 2. 问题 1：逐项核查“每片新增的重活”

### 2.1 分片执行循环（生产代码，`modules/api.py:1369-1453`）

每片真实动作只有 6 个：

| 步骤 | 代码 | 是否写库 | 单次量级 |
|---|---|---|---|
| 读片输入 | `json.loads(row['input_json'])`（1404） | 否 | 数十 KB |
| 算片预算 | `compute_chunk_budget(files)`（1408） | 否 | 纯计算 |
| 认领片 | `claim_chunk`（1409）→ 1 UPDATE + SELECT + commit | 是 | ~2ms |
| 写游标 | `_set_chunk_cursor`（1414）→ 1 UPDATE + commit | 是 | ~0.4ms |
| 写进度 | `_update_scan_progress`（1428）→ 1 UPDATE + commit | 是 | ~0.4ms |
| 落片结果 | `finish_chunk`（1440）→ 1 UPDATE(json.dumps) + commit | 是 | ~4ms |
| 让路 | `sleep(0.8)` + `gc.collect()`（1446-1448） | 否 | 0.8s |

片间让路 0.8s 是**旧版就有**的（`4fb510a` 同函数同 md5），79 片合计 63s，不是新增。

### 2.2 本地实测（445 文件 / 15.5 万行 → 89 片，WAL + synchronous=FULL）

用生产代码原函数跑临时库（`analysis/patches` 同源；不碰 data/）：

```
code files=445 lines=154860 bytes=3.4MB
chunks=89
per_attempt(min/max)=362/364s   chunk_budget(min/max)=1455/1463s
store_plan rows=89 bytes_in_db(input_json)=3.6MB dt=0.099s
claim=0.193s  cursor=0.031s  progress=0.031s  finish=0.361s   ← 89 片合计
completed_payloads=89 load=0.024s merge=0.001s
clear_payloads rows=89 dt=0.223s
concurrent small writers: ok=14 locked=0 (5s window)
```

**整单片级 DB 总开销 ≈ 0.96s。** 生产盘 fsync 再慢 20 倍也只是几十秒，无法解释 2 小时差。
（生产 79 片、`total_lines` 未知；条数不同不改变结论的量级。）

### 2.3 四个嫌疑的结论

| 嫌疑 | 是否在分片路径 | 证据 | 结论 |
|---|---|---|---|
| `scan_chunks` 写入 | 是 | `store_plan` 0.10s + 每片 4 次 commit 共 0.36~0.62s + `clear_payloads` 0.22s（§2.2） | **不是根因**；保留为可观测项 |
| `findings/aggregate` | **否** | `modules/api.py:334`（交付响应）、`modules/scan.py:1563`（报告页）；3482 条实测 39ms | **不在扫描期间执行**，排除 |
| `progress bridge` | **否（本单）** | `modules/scan.py:1127` 只在网页 `_async_scan_task` 启动；API 扫描无调用点；且 `_POLL_SECONDS=0.4`、Sig 不变不写库（`modules/scan_progress_bridge.py:22,33-62`） | 与本单无关；仅网页扫描可能制造写锁抖动 |
| `scanner compute_chunk_budget` | 否 | 只用于租约 TTL（`api.py:1408`）和心跳停止判据（`api.py:866`）；HTTP timeout 用 `compute_dynamic_timeout`（`scanner.py:503-506`） | **不改变单次引擎耗时** |
| DB 写锁 | 是（潜在） | `get_db()` 未显式设 `busy_timeout`（`modules/db.py:8-16`），Python 默认 5s；每片 4 次写；`_update_scan_progress`/`_set_chunk_cursor` 失败只告警（`api.py:1087,1109`） | **最多 +10s/片**（两次可吞异常 × 5s），不足以解释 90s；若出现 `database is locked` 会在日志留痕 |

### 2.4 剩下能解释“机器闲、耗时长”的两个机制

#### A. 重启后的租约空等（最高嫌疑）

- 心跳线程每 5s 续租，但 TTL 写成 `max(60, chunk_budget + 90)`（`modules/api.py:880`）。2000 行/片的 `chunk_budget ≈ 1455s`，即 **TTL ≈ 25.8 分钟**。
- 进程重启后，`_resume_orphaned_scans` 的筛选条件是 `lease_expires_at < now`（`modules/api.py:1793-1795`）；新进程什么都不能做，**只能干等租约自然过期**。
- `_reap_stale_scans` 又明确跳过 `chunk_total>0` 的单（`api.py:1692-1693`），不会提前判死。
- 数量级：2h02m ÷ 25.8min ≈ **4.7 次重启**。测试/部署期间 `systemd Restart=always`（`xinpect-website.service`）重启几次完全可能。
- 与观测完全吻合：load 0.12（无引擎调用）、没有任何片失败、最终 79/79 完成。

#### B. 双执行者抢单（会重复烧引擎）

- `claim_scan` 的 WHERE 只有 `scan_id=? AND scan_status='pending'`（`modules/scan_chunks.py:151`）。
- API 扫描从出队到收尾一直是 `pending`（`_claim_queued_scan` 写 pending、`_finalize_scan_success` 才改 completed），所以：
  - 第二个调度器 / 重启后的新进程 / 手工触发，都能直接 `claim_scan` 成功；
  - 每次抢单 `scan_epoch+1`，旧执行者下一片检查 `ep != epoch` 立即 `_ScanFenced`（`api.py:1399-1402`）；
  - 旧线程已经发出的引擎调用仍会跑完（结果被丢弃），新线程从第一个未完成片重跑——**同一片可能进引擎 2 次**。
- 引擎 `SCAN_MAX_CONCURRENT=1` 时，重复调用串行排队，总时长近似翻倍；再叠加一次重启空等，就是 3 倍量级。
- 判别只需一个字段：`scan_chunks.attempts`。**任一片 >1 就说明发生过重认领**。

### 2.5 生产取证清单（由主会话向生产侧要）

**A. `scans` 行（只读一条 SQL）**

```
scan_id, scan_status, created_at, started_at, duration_seconds,
chunk_total, chunk_index, chunk_started_at, chunk_budget_seconds,
last_heartbeat_at, lease_expires_at, lease_owner, scan_epoch,
issue_count, total_lines, total_bytes, length(results), scan_error
```

**B. `scan_chunks` 每片时序（终态后 payload 已清，但时序/次数保留）**

```
chunk_idx, status, lines, attempts, owner, epoch,
started_at, finished_at,
round((julianday(finished_at)-julianday(started_at))*86400,1) AS wall_s,
budget_seconds, length(input_json), length(result_json)
```

判读：
- `wall_s` 分布若“多数 ~49s、少数巨大空档” → 支持 A（重启空等）；
- `attempts > 1` → 支持 B（重复执行）；
- `wall_s` 普遍 ~138s 且 `attempts=1` → 引擎侧整体变慢，转引擎取证（非本站代码）。

**C. journal（按 scan_id 过滤，取 3h 窗口）**

```
journalctl -u xinpect-website --since "<start>" --until "<end>" \
  | grep -E "api_scan_1798388311289_6|调用扫描引擎|扫描完成:|扫描超时设置|瞬时错误|续跑|接管|progress ticker|database is locked"
```

要重点看：
- `调用扫描引擎: files=..., code_size=...` 的**行数**（>79 即重复调用）；
- `扫描完成: issues=..., elapsed=..s` 是**引擎自报耗时**，与 `wall_s` 相减即本站开销；
- `scan ... 检测到重启遗留，从断点续跑（epoch=..）` 的次数；
- `扫描引擎瞬时错误(第N次)` 的重试次数；
- `database is locked` / `progress ticker ... 写心跳失败`。

**D. 服务重启时间点**

```
journalctl -u xinpect-website --since "<start>" --until "<end>" \
  | grep -E "Started|Stopped|Main process exited|Scheduled restart"
systemctl show xinpect-website -p NRestarts
```

**E. 版本/开关/引擎**

```
git -C /opt/xinpect-website rev-parse HEAD          # 确认真的是 9ab52b9
grep -E "SCAN_CHUNK_MODE|SCAN_CONCURRENT_SLOTS" /etc/xinpect/website.env
curl -s -H "X-API-Key: $KEY" <scanner>/health       # 引擎 version / brain_ids
```

**F. 上一轮 64m 的对照**

同一个 `scan_id` 或至少：上一轮 scan_id、当时 `git rev-parse HEAD`、`SCAN_CHUNK_MODE`、引擎 version、`duration_seconds`。

### 2.6 最小修复（0001）

见 `patches/0001-lease-ttl-and-claim-guard.patch`：

1. `modules/api.py`：新增 `_LEASE_TTL_SECONDS = 300`，心跳续租用它；`_budget + _TICKER_BUDGET_GRACE` 只保留为“停止续租”的判据。
   - 效果：重启后最多 ~5 分钟续跑；长片（548s）仍由 5s 心跳持续续租，不会被误回收。
2. `modules/scan_chunks.py`：`claim_scan` 增加 `AND (lease_expires_at IS NULL OR lease_expires_at < ? OR lease_owner=?)`。
   - 效果：有活执行者时抢单返回 None，杜绝双跑；重启/过期接管保持原语义。
3. 回滚：纯逻辑、无 schema 变更；需要整体回退时仍可用 `SCAN_CHUNK_MODE=off` 回到 `_execute_scan_in_chunks`。

> 说明：这两条是把“能解释 3h 的机制”堵住，并让下次可判别；在拿到 §2.5 的 A/B 证据前，不应宣称 3h 根因已 100% 坐实。

---

## 3. 问题 2：计数口径的精确来源与关系

### 3.1 生产代码里的完整链路（报告页）

```
results.issues                        3482   ← 引擎原始；分片合并已按 (file,line,rule) 去重
  └─ _format_visible_issues(vip)      3482   ← VIP 全量（modules/scan.py:308-316）
      └─ report_verdict.build         分三层（modules/report_verdict.py:211-215）
          ├─ must      1097*
          ├─ should     364*
          └─ excluded  2021   ← ai_false_positive 且 confidence>=80
      visible = must+should = 1461            ← 报告首屏「必须修/建议改」、visible_issues_count
          └─ findings.dedupe(指纹) → unique 1443，duplicates 18
          └─ compute_risk_profile(visible) → counts 合计 ≤ 1461（再剔除风格类）
```

\* 1097/364 是用合成数据复算的示例分布，生产实际值以 `must_count/should_count` 为准；1461 是给定事实。

对应代码：
- 分层：`modules/scan.py:1500-1514`；`severity_counts` 取 `visible_issues`（`scan.py:1522`）
- 指纹：`modules/findings.py:54-76`；去重：`104-120`；聚合：`179-192`
- 报告页注入：`modules/scan.py:1563-1573`、`1575-1626`
- 文案：`templates/report.html:487`

### 3.2 为什么 1443 不是 unique(file, rule)

- 合并阶段去重键是 `(file, line, rule_id)`（`api.py:1152-1158`），**不是** `(file, rule)`；同一规则在同一文件的不同行本来就是多条。
- 报告页“去重后”用的是**指纹**，包含 line 与规范化后的 title/description（行号/数字会被压成 `#`）。
- 所以 `unique(file, rule)` 是第三个指标（问题族/规则命中面），要做就单独命名、单独展示，不能叫“去重后”。

本地合成复算（`3482 = 2021 excluded + 1461 visible`，其中 18 条完全重复）：

```
report_verdict counts = {'must':1097,'should':364,'excluded':2021}
must+should = 1461 ; must+should+excluded = 3482
findings.aggregate(visible): total=1461 unique=1443 duplicates=18
risk_profile.counts sum = 1461
```

### 3.3 真正的不一致（值得修）

1. **文案错位**：`report.html:487` 的“原始 {{ finding_total }}”其实不是原始，是复核后可见数；真正的原始是 `total_issues`（3482）。
2. **同名不同分母**：API `grouping.total/unique` 基于全部 issues（`api.py:334`），报告页 `finding_total/unique` 基于 must+should；两者都叫“去重/原始”。
3. **risk_profile 二次过滤无说明**：`compute_risk_profile` 在可见集合上又剔除风格类（`scoring.py:1421-1425`），`counts` 合计可能小于 `finding_total`，但没有 `filtered_out` 字段。

### 3.4 统一口径（0002）

展示口径固定为一条链，每段带标签：

```
引擎原始 3482  − 复核未采纳 2021  = 可见 1461  − 指纹完全重复 18  = 去重后 1443
（若还要 unique(file,rule)，单独一行「问题族 N」，不参与上面这条链）
```

补丁内容：
- `templates/report.html`：文案改为“可见 X（引擎原始 Y，复核未采纳 Z）· 按指纹去重后 U（V 条完全重复已合并）”。
- `modules/scan.py`：向模板传 `raw_issue_count=len(all_issues)`。
- `modules/api.py`：`grouping` 增加 `scope:'raw'`、`visible_total`、`excluded_total`、`dedupe_key`。
- `modules/scoring.py`：`risk_profile` 增加 `input_issues`、`filtered_out`。

### 3.5 生产复算（只读）

用 `recheck_counts.py` 对**生产库副本**跑（脚本以 `mode=ro&immutable=1` 打开，不写）：

```
python3 analysis/recheck_counts.py /path/to/xinpect.db.copy api_scan_1798388311289_6
```

输出会直接给出：`raw / excluded / visible / must / should / fingerprint_unique / duplicates / unique(file,rule) / risk_profile.counts 合计 / filtered_out`，并与 3482 / 1461 / 1443 对账。

判别：
- 若 `risk_profile.counts` 合计 = 1461 → 1461 是“可见且非风格”（报告风险分布）；
- 若 `visible=1461` 但 `risk_profile` 合计 < 1461 → 差额就是被风格规则剔除的条数（新字段 `filtered_out` 会写明）；
- 若 `unique(file,rule)` ≠ 1443 → 说明 1443 只能是指纹口径，进一步证明页面文案必须改。

---

## 4. 验证记录

在 `production/9ab52b9` 代码上执行：

```
# 基线（未打补丁）
pytest tests/test_findings_trust.py            → 13 passed
pytest tests/test_scan_chunk_store.py          → 14 passed

# 打两份补丁后（干净应用）
git apply -p1 patches/0001-lease-ttl-and-claim-guard.patch   → ok
git apply -p1 patches/0002-count-scope.patch                 → ok
pytest tests/test_scan_chunk_store.py tests/test_findings_trust.py → 27 passed
pytest tests/test_scan_chunk_yield.py -k "not engine_"        → 5 passed, 2 deselected
（后 2 条要读 /etc/xinpect/scanner-*.env，测试机没有，属环境缺失，未计入）
```

认领守卫行为验证（临时内存库）：

```
live lease (other)   -> None   # 抢不到
expired lease        -> 1      # 接管成功
same owner           -> 1      # 本人重入成功
```

---

## 5. 风险、兼容与回滚

| 补丁 | 兼容性 | 风险 | 回滚 |
|---|---|---|---|
| 0001 租约 TTL 300s | 无 schema 变更；只影响 `scans.lease_expires_at` 取值 | 若心跳线程被 DB 锁卡住 >300s，可能被接管重跑（现有 5s×60 次失败上限=300s，边界一致） | 还原两处常量/条件即可；或 `SCAN_CHUNK_MODE=off` |
| 0001 `claim_scan` 守卫 | 无 schema 变更；重启/过期接管语义不变 | 多主机时钟漂移时可能多等一个 TTL | 去掉 WHERE 的租约条件 |
| 0002 口径字段 | 纯新增字段/文案；旧字段未改 | 无 | 还原模板与返回字典 |

- 两份补丁都**不改表结构、不改 data/、不触发迁移**。
- 生产应用前建议：先在副本库跑 `recheck_counts.py` 与 `prod-evidence.sql`，拿到 3482/1461/1443 的真实分解，再决定是否需要补第三个补丁（例如把 `unique(file,rule)` 作为独立指标展示）。

---

## 6. 待确认（不猜测）

1. “上轮 64m”到底跑在哪个 commit、`SCAN_CHUNK_MODE` 是 on 还是 off、引擎 version 是否相同。
2. 3h 窗口内 `xinpect-website` 重启次数与时间点。
3. `scan_chunks.attempts` 是否出现 >1。
4. `wall_s` 与引擎自报 `elapsed` 的差值分布（本文的 A/B 假设哪个成立）。
5. 该单 `total_lines` / `total_bytes`（用于确认 79 片切法与本地 89 片复现的规模是否同量级）。
