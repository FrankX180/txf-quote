# 法人／大額未平倉 → data/uncovered.json
# 長歷史 SSOT＝repo 內 uncovered.history（雲端 Actions 日常靠 merge_history_with_repo 維持）
# 本機 PG 只用於首次／災害回填；不依賴開機才能更新近端籌碼
# 主路：期交所官網下載 futContractsDateDown（TX+MTX+TMF 大台等值）
# PC／VIX／大額／收盤：期交所官網（pcRatioDown／VIX 月檔＋MIS getQuoteListVIX／largeTraderFutDown／futDataDown）
# 備援：OpenAPI／Yahoo／玩股收盤補洞；CMoney 僅在官網法人失敗時備援
# 散戶一律：retail = -(外資+投信+自營)（大台等值）
# 口數一律大台等值：TX + MTX/4 + TMF/20（點值 200/50/10）
import csv
import io
import json
import os
import random
import re
import ssl
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "uncovered.json"
TZ = timezone(timedelta(hours=8))
# 2026-10-30 收緊：期交所憑證鏈可由標準 CA 驗證（本機 strict 實測 futContractsDateAh
# 回 387KB 正常）。原本 check_hostname=False + CERT_NONE 等於關掉中間人防護，
# 籌碼資料被替換也看不出來。
SSL_CTX = ssl.create_default_context()
AH_URL = "https://www.taifex.com.tw/cht/3/futContractsDateAh?queryDate={}"
AH_PRODUCT = {"臺股期貨": "TX", "小型臺指期貨": "MTX", "微型臺指期貨": "TMF"}
AH_INST = {"自營商": "dealer", "投信": "trust", "外資及陸資": "foreign", "外資": "foreign"}
SNAP = ROOT / "data" / "snapshot.json"
KLINE = ROOT / "data" / "kline-minute.json"
HDR = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0",
    "Accept": "text/html,application/json,*/*",
}
YAHOO = "https://tw.stock.yahoo.com/future/futures_uncovered.html"
OA_INST = (
    "https://openapi.taifex.com.tw/v1/"
    "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
)
OA_LARGE = "https://openapi.taifex.com.tw/v1/OpenInterestOfLargeTradersFutures"
WEARN = "https://stock.wearn.com/taifexphoto.asp"
CMONEY = "https://www.cmoney.tw/MobileService/ashx/GetDtnoData.ashx"
HIST_N = 800  # 副圖／表歷史深度（PG oi 約 758 交易日可回填）
TAIFEX_WIN = 20  # 官網下載穩定窗（更長常空頁）
MTX_DIV = 4.0
TMF_DIV = 20.0
TMF_JSON = ROOT / "data" / "tmf_retail.json"
VIX_JSON = ROOT / "data" / "vix.json"
PROXY_FILE = Path(os.environ.get("TXF_PROXY_FILE") or r"E:\_Project\股票資料庫\_Data\webshare_proxies.txt")
TAIFEX_MIS_VIX = "https://mis.taifex.com.tw/futures/api/getQuoteListVIX"
OA_CODES = (
    ("臺股期貨", 1.0),
    ("小型臺指期貨", MTX_DIV),
    ("微型臺指期貨", TMF_DIV),
)
TAIFEX_INST_DOWN = "https://www.taifex.com.tw/cht/3/futContractsDateDown"
TAIFEX_INST_VIEW = "https://www.taifex.com.tw/cht/3/futContractsDateView"
TAIFEX_PRODS = {
    "臺股期貨": 1.0,
    "小型臺指期貨": MTX_DIV,
    "微型臺指期貨": TMF_DIV,
}
TAIFEX_PROD_CODE = {
    "臺股期貨": "TX",
    "小型臺指期貨": "MTX",
    "微型臺指期貨": "TMF",
}
TAIFEX_WHO = {
    "外資及陸資": "foreign",
    "外資": "foreign",
    "投信": "trust",
    "自營商": "dealer",
}
TAIFEX_PC_DOWN = "https://www.taifex.com.tw/cht/3/pcRatioDown"
TAIFEX_PC_VIEW = "https://www.taifex.com.tw/cht/3/pcRatio"
TAIFEX_LARGE_DOWN = "https://www.taifex.com.tw/cht/3/largeTraderFutDown"
TAIFEX_LARGE_VIEW = "https://www.taifex.com.tw/cht/3/largeTraderFutView"
TAIFEX_VIX_MONTH = (
    "https://www.taifex.com.tw/file/taifex/Dailydownload/vix/log2data/{yyyymm}new.txt"
)
TAIFEX_FUT_DOWN = "https://www.taifex.com.tw/cht/3/futDataDown"
TAIFEX_FUT_VIEW = "https://www.taifex.com.tw/cht/3/futDailyMarketView"


def get_text(url: str, timeout: int = 30) -> str:
    # 2026-11-24：網路層集中到 taifex_net.py（端點行為變動只改那一支）
    from taifex_net import get_text as _gt

    return _gt(url, timeout=timeout)


def get_json(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={**HDR, "Accept": "application/json,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8-sig", "replace"))

def tx_eq(tx, mtx=None, tmf=None):
    if tx is None and mtx is None and tmf is None:
        return None
    return float(tx or 0) + float(mtx or 0) / MTX_DIV + float(tmf or 0) / TMF_DIV


def _sum_div(parts):
    """parts: [(value, div), ...]；全 None 則 None。"""
    if not parts or all(v is None for v, _ in parts):
        return None
    return sum(float(v or 0) / float(div) for v, div in parts)

def retail_from_inst(foreign, trust, dealer):
    """散戶 = −(外資+投信+自營)；三者皆缺則 None。"""
    if foreign is None and trust is None and dealer is None:
        return None
    return round(-(float(foreign or 0) + float(trust or 0) + float(dealer or 0)), 2)


def taifex_post_text(url: str, data: dict, referer: str, timeout: int = 90) -> str:
    # 2026-11-24：網路層集中到 taifex_net.py（端點行為變動只改那一支）
    from taifex_net import post_text as _pt

    return _pt(url, data, referer=referer, timeout=timeout)


def parse_taifex_inst_csv(text: str):
    """官網下載 CSV → date8 -> {foreign,trust,dealer,retail} 大台等值淨未平倉。"""
    if not text or not text.lstrip().startswith("日期"):
        return {}
    bags = {}
    for row in csv.reader(io.StringIO(text.strip())):
        if len(row) < 14:
            continue
        if row[0].strip() == "日期":
            continue
        prod = (row[1] or "").strip()
        who = (row[2] or "").strip()
        if prod not in TAIFEX_PRODS or who == "合計":
            continue
        key = TAIFEX_WHO.get(who)
        if not key:
            continue
        d = str(row[0]).replace("/", "").replace("-", "")
        if len(d) != 8 or not d.isdigit():
            continue
        try:
            raw_net = str(row[13]).replace(",", "").strip()
        except (TypeError, ValueError):
            continue
        slot = bags.setdefault(
            d,
            {
                "foreign": 0.0,
                "trust": 0.0,
                "dealer": 0.0,
                "_hit": False,
                "_prods": set(),
                "_blank": set(),
            },
        )
        # 成交多空淨額（col 7，14:00 起即有）：未平倉未揭露時用來推今日水位（見 fetch_taifex_inst_hist）
        try:
            _tn = str(row[7]).replace(",", "").strip()
            _tv = float(_tn) if _tn not in ("", "-") else None
        except (TypeError, ValueError, IndexError):
            _tv = None
        _tr = slot.setdefault("_tr", {})
        if _tv is None:
            slot.setdefault("_trbad", set()).add(key)
        else:
            _tr[key] = _tr.get(key, 0.0) + _tv / float(TAIFEX_PRODS[prod])
        code = TAIFEX_PROD_CODE.get(prod)
        if raw_net == "":
            # 未平倉尚未揭露：期交所該欄空白，不可當 0（2026-11-30 事故）。
            # 只要任一商品空白，該身份別整體視為未揭露，不准用部分和冒充合計。
            slot["_blank"].add(key)
            slot["_hit"] = True
            if code:
                slot["_prods"].add(code)
            continue
        try:
            net = float(raw_net)
        except ValueError:
            continue
        div = float(TAIFEX_PRODS[prod])
        slot[key] = float(slot.get(key) or 0) + net / div
        slot["_hit"] = True
        if code:
            slot["_prods"].add(code)
    out = {}
    for d, slot in bags.items():
        if not slot.get("_hit"):
            continue
        blanks = slot.get("_blank") or set()
        f = None if "foreign" in blanks else round(float(slot["foreign"]), 2)
        t = None if "trust" in blanks else round(float(slot["trust"]), 2)
        de = None if "dealer" in blanks else round(float(slot["dealer"]), 2)
        _tr = slot.get("_tr") or {}
        _trbad = slot.get("_trbad") or set()
        trade = {
            k: (round(_tr[k], 2) if k in _tr and k not in _trbad else None)
            for k in ("foreign", "trust", "dealer")
        }
        out[d] = {
            "foreign": f,
            "trust": t,
            "dealer": de,
            "retail": retail_from_inst(f, t, de),
            "instProds": sorted(slot.get("_prods") or []),
            "trade": trade,
        }
    return out


def parse_taifex_inst_html(html: str, d8: str) -> dict:
    """2026-11-24：futContractsDateDown 已回 HTML 空頁（590 bytes），改解析 GET 頁面表格。

    15 欄｜序號、商品、身份、買口、買額、賣口、賣額、未沖銷淨口、未沖銷淨額、買量、買量額、賣量、賣量額、成交量淨口、成交量淨額
    13 欄｜身份、買口、買額、賣口、賣額、未沖銷淨口、未沖銷淨額、買量、買量額、賣量、賣量額、成交量淨口、成交量淨額
    13 欄列沒有商品名，沿用上一個 15 欄列；非 TX/MTX/TMF 商品的列必須清空 cur，
    否則電子、金融、股票期貨的列會被誤歸到臺股期貨（實測 11/23 foreign 多算 −25,865.25、trust 多算 +6,388.8）。
    口徑：取「成交量淨額」（cells[13] / cells[11]），與 repo 現有 foreign/trust/dealer 一致。
    三類（外資、投信、自營）缺任一則不輸出該日，避免缺列被當 0 寫入。
    """
    import re as _re

    code_map = {"臺股期貨": "TX", "小型臺指期貨": "MTX", "微型臺指期貨": "TMF"}
    need = ("foreign", "trust", "dealer")
    bags = {}
    cur = None
    for tr in _re.findall(r"<tr[^>]*>(.*?)</tr>", html, _re.S | _re.I):
        cells = [
            _re.sub(r"<[^>]+>", "", c).replace("&nbsp;", " ").strip()
            for c in _re.findall(r"<td[^>]*>(.*?)</td>", tr, _re.S | _re.I)
        ]
        if len(cells) >= 15:
            if cells[1] not in TAIFEX_PRODS:
                cur = None
                continue
            cur = cells[1]
            who = cells[2]
            netv = cells[13]
        elif len(cells) == 13:
            if cur is None:
                continue
            who = cells[0]
            netv = cells[11]
        else:
            continue
        key = TAIFEX_WHO.get(who)
        if not key:
            continue
        try:
            raw_net = str(netv).replace(",", "").strip()
        except (TypeError, ValueError):
            continue
        slot = bags.setdefault(
            d8,
            {
                "foreign": 0.0,
                "trust": 0.0,
                "dealer": 0.0,
                "_saw": set(),
                "_prods": set(),
                "_blank": set(),
            },
        )
        code = code_map.get(cur)
        if raw_net == "":
            # 未平倉未揭露：空白不可當 0（同 CSV 路徑，2026-11-30 事故）
            slot["_blank"].add(key)
            slot["_saw"].add(key)
            if code:
                slot["_prods"].add(code)
            continue
        try:
            net = float(raw_net)
        except ValueError:
            continue
        slot[key] = float(slot.get(key) or 0) + net / float(TAIFEX_PRODS[cur])
        slot["_saw"].add(key)
        if code:
            slot["_prods"].add(code)
    out = {}
    for d, slot in bags.items():
        if not set(need) <= slot.get("_saw", set()):
            continue
        blanks = slot.get("_blank") or set()
        f = None if "foreign" in blanks else round(float(slot["foreign"]), 2)
        t = None if "trust" in blanks else round(float(slot["trust"]), 2)
        de = None if "dealer" in blanks else round(float(slot["dealer"]), 2)
        out[d] = {
            "foreign": f,
            "trust": t,
            "dealer": de,
            "retail": retail_from_inst(f, t, de),
            "instProds": sorted(slot.get("_prods") or []),
        }
    return out


