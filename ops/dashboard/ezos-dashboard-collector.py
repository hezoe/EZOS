#!/usr/bin/env python3
"""EZOS ダッシュボードの値を集める係(root で常駐・AI は使わない・2026-12-04)。

数秒ごとに /run/ezos-dashboard/status.json(root:<EZOS の利用者のグループ> 0640)を書き直す。
EZOS(debian で動く)はこのファイルを読んで画面に出すだけ(EZOS に root の権限は要らない)。

書き出すのは集計した値だけ。IP アドレス・通知のトピック・鍵・パスワードなどの秘密の値は入れない。
問題は {level, cat, code, target, args} の形で出し、文言は画面(EZOS の i18n)が日本語・英語・ヘブライ語にする。

集める間隔(重いものほど間をあける):
  5 秒   CPU・メモリ・スワップ・ロード・ネット・ディスク
  15 秒  systemd のユニット・docker のコンテナ
  30 秒  サービスの応答(HTTP)
  60 秒  アクセス記録(Caddy)・secguard・見張りの失敗回数・別ホスト・受信機・バックアップ・失敗したユニット
  5 分   リポジトリ(未コミット・未 push)・セキュリティの対象のサイトの応答と台帳の対応待ち
  1 時間 apt の更新の有無
  6 時間 証明書の残り日数

設定(どれも無くても動く):
  /var/lib/ezos-registry/registry.json  サービスの一覧・証明書の確認先の正(自動発見+登録コマンド・ezos-registry が作る)。
                             無いときは作り直さず、要対応に registry_missing を 1 件出す
  /etc/ezos-dashboard.json   配置(まとまり・つながり(links)・土台の名前・セキュリティの対象など)
  /etc/service-watchdog.conf BACKUP_* / しきい値(service-watchdog と同じ値を使う)
  /etc/remote-host-watch.conf REMOTE_HOSTS(別ホストの名前)
  /etc/ezos-dashboard.json の secTargets・secLedger セキュリティの対象(サーバーとサイト)の一覧と、セキュリティ台帳の場所(保留分の一覧も出す・2026-12-26)

使い方: ezos-dashboard-collector.py [--once](1 回だけ集めて標準出力に JSON を出す・試験用)
"""
import glob
import grp
import hashlib
import json
import os
import pwd
import re
import shlex
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

VERSION = 1
OUT_DIR = os.environ.get("EZDASH_OUT_DIR", "/run/ezos-dashboard")
STATE_DIR = os.environ.get("EZDASH_STATE_DIR", "/var/lib/ezos-dashboard")
DASH_CONF = os.environ.get("EZDASH_CONF", "/etc/ezos-dashboard.json")
WATCHDOG_CONF = "/etc/service-watchdog.conf"
REMOTE_CONF = "/etc/remote-host-watch.conf"
REMOTE_STATE = "/var/lib/remote-host-watch"
HSWATCH_STATE = "/run/catvpn-hs-watch.json"
HSWATCH_CONF = "/etc/catvpn-hs-watch.conf"
SECGUARD_DIR = "/var/lib/secguard"
REGISTRY = os.environ.get("EZDASH_REGISTRY", "/var/lib/ezos-registry/registry.json")   # サービスの一覧の正(ezos-registry が作る)
GUARDS_FILE = os.environ.get("EZDASH_GUARDS", os.path.join(SECGUARD_DIR, "guards.json"))   # secguard が書く見張りの状態
PROBE_UA = "ezos-dashboard-probe/1"
ONCE = "--once" in sys.argv

# 何もしないときの見張り役のユニット(存在するものだけ出す)
DEFAULT_WATCHERS = ["secguard.service", "service-watchdog.timer", "vps-healthcheck.timer", "remote-host-watch.timer",
                    "secwatch.timer", "secwatch-jp1.timer", "catvpn-hs-watch.timer", "db-backup.timer",
                    "offsite-backup.timer", "cert-renewal-check.timer"]


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, file=sys.stderr, flush=True)


