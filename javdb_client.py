"""javdb-cli 的异步封装。

注意：javdb 二进制会在 stdin 上阻塞，必须关闭 stdin（DEVNULL）再跑，
search 默认 zone 会过滤部分番号，所以统一加 --zone all。
"""
import asyncio
import json
import logging
from typing import Any, Optional

from config import config

log = logging.getLogger(__name__)


class JavDBError(Exception):
    """JavDB 服务本身出问题（不是“没这个号”）。

    kind:
      - "auth": 登录 token 失效（token 无效 / JWT 签名错）→ 需重新登录
      - "unavailable": 线路/服务端暂时不通（502、连接失败、超时）
    调用方必须把它和“没找到”区分开，绝不能报成“没找到”。
    """

    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind
        self.detail = detail
        super().__init__(f"javdb {kind}: {detail}")


_AUTH_SIGNALS = ("token 无效", "jwtverificationerror", "invalid signature",
                 "401", "未登录", "login required")
_UNAVAIL_SIGNALS = ("502", "503", "504", "route selection failed",
                    "connection", "connect", "timeout", "timed out",
                    "temporary failure", "eof")


def _classify(stderr: str) -> str:
    s = stderr.lower()
    if any(sig in s for sig in _AUTH_SIGNALS):
        return "auth"
    return "unavailable"


async def _run(*args: str, timeout: int = 300) -> Optional[Any]:
    """跑一条 javdb 命令，返回解析后的 JSON。

    只有“命令成功执行但没结果”才返回 None（真没找到）。
    命令本身失败（token 失效、线路不通、超时）抛 JavDBError。
    """
    cmd = [config.JAVDB_BIN, *args, "--json"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,  # 关键：防止二进制阻塞在 stdin
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except Exception:
            pass
        raise JavDBError("unavailable", f"javdb {' '.join(args[:2])} 超时")
    except OSError as e:
        raise JavDBError("unavailable", f"javdb 启动失败: {e}")
    if proc.returncode != 0:
        err = stderr.decode(errors="replace")[:300]
        if "找不到番号" in err:
            # 假号：magnets 直接报“找不到番号”且非 0 退出 → 真没这个号，不是服务故障
            return None
        log.warning("javdb %s failed: %s", args[:2], err[:200])
        raise JavDBError(_classify(err), err)
    try:
        return json.loads(stdout.decode())
    except (json.JSONDecodeError, UnicodeDecodeError):
        # exit 0 但 stdout 不是 JSON（如 magnets 对假号回“找不到番号”纯文本）
        # → 不是服务故障，是真没结果
        return None


async def search_movie(code: str) -> Optional[dict]:
    """按番号精确搜索，返回第一条结果；搜不到时尝试模糊搜索。

    三步都跑完仍无结果才返回 None（真没找到）。
    注意：code/search 自 2026-11-10 起即使登录也报 JWT 错是常态，
    所以前两步失败只记下来走下一步，不直接判死刑；
    只有最后的 magnets 兜底也失败，才抛 JavDBError（调用方须区分处理）。
    """
    code = code.strip().upper()
    # 1) 先按番号 code 维度查（最准）
    # 2) 退化为关键词搜索
    for step in ("code", "search"):
        try:
            if step == "code":
                data = await _run("code", code, "--limit", "5")
            else:
                data = await _run("search", code, "--zone", "all", "--limit", "5")
        except JavDBError:
            data = None
        movies = (data or {}).get("movies") or []
        for m in movies:
            if (m.get("number") or "").upper() == code:
                return m
        # 无精确匹配不拿第一条凑数（会下错片），继续下一步/下一源
    # 3) 兜底：2026-11-10 起 JavDB 服务端拒了 code/search 的匿名 token
    #    （JWTVerificationError: Invalid Signature），登录后 magnets/detail 可用，
    #    所以改走 magnets 按番号取 movie_id，再取 detail 拿完整影片信息。
    #    只有 detail 的番号与请求的完全一致才返回，避免错片。
    data = await _run("magnets", code)
    movie_id = (data or {}).get("movie_id") or ""
    if movie_id:
        detail = await get_detail(movie_id)
        if detail and (detail.get("number") or "").upper() == code:
            return detail
    return None


async def get_detail(movie_id: str) -> Optional[dict]:
    """取影片详情（含演员/片商/标签/简介/封面）。"""
    return await _run("detail", movie_id, "-i")


async def get_magnets(movie_id: str, top_n: int = 5) -> list[dict]:
    """取磁力：中文字幕优先，其次按体积从大到小，取 top_n。size 单位是 MB。"""
    data = await _run("magnets", movie_id, "-i")
    magnets = (data or {}).get("magnets") or []
    # 排序：cnsub=True 置顶，其次按 size 降序
    magnets.sort(key=lambda m: (bool(m.get("cnsub")), m.get("size") or 0), reverse=True)
    return magnets[:top_n]


async def reverse_search(image_path: str, limit: int = 3) -> list[dict]:
    """以图搜番：返回候选列表，每项含 code / similarity / movie_id。

    后端是 AVScan，和 javdb-cli 内置以图搜番同一套。
    注意：javdb 部分候选失败时会以非 0 退出，但 stdout 仍是有效 JSON，
    所以这里不走 _run 的严格错误处理，直接解析 stdout。
    """
    cmd = [config.JAVDB_BIN, "search", image_path, "--image",
           "--limit", str(limit), "--json"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), 120)
        data = json.loads(stdout.decode())
    except asyncio.TimeoutError as e:
        try:
            proc.kill()
            await asyncio.wait_for(proc.wait(), 5)
        except Exception:
            pass
        log.warning("reverse search error: %s", e)
        return []
    except (json.JSONDecodeError, OSError) as e:
        log.warning("reverse search error: %s", e)
        return []
    matches = (data or {}).get("matches") or []
    out = []
    for m in matches:
        cand = m.get("candidate") or {}
        code = cand.get("video_code") or ""
        if not code:
            continue
        out.append({
            "code": code,
            "similarity": float(cand.get("best_similarity") or 0),
            "movie_id": m.get("movie_id") or "",
        })
    return out


def magnet_link(m: dict) -> str:
    """从 hash 拼出标准 magnet 链接。"""
    h = m.get("hash") or ""
    name = m.get("name") or ""
    import urllib.parse

    dn = f"&dn={urllib.parse.quote(name)}" if name else ""
    return f"magnet:?xt=urn:btih:{h}{dn}" if h else ""


def format_size(mb: Any) -> str:
    """MB → 人性化显示。"""
    try:
        mb = float(mb or 0)
    except (TypeError, ValueError):
        return "未知"
    if mb >= 1024:
        return f"{mb / 1024:.1f} GB"
    return f"{mb:.0f} MB"
