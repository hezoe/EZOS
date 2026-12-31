#!/usr/bin/env python3
"""
secguard — VPS の外部に面した部分の見張り番(2026-11-14)

外から届く口(Caddy の 8 サイト・CATVPN/EZOS-Admin・SSH)と、公開サービスの中身(専用ユーザー ogn/navlog/notam/
takikawa と docker の flightlog/postgres)を見張り、攻撃らしい動きを ntfy で知らせる。対処は段階を踏む:

  1. Web で攻撃と判定した送信元 IP → ipset secguard-ban に期限付き(既定 24 時間)で入れて遮断
     (raw PREROUTING で落とすので、ホスト宛ても docker の 80/443 宛ても届かない)
     常習の区画は /etc/secguard.conf の BLOCK_NETS に書くと ipset secguard-block で期限なしに遮断する(起動時に読み直す)
  2. 乗っ取りの強い兆候 → そのサービスだけを止める(最終の対策。システム全体には広げない)
       - 公開サービスの専用ユーザーが内部(EZOS・SSH・登録 API・VPN・docker 網)へ出ようとした(SECGUARD-EGRESS)
       - 公開サービスの専用ユーザーがシェル・ネット道具・sudo などを実行した(auditd: sg_exec)
       - 公開サービスの専用ユーザーが sudo を試みた(journald: sudo)
       - 見覚えのない実行・新しい待ち受けポート(学習期間の後)
     止めたサービスは /var/lib/secguard/quarantine/<名前> を置き、systemd の条件(90-secguard.conf)と
     service-watchdog の両方が起こし直さない。戻すのは浩さんが確かめてから `secguard-release <名前>`。
  3. 管理者の設定(アカウント・sudoers・SSH の鍵・systemd・/usr/local/bin・WireGuard)の書き換え → 通知だけ
  4. おとりファイル(CANARY_DIRS の 000-confidential/)への書き込み・改名・削除 → ランサム攻撃の疑いとして至急
     (auditd: sg_canary。失敗した試みも数える。公開サービスのユーザーならそのサービスを隔離。5 分ごとに中身も照合)

入力(どれも外から来た文字列を含むので、解析は json/正規表現だけで行い、シェルには渡さない。IP は ipaddress で検証):
  - /home/debian/saas/caddy/data/logs/*.access.log(Caddy の JSON。回転に追随)
  - journalctl -f(カーネルの SECGUARD-*・sshd・sudo)
  - /var/log/audit/audit.log(auditd の sg_* 鍵)
  - ss -lntu(待ち受けポートの増減を 60 秒ごと)

  secguard.py              常駐(secguard.service)
  secguard.py --test-web   Caddy の記録を最初から読み、判定だけ表示(遮断も通知もしない)
  secguard.py --make-canaries  おとりファイルを置く(install.sh から。常駐は書き込めない囲いの中なので)

別のホスト(例 JP1・2026-11-20)では /etc/secguard.site.json で VPS 向けの既定を置き換える(無ければ VPS の既定のまま):
  {"caddy_log_dir": "/var/log/caddy", "caddy_log_globs": ["jp1.log"], "canary_dirs": [...],
   "self_ips": ["203.0.113.1/32"], "targets": {"名前": {"user": "...", "units": [...], "exe": [...]}}}
通知先は /etc/secguard.conf の NTFY_URL/NTFY_TOPIC があればそれを、無ければ service-watchdog.conf を使う。
SSH のログインは SSH_QUIET_FROM(空白区切りの IP)からなら記録だけにする(機械的なログインが多いホスト向け)。
"""
import calendar
import collections
import ipaddress
import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

CONF_PATH = os.environ.get("SECGUARD_CONF", "/etc/secguard.conf")
STATE_DIR = Path(os.environ.get("SECGUARD_STATE", "/var/lib/secguard"))
QUAR_DIR = STATE_DIR / "quarantine"
SITE_PATH = os.environ.get("SECGUARD_SITE", "/etc/secguard.site.json")
try:
    SITE = json.load(open(SITE_PATH, encoding="utf-8"))
except FileNotFoundError:
    SITE = {}
CADDY_LOG_DIR = Path(SITE.get("caddy_log_dir", "/home/debian/saas/caddy/data/logs"))
CADDY_LOG_GLOBS = SITE.get("caddy_log_globs", ["*.access.log"])

def caddy_logs():
    return sorted({f for g in CADDY_LOG_GLOBS for f in CADDY_LOG_DIR.glob(g)})
AUDIT_LOG = Path("/var/log/audit/audit.log")
WATCHDOG_CONF = "/etc/service-watchdog.conf"
IPSET = "secguard-ban"
BLOCK_IPSET = "secguard-block"      # BLOCK_NETS(恒久に遮断する区画)
BLOCK_MIN_PREFIX = 16               # 書き間違いで広い範囲を落とさないよう /16 より広い区画は受け付けない
TEST = "--test-web" in sys.argv

# おとりファイル(ランサム攻撃の早期発見・2026-11-16)。誰も触らないはずの場所に置き、auditd(sg_canary)で見張る。
# 置き場は 50-secguard.rules の sg_canary と合わせる。root の持ち物・書き込み不可にして、試みた時点で記録に残す。
CANARY_DIRS = SITE.get("canary_dirs") or ["/home/debian/000-confidential", "/home/debian/saas/000-confidential",
               "/home/debian/workspace/000-confidential", "/var/lib/000-confidential",
               "/var/backups/000-confidential", "/opt/000-confidential", "/srv/000-confidential",
               "/root/000-confidential"]
CANARY_TEXT = ("secguard decoy file (2026-11-16). Do not edit, move or delete.\n"
               "Any change to this folder is treated as a ransomware attack and raises an urgent alert.\n"
               "おとりファイルです。触らないでください(書き換え・移動・削除で至急の通知が出ます)。\n")
CANARY_FILES = ["passwords.xlsx", "customer-list.docx", "README.txt"]

