import unittest
from unittest.mock import patch

import deploys
import maintenance_actions
from maintenance_actions import ActionError


class RollbackSafetyTests(unittest.TestCase):
    def setUp(self):
        self.dep = {"id": "d1", "name": "app", "last_good_ref": "a" * 40}

    def test_reset_failure_does_not_restart_or_update(self):
        with patch("deploys._exec", return_value=(1, "", "reset broke")), \
                patch("deploys._supctl") as restart, patch("deploys.update") as update, \
                patch("deploys._write_file") as write:
            ok, msg = deploys._rollback("g", self.dep, {})
        self.assertFalse(ok)
        self.assertIn("reset 失败", msg)
        restart.assert_not_called()
        update.assert_not_called()
        write.assert_not_called()

    def test_invalid_ref_rejected_before_command(self):
        for ref in ("", "abc", "a" * 39, "a" * 41, "HEAD", "a" * 40 + ";id", "g" * 40):
            with self.subTest(ref=ref), patch("deploys._exec") as run:
                ok, msg = deploys._rollback("g", dict(self.dep, last_good_ref=ref), {})
            self.assertFalse(ok)
            self.assertIn("commit hash", msg)
            run.assert_not_called()

    def test_restart_failure_returns_false(self):
        with patch("deploys._exec", return_value=(0, "", "")), \
                patch("deploys._supctl", return_value=(1, "", "supervisor broke")), \
                patch("deploys.update") as update, patch("deploys._write_file") as write:
            ok, msg = deploys._rollback("g", self.dep, {})
        self.assertFalse(ok)
        self.assertIn("restart 失败", msg)
        update.assert_not_called()
        write.assert_not_called()

    def test_success_preserves_message(self):
        with patch("deploys._exec", return_value=(0, "", "")) as run, \
                patch("deploys._supctl", return_value=(0, "", "")), \
                patch("deploys.update") as update, patch("deploys._write_file") as write, \
                patch("deploys._deploy_json_str", return_value="{}"):
            ok, msg = deploys._rollback("g", self.dep, {})
        self.assertTrue(ok)
        self.assertEqual(msg, "已回滚到 " + "a" * 12)
        self.assertIn("reset --hard -q " + "a" * 40, run.call_args.args[1])
        update.assert_called_once_with("g", "d1", last_ref="a" * 40)
        write.assert_called_once()

    def test_deploy_json_write_failure_is_not_success(self):
        with patch("deploys._exec", return_value=(0, "", "")), \
                patch("deploys._supctl", return_value=(0, "", "")), \
                patch("deploys.update"), patch("deploys._write_file", side_effect=OSError("disk full")):
            ok, msg = deploys._rollback("g", self.dep, {})
        self.assertFalse(ok)
        self.assertIn("状态写入失败", msg)

    def test_rollback_action_delegates_safe_primitive(self):
        with patch("maintenance_actions.deploys.get", return_value=self.dep), \
                patch("maintenance_actions.deploys._build_env", return_value={}), \
                patch("maintenance_actions.deploys._rollback", return_value=(True, "已回滚到 aaaaaaaaaaaa")) as rollback, \
                patch("maintenance_actions.deploys._health_probe", return_value=True):
            self.assertEqual(maintenance_actions.rollback_deployment("g", "d1"), (True, "已回滚到 aaaaaaaaaaaa"))
        rollback.assert_called_once_with("g", self.dep, {})

    def test_rollback_action_health_failure_is_explicit_without_retry(self):
        with patch("maintenance_actions.deploys.get", return_value=self.dep), \
                patch("maintenance_actions.deploys._build_env", return_value={}), \
                patch("maintenance_actions.deploys._rollback", return_value=(True, "已回滚到 aaaaaaaaaaaa")) as rollback, \
                patch("maintenance_actions.deploys._health_probe", return_value=False):
            with self.assertRaisesRegex(ActionError, "health verification failed"):
                maintenance_actions.rollback_deployment("g", "d1")
        rollback.assert_called_once()


if __name__ == "__main__":
    unittest.main()
