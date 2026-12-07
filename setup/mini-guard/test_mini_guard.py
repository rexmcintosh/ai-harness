"""Tests for mini-guard. They run on Linux with fake command output."""
import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("mini_guard", Path(__file__).resolve().parent / "mini_guard.py")
g = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(g)

T0 = 1_800_000_000.0
GOOD_PROBE = "port 3773 200\nport 8123 302\nport 3000 200\nport 3791 401\ndisk 72%\n"


class Fake(g.Runner):
    """Fake machine: change the attributes to change what the commands return."""

    def __init__(self):
        self.status = "Running"
        self.probe = (0, GOOD_PROBE)
        self.ping = 0
        self.batt = "Now drawing from 'AC Power'\n -Eaton 5E\t100%; charging"
        self.boot = T0 - 86400
        self.kick = 0
        self.mac_free_kb = 40000000
        self.list_rc = 0               # set to None: limactl list fails (status Unknown)
        self.df_rc = 0                 # set to 1: df fails on the mini (no Mac disk reading)
        self.pmset_rc = 0              # set to 1: pmset fails (no power reading)
        self.calls = []

    def run(self, argv, timeout):
        self.calls.append(argv)
        if argv[1] == "list":
            if self.list_rc != 0:
                return self.list_rc, ""
            return 0, json.dumps({"name": "vps", "status": self.status}) + "\n"
        if argv[1] == "shell":
            return self.probe
        if argv[1] == "ping":
            return self.ping, ""
        if argv[0] == "/bin/df":
            if self.df_rc != 0:
                return self.df_rc, ""
            return 0, ("Filesystem 1024-blocks Used Available Capacity\n"
                       f"/dev/disk3s5 239000000 170000000 {self.mac_free_kb} 81% /\n")
        if argv[0] == "/usr/bin/pmset":
            return (self.pmset_rc, "") if self.pmset_rc else (0, self.batt)
        if argv[0] == "/usr/sbin/sysctl":
            return 0, "{ sec = %d, usec = 0 } Tue Sep 22 07:38:22 2026" % int(self.boot)
        if argv[0] == "/bin/launchctl":
            return self.kick, ""
        raise AssertionError(argv)

    def kicks(self):
        return [c for c in self.calls if c[0] == "/bin/launchctl"]


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(g, "now", lambda: clock["t"])
    clock["t"] = T0
    return tmp_path / "state"


clock = {"t": T0}


def run(fake, mode="start", minutes=0, lock=False):
    clock["t"] = T0 + minutes * 60
    return g.tick(fake, {"mode": mode}, clock["t"], lock_held=lock)


def test_healthy_server_sends_nothing():
    fake = Fake()
    assert run(fake) == []
    assert json.loads((g.STATE_DIR / "last-tick.json").read_text())["status"] == "Running"


def test_stopped_vm_is_started_on_the_second_check_then_fixed():
    fake = Fake()
    fake.status = "Stopped"
    first = run(fake, minutes=0)
    assert len(first) == 1 and first[0].startswith("PROBLEM") and "next check" in first[0]
    assert fake.kicks() == []
    second = run(fake, minutes=2)
    assert fake.kicks() and "kickstart" in fake.kicks()[0]
    assert second == ["UPDATE: I started it (start attempt 1 of 2 allowed in 24 hours)."]
    fake.status = "Running"
    third = run(fake, minutes=4)
    assert len(third) == 1 and third[0].startswith("FIXED")


def test_watch_only_mode_never_starts():
    fake = Fake()
    fake.status = "Stopped"
    run(fake, mode="observe", minutes=0)
    msgs = run(fake, mode="observe", minutes=2)
    assert fake.kicks() == [] and msgs == []
    first = json.loads((g.STATE_DIR / "state.json").read_text())
    assert "vm-stopped" in first["incidents"]