# ── 設定(/etc/secguard.conf。KEY=VALUE。無ければ既定) ─────────────────────────────
def load_conf():
    c = {
        "BAN_SEC": "86400",            # 遮断の期限(秒)
        "BAN_MAX_PER_HOUR": "300",     # 1 時間に遮断する上限(暴走防止。超えたら通知して止める)
        "WEB_WINDOW_SEC": "600",       # Web の点数を数える時間幅
        "WEB_BAN_SCORE": "10",         # この点数で遮断(探り=1・危険な要求=5・認証失敗=1)
        "WEB_404_BAN": "80",           # 時間幅内の 404 がこの数で遮断
        "WEB_FLOOD_REQ": "3000",       # 5 分間の要求数がこの数で遮断(1 秒 10 件相当)
        "LEARN_UNTIL": "0",            # この時刻(epoch)までは見覚えのない実行・待ち受けを覚えるだけ(止めない)
        "CONTAINER_START_GRACE": "120",  # コンテナの起動からこの秒数の実行は起動の手順として記録だけ(止めない)
        "DIGEST_SEC": "1800",          # 設定変更のまとめ通知の間隔(遮断・記録は毎朝のまとめへ)
        "DAILY_HOUR": "7",             # 毎朝のまとめを送る時(この時台以降の最初の 1 回)
        "NOTIFY_MAX_PER_HOUR": "30",   # 通知の上限(至急の停止の通知は数えない)
        "ALLOW_IPS": "",               # 遮断しない IP/CIDR(空白区切り。自宅・事務所など。repo には書かない)
        "BLOCK_NETS": "",              # 期限なしに遮断する IPv4 区画(空白区切り。常習の発信元)
        "ACTION": "enforce",           # enforce=遮断・停止する / observe=知らせるだけ
    }
    try:
        for line in open(CONF_PATH, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            c[k.strip()] = v.split("#", 1)[0].strip().strip('"')
    except FileNotFoundError:
        pass
    return c

CONF = load_conf()
I = lambda k: int(CONF[k])
ENFORCE = CONF["ACTION"] == "enforce" and not TEST

# ── 守る対象(uid → 止める単位) ─────────────────────────────────────────────────
# group: 隔離の名前(quarantine のファイル名)。units: 止める systemd ユニット(タイマーも)。
# docker: 止めるコンテナ。watchdog: service-watchdog の名前(隔離中は起こし直さない)。
# exe: その uid が実行してよいもの(実体のパス)。ppid が 1(systemd が起動)なら起動として扱う。
DEFAULT_TARGETS = {
    "ogn": {"user": "ogn", "units": ["ogn-web", "ogn-collect", "ogn-web-drone", "ogn-web-dropzones", "ogn-web-amedas",
                                    "ogn-web-wind", "ogn-notify-receivers"],
            "timers": ["ogn-web-drone", "ogn-web-dropzones", "ogn-web-amedas", "ogn-web-wind", "ogn-notify-receivers"],
            "watchdog": ["ogn-web", "ogn-collect"], "exe": ["/usr/bin/node", "/usr/bin/python3.11"]},
    "navlog": {"user": "navlog", "units": ["navlog"], "watchdog": ["navlog"], "exe": ["/usr/bin/node"]},
    "notam": {"user": "notam", "units": ["notam"], "watchdog": ["notam"], "exe": ["/usr/bin/node"]},
    "takikawa": {"user": "takikawa", "units": ["takikawa-web"], "watchdog": ["takikawa"], "exe": ["/usr/bin/node"]},
    # R-164 (2026-12-22): 後から加わった公開サービスが漏れていた。skyjoy はファイル実体をさくらへ rsync(中で ssh)で置く。
    # ogn-comp は招待の道具を `sudo -u ogncomp env … node tools/invite.mjs` で動かすので env も許す(env の先の実行も別に判定される)。
    "skyjoy": {"user": "skyjoy", "units": ["skyjoy"], "watchdog": ["skyjoy"],
               "exe": ["/usr/bin/node", "/usr/bin/rsync", "/usr/bin/ssh"]},
    "ogn-comp": {"user": "ogncomp", "units": ["ogn-comp"], "watchdog": ["ogn-comp"], "exe": ["/usr/bin/node", "/usr/bin/env"]},
    "flightlog": {"uid": 1001, "docker": ["flightlog-app"], "watchdog": ["flightlog"], "exe": ["/usr/local/bin/node"]},
    "postgres": {"uid": 70, "docker": ["saas-postgres", "flightlog-app"], "watchdog": ["flightlog"],
                 "exe": ["/usr/local/bin/postgres"]},
}
TARGETS = {}
UID2GROUP = {}
USER2GROUP = {}

# ── 台帳(ezos-registry)から守る対象を読む(2026-12-28) ─────────────────────────────────
# /var/lib/ezos-registry/registry.json の "guards" が正本。無い・壊れているときは直前の正しい内容を使い、
# 最初から無ければ上の既定(DEFAULT_TARGETS / SITE の targets)で始める(安全網)。読み直しは SIGHUP と、
# ファイルの更新時刻の変化(60 秒ごとに確認)。隔離中のグループは読み直しても隔離のまま、台帳から消えても自動では戻さない。
REGISTRY_PATH = Path(os.environ.get("SECGUARD_REGISTRY", "/var/lib/ezos-registry/registry.json"))
GUARDS_STATUS = STATE_DIR / "guards.json"
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,63}")
_EXE_RE = re.compile(r"/[A-Za-z0-9_.+@/-]{1,255}")
_LIST_FIELDS = ("units", "timers", "docker", "watchdog")

def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)

def parse_guards(data):
    """registry.json の中身 → TARGETS 形式。境界の検査はここだけで行う。1 件でも不正なら ValueError(全体を採用しない)。"""
    if not isinstance(data, dict) or not isinstance(data.get("guards"), dict):
        raise ValueError("guards がありません")
    out = {}
    for g, t in data["guards"].items():
        if not isinstance(g, str) or not _NAME_RE.fullmatch(g):
            raise ValueError(f"グループ名が不正: {g!r}")
        if not isinstance(t, dict):
            raise ValueError(f"{g}: オブジェクトではありません")
        r = {}
        user, uid = t.get("user"), t.get("uid")
        if user is not None:
            if not isinstance(user, str) or not _NAME_RE.fullmatch(user):
                raise ValueError(f"{g}: user が不正")
            r["user"] = user
        if uid is not None:
            if not _is_int(uid) or not 1 <= uid <= 4294967294:
                raise ValueError(f"{g}: uid が不正(root は対象にしない)")
            r["uid"] = uid
        if user is None and uid is None:
            raise ValueError(f"{g}: user か uid が必要")
        for f in _LIST_FIELDS:
            v = t.get(f, [])
            if not isinstance(v, list) or not all(isinstance(x, str) and _NAME_RE.fullmatch(x) for x in v):
                raise ValueError(f"{g}: {f} が不正")
            r[f] = list(v)
        exe = t.get("exe", [])
        if not isinstance(exe, list) or not all(isinstance(x, str) and _EXE_RE.fullmatch(x) and ".." not in x.split("/")
                                                 for x in exe):
            raise ValueError(f"{g}: exe は絶対パスの一覧にしてください")
        r["exe"] = list(exe)
        lu = t.get("learnUntil", 0)
        if isinstance(lu, bool) or not isinstance(lu, (int, float)) or lu < 0:
            raise ValueError(f"{g}: learnUntil が不正")
        r["learnUntil"] = int(lu)
        out[g] = r
    return out

def build_maps(targets):
    """TARGETS を差し替え、UID2GROUP / USER2GROUP を作り直す(同じ辞書の中身を入れ替えるので参照は有効なまま)"""
    uid2, user2 = {}, {}
    for g, t in targets.items():
        if "user" in t:
            user2[t["user"]] = g
        uid = t.get("uid")
        if uid is None:
            try:
                import pwd
                uid = pwd.getpwnam(t["user"]).pw_uid
            except KeyError:
                continue
        uid2[int(uid)] = g
    TARGETS.clear(); TARGETS.update(targets)
    UID2GROUP.clear(); UID2GROUP.update(uid2)
    USER2GROUP.clear(); USER2GROUP.update(user2)

build_maps(SITE.get("targets") or DEFAULT_TARGETS)

_reg_seen = {"sig": None}
reload_requested = False

def load_registry(force=False):
    """台帳を読み直す。変わっていなければ何もしない。戻り値: 反映したら True"""
    try:
        st = REGISTRY_PATH.stat()
    except OSError:
        if _reg_seen["sig"] != "missing":
            _reg_seen["sig"] = "missing"
            log(f"registry: {REGISTRY_PATH} が読めません(直前の対象のまま)")
        return False
    sig = (st.st_mtime_ns, st.st_size)
    if sig == _reg_seen["sig"] and not force:
        return False
    _reg_seen["sig"] = sig
    try:
        new = parse_guards(json.loads(REGISTRY_PATH.read_text(encoding="utf-8")))
    except (OSError, ValueError) as e:
        log(f"registry: 読めない・不正のため直前の対象のまま: {e}")
        event("registry_invalid", error=str(e)[:300])
        return False
    for g in quarantined:            # 隔離中・台帳から消えたグループは止めたまま・情報も残す
        if g not in new and g in TARGETS:
            new[g] = TARGETS[g]
    build_maps(new)
    load_quarantined()
    event("registry_loaded", groups=sorted(new))
    log(f"registry: {len(new)} グループを読み込み {sorted(new)}")
    return True

