"""123av 详情兜底。

JavDB 挂了（token 失效/502）或没找到时，从 123av 按番号直取详情
（中文标题/封面直链/简介）。免登录、无验证码；123av 没有磁力，
磁力走 sukebei（见 sukebei_client.py）。

详情页形如 https://123av.com/cn/v/sone-248（slug 小写、数字段去前导零）。
"""
import asyncio
import html
import logging
import re
import urllib.error
import urllib.parse
import urllib.request

import netutil

log = logging.getLogger(__name__)

_BASE = "https://123av.com/cn/v/{slug}"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}


def slug_for(code: str) -> str:
    """番号 → 123av slug：小写、数字段去前导零（与 fyms-missing-meta 同法）。"""
    code = code.strip()
    m = re.match(r"^(259LUXU)-0*(\d+)$", code, re.I)
    if m:
        return "259luxu-" + m.group(2)
    m2 = re.match(r"^(.*)-0+(\d+)$", code)
    if m2:
        return (m2.group(1) + "-" + m2.group(2)).lower()
    return code.lower()


def _fetch_page(code: str, timeout: int = 30) -> tuple[str, str] | None:
    """取详情页 HTML，返回 (html, slug)；404 或任何失败都返回 None。

    slug 两种拼法都试：去前导零（sone-248）与原样小写（dass-092，
    2026-12-15 实测 dass-92 是 404、dass-092 才有页）。
    """
    slugs = []
    for s in (slug_for(code), code.strip().lower()):
        if s not in slugs:
            slugs.append(s)
    for slug in slugs:
        url = _BASE.format(slug=urllib.parse.quote(slug, safe=""))
        req = urllib.request.Request(url, headers=_UA)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status == 404:
                    continue
                return netutil.read_capped(resp).decode("utf-8", errors="ignore"), slug
        except urllib.error.HTTPError as e:
            if e.code != 404:
                log.warning("123av fetch failed for %s: HTTP %s", code, e.code)
        except Exception as e:
            log.warning("123av fetch failed for %s: %s", code, e)
    return None


def _parse(page: str, code: str, slug: str) -> dict | None:
    # 标题：<title>SONE-248 — 中文标题 — 123AV</title>，去掉番号前缀与站名后缀
    m = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
    if not m:
        return None
    title_raw = html.unescape(m.group(1)).strip()
    # 标题必须以请求的番号开头（归一化比较），防 slug 猜错拿到别的片
    head = re.split(r"\s*[—–]\s*|\s+-\s+", title_raw, 1)[0]
    if re.sub(r"[^0-9A-Za-z]", "", head).upper() != re.sub(r"[^0-9A-Za-z]", "", code).upper():
        log.warning("123av title code mismatch: want %s got %s", code, head[:40])
        return None
    title = re.sub(r"^\s*[A-Za-z0-9-]+\s*[—\-–]\s*", "", title_raw)
    title = re.sub(r"\s*[—\-–]\s*123AV\s*$", "", title).strip()
    if not title:
        return None
    # 封面：JS 里的 poster=<urlencoded> 直链；兜底找 icdn …/cover.jpg
    cover = ""
    pm = re.search(r"poster=([^\"'&\\]+)", page)
    if pm:
        cover = urllib.parse.unquote(pm.group(1))
    if not cover:
        cm = re.search(r"https://icdn\.123av\.me[^\"'\\ ]*cover\.jpg[^\"'\\ ]*", page)
        if cm:
            cover = cm.group(0)
    # 简介：最长中文段（与 fyms-missing-meta 的 parse_page 同法）
    text = re.sub(r"<script.*?</script>", " ", page, flags=re.S)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S)
    text = re.sub(r"<[^>]+>", "\n", text)
    text = html.unescape(text)
    cands = [l.strip() for l in text.split("\n")
             if len(l.strip()) > 40 and " — " not in l
             and any("\u4e00" <= ch <= "\u9fff" for ch in l.strip())]
    cands.sort(key=len, reverse=True)
    plot = cands[0] if cands else ""
    return {
        "id": slug,
        "number": code.strip().upper(),
        "title": title,
        "cover_url": cover,
        "summary": plot,
        "tags": [],
        "maker_name": "",
        "source": "123av",
    }


async def get_detail(code: str) -> dict | None:
    """按番号取 123av 详情；找不到或失败返回 None。

    返回字段与 javdb detail 对齐（id/number/title/cover_url/summary），
    多一个 source="123av"，供调用方区分封面下载方式与详情页链接。
    """
    code = code.strip().upper()
    got = await asyncio.to_thread(_fetch_page, code)
    if not got:
        return None
    page, slug = got
    return await asyncio.to_thread(_parse, page, code, slug)
