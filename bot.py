"""Emby 求片 Bot 主逻辑。

用户端（私聊/群组）：
  /s <番号>     搜番：遮罩封面 + 中文简介 + 磁力（群里也可搜）
  /q <番号>     求片：仅私聊（群里拒绝，管理员豁免）；磁力多条时先自选一条
  私聊直接发番号  等同 /q
  私聊发图       以图搜番（仅私聊）
  /my           我的求片（仅私聊）

管理员端（仅私聊，需在 ADMIN_IDS）：
  /pending      查看未完结的求片
  /progress     查看 PikPak 离线进度
  直接发磁力链接  选择对应求片 → 加入 PikPak（可覆盖自动下载）；
                或不关联番号直接下载，记入 manual_tasks，
                下完/入库后私聊通知管理员
  /cancel <id>  取消求片
  /done <id>    手动标记已入库

求片流程：查重 → 查 Emby 是否在库 → 扣子弹 → 入库 → 自动下载时
由 _pikpak_worker 把最优磁力加入 PikPak 云端（本地不落视频），
状态 pending → pikpak_queued → pikpak_done → fulfilled；
未开自动下载时，求片登记后直接发一条群通知等管理员手动认领。

定时任务：每 CHECK_INTERVAL_MIN 分钟检查求片是否已入库，
入库后在反馈群通知；手动磁力同轮检查，只私聊通知管理员。
Emby webhook（library.new）会立即触发一次同样的检查。
"""
import asyncio
import contextlib
import hashlib
import hmac
import html
import json
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, unquote, urlparse
import urllib.request

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

import db
import pikpak_client
import emby_client
import bbboss_client
import javdb_client as jdb
import av123_client
import sukebei_client
import javbus_client
import javtxt_client
import netutil
from config import config
from translator import translate

try:
    from aiohttp import web
except ImportError:
    web = None

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
# httpx/httpcore 的 INFO 日志会把完整请求 URL 打出来，Telegram API 的 URL
# 里带 bot token 明文，必须压到 WARNING（bot 自身日志不受影响）。
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("emby_request_bot")

CODE_RE = re.compile(r"^[A-Z0-9]+-[0-9]+$", re.I)
# /q、/s 入口校验：标准番号或 FC2-PPV-数字。挡住 --help 这类以 - 开头
# 的字符串被 javdb CLI 当选项解析（argument injection）。
CODE_INPUT_RE = re.compile(r"^([A-Z0-9]+-[0-9]+|FC2-PPV-[0-9]+)$", re.I)
MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[a-zA-Z0-9]+", re.I)

STATUS_EMOJI = {
    "pending": "⏳", "downloading": "⬇️", "uploading": "📤",
    "uploaded": "📥", "fulfilled": "✅", "failed": "❌", "cancelled": "🚫",
    "pikpak_queued": "☁️", "pikpak_done": "✅",
}

_cache: dict[str, tuple[float, dict]] = {}
_last_query: dict[int, float] = {}
_last_photo_query: dict[int, float] = {}
# 待管理员认领的磁力："chat_id:msg_id" -> (magnet, 存入时间)，24 小时过期。
# message_id 是每个聊天独立的，只用 msg_id 做 key 时两个管理员私聊可能
# 撞同一个 id 互相覆盖，必须带 chat_id。
# 管理员不点按钮就永久驻留内存，须带时间戳定期清理（打磨 15）。
_PENDING_MAGNET_TTL = 24 * 3600
_pending_magnets: dict[str, tuple[str, float]] = {}


def _pending_key(chat_id: int, msg_id: int) -> str:
    return f"{chat_id}:{msg_id}"


def _pending_put(chat_id: int, msg_id: int, magnet: str) -> None:
    """存入一个待认领磁力。"""
    _pending_magnets[_pending_key(chat_id, msg_id)] = (magnet, time.time())


def _pending_get(chat_id: int, msg_id: int) -> str:
    """取待认领磁力（不消费）；过期按失效处理并顺手清理。"""
    key = _pending_key(chat_id, msg_id)
    item = _pending_magnets.get(key)
    if not item:
        return ""
    magnet, ts = item
    if time.time() - ts > _PENDING_MAGNET_TTL:
        _pending_magnets.pop(key, None)
        return ""
    return magnet


def _pending_pop(chat_id: int, msg_id: int) -> str:
    """取走待认领磁力；过期按失效处理。"""
    item = _pending_magnets.pop(_pending_key(chat_id, msg_id), None)
    if not item:
        return ""
    magnet, ts = item
    if time.time() - ts > _PENDING_MAGNET_TTL:
        return ""
    return magnet


def _pending_prune() -> None:
    """清理过期的待认领磁力（定时检查每轮顺手跑一次）。"""
    now = time.time()
    for key in [k for k, (_, ts) in _pending_magnets.items()
                   if now - ts > _PENDING_MAGNET_TTL]:
        _pending_magnets.pop(key, None)
# 进行中的下载任务：rid -> asyncio.Task（支持取消/覆盖）
_download_tasks: dict[int, asyncio.Task] = {}

# 待用户自选的磁力：token -> {code,user_id,username,magnets,chat_id,msg_id,expires}
# /q 时磁力多于一条先让用户选（选完才走扣费+入库）；超时未选取消、不扣费。
_MAGNET_CHOICE_TTL = 600
_MAGNET_CHOICE_MAX = 8
_magnet_choices: dict[str, dict] = {}


def _magnet_tags(m: dict) -> list[str]:
    """从磁力名/标记提取关键标签（LTX/中字/4K 等），供自选列表区分。"""
    name = str(m.get("name") or "")
    upper = name.upper()
    tags: list[str] = []
    if "LTX" in upper:
        tags.append("LTX")
    if m.get("cnsub") or "中字" in name or "中文" in name or re.search(r"[-_]C(?![A-Z])", upper):
        tags.append("中字")
    if "4K" in upper or "2160" in upper:
        tags.append("4K")
    if re.search(r"(?<![A-Z])UC(?![A-Z])", upper) or "无码破解" in name or "UNCENSORED" in upper:
        tags.append("无码破解")
    if m.get("hd") or "1080" in upper or re.search(r"(?<![A-Z])HD(?![A-Z])", upper):
        tags.append("高清")
    if re.search(r"(?<![A-Z])VR(?![A-Z])", upper):
        tags.append("VR")
    return tags


_MAGNET_TAG_PRIORITY = ("LTX", "中字", "4K", "无码破解", "高清", "VR")


def _sort_magnets(magnets: list[dict]) -> list[dict]:
    """磁力排序：LTX > 中字 > 4K > 无码破解 > 高清 > VR，同级体积大优先。"""
    def key(m: dict):
        tags = set(_magnet_tags(m))
        return tuple(0 if t in tags else 1 for t in _MAGNET_TAG_PRIORITY) + (
            -(m.get("size") or 0),)
    return sorted(magnets, key=key)


def _magnet_choice_view(code: str, magnets: list[dict], token: str):
    """组装自选磁力的文案 + 键盘。"""
    shown = magnets[:_MAGNET_CHOICE_MAX]
    lines = [f"🧲 <code>{_esc(code)}</code> 找到 {len(magnets)} 条磁力，选一条下载："]
    kb = []
    for i, m in enumerate(shown):
        tags = _magnet_tags(m)
        tag_txt = f"[{'·'.join(tags)}] " if tags else ""
        size = jdb.format_size(m.get("size"))
        name = str(m.get("name") or "未知")[:60]
        lines.append(f"\n{i + 1}. {tag_txt}<b>{_esc(name)}</b>\n📦 {size}")
        btn_label = f"{i + 1}. {'·'.join(tags) + ' · ' if tags else ''}{size}"
        kb.append([InlineKeyboardButton(btn_label[:60],
                                        callback_data=f"mq:{token}:{i}")])
    if len(magnets) > len(shown):
        lines.append(f"\n（只展示前 {len(shown)} 条，其余可用「自动选」按默认规则挑）")
    lines.append(f"\n⏱️ {_MAGNET_CHOICE_TTL // 60} 分钟内未选将取消本次求片（不扣子弹）。")
    kb.append([InlineKeyboardButton("🤖 自动选（默认第 1 条优先）",
                                    callback_data=f"mq:{token}:a"),
               InlineKeyboardButton("❌ 取消", callback_data=f"mq:{token}:x")])
    return "\n".join(lines), InlineKeyboardMarkup(kb)


async def _magnet_choice_timeout(app: Application, token: str):
    """自选超时：清掉待选状态并改文案（不扣费、不登记）。"""
    await asyncio.sleep(_MAGNET_CHOICE_TTL)
    item = _magnet_choices.pop(token, None)
    if not item:
        return
    try:
        await app.bot.edit_message_text(
            chat_id=item["chat_id"], message_id=item["msg_id"],
            text=f"⌛ <code>{_esc(item['code'])}</code> 选磁力超时，本次求片已取消（未扣子弹）。\n"
                 "想求的话重新 /q 即可。",
            parse_mode=ParseMode.HTML)
    except Exception:
        pass


# 待用户确认的替换片源：token -> {code,user_id,username,old_items,chat_id,msg_id,expires}
# 求片番号已在「群友求片」库时先问用户是否替换；超时未选取消、不扣费
# （与磁力自选同一 TTL）。其他库命中不走这里，只提示已存在。
_replace_choices: dict[str, dict] = {}


def _replace_choice_view(code: str, old_items: list[dict], token: str):
    """组装替换片源确认文案 + 键盘。"""
    names = "\n".join(f"· {_esc(i['name'][:80])}" for i in old_items[:3])
    text = (
        f"✅ <code>{_esc(code)}</code> 已经在「{_esc(config.EMBY_REQUEST_LIBRARY_NAME)}」"
        f"媒体库了：\n{names}\n\n"
        "🔁 <b>替换片源</b>：重新下载一份新的，新片入库后删除求片库里的旧片源"
        "（删旧留新，其他媒体库的不动）。\n"
        "扣费与普通求片一致，选完磁力才扣。\n"
        f"⏱️ {_MAGNET_CHOICE_TTL // 60} 分钟内未选将取消（不扣子弹）。"
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🔁 替换片源", callback_data=f"rp:{token}:y"),
        InlineKeyboardButton("❌ 不用了", callback_data=f"rp:{token}:x"),
    ]])
    return text, kb


async def _replace_choice_timeout(app: Application, token: str):
    """替换确认超时：清掉待选状态并改文案（不扣费、不登记）。"""
    await asyncio.sleep(_MAGNET_CHOICE_TTL)
    item = _replace_choices.pop(token, None)
    if not item:
        return
    try:
        await app.bot.edit_message_text(
            chat_id=item["chat_id"], message_id=item["msg_id"],
            text=f"⌛ <code>{_esc(item['code'])}</code> 替换片源确认超时，已取消（未扣子弹）。\n"
                 "想替换的话重新 /q 即可。",
            parse_mode=ParseMode.HTML)
    except Exception:
        pass


def _parse_replace_old(req: dict) -> list[dict]:
    """从求片记录解析替换旧条目列表；普通求片返回空。"""
    raw = (req or {}).get("replace_old_items") or ""
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except Exception:
        return []
    return items if isinstance(items, list) else []


def _esc(s) -> str:
    return html.escape(str(s or ""))


def is_admin(user_id: int) -> bool:
    return user_id in config.ADMIN_IDS


# ---------- 缓存 & 限流 ----------
def _cache_get(key: str):
    item = _cache.get(key)
    if item and time.time() - item[0] < config.CACHE_TTL:
        return item[1]
    _cache.pop(key, None)
    return None


def _cache_set(key: str, value: dict):
    if len(_cache) > 500:
        _cache.clear()
    _cache[key] = (time.time(), value)


def _prune_rate_dict(d: dict[int, float], now: float) -> None:
    """限流字典只增不减会随用户数涨：超 1000 条时清掉 1 小时前的旧记录。"""
    if len(d) > 1000:
        for uid in [u for u, ts in d.items() if now - ts > 3600]:
            d.pop(uid, None)


def _rate_limited(user_id: int) -> bool:
    now = time.time()
    _prune_rate_dict(_last_query, now)
    if now - _last_query.get(user_id, 0) < config.RATE_LIMIT_SECONDS:
        return True
    _last_query[user_id] = now
    return False


# ---------- JavDB 服务故障 ≠ 没找到 ----------
# 2026-11-10 教训：token 一掉，所有 /q、/s 都报“没找到”，用户以为号是假的，
# 实际是服务死了。以后服务故障必须报服务故障，绝不能报“没找到”。
_JAVDB_DOWN_TEXT = {
    "auth": "⚠️ JavDB 登录失效了，暂时查不了番，不是没这个号，稍后再试。",
    "unavailable": "⚠️ JavDB 服务暂时不通，稍后再试。",
}
_last_javdb_alert: dict[str, float] = {}
_JAVDB_ALERT_COOLDOWN = 1800  # 同类告警 30 分钟只报一次


async def _alert_javdb_down(bot, kind: str):
    """token 掉 / 服务不通时私聊管理员（节流），用户侧只看到“稍后再试”。"""
    now = time.time()
    if now - _last_javdb_alert.get(kind, 0) < _JAVDB_ALERT_COOLDOWN:
        return
    _last_javdb_alert[kind] = now
    if kind == "auth":
        text = ("⚠️ 求片 bot：JavDB 登录失效（token 无效），/q、/s 已改回服务不可用提示，"
                "不再报“没找到”。恢复办法：把本机 ~/.javdb-cli/auth.json 拷到求片服务器覆盖，"
                "或重新 javdb auth login。")
    else:
        text = "⚠️ 求片 bot：JavDB 服务不通（502/线路故障），/q、/s 已提示稍后再试。"
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(chat_id=admin_id, text=text)
        except Exception as e:
            log.warning("javdb alert to admin %s failed: %s", admin_id, e)


# ---------- 搜番展示（复用 javdb-ss 逻辑） ----------
def build_caption(d: dict) -> str:
    number = _esc(d.get("number"))
    title_cn = _esc(d.get("title_zh") or translate(d.get("title") or "", src="ja"))
    score = _esc(d.get("score"))
    date = _esc(d.get("release_date"))
    dur = _esc(d.get("duration"))
    actors = ", ".join(_esc(a.get("name")) for a in (d.get("actors") or [])[:4])
    lines = [f"🎬 <b>{number}</b>"]
    if title_cn:
        lines.append(f"<i>{title_cn}</i>")
    meta = []
    if score:
        meta.append(f"⭐ {score}")
    if date:
        meta.append(f"📅 {date}")
    if dur:
        meta.append(f"⏱️ {dur}分钟")
    if meta:
        lines.append(" | ".join(meta))
    if actors:
        lines.append(f"👩 {actors}")
    return "\n".join(lines)[:1000]


