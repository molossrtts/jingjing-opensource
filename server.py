# -*- coding: utf-8 -*-
"""HTTP API —— 内核对外的一层，多个外壳共用。

    python -m patrol serve --port 7712

**为什么要有这一层**：CLI 是给人用的、MCP 是给 DSH 用的、**HTTP 是给"任何外壳"用的**。
Web 界面、Obsidian 插件、别的东西，都只认这个接口，不需要 import Python。

**只绑 `127.0.0.1`**——这是个本机工具，绝不该暴露到局域网。

端点：

    GET  /api/ping          健康检查
    GET  /api/stats         统计（按源 × 档位）
    GET  /api/sources       已配置的源 + 支持的源类型
    GET  /api/config        读配置（**密钥类字段脱敏**）
    POST /api/config        改配置（白名单字段）
    POST /api/fetch         抓一轮（零成本）
    POST /api/judge         判一轮（花钱）
    POST /api/run           抓 + 判
"""
import io
import json
import locale
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, config as C
from .http import Http
from .judge import Judge
from .pipeline import fetch_all, judge_pending, run_once
from .sources import known_types, make_source, sniff_type
from .store import Store
from ._base import (_db_path, _mask_secret, _redact, _extract_json, _parse_path,
                    _get_at, _set_at, CONFIG_WRITABLE, CHAT_FORBIDDEN, _ASR_PROBE)
from .auto_loop import _auto_loop, _auto_state_file, _auto_read_state, _auto_write_state, _in_window, _chat_system_prompt
from .llm_probe import _probe_module, _probe_asr_cached, _llm_caps, _capabilities, _available_models, _usage_recent
from .bili_api import _bili_src, _bili_user, _bili_tool, _brief

DEFAULT_PORT = 7712

#: 静态文件目录。**只服务这个目录**——别让它变成任意文件服务器。
# 打包后 __file__ 在 _MEIPASS 里，`--add-data` 把 web 打到那儿。
_BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
_WEB_DIR = os.path.join(_BASE, "web")

_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

#: `POST /api/config` 只认这些顶层键。**不在这里的一律拒绝**——
#: 与其让外面的人猜"为什么改了没生效"，不如直接说"这个键不让改"。
#: 取消标志。批量评级要跑几十条、每条一次 API，中途想停只能重启服务——
#: 这里给一个「软取消」：`/api/cancel` 置位，`judge_pending` 每处理一条前问一次。
#: **不硬中断**：正跑到一半的那条被打断会在账本里留半条记录，不如让它做完。
_CANCEL = {"judge": False}

#: **对话（LLM）不能碰的键**：`write` 是「对外发评论」的总开关。
#: 让模型能把它打开 = 一个 prompt 就能让软件开始往外说话——这比手动点按钮危险得多。
#: 注意这里是 `CONFIG_WRITABLE` 的子集：手动 PATCH 仍然允许（那需要人明确操作），只是 LLM 不行。
def _web_stamp():
    """前端文件的 mtime，用来判断「浏览器里那版是不是旧的」。

    用户开着标签页不动时，改完 index.html 他是看不到的——只能靠页面自己
    定时问一句「服务端的前端文件变了没」，变了就提示刷新。
    """
    try:
        # ⚠️ 用 `_WEB_DIR` 不是 `C.ROOT`——web 目录在**包内**（`<包>/web/`），
        # 打包后在 `_MEIPASS` 里；而 `ROOT` 是「工作区」（源码版 = 包父目录的父目录，
        # exe 版 = exe 所在目录），两者不是一回事。用错会静默返回 0。
        return int(os.path.getmtime(os.path.join(_WEB_DIR, "index.html")))
    except Exception:
        return 0




#: asr 的可用性探测要跑一次 `python -c "import faster_whisper"`——subprocess + import，
#: 冷启动是秒级的。而顶栏每次刷新都会问一次能力，不能每次都真跑，缓存 25 秒。
#: 建源时可选的内置模板——**都验证过能抓**，不用用户自己拼 URL。
SOURCE_TEMPLATES = [
    {"name": "GitHub Trending", "type": "html", "url": "https://github.com/trending", "quota": 5},
    {"name": "少数派", "type": "rss", "url": "https://sspai.com/feed", "quota": 3},
    {"name": "InfoQ 中文", "type": "rss", "url": "https://www.infoq.cn/feed", "quota": 3},
    # 36氪的 /feed 已失效（返回 HTML 页不是 RSS），2026-11-21 实测，删掉
    {"name": "中国社科院", "type": "html", "url": "https://www.cssn.cn/", "quota": 2},
    {"name": "国家统计局", "type": "html", "url": "https://www.stats.gov.cn/", "quota": 2},
    {"name": "爱范儿", "type": "rss", "url": "https://www.ifanr.com/feed", "quota": 2},
    {"name": "阮一峰周刊", "type": "rss", "url": "https://www.ruanyifeng.com/blog/atom.xml", "quota": 2},
    {"name": "V2EX 最新", "type": "api", "url": "https://www.v2ex.com/api/topics/latest.json",
     "fields": {"title": "title", "url": "url", "summary": "content"}, "quota": 3},
    # ── 2026-11-21 实测能直连的国内源 ──
    {"name": "量子位", "type": "rss", "url": "https://www.qbitai.com/feed", "quota": 2},
    {"name": "Solidot", "type": "rss", "url": "https://www.solidot.org/index.rss", "quota": 2},
    {"name": "小众软件", "type": "rss", "url": "https://www.appinn.com/feed/", "quota": 2},
    {"name": "界面新闻", "type": "rss",
     "url": "https://a.jiemian.com/index.php?m=article&a=rss", "quota": 2},
    # ── 技术储备里能当「内容源」的（有 RSS/API 的才加；下载站没有内容流） ──
    {"name": "arXiv · cs.AI 最新", "type": "rss", "quota": 3,
     "url": "https://export.arxiv.org/api/query?search_query=cat:cs.AI&sortBy=submittedDate&sortOrder=descending&max_results=20"},
    {"name": "arXiv · 关键词", "type": "rss", "quota": 3,
     "url": "https://export.arxiv.org/api/query?search_query=all:%22DeepSeek%22&sortBy=submittedDate&sortOrder=descending&max_results=20"},
    {"name": "Hacker News 首页", "type": "api", "quota": 3,
     "url": "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=20",
     "path": "hits", "fields": {"title": "title", "url": "url", "summary": "story_text"}},
    {"name": "Wikipedia 近期变更", "type": "rss", "quota": 2,
     "url": "https://zh.wikipedia.org/w/index.php?title=Special:RecentChanges&feed=rss"},
    {"name": "AO3 · 标签（自己填 tag）", "type": "rss", "quota": 2,
     "url": "", "placeholder": "https://archiveofourown.org/tags/<标签>/feed"},
    {"name": "Substack（自己填号）", "type": "rss", "quota": 2,
     "url": "", "placeholder": "https://<名字>.substack.com/feed"},
    {"name": "B站·搜索", "type": "bili", "mode": "search", "keyword": "", "quota": 3},
    {"name": "B站·UP 主", "type": "bili", "mode": "up", "mid": 0, "quota": 3},
    {"name": "空白（自己填）", "type": "auto", "url": "", "quota": 3,
     "placeholder": "填 RSS 或网页地址，例如 https://example.com/feed"},
]



