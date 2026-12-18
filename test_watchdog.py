"""Изолированные проверки. Не требуют доступа к сети, секретов или ожидания."""
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import prod_control as pc
import watchdog as w


class ControlTests(unittest.TestCase):
    def test_exact_status(self):
        self.assertEqual(pc.as_status("prahov-prod STOPPED\nprahov-pilot RUNNING\n"), "STOPPED")
        self.assertEqual(pc.as_status("prahov-pilot STOPPED\nprahov-prod RUNNING"), "RUNNING")
        for prod in ("", "STOPPED", "prahov-prod FROZEN", "prahov-prod STOPPED!",
                     "prahov-prod STOPPED\nprahov-prod RUNNING", "prahov-prod STOPPED\nunexpected"):
            self.assertEqual(pc.as_status(prod + "\nprahov-pilot RUNNING"), "UNKNOWN")
        self.assertEqual(pc.as_status("prahov-prod STOPPED"), "UNKNOWN")

    @patch("subprocess.run")
    def test_no_other_commands(self, run):
        with self.assertRaises(ValueError):
            pc.connect("test", "192.0.2.2", "restart other")
        with patch.dict(os.environ, {"DRY_RUN": "1"}):
            self.assertIsNone(pc.connect("test", "192.0.2.2", "restart prod"))
        self.assertIsNone(pc.connect("", "192.0.2.2", "status"))
        self.assertIsNone(pc.connect("test", "invalid", "status"))
        run.assert_not_called()

    @patch.dict(os.environ, {"DRY_RUN": "0", "PRAHOV_CTL_KEY": "fixture", "PRAHOV_CTL_HOST": "192.0.2.2"})
    @patch("subprocess.run")
    def test_ssh(self, run):
        def check(args, **kwargs):
            key = Path(args[args.index("-i") + 1])
            self.assertEqual(key.read_bytes(), b"fixture\n")
            if os.name != "nt":
                self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("fixture", str((args, kwargs)))
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIn("HostKeyAlias=wd-control", args)
            self.assertIn("IdentityAgent=none", args)
            self.assertEqual(args[-2], "prahov-ctl@192.0.2.2")
            return Mock(returncode=0, stdout=b"prahov-prod RUNNING\nprahov-pilot STOPPED\n")
        run.side_effect = check
        c = pc.ProdControl()
        self.assertEqual(c.status(), "RUNNING")
        self.assertTrue(c.restart())
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], ["status", "restart prod"])
        run.side_effect = None
        run.return_value = Mock(returncode=0, stdout=b"Command is not allowed\n")
        self.assertFalse(c.restart())
        run.return_value = Mock(returncode=64, stdout=b"")
        self.assertFalse(c.restart())
        run.side_effect = subprocess.TimeoutExpired("ssh", 45)
        self.assertEqual(c.status(), "UNKNOWN")
        for call in run.call_args_list:
            args = call.args[0]
            self.assertFalse(Path(args[args.index("-i") + 1]).parent.exists())

    @patch("urllib.request.urlopen")
    def test_direct_team_login(self, open_url):
        open_url.return_value.__enter__.return_value.status = 200
        self.assertEqual(w.probe(), "up")
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, "https://team.hardcore-seo.ru/tasks/login")
        self.assertEqual(request.get_method(), "GET")

    @patch("socket.create_connection", side_effect=AssertionError)
    @patch("urllib.request.urlopen", side_effect=HTTPError(w.URL, 502, "gateway", {}, None))
    def test_502(self, *_):
        self.assertEqual(w.probe(), "app")

    @patch("urllib.request.urlopen", side_effect=TimeoutError)
    @patch("socket.create_connection", side_effect=TimeoutError)
    @patch("socket.getaddrinfo")
    def test_timeout_only_targets_aeza_while_proxy_in_use(self, dns, tcp, _):
        proxy = (0, 0, 0, "", (w.HOST, 443))
        direct = (0, 0, 0, "", ("192.0.2.2", 443))
        dns.side_effect = [[direct], [direct, proxy], OSError(), [proxy]]
        for _ in range(3):
            self.assertEqual(w.probe(), "app")
        tcp.assert_not_called()
        self.assertEqual(w.probe(), "down")
        tcp.assert_called_once_with((w.HOST, 22), timeout=10)


