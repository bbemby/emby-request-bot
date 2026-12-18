"""JavBus 磁力源（自动过驾考验证）。

javbus.com 对机房 IP 有「年龄确认 + 5 道驾考题」门（/doc/driver-verify）：
答对后下发 dv=1 cookie（1 年有效；实测服务端只校验 cookie 名存在）。
本模块自动答题并缓存 cookie，然后走：
    搜索 /search/<code> → 详情页拿 gid/uc/img → ajax/uncledatoolsbyajax.php 取磁力

返回字段与 javdb_client.get_magnets / sukebei_client.search_magnets 对齐：
hash / name / size(MB) / seeders / cnsub / hd，可直接喂给 jdb.magnet_link 与 _pikpak_worker。
"""
import asyncio
import html
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
import http.cookiejar

from config import config
import netutil

log = logging.getLogger(__name__)

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# ---- 题库：题目关键词 -> 正确选项文本（与 JavInfoApi 里同一份题库） ----
_QUIZ_ANSWERS = [
    ("造成致人轻伤以上或者死亡的交通事故后逃逸", "12分"),
    ("机动车驾驶人逾期不参加审验仍然驾驶机动车的", "200元以上500元以下"),
    ("隐瞒有关情况或提供虚假材料申请机动车驾驶证", "1年"),
    ("申请轻型牵引挂车准驾车型的", "60周岁"),
    ("机动车购买后尚未注册登记", "临时行驶车号牌"),
    ("在考试过程中有贿赂", "1年"),
    ("初次申领机动车驾驶证的", "普通三轮摩托车"),
    ("驾驶机动车行经人行横道", "3分"),
    ("机动车驾驶人户籍迁出原车辆管理所", "迁入地"),
    ("机动车驾驶人在驾驶证有效期满前多长时间申请换证", "90日内"),
    ("机动车驾驶证记载的驾驶人信息发生变化", "30日"),
    ("当事人有以下哪种行为，要承担交通事故全部责任", "故意损坏、伪造现场、毁灭证据"),
    ("驾驶机动车发生交通事故后当事人故意破坏", "全部责任"),
    ("申请人存在以下哪种行为，在一年内不得再次申领", "舞弊"),
    ("超过机动车驾驶证有效期一年以上未换证被注销", "道路交通安全法律、法规和相关知识考试"),
    ("驾驶机动车在高速公路或城市快速路上不按规定车道行驶", "3分"),
    ("机动车驾驶人请他人代为接受交通违法行为处罚和记分", "三，五"),
    ("年龄在70周岁以上的驾驶人", "每1年"),
    ("实习期内驾驶人驾驶机动车上高速公路行驶", "三年以上"),
    ("驾驶机动车在高速公路上倒车", "12分"),
]
_QUIZ_INDEX_FALLBACK = {
    "1": "B", "2": "A", "3": "B", "4": "C", "5": "A",
    "6": "A", "7": "A", "8": "C", "9": "D", "10": "C",
    "11": "C", "12": "C", "13": "A", "14": "B", "15": "B",
    "16": "D", "17": "D", "18": "B", "19": "C", "20": "B",
}

_QUIZ_BLOCK_RE = re.compile(r"<li>\s*<label for=\"answer\">\s*(.*?)</label>\s*</li>", re.S)
_QUIZ_OPTION_RE = re.compile(
    r'name="userAnswers\[(\d+)\]" value="([A-D])">\s*[A-D]\.\s*([^<]+)')
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_MOVIE_BOX_RE = re.compile(r'<a class="movie-box" href="([^"]+)"')
_GID_RE = re.compile(r"var gid\s*=\s*(\d+)")
_UC_RE = re.compile(r"var uc\s*=\s*(\d+)")
_IMG_RE = re.compile(r"var img\s*=\s*'([^']+)'")
_TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
_HASH_RE = re.compile(r"magnet:\?xt=urn:btih:([0-9a-fA-F]{32,40})")
_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*([KMGT]?)B\s*$", re.I)