def run(cmd, timeout=15, user=None):
    """コマンドを動かして標準出力を返す(失敗は None)。user を渡すとその利用者に切り替えて動かす
    (runuser と違い PAM を通らないので、呼ぶたびに認証の記録が増えない)。"""
    kw = {}
    if user:
        try:
            pw = pwd.getpwnam(user)
        except KeyError:
            return None
        kw = {"user": pw.pw_uid, "group": pw.pw_gid, "extra_groups": [],
              "env": {"HOME": pw.pw_dir, "USER": user, "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}, "cwd": "/"}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


def read(path, default=None):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return default


# ── 設定 ──────────────────────────────────────────────────────────────────────
def parse_shell_conf(text):
    """bash の設定ファイルから KEY=値 と KEY=( "…" "…" ) を読む(実行はしない)。"""
    out = {}
    if not text:
        return out
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        m = re.match(r'^([A-Z_][A-Z0-9_]*)=\($', line) or re.match(r'^([A-Z_][A-Z0-9_]*)=\((.*)\)\s*(#.*)?$', line)
        if m and line.endswith("("):
            key, arr = m.group(1), []
            i += 1
            while i < len(lines) and lines[i].strip() != ")":
                t = lines[i].strip()
                if t and not t.startswith("#"):
                    try:
                        arr += shlex.split(t, comments=True)
                    except ValueError:
                        pass
                i += 1
            out[key] = arr
        elif m:
            try:
                out[m.group(1)] = shlex.split(m.group(2), comments=True)
            except ValueError:
                out[m.group(1)] = []
        else:
            m = re.match(r'^([A-Z_][A-Z0-9_]*)=(.*)$', line)
            if m:
                try:
                    v = shlex.split(m.group(2), comments=True)
                    out[m.group(1)] = v[0] if len(v) == 1 else " ".join(v)
                except ValueError:
                    out[m.group(1)] = m.group(2)
        i += 1
    return out


def num(v, d):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def load_registry():
    """/var/lib/ezos-registry/registry.json(無い・壊れているときは None)。"""
    txt = read(REGISTRY)
    if not txt:
        return None
    try:
        d = json.loads(txt)
    except ValueError:
        log("台帳の書式違い:", REGISTRY)
        return None
    return d if isinstance(d, dict) and isinstance(d.get("services"), list) else None


def ident(v, n=40):
    """外から来た名前・id の検査(英数字と _ . - だけ・長さ n まで)。通れば str を、違えば None を返す。"""
    return v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,%d}" % n, v) else None


def strs(v, n, width=60):
    return [str(x)[:width] for x in v][:n] if isinstance(v, list) else []


class Conf:
    """設定(5 分ごとに読み直す)。サービスの一覧と証明書の確認先は台帳から、配置は /etc/ezos-dashboard.json から。"""

    # つながり(依存)の id: サービスの id、または土台の札 @vps・@security・@receivers・@host:<別ホスト名>
    NODE_ID = re.compile(r"(?:[A-Za-z0-9_.-]{1,40}|@(?:vps|security|receivers|host:[A-Za-z0-9_.-]{1,40}))")

    def __init__(self):
        self.load()

    def load(self):
        try:
            self.dash = json.loads(read(DASH_CONF, "{}") or "{}")
        except ValueError as e:
            log("設定の書式違い:", DASH_CONF, e)
            self.dash = {}
        self.wd = parse_shell_conf(read(WATCHDOG_CONF, ""))
        self.remote = parse_shell_conf(read(REMOTE_CONF, ""))
        self.hs = parse_shell_conf(read(HSWATCH_CONF, ""))
        self.registry = load_registry()
        self.services = [s for s in map(registry_service, (self.registry or {}).get("services", [])[:300]) if s]

    def cert_hosts(self):
        """証明書の残り日数を見るホスト名(台帳の certHosts)。"""
        hosts = (self.registry or {}).get("certHosts")
        return [h for h in hosts if isinstance(h, str) and re.fullmatch(r"[A-Za-z0-9.-]{1,120}", h)] if isinstance(hosts, list) else []

    def links(self):
        """画面に線で描くつながり。{from: 使う側, to: 使われる側, label: 何を}。書式の違うものは捨てる。"""
        out = []
        for l in self.dash.get("links", [])[:100]:
            if not isinstance(l, dict):
                continue
            f, t = str(l.get("from", "")), str(l.get("to", ""))
            if f != t and self.NODE_ID.fullmatch(f) and self.NODE_ID.fullmatch(t):
                # rev: 矢印だけ逆向き(送り込みなど、データが届く向きを見せたいとき)。依存・影響の扱いは from/to のまま
                out.append({"from": f, "to": t, "label": str(l.get("label", ""))[:30],
                            **({"chain": False} if l.get("chain") is False else {}),
                            **({"rev": True} if l.get("rev") else {})})
        return out

    def groups(self):
        out = []
        for g in self.dash.get("groups", [])[:20]:
            if isinstance(g, dict) and ident(str(g.get("id", "")), 20):
                out.append({"id": g["id"], "label": str(g.get("label", g["id"]))[:30],
                            "order": [str(x) for x in (g.get("order") or [])[:40] if self.NODE_ID.fullmatch(str(x))],
                            "outline": bool(g.get("outline")),   # 別枠(外部システムなど): 枠線で区別して描く
                            "beside": [str(x) for x in (g.get("beside") or [])[:5] if ident(str(x), 20)]})   # この段を beside の段の右に縦に並べる
        return out

    def node_groups(self):
        """土台の札をまとまり(レーン)に入れる指定 {@receivers: "receiver"}。"""
        ng = self.dash.get("nodeGroups")
        return {k: str(v)[:20] for k, v in ng.items() if isinstance(k, str) and k.startswith("@") and self.NODE_ID.fullmatch(k)} \
            if isinstance(ng, dict) else {}

    def host_names(self):
        """土台の札の表示名 {"@vps": "EZOS-VPS1", "jp1": "JP1-VPS"}。キーは "@vps" か別ホスト名。"""
        hn = self.dash.get("hostNames")
        return {str(k)[:41]: str(v)[:30] for k, v in hn.items() if isinstance(v, str) and (k == "@vps" or ident(k))} \
            if isinstance(hn, dict) else {}


def registry_service(r):
    """台帳(registry.json)の services の 1 件を画面用の辞書にする。書式の違う項目は None。"""
    if not isinstance(r, dict) or not ident(r.get("id")):
        return None
    remote = ident(r.get("remote")) or ""
    host = r.get("host")
    host = host if host in ("", "@vps") or ident(host) else None
    pr = r.get("probe")
    probe = {k: pr[k] for k in ("url", "min", "max", "substr", "every", "bust") if k in pr} \
        if isinstance(pr, dict) and re.match(r"^https?://", str(pr.get("url", ""))) else None
    l7 = str(r.get("l7") or "")
    g = r.get("guard") if isinstance(r.get("guard"), dict) else {}
    group = ident(g.get("group"), 30) or ""
    return {"id": r["id"], "name": str(r.get("name") or r["id"])[:40], "icon": str(r.get("icon", ""))[:4], "host": host,
            "group": str(r.get("group") or "public")[:20], "url": str(r.get("url") or ""), "desc": str(r.get("desc", ""))[:80],
            "watchdog": r.get("watchdog") or None, "probe": probe, "units": [] if remote else strs(r.get("units"), 20),
            "containers": strs(r.get("containers"), 20), "logs": strs(r.get("logs"), 10), "repo": str(r.get("repo") or ""),
            "remote": remote, "feed": str(r.get("feed") or "")[:40] if remote else "",
            "remoteUnits": strs(r.get("remoteUnits"), 10) if remote else [],
            # L7 の確認が無い理由(no-listener・remote-only など)。形の合わないものは no-probe
            "l7": {"kind": "http"} if probe else {"kind": "none", "reason": l7 if re.fullmatch(r"[a-z0-9-]{1,30}", l7) and l7 != "http" else "no-probe"},
            "guardReg": {"group": group, "state": g.get("state") if g.get("state") in ("enforce", "learning", "none") else "none",
                         "learnUntil": int(num(g.get("learnUntil"), 0)), "reason": str(g.get("reason") or "")[:30]},
            "certs": [h for h in strs(r.get("certs"), 10, 120) if re.fullmatch(r"[A-Za-z0-9.-]{1,120}", h)],
            "origin": "discovered" if r.get("origin") == "discovered" else "manual", "firstSeen": int(num(r.get("firstSeen"), 0))}


# ── 値の入れ物(前回の値・履歴) ─────────────────────────────────────────────
class Ring:
    def __init__(self, n):
        self.n, self.v = n, []

    def add(self, x):
        self.v.append(x)
        if len(self.v) > self.n:
            del self.v[0]


# 集めた値の置き場(各 collect_* が自分の欄だけを書き、judge/build が読む。重い欄は別の糸が丸ごと差し替える)
S = {
    "res": {}, "res_hist": {"cpu": Ring(120), "mem": Ring(120), "rx": Ring(120)},   # 30 秒ごと×120=1 時間
    "units": {}, "containers": [], "probes": {}, "security": {}, "commits": [], "others": {},
    "updates": {}, "certs": [], "watchdog": {}, "ts": {}, "guards": {}, "remote": {},
    "secprobes": {}, "secledger": None, "secpending": None,
}
_prev = {"cpu": None, "net": None, "unit_cpu": {}}


def due(name, sec):
    t = time.time()
    if t - S["ts"].get(name, 0) >= sec:
        S["ts"][name] = t
        return True
    return False


# ── 5 秒: 資源 ────────────────────────────────────────────────────────────────
def collect_resources(conf):
    r = {}
    st = (read("/proc/stat", "") or "").splitlines()
    if st:
        v = [int(x) for x in st[0].split()[1:]]
        idle, total = v[3] + (v[4] if len(v) > 4 else 0), sum(v)
        p = _prev["cpu"]
        if p and total > p[1]:
            r["cpu"] = round(100 * (1 - (idle - p[0]) / (total - p[1])), 1)
        _prev["cpu"] = (idle, total)
    r["ncpu"] = os.cpu_count() or 1
    la = (read("/proc/loadavg", "") or "0 0 0").split()
    r["load"] = [float(x) for x in la[:3]]
    mi = {}
    for line in (read("/proc/meminfo", "") or "").splitlines():
        k, _, v = line.partition(":")
        mi[k] = int(v.split()[0]) if v.split() else 0
    tot, av = mi.get("MemTotal", 0), mi.get("MemAvailable", 0)
    st_, sf = mi.get("SwapTotal", 0), mi.get("SwapFree", 0)
    r["mem"] = {"totalMB": tot // 1024, "availMB": av // 1024, "usedPct": round(100 * (tot - av) / tot, 1) if tot else 0}
    r["swap"] = {"totalMB": st_ // 1024, "usedMB": (st_ - sf) // 1024, "usedPct": round(100 * (st_ - sf) / st_, 1) if st_ else 0}
    disks = []
    seen = set()
    for line in (read("/proc/mounts", "") or "").splitlines():
        f = line.split()
        if len(f) < 3 or f[2] not in ("ext4", "ext3", "xfs", "btrfs", "vfat") or f[0] in seen:
            continue
        if f[1].startswith(("/boot/efi", "/snap", "/var/lib/docker")):
            continue
        seen.add(f[0])
        try:
            sv = os.statvfs(f[1])
        except OSError:
            continue
        size, free = sv.f_blocks * sv.f_frsize, sv.f_bavail * sv.f_frsize
        if size <= 0:
            continue
        used = size - sv.f_bfree * sv.f_frsize
        disks.append({"mount": f[1], "sizeGB": round(size / 1e9, 1), "availGB": round(free / 1e9, 1),
                      "usedPct": round(100 * used / (used + free), 1) if used + free else 0})
    r["disks"] = disks
    rx = tx = 0
    for line in (read("/proc/net/dev", "") or "").splitlines()[2:]:
        name, _, rest = line.partition(":")
        name = name.strip()
        if name == "lo" or name.startswith(("veth", "br-", "docker")):
            continue
        f = rest.split()
        if len(f) >= 9:
            rx += int(f[0]); tx += int(f[8])
    now = time.time()
    p = _prev["net"]
    if p and now > p[2]:
        r["net"] = {"rxBps": max(0, int((rx - p[0]) / (now - p[2]))), "txBps": max(0, int((tx - p[1]) / (now - p[2])))}
    _prev["net"] = (rx, tx, now)
    up = (read("/proc/uptime", "0") or "0").split()
    r["uptimeSec"] = int(float(up[0])) if up else 0
    r["rebootRequired"] = os.path.exists("/run/reboot-required")
    S["res"] = r
    if due("res_hist", 30):
        h = S["res_hist"]
        h["cpu"].add(r.get("cpu", 0)); h["mem"].add(r["mem"]["usedPct"])
        h["rx"].add(r.get("net", {}).get("rxBps", 0))


# ── 15 秒: ユニット・コンテナ ────────────────────────────────────────────────
def watcher_units(conf):
    return [u for u in conf.dash.get("watchers", DEFAULT_WATCHERS) if re.fullmatch(r"[A-Za-z0-9@_.:-]{1,80}", str(u))]


def collect_units(conf):
    names = []
    for s in conf.services:
        names += [u if "." in u else u + ".service" for u in s["units"]]
    names += watcher_units(conf)
    names = [n for n in dict.fromkeys(names) if re.fullmatch(r"[A-Za-z0-9@_.:-]{1,80}", n)]
    if not names:
        return
    out = run(["systemctl", "show", "--no-pager", "-p", "Id,LoadState,ActiveState,SubState,NRestarts,MemoryCurrent,"
               "CPUUsageNSec,ActiveEnterTimestamp,LastTriggerUSec"] + names, timeout=10) or ""
    now = time.time()
    units = {}
    for block in out.strip().split("\n\n"):
        d = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        uid = d.get("Id")
        if not uid or d.get("LoadState") == "not-found":
            continue
        mem = d.get("MemoryCurrent", "")
        cpu_ns = int(d["CPUUsageNSec"]) if d.get("CPUUsageNSec", "").isdigit() else None
        cpu_pct = None
        pv = _prev["unit_cpu"].get(uid)
        if cpu_ns is not None and pv and now > pv[1]:
            cpu_pct = round(max(0, (cpu_ns - pv[0]) / 1e9 / (now - pv[1]) * 100), 1)
        if cpu_ns is not None:
            _prev["unit_cpu"][uid] = (cpu_ns, now)
        units[uid] = {"active": d.get("ActiveState"), "sub": d.get("SubState"),
                      "restarts": int(d["NRestarts"]) if d.get("NRestarts", "").isdigit() else None,
                      "memMB": int(int(mem) / 1048576) if mem.isdigit() else None, "cpuPct": cpu_pct,
                      "since": d.get("ActiveEnterTimestamp") or "", "lastTrigger": d.get("LastTriggerUSec") or ""}
    S["units"] = units


def collect_containers(conf):
    out = run(["docker", "ps", "-a", "--format", "{{json .}}"], timeout=10)
    if out is None:
        S["containers"] = None
        return
    cs = []
    for line in out.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        status = d.get("Status", "")
        health = "healthy" if "(healthy)" in status else "unhealthy" if "(unhealthy)" in status else \
            "starting" if "health: starting" in status else ""
        cs.append({"name": d.get("Names", "")[:60], "state": d.get("State", ""), "status": status[:60], "health": health})
    S["containers"] = cs


# ── 30 秒: 応答 ──────────────────────────────────────────────────────────────
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


# 証明書の束(CA)は 1 回だけ読んで使い回す(問い合わせのたびに読むと、同時の問い合わせで 1 本あたり数百 ms〜数秒に膨らみ、
# 応答の時間が実際より遅く出ていた・2026-12-26)。証明書とホスト名の検証は既定のとおり行う
_opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def probe_one(p):
    url = str(p.get("url", ""))
    if not re.match(r"^https?://", url):
        return None
    if p.get("bust"):   # 前段のキャッシュ(CDN)が答えを溜めるサイトは、毎回違う問い合わせ文字列を付けて本体まで届かせる
        url += ("&" if "?" in url else "?") + "_ezos=" + str(int(time.time() * 1000))
    t0 = time.time()
    code, body, err = None, b"", None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": PROBE_UA})
        with _opener.open(req, timeout=6) as r:
            code, body = r.status, r.read(65536)
    except urllib.error.HTTPError as e:
        code = e.code
        try:
            body = e.read(65536)
        except Exception:
            body = b""
    except Exception as e:
        err = type(e).__name__
    ms = int((time.time() - t0) * 1000)
    lo, hi = int(p.get("min", 200) or 200), int(p.get("max", 399) or 399)
    ok = code is not None and lo <= code <= hi
    sub = p.get("substr") or ""
    if ok and sub and sub.encode() not in body:
        ok, err = False, "content"
    return {"ok": ok, "code": code, "ms": ms, "err": err, "at": int(time.time())}


def collect_probes(conf):
    # probe.every(秒・30〜3600)で確かめる間隔をサービスごとに延ばせる(相手が共有サーバーの本番などで、30 秒ごとは多すぎるとき)
    now, items = time.time(), []
    for s in conf.services:
        p = s.get("probe")
        if not isinstance(p, dict):
            continue
        every = max(30, min(3600, int(num(p.get("every"), 30))))
        if now - (S["probes"].get(s["id"]) or {}).get("at", 0) < every - 5:
            continue
        items.append((s["id"], p))
    if not items:
        return
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as ex:
        res = dict(zip([i for i, _ in items], ex.map(lambda x: probe_one(x[1]), items)))
    for sid, r in res.items():
        if r is None:
            continue
        prev = S["probes"].get(sid, {})
        hist = prev.get("hist", [])[-59:] + [r["ms"] if r["ok"] else -1]
        r["hist"] = hist
        S["probes"][sid] = r


# ── 60 秒: アクセス記録 ──────────────────────────────────────────────────────
class AccessTail:
    """Caddy の JSON のアクセス記録(<名前>.access.log)を続きから読み、1 分ごとの件数を 24 時間ぶん持つ。"""

    def __init__(self, logdir):
        self.dir = logdir
        self.pos = {}          # path -> (inode, offset)
        self.min = {}          # site -> {minute: [n, 5xx, 4xx]}
        self.uniq = {}         # site -> {hour: set(ip のハッシュ)}
        self.salt = os.urandom(8)

    def load(self, st):
        try:
            self.pos = {k: tuple(v) for k, v in st.get("pos", {}).items()}
            self.min = {s: {int(m): v for m, v in d.items()} for s, d in st.get("min", {}).items()}
            # 訪問者の推計は塩付きハッシュだけを残す(IP は残さない)。再起動で数が 0 に戻らないように塩も引き継ぐ
            if st.get("salt") and st.get("uniq"):
                self.salt = bytes.fromhex(st["salt"])
                self.uniq = {s: {int(h): {bytes.fromhex(x) for x in v} for h, v in d.items()} for s, d in st["uniq"].items()}
        except Exception:
            self.pos, self.min = {}, {}

    def dump(self):
        return {"pos": self.pos, "min": {s: {str(m): v for m, v in d.items()} for s, d in self.min.items()},
                "salt": self.salt.hex(), "uniq": {s: {str(h): [x.hex() for x in v] for h, v in d.items()} for s, d in self.uniq.items()}}

    def poll(self):
        now = time.time()
        cutoff = int(now // 60) - 24 * 60
        for path in glob.glob(os.path.join(self.dir, "*.access.log")):
            site = os.path.basename(path)[:-len(".access.log")]
            try:
                stt = os.stat(path)
            except OSError:
                continue
            ino, off = self.pos.get(path, (None, 0))
            if ino != stt.st_ino or off > stt.st_size:
                off = 0          # 新しいファイル(回された)・初回は頭から(24 時間より前は数えない)
            if stt.st_size - off > 200 * 1024 * 1024:
                off = stt.st_size - 200 * 1024 * 1024
            try:
                with open(path, "rb") as f:
                    f.seek(off)
                    data = f.read(stt.st_size - off)
            except OSError:
                continue
            last_nl = data.rfind(b"\n")
            if last_nl < 0:
                continue
            chunk, off = data[:last_nl], off + last_nl + 1
            self.pos[path] = (stt.st_ino, off)
            mins = self.min.setdefault(site, {})
            uq = self.uniq.setdefault(site, {})
            for line in chunk.split(b"\n"):
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                ts = o.get("ts")
                if not isinstance(ts, (int, float)):
                    continue
                m = int(ts // 60)
                if m < cutoff:
                    continue
                req = o.get("request") or {}
                ua = ""
                h = req.get("headers") or {}
                if isinstance(h, dict):
                    u = h.get("User-Agent")
                    ua = (u[0] if isinstance(u, list) and u else u) or ""
                if ua.startswith(("curl/", PROBE_UA)):
                    continue     # 見張りの確認は数えない
                st_ = int(o.get("status") or 0)
                b = mins.setdefault(m, [0, 0, 0])
                b[0] += 1
                if st_ >= 500:
                    b[1] += 1
                elif st_ >= 400:
                    b[2] += 1
                ip = req.get("client_ip") or req.get("remote_ip") or ""
                if ip:
                    uq.setdefault(m // 60, set()).add(hashlib.blake2b(ip.encode() + self.salt, digest_size=6).digest())
        for site in list(self.min):
            self.min[site] = {m: v for m, v in self.min[site].items() if m >= cutoff}
        for site in list(self.uniq):
            self.uniq[site] = {h: v for h, v in self.uniq[site].items() if h >= cutoff // 60}

    def summary(self):
        now_m = int(time.time() // 60)
        out = {}
        for site, mins in self.min.items():
            per_min = [mins.get(now_m - 59 + i, [0, 0, 0])[0] for i in range(60)]
            per_hour = [0] * 24
            e5 = e4 = tot = 0
            for m, v in mins.items():
                k = (now_m - m) // 60
                if 0 <= k < 24:
                    per_hour[23 - k] += v[0]
                tot += v[0]; e5 += v[1]; e4 += v[2]
            recent5xx = sum(mins.get(now_m - i, [0, 0, 0])[1] for i in range(10))
            uniq = set()
            for v in self.uniq.get(site, {}).values():
                uniq |= v
            out[site] = {"perMin": per_min, "perHour": per_hour, "total24h": tot, "err5xx24h": e5, "err4xx24h": e4,
                         "err5xx10m": recent5xx, "visitors24h": len(uniq)}
        return out


# ── 60 秒: セキュリティ ──────────────────────────────────────────────────────
IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}\b", re.I)


def mask(s, n=120):
    return IP_RE.sub("…", str(s or ""))[:n]


class Events:
    """secguard の events.jsonl を続きから読み、24 時間の種類別の件数と最近の出来事を持つ。"""

    def __init__(self):
        self.off, self.ino, self.items = 0, None, []

    def poll(self):
        path = os.path.join(SECGUARD_DIR, "events.jsonl")
        try:
            st = os.stat(path)
        except OSError:
            return
        if self.ino != st.st_ino or self.off > st.st_size:
            self.off, self.ino = 0, st.st_ino
        try:
            with open(path, "rb") as f:
                f.seek(self.off)
                data = f.read()
        except OSError:
            return
        nl = data.rfind(b"\n")
        if nl < 0:
            return
        self.off += nl + 1
        cutoff = time.time() - 7 * 86400
        for line in data[:nl].split(b"\n"):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if not isinstance(o.get("ts"), (int, float)) or o["ts"] < cutoff:
                continue
            k = str(o.get("kind", ""))[:30]
            if k in ("exec_container_start",):
                continue          # コンテナの起動手順(猶予の中)=ふだんの動き。数が多いので出さない
            summ = ""
            if k == "ban":
                summ = mask(o.get("reason") or "")
            elif k == "quarantine":
                summ = mask(f"{o.get('group', '')}: {o.get('why', '')}")
            elif k == "config_change":
                ps = [p for p in (o.get("paths") or []) if p and p != "(null)"]
                summ = mask(f"{os.path.basename(str(o.get('exe', '')))} {ps[0] if ps else ''}")
            elif k in ("listen_new", "egress_block", "container_block", "web_5xx_burst", "ssh_login", "exec_dangerous",
                       "exec_unknown", "exec_docker", "exec_learned"):
                summ = mask(o.get("detail") or o.get("why") or o.get("host") or o.get("exe") or "")
            self.items.append({"ts": int(o["ts"]), "kind": k, "summary": summ})
        self.items = [x for x in self.items if x["ts"] >= cutoff][-2000:]

    def summary(self):
        day = time.time() - 86400
        counts = {}
        for x in self.items:
            if x["ts"] >= day:
                counts[x["kind"]] = counts.get(x["kind"], 0) + 1
        recent = []
        for x in reversed(self.items):
            if x["kind"] == "config_change" and recent and recent[-1]["kind"] == "config_change" and recent[-1]["summary"] == x["summary"]:
                continue
            recent.append(x)
            if len(recent) >= 20:
                break
        return counts, recent


def collect_security(conf, events):
    sec = {}
    q = []
    for p in sorted(glob.glob(os.path.join(SECGUARD_DIR, "quarantine", "*"))):
        name = os.path.basename(p)
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", name):
            continue
        txt = read(p, "") or ""
        first = txt.splitlines()[0] if txt else ""
        q.append({"name": name, "since": int(os.path.getmtime(p)), "reason": mask(re.sub(r"^[0-9.]+\s*", "", first))})
    sec["quarantine"] = q
    try:
        bans = json.loads(read(os.path.join(SECGUARD_DIR, "bans.json"), "{}") or "{}")
        now = time.time()
        active = [v for v in bans.values() if isinstance(v, dict) and num(v.get("until"), 0) > now]
        reasons = {}
        for v in active:
            r = re.sub(r"\d+回", "", str(v.get("reason", "")))[:30]
            reasons[r] = reasons.get(r, 0) + 1
        sec["bans"] = {"active": len(active), "reasons": reasons}
    except ValueError:
        sec["bans"] = None
    events.poll()
    sec["events24h"], sec["recent"] = events.summary()
    sw = {}
    for name, path in (conf.dash.get("secwatch") or {"vps": "/home/debian/workspace/docs/security/secwatch/latest.json",
                                                      "jp1": "/home/debian/workspace/docs/security/secwatch-jp1/latest.json"}).items():
        try:
            d = json.loads(read(path, "") or "")
        except ValueError:
            continue
        new = d.get("new") or []
        sw[str(name)[:20]] = {"at": d.get("at"), "new": len(new),
                              "newHigh": sum(1 for x in new if str(x.get("level", "")).lower() in ("high", "critical")),
                              "total": sum(v for v in (d.get("totals") or {}).values() if isinstance(v, int))}
    sec["secwatch"] = sw
    failed = (run(["systemctl", "--failed", "--plain", "--no-legend", "--no-pager"], timeout=8) or "").splitlines()
    ignore = set(str(conf.wd.get("FAILED_UNITS_IGNORE", "")).split())
    sec["failedUnits"] = [l.split()[0] for l in failed if l.split() and l.split()[0] not in ignore][:20]
    S["security"] = sec


# ── 15 秒: secguard の見張りの状態(2026-12-28) ──────────────────────────────
# 台帳の guards(グループ → units・watchdog・learnUntil)に、secguard が書く guards.json の状態を重ねる。
# guards.json: {"groups": {"<グループ>": {"state": "enforce|learning|quarantined|none", "learnUntil": <秒>, "reason": "…"}}}
# (groups の入れ子が無い平らな形も読む)。無ければ台帳の値から決める。隔離は quarantine/ の名前とも突き合わせる。
def guard_state(g, runtime, quar_names, now):
    """グループ 1 つの状態 {state, daysLeft?, reason?}。state: enforce / learning / quarantined / none。"""
    names = {str(x) for x in (g.get("watchdog") or [])} | {str(u).removesuffix(".service") for u in (g.get("units") or [])}
    until = int(num(runtime.get("learnUntil", g.get("learnUntil")), 0))
    st = runtime.get("state") if runtime.get("state") in ("enforce", "learning", "quarantined", "none") else \
        ("learning" if until > now else "enforce")
    if names & quar_names:
        st = "quarantined"
    if st == "learning" and until <= now:   # 学習の期限が過ぎたら有効
        st = "enforce"
    out = {"state": st}
    if st == "learning":
        out["daysLeft"] = max(1, -(-int(until - now) // 86400))
    if runtime.get("reason"):
        out["reason"] = str(runtime["reason"])[:40]
    return out


def collect_guards(conf):
    reg = (conf.registry or {}).get("guards")
    try:
        gj = json.loads(read(GUARDS_FILE, "") or "{}")
    except ValueError:
        gj = {}
    gj = gj if isinstance(gj, dict) else {}
    rt = gj.get("groups") if isinstance(gj.get("groups"), dict) else gj
    quar = {q["name"] for q in S["security"].get("quarantine", [])}
    now, groups = time.time(), {}
    for name, g in (reg.items() if isinstance(reg, dict) else []):
        if isinstance(g, dict) and re.fullmatch(r"[A-Za-z0-9_.-]{1,30}", str(name)):
            r = rt.get(name) if isinstance(rt.get(name), dict) else {}
            groups[name] = dict(guard_state(g, r, quar, now), n=len(g.get("units") or []) + len(g.get("docker") or []))
    S["guards"] = {"groups": groups, "have": bool(reg)}


# ── 60 秒: その他 ────────────────────────────────────────────────────────────
def read_count(path):
    """service-watchdog・remote-host-watch が残した連続失敗の回数のファイル(読めなければ None)。"""
    try:
        return int((read(path, "0") or "0").strip() or 0)
    except ValueError:
        return None


def collect_watchdog_fails(conf):
    wd_state = str(conf.wd.get("STATE_DIR") or "/var/lib/service-watchdog")
    fails = {}
    for p in glob.glob(os.path.join(wd_state, "*.fails")):
        n = read_count(p)
        if n is not None:
            fails[os.path.basename(p)[:-6]] = n
    S["watchdog"] = fails


def backups_status(conf):
    bdir, dbs = str(conf.wd.get("BACKUP_DIR") or ""), str(conf.wd.get("BACKUP_DBS") or "").split()
    maxage = num(conf.wd.get("BACKUP_MAX_AGE_SEC"), 93600)
    out = []
    for db in filter(ident, dbs):
        files = (glob.glob(os.path.join(bdir, f"{db}-*.sql.gz")) + glob.glob(os.path.join(bdir, f"{db}-*.sql.gz.gpg"))) if bdir else []   # 暗号化した控え(.gpg)も(service-watchdog と同じ)
        newest = max((os.path.getmtime(f) for f in files), default=None)
        age = int(time.time() - newest) if newest else None
        out.append({"name": db, "ageSec": age, "ok": age is not None and age <= maxage})
    return out


def remote_hosts_status(conf):
    """別ホスト(remote-host-watch の失敗の回数)。入口の出力 <名前>-status.txt は S["remote"] にも残す。"""
    recs = conf.remote.get("REMOTE_HOSTS")
    out = []
    for rec in recs if isinstance(recs, list) else []:
        name = rec.split("|")[0]
        if not ident(name):
            continue
        checks = {}
        for p in glob.glob(os.path.join(REMOTE_STATE, f"{name}-*.count")):
            n = read_count(p)
            if n is not None:
                checks[os.path.basename(p)[len(name) + 1:-6][:40]] = n
        rs = read_remote_status(name)
        if rs:
            S["remote"][name] = rs
        out.append({"name": name, "checks": checks, "failing": sorted(k for k, v in checks.items() if v > 0)})
    return out


def vpn_receivers_status(conf):
    """VPN の受信機(catvpn-hs-watch の状態)。"""
    try:
        hs = json.loads(read(HSWATCH_STATE, "{}") or "{}")
        excl = set(str(conf.hs.get("EXCLUDE_HOSTS", "")).split())
        quiet = {x.split("=")[0] for x in str(conf.hs.get("QUIET_HOURS", "")).split() if "=" in x}
        on, off = 0, []
        for h, v in hs.items():
            if h in excl:
                continue
            if isinstance(v, dict) and v.get("zero_since"):
                off.append({"name": h.split(".")[0][:40], "since": int(v["zero_since"]), "quiet": h in quiet})
            else:
                on += 1
        return {"online": on, "offline": off, "excluded": len(excl & set(hs))}
    except ValueError:
        return None


def ogn_receivers_status(url):
    """OGN の受信局(ogn-web の API)。"""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": PROBE_UA}), timeout=6) as r:
            rs = json.loads(r.read(4 * 1024 * 1024)).get("receivers") or []
        return {"online": sum(1 for x in rs if x.get("online")), "total": len(rs)}
    except Exception:
        return None


def collect_others(conf):
    collect_watchdog_fails(conf)
    o = {"backups": backups_status(conf), "remoteHosts": remote_hosts_status(conf), "vpnReceivers": vpn_receivers_status(conf)}
    url = conf.dash.get("ognReceiversUrl")
    if url and re.match(r"^http://127\.0\.0\.1:\d+/", str(url)):   # 127.0.0.1 のみ。無ければ欄ごと出さない
        o["ognReceivers"] = ogn_receivers_status(url)
    S["others"] = o


def read_remote_status(name):
    """remote-host-watch が残した相手の入口の出力(<名前>-status.txt)を読む。
    unit <名前> <状態> / feed <名前> <数…> / site <名前> <24h> <5xx> <4xx> <送信元> <10分の5xx> <時ごと24> <分ごと60>"""
    path = os.path.join(REMOTE_STATE, f"{name}-status.txt")
    try:
        at = os.path.getmtime(path)
    except OSError:
        return None
    units, feeds, sites, secg = {}, {}, {}, None
    for line in (read(path, "") or "").splitlines()[:200]:
        f = line.split()
        if len(f) == 3 and f[0] == "unit":
            units[f[1][:60]] = f[2][:20]
        elif len(f) >= 3 and f[0] == "feed" and re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", f[1]):
            try:
                feeds[f[1]] = [int(x) for x in f[2:8]]
            except ValueError:
                pass
        elif len(f) == 4 and f[0] == "secg":
            try:
                secg = {"blockedNow": int(f[1]), "blocked24h": int(f[2]), "attacks24h": int(f[3])}
            except ValueError:
                pass
        elif len(f) == 9 and f[0] == "site" and re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", f[1]):
            try:
                tot, e5, e4, vis, e510 = (int(x) for x in f[2:7])
                ph = [int(x) for x in f[7].split(",")][:24]
                pm = [int(x) for x in f[8].split(",")][:60]
            except ValueError:
                continue
            sites[f[1]] = {"perMin": pm, "perHour": ph, "total24h": tot, "err5xx24h": e5, "err4xx24h": e4,
                           "err5xx10m": e510, "visitors24h": vis, "remote": name}
    return {"at": at, "units": units, "feeds": feeds, "sites": sites, "secg": secg}


def feed_status(conf, host, feed, rs):
    """受け取っているデータの新しさ。しきい値は remote-host-watch と同じ REMOTE_FEEDS(注意・異常の秒)。"""
    warn, crit, label = 72000, 93600, feed
    for rec in conf.remote.get("REMOTE_FEEDS", []) if isinstance(conf.remote.get("REMOTE_FEEDS"), list) else []:
        f = rec.split("|")
        if len(f) >= 5 and f[0] == host and f[1] == feed:
            label, warn, crit = f[2][:40], int(num(f[3], warn)), int(num(f[4], crit))
    out = {"label": label, "warnSec": warn, "critSec": crit, "level": "unknown"}
    if not rs or feed not in rs["feeds"]:
        return out
    lag = int(time.time() - rs["at"])
    v = (rs["feeds"][feed] + [-1] * 6)[:6]
    age = v[0] + lag if v[0] >= 0 else None
    out.update({"lastRxSec": age, "lastHbSec": v[1] + lag if v[1] >= 0 else None, "rx24h": v[2] if v[2] >= 0 else None,
                "devSeen24h": v[3] if v[3] >= 0 else None, "devTotal": v[4] if v[4] >= 0 else None,
                "parseErr24h": v[5] if v[5] >= 0 else None, "statusAgeSec": lag})
    if lag > 600 or age is None:
        return out          # 相手の入口に届いていない(別ホストの見張りが知らせる)・まだ受けていない
    out["level"] = "crit" if age >= crit else "warn" if age >= warn else "ok"
    return out


# ── 5 分: リポジトリ ─────────────────────────────────────────────────────────
def repo_list(conf):
    repos = [r for r in conf.dash.get("repos", []) if isinstance(r, str)]
    if not repos:
        for root in conf.dash.get("repoScan", ["/home/debian"]):
            for g in glob.glob(os.path.join(root, "*", ".git")) + glob.glob(os.path.join(root, "*", "*", ".git")) + \
                    glob.glob(os.path.join(root, "*", "*", "*", ".git")):
                if "node_modules" not in g and os.path.isdir(g):
                    repos.append(os.path.dirname(g))
    return sorted(dict.fromkeys(repos))


def collect_commits(conf):
    allowed_git_users = {u for u in conf.dash.get("gitUsers", ["debian"]) if isinstance(u, str) and u != "root"}
    out = []
    for path in repo_list(conf):
        try:
            owner = pwd.getpwuid(os.stat(path).st_uid).pw_name
        except (OSError, KeyError):
            continue
        # git は持ち主として動かす(root で他人のリポジトリの設定を読むと、設定に仕込んだコマンドが root で走る)。
        # 動かしてよい利用者は gitUsers(既定 debian)だけ。公開サービスの利用者で実行すると secguard が隔離する
        if owner not in allowed_git_users:
            continue
        git = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-C", path]
        st = run(git + ["status", "--porcelain=v1", "-b"], timeout=20, user=owner)
        if st is None:
            continue
        lines = st.splitlines()
        head = lines[0] if lines else ""
        m = re.match(r"## (?:No commits yet on )?([^.\s]+)(?:\.\.\.(\S+))?(?: \[(.*)\])?", head)
        branch, upstream, rel = (m.group(1), m.group(2), m.group(3) or "") if m else ("?", None, "")
        ahead = int(re.search(r"ahead (\d+)", rel).group(1)) if "ahead" in rel else 0
        behind = int(re.search(r"behind (\d+)", rel).group(1)) if "behind" in rel else 0
        lg = run(git + ["log", "-1", "--format=%ct%x09%s"], timeout=10, user=owner) or ""
        ts, _, subj = lg.strip().partition("\t")
        out.append({"name": os.path.relpath(path, "/home/debian") if path.startswith("/home/debian/") else path,
                    "branch": branch[:40], "upstream": bool(upstream), "dirty": len(lines) - 1, "ahead": ahead, "behind": behind,
                    "lastTs": int(ts) if ts.isdigit() else None, "lastSubject": subj[:90]})
    S["commits"] = out


# ── 1 時間・6 時間: 更新と証明書 ─────────────────────────────────────────────
def collect_updates():
    out = run(["apt", "list", "--upgradable"], timeout=60) or ""
    pk = [l.split("/")[0] for l in out.splitlines() if "/" in l and "upgradable" in l]
    S["updates"] = {"pending": len(pk), "names": pk[:15], "at": int(time.time())}


def cert_days(host):
    ctx = ssl.create_default_context()
    try:
        with socket.create_connection((host, 443), timeout=8) as s, ctx.wrap_socket(s, server_hostname=host) as t:
            na = t.getpeercert().get("notAfter")
        return int((ssl.cert_time_to_seconds(na) - time.time()) // 86400), None
    except ssl.SSLCertVerificationError:
        return None, "verify"
    except Exception as e:
        return None, type(e).__name__


def collect_certs(conf):
    hosts = conf.cert_hosts()
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(cert_days, hosts))
    S["certs"] = [{"host": h, "days": d, "err": e} for h, (d, e) in zip(hosts, res)]


# ── 5 分: セキュリティの対象(2026-12-26) ──────────────────────────────────────
# /etc/ezos-dashboard.json の secTargets に、セキュリティ対応のときに必ず確かめるサーバーとサイトを並べる。
#   {"id": "site1", "label": "example.com", "secwatch": "<secwatch の名前>", "remote": "<別ホストの名前>",
#    "certs": ["example.com"] または "rest"(どの対象にも書いていない CERT_HOSTS の残り全部), "updates": true(この VPS の apt),
#    "probes": [{"url": "https://example.com/", "label": "トップ", "min": 200, "max": 399, "substr": ""}],
#    "ledger": ["台帳の対象に含まれる文字", ...]}
# secLedger はセキュリティ台帳(JSON の risks[]: no・sev・target・title・status・hold・note)の場所。secLedgerClosed の状態は
# 対象ごとの対応待ちに数えない。secLedgerDone(既定「対応済み」)以外は、保留分(security.ledger)として一覧に出す。
SEC_LEDGER_CLOSED = ["対応済み", "受容(対応しない)"]
SEC_LEDGER_DONE = ["対応済み"]   # 保留分(security.ledger)に出さない状態


def sec_targets_conf(conf):
    out = []
    for t in (conf.dash.get("secTargets") or [])[:20]:
        if isinstance(t, dict) and re.fullmatch(r"[A-Za-z0-9_.-]{1,20}", str(t.get("id", ""))):
            out.append(t)
    return out


def collect_sectargets(conf):
    collect_secprobes(conf)
    collect_secledger(conf)


def collect_secprobes(conf):
    prev, probes = S["secprobes"], {}
    for t in sec_targets_conf(conf):
        for i, p in enumerate((t.get("probes") or [])[:5]):
            p = {"url": p} if isinstance(p, str) else p
            if not isinstance(p, dict):
                continue
            r = probe_one(p)
            if not r:
                continue
            key = f"{t['id']}#{i}"
            r["fails"] = 0 if r["ok"] else (prev.get(key) or {}).get("fails", 0) + 1   # 続けて失敗した回数
            r["url"] = str(p["url"])[:200]
            r["label"] = str(p.get("label") or re.sub(r"^https?://", "", str(p["url"])))[:40]
            probes[key] = r
    S["secprobes"] = probes


def collect_secledger(conf):
    """セキュリティ台帳から、対象ごとの対応待ち(secledger)と保留分の一覧(secpending)を作る。読めなければどちらも None。"""
    S["secledger"] = S["secpending"] = None
    path = conf.dash.get("secLedger")
    if not path:
        return
    try:
        d = json.loads(read(str(path), "") or "")
    except ValueError:
        return
    closed = set(conf.dash.get("secLedgerClosed") or SEC_LEDGER_CLOSED)
    risks = d.get("risks") if isinstance(d, dict) else None
    risks = [r for r in (risks if isinstance(risks, list) else []) if isinstance(r, dict)]
    S["secledger"] = [str(r.get("target", ""))[:120] for r in risks if str(r.get("status", "")) not in closed]
    # 保留分: secLedgerDone(既定「対応済み」)以外の全部。対応待ちは「何を待っているか」、受容は「なぜ受容したか」を
    # 台帳の hold に書いておく(無ければ note の最初の 1 文)。closed に入る状態(受容など)は accepted として後ろに並べる
    done = set(conf.dash.get("secLedgerDone") or SEC_LEDGER_DONE)
    sev = {"高": 0, "中": 1, "低": 2}
    pend = []
    for r in risks:
        stt = str(r.get("status", ""))
        if stt in done:
            continue
        hold = str(r.get("hold") or "").strip() or re.split(r"(?<=。)", str(r.get("note") or "").strip())[0]
        pend.append({"no": str(r.get("no", ""))[:12], "sev": str(r.get("sev", ""))[:4], "target": str(r.get("target", ""))[:60],
                     "title": str(r.get("title", ""))[:140], "status": stt[:20], "hold": hold[:160], "accepted": stt in closed})
    pend.sort(key=lambda x: (x["accepted"], sev.get(x["sev"], 9), x["no"]))
    S["secpending"] = pend[:60]


def sec_targets_view(conf):
    """対象ごとに、脆弱性・証明書・別ホストの見張り・サイトの応答・OS の更新・台帳の対応待ちをまとめ、色(level)を付ける。"""
    targets = sec_targets_conf(conf)
    if not targets:
        return []
    cw = num(conf.wd.get("CERT_WARN_DAYS"), 20)
    certs = {c["host"]: c for c in S["certs"]}
    claimed = {str(h) for t in targets if isinstance(t.get("certs"), list) for h in t["certs"]}
    sw = S["security"].get("secwatch") or {}
    remotes = {h["name"]: h for h in (S["others"].get("remoteHosts") or [])}
    probes = S["secprobes"]
    out = []
    for t in targets:
        tid, lv = t["id"], []
        item = {"id": tid, "label": str(t.get("label") or tid)[:30]}
        w = sw.get(str(t.get("secwatch", "")))
        if w:
            item["vuln"] = {"new": w["new"], "high": w["newHigh"], "at": w["at"]}
            if w["newHigh"]:
                lv.append("warn")
        hosts = [h for h in certs if h not in claimed] if t.get("certs") == "rest" else [str(h) for h in (t.get("certs") or [])]
        cs = [certs[h] for h in hosts if h in certs]
        if cs:
            known = [c for c in cs if c["days"] is not None]
            mn = min(known, key=lambda c: c["days"]) if known else None
            item["cert"] = {"n": len(cs), "minDays": mn["days"] if mn else None, "minHost": mn["host"] if mn else None,
                            "err": len(cs) - len(known)}
            if len(known) < len(cs) or (mn and mn["days"] < 7):
                lv.append("crit")
            elif mn and mn["days"] < cw:
                lv.append("warn")
        rh = remotes.get(str(t.get("remote", "")))
        if rh:
            item["remote"] = {"failing": rh["failing"], "n": len(rh["checks"])}
            if rh["failing"]:
                lv.append("crit")
        if t.get("updates"):
            item["updates"] = S["updates"].get("pending")
        ps = [v for k, v in probes.items() if k.split("#")[0] == tid]
        if ps:
            item["probes"] = [{k: p[k] for k in ("label", "ok", "code", "ms", "err", "fails")} for p in ps]
            bad = [p for p in ps if not p["ok"]]
            if bad:
                lv.append("crit" if any(p["fails"] >= 3 for p in bad) else "warn")
        pats = [str(x) for x in (t.get("ledger") or [])[:10] if str(x)]
        if pats and S["secledger"] is not None:
            item["ledgerOpen"] = sum(1 for tg in S["secledger"] if any(p in tg for p in pats))
        item["level"] = min(lv, key=lambda l: ORDER[l]) if lv else "ok"
        out.append(item)
    return out


# ── 判定(問題の一覧) ───────────────────────────────────────────────────────
ORDER = {"crit": 0, "warn": 1, "info": 2, "ok": 3, "unknown": 4}


def service_guard(s, quar):
    """サービスの 🛡 の状態。台帳の guard の group を guards.json の状態と重ねる。隔離中ならそちらが優先。"""
    g = s["guardReg"]
    if s["id"] in quar or (s.get("watchdog") and s["watchdog"] in quar):
        return {"state": "quarantined", "group": g["group"]}
    gs = (S["guards"].get("groups") or {}).get(g["group"]) if g["group"] else None
    if gs:
        return dict(gs, group=g["group"])
    if g["state"] == "learning" and g["learnUntil"] > time.time():
        return {"state": "learning", "group": g["group"], "daysLeft": max(1, -(-int(g["learnUntil"] - time.time()) // 86400))}
    if g["state"] == "none" or not g["group"]:
        return {"state": "none", "group": g["group"], "reason": g["reason"] or ("no-guard" if S["guards"].get("have") else "no-registry")}
    return {"state": "enforce", "group": g["group"]}


class Issues(list):
    """要対応の一覧。1 件は {level, cat, code, target, args}(文言は画面が作る)。"""

    def add(self, level, cat, code, target="", **args):
        self.append({"level": level, "cat": cat, "code": code, "target": target, "args": args})


def http_or_err(p):
    """応答の番号。応答が無ければ例外の名前(画面の「HTTP …」に入る)。"""
    return p["code"] if p["code"] is not None else (p["err"] or "-")


def judge_resources(conf, issues):
    r = S["res"]
    cpu_h = S["res_hist"]["cpu"].v[-10:]
    if len(cpu_h) >= 6 and sum(cpu_h) / len(cpu_h) >= 90:
        issues.add("warn", "res", "cpu_high", "cpu", pct=round(sum(cpu_h) / len(cpu_h)))
    if r.get("mem") and r["mem"]["availMB"] < num(conf.wd.get("MEM_AVAIL_WARN_MB"), 300):
        issues.add("warn", "res", "mem_low", "mem", availMB=r["mem"]["availMB"])
    if r.get("swap") and r["swap"]["totalMB"] and r["swap"]["usedPct"] >= num(conf.wd.get("SWAP_USED_WARN_PCT"), 60):
        issues.add("warn", "res", "swap_high", "swap", pct=r["swap"]["usedPct"])
    dw, dc = num(conf.wd.get("DISK_WARN_PCT"), 90), num(conf.wd.get("DISK_CRIT_PCT"), 95)
    for d in r.get("disks", []):
        if d["usedPct"] >= dc:
            issues.add("crit", "res", "disk_full", d["mount"], pct=d["usedPct"])
        elif d["usedPct"] >= dw:
            issues.add("warn", "res", "disk_high", d["mount"], pct=d["usedPct"])
    if r.get("rebootRequired"):
        issues.add("info", "res", "reboot_required", "os")


def merge_access(parts):
    """同じサービスの複数のアクセス記録(logs)を足し合わせる。無ければ {}。"""
    acc = {}
    for a in parts:
        if not acc:
            acc = json.loads(json.dumps(a))
            continue
        for k in ("total24h", "err5xx24h", "err4xx24h", "err5xx10m", "visitors24h"):
            acc[k] += a[k]
        for k in ("perMin", "perHour"):
            acc[k] = [x + y for x, y in zip(acc[k], a[k])]
    return acc


def judge_service(conf, s, access, issues, quar, containers):
    """サービス 1 件の画面用の値 st を作り、問題を issues に足す。st["level"] は一番重い問題の段階。"""
    now = time.time()
    st = {"id": s["id"], "name": s["name"], "icon": s["icon"], "group": s["group"], "url": s["url"], "desc": s["desc"],
          "repo": s["repo"], "logs": s["logs"], "host": s.get("host"),
          "watched": bool(s.get("watchdog")), "level": "ok",
          "l7": s["l7"], "certs": [c for c in S["certs"] if c["host"] in s["certs"]], "origin": s["origin"],
          "firstSeen": s["firstSeen"], "guard": service_guard(s, quar)}
    lvl = "ok"

    def flag(level, code, always=False, **args):
        """問題を 1 件足して、サービスの段階を重い方に寄せる。同じ段階以上の問題が既にあるときは足さない
        (異常=既に異常なら足さない・注意=異常でも注意でも既にあれば足さない。always=True なら足す)。"""
        nonlocal lvl
        if not always and (lvl == "crit" if level == "crit" else lvl != "ok"):
            return
        issues.add(level, "svc", code, s["id"], name=s["name"], **args)
        lvl = min(lvl, level, key=ORDER.get)

    if s["origin"] == "discovered" and s["firstSeen"] and now - s["firstSeen"] < 86400:
        issues.add("info", "svc", "svc_discovered", s["id"], name=s["name"], since=s["firstSeen"])
    q = quar.get(s["id"]) or quar.get(s.get("watchdog"))
    if q:
        flag("crit", "quarantined", qname=q["name"], since=q["since"], reason=q["reason"])
        st["quarantined"] = q
    p = S["probes"].get(s["id"])
    if p:
        st["probe"] = {k: p[k] for k in ("ok", "code", "ms", "err", "at", "hist")}
        if not p["ok"]:
            flag("crit", "svc_down", http=http_or_err(p))
        elif p["ms"] > 3000:
            flag("warn", "svc_slow", ms=p["ms"])
    st["units"] = us = []
    for u in s["units"]:
        uid = u if "." in u else u + ".service"
        ud = S["units"].get(uid)
        if ud:
            us.append(dict(ud, id=uid))
            if ud["active"] != "active":
                flag("crit", "unit_down", unit=uid, state=ud["active"])
    if s.get("remote"):
        rs = S["remote"].get(s["remote"])
        fresh = bool(rs) and now - rs["at"] < 600
        for u in s.get("remoteUnits", []):
            state = (rs or {}).get("units", {}).get(u)
            us.append({"id": u, "active": state or "unknown", "sub": "", "remote": s["remote"], "stale": not fresh,
                       "memMB": None, "cpuPct": None, "restarts": None, "since": ""})
            if fresh and state and state != "active":
                flag("crit", "unit_down", unit=f"{s['remote']}:{u}", state=state)
        st["remote"] = s["remote"]
        if s.get("feed"):
            fd = st["feed"] = feed_status(conf, s["remote"], s["feed"], rs)
            if fd["level"] in ("warn", "crit"):
                flag(fd["level"], "feed_stale", always=True, ageSec=fd.get("lastRxSec"), hbSec=fd.get("lastHbSec"))
            elif fd["level"] == "ok" and (fd.get("parseErr24h") or 0) > 0:
                flag("warn", "feed_parse_err", n=fd["parseErr24h"])
    st["containers"] = cs = []
    for cn in s["containers"]:
        c = containers.get(cn)
        if c:
            cs.append(c)
            if c["state"] != "running":
                flag("crit", "container_down", container=cn, state=c["state"])
            elif c["health"] == "unhealthy":
                flag("warn", "container_unhealthy", container=cn)
    st["watchdogFails"] = wf = S["watchdog"].get(s.get("watchdog") or "", 0)
    if wf:
        flag("warn", "watchdog_failing", fails=wf)
    acc = merge_access([access[lg] for lg in s["logs"] or [] if access.get(lg)])
    if acc:
        st["access"] = acc
        if acc["err5xx10m"] >= 20:
            flag("warn", "err5xx_burst", n=acc["err5xx10m"])
    st["level"] = lvl
    return st


def judge_security(conf, issues, watchers):
    """見張り役・セキュリティ(失敗したユニット・証明書・脆弱性・別ホストの遮断・サイトの応答・OS の更新)。"""
    for u in watcher_units(conf):
        ud = S["units"].get(u)
        if not ud:
            continue
        watchers.append(dict(ud, id=u))
        if u.endswith(".service") and ud["active"] != "active":
            issues.add("crit", "sec", "watcher_down", u, unit=u, state=ud["active"])
        if u.endswith(".timer") and ud["active"] != "active":
            issues.add("warn", "sec", "timer_stopped", u, unit=u)
    # コンテナ(サービスに付いていないもの)
    used = {c for s in conf.services for c in s["containers"]}
    for c in S["containers"] or []:
        if c["name"] not in used and c["state"] != "running":
            issues.add("warn", "svc", "container_down", c["name"], name=c["name"], container=c["name"], state=c["state"])
    sec = S["security"]
    for u in sec.get("failedUnits", []):
        issues.add("warn", "sec", "unit_failed", u, unit=u)
    cw = num(conf.wd.get("CERT_WARN_DAYS"), 20)
    for c in S["certs"]:
        if c["days"] is None:
            issues.add("warn", "sec", "cert_unknown", c["host"], host=c["host"], err=c["err"])
        elif c["days"] < 7:
            issues.add("crit", "sec", "cert_expiring", c["host"], host=c["host"], days=c["days"])
        elif c["days"] < cw:
            issues.add("warn", "sec", "cert_expiring", c["host"], host=c["host"], days=c["days"])
    for name, w in (sec.get("secwatch") or {}).items():
        if w.get("newHigh"):
            issues.add("warn", "sec", "vuln_new_high", name, host=name, n=w["newHigh"])
    # 別ホストの Web 攻撃遮断(入口の secg 行: 遮断中の数)
    for host, rs in S["remote"].items():
        sg = rs.get("secg")
        if sg and sg.get("blockedNow"):
            issues.add("info", "sec", "remote_web_block", host, host=host, n=sg["blockedNow"])
    # セキュリティの対象のサイト(続けて 3 回=15 分以上失敗したら異常)
    labels = {t["id"]: str(t.get("label") or t["id"])[:30] for t in sec_targets_conf(conf)}
    for k, p in S["secprobes"].items():
        if not p["ok"]:
            tid = k.split("#")[0]
            issues.add("crit" if p["fails"] >= 3 else "warn", "sec", "site_down", k, name=labels.get(tid, tid), url=p["url"], http=http_or_err(p))
    if S["updates"].get("pending"):
        issues.add("info", "sec", "updates_pending", "apt", n=S["updates"]["pending"])


def judge_others(issues):
    o = S["others"]
    for b in o.get("backups", []):
        if not b["ok"]:
            issues.add("warn", "etc", "backup_stale", b["name"], name=b["name"], ageSec=b["ageSec"])
    for h in o.get("remoteHosts", []):
        if h["failing"]:
            issues.add("crit", "etc", "remote_failing", h["name"], host=h["name"], checks=h["failing"])
    for x in (o.get("vpnReceivers") or {}).get("offline", []):
        if not x["quiet"]:
            issues.add("warn", "etc", "receiver_offline", x["name"], name=x["name"], since=x["since"])
    for c in S["commits"]:   # コミット(お知らせ)
        if c["dirty"] or c["ahead"]:
            issues.add("info", "git", "uncommitted", c["name"], repo=c["name"], dirty=c["dirty"], ahead=c["ahead"])


def judge(conf, access):
    issues = Issues()
    if conf.registry is None:   # 台帳が無い・壊れている: サービスの一覧は作り直さず、気づけるように 1 件だけ出す
        issues.add("crit", "etc", "registry_missing", "registry")
    judge_resources(conf, issues)
    quar = {q["name"]: q for q in S["security"].get("quarantine", [])}
    containers = {c["name"]: c for c in (S["containers"] or [])}
    services = [judge_service(conf, s, access, issues, quar, containers) for s in conf.services]
    watchers = []
    judge_security(conf, issues, watchers)
    judge_others(issues)
    issues.sort(key=lambda x: (ORDER.get(x["level"], 9), x["cat"], x["target"]))
    return issues, services, watchers


def guard_groups_view():
    """「見張っているサービス」の欄: グループごとの状態と、そのグループに入っているサービスの id。"""
    gs = (S["guards"].get("groups") or {})
    return [dict(v, name=k) for k, v in sorted(gs.items())]


def build(conf, access_tail):
    access = access_tail.summary()
    # 別ホストのアクセス(相手の入口が集計したもの)を「<ホスト>:<名前>」で同じ表に並べる。1 時間より古いものは出さない
    for host, rs in S["remote"].items():
        if time.time() - rs["at"] < 3600:
            for site, summ in rs["sites"].items():
                access[f"{host}:{site}"] = summ
    issues, services, watchers = judge(conf, access)
    worst = min((ORDER[i["level"]] for i in issues), default=3)
    level = {0: "crit", 1: "warn"}.get(worst, "ok")
    h = S["res_hist"]
    return {
        "v": VERSION, "at": int(time.time()), "host": socket.gethostname(), "title": str(conf.dash.get("title", ""))[:60],
        "level": level, "counts": {k: sum(1 for i in issues if i["level"] == k) for k in ("crit", "warn", "info")},
        "issues": issues[:200],
        "resources": dict(S["res"], hist={k: v.v for k, v in h.items()}),
        "groups": conf.groups(), "nodeGroups": conf.node_groups(), "links": conf.links(), "hostNames": conf.host_names(),
        "gateway": conf.dash.get("gateway"),
        "services": services, "watchers": watchers,
        "containers": S["containers"],
        "security": dict(S["security"], certs=S["certs"], updates=S["updates"], targets=sec_targets_view(conf),
                         ledger=S["secpending"], guards=guard_groups_view()),
        "commits": sorted(S["commits"], key=lambda c: (-(c["dirty"] + c["ahead"]), c["name"])),
        "access": access, "others": S["others"],
    }


def write_out(doc):
    os.makedirs(OUT_DIR, exist_ok=True)
    gid = 0
    try:
        gid = grp.getgrnam(os.environ.get("EZDASH_GROUP", "debian")).gr_gid
    except KeyError:
        pass
    try:
        os.chown(OUT_DIR, 0, gid); os.chmod(OUT_DIR, 0o750)
    except OSError:
        pass
    tmp = os.path.join(OUT_DIR, ".status.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    os.chown(tmp, 0, gid); os.chmod(tmp, 0o640)
    os.replace(tmp, os.path.join(OUT_DIR, "status.json"))


def save_state(access_tail):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = os.path.join(STATE_DIR, ".state.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"access": access_tail.dump(), "probes": S["probes"],
                       "res_hist": {k: v.v for k, v in S["res_hist"].items()}}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, os.path.join(STATE_DIR, "state.json"))
    except OSError as e:
        log("状態の保存に失敗:", e)


def load_state(access_tail):
    try:
        st = json.loads(read(os.path.join(STATE_DIR, "state.json"), "{}") or "{}")
    except ValueError:
        return
    access_tail.load(st.get("access", {}))
    S["probes"] = st.get("probes", {}) or {}
    for k, v in (st.get("res_hist") or {}).items():
        if k in S["res_hist"] and isinstance(v, list):
            S["res_hist"][k].v = v[-S["res_hist"][k].n:]


def main():
    conf = Conf()
    access_tail = AccessTail(str(conf.dash.get("accessLogDir", "/home/debian/saas/caddy/data/logs")))
    events = Events()
    if not ONCE:
        load_state(access_tail)
    log(f"start: サービス {len(conf.services)} 件・台帳 {'あり' if conf.registry else 'なし(要対応に registry_missing)'}・配置の設定 {'あり' if conf.dash else 'なし'}")
    steps = [  # (名前, 間隔秒, 関数)
        ("res", 5, lambda: collect_resources(conf)),
        ("units", 15, lambda: collect_units(conf)),
        ("containers", 15, lambda: collect_containers(conf)),
        ("probes", 30, lambda: collect_probes(conf)),
        ("access", 60, access_tail.poll),
        ("security", 60, lambda: collect_security(conf, events)),
        ("guards", 15, lambda: collect_guards(conf)),
        ("others", 60, lambda: collect_others(conf)),
        ("commits", 300, lambda: collect_commits(conf)),
        ("updates", 3600, collect_updates),
        ("certs", 6 * 3600, lambda: collect_certs(conf)),
        ("sectargets", 300, lambda: collect_sectargets(conf)),
        ("conf", 300, conf.load),
        ("save", 300, lambda: save_state(access_tail)),
    ]
    # 重いもの(リポジトリ・更新・証明書)は別の糸で回して、5 秒ごとの書き出しを止めない
    slow = {"commits", "updates", "certs", "sectargets"}
    busy = set()

    def run_step(name, fn):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log(f"{name} 失敗: {type(e).__name__}: {e}")
        finally:
            busy.discard(name)

    while True:
        t0 = time.time()
        for name, sec, fn in steps:
            if name in busy or not due("step:" + name, sec):
                continue
            if name in slow and not ONCE:
                busy.add(name)
                threading.Thread(target=run_step, args=(name, fn), daemon=True).start()
            else:
                run_step(name, fn)
        try:
            doc = build(conf, access_tail)
            if ONCE:
                json.dump(doc, sys.stdout, ensure_ascii=False, indent=1)
                return
            write_out(doc)
        except Exception as e:  # noqa: BLE001
            log("書き出し失敗:", type(e).__name__, e)
        time.sleep(max(0.5, 5 - (time.time() - t0)))


if __name__ == "__main__":
    if ONCE:
        # 1 回だけ: 資源の差分が要るので 2 回はかる
        collect_resources(Conf()); time.sleep(1); S["ts"].clear()
    main()
