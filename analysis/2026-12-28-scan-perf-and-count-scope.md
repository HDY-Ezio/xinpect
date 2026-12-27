# 445 文件整包 3h02m 与 risk_profile 计数口径：根因收敛 + 补丁草案

- 分析对象：`production` 分支 `9ab52b9`（= `be2d395` 叠在 `4fb510a` 上；`9ab52b9` 只重签指纹基线，无代码变化）
- 生产实测：`api_scan_1798388311289_6`，445 文件 / 79 片 / `duration 10882s` / `avg 137s` / `max 548s` / `min 2s`
- 结论性质：只读代码 + 生产数据对账 + 本地可复现实测；**未部署、未改 data/、未连生产库**
- 产物：`patches/0001-lease-ttl-and-claim-guard.patch`、`patches/0002-count-scope.patch`、`patches/0003-chunk-telemetry-and-timeout.patch`、`prod-evidence.sql`、`recheck_counts.py`

---

## 0. 结论

### 0.1 性能：本站代码已排除，钱花在“引擎单次请求的墙钟”里

1. **79 片之间没有空等**：片间空隙合计 62s = **78 个间隔 × `_CHUNK_YIELD_SECONDS(0.8s)`**（`modules/api.py:1175, 1446-1448`），与代码逐字吻合。此前“重启后等租约约 26 分钟”的假设被这条数据**排除**。
2. **本站每片的库开销可忽略**：`scan_chunks` 写入 + 游标 + 进度 + 落结果，本地 89 片实测整单 **< 1s**（§2.2）；`progress bridge` 对 API 扫描**不启动**（`modules/scan.py:1127` 只在网页异步扫描里）；`findings.aggregate` **不在分片循环里**（`modules/api.py:334`、`modules/scan.py:1563`，3482 条实测 ~33ms）。
3. **只有 1 次超时**：chunk5 = 401s 读超时 + 46.5s 重算 ≈ 447s，占 10882s 的 4.1%，**不是主因**。
4. **主因量级**：79 片墙钟合计 ≈ 10820s（总 10882 − 空隙 62），引擎自报的三个阶段只有 10 engines 3.584s + Brain15 8.5s + AI 21.9s ≈ **34s/片**（按“每片平均”解读；若是单片样本，结论方向不变，只是缺口数值要按 `elapsed` 重算）；**约 100s/片 落在引擎 HTTP 请求内部、但不在这三个计时器里**。79 × 100 ≈ 7900s ≈ 2h11m，正好对应 3h02m − 64m 的 2h02m 差额。
5. **下一步唯一决定性证据**：每片的 `r['scan_time']`（引擎 `total_elapsed`）。代码已经在 `modules/scanner.py:528` 打印 `扫描完成: ... elapsed=..s`；把这 79 行与该片 `wall` 对齐，即可判定是“引擎整体慢”还是“引擎自报少算了某个阶段”。补丁 0003 让下一次直接产出 `wall/engine/gap` 三元组。

### 0.2 口径：3482 / 1461 / 1436 / 1443 是四个不同集合，都没算错

| 数字 | 精确来源 | 集合 |
|---|---|---|
| **3482** | `results.issues`（= `scans.issue_count`）；API `fix_roadmap` 与 `tier_scores` 也按它合计 | 引擎**原始** |
| **2021** | 3482 − 1461 | `report_verdict` 判为 `excluded`（`ai_false_positive` 且 `confidence≥80`） |
| **1461** | API `risk_profile.counts` 合计＝报告页 `must_count + should_count` | **复核后可见** |
| **1436** | 报告页 `finding_unique` | 1461 条按**稳定指纹**去重（25 条完全重复） |
| **1443** | `unique(file, rule)` | **只能在 3482 上算**；与 1461 只是数值接近，没有包含关系 |

- 数量闭合：`high 1774 − 515 = 1259`、`medium 1707 − 1506 = 201`、`low 1 − 0 = 1`，`515 + 1506 = 2021`。即 2021 条复核未采纳里，515 条 high、1506 条 medium。
- 为什么 1443 不可能是在 1461 上算的：指纹 = `file + line + rule + 规范化 title/description`，比 `(file, rule)` 更细，**指纹去重数 ≥ (file, rule) 去重数**；页面指纹去重是 1436，所以在 1461 上不可能出现 1443。→ 1443 的集合必然更大（3482）。
- 真正要修的是**标签与作用域**（API 同名指标两个 scope、报告页把 1461 写成“原始”），不是算法。补丁 0002。

