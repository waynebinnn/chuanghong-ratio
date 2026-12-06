"""
创红比值可视化 - 本地服务
==========================
启动：python server.py
访问：http://127.0.0.1:8765

接口：
  GET  /api/data    -> 当前日线数据 + 比值 + 统计
  POST /api/update  -> 触发增量更新，返回最新数据
"""

import csv
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PORT = 8765
update_lock = threading.Lock()


def read_csv(name):
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return [r for r in csv.reader(f) if r and r[0] != "date"]


def load_data():
    # 点位直接从比值 CSV 取：该文件已按日期交集生成，点位与比值严格同日对齐
    ratio = read_csv("ratio_cyb_hl.csv")
    ratio_kc = read_csv("ratio_kc_hl.csv")

    def series(rows, idx):
        return [[r[0], float(r[idx])] for r in rows if len(r) > idx]

    ratios = [float(r[3]) for r in ratio if len(r) > 3]
    return {
        "dates": [r[0] for r in ratio],
        "ratio": series(ratio, 3),
        "cyb": series(ratio, 1),
        "hl": series(ratio, 2),
        "k2": {
            "dates": [r[0] for r in ratio_kc],
            "ratio": series(ratio_kc, 3),
            "kc": series(ratio_kc, 1),
            "hl": series(ratio_kc, 2),
        },
        "stats": {
            "count": len(ratios),
            "max": max(ratios) if ratios else None,
            "min": min(ratios) if ratios else None,
            "last": ratios[-1] if ratios else None,
            "last_date": ratio[-1][0] if ratio else None,
            "first_date": ratio[0][0] if ratio else None,
        },
    }


def run_update(full=False):
    args = [sys.executable, os.path.join(BASE_DIR, "update_index_data.py")]
    if full:
        args.append("--full")
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=180,
                              cwd=BASE_DIR, encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return {"ok": False, "log": "",
                "error": "更新超时：超过 180 秒仍未完成，可能是网络过慢，请稍后重试",
                "failed": []}
    log = (proc.stdout or "") + (proc.stderr or "")
    res = {"ok": proc.returncode == 0, "log": log, "failed": []}
    # 脚本逐项容错：失败的标的会打印 "[未更新] 名称：原因"，这里抽出来给前端
    for line in log.splitlines():
        s = line.strip()
        if s.startswith("[未更新]"):
            res["failed"].append(s[len("[未更新]"):].strip())
    if res["failed"]:
        res["warn"] = "未更新：" + "；".join(res["failed"])
    if not res["ok"]:
        if res["failed"]:
            # 失败项可能较多，页面只展示前两项，完整日志用悬浮查看
            items = res["failed"]
            head = "；".join(items[:2])
            res["error"] = head + (f" 等 {len(items)} 项" if len(items) > 2 else "")
        elif "PermissionError" in log or "WinError" in log or "占用" in log:
            res["error"] = "数据文件被其他程序占用（多半是 Excel/WPS 打开了 CSV），请关闭后重试"
        elif "timed out" in log or "超时" in log:
            res["error"] = "连接数据源超时，请检查网络后重试"
        elif "URLError" in log or "无法连接数据源" in log:
            res["error"] = "无法连接数据源，请检查网络或代理设置"
        else:
            tail = [l.strip() for l in log.strip().splitlines()
                    if l.strip() and not l.strip().startswith("[")]
            res["error"] = tail[-1] if tail else "更新脚本执行失败，未返回具体原因"
        # 非零退出码时页面按"更新失败"处理，日志留作悬浮查看详情
        if not res["error"]:
            res["error"] = "更新脚本执行失败"
    return res


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/data":
            self._send(200, json.dumps(load_data(), ensure_ascii=False))
        elif path in ("/", "/index.html"):
            page = os.path.join(BASE_DIR, "index.html")
            if os.path.exists(page):
                with open(page, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            else:
                self._send(404, "index.html not found", "text/plain; charset=utf-8")
        elif path == "/chart.umd.js":
            js = os.path.join(BASE_DIR, "chart.umd.js")
            if os.path.exists(js):
                with open(js, "rb") as f:
                    self._send(200, f.read(), "application/javascript; charset=utf-8")
            else:
                self._send(404, "chart.umd.js not found", "text/plain; charset=utf-8")
        elif path == "/api/ping":
            self._send(200, json.dumps({"ok": True}))
        else:
            self._send(404, "Not Found", "text/plain; charset=utf-8")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/update":
            if not update_lock.acquire(blocking=False):
                self._send(409, json.dumps({"ok": False, "error": "更新正在进行中"}, ensure_ascii=False))
                return
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                full = bool(payload.get("full", False))
                result = run_update(full)
                result["data"] = load_data()
                self._send(200, json.dumps(result, ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
            finally:
                update_lock.release()
        else:
            self._send(404, "Not Found", "text/plain; charset=utf-8")

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"本地服务已启动: http://127.0.0.1:{PORT}")
    print(f"数据目录: {DATA_DIR}")
    print("按 Ctrl+C 停止")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        server.shutdown()