def test_start_limit_survives_and_then_tells_rex_what_to_do():
    fake = Fake()
    fake.status = "Stopped"
    g_messages = []
    for minute in range(0, 40, 2):
        g_messages += run(fake, minutes=minute)
    assert len(fake.kicks()) == 2
    notes = [m for m in g_messages if "stopped trying" in m]
    assert len(notes) == 1 and "limactl start vps" in notes[0]
    state = json.loads((g.STATE_DIR / "state.json").read_text())
    assert len(state["starts"]) == 2
    # A day later the limit resets.
    run(fake, minutes=24 * 60 + 30)
    assert len(fake.kicks()) == 3


def test_failed_start_is_reported_and_still_counted():
    fake = Fake()
    fake.status = "Stopped"
    fake.kick = 5
    run(fake, minutes=0)
    msgs = run(fake, minutes=2)
    assert len(msgs) == 1 and "launchd refused" in msgs[0]
    assert len(json.loads((g.STATE_DIR / "state.json").read_text())["starts"]) == 1


def test_no_start_while_the_mini_is_booting():
    fake = Fake()
    fake.status = "Stopped"
    fake.boot = T0 - 60
    run(fake, minutes=0)
    run(fake, minutes=2)
    assert fake.kicks() == []


def test_pause_hides_outages_and_blocks_starts():
    fake = Fake()
    g.cmd_pause(30, "test")
    fake.status = "Stopped"
    assert run(fake, minutes=0) == []
    assert run(fake, minutes=2) == []
    assert fake.kicks() == []


def test_expired_pause_is_removed_and_reported():
    fake = Fake()
    g.cmd_pause(10, "test")
    fake.status = "Stopped"
    run(fake, minutes=2)
    msgs = run(fake, minutes=12)
    assert not (g.STATE_DIR / "pause.json").exists()
    assert any("pause ended" in m for m in msgs)


def test_too_long_pause_is_capped():
    g.cmd_pause(10_000, "forgotten")
    until = json.loads((g.STATE_DIR / "pause.json").read_text())["until"]
    assert until - clock["t"] <= g.MAX_PAUSE_S + 1


def test_maintenance_lock_blocks_starts():
    fake = Fake()
    fake.status = "Stopped"
    run(fake, minutes=0, lock=True)
    run(fake, minutes=2, lock=True)
    assert fake.kicks() == []


def test_hung_guest_alerts_after_ten_minutes_and_never_acts():
    fake = Fake()
    fake.probe = (255, "")
    for minute in (0, 2, 4, 6, 8):
        assert run(fake, minutes=minute) == []
    msgs = run(fake, minutes=10)
    assert len(msgs) == 1 and "does not answer" in msgs[0]
    assert fake.kicks() == []


def test_service_down_alerts_once_then_reminds_then_fixed():
    fake = Fake()
    fake.probe = (0, GOOD_PROBE.replace("port 8123 302", "port 8123 000"))
    assert run(fake, minutes=0) == []
    msgs = run(fake, minutes=6)
    assert msgs == ["PROBLEM: Home Assistant does not answer on the server."]
    assert run(fake, minutes=8) == []
    remind = run(fake, minutes=6 + 6 * 60)
    assert len(remind) == 1 and remind[0].startswith("STILL A PROBLEM")
    fake.probe = (0, GOOD_PROBE)
    fixed = run(fake, minutes=6 + 6 * 60 + 2)
    assert fixed == ["FIXED after 368 min: Home Assistant answers on the server again."]


def test_short_blip_sends_nothing():
    fake = Fake()
    fake.probe = (0, GOOD_PROBE.replace("port 3000 200", "port 3000 000"))
    assert run(fake, minutes=0) == []
    fake.probe = (0, GOOD_PROBE)
    assert run(fake, minutes=2) == []
    assert json.loads((g.STATE_DIR / "state.json").read_text())["blips"] == 1


