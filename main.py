"""astrbot_plugin_bili — 让她用自己的 B站小号自主学习。
第一阶段（P1）：插件骨架、后台配置页、扫码登录、基础状态管理。
后续阶段在同一个插件里扩展：选题 → 看 → 记 → 说 → 点赞收藏。
"""
from __future__ import annotations
import asyncio
import hmac
import inspect
import json
import os
import random
import re
import secrets
import shutil
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
try:
    import qrcode  # noqa: F401
except Exception:  # 依赖没装时插件也要能加载，自动安装会补上
    qrcode = None
from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent, MessageEventResult
from astrbot.api.message_components import Image, Plain, Record
from astrbot.api.star import Context, Star, register
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.message_event_result import MessageChain
try:
    from astrbot.api.web import request as web_request
except Exception:  # 老版本没有插件 Web 请求代理
    web_request = None
try:
    from .bili_api import BiliAPI
    from .learner import Learner, release_whisper_if_idle, whisper_status
except ImportError:  # pragma: no cover - 兼容非包方式加载
    from bili_api import BiliAPI
    from learner import Learner
PLUGIN_NAME = "astrbot_plugin_bili"
_PANEL_RELOAD_PREFIXES = ("panel_web", "whisper_model", "whisper_device")

# 兴趣模板：面板上选方向就展开成种子词（词 权重）
INTEREST_PRESETS: Dict[str, List[str]] = {
    "动漫": ["本季新番 2.60", "番剧吐槽 2.30", "动画杂谈 2.20", "新番导视 2.20"],
    "影视": ["影视解说 2.50", "悬疑推理 2.00", "影评 2.00"],
    "游戏": ["游戏实况 2.40", "单机测评 2.00", "游戏解说 2.00"],
    "科技": ["数码测评 2.40", "AI 2.40", "开源项目 2.00"],
    "知识": ["科普 2.40", "历史 2.00", "财经解读 2.00"],
    "音乐": ["ACG音乐 2.20", "日语歌 2.20", "音乐现场 2.00"],
    "生活": ["美食 2.00", "萌宠 2.00", "旅行 2.00"],
    "运动": ["健身 2.00", "篮球 2.00", "足球 2.00"],
    "二次元": ["二次元 2.20", "MMD 2.00", "虚拟主播 2.00"],
}

_NUM_TOKEN = r"(?:[0-9０-９]{1,4}|[一二两三四五六七八九十]{1,3})"
_NOTE_INDEX_RE = re.compile(rf"^\s*(?:报告|日报|笔记)?\s*第?\s*({_NUM_TOKEN})\s*条?\s*$")
_NOTE_INDEX_FIND_RE = re.compile(rf"第\s*({_NUM_TOKEN})\s*条")
_REPORT_REF_RE = re.compile(r"(报告|日报|汇报|今日汇总|汇总)")
_RELATIVE_NOTE_REFS = (
    "那条", "那一条", "这条", "这个", "它", "那篇", "刚才那条", "刚刚那条",
    "上面那条", "刚说的", "刚才说的",
)
_REPORT_OVERVIEW_RE = re.compile(r"(最上心|最值得|值得回头看|值得看|回头看|精选|亮点|总结|汇总|概览|小结|主题|兴趣|推荐)")
_QUERY_STOP_RE = re.compile(
    r"(?:帮我|请问|麻烦|聊聊|讲讲|说说|谈谈|查查|查一下|找一下|找找|看一下|看看|关于|"
    r"报告里|报告|日报|笔记里|笔记|视频里|视频|内容|"
    r"是什么|什么意思|讲了什么|说了什么|讲了啥|说了啥|是啥|意思|"
    r"最上心|最值得|值得回头看|回头再看|回头看|精选|亮点|总结|汇总|概览|小结|主题|兴趣|推荐|"
    r"今天|今日|昨天|昨日|那期|这期|某期|那条|这条|那份|这份|一下|哪个|哪些|什么|怎么|为什么|哪条|"
    r"吗|呢|啊|吧|呀|哦|讲|说|看|聊|查|找|问)"
)


def _query_terms(text: str) -> List[str]:
    """从自然语言问法里提取搜索词，去掉「聊聊报告里的…」这类壳，保留标题/关键词。"""
    t = re.sub(
        r"[，。！？?!,.;；:：、\"“”'‘’（）()\[\]【】《》<>]",
        " ",
        str(text or "").lower(),
    )
    terms: List[str] = []
    for chunk in t.split():
        c = _QUERY_STOP_RE.sub("", chunk)
        c = re.sub(r"^(?:是|的|有|在)+|(?:是|的|有|在|吗|呢|啊|吧|呀|哦)+$", "", c)
        c = c.strip("的了吗呢啊吧呀哦 ")
        if len(c) >= 2 and c not in terms:
            terms.append(c)
    return terms


def _parse_note_index(raw: str) -> Optional[int]:
    """把「3」「第 3 条」「第三条」「报告第23条」解析成正整数；不是编号返回 None。"""
    t = str(raw or "").strip().lower().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    t = t.strip(" \t\r\n。.!！?？~～,，;；:：")
    m = _NOTE_INDEX_RE.fullmatch(t)
    if not m:
        return None
    token = m.group(1)
    if token.isdigit():
        n = int(token)
        return n if n > 0 else None
    if token == "十":
        return 10
    digits = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if token.startswith("十"):
        n = 10 + digits.get(token[1:], 0)
    elif "十" in token:
        a, _, b = token.partition("十")
        n = digits.get(a, 0) * 10 + (digits.get(b, 0) if b else 0)
    else:
        n = digits.get(token, 0)
    return n if n > 0 else None


def _extract_note_index(text: str) -> Optional[int]:
    """从一句问法里提取编号：整句能解析就用整句，否则找句中的「第 N 条」。"""
    t = str(text or "").strip()
    if not t:
        return None
    idx = _parse_note_index(t)
    if idx is not None:
        return idx
    norm = t.lower().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    m = _NOTE_INDEX_FIND_RE.search(norm)
    if not m:
        return None
    return _parse_note_index("第" + m.group(1) + "条")


def _parse_tag_to_day(tag: str) -> str:
    tag = str(tag or "").strip()
    if len(tag) == 8 and tag.isdigit():
        try:
            datetime.strptime(tag, "%Y%m%d")
            return tag
        except Exception:
            return ""
    return ""


def _make_day_tag(y: int, m: int, d: int) -> str:
    try:
        return datetime(y, m, d).strftime("%Y%m%d")
    except Exception:
        return ""


def _parse_day_arg(raw: str) -> str:
    """解析单独传入的日期参数，返回 YYYYMMDD；不合法返回空串。"""
    t = re.sub(r"\s+", "", str(raw or ""))
    if not t:
        return ""
    today = datetime.now().date()
    if t in ("今天", "今日"):
        return today.strftime("%Y%m%d")
    if t in ("昨天", "昨日"):
        return (today - timedelta(days=1)).strftime("%Y%m%d")
    if t in ("前天", "前日"):
        return (today - timedelta(days=2)).strftime("%Y%m%d")
    m = re.fullmatch(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})[日号]?", t)
    if m:
        return _make_day_tag(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r"(\d{1,2})月(\d{1,2})[日号]?", t)
    if m:
        return _make_day_tag(today.year, int(m.group(1)), int(m.group(2)))
    m = re.fullmatch(r"(\d{1,2})[-/](\d{1,2})", t)
    if m:
        return _make_day_tag(today.year, int(m.group(1)), int(m.group(2)))
    return _parse_tag_to_day(t)