_lock = threading.Lock()
_state = {"dv": "", "verified": False, "force_solve": False}


def _norm(s: str) -> str:
    return re.sub(r"[^0-9A-Za-z]", "", s or "").upper()


def _strip_tags(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub(" ", s))).strip()


def _load_quiz_overrides() -> list[tuple[str, str]]:
    path = (config.JAVBUS_QUIZ_FILE or "").strip()
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return [(str(k), str(v)) for k, v in data.items() if str(k).strip() and str(v).strip()]
    except Exception as e:
        log.warning("javbus quiz file %s: %s", path, e)
    return []


def _parse_quiz(body: str) -> list[dict]:
    out = []
    for m in _QUIZ_BLOCK_RE.finditer(body):
        block = m.group(1)
        first = _BR_RE.split(block, 1)[0]
        text = _strip_tags(first)
        opts = {}
        index = ""
        for om in _QUIZ_OPTION_RE.finditer(block):
            index = om.group(1)
            opts[om.group(2)] = om.group(3).strip()
        if index and opts and text:
            out.append({"index": index, "text": text, "options": opts})
    return out


def _qnorm(s: str) -> str:
    """题目文本归一化：只去空白（不能像 _norm 那样把中文也删掉）。"""
    return re.sub(r"\s+", "", s or "")


def _answer_for(q: dict, overrides: list[tuple[str, str]]) -> str:
    norm_text = _qnorm(q["text"])
    for key, ans in list(overrides) + _QUIZ_ANSWERS:
        if _qnorm(key) not in norm_text:
            continue
        want = _qnorm(ans)
        for letter, text in q["options"].items():
            if want in _qnorm(text):
                return letter
    return _QUIZ_INDEX_FALLBACK.get(q["index"], "")


def _cookie_value(cj, name: str) -> str:
    for c in cj:
        if c.name == name:
            return c.value
    return ""


def _load_cookie_file() -> str:
    path = (config.JAVBUS_COOKIE_FILE or "").strip()
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as f:
            v = f.read().strip()
        return v or "1"
    except OSError:
        return ""


def _save_cookie_file(value: str) -> None:
    path = (config.JAVBUS_COOKIE_FILE or "").strip()
    if not path:
        return
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value or "1")
        os.chmod(path, 0o600)
    except OSError as e:
        log.warning("javbus save cookie file %s: %s", path, e)


def _build_opener(cookie_header: str = "") -> tuple:
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", _UA),
                         ("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8")]
    if cookie_header:
        # 直接塞进 jar（作用域 https://www.javbus.com）
        from http.cookiejar import Cookie
        c = Cookie(0, "dv", cookie_header, None, False,
                   urllib.parse.urlparse(config.JAVBUS_BASE_URL).hostname, False, False,
                   "/", True, False, None, False, None, None, {})
        cj.set_cookie(c)
    return opener, cj


def _get(opener, url: str, referer: str = "", data: bytes | None = None, timeout: int = 20):
    headers = {}
    if referer:
        headers["Referer"] = referer
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data is not None else "GET")
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, netutil.read_capped(resp).decode("utf-8", errors="replace")


def _looks_like_verify_page(body: str) -> bool:
    return "driver-verify" in (body or "")[:20000]


def _invalidate_verified() -> None:
    """dv cookie 疑似失效时清状态，下次查询重新答题（只清一次，避免反复答题）。"""
    with _lock:
        if _state["verified"]:
            _state["dv"], _state["verified"] = "", False
            _state["force_solve"] = True  # 别再从配置/文件读回失效的旧 cookie
            log.warning("javbus: dv cookie suspected invalid, will re-verify next time")


