"""Offline tests for the safety gate: risky()/describe() tables, the
run_task confirm hook, the voice _ConfirmBridge, and YES/NO normalization.

Run: uv run python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "agent"))

import main as agent_main  # noqa: E402
import safety  # noqa: E402
import tui as agent_tui  # noqa: E402


def bash(cmd):
    return safety.risky("bash", {"command": cmd})


class RiskyTest(unittest.TestCase):
    def test_root_and_destructive(self):
        self.assertEqual(bash("sudo apt install vim"), "sudo (runs as root)")
        self.assertEqual(bash("su -"), "su (runs as root)")
        self.assertEqual(bash("rm -rf /tmp/x"), "rm (destructive)")
        self.assertEqual(bash("pkill -f chrome"), "pkill (destructive)")
        self.assertEqual(bash("dd if=x of=/dev/sdb"), "dd (destructive)")
        self.assertEqual(bash("mkfs.ext4 /dev/sdb"), "mkfs (formats a disk)")

    def test_git_force_push(self):
        self.assertEqual(
            bash("git push --force origin main"),
            "git push --force (rewrites remote history)",
        )
        self.assertEqual(bash("git push -f"), "git push --force (rewrites remote history)")
        self.assertIsNone(bash("git push --force-with-lease origin main"))
        self.assertIsNone(bash("git push origin main"))

    def test_uninstallers(self):
        self.assertEqual(bash("apt remove foo"), "apt (uninstalls packages)")
        self.assertEqual(bash("apt-get purge foo"), "apt-get (uninstalls packages)")
        self.assertEqual(bash("apt autoremove"), "apt (uninstalls packages)")
        self.assertEqual(bash("dnf remove foo"), "dnf (uninstalls packages)")
        self.assertEqual(bash("pacman -Rns foo"), "pacman (uninstalls packages)")
        self.assertEqual(bash("snap remove foo"), "snap (uninstalls packages)")
        self.assertEqual(bash("flatpak uninstall foo"), "flatpak (uninstalls packages)")

    def test_settings_services_permissions_devices(self):
        self.assertEqual(bash("gsettings set org.gnome.x y"), "changes system settings")
        self.assertEqual(bash("dconf write /a/b"), "changes system settings")
        self.assertEqual(bash("systemctl stop foo"), "systemctl stop")
        self.assertEqual(bash("systemctl disable foo"), "systemctl disable")
        self.assertEqual(bash("chmod -R 777 /tmp"), "chmod -R (recursive permissions)")
        self.assertEqual(bash("chown -R u:g /tmp"), "chown -R (recursive permissions)")
        self.assertEqual(bash("cat img > /dev/sda"), "cat (writes to a raw disk device)")
        self.assertEqual(bash("echo x >> /dev/sda"), "redirects output to a raw disk device")
        self.assertEqual(bash("cp /dev/zero /dev/sda"), "cp (writes to a raw disk device)")
        # Read-only device listings must pass — a gate that cries wolf on
        # harmless reads trains reflexive approvals.
        self.assertIsNone(bash("lsblk /dev/nvme0n1"))
        self.assertIsNone(bash("smartctl -a /dev/sda"))
        # fdisk stays gated wholesale: the static classifier does not
        # distinguish list mode from interactive partition editing.
        self.assertEqual(bash("fdisk -l /dev/sda"), "fdisk (destructive)")

    def test_benign_commands_are_none(self):
        self.assertIsNone(bash("ls -la"))
        self.assertIsNone(bash("gsettings get org.gnome.x"))
        self.assertIsNone(bash("chmod 644 file"))
        self.assertIsNone(bash("systemctl status foo"))
        self.assertIsNone(bash("echo hi"))
        self.assertIsNone(bash(""))

    def test_unparsable_command(self):
        self.assertEqual(bash('echo "unclosed'), "command could not be parsed for review")

    def test_non_bash_rules_and_ungated_tools(self):
        self.assertEqual(
            safety.risky("see", {"action": "click-xy", "x": 3, "y": 4}),
            "click on screen (acts blindly on pixels)",
        )
        self.assertEqual(
            safety.risky("windows", {"action": "close", "id": 7}),
            "closing a window (may lose unsaved work)",
        )
        for name, args in [
            ("browser", {"action": "click", "ref": "@e1"}),
            ("ui", {"action": "click", "ref": "@e1"}),
            ("see", {"action": "screenshot"}),
            ("windows", {"action": "list"}),
            ("windows", {"action": "focus", "id": 7}),
            ("bash", {}),
        ]:
            self.assertIsNone(safety.risky(name, args), (name, args))


class DescribeTest(unittest.TestCase):
    def test_bash_capped_at_120(self):
        self.assertEqual(len(safety.describe("bash", {"command": "echo " + "x" * 300})), 120)
        self.assertEqual(safety.describe("bash", {"command": "ls -la"}), "ls -la")

    def test_click_and_close(self):
        self.assertEqual(
            safety.describe("see", {"action": "click-xy", "x": 10, "y": 20}),
            "click at (10, 20)",
        )
        self.assertEqual(
            safety.describe("windows", {"action": "close", "id": 5}), "close window 5"
        )
        self.assertEqual(
            safety.describe("windows", {"action": "close", "match": "Editor"}),
            "close window Editor",
        )

    def test_fallback_capped(self):
        out = safety.describe("browser", {"action": "eval", "script": "j" * 200})
        self.assertEqual(len(out), 120)
        self.assertTrue(out.startswith("browser {"))


class FakeConfirmClient:
    last_latency = 0.01

    def __init__(self):
        self.turns = 0

    def chat(self, messages, tools):
        self.turns += 1
        if self.turns == 1:
            return {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": '{"command": "rm -rf /tmp/x"}',
                        },
                    }
                ],
            }
        return {"role": "assistant", "content": "all done", "tool_calls": []}


def _messages():
    return [{"role": "system", "content": "s"}, {"role": "user", "content": "go"}]


class RunTaskConfirmTest(unittest.TestCase):
    def test_decline_never_dispatches_and_reports_user_declined(self):
        messages = _messages()
        with mock.patch.object(agent_main.tools, "dispatch") as dispatch:
            final = agent_main.run_task(
                FakeConfirmClient(), messages, [], lambda record: None,
                lambda kind, text: None, confirm=lambda name, args: False,
            )
        self.assertEqual(final, "all done")
        dispatch.assert_not_called()
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        payload = json.loads(tool_msgs[0]["content"])
        self.assertEqual(payload["error"]["code"], "user_declined")
        self.assertEqual(payload["error"]["hint"], "rm -rf /tmp/x")

    def test_approve_dispatches_normally(self):
        messages = _messages()
        with mock.patch.object(
            agent_main.tools, "dispatch",
            return_value={"ok": True, "data": {"exit_code": 0}},
        ) as dispatch:
            final = agent_main.run_task(
                FakeConfirmClient(), messages, [], lambda record: None,
                lambda kind, text: None, confirm=lambda name, args: True,
            )
        self.assertEqual(final, "all done")
        dispatch.assert_called_once_with("bash", {"command": "rm -rf /tmp/x"})


class AnswerSetsTest(unittest.TestCase):
    def test_normalization_matches_tui_phrase_semantics(self):
        # The voice bridge compares _phrase(text) against these sets, so _norm
        # must agree with the TUI's transcript normalization.
        self.assertEqual(safety._norm("Do it."), agent_tui._phrase("Do it."))
        self.assertEqual(safety._norm("Never Mind!!"), "never mind")

    def test_yes_and_no_members(self):
        self.assertIn(safety._norm("Do it."), safety.YES)
        self.assertIn(safety._norm("OK!"), safety.YES)
        self.assertIn(safety._norm("nope"), safety.NO)
        self.assertIn(safety._norm("Never mind."), safety.NO)
        self.assertNotIn(safety._norm("open the browser"), safety.YES)
        self.assertNotIn(safety._norm("open the browser"), safety.NO)


class ConfirmBridgeTest(unittest.TestCase):
    def _wait_for_request(self, bridge, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            request = bridge.poll()
            if request is not None:
                return request
            time.sleep(0.01)
        return None

    def test_request_answer_round_trip(self):
        bridge = agent_tui._ConfirmBridge()
        results = []
        worker = threading.Thread(
            target=lambda: results.append(bridge.confirm("bash", {"command": "rm -rf /tmp/x"})),
            daemon=True,
        )
        worker.start()
        request = self._wait_for_request(bridge)
        self.assertIsNotNone(request)
        self.assertEqual(request[0], "rm (destructive)")
        self.assertEqual(request[1], "rm -rf /tmp/x")
        self.assertIsNotNone(bridge.active)
        bridge.answer(True)
        worker.join(timeout=2)
        self.assertEqual(results, [True])
        self.assertIsNone(bridge.active)

    def test_cancel_declines_pending_confirm(self):
        bridge = agent_tui._ConfirmBridge()
        cancel = threading.Event()
        bridge.cancel = cancel
        results = []
        worker = threading.Thread(
            target=lambda: results.append(bridge.confirm("bash", {"command": "rm x"})),
            daemon=True,
        )
        worker.start()
        self.assertIsNotNone(self._wait_for_request(bridge))
        cancel.set()
        worker.join(timeout=2)
        self.assertEqual(results, [False])


class TypedConfirmTest(unittest.TestCase):
    def test_benign_call_auto_approved_without_reading_stdin(self):
        with mock.patch.object(sys, "stdin") as stdin:
            self.assertTrue(agent_tui.typed_confirm("bash", {"command": "ls -la"}))
        stdin.readline.assert_not_called()


if __name__ == "__main__":
    unittest.main()