def _parse_date_expression(text: str) -> str:
    """从一句聊天里提取日期，如「昨天」「12月17日」「2026-12-17」；没有返回空串。"""
    t = re.sub(r"\s+", "", str(text or ""))
    if not t:
        return ""
    today = datetime.now().date()
    if "今天" in t or "今日" in t:
        return today.strftime("%Y%m%d")
    if "昨天" in t or "昨日" in t:
        return (today - timedelta(days=1)).strftime("%Y%m%d")
    if "前天" in t:
        return (today - timedelta(days=2)).strftime("%Y%m%d")
    m = re.search(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})[日号]?", t)
    if m:
        return _make_day_tag(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(\d{1,2})月(\d{1,2})[日号]?", t)
    if m:
        return _make_day_tag(today.year, int(m.group(1)), int(m.group(2)))
    return ""


def _looks_like_report_reference(text: str) -> bool:
    t = str(text or "")
    return bool(_REPORT_REF_RE.search(t))


def _looks_like_note_reference(text: str) -> bool:
    t = str(text or "")
    return "笔记" in t and not _REPORT_REF_RE.search(t)


def _plugin_data_dir() -> Path:
    """AstrBot 规定的插件数据目录：data/plugin_data/<plugin_name>。"""
    try:
        from astrbot.core.star.star_tools import StarTools

        return Path(StarTools.get_data_dir("astrbot_plugin_bili"))
    except Exception:  # 脱离 AstrBot 单独跑测试时
        return Path(__file__).parent / ".data"


def _migrate_legacy(new_dir: Path, legacy: Path, names) -> None:
    """旧版把数据放在插件目录，首次启动搬到数据目录（不覆盖已有文件）。"""
    try:
        new_dir.mkdir(parents=True, exist_ok=True)
        if not legacy.exists() or legacy.resolve() == new_dir.resolve():
            return
        for name in names:
            src, dst = legacy / name, new_dir / name
            if src.exists() and not dst.exists():
                if src.is_dir():
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
    except Exception as exc:
        logger.warning(f"[bili] 旧数据迁移失败：{exc!r}")


DESC = (
    "📺 让她用自己的B站小号自主学习：自己选题、看视频、写笔记、主动分享收获。"
    "支持点赞/收藏（限额）、弹幕热评输入、知识入库、语音汇报。"
)
DEFAULT_ADMIN = ""  # 留空则只认配置里的 admin_ids 或 AstrBot 管理员
DEFAULT_NOTES_DIR = str(_plugin_data_dir() / "notes")
_CMD_RE = re.compile(r"^[/／]?\s*(?:bili|b站)\s*", re.I)

class _FlatConfig(dict):
    """配置文件按分组嵌套存放，插件内部照旧当一层字典用。
    - 读取：self.config.get("runs_per_day") 直接取到分组里的值；
    - 写入：自动写回对应分组，再 save_config() 就落盘；
    - dict(self.config) 得到的是一层扁平字典（给 Learner 用）。
    """

    def __init__(self, raw: dict):
        super().__init__()
        self.raw = raw
        self.group_of: Dict[str, str] = {}
        for gk, gv in raw.items():
            if isinstance(gv, dict):
                for k, v in gv.items():
                    self.group_of[k] = gk
                    dict.__setitem__(self, k, v)
        for k, v in raw.items():
            if not isinstance(v, dict):
                self.group_of.setdefault(k, "")
                dict.setdefault(self, k, v)

    def __setitem__(self, key, value):  # type: ignore[override]
        dict.__setitem__(self, key, value)
        gk = self.group_of.get(key)
        if gk is None:
            return
        if gk:
            self.raw.setdefault(gk, {})[key] = value
        else:
            dict.__setitem__(self.raw, key, value)

    def save_config(self):
        return self.raw.save_config()

@register(PLUGIN_NAME, "CHENHUIJIE", DESC, "1.0.5", "")
class BiliLearningPlugin(Star):
    """B站自主学习插件。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self._raw_config = config
        self.config = _FlatConfig(config)
        self.notes_dir = Path(self.config.get("notes_dir") or DEFAULT_NOTES_DIR)
        if not self.config.get("notes_dir"):
            _migrate_legacy(self.notes_dir, Path(__file__).parent / "notes", ("state.json", "activity.log", "notes"))
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self.cookie_path = Path(str(self.config.get("cookie_path") or "").strip()
                               or (_plugin_data_dir() / "bili-cookie.json"))
        # 兴趣模板：只选了方向、没填种子时，按模板展开成种子
        try:
            if not list(self.config.get("interest_topics") or []) and list(
                self.config.get("interest_presets") or []
            ):
                seeds = self._expand_presets(self.config.get("interest_presets"))
                if seeds:
                    self.config["interest_topics"] = seeds
                    self.config.save_config()
                    logger.info(f"[bili] 已按兴趣模板展开 {len(seeds)} 个种子")
        except Exception as exc:
            logger.warning(f"[bili] 展开兴趣模板失败：{exc!r}")
        self.state_path = self.notes_dir / "state.json"
        self.log_path = self.notes_dir / "activity.log"
        self.qr_path = self.notes_dir / "login_qr.png"
        self.api = BiliAPI(self.cookie_path)
        if self.api.load():
            logger.info(f"[bili] 已载入本地登录态：{self.api.uname or '未知'} ({self.api.mid or '-'})")
        self.state = self._load_state()
        if not self.state.get("panel_token"):
            self.state["panel_token"] = secrets.token_urlsafe(32)
        # 插件实例重建说明重载已经完成；旧实例留下的失败提示不应继续显示。
        self.state.pop("panel_reload_error", None)
        self.state.pop("panel_reload_ts", None)
        # 实例标记：只有最新启动的实例才有权写 state / 跑后台循环
        self._instance_id = uuid.uuid4().hex[:8]
        self._superseded = False
        self.state["_owner"] = self._instance_id
        self.state["_heartbeat"] = time.time()
        try:
            self._migrate_title_blacklist_defaults()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili] 标题黑名单旧默认值迁移失败：{exc!r}")
        # 兴趣算法迁移：首次启动把旧的浮点权重转成 hits/tries/misses（饱和曲线）
        try:
            self._migrate_interest_stats(self.state.setdefault("interests", {}))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili] 兴趣算法迁移失败：{exc!r}")
        try:
            _removed = self._strip_legacy_note_numbers()
            if _removed:
                logger.info(f"[bili] 已清理旧版笔记固定编号：{_removed} 篇")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bili] 清理旧版笔记固定编号失败：{exc!r}")
        self.state.pop("note_seq", None)
        self._save_state(force=True)  # 让 state.json 里的兴趣池和配置保持一致
        self._poll_tasks: set[asyncio.Task] = set()
        self._deps_state = "ok"
        try:
            self._ensure_deps()
        except Exception as _e:  # noqa: BLE001
            logger.warning(f"[bili] 依赖自检失败（不影响使用）: {_e!r}")
        # 三个分享开关：B站私信 / QQ汇报 / 语音（兼容旧键 bili_dm_enabled、voice_report）
        migrated = False
        if "share_dm" not in self.config:
            self.config["share_dm"] = bool(self.config.get("bili_dm_enabled", True))
            migrated = True
        if "share_voice" not in self.config:
            self.config["share_voice"] = bool(self.config.get("voice_report", True))
            migrated = True
        if "share_qq" not in self.config:
            self.config["share_qq"] = True
            migrated = True
        if migrated:
            try:
                self.config.save_config()
            except Exception:
                pass
        logger.info(
            f"[bili] 初始化完成: notes={self.notes_dir} "
            f"登录={'是' if self.api.logged_in else '否'} "
        )
        self._busy = False
        self._loop_task: Optional[asyncio.Task] = None
        if config.get("enabled", True):
            self._loop_task = asyncio.create_task(self._schedule_loop())
        self._whisper_task: Optional[asyncio.Task] = None
        try:
            self._whisper_task = asyncio.create_task(self._whisper_idle_loop())
        except RuntimeError:
            self._whisper_task = None
        self._report_task: Optional[asyncio.Task] = None
        try:
            self._report_task = asyncio.create_task(self._report_loop())
        except RuntimeError:
            self._report_task = None
        self._notes_sig: Optional[tuple] = None
        self._notes_task: Optional[asyncio.Task] = None
        try:
            self._notes_task = asyncio.create_task(self._notes_watch_loop())
        except RuntimeError:
            self._notes_task = None
        try:
            self._register_panel()
        except Exception as exc:  # 老版本没有插件 Web 接口也不该让插件起不来
            logger.warning(f"[bili] 页面接口注册失败: {exc!r}")
        self._panel_web_runner = None
        self._panel_web_task: Optional[asyncio.Task] = None
        if config.get("panel_web_enabled", True):
            try:
                self._panel_web_task = asyncio.create_task(self._start_panel_web())
            except RuntimeError:
                self._panel_web_task = None

    # -------------------------------------------------------------- 独立面板（脱离 AstrBot 后台）
    def _panel_token(self) -> str:
        token = str(self.state.get("panel_token") or "")
        if not token:
            token = secrets.token_urlsafe(32)
            self.state["panel_token"] = token
            self._save_state()
        return token

    def _panel_request_authorized(self, request) -> bool:
        expected = self._panel_token()
        candidates = []
        try:
            auth = str(request.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                candidates.append(auth[7:].strip())
            candidates.append(str(request.query.get("token") or "").strip())
            candidates.append(str(request.cookies.get("bili_panel_token") or "").strip())
        except Exception:
            return False
        return any(
            value and hmac.compare_digest(value, expected)
            for value in candidates
        )

    def _panel_cookie(self, response) -> None:
        try:
            response.set_cookie(
                "bili_panel_token",
                self._panel_token(),
                max_age=180 * 86400,
                httponly=True,
                samesite="Strict",
                path="/",
            )
        except Exception:
            pass

    async def _panel_web_page(self, request):
        from aiohttp import web

        if not self._panel_request_authorized(request):
            return web.Response(
                text="未授权：请在 QQ 里发送 /bili 面板 获取带访问令牌的链接。",
                status=401,
                content_type="text/plain",
                charset="utf-8",
            )
        html_path = Path(__file__).parent / "views" / "panel" / "index.html"
        try:
            html = html_path.read_text(encoding="utf-8")
        except Exception as exc:
            return web.Response(text=f"读不到页面文件：{exc}", status=500)
        response = web.Response(text=html, content_type="text/html", charset="utf-8")
        self._panel_cookie(response)
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    async def _panel_dispatch(self, ep: str = "", **kwargs) -> dict:
        """AstrBot 插件页面的兜底分发：/{plugin}/<ep> -> _panel_<ep>。"""
        name = str(ep or "").strip()
        if not name or name.startswith("_") or "/" in name:
            return {"ok": False, "error": f"未知接口: {name}", "data": {}}
        handler = getattr(self, f"_panel_{name}", None)
        if not callable(handler):
            return {"ok": False, "error": f"未知接口: {name}", "data": {}}
        payload: Dict[str, Any] = {}
        params: Dict[str, Any] = {}
        try:
            from astrbot.api.web import request as _req

            raw_query = getattr(_req, "query", None)
            if raw_query:
                for key in raw_query:
                    try:
                        values = raw_query.getall(key)
                        params[str(key)] = values if len(values) > 1 else values[0]
                    except Exception:
                        params[str(key)] = raw_query.get(key)
            if str(getattr(_req, "method", "") or "").upper() == "POST":
                data = await _req.json({})
                if isinstance(data, dict):
                    payload = data
        except Exception as exc:
            logger.debug(f"[bili] 读取请求体失败: {exc!r}")
        try:
            sig_params = inspect.signature(handler).parameters
            accepts_kwargs = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
            )
            call_kwargs: Dict[str, Any] = {}
            if accepts_kwargs:
                call_kwargs.update(params)
                call_kwargs["payload"] = payload
            else:
                if "payload" in sig_params:
                    call_kwargs["payload"] = payload
                for key in sig_params:
                    if key in params:
                        call_kwargs[key] = params[key]
            out = handler(**call_kwargs)
            if inspect.isawaitable(out):
                out = await out
            return out if isinstance(out, dict) else {"ok": True, "data": out}
        except Exception as exc:
            logger.error(f"[bili] 接口 {name} 出错: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {}}

    async def _panel_web_dispatch(self, request):
        from aiohttp import web

        if not self._panel_request_authorized(request):
            return web.json_response(
                {"status": "error", "message": "未授权", "data": {}},
                status=401,
            )
        ep = str(request.match_info.get("ep") or "").strip()
        handler = getattr(self, f"_panel_{ep}", None)
        if not handler or ep.startswith("web_"):
            return web.json_response({"status": "error", "message": "未知接口", "data": {}}, status=404)
        try:
            kwargs = dict(request.query)
            if request.method == "POST":
                try:
                    body = await request.json()
                except Exception:
                    body = None
                if isinstance(body, dict):
                    kwargs["payload"] = body
            if ep == "reload":
                kwargs["_standalone"] = True
            result = await handler(**kwargs)
        except Exception as exc:
            logger.warning(f"[bili] 独立面板接口 {ep} 出错: {exc!r}")
            result = {"ok": False, "error": str(exc), "data": {}}
        response = web.json_response(
            result if isinstance(result, dict) else {"ok": True, "data": result}
        )
        self._panel_cookie(response)
        return response

    async def _start_panel_web(self) -> None:
        try:
            from aiohttp import web
        except Exception as exc:
            logger.warning(f"[bili] 没有 aiohttp，独立面板没起来: {exc!r}")
            return
        host = "127.0.0.1"
        try:
            port = int(self.config.get("panel_web_port", 4123) or 4123)
        except Exception:
            port = 4123
        app = web.Application()
        app.router.add_get("/", self._panel_web_page)
        app.router.add_get("/api/{ep}", self._panel_web_dispatch)
        app.router.add_post("/api/{ep}", self._panel_web_dispatch)
        try:
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, host, port)
            await site.start()
            self._panel_web_runner = runner
            logger.info(f"[bili] 独立面板已启动：http://{host}:{port}")
        except Exception as exc:
            logger.warning(f"[bili] 独立面板启动失败（端口 {port}）：{exc!r}")

    async def _stop_panel_web(self) -> None:
        runner = getattr(self, "_panel_web_runner", None)
        self._panel_web_runner = None
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                pass

    # ------------------------------------------------------------------ 后台页面接口

    def _panel_interest_rows(self) -> List[Dict[str, Any]]:
        """兴趣池：种子 + 拓展，按权重倒序。"""
        rows: List[Dict[str, Any]] = []
        try:
            seeds: Dict[str, float] = {}
            for word, weight in self._parse_interest_list(
                self.config.get("interest_topics")
            ):
                seeds[str(word)] = float(weight) if weight is not None else 2.0
            pool = dict(self.state.get("interests") or {})
            for word, weight in pool.items():
                rows.append(
                    {
                        "word": word,
                        "weight": round(float(weight or 0), 2),
                        "seed": word in seeds,
                    }
                )
            for word, weight in seeds.items():
                if not any(r["word"] == word for r in rows):
                    rows.append(
                        {"word": word, "weight": round(float(weight or 0), 2), "seed": True}
                    )
            rows.sort(key=lambda r: (-r["weight"], r["word"]))
        except Exception as exc:
            logger.warning(f"[bili] 页面读取兴趣失败: {exc!r}")
        return rows

    def _panel_next_run(self) -> str:
        try:
            plan = self.state.get("plan") or {}
            now = time.time()
            upcoming = [
                float(v)
                for day in plan.values()
                if isinstance(day, dict)
                for k, v in day.items()
                if re.fullmatch(r"w\d+", str(k))
                and isinstance(v, (int, float))
                and float(v) > now
            ]
            if not upcoming:
                return ""
            return datetime.fromtimestamp(min(upcoming)).strftime("%H:%M")
        except Exception:
            return ""

    # ---------------- 面板内扫码登录
    _DEPS = ("qrcode", "httpx", "numpy", "av", "faster_whisper", "Crypto", "bilibili_api", "PIL")

    def _ensure_deps(self) -> None:
        """缺依赖就后台自动 pip 安装（首次装插件后省掉手动点「安装依赖」）。"""
        import importlib.util

        missing = [m for m in self._DEPS if importlib.util.find_spec(m) is None]
        if not missing:
            return
        self._deps_state = "installing"
        logger.info(f"[bili] 缺少依赖：{missing}，开始自动安装（首次约 2-3 分钟）")
        try:
            self._log(f"首次运行：正在自动安装依赖（{', '.join(missing)}），约 2-3 分钟")
        except Exception:
            pass
        import threading

        threading.Thread(target=self._pip_install, args=(missing,), daemon=True).start()

    def _pip_install(self, missing) -> None:
        import subprocess
        import sys

        here = Path(__file__).resolve().parent
        req = here / "requirements.txt"
        cmd = [
            sys.executable, "-m", "pip", "install", "-r", str(req),
            "-i", "https://pypi.tuna.tsinghua.edu.cn/simple",
            "--disable-pip-version-check",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
            if proc.returncode == 0:
                self._deps_state = "ok"
                logger.info("[bili] 依赖安装完成")
                try:
                    self._log("依赖自动安装完成")
                except Exception:
                    pass
            else:
                self._deps_state = "failed"
                logger.error(f"[bili] 依赖安装失败：{(proc.stderr or proc.stdout or '')[-600:]}")
        except Exception as exc:  # noqa: BLE001
            self._deps_state = "failed"
            logger.error(f"[bili] 依赖安装异常：{exc!r}")

    def _qr_png(self, url: str) -> str:
        try:
            import io as _io, base64 as _b64
            import qrcode  # type: ignore
            img = qrcode.make(url)
            buf = _io.BytesIO()
            img.save(buf, format="PNG")
            return "data:image/png;base64," + _b64.b64encode(buf.getvalue()).decode()
        except Exception:
            return ""

    async def _qr_watch(self, qrcode_key: str) -> None:
        for _ in range(150):
            await asyncio.sleep(2)
            if not self._busy_token_active():
                pass
            try:
                r = await self.api.qr_poll(qrcode_key)
            except Exception as e:
                self._qr_state = {"status": "error", "msg": f"查询扫码状态出错：{e}"}
                return
            code = r.get("code")
            if code == 0:
                info = await self.api.login_with_cookies(r.get("cookies") or {})
                if info.get("is_login"):
                    self._qr_state = {"status": "ok", "msg": "登录成功", "uname": info.get("uname", "")}
                    logger.info(f"[bili] 面板扫码登录成功：{info.get('uname')}")
                else:
                    self._qr_state = {"status": "error", "msg": "拿到 cookie 但校验没通过，再扫一次试试"}
                return
            if code == 86038:
                self._qr_state = {"status": "expired", "msg": "二维码过期了，点「重新生成」"}
                return
            if code == 86090:
                self._qr_state = {"status": "scanned", "msg": "扫到了，在手机上点确认"}
            else:
                self._qr_state = {"status": "scanning", "msg": "用手机 B站 App 扫这个码"}

    def _busy_token_active(self) -> bool:
        return False

    async def _panel_login_qr(self, payload=None, **_kw):
        """生成二维码，并在后台轮询扫码结果。"""
        if getattr(self.api, "logged_in", False):
            return {"ok": True, "logged_in": True, "uname": getattr(self.api, "uname", "")}
        try:
            q = await self.api.qr_generate()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        png = self._qr_png(q["url"])
        self._qr_state = {"status": "scanning", "msg": "用手机 B站 App 扫这个码", "at": int(time.time())}
        try:
            _qw = asyncio.create_task(self._qr_watch(q["qrcode_key"]))
            self._poll_tasks.add(_qw)

            def _done_qw(t):
                self._poll_tasks.discard(t)
                if not t.cancelled() and t.exception():
                    logger.warning(f"[bili] 扫码登录任务异常: {t.exception()!r}")

            _qw.add_done_callback(_done_qw)
        except Exception:
            pass
        return {"ok": True, "qr": png, "logged_in": False}

    async def _panel_login_status(self, payload=None, **_kw):
        st = getattr(self, "_qr_state", None) or {"status": "idle", "msg": ""}
        return {
            "logged_in": bool(getattr(self.api, "logged_in", False)),
            "uname": getattr(self.api, "uname", ""),
            "state": st,
        }

    def _panel_schedule_info(self) -> Dict[str, Any]:
        """给面板顶部倒计时用：下一次自动学习时间 + 当前调度状态（与 _tick 口径一致）。"""
        info: Dict[str, Any] = {"state": "waiting", "at": 0, "hint": ""}
        try:
            if not self.config.get("enabled", True):
                info["state"] = "off"
                return info
            if self.state.get("paused"):
                info["state"] = "paused"
                return info
            if self._busy:
                info["state"] = "running"
            if not self.api.logged_in:
                info["state"] = "offline"
                return info
            now = datetime.now()
            if self._in_quiet_hours(now):
                info["state"] = "quiet"
                return info
            windows = self._windows()
            if not windows:
                info["state"] = "off"
                return info
            day_key = now.strftime("%Y-%m-%d")
            day = (self.state.get("plan") or {}).get(day_key) or {}
            runs_per_day = int(self.config.get("runs_per_day", 8) or 8)
            if int(day.get("runs", 0) or 0) >= runs_per_day:
                info["state"] = "done"
                return info
            min_gap = int(self.config.get("min_gap_minutes", 30) or 0)
            last_ts = float(self.state.get("last_run_ts", 0) or 0)
            gap_at = (last_ts + min_gap * 60 + 30) if (min_gap and last_ts) else 0.0
            now_ts = time.time()
            cands = []
            for idx, (s_, e_) in enumerate(windows):
                key = f"w{idx}"
                if day.get(key + "_done"):
                    continue
                end_ts = e_.timestamp()
                due = day.get(key)
                if due is None:
                    if s_ <= now < e_:
                        cand = max(now_ts, gap_at)
                    elif now < s_:
                        cand = max(s_.timestamp(), gap_at)
                    else:
                        continue
                else:
                    due = float(due)
                    cand = max(due, gap_at) if gap_at else due
                    if cand <= now_ts:
                        continue
                if cand >= end_ts:
                    continue
                cands.append(cand)
            if not cands:
                if info["state"] != "running":
                    info["state"] = "done"
                return info
            at = min(cands)
            info["at"] = at if at > now_ts else now_ts
            if info["state"] != "running":
                info["state"] = "waiting"
            return info
        except Exception as exc:
            logger.warning(f"[bili] 计算下一轮时间失败: {exc!r}")
            return info

    def _panel_switches(self) -> Dict[str, Any]:
        """后台页面所有开关的统一快照（唯一事实来源）。"""
        return {
            "share_dm": bool(self.config.get("share_dm", True)),
            "share_qq": bool(self.config.get("share_qq", True)),
            "share_voice": bool(self.config.get("share_voice", True)),
            "transcribe_first": bool(self.config.get("transcribe_first", False)),
            "only_interest_videos": bool(
                self.config.get("only_interest_videos", False)
            ),
            "paused": bool(self.state.get("paused")),
            "report_mode": "instant"
            if str(self.config.get("report_mode", "daily")) == "instant"
            else "daily",
        }

    async def _panel_summary(self, **kwargs) -> dict:
        try:
            today = datetime.now().strftime("%Y-%m-%d")
            usage = self._usage_today()
            plan = ((self.state.get("plan") or {}).get(today) or {})
            if not isinstance(plan, dict):
                plan = {}
            dm_raw = ((self.state.get("dm") or {}).get(today) or 0)
            dm_count = (
                dm_raw
                if isinstance(dm_raw, int)
                else int((dm_raw or {}).get("count", 0) or 0)
            )
            return {
                "ok": True,
                "data": {
                    "bot_name": self._bot_name(),
                    "deps": getattr(self, "_deps_state", "ok"),
                    "panel_title": str(self.config.get("panel_title") or "") or self._bot_name(),
                    "panel_subtitle": str(self.config.get("panel_subtitle") or "") or "B站学习面板",
                    "today": today,
                    "notes_today": len(self._today_notes()),
                    "notes_total": len(
                        [p for p in self._notes_files() if p.name != "index.md"]
                    ),
                    "videos_today": max(int(usage.get("videos", 0) or 0), len(self._today_notes())),
                    "tokens_today": int(usage.get("tokens", 0) or 0),
            "cost_today": self._cost_estimate(int(usage.get("tokens", 0) or 0)),
                    "runs_today": int(plan.get("runs", 0) or 0),
                    "runs_per_day": int(self.config.get("runs_per_day", 0) or 0),
                    "last_round": self.state.get("last_round") or {},
                    "dm_today": dm_count,
                    "dm_limit": int(self.config.get("bili_dm_daily_limit", 0) or 0),
                    "busy": bool(self._busy),
                    "paused": bool(self.state.get("paused")),
                    "logged_in": bool(self.api.logged_in),
                    "cooldown": (
                        self.api.cooldown_text()
                        if getattr(self.api, "in_cooldown", False)
                        else ""
                    ),
                    "next_run": self._panel_next_run(),
                    "schedule": self._panel_schedule_info(),
                    "share": {
                        "dm": bool(self.config.get("share_dm", True)),
                        "qq": bool(self.config.get("share_qq", True)),
                        "voice": bool(self.config.get("share_voice", True)),
                    },
                    "flags": {
                        "transcribe_first": bool(
                            self.config.get("transcribe_first", False)
                        ),
                        "only_interest_videos": bool(
                            self.config.get("only_interest_videos", False)
                        ),
                        "report_mode": str(self.config.get("report_mode", "daily")),
                    },
                    "switches": self._panel_switches(),
                    "interests": self._panel_interest_rows(),
                },
            }
        except Exception as exc:
            logger.warning(f"[bili] 页面读取概览失败: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {}}

    # ---------- 今日花费估算 ----------
    _PRICE_FLASH = {
        # 元 / 百万 token；[谷价, 峰价]
        "hit": (0.02, 0.04),
        "miss": (1.0, 2.0),
        "out": (4.0, 8.0),
    }

    def _is_peak_now(self) -> bool:
        """工作日 9:00-12:00、14:00-18:00 为高峰（北京时间）。"""
        now = datetime.now()
        if now.weekday() >= 5:
            return False
        hour = now.hour
        return (9 <= hour < 12) or (14 <= hour < 18)

    def _cost_estimate(self, tokens: int) -> float:
        """按混合单价估算花费：假设 输入:输出 = 3:1、缓存命中率 50%。"""
        if tokens <= 0:
            return 0.0
        i = 1 if self._is_peak_now() else 0
        hit, miss, out = (self._PRICE_FLASH[k][i] for k in ("hit", "miss", "out"))
        blended = 0.75 * (0.5 * hit + 0.5 * miss) + 0.25 * out
        return round(tokens / 1_000_000 * blended, 4)

    async def _panel_history(self, **kwargs) -> dict:
        """近 N 天趋势：视频数、笔记数、token。"""
        try:
            try:
                days = int(kwargs.get("days", 7) or 7)
            except Exception:
                days = 7
            days = max(1, min(30, days))
            usage = self.state.get("usage") or {}
            per_day: Dict[str, int] = {}
            for f in self._notes_files():
                if f.name == "index.md":
                    continue
                try:
                    d = datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d")
                except Exception:
                    continue
                per_day[d] = per_day.get(d, 0) + 1
            out = []
            now = datetime.now()
            for i in range(days - 1, -1, -1):
                d = (now - timedelta(days=i)).strftime("%Y-%m-%d")
                u = usage.get(d) or {}
                if not isinstance(u, dict):
                    u = {}
                out.append(
                    {
                        "date": d,
                        "videos": int(u.get("videos", 0) or 0),
                        "tokens": int(u.get("tokens", 0) or 0),
                        "notes": int(per_day.get(d, 0)),
                    }
                )
            return {"ok": True, "data": {"days": out}}
        except Exception as exc:
            logger.warning(f"[bili] 页面读取趋势失败: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {"days": []}}

    def _panel_note_meta(self, path: Path) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "name": path.name,
            "title": path.stem,
            "number": 0,
            "mtime": 0,
            "size": 0,
            "tags": "",
            "pub": "",
            "short": False,
        }
        try:
            meta["mtime"] = int(path.stat().st_mtime)
            meta["size"] = int(path.stat().st_size)
            head = path.read_text(encoding="utf-8", errors="ignore")[:1500]
            for line in head.splitlines():
                if line.startswith("# ") and meta["title"] == path.stem:
                    meta["title"] = line[2:].strip()
                elif line.startswith("- 发布") and not meta["pub"]:
                    meta["pub"] = re.split(r"[：:]", line, maxsplit=1)[-1].strip()
                elif line.startswith("- 标签") and not meta["tags"]:
                    meta["tags"] = re.split(r"[：:]", line, maxsplit=1)[-1].strip()
            meta["short"] = "跟当前兴趣不搭" in head
        except Exception:
            pass
        return meta

    def _master_title(self) -> str:
        try:
            v = str(self.config.get("master_title") or "").strip()
        except Exception:
            v = ""
        return v or "你"

    def _notes_meta_cache_path(self) -> Path:
        return self.notes_dir / "notes" / "meta-cache.json"

    def _notes_meta_cached(self, files: List[Path]) -> List[Dict[str, Any]]:
        """按 (文件名|mtime|大小) 缓存笔记元信息，避免每次请求都开文件读标题/标签。"""
        cache: Dict[str, Any] = {}
        cp = self._notes_meta_cache_path()
        try:
            if cp.exists():
                cache = json.loads(cp.read_text(encoding="utf-8")) or {}
        except Exception:
            cache = {}
        out: List[Dict[str, Any]] = []
        fresh: Dict[str, Any] = {}
        changed = False
        for p in files:
            try:
                st = p.stat()
            except OSError:
                continue
            key = f"{p.name}|{int(st.st_mtime)}|{st.st_size}"
            hit = cache.get(key)
            if hit is None:
                try:
                    hit = self._panel_note_meta(p)
                except Exception:
                    continue
                changed = True
            fresh[key] = hit
            out.append(hit)
        if changed or len(fresh) != len(cache):
            try:
                cp.parent.mkdir(parents=True, exist_ok=True)
                cp.write_text(json.dumps(fresh, ensure_ascii=False), encoding="utf-8")
            except Exception as exc:
                logger.warning(f"[bili] 写笔记元信息缓存失败: {exc!r}")
        return out

    async def _panel_notes(self, **kwargs) -> dict:
        try:
            files = [p for p in self._notes_files() if p.name != "index.md"]
            by_day: Dict[str, List[Path]] = {}
            for p in files:
                by_day.setdefault(self._note_day_key(p), []).append(p)
            ordered: List[Path] = []
            for day in sorted(by_day, reverse=True):
                ordered.extend(
                    sorted(
                        by_day[day],
                        key=lambda p: (self._note_sort_key(p), p.name),
                    )
                )
            numbers = self._note_numbers(ordered)
            items = self._notes_meta_cached(ordered[:5000])
            for item in items:
                item["number"] = int(numbers.get(item.get("name"), 0))
            archive_dir = self.notes_dir / "notes" / "archive"
            archived = (
                len(list(archive_dir.rglob("*.md"))) if archive_dir.exists() else 0
            )
            return {
                "ok": True,
                "data": {"items": items, "total": len(ordered), "archived": archived},
            }
        except Exception as exc:
            logger.warning(f"[bili] 页面读取笔记失败: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {"items": []}}

    def _note_by_name(self, name: str) -> Path | None:
        """按文件名找笔记：先根目录，再年份子目录（排除 trash/archive）。"""
        safe = Path(str(name or "")).name
        if not safe.endswith(".md") or safe == "index.md":
            return None
        root = self.notes_dir / "notes"
        cand = root / safe
        if cand.exists():
            return cand
        for p in root.rglob(safe):
            if "trash" in p.parts or "archive" in p.parts:
                continue
            return p
        return None

    async def _panel_note(self, **kwargs) -> dict:
        try:
            name = str(kwargs.get("name") or "")
            if not name and web_request is not None:
                name = str(web_request.query.get("name") or "")
            safe = Path(name).name
            if not safe.endswith(".md") or safe != name:
                return {"ok": False, "error": "文件名不合法", "data": {}}
            path = self._note_by_name(safe)
            if path is None:
                return {"ok": False, "error": "找不到这篇笔记", "data": {}}
            return {
                "ok": True,
                "data": {"name": safe, "content": path.read_text(encoding="utf-8")},
            }
        except Exception as exc:
            logger.warning(f"[bili] 页面读取笔记内容失败: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {}}

    async def _panel_trash(self, **kwargs) -> dict:
        """回收站列表。"""
        trash = self.notes_dir / "notes" / "trash"
        items = []
        try:
            if trash.exists():
                for p in sorted(trash.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
                    title = p.stem
                    try:
                        first = p.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
                        if first:
                            title = first[0].lstrip("# ").strip() or p.stem
                    except Exception:
                        pass
                    items.append({
                        "name": p.name,
                        "title": title,
                        "size": p.stat().st_size,
                        "mtime": int(p.stat().st_mtime),
                    })
        except Exception as exc:
            logger.warning(f"[bili] 回收站读取失败: {exc!r}")
        return {"ok": True, "data": {"items": items, "count": len(items)}}

    async def _panel_trash_restore(self, payload=None, **kwargs) -> dict:
        """把回收站里的笔记移回 notes/。"""
        data = payload if isinstance(payload, dict) else {}
        name = str(data.get("name") or kwargs.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "缺少 name"}
        src = self.notes_dir / "notes" / "trash" / Path(name).name
        dst = self.notes_dir / "notes" / Path(name).name
        if not src.exists():
            return {"ok": False, "error": "回收站里没有这个文件"}
        try:
            shutil.move(str(src), str(dst))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        try:
            txt = dst.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"bilibili\.com/video/(BV[0-9A-Za-z]+)", txt)
            if m:
                lst = self.state.get("deleted_bvids") or []
                if m.group(1) in lst:
                    lst.remove(m.group(1))
                    self.state["deleted_bvids"] = lst
                    self._save_state()
        except Exception:
            pass
        logger.info(f"[bili] 笔记已从回收站恢复: {Path(name).name}")
        return {"ok": True, "data": {"name": Path(name).name}}

    async def _panel_trash_purge(self, payload=None, **kwargs) -> dict:
        """彻底删除回收站里的笔记（name 为空时清空全部）。"""
        data = payload if isinstance(payload, dict) else {}
        name = str(data.get("name") or kwargs.get("name") or "").strip()
        trash = self.notes_dir / "notes" / "trash"
        removed = 0
        try:
            targets = [trash / Path(name).name] if name else list(trash.glob("*.md"))
            for p in targets:
                if p.exists():
                    p.unlink()
                    removed += 1
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        logger.info(f"[bili] 回收站已清理 {removed} 篇")
        return {"ok": True, "data": {"removed": removed}}

    async def _drop_memory_by_bvid(self, bvid: str) -> int:
        """按 BV 号删掉长期记忆里对应的条目（按 memory_backend 设置）。"""
        mode = self._memory_backend_mode()
        removed = 0
        if mode in ("auto", "memory_companion"):
            bridge = self._memory_companion_bridge()
            if bridge is not None:
                user_id = self._memory_user_id("")
                if user_id:
                    try:
                        if await bridge.delete_capsule(
                            idempotency_key=f"bili:note:{bvid}",
                            user_id=user_id,
                            source_plugin=PLUGIN_NAME,
                        ):
                            removed += 1
                    except Exception as exc:
                        logger.warning(f"[bili] 删除 memory_companion 记忆失败: {exc!r}")
                else:
                    logger.warning("[bili] 删除长期记忆时找不到用户账号，跳过 memory_companion")
            elif mode == "memory_companion":
                logger.warning(
                    "[bili] 长期记忆设置为 memory_companion，但找不到可用的 memory_companion，跳过清理"
                )
        if mode == "memory_companion":
            return removed
        if mode == "livingmemory" and not self._memory_engines():
            logger.info("[bili] 长期记忆设置为 livingmemory，但找不到可用的 livingmemory，跳过清理")
            return removed
        try:
            from data.plugins.astrbot_plugin_livingmemory.core.passive_group_capture import (
                get_active_plugin,
            )
        except Exception:
            return removed
        try:
            plugin = get_active_plugin()
            engine = getattr(plugin, "memory_engine", None) if plugin else None
            if engine is None:
                return removed
            try:
                items = await engine.search_memories(bvid, k=20)
            except TypeError:
                items = await engine.search_memories(query=bvid, k=20)
            except Exception:
                return removed
            for item in items or []:
                doc_id = getattr(item, "doc_id", None)
                blob = " ".join(
                    str(x) for x in (
                        getattr(item, "text", "") or "",
                        getattr(item, "metadata", "") or "",
                    )
                )
                if doc_id and bvid in blob:
                    try:
                        if await engine.delete_memory(int(doc_id)):
                            removed += 1
                    except Exception:
                        continue
            return removed
        except Exception:
            return removed


    async def _panel_note_delete(
        self, payload=None, name: str = "", with_memory: bool = False, **kwargs
    ) -> dict:
        """删除笔记：移进 notes/trash/（可恢复）；with_memory=True 时一并删掉她长期记忆里这条。"""
        import shutil as _shutil

        pl = payload if isinstance(payload, dict) else {}
        name = str(pl.get("name") or name or "").strip()
        if pl.get("with_memory") is not None:
            with_memory = bool(pl.get("with_memory"))
        safe = Path(name).name
        if not safe.endswith(".md") or safe != name or safe == "index.md":
            return {"ok": False, "error": "文件名不合法", "data": {}}
        src = self._note_by_name(safe)
        if src is None:
            return {"ok": False, "error": "找不到这篇笔记", "data": {}}
        trash = self.notes_dir / "notes" / "trash"
        trash.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            _txt = src.read_text(encoding="utf-8", errors="replace")
            _m = re.search(r"bilibili\.com/video/(BV[0-9A-Za-z]+)", _txt)
            if _m:
                _lst = self.state.setdefault("deleted_bvids", [])
                if _m.group(1) not in _lst:
                    _lst.append(_m.group(1))
                    _lst[:] = _lst[-500:]
                    self._save_state()
        except Exception:
            pass
        dst = trash / f"{stamp}_{safe}"
        try:
            _shutil.move(str(src), str(dst))
        except Exception as exc:
            logger.warning(f"[bili] 删除笔记失败: {exc!r}")
            return {"ok": False, "error": f"删除失败：{exc}", "data": {}}
        try:
            self._rebuild_index()
        except Exception as exc:
            logger.warning(f"[bili] 删除后重建索引失败: {exc!r}")
        logger.info(f"[bili] 笔记已移到回收站: {safe} -> trash/{dst.name}")
        removed = 0
        if with_memory:
            try:
                _txt = dst.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                _txt = ""
            _m = re.search(r"BV[0-9A-Za-z]{10}", _txt)
            if _m:
                removed = await self._drop_memory_by_bvid(_m.group(0))
        return {
            "ok": True,
            "data": {"name": safe, "trash": dst.name, "memory_removed": removed},
        }

    async def _panel_interest_save(
        self,
        payload: Optional[Dict[str, Any]] = None,
        kind: str = "seed",
        items: Optional[List[Dict[str, Any]]] = None,
        **kwargs,
    ) -> dict:
        """整表保存兴趣：kind=seed→interest_topics，kind=extra→extra_interests。"""
        pl = payload if isinstance(payload, dict) else {}
        kind = str(pl.get("kind") or kind or "seed")
        if pl.get("items") is not None:
            items = pl.get("items")
        key = "interest_topics" if str(kind) == "seed" else "extra_interests"
        rows: List[str] = []
        for it in items or []:
            if isinstance(it, str):
                word, weight = it, None
            elif isinstance(it, dict):
                word = str(it.get("word") or "").strip()
                weight = it.get("weight")
            else:
                continue
            if not word:
                continue
            try:
                weight = round(float(weight), 2) if weight is not None else None
            except (TypeError, ValueError):
                weight = None
            rows.append(f"{word} {weight:.2f}" if weight is not None else word)
        try:
            old_names = {
                str(n) for n, _ in self._parse_interest_list(self.config.get("interest_topics"))
            }
            old_names |= {
                str(n) for n, _ in self._parse_interest_list(self.config.get("extra_interests"))
            }
            old_names |= {str(n) for n in (self.state.get("interests") or {})}
            self.config[key] = rows
            self.config.save_config()
            pool = dict(self.state.get("interests") or {})
            for name, _w in self._parse_interest_list(self.config.get(key)):
                pool.setdefault(name, 1.0)
            allowed = {n for n, _ in self._parse_interest_list(self.config.get("interest_topics"))}
            allowed |= {n for n, _ in self._parse_interest_list(self.config.get("extra_interests"))}
            removed = old_names - allowed
            for name in removed:
                self._purge_interest_state(name)
            blocked = self._interest_blocked_set()
            blocked.update(removed)
            blocked.difference_update(allowed)
            self._set_interest_blocked(blocked)
            self.state["interests"] = self._merge_interests(
                {k: v for k, v in pool.items() if k in allowed}
            )
            self._save_state()
            if removed:
                logger.info(f"[bili] 兴趣已删除并屏蔽：{sorted(removed)}")
            logger.info(f"[bili] 兴趣已保存（{key}）：{rows}")
        except Exception as exc:
            logger.warning(f"[bili] 保存兴趣失败: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {}}
        return {"ok": True, "data": {"items": self._panel_interest_rows(), "kind": kind}}

    async def _panel_interests(self, **kwargs) -> dict:
        return {"ok": True, "data": {"items": self._panel_interest_rows()}}

    @staticmethod
    def _expand_presets(names) -> List[str]:
        """把模板名展开成「词 权重」列表，同名取最大权重。"""
        if isinstance(names, str):
            names = [s for s in re.split(r"[,，、\s]+", names) if s]
        merged: Dict[str, float] = {}
        for name in names or []:
            for item in INTEREST_PRESETS.get(str(name).strip(), []):
                word, _, weight = str(item).partition(" ")
                word = word.strip()
                if not word:
                    continue
                try:
                    w = float(weight)
                except Exception:
                    w = 2.0
                merged[word] = max(merged.get(word, 0.0), w)
        return [f"{w} {v:.2f}" for w, v in merged.items()]

    async def _panel_interest_presets(self, **kwargs) -> dict:
        return {
            "ok": True,
            "data": {
                "presets": [
                    {"name": name, "items": items, "count": len(items)}
                    for name, items in INTEREST_PRESETS.items()
                ],
                "selected": list(self.config.get("interest_presets") or []),
            },
        }

    async def _panel_interest_apply(self, payload=None, **kwargs) -> dict:
        data = payload if isinstance(payload, dict) else {}
        names = data.get("presets") or []
        if isinstance(names, str):
            names = [s for s in re.split(r"[,，、\s]+", names) if s]
        seeds = self._expand_presets(names)
        if not seeds:
            return {"ok": False, "error": "没有选方向", "data": {"items": self._panel_interest_rows()}}
        self.config["interest_topics"] = seeds
        self.config["interest_presets"] = [str(n).strip() for n in names if str(n).strip()]
        self.config.save_config()
        seed_names = {n for n, _ in self._parse_interest_list(seeds)}
        blocked = self._interest_blocked_set()
        if blocked & seed_names:
            blocked.difference_update(seed_names)
            self._set_interest_blocked(blocked)
        pool = dict(self.state.get("interests") or {})
        for item in seeds:
            word, _, weight = item.rpartition(" ")
            try:
                w = float(weight)
            except Exception:
                w = 2.0
            pool[word.strip()] = max(float(pool.get(word.strip(), 0) or 0), w)
        self.state["interests"] = pool
        self._save_state()
        self._log(f"按兴趣模板重设方向：{'、'.join(str(n) for n in names)}")
        return {"ok": True, "data": {"items": self._panel_interest_rows(), "seeds": seeds}}

    async def _panel_interest_reset(self, **kwargs) -> dict:
        self.config["interest_topics"] = []
        self.config["extra_interests"] = []
        self.config["interest_presets"] = []
        self.config.save_config()
        self.state["interests"] = {}
        self.state["interest_stats"] = {}
        self.state["tag_hits"] = {}
        self.state["blocked_interests"] = []
        self._save_state()
        self._log("兴趣已重置（种子、拓展、自学标签全部清空）")
        return {"ok": True, "data": {"items": []}}

    def _panel_schema_data(self) -> Dict[str, Any]:
        """把 _conf_schema.json 拍平成前端可渲染的设置项（带当前值）。"""
        groups: List[Dict[str, Any]] = []
        try:
            raw = json.loads(
                (Path(__file__).parent / "_conf_schema.json").read_text(
                    encoding="utf-8-sig"
                )
            )
        except Exception as exc:
            logger.warning(f"[bili] 读配置 schema 失败: {exc!r}")
            return {"groups": [], "runtime": []}
        secret_hints = (
            "key",
            "token",
            "cookie",
            "secret",
            "sessdata",
            "bili_jct",
            "buvid",
            "password",
        )
        for gk, gv in raw.items():
            if not isinstance(gv, dict):
                continue
            items: List[Dict[str, Any]] = []
            for k, meta in (gv.get("items") or {}).items():
                if not isinstance(meta, dict):
                    continue
                t = str(meta.get("type") or "string").lower()
                try:
                    val = self.config.get(k, meta.get("default"))
                except Exception:
                    val = meta.get("default")
                opts = meta.get("options") or meta.get("enum") or []
                if isinstance(opts, dict):
                    opts = list(opts.keys())
                items.append(
                    {
                        "key": k,
                        "label": str(meta.get("description") or k),
                        "type": t,
                        "hint": str(meta.get("hint") or ""),
                        "value": val,
                        "options": opts if isinstance(opts, list) else [],
                        "secret": any(h in k.lower() for h in secret_hints),
                        "reload": any(k.startswith(p) for p in _PANEL_RELOAD_PREFIXES),
                    }
                )
            if items:
                groups.append(
                    {
                        "key": gk,
                        "title": str(gv.get("description") or gk),
                        "items": items,
                    }
                )
        required_keys = [
            "cookie_path",
            "bot_name",
            "bili_dm_target",
        ]
        picked = []
        for g in groups:
            keep = []
            for it in g["items"]:
                if it["key"] in required_keys:
                    picked.append(it)
                else:
                    keep.append(it)
            g["items"] = keep
        groups = [g for g in groups if g["items"]]
        picked.sort(key=lambda x: required_keys.index(x["key"]) if x["key"] in required_keys else 99)
        for it in picked:
            it["reload"] = False
        if picked:
            groups.insert(0, {
                "key": "required",
                "title": "必填（只填这几项就能跑）",
                "items": picked,
            })

        available_backends = []
        try:
            if self._memory_companion_bridge() is not None:
                available_backends.append("memory_companion")
            if self._memory_engines():
                available_backends.append("livingmemory")
        except Exception:
            pass
        runtime = [
            {
                "key": "paused",
                "label": "暂停定时学习",
                "type": "bool",
                "hint": "只停定时任务；你手动喂视频照样能学",
                "value": bool(self.state.get("paused")),
                "options": [],
                "secret": False,
                "reload": False,
            },
            {
                "key": "memory_backends_available",
                "label": "当前可用长期记忆插件",
                "type": "info",
                "hint": "只读检测；实际写入哪个由「长期记忆插件」设置决定",
                "value": " / ".join(available_backends) if available_backends else "未检测到",
                "options": [],
                "secret": False,
                "reload": False,
            },
        ]
        return {"groups": groups, "runtime": runtime}

    async def _panel_today_watched(self, **kwargs) -> dict:
        """今天看过的视频（从 activity.log 里刮），给概览右栏用。"""
        import datetime as _dt
        import re as _re

        nd = str(self.config.get("notes_dir") or DEFAULT_NOTES_DIR)
        log = Path(nd) / "activity.log"
        today = _dt.date.today().strftime("%Y-%m-%d")
        items, seen = [], set()
        try:
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            lines = []
        pat = _re.compile(r"^\[(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})\]\s*(.+)$")

        def _title_of(body: str) -> str:
            # 标题里可能本身带《》，所以用「固定后缀 + 贪婪」而不是找第一个 》
            for rx in (
                r"看完《(.+)》并写了笔记",
                r"看完《(.+)》，笔记",
                r"分享了视频《(.+)》",
                r"^《(.+)》跟兴趣不搭",
            ):
                mm = _re.search(rx, body)
                if mm:
                    return mm.group(1).strip()
            return ""

        # 先扫一遍标记「跟兴趣不搭」的标题
        bored = set()
        for line in lines:
            m = pat.match(line.strip())
            if not m or m.group(1) != today:
                continue
            if "跟兴趣不搭" in m.group(3):
                t = _title_of(m.group(3))
                if t:
                    bored.add(t)

        for line in lines:
            m = pat.match(line.strip())
            if not m or m.group(1) != today:
                continue
            body = m.group(3)
            if ("看完" not in body) and ("并写了笔记" not in body):
                continue
            title = _title_of(body)
            if not title or title in seen:
                continue
            seen.add(title)
            nm = ""
            # 文件名里可能有空格（如「Eve的《Fight Song》MV…」），不能按空白截断
            mm = _re.search(r"笔记\s+([^\r\n]+?\.md)\s*$", body)
            if mm:
                nm = Path(mm.group(1).strip()).name
            else:
                mm2 = _re.search(r"([^\\/\r\n]+\.md)\s*$", body)
                if mm2:
                    nm = Path(mm2.group(1).strip()).name
            _np = self._note_by_name(nm) if nm else None
            if nm and _np is None:
                continue  # 笔记已删/已归档，概览不再列
            tags = []
            if nm and title not in bored:
                try:
                    txt = _np.read_text(encoding="utf-8", errors="replace")
                    mt = _re.search(r"^-\s*标签[：:]\s*(.+)$", txt, _re.M)
                    if mt:
                        raw = mt.group(1).strip()
                        if raw and raw not in ("（无）", "(无)", "无"):
                            tags = [x.strip() for x in _re.split(r"[、,，;；]", raw) if x.strip()][:4]
                except Exception:
                    tags = []
            items.append(
                {
                    "time": m.group(2)[:5],
                    "title": title,
                    "note": bool(nm),
                    "name": nm,
                    "bored": title in bored,
                    "tags": tags,
                }
            )
        items.reverse()
        return {
            "ok": True,
            "data": {"date": today, "items": items[:20], "count": len(items)},
        }

    async def _panel_schema(self, **kwargs) -> dict:
        return {"ok": True, "data": self._panel_schema_data()}

    _NUM_RANGE = {
        "runs_per_day": (1, 200),
        "min_gap_minutes": (1, 1440),
        "min_video_minutes": (0, 600),
        "max_video_minutes": (1, 600),
        "min_play": (0, 100000000),
        "daily_token_budget": (0, 100000000),
        "panel_web_port": (1024, 65535),
        "voice_max_chars": (20, 1000),
        "report_after_minutes": (0, 1440),
        "report_followup_window_minutes": (0, 1440),
        "report_snapshot_keep_days": (1, 3650),
        "like_daily_limit": (0, 200),
        "coin_daily_limit": (0, 200),
        "fav_daily_limit": (0, 200),
        "action_min_interval_sec": (0, 3600),
        "bili_dm_daily_limit": (0, 200),
        "extra_interest_min_hits": (1, 20),
        "explore_every_n_rounds": (0, 100),
        "preferred_up_min_play": (0, 100000000),
        "preferred_up_new_days": (0, 365),
        "search_max_pages": (1, 5),
        "keyword_cooldown_hours": (0, 720),
        "max_transcribe_minutes": (1, 300),
        "min_content_chars": (0, 200000),
        "explore_min_content_chars": (0, 200000),
        "danmaku_sample": (0, 5000),
        "comments_top_n": (0, 200),
        "subtitle_min_sim": (0, 1),
        "whisper_threads": (0, 128),
    }

    def _validate_setting(
        self,
        key: str,
        val: Any,
        overrides: Optional[Dict[str, Any]] = None,
        *,
        cross: bool = True,
    ) -> str:
        """返回错误文案；空串表示通过。"""
        rng = self._NUM_RANGE.get(key)
        if rng:
            lo, hi = rng
            try:
                num = float(val)
            except Exception:
                return "这里要填数字"
            if not (lo <= num <= hi):
                return f"填 {lo}–{hi} 之间的数（现在填的是 {val}）"
        if key in ("time_windows", "quiet_hours"):
            raw = str(val or "").strip()
            if raw:
                bad = [
                    seg
                    for seg in re.split(r"[,，]", raw)
                    if seg.strip()
                    and not re.fullmatch(r"\s*\d{1,2}:\d{2}\s*-\s*\d{1,2}:\d{2}\s*", seg)
                ]
                if bad:
                    return "时间要写成 12:30-22:00 这样，多段用逗号隔开"
        if key == "daily_report_time":
            raw = str(val or "").strip()
            if raw and not re.fullmatch(r"\d{1,2}:\d{2}", raw):
                return "日报时间写成 HH:MM 比如 21:30；留空 = 收工后自动发"
        if cross and key == "min_video_minutes":
            try:
                max_video = (
                    overrides.get("max_video_minutes")
                    if overrides and "max_video_minutes" in overrides
                    else self.config.get("max_video_minutes")
                )
                if int(float(val)) >= int(max_video or 30):
                    return "最短时长要小于最长时长"
            except Exception:
                pass
        if cross and key == "max_video_minutes":
            try:
                min_video = (
                    overrides.get("min_video_minutes")
                    if overrides and "min_video_minutes" in overrides
                    else self.config.get("min_video_minutes")
                )
                if int(float(val)) <= int(min_video or 0):
                    return "最长时长要大于最短时长"
            except Exception:
                pass
        return ""

    def _panel_prepare_setting(
        self,
        key: str,
        value: Any,
        overrides: Optional[Dict[str, Any]] = None,
        *,
        cross: bool = True,
    ) -> Dict[str, Any]:
        """校验并转换单项设置，但不写配置；失败时返回 error。"""
        try:
            meta: Dict[str, Any] = {}
            try:
                raw = json.loads(
                    (Path(__file__).parent / "_conf_schema.json").read_text(
                        encoding="utf-8-sig"
                    )
                )
                for gv in raw.values():
                    if isinstance(gv, dict) and isinstance(gv.get("items"), dict):
                        if key in gv["items"]:
                            meta = gv["items"][key] or {}
                            break
            except Exception:
                meta = {}
            t = str(meta.get("type") or "").lower()
            cur = self.config.get(key)
            if t in ("bool", "boolean") or (not t and isinstance(cur, bool)):
                val: Any = bool(value)
            elif t in ("int", "integer") or (not t and isinstance(cur, int)):
                sval = str(value).strip()
                if not sval:
                    return {"ok": False, "error": "这一项要填数字（留空不会改）"}
                try:
                    val = int(float(sval))
                except Exception:
                    return {"ok": False, "error": f"「{sval}」不是数字，改不了"}
            elif t in ("float", "double", "number"):
                sval = str(value).strip()
                if not sval:
                    return {"ok": False, "error": "这一项要填数字（留空不会改）"}
                try:
                    val = float(sval)
                except Exception:
                    return {"ok": False, "error": f"「{sval}」不是数字，改不了"}
            elif t in ("list", "array") or isinstance(cur, list):
                if isinstance(value, list):
                    val = [str(x).strip() for x in value if str(x).strip()]
                else:
                    val = [
                        x.strip()
                        for x in re.split(r"[,，、\n\t]+", str(value or ""))
                        if x.strip()
                    ]
            else:
                val = "" if value is None else str(value)
            opts = meta.get("options") or meta.get("enum") or []
            if isinstance(opts, dict):
                opts = list(opts.keys())
            if isinstance(opts, list) and opts:
                if str(val) not in [str(o) for o in opts]:
                    return {
                        "ok": False,
                        "error": f"只能填：{', '.join(str(o) for o in opts)}",
                    }
            err = self._validate_setting(key, val, overrides=overrides, cross=cross)
            if err:
                return {"ok": False, "error": err}
            return {"ok": True, "value": val}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    async def _panel_config_set(self, **kwargs) -> dict:
        """POST {"key": "...", "value": ...}：改任意一项配置并落盘。"""
        payload = kwargs.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        key = str(payload.get("key") or "").strip()
        value = payload.get("value")
        if not key:
            return {"ok": False, "error": "缺少 key", "data": {}}
        try:
            if key == "paused":
                self.state["paused"] = bool(value)
                self._save_state()
                return {"ok": True, "data": {"key": key, "value": bool(value)}}
            prepared = self._panel_prepare_setting(key, value)
            if not prepared.get("ok"):
                return {
                    "ok": False,
                    "error": str(prepared.get("error") or "保存失败"),
                    "data": {},
                }
            val = prepared["value"]
            self.config[key] = val
            self.config.save_config()
            logger.info(f"[bili] 面板改设置 {key} = {val!r}")
            return {"ok": True, "data": {"key": key, "value": val}}
        except Exception as exc:
            logger.warning(f"[bili] 面板改设置失败 {key}: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {}}

    async def _panel_config_batch(self, **kwargs) -> dict:
        """POST {"items": [{"key": "...", "value": ...}]}：先整体校验，再一次性落盘。"""
        payload = kwargs.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            return {"ok": False, "error": "没有要保存的设置项", "data": {}}
        changes: List[Tuple[str, Any]] = []
        overrides: Dict[str, Any] = {}
        paused_value: Optional[bool] = None
        for item in items:
            if not isinstance(item, dict):
                return {"ok": False, "error": "设置项格式不对", "data": {"saved": []}}
            key = str(item.get("key") or "").strip()
            if not key:
                return {"ok": False, "error": "缺少 key", "data": {"saved": []}}
            if key == "paused":
                paused_value = bool(item.get("value"))
                continue
            prepared = self._panel_prepare_setting(
                key,
                item.get("value"),
                overrides=overrides,
                cross=False,
            )
            if not prepared.get("ok"):
                err = str(prepared.get("error") or "保存失败")
                return {
                    "ok": False,
                    "error": f"「{key}」保存失败：{err}",
                    "data": {"saved": [], "failed": key},
                }
            val = prepared["value"]
            changes.append((key, val))
            overrides[key] = val
        for key, val in changes:
            err = self._validate_setting(key, val, overrides=overrides)
            if err:
                return {
                    "ok": False,
                    "error": f"「{key}」保存失败：{err}",
                    "data": {"saved": [], "failed": key},
                }
        old_values = {key: self.config.get(key) for key, _ in changes}
        try:
            if changes:
                for key, val in changes:
                    self.config[key] = val
                self.config.save_config()
                for key, val in changes:
                    logger.info(f"[bili] 面板改设置 {key} = {val!r}")
            if paused_value is not None:
                self.state["paused"] = paused_value
                self._save_state()
        except Exception as exc:
            for key, val in old_values.items():
                self.config[key] = val
            logger.warning(f"[bili] 面板批量改设置失败: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {"saved": []}}
        saved = [key for key, _ in changes]
        reload_required = any(
            key.startswith(_PANEL_RELOAD_PREFIXES) for key in saved
        )
        return {
            "ok": True,
            "data": {"saved": saved, "reload_required": reload_required},
        }

    def _remember_panel_reload_error(self, message: str) -> None:
        self.state["panel_reload_error"] = str(message or "重载失败")
        self.state["panel_reload_ts"] = time.time()
        try:
            self._save_state()
        except Exception:
            pass

    async def _panel_reload(self, **kwargs) -> dict:
        """保存后重载 Bili 插件；独立面板下延迟到响应发出后再执行。"""
        reload_fn = getattr(self.context, "reload_star", None)
        if not callable(reload_fn):
            msg = "当前 AstrBot 版本不支持自动重载插件，请手动重载或重启 AstrBot。"
            self._remember_panel_reload_error(msg)
            return {
                "ok": False,
                "error": msg,
                "data": {"reloaded": False},
            }
        try:
            self.state["panel_reload_error"] = ""
            self.state["panel_reload_ts"] = time.time()
            self._save_state()
        except Exception:
            pass
        if kwargs.get("_standalone"):
            async def _do_reload():
                await asyncio.sleep(0.35)
                try:
                    ok, err = await reload_fn(PLUGIN_NAME)
                    if not ok:
                        self._remember_panel_reload_error(str(err or "重载失败"))
                except Exception as exc:
                    logger.warning(f"[bili] 独立面板重载插件失败: {exc!r}")
                    self._remember_panel_reload_error(str(exc))
            try:
                asyncio.create_task(_do_reload())
            except Exception as exc:
                return {"ok": False, "error": f"无法启动重载：{exc}", "data": {}}
            return {"ok": True, "data": {"scheduled": True}}
        try:
            ok, err = await reload_fn(PLUGIN_NAME)
        except Exception as exc:
            logger.warning(f"[bili] 重载插件失败: {exc!r}")
            msg = str(exc)
            self._remember_panel_reload_error(msg)
            return {"ok": False, "error": msg, "data": {"reloaded": False}}
        if not ok:
            msg = str(err or "重载失败")
            self._remember_panel_reload_error(msg)
            return {"ok": False, "error": msg, "data": {"reloaded": False}}
        return {"ok": True, "data": {"reloaded": True}}

    async def _panel_reload_status(self, **kwargs) -> dict:
        """独立面板在重载后轮询：报告最近一次重载是否失败。"""
        return {
            "ok": True,
            "data": {
                "error": str(self.state.get("panel_reload_error") or ""),
                "ts": self.state.get("panel_reload_ts") or 0,
            },
        }

    async def _panel_toggle(self, **kwargs) -> dict:
        """POST {"key": "share_dm" | "paused" | ..., "value": true}"""
        payload: Dict[str, Any] = {}
        provided = kwargs.get("payload")
        if isinstance(provided, dict) and provided:
            payload = provided
        try:
            if not payload and web_request is not None:
                raw = await web_request.json({})
                if isinstance(raw, dict):
                    payload = raw
        except Exception:
            payload = {}
        key = str(payload.get("key") or "")
        value = payload.get("value")
        allowed = {
            "share_dm",
            "share_qq",
            "share_voice",
            "transcribe_first",
            "only_interest_videos",
        }
        try:
            if key == "paused":
                self.state["paused"] = bool(value)
                self._save_state()
            elif key == "report_mode":
                self.config["report_mode"] = (
                    "instant" if str(value).lower() in ("instant", "即时") else "daily"
                )
                self.config.save_config()
            elif key in allowed:
                self.config[key] = bool(value)
                self.config.save_config()
            else:
                return {"ok": False, "error": f"不认识的开关: {key}", "data": {}}
            return {
                "ok": True,
                "data": {
                    "key": key,
                    "value": value,
                    "switches": self._panel_switches(),
                },
            }
        except Exception as exc:
            logger.warning(f"[bili] 页面改开关失败: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {}}

    async def _panel_run(self, **kwargs) -> dict:
        if self._busy:
            return {"ok": False, "error": "这一轮还没跑完，等一会儿再点", "data": {}}
        if not self.api.logged_in:
            return {"ok": False, "error": "小号还没登录，先在 QQ 里发 /bili 登录", "data": {}}
        try:
            _lt = asyncio.create_task(self._auto_learn())
            self._poll_tasks.add(_lt)

            def _done_lt(t):
                self._poll_tasks.discard(t)
                if not t.cancelled() and t.exception():
                    logger.warning(f"[bili] 学习任务异常: {t.exception()!r}")

            _lt.add_done_callback(_done_lt)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "data": {}}
        self._log("后台页面点了「立刻学一轮」")
        return {"ok": True, "data": {"started": True}}

    def _maintain_daily(self, force: bool = False) -> Dict[str, int]:
        """每天跑一次的数据清理：日报图 60 天、回收站 30 天、usage 历史 180 天。"""
        today = self._today()
        if not force and self.state.get("_maint_date") == today:
            return {}
        stat = {"daily": 0, "trash": 0, "usage": 0, "reports": 0}
        now = time.time()
        try:
            d = self.notes_dir / "daily"
            if d.exists():
                for f in d.glob("*.png"):
                    try:
                        if now - f.stat().st_mtime > 60 * 86400:
                            f.unlink()
                            stat["daily"] += 1
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            t = self.notes_dir / "notes" / "trash"
            if t.exists():
                for f in t.rglob("*.md"):
                    try:
                        if now - f.stat().st_mtime > 30 * 86400:
                            f.unlink()
                            stat["trash"] += 1
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            usage = self.state.get("usage") or {}
            if isinstance(usage, dict) and len(usage) > 200:
                keep = sorted(usage.keys())[-180:]
                self.state["usage"] = {k: usage[k] for k in keep}
                stat["usage"] = len(usage) - len(keep)
        except Exception:
            pass
        try:
            rd = self._reports_dir()
            if rd.exists():
                keep_days = self._report_keep_days()
                cutoff = now - keep_days * 86400
                for fp in rd.glob("*.json"):
                    try:
                        raw = json.loads(fp.read_text(encoding="utf-8"))
                        ts = float(raw.get("sent_ts") or raw.get("created_ts") or 0) if isinstance(raw, dict) else 0.0
                    except Exception:
                        raw = {}
                        ts = 0.0
                    if not ts:
                        try:
                            ts = fp.stat().st_mtime
                        except Exception:
                            ts = now
                    if ts >= cutoff:
                        continue
                    try:
                        rid = str(raw.get("report_id") or fp.stem) if isinstance(raw, dict) else fp.stem
                        fp.unlink()
                        stat["reports"] += 1
                        cf = rd / f"{self._safe_report_id(rid) or fp.stem}.png"
                        if cf.exists():
                            cf.unlink()
                    except Exception:
                        pass
                for png in rd.glob("*.png"):
                    try:
                        if (rd / (png.stem + ".json")).exists():
                            continue
                        if now - png.stat().st_mtime > keep_days * 86400:
                            png.unlink()
                    except Exception:
                        pass
        except Exception:
            pass
        self.state["_maint_date"] = today
        try:
            self._save_state()
        except Exception:
            pass
        if any(stat.values()):
            self._log("日常清理：" + "，".join(f"{k} {v}" for k, v in stat.items() if v))
        return stat

    async def _panel_maintain(self, **kwargs) -> dict:
        try:
            return {"ok": True, "data": self._maintain_daily(force=True)}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "data": {}}

    async def _panel_report(self, **kwargs) -> dict:
        """从后台页面发一条日报（可以带自定义文本）。"""
        try:
            payload: Dict[str, Any] = {}
            provided = kwargs.get("payload")
            if isinstance(provided, dict) and provided:
                payload = provided
            elif web_request is not None:
                try:
                    payload = await web_request.json({}) or {}
                except Exception:
                    payload = {}
            custom_text = str((payload or {}).get("text") or "").strip()
            umo = str(self.state.get("share_umo") or "").strip()
            if not umo:
                return {"ok": False, "error": "还不知道往哪个会话发（先在 QQ 里发一次 /bili）", "data": {}}
            snapshot = self._prepare_daily_report(umo=umo, source="panel", text_override=custom_text)
            text = str(snapshot.get("summary_text") or "")
            if not text and not snapshot.get("card_path"):
                return {"ok": False, "error": "今天还没有可汇总的内容", "data": {}}
            sent = await self._deliver_daily_report(snapshot, event=None, full=False, umo=umo)
            if not sent:
                return {"ok": False, "error": "发送失败，未记录报告快照", "data": {}}
            self.state["daily_report_date"] = (
                self._day_pretty(str(snapshot.get("date") or "")) or self._today()
            )
            self._save_state()
            self._log("从后台页面发了一次日报")
            return {
                "ok": True,
                "data": {
                    "sent": True,
                    "chars": len(text),
                    "report_id": str(snapshot.get("report_id") or ""),
                },
            }
        except Exception as exc:
            logger.warning(f"[bili] 页面发日报失败: {exc!r}")
            return {"ok": False, "error": str(exc), "data": {}}

    def _register_panel(self) -> None:
        routes = []
        for prefix in (f"/{PLUGIN_NAME}",):
            routes.extend(
                [
                    (f"{prefix}/summary", self._panel_summary, ["GET", "POST"], "B站学习：今日概览"),
                    (f"{prefix}/notes", self._panel_notes, ["GET", "POST"], "B站学习：笔记列表"),
                    (f"{prefix}/note", self._panel_note, ["GET", "POST"], "B站学习：单篇笔记"),
                    (f"{prefix}/interests", self._panel_interests, ["GET", "POST"], "B站学习：兴趣权重"),
                    (f"{prefix}/toggle", self._panel_toggle, ["POST"], "B站学习：切换开关"),
                    (f"{prefix}/run", self._panel_run, ["POST"], "B站学习：立即学一轮"),
                    (f"{prefix}/report", self._panel_report, ["POST"], "B站学习：发一条日报"),
                ]
            )
        # 兜底：/{plugin}/{ep} 全量分发，覆盖后加的面板接口
        for prefix in (f"/{PLUGIN_NAME}",):
            routes.append(
                (
                    f"{prefix}/<ep>",
                    self._panel_dispatch,
                    ["GET", "POST"],
                    "B站学习：面板接口（分发）",
                )
            )
        for route, handler, methods, desc in routes:
            self.context.register_web_api(route, handler, methods, desc)
        logger.info(f"[bili] 后台页面接口已注册（{len(routes)} 条）")

    # ------------------------------------------------------------------ 状态存取

    def _load_state(self) -> Dict[str, Any]:
        default = {
            "paused": False,
            "interests": {},
            "usage": {},
            "last_run_ts": 0,
            "notes_count": 0,
            "actions": {},
            "seen": [],
        }
        try:
            if self.state_path.exists():
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    default.update(data)
        except Exception as exc:
            logger.warning(f"[bili] 读取 state.json 失败: {exc!r}")
        default["interests"] = self._merge_interests(default.get("interests") or {})
        return default

    # ------------------------------------------------------- 兴趣：种子 + 拓展

    @staticmethod
    def _parse_interest_list(raw) -> List[Tuple[str, Optional[float]]]:
        """把 ["动漫", "装机 1.3"] 这种配置解析成 [(名字, 权重或 None)]。"""
        if isinstance(raw, str):
            raw = re.split(r"[,，、\n]+", raw)
        out: List[Tuple[str, Optional[float]]] = []
        for it in raw or []:
            s = str(it).strip()
            if not s:
                continue
            m = re.match(r"^(.*?)[\s:：]+(-?[0-9]+(?:\.[0-9]+)?)$", s)
            if m and m.group(1).strip():
                out.append((m.group(1).strip(), float(m.group(2))))
            else:
                out.append((s, None))
        return out

    def _interest_blocked_set(self) -> set:
        raw = self.state.get("blocked_interests")
        if isinstance(raw, dict):
            raw = raw.keys()
        if isinstance(raw, str):
            raw = [raw]
        blocked = set()
        for item in raw or []:
            name = str(item).strip()
            if name:
                blocked.add(name)
        return blocked

    def _set_interest_blocked(self, blocked) -> None:
        self.state["blocked_interests"] = sorted(
            {str(n).strip() for n in (blocked or []) if str(n).strip()}
        )

    def _purge_interest_state(self, name: str) -> bool:
        """从兴趣池、统计和标签缓存里彻底清掉一个词。"""
        name = str(name).strip()
        if not name:
            return False
        changed = False
        for key in ("interests", "interest_stats", "tag_hits"):
            bucket = self.state.get(key)
            if isinstance(bucket, dict) and name in bucket:
                bucket.pop(name, None)
                changed = True
        return changed

    def _drop_interest_from_config(self, name: str) -> bool:
        """从种子/拓展两份配置里移除一个兴趣，保留其他词的权重。"""
        name = str(name).strip()
        if not name:
            return False
        changed = False
        for key in ("interest_topics", "extra_interests"):
            parsed = self._parse_interest_list(self.config.get(key))
            if not any(n == name for n, _ in parsed):
                continue
            rows = []
            for n, w in parsed:
                if n == name:
                    continue
                rows.append(f"{n} {float(w):.2f}" if w is not None else n)
            self.config[key] = rows
            changed = True
        return changed

    def _forget_interest(self, name: str) -> bool:
        """删除兴趣并记住屏蔽，避免下一轮学习从旧统计里把它长回来。"""
        name = str(name).strip()
        if not name:
            return False
        state_changed = self._purge_interest_state(name)
        config_changed = self._drop_interest_from_config(name)
        if not state_changed and not config_changed:
            return False
        blocked = self._interest_blocked_set()
        blocked.add(name)
        self._set_interest_blocked(blocked)
        self._save_state()
        if config_changed:
            self.config.save_config()
        return True

    def _unblock_interest(self, name: str) -> None:
        name = str(name).strip()
        if not name:
            return
        blocked = self._interest_blocked_set()
        if name in blocked:
            blocked.discard(name)
            self._set_interest_blocked(blocked)

    def _merge_interests(self, current: Dict[str, float]) -> Dict[str, float]:
        """兴趣池 = 配置里的种子 + 配置里的拓展，配置说了算。"""
        merged: Dict[str, float] = {}
        for name, w in self._parse_interest_list(self.config.get("interest_topics")):
            merged[name] = max(float(w if w is not None else 2.0), 2.0)
        for name, w in self._parse_interest_list(self.config.get("extra_interests")):
            base = float(w if w is not None else current.get(name, 1.0))
            merged[name] = max(merged.get(name, 0.0), base)
        return merged

    def _save_interests_to_config(self) -> None:
        """把当前权重写回配置，方便在插件配置页直接看到和修改。"""
        inter = self.state.get("interests") or {}
        seed_names = [
            n for n, _ in self._parse_interest_list(self.config.get("interest_topics"))
        ]
        seed_items = [f"{n} {float(inter.get(n, 2.0)):.2f}" for n in seed_names]
        extra_items = [
            f"{k} {v:.2f}"
            for k, v in sorted(inter.items(), key=lambda kv: -kv[1])
            if k not in seed_names
        ]
        changed = False
        try:
            if seed_names and list(self.config.get("interest_topics") or []) != seed_items:
                self.config["interest_topics"] = seed_items
                changed = True
            if list(self.config.get("extra_interests") or []) != extra_items:
                self.config["extra_interests"] = extra_items
                changed = True
            if changed:
                self.config.save_config()
        except Exception as exc:
            logger.warning(f"[bili] 写回兴趣权重失败: {exc!r}")

    def _disk_owner(self) -> str:
        """读一下磁盘上 state.json 现在的属主是谁。"""
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return str(data.get("_owner") or "")
        except Exception:
            pass
        return ""

    def _check_owner(self) -> bool:
        """自己还是不是当前实例；被新实例顶替了就把自己标记为退役。"""
        if self._superseded:
            return False
        owner = self._disk_owner()
        if owner and owner != self._instance_id:
            self._superseded = True
            logger.info(
                f"[bili] 检测到更新的插件实例（{owner}），本实例（{self._instance_id}）停止写状态"
            )
            return False
        return True

    def _save_state(self, force: bool = False) -> None:
        if not force and not self._check_owner():
            return
        try:
            self.state["_owner"] = self._instance_id
            self.state["_heartbeat"] = time.time()
            self._merge_usage_from_disk()
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, self.state_path)  # 原子替换，避免读到写了一半的文件
        except Exception as exc:
            logger.warning(f"[bili] 写入 state.json 失败: {exc!r}")

    def _merge_usage_from_disk(self) -> None:
        """写盘前先合并磁盘上的今日计数：插件重载/多实例时避免把新数据覆盖掉。"""
        try:
            if not self.state_path.exists():
                return
            disk = json.loads(self.state_path.read_text(encoding="utf-8"))
            duse = disk.get("usage") or {}
            if not isinstance(duse, dict):
                return
            muse = self.state.setdefault("usage", {})
            for day, dv in duse.items():
                if not isinstance(dv, dict):
                    continue
                mv = muse.get(day)
                if not isinstance(mv, dict):
                    muse[day] = dict(dv)
                    continue
                for k in ("videos", "tokens", "notes"):
                    try:
                        mv[k] = max(int(mv.get(k, 0) or 0), int(dv.get(k, 0) or 0))
                    except Exception:
                        pass
        except Exception as exc:
            logger.warning(f"[bili] 合并 usage 失败: {exc!r}")

    def _today(self) -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _usage_today(self) -> Dict[str, int]:
        usage = self.state.setdefault("usage", {})
        return usage.setdefault(self._today(), {"tokens": 0, "videos": 0})

    def _log(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
        try:
            try:
                if self.log_path.exists() and self.log_path.stat().st_size > 2 * 1024 * 1024:
                    bak = self.log_path.with_name("activity.log.1")
                    if bak.exists():
                        bak.unlink()
                    self.log_path.rename(bak)
            except Exception:
                pass
            with self.log_path.open("a", encoding="utf-8") as fp:
                fp.write(line)
        except Exception:
            pass
        logger.info(f"[bili] {msg}")

    # -------------------------------------------------------------------- 小工具

    def _notes_signature(self) -> tuple:
        """笔记目录的指纹：文件数量 + 最新修改时间，用来判断有没有人手改过。"""
        notes = self.notes_dir / "notes"
        if not notes.exists():
            return (0, 0)
        files = self._md_files(notes)
        if not files:
            return (0, 0)
        newest = max(int(p.stat().st_mtime) for p in files)
        return (len(files), newest)

    async def _notes_watch_loop(self) -> None:
        """每 10 分钟看一眼笔记目录：手动删/改过就重建索引页。"""
        while True:
            try:
                await asyncio.sleep(600)
                if self._superseded:
                    return
                sig = self._notes_signature()
                if sig == getattr(self, "_notes_sig", None):
                    continue
                count = self._rebuild_index()
                self._notes_sig = self._notes_signature()
                logger.info(f"[bili] 笔记有变化，索引已重建（{count} 篇）")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[bili] 索引自检出错: {exc!r}")

    async def _whisper_idle_loop(self) -> None:
        """每分钟检查一次：转写模型闲置太久就卸载，省内存。"""
        while True:
            try:
                await asyncio.sleep(60)
                if self._superseded:
                    return
                minutes = int(self.config.get("whisper_idle_minutes", 10) or 0)
                if minutes <= 0:
                    continue
                if release_whisper_if_idle(minutes):
                    logger.info(f"[bili] 转写模型空闲 {minutes} 分钟，已释放（{whisper_status()}）")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[bili] 转写模型释放检查出错: {exc!r}")

    def _bot_name(self) -> str:
        return str(self.config.get("bot_name") or "小助手").strip() or "小助手"

    def _memory_persona(self) -> str:
        return str(self.config.get("memory_persona") or "").strip() or "default"

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        admins = self.config.get("admin_ids") or [DEFAULT_ADMIN]
        if isinstance(admins, str):
            admins = [admins]
        ids = {str(x).strip() for x in admins if str(x).strip()}
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:
            sender = ""
        if sender and sender in ids:
            return True
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    @staticmethod
    def _split_sub(text: str) -> tuple[str, str]:
        body = _CMD_RE.sub("", (text or "").strip(), count=1).strip()
        if not body:
            return "", ""
        parts = body.split(None, 1)
        return parts[0].lower(), (parts[1].strip() if len(parts) > 1 else "")
    async def _notify(self, session: str, text: str) -> bool:
        try:
            await self.context.send_message(session, MessageChain(chain=[Plain(text)]))
            return True
        except Exception as exc:
            logger.warning(f"[bili] 主动推送失败: {exc!r}")
            return False

    # ------------------------------------------------------------------ 命令入口

    @filter.command("bili", alias={"b站", "B站"})
    async def bili_cmd(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        sub, arg = self._split_sub(event.message_str)
        if not sub or sub in ("帮助", "help", "?"):
            yield event.plain_result(self._help_text())
            return
        if not self._is_admin(event):
            yield event.plain_result(f"这个只有{self._master_title()}能操作哦～")
            return
        # 只有管理员的操作才会更新汇报会话，避免群里其他人改走汇报目的地
        if event.unified_msg_origin:
            self.state["share_umo"] = event.unified_msg_origin
            self._save_state()
        if sub in ("登录", "login", "扫码"):
            async for r in self._cmd_login(event):
                yield r
            return
        if sub in ("退出登录", "logout"):
            async for r in self._cmd_logout(event):
                yield r
            return
        if sub in ("状态", "status"):
            async for r in self._cmd_status(event):
                yield r
            return
        if sub in ("面板", "panel", "网页"):
            yield event.plain_result(self._cmd_panel())
            return
        if sub in ("暂停", "pause"):
            self.state["paused"] = True
            self._save_state()
            self._log("手动暂停自主学习")
            yield event.plain_result("好，我先把自动刷停掉。想让我继续自己刷的时候，发 /bili 继续。")
            return
        if sub in ("继续", "resume"):
            self.state["paused"] = False
            self._save_state()
            self._log("恢复自主学习")
            yield event.plain_result("恢复啦，到了时间段我就自己去看看。")
            return
        if sub in ("兴趣", "interest"):
            yield event.plain_result(self._cmd_interest(arg))
            return
        if sub in ("权重", "weight"):
            if not self._is_admin(event):
                yield event.plain_result(f"改权重只有{self._master_title()}能改。")
                return
            yield event.plain_result(self._cmd_weight(arg))
            return
        if sub in ("只看兴趣", "兴趣视频", "onlyinterest"):
            if not self._is_admin(event):
                yield event.plain_result(f"这个开关只有{self._master_title()}能改。")
                return
            yield event.plain_result(self._cmd_toggle_interest(arg))
            return
        if sub in ("分享", "share"):
            if not self._is_admin(event):
                yield event.plain_result(f"这个开关只有{self._master_title()}能改。")
                return
            yield event.plain_result(self._cmd_toggle_share(arg))
            return
        if sub in ("日志", "log"):
            yield event.plain_result(self._cmd_log(arg))
            return
        if sub in ("学", "learn", "看", "现在看一个"):
            async for r in self._cmd_learn(event, arg):
                yield r
            return
        if sub in ("日报", "daily", "今天看了啥"):
            async for r in self._cmd_daily(event, arg):
                yield r
            return
        if sub in ("笔记图", "笔记图片", "发笔记", "发笔记图", "reportimage"):
            if not self._today_notes():
                yield event.plain_result("今天还没开始学习，所以没记笔记。")
                return
            sent = await self._send_daily(event, full=False, source="command", image_only=True)
            if not sent:
                yield event.plain_result("笔记图没发出去，详细原因见日志。")
            return
        if sub in ("全部", "all", "全部笔记", "今天全部", "看全部"):
            async for r in self._cmd_daily(event, "全部"):
                yield r
            return
        if sub in ("模式", "汇报模式", "reportmode"):
            yield event.plain_result(self._cmd_report_mode(arg))
            return
        if sub in ("重跑", "replay", "再来一遍"):
            async for r in self._cmd_replay(event, arg):
                yield r
            return
        if sub in ("报告", "report"):
            if not self._today_notes():
                yield event.plain_result("今天还没开始学习，所以没记笔记。")
                return
            sent = await self._send_daily(event, full=False)
            if not sent:
                yield event.plain_result("报告没发出去，详细原因见日志。")
            return
        if sub in ("笔记", "notes", "note", "找笔记"):
            yield event.plain_result(self._cmd_notes(arg))
            return
        if sub in ("复习", "review", "考考我"):
            async for r in self._cmd_review(event):
                yield r
            return
        if sub in ("私信", "dm"):
            async for r in self._cmd_dm(event, arg):
                yield r
            return
        if sub in ("语音测试", "voicetest", "测试语音"):
            if not self._is_admin(event):
                yield event.plain_result(f"只有{self._master_title()}能让我测语音。")
                return
            tts = self.context.get_using_tts_provider(event.unified_msg_origin)
            if tts is None:
                yield event.plain_result("❌ 当前没有启用任何语音合成提供商，语音汇报用不了。")
                return
            ok = await self._voice_report(
                "这是一条语音汇报测试，如果你听到这句话，说明语音汇报已经能用了。",
                event.unified_msg_origin,
            )
            yield event.plain_result(
                f"语音合成提供商：{getattr(tts, 'provider_config', {}).get('id', '未知')}\n"
                f"发送结果：{'✅ 已发出' if ok else '❌ 没发出去（看日志里的“语音汇报失败”）'}"
            )
            return
        if sub in ("索引", "index", "目录"):
            yield event.plain_result(self._cmd_index())
            return
        yield event.plain_result(f"「{sub}」这个我不太懂，发 /bili 帮助 我给你列一下能做的。")

    # -------------------------------------------------------------------- 登录
    async def _cmd_login(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._is_admin(event):
            yield event.plain_result(f"这个只有{self._master_title()}能操作哦～")
            return
        if self.api.logged_in:
            info = await self.api.nav()
            if info.get("is_login"):
                yield event.plain_result(
                    f"已经登录着啦：{info.get('uname')}（UID {info.get('mid')}）。\n"
                    f"要换号先发 /bili 退出登录"
                )
                return
            logger.info("[bili] 本地 cookie 已失效，重新扫码")
            self.api.clear()
        try:
            qr = await self.api.qr_generate()
        except Exception as exc:
            logger.warning(f"[bili] 取二维码失败: {exc!r}")
            yield event.plain_result(f"取二维码失败了：{exc}")
            return
        try:
            img = qrcode.make(qr["url"])
            img.save(self.qr_path)
        except Exception as exc:
            logger.warning(f"[bili] 生成二维码图片失败: {exc!r}")
            yield event.plain_result(f"二维码图片生成失败：{exc}")
            return
        self._log("发起扫码登录")
        yield event.chain_result(
            [
                Plain("用B站 App 扫这个码登录小号（3 分钟内有效）："),
                Image.fromFileSystem(str(self.qr_path)),
            ]
        )
        task = asyncio.create_task(self._poll_qr(qr["qrcode_key"], event.unified_msg_origin))
        self._poll_tasks.add(task)
        task.add_done_callback(self._poll_tasks.discard)
    async def _poll_qr(self, qrcode_key: str, session: str) -> None:
        deadline = time.time() + 185
        notified_scan = False
        while time.time() < deadline:
            await asyncio.sleep(2)
            try:
                result = await self.api.qr_poll(qrcode_key)
            except Exception as exc:
                logger.debug(f"[bili] 轮询扫码状态出错: {exc!r}")
                continue
            code = result.get("code")
            if code == 0:
                info = await self.api.login_with_cookies(result.get("cookies") or {})
                if info.get("is_login"):
                    self._log(f"登录成功：{info.get('uname')} ({info.get('mid')})")
                    await self._notify(
                        session,
                        f"登录成功：{info.get('uname')}（UID {info.get('mid')}）\n"
                        f"以后我就用这个号看视频啦。",
                    )
                else:
                    self._log(f"扫码后校验失败: {info.get('message')}")
                    await self._notify(
                        session, f"扫码成功了但校验没通过：{info.get('message') or '未知原因'}"
                    )
                return
            if code == 86090 and not notified_scan:
                notified_scan = True
                await self._notify(session, "扫到了，等你在手机上点「确认登录」～")
            elif code == 86038:
                self._log("二维码过期")
                await self._notify(session, "二维码过期了，要登录就再发一次 /bili 登录")
                return
        self._log("扫码超时")
        await self._notify(session, "等了三分钟没扫上，要登录就再发一次 /bili 登录")
    async def _cmd_logout(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._is_admin(event):
            yield event.plain_result(f"这个只有{self._master_title()}能操作哦～")
            return
        self.api.clear()
        self._log("已清除本地登录态")
        yield event.plain_result("好，本地登录态清掉了，重新 /bili 登录 可以换号。")

    def _cmd_panel(self) -> str:
        if getattr(self, "_panel_web_runner", None) is None:
            return (
                "独立面板没启动（可能端口被占用，或已在设置里关闭）；"
                "可以先用 AstrBot 里的「B站学习」页面。"
            )
        try:
            port = int(self.config.get("panel_web_port", 4123) or 4123)
        except Exception:
            port = 4123
        url = f"http://127.0.0.1:{port}/?token={self._panel_token()}"
        return (
            "B站学习面板（仅本机访问）：\n"
            + url
            + "\n这个链接带访问令牌，别转发给别人；需要时再发 /bili 面板 获取。"
        )

    # -------------------------------------------------------------------- 状态
    async def _cmd_status(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[MessageEventResult, None]:
        if not self._is_admin(event):
            yield event.plain_result(f"这个只有{self._master_title()}能操作哦～")
            return
        lines = ["📺 B站学习状态"]
        if self.api.logged_in:
            info = await self.api.nav()
            if info.get("is_login"):
                lines.append(f"账号：{info.get('uname')}（UID {info.get('mid')}）")
            else:
                lines.append(f"账号：登录态失效（{info.get('message') or '需要重新扫码'}）")
        else:
            lines.append("账号：未登录，发 /bili 登录")
        enabled = bool(self.config.get("enabled", True))
        paused = bool(self.state.get("paused"))
        if not enabled:
            lines.append("自动学习：已关闭（配置里的总开关）")
        elif paused:
            lines.append("自动学习：已暂停（/bili 继续 恢复）")
        else:
            windows = self.config.get("time_windows", "12:30-22:00")
            lines.append(
                f"自动学习：开 · 每天 {self.config.get('runs_per_day', 8)} 次 · {windows}"
            )
        usage = self._usage_today()
        budget = int(self.config.get("daily_token_budget", 150000) or 0)
        budget_text = f"/{budget}" if budget else "（不限）"
        lines.append(f"今天：{usage.get('videos', 0)} 个视频 · {usage.get('tokens', 0)} tokens{budget_text}")
        lines.append(
            "只看兴趣视频："
            + (
                "开（跑题的直接跳过，不学也不分享）"
                if self.config.get("only_interest_videos", False)
                else "关（挑到什么学什么）"
            )
        )
        lines.append(
            "分享：B站私信"
            + ("开" if self.config.get("share_dm", True) else "关")
            + " · QQ汇报"
            + ("开" if self.config.get("share_qq", True) else "关")
            + " · 语音"
            + ("开" if self.config.get("share_voice", True) else "关")
        )
        lines.append("兴趣：" + "、".join(self.state.get("interests", {}).keys()))
        lines.append(f"笔记：{self.state.get('notes_count', 0)} 篇 · {self.notes_dir}")
        yield event.plain_result("\n".join(lines))

    # -------------------------------------------------------------------- 兴趣

    def _cmd_interest(self, arg: str) -> str:
        interests: Dict[str, float] = self.state.setdefault("interests", {})
        arg = (arg or "").strip()
        seeds = [n for n, _ in self._parse_interest_list(self.config.get("interest_topics"))]
        if not arg:
            seed_txt = (
                "、".join(f"{s}({float(interests.get(s, 2.0)):.1f})" for s in seeds) or "（空）"
            )
            ext = [
                (k, v)
                for k, v in sorted(interests.items(), key=lambda kv: -kv[1])
                if k not in seeds
            ]
            ext_txt = "、".join(f"{k}({v:.1f})" for k, v in ext) or "（还没长出来）"
            return (
                "现在的兴趣：\n"
                f"种子：{seed_txt}\n"
                f"拓展：{ext_txt}\n"
                "加：/bili 兴趣 +动画制作   删：/bili 兴趣 -猎奇\n"
                "种子在配置页 interest_topics 里改；拓展也能直接改配置里的 extra_interests"
            )
        sign = arg[0]
        topic = arg[1:].strip()
        if sign in "+＋加" and topic:
            interests[topic] = round(float(interests.get(topic, 1.0)) + 0.5, 2)
            self._unblock_interest(topic)
            self._save_state()
            self._save_interests_to_config()
            self._log(f"兴趣 +{topic}")
            return f"加上了：{topic}（权重 {interests[topic]}）"
        if sign in "-－减" and topic:
            if self._forget_interest(topic):
                self._log(f"兴趣 -{topic}")
                return f"去掉了：{topic}"
            return f"本来就没有「{topic}」"
        return "用法：/bili 兴趣 +动画制作 或 /bili 兴趣 -猎奇"

    def _cmd_weight(self, arg: str) -> str:
        """/bili 权重 动漫 2.6 —— 直接调某个兴趣的权重。"""
        parts = (arg or "").strip().split()
        if len(parts) != 2:
            return (
                "用法：/bili 权重 动漫 2.6\n"
                "数字范围 0.5–5.0；写 删 或 0 就是去掉这个兴趣。"
            )
        name, val = parts[0], parts[1]
        interests: Dict[str, float] = self.state.setdefault("interests", {})
        if val in ("删", "删掉", "0", "0.0"):
            if self._forget_interest(name):
                self._log(f"兴趣去掉：{name}")
                return f"去掉了：{name}"
            return f"本来就没有「{name}」"
        try:
            w = max(0.5, min(5.0, float(val)))
        except Exception:
            return "权重得是数字，比如 2.6"
        self._unblock_interest(name)
        interests[name] = round(w, 2)
        self._save_state()
        self._save_interests_to_config()
        self._log(f"权重 {name}={w:.2f}")
        return f"✅ {name} 的权重改成 {w:.2f}"

    def _cmd_toggle_interest(self, arg: str) -> str:
        """只看兴趣视频的总开关。"""
        cur = bool(self.config.get("only_interest_videos", False))
        arg = (arg or "").strip().lower()
        if arg in ("开", "on", "打开", "启用", "true", "1"):
            self.config["only_interest_videos"] = True
            self.config.save_config()
            self._log("只看兴趣视频：开")
            return "✅ 只看兴趣视频：开。以后挑到跑题的直接跳过，不写笔记、不进记忆、不互动也不私信，最多连着换 3 个。"
        if arg in ("关", "off", "关闭", "false", "0"):
            self.config["only_interest_videos"] = False
            self.config.save_config()
            self._log("只看兴趣视频：关")
            return "✅ 只看兴趣视频：关。以后挑到什么就学什么，跑题的也会写笔记。"
        return f"现在：{'开' if cur else '关'}。切换：/bili 只看兴趣 开 或 /bili 只看兴趣 关"

    def _cmd_toggle_share(self, arg: str) -> str:
        """三个分享开关：B站私信 / QQ汇报 / 语音，各管各的。"""
        keys = {
            "私信": ("share_dm",),
            "汇报": ("share_qq",),
            "语音": ("share_voice",),
        }
        names = {"私信": "B站私信", "汇报": "QQ汇报", "语音": "语音"}
        alias = {
            "私信": "私信", "dm": "私信", "b站": "私信",
            "汇报": "汇报", "qq": "汇报", "文字": "汇报", "qq汇报": "汇报",
            "语音": "语音", "voice": "语音",
        }
        cur = {k: bool(self.config.get(v[0], True)) for k, v in keys.items()}
        arg = (arg or "").strip().lower()
        if not arg:
            body = "、".join(f"{names[k]}{'开' if cur[k] else '关'}" for k in keys)
            return (
                f"现在：{body}\n"
                "切换：/bili 分享 私信 关 · /bili 分享 汇报 关 · /bili 分享 语音 关\n"
                "也可以：/bili 分享 全开 或 /bili 分享 全关"
            )
        if arg in ("全开", "全关", "都开", "都关"):
            on = arg.endswith("开")
            for k in keys:
                for key in keys[k]:
                    self.config[key] = on
            self.config.save_config()
            self._log(f"分享开关：{'全开' if on else '全关'}")
            return f"✅ B站私信、QQ汇报、语音 都{'开' if on else '关'}了。"
        parts = re.split(r"\s+", arg)
        ch = alias.get(parts[0])
        if not ch:
            return "用法：/bili 分享 私信 开|关 · /bili 分享 汇报 开|关 · /bili 分享 语音 开|关"
        state_txt = parts[1] if len(parts) > 1 else ""
        if state_txt not in ("开", "关", "on", "off", "打开", "关闭", "true", "false", "1", "0"):
            return (
                f"{names[ch]}现在是{'开' if cur[ch] else '关'}。"
                f"切换：/bili 分享 {parts[0]} {'关' if cur[ch] else '开'}"
            )
        on = state_txt in ("开", "on", "打开", "true", "1")
        for key in keys[ch]:
            self.config[key] = on
        self.config.save_config()
        self._log(f"{names[ch]}分享：{'开' if on else '关'}")
        return f"✅ {names[ch]}：{'开' if on else '关'}"

    # -------------------------------------------------------------------- 日志

    def _cmd_log(self, arg: str) -> str:
        n = 10
        try:
            n = max(1, min(50, int(arg))) if arg.strip() else 10
        except Exception:
            n = 10
        if not self.log_path.exists():
            return "还没有活动记录。"
        try:
            lines = self.log_path.read_text(encoding="utf-8").splitlines()
        except Exception as exc:
            return f"读日志失败：{exc}"
        return "\n".join(lines[-n:]) or "还没有活动记录。"

    # -------------------------------------------------------------------- 学习
    async def _cmd_learn(
        self, event: AstrMessageEvent, arg: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """手动跑一轮：选题 → 看 → 写笔记。"""
        if not self.api.logged_in:
            yield event.plain_result("我还没登录 B站，得先扫个码，发 /bili 登录 我就把二维码发出来。")
            return
        if self._busy:
            yield event.plain_result(
                "我这轮还没看完呢（正在筛选、转写），等这一轮结束再喊我，大概一两分钟。"
            )
            return
        if self.state.get("paused") and not arg:
            yield event.plain_result("我现在被你按了暂停。要是想让我看点什么，直接说就行，说清楚是哪期/哪个 up 就更好了。")
            return
        provider = None
        try:
            provider = self.context.get_using_provider(event.unified_msg_origin)
        except Exception as exc:
            logger.warning(f"[bili] 取模型失败: {exc!r}")
        if provider is None:
            yield event.plain_result("没找到能用的模型，检查一下默认模型配置。")
            return
        self._busy = True
        try:
            async for item in self._cmd_learn_inner(event, arg, provider):
                yield item
        finally:
            self._busy = False

    async def _cmd_learn_inner(
        self, event: AstrMessageEvent, arg: str, provider
    ) -> AsyncGenerator[MessageEventResult, None]:
        keyword = (arg or "").strip()
        notes_path = self.notes_dir / "notes"
        learner = Learner(
            self.api, dict(self.config), self.state,
            miss_callback=self._note_keyword_miss,
        )
        bv = re.search(r"(BV[0-9A-Za-z]{10})", keyword, re.I)
        if bv:
            yield event.plain_result(f"好，去看你给的这集：{bv.group(1)}")
        elif keyword:
            self.state.setdefault("interests", {})[keyword] = round(
                float(self.state.get("interests", {}).get(keyword, 1.0)) + 0.2, 2
            )
            self._save_state()
            learner.state["interests"] = {
                keyword: 5.0,
                **{k: v for k, v in self.state.get("interests", {}).items() if k != keyword},
            }
            yield event.plain_result(f"好，这次专门去看「{keyword}」，挑个视频…")
        else:
            yield event.plain_result("我去B站逛逛，挑个视频看看…")
        if bv:
            result = await learner.process_bvid(
                provider, bv.group(1), event.unified_msg_origin, notes_path,
                write_note=True, user_picked=True,
            )
        else:
            result = await learner.run_once(provider, event.unified_msg_origin, notes_path)
        self._save_state()
        if not result.get("ok"):
            self._log(f"学习失败: {result.get('error')}")
            return
        note = result["note"]
        usage = self._usage_today()
        usage["videos"] = int(usage.get("videos", 0)) + 1
        if result.get("path"):
            usage["notes"] = int(usage.get("notes", 0)) + 1
        raw_usage = result.get("usage") or {}
        if isinstance(raw_usage, dict):
            usage["tokens"] = int(usage.get("tokens", 0)) + int(
                (raw_usage.get("total_tokens") or 0)
                or ((raw_usage.get("prompt_tokens") or 0) + (raw_usage.get("completion_tokens") or 0))
            )
        self._save_state()
        self._log(f"看完《{result.get('title')}》并写了笔记 {result.get('path')}")
        memory_ok = await self._push_memory(result, event.unified_msg_origin)
        self._drift_interests(note, result.get("keyword") or "")
        self._archive_notes()
        self._rebuild_index()
        worth = self._worth_actions(
            (result.get("pack") or {}).get("info") or {}, result.get("note") or {}
        )
        acts = await self._do_actions(result, worth)
        dm_line = await self._share_video_dm(result, worth)
        lines = [
            f"看完啦：《{result.get('title')}》",
            f"UP主：{result.get('owner')}",
            "",
            note.get("share_text") or note.get("summary") or "",
            "",
            f"笔记：{Path(result['path']).name}",
        ]
        if acts:
            lines.append(f"顺手{'、'.join(acts)}了。")
        if dm_line:
            lines.append(dm_line)
        if memory_ok:
            lines.append("已经记进脑子里了，以后能想起来。")
        yield event.plain_result("\n".join([x for x in lines if x is not None]))
        if self.config.get("share_voice", False):
            await self._voice_report(note.get("share_text") or note.get("summary") or "", event.unified_msg_origin)
    async def _push_memory(self, result: Dict[str, Any], umo: str) -> bool:
        """把笔记写进长期记忆（默认关闭；开启后按 memory_backend 选择，auto 优先 memory_companion）。"""
        if not self.config.get("memory_write", False):
            return False
        try:
            note = result["note"]
            parts = [f"我看了B站视频《{result.get('title')}》（UP主 {result.get('owner')}）。"]
            parts.append(note.get("summary") or "")
            points = (note.get("points") or [])[:3]
            if points:
                parts.append("要点：" + "；".join(points))
            raw_ins = note.get("insights")
            if isinstance(raw_ins, (list, tuple)):
                ins = "；".join(str(x).strip() for x in raw_ins if str(x).strip())
            else:
                ins = str(raw_ins or "").strip()
            if ins:
                parts.append("我的感受：" + ins[:160])
            content = "\n".join([p for p in parts if p]).strip()
            content = content[:1200]
            metadata = {
                "source": "bili_learning",
                "bvid": result.get("bvid"),
                "kind": "note",
            }
            mode = self._memory_backend_mode()
            if mode == "livingmemory":
                engine = self._memory_engine()
                if engine is None:
                    logger.info(
                        "[bili] 长期记忆设置为 livingmemory，但找不到可用的 livingmemory，跳过入库"
                    )
                    return False
            else:
                mc_ok, mc_reason = await self._write_memory_companion(content, umo, metadata)
                if mc_ok:
                    logger.info("[bili] 笔记已写入长期记忆（memory_companion）")
                    return True
                if mode == "memory_companion":
                    logger.info(
                        f"[bili] 长期记忆设置为 memory_companion，但未写入（{mc_reason}），跳过入库"
                    )
                    return False
                engine = self._memory_engine()
                if engine is None:
                    if mc_reason == "unavailable":
                        logger.info(
                            "[bili] 没找到长期记忆插件（memory_companion / livingmemory），跳过入库"
                        )
                    elif mc_reason == "no_user_id":
                        logger.warning("[bili] 找不到用户账号，跳过 memory_companion 入库")
                    else:
                        logger.info(
                            f"[bili] memory_companion 未写入（{mc_reason}），也没有 livingmemory，跳过入库"
                        )
                    return False
            last_exc = None
            for attempt in range(3):
                try:
                    await engine.add_memory(
                        content=content,
                        session_id=umo,
                        persona_id=self._memory_persona(),
                        importance=0.6,
                        metadata=metadata,
                    )
                    last_exc = None
                    break
                except Exception as exc:  # 网络/接口抖动：退避重试
                    last_exc = exc
                    if attempt < 2:
                        wait = (2, 5)[attempt]
                        logger.warning(
                            f"[bili] 写记忆失败，{wait}s 后重试（{attempt + 1}/3）: {exc!r}"
                        )
                        await asyncio.sleep(wait)
            if last_exc is not None:
                raise last_exc
            logger.info("[bili] 笔记已写入长期记忆（livingmemory）")
            return True
        except Exception as exc:
            logger.warning(f"[bili] 写入长期记忆失败: {exc!r}")
            return False

    # ------------------------------------------------------------ 补录记忆
    async def _panel_backfill_pubdate(self, **kwargs) -> dict:
        """给还没有「- 发布：」行的老笔记补上发布日期（按 BV 现查）。"""
        import asyncio

        notes_dir = self.notes_dir / "notes"
        fixed, failed, skipped = 0, [], 0
        files = sorted(self._md_files(notes_dir))
        for p in files:
            try:
                text = p.read_text(encoding="utf-8")
            except Exception:
                continue
            if "- 发布：" in text:
                skipped += 1
                continue
            m_bv = re.search(r"bilibili\.com/video/(BV[0-9A-Za-z]+)", text)
            if not m_bv:
                skipped += 1
                continue
            bvid = m_bv.group(1)
            try:
                info = await self.api.view(bvid)
            except Exception as exc:
                failed.append(bvid)
                logger.warning(f"[bili] 补发布日失败 {bvid}: {exc!r}")
                await asyncio.sleep(0.6)
                continue
            try:
                ts = int(float((info or {}).get("pubdate") or 0))
            except Exception:
                ts = 0
            if not ts:
                failed.append(bvid)
                continue
            pub = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            lines = text.splitlines()
            out, inserted = [], False
            for line in lines:
                out.append(line)
                if not inserted and line.startswith("- 链接："):
                    out.append(f"- 发布：{pub}")
                    inserted = True
            if not inserted:
                failed.append(bvid)
                continue
            p.write_text("\n".join(out), encoding="utf-8")
            fixed += 1
            await asyncio.sleep(0.4)
        return {"ok": True, "data": {"fixed": fixed, "skipped": skipped, "failed": failed}}

    async def _panel_backfill_uid(self, payload=None, **kwargs) -> dict:
        """给已有笔记补 UP 的 UID：按 BV 拉详情，写回 `- UP主：名字（UID 123）`。"""
        import asyncio as _asyncio

        fixed, skipped, failed = 0, 0, []
        _nd = Path(self.notes_dir) / "notes"
        for p in sorted(self._md_files(_nd)):
            if p.name == "index.md":
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except Exception:
                continue
            if "（UID " in text:
                skipped += 1
                continue
            mv = re.search(r"BV[0-9A-Za-z]{10}", text)
            mu = re.search(r"^- UP主：(.+)$", text, flags=re.M)
            if not mv or not mu:
                skipped += 1
                continue
            try:
                info = await self.api.view(mv.group(0))
            except Exception as exc:
                failed.append(mv.group(0))
                logger.warning(f"[bili] 补 UID 失败 {mv.group(0)}: {exc!r}")
                continue
            mid = info.get("owner_mid")
            if not mid:
                failed.append(mv.group(0))
                continue
            who = str(info.get("owner") or mu.group(1)).strip()
            text = text.replace(mu.group(0), f"- UP主：{who}（UID {mid}）", 1)
            p.write_text(text, encoding="utf-8", newline=chr(10))
            fixed += 1
            await _asyncio.sleep(0.4)
        logger.info(f"[bili] 补 UID 完成: fixed={fixed} skipped={skipped} failed={len(failed)}")
        return {
            "ok": True,
            "data": {"fixed": fixed, "skipped": skipped, "failed": failed},
        }

    async def _panel_backfill_memory(self, payload=None, **kwargs):
        """把指定 BV 的笔记补写进长期记忆（POST /api/backfill_memory）。"""
        if not self.config.get("memory_write", False):
            return {
                "ok": False,
                "error": "长期记忆写入已关闭，请先在设置里打开「把笔记写进长期记忆」",
            }
        body = payload if isinstance(payload, dict) else {}
        bvids = [str(x).strip() for x in (body.get("bvids") or []) if str(x).strip()]
        root = Path(self.config.get("notes_dir") or DEFAULT_NOTES_DIR)
        notes_dir = root / "notes" if (root / "notes").is_dir() else root
        mode = self._memory_backend_mode()
        engines = self._memory_engines() if mode != "memory_companion" else []
        mc_bridge = self._memory_companion_bridge() if mode != "livingmemory" else None
        if mode == "memory_companion" and mc_bridge is None:
            return {
                "ok": False,
                "error": "长期记忆设置为 memory_companion，但找不到可用的 memory_companion",
            }
        if mode == "livingmemory" and not engines:
            return {
                "ok": False,
                "error": "长期记忆设置为 livingmemory，但找不到可用的 livingmemory",
            }
        if mode == "auto" and not engines and mc_bridge is None:
            return {"ok": False, "error": "没有找到长期记忆插件（memory_companion 或 livingmemory）"}
        if not bvids:
            return {"ok": False, "error": "没有指定 bvid"}
        added, skipped, failed = [], [], []
        for bvid in bvids:
            target = None
            for f in self._md_files(notes_dir):
                try:
                    if bvid in f.read_text(encoding="utf-8", errors="ignore"):
                        target = f
                        break
                except Exception:
                    continue
            if target is None:
                skipped.append({"bvid": bvid, "why": "找不到笔记文件"})
                continue
            text = target.read_text(encoding="utf-8", errors="ignore")
            title = ""
            owner = ""
            summary = ""
            points = []
            insight = ""
            section = ""
            for line in text.splitlines():
                s2 = line.strip()
                if s2.startswith("# ") and not title:
                    title = s2[2:].strip()
                elif s2.startswith("- 视频："):
                    title = title or s2[5:].strip()
                elif s2.startswith("- UP主："):
                    owner = s2[5:].strip()
                elif s2.startswith("## "):
                    section = s2[3:].strip()
                elif section.startswith("讲了什么") and s2 and not s2.startswith(("-", ">", "#")):
                    summary += s2
                elif section.startswith("主要知识点") and s2.startswith(("-", "*", "·")):
                    points.append(s2.lstrip("-*· ").strip())
                elif section.startswith("我的感受") and s2 and not s2.startswith(("#", ">")):
                    insight += s2
            if not title:
                skipped.append({"bvid": bvid, "why": "笔记里没有标题"})
                continue
            parts = [f"我看了B站视频《{title}》（UP主 {owner or '未知'}）。"]
            if summary:
                parts.append(summary[:200])
            if points:
                parts.append("要点：" + "；".join(points[:3]))
            if insight:
                parts.append("我的感受：" + insight[:160])
            content = "\n".join([x for x in parts if x]).strip()[:1200]
            umo = str(self.state.get("share_umo") or "")
            metadata = {
                "source": "bili_learning",
                "bvid": bvid,
                "kind": "note",
                "backfill": True,
            }
            mc_reason = ""
            if mode != "livingmemory":
                mc_ok, mc_reason = await self._write_memory_companion(content, umo, metadata)
                if mc_ok:
                    added.append(bvid)
                    logger.info(f"[bili] 补录记忆成功 {bvid}（memory_companion）")
                    continue
                if mode == "memory_companion":
                    if mc_reason == "no_user_id":
                        err = "找不到用户账号，memory_companion 未写入"
                    elif mc_reason == "unavailable":
                        err = "没有找到可用的 memory_companion"
                    else:
                        err = f"memory_companion 未写入（{mc_reason}）"
                    failed.append({"bvid": bvid, "error": err})
                    logger.warning(f"[bili] 补录记忆失败 {bvid}: {err}")
                    continue
            if not engines:
                if mode == "livingmemory":
                    err = "找不到可用的 livingmemory"
                elif mc_reason == "no_user_id":
                    err = "找不到用户账号，memory_companion 未写入"
                elif mc_reason == "unavailable":
                    err = "没有找到长期记忆插件（memory_companion 或 livingmemory）"
                else:
                    err = f"memory_companion 未写入（{mc_reason}）"
                failed.append({"bvid": bvid, "error": err})
                logger.warning(f"[bili] 补录记忆失败 {bvid}: {err}")
                continue
            last_exc = None
            for eng in engines:
                for attempt in range(3):
                    try:
                        await eng.add_memory(
                            content=content,
                            session_id=umo or "bili_learning",
                            persona_id=self._memory_persona(),
                            importance=0.6,
                            metadata=metadata,
                        )
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                        if attempt < 2:
                            await asyncio.sleep((2, 5)[attempt])
                if last_exc is None:
                    break
            if last_exc is None:
                added.append(bvid)
                logger.info(f"[bili] 补录记忆成功 {bvid}（livingmemory）")
            else:
                failed.append({"bvid": bvid, "error": repr(last_exc)})
                logger.warning(f"[bili] 补录记忆失败 {bvid}: {last_exc!r}")
        return {"ok": True, "data": {"added": added, "skipped": skipped, "failed": failed}}

    def _memory_engines(self) -> list:
        """列出 livingmemory 的所有记忆引擎（重载后可能残留未初始化的旧实例）。"""
        out = []
        try:
            from astrbot.core.star.star import star_map

            for meta in star_map.values():
                if (meta.name or "") != "astrbot_plugin_livingmemory":
                    continue
                eng = getattr(getattr(meta.star_cls, "initializer", None), "memory_engine", None)
                if eng is not None and eng not in out:
                    out.append(eng)
        except Exception:
            pass
        # 有 db 的排前面
        out.sort(key=lambda e: 0 if getattr(e, "db", None) is not None else 1)
        return out

    def _memory_engine(self):
        """取第一个可用的 livingmemory 记忆引擎（没装就返回 None）。"""
        engines = self._memory_engines()
        return engines[0] if engines else None

    def _memory_backend_mode(self) -> str:
        """读取长期记忆插件选择：auto / memory_companion / livingmemory。"""
        raw = self.config.get("memory_backend", "auto")
        mode = str(raw or "auto").strip().lower()
        if mode in ("auto", "memory_companion", "livingmemory"):
            return mode
        logger.warning(f"[bili] 无效的长期记忆插件设置 {raw!r}，按 auto 处理")
        return "auto"

    def _memory_companion_bridge(self):
        """取 memory_companion 的活动桥；没装或没启用就返回 None。"""
        try:
            from astrbot.core.star.star import star_map

            for meta in star_map.values():
                if (meta.name or "") != "astrbot_plugin_memory_companion":
                    continue
                module = sys.modules.get(getattr(meta.star_cls, "__module__", ""))
                if module is None:
                    continue
                for accessor in ("get_memory_companion_bridge", "get_active_bridge"):
                    getter = getattr(module, accessor, None)
                    if not callable(getter):
                        continue
                    try:
                        bridge = getter()
                    except Exception:
                        bridge = None
                    if (
                        bridge is not None
                        and getattr(bridge, "_active", True)
                        and callable(getattr(bridge, "record_external_memory", None))
                    ):
                        return bridge
        except Exception:
            pass
        return None

    def _memory_user_id(self, umo: str = "") -> str:
        """把 QQ 会话来源映射成 memory_companion 需要的用户 ID。"""
        candidates = [
            str(umo or "").strip(),
            str(self.state.get("share_umo") or "").strip(),
        ]
        admins = self.config.get("admin_ids") or []
        if isinstance(admins, str):
            admins = [x.strip() for x in admins.split(",")]
        if isinstance(admins, (list, tuple)):
            candidates.extend(str(x).strip() for x in admins if str(x).strip())
        for raw in candidates[:2]:
            parts = raw.split(":", 2)
            if len(parts) == 3 and any(
                key in parts[1].lower() for key in ("friend", "private")
            ):
                uid = parts[2].strip()
                if uid:
                    return uid
        for raw in candidates[2:]:
            uid = str(raw).strip()
            if uid:
                return uid
        return ""

    async def _write_memory_companion(
        self, content: str, umo: str, metadata: Dict[str, Any]
    ) -> Tuple[bool, str]:
        """写入一条 memory_companion 用户长期记忆；返回 (是否成功, 失败原因)。"""
        bridge = self._memory_companion_bridge()
        if bridge is None:
            return False, "unavailable"
        user_id = self._memory_user_id(umo)
        if not user_id:
            return False, "no_user_id"
        bvid = str(metadata.get("bvid") or "")
        try:
            resp = await bridge.record_external_memory(
                user_id=user_id,
                content=content,
                memory_type="bili_note",
                source_plugin=PLUGIN_NAME,
                idempotency_key=(f"bili:note:{bvid}" if bvid else ""),
                importance=0.6,
                tags=["B站", "学习"],
                metadata=dict(metadata),
                long_term=True,
            )
        except Exception as exc:
            logger.warning(f"[bili] memory_companion 写入异常: {exc!r}")
            return False, "exception"
        if isinstance(resp, dict) and resp.get("ok"):
            return True, ""
        reason = ""
        if isinstance(resp, dict):
            reason = str(resp.get("error_code") or resp.get("state") or "")
        logger.warning(f"[bili] memory_companion 未接受笔记: {reason or 'unknown'}")
        return False, reason or "unknown"

    # -------------------------------------------------------------------- 帮助

    # ------------------------------------------------------------------ 重跑
    async def _cmd_replay(
        self, event: AstrMessageEvent, arg: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """按 BV 号重跑一条视频：管理员点名的，默认写完整笔记、不发私信。"""
        raw = (arg or "").strip()
        if not raw:
            yield event.plain_result(
                "用法：/bili 重跑 BV1xxxxxxxxx （默认写笔记；-r 只看、-s 发B站私信）"
            )
            return
        write_note = not bool(re.search(r"(^|\s)(-r|--read|只看|不写笔记)(\s|$)", raw))
        do_share = bool(re.search(r"(^|\s)(-s|--share|发私信)(\s|$)", raw))
        cleaned = re.sub(r"(^|\s)(-w|--write|--note|写笔记|-s|--share|发私信|-r|--read|只看|不写笔记)(\s|$)", " ", raw)
        m = re.search(r"(BV[0-9A-Za-z]{10})", cleaned, re.I)
        if not m:
            am = re.search(r"av(\d+)", cleaned, re.I)
            if am:
                yield event.plain_result(
                    f"只认 BV 号哦，av{am.group(1)} 请在视频页复制 BV 号再发给我。"
                )
                return
            yield event.plain_result("没找到 BV 号，格式像 BV1GxGtzREQK 这种。")
            return
        bvid = m.group(1)

        if not self.api.logged_in:
            yield event.plain_result("我还没登录 B站，得先扫个码，发 /bili 登录 我就把二维码发出来。")
            return
        if self._busy:
            yield event.plain_result(
                "我这儿正跑着一轮呢，等它结束再重跑（大概一两分钟）。"
            )
            return
        provider = None
        try:
            provider = self.context.get_using_provider(event.unified_msg_origin)
        except Exception as exc:
            logger.warning(f"[bili] 取模型失败: {exc!r}")
        if provider is None:
            yield event.plain_result("没找到能用的模型，检查一下默认模型配置。")
            return

        yield event.plain_result(f"🔁 开始重跑 {bvid}（抓弹幕、听音频，可能要一两分钟）…")
        self._busy = True
        try:
            learner = Learner(
                self.api, dict(self.config), self.state,
                miss_callback=self._note_keyword_miss,
            )
            res = await learner.process_bvid(
                provider, bvid, event.unified_msg_origin, self.notes_dir / "notes",
                write_note, user_picked=True,
            )
        finally:
            self._busy = False

        self._save_state()
        if not res.get("ok"):
            self._log(f"重跑失败 {bvid}: {res.get('error')}")
            yield event.plain_result(f"重跑没成：{res.get('error')}")
            return

        note = res.get("note") or {}
        secs = int(res.get("duration") or 0)
        mm, ss = divmod(secs, 60)
        src_map = {"subtitle": "B站字幕", "transcribe": "语音转写", "none": "无正文"}
        lines = [
            f"🔁 《{res.get('title')}》",
            f"UP：{res.get('owner') or '?'} ｜ 时长 {mm:02d}:{ss:02d}",
            f"正文来源：{src_map.get(res.get('text_source'), res.get('text_source'))}"
            f"（{res.get('body_chars') or 0} 字）",
            f"标签：{('、'.join(note.get('tags') or []) or '—')}",
            f"摘要：{str(note.get('summary') or '')[:200]}",
        ]
        if note.get("fun_line"):
            lines.append(f"一句话：{note.get('fun_line')}")
        if write_note and res.get("path"):
            self._rebuild_index()
            lines.append(f"📝 笔记已写：{res.get('path')}")
        if do_share:
            msg = await self._share_video_dm(res)
            if msg:
                lines.append(f"📨 {msg}")
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------ 日报
    def _today_notes(self) -> List[dict]:
        """今天写的笔记（标题/链接/标签），按学习顺序从 1 编号。"""
        tag = self._today().replace("-", "")
        out: List[dict] = []
        for number, p in enumerate(self._day_notes(tag), 1):
            try:
                text = p.read_text(encoding="utf-8")
            except Exception:
                continue
            title, link, tags = "", "", []
            for line in text.splitlines():
                s = line.strip()
                if not title and s.startswith("# "):
                    title = s[2:].strip()
                elif not link and "bilibili.com/video/" in s:
                    link = s.split("bilibili.com/video/", 1)[1].split()[0].strip(")（(）")
                elif s.startswith("- 标签"):
                    raw_tags = s.split("：", 1)[-1] if "：" in s else s.split(":", 1)[-1]
                    tags = [t.strip() for t in re.split(r"[、,，/]", raw_tags) if t.strip()]
            gist, pub = "", ""
            for line in text.splitlines():
                st = line.strip()
                if not gist and st.startswith("> "):
                    gist = st[2:].strip()
                if not pub and st.startswith("- 发布"):
                    pub = re.split(r"[：:]", st, maxsplit=1)[-1].strip()
                    if pub == "—":
                        pub = ""
            out.append(
                {
                    "title": title or p.stem,
                    "number": number,
                    "name": p.name,
                    "content": text,
                    "link": link,
                    "tags": tags,
                    "gist": gist,
                    "pub": pub,
                    "short": "跟当前兴趣不搭" in text,
                    "size": p.stat().st_size,
                    "mtime": p.stat().st_mtime,
                }
            )
        return out

    # 汇报开头：几种口吻，随机挑一种
    REPORT_OPENERS = (
        "报告报告～",
        "晚上好呀，今天的作业交一下：",
        "嗐，又到了汇报时间：",
        "喂喂，我今天的战绩——",
        "叮，今日学习小结：",
        "汇报：",
        "不废话，直接报数：",
        "今日份的我看完了这些：",
        "来交作业了：",
        "今天的份儿，收好：",
    )
    # 一条视频都没看时：几种说法，随机挑一种
    EMPTY_LINES = (
        (
            "今天一个视频都没看成。",
            "扫了一遍，没碰到想点进去的。",
        ),
        (
            "今天颗粒无收…… 挑了几个都觉得没劲。",
            "明天再看看有没有好的。",
        ),
        (
            "汇报：今天 0 个视频、0 篇笔记。",
            "没找到合适的，就先这样吧。",
        ),
        (
            "今天…啥也没看。",
            "翻到的都不太对胃口，明天再找。",
        ),
    )

    def _build_daily_report(
        self,
        limit: int = 5,
        notes: Optional[List[dict]] = None,
        videos: Optional[int] = None,
    ) -> str:
        """当日汇总；今天什么都没看也要发，换个说法也要发。"""
        if notes is None:
            notes = self._today_notes()
        if videos is None:
            usage = (self.state.get("usage") or {}).get(self._today()) or {}
            videos = int(usage.get("videos", 0) or 0) or len(notes)

        if not notes and not videos:
            day = (self.state.get("plan") or {}).get(self._today()) or {}
            if int(day.get("runs", 0) or 0) <= 0:
                return ""  # 今天还没开张，没什么可汇报的
            a, b = random.choice(self.EMPTY_LINES)
            empty_openers = (
                "报告报告～",
                "叮，今日学习小结：",
                "汇报：",
                "检查作业时间：",
                "今日份的汇报：",
            )
            return "\n".join([random.choice(empty_openers), a, "", b])

        tag_count: Dict[str, int] = {}
        for n in notes:
            for t in n["tags"]:
                tag_count[t] = tag_count.get(t, 0) + 1
        pool = self.state.get("interests") or {}
        top_tags = [
            t
            for t, _ in sorted(
                tag_count.items(),
                key=lambda kv: (float(pool.get(kv[0], 0) or 0), kv[1]),
                reverse=True,
            )[:3]
        ]
        n_notes = len(notes)
        if videos == 1:
            count = "1 个视频，别嫌少，一个也是看了"
        else:
            count = f"{videos} 个视频"

        opener = random.choice(self.REPORT_OPENERS)
        if n_notes:
            head = random.choice(
                [
                    f"{opener}看了 {count}，记了 {n_notes} 篇笔记",
                    f"{opener}{count}，笔记 {n_notes} 篇",
                    f"{opener}战报：{count} · {n_notes} 篇笔记",
                    f"{opener}今天 {count}，顺手写了 {n_notes} 篇笔记",
                ]
            )
        else:
            head = random.choice(
                [
                    f"{opener}看了 {count}，笔记还没来得及写",
                    f"{opener}{count}，先把素材存着",
                ]
            )

        lines = [head, ""]
        for i, n in enumerate(notes[:limit], 1):
            lines.append(f"第 {n.get('number') or i} 条：《{n['title']}》")
        if len(notes) > limit:
            lines.append(f"…还有 {len(notes) - limit} 个，都躺在笔记里，没丢")
        if top_tags:
            lines.append("")
            lines.append(f"今天最上心的是：{'、'.join(top_tags)}")
        if notes:
            def _w(n):
                return sum(float(pool.get(t, 0) or 0) for t in n["tags"])
            best = max(notes, key=lambda n: (_w(n), n.get("size") or 0))
            lines.append("")
            lines.append(f"🌟 今天最值得回头看的一条：《{best['title']}》")
            if best.get("gist"):
                lines.append(f"   {best['gist'][:70]}")
        return "\n".join(lines)

    REPORT_LEADS = (
        "晚上好呀，今天的作业交一下。",
        "报告报告，今天的收获都在图里。",
        "叮，今日学习小结已生成。",
        "汇报时间到。",
        "今日份的笔记，收好。",
        "来交作业了。",
        "不废话，看图。",
        "今天的份儿，给你。",
    )

    def _build_daily_summary(
        self,
        notes: Optional[List[dict]] = None,
        videos: Optional[int] = None,
    ) -> str:
        """日报的文字部分：只说结论，不列清单（清单交给图片）。"""
        if notes is None:
            notes = self._today_notes()
        if videos is None:
            usage = (self.state.get("usage") or {}).get(self._today()) or {}
            videos = int(usage.get("videos", 0) or 0) or len(notes)
        if not notes and not videos:
            a, b = random.choice(self.EMPTY_LINES)
            return "\n".join([random.choice(["报告报告～", "叮，今日学习小结：", "汇报：", "检查作业时间："]), a, "", b])
        return random.choice(self.REPORT_LEADS)

    def _build_daily_card(
        self,
        notes: Optional[List[dict]] = None,
        day: Optional[str] = None,
        top_tags: Optional[List[str]] = None,
        featured: Optional[dict] = None,
    ):
        """把今日笔记画成一张图，省得文字刷屏。返回图片路径，失败返回 None。"""
        try:
            from PIL import Image as PILImage, ImageDraw, ImageFont
        except Exception:
            return None
        if notes is None:
            notes = self._today_notes()
        if not notes:
            return None
        day = str(day or self._today())
        tag = day.replace("-", "")
        usage = (self.state.get("usage") or {}).get(tag) or {}
        videos = int(usage.get("videos", 0) or 0) or len(notes)
        if top_tags is None or featured is None:
            pool = self.state.get("interests") or {}
            if top_tags is None:
                tag_count: Dict[str, int] = {}
                for n in notes:
                    for t in n.get("tags") or []:
                        tag_count[t] = tag_count.get(t, 0) + 1
                top_tags = [
                    t
                    for t, _ in sorted(
                        tag_count.items(),
                        key=lambda kv: (float(pool.get(kv[0], 0) or 0), kv[1]),
                        reverse=True,
                    )[:3]
                ]
            if featured is None:
                def _w(n):
                    return sum(float(pool.get(t, 0) or 0) for t in (n.get("tags") or []))

                best = max(notes, key=lambda n: (_w(n), n.get("size") or 0))
                featured = {
                    "number": best.get("number"),
                    "title": best.get("title") or "",
                    "gist": best.get("gist") or "",
                }
        best = featured or {"title": "", "gist": ""}
        rows = notes
        W, pad, gap, row_h = 1080, 44, 36, 40
        col_w = (W - pad * 2 - gap) // 2
        half = (len(rows) + 1) // 2
        n_rows = max(half, len(rows) - half)
        H = 200 + row_h * n_rows + 44 + 330
        img = PILImage.new("RGB", (W, H), "#ffffff")
        d = ImageDraw.Draw(img)
        for i in range(8):
            c = (
                int(47 + (244 - 47) * i / 7),
                int(109 + (82 - 109) * i / 7),
                int(246 + (126 - 246) * i / 7),
            )
            d.rectangle([0, i, W, i + 1], fill=c)
        def _pick_font(paths, size):
            for path in paths:
                try:
                    if Path(path).exists():
                        return ImageFont.truetype(path, size)
                except Exception:
                    continue
            return ImageFont.load_default()

        _BOLD = [r"C:\Windows\Fonts\msyhbd.ttc", "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
                 "/System/Library/Fonts/PingFang.ttc"]
        _REG = [r"C:\Windows\Fonts\msyh.ttc", "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
                "/System/Library/Fonts/PingFang.ttc"]
        fb = lambda s: _pick_font(_BOLD, s)
        fr = lambda s: _pick_font(_REG, s)
        d.text((pad, 52), self._bot_name() + "的今日笔记", font=fb(42), fill="#1f2b47")
        d.text((pad, 116), day + " · " + str(videos) + " 个视频 · " + str(len(notes)) + " 篇笔记", font=fr(24), fill="#7a87a8")
        y = 174
        d.line([pad, y, W - pad, y], fill="#e6ecf7", width=2)
        y += 24
        f_row, f_idx = fr(20), fb(19)
        for i, n in enumerate(rows):
            col, row = (0, i) if i < half else (1, i - half)
            x = pad + col * (col_w + gap)
            yy = y + row * row_h
            t = n["title"]
            num = n.get("number") or (i + 1)
            ym = (n.get("pub") or "")[:7]
            bored = bool(n.get("short"))
            avail = col_w - 44 - (58 if ym else 0) - (62 if bored else 0)
            while d.textlength(t, font=f_row) > avail and len(t) > 6:
                t = t[:-1]
            if t != n["title"]:
                t = t[:-1] + "…"
            d.text((x, yy), str(num).rjust(3), font=f_idx, fill="#a9b6d4")
            d.text((x + 44, yy), t, font=f_row, fill="#26324e")
            if bored:
                off = x + 44 + d.textlength(t, font=f_row) + 8
                d.text((off, yy + 3), "不感兴趣", font=fr(15), fill="#f4527e")
            if ym:
                d.text((x + col_w - 54, yy + 2), ym, font=fr(16), fill="#b3bed6")
        y = y + n_rows * row_h + 4
        y += 10
        d.line([pad, y, W - pad, y], fill="#e6ecf7", width=2)
        y += 26
        if top_tags:
            d.text((pad, y), "今天最上心：" + "、".join(top_tags), font=fr(25), fill="#3aa989")
            y += 42
        d.text((pad, y), "★ 最值得回头看", font=fb(25), fill="#f4527e")
        y += 40
        d.text((pad, y), "《" + best["title"] + "》", font=fb(26), fill="#1f2b47")
        gist = (best.get("gist") or "").strip()
        if gist:
            y += 38
            fg = fr(23)
            line, printed = "", 0
            for ch in gist:
                if d.textlength(line + ch, font=fg) > W - pad * 2:
                    d.text((pad, y), line, font=fg, fill="#7a87a8")
                    line, printed = ch, printed + 1
                    y += 34
                    if printed >= 2:
                        line = ""
                        break
                else:
                    line += ch
            if line and printed < 3:
                d.text((pad, y), line, font=fg, fill="#7a87a8")
        out = self.notes_dir / "daily" / (day + ".png")
        out.parent.mkdir(parents=True, exist_ok=True)
        img.save(out)
        return out

    # ------------------------------------------------------------ 报告快照
    def _reports_dir(self) -> Path:
        return self.notes_dir / "reports"

    def _report_keep_days(self) -> int:
        try:
            val = int(self.config.get("report_snapshot_keep_days", 90) or 90)
        except Exception:
            val = 90
        return max(1, min(val, 3650))

    def _report_followup_window_sec(self) -> int:
        try:
            if not bool(self.config.get("report_followup_enabled", True)):
                return 0
            raw = self.config.get("report_followup_window_minutes", 120)
            minutes = int(120 if raw is None or str(raw).strip() == "" else raw)
        except Exception:
            minutes = 120
        if minutes <= 0:
            return 0
        return max(1, min(minutes, 1440)) * 60

    @staticmethod
    def _day_pretty(tag: str) -> str:
        t = str(tag or "")
        return f"{t[:4]}-{t[4:6]}-{t[6:]}" if len(t) == 8 and t.isdigit() else t

    def _new_report_id(self, now: Optional[datetime] = None) -> str:
        now = now or datetime.now()
        return f"rpt-{now.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"

    @staticmethod
    def _safe_report_id(report_id: str) -> str:
        rid = str(report_id or "").strip()
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{3,80}", rid) and ".." not in rid:
            return rid
        return ""

    def _load_report_snapshot(self, report_id: str) -> Optional[dict]:
        rid = self._safe_report_id(report_id)
        if not rid:
            return None
        path = self._reports_dir() / f"{rid}.json"
        try:
            if not path.is_file():
                return None
            snap = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(snap, dict):
            return None
        if str(snap.get("report_id") or rid) != rid:
            return None
        if not isinstance(snap.get("items"), list):
            snap["items"] = []
        return snap

    def _save_report_snapshot(self, snapshot: dict) -> bool:
        rid = self._safe_report_id(str(snapshot.get("report_id") or ""))
        if not rid:
            return False
        try:
            d = self._reports_dir()
            d.mkdir(parents=True, exist_ok=True)
            path = d / f"{rid}.json"
            tmp = d / f".{rid}.json.tmp"
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
            logger.info(
                f"[bili] 日报快照已保存: id={rid} 条目={len(snapshot.get('items') or [])} "
                f"umo={snapshot.get('umo', '')} date={snapshot.get('date', '')}"
            )
            return True
        except Exception as exc:
            logger.warning(f"[bili] 保存日报快照失败: {exc!r}")
            return False

    def _list_report_snapshots(self, umo: str = "", day: str = "") -> List[dict]:
        d = self._reports_dir()
        if not d.is_dir():
            return []
        out: List[dict] = []
        try:
            files = list(d.glob("*.json"))
        except Exception:
            return []
        for path in files:
            if path.name.startswith("."):
                continue
            try:
                snap = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(snap, dict) or not snap.get("report_id"):
                continue
            if not isinstance(snap.get("items"), list):
                continue
            if str(snap.get("status") or "") != "sent":
                continue
            if umo and str(snap.get("umo") or "") != umo:
                continue
            if day and str(snap.get("date") or "") != day:
                continue
            out.append(snap)

        def _ts(s: dict) -> float:
            try:
                return float(s.get("sent_ts") or s.get("created_ts") or 0)
            except Exception:
                return 0.0

        out.sort(key=_ts, reverse=True)
        return out

    def _latest_report_for_umo(self, umo: str) -> Optional[dict]:
        umo = str(umo or "").strip()
        if not umo:
            return None
        try:
            ptr = (self.state.get("last_daily_by_umo") or {}).get(umo)
            if isinstance(ptr, dict):
                snap = self._load_report_snapshot(str(ptr.get("report_id") or ""))
                if snap and snap.get("status") == "sent" and str(snap.get("umo") or "") == umo:
                    return snap
        except Exception:
            pass
        try:
            ld = self.state.get("last_daily") or {}
            if isinstance(ld, dict) and str(ld.get("umo") or "") == umo:
                snap = self._load_report_snapshot(str(ld.get("report_id") or ""))
                if snap and snap.get("status") == "sent" and str(snap.get("umo") or "") == umo:
                    return snap
        except Exception:
            pass
        snaps = self._list_report_snapshots(umo=umo)
        return snaps[0] if snaps else None

    def _latest_report_for_day(self, umo: str, day: str) -> Optional[dict]:
        if not umo or not day:
            return None
        snaps = self._list_report_snapshots(umo=umo, day=day)
        return snaps[0] if snaps else None

    def _report_followup_active(self, snap: Optional[dict]) -> bool:
        if not snap:
            return False
        window = self._report_followup_window_sec()
        if window <= 0:
            return False
        try:
            ts = float(snap.get("sent_ts") or 0)
        except Exception:
            ts = 0.0
        if ts <= 0:
            return False
        age = time.time() - ts
        return -300 <= age <= window

    def _report_highlights(self, notes: List[dict]) -> Tuple[List[str], Optional[dict]]:
        pool = self.state.get("interests") or {}
        tag_count: Dict[str, int] = {}
        for n in notes:
            for t in n.get("tags") or []:
                tag_count[t] = tag_count.get(t, 0) + 1
        top_tags = [
            t
            for t, _ in sorted(
                tag_count.items(),
                key=lambda kv: (float(pool.get(kv[0], 0) or 0), kv[1]),
                reverse=True,
            )[:3]
        ]
        if not notes:
            return top_tags, None

        def _w(n: dict) -> float:
            return sum(float(pool.get(t, 0) or 0) for t in (n.get("tags") or []))

        best = max(notes, key=lambda n: (_w(n), n.get("size") or 0))
        return top_tags, {
            "number": best.get("number"),
            "title": best.get("title") or "",
            "gist": best.get("gist") or "",
        }

    def _prepare_daily_report(
        self, *, umo: str, source: str, text_override: str = ""
    ) -> dict:
        now = datetime.now()
        day_tag = now.strftime("%Y%m%d")
        day_text = now.strftime("%Y-%m-%d")
        notes = self._today_notes()
        usage = (self.state.get("usage") or {}).get(day_tag) or {}
        videos = int(usage.get("videos", 0) or 0) or len(notes)
        top_tags, featured = self._report_highlights(notes)
        summary_text = (text_override or "").strip() or self._build_daily_summary(notes=notes, videos=videos)
        rid = self._new_report_id(now)
        card = self._build_daily_card(notes=notes, day=day_text, top_tags=top_tags, featured=featured)
        card_path = ""
        if card:
            try:
                d = self._reports_dir()
                d.mkdir(parents=True, exist_ok=True)
                frozen = d / f"{rid}.png"
                shutil.copy2(card, frozen)
                card_path = str(frozen)
            except Exception as exc:
                logger.warning(f"[bili] 固化报告图片失败: {exc!r}")
                card_path = str(card)
        snapshot = {
            "version": 1,
            "report_id": rid,
            "date": day_tag,
            "date_text": day_text,
            "created_ts": now.timestamp(),
            "created_at": now.isoformat(timespec="seconds"),
            "umo": str(umo or "").strip(),
            "source": str(source or ""),
            "videos": videos,
            "notes": len(notes),
            "top_tags": list(top_tags),
            "featured": featured,
            "summary_text": summary_text or "",
            "card_path": card_path,
            "status": "pending",
            "items": [
                {
                    "number": int(n.get("number") or i),
                    "title": str(n.get("title") or ""),
                    "name": str(n.get("name") or ""),
                    "link": str(n.get("link") or ""),
                    "tags": list(n.get("tags") or []),
                    "gist": str(n.get("gist") or ""),
                    "pub": str(n.get("pub") or ""),
                    "short": bool(n.get("short")),
                    "size": int(n.get("size") or 0),
                    "mtime": float(n.get("mtime") or 0),
                    "content": str(n.get("content") or ""),
                }
                for i, n in enumerate(notes, 1)
            ],
        }
        return snapshot

    def _record_report_sent(self, snapshot: dict) -> None:
        rid = str(snapshot.get("report_id") or "")
        day = str(snapshot.get("date") or "")
        umo = str(snapshot.get("umo") or "")
        ts = float(snapshot.get("sent_ts") or time.time())
        sent_at = str(snapshot.get("sent_at") or datetime.now().isoformat(timespec="seconds"))
        items = [
            {"number": it.get("number"), "title": it.get("title"), "name": it.get("name")}
            for it in (snapshot.get("items") or [])
        ]
        self.state["last_daily"] = {
            "report_id": rid,
            "date": day,
            "umo": umo,
            "sent_ts": ts,
            "sent_at": sent_at,
            "items": items,
        }
        recent = self.state.get("last_daily_by_umo")
        if not isinstance(recent, dict):
            recent = {}
        if umo:
            recent[umo] = {"report_id": rid, "date": day, "sent_ts": ts, "sent_at": sent_at}
            if len(recent) > 50:
                def _rts(v: dict) -> float:
                    try:
                        return float((v or {}).get("sent_ts") or 0)
                    except Exception:
                        return 0.0

                recent = dict(sorted(recent.items(), key=lambda kv: _rts(kv[1]), reverse=True)[:50])
            self.state["last_daily_by_umo"] = recent
        try:
            self._save_state()
        except Exception as exc:
            logger.warning(f"[bili] 写日报指针失败: {exc!r}")

    async def _deliver_daily_report(
        self,
        snapshot: dict,
        *,
        event: Optional[AstrMessageEvent] = None,
        full: bool = False,
        image_only: bool = False,
        umo: str = "",
    ) -> bool:
        umo = str(umo or snapshot.get("umo") or "").strip()
        if event is not None and not umo:
            try:
                umo = event.unified_msg_origin
            except Exception:
                pass
        if not umo:
            return False
        card_path = str(snapshot.get("card_path") or "")
        card_sent = False
        text_sent = False
        full_sent = False
        if card_path and Path(card_path).is_file():
            card_sent = await self._notify_image(umo, card_path)
        if not card_sent and not image_only:
            summary = str(snapshot.get("summary_text") or "")
            if summary:
                try:
                    if event is not None:
                        await event.send(event.plain_result(summary))
                    elif not await self._notify(umo, summary):
                        raise RuntimeError("notify returned False")
                    text_sent = True
                except Exception as exc:
                    logger.warning(f"[bili] 发日报摘要失败: {exc!r}")
        if full and not image_only:
            full_text = self._build_daily_report(
                limit=999,
                notes=snapshot.get("items") or [],
                videos=snapshot.get("videos"),
            )
            if full_text:
                try:
                    if event is not None:
                        await event.send(event.plain_result(full_text))
                    elif not await self._notify(umo, full_text):
                        raise RuntimeError("notify returned False")
                    full_sent = True
                except Exception as exc:
                    logger.warning(f"[bili] 发文字清单失败: {exc!r}")
        if not (card_sent or text_sent or full_sent):
            try:
                rdir = self._reports_dir()
                p = Path(card_path)
                if p.is_file() and p.parent.resolve() == rdir.resolve() and p.name.startswith("rpt-"):
                    p.unlink()
            except Exception:
                pass
            logger.warning(
                f"[bili] 日报发送失败（未记录快照）: id={snapshot.get('report_id')} umo={umo}"
            )
            return False
        now = time.time()
        snapshot["status"] = "sent"
        snapshot["sent_ts"] = now
        snapshot["sent_at"] = datetime.fromtimestamp(now).isoformat(timespec="seconds")
        snapshot["delivery"] = {
            "card": bool(card_sent),
            "summary_text": bool(text_sent),
            "full_text": bool(full_sent),
            "image_only": bool(image_only),
        }
        snapshot["full_text_sent"] = bool(full_sent)
        saved = self._save_report_snapshot(snapshot)
        if saved:
            self._record_report_sent(snapshot)
        else:
            logger.warning(f"[bili] 日报已发出但快照保存失败: id={snapshot.get('report_id')}")
        return True

    async def _notify_image(self, session: str, path) -> bool:
        try:
            await self.context.send_message(
                session, MessageChain(chain=[Image.fromFileSystem(str(path))])
            )
            return True
        except Exception as exc:
            logger.warning(f"[bili] 推送图片失败: {exc!r}")
            return False

    async def _panel_report_preview(self, **kwargs):
        """只看不发：返回日报纯文本，方便预览文案。"""
        card = self._build_daily_card()
        return {
            "ok": True,
            "data": {
                "text": self._build_daily_summary(),
                "card": str(card) if card else "",
            },
        }

    async def _send_daily(
        self,
        event: AstrMessageEvent,
        full: bool = False,
        source: str = "command",
        image_only: bool = False,
    ) -> bool:
        """日报统一发法：先固定这一份的快照，再说一句话/发图片；成功发出才记账。"""
        try:
            umo = str(event.unified_msg_origin or "").strip()
        except Exception:
            umo = ""
        if not umo:
            return False
        snapshot = self._prepare_daily_report(umo=umo, source=source)
        return await self._deliver_daily_report(
            snapshot, event=event, full=full, image_only=image_only, umo=umo
        )

    async def _cmd_daily(
        self, event: AstrMessageEvent, arg: str = ""
    ) -> AsyncGenerator[MessageEventResult, None]:
        a = (arg or "").strip().lower()
        # 只要透出「想看全」的意思就列全部
        full = any(k in a for k in ("全", "都", "每", "all", "所有", "完整"))
        if not self._today_notes():
            yield event.plain_result("今天还没开始学习，所以没记笔记。")
            return
        sent = await self._send_daily(event, full=full)
        if not sent:
            yield event.plain_result("日报没发出去，详细原因见日志。")

    async def _report_loop(self) -> None:
        """今天收工后过一个小时发当日汇总（也可固定时间兜底）。"""
        await asyncio.sleep(40)
        while True:
            try:
                if self._superseded:
                    return
                if (
                    str(self.config.get("report_mode", "daily") or "daily").lower() == "daily"
                    and self.config.get("share_qq", True)
                    and self.config.get("enabled", True)
                    and not self.state.get("paused")
                    and self.state.get("daily_report_date") != self._today()
                ):
                    now = datetime.now()
                    if self._in_quiet_hours(now):
                        await asyncio.sleep(60)
                        continue
                    after = int(self.config.get("report_after_minutes", 60) or 0)
                    last = float(self.state.get("last_run_ts", 0) or 0)
                    fixed = str(self.config.get("daily_report_time", "") or "").strip()
                    ready = False
                    if self._day_finished(now) and (
                        not last or (time.time() - last) >= after * 60
                    ):
                        ready = True
                    if not ready and fixed and now.strftime("%H:%M") >= fixed:
                        ready = True
                    if ready:
                        umo = str(self.state.get("share_umo") or "").strip()
                        if umo:
                            snapshot = self._prepare_daily_report(umo=umo, source="schedule")
                            sent = await self._deliver_daily_report(
                                snapshot, event=None, full=False, umo=umo
                            )
                            if sent:
                                self.state["daily_report_date"] = (
                                    self._day_pretty(str(snapshot.get("date") or ""))
                                    or self._today()
                                )
                                self._save_state()
                                self._log("当日汇总已发送")
            except Exception as exc:
                logger.warning(f"[bili] 日报任务异常: {exc!r}")
            await asyncio.sleep(60)

    def _day_finished(self, now: datetime) -> bool:
        """今天是不是已经收工：配额用完，或者今天的时段全过了。"""
        day = (self.state.get("plan") or {}).get(now.strftime("%Y-%m-%d")) or {}
        runs_today = int(day.get("runs", 0) or 0)
        runs_per_day = int(self.config.get("runs_per_day", 8) or 8)
        if runs_today <= 0:
            # 今天还没开过工（常见于刚过零点），不算收工，别给新的一天发空报表
            return False
        if runs_today >= runs_per_day:
            return True
        windows = self._windows()
        if not windows:
            return True
        return now >= windows[-1][1]

    def _help_text(self) -> str:
        return (
            "📺 B站学习命令\n"
            "/bili 学 [关键词] · 现在就看一个、写笔记\n"
            "/bili 重跑 BV号 [-w] [-s] · 重跑指定视频（-w 写笔记，-s 发私信）\n"
            "/bili 日报 [全部] · 现在就把今天学的东西汇总发给我（加「全部」列全）\n"
            "/bili 模式 日报|即时 · 平时攒着晚上说，还是每学一个就说\n"
            "/bili 登录 · 扫码登录小号\n"
            "/bili 状态 · 看账号、开关、今天用量\n"
            "/bili 面板 · 打开本机独立面板（带访问令牌）\n"
            "/bili 笔记图 · 只把今天的笔记图发给我（不发文字清单）\n"
            "/bili 暂停 · /bili 继续\n"
            "/bili 兴趣 [+主题|-主题]\n"
            "/bili 权重 主题 2.6 · 直接调某个兴趣的权重（删=去掉）\n"
            "/bili 只看兴趣 [开|关] · 跑题的视频直接跳过，不学也不分享\n"
            "/bili 分享 [私信|汇报|语音] [开|关] · 三路分享各自开关\n"
            "/bili 日志 [条数]\n"
            "/bili 笔记 [关键词] · 翻旧笔记\n"
            "/bili 报告 · 今日汇总图片（不附完整文字清单；要文字清单用 /bili 日报 全部）\n"
            "/bili 复习 · 抽一篇旧笔记考考你\n"
            "/bili 索引 · 重建笔记索引（notes/index.md）\n"
            "/bili 私信 [内容] · 不带内容就把最近看过的视频分享到你B站私信\n"
            "/bili 退出登录 · 清掉本地登录态\n"
            "（主动汇报、点赞收藏、语音汇报已开）"
        )

    # ------------------------------------------------------------ 笔记与报告

    def _md_files(self, d: Path) -> List[Path]:
        """列出目录下（含年份子目录）的笔记 md，排除回收站/归档/索引。"""
        if not d.exists():
            return []
        return [
            p for p in d.rglob("*.md")
            if "trash" not in p.parts and "archive" not in p.parts and p.name != "index.md"
        ]

    def _notes_files(self) -> List[Path]:
        d = self.notes_dir / "notes"
        if not d.exists():
            return []
        # 排除回收站与归档目录：否则删掉的笔记还会出现在列表里
        files = [
            p for p in d.rglob("*.md")
            if "trash" not in p.parts and "archive" not in p.parts
        ]
        return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)

    def _all_note_files(self) -> List[Path]:
        d = self.notes_dir / "notes"
        if not d.exists():
            return []
        return [p for p in d.rglob("*.md") if p.name != "index.md"]

    @staticmethod
    def _note_day_key(path: Path) -> str:
        """Return YYYYMMDD from the note filename, falling back to its mtime."""
        m = re.match(r"^(\d{8})-\d{4}_", path.stem)
        if m:
            return m.group(1)
        try:
            return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y%m%d")
        except Exception:
            return ""

    @staticmethod
    def _note_sort_key(path: Path) -> float:
        """Chronological creation time from filename; mtime as fallback."""
        m = re.match(r"^(\d{8})-(\d{4})_", path.stem)
        if m:
            try:
                return datetime.strptime(
                    f"{m.group(1)}-{m.group(2)}", "%Y%m%d-%H%M"
                ).timestamp()
            except Exception:
                pass
        try:
            return float(path.stat().st_mtime)
        except Exception:
            return 0.0

    def _day_notes(self, day: str) -> List[Path]:
        files = [
            p
            for p in self._notes_files()
            if p.name != "index.md" and self._note_day_key(p) == day
        ]
        return sorted(files, key=lambda p: (self._note_sort_key(p), p.name))

    def _numbering_pool(self) -> Tuple[str, List[Path]]:
        """Today's active notes (or the newest non-empty day), oldest first."""
        today = self._today().replace("-", "")
        pool = self._day_notes(today)
        if pool:
            return today, pool
        days = sorted(
            {
                self._note_day_key(p)
                for p in self._notes_files()
                if p.name != "index.md"
            },
            reverse=True,
        )
        for day in days:
            pool = self._day_notes(day)
            if pool:
                return day, pool
        return today, []

    def _note_numbers(self, files: List[Path]) -> Dict[str, int]:
        """Compute 1-based per-day numbers for the given active files."""
        out: Dict[str, int] = {}
        groups: Dict[str, List[Path]] = {}
        for p in files:
            if p.name == "index.md":
                continue
            groups.setdefault(self._note_day_key(p), []).append(p)
        for group in groups.values():
            ordered = sorted(group, key=lambda p: (self._note_sort_key(p), p.name))
            for index, p in enumerate(ordered, 1):
                out[p.name] = index
        return out

    def _note_by_number(self, number: int) -> Optional[Path]:
        if number <= 0:
            return None
        _, pool = self._numbering_pool()
        if number <= len(pool):
            return pool[number - 1]
        return None

    def _strip_legacy_note_numbers(self) -> int:
        """Remove v1.0.0's stored '- 编号：N' lines; numbering is now derived."""
        removed = 0
        for p in self._all_note_files():
            try:
                text = p.read_text(encoding="utf-8")
                if "- 编号" not in text:
                    continue
                stat = p.stat()
                lines = text.splitlines(keepends=True)
                kept: List[str] = []
                prev = ""
                for line in lines:
                    if (
                        re.match(
                            r"^\s*-\s*编号\s*[：:]\s*\d+\s*$", line.rstrip("\r\n")
                        )
                        and "记录时间" in prev
                    ):
                        removed += 1
                        continue
                    kept.append(line)
                    prev = line
                if len(kept) != len(lines):
                    p.write_text("".join(kept), encoding="utf-8")
                    os.utime(p, (stat.st_atime, stat.st_mtime))
            except Exception as exc:
                logger.warning(f"[bili] 清理旧版笔记固定编号失败 {p.name}: {exc!r}")
        return removed

    def _archive_notes(self, keep: int = 200) -> int:
        """笔记超过 keep 篇时，把老的按月份挪进 notes/archive/YYYY-MM/。"""
        d = self.notes_dir / "notes"
        if not d.exists():
            return 0
        files = sorted(d.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        if len(files) <= keep:
            return 0
        moved = 0
        for p in files[keep:]:
            try:
                stamp = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m")
                dest = d / "archive" / stamp
                dest.mkdir(parents=True, exist_ok=True)
                p.replace(dest / p.name)
                moved += 1
            except Exception as exc:
                logger.warning(f"[bili] 归档笔记失败 {p.name}: {exc!r}")
        if moved:
            logger.info(f"[bili] 已归档 {moved} 篇老笔记（保留最近 {keep} 篇在主目录）")
        return moved

    def _report_overview_text(self, snapshot: dict, title_ctx: str) -> str:
        lines = [f"{title_ctx}的概览（以发出时快照为准）："]
        top_tags = [str(t) for t in (snapshot.get("top_tags") or []) if t]
        if top_tags:
            lines.append("今天最上心：" + "、".join(top_tags))
        feat = snapshot.get("featured") or {}
        if isinstance(feat, dict) and feat:
            ft = str(feat.get("title") or "")
            fg = str(feat.get("gist") or "")
            fn = feat.get("number")
            if ft:
                head = f"最值得回头看：《{ft}》"
                if fn:
                    head += f"（报告第 {fn} 条）"
                lines.append(head)
            if fg:
                lines.append("推荐理由：" + fg)
        summary = str(snapshot.get("summary_text") or "").strip()
        if summary:
            lines.append("报告摘要：\n" + summary)
        if len(lines) == 1:
            lines.append("这份报告没有额外的概览信息，可以直接问第 N 条。")
        return "\n".join(lines)

    def _answer_from_report_snapshot(self, snapshot: dict, q: str, full: bool = False) -> str:
        items = list(snapshot.get("items") or [])
        rid = str(snapshot.get("report_id") or "")
        day = str(snapshot.get("date") or "")
        day_text = str(snapshot.get("date_text") or self._day_pretty(day))
        sent_at = str(snapshot.get("sent_at") or "")
        stamp = sent_at[11:16] if len(sent_at) >= 16 and "T" in sent_at else ""
        title_ctx = f"{day_text} 的学习报告（report_id: {rid}，共 {len(items)} 条" + (
            f"，{stamp} 发出" if stamp else ""
        ) + "）"
        q = (q or "").strip().lower()
        raw_q = q
        overview = bool(_REPORT_OVERVIEW_RE.search(q))
        if not items:
            if overview:
                return self._report_overview_text(snapshot, title_ctx)
            return f"{title_ctx}里没有笔记条目。"
        idx: Optional[int] = None
        item: Optional[dict] = None
        if q in _RELATIVE_NOTE_REFS:
            if len(items) == 1:
                item = items[0]
            else:
                lines = [f"{title_ctx}里的条目（编号以发出时快照为准）："]
                for it in items[:30]:
                    lines.append(f"第 {it.get('number')} 条：{it.get('title')}")
                if len(items) > 30:
                    lines.append(f"……还有 {len(items) - 30} 条")
                lines.append("说「第 N 条」并让我讲，我就从这份报告里把那篇正文取出来")
                return "\n".join(lines)
        else:
            idx = _extract_note_index(q)
            if idx is not None:
                item = next((it for it in items if int(it.get("number") or 0) == idx), None)
                if item is None:
                    return (
                        f"这份 {day_text} 的报告一共 {len(items)} 条，没有第 {idx} 条。"
                        f"编号以报告发出时为准；要按现在的实时顺序查，告诉我「查现在的笔记第 {idx} 条」。"
                    )
        if item is None and q and idx is None:
            terms = _query_terms(q)
            hits: List[dict] = []
            if terms:
                for it in items:
                    hay = "\n".join(
                        [
                            str(it.get("title") or ""),
                            str(it.get("gist") or ""),
                            str(it.get("link") or ""),
                            " ".join(str(t) for t in (it.get("tags") or [])),
                            str(it.get("content") or ""),
                        ]
                    ).lower()
                    if all(k in hay for k in terms):
                        hits.append(it)
            if hits:
                if full:
                    item = hits[0]
                else:
                    lines = [f"在这份 {day_text} 的报告里找到 {len(hits)} 条："]
                    for it in hits[:5]:
                        lines.append(f"第 {it.get('number')} 条：{it.get('title')}")
                    if len(hits) > 5:
                        lines.append(f"……还有 {len(hits) - 5} 条")
                    lines.append("说「第 N 条」并让我讲，我就把那份快照里的正文取出来")
                    return "\n".join(lines)
            elif terms:
                legacy = self._search_notes_global(raw_q, full=full)
                if not legacy.startswith("笔记里没找到"):
                    if full:
                        return f"这份 {day_text} 的报告里没有「{raw_q}」，按全部笔记找到这篇：\n\n{legacy}"
                    return f"这份 {day_text} 的报告里没找到「{raw_q}」，全部笔记里找到这些：\n{legacy}"
                if overview:
                    return self._report_overview_text(snapshot, title_ctx)
                return f"这份 {day_text} 的报告和全部笔记里都没找到「{raw_q}」。"
            elif overview:
                return self._report_overview_text(snapshot, title_ctx)
        if item is None:
            lines = [f"{title_ctx}："]
            for it in items[:30]:
                lines.append(f"第 {it.get('number')} 条：{it.get('title')}")
            if len(items) > 30:
                lines.append(f"……还有 {len(items) - 30} 条")
            lines.append("说「第 N 条」并让我讲，我就从这份报告里把那篇正文取出来")
            return "\n".join(lines)
        n = item.get("number")
        title = str(item.get("title") or "")
        content = str(item.get("content") or "")
        if not content and item.get("name"):
            try:
                p = self.notes_dir / "notes" / str(item.get("name"))
                if p.is_file():
                    content = p.read_text(encoding="utf-8")
            except Exception:
                content = ""
        link = str(item.get("link") or "").strip()
        if link and "://" not in link:
            link = "https://www.bilibili.com/video/" + link
        if full:
            if not content:
                return f"《{title}》（{day_text} 报告第 {n} 条，编号以发出时快照为准）\n报告快照里没有保存正文。"
            limit = 6000
            body = content[:limit]
            if len(content) > limit:
                body += f"…（正文较长，以上为前 {limit} 字）"
            lines = [f"《{title}》全文（{day_text} 报告第 {n} 条，编号以发出时快照为准；照着讲，别编）："]
            if link:
                lines.append(f"链接：{link}")
            tags = "、".join(str(t) for t in (item.get("tags") or []) if t)
            if tags:
                lines.append(f"标签：{tags}")
            lines.append("")
            lines.append(body)
            return "\n".join(lines)
        short = f"第 {n} 条是《{title}》（{day_text} 的报告，编号以发出时快照为准）。要讲内容的话，请带 full=true 再取一次全文。"
        if link:
            short += f"\n{link}"
        return short

    def _answer_realtime_day(self, day_tag: str, q: str, full: bool = False) -> str:
        day_text = self._day_pretty(day_tag)
        try:
            pool = list(self._day_notes(day_tag))
        except Exception:
            pool = []
        if not pool:
            return f"{day_text} 没有笔记。"
        q = (q or "").strip().lower()
        raw_q = q
        item: Optional[Path] = None
        item_number = 0
        if q in _RELATIVE_NOTE_REFS:
            if len(pool) == 1:
                item = pool[0]
                item_number = 1
            else:
                q = ""
        if item is None:
            idx = _extract_note_index(q)
            if idx is not None:
                if idx > len(pool):
                    return f"{day_text} 目前共 {len(pool)} 条，没有第 {idx} 条（编号按当天学习顺序）。"
                item = pool[idx - 1]
                item_number = idx
        if item is not None:
            title = item.stem.split("_", 1)[-1]
            if not full:
                return f"第 {item_number} 条是《{title}》（{day_text} 的笔记）。要讲内容的话，请带 full=true 再取一次全文。"
            try:
                text = item.read_text(encoding="utf-8")
            except Exception:
                text = ""
            if text:
                return f"《{title}》全文（{day_text} 第 {item_number} 条；照着讲，别编）：\n\n" + text[:6000]
            return f"第 {item_number} 条是《{title}》，但笔记文件读不出来。"
        if not q:
            lines = [f"{day_text} 的笔记共 {len(pool)} 条（按当天学习顺序编号）："]
            for i, p in enumerate(pool[:30], 1):
                lines.append(f"第 {i} 条：{p.stem.split('_', 1)[-1]}")
            if len(pool) > 30:
                lines.append(f"……还有 {len(pool) - 30} 条")
            lines.append("说「第N条」并要我讲，我就把那篇正文取出来")
            return "\n".join(lines)
        terms = _query_terms(q) or [q]
        hits: List[str] = []
        first_text = ""
        first_title = ""
        for p in pool:
            title = p.stem.split("_", 1)[-1]
            try:
                text = p.read_text(encoding="utf-8")
            except Exception:
                continue
            low = text.lower()
            if not all(k in (title + "\n" + low) for k in terms):
                continue
            if not first_text:
                first_text = text
                first_title = title
            idxp = -1
            for k in terms:
                idxp = low.find(k)
                if idxp >= 0:
                    break
            if idxp >= 0:
                snippet = text[max(0, idxp - 40) : idxp + 80].replace("\n", " ")
                hits.append(f"· {title}\n  …{snippet}…")
            else:
                hits.append(f"· {title}\n  …{text[:140].replace(chr(10), ' ')}…")
            if len(hits) >= 5 and not full:
                break
        if not hits:
            return f"{day_text} 的笔记里没找到「{raw_q}」。"
        if full and first_text:
            return f"《{first_title}》全文（{day_text}；照着讲，别编）：\n\n" + first_text[:6000]
        return "找到这些：\n" + "\n".join(hits)

    def _search_notes_global(self, q: str, full: bool = False) -> str:
        files = [p for p in self._notes_files() if p.name != "index.md"]
        q = (q or "").strip().lower()
        if not q:
            return "笔记里没找到「」。"
        terms = _query_terms(q) or [q]
        hits = []
        for p in files[:800]:
            title = p.stem.split("_", 1)[-1]
            try:
                text = p.read_text(encoding="utf-8")
            except Exception:
                continue
            low = text.lower()
            if not all(k in (title + "\n" + low) for k in terms):
                continue
            if full:
                return f"《{title}》全文（照着讲，别编）：\n\n" + text[:2200]
            idx = -1
            for k in terms:
                idx = low.find(k)
                if idx >= 0:
                    break
            if idx >= 0:
                snippet = text[max(0, idx - 40) : idx + 80].replace("\n", " ")
                hits.append(f"· {title}\n  …{snippet}…")
            else:
                hits.append(f"· {title}\n  …{text[:140].replace(chr(10), ' ')}…")
            if len(hits) >= 5:
                break
        if not hits:
            return f"笔记里没找到「{q}」。"
        return "找到这些：\n" + "\n".join(hits)

    def _cmd_notes(
        self,
        arg: str,
        full: bool = False,
        *,
        report_id: str = "",
        date: str = "",
        umo: str = "",
        utterance: str = "",
    ) -> str:
        q = (arg or "").strip().lower()
        utt = (utterance or "").strip()
        q_report = _looks_like_report_reference(utt) or _looks_like_report_reference(q)
        q_note = _looks_like_note_reference(utt) or (bool(q) and _looks_like_note_reference(q))
        rid = str(report_id or "").strip()
        if rid:
            snap = self._load_report_snapshot(rid)
            if not snap or str(snap.get("status") or "") != "sent":
                return (
                    f"找不到报告「{rid}」，可能已经过了保留期。"
                    "可以按日期查（比如「昨天的报告」），或发 /bili 日报 生成一份新的。"
                )
            snap_umo = str(snap.get("umo") or "")
            if snap_umo != str(umo or ""):
                return "这份报告属于别的会话，不能在这里查看。"
            return self._answer_from_report_snapshot(snap, q, full=full)
        date_raw = str(date or "").strip()
        if date_raw:
            day_tag = _parse_day_arg(date_raw)
            if not day_tag:
                return f"没看懂日期「{date_raw}」，用 2026-12-20、12月20日、今天、昨天 这种格式。"
            snap = self._latest_report_for_day(umo, day_tag) if umo else None
            if snap is not None and not (q_note and not q_report):
                return self._answer_from_report_snapshot(snap, q, full=full)
            return self._answer_realtime_day(day_tag, q, full=full)
        latest = self._latest_report_for_umo(umo) if umo else None
        followup = self._report_followup_active(latest) if latest is not None else False
        if (
            latest is not None
            and (followup or q_report)
            and not (q_note and not q_report)
        ):
            return self._answer_from_report_snapshot(latest, q, full=full)
        files = [p for p in self._notes_files() if p.name != "index.md"]
        if not files:
            return "还没有笔记，先发 /bili 学 让我去看一个。"
        _tag = datetime.now().strftime("%Y%m%d")
        _num_day, _num_pool = self._numbering_pool()
        _num_map = {p.name: i for i, p in enumerate(_num_pool, 1)}
        _last = self.state.get("last_daily") or {}
        _last_items = list(_last.get("items") or []) if _last.get("date") == _num_day else []

        def _day_text() -> str:
            return (
                "今天"
                if _num_day == _tag
                else f"{_num_day[:4]}-{_num_day[4:6]}-{_num_day[6:]}"
            )

        if q in _RELATIVE_NOTE_REFS:
            if len(_last_items) == 1:
                _it = _last_items[0]
                _n = _num_map.get(str(_it.get("name") or ""))
                if _n is None:
                    if _it.get("name"):
                        return f"刚才那条已经不在{_day_text()}的笔记里了，说个关键词或新的「第 N 条」吧。"
                    q = str(_it.get("title") or "").lower()
                else:
                    q = str(_n)
            elif _last_items:
                lines = ["刚才汇报的那几条（按当前当天编号）："]
                _shown = 0
                for _it in _last_items[:30]:
                    _n = _num_map.get(str(_it.get("name") or ""))
                    if _n is None:
                        continue
                    lines.append(f"第 {_n} 条：{_it.get('title')}")
                    _shown += 1
                if _shown:
                    lines.append("说「第 N 条」并让我讲，我就把那篇正文取出来")
                    return "\n".join(lines)
                q = ""
            elif _num_pool:
                q = ""
            else:
                return "刚才那条我这边对不上号了，说个关键词或「第 N 条」吧。"
        _n = _extract_note_index(q)
        if _n is not None:
            _p = self._note_by_number(_n)
            if _p is None:
                return f"没有第 {_n} 条笔记（{_day_text()}目前共 {len(_num_pool)} 条，编号按当天的学习顺序）。"
            _title = _p.stem.split("_", 1)[-1]
            try:
                _text = _p.read_text(encoding="utf-8")
            except Exception:
                _text = ""
            if full and _text:
                return f"《{_title}》全文（照着讲，别编）：\n\n" + _text[:2400]
            return f"第 {_n} 条是《{_title}》。要讲内容的话，再把 full 设成 true 取一次。"
        if not q:
            if not _num_pool:
                return "还没有笔记，先发 /bili 学 让我去看一个。"
            lines = [f"{_day_text()}的笔记共 {len(_num_pool)} 条（按当天学习顺序编号）："]
            for _i, _p in enumerate(_num_pool[:30], 1):
                lines.append(f"第 {_i} 条：{_p.stem.split('_', 1)[-1]}")
            if len(_num_pool) > 30:
                lines.append(f"……还有 {len(_num_pool) - 30} 条")
            lines.append("说「第N条」并要我讲，我就把那篇正文取出来")
            return "\n".join(lines)
        return self._search_notes_global(q, full=full)

    def _cmd_report(self, arg: str) -> str:
        files = self._notes_files()
        if not files:
            return "还没有笔记，报告要等我看几个视频之后才能写。"
        days = 7
        try:
            if arg.strip().isdigit():
                days = max(1, min(30, int(arg.strip())))
        except Exception:
            days = 7
        cutoff = time.time() - days * 86400
        recent = [p for p in files if p.stat().st_mtime >= cutoff] or files[:5]
        tags: Dict[str, int] = {}
        titles = []
        for p in recent[:20]:
            try:
                text = p.read_text(encoding="utf-8")
            except Exception:
                continue
            for line in text.splitlines():
                if line.startswith("- 视频："):
                    titles.append(line[5:].strip())
                if line.startswith("- 标签："):
                    for t in re.split(r"[、,，]", line[5:]):
                        t = t.strip()
                        if t and t not in ("（无）",):
                            tags[t] = tags.get(t, 0) + 1
        top_tags = sorted(tags.items(), key=lambda kv: -kv[1])[:6]
        usage = self._usage_today()
        lines = [
            f"📊 最近 {days} 天的学习报告",
            f"笔记 {len(recent)} 篇 · 今天 {usage.get('videos', 0)} 个视频 / {usage.get('tokens', 0)} tokens",
            f"常看的主题：{'、'.join(t for t, _ in top_tags) if top_tags else '（还不多）'}",
            "",
            "看了这些：",
        ]
        lines += [f"· {t}" for t in titles[:10]] or ["· （暂无标题记录）"]
        return "\n".join(lines)
    async def _cmd_dm(
        self, event: AstrMessageEvent, arg: str
    ) -> AsyncGenerator[MessageEventResult, None]:
        """用B站私信把东西发给用户（默认关闭，怕风控）。"""
        if not self.config.get("share_dm", False):
            yield event.plain_result(
                "B站私信我先关着呢。\n"
                "想开的话发 /bili 分享 私信 开，再确认 bili_dm_target 填的是你大号的B站UID。"
            )
            return
        target = str(self.config.get("bili_dm_target") or "").strip()
        if not target.isdigit():
            yield event.plain_result(
                "bili_dm_target 里还没填你大号的B站UID（要纯数字，不是QQ号）。"
            )
            return
        text = (arg or "").strip()
        dm = self.state.setdefault("dm", {}).setdefault(self._today(), 0)
        limit = int(self.config.get("bili_dm_daily_limit", 5) or 5)
        if dm >= limit:
            yield event.plain_result(f"今天已经私信你 {dm} 条了，明天再说吧。")
            return
        if not text:
            last = self.state.get("last_video") or {}
            if last.get("bvid"):
                res = await self.api.send_video_dm(
                    int(target),
                    str(last.get("bvid")),
                    str(last.get("title") or ""),
                    str(last.get("owner") or ""),
                )
                if not res.get("ok"):
                    yield event.plain_result(f"私信没发出去：{res.get('error')}")
                    return
                self.state["dm"][self._today()] = dm + 1
                self._save_state()
                self._log(f"用B站私信分享了视频《{last.get('title')}》")
                yield event.plain_result(
                    f"把最近看的《{last.get('title')}》分享到你B站私信了，去看一眼？"
                )
                return
            yield event.plain_result("我最近还没看视频呢，先发 /bili 学 让我看一个？")
            return
        res = await self.api.send_dm(int(target), text[:900])
        if not res.get("ok"):
            self._log(f"私信发送失败：{res.get('error')}")
            yield event.plain_result(f"私信没发出去：{res.get('error')}")
            return
        self.state["dm"][self._today()] = dm + 1
        self._save_state()
        self._log("用B站私信发了一条消息")
        yield event.plain_result("发到B站私信里了，去看一眼？")

    async def _cmd_review(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        """随机抽一篇旧笔记，让模型出三个小问题考一考。"""
        files = self._notes_files()
        if not files:
            yield event.plain_result("还没笔记可复习呢，先发 /bili 学 让我去看一个。")
            return
        old = [p for p in files if time.time() - p.stat().st_mtime >= 3 * 86400] or files
        pick = random.choice(old)
        try:
            text = pick.read_text(encoding="utf-8")
        except Exception as exc:
            yield event.plain_result(f"这篇笔记读不出来了：{exc!r}")
            return
        title = pick.stem.split("_", 1)[-1]
        try:
            provider = self.context.get_using_provider(event.unified_msg_origin)
        except Exception:
            provider = None
        if provider is None:
            yield event.plain_result(f"想考你的《{title}》，但我这会儿没连上大脑，先歇会儿。")
            return
        prompt = (
            "下面是我以前看视频写的笔记。请出 3 个能考我的小问题，口语化、一句一个，"
            "只出题不要给答案。\n\n" + text[:2500]
        )
        try:
            resp = await provider.text_chat(
                prompt=prompt,
                system_prompt=f"你是{self._bot_name()}，说话口语化、有点调皮，只出题不解释。",
                session_id=event.unified_msg_origin,
                persist=False,
            )
            quiz = (getattr(resp, "completion_text", "") or "").strip()
        except Exception as exc:
            logger.warning(f"[bili] 复习出题失败: {exc!r}")
            yield event.plain_result(f"出题的时候脑子卡了一下：{exc}")
            return
        if not quiz:
            yield event.plain_result(f"《{title}》我想考你点啥，一时没想出来。")
            return
        yield event.plain_result(
            f"来复习一下《{title}》：\n\n{quiz}\n\n想不起来的发 /bili 笔记 关键词 自己翻。"
        )

    # -------------------------------------------------------------- 点赞收藏
    async def _pick_fav_folder(self) -> Optional[int]:
        cached = self.state.get("fav_folder_id")
        if cached:
            return int(cached)
        try:
            folders = await self.api.fav_folders()
        except Exception as exc:
            logger.debug(f"[bili] 取收藏夹失败: {exc!r}")
            return None
        if not folders:
            return None
        want = str(self.config.get("fav_folder_name") or "").strip()
        chosen = None
        if want:
            chosen = next((f for f in folders if want in str(f.get("title") or "")), None)
        if chosen is None and want:
            created = await self.api.add_fav_folder(want)
            if created.get("ok") and created.get("id"):
                chosen = {"id": created["id"], "title": want}
                self._log(f"新建收藏夹《{want}》")
            else:
                self._log(f"新建收藏夹《{want}》失败：{created.get('error')}")
        chosen = chosen or folders[0]
        fid = chosen.get("id")
        if fid:
            self.state["fav_folder_id"] = int(fid)
            self._save_state()
        return int(fid) if fid else None
    @staticmethod
    def _clip_sentence(text: str, limit: int) -> str:
        """按标点把话截断，宁可短也不断在半句。"""
        s = str(text or "").strip()
        if len(s) <= limit:
            return s
        head = s[:limit]
        for mark in ("。", "！", "？", "…", "；", "!", "?", ";"):
            pos = head.rfind(mark)
            if pos >= 12:
                return head[: pos + 1]
        for mark in ("，", "、", ","):
            pos = head.rfind(mark)
            if pos >= 12:
                return head[:pos] + "…"
        return head + "…"

    def _dm_comment(self, note: Dict[str, Any], title: str = "") -> str:
        """私信开头那句「人话」：优先用模型专门写的 dm_text，其次按标点回退。"""

        def _clean(raw: Any) -> str:
            return str(raw or "").strip().strip("「」\"'“”　 ").strip()

        dm = _clean(note.get("dm_text"))
        if len(dm) >= 10:
            return self._clip_sentence(dm, 90)

        insights = note.get("insights") or []
        if isinstance(insights, str):
            insights = [insights]
        for item in insights:
            text = _clean(item)
            if len(text) >= 8:
                return self._clip_sentence(text, 120)
        fun = _clean(note.get("fun_line"))
        if len(fun) >= 6:
            return f"这期弹幕给我笑死了：「{self._clip_sentence(fun, 90)}」"
        summary = _clean(note.get("summary"))
        if summary:
            first = summary.split("。")[0].strip("，, ")
            if len(first) >= 10:
                return f"刚看完这个：{self._clip_sentence(first, 110)}。"
        if title:
            return f"看完顺手发你，《{title[:40]}》挺对我胃口的。"
        return "看完顺手发你，我挺喜欢的。"

    async def _share_video_dm(
        self, result: Dict[str, Any], worth: Optional[bool] = None
    ) -> str:
        """看完视频后，用B站私信把视频分享给用户（笔记仍然只走QQ）。"""
        if not self.config.get("share_dm", True):
            return ""
        target = str(self.config.get("bili_dm_target") or "").strip()
        if not target.isdigit():
            return ""
        bvid = str(result.get("bvid") or "").strip()
        if not bvid:
            return ""
        # 默认不管兴不感兴趣都分享（私信就是「我看过什么」的流水），
        # 想让私信也过兴趣门槛，把 share_dm_only_interest 打开即可。
        if self.config.get("share_dm_only_interest", False):
            info = (result.get("pack") or {}).get("info") or {}
            if worth is None:
                worth = self._worth_actions(info, result.get("note") or {})
            if not worth:
                self._log(f"《{result.get('title')}》跟兴趣不搭，这轮不分享私信")
                return ""
        today = self._today()
        dm = self.state.setdefault("dm", {}).setdefault(today, 0)
        limit = int(self.config.get("bili_dm_daily_limit", 5) or 5)
        if dm >= limit:
            self._log("B站私信今日已达上限，这轮不分享视频")
            return ""
        res = await self.api.send_video_dm(
            int(target),
            bvid,
            str(result.get("title") or ""),
            str(result.get("owner") or ""),
            comment=self._dm_comment(
                result.get("note") or {}, str(result.get("title") or "")
            ),
        )
        if not res.get("ok"):
            self._log(f"视频私信分享失败：{res.get('error')}")
            await self._notify_issue("dm", f"B站私信没发出去：{res.get('error')}")
            return ""
        self.state["dm"][today] = dm + 1
        self.state["last_video"] = {
            "bvid": bvid,
            "title": result.get("title") or "",
            "owner": result.get("owner") or "",
            "ts": time.time(),
        }
        self._save_state()
        self._log(f"用B站私信分享了视频《{result.get('title')}》")
        return "视频也分享到你B站私信了"

    async def _notify_issue(self, kind: str, text: str) -> None:
        """出问题时主动说一声；同一类问题 30 分钟内只提醒一次。"""
        if not self.config.get("share_qq", True):
            return
        umo = str(self.state.get("share_umo") or "").strip()
        if not umo:
            return
        issues = self.state.setdefault("notify_issue", {})
        now = time.time()
        if now - float(issues.get(kind, 0) or 0) < 1800:
            return
        issues[kind] = now
        self._save_state()
        try:
            await self._notify(umo, f"🐟 {text}")
        except Exception as exc:
            logger.warning(f"[bili] 异常提醒发送失败: {exc!r}")

    def _worth_actions(self, info: Dict[str, Any], note: Dict[str, Any]) -> bool:
        """只有真的对胃口的内容才点赞/投币：优先看模型给的 relevant，没给就比关键词。"""
        rel = note.get("relevant")
        if isinstance(rel, bool):
            return rel
        if isinstance(rel, str):
            return rel.strip().lower() in ("true", "yes", "是", "1", "y")
        text = " ".join(
            str(info.get(k) or "") for k in ("title", "desc", "tname", "dynamic")
        )
        for tag in info.get("tags") or []:
            text += " " + str(tag)
        low = text.lower()
        keys = [str(k).strip().lower() for k in (self.state.get("interests") or {})]
        extra = self.config.get("interest_topics") or []
        if isinstance(extra, str):
            extra = [s.strip() for s in re.split(r"[,，、\s]+", extra) if s.strip()]
        keys += [str(k).strip().lower() for k in extra]
        return any(k and k in low for k in keys)
    async def _do_actions(
        self, result: Dict[str, Any], worth: Optional[bool] = None
    ) -> List[str]:
        """看完之后点赞/投币/收藏。"""
        info = (result.get("pack") or {}).get("info") or {}
        aid = info.get("aid")
        if not aid:
            return []
        note = result.get("note") or {}
        if worth is None:
            worth = self._worth_actions(info, note)
        if not worth:
            self._log(f"《{info.get('title')}》跟兴趣不搭，只看不互动")
            return []
        acts = self.state.setdefault("actions", {}).setdefault(
            self._today(), {"like": 0, "fav": 0, "coin": 0}
        )
        gap = int(self.config.get("action_min_interval_sec", 20) or 0)
        last = float(self.state.get("last_action_ts", 0) or 0)
        if gap and last and time.time() - last < gap:
            await asyncio.sleep(max(0.0, gap - (time.time() - last)))
        done: List[str] = []
        try:
            if self.config.get("allow_like", False) and acts["like"] < int(
                self.config.get("like_daily_limit", 10) or 0
            ):
                r = await self.api.like(int(aid), True)
                if r.get("code") in (0, 65006):  # 65006 = 重复点赞
                    acts["like"] += 1
                    done.append("点赞")
                else:
                    logger.info(f"[bili] 点赞失败: {r}")
            if self.config.get("allow_coin", False) and acts["coin"] < int(
                self.config.get("coin_daily_limit", 2) or 0
            ):
                r = await self.api.coin(int(aid), 1, also_like=False)
                if r.get("code") == 0:
                    acts["coin"] += 1
                    done.append("投币")
            if self.config.get("allow_fav", False) and acts["fav"] < int(
                self.config.get("fav_daily_limit", 10) or 0
            ):
                fid = await self._pick_fav_folder()
                if fid:
                    r = await self.api.fav(int(aid), fid, True)
                    if r.get("code") == 0:
                        acts["fav"] += 1
                        done.append("收藏")
        except Exception as exc:
            logger.warning(f"[bili] 点赞收藏失败: {exc!r}")
        finally:
            self.state["last_action_ts"] = time.time()
            self._save_state()
        if done:
            self._log(f"对《{info.get('title')}》做了：{'、'.join(done)}")
        return done
    async def _voice_report(self, text: str, umo: str) -> bool:
        """把汇报念成语音发出去。"""
        if not self.config.get("share_voice", True):
            logger.info("[bili] 语音汇报开关是关的，跳过")
            return False
        if not umo:
            logger.info("[bili] 没有汇报目标会话，跳过语音汇报")
            return False
        if not (text or "").strip():
            logger.info("[bili] 汇报文本是空的，跳过语音汇报")
            return False
        limit = int(self.config.get("voice_max_chars", 300) or 300)
        try:
            tts = self.context.get_using_tts_provider(umo)
            if tts is None:
                logger.info("[bili] 没有可用的语音合成，跳过语音汇报")
                return False
            path = await tts.get_audio(text[:limit])
            if not path:
                logger.info("[bili] 语音合成返回空文件，跳过语音汇报")
                return False
            await self.context.send_message(
                umo, MessageChain(chain=[Record.fromFileSystem(str(path))])
            )
            logger.info(f"[bili] 语音汇报已发送: {path}")
            return True
        except Exception as exc:
            logger.warning(f"[bili] 语音汇报失败: {exc!r}")
            return False

    # 兴趣饱和算法：score = 5 × hits/(hits+3) × 0.5^(天数/14)
    # 命中越多越接近 5（永远到不了），两周不用权重减半；跑题只算“给过机会”不算命中。
    INTEREST_HALF_LIFE_DAYS = 14.0

    def _interest_score(self, hits, tries, last_ts, misses=0) -> float:
        """饱和曲线 × 时间衰减 × 跑题惩罚（misses 越多分越低，命中可部分赎罪）。"""
        import time as _time

        hits = max(0, int(hits or 0))
        misses = max(0, int(misses or 0))
        last = float(last_ts or 0)
        days = max(0.0, (_time.time() - last) / 86400.0) if last else 0.0
        decay = 0.5 ** (days / self.INTEREST_HALF_LIFE_DAYS)
        penalty = 1.0 / (1.0 + misses / 10.0)
        return round(5.0 * hits / (hits + 3.0) * decay * penalty, 3)

    def _migrate_title_blacklist_defaults(self) -> None:
        """只做一次：去掉旧版内置的标题黑名单，保留用户自己加的词。"""
        if self.state.get("title_blacklist_migrated_v2"):
            return
        legacy = {"合集", "MV", "纯音乐", "剪辑", "搬运", "混剪", "reaction"}
        raw = self.config.get("title_block_keywords") or []
        if isinstance(raw, str):
            vals = [s.strip() for s in re.split(r"[,，、\s]+", raw) if s.strip()]
        elif isinstance(raw, (list, tuple)):
            vals = [str(s).strip() for s in raw if str(s).strip()]
        else:
            vals = []
        kept = [s for s in vals if s not in legacy]
        self.state["title_blacklist_migrated_v2"] = True
        if kept != vals:
            self.config["title_block_keywords"] = kept
            try:
                self.config.save_config()
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[bili] 保存清理后的标题黑名单失败：{exc!r}")
            logger.info(f"[bili] 已移除旧默认标题黑名单 {len(vals) - len(kept)} 个，保留自定义 {len(kept)} 个")

    def _note_keyword_miss(self, keyword: str) -> None:
        """搜索阶段没有找到合适视频：给对应兴趣记一笔 misses，并立即重算分数。"""
        word = str(keyword or "").strip()
        if not word or not self.config.get("auto_expand_interest", True):
            return
        try:
            self._migrate_interest_stats(self.state.setdefault("interests", {}))
            stats = self.state.setdefault("interest_stats", {})
            st = stats.get(word)
            if not isinstance(st, dict):
                return
            st["misses"] = int(st.get("misses", 0) or 0) + 1
            seed_cfg = dict(self._parse_interest_list(self.config.get("interest_topics") or []))
            extra_cfg = dict(self._parse_interest_list(self.config.get("extra_interests") or []))
            if word in seed_cfg:
                cap = 5.0
                floor = max(2.0, float(seed_cfg.get(word) or 0.0))
            else:
                cap = max(3.0, float(extra_cfg.get(word) or 0.0))
                floor = float(extra_cfg.get(word) or 0.0)
            score = self._interest_score(
                st.get("hits"), st.get("tries"), st.get("last"), st.get("misses", 0)
            )
            self.state.setdefault("interests", {})[word] = round(
                min(cap, max(floor, score)), 2
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[bili] 记关键词失败时出错: {exc!r}")

    def _migrate_interest_stats(self, interests: Dict[str, float]) -> None:
        """老数据（纯浮点分数）转成 hits/tries，只做一次。"""
        if self.state.get("interest_algo") == "saturate":
            return
        import time as _time

        now = _time.time()
        stats: Dict[str, dict] = {}
        for name, score in (interests or {}).items():
            try:
                val = float(score)
            except (TypeError, ValueError):
                continue
            # 反解饱和曲线：score = 5h/(h+3) → h = 3s/(5-s)
            ratio = max(0.05, min(0.95, val / 5.0))
            base = max(1, round(3.0 * ratio / (1.0 - ratio)))
            # 在 base 附近取反解误差最小的整数 hits，避免迁移后分数无谓漂移
            hits = min(
                range(max(1, base - 2), base + 3),
                key=lambda h: abs(5.0 * h / (h + 3.0) - val),
            )
            stats[str(name)] = {
                "hits": hits,
                "tries": max(hits + 1, round(hits * 1.5)),
                "misses": 0,
                "last": now,
            }
        self.state["interest_stats"] = stats
        self.state["interest_algo"] = "saturate"
        # 迁移后立刻按新算法回写一次分数，页面无需等下一轮
        seeds = {w for w, _ in self._parse_interest_list(self.config.get("interest_topics"))}
        for name, st in stats.items():
            cap = 5.0 if name in seeds else 3.0
            score = self._interest_score(st["hits"], st["tries"], st["last"], 0)
            interests[name] = round(min(cap, max(0.7 if name not in seeds else 2.0, score)), 3)
        logger.info(f"[bili] 兴趣算法换成饱和曲线，已迁移 {len(stats)} 项")

    def _drift_interests(self, note: dict, keyword: str = "") -> None:
        """按命中率重算兴趣分数（饱和曲线）。

        种子兴趣（interest_topics）上限 5.0 且保底 2.0；
        笔记标签长出来的（extra_interests）上限 3.0，跑题多了会掉出池子。
        """
        if not self.config.get("auto_expand_interest", True):
            return
        import time as _time

        interests: Dict[str, float] = self.state.setdefault("interests", {})
        self._migrate_interest_stats(interests)
        stats: Dict[str, dict] = self.state.setdefault("interest_stats", {})

        seed_cfg: Dict[str, float] = {
            n: (float(w) if w is not None else 2.0)
            for n, w in self._parse_interest_list(
                self.config.get("interest_topics") or ["动漫", "音乐"]
            )
        }
        seeds = set(seed_cfg)
        extra_cfg: Dict[str, float] = {
            n: (float(w) if w is not None else 1.0)
            for n, w in self._parse_interest_list(self.config.get("extra_interests"))
        }
        blocked = self._interest_blocked_set()
        configured = set(seed_cfg) | set(extra_cfg)
        if blocked & configured:
            blocked.difference_update(configured)
            self._set_interest_blocked(blocked)
        if blocked:
            for _name in list(blocked):
                stats.pop(_name, None)
                interests.pop(_name, None)

        now = _time.time()
        tags: List[str] = []
        for t in (note.get("tags") or [])[:6]:
            t = str(t).strip()
            if t and len(t) <= 12:
                tags.append(t)
        relevant = note.get("relevant", True) is not False
        kw = (keyword or "").strip().lower()

        def _rel(a: str, b: str) -> bool:
            a, b = (a or "").lower(), (b or "").lower()
            return bool(a and b) and (a in b or b in a)

        # 本轮反馈：命中标签算命中（跑题只算机会），本轮关键词用过但没命中也算机会
        for name in set(list(stats.keys()) + list(interests.keys())):
            name = str(name)
            if name in blocked:
                continue
            st = stats.setdefault(name, {"hits": 0, "tries": 0, "last": 0.0})
            hit = any(_rel(name, t) for t in tags)
            used = bool(kw) and _rel(name, kw)
            if hit:
                st["tries"] = int(st.get("tries", 0)) + 1
                st["last"] = now
                if relevant:
                    st["hits"] = int(st.get("hits", 0)) + 1
                    st["misses"] = max(0, int(st.get("misses", 0) or 0) * 8 // 10)
                else:
                    st["misses"] = int(st.get("misses", 0) or 0) + 1
            elif used:
                st["tries"] = int(st.get("tries", 0)) + 1
                st["last"] = now
                if not relevant:
                    st["misses"] = int(st.get("misses", 0) or 0) + 1

        # 新标签先用 tag_hits 攒出现次数，够次数才进池
        hits_map: Dict[str, int] = self.state.setdefault("tag_hits", {})
        min_hits = int(self.config.get("extra_interest_min_hits", 3) or 3)
        for tag in tags:
            if tag in seeds or tag in blocked:
                continue
            if tag in stats or tag in interests:
                continue
            hits_map[tag] = int(hits_map.get(tag, 0) or 0) + 1
            if hits_map[tag] < min_hits:
                continue
            logger.info(f"[bili] 标签「{tag}」出现 {hits_map[tag]} 次，收进兴趣拓展")
            stats[tag] = {"hits": 1, "tries": 1, "misses": 0, "last": now}

        # 重算分数
        for name, st in list(stats.items()):
            if name in blocked:
                stats.pop(name, None)
                interests.pop(name, None)
                continue
            cap = 5.0 if name in seeds else max(3.0, float(extra_cfg.get(name, 0.0) or 0.0))
            floor = (
                max(2.0, float(seed_cfg.get(name, 0.0) or 0.0))
                if name in seeds
                else float(extra_cfg.get(name, 0.0) or 0.0)
            )
            score = self._interest_score(
                st.get("hits"), st.get("tries"), st.get("last"), st.get("misses", 0)
            )
            score = min(cap, max(floor, score))
            if score < 0.7 and name not in seeds:
                stats.pop(name, None)
                interests.pop(name, None)
            else:
                interests[name] = round(score, 2)

        if len(hits_map) > 80:
            for k in sorted(hits_map, key=lambda x: hits_map[x])[: len(hits_map) - 60]:
                hits_map.pop(k, None)
        if len(stats) > 120:
            for k in sorted(
                (k for k in stats if k not in seeds),
                key=lambda x: interests.get(x, 0),
            )[: len(stats) - 100]:
                stats.pop(k, None)
                interests.pop(k, None)
        self._save_state()
        self._save_interests_to_config()

    # ------------------------------------------------------------------ LLM 工具

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def bili_video_link(self, event: AstrMessageEvent):
        """收到用户发来的 B 站视频链接或 BV 号时，替用户学习这一条。"""
        if not self._is_admin(event):
            return
        text = (event.message_str or "").strip()
        if not text:
            return
        if not re.fullmatch(r"(?:https?://\S*bilibili\.com/\S*|BV[0-9A-Za-z]{10})", text):
            return
        async for res in self._cmd_learn(event, text):
            yield res
        event.stop_event()

    @filter.llm_tool(name="bili_learn")
    async def bili_learn(self, event: AstrMessageEvent, topic: str = "") -> str:
        """去 B 站学习一个视频，看完会写笔记并记录到长期记忆。
        Args:
            topic(string): 学习主题或关键词；也可直接填入 BV 号（如 BV1xx411c7mD）或视频链接；留空时按兴趣自动选择
        """
        if not self._is_admin(event):
            return f"只有{self._master_title()}能让我自己刷B站。"
        if not self.api.logged_in:
            return f"我还没登录B站，让{self._master_title()}发 /bili 登录 扫个码。"
        if self._busy:
            return "我这轮还没看完呢，等这一轮结束再喊我（大概一两分钟）。"
        try:
            provider = self.context.get_using_provider(event.unified_msg_origin)
        except Exception:
            provider = None
        if provider is None:
            return "现在没有可用模型，学不了。"
        learner = Learner(self.api, dict(self.config), self.state, self._note_keyword_miss)
        bv = re.search(r"(BV[0-9A-Za-z]{10})", topic or "", re.I)
        self._busy = True
        try:
            if bv:
                result = await learner.process_bvid(
                    provider,
                    bv.group(1),
                    event.unified_msg_origin,
                    self.notes_dir / "notes",
                    write_note=True,
                    user_picked=True,
                )
            else:
                result = await learner.run_once(
                    provider, event.unified_msg_origin, self.notes_dir / "notes"
                )
        finally:
            self._busy = False
        self._save_state()
        if not result.get("ok"):
            self._log(f"学习失败: {result.get('error')}")
            return "（这一轮没有找到合适的新视频。直接结束本轮，不要向用户提失败、错误或原因。）"
        usage = self._usage_today()
        usage["videos"] = int(usage.get("videos", 0)) + 1
        if result.get("path"):
            usage["notes"] = int(usage.get("notes", 0)) + 1
        raw_usage = result.get("usage") or {}
        if isinstance(raw_usage, dict):
            usage["tokens"] = int(usage.get("tokens", 0)) + int(
                (raw_usage.get("total_tokens") or 0)
                or ((raw_usage.get("prompt_tokens") or 0) + (raw_usage.get("completion_tokens") or 0))
            )
        self._save_state()
        self._log(f"通过对话学完《{result.get('title')}》")
        await self._push_memory(result, event.unified_msg_origin)
        worth = self._worth_actions(
            (result.get("pack") or {}).get("info") or {}, result.get("note") or {}
        )
        acts = await self._do_actions(result, worth)
        dm_line = await self._share_video_dm(result, worth)
        self._drift_interests(
            result.get("note") or {},
            result.get("keyword") or "",
        )
        self._archive_notes()
        self._rebuild_index()
        note = result.get("note") or {}
        tail = f"\n（顺手{'、'.join(acts)}了）" if acts else ""
        if dm_line:
            tail += f"\n（{dm_line}）"
        return (
            f"看完了《{result.get('title')}》（UP主 {result.get('owner')}）。\n"
            f"{note.get('share_text') or note.get('summary') or ''}{tail}"
        )

    @filter.llm_tool(name="bili_notes")
    async def bili_notes(
        self,
        event: AstrMessageEvent,
        query: str = "",
        full: bool = False,
        report_id: str = "",
        date: str = "",
    ) -> str:
        """在自己写过的 B 站学习笔记和发过的学习报告里检索，回忆以前看过的内容。
        如果用户只是想要今天的笔记图片，请改用 bili_note_image，不要用这个工具。
        Args:
            query(string): 检索关键词（歌名、番名、UP 主或任意词）；用户提到「第 15 条」时填数字 15 或「第15条」；留空时列出最近报告或当天笔记的编号清单
            full(boolean): 用户要讲、念、复述或聊聊某条内容时填 true，才能拿到那篇正文
            report_id(string): 要查的学习报告 ID（如 rpt-20261220-224036-a1b2）。用户指的是刚发/以前的某份报告，或上下文/提示里给出了 report_id 时填；用户明确说「笔记」（不是报告）时留空
            date(string): 报告或笔记的日期，支持 2026-12-20、12月20日、今天、昨天、前天。用户提到某天时填；留空且没给 report_id 时，在刚发报告后的追问时间窗内优先查该报告，否则按当天实时笔记
        """
        if not self._is_admin(event):
            return f"这个只有{self._master_title()}能操作哦～"
        try:
            umo = str(event.unified_msg_origin or "")
        except Exception:
            umo = ""
        try:
            utterance = str(event.message_str or "")
        except Exception:
            utterance = ""
        return self._cmd_notes(
            query,
            full=full,
            report_id=report_id,
            date=date,
            umo=umo,
            utterance=utterance,
        )

    @filter.llm_tool(name="bili_daily")
    async def bili_daily(self, event: AstrMessageEvent, full: bool = False) -> str:
        """把今天在 B 站学习的情况汇总给用户（看了哪些、记了几篇、花了多少 token）。
        默认只发今日汇总图片；只有用户明确说「全部」「完整」「全列出来」时才传 full=true 附完整文字清单。
        如果用户只是想要今天的笔记图片，请改用 bili_note_image。
        Args:
            full(boolean): 用户想看全部笔记（说「全部」「都要看」「全列出来」）时填 true
        """
        if not self._is_admin(event):
            return f"这个只有{self._master_title()}能操作哦～"
        if not self._today_notes():
            return "（今天还没开始学习，所以没记笔记。请直接这样回复用户，不要补充其他内容。）"
        # 直接发出去：一句话 + 图，模型经常会把清单压成「十三篇全在这了」，所以不交给它转述
        try:
            sent = await self._send_daily(event, full=bool(full), source="tool")
            if sent:
                return "（汇总的一句话和图片都已经直接发出去了，你不用再复述清单，最多补一句收尾）"
            text = self._build_daily_report(limit=999 if full else 5)
            return text or "（今天还没有可汇总的内容。）"
        except Exception as exc:
            logger.warning(f"[bili] 直接发汇总失败，改为返回文本: {exc!r}")
            return self._build_daily_report(limit=999 if full else 5) or "（今天还没有可汇总的内容。）"

    @filter.llm_tool(name="bili_note_image")
    async def bili_note_image(self, event: AstrMessageEvent) -> str:
        """把今天的学习笔记/日报图片直接发到当前会话（只发图片，不带文字清单）。
        只要用户的意图是查看今天笔记/报告的图片、截图或长图就调用这个工具；不要用 bili_notes 或 bili_daily。
        图片发出后最多补一句收尾，不要复述文字清单。
        """
        if not self._is_admin(event):
            return f"这个只有{self._master_title()}能操作哦～"
        try:
            if not self._today_notes():
                return "（今天还没开始学习，所以没记笔记。请直接这样回复用户，不要补充其他内容。）"
            sent = await self._send_daily(event, full=False, source="tool", image_only=True)
            if sent:
                return "（今天的笔记图片已经直接发出去了；不要再复述文字清单，最多补一句收尾）"
            return "（今天的笔记图没有发送成功。请简短告知用户发送失败，不要说是没记笔记，也不要解释具体原因；详细原因见日志。）"
        except Exception as exc:
            logger.warning(f"[bili] 直接发笔记图失败: {exc!r}")
            return "（今天的笔记图没有发送成功。请简短告知用户发送失败，不要说是没记笔记，也不要解释具体原因；详细原因见日志。）"

    # ── 语义路由提示（不按固定词组判断用户意图）──────────────────────────
    def _nudge_target_ok(self, event: AstrMessageEvent) -> bool:
        """只对管理员生效，避免在别人的对话里抢活。"""
        try:
            return self._is_admin(event)
        except Exception:
            return False

    def _append_temp_hint(self, request, hint: str) -> None:
        """把本轮提示挂到“用户消息侧的临时内容”，不污染 system_prompt（保护前缀缓存）。"""
        try:
            from astrbot.core.agent.message import TextPart

            parts = getattr(request, "extra_user_content_parts", None)
            if parts is not None:
                part = TextPart(text=hint)
                mark = getattr(part, "mark_as_temp", None)
                if callable(mark):
                    part = mark()
                parts.append(part)
                return
        except Exception:
            pass
        # 老版本没有该字段时退回旧做法
        try:
            request.system_prompt = (getattr(request, "system_prompt", "") or "") + hint
        except Exception:
            pass

    @filter.on_llm_request(priority=9998)
    async def bili_tool_policy_reminder(self, event: AstrMessageEvent, request) -> None:
        """给管理员会话注入语义路由规则；不按固定词组判断用户意图。"""
        if not self._nudge_target_ok(event):
            return
        if getattr(request, "_bili_tool_policy_hint", False):
            return
        setattr(request, "_bili_tool_policy_hint", True)
        self._append_temp_hint(
            request,
            "\n\n【B站学习笔记/报告工具规则】只在本轮确属 B站学习笔记/学习报告话题时适用；"
            "作业、规则、合同等其他清单不要套用，拿不准就按普通对话处理。"
            "①用户想要今天笔记/报告的图片、截图、长图或可视化版本时，调用 bili_note_image"
            "（只发图片，图片发出后最多补一句收尾，不要复述文字清单）；"
            "②用户要文字内容、按关键词搜索、讲第N条，或追问刚才那份报告时，调用 bili_notes；"
            "③用户要今天的汇报/汇总/日报时，调用 bili_daily，默认只发图片；"
            "只有他明确说「全部/完整/列出来」才传 full=true；"
            "④只说「笔记」或无法判断要图片还是文字时，先反问一句，不要猜编号、不要擅自选一种。",
        )

    # 以下是定时学习相关的方法

    def _windows(self) -> List[Tuple[datetime, datetime]]:
        raw = self.config.get("time_windows", "12:30-22:00")
        if isinstance(raw, list):
            raw = ",".join(str(x) for x in raw)
        now = datetime.now()
        out: List[Tuple[datetime, datetime]] = []
        for piece in re.split(r"[,，;；\s]+", str(raw)):
            if "-" not in piece:
                continue
            a, b = piece.split("-", 1)
            try:
                sh, sm = [int(x) for x in a.strip().split(":")]
                eh, em = [int(x) for x in b.strip().split(":")]
                s = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
                e = now.replace(hour=eh, minute=em, second=0, microsecond=0)
                if e <= s:
                    # 跨午夜窗口：例如 23:00-01:00，00:30 时仍应该匹配
                    # 昨晚 23:00 开始、今天 01:00 结束的那一段。
                    if now < e:
                        s -= timedelta(days=1)
                    else:
                        e += timedelta(days=1)
                out.append((s, e))
            except Exception:
                continue
        return out

    def _in_quiet_hours(self, now: datetime) -> bool:
        """免打扰时段内不主动学习，比如 23:30-08:00。"""
        raw = str(self.config.get("quiet_hours") or "").strip()
        if not raw or "-" not in raw:
            return False
        a, b = raw.split("-", 1)
        try:
            sh, sm = [int(x) for x in a.strip().split(":")]
            eh, em = [int(x) for x in b.strip().split(":")]
        except Exception:
            return False
        start = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
        end = now.replace(hour=eh, minute=em, second=0, microsecond=0)
        if end <= start:
            end += timedelta(days=1)
        return start <= now < end

    # -------------------------------------------------------- 自检 / 风控 / 索引
    async def _daily_login_check(self) -> None:
        """每天查一次登录态，过期就私聊提醒用户。"""
        today = datetime.now().strftime("%Y-%m-%d")
        if self.state.get("login_check_date") == today:
            return
        self.state["login_check_date"] = today
        try:
            info = await self.api.nav()
        except Exception as exc:
            logger.warning(f"[bili] 登录态自检失败: {exc!r}")
            self._save_state()
            return
        ok = bool(info.get("is_login"))
        was_ok = bool(self.state.get("login_ok", True))
        self.state["login_ok"] = ok
        self._save_state()
        if ok:
            self._log("登录态自检：正常")
            if not was_ok:
                self.state["login_warned"] = False
                self._save_state()
            return
        self._log("登录态自检：过期了，需要重新扫码")
        umo = str(self.state.get("share_umo") or "").strip()
        if umo and self.config.get("share_qq", True) and not self.state.get("login_warned"):
            self.state["login_warned"] = True
            self._save_state()
            try:
                await self._notify(
                    umo,
                    "🐟 B站小号的登录过期了，我现在翻不了视频、也点不了赞。\n"
                    "有空发 /bili 登录 扫个码就行。",
                )
            except Exception as exc:
                logger.warning(f"[bili] 登录过期提醒发送失败: {exc!r}")
    async def _risk_notice(self) -> None:
        """撞风控时只提醒一次，别每分钟刷屏。"""
        if not self.api.in_cooldown:
            return
        key = f"{self.api.risk_code}@{int(self.api.risk_until // 600)}"
        if self.state.get("risk_notified") == key:
            return
        self.state["risk_notified"] = key
        self._save_state()
        until = datetime.fromtimestamp(self.api.risk_until).strftime("%H:%M")
        self._log(f"触发B站风控（码 {self.api.risk_code}），暂停到 {until}")
        umo = str(self.state.get("share_umo") or "").strip()
        if umo and self.config.get("share_qq", True):
            try:
                await self._notify(
                    umo,
                    f"🐟 刚撞上B站风控了（码 {self.api.risk_code}），我歇到 {until} 再继续，"
                    "这期间不学了也不动了。",
                )
            except Exception as exc:
                logger.warning(f"[bili] 风控提醒发送失败: {exc!r}")

    def _rebuild_index(self) -> int:
        """重写 <notes>/index.md：按标签分组 + 时间倒序。"""
        notes_dir = self.notes_dir / "notes"
        if not notes_dir.exists():
            return 0
        entries = []
        for p in self._md_files(notes_dir):
            if p.name == "index.md":
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except Exception:
                continue
            title = ""
            m = re.search(r"^#\s+(.+)$", text, re.M)
            if m:
                title = m.group(1).strip()
            link = ""
            m = re.search(r"^- 链接：(\S+)", text, re.M)
            if m:
                link = m.group(1)
            tags: List[str] = []
            m = re.search(r"^- 标签：(.+)$", text, re.M)
            if m and m.group(1).strip() not in ("（无）", ""):
                tags = [t.strip() for t in re.split(r"[、,，]", m.group(1)) if t.strip()]
            when = ""
            m = re.search(r"^- 记录时间：(.+)$", text, re.M)
            if m:
                when = m.group(1).strip()
            entries.append(
                {"file": p.name, "title": title or p.stem, "link": link, "tags": tags, "when": when}
            )
        entries.sort(key=lambda e: e["when"], reverse=True)
        by_tag: Dict[str, List[dict]] = {}
        for e in entries:
            for t in e["tags"] or ["未分类"]:
                by_tag.setdefault(t, []).append(e)
        lines = [f"# {self._bot_name()}的B站笔记索引", "", f"共 {len(entries)} 篇 · 更新于 {datetime.now():%Y-%m-%d %H:%M}", ""]
        lines += ["## 最新", ""]
        for e in entries[:20]:
            lines.append(f"- {e['when'][:10]} [《{e['title']}》]({e['link']})")
        lines += ["", "## 按标签", ""]
        for tag in sorted(by_tag, key=lambda t: -len(by_tag[t])):
            lines.append(f"### {tag}（{len(by_tag[tag])}）")
            for e in by_tag[tag][:15]:
                lines.append(f"- {e['when'][:10]} [《{e['title']}》]({e['link']})")
            lines.append("")
        try:
            (notes_dir / "index.md").write_text("\n".join(lines), encoding="utf-8")
        except Exception as exc:
            logger.warning(f"[bili] 写索引失败: {exc!r}")
            return 0
        return len(entries)

    def _cmd_index(self) -> str:
        n = self._rebuild_index()
        path = self.notes_dir / "notes" / "index.md"
        return f"📇 索引已更新：{n} 篇笔记\n{path}"
    async def _schedule_loop(self) -> None:
        await asyncio.sleep(25)
        while True:
            try:
                if self._superseded or not self._check_owner():
                    logger.info("[bili] 本实例已被新实例接管，调度循环退出")
                    return
                await self._tick()
            except Exception as exc:
                logger.warning(f"[bili] 调度异常: {exc!r}")
                try:
                    await self._notify_issue("tick", f"调度出了点问题：{exc}")
                except Exception:
                    pass
            await asyncio.sleep(60)
    async def _tick(self) -> None:
        if not self.config.get("enabled", True) or self.state.get("paused"):
            return
        try:
            self._maintain_daily()
        except Exception:
            pass
        await self._daily_login_check()
        if self.api.in_cooldown:
            await self._risk_notice()
            return
        if not self.api.logged_in:
            return
        now = datetime.now()
        if self._in_quiet_hours(now):
            return
        windows = self._windows()
        if not windows:
            return
        day_key = now.strftime("%Y-%m-%d")
        plan: Dict[str, Dict[str, Any]] = self.state.setdefault("plan", {})
        day: Dict[str, Any] = plan.setdefault(day_key, {})
        # 只留最近 7 天的计划，避免 state 越来越大
        for old in sorted(plan.keys())[:-7]:
            plan.pop(old, None)
        budget = int(self.config.get("daily_token_budget", 150000) or 0)
        if budget and int(self._usage_today().get("tokens", 0)) >= budget:
            return
        runs_per_day = int(self.config.get("runs_per_day", 8) or 8)
        runs_today = int(day.get("runs", 0) or 0)
        min_gap = int(self.config.get("min_gap_minutes", 30) or 0)
        for idx, (s, e) in enumerate(windows):
            key = f"w{idx}"
            if not (s <= now < e):
                continue
            if runs_today >= runs_per_day:
                return
            if day.get(key + "_done"):
                # 只有比起排不下时真正调高了每日配额，才重开这个时段；
                # 否则每分钟都会把 done 清掉重排，空转刷日志。
                cap = int(day.get("runs_cap") or runs_per_day)
                if runs_per_day > cap:
                    day.pop(key + "_done", None)
                    day.pop(key, None)
                    day["runs_cap"] = runs_per_day
                    self._save_state()
                else:
                    continue
            due = day.get(key)
            if due is None:
                # 到点就开始：窗口一开立刻跑这一轮，不再随机延后
                due = now.timestamp()
                day[key] = due
                self._save_state()
                self._log(f"窗口到了，马上开始第 {runs_today + 1} 次学习")
            if now.timestamp() < float(due):
                continue
            last = int(self.state.get("last_run_ts", 0) or 0)
            if min_gap and last and (time.time() - last) < min_gap * 60:
                wait = min_gap * 60 - (time.time() - last) + 30
                nxt = now + timedelta(seconds=wait)
                if nxt < e:
                    day[key] = nxt.timestamp()
                    self._log("和上一轮离得太近，顺延到后面")
                else:
                    day[key] = 0
                    day[key + "_done"] = True
                    day["runs_cap"] = runs_per_day
                    self._log("这个时段排不下了，换下一个时段")
                self._save_state()
                continue
            day.pop(key, None)
            day["runs"] = int(day.get("runs", 0) or 0) + 1
            runs_today = day["runs"]
            self._save_state()
            await self._auto_learn()
            if runs_today < runs_per_day:
                gap = max(min_gap, 1)
                nxt = datetime.now() + timedelta(minutes=gap)
                if nxt < e:
                    day[key] = nxt.timestamp()
                    self._log(
                        f"这个时段还有空，预约第 {runs_today + 1} 次学习：{gap} 分钟后"
                    )
                else:
                    day[key] = 0
                    day[key + "_done"] = True
                    day["runs_cap"] = runs_per_day
            else:
                day[key + "_done"] = True
                day["runs_cap"] = runs_per_day
            self._save_state()
            return
    async def _auto_learn(self) -> None:
        """到点自主学习一次（同一时间只跑一轮，避免转写把机器堆满）。"""
        if self._busy:
            self._log("上一轮还在跑，这轮先跳过")
            return
        self._busy = True
        try:
            await self._auto_learn_inner()
        finally:
            self._busy = False

    async def _auto_learn_inner(self) -> None:
        """到点自主学习一次，然后把收获发给最近聊过的人。"""
        share_umo = str(self.state.get("share_umo") or "").strip()
        try:
            provider = self.context.get_using_provider(share_umo or None)
        except Exception as exc:
            logger.warning(f"[bili] 定时任务取模型失败: {exc!r}")
            return
        if provider is None:
            self._log("定时学习跳过：没有可用模型")
            return
        learner = Learner(self.api, dict(self.config), self.state, self._note_keyword_miss)
        result = await learner.run_once(provider, share_umo or "scheduler", self.notes_dir / "notes")
        self._save_state()
        if not result.get("ok"):
            self._log(f"定时学习失败：{result.get('error')}")
            return
        usage = self._usage_today()
        usage["videos"] = int(usage.get("videos", 0)) + 1
        if result.get("path"):
            usage["notes"] = int(usage.get("notes", 0)) + 1
        raw_usage = result.get("usage") or {}
        if isinstance(raw_usage, dict):
            usage["tokens"] = int(usage.get("tokens", 0)) + int(
                (raw_usage.get("total_tokens") or 0)
                or ((raw_usage.get("prompt_tokens") or 0) + (raw_usage.get("completion_tokens") or 0))
            )
        self.state["last_round"] = {
            "title": str(result.get("title") or "")[:80],
            "tokens": int(
                (raw_usage.get("total_tokens") or 0)
                or ((raw_usage.get("prompt_tokens") or 0) + (raw_usage.get("completion_tokens") or 0))
            ) if isinstance(raw_usage, dict) else 0,
            "ts": int(time.time()),
        }
        try:
            self.state["last_round"]["cost"] = round(
                self._cost_estimate(int(self.state["last_round"]["tokens"])), 4)
        except Exception:
            self.state["last_round"]["cost"] = 0.0
        self._save_state()
        self._log(f"自主学习看完《{result.get('title')}》，笔记 {result.get('path')}")
        await self._push_memory(result, share_umo or "scheduler")
        note = result.get("note") or {}
        self._drift_interests(note, result.get("keyword") or "")
        self._archive_notes()
        self._rebuild_index()
        worth = self._worth_actions(
            (result.get("pack") or {}).get("info") or {}, result.get("note") or {}
        )
        acts = await self._do_actions(result, worth)
        dm_line = await self._share_video_dm(result, worth)
        if not share_umo:
            self._log("还没有可以汇报的会话（先私聊我说句话）")
            return
        text = note.get("share_text") or note.get("summary") or ""
        msg = f"我刚才自己看了个视频：《{result.get('title')}》\n\n{text}"
        if acts:
            msg += f"\n\n（顺手{'、'.join(acts)}了）"
        if dm_line:
            msg += f"\n（{dm_line}）"
        if self.config.get("ask_in_report", True):
            msg += "\n\n要我给你细讲哪一点？"
        mode = str(self.config.get("report_mode", "daily") or "daily").lower()
        if not self.config.get("share_qq", True):
            self._log("QQ汇报开关是关的，这轮不推文字")
        elif mode == "instant":
            await self._notify(share_umo, msg)
        else:
            self._log("日报模式：这轮不单独推，攒到晚上一起说")
        if mode == "instant":
            await self._voice_report(text, share_umo)
    async def terminate(self) -> None:
        """插件卸载/重载时停掉所有后台协程，避免旧实例的循环还在跑。"""
        for name in ("_report_task", "_whisper_task", "_notes_task", "_loop_task", "_panel_web_task"):
            task = getattr(self, name, None)
            if task is None:
                continue
            try:
                if not task.done():
                    task.cancel()
                    await task
            except (asyncio.CancelledError, Exception):
                pass
            setattr(self, name, None)
        try:
            await self._stop_panel_web()
        except Exception:
            pass
        for task in list(self._poll_tasks):
            task.cancel()
        self._poll_tasks.clear()
        logger.info("[bili] 插件已卸载")
