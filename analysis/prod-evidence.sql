-- ============================================================
-- 445 文件整包 / 分片耗时 / 计数口径：只读取证 SQL（SQLite）
-- 用法：对生产库的【副本】执行，或 sqlite3 -readonly
--   sqlite3 -readonly /path/to/xinpect.db.copy < prod-evidence.sql
-- 变量：把 :sid 替换成 scan_id（sqlite3 CLI 用 .parameter set 或直接文本替换）
-- 目标：api_scan_1798388311289_6（445 文件 / 79 片 / duration 10882s）
-- ============================================================

-- 1) 整单游标 / 租约 / 耗时口径
SELECT scan_id, scan_status, created_at, started_at, duration_seconds,
       chunk_total, chunk_index, chunk_started_at, chunk_budget_seconds,
       last_heartbeat_at, lease_expires_at, lease_owner, scan_epoch,
       issue_count, total_lines, total_bytes, length(results) AS results_bytes,
       scan_error
FROM scans
WHERE scan_id = 'api_scan_1798388311289_6';

-- 2) 每片时序：墙钟 / 重试次数 / 预算（budget_seconds 在 0003 前恒为 0）
--    判读：wall_s 普遍 ~137s 且 attempts=1 → 引擎整体慢；
--          少数 wall_s 巨大 → 该片卡住/被重启打断；attempts>1 → 重复执行。
SELECT chunk_idx,
       status,
       lines,
       attempts,
       owner,
       epoch,
       started_at,
       finished_at,
       ROUND((julianday(finished_at) - julianday(started_at)) * 86400.0, 1) AS wall_s,
       budget_seconds,
       length(input_json)  AS input_bytes,
       length(result_json) AS result_bytes
FROM scan_chunks
WHERE scan_id = 'api_scan_1798388311289_6'
ORDER BY chunk_idx;

-- 3) 片级汇总：总墙钟、最大/最小/平均、attempts 分布
SELECT COUNT(*)                                   AS chunks,
       SUM(ROUND((julianday(finished_at) - julianday(started_at)) * 86400.0, 1)) AS wall_sum_s,
       ROUND(AVG((julianday(finished_at) - julianday(started_at)) * 86400.0), 1) AS wall_avg_s,
       ROUND(MAX((julianday(finished_at) - julianday(started_at)) * 86400.0), 1) AS wall_max_s,
       ROUND(MIN((julianday(finished_at) - julianday(started_at)) * 86400.0), 1) AS wall_min_s,
       SUM(CASE WHEN attempts > 1 THEN 1 ELSE 0 END) AS rechunked_chunks,
       MAX(attempts)                              AS max_attempts
FROM scan_chunks
WHERE scan_id = 'api_scan_1798388311289_6';

-- 4) 原始严重度分布（= API fix_roadmap P1/P2/P3 的分母）
SELECT json_extract(j.value, '$.severity') AS severity, COUNT(*) AS n
FROM scans, json_each(scans.results, '$.issues') j
WHERE scan_id = 'api_scan_1798388311289_6'
GROUP BY severity
ORDER BY n DESC;

-- 5) 复核未采纳条数（与 report_verdict.is_review_excluded 同口径）
SELECT SUM(CASE WHEN json_extract(j.value, '$.ai_source') = 'ai_false_positive'
                 AND COALESCE(CAST(json_extract(j.value, '$.ai_confidence') AS REAL), 0) >= 80
            THEN 1 ELSE 0 END) AS excluded,
       COUNT(*) AS raw_total,
       COUNT(*) - SUM(CASE WHEN json_extract(j.value, '$.ai_source') = 'ai_false_positive'
                            AND COALESCE(CAST(json_extract(j.value, '$.ai_confidence') AS REAL), 0) >= 80
                       THEN 1 ELSE 0 END) AS visible_total
FROM scans, json_each(scans.results, '$.issues') j
WHERE scan_id = 'api_scan_1798388311289_6';

-- 6) unique(file, rule)：分别按「原始 3482」和「可见 1461」算，确认 1443 属于哪个集合
--    预期：raw≈1443；visible≤1436（指纹去重数），若 visible 也出现 1443 说明集合/归一化不一致
SELECT 'raw' AS scope, COUNT(DISTINCT COALESCE(json_extract(j.value, '$.file'), '')
                             || '|' || COALESCE(json_extract(j.value, '$.rule_id'),
                                                json_extract(j.value, '$.check_id'), '')) AS uniq_file_rule
FROM scans, json_each(scans.results, '$.issues') j
WHERE scan_id = 'api_scan_1798388311289_6'
UNION ALL
SELECT 'visible',
       COUNT(DISTINCT COALESCE(json_extract(j.value, '$.file'), '')
                        || '|' || COALESCE(json_extract(j.value, '$.rule_id'),
                                           json_extract(j.value, '$.check_id'), ''))
FROM scans, json_each(scans.results, '$.issues') j
WHERE scan_id = 'api_scan_1798388311289_6'
  AND NOT (json_extract(j.value, '$.ai_source') = 'ai_false_positive'
           AND COALESCE(CAST(json_extract(j.value, '$.ai_confidence') AS REAL), 0) >= 80);

-- 7) 可见集合的严重度分布（应 = risk_profile.counts：
--    critical 0 / high 1259 / medium 201 / low 1 = 1461）
SELECT json_extract(j.value, '$.severity') AS severity, COUNT(*) AS n
FROM scans, json_each(scans.results, '$.issues') j
WHERE scan_id = 'api_scan_1798388311289_6'
  AND NOT (json_extract(j.value, '$.ai_source') = 'ai_false_positive'
           AND COALESCE(CAST(json_extract(j.value, '$.ai_confidence') AS REAL), 0) >= 80)
GROUP BY severity
ORDER BY n DESC;

-- 8) 结果是否被片级清空过（终态保留策略只会清 scan_chunks 的 payload）
SELECT CASE WHEN COUNT(*) = 0 THEN 'no_chunk_rows'
            WHEN SUM(CASE WHEN input_json IS NULL AND result_json IS NULL THEN 1 ELSE 0 END) = COUNT(*)
                 THEN 'payloads_cleared'
            ELSE 'payloads_present' END AS payload_state,
       COUNT(*) AS rows
FROM scan_chunks
WHERE scan_id = 'api_scan_1798388311289_6';
