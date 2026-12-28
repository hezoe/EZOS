#!/usr/bin/python3 -I
"""ezos-registry: EZOS が管理するサービスの台帳(registry)を作る。

自動発見(systemd・待ち受け・Docker・Caddy)と手書き(/etc/ezos-registry.d/<id>.json)を合わせて
registry.json を作り、watchdog・secguard(auditd・drop-in)へ反映する(apply)。
root で動かす(`python3 -I`)。標準ライブラリだけ。設計は ops/registry/README.md。

出力は中身が変わったときだけ書く(冪等)。値が root の bash(watchdog.sh を eval)や auditd 規則に入るため、
厳しい正規表現で検査し、怪しい値は直さず拒否する。
"""
import argparse
import ast
import fnmatch
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import time

VERSION = 1
LEARN_DAYS = 7
ENV = os.environ.get


def paths():
    out = ENV("EZREG_OUT_DIR", "/var/lib/ezos-registry")
    sysd = ENV("EZREG_SYSTEMD_DIR", "/etc/systemd/system")
    return {
        "manual": ENV("EZREG_MANUAL_DIR", "/etc/ezos-registry.d"),
        "out": out,
        "caddy": ENV("EZREG_CADDY_SITES", "/home/debian/saas/caddy/sites"),
        "audit": ENV("EZREG_AUDIT_RULES", "/etc/audit/rules.d/50-secguard.rules"),
        "systemd": sysd,
        "dropin": ENV("EZREG_DROPIN_DIR", sysd),
        "dash": ENV("EZREG_DASH_CONF", "/etc/ezos-dashboard.json"),
        "wdconf": ENV("EZREG_WATCHDOG_CONF", "/etc/service-watchdog.conf"),
        "registry": os.path.join(out, "registry.json"),
        "state": os.path.join(out, "state.json"),
        "watchdog": os.path.join(out, "watchdog.sh"),
    }


# ── 値の検査(拒否するだけで、直さない) ───────────────────────────────────────
class Reject(Exception):
    pass


RE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_UNIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,100}$")
RE_CTR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}$")
RE_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}\.[A-Za-z]{2,}$")
RE_URL = re.compile(r"^https?://[A-Za-z0-9.\[\]:-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~%/?=&:@+,*{}-]*)?$")
RE_EXE = re.compile(r"^/[A-Za-z0-9._/+-]{1,200}$")
RE_GROUP = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,40}$")
RE_RESTART = re.compile(r"^(?:systemctl restart [A-Za-z0-9][A-Za-z0-9_.:-]{0,100}|docker restart [A-Za-z0-9][A-Za-z0-9_.-]{0,100})?$")
RE_SUBSTR_BAD = re.compile(r"[|'\\$`\x00-\x1f\x7f]")
RE_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


def need(rx, v, what):
    if not isinstance(v, str) or not rx.match(v):
        raise Reject(f"{what} が不正: {v!r}")
    return v


def need_substr(v):
    if not isinstance(v, str) or len(v) > 200 or RE_SUBSTR_BAD.search(v):
        raise Reject(f"substr が不正: {v!r}")
    return v


def need_int(v, what, lo=0, hi=999):
    if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
        raise Reject(f"{what} が不正: {v!r}")
    return v


# ── 手書きファイル ─────────────────────────────────────────────────────────────
STR_FIELDS = ("name", "icon", "group", "desc", "url", "repo", "feed", "remote")
MANUAL_KEYS = set(STR_FIELDS) | {"id", "hidden", "units", "containers", "logs", "remoteUnits", "probe", "host", "certs",
                                 "watchdog", "restart", "secguard", "firstSeen"}


def validate_manual(d, fid):
    if not isinstance(d, dict):
        raise Reject("オブジェクトでない")
    if d.get("id", fid) != fid:
        raise Reject(f"id がファイル名と違う: {d.get('id')!r}")
    d = dict(d)
    d["id"] = need(RE_ID, fid, "id")
    unknown = set(d) - MANUAL_KEYS
    if unknown:
        raise Reject(f"未知のキー: {sorted(unknown)}")
    for k in ("name", "icon", "group", "desc", "repo", "feed", "remote"):
        if k in d and (not isinstance(d[k], str) or len(d[k]) > 300 or re.search(r"[\x00-\x1f]", d[k])):
            raise Reject(f"{k} が不正")
    if d.get("url"):
        if not isinstance(d["url"], str) or not re.match(r"^https?://[A-Za-z0-9._~%:/?=&@+,*#-]{1,300}$", d["url"]):
            raise Reject(f"url が不正: {d['url']!r}")
    if "hidden" in d and not isinstance(d["hidden"], bool):
        raise Reject("hidden は真偽値")
    for k, rx in (("units", RE_UNIT), ("containers", RE_CTR), ("remoteUnits", RE_UNIT)):
        if k in d:
            if not isinstance(d[k], list):
                raise Reject(f"{k} は配列")
            d[k] = [need(rx, x, k).removesuffix(".service") if k != "containers" else need(rx, x, k) for x in d[k]]
    if "logs" in d:
        if not isinstance(d["logs"], list):
            raise Reject("logs は配列")
        for x in d["logs"]:
            if not isinstance(x, str) or not re.match(r"^[A-Za-z0-9._:-]{1,80}$", x):
                raise Reject(f"logs が不正: {x!r}")
    if "certs" in d:
        if not isinstance(d["certs"], list):
            raise Reject("certs は配列")
        for x in d["certs"]:
            need(RE_HOST, x, "certs")
    if "host" in d and d["host"] is not None and not isinstance(d["host"], str):
        raise Reject("host は文字列か null")
    if "probe" in d:
        d["probe"] = validate_probe(d["probe"])
    if "restart" in d:
        need(RE_RESTART, d["restart"], "restart")
    if "watchdog" in d:
        w = d["watchdog"]
        if w is not False:
            if not isinstance(w, dict) or set(w) - {"kind", "target", "min", "max", "substr", "restart"}:
                raise Reject("watchdog は false かオブジェクト")
            w = dict(w)
            if "kind" in w and w["kind"] not in ("http", "systemd"):
                raise Reject("watchdog.kind が不正")
            if "target" in w:
                (need(RE_URL, w["target"], "watchdog.target") if w.get("kind", "http") == "http"
                 else need(RE_UNIT, w["target"], "watchdog.target"))
            for k in ("min", "max"):
                if k in w:
                    need_int(w[k], f"watchdog.{k}")
            if "substr" in w:
                need_substr(w["substr"])
            if "restart" in w:
                need(RE_RESTART, w["restart"], "watchdog.restart")
            d["watchdog"] = w
    if "secguard" in d:
        s = d["secguard"]
        if s is not False:
            if not isinstance(s, dict) or set(s) - {"group", "exe", "docker", "watchdog", "learn", "uid"}:
                raise Reject("secguard は false かオブジェクト")
            s = dict(s)
            if "group" in s:
                need(RE_GROUP, s["group"], "secguard.group")
            for k, rx in (("exe", RE_EXE), ("docker", RE_CTR), ("watchdog", RE_ID)):
                if k in s:
                    if not isinstance(s[k], list):
                        raise Reject(f"secguard.{k} は配列")
                    for x in s[k]:
                        need(rx, x, f"secguard.{k}")
            if "learn" in s and not isinstance(s["learn"], bool):
                raise Reject("secguard.learn は真偽値")
            if "uid" in s:
                need_int(s["uid"], "secguard.uid", 0, 65535)
            d["secguard"] = s
    if "firstSeen" in d:
        need_int(d["firstSeen"], "firstSeen", 0, 10**11)
    return d


