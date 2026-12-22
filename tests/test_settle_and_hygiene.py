"""Tests for the settle gate (agent pre-plan wait) and the guest hygiene sweep.

Both exist because of the same 2026-12-21 failure on the mac-gui Tart VM: the loop
clicked the TextEdit Dock icon, the app was still launching, the run typed anyway,
and the text landed in a *restored* unsaved document that macOS had autosaved.
"""
from __future__ import annotations

import io
import os
import unittest
from unittest import mock

from PIL import Image

from ghosthands import agent as agent_mod
from ghosthands.agent import Agent
from ghosthands.config import Config
from ghosthands import guest_hygiene
from ghosthands.guest_hygiene import build_script, run as hygiene_run


class _FakeEyes:
    """Serves a scripted list of solid-grey frames; the last one repeats forever."""

    def __init__(self, greys):
        self.greys = list(greys)
        self.calls = 0

    def capture(self, timeout=20.0):
        i = min(self.calls, len(self.greys) - 1)
        self.calls += 1
        img = Image.new("L", (64, 36), self.greys[i])
        p = "/tmp/gh_settle_test_%d.png" % os.getpid()
        img.save(p)
        return p

    def dims(self, path=None):
        return (1920, 1080)


class _NoopGrounder:
    def locate(self, frame, desc, dims):
        return 10, 20, (0.5, 0.5), {}


class _Recorder:
    def __init__(self):
        self.calls = []

    def move(self, *a):
        self.calls.append(("move",) + a)

    def click(self, *a):
        self.calls.append(("click",))

    def type(self, *a):
        self.calls.append(("type",) + a)

    def key(self, *a):
        self.calls.append(("key",) + a)


def _agent(eyes, hands=None, settle=True, settle_eyes=None):
    a = Agent(planner=None, grounder=_NoopGrounder(), hands=hands or _Recorder(),
              eyes=eyes, run_dir="/tmp/gh_settle_test_run", settle=settle,
              settle_eyes=settle_eyes)
    agent_mod.Config.settle_interval = 0.01
    agent_mod.Config.settle_min_s = 0.0
    agent_mod.Config.settle_stable = 2
    return a


class SettleGateTests(unittest.TestCase):
    def test_waits_for_a_changing_screen_to_stop_changing(self):
        # Frames 0..2 differ (an app launching), then it goes still.
        eyes = _FakeEyes([0, 60, 120, 200, 200, 200, 200])
        a = _agent(eyes)
        self.assertTrue(a._wait_settled("after click", max_s=5.0))
        # It must have needed more than one frame: the first two differ.
        self.assertGreaterEqual(eyes.calls, 2)

    def test_returns_false_when_the_screen_never_settles(self):
        class Flapping(_FakeEyes):
            def capture(self, timeout=20.0):
                self.calls += 1
                img = Image.new("L", (64, 36), (self.calls * 40) % 256)
                p = "/tmp/gh_settle_flap_%d.png" % os.getpid()
                img.save(p)
                return p
        a = _agent(Flapping([0]))
        self.assertFalse(a._wait_settled("never", max_s=0.15))

    def test_disabled_gate_does_not_capture(self):
        eyes = _FakeEyes([0, 0, 0])
        a = _agent(eyes, settle=False)
        self.assertFalse(a._wait_settled("after click"))
        self.assertEqual(eyes.calls, 0)

    def test_gate_disables_itself_when_frames_are_unavailable(self):
        class Blind(_FakeEyes):
            def capture(self, timeout=20.0):
                raise RuntimeError("no fresh frame")
        a = _agent(Blind([0]))
        self.assertFalse(a._wait_settled("after click", max_s=1.0))
        self.assertTrue(a._settle_disabled)
        # Second call short-circuits: no more attempts, no exception.
        self.assertFalse(a._wait_settled("after click", max_s=1.0))

    def test_click_action_waits_before_the_next_plan(self):
        eyes = _FakeEyes([0, 80, 160, 160, 160, 160])
        hands = _Recorder()
        a = _agent(eyes, hands=hands)
        a._execute({"action": "click", "target": "the TextEdit icon in the Dock"}, (1920, 1080), "f")
        self.assertIn(("click",), hands.calls)
        # The settle gate ran: it grabbed frames after the click.
        self.assertGreaterEqual(eyes.calls, 2)
        with open(os.path.join("/tmp/gh_settle_test_run", "log.jsonl")) as f:
            kinds = [line for line in f if '"settle"' in line]
        self.assertTrue(kinds, "settle event not logged")

    def test_type_action_does_not_settle(self):
        eyes = _FakeEyes([0, 0])
        a = _agent(eyes, hands=_Recorder())
        a._execute({"action": "type", "text": "hello"}, (1920, 1080), "f")
        self.assertEqual(eyes.calls, 0)  # typing must not wait on the screen


