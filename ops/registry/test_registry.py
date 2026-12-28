import importlib.util
import json
import os
import shutil
import stat
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("ezreg", os.path.join(HERE, "ezos-registry.py"))
ez = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ez)

NOW = 1_800_000_000
DAY = 86400

CADDY = """
(access-log) {
  log {
    output file /data/logs/{args[0]}.access.log {
      roll_size 20mb
    }
  }
}
app.example.com {
  header {
    Content-Security-Policy "script-src 'self'" # comment
  }
  reverse_proxy host.docker.internal:3000 {
    flush_interval -1
  }
  import access-log app
}
box.example.com {
  reverse_proxy box-app:8080
  import access-log box
}
static.example.com {
  root * /data/static/site
  file_server
  import access-log staticsite
}
www.example.org {
  reverse_proxy host.docker.internal:3000
  import access-log org
}
example.org {
  redir https://www.example.org{uri} permanent
}
"""


class FakeHost(ez.Host):
    def __init__(self, P, unit_files=None, listeners=(), containers=(), uids=None):
        super().__init__(P)
        self._listeners, self._containers, self._uids = list(listeners), list(containers), uids or {}

    def unit_states(self, names):
        return {n: {"enabled": True, "active": True} for n in names}

    def listeners(self):
        return self._listeners

    def containers(self):
        return self._containers

    def uid_of(self, user):
        return self._uids.get(user)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        j = lambda *a: os.path.join(self.tmp, *a)
        for d in ("manual", "out", "caddy", "systemd", "dropin"):
            os.makedirs(j(d))
        os.chmod(j("manual"), 0o750)
        with open(j("caddy", "a.caddy"), "w") as f:
            f.write(CADDY)
        with open(j("audit.rules"), "w") as f:
            f.write("## header\n-a always,exit -F arch=b64 -S execve,execveat -F uid=1 -k sg_exec\n-w /etc/passwd -p wa -k sg_ident\n")
        self.P = {"manual": j("manual"), "out": j("out"), "caddy": j("caddy"), "audit": j("audit.rules"),
                  "systemd": j("systemd"), "dropin": j("dropin"), "dash": "", "wdconf": "",
                  "registry": j("out", "registry.json"), "state": j("out", "state.json"),
                  "watchdog": j("out", "watchdog.sh")}
        os.environ["EZREG_NO_EXEC"] = "1"
        self.addCleanup(os.environ.pop, "EZREG_NO_EXEC", None)

    def unit(self, name, user="", typ="simple", exe="/usr/bin/node x.js", timer=False, extra=""):
        with open(os.path.join(self.P["systemd"], name + ".service"), "w") as f:
            f.write(f"[Service]\nType={typ}\n{'User=' + user if user else ''}\nExecStart={exe}\n{extra}\n")
        if timer:
            open(os.path.join(self.P["systemd"], name + ".timer"), "w").write("[Timer]\n")

    def manual(self, i, d, mode=0o640):
        p = os.path.join(self.P["manual"], i + ".json")
        with open(p, "w") as f:
            json.dump(d, f)
        os.chmod(p, mode)

    def host(self, **kw):
        kw.setdefault("uids", {"appuser": 2001, "other": 2002})
        return FakeHost(self.P, **kw)

    def scan(self, host, now=NOW, **kw):
        reg, _ = ez.scan(self.P, host, now, log=lambda *_: None, **kw)
        return reg

    def svc(self, reg, i):
        return next(s for s in reg["services"] if s["id"] == i)


