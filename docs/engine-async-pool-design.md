# 扫描引擎异步化与并发池：设计与接口（第一阶段只出文档）

> 状态：设计稿（2026-12-30，第一阶段扫描提速批次）。
> 本文只定义**本站侧**的接口与改造方案；`xinpect-scanner` 仓库不改，
> 引擎仍然是「一次 HTTP 调用、内部按核数开 worker」的同步服务。
> 落地顺序：先上本文第 1 节的「同内容缓存 + 文件级缓存」（已实现），
> 再按第 3、4 节做并发池与异步任务化。

## 0. 现状与约束（事实，不是设想）

| 事实 | 位置 |
| --- | --- |
| Flask 单进程 + SQLite(WAL)，无 Redis / 消息中间件 | `app.py`、`modules/db.py` |
| 扫描入口 `/api/v1/scan`，>100KB 转后台线程 | `modules/api.py::api_scan` / `_start_async_scan` |
| 大包按 2000 行 / 30 文件切片，逐片**串行**调用引擎 | `modules/api.py::_plan_scan_chunks` / `_execute_persisted_chunks` |
| 每片一次同步 HTTP，超时 300~900s，失败重试 3 次 | `modules/scanner.py::call_scanner` |
| 片级持久化 + 租约 + epoch fencing，进程重启可续跑 | `modules/scan_chunks.py` |
| 心跳/判死：180s 没心跳判死，按片预算续租 | `modules/api.py::_start_progress_ticker`、`_reap_stale_scans` |
| 全局并行槽位 = `SCAN_CONCURRENT_SLOTS`（默认 1） | `modules/api.py::_slot_limit` |
| 引擎对外并发 = `SCAN_MAX_CONCURRENT`（默认 1，2 核机器） | 引擎侧 env（发布门禁 `tests/test_scan_chunk_yield.py` 会校验） |

结论：当前吞吐上限不是「网站并发不够」，而是

1. **每片固定开销**：引擎每片重新初始化全部规则（实测约 27s/片）；
2. **串行**：一片跑完才发下一片，退出前还要让路 0.8s；
3. **墙钟与引擎自报耗时的 gap**（`chunk ... wall= engine= gap=` 日志）说明
   HTTP 排队、引擎初始化、AI 排队都算在客户等待里；
4. 重复提交靠「已完成的同内容扫描」兜底（第一阶段已改为真缓存）。

## 1. 第一阶段（已实现，作为后续基础）

- 整包同内容缓存：同用户 + 同内容指纹 + 同 `cache_version` 的已完成扫描，
  直接回结果，`cached=true`，不 sleep、不扣费；`force_rescan=true` 跳过。
- 文件级缓存：`scan_file_cache(user_id, file_hash, cache_version)` 存单文件
  issues；分片时命中文件不送引擎，只送未命中文件，合并后照常计分。
- 版本口径：`v1|<规则版本>|<引擎版本>|<阈值指纹>`（`modules/scan_cache.py`）。
- 开关：`SCAN_FILE_CACHE=off` 整体关闭文件级缓存（回滚不需要改代码）。

这两层把「重复扫描」和「只改几个文件」的耗时降到接近 0，但它们**不解决
首次大包扫描的串行问题**——那是本文第 3、4 节的范围。

## 2. 目标与非目标

目标（按优先级）：

1. 首次大包的墙钟时间可预期，不被「片间串行 + 每片冷启动」放大；
2. 引擎仍是唯一检测事实来源，不产生假结果；
3. 不重复扣费、不重复交付、进程重启可续跑（沿用 fencing）；
4. 所有开关可回滚，回滚路径是环境变量，不改代码。

非目标：

- 不引入 Redis/Celery/消息中间件（与单进程 + SQLite 架构冲突）；
- 不改扫描器仓的检测逻辑与并发实现；
- 不在本阶段解决「引擎 AI 排队」这类引擎内部耗时。

## 3. 方案 A：站内并发池（推荐先做，改动最小）

### 3.1 核心思路

把 `_execute_persisted_chunks` 的「逐片同步调用」换成「片级任务提交到
进程内线程池，按全局额度控制并发」，片级语义（认领 / 结果落库 / fencing）
完全复用 `modules/scan_chunks.py`：

```
scan → store_plan(chunks) → ThreadPool( workers=P )
                          ├─ worker: claim_chunk → call_scanner → finish_chunk
                          ├─ worker: claim_chunk → 全片缓存命中 → finish_chunk（不调引擎）
                          └─ ... 全部片完成 → _merge_issue_payloads
```

关键约束：

- **全局并发额度** = `min(SCAN_POOL_WORKERS, SCAN_CONCURRENT_SLOTS × 单片并行)`
  且必须 ≤ 引擎 `SCAN_MAX_CONCURRENT`，否则就是「虚假并行」：网站放行，
  引擎在信号量门口干等到 HTTP 超时（2026-10-23 事故）。
- **同一 scan 内的片并行**只在该 scan 独占额度时开启；
  多账号同时扫描时退回「账号内串行、账号间各 1 片」，避免互相抢 CPU。
- 片间让路（`_CHUNK_YIELD_SECONDS`）保留：并发数 >1 时按 worker 数均摊，
  不允许把 2 核打满导致官网/MySQL 抢不到 CPU（2026-11-14 事故）。

### 3.2 接口（本站 Python）

