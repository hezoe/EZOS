#!/usr/bin/python3 -I
"""生成した registry.json と、今の手書き(ダッシュボード・watchdog・secguard の既定)を突き合わせる。

使い方: compare_current.py --registry <registry.json> [--dash /etc/ezos-dashboard.json]
        [--wdconf /etc/service-watchdog.conf] [--secguard-src ops/secguard/secguard.py]
差が「意図した違い」(新しく見つかったもの)だけなら 0、取りこぼし・食い違いがあれば 1。
"""
import argparse
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("ezreg", os.path.join(HERE, "ezos-registry.py"))
ezreg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ezreg)

PROBE_DEF = {"min": 200, "max": 399, "substr": ""}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", required=True)
    ap.add_argument("--dash", default="/etc/ezos-dashboard.json")
    ap.add_argument("--wdconf", default="/etc/service-watchdog.conf")
    ap.add_argument("--secguard-src", default=os.path.join(HERE, "..", "secguard", "secguard.py"))
    a = ap.parse_args()
    reg = json.load(open(a.registry, encoding="utf-8"))
    dash = json.load(open(a.dash, encoding="utf-8"))
    wd, cert_hosts = ezreg.parse_wd_conf(a.wdconf)
    targets = ezreg.secguard_targets(a.secguard_src)
    bad, notes = [], []

    # 1. watchdog
    cur = {"|".join(r) for r in wd}
    gen = set(reg["watchdogServices"])
    miss, extra = sorted(cur - gen), sorted(gen - cur)
    print(f"[watchdog] 今 {len(cur)} 件 / 生成 {len(gen)} 件 / 一致 {len(cur & gen)} 件")
    for m in miss:
        bad.append(f"watchdog に無い(今はある): {m}")
    for e in extra:
        notes.append(f"watchdog に増えた: {e.split('|')[0]} ({e.split('|')[1]})")
    ch = set(cert_hosts)
    gh = set(reg["certHosts"])
    print(f"[certHosts] 今 {len(ch)} 件 / 生成 {len(gh)} 件 / 今の分が全部入っている: {ch <= gh}")
    for m in sorted(ch - gh):
        bad.append(f"certHosts に無い: {m}")
    for e in sorted(gh - ch):
        notes.append(f"certHosts に増えた: {e}")

    # 2. ダッシュボードのサービス
    gs = {s["id"]: s for s in reg["services"]}
    ok = 0
    for s in dash.get("services", []):
        g = gs.get(s["id"])
        if not g:
            bad.append(f"サービス {s['id']} が台帳に無い")
            continue
        diffs = []
        for k in ("units", "containers", "logs", "remoteUnits"):
            if sorted(s.get(k, [])) != sorted(g.get(k, [])):
                diffs.append(f"{k}: {s.get(k, [])} → {g.get(k)}")
        for k in ("url", "remote", "feed", "name", "icon", "group", "repo", "desc"):
            if k == "url" and not s.get("url") and g.get("url"):
                notes.append(f"サービス {s['id']} の url を Caddy から補った: {g['url']}")
            elif s.get(k, "") != g.get(k, ""):
                diffs.append(f"{k}: {s.get(k, '')!r} → {g.get(k)!r}")
        if "host" in s and s["host"] != g.get("host"):
            diffs.append(f"host: {s['host']!r} → {g.get('host')!r}")
        if "probe" in s:
            p = {**PROBE_DEF, **s["probe"]}
            q = g.get("probe") or {}
            for k in ("url", "min", "max", "substr", "every", "bust"):
                if p.get(k) != q.get(k) and not (k in ("every", "bust") and k not in p):
                    diffs.append(f"probe.{k}: {p.get(k)!r} → {q.get(k)!r}")
        if diffs:
            bad.append(f"サービス {s['id']}: " + "; ".join(diffs))
        else:
            ok += 1
    print(f"[dashboard] 今 {len(dash.get('services', []))} 件 / 同じ {ok} 件")
    for i in sorted(set(gs) - {s["id"] for s in dash.get("services", [])}):
        g = gs[i]
        notes.append(f"サービスが増えた: {i} ({g['origin']}, l7={g['l7']}, guard={g['guard']['state']}/{g['guard']['reason'] or g['guard']['group']})")

    # 3. secguard
    gg = reg["guards"]
    print(f"[secguard] 今 {len(targets)} グループ / 生成 {len(gg)} グループ")
    for name, t in targets.items():
        g = gg.get(name)
        if not g:
            bad.append(f"guard {name} が無い")
            continue
        diffs = []
        for k in ("units", "timers", "docker", "watchdog", "exe"):
            if sorted(t.get(k, [])) != sorted(g.get(k, [])):
                diffs.append(f"{k}: {sorted(t.get(k, []))} → {sorted(g.get(k, []))}")
        if g.get("learnUntil") != 0:
            diffs.append(f"learnUntil={g.get('learnUntil')}")
        if t.get("user", g.get("user")) != g.get("user") or t.get("uid", g.get("uid")) != g.get("uid"):
            diffs.append(f"user/uid: {t.get('user')}/{t.get('uid')} → {g.get('user')}/{g.get('uid')}")
        print(f"  {name}: " + ("一致" if not diffs else "差あり"))
        if diffs:
            bad.append(f"guard {name}: " + "; ".join(diffs))
    for name in sorted(set(gg) - set(targets)):
        g = gg[name]
        notes.append(f"guard が増えた: {name} (user={g.get('user')} uid={g['uid']} units={g['units']} docker={g['docker']} learnUntil={g['learnUntil']})")

    print("\n== 意図した違い(増えた分) ==")
    for n in notes:
        print("  +", n)
    print("\n== 食い違い ==")
    for b in bad:
        print("  !", b)
    print("結果:", "不一致あり" if bad else "OK(取りこぼし・食い違いなし)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