def validate_probe(p):
    if not isinstance(p, dict):
        raise Reject("probe はオブジェクト")
    p = dict(p)
    allowed = {"url", "min", "max", "substr", "every", "bust"}
    if set(p) - allowed:
        raise Reject(f"probe の未知のキー: {sorted(set(p) - allowed)}")
    need(RE_URL, p.get("url"), "probe.url")
    for k in ("min", "max"):
        if k in p:
            need_int(p[k], f"probe.{k}")
    if "substr" in p:
        need_substr(p["substr"])
    if "every" in p:
        need_int(p["every"], "probe.every", 1, 86400)
    if "bust" in p and not isinstance(p["bust"], bool):
        raise Reject("probe.bust は真偽値")
    return p


def validate_settings(d):
    if not isinstance(d, dict) or set(d) - {"ignore", "extraCertHosts"}:
        raise Reject("_settings.json は ignore / extraCertHosts だけ")
    for k in ("ignore", "extraCertHosts"):
        if k in d and not (isinstance(d[k], list) and all(isinstance(x, str) for x in d[k])):
            raise Reject(f"{k} は文字列の配列")
    for h in d.get("extraCertHosts", []):
        need(RE_HOST, h, "extraCertHosts")
    for g in d.get("ignore", []):
        if not re.match(r"^[A-Za-z0-9_.*?@-]{1,100}$", g):
            raise Reject(f"ignore が不正: {g!r}")
    return d


def check_perm(path):
    st = os.stat(path)
    if st.st_mode & 0o022:
        raise Reject(f"{path}: グループ/その他が書ける権限(0640 にしてください)")
    if os.geteuid() == 0 and st.st_uid != 0:
        raise Reject(f"{path}: root 所有ではない")


def load_manual(mdir):
    """(id→手書き, 設定)。1 つでも不正なら Reject(台帳を壊さないよう scan を止める)。"""
    entries, settings = {}, {"ignore": [], "extraCertHosts": []}
    if not os.path.isdir(mdir):
        return entries, settings
    if os.stat(mdir).st_mode & 0o002:
        raise Reject(f"{mdir}: 誰でも書ける")
    for fn in sorted(os.listdir(mdir)):
        if not fn.endswith(".json") or fn.startswith("."):
            continue
        path = os.path.join(mdir, fn)
        try:
            check_perm(path)
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if fn == "_settings.json":
                settings.update(validate_settings(d))
            else:
                entries[fn[:-5]] = validate_manual(d, fn[:-5])
        except (Reject, ValueError, OSError) as e:
            raise Reject(f"{fn}: {e}")
    return entries, settings


# ── この VPS を調べる部分(試験では差し替える) ─────────────────────────────────
DEFAULT_IGNORE = ["ezos-dashboard", "secguard", "secguard-*", "service-watchdog", "ezos-guard", "vps-healthcheck",
                  "remote-host-watch", "sshd", "ssh", "dbus-*", "getty@*", "systemd-*", "saas-caddy"]
LOOPBACK = {"host.docker.internal", "localhost", "127.0.0.1", "172.17.0.1"}


