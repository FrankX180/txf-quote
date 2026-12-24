# Deploy worker/yahoo-quote.js + bind D1 database txf-imb
# 可本機跑，也可由 GitHub Actions 跑（雲端部署，不需任何本機檔案）：
#   憑證優先序＝環境變數 CLOUDFLARE_API_TOKEN（Bearer）→ CLOUDFLARE_API_KEY（X-Auth-Key）→ 本機 secrets 檔。
#   CI 一律用 scoped API Token（repo secret CLOUDFLARE_API_TOKEN），不再用 Global API Key。
#   WORKER 走相對路徑（不綁任何一台機器）。
from pathlib import Path
import json
import os
import uuid
import urllib.request
import urllib.error

SECRETS = Path(
    os.environ.get("CF_SECRETS_FILE")
    or r"E:\_PluginTools\Memory\secrets\LLM_API_KEY.MD"
)
WORKER = Path(__file__).resolve().parents[1] / "worker" / "yahoo-quote.js"
AID = "a623d11cc8b419579d99db54c35b8d79"
ZID_1985 = "39099a55a79cb78d956a71bba62dcf1c"
ZID_BLOK = "6cfbdac4f878e0a2a442a0db39f59407"
ZID = ZID_BLOK
NAME = "txf-yahoo"
DB_NAME = "txf-imb"


CF_MODE = "key"  # "key" = Global API Key（X-Auth-Email＋X-Auth-Key）；"token" = API Token（Bearer）


def _secret_lookup(names):
    """在 secrets 檔找指定鍵。支援三種寫法：KEY=VALUE／| KEY | VALUE |／鍵名單獨一行下一行是值。
    先掃 KEY=VALUE 全檔（最不易截斷），再掃表格，最後才是單獨一行。"""
    if not SECRETS.exists():
        return None, None
    lines = SECRETS.read_text(encoding="utf-8", errors="replace").splitlines()
    wants = [n.upper() for n in names]
    for want in wants:
        for line in lines:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            for sep in ("=", ":"):
                if sep not in s:
                    continue
                k, v = s.split(sep, 1)
                if k.strip().strip("*`- ").strip().upper() == want and v.strip():
                    val = v.strip().strip("`").strip()
                    if val and not val.startswith("|"):
                        return want, val
    for want in wants:
        for line in lines:
            s = line.strip()
            if not s.startswith("|"):
                continue
            cells = [c.strip().strip("`").strip() for c in s.strip("|").split("|")]
            if len(cells) >= 2 and cells[0].upper() == want and cells[1]:
                return want, cells[1]
    for want in wants:
        for i, line in enumerate(lines):
            s = line.strip()
            if s.strip("*`- ").strip().upper() != want:
                continue
            if i + 1 < len(lines):
                nxt = lines[i + 1].strip()
                if nxt and not nxt.startswith("#"):
                    return want, nxt.strip("`").strip()
    return None, None


def cf_email():
    """只有 Global API Key 模式需要；不寫死在公開 repo。"""
    v = (os.environ.get("CLOUDFLARE_EMAIL") or "").strip() or _secret_lookup(["CLOUDFLARE_EMAIL", "CLOUDFLARE EMAIL"])[1]
    if not v:
        raise SystemExit("Global API Key needs CLOUDFLARE_EMAIL (env var or secrets file)")
    return v


def cf_key():
    global CF_MODE
    # scoped token 優先：CI 一律只給 CLOUDFLARE_API_TOKEN，不給 Global Key
    tok = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if tok:
        CF_MODE = "token"
        return tok
    key = (
        os.environ.get("CLOUDFLARE_API_KEY")
        or os.environ.get("CF_API_KEY")
        or ""
    ).strip()
    if key:
        CF_MODE = "key"
        return key
    name, val = _secret_lookup([
        "CLOUDFLARE_API_KEY", "CLOUDFLARE API KEY", "CLOUDFLARE_API_TOKEN",
    ])
    if val:
        CF_MODE = "token" if "TOKEN" in (name or "") else "key"
        return val
    raise SystemExit(
        "no CF key (set CLOUDFLARE_API_KEY env var, or provide a local secrets file)"
    )


