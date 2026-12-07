"""Frozen screens (0.2.0b1, hard dry run): trigger, live gate, ledger and cap, dispatch checks,
alert texts, the Picture column, wall-screen linking and the narrow layout."""
import json
import os
import re
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone as dt_tz
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, tag
from django.urls import reverse

from unifi_screens import engine, executor, frozen, notify, service, views
from unifi_screens.models import Action, Decision, Enrollment, Incident
from unifi_screens.unifi import ConnectClient, LiveActionsDisabled, NetworkClient, UnifiError, connect_action_id

SW = "aa:aa:aa:aa:aa:01"
B = "bb:bb:bb:bb:bb:02"
OTHER = "bb:bb:bb:bb:bb:09"
CID = "cid-0001"
WS = "ws-kitchen"
T0 = 1_700_000_000.0


def _dt(ts):
    return datetime.fromtimestamp(ts, tz=dt_tz.utc)


def sample(obs, seq=1, boot="boot-1", faults=2, on=True, visible=True, log_ok=True, eligible=True,
           stall=None, **extra):
    data = {"boot_id": boot, "seq": seq, "screen_on": on, "visible": visible, "log_ok": log_ok,
            "fault_lines": faults, **extra}
    if stall is not None:
        data["main_stall_s"] = stall
    return {"observed_at": obs, "received_at": obs + 1, "eligible": eligible, "data": data}


def hub_screen(render, wid=WS, name="Kitchen wall"):
    """One entry of ``displays.status()["screens"]`` as the broker sends it (datetimes)."""
    r = None
    if render is not None:
        r = {"observed_at": _dt(render["observed_at"]), "received_at": _dt(render["received_at"]),
             "eligible": render["eligible"], "data": render["data"]}
    return {"id": wid, "name": name, "render": r}


def cdev(cid=CID, mac=B, reboot=True):
    acts = [{"name": "reboot", "id": "act-reboot"}] if reboot else [{"name": "display_on", "id": "act-on"}]
    return {"id": cid, "mac": mac, "name": "UC Display", "online": True, "type": {"supportedActions": acts}}


class FakeConnect:
    def __init__(self, devs=None):
        self.devs = devs if devs is not None else [cdev()]
        self.calls = []

    def devices(self):
        return list(self.devs)

    def action(self, device_id, action_id, name, args=None, *, step, cause):
        self.calls.append((device_id, action_id, name, step, cause))
        return {"data": "OK"}

    def close(self):
        pass


def enroll(mac=B, port_idx=2, **kw):
    kw.setdefault("connect_id", CID)
    kw.setdefault("wallscreen_id", WS)
    return Enrollment.objects.create(console="192.168.1.1:443", mac=mac, switch_mac=SW,
                                     switch_port=port_idx, **kw)


def run(state, render, now):
    return frozen.step(state, render, now)


# ---- trigger -----------------------------------------------------------------------

class FrozenTriggerTests(SimpleTestCase):
    def test_classify(self):
        now = T0 + 10
        self.assertEqual(frozen.classify(sample(T0), now), frozen.COUNT)
        self.assertEqual(frozen.classify(sample(T0, faults=0), now), frozen.HEALTHY)
        self.assertEqual(frozen.classify(None, now), frozen.NONE)
        self.assertEqual(frozen.classify(sample(T0, on=False), now), frozen.OFF)
        self.assertEqual(frozen.classify(sample(T0, visible=False), now), frozen.OFF)
        for bad in (sample(T0, visible=None), sample(T0, on=None), sample(T0, eligible=False),
                    sample(T0 - frozen.FRESH_S - 1, seq=1), sample(T0, faults=None), sample(T0, faults=True)):
            self.assertEqual(frozen.classify(bad, now), frozen.UNKNOWN, bad)

    def test_unreadable_log_is_never_evidence(self):
        """log_ok false (or missing) is UNKNOWN both ways: no fault, and not "No faults" either."""
        now = T0 + 10
        for log_ok in (False, None, "true", 1):
            self.assertEqual(frozen.classify(sample(T0, faults=9, log_ok=log_ok), now), frozen.UNKNOWN)
            self.assertEqual(frozen.classify(sample(T0, faults=0, log_ok=log_ok), now), frozen.UNKNOWN)
        st = None
        for i in range(6):  # a blind log reporting faults for 5 minutes never arms
            st, code, act = run(st, sample(T0 + 60 * i, seq=i + 1, log_ok=False), T0 + 60 * i + 1)
            self.assertEqual((code, act), ("", False))
        self.assertIsNone(st["armed"])

    def test_two_counting_samples_60s_apart_arm_then_a_newer_one_acts(self):
        st, code, act = run(None, sample(T0, seq=1), T0 + 1)
        self.assertEqual((code, act), ("", False))
        st, code, act = run(st, sample(T0 + 59, seq=2), T0 + 60)
        self.assertEqual((code, act), ("", False), "59 s apart must not arm")
        st, code, act = run(st, sample(T0 + 61, seq=3), T0 + 62)
        self.assertEqual((code, act), (frozen.ARMED, False))
        # The same sample read again (same boot/seq) never acts.
        st, code, act = run(st, sample(T0 + 61, seq=3), T0 + 80)
        self.assertFalse(act)
        st, code, act = run(st, sample(T0 + 91, seq=4), T0 + 92)
        self.assertTrue(act)

    def test_the_same_sample_seen_again_does_not_arm(self):
        st = None
        for k in range(5):
            st, code, act = run(st, sample(T0, seq=1), T0 + 1 + 20 * k)
        self.assertIsNone(st["armed"])
        self.assertEqual(len(st["seen"]), 1)

    def test_armed_without_a_newer_count_in_15_min_disarms(self):
        st, _, _ = run(None, sample(T0, seq=1), T0 + 1)
        st, code, _ = run(st, sample(T0 + 60, seq=2), T0 + 61)
        self.assertEqual(code, frozen.ARMED)
        st, code, act = run(st, sample(T0 + 70, seq=3, faults=0), T0 + 60 + frozen.WINDOW_S + 1)
        self.assertEqual((code, act), (frozen.DISARMED, False))
        self.assertIsNone(st["armed"])

    def test_after_a_reboot_hold_then_re_arm_from_scratch(self):
        st, _, _ = run(None, sample(T0, seq=1), T0 + 1)
        st, _, _ = run(st, sample(T0 + 60, seq=2), T0 + 61)
        st, _, act = run(st, sample(T0 + 90, seq=3), T0 + 91)
        self.assertTrue(act)
        st = frozen.after(st, frozen.WOULD_REBOOT, T0 + 91, dispatched=True)
        t = T0 + 91
        for k in range(1, 8):  # counting samples inside the 240 s hold are ignored
            st, code, act = run(st, sample(t + 30 * k, seq=10 + k), t + 30 * k + 1)
            self.assertFalse(act)
            self.assertIsNone(st["armed"])
        t2 = t + frozen.REBOOT_OBSERVE_S + 5
        st, code, act = run(st, sample(t2, seq=30), t2 + 1)
        self.assertEqual((code, act), ("", False), "needs two fresh counts again")

    def test_recovered_after_acting_resets(self):
        st, _, _ = run(None, sample(T0, seq=1), T0 + 1)
        st, _, _ = run(st, sample(T0 + 60, seq=2), T0 + 61)
        st, _, _ = run(st, sample(T0 + 90, seq=3), T0 + 91)
        st = frozen.after(st, frozen.WOULD_REBOOT, T0 + 91, dispatched=True)
        t = T0 + 91 + frozen.REBOOT_OBSERVE_S + 1
        st, code, act = run(st, sample(t, seq=1, boot="boot-2", faults=0), t + 1)
        self.assertEqual((code, act), (frozen.RECOVERED, False))
        self.assertFalse(st["acted"])

    def test_screen_off_while_arming_says_so_once(self):
        st, _, _ = run(None, sample(T0, seq=1), T0 + 1)
        st, code, _ = run(st, sample(T0 + 30, seq=2, on=False), T0 + 31)
        self.assertEqual(code, frozen.SCREEN_OFF)
        st, code, _ = run(st, sample(T0 + 60, seq=3, on=False), T0 + 61)
        self.assertEqual(code, "")

    def test_gave_up_blocks_arming_until_it_expires(self):
        st = frozen.after(None, frozen.GAVE_UP, T0, gave_up_until=T0 + 3600)
        for k in range(4):
            st, code, act = run(st, sample(T0 + 70 * k, seq=k + 1), T0 + 70 * k + 1)
            self.assertFalse(act)
            self.assertIsNone(st["armed"])
        t = T0 + 3600
        st, _, _ = run(st, sample(t, seq=20), t + 1)
        st, code, _ = run(st, sample(t + 60, seq=21), t + 61)
        self.assertEqual(code, frozen.ARMED)

    def test_serialize_keeps_only_well_formed_screens(self):
        out = frozen.serialize([hub_screen(sample(T0)), {"id": ""}, "junk",
                                {"id": "x", "render": {"data": "nope"}}, hub_screen(None, wid="y")])
        self.assertEqual(set(out), {WS, "x", "y"})
        self.assertEqual(out[WS]["render"]["observed_at"], T0)
        self.assertIsNone(out["x"]["render"])
        self.assertIsNone(out["y"]["render"])