def test_tailnet_problem_is_separate_and_never_acts():
    fake = Fake()
    fake.ping = 1
    run(fake, minutes=0)
    msgs = run(fake, minutes=10)
    assert len(msgs) == 1 and "Tailscale" in msgs[0]
    assert fake.kicks() == []


def test_battery_and_mac_disk_alert_at_once():
    fake = Fake()
    fake.batt = "Now drawing from 'UPS Power'\n -Eaton 5E\t64%; discharging"
    fake.mac_free_kb = 6 * GB
    msgs = run(fake, minutes=0)
    assert any("UPS battery (64% left)" in m for m in msgs)
    assert any("only 6 GB of disk left" in m for m in msgs)


def test_the_servers_disk_is_left_to_the_vm_watchdog():
    """One voice per problem: a full server disk is the VM watchdog's alarm, not the
    guard's. The guard still records the reading."""
    fake = Fake()
    fake.probe = (0, GOOD_PROBE.replace("disk 72%", "disk 97%"))
    assert run(fake, minutes=0) == []
    assert run(fake, minutes=10) == []
    tick = json.loads((g.STATE_DIR / "last-tick.json").read_text())
    assert tick["problems"] == [] and tick["vm_disk_pct"] == 97


def vm_disk(fake, pct):
    fake.probe = (0, GOOD_PROBE.replace("disk 72%", f"disk {pct}%"))


BACKUP_99 = ("PROBLEM: The server's disk is 99% full. This is the Mac mini's backup alarm: "
             "a disk this full can stop the server's own watchdog from sending its alert.")


def test_server_disk_at_98_is_still_only_the_watchdogs_alarm():
    fake = Fake()
    vm_disk(fake, 98)
    assert run(fake, minutes=0) == []
    assert run(fake, minutes=2) == []
    tick = json.loads((g.STATE_DIR / "last-tick.json").read_text())
    assert tick["problems"] == [] and tick["vm_disk_pct"] == 98


def test_server_disk_at_99_sends_one_problem_then_only_the_6_hour_reminder():
    fake = Fake()
    vm_disk(fake, 99)
    msgs = run(fake, minutes=0)
    assert msgs == [BACKUP_99]
    for minute in range(2, 7 * 60, 2):       # every 2 minutes for 7 hours
        vm_disk(fake, 100 if minute % 4 else 99)
        msgs += run(fake, minutes=minute)
    assert msgs[0] == BACKUP_99 and len(msgs) == 2
    assert msgs[1].startswith("STILL A PROBLEM after 6 h: The server's disk is")
    tick = json.loads((g.STATE_DIR / "last-tick.json").read_text())
    assert tick["problems"] == ["vm-disk-full"]


def test_server_disk_backup_alarm_needs_a_reading_before_fixed():
    """No reading is not a good reading: a hung guest or a missing disk line keeps the
    incident open with no message; a good reading later sends FIXED with that reading."""
    fake = Fake()
    vm_disk(fake, 100)
    assert run(fake, minutes=0) == [BACKUP_99.replace("99%", "100%")]
    fake.probe = (255, "")                   # the guest stops answering (under the 10-min hang delay)
    assert run(fake, minutes=2) == []
    assert run(fake, minutes=4) == []
    tick = json.loads((g.STATE_DIR / "last-tick.json").read_text())
    assert tick["not_checked"] == ["vm-disk-full"] and tick["vm_disk_pct"] is None
    fake.probe = (0, GOOD_PROBE.replace("disk 72%\n", ""))   # guest answers, no disk number
    assert run(fake, minutes=6) == []
    tick = json.loads((g.STATE_DIR / "last-tick.json").read_text())
    assert tick["not_checked"] == ["vm-disk-full"]
    vm_disk(fake, 99)                        # a reading comes back, still bad: no new PROBLEM
    assert run(fake, minutes=8) == []
    vm_disk(fake, 90)
    assert run(fake, minutes=10) == [
        "FIXED after 10 min: the server's disk is under the 99% backup level again, "
        "now 90% full (it reached 100%)."]
    assert run(fake, minutes=12) == []


