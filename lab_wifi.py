"""Select and verify a lab Wi-Fi connection. One invocation is one scheduled check."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import getpass
import hashlib
import json
import msvcrt
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from lab_probe import SITES, sample, summarize
from lab_wlan import Network, Radio, dpapi, managed

ROOT = Path(os.environ["LOCALAPPDATA"]) / "CampusNetAutoLogin"
POWERSHELL = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
HEALTHY_TRIAL_INTERVAL = 3600
OUTAGE_CONFIRM_SECONDS = 50
MAX_CHECK_GAP = 150
UPGRADE_HISTORY = 6 * 3600
UPGRADE_MARGIN = 15
RETRY_BAD_NETWORK = 900
SWITCH_MARGIN = 7
DAY = 86400


def utc(timestamp=None):
    return datetime.fromtimestamp(time.time() if timestamp is None else timestamp, timezone.utc).isoformat()


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return default


def atomic(path, data):
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(4):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.12)
    finally:
        temp.unlink(missing_ok=True)


def save(path, value):
    atomic(path, json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


@contextmanager
def exclusive(path):
    with path.open("a+b") as lock:
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def configure(folder, wifi_key_file=None):
    folder.mkdir(parents=True, exist_ok=True)
    settings = read_json(folder / "lab-settings.json", {})
    radio = Radio(settings.get("interface"))
    try:
        interface = str(radio.guid)
    finally:
        radio.close()
    key_file = folder / "lab-wifi-key.dpapi"
    if wifi_key_file is None:
        key = getpass.getpass("i4AI shared Wi-Fi passphrase (hidden, Enter to keep saved): ")
    elif key_file.exists():
        key = ""  # Keep an existing user's key when repairing an incomplete setup.
    else:
        key = wifi_key_file.read_text(encoding="utf-8-sig").rstrip("\r\n")
    if key:
        if not 8 <= len(key.encode("utf-8")) <= 63 or any(c in key for c in "\r\n\0"):
            raise ValueError("A personal Wi-Fi passphrase must be one line of 8 to 63 bytes")
        atomic(key_file, dpapi(key.encode("utf-8")))
    elif not key_file.exists():
        raise ValueError("A shared Wi-Fi passphrase is needed for new i4AI profiles")
    account = ""
    if wifi_key_file is None:
        account = getpass.getpass("Additional campus username (hidden, optional): ").strip()
    if account:
        password = getpass.getpass("Additional campus password (hidden): ")
        if not password:
            raise ValueError("Campus password is empty")
        packed = json.dumps({"username": account, "password": password}).encode("utf-8")
        atomic(folder / "campus-spare.dpapi", dpapi(packed))
    settings.update({"interface": interface, "python": sys.executable})
    settings.setdefault("campusSource", "saved" if (folder / "credential.xml").exists() else "spare")
    save(folder / "lab-settings.json", settings)
    print("Lab Wi-Fi settings saved for this Windows user.")


def use_account(folder, source):
    target = folder / ("campus-spare.dpapi" if source == "spare" else "credential.xml")
    if not target.is_file():
        raise ValueError("The selected campus account has not been configured")
    settings = read_json(folder / "lab-settings.json", None)
    if not settings:
        raise ValueError("Configure lab Wi-Fi first")
    settings["campusSource"] = source
    save(folder / "lab-settings.json", settings)
    atomic(folder / "lab-reauth.request", uuid.uuid4().hex.encode("ascii"))
    print("Campus account selected for the next UESTC check.")


def usable(rounds):
    return bool(rounds) and sum(item["ok"] >= 2 for item in rounds) > len(rounds) // 2


def empty_sample():
    return {"at": int(time.time()), "ok": 0, "total": len(SITES), "ms": None, "signal": 0}


class Supervisor:
    def __init__(self, folder, options, radio, settings):
        self.folder = folder
        self.options = options
        self.radio = radio
        self.settings = settings
        self.path = folder / "lab-state.json"
        self.state = read_json(self.path, {})
        self.records = self.state.setdefault("networks", {})
        self.auth_result = None
        self.auth_checked = False
        self.report = {}
        self.visible = {}
        self.initial = None
        self.force = options.force

    def persist(self):
        save(self.path, self.state)

    def event(self, name, detail):
        log = self.folder / "lab-wifi.log"
        if log.exists() and log.stat().st_size > 2_000_000:
            os.replace(log, log.with_suffix(".log.previous"))
        with log.open("a", encoding="utf-8") as output:
            output.write(f"{utc()} {name} {json.dumps(detail, ensure_ascii=True)}\n")

    def remember(self, ssid, rounds, result):
        record = self.records.setdefault(ssid, {})
        cutoff = time.time() - DAY
        history = [s for s in record.get("samples", []) if s["at"] >= cutoff]
        history.extend({k: v for k, v in item.items() if k != "sites"} for item in rounds)
        record.update({"samples": history[-1500:], "lastMeasured": int(time.time()), "result": result})
        if rounds and usable(rounds):
            record["retryAfter"] = 0
        return record

    def score(self, ssid, rounds):
        history = self.records.get(ssid, {}).get("samples", [])
        recent = [s for s in history if s["at"] > time.time() - 1800][-15:]
        fresh = summarize(rounds)["score"]
        return round(0.8 * fresh + 0.2 * summarize(recent)["score"], 1) if recent else fresh

    def campus(self, ssid, needs_login):
        if ssid != "UESTC" or self.auth_checked:
            return
        current = self.radio.current()
        address = self.radio.address()
        if not current or current.ssid != "UESTC" or not address:
            return
        state = read_json(self.folder / "state.json", {})
        request = self.folder / "lab-reauth.request"
        ticket = request.read_bytes() if request.exists() else None
        force = self.force or ticket is not None
        now = time.time()
        last_auth = state.get("lastAuthUnix", 0)
        due = not last_auth or now < last_auth - 300 or now - last_auth >= self.options.interval * 3600
        if not (force or due or needs_login):
            return
        if not force and not needs_login and now < self.state.get("nextOnlineRenewal", 0) <= now + 900:
            return
        credential = (self.folder / "campus-spare.dpapi") if self.settings["campusSource"] == "spare" else Path(self.options.credential)
        if not credential.exists():
            self.auth_result = "credential-missing"
            return
        if not force:
            blocked = state.get("blockedCredentialHash", "")
            if blocked and hashlib.sha256(credential.read_bytes()).hexdigest().upper() == blocked:
                self.auth_result = "credential-blocked"
                return
            if now < state.get("nextRetryUnix", 0) <= now + 900:
                self.auth_result = "backoff"
                return
        self.auth_checked = True
        child_id = "wifi-" + uuid.uuid4().hex
        command = [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(self.folder / "CampusNet-AutoLogin.ps1"), "-CampusOnly",
                   "-CredentialPath", str(credential), "-DataDirectory", str(self.folder),
                   "-RunId", child_id, "-ReauthIntervalHours", str(self.options.interval),
                   "-CampusAddress", address, "-SkipLogout"]
        if needs_login:
            command.append("-ConnectivityFailed")
        if force:
            command.append("-ForceReauth")
        try:
            subprocess.run(command, timeout=75, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            self.auth_result = "auth-timeout"
            return
        finally:
            if ticket is not None and request.exists() and request.read_bytes() == ticket:
                request.unlink(missing_ok=True)
        receipt = read_json(self.folder / "campus-last-run.json", {})
        self.auth_result = receipt.get("outcome") if receipt.get("runId") == child_id and receipt.get("completed") else "auth-incomplete"
        if self.auth_result == "renewal-deferred":
            self.state["nextOnlineRenewal"] = int(time.time()) + 900
        elif self.auth_result == "portal-accepted":
            self.state.pop("nextOnlineRenewal", None)
        self.event("campus-auth", self.auth_result)

    def measure(self, network, count):
        rounds = [sample(self.radio, network.ssid)]
        if network.ssid == "UESTC":
            if rounds[0]["ok"] == 0:
                rounds.append(sample(self.radio, network.ssid))
            previous = self.auth_checked
            self.campus(network.ssid, not any(s["ok"] for s in rounds))
            if self.auth_checked and not previous:
                time.sleep(2)
                rounds = [sample(self.radio, network.ssid)]
        while len(rounds) < count:
            time.sleep(0.6)
            rounds.append(sample(self.radio, network.ssid))
        result = "online" if usable(rounds) else ("partial" if any(s["ok"] for s in rounds) else "probe-failed")
        record = self.remember(network.ssid, rounds, result)
        if usable(rounds):
            record["workingProfile"] = network.profile
        summary = summarize(rounds)
        self.report[network.ssid] = {**summary, "score": self.score(network.ssid, rounds),
                                     "usable": usable(rounds), "signal": rounds[-1]["signal"],
                                     "at": int(time.time()), "result": "measured", "sites": rounds[-1].get("sites", {})}
        self.persist()
        return rounds

    def profile(self, network):
        owned_name = "CampusNetAutoLogin - " + network.ssid
        previous = self.records.get(network.ssid, {})
        refresh_saved = (network.ssid.casefold().startswith("i4ai") and network.auth in (7, 9)
                         and network.cipher in (4, 9) and previous.get("result") == "association-failed")
        owned = self.state.setdefault("createdProfiles", [])
        prefer_owned = network.profile == owned_name or previous.get("workingProfile") == owned_name or refresh_saved
        if owned_name in owned and prefer_owned and owned_name in self.radio.profile_names():
            return owned_name
        if network.profile and not refresh_saved:
            return network.profile
        key = dpapi((self.folder / "lab-wifi-key.dpapi").read_bytes(), decrypt=True).decode("utf-8")
        profile = self.radio.install_profile(network, key)
        if profile not in owned:
            owned.append(profile)
        self.visible[network.ssid] = Network(network.ssid, profile, network.signal, network.aps, network.auth, network.cipher)
        self.persist()
        return profile

    def attach(self, network):
        current = self.radio.current()
        if current and not managed(current.ssid):
            raise InterruptedError("User selected a different Wi-Fi network")
        if current and current.ssid == network.ssid and self.radio.address():
            return current
        return self.radio.connect(network.ssid, self.profile(network))

    def failed_trial(self, network, error):
        round_ = empty_sample()
        record = self.remember(network.ssid, [round_], "association-failed")
        record["retryAfter"] = int(time.time()) + RETRY_BAD_NETWORK
        self.report[network.ssid] = {**summarize([]), "usable": False, "signal": network.signal,
                                     "at": int(time.time()), "result": "association-failed", "sites": {}}
        self.event("trial-failed", {"ssid": network.ssid, "type": type(error).__name__})
        self.persist()

    def trial(self, network, count=3):
        try:
            active = self.attach(network)
        except InterruptedError:
            raise
        except (OSError, ValueError) as error:
            self.failed_trial(network, error)
            return False
        rounds = self.measure(active, count)
        if not usable(rounds):
            self.records[network.ssid]["retryAfter"] = int(time.time()) + RETRY_BAD_NETWORK
        self.persist()
        return usable(rounds)

    def upgrade_score(self, ssid, now):
        record = self.records.get(ssid, {})
        recent = [s for s in record.get("samples", []) if now - UPGRADE_HISTORY <= s["at"] <= now][-12:]
        if len(recent) < 3 or recent[-1]["ok"] < 2:
            return None
        quality = summarize(recent)
        if quality["ok"] * 9 < quality["total"] * 8:
            return None
        return quality["score"]

    def candidates(self, current, reason):
        now = time.time()
        networks = [n for n in self.visible.values() if n.ssid != current]
        def priority(net):
            record = self.records.get(net.ssid, {})
            recent = [s for s in record.get("samples", []) if s["at"] >= now - 7200][-12:]
            return summarize(recent)["score"] if recent else net.signal * 0.75
        ready = [n for n in networks if self.records.get(n.ssid, {}).get("retryAfter", 0) <= now]
        if reason == "comparison":
            return sorted(networks, key=lambda n: -n.signal)
        if reason == "failover":
            if not ready:
                # Revisit one candidate before the normal cooldown if the workstation is offline.
                expired = [n for n in networks if now - self.records.get(n.ssid, {}).get("lastMeasured", 0) >= 120]
                return sorted(expired, key=lambda n: self.records.get(n.ssid, {}).get("lastMeasured", 0))[:1]
            return sorted(ready, key=priority, reverse=True)[:3]
        # A single Wi-Fi adapter cannot test a different SSID without dropping this one.
        recent = [s for s in self.records[current]["samples"] if now - 300 <= s["at"] <= now]
        if len(recent) < 3 or recent[-1]["at"] - recent[0]["at"] < 90:
            return []
        minimum = max(summarize(recent)["score"], summarize(recent[-1:])["score"]) + UPGRADE_MARGIN
        scores = {n.ssid: self.upgrade_score(n.ssid, now) for n in ready}
        better = [n for n in ready if scores[n.ssid] is not None and scores[n.ssid] >= minimum]
        return sorted(better, key=lambda n: scores[n.ssid], reverse=True)[:1]

    def restore_pending(self):
        pending = self.state.get("pending")
        if not pending:
            return
        current = self.radio.current()
        if current and not managed(current.ssid):
            self.state.pop("pending", None)
            self.persist()
            return
        try:
            self.attach(Network(pending["ssid"], pending["profile"], 0))
            self.state.pop("pending", None)
            self.event("recovered-interrupted-switch", pending["ssid"])
            self.persist()
        except OSError:
            self.event("previous-network-unavailable", pending["ssid"])

    def finish(self, network, reason, working):
        previous = self.initial.ssid if self.initial else None
        name = network.ssid if network else None
        if reason in ("failover", "hourly-trial", "comparison"):
            self.state["lastTrial"] = int(time.time())
        if working:
            self.state.pop("pending", None)
            if previous != name or self.state.get("lastSSID") != name:
                self.state["stableSince"] = int(time.time())
                self.state["outageSince"] = 0
            if previous != name:
                self.state["lastSwitch"] = {"at": int(time.time()), "from": previous, "to": name, "reason": reason}
                self.event("selected", self.state["lastSwitch"])
        self.state["lastSSID"] = name
        self.state["lastCheck"] = int(time.time())
        self.persist()
        if working:
            outcome = "authenticated" if self.auth_result == "portal-accepted" and name == "UESTC" else "online"
        else:
            outcome = "partial-connectivity" if self.report.get(name, {}).get("ok", 0) else "no-verified-internet"
        return outcome, reason, name

    def cycle(self, compare):
        self.restore_pending()
        self.initial = self.radio.current()
        if not self.initial and not compare:
            time.sleep(8)  # Give Windows time to finish reassociating on its own.
            self.initial = self.radio.current()
        current = self.initial
        if current and not managed(current.ssid):
            if self.state.get("lastSSID") is not None:
                self.state.update(lastSSID=None, outageSince=0)
                self.persist()
            return "outside-lab", "manual-network", None
        now = int(time.time())
        name = current.ssid if current else None
        continuous = self.state.get("lastSSID") == name and 0 <= now - self.state.get("lastCheck", 0) <= MAX_CHECK_GAP
        if "outageSince" not in self.state:  # Old installations start a fresh dwell period.
            self.state.update(lastTrial=now, outageSince=0)
            self.state.pop("badStreak", None)
        if not continuous:
            self.state["stableSince"] = now
            self.state["outageSince"] = 0
        self.state.setdefault("lastTrial", now)
        self.state.setdefault("stableSince", now)
        baseline = self.measure(current, 3 if compare else 1) if current else []
        reachable = any(s["ok"] for s in baseline)
        if reachable or not current:
            self.state["outageSince"] = 0
        if compare:
            reason = "comparison"
        elif not current:
            reason = "failover"
        elif not reachable:
            since = self.state["outageSince"] or now
            self.state["outageSince"] = since
            if now - since < OUTAGE_CONFIRM_SECONDS:
                return self.finish(current, "awaiting-outage-confirmation", False)
            reason = "failover"
        elif now - max(self.state["lastTrial"], self.state["stableSince"]) >= HEALTHY_TRIAL_INTERVAL:
            reason = "hourly-trial"
        else:
            return self.finish(current, "monitor", usable(baseline))

        self.visible = self.radio.visible(refresh=reason != "hourly-trial")
        if not current and not self.visible:
            self.finish(None, "waiting-for-lab-wifi", False)
            return "no-lab-network", "waiting-for-lab-wifi", None
        candidates = self.candidates(name, reason)
        if not candidates:
            if compare and current:
                working = usable(baseline)
                save(self.folder / "lab-comparison.json",
                     {"at": now, "from": current.ssid, "selected": current.ssid if working else None,
                      "networks": self.report, "verified": self.report[current.ssid] if working else None})
            return self.finish(current, "comparison" if compare else "monitor", usable(baseline))
        if current and not compare:
            baseline = self.measure(current, 3)
            if reason == "failover" and any(s["ok"] for s in baseline):
                self.state["outageSince"] = 0
                return self.finish(current, "recovered-on-current-wifi", baseline[-1]["ok"] >= 2)
            if reason == "hourly-trial":
                candidates = self.candidates(name, reason)
                if not candidates:
                    return self.finish(current, "monitor", usable(baseline))
        observed = self.radio.current()
        if (observed.ssid if observed else None) != name:
            # A manual choice or Windows roaming during the probes takes precedence.
            self.state.update(lastSSID=None, outageSince=0, stableSince=int(time.time()))
            self.persist()
            if observed and not managed(observed.ssid):
                return "outside-lab", "manual-network", None
            self.initial = observed
            fresh = self.measure(observed, 1) if observed else []
            return self.finish(observed, "wifi-changed-during-check", usable(fresh))
        self.state["lastTrial"] = int(time.time())
        if current:
            self.state["pending"] = {"ssid": current.ssid, "profile": current.profile}
        self.persist()  # Written before any association change, including process or PC restarts.
        self.event("begin-" + reason, [n.ssid for n in candidates])
        if not compare:
            minimum = self.report[name]["score"] + UPGRADE_MARGIN if reason == "hourly-trial" else 0
            for candidate in candidates:
                if not self.trial(candidate) or self.report[candidate.ssid]["score"] < minimum:
                    continue
                if self.trial(candidate, 2) and self.report[candidate.ssid]["score"] >= minimum:
                    return self.finish(self.radio.current(), reason, True)
            restored = bool(current and self.trial(current, 2))
            self.state.pop("pending", None)
            return self.finish(self.radio.current(), reason, restored)

        selected = None
        for candidate in candidates:
            self.trial(candidate)
        comparisons = {ssid: dict(data) for ssid, data in self.report.items()}
        available = {**self.visible}
        if current:
            available[current.ssid] = current
        ranked = sorted((n for n in available.values() if self.report.get(n.ssid, {}).get("usable")),
                        key=lambda n: self.report[n.ssid]["score"], reverse=True)
        if current and usable(baseline) and ranked and self.report[ranked[0].ssid]["score"] <= self.report[current.ssid]["score"] + SWITCH_MARGIN:
            ranked = [current] + [n for n in ranked if n.ssid != current.ssid]
        for candidate in ranked:
            if self.trial(candidate, 2):
                selected = self.radio.current()
                break
        if selected is None and current:
            if self.trial(current, 2):
                selected = self.radio.current()
        save(self.folder / "lab-comparison.json",
             {"at": int(time.time()), "from": current.ssid if current else None,
              "selected": selected.ssid if selected else None, "networks": comparisons,
              "verified": self.report.get(selected.ssid) if selected else None})
        self.state.pop("pending", None)  # A completed rollback must not repeat on the next tick.
        return self.finish(selected or self.radio.current(), reason, selected is not None)


def run(folder, options):
    receipt_path = folder / "last-run.json"
    with exclusive(folder / "lab-manager.lock") as acquired:
        if not acquired:
            return 75
        receipt = {"version": "4.1.1-lab", "runId": options.run_id, "startedUtc": utc(), "completed": False}
        save(receipt_path, receipt)
        radio = None
        supervisor = None
        try:
            settings = read_json(folder / "lab-settings.json", {})
            radio = Radio(settings["interface"])
            supervisor = Supervisor(folder, options, radio, settings)
            request = folder / "lab-compare.request"
            ticket = request.read_bytes() if request.exists() else None
            compare = options.action == "compare" or ticket is not None
            outcome, reason, name = supervisor.cycle(compare)
            if ticket is not None and outcome not in ("outside-lab", "no-lab-network") and request.exists():
                if request.read_bytes() == ticket:
                    request.unlink(missing_ok=True)
            code = 0 if outcome in ("online", "authenticated", "partial-connectivity", "outside-lab", "no-lab-network") else 20
        except InterruptedError:
            outcome, reason, name, code = "outside-lab", "user-changed-network", None, 0
            if supervisor:
                supervisor.state.pop("pending", None)
                supervisor.state.update(lastSSID=None, outageSince=0)
                supervisor.persist()
        except Exception as error:
            outcome, reason, name, code = "monitor-error", type(error).__name__, None, 90
            if supervisor:
                # Avoid leaking secrets through exception text from configuration or native APIs.
                import traceback
                frame = traceback.extract_tb(error.__traceback__)[-1]
                supervisor.event("error", {"type": reason, "function": frame.name, "line": frame.lineno})
                try:
                    supervisor.restore_pending()
                except OSError:
                    pass
        finally:
            if radio:
                radio.close()
        auth_time = read_json(folder / "state.json", {}).get("lastAuthUnix", 0)
        receipt.update(completed=True, finishedUtc=utc(), outcome=outcome, reason=reason, exitCode=code,
                       ssid=name, lastSuccessfulAuthUtc=utc(auth_time) if auth_time else None,
                       measured=supervisor.report.get(name) if supervisor else None,
                       campusResult=supervisor.auth_result if supervisor else None)
        save(receipt_path, receipt)
        print(f"{outcome} ({reason}); Wi-Fi={name or '-'}")
        return code


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("tick", "compare", "setup", "spare", "saved", "forget"))
    parser.add_argument("--data-dir", type=Path, default=ROOT)
    parser.add_argument("--wifi-key-file", type=Path, help="Read a shared Wi-Fi key once during setup")
    parser.add_argument("--run-id", default=uuid.uuid4().hex)
    parser.add_argument("--credential", default=str(ROOT / "credential.xml"))
    parser.add_argument("--interval", type=int, default=12)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--skip-logout", action="store_true")
    args = parser.parse_args()
    folder = args.data_dir
    if args.action == "setup":
        configure(folder, args.wifi_key_file)
    elif args.action in ("spare", "saved"):
        use_account(folder, args.action)
    elif args.action == "forget":
        settings = read_json(folder / "lab-settings.json", {})
        deadline = time.monotonic() + 720
        while time.monotonic() < deadline:
            with exclusive(folder / "lab-manager.lock") as acquired:
                if acquired:
                    names = read_json(folder / "lab-state.json", {}).get("createdProfiles", [])
                    if names:
                        radio = Radio(settings["interface"])
                        try:
                            for name in names:
                                radio.forget_owned(name)
                        finally:
                            radio.close()
                    return 0
            time.sleep(1)
        return 75
    else:
        return run(folder, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