class Host:
    def __init__(self, P):
        self.P = P

    def units(self):
        """name → {user, type, exe, enabled, active, timer}。.service の実ファイル(+drop-in)だけ。"""
        d = self.P["systemd"]
        out = {}
        if not os.path.isdir(d):
            return out
        names = sorted(fn[:-8] for fn in os.listdir(d)
                       if fn.endswith(".service") and RE_UNIT.match(fn[:-8]) and "@" not in fn
                       and os.path.isfile(os.path.join(d, fn))
                       and not os.path.islink(os.path.join(d, fn)))
        timers = {fn[:-6] for fn in os.listdir(d) if fn.endswith(".timer")}
        state = self.unit_states(names)
        for n in names:
            user, typ, exe, dyn = "", "simple", "", False
            files = [os.path.join(d, n + ".service")]
            dd = os.path.join(d, n + ".service.d")
            if os.path.isdir(dd):
                files += [os.path.join(dd, f) for f in sorted(os.listdir(dd)) if f.endswith(".conf")]
            for f in files:
                try:
                    lines = read_text(f, errors="replace").splitlines()
                except OSError:
                    continue
                for ln in lines:
                    m = re.match(r"^\s*(User|Type|ExecStart|DynamicUser)=(.*)$", ln)
                    if not m:
                        continue
                    k, v = m.group(1), m.group(2).strip()
                    if k == "User":
                        user = v
                    elif k == "DynamicUser":
                        dyn = v.lower() in ("yes", "true", "1", "on")
                    elif k == "Type":
                        typ = v or "simple"
                    elif k == "ExecStart":
                        exe = v.lstrip("-@+!:") if v else ""
            first = exe.split()[0] if exe.split() else ""
            real = os.path.realpath(first) if first.startswith("/") else ""
            st = state.get(n, {})
            out[n] = {"user": user, "dynamic": dyn, "type": typ, "exe": real, "timer": n in timers,
                      "enabled": st.get("enabled", False), "active": st.get("active", False)}
        return out

    def unit_states(self, names):
        res = {}
        if not names:
            return res
        try:
            r = subprocess.run(["systemctl", "show", "-p", "Id,ActiveState,UnitFileState", *[n + ".service" for n in names]],
                               capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("systemctl show に失敗")
        cur = {}
        for ln in r.stdout.splitlines() + [""]:
            if not ln:
                if cur.get("Id"):
                    res[cur["Id"][:-8]] = {"active": cur.get("ActiveState") == "active",
                                           "enabled": cur.get("UnitFileState") in ("enabled", "enabled-runtime", "static", "alias")}
                cur = {}
            elif "=" in ln:
                k, v = ln.split("=", 1)
                cur[k] = v
        return res

    def listeners(self):
        """[(unit名, addr, port)]。ss + /proc/<pid>/cgroup。"""
        try:
            r = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True, timeout=15, check=True)
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("ss に失敗")
        out = []
        for ln in r.stdout.splitlines():
            cols = ln.split()
            if len(cols) < 4:
                continue
            addr, _, port = cols[3].rpartition(":")
            addr = addr.strip("[]")
            m = re.search(r"pid=(\d+)", ln)
            if not m or not port.isdigit():
                continue
            unit = self.pid_unit(int(m.group(1)))
            if unit:
                out.append((unit, "0.0.0.0" if addr in ("*", "") else addr, int(port)))
        return sorted(set(out))

    @staticmethod
    def pid_unit(pid):
        try:
            for ln in open(f"/proc/{pid}/cgroup", encoding="utf-8"):
                m = re.search(r"/([A-Za-z0-9_.@:-]+)\.service(?:/|$)", ln.strip())
                if m:
                    return m.group(1)
        except OSError:
            pass
        return None

    def containers(self):
        """[{name,image,running,uid,exe}]。docker exec はしない(secguard が乗っ取りと見る)。"""
        try:
            r = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True,
                               timeout=30, check=True)
            names = [n for n in r.stdout.split() if RE_CTR.match(n)]
            if not names:
                return []
            r = subprocess.run(["docker", "inspect", *names], capture_output=True, text=True, timeout=30, check=True)
            info = json.loads(r.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            raise RuntimeError("docker の取得に失敗")
        out = []
        for c in info:
            pid = (c.get("State") or {}).get("Pid") or 0
            uid, exe = None, ""
            if pid:
                try:
                    uid = os.stat(f"/proc/{pid}").st_uid
                    exe = os.readlink(f"/proc/{pid}/exe")
                except OSError:
                    pass
            out.append({"name": c["Name"].lstrip("/"), "image": (c.get("Config") or {}).get("Image", ""),
                        "running": bool((c.get("State") or {}).get("Running")), "uid": uid, "exe": exe})
        return out

    @staticmethod
    def uid_of(user):
        try:
            return pwd.getpwnam(user).pw_uid
        except KeyError:
            return None


# ── Caddy ──────────────────────────────────────────────────────────────────────
def strip_comments(text):
    out = []
    for line in text.splitlines():
        buf, q = [], None
        for i, ch in enumerate(line):
            if q:
                buf.append(ch)
                if ch == q:
                    q = None
            elif ch in "\"`":
                q = ch
                buf.append(ch)
            elif ch == "#" and (i == 0 or line[i - 1].isspace()):
                break
            else:
                buf.append(ch)
        q = None
        out.append("".join(buf))
    return "\n".join(out)


def brace_blocks(text):
    """トップレベルの `<header> { body }` を [(header, body)] で返す。"""
    res, depth, start, hdr_start, q = [], 0, 0, 0, None
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if q:
            if ch == q:
                q = None
        elif ch in "\"`":
            q = ch
        elif ch == "{":
            if depth == 0:
                nl = text.rfind("\n", 0, i)
                hdr = text[nl + 1:i]
                hdr_start, start = nl + 1, i + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                res.append((text[hdr_start:start - 1].strip(), text[start:i]))
        i += 1
    return res


def parse_caddy(sites_dir):
    """[{host, file, upstreams:[(kind,value)], static:bool, logs:[name]}]。kind=port/container。"""
    sites = []
    if not os.path.isdir(sites_dir):
        return sites
    for fn in sorted(os.listdir(sites_dir)):
        if not fn.endswith(".caddy"):
            continue
        try:
            text = strip_comments(read_text(os.path.join(sites_dir, fn)))
        except OSError:
            continue
        for hdr, body in brace_blocks(text):
            if not hdr or hdr.startswith("(") or hdr.startswith("@"):
                continue
            hosts = [h.strip() for h in re.split(r"[,\s]+", hdr) if h.strip()]
            hosts = [h for h in hosts if RE_HOST.match(h)]
            if not hosts:
                continue
            ups, static, logs = [], False, []
            for m in re.finditer(r"^\s*reverse_proxy\s+([^\n{]*)", body, re.M):
                for tok in m.group(1).split():
                    tok = re.sub(r"^[a-z0-9]+://", "", tok)
                    if tok.startswith("/") or tok.startswith("@") or "{" in tok:
                        continue
                    hp, _, port = tok.rpartition(":")
                    if not port.isdigit():
                        continue
                    ups.append(("port", int(port)) if hp in LOOPBACK else ("container", hp))
            if re.search(r"^\s*root\s+\*?\s*/", body, re.M) and re.search(r"file_server", body):
                static = True
            for m in re.finditer(r"^\s*import\s+access-log\s+([A-Za-z0-9._-]+)", body, re.M):
                logs.append(m.group(1))
            for m in re.finditer(r"output\s+file\s+\S*/([A-Za-z0-9._-]+?)\.access\.log", body):
                logs.append(m.group(1))
            for h in hosts:
                sites.append({"host": h, "file": fn, "upstreams": sorted(set(ups), key=str), "static": static,
                              "logs": list(dict.fromkeys(logs))})
    return sites


# ── 台帳の組み立て ─────────────────────────────────────────────────────────────
def is_ignored(name, patterns):
    return any(fnmatch.fnmatch(name, p) for p in patterns)


def probe_default(addr, port):
    # 既定は 2xx〜3xx だけを正常とする(4xx まで許すと 404 の壊れ方を見逃す)。「/」が 401/403 を返す常駐(認証つき・
    # VPN 内向け等)は /etc/ezos-registry.d/<id>.json の probe で範囲か確認先を上書きする
    return {"url": f"http://{addr}:{port}/", "min": 200, "max": 399, "substr": ""}


def pick_listener(lst):
    """[(addr,port)] → 使う (addr, port)。127.0.0.1 優先、無ければ 172.17.0.1、それ以外。"""
    if not lst:
        return None
    for want in ("127.0.0.1", "172.17.0.1"):
        c = sorted(p for a, p in lst if a == want)
        if c:
            return want, c[0]
    c = sorted(lst, key=lambda x: (x[1], x[0]))[0]
    return ("127.0.0.1" if c[0] in ("0.0.0.0", "::") else c[0]), c[1]


def build(host, manual, settings, state, now, caddy_dir):
    """(registry, newstate)。manual: validate 済み。host: Host かその代役。"""
    ignore = DEFAULT_IGNORE + list(settings.get("ignore", []))
    units = host.units()
    listeners = host.listeners()
    ctrs = {c["name"]: c for c in host.containers()}
    sites = parse_caddy(caddy_dir)

    hidden = {i for i, m in manual.items() if m.get("hidden")}
    claims_u, claims_c = {}, {}
    for i, m in manual.items():
        for u in m.get("units", []):
            if u in claims_u:
                raise Reject(f"ユニット {u} を {claims_u[u]} と {i} が両方持っている")
            claims_u[u] = i
        for c in m.get("containers", []):
            if c in claims_c:
                raise Reject(f"コンテナ {c} を {claims_c[c]} と {i} が両方持っている")
            claims_c[c] = i
    # units/containers を書いていない手書きでも、同じ名前のユニット/コンテナは自分のもの
    for i, m in manual.items():
        if "units" not in m and i in units and i not in claims_u:
            claims_u[i] = i
        if "containers" not in m and i in ctrs and i not in claims_c:
            claims_c[i] = i

    svc = {}   # id → 作業用 dict

    def get(i):
        if i not in svc:
            m = manual.get(i, {})
            svc[i] = {"id": i, "m": m, "units": list(m.get("units", [])), "containers": list(m.get("containers", [])), "disc": False, "hosts": [], "logs": [],
                      "listen": [], "upstream_ports": set()}
        return svc[i]

    for i, m in manual.items():
        if i not in hidden:
            get(i)
    for n, u in units.items():
        owner = claims_u.get(n)
        if owner in hidden:
            continue
        if owner:
            s = get(owner)
            s["units"].append(n)
            s["disc"] = True
            continue
        if u["type"] == "oneshot" or is_ignored(n, ignore) or not (u["enabled"] or u["active"]):
            continue
        if n in hidden:
            continue
        s = get(n)
        s["units"].append(n)
        s["disc"] = True
    for n, c in ctrs.items():
        owner = claims_c.get(n)
        if owner in hidden:
            continue
        if owner:
            s = get(owner)
        elif is_ignored(n, ignore) or n in hidden:
            continue
        else:
            s = get(n)
        s["containers"].append(n)
        s["disc"] = True

    unit_owner = {u: i for i, s in svc.items() for u in s["units"]}
    ctr_owner = {c: i for i, s in svc.items() for c in s["containers"]}
    for u, a, p in listeners:
        if u in unit_owner:
            svc[unit_owner[u]]["listen"].append((a, p))

    # Caddy のサイト → サービス
    by_url_host = {}
    for i, s in svc.items():
        mu = s["m"].get("url", "")
        h = re.sub(r"^https?://", "", mu).split("/")[0].split(":")[0]
        if h:
            by_url_host[h] = i
    file_owner = {}
    site_owner = {}
    for st in sites:
        owners = set()
        for kind, v in st["upstreams"]:
            if kind == "port":
                for i, s in svc.items():
                    if any(p == v for _, p in s["listen"]):
                        owners.add(i)
                        s["upstream_ports"].add(v)
            elif v in ctr_owner:
                owners.add(ctr_owner[v])
        if not owners and st["host"] in by_url_host:
            owners.add(by_url_host[st["host"]])
        site_owner[st["host"]] = owners
        for o in owners:
            file_owner.setdefault(st["file"], o)
    for st in sites:
        owners = site_owner[st["host"]]
        if not owners and st["static"]:
            # 静的サイト: 手書きの持ち主が無ければ新しい項目(ログ名 → ホスト名の頭)
            sid = (st["logs"][0] if st["logs"] else st["host"].split(".")[0])
            sid = sid if RE_ID.match(sid) and sid not in hidden else None
            if sid:
                get(sid)
                owners = {sid}
                site_owner[st["host"]] = owners
        if not owners and st["file"] in file_owner:
            owners = {file_owner[st["file"]]}   # redir だけのサイトは同じファイルの持ち主へ
        for o in owners:
            if o in hidden or o not in svc:
                continue
            s = svc[o]
            s["hosts"].append(st["host"])
            s["logs"] += [x for x in st["logs"] if x not in s["logs"]]
            if st["static"]:
                s["static"] = True
    # 静的サイトに対応づけた項目は発見扱い
    for i, s in svc.items():
        if s["hosts"]:
            s["disc"] = True

    # 利用者・コンテナごとの secguard の組
    user_group = {}
    for i, s in svc.items():
        sg = s["m"].get("secguard")
        if isinstance(sg, dict) and sg.get("group"):
            for u in s["units"]:
                us = units[u]["user"]
                if us:
                    user_group.setdefault(us, sg["group"])

    guards, contrib = {}, {}

    def grp(name):
        return guards.setdefault(name, {"user": None, "uid": None, "units": set(), "timers": set(), "docker": set(),
                                        "watchdog": set(), "exe": set()})

    unit_group, ctr_group = {}, {}
    for n, u in sorted(units.items()):
        us = u["user"]
        if not us or us in ("root", "debian") or us.startswith("systemd-"):
            continue
        owner = unit_owner.get(n) or claims_u.get(n)
        if owner and manual.get(owner, {}).get("secguard") is False:
            continue
        uid = host.uid_of(us)
        if uid is None:
            continue
        gname = user_group.get(us, us)
        g = grp(gname)
        g["user"], g["uid"] = us, uid
        g["units"].add(n)
        if u["timer"]:
            g["timers"].add(n)
        if u["exe"]:
            g["exe"].add(u["exe"])
        unit_group[n] = gname
    for n, c in sorted(ctrs.items()):
        owner = ctr_owner.get(n) or claims_c.get(n)
        if owner and manual.get(owner, {}).get("secguard") is False:
            continue
        if not c["uid"]:
            continue
        sg = manual.get(owner, {}).get("secguard") if owner else None
        gname = (sg.get("group") if isinstance(sg, dict) and sg.get("group") else (owner or n))
        g = grp(gname)
        g["uid"] = c["uid"]
        g["docker"].add(n)
        if c["exe"]:
            g["exe"].add(c["exe"])
        ctr_group[n] = gname

    # サービス → 使う値
    out_services = []
    wd_entries = []
    for i in sorted(svc):
        s, m = svc[i], svc[i]["m"]
        s["units"] = sorted(set(s["units"]))
        s["containers"] = sorted(set(s["containers"]))
        # ポートと L7
        lst = sorted(set(s["listen"]))
        ports = [f"{a}:{p}" for a, p in lst]
        pick = None
        if s["upstream_ports"]:
            pick = pick_listener([(a, p) for a, p in lst if p == min(s["upstream_ports"])])
        else:
            pick = pick_listener(lst)
        first_host = s["hosts"][0] if s["hosts"] else None
        if "probe" in m:
            probe = {"substr": "", "min": 200, "max": 399, **m["probe"]}
            probe = {"url": probe["url"], "min": probe["min"], "max": probe["max"], "substr": probe["substr"],
                     **{k: probe[k] for k in ("every", "bust") if k in probe}}
        elif pick and s["units"]:
            probe = probe_default(*pick)
        elif first_host and (s["containers"] or s.get("static") or not s["units"]):
            probe = {"url": f"https://{first_host}/", "min": 200, "max": 399, "substr": ""}
        elif pick:
            probe = probe_default(*pick)
        else:
            probe = None
        remote = m.get("remote", "")
        if probe:
            l7 = "http"
        elif remote:
            l7 = "remote-only"
        else:
            l7 = "no-listener"
        # 再起動
        if "restart" in m:
            restart = m["restart"]
        elif remote:
            restart = ""
        elif s["units"]:
            restart = f"systemctl restart {s['units'][0]}"
        elif s["containers"]:
            restart = f"docker restart {s['containers'][0]}"
        else:
            restart = ""
        # watchdog
        w = m.get("watchdog", {})
        wd = None
        if w is not False:
            if remote and not w:
                wd = None
            elif w.get("kind") == "systemd" or (not w and probe is None and s["units"]):
                wd = {"kind": "systemd", "target": w.get("target", s["units"][0] if s["units"] else ""),
                      "min": 0, "max": 0, "substr": "", "restart": w.get("restart", restart)}
                if not wd["target"]:
                    wd = None
            elif probe:
                wd = {"kind": "http", "target": w.get("target", probe["url"]), "min": w.get("min", probe["min"]),
                      "max": w.get("max", probe["max"]), "substr": w.get("substr", probe["substr"]),
                      "restart": w.get("restart", restart)}
        wd_name = i if wd else None
        if wd:
            wd_entries.append((i, wd))
        # guard の組(サービス側)
        gname = None
        for u in s["units"]:
            gname = gname or unit_group.get(u)
        for c in s["containers"]:
            gname = gname or ctr_group.get(c)
        if gname and wd_name:
            guards[gname]["watchdog"].add(i)
        sgm = m.get("secguard")
        if gname and isinstance(sgm, dict):
            contrib.setdefault(gname, []).append(sgm)
            g = guards[gname]
            g["exe"].update(sgm.get("exe", []))
            g["docker"].update(sgm.get("docker", []))
            g["watchdog"].update(sgm.get("watchdog", []))
            if "uid" in sgm and g["uid"] is None:
                g["uid"] = sgm["uid"]
        s["_gname"], s["_probe"], s["_l7"], s["_restart"], s["_wd"] = gname, probe, l7, restart, wd_name
        s["_ports"] = ports

    # 手書きの secguard 追加分だけで作るグループ(コンテナが落ちている等)は作らない=実体のあるものだけ
    # learnUntil
    new_state = {"v": 1, "groups": dict(state.get("groups", {})), "services": dict(state.get("services", {}))}
    guards_out = {}
    for gname in sorted(guards):
        g = guards[gname]
        if g["uid"] is None:
            continue
        if gname not in new_state["groups"]:
            new_state["groups"][gname] = now
        no_learn = any(c.get("learn") is False for c in contrib.get(gname, []))
        learn_until = 0 if no_learn else new_state["groups"][gname] + LEARN_DAYS * 86400
        entry = {}
        if g["user"]:
            entry["user"] = g["user"]
        entry.update({"uid": g["uid"], "units": sorted(g["units"]), "timers": sorted(g["timers"]),
                      "docker": sorted(g["docker"]), "watchdog": sorted(g["watchdog"]), "exe": sorted(g["exe"]),
                      "learnUntil": learn_until})
        guards_out[gname] = entry

    certs_all = set(settings.get("extraCertHosts", []))
    certs_all.update(st["host"] for st in sites)
    services_out = []
    for i in sorted(svc):
        s, m = svc[i], svc[i]["m"]
        if "firstSeen" in m:
            first = m["firstSeen"]
        else:
            first = new_state["services"].setdefault(i, now)
        certs = sorted(set(s["hosts"]) | set(m.get("certs", [])))
        certs_all.update(certs)
        gname = s["_gname"]
        if gname and gname in guards_out:
            lu = guards_out[gname]["learnUntil"]
            guard = {"group": gname, "state": "learning" if now < lu else "enforce", "learnUntil": lu, "reason": ""}
        else:
            if m.get("secguard") is False:
                reason = "excluded"
            elif m.get("remote"):
                reason = "remote"
            elif not s["units"] and not s["containers"]:
                reason = "static" if s["hosts"] else "external"   # Caddy が配る静的サイト / この VPS の外
            else:
                us = {units[u]["user"] for u in s["units"] if u in units}
                if any(units[u].get("dynamic") for u in s["units"] if u in units):
                    reason = "dynamic-user"   # DynamicUser は uid が起動ごとに変わり auditd の規則に固定できない
                else:
                    reason = "admin" if us and us <= {"debian"} else "root"
            guard = {"group": None, "state": "none", "learnUntil": 0, "reason": reason}
        url = m.get("url")
        if url is None:
            url = f"https://{s['hosts'][0]}" if s["hosts"] else ""
        services_out.append({
            "id": i, "name": m.get("name", i), "icon": m.get("icon", "⚙️"),
            "group": m.get("group", "public" if s["hosts"] else "data"), "desc": m.get("desc", ""), "url": url,
            "repo": m.get("repo", ""), "logs": m["logs"] if "logs" in m else s["logs"],
            "origin": "discovered" if s["disc"] else "manual", "firstSeen": first,
            "host": m.get("host"), "remote": m.get("remote", ""), "remoteUnits": m.get("remoteUnits", []),
            "feed": m.get("feed", ""), "units": s["units"], "containers": s["containers"],
            "ports": s["_ports"], "probe": s["_probe"], "l7": s["_l7"], "restart": s["_restart"],
            "watchdog": s["_wd"], "certs": certs, "guard": guard})

    wd_lines = []
    for i, w in wd_entries:
        wd_lines.append(wd_line(i, w))
    registry = {"v": VERSION, "at": now, "services": services_out, "guards": guards_out,
                "certHosts": sorted(certs_all), "watchdogServices": wd_lines}
    return registry, new_state


def wd_line(name, w):
    """watchdog の 1 行。検査に通らなければ Reject。"""
    need(RE_ID, name, "watchdog 名")
    kind = w["kind"]
    need(RE_RESTART, w["restart"], "restart")
    if kind == "http":
        need(RE_URL, w["target"], "target")
    elif kind == "systemd":
        need(RE_UNIT, w["target"], "target")
    else:
        raise Reject("kind が不正")
    need_int(w["min"], "min")
    need_int(w["max"], "max")
    need_substr(w["substr"])
    return "|".join([name, kind, w["target"], str(w["min"]), str(w["max"]), w["substr"], w["restart"]])


# ── 書き出し(中身が変わったときだけ) ───────────────────────────────────────────
def write_if_changed(path, data, mode, dry=False, log=print, owner=None):
    try:
        cur = read_text(path)
    except OSError:
        cur = None
    if cur == data:
        return False
    if dry:
        log(f"[dry-run] 書き換える: {path} ({0 if cur is None else len(cur)} → {len(data)} 文字)")
        return True
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    log(f"書き換えた: {path}")
    return True


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, indent=1) + "\n"