---

## 1. 生产实测对账

| 指标 | 实测 | 代码/算术对账 |
|---|---|---|
| 片数 | 79 | 由 `_plan_scan_chunks(target=2000行, max=30文件)` 决定（`api.py:1009-1060`） |
| 总耗时 | 10882s | `duration_seconds` 是出队到收尾，不含排队（`api.py:1597`） |
| 片墙钟 | avg 137s / max 548s / min 2s | 79 × 137 ≈ 10823s |
| 片间空隙 | 62s（合计） | 78 × 0.8s = 62.4s ← `_CHUNK_YIELD_SECONDS`，**精确吻合** |
| `scans.chunk_budget_seconds` | 1535s | `compute_chunk_budget` = 4×per_attempt+7，`api.py:1408` |
| `scan_chunks.budget_seconds` | 全 0 | **代码只建列不写值**（见 §4 缺陷 1） |
| 超时 | 1 次（chunk5 401s）+ 46.5s 重算 | `SCANNER_MAX_RETRIES=3`，仅 1 次触发；占 4.1% |
| 引擎阶段 | 10 engines 3.584s + Brain15 8.5s + AI 21.9s ≈ 34s | 与墙钟 137s 差 ~100s/片 |
| `fix_roadmap` | P1 239 文件/1774 条、P2 329/1707、P3 1 | 1774+1707+1 = **3482**（原始）；239/329 是文件数 |
| `tier_scores` | security 250 / spec 3124 / quality 108 | 250+3124+108 = **3482**（按维度，原始） |
| `total_lines`（反推） | 19891 / 148.63 = **133.83 kloc ≈ 133,830 行** | 与 445 文件、79 片（≈2000 行/片）自洽 |

> `weighted 19891` 也精确闭合：`1259×15 + 201×5 + 1×1 = 19891`，说明 `risk_profile` 用的就是 `high=15/medium=5/low=1` 这套权重（`scoring.py:1390-1392`）。`per_kloc 148.63`、`risk_grade E`、`risk_index≈100`。

---

## 2. 逐项排除“每片新增的重活”

### 2.1 分片循环里真实发生的 6 件事（`modules/api.py:1369-1453`）

| 步骤 | 代码 | 写库 | 单次量级 |
|---|---|---|---|
| 读片输入 | `json.loads(row['input_json'])`（1404） | 否 | 数十 KB |
| 算片预算 | `compute_chunk_budget(files)`（1408） | 否 | 纯计算 |
| 认领片 | `claim_chunk`（1409）→ 1 UPDATE + SELECT + commit | 是 | ~2ms |
| 写游标 | `_set_chunk_cursor`（1414）→ 1 UPDATE + commit | 是 | ~0.4ms |
| 写进度 | `_update_scan_progress`（1428）→ 1 UPDATE + commit | 是 | ~0.4ms |
| 落片结果 | `finish_chunk`（1440）→ 1 UPDATE(json.dumps) + commit | 是 | ~4ms |
| 让路 | `sleep(0.8)` + `gc.collect()`（1446-1448） | 否 | 0.8s |

### 2.2 本地实测（445 文件 / 15.5 万行 → 89 片，WAL + synchronous=FULL）

```
chunks=89
store_plan dt=0.099s (input_json 3.6MB)
claim=0.193s  cursor=0.031s  progress=0.031s  finish=0.361s   ← 89 片合计
completed_payloads load=0.024s  merge=0.001s  clear_payloads=0.223s
整单片级 DB 总开销 ≈ 0.96s
```

生产盘 fsync 再慢 20 倍也只有几十秒，**无法解释 2 小时**。

### 2.3 四个嫌疑 + DB 写锁的结论

