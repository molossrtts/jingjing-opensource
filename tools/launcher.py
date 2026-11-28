# -*- coding: utf-8 -*-
"""patrol（千里目）打包成 exe 的入口。

为什么需要这一层：

1. PyInstaller 的入口脚本不能直接指向包内 `patrol\\__main__.py`——相对导入会崩。
2. frozen 时把 cwd 定到 exe 所在目录：`_db_path()` 在 ledger 为空或相对路径时会落到
   「当前工作目录」，从计划任务 / 快捷方式启动时 cwd 可能是 `C:\\Windows\\System32`。
3. **不带参数双击** → 起 HTTP 服务并自动开浏览器（"别人能用"的形态）；
   **带参数** → 原样透传给 CLI，`Patrol.exe fetch` 这类用法仍然可用。
"""
import os
import sys
import threading
import time
import webbrowser

DEFAULT_PORT = 7712


def _patrol_main(argv=None):
    from patrol.__main__ import main
    return main(argv)


def _wait_ping(port, timeout=25.0):
    """轮询 `/api/ping`，直到通或超时。**不抛异常**。

    为什么不用固定 sleep：杀软扫描、冷机、机械硬盘都能让启动超过 1.5 秒，
    固定等待在快机器上白等、在慢机器上不够——**等一个会自己变好的东西要轮询状态**。
    """
    import urllib.request
    url = "http://127.0.0.1:%d/api/ping" % port
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def serve_and_open(port=DEFAULT_PORT):
    """起服务，同时在后台等 ping 通了再开浏览器。`serve()` 本身阻塞。"""
    from patrol.server import serve

    def _open():
        if not _wait_ping(port):
            return
        try:
            webbrowser.open("http://127.0.0.1:%d/" % port)
        except Exception:
            pass

    threading.Thread(target=_open, daemon=True).start()
    return serve(port=port)


def _already_running(port):
    """已有实例在跑？**用 ping 判断，不看进程名**——按进程名会把同名的别的程序算进来。

    ⚠️ 实测（2026-11-21）：Windows 的 `SO_REUSEADDR` 允许两个进程绑同一个端口，
    `ThreadingHTTPServer` 默认就带它——所以「端口占用 → 崩溃」这个假设是错的，
    真实行为是**静默双开、两个进程共用一个 sqlite**。必须先查再起。
    """
    import urllib.request
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/api/ping" % port, timeout=1) as r:
            return r.status == 200
    except Exception:
        return False


def run():
    if getattr(sys, "frozen", False):
        os.chdir(os.path.dirname(os.path.abspath(sys.executable)))
    try:
        # `--ensure`：**只保证服务在跑**，不弹浏览器（给"每 N 分钟自愈"的计划任务用）。
        # 为什么要单独一个模式（2026-11-22）：
        #   · 无参数双击的语义是"我要看界面"，所以已跑时**要开浏览器**；
        #   · 自愈检查的语义是"确认它还活着"，已跑时必须**什么都不做**，
        #     否则每 5 分钟弹一个浏览器窗口，比服务挂掉还烦。
        # 服务没跑时它就地起服务（会阻塞，正好让任务实例一直占着，
        # 配合 MultipleInstances=IgnoreNew，下一轮检查被自动跳过）。
        if "--ensure" in sys.argv:
            if _already_running(DEFAULT_PORT):
                return 0
            # ⚠️ 必须把 `--config` 透传给 patrol —— 否则自愈起来的是**另一份配置**
            # （默认那份是空的：0 个源、notes_root 空），表现为「服务活了但什么都没配置」。
            rest = [a for a in sys.argv[1:] if a != "--ensure"]
            return _patrol_main(rest + ["serve"])
        if len(sys.argv) > 1:
            return _patrol_main(sys.argv[1:])
        if _already_running(DEFAULT_PORT):
            # 已经有一个实例在跑：只把浏览器叫出来，不再起第二个进程去抢数据库
            try:
                webbrowser.open("http://127.0.0.1:%d/" % DEFAULT_PORT)
            except Exception:
                pass
            return 0
        return serve_and_open()
    except KeyboardInterrupt:
        return 0
    except Exception:
        # 双击场景：控制台一闪就没，用户看不到发生了什么。
        # 打印 traceback 后等 15 秒让人看清——**不是无限 pause**（那会让计划任务/远程操作彻底卡死）。
        import traceback
        traceback.print_exc()
        try:
            time.sleep(15)
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(run())