class PictureTests(SimpleTestCase):
    def pic(self, render, state=None, bound=True, dispatching=False, now=T0 + 10):
        return frozen.picture(render, state, now, bound=bound, dispatching=dispatching)[:2]

    def test_priority(self):
        armed = {"armed": ["boot-1", 2, T0], "since": T0 - 60}
        self.assertEqual(self.pic(sample(T0, stall=99), armed), ("Frozen", "frozen"))
        self.assertEqual(self.pic(sample(T0, faults=0), None, dispatching=True), ("Frozen", "frozen"))
        self.assertEqual(self.pic(sample(T0, faults=0, stall=45)), ("Not responding", "stall"))
        self.assertEqual(self.pic(sample(T0, log_ok=False, stall=30)), ("Not responding", "stall"))
        self.assertEqual(self.pic(sample(T0, faults=0, stall=29)), ("No faults", "ok"))
        self.assertEqual(self.pic(sample(T0, on=False, stall=99)), ("Screen off", "off"))
        self.assertEqual(self.pic(sample(T0, log_ok=False)), ("Unknown", "unknown"))
        self.assertEqual(self.pic(None), ("Not reported", "none"))
        self.assertEqual(self.pic(sample(T0), bound=False), ("Not reported", "none"))
        self.assertEqual(self.pic(sample(T0, faults=0)), ("No faults", "ok"))


# ---- words and alerts ----------------------------------------------------------------

class DecisionWordsTest(SimpleTestCase):
    def test_every_code_has_a_wording_in_every_stage(self):
        self.assertEqual(set(frozen.CODES), set(frozen.DECISION_WORDS))
        for stage in (frozen.B1, frozen.SETTING_OFF, frozen.LIVE):
            for code in frozen.CODES:
                text = frozen.words(code, stage)
                self.assertTrue(text and "{" not in text, (stage, code, text))
                self.assertLessEqual(len(text), 300)
        for kind in list(frozen.FAIL_WHY) + ["something_new", ""]:
            self.assertTrue(frozen.words(frozen.FAILED, kind=kind).startswith("Reboot failed: UniFi Connect"))

    def test_b1_says_dry_run(self):
        self.assertEqual(frozen.STAGE, frozen.B1)
        self.assertEqual(frozen.words(frozen.WOULD_REBOOT), "Would reboot (dry run)")


class NotifyTextTests(TestCase):
    def test_gave_up_counts_singular_and_plural(self):
        for n, want in ((1, "froze 1 time in"), (2, "froze 2 times in"), (3, "froze 3 times in")):
            title, msg = frozen.gave_up_alert("Kitchen wall", n, frozen.B1)
            self.assertEqual(title, "Kitchen wall keeps freezing")
            self.assertIn(want, msg)
            self.assertIn("this test version only records", msg)
        _, msg = frozen.gave_up_alert("Kitchen wall", 1, frozen.LIVE)
        self.assertIn("rebooted 1 time in", msg)

    def test_frozen_alert_by_stage(self):
        self.assertEqual(frozen.frozen_alert("Kitchen wall", frozen.B1),
                         ("Kitchen wall is frozen",
                          "It would be rebooted now, but this test version only records what it would do."))
        self.assertIn("Rebooting it now", frozen.frozen_alert("Kitchen wall", frozen.LIVE)[1])
        self.assertIn("\u201cReboot frozen screens\u201d is off",
                      frozen.frozen_alert("Kitchen wall", frozen.SETTING_OFF)[1])

    def test_every_push_title_starts_with_screens(self):
        """One rule for every push, frozen ones included: there is no way to send a bare title."""
        import inspect

        self.assertNotIn("prefix", inspect.signature(notify.raise_incident).parameters)
        with mock.patch.object(notify, "send", return_value=(True, "")) as send, \
                mock.patch.object(notify, "_alert"):
            notify.raise_incident("frozen", "k1", "Kitchen wall is frozen", "msg")
            notify.raise_incident("frozen_gave_up", "k2", "Kitchen wall keeps freezing", "m2")
            notify.raise_incident("pin", "network", "UniFi Network: certificate changed", "m")
        self.assertEqual([c.args[0] for c in send.call_args_list],
                         ["Screens: Kitchen wall is frozen", "Screens: Kitchen wall keeps freezing",
                          "Screens: UniFi Network: certificate changed"])


# ---- live gate -------------------------------------------------------------------------

class LiveGateTests(SimpleTestCase):
    def test_b1_is_a_hard_dry_run(self):
        self.assertFalse(executor.LIVE_RENDER_REBOOT)
        self.assertFalse(executor.LIVE_ACTIONS_ALLOWED)
        for step in (engine.RESTORE, engine.REBOOT, engine.POE):
            for cause in (Action.RENDER_FAULT, Action.LADDER, "", "other"):
                self.assertFalse(executor.live_allowed(step, cause), (step, cause))

    def test_render_fault_opens_only_the_reboot_step(self):
        with mock.patch.object(executor, "LIVE_RENDER_REBOOT", True):
            self.assertTrue(executor.live_allowed(engine.REBOOT, Action.RENDER_FAULT))
            self.assertFalse(executor.live_allowed(engine.POE, Action.RENDER_FAULT))
            self.assertFalse(executor.live_allowed(engine.RESTORE, Action.RENDER_FAULT))
            self.assertFalse(executor.live_allowed(engine.REBOOT, Action.LADDER))
            self.assertFalse(executor.live_allowed(engine.REBOOT, "other"))

    def test_connect_client_refuses_before_any_request(self):
        client = ConnectClient("https://192.0.2.1", "u", "p", "0" * 64)
        with mock.patch.object(client, "_call", side_effect=AssertionError("no I/O")) as call:
            with self.assertRaises(LiveActionsDisabled):
                client.action(CID, "act-reboot", "reboot", step=engine.REBOOT, cause=Action.RENDER_FAULT)
            with self.assertRaises(LiveActionsDisabled):
                client.action(CID, "act-reboot", "reboot", step=engine.REBOOT, cause=Action.LADDER)
        call.assert_not_called()

    def test_connect_action_id_lookup(self):
        self.assertEqual(connect_action_id(cdev(), "reboot"), "act-reboot")
        self.assertEqual(connect_action_id(cdev(reboot=False), "reboot"), "")
        for junk in ({}, {"type": None}, {"type": {"supportedActions": "x"}}, None):
            self.assertEqual(connect_action_id(junk, "reboot"), "")


# ---- executor: ledger, cap and dispatch checks ----------------------------------------

class FrozenExecutorBase(TestCase):
    def setUp(self):
        self.now = _dt(T0 + 100)
        self.connect = FakeConnect()
        self.latest = sample(T0 + 95, seq=9)
        self.reads = []

    def reread(self, wallscreen_id):
        self.reads.append(wallscreen_id)
        return self.latest

    def go(self, enr, **kw):
        kw.setdefault("clock", lambda: T0 + 100)
        kw.setdefault("connect", self.connect)
        kw.setdefault("connect_devs", self.connect.devices())
        kw.setdefault("reread", self.reread)
        return executor.execute_frozen(enr.pk, now=kw.pop("now", self.now), **kw)

    def past(self, mac=B, ago_s=3600, status=Action.DRY_RUN, mode="dry_run", connect_id=CID, enr=None):
        at = self.now - timedelta(seconds=ago_s)
        return Action.objects.create(enrollment=enr, mac=mac, connect_id=connect_id, step=engine.REBOOT,
                                     cause=Action.RENDER_FAULT, origin="auto", mode=mode, status=status,
                                     created_at=at, updated_at=at)


