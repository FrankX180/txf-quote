# 台北時段閘門。GITHUB_ACTIONS 且非手動時才擋。
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=8))


def now_tw():
    return datetime.now(TZ)


def hm(dt=None):
    d = dt or now_tw()
    return d.hour * 100 + d.minute


def forced():
    if os.environ.get("TXF_FORCE") == "1":
        return True
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    if not os.environ.get("GITHUB_ACTIONS"):
        return True
    return False


def weekday(dt=None):
    return (dt or now_tw()).weekday()  # 0=Mon


def in_session(dt=None):
    d = dt or now_tw()
    h = hm(d)
    wd = d.weekday()
    if wd == 6:
        return False
    if wd == 5:
        return h < 510
    if 840 <= h <= 1350:
        return True
    if h >= 1455 or h < 510:
        return True
    return False


def want_yahoo_quote(dt=None):
    from holiday_guard import is_closed
    if is_closed(dt):
        return False
    return forced() or in_session(dt)


def want_yahoo_minute(dt=None):
    from holiday_guard import is_closed
    if forced():
        return True
    if is_closed(dt):
        return False
    return in_session(dt)


def want_fubon(dt=None):
    if forced():
        return True
    d = dt or now_tw()
    h = hm(d)
    wd = d.weekday()
    if wd == 6:
        return False
    if wd == 5 and h >= 510:
        # 2026-11-21：週五夜盤 05:00 已收，週六 05:10 後沒有新 1 分 K。
        # 原本只擋 wd==6，夜盤結算窗放行後會多跑 Fubon（審查 R2c）。
        return False
    if 1350 <= h <= 1440:
        return True
    if 500 <= h <= 830:
        return True
    return False


def want_daily_k(dt=None):
    """日／週／月 K 雲端更新視窗（縮流量：收盤定案 + 凌晨短窗）。"""
    if forced():
        return True
    d = dt or now_tw()
    h = hm(d)
    wd = d.weekday()
    # 周末不抓（夜盤周末已收）
    if wd >= 5:
        return False
    # 日盤收後定案（含結算日 13:45 後寫完整月 K）
    if 1350 <= h <= 1600:
        return True
    # 凌晨短窗：補算昨收（不必整段 05:00–08:40）
    if 500 <= h <= 530:
        return True
    return False


def _probe_window_start_hm(default=1435):
    """上架時間量測（線上 workflow oi-publish-watch → scripts/oi_publish_watch.py）結果；沒量到就回預設。

    檔案：data/oi_publish_probe.json 的 window_start_hm（三天取最慢）。
    """
    p = Path(__file__).resolve().parents[1] / "data" / "oi_publish_probe.json"
    try:
        v = int(json.loads(p.read_text(encoding="utf-8")).get("window_start_hm") or 0)
    except Exception:
        return default
    return v if 1200 <= v <= 1700 else default


def want_uncovered(dt=None):
    """日盤法人 14:35–當日結束；夜盤成交 平日/週六 06:20–10:00。

    今日日盤未定案（含 oiEst 暫估列）就持續補抓，定案後不再重抓
    （含 workflow_dispatch／本機）。只有 TXF_FORCE=1 才強制重抓。
    """
    if os.environ.get("TXF_FORCE") == "1":
        return True
    d = dt or now_tw()
    h = hm(d)
    wd = d.weekday()
    if wd == 6:
        return False
    local = not os.environ.get("GITHUB_ACTIONS")
    dispatch = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    # 週六早上：補周五夜盤
    # 2026-12-14 起 main() 先問 want_uncovered，這段在雲端也會生效（週五夜盤
    # nextNight 未齊時走整包），不再只限 local／workflow_dispatch。
    if wd == 5:
        if not (620 <= h <= 1000) and not local and not dispatch:
            return False
        return not night_chips_ready(d)
    # 14:35 起到當日結束（官網實際公布時間在 14:40–15:10 之間跳動；2 分鐘 cron 會被 GitHub 合併成 5 分鐘）
    # 2026-12-14：17:00 → 2100 → 2359。14:5x 抓到的常是「前日水位＋今日成交淨額」暫估列
    # （oiEst），只要今日日盤沒定案就持續補抓、定案即停，不讓「估」掛整晚。正常日
    # 15:1x 就定案，成本為零；異常日（官網整晚不出）最多多跑幾十輪整包，可接受。
    in_day = _probe_window_start_hm() <= h <= 2359
    in_night = 620 <= h <= 1000
    if in_day:
        if day_chips_ready(d):
            return False
        # 2026-12-14（Rumi 二審）：21:00 後降頻成每 30 分鐘一次。異常日（官網整晚不出）
        # 每 5 分鐘整包會把單輪拖超過 cron 間隔，被 cancel-in-progress 砍掉、commit 到不了。
        # 用純時間窗口而不是看 fetchedAt：夜盤快路徑也會更新 fetchedAt，讀它會死鎖。
        if h >= 2100:
            m = h % 100
            if not (m <= 4 or 30 <= m <= 34):
                return False
        return True
    if in_night:
        return not night_chips_ready(d)
    # 窗外：本機／手動只補「還沒定案」的洞，不重刷已齊資料
    if local or dispatch:
        if h >= 1430:
            return not day_chips_ready(d)
        return not night_chips_ready(d)
    return False


