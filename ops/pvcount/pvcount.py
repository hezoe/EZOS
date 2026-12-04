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
SITES = os.environ.get("PV_SITES", "/var/lib/pvcount-sec/sites.json")  # 公開サイトごとの集計(同上)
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


def load_json_opt(path):
    """pvcount-sec-export が 15 分ごとに書く集計。無ければ None。"""
    try:
        with open(path, encoding="utf-8") as f:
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


WD_JA = ["月", "火", "水", "木", "金", "土", "日"]


def svg_cats(items, color, w=680, h=150):
    """分類ごとの棒グラフ(SVG・JS なし)。items=[(ラベル, 値)]。棒の上に数字、下にラベル。"""
    e = html.escape
    vals = [v for _, v in items]
    mx = max(vals + [1])
    n = max(len(items), 1)
    ml, mb, mt = 8, 18, 16
    cw = (w - ml - 6) / n
    dec = mx < 20   # 値が小さいときは小数1桁で
    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" style="max-width:{w}px;display:block" role="img">',
             f'<line x1="{ml}" y1="{h - mb}" x2="{w - 4}" y2="{h - mb}" stroke="#ccc"/>']
    for i, (lab, v) in enumerate(items):
        x = ml + i * cw
        bh = (h - mt - mb) * v / mx
        num = f"{v:,.1f}" if dec else f"{round(v):,}"
        parts.append(f'<rect x="{x:.1f}" y="{h - mb - bh:.1f}" width="{max(cw - 3, 1):.1f}" height="{max(bh, 0):.1f}" fill="{color}">'
                     f'<title>{e(str(lab))}: {v:,.1f}</title></rect>')
        parts.append(f'<text x="{x + cw / 2:.1f}" y="{h - mb - bh - 3:.1f}" text-anchor="middle" font-size="8.5" fill="#345">{e(num)}</text>')
        parts.append(f'<text x="{x + cw / 2:.1f}" y="{h - 5}" text-anchor="middle" font-size="9" fill="#888">{e(str(lab))}</text>')
    parts.append('</svg>')
    return "".join(parts)


def wd_mo_items(day_totals, today):
    """{日: 件数} → (曜日ごとの平均 items, 月ごとの合計 items)。今日(途中の日)は平均から除く。"""
    full = {d: v for d, v in day_totals.items() if d != today} or dict(day_totals)
    wsum, wcnt = [0.0] * 7, [0] * 7
    for d, v in full.items():
        try:
            wd = time.strptime(d, "%Y-%m-%d").tm_wday
        except ValueError:
            continue
        wsum[wd] += v
        wcnt[wd] += 1
    wd_items = [(WD_JA[i], (wsum[i] / wcnt[i]) if wcnt[i] else 0) for i in range(7)]
    mo = {}
    for d, v in day_totals.items():
        mo[d[:7]] = mo.get(d[:7], 0) + v
    mo_items = [(m[2:].replace("-", "/"), n) for m, n in sorted(mo.items())[-12:]]
    return wd_items, mo_items


def bar_table(head, items, color):
    """表+横棒(インラインスタイルの div・JS なし)。items=[(名前, 値, 追記)]。"""
    e = html.escape
    mx = max([v for _, v, _ in items] + [1])
    rows = "".join(
        f'<tr><td>{e(p)}</td><td>{v}</td><td>{e(str(x))}</td>'
        f'<td class="b"><div style="background:{color};width:{100 * v / mx:.0f}%">&nbsp;</div></td></tr>'
        for p, v, x in items)
    return f'<table><tr><th>{head[0]}</th><th>{head[1]}</th><th>{head[2]}</th><th class="b"></th></tr>{rows}</table>'