class CaddyTests(Base):
    def test_parse(self):
        sites = {s["host"]: s for s in ez.parse_caddy(self.P["caddy"])}
        self.assertEqual(sites["app.example.com"]["upstreams"], [("port", 3000)])
        self.assertEqual(sites["app.example.com"]["logs"], ["app"])
        self.assertEqual(sites["box.example.com"]["upstreams"], [("container", "box-app")])
        self.assertTrue(sites["static.example.com"]["static"])
        self.assertEqual(sites["static.example.com"]["logs"], ["staticsite"])
        self.assertEqual(sites["example.org"]["upstreams"], [])
        self.assertNotIn("(access-log)", sites)

    def test_log_from_output_file(self):
        with open(os.path.join(self.P["caddy"], "b.caddy"), "w") as f:
            f.write("log.example.com {\n  reverse_proxy localhost:9\n  log {\n    output file /data/logs/mylog.access.log\n  }\n}\n")
        s = [x for x in ez.parse_caddy(self.P["caddy"]) if x["host"] == "log.example.com"][0]
        self.assertEqual(s["logs"], ["mylog"])
        self.assertEqual(s["upstreams"], [("port", 9)])


class DiscoveryTests(Base):
    def test_discover_and_l7_rules(self):
        self.unit("appsvc", user="appuser")
        self.unit("noport", user="other", exe="/usr/bin/python3 y.py")
        self.manual("appsvc", {"units": ["appsvc"], "name": "アプリ"})
        h = self.host(listeners=[("appsvc", "127.0.0.1", 3000), ("appsvc", "172.17.0.1", 3000)],
                      containers=[{"name": "box-app", "image": "x", "running": True, "uid": 1001, "exe": "/usr/local/bin/node"}])
        reg = self.scan(h)
        a = self.svc(reg, "appsvc")
        self.assertEqual(a["name"], "アプリ")
        self.assertEqual(a["probe"], {"url": "http://127.0.0.1:3000/", "min": 200, "max": 399, "substr": ""})
        self.assertEqual(a["url"], "https://app.example.com")
        self.assertEqual(a["logs"], ["app", "org"])   # 同じポートを渡すサイトのログ名もまとめる
        self.assertIn("app.example.com", a["certs"])
        self.assertEqual(a["restart"], "systemctl restart appsvc")
        n = self.svc(reg, "noport")
        self.assertEqual(n["l7"], "no-listener")
        self.assertIsNone(n["probe"])
        self.assertIn("noport|systemd|noport|0|0||systemctl restart noport", reg["watchdogServices"])
        b = self.svc(reg, "box-app")   # コンテナ → Caddy のホスト名で L7
        self.assertEqual(b["probe"]["url"], "https://box.example.com/")
        self.assertEqual(b["restart"], "docker restart box-app")
        self.assertEqual(b["origin"], "discovered")
        st = self.svc(reg, "staticsite")   # 静的サイトはログ名が id
        self.assertEqual(st["l7"], "http")
        self.assertIn("example.org", reg["certHosts"])

    def test_ignore_oneshot_and_disabled_and_hidden(self):
        self.unit("job", user="other", typ="oneshot")
        self.unit("secguard")
        self.unit("hid")
        self.manual("hid", {"hidden": True, "units": ["hid"]})
        reg = self.scan(self.host())
        ids = {s["id"] for s in reg["services"]}
        self.assertTrue({"job", "secguard", "hid"}.isdisjoint(ids))

    def test_claim_units_and_containers(self):
        self.unit("web-a", user="appuser")
        self.manual("shop", {"units": ["web-a"], "containers": ["db"], "name": "ショップ"})
        h = self.host(containers=[{"name": "db", "image": "p", "running": True, "uid": 70, "exe": "/usr/local/bin/postgres"}])
        reg = self.scan(h)
        ids = {s["id"] for s in reg["services"]}
        self.assertIn("shop", ids)
        self.assertNotIn("web-a", ids)
        self.assertNotIn("db", ids)
        shop = self.svc(reg, "shop")
        self.assertEqual((shop["units"], shop["containers"]), (["web-a"], ["db"]))

    def test_double_claim_rejected(self):
        self.unit("web-a")
        self.manual("one", {"units": ["web-a"]})
        self.manual("two", {"units": ["web-a"]})
        with self.assertRaises(ez.Reject):
            self.scan(self.host())

    def test_remote_manual_only(self):
        self.manual("ext", {"remote": "jp1", "url": "https://ext.example.com", "probe": {"url": "https://ext.example.com/h", "min": 200, "max": 200}})
        reg = self.scan(self.host())
        e = self.svc(reg, "ext")
        self.assertEqual((e["origin"], e["restart"], e["watchdog"], e["guard"]["reason"]), ("manual", "", None, "remote"))