def strip_at(reg):
    return {k: v for k, v in reg.items() if k != "at"}


def read_text(path, **kw):
    with open(path, encoding="utf-8", **kw) as f:
        return f.read()


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# ── apply ──────────────────────────────────────────────────────────────────────
DROPIN = ("# secguard(自動生成 ezos-registry): 乗っ取りの兆候で止めた間は起動しない。service-watchdog・タイマー・再起動からも。\n"
          "# 戻すのは `sudo secguard-release <名前>`。\n[Unit]\nConditionPathExists=!/var/lib/secguard/quarantine/%s\n")


def watchdog_sh(reg):
    lines = ["# 自動生成 ezos-registry(手で書き換えない)。service-watchdog.sh が設定のあとに読む。",
             "SERVICES=("]
    for ln in reg["watchdogServices"]:
        lines.append("  " + shlex.quote(ln))
    lines.append(")")
    hosts = reg["certHosts"]
    for h in hosts:
        need(RE_HOST, h, "certHost")
    lines.append("CERT_HOSTS=" + shlex.quote(" ".join(hosts)))
    return "\n".join(lines) + "\n"


def audit_rules(current, guards):
    rules = []
    for g in sorted(guards, key=lambda k: guards[k]["uid"]):
        uid = need_int(guards[g]["uid"], "uid", 0, 65535)
        for arch in ("b64", "b32"):
            rules.append(f"-a always,exit -F arch={arch} -S execve,execveat -F uid={uid} -k sg_exec")
    # 重複(同じ uid の別グループ)を畳む
    rules = list(dict.fromkeys(rules))
    lines = current.splitlines()
    out, placed = [], False
    for ln in lines:
        if re.search(r"\s-k sg_exec\s*$", ln) and ln.lstrip().startswith("-a "):
            if not placed:
                out += rules
                placed = True
            continue
        if ln.strip() == "@SG_EXEC_RULES@" and not placed:
            out += rules
            placed = True
            continue
        out.append(ln)
    if not placed:
        out = rules + out
    return "\n".join(out) + "\n"