def hour_avg_items(days, today):
    """{日:{"h":[24]}} → 時台ごとの平均。途中の今日は除く(初日だけなら今日のみ)。(items, 完全な日の数)"""
    full = {d: v for d, v in days.items() if d != today}
    src = full or days
    nd = max(len(src), 1)
    hours = [0.0] * 24
    for v in src.values():
        hh = v.get("h") or []
        for i in range(min(24, len(hh))):
            hours[i] += hh[i]
    return [(str(i), hours[i] / nd) for i in range(24)], len(full)


PAGE_CSS = (
    "body{font-family:sans-serif;margin:16px;color:#111;background:#fff;max-width:760px}"
    "table{border-collapse:collapse;margin:0 0 20px;width:100%}"
    "td,th{border:1px solid #ccc;padding:3px 8px;text-align:right;font-size:13px}"
    "td:first-child,th:first-child{text-align:left;word-break:break-all}"
    "h1{font-size:1.5em}h1 small{font-size:.6em;color:#888;font-weight:400}"
    "h2{font-size:1.15em;margin:28px 0 6px;border-bottom:2px solid #e5e7eb}"
    "h3{font-size:1em;margin:14px 0 4px}p{color:#555;font-size:13px}svg{margin:4px 0 8px}"
    "td.b,th.b{width:34%;padding:3px 4px}td.b div{height:11px;border-radius:2px;min-width:1px}"
    "a{color:#1d4ed8}.crumb{font-size:13px;margin:0 0 8px}")


def page_shell(title, body):
    e = html.escape
    return (f'<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(title)}</title><style>{PAGE_CSS}</style></head><body>{body}</body></html>')


LV_JA = {"ok": ("正常", "#16a34a"), "warn": ("注意", "#d97706"), "crit": ("異常", "#dc2626")}
CRUMB = '<p class="crumb"><a href="/stats">&#8592; サイトの一覧へ</a></p>'


def page_list():
    """トップ: 公開サイトの一覧だけ。サイト名で各サイトのページへ。"""
    e = html.escape
    days30 = last30_days()
    with lock:
        by_day = dict(stats["days"])
    today_v = by_day.get(days30[-1], {}).get("views", 0)
    today_u = by_day.get(days30[-1], {}).get("visitors", 0)
    si = load_json_opt(SITES)
    rows = []
    note = "サイト別の集計は準備中です。"
    if si and si.get("sites"):
        for s in si["sites"]:
            lv, col = LV_JA.get(s.get("level"), ("不明", "#888"))
            ph = s.get("perHour") or []
            mxh = max(ph + [1])
            mini = "".join(f'<rect x="{i * 5}" y="{(20 - 18 * v / mxh):.1f}" width="4" height="{(18 * v / mxh):.1f}" fill="#93c5fd">'
                           f'<title>{23 - i} 時間前 {v} 件</title></rect>' for i, v in enumerate(ph))
            ms = s.get("ms")
            sid = s.get("id", "")
            rows.append((s.get("total24h", 0),
                         f'<tr><td><a href="/stats/site/{e(sid)}">{e(s.get("name", ""))}</a><br><small style="color:#888">{e(s.get("host", ""))}</small></td>'
                         f'<td style="color:{col};font-weight:700">{lv}</td>'
                         f'<td>{s.get("total24h", 0)}</td><td>{s.get("visitors24h", 0)}</td>'
                         f'<td>{s.get("err5xx24h", 0)} / {s.get("err4xx24h", 0)}</td><td>{ms if ms is not None else "–"}</td>'
                         f'<td><svg viewBox="0 0 120 21" width="120" height="21">{mini}</svg></td></tr>'))
        note = f'集計 {int((time.time() - si.get("updated", 0)) / 60)} 分前。'
    g14 = [(d, by_day.get(d, {}).get("views", 0)) for d in days30[-14:]]
    gmx = max([v for _, v in g14] + [1])
    gmini = "".join(f'<rect x="{i * 8.5}" y="{(20 - 18 * v / gmx):.1f}" width="7" height="{(18 * v / gmx):.1f}" fill="#fcd34d">'
                    f'<title>{e(d)} {v} 件</title></rect>' for i, (d, v) in enumerate(g14))
    rows.append((today_v,
                 f'<tr><td><a href="/stats/site/glider">ezoe.net/glider</a><br><small style="color:#888">ezoe.net(ページの pv.js 計測)</small></td>'
                 f'<td style="color:#888">—</td>'
                 f'<td>{today_v}<small style="color:#888">(今日)</small></td><td>{today_u}</td>'
                 f'<td>–</td><td>–</td>'
                 f'<td><svg viewBox="0 0 120 21" width="120" height="21">{gmini}</svg></td></tr>'))
    rows.sort(key=lambda x: -x[0])
    body = ('<h1>サイトの利用状況</h1>'
            f'<p>どのサイトも入口(Caddy)の記録からの集計(ロボットや API 呼び出しも含む)。{e(note)} '
            '右端は直近 24 時間の 1 時間ごとの件数(glider は直近 14 日の日ごと)。'
            '<b>サイト名を押すと、そのサイトの詳しいページ</b>(期間ごと・ページごと・攻撃の数)が開きます。</p>'
            '<table><tr><th>サイト</th><th>状態</th><th>24h 件数</th><th>人数</th><th>5xx / 4xx</th><th>応答 ms</th><th>24h の推移</th></tr>'
            + "".join(h for _, h in rows) + "</table>"
            '<p><a href="/stats/security">&#128737; セキュリティ(攻撃の自動遮断)の全体の集計を見る &#8594;</a></p>')
    return page_shell("サイトの利用状況", body)