```python
# modules/scan_pool.py（新增，纯标准库 + scan_chunks）
class ChunkPool:
    def __init__(self, workers: int, quota: int): ...
    def submit(self, scan_id: str, chunk_idx: int, fn, *args, **kwargs) -> Future: ...
    def drain(self, scan_id: str, timeout: float | None = None) -> list[dict]: ...
    def shutdown(self, wait: bool = True) -> None: ...

def run_scan_chunks(scan_id, owner, epoch, language, thresholds, user_id,
                    total_lines, file_count, cache_version=None,
                    pool: ChunkPool | None = None) -> tuple[list, dict]:
    """与 _execute_persisted_chunks 同签名同返回；pool=None 时保持串行（回滚）。"""
```

约定：

- `fn` 必须是幂等的片执行函数（当前是「认领 → 调引擎/读缓存 → finish_chunk」）；
- worker 内部不 commit 全局事务，所有写入走 `scan_chunks.finish_chunk`
  （自带 `owner + epoch` 条件，晚到结果 rowcount=0 自动丢弃）；
- 任一 worker 抛 `_ScanFenced` → 停止提交新片，等待在跑的片收尾，向上抛；
- 任一片失败超 `MAX_CHUNK_ATTEMPTS` → 按现有失败语义退款一次。

开关：

| 环境变量 | 默认 | 含义 |
| --- | --- | --- |
| `SCAN_POOL_MODE` | `off` | `on` 才启用并发池；`off` = 现有串行 |
| `SCAN_POOL_WORKERS` | `1` | 进程内片级 worker 数，硬上限 4 |
| `SCAN_POOL_SCAN_PARALLEL` | `1` | 单个 scan 内同时跑的片数，硬上限 2 |

上线顺序：`SCAN_POOL_WORKERS=2` + `SCAN_POOL_SCAN_PARALLEL=1`（账号间并行）
→ 观察 1 周 → 再评估 `SCAN_POOL_SCAN_PARALLEL=2`。

## 4. 方案 B：引擎异步任务化（只定接口，引擎仓另开需求）

引擎现在是同步 `/scan`。要真正消除「HTTP 连接被长任务占住」，需要引擎侧
提供 submit/poll 两段式接口。本站侧先按下面的契约写适配层，引擎实现前
`SCAN_ASYNC_ENGINE=off`，适配层直接走现有同步 `/scan`。

### 4.1 HTTP 契约（引擎侧待实现）

```text
POST /scan/submit
Header: X-API-Key
Body:   {code_files, brains, scan_mode, is_vip, thresholds, client_job_id}
200:    {"status":"accepted","engine_job_id":"ej_...","queue_position":0}
409:    {"status":"duplicate","engine_job_id":"ej_..."}   # client_job_id 幂等

GET /scan/jobs/<engine_job_id>
200:    {"status":"running","progress":{"files_done":12,"files_total":30},
         "events":[{"file":"a.py","engine":"E2","state":"done"}]}
200:    {"status":"completed","result":{...与现有 /scan 响应同构...}}
200:    {"status":"failed","error":"..."}
404:    {"status":"unknown"}
```

判据：

- `client_job_id` 由本站生成并持久化（= `scan_id:chunk_idx`），重复 submit
  返回同一个 `engine_job_id`，引擎侧不得重复执行；
- `result` 与现有 `/scan` 响应字段完全一致（本站合并/计分逻辑零改动）；
- 引擎重启后 `engine_job_id` 失效返回 `404 unknown`，本站按片失败处理
  （`fail_chunk` + 重试，最多 `MAX_CHUNK_ATTEMPTS`）。

### 4.2 本站适配接口

```python
# modules/scanner.py 扩展（不改变 call_scanner 的对外语义）
def submit_scan(files_dict, brain_ids, options, client_job_id) -> str: ...
def poll_scan(engine_job_id, timeout=None) -> dict: ...
def call_scanner(files_dict, brain_ids, options=None) -> dict:
    """同步入口保持不变：SCAN_ASYNC_ENGINE=off 时行为完全不变。"""
```

兼容策略：`call_scanner` 内部按开关分流（同步 vs submit+poll），返回结构与
今天完全一致，`_cached_chunk_call`、`_merge_issue_payloads` 无需修改。

## 5. 观测与验收

必须有数（否则「感觉快了」不算）：

- 每片日志已有 `chunk k/N wall= engine= gap= files= cached= scanned= lines=`，
  并发池上线后追加 `worker=` 与 `queue_wait=`；
- 整单：`duration_seconds`、`cache_hit`（整包）、`file_cache.hit_files`；
- 排队：`queue_position` / `estimated_wait_seconds`（已有）。

验收判据（发布门禁）：

1. 同一批代码：并发池 on/off 两种模式的 issues 集合（file,line,rule）完全一致，
   `score` / `grade` 一致；
2. 不重复扣费：一次提交只有一条 `scan_pre` 流水，失败只退一次；
3. 取消/判死后晚到的片结果不覆盖终态（fencing 已有用例）；
4. 2 核机器上并发池 on 时，官网 `/health/live` P95 不劣化；引擎
   `CPUQuota` 仍有 ≥0.5 核余量；
5. 回滚：`SCAN_POOL_MODE=off` + 重启即回到串行，无需改数据。

## 6. 风险清单

| 风险 | 处置 |
| --- | --- |
| 并发打满 CPU 拖死官网 | 硬上限 + 片间让路 + 发布门禁校验核数配额 |
| 引擎并发上限小于本站并发 | `_slot_limit()` 与引擎 `SCAN_MAX_CONCURRENT` 同源校验 |
| 片级结果乱序合并 | 合并按 (file,line,rule) 去重，顺序无关；骨架只取「真调过引擎」的片 |
| 引擎重启导致 job 丢失 | 按片失败重试 ≤3 次后整单失败退款，不产生半份结果 |
| 缓存与并发池叠加导致越权 | 缓存键含 `user_id`；并发池不共享跨账号结果 |