def want_night_only(dt=None):
    """夜盤時段（15:00 後、凌晨 05:00 前）只刷新夜盤列：日盤已定案就不再重抓整包歷史。

    2026-10-30 加：want_uncovered 在 15:30 後直接回 False，導致整個夜盤時段
    （15:00→隔日 05:00）夜盤列永遠停在昨晚（實例：10/30 16:43 還繞 10/29(夜)）。
    """
    if os.environ.get("TXF_FORCE") == "1":
        return False
    d = dt or now_tw()
    h = hm(d)
    wd = d.weekday()
    if wd == 6:  # 週日無夜盤
        return False
    if h < 500:
        # 凌晨仍屬前一晚夜盤（跨日），那時查「今日日盤籌碼」必然尚未公布，
        # 不能拿 day_chips_ready 當閘門，直接刷新（快路徑只打一次期交所）。
        return True
    if wd == 5:
        # 2026-11-21：週五夜盤 05:00 收，期交所盤後籌碼約 06:00–08:00 上架。
        # 05:10–10:00 走快路徑只刷 night/nextNight（原本整天回 False，週五夜盤永遠缺）。
        return 510 <= h <= 1000
    if h < 1500:
        return False
    return day_chips_exist(d)


def _uncovered_payload():
    p = Path(__file__).resolve().parents[1] / "data" / "uncovered.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _ymd8(s):
    return "".join(ch for ch in str(s or "") if ch.isdigit())[:8]


def _next_trade_day8(dt):
    """dt 之後第一個交易日（跳週末與 holidays.json 休市日）；找不到回空字串。"""
    try:
        from holiday_guard import load_holidays
        hol = load_holidays()
    except Exception:
        hol = set()
    probe = dt.date() + timedelta(days=1)
    for _ in range(12):
        if probe.weekday() < 5 and probe.strftime("%Y%m%d") not in hol:
            return probe.strftime("%Y%m%d")
        probe += timedelta(days=1)
    return ""


def day_chips_ready(dt=None):
    """今日日盤法人列已定案：官網 taifex + 外資／投信水位。

    大台+小台+微台齊 → 立刻定案。
    滿 15:00 後只要官網水位在檔且非全 0 假資料 → 定案（不再追盤後微修／商品晚到）。
    VIX 官網月檔常晚於籌碼：缺 VIX 時 17:00 前仍視為未定案，允許補抓。
    """
    d = dt or now_tw()
    if d.weekday() >= 5:
        return False
    today = d.strftime("%Y%m%d")
    j = _uncovered_payload()
    if not j:
        return False
    date8 = _ymd8(j.get("date"))
    if date8 != today:
        return False
    hist0 = (j.get("history") or [{}])[0]
    if _ymd8(hist0.get("date")) != today:
        return False
    if hist0.get("foreign") is None or hist0.get("trust") is None:
        return False
    # 用成交多空淨額暫估的列（oiEst）不是定案：官網未平倉一出現就要重抓覆蓋
    if hist0.get("oiEst"):
        return False
    # 防全 0 假資料
    if (
        float(hist0.get("foreign") or 0) == 0.0
        and float(hist0.get("trust") or 0) == 0.0
        and float(hist0.get("dealer") or 0) == 0.0
    ):
        return False
    parts = [p for p in str(j.get("source") or "").replace(" ", "").split("+") if p]
    if "taifex" not in parts:
        return False
    prods = set(hist0.get("instProds") or [])
    chips_ok = {"TX", "MTX", "TMF"} <= prods or hm(d) >= 1500
    if not chips_ok:
        return False
    # 大額／特法（官網獨立一條，常晚於三大法人上架）：兩欄都要有值才算定案。
    # 2026-12-14 加 18:00 上限：原本無上限，大額晚到的日子 17:00 後會每 5 分鐘整包
    # 重抓到午夜；18:00 後仍缺就放行定案（與 VIX 的 17:00 上限同風格），缺值留空。
    if (hist0.get("top10") is None or hist0.get("top10Spec") is None) and hm(d) < 1800:
        return False
    today_vix = (j.get("today") or {}).get("vix")
    if hist0.get("vix") is None and today_vix is None and hm(d) < 1700:
        return False
    return True


