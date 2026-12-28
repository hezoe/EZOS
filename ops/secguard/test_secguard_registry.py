"""secguard の台帳(registry)読み込みと、グループごとの学習のテスト。
実行: python3 -m unittest ops/secguard/test_secguard_registry.py(本番の設定・状態・通知には触れない)"""
import importlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def load_module(tmp):
    """設定・状態・台帳の置き場を一時ディレクトリへ向けて secguard を読み込み直す"""
    conf = tmp / "secguard.conf"
    conf.write_text("ACTION=observe\nLEARN_UNTIL=0\n")
    os.environ.update({"SECGUARD_CONF": str(conf), "SECGUARD_STATE": str(tmp / "state"),
                       "SECGUARD_SITE": str(tmp / "no-site.json"), "SECGUARD_REGISTRY": str(tmp / "registry.json")})
    (tmp / "state").mkdir(exist_ok=True)
    sys.path.insert(0, str(HERE))
    sys.modules.pop("secguard", None)
    return importlib.import_module("secguard")


def guard(**kw):
    g = {"user": "svc1", "uid": 59001, "units": ["svc1"], "timers": [], "docker": [], "watchdog": ["svc1"],
         "exe": ["/usr/bin/node"], "learnUntil": 0}
    g.update(kw)
    return g


def audit_exec(uid, exe, ppid="1"):
    """sg_exec の 1 件分(SYSCALL と EXECVE)"""
    return [{"type": "SYSCALL", "key": '"sg_exec"', "exe": f'"{exe}"', "uid": str(uid), "ppid": ppid, "auid": "4294967295"},
            {"type": "EXECVE", "a0": f'"{exe}"'}]


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.sg = load_module(self.tmp)
        self.addCleanup(self._td.cleanup)
        self.q = mock.patch.object(self.sg, "quarantine").start()
        self.n = mock.patch.object(self.sg, "notify").start()
        self.addCleanup(mock.patch.stopall)

    def write_registry(self, guards, mtime_bump=0):
        p = self.tmp / "registry.json"
        p.write_text(json.dumps({"v": 1, "guards": guards}))
        if mtime_bump:
            os.utime(p, (time.time() + mtime_bump, time.time() + mtime_bump))


class LoadAndValidate(Base):
    def test_defaults_when_no_registry(self):
        self.assertFalse(self.sg.load_registry(force=True))
        self.assertEqual(set(self.sg.TARGETS), set(self.sg.DEFAULT_TARGETS))
        self.assertIn("ogn", self.sg.TARGETS)

    def test_load_replaces_targets_and_maps(self):
        self.write_registry({"svc1": guard()})
        self.assertTrue(self.sg.load_registry())
        self.assertEqual(list(self.sg.TARGETS), ["svc1"])
        self.assertEqual(self.sg.UID2GROUP, {59001: "svc1"})
        self.assertEqual(self.sg.USER2GROUP, {"svc1": "svc1"})

    def test_invalid_file_keeps_last_good(self):
        self.write_registry({"svc1": guard()})
        self.sg.load_registry()
        for bad in ({"svc1": guard(uid="59001")}, {"svc1": guard(uid=0)}, {"svc1": guard(uid=True)},
                    {"bad name!": guard()}, {"svc1": guard(exe=["usr/bin/node"])},
                    {"svc1": guard(exe=["/usr/../bin/sh"])}, {"svc1": guard(units=["a;b"])},
                    {"svc1": guard(learnUntil=-1)}, {"svc1": {"units": []}}):
            self.write_registry(bad, mtime_bump=10 + len(json.dumps(bad)))
            self.assertFalse(self.sg.load_registry(), bad)
            self.assertEqual(list(self.sg.TARGETS), ["svc1"])
        (self.tmp / "registry.json").write_text("{not json")
        os.utime(self.tmp / "registry.json", (time.time() + 99, time.time() + 99))
        self.assertFalse(self.sg.load_registry())
        self.assertEqual(self.sg.UID2GROUP, {59001: "svc1"})

    def test_unchanged_mtime_not_reloaded_and_sighup_forces(self):
        self.write_registry({"svc1": guard()})
        self.assertTrue(self.sg.load_registry())
        self.assertFalse(self.sg.load_registry())
        self.assertTrue(self.sg.load_registry(force=True))

    def test_reload_keeps_quarantine_and_removed_group(self):
        self.write_registry({"svc1": guard(), "svc2": guard(user="svc2", uid=59002, units=["svc2"])})
        self.sg.load_registry()
        self.sg.quarantined.add("svc1")
        self.write_registry({"svc2": guard(user="svc2", uid=59002, units=["svc2"])}, mtime_bump=30)
        self.assertTrue(self.sg.load_registry())
        self.assertIn("svc1", self.sg.quarantined)
        self.assertIn("svc1", self.sg.TARGETS)          # 消えても隔離中は情報を残す
        self.assertEqual(self.sg.guards_state()["svc1"]["state"], "quarantined")
        self.assertEqual(self.sg.UID2GROUP[59001], "svc1")

    def test_status_file(self):
        self.write_registry({"svc1": guard(learnUntil=int(time.time()) + 3600)})
        self.sg.load_registry()
        self.sg.write_guards_status()
        p = self.sg.GUARDS_STATUS
        self.assertEqual(oct(p.stat().st_mode & 0o777), "0o644")
        st = json.loads(p.read_text())
        self.assertEqual(st["svc1"]["state"], "learning")
        self.assertEqual(st["svc1"]["learnedExe"], 0)