DANGEROUS = {"sh", "bash", "dash", "zsh", "ash", "ksh", "busybox", "nc", "ncat", "netcat", "socat", "curl", "wget",
             "perl", "ruby", "php", "telnet", "ssh", "scp", "sftp", "nmap", "python2", "sudo", "su", "crontab",
             "chmod", "chown", "base64", "xmrig", "gcc", "cc", "make", "tftp", "ftp", "openssl", "awk", "gawk", "mawk"}

# VPN の中・内部・自分自身は遮断しない
NEVER_BAN = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
                                               "::1/128", "fc00::/7", "fe80::/10",
                                               *SITE.get("self_ips", ["160.16.105.64/32"]))]
for n in CONF["ALLOW_IPS"].split():
    try:
        NEVER_BAN.append(ipaddress.ip_network(n, strict=False))
    except ValueError:
        pass

# ── 記録・通知 ───────────────────────────────────────────────────────────────────
def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)

EVENTS = STATE_DIR / "events.jsonl"
def event(kind, **kw):
    """検知・遮断・停止を events.jsonl に残す(5MB で回し 4 世代)"""
    if TEST:
        return
    rec = {"ts": round(time.time(), 3), "kind": kind, **kw}
    try:
        if EVENTS.exists() and EVENTS.stat().st_size > 5 * 1024 * 1024:
            for i in range(3, 0, -1):
                a = STATE_DIR / f"events.jsonl.{i}"
                if a.exists():
                    a.rename(STATE_DIR / f"events.jsonl.{i + 1}")
            EVENTS.rename(STATE_DIR / "events.jsonl.1")
        with open(EVENTS, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as e:
        log(f"event write failed: {e}")

def read_ntfy():
    """(url, いつものトピック, 至急のトピック)。至急のトピックは 2026-12-03 から(無ければいつものトピック)。"""
    url, topic, urgent = "https://ntfy.sh", "", ""
    try:
        for line in open(WATCHDOG_CONF, encoding="utf-8"):
            m = re.match(r'\s*(NTFY_URL|NTFY_TOPIC|NTFY_TOPIC_URGENT)=["\']?([^"\'\s#]+)', line)
            if m:
                if m.group(1) == "NTFY_URL":
                    url = m.group(2)
                elif m.group(1) == "NTFY_TOPIC":
                    topic = m.group(2)
                else:
                    urgent = m.group(2)
    except OSError:
        pass
    if CONF.get("NTFY_TOPIC"):
        url, topic = CONF.get("NTFY_URL", url), CONF["NTFY_TOPIC"]
    urgent = CONF.get("NTFY_TOPIC_URGENT") or urgent or topic
    return url.rstrip("/"), topic, urgent

_sent = collections.deque()
def notify(title, body, priority="default", tags="shield", force=False):
    log(f"NOTIFY[{priority}] {title} | {body[:300]!r}")
    if TEST:
        return
    now = time.time()
    while _sent and now - _sent[0] > 3600:
        _sent.popleft()
    if not force and len(_sent) >= I("NOTIFY_MAX_PER_HOUR"):
        return
    _sent.append(now)
    url, topic, urgent = read_ntfy()
    # 2026-12-03: 至急(urgent/high)は至急のトピックへ。ふだんのお知らせに埋もれて隔離に 24 時間気づかなかったため
    if priority in ("urgent", "high", "max", "4", "5"):
        topic = urgent
    if not topic:
        return
    try:
        import base64
        t = "=?UTF-8?B?" + base64.b64encode(title.encode("utf-8")).decode("ascii") + "?="
        req = urllib.request.Request(f"{url}/{topic}", data=body[:3500].encode("utf-8"), method="POST",
                                     headers={"Title": t, "Priority": priority, "Tags": tags})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:  # noqa: BLE001
        log(f"notify failed: {e}")

HOST = os.uname().nodename
def stamp():
    return time.strftime("%Y-%m-%d %H:%M:%S JST") + " " + HOST

# ── 遮断(ipset) ─────────────────────────────────────────────────────────────────
BANS_FILE = STATE_DIR / "bans.json"
bans = {}          # ip -> {"until":, "reason":}
_ban_times = collections.deque()
_ban_paused = False
pending_digest = {"bans": [], "changes": [], "info": []}

def valid_public_ip(s):
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return None
    if ip.version != 4:   # 外部 IPv6 は受けていない(ip6tables で DROP)
        return None
    if any(ip in n for n in NEVER_BAN):
        return None
    return str(ip)

def ipset_add(ip, sec):
    subprocess.run(["ipset", "add", IPSET, ip, "timeout", str(int(sec)), "-exist"], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def save_bans():
    if TEST:
        return
    try:
        tmp = BANS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(bans, ensure_ascii=False))
        tmp.replace(BANS_FILE)
    except OSError as e:
        log(f"save bans failed: {e}")

def restore_bans():
    global bans
    try:
        bans = json.loads(BANS_FILE.read_text())
    except (OSError, ValueError):
        bans = {}
    now = time.time()
    bans = {ip: b for ip, b in bans.items() if b.get("until", 0) > now and valid_public_ip(ip)}
    if ENFORCE:
        subprocess.run(["ipset", "create", IPSET, "hash:ip", "timeout", str(I("BAN_SEC")), "-exist"], check=False)
        for ip, b in bans.items():
            ipset_add(ip, b["until"] - now)
    log(f"restored {len(bans)} bans")

def load_blocklist():
    """BLOCK_NETS を secguard-block に入れ直す。別の set に組んでから swap するので、入れ替えの間も穴が開かない。"""
    nets = []
    for n in CONF["BLOCK_NETS"].split():
        try:
            net = ipaddress.ip_network(n, strict=False)
        except ValueError:
            log(f"BLOCK_NETS: 読めない {n!r}")
            continue
        if net.version != 4 or net.prefixlen < BLOCK_MIN_PREFIX or not net.is_global \
                or any(net.overlaps(x) for x in NEVER_BAN):
            log(f"BLOCK_NETS: 受け付けない {net}(IPv4・/{BLOCK_MIN_PREFIX} 以下の広さ・外部・ALLOW_IPS 等と重ならないこと)")
            continue
        nets.append(str(net))
    if ENFORCE:
        tmp = BLOCK_IPSET + "-new"
        subprocess.run(["ipset", "create", BLOCK_IPSET, "hash:net", "-exist"], check=False)
        subprocess.run(["ipset", "destroy", tmp], check=False, stderr=subprocess.DEVNULL)
        subprocess.run(["ipset", "create", tmp, "hash:net"], check=False)
        for n in nets:
            subprocess.run(["ipset", "add", tmp, n, "-exist"], check=False)
        subprocess.run(["ipset", "swap", tmp, BLOCK_IPSET], check=False)
        subprocess.run(["ipset", "destroy", tmp], check=False)
        rule = ["PREROUTING", "-i", "ens3", "-m", "set", "--match-set", BLOCK_IPSET, "src", "-j", "DROP"]
        if subprocess.run(["iptables", "-t", "raw", "-C", *rule], stderr=subprocess.DEVNULL).returncode != 0:
            subprocess.run(["iptables", "-t", "raw", "-I", rule[0], "1", *rule[1:]], check=False)
    log(f"blocklist {len(nets)} nets: {' '.join(nets)}")

def ban(ip, reason, detail=""):
    global _ban_paused
    ip = valid_public_ip(ip)
    if not ip or ip in bans:
        return
    now = time.time()
    while _ban_times and now - _ban_times[0] > 3600:
        _ban_times.popleft()
    if len(_ban_times) >= I("BAN_MAX_PER_HOUR"):
        if not _ban_paused:
            _ban_paused = True
            notify("secguard: 遮断の上限に達しました",
                   f"1時間に {I('BAN_MAX_PER_HOUR')} 件を遮断したため、新しい遮断を一時的に止めています(大規模な攻撃か誤判定の疑い)。\n"
                   f"記録: {EVENTS}\n{stamp()}", "high", "rotating_light", force=True)
        event("ban_skipped", ip=ip, reason=reason)
        return
    _ban_paused = False
    _ban_times.append(now)
    sec = I("BAN_SEC")
    bans[ip] = {"until": now + sec, "reason": reason, "detail": detail[:200]}
    if ENFORCE:
        ipset_add(ip, sec)
    save_bans()
    event("ban", ip=ip, reason=reason, detail=detail[:300], enforced=ENFORCE)
    pending_digest["bans"].append(f"{ip} {reason}{(' ' + detail[:80]) if detail else ''}")
    log(f"BAN {ip} {reason} {detail[:120]}")

# ── 隔離(サービスの停止) ──────────────────────────────────────────────────────────
quarantined = set()

def quarantine(group, why, detail):
    t = TARGETS.get(group)
    if not t or group in quarantined:
        return
    quarantined.add(group)
    event("quarantine", group=group, why=why, detail=detail[:500], enforced=ENFORCE)
    stopped = []
    if ENFORCE:
        QUAR_DIR.mkdir(parents=True, exist_ok=True)
        for name in [group] + t.get("watchdog", []):
            (QUAR_DIR / name).write_text(f"{time.time()} {why}\n{detail[:500]}\n")
        for tm in t.get("timers", []):
            subprocess.run(["systemctl", "stop", f"{tm}.timer"], check=False)
        for u in t.get("units", []):
            subprocess.run(["systemctl", "stop", f"{u}.service"], check=False)
            stopped.append(u)
        for c in t.get("docker", []):
            subprocess.run(["docker", "update", "--restart=no", c], check=False, stdout=subprocess.DEVNULL)
            subprocess.run(["docker", "stop", "-t", "5", c], check=False, stdout=subprocess.DEVNULL)
            stopped.append(c)
    act = ("停止しました: " + ", ".join(stopped)) if ENFORCE else "観察モードのため停止していません"
    notify(f"secguard 至急: {group} を隔離",
           f"乗っ取りの強い兆候: {why}\n{detail[:900]}\n\n{act}\n"
           f"他のサービスとシステムは動いています。確かめてから `sudo secguard-release {group}` で戻します。\n{stamp()}",
           "urgent", "rotating_light,stop_sign", force=True)
    log(f"QUARANTINE {group} {why} {detail[:200]}")
    write_guards_status()

def load_quarantined():
    if QUAR_DIR.exists():
        for p in QUAR_DIR.iterdir():
            if p.name in TARGETS:
                quarantined.add(p.name)

# ── 学習(見覚えのない実行・待ち受け) ───────────────────────────────────────────────
LEARN_FILE = STATE_DIR / "learned.json"
try:
    learned = json.loads(LEARN_FILE.read_text())
except (OSError, ValueError):
    learned = {"exe": {}, "listen": []}

def learning():
    return time.time() < int(CONF["LEARN_UNTIL"] or 0)

def group_learning(g):
    """グループごとの学習期間(台帳の learnUntil。新しく加わったサービスは 7 日)。この間は止めずに記録と通知だけ。"""
    return time.time() < (TARGETS.get(g) or {}).get("learnUntil", 0)

_learn_notice_at = {}
def learn_notice(g, kind, title, body):
    """学習中に止めなかった検知の通知。同じグループ・種類は 1 時間に 1 回まで"""
    now = time.time()
    if now - _learn_notice_at.get((g, kind), 0) < 3600:
        return
    _learn_notice_at[(g, kind)] = now
    notify(title, body + "\n学習中のため止めていません。\n" + stamp(), "high", "warning")

def guards_state():
    res = {}
    for g, t in TARGETS.items():
        n = sum(1 for k in learned["exe"] if k.startswith(g + ":"))
        state = "quarantined" if g in quarantined else "learning" if group_learning(g) else "enforce"
        res[g] = {"state": state, "learnUntil": t.get("learnUntil", 0), "learnedExe": n}
    return res

_status_last = {"s": None}
def write_guards_status():
    """ダッシュボード用の状態(秘密なし・0644)。変わったときだけ書く"""
    if TEST:
        return
    body = json.dumps(guards_state(), ensure_ascii=False, sort_keys=True)
    if body == _status_last["s"]:
        return
    try:
        tmp = GUARDS_STATUS.with_suffix(".tmp")
        tmp.write_text(body)
        os.chmod(tmp, 0o644)
        tmp.replace(GUARDS_STATUS)
        _status_last["s"] = body
    except OSError as e:
        log(f"guards status write failed: {e}")

def save_learned():
    try:
        LEARN_FILE.write_text(json.dumps(learned, ensure_ascii=False, indent=1))
    except OSError:
        pass

# ── Web(Caddy の記録) ─────────────────────────────────────────────────────────────
PROBE = re.compile(r"(/\.env|/\.git|/\.svn|/\.hg|/\.aws|/\.ssh|/\.docker|/\.vscode|/\.DS_Store|wp-login|wp-admin|"
                   r"wp-content|wp-includes|xmlrpc\.php|phpmyadmin|/pma/|\.php\b|/cgi-bin/|/actuator|/server-status|"
                   r"/vendor/phpunit|/boaform|/HNAP1|/config\.json|/credentials|\.sql\b|\.bak\b|"
                   r"/backup|\.tar(\.gz)?\b|\.zip\b|/druid|/solr|/jenkins|/manager/html|/owa/|/autodiscover|/telescope|"
                   r"/_ignition|/geoserver|/hudson|/console\b|/shell\b|/wls-wsat|/invoker|/jmx-console|/setup\.cgi|/GponForm)",
                   re.I)
CRITICAL = re.compile(r"(\$\{jndi:|\$\{\$\{|\.\./\.\./|%2e%2e%2f|%2e%2e/|\.\.%2f|/etc/passwd|/etc/shadow|/proc/self/|"
                      r"union(\s|%20|\+)+select|select(\s|%20|\+).+from(\s|%20|\+)|sleep\(\d|benchmark\(|"
                      r"<script|%3cscript|javascript:|onerror=|php://|data://|expect://|file://|"
                      r"cmd=|exec=|/bin/(ba)?sh|wget(\s|%20|\+)|curl(\s|%20|\+)|;(\s|%20)*(id|uname|cat)\b|"
                      r"\|\s*(id|uname|sh|bash)\b|base64_decode|eval\(|system\(|passthru|shell_exec|allow_url_include|"
                      # シェルのコマンド置換・区切りの典型(`$(…)`・`${IFS}`)と、ブラウザが送らない生の `/../`
                      r"\$\(|\$\{IFS|/\.\./)", re.I)
web_score = collections.defaultdict(collections.deque)    # ip -> deque[(ts, pts, what)]
web_404 = collections.defaultdict(collections.deque)
web_req = collections.defaultdict(collections.deque)
web_5xx = collections.defaultdict(collections.deque)     # host -> deque[ts]
web_5xx_last = {}
web_ok = {}                                               # (ip, host, path) -> 最後に 2xx を返した ts
WEB_OK_REFETCH_SEC = 120

def _trim(dq, now, win):
    while dq and now - dq[0][0] > win:
        dq.popleft()

def on_web(d, fname):
    r = d.get("request") or {}
    ip = r.get("client_ip") or r.get("remote_ip") or ""
    # 照合は 16KB まで見る(2026-11-16: 長い base64 の後ろに `|sh` を置く注入を、2000 字で切って見逃した)
    uri = str(r.get("uri", ""))[:16384]
    host = str(r.get("host", ""))[:100]
    st = int(d.get("status") or 0)
    ts = float(d.get("ts") or time.time())
    ctype = ""
    try:
        ctype = (d.get("resp_headers") or {}).get("Content-Type", [""])[0]
    except (AttributeError, IndexError, TypeError):
        pass
    if not valid_public_ip(ip):
        return
    win = I("WEB_WINDOW_SEC")
    # 量(5 分)
    q = web_req[ip]; q.append((ts, 1, "")); _trim(q, ts, 300)
    if len(q) >= I("WEB_FLOOD_REQ"):
        ban(ip, "大量の要求", f"{len(q)}件/5分 {host}"); q.clear()
    # 5xx の多発(ホスト単位・記録とまとめ通知だけ。障害は service-watchdog が受け持つ。
    # 上流の不調で 5xx を返し続ける API(例 navlog の ATIS)があるので至急の通知にはしない)
    if st >= 500:
        h = web_5xx[host]; h.append((ts, 1, "")); _trim(h, ts, 300)
        if len(h) >= 50 and ts - web_5xx_last.get(host, 0) > 3600:
            web_5xx_last[host] = ts
            event("web_5xx_burst", host=host, count=len(h), last_uri=uri[:200])
            pending_digest["info"].append(f"{host} で 5分に 5xx {len(h)} 件(最後 {uri.split('?')[0][:60]})")
    pts, what = 0, ""
    dec = urllib.parse.unquote(uri)
    if CRITICAL.search(uri) or CRITICAL.search(dec):
        pts, what = 5, "危険な要求"
    elif PROBE.search(uri):
        pts, what = 1, "弱点探し"
    if pts and 200 <= st < 300 and ctype and not ctype.startswith("text/html"):
        # 探りに HTML 以外の中身を返した=漏れの疑い(SPA の index は text/html なので除く)
        event("web_leak", ip=ip, host=host, uri=uri[:300], status=st, ctype=ctype)
        notify(f"secguard: {host} が探りに中身を返した疑い",
               f"{ip} → {uri[:300]}\n状態 {st} / {ctype}\n確かめてください(中身が漏れていないか)。\n{stamp()}", "high", "warning")
    path = uri.split("?", 1)[0][:300]
    if 200 <= st < 300:
        web_ok[(ip, host, path)] = ts
        if len(web_ok) > 20000:
            for k in [k for k, t in web_ok.items() if ts - t > WEB_OK_REFETCH_SEC]:
                del web_ok[k]
    # 同じ IP が直前に同じ URL を 2xx で取れているなら、その 401/403 は総当たりではなく
    # ログイン済みの人の PC のソフトがクッキー無しで取り直したもの(2026-12-29 skyjoy の利用者を誤って遮断)
    refetch = ts - web_ok.get((ip, host, path), float("-inf")) <= WEB_OK_REFETCH_SEC
    if st in (401, 403) and not pts and not refetch:
        pts, what = 1, "認証の失敗"
    if pts:
        s = web_score[ip]; s.append((ts, pts, what, f"{host}{uri[:80]}")); _trim(s, ts, win)
        total = sum(x[1] for x in s)
        if total >= I("WEB_BAN_SCORE"):
            kinds = collections.Counter(x[2] for x in s)
            ban(ip, "・".join(f"{k}{v}回" for k, v in kinds.items()), "例 " + s[-1][3]); s.clear()
    if st == 404:
        n = web_404[ip]; n.append((ts, 1, "")); _trim(n, ts, win)
        if len(n) >= I("WEB_404_BAN"):
            ban(ip, "404の連発", f"{len(n)}件/{win // 60}分 {host}"); n.clear()

class Tail:
    """回転(作り直し・切り詰め)に追随して行を読む"""
    def __init__(self, path, from_start=False):
        self.path, self.f, self.ino, self.buf = Path(path), None, None, b""
        self.from_start = from_start
    def lines(self):
        try:
            st = self.path.stat()
        except FileNotFoundError:
            return []
        if self.f is None or st.st_ino != self.ino or st.st_size < self.f.tell():
            reopen = self.f is not None
            if self.f:
                self.f.close()
            self.f = open(self.path, "rb"); self.ino = st.st_ino; self.buf = b""
            if not (self.from_start or reopen):
                self.f.seek(0, 2)
        out = []
        while True:
            chunk = self.f.read(1 << 20)
            if not chunk:
                break
            self.buf += chunk
            *full, self.buf = self.buf.split(b"\n")
            out.extend(full)
            if len(out) > 200000:
                break
        return out

# ── カーネル・sshd・sudo(journald) ─────────────────────────────────────────────────
KV = re.compile(r"(\w+)=(\S*)")
ctr_hits = collections.deque()
ctr_last = 0
ssh_fail = collections.defaultdict(collections.deque)

def on_journal(j):
    msg = j.get("MESSAGE")
    if isinstance(msg, list):   # バイト列で来ることがある
        try:
            msg = bytes(msg).decode("utf-8", "replace")
        except (TypeError, ValueError):
            return
    msg = str(msg or "")
    ident = j.get("SYSLOG_IDENTIFIER", "")
    # 遮断の記録(SECGUARD-EGRESS/CTR)はカーネルだけが書く。_TRANSPORT は journald が付ける欄で、送り手は偽れない。
    # 2026-12-21: sudo の記録の中のコマンド「iptables -S SECGUARD-EGRESS」を遮断と取り違えて至急の通知を出した。
    # logger でこの文字を書くだけで偽の遮断(専用ユーザーの隔離)を起こせる穴でもあったので、カーネルの記録に限る。
    kernel = j.get("_TRANSPORT") == "kernel"
    if kernel and "SECGUARD-EGRESS" in msg:
        f = dict(KV.findall(msg))
        uid = int(f.get("UID", "-1") or -1)
        g = UID2GROUP.get(uid)
        detail = f"uid={uid} 宛先 {f.get('DST')}:{f.get('DPT', '')} {f.get('PROTO', '')} 出口 {f.get('OUT', '')}"
        event("egress_block", uid=uid, group=g, msg=msg[:300])
        if g:
            quarantine(g, "内部(EZOS・SSH・登録API・VPN・docker網)へ出ようとした", detail)
        else:
            notify("secguard: 内部への接続の拒否", detail + "\n" + stamp(), "high")
    elif kernel and "SECGUARD-CTR" in msg:
        global ctr_last
        now = time.time()
        ctr_hits.append(now)
        while ctr_hits and now - ctr_hits[0] > 600:
            ctr_hits.popleft()
        f = dict(KV.findall(msg))
        event("container_block", src=f.get("SRC"), dst=f.get("DST"), dpt=f.get("DPT"), iface=f.get("IN"))
        if now - ctr_last > 1800:
            ctr_last = now
            notify("secguard: コンテナが禁止先へ接続しようとした",
                   f"{f.get('SRC')} → {f.get('DST')}:{f.get('DPT', '')} ({f.get('IN')}→{f.get('OUT', 'ホスト')})\n"
                   f"10分で {len(ctr_hits)} 件。Caddy/flightlog/postgres の乗っ取りの兆候の可能性。\n{stamp()}", "high", "warning")
    elif ident == "sshd" or j.get("_COMM") == "sshd":
        m = re.search(r"Accepted (\S+) for (\S+) from (\S+)", msg)
        if m:
            event("ssh_login", method=m.group(1), user=m.group(2), ip=m.group(3))
            if m.group(3) in CONF.get("SSH_QUIET_FROM", "").split():
                return
            notify("secguard: SSH ログイン", f"{m.group(2)} ← {m.group(3)} ({m.group(1)})\n{stamp()}", "default", "key")
            return
        m = re.search(r"(Failed \S+|Invalid user \S*) .*?from (\S+)", msg)
        if m:
            ip = m.group(2); now = time.time()
            q = ssh_fail[ip]; q.append((now, 1, "")); _trim(q, now, 600)
            event("ssh_fail", ip=ip, msg=msg[:200])
            if len(q) == 5:
                notify("secguard: SSH の失敗が続いています", f"{ip} から10分で5回。SSH は操作者の VPN からだけ届くはずです。\n{stamp()}", "high")
    elif ident == "sudo":
        m = re.match(r"\s*(\S+) : (.*)", msg)
        if not m:
            return
        user, rest = m.group(1), m.group(2)
        g = USER2GROUP.get(user)
        bad = re.search(r"NOT in sudoers|incorrect password|authentication failure|command not allowed", rest)
        if g:
            event("sudo_by_service", user=user, msg=msg[:300])
            quarantine(g, "公開サービスのユーザーが sudo を試みた", msg[:300])
        elif bad:
            event("sudo_fail", user=user, msg=msg[:300])
            notify("secguard: sudo の失敗", msg[:400] + "\n" + stamp(), "high")

# ── auditd ────────────────────────────────────────────────────────────────────────
AUD_KV = re.compile(r'(\w+)=("(?:[^"]*)"|\S+)')

def aud_val(v):
    if v.startswith('"'):
        return v[1:-1]
    if re.fullmatch(r"[0-9A-F]+", v) and len(v) % 2 == 0 and len(v) >= 2:
        try:
            return bytes.fromhex(v).decode("utf-8", "replace")   # 空白などを含む値は16進で来る
        except ValueError:
            pass
    return v

def parent_comm(ppid):
    try:
        return Path(f"/proc/{int(ppid)}/comm").read_text().strip()
    except (OSError, ValueError):
        return ""

# コンテナの起動の手順(Alpine の env・id・sh は busybox)を乗っ取りと取り違えない(2026-11-18、
# Docker 更新の再起動で flightlog・postgres を隔離した誤検知)。起動は root の docker 操作でしか起きない
started_cache = {}

def container_just_started(g):
    ctrs = TARGETS[g].get("docker", [])
    if not ctrs:
        return False
    c, now = ctrs[0], time.time()   # その uid が動くコンテナ(postgres の 2 つ目は巻き添えで止めるだけ)
    t, at = started_cache.get(c, (0.0, 0.0))
    if now - at > 5:
        try:
            out = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", c], capture_output=True,
                                 text=True, timeout=10).stdout.strip()
            m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", out)
            t = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")) if m else 0.0
        except (OSError, subprocess.SubprocessError):
            t = 0.0
        started_cache[c] = (t, now)
    return 0 <= now - t < I("CONTAINER_START_GRACE")