| 嫌疑 | 在分片路径？ | 证据 | 结论 |
|---|---|---|---|
| `scan_chunks` 写入 | 是 | 整单 <1s（§2.2） | 不是根因 |
| `findings/aggregate` | **否** | `api.py:334`（交付响应）、`scan.py:1563`（报告页）；3482 条 ~33ms | 排除 |
| `progress bridge` | **否（本单）** | 仅网页 `_async_scan_task` 启动（`scan.py:1127`）；轮询 0.4s、Sig 不变不写（`scan_progress_bridge.py:22,33-62`） | 与本单无关 |
| `compute_chunk_budget` | 否 | 只用于租约 TTL（`api.py:1408`）与心跳停止判据（`api.py:866`）；HTTP 超时用 `compute_dynamic_timeout`（`scanner.py:503-506`） | 不改变单次引擎耗时 |
| DB 写锁 | 潜在 | `get_db()` 未显式 `busy_timeout`（`db.py:8-16`），Python 默认 5s；每片 4 次写；进度/游标失败只告警（`api.py:1087,1109`） | 上限约 +10s/片（2 次可吞异常 × 5s），且片间空隙只有 62s，**未发生** |

### 2.4 两个旧假设的处置

| 假设 | 判据 | 结论 |
|---|---|---|
| A. 重启后等租约（TTL≈1535s，最多空等 26 分钟） | 片间空隙合计只有 62s = 78×0.8s | **排除**（若有重启空等，空隙会以分钟计） |
| B. 双执行者抢单（`claim_scan` 只判 `pending`，`scan_chunks.py:151`） | 需 `scan_chunks.attempts`；且抢单会 bump epoch，当前执行者会 `_ScanFenced`（`api.py:1399-1402`） | 数据未给 `attempts`；**仍是一个真实缺陷**，保留补丁 0001（硬化），但不作为本次 3h 的主因 |

---

## 3. 根因定位：引擎单请求墙钟

### 3.1 算术

```
总墙钟 10882s
− 片间让路 62s                 （78 × 0.8s，代码常量）
− chunk5 异常 447s             （401s 读超时 + 46.5s 重算，仅 1 次）
= 10373s / 78 片 ≈ 133s/片     正常片墙钟
引擎自报阶段 ≈ 34s/片          （10 engines 3.584 + Brain15 8.5 + AI 21.9）
→ 差 ≈ 99s/片，79 片 ≈ 7800s ≈ 2h10m
```

上一轮 64m = 3840s，差 7042s；按 79 片摊是 **89s/片**。也就是说：**回归几乎全部来自“每片墙钟比引擎自报多出来的那一段”**，而不是某几个异常片（min 2s、只有 1 次超时也说明不是全局卡死）。

### 3.2 这一段可能在哪

排除了本站 DB/进度/合并之后，只剩三类，且都在 HTTP 请求内部：

1. **引擎每请求固定开销**（规则包/进程池/模型加载）。历史实测 2026-11-14 是 ~27s/片；若现在涨到 ~100s，量级正好。阶段计时器不会包含它。
2. **AI 阶段的排队/重试/外部模型时延**。`AI 21.9s` 只统计了引擎自认为的 AI 计算，不含等待；load 0.12（机器闲）与该解释一致。
3. **引擎自报 `total_elapsed` 与阶段计时器口径不同**（阶段只覆盖部分引擎），需要 `r['scan_time']` 才能分辨。

### 3.3 唯一决定性证据（请生产侧给）

`modules/scanner.py:528` 每片都会打印：

```
扫描完成: issues=<n>, elapsed=<r['scan_time']>, version=<engine version>
```

需要这 79 行。判读：

- `elapsed ≈ 137s` → 引擎自己就慢，转引擎仓库/引擎日志（初始化、AI 供应商重试）；
- `elapsed ≈ 34s` → 差额在本站 HTTP 传输/序列化/`_flatten_brain_results`，补丁 0003 的 `wall/engine/gap` 会把范围缩到单片。

如果确认是引擎侧（`elapsed≈137s`），按这份清单继续要：

