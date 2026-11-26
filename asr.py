# -*- coding: utf-8 -*-
"""转写：B站视频 → 音频 → 文本。

**默认关，因为它是重活**：下载 + 解码 + 转写，一条几十秒到几分钟。
**走子进程**：faster-whisper 是第三方依赖，而 patrol 内核是零依赖——
放进子进程，没装就降级成空串，不崩、也不拖慢没装的人。

配置（config 的 asr 块）：
    enabled      false 时完全不碰
    python       跑转写的解释器（默认 sys.executable；exe 里没装就降级）
    script       外部转写脚本（默认空 = 用内置 -c 调 faster_whisper）
    model        faster-whisper 模型名（默认 small）
    timeout      单条超时秒数
    max_seconds  只转前 N 秒（防超长视频）
    ffmpeg       ffmpeg 路径（默认从 PATH 找）
    cache_dir    结果缓存（默认账本同级 asr-cache/）
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

from . import http as H

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

#: 上一次 `_run_worker` 失败的原因（2026-11-25 加）。
#:
#: 为什么需要它：worker 跑在子进程里，失败时只有 stderr 有真相，而函数签名只返回文本。
#: 结果就是「av 的 DLL 加载失败」被上层当成「音频里没人说话」。
#: 用一个模块级变量把它带出去，比改三个函数的签名风险低得多。
_LAST_WORKER_ERR = ""


def _panic_of(stderr_text):
    """从 worker 的 stderr 里抠出「真正的死因」，给界面看。

    优先抓 Python 异常最后一行（`XxxError: ...`），抓不到就截末尾。
    """
    t = (stderr_text or "").strip()
    if not t:
        return "转写子进程异常退出（没有输出）"
    lines = [x.strip() for x in t.splitlines() if x.strip()]
    for ln in reversed(lines):
        # 典型形态：`ImportError: DLL load failed while importing _core: ...`
        if "Error" in ln or "Exception" in ln:
            return ln[:180]
    return lines[-1][:180]


# 内置 worker：不依赖主区任何脚本，只要有 faster_whisper 就能跑。
# 用 -c 而不是独立文件——少一个要跟着打包/同步的部件。
#
# ⚠️ **try 必须包住 transcribe，而不只是加载**：
# 2026-11-21 实测，机器有 GPU 但缺 `cublas64_12.dll` 时——
# 模型能加载成功，**推理到第一段才抛 RuntimeError**。
# 只包加载的话，异常会从 worker 冒出去，最后表现成「装了却说没转出来」，原因还看不出来。
# 想强制用 CPU 就设 `PATROL_ASR_DEVICE=cpu`。
_INLINE = (
    "import os, sys\n"
    "os.environ.setdefault('HF_ENDPOINT', 'https://hf-mirror.com')\n"
    "from faster_whisper import WhisperModel\n"
    "root = os.environ.get('WHISPER_MODELS_DIR') or None\n"
    "want = (os.environ.get('PATROL_ASR_DEVICE') or 'cuda').lower()\n"
    "\n"
    "def run(m):\n"
    "    # VAD（去静音段）依赖 onnxruntime；装在 pylibs 这类非系统目录时经常 DLL\n"
    "    # 加载失败（2026-11-22 实测），而它一失败整个转写就失败、还退化成空串。\n"
    "    # 所以 VAD 只当优化：能开就开，开不了照转。\n"
    "    try:\n"
    "        segs, _ = m.transcribe(sys.argv[2], language='zh', vad_filter=True)\n"
    "    except Exception as e:\n"
    "        sys.stderr.write('[asr] VAD 不可用（%s），关掉重试\\n' % type(e).__name__)\n"
    "        segs, _ = m.transcribe(sys.argv[2], language='zh', vad_filter=False)\n"
    "    return ''.join(s.text for s in segs)\n"
    "\n"
    "out = None\n"
    "if want != 'cpu':\n"
    "    try:\n"
    "        m = WhisperModel(sys.argv[1], device='cuda', compute_type='float16',\n"
    "                         download_root=root)\n"
    "        out = run(m)\n"
    "        sys.stderr.write('[asr] device=cuda\\n')\n"
    "    except Exception as e:\n"
    "        sys.stderr.write('[asr] cuda 失败（%s），退回 cpu\\n' % type(e).__name__)\n"
    "if out is None:\n"
    "    m = WhisperModel(sys.argv[1], device='cpu', compute_type='int8', download_root=root)\n"
    "    out = run(m)\n"
    "    sys.stderr.write('[asr] device=cpu\\n')\n"
    "sys.stdout.write(out)\n"
)


def _a(cfg):
    return cfg.get("asr") or {}


def cache_dir(cfg):
    outp = cfg.get("output") or {}
    ledger = outp.get("ledger") or ""
    base = os.path.dirname(ledger) if ledger else os.path.join(tempfile.gettempdir(), "patrol")
    d = _a(cfg).get("cache_dir") or os.path.join(base, "asr-cache")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _http(cfg):
    f = cfg.get("fetch") or {}
    return H.Http(timeout=float(f.get("timeout") or 25), user_agent=_UA, retries=1,
                  proxy=f.get("proxy"))


def _audio_url(bvid, cfg, log=None):
    """bvid → `(cid, 音频直链, 失败原因)`。拿不到时 url 为空，`err` 说明卡在哪一步。

    ⚠️ **B站 请求强制直连，不走 `fetch.proxy`**（2026-11-24 实测修）：
    代理是给 GitHub / arXiv 这些国外源用的；B站 是国内站，走代理反而更容易挂。
    实测症状：`fetch.proxy=10808` 但 Clash 没开时，B站 请求全 `10061 拒绝连接`，
    外面只看到「取不到音频流」——像 B站 不给接口了，实际是代理不通。

    ⚠️ 也不能传 `proxy=""` 给 `Http`：它内部是 `proxy or 环境变量`，
    传空会**退回 `HTTPS_PROXY`**。所以这里自己建一个不带代理的 opener。
    """
    import urllib.request as _ur
    _op = _ur.build_opener(_ur.ProxyHandler({}))   # {} = 不走任何代理
    hdrs = {"Referer": "https://www.bilibili.com/", "User-Agent": _UA}

    def _gj(url):
        req = _ur.Request(url, headers=hdrs)
        with _op.open(req, timeout=25) as r:
            return json.loads(r.read().decode("utf-8"))

    try:
        d = _gj("https://api.bilibili.com/x/web-interface/view?bvid=" + bvid)
        if d.get("code") not in (0, None):
            return None, "", "视频接口 code=%s（%s）" % (d.get("code"), d.get("message"))
        cid = (d.get("data") or {}).get("cid")
        if not cid:
            return None, "", "响应里没有 cid"
        u = ("https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s&fnval=16&fourk=1"
             % (bvid, cid))
        p = _gj(u)
        if p.get("code") not in (0, None):
            return cid, "", "playurl code=%s（%s）" % (p.get("code"), p.get("message"))
        dash = ((p.get("data") or {}).get("dash") or {})
        auds = dash.get("audio") or []
        if not auds:
            return cid, "", "dash 里没有 audio（可能需登录态，或这视频没音轨）"
        # 取码率最低的那条：转写不需要高音质，省流量
        auds.sort(key=lambda x: x.get("bandwidth") or 0)
        return cid, (auds[0].get("baseUrl") or auds[0].get("base_url") or ""), ""
    except Exception as e:
        return None, "", "连不上 B站：%s: %s" % (type(e).__name__, str(e)[:70])


def _ffmpeg(cfg):
    p = (_a(cfg).get("ffmpeg") or "").strip()
    if p and os.path.exists(p):
        return p
    return shutil.which("ffmpeg") or ""


def _run_worker(wav, cfg, log=None):
    # `global` 必须写在函数最前面（Python 语法要求，2026-11-25 踩）
    global _LAST_WORKER_ERR
    a = _a(cfg)
    py = (a.get("python") or "").strip() or sys.executable
    # 档位跟随主系统（DSH voice-mode 的三档）：
    #   auto       = 显卡优先、最准   → medium，让 worker 自己试 cuda
    #   cpu        = 仅 CPU、省显存   → small + 强制 cpu
    #   sensevoice = SenseVoice       → 本程序还没接，在 transcribe_bili 里挡掉
    gear = (a.get("gear") or "auto").strip().lower()
    # 模型：**配置优先**（`asr.model`），留空才按档位给默认。
    # 之前这两个是写死的（auto→medium / cpu→small），配置里的 `model` 从来没人读——
    # 2026-11-22 用户说「不能下拉选模型」才发现。
    model = str(a.get("model") or "").strip()
    if not model:
        model = "small" if gear == "cpu" else "medium"
    # 强制 CPU 只有「运行设备 = cpu」这一条路。
    # ⚠️ 以前还读 `asr.device`，那是和 gear 重复的隐藏字段（界面上没有入口），
    # 2026-11-22 删掉——两个开关管同一件事，迟早对不上。
    dev = "cpu" if gear == "cpu" else ""
    script = (a.get("script") or "").strip()
    timeout = float(a.get("timeout") or 600)
    if script:
        cmd = [py, script, wav, model]
    else:
        cmd = [py, "-c", _INLINE, model, wav]
    env = dict(os.environ)
    env.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    # faster-whisper 可以装在非系统目录（用户要求「模型和软件不装 C 盘」）：
    # 配了 pylibs 就把它加到 PYTHONPATH 最前面，内置 worker 的 `-c` 也能找到。
    pl = str(a.get("pylibs") or "").strip()
    if pl:
        env["PYTHONPATH"] = pl + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    # whisper 模型放哪。**不设它会去 HuggingFace 现下**——而这台机器可能没外网，
    # 表现是 `LocalEntryNotFoundError: getaddrinfo failed`，还退化成空串（2026-11-22 踩）。
    # 模型已在本地的机器必须配这一项。
    md = str(a.get("models_dir") or "").strip()
    if md:
        env["WHISPER_MODELS_DIR"] = md
    if dev:
        env["PATROL_ASR_DEVICE"] = dev     # "cpu" 可强制走 CPU，绕开 cublas 缺失
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, env=env)
    except Exception as e:
        _wlog(log, "[asr] 起子进程失败：%r" % e)
        return ""
    if r.returncode != 0:
        # ⚠️ **不能只返回空串**：转写失败和「这段没人说话」在调用方看来一模一样，
        # 2026-11-22 就是因为这里吞了 stderr，查了半天以为音频没问题。
        _detail = r.stderr.decode("utf-8", "replace").strip()
        _wlog(log, "[asr] 子进程退出码 %d：%s"
              % (r.returncode, _detail[-600:]))
        # **把原因留给调用方**（2026-11-25 体检）：
        # 上面那句只进日志，而账本/界面看的是返回值。实测这台机器 `av` 的 DLL 加载失败
        # （`ImportError: DLL load failed while importing _core`），
        # 却因为这里只返回 ""，界面显示成「转完了，但没出字（可能没人声）」——
        # **把环境故障说成了内容问题，用户会去查视频有没有人说话**。
        _LAST_WORKER_ERR = _panic_of(_detail)
        return ""
    _LAST_WORKER_ERR = ""
    err = r.stderr.decode("utf-8", "replace").strip()
    if err:
        # 正常退出也可能带着「cuda 失败退回 cpu」这类信息，值得看一眼
        _wlog(log, "[asr] " + err[-300:])
    return r.stdout.decode("utf-8", "replace").strip()


def _wlog(log, msg):
    if log is None:
        return
    try:
        log(msg)
    except Exception:
        pass


def _run_api(wav, cfg, log=None):
    """走云端转写：OpenAI 兼容的 `POST {base}/audio/transcriptions`。

    **手写 multipart，不引 requests**——内核零依赖。
    兼容的服务：OpenAI、硅基流动（`FunAudioLLM/SenseVoiceSmall`）、
    以及任何照这个格式实现的网关。
    """
    a = _a(cfg)
    ac = a.get("api") or {}
    key = str(ac.get("key") or "").strip()
    base = str(ac.get("base_url") or "").strip().rstrip("/")
    model = str(ac.get("model") or "").strip()
    if not key:
        if log:
            log("[asr] 云端转写没配 key（设置 → 转写 → API key）")
        return ""
    if not base or not model:
        if log:
            log("[asr] 云端转写缺 base_url 或 model")
        return ""
    try:
        with open(wav, "rb") as f:
            audio = f.read()
    except Exception:
        return ""

    boundary = "----patrol" + os.urandom(10).hex()
    parts = []

    def _field(name, value):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, name, value)).encode("utf-8"))

    _field("model", model)
    _field("response_format", "json")
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
                  "filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n"
                  % boundary).encode("utf-8"))
    parts.append(audio)
    parts.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    body = b"".join(parts)

    try:
        req = urllib.request.Request(
            base + "/audio/transcriptions", data=body, method="POST",
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary,
                     "Authorization": "Bearer " + key})
        with urllib.request.urlopen(req, timeout=float(ac.get("timeout") or 120)) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        return str(d.get("text") or "").strip()
    except Exception as e:
        if log:
            log("[asr] 云端转写失败：%s" % str(e)[:140])
        return ""


def _cleanup_old_tmp(max_age_hours=24):
    """清掉上次被强杀留下的 `patrol-asr-*` 临时目录（2026-11-26 加）。

    **为什么需要**：`mkdtemp` 建的目录靠 `finally` 里的 `rmtree` 清 ——
    但 **`Stop-Process -Force` 或进程崩溃时 `finally` 根本不执行**，
    于是每被强杀一次就漏一个。

    实测代价：2026-11-22~24 的转写测试期（那几天反复重启服务），
    exe 目录下积了 **105 个目录、2143 MB**（每个里是 a.m4s + a.wav），
    一直没人知道——因为它们在 `current\` 里，不在笔记库也不在临时目录。

    扫两个地方：系统临时目录 + **exe/python 所在目录**
    （exe 版曾把 TEMP 指到自己目录下，所以残留在那儿）。
    只删 **24 小时前** 的，正在跑的那次不会被误删。
    """
    import glob
    bases = {tempfile.gettempdir()}
    try:
        bases.add(os.path.dirname(os.path.abspath(sys.executable)))
    except Exception:
        pass
    for base in bases:
        for d in glob.glob(os.path.join(base, "patrol-asr-*")):
            try:
                if time.time() - os.path.getmtime(d) > max_age_hours * 3600:
                    shutil.rmtree(d, ignore_errors=True)
            except Exception:
                # ⚠️ 这里**只该吞「删不掉」**（文件被占用之类），不该吞编程错误。
                # 2026-11-26 踩：这个函数第一版忘了 `import time`，
                # 于是每次调用都在 `time.time()` 抛 NameError，
                # **被这个 except 吞掉 → 一个目录都没删，而且看起来"跑过了"**。
                # 现在 time 已 import；真删不掉时 rmtree 的 ignore_errors 也会兜住。
                pass


def transcribe_bili(bvid, cfg, log=None):
    """bvid → `(文本, 失败原因)`。成功时原因为空串。

    **为什么返回二元组**（2026-11-24 改）：原来失败一律返回空串，
    外层分不清「音频里没人说话」（该跳过）和「取不到音频/下载失败」（该修）——
    两者都记成 `asr_chars=0`，界面显示「转过但没出字」，用户看不懂。
    现在失败原因跟着文本一起回去，账本存进 `asr_error`。
    """
    if not bvid or not _a(cfg).get("enabled"):
        return "", "转写未启用"
    # 转写前顺手清一次被强杀留下的临时目录（2026-11-26）。
    # 放在这里而不是启动时：**只有真的用到转写才付这个扫描代价**，
    # 而且此时正在跑的临时目录都是刚刚建的（< 24h），不会被误删。
    _cleanup_old_tmp()
    # 引擎：local = 本机 faster-whisper，api = 云端（OpenAI 兼容转写接口）。
    # 「档位」是本机模式的东西，走 API 时不适用，别拿它拦人。
    eng = (_a(cfg).get("engine") or "local").strip().lower()
    if eng != "api" and (_a(cfg).get("gear") or "auto").strip().lower() == "sensevoice":
        if log:
            log("[asr] 转写档位 SenseVoice 还没接进来，先选「自动」或「仅 CPU」")
        return "", "挡位 SenseVoice 还没接进来"
    c = os.path.join(cache_dir(cfg), bvid + ".txt")
    if os.path.exists(c):
        try:
            with open(c, encoding="utf-8") as f:
                return f.read().strip(), ""
        except Exception:
            pass

    _cid, url, _err = _audio_url(bvid, cfg, log=log)
    if not url:
        # 2026-11-24：**把原因打出来**。原来只说「取不到音频流」，
        # 排查时分不清是代理不通 / BV 号错 / 没音轨 / 要登录 —— 一句话什么都看不出来。
        if log:
            log("[asr] %s 取不到音频流：%s" % (bvid, _err or "原因未知"))
        return "", ("取不到音频流：" + (_err or "原因未知"))
    ff = _ffmpeg(cfg)
    if not ff:
        if log:
            log("[asr] 找不到 ffmpeg，跳过转写")
        return "", "找不到 ffmpeg"

    tmp = tempfile.mkdtemp(prefix="patrol-asr-")
    try:
        raw = os.path.join(tmp, "a.m4s")
        wav = os.path.join(tmp, "a.wav")
        # ⚠️ 音频下载也**必须直连**（2026-11-24 修）：和 _audio_url 同一个理由。
        # `_http(cfg)` 会走 `fetch.proxy`（那是给 GitHub/arXiv 的），B站 走代理反而挂——
        # 而且挂了之后外面只看到「转过但没出字」，像是音频没人声。
        import urllib.request as _ur
        _op = _ur.build_opener(_ur.ProxyHandler({}))
        _req = _ur.Request(url, headers={"Referer": "https://www.bilibili.com/",
                                         "User-Agent": _UA})
        with _op.open(_req, timeout=180) as _r:
            data = _r.read()
        with open(raw, "wb") as f:
            f.write(data)
        limit = str(int(_a(cfg).get("max_seconds") or 900))
        try:
            subprocess.run([ff, "-y", "-i", raw, "-t", limit,
                            "-ar", "16000", "-ac", "1", wav],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=300)
        except Exception as e:
            if log:
                log("[asr] ffmpeg 转码失败：%s: %s" % (type(e).__name__, str(e)[:80]))
        if not os.path.exists(wav):
            # 2026-11-24：这里原来静默返回空，排查时分不清是转码失败还是没人声
            if log:
                log("[asr] %s 没生成 wav（ffmpeg 可能不认识这个音频格式）" % bvid)
            return "", "ffmpeg 没转出 wav（可能不认识这个音频格式）"
        # 下载 + 转 wav 两步两种引擎都要，只有最后一步不同
        txt = _run_api(wav, cfg, log) if eng == "api" else _run_worker(wav, cfg, log)
        if txt:
            try:
                with open(c, "w", encoding="utf-8") as f:
                    f.write(txt)
            except Exception:
                pass
        # 转出空文本：可能是真的没人声，也可能是 worker 挂了。
        # **不能一句话糊过去**（2026-11-25 体检）：这台机器实测是
        # `ImportError: DLL load failed while importing _core`（av 库坏了），
        # 而原来这里只会说「可能没人声，也可能环境降级」——
        # 用户会去查视频有没有人说话，而真正坏的是 Python 环境。
        if txt:
            return txt, ""
        _why = (_LAST_WORKER_ERR or "").strip()
        if _why:
            return "", "转写失败：%s" % _why
        return "", "转完了，但没出字（音频里确实没有可识别的人声）"
    except Exception as e:
        # 2026-11-24：原来是 `except Exception: return ""`，把下载失败/超时全吞了。
        # 结果就是账本里只留一个 0，看起来像"音频里没人说话"。
        if log:
            log("[asr] %s 转写链路失败：%s: %s" % (bvid, type(e).__name__, str(e)[:90]))
        return "", ("转写链路失败：%s" % str(e)[:80])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
