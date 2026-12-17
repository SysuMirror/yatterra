"""Tests for ops/interconnect asset scripts: templates, parsers, dry-run, locks, rollback."""
import fcntl
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
sys.path.insert(0, str(ROOT))


def load_script(name):
    spec = importlib.util.spec_from_file_location(
        "ops_assets_" + name, REPO / "scripts" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_runner(handler=None):
    """Return (runner, calls) compatible with all scripts' runner call forms."""
    calls = []

    def runner(cmd, input_text=None, check=True, env=None, cwd=None):
        cmd = list(cmd)
        calls.append(cmd)
        rc, out, err = handler(cmd) if handler else (0, "", "")
        if check and rc != 0:
            raise RuntimeError("command failed (%d): %s\n%s" % (
                rc, " ".join(cmd), err))
        return subprocess.CompletedProcess(cmd, rc, out, err)

    return runner, calls


class DeployRolesAssetsTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("deploy_roles")

    def test_all_templates_render_with_example_config(self):
        cfg = self.mod.load_config(
            REPO, str(REPO / "deploy/distributed/config.example.json"))
        rendered = self.mod.render_all_templates(REPO, cfg)
        for required in (
            "yatterra-billing-settle.service",
            "yatterra-egip.service",
            "yatterra-fleet-sampler.service",
            "yatterra-maintenance.service",
            "yatterra-web.service",
            "yatterra-fleet-sampler.service.d/mysql.conf",
            "yatterra-maintenance.service.d/probes.conf",
            "mihomo-guard.service.d/10-selector.conf",
        ):
            self.assertIn(required, rendered, required)
        for rel, text in rendered.items():
            self.assertIsNone(self.mod.PLACEHOLDER_RE.search(text), rel)
        self.assertIn("--interval 3600",
                      rendered["yatterra-billing-settle.service"])
        self.assertIn("ipip_link.py --config /etc/yatterra/interconnect.json "
                      "--role node-a --apply",
                      rendered["yatterra-egip.service"])
        self.assertIn("YATTERRA_MAINTENANCE_PROBES=",
                      rendered["yatterra-maintenance.service.d/probes.conf"])
        self.assertIn("qdrant.platform-infra.svc.cluster.local",
                      rendered["yatterra-maintenance.service.d/probes.conf"])
        self.assertIn("MIHOMO_SELECTOR=SELECTOR_GROUP_NAME",
                      rendered["mihomo-guard.service.d/10-selector.conf"])
        self.assertIn("EnvironmentFile=/opt/yatterra/.runtime-fleet.env",
                      rendered["yatterra-fleet-sampler.service.d/mysql.conf"])

    def test_missing_config_strict_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            with self.assertRaises(RuntimeError):
                self.mod.load_config(repo)
            cfg_dir = repo / "deploy" / "distributed"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.json").write_text(
                json.dumps({"root": "/srv/yatterra"}), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                self.mod.load_config(repo, str(repo / "nope.json"))
            with mock.patch.dict(os.environ,
                                 {"YATTERRA_DEPLOY_CONFIG": str(repo / "missing")}):
                with self.assertRaises(RuntimeError):
                    self.mod.load_config(repo)
            (cfg_dir / "config.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                self.mod.load_config(repo)

    def test_install_only_configured_units_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            unit_dir = base / "units"
            rendered_dir = base / "rendered"
            cfg = {
                "root": str(base / "root"),
                "python": "/usr/bin/python3",
                "nginx": str(base / "no-nginx"),
                "rendered_dir": str(rendered_dir),
                "router": {"listen": "127.0.0.1:18090",
                           "pid_file": str(base / "router.pid"),
                           "log_dir": str(base / "logs")},
                "units": ["yatterra-billing-settle.service",
                          "yatterra-maintenance.service.d/probes.conf"],
                "extra_units": ["yatterra-fleet-sampler.service"],
                "_path": str(base / "config.json"),
            }
            unit_dir.mkdir()
            (unit_dir / "yatterra-billing-settle.service").write_text(
                "old-content\n", encoding="utf-8")
            runner, calls = make_runner()
            with mock.patch.object(self.mod.os, "geteuid", return_value=0), \
                 mock.patch.object(self.mod, "run", runner):
                self.mod.install(REPO, unit_dir, cfg)
            for name in self.mod.UNIT_NAMES:
                self.assertTrue((unit_dir / name).is_file(), name)
            self.assertTrue((unit_dir / "yatterra-billing-settle.service").is_file())
            self.assertTrue((unit_dir / "yatterra-fleet-sampler.service").is_file())
            self.assertTrue(
                (unit_dir / "yatterra-maintenance.service.d/probes.conf").is_file())
            self.assertFalse((unit_dir / "yatterra-egip.service").exists())
            self.assertFalse((unit_dir / "yatterra-web.service").exists())
            self.assertNotIn("old-content",
                             (unit_dir / "yatterra-billing-settle.service").read_text())
            backups = list(unit_dir.glob(".yatterra-backups/*/yatterra-billing-settle.service"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(), "old-content\n")
            self.assertIn(["systemctl", "daemon-reload"], calls)
            for cmd in calls:
                self.assertNotIn("start", cmd)
                self.assertNotIn("enable", cmd)
            self.assertTrue((rendered_dir / "router.conf").is_file())
            self.assertIn("listen 127.0.0.1:18090;",
                          (rendered_dir / "router.conf").read_text())

    def test_activate_failure_restores_legacy_and_stops_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"root": tmp, "nginx": "/nonexistent-nginx",
                   "rendered_dir": str(Path(tmp) / "rendered"),
                   "router": {"listen": "127.0.0.1:18090"}}
            calls = []
            state = {"legacy_stopped": False}

            def fake_run(args, check=True):
                calls.append(args)
                if args[:2] == ["systemctl", "is-active"]:
                    if args[2] == "yatterra-web":
                        return subprocess.CompletedProcess(
                            args, 0,
                            "inactive\n" if state["legacy_stopped"] else "active\n",
                            "")
                    return subprocess.CompletedProcess(args, 0, "active\n", "")
                if args[:3] == ["systemctl", "stop", "yatterra-web"]:
                    state["legacy_stopped"] = True
                return subprocess.CompletedProcess(args, 0, "", "")

            with mock.patch.object(self.mod, "install"), \
                 mock.patch.object(self.mod, "ensure_shared_secret"), \
                 mock.patch.object(self.mod, "run", fake_run), \
                 mock.patch.object(self.mod, "wait_health",
                                   side_effect=RuntimeError("health timeout")):
                with self.assertRaises(RuntimeError) as ctx:
                    self.mod.activate(REPO, Path(tmp) / "units", cfg)
            self.assertIn("rolled back", str(ctx.exception))
            for unit in self.mod.ROLE_UNITS:
                self.assertIn(["systemctl", "stop", unit], calls)
                self.assertIn(["systemctl", "disable", unit], calls)
            self.assertIn(["systemctl", "enable", "--now", "yatterra-web"], calls)

    def test_unresolved_placeholder_rejected(self):
        with self.assertRaises(RuntimeError):
            self.mod.render_text("ExecStart=@UNKNOWN_TOKEN@", {})


class RelayDnsSyncTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("relay_dns_sync")

    def test_parsers_and_mapping_chain(self):
        sdpy = (
            "# module=a\nkind=subdomain\n"
            "server_name app.example.com alias.example.com;\n"
            "proxy_pass https://host.docker.internal:23001;\n"
            "# module=b\nkind=subdomain\n"
            "server_name skip.example.com;\n"
            "proxy_pass https://host.docker.internal:23002;\n")
        sub = self.mod.parse_subdomains(sdpy, "example.com")
        self.assertEqual(sub, {"app.example.com": 23001,
                               "alias.example.com": 23001,
                               "skip.example.com": 23002})
        host = ("server {\n listen 23001 ssl http2;\n"
                " proxy_pass http://127.0.0.1:13001;\n}\n")
        self.assertEqual(self.mod.parse_host_nginx(host), {23001: 13001})
        frpc = (
            '[[proxies]]\nname = "a"\nremotePort = 13001\nlocalPort = 32001\n'
            '# [[proxies]]\n# remotePort = 13009\n# localPort = 32009\n')
        self.assertEqual(self.mod.parse_frpc(frpc), {13001: 32001})
        np = json.dumps({"items": [{"spec": {"ports": [
            {"nodePort": 32001}, {"port": 80}]}}]})
        self.assertEqual(self.mod.parse_nodeports_json(np), {32001})
        mapping, skipped = self.mod.build_mapping(
            sub, {23001: 13001}, {13001: 32001}, {32001})
        self.assertEqual(mapping, {"app.example.com": 32001,
                                   "alias.example.com": 32001})
        self.assertEqual([s["host"] for s in skipped], ["skip.example.com"])

    def test_render_nginx_coredns_and_frpc_security(self):
        cfg = self.mod.load_config(REPO / "deploy/interconnect/config.example.json")
        template = (REPO / "deploy/interconnect/nginx-internal.conf.template").read_text()
        conf = self.mod.render_nginx_conf(
            cfg["relay_dns"], cfg["site"], {"app.example.com": 32001}, template)
        self.assertIsNone(self.mod.PLACEHOLDER_RE.search(conf))
        self.assertIn("listen 192.0.2.10:443 ssl http2;", conf)
        self.assertIn("server_name app.example.com;", conf)
        self.assertIn("proxy_pass http://127.0.0.1:32001;", conf)
        self.assertIn("map $http_upgrade $yatterra_internal_upgrade", conf)
        self.assertIn("Connection $yatterra_internal_upgrade;", conf)
        coredns = self.mod.render_coredns_override(
            cfg["site"], cfg["relay_dns"], {"app.example.com": 32001})
        self.assertIn("template IN example.com {", coredns)
        self.assertIn("answer \"{{ .Name }} 60 IN A 192.0.2.10\"", coredns)
        self.assertEqual(self.mod.render_coredns_override(
            cfg["site"], cfg["relay_dns"], {}), "")

        ftemplate = (REPO / "deploy/interconnect/frpc.toml.template").read_text()
        env = {"FRPC_ADMIN_PASS": "adminpw", "FRPC_AUTH_TOKEN": "tok"}
        frpc = self.mod.render_frpc(dict(cfg["frpc"], proxies=[
            {"name": "g1", "type": "tcp", "localIP": "127.0.0.1",
             "localPort": 23001, "remotePort": 13001}]), ftemplate, env=env)
        self.assertIn('serverAddr = "relay.example.com"', frpc)
        self.assertIn('webServer.addr = "127.0.0.1"', frpc)
        self.assertIn('auth.token = "tok"', frpc)
        self.assertIn('name = "g1"', frpc)
        bad = dict(cfg["frpc"], admin_addr="0.0.0.0")
        with self.assertRaises(RuntimeError):
            self.mod.render_frpc(bad, ftemplate, env=env)
        bad_gui = dict(cfg["frpc"], proxies=[
            {"name": "web-gui", "localPort": 7500, "remotePort": 17500}])
        with self.assertRaises(RuntimeError):
            self.mod.render_frpc(bad_gui, ftemplate, env=env)

    def _config(self, base, **overrides):
        sdpy = base / "sdpy.conf"
        sdpy.write_text(
            "# module=a\nkind=subdomain\nserver_name app.example.com;\n"
            "proxy_pass https://host.docker.internal:23001;\n", encoding="utf-8")
        hostconf = base / "host.conf"
        hostconf.write_text(
            "server {\n listen 23001 ssl;\n proxy_pass http://127.0.0.1:13001;\n}\n",
            encoding="utf-8")
        frpc = base / "frpc.toml"
        frpc.write_text(
            'serverAddr = "relay.example.com"\n[[proxies]]\n'
            'name = "a"\nremotePort = 13001\nlocalPort = 32001\n',
            encoding="utf-8")
        cfg = {
            "site": {"suffix": "example.com", "gateway_ip": "192.0.2.10",
                     "loopback_addr": "127.0.0.1"},
            "relay_dns": {
                "template": "deploy/interconnect/nginx-internal.conf.template",
                "sources": {"sdpy": {"file": str(sdpy)},
                            "host_nginx": {"file": str(hostconf)}},
                "frpc_file": str(frpc),
                "nodeports": {"explicit": [32001]},
                "domain_suffix": "example.com",
                "nginx_out": str(base / "out" / "internal.conf"),
                "nginx_validate_cmd": ["ok-validate"],
                "nginx_reload_cmd": ["ok-reload"],
                "privileged_prefix": [],
                "ssl_cert": "/etc/ssl/example/fullchain.pem",
                "ssl_key": "/etc/ssl/example/privkey.pem",
                "backup_dir": str(base / "backups"),
                "lock_file": str(base / "sync.lock"),
                "coredns": {"enabled": False},
            },
        }
        cfg["relay_dns"].update(overrides)
        return cfg

    def test_dry_run_no_write_and_apply_backup_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = self._config(base)
            runner, calls = make_runner()
            lines = []
            result = self.mod.run_sync(cfg, apply=False, runner=runner,
                                       out=lines.append)
            self.assertFalse(result["applied"])
            self.assertTrue(result["nginx_changed"])
            self.assertFalse(Path(cfg["relay_dns"]["nginx_out"]).exists())
            self.assertFalse(Path(cfg["relay_dns"]["backup_dir"]).exists())
            self.assertEqual(calls, [])
            self.assertTrue(any("app.example.com -> 127.0.0.1:32001" in x
                                for x in lines))
            self.assertTrue(any("+server {" in x for x in lines))

            out_path = Path(cfg["relay_dns"]["nginx_out"])
            out_path.parent.mkdir(parents=True)
            out_path.write_text("old-config\n", encoding="utf-8")
            result = self.mod.run_sync(cfg, apply=True, runner=runner,
                                       out=lines.append)
            self.assertTrue(result["applied"])
            text = out_path.read_text()
            self.assertIn("server_name app.example.com;", text)
            self.assertIsNone(self.mod.PLACEHOLDER_RE.search(text))
            self.assertIn(["ok-validate"], calls)
            self.assertIn(["ok-reload"], calls)
            self.assertLess(calls.index(["ok-validate"]), calls.index(["ok-reload"]))
            backups = list(Path(cfg["relay_dns"]["backup_dir"]).glob("*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(), "old-config\n")

    def test_apply_validate_failure_rolls_back_and_lock_busy(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out_path = base / "out" / "internal.conf"
            out_path.parent.mkdir(parents=True)
            out_path.write_text("old-config\n", encoding="utf-8")

            def fail_validate(cmd):
                if cmd == ["fail-validate"]:
                    return 1, "", "bad nginx"
                return 0, "", ""

            cfg = self._config(base, nginx_validate_cmd=["fail-validate"])
            runner, calls = make_runner(fail_validate)
            with self.assertRaises(RuntimeError):
                self.mod.run_sync(cfg, apply=True, runner=runner, out=lambda *_: None)
            self.assertEqual(out_path.read_text(), "old-config\n")
            self.assertNotIn(["ok-reload"], calls)

            cfg2 = self._config(base, nginx_validate_cmd=["ok-validate"])
            lock_path = Path(cfg2["relay_dns"]["lock_file"])
            with open(lock_path, "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(RuntimeError):
                    self.mod.run_sync(cfg2, apply=True, runner=runner,
                                      out=lambda *_: None)
            self.assertEqual(out_path.read_text(), "old-config\n")

    def test_config_missing_and_render_frpc_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RuntimeError):
                self.mod.load_config(Path(tmp) / "nope.json")
            buf = io.StringIO()
            with redirect_stdout(buf), mock.patch("sys.stderr", io.StringIO()):
                rc = self.mod.main(["--config", str(Path(tmp) / "nope.json"),
                                    "--check"])
            self.assertEqual(rc, 1)
        env = {"FRPC_ADMIN_PASS": "pw", "FRPC_AUTH_TOKEN": "tok"}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env):
            with redirect_stdout(buf):
                rc = self.mod.main([
                    "--config", str(REPO / "deploy/interconnect/config.example.json"),
                    "--render-frpc"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn('webServer.addr = "127.0.0.1"', out)
        self.assertIn('serverAddr = "relay.example.com"', out)


class CertSyncTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("cert_sync")
        self.bundle = (
            "-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----\n"
            "---SPLIT---\n"
            "-----BEGIN PRIVATE KEY-----\nBBB\n-----END PRIVATE KEY-----\n")

    def test_split_bundle_and_validation(self):
        full, key = self.mod.split_bundle(self.bundle)
        self.assertTrue(full.startswith("-----BEGIN CERTIFICATE-----"))
        self.assertTrue(key.startswith("-----BEGIN PRIVATE KEY-----"))
        with self.assertRaises(RuntimeError):
            self.mod.split_bundle("no separator")
        with self.assertRaises(RuntimeError):
            self.mod.split_bundle("junk\n---SPLIT---\njunk")

        def mismatch(cmd):
            if "-pubkey" in cmd:
                return 0, "PUB-A\n", ""
            if "-pubout" in cmd:
                return 0, "PUB-B\n", ""
            if "-enddate" in cmd:
                return 0, "notAfter=Jan 1 00:00:00 2030 GMT\n", ""
            return 0, "", ""

        runner, _ = make_runner(mismatch)
        with self.assertRaises(RuntimeError):
            self.mod.check_cert_bundle({"openssl": "openssl"},
                                       "CERT\n", "KEY\n", runner)

        def expired(cmd):
            if "-checkend" in cmd and "2592000" in cmd:
                return 1, "", ""
            if "-enddate" in cmd:
                return 0, "notAfter=Jan 1 00:00:00 2020 GMT\n", ""
            if "-pubkey" in cmd or "-pubout" in cmd:
                return 0, "PUB\n", ""
            return 0, "", ""

        runner2, _ = make_runner(expired)
        with self.assertRaises(RuntimeError):
            self.mod.check_cert_bundle({"openssl": "openssl", "min_valid_days": 30},
                                       "CERT\n", "KEY\n", runner2)

    def _fixture(self, base, **overrides):
        src = base / "bundle.txt"
        src.write_text(self.bundle, encoding="utf-8")
        full = base / "ssl" / "fullchain.pem"
        key = base / "ssl" / "privkey.pem"
        cfg = {"cert_sync": {
            "source": {"file": str(src)},
            "separator": "---SPLIT---",
            "openssl": "openssl",
            "warn_days": 7,
            "min_valid_days": 30,
            "fullchain_mode": "0644",
            "key_mode": "0600",
            "targets": [{
                "name": "t1", "fullchain": str(full), "key": str(key),
                "validate_cmd": ["ok-validate"],
                "reload_cmd": ["ok-reload"],
                "privileged_prefix": [],
            }],
            "backup_dir": str(base / "backups"),
            "lock_file": str(base / "sync.lock"),
            "audit_log": str(base / "audit.jsonl"),
            "notify_cmd": ["notify"],
        }}
        cfg["cert_sync"].update(overrides)
        return cfg, full, key

    def _meta(self):
        return {"enddate": "notAfter=2030", "within_warn_days": False,
                "sha256_fullchain": "a" * 64, "sha256_key": "b" * 64}

    def test_dry_run_apply_backup_reload_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg, full, key = self._fixture(base)
            full.parent.mkdir(parents=True)
            full.write_text("old-full\n", encoding="utf-8")
            key.write_text("old-key\n", encoding="utf-8")
            runner, calls = make_runner()
            with mock.patch.object(self.mod, "check_cert_bundle",
                                   return_value=self._meta()):
                res = self.mod.run_sync(cfg, apply=False, runner=runner,
                                        out=lambda *_: None)
                self.assertFalse(res["applied"])
                self.assertEqual(res["changed"], ["t1"])
                self.assertEqual(full.read_text(), "old-full\n")
                self.assertEqual(calls, [])
                res = self.mod.run_sync(cfg, apply=True, runner=runner,
                                        out=lambda *_: None)
            self.assertTrue(res["applied"])
            self.assertEqual(res["changed"], ["t1"])
            full_expected, key_expected = self.mod.split_bundle(self.bundle)
            self.assertEqual(full.read_text(), full_expected)
            self.assertEqual(key.read_text(), key_expected)
            self.assertEqual(stat.S_IMODE(full.stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            self.assertIn(["ok-validate"], calls)
            self.assertIn(["ok-reload"], calls)
            self.assertLess(calls.index(["ok-validate"]), calls.index(["ok-reload"]))
            backups = sorted((base / "backups").glob("*.bak"))
            self.assertGreaterEqual(len(backups), 2)
            audit = [json.loads(line) for line in
                     (base / "audit.jsonl").read_text().splitlines()]
            self.assertTrue(audit[-1]["ok"])

    def test_apply_failure_rolls_back_audits_and_notifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg, full, key = self._fixture(base, notify_cmd=["notify"])
            cfg["cert_sync"]["targets"][0]["validate_cmd"] = ["fail-validate"]
            full.parent.mkdir(parents=True)
            full.write_text("old-full\n", encoding="utf-8")
            key.write_text("old-key\n", encoding="utf-8")

            def fail_validate(cmd):
                if cmd == ["fail-validate"]:
                    return 1, "", "bad cert"
                return 0, "", ""

            runner, calls = make_runner(fail_validate)
            with mock.patch.object(self.mod, "check_cert_bundle",
                                   return_value=self._meta()):
                with self.assertRaises(RuntimeError):
                    self.mod.run_sync(cfg, apply=True, runner=runner,
                                      out=lambda *_: None)
            self.assertEqual(full.read_text(), "old-full\n")
            self.assertEqual(key.read_text(), "old-key\n")
            self.assertTrue(any(c and c[0] == "notify" for c in calls))
            audit = [json.loads(line) for line in
                     (base / "audit.jsonl").read_text().splitlines()]
            self.assertFalse(audit[-1]["ok"])

    def test_lock_busy_and_missing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg, full, key = self._fixture(base)
            full.parent.mkdir(parents=True)
            full.write_text("old-full\n", encoding="utf-8")
            key.write_text("old-key\n", encoding="utf-8")
            runner, _ = make_runner()
            with open(cfg["cert_sync"]["lock_file"], "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with mock.patch.object(self.mod, "check_cert_bundle",
                                       return_value=self._meta()):
                    with self.assertRaises(RuntimeError):
                        self.mod.run_sync(cfg, apply=True, runner=runner,
                                          out=lambda *_: None)
            self.assertEqual(full.read_text(), "old-full\n")
            with self.assertRaises(RuntimeError):
                self.mod.load_config(base / "missing.json")
            buf = io.StringIO()
            with mock.patch("sys.stderr", buf):
                self.assertEqual(
                    self.mod.main(["--config", str(base / "missing.json"),
                                   "--check"]), 1)



    def test_key_write_failure_restores_fullchain(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg, full, key = self._fixture(base)
            full.parent.mkdir(parents=True)
            full.write_text("old-full\n", encoding="utf-8")
            key.write_text("old-key\n", encoding="utf-8")
            new_full, new_key = self.mod.split_bundle(self.bundle)
            runner, _ = make_runner()
            orig = self.mod._write_atomic

            def flaky(path, text, prefix, run, mode):
                if str(path) == str(key) and text == new_key:
                    raise OSError("disk full")
                return orig(path, text, prefix, run, mode)

            with mock.patch.object(self.mod, "check_cert_bundle",
                                   return_value=self._meta()), \
                    mock.patch.object(self.mod, "_write_atomic", side_effect=flaky):
                with self.assertRaises(OSError):
                    self.mod.run_sync(cfg, apply=True, runner=runner,
                                      out=lambda *_: None)
            self.assertEqual(full.read_text(), "old-full\n")
            self.assertEqual(key.read_text(), "old-key\n")

class IpipLinkTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("ipip_link")

    def _config(self, base):
        return {"ipip": {
            "module": "ipip",
            "ip_cmd": ["ip"], "sysctl_cmd": ["sysctl"],
            "iptables_cmd": ["iptables"], "modprobe_cmd": ["modprobe"],
            "backup_dir": str(base / "backups"),
            "lock_file": str(base / "ipip.lock"),
            "roles": {"node-a": {
                "link": "egip",
                "local_ip": "192.0.2.10",
                "remote_ip": "198.51.100.20",
                "mtu": 1480,
                "rp_filter": 2,
                "routes": [{"dst": "198.51.100.0/24", "table": 61}],
                "rules": [{"src": "203.0.113.5/32", "table": 61,
                           "priority": 61}],
                "iptables": [
                    {"chain": "INPUT", "proto": "4",
                     "source": "192.0.2.10/32", "target": "-j ACCEPT"}],
            }},
        }}

    def test_parse_link_state_and_plan(self):
        info = self.mod.parse_link_state(
            "9: egip@NONE: <POINTOPOINT,NOARP,UP,LOWER_UP> mtu 1480 "
            "state UNKNOWN\n    ipip local 192.0.2.10 remote 198.51.100.20\n")
        self.assertEqual(info["local"], "192.0.2.10")
        self.assertEqual(info["remote"], "198.51.100.20")
        self.assertEqual(info["mtu"], 1480)
        self.assertTrue(info["up"])
        self.assertEqual(self.mod.parse_link_state("")["exists"], False)

        def probe(cmd):
            if cmd[1:] == ["-d", "link", "show", "egip"]:
                return 1, "", ""
            if len(cmd) >= 2 and cmd[1] == "-n":
                return 0, "0\n", ""
            if cmd[1:3] == ["rule", "show"]:
                return 0, "", ""
            if cmd[1:3] == ["route", "show"]:
                return 0, "", ""
            if len(cmd) >= 2 and cmd[1] == "-C":
                return 1, "", ""
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._config(Path(tmp))
            runner, calls = make_runner(probe)
            plan, state = self.mod.build_plan(cfg, "node-a", runner)
        cmds = [p["cmd"] for p in plan]
        self.assertTrue(any(c[:4] == ["ip", "link", "add", "egip"] for c in cmds))
        self.assertTrue(any(c[:3] == ["ip", "link", "set"] for c in cmds))
        self.assertTrue(any(c[0] == "sysctl" and "-w" in c for c in cmds))
        self.assertTrue(any(c[:3] == ["ip", "rule", "add"] for c in cmds))
        self.assertTrue(any(c[:3] == ["ip", "route", "replace"] for c in cmds))
        self.assertTrue(any(c[:3] == ["iptables", "-I", "INPUT"] for c in cmds))
        # All probe calls are read-only.
        for c in calls:
            self.assertTrue(c[1] == "-d" or c[1] in ("-n", "rule", "route", "-C"), c)

    def test_apply_dry_run_lock_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = self._config(base)
            runner, calls = make_runner()
            with mock.patch.object(self.mod, "verify_state", return_value=[]):
                res = self.mod.run_apply(cfg, "node-a", runner=runner,
                                         out=lambda *_: None)
            self.assertTrue(res["applied"])
            self.assertTrue(Path(res["backup"]).is_file())
            self.assertTrue(any(c[0] == "modprobe" for c in calls))
            self.assertTrue(any(c[:3] == ["ip", "route", "replace"] for c in calls))

            # Verification failure triggers best-effort undo commands.
            base2 = base / "fail"
            base2.mkdir()
            cfg2 = self._config(base2)
            runner2, calls2 = make_runner()
            with mock.patch.object(self.mod, "verify_state",
                                   return_value=["forced verify failure"]):
                with self.assertRaises(RuntimeError):
                    self.mod.run_apply(cfg2, "node-a", runner=runner2,
                                       out=lambda *_: None)
            self.assertTrue(any("del" in c or "-D" in c for c in calls2))
            self.assertTrue(list((base2 / "backups").glob("*.json")))

            # Lock busy fails closed before mutations.
            base3 = base / "locked"
            base3.mkdir()
            cfg3 = self._config(base3)
            runner3, calls3 = make_runner()
            with open(cfg3["ipip"]["lock_file"], "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with mock.patch.object(self.mod, "verify_state", return_value=[]):
                    with self.assertRaises(RuntimeError):
                        self.mod.run_apply(cfg3, "node-a", runner=runner3,
                                           out=lambda *_: None)
            self.assertNotIn(["modprobe", "ipip"], calls3)

    def test_config_missing_and_unknown_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with self.assertRaises(RuntimeError):
                self.mod.load_config(base / "nope.json")
            cfg = self._config(base)
            with self.assertRaises(RuntimeError):
                self.mod.get_role_config(cfg, "nope")
            buf = io.StringIO()
            with mock.patch("sys.stderr", buf):
                self.assertEqual(
                    self.mod.main(["--config", str(base / "nope.json"),
                                   "--role", "node-a", "--check"]), 1)
        # Example config loads via CLI-style loader.
        cfg = self.mod.load_config(
            REPO / "deploy/interconnect/config.example.json")
        self.assertIn("node-a", cfg["ipip"]["roles"])


class RetentionCleanupTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("retention_cleanup")

    def test_spa_dry_run_and_apply_keep_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            spa = base / "staging"
            spa.mkdir()
            now = 2_000_000_000
            for i in range(5):
                d = spa / f"release-{i}"
                d.mkdir()
                (d / "index.html").write_text("x" * 10, encoding="utf-8")
                mtime = now - (5 - i) * 86400
                os.utime(d, (mtime, mtime))
            manual = spa / "manual"
            manual.mkdir()
            (manual / "keep.txt").write_text("keep", encoding="utf-8")
            link = spa / "release-link"
            link.symlink_to(spa / "release-0")
            cfg = {
                "spa_staging": {"path": str(spa), "keep_releases": 2},
                "lock_file": str(base / "retention.lock"),
            }
            lines = []
            res = self.mod.run_cleanup(cfg, apply=False, now=now,
                                       out=lines.append)
            self.assertFalse(res["applied"])
            self.assertEqual(res["planned"], 3)
            self.assertTrue((spa / "release-0").is_dir())
            self.assertTrue(any("WOULD REMOVE" in x for x in lines))
            res = self.mod.run_cleanup(cfg, apply=True, now=now,
                                       out=lambda *_: None)
            self.assertEqual(res["removed"], 3)
            for i in (0, 1, 2):
                self.assertFalse((spa / f"release-{i}").exists())
            for i in (3, 4):
                self.assertTrue((spa / f"release-{i}").is_dir())
            self.assertTrue((manual / "keep.txt").exists())
            self.assertTrue(link.is_symlink())

    def test_backups_keep_days_keep_last_and_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bdir = base / "backups"
            bdir.mkdir()
            now = 2_000_000_000
            old = bdir / "yatterra-state-old.tar.gz"
            old_side = Path(str(old) + ".sha256")
            recent = bdir / "yatterra-state-new.tar.gz"
            old.write_bytes(b"old")
            old_side.write_text("old", encoding="ascii")
            recent.write_bytes(b"new")
            old_t = now - 10 * 86400
            os.utime(old, (old_t, old_t))
            os.utime(old_side, (old_t, old_t))
            os.utime(recent, (now - 86400, now - 86400))
            cfg = {"backups": [{
                "name": "state", "path": str(bdir), "keep_days": 7,
                "glob": "yatterra-state-*.tar.gz", "keep_last": 1}],
                "lock_file": str(base / "retention.lock")}
            res = self.mod.run_cleanup(cfg, apply=False, now=now,
                                       out=lambda *_: None)
            self.assertEqual(res["planned"], 2)
            self.assertTrue(old.exists())
            res = self.mod.run_cleanup(cfg, apply=True, now=now,
                                       out=lambda *_: None)
            self.assertEqual(res["removed"], 2)
            self.assertFalse(old.exists())
            self.assertFalse(old_side.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(recent.exists())

    def test_rules_file_and_dir_and_symlink_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            logs = base / "logs"
            logs.mkdir()
            old = logs / "a.tmp"
            new = logs / "b.tmp"
            other = logs / "c.log"
            outside = base / "outside.tmp"
            for f, age in ((old, 10), (new, 1), (other, 10), (outside, 10)):
                f.write_text(f.name, encoding="utf-8")
                t = 2_000_000_000 - age * 86400
                os.utime(f, (t, t))
            link = logs / "link.tmp"
            link.symlink_to(outside)
            dirs = base / "dirs"
            dirs.mkdir()
            old_dir = dirs / "expired-1"
            old_dir.mkdir()
            new_dir = dirs / "expired-2"
            new_dir.mkdir()
            os.utime(old_dir, (2_000_000_000 - 10 * 86400,) * 2)
            os.utime(new_dir, (2_000_000_000 - 1 * 86400,) * 2)
            cfg = {
                "rules": [
                    {"name": "tmp", "path": str(logs), "pattern": "*.tmp",
                     "keep_days": 7, "type": "file"},
                    {"name": "expired-dirs", "path": str(dirs),
                     "pattern": "expired-*", "keep_days": 7, "type": "dir"},
                ],
                "lock_file": str(base / "retention.lock"),
            }
            now = 2_000_000_000
            res = self.mod.run_cleanup(cfg, apply=True, now=now,
                                       out=lambda *_: None)
            self.assertEqual(res["removed"], 2)
            self.assertFalse(old.exists())
            self.assertTrue(new.exists())
            self.assertTrue(other.exists())
            self.assertTrue(outside.exists())
            self.assertTrue(link.is_symlink())
            self.assertFalse(old_dir.exists())
            self.assertTrue(new_dir.exists())

    def test_lock_busy_and_missing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            f = base / "old.txt"
            f.write_text("old", encoding="utf-8")
            t = 2_000_000_000 - 20 * 86400
            os.utime(f, (t, t))
            cfg = {
                "rules": [{"name": "r", "path": str(f), "pattern": "*.txt",
                           "keep_days": 1, "type": "file"}],
                "lock_file": str(base / "retention.lock"),
            }
            with open(cfg["lock_file"], "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(RuntimeError):
                    self.mod.run_cleanup(cfg, apply=True, now=2_000_000_000,
                                         out=lambda *_: None)
            self.assertTrue(f.exists())
            with self.assertRaises(RuntimeError):
                self.mod.load_config(base / "missing.json")
            buf = io.StringIO()
            with mock.patch("sys.stderr", buf):
                self.assertEqual(
                    self.mod.main(["--config", str(base / "missing.json"),
                                   "--check"]), 1)


class SystemdAssetsTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_script("systemd_assets")
        self.deploy = load_script("deploy_roles")

    def test_audit_diff_json_read_only_and_check_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            systemd = repo / "systemd"
            (systemd / "demo.service.d").mkdir(parents=True)
            (repo / "deploy" / "distributed").mkdir(parents=True)
            cfg = {"root": str(base / "root")}
            cfg_path = repo / "deploy" / "distributed" / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            (systemd / "demo.service").write_text("[Unit]\nDescription=static\n",
                                                  encoding="utf-8")
            (systemd / "demo.service.template").write_text(
                "[Service]\nWorkingDirectory=@ROOT@/web\n", encoding="utf-8")
            (systemd / "demo.service.d" / "probe.conf.template").write_text(
                "[Service]\nEnvironment=USER=@SERVICE_USER@\n", encoding="utf-8")
            unit_dir = base / "units"
            unit_dir.mkdir()
            ctx = self.deploy.render_context(cfg)
            (unit_dir / "demo.service").write_text(
                "[Unit]\nDescription=static\n", encoding="utf-8")
            (unit_dir / "demo.service.template").unlink(missing_ok=True)
            # Template target is demo.service, collides with static; rename static.
            (systemd / "demo.service").unlink()
            (systemd / "static.service").write_text("[Unit]\n", encoding="utf-8")
            (unit_dir / "static.service").write_text("[Unit]\n", encoding="utf-8")
            # Write rendered template with wrong root -> drift.
            (unit_dir / "demo.service").write_text(
                "[Service]\nWorkingDirectory=/wrong/web\n", encoding="utf-8")
            (unit_dir / "demo.service.d").mkdir()
            desired_dropin = self.deploy.render_text(
                (systemd / "demo.service.d" / "probe.conf.template").read_text(),
                ctx)
            (unit_dir / "demo.service.d" / "probe.conf").write_text(
                desired_dropin, encoding="utf-8")
            (unit_dir / "yatterra-extra.service").write_text("[Unit]\n",
                                                             encoding="utf-8")

            snapshot = {p.relative_to(unit_dir).as_posix(): p.read_bytes()
                        for p in unit_dir.rglob("*") if p.is_file()}
            result = self.mod.audit(repo, unit_dir, config_path=str(cfg_path))
            self.assertFalse(result["ok"])
            self.assertEqual(result["drift"], ["demo.service"])
            self.assertEqual(result["missing"], [])
            self.assertIn("yatterra-extra.service", result["extra"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = self.mod.main(["--repo", str(repo),
                                    "--unit-dir", str(unit_dir),
                                    "--config", str(cfg_path),
                                    "--check", "--json"])
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["drift"], ["demo.service"])
            self.assertTrue(payload["items"][0]["diff"] or
                            any(i["diff"] for i in payload["items"]))
            after = {p.relative_to(unit_dir).as_posix(): p.read_bytes()
                     for p in unit_dir.rglob("*") if p.is_file()}
            self.assertEqual(snapshot, after)  # strictly read-only

            desired_demo = self.deploy.render_text(
                (systemd / "demo.service.template").read_text(), ctx)
            (unit_dir / "demo.service").write_text(desired_demo, encoding="utf-8")
            (unit_dir / "yatterra-extra.service").unlink()
            ok = self.mod.audit(repo, unit_dir, config_path=str(cfg_path))
            self.assertTrue(ok["ok"], ok)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = self.mod.main(["--repo", str(repo),
                                    "--unit-dir", str(unit_dir),
                                    "--config", str(cfg_path), "--check"])
            self.assertEqual(rc, 0)

    def test_missing_config_with_templates_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "repo"
            (repo / "systemd").mkdir(parents=True)
            (repo / "systemd" / "x.service.template").write_text(
                "[Service]\nExecStart=@ROOT@/x\n", encoding="utf-8")
            unit_dir = base / "units"
            unit_dir.mkdir()
            with self.assertRaises(RuntimeError):
                self.mod.audit(repo, unit_dir)
            buf = io.StringIO()
            with mock.patch("sys.stderr", buf):
                rc = self.mod.main(["--repo", str(repo),
                                    "--unit-dir", str(unit_dir), "--check"])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
