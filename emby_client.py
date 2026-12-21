"""Emby 入库检查。"""
import json
import logging
import re
import time
import urllib.parse
import urllib.request

from config import config
import netutil

log = logging.getLogger(__name__)

# 已知需要补数字前缀的番号系列：请求 GANA-2535，库里是 200GANA-2535
# 200 系是业余番号的通用编目惯例（不只 GANA），见 _code_variants 的通用规则；
# 这里只放不符合 200 惯例的特殊映射（如 MIUM -> 300MIUM）。
_PREFIX_MAP = {"MIUM": "300MIUM"}


def _code_variants(code: str) -> list[str]:
    """生成番号的搜索变体。

    Emby 的 SearchTerm 不是子串匹配：搜 GANA-2535 找不到 200GANA-2535，
    所以把去前缀 / 补前缀的变体都试一遍。
    """
    code = code.strip().upper()
    variants = [code]
    # 去数字前缀：200GANA-2535 -> GANA-2535
    m = re.match(r"^(\d+)([A-Z]+-\d+)$", code)
    if m and m.group(2) not in variants:
        variants.append(m.group(2))
    # 补数字前缀：GANA-2535 -> 200GANA-2535
    m = re.match(r"^([A-Z]+)-(\d+)$", code)
    if m:
        full = _PREFIX_MAP.get(m.group(1), f"200{m.group(1)}")
        full = f"{full}-{m.group(2)}"
        if full not in variants:
            variants.append(full)
    return variants


# "不在库"的负缓存：定时+webhook 双通道会短时间重复查同一番号，
# 60 秒内的重复查询直接返回上次的"不在库"，不再打 Emby（打磨 17）。
_NEG_CACHE_TTL = 60
_neg_cache: dict[str, float] = {}


def _fetch_items(variant: str, parent_id: str = "") -> list[dict]:
    """按番号变体搜 Movie，返回原始 Items；parent_id 非空时只搜该库。"""
    params = {
        "SearchTerm": variant,
        "Recursive": "true",
        "IncludeItemTypes": "Movie",
        "Fields": "Path,MediaSources",
        "limit": 10,
    }
    if parent_id:
        params["ParentId"] = parent_id
    url = f"{config.EMBY_URL}/emby/Items?{urllib.parse.urlencode(params)}"
    # api_key 走 X-Emby-Token 头，不进 URL（URL 会落 FYMS/反代日志）
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "X-Emby-Token": config.EMBY_API_KEY})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(netutil.read_capped(resp).decode("utf-8"))
    return data.get("Items") or []


def _item_brief(it: dict) -> dict:
    sources = [str(m.get("Path") or "") for m in (it.get("MediaSources") or [])]
    return {
        "id": str(it.get("Id") or ""),
        "name": str(it.get("Name") or ""),
        "path": str(it.get("Path") or ""),
        "sources": [s for s in sources if s],
    }


def find_in_library(code: str, parent_id: str = "") -> list[dict]:
    """查番号在库中的条目（parent_id 非空时只查该库）。

    返回 [{id, name, path, sources}]，按条目 id 去重；
    标题包含任一番号变体才算命中，避免误杀。
    """
    code = code.strip().upper()
    if not code or not config.EMBY_URL or not config.EMBY_API_KEY:
        return []
    found: dict[str, dict] = {}
    for variant in _code_variants(code):
        try:
            items = _fetch_items(variant, parent_id)
        except Exception as e:
            log.warning("emby check failed for %s: %s", variant, e)
            continue
        for it in items:
            name = str(it.get("Name") or "")
            if variant in name.upper() or code in name.upper():
                brief = _item_brief(it)
                if brief["id"]:
                    found[brief["id"]] = brief
    return list(found.values())


def lookup_code(code: str) -> dict:
    """分库查番号：{request_items: 求片库条目, other_items: 其他库条目}。

    求片库单独按 ParentId 查（全库搜索 limit 有限，可能漏掉求片库那份）；
    其他库 = 全库结果减去求片库条目 id。
    两个库都没命中时写进 _neg_cache（与 is_in_library 共用 60s 负缓存），
    避免重复 /q 同一番号反复打 Emby（每次最多 2×3 个请求）。
    """
    code = code.strip().upper()
    empty = {"request_items": [], "other_items": []}
    if not code:
        return empty
    now = time.time()
    if now - _neg_cache.get(code, 0) < _NEG_CACHE_TTL:
        return empty
    request_items = find_in_library(code, config.EMBY_REQUEST_LIBRARY_ID)
    req_ids = {i["id"] for i in request_items}
    other_items = [i for i in find_in_library(code) if i["id"] not in req_ids]
    if request_items or other_items:
        _neg_cache.pop(code, None)
    else:
        _neg_cache[code] = now
        for k in [k for k, t in _neg_cache.items() if now - t >= _NEG_CACHE_TTL]:
            _neg_cache.pop(k, None)
    return {"request_items": request_items, "other_items": other_items}


