"""NVIDIA module reboot window: next 02:00 Asia/Shanghai, notice, and health gate."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import module_reboot


TZ = ZoneInfo("Asia/Shanghai")


def at(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp()


class SlotMath(unittest.TestCase):
    def test_same_morning_uses_that_0200(self):
        self.assertEqual(module_reboot.format_local(module_reboot.next_slot(at("2026-12-05 01:00"), at("2026-12-05 01:00"))),
                         "2026-12-05 02:00")

    def test_after_0200_waits_for_the_next_one(self):
        self.assertEqual(module_reboot.format_local(module_reboot.next_slot(at("2026-12-05 03:00"), at("2026-12-05 03:00"))),
                         "2026-12-06 02:00")

    def test_lead_skips_a_slot_that_is_too_close(self):
        slot = module_reboot.next_slot(at("2026-12-05 01:50"), at("2026-12-05 01:50"))
        self.assertEqual(module_reboot.format_local(slot), "2026-12-06 02:00")
        self.assertLessEqual(slot, at("2026-12-05 01:50") + module_reboot.WINDOW_S)

    def test_evening_detection_stays_inside_48h(self):
        detected = at("2026-12-05 06:59")
        slot = module_reboot.next_slot(detected, at("2026-12-05 22:30"))
        self.assertEqual(module_reboot.format_local(slot), "2026-12-06 02:00")
        self.assertLessEqual(slot, detected + module_reboot.WINDOW_S)

    def test_closed_window_still_picks_the_next_0200(self):
        slot = module_reboot.next_slot(at("2026-12-05 03:00"), at("2026-12-07 02:30"))
        self.assertEqual(module_reboot.format_local(slot), "2026-12-08 02:00")


class Versions(unittest.TestCase):
    def test_driver_mismatch(self):
        self.assertTrue(module_reboot.versions_differ("580.178.04", "580.196.07"))
        self.assertFalse(module_reboot.versions_differ("580.196.07", "580.196.07"))
        self.assertFalse(module_reboot.versions_differ("", "580.196.07"))

    def test_parse_ignores_ssh_noise(self):
        text = "Warning: permanently added\n" + json.dumps({"running": "580.178.04", "installed": "580.196.07"})
        self.assertEqual(module_reboot.parse_probe_output(text)["installed"], "580.196.07")


class Schedule(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "module_reboots.json")
        self.notes = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_machine_list_skips_placement_alias(self):
        names = module_reboot.machine_nodes()
        self.assertIn("wz8", names)
        self.assertIn("xfusion", names)
        self.assertNotIn("npu", names)

    def test_mismatch_schedules_once_and_notifies(self):
        now = at("2026-12-05 22:30")
        result = module_reboot.tick(
            now, path=self.path,
            observations={"wz8": {"running": "580.178.04", "installed": "580.196.07"}},
            announce=lambda action: self.notes.append(action) or True,
            reboot=lambda node: (_ for _ in ()).throw(AssertionError("no reboot yet")),
            run=lambda command: (True, ""),
        )
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(self.notes[0]["type"], "schedule")
        self.assertIn("wz8", self.notes[0]["label"])
        self.assertEqual(module_reboot.format_local(self.notes[0]["reboot_at"]), "2026-12-06 02:00")
        title, body = module_reboot.message_for(self.notes[0])
        self.assertIn("2026-12-06 02:00", body)
        self.assertIn("580.178.04", body)
        self.assertIn("580.196.07", body)
        again = module_reboot.tick(
            now + 60, path=self.path,
            observations={"wz8": {"running": "580.178.04", "installed": "580.196.07"}},
            announce=lambda action: self.notes.append(action) or True,
            reboot=lambda node: (_ for _ in ()).throw(AssertionError("no reboot yet")),
        )
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(len(module_reboot.public_windows(module_reboot.load(self.path), now + 60)), 1)
        self.assertGreaterEqual(result["announced"], 1)
        self.assertEqual(again["rebooted"], [])

    def test_aligned_module_cancels(self):
        now = at("2026-12-05 22:30")
        module_reboot.tick(
            now, path=self.path,
            observations={"wz8": {"running": "580.178.04", "installed": "580.196.07"}},
            announce=lambda action: True, reboot=lambda node: (True, ""),
        )
        module_reboot.tick(
            now + 60, path=self.path,
            observations={"wz8": {"running": "580.196.07", "installed": "580.196.07"}},
            announce=lambda action: self.notes.append(action) or True,
            reboot=lambda node: (True, ""),
        )
        self.assertEqual(self.notes[0]["type"], "cancel")
        self.assertEqual(module_reboot.load(self.path)["hosts"], {})

    def test_unhealthy_platform_moves_to_the_next_slot(self):
        state = {"hosts": {"xfusion": {
            "detected_at": at("2026-12-05 12:00"),
            "running": "550.1", "installed": "550.2", "label": "xfusion",
            "status": "scheduled", "reboot_at": at("2026-12-06 02:00"),
            "announced_for": at("2026-12-06 02:00"), "slipped": 0, "reboot_issued_at": None,
        }}}
        module_reboot.save(state, self.path)
        reboots = []
        module_reboot.tick(
            at("2026-12-06 02:01"), path=self.path, observations={},
            run=lambda command: (False, "inactive"),
            announce=lambda action: self.notes.append(action) or True,
            reboot=lambda node: reboots.append(node) or (True, ""),
        )
        self.assertEqual(reboots, [])
        row = module_reboot.load(self.path)["hosts"]["xfusion"]
        self.assertEqual(module_reboot.format_local(row["reboot_at"]), "2026-12-07 02:00")
        self.assertEqual(self.notes[-1]["type"], "slip")
        self.assertTrue(self.notes[-1]["problems"])

    def test_missed_window_does_not_reboot_in_the_afternoon(self):
        state = {"hosts": {"wz8": {
            "detected_at": at("2026-12-05 06:00"),
            "running": "1", "installed": "2", "label": "wz8（gpu4090）",
            "status": "scheduled", "reboot_at": at("2026-12-06 02:00"),
            "announced_for": at("2026-12-06 02:00"), "slipped": 0, "reboot_issued_at": None,
        }}}
        module_reboot.save(state, self.path)
        reboots = []
        module_reboot.tick(
            at("2026-12-06 15:00"), path=self.path, observations={},
            run=lambda command: (True, "active\nReady\n{\"BackendState\":\"Running\"}"),
            announce=lambda action: self.notes.append(action) or True,
            reboot=lambda node: reboots.append(node) or (True, ""),
        )
        self.assertEqual(reboots, [])
        self.assertEqual(module_reboot.format_local(module_reboot.load(self.path)["hosts"]["wz8"]["reboot_at"]),
                         "2026-12-07 02:00")

    def test_healthy_slot_reboots_remote_before_local(self):
        now = at("2026-12-06 02:01")
        state = {"hosts": {
            "wz8": {"detected_at": now - 3600, "running": "1", "installed": "2", "label": "wz8（gpu4090）",
                    "status": "scheduled", "reboot_at": now - 60, "announced_for": now - 60,
                    "slipped": 0, "reboot_issued_at": None},
            "xfusion": {"detected_at": now - 3600, "running": "1", "installed": "2", "label": "xfusion",
                        "status": "scheduled", "reboot_at": now - 60, "announced_for": now - 60,
                        "slipped": 0, "reboot_issued_at": None},
        }}
        module_reboot.save(state, self.path)
        order = []

        def healthy(command):
            if "kubectl" in command:
                return True, "wz8 Ready control-plane\nxfusion Ready <none>\n"
            if "tailscale" in command:
                return True, '{"BackendState":"Running"}'
            if "health" in command:
                return True, '{"health":"ok"}'
            if "frps" in command:
                return False, "disabled"
            return True, "active"

        module_reboot.tick(
            now, path=self.path, observations={},
            run=healthy, announce=lambda action: True,
            reboot=lambda node: order.append(node) or (True, "ok"),
        )
        self.assertEqual(order, ["xfusion", "wz8"])
        saved = module_reboot.load(self.path)["hosts"]
        self.assertEqual(saved["wz8"]["status"], "rebooting")
        self.assertEqual(saved["xfusion"]["status"], "rebooting")


if __name__ == "__main__":
    unittest.main()
