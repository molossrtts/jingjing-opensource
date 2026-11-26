# -*- coding: utf-8 -*-
"""MCP 外壳（可选）。**用标准库手写，不依赖 `mcp` 包。**

    python -m patrol.mcp          # DSH 那边配成 stdio MCP server

**为什么不装 `mcp` 库**：内核零依赖是刻意的（`README.md` 开头写了理由）。
一个 stdio 的 JSON-RPC 服务，协议就三条消息，手写比维护一个 venv 划算。

**协议**：JSON-RPC 2.0，**每行一个消息**（stdio transport）。
只实现三个方法：`initialize` / `tools/list` / `tools/call`。
其它方法按 JSON-RPC 规范回 `-32601 Method not found`——**不静默丢弃**，
否则客户端会一直等一个永不到来的响应。
"""
import json
import sys

from . import __version__, config as C
from .pipeline import fetch_all, judge_pending, run_once
from .sources import known_types
from .store import Store

PROTOCOL = "2024-11-05"

TOOLS = [
    {
        "name": "patrol_fetch",
        "description": ("抓取数据源放进队列（零成本，不花钱）。"
                        "⚠️ **带 keyword / up_mid 只是「额外加一个临时源」，"
                        "其它已配置的源照样会抓** —— 想只抓指定的那几个，"
                        "用 `sources` 参数列源名，或者传 `only_adhoc: true`。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "up_mid": {"type": "integer", "description": "B站 UP 主 mid，临时抓这个 UP 的全部投稿（不写进配置）"},
                "keyword": {"type": "string", "description": "搜索关键词，临时抓这个关键词的结果（不写进配置）"},
                "name": {"type": "string", "description": "临时源的名字，省略则自动取"},
                "quota": {"type": "integer", "description": "最多抓几条，默认 9999（即不设上限）"},
                "days": {"type": "integer", "description": "只看最近几天，默认 0 = 不限时间"},
                "with_subtitle": {"type": "boolean", "description": "是否取字幕（慢、容易撞 B站 限流），默认 false"},
                "sources": {"type": "array", "items": {"type": "string"},
                            "description": "只抓这些已配置的源（按源名）"},
                "only_adhoc": {"type": "boolean",
                               "description": "true = 只抓 keyword/up_mid 那个临时源，不碰已配置的源（默认 false）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "patrol_judge",
        "description": "消费队列：用内置 API 判档 + 判簇，按档位写笔记（会花钱）",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "最多判几条，默认取配置里的值"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "patrol_run",
        "description": "跑一整轮：抓 + 判 + 写笔记",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "patrol_stats",
        "description": "看最近几天的统计（按源 × 档位）",
        "inputSchema": {
            "type": "object",
            "properties": {"days": {"type": "integer", "description": "默认 7"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "patrol_sources",
        "description": "列出已配置的数据源和支持的源类型",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "patrol_search",
        "description": ("在本地账本里搜已经抓过、判过的内容（零成本、秒回）。"
                        "【查资料先问它】——命中说明这事之前已经攒过，直接用它给的东西；"
                        "没命中再上网搜。搜 title / summary / why 三个字段。"
                        "⚠️ 早期数据没存摘要，只能按标题命中。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "关键词"},
                "limit": {"type": "integer", "description": "最多返回几条，默认 20"},
                "min_tier": {"type": "integer", "description": "只要几档以上（3=深度，2=值得看），默认不限"},
                "days": {"type": "integer", "description": "只看最近多少天，默认不限"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
]


def _db_path(cfg):
    import os
    outp = cfg.get("output") or {}
    return outp.get("db") or os.path.join(
        os.path.dirname(outp.get("ledger") or "tmp/x"), "patrol.db")


def _call(name, args):
    """执行一个工具 → dict。**任何异常都转成文本结果**，不抛给协议层。"""
    cfg = C.load()
    try:
        if name == "patrol_fetch":
            store = Store(_db_path(cfg))
            try:
                # 临时源：带 up_mid / keyword 时只抓指定的，不写进配置（2026-11-25 加）
                adhoc = None
                up = args.get("up_mid")
                kw = args.get("keyword")
                if up or kw:
                    sp = {
                        "name": args.get("name") or (
                            "抓·UP%s" % up if up else "抓·%s" % str(kw)[:12]),
                        "quota": int(args.get("quota") or 9999),
                        "days": int(args.get("days") or 0),
                        "with_subtitle": bool(args.get("with_subtitle", False)),
                    }
                    if up:
                        sp["up"] = int(up)
                    else:
                        sp["keyword"] = str(kw)
                    adhoc = [sp]
                only = args.get("sources") or None
                # **只抓临时源**（2026-11-29 加）：`keyword`/`up_mid` 原来只是「额外加一个」，
                # 于是 `patrol_fetch(keyword="Obsidian")` 会把 19 个常规源全跑一遍 ——
                # 实测加了 48 条、其中只有 8 条是那个关键词的，而且耗时和流量都白花。
                # 传 `only_adhoc: true` 就只在临时源上抓。
                if args.get("only_adhoc") and adhoc:
                    only = [adhoc[0]["name"]]
                added, results = fetch_all(cfg, store, log=lambda m: None,
                                           only=only, adhoc=adhoc)
                return {"added": added, "sources": results,
                        "queue": store.queue_size(), "adhoc": adhoc or [],
                        # 让调用方一眼看出「这次到底跑了几类源」
                        "scanned": {"configured": len([r for r in results
                                                       if not str(r.get("source", "")).startswith(("抓·", "测试·"))]),
                                    "adhoc": len(adhoc or [])}}
            finally:
                store.close()

        if name == "patrol_judge":
            store = Store(_db_path(cfg))
            try:
                st = judge_pending(cfg, store, log=lambda m: None,
                                   limit=args.get("limit"))
                st["queue"] = store.queue_size()
                return st
            finally:
                store.close()

        if name == "patrol_run":
            return run_once(cfg, log=lambda m: None)

        if name == "patrol_stats":
            store = Store(_db_path(cfg))
            try:
                _days = int(args.get("days") or 7)
                _rows = store.stats(days=_days)
                # **加一份汇总**（2026-11-29）：明细有几十条（按源×档位），
                # AI 读它找重点很费劲 —— 「最近几天大概怎么样」应该是三两个数字。
                _by_tier = {1: 0, 2: 0, 3: 0}
                _by_src = {}
                for _r in _rows:
                    _t = int(_r.get("tier") or 0)
                    _n = int(_r.get("n") or 0)
                    if _t in _by_tier:
                        _by_tier[_t] += _n
                    _s = _by_src.setdefault(_r.get("source") or "?",
                                            {"judged": 0, "good": 0})
                    _s["judged"] += _n
                    if _t >= 2:
                        _s["good"] += _n
                return {"queue": store.queue_size(),
                        "days": _days,
                        # 汇总：先看这三个数
                        "totals": {
                            "judged": sum(_by_tier.values()),
                            "by_tier": _by_tier,
                            "sources": len(_by_src),
                        },
                        # 产出率最高的 8 个源（AI 判断「哪个源靠谱」看这个）
                        "top_sources": [
                            {"source": k, "judged": v["judged"],
                             "good": v["good"],
                             "rate": round(v["good"] * 100.0 / v["judged"])
                             if v["judged"] else 0}
                            for k, v in sorted(
                                _by_src.items(),
                                key=lambda kv: -(kv[1]["good"] * 100.0 / kv[1]["judged"]
                                                 if kv[1]["judged"] else 0))[:8]
                        ],
                        # 明细仍然给（要按源×档位查的时候用）
                        "by_source_tier": _rows}
            finally:
                store.close()

        if name == "patrol_sources":
            # 2026-11-29 补：原来只给 name/type/quota/enabled，
            # **把两个决定「这个源到底会不会跑」的字段漏了**：
            #   · `min_interval_minutes` —— V2EX 显示 quota=10，实际一天才跑一次
            #   · `fail_streak` / `auto_disabled_reason` —— 连续失败的源看起来和正常源一样
            # AI 拿这个结果去判断「这个源能不能用」会被误导。
            store = Store(_db_path(cfg))
            try:
                try:
                    _stats = store.source_run_stats(days=14)
                except Exception:
                    _stats = {}
            finally:
                store.close()
            out = []
            for s in (cfg.get("sources") or []):
                _nm = s.get("name") or ""
                _st = _stats.get(_nm) or {}
                out.append({
                    "name": _nm,
                    "type": s.get("type"),
                    "quota": s.get("quota"),
                    "enabled": s.get("enabled", True),
                    # 「多久才跑一次」：没配就是每轮都跑
                    "min_interval_minutes": s.get("min_interval_minutes") or 0,
                    # 健康度：连续失败和成功率（和界面上看到的一致）
                    "fail_streak": int(_st.get("fail_streak") or 0),
                    "ok_rate": _st.get("ok_rate"),
                    "last_fail": (_st.get("last_reason") or "")[:60],
                    "auto_disabled": bool(s.get("auto_disabled_reason")),
                })
            return {"types": known_types(),
                    "note": ("min_interval_minutes > 0 表示这个源多久才跑一次"
                             "（不是每轮都抓）；ok_rate 是近 14 天成功率"),
                    "sources": out}

        if name == "patrol_search":
            # **查资料的第一步**：先问本地攒过什么，零成本秒回；没命中再上网。
            store = Store(_db_path(cfg))
            try:
                return store.search(args.get("query") or "",
                                    limit=int(args.get("limit") or 20),
                                    min_tier=int(args.get("min_tier") or 0),
                                    days=int(args.get("days") or 0))
            finally:
                store.close()

        return {"error": "unknown tool: %s" % name}
    except Exception as e:
        return {"error": "%s: %s" % (type(e).__name__, e)}


def handle(msg):
    """处理一条 JSON-RPC 消息 → 响应 dict（通知类返回 None）。"""
    method = msg.get("method") or ""
    mid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "patrol", "version": __version__},
        }}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = params.get("name") or ""
        args = params.get("arguments") or {}
        out = _call(name, args)
        text = json.dumps(out, ensure_ascii=False, indent=2)
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": text}],
            "isError": bool(out.get("error")),
        }}

    # 通知（没有 id）不需要响应
    if mid is None:
        return None

    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": "Method not found: %s" % method}}


def main():
    """读 stdin 逐行处理，写 stdout。**stdout 只输出 JSON-RPC，别的什么都不许写。**"""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "Parse error"}}) + "\n")
            sys.stdout.flush()
            continue
        resp = handle(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