def site_attack_html(sec, host, days30, err4):
    """サイト別の「ハッキングチャレンジ(攻撃)」の節。"""
    e = html.escape
    bs = ((sec or {}).get("bySite") or {}).get((host or "").lower()) or {}
    bd = bs.get("days") or {}
    ser = [(d, int(bd.get(d, 0)), None) for d in days30]
    total30 = sum(v for _, v, _ in ser)
    out = (f'<p>直近 24 時間の 4xx(多くは弱点探しが 404 で弾かれた跡) <b>{err4}</b> 件。'
           f'このサイトが例に挙がった自動遮断は直近 30 日で <b>{total30}</b> 件'
           f'(遮断 1 件=同じ相手の攻撃がしきい値を超えた数・例に出たサイトで数える概算)。</p>')
    if total30:
        out += svg_days(ser, "#fca5a5", labels=("遮断",), h=110)
    out += '<p><a href="/stats/security">全サイト合計のセキュリティ集計を見る &#8594;</a></p>'
    return out


def page_site(sid):
    """サイト別のページ: 期間ごと・ページごと・攻撃の数。無い id は None。"""
    e = html.escape
    days30 = last30_days()
    today_d = days30[-1]
    sec = load_json_opt(SEC)
    if sid == "glider":
        with lock:
            by_day = dict(stats["days"])
        series = [(d, by_day.get(d, {}).get("views", 0), by_day.get(d, {}).get("visitors", 0)) for d in days30]
        tv = sum(v for _, v, _ in series)
        tu = sum(u for _, _, u in series)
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
        g_wd, g_mo = wd_mo_items({d: v.get("views", 0) for d, v in by_day.items()}, today_d)
        rows_d = "".join(f"<tr><td>{e(d)}</td><td>{v}</td><td>{u}</td></tr>" for d, v, u in reversed(series) if v)
        body = (CRUMB + '<h1>ezoe.net/glider <small>ezoe.net(ページの pv.js 計測)</small></h1>'
                f'<p>glider のページだけの詳しい集計。ページに置いた pv.js が数える人の閲覧で、ロボットは除く。'
                f'人数は日ごとの見分け(IP・Cookie は保存しない)。直近 30 日: 閲覧 <b>{tv}</b> 回・のべ <b>{tu}</b> 人。</p>'
                '<h2>期間ごとのアクセス</h2>'
                '<h3>日ごと(30 日)</h3><p>薄い棒=閲覧回数・濃い棒=人数。棒にポインタで値。</p>'
                + svg_days(series, "#bfdbfe", "#2563eb")
                + '<h3>曜日ごとの平均(1 日あたり・記録のある全期間)</h3>' + svg_cats(g_wd, "#86efac", w=420)
                + '<h3>月ごとの合計</h3>' + svg_cats(g_mo, "#fcd34d", w=420)
                + '<p>時間ごとの内訳は計測していません(pv.js は日ごとの記録だけ)。</p>'
                '<h2>ページごとのアクセス(30 日)</h2>'
                + bar_table(("ページ", "閲覧", "人数"), [(p, a[0], f"{a[1]} 人") for p, a in sorted(pages.items(), key=lambda x: -x[1][0])[:25]], "#93c5fd")
                + '<h3>外からの参照元(30 日)</h3>'
                + bar_table(("ホスト名", "件数", ""), [(hh, n, "") for hh, n in sorted(refs.items(), key=lambda x: -x[1])[:15]], "#a7f3d0")
                + '<h2>ハッキングチャレンジ(攻撃)</h2>'
                '<p>ezoe.net 本体はさくらのサーバで配信しているため、この VPS の自動遮断(secguard)の対象外です。'
                'VPS のサイトへの攻撃は<a href="/stats/security">セキュリティの集計</a>で見られます。</p>'
                '<h2>日ごとの表</h2><table><tr><th>日</th><th>閲覧</th><th>人数</th></tr>' + rows_d + '</table>')
        return page_shell("ezoe.net/glider の利用状況", body)
    si = load_json_opt(SITES)
    s = next((x for x in (si or {}).get("sites", []) if x.get("id") == sid), None)
    if not s:
        return None
    hist = ((si.get("history") or {}).get(sid)) or {}
    days = hist.get("days") or {}
    months = hist.get("months") or {}
    day_totals = {d: sum(v.get("h") or []) for d, v in days.items()}
    series = [(d, day_totals.get(d, 0), int((days.get(d) or {}).get("u") or 0)) for d in days30]
    hour_items, nfull = hour_avg_items(days, today_d)
    wd_items, _ = wd_mo_items(day_totals, today_d)
    mo = {m: int(n) for m, n in months.items()}
    for d, v in day_totals.items():
        mo[d[:7]] = mo.get(d[:7], 0) + v
    mo_items = [(m[2:].replace("-", "/"), n) for m, n in sorted(mo.items())[-12:]]
    first = min(days) if days else today_d
    lv, col = LV_JA.get(s.get("level"), ("不明", "#888"))
    ms = s.get("ms")
    pg = ((si.get("pages") or {}).get(sid) or {}).get("top30") or []
    if pg:
        pages_html = (bar_table(("ページ", "件数", ""), [(p, int(n), "") for p, n in pg[:25]], "#93c5fd")
                      + '<p>入口の記録(状態コード 400 未満)からの集計・直近 30 日(2026-12-04 から記録)。問い合わせの文字列(?以降)はまとめる。</p>')
    elif s.get("remote"):
        pages_html = '<p>このサイトは別の VPS で動いていて、ページごとの記録はまだ集めていません。</p>'
    else:
        pages_html = '<p>ページごとの記録はまだありません(集計は 15 分ごと)。</p>'
    body = (CRUMB + f'<h1>{e(s.get("name", sid))} <small>{e(s.get("host", ""))}</small></h1>'
            f'<p>状態 <b style="color:{col}">{lv}</b> ・ 直近 24 時間 <b>{s.get("total24h", 0)}</b> 件・'
            f'<b>{s.get("visitors24h", 0)}</b> 人 ・ 5xx {s.get("err5xx24h", 0)} / 4xx {s.get("err4xx24h", 0)} ・ '
            f'応答 {ms if ms is not None else "–"} ms。入口(Caddy)の記録からの集計で、ロボットや API 呼び出しも含む。</p>'
            '<h2>期間ごとのアクセス</h2>'
            f'<h3>日ごと(30 日)</h3><p>薄い棒=件数・濃い棒=人数(24 時間窓の最大=概算)。記録は {e(first)} から。</p>'
            + svg_days(series, "#bfdbfe", "#2563eb")
            + f'<h3>1 日の時間ごとの平均(時台・JST)</h3><p>{"途中の今日を除く " + str(nfull) + " 日ぶんの平均。" if nfull else "まだ初日のため今日のぶんのみ。"}</p>'
            + svg_cats(hour_items, "#93c5fd")
            + '<h3>曜日ごとの平均(1 日あたり)</h3>' + svg_cats(wd_items, "#86efac", w=420)
            + '<h3>月ごとの合計</h3>' + svg_cats(mo_items, "#c4b5fd", w=420)
            + '<h2>ページごとのアクセス(30 日)</h2>' + pages_html
            + '<h2>ハッキングチャレンジ(攻撃)</h2>' + site_attack_html(sec, s.get("host", ""), days30, s.get("err4xx24h", 0)))
    return page_shell(f'{s.get("name", sid)} の利用状況', body)


