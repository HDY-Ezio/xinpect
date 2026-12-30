# ops 运维说明

## 站点探针

- 官网存活探针使用 `GET /api/v1/scan`：公开、无需鉴权，返回 API 说明 JSON，HTTP 200 即视为存活。
- `__preflight__` 已下线，请求该路径固定返回 404；不要再把它配置成探针，否则监控会一直判红。
- 扫描器自身健康仍用 `GET /health`（8620 / 8622），不要与官网探针混用。

## 一次性补退（2026-12-30 replay 误扣）

- 脚本：`scripts/repair_replay_charges_20261230.py`，针对 user 6 的 transactions 2316–2318（3 × -447）补退 1341。
- 默认只演练；确认输出后加 `--apply` 落库。重复执行安全，退款流水固定 `ref_id=repair:replay-stuck-20261230:2316-2318`。
- 执行后会写 `audit_logs(event='credit_repair_refund')`，记录源流水、补退金额与操作前后余额。