1. 每请求固定开销：规则包/模型/进程池是否按请求重新加载（历史 2026-11-14 实测约 27s/片，可作为基线对比）。
2. AI 供应商时延与重试：`AI 21.9s` 只覆盖引擎自认为的计算，不含排队/退避；chunk5 的 401s→46.5s 说明存在“同一份输入、第一次巨慢、重试很快”的瞬时停顿，这类停顿若摊到多数片就是 ~100s/片。
3. 引擎并发与资源：`SCAN_MAX_CONCURRENT`、`CPUQuota`、`/health` 的 `brain_ids`/`version` 两轮对比。

如果确认是本站侧（`elapsed≈34s`），按 0003 的 `gap` 逐片看：

- `gap` 集中在少数片 → HTTP 读超时/重试/大响应（用 `result_bytes`、`results_bytes` 对照）。
- `gap` 普遍存在 → `_flatten_brain_results`/`resp.json()`/`finish_chunk` 的 json 序列化，或 GIL 被同进程的交付/报告请求抢占（单进程 `app.run(threaded=True)`）。

同时要：两轮的引擎 `/health`（`version`、`brain_ids`）、`SCAN_MAX_CONCURRENT`、`CPUQuota`、两轮 `git rev-parse HEAD`。若引擎 brain 数从 7 涨到 10/15，单请求工作量本身就会变。

---

## 4. 缺陷与最小修复

### 4.1 本次数据暴露的三个真实缺陷

1. **`scan_chunks.budget_seconds` 是死列**：DDL 有（`scan_chunks.py:45`）、`chunk_rows` 读（`:122`），但 `store_plan`/`claim_chunk` 从不写。生产 79 片全 0，排障时看不出每片被允许多久。→ 0003 在 `claim_chunk` 落库。
2. **连接超时吃满读预算**：`timeout=dynamic_timeout` 是单一标量（`scanner.py:506`），引擎进程没起来时也会等 300~900s。→ 0003 改成 `(10, dynamic_timeout)`。
3. **诊断信息缺失**：只有引擎自报 `elapsed`，没有“本站墙钟 − 引擎耗时”的差。→ 0003 每片打印 `wall/engine/gap`，`gap≥30s` 升 WARN。

### 4.2 补丁

| 补丁 | 文件 | 作用 | 是否本次根因 |
|---|---|---|---|
| **0003** `chunk-telemetry-and-timeout` | `api.py`、`scan_chunks.py`、`scanner.py` | 每片 `wall/engine/gap` 日志；`budget_seconds` 落库；连接超时 10s | **是**（定位 + 止损） |
| **0001** `lease-ttl-and-claim-guard` | `api.py`、`scan_chunks.py` | 租约 TTL 1535s→300s（重启恢复从 ≤26min 降到 ≤5min）；`claim_scan` 禁止无条件抢单 | 否（硬化，防止未来出现“空等/双跑”） |
| **0002** `count-scope` | `report.html`、`scan.py`、`api.py`、`scoring.py` | 口径标签统一；API 带 `scope/visible_total/excluded_total/dedupe_key`；risk_profile 带 `input_issues/filtered_out` | 口径问题 |

### 4.3 分片大小的 A/B（建议先测，不直接改）

设每片固定开销 F≈100s、线性工作 k≈34s/2000 行：

```
现在 L=2000, 79 片: 79 × (100 + 34) ≈ 10,586s
L=4000, 约 40 片:    40 × (100 + 68) ≈ 6,720s   （省 ~1h）
L=5000, 约 32 片:    32 × (100 + 85) ≈ 5,920s   （省 ~1h20m）
```

约束：单文件窗口必须 <5000 行（引擎截断线）、每片 ≤30 文件、HTTP 读超时仍按 `compute_dynamic_timeout`。**如果 `r['scan_time']` 证明差额是“每片固定开销”**，把 `_CHUNK_TARGET_LINES` 从 2000 提到 4000 是本站能做的最大杠杆；若是按问题数线性增长（AI 逐条分析），提大无效。先看 §3.3 的数据再动，避免为了省固定开销把单片推到读超时。

> 现有守卫 `tests/test_scan_chunk_yield.py::test_chunk_size_not_too_small` 只要求 ≥1500 行，4000 不会触发红灯；但 2026-11-14 的“2000 最优”结论是在 27s 固定开销下测的，前提已经变了。

---

## 5. 计数口径：3482 / 2021 / 1461 / 1436 / 1443

### 5.1 生产代码链路