class WatchdogTests(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.prod = Mock()
        for name, obj in dict(load=Mock(side_effect=lambda: self.state.copy()),
                              save=Mock(side_effect=lambda d: setattr(self, "state", d.copy())),
                              DRY=False, ProdControl=Mock(return_value=self.prod), probe=Mock(),
                              service=Mock(return_value={}), ctl=Mock(), tg=Mock(), log=Mock()).items():
            self.enterContext(patch.object(w, name, obj))
        self.enterContext(patch("time.sleep"))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError))
        self.enterContext(patch("subprocess.run", side_effect=AssertionError))

    def simulate(self, sites, states):
        w.probe.side_effect = sites
        self.prod.status.side_effect = states
        return w.main()

    def test_healthy(self):
        self.simulate(["up"], [])
        self.prod.restart.assert_not_called()
        w.ctl.assert_not_called()
        w.tg.assert_not_called()

    def test_manual_check(self):
        with patch.object(w, "DRY", True):
            self.assertEqual(self.simulate(["up"], ["RUNNING"]), 0)
            self.assertEqual(self.simulate(["app"], ["STOPPED"]), 1)
            self.assertEqual(self.simulate(["down"], ["UNKNOWN"]), 1)
        self.prod.restart.assert_not_called()
        w.ctl.assert_not_called()
        w.save.assert_not_called()
        w.tg.assert_not_called()

    def test_no_unsafe_restart(self):
        for sites, states in [
            (["app"], ["RUNNING"]), (["app"], ["UNKNOWN"]),
            (["app", "app"], ["STOPPED", "RUNNING"]),
            (["app", "app"], ["STOPPED", "UNKNOWN"]),
            (["app", "up"], ["STOPPED"]), (["app", "down"], ["STOPPED"]),
            (["down", "app"], ["RUNNING"]),
        ]:
            self.state = {}
            self.simulate(sites, states)
            self.prod.restart.assert_not_called()
            w.ctl.assert_not_called()

    def test_success_then_cooldown(self):
        self.simulate(["app", "app", "up"], ["STOPPED", "STOPPED", "RUNNING"])
        self.assertNotIn("prod_attempted", self.state)
        self.assertIn("prod_acted", self.state)
        self.simulate(["app"], ["STOPPED"])
        self.prod.restart.assert_called_once_with()
        w.ctl.assert_not_called()
        w.time.sleep.assert_any_call(120)

    def test_lost_reply_and_still_down(self):
        self.prod.restart.return_value = False
        self.simulate(["app"] * 3, ["STOPPED", "STOPPED", "UNKNOWN"])
        self.assertTrue(self.state["prod_attempted"])
        self.state["prod_acted"] = 1
        self.simulate(["app"], ["STOPPED"])
        self.prod.restart.assert_called_once_with()
        w.ctl.assert_not_called()

    def test_proxy_restored(self):
        self.simulate(["down", "down", "app"], ["RUNNING"])
        w.ctl.assert_called_once_with("resume")
        self.prod.restart.assert_not_called()

    def test_proxy_down(self):
        self.simulate(["down"] * 4, [])
        self.assertEqual([call.args[0] for call in w.ctl.call_args_list], ["resume", "reboot"])
        self.prod.restart.assert_not_called()


    def test_hourly_limit(self):
        with patch("time.time", return_value=100000) as clock:
            for t in (100000, 101000):
                clock.return_value = t
                self.simulate(["app", "app", "up"], ["STOPPED", "STOPPED", "RUNNING"])
            clock.return_value = 102000
            self.simulate(["app"], ["STOPPED"])
            self.assertEqual(self.prod.restart.call_count, 2)
            clock.return_value = 103601
            self.simulate(["app", "app", "up"], ["STOPPED", "STOPPED", "RUNNING"])
            self.assertEqual(self.prod.restart.call_count, 3)

    def test_missing_history(self):
        self.state = {"history_missing": True}
        self.simulate(["down", "down"], [])
        w.ctl.assert_not_called()
        self.simulate(["app"], ["STOPPED"])
        self.prod.restart.assert_not_called()
        self.simulate(["up"], [])
        self.assertNotIn("history_missing", self.state)

    def test_proxy_timeout(self):
        w.ctl.side_effect = TimeoutError
        self.simulate(["down", "down"], [])
        self.prod.restart.assert_not_called()
        w.tg.assert_called_once()
        self.assertIn("acted", self.state)
