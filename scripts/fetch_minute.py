# 盤中：奇摩 1/5/15 分。收盤後：富邦 DJ 1 分補齊。
import json
import calendar
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from when import want_fubon, want_yahoo_minute
from holiday_guard import load_holidays

HOLIDAYS = load_holidays()

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "kline-minute.json"
TZ = timezone(timedelta(hours=8))
SYM = "WTX%26"
KEEP_DAYS = 10
HDR = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0",
    "Referer": "https://tw.stock.yahoo.com/",
}
FUBON = "https://fubon-ebrokerdj.fbs.com.tw/Z/ZM/ZMB/CZMB.djbcd?a=FITXN&b=-1&c=1&D=12000"
FUBON_HDR = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0",
    "Referer": "https://fubon-ebrokerdj.fbs.com.tw/",
}
# 備源：自家 Cloudflare Worker proxy 同一支 Yahoo chart（CF IP 可過 Yahoo 的 IP 選擇性 5xx）。
WORKER_1M = "https://wtx.blok.trading/?kind=1m"


def get(url: str, headers=None) -> dict:
    req = urllib.request.Request(url, headers=headers or HDR)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def classify(ts: int):
    dt = datetime.fromtimestamp(int(ts), TZ)
    hm = dt.hour * 100 + dt.minute
    # date 一律 YYYYMMDD，與報價 CDate／前端一致
    # 2026-12-06（Rumi SHOULD-FIX #8）：夜盤邊界由 <500 對齊 fix_future_ts 的 <510，
    # 避免 05:00–05:09 的收盤 bar 過了 fix_future_ts 卻被 classify 回 None 靜默丟掉。
    if hm >= 1500 or hm < 510:
        d0 = dt.date() - timedelta(days=1) if hm < 510 else dt.date()
        sdate = d0.strftime("%Y%m%d")
        return "night", sdate, dt
    if 845 <= hm <= 1345:
        return "day", dt.strftime("%Y%m%d"), dt
    return None, None, dt


def bars_from_chart(chart: dict):
    ts_list = chart.get("timestamp") or []
    q = ((chart.get("indicators") or {}).get("quote") or [{}])[0]
    opens, highs, lows, closes = q.get("open") or [], q.get("high") or [], q.get("low") or [], q.get("close") or []
    vols = q.get("volume") or []
    night, day = [], []
    for i, ts in enumerate(ts_list):
        c = closes[i] if i < len(closes) else None
        if c is None:
            continue
        o = opens[i] if i < len(opens) and opens[i] is not None else c
        h = highs[i] if i < len(highs) and highs[i] is not None else c
        l = lows[i] if i < len(lows) and lows[i] is not None else c
        v = vols[i] if i < len(vols) and vols[i] is not None else 0
        sess, sdate, dt = classify(ts)
        if not sess:
            continue
        row = {
            "timestamp": int(ts) * 1000,
            "open": float(o),
            "high": float(h),
            "low": float(l),
            "close": float(c),
            "volume": int(round(float(v) * 1000)),
            "date": sdate,
            "session": sess,
        }
        (night if sess == "night" else day).append(row)
    return night, day


YH_1M = (
    "https://tw.stock.yahoo.com/_td-stock/api/resource/"
    f"StockServices.chart;symbol={SYM};period=1m;range=1d"
)


def fetch_1m():
    """1m 先直連 Yahoo；失敗改走自家 Worker（借 CF IP 繞過 IP 選擇性 5xx）。"""
    try:
        j = get(YH_1M)
    except Exception as e:
        print("WARN 1m yahoo failed (%s); via worker" % e, flush=True)
        j = get(WORKER_1M)
    return bars_from_chart(j)


def merge_bars(*groups):
    by_ts = {}
    for rows in groups:
        for b in rows or []:
            by_ts[b["timestamp"]] = b
    return sorted(by_ts.values(), key=lambda x: x["timestamp"])


