"""Sukebei (nyaa.si) 磁力兜底。

JavDB 挂了（token 失效/502）或有片无磁力时，从 sukebei RSS 按番号搜磁力。
无需登录、无验证码，纯 RSS + infoHash 拼 magnet。只做磁力，不做详情
（详情走 123av，见 av123_client.py）。

注意：sukebei 是原始索引站，结果质量参差（标题/字幕靠标题关键词判断，
做种数仅供参考），只作 JavDB 的备胎，不作主源。
"""
import asyncio
import html
import logging
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import netutil

log = logging.getLogger(__name__)

_RSS = "https://sukebei.nyaa.si/?page=rss&q={query}"
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
_NS = {"nyaa": "https://sukebei.nyaa.si/xmlns/nyaa"}
_CN_MARKERS = ("中字", "中文字幕", "中文")


def _norm(s: str) -> str:
    """番号归一化：去分隔符、全大写（SONE-248 与 SONE248 视为同一番号）。"""
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def _parse_size(s: str) -> float:
    """'3.5 GiB' / '800 MiB' → MB（float），解析失败返回 0。"""
    m = re.match(r"([\d.]+)\s*([KMGT])i?B", (s or "").strip(), re.I)
    if not m:
        return 0.0
    try:
        value = float(m.group(1))
    except ValueError:
        return 0.0
    return value * {"K": 1 / 1024, "M": 1,
                    "G": 1024, "T": 1024 * 1024}[m.group(2).upper()]


def _fetch_rss(code: str, timeout: int = 30) -> list[dict]:
    url = _RSS.format(query=urllib.parse.quote(code))
    req = urllib.request.Request(url, headers=_UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = netutil.read_capped(resp)
    except Exception as e:
        log.warning("sukebei rss failed for %s: %s", code, e)
        return []
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        log.warning("sukebei rss parse failed for %s", code)
        return []
    out = []
    for it in root.findall(".//item"):
        title = (it.findtext("title") or "").strip()
        if _norm(code) not in _norm(title):
            continue
        h = (it.findtext("nyaa:infoHash", namespaces=_NS) or "").strip().lower()
        if not h:
            continue
        size = _parse_size(it.findtext("nyaa:size", namespaces=_NS) or "")
        try:
            seeders = int(it.findtext("nyaa:seeders", namespaces=_NS) or 0)
        except ValueError:
            seeders = 0
        cnsub = any(mk in title for mk in _CN_MARKERS)
        out.append({
            "hash": h,
            "name": html.unescape(title),
            "size": size,
            "seeders": seeders,
            "cnsub": cnsub,
            "hd": False,
        })
    # 中字优先，其次做种多，其次体积大
    out.sort(key=lambda m: (m["cnsub"], m["seeders"], m["size"]), reverse=True)
    return out


async def search_magnets(code: str, top_n: int = 3) -> list[dict]:
    """按番号搜 sukebei 磁力，返回 top_n（已按中字/做种/体积排好序）。

    字段与 javdb_client.get_magnets 一致（hash/name/size/cnsub/hd），
    可直接喂给 jdb.magnet_link 与 _pikpak_worker。失败返回 []，不抛异常。
    """
    rows = await asyncio.to_thread(_fetch_rss, code.strip().upper())
    return rows[:top_n]