def _allowed_path(cfg, raw):
    """这个路径能不能给外部读/开？只允许笔记库和视频目录下面。

    为什么必须卡：`/api/file` 一旦放行任意路径，就等于给了「读服务器上任何文件」的接口；
    `/api/open` 更危险（能拉起任意程序）。用 `realpath` 比前缀，防 `..\..` 穿越。
    """
    if not raw:
        return None
    try:
        want = os.path.realpath(os.path.abspath(raw))
    except Exception:
        return None
    outp = cfg.get("output") or {}
    roots = []
    for key in ("notes_root", "fallback_root"):
        v = (outp.get(key) or "").strip()
        if v:
            roots.append(v)
    for key in ("video_root", "download_root"):
        v = (outp.get(key) or "").strip()
        if v:
            roots.append(v)
    for v in (outp.get("video_dirs_map") or {}).values():
        if isinstance(v, str) and v.strip():
            roots.append(v)
    for r in roots:
        try:
            base = os.path.realpath(os.path.abspath(r))
        except Exception:
            continue
        # 同盘 + 同一棵子树才算（用 commonpath 比前缀安全，`C:\a` 不该匹配 `C:\ab`）
        try:
            if os.path.commonpath([base, want]) == base:
                return want
        except Exception:
            continue
    return None