def build_detail(d: dict, magnets: list[dict]) -> str:
    parts: list[str] = []
    summary = (d.get("summary_zh") or d.get("summary") or "").strip()
    if summary:
        summary_out = summary if d.get("summary_zh") else translate(summary, src="ja")
        parts.append(f"📝 <b>简介</b>\n{_esc(summary_out)}\n")
    else:
        title_cn = d.get("title_zh") or translate(d.get("title") or "", src="ja")
        if title_cn:
            parts.append(f"📝 <b>标题翻译</b>\n{_esc(title_cn)}\n")
    tags = [_esc(t.get("name")) for t in (d.get("tags") or []) if t.get("name")]
    if tags:
        parts.append(f"🏷️ {' · '.join(tags[:10])}")
    maker = _esc(d.get("maker_name"))
    if maker:
        parts.append(f"🏢 {maker}")
    if magnets:
        parts.append(f"\n🧲 <b>磁力 Top{len(magnets)}</b>（LTX/中字优先）")
        for i, m in enumerate(magnets, 1):
            name = _esc(m.get("name") or "未知")
            size = jdb.format_size(m.get("size"))
            flags = []
            if m.get("cnsub"):
                flags.append("中字")
            if m.get("hd"):
                flags.append("高清")
            flag = f" <i>[{'·'.join(flags)}]</i>" if flags else ""
            link = jdb.magnet_link(m)
            parts.append(f"\n{i}️⃣ <b>{name}</b>{flag}\n📦 {size}\n<code>{_esc(link)}</code>")
    else:
        parts.append("\n🧲 暂无磁力")
    if d.get("source") == "javbus":
        parts.append(f'\n🔗 <a href="https://www.javbus.com/{_esc(d.get("number"))}">JavBus 详情页</a>')
    elif d.get("source") == "123av":
        parts.append(f'\n🔗 <a href="https://123av.com/cn/v/{_esc(d.get("id"))}">123AV 详情页</a>'
                     f'\n<i>ℹ️ 本次为备用源（123AV + JavBus/sukebei）结果</i>')
    else:
        parts.append(f'\n🔗 <a href="https://javdb.com/v/{_esc(d.get("id"))}">JavDB 详情页</a>')
    return "\n".join(parts)


async def _get_magnets(code: str, javdb_movie_id: str | None = None) -> list[dict]:
    """磁力获取顺序：JavBus 优先 → JavDB → sukebei。

    JavBus 有结果直接用；JavBus 无结果/不可用才用 JavDB 磁力，再不行用 sukebei。
    先多取候选池再按 LTX/中字/4K/无码破解/高清/VR 排序，截 MAGNET_COUNT 条，
    避免 LTX 等排在源站前几条之外被截掉。
    """
    pool = max(config.MAGNET_COUNT * 5, 30)
    if config.JAVBUS_ENABLED:
        try:
            jb = await javbus_client.search_magnets(code, pool)
        except Exception as e:
            log.warning("magnets: javbus failed for %s: %s", code, e)
            jb = []
        if jb:
            return _sort_magnets(jb)[:config.MAGNET_COUNT]
    if not javdb_movie_id:
        try:
            movie = await jdb.search_movie(code)
            javdb_movie_id = (movie or {}).get("id")
        except jdb.JavDBError as e:
            log.warning("magnets: javdb search failed for %s (%s)", code, e.kind)
            javdb_movie_id = None
    if javdb_movie_id:
        try:
            mags = await jdb.get_magnets(javdb_movie_id, pool)
        except jdb.JavDBError as e:
            log.warning("magnets: javdb failed for %s (%s), trying sukebei", code, e.kind)
            mags = []
        if mags:
            return _sort_magnets(mags)[:config.MAGNET_COUNT]
    try:
        return _sort_magnets(
            await sukebei_client.search_magnets(code, pool))[:config.MAGNET_COUNT]
    except Exception as e:
        log.warning("magnets: sukebei failed for %s: %s", code, e)
        return []


async def _get_detail(code: str) -> tuple[dict | None, str | None, bool]:
    """详情获取：JavBus（+ javtxt 中文补全）→ 123av → JavDB 兜底。

    返回 (detail, source, javdb_broken)。
    """
    javdb_broken = False
    if config.JAVBUS_ENABLED:
        try:
            d = await javbus_client.get_detail(code)
        except Exception as e:
            log.warning("detail: javbus failed for %s: %s", code, e)
            d = None
        if d:
            try:
                zh = await javtxt_client.lookup_async(code)
            except Exception as e:
                log.warning("detail: javtxt failed for %s: %s", code, e)
                zh = None
            if zh:
                if zh.get("title_zh"):
                    d["title_zh"] = zh["title_zh"]
                if zh.get("plot_zh"):
                    d["summary_zh"] = zh["plot_zh"]
                elif zh.get("plot_jp") and not d.get("summary"):
                    d["summary"] = zh["plot_jp"]
                if not d.get("title") and zh.get("title_jp"):
                    d["title"] = zh["title_jp"]
            return d, "javbus", javdb_broken
    try:
        d = await av123_client.get_detail(code)
    except Exception as e:
        log.warning("detail: 123av failed for %s: %s", code, e)
        d = None
    if d:
        return d, "fallback", javdb_broken
    # JavDB 兜底
    try:
        movie = await jdb.search_movie(code)
    except jdb.JavDBError as e:
        javdb_broken = True
        log.warning("detail: javdb search failed for %s (%s)", code, e.kind)
        movie = None
    if movie:
        try:
            detail = await jdb.get_detail(movie["id"])
        except jdb.JavDBError:
            log.warning("detail: second get_detail failed for %s, using search result", code)
            detail = None
        detail = detail or movie
        return detail, "javdb", javdb_broken
    return None, None, javdb_broken


async def fetch_movie(code: str) -> dict | None:
    """取影片详情 + 磁力（带缓存）。

    详情：JavBus（+ javtxt 中文）→ 123av → JavDB 兜底。
    磁力：JavBus → JavDB → sukebei。
    返回 {"detail": ..., "magnets": [...], "source": "javbus" | "fallback" | "javdb"}。
    """
    key = code.strip().upper()
    hit = _cache_get(key)
    if hit:
        return hit

    detail, source, javdb_broken = await _get_detail(key)
    magnets = await _get_magnets(key)

    if not detail:
        if magnets:
            # 详情全挂但有磁力：合成最小详情先让求片能走
            detail = {"id": key.lower(), "number": key, "title": key,
                      "cover_url": "", "summary": "", "tags": [],
                      "maker_name": "", "source": "123av"}
            source = "fallback"
        elif javdb_broken:
            raise jdb.JavDBError("unavailable", "javdb 与备用源均无结果")
        else:
            return None
    result = {"detail": detail, "magnets": magnets, "source": source or "fallback"}
    _cache_set(key, result)
    return result


async def _download_cover(movie_number: str, cover_url: str, direct: bool = False) -> str | None:
    """下载封面到临时目录，返回文件路径；失败返回 None。

    direct=False（默认）：JavDB 封面是加密图，走 javdb assets list/download 解密。
    direct=True：非 JavDB 源（javbus / 123av）封面是直链 JPEG，直接下载，不走 javdb。
    """
    if not cover_url or not movie_number:
        return None
    if direct:
        try:
            def _fetch_direct():
                if not netutil.cover_url_allowed(cover_url):
                    log.warning("cover url not allowed: %s", cover_url[:80])
                    return None
                if netutil.is_javbus_cover(cover_url):
                    data = javbus_client.fetch_cover(cover_url)
                else:
                    req = urllib.request.Request(cover_url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        ctype = (resp.headers.get("Content-Type") or "").lower()
                        if ctype and not ctype.startswith("image/"):
                            log.warning("cover content-type not image: %s", ctype[:40])
                            return None
                        data = netutil.read_capped(resp, netutil.MAX_COVER_BYTES)
                if len(data) < 1024:
                    return None
                tmpdir = tempfile.mkdtemp(prefix="avcover_")
                path = os.path.join(tmpdir, "cover.jpg")
                with open(path, "wb") as f:
                    f.write(data)
                return path
            return await asyncio.to_thread(_fetch_direct)
        except Exception as e:
            log.warning("download cover (direct) failed: %s", e)
            return None
    try:
        def _fetch():
            tmpdir = tempfile.mkdtemp(prefix="jdbcover_")
            # assets list 也加 60s 超时：javdb 二进制若 hang，旧代码的
            # p1.wait() 会永久占住线程池一格（中9）
            try:
                p1 = subprocess.run(
                    [config.JAVDB_BIN, "assets", "list", movie_number],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, timeout=60,
                )
            except subprocess.TimeoutExpired:
                log.warning("javdb assets list timed out for %s", movie_number)
                return None
            cover_line = ""
            for raw in p1.stdout.splitlines():
                line = raw.decode().strip()
                if line.startswith("image\t") and "/covers/" in line:
                    cover_line = line
                    break
            if not cover_line:
                return None
            p2 = subprocess.run(
                [config.JAVDB_BIN, "assets", "download", "--dir", tmpdir],
                input=(cover_line + "\n").encode(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=60,
            )
            if p2.returncode != 0:
                return None
            files = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir)]
            return files[0] if files else None
        return await asyncio.to_thread(_fetch)
    except Exception as e:
        log.warning("download cover failed: %s", e)
        return None


async def send_result(msg, code: str):
    thinking = await msg.reply_text(f"🔍 正在搜索 <code>{_esc(code)}</code>…", parse_mode=ParseMode.HTML)
    try:
        result = await fetch_movie(code)
    except jdb.JavDBError as e:
        log.warning("fetch failed: javdb %s", e.kind)
        await thinking.edit_text(_JAVDB_DOWN_TEXT[e.kind], parse_mode=ParseMode.HTML)
        await _alert_javdb_down(msg.get_bot(), e.kind)
        return
    except Exception:
        log.exception("fetch failed")
        await thinking.edit_text("⚠️ 搜索出错，稍后再试。")
        return
    if not result:
        await thinking.edit_text(f"❌ 没找到 <code>{_esc(code)}</code>", parse_mode=ParseMode.HTML)
        return
    d, magnets = result["detail"], result["magnets"]
    await thinking.delete()
    cover = d.get("cover_url")
    cover_path = await _download_cover(d.get("number") or "", cover,
                                       direct=result.get("source") != "javdb") if cover else None
    cover_dir = os.path.dirname(cover_path) if cover_path else None
    if cover_path:
        caption = await asyncio.get_running_loop().run_in_executor(_sync_executor, build_caption, d)
        try:
            with open(cover_path, "rb") as f:
                await msg.reply_photo(photo=f, caption=caption,
                                      parse_mode=ParseMode.HTML, has_spoiler=True)
        except Exception as e:
            log.warning("send cover failed: %s", e)
        finally:
            if cover_dir:
                shutil.rmtree(cover_dir, ignore_errors=True)
    detail = await asyncio.get_running_loop().run_in_executor(_sync_executor, build_detail, d, magnets)
    await msg.reply_text(detail[:4000], parse_mode=ParseMode.HTML,
                         disable_web_page_preview=True)


def _find_request(arg: str) -> dict | None:
    """按 id 或番号找未完结求片。"""
    arg = arg.strip().upper()
    req = None
    if arg.isdigit():
        req = db.get_request(int(arg))
        if req and req["status"] not in db.ACTIVE_STATUSES:
            req = None
    if not req:
        req = db.find_active_by_code(arg)
    return req


# ---------- 同求 ----------
def _record_follower(req: dict, user_id: int, username: str) -> str:
    """重复求片时把当前用户记为同求者，返回要拼到回复后面的提示。

    原求片者本人重复求不记；已记过的不重复记，提示一样。
    """
    if req["user_id"] == user_id:
        return "\n（这是你自己求的片，入库后会通知你）"
    db.add_follower(req["id"], user_id, username)
    return "\n🙋 已记为同求，入库后会私聊通知你。"


