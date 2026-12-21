"""SQLite 求片记录。"""
import contextlib
import datetime
import logging
import sqlite3
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from config import config

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    title_cn TEXT DEFAULT '',
    cover_file_id TEXT DEFAULT '',
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    magnet TEXT DEFAULT '',
    drive_path TEXT DEFAULT '',
    created_at REAL DEFAULT 0,
    updated_at REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_code ON requests(code);
CREATE INDEX IF NOT EXISTS idx_status ON requests(status);
CREATE TABLE IF NOT EXISTS manual_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pikpak_task_id TEXT NOT NULL UNIQUE,
    name TEXT DEFAULT '',
    code TEXT DEFAULT '',
    admin_chat_id INTEGER DEFAULT 0,
    status TEXT DEFAULT 'queued',
    created_at REAL DEFAULT 0,
    updated_at REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_manual_status ON manual_tasks(status);
CREATE TABLE IF NOT EXISTS request_followers (
    request_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    created_at REAL DEFAULT 0,
    PRIMARY KEY (request_id, user_id)
);
"""

# pending: 等管理员处理 / downloading: 下载中（旧 aria2 流程，保留兼容）
# uploading: 上传Drive中（旧流程）/ uploaded: 已传Drive待入库（旧流程）
# pikpak_queued: 已加入 PikPak 离线 / pikpak_done: PikPak 下载完成
# fulfilled: 已入库 / cancelled: 已取消 / failed: 失败
ACTIVE_STATUSES = ("pending", "downloading", "uploading", "uploaded",
                   "pikpak_queued", "pikpak_done")


def _migrate(c):
    cols = {r[1] for r in c.execute("PRAGMA table_info(requests)")}
    if "pikpak_task_id" not in cols:
        c.execute("ALTER TABLE requests ADD COLUMN pikpak_task_id TEXT DEFAULT ''")
    if "cost" not in cols:
        # 实际扣的子弹数（免费/管理员为 0），自助撤回时按此退款；
        # 老记录默认 0，不退（无从知道当时扣了多少）。
        c.execute("ALTER TABLE requests ADD COLUMN cost INTEGER DEFAULT 0")
    if "last_retry_at" not in cols:
        # pending 定期重试找磁力：上次重试时间 + 累计次数（老 pending 降频用）
        c.execute("ALTER TABLE requests ADD COLUMN last_retry_at REAL DEFAULT 0")
    if "retry_count" not in cols:
        c.execute("ALTER TABLE requests ADD COLUMN retry_count INTEGER DEFAULT 0")
    if "replace_old_items" not in cols:
        # 替换片源：求片时求片库里旧条目 JSON [{id,name,path,sources}]，
        # 空 = 普通求片。新片入库判定与删旧都靠它。
        c.execute("ALTER TABLE requests ADD COLUMN replace_old_items TEXT DEFAULT ''")
    if "replace_state" not in cols:
        # '' 普通求片 / awaiting_new 等新片入库 / delete_pending 删旧失败待重试
        # / manual 新旧合并或删不掉、待管理员手动删旧 / done 旧已删
        c.execute("ALTER TABLE requests ADD COLUMN replace_state TEXT DEFAULT ''")


@contextlib.contextmanager
def _conn():
    """打开一个 SQLite 连接，用完一定关闭。

    原先直接返回连接、靠 `with sqlite3.Connection` 只 commit 不 close，
    长期运行会累积连接直到 Too many open files；同时开 WAL +
    busy_timeout，缓解并发写 database is locked。
    """
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(config.DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=5000")
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init_db():
    with _conn() as c:
        c.executescript(SCHEMA)
        _migrate(c)


def add_request(code: str, title_cn: str, user_id: int, username: str,
                cost: int = 0, replace_old_items: str = "") -> int:
    now = time.time()
    state = "awaiting_new" if replace_old_items else ""
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO requests (code, title_cn, user_id, username, cost,"
            " replace_old_items, replace_state, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (code.upper(), title_cn, user_id, username, int(cost),
             replace_old_items, state, now, now),
        )
        return cur.lastrowid


def update_replace_state(rid: int, state: str) -> None:
    with _conn() as c:
        c.execute("UPDATE requests SET replace_state = ?, updated_at = ?"
                  " WHERE id = ?", (state, time.time(), rid))


def update_replace_state_if(rid: int, state: str, allowed: tuple) -> bool:
    """仅当当前状态在 allowed 内才翻转（防宿主机已 done 后被重试轮改回）。"""
    ph = ", ".join("?" * len(allowed))
    with _conn() as c:
        cur = c.execute(
            f"UPDATE requests SET replace_state = ?, updated_at = ?"
            f" WHERE id = ? AND replace_state IN ({ph})",
            (state, time.time(), rid, *allowed))
        return cur.rowcount > 0


def list_replace_delete_pending() -> list[dict]:
    """已入库但删旧失败、待重试删旧的替换求片。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM requests WHERE status = 'fulfilled'"
            " AND replace_state = 'delete_pending' ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def list_replace_cleanup_pending() -> list[dict]:
    """已入库、旧片源待宿主机清理的替换求片（manual/delete_pending）。"""
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM requests WHERE status = 'fulfilled'"
            " AND replace_state IN ('manual', 'delete_pending') ORDER BY id").fetchall()
        return [dict(r) for r in rows]


