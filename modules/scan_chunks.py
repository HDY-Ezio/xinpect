# -*- coding: utf-8 -*-
"""片级扫描存储（scan_chunks）：按片持久化、租约 + epoch fencing。

设计要点（2026-12-26，方案 B）：
  · 一次大扫描在开跑前把切片计划整体落库（每片含输入代码、行窗偏移、行数），
    进程重启后不需要原始提交报文即可从第一个未完成片续跑。
  · 每片执行前原子认领：status='running'、owner=执行者、lease_expires_at=租约到期、
    epoch=epoch+1。认领会把旧的 running 片（租约已过期）一并接管。
  · 所有结果写入都带 `owner + epoch` 条件（fencing）：被回收/被新执行者接管的旧
    执行者即使晚到，UPDATE 也会命中 0 行，绝不覆盖新结果。
  · status 取值：pending | running | completed | failed | abandoned。
    abandoned = 被取消/被判死时主动作废，旧执行者的迟到写入同样被 epoch 挡掉。

本模块只依赖标准库，不 import flask / modules.api，方便单测直接用临时库。
"""
from __future__ import annotations

import json
import os
import socket
from datetime import datetime, timedelta

STATUS_PENDING = 'pending'
STATUS_RUNNING = 'running'
STATUS_COMPLETED = 'completed'
STATUS_FAILED = 'failed'
STATUS_ABANDONED = 'abandoned'

UNFINISHED_STATUSES = (STATUS_PENDING, STATUS_RUNNING, STATUS_ABANDONED)
TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_FAILED, STATUS_ABANDONED)

# 单片最多被认领几次：进程反复崩溃/引擎反复打挂时，超过次数就判失败退款，
# 避免「无限续跑」把同一个必崩的片重放下去。
MAX_CHUNK_ATTEMPTS = 3
# 租约宽限：租约 = 该片引擎预算 + 宽限，给结果落库/GC/让路留时间。
LEASE_GRACE_SECONDS = 90

DDL = '''
CREATE TABLE IF NOT EXISTS scan_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id TEXT NOT NULL,
    chunk_idx INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    lines INTEGER DEFAULT 0,
    budget_seconds INTEGER DEFAULT 0,
    input_json TEXT,
    offsets_json TEXT,
    result_json TEXT,
    owner TEXT,
    lease_expires_at TEXT,
    epoch INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    UNIQUE(scan_id, chunk_idx)
);
CREATE INDEX IF NOT EXISTS idx_scan_chunks_scan ON scan_chunks(scan_id, chunk_idx);
CREATE INDEX IF NOT EXISTS idx_scan_chunks_status ON scan_chunks(status, lease_expires_at);
'''


def now_str(offset_seconds=0):
    """本地时间字符串（与库里 created_at 同口径，便于字符串比较）。"""
    return (datetime.now() + timedelta(seconds=offset_seconds)).strftime(
        '%Y-%m-%d %H:%M:%S')


def _boot_id():
    try:
        with open('/proc/sys/kernel/random/boot_id', encoding='utf-8') as f:
            return f.read().strip()[:36]
    except Exception:
        return ''


def owner_token():
    """执行者标识：主机 + pid + 本次开机 id。

    重启后 pid 复用也无妨——boot_id 变了就是不同执行者；判活不依赖它，
    它只用于「这个租约是不是我续的」这类审计与 fencing 条件。
    """
    try:
        host = socket.gethostname()[:40]
    except Exception:
        host = 'unknown'
    return '%s:%d:%s' % (host, os.getpid(), _boot_id())


def ensure_tables(conn):
    conn.executescript(DDL)
    conn.commit()


def store_plan(conn, scan_id, chunks):
    """把切片计划幂等落库，返回片数。

    已存在计划的扫描（重启续跑、重复调用）只补 chunk_total，不重建片，
    避免把已完成片重置成 pending 造成重跑。
    """
    rows = conn.execute(
        "SELECT COUNT(*) FROM scan_chunks WHERE scan_id=?", (scan_id,)).fetchone()
    existing = int(rows[0]) if rows else 0
    if existing == 0:
        for idx, ch in enumerate(chunks):
            conn.execute(
                "INSERT OR IGNORE INTO scan_chunks "
                "(scan_id, chunk_idx, status, lines, input_json, offsets_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (scan_id, idx, STATUS_PENDING, int(ch.get('lines') or 0),
                 json.dumps(ch.get('files') or {}, ensure_ascii=False),
                 json.dumps(ch.get('offsets') or {}, ensure_ascii=False)))
    conn.execute(
        "UPDATE scans SET chunk_total=? WHERE scan_id=?",
        (len(chunks) if existing == 0 else existing, scan_id))
    conn.commit()
    return len(chunks) if existing == 0 else existing


