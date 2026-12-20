"""配置：全部从环境变量读取。"""
import os


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


class Config:
    # Telegram
    BOT_TOKEN: str = _get("BOT_TOKEN")
    ADMIN_IDS: set[int] = {
        int(x) for x in _get("ADMIN_IDS", "").split(",") if x.strip().isdigit()
    }
    FEEDBACK_GROUP_ID: int = int(_get("FEEDBACK_GROUP_ID", "0") or 0)

    # Emby
    EMBY_URL: str = _get("EMBY_URL").rstrip("/")
    EMBY_API_KEY: str = _get("EMBY_API_KEY")
    # 「群友求片」媒体库：求片命中此库时提供「替换片源」选项，
    # 其他库命中只提示已存在、不提供替换。
    EMBY_REQUEST_LIBRARY_ID: str = _get(
        "EMBY_REQUEST_LIBRARY_ID", "c090ab3a-336d-4470-b612-9741e99c3019")
    EMBY_REQUEST_LIBRARY_NAME: str = _get("EMBY_REQUEST_LIBRARY_NAME", "群友求片")

    # 下载
    JAVDB_BIN: str = _get("JAVDB_BIN", os.path.expanduser("~/bin/javdb"))
    DOWNLOAD_DIR: str = _get("DOWNLOAD_DIR", os.path.expanduser("~/downloads"))

    # 调度
    CHECK_INTERVAL_MIN: int = int(_get("CHECK_INTERVAL_MIN", "30") or 30)
    # pending（暂无磁力）定期重试找磁力的间隔（小时）
    PENDING_RETRY_HOURS: float = float(_get("PENDING_RETRY_HOURS", "6") or 6)

    # 求片规则（bb_boss 联动）：普通用户每天5次、每次20子弹；白名单每天20次、每次10子弹
    REQ_DAILY_NORMAL: int = int(_get("REQ_DAILY_NORMAL", "5") or 5)
    REQ_COST_NORMAL: int = int(_get("REQ_COST_NORMAL", "20") or 20)
    REQ_DAILY_WHITELIST: int = int(_get("REQ_DAILY_WHITELIST", "20") or 20)
    REQ_COST_WHITELIST: int = int(_get("REQ_COST_WHITELIST", "10") or 10)
    REQ_FREE_DAILY: int = int(_get("REQ_FREE_DAILY", "2") or 2)  # 普通用户每天前 N 次免费
    REQ_FREE_DAILY_WHITELIST: int = int(_get("REQ_FREE_DAILY_WHITELIST", "4") or 4)  # 白名单每天前 N 次免费

    # bb_boss 用户系统（Emby 账号校验 + 子弹扣费）
    BBOSS_API_URL: str = _get("BBOSS_API_URL")  # 必填，在 .env 里配，不写死服务器地址
    BBOSS_API_TOKEN: str = _get("BBOSS_API_TOKEN")

    # Emby webhook 接收端口（Emby装webhook插件后POST到 http://服务器:端口/emby-webhook）
    WEBHOOK_PORT: int = int(_get("WEBHOOK_PORT", "8080") or 8080)
    WEBHOOK_TOKEN: str = _get("WEBHOOK_TOKEN", "")  # 可选，?token=xxx 校验

    # JavBus 磁力备用源（自动过驾考验证，拿到 dv cookie）
    JAVBUS_ENABLED: bool = _get("JAVBUS_ENABLED", "true").lower() not in ("0", "false", "no")
    JAVBUS_BASE_URL: str = _get("JAVBUS_BASE_URL", "https://www.javbus.com").rstrip("/")
    JAVBUS_COOKIE_FILE: str = _get("JAVBUS_COOKIE_FILE", "")   # 可选：dv cookie 持久化文件
    JAVBUS_QUIZ_FILE: str = _get("JAVBUS_QUIZ_FILE", "")       # 可选：额外题库 JSON
    JAVBUS_DV_COOKIE: str = _get("JAVBUS_DV_COOKIE", "")       # 可选：直接给 dv cookie（如 1）
    JAVTXT_ENABLED: bool = _get("JAVTXT_ENABLED", "true").lower() not in ("0", "false", "no")  # javtxt 中文标题/简介补全

    # 求片后自动下载（中文优先的最优磁力），默认开
    AUTO_DOWNLOAD: bool = _get("AUTO_DOWNLOAD", "true").lower() not in ("0", "false", "no")

    # PikPak 离线下载（替代 aria2 本地下载）：求片后自动把最优磁力加到 PikPak
    PIKPAK_REFRESH_TOKEN: str = _get("PIKPAK_REFRESH_TOKEN")
    PIKPAK_FOLDER_ID: str = _get("PIKPAK_FOLDER_ID")  # 目标文件夹 ID，空=根目录

    # 磁力元数据获取超时（秒），超时换下一个磁力重试
    META_TIMEOUT: int = int(_get("META_TIMEOUT", "120") or 120)

    # 搜番相关（复用 javdb-ss 逻辑）
    MAGNET_COUNT: int = int(_get("MAGNET_COUNT", "6") or 6)
    RATE_LIMIT_SECONDS: int = int(_get("RATE_LIMIT_SECONDS", "3") or 3)
    CACHE_TTL: int = int(_get("CACHE_TTL", "3600") or 3600)
    TRANS_TARGET: str = _get("TRANS_TARGET", "zh-CN")

    DB_PATH: str = _get("DB_PATH", os.path.expanduser("~/.emby-request-bot.db"))


config = Config()