class GuardTests(Base):
    def test_group_by_user_with_oneshots_and_timers(self):
        self.unit("main", user="appuser", exe="/usr/bin/node a.js")
        self.unit("main-job", user="appuser", typ="oneshot", exe="/usr/bin/python3 j.py", timer=True)
        self.unit("rooty", user="")
        reg = self.scan(self.host(listeners=[("main", "127.0.0.1", 3000)]))
        g = reg["guards"]["appuser"]
        self.assertEqual(g["units"], ["main", "main-job"])
        self.assertEqual(g["timers"], ["main-job"])
        self.assertEqual(g["uid"], 2001)
        self.assertEqual(g["watchdog"], ["main"])
        self.assertTrue({"/usr/bin/node"} <= set(g["exe"]))
        self.assertNotIn("rooty", [u for x in reg["guards"].values() for u in x["units"]])
        self.assertEqual(self.svc(reg, "rooty")["guard"]["state"], "none")
        self.assertEqual(self.svc(reg, "rooty")["guard"]["reason"], "root")

    def test_learn_until_first_seen_plus_7_days_and_state_flips(self):
        self.unit("main", user="appuser")
        reg = self.scan(self.host(), now=NOW)
        self.assertEqual(reg["guards"]["appuser"]["learnUntil"], NOW + 7 * DAY)
        self.assertEqual(self.svc(reg, "main")["guard"]["state"], "learning")
        reg = self.scan(self.host(), now=NOW + 3 * DAY)
        self.assertEqual(reg["guards"]["appuser"]["learnUntil"], NOW + 7 * DAY)   # 最初に見た時刻が固定
        reg = self.scan(self.host(), now=NOW + 8 * DAY)
        self.assertEqual(self.svc(reg, "main")["guard"]["state"], "enforce")

    def test_migrated_group_is_not_learning(self):
        self.unit("main", user="appuser")
        self.manual("main", {"units": ["main"], "secguard": {"group": "grp", "learn": False, "exe": ["/usr/bin/rsync"]}})
        reg = self.scan(self.host())
        self.assertEqual(reg["guards"]["grp"]["learnUntil"], 0)
        self.assertIn("/usr/bin/rsync", reg["guards"]["grp"]["exe"])
        self.assertEqual(self.svc(reg, "main")["guard"]["state"], "enforce")

    def test_container_group_and_root_container(self):
        h = self.host(containers=[{"name": "c1", "image": "x", "running": True, "uid": 1001, "exe": "/usr/local/bin/node"},
                                  {"name": "c2", "image": "x", "running": True, "uid": 0, "exe": "/x"}])
        reg = self.scan(h)
        self.assertEqual(reg["guards"]["c1"]["docker"], ["c1"])
        self.assertNotIn("c2", reg["guards"])
        self.assertEqual(self.svc(reg, "c2")["guard"]["reason"], "root")

    def test_dynamic_user_is_not_guarded(self):
        self.unit("dyn", extra="DynamicUser=yes")
        reg = self.scan(self.host())
        self.assertEqual(self.svc(reg, "dyn")["guard"]["reason"], "dynamic-user")
        self.assertEqual(reg["guards"], {})

    def test_dropin_drop_in_changes_user(self):
        self.unit("main", user="debian")
        d = os.path.join(self.P["systemd"], "main.service.d")
        os.makedirs(d)
        open(os.path.join(d, "50.conf"), "w").write("[Service]\nUser=appuser\n")
        reg = self.scan(self.host())
        self.assertIn("appuser", reg["guards"])


