"""Offline regression tests for decisions that could interrupt an active connection."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lab_wifi import Supervisor, configure, exclusive, read_json
from lab_wlan import Network


def net(name, strength=75):
    return Network(name, name, strength, 1, 7, 4)


class FakeRadio:
    def __init__(self, names, active):
        self.networks = {n.ssid: n for n in names}
        self.active = active
        self.connections = []
        self.scans = []
        self.refuse = set()

    def current(self):
        return self.networks.get(self.active)

    def visible(self, refresh=True):
        self.scans.append(refresh)
        return dict(self.networks)

    def address(self):
        return "192.0.2.1" if self.current() else None

    def connect(self, ssid, profile):
        self.connections.append(ssid)
        if ssid in self.refuse:
            raise TimeoutError()
        self.active = ssid
        return self.current()


class LabTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.options = SimpleNamespace(force=False, interval=12, skip_logout=False, credential=str(self.folder / "credential.xml"))
        self.health = {}
        self.calls = []
        clock = patch("lab_wifi.time.time", return_value=int(time.time()))
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        sleeper = patch("lab_wifi.time.sleep", return_value=None)
        sleeper.start()
        self.addCleanup(sleeper.stop)
        mock_probe = patch("lab_wifi.sample", side_effect=self.probe)
        mock_probe.start()
        self.addCleanup(mock_probe.stop)

    def probe(self, radio, ssid):
        self.assertEqual(radio.current().ssid, ssid)
        self.calls.append(ssid)
        values = self.health.get(ssid, (3, 150))
        count, latency = next(values) if hasattr(values, "__next__") else values
        return {"at": int(time.time()), "ok": count, "total": 3, "ms": latency if count else None, "signal": 80}

    def manager(self, radio):
        return Supervisor(self.folder, self.options, radio, {"campusSource": "saved"})

    def test_release_setup_imports_only_the_shared_key_and_preserves_saved_keys(self):
        key_source = self.folder / "i4ai-wifi.txt"
        key_source.write_bytes(b"\xef\xbb\xbfexample-only\r\n")
        (self.folder / "credential.xml").touch()
        with patch("lab_wifi.Radio") as radio, patch("lab_wifi.getpass.getpass") as prompt, \
             patch("lab_wifi.dpapi", return_value=b"protected") as seal:
            radio.return_value.guid = "fixture-interface"
            configure(self.folder, key_source)
            key_source.write_bytes(b"different-key")
            configure(self.folder, key_source)
            prompt.assert_not_called()
            seal.assert_called_once_with(b"example-only")
        settings = read_json(self.folder / "lab-settings.json", {})
        self.assertEqual(settings["campusSource"], "saved")
        self.assertNotIn("example-only", json.dumps(settings))
        self.assertEqual((self.folder / "lab-wifi-key.dpapi").read_bytes(), b"protected")
        self.assertFalse((self.folder / "campus-spare.dpapi").exists())

    def test_release_setup_rejects_malformed_wifi_keys(self):
        key_source = self.folder / "i4ai-wifi.txt"
        with patch("lab_wifi.Radio"), patch("lab_wifi.getpass.getpass") as prompt:
            for invalid in (b"", b"short", b"first-line\nsecond-line", b"x" * 64):
                key_source.write_bytes(invalid)
                with self.assertRaises(ValueError):
                    configure(self.folder, key_source)
            prompt.assert_not_called()
        self.assertFalse((self.folder / "lab-settings.json").exists())
        self.assertFalse((self.folder / "lab-wifi-key.dpapi").exists())

    def hourly_history(self, manager, current="i4AI-A", candidate="i4AI-B"):
        now = int(time.time())
        manager.state.update(lastSSID=current, lastCheck=now - 60, outageSince=0,
                             stableSince=now - 5000, lastTrial=now - 3700)
        for ssid, latency in ((current, 1600), (candidate, 20)):
            rounds = [{"at": now - lag, "ok": 3, "total": 3, "signal": 80, "ms": latency}
                      for lag in (180, 120, 60)]
            manager.remember(ssid, rounds, "online")

    def test_healthy_connection_is_not_interrupted_by_stronger_radio_signal(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B", 99)], "i4AI-A")
        outcome, _, selected = self.manager(radio).cycle(False)
        self.assertEqual((outcome, selected, radio.connections), ("online", "i4AI-A", []))
        self.assertEqual(radio.scans, [])

    def test_manual_survey_restores_working_link_after_strong_candidate_fails(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B", 99)], "i4AI-A")
        self.health["i4AI-B"] = (0, 0)
        manager = self.manager(radio)
        outcome, _, selected = manager.cycle(True)
        self.assertEqual((outcome, selected, radio.active), ("online", "i4AI-A", "i4AI-A"))
        comparison = read_json(self.folder / "lab-comparison.json", {})
        self.assertEqual(comparison["networks"]["i4AI-B"]["ok"], 0)
        self.assertEqual(comparison["verified"]["total"], 6)
        self.assertNotIn("pending", manager.state)

    def test_significant_improvement_is_selected_and_freshly_verified(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B")], "i4AI-A")
        self.health.update({"i4AI-A": (2, 1200), "i4AI-B": (3, 60)})
        outcome, _, selected = self.manager(radio).cycle(True)
        self.assertEqual((outcome, selected, radio.active), ("online", "i4AI-B", "i4AI-B"))
        self.assertGreaterEqual(self.calls.count("i4AI-B"), 5)

    def test_association_failure_does_not_report_internet_requests(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B")], "i4AI-A")
        radio.refuse.add("i4AI-B")
        self.manager(radio).cycle(True)
        result = read_json(self.folder / "lab-comparison.json", {})["networks"]["i4AI-B"]
        self.assertEqual((result["result"], result["total"]), ("association-failed", 0))
        self.assertNotIn("i4AI-B", self.calls)

    def test_hard_outage_fails_over_and_only_one_process_can_switch(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B")], "i4AI-A")
        self.health["i4AI-A"] = (0, 0)
        self.assertEqual(self.manager(radio).cycle(False)[1], "awaiting-outage-confirmation")
        self.clock.return_value += 15
        self.assertEqual(self.manager(radio).cycle(False)[1], "awaiting-outage-confirmation")
        self.assertEqual((radio.connections, radio.scans), ([], []))
        self.clock.return_value += 45
        outcome, reason, selected = self.manager(radio).cycle(False)
        self.assertEqual((outcome, reason, selected), ("online", "failover", "i4AI-B"))
        self.assertEqual(radio.connections, ["i4AI-B"])
        with exclusive(self.folder / "lock") as owner, exclusive(self.folder / "lock") as duplicate:
            self.assertTrue(owner)
            self.assertFalse(duplicate)

    def test_crash_recovery_and_user_selected_unrelated_network(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B"), net("Elsewhere")], "i4AI-B")
        manager = self.manager(radio)
        manager.state["pending"] = {"ssid": "i4AI-A", "profile": "i4AI-A"}
        manager.persist()
        self.manager(radio).restore_pending()
        self.assertEqual(radio.active, "i4AI-A")
        manager.state["pending"] = {"ssid": "i4AI-A", "profile": "i4AI-A"}
        manager.persist()
        radio.active = "Elsewhere"
        before = list(radio.connections)
        self.assertEqual(self.manager(radio).cycle(True)[0], "outside-lab")
        self.assertEqual((radio.active, radio.connections), ("Elsewhere", before))

    def test_solo_survey_still_publishes_a_current_report(self):
        radio = FakeRadio([net("i4AI-A")], "i4AI-A")
        self.manager(radio).cycle(True)
        comparison = json.loads((self.folder / "lab-comparison.json").read_text())
        self.assertEqual((comparison["selected"], comparison["verified"]["total"]), ("i4AI-A", 9))

    def test_small_advantage_keeps_incumbent(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B")], "i4AI-A")
        self.health.update({"i4AI-A": (3, 105), "i4AI-B": (3, 95)})
        self.assertEqual(self.manager(radio).cycle(True)[2], "i4AI-A")

    def test_hourly_upgrade_requires_history_and_real_improvement(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B")], "i4AI-A")
        manager = self.manager(radio)
        self.hourly_history(manager)
        self.health.update({"i4AI-A": (3, 1600), "i4AI-B": (3, 20)})
        self.assertEqual(manager.cycle(False), ("online", "hourly-trial", "i4AI-B"))
        self.assertEqual((radio.connections, radio.scans), (["i4AI-B"], [False]))

    def test_old_policy_and_partial_connectivity_do_not_interrupt(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B", 99)], "i4AI-A")
        manager = self.manager(radio)
        self.hourly_history(manager)
        del manager.state["outageSince"]
        manager.state["badStreak"] = 12
        self.health["i4AI-A"] = (1, 2500)
        for _ in range(3):
            self.assertEqual(manager.cycle(False), ("partial-connectivity", "monitor", "i4AI-A"))
            self.clock.return_value += 60
            manager = self.manager(radio)
        self.assertEqual((radio.connections, radio.scans), ([], []))

    def test_no_blind_hourly_trials_or_stale_predictions(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B", 99), net("i4AI-C", 100)], "i4AI-A")
        manager = self.manager(radio)
        self.hourly_history(manager)
        for s in manager.records["i4AI-B"]["samples"]:
            s["at"] -= 7 * 3600
        self.health["i4AI-A"] = (2, 1550)
        self.assertEqual(manager.cycle(False)[1], "monitor")
        self.assertEqual((radio.connections, radio.scans), ([], [False]))

    def test_failed_hourly_upgrade_is_restored_and_another_trial_must_wait(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B"), net("i4AI-C", 99)], "i4AI-A")
        manager = self.manager(radio)
        self.hourly_history(manager)
        self.health.update({"i4AI-A": (3, 1600), "i4AI-B": (2, 2800)})
        self.assertEqual(manager.cycle(False), ("online", "hourly-trial", "i4AI-A"))
        self.assertEqual(radio.connections, ["i4AI-B", "i4AI-A"])
        self.clock.return_value += 60
        self.health["i4AI-A"] = (1, 2500)
        self.assertEqual(self.manager(radio).cycle(False)[1], "monitor")
        self.assertEqual(radio.connections, ["i4AI-B", "i4AI-A"])

    def test_last_confirming_probe_recovers_before_association(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B")], "i4AI-A")
        self.health["i4AI-A"] = iter([(0, 0)] * 4 + [(3, 100)])
        self.manager(radio).cycle(False)
        self.clock.return_value += 60
        self.assertEqual(self.manager(radio).cycle(False), ("online", "recovered-on-current-wifi", "i4AI-A"))
        self.assertEqual(radio.connections, [])

    def test_outage_confirmation_expires_during_sleep(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B")], "i4AI-A")
        self.health["i4AI-A"] = (0, 0)
        self.manager(radio).cycle(False)
        self.clock.return_value += 3600
        self.assertEqual(self.manager(radio).cycle(False)[1], "awaiting-outage-confirmation")
        self.assertEqual(radio.connections, [])

    def test_windows_can_reassociate_during_grace_period(self):
        radio = FakeRadio([net("i4AI-A"), net("i4AI-B")], None)
        def reconnect(seconds):
            if seconds == 8:
                radio.active = "i4AI-A"
        with patch("lab_wifi.time.sleep", side_effect=reconnect):
            self.assertEqual(self.manager(radio).cycle(False), ("online", "monitor", "i4AI-A"))
        self.assertEqual((radio.connections, radio.scans), ([], []))

    def test_unassociated_adapter_connects_to_first_verified_network(self):
        radio = FakeRadio([net("i4AI-A", 95), net("i4AI-B", 60)], None)
        self.assertEqual(self.manager(radio).cycle(False), ("online", "failover", "i4AI-A"))
        self.assertEqual((radio.connections, radio.scans), (["i4AI-A"], [True]))

    def test_automatic_campus_auth_always_preserves_existing_session(self):
        radio = FakeRadio([net("UESTC")], "UESTC")
        (self.folder / "credential.xml").touch()
        with patch("lab_wifi.subprocess.run") as child:
            self.manager(radio).cycle(False)
            args = child.call_args.args[0]
            self.assertIn("-SkipLogout", args)
            self.assertIn("-CampusOnly", args)
            self.assertEqual(args[args.index("-CampusAddress") + 1], radio.address())

    def test_one_responsive_site_does_not_trigger_campus_login(self):
        radio = FakeRadio([net("UESTC")], "UESTC")
        (self.folder / "credential.xml").touch()
        (self.folder / "state.json").write_text(json.dumps({"lastAuthUnix": int(time.time())}))
        self.health["UESTC"] = (1, 1500)
        with patch("lab_wifi.subprocess.run") as child:
            self.assertEqual(self.manager(radio).cycle(False)[0], "partial-connectivity")
            child.assert_not_called()

    def test_deferred_renewal_can_retry_immediately_on_a_real_outage(self):
        radio = FakeRadio([net("UESTC")], "UESTC")
        (self.folder / "credential.xml").touch()
        manager = self.manager(radio)
        manager.state["nextOnlineRenewal"] = int(time.time()) + 800
        with patch("lab_wifi.subprocess.run") as child:
            manager.campus("UESTC", False)
            child.assert_not_called()
            manager.campus("UESTC", True)
            self.assertIn("-ConnectivityFailed", child.call_args.args[0])

    def test_saved_profile_failure_uses_a_separate_app_profile(self):
        radio = FakeRadio([net("i4AI-A")], "i4AI-A")
        manager = self.manager(radio)
        manager.records["i4AI-A"] = {"result": "association-failed"}
        (self.folder / "lab-wifi-key.dpapi").write_bytes(b"test-only")
        owner_name = "CampusNetAutoLogin - i4AI-A"
        with patch("lab_wifi.dpapi", return_value=b"test-passphrase"), \
             patch.object(radio, "install_profile", create=True, return_value=owner_name) as install, \
             patch.object(radio, "profile_names", create=True, return_value={owner_name}):
            self.assertEqual(manager.profile(radio.current()), owner_name)
            self.assertEqual(manager.profile(radio.current()), owner_name)
            install.assert_called_once()
        self.assertEqual(radio.current().profile, "i4AI-A")

    def test_manual_reconnect_on_i4ai_does_not_submit_campus_credentials(self):
        radio = FakeRadio([net("i4AI-A")], "i4AI-A")
        self.options.force = True
        with patch("lab_wifi.subprocess.run") as campus:
            self.assertEqual(self.manager(radio).cycle(False)[0], "online")
            campus.assert_not_called()


if __name__ == "__main__":
    unittest.main()
