"""
指数日线数据本地存储与增量更新
================================
数据源：新浪行情接口（创业板指/科创50）+ 腾讯行情接口分段拼接（中证红利）
标的：创业板指(399006.SZ)、中证红利(000922.SH)、科创50(000688.SH)
字段：日期,开盘,收盘,最高,最低,成交量

数据已回补至各指数起点（创业板指 2010-06-02、中证红利 2008-07-31、科创50 2019-12-31），
写入时按日期去重、不截断历史。日常增量只请求新数据并合并。

数据源说明：
- 创业板指、科创50：新浪 datalen 按窗口取数（上限 2500），全历史靠 --backfill 回补
- 中证红利：新浪 sh000922 数据停在 2019 年，改用腾讯按 2 年一段分 5 段拼接
- 腾讯单次最多 2000 条，且不支持 datalen>2000，故红利用日期区间分段

用法：
    python update_index_data.py              # 增量更新（只补最新数据）
    python update_index_data.py --full       # 强制重下最近一个窗口（约 2500 个交易日）
    python update_index_data.py --backfill   # 历史回补：腾讯分段拉取自指数起点以来的全历史
"""

import csv
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

INDEXES = {
    "cyb": {"code": "399006", "symbol": "sz399006", "name": "创业板指", "src": "sina"},
    "hl":  {"code": "000922", "symbol": "sh000922", "name": "中证红利", "src": "tencent_seg"},
    "kc":  {"code": "000688", "symbol": "sh000688", "name": "科创50",  "src": "sina"},
}

FIELDS = ["date", "open", "close", "high", "low", "volume"]
DAYS = 2500  # 约十年交易日

SINA = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        "CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen={n}")
TENCENT_SEG = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
               "{sym},day,{beg},{end},{cnt},qfq")

# 各标的历史起点年份（留余量；腾讯实测最早：创业板指 2010-06-02、
# 中证红利 2008-07-31、科创50 2019-12-31）
HISTORY_START = {"cyb": 2010, "hl": 2008, "kc": 2019}
SEG_SPAN = 4      # 每段年数
SEG_COUNT = 2000  # 腾讯单次条数上限（实测约 2000 条/次）


def year_segments(start_year, span=SEG_SPAN):
    """把 start_year 至今切成 span 年一段的日期区间"""
    now = datetime.now().year
    segs, y = [], start_year
    while y <= now:
        e = min(y + span - 1, now)
        segs.append((f"{y}-01-01", f"{e}-12-31"))
        y = e + 1
    return segs


def _get_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def friendly(e):
    """把网络/IO 异常翻译成一句可读的中文原因，供终端与页面直接显示"""
    s = str(e)
    if isinstance(e, PermissionError):
        return s  # save_csv 已给出"文件被占用"的中文提示
    if isinstance(e, urllib.error.HTTPError):
        return f"数据源返回 HTTP {e.code}，可能被限流，请稍后重试"
    if isinstance(e, urllib.error.URLError):
        reason = e.reason
        if isinstance(reason, socket.timeout) or "timed out" in str(reason):
            return "连接数据源超时，请检查网络后重试"
        return f"无法连接数据源（{reason}），请检查网络或代理设置"
    if isinstance(e, socket.timeout) or "timed out" in s:
        return "连接数据源超时，请检查网络后重试"
    if isinstance(e, json.JSONDecodeError):
        return "数据源返回内容无法解析，可能被限流或接口已变更"
    if isinstance(e, KeyError):
        return f"数据源返回结构异常（缺少字段 {e}）"
    return s or type(e).__name__


def fetch_sina(meta, n):
    url = SINA.format(sym=meta["symbol"], n=n)
    arr = _get_json(url)
    if not isinstance(arr, list) or not arr:
        raise RuntimeError("数据源没有返回任何数据，可能被限流，请稍后重试")
    return [[x["day"], x["open"], x["close"], x["high"], x["low"], x["volume"]]
            for x in arr]


def fetch_tencent_segments(meta, segments, cnt=SEG_COUNT):
    """腾讯按日期区间分段取数，去重合并"""
    merged = {}
    errs = []
    for beg, end in segments:
        url = TENCENT_SEG.format(sym=meta["symbol"], beg=beg, end=end, cnt=cnt)
        try:
            obj = _get_json(url, timeout=40)
            node = obj["data"][meta["symbol"]]
            rows = node.get("qfqday") or node.get("day") or []
            for x in rows:
                merged[x[0]] = [x[0], x[1], x[2], x[3], x[4], x[5]]
        except Exception as e:
            errs.append((f"{beg}~{end}", e))
            print(f"    段 {beg}~{end} 失败({type(e).__name__})，跳过")
    if not merged:
        # 所有分段都没拿到数据：必须报错，否则会被当成"新增 0 条"的成功
        reason = friendly(errs[-1][1]) if errs else "数据源没有返回任何数据"
        raise RuntimeError(reason)
    if errs:
        print(f"    提示：{len(errs)} 个分段未取到数据（{friendly(errs[-1][1])}），已跳过")
    return list(merged.values())