def fetch_taifex_inst_page(d8: str) -> dict:
    from urllib.parse import quote

    d = d8[:4] + "/" + d8[4:6] + "/" + d8[6:]
    url = (
        "https://www.taifex.com.tw/cht/3/futContractsDate"
        "?queryType=1&goDay=&doQuery=1&dateaddcnt=&commodityId=&queryDate=" + quote(d)
    )
    return parse_taifex_inst_html(get_text(url), d8)


def fetch_taifex_inst_page_hist(days: int = 3) -> dict:
    """逐日抓 GET 頁面（POST CSV 掛掉時的備援）；歷史仍由 repo 長檔維持。"""
    out = {}
    end = datetime.now(TZ).date()
    got = 0
    try:
        from holiday_guard import load_holidays
        _hol = load_holidays()
    except Exception:
        _hol = set()
    for i in range(0, 10):
        if got >= days:
            break
        d = end - timedelta(days=i)
        if d.weekday() >= 5:
            continue
        d8 = d.strftime("%Y%m%d")
        if d8 in _hol:  # 2026-12-06（Rumi SHOULD-FIX #11）：國定假日也跳，避免對休市日發請求
            continue
        try:
            one = fetch_taifex_inst_page(d8)
        except Exception:
            continue
        if one:
            out.update(one)
            got += 1
    return out


def fetch_taifex_inst_hist(n: int = TAIFEX_WIN):
    """抓近 n 個日曆窗（約 2n 天）期交所三大法人未平倉，含今日若已上架。"""
    end = datetime.now(TZ).date()
    start = end - timedelta(days=max(n * 2 + 7, 21))
    text = taifex_post_text(
        TAIFEX_INST_DOWN,
        {
            "queryStartDate": start.strftime("%Y/%m/%d"),
            "queryEndDate": end.strftime("%Y/%m/%d"),
        },
        TAIFEX_INST_VIEW,
    )
    m = parse_taifex_inst_csv(text)
    if not m:
        # 2026-11-24：futContractsDateDown 已回 HTML 空頁（590 bytes）拿不到 CSV，fallback 抓 GET 頁面
        m = fetch_taifex_inst_page_hist(3)
    dates = sorted(m.keys(), reverse=True)[:n]
    rows = [(d, m[d]) for d in dates]
    _estimate_latest_from_trade(rows)
    return rows


def _estimate_latest_from_trade(rows):
    """最新一天未平倉未揭露（空白或全 0 佔位）時，用「昨日水位 + 今日成交多空淨額」暫估。

    成交多空淨額 = 多方成交口 − 空方成交口 = 當日淨部位變化，14:00 起期交所就有；
    未平倉欄要到約 14:40–15:10 才上架。暫估列標 oiEst=True，day_chips_ready 見此旗標
    不當定案，官網未平倉一出現就被真值覆蓋（2026-12-04 老公指令）。
    """
    if len(rows) < 2:
        return
    d0, s0 = rows[0]
    keys = ("foreign", "trust", "dealer")
    vals = [s0.get(k) for k in keys]
    undisclosed = any(v is None for v in vals) or all(float(v) == 0.0 for v in vals)
    if not undisclosed:
        return
    trade = s0.get("trade") or {}
    prev = rows[1][1]
    if any(trade.get(k) is None for k in keys) or any(prev.get(k) is None for k in keys):
        return
    est = dict(s0)
    for k in keys:
        est[k] = round(float(prev[k]) + float(trade[k]), 2)
    est["retail"] = retail_from_inst(est["foreign"], est["trust"], est["dealer"])
    est["oiEst"] = True
    rows[0] = (d0, est)


def fetch_taifex_pc_map(n: int = TAIFEX_WIN):
    """官網 Put/Call：用未平倉比率 PutCallOIRatio% 當 pc。長區間下載常空，改短窗。"""
    end = datetime.now(TZ).date()
    # 官網長區間常回空頁；28 天內穩定，35 天起常空
    start = end - timedelta(days=28)
    text = taifex_post_text(
        TAIFEX_PC_DOWN,
        {
            "queryStartDate": start.strftime("%Y/%m/%d"),
            "queryEndDate": end.strftime("%Y/%m/%d"),
        },
        TAIFEX_PC_VIEW,
    )
    out = {}
    head = (text or "")[:120].lstrip("\ufeff")
    if not text or "日期" not in head:
        # 備援 OpenAPI（常略慢一日）
        try:
            raw = get_json("https://openapi.taifex.com.tw/v1/PutCallRatio", 40)
            if isinstance(raw, dict):
                raw = raw.get("data") or raw.get("Data") or []
            for r in raw or []:
                d = _ymd8(r.get("Date"))
                v = num(r.get("PutCallOIRatio%"))
                if d and v is not None:
                    out[d] = float(v)
        except Exception as e:
            print("WARN pc openapi", e)
        return out
    for row in csv.reader(io.StringIO(text.strip())):
        if not row:
            continue
        c0 = str(row[0]).strip().lstrip("\ufeff")
        if c0 == "日期":
            continue
        d = c0.replace("/", "").replace("-", "")
        if len(d) != 8 or not d.isdigit():
            continue
        try:
            # 欄位：日期,Put量,Call量,量比,PutOI,CallOI,OI比（可能多一個空欄）
            if len(row) >= 7 and str(row[6]).strip() != "":
                out[d] = float(str(row[6]).replace(",", ""))
            else:
                vals = [c for c in row[1:] if str(c).strip() != ""]
                if vals:
                    out[d] = float(str(vals[-1]).replace(",", ""))
        except ValueError:
            continue
    return out


def fetch_taifex_large_hist(n: int = TAIFEX_WIN):
    """官網期貨大額：TX 近月 Type0=前十大、Type1=特定法人；淨額=買-賣。"""
    end = datetime.now(TZ).date()
    start = end - timedelta(days=max(n * 2 + 7, 21))
    text = taifex_post_text(
        TAIFEX_LARGE_DOWN,
        {
            "queryStartDate": start.strftime("%Y/%m/%d"),
            "queryEndDate": end.strftime("%Y/%m/%d"),
        },
        TAIFEX_LARGE_VIEW,
    )
    if not text or "日期" not in text[:120]:
        return {}
    # date -> list of near-month rows by type
    bags = {}
    for row in csv.reader(io.StringIO(text.strip())):
        if len(row) < 10 or row[0].strip() == "日期":
            continue
        code = (row[1] or "").strip()
        if code != "TX":
            continue
        d = str(row[0]).replace("/", "").replace("-", "")
        mon = (row[3] or "").strip()
        typ = (row[4] or "").strip()
        if len(d) != 8 or typ not in ("0", "1"):
            continue
        # 跳過週選代碼／全月份彙總碼
        if mon in ("666666", "999999") or not mon.isdigit() or len(mon) != 6:
            continue
        try:
            top5b = float(str(row[5]).replace(",", "") or 0)
            top5s = float(str(row[6]).replace(",", "") or 0)
            top10b = float(str(row[7]).replace(",", "") or 0)
            top10s = float(str(row[8]).replace(",", "") or 0)
            oi = float(str(row[9]).replace(",", "") or 0)
        except ValueError:
            continue
        bags.setdefault(d, []).append(
            {
                "mon": mon,
                "typ": typ,
                "top5": top5b - top5s,
                "top10": top10b - top10s,
                "top5Buy": top5b,
                "top5Sell": top5s,
                "top10Buy": top10b,
                "top10Sell": top10s,
                "oi": oi,
            }
        )
    out = {}
    for d, rows in bags.items():
        near = max(r["mon"] for r in rows)
        near_rows = [r for r in rows if r["mon"] == near]
        t0 = next((r for r in near_rows if r["typ"] == "0"), None)
        t1 = next((r for r in near_rows if r["typ"] == "1"), None)
        if not t0 and not t1:
            continue
        top = []
        if t0:
            top.append(
                {
                    "type": "前十大交易人合計",
                    "long": t0["top10Buy"],
                    "short": t0["top10Sell"],
                    "open": t0["oi"],
                    "longPct": (t0["top10Buy"] / t0["oi"] * 100.0) if t0["oi"] else None,
                    "shortPct": (t0["top10Sell"] / t0["oi"] * 100.0) if t0["oi"] else None,
                }
            )
        if t1:
            top.append(
                {
                    "type": "特定法人合計",
                    "long": t1["top10Buy"],
                    "short": t1["top10Sell"],
                    "open": t1["oi"],
                    "longPct": (t1["top10Buy"] / t1["oi"] * 100.0) if t1["oi"] else None,
                    "shortPct": (t1["top10Sell"] / t1["oi"] * 100.0) if t1["oi"] else None,
                }
            )
        out[d] = {
            "top5": (t0 or {}).get("top5"),
            "top10": (t0 or {}).get("top10"),
            "top5Spec": (t1 or t0 or {}).get("top5"),
            "top10Spec": (t1 or {}).get("top10"),
            "top": top,
            "near": near,
        }
    return out


def fetch_taifex_vix_map(months_back: int = 3):
    """官網 VIX 月檔 log2data/{yyyymm}new.txt；取收盤欄。"""
    out = {}
    now = datetime.now(TZ)
    for i in range(months_back + 1):
        y = now.year
        m = now.month - i
        while m <= 0:
            m += 12
            y -= 1
        yyyymm = f"{y:04d}{m:02d}"
        url = TAIFEX_VIX_MONTH.format(yyyymm=yyyymm)
        try:
            raw = urllib.request.urlopen(
                urllib.request.Request(url, headers=HDR), timeout=30, context=SSL_CTX
            ).read()
            text = None
            for enc in ("cp950", "big5", "utf-8"):
                try:
                    text = raw.decode(enc)
                    break
                except Exception:
                    continue
            if text is None:
                text = raw.decode("utf-8", "replace")
        except Exception as e:
            print("WARN vix month", yyyymm, e)
            continue
        for line in text.splitlines():
            parts = re.split(r"\s+", line.strip())
            if not parts or not parts[0].isdigit() or len(parts[0]) != 8:
                continue
            # 格式：日期 時間(HHMMSS00) 收盤 收盤前1分均
            nums = []
            for p in parts[1:]:
                try:
                    v = float(p)
                except ValueError:
                    continue
                # 時間碼通常 > 100000，略過
                if v >= 100000:
                    continue
                nums.append(v)
            if not nums:
                continue
            # 優先收盤（第一個有效數），沒有才用最後
            out[parts[0]] = nums[0]
    return out


