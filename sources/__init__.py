# -*- coding: utf-8 -*-
"""数据源包。

**导入即注册**：每个 parser 模块末尾调 `base.register(cls)`，
这个 `__init__` 负责把它们全导进来——否则注册表是空的，
配置里写了 `type: "rss"` 也找不到类（表现为「源被静默跳过」）。
"""
from .base import (Item, Source, SourceError, get_class, known_types,
                   make_source, register, sniff_type)

from . import rss      # noqa: F401  —— 导入即注册
from . import html     # noqa: F401
from . import api      # noqa: F401
from . import bili     # noqa: F401

__all__ = ["Item", "Source", "SourceError", "make_source", "known_types",
           "sniff_type", "get_class", "register", "rss", "html", "api", "bili"]