CHANGE_KEYS = {"sg_ident": "アカウント", "sg_priv": "sudo の設定", "sg_keys": "SSH の鍵", "sg_sshd": "SSH の設定",
               "sg_units": "systemd", "sg_bin": "/usr/local の実行ファイル", "sg_wg": "WireGuard", "sg_cron": "cron",
               "sg_secguard": "secguard 自身"}
URGENT_KEYS = {"sg_ident", "sg_priv", "sg_keys", "sg_secguard"}
PKG_EXES = {"/usr/bin/dpkg", "/usr/bin/apt", "/usr/bin/apt-get", "/usr/lib/apt/methods/http", "/usr/bin/unattended-upgrade"}

def on_audit_event(recs):
    sc = next((r for r in recs if r.get("type") == "SYSCALL"), None)
    if not sc:
        return
    key = aud_val(sc.get("key", ""))
    exe = aud_val(sc.get("exe", ""))
    uid = int(sc.get("uid", "-1")) if sc.get("uid", "").lstrip("-").isdigit() else -1
    auid = sc.get("auid", "")
    ppid = sc.get("ppid", "0")
    paths = [aud_val(r.get("name", "")) for r in recs if r.get("type") == "PATH" and r.get("name")]
    if key == "sg_canary":
        if sc.get("pid") == str(os.getpid()):
            return          # 起動時に自分で作った分
        ok = sc.get("success", "") == "yes"
        cwd = next((aud_val(r.get("cwd", "")) for r in recs if r.get("type") == "CWD"), "")
        comm = aud_val(sc.get("comm", ""))
        detail = (f"{exe} ({comm}) uid={uid} auid={auid} syscall={sc.get('syscall', '?')} "
                  f"{'成功' if ok else '失敗(拒否)'}\n対象: {', '.join(p for p in paths[:4] if p)} (cwd {cwd})")
        canary_hit("触られました(書き込み・改名・削除の試み)", detail, UID2GROUP.get(uid))
        return
    if key == "sg_exec":
        g = UID2GROUP.get(uid)
        if not g:
            return
        base = os.path.basename(exe)
        pc = parent_comm(ppid)
        ex = next((r for r in recs if r.get("type") == "EXECVE"), {})
        argv = " ".join(aud_val(ex[k]) for k in sorted((k for k in ex if re.fullmatch(r"a\d+", k)), key=lambda k: int(k[1:])))[:300]
        started_by_systemd = ppid == "1"
        docker_exec = pc.startswith("containerd-shim") or pc.startswith("runc")
        detail = f"{exe} ({argv}) uid={uid} 親={pc or '?'}({ppid})"
        if exe in TARGETS[g]["exe"]:
            return
        if docker_exec:
            # 管理者の docker exec(ホストの root でしかできない)。記録だけ
            event("exec_docker", group=g, exe=exe, argv=argv)
            pending_digest["info"].append(f"docker exec {g}: {exe}")
            return
        container_start = not started_by_systemd and container_just_started(g)
        if base in DANGEROUS and container_start:
            event("exec_container_start", group=g, exe=exe, argv=argv, parent=pc)
            pending_digest["info"].append(f"コンテナ起動中の実行 {g}: {exe} ({argv[:60]})")
            return
        if base in DANGEROUS and not started_by_systemd:
            event("exec_dangerous", group=g, exe=exe, argv=argv, ppid=ppid, parent=pc, learning=group_learning(g))
            if group_learning(g):
                learn_notice(g, "exec_dangerous", f"secguard: {g} が {base} を実行しました", detail)
                return
            quarantine(g, f"公開サービスのユーザーが {base} を実行した", detail)
            return
        k = f"{g}:{exe}"
        if k in learned["exe"]:
            return
        if learning() or group_learning(g) or started_by_systemd or container_start:
            learned["exe"][k] = time.time(); save_learned()
            event("exec_learned", group=g, exe=exe, argv=argv, parent=pc)
            pending_digest["info"].append(f"覚えた実行 {g}: {exe}" + ("(systemd が起動)" if started_by_systemd else "(コンテナの起動中)" if container_start else ""))
        else:
            event("exec_unknown", group=g, exe=exe, argv=argv, ppid=ppid, parent=pc)
            quarantine(g, "公開サービスのユーザーが見覚えのないものを実行した", detail)
    elif key in CHANGE_KEYS:
        if exe in PKG_EXES or os.path.basename(exe) in ("dpkg", "unattended-upgr"):
            return
        what = CHANGE_KEYS[key]
        who = f"auid={auid} uid={uid} {exe}"
        event("config_change", key=key, exe=exe, auid=auid, uid=uid, paths=paths[:5])
        line = f"{what}: {', '.join(p for p in paths[:3] if p)} ← {who}"
        if key in URGENT_KEYS:
            notify(f"secguard: {what}が書き換えられました", line + "\n心当たりが無ければ乗っ取りの疑い。\n" + stamp(), "high", "warning")
        else:
            pending_digest["changes"].append(line)