def run_cmd(cmd, dry, noexec, log):
    if dry or noexec:
        log(f"[{'dry-run' if dry else 'no-exec'}] 実行しない: {' '.join(cmd)}")
        return
    try:
        subprocess.run(cmd, check=False, timeout=60, capture_output=True)
    except (OSError, subprocess.SubprocessError) as e:
        log(f"警告: {' '.join(cmd)} に失敗: {e}")


def apply(P, reg, dry=False, force_hup=False, log=print):
    noexec = ENV("EZREG_NO_EXEC") == "1"
    changed = False
    # 1. watchdog.sh
    changed |= write_if_changed(P["watchdog"], watchdog_sh(reg), 0o644, dry, log)
    # 2. auditd
    try:
        cur = read_text(P["audit"])
    except OSError:
        cur = None
    if cur is None:
        log(f"auditd 規則が読めないので飛ばす: {P['audit']}")
    elif write_if_changed(P["audit"], audit_rules(cur, reg["guards"]), 0o640, dry, log):
        changed = True
        run_cmd(["augenrules", "--load"], dry, noexec, log)
    # 3. drop-in
    dropin_changed = False
    for g, t in sorted(reg["guards"].items()):
        need(RE_GROUP, g, "group")
        for u in t["units"]:
            need(RE_UNIT, u, "unit")
            d = os.path.join(P["dropin"], f"{u}.service.d", "90-secguard.conf")
            dropin_changed |= write_if_changed(d, DROPIN % g, 0o644, dry, log)
    if dropin_changed:
        changed = True
        run_cmd(["systemctl", "daemon-reload"], dry, noexec, log)
    # 4. secguard を読み直させる
    if changed or force_hup:
        run_cmd(["systemctl", "kill", "--kill-whom=main", "-s", "HUP", "secguard.service"], dry, noexec, log)
    return changed