def _solve_quiz(opener, cj, base: str, deadline: float = 0) -> bool:
    verify_url = f"{base}/doc/driver-verify?referer=" + urllib.parse.quote(base + "/", safe="")
    _get(opener, verify_url)
    _get(opener, verify_url, data=urllib.parse.urlencode({"Submit": "確認"}).encode())
    overrides = _load_quiz_overrides()
    quiz_url = f"{base}/doc/driver-verify.php?referer=" + urllib.parse.quote(base + "/", safe="")
    for _ in range(4):
        if deadline and time.time() > deadline:
            log.warning("javbus quiz deadline exceeded")
            return False
        try:
            _, body = _get(opener, verify_url)
        except Exception as e:
            log.warning("javbus quiz page failed: %s", e)
            return False
        qs = _parse_quiz(body)
        if not qs:
            log.warning("javbus: no quiz questions found")
            return False
        form = {"submit": "question"}
        ok = True
        for q in qs:
            letter = _answer_for(q, overrides)
            if not letter:
                log.warning("javbus: unknown quiz question: %s", q["text"])
                ok = False
                break
            form[f"userAnswers[{q['index']}]"] = letter
        if not ok:
            continue  # 刷新拿另一组题
        try:
            _get(opener, quiz_url, data=urllib.parse.urlencode(form).encode())
        except Exception as e:
            log.warning("javbus quiz submit failed: %s", e)
            return False
        if _cookie_value(cj, "dv"):
            return True
    return False


_solve_lock = threading.Lock()


def _ensure_verified() -> tuple:
    """返回 (opener, cj)。没有 dv cookie 就自动答题拿一个。

    答题在独立锁内串行（防并发重复答题），但不占 _state 锁；
    已验证的查询不被答题阻塞。答题有总时限，超时放弃本轮。
    """
    with _lock:
        if _state["verified"] and _state["dv"]:
            return _build_opener(_state["dv"])
    base = (config.JAVBUS_BASE_URL or "https://www.javbus.com").rstrip("/")
    with _lock:
        force = _state.get("force_solve")
    dv = "" if force else ((config.JAVBUS_DV_COOKIE or "").strip() or _load_cookie_file())
    if dv:
        with _lock:
            _state["dv"], _state["verified"] = dv, True
        return _build_opener(dv)
    with _solve_lock:
        # 等锁期间可能已有别的线程答完
        with _lock:
            if _state["verified"] and _state["dv"]:
                return _build_opener(_state["dv"])
        opener, cj = _build_opener("")
        deadline = time.time() + 90
        if _solve_quiz(opener, cj, base, deadline=deadline):
            dv = _cookie_value(cj, "dv")
            with _lock:
                _state["dv"], _state["verified"] = dv, True
                _state["force_solve"] = False
            _save_cookie_file(dv)
            return opener, cj
    raise RuntimeError("javbus: failed to pass driver verification")


def _parse_size_mb(text: str) -> float:
    m = _SIZE_RE.match((text or "").strip())
    if not m:
        return 0.0
    try:
        value = float(m.group(1))
    except ValueError:
        return 0.0
    return value * {"": 1 / 1048576, "K": 1 / 1024, "M": 1,
                    "G": 1024, "T": 1048576}.get(m.group(2).upper(), 0.0)


def _parse_magnet_rows(body: str) -> list[dict]:
    out = []
    seen = set()
    for chunk in body.split("<tr")[1:]:
        if "magnet:?xt=urn:btih:" not in chunk:
            continue
        hm = _HASH_RE.search(chunk)
        if not hm:
            continue
        h = hm.group(1).lower()
        if h in seen:
            continue
        seen.add(h)
        tds = _TD_RE.findall(chunk)
        name = _strip_tags(tds[0]) if len(tds) >= 1 else ""
        size_txt = _strip_tags(tds[1]) if len(tds) >= 2 else ""
        date = _strip_tags(tds[2]) if len(tds) >= 3 else ""
        out.append({
            "hash": h,
            "name": name,
            "size": _parse_size_mb(size_txt),
            "seeders": 0,
            "cnsub": False,          # JavBus 没有中字标签
            "hd": "高清" in chunk,
            "date": date,
            "source": "javbus",
        })
    return out