def _obsidian_url(real_path):
    """文件路径 → obsidian://open?... ；找不到所属 vault 就返回空串。

    vault 名用**目录名**（Obsidian 的 `vault` 参数就是这个）。
    `file` 用相对 vault 根的路径、**去掉 .md 后缀**（Obsidian 认两种，但不带更稳）。
    """
    if not real_path:
        return ""
    cfgp = os.path.join(os.environ.get("APPDATA") or "", "obsidian", "obsidian.json")
    if not os.path.isfile(cfgp):
        return ""
    try:
        with io.open(cfgp, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return ""
    want = os.path.realpath(os.path.abspath(real_path))
    for _vid, v in (d.get("vaults") or {}).items():
        root = (v or {}).get("path") or ""
        if not root:
            continue
        try:
            base = os.path.realpath(os.path.abspath(root))
            if os.path.commonpath([base, want]) != base:
                continue
        except Exception:
            continue
        rel = os.path.relpath(want, base).replace("\\", "/")
        if rel.lower().endswith(".md"):
            rel = rel[:-3]
        vault = os.path.basename(base)
        return ("obsidian://open?vault=" + urllib.parse.quote(vault) +
                "&file=" + urllib.parse.quote(rel))
    return ""



def _scheme_has_handler(url):
    """这个 URL scheme 在本机**真的**有程序能接管吗？

    ⚠️ **只查注册表有命令是不够的**（2026-11-24 实测）：
    这台机器 `HKCU\Software\Classes\obsidian` 有 `open\command`，
    但 Obsidian.exe 早已不在 —— 典型的「卸载残留」。
    `os.startfile` 会去执行那条命令、找不到 exe → **弹「找不到应用」并阻塞**
    （实测服务端卡 25 秒超时）。所以还要从命令里抠出程序路径、确认它存在。

    判定顺序：注册表命令存在 → 从命令里取第一个路径 → `os.path.exists`。
    """
    try:
        scheme = (url or "").split("://")[0].strip().lower()
        if not scheme:
            return False
        import winreg
        cmd = ""
        for root, sub in (
                (winreg.HKEY_CURRENT_USER, r"Software\Classes\%s\shell\open\command" % scheme),
                (winreg.HKEY_CLASSES_ROOT, r"%s\shell\open\command" % scheme)):
            try:
                with winreg.OpenKey(root, sub) as k:
                    v, _t = winreg.QueryValueEx(k, "")
                    if str(v or "").strip():
                        cmd = str(v).strip()
                        break
            except Exception:
                continue
        if not cmd:
            return False
        # 从命令里取程序路径：`"C:\path\app.exe" %1` 或 `C:\path\app.exe %1`
        import re as _re
        m = _re.match(r'^"([^"]+)"', cmd) or _re.match(r"^(\S+)", cmd)
        exe = (m.group(1) if m else "").strip()
        if not exe:
            return False
        # 环境变量可能没展开（`%LOCALAPPDATA%\...`）
        exe = os.path.expandvars(exe)
        return bool(os.path.exists(exe))
    except Exception:
        return False


def _launch_guarded(fn, timeout=8.0):
    """跑一个「可能阻塞」的启动动作，最多等 timeout 秒。

    `os.startfile` 走 ShellExecute，遇到「没有关联程序」会**阻塞等用户点对话框**。
    放线程里等有限时间，超时就不再管它 —— 那个线程是 daemon，不堵进程退出。
    """
    import threading as _th
    err = {}

    def _run():
        try:
            fn()
        except Exception as e:
            err["e"] = e

    t = _th.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError("启动超过 %.0f 秒没返回（系统可能在等「选择程序」对话框）" % timeout)
    if "e" in err:
        raise err["e"]



def _scheme_exe(url):
    """取这个 URL scheme 关联的程序路径（注册表 open\\command 里的第一个路径）。

    为什么要它：`os.startfile`（ShellExecute）在 PyInstaller 打的 exe 里**静默失效**——
    返回成功但目标程序毫无反应（2026-11-24 实测，同样代码在 python 里 5/5 成功）。
    拿到 exe 路径后用 `subprocess.Popen([exe, url])`（CreateProcess）就正常。
    """
    try:
        scheme = (url or "").split("://")[0].strip().lower()
        if not scheme:
            return ""
        import winreg
        cmd = ""
        for root, sub in (
                (winreg.HKEY_CURRENT_USER, r"Software\\Classes\\%s\\shell\\open\\command" % scheme),
                (winreg.HKEY_CLASSES_ROOT, r"%s\\shell\\open\\command" % scheme)):
            try:
                with winreg.OpenKey(root, sub) as k:
                    v, _t = winreg.QueryValueEx(k, "")
                    if str(v or "").strip():
                        cmd = str(v).strip()
                        break
            except Exception:
                continue
        if not cmd:
            return ""
        import re as _re
        m = _re.match(r'^"([^"]+)"', cmd) or _re.match(r"^(\\S+)", cmd)
        exe = os.path.expandvars((m.group(1) if m else "").strip())
        return exe if exe and os.path.exists(exe) else ""
    except Exception:
        return ""


# `/api/items` 返回的条目**统一字段集**（2026-11-26）。
#
# 起因：`store.recent()` 返回「账本项 + 队列项」混装 ——
#   账本项 16 个字段（含 file_path / asr_* / title_zh / read / star）
#   队列项  9 个字段（还没判，那些列不存在）
# 于是 `/api/items` 的"字段并集"取决于当时队列里有没有待判条目，
# 接口结构快照在「队列空 / 混装 / 全是账本」三种状态下会报不同的差异 ——
# 今天因此误报三次，每次都要重建基线。
#
# 补齐的代价很小（每条多几个空字段），换来的是**稳定的返回结构**：
# 前端不用判断字段在不在，快照也不会因为数据状态变化而误报。
# `dict(_ITEM_FIELDS, **it)` 保证「有的值」不被默认值盖掉。
_ITEM_FIELDS = {
    "key": "", "kind": "", "title": "", "url": "", "source": "",
    "tier": None, "why": "", "ts": 0, "note_path": "",
    # 下面这几个只有账本项有（队列项还没走到那一步）
    "file_path": "", "asr_chars": None, "asr_path": "", "asr_error": "",
    "title_zh": "", "read": 0, "star": 0,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "patrol/" + __version__

    # ── 基础 ──
    def log_message(self, fmt, *args):
        """静音。

        ⚠️ `BaseHTTPRequestHandler` 默认往 **stderr** 打访问日志。
        patrol 的 stderr 是留给「真出事了」的，一堆 200 会淹没它。
        """
        return

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _same_origin(self):
        """这个 POST 是不是「本机页面自己发的」？不是就拒。

        ⚠️ **防 CSRF**（2026-11-25 体检发现）：

        这个服务只绑 `127.0.0.1`，看着很安全——**但浏览器里任何网页都能向它发请求**。
        攻击链：
          ① 用户浏览某个恶意/被挂马页面
          ② 那个页面执行 `fetch("http://127.0.0.1:7712/api/config", {method:"POST",
             body:'{"config":{"write":{"enabled":true}}}', headers:{...}})`
          ③ **`Content-Type: text/plain` 属于「简单请求」，浏览器不预检**，请求直接到达
          ④ `_body()` 只做 `json.loads`、不看 Content-Type，所以照常解析执行

        也就是说：**任何网页都能改配置、能调 `/api/open` 拉起本机程序。**

        判据：跨域请求浏览器一定会带 `Origin` 头，同源页面（`http://127.0.0.1:7712`）
        发的是自己的地址；非浏览器客户端（curl / 脚本）通常不带 Origin。
        所以规则是——**带了 Origin 就必须是本机，没带（本机工具）则放行**。
        """
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True                     # curl / 本机脚本：没有 Origin，放行
        port = self.server.server_address[1]
        allowed = {
            "http://127.0.0.1:%d" % port,
            "http://localhost:%d" % port,
        }
        return origin.rstrip("/") in allowed

    def _host_ok(self):
        """`Host` 头必须是本机名 —— 防 DNS rebinding。

        DNS rebinding 的攻击链：
          ① 攻击者控制一个域名（比如 `evil.com`），先让它解析到自己的服务器
          ② 用户浏览器打开 `http://evil.com:7712/`（此时是攻击者的页面）
          ③ 攻击者把 DNS 改成 `127.0.0.1`，然后让页面去 `fetch` 同源地址
          ④ **同源策略认为还是 `evil.com`，所以放行** —— 但请求实际打到了本机服务

        这种请求的 `Origin` 是 `http://evil.com:7712`，**`_same_origin` 已经能拦**；
        但为防「Origin 缺失 + Host 被改写」的组合，再加一道 Host 校验。

        ⚠️ 只接受本机名。**不接受 IP 段、不接受任意域名**。
        """
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True                     # HTTP/1.0 的 curl 可能不带 Host
        # 去掉端口
        name = host.rsplit(":", 1)[0] if ":" in host else host
        return name in ("127.0.0.1", "localhost", "[::1]", "::1")

    def _static(self, rel):
        """服务 web/ 下的静态文件。

        ⚠️ **路径穿越必须挡住**：`..` 和绝对路径一律拒。
        一个本地工具不该变成「能读任意文件」的服务器。
        """
        rel = (rel or "").lstrip("/")
        if ".." in rel or rel.startswith("/") or rel.startswith("\\"):
            return self._json({"ok": False, "error": "bad path"}, 400)
        full = os.path.abspath(os.path.join(_WEB_DIR, rel))
        root = os.path.abspath(_WEB_DIR)
        if not (full == root or full.startswith(root + os.sep)):
            return self._json({"ok": False, "error": "bad path"}, 400)
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if not os.path.isfile(full):
            return self._json({"ok": False, "error": "not found: " + rel}, 404)
        ext = os.path.splitext(full)[1].lower()
        try:
            with open(full, "rb") as f:
                body = f.read()
        except Exception as e:
            # 别把 `repr(e)` 直接丢给用户（会显示成 `FileNotFoundError('...')`）。
            # 说清「哪一步失败」+ 异常类型，人能对上号。
            return self._json({"ok": False,
                               "error": "读不到页面文件（%s）：%s"
                                        % (type(e).__name__, str(e)[:120])}, 500)
        self.send_response(200)
        self.send_header("Content-Type", _MIME.get(ext, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        # 本地工具，不缓存，改完刷新就能看到
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ── GET ──

    def _get_diag(self):
        """环境诊断：**中文路径写不进去时，先看这几个编码**（2026-11-22 加）。

        现象：exe 写 `D:\\笔记库\\...` 报 PermissionError/OSError 22，
        而写纯英文路径全成功 —— 指向文件系统编码。

        2026-11-25 从 `do_GET` 里摘出来（原来 47 行的分支体挤在路由链里，
        让 do_GET 的圈复杂度到了 87）。
        """
        import locale
        import platform
        d = {
            "frozen": bool(getattr(__import__("sys"), "frozen", False)),
            "exe": __import__("sys").executable,
            "cwd": os.getcwd(),
            "fs_encoding": __import__("sys").getfilesystemencoding(),
            "preferred": locale.getpreferredencoding(False),
            "stdout_enc": getattr(__import__("sys").stdout, "encoding", None),
            "utf8_mode": bool(getattr(__import__("sys").flags, "utf8_mode", 0)),
            "py": platform.python_version(),
        }
        # 顺手做一个「写中文名文件」的实测：成败比任何字段都直接
        probe_dir = os.path.join(__import__("tempfile").gettempdir(), "patrol-diag")
        try:
            os.makedirs(probe_dir, exist_ok=True)
            p1 = os.path.join(probe_dir, "ascii-probe.txt")
            with open(p1, "w", encoding="utf-8") as f:
                f.write("x")
            d["write_ascii"] = "ok"
            os.remove(p1)
        except Exception as e:
            d["write_ascii"] = repr(e)[:120]
        try:
            p2 = os.path.join(probe_dir, "中文探针.txt")
            with open(p2, "w", encoding="utf-8") as f:
                f.write("x")
            d["write_chinese"] = "ok"
            os.remove(p2)
        except Exception as e:
            d["write_chinese"] = repr(e)[:120]
        # 「写中文文件」和「建中文目录」是两件事——失败案例全是后者
        try:
            d2 = os.path.join(probe_dir, "中文子目录")
            os.makedirs(d2, exist_ok=True)
            with open(os.path.join(d2, "a.txt"), "w", encoding="utf-8") as f:
                f.write("x")
            d["mkdir_chinese"] = "ok"
            import shutil as _sh
            _sh.rmtree(d2, ignore_errors=True)
        except Exception as e:
            d["mkdir_chinese"] = repr(e)[:120]
        return self._json({"ok": True, "diag": d})

    def _get_report(self, cfg, q):
        """日报：`?list=1` 列最近几份；`?read=<日期>` 读某份的正文。

        这是「让界面上能看见软件自己产出了什么」的入口 ——
        没有它，日报只存在于文件夹里，等于没人看。

        2026-11-25 从 `do_GET` 里摘出来（原来 47 行分支体挤在路由链里）。
        """
        outp = cfg.get("output") or {}
        root = ((outp.get("report_root") or "").strip()
                or (outp.get("notes_root") or "").strip())
        if not root:
            return self._json({"ok": False, "error": "还没配笔记库目录（output.notes_root）",
                               "items": []})
        rdir = os.path.join(root, "_日报")
        want = (q.get("read") or [""])[0]
        if want:
            # 只允许读这个目录下的 .md，挡住 ../ 之类的路径穿越
            day = os.path.basename(want).replace(".md", "")
            fp = os.path.join(rdir, day + ".md")
            if not os.path.isfile(fp):
                return self._json({"ok": False, "error": "没有这份日报：%s" % day})
            try:
                with open(fp, "rb") as f:
                    body = f.read().decode("utf-8", "replace")
            except Exception as e:
                # 同 _static：说清「哪一步 + 什么异常」，别只给 repr
                return self._json({"ok": False,
                                   "error": "读不到这份日报（%s）：%s"
                                            % (type(e).__name__, str(e)[:120])})
            return self._json({"ok": True, "date": day, "path": fp, "text": body})

        items = []
        if os.path.isdir(rdir):
            for fn in sorted(os.listdir(rdir), reverse=True):
                if not fn.endswith(".md"):
                    continue
                fp = os.path.join(rdir, fn)
                try:
                    st = os.stat(fp)
                except Exception:
                    continue
                items.append({"date": fn[:-3], "path": fp,
                              "size": st.st_size,
                              "mtime": int(st.st_mtime)})
                if len(items) >= 30:
                    break
        return self._json({"ok": True, "dir": rdir, "count": len(items),
                           "items": items,
                           "enabled": bool(outp.get("daily_report", True)),
                           "hour": int(outp.get("report_hour") or 7)})

    def _get_open_probe(self, cfg, q):
        """探针（2026-11-24）：`/api/open` 在 exe 里静默无效，需要看内部状态。

        2026-11-25 从 `do_GET` 里摘出来（38 行分支体）。
        """
        raw = (q.get("path") or [""])[0]
        real = _allowed_path(cfg, raw)
        out = {"raw": raw, "real": real, "cfg_notes_root":
               ((cfg.get("output") or {}).get("notes_root") or "")}
        if not real:
            out["err"] = "_allowed_path 返回空"
            return self._json(out)
        u = _obsidian_url(real)
        out["url"] = u
        out["scheme_has_handler"] = _scheme_has_handler(u) if u else None
        exe = _scheme_exe(u) if u else ""
        out["scheme_exe"] = exe
        out["exe_exists"] = os.path.exists(exe) if exe else False
        out["frozen"] = bool(getattr(sys, "frozen", False))
        _keys = ("USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
                 "SESSIONNAME", "USERNAME", "PROCESSOR_ARCHITECTURE",
                 "ELECTRON_RUN_AS_NODE", "NODE_OPTIONS", "__COMPAT_LAYER",
                 "COMSPEC", "SYSTEMROOT", "PATHEXT")
        out["env"] = {k: os.environ.get(k) for k in _keys}
        out["env_all_count"] = len(os.environ)
        out["sys_executable"] = sys.executable
        out["stdout_is_none"] = (sys.stdout is None)
        # 真起一次，把结果也带上
        if u and exe:
            import subprocess as _sp2
            try:
                pr = _sp2.Popen([exe, u], stdin=_sp2.DEVNULL,
                                stdout=_sp2.DEVNULL, stderr=_sp2.DEVNULL)
                out["popen_pid"] = pr.pid
                time.sleep(1.0)
                out["popen_alive"] = (pr.poll() is None)
                out["popen_returncode"] = pr.poll()
            except Exception as e:
                out["popen_err"] = "%s: %s" % (type(e).__name__, e)
        return self._json(out)

    def _get_file(self, cfg, q):
        """读一个笔记文件给弹窗预览（2026-11-24）。**只允许笔记库/视频目录下**。

        2026-11-25 从 `do_GET` 里摘出来（31 行分支体）。
        """
        raw = (q.get("path") or [""])[0]
        real = _allowed_path(cfg, raw)
        if not real:
            # ⚠️ 这里要区分两种情况（2026-11-25 体检）：
            #   ① 路径合法但**文件已经没了** —— 常见于切 exe↔源码、
            #      改输出目录之后，账本还记着旧路径
            #   ② 路径根本不在允许的目录里 —— 可能是攻击，也可能是配置变了
            # 原来一律报「路径不在笔记库/视频目录下」，于是「笔记丢了」被说成
            # 「路径不合法」—— 用户按这个提示去查配置，方向全错。
            if raw and not os.path.exists(raw):
                return self._json({
                    "ok": False,
                    "error": "这个文件已经不在了（可能换过输出目录，或运行方式从 "
                             "exe 切到了源码版）：%s" % raw,
                    "missing": True,
                }, 404)
            return self._json({"ok": False, "error": "路径不在笔记库/视频目录下"}, 403)
        if not os.path.isfile(real):
            return self._json({"ok": False, "error": "文件不存在"}, 404)
        try:
            if os.path.getsize(real) > 4 * 1024 * 1024:
                return self._json({"ok": False, "error": "文件太大（>4MB），用系统程序打开吧"})
            with io.open(real, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception as e:
            return self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})
        return self._json({"ok": True, "path": real, "text": text,
                           "bytes": os.path.getsize(real)})

    def _get_items(self, cfg, q):
        """账本列表。`?limit=` 条数、`?days=` 时间窗。

        2026-11-25 从 `do_GET` 里摘出来（25 行分支体）。
        """
        # ⚠️ **参数解析要兜住非法值**（2026-11-25 体检发现）：
        # 原来 `int(q...)` 直接抛，`?limit=abc` 会返回 **500 + 整个 traceback**
        # ——既是故障也泄露内部结构。非数字就退回默认值，不报错。
        def _int_arg(name, dflt, lo=0, hi=100000):
            try:
                v = int((q.get(name) or [str(dflt)])[0])
            except (TypeError, ValueError):
                return dflt
            return max(lo, min(hi, v))
        lim = _int_arg("limit", 60, lo=1, hi=5000)
        # `days` 让列表和上面三张卡片（/api/stats?days=7）**同口径**。
        # 只按 limit 取的话，账本比 limit 多时，排在后面的条目
        # 「看得见数字、看不见内容」（2026-11-22 用户：深度 12 条，列表只显示 2 条）。
        days = _int_arg("days", 0, lo=0, hi=3650)
        store = Store(_db_path(cfg))
        try:
            items = store.recent(lim, days=days)
            # **补齐字段**（2026-11-26）：`recent()` 返回的是「账本项 + 队列项」混装：
            #   · 账本项 16 个字段（多 file_path / asr_* / title_zh / read / star）
            #   · 队列项  9 个字段（还没判，那些列不存在）
            # 后果有两个：
            #   ① 前端要判断「这个字段有没有」，容易漏
            #   ② **接口结构快照在「队列全空 / 混装 / 全是账本」三种状态下，
            #      字段并集会变** —— 今天已经因为它在回归里误报三次，
            #      每次都得重建基线，摩擦大于收益
            # 统一补齐成同一套（缺的给空值），两种问题一起消掉。
            # `dict(_DEFAULTS, **it)` 保证「有的值」不被默认值盖掉。
            items = [dict(_ITEM_FIELDS, **(it or {})) for it in items]
            # 顺带把「全库未读/收藏」带回去（2026-11-23）：
            # 一次请求拿两样，前端不用再发一个。**这两个数是全库的、不受筛选影响**
            # —— 用户要知道的是「我一共还有多少没看」，不是「当前这屏有几条没看」。
            counts = store.mark_counts()
        finally:
            store.close()
        return self._json({"ok": True, "items": items, "counts": counts})

    def _get_search(self, cfg, q):
        """账本全文搜索（2026-11-25 体检加）。

        这个能力**早就有了**（`store.search`，MCP 的 `patrol_search` 一直在用），
        **但网页界面没入口** —— 用户想在界面里搜自己攒过的东西，只能去问 AI。
        直接复用同一个方法，不另写一套查询（两套迟早不一致）。

        2026-11-25 从 `do_GET` 里摘出来（20 行分支体）。
        """
        qq = (q.get("q") or q.get("query") or [""])[0].strip()
        if not qq:
            return self._json({"ok": True, "items": [], "total": 0,
                               "note": "查询为空"})
        try:
            _ilim = int((q.get("limit") or ["40"])[0])
        except Exception:
            _ilim = 40
        _ilim = max(1, min(200, _ilim))
        st2 = Store(_db_path(cfg))
        try:
            r = st2.search(qq, limit=_ilim)
        finally:
            st2.close()
        return self._json(dict({"ok": True}, **r))

    def _post_open(self, cfg, body):
        """按 `output.viewers` 的顺序打开一个笔记，第一个能用的就用。

        ⚠️ **用调用方已经读好的 `body`，不要再调 `self._body()`**
        （2026-11-24 踩：`do_POST` 开头已经把整套 body 读进 `body` 了，
         这里再读一次会阻塞在空的 socket 上 —— 表现是请求卡 30 秒超时，
         而 `os.startfile` 本身 0.1 秒就返回了，害我先去怀疑它。）

        2026-11-25 从 `do_POST` 里摘出来（原来 96 行的分支体让 do_POST 的圈复杂度到 93）。
        """
        d = body
        real = _allowed_path(cfg, (d or {}).get("path"))
        if not real:
            return self._json({"ok": False, "error": "路径不在笔记库/视频目录下"}, 403)
        if not os.path.exists(real):
            return self._json({"ok": False, "error": "文件不存在"}, 404)
        # 按 `output.viewers` 的顺序试，第一个能用的就用它（2026-11-24）
        viewers = (cfg.get("output") or {}).get("viewers") or []
        tried = []
        for v in viewers:
            if not isinstance(v, dict) or not v.get("enabled", True):
                continue
            kind = (v.get("kind") or "").strip().lower()
            name = v.get("name") or kind or "?"
            try:
                if kind == "obsidian":
                    u = _obsidian_url(real)
                    if not u:
                        tried.append("%s：路径不在任何 vault 里" % name)
                        continue
                    # **先确认这个 scheme 真有程序接管**（2026-11-24）：
                    # 这台机器上 obsidian 协议还在注册表里，但 exe 已经没了，
                    # 直接 startfile 会弹「找不到应用」并**阻塞 25 秒**。
                    if not _scheme_has_handler(u):
                        tried.append("%s：协议 obsidian:// 没有关联程序"
                                     "（Obsidian 可能没装或已卸载）" % name)
                        continue
                    # **用 CreateProcess 直接起 Obsidian.exe 并传 URL**（2026-11-24）。
                    # 为什么不用 `os.startfile`：它走 ShellExecute，在 PyInstaller 打的
                    # exe 里**静默失效**——接口返回成功，但 Obsidian 的窗口标题纹丝不动。
                    # 同一句代码在 python 脚本里 5/5 成功、`Popen([exe, url])` 在两边都成功，
                    # 所以差别只在 ShellExecute 这条路。
                    # Electron 的单例机制会把第二个实例的 argv 转给已在跑的那个，
                    # 因此「已经在运行的 Obsidian」也会切过去。
                    exe = _scheme_exe(u)
                    if exe:
                        import subprocess as _sp
                        # **交给 cmd 的 start 去启动**（2026-11-24）。
                        # 直接 `Popen([exe, url])` 时，Obsidian 的子进程会以
                        # `0x80000003`（STATUS_BREAKPOINT）立刻崩掉 —— Patrol.exe
                        # 由计划任务拉起，环境变量与交互式 shell 不同，Chromium 起不来。
                        # 同机器上 Patrol.exe 启动记事本完全正常，所以桌面/权限没问题。
                        # 经 cmd 转一手能拿到更"干净"的启动环境。
                        # ⚠️ 必须 `shell=True` + 手动加引号：URL 里带 `&`，
                        # list 形式传给 cmd 会被当成命令分隔符。
                        try:
                            _sp.Popen('start "" "%s"' % u, shell=True)
                        except Exception:
                            _sp.Popen([exe, u])
                    else:
                        os.startfile(u)      # 拿不到 exe 路径时退回原路
                    return self._json({"ok": True, "opened": True,
                                       "viewer": name, "url": u, "path": real})
                if kind == "system":
                    def _open_sys():
                        try:
                            os.startfile(real)
                        except AttributeError:
                            import subprocess
                            opener = "open" if sys.platform == "darwin" else "xdg-open"
                            subprocess.Popen([opener, real])
                    _launch_guarded(_open_sys)
                    return self._json({"ok": True, "opened": True,
                                       "viewer": name, "path": real})
                if kind == "command":
                    cmd = (v.get("command") or "").strip()
                    if not cmd:
                        tried.append("%s：没填命令" % name)
                        continue
                    import subprocess
                    # **不做 shell=True**：命令里带路径，shell 会把空格/引号玩坏。
                    # 用 shlex 切分，再把 {path} 替换进去。
                    import shlex as _shlex
                    # ⚠️ `posix=False`（2026-11-24 实测）：POSIX 语义把反斜杠当转义符，
                    # `D:\\Obsidian\\Obsidian.exe` 会被吃成 `D:ObsidianObsidian.exe`
                    # → `FileNotFoundError: [WinError 2]`。Windows 路径必须用非 POSIX。
                    argv = []
                    for _x in _shlex.split(cmd, posix=False):
                        _x = _x.replace("{path}", real)
                        if len(_x) >= 2 and _x[0] == '"' and _x[-1] == '"':
                            _x = _x[1:-1]        # shlex(posix=False) 会保留引号
                        argv.append(_x)
                    subprocess.Popen(argv)
                    return self._json({"ok": True, "opened": True,
                                       "viewer": name, "path": real})
                tried.append("%s：不认识的 kind=%r" % (name, kind))
            except Exception as e:
                tried.append("%s：%s: %s" % (name, type(e).__name__, str(e)[:60]))
        return self._json({"ok": False,
                           "error": "没有可用的阅览器" +
                                    ("（%s）" % "；".join(tried) if tried else "")})

    def _post_source_test(self, cfg, body):
        """「这条源现在能不能用」——加了源当场测，不用等抓取失败才知道。

        2026-11-25 从 `do_POST` 里摘出来（38 行分支体）。
        """
        sc = dict(body.get("source") or {})
        if not (sc.get("url") or sc.get("keyword") or sc.get("mid")):
            return self._json({"ok": False, "error": "地址和关键词都还是空的",
                               "hint": "把要抓的地址填上（RSS / 网页 / JSON 接口都行），"
                                       "类型留「自动」让它自己认"})
        fc = cfg.get("fetch") or {}
        try:
            from .http import Http
            http = Http(timeout=fc.get("timeout") or 25,
                        user_agent=fc.get("user_agent"),
                        retries=0, proxy=fc.get("proxy"))
            detected = None
            if (sc.get("type") or "").strip().lower() in ("", "auto") and sc.get("url"):
                # 类型选了「自动」：先认格式再按它抓，顺便把结果告诉前端
                detected = sniff_type(sc["url"], http)
                sc["type"] = detected
            src = make_source(sc, http=http, global_cfg=cfg)
            if src is None:
                return self._json({"ok": False,
                                   "error": "未知类型：%r" % (sc.get("type"),)})
            items = src.fetch() or []
            sample = [it.title for it in items[:3]]
            return self._json({"ok": True, "count": len(items), "sample": sample,
                               "detected": detected})
        except Exception as e:
            # 报错要能指出「下一步改哪里」，不然用户只知道不通、不知道怎么办
            err, hint = str(e), ""
            if "not rss/atom" in err:
                hint = "这个地址返回的是网页、不是订阅源：类型改成「html」能抓页面上的链接"
            elif "feed/xml" in err.lower():
                hint = "这个地址是订阅源：类型改成「rss」"
            elif "json" in err.lower():
                hint = "这个地址返回的不是 JSON：类型改成「html」或「rss」试试"
            return self._json({"ok": False, "error": err, "hint": hint})

    def _post_report_make(self, cfg, body):
        """立刻生成一份日报（界面上「现在生成」那个按钮）。`day` 省略 = 昨天。

        2026-11-25 从 `do_POST` 里摘出来（38 行分支体）。
        """
        from .pipeline import daily_report
        day = (body.get("day") or "").strip() or None
        store = Store(_db_path(cfg))
        _logs = []
        try:
            path, text = daily_report(cfg, store, day=day,
                                      log=lambda m: _logs.append(str(m)))
        finally:
            store.close()
        if not path:
            outp = cfg.get("output") or {}
            root = ((outp.get("report_root") or "").strip()
                    or (outp.get("notes_root") or "").strip())
            dbp = _db_path(cfg)
            n = -1
            try:
                st2 = Store(dbp)
                try:
                    n = st2._db.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
                finally:
                    st2.close()
            except Exception as e:
                n = -2
                dbp = dbp + "  (打不开：%r)" % (e,)
            return self._json({"ok": False,
                               "error": "没生成",
                               "debug": {"notes_root": root or "（空）",
                                         "db": dbp,
                                         "ledger_rows": n,
                                         "day": day or "（昨天）",
                                         # 关键：写盘失败时 daily_report 会 log 一句再返回空，
                                         # 不把日志拿出来就只能瞎猜（2026-11-22 踩过）
                                         "logs": _logs[-6:] or "（无日志 → 说明是「那天没数据」这条出口）",
                                         "text_len": len(text or "")}})
        return self._json({"ok": True, "path": path, "text": text})

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        p = u.path.rstrip("/") or "/"
        q = urllib.parse.parse_qs(u.query)
        # ⚠️ **`C.load()` 要放在 try 里面**（2026-11-25 体检）：
        # 它本身很健壮（`_read_json` 吞掉一切异常、读坏了还先备份再回退默认），
        # 但它在 try 外面时，一旦真的抛了（磁盘 I/O 错、路径异常），
        # 这个请求**不会返回任何响应** —— 浏览器看到的是连接被重置，
        # 而服务日志里只有一段 traceback，用户完全不知道发生了什么。
        # 放进 try 最坏也只是 500 + 一句错误说明。
        try:
            cfg = C.load()
            if p == "/":
                # 浏览器打开根路径 → 给页面。**这就是「自带 Web 界面」**
                return self._static("index.html")

            if p == "/api":
                return self._json({
                    "ok": True, "name": "patrol", "version": __version__,
                    "endpoints": ["/api/ping", "/api/stats", "/api/sources",
                                  "/api/config", "/api/fetch", "/api/judge",
                                  "/api/run", "/api/cancel"],
                })

            if p == "/api/ping":
                return self._json({"ok": True, "version": __version__,
                                   "web_stamp": _web_stamp()})

            if p == "/api/obsidian":
                # 笔记路径 → Obsidian URL（2026-11-24 用户问「不能接 obsidian 吗」）
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                raw = (q.get("path") or [""])[0]
                real = _allowed_path(cfg, raw)
                if not real:
                    return self._json({"ok": False, "error": "路径不在笔记库下"}, 403)
                u = _obsidian_url(real)
                if not u:
                    return self._json({"ok": False,
                                       "error": "这个路径不在任何 Obsidian vault 里"})
                return self._json({"ok": True, "url": u})

            if p == "/api/open_probe":
                return self._get_open_probe(cfg, q)

            if p == "/api/file":
                return self._get_file(cfg, q)

            if p == "/api/diag":
                return self._get_diag()

            if p == "/api/autostart":
                # 开机自启：**只读状态 + 怎么装的指引**，不提供「一键装」。
                # 理由（2026-11-22 实测）：打包后的 exe 拿不到建计划任务的权限
                # （CIM 和 schtasks 都被 Access is denied），界面上放一个点了必然报错的
                # 按钮比不放更糟。能做的和做不到的，分开摆。
                from . import autostart as A
                exists, desc = A.status()
                exe, args = A.launch_parts(config=C.user_file())
                cmd = ('& "%s" autostart print --config "%s" > $env:TEMP\\a.ps1; '
                       'powershell -NoProfile -ExecutionPolicy Bypass -File $env:TEMP\\a.ps1'
                       % (exe, C.user_file()))
                return self._json({"ok": True, "installed": bool(exists), "detail": desc,
                                   "task": A.TASK_NAME, "command": cmd,
                                   "args": args})

            if p == "/api/report":
                return self._get_report(cfg, q)

            if p == "/api/stats":
                days = int((q.get("days") or ["7"])[0])
                store = Store(_db_path(cfg))
                try:
                    return self._json({
                        "ok": True,
                        "queue": store.queue_size(),
                        "days": days,
                        "by_source_tier": store.stats(days=days),
                        "notes": store.note_stats(),
                        "usage": _usage_recent(),
                    })
                finally:
                    store.close()

            if p == "/api/sources":
                # 顺带把每个源的「抓取尝试统计」带回去（2026-11-25 体检）：
                # 界面只看得到「上次抓取 ✓19 ✗1」，看不出「V2EX 已经连续失败 26 次」——
                # 那个源是**真的挂了**（直连 40 秒超时），但用户会以为「它没内容」。
                # 数据本来就在 `source_runs` 里（v0.1.87 加的），只是没接到界面上。
                _rs = {}
                try:
                    _st = Store(_db_path(cfg))
                    try:
                        _rs = _st.source_run_stats(days=7)
                    finally:
                        _st.close()
                except Exception:
                    _rs = {}
                return self._json({
                    "ok": True,
                    "types": known_types(),
                    "sources": cfg.get("sources") or [],
                    "run_stats": _rs,
                })

            if p == "/api/source-templates":
                return self._json({"ok": True, "templates": SOURCE_TEMPLATES})

            if p == "/api/progress":
                # 「跑一轮」这种长操作要有进度（2026-11-23 用户要求）。
                # 为什么用轮询不用 SSE：一秒一次足够、断线自愈、不用管连接生命周期。
                from .pipeline import PROGRESS as _PG
                d = dict(_PG)
                d["elapsed"] = (int(time.time() - d.get("started", 0))
                                if d.get("started") else 0)
                return self._json({"ok": True, "progress": d})

            if p == "/api/judge/standard":
                # 把内置的三档定义原文给界面看（2026-11-22 用户：内置标准要能让人知道是什么）。
                # 只返回「档位那一段」，不含归簇和 JSON 格式——那两段是契约，不给人看也不给人改。
                try:
                    from .judge import SYSTEM as _SYS
                    i = _SYS.find("一、打档位")
                    j = _SYS.find("二、归簇")
                    text = _SYS[i:j].strip() if i >= 0 and j > i else _SYS
                except Exception as e:
                    text = "读不到内置标准：" + str(e)
                return self._json({"ok": True, "text": text})

            if p == "/api/items":
                return self._get_items(cfg, q)

            if p == "/api/search":
                return self._get_search(cfg, q)

            if p == "/api/bili/user":
                r = _bili_user(cfg, (q.get("mid") or ["0"])[0])
                return self._json(dict({"ok": not r.get("error")}, **r))

            if p == "/api/bili/hot":
                r = _bili_tool(cfg, "hot", pn=(q.get("pn") or ["1"])[0])
                return self._json(dict({"ok": not r.get("error")}, **r))
            if p == "/api/bili/rank":
                r = _bili_tool(cfg, "rank", rid=(q.get("rid") or ["0"])[0])
                return self._json(dict({"ok": not r.get("error")}, **r))
            if p == "/api/bili/search":
                r = _bili_tool(cfg, "search", q=(q.get("q") or [""])[0],
                               page=(q.get("page") or ["1"])[0])
                return self._json(dict({"ok": not r.get("error")}, **r))

            if p == "/api/models":
                return self._json({"ok": True, "groups": _available_models(cfg)})

            if p == "/api/capabilities":
                return self._json({"ok": True, "capabilities": _capabilities(cfg)})

            if p == "/api/config":
                return self._json({"ok": True, "config": _redact(cfg)})

            # 非 /api 路径 → 试静态文件（单页应用的回退走这里）
            if not p.startswith("/api"):
                return self._static(p)
            return self._json({"ok": False, "error": "not found: " + p}, 404)
        except Exception as e:
            return self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}, 500)

    # ── POST ──
    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        p = u.path.rstrip("/") or "/"
        # 同 do_GET：`C.load()` 收进 try，别让一个配置读取异常变成「没有响应」
        try:
            cfg = C.load()
            # 防 DNS rebinding：Host 必须是本机名（详见 `_host_ok`）。
            # 放在 CSRF 检查之前——Host 都不对，后面不用看了。
            if not self._host_ok():
                return self._json(
                    {"ok": False, "error": "拒绝访问（Host 不是本机）"}, 403)
            # 防 CSRF：跨域 POST 一律拒（详见 `_same_origin` 的说明）。
            if not self._same_origin():
                return self._json(
                    {"ok": False, "error": "拒绝跨站请求（Origin 不是本机）"}, 403)
            body = self._body()
            if p == "/api/source-detect":
                # 「这个地址返回的是什么格式」——别让人对着 rss/html/api/bili 猜
                url = (body.get("url") or "").strip()
                if not url:
                    return self._json({"ok": False, "error": "地址为空"})
                fc = cfg.get("fetch") or {}
                try:
                    from .http import Http
                    http = Http(timeout=fc.get("timeout") or 25,
                                user_agent=fc.get("user_agent"),
                                retries=0, proxy=fc.get("proxy"))
                    return self._json({"ok": True, "type": sniff_type(url, http)})
                except Exception as e:
                    # 这里是「测这个源能不能通」失败 —— 用户要知道是网络/证书/超时
                    return self._json({"ok": False,
                                       "error": "探测失败（%s）：%s"
                                                % (type(e).__name__, str(e)[:140])})

            if p == "/api/source-test":
                return self._post_source_test(cfg, body)

            if p == "/api/report-make":
                return self._post_report_make(cfg, body)

            if p == "/api/fetch":
                only = body.get("sources") or None
                if isinstance(only, str):
                    only = [only]
                # 临时源：抓一个没配置过的 UP 主 / 关键词，不写进配置（2026-11-25 加）
                adhoc = body.get("adhoc") or None
                if isinstance(adhoc, dict):
                    adhoc = [adhoc]
                store = Store(_db_path(cfg))
                try:
                    added, results = fetch_all(cfg, store, log=lambda m: None,
                                               only=only, adhoc=adhoc)
                    return self._json({"ok": True, "added": added,
                                       "sources": results,
                                       "only": only or [],
                                       "queue": store.queue_size()})
                finally:
                    store.close()

            if p == "/api/judge":
                store = Store(_db_path(cfg))
                try:
                    _CANCEL["judge"] = False          # 每次开跑先把上次的取消标志清掉
                    st = judge_pending(cfg, store, log=lambda m: None,
                                       limit=body.get("limit"),
                                       should_stop=lambda: _CANCEL["judge"])
                    st["ok"] = True
                    st["queue"] = store.queue_size()
                    return self._json(st)
                finally:
                    _CANCEL["judge"] = False
                    store.close()

            if p == "/api/open":
                return self._post_open(cfg, body)

            if p == "/api/cancel":
                # 只置标志、不硬断：让手头这一条评完再停，账本不会留半条。
                _CANCEL["judge"] = True
                return self._json({"ok": True,
                                   "note": "已请求取消：当前这条评完就停，已评的保留"})

            if p == "/api/item/mark":
                # 已读 / 收藏（2026-11-23）。对标同类软件的「已读 + 收藏」两态：
                # 账本上千条，列表里翻时分不清哪些处理过 —— 这是实际痛点。
                # 只更新传了的字段；两个都没传就报错，别静默成功。
                key = str(body.get("key") or "").strip()
                if not key:
                    return self._json({"ok": False, "error": "缺 key"})
                has_read = "read" in body
                has_star = "star" in body
                if not (has_read or has_star):
                    return self._json({"ok": False,
                                       "error": "read / star 至少要传一个"})
                store = Store(_db_path(cfg))
                try:
                    ok2, st2 = store.mark(
                        key,
                        read=bool(body["read"]) if has_read else None,
                        star=bool(body["star"]) if has_star else None)
                    counts = store.mark_counts()
                finally:
                    store.close()
                if not ok2:
                    return self._json({
                        "ok": False,
                        "error": "这条不在账本里（可能还在队列，未评级）"})
                return self._json({"ok": True, "read": st2["read"],
                                   "star": st2["star"], "counts": counts})

            if p == "/api/run":
                st = run_once(cfg, log=lambda m: None)
                st["ok"] = True
                return self._json(st)

            if p == "/api/write/preview":
                from . import write as W
                return self._json(dict({"ok": True},
                                       **W.preview(body.get("bvid") or "",
                                                   body.get("text") or "", cfg)))

            if p == "/api/write/comment":
                # **对外发评论**：三道闸在 write.check_gates 里，这里只负责转交
                from . import write as W
                ok, payload = W.add_comment(body.get("bvid") or "",
                                            body.get("text") or "",
                                            cfg, confirm=(body.get("confirm") is True))
                return self._json(dict({"ok": ok}, **payload), 200 if ok else 400)

            if p == "/api/chat":
                return self._chat(body)

            if p == "/api/config":
                return self._set_config(body)

            return self._json({"ok": False, "error": "not found: " + p}, 404)
        except Exception as e:
            return self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}, 500)

    # ── 对话：自然语言改配置 ──
    def _chat(self, body):
        """配置管理对话：**LLM 只输出单个字段的动作，不产整份配置**。

        为什么不让它直接返回 JSON 补丁覆盖整份：写错一个字段就把用户配置冲了；
        单字段动作改错只错一处，而且能回显 from → to。
        """
        text = str(body.get("text") or "").strip()
        if not text:
            return self._json({"ok": False, "error": "text 不能为空"}, 400)
        if len(text) > 4000:
            return self._json({"ok": False, "error": "一次最多 4000 字"}, 400)

        cfg = C.load()
        # 对话用 chat 块；块里没单独配 api/model 时回落到顶层 llm（界面右下角选的那个）
        ch = C.llm_for(cfg, "chat")
        if not ch.get("enabled", True):
            return self._json({"ok": False, "error": "对话区已关闭（chat.enabled=false）"}, 400)

        from .judge import Judge   # 复用它的 key 查找与端点映射
        api = (ch.get("api") or "deepseek").lower()
        j = Judge({"api": api,
                   "model": ch.get("model") or "",
                   "timeout": ch.get("timeout") or 60})
        key = ((ch.get("api_key") or "").strip()
               or ((cfg.get("judge") or {}).get("api_key") or "").strip()
               or j.key)
        if not key:
            return self._json({
                "ok": False,
                "need_key": True,
                "error": "请先在配置里填 API key（chat.api_key 或 judge.api_key），或设环境变量 DEEPSEEK_API_KEY",
            }, 400)

        url, default_model = j._endpoint()
        payload = {
            "model": ch.get("model") or default_model,
            "messages": [
                {"role": "system", "content": _chat_system_prompt(cfg)},
                {"role": "user", "content": text},
            ],
            "max_tokens": int(ch.get("max_tokens") or 800),
            "temperature": float(ch.get("temperature") if ch.get("temperature") is not None else 0.2),
            "response_format": {"type": "json_object"},
        }
        timeout = float(ch.get("timeout") or 60)
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Authorization": "Bearer " + key},
                method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            raw = data["choices"][0]["message"]["content"]
        except Exception as e:
            # 超时/断网/额度用完都走这里：**给界面一句人话，不抛栈**
            return self._json({
                "ok": False,
                "error": "调用模型失败：%s: %s" % (type(e).__name__, str(e)[:160]),
            }, 502)

        try:
            action = _extract_json(raw)
        except Exception:
            # 模型没按格式回：原样给它看，但**不执行任何改动**
            return self._json({"ok": True, "reply": raw[:800], "changed": [],
                               "note": "模型没按 JSON 回复，已原样返回，未改动配置"})

        act = str(action.get("action") or "none").strip()
        reply = str(action.get("reply") or "").strip()
        if act != "set_config":
            return self._json({"ok": True, "reply": reply or "（模型没有回答）", "changed": []})

        path = action.get("path")
        tokens = _parse_path(path)
        if not tokens:
            return self._json({"ok": False, "error": "动作路径不合法：%r" % (path,)}, 400)
        if tokens[0] not in CONFIG_WRITABLE:
            return self._json({
                "ok": False, "rejected": path,
                "error": "字段 %s 不允许通过对话修改（允许：%s）" % (
                    tokens[0], ", ".join(sorted(CONFIG_WRITABLE - CHAT_FORBIDDEN))),
            }, 400)
        if tokens[0] in CHAT_FORBIDDEN:
            # 对外发送的开关只能人手动改，**不给模型这条通道**
            return self._json({
                "ok": False, "rejected": path,
                "error": "「%s」不允许通过对话修改——它控制对外发送，只能手动在配置里改" % tokens[0],
            }, 400)

        merged = C.load()          # 重新读，缩小与其他写入的竞争窗口
        cur, exists = _get_at(merged, tokens)
        if not exists:
            return self._json({
                "ok": False, "rejected": path,
                "error": "配置里没有这个字段：%s（不允许新建字段）" % path,
            }, 400)

        new_val = action.get("value")
        same_kind = (type(new_val) is type(cur)
                     or (isinstance(cur, (int, float)) and isinstance(new_val, (int, float))))
        if not same_kind:
            return self._json({
                "ok": False, "rejected": path,
                "error": "类型不对：%s 现在是 %s，给的是 %s" % (
                    path, type(cur).__name__, type(new_val).__name__),
            }, 400)

        if not _set_at(merged, tokens, new_val):
            return self._json({"ok": False, "error": "写入失败（父路径不存在）"}, 400)
        if not C.save(merged):
            return self._json({"ok": False, "error": "配置保存失败"}, 500)
        return self._json({
            "ok": True,
            "reply": reply or ("已修改 " + path),
            "changed": [{"path": path, "from": cur, "to": new_val}],
        })

    def _set_config(self, body):
        """改配置。**白名单 + 深合并 + 返回改后全文**。

        返回改后全文是刻意的：调用方（Web 界面 / 对话）看一眼就知道现在是什么样，
        不用再发一次 GET 来确认。
        """
        patch = body.get("config") if isinstance(body, dict) else None
        if not isinstance(patch, dict) or not patch:
            return self._json({"ok": False, "error": "body 要形如 {\"config\": {...}}"}, 400)

        bad = [k for k in patch if k not in CONFIG_WRITABLE]
        if bad:
            return self._json({
                "ok": False,
                "error": "这些键不允许通过 API 改：%s" % ", ".join(bad),
                "writable": sorted(CONFIG_WRITABLE),
            }, 400)

        cur = C.load()
        # 诊断日志：记下「谁在什么时候、用什么 patch、覆盖前的值是什么」。
        # 2026-11-22 排查「asr.enabled 莫名变 false」用——前端从没写过它，
        # 但文件里就是 false，只能靠这里抓现行。
        # ⚠️ 用内置 open()，不要用 io.open——本文件没 import io（第一版就栽在这）。
        try:
            _lp = os.path.join(os.path.dirname(C.USER_FILE) or "tmp", "config-writes.log")
            with open(_lp, "a", encoding="utf-8") as _f:
                _f.write("%s patchKeys=%s before.enabled=%s before.sources=%d\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    ",".join(sorted(patch.keys())),
                    (cur.get("asr") or {}).get("enabled"),
                    len(cur.get("sources") or [])))
        except Exception as _e:
            sys.stderr.write("config-writes.log failed: %r\n" % (_e,))
        merged = C._merge(cur, patch)
        # 🛑 防呆闸：**patch 里没提 sources，却把非空的源清成空** —— 一定是意外。
        # 2026-11-22 就发生过一次（22 个源全没了），查不出是谁写的。
        # 这种情况直接拒绝写，并留一份现场。真想清空就显式传 `sources: []`。
        if ("sources" not in patch) and (cur.get("sources") or []) and not (merged.get("sources") or []):
            try:
                shutil.copy2(C.USER_FILE, C.USER_FILE + ".refused-" + time.strftime("%Y%m%d-%H%M%S"))
            except Exception:
                pass
            return self._json({
                "ok": False,
                "error": "拒绝写入：这次改动没提 sources，却会把 %d 个数据源清空。"
                         "要清空请显式传 sources=[]。" % len(cur.get("sources") or []),
            }, 409)
        if not C.save(merged):
            return self._json({"ok": False, "error": "写配置失败"}, 500)
        return self._json({"ok": True, "changed": sorted(patch.keys()),
                           "config": _redact(merged)})