class LedgerCapTests(FrozenExecutorBase):
    def test_reserved_before_any_io(self):
        seen = []

        def at_reserve(action):
            row = Action.objects.get(pk=action.pk)
            seen.append((row.status, row.cause, row.mode, len(self.reads)))

        out = self.go(enroll(), _after_reserve=at_reserve)
        self.assertEqual(seen, [(Action.RESERVED, Action.RENDER_FAULT, "dry_run", 0)])
        self.assertEqual(self.reads, [WS], "the re-read is for the reserved wall screen")
        self.assertEqual((out.status, out.code), (Action.DRY_RUN, frozen.WOULD_REBOOT))
        self.assertEqual(self.connect.calls, [])

    def test_cap_three_per_day_then_gave_up(self):
        enr = enroll()
        first = self.past(ago_s=5 * 3600)
        self.past(ago_s=3 * 3600)
        self.past(ago_s=1 * 3600)
        out = self.go(enr)
        self.assertEqual((out.status, out.code, out.used), (Action.REFUSED, frozen.GAVE_UP, 3))
        self.assertEqual(out.gave_up_until, first.created_at + timedelta(hours=24))
        self.assertEqual(self.reads, [], "a capped screen is not even re-read")

    def test_cap_counts_only_the_last_24_h_and_only_counted_statuses(self):
        enr = enroll()
        self.past(ago_s=25 * 3600)
        self.past(ago_s=2 * 3600, status=Action.CANCELLED)
        self.past(ago_s=2 * 3600, status=Action.REFUSED)
        self.past(ago_s=2 * 3600)
        out = self.go(enr)
        self.assertEqual((out.status, out.used), (Action.DRY_RUN, 2))

    def test_cap_survives_unenroll_and_enrolling_again(self):
        enr = enroll()
        for ago in (7200, 5400, 3600):
            self.go(enr, now=self.now - timedelta(seconds=ago))
        enr.delete()
        again = enroll()
        out = self.go(again)
        self.assertEqual(out.code, frozen.GAVE_UP)

    def test_cap_follows_the_connect_id_too(self):
        self.past(mac=OTHER, ago_s=7200)
        self.past(mac=OTHER, ago_s=5400)
        self.past(mac=OTHER, ago_s=3600)
        out = self.go(enroll())
        self.assertEqual(out.code, frozen.GAVE_UP)

    def test_dry_run_and_live_caps_are_separate(self):
        for ago in (7200, 5400, 3600):
            self.past(ago_s=ago, status=Action.DONE, mode="live")
        out = self.go(enroll())
        self.assertEqual(out.code, frozen.WOULD_REBOOT)

    def test_a_veto_is_not_counted(self):
        enr = enroll()
        self.latest = sample(T0 + 95, seq=9, on=False)
        for k in range(5):
            out = self.go(enr, now=self.now + timedelta(seconds=300 * k))
            self.assertEqual(out.status, Action.CANCELLED)
        self.assertEqual(executor.frozen_used(B, CID, "dry_run", self.now + timedelta(hours=1))[0], 0)


class DispatchCheckTests(FrozenExecutorBase):
    def test_dry_run_never_calls_connect(self):
        out = self.go(enroll())
        self.assertEqual(out.status, Action.DRY_RUN)
        self.assertEqual(self.connect.calls, [])
        self.assertEqual(Action.objects.get().evidence["reread"], frozen.COUNT)

    def test_identity_mismatch(self):
        for devs, code in (([cdev(cid=CID, mac=OTHER), cdev(cid="cid-other", mac=B)], frozen.IDENTITY),
                           ([cdev(cid=CID, mac=OTHER)], frozen.IDENTITY),
                           ([cdev(cid="cid-other", mac=B)], frozen.IDENTITY),
                           ([cdev(cid="cid-x", mac=OTHER)], frozen.FAILED)):
            Enrollment.objects.all().delete()
            out = self.go(enroll(), connect_devs=devs)
            self.assertEqual(out.code, code, devs)
            self.assertNotEqual(out.status, Action.DRY_RUN)
        self.assertEqual(self.reads, [])

    def test_no_reboot_action(self):
        out = self.go(enroll(), connect_devs=[cdev(reboot=False)])
        self.assertEqual((out.status, out.code), (Action.REFUSED, frozen.NO_REBOOT))

    def test_connect_unavailable_or_no_id(self):
        out = self.go(enroll(), connect=None, connect_devs=None)
        self.assertEqual((out.code, out.kind), (frozen.FAILED, "unreachable"))
        Enrollment.objects.all().delete()
        out = self.go(enroll(connect_id=""))
        self.assertEqual((out.code, out.kind), (frozen.FAILED, "config"))

    def test_reread_vetoes_anything_that_no_longer_counts(self):
        for latest, code in ((sample(T0 + 95, seq=9, on=False), frozen.SCREEN_OFF),
                             (sample(T0 + 95, seq=9, visible=False), frozen.SCREEN_OFF),
                             (sample(T0 + 95, seq=9, visible=None), ""),
                             (sample(T0 + 95, seq=9, log_ok=False), ""),
                             (sample(T0 + 95, seq=9, eligible=False), ""),
                             (sample(T0 - 300, seq=9), ""),
                             (sample(T0 + 95, seq=9, faults=0), ""),
                             (None, "")):
            Enrollment.objects.all().delete()
            self.latest = latest
            out = self.go(enroll())
            self.assertEqual((out.status, out.code), (Action.CANCELLED, code), latest)

    def test_unlinked_paused_or_held(self):
        out = self.go(enroll(wallscreen_id=""))
        self.assertEqual(out.status, Action.CANCELLED)
        Enrollment.objects.all().delete()
        out = self.go(enroll(topology_hold=True))
        self.assertEqual(out.status, Action.CANCELLED)
        Enrollment.objects.all().delete()
        executor.pause(self.now, 3600)
        out = self.go(enroll())
        self.assertEqual((out.status, out.reason), (Action.CANCELLED, "paused"))

    def test_live_path_calls_connect_once_when_the_gate_is_open(self):
        """b2 behaviour, gated off in b1: one reboot to the enrolled id with the listed action id."""
        with mock.patch.object(executor, "LIVE_RENDER_REBOOT", True):
            out = self.go(enroll())
        self.assertEqual((out.status, out.code), (Action.DONE, frozen.REBOOTING))
        self.assertEqual(self.connect.calls, [(CID, "act-reboot", "reboot", engine.REBOOT, Action.RENDER_FAULT)])
        self.assertEqual(Action.objects.get().mode, "live")


# ---- watchdog end to end ---------------------------------------------------------------

def settings_with(values):
    return lambda app, key, default="", **kw: values.get(key, default)


class NoNetwork:
    def clients(self):
        return [{"mac": B, "ip": "10.0.0.12", "sw_mac": SW, "sw_port": 2, "is_wired": True}]

    def devices(self):
        return [{"mac": SW, "name": "Switch", "last_seen": T0,
                 "port_table": [{"port_idx": 2, "up": True, "poe_caps": 7, "poe_enable": True}]}]

    def power_cycle(self, *a):
        raise AssertionError("never")


