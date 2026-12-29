#!/usr/bin/env python3
"""secwatch (2026-11-13): 新しい脆弱性(CVE 等)を見つけたらすぐ調べて対策する仕組み。

在庫(何を使っているか)を集め、脆弱性データベースと突き合わせ、前回と比べて新しく出たものを
通知・記録し、できる対策は自動で行い、重いものは Claude Code を無人で起動して調査させる。

  在庫と照合先
    - VPS の Debian パッケージ            … debsecan(Debian セキュリティトラッカー)
    - 受信機(Raspbian bullseye)のパッケージ … 到達できる受信機から dpkg の状態ファイルを週 1 回取り、debsecan
    - npm(各リポジトリの package-lock.json) … OSV.dev(ecosystem npm)
    - Python(pip --user)                     … OSV.dev(PyPI)
    - docker コンテナ(Alpine)の apk        … OSV.dev(Alpine:vX.Y)
    - Node.js 本体                           … nodejs.org の脆弱性フィード(新しい記事を知らせる)
  動き(timer で 1 日 2 回)
    1. 在庫 → 照合 → 新しい(前回まで見ていない)脆弱性を抽出(状態は STATE_DIR/state.json)
    2. 報告書 REPORT_DIR/YYYY-MM-DD_HHMM.md と latest.json を書く
    3. Debian で修正版が出ているもの(debsecan "fixed")は apt で自動更新(AUTO_APT=1)
    4. 新しいものがあれば ntfy で知らせる(高・重大があれば高優先)
    5. 高・重大が新たに出たら Claude Code を無人で起動(CLAUDE_INVESTIGATE=1)、影響と対策を調査させて
       結果を報告書と通知に載せる(読み取りだけのツールに限定。対策の適用はしない=人が判断)
  使い方: secwatch.py [--dry](通知・apt・Claude を行わない) [--no-claude] [--refresh-receiver]

  別のホストの見張り(2026-11-20・JP1): 環境変数で VPS 向けの照合を外し、別の状態・報告・通知先で 2 つ目を動かす。
    SECWATCH_LABEL=JP1  SECWATCH_DEBIAN=0(VPS の debsecan・自動 apt・配布元を見ない)  SECWATCH_PIP=0
    SECWATCH_RECEIVERS=  SECWATCH_ALPINE_CONTAINERS=  SECWATCH_NPM_LOCKS=<その host のアプリの lock>
    SECWATCH_UBUNTU_REMOTE="jp1|Ubuntu:24.04:LTS"(ssh で dpkg の一覧を取り OSV の Ubuntu で照合。更新は相手の無人更新が行う)
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

JST = timezone(timedelta(hours=9))
STATE_DIR = os.environ.get("SECWATCH_STATE_DIR", "/var/lib/secwatch")
REPORT_DIR = os.environ.get("SECWATCH_REPORT_DIR", "/home/debian/workspace/docs/security/secwatch")
CONF = os.environ.get("SECWATCH_NTFY_CONF", "/etc/service-watchdog.conf")
AUTO_APT = os.environ.get("SECWATCH_AUTO_APT", "1") == "1"
CLAUDE_INVESTIGATE = os.environ.get("SECWATCH_CLAUDE", "1") == "1"
CLAUDE_CWD = os.environ.get("SECWATCH_CLAUDE_CWD", "/home/debian/workspace")
CLAUDE_BIN = os.environ.get("SECWATCH_CLAUDE_BIN", os.path.expanduser("~/.local/bin/claude"))
LABEL = os.environ.get("SECWATCH_LABEL", "VPS")
CHECK_DEBIAN = os.environ.get("SECWATCH_DEBIAN", "1") == "1"
CHECK_PIP = os.environ.get("SECWATCH_PIP", "1") == "1"
UBUNTU_REMOTE = os.environ.get("SECWATCH_UBUNTU_REMOTE", "")
# 照合しないソース名(正規表現)。既定: カーネル(既知 2000 件超・無人更新+自動再起動で直る・新着が毎週出て通知が埋もれる)と
# Ubuntu 以外の配布元のもの(nodesource の nodejs・cloudsmith の caddy は Ubuntu の版と比べると誤報になる。Node は専用フィードで見る)
UBUNTU_EXCLUDE = re.compile(os.environ.get("SECWATCH_UBUNTU_EXCLUDE", r"linux(-.*)?|nodejs|caddy"))
RECEIVER_UNITS = os.environ.get("SECWATCH_RECEIVERS", "feeldscope-49f8e9 takikawa-01 feeldscope-201c5e feeldscope-1c9429 feeldscope-31aeee feeldscope-31aed9").split()
RECEIVER_SUITE = os.environ.get("SECWATCH_RECEIVER_SUITE", "bullseye")
VPS_SUITE = os.environ.get("SECWATCH_VPS_SUITE", "bookworm")
RECEIVER_CACHE_DAYS = 7
NPM_LOCKS = os.environ.get("SECWATCH_NPM_LOCKS", " ".join([
    "/home/debian/EZOS/app/package-lock.json",
    "/home/debian/ogn-web/package-lock.json",
    "/home/debian/workspace/navlog/package-lock.json",
    "/home/debian/workspace/notam/package-lock.json",
    "/home/debian/Takikawa-WEB/package-lock.json",
    "/home/debian/saas/apps/flightlog/package-lock.json",
    "/home/debian/FEELDSCOPE-OGN/webapp/package-lock.json",
])).split()
ALPINE_CONTAINERS = os.environ.get("SECWATCH_ALPINE_CONTAINERS", "saas-caddy saas-postgres").split()
OSV_BATCH = "https://api.osv.dev/v1/querybatch"
OSV_VULN = "https://api.osv.dev/v1/vulns/"
OSV_QUERY = "https://api.osv.dev/v1/query"
NODE_FEED = "https://nodejs.org/en/feed/vulnerability.xml"
HIGH_LEVELS = ("critical", "high")

DRY = "--dry" in sys.argv
NO_CLAUDE = "--no-claude" in sys.argv
REFRESH_RECEIVER = "--refresh-receiver" in sys.argv


def log(msg):
    print(f"[secwatch] {msg}", flush=True)


def now_jst():
    return datetime.now(JST)


# ── 通知 ──────────────────────────────────────────────────────────────────
def read_ntfy():
    url, topic = "https://ntfy.sh", ""
    try:
        for line in open(CONF, encoding="utf-8"):
            m = re.match(r'\s*(NTFY_URL|NTFY_TOPIC)\s*=\s*"?([^"#\s]+)', line)
            if m:
                if m.group(1) == "NTFY_URL":
                    url = m.group(2).rstrip("/")
                else:
                    topic = m.group(2)
    except OSError:
        pass
    return url, topic


def notify(title, body, priority="default", tags="shield"):
    if DRY:
        log(f"(dry) notify: {title}\n{body[:400]}")
        return
    url, topic = read_ntfy()
    if not topic:
        return
    try:
        # 見出しに日本語を使う: HTTP ヘッダは latin-1 しか通らないので RFC 2047(ntfy が解釈)で包む
        import base64
        t = "=?UTF-8?B?" + base64.b64encode(title.encode("utf-8")).decode("ascii") + "?=" if any(ord(c) > 127 for c in title) else title
        req = urllib.request.Request(f"{url}/{topic}", data=body.encode("utf-8"), method="POST",
                                     headers={"Title": t, "Priority": priority, "Tags": tags})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        log(f"notify failed: {e}")


# ── CVSS 3.x の基本値(OSV の severity ベクターから) ─────────────────────────
def cvss3_base(vector):
    try:
        m = dict(p.split(":") for p in vector.split("/")[1:])
        AV = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2}[m["AV"]]
        AC = {"L": 0.77, "H": 0.44}[m["AC"]]
        UI = {"N": 0.85, "R": 0.62}[m["UI"]]
        S = m["S"]
        PR = {"N": 0.85, "L": 0.62 if S == "U" else 0.68, "H": 0.27 if S == "U" else 0.5}[m["PR"]]
        cia = {"H": 0.56, "L": 0.22, "N": 0.0}
        C, I, A = cia[m["C"]], cia[m["I"]], cia[m["A"]]
        iss = 1 - (1 - C) * (1 - I) * (1 - A)
        impact = 6.42 * iss if S == "U" else 7.52 * (iss - 0.029) - 3.25 * (iss - 0.02) ** 15
        expl = 8.22 * AV * AC * PR * UI
        if impact <= 0:
            return 0.0
        raw = min(impact + expl, 10) if S == "U" else min(1.08 * (impact + expl), 10)
        import math
        return math.ceil(raw * 10) / 10
    except Exception:
        return None


def level_from_score(score):
    if score is None:
        return "unknown"
    if score >= 9.0:
        return "critical"
    if score >= 7.0:
        return "high"
    if score >= 4.0:
        return "medium"
    return "low"


# ── 状態 ──────────────────────────────────────────────────────────────────
def load_state():
    try:
        return json.load(open(os.path.join(STATE_DIR, "state.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return {"seen": {}, "vulns": {}, "node_feed": []}


def save_state(st):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = os.path.join(STATE_DIR, "state.json.tmp")
    json.dump(st, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, os.path.join(STATE_DIR, "state.json"))


# ── debsecan(Debian) ──────────────────────────────────────────────────────
def run_debsecan(suite, status_file=None):
    cmd = ["debsecan", "--suite", suite, "--format", "detail"]
    if status_file:
        cmd += ["--status", status_file]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=600).stdout
    except Exception as e:
        log(f"debsecan failed ({suite}): {e}")
        return []
    findings = []
    for block in out.strip().split("\n\n"):
        lines = block.splitlines()
        if not lines:
            continue
        m = re.match(r"^(\S+)\s*\((.*)\)", lines[0])
        if not m:
            continue
        vid, flags = m.group(1), m.group(2)
        title = lines[1].strip() if len(lines) > 1 else ""
        pkg = ver = ""
        fix_available = any("fix is available" in ln for ln in lines)
        for ln in lines:
            mm = re.match(r"\s*installed:\s+(\S+)\s+(\S+)", ln)
            if mm:
                pkg, ver = mm.group(1), mm.group(2)
        urgency = "high" if "high urgency" in flags else "medium" if "medium urgency" in flags else "low" if "low urgency" in flags else "unknown"
        remote = "remotely exploitable" in flags
        findings.append({
            "source": f"debian-{suite}", "package": pkg, "version": ver, "id": vid, "title": title,
            "level": urgency if urgency != "unknown" else ("high" if remote else "unknown"),
            "remote": remote, "fix_available": fix_available, "fixed": "fixed" in flags,
        })
    return findings


def receiver_status_file():
    """到達できる受信機から dpkg の状態ファイルを取る(週 1 回・キャッシュ)。"""
    path = os.path.join(STATE_DIR, "receiver-dpkg-status")
    meta = path + ".json"
    try:
        age = time.time() - os.path.getmtime(path)
        if age < RECEIVER_CACHE_DAYS * 86400 and not REFRESH_RECEIVER:
            return path, json.load(open(meta)).get("unit", "?")
    except OSError:
        pass
    for unit in RECEIVER_UNITS:
        try:
            if subprocess.run(["timeout", "5", "feeldscope-remote", "ping", unit], capture_output=True).returncode != 0:
                continue
            r = subprocess.run(["timeout", "90", "feeldscope-remote", "ssh", unit, "cat /var/lib/dpkg/status"],
                               capture_output=True, text=True)
            if r.returncode == 0 and "Package:" in r.stdout:
                os.makedirs(STATE_DIR, exist_ok=True)
                open(path, "w", encoding="utf-8").write(r.stdout)
                json.dump({"unit": unit, "at": now_jst().isoformat()}, open(meta, "w"))
                log(f"receiver inventory refreshed from {unit}")
                return path, unit
        except Exception as e:
            log(f"receiver {unit}: {e}")
    if os.path.exists(path):
        return path, json.load(open(meta)).get("unit", "?") + "(古い控え)"
    return None, None


# ── OSV(npm / PyPI / Alpine) ─────────────────────────────────────────────
def osv_batch(queries):
    """[(label, ecosystem, name, version)] → {(label,name,version): [vuln ids]}"""
    out = {}
    for i in range(0, len(queries), 500):
        chunk = queries[i:i + 500]
        body = json.dumps({"queries": [{"package": {"name": n, "ecosystem": e}, "version": v} for (_, e, n, v) in chunk]}).encode()
        try:
            req = urllib.request.Request(OSV_BATCH, data=body, headers={"Content-Type": "application/json"})
            res = json.loads(urllib.request.urlopen(req, timeout=60).read())
        except Exception as e:
            log(f"OSV batch failed: {e}")
            continue
        for (label, eco, name, ver), r in zip(chunk, res.get("results", [])):
            ids = [v["id"] for v in r.get("vulns", [])]
            if ids:
                out[(label, name, ver)] = ids
    return out


def osv_ids(eco, name, ver):
    """1 部品だけを OSV で照合し、該当する脆弱性の ID の一覧を返す。照合に失敗したら None。"""
    try:
        body = json.dumps({"package": {"name": name, "ecosystem": eco}, "version": ver}).encode()
        req = urllib.request.Request(OSV_QUERY, data=body, headers={"Content-Type": "application/json"})
        res = json.loads(urllib.request.urlopen(req, timeout=30).read())
        return [v["id"] for v in res.get("vulns", [])]
    except Exception as e:
        log(f"OSV query {name} {ver}: {e}")
        return None


def osv_detail(vid, cache):
    # "affected"(系列ごとの修正版)を持たない古い控え(2026-12-02 より前)は取り直す
    old = cache.get(vid)
    if old and "affected" in old:
        return old
    try:
        d = json.loads(urllib.request.urlopen(OSV_VULN + vid, timeout=30).read())
    except Exception as e:
        log(f"OSV detail {vid}: {e}")
        return old
    score = None
    for s in d.get("severity", []) or []:
        if s.get("type", "").startswith("CVSS_V3"):
            score = cvss3_base(s.get("score", ""))
        elif s.get("type") == "CVSS_V4" and score is None:
            m = re.search(r"/(?:AV):", s.get("score", ""))
            score = None
    level = (d.get("database_specific") or {}).get("severity", "")
    level = level.lower() if level else level_from_score(score)
    level = {"moderate": "medium"}.get(level, level)
    if level == "unknown" and score is not None:
        level = level_from_score(score)
    # 修正版は系列(ecosystem: Alpine:v3.24・npm など)と範囲ごとに残す。並べ方は fixed_for が決める
    fixed, affected = [], []
    for a in d.get("affected", []) or []:
        pkg = a.get("package") or {}
        ranges = []
        for rg in a.get("ranges", []) or []:
            evs = []
            for ev in rg.get("events", []) or []:
                for k in ("introduced", "fixed", "last_affected"):
                    if k in ev:
                        evs.append([k, str(ev[k])])
                        if k == "fixed":
                            fixed.append(str(ev[k]))
            if evs:
                ranges.append(evs)
        affected.append([str(pkg.get("ecosystem", "")), str(pkg.get("name", "")), ranges])
    aliases = d.get("aliases", []) or []
    cve = next((x for x in [vid] + aliases if x.startswith("CVE-")), None)
    info = {"id": vid, "cve": cve, "summary": (d.get("summary") or d.get("details") or "")[:160].replace("\n", " "),
            "level": level, "score": score, "fixed": sorted(set(fixed), key=_vkey), "affected": affected}
    cache[vid] = info
    return info


def _vkey(v):
    """版の大小を比べる鍵(数字は数値・英字は文字列として並べる)。系列の中で修正版を選ぶための目安。"""
    return tuple((1, int(t)) if t.isdigit() else (0, t) for t in re.findall(r"\d+|[A-Za-z]+", str(v)))


def fixed_for(info, eco, name, ver):
    """今の版(ver)に当てはまる修正版の一覧を返す。空なら、この系列ではまだ修正版が無い。

    OSV の勧告は系列ごとに修正版が違う(busybox は Alpine v3.21〜v3.24 で r15/r21/r31/r32、ws は 5〜8 系で
    5.2.8/6.2.7/7.5.14/8.23.0)。以前は全系列の修正版を並べて先頭 3 つに切っていたため、使っている系列の
    修正版が抜け、別の系列の版(r31)が修正版に見えていた(2026-12-02)。
    """
    aff = info.get("affected")
    if not aff:
        return list(info.get("fixed") or [])
    nm = name.lower()
    ents = [a for a in aff if a[0] == eco and a[1].lower() == nm] or [a for a in aff if a[0] == eco]
    if not ents:
        return list(info.get("fixed") or [])   # 系列が合わない勧告は、これまでどおり全部を出す
    k = _vkey(ver)
    hit, later, every = [], [], []
    for _, _, ranges in ents:
        for evs in ranges:
            lo = None
            for typ, v in evs:
                if typ == "introduced":
                    lo = v
                elif typ == "fixed":
                    every.append(v)
                    if _vkey(v) > k:
                        later.append(v)
                        if lo is None or lo == "0" or _vkey(lo) <= k:
                            hit.append(v)
                    lo = None
    return sorted(set(hit or later or every), key=_vkey)


def npm_inventory():
    q = []
    for lock in NPM_LOCKS:
        try:
            d = json.load(open(lock, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        label = f"npm:{os.path.basename(os.path.dirname(lock))}"
        for key, ent in (d.get("packages") or {}).items():
            if not key or "node_modules/" not in key or ent.get("link"):
                continue
            name = key.rsplit("node_modules/", 1)[1]
            ver = ent.get("version")
            if name and ver:
                q.append((label + (" (dev)" if ent.get("dev") else ""), "npm", name, ver))
    return q


def pip_inventory():
    if not CHECK_PIP:
        return []
    try:
        out = subprocess.run(["pip3", "list", "--user", "--format=json"], capture_output=True, text=True, timeout=60).stdout
        return [("pip:user", "PyPI", p["name"], p["version"]) for p in json.loads(out)]
    except Exception:
        return []


def remote_host_ok(host):
    """UBUNTU_REMOTE の host を検証する(未設定は黙って False・不正は log して False)。"""
    if not host:
        return False
    if not re.fullmatch(r"[A-Za-z0-9._-]+", host):
        log(f"ubuntu remote: 不正な host {host!r}")
        return False
    return True


def ssh_out(host, cmd, timeout=120):
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, cmd],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:   # つながらない・コマンドの失敗を「0 件」と取り違えない
        raise RuntimeError(f"ssh rc={r.returncode} {r.stderr.strip()[-200:]}")
    return r.stdout


def ubuntu_remote_inventory():
    """別のホスト(Ubuntu)の dpkg の一覧を ssh で取り、OSV の Ubuntu で照合する部品の一覧にする(ソース名と版)。"""
    host, _, eco = UBUNTU_REMOTE.partition("|")
    if not remote_host_ok(host):
        return []
    try:
        out = ssh_out(host, "dpkg-query -W -f='${source:Package}\\t${source:Version}\\n'")
    except Exception as e:
        log(f"ubuntu remote {host}: {e}")
        return []
    q = set()
    for line in out.splitlines():
        name, _, ver = line.partition("\t")
        if name and ver and re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name) and not UBUNTU_EXCLUDE.fullmatch(name) \
                and "nodesource" not in ver:
            q.add((f"{host}:ubuntu", eco or "Ubuntu:24.04:LTS", name, ver))
    log(f"ubuntu remote {host}: {len(q)} 部品")
    return sorted(q)


def alpine_packages(c):
    """コンテナ c の Alpine の系列(OSV の ecosystem)と、入っている部品 [(名前, 版)]。"""
    rel = subprocess.run(["sudo", "-n", "docker", "exec", c, "cat", "/etc/alpine-release"], capture_output=True, text=True, timeout=30).stdout.strip()
    eco = "Alpine:v" + ".".join(rel.split(".")[:2])
    out = subprocess.run(["sudo", "-n", "docker", "exec", c, "apk", "info", "-v"], capture_output=True, text=True, timeout=30).stdout
    pkgs = []
    for line in out.split():
        parts = line.rsplit("-", 2)
        if len(parts) == 3:
            pkgs.append((parts[0], f"{parts[1]}-{parts[2]}"))
    return eco, pkgs


def alpine_inventory():
    q = []
    for c in ALPINE_CONTAINERS:
        try:
            eco, pkgs = alpine_packages(c)
        except Exception as e:
            log(f"alpine {c}: {e}")
            continue
        q += [(f"docker:{c}", eco, n, v) for n, v in pkgs]
    return q


# ── Node.js のフィード ────────────────────────────────────────────────────
def node_feed(state):
    try:
        xml = urllib.request.urlopen(NODE_FEED, timeout=30).read()
        root = ET.fromstring(xml)
    except Exception as e:
        log(f"node feed: {e}")
        return []
    seen = set(state.get("node_feed", []))
    new = []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    items = root.findall(".//item") or root.findall(".//a:entry", ns)
    for it in items[:20]:
        title = (it.findtext("title") or it.findtext("a:title", namespaces=ns) or "").strip()
        link = (it.findtext("link") or "").strip()
        if not link:
            le = it.find("a:link", ns)
            link = le.get("href", "") if le is not None else ""
        key = link or title
        if key and key not in seen:
            new.append({"title": title, "link": link})
            seen.add(key)
    state["node_feed"] = list(seen)[-200:]
    return new


# ── Debian 公式以外の apt 配布元(Docker・GitHub CLI など)の新しい版(2026-11-13) ─────────────────────
# unattended-upgrades も debsecan も見ない配布元。新しい版が出たら知らせるだけで、更新は夜に手で行う(浩さん判断)。
# 一覧は apt-daily(1日2回)が取り直したものを使う(root 不要)。
OFFICIAL_APT_HOSTS = ("deb.debian.org", "security.debian.org")
RELEASE_NOTES = {
    "docker-ce": "https://docs.docker.com/engine/release-notes/", "docker-ce-cli": "https://docs.docker.com/engine/release-notes/",
    "containerd.io": "https://github.com/containerd/containerd/releases", "docker-compose-plugin": "https://github.com/docker/compose/releases",
    "docker-buildx-plugin": "https://github.com/docker/buildx/releases", "gh": "https://github.com/cli/cli/releases",
}


def parse_upgradable(text):
    """`apt list --upgradable` の出力 → [{package, suite, candidate, installed}]。suite は `/` の後ろのカンマ区切りの配布元。"""
    res = []
    for line in text.splitlines():
        m = re.match(r"^([^/\s]+)/(\S+)\s+(\S+)\s+\S+\s+\[upgradable from: ([^\]]+)\]", line)
        if m:
            res.append({"package": m.group(1), "suite": m.group(2), "candidate": m.group(3), "installed": m.group(4)})
    return res


def security_updates():
    """[{package, installed, candidate, suite}] = 入れられる更新のうち、配布元に `-security` を含むもの。
    UBUNTU_REMOTE があればそのホストで、なければ(CHECK_DEBIAN のとき)手元で `apt list --upgradable` を見る。
    取れなかったときは None(前回の記録を消さず、次に取れたとき同じ更新を新着と重ねて知らせないため)。"""
    try:
        if UBUNTU_REMOTE:
            host = UBUNTU_REMOTE.partition("|")[0]
            if not remote_host_ok(host):
                return None
            out = ssh_out(host, "apt list --upgradable 2>/dev/null")
        elif CHECK_DEBIAN:
            out = subprocess.run(["apt", "list", "--upgradable"], capture_output=True, text=True, timeout=120).stdout
        else:
            return []
    except Exception as e:
        log(f"security updates: {e}")
        return None
    return [u for u in parse_upgradable(out) if any(x.endswith("-security") for x in u["suite"].split(","))]


def thirdparty_updates():
    """[{package, installed, candidate, origin}] = 更新できる版がある、Debian 公式以外の配布元の部品。"""
    try:
        out = subprocess.run(["apt", "list", "--upgradable"], capture_output=True, text=True, timeout=120).stdout
    except Exception as e:
        log(f"apt list: {e}")
        return []
    res = []
    for u in parse_upgradable(out):
        pkg, cand, inst = u["package"], u["candidate"], u["installed"]
        try:
            pol = subprocess.run(["apt-cache", "policy", pkg], capture_output=True, text=True, timeout=30).stdout.splitlines()
        except Exception:
            continue
        host = ""
        for i, l in enumerate(pol):   # 版の表で候補の版の直後の行に配布元の URL がある
            if l.replace("***", "").split()[:1] == [cand]:
                for l2 in pol[i + 1:i + 4]:
                    mm = re.search(r"https?://([^/\s]+)", l2)
                    if mm:
                        host = mm.group(1)
                        break
                break
        if not host or host in OFFICIAL_APT_HOSTS:
            continue
        res.append({"package": pkg, "installed": inst, "candidate": cand, "origin": host})
    return res


# ── 自動対策(Debian の修正版を入れる) ────────────────────────────────────────
def apply_debian_fixes(findings):
    pkgs = sorted({f["package"] for f in findings if f["source"] == f"debian-{VPS_SUITE}" and f["fix_available"] and f["package"]})
    if not pkgs:
        return None
    if DRY or not AUTO_APT:
        return f"(適用せず) 修正版あり: {' '.join(pkgs)}"
    try:
        subprocess.run(["sudo", "-n", "apt-get", "update", "-qq"], capture_output=True, timeout=300)
        r = subprocess.run(["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", "-qq", "--only-upgrade", *pkgs],
                           capture_output=True, text=True, timeout=900)
        tail = (r.stdout + r.stderr).strip().splitlines()[-3:]
        return f"apt --only-upgrade {' '.join(pkgs)} → rc={r.returncode} {' / '.join(tail)}"
    except Exception as e:
        return f"apt 失敗: {e}"


# ── docker イメージの更新(任意・SECWATCH_AUTO_DOCKER=1) ──────────────────────
AUTO_DOCKER = os.environ.get("SECWATCH_AUTO_DOCKER", "0") == "1"
DOCKER_COMPOSE_DIRS = {"saas-caddy": "/home/debian/saas/caddy", "saas-postgres": "/home/debian/saas/postgres"}


def apply_docker_updates(new):
    """新しい Alpine の脆弱性に修正版があるコンテナは、イメージを作り直して入れ替える(数秒〜数十秒の停止を伴うため既定は OFF)。

    2026-12-02: build は --no-cache で毎回組み立て直す。--pull だけだと公式イメージが変わっていないときに
    前回の apk upgrade の結果が使い回され、修正版を取り込まないまま入れ替えだけが起きていた(saas-postgres の
    busybox が r31 のまま)。組み立てに失敗したら入れ替えない。入れ替えた後は部品の版を取り直して OSV で
    照合し直し、解消したかどうかを結果に書く(報告書の「自動対策」と通知に載る)。
    """
    found = [f for f in new if f["source"].startswith("docker:") and f.get("fix_available")]
    targets = sorted({f["source"].split(":", 1)[1] for f in found})
    targets = [t for t in targets if t in DOCKER_COMPOSE_DIRS]
    if not targets:
        return None
    if DRY or not AUTO_DOCKER:
        return f"(適用せず・SECWATCH_AUTO_DOCKER=0) 修正版のあるコンテナ: {' '.join(targets)} → 各 compose dir で build --pull --no-cache && up -d"
    results = []
    for t in targets:
        d = DOCKER_COMPOSE_DIRS[t]
        try:
            # Dockerfile(FROM 公式 + apk upgrade)がある compose は組み立て直して Alpine の修正版まで取り込む
            if os.path.exists(os.path.join(d, "Dockerfile")):
                step = "build"
                b = subprocess.run(["sudo", "-n", "docker", "compose", "build", "--pull", "--no-cache", "-q"],
                                   cwd=d, capture_output=True, text=True, timeout=900)
            else:
                step = "pull"
                b = subprocess.run(["sudo", "-n", "docker", "compose", "pull", "-q"], cwd=d, capture_output=True, text=True, timeout=600)
            if b.returncode != 0:
                err = (b.stderr or b.stdout or "").strip().splitlines()
                results.append(f"{t}: {step} 失敗 rc={b.returncode}(入れ替えていない)" + (f" {err[-1][:160]}" if err else ""))
                continue
            r = subprocess.run(["sudo", "-n", "docker", "compose", "up", "-d"], cwd=d, capture_output=True, text=True, timeout=300)
            if r.returncode != 0:
                results.append(f"{t}: {step} 済み・up 失敗 rc={r.returncode}")
                continue
            results.append(f"{t}: {step}+up rc=0・" + docker_recheck(t, [f for f in found if f["source"] == f"docker:{t}"]))
        except Exception as e:
            results.append(f"{t}: 失敗 {e}")
    return "; ".join(results)


def docker_recheck(c, found):
    """入れ替えた後のコンテナ c の部品を取り直し、found(このコンテナの新着)がまだ該当するかを照合し直す。"""
    try:
        eco, pkgs = alpine_packages(c)
    except Exception as e:
        return f"確認できず({e})"
    now = dict(pkgs)
    done, still, unknown = set(), set(), set()
    for f in found:
        v = now.get(f["package"])
        if v is None:
            done.add(f"{f['package']}(部品が無くなった)")
            continue
        label = f"{f['package']} {f['version']}→{v}" if v != f["version"] else f"{f['package']} {v}"
        ids = osv_ids(eco, f["package"], v)
        if ids is None:
            unknown.add(label)
        elif f.get("osv_id") in ids:
            still.add(label)
        else:
            done.add(label)
    out = []
    if done:
        out.append("解消 " + ", ".join(sorted(done)))
    if still:
        out.append("未解消 " + ", ".join(sorted(still)) + "(Alpine の配布に修正版がまだ届いていない可能性)")
    if unknown:
        out.append("照合できず " + ", ".join(sorted(unknown)))
    return "・".join(out) or "確認対象なし"


# ── Claude Code による無人調査 ───────────────────────────────────────────
def claude_investigate(new_high, report_path):
    if DRY or NO_CLAUDE or not CLAUDE_INVESTIGATE or not new_high:
        return None
    prompt = (
        f"あなたは VPS tk2-228-23810 の保守担当です。secwatch({LABEL})が新しく見つけた高・重大の脆弱性を調査してください。"
        + ("JP1 は別の VPS(Ubuntu 24.04)で、~/jp1-remote(REMOTE_MANAGEMENT.md・アプリの正本)と台帳 docs/security/findings-jp1-20261120.json に記録があります。"
           "JP1 の中は見られないので、記録と部品の情報から判断してください。" if LABEL == "JP1" else "") +
        "対象の環境は docs/security(台帳 findings-20261026.json)とメモリ(~/.claude/projects/-home-debian-workspace/memory)に記録があります。"
        "それぞれについて、(1) この環境で実際にその機能・経路が使われ露出しているか、(2) 今すぐできる緩和策(設定・無効化・ファイアウォール等)、"
        "(3) 恒久対策(更新の見込み)、(4) 緊急度の判断(今夜中/今週/次回更新で可)を、日本語で簡潔にまとめてください。"
        "変更は加えず、調査と提案だけを行ってください。最後に 3 行以内の要約を『要約:』で始めて書いてください。\n\n"
        "新しい高・重大の脆弱性(JSON):\n" + json.dumps(new_high[:30], ensure_ascii=False, indent=1)
    )
    cmd = [CLAUDE_BIN, "-p", prompt, "--output-format", "json",
           "--settings", json.dumps({"disableAllHooks": True}),
           "--allowedTools", "Read,Grep,Glob,WebFetch,WebSearch,Bash(dpkg-query *),Bash(dpkg -l*),Bash(apt-cache *),Bash(systemctl status *),Bash(systemctl is-active *),Bash(ss *),Bash(ls *),Bash(cat *),Bash(grep *),Bash(debsecan *),Bash(sudo docker ps*),Bash(sudo docker exec * apk info*)"]
    try:
        r = subprocess.run(cmd, cwd=CLAUDE_CWD, capture_output=True, text=True, timeout=1500)
        d = json.loads(r.stdout)
        text = d.get("result", "") or ""
        cost = d.get("total_cost_usd")
        with open(report_path, "a", encoding="utf-8") as f:
            f.write(f"\n\n## Claude Code による調査(無人・費用 ${cost})\n\n{text}\n")
        return text
    except Exception as e:
        log(f"claude investigate failed: {e}")
        return f"(調査の起動に失敗: {e})"


# ── 本体 ──────────────────────────────────────────────────────────────────
def main():
    t0 = now_jst()
    state = load_state()
    seen = state.setdefault("seen", {})
    first_run = not seen   # 初回は全件を「既知」として取り込む(基準作成)。無人調査は行わない
    vcache = state.setdefault("vulns", {})
    findings = []

    # Debian(VPS)
    vps = run_debsecan(VPS_SUITE) if CHECK_DEBIAN else []
    findings += vps
    if CHECK_DEBIAN:
        log(f"VPS debsecan: {len(vps)} 件(修正版あり {sum(1 for f in vps if f['fix_available'])})")

    # Debian(受信機)
    rs, runit = receiver_status_file()
    if rs:
        rcv = run_debsecan(RECEIVER_SUITE, rs)
        for f in rcv:
            f["source"] = f"receiver-{RECEIVER_SUITE}"
        findings += rcv
        log(f"受信機 debsecan({runit}): {len(rcv)} 件")

    # OSV
    queries = npm_inventory() + pip_inventory() + alpine_inventory() + ubuntu_remote_inventory()
    hits = osv_batch(queries)
    eco_of = {(l, n, v): e for (l, e, n, v) in queries}
    log(f"OSV: {len(queries)} 部品 → 該当 {len(hits)} 部品")
    for (label, name, ver), ids in hits.items():
        for vid in ids:
            info = osv_detail(vid, vcache)
            if not info:
                continue
            fixed = fixed_for(info, eco_of.get((label, name, ver), ""), name, ver)
            findings.append({"source": label, "package": name, "version": ver, "id": info["cve"] or vid, "osv_id": vid,
                             "title": info["summary"], "level": info["level"], "score": info["score"],
                             "remote": None, "fix_available": bool(fixed), "fixed_in": fixed})

    # 差分
    now_iso = t0.isoformat(timespec="minutes")
    new = []
    for f in findings:
        key = f"{f['source']}|{f['package']}|{f['id']}"
        if key not in seen:
            seen[key] = now_iso
            new.append(f)
    node_new = node_feed(state)

    # Debian 公式以外の配布元の新しい版(知らせるだけ)。前回知らせた版から変わったものが新着。初回は全部を新着として知らせる
    tp = thirdparty_updates() if CHECK_DEBIAN else []
    tp_first = "thirdparty" not in state
    tp_seen = state.get("thirdparty", {})
    tp_new = [x for x in tp if tp_seen.get(x["package"]) != x["candidate"]]
    state["thirdparty"] = {x["package"]: x["candidate"] for x in tp}
    log(f"配布元(Debian 公式以外)の新しい版: {len(tp)} 件(新着 {len(tp_new)})")

    # apt のセキュリティの配布元から入れられる更新(知らせるだけ・自動では入れない)。差分の考え方は thirdparty と同じ
    su = security_updates()
    su_failed = su is None
    su = su or []
    su_first = "secupd" not in state
    su_seen = state.get("secupd", {})
    su_new = [] if su_failed else [x for x in su if su_seen.get(x["package"]) != x["candidate"]]
    if not su_failed:
        state["secupd"] = {x["package"]: x["candidate"] for x in su}
    log("apt のセキュリティ更新: 取得できず(前回の記録のまま)" if su_failed else f"apt のセキュリティ更新が残っている: {len(su)} 件(新着 {len(su_new)})")

    # 対策(Debian の修正版)
    apt_result = apply_debian_fixes(findings) if CHECK_DEBIAN else None

    # docker イメージの更新(Alpine の修正版がある場合・任意)。報告書に結果を載せるためここで行う
    docker_result = apply_docker_updates(new) if new else None

    # 集計
    def lv(f):
        return (f.get("level") or "unknown").lower()
    new_high = [f for f in new if lv(f) in HIGH_LEVELS or f.get("remote") and f["source"].startswith("debian")]
    by_level = {}
    for f in new:
        by_level[lv(f)] = by_level.get(lv(f), 0) + 1
    total_by_src = {}
    for f in findings:
        total_by_src[f["source"]] = total_by_src.get(f["source"], 0) + 1

    # 報告書
    os.makedirs(REPORT_DIR, exist_ok=True)
    report_path = os.path.join(REPORT_DIR, t0.strftime("%Y-%m-%d_%H%M") + ".md")
    lines = [f"# secwatch 報告({LABEL}) {t0.strftime('%Y-%m-%d %H:%M')} JST", "",
             f"- 照合した部品: " + ("Debian(VPS) / " if CHECK_DEBIAN else "") + (f"受信機({runit or '取得不可'}) / " if RECEIVER_UNITS else "") +
             f"OSV {len(queries)} 部品 / Node.js フィード",
             f"- 新しい脆弱性: {len(new)} 件 " + (", ".join(f"{k} {v}" for k, v in sorted(by_level.items())) if new else "なし"),
             f"- 自動対策: {apt_result or 'なし'}" + (f" / docker: {docker_result}" if docker_result else ""),
             f"- 入れていないセキュリティ更新: " + ("取得できず" if su_failed else f"{len(su)} 件"), ""]
    if new:
        lines += ["## 新しい脆弱性", "", "| 区分 | 部品 | 版 | ID | 深刻度 | 修正版 | 内容 |", "|---|---|---|---|---|---|---|"]
        for f in sorted(new, key=lambda x: (x.get("score") or 0), reverse=True)[:200]:
            fix = ", ".join((f.get("fixed_in") or [])[:4]) or ("あり" if f.get("fix_available") else "まだ無い")
            lines.append(f"| {f['source']} | {f['package']} | {f['version']} | {f['id']} | {lv(f)}{'('+str(f.get('score'))+')' if f.get('score') else ''}{' 遠隔' if f.get('remote') else ''} | {fix} | {(f.get('title') or '')[:80].replace('|','/')} |")
        lines.append("")
    if node_new:
        lines += ["## Node.js の脆弱性のお知らせ(新着)", ""] + [f"- {n['title']} {n['link']}" for n in node_new] + [""]
    if tp:
        lines += ["## Debian 公式以外の配布元の新しい版(自動では入れない・夜に手で更新)", "",
                  "| 部品 | 今の版 | 新しい版 | 配布元 | 新着 | リリースノート |", "|---|---|---|---|---|---|"]
        for x in tp:
            lines.append(f"| {x['package']} | {x['installed']} | {x['candidate']} | {x['origin']} | {'○' if x in tp_new else ''} | {RELEASE_NOTES.get(x['package'], '')} |")
        lines += ["", "更新: `sudo apt-get install --only-upgrade <部品>`(docker の部品は docker が再起動し、Caddy・FlightLog・PostgreSQL が数十秒止まる)", ""]
    if su:
        lines += ["## セキュリティ更新が残っている(apt の -security の配布元)", "",
                  "| 部品 | 今の版 | 新しい版 | 配布元 | 新着 |", "|---|---|---|---|---|"]
        for x in su:
            lines.append(f"| {x['package']} | {x['installed']} | {x['candidate']} | {x['suite']} | {'○' if x in su_new else ''} |")
        lines.append("")
    lines += ["## 全体", ""] + [f"- {k}: {v} 件(未修正の低緊急度を含む)" for k, v in sorted(total_by_src.items())]
    open(report_path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    json.dump({"at": now_iso, "new": new, "node_new": node_new, "apt": apt_result, "docker": docker_result, "totals": total_by_src, "thirdparty": tp, "thirdparty_new": tp_new,
               "secupd": su, "secupd_new": su_new},
              open(os.path.join(REPORT_DIR, "latest.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    save_state(state)

    # Claude の調査(初回=基準作成では行わない)
    claude_text = claude_investigate(new_high, report_path) if (new_high and not first_run) else None

    # 通知
    if new or node_new or tp_new or su_new or (apt_result and not apt_result.startswith("(適用せず)")):
        top = sorted(new, key=lambda x: (x.get("score") or (9 if lv(x) == 'critical' else 7 if lv(x) == 'high' else 0)), reverse=True)[:6]
        body = [f"新しい脆弱性 {len(new)} 件" + (" (" + ", ".join(f"{k} {v}" for k, v in sorted(by_level.items())) + ")" if new else "")]
        for f in top:
            body.append(f"- [{lv(f)}] {f['source']} {f['package']} {f['id']}")
        if node_new:
            body.append(f"Node.js お知らせ {len(node_new)} 件: " + "; ".join(n["title"] for n in node_new[:3]))
        if tp_new:
            body.append(("配布元の見張りを開始。今の新しい版" if tp_first else "配布元(Docker 等)の新しい版") +
                        f" {len(tp_new)} 件(自動では入れない・夜に更新): " +
                        ", ".join(f"{x['package']} {x['installed']}→{x['candidate']}" for x in tp_new[:6]))
        if su_new:
            body.append(f"入れていないセキュリティ更新 {len(su)} 件(新着 {len(su_new)})" + ("(見張りを開始)" if su_first else "") + ": " +
                        ", ".join(f"{x['package']} {x['installed']}→{x['candidate']}" for x in su_new[:6]) +
                        (" 無人更新が次の朝に入れる予定" if UBUNTU_REMOTE else ""))
        if apt_result:
            body.append(f"自動対策: {apt_result}")
        if docker_result:
            body.append(f"docker: {docker_result}")
        if first_run:
            body.insert(0, "初回(基準作成)。以後はこの時点より後に現れたものだけを知らせます")
        if claude_text:
            m = re.search(r"要約[:：]\s*(.+)", claude_text, re.S)
            body.append("調査の要約: " + (m.group(1) if m else claude_text)[:700].strip())
        body.append(f"報告書: {report_path}")
        prio = "high" if new_high else "default"
        notify(f"secwatch{'' if LABEL == 'VPS' else ' ' + LABEL}: " + ("要確認(高・重大あり)" if new_high else "新着あり"), "\n".join(body), prio, "shield")
    log(f"done: new={len(new)} high={len(new_high)} node_new={len(node_new)} report={report_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
