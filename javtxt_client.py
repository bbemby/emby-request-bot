"""javtxt 中文详情补全：中文标题 / 中文简介 / 日文简介 / 演员 / 片商。

javtxt.com 限流较严：进程内串行 + 2 秒间隔；按番号精确匹配。
失败返回 None（不抛异常，不影响求片流程）。
"""
import asyncio
import html
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from config import config
import netutil

log = logging.getLogger(__name__)

HOSTS = ("https://javtxt.com", "https://javtxt.net", "https://javtxt.org")
INTERVAL = 2.0
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

_COMMENT = re.compile(r"<!--.*?-->", re.S)
_TAG = re.compile(r"<[^>]+>")
_DIV_EDGE = re.compile(r"<div\b[^>]*>|</div>", re.I)
_CARD = re.compile(r'<a[^>]*class="[^"]*\bwork\b[^"]*"[^>]*href="/v/(\d+)"[^>]*>(.*?)</a>', re.S | re.I)
_WORK_ID = re.compile(r'<h4 class="work-id"[^>]*>(.*?)</h4>', re.S | re.I)
_H1_JP = re.compile(r'<h1[^>]*class="[^"]*\btext-jp\b[^"]*"[^>]*>(.*?)</h1>', re.S | re.I)
_H2_ZH = re.compile(r'<h2[^>]*class="[^"]*\btext-zh\b[^"]*"[^>]*>(.*?)</h2>', re.S | re.I)
_P_JP = re.compile(r'<p[^>]*class="[^"]*\btext-jp\b[^"]*"[^>]*>(.*?)</p>', re.S | re.I)
_ACTRESS = re.compile(
    r'<a[^>]*class="[^"]*\bactress\b[^"]*"[^>]*href="/actress/(\d+)"[^>]*>(.*?)</a>', re.S | re.I)
_DL_ACTRESS = re.compile(r'<dl[^>]*class="[^"]*\bdl-actress\b[^"]*"[^>]*>(.*?)</dl>', re.S | re.I)
_BREADCRUMB = re.compile(r'<nav[^>]*class="[^"]*\bbreadcrumb\b[^"]*"[^>]*>(.*?)</nav>', re.S | re.I)
_STUDIO = re.compile(r'<li[^>]*>\s*<a[^>]*href="/studio/\d+"[^>]*>(.*?)</a>', re.S | re.I)
_BLOCK_MARKERS = ("just a moment", "attention required", "are you a robot",
                  "verify you are human", "cf-challenge", "g-recaptcha")

_lock = threading.Lock()
_last = [0.0]


def _clean(value) -> str:
    text = _TAG.sub(" ", str(value or ""))
    text = html.unescape(text)
    text = text.replace("\u200b", "").replace("\ufeff", "").replace("\u200c", "")
    return re.sub(r"\s+", " ", text).strip()


def _first(m) -> str:
    return m.group(1) if m else ""


def _div_block(text: str, opener: str) -> str:
    start = text.find(opener)
    if start < 0:
        return ""
    depth, pos = 0, start
    while True:
        edge = _DIV_EDGE.search(text, pos)
        if not edge:
            return text[start:]
        if edge.group(0).lower().startswith("</"):
            depth -= 1
            if depth <= 0:
                return text[start:edge.end()]
        else:
            depth += 1
        pos = edge.end()


def _norm(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", str(s or "")).upper()


def _variants(code: str) -> list[str]:
    text = str(code or "").strip()
    compact = re.sub(r"[^0-9A-Za-z]", "", text)
    digits = re.sub(r"\D", "", text)
    prefix = re.sub(r"\d+$", "", compact)
    out = []
    for item in (text, compact, f"{prefix}-{digits}" if prefix and digits else ""):
        if item and item not in out:
            out.append(item)
    return out


def _fetch(url: str, timeout: int = 20) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": _UA,
        "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, netutil.read_capped(resp).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        try:
            body = netutil.read_capped(e).decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return e.code, body


def _is_blocked(status: int, body: str) -> bool:
    if status in (403, 429, 503):
        return True
    head = (body or "")[:4000].lower()
    return any(mk in head for mk in _BLOCK_MARKERS)


def _parse_search(body: str) -> list[dict]:
    clean = _COMMENT.sub("", body or "")
    cards = []
    for m in _CARD.finditer(clean):
        card = m.group(2)
        cards.append({
            "id": m.group(1),
            "url": f"/v/{m.group(1)}",
            "number": _clean(_first(_WORK_ID.search(card))),
        })
    return cards


def _parse_detail(body: str) -> dict:
    clean = _COMMENT.sub("", body or "")
    intro = _div_block(clean, '<div class="intro">')
    info = _div_block(clean, '<div class="info">')
    scope = intro or info or clean
    plot_jp = _clean(_first(_P_JP.search(scope)))
    zh_block = _div_block(scope, '<div class="text-zh">')
    zh_parts = [_clean(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", zh_block, re.S | re.I)]
    plot_zh = "\n".join(p for p in zh_parts if p)
    actors = []
    dl = _DL_ACTRESS.search(scope)
    if dl:
        for m in _ACTRESS.finditer(dl.group(1)):
            name = _clean(_TAG.sub(" ", m.group(2)))
            if name:
                actors.append(name)
    crumb = _first(_BREADCRUMB.search(clean))
    studio = _clean(_first(_STUDIO.search(crumb))) if crumb else ""
    return {
        "title_jp": _clean(_first(_H1_JP.search(clean))),
        "title_zh": _clean(_first(_H2_ZH.search(clean))),
        "plot_jp": plot_jp,
        "plot_zh": plot_zh,
        "zh_is_machine": "机翻" in zh_block,
        "actors": actors,
        "studio": studio,
    }


def lookup(code: str) -> dict | None:
    """按番号查 javtxt，返回中文标题/简介等；失败或没收录返回 None。"""
    target = _norm(code)
    if not target:
        return None
    with _lock:
        for host in HOSTS:
            hit = None
            for variant in _variants(code):
                wait = INTERVAL - (time.time() - _last[0])
                if wait > 0:
                    time.sleep(wait)
                try:
                    status, body = _fetch(
                        f"{host}/search?{urllib.parse.urlencode({'type': 'id', 'q': variant})}")
                except Exception as e:
                    log.warning("javtxt search failed: %s", e)
                    _last[0] = time.time()
                    continue
                _last[0] = time.time()
                if _is_blocked(status, body):
                    log.warning("javtxt blocked (HTTP %s)", status)
                    break
                if status != 200:
                    continue
                for card in _parse_search(body):
                    if _norm(card["number"]) == target:
                        hit = card
                        break
                if hit:
                    break
            if not hit:
                continue
            wait = INTERVAL - (time.time() - _last[0])
            if wait > 0:
                time.sleep(wait)
            try:
                status, body = _fetch(f"{host}{hit['url']}")
            except Exception as e:
                log.warning("javtxt detail failed: %s", e)
                _last[0] = time.time()
                continue
            _last[0] = time.time()
            if _is_blocked(status, body) or status != 200:
                continue
            return _parse_detail(body)
    return None


async def lookup_async(code: str) -> dict | None:
    if not getattr(config, "JAVTXT_ENABLED", True):
        return None
    try:
        return await asyncio.to_thread(lookup, code)
    except Exception as e:
        log.warning("javtxt lookup failed for %s: %s", code, e)
        return None