def fix_future_ts(rows):
    """Yahoo 夜盤標次交易日：平日最多 -1 天、週五夜最多 -3 天、連假/中秋 -4 天、春節最多 -10 天。
    禁止無限回移：舊夜盤被扣到今晚會在同一分鐘疊 KEEP_DAYS 根（千點刷針）。
    SSOT: 01_Docs/Yahoo-台指期K線日期慣例.md"""
    if not rows:
        return rows
    limit = int(datetime.now(TZ).timestamp()) + 120
    out = []
    for b in rows:
        ts = int(b["timestamp"]) // 1000
        n = 0
        while ts > limit and n < 10:
            ts -= 86400
            n += 1
        if ts > limit:
            continue
        # 夜盤開盤日必須是營業日：連假時只退到「不晚於現在」會落在週末／假日夜（例：10/8 夜盤 → 10/9 假日夜）
        # 舊檔已存錯者每輪也會被搬回，再由 collapse_minute 併掉重複
        m = 0
        while m < 10:
            dt = datetime.fromtimestamp(ts, TZ)
            h = dt.hour * 100 + dt.minute
            if not (h >= 1500 or h < 510):
                break
            od = dt.date() - timedelta(days=1) if h < 510 else dt.date()
            if od.weekday() < 5 and od.strftime("%Y%m%d") not in HOLIDAYS:
                break
            ts -= 86400
            m += 1
        sess, sdate, _ = classify(ts)
        if not sess:
            continue
        b = dict(b)
        b["timestamp"] = ts * 1000
        b["date"] = sdate
        b["session"] = sess
        out.append(b)
    return collapse_minute(out)