def page_security():
    """全サイト合計のセキュリティ(攻撃の自動遮断)のページ。"""
    e = html.escape
    days30 = last30_days()
    sec = load_json_opt(SEC)
    if not sec:
        return page_shell("セキュリティ", CRUMB + "<p>集計の準備中です(pvcount-sec-export がまだ書き出していません)。</p>")
    sb = sec.get("daysBans", {})
    ser = [(d, int(sb.get(d, 0)), None) for d in days30]
    total = sum(v for _, v, _ in ser)
    reasons = [(r, int(n), "") for r, n in sorted((sec.get("reasons") or {}).items(), key=lambda x: -x[1])[:10]]
    recent = "".join(f"<tr><td>{e(x.get('day', ''))}</td><td>{e(x.get('ip', ''))}</td><td>{e(x.get('reason', ''))}</td></tr>"
                     for x in (sec.get("recent") or [])[:12])
    by_site = sorted(((h, int(v.get("total", 0))) for h, v in (sec.get("bySite") or {}).items()), key=lambda x: -x[1])[:12]
    age = int((time.time() - sec.get("updated", 0)) / 60)
    body = (CRUMB + '<h1>セキュリティ(攻撃の自動遮断)</h1>'
            f'<p>いま遮断中 <b>{int(sec.get("active", 0))}</b> 件・直近 30 日の自動遮断 <b>{total}</b> 件(集計 {age} 分前)。'
            '遮断 1 件=同じ相手からの弱点探しなどがしきい値を超えて自動遮断された数で、攻撃の試み自体はこれより多い(出どころ secguard)。</p>'
            + svg_days(ser, "#fca5a5", labels=("遮断",))
            + '<h2>サイト別(60 日・例に出たサイトで数える概算)</h2>'
            + bar_table(("サイト", "件数", ""), [(h, n, "") for h, n in by_site], "#fca5a5")
            + '<h2>理由の内訳(60 日)</h2>' + bar_table(("理由", "件数", ""), reasons, "#fca5a5")
            + f'<h2>最近の遮断</h2><table><tr><th>日</th><th>IP</th><th>理由</th></tr>{recent}</table>')
    return page_shell("セキュリティ(攻撃の自動遮断)", body)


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
        if self.path in ("/stats", "/stats/"):
            return self.send(200, page_list().encode(), "text/html; charset=utf-8")
        if self.path == "/stats/security":
            return self.send(200, page_security().encode(), "text/html; charset=utf-8")
        m = re.fullmatch(r"/stats/site/([A-Za-z0-9_.-]{1,40})", self.path)
        if m:
            body = page_site(m.group(1))
            if body is None:
                return self.send(404)
            return self.send(200, body.encode(), "text/html; charset=utf-8")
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