@mock.patch("unifi_screens.notify.app_setting", settings_with({}))
@mock.patch("unifi_screens.service.app_setting", settings_with({"enabled": "1"}))
class FrozenWatchdogTests(TestCase):
    def setUp(self):
        self.t = [T0]
        self.render = [None]
        self.connect = FakeConnect()
        self.sent = []
        patcher = mock.patch.object(notify, "send", side_effect=lambda t, m: self.sent.append((t, m)) or (True, ""))
        patcher.start()
        self.addCleanup(patcher.stop)

    def displays(self):
        return {"ready_since": _dt(T0 - 3600), "now": _dt(self.t[0]),
                "clients": [{"ip": "10.0.0.12", "age_seconds": 5}],
                "screens": [hub_screen(self.render[0])]}

    def dog(self):
        return service.Watchdog(clock=lambda: self.t[0], displays=self.displays,
                                network=lambda now: (NoNetwork(), "ok", ""),
                                connect=lambda now: (self.connect, "ok", ""))

    def tick(self, at, render):
        self.t[0], self.render[0] = at, render
        return self.dog().tick()

    def test_frozen_screen_is_a_dry_run_reboot_with_an_exact_alert(self):
        enroll()
        self.tick(T0, sample(T0 - 2, seq=1))
        self.tick(T0 + 70, sample(T0 + 68, seq=2))
        enr = Enrollment.objects.get()
        self.assertEqual(enr.frozen["code"], frozen.ARMED)
        self.assertEqual(enr.last_decision, "Frozen: checking it again")
        self.tick(T0 + 100, sample(T0 + 98, seq=3))
        action = Action.objects.get(cause=Action.RENDER_FAULT)
        self.assertEqual((action.status, action.mode, action.step), (Action.DRY_RUN, "dry_run", engine.REBOOT))
        self.assertEqual(self.connect.calls, [])
        enr.refresh_from_db()
        self.assertEqual(enr.last_decision, "Would reboot (dry run)")
        self.assertIsNotNone(enr.frozen["hold_until"])
        inc = Incident.objects.get(kind="frozen")
        self.assertEqual(inc.key, f"{B}:{action.pk}")
        self.assertIn(("Screens: Kitchen wall is frozen",
                       "It would be rebooted now, but this test version only records what it would do."), self.sent)
        self.assertTrue(Decision.objects.filter(kind="frozen", evidence__code=frozen.WOULD_REBOOT).exists())
        # Inside the hold: more counting samples do nothing.
        self.tick(T0 + 130, sample(T0 + 128, seq=4))
        self.tick(T0 + 200, sample(T0 + 198, seq=5))
        self.assertEqual(Action.objects.filter(cause=Action.RENDER_FAULT).count(), 1)
        # Back to normal after the hold resolves the incident.
        self.tick(T0 + 400, sample(T0 + 398, seq=1, boot="boot-2", faults=0))
        enr.refresh_from_db()
        self.assertEqual(enr.last_decision, "Back to normal")
        self.assertFalse(Incident.objects.get(kind="frozen").open)

    def test_blind_log_never_acts(self):
        enroll()
        for k in range(10):
            self.tick(T0 + 60 * k, sample(T0 + 60 * k - 1, seq=k + 1, log_ok=False, faults=50))
        self.assertFalse(Action.objects.filter(cause=Action.RENDER_FAULT).exists())
        self.assertEqual(Enrollment.objects.get().frozen.get("armed"), None)

    def test_unlinked_enrollment_is_ignored(self):
        enroll(wallscreen_id="")
        for k in range(5):
            self.tick(T0 + 60 * k, sample(T0 + 60 * k - 1, seq=k + 1))
        self.assertFalse(Action.objects.filter(cause=Action.RENDER_FAULT).exists())

    def test_gave_up_alert_after_the_cap(self):
        enroll()
        for rnd in range(4):  # each round: count, count 70 s later (arms), a newer count (acts)
            base = T0 + rnd * 600
            for k, dt in enumerate((0, 70, 100)):
                self.tick(base + dt, sample(base + dt - 1, seq=100 * rnd + k + 1))
        self.assertEqual(Action.objects.filter(cause=Action.RENDER_FAULT, status=Action.DRY_RUN).count(), 3)
        inc = Incident.objects.get(kind="frozen_gave_up")
        self.assertEqual(inc.title, "Kitchen wall keeps freezing")
        self.assertIn("froze 3 times", inc.message)
        self.assertEqual(Enrollment.objects.get().last_decision, "Keeps freezing: reboots paused")

    def test_engine_save_does_not_undo_a_link_made_mid_loop(self):
        enr = enroll(wallscreen_id="")
        real = service.Watchdog._run_engine

        def engine_then_admin_links(self_, *a, **kw):
            Enrollment.objects.filter(pk=enr.pk).update(wallscreen_id=WS)  # admin clicks Link mid-loop
            return real(self_, *a, **kw)

        with mock.patch.object(service.Watchdog, "_run_engine", engine_then_admin_links):
            self.tick(T0, sample(T0 - 2, seq=1))
        self.assertEqual(Enrollment.objects.get().wallscreen_id, WS)
        self.assertNotIn("wallscreen_id", service.ENGINE_FIELDS)
        self.assertNotIn("frozen", service.ENGINE_FIELDS)


# ---- settings page -----------------------------------------------------------------------

class FrozenViewTests(TestCase):
    def setUp(self):
        self.url = reverse("unifi_screens_settings")
        self.admin = get_user_model().objects.create_user("boss", password="pw", is_staff=True)
        self.client.force_login(self.admin)

    def screens(self, render, extra=()):
        now = time.time()
        service.kv_set("screens", {"at": now, "screens": {
            WS: {"name": "Kitchen wall", "render": render}, **dict(extra)}})

    def picture_of(self, resp):
        import re

        m = re.search(r'data-picture="(\w+)"><span class="us-pic-\w+">(?:<svg.*?</svg>)?([^<]+)</span>',
                      resp.content.decode())
        return m.groups() if m else None

    def test_each_picture_state(self):
        now = time.time()
        cases = (
            (sample(now - 5, stall=40), {}, ("stall", "Not responding")),
            (sample(now - 5, on=False), {}, ("off", "Screen off")),
            (sample(now - 5, log_ok=False), {}, ("unknown", "Unknown")),
            (sample(now - 500), {}, ("unknown", "Unknown")),
            (None, {}, ("none", "Not reported")),
            (sample(now - 5, faults=0), {}, ("ok", "No faults")),
            (sample(now - 5), {}, ("fault", "Faults seen")),
            (sample(now - 5), {"armed": ["boot-1", 2, now - 5], "since": now - 70}, ("frozen", "Frozen")),
        )
        for render, st, want in cases:
            Enrollment.objects.all().delete()
            enroll(frozen=st)
            self.screens(render)
            resp = self.client.get(self.url)
            self.assertEqual(self.picture_of(resp), want, render)

    def test_frozen_while_a_reboot_is_dispatching(self):
        now = time.time()
        enr = enroll()
        self.screens(sample(now - 5, faults=0))
        Action.objects.create(enrollment=enr, mac=B, step=engine.REBOOT, cause=Action.RENDER_FAULT,
                              origin="auto", mode="live", status=Action.DISPATCHING,
                              created_at=_dt(now), updated_at=_dt(now))
        self.assertEqual(self.picture_of(self.client.get(self.url)), ("frozen", "Frozen"))

    def test_unlinked_row_says_so(self):
        enroll(wallscreen_id="")
        self.screens(sample(time.time() - 5))
        resp = self.client.get(self.url)
        self.assertEqual(self.picture_of(resp), ("none", "Not reported"))
        self.assertContains(resp, "Not linked to a wall screen")

    def test_detail_time_is_12_hour(self):
        enroll()
        self.screens(sample(time.time() - 5, faults=0))
        body = self.client.get(self.url).content.decode()
        import re

        self.assertRegex(body, r"Checked \d{1,2}:\d\d (AM|PM|a\.m\.|p\.m\.)")
        self.assertIsNone(re.search(r"Checked \d\d:\d\d<", body))

    def test_dry_run_banner_and_no_setting_lag_line(self):
        resp = self.client.get(self.url)
        self.assertNotContains(resp, "keeps its last setting")
        self.assertFalse(hasattr(frozen, "SETTING_LAG"))
        self.assertContains(resp, "Dry run: this version only records what it would do.")

    def test_link_unlink_and_relink_resets_frozen_state(self):
        enr = enroll(wallscreen_id="", frozen={"armed": ["b", 1, T0], "since": T0})
        self.screens(None, extra={"ws-hall": {"name": "Hall", "render": None}})
        self.client.post(self.url, {"action": "link", "id": enr.pk, "wallscreen_id": WS})
        enr.refresh_from_db()
        self.assertEqual((enr.wallscreen_id, enr.frozen["armed"]), (WS, None))
        self.client.post(self.url, {"action": "link", "id": enr.pk, "wallscreen_id": ""})
        enr.refresh_from_db()
        self.assertEqual(enr.wallscreen_id, "")

    def test_link_refuses_unknown_and_already_linked_screens(self):
        a = enroll()
        b = enroll(mac=OTHER, port_idx=3, wallscreen_id="")
        self.screens(None)
        resp = self.client.post(self.url, {"action": "link", "id": b.pk, "wallscreen_id": WS}, follow=True)
        b.refresh_from_db()
        self.assertEqual(b.wallscreen_id, "")
        self.assertContains(resp, "already linked to")
        resp = self.client.post(self.url, {"action": "link", "id": b.pk, "wallscreen_id": "ws-gone"}, follow=True)
        b.refresh_from_db()
        self.assertEqual(b.wallscreen_id, "")
        self.assertContains(resp, "isn&#x27;t on the hub any more")
        a.refresh_from_db()
        self.assertEqual(a.wallscreen_id, WS)

    def test_enroll_with_a_wall_screen(self):
        service.kv_set("candidates", [{"mac": B, "name": "UC Display", "connect_id": CID, "switch_mac": SW,
                                       "switch_port": 2, "ip": "10.0.0.12"}])
        self.screens(None)
        with mock.patch.object(views, "_console", return_value="192.168.1.1:443"):
            self.client.post(self.url, {"action": "enroll", "mac": B, "wallscreen_id": WS})
        enr = Enrollment.objects.get()
        self.assertEqual(enr.wallscreen_id, WS)
        self.assertEqual(enr.frozen, frozen.new_state())

    def test_selectors_list_hub_screens_by_name(self):
        enroll()
        self.screens(None, extra={"ws-hall": {"name": "Hall", "render": None}})
        resp = self.client.get(self.url)
        self.assertContains(resp, f'<option value="{WS}" selected>Kitchen wall</option>', html=False)
        self.assertContains(resp, '<option value="ws-hall">Hall</option>')