# ── scan ───────────────────────────────────────────────────────────────────────
def scan(P, host=None, now=None, dry=False, no_apply=False, log=print):
    now = int(now if now is not None else time.time())
    manual, settings = load_manual(P["manual"])
    state = load_json(P["state"])
    reg, st = build(host or Host(P), manual, settings, state, now, P["caddy"])
    old = load_json(P["registry"])
    reg_changed = strip_at(old) != strip_at(reg)
    if not reg_changed:
        reg["at"] = old.get("at", now)
    changed = write_if_changed(P["registry"], dumps(reg), 0o644, dry, log) if reg_changed else False
    sch = write_if_changed(P["state"], dumps(st), 0o644, dry, log)
    guards_changed = old.get("guards") != reg["guards"]
    if not no_apply:
        # 台帳が元のままでも apply は呼ぶ(出力が手で壊されていたら直す。変わらなければ何も書かない)
        apply(P, reg, dry, force_hup=guards_changed and reg_changed, log=log)
    return reg, changed or sch


# ── 登録コマンド ───────────────────────────────────────────────────────────────
def manual_path(P, i):
    need(RE_ID, i, "id")
    return os.path.join(P["manual"], i + ".json")


def save_manual(P, i, d):
    d = validate_manual(d, i)
    os.makedirs(P["manual"], exist_ok=True)
    data = json.dumps(d, ensure_ascii=False, indent=1) + "\n"
    path = manual_path(P, i)
    try:
        if read_text(path) == data:
            return False
    except OSError:
        pass
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
    os.chmod(tmp, 0o640)
    if os.geteuid() == 0:
        try:
            import grp
            shutil.chown(tmp, "root", grp.getgrnam("debian").gr_name)
        except (KeyError, LookupError, OSError):
            pass
    os.replace(tmp, path)
    return True


