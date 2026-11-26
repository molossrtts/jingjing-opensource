# -*- coding: utf-8 -*-
"""统一的 HTTP 客户端。

**为什么单独一层**：三个地方要用同一套超时/重试/UA（rss / html / fetch），
各写一份迟早漂移——而且「重试」写错一次就是静默失败。

⚠️ 只用标准库 `urllib`：内核零第三方依赖是刻意的，
   差一个 `requests` 就得多维护一个 venv。
"""
import gzip
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib


class Http:
    def __init__(self, timeout=25, user_agent=None, retries=2, proxy=None, direct=False):
        self.timeout = timeout
        self.ua = user_agent or "patrol/0.1"
        self.retries = max(0, int(retries))
        # `direct=True` = **强制直连，连环境变量都不看**（2026-11-24 加）。
        # 为什么要单独一个开关：下面那层「空则退回环境变量」是对的（配置写空不该等于禁用），
        # 但国内站（B站）恰恰需要「明确不走代理」——而 `proxy=""` 达不到这个意思。
        # 实测：`fetch.proxy=10808` 但 Clash 没开时，B站 请求全 `10061 拒绝连接`，
        # 外面只看到「取不到音频流 / 抓取失败」，看不出是代理的锅。
        if direct:
            self.proxy = ""
            self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            return
        # 代理：配置优先，**空则退回环境变量**（2026-11-22 加）。
        # 为什么需要这层兜底：发版验收跑在 `init` 生成的**全新默认配置**上，
        # 默认值里没有 proxy —— 这台机器直连 GitHub 会在 SSL 握手超时，
        # 于是验收第 2 项「真实抓取」必挂。环境变量是标准做法，
        # 配置里写空表示「没指定」，不是「禁用代理」。
        _env_px = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
                   or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy") or "")
        self.proxy = (proxy or "").strip() or _env_px.strip()

        # ⚠️ **代理端口连不上就退回直连**（2026-11-24 修，用户报「等待时间太长」）。
        #
        # 实测：配置里 `fetch.proxy=10808`，但 Clash 没开时 —— 20 个源**全部**先等满
        # `timeout × retries`（25 × 3 = 75 秒）才失败，一轮跑下来几分钟、一条都没抓到。
        # 而失败原因只是「代理没开」，用户看出来的是「软件卡住了」。
        #
        # 探测成本 0.4 秒，摊到每个 Http 实例（每个源一个）上可以忽略；
        # 换掉的是「每个源白等 75 秒」。
        if self.proxy:
            try:
                from urllib.parse import urlparse as _up
                import socket as _sock
                _u = _up(self.proxy if "://" in self.proxy else "http://" + self.proxy)
                _host = _u.hostname or ""
                _port = _u.port or (443 if _u.scheme == "https" else 80)
                if _host:
                    _c = _sock.create_connection((_host, _port), timeout=0.4)
                    _c.close()
            except Exception:
                # 连不上 → 直连。**不静默**：让调用方能在日志里看到一句
                self.proxy_note = "配置的代理 %s 连不上，本轮改走直连" % self.proxy
                self.proxy = ""
        self._opener = self._build_opener()

    def _build_opener(self):
        """有代理就走代理；**本地地址永远直连**。

        为什么：代理软件通常不转发 127.0.0.1，走代理反而连不上自己的服务
        （上次发版验收就踩过：本地 API 被代理带走，验收自己把自己绕死）。
        """
        if not self.proxy:
            return urllib.request.build_opener()
        handler = urllib.request.ProxyHandler({
            "http": self.proxy,
            "https": self.proxy,
            "no": "127.0.0.1,localhost",
        })
        return urllib.request.build_opener(handler)

    def get(self, url, headers=None, timeout=None):
        """GET 一个 URL → (bytes, final_url)。

        失败抛 `RuntimeError`，**带状态码和 URL**——调用方要能区分
        「网络不通」和「404 / 403」。
        """
        hdrs = {
            "User-Agent": self.ua,
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
        }
        hdrs.update(headers or {})
        last = None
        for attempt in range(self.retries + 1):
            try:
                req = urllib.request.Request(url, headers=hdrs)
                with self._opener.open(req, timeout=timeout or self.timeout) as r:
                    raw = r.read()
                    enc = (r.headers.get("Content-Encoding") or "").lower()
                    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
                        raw = gzip.decompress(raw)
                    elif enc == "deflate":
                        raw = zlib.decompress(raw)
                    return raw, r.geturl()
            except urllib.error.HTTPError as e:
                # 4xx 不重试——重试一个 404 只是浪费
                if 400 <= e.code < 500:
                    raise RuntimeError("HTTP %d: %s" % (e.code, url))
                last = "HTTP %d: %s" % (e.code, url)
            except Exception as e:
                last = "%r: %s" % (e, url)
                # ⚠️ **代理失败就立刻降级直连**（2026-11-26 实测出来的）：
                # 上面那个探测只检查「端口能不能连」，而 Clash **端口在监听、
                # 转发是坏的**时探测照样通过 —— 于是所有请求都走坏代理、全部超时。
                # 实测同一时刻：HN 直连 0.7 秒通、走代理 12 秒超时。
                #
                # 为什么立刻降级而不是等重试完：**代理坏了重试也没用**，
                # 而重试一轮要 15 秒，两个源就能把 60 秒预算吃光。
                # 降级后**不等 sleep，直接再来一次**——直连往往几百毫秒就通。
                if self.proxy and attempt == 0:
                    self.proxy_note = (
                        "配置的代理 %s 请求失败（%s），已改直连重试"
                        % (self.proxy, str(e)[:40]))
                    self.proxy = ""
                    self._opener = self._build_opener()
                    continue
            if attempt < self.retries:
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(last or ("failed: " + url))

    def get_text(self, url, headers=None, timeout=None):
        """GET 并解码成 str。编码按响应头猜，猜不出用 utf-8 且容错。"""
        raw, final = self.get(url, headers=headers, timeout=timeout)
        # XML / RSS 的编码声明在正文里，先按 utf-8 试，失败再兜
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return raw.decode(enc), final
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", "replace"), final

    def get_json(self, url, headers=None, timeout=None):
        import json
        txt, final = self.get_text(url, headers=headers, timeout=timeout)
        return json.loads(txt), final

    def download(self, url, path, headers=None, max_bytes=0, chunk=256 * 1024):
        """流式下载到文件，返回写入的字节数。

        **为什么不复用 `get()`**：`get()` 是 `r.read()` 一次性读进内存——
        下几十上百 MB 的视频会直接把内存吃光。这里按块写盘，内存占用恒定。

        `max_bytes > 0` 时超限立刻中断，**并删掉半截文件**（留个坏 mp4 比不留更糟）。
        失败抛 `RuntimeError`，和 `get()` 保持一致。
        """
        hdrs = {"User-Agent": self.ua, "Accept": "*/*",
                "Referer": "https://www.bilibili.com/"}
        hdrs.update(headers or {})
        got = 0
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with self._opener.open(req, timeout=max(self.timeout, 60)) as r:
                with open(path, "wb") as f:
                    while True:
                        buf = r.read(chunk)
                        if not buf:
                            break
                        got += len(buf)
                        if max_bytes and got > max_bytes:
                            raise RuntimeError(
                                "超过大小上限 %d MB" % (max_bytes // 1024 // 1024))
                        f.write(buf)
            return got
        except Exception as e:
            try:
                os.remove(path)
            except Exception:
                pass
            raise RuntimeError("%r: %s" % (e, url))


def quote(s):
    return urllib.parse.quote(s, safe="")