# ---- round 2: SDK boundary, binding, clocks, every gate, one link, "No faults" ------------

def _ver(v):
    m = re.match(r"(\d+)\.(\d+)", v or "")
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


class SdkBoundaryTests(TestCase):
    """The broker reply goes through the installed bdh_sdk, not a fake injected after it."""

    def raw(self, now):
        iso = lambda ts: _dt(ts).isoformat()  # noqa: E731
        r = sample(now - 5, seq=3)
        return {"ready_since": iso(now - 3600), "now": iso(now),
                "clients": [{"ip": "10.0.0.12", "last_seen": iso(now - 5), "age_seconds": 5}],
                "screens": [{"id": WS, "name": "Kitchen wall",
                             "render": {"observed_at": iso(r["observed_at"]), "received_at": iso(r["received_at"]),
                                        "eligible": True, "data": json.loads(json.dumps(r["data"]))}}]}

    def read(self, raw):
        from bdh_sdk import rpc

        broker = mock.Mock()
        broker.call.return_value = raw
        out, info = {}, {}
        with mock.patch.object(rpc, "client", return_value=broker):
            res = service.read_displays(None, out, info)
        broker.call.assert_called_once_with("displays.status")
        return res, out, info

    def test_a_raw_broker_reply_through_the_installed_sdk(self):
        import bdh_sdk

        now = time.time()
        (state, _, beats, _), out, info = self.read(self.raw(now))
        self.assertEqual((state, beats), ("ok", {"10.0.0.12": 5}))
        if info["screens"]:
            self.assertEqual(set(out), {WS})
            self.assertEqual(out[WS]["name"], "Kitchen wall")
            self.assertEqual(frozen.classify(out[WS]["render"], now), frozen.COUNT)
        else:  # an SDK without the pass-through: nothing arrives, and the page must say so (below)
            self.assertEqual(out, {})
        if _ver(getattr(bdh_sdk, "__version__", "")) >= (0, 66):
            self.assertTrue(info["screens"], "bdh-sdk 0.66 and later must pass screens through")
        print(f"\n[sdk-boundary] bdh_sdk {getattr(bdh_sdk, '__version__', '?')}: "
              f"screens {'passed through' if info['screens'] else 'DROPPED (frozen checks shown as off)'}")

    def test_an_old_hub_reads_as_no_screens_and_only_an_old_sdk_is_flagged(self):
        sdk_passes = self.read(self.raw(time.time()))[2]["screens"]
        raw = self.raw(time.time())
        del raw["screens"]  # a hub from before wall-screen samples
        _, out, info = self.read(raw)
        self.assertEqual(out, {})
        self.assertEqual(info["screens"], sdk_passes)


class SdkDropsScreensIsShownTests(TestCase):
    """Whatever SDK is installed, a reply without ``screens`` shows on the page; it never reads as
    "no wall screens"."""

    def tick(self, reply):
        dog = service.Watchdog(clock=lambda: T0, displays=lambda: reply,
                               network=lambda now: (NoNetwork(), "ok", ""),
                               connect=lambda now: (FakeConnect(), "ok", ""))
        with mock.patch("unifi_screens.service.app_setting", settings_with({"enabled": "1"})), \
                mock.patch("unifi_screens.notify.app_setting", settings_with({})), \
                mock.patch.object(notify, "send", return_value=(True, "")):
            return dog.tick()

    def test_missing_screens_key_is_flagged_and_shown(self):
        base = {"ready_since": _dt(T0 - 3600), "now": _dt(T0), "clients": []}
        status = self.tick(dict(base))
        self.assertIs(status["displays"]["screens"], False)
        self.assertEqual(status["displays"]["screens_detail"], service.SCREENS_SDK)
        admin = get_user_model().objects.create_user("boss", password="pw", is_staff=True)
        self.client.force_login(admin)
        self.assertContains(self.client.get(reverse("unifi_screens_settings")), 'data-screens-sdk="missing"')
        status = self.tick(dict(base, screens=[]))
        self.assertIs(status["displays"]["screens"], True)
        self.assertNotIn("screens_detail", status["displays"])
        self.assertNotContains(self.client.get(reverse("unifi_screens_settings")), 'data-screens-sdk="missing"')


class _GateOpen:
    """Open the frozen-reboot gate, so a slip in a check would really call Connect."""

    def open_gate(self):
        p = mock.patch.object(executor, "LIVE_RENDER_REBOOT", True)
        p.start()
        self.addCleanup(p.stop)


class BindingTests(_GateOpen, FrozenExecutorBase):
    def setUp(self):
        super().setUp()
        self.open_gate()

    def assert_cancelled_quietly(self, out, reason):
        self.assertEqual((out.status, out.reason), (Action.CANCELLED, reason))
        self.assertEqual(self.connect.calls, [])

    def test_relinked_before_the_reservation(self):
        enr = enroll()
        for kw in ({"wallscreen_id": "ws-old"}, {"connect_id": "cid-old"},
                   {"wallscreen_id": "ws-old", "connect_id": "cid-old"}):
            out = self.go(enr, **kw)
            self.assert_cancelled_quietly(out, "relinked while queued")
        self.assertEqual(self.reads, [], "a relinked screen is not even re-read")
        self.assertEqual(executor.frozen_used(B, CID, "live", self.now + timedelta(hours=1))[0], 0)

    def test_relinked_during_the_reread(self):
        for change, reason in (({"wallscreen_id": "ws-hall"}, "relinked while queued"),
                               ({"connect_id": "cid-new"}, "relinked while queued"),
                               ({"wallscreen_id": ""}, "no longer linked to a wall screen")):
            Enrollment.objects.all().delete()
            Action.objects.all().delete()
            self.connect.calls.clear()
            enr = enroll()

            def reread(ws, change=change, pk=enr.pk):
                self.reads.append(ws)
                Enrollment.objects.filter(pk=pk).update(**change)  # the admin relinks mid-check
                return sample(T0 + 95, seq=9)  # still counts: only the binding can stop it

            out = self.go(enr, reread=reread, wallscreen_id=WS, connect_id=CID)
            self.assert_cancelled_quietly(out, reason)
            act = Action.objects.get()
            self.assertEqual((act.evidence["wallscreen_id"], act.connect_id), (WS, CID))

    def test_unchanged_link_dispatches_to_the_reserved_ids(self):
        out = self.go(enroll(), wallscreen_id=WS, connect_id=CID)
        self.assertEqual(out.status, Action.DONE)
        self.assertEqual([c[0] for c in self.connect.calls], [CID])
        self.assertEqual(self.reads, [WS])


