# -*- coding: utf-8 -*-
"""独立审计表（audit_logs）。

为什么单独一张表：安全敏感动作（结果上传、密钥变更、后台操作）的留痕
原来只能塞进业务结果 JSON（例如上传的 results.upload_meta）。业务结果会
被报告页读取、被保留期清理、被导出，审计字段跟着一起漂；反过来，审计要
查「谁在什么时候做了什么」也得先解析业务 JSON。两者生命周期不同，分表。

表只追加、不更新、不删除；写入失败只告警，不阻断主流程。团队域的审计
仍走 modules.team_governance.team_audit_logs（按 team_id 隔离），本表负责
站点级的跨域留痕，两者不互相替代。
"""

import json
import sqlite3
import threading
from datetime import datetime

from . import db as _db
from .constants import logger

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,                 -- 事件类型，如 scan_result_upload
    actor_type TEXT NOT NULL DEFAULT '', -- user / api_key / system
    actor_id INTEGER,                    -- 用户 id（没有则 NULL）
    target_type TEXT NOT NULL DEFAULT '',
    target_id TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT 'ok',   -- ok / rejected / failed
    ip TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',     -- JSON 明细
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_audit_logs_event ON audit_logs(event);
CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON audit_logs(actor_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_target ON audit_logs(target_type, target_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at);
"""

_init_lock = threading.Lock()
_ready_paths = set()


def init_audit_table(conn=None):
    """幂等建表。传 conn 时复用调用方连接（init_db 内部），否则自己开连接。"""
    if conn is not None:
        # 复用 init_db 的连接：建表跟着它的事务走，不写进程级「已就绪」缓存，
        # 避免 init_db 后续回滚后缓存误判表已存在。
        conn.executescript(_SCHEMA)
        return
    path = _db.DB_PATH
    with _init_lock:
        if path in _ready_paths:
            return
        conn = sqlite3.connect(path, timeout=5)
        try:
            conn.executescript(_SCHEMA)
            conn.commit()
        finally:
            conn.close()
        _ready_paths.add(path)


def record_audit(event, actor_type='user', actor_id=None, target_type='',
                 target_id='', result='ok', ip='', user_agent='', detail=None):
    """写一条审计记录。返回 True/False，失败只告警不抛异常。

    默认用独立短连接：审计要独立于业务事务落地，不能因为业务回滚一起消失。
    """
    detail_text = ''
    if detail is not None:
        try:
            detail_text = json.dumps(detail, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            detail_text = str(detail)
    try:
        init_audit_table()
        conn = sqlite3.connect(_db.DB_PATH, timeout=3)
        try:
            conn.execute(
                "INSERT INTO audit_logs "
                "(event, actor_type, actor_id, target_type, target_id, result, "
                " ip, user_agent, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event, actor_type, actor_id, target_type, str(target_id or ''),
                 result, (ip or '')[:128], (user_agent or '')[:256], detail_text,
                 datetime.now().strftime('%Y-%m-%d %H:%M:%S')),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as e:
        logger.error('[审计] 写入失败 event=%s target=%s: %s', event, target_id, e)
        return False
