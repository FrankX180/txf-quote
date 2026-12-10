"""等 deploy-site 跑完，再驗線上版本（給 detached 背景執行用）。

用法（一律 detached，輸出導 log）：
  python scripts/wait_deploy.py --log 99_TempScripts/_log/wait_deploy.log > <log> 2>&1

行為：
  1. 每 15 秒查一次 gh run list，直到最新的 deploy-site 為 completed
  2. 抓 https://txf.blok.trading/ 檢查頁腳 VER 與關鍵 CSS 標記
  3. 每行都帶時間戳，方便 tail
輸出全 ASCII（cp950 主控台安全）。
"""
import argparse
import datetime
import re
import subprocess
import sys
import time
import urllib.request

SITE = "https://txf.blok.trading/"
WORKFLOW = "deploy-site.yml"


def log(msg):
    print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def gh(*args):
    return subprocess.run(["gh"] + list(args), capture_output=True, text=True, encoding="utf-8", errors="replace")


def latest_run():
    r = gh("run", "list", "--workflow", WORKFLOW, "--limit", "1", "--json",
           "databaseId,status,conclusion,headSha,displayTitle,createdAt")
    if r.returncode != 0:
        log("gh run list failed rc=%s stderr=%s" % (r.returncode, (r.stderr or "").strip()[:200]))
        return None
    import json
    rows = json.loads(r.stdout or "[]")
    return rows[0] if rows else None


def verify(markers):
    out = {}
    try:
        req = urllib.request.Request(SITE, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) txf-wait-deploy/1.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        log("fetch %s failed: %s" % (SITE, e))
        return None
    m = re.search(r'const VER = "([\d.]+)"', html)
    out["ver"] = m.group(1) if m else None
    for k in markers:
        out["has:" + k] = k in html
    return out


def head_sha():
    r = subprocess.run(["git", "rev-parse", "--short=12", "HEAD"], capture_output=True, text=True)
    return (r.stdout or "").strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--marker", action="append", default=[])
    ap.add_argument("--sha", default=None, help="要等的 commit（預設取本機 HEAD）")
    args = ap.parse_args()

    target = args.sha or head_sha()
    if not target:
        log("cannot resolve HEAD sha")
        return 1
    log("target sha=%s" % target)

    t0 = time.time()
    run = latest_run()
    if not run:
        log("no run found")
        return 1
    # 舊 run 還掛在最上面（新 push 的 workflow 還沒排進來）時，不能拿它交差
    while time.time() - t0 < args.timeout:
        run = latest_run()
        if run and str(run.get("headSha", "")).startswith(target[:12]) and run.get("status") == "completed":
            break
        if run:
            log("waiting: latest=%s status=%s sha=%s" % (run["databaseId"], run.get("status"), str(run.get("headSha", ""))[:9]))
        time.sleep(15)
    else:
        log("timeout waiting for run of sha %s" % target)
        return 4
    log("watch run %s (%s) status=%s" % (run["databaseId"], run["displayTitle"][:60], run["status"]))
    log("conclusion=%s sha=%s" % (run.get("conclusion"), str(run.get("headSha", ""))[:9]))
    if run.get("conclusion") != "success":
        return 2

    info = verify(args.marker)
    if info is None:
        return 3
    for k, v in info.items():
        log("%s=%s" % (k, v))
    return 0


if __name__ == "__main__":
    sys.exit(main())
