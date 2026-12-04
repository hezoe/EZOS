#!/usr/bin/env python3
"""pvcount — ezoe.net(さくら)のページの閲覧数を数える小さなサービス(2026-11-19)。

ページの pv.js が stats.ezoe.net/pv へ「ページの場所」と「外から来たときの参照元のホスト名」だけを送る。
数えるのは日ごと(JST)・ページごとの閲覧数と人数、参照元のホスト名ごとの件数だけ。
- IP・User-Agent・Cookie は保存しない。人数は「その日だけの使い捨ての鍵 + IP + User-Agent」のハッシュで
  メモリ上で見分け、日が変わると鍵ごと捨てる(後から個人をたどれない)。再起動するとその日の人数は数え直しになる。
- ロボット(User-Agent に bot/crawl/spider 等)・ezoe.net 以外の Origin・形の正しくない場所は数えない。
- 集計は STATE(既定 /var/lib/pvcount/stats.json)に 1 分ごとに書く。GET /stats(表)・/stats.json は
  Caddy で管理 VPN からだけ届くようにする(stats.caddy)。

環境変数: PV_BIND(既定 127.0.0.1,172.17.0.1)・PV_PORT(3105)・PV_STATE・PV_ORIGINS・PV_KEEP_DAYS(400)
"""
import hashlib
import html
import json
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BIND = [a.strip() for a in os.environ.get("PV_BIND", "127.0.0.1,172.17.0.1").split(",") if a.strip()]
PORT = int(os.environ.get("PV_PORT", "3105"))
STATE = os.environ.get("PV_STATE", "/var/lib/pvcount/stats.json")
SEC = os.environ.get("PV_SEC", "/var/lib/pvcount-sec/security.json")   # 攻撃の遮断の集計(pvcount-sec-export が書く・読むだけ)
ORIGINS = set(os.environ.get("PV_ORIGINS", "https://ezoe.net https://www.ezoe.net").split())
KEEP_DAYS = int(os.environ.get("PV_KEEP_DAYS", "400"))

PATH_RE = re.compile(r"^/[A-Za-z0-9._~%/\-]{0,200}$")
HOST_RE = re.compile(r"^[a-z0-9.\-]{1,100}$")
BOT_RE = re.compile(r"bot|crawl|spider|slurp|headless|preview|lighthouse|facebookexternalhit|curl|wget|python", re.I)
MAX_PAGES_PER_DAY = 2000      # 場所の種類の上限(ごみの送り付けでメモリが膨らまないように)
MAX_REFS_PER_DAY = 500
MAX_PER_VISITOR_HOUR = 120    # 1 人(その日の鍵)あたり 1 時間の上限

JST = 9 * 3600
lock = threading.Lock()
stats = {"days": {}}
dirty = False
today = {"day": None, "salt": b"", "visitors": set(), "page_visitors": {}, "rate": {}}


def jst_day(t=None):
    return time.strftime("%Y-%m-%d", time.gmtime((t or time.time()) + JST))


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def load():
    global stats
    try:
        with open(STATE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d.get("days"), dict):
            stats = d
    except (OSError, ValueError):
        pass


def save():
    global dirty
    with lock:
        if not dirty:
            return
        days = sorted(stats["days"])
        for old in days[:-KEEP_DAYS]:
            del stats["days"][old]
        data = json.dumps(stats, ensure_ascii=False, separators=(",", ":"))
        dirty = False
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(data)
    os.replace(tmp, STATE)


def saver():
    while True:
        time.sleep(60)
        try:
            save()
        except OSError as e:
            log(f"save failed: {e}")


def norm_path(p):
    p = p.split("?", 1)[0].split("#", 1)[0]
    if not PATH_RE.match(p) or ".." in p:
        return None
    if p.endswith("/index.html"):
        p = p[: -len("index.html")]
    return p