def delete_request(rid: int) -> None:
    """删除一条求片记录（扣费失败时回滚刚插的记录）。"""
    with _conn() as c:
        c.execute("DELETE FROM requests WHERE id = ?", (rid,))


def get_request(rid: int) -> dict | None:
    with _conn() as c:
        row = c.execute("SELECT * FROM requests WHERE id = ?", (rid,)).fetchone()
        return dict(row) if row else None


def find_active_by_code(code: str) -> dict | None:
    """找该番号未完结的求片（去重用）。状态集合与 ACTIVE_STATUSES 保持一致，
    别再手写列表（曾经漏过 uploading，导致锁内复查也拦不住）。"""
    placeholders = ", ".join("?" * len(ACTIVE_STATUSES))
    with _conn() as c:
        row = c.execute(
            f"SELECT * FROM requests WHERE code = ? AND status IN ({placeholders})"
            " ORDER BY id LIMIT 1",
            (code.upper(), *ACTIVE_STATUSES),
        ).fetchone()
        return dict(row) if row else None


def list_by_status(statuses: tuple = ACTIVE_STATUSES) -> list[dict]:
    placeholders = ",".join("?" * len(statuses))
    with _conn() as c:
        rows = c.execute(
            f"SELECT * FROM requests WHERE status IN ({placeholders}) ORDER BY created_at",
            statuses,
        ).fetchall()
        return [dict(r) for r in rows]


def update_status(rid: int, status: str, **fields):
    fields["status"] = status
    fields["updated_at"] = time.time()
    sets = ", ".join(f"{k} = ?" for k in fields)
    with _conn() as c:
        c.execute(f"UPDATE requests SET {sets} WHERE id = ?", (*fields.values(), rid))


def try_update_status(rid: int, status: str, allowed_old: tuple, **fields) -> bool:
    """原子地翻转求片状态：只有当前状态在 allowed_old 里才更新。

    返回 True 表示本次实际翻转成功。撤回/取消用它防并发：worker 刚把
    pending 翻成 pikpak_queued 时，用户自助撤回不能再成功（也就不会
    误退款）；反之撤回先成功，worker 也不该把 cancelled 写回去。
    """
    fields["status"] = status
    fields["updated_at"] = time.time()
    sets = ", ".join(f"{k} = ?" for k in fields)
    placeholders = ", ".join("?" * len(allowed_old))
    with _conn() as c:
        cur = c.execute(
            f"UPDATE requests SET {sets} WHERE id = ? AND status IN ({placeholders})",
            (*fields.values(), rid, *allowed_old),
        )
        return cur.rowcount > 0


def mark_retry(rid: int):
    """记一次 pending 重试（只更新重试字段，不动状态/updated_at 语义）。"""
    with _conn() as c:
        c.execute(
            "UPDATE requests SET last_retry_at = ?,"
            " retry_count = COALESCE(retry_count, 0) + 1 WHERE id = ?",
            (time.time(), rid))


def set_cover_file_id(rid: int, file_id: str):
    with _conn() as c:
        c.execute("UPDATE requests SET cover_file_id = ? WHERE id = ?", (file_id, rid))


def try_fulfill(rid: int) -> bool:
    """原子地将未完结求片标为已入库。

    只有当行仍处于未完结状态时才更新，返回 True 表示本次调用实际发生了
    状态变更（调用方据此决定是否发通知，避免并发检查导致重复通知）。
    """
    placeholders = ", ".join("?" * len(ACTIVE_STATUSES))
    with _conn() as c:
        cur = c.execute(
            f"UPDATE requests SET status = 'fulfilled', updated_at = ?"
            f" WHERE id = ? AND status IN ({placeholders})",
            (time.time(), rid, *ACTIVE_STATUSES),
        )
        return cur.rowcount > 0


# ---------- 同求（重复求片记为同求，入库/取消/失败时私聊通知） ----------