class GuestHygieneTests(unittest.TestCase):
    def test_script_clears_the_textedit_autosave_document(self):
        s = build_script()
        self.assertIn("Autosave Information/Unsaved TextEdit Document.rtf", s)
        self.assertIn("pkill -x", s)

    def test_script_stops_the_app_before_removing_its_autosave(self):
        s = build_script()
        self.assertLess(s.index("pkill -x"), s.index("Unsaved TextEdit Document.rtf"))

    def test_script_never_waits_on_a_save_sheet(self):
        # `osascript ... quit` blocks forever on an app with an unsaved document.
        # The sweep must use signals, not a graceful quit.
        s = build_script()
        self.assertNotIn("quit app", s)
        self.assertNotIn("saving no", s)
        self.assertIn("pkill -9 -x", s)

    def test_dry_run_never_touches_the_guest(self):
        called = []
        res = hygiene_run(runner=lambda *a, **k: called.append(a), apply=False)
        self.assertFalse(res["applied"])
        self.assertEqual(called, [])
        self.assertIn("Unsaved TextEdit Document.rtf", res["script"])

    def test_apply_sends_the_script_to_the_guest(self):
        class P:
            returncode = 0
            stdout = "hygiene: stopped TextEdit\nhygiene: TextEdit stopped"
            stderr = ""

        seen = {}

        def runner(cmd, **kw):
            seen["cmd"] = cmd
            seen["kw"] = kw
            return P()

        res = hygiene_run(apply=True, host="10.0.0.5", user="tester", runner=runner)
        self.assertTrue(res["applied"])
        self.assertEqual(res["returncode"], 0)
        self.assertIn("tester@10.0.0.5", seen["cmd"])
        self.assertIn("sh -s", " ".join(seen["cmd"]))
        self.assertIn("Unsaved TextEdit Document.rtf", seen["kw"]["input"])
        self.assertIn("TextEdit stopped", res["stdout"])

    def test_apply_can_feed_the_script_over_stdin(self):
        class P:
            returncode = 3
            stdout = ""
            stderr = "boom"

        seen = {}
        res = hygiene_run(apply=True, passthrough=True,
                          runner=lambda cmd, **kw: (seen.update(cmd=cmd, kw=kw), P())[1])
        self.assertEqual(res["returncode"], 3)
        self.assertEqual(res["stderr"], "boom")
        self.assertIn("sh -s", " ".join(seen["cmd"]))
        self.assertIn("Unsaved TextEdit Document.rtf", seen["kw"]["input"])

    def test_safari_can_be_left_alone(self):
        self.assertNotIn("Safari", build_script(close_safari=False))

    def test_guest_target_defaults_come_from_config_env(self):
        with mock.patch.dict(os.environ, {"GH_GUEST_SSH_USER": "eric", "GH_GUEST_SSH_HOST": "1.2.3.4"}):
            self.assertEqual(guest_hygiene.guest_target(), "eric@1.2.3.4")


if __name__ == "__main__":
    unittest.main()
