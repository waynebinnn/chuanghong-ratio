"""
把 data/*.csv 重建为 index.html 里那段内嵌数据（EMBED）
=========================================================
页面本身不依赖任何接口：EMBED 就是全量数据，打开即可用。
本地跑 server.py 时优先走 /api，静态托管时自动回落到 EMBED。

用法：
    python build_embed.py            # 重建（无变化时不写文件）
    python build_embed.py --check    # 只检查是否有变化，不写文件
"""

import csv
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(BASE_DIR, "index.html")
DATA_DIR = os.path.join(BASE_DIR, "data")


# 与页面展示精度一致：比值 4 位、点位 2 位。不做这层收口，
# 内嵌体积会多出十几 KB（浮点原值 0.364091 vs 展示值 0.3641）
ROUND = {"ratio": 4, "cyb": 2, "hl": 2, "kc": 2}


def read_csv(name, cols):
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        raise SystemExit(f"缺少数据文件：{path}")
    rows = [r for r in csv.reader(open(path, encoding="utf-8-sig", newline="")) if r and r[0] != "date"]
    out = {c: [] for c in cols}
    for r in rows:
        if len(r) <= max(cols.values()):
            continue
        out["dates"].append(r[0])
        for k, idx in cols.items():
            if k != "dates":
                out[k].append(round(float(r[idx]), ROUND[k]))
    return out


def payload():
    cyb = read_csv("ratio_cyb_hl.csv", {"dates": 0, "cyb": 1, "hl": 2, "ratio": 3})
    kc = read_csv("ratio_kc_hl.csv", {"dates": 0, "kc": 1, "hl": 2, "ratio": 3})
    return {
        "dates": cyb["dates"],
        "ratio": cyb["ratio"],
        "cyb": cyb["cyb"],
        "hl": cyb["hl"],
        "k2": {"dates": kc["dates"], "ratio": kc["ratio"], "kc": kc["kc"], "hl": kc["hl"]},
    }


def main():
    check = "--check" in sys.argv
    html = open(PAGE, encoding="utf-8").read()
    i = html.index("const EMBED=")
    j = html.index("\n", i)
    old = html[i:j]

    new = "const EMBED=" + json.dumps(payload(), ensure_ascii=False, separators=(",", ":")) + ";"
    if old == new:
        print("EMBED 已是最新，无需改动")
        return 0

    d = payload()
    print(f"数据范围 {d['dates'][0]} ~ {d['dates'][-1]}  "
          f"主序列 {len(d['dates'])} 条  科创 {len(d['k2']['dates'])} 条")
    print(f"EMBED 片段 {len(old)} -> {len(new)} 字节")
    if check:
        print("[check] 有变化，未写入")
        return 1

    html = html[:i] + new + html[j:]
    tmp = PAGE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(html)
    os.replace(tmp, PAGE)
    print("已写入 index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