def cmd_add(P, a):
    path = manual_path(P, a.id)
    d = {}
    if os.path.exists(path):
        check_perm(path)
        d = json.loads(read_text(path))
    for k in ("name", "icon", "group", "url", "repo", "desc", "remote", "feed"):
        v = getattr(a, k, None)
        if v is not None:
            d[k] = v
    if a.remote_units is not None:
        d["remoteUnits"] = [x for x in a.remote_units.split(",") if x]
    for k, attr in (("units", "units"), ("containers", "containers"), ("certs", "certs")):
        v = getattr(a, attr)
        if v is not None:
            d[k] = [x for x in v.split(",") if x]
    if a.hidden:
        d["hidden"] = True
    if a.probe_url:
        p = dict(d.get("probe", {}))
        p["url"] = a.probe_url
        for k, v in (("min", a.probe_min), ("max", a.probe_max), ("substr", a.probe_substr)):
            if v is not None:
                p[k] = v
        d["probe"] = p
    elif any(x is not None for x in (a.probe_min, a.probe_max, a.probe_substr)) and "probe" not in d:
        raise Reject("--probe-min/max/substr は --probe-url と一緒に指定する")
    changed = save_manual(P, a.id, d)
    print(("登録した: " if changed else "変更なし: ") + path)
    return 0


def cmd_remove(P, a):
    path = manual_path(P, a.id)
    if os.path.exists(path):
        os.unlink(path)
        print("消した:", path)
    else:
        print("もともと無い:", path)
    return 0


def cmd_list(P, a):
    manual, settings = load_manual(P["manual"])
    for i, m in manual.items():
        kind = "hidden" if m.get("hidden") else ("remote:" + m["remote"] if m.get("remote") else "local")
        print(f"{i}\t{kind}\t{m.get('name', '')}\t{m.get('url', '')}")
    return 0


# ── 移行 ───────────────────────────────────────────────────────────────────────
def parse_wd_conf(path):
    text = read_text(path)
    services = []
    m = re.search(r"^SERVICES=\(\s*\n(.*?)^\)", text, re.S | re.M)
    if m:
        for ln in m.group(1).splitlines():
            ln = ln.strip()
            mm = re.match(r'^"((?:[^"\\]|\\.)*)"', ln)
            if mm:
                s = re.sub(r"\\(.)", r"\1", mm.group(1))
                services.append(s.split("|"))
    ch = re.search(r'^CERT_HOSTS="([^"]*)"', text, re.M)
    return services, (ch.group(1).split() if ch else [])