class Learning(Base):
    def setUp(self):
        super().setUp()
        soon = int(time.time()) + 3600
        self.write_registry({"new": guard(user="new", uid=59010, learnUntil=soon),
                             "old": guard(user="old", uid=59011, learnUntil=0)})
        self.sg.load_registry()

    def test_unknown_exec_learned_in_learning_group_only(self):
        self.sg.on_audit_event(audit_exec(59010, "/opt/x/tool", ppid="4242"))
        self.q.assert_not_called()
        self.assertIn("new:/opt/x/tool", self.sg.learned["exe"])
        self.sg.on_audit_event(audit_exec(59011, "/opt/x/tool", ppid="4242"))
        self.q.assert_called_once()
        self.assertEqual(self.q.call_args[0][0], "old")

    def test_dangerous_exec_notifies_without_quarantine(self):
        self.sg.on_audit_event(audit_exec(59010, "/usr/bin/curl", ppid="4242"))
        self.q.assert_not_called()
        self.assertIn("学習中のため止めていません", self.n.call_args[0][1])
        self.n.reset_mock()
        self.sg.on_audit_event(audit_exec(59010, "/usr/bin/curl", ppid="4242"))   # 同じ通知は 1 時間に 1 回
        self.n.assert_not_called()
        self.sg.on_audit_event(audit_exec(59011, "/usr/bin/curl", ppid="4242"))
        self.q.assert_called_once()

    def test_learning_ends(self):
        self.write_registry({"new": guard(user="new", uid=59010, learnUntil=int(time.time()) - 1)}, mtime_bump=50)
        self.sg.load_registry()
        self.sg.on_audit_event(audit_exec(59010, "/usr/bin/curl", ppid="4242"))
        self.q.assert_called_once()

    def test_new_listener(self):
        self.sg.listen_base = set()
        with mock.patch.object(self.sg, "listeners", return_value={("tcp", "0.0.0.0:9999", 59010)}):
            self.sg.check_listeners()
        self.q.assert_not_called()
        self.assertIn("学習中のため止めていません", self.n.call_args[0][1])
        self.sg.listen_base = set()
        with mock.patch.object(self.sg, "listeners", return_value={("tcp", "0.0.0.0:9998", 59011)}):
            self.sg.check_listeners()
        self.q.assert_called_once()


if __name__ == "__main__":
    unittest.main()