def test_server_disk_backup_alarm_is_not_hidden_by_startup_grace():
    """The disk reading is not a slow-start problem: it alarms and clears during grace."""
    fake = Fake()
    fake.boot = T0 - 60                      # the mini just booted: slow-start problems hidden
    vm_disk(fake, 99)
    assert run(fake, minutes=0) == [BACKUP_99]
    vm_disk(fake, 95)
    assert run(fake, minutes=2) == [
        "FIXED after 2 min: the server's disk is under the 99% backup level again, now 95% full (it reached 99%)."]


def test_server_disk_backup_alarm_stays_open_while_the_vm_is_stopped():
    fake = Fake()
    vm_disk(fake, 99)
    assert run(fake, mode="observe", minutes=0) == [BACKUP_99]
    fake.status = "Stopped"
    msgs = run(fake, mode="observe", minutes=2)
    assert not any("FIXED" in m for m in msgs)
    assert "vm-disk-full" in json.loads((g.STATE_DIR / "state.json").read_text())["incidents"]


def test_an_open_server_disk_incident_from_old_state_is_dropped_quietly():
    g.save_json(g.STATE_DIR / "state.json", {"incidents": {
        "vm-disk": {"since": T0 - 600, "alerted": True, "reminded": T0 - 600,
                    "text": "The server's disk is 97% full.", "worst": 97}}})
    assert run(Fake(), minutes=0) == []
    assert json.loads((g.STATE_DIR / "state.json").read_text())["incidents"] == {}


def test_broken_lima_status_alerts_after_four_minutes():
    fake = Fake()
    fake.status = "Broken"
    assert run(fake, minutes=0) == []
    msgs = run(fake, minutes=4)
    assert len(msgs) == 1 and "'Broken'" in msgs[0]
    assert fake.kicks() == []


def test_unknown_status_when_limactl_fails():
    class Broken(Fake):
        def run(self, argv, timeout):
            if argv[1] == "list":
                return None, ""
            return super().run(argv, timeout)
    assert g.vm_status(Broken()) == "Unknown"


def test_messages_wait_in_the_outbox_when_telegram_is_down():
    g.deliver(["one"], {}, sender=lambda text, cfg: False)
    assert json.loads((g.STATE_DIR / "outbox.json").read_text()) == ["one"]
    sent = []
    g.deliver(["two"], {}, sender=lambda text, cfg: sent.append(text) or True)
    assert sent == ["one", "two"]
    assert json.loads((g.STATE_DIR / "outbox.json").read_text()) == []


def test_send_keeps_the_token_out_of_command_lines(tmp_path):
    token = tmp_path / "token"
    token.write_text("123:ABC\n")
    seen = {}

    class Reply:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(url, data, timeout):
        seen["url"], seen["data"] = url, data
        return Reply()
    assert g.send("hi", {"telegram_token_file": str(token), "chat_id": "7"}, opener=opener)
    assert "123:ABC" in seen["url"] and b"chat_id=7" in seen["data"]
    assert not g.send("hi", {}, opener=opener)


def test_cooldown_between_starts():
    fake = Fake()
    fake.status = "Stopped"
    for minute in range(0, 10, 2):
        run(fake, minutes=minute)
    assert len(fake.kicks()) == 1
    run(fake, minutes=14)
    assert len(fake.kicks()) == 2


def test_overlapping_tick_changes_nothing(monkeypatch):
    held = g.try_lock("tick.lock")
    assert held is not None
    called = []
    monkeypatch.setattr(g, "tick", lambda *a, **k: called.append(1) or [])
    monkeypatch.setattr(g, "config", lambda: {"mode": "start"})
    assert g.cmd_tick() == 0
    assert called == []
    held.close()