def _find_detail_url(opener, base: str, code: str) -> str:
    """搜索页 → 详情页 URL（只认番号精确匹配）。找不到返回空串。"""
    try:
        _, body = _get(opener, f"{base}/search/{urllib.parse.quote(code)}", referer=base + "/")
    except Exception as e:
        log.warning("javbus search failed for %s: %s", code, e)
        return ""
    if _looks_like_verify_page(body):
        _invalidate_verified()
        return ""
    target = _norm(code)
    for m in _MOVIE_BOX_RE.finditer(body):
        href = html.unescape(m.group(1))
        if href.startswith("/"):
            href = base + href
        slug = href.rstrip("/").rsplit("/", 1)[-1]
        if _norm(slug) == target:
            return href
    # 无精确匹配就返回空走下一源，绝不拿第一条凑数（会下错片）
    return ""


def _search_sync(code: str, top_n: int) -> list[dict]:
    base = (config.JAVBUS_BASE_URL or "https://www.javbus.com").rstrip("/")
    opener, _ = _ensure_verified()
    detail_url = _find_detail_url(opener, base, code)
    if not detail_url:
        return []
    try:
        _, detail = _get(opener, detail_url, referer=base + "/")
    except Exception as e:
        log.warning("javbus detail failed for %s: %s", code, e)
        return []
    gid_m, uc_m, img_m = _GID_RE.search(detail), _UC_RE.search(detail), _IMG_RE.search(detail)
    if not gid_m:
        log.warning("javbus: gid not found for %s", code)
        return []
    gid = gid_m.group(1)
    uc = uc_m.group(1) if uc_m else "0"
    img = img_m.group(1) if img_m else ""
    ajax = (f"{base}/ajax/uncledatoolsbyajax.php?gid={gid}&lang=zh"
            f"&img={urllib.parse.quote(img, safe='')}"
            f"&uc={uc}&floor={int(time.time() * 1000) % 1000 + 100}")
    try:
        _, mag_body = _get(opener, ajax, referer=detail_url)
    except Exception as e:
        log.warning("javbus magnets ajax failed for %s: %s", code, e)
        return []
    items = _parse_magnet_rows(mag_body)
    # 单磁力体积上限 30GB：防几十 GB 的 4K/合集版吃 PikPak 配额；
    # 全部超限时保留最小的一条，不至于无磁力可用
    capped = [m for m in items if 0 < (m.get("size") or 0) <= 30 * 1024]
    if capped:
        items = capped
    elif items:
        items = [min(items, key=lambda m: m.get("size") or float("inf"))]
    # 高清优先、其次体积大
    items.sort(key=lambda m: (bool(m.get("hd")), m.get("size") or 0), reverse=True)
    return items[:top_n] if top_n else items


async def search_magnets(code: str, top_n: int = 3) -> list[dict]:
    """按番号搜 JavBus 磁力，返回 top_n（高清优先/体积大在前）。失败返回 []。"""
    if not getattr(config, "JAVBUS_ENABLED", True):
        return []
    try:
        return await asyncio.to_thread(_search_sync, code.strip().upper(), top_n)
    except Exception as e:
        log.warning("javbus search_magnets failed for %s: %s", code, e)
        return []


# ---- 详情（元数据） ---------------------------------------------------------

_HEADER_RE = re.compile(r'<span class="header">([^<]+):</span>\s*([^<]+)')
_GENRE_RE = re.compile(r'<span class="genre">\s*<label>.*?<a[^>]*>([^<]+)</a>', re.S)
_ACTRESS_RE = re.compile(r'<a class="avatar-box"[^>]*>.*?<span>([^<]+)</span>', re.S)
_SAMPLE_RE = re.compile(r'<a class="sample-box" href="([^"]+)"')
_H3_RE = re.compile(r"<h3>(.*?)</h3>", re.S)
_TITLE_TAG_RE = re.compile(r"<title>(.*?)</title>", re.S)