def load_proxies():
    """本機 proxy 檔或雲端 WEBSHARE_PROXIES／TAIFEX_PROXIES。"""
    out = []
    env_raw = os.environ.get("WEBSHARE_PROXIES") or os.environ.get("TAIFEX_PROXIES") or ""
    lines = []
    if env_raw.strip():
        lines.extend(env_raw.replace("\r", "\n").split("\n"))
    if PROXY_FILE.exists():
        lines.extend(PROXY_FILE.read_text(encoding="utf-8", errors="replace").splitlines())
    seen = set()
    for ln in lines:
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        parts = ln.split(":")
        if len(parts) >= 4:
            host, port, user, pwd = parts[0], parts[1], parts[2], ":".join(parts[3:])
            url = f"http://{user}:{pwd}@{host}:{port}"
        elif len(parts) == 2:
            url = f"http://{parts[0]}:{parts[1]}"
        else:
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
    return out


def fetch_mis_vix_last():
    """MIS 即時波動率：POST getQuoteListVIX → {date8: last}。

    盤後即有當日收盤；月檔常晚到。預設走 proxy（mis Cloudflare）。
    """
    body = json.dumps({"SortColumn": "", "AscDesc": "A"}).encode("utf-8")
    hdr = {
        **HDR,
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": "https://mis.taifex.com.tw",
        "Referer": "https://mis.taifex.com.tw/futures/VolatilityQuotes/",
    }
    proxies = load_proxies()
    random.shuffle(proxies)
    openers = []
    for p in proxies[:5]:
        openers.append(
            urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": p, "https": p}),
                urllib.request.HTTPSHandler(context=SSL_CTX),
            )
        )
    openers.append(urllib.request.build_opener(urllib.request.HTTPSHandler(context=SSL_CTX)))
    last_err = None
    for opener in openers:
        try:
            req = urllib.request.Request(TAIFEX_MIS_VIX, data=body, headers=hdr, method="POST")
            with opener.open(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            if str(data.get("RtCode")) != "0":
                last_err = data.get("RtMsg") or data.get("RtCode")
                continue
            q = ((data.get("RtData") or {}).get("QuoteList") or [None])[0] or {}
            d = ymd8(q.get("CDate"))
            px = _taifex_num_cell(q.get("CLastPrice"))
            if not d or px is None or px <= 0:
                last_err = "empty quote"
                continue
            return {d: float(px)}
        except Exception as e:
            last_err = e
            continue
    if last_err is not None:
        raise RuntimeError(f"mis vix fail: {last_err}")
    return {}


def _taifex_num_cell(s):
    s = str(s or "").strip().replace(",", "")
    if not s or s in ("-", "—"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def fetch_taifex_tx_close_map(n: int = TAIFEX_WIN):
    """官網 futDataDown：一次抓區間 TX 一般盤收盤／結算價。

    策略：取當日「一般」時段、非週選中，**最近到期月份**（月份代碼最小）。
    結算換月日若用成交量／OI 最大會跳到次近月；玩股／看盤慣用近月。
    欄位語意＝「收盤」，取一般盤**收盤價**（最後成交）；收盤缺才退結算價。
    區間固定 ≤30 日（官網更長常空頁）。
    """
    end = datetime.now(TZ).date()
    # 官網區間上限約 31 天；超過常回 HTML 空頁。30 日曆天足夠覆蓋 20 交易日。
    start = end - timedelta(days=30)
    text = taifex_post_text(
        TAIFEX_FUT_DOWN,
        {
            "down_type": "1",
            "commodity_id": "TX",
            "queryStartDate": start.strftime("%Y/%m/%d"),
            "queryEndDate": end.strftime("%Y/%m/%d"),
        },
        TAIFEX_FUT_VIEW,
    )
    head = (text or "")[:80]
    if not text or "交易日期" not in head:
        return {}
    best = {}  # date -> (month, px)
    for row in csv.reader(io.StringIO(text.strip())):
        if len(row) < 12:
            continue
        if str(row[0]).strip() == "交易日期":
            continue
        if str(row[1]).strip() != "TX":
            continue
        mon = str(row[2]).strip()
        # 週選合約月份含 /
        if "/" in mon or not mon.isdigit():
            continue
        sess = str(row[17]).strip() if len(row) > 17 else ""
        if "盤後" in sess:
            continue
        d = str(row[0]).replace("/", "").replace("-", "")
        if len(d) != 8 or not d.isdigit():
            continue
        close = _taifex_num_cell(row[6])
        settle = _taifex_num_cell(row[10])
        # 欄位語意＝「收盤」：優先收盤價（最後成交）；收盤缺／0 才退結算價
        use = close if close not in (None, 0.0) else settle
        if use is None:
            continue
        prev = best.get(d)
        if prev is None or int(mon) < int(prev[0]):
            best[d] = (mon, use)
    return {d: v[1] for d, v in best.items()}


def ymd8(s):
    return re.sub(r"\D", "", str(s or ""))[:8]


def load_vix_map():
    """本專案 VIXTWN：既有 vix.json → 舊 uncovered → PG index_daily_prices（後蓋前，不讀外部專案）。"""
    m = {}
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
            for r in old.get("history") or []:
                d = ymd8(r.get("date"))
                if d and r.get("vix") is not None:
                    m[d] = float(r["vix"])
            td = ymd8((old.get("today") or {}).get("date") or old.get("date"))
            tv = (old.get("today") or {}).get("vix")
            if td and tv is not None:
                m[td] = float(tv)
        except Exception as e:
            print("WARN vix old", e)
    try:
        import os

        import psycopg2

        pw = os.environ.get("PG_PASSWORD") or os.environ.get("PGPASSWORD")
        if pw:
            conn = psycopg2.connect(
                host=os.environ.get("PGHOST", "127.0.0.1"),
                port=int(os.environ.get("PGPORT", "5432")),
                dbname=os.environ.get("PGDATABASE", "stock_research"),
                user=os.environ.get("PGUSER", "postgres"),
                password=pw,
            )
            cur = conn.cursor()
            cur.execute(
                """
                SELECT trade_date::text, close_price
                FROM index_daily_prices
                WHERE index_id = 'VIXTWN' AND close_price IS NOT NULL
                """
            )
            for d, v in cur.fetchall():
                k = ymd8(d)
                if k:
                    m[k] = float(v)
            conn.close()
    except Exception as e:
        print("WARN vix pg", e)
    # 自家 VIX SSOT（data/vix.json，由 fetch_vix.py 寫入；不讀外部專案）
    if VIX_JSON.exists():
        try:
            blob = json.loads(VIX_JSON.read_text(encoding="utf-8"))
            rows = list(blob.get("history") or [])
            latest = blob.get("latest") or {}
            if latest.get("date") and latest.get("close") is not None:
                rows = rows + [latest]
            for row in rows:
                k = ymd8(row.get("date"))
                c = row.get("close")
                if not k or len(k) != 8 or c in (None, ""):
                    continue
                try:
                    m[k] = float(c)
                except (TypeError, ValueError):
                    continue
        except Exception as e:
            print("WARN vix json", e)
    return m


def _pg_connect():
    import os

    import psycopg2

    pw = os.environ.get("PG_PASSWORD") or os.environ.get("PGPASSWORD")
    if not pw:
        return None
    return psycopg2.connect(
        host=os.environ.get("PGHOST", "127.0.0.1"),
        port=int(os.environ.get("PGPORT", "5432")),
        dbname=os.environ.get("PGDATABASE", "stock_research"),
        user=os.environ.get("PGUSER", "postgres"),
        password=pw,
    )


def load_pg_tx_only(date8: str):
    """TX 單一商品法人淨未平倉（口）——與券商 APP 同口徑。

    為什麼要另存：data/uncovered.json 的 inst 是 TX+MTX/4+TMF/20 大台等值口，
    券商 APP 顯示的是 TX 單一商品原始口數，兩者必然對不上（2026-11-12 老公貼截圖）。
    這裡不改既有 inst，只多給一份 TX-only，前端兩個都顯示。
    """
    out = {"foreign": None, "trust": None, "dealer": None, "total": None}
    ds = ymd8(date8) if date8 else None
    if not ds or len(ds) != 8:
        return out
    conn = None
    try:
        conn = _pg_connect()
        if not conn:
            return out
        cur = conn.cursor()
        cur.execute(
            """
            SELECT investor_type, COALESCE(oi_long,0) - COALESCE(oi_short,0)
            FROM futures_institutional
            WHERE product = 'TX' AND trade_date = %s AND oi_long IS NOT NULL
            """,
            ("%s-%s-%s" % (ds[:4], ds[4:6], ds[6:8]),),
        )
        who = {"外資及陸資": "foreign", "外資": "foreign", "投信": "trust", "自營商": "dealer"}
        hit = False
        for inv, net in cur.fetchall():
            k = who.get(str(inv or "").strip())
            if not k:
                continue
            out[k] = round(float(net or 0), 2)
            hit = True
        if hit:
            out["total"] = round(sum(float(out[k] or 0) for k in ("foreign", "trust", "dealer")), 2)
    except Exception as e:
        print("WARN tx_only", e)
    finally:
        try:
            if conn:
                conn.close()
        except Exception:
            pass
    # 三類全 0 不可能是真值（PG 當日列還空著就寫 0）；一律當未揭露，別讓 txOnly 帶假 0。
    if all(float(out.get(k) or 0) == 0.0 for k in ("foreign", "trust", "dealer")):
        out = {"foreign": None, "trust": None, "dealer": None, "total": None}
    return out


def load_pg_chip_maps(limit: int = HIST_N):
    """本機 PG 回填：法人未平倉／大額前十／P/C%／收盤參考。

    - 法人：futures_institutional oi_long−oi_short；TX+MTX/4+TMF/20
    - 大額：large_trader_futures TX 近月（最小 YYYYMM）type0/1 top10 買−賣
    - PC：options_pcr.pcr_volume * 100（對齊官網量比%）
    - 收盤：options_pcr.taiex_index（僅補洞，非近月期貨價）
    """
    inst_map, large_map, pc_map, close_map = {}, {}, {}, {}
    conn = None
    try:
        conn = _pg_connect()
        if not conn:
            print("WARN pg chips no password")
            return inst_map, large_map, pc_map, close_map
        cur = conn.cursor()
        cur.execute(
            """
            SELECT trade_date::text, product, investor_type,
                   COALESCE(oi_long,0) - COALESCE(oi_short,0)
            FROM futures_institutional
            WHERE product IN ('TX','MTX','TMF')
              AND oi_long IS NOT NULL
            ORDER BY trade_date DESC
            """
        )
        bags = {}
        who_map = {
            "外資及陸資": "foreign",
            "外資": "foreign",
            "投信": "trust",
            "自營商": "dealer",
        }
        div_map = {"TX": 1.0, "MTX": MTX_DIV, "TMF": TMF_DIV}
        for d0, prod, inv, net in cur.fetchall():
            d = ymd8(d0)
            if not d:
                continue
            key = who_map.get(str(inv or "").strip())
            if not key:
                continue
            slot = bags.setdefault(d, {"foreign": 0.0, "trust": 0.0, "dealer": 0.0, "_hit": False})
            slot[key] = float(slot.get(key) or 0) + float(net or 0) / float(div_map.get(prod, 1.0))
            slot["_hit"] = True
        for d, slot in bags.items():
            if not slot.get("_hit"):
                continue
            f = round(float(slot["foreign"]), 2)
            t = round(float(slot["trust"]), 2)
            de = round(float(slot["dealer"]), 2)
            inst_map[d] = {
                "foreign": f,
                "trust": t,
                "dealer": de,
                "retail": retail_from_inst(f, t, de),
            }
        # 大額：只取 TX 近月
        cur.execute(
            """
            SELECT trade_date, expiry, trader_type, top10_buy, top10_sell,
                   top5_buy, top5_sell
            FROM large_trader_futures
            WHERE product = 'TX'
              AND expiry ~ '^[0-9]{6}$'
              AND expiry NOT IN ('666666', '999999')
              AND trader_type IN (0, 1)
            ORDER BY trade_date DESC, expiry ASC
            """
        )
        by_day = {}
        for d0, exp, typ, t10b, t10s, t5b, t5s in cur.fetchall():
            d = ymd8(d0)
            if not d:
                continue
            day = by_day.setdefault(d, {"near": None, "0": None, "1": None})
            if day["near"] is None:
                day["near"] = str(exp)
            if str(exp) != day["near"]:
                continue
            day[str(int(typ))] = {
                "top10": float(t10b or 0) - float(t10s or 0),
                "top5": float(t5b or 0) - float(t5s or 0),
                "top10Buy": float(t10b or 0),
                "top10Sell": float(t10s or 0),
                "top5Buy": float(t5b or 0),
                "top5Sell": float(t5s or 0),
            }
        for d, day in by_day.items():
            t0 = day.get("0") or {}
            t1 = day.get("1") or {}
            if not t0 and not t1:
                continue
            large_map[d] = {
                "top5": t0.get("top5"),
                "top10": t0.get("top10"),
                "top5Spec": (t1 or t0).get("top5"),
                "top10Spec": t1.get("top10"),
                "top": [],
                "near": day.get("near"),
            }
        cur.execute(
            """
            SELECT trade_date::text, pcr_volume, taiex_index
            FROM options_pcr
            WHERE pcr_volume IS NOT NULL OR taiex_index IS NOT NULL
            ORDER BY trade_date DESC
            """
        )
        for d0, vol, idx in cur.fetchall():
            d = ymd8(d0)
            if not d:
                continue
            if vol is not None:
                pc_map[d] = round(float(vol) * 100.0, 2)
            if idx is not None:
                close_map[d] = float(idx)
        # 只留最近 limit 個交易日（以法人日期為主；不足再併大額／PC）
        dates = sorted(set(inst_map) | set(large_map) | set(pc_map), reverse=True)[: max(int(limit), 1)]
        keep = set(dates)
        inst_map = {d: inst_map[d] for d in dates if d in inst_map}
        large_map = {d: large_map[d] for d in keep if d in large_map}
        pc_map = {d: pc_map[d] for d in keep if d in pc_map}
        close_map = {d: close_map[d] for d in keep if d in close_map}
        print(
            "OK pg chips",
            "inst",
            len(inst_map),
            "large",
            len(large_map),
            "pc",
            len(pc_map),
        )
    except Exception as e:
        print("WARN pg chips", e)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return inst_map, large_map, pc_map, close_map


def extend_history_with_pg(history, pg_inst, pg_large, pg_pc, pg_close, n=HIST_N):
    """官網列優先；缺欄／缺日用 PG 補到 n 根。"""
    by = {}
    for rec in history or []:
        d = ymd8(rec.get("date"))
        if d:
            by[d] = dict(rec)
            by[d]["date"] = d
    all_dates = set(by) | set(pg_inst or {}) | set(pg_large or {}) | set(pg_pc or {})
    out = []
    for d in sorted(all_dates, reverse=True):
        base = by.get(d) or {"date": d}
        pi = (pg_inst or {}).get(d) or {}
        pl = (pg_large or {}).get(d) or {}
        for k in ("foreign", "trust", "dealer", "retail"):
            if base.get(k) is None and pi.get(k) is not None:
                base[k] = pi[k]
        for k in ("top5", "top10", "top5Spec", "top10Spec"):
            if base.get(k) is None and pl.get(k) is not None:
                base[k] = pl[k]
        if base.get("pc") is None and (pg_pc or {}).get(d) is not None:
            base["pc"] = pg_pc[d]
        if base.get("close") is None and (pg_close or {}).get(d) is not None:
            base["close"] = pg_close[d]
        # 至少要有法人或大額或 PC 才進表
        if (
            base.get("foreign") is None
            and base.get("trust") is None
            and base.get("dealer") is None
            and base.get("top10") is None
            and base.get("pc") is None
        ):
            continue
        out.append(base)
        if len(out) >= n:
            break
    return out


def merge_history_with_repo(history, n=HIST_N):
    """雲端無 PG 時官網窗只有約 TAIFEX_WIN 日；合併 checkout 既有 history 較舊列。
    同日：新抓非空欄優先；缺欄保留舊值。日常不需本機開機／PG。"""
    by = {}
    try:
        if OUT.exists():
            old = json.loads(OUT.read_text(encoding="utf-8"))
            for rec in old.get("history") or []:
                d = ymd8(rec.get("date"))
                if d:
                    by[d] = dict(rec)
                    by[d]["date"] = d
    except Exception as e:
        print("WARN merge old history read", e)
    for rec in history or []:
        d = ymd8(rec.get("date"))
        if not d:
            continue
        if d not in by:
            by[d] = dict(rec)
            by[d]["date"] = d
            continue
        merged = dict(by[d])
        for k, v in dict(rec).items():
            if v is not None:
                merged[k] = v
        merged["date"] = d
        by[d] = merged
    out = [by[d] for d in sorted(by, reverse=True)]
    return out[:n]


def refuse_history_shrink(history, n=HIST_N):
    """寫檔前最後一閘：合併後若仍短於 repo 一半 → 拒絕覆寫（保留 checkout 舊檔）。"""
    old_n = 0
    try:
        if OUT.exists():
            old_n = len(json.loads(OUT.read_text(encoding="utf-8")).get("history") or [])
    except Exception as e:
        print("WARN hist floor read", e)
    out = merge_history_with_repo(history, n)
    if old_n >= 100 and len(out) < max(old_n // 2, TAIFEX_WIN + 5):
        raise SystemExit(
            f"REFUSE shrink uncovered history {len(out)} < half of repo {old_n} (cloud keep long hist)"
        )
    if old_n:
        print("OK hist keep", len(out), "(repo_was", old_n, ")")
    return out


def enrich_history_cum(history):
    """newest-first history → *Cum = 自最舊日起對日Δ的 running sum（雲端一次算好，前端只載入）。"""
    if not history:
        return history
    specs = [
        ("foreign", "foreignDelta", "foreignCum"),
        ("trust", "trustDelta", "trustCum"),
        ("dealer", "dealerDelta", "dealerCum"),
        ("retail", "retailDelta", "retailCum"),
        ("top10", "top10Delta", "top10Cum"),
        ("top10Spec", "top10SpecDelta", "top10SpecCum"),
    ]
    rows = list(reversed(history))  # oldest → newest
    prev_lvl = {}
    sums = {c: 0.0 for _, _, c in specs}
    started = {c: False for _, _, c in specs}
    for rec in rows:
        for lvl_k, dlt_k, cum_k in specs:
            dlt = rec.get(dlt_k)
            if dlt is None:
                cur = rec.get(lvl_k)
                prv = prev_lvl.get(lvl_k)
                if cur is not None and prv is not None:
                    try:
                        dlt = float(cur) - float(prv)
                        rec[dlt_k] = dlt
                    except (TypeError, ValueError):
                        dlt = None
            else:
                try:
                    dlt = float(dlt)
                except (TypeError, ValueError):
                    dlt = None
            if dlt is not None:
                sums[cum_k] += dlt
                started[cum_k] = True
            rec[cum_k] = sums[cum_k] if started[cum_k] else None
            if rec.get(lvl_k) is not None:
                try:
                    prev_lvl[lvl_k] = float(rec[lvl_k])
                except (TypeError, ValueError):
                    pass
    return history


def extract(html: str, marker: str):
    i = html.find(marker)
    if i < 0:
        return []
    i = html.find('"list":', i)
    i = html.find("[", i)
    depth = 0
    for j in range(i, len(html)):
        if html[j] == "[":
            depth += 1
        elif html[j] == "]":
            depth -= 1
            if depth == 0:
                return json.loads(html[i : j + 1])
    return []


def num(v):
    if isinstance(v, dict):
        v = v.get("sort", v.get("raw"))
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def roc_to_ymd(s: str) -> str:
    # 115/08/17 -> 20260817
    m = re.match(r"^(\d{2,3})/(\d{2})/(\d{2})$", s.strip())
    if not m:
        return ""
    y = int(m.group(1)) + 1911
    return f"{y:04d}{m.group(2)}{m.group(3)}"


def ymd_slash(ymd: str) -> str:
    if not ymd or len(ymd) < 8:
        return ymd or ""
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"



def fetch_yahoo():
    html = get_text(YAHOO, 25)
    inst_raw = [
        x for x in extract(html, "FutureUncoveredTable_insInvestorsOpen") if x.get("marketCode") == "FITX"
    ]
    top_raw = [
        x
        for x in extract(html, "FutureUncoveredTable_top10PositionTrader")
        if x.get("marketCode") == "FITX"
    ]
    inst = [
        {
            "name": x.get("insInventorName") or "",
            "long": num(x.get("longPosition")),
            "short": num(x.get("shortPosition")),
            "net": num(x.get("net")),
        }
        for x in inst_raw
    ]
    top = [
        {
            "type": x.get("type") or "",
            "long": num(x.get("longPosition")),
            "longPct": num(x.get("longRate")),
            "short": num(x.get("shortPosition")),
            "shortPct": num(x.get("shortRate")),
            "open": num(x.get("openPosition")),
        }
        for x in top_raw
    ]
    date = ""
    if inst_raw:
        date = str(inst_raw[0].get("date") or "")[:10].replace("-", "")
    return inst, top, date

def _ymd8(s) -> str:
    s = str(s or "").strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10].replace("-", "")
    if len(s) >= 8 and s[:8].isdigit():
        return s[:8]
    return ""


def inst_has_ls(inst) -> bool:
    rows = [r for r in (inst or []) if r.get("name") and "合計" not in (r.get("name") or "")]
    if len(rows) < 3:
        return False
    return all(r.get("long") is not None and r.get("short") is not None for r in rows[:3])


def load_tmf_by_date():
    if not TMF_JSON.exists():
        return {}
    try:
        j = json.loads(TMF_JSON.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out = {}
    for r in j.get("series") or []:
        d = str(r.get("date") or "")
        if d:
            out[d] = r
    return out


def fetch_openapi_tx():
    """最新一交易日：大台等值法人多空（TX+MTX/4+TMF/20）＋近月大額前十／特定。"""
    raw = get_json(OA_INST, 40)
    if isinstance(raw, dict):
        raw = raw.get("data") or raw.get("Data") or []
    by_code = {}
    date = ""
    for code, _div in OA_CODES:
        rows = [r for r in (raw or []) if str(r.get("ContractCode") or "") == code]
        if rows and not date:
            date = _ymd8(rows[0].get("Date"))
        slot = {}
        for r in rows:
            name = str(r.get("Item") or "")
            slot[name] = {
                "long": num(r.get("OpenInterest(Long)")),
                "short": num(r.get("OpenInterest(Short)")),
                "net": num(r.get("OpenInterest(Net)")),
            }
        by_code[code] = slot
    order = ["外資及陸資", "投信", "自營商"]
    inst = []
    for name in order:
        parts_l, parts_s, parts_n = [], [], []
        present = False
        for code, div in OA_CODES:
            cell = (by_code.get(code) or {}).get(name) or {}
            if cell:
                present = True
            parts_l.append((cell.get("long"), div))
            parts_s.append((cell.get("short"), div))
            parts_n.append((cell.get("net"), div))
        if not present:
            continue
        inst.append(
            {
                "name": name,
                "long": _sum_div(parts_l),
                "short": _sum_div(parts_s),
                "net": _sum_div(parts_n),
            }
        )
    if inst:
        ls = [r for r in inst if r.get("long") is not None]
        ss = [r for r in inst if r.get("short") is not None]
        ns = [r for r in inst if r.get("net") is not None]
        inst.append(
            {
                "name": "三大法人合計",
                "long": sum(r["long"] for r in ls) if ls else None,
                "short": sum(r["short"] for r in ss) if ss else None,
                "net": sum(r["net"] for r in ns) if ns else None,
            }
        )
    large = get_json(OA_LARGE, 40)
    if isinstance(large, dict):
        large = large.get("data") or large.get("Data") or []
    txl = [r for r in (large or []) if str(r.get("Contract") or "") == "TX"]
    if not date and txl:
        date = _ymd8(txl[0].get("Date"))
    months = []
    for r in txl:
        m = str(r.get("SettlementMonth") or "")
        if m.isdigit() and m not in ("666666", "999912"):
            months.append(m)
    near = max(months) if months else ""
    top = []
    type_map = {"0": "前十大交易人合計", "1": "特定法人合計"}
    for code, label in type_map.items():
        row = next(
            (
                r
                for r in txl
                if str(r.get("SettlementMonth") or "") == near
                and str(r.get("TypeOfTraders") or "") == code
            ),
            None,
        )
        if not row:
            continue
        lg = num(row.get("Top10Buy"))
        sh = num(row.get("Top10Sell"))
        oi = num(row.get("OIOfMarket"))
        top.append(
            {
                "type": label,
                "long": lg,
                "longPct": (lg / oi * 100.0) if lg is not None and oi else None,
                "short": sh,
                "shortPct": (sh / oi * 100.0) if sh is not None and oi else None,
                "open": oi,
            }
        )
    return inst, top, date


def fetch_wearn_hist(n: int = TAIFEX_WIN):
    html = get_text(WEARN, 30)
    text = re.sub(r"<script[\s\S]*?</script>", "", html, flags=re.I)
    text = re.sub(r"<style[\s\S]*?</style>", "", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "\n", text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    # find header then rows: date + 8 numbers
    try:
        i = lines.index("日期")
    except ValueError:
        return []
    # advance to first ROC date
    while i < len(lines) and not re.match(r"^\d{2,3}/\d{2}/\d{2}$", lines[i]):
        i += 1
    out = []
    while i + 8 < len(lines) and len(out) < n:
        if not re.match(r"^\d{2,3}/\d{2}/\d{2}$", lines[i]):
            break
        try:
            row = {
                "date": roc_to_ymd(lines[i]),
                "top5": float(lines[i + 1]),
                "top10": float(lines[i + 2]),
                "top5Spec": float(lines[i + 3]),
                "top10Spec": float(lines[i + 4]),
                "foreign": float(lines[i + 5]),
                "trust": float(lines[i + 6]),
                "dealer": float(lines[i + 7]),
                "close": float(lines[i + 8]),
            }
        except ValueError:
            break
        out.append(row)
        i += 9
    return out


def fetch_cmoney_map(dtno: str):
    url = f"{CMONEY}?Action=GetDtnoData&DtNo={dtno}&FilterNo=0&ParamStr="
    j = get_json(url, 30)
    title = j.get("Title") or []
    data = j.get("Data") or []
    idx = {t: i for i, t in enumerate(title)}
    return idx, data


def cmoney_series():
    """date -> {retail, foreignDelta, retailDelta, foreign, mtx*, pc}"""
    out = {}
    idx, data = fetch_cmoney_map("883765")
    for row in data[: max(HIST_N * 2, 40)]:
        d = str(row[idx["日期"]])
        def fget(key):
            if key not in idx:
                return None
            try:
                return float(row[idx[key]])
            except (TypeError, ValueError):
                return None

        out[d] = {
            "foreign": fget("外資淨未平倉口數"),
            "retail": fget("散戶淨未平倉口數"),
            "foreignDelta": fget("外資期貨未平倉增減"),
            "retailDelta": fget("散戶期貨未平倉增減"),
            "foreignMtx": fget("外資小台未平倉"),
            "trustMtx": fget("投信小台未平倉"),
            "dealerMtx": fget("自營商小台未平倉"),
        }
    idx2, data2 = fetch_cmoney_map("345198")
    # oldest-first
    pc_map = {str(r[0]): float(r[1]) for r in data2}
    for d, rec in out.items():
        if d in pc_map:
            rec["pc"] = pc_map[d]
    # also attach pc for wearn-only dates later
    return out, pc_map



class _AhTableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self.current_table = None
        self.current_row = None
        self.current_cell = ""
        self.in_cell = False

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.current_table = []
        elif tag in ("td", "th") and self.current_table is not None:
            self.in_cell = True
            self.current_cell = ""
        elif tag == "tr" and self.current_table is not None:
            self.current_row = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.in_cell:
            self.in_cell = False
            if self.current_row is not None:
                self.current_row.append(self.current_cell.strip())
        elif tag == "tr" and self.current_row is not None and self.current_table is not None:
            if self.current_row:
                self.current_table.append(self.current_row)
            self.current_row = None
        elif tag == "table" and self.current_table is not None:
            if self.current_table:
                self.tables.append(self.current_table)
            self.current_table = None

    def handle_data(self, data):
        if self.in_cell:
            self.current_cell += data


def _ah_int(s):
    return int(str(s).replace(",", "")) if str(s or "").strip() else 0


def scrape_night_ah(date_slash: str):
    """期交所夜盤三大法人成交。回傳 {foreign,trust,dealer,retail} 大台等值淨口，或 None。"""
    url = AH_URL.format(date_slash)
    req = urllib.request.Request(url, headers=HDR)
    with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as r:
        html = r.read().decode("utf-8", "replace")
    if "查無資料" in html:
        return None
    p = _AhTableParser()
    p.feed(html)
    big = [t for t in p.tables if len(t) > 10]
    if not big:
        return None
    bags = {
        "foreign": {"l": 0.0, "s": 0.0},
        "trust": {"l": 0.0, "s": 0.0},
        "dealer": {"l": 0.0, "s": 0.0},
    }
    hit = False
    cur = None
    for row in big[0]:
        if not row:
            continue
        if row[0].isdigit() and len(row) >= 9:
            cur = AH_PRODUCT.get(row[1])
            key = AH_INST.get(row[2])
            if cur and key:
                div = 1.0 if cur == "TX" else (MTX_DIV if cur == "MTX" else TMF_DIV)
                bags[key]["l"] += _ah_int(row[3]) / div
                bags[key]["s"] += _ah_int(row[5]) / div
                hit = True
        elif cur and len(row) >= 7 and row[0] in AH_INST:
            key = AH_INST[row[0]]
            div = 1.0 if cur == "TX" else (MTX_DIV if cur == "MTX" else TMF_DIV)
            bags[key]["l"] += _ah_int(row[1]) / div
            bags[key]["s"] += _ah_int(row[3]) / div
            hit = True
    if not hit:
        return None
    foreign = bags["foreign"]["l"] - bags["foreign"]["s"]
    trust = bags["trust"]["l"] - bags["trust"]["s"]
    dealer = bags["dealer"]["l"] - bags["dealer"]["s"]
    return {
        "foreign": round(foreign, 2),
        "trust": round(trust, 2),
        "dealer": round(dealer, 2),
        "retail": round(-(foreign + trust + dealer), 2),
    }


def night_close_from_kline(night_date8):
    """該夜盤段（date=night_date8）1 分 K 的最後一根收盤＝真夜盤收盤價。

    快照即時價 night_close_from_snap() 只在「現在還在這場夜盤」時才是收盤價；
    跨到隔天日盤後會變成錯值（2026-10-29 加入）。
    """
    try:
        j = json.loads(KLINE.read_text(encoding="utf-8"))
    except Exception:
        return None
    best = None
    for b in j.get("night_1m") or []:
        if str(b.get("date")) != str(night_date8):
            continue
        if best is None or int(b.get("timestamp") or 0) > int(best.get("timestamp") or 0):
            best = b
    if not best:
        return None
    try:
        return float(best.get("close"))
    except (TypeError, ValueError):
        return None


def night_close_from_snap_any(night_date8):
    """收盤後仍可用的夜盤收盤價：讀 snapshot 的 night 段（不看 session 與新鮮度），
    但要求 night 的日期與指定夜盤段一致。

    2026-12-01：1 分 K 若整份缺失，night_close_from_kline 會回 None，導致
    「已收盤」的夜盤列寫成 close=null（前端整列消失）。這裡用快照最後價墊底。
    """
    if not SNAP.exists():
        return None
    try:
        snap = json.loads(SNAP.read_text(encoding="utf-8"))
        n = snap.get("night") or {}
        nd = str(n.get("CDate") or "").replace("-", "")[:8]
        if nd and night_date8 and nd != str(night_date8):
            return None
        v = n.get("CLastPrice")
        return float(v) if v not in (None, "") else None
    except Exception:
        return None


def night_close_from_snap():
    """快照夜盤即時價。必須是夜盤快照且新鮮，否則回 None（Rumi 審查 M2）。"""
    if not SNAP.exists():
        return None
    try:
        snap = json.loads(SNAP.read_text(encoding="utf-8"))
        if str(snap.get("session") or "") != "night":
            return None
        fa = str(snap.get("fetchedAt") or "")
        if fa:
            try:
                ft = datetime.strptime(fa, "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
                if (datetime.now(TZ) - ft).total_seconds() > 600:
                    return None
            except ValueError:
                pass
        n = snap.get("night") or {}
        v = n.get("CLastPrice")
        return float(v) if v not in (None, "") else None
    except Exception:
        return None


def next_trade_date8(d8: str):
    """夜盤起始曆日 → 所屬交易日（跳過週末與休市日）。10/29 15:00 起的夜盤 = 10/30 交易日。

    休市日讀 data/holidays.json（與前端／holiday_guard 同一份 SSOT）；
    讀取失敗才退回「只跳週末」，不因日曆檔問題讓整個夜盤列消失。

    2026-10-30 Rumi 審查高-1：只跳週末的話，連假前一晚的夜盤會被誤拒
    （例：2027-01-01 週五元旦，12/31 夜盤應歸 1/4 交易日，舊版算成 1/1 → 整列消失）。
    """
    try:
        d = datetime.strptime(str(d8), "%Y%m%d").date()
    except (TypeError, ValueError):
        return None
    try:
        from holiday_guard import load_holidays
        hol = load_holidays()
    except Exception:
        hol = set()
    d = d + timedelta(days=1)
    for _ in range(12):
        k = d.strftime("%Y%m%d")
        if d.weekday() < 5 and k not in hol:
            return k
        d = d + timedelta(days=1)
    return None


def fetch_latest_night(day_hist_date: str, base_row: dict | None = None):
    """抓「屬於最新交易日」的夜盤段；水位＝日盤 OI＋夜盤成交淨口。沒有則 None。

    台指期夜盤計入「次一交易日」：10/29 15:00 起的夜盤 = 10/30 交易日的夜盤段。
    所以取 day8 的前一曆日（遇週末再往前），並用 tradeDate 告知前端要標 10/30 而非 10/29。

    2026-10-30 修正記錄：
      ①原版抓 day8-1 是對的，但前端標籤用「起始日」，使用者以為「還停在昨天」。
      ②我一度改成抓「今天 15:00 那場」，它屬於下一個交易日，
        會讓「夜盤段＋日盤段＝合計」的拆帳對不上（使用者原話：夜盤空一千＋日盤空兩千＝三千）。
    """
    day8 = ymd8(day_hist_date)
    if not day8:
        print("WARN night ah: day8 empty, return None")
        return None
    now = datetime.now(TZ)
    old = {}
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8")).get("night") or {}
        except Exception:
            old = {}
    close = night_close_from_snap()
    day_dt = None
    if day8:
        try:
            day_dt = datetime.strptime(day8, "%Y%m%d").date()
        except ValueError:
            day_dt = None
    # 夜盤段屬「次一交易日」，所以抓 day8 的前一個「有夜盤的日曆日」。
    # 2026-11-04 Rumi 審查 F1：原本只驗所屬交易日、沒排除週末與休市日，週一會取到週日：
    # queryDate 用 day8 所以數字是對的，但 row.date=週日 → night_close_from_kline 查不到
    # → close=None → 前端 nightOk 失敗 → 夜盤列消失、A+B=C 破功。
    try:
        from holiday_guard import load_holidays
        _hol = load_holidays()
    except Exception:
        _hol = set()
    cands = []
    if day_dt is not None:
        for _k in range(1, 16):
            d = day_dt - timedelta(days=_k)
            if d.weekday() >= 5:
                continue  # 週六日無夜盤
            if d.strftime("%Y%m%d") in _hol:
                continue  # 休市日無夜盤
            cands.append(d)
    for d in cands:
        d8 = d.strftime("%Y%m%d")
        # 只接受「所屬交易日就是 day8」的場次：AH 局部失敗時不能退回前幾天的夜盤
        # （2026-10-30 Rumi 審查 concern #5：實測只有 10/28 有資料時會回 tradeDate=20261029 的錯場次）
        if next_trade_date8(d8) != day8:
            continue
        slash = d.strftime("%Y/%m/%d")
        # 2026-11-04 修正：期交所 AH 頁的 queryDate 是「夜盤所屬交易日」（＝day8），不是夜盤開始日 d。
        # 實測 queryDate=2026/11/04 才含 11/3 夜盤（25,113／23,835／59,043／59,314／94,298／88,440）；
        # 用 2026/11/03 會拿到 11/2 夜盤（外資 -2,038.5），等於整列錯位一天。
        qdate = datetime.strptime(day8, "%Y%m%d").strftime("%Y/%m/%d")
        try:
            nets = scrape_night_ah(qdate)
        except Exception as e:
            print("WARN night ah", qdate, e)
            nets = None
        if not nets:
            continue
        if abs(nets["foreign"]) + abs(nets["trust"]) + abs(nets["dealer"]) < 1e-9:
            continue
        trade = dict(nets)
        # 夜盤收盤價：進行中的那一場用快照即時價；已結束的場次只用 1 分 K 該段最後一根，
        # 沒有就回 None（不能拿「現在這場」的快照價充當舊場收盤，那是時間倒錯）。
        _ns = datetime.combine(d, datetime.min.time(), TZ) + timedelta(hours=15)
        _live_night = _ns <= now < _ns + timedelta(hours=14)
        nclose = close if (_live_night and close is not None) else night_close_from_kline(d8)
        close_from_snap = False
        if nclose is None:
            nclose = night_close_from_snap_any(d8)
            close_from_snap = nclose is not None
        if nclose is None:
            # Rumi N3：holidays.json 漏列平日休市日時，d 會被當成夜盤起跑日但 K 線查不到收盤，
            # 前端 nightOk 失敗→整列靜默消失。至少留一行 log 可追。
            print("WARN night close missing", d8)
        row = {
            "date": d8,
            "tradeDate": next_trade_date8(d8),
            "session": "night",
            "foreignDelta": trade["foreign"],
            "trustDelta": trade["trust"],
            "dealerDelta": trade["dealer"],
            "retailDelta": trade["retail"],
            "close": nclose,
            "unitNote": "夜盤列＝日盤淨未平倉＋當夜三大法人成交淨口（大台等值估水位）" + ("；收盤價＝快照近似 snapshot-approx" if close_from_snap else ""),
        }
        if base_row:
            # 水位底：沿用傳入的日盤列（與改動前行為一致，本次不動水位模式）
            row["foreign"] = round(float(base_row.get("foreign") or 0) + trade["foreign"], 2)
            row["trust"] = round(float(base_row.get("trust") or 0) + trade["trust"], 2)
            row["dealer"] = round(float(base_row.get("dealer") or 0) + trade["dealer"], 2)
            row["retail"] = round(float(base_row.get("retail") or 0) + trade["retail"], 2)
        else:
            row["foreign"] = trade["foreign"]
            row["trust"] = trade["trust"]
            row["dealer"] = trade["dealer"]
            row["retail"] = trade["retail"]
        return row
    od = ymd8(old.get("date"))
    keep_old = bool(od) and old.get("foreign") is not None
    if keep_old and day_dt:
        try:
            gap = (day_dt - datetime.strptime(od, "%Y%m%d").date()).days
            # 保留「昨日夜盤」（跨日差 ≤1）；最多容許 4 天（連假）
            keep_old = 0 <= gap <= 4
        except ValueError:
            keep_old = False
    if keep_old and day8 and od and next_trade_date8(od) != day8:
        # 舊值所屬交易日不符就不沿用（否則會把上一交易日的夜盤留住）
        keep_old = False
    if keep_old:
        row = dict(old)
        if not row.get("tradeDate"):
            row["tradeDate"] = next_trade_date8(row.get("date"))
        # 只有「舊 night 就是現在正在跑的這一場」才把收盤換成即時價；
        # 否則快照價屬於別場，寫進去就是時間倒錯（Rumi 審查 H1-③）。
        if close is not None and od:
            try:
                _od = datetime.strptime(od, "%Y%m%d").date()
                _ons = datetime.combine(_od, datetime.min.time(), TZ) + timedelta(hours=15)
                if _ons <= now < _ons + timedelta(hours=14):
                    row["close"] = close
            except ValueError:
                pass
        # 舊 night 只有成交淨口：補成水位＋Delta
        if row.get("foreignDelta") is None and base_row:
            trade_f = float(row.get("foreign") or 0)
            trade_t = float(row.get("trust") or 0)
            trade_d = float(row.get("dealer") or 0)
            trade_r = float(row.get("retail") or 0)
            row["foreignDelta"] = trade_f
            row["trustDelta"] = trade_t
            row["dealerDelta"] = trade_d
            row["retailDelta"] = trade_r
            row["foreign"] = round(float(base_row.get("foreign") or 0) + trade_f, 2)
            row["trust"] = round(float(base_row.get("trust") or 0) + trade_t, 2)
            row["dealer"] = round(float(base_row.get("dealer") or 0) + trade_d, 2)
            row["retail"] = round(float(base_row.get("retail") or 0) + trade_r, 2)
            row["unitNote"] = "夜盤列＝日盤淨未平倉＋當夜三大法人成交淨口（大台等值估水位）"
        return row
    return None


def fetch_next_night(day_hist_date: str, base_row: dict | None = None):
    """下一交易日已經開跑（或已結束）的夜盤段。沒有則 None。

    週五 15:00 起的夜盤屬下週一交易日。日盤列還停在週五時，這一段要獨立列在
    最上面，讓讀者看到「下一個交易日已經開始」；它不參與本交易日的 A+B=C 拆帳
    （那是 night 欄位的事）。

    2026-10-31 加：使用者指正——週五晚夜盤就是 11/2（一）的開始，
    表格要能分別看出「前一夜盤段／當日日盤段／當日夜盤段」。
    """
    day8 = ymd8(day_hist_date)
    if not day8:
        return None
    now = datetime.now(TZ)
    try:
        from holiday_guard import load_holidays
        _hol = load_holidays()
    except Exception:
        _hol = set()
    cands = []
    for k in range(0, 16):
        d = now.date() - timedelta(days=k)
        if d.weekday() >= 5:
            continue  # 週六日無夜盤（Rumi F1：原本只排除週日，週六會被誤選）
        if d.strftime("%Y%m%d") in _hol:
            continue  # 休市日無夜盤
        if datetime.combine(d, datetime.min.time(), TZ) + timedelta(hours=15) > now:
            continue
        cands.append(d)
    close = night_close_from_snap()
    for d in cands:
        d8 = d.strftime("%Y%m%d")
        td = next_trade_date8(d8)
        if not td or td <= day8:
            continue  # 屬於已收盤的交易日 → 交給 night 欄位
        try:
            # queryDate 用「夜盤所屬交易日」td，不是夜盤開始日 d（同上修正）
            nets = scrape_night_ah(datetime.strptime(td, "%Y%m%d").strftime("%Y/%m/%d"))
        except Exception as e:
            print("WARN next night ah", d8, e)
            continue
        if not nets:
            continue
        if abs(nets["foreign"]) + abs(nets["trust"]) + abs(nets["dealer"]) < 1e-9:
            continue
        _ns = datetime.combine(d, datetime.min.time(), TZ) + timedelta(hours=15)
        live = _ns <= now < _ns + timedelta(hours=14)
        close_from_snap = False
        nclose = close if (live and close is not None) else night_close_from_kline(d8)
        if nclose is None:
            nclose = night_close_from_snap_any(d8)
            close_from_snap = nclose is not None
        row = {
            "date": d8,
            "tradeDate": td,
            "session": "night",
            "foreignDelta": nets["foreign"],
            "trustDelta": nets["trust"],
            "dealerDelta": nets["dealer"],
            "retailDelta": nets["retail"],
            "close": nclose,
            "unitNote": ("夜盤進行中（未完成）" if live else "上一營業日夜盤段（已收盤）") + ("；收盤價＝快照近似 snapshot-approx" if close_from_snap else ""),
        }
        if base_row:
            row["foreign"] = round(float(base_row.get("foreign") or 0) + nets["foreign"], 2)
            row["trust"] = round(float(base_row.get("trust") or 0) + nets["trust"], 2)
            row["dealer"] = round(float(base_row.get("dealer") or 0) + nets["dealer"], 2)
            row["retail"] = round(float(base_row.get("retail") or 0) + nets["retail"], 2)
        else:
            row["foreign"] = nets["foreign"]
            row["trust"] = nets["trust"]
            row["dealer"] = nets["dealer"]
            row["retail"] = nets["retail"]
        return row
    return None


def update_night_only() -> bool:
    """夜盤時段快路徑：只刷新 night／nextNight 兩列，不重抓整包歷史（每次 2 次期交所請求）。"""
    if not OUT.exists():
        return False
    try:
        payload = json.loads(OUT.read_text(encoding="utf-8"))
    except Exception as e:
        print("WARN night-only read", e)
        return False
    hist = payload.get("history") or []
    if not hist:
        return False
    day0 = hist[0]
    night = fetch_latest_night(day0.get("date"), day0)
    old_night = payload.get("night") or {}
    try:
        next_night = fetch_next_night(day0.get("date"), day0)
    except Exception as e:
        print("WARN night-only next", e)
        next_night = None
    old_next = payload.get("nextNight") or {}
    if next_night is None and old_next:
        # 2026-11-21：上游一時抓不到，不能把已定案的整列洗成 null（前端整列消失、
        # 下一輪才自癒）。只有「舊值仍屬未來交易日」才保留；已過交易日的舊值照樣清掉。
        try:
            _od = ymd8(old_next.get("date"))
            _otd = ymd8(old_next.get("tradeDate"))
            _d0 = ymd8(day0.get("date"))
            if _od and _otd and _d0 and _otd > _d0:
                next_night = old_next
                print("KEEP nextNight", _od, "tradeDate", _otd, "(upstream miss)")
        except Exception as e:
            print("WARN keep nextNight", e)

    def _sig(n):
        n = n or {}
        return tuple(
            n.get(k)
            for k in ("date", "close", "foreign", "trust", "dealer", "retail",
                      "foreignDelta", "trustDelta", "dealerDelta", "retailDelta")
        )

    # 2026-11-06：夜盤時段只走這條快路徑（整包流程不執行），今晨夜盤收盤就永遠
    # 釣不進 history[0].nightClose（前端日盤段漲跌的備援基準）。這裡補做並納入變化判斷。
    nc_changed = False
    try:
        _d0 = ymd8(day0.get("date"))
        _nd = ymd8((night or {}).get("date"))
        if _d0 and _nd and next_trade_date8(_nd) == _d0 and (night or {}).get("close") is not None:
            if day0.get("nightClose") != night.get("close"):
                day0["nightClose"] = night.get("close")
                nc_changed = True
    except Exception as e:
        print("WARN nightClose night-only", e)

    if (not nc_changed) and _sig(night) == _sig(old_night) and _sig(next_night) == _sig(old_next):
        print("SKIP night unchanged", (night or {}).get("date"))
        return True
    payload["night"] = night
    payload["nextNight"] = next_night
    payload["fetchedAt"] = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    OUT.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print("OK night", (night or {}).get("date"), "next", (next_night or {}).get("tradeDate"))
    return True


def main():
    from when import want_uncovered, want_night_only

    # 2026-12-14：先問完整重抓，再問夜盤快路徑。原本夜盤快路徑在前，15:00 後只要
    # 今日日盤列（含「前日水位＋今日成交淨額」暫估列）在檔就被攔走，官網真值上架也
    # 永遠不會覆蓋（實例：12/14 18:15 日盤仍標「估」）。完整路徑本身就會刷新
    # night／nextNight，所以不會漏夜盤；估列拖到窗外時仍由夜盤快路徑接手。
    if not want_uncovered():
        if want_night_only():
            update_night_only()
        else:
            print("SKIP uncovered")
        return

    sources = []
    taifex_rows = []
    try:
        taifex_rows = fetch_taifex_inst_hist(TAIFEX_WIN)
    except Exception as e:
        print("WARN taifex down", e)
    if taifex_rows:
        sources.append("taifex")

    # 大額／PC／VIX：官網主源（不再等 CMoney／玩股）
    large_map = {}
    try:
        large_map = fetch_taifex_large_hist(TAIFEX_WIN)
        if large_map:
            sources.append("taifex_large")
    except Exception as e:
        print("WARN taifex large", e)
    pc_map = {}
    try:
        pc_map = fetch_taifex_pc_map(TAIFEX_WIN)
        if pc_map:
            sources.append("taifex_pc")
    except Exception as e:
        print("WARN taifex pc", e)
    vix_official = {}
    try:
        vix_official = fetch_taifex_vix_map(3)
        if vix_official:
            sources.append("taifex_vix")
    except Exception as e:
        print("WARN taifex vix", e)
    try:
        mis_vix = fetch_mis_vix_last()
        if mis_vix:
            vix_official.update(mis_vix)
            sources.append("taifex_mis_vix")
            print("OK mis vix", mis_vix)
    except Exception as e:
        print("WARN mis vix", e)
    close_map = {}
    try:
        close_map = fetch_taifex_tx_close_map(TAIFEX_WIN)
        if close_map:
            sources.append("taifex_close")
    except Exception as e:
        print("WARN taifex close", e)

    # 備援：玩股只補收盤／大額缺洞；官網齊就不打，省一次外網
    need_wearn = False
    if taifex_rows:
        for d, _ in taifex_rows:
            if d not in close_map or d not in large_map:
                need_wearn = True
                break
    else:
        need_wearn = True
    wearn = []
    if need_wearn:
        try:
            wearn = fetch_wearn_hist(TAIFEX_WIN)
        except Exception as e:
            print("WARN wearn", e)
        if wearn:
            sources.append("wearn")
    wearn_by = {w["date"]: w for w in wearn}

    oa_inst, oa_top, oa_date = [], [], ""
    yh_inst, yh_top, yh_date = [], [], ""
    top, date_pick = [], ""
    # 官網大額已有今日表就不打 OpenAPI／奇摩（省流量／時間）
    latest_inst = taifex_rows[0][0] if taifex_rows else ""
    if latest_inst and large_map.get(latest_inst, {}).get("top"):
        top = large_map[latest_inst]["top"]
        date_pick = latest_inst
    else:
        try:
            oa_inst, oa_top, oa_date = fetch_openapi_tx()
        except Exception as e:
            print("WARN openapi", e)
        try:
            yh_inst, yh_top, yh_date = fetch_yahoo()
        except Exception as e:
            print("WARN yahoo", e)
        oa_ok = inst_has_ls(oa_inst)
        yh_ok = inst_has_ls(yh_inst)
        if oa_ok and (not yh_ok or (oa_date and (not yh_date or oa_date >= yh_date))):
            top, date_pick = oa_top, oa_date
            if oa_top:
                sources.append("openapi")
        else:
            top, date_pick = yh_top, yh_date
            if yh_top:
                sources.append("yahoo")
    yahoo_date = date_pick
    inst = []

    # history 主路：期交所官網 TX+MTX/4+TMF/20；散戶嚴格 −(F+T+D)
    history = []
    if taifex_rows:
        for d, slot in taifex_rows:
            w = wearn_by.get(d) or {}
            lg = large_map.get(d) or {}
            history.append(
                {
                    "date": d,
                    "foreign": slot.get("foreign"),
                    "trust": slot.get("trust"),
                    "dealer": slot.get("dealer"),
                    "retail": slot.get("retail"),
                    "instProds": slot.get("instProds") or [],
                    # 必須寫明確 True/False：merge_history_with_repo 只覆寫非 None，
                    # 寫 None 會讓舊的 oiEst=True 在真值抓到後殘留（審查 #1）
                    "oiEst": bool(slot.get("oiEst")),
                    "top5": lg.get("top5", w.get("top5")),
                    "top10": lg.get("top10", w.get("top10")),
                    "top5Spec": lg.get("top5Spec", w.get("top5Spec")),
                    "top10Spec": lg.get("top10Spec", w.get("top10Spec")),
                    "close": close_map.get(d, w.get("close")),
                    "pc": pc_map.get(d),
                }
            )
    else:
        # 備援：玩股大台 + CMoney 小台 + tmf 微台（散戶仍強制等號）
        tmf_map = load_tmf_by_date()
        cm_map, cm_pc = {}, {}
        try:
            cm_map, cm_pc = cmoney_series()
            if cm_map:
                sources.append("cmoney")
        except Exception as e:
            print("WARN cmoney", e)
        if tmf_map:
            sources.append("tmf")
        for w in wearn:
            d = w["date"]
            c = cm_map.get(d) or {}
            t = tmf_map.get(d) or {}
            lg = large_map.get(d) or {}
            foreign = tx_eq(w["foreign"], c.get("foreignMtx"), t.get("foreign"))
            trust = tx_eq(w["trust"], c.get("trustMtx"), t.get("trust"))
            dealer = tx_eq(w["dealer"], c.get("dealerMtx"), t.get("dealer"))
            history.append(
                {
                    "date": d,
                    "foreign": foreign,
                    "trust": trust,
                    "dealer": dealer,
                    "retail": retail_from_inst(foreign, trust, dealer),
                    "top5": lg.get("top5", w["top5"]),
                    "top10": lg.get("top10", w["top10"]),
                    "top5Spec": lg.get("top5Spec", w["top5Spec"]),
                    "top10Spec": lg.get("top10Spec", w["top10Spec"]),
                    "close": close_map.get(d, w["close"]),
                    "pc": pc_map.get(d, c.get("pc", cm_pc.get(d))),
                }
            )

    # 官網短暫失敗走備援時：不可覆寫 repo 已有的官網法人水位（會出現 -612→-342 這種假跳動）
    if "taifex" not in sources and OUT.exists():
        try:
            old_hist = json.loads(OUT.read_text(encoding="utf-8")).get("history") or []
            old_by = {}
            for rec in old_hist:
                d = ymd8(rec.get("date"))
                if d and rec.get("foreign") is not None:
                    old_by[d] = rec
            keep_n = 0
            for rec in history:
                d = ymd8(rec.get("date"))
                o = old_by.get(d)
                if not o:
                    continue
                for k in (
                    "foreign",
                    "trust",
                    "dealer",
                    "retail",
                    "instProds",
                    "foreignDelta",
                    "trustDelta",
                    "dealerDelta",
                    "retailDelta",
                ):
                    if o.get(k) is not None:
                        rec[k] = o[k]
                keep_n += 1
            if keep_n:
                print("KEEP repo taifex levels", keep_n, "(fallback not overwrite)")
        except Exception as e:
            print("WARN keep repo levels", e)

    # 保險：任何來源組完後都再強制一次等號
    for rec in history:
        rec["retail"] = retail_from_inst(rec.get("foreign"), rec.get("trust"), rec.get("dealer"))

    # 保留 repo 較長 history（雲端無 PG 時不被 20 日窗洗短）
    history = merge_history_with_repo(history, HIST_N)

    # PG 回填：加長歷史／補缺欄（官網值優先）
    pg_inst, pg_large, pg_pc, pg_close = {}, {}, {}, {}
    try:
        pg_inst, pg_large, pg_pc, pg_close = load_pg_chip_maps(HIST_N)
        if pg_inst or pg_large or pg_pc:
            sources.append("pg")
        for d, slot in (pg_large or {}).items():
            if d not in large_map:
                large_map[d] = slot
            else:
                for k in ("top5", "top10", "top5Spec", "top10Spec"):
                    if large_map[d].get(k) is None and slot.get(k) is not None:
                        large_map[d][k] = slot[k]
        for d, v in (pg_pc or {}).items():
            pc_map.setdefault(d, v)
        for d, v in (pg_close or {}).items():
            close_map.setdefault(d, v)
        # 已組出的 history 列若缺大額／PC／收盤，先就地圖補一輪
        for rec in history:
            d = ymd8(rec.get("date"))
            lg = large_map.get(d) or {}
            for k in ("top5", "top10", "top5Spec", "top10Spec"):
                if rec.get(k) is None and lg.get(k) is not None:
                    rec[k] = lg[k]
            if rec.get("pc") is None and d in pc_map:
                rec["pc"] = pc_map[d]
            if rec.get("close") is None and d in close_map:
                rec["close"] = close_map[d]
        history = extend_history_with_pg(history, pg_inst, large_map, pc_map, close_map, HIST_N)
        # 官網法人沒進 sources 時，玩股／CMoney 備援水位可能與 OI 不一致 → PG oi 覆蓋
        if "taifex" not in sources and pg_inst:
            for rec in history:
                d = ymd8(rec.get("date"))
                pi = pg_inst.get(d)
                if not pi:
                    continue
                for k in ("foreign", "trust", "dealer", "retail"):
                    if pi.get(k) is not None:
                        rec[k] = pi[k]
    except Exception as e:
        print("WARN pg extend", e)

    # 期交所「當日未平倉」尚未揭露時，未平倉欄位是空的 → 解析成 0.0。
    # 三法人同時 0 不可能是真值；若照 0 寫進檔，前端「淨進出」會把昨天整批水位
    # 算成今天的平倉量（2026-11-30 14:31 事故：外資顯示 +106,700 口假訊號）。
    # 一律當「未揭露」→ 值設 None，前端顯示「—」，等 15:00 後官網補齊。
    _today8 = datetime.now(TZ).strftime("%Y%m%d")
    for rec in history:
        if (
            _ymd8(rec.get("date")) == _today8
            and float(rec.get("foreign") or 0) == 0.0
            and float(rec.get("trust") or 0) == 0.0
            and float(rec.get("dealer") or 0) == 0.0
        ):
            rec["foreign"] = rec["trust"] = rec["dealer"] = rec["retail"] = None

    for rec in history:
        rec["retail"] = retail_from_inst(rec.get("foreign"), rec.get("trust"), rec.get("dealer"))

    # Δ 用換算後水位重算（口）
    for i, rec in enumerate(history):
        nxt = history[i + 1] if i + 1 < len(history) else None
        if not nxt:
            rec["foreignDelta"] = None
            rec["trustDelta"] = None
            rec["dealerDelta"] = None
            rec["retailDelta"] = None
            continue
        rec["foreignDelta"] = (
            None
            if rec.get("foreign") is None or nxt.get("foreign") is None
            else float(rec["foreign"]) - float(nxt["foreign"])
        )
        rec["trustDelta"] = (
            None
            if rec.get("trust") is None or nxt.get("trust") is None
            else float(rec["trust"]) - float(nxt["trust"])
        )
        rec["dealerDelta"] = (
            None
            if rec.get("dealer") is None or nxt.get("dealer") is None
            else float(rec["dealer"]) - float(nxt["dealer"])
        )
        rec["retailDelta"] = (
            None
            if rec.get("retail") is None or nxt.get("retail") is None
            else float(rec["retail"]) - float(nxt["retail"])
        )

    # 今日卡片／表頭：優先官網最新日
    if history:
        h0 = history[0]
        h0d = _ymd8(h0.get("date"))
        old_top_date = _ymd8(date_pick)
        date = h0d
        date_pick = h0d
        yahoo_date = h0d
        inst = [
            {"name": "外資及陸資", "long": None, "short": None, "net": h0.get("foreign")},
            {"name": "投信", "long": None, "short": None, "net": h0.get("trust")},
            {"name": "自營商", "long": None, "short": None, "net": h0.get("dealer")},
            {
                "name": "三大法人合計",
                "long": None,
                "short": None,
                "net": (
                    None
                    if h0.get("foreign") is None and h0.get("trust") is None and h0.get("dealer") is None
                    else float(h0.get("foreign") or 0)
                    + float(h0.get("trust") or 0)
                    + float(h0.get("dealer") or 0)
                ),
            },
        ]
        # 大額表：優先官網當日；否則保留較新備援
        if large_map.get(h0d, {}).get("top"):
            top = large_map[h0d]["top"]
        elif top and old_top_date and old_top_date < h0d:
            top = []
    else:
        date = _ymd8(yahoo_date or "")

    # Yahoo／OpenAPI 偶發只有人名沒多空：用 history 淨額補
    if history and (not inst or all(r.get("net") is None for r in inst)):
        h0 = history[0]
        inst = [
            {"name": "外資及陸資", "long": None, "short": None, "net": h0.get("foreign")},
            {"name": "投信", "long": None, "short": None, "net": h0.get("trust")},
            {"name": "自營商", "long": None, "short": None, "net": h0.get("dealer")},
            {
                "name": "三大法人合計",
                "long": None,
                "short": None,
                "net": (
                    None
                    if h0.get("foreign") is None and h0.get("trust") is None and h0.get("dealer") is None
                    else float(h0.get("foreign") or 0)
                    + float(h0.get("trust") or 0)
                    + float(h0.get("dealer") or 0)
                ),
            },
        ]
    # today card fields
    top10_net = None
    top10_spec = None
    if top:
        # Yahoo: long-short as net for first two types
        for trow in top:
            net = (trow.get("long") or 0) - (trow.get("short") or 0)
            typ = trow.get("type") or ""
            if "特定" in typ:
                top10_spec = net
            elif top10_net is None:
                top10_net = net
    if history:
        top10_net = history[0].get("top10") if history[0].get("top10") is not None else top10_net
        top10_spec = history[0].get("top10Spec") if history[0].get("top10Spec") is not None else top10_spec

    vix_map = dict(vix_official or {})
    # 本機／舊檔僅補洞，不覆蓋官網
    try:
        local_vix = load_vix_map()
        for d, v in (local_vix or {}).items():
            vix_map.setdefault(d, v)
    except Exception as e:
        print("WARN vix local", e)
    if vix_map and "taifex_vix" not in sources and not vix_official:
        sources.append("vix")
    for rec in history:
        d = ymd8(rec.get("date"))
        if d and d in vix_map:
            rec["vix"] = vix_map[d]
    today_vix = vix_map.get(ymd8(date))
    if today_vix is None and history:
        today_vix = history[0].get("vix")
    today = {
        "date": date,
        "inst": inst,
        "top": top,
        "top10Net": top10_net,
        "top10SpecNet": top10_spec,
        "retailNet": (history[0].get("retail") if history else None),
        "foreignDelta": history[0].get("foreignDelta") if history else None,
        "retailDelta": history[0].get("retailDelta") if history else None,
        "pc": (history[0].get("pc") if history else None) or pc_map.get(ymd8(date)),
        "vix": today_vix,
    }
    if history and today.get("vix") is not None:
        history[0]["vix"] = today["vix"]
    n_vix = sum(1 for r in history[:HIST_N] if r.get("vix") is not None)
    day0 = history[0]["date"] if history else date
    night = None
    try:
        night = fetch_latest_night(day0, history[0] if history else None)
    except Exception as e:
        print("WARN night", e)
    # 完整交易日＝前一夜盤段 + 今日日盤段。night 用來當 B（夜盤段），不能 absorbed 就丟。
    # 只有「所屬交易日比 day0 還早」才算過期：例如 day0 已是 11/2，night 卻還停在屬 10/30 的場次。
    # 2026-10-31 修：原本 day0 >= date+1 就丟，會把 10/29 夜盤（屬 10/30）丟掉，
    # 導致 10/30 那組沒有夜盤段、A+B=C 只剩下 A。
    day0_8 = ymd8(day0)
    nd8 = ymd8(night.get("date")) if night else None
    if day0_8 and nd8:
        _td = next_trade_date8(nd8)
        if _td and _td < day0_8:
            print("DROP stale night", nd8, "tradeDate", _td, "day0", day0_8)
            night = None
    if night:
        sources.append("night_ah")
    next_night = None
    try:
        next_night = fetch_next_night(day0, history[0] if history else None)
    except Exception as e:
        print("WARN next night", e)
    if next_night:
        sources.append("next_night_ah")
    # 寫檔前再併＋拒縮短：雲端日常 SSOT＝repo 長歷史，不靠本機 PG
    history = refuse_history_shrink(history, HIST_N)
    # repo 舊檔會把「同日缺欄」用舊值補回（14:31 那筆 0 就是這樣回填的），
    # 所以併檔後再清一次：今日未揭露 → 值與 delta/cum 全 None，不留假訊號。
    for rec in history:
        if (
            _ymd8(rec.get("date")) == _today8
            and float(rec.get("foreign") or 0) == 0.0
            and float(rec.get("trust") or 0) == 0.0
            and float(rec.get("dealer") or 0) == 0.0
        ):
            for k in (
                "foreign",
                "trust",
                "dealer",
                "retail",
                "foreignDelta",
                "trustDelta",
                "dealerDelta",
                "retailDelta",
                "foreignCum",
                "trustCum",
                "dealerCum",
                "retailCum",
            ):
                rec[k] = None
    # 2026-11-06：前端「今日日盤段」的漲跌基準＝今晨夜盤收盤。但夜盤 15:00 一換段，
    # night 就變成下一交易日的，今晨那段收盤會消失，日盤漲跌會在傍晚前後從 +850 跳回舊口徑。
    # 趁 night 還屬於 day0 時把收盤釘在 history[0].nightClose，前端優先讀它（沒有才退回 night.close）。
    if night and history:
        try:
            _nd8 = ymd8(night.get("date"))
            _ntd8 = next_trade_date8(_nd8) if _nd8 else None
            if _ntd8 and day0_8 and _ntd8 == day0_8 and night.get("close") is not None:
                history[0]["nightClose"] = night.get("close")
            elif history[0].get("nightClose") is None:
                print("INFO nightClose missing day0=%s night=%s" % (day0_8, _nd8))
        except Exception as e:
            print("WARN nightClose", e)
    history = enrich_history_cum(history)
    # enrich 會把 *Cum 重新寫回每一列（含今日），guard2 的清空會被蓋掉；
    # 今日未揭露（三值全 None）時累計也不該有值，這裡在 enrich 之後再清一次。
    for rec in history:
        if (
            _ymd8(rec.get("date")) == _today8
            and rec.get("foreign") is None
            and rec.get("trust") is None
            and rec.get("dealer") is None
        ):
            for k in ("foreignCum", "trustCum", "dealerCum", "retailCum"):
                rec[k] = None
    tx_only = load_pg_tx_only(ymd8(date) or date)
    payload = {
        "fetchedAt": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "date": ymd_slash(date) if len(date) == 8 else date,
        "source": "+".join(sources),
        "unit": "tx_eq",
        "unitNote": "大台等值=TX+MTX/4+TMF/20；散戶=−(F+T+D)；PC/VIX/大額/收盤=期交所官網",
        "txOnly": tx_only,
        "txOnlyNote": "TX 單一商品法人淨未平倉（口），與券商 APP 同口徑",
        "inst": inst,
        "top": top,
        "today": today,
        "history": history[:HIST_N],
        "night": night,
        "nextNight": next_night,
    }

    def _chip_fingerprint(obj):
        h0 = (obj.get("history") or [{}])[0]
        n = obj.get("night") or {}
        keys = (
            "date",
            "foreign",
            "trust",
            "dealer",
            "retail",
            "foreignDelta",
            "trustDelta",
            "dealerDelta",
            "retailDelta",
            "instProds",
            "close",
            "top10",
            "top10Spec",
            "pc",
            "vix",
            "nightClose",
        )
        return {
            "date": obj.get("date"),
            "source": obj.get("source"),
            # 2026-11-15 補：txOnly 是獨立欄位（TX 單一商品口徑），不納入比對的話
            # 舊檔沒這欄位時永遠 SKIP，新欄位就落不了地。
            "txOnly": obj.get("txOnly"),
            "h0": {k: h0.get(k) for k in keys},
            "night": {k: n.get(k) for k in ("date", "foreign", "trust", "dealer", "retail", "foreignDelta", "trustDelta", "dealerDelta", "retailDelta", "close", "unitNote")},
            # 2026-10-31 補：nextNight 是獨立一列，不納入比對的話它變了也不會寫檔
            # 2026-12-01 補：unitNote 一併比對，否則「夜盤進行中（未完成）」標籤會因數值未變而殘留
            "nextNight": {k: (obj.get("nextNight") or {}).get(k) for k in ("date", "tradeDate", "close", "foreignDelta", "trustDelta", "dealerDelta", "retailDelta", "unitNote")},
        }

    if OUT.exists():
        try:
            old_payload = json.loads(OUT.read_text(encoding="utf-8"))
            if _chip_fingerprint(old_payload) == _chip_fingerprint(payload):
                print("SKIP uncovered unchanged", payload.get("date"), "night", (night or {}).get("date"))
                return
        except Exception as e:
            print("WARN compare old uncovered", e)

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    print(
        "OK inst",
        len(inst),
        "top",
        len(top),
        "hist",
        len(payload["history"]),
        "vix",
        n_vix,
        "date",
        payload["date"],
        "night",
        (night or {}).get("date"),
        "src",
        payload["source"],
    )


if __name__ == "__main__":
    main()
