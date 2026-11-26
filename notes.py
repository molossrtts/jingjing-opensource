"""notes —— 从 pipeline.py 拆出"""

import io
import json
import os
import re
import time
import urllib.request

from ._util import _dlog, _now, _prog, _slug, _try_write



def _write_note(cfg, item, tier, why, cluster="", log=None, title_zh="", summary_zh=""):
    """按档位写笔记。返回路径或空串。

    **详略按档取**（`output.note_mode`）：
    - 新格式是 dict，`{"1":"skip","2":"detail","3":"detail"}`——每一档自己说写不写、写多细
    - 老格式是字符串（`"detail"`/`"brief"`）——一个值管所有档，门槛仍看 `judge.min_tier`

    ⚠️ **笔记库根目录没配就不写**——不要把内容丢进工作区临时目录假装写了。
    """
    outp = cfg.get("output") or {}
    if not (outp.get("notes_root") or "").strip() or tier is None:
        return ""
    mode = _note_mode(cfg, tier)
    if not mode:
        return ""
    try:
        fn = "%s %s.md" % (time.strftime("%Y%m%d"), _slug(item.title))
        path, _fb = _try_write(cfg, _note_rel_dir(cfg, cluster), fn,
                               "\n".join(_note_lines(item, tier, why, cluster, mode,
                                                     title_zh=title_zh,
                                                     summary_zh=summary_zh)),
                               log=log)
        if path and _fb and log:
            log("[降级] 这篇笔记没进笔记库，落到了 %s" % path)
        return path
    except Exception as e:
        if log:
            log("[notes] 写笔记失败：%r" % e)
        return ""



def _write_evergreen(cfg, item, tier, why, cluster, d, log=None):
    """把一条「可复用的想法」落成永久笔记。返回路径或空串。

    格式照旧流程：frontmatter + 一个想法 + **硬检验** + `[[双链]]`。
    和单篇笔记的区别：**单篇是「这条内容讲了什么」，永久笔记是「我以后能拿它做什么」。**

    ⚠️ 硬检验必须写进去——它是这条笔记存在的理由。没有它，永久笔记就退化成第二份摘要。
    """
    outp = cfg.get("output") or {}
    root = (outp.get("notes_root") or "").strip()
    fb = (outp.get("fallback_root") or "").strip()
    if not (root or fb) or not d or not d.get("ok"):
        return ""
    title = str(d.get("title") or "").strip()
    if not title:
        return ""
    try:
        edir_rel = "_永久笔记"
        base = _slug(title, 40)
        # 已经在（主目录或备用目录）就不重写——重复的想法没有第二份价值
        if any(os.path.exists(os.path.join(b, edir_rel, base + ".md"))
               for b in (root, fb) if b):
            return ""
        lines = [
            "---",
            "type: evergreen",
            "created: " + time.strftime("%Y-%m-%d"),
            "cluster: " + (cluster or ""),
            "tier: %d" % int(tier or 0),
            "source: " + (item.url or ""),
            "---",
            "",
            "# " + title,
            "",
            str(d.get("idea") or "").strip(),
            "",
            "## 硬检验",
            "",
            str(d.get("check") or "").strip(),
            "",
        ]
        links = [str(x).strip() for x in (d.get("links") or []) if str(x).strip()]
        if links:
            lines += ["## 关联", ""]
            lines += ["- [[" + x + "]]" for x in links]
            lines.append("")
        lines += ["---", "", "来源：" + (item.url or "（无链接）"), ""]
        path, fb_used = _try_write(cfg, edir_rel, base + ".md", "\n".join(lines), log=log)
        return path
    except Exception:
        return ""



def _note_rel_dir(cfg, cluster):
    """相对目录。按簇分目录是默认；关掉就平铺在 notes_root 下。

    **来源不进目录层级**（2026-11-21 用户定：按簇不按源）——笔记库的价值在「按话题找」，
    而「哪个源产出多」那种统计归账本，不该用目录表达。
    """
    if (cfg.get("output") or {}).get("note_by_cluster", True):
        return _slug(cluster or "_未归类", 30)
    return ""





def _note_mode(cfg, tier):
    """这一档写不写、写多细。返回 `"brief"` / `"detail"`，空串表示**这一档不写**。

    **纯函数**：只看配置和档位，不碰文件系统——所以能直接喂各种配置单测。
    """
    outp = cfg.get("output") or {}
    raw = outp.get("note_mode")
    if isinstance(raw, dict):
        # 新格式：每档独立。没配 / 配了 skip / 配了看不懂的值 → 这一档不写。
        mode = str(raw.get(str(int(tier))) or "skip").strip().lower()
        return mode if mode in ("brief", "detail") else ""
    # 老格式：一个字符串管所有档，门槛仍然走 judge.min_tier
    min_tier = int(((cfg.get("judge") or {}).get("min_tier")) or 2)
    if tier < min_tier:
        return ""
    mode = str(raw or "detail").strip().lower()
    return mode if mode in ("brief", "detail") else "detail"



def _note_lines(item, tier, why, cluster, mode, title_zh="", summary_zh=""):
    """拼出一条笔记的全部行。**纯函数**——给同样的输入，永远同样的输出。

    `title_zh` 是判档时顺带拿到的中文译名（2026-11-23）。有就用它当标题，
    原文作为下方引用行——**文件名不动**（还是原文 slug），免得已有笔记的命名规则变样。
    """
    lines = [
        "---",
        "source: %s" % item.source,
        "cluster: %s" % (cluster or ""),
        "url: %s" % item.url,
        "tier: %d" % tier,
        "captured: %s" % _now(),
        "---",
        "",
        "# %s" % (title_zh or item.title),
        "",
    ]
    if title_zh:
        # 原文保留成引用行：中文题给快速扫读，英文原题给回查原文
        lines += ["> %s" % item.title, ""]
    lines += [
        "- 来源：%s" % item.source,
    ]
    if item.url:
        lines.append("- 链接：%s" % item.url)
    if why:
        lines.append("- 判档理由：%s" % why)
    lines.append("")
    _sum_txt = summary_zh or item.summary
    if mode == "brief":
        # 粗略：摘要不单开小节，直接跟在元信息后面；不留待补骨架。
        if _sum_txt:
            lines += [_sum_txt, ""]
    else:
        # 详细：摘要独立成节；3 档再多留两块空位。
        if _sum_txt:
            lines += ["## 摘要", "", _sum_txt, ""]
        if summary_zh and item.summary:
            # 有中文摘要时，英文原文折叠保留——回查原文用
            lines += ["<details><summary>英文原文</summary>", "", item.summary, "", "</details>", ""]
        # 档位越高，留白越多——给后面补笔记留位置，也提醒「这条没写完」
        if tier >= 3:
            lines += ["## 要点", "", "- （待补）", "", "## 我的判断", "", "- （待补）", ""]
    return lines
