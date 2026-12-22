"""Exercise the physical WLAN transport without sending credentials or changing Wi-Fi."""
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import lab_portal
from lab_probe import wifi_socket


class PortalTests(unittest.TestCase):
    def setUp(self):
        self.address = "192.0.2.5"
        self.radio = MagicMock(index=5)
        self.radio.current.return_value = SimpleNamespace(ssid="UESTC")
        self.radio.address.return_value = self.address
        self.sock = MagicMock()
        self.sock.getsockname.return_value = (self.address, 12345)
        self.sock.makefile.return_value = BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
        factory = patch("lab_portal.wifi_socket")
        self.sockets = factory.start()
        self.sockets.return_value.__enter__.return_value = self.sock
        self.addCleanup(factory.stop)
        fallback = patch("socket.create_connection", side_effect=AssertionError("Unbound fallback attempted"))
        fallback.start()
        self.addCleanup(fallback.stop)

    def test_form_and_reply_use_only_the_bound_socket(self):
        uri = "http://" + lab_portal.HOST + lab_portal.LOGIN
        reply = lab_portal.request(self.radio, self.address, uri, b"opr=test")
        self.sockets.assert_called_once_with(socket.SOCK_STREAM, self.address, 5, 8)
        self.sock.connect.assert_called_once_with((lab_portal.HOST, 80))
        wire = b"".join(call.args[0] for call in self.sock.sendall.call_args_list)
        self.assertIn(b"POST /ac_portal/login.php HTTP/1.1\r\n", wire)
        self.assertTrue(wire.endswith(b"\r\n\r\nopr=test"))
        self.assertEqual(reply, {"Code": 200, "Text": "OK", "interfaceIndex": 5})

    def test_unrelated_ssid_or_dhcp_change_prevents_form_submission(self):
        uri = "http://" + lab_portal.HOST + lab_portal.LOGIN
        self.radio.current.return_value = SimpleNamespace(ssid="i4AI")
        with self.assertRaises(OSError):
            lab_portal.request(self.radio, self.address, uri, b"opr=test")
        self.sockets.assert_not_called()
        self.radio.current.return_value = SimpleNamespace(ssid="UESTC")
        self.radio.address.side_effect = [self.address, "192.0.2.88"]
        with self.assertRaises(OSError):
            lab_portal.request(self.radio, self.address, uri, b"opr=test")
        self.sock.sendall.assert_not_called()

    def test_failed_binding_redirect_and_unexpected_destination_do_not_fall_back(self):
        page = "http://" + lab_portal.HOST + lab_portal.PAGE
        self.sockets.side_effect = OSError("No physical route")
        with self.assertRaises(OSError):
            lab_portal.request(self.radio, self.address, page)
        self.sockets.side_effect = None
        self.sockets.reset_mock()
        with self.assertRaises(ValueError):
            lab_portal.request(self.radio, self.address, "http://example.test" + lab_portal.LOGIN, b"opr=test")
        self.sockets.assert_not_called()
        self.sock.makefile.return_value = BytesIO(
            b"HTTP/1.1 302 Found\r\nLocation: http://example.test/\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual(lab_portal.request(self.radio, self.address, page)["Code"], 302)
        self.sockets.assert_called_once()

    def test_winsock_pins_both_interface_and_local_address(self):
        with patch("lab_probe.socket.socket") as factory:
            sock = wifi_socket(socket.SOCK_STREAM, self.address, 5, 8)
            sock.setsockopt.assert_called_once_with(socket.IPPROTO_IP, 31, struct.pack("!I", 5))
            sock.bind.assert_called_once_with((self.address, 0))
            factory.return_value.setsockopt.side_effect = OSError("Interface unavailable")
            with self.assertRaises(OSError):
                wifi_socket(socket.SOCK_STREAM, self.address, 5, 8)
            sock.close.assert_called_once()


class PowerShellPortalTests(unittest.TestCase):
    def test_scheduled_auth_uses_the_wlan_helper_for_page_and_private_form(self):
        self.exercise_auth(True)

    def test_declined_maintenance_does_not_block_a_working_account(self):
        self.exercise_auth(False)

    def exercise_auth(self, accepted):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            shutil.copyfile(Path(__file__).resolve().parents[1] / "CampusNet-AutoLogin.ps1",
                            folder / "CampusNet-AutoLogin.ps1")
            (folder / "lab-settings.json").write_text(json.dumps({"python": sys.executable, "interface": "test-wlan"}))
            (folder / "lab_portal.py").write_text(dedent('''
                import json, os, sys
                from pathlib import Path
                from urllib.parse import parse_qs
                interface, address, method, uri = sys.argv[1:]
                assert (interface, address) == ("test-wlan", "192.0.2.5")
                if method == "GET":
                    assert uri.startswith("http://2.2.2.3/ac_portal/") and "pc.html" in uri
                    reply = '<input id="password_name"><input id="password_pwd">onPwdLogin()'
                else:
                    assert method == "POST" and uri == "http://2.2.2.3/ac_portal/login.php"
                    fields = parse_qs(sys.stdin.read().strip())
                    assert fields["opr"] == ["pwdLogin"] and fields["userName"] == ["test fixture"]
                    assert fields["pwd"] and fields["auth_tag"]
                    reply = json.dumps({"success": os.environ["CAMPUS_PORTAL_ACCEPT"] == "yes"})
                with Path(__file__).with_suffix(".calls").open("a") as log:
                    print(method, file=log)
                print(json.dumps({"Code": 200, "Text": reply, "interfaceIndex": 5}))
            '''), encoding="ascii")
            command = dedent('''
                $ErrorActionPreference='Stop'
                $root=$env:CAMPUS_PORTAL_TEST_FOLDER
                $path=Join-Path $root 'fixture.xml'
                $pw=ConvertTo-SecureString 'fixture-only' -AsPlainText -Force
                [pscredential]::new('test fixture',$pw) | Export-Clixml -LiteralPath $path
                & (Join-Path $root 'CampusNet-AutoLogin.ps1') -DataDirectory $root -CredentialPath $path -CampusOnly -SkipLogout -CampusAddress '192.0.2.5' -RunId fixture
                exit $LASTEXITCODE
            ''')
            ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            result = subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                     "-Command", command], capture_output=True, timeout=35,
                                    env={**os.environ, "PSModulePath": str(ps.parent / "Modules"),
                                         "CAMPUS_PORTAL_TEST_FOLDER": temp, "CAMPUS_PORTAL_ACCEPT": "yes" if accepted else "no"})
            self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-1100:].decode("utf-8", "replace"))
            receipt = json.loads((folder / "campus-last-run.json").read_text("utf-8-sig"))
            expected = "portal-accepted" if accepted else "renewal-deferred"
            self.assertEqual((receipt["outcome"], receipt["portalWlanIndex"]), (expected, 5))
            state = json.loads((folder / "state.json").read_text("utf-8-sig"))
            self.assertFalse(state["blockedCredentialHash"])
            self.assertEqual((folder / "lab_portal.calls").read_text().splitlines(), ["GET", "POST"])