class FreshnessClockTests(_GateOpen, FrozenExecutorBase):
    def setUp(self):
        super().setUp()
        self.open_gate()
        self.latest = sample(T0 + 20, seq=9)  # 80 s old at the tick (T0 + 100): fresh then

    @staticmethod
    def clock(*times):
        seq = list(times)
        return lambda: seq.pop(0) if len(seq) > 1 else seq[0]

    def test_fresh_at_dispatch_goes_ahead(self):
        out = self.go(enroll(), clock=self.clock(T0 + 100, T0 + 105))
        self.assertEqual(out.status, Action.DONE)

    def test_a_slow_reread_makes_the_sample_stale(self):
        out = self.go(enroll(), clock=lambda: T0 + 115)  # the re-read took 15 s
        self.assertEqual(out.status, Action.CANCELLED)
        self.assertTrue(out.reason.startswith("veto: newest sample is"), out.reason)
        self.assertEqual(self.connect.calls, [])

    def test_sample_expires_between_the_reread_and_dispatch(self):
        out = self.go(enroll(), clock=self.clock(T0 + 100, T0 + 111))
        self.assertEqual((out.status, out.reason), (Action.CANCELLED, "veto: sample expired before dispatch"))
        self.assertTrue(Action.objects.get().evidence["expired_at_dispatch"])
        self.assertEqual(self.connect.calls, [])

    def test_the_tick_start_time_is_never_the_freshness_clock(self):
        out = self.go(enroll(), now=_dt(T0 + 20), clock=lambda: T0 + 200)
        self.assertEqual(out.status, Action.CANCELLED)
        self.assertEqual(self.connect.calls, [])


def _resp(code, body=None, headers=None):
    r = mock.Mock()
    r.status_code = code
    r.headers = headers or {}
    r.text = json.dumps(body if body is not None else {})
    r.json.return_value = body if body is not None else {}
    return r


def _client(warm):
    c = ConnectClient("https://192.0.2.1", "u", "p", "0" * 64)
    if warm:
        c._logged_in, c._csrf = True, "tok"
    return c


class ConnectNoRetryTests(SimpleTestCase):
    def test_a_destructive_call_is_sent_once_and_a_401_is_not_retried(self):
        for warm in (False, True):
            c = _client(warm)
            replies = [] if warm else [_resp(200, {}, {"X-Csrf-Token": "tok"})]
            replies += [_resp(401), AssertionError("retried after a 401")]
            with mock.patch.object(c.session, "request", side_effect=replies) as req, \
                    mock.patch.object(executor, "LIVE_RENDER_REBOOT", True):
                with self.assertRaises(UnifiError) as cm:
                    c.action(CID, "act-reboot", "reboot", step=engine.REBOOT, cause=Action.RENDER_FAULT)
            self.assertEqual(cm.exception.kind, "auth")
            methods = [a.args[0] for a in req.call_args_list]
            self.assertEqual(methods, ["PATCH"] if warm else ["POST", "PATCH"], warm)

    def test_reads_may_log_in_again_once(self):
        c = _client(True)
        with mock.patch.object(c.session, "request",
                               side_effect=[_resp(401), _resp(200, {}), _resp(200, {"data": [cdev()]})]) as req:
            self.assertEqual(len(c.devices()), 1)
        self.assertEqual([a.args[0] for a in req.call_args_list], ["GET", "POST", "GET"])


class _ReadsFakeWritesReal(NoNetwork):
    """Interlock reads pass; the PoE write goes to the real client (whose session must stay unused)."""

    def __init__(self, real):
        self.real = real

    def power_cycle(self, *a):
        return self.real.power_cycle(*a)


class EveryDispatchIsGatedTests(TestCase):
    """Every way a write could leave the app is refused, before any request (login included),
    whatever the session state and whichever switch is flipped."""

    REFUSED = "live actions are disabled in this version"

    def setUp(self):
        self.now = _dt(T0 + 10)

    def clients(self, warm):
        con = _client(warm)
        net = NetworkClient("https://192.0.2.1", "default", "key", "0" * 64)
        for c in (con, net):
            p = mock.patch.object(c.session, "request", side_effect=AssertionError("request sent"))
            p.start()
            self.addCleanup(p.stop)
        return con, net

    def test_ladder_live_requests_are_refused(self):
        for warm in (False, True):
            for gate in ({}, {"LIVE_RENDER_REBOOT": True}):
                con, net = self.clients(warm)
                for step in (engine.RESTORE, engine.REBOOT, engine.POE):
                    Enrollment.objects.all().delete()
                    enr = enroll()
                    with mock.patch.multiple(executor, **gate) if gate else nullcontext():
                        out = executor.execute(enr.pk, step, origin="manual", now=self.now,
                                               network=_ReadsFakeWritesReal(net), connect=con, live=True)
                    self.assertEqual((out.status, out.reason), (Action.REFUSED, self.REFUSED), (warm, gate, step))
                con.session.request.assert_not_called()
                net.session.request.assert_not_called()

    def test_a_queued_action_is_refused_when_the_gate_closes(self):
        enr = enroll()
        con, net = self.clients(False)
        action = Action.objects.create(enrollment=enr, mac=B, step=engine.POE, origin="auto", mode="live",
                                       status=Action.DISPATCHING, created_at=self.now, updated_at=self.now)
        out = executor._dispatch_live(action, enr, engine.POE, self.now, net, con)
        self.assertEqual((out.status, out.reason), (Action.REFUSED, self.REFUSED))
        for warm in (False, True):
            Action.objects.all().delete()
            con, _ = self.clients(warm)

            def close_gate(ws):
                executor.LIVE_RENDER_REBOOT = False  # turned off while this one is queued
                return sample(T0 + 5, seq=9)

            with mock.patch.object(executor, "LIVE_RENDER_REBOOT", True):
                out = executor.execute_frozen(enr.pk, now=self.now, connect=con, connect_devs=[cdev()],
                                              reread=close_gate, clock=lambda: T0 + 10)
            self.assertEqual((out.status, out.reason), (Action.REFUSED, self.REFUSED), warm)
            self.assertEqual(Action.objects.get().mode, "live")
            con.session.request.assert_not_called()

    def test_the_legacy_switch_never_opens_a_frozen_reboot(self):
        enr = enroll()
        for warm in (False, True):
            Action.objects.all().delete()
            con, _ = self.clients(warm)
            with mock.patch.object(executor, "LIVE_ACTIONS_ALLOWED", True):
                out = executor.execute_frozen(enr.pk, now=self.now, connect=con, connect_devs=[cdev()],
                                              reread=lambda ws: sample(T0 + 5, seq=9), clock=lambda: T0 + 10)
                self.assertEqual((out.status, Action.objects.get().mode), (Action.DRY_RUN, "dry_run"))
                with self.assertRaises(LiveActionsDisabled):
                    con.action(CID, "act-reboot", "reboot", step=engine.REBOOT, cause=Action.RENDER_FAULT)
            con.session.request.assert_not_called()

    def test_the_client_checks_the_actual_command(self):
        for warm in (False, True):
            con, net = self.clients(warm)
            with mock.patch.object(executor, "LIVE_RENDER_REBOOT", True):
                for name, step in (("display_off", engine.REBOOT), ("load_website", engine.REBOOT),
                                   ("reboot", engine.POE), ("reboot", engine.RESTORE), ("", engine.REBOOT)):
                    with self.assertRaises(LiveActionsDisabled, msg=(name, step)):
                        con.action(CID, "act-x", name, step=step, cause=Action.RENDER_FAULT)
            with mock.patch.object(executor, "LIVE_ACTIONS_ALLOWED", True):
                for name, step in (("reboot", engine.RESTORE), ("power-cycle", engine.REBOOT), ("display_off", engine.REBOOT)):
                    with self.assertRaises(LiveActionsDisabled, msg=(name, step)):
                        con.action(CID, "act-x", name, step=step, cause=Action.LADDER)
            with self.assertRaises(LiveActionsDisabled):
                net.power_cycle(SW, 2)
            con.session.request.assert_not_called()
            net.session.request.assert_not_called()

    def test_gate_table(self):
        self.assertFalse(executor.live_allowed(engine.REBOOT, Action.RENDER_FAULT, "reboot"))
        with mock.patch.object(executor, "LIVE_RENDER_REBOOT", True):
            self.assertTrue(executor.live_allowed(engine.REBOOT, Action.RENDER_FAULT, "reboot"))
            for cmd in ("display_off", "switch", "launch_app", "power-cycle", "REBOOT", ""):
                self.assertFalse(executor.live_allowed(engine.REBOOT, Action.RENDER_FAULT, cmd), cmd)


