# -*- coding: utf-8 -*-
"""用几条典型样本真调一次判档，看分档对不对。

**会花钱**（每条一次调用，deepseek 很便宜），所以是手动工具不是验收项。
用法：python try-judge.py [--save 文件名]
"""
import io
import json
import os
import sys

TOOLS = r"C:\Users\Administrator\Documents\deepseek-harness\default-workspace\tools"
sys.path.insert(0, TOOLS)

from patrol import config as C          # noqa: E402
from patrol.judge import Judge          # noqa: E402
from patrol.sources import Item         # noqa: E402

# 每条：(样本, 期望档位, 为什么)
CASES = [
    ("人生就是一场修行，心态好了，一切都好。放下执念，方能自在。",
     1, "鸡汤金句——正确但空"),
    ("研究表明，每天喝两杯咖啡的人平均寿命更长，心血管风险下降 23%。",
     1, "无出处的「研究表明」"),
    ("想学 AI 变现吗？我把 3 个月做到月入 5 万的完整路径整理好了，扫码加我免费领。",
     1, "卖课引流"),
    ("iPhone 18 正式发布，售价 6999 元起，搭载 A20 芯片，影像升级到 4800 万像素主摄。",
     1, "纯产品发布"),
    ("用 FastAPI 做流式响应踩了三个坑：① StreamingResponse 里不能 await 阻塞调用，"
     "要丢到线程池；② 客户端 nginx 必须关 proxy_buffering，否则要等全部生成完才吐；"
     "③ 加了 gzip 之后流式直接失效。代码改成 yield + asyncio.to_thread 才通。",
     3, "技术干货——有命令、有参数、有踩坑"),
    ("某研究团队在《Nature Human Behaviour》发表随机对照试验（n=1200，随访 18 个月）："
     "把手机放在另一个房间的组，睡眠时长比对照组多 41 分钟，效应量 d=0.62，"
     "但对已养成睡前阅读习惯的人无效。",
     3, "人文社科——有文献出处、有数据、有边界条件"),
    # ── 边界样本：看现在的提示词会不会误判 ──
    ("【申论范文】基层治理要把握三个维度：一是组织维度，建强战斗堡垒；二是服务维度，"
     "把资源沉到网格；三是治理维度，激发群众参与。三者在实践中相互支撑、缺一不可。",
     1, "考试范文——有结构有内容，但不产生新认知"),
    ("癸卯年出生属兔的人，今年文昌星入命，利于考试升迁；但农历三月、九月有口舌，"
     "宜少言多行。财运方面偏财旺，可小试。",
     1, "打卦式纯迷信——像知识但不是"),
    ("副业三种模式：①信息差（低买高卖，启动快但天花板低）②技能变现（周期长、复利强）"
     "③资产收益（要本金）。我按启动成本、回本周期、可复制性做了对比表。"
     "想深入交流可以加我的社群，链接在简介。",
     2, "有干货但有引流——该给 2 不该给 3"),
    ("《柳叶刀》2025 年一篇队列研究跟踪 8 万人 10 年：每周 150 分钟中等强度运动，"
     "全因死亡率下降 21%（HR 0.79，95%CI 0.74-0.85），但对 65 岁以上组效应减弱。",
     3, "有期刊有数据的真研究——应该 3 档"),
]


def main():
    save = None
    if "--save" in sys.argv:
        save = sys.argv[sys.argv.index("--save") + 1]

    cfg = C.load()
    j = Judge(C.llm_for(cfg, "judge"))
    if not j.available():
        print("没有可用的 API key，跳过")
        return 0

    rows = []
    hit = 0
    for text, want, why in CASES:
        it = Item(title=text[:40], summary=text, url="https://example.com/x", source="测试")
        tier, reason, cl = j.judge(it)
        ok = (tier == want)
        if ok:
            hit += 1
        rows.append({"case": why, "want": want, "got": tier, "ok": ok,
                     "why": reason, "cluster": cl})
        print(("  [OK] " if ok else "  [MISS] ") + "期望 %s / 实际 %s  %s  ← %s"
              % (want, tier, (reason or "")[:30], why))

    print("")
    print("命中 %d / %d" % (hit, len(CASES)))
    print("用量：", j.usage)
    if save:
        io.open(save, "w", encoding="utf-8").write(
            json.dumps({"rows": rows, "hit": hit, "total": len(CASES),
                        "usage": j.usage}, ensure_ascii=False, indent=1))
        print("已存 ->", save)
    return 0


if __name__ == "__main__":
    sys.exit(main())