def test_maintenance_lock_makes_the_tick_a_paused_one(monkeypatch):
    maint = g.try_lock("lock")
    seen = {}
    monkeypatch.setattr(g, "tick", lambda runner, cfg, t, lock_held: seen.setdefault("held", lock_held) and [])
    monkeypatch.setattr(g, "config", lambda: {"mode": "start"})
    monkeypatch.setattr(g, "deliver", lambda *a, **k: None)
    monkeypatch.setattr(g, "heartbeat", lambda *a, **k: None)
    g.cmd_tick()
    assert seen["held"] is True
    maint.close()


def test_delivery_stops_at_the_first_failure_and_is_bounded():
    g.save_json(g.STATE_DIR / "outbox.json", [f"old {i}" for i in range(10)])
    tried = []
    g.deliver(["new"], {}, sender=lambda text, cfg: tried.append(text) or False)
    assert tried == ["old 0"]
    assert len(json.loads((g.STATE_DIR / "outbox.json").read_text())) == 11
    tried.clear()
    g.deliver([], {}, sender=lambda text, cfg: tried.append(text) or True)
    assert len(tried) == g.MAX_SENDS_PER_TICK
    assert len(json.loads((g.STATE_DIR / "outbox.json").read_text())) == 11 - g.MAX_SENDS_PER_TICK


@pytest.mark.parametrize("bad", ['{"until": "soon"}', '{"until": "nan"}', '{"until": "inf"}', '[1, 2]', '"x"'])
def test_bad_pause_file_is_removed_not_fatal(bad):
    g.STATE_DIR.mkdir(parents=True, exist_ok=True)
    (g.STATE_DIR / "pause.json").write_text(bad)
    paused, note = g.pause_state(clock["t"])
    assert paused is False
    assert not (g.STATE_DIR / "pause.json").exists()


def test_heartbeat_sends_own_client_name(tmp_path, monkeypatch):
    # Cloudflare answers 403 (error 1010) to Python's default User-Agent.
    monkeypatch.setattr(g, "STATE_DIR", tmp_path)
    seen = {}

    class Reply:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(req, timeout):
        seen.update(ua=req.get_header("User-agent"), url=req.full_url,
                    auth=req.get_header("Authorization"), method=req.get_method())
        return Reply()
    g.heartbeat({"healthcheck_url": "https://example.test/ping/x"}, opener=opener)
    assert (seen["ua"], seen["url"], seen["auth"]) == ("mini-guard/1", "https://example.test/ping/x", None)
    assert seen["method"] == "GET"
    g.heartbeat({"healthcheck_url": "https://example.test/ping/x", "healthcheck_token": "t0k"}, opener=opener)
    assert seen["auth"] == "Bearer t0k" and seen["method"] == "POST" and seen["url"].endswith("/ping/x")
    g.heartbeat({}, opener=lambda *a, **k: 1 / 0)      # no URL: nothing sent
    g.heartbeat({"healthcheck_url": "http://example.test/p", "healthcheck_token": "t"},
                opener=lambda *a, **k: 1 / 0)          # never send the secret over plain http


GB = 1024 * 1024


def test_mac_disk_fixed_shows_the_current_reading_and_the_low_point():
    fake = Fake()
    msgs = []
    for minute, gb in ((0, 8), (2, 6), (4, 9)):
        fake.mac_free_kb = gb * GB
        msgs += run(fake, minutes=minute)
    assert msgs == ["PROBLEM: The Mac mini has only 8 GB of disk left."]
    fake.mac_free_kb = 26 * GB
    fixed = run(fake, minutes=38)
    assert fixed == ["FIXED after 38 min: the Mac mini's disk is back to 26 GB free (it fell to 6 GB)."]