class ApplyTests(Base):
    def test_apply_outputs_and_idempotent(self):
        self.unit("main", user="appuser")
        self.scan(self.host(listeners=[("main", "127.0.0.1", 3000)]))
        rules = open(self.P["audit"]).read()
        self.assertIn("uid=2001 -k sg_exec", rules)
        self.assertNotIn("uid=1 -k", rules)
        self.assertIn("-w /etc/passwd", rules)
        dropin = open(os.path.join(self.P["dropin"], "main.service.d", "90-secguard.conf")).read()
        self.assertIn("ConditionPathExists=!/var/lib/secguard/quarantine/appuser", dropin)
        self.assertIn("SERVICES=(", open(self.P["watchdog"]).read())

    def test_second_scan_writes_nothing(self):
        self.unit("main", user="appuser")
        h = self.host(listeners=[("main", "127.0.0.1", 3000)])
        self.scan(h)
        files = [os.path.join(r, f) for r, _, fs in os.walk(self.tmp) for f in fs]
        before = {f: (open(f, "rb").read(), os.stat(f).st_mtime_ns) for f in files}
        logs = []
        ez.scan(self.P, h, NOW + 60, log=logs.append)
        after = {f: (open(f, "rb").read(), os.stat(f).st_mtime_ns) for r, _, fs in os.walk(self.tmp) for f in fs for f in [os.path.join(r, f)]}
        self.assertEqual(before, after)
        self.assertEqual(logs, [])

    def test_dry_run_writes_nothing(self):
        self.unit("main", user="appuser")
        logs = []
        ez.scan(self.P, self.host(), NOW, dry=True, log=logs.append)
        self.assertFalse(os.path.exists(self.P["registry"]))
        self.assertTrue(any("dry-run" in x for x in logs))

    def test_registry_has_no_secret_fields(self):
        self.unit("main", user="appuser")
        reg = self.scan(self.host())
        text = json.dumps(reg).lower()
        for w in ("ntfy", "hc-ping", "topic", "password", "secret", "token"):
            self.assertNotIn(w, text)