aud_cur = {"serial": None, "recs": [], "t": 0.0}

# ── おとりファイル ─────────────────────────────────────────────────────────────────
canary_alert = {"t": 0.0, "n": 0}

def ensure_canaries():
    """無いおとりを作る(中身が違う既存のものは証拠として残し、照合で知らせ続ける)。
    常駐は書き込みのできない囲いの中で動くので、install.sh が `secguard.py --make-canaries` で呼ぶ"""
    for d in CANARY_DIRS:
        try:
            os.makedirs(d, mode=0o755, exist_ok=True)
            os.chown(d, 0, 0); os.chmod(d, 0o755)
            for f in CANARY_FILES:
                p = os.path.join(d, f)
                if not os.path.exists(p):
                    with open(p, "w") as fh:
                        fh.write(CANARY_TEXT)
                    os.chown(p, 0, 0); os.chmod(p, 0o444)
        except OSError as e:
            log(f"canary {d}: {e}")

def canary_hit(what, detail, group=None):
    """ランサム攻撃の疑い。至急の通知は 10 分に 1 回まで(暗号化は大量の記録を出すので)、残りは数えてまとめに"""
    canary_alert["n"] += 1
    event("canary", what=what, detail=detail[:500], group=group)
    if group:
        quarantine(group, f"公開サービスのユーザーがおとりファイルに触った({what})", detail)
    if time.time() - canary_alert["t"] < 600:
        pending_digest["info"].append(f"おとり {what}: {detail[:120]}")
        return
    canary_alert["t"] = time.time()
    notify("secguard 至急: ランサム攻撃の疑い",
           f"おとりファイルが{what}。\n{detail[:900]}\n\n"
           f"誰も触らないはずのファイルです。心当たりが無ければ、ファイルの暗号化が始まっている疑いがあります。\n"
           f"バックアップ(さくら)は VPS からは消せない作りです。VPS を止めるか、さくらのコンソールから確かめてください。\n{stamp()}",
           "urgent", "rotating_light,lock", force=True)
    log(f"CANARY {what} {detail[:200]}")

