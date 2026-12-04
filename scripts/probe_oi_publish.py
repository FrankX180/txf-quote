# -*- coding: utf-8 -*-
"""期交所三大法人期貨「未平倉」上架時間探針（單發式，排程每分鐘呼叫）。

目的：連記 N 個交易日，找出未平倉最早可被讀到的分鐘；三天後把「最慢那天」
寫成 data/oi_publish_probe.json，when.py 會自動用它當抓取窗起點。

用法：
  python scripts/probe_oi_publish.py                 # 單發（排程用）
  python scripts/probe_oi_publish.py --start 1445 --end 1745 --days 3
  python scripts/probe_oi_publish.py --status        # 只看目前狀態

狀態／紀錄：
  data/oi-probe/state.json        樣本清單
  data/oi-probe/YYYYMMDD.jsonl    當日每次探測原始紀錄
  data/oi_publish_probe.json      完成後的量測結果（when.py 讀這份）
"""

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_uncovered as F  # noqa: E402

PROBE_DIR = ROOT / "data" / "oi-probe"
STATE = PROBE_DIR / "state.json"
SUMMARY = ROOT / "data" / "oi_publish_probe.json"
TASK_NAME = "TXF-OI-Probe"


def tw_now():
    return datetime.now(F.TZ)


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"samples": [], "started": tw_now().strftime("%Y-%m-%d %H:%M:%S")}


def save_state(st):
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def is_trading_day(dt):
    if dt.weekday() >= 5:
        return False
    try:
        from holiday_guard import load_holidays

        return dt.strftime("%Y%m%d") not in load_holidays()
    except Exception:
        return True


def fetch_today(d8):
    """回 (ok, slot)：三大法人未平倉三值皆非 None 才算已揭露。"""
    d = d8[:4] + "/" + d8[4:6] + "/" + d8[6:]
    text = F.taifex_post_text(
        F.TAIFEX_INST_DOWN,
        {"queryStartDate": d, "queryEndDate": d},
        F.TAIFEX_INST_VIEW,
        timeout=30,
    )
    m = F.parse_taifex_inst_csv(text)
    slot = m.get(d8) or {}
    vals = [slot.get("foreign"), slot.get("trust"), slot.get("dealer")]
    # 全部非 None 且不是三値全 0，才算真的揭露（0/空白＝未揭露）
    ok = all(v is not None for v in vals) and any(float(v) != 0.0 for v in vals)
    return ok, slot


def count_attempts(d8):
    p = PROBE_DIR / (d8 + ".jsonl")
    if not p.exists():
        return 0
    try:
        return sum(1 for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip())
    except Exception:
        return 0


def append_sample(d8, hm, ok, slot):
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": tw_now().strftime("%Y-%m-%d %H:%M:%S"),
        "hm": hm,
        "found": ok,
        "foreign": slot.get("foreign"),
        "trust": slot.get("trust"),
        "dealer": slot.get("dealer"),
    }
    with (PROBE_DIR / (d8 + ".jsonl")).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def disable_task():
    try:
        subprocess.run(
            ["schtasks", "/Change", "/TN", TASK_NAME, "/DISABLE"],
            capture_output=True,
            timeout=20,
        )
    except Exception as e:
        print("WARN disable task", e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=1440, help="HHMM 起打")
    ap.add_argument("--end", type=int, default=1745, help="HHMM 停打")
    ap.add_argument("--days", type=int, default=3, help="要收幾個有效樣本")
    ap.add_argument("--max-attempts", type=int, default=200, help="單日最多探測次數")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()

    st = load_state()

    if a.status:
        print(json.dumps(st, ensure_ascii=False, indent=1))
        if SUMMARY.exists():
            print("SUMMARY", SUMMARY.read_text(encoding="utf-8"))
        return

    now = tw_now()
    hm = now.hour * 100 + now.minute
    d8 = now.strftime("%Y%m%d")

    if not is_trading_day(now):
        print("SKIP non-trading-day", d8)
        return
    if hm < a.start or hm > a.end:
        print("SKIP out-of-window", hm)
        return
    if len(st.get("samples") or []) >= a.days:
        print("PROBE-COMPLETE already", len(st["samples"]), "samples")
        return
    if d8 in [s.get("date") for s in st.get("samples") or []]:
        print("DONE-TODAY", d8)
        return
    prior = count_attempts(d8)
    if prior >= a.max_attempts:
        print("CAP-REACHED", d8, prior)
        return

    try:
        ok, slot = fetch_today(d8)
    except Exception as e:
        print("FETCH-FAIL", type(e).__name__, e)
        return

    append_sample(d8, hm, ok, slot)

    if not ok:
        print("WAIT", d8, "hm", hm, "attempt", prior + 1)
        return

    # 今天第一發就看到 = 這天起打太晚，只能當基準，不計樣本
    if prior == 0:
        print("ALREADY-PUBLISHED", d8, "hm", hm, "(not counted)")
        return

    st.setdefault("samples", []).append(
        {"date": d8, "first_seen_hm": hm, "attempts": prior + 1}
    )
    save_state(st)
    print("FOUND", d8, "hm", hm, "samples", len(st["samples"]), "/", a.days)

    if len(st["samples"]) >= a.days:
        hms = [int(s["first_seen_hm"]) for s in st["samples"]]
        slowest = max(hms)
        summary = {
            "generated_at": tw_now().strftime("%Y-%m-%d %H:%M:%S"),
            "samples": st["samples"],
            "slowest_hm": slowest,
            "fastest_hm": min(hms),
            "window_start_hm": slowest,
            "note": "window_start_hm 由最慢樣本決定；when.py 的 want_uncovered 會自動採用",
        }
        SUMMARY.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
        print("SUMMARY-WRITTEN", SUMMARY, "slowest", slowest)
        disable_task()


if __name__ == "__main__":
    main()