def secguard_targets(src):
    """secguard.py の既定の守る対象(DEFAULT_TARGETS、古い版は TARGETS)を ast で取り出す(import しない=副作用なし)。
    空の辞書しか見つからないときは止める(黙って空にすると、移行で今の守りが抜ける)。"""
    tree = ast.parse(read_text(src))
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                name = getattr(t, "id", "")
                if name in ("DEFAULT_TARGETS", "TARGETS") and name not in found:
                    v = node.value
                    if isinstance(v, ast.BoolOp):
                        v = v.values[-1]
                    try:
                        found[name] = ast.literal_eval(v)
                    except ValueError:
                        pass
    for name in ("DEFAULT_TARGETS", "TARGETS"):
        if isinstance(found.get(name), dict) and found[name]:
            return found[name]
    raise Reject("secguard.py に守る対象の既定値(DEFAULT_TARGETS)が見つからない")


def cmd_migrate(P, a):
    out = a.out
    os.makedirs(out, exist_ok=True)
    dash = json.loads(read_text(P["dash"]))
    wd, cert_hosts = parse_wd_conf(P["wdconf"])
    wdmap = {r[0]: r for r in wd if len(r) >= 7}
    src = a.secguard_src or os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "secguard", "secguard.py")
    targets = secguard_targets(src)
    files = {}
    for s in dash.get("services", []):
        i = s["id"]
        d = {k: s[k] for k in ("name", "icon", "group", "desc", "url", "repo", "feed", "remote", "host", "remoteUnits",
                               "probe") if k in s}
        d["units"] = list(s.get("units", []))
        d["containers"] = list(s.get("containers", []))
        d["logs"] = list(s.get("logs", []))
        d["firstSeen"] = 0
        w = wdmap.get(i)
        if w:
            _, kind, target, mn, mx, sub, rs = (w + [""] * 7)[:7]
            if kind == "http":
                if "probe" not in d:
                    d["probe"] = {"url": target, "min": int(mn), "max": int(mx), "substr": sub}
                else:
                    p = d["probe"]
                    cur = (p["url"], p.get("min", 200), p.get("max", 399), p.get("substr", ""))
                    if cur != (target, int(mn), int(mx), sub):
                        d["watchdog"] = {"kind": "http", "target": target, "min": int(mn), "max": int(mx),
                                         "substr": sub, "restart": rs}
            else:
                d["watchdog"] = {"kind": "systemd", "target": target, "restart": rs}
            d["restart"] = rs
        else:
            d["watchdog"] = False
        files[i] = d
    # watchdog にあって dashboard に無い名前は、そのまま手書きに
    for nm, w in wdmap.items():
        if nm not in files and len(w) >= 7:
            _, kind, target, mn, mx, sub, rs = w[:7]
            d = {"name": nm, "group": "public", "units": [], "containers": [], "logs": [], "firstSeen": 0, "restart": rs}
            if kind == "http":
                d["probe"] = {"url": target, "min": int(mn), "max": int(mx), "substr": sub}
            else:
                d["watchdog"] = {"kind": "systemd", "target": target, "restart": rs}
            files[nm] = d
    # secguard の既定の組 → 持ち主へ
    for g, t in targets.items():
        cands = [i for i, d in files.items() if "secguard" not in d and (
            set(d["units"]) & set(t.get("units", [])) or set(d["containers"]) & set(t.get("docker", [])))]
        if not cands:
            continue
        owner = sorted(cands, key=lambda i: (i != g, list(files).index(i)))[0]
        sg = {"group": g, "exe": list(t.get("exe", [])), "learn": False}
        if "uid" in t:
            sg["uid"] = t["uid"]
        if t.get("docker"):
            sg["docker"] = list(t["docker"])
        if t.get("watchdog"):
            sg["watchdog"] = list(t["watchdog"])
        files[owner]["secguard"] = sg
    # 証明書の確認先: 発見されないホストは持ち主(url のホスト名が同じ)か _settings へ
    extra = []
    for h in cert_hosts:
        owner = next((i for i, d in files.items() if re.sub(r"^https?://", "", d.get("url", "")).split("/")[0] == h), None)
        if owner:
            files[owner].setdefault("certs", []).append(h)
        else:
            extra.append(h)
    for i, d in files.items():
        d["id"] = i
        validate_manual(d, i)
        write_json_file(os.path.join(out, i + ".json"), d)
    write_json_file(os.path.join(out, "_settings.json"), {"ignore": [], "extraCertHosts": sorted(extra)})
    print(f"移行: {len(files)} 件を {out} に書いた")
    return 0


def write_json_file(path, d):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(d, ensure_ascii=False, indent=1) + "\n")
    os.chmod(path, 0o640)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ezos-registry")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("scan")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-apply", action="store_true")
    p = sub.add_parser("apply")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("add")
    p.add_argument("id")
    for f in ("name", "icon", "group", "url", "probe-url", "probe-substr", "remote", "remote-units", "repo", "desc",
              "units", "containers", "certs", "feed"):
        p.add_argument("--" + f)
    p.add_argument("--probe-min", type=int)
    p.add_argument("--probe-max", type=int)
    p.add_argument("--hidden", action="store_true")
    p = sub.add_parser("remove")
    p.add_argument("id")
    sub.add_parser("list")
    p = sub.add_parser("migrate")
    p.add_argument("--out", required=True)
    p.add_argument("--secguard-src")
    a = ap.parse_args(argv)
    P = paths()
    try:
        if a.cmd == "scan":
            scan(P, dry=a.dry_run, no_apply=a.no_apply)
            return 0
        if a.cmd == "apply":
            reg = load_json(P["registry"])
            if not reg:
                print("registry.json が無い。先に scan", file=sys.stderr)
                return 1
            apply(P, reg, a.dry_run)
            return 0
        return {"add": cmd_add, "remove": cmd_remove, "list": cmd_list, "migrate": cmd_migrate}[a.cmd](P, a)
    except Reject as e:
        print(f"拒否: {e}", file=sys.stderr)
        return 2
    except RuntimeError as e:
        print(f"中止(前の台帳を残す): {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
