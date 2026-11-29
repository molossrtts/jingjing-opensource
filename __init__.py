# -*- coding: utf-8 -*-
"""patrol —— 内容巡检内核。

**它是什么**：一条独立运行的流水线——抓源 → 初筛 → 判档 → 写笔记。
**它不是什么**：不依赖 DSH、不需要会话、不碰任何 GUI。

三种跑法，同一份内核：

    python -m patrol run            # 独立程序（计划任务直接跑）
    python -m patrol run --once     # 只跑一轮
    python -m patrol.mcp            # MCP server，给 DSH 当工具用

**零 DSH 依赖**是刻意的：DSH 换会话、换代、重启都不影响它。
外壳（MCP / 计划任务 / 手动）只是调用方式不同。
"""

__version__ = "0.1.104"
