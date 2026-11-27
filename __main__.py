# -*- coding: utf-8 -*-
"""命令行入口。

    python -m patrol run            抓一轮 + 判一轮
    python -m patrol run --once     同上（给计划任务用的标准写法）
    python -m patrol fetch          只抓，不判（省 token，先看抓到什么）
    python -m patrol judge          只判（消费队列）
    python -m patrol stats          看最近几天的统计
    python -m patrol init           生成一份示例配置
    python -m patrol sources        列出已配置的源 + 支持的源类型

**为什么要拆成 fetch / judge 两个子命令**：抓取是零成本的，判断是花钱的。
先单独跑 fetch 看抓得对不对，再开 judge——不然调一个新源会一直烧钱。
"""
import argparse
import json
import os
import sys

from . import __version__, config as C
from .pipeline import fetch_all, judge_pending, run_once
from .sources import known_types
from .store import Store


def _db_path(cfg):
    outp = cfg.get("output") or {}
    return outp.get("db") or os.path.join(
        os.path.dirname(outp.get("ledger") or "tmp/x"), "patrol.db")


def _log(msg):
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()


def cmd_run(a):
    cfg = C.load(a.config)
    stat = run_once(cfg, log=_log, fetch=True, judge=not a.no_judge)
    print(json.dumps(stat, ensure_ascii=False, indent=2))
    return 0


def cmd_fetch(a):
    cfg = C.load(a.config)
    store = Store(_db_path(cfg))
    try:
        added, results = fetch_all(cfg, store, log=_log)
        print(json.dumps({"added": added, "sources": results,
                          "queue": store.queue_size()},
                         ensure_ascii=False, indent=2))
    finally:
        store.close()
    return 0


def cmd_judge(a):
    cfg = C.load(a.config)
    store = Store(_db_path(cfg))
    try:
        stat = judge_pending(cfg, store, log=_log, limit=a.limit)
        stat["queue"] = store.queue_size()
        print(json.dumps(stat, ensure_ascii=False, indent=2))
        # **没 key 时告诉用户怎么配**（2026-11-27，为开源）：
        # `judge_pending` 已经说了「跳过（队列保留）」和 `reason: "no key"`，
        # 但新用户不知道 key 该填哪、或者能不能用本地模型。
        # 这条只在 CLI 打（`auto` 循环不走这里，不会刷日志）。
        if stat.get("reason") == "no key":
            # **走 stderr**：stdout 必须保持「纯 JSON 可解析」——
            # 往 stdout 里混说明文字，`json.load(sys.stdout)` 会直接崩。
            # 顺带也让顺序对了（和上面 `[judge] ...` 同一路输出）。
            _log("")
            _log("怎么办（三选一）：")
            _log("  ① 配置里填 judge.api_key")
            _log("  ② 设环境变量 DEEPSEEK_API_KEY（或 OPENAI_API_KEY / ZHIPU_API_KEY）")
            _log("  ③ 用本地模型：judge.api 设 ollama（不需要 key，")
            _log("     或 judge.base_url 填你的 OpenAI 兼容端点）")
    finally:
        store.close()
    return 0


def cmd_stats(a):
    cfg = C.load(a.config)
    store = Store(_db_path(cfg))
    try:
        rows = store.stats(days=a.days)
        print(json.dumps({
            "queue": store.queue_size(),
            "days": a.days,
            "by_source_tier": rows,
            "total": sum(r["n"] for r in rows),
        }, ensure_ascii=False, indent=2))
    finally:
        store.close()
    return 0


def cmd_init(a):
    ok = C.ensure_user_file()
    print(("已生成：" if ok else "已存在，没动：") + C.USER_FILE)
    if ok:
        # **必须说清「不配就不写」**（2026-11-26）：
        # `notes_root` 为空时 `_write_note` 直接返回空串、一个字都不写
        # （有意为之：宁可报错，也不要把笔记丢进临时目录假装成功）。
        # 但用户 init 完直接 `patrol run`，看到「判了 30 条 / 写了 0 篇」会以为坏了。
        print()
        print("⚠️ 还有一项必须配，否则**一条笔记都不会写**：")
        print("     output.notes_root = 你的笔记目录")
        print("   （没配时不会退到临时目录假装写成功——宁可什么都不写）")
        print()
        print("其它常用的：")
        print("   · sources      加数据源（`patrol sources` 看支持的类型）")
        print("   · judge        填 api key（或设环境变量）")
        print("   · `patrol run` 跑一轮试试")
    return 0