def test_mac_disk_stays_open_while_df_cannot_be_read():
    """No reading is not a good reading: the incident carries forward, no FIXED."""
    fake = Fake()
    fake.mac_free_kb = 7 * GB
    assert run(fake, minutes=0) == ["PROBLEM: The Mac mini has only 7 GB of disk left."]
    fake.df_rc = 1                     # df fails on the mini, so no disk reading
    assert run(fake, minutes=4) == []
    assert run(fake, minutes=8) == []
    tick = json.loads((g.STATE_DIR / "last-tick.json").read_text())
    assert "mac-disk" in tick["problems"] and tick["not_checked"] == ["mac-disk"]
    fake.df_rc = 0                     # a reading comes back, still bad: no new PROBLEM
    assert run(fake, minutes=12) == []
    fake.mac_free_kb = 30 * GB         # judged again with a good reading: FIXED, with the number
    assert run(fake, minutes=14) == ["FIXED after 14 min: the Mac mini's disk is back to 30 GB free (it fell to 7 GB)."]


def _alerted(fake, key_minutes):
    """Run until every problem in the fake has alerted; returns the messages."""
    msgs = []
    for minute in key_minutes:
        msgs += run(fake, minutes=minute)
    return msgs


def test_services_and_tailnet_stay_open_when_the_vm_stops():
    """A bigger outage hides the smaller checks; it does not fix them."""
    fake = Fake()
    fake.probe = (0, GOOD_PROBE.replace("port 8123 302", "port 8123 000"))
    fake.ping = 1
    msgs = _alerted(fake, (0, 10))
    assert sorted(m.split(":")[0] for m in msgs) == ["PROBLEM", "PROBLEM"]
    fake.status = "Stopped"
    msgs = run(fake, mode="observe", minutes=12)
    assert len(msgs) == 1 and "stopped" in msgs[0] and not any("FIXED" in m for m in msgs)
    fake.status = "Running"            # back, but inside the start grace: not judged yet
    fake.boot = T0 + 13 * 60
    msgs = run(fake, mode="observe", minutes=14)
    assert msgs == ["FIXED after 2 min: the server (bebop-vm) is no longer stopped."]
    fake.boot = T0 - 86400             # grace over; home assistant still down, tailnet fine
    fake.ping = 0
    msgs = run(fake, mode="observe", minutes=30)
    assert msgs == ["FIXED after 30 min: the Mac mini reaches the server over Tailscale again."]
    state = json.loads((g.STATE_DIR / "state.json").read_text())
    assert state["incidents"]["service:home-assistant"]["since"] == T0   # the same incident


def test_hung_guest_carries_service_incidents_without_fixed():
    fake = Fake()
    fake.probe = (0, GOOD_PROBE.replace("port 3000 200", "port 3000 000"))
    _alerted(fake, (0, 6))
    fake.probe = (255, "")
    assert run(fake, minutes=8) == []
    assert "service:finance" in json.loads((g.STATE_DIR / "last-tick.json").read_text())["problems"]


def test_failed_limactl_does_not_fix_a_stopped_vm():
    fake = Fake()
    fake.status = "Stopped"
    run(fake, mode="observe", minutes=0)
    fake.list_rc = None                # Lima cannot say: status Unknown
    assert run(fake, mode="observe", minutes=2) == []
    assert "vm-stopped" in json.loads((g.STATE_DIR / "state.json").read_text())["incidents"]


def test_failed_df_and_pmset_do_not_fix_mac_problems():
    fake = Fake()
    fake.mac_free_kb = 6 * GB
    fake.batt = "Now drawing from 'UPS Power'\n -Eaton 5E\t64%; discharging"
    assert len(run(fake, minutes=0)) == 2
    fake.df_rc, fake.pmset_rc = 1, 1
    assert run(fake, minutes=2) == []
    fake.df_rc, fake.pmset_rc = 0, 0
    fake.mac_free_kb = 30 * GB
    fake.batt = "Now drawing from 'AC Power'\n -Eaton 5E\t70%; charging"
    assert sorted(run(fake, minutes=4)) == [
        "FIXED after 4 min: the Mac mini is no longer on its UPS battery.",
        "FIXED after 4 min: the Mac mini's disk is back to 30 GB free (it fell to 6 GB).",
    ]