async def _notify_followers(app: Application, req: dict, text: str):
    """私聊通知同求者（入库/取消/失败）。发不出去忽略，不阻塞主流程。"""
    for f in db.list_followers(req["id"]):
        if f["user_id"] == req["user_id"]:
            continue
        try:
            await app.bot.send_message(chat_id=f["user_id"], text=text,
                                       parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("notify follower %s for #%d failed: %s",
                        f["user_id"], req["id"], e)


async def _notify_admins(app: Application, text: str):
    """私聊通知全部管理员；发不出去忽略。"""
    for admin_id in config.ADMIN_IDS:
        try:
            await app.bot.send_message(chat_id=admin_id, text=text,
                                       parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("notify admin %s failed: %s", admin_id, e)


def _delete_old_items(old_items: list[dict]) -> tuple[int, list[str]]:
    """逐个删除旧条目并复查确认。返回 (删掉数, 失败说明列表)。同步函数。"""
    deleted = 0
    failed: list[str] = []
    for item in old_items:
        ok, err = emby_client.delete_item(str(item.get("id") or ""))
        if ok:
            deleted += 1
        else:
            failed.append(f"{item.get('name') or item.get('id')}：{err}")
    return deleted, failed


def _old_item_paths(old_items: list[dict]) -> list[str]:
    paths: list[str] = []
    for o in old_items:
        paths.extend(o.get("sources") or ([o["path"]] if o.get("path") else []))
    return paths


def _readonly_delete_failed(failed: list[str]) -> bool:
    """删旧失败是否因 FYMS 媒体挂载只读（重试无用，须人工删旧文件）。"""
    return any(emby_client.is_readonly_delete_error(f) for f in failed)


# ---------- 求片通知文案 ----------
def _user_mention(username: str, user_id: int) -> str:
    name = _esc(username or str(user_id))
    return f'<a href="tg://user?id={user_id}"><i>{name}</i></a>'


async def send_report(app: Application, req: dict, title: str, title_emoji: str,
                      status_line: str, cover_path: str | None = None) -> str:
    """发送统一风格的报告（spoiler 封面 + caption）。
    格式参考：
        🎊 自动入库报告

        🎬 番号：SONE-248
        📽️ 资源：SONE-248 中文标题
        👤 求片人：Wyatt
        ✅ 状态：已存入媒体库，请刷新观看
    返回 cover 的 TG file_id（供复用）。
    """
    code = _esc(req["code"])
    # 标题先按原文截断再转义：直接对含 HTML 标签的 text 做 [:1000]
    # 可能切在标签中间导致解析失败；标题是最长的变量，截到 120 字
    # 即可保证整段 caption 远小于 1024 上限，[:1000] 只作兜底。
    title_cn = _esc((req.get("title_cn") or "")[:120])
    resource = f"{code} {title_cn}".strip()
    text = (
        f"{title_emoji} {title}\n\n"
        f"🎬 番号：{code}\n"
        f"📽️ 资源：{resource}\n"
        f"👤 求片人：{_user_mention(req['username'], req['user_id'])}\n"
        f"{status_line}"
    )
    # 1) 优先用缓存的 cover_file_id
    if req.get("cover_file_id"):
        try:
            await app.bot.send_photo(
                chat_id=config.FEEDBACK_GROUP_ID, photo=req["cover_file_id"],
                caption=text[:1000], parse_mode=ParseMode.HTML, has_spoiler=True)
            return req["cover_file_id"]
        except Exception as e:
            log.warning("send report cached photo failed: %s", e)
    # 2) 本地封面文件
    if cover_path and os.path.isfile(cover_path):
        try:
            with open(cover_path, "rb") as f:
                sent = await app.bot.send_photo(
                    chat_id=config.FEEDBACK_GROUP_ID, photo=f,
                    caption=text[:1000], parse_mode=ParseMode.HTML, has_spoiler=True)
            return sent.photo[-1].file_id if sent.photo else ""
        except Exception as e:
            log.warning("send report photo failed: %s", e)
    # 3) 无封面，纯文字
    try:
        await app.bot.send_message(
            chat_id=config.FEEDBACK_GROUP_ID, text=text,
            parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except Exception as e:
        log.warning("send report text failed: %s", e)
    return ""


async def _gate_check(user_id: int) -> tuple[dict | None, str | None]:
    """bb_boss 门禁：返回 (buser, 错误文案)；管理员与通过者错误文案为 None。"""
    if is_admin(user_id):
        return None, None
    status0, buser = await asyncio.get_running_loop().run_in_executor(
        _sync_executor, bbboss_client.get_user, user_id)
    if status0 == "api_error":
        return None, "⚠️ 用户系统暂时连不上，稍后再试。"
    if status0 == "no_user" or not bbboss_client.can_request(buser):
        return None, ("❌ 求片需要先绑定步兵营地 Emby 账号且账号未被禁用。\n"
                      "请先去 @bb_boss 完成绑定，再来求片！")
    return buser, None


async def handle_request(msg, code: str, user_id: int, username: str, app: Application,
                         chosen_magnets: list | None = None,
                         replace_old: list | None = None):
    """处理一次求片。

    chosen_magnets=None 且找到磁力（哪怕只有一条）时，先让用户自选确认（选完回调带
    chosen_magnets 再进本函数，此时重新走全部校验/查重/扣费）；
    自选单条时只下那一条（失败不偷偷换别的），自动选则传完整列表。
    replace_old 非空 = 用户已确认替换片源（旧条目列表），跳过在库拒绝，
    登记时把旧条目记进记录，新片入库后删旧。
    """
    code = code.strip().upper()
    thinking = await msg.reply_text(f"📩 正在处理求片 <code>{_esc(code)}</code>…", parse_mode=ParseMode.HTML)

    # 1) 已在 Emby？分库查：命中「群友求片」库 → 问用户是否替换片源；
    # 只命中其他库 → 提示已存在、不提供替换。（同步 urllib，扔出 event loop）
    buser = None
    gate_done = False
    if replace_old is None:
        lookup = await asyncio.get_running_loop().run_in_executor(
            _sync_executor, emby_client.lookup_code, code)
        if lookup["request_items"]:
            # 替换是真求片：先过门禁，未绑定/被封连选择都不给
            buser, gate_err = await _gate_check(user_id)
            gate_done = True
            if gate_err:
                await thinking.edit_text(gate_err, parse_mode=ParseMode.HTML)
                return
            token = secrets.token_urlsafe(8)
            text, kb = _replace_choice_view(code, lookup["request_items"], token)
            await thinking.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                     disable_web_page_preview=True)
            _replace_choices[token] = {
                "code": code, "user_id": user_id, "username": username,
                "old_items": lookup["request_items"],
                "chat_id": thinking.chat_id, "msg_id": thinking.message_id,
                "expires": time.time() + _MAGNET_CHOICE_TTL,
            }
            asyncio.create_task(_replace_choice_timeout(app, token))
            return
        if lookup["other_items"]:
            await thinking.edit_text(
                f"✅ <code>{_esc(code)}</code> 已经在库了！\n"
                f"{_esc(lookup['other_items'][0]['name'])}",
                parse_mode=ParseMode.HTML)
            return

    # 1.5) 门禁前置：未绑定/被封用户连重复求片分支也不能进
    # （防未绑定用户触发已有求片的 PikPak 下载、刷同求通知）
    if not gate_done:
        buser, gate_err = await _gate_check(user_id)
        if gate_err:
            await thinking.edit_text(gate_err, parse_mode=ParseMode.HTML)
            return

    # 2) 已有人求过？
    dup = db.find_active_by_code(code)
    if dup:
        rid = dup["id"]
        follow_note = _record_follower(dup, user_id, username)
        # PikPak 离线中 → 显示 PikPak 进度
        if dup["status"] == "pikpak_queued" and dup.get("pikpak_task_id"):
            ok, task = await asyncio.get_running_loop().run_in_executor(_sync_executor, pikpak_client.get_task, dup["pikpak_task_id"])
            prog = pikpak_client.task_progress_summary(task) if ok else "查询中…"
            await thinking.edit_text(
                f"📮 <code>{_esc(code)}</code> 已在 PikPak 离线中（#{rid}）\n{_esc(prog)}{follow_note}",
                parse_mode=ParseMode.HTML)
            return
        # 正在处理 → 简单提示
        if rid in _download_tasks:
            await thinking.edit_text(
                f"📮 <code>{_esc(code)}</code> 正在处理中（#{rid}）…{follow_note}",
                parse_mode=ParseMode.HTML)
            return
        # pending 但没有下载任务在跑 → 自动重新触发（比如重启后被重置的）
        if (dup["status"] == "pending" and config.AUTO_DOWNLOAD):
            try:
                result = await fetch_movie(code)
            except jdb.JavDBError as e:
                log.warning("fetch failed: javdb %s", e.kind)
                await thinking.edit_text(_JAVDB_DOWN_TEXT[e.kind], parse_mode=ParseMode.HTML)
                await _alert_javdb_down(app.bot, e.kind)
                return
            magnets = (result or {}).get("magnets") or []
            if magnets:
                await thinking.edit_text(
                    f"📮 <code>{_esc(code)}</code> 已在队列（#{rid}），重新加入 PikPak…{follow_note}",
                    parse_mode=ParseMode.HTML)
                start_download(app, rid, magnets, auto=True)
                return
        await thinking.edit_text(
            f"📮 <code>{_esc(code)}</code> 已经有人求过了（#{rid}），排队中…{follow_note}",
            parse_mode=ParseMode.HTML)
        return

    # 2.5) bb_boss 门禁：Emby 账号 + 每日次数 + 子弹（bot 管理员跳过）
    rule = None  # (是否白名单, 每日上限, 单次费用, 身份名, 是否免费)
    if not is_admin(user_id):
        wl = bbboss_client.is_whitelist(buser)
        daily = config.REQ_DAILY_WHITELIST if wl else config.REQ_DAILY_NORMAL
        cost = config.REQ_COST_WHITELIST if wl else config.REQ_COST_NORMAL
        label = "白名单" if wl else "普通用户"
        n = db.count_user_today(user_id)
        if n >= daily:
            await thinking.edit_text(
                f"🚫 你今天求片已达上限（{label} {daily}次/天），明天再来吧！",
                parse_mode=ParseMode.HTML)
            return
        free = n < (config.REQ_FREE_DAILY_WHITELIST if wl else config.REQ_FREE_DAILY)
        if not free:
            bullets = int((buser or {}).get("iv") or 0)
            if bullets < cost:
                await thinking.edit_text(
                    f"🪙 子弹不足！本次求片需要 {cost} 子弹，你只有 {bullets}。\n"
                    "去 @bb_boss 签到补充子弹吧！",
                    parse_mode=ParseMode.HTML)
                return
        rule = (wl, daily, cost, label, free)

    # 3) 取影片信息
    try:
        result = await fetch_movie(code)
    except jdb.JavDBError as e:
        log.warning("fetch failed: javdb %s", e.kind)
        await thinking.edit_text(_JAVDB_DOWN_TEXT[e.kind], parse_mode=ParseMode.HTML)
        await _alert_javdb_down(app.bot, e.kind)
        return
    if not result:
        await thinking.edit_text(f"❌ 没找到 <code>{_esc(code)}</code>，检查番号是否正确。",
                                 parse_mode=ParseMode.HTML)
        return
    d = result["detail"]

    # 3.2) 自选磁力：找到磁力（哪怕只有一条）且还没选 → 展示候选等用户点（此时未登记、
    # 未扣费；超时取消不扣）。pending 重试/管理员手动等内部路径不走这里，
    # 维持自动选默认。
    if chosen_magnets is None and config.AUTO_DOWNLOAD and len(result["magnets"]) >= 1:
        token = secrets.token_urlsafe(8)
        text, kb = _magnet_choice_view(code, result["magnets"], token)
        await thinking.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                 disable_web_page_preview=True)
        _magnet_choices[token] = {
            "code": code, "user_id": user_id, "username": username,
            "magnets": result["magnets"], "chat_id": thinking.chat_id,
            "msg_id": thinking.message_id,
            "replace_old": replace_old,
            "expires": time.time() + _MAGNET_CHOICE_TTL,
        }
        asyncio.create_task(_magnet_choice_timeout(app, token))
        return

    title_cn = await asyncio.get_running_loop().run_in_executor(_sync_executor, lambda: translate(d.get("title") or "", src="ja"))

    # 3.5) 入库 + 扣子弹：必须在锁内先复查、再插入、再扣费。
    # 否则两人同时求同一番号会在步骤 2 双双通过查重，然后重复扣费、
    # 插出两条记录。先插记录再扣费：插入失败时还没扣费，扣费失败时删记录，
    # 子弹不会白扣。每天前 N 次免费；bot 管理员免扣。
    # 两层锁：外层同用户锁串行化额度复查+入库+扣费（防并发磨穿免费额度和
    # 每日上限，不同番号并发也一样），内层同番号锁防重复插记录。
    # 步骤 2.5 锁外的额度检查只是快筛，以锁内这次复查为准；免费与否也以
    # 锁内复查的计数为准（锁外判免费、锁内已用完时改走扣费，扣费失败
    # 按原有流程删记录报扣费失败，不会白嫖也不会透支）。
    # Telegram 回复（网络 IO）一律移到锁外，锁内只做复查/插入/扣费。
    dup2 = None
    deduct_error = None
    add_failed = False
    limit_hit = None
    cost_info = ""
    rid = None
    async with _user_lock(user_id):
        async with _request_lock(code):
            dup2 = db.find_active_by_code(code)
            if dup2 is None:
                free_now = True
                if rule:
                    _, daily, cost, label, _ = rule
                    n2 = db.count_user_today(user_id)
                    if n2 >= daily:
                        limit_hit = (daily, label)
                    else:
                        free_now = n2 < (config.REQ_FREE_DAILY_WHITELIST if rule[0] else config.REQ_FREE_DAILY)
                if limit_hit is None:
                    # 4) 先入库（插入失败直接报，子弹还没扣）
                    actual_cost = cost if (rule and not free_now) else 0
                    try:
                        rid = db.add_request(
                            code, title_cn, user_id, username, cost=actual_cost,
                            replace_old_items=(json.dumps(replace_old, ensure_ascii=False)
                                               if replace_old else ""))
                    except Exception:
                        log.exception("add_request failed for %s", code)
                        add_failed = True
                    if not add_failed and rule:
                        _, _, cost, _, _ = rule
                        if free_now:
                            cost_info = "（今日免费）"
                        else:
                            ok, res = await asyncio.get_running_loop().run_in_executor(
                                _sync_executor, bbboss_client.deduct_bullets,
                                user_id, cost, f"req-{rid}-deduct")
                            if not ok:
                                deduct_error = str(res)
                                # 扣费失败：删掉刚插的记录，本次求片不受理
                                db.delete_request(rid)
                                rid = None
                            else:
                                cost_info = f"（已扣 {cost} 子弹，余额 {res}）"
    if add_failed:
        await thinking.edit_text("⚠️ 求片登记失败，请稍后再试。",
                                 parse_mode=ParseMode.HTML)
        return
    if limit_hit is not None:
        daily, label = limit_hit
        await thinking.edit_text(
            f"🚫 你今天求片已达上限（{label} {daily}次/天），明天再来吧！",
            parse_mode=ParseMode.HTML)
        return
    if dup2 is not None:
        follow_note = _record_follower(dup2, user_id, username)
        await thinking.edit_text(
            f"📮 <code>{_esc(code)}</code> 已经有人求过了（#{dup2['id']}），排队中…{follow_note}",
            parse_mode=ParseMode.HTML)
        return
    if deduct_error is not None:
        await thinking.edit_text(
            f"⚠️ 扣费失败（{_esc(deduct_error)}），本次求片未受理，请稍后再试。",
            parse_mode=ParseMode.HTML)
        return

    # 5) 封面（群通知只发一条：等 PikPak 结果出来由 worker 统一发）
    cover = d.get("cover_url")
    cover_path = await _download_cover(code, cover,
                                       direct=result.get("source") != "javdb") if cover else None

    replace_note = ("🔁 这是替换片源：新片入库后会删除求片库里的旧片源。\n"
                    if replace_old else "")
    # 0 条磁力时明说暂无磁力等自动重试，别让用户误会已下单
    has_magnet = bool(chosen_magnets if chosen_magnets is not None
                      else result["magnets"])
    if has_magnet:
        status_note = "入库后会通知你！"
    elif config.AUTO_DOWNLOAD:
        status_note = "暂无磁力，已登记等自动重试，找到磁力后会自动下载、入库后通知你！"
    else:
        status_note = "暂无磁力，已登记等待管理员手动提供磁力。"
    await thinking.edit_text(
        f"📩 求片 <code>{_esc(code)}</code> 已登记（#{rid}）{cost_info}，{status_note}\n"
        f"{replace_note}".rstrip(),
        parse_mode=ParseMode.HTML)

    # 6) 自动下载：自选单条只下那一条，自动选依次尝试最优磁力（中字优先）；
    # 无磁力也进 worker，由它发唯一的群通知
    if config.AUTO_DOWNLOAD:
        start_download(app, rid,
                       chosen_magnets if chosen_magnets is not None else result["magnets"],
                       auto=True, cover_path=cover_path)
    else:
        # 未开自动下载：worker 不会启动，这里直接发一条求片登记群通知，
        # 否则这条求片在群里完全不可见，管理员得刷 /pending 才知道（中6）
        req = db.get_request(rid)
        if req:
            file_id = await send_report(app, req, f"求片报告 #{rid}", "📩",
                                        "📩 状态：已登记，等待管理员手动提供磁力",
                                        cover_path)
            if file_id:
                db.set_cover_file_id(rid, file_id)
        _cleanup_cover(cover_path)


# ---------- handlers：用户 ----------
def _request_rules_text() -> str:
    return (
        "📜 <b>求片规则</b>\n"
        f"· 每天免费：普通前 {config.REQ_FREE_DAILY} 次，白名单前 {config.REQ_FREE_DAILY_WHITELIST} 次\n"
        f"· 之后：普通用户每次 {config.REQ_COST_NORMAL} 子弹，白名单每次 {config.REQ_COST_WHITELIST} 子弹\n"
        f"· 每日上限：普通 {config.REQ_DAILY_NORMAL} 次，白名单 {config.REQ_DAILY_WHITELIST} 次\n"
        "· 求片前需绑定步兵营地 Emby 账号\n"
        "· 求片只能私聊 bot（群里不能求，/s 搜索群里可以）\n"
        "· 找到磁力后可自选下哪一条（只有一条也要确认），10 分钟未选取消且不扣子弹\n"
        "· 暂无磁力时先登记等自动重试，找到后自动下载\n"
        "· 已在库 / 已有人求过的不扣子弹（重复求记为同求，入库私聊通知）\n"
        f"· 已在「{config.EMBY_REQUEST_LIBRARY_NAME}」库的可选替换片源：下新片、入库后删旧片源，扣费同普通求片\n"
        "· 还没进 PikPak 的求片可用 /cancel id 自助撤回，退子弹、次数恢复"
    )


async def _build_start_panel(user_id: int, first_name: str) -> tuple[str, InlineKeyboardMarkup]:
    """组装 /start 面板（参考 bb_boss 用户面板风格）。"""
    name = _esc(first_name or "")
    if is_admin(user_id):
        text = (
            f"▎欢迎来到求片面板！{name}\n\n"
            f"· 🆔 TG ID | <code>{user_id}</code>\n"
            f"· 📊 身份 | 👮 管理员（求片不限次、免子弹）\n\n"
            f"{_request_rules_text()}\n\n"
            "<code>/s 番号</code> — 搜番\n"
            "<code>/q 番号</code> — 求片（私聊直接发番号也行）\n"
            "<code>/my</code> — 我的求片 · 📷 私聊发图 — 以图搜番"
        )
    else:
        status, buser = await asyncio.get_running_loop().run_in_executor(_sync_executor, bbboss_client.get_user, user_id)
        if status == "ok" and buser:
            emby_name = buser.get("name")
            emby_line = f"📺 Emby 账号 | <code>{_esc(emby_name)}</code>" if emby_name else \
                "📺 Emby 账号 | ❌ 未绑定（先去 @bb_boss 绑定）"
            bullets = int(buser.get("iv") or 0)
            ident = "白名单" if bbboss_client.is_whitelist(buser) else "普通用户"
        elif status == "no_user":
            emby_line = "📺 Emby 账号 | ❌ 未绑定（先去 @bb_boss 绑定）"
            bullets = 0
            ident = "普通用户"
        else:
            emby_line = "📺 Emby 账号 | ⚠️ 用户系统连不上"
            bullets = 0
            ident = "普通用户"
        free_daily = config.REQ_FREE_DAILY_WHITELIST if ident == "白名单" else config.REQ_FREE_DAILY
        free_left = max(0, free_daily - db.count_user_today(user_id))
        text = (
            f"▎欢迎来到求片面板！{name}\n\n"
            f"· 🆔 TG ID | <code>{user_id}</code>\n"
            f"· {emby_line}\n"
            f"· 🍒 子弹 | {bullets}\n"
            f"· 📊 身份 | {ident}\n"
            f"· 🆓 今日免费剩余 | {free_left} 次\n\n"
            f"{_request_rules_text()}\n\n"
            "<code>/s 番号</code> — 搜番\n"
            "<code>/q 番号</code> — 求片（私聊直接发番号也行）\n"
            "<code>/my</code> — 我的求片 · 📷 私聊发图 — 以图搜番"
        )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 刷新面板", callback_data="qp:refresh"),
         InlineKeyboardButton("❌ 关闭", callback_data="qp:close")],
    ])
    return text, kb


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.message.reply_text("请私聊我使用 /start 面板。")
        return
    user = update.effective_user
    text, kb = await _build_start_panel(user.id, user.first_name)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML,
                                    reply_markup=kb)