def cmd_sources(a):
    cfg = C.load(a.config)
    print("支持的源类型：" + ", ".join(known_types()))
    srcs = cfg.get("sources") or []
    print("已配置 %d 个源：" % len(srcs))
    for s in srcs:
        print("  %-18s type=%-5s quota=%-2s %s" % (
            s.get("name", "?"), s.get("type", "?"), s.get("quota", "?"),
            "启用" if s.get("enabled", True) else "**停用**"))
    return 0


def cmd_serve(a):
    """起 HTTP API。**给 Web 界面和其他外壳用**，本进程阻塞。

    `--config` 要在这里落实：serve 内部的 `C.load()` 散在几十个 HTTP 处理里，
    没法一层层传参，所以用 `C.set_user_file()` 定一次，整个进程都认它。
    （2026-11-22 修：原来这个参数**没有任何代码读**，表现是「用 --config 启动，
    读的还是 exe 旁边那份配置」——而那份在每次重新打包时都是空的。）
    """
    from .server import serve
    if getattr(a, "config", None):
        C.set_user_file(a.config)
    return serve(port=a.port)


def cmd_autostart(a):
    """开机自启：登录时把 serve 拉起来，崩了自动重拉。

    **只在人显式执行时才动系统**——装启动项是改机器环境，不能在 auto/serve 里偷偷做。
    """
    from . import autostart as A
    act = (a.action or "status").lower()
    if act == "print":
        print(A.build_script(port=a.port, delay_seconds=a.delay, config=a.config))
        return 0
    if act == "install":
        ok, out = A.install(port=a.port, delay_seconds=a.delay, dry_run=a.dry_run,
                            config=a.config)
        print(out)
        if a.dry_run:
            print("\n（dry-run：以上只是将要执行的脚本，系统没被改动）")
        return 0 if ok else 1
    if act == "uninstall":
        ok, out = A.uninstall()
        print(out)
        return 0 if ok else 1
    exists, desc = A.status()
    print(("在：" if exists else "没在：") + desc)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="patrol", description="内容巡检内核 v" + __version__)
    # --version：exe / CLI / 验收脚本都要能问「这是哪一版」。
    # 版本号只有一处真源（本包 __init__.py），这里不写死字符串。
    ap.add_argument("--version", action="version", version="patrol " + __version__)
    ap.add_argument("--config", default=None, help="配置文件路径（默认 tools/patrol.config.json）")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("run", help="抓一轮 + 判一轮")
    p.add_argument("--once", action="store_true", help="只跑一次（给计划任务用）")
    p.add_argument("--no-judge", action="store_true", help="只抓不判")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("fetch", help="只抓，不判")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("judge", help="只判（消费队列）")
    p.add_argument("--limit", type=int, default=None)
    p.set_defaults(func=cmd_judge)

    p = sub.add_parser("stats", help="最近统计")
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("init", help="生成示例配置")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("sources", help="列出源与类型")
    p.set_defaults(func=cmd_sources)

    p = sub.add_parser("serve", help="起 HTTP API（给 Web 界面和其他外壳用）")
    p.add_argument("--port", type=int, default=7712)
    p.set_defaults(func=cmd_serve)

    # 开机自启：**「不用会话提醒」的前提**——前面都做完了，也得有人把软件拉起来
    p = sub.add_parser("autostart", help="开机自启（登录时拉起 serve，崩了自动重拉）")
    p.add_argument("action", nargs="?", default="status",
                   choices=["install", "uninstall", "status", "print"],
                   help="install=装 / uninstall=卸 / status=查 / print=只打印脚本")
    p.add_argument("--port", type=int, default=7712)
    p.add_argument("--delay", type=int, default=60, help="登录后延迟几秒再起（等网络就绪）")
    p.add_argument("--dry-run", action="store_true", help="只打印要执行的脚本，不动系统")
    p.add_argument("--config", default=None,
                   help="配置文件路径。**exe 一定要传**——不传就在 exe 自己目录找，"
                        "而那个目录每次重新打包都会被清掉，配的源和 key 会跟着没")
    p.set_defaults(func=cmd_autostart)

    a = ap.parse_args(argv)
    if not getattr(a, "func", None):
        ap.print_help()
        return 2
    # **配置类错误给人话，别甩 traceback**（2026-11-26）：
    # `--config` 指向不存在的文件时，`C.load()` 抛 FileNotFoundError。
    # 原来一路冒到顶层，用户看到的是一屏 traceback，而且**退出码是 0**
    # ——脚本调用方会以为成功了。
    try:
        return a.func(a) or 0
    except FileNotFoundError as e:
        print("[错误] %s" % e)
        return 2
    except OSError as e:
        print("[错误] 读写失败：%s" % e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