def check_audit_enabled():
    """R-166 (2026-12-22): カーネルの監査が止まっていないか(5 分ごと)。止まっていたら有効に戻して知らせる。
    この Debian の journald は Audit= の既定が no で、journald の再起動(install.sh・systemd の更新)のたびに監査を止める。
    zz-secguard-journald.conf の Audit=yes で防ぐが、ほかの原因(auditctl -e 0 など)でも黙って効かなくならないように。
    戻すのは「本来の状態に戻す」だけなので、observe の設定でも戻す。"""
    out = subprocess.run(["auditctl", "-s"], capture_output=True, text=True, timeout=10).stdout
    m = re.search(r"^enabled (\d+)", out, re.M)
    if not m or m.group(1) != "0":
        return
    restored = subprocess.run(["auditctl", "-e", "1"], capture_output=True, timeout=10).returncode == 0
    event("audit_disabled", restored=restored)
    log(f"AUDIT カーネルの監査が止まっていた restored={restored}")
    notify("secguard: カーネルの監査が止まっていました",
           ("有効に戻しました。" if restored else "戻せませんでした(sudo auditctl -e 1 で戻す)。")
           + "止まっていた間、公開サービスの実行・おとりファイルへの書き込みは記録されていません。\n"
           + "心当たり(journald の再起動・systemd の更新)が無ければ乗っ取りの疑い。\n" + stamp(), "high", "warning")