class OneLinkPerWallScreenTests(TestCase):
    TAKEN = "just linked to another screen"

    def setUp(self):
        self.url = reverse("unifi_screens_settings")
        self.client.force_login(get_user_model().objects.create_user("boss", password="pw", is_staff=True))
        service.kv_set("screens", {"at": time.time(), "screens": {WS: {"name": "Kitchen wall", "render": None}}})

    def test_the_database_refuses_a_second_link_but_not_many_unlinked(self):
        enroll()
        with self.assertRaises(IntegrityError), transaction.atomic():
            enroll(mac=OTHER, port_idx=3)
        enroll(mac=OTHER, port_idx=3, wallscreen_id="")
        enroll(mac="bb:bb:bb:bb:bb:0a", port_idx=4, wallscreen_id="")
        self.assertEqual(Enrollment.objects.filter(wallscreen_id=WS).count(), 1)

    def racing(self, winner):
        """``_link_problem`` passes, then the other request commits its link before this one saves."""
        real = views._link_problem

        def race(wall, walls, others):
            why = real(wall, walls, others)
            winner()
            return why
        return mock.patch.object(views, "_link_problem", race)

    def test_concurrent_link_the_loser_fails_cleanly(self):
        a = enroll(wallscreen_id="")
        b = enroll(mac=OTHER, port_idx=3, wallscreen_id="")
        with self.racing(lambda: Enrollment.objects.filter(pk=a.pk).update(wallscreen_id=WS)):
            resp = self.client.post(self.url, {"action": "link", "id": b.pk, "wallscreen_id": WS}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.TAKEN)
        self.assertEqual(list(Enrollment.objects.filter(wallscreen_id=WS).values_list("pk", flat=True)), [a.pk])
        b.refresh_from_db()
        self.assertEqual(b.wallscreen_id, "")

    def test_concurrent_enroll_the_loser_fails_cleanly(self):
        service.kv_set("candidates", [{"mac": B, "name": "UC Display", "connect_id": CID, "switch_mac": SW,
                                       "switch_port": 2, "ip": "10.0.0.12"}])
        with self.racing(lambda: enroll(mac=OTHER, port_idx=3)), \
                mock.patch.object(views, "_console", return_value="192.168.1.1:443"):
            resp = self.client.post(self.url, {"action": "enroll", "mac": B, "wallscreen_id": WS}, follow=True)
        self.assertContains(resp, self.TAKEN)
        self.assertFalse(Enrollment.objects.filter(mac=B).exists())
        self.assertEqual(Enrollment.objects.filter(wallscreen_id=WS).count(), 1)


class NoFaultsMeansHealthyTests(SimpleTestCase):
    SAMPLES = (None, sample(T0), sample(T0, faults=0), sample(T0, faults=1), sample(T0, faults=0, log_ok=False),
               sample(T0, log_ok=False), sample(T0, on=False), sample(T0, on=False, faults=0),
               sample(T0, visible=False), sample(T0, visible=None, faults=0), sample(T0, eligible=False),
               sample(T0, eligible=False, faults=0), sample(T0 - 300), sample(T0 - 300, faults=0),
               sample(T0, stall=45), sample(T0, faults=0, stall=45), sample(T0, faults=0, stall=10),
               sample(T0, faults="x"), sample(T0, faults=None), sample(T0, faults=-1))
    STATES = (None, {}, {"since": T0 - 30}, {"armed": ["boot-1", 2, T0], "since": T0 - 60},
              {"hold_until": T0 + 100}, {"gave_up_until": T0 + 3600})

    def test_no_faults_only_ever_means_healthy(self):
        now = T0 + 10
        for r in self.SAMPLES:
            for st in self.STATES:
                for bound in (True, False):
                    for dispatching in (False, True):
                        word, kind, _, _ = frozen.picture(r, st, now, bound=bound, dispatching=dispatching)
                        if word == "No faults" or kind == "ok":
                            self.assertEqual((word, kind), ("No faults", "ok"))
                            self.assertTrue(bound and frozen.classify(r, now) == frozen.HEALTHY,
                                            (r, st, bound, dispatching))

    def test_an_unarmed_screen_with_faults_says_so(self):
        for st in (None, {}, {"since": T0 - 30}):
            word, kind, ts, label = frozen.picture(sample(T0, faults=3), st, T0 + 10)
            self.assertEqual((word, kind, label), ("Faults seen", "fault", "Since"))
        self.assertEqual(frozen.picture(sample(T0, faults=0), None, T0 + 10)[:2], ("No faults", "ok"))


class ScreensPageTextTests(TestCase):
    def setUp(self):
        self.url = reverse("unifi_screens_settings")
        self.client.force_login(get_user_model().objects.create_user("boss", password="pw", is_staff=True))

    def body(self, render, **enr):
        Enrollment.objects.all().delete()
        enroll(**enr)
        service.kv_set("screens", {"at": time.time(), "screens": {WS: {"name": "Kitchen wall", "render": render}}})
        return self.client.get(self.url).content.decode()

    def test_warning_triangle_only_on_frozen_and_not_responding_and_since_times(self):
        now = time.time()
        for render, st, warn in ((sample(now - 5), {"armed": ["boot-1", 2, now - 5], "since": now - 70}, True),
                                 (sample(now - 5, faults=0, stall=45), {}, True),
                                 (sample(now - 5), {}, False),
                                 (sample(now - 5, faults=0), {}, False),
                                 (sample(now - 5, on=False), {}, False)):
            body = self.body(render, frozen=st)
            self.assertEqual('<svg class="us-warn"' in body, warn, render)
            if warn:
                self.assertIn('aria-hidden="true"', body)
                self.assertRegex(body, r'<div class="us-sub">Since \d{1,2}:\d\d (AM|PM)</div>')

    def test_moved_hold_never_prints_none(self):
        # A hold whose new port is unknown must not render "#None" (seen in review shots).
        for mac, port, want in (("aa:aa:aa:aa:aa:07", 11, "Moved to aa:aa:aa:aa:aa:07 #11: held"),
                                ("aa:aa:aa:aa:aa:07", None, "Moved to aa:aa:aa:aa:aa:07: held"),
                                ("", None, "Moved to another switch: held"),
                                ("", 0, "Moved to another switch #0: held")):
            body = self.body(None, topology_hold=True, observed_switch_mac=mac, observed_switch_port=port)
            self.assertIn(want, body)
            self.assertNotIn("None", body.split("Moved to", 1)[1].split("</div>", 1)[0])

    def test_last_decision_time_is_12_hour_hub_time(self):
        body = self.body(None, last_decision="Would reboot (dry run)",
                         last_decision_at=datetime(2026, 12, 7, 11, 49, tzinfo=dt_tz.utc))
        m = re.search(r'Would reboot \(dry run\)<div class="us-sub">([^<]+)</div>', body)
        self.assertIsNotNone(m, "Last decision has its own time line")
        self.assertRegex(m.group(1), r"^\d{1,2}:\d\d (AM|PM)$")
        self.assertNotIn("2026-12-07", body)

    def test_link_button_starts_disabled_and_reads_unlink_when_not_linked(self):
        body = self.body(None)
        self.assertRegex(body, r'value="link" data-saved="ws-kitchen" disabled>Link</button>')
        body = self.body(None, wallscreen_id="")
        self.assertRegex(body, r'value="link" data-saved="" disabled>Unlink</button>')

    def test_status_words_never_promise_a_reboot(self):
        for stage in (frozen.B1, frozen.SETTING_OFF, frozen.LIVE):
            self.assertEqual(frozen.words(frozen.ARMED, stage), "Frozen: checking it again")


# ---- narrow layout and width sweep (headless Chrome) ------------------------------------

def _chrome():
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    o = Options()
    for arg in ("--headless", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
                "--force-device-scale-factor=1"):
        o.add_argument(arg)
    return webdriver.Chrome(options=o)


try:
    from django.contrib.staticfiles.testing import StaticLiveServerTestCase
except ImportError:  # pragma: no cover
    StaticLiveServerTestCase = TestCase