def _port_in_use(host, port):
    """端口是不是已经有人在用。

    ⚠️ 为什么不用「试着连一下」或者「用带 SO_REUSEADDR 的 socket 探」：
    Windows 的 `SO_REUSEADDR` 语义和 Linux 不同——**它允许两个进程绑同一个端口**，
    而 `ThreadingHTTPServer.allow_reuse_address` 默认就是开的。所以那种探法永远报
    「空闲」，第二个实例会**静默双开、两个进程共用一个 sqlite**，把账本写坏。

    唯一可靠的办法：用一个**没设** allow_reuse_address 的裸 socket 真 bind 一次，
    bind 不上就是有人在用。bind 成功后立刻 close，不会占住端口。
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, int(port)))
        return False
    except OSError:
        return True
    finally:
        try:
            s.close()
        except Exception:
            pass


def serve(port=DEFAULT_PORT, host="127.0.0.1"):
    """起服务。**阻塞**，Ctrl+C 退出。"""
    sys_stderr = __import__("sys").stderr
    if _port_in_use(host, port):
        # 第二个实例：说清原因再退，不要静默双开。
        # 打印用「端口已被占用」而不是「API 已起」——验收脚本靠这句话区分两种结局。
        if sys_stderr is not None:
            try:
                sys_stderr.write(
                    "[patrol] 端口 %d 已被占用，不再起第二个（已有实例在跑）\n" % int(port))
                sys_stderr.flush()
            except Exception:
                pass
        return 1
    class _QuietServer(ThreadingHTTPServer):
        """**客户端断开不该打成故障**（2026-11-27）。

        `socketserver` 的默认 `handle_error` 会打完整 traceback。而浏览器刷新 / 关标签页 /
        网络中断时，`wfile.write` 抛 `ConnectionAbortedError`（WinError 10053）是**常态**：

        日志实测看到的是两层 traceback ——
          ① 处理请求时写响应失败
          ② `do_GET` 的 except 想再写一个 500，又失败
        然后 `socketserver` 把这一串打成「Exception occurred during processing of request」。

        **这在日志里长得和真故障一模一样**，会把真问题淹掉。

        只吞「对端走了」这一类；其它异常照旧往上抛（不能把真故障也吞了）。
        """

        def handle_error(self, request, client_address):
            et = sys.exc_info()[0]
            if et and issubclass(et, (ConnectionAbortedError,
                                      ConnectionResetError,
                                      BrokenPipeError)):
                return          # 对端已经走了，没有「响应」可言
            super().handle_error(request, client_address)

    httpd = _QuietServer((host, int(port)), Handler)
    stop = threading.Event()
    threading.Thread(target=_auto_loop, args=(stop,), daemon=True).start()
    # pythonw.exe 下 sys.stderr 是 None，直接 .write 会 AttributeError 崩掉整个服务。
    # README 里记过这个坑；这里做兜底，让「无窗口常驻」能真的跑起来。
    # （sys_stderr 已在函数开头取好，下面 _log 直接闭包引用它）

    def _log(msg):
        if sys_stderr is None:
            return
        try:
            sys_stderr.write(msg)
            sys_stderr.flush()
        except Exception:
            pass

    _log("[patrol] API 已起：http://%s:%d\n" % (host, int(port)))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _log("\n[patrol] 停止\n")
    finally:
        stop.set()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    serve()