def check_canaries():
    """auditd が止められても気づけるよう、中身・持ち主も照合する"""
    bad = []
    for d in CANARY_DIRS:
        for f in CANARY_FILES:
            p = os.path.join(d, f)
            try:
                st = os.lstat(p)
                with open(p, errors="replace") as fh:
                    ok = fh.read(4096) == CANARY_TEXT and st.st_uid == 0 and not os.path.islink(p)
            except OSError:
                ok = False
            if not ok:
                bad.append(p)
    if bad:
        canary_hit("書き換えられているか消えています", "照合: " + ", ".join(bad[:8]) + (f" ほか {len(bad) - 8} 件" if len(bad) > 8 else ""))

def aud_flush():
    """溜めた 1 件分(同じ通し番号の行)を処理する。EOE が出ない環境があるので、番号が変わった時と 1 秒たった時に出す"""
    recs, aud_cur["recs"], aud_cur["serial"] = aud_cur["recs"], [], None
    if recs:
        on_audit_event(recs)

def on_audit_line(line):
    m = re.match(r"type=(\S+) msg=audit\((\d+\.\d+):(\d+)\):\s*(.*)", line)
    if not m:
        return
    typ, serial, rest = m.group(1), m.group(3), m.group(4)
    if serial != aud_cur["serial"]:
        aud_flush()
        aud_cur["serial"] = serial
    if typ == "EOE":
        aud_flush()
        return
    rest = rest.split("\x1d", 1)[0]   # ENRICHED 形式の後ろ(大文字の欄)は使わない
    rec = {"type": typ}
    for k, v in AUD_KV.findall(rest):
        rec.setdefault(k, v)
    aud_cur["recs"].append(rec); aud_cur["t"] = time.time()

# ── 待ち受けポート ──────────────────────────────────────────────────────────────────
def listeners():
    out = subprocess.run(["ss", "-lntuHp"], capture_output=True, text=True).stdout
    res = set()
    for l in out.splitlines():
        p = l.split()
        if len(p) < 5:
            continue
        local = p[4]
        if local.startswith("127.") or local.startswith("[::1]") or local.startswith("[::ffff:127."):
            continue
        pid = re.search(r"pid=(\d+)", l)
        uid = -1
        if pid:
            try:
                uid = os.stat(f"/proc/{pid.group(1)}").st_uid
            except OSError:
                pass
        port = local.rsplit(":", 1)[-1]
        if p[0] == "udp" and port.isdigit() and int(port) >= 32768 and uid not in UID2GROUP:
            continue   # 問い合わせ用の一時ポート(名前解決など)は待ち受けではない
        res.add((p[0], local, uid))
    return res

listen_base = None
def check_listeners():
    global listen_base
    cur = listeners()
    keys = {f"{a}|{b}" for a, b, _ in cur}
    if listen_base is None:
        listen_base = keys | set(learned.get("listen", []))
        learned["listen"] = sorted(listen_base); save_learned()
        return
    for proto, local, uid in cur:
        k = f"{proto}|{local}"
        if k in listen_base:
            continue
        g = UID2GROUP.get(uid)
        listen_base.add(k)
        event("listen_new", proto=proto, local=local, uid=uid, group=g)
        if g and not learning() and not group_learning(g):
            quarantine(g, "公開サービスのユーザーが新しいポートで待ち受けた", f"{proto} {local} uid={uid}")
        else:
            learned["listen"] = sorted(listen_base); save_learned()
            note = "\n学習中のため止めていません。" if g and group_learning(g) else ""
            notify("secguard: 新しい待ち受けポート", f"{proto} {local} uid={uid}\n心当たりが無ければ確かめてください。{note}\n{stamp()}", "high")