def count(path, ref, ip, ua):
    global dirty
    day = jst_day()
    with lock:
        if today["day"] != day:   # 日が変わったら鍵と見分けの記憶を捨てる
            today.update(day=day, salt=secrets.token_bytes(32), visitors=set(), page_visitors={}, rate={})
        v = hashlib.sha256(today["salt"] + ip.encode() + b"\0" + ua.encode()).digest()[:12]
        hour = int(time.time() // 3600)
        r = today["rate"].get(v)
        if r and r[0] == hour and r[1] >= MAX_PER_VISITOR_HOUR:
            return
        today["rate"][v] = (hour, (r[1] + 1) if r and r[0] == hour else 1)
        d = stats["days"].setdefault(day, {"views": 0, "visitors": 0, "pages": {}, "refs": {}})
        pg = d["pages"].get(path)
        if pg is None:
            if len(d["pages"]) >= MAX_PAGES_PER_DAY:
                return
            pg = d["pages"][path] = [0, 0]
        d["views"] += 1
        pg[0] += 1
        if v not in today["visitors"]:
            today["visitors"].add(v)
            d["visitors"] += 1
        pv = today["page_visitors"].setdefault(path, set())
        if v not in pv:
            pv.add(v)
            pg[1] += 1
        if ref and (ref in d["refs"] or len(d["refs"]) < MAX_REFS_PER_DAY):
            d["refs"][ref] = d["refs"].get(ref, 0) + 1
        dirty = True


def load_sec():
    """セキュリティの集計(pvcount-sec-export が 15 分ごとに書く)。無ければ None。"""
    try:
        with open(SEC, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def last30_days():
    """今日(JST)までの 30 日分の日付の並び(古い → 新しい)。"""
    now = time.time()
    return [time.strftime("%Y-%m-%d", time.gmtime(now + 9 * 3600 - i * 86400)) for i in range(29, -1, -1)]


def svg_days(series, color, color2=None, labels=("閲覧", "人数"), w=680, h=140):
    """日ごとの棒グラフ(SVG・JS なし)。series=[(日, 値, 値2|None)] 古い→新しい。値2 は濃い内側の棒。"""
    e = html.escape
    mx = max([v for _, v, _ in series] + [1])
    n = max(len(series), 1)
    ml, mb, mt = 36, 18, 8
    cw = (w - ml - 6) / n
    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" style="max-width:{w}px;display:block" role="img">']
    parts.append(f'<line x1="{ml}" y1="{h - mb}" x2="{w - 4}" y2="{h - mb}" stroke="#ccc"/>')
    parts.append(f'<text x="{ml - 4}" y="{mt + 8}" text-anchor="end" font-size="10" fill="#888">{mx}</text>')
    parts.append(f'<text x="{ml - 4}" y="{h - mb}" text-anchor="end" font-size="10" fill="#888">0</text>')
    step = max(1, n // 6)
    for i, (day, v, v2) in enumerate(series):
        x = ml + i * cw
        bh = (h - mt - mb) * v / mx
        tip = f"{day} {labels[0]} {v}" + (f"・{labels[1]} {v2}" if v2 is not None else "")
        parts.append(f'<rect x="{x:.1f}" y="{h - mb - bh:.1f}" width="{max(cw - 2, 1):.1f}" height="{max(bh, 0):.1f}" fill="{color}">'
                     f'<title>{e(tip)}</title></rect>')
        if v2:
            bh2 = (h - mt - mb) * min(v2, v) / mx
            parts.append(f'<rect x="{x:.1f}" y="{h - mb - bh2:.1f}" width="{max(cw - 2, 1):.1f}" height="{max(bh2, 0):.1f}" fill="{color2}" pointer-events="none"/>')
        if i % step == 0:
            parts.append(f'<text x="{x + cw / 2:.1f}" y="{h - 5}" text-anchor="middle" font-size="9" fill="#888">{e(day[5:].replace("-", "/"))}</text>')
    parts.append('</svg>')
    return "".join(parts)


def bar_table(head, items, color):
    """表+横棒(インラインスタイルの div・JS なし)。items=[(名前, 値, 追記)]。"""
    e = html.escape
    mx = max([v for _, v, _ in items] + [1])
    rows = "".join(
        f'<tr><td>{e(p)}</td><td>{v}</td><td>{e(str(x))}</td>'
        f'<td class="b"><div style="background:{color};width:{100 * v / mx:.0f}%">&nbsp;</div></td></tr>'
        for p, v, x in items)
    return f'<table><tr><th>{head[0]}</th><th>{head[1]}</th><th>{head[2]}</th><th class="b"></th></tr>{rows}</table>'


def stats_html():
    with lock:
        by_day = {k: v for k, v in stats["days"].items()}
    days30 = last30_days()
    series = [(d, by_day.get(d, {}).get("views", 0), by_day.get(d, {}).get("visitors", 0)) for d in days30]
    pages, refs = {}, {}
    for d in days30:
        dd = by_day.get(d)
        if not dd:
            continue
        for p, (vw, vs) in dd["pages"].items():
            a = pages.setdefault(p, [0, 0])
            a[0] += vw
            a[1] += vs
        for hh, n in dd["refs"].items():
            refs[hh] = refs.get(hh, 0) + n
    e = html.escape
    tv = sum(v for _, v, _ in series)
    tu = sum(u for _, _, u in series)
    today = series[-1] if series else ("", 0, 0)
    top_p = [(p, a[0], f"{a[1]} 人") for p, a in sorted(pages.items(), key=lambda x: -x[1][0])[:25]]
    top_r = [(hh, n, "") for hh, n in sorted(refs.items(), key=lambda x: -x[1])[:15]]
    rows_d = "".join(f"<tr><td>{e(d)}</td><td>{v}</td><td>{u}</td></tr>" for d, v, u in reversed(series) if v)

    # セキュリティ(攻撃の自動遮断)。pvcount-sec-export の集計を読むだけ
    sec = load_sec()
    if sec:
        sb = sec.get("daysBans", {})
        sec_series = [(d, int(sb.get(d, 0)), None) for d in days30]
        sec_total = sum(v for _, v, _ in sec_series)
        reasons = [(r, int(n), "") for r, n in sorted((sec.get("reasons") or {}).items(), key=lambda x: -x[1])[:10]]
        recent = "".join(f"<tr><td>{e(x.get('day', ''))}</td><td>{e(x.get('ip', ''))}</td><td>{e(x.get('reason', ''))}</td></tr>"
                         for x in (sec.get("recent") or [])[:12])
        age_min = int((time.time() - sec.get("updated", 0)) / 60)
        sec_html = (
            f"<p>いま遮断中 <b>{int(sec.get('active', 0))}</b> 件・直近 30 日の自動遮断 <b>{sec_total}</b> 件"
            f"(集計 {age_min} 分前)。遮断 1 件=同じ相手からの弱点探しなどがしきい値を超えて自動遮断された数で、"
            f"攻撃の試み自体はこれより多い(出どころ secguard)。</p>"
            + svg_days(sec_series, "#fca5a5", labels=("遮断",))
            + "<h3>理由の内訳(60 日)</h3>" + bar_table(("理由", "件数", ""), reasons, "#fca5a5")
            + f"<h3>最近の遮断</h3><table><tr><th>日</th><th>IP</th><th>理由</th></tr>{recent}</table>")
    else:
        sec_html = "<p>集計の準備中です(pvcount-sec-export がまだ書き出していません)。</p>"

    return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ezoe.net 閲覧数</title><style>body{{font-family:sans-serif;margin:16px;color:#111;background:#fff;max-width:760px}}
table{{border-collapse:collapse;margin:0 0 20px;width:100%}}td,th{{border:1px solid #ccc;padding:3px 8px;text-align:right;font-size:13px}}
td:first-child,th:first-child{{text-align:left;word-break:break-all}}h2{{font-size:1.15em;margin:28px 0 6px;border-bottom:2px solid #e5e7eb}}
h3{{font-size:1em;margin:14px 0 4px}}p{{color:#555;font-size:13px}}svg{{margin:4px 0 8px}}
td.b,th.b{{width:34%;padding:3px 4px}}td.b div{{height:11px;border-radius:2px;min-width:1px}}</style></head><body>
<h1>ezoe.net 閲覧数</h1>
<p>直近 30 日(JST): 閲覧 <b>{tv}</b> 回・のべ <b>{tu}</b> 人。今日は {today[1]} 回・{today[2]} 人。
人数は日ごとの見分け(IP・Cookie は保存しない)。ロボットは除く。棒にポインタで日ごとの値。</p>
<h2>日ごとの閲覧(30 日)</h2><p>薄い棒=閲覧回数・濃い棒=人数</p>
{svg_days(series, "#bfdbfe", "#2563eb")}
<h2>ページごと(30 日)</h2>{bar_table(("ページ", "閲覧", "人数"), top_p, "#93c5fd")}
<h2>外からの参照元(30 日)</h2>{bar_table(("ホスト名", "件数", ""), top_r, "#a7f3d0")}
<h2>セキュリティ(攻撃の自動遮断)</h2>{sec_html}
<h2>日ごとの表</h2><table><tr><th>日</th><th>閲覧</th><th>人数</th></tr>{rows_d}</table>
</body></html>"""


class H(BaseHTTPRequestHandler):
    server_version = "pvcount"
    sys_version = ""

    def log_message(self, *a):
        pass

    def send(self, code, body=b"", ctype=None, extra=()):
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        if ctype:
            self.send_header("Content-Type", ctype)
        for k, v in extra:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def do_POST(self):
        origin = self.headers.get("Origin", "")
        cors = (("Access-Control-Allow-Origin", origin), ("Vary", "Origin")) if origin in ORIGINS else ()
        if self.path != "/pv":
            return self.send(404)
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if not 0 < n <= 512:
            return self.send(400, extra=cors)
        raw = self.rfile.read(n)
        if origin not in ORIGINS:
            return self.send(204)   # 数えないが、送り主には理由を返さない
        ua = self.headers.get("User-Agent", "")
        if not ua or BOT_RE.search(ua):
            return self.send(204, extra=cors)
        try:
            d = json.loads(raw.decode("utf-8"))
            path = norm_path(str(d.get("p", "")))
            ref = str(d.get("r", "")).lower()[:100]
        except (ValueError, UnicodeDecodeError, AttributeError):
            return self.send(400, extra=cors)
        if not path:
            return self.send(400, extra=cors)
        if ref and (not HOST_RE.match(ref) or ref in ("ezoe.net", "www.ezoe.net")):
            ref = ""
        # Caddy は外から来た X-Forwarded-For を捨てて送信元を入れ直す。直接つないだ時(手元の試験)は接続元
        ip = (self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()) or self.client_address[0]
        count(path, ref, ip, ua)
        self.send(204, extra=cors)

    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        if self.path == "/pv" and origin in ORIGINS:
            return self.send(204, extra=(("Access-Control-Allow-Origin", origin), ("Vary", "Origin"),
                                         ("Access-Control-Allow-Methods", "POST"),
                                         ("Access-Control-Allow-Headers", "Content-Type"),
                                         ("Access-Control-Max-Age", "86400")))
        self.send(404)

    def do_GET(self):
        if self.path == "/stats":
            return self.send(200, stats_html().encode(), "text/html; charset=utf-8")
        if self.path == "/stats.json":
            with lock:
                body = json.dumps(stats, ensure_ascii=False).encode()
            return self.send(200, body, "application/json; charset=utf-8")
        if self.path == "/healthz":
            return self.send(200, b"ok\n", "text/plain")
        self.send(404)

    do_HEAD = do_GET


def serve(addr):
    """docker0(172.17.0.1)は起動直後に無いことがあるので、現れるまで待ち直す"""
    while True:
        try:
            srv = ThreadingHTTPServer((addr, PORT), H)
            srv.daemon_threads = True
            log(f"listening {addr}:{PORT}")
            srv.serve_forever()
        except OSError as e:
            log(f"bind {addr}:{PORT} failed ({e}); retry in 10s")
            time.sleep(10)


def main():
    load()
    threading.Thread(target=saver, daemon=True).start()
    for a in BIND[1:]:
        threading.Thread(target=serve, args=(a,), daemon=True).start()
    try:
        serve(BIND[0])
    finally:
        save()


if __name__ == "__main__":
    import signal
    signal.signal(signal.SIGTERM, lambda *a: (save(), sys.exit(0)))
    main()
