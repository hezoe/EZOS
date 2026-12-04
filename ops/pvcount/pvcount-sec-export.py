#!/usr/bin/env python3
"""pvcount-sec-export — secguard の遮断記録から /stats 用の集計だけを書き出す(2026-12-04)。

root で 15 分ごとに動き、secguard の events.jsonl(回し分も)と bans.json を読んで、
日ごと(JST)の遮断数・理由の内訳・いま遮断中の数・最近の遮断だけを
/var/lib/pvcount-sec/security.json(0644)に書く。pvcount(/stats)はそれを読んで表示する。
secguard には書き込まない(読むだけ)。出すのは攻撃側の情報(IP・理由)だけで、利用者の情報は含まない。
"""
import glob
import json
import os
import time
from collections import Counter

SRC_DIR = "/var/lib/secguard"
OUT_DIR = "/var/lib/pvcount-sec"
OUT = os.path.join(OUT_DIR, "security.json")
KEEP_DAYS = 60
JST = 9 * 3600


def jst_day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts + JST))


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
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    os.chmod(tmp, 0o644)
    os.replace(tmp, OUT)


if __name__ == "__main__":
    main()