# ── まとめ通知 ─────────────────────────────────────────────────────────────────────
# 2026-12-03: 30 分ごとのまとめは「設定の書き換え」があったときだけ送る。自動の遮断(手を動かす必要が無い)と記録は
# 毎朝 DAILY_HOUR 時台の最初の 1 回にまとめて送り、何も無い日も「異常なし」を送る(1 日 7 回ほどの「遮断1・変更0」が
# 至急の通知を埋もれさせていたため)。
last_digest = time.time()
daily = {"bans": [], "changes": 0, "info": [], "day": time.strftime("%Y-%m-%d") if time.localtime().tm_hour >= 7 else ""}
def daily_digest():
    lt = time.localtime()
    today = time.strftime("%Y-%m-%d", lt)
    if lt.tm_hour < I("DAILY_HOUR") or daily["day"] == today:
        return
    daily["day"] = today
    b, c, i = daily["bans"], daily["changes"], daily["info"]
    if not (b or c or i):
        notify("secguard: 毎朝のまとめ(異常なし)", "過去 24 時間: 遮断 0・設定の書き換え 0・記録 0。\n" + stamp(), "low")
    else:
        parts = [f"過去 24 時間: 遮断 {len(b)}・設定の書き換え {c}・記録 {len(i)}"]
        if b:
            parts.append(f"遮断{'' if ENFORCE else '(観察モード=実際には遮断していない)'}:\n" + "\n".join(b[:15]) +
                         (f"\n…ほか {len(b) - 15} 件" if len(b) > 15 else ""))
        if i:
            parts.append("記録:\n" + "\n".join(i[:10]) + (f"\n…ほか {len(i) - 10} 件" if len(i) > 10 else ""))
        notify(f"secguard: 毎朝のまとめ(遮断{len(b)}・変更{c})", "\n\n".join(parts) + "\n" + stamp(), "low")
    daily["bans"], daily["changes"], daily["info"] = [], 0, []

def digest():
    global last_digest
    daily_digest()
    if time.time() - last_digest < I("DIGEST_SEC"):
        return
    last_digest = time.time()
    b, c, i = pending_digest["bans"], pending_digest["changes"], pending_digest["info"]
    daily["bans"] = (daily["bans"] + b)[-500:]; daily["changes"] += len(c); daily["info"] = (daily["info"] + i)[-500:]
    if not c:                      # 設定の書き換えが無ければ送らず、毎朝のまとめへ
        pending_digest["bans"], pending_digest["changes"], pending_digest["info"] = [], [], []
        return
    parts = []
    if b:
        parts.append(f"遮断 {len(b)} 件(24時間){'' if ENFORCE else '※観察モード=実際には遮断していない'}:\n" +
                     "\n".join(b[:15]) + (f"\n…ほか {len(b) - 15} 件" if len(b) > 15 else ""))
    if c:
        parts.append(f"設定の書き換え {len(c)} 件:\n" + "\n".join(c[:10]))
    if i:
        parts.append("記録:\n" + "\n".join(i[:10]))
    notify(f"secguard: まとめ(遮断{len(b)}・変更{len(c)})", "\n\n".join(parts) + "\n" + stamp(), "low" if not c else "default")
    pending_digest["bans"], pending_digest["changes"], pending_digest["info"] = [], [], []

# ── 本体 ────────────────────────────────────────────────────────────────────────────
def journal_reader(q):
    while True:
        p = subprocess.Popen(["journalctl", "-f", "-n", "0", "-o", "json", "_TRANSPORT=kernel", "+",
                              "SYSLOG_IDENTIFIER=sshd", "+", "SYSLOG_IDENTIFIER=sudo"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        for line in p.stdout:
            try:
                q.append(("j", json.loads(line)))
            except ValueError:
                pass
        p.wait(); time.sleep(5)

def _on_sighup(signum, frame):
    global reload_requested
    reload_requested = True

def main():
    os.umask(0o077)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o711)          # 中身は root だけ。quarantine/ だけは watchdog 等が有無を見られるように
    QUAR_DIR.mkdir(exist_ok=True)
    os.chmod(QUAR_DIR, 0o755)
    for f in ("events.jsonl", "bans.json", "learned.json"):
        if (STATE_DIR / f).exists():
            os.chmod(STATE_DIR / f, 0o600)
    if "--make-canaries" in sys.argv:
        ensure_canaries()
        return
    if TEST:
        n = 0
        for f in caddy_logs():
            for line in open(f, "rb"):
                try:
                    on_web(json.loads(line), f.name); n += 1
                except (ValueError, KeyError, TypeError):
                    pass
        print(f"--test-web: {n} 行・遮断候補 {len(bans)} 件")
        for ip, b in sorted(bans.items(), key=lambda x: x[1]["until"]):
            print(f"  {ip:16} {b['reason']}  {b['detail'][:90]}")
        return
    restore_bans(); load_blocklist()
    signal.signal(signal.SIGHUP, _on_sighup)
    if not load_registry(force=True):
        log("registry: 台帳が無いので既定の対象で始めます")
    load_quarantined()
    write_guards_status()
    log(f"secguard start enforce={ENFORCE} learning={learning()} targets={UID2GROUP}")
    q = collections.deque()
    threading.Thread(target=journal_reader, args=(q,), daemon=True).start()
    tails = {}
    audit = Tail(AUDIT_LOG)
    last_listen = 0
    last_canary = time.time()
    last_auditchk = 0
    last_reg = time.time()
    while True:
        global reload_requested
        if reload_requested or time.time() - last_reg > 60:
            forced, reload_requested, last_reg = reload_requested, False, time.time()
            try:
                load_registry(force=forced)
                write_guards_status()
            except Exception as e:  # noqa: BLE001
                log(f"registry reload: {e}")
        for f in caddy_logs():
            if f not in tails:
                tails[f] = Tail(f)
            for line in tails[f].lines():
                try:
                    on_web(json.loads(line), f.name)
                except (ValueError, KeyError, TypeError, AttributeError) as e:
                    if not isinstance(e, ValueError):
                        log(f"web parse: {e}")
        for line in audit.lines():
            try:
                on_audit_line(line.decode("utf-8", "replace"))
            except Exception as e:  # noqa: BLE001
                log(f"audit parse: {e}")
        if aud_cur["recs"] and time.time() - aud_cur["t"] > 1:
            try:
                aud_flush()
            except Exception as e:  # noqa: BLE001
                log(f"audit parse: {e}")
        while q:
            _, j = q.popleft()
            try:
                on_journal(j)
            except Exception as e:  # noqa: BLE001
                log(f"journal parse: {e}")
        if time.time() - last_listen > 60:
            last_listen = time.time()
            try:
                check_listeners()
            except Exception as e:  # noqa: BLE001
                log(f"listen: {e}")
        if time.time() - last_canary > 300:
            last_canary = time.time()
            try:
                check_canaries()
            except Exception as e:  # noqa: BLE001
                log(f"canary: {e}")
        if time.time() - last_auditchk > 300:
            last_auditchk = time.time()
            try:
                check_audit_enabled()
            except Exception as e:  # noqa: BLE001
                log(f"auditchk: {e}")
        digest()
        time.sleep(1)

if __name__ == "__main__":
    main()