class WatchdogQuotingTests(Base):
    def lines(self, reg):
        return ez.watchdog_sh(reg)

    def test_quoting_keeps_special_chars_inert(self):
        self.unit("main", user="appuser")
        self.manual("main", {"units": ["main"], "probe": {"url": "http://127.0.0.1:3000/x?a=1&b=2", "min": 200, "max": 200,
                                                          "substr": "<title>タイトル</title> \"ok\":true"}})
        reg = self.scan(self.host())
        sh = self.lines(reg)
        # bash で読んで、各要素が 1 つの文字列のまま・コマンド実行が起きないこと
        import subprocess
        script = sh + '\nfor r in "${SERVICES[@]}"; do printf "%s\\n" "$r"; done\necho "H=$CERT_HOSTS"\n'
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=self.tmp).stdout.splitlines()
        self.assertIn('main|http|http://127.0.0.1:3000/x?a=1&b=2|200|200|<title>タイトル</title> "ok":true|systemctl restart main', out)

    def test_malicious_values_rejected(self):
        bad_probes = [{"url": "http://127.0.0.1/$(touch /tmp/x)"}, {"url": "http://127.0.0.1/;rm -rf /"},
                      {"url": "http://127.0.0.1/`id`"}, {"url": "http://127.0.0.1/a b"}, {"url": "http://127.0.0.1/a|b"},
                      {"url": "http://127.0.0.1/", "substr": "x'; touch /tmp/y; '"}, {"url": "http://127.0.0.1/", "substr": "a|b"},
                      {"url": "http://127.0.0.1/", "substr": "$(id)"}, {"url": "ftp://127.0.0.1/"}]
        for i, p in enumerate(bad_probes):
            with self.assertRaises(ez.Reject, msg=str(p)):
                ez.validate_manual({"probe": p}, "x")
        for u in ("a;b", "a b", "$(x)", "a`b`", "../x", "a|b", ""):
            with self.assertRaises(ez.Reject, msg=u):
                ez.validate_manual({"units": [u]}, "x")
        for c in ("a b", "x;y", "$(y)"):
            with self.assertRaises(ez.Reject):
                ez.validate_manual({"containers": [c]}, "x")
        for r in ("systemctl restart a; id", "rm -rf /", "docker restart a && id", "systemctl restart $(id)", "systemctl stop a"):
            with self.assertRaises(ez.Reject, msg=r):
                ez.validate_manual({"restart": r}, "x")
        for i in ("a;b", "a b", "../x", "$(x)", ""):
            with self.assertRaises(ez.Reject):
                ez.validate_manual({}, i)
        with self.assertRaises(ez.Reject):
            ez.validate_manual({"certs": ["a.example.com; id"]}, "x")
        with self.assertRaises(ez.Reject):
            ez.validate_manual({"secguard": {"exe": ["/usr/bin/x\n-a never,exit"]}}, "x")

    def test_generated_restart_is_only_the_two_forms(self):
        self.unit("main", user="appuser")
        reg = self.scan(self.host(containers=[{"name": "box-app", "image": "i", "running": True, "uid": 0, "exe": ""}]))
        for s in reg["services"]:
            self.assertRegex(s["restart"], r"^(systemctl restart [A-Za-z0-9_.:-]+|docker restart [A-Za-z0-9_.-]+|)$")
        for ln in reg["watchdogServices"]:
            self.assertRegex(ln.split("|")[-1], r"^(systemctl restart [A-Za-z0-9_.:-]+|docker restart [A-Za-z0-9_.-]+|)$")

    def test_evil_unit_file_name_is_ignored(self):
        # ファイル名に怪しい文字があるユニットは台帳に載せない(watchdog.sh に入らない)
        with open(os.path.join(self.P["systemd"], "x;id.service"), "w") as f:
            f.write("[Service]\nExecStart=/bin/true\n")
        self.unit("fine")
        reg = self.scan(self.host())
        self.assertNotIn("x;id", [s["id"] for s in reg["services"]])
        self.assertNotIn("x;id", open(self.P["watchdog"]).read())


class ManualFileTests(Base):
    def test_group_writable_file_refused(self):
        self.manual("x", {"name": "n"}, mode=0o660)
        with self.assertRaises(ez.Reject):
            ez.load_manual(self.P["manual"])

    def test_world_writable_dir_refused(self):
        os.chmod(self.P["manual"], 0o777)
        with self.assertRaises(ez.Reject):
            ez.load_manual(self.P["manual"])

    def test_unknown_key_refused(self):
        self.manual("x", {"cmd": "id"})
        with self.assertRaises(ez.Reject):
            ez.load_manual(self.P["manual"])

    def test_add_list_remove_idempotent(self):
        class A:
            pass
        a = A()
        for k in ("name", "icon", "group", "url", "repo", "desc", "remote", "feed", "remote_units", "units", "containers", "certs",
                  "probe_url", "probe_substr", "probe_min", "probe_max"):
            setattr(a, k, None)
        a.id, a.hidden = "ext1", False
        a.name, a.url, a.remote, a.probe_url, a.probe_min, a.probe_max = "外部", "https://ext.example.com", "jp1", "https://ext.example.com/h", 200, 200
        a.remote_units = "svc1,svc2"
        self.assertEqual(ez.cmd_add(self.P, a), 0)
        p = os.path.join(self.P["manual"], "ext1.json")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o640)
        m1 = os.stat(p).st_mtime_ns
        ez.cmd_add(self.P, a)
        self.assertEqual(os.stat(p).st_mtime_ns, m1)
        d = json.load(open(p))
        self.assertEqual(d["remoteUnits"], ["svc1", "svc2"])
        self.assertEqual(d["probe"]["max"], 200)
        reg = self.scan(self.host())
        self.assertEqual(self.svc(reg, "ext1")["remoteUnits"], ["svc1", "svc2"])
        ez.cmd_remove(self.P, a)
        self.assertFalse(os.path.exists(p))
        reg = self.scan(self.host())
        self.assertNotIn("ext1", [s["id"] for s in reg["services"]])

    def test_first_seen_recorded_once(self):
        self.unit("main", user="appuser")
        r1 = self.scan(self.host(), now=NOW)
        r2 = self.scan(self.host(), now=NOW + 1000)
        self.assertEqual(self.svc(r2, "main")["firstSeen"], NOW)
        self.assertEqual(r1["services"], r2["services"])