def call(method, url, data=None, headers=None, raw=None):
    key = cf_key()
    if CF_MODE == "token":
        h = {"Authorization": "Bearer " + key}
    else:
        h = {"X-Auth-Email": cf_email(), "X-Auth-Key": key}
    if headers:
        h.update(headers)
    body = raw
    if data is not None:
        h["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        print("HTTP", e.code, method, url.split("/v4/")[-1][:90], txt[:500])
        try:
            return json.loads(txt)
        except Exception:
            return None


def ensure_d1():
    listed = call(
        "GET", f"https://api.cloudflare.com/client/v4/accounts/{AID}/d1/database"
    )
    if listed and listed.get("success"):
        for db in listed.get("result") or []:
            if db.get("name") == DB_NAME:
                print("d1 exists", db.get("uuid"), db.get("name"))
                return db.get("uuid")
    created = call(
        "POST",
        f"https://api.cloudflare.com/client/v4/accounts/{AID}/d1/database",
        {"name": DB_NAME},
    )
    print("create d1", created and created.get("success"), (created or {}).get("errors"))
    if created and created.get("success"):
        return (created.get("result") or {}).get("uuid")
    return None


def multipart_put(url, metadata, filename, script):
    boundary = "----" + uuid.uuid4().hex
    parts = []

    def add(name, content, ctype, fname=None):
        disp = 'form-data; name="%s"' % name
        if fname:
            disp += '; filename="%s"' % fname
        chunk = (
            "--%s\r\nContent-Disposition: %s\r\nContent-Type: %s\r\n\r\n"
            % (boundary, disp, ctype)
        ).encode() + content + b"\r\n"
        parts.append(chunk)

    add("metadata", json.dumps(metadata).encode(), "application/json")
    add(filename, script, "application/javascript+module", filename)
    body = b"".join(parts) + ("--%s--\r\n" % boundary).encode()
    return call(
        "PUT",
        url,
        raw=body,
        headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
    )


def main():
    db_id = ensure_d1()
    if not db_id:
        raise SystemExit("no d1 uuid")
    script = WORKER.read_bytes()
    meta = {
        "main_module": "yahoo-quote.js",
        "compatibility_date": "2026-08-13",
        "usage_model": "standard",
        "cache_options": {"enabled": True, "cross_version_cache": True},
        "bindings": [
            {
                "type": "d1",
                "name": "IMB_DB",
                "id": db_id,
            }
        ],
    }
    up = multipart_put(
        f"https://api.cloudflare.com/client/v4/accounts/{AID}/workers/scripts/{NAME}",
        meta,
        "yahoo-quote.js",
        script,
    )
    print("upload", up and up.get("success"), (up or {}).get("errors"))
    if not (up and up.get("success")):
        raise SystemExit(1)
    sub = call(
        "POST",
        f"https://api.cloudflare.com/client/v4/accounts/{AID}/workers/scripts/{NAME}/subdomain",
        {"enabled": True},
    )
    print("workers_dev", sub and sub.get("success"))
    # 單網域綁定：主網域 wtx.blok.trading（舊別名 wtx.19850926.xyz 已於 2026-10-20 下線）
    for hid, zid in [("wtx.blok.trading", ZID_BLOK)]:
        dom = call(
            "PUT",
            f"https://api.cloudflare.com/client/v4/accounts/{AID}/workers/domains",
            {
                "environment": "production" if zid == ZID_BLOK else "",
                "hostname": hid,
                "service": NAME,
                "zone_id": zid,
            },
        )
        print(
            f"domain {hid}",
            dom and dom.get("success"),
            (dom or {}).get("errors") or (dom or {}).get("result"),
        )
        # 綁定失敗卻繼續往下，結果是部署「成功」但自訂網域沒生效（S04#1）
        if not (dom and dom.get("success")):
            raise SystemExit("domain binding failed: %s" % hid)
    print("OK d1", db_id)
    # Cron：每分鐘自打（CF 最短 1 分；真 5 秒另用本機守護）
    sched = call(
        "PUT",
        f"https://api.cloudflare.com/client/v4/accounts/{AID}/workers/scripts/{NAME}/schedules",
        [{"cron": "* * * * *"}],
    )
    cron_ok = bool(sched and sched.get("success"))
    print("cron", cron_ok, (sched or {}).get("errors") or (sched or {}).get("result"))
    # cron 沒設上＝Worker 的排程全部停擺，但 deploy 看起來是成功的（S04#1）
    if not cron_ok:
        raise SystemExit("cron schedule not applied")


if __name__ == "__main__":
    main()