def chunk_rows(conn, scan_id):
    return conn.execute(
        "SELECT chunk_idx, status, lines, budget_seconds, input_json, "
        "offsets_json, result_json, owner, lease_expires_at, epoch, attempts "
        "FROM scan_chunks WHERE scan_id=? ORDER BY chunk_idx", (scan_id,)).fetchall()


def unfinished_count(conn, scan_id):
    rows = conn.execute(
        "SELECT COUNT(*) FROM scan_chunks WHERE scan_id=? AND status IN "
        "('%s','%s','%s')" % UNFINISHED_STATUSES, (scan_id,)).fetchone()
    return int(rows[0]) if rows else 0


def max_attempts(conn, scan_id):
    rows = conn.execute(
        "SELECT COALESCE(MAX(attempts),0) FROM scan_chunks "
        "WHERE scan_id=? AND status!='completed'", (scan_id,)).fetchone()
    return int(rows[0]) if rows else 0


def claim_scan(conn, scan_id, owner, ttl_seconds):
    """认领整单：pending 且（租约空闲/已过期/本来就是自己）才可认领。

    epoch+1 作为本轮执行的 fencing 令牌。返回新 epoch；已被取消/判死/
    他人持有未过期租约返回 None。

    2026-12-28：原条件只有 scan_status='pending'。API 扫描整单一直停在
    pending，于是任何进程（第二个调度器、重启后的新进程）都能无条件抢单
    并 bump epoch，把正在跑的执行者瞬间 fence 掉——同一批片会被重复送进
    引擎（机器不忙、耗时却成倍）。现在必须先拿到「租约已失效」这一事实。
    """
    now = now_str()
    expires = now_str(max(30, int(ttl_seconds)))
    cur = conn.execute(
        "UPDATE scans SET scan_epoch=COALESCE(scan_epoch,0)+1, "
        "lease_owner=?, lease_expires_at=?, "
        "started_at=COALESCE(started_at, ?) "
        "WHERE scan_id=? AND scan_status='pending' "
        "AND (lease_expires_at IS NULL OR lease_expires_at < ? OR lease_owner=?)",
        (owner, expires, now, scan_id, now, owner))
    conn.commit()
    if cur.rowcount != 1:
        return None
    row = conn.execute(
        "SELECT scan_epoch FROM scans WHERE scan_id=?", (scan_id,)).fetchone()
    return int(row[0]) if row else None


def renew_scan(conn, scan_id, owner, epoch, ttl_seconds):
    """续整单租约；epoch/owner 不符（被接管或已取消）返回 False。"""
    cur = conn.execute(
        "UPDATE scans SET last_heartbeat_at=?, lease_expires_at=? "
        "WHERE scan_id=? AND scan_status IN ('pending','running') "
        "AND COALESCE(scan_epoch,0)=? AND lease_owner=?",
        (now_str(), now_str(max(30, int(ttl_seconds))), scan_id,
         int(epoch or 0), owner))
    conn.commit()
    return cur.rowcount == 1


def claim_chunk(conn, scan_id, chunk_idx, owner, ttl_seconds, budget_seconds=None):
    """原子认领一片；返回 (epoch, attempts)，抢不到返回 None。

    可接管：pending / abandoned / （running 且租约已过期）。

    budget_seconds：该片的引擎预算（秒），落库供审计。此前该列只建不写，
    生产上 79 片全是 0，排障时无法从库里看出每片被允许多久。
    """
    now = now_str()
    expires = now_str(max(30, int(ttl_seconds)))
    cur = conn.execute(
        "UPDATE scan_chunks SET status='running', owner=?, lease_expires_at=?, "
        "epoch=epoch+1, attempts=attempts+1, started_at=?, finished_at=NULL, error=NULL, "
        "budget_seconds=COALESCE(?, budget_seconds) "
        "WHERE scan_id=? AND chunk_idx=? AND status IN ('pending','abandoned','running') "
        "AND (status!='running' OR lease_expires_at IS NULL OR lease_expires_at < ?)",
        (owner, expires, now,
         (None if budget_seconds is None else int(budget_seconds)),
         scan_id, int(chunk_idx), now))
    conn.commit()
    if cur.rowcount != 1:
        return None
    row = conn.execute(
        "SELECT epoch, attempts FROM scan_chunks WHERE scan_id=? AND chunk_idx=?",
        (scan_id, int(chunk_idx))).fetchone()
    return (int(row[0]), int(row[1])) if row else None