def add_follower(rid: int, user_id: int, username: str) -> bool:
    """记一名同求者；已记过返回 False（不重复记）。"""
    with _conn() as c:
        cur = c.execute(
            "INSERT OR IGNORE INTO request_followers"
            " (request_id, user_id, username, created_at) VALUES (?, ?, ?, ?)",
            (rid, user_id, username, time.time()),
        )
        return cur.rowcount > 0


def list_followers(rid: int) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM request_followers WHERE request_id = ? ORDER BY created_at",
            (rid,),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------- 手动磁力（不关联求片） ----------
# 状态：queued（PikPak 未完成）/ downloaded（PikPak 已完成，等 Emby 入库）
#      fulfilled（已入库，已通知）/ done（无番号，下完即通知，终态）
#      failed（PikPak 失败，已通知，终态）

def add_manual_task(task_id: str, name: str, code: str, admin_chat_id: int):
    """登记一个手动磁力任务；task_id 已存在时忽略。"""
    now = time.time()
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO manual_tasks"
            " (pikpak_task_id, name, code, admin_chat_id, status, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'queued', ?, ?)",
            (task_id, name, code, admin_chat_id, now, now),
        )


def list_manual_tasks(statuses: tuple) -> list[dict]:
    placeholders = ", ".join("?" * len(statuses))
    with _conn() as c:
        rows = c.execute(
            f"SELECT * FROM manual_tasks WHERE status IN ({placeholders}) ORDER BY created_at",
            statuses,
        ).fetchall()
        return [dict(r) for r in rows]


def try_manual_transition(task_id: str, new_status: str, allowed_old: tuple) -> bool:
    """原子地翻转手动任务状态；只有实际翻转成功才返回 True。

    调用方据此决定是否发通知，避免定时检查与 webhook 检查并发时重复通知。
    与 requests.try_fulfill 同款先翻转后通知的模式。
    """
    placeholders = ", ".join("?" * len(allowed_old))
    with _conn() as c:
        cur = c.execute(
            f"UPDATE manual_tasks SET status = ?, updated_at = ?"
            f" WHERE pikpak_task_id = ? AND status IN ({placeholders})",
            (new_status, time.time(), task_id, *allowed_old),
        )
        return cur.rowcount > 0


def delete_old_manual_tasks(days: int = 90) -> int:
    """清理 N 天前进入终态（fulfilled/done/failed）的手动磁力记录。

    终态记录只占地方，不再参与任何查询；启动时清理一次（新7）。
    返回清理的行数。
    """
    cutoff = time.time() - days * 86400
    with _conn() as c:
        cur = c.execute(
            "DELETE FROM manual_tasks"
            " WHERE status IN ('fulfilled', 'done', 'failed') AND updated_at < ?",
            (cutoff,),
        )
        return cur.rowcount


_TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _day_start() -> float:
    """北京时间当天 0 点的时间戳（服务器时区可能不是东八区）。"""
    now = datetime.datetime.now(_TZ_SHANGHAI)
    return datetime.datetime(now.year, now.month, now.day, tzinfo=_TZ_SHANGHAI).timestamp()


def count_user_today(user_id: int) -> int:
    """用户今天求了几部（不含已撤回/取消的：撤回后次数与免费额度恢复）。"""
    with _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) FROM requests WHERE user_id = ? AND created_at >= ?"
            " AND status != 'cancelled'",
            (user_id, _day_start())).fetchone()
        return row[0] if row else 0


def get_user_requests(user_id: int, limit: int = 10, offset: int = 0) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM requests WHERE user_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset)).fetchall()
        return [dict(r) for r in rows]


def count_user_requests(user_id: int) -> int:
    with _conn() as c:
        row = c.execute(
            "SELECT COUNT(*) FROM requests WHERE user_id = ?",
            (user_id,)).fetchone()
        return row[0] if row else 0


def get_stats() -> dict:
    with _conn() as c:
        total = c.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        by_status = {r[0]: r[1] for r in c.execute(
            "SELECT status, COUNT(*) FROM requests GROUP BY status")}
        today = c.execute(
            "SELECT COUNT(*) FROM requests WHERE created_at >= ?",
            (_day_start(),)).fetchone()[0]
        week = c.execute(
            "SELECT COUNT(*) FROM requests WHERE created_at >= ?",
            (_day_start() - 6 * 86400,)).fetchone()[0]
        top = c.execute(
            "SELECT code, COUNT(*) as n FROM requests "
            "GROUP BY code ORDER BY n DESC LIMIT 5").fetchall()
        return {"total": total, "by_status": by_status, "today": today,
                "week": week, "top": [(r[0], r[1]) for r in top]}