```
results.issues                          3482   ← 原始（分片合并已按 file+line+rule 去重一次，api.py:1152-1158）
 ├─ API: fix_roadmap / tier_scores / severity_counts   → 都按 3482
 ├─ _format_visible_issues(vip)         3482   ← VIP 全量（scan.py:308-316）
 └─ report_verdict.build                分三层（report_verdict.py:211-215）
     ├─ must + should   = 1461          ← 可见；AI 复核未采纳已被剔除
     └─ excluded         = 2021         ← ai_false_positive 且 conf≥80（:128-135）
         └─ findings.dedupe(指纹)        ← 1436（25 条完全重复）
     └─ compute_risk_profile(可见)       ← counts 合计 1461（再剔除风格类，本次为 0）
```

### 5.2 严重度对账（用生产数字闭合）

| 视图 | critical | high | medium | low | 合计 | 来源 |
|---|---|---|---|---|---|---|
| 原始 | 0 | 1774 | 1707 | 1 | **3482** | API `fix_roadmap` P1/P2/P3 与 `_count_severity` |
| 复核未采纳 | 0 | 515 | 1506 | 0 | **2021** | 3482 − 1461 |
| 可见 / risk_profile | 0 | **1259** | **201** | **1** | **1461** | `risk_profile.counts` |
| 指纹去重 | — | — | — | — | **1436** | 报告页 `finding_unique` |
| unique(file,rule) | — | — | — | — | **1443** | 外部 SQL，**必须在 3482 上算** |

- `1774−515=1259`、`1707−1506=201`、`1−0=1`：三列完全闭合。
- `weighted = 1259×15 + 201×5 + 1×1 = 19891`，与生产 `weighted 19891` 一致 → 确认 1461 就是 risk_profile 的输入集合。
- `tier_scores security 250 / spec 3124 / quality 108 = 3482`：这是**按维度**的原始分区，与 severity 是两套正交切法，不能与 1461 相加或相减。

### 5.3 为什么 1443 和 1461 看起来像一对，其实不是

- 指纹 = `file + line + rule + 规范化 title + 规范化 description`（`findings.py:54-76`），**比 `(file, rule)` 更细**，所以任意集合上：`指纹去重数 ≥ (file, rule) 去重数`。
- 页面对 1461 做指纹去重得 **1436**；若 1443 是同一集合的 `(file, rule)` 去重，就会出现 `1436 < 1443`，与上面的不等式矛盾。
- 因此 1443 只能来自更大的集合（3482）。它和 1461 接近纯属巧合，**不能拿来互相校验**。

### 5.4 真正的不一致与 0002 的修法

1. **报告页文案错位**：`templates/report.html:487` 把 1461 写成“原始”，而页面别处的“原始”是 3482（`total_issues`）。
2. **API 同名指标两个 scope**：`grouping.total/unique` 基于 3482（`api.py:334`），报告页 `finding_total/unique` 基于 1461；都叫“去重后/原始”。
3. **risk_profile 二次过滤无说明**：`scoring.py:1421-1425` 在可见集合上又剔除风格类；本次恰好为 0，但其他项目会出现 `counts 合计 ≠ finding_total`。

0002 的做法：展示链固定为

```
引擎原始 3482 − 复核未采纳 2021 = 可见 1461 − 指纹完全重复 25 = 去重后 1436
```

API `grouping` 增加 `scope:'raw' / visible_total / excluded_total / dedupe_key`；`risk_profile` 增加 `input_issues / filtered_out`；报告页文案改成“可见 X（引擎原始 Y，复核未采纳 Z）· 指纹去重后 U”。`unique(file,rule)` 若要做，单独叫“问题族”，不进入这条链。

### 5.5 一个被“未渲染”掩盖的事实

- 仓库里的 `templates/report.html` **根本没有渲染 `risk_profile` / `incremental`**（全仓 grep 无 `risk_profile` 模板引用）。所以“risk_profile/incremental 未渲染”不是部署漂移，而是**这批只做了后端字段，没做前端展示**。
- 同理，报告页的 `severity_counts` 传了但模板没用到；页面上的“风险分布”实际是 `must_count / should_count / excluded_count` 三块。
- 若希望 1461/148.63/风险等级 E 在页面可见，需要单独补一段模板（本次未做，避免扩大改动面）。

