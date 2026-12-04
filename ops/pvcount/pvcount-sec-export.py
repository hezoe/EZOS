#!/usr/bin/env python3
"""pvcount-sec-export — /stats 用の集計を書き出す(2026-12-04)。root で 15 分ごと。読むだけで、
出力はどれも攻撃側の情報かサイト単位の数だけ(利用者の個人情報は含まない)。

1) secguard の events.jsonl(回し分も)と bans.json → 日ごと(JST)の遮断数・理由・遮断中・最近
   → /var/lib/pvcount-sec/security.json(0644)
2) ダッシュボードの status.json(公開サイトの24時間のアクセス集計) → サイトごとの今の様子と、
   日ごと(JST)の閲覧数の積み上げ(perMin を前回からの分だけ足す近似。人数はその日の24時間窓の最大)
   → /var/lib/pvcount-sec/sites.json(0644)・途中経過 sites-history.json
pvcount(/stats)はこれらを読んで表示する。
"""
import glob
import json
import os
import time
from collections import Counter

SRC_DIR = "/var/lib/secguard"
STATUS = "/run/ezos-dashboard/status.json"
OUT_DIR = "/var/lib/pvcount-sec"
OUT = os.path.join(OUT_DIR, "security.json")
OUT_SITES = os.path.join(OUT_DIR, "sites.json")
HIST = os.path.join(OUT_DIR, "sites-history.json")
KEEP_DAYS = 60
JST = 9 * 3600


def jst_day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts + JST))


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def export_sites(now):
    """公開サイトごとの今の様子(24h)と、日ごとの閲覧数の積み上げ。"""
    try:
        with open(STATUS, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return
    try:
        with open(HIST, encoding="utf-8") as f:
            hist = json.load(f)
    except (OSError, ValueError):
        hist = {}
    if not isinstance(hist, dict):
        hist = {}
    today = jst_day(now)
    sites = []
    for s in st.get("services", []):
        if s.get("group") != "public":
            continue
        a = s.get("access") or {}
        p = s.get("probe") or {}
        sid = str(s.get("id", ""))[:40]
        host = str(s.get("url", "")).split("//")[-1].split("/")[0]
        sites.append({"id": sid, "name": str(s.get("name", sid))[:40], "host": host,
                      "level": str(s.get("level", ""))[:10], "ms": p.get("ms"), "ok": p.get("ok"),
                      "total24h": int(a.get("total24h") or 0), "visitors24h": int(a.get("visitors24h") or 0),
                      "err5xx24h": int(a.get("err5xx24h") or 0), "err4xx24h": int(a.get("err4xx24h") or 0),
                      "perHour": [int(x) for x in (a.get("perHour") or [])][-24:]})
        # 日ごとの積み上げ(近似): 前回からの経過分だけ perMin(直近60分の1分ごと)を足す
        h = hist.setdefault(sid, {"days": {}, "lastTs": 0})
        mins = int((now - float(h.get("lastTs") or 0)) / 60)
        if mins >= 1:
            pm = [int(x) for x in (a.get("perMin") or [])]
            add = sum(pm[-min(mins, 60):]) if pm else 0
            day = h["days"].setdefault(today, [0, 0])
            day[0] += add
            h["lastTs"] = now
        day = h["days"].setdefault(today, [0, 0])
        day[1] = max(int(day[1]), int(a.get("visitors24h") or 0))
        for k in [k for k in h["days"] if k < jst_day(now - KEEP_DAYS * 86400)]:
            del h["days"][k]
    write_json(HIST, hist)
    write_json(OUT_SITES, {"updated": int(now), "sites": sites,
                           "history": {sid: h.get("days", {}) for sid, h in hist.items()}})


def main():
    now = time.time()
    days = Counter()
    reasons = Counter()
    recent = []
    files = sorted(glob.glob(os.path.join(SRC_DIR, "events.jsonl*")), reverse=True)  # 古い世代 → 今
    for fp in files:
        try:
            with open(fp, encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if d.get("kind") != "ban":
                        continue
                    ts = float(d.get("ts", 0))
                    if ts <= 0 or now - ts > KEEP_DAYS * 86400:
                        continue
                    day = jst_day(ts)
                    days[day] += 1
                    reasons[str(d.get("reason", ""))[:40]] += 1
                    recent.append({"day": day, "ip": str(d.get("ip", ""))[:45],
                                   "reason": str(d.get("reason", ""))[:40], "ts": ts})
        except OSError:
            continue
    recent.sort(key=lambda x: -x["ts"])
    for r in recent:
        del r["ts"]
    active = 0
    try:
        with open(os.path.join(SRC_DIR, "bans.json"), encoding="utf-8") as f:
            bans = json.load(f)
        active = sum(1 for v in bans.values() if isinstance(v, dict) and v.get("until", 0) > now)
    except (OSError, ValueError):
        pass
    out = {"updated": int(now), "daysBans": dict(days), "reasons": dict(reasons.most_common(20)),
           "active": active, "recent": recent[:12]}
    os.makedirs(OUT_DIR, exist_ok=True)
    os.chmod(OUT_DIR, 0o755)
    write_json(OUT, out)
    export_sites(now)


if __name__ == "__main__":
    main()