async def panel_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """求片面板按钮：刷新 / 关闭。"""
    query = update.callback_query
    await query.answer()
    action = (query.data or "").split(":", 1)[1] if ":" in (query.data or "") else ""
    if action == "close":
        try:
            await query.message.delete()
        except Exception:
            pass
        return
    if action == "refresh":
        if _rate_limited(query.from_user.id):
            return
        user = query.from_user
        text, kb = await _build_start_panel(user.id, user.first_name)
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML,
                                          reply_markup=kb)
        except Exception:
            pass


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    is_adm = is_admin(update.effective_user.id)
    text = ("🎬 <b>Emby 求片 Bot</b>\n\n"
            "<b>用户</b>\n"
            "/s <code>番号</code> — 搜番（群里也可）\n"
            "/q <code>番号</code> — 求片（仅私聊，可自选磁力）\n"
            "私聊发番号 / 发图 — 求片 / 以图搜番\n"
            "/my — 我的求片记录（带离线进度）\n"
            "/cancel <code>id</code> — 撤回自己还没进 PikPak 的求片\n\n"
            + _request_rules_text() + "\n\n")
    if is_adm:
        text += ("<b>管理员</b>\n"
                 "/pending — 未完结求片\n"
                 "/progress — PikPak离线进度\n"
                 "/retry <code>id或番号</code> — 重试加入PikPak\n"
                 "私聊发磁力链接 — 选求片加入PikPak（可覆盖，也可不关联直接下载）\n"
                 "/cancel <code>id或番号</code> — 取消求片\n"
                 "/done <code>id</code> — 手动标记入库\n"
                 "/stats — 求片统计\n")
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_search(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if _rate_limited(update.effective_user.id):
        await update.message.reply_text("⏳ 太快了，歇几秒再搜。")
        return
    if not ctx.args:
        await update.message.reply_text("用法：<code>/s 番号</code>", parse_mode=ParseMode.HTML)
        return
    code = ctx.args[0].strip()
    if not CODE_INPUT_RE.match(code):
        await update.message.reply_text(
            "番号格式不对，例：<code>/s MIDA-497</code>", parse_mode=ParseMode.HTML)
        return
    await send_result(update.message, code)


async def magnet_choice_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """自选磁力按钮回调：校验本人+未过期，消费后走正常求片流程。"""
    query = update.callback_query
    if query.message is None:
        await query.answer()
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer()
        return
    _, token, choice = parts
    item = _magnet_choices.get(token)
    if not item or time.time() > item["expires"]:
        _magnet_choices.pop(token, None)
        await query.answer("已超时或已处理，请重新 /q 求片。", show_alert=True)
        return
    if query.from_user.id != item["user_id"]:
        await query.answer("这是别人的求片选择，你不能替他选。", show_alert=True)
        return
    if not CODE_INPUT_RE.match(item["code"]):
        _magnet_choices.pop(token, None)
        await query.answer("番号格式不对。", show_alert=True)
        return
    # 选项校验放到消费/answer 之前：无效选项只 answer 一次，不丢待选状态
    magnets = item["magnets"]
    if choice == "x":
        chosen, label = None, ""
    elif choice == "a":
        chosen, label = magnets, "自动选（默认优先）"
    else:
        try:
            idx = int(choice)
        except ValueError:
            await query.answer("选项无效，请重新 /q。", show_alert=True)
            return
        if not 0 <= idx < min(len(magnets), _MAGNET_CHOICE_MAX):
            await query.answer("选项无效，请重新 /q。", show_alert=True)
            return
        chosen = [magnets[idx]]
        tags = _magnet_tags(magnets[idx])
        label = f"第 {idx + 1} 条" + (f"（{'·'.join(tags)}）" if tags else "")
    # 先消费再处理：防重复点击重复扣费（扣费本身另有幂等键兜底）
    _magnet_choices.pop(token, None)
    await query.answer()
    if choice == "x":
        try:
            await query.edit_message_text(
                f"❌ 已取消求片 <code>{_esc(item['code'])}</code>（未扣子弹）。",
                parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return
    try:
        await query.edit_message_text(
            f"🧲 <code>{_esc(item['code'])}</code> 已选{label}，正在受理…",
            parse_mode=ParseMode.HTML)
    except Exception:
        pass
    await handle_request(query.message, item["code"], item["user_id"],
                         item["username"], ctx.application, chosen_magnets=chosen,
                         replace_old=item.get("replace_old"))


async def replace_choice_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """替换片源确认回调：校验本人+未过期，消费后走正常求片流程。"""
    query = update.callback_query
    if query.message is None:
        await query.answer()
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer()
        return
    _, token, choice = parts
    item = _replace_choices.get(token)
    if not item or time.time() > item["expires"]:
        _replace_choices.pop(token, None)
        await query.answer("已超时或已处理，请重新 /q 求片。", show_alert=True)
        return
    if query.from_user.id != item["user_id"]:
        await query.answer("这是别人的求片选择，你不能替他选。", show_alert=True)
        return
    if not CODE_INPUT_RE.match(item["code"]):
        _replace_choices.pop(token, None)
        await query.answer("番号格式不对。", show_alert=True)
        return
    # 先消费再处理：防重复点击重复受理
    _replace_choices.pop(token, None)
    await query.answer()
    if choice != "y":
        try:
            await query.edit_message_text(
                f"❌ 已取消替换 <code>{_esc(item['code'])}</code>，旧片源保留（未扣子弹）。",
                parse_mode=ParseMode.HTML)
        except Exception:
            pass
        return
    try:
        await query.edit_message_text(
            f"🔁 <code>{_esc(item['code'])}</code> 已确认替换片源，正在受理…",
            parse_mode=ParseMode.HTML)
    except Exception:
        pass
    await handle_request(query.message, item["code"], item["user_id"],
                         item["username"], ctx.application,
                         replace_old=item["old_items"])


def _is_group_chat(update: Update) -> bool:
    return update.effective_chat is not None and update.effective_chat.type != "private"


async def _reject_group_request(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                                code: str = "") -> bool:
    """群里求片一律拒绝并引导私聊（管理员豁免）；返回 True 表示已拒绝。

    /s 搜索不在此列，群里保留。裸番号/发图本来就只私聊，inline 只有
    搜索不求片，所以求片入口只有 /q 需要拦。
    """
    if not _is_group_chat(update) or is_admin(update.effective_user.id):
        return False
    try:
        bot_username = ctx.bot.username
    except Exception:
        bot_username = ""
    code_txt = f" <code>{_esc(code.strip().upper())}</code>" if code else ""
    if bot_username:
        hint = (f"👉 点这里私聊求片：https://t.me/{bot_username}\n"
                f"私聊发 <code>/q{_esc(' ' + code.strip().upper()) if code else ' 番号'}</code> 即可。")
    else:
        hint = "👉 请私聊本 bot 求片。"
    await update.message.reply_text(
        f"🚫 求片只能私聊 bot，不能在群里求{code_txt}。\n{hint}",
        parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    return True


async def cmd_request(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if await _reject_group_request(update, ctx, ctx.args[0] if ctx.args else ""):
        return
    if _rate_limited(update.effective_user.id):
        await update.message.reply_text("⏳ 太快了，歇几秒再求。")
        return
    if not ctx.args:
        await update.message.reply_text("用法：<code>/q 番号</code>\n例：<code>/q MIDA-497</code>",
                                        parse_mode=ParseMode.HTML)
        return
    if not CODE_INPUT_RE.match(ctx.args[0].strip()):
        await update.message.reply_text(
            "番号格式不对，例：<code>/q MIDA-497</code>", parse_mode=ParseMode.HTML)
        return
    await handle_request(update.message, ctx.args[0], update.effective_user.id,
                         update.effective_user.username or update.effective_user.first_name,
                         ctx.application)


async def bare_code_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """私聊直接发番号 → 求片；群里忽略（避免误触）。"""
    if update.effective_chat.type != "private":
        return
    text = (update.message.text or "").strip()
    if not CODE_RE.match(text):
        return
    if _rate_limited(update.effective_user.id):
        await update.message.reply_text("⏳ 太快了，歇几秒再求。")
        return
    await handle_request(update.message, text, update.effective_user.id,
                         update.effective_user.username or update.effective_user.first_name,
                         ctx.application)


async def photo_search(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    user_id = update.effective_user.id
    now = time.time()
    _prune_rate_dict(_last_photo_query, now)
    if now - _last_photo_query.get(user_id, 0) < 10:
        await update.message.reply_text("⏳ 以图搜番冷却中，歇几秒再试。")
        return
    _last_photo_query[user_id] = now
    msg = update.effective_message
    thinking = await msg.reply_text("🔍 以图搜番中…")
    tmpdir = tempfile.mkdtemp(prefix="jdbimg_")
    img_path = os.path.join(tmpdir, "query.jpg")
    try:
        tg_file = await msg.photo[-1].get_file()
        await tg_file.download_to_drive(img_path)
        matches = await jdb.reverse_search(img_path)
    except Exception:
        log.exception("reverse search failed")
        matches = []
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if not matches:
        await thinking.edit_text("❌ 没识别出来，换张更清晰的图试试。")
        return
    top = matches[0]
    if top["similarity"] >= 75:
        await thinking.delete()
        await send_result(msg, top["code"])
        return
    kb = [[InlineKeyboardButton(f"🎬 {m['code']}（{m['similarity']:.0f}%）",
                               callback_data=f"pick:{m['code']}")] for m in matches[:3]]
    kb.append([InlineKeyboardButton("❌ 都不是", callback_data="pick:")])
    await thinking.edit_text("🔍 识别到以下候选，点一个查看详情：",
                             reply_markup=InlineKeyboardMarkup(kb))


async def pick_candidate(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    code = (query.data or "").split(":", 1)[1] if ":" in (query.data or "") else ""
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    if not code:
        await query.edit_message_text("已取消。")
        return
    if not CODE_INPUT_RE.match(code):
        await query.edit_message_text("番号格式不对。")
        return
    await send_result(query.message, code)


async def inline_search(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = (update.inline_query.query or "").strip()
    if not CODE_INPUT_RE.match(query) or _rate_limited(update.effective_user.id):
        return
    try:
        result = await fetch_movie(query)
    except jdb.JavDBError as e:
        await _alert_javdb_down(ctx.application.bot, e.kind)
        return
    if not result:
        return
    d = result["detail"]
    number = d.get("number") or query.upper()
    title_cn = await asyncio.get_running_loop().run_in_executor(_sync_executor, lambda: translate(d.get("title") or "", src="ja"))
    detail = await asyncio.get_running_loop().run_in_executor(_sync_executor, build_detail, d, result["magnets"])
    await update.inline_query.answer(
        [InlineQueryResultArticle(
            id=number, title=f"🎬 {number}", description=title_cn[:80],
            thumbnail_url=d.get("thumb_url"),
            input_message_content=InputTextMessageContent(
                detail[:4000],
                parse_mode=ParseMode.HTML, disable_web_page_preview=True))],
        cache_time=300)


# ---------- handlers：管理员 ----------
async def cmd_progress(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """管理员查看 PikPak 离线下载进度。"""
    if not is_admin(update.effective_user.id):
        return
    rows = db.list_by_status(("pikpak_queued",))
    manual_rows = db.list_manual_tasks(("queued", "downloaded"))
    if not rows and not manual_rows:
        await update.message.reply_text("📭 PikPak 里没有进行中的离线任务。")
        return
    lines = ["📊 <b>PikPak 离线进度</b>"]
    loop = asyncio.get_running_loop()
    for r in rows:
        head = f"\n#{r['id']} <code>{_esc(r['code'])}</code>"
        task_id = (r.get("pikpak_task_id") or "").strip()
        if not task_id:
            lines.append(f"{head} — ⏳ 等待加入…")
            continue
        ok, task = await loop.run_in_executor(_sync_executor, pikpak_client.get_task, task_id)
        if not ok:
            lines.append(f"{head} — ⚠️ 查不到任务：{_esc(str(task)[:60])}")
            continue
        phase = task.get("phase", "")
        if phase == "PHASE_TYPE_COMPLETE":
            db.update_status(r["id"], "pikpak_done")
            lines.append(f"{head} — ✅ 已下完")
            continue
        if phase == "PHASE_TYPE_ERROR":
            if db.try_update_status(r["id"], "failed", ("pikpak_queued",)):
                await _notify_followers(
                    ctx.application, r,
                    f"❌ 你同求的 <code>{_esc(r['code'])}</code>（#{r['id']}）"
                    "PikPak 离线下载失败，如还想要可以重新 /q 求片。")
            lines.append(f"{head} — ❌ 失败：{_esc(task.get('message','')[:60])}")
            continue
        lines.append(f"{head} — ☁️ {_esc(pikpak_client.task_progress_summary(task))}")
    if manual_rows:
        lines.append("\n🧲 <b>手动磁力（不关联求片）</b>")
        for r in manual_rows:
            task_id = (r["pikpak_task_id"] or "").strip()
            if not task_id:
                continue
            ok, task = await loop.run_in_executor(_sync_executor, pikpak_client.get_task, task_id)
            if not ok:
                lines.append(f"\n<code>{_esc(task_id[:12])}</code> — ⚠️ 查不到任务")
                continue
            phase = task.get("phase", "")
            if phase == "PHASE_TYPE_COMPLETE":
                lines.append(f"\n<code>{_esc(task_id[:12])}</code> — ✅ 已下完")
            elif phase == "PHASE_TYPE_ERROR":
                # 与 requests 表同命令里的处理保持一致：看到失败就翻成 failed，
                # 别只显示不转状态（新8）。原子翻转成功时才发通知，避免与
                # check_manual_once 重复通知。
                live_name = task.get("file_name", "") or task.get("name", "") or r["name"]
                if db.try_manual_transition(task_id, "failed", ("queued", "downloaded")):
                    await _send_manual_admin(
                        ctx.application, r["admin_chat_id"],
                        f"❌ 手动磁力失败：{_esc(live_name[:80])}\n"
                        f"任务：<code>{_esc(task_id)}</code>")
                lines.append(f"\n<code>{_esc(task_id[:12])}</code> — ❌ 失败")
            else:
                lines.append(f"\n<code>{_esc(task_id[:12])}</code> — ☁️ {_esc(pikpak_client.task_progress_summary(task))}")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


MY_PAGE_SIZE = 10

# /my 进度缓存：task_id -> (查的时间, 进度文案)。60 秒内重复打开
# /my 不再打 PikPak；查失败也缓存降级文案，避免反复打挂掉的接口。
_PROGRESS_CACHE_TTL = 60
_progress_cache: dict[str, tuple[float, str]] = {}


async def _queued_progress(rows: list[dict]) -> dict[int, str]:
    """给 pikpak_queued 的求片查 PikPak 进度，返回 {rid: 进度文案}。

    查不到/没 task_id 的不在结果里，调用方降级显示「PikPak离线中」。
    同步查询走 _sync_executor 并发查，不卡事件循环（同 /progress）。
    """
    now = time.time()
    result: dict[int, str] = {}
    todo: list[tuple[int, str]] = []
    for r in rows:
        if r["status"] != "pikpak_queued":
            continue
        task_id = (r.get("pikpak_task_id") or "").strip()
        if not task_id:
            continue
        cached = _progress_cache.get(task_id)
        if cached and now - cached[0] < _PROGRESS_CACHE_TTL:
            if cached[1]:
                result[r["id"]] = cached[1]
        else:
            todo.append((r["id"], task_id))
    if todo:
        loop = asyncio.get_running_loop()
        fetched = await asyncio.gather(*(
            loop.run_in_executor(_sync_executor, pikpak_client.get_task, tid)
            for _rid, tid in todo))
        for (rid, task_id), (ok, task) in zip(todo, fetched):
            text = pikpak_client.task_progress_summary(task) if ok else ""
            _progress_cache[task_id] = (now, text)
            if text:
                result[rid] = text
        if len(_progress_cache) > 500:
            for k in [k for k, (ts, _t) in _progress_cache.items()
                      if now - ts >= _PROGRESS_CACHE_TTL]:
                _progress_cache.pop(k, None)
    return result


async def _my_page_text(user_id: int, page: int) -> tuple:
    """组装我的求片某一页。(文本, 按钮)"""
    total = db.count_user_requests(user_id)
    if total == 0:
        return "📭 你还没有求过片。", None
    pages = (total + MY_PAGE_SIZE - 1) // MY_PAGE_SIZE
    page = max(0, min(page, pages - 1))
    rows = db.get_user_requests(user_id, MY_PAGE_SIZE, page * MY_PAGE_SIZE)
    progress = await _queued_progress(rows)
    lines = [f"📋 <b>我的求片</b>（{page + 1}/{pages}，共 {total}）"]
    for r in rows:
        emoji = STATUS_EMOJI.get(r["status"], "•")
        line = f"\n#{r['id']} <code>{_esc(r['code'])}</code> {emoji}"
        if r["status"] == "pikpak_queued":
            line += f" {_esc(progress[r['id']])}" if r["id"] in progress \
                else " PikPak离线中"
        else:
            line += f" {_esc(r['status'])}"
        if r.get("title_cn"):
            line += f"\n<i>{_esc(r['title_cn'][:40])}</i>"
        lines.append(line)
    btns = []
    if page > 0:
        btns.append(InlineKeyboardButton("◀ 上一页", callback_data=f"my:{user_id}:{page - 1}"))
    if page < pages - 1:
        btns.append(InlineKeyboardButton("下一页 ▶", callback_data=f"my:{user_id}:{page + 1}"))
    kb = InlineKeyboardMarkup([btns]) if btns else None
    return "\n".join(lines), kb


async def cmd_my(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """用户查看自己的求片记录和状态（翻页）。仅私聊：群里发会把个人
    求片记录（番号+标题）公开给全群（中10）。"""
    if update.effective_chat.type != "private":
        await update.message.reply_text("请私聊我查看 /my。")
        return
    text, kb = await _my_page_text(update.effective_user.id, 0)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def my_page_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """我的求片翻页按钮：只能由发 /my 的本人点（中10）。"""
    query = update.callback_query
    await query.answer()
    if _rate_limited(query.from_user.id):
        return  # 翻页连点限流：3 秒内只响应一次
    if query.message is None:
        return
    parts = (query.data or "").split(":")
    try:
        if len(parts) == 3:
            # 新格式 my:{owner_id}:{page}
            if int(parts[1]) != query.from_user.id:
                return  # 不是本人的按钮，什么都不做
            page = int(parts[2])
        elif len(parts) == 2:
            # 旧格式 my:{page}：私聊里才放行，群里发的旧按钮一律拒绝
            if query.message.chat.type != "private":
                return
            page = int(parts[1])
        else:
            return
    except (ValueError, IndexError):
        return
    text, kb = await _my_page_text(query.from_user.id, page)
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """管理员查看求片统计。"""
    if not is_admin(update.effective_user.id):
        return
    s = db.get_stats()
    lines = ["📊 <b>求片统计</b>",
             f"\n总求片：{s['total']}｜今日：{s['today']}｜近7天：{s['week']}"]
    if s["by_status"]:
        lines.append("\n<b>状态分布</b>")
        for st, n in sorted(s["by_status"].items(), key=lambda x: -x[1]):
            lines.append(f"{STATUS_EMOJI.get(st, '•')} {st}: {n}")
    if s["top"]:
        lines.append("\n<b>热门番号</b>")
        for code, n in s["top"]:
            lines.append(f"<code>{_esc(code)}</code> ×{n}")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_pending(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    rows = db.list_by_status()
    if not rows:
        await update.message.reply_text("📭 没有未完结的求片。")
        return
    lines = ["📋 <b>未完结求片</b>"]
    for r in rows:
        lines.append(
            f"\n#{r['id']} <code>{_esc(r['code'])}</code> [{_esc(r['status'])}]\n"
            f"<i>{_esc(r['title_cn'][:40])}</i> — {_esc(r['username'])}")
    lines.append("\n\n管理员私聊发磁力链接可认领下载。")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


DL_PAGE_SIZE = 15


def _dl_pick_keyboard(rows, page, src_msg_id):
    """磁力认领键盘：分页 + 不关联选项。返回 (文本, InlineKeyboardMarkup)。"""
    total = len(rows)
    pages = max(1, (total + DL_PAGE_SIZE - 1) // DL_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    kb = [[InlineKeyboardButton(f"#{r['id']} {r['code']}",
                                callback_data=f"dl:{r['id']}:{src_msg_id}")]
          for r in rows[page * DL_PAGE_SIZE:(page + 1) * DL_PAGE_SIZE]]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ 上一页",
                                        callback_data=f"dlpg:{page - 1}:{src_msg_id}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("下一页 ▶",
                                        callback_data=f"dlpg:{page + 1}:{src_msg_id}"))
    if nav:
        kb.append(nav)
    kb.append([InlineKeyboardButton("🚫 不关联番号，直接下载",
                                    callback_data=f"dlno:{src_msg_id}")])
    text = (f"🧲 收到磁力，关联到哪个求片？"
            f"（第 {page + 1}/{pages} 页，共 {total} 个）")
    return text, InlineKeyboardMarkup(kb)


# 分辨率号段：磁力名里的 HD-1080p、FHD-1080p 之类不是番号。
# 但真番号也可能以 720/1080 结尾（如 HIS-720），所以只在前缀本身像
# 分辨率（HD/FHD/UHD/QHD/SD），或数字后紧跟裸 p（如 1080p）时才否掉。
_RESOLUTION_NUMS = {"480", "720", "1080", "1440", "2160", "4320"}
_RESOLUTION_PREFIXES = {"HD", "FHD", "UHD", "QHD", "SD"}


def _extract_code_from_name(name: str) -> str:
    """从磁力 dn 名里抠番号（用于追踪 Emby 入库）；抠不到返回空串。

    只认两类：标准番号（字母-数字，如 SSIS-123、200GANA-2535）与
    FC2-PPV-数字。取第一个匹配。
    抠错比抠不到更糟（抠错的手动任务永远等不到入库）：匹配后校验，
    分辨率号段（HD-1080p 之类）与 2 位数字（AV-01 之类）一律按
    "无番号"处理——无番号的手动任务下完即通知，比错追踪更稳。
    但真番号也可能以 720/1080 结尾（如 HIS-720）：前缀不像分辨率、
    数字后也没跟裸 p 时不否掉。
    """
    if not name:
        return ""
    m = re.search(r"(FC2-PPV-\d+|\d*[A-Z]{2,10}-\d{2,})", name, re.I)
    if not m:
        return ""
    code = m.group(1).upper()
    if code.startswith("FC2-PPV-"):
        return code
    prefix, num = code.rsplit("-", 1)
    if len(num) < 3:
        return ""
    if num in _RESOLUTION_NUMS:
        # 真番号也可能以 720/1080 结尾（如 HIS-720）：只有前缀本身像
        # 分辨率，或数字后紧跟裸 p（如 1080p）时才按分辨率否掉
        tail = name[m.end():m.end() + 2]
        bare_p = tail[:1].lower() == "p" and (len(tail) < 2 or not tail[1].isalpha())
        if prefix in _RESOLUTION_PREFIXES or bare_p:
            return ""
    return code


def _magnet_display_name(magnet):
    """从磁力 dn 参数取显示名，供 PikPak 任务命名；取不到则用默认名。"""
    try:
        qs = parse_qs(urlparse(magnet).query)
        dn = (qs.get("dn") or [""])[0]
        name = unquote(dn).strip()
        if name:
            return name[:100]
    except Exception:
        pass
    return "管理员手动磁力"


async def magnet_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """管理员私聊发磁力 → 列出未完结求片供选择（分页）。"""
    if update.effective_chat.type != "private" or not is_admin(update.effective_user.id):
        return
    m = MAGNET_RE.search(update.message.text or "")
    if not m:
        return
    magnet = m.group(0)
    # 候选列表用 ACTIVE_STATUSES + failed：已加入 PikPak 的单子
    #（pikpak_queued/pikpak_done）也要能换磁力，否则只能先 /cancel（中8）
    rows = db.list_by_status(db.ACTIVE_STATUSES + ("failed",))
    if not rows:
        await update.message.reply_text("📭 没有待处理求片，请重新发送磁力。")
        return
    _pending_put(update.message.chat_id, update.message.message_id, magnet)
    text, kb = _dl_pick_keyboard(rows, 0, update.message.message_id)
    await update.message.reply_text(text, reply_markup=kb)


async def dl_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """管理员选定求片 → 加入 PikPak（可覆盖自动添加）。"""
    query = update.callback_query
    if query.message is None:
        await query.answer()
        return
    if not is_admin(query.from_user.id):
        await query.answer("无权限", show_alert=True)
        return
    await query.answer()
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        return
    rid, src_msg_id = int(parts[1]), int(parts[2])
    req = db.get_request(rid)
    if not req:
        await query.edit_message_text("❌ 求片已失效。")
        return
    if req["status"] not in db.ACTIVE_STATUSES:
        await query.edit_message_text("❌ 该求片已完结或取消，磁力未加入。")
        return
    # 先校验再消费磁力：校验失败时磁力还留在待认领列表里，不丢（新5）
    magnet = _pending_pop(query.message.chat_id, src_msg_id)
    if not magnet:
        await query.edit_message_text("❌ 磁力已失效，请重新发送。")
        return
    await query.edit_message_text(
        f"☁️ 加入 PikPak <code>{_esc(req['code'])}</code>（#{rid}）…\n稍候。",
        parse_mode=ParseMode.HTML)
    start_download(ctx.application, rid, [{"magnet": magnet, "label": "管理员手动提供"}],
                   notify_chat_id=query.message.chat_id, auto=False)


async def dl_page_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """磁力认领翻页：只换键盘，不动待认领磁力。"""
    query = update.callback_query
    if query.message is None:
        await query.answer()
        return
    if not is_admin(query.from_user.id):
        await query.answer("无权限", show_alert=True)
        return
    await query.answer()
    if _rate_limited(query.from_user.id):
        return  # 翻页连点限流：3 秒内只响应一次
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        return
    try:
        page, src_msg_id = int(parts[1]), int(parts[2])
    except ValueError:
        return
    if not _pending_get(query.message.chat_id, src_msg_id):
        await query.edit_message_text("❌ 磁力已失效，请重新发送。")
        return
    rows = db.list_by_status(db.ACTIVE_STATUSES + ("failed",))
    text, kb = _dl_pick_keyboard(rows, page, src_msg_id)
    try:
        await query.edit_message_text(text, reply_markup=kb)
    except Exception:
        pass  # 连续点翻页导致内容未变时 Telegram 会报错，忽略即可


async def dl_no_link_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """管理员选不关联番号：磁力直接进 PikPak，不写求片库、不发求片群通知。"""
    query = update.callback_query
    if query.message is None:
        await query.answer()
        return
    if not is_admin(query.from_user.id):
        await query.answer("无权限", show_alert=True)
        return
    await query.answer()
    parts = (query.data or "").split(":")
    if len(parts) != 2:
        return
    try:
        src_msg_id = int(parts[1])
    except ValueError:
        return
    # 先不消费磁力：加入成功才 pop，失败时磁力保留、恢复认领键盘，
    # 管理员可再点一次，不用重新发（新5）
    magnet = _pending_get(query.message.chat_id, src_msg_id)
    if not magnet:
        await query.edit_message_text("❌ 磁力已失效，请重新发送。")
        return
    await query.edit_message_text("☁️ 正在加入 PikPak（不关联求片）…")
    name = _magnet_display_name(magnet)
    loop = asyncio.get_running_loop()
    ok, result = await loop.run_in_executor(
        _sync_executor, pikpak_client.add_offline_task, magnet, name)
    if ok:
        _pending_pop(query.message.chat_id, src_msg_id)
        # 登记手动任务：PikPak 下完 / 入库后私聊通知管理员，不发求片群。
        db.add_manual_task(result, name, _extract_code_from_name(name),
                           query.message.chat_id)
        log.info("manual magnet task %s registered: %s", result, name[:80])
        await query.message.reply_text(
            f"☁️ 已加入 PikPak 离线下载（不关联求片）\n"
            f"🧲 {_esc(name[:80])}\n"
            f"任务：<code>{_esc(result)}</code>\n"
            f"下载完成 / 入库后会私聊通知",
            parse_mode=ParseMode.HTML)
    else:
        rows = db.list_by_status(db.ACTIVE_STATUSES + ("failed",))
        text, kb = _dl_pick_keyboard(rows, 0, src_msg_id)
        await query.edit_message_text(
            f"❌ 加入 PikPak 失败（不关联求片）：{_esc(str(result)[:120])}\n\n{text}",
            parse_mode=ParseMode.HTML, reply_markup=kb)


def start_download(app: Application, rid: int, magnets: list,
                   notify_chat_id: int | None = None,
                   auto: bool = False, cover_path: str | None = None):
    """启动下载任务；已有任务会被取消并替换。

    magnets: 磁力 dict 列表（已按中字优先/体积排序），依次尝试直到成功。
    手动单磁力传 [{"magnet": magnet, "label": "..."}]。
    cover_path: 求片时下载的封面，worker 发唯一群通知时用，用完即删。
    """
    old = _download_tasks.pop(rid, None)
    if old and not old.done():
        old.cancel()
    task = asyncio.create_task(
        _download_worker(app, rid, magnets, notify_chat_id, auto, cover_path))
    _download_tasks[rid] = task

    def _on_done(t, rid=rid):
        # 只清理仍指向本任务的引用：旧任务被取消后触发回调时，
        # 若已有新任务替换，绝不能把新任务的引用 pop 掉。
        if _download_tasks.get(rid) is t:
            _download_tasks.pop(rid, None)

    task.add_done_callback(_on_done)
    return task


def _magnet_info(m: dict) -> tuple[str, str]:
    """从磁力 dict 取 (magnet链接, 显示标签)。"""
    if "magnet" in m:  # 手动单磁力
        return m["magnet"], m.get("label", "")
    link = jdb.magnet_link(m)
    cnsub = "中字" if m.get("cnsub") else "无字幕"
    return link, f"{m.get('name') or ''} [{cnsub}·{jdb.format_size(m.get('size'))}]"


def _is_current_worker(rid: int) -> bool:
    """本 worker 是否仍是该 rid 的当前下载任务。

    start_download 替换旧任务时只 cancel（异步生效）：旧 worker 在下一次
    await 之前仍会继续跑，抢先回写 task_id/状态、发群通知，覆盖新 worker
    的结果（旧任务全试失败还会把新任务已排队的成功状态写回 failed）。
    一旦不再是当前任务，旧 worker 一律不再回写数据库、不再发群通知。
    """
    return _download_tasks.get(rid) is asyncio.current_task()


async def _pikpak_worker(app: Application, rid: int, magnets: list,
                         notify_chat_id: int | None, auto: bool,
                         cover_path: str | None = None):
    """PikPak 离线下载：取最优磁力 → 加入 PikPak → 发唯一的群通知。"""
    req = db.get_request(rid)
    if not req:
        _cleanup_cover(cover_path)
        return
    if not _is_current_worker(rid):
        _cleanup_cover(cover_path)
        return

    async def _notify_admin(text: str):
        if notify_chat_id:
            try:
                await app.bot.send_message(chat_id=notify_chat_id, text=text,
                                           parse_mode=ParseMode.HTML)
            except Exception:
                pass

    async def _report(title_emoji: str, status_line: str):
        """发本求片唯一的群通知（含封面），并缓存 cover file_id 供复用。"""
        file_id = await send_report(app, req, f"求片报告 #{rid}", title_emoji,
                                    status_line, cover_path)
        if file_id:
            db.set_cover_file_id(rid, file_id)
        _cleanup_cover(cover_path)

    if not magnets:
        await _report("⏳", "⏳ 状态：暂无磁力，已登记等自动重试")
        return

    loop = asyncio.get_running_loop()
    tried_any = False
    last_error = ""
    last_magnet = ""
    for m in magnets:
        magnet, label = _magnet_info(m)
        if not magnet:
            continue
        tried_any = True
        last_magnet = magnet
        ok, result = await loop.run_in_executor(_sync_executor, pikpak_client.add_offline_task, magnet, req["code"])
        if ok:
            if not _is_current_worker(rid):
                _cleanup_cover(cover_path)
                return
            if not db.try_update_status(rid, "pikpak_queued",
                                        db.ACTIVE_STATUSES + ("failed",),
                                        magnet=magnet, pikpak_task_id=result):
                # 求片刚被撤回/取消：PikPak 任务已加入但不再回写状态，
                # 免得把 cancelled 复活（任务留在云端，管理员可手动删）
                log.info("#%d cancelled while adding to pikpak, task %s orphaned",
                         rid, result)
                _cleanup_cover(cover_path)
                return
            log.info("#%d pikpak task %s: %s", rid, result, req["code"])
            await _report("☁️",
                          "☁️ 状态：已加入 PikPak 离线下载\n"
                          f"🧲 {_esc(label[:80])}\n"
                          "用 /progress 查看进度")
            await _notify_admin(f"☁️ #{rid} <code>{_esc(req['code'])}</code> 已加入 PikPak 离线")
            return
        last_error = result or ""
        log.warning("#%d magnet failed, trying next: %s", rid, last_error[:120])

    if not tried_any:
        if _is_current_worker(rid) and db.try_update_status(
                rid, "failed", db.ACTIVE_STATUSES + ("failed",)):
            await _report("❌", "❌ 状态：无可用磁力")
            await _notify_followers(
                app, req,
                f"❌ 你同求的 <code>{_esc(req['code'])}</code>（#{rid}）暂无磁力源求片失败，"
                "如还想要可以重新 /q 求片。")
        else:
            _cleanup_cover(cover_path)
        return
    if _is_current_worker(rid) and db.try_update_status(
            rid, "failed", db.ACTIVE_STATUSES + ("failed",), magnet=last_magnet):
        await _report("❌", f"❌ 状态：加入 PikPak 失败：{_esc(last_error[:120])}")
        await _notify_admin(f"❌ <b>#{rid}</b> 加入 PikPak 失败：{_esc(last_error[:120])}")
        await _notify_followers(
            app, req,
            f"❌ 你同求的 <code>{_esc(req['code'])}</code>（#{rid}）加入 PikPak 失败，"
            "如还想要可以重新 /q 求片。")
    else:
        _cleanup_cover(cover_path)


def _cleanup_cover(cover_path: str | None):
    if cover_path:
        shutil.rmtree(os.path.dirname(cover_path), ignore_errors=True)


# 旧 aria2 下载流程已停用（改走 PikPak），保留空壳兼容
async def _download_worker(app: Application, rid: int, magnets: list,
                           notify_chat_id: int | None, auto: bool,
                           cover_path: str | None = None):
    await _pikpak_worker(app, rid, magnets, notify_chat_id, auto, cover_path)


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """取消求片：/cancel <id或番号>。

    管理员可取消任意未完结求片；普通用户只能撤自己 pending（还没进
    PikPak）的求片，撤回退实际扣的子弹、当日次数恢复。
    pending 状态取消（不管谁取消）都退子弹给求片人；已进 PikPak 的
    取消不退（云端任务已在跑）。老记录 cost 为 0，不退也不承诺。
    """
    if not ctx.args:
        await update.message.reply_text(
            "用法：<code>/cancel id或番号</code>\n"
            "普通用户只能撤自己还没进 PikPak 的求片（/my 里看 id），"
            "撤回退子弹、当日次数恢复。",
            parse_mode=ParseMode.HTML)
        return
    req = _find_request(ctx.args[0])
    if not req:
        await update.message.reply_text(f"❌ 没找到 {_esc(ctx.args[0])} 的未完结求片。",
                                        parse_mode=ParseMode.HTML)
        return
    rid = req["id"]
    admin = is_admin(update.effective_user.id)
    if not admin:
        if req["user_id"] != update.effective_user.id:
            await update.message.reply_text(
                "❌ 这不是你的求片，只能撤自己的（/my 里看自己的求片 id）。",
                parse_mode=ParseMode.HTML)
            return
        if req["status"] != "pending":
            await update.message.reply_text(
                f"❌ #{rid} <code>{_esc(req['code'])}</code> 已在处理中"
                f"（{_esc(req['status'])}），不能自助撤回，有问题找管理员。",
                parse_mode=ParseMode.HTML)
            return
    # 原子翻转：普通用户只允许 pending→cancelled，防 worker 刚把状态
    # 翻成 pikpak_queued 还撤成功误退款；管理员允许任意未完结状态。
    allowed = db.ACTIVE_STATUSES if admin else ("pending",)
    if not db.try_update_status(rid, "cancelled", allowed):
        await update.message.reply_text(
            f"❌ #{rid} <code>{_esc(req['code'])}</code> 状态刚变了，没撤成，"
            "用 /my 看一下最新状态。",
            parse_mode=ParseMode.HTML)
        return
    # 取消进行中的任务
    task = _download_tasks.pop(rid, None)
    if task and not task.done():
        task.cancel()
    # 退子弹：只退 pending 时取消的，退实际扣费（cost 字段）
    refund_note = ""
    cost = int(req.get("cost") or 0)
    if req["status"] == "pending" and cost > 0:
        ok, res = await asyncio.get_running_loop().run_in_executor(
            _sync_executor, bbboss_client.refund_bullets,
            req["user_id"], cost, f"req-{rid}-refund")
        if ok:
            refund_note = f"已退 {cost} 子弹（余额 {res}），当日次数已恢复。"
            if admin and req["user_id"] != update.effective_user.id:
                try:
                    await ctx.application.bot.send_message(
                        chat_id=req["user_id"],
                        text=(f"🚫 你的求片 #{rid} <code>{_esc(req['code'])}</code> "
                              f"已被管理员取消，{refund_note}"),
                        parse_mode=ParseMode.HTML)
                except Exception:
                    pass
        else:
            log.warning("refund %d bullets to %s for #%d failed: %s",
                        cost, req["user_id"], rid, res)
            refund_note = (f"⚠️ 应退 {cost} 子弹但退款失败（{_esc(str(res))}），"
                           "请联系管理员补退。")
    await _notify_followers(
        ctx.application, req,
        f"🚫 你同求的 <code>{_esc(req['code'])}</code>（#{rid}）已被撤回/取消，"
        "如还想要可以重新 /q 求片。")
    pikpak_note = "（PikPak 里的离线任务需手动删除）" \
        if req["status"] in ("pikpak_queued", "pikpak_done") else ""
    await update.message.reply_text(
        f"🚫 #{rid} <code>{_esc(req['code'])}</code> 已取消。{refund_note}{pikpak_note}",
        parse_mode=ParseMode.HTML)


async def cmd_retry(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """管理员重试：/retry <id或番号>，重新触发自动下载。"""
    if not is_admin(update.effective_user.id) or not ctx.args:
        await update.message.reply_text("用法：<code>/retry id或番号</code>",
                                        parse_mode=ParseMode.HTML)
        return
    req = _find_request(ctx.args[0])
    if not req or req["status"] not in ("pending", "failed"):
        await update.message.reply_text("❌ 没找到可重试的求片（仅 pending/failed 可重试）。",
                                        parse_mode=ParseMode.HTML)
        return
    rid = req["id"]
    if rid in _download_tasks:
        await update.message.reply_text(f"⏳ #{rid} 正在 PikPak 离线中，无需重试。",
                                        parse_mode=ParseMode.HTML)
        return
    thinking = await update.message.reply_text(f"🔍 正在找 <code>{_esc(req['code'])}</code> 的磁力…",
                                               parse_mode=ParseMode.HTML)
    try:
        result = await fetch_movie(req["code"])
    except jdb.JavDBError as e:
        log.warning("fetch failed: javdb %s", e.kind)
        await thinking.edit_text(_JAVDB_DOWN_TEXT[e.kind], parse_mode=ParseMode.HTML)
        await _alert_javdb_down(ctx.application.bot, e.kind)
        return
    magnets = (result or {}).get("magnets") or []
    if not magnets:
        await thinking.edit_text(f"❌ #{rid} 暂无磁力源。", parse_mode=ParseMode.HTML)
        return
    await thinking.delete()
    start_download(ctx.application, rid, magnets, auto=True,
                   notify_chat_id=update.effective_chat.id)
    await update.message.reply_text(
        f"🔄 #{rid} <code>{_esc(req['code'])}</code> 已重新加入 PikPak。",
        parse_mode=ParseMode.HTML)


async def cmd_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or not ctx.args:
        return
    try:
        rid = int(ctx.args[0])
    except ValueError:
        return
    req = db.get_request(rid)
    if not req:
        await update.message.reply_text("❌ 没有这个求片。")
        return
    db.update_status(rid, "fulfilled")
    note = ""
    if _parse_replace_old(req) and req.get("replace_state") == "awaiting_new":
        # 替换求片手动标入库：旧片源还没删，标记待手动处理别丢尾巴
        db.update_replace_state(rid, "manual")
        note = "\n🔁 这是替换片源，旧片源尚未删除，请手动删除旧条目/文件。"
    await _notify_followers(
        ctx.application, req,
        f"🎊 你同求的 <code>{_esc(req['code'])}</code> 已入库，请刷新 Emby 观看！")
    await update.message.reply_text(f"✅ #{rid} 已手动标记入库。{note}")


# ---------- pending 定期重试找磁力 ----------
# 受理时没找到磁力的求片停在 pending。以前只有用户重复 /q 同番号或
# 管理员 /retry 才会重新找磁力，没人管就永远挂着。现在每
# PENDING_RETRY_HOURS 小时自动遍历 pending 重找；老记录降频：
# 7 天内每轮都找，7-30 天每天最多一次，30 天以上每 3 天一次。
# 不自动删/取消，找不到继续 pending 且不通知用户（防刷屏）。
# 扣费：受理登记时已按规则扣过（免费的 cost=0），重试找到磁力
# 不再扣费，避免重复扣。
_pending_retry_running = False


def _retry_due(req: dict, now: float) -> bool:
    age_days = (now - (req.get("created_at") or now)) / 86400
    last = req.get("last_retry_at") or 0
    if age_days <= 7:
        return True
    if age_days <= 30:
        return now - last >= 86400
    return now - last >= 3 * 86400


async def retry_pending_once(app: Application, force: bool = False) -> dict:
    """跑一轮 pending 重试，返回 {checked, found, still, skipped}。"""
    global _pending_retry_running
    stats = {"checked": 0, "found": 0, "still": 0, "skipped": 0, "busy": False}
    if _pending_retry_running:
        log.info("pending retry deferred: another round is running")
        stats["busy"] = True
        return stats
    if not config.AUTO_DOWNLOAD:
        return stats
    _pending_retry_running = True
    try:
        now = time.time()
        for req in db.list_by_status(("pending",)):
            rid, code = req["id"], req["code"]
            if rid in _download_tasks:
                stats["skipped"] += 1
                continue
            if not force and not _retry_due(req, now):
                stats["skipped"] += 1
                continue
            stats["checked"] += 1
            db.mark_retry(rid)
            # 已入库就别再下：原子翻 fulfilled + 通知（与入库检查同口径）。
            # 替换片源的旧片本就在库，不能据此判入库——新片判定归入库检查。
            if _parse_replace_old(req):
                in_lib = False
            else:
                try:
                    in_lib, _ = await asyncio.get_running_loop().run_in_executor(
                        _sync_executor, emby_client.is_in_library, code)
                except Exception:
                    in_lib = False
            if in_lib:
                async with _check_lock:
                    fulfilled = db.try_fulfill(rid)
                if fulfilled:
                    stats["found"] += 1
                    await send_report(app, req, "自动入库报告", "🎊",
                                      "✅ 状态：已存入媒体库，请刷新观看")
                    await _notify_followers(
                        app, req,
                        f"🎊 你同求的 <code>{_esc(code)}</code> 已入库，"
                        "请刷新 Emby 观看！")
                    log.info("pending retry #%d %s already in library", rid, code)
                continue
            try:
                result = await fetch_movie(code)
            except Exception as e:
                log.warning("pending retry #%d %s fetch failed: %s", rid, code, e)
                stats["still"] += 1
                continue
            magnets = (result or {}).get("magnets") or []
            if not magnets:
                stats["still"] += 1
                log.info("pending retry #%d %s: still no magnet", rid, code)
                continue
            # 找到磁力：同番号锁内复查状态，防与实时 /q、撤回、取消竞态；
            # 已被撤回/取消/已有下载任务在跑就不重复启动。
            started = False
            async with _request_lock(code):
                cur = db.get_request(rid)
                if cur and cur["status"] == "pending" and rid not in _download_tasks:
                    start_download(app, rid, magnets, auto=True,
                                   notify_chat_id=cur["user_id"])
                    started = True
            if started:
                stats["found"] += 1
                log.info("pending retry #%d %s: magnet found, queued", rid, code)
                await _notify_followers(
                    app, req,
                    f"🧲 你同求的 <code>{_esc(code)}</code>（#{rid}）已找到磁力，"
                    "加入 PikPak 离线下载，入库后会通知你。")
            else:
                stats["skipped"] += 1
            await asyncio.sleep(2)  # 别把上游源打太密
    finally:
        _pending_retry_running = False
    log.info("pending retry round done: %s", stats)
    return stats


async def pending_retry_loop(app: Application):
    await asyncio.sleep(120)  # 启动后等 2 分钟先跑一轮（老 pending 不用再等一周期）
    while True:
        try:
            await retry_pending_once(app)
        except Exception:
            log.exception("pending retry loop error")
        await asyncio.sleep(max(0.5, config.PENDING_RETRY_HOURS) * 3600)


async def cmd_retry_pending(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """管理员手动触发一轮 pending 重试：/retry_pending（无视降频）。"""
    if not is_admin(update.effective_user.id):
        return
    msg = await update.message.reply_text("🔍 正在重试全部 pending 求片找磁力…")
    stats = await retry_pending_once(ctx.application, force=True)
    if stats.get("busy"):
        await msg.edit_text("⏳ 上一轮 pending 重试还在跑，等它跑完再试。")
        return
    await msg.edit_text(
        f"✅ pending 重试完成：查 {stats['checked']} 部，"
        f"找到磁力/已入库 {stats['found']} 部，仍无磁力 {stats['still']} 部，"
        f"跳过 {stats['skipped']} 部。")


# ---------- 定时检查入库 ----------
_check_lock = asyncio.Lock()

# 同步网络调用（翻译 / Emby / bb_boss / PikPak 的 urllib 部分）统一走这个池，
# 不再挤默认 executor（2 核机器默认只有 6 个线程，大量并发 /s 会排队）。
_sync_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="bot-sync")

_request_locks: dict[str, asyncio.Lock] = {}
_request_locks_guard = asyncio.Lock()
_request_lock_users: dict[str, int] = {}


@contextlib.asynccontextmanager
async def _key_lock(key: str):
    """按 key 互斥的锁：引用计数归零时删除锁，避免 key 种类无界增长。"""
    async with _request_locks_guard:
        lock = _request_locks.setdefault(key, asyncio.Lock())
        _request_lock_users[key] = _request_lock_users.get(key, 0) + 1
    try:
        async with lock:
            yield
    finally:
        async with _request_locks_guard:
            left = _request_lock_users.get(key, 0) - 1
            if left <= 0:
                _request_lock_users.pop(key, None)
                _request_locks.pop(key, None)
            else:
                _request_lock_users[key] = left


@contextlib.asynccontextmanager
async def _request_lock(code: str):
    """同番号互斥锁：防止两人同时求同一番号双双通过查重、重复扣费。

    只包复查/扣费/插入这段临界区，fetch_movie 等慢操作在锁外，
    不会把所有求片串行化。引用计数归零时删除锁，避免番号种类
    无界增长。
    """
    async with _key_lock(f"code:{code}"):
        yield


@contextlib.asynccontextmanager
async def _user_lock(user_id: int):
    """同用户互斥锁：串行化该用户的额度复查+入库+扣费。

    只靠同番号锁不够：同一用户并发求不同番号时，各走各的番号锁，
    锁外的免费额度/每日上限复查会双双通过，免费额度就被磨穿。
    用户锁只串行化同一用户，不同用户仍可并行；与同番号锁嵌套时
    一律用户锁在外、番号锁在内，避免死锁。
    """
    async with _key_lock(f"user:{user_id}"):
        yield


async def _send_manual_admin(app: Application, chat_id: int, text: str):
    """给管理员私聊发手动磁力通知；失败静默（不影响状态机）。"""
    if not chat_id:
        return
    try:
        await app.bot.send_message(chat_id=chat_id, text=text,
                                   parse_mode=ParseMode.HTML)
    except Exception:
        pass


async def check_manual_once(app: Application):
    """检查一次手动磁力（不关联求片）的完成 / 入库，只私聊通知管理员。

    有番号：PikPak 下完后等 Emby 入库再通知（与求片自动入库报告同款）；
    无番号：无法追踪 Emby 入库，PikPak 下完即通知。
    状态翻转与通知用 try_manual_transition 保证单次（与 try_fulfill 同款）。
    """
    rows = db.list_manual_tasks(("queued", "downloaded"))
    loop = asyncio.get_running_loop()
    for r in rows:
        task_id = r["pikpak_task_id"]
        ok, task = await loop.run_in_executor(_sync_executor, pikpak_client.get_task, task_id)
        if not ok:
            continue  # 瞬态失败（token/网络），下轮再查
        phase = task.get("phase", "")
        live_name = task.get("file_name", "") or task.get("name", "") or r["name"]
        if phase == "PHASE_TYPE_ERROR":
            if db.try_manual_transition(task_id, "failed", ("queued", "downloaded")):
                await _send_manual_admin(
                    app, r["admin_chat_id"],
                    f"❌ 手动磁力失败：{_esc(live_name[:80])}\n"
                    f"任务：<code>{_esc(task_id)}</code>")
            continue
        if phase != "PHASE_TYPE_COMPLETE":
            await asyncio.sleep(2)
            continue
        code = (r["code"] or "").strip()
        if not code:
            if db.try_manual_transition(task_id, "done", ("queued", "downloaded")):
                await _send_manual_admin(
                    app, r["admin_chat_id"],
                    f"✅ 手动磁力已下完（在 PikPak 求片文件夹）：{_esc(live_name[:80])}")
            continue
        in_lib, _lib_name = await loop.run_in_executor(
            _sync_executor, emby_client.is_in_library, code)
        if in_lib:
            if db.try_manual_transition(task_id, "fulfilled", ("queued", "downloaded")):
                await _send_manual_admin(
                    app, r["admin_chat_id"],
                    f"🎊 手动磁力已入库：{_esc(live_name[:80])}\n"
                    f"✅ 状态：已存入媒体库，请刷新观看")
        elif r["status"] == "queued":
            db.try_manual_transition(task_id, "downloaded", ("queued",))
        await asyncio.sleep(2)


# 入库检查进行中标志：webhook 的 30 秒去重挡不住一次长检查期间叠加的
# 并发检查（Emby 挂时一轮可能跑几十分钟）。检查跑着时新触发的不直接
# 丢掉，而是记一笔、当前这轮跑完后补跑一轮，否则 webhook 触发的入库
# 通知最多晚一个检查周期（30 分钟）。
_check_library_running = False
_check_library_pending = False



async def _check_replace_once(app: Application, r: dict, old_items: list[dict]):
    """替换片源入库判定：新片进求片库后翻 fulfilled 并删旧。

    新条目出现 → API 删旧条目并复查，删不掉记 delete_pending 每轮重试
    + 通知管理员；新旧合并成同一条目多版本 → 不删条目（会连新片一起
    删），记 manual 并通知管理员手动删旧文件。没看到新片源就继续等。
    """
    items = await asyncio.get_running_loop().run_in_executor(
        _sync_executor, emby_client.find_in_library, r["code"],
        config.EMBY_REQUEST_LIBRARY_ID)
    verdict = emby_client.classify_replace(items, old_items)
    if verdict == "none":
        return
    async with _check_lock:
        fulfilled = db.try_fulfill(r["id"])
    if not fulfilled:
        return
    if verdict == "new_item":
        deleted, failed = await asyncio.get_running_loop().run_in_executor(
            _sync_executor, _delete_old_items, old_items)
        if failed and _readonly_delete_failed(failed):
            # FYMS 媒体挂载只读：API 删条目要连文件一起删、必 500，
            # 重试无用，直接记 manual 请管理员删旧文件后扫库清理条目。
            db.update_replace_state(r["id"], "manual")
            status_line = ("✅ 状态：新片源已入库，旧文件由宿主机自动清理"
                           "（FYMS 挂载只读，API 删不掉）")
            await _notify_admins(
                app, f"⚠️ 替换片源 #{r['id']} <code>{_esc(r['code'])}</code> "
                     f"新片已入库，但旧条目删除失败（FYMS 媒体挂载只读，"
                     f"重试无用）：\n"
                     + "\n".join(_esc(f) for f in failed)
                     + "\n已转宿主机自动清理（删旧文件+扫库），"
                       "失败会再通知。旧文件：\n"
                     + "\n".join(f"<code>{_esc(p)}</code>"
                                 for p in _old_item_paths(old_items)))
        elif failed:
            db.update_replace_state(r["id"], "delete_pending")
            status_line = ("✅ 状态：新片源已入库，旧片源删除失败，"
                           "已通知管理员处理（会自动重试）")
            await _notify_admins(
                app, f"⚠️ 替换片源 #{r['id']} <code>{_esc(r['code'])}</code> "
                     f"新片已入库，但旧条目删除失败：\n"
                     + "\n".join(_esc(f) for f in failed)
                     + "\n每轮入库检查会自动重试，也可手动删除。")
        else:
            db.update_replace_state(r["id"], "done")
            status_line = f"✅ 状态：新片源已入库，旧片源已删除（{deleted} 个条目），请刷新观看"
    else:  # merged
        db.update_replace_state(r["id"], "manual")
        old_paths = _old_item_paths(old_items)
        status_line = "✅ 状态：新片源已入库（与旧片合并为同一条目），旧文件由宿主机自动清理"
        await _notify_admins(
            app, f"⚠️ 替换片源 #{r['id']} <code>{_esc(r['code'])}</code> "
                 "新片与旧片合并成同一条目多版本，bot 不能删条目"
                 "（会连新片一起删），已转宿主机自动删旧文件，失败会再通知：\n"
                 + "\n".join(f"<code>{_esc(p)}</code>" for p in old_paths))
    await send_report(app, r, "自动入库报告", "🎊", status_line)
    await _notify_followers(
        app, r,
        f"🎊 你同求的 <code>{_esc(r['code'])}</code> 已入库，请刷新 Emby 观看！")
    log.info("replace request #%d fulfilled (%s): %s", r["id"], verdict, r["code"])


async def check_library_once(app: Application):
    """检查一次入库，有入库的发群通知（定时任务和 webhook 共用）。

    用 try_fulfill 做原子状态变更：并发的检查任务里只有一个能真正把
    状态翻成 fulfilled 并发通知，杜绝重复入库通知。
    锁只包 try_fulfill 这一句，Emby 查询/发通知/sleep 都在锁外，
    不再让一次检查长时间占着锁、把 webhook 触发的检查挡在外面。
    另有进行中标志：一次检查还没跑完时，新触发的检查记一笔、跑完后
    补跑一轮，不叠加也不丢（打磨 16）。
    """
    global _check_library_running, _check_library_pending
    if _check_library_running:
        # 检查进行中：记一笔，当前这轮跑完后补跑一轮，别直接丢掉
        _check_library_pending = True
        log.info("check_library_once deferred: another check is running")
        return
    _check_library_running = True
    try:
        rows = db.list_by_status()
        for r in rows:
            old_items = _parse_replace_old(r)
            if old_items:
                # 替换片源：旧片本就在求片库，不能用普通在库判定，
                # 必须等新条目/新媒体源出现才算新片入库，然后删旧。
                await _check_replace_once(app, r, old_items)
                await asyncio.sleep(2)
                continue
            in_lib, lib_name = await asyncio.get_running_loop().run_in_executor(
                _sync_executor, emby_client.is_in_library, r["code"])
            if in_lib:
                async with _check_lock:
                    fulfilled = db.try_fulfill(r["id"])
                if fulfilled:
                    await send_report(app, r, "自动入库报告", "🎊",
                                      "✅ 状态：已存入媒体库，请刷新观看")
                    await _notify_followers(
                        app, r,
                        f"🎊 你同求的 <code>{_esc(r['code'])}</code> 已入库，"
                        "请刷新 Emby 观看！")
                    log.info("request #%d fulfilled: %s", r["id"], r["code"])
            await asyncio.sleep(2)
        # 删旧失败待重试的替换求片：每轮再试删，成功后通知管理员+求片人
        for r in db.list_replace_delete_pending():
            old_items = _parse_replace_old(r)
            deleted, failed = await asyncio.get_running_loop().run_in_executor(
                _sync_executor, _delete_old_items, old_items)
            if failed and _readonly_delete_failed(failed):
                # 只读挂载重试多少次都删不掉：转 manual 通知管理员删旧
                # 文件，别留在 delete_pending 里每轮静默失败。
                if not db.update_replace_state_if(
                        r["id"], "manual", ("delete_pending",)):
                    continue  # 宿主机已清理完，别改回 manual
                log.warning("replace #%d delete old readonly, manual: %s",
                            r["id"], failed)
                await _notify_admins(
                    app, f"⚠️ 替换片源 #{r['id']} <code>{_esc(r['code'])}</code> "
                         f"旧条目删除失败（FYMS 媒体挂载只读，重试无用），"
                         f"已转宿主机自动清理，失败会再通知。旧文件：\n"
                         + "\n".join(f"<code>{_esc(p)}</code>"
                                     for p in _old_item_paths(old_items)))
            elif failed:
                log.warning("replace #%d delete old retry failed: %s",
                            r["id"], failed)
            if not failed:
                if not db.update_replace_state_if(
                        r["id"], "done", ("delete_pending",)):
                    continue
                await _notify_admins(
                    app, f"🔁 替换片源 #{r['id']} <code>{_esc(r['code'])}</code> "
                         f"旧片源已删除（{deleted} 个条目）。")
                try:
                    await app.bot.send_message(
                        chat_id=r["user_id"],
                        text=f"🔁 <code>{_esc(r['code'])}</code> 替换完成："
                             "新片源已入库，旧片源已删除。",
                        parse_mode=ParseMode.HTML)
                except Exception:
                    pass
            await asyncio.sleep(2)
        # 手动磁力（不关联求片）同轮检查：只私聊通知管理员，不发群。
        await check_manual_once(app)
    finally:
        _check_library_running = False
        if _check_library_pending:
            # 检查期间又有触发被记下来了：补跑一轮，别让入库通知晚一个周期
            _check_library_pending = False
            asyncio.create_task(check_library_once(app))


async def check_library_loop(app: Application):
    await asyncio.sleep(60)  # 启动后等 1 分钟再开始
    while True:
        try:
            _pending_prune()  # 顺手清理过期的待认领磁力
            await check_library_once(app)
        except Exception:
            log.exception("check loop error")
        await asyncio.sleep(config.CHECK_INTERVAL_MIN * 60)


# ---------- Emby webhook（即时入库通知） ----------
_webhook_last_check = 0.0


async def _emby_webhook_handler(request):
    """Emby webhook 插件 POST 到这里，library.new 时立即检查入库。"""
    bot_app = request.app["bot_app"]
    # WEBHOOK_TOKEN 必填：未配置一律拒绝，绝不无鉴权放行（8080 是公网口）。
    # compare_digest 常量时间比较；先 encode 成 bytes，非 ASCII token
    # 也不会抛 TypeError 变 500。
    if not config.WEBHOOK_TOKEN:
        log.error("WEBHOOK_TOKEN 未配置，拒绝 webhook 请求")
        return web.Response(status=500, text="WEBHOOK_TOKEN not configured")
    if not hmac.compare_digest(
            request.query.get("token", "").encode("utf-8"),
            config.WEBHOOK_TOKEN.encode("utf-8")):
        return web.Response(status=403, text="forbidden")
    try:
        data = await request.json()
    except Exception:
        data = {}
    event = str(data.get("Event") or data.get("event") or "")
    log.info("emby webhook event: %s", event)
    # 只认精确的 library.new；30 秒内重复触发合并为一次，
    # 防止 Emby 连发多条时反复跑全量查询。空 event 不再触发。
    if event.lower() == "library.new":
        global _webhook_last_check
        now = time.time()
        if now - _webhook_last_check >= 30:
            _webhook_last_check = now
            asyncio.create_task(check_library_once(bot_app))
    return web.Response(text="ok")


# ---------- 替换片源宿主机清理接口 ----------
# FYMS /data 只读挂载，bot API 删不掉旧文件；144 宿主机 rclone 挂载
# 可写，由宿主机脚本轮询这里拿 manual/delete_pending 单、删旧文件+
# 扫库后回报。鉴权用 WEBHOOK_TOKEN 做 HMAC 签名（密钥不走明文 HTTP）：
# sig = HMAC_SHA256(token, f"{ts}\n{method}\n{path}\n{body}")，
# ts 与服务器时间差 >300 秒拒绝防重放。

def _replace_sig_ok(request, body: bytes) -> bool:
    if not config.WEBHOOK_TOKEN:
        return False
    ts = request.headers.get("X-Replace-Ts", "")
    sig = request.headers.get("X-Replace-Sig", "")
    try:
        if abs(time.time() - int(ts)) > 300:
            return False
    except ValueError:
        return False
    msg = f"{ts}\n{request.method}\n{request.path}\n".encode() + body
    expect = hmac.new(config.WEBHOOK_TOKEN.encode(), msg,
                      hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expect)


async def _replace_pending_handler(request):
    if not _replace_sig_ok(request, b""):
        return web.Response(status=403, text="forbidden")
    jobs = []
    for r in db.list_replace_cleanup_pending():
        jobs.append({"id": r["id"], "code": r["code"],
                     "replace_state": r["replace_state"],
                     "old_items": _parse_replace_old(r)})
    return web.json_response({"jobs": jobs})


async def _replace_result_handler(request):
    body = await request.read()
    if not _replace_sig_ok(request, body):
        return web.Response(status=403, text="forbidden")
    try:
        data = json.loads(body or b"{}")
        rid = int(data["id"])
        ok = bool(data["ok"])
    except Exception:
        return web.Response(status=400, text="bad request")
    detail = str(data.get("detail") or "")[:500]
    req = db.get_request(rid)
    if not req or req.get("replace_state") not in ("manual", "delete_pending"):
        return web.json_response({"ignored": True})
    bot_app = request.app["bot_app"]
    if ok:
        db.update_replace_state(rid, "done")
        await _notify_admins(
            bot_app, f"🔁 替换片源 #{rid} <code>{_esc(req['code'])}</code> "
                     f"旧片源已由宿主机自动删除。{_esc(detail)}")
        try:
            await bot_app.bot.send_message(
                chat_id=req["user_id"],
                text=f"🔁 <code>{_esc(req['code'])}</code> 替换完成："
                     "新片源已入库，旧片源已删除。",
                parse_mode=ParseMode.HTML)
        except Exception:
            pass
    else:
        log.warning("replace #%d host cleanup failed: %s", rid, detail)
        await _notify_admins(
            bot_app, f"⚠️ 替换片源 #{rid} <code>{_esc(req['code'])}</code> "
                     f"宿主机自动删旧失败，需手动处理：{_esc(detail)}")
    return web.json_response({"ok": True})


async def _start_webhook_server(bot_app: Application):
    if web is None:
        log.warning("aiohttp not installed, emby webhook disabled")
        return
    aapp = web.Application()
    aapp["bot_app"] = bot_app
    aapp.router.add_post("/emby-webhook", _emby_webhook_handler)
    aapp.router.add_get("/replace-pending", _replace_pending_handler)
    aapp.router.add_post("/replace-result", _replace_result_handler)
    runner = web.AppRunner(aapp, access_log=None)  # 关 access log：webhook URL 带 token，不能进 journal
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", config.WEBHOOK_PORT).start()
    log.info("emby webhook listening on :%d/emby-webhook", config.WEBHOOK_PORT)


async def _post_init(app: Application):
    # 启动时恢复：旧 aria2 流程已停用，downloading/uploading 遗留状态退回 pending；
    # pikpak_queued 的任务在 PikPak 云端继续，不用管，/progress 可查。
    for r in db.list_by_status(("downloading", "uploading")):
        db.update_status(r["id"], "pending")
        log.info("reset stale %s #%d to pending (aria2 retired)", r["code"], r["id"])
    n_pikpak = len(db.list_by_status(("pikpak_queued",)))
    if n_pikpak:
        log.info("%d pikpak_queued task(s) continue in cloud", n_pikpak)
    # 手动磁力终态记录清理：90 天前的 fulfilled/done/failed 只占地方（新7）
    try:
        n_clean = db.delete_old_manual_tasks(90)
    except Exception as e:
        log.warning("clean old manual tasks failed: %s", e)
    else:
        if n_clean:
            log.info("cleaned %d old manual tasks", n_clean)
    # 左下角命令菜单：默认用户 + 管理员专属
    user_cmds = [
        BotCommand("start", "开始使用"),
        BotCommand("help", "帮助说明"),
        BotCommand("s", "搜番：简介/封面/磁力"),
        BotCommand("q", "求片"),
        BotCommand("my", "我的求片"),
    ]
    admin_cmds = user_cmds + [
        BotCommand("pending", "查看未完结求片"),
        BotCommand("progress", "查看下载进度"),
        BotCommand("retry", "重试下载（id或番号）"),
        BotCommand("retry_pending", "重试全部pending找磁力"),
        BotCommand("cancel", "取消求片（id或番号）"),
        BotCommand("done", "手动标记入库"),
        BotCommand("stats", "求片统计"),
    ]
    try:
        await app.bot.set_my_commands(user_cmds, scope=BotCommandScopeDefault())
        for admin_id in config.ADMIN_IDS:
            await app.bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(admin_id))
    except Exception as e:
        log.warning("set commands failed: %s", e)
    asyncio.create_task(check_library_loop(app))
    asyncio.create_task(pending_retry_loop(app))
    asyncio.create_task(_start_webhook_server(app))


def main():
    if not config.BOT_TOKEN:
        raise SystemExit("请设置 BOT_TOKEN")
    db.init_db()
    os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
    app = Application.builder().token(config.BOT_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("s", cmd_search))
    app.add_handler(CommandHandler("q", cmd_request))
    app.add_handler(CommandHandler("my", cmd_my))
    app.add_handler(CommandHandler("pending", cmd_pending))
    app.add_handler(CommandHandler("progress", cmd_progress))
    app.add_handler(CommandHandler("retry", cmd_retry))
    app.add_handler(CommandHandler("retry_pending", cmd_retry_pending))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("done", cmd_done))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CallbackQueryHandler(dl_pick, pattern=r"^dl:"))
    app.add_handler(CallbackQueryHandler(dl_page_callback, pattern=r"^dlpg:"))
    app.add_handler(CallbackQueryHandler(dl_no_link_callback, pattern=r"^dlno:"))
    app.add_handler(CallbackQueryHandler(pick_candidate, pattern=r"^pick:"))
    app.add_handler(CallbackQueryHandler(magnet_choice_callback, pattern=r"^mq:"))
    app.add_handler(CallbackQueryHandler(replace_choice_callback, pattern=r"^rp:"))
    app.add_handler(CallbackQueryHandler(panel_callback, pattern=r"^qp:"))
    app.add_handler(CallbackQueryHandler(my_page_callback, pattern=r"^my:"))
    app.add_handler(MessageHandler(filters.PHOTO, photo_search))
    app.add_handler(InlineQueryHandler(inline_search))
    # 私聊磁力 / 私聊裸番号（放最后，避免抢命令）
    app.add_handler(MessageHandler(filters.TEXT & filters.ChatType.PRIVATE & ~filters.COMMAND,
                                   magnet_or_code))
    log.info("emby request bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


async def magnet_or_code(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """私聊文本分流：磁力→管理员下载；裸番号→求片。"""
    text = (update.message.text or "").strip()
    if MAGNET_RE.search(text):
        await magnet_handler(update, ctx)
        return
    if CODE_RE.match(text):
        await bare_code_handler(update, ctx)


if __name__ == "__main__":
    main()
