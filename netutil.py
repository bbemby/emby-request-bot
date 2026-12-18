"""上游 HTTP 响应安全读取工具。

所有抓上游页面/封面的地方统一走这里：响应限大小（防超大响应打满内存），
封面 URL 只允许 https + 已知图床域名（防 SSRF 打内网）。
"""
import urllib.parse

MAX_PAGE_BYTES = 2 * 1024 * 1024    # 详情/搜索/RSS 页面上限
MAX_COVER_BYTES = 5 * 1024 * 1024   # 封面图上限

# 封面直链允许的域名后缀（JavBus 图床 / 123av icdn）
COVER_HOST_SUFFIXES = ("javbus.com", "123av.me", "123av.com")


def read_capped(resp, limit: int = MAX_PAGE_BYTES) -> bytes:
    """最多读 limit+1 字节，超限抛 ValueError。"""
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"response too large (>{limit} bytes)")
    return data


def cover_url_allowed(url: str) -> bool:
    """封面 URL 白名单：https + 已知图床域名（含子域名）。"""
    try:
        p = urllib.parse.urlparse(url or "")
    except ValueError:
        return False
    if p.scheme != "https" or not p.hostname:
        return False
    host = p.hostname.lower()
    return any(host == s or host.endswith("." + s) for s in COVER_HOST_SUFFIXES)


def is_javbus_cover(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    except ValueError:
        return False
    return host == "javbus.com" or host.endswith(".javbus.com")