def _parse_detail_page(page: str, code: str, base: str) -> dict | None:
    title = ""
    m = _H3_RE.search(page)
    if m:
        title = _strip_tags(m.group(1))
        title = re.sub(r"^\s*[A-Za-z0-9_-]+\s+", "", title).strip()
    if not title:
        m = _TITLE_TAG_RE.search(page)
        if m:
            title = _strip_tags(m.group(1))
            title = re.sub(r"\s*-\s*JavBus\s*$", "", title).strip()
    if not title:
        return None
    def _header_value(*labels: str) -> str:
        for label in labels:
            m = re.search(r'<span class="header">' + re.escape(label) + r':</span>\s*(.*?)</p>', page, re.S)
            if not m:
                continue
            raw = m.group(1)
            a = re.search(r"<a[^>]*>(.*?)</a>", raw, re.S)
            val = _strip_tags(a.group(1) if a else raw)
            if val:
                return val
        return ""

    date = _header_value("發行日期", "发行日期")
    dur_txt = _header_value("長度", "长度")
    dm = re.search(r"(\d+)", dur_txt)
    duration = int(dm.group(1)) if dm else None
    director = _header_value("導演", "导演")
    maker = _header_value("製作商", "制作商")
    label = _header_value("發行商", "发行商")
    series = _header_value("系列")
    genres = [html.unescape(g).strip() for g in _GENRE_RE.findall(page) if g.strip()]
    actresses = [html.unescape(a).strip() for a in _ACTRESS_RE.findall(page) if a.strip()]
    cover = ""
    im = _IMG_RE.search(page)
    if im:
        cover = im.group(1)
        if cover.startswith("/"):
            cover = base + cover
    if not cover:
        cm = re.search(r'<img[^>]+src="(/pics/cover/[^"]+)"', page)
        if cm:
            cover = base + cm.group(1)
    samples = [html.unescape(u) for u in _SAMPLE_RE.findall(page)]
    return {
        "id": code.lower(),
        "number": code.upper(),
        "title": title,
        "cover_url": cover,
        "summary": "",
        "tags": [{"name": g} for g in genres],
        "maker_name": maker,
        "label_name": label,
        "series_name": series,
        "director": director,
        "release_date": date,
        "duration": duration,
        "actors": [{"name": a} for a in actresses],
        "samples": samples,
        "source": "javbus",
    }


def _detail_sync(code: str) -> dict | None:
    base = (config.JAVBUS_BASE_URL or "https://www.javbus.com").rstrip("/")
    opener, _ = _ensure_verified()
    detail_url = _find_detail_url(opener, base, code)
    if not detail_url:
        return None
    try:
        _, page = _get(opener, detail_url, referer=base + "/")
    except Exception as e:
        log.warning("javbus detail page failed for %s: %s", code, e)
        return None
    return _parse_detail_page(page, code, base)


async def get_detail(code: str) -> dict | None:
    """按番号取 JavBus 详情（日文标题/日期/时长/导演/片商/系列/类别/女优/封面/样品图）。"""
    if not getattr(config, "JAVBUS_ENABLED", True):
        return None
    try:
        return await asyncio.to_thread(_detail_sync, code.strip().upper())
    except Exception as e:
        log.warning("javbus get_detail failed for %s: %s", code, e)
        return None


def fetch_cover(url: str) -> bytes:
    """下载 JavBus 图床的封面图（需要 dv cookie + Referer，否则 403）。"""
    if not netutil.cover_url_allowed(url):
        raise ValueError(f"cover url not allowed: {url[:80]}")
    base = (config.JAVBUS_BASE_URL or "https://www.javbus.com").rstrip("/")
    opener, _ = _ensure_verified()
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Referer": base + "/"})
    with opener.open(req, timeout=30) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if ctype and not ctype.startswith("image/"):
            raise ValueError(f"cover content-type not image: {ctype[:40]}")
        return netutil.read_capped(resp, netutil.MAX_COVER_BYTES)