def fetch(meta, n, full=False, backfill=False, key=None):
    """按标的的数据源配置取数，返回 (rows, 来源名)"""
    if backfill:
        # 历史回补：忽略新浪 datalen 限制，腾讯分段拉全历史
        return fetch_tencent_segments(meta, year_segments(HISTORY_START[key])), "腾讯分段回补"
    source = meta["src"]
    if source == "sina":
        return fetch_sina(meta, n), "新浪"
    if source == "tencent_seg":
        segs = year_segments(HISTORY_START["hl"])
        if not full:
            # 增量时只取最近两段，已足够覆盖新数据
            segs = segs[-2:]
        return fetch_tencent_segments(meta, segs), "腾讯分段"
    raise ValueError(f"未知数据源: {source}")


def load_csv(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.reader(f) if r]


def save_csv(path, rows, header=FIELDS):
    dedup = {}
    for r in rows:
        if r[0] != "date":
            dedup[r[0]] = r  # 同日期只保留一条，避免多数据源产生重复
    rows = [dedup[k] for k in sorted(dedup)]
    # 不再截断：保留自指数起点以来的全部历史
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    # 目标文件可能被 Excel/WPS 占用（Windows 下 replace 会报 WinError 5/32），重试几次再给出可读提示
    name = os.path.basename(path)
    last = None
    for _ in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as e:
            last = e
            time.sleep(0.4)
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise PermissionError(
        f"{name} 被其他程序占用，无法写入（多半是 Excel/WPS 正打开该文件）。请关闭后重新更新。")


def update_index(key, meta, full=False, backfill=False):
    path = os.path.join(DATA_DIR, f"{key}_{meta['code']}.csv")
    old = [] if full else load_csv(path)
    known = {r[0] for r in old}

    # 增量时按"本地最后日期距今多久"决定拉多少条，避免每次都传 2500 条
    n = DAYS
    if not full and not backfill and old:
        try:
            last = datetime.strptime(old[-1][0], "%Y-%m-%d")
            gap = (datetime.now() - last).days
            n = max(120, min(DAYS, int(gap * 1.2) + 60))
        except Exception:
            n = DAYS
    new_rows, src = fetch(meta, n, full, backfill, key)
    added = [r for r in new_rows if r[0] not in known]
    merged = old + added
    save_csv(path, merged)
    final = load_csv(path)
    first = final[0][0] if final and final[0][0] != "date" else (final[1][0] if len(final) > 1 else "-")
    return len(old), len(added), len(final), first, src


def build_ratio(key, code):
    """按日期交集生成 指数/中证红利 比值序列（点位与比值严格同日对齐）"""
    idx = load_csv(os.path.join(DATA_DIR, f"{key}_{code}.csv"))
    hl = load_csv(os.path.join(DATA_DIR, "hl_000922.csv"))
    hmap = {r[0]: r[2] for r in hl if r[0] != "date"}
    path = os.path.join(DATA_DIR, f"ratio_{key}_hl.csv")
    rows = []
    for r in idx:
        d, c = r[0], r[2]
        if d != "date" and d in hmap and float(hmap[d]) > 0:
            ratio = round(float(c) / float(hmap[d]), 6)
            rows.append([d, c, hmap[d], f"{ratio:.6f}"])
    save_csv(path, rows, header=["date", f"{key}_close", "hl_close", "ratio"])
    return len(rows), path


def main():
    full = "--full" in sys.argv
    backfill = "--backfill" in sys.argv
    mode = "历史回补" if backfill else ("全量" if full else "增量")
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {mode}更新开始")
    fails = []
    for key, meta in INDEXES.items():
        try:
            old, added, total, first, src = update_index(key, meta, full, backfill)
            print(f"{meta['name']:8s} 原有{old:4d} + 新增{added:3d} = {total:4d} 条  "
                  f"起于 {first} [{src}]")
        except Exception as e:
            # 单个标的失败（如文件被 Excel 占用、网络不通）不影响其余标的与比值重算
            msg = friendly(e)
            fails.append(f"{meta['name']}：{msg}")
            print(f"[未更新] {meta['name']}：{msg}")
    try:
        n, p = build_ratio("cyb", "399006")
        print(f"创红比值: {n} 条 -> data/ratio_cyb_hl.csv")
    except Exception as e:
        msg = friendly(e)
        fails.append(f"创红比值：{msg}")
        print(f"[未更新] 创红比值：{msg}")
    try:
        n, p = build_ratio("kc", "000688")
        print(f"科红比值: {n} 条 -> data/ratio_kc_hl.csv")
    except Exception as e:
        msg = friendly(e)
        fails.append(f"科红比值：{msg}")
        print(f"[未更新] 科红比值：{msg}")
    if fails:
        print(f"[完成] 有 {len(fails)} 项未更新：{'；'.join(fails)}")
        if len(fails) >= len(INDEXES) + 2:
            # 日线和两条比值全军覆没：以非零退出码结束，页面按"更新失败"处理
            print("[完成] 全部标的更新失败，请检查网络或关闭占用 CSV 的程序后重试")
            sys.exit(2)
    else:
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 完成")


if __name__ == "__main__":
    main()