---

## 6. 生产复算（只读）

```
python3 analysis/recheck_counts.py /path/to/xinpect.db.copy api_scan_1798388311289_6
```

脚本以 `mode=ro&immutable=1` 打开副本，输出：`raw / excluded / visible / must / should / fingerprint_unique / duplicates / unique(file,rule)@raw / unique(file,rule)@visible / risk_profile.counts / weighted / per_kloc / filtered_out`，并直接对账 3482/1461/1436/1443。

判读：`unique(file,rule)@raw` 应 ≈1443，`@visible` 应 ≤1436；若 `@visible` 也出现 1443，说明 SQL 的集合或 file 归一化与代码不一致，需要先对齐再谈口径。

---

## 7. 验证记录（production/9ab52b9 代码）

```
# 基线
pytest tests/test_findings_trust.py                 → 13 passed
pytest tests/test_scan_chunk_store.py               → 14 passed

# 三份补丁顺序应用（干净）
git apply -p1 patches/0001-lease-ttl-and-claim-guard.patch      → ok
git apply -p1 patches/0002-count-scope.patch                    → ok
git apply -p1 patches/0003-chunk-telemetry-and-timeout.patch    → ok
pytest tests/test_scan_chunk_store.py tests/test_findings_trust.py → 27 passed
pytest tests/test_scan_chunk_yield.py -k "not engine_"           → 5 passed, 2 deselected
（后 2 条读 /etc/xinpect/scanner-*.env，测试机无此文件，属环境缺失）

# 行为验证
claim_scan: live-lease(other)→None ; expired→1 ; same-owner→1
claim_chunk(budget_seconds=1535) → scan_chunks.budget_seconds=1535, attempts=1
py_compile api.py scan_chunks.py scanner.py scan.py scoring.py → ok

# 复算脚本冒烟（合成库：3482 原始 / 2021 未采纳 / 1461 可见）
python3 analysis/recheck_counts.py /tmp/smoke_counts.db api_scan_1798388311289_6
  → raw 3482 / excluded 2021 / visible 1461 = must+should / 指纹 unique 1443（合成数据）
  → 脚本能正确识别并打印 DIFF（合成数据的 unique(file,rule) 非生产值）
```

本地基准与复算脚本：`/tmp/bench_chunk.py`、`/tmp/proof_counts.py`（结论已写入 §2.2、§5.2；脚本不随仓库交付，避免把临时基准混进产品目录）。

---

## 8. 风险、兼容与回滚

| 补丁 | schema | 风险 | 回滚 |
|---|---|---|---|
| 0001 | 无 | 心跳被 DB 锁卡住 >300s 时可能被接管重跑（现有限制是 5s×60=300s，边界一致） | 还原常量/WHERE；或 `SCAN_CHUNK_MODE=off` |
| 0002 | 无（纯新增字段/文案） | 无 | 还原模板与返回字典 |
| 0003 | 无（`budget_seconds` 列本就存在，只是开始写值） | 日志量 +1 行/片；连接超时 10s 可能让“引擎刚启动”的首片更早失败重试（有 3 次重试兜底） | 还原三处 |

- 三份补丁都**不改表结构、不改 data/、不触发迁移**。
- `SCAN_CHUNK_MODE=off` 仍是整体回退开关（回到 `_execute_scan_in_chunks`，`api.py:1178-1228`），但它没有片级续跑，不建议在长任务上长期使用。

---

## 9. 待确认（拿到就能收口）

1. 79 行 `扫描完成: ... elapsed=..s`（`scanner.py:528`）——决定“引擎慢”还是“本站少算”。
2. 两轮引擎 `/health` 的 `version`、`brain_ids`、`SCAN_MAX_CONCURRENT`、`CPUQuota`。
3. `scan_chunks.attempts` 是否出现 >1（验证假设 B；空隙 62s 已排除 A）。
4. `unique(file,rule)=1443` 的 SQL 原文与集合（预期在 3482 上）。
5. 上一轮 64m 的 scan_id / commit / `SCAN_CHUNK_MODE` / 引擎 version。