def is_in_library(code: str) -> tuple[bool, str]:
    """查番号是否已在 Emby 库。返回 (是否在库, 匹配到的标题)。"""
    code = code.strip().upper()
    if not code or not config.EMBY_URL or not config.EMBY_API_KEY:
        return False, ""
    now = time.time()
    if now - _neg_cache.get(code, 0) < _NEG_CACHE_TTL:
        return False, ""
    items = find_in_library(code)
    if items:
        return True, items[0]["name"]
    _neg_cache[code] = time.time()
    # 顺手清理过期条目，避免字典无界增长
    now = time.time()
    for k in [k for k, t in _neg_cache.items() if now - t >= _NEG_CACHE_TTL]:
        _neg_cache.pop(k, None)
    return False, ""


def classify_replace(items: list[dict], old_items: list[dict]) -> str:
    """替换片源入库判定：新片源是否已进求片库。

    - "new_item"：出现了旧条目之外的新条目 → 可删旧条目
    - "merged"：旧条目多了新媒体源路径（新旧合并成同一条目多版本）
      → 不能删条目（会连新片一起删），只能通知管理员手动删旧文件
    - "none"：还没看到新片源
    """
    old_ids = {str(o.get("id") or "") for o in old_items}
    old_paths = set()
    for o in old_items:
        if o.get("path"):
            old_paths.add(o["path"])
        old_paths.update(o.get("sources") or [])
    for it in items:
        if it["id"] not in old_ids:
            return "new_item"
    for it in items:
        if it["id"] in old_ids:
            paths = set(it.get("sources") or [])
            if it.get("path"):
                paths.add(it["path"])
            if paths - old_paths:
                return "merged"
    return "none"


def item_exists(item_id: str) -> bool | None:
    """条目是否还存在；查询失败返回 None（未知，别当已删）。"""
    if not item_id or not config.EMBY_URL or not config.EMBY_API_KEY:
        return None
    url = f"{config.EMBY_URL}/emby/Items/{urllib.parse.quote(item_id)}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0",
        "X-Emby-Token": config.EMBY_API_KEY})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            netutil.read_capped(resp)
            return True
    except urllib.error.HTTPError as e:
        return False if e.code == 404 else None
    except Exception as e:
        log.warning("emby item_exists failed for %s: %s", item_id, e)
        return None


def is_readonly_delete_error(err: str) -> bool:
    """FYMS 媒体挂载只读时删文件必失败（2026-12-21 实测：容器 /data
    只读挂载，DELETE 条目 500 read-only file system），重试多少次都一样，
    应直接转人工删旧文件，不要留在 delete_pending 里无限重试。"""
    return "read-only file system" in (err or "").lower()


def delete_item(item_id: str) -> tuple[bool, str]:
    """删除 Emby 条目（连同文件）。返回 (是否已确认删除, 错误信息)。

    DELETE 返回成功不算数，必须复查条目确实没了才算删掉；
    复查不到/查不了都按未删除处理，交给管理员手动处理。
    """
    if not item_id or not config.EMBY_URL or not config.EMBY_API_KEY:
        return False, "emby not configured"
    url = f"{config.EMBY_URL}/emby/Items/{urllib.parse.quote(item_id)}"
    req = urllib.request.Request(url, method="DELETE", headers={
        "User-Agent": "Mozilla/5.0",
        "X-Emby-Token": config.EMBY_API_KEY})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            netutil.read_capped(resp)
            status = resp.status
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return True, ""  # 条目已不存在 = 已删掉（重试删旧不再卡在 delete_pending）
        # 带出响应体里的原因（如 read-only file system），只报 HTTP 500
        # 管理员无从判断是暂时故障还是系统性删不掉。
        detail = ""
        try:
            body = netutil.read_capped(e).decode("utf-8", "replace")
            detail = str(json.loads(body).get("message") or "")[:200]
        except Exception:
            detail = ""
        return False, f"HTTP {e.code}: {detail}" if detail else f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)
    if status not in (200, 204):
        return False, f"HTTP {status}"
    exists = item_exists(item_id)
    if exists is False:
        return True, ""
    return False, "delete accepted but item still exists" if exists else "cannot verify deletion"