def collapse_minute(rows):
    """同一分鐘只留一根（回移後舊夜盤會撞槽）。"""
    by = {}
    for b in rows or []:
        slot = (int(b["timestamp"]) // 60000) * 60000
        prev = by.get(slot)
        if prev is None:
            by[slot] = b
            continue
        pv, nv = float(prev.get("volume") or 0), float(b.get("volume") or 0)
        if nv >= pv:
            by[slot] = b
    return [by[k] for k in sorted(by)]


def trim_days(rows, n=KEEP_DAYS):
    dates = []
    for b in reversed(rows):
        d = b.get("date")
        if d and d not in dates:
            dates.append(d)
        if len(dates) >= n:
            break
    keep = set(dates)
    return [b for b in rows if b.get("date") in keep]


def load_old():
    if not OUT.exists():
        return [], []
    old = json.loads(OUT.read_text(encoding="utf-8"))
    return old.get("night_1m") or old.get("night") or [], old.get("day_1m") or old.get("day") or []


def fetch_fubon_1m():
    req = urllib.request.Request(FUBON, headers=FUBON_HDR)
    with urllib.request.urlopen(req, timeout=40) as r:
        text = r.read().decode("utf-8", "replace")
    chunks = text.split(" ")
    if len(chunks) < 5:
        return [], []
    codes = [x.strip() for x in chunks[0].split(",") if len(x.strip()) == 6 and x.strip().isdigit()]
    opens = chunks[1].split(",")
    highs = chunks[2].split(",")
    lows = chunks[3].split(",")
    closes = chunks[4].split(",")
    vols = chunks[5].split(",") if len(chunks) > 5 else []
    now = datetime.now(TZ)
    y, m = now.year, now.month
    # 2026-12-01：djbcd 只有 ddHHmm、沒有年月，錨點不能只看「現在的月」。
    # 月初（當月尚無資料）時最新 bar 還停在上一／上上月（12/1 凌晨最新是 11/28，dd=28），
    # 整批會被解成未來日期；反之舊月份月初的 dd=1、2 會被誤標成本月。
    # 以「最新 bar 的 dd 是否大於今天＋1」判定是否要退回上個月（跨年一併處理）。
    if codes:
        try:
            _newest_dd = int(codes[-1][:2])
            if _newest_dd > now.day + 1:
                m -= 1
                if m < 1:
                    m, y = 12, y - 1
        except (ValueError, IndexError):
            pass
    prev_dd = None
    stamps = []
    for code in reversed(codes):
        dd, hh, mm = int(code[:2]), int(code[2:4]), int(code[4:6])
        if prev_dd is not None and dd > prev_dd:
            m -= 1
            if m < 1:
                m, y = 12, y - 1
        prev_dd = dd
        try:
            stamps.append(datetime(y, m, dd, hh, mm, tzinfo=TZ))
        except ValueError:
            stamps.append(None)
    stamps.reverse()
    night, day = [], []
    n = min(len(codes), len(closes))
    for i in range(n):
        dt = stamps[i] if i < len(stamps) else None
        if dt is None:
            continue
        # 2026-12-01：djbcd 的 code 只有 ddHHmm，沒有月份。月初（當月尚無資料）時
        # 富邦最新 K 還停在上一／上上月，會被當成本月同一天 → 未來日期
        # （12/1 凌晨把 11/28 解成 12/28），後續 trim_days 先砍真實資料、
        # fix_future_ts 再把未來資料丟掉，1 分 K 整份變 0 筆。
        # 修正：往前推月份直到不晚於現在＋1 天。
        guard = 0
        while dt > now + timedelta(days=1) and guard < 24:
            ty, tm = (dt.year - 1, 12) if dt.month == 1 else (dt.year, dt.month - 1)
            last = calendar.monthrange(ty, tm)[1]
            dt = dt.replace(year=ty, month=tm, day=min(dt.day, last))
            guard += 1
        try:
            c = float(closes[i])
        except (TypeError, ValueError):
            continue
        def f(arr):
            try:
                return float(arr[i])
            except (TypeError, ValueError, IndexError):
                return c
        try:
            v = int(round(float(vols[i]))) if i < len(vols) else 0
        except (TypeError, ValueError):
            v = 0
        sess, sdate, _ = classify(int(dt.timestamp()))
        if not sess:
            continue
        row = {
            "timestamp": int(dt.timestamp()) * 1000,
            "open": f(opens),
            "high": f(highs),
            "low": f(lows),
            "close": c,
            "volume": v,
            "date": sdate,
            "session": sess,
        }
        (night if sess == "night" else day).append(row)
    return night, day


def fetch_apac(period: str):
    enc = "%5B%22WTX%26%22%5D"
    url = (
        "https://tw.stock.yahoo.com/_td-stock/api/resource/"
        f"FinanceChartService.ApacLibraCharts;period={period};symbols={enc}"
        "?intl=tw&lang=zh-Hant-TW&region=TW&site=finance&tz=Asia/Taipei&returnMeta=true"
    )
    j = get(url)
    block = j.get("data") or []
    chart = (block[0] or {}).get("chart") or {} if block else {}
    return bars_from_chart(chart)


def main():
    do_y = want_yahoo_minute()
    do_f = want_fubon()
    if not do_y and not do_f:
        print("SKIP minute: closed")
        return
    on, od = load_old()
    yn, yd = [], []
    src = []
    if do_y:
        try:
            yn, yd = fetch_1m()
        except Exception as e:
            print("WARN 1m fetch failed (%s); keep old" % e, flush=True)
            yn, yd = [], []
        src.append("yahoo 1m")
    fn, fd = [], []
    if do_f:
        try:
            fn, fd = fetch_fubon_1m()
            src.append("fubon 1m")
        except Exception as e:
            print("WARN fubon 1m failed (%s)" % e, flush=True)
    # 2026-12-01：先修未來時間戳再 trim。原本先 trim 會只留「未來日期」那 10 天，
    # 把真實的最後 10 天（含昨晚夜盤）整批砍掉，fix_future_ts 之後再把未來資料丟光 → 1m 變 0 筆。
    n1 = trim_days(fix_future_ts(merge_bars(on, yn, fn)))
    d1 = trim_days(fix_future_ts(merge_bars(od, yd, fd)))
    n5, d5, n15, d15 = [], [], [], []
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    if do_y:
        try:
            n5, d5 = fetch_apac("5m")
            n15, d15 = fetch_apac("15m")
            src.append("yahoo 5m 15m")
        except Exception as e:
            print("WARN apac 5m/15m failed (%s); keep old" % e, flush=True)
            n5, d5 = old.get("night_5m") or [], old.get("day_5m") or []
            n15, d15 = old.get("night_15m") or [], old.get("day_15m") or []
        n5, d5, n15, d15 = (fix_future_ts(x) for x in (n5, d5, n15, d15))
    else:
        n5, d5 = old.get("night_5m") or [], old.get("day_5m") or []
        n15, d15 = old.get("night_15m") or [], old.get("day_15m") or []
    # 全部來源都失敗時不要更新 fetchedAt：前端 healIfStale 會因此以為檔案是新鮮的，
    # 盤中就停在斷線前最後一根且沒有任何提示（2026-11-10 審查）
    src_failed = not n1 and not d1
    payload = {
        "fetchedAt": (old.get("fetchedAt") if src_failed and old.get("fetchedAt")
                      else datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")),
        "stale": bool(src_failed),
        # 2026-12-01：night／day 分開標記。兩者共用 stale 時，「夜盤沒抓到、日盤有」會回報
        # stale=false，前端以為新鮮、夜盤 1 分 K 卻停在舊值（靜默失敗）。
        "night_stale": bool(not n1 and on),
        "day_stale": bool(not d1 and od),
        "source": " / ".join(src),
        "contract": "WTX&",
        # 該場 1m 這次抓不到（空）就保留舊值，不要用空陣列蓋掉歷史。
        "night_1m": n1 if n1 else on,
        "day_1m": d1 if d1 else od,
        "night_5m": n5,
        "day_5m": d5,
        "night_15m": n15,
        "day_15m": d15,
    }
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(
        "OK 1m", len(n1), len(d1),
        "5m", len(n5), len(d5),
        "15m", len(n15), len(d15),
        "bytes", OUT.stat().st_size,
    )


if __name__ == "__main__":
    main()