@tag("selenium")
@skipUnless(os.environ.get("BDH_NO_SELENIUM") != "1", "selenium disabled")
class ScreensLayoutSeleniumTest(StaticLiveServerTestCase):
    WIDTHS = (601, 680, 760, 761, 820, 900, 1000, 1040, 1080, 1120, 1180, 1280, 1440, 1680, 1920)

    def setUp(self):
        self.browser = _chrome()
        self.addCleanup(self.browser.quit)
        admin = get_user_model().objects.create_user("boss", password="pw", is_staff=True)
        self.client.force_login(admin)
        now = time.time()
        long = "Upstairs hallway wall screen by the guest bedrooms (north)"
        enroll(name=long, frozen={"armed": ["boot-1", 2, now - 5], "since": now - 70},
               last_decision="Frozen: checking it again", last_decision_at=_dt(now - 30))
        enroll(mac=OTHER, port_idx=3, name="Kitchen", wallscreen_id="ws-hall", topology_hold=True,
               observed_switch_mac="aa:aa:aa:aa:aa:07", observed_switch_port=11,
               last_decision="Would reboot (dry run)", last_decision_at=_dt(now - 600))
        enroll(mac="bb:bb:bb:bb:bb:0a", port_idx=4, name="Garage", wallscreen_id="")
        service.kv_set("screens", {"at": now, "screens": {
            WS: {"name": "Kitchen wall screen next to the pantry door", "render": sample(now - 5)},
            "ws-hall": {"name": "Hall", "render": sample(now - 5, stall=45)}}})
        self.browser.get(self.live_server_url + "/")
        self.browser.add_cookie({"name": "sessionid", "value": self.client.cookies["sessionid"].value, "path": "/"})

    def measure(self, width):
        self.browser.set_window_size(width, 1000)
        self.browser.get(self.live_server_url + reverse("unifi_screens_settings"))
        return self.browser.execute_script("""
            var t = document.querySelector('.us-enr'), w = t.closest('.us-wrap'), card = t.closest('.us-card');
            var vis = function (e) { return getComputedStyle(e).display !== 'none'; };
            var box = function (e) { var b = e.getBoundingClientRect();
                return {l: Math.round(b.left), t: Math.round(b.top), r: Math.round(b.right),
                        b: Math.round(b.bottom), w: Math.round(b.width), h: Math.round(b.height)}; };
            var lines = function (e) { var r = document.createRange(); r.selectNodeContents(e);
                var tops = {}; Array.from(r.getClientRects()).forEach(function (x) { tops[Math.round(x.top)] = 1; });
                return Object.keys(tops).length; };
            var head = t.querySelector('tr.us-head');
            var heads = Array.from(head.querySelectorAll('th')).filter(vis).map(function (e) { return e.textContent.trim(); });
            var rows = Array.from(t.querySelectorAll('tr.us-main')).map(function (tr) {
                var tds = tr.querySelectorAll('td'), td = tr.nextElementSibling.querySelector('td.us-btns');
                return {tr: box(tr), name: box(tr.querySelector('td.us-name')), state: box(tds[2]),
                        pic: box(tr.querySelector('td.us-pic')),
                        macs: Array.from(tr.querySelectorAll('.us-mac')).map(lines),
                        td: box(td), sel: box(td.querySelector('select')),
                        link: box(td.querySelector('button[value="link"]')),
                        recover: box(td.querySelector('button[value="recover"]')),
                        unenroll: box(td.querySelector('button[value="unenroll"]')),
                        reapprove: td.querySelector('button[value="reapprove"]') ? box(td.querySelector('button[value="reapprove"]')) : null,
                        btnLines: Array.from(td.querySelectorAll('.hst-btn')).map(lines),
                        btnH: Array.from(td.querySelectorAll('.hst-btn, select')).map(function (e) { return box(e).h; })};
            });
            return {inner: window.innerWidth, doc: document.documentElement.scrollWidth,
                    wrapScroll: w.scrollWidth, wrapClient: w.clientWidth,
                    cardRight: card.getBoundingClientRect().right, tableRight: t.getBoundingClientRect().right,
                    headVisible: vis(head), heads: heads, rows: rows};
        """)

    def test_width_sweep_nothing_overflows_and_narrow_fold(self):
        for width in self.WIDTHS:
            m = self.measure(width)
            ctx = (width, m)
            self.assertLessEqual(m["doc"], m["inner"], ctx)
            self.assertLessEqual(m["wrapScroll"], m["wrapClient"] + 1, ctx)
            self.assertLessEqual(m["tableRight"], m["cardRight"] + 1, ctx)
            for row in m["rows"]:
                self.assertTrue(all(h >= 48 for h in row["btnH"]), ctx)
                self.assertEqual(set(row["btnLines"]), {1}, ctx)  # no button label wraps
                self.assertEqual(set(row["macs"]), {1}, ctx)  # MAC and IP never break
            # Folded whenever the card can't hold the full table: always at phone widths (<= 760),
            # and next to the settings menu until the card is 840 px wide.
            folded = width <= 760 or m["wrapClient"] < 840
            if width >= 1280:
                self.assertFalse(folded, ctx)
            if not folded:
                self.assertTrue(m["headVisible"], ctx)
                self.assertIn("Last decision", m["heads"], width)
                continue
            self.assertFalse(m["headVisible"], ctx)
            for row in m["rows"]:
                # Line 1: the Screen cell across the row. Line 2: State and Picture side by side.
                self.assertGreaterEqual(row["name"]["w"], row["tr"]["w"] - 2, ctx)
                self.assertEqual(row["state"]["t"], row["pic"]["t"], ctx)
                self.assertGreaterEqual(row["state"]["t"], row["name"]["b"] - 1, ctx)
                self.assertLess(row["state"]["r"], row["pic"]["l"] + 1, ctx)
                # Buttons line 1: the picker filling the row with Link beside it.
                self.assertLessEqual(abs(row["sel"]["t"] - row["link"]["t"]), 2, ctx)
                self.assertGreater(row["sel"]["w"], row["link"]["w"], ctx)
                self.assertGreaterEqual(row["link"]["r"] - row["sel"]["l"], row["td"]["w"] - 40, ctx)
                # Line 2: Recover now and Unenroll sharing the width, below the picker.
                self.assertEqual(row["recover"]["t"], row["unenroll"]["t"], ctx)
                self.assertGreaterEqual(row["recover"]["t"], row["sel"]["b"], ctx)
                right = row["unenroll"]["r"]
                if row["reapprove"]:  # on line 2, or line 3 when there's no room
                    rt = row["reapprove"]["t"]
                    self.assertTrue(rt == row["recover"]["t"] or rt >= row["recover"]["b"], ctx)
                    if rt == row["recover"]["t"]:
                        right = row["reapprove"]["r"]
                self.assertGreaterEqual(right - row["recover"]["l"], row["td"]["w"] - 40, ctx)

    def test_link_button_follows_the_choice(self):
        self.browser.set_window_size(1920, 1080)
        self.browser.get(self.live_server_url + reverse("unifi_screens_settings"))
        state = """
            var f = document.querySelectorAll('.us-enr form.us-link')[arguments[0]];
            var s = f.querySelector('select'), b = f.querySelector('button[value="link"]');
            if (arguments[1] !== null) { s.value = arguments[1]; s.dispatchEvent(new Event('change')); }
            return [b.disabled, b.textContent.trim()];"""
        run = lambda i, v=None: self.browser.execute_script(state, i, v)  # noqa: E731
        rows = {e.name: i for i, e in enumerate(Enrollment.objects.all())}
        linked, unlinked = rows["Kitchen"], rows["Garage"]
        self.assertEqual(run(linked), [True, "Link"])
        self.assertEqual(run(linked, WS), [False, "Link"])
        self.assertEqual(run(linked, ""), [False, "Unlink"])
        self.assertEqual(run(linked, "ws-hall"), [True, "Link"])
        self.assertEqual(run(unlinked), [True, "Unlink"])
        self.assertEqual(run(unlinked, WS), [False, "Link"])
        self.assertEqual(run(unlinked, ""), [True, "Unlink"])

    @skipUnless(os.environ.get("USF_SHOTS"), "screenshots for review only")
    def test_screenshots(self):
        out = os.environ["USF_SHOTS"]
        self.browser.set_window_size(1920, 1080)
        self.browser.get(self.live_server_url + reverse("unifi_screens_settings"))
        self.browser.save_screenshot(os.path.join(out, "top_1920.png"))
        for w, h in ((1920, 1080), (1680, 1050), (1440, 900), (1280, 800), (1000, 900), (390, 844)):
            self.browser.set_window_size(w, h)
            self.browser.get(self.live_server_url + reverse("unifi_screens_settings"))
            card = self.browser.execute_script(
                "var c = document.querySelector('.us-enr').closest('.us-card');"
                "c.scrollIntoView({block: 'start'}); window.scrollBy(0, -80); return c;")
            self.browser.save_screenshot(os.path.join(out, f"screens_{w}.png"))
            card.screenshot(os.path.join(out, f"card_{w}.png"))