def day_chips_exist(dt=None):
    """夜盤刷新用的寬鬆判準：今日日盤籌碼列已在檔（不必等大額／VIX 齊）。

    2026-10-30 加（Rumi 審查 M1）：want_night_only 原本用 day_chips_ready，
    只要 top10／VIX 晚到，15:30 後就沒有任何路徑會執行，夜盤凍結到隔日早上。
    """
    d = dt or now_tw()
    if d.weekday() >= 5:
        return False
    today = d.strftime("%Y%m%d")
    j = _uncovered_payload()
    if not j:
        return False
    if _ymd8(j.get("date")) != today:
        return False
    hist0 = (j.get("history") or [{}])[0]
    if _ymd8(hist0.get("date")) != today:
        return False
    if hist0.get("foreign") is None or hist0.get("trust") is None:
        return False
    # 注意：這裡不擋 oiEst。本函式只代表「今日日盤列在檔」，估列也算在檔；
    # 「估列不可當定案」由 day_chips_ready 負責，介入順序由 fetch_uncovered.main
    # 先問 want_uncovered 決定（2026-12-14）。
    if (
        float(hist0.get("foreign") or 0) == 0.0
        and float(hist0.get("trust") or 0) == 0.0
        and float(hist0.get("dealer") or 0) == 0.0
    ):
        return False
    return True


def night_chips_ready(dt=None):
    """暫行夜盤列已在檔：night.date >= 今日（日盤尚未出時給早盤看）。"""
    d = dt or now_tw()
    today = d.strftime("%Y%m%d")
    j = _uncovered_payload()
    if not j:
        return False
    # 若日盤已是今日，夜盤暫行列本就不該再抓
    if _ymd8(j.get("date")) == today and day_chips_ready(d):
        return True
    night = j.get("night") or {}
    nd = _ymd8(night.get("date"))
    if d.weekday() == 5:
        # 2026-11-21：週六「已齊」的判準是 nextNight 就是下一個交易日那一列。
        # night 是週四夜盤（屬週五交易日），跟週六無關。
        # 顧問二審（R3）：原本用 day0 當基準有兩個破口——(a) history 空時 fail-open；
        # (b) day0 停在週四時，會把「tradeDate=已過去的週五」誤判成已齊。
        # 改直接對「今天之後第一個交易日」比對，兩個破口一起關掉。
        nn = j.get("nextNight") or {}
        nnd = _ymd8(nn.get("date"))
        nntd = _ymd8(nn.get("tradeDate"))
        if not nnd or nn.get("foreignDelta") is None:
            return False
        need = _next_trade_day8(d)
        return bool(need) and nntd == need
    if not nd or nd < today:
        return False
    return night.get("foreignDelta") is not None or night.get("foreign") is not None


def want_tmf_retail(dt=None):
    """微台與法人同窗；已定案則不再重抓（含手動 dispatch）。"""
    if os.environ.get("TXF_FORCE") == "1":
        return True
    d = dt or now_tw()
    h = hm(d)
    if d.weekday() >= 5:
        return False
    local = not os.environ.get("GITHUB_ACTIONS")
    dispatch = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if 1430 <= h <= 1530:
        return not day_chips_ready(d)
    if 620 <= h <= 1000:
        return not night_chips_ready(d)
    if local or dispatch:
        if h >= 1430:
            return not day_chips_ready(d)
        return not night_chips_ready(d)
    return False
