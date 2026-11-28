"""三个验收工具共用的路径解析（2026-11-27 加，为开源解耦）。

**为什么要有这个文件**：`regression.py` / `route-list.py` / `verify-full-round.py`
原来各自硬编码 `C:\\Users\\Administrator\\Documents\\deepseek-harness\\default-workspace\\...`，
换台机器就跑不起来 —— 这是开源路上唯一的硬阻塞。

**定位顺序**（越靠前越优先）：
1. 环境变量 `PATROL_TOOLS` —— 显式指定，最可靠（CI、多环境都用它）
2. **从本文件位置反推** —— 本文件在 `<pkg>/tools/` 下，`<pkg>` 的父目录就是 tools 目录
   （2026-11-28 改：原来靠 `import patrol` 反推，但工具搬进子目录后
   脚本目录不再能 import 到包，会静默退到第 3 层拿到旧路径）
3. 已经能 `import patrol` —— 兼容「工具和包同层」的老布局
4. 都失败 → 抛一个**说清怎么办**的错，而不是 `NameError`

**注意**：`api-snapshot.py` 不需要它（那个文件里没有路径硬编码）。
"""
import os
import sys


def tools_dir():
    """返回 `tools` 目录（`patrol` 包的父目录）的绝对路径。"""
    # ① 环境变量（最可靠 —— 换机器、跑 CI 都靠它）
    env = (os.environ.get("PATROL_TOOLS") or "").strip()
    if env and os.path.isdir(env):
        return os.path.abspath(env)

    # ② **从脚本位置反推**（2026-11-28 改）：
    #    本文件在 <pkg>/tools/ 下，所以 <pkg> 的父目录就是「tools 目录」。
    #    这比「import patrol 再反推」可靠 —— 那要求脚本目录恰好能 import 到包，
    #    工具搬进子目录后就不成立了（曾经因此退到第 ③ 层，返回了旧路径）。
    here = os.path.dirname(os.path.abspath(__file__))      # <pkg>/tools
    pkg = os.path.dirname(here)                            # <pkg>
    if os.path.isfile(os.path.join(pkg, "__init__.py")):
        return os.path.dirname(pkg)                        # <pkg> 的父目录

    # ③ 已经能 import patrol（兼容「工具和包同层」的老布局）
    try:
        import patrol
        return os.path.dirname(os.path.dirname(os.path.abspath(patrol.__file__)))
    except Exception:
        pass

    # ④ 明确告诉人怎么办，而不是让它变成后续的 NameError
    raise SystemExit(
        "找不到 patrol 内核。请二选一：\n"
        "  · 设环境变量 PATROL_TOOLS=<你的 tools 目录>（该目录下应有 patrol/ 子目录）\n"
        "  · 或把 tools 目录加进 PYTHONPATH 后再跑"
    )


def workspace_dir():
    """返回 workspace 根（`tools` 的上一级）。"""
    return os.path.dirname(tools_dir())


def config_file():
    """用户配置文件的绝对路径（`<tools>/patrol.config.json`）。"""
    return os.path.join(tools_dir(), "patrol.config.json")


def db_file():
    """账本路径：从配置的 `output.db` / `output.ledger` 推，推不出就用 `<workspace>/tmp/patrol.db`。"""
    try:
        sys.path.insert(0, tools_dir())
        from patrol import config as _C
        cfg = _C.load()
        outp = cfg.get("output") or {}
        if outp.get("db"):
            return outp["db"]
        ledger = outp.get("ledger") or ""
        if ledger:
            return os.path.join(os.path.dirname(ledger), "patrol.db")
    except Exception:
        pass
    return os.path.join(workspace_dir(), "tmp", "patrol.db")


def make_importable():
    """把 `tools` 加进 `sys.path`，让 `import patrol` 能成功。幂等。"""
    t = tools_dir()
    if t not in sys.path:
        sys.path.insert(0, t)
    return t
