# -*- coding: utf-8 -*-
"""期交所三大法人「未平倉」上架時間量測（線上 GitHub Actions 用，取代舊本機探針）。

做法：台北 14:00 起，同一個工作內每 60 秒打一次期交所當日 CSV，
三值皆非 None 且不是全 0 就算已上架 → 記下分鐘、當日收工。
連續記滿 --days（預設 3）個交易日後，取「最慢那天」寫成
data/oi_publish_probe.json（window_start_hm），when.py 的 want_uncovered 自動採用，
之後這支就不再動作（開頭直接結束）。

規則：
  - 14:00 打第一發就已上架 → 當天只當基準，不計樣本（量不到真實上架時間）
  - 17:00 還沒打到 → 當天放棄，不計樣本
  - 休市日直接結束
紀錄：data/oi-probe/state.json（樣本）、data/oi-probe/YYYYMMDD.jsonl（當日每次探測）
"""

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_uncovered as F  # noqa: E402

PROBE_DIR = ROOT / "data" / "oi-probe"
STATE = PROBE_DIR / "state.json"
SUMMARY = ROOT / "data" / "oi_publish_probe.json"


def tw_now():
    return datetime.now(F.TZ)


def hm_of(dt):
    return dt.hour * 100 + dt.minute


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
    """回 (ok, slot)：三大法人未平倉三值皆非 None 且不全 0 才算已揭露。"""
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
    ok = all(v is not None for v in vals) and any(float(v) != 0.0 for v in vals)
    return ok, slot


def append_log(d8, hm, ok, slot, err=""):
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": tw_now().strftime("%Y-%m-%d %H:%M:%S"),
        "hm": hm,
        "found": ok,
        "foreign": slot.get("foreign"),
        "trust": slot.get("trust"),
        "dealer": slot.get("dealer"),
    }
    if err:
        rec["err"] = err
    with (PROBE_DIR / (d8 + ".jsonl")).open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def write_summary(st):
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
    print("SUMMARY-WRITTEN slowest", slowest)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, default=1400, help="HHMM 起打")
    ap.add_argument("--end", type=int, default=1700, help="HHMM 放棄")
    ap.add_argument("--days", type=int, default=3, help="要收幾個有效樣本")
    ap.add_argument("--interval", type=int, default=60, help="每幾秒打一次")
    a = ap.parse_args()

    st = load_state()
    now = tw_now()
    d8 = now.strftime("%Y%m%d")

    if len(st.get("samples") or []) >= a.days:
        print("PROBE-COMPLETE", len(st["samples"]), "samples")
        return
    if not is_trading_day(now):
        print("SKIP non-trading-day", d8)
        return
    if d8 in [s.get("date") for s in st.get("samples") or []]:
        print("DONE-TODAY", d8)
        return

    # 還沒到起打時間：等（排程提早觸發時用）
    while hm_of(tw_now()) < a.start:
        time.sleep(15)

    attempt = 0
    while hm_of(tw_now()) <= a.end:
        attempt += 1
        hm = hm_of(tw_now())
        try:
            ok, slot = fetch_today(d8)
        except Exception as e:
            append_log(d8, hm, False, {}, err=type(e).__name__ + ": " + str(e)[:120])
            print("FETCH-FAIL", hm, type(e).__name__, e)
            time.sleep(a.interval)
            continue
        append_log(d8, hm, ok, slot)
        if not ok:
            print("WAIT", d8, "hm", hm, "attempt", attempt)
            time.sleep(a.interval)
            continue
        if attempt == 1:
            print("ALREADY-PUBLISHED at first poll", d8, "hm", hm, "(not counted)")
            return
        st.setdefault("samples", []).append(
            {"date": d8, "first_seen_hm": hm, "attempts": attempt}
        )
        save_state(st)
        print("FOUND", d8, "hm", hm, "samples", len(st["samples"]), "/", a.days)
        if len(st["samples"]) >= a.days:
            write_summary(st)
        return
    print("GAVE-UP", d8, "no publish before", a.end)


if __name__ == "__main__":
    main()