class MigrateTests(Base):
    def test_migrate_reproduces(self):
        dash = {"services": [{"id": "appsvc", "name": "A", "units": ["appsvc"], "url": "https://app.example.com", "logs": ["app"],
                              "probe": {"url": "http://127.0.0.1:3000/healthz", "min": 200, "max": 200}}]}
        dp = os.path.join(self.tmp, "dash.json")
        json.dump(dash, open(dp, "w"))
        wp = os.path.join(self.tmp, "wd.conf")
        open(wp, "w").write('CERT_HOSTS="app.example.com other.example.com"\nSERVICES=(\n'
                            '  "appsvc|http|http://127.0.0.1:3000/|200|200|<b>ok</b>|systemctl restart appsvc"\n'
                            '  "gone|http|http://127.0.0.1:1/|200|200|\\"ok\\":true|"\n)\n')
        sg = os.path.join(self.tmp, "sg.py")
        open(sg, "w").write('X = 1\nTARGETS = SITE.get("targets") or {\n "appuser": {"user": "appuser", "units": ["appsvc"], '
                            '"watchdog": ["appsvc"], "exe": ["/usr/bin/node"]},\n}\n')
        self.P.update(dash=dp, wdconf=wp)

        class A:
            out = os.path.join(self.tmp, "mig")
            secguard_src = sg
        os.makedirs(A.out)
        ez.cmd_migrate(self.P, A)
        for fn in os.listdir(A.out):
            os.chmod(os.path.join(A.out, fn), 0o640)
        os.chmod(A.out, 0o750)
        self.unit("appsvc", user="appuser")
        self.P["manual"] = A.out
        reg = self.scan(self.host(listeners=[("appsvc", "127.0.0.1", 3000)]))
        self.assertIn("appsvc|http|http://127.0.0.1:3000/|200|200|<b>ok</b>|systemctl restart appsvc", reg["watchdogServices"])
        self.assertIn('gone|http|http://127.0.0.1:1/|200|200|"ok":true|', reg["watchdogServices"])
        a = self.svc(reg, "appsvc")
        self.assertEqual(a["probe"]["url"], "http://127.0.0.1:3000/healthz")
        self.assertEqual(reg["guards"]["appuser"]["learnUntil"], 0)
        self.assertEqual(a["firstSeen"], 0)
        self.assertIn("other.example.com", reg["certHosts"])


class MigrateSourceTests(unittest.TestCase):
    """移行は secguard.py の既定の守る対象を読む。空しか無いときは黙って空にせず止める(2026-12-28 に踏んだ)"""

    def _src(self, body):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        path = os.path.join(d, "secguard.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(body)
        return path

    def test_reads_default_targets_even_after_empty_targets(self):
        src = self._src('TARGETS = {}\nDEFAULT_TARGETS = {"web": {"user": "web", "units": ["web"], "exe": ["/usr/bin/node"]}}\n')
        self.assertEqual(list(ez.secguard_targets(src)), ["web"])

    def test_old_style_targets(self):
        src = self._src('TARGETS = SITE.get("targets") or {"web": {"user": "web", "units": ["web"], "exe": []}}\n')
        self.assertEqual(list(ez.secguard_targets(src)), ["web"])

    def test_only_empty_is_rejected(self):
        src = self._src("TARGETS = {}\n")
        with self.assertRaises(ez.Reject):
            ez.secguard_targets(src)


if __name__ == "__main__":
    unittest.main()