def renew_chunk(conn, scan_id, chunk_idx, owner, epoch, ttl_seconds):
    cur = conn.execute(
        "UPDATE scan_chunks SET lease_expires_at=? "
        "WHERE scan_id=? AND chunk_idx=? AND status='running' AND owner=? AND epoch=?",
        (now_str(max(30, int(ttl_seconds))), scan_id, int(chunk_idx),
         owner, int(epoch)))
    conn.commit()
    return cur.rowcount == 1


def finish_chunk(conn, scan_id, chunk_idx, owner, epoch, payload):
    """落片结果，带 owner+epoch fencing。

    返回 True=写入成功；False=已被回收/接管/取消，调用方必须丢弃结果且不得
    覆盖、不得重复退款、不得把整单标完成。
    """
    cur = conn.execute(
        "UPDATE scan_chunks SET status='completed', result_json=?, finished_at=?, "
        "lease_expires_at=NULL, error=NULL "
        "WHERE scan_id=? AND chunk_idx=? AND status='running' AND owner=? AND epoch=?",
        (json.dumps(payload, ensure_ascii=False, default=str), now_str(),
         scan_id, int(chunk_idx), owner, int(epoch)))
    conn.commit()
    return cur.rowcount == 1


def fail_chunk(conn, scan_id, chunk_idx, owner, epoch, error):
    cur = conn.execute(
        "UPDATE scan_chunks SET status='failed', error=?, finished_at=?, "
        "lease_expires_at=NULL "
        "WHERE scan_id=? AND chunk_idx=? AND status='running' AND owner=? AND epoch=?",
        (str(error)[:500], now_str(), scan_id, int(chunk_idx), owner, int(epoch)))
    conn.commit()
    return cur.rowcount == 1


def abandon_chunks(conn, scan_id):
    """取消/判死时作废未完成片：epoch+1 让旧执行者的迟到写入全部失效。"""
    cur = conn.execute(
        "UPDATE scan_chunks SET status='abandoned', epoch=epoch+1, "
        "lease_expires_at=NULL, owner=NULL "
        "WHERE scan_id=? AND status IN ('pending','running')", (scan_id,))
    conn.commit()
    return cur.rowcount


def completed_payloads(conn, scan_id):
    """按片序返回已完成片的结果 payload（{'issues': [...], 'result': {...}}）。"""
    out = []
    for row in conn.execute(
            "SELECT result_json FROM scan_chunks WHERE scan_id=? AND "
            "status='completed' ORDER BY chunk_idx", (scan_id,)):
        try:
            data = json.loads(row[0]) if row[0] else None
        except Exception:
            data = None
        if isinstance(data, dict):
            out.append(data)
    return out


def clear_payloads(conn, scan_id):
    """终态后清空片级重负载（2026-12-26 保留策略）。

    终态（completed/failed/cancelled）意味着合并结果已经写进 scans.results，
    片输入代码和片结果 JSON 不再有续跑价值，留着只会让库无限膨胀——
    一次 4 万行扫描的 input_json + result_json 可达几十 MB。
    只清 payload，保留 status/lines/attempts/finished_at 供审计与排障。
    """
    cur = conn.execute(
        "UPDATE scan_chunks SET input_json=NULL, result_json=NULL WHERE scan_id=?",
        (scan_id,))
    conn.commit()
    return cur.rowcount


def purge_orphans(conn, apply=False):
    """兜底清理孤儿片行：scan_id 在 scans 里已不存在（历史清库/删号残留）。

    apply=False 只统计（dry-run）。返回待删/已删行数。
    """
    orphan_sql = ("SELECT COUNT(*) FROM scan_chunks WHERE scan_id NOT IN "
                  "(SELECT scan_id FROM scans WHERE scan_id IS NOT NULL)")
    try:
        n = int(conn.execute(orphan_sql).fetchone()[0] or 0)
    except Exception:
        return 0
    if not n or not apply:
        return n
    conn.execute(
        "DELETE FROM scan_chunks WHERE scan_id NOT IN "
        "(SELECT scan_id FROM scans WHERE scan_id IS NOT NULL)")
    conn.commit()
    return n