def test_an_incident_with_no_check_left_is_dropped_quietly():
    """Old state can hold a key no check makes any more (the old 'lima' key)."""
    g.save_json(g.STATE_DIR / "state.json", {"incidents": {
        "lima": {"since": T0 - 600, "alerted": True, "reminded": T0 - 600, "text": "x"}}})
    assert run(Fake(), minutes=0) == []
    assert json.loads((g.STATE_DIR / "last-tick.json").read_text())["problems"] == []


def test_battery_fixed_names_the_problem():
    fake = Fake()
    fake.batt = "Now drawing from 'UPS Power'\n -Eaton 5E\t64%; discharging"
    run(fake, minutes=0)
    fake.batt = "Now drawing from 'AC Power'\n -Eaton 5E\t70%; charging"
    assert run(fake, minutes=10) == ["FIXED after 10 min: the Mac mini is no longer on its UPS battery."]


def test_fixed_works_with_old_state_that_has_no_peak():
    """The live state.json holds incidents saved before the peak was stored."""
    g.save_json(g.STATE_DIR / "state.json", {"incidents": {
        "mac-disk": {"since": T0 - 600, "alerted": True, "reminded": T0 - 600,
                     "text": "The Mac mini has only 6 GB of disk left.", "worst": "bad"}}})
    fixed = run(Fake(), minutes=0)
    assert fixed == ["FIXED after 10 min: the Mac mini's disk is back to 38 GB free."]


def test_fixed_text_survives_damaged_keys_and_readings():
    assert g.fixed_text("service", {}, {}) == "service is OK again."
    assert g.fixed_text("service:t3", {}, {}) == "T3 Code answers on the server again."
    assert g.worse("mac-disk", 9, "72") == 9
    assert g.worse("mac-disk", float("nan"), 6.0) == 6.0
    assert g.worse("mac-disk", -3, 6.0) == 6.0
    assert g.worse("battery", 1, 2) is None
    assert g.worse("vm-disk-full", 99, 100) == 100
    assert g.worse("vm-disk-full", 99, "100") == 99      # a damaged reading is ignored
    assert g.fixed_text("vm-disk-full", {"worst": "bad"}, {"guest": {"disk_pct": 91}}) == \
        "the server's disk is under the 99% backup level again, now 91% full."
    assert g.fixed_text("vm-disk-full", {"worst": 100}, {"guest": None}) == \
        "the server's disk backup alarm cleared, but I have no current reading (it reached 100%)."
    assert g.fixed_text("mac-disk", {"worst": 6.2}, {"mac_free_gb": None}) == \
        "the Mac mini's disk alarm cleared, but I have no current reading (it fell to 6 GB)."
    assert g.fixed_text("mac-disk", {"worst": 6.2}, {"mac_free_gb": "30"}) == \
        "the Mac mini's disk alarm cleared, but I have no current reading (it fell to 6 GB)."


def test_an_unconfirmed_problem_is_not_carried_through_an_outage():
    """A one-tick service blip, then hours without a reading: when the server is
    back and the service is slow, the confirm delay starts again."""
    fake = Fake()
    fake.probe = (0, GOOD_PROBE.replace("port 3000 200", "port 3000 000"))
    assert run(fake, minutes=0) == []
    fake.probe = (255, "")
    assert run(fake, minutes=2) == []
    run(fake, minutes=120)                             # the guest hang alerts on its own
    fake.probe = (0, GOOD_PROBE.replace("port 3000 200", "port 3000 000"))
    msgs = run(fake, minutes=122)
    assert not any("finance" in m for m in msgs)
    state = json.loads((g.STATE_DIR / "state.json").read_text())
    assert state["incidents"]["service:finance"]["since"] == T0 + 122 * 60
