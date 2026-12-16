import os
import tempfile
import unittest
from unittest.mock import patch

import credential_exposure as ce
import redaction
import scan_svc
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa


def pem(key, password=None):
    enc = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, enc)


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"YATTERRA_CREDENTIAL_EXPOSURE_BACKEND": "sqlite",
                                          "YATTERRA_DB_BACKEND": "sqlite"})
        self.env.start()
        self.p = patch.object(ce.siteconf, "path", side_effect=lambda *p: os.path.join(self.tmp.name, *p))
        self.p.start()

    def tearDown(self):
        self.p.stop(); self.env.stop(); self.tmp.cleanup()

    def test_private_key_formats_and_public_ignored(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        for raw in (pem(key), pem(key, b"password"),
                    key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                      serialization.NoEncryption())):
            hits = list(ce.detect(raw))
            self.assertEqual(len(hits), 1)
            self.assertNotIn(b"PRIVATE KEY", hits[0][3][:20])
        for key in (ec.generate_private_key(ec.SECP256R1()), ed25519.Ed25519PrivateKey.generate()):
            raw = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                    serialization.NoEncryption())
            self.assertEqual(len(list(ce.detect(raw))), 1)
        pub = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        self.assertEqual(list(ce.detect(pub, "id_rsa.pub")), [])
        self.assertIsNone(ce._parse(pub))

    def test_detector_source_literals_are_not_credentials(self):
        with open(ce.__file__, "rb") as fh:
            source = fh.read()
        self.assertEqual(list(ce.detect(source, ce.__file__)), [])

    def test_extensionless_and_identity_persistence(self):
        raw = pem(ed25519.Ed25519PrivateKey.generate())
        path = os.path.join(self.tmp.name, "ssh_host_ed25519_key")
        with open(path, "wb") as f: f.write(raw)
        rec = ce.scan_file(path)
        self.assertIsNotNone(rec)
        again = ce.scan_file(path)
        self.assertEqual(rec["identity"], again["identity"])
        keypath = os.path.join(self.tmp.name, "credential_identity.key")
        self.assertEqual(os.stat(keypath).st_mode & 0o777, 0o600)
        with open(keypath, "rb") as fh:
            self.assertEqual(len(fh.read()), 32)
        self.assertNotIn(raw.decode().strip(), str(rec))

    def test_upsert_query_redacted(self):
        rec = {"identity": "a" * 64, "file": "/pod/id_rsa", "line": 1,
               "scope": "pod-a", "key_type": "RSA", "encrypted": 0}
        self.assertEqual(ce.upsert([rec], now=1), 1)
        ce.upsert([rec], now=2)
        rows = ce.list_exposures("pod-a")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["last_seen"], 2)
        self.assertNotIn("BEGIN", str(rows))
        self.assertEqual(ce.upsert([]), 0)

    def test_scan_integration_alert_and_llm_redaction(self):
        raw = pem(rsa.generate_private_key(public_exponent=65537, key_size=2048))
        root = os.path.join(self.tmp.name, "home")
        os.mkdir(root)
        path = os.path.join(root, "identity")
        with open(path, "wb") as f: f.write(raw)
        findings = scan_svc.scan_credentials([root])
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["snippet"], "[REDACTED PRIVATE KEY]")
        self.assertNotIn("BEGIN", str(findings))
        self.assertIn("credentials", scan_svc.SCANS)
        self.assertEqual(len(ce.query()), 1)
        with patch("cert_alerts.notify_admins") as notify:
            scan_svc._alert_new([dict(findings[0], detail=raw.decode())])
            self.assertNotIn("BEGIN", str(notify.call_args))
        scan_svc.DB_PATH = os.path.join(self.tmp.name, "scan.db")
        scan_svc.init_db()
        with patch.object(scan_svc, "_alert_new"):
            scan_svc.ingest_llm_findings("pod-a", [{"title": "key", "severity": "high",
            "reason": "leak " + raw.decode(), "snippet": raw.decode()}])
        rows = scan_svc.candidates_for_scope("pod-a")
        # credentials finding has no source llm; check persisted llm via public query.
        llm = scan_svc.list_findings(source="llm")["items"]
        self.assertEqual(len(llm), 1)
        self.assertNotIn("BEGIN", str(llm))

    def test_two_keys_same_file_and_copies_across_scopes(self):
        raw1 = pem(ed25519.Ed25519PrivateKey.generate())
        raw2 = pem(ec.generate_private_key(ec.SECP256R1()))
        path = os.path.join(self.tmp.name, "bundle")
        with open(path, "wb") as f: f.write(raw1 + b"\n" + raw2)
        rows = ce.scan_file_all(path, scope="pod-a")
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(rows[0]["identity"], rows[1]["identity"])
        recs = rows + ce.scan_file_all(path, scope="pod-b")
        ce.apply_scan(recs, {"scan_id": "s1", "scope": "pod-a", "complete": True})
        locs = ce.list_locations()
        self.assertEqual(len(locs), 4)
        self.assertEqual(len({r["fingerprint"] for r in locs}), 2)
        self.assertEqual(len({r["location_id"] for r in locs}), 4)
        self.assertNotIn(raw1.decode(), str(locs))
        lid = locs[0]["location_id"]
        self.assertEqual(ce.count_locations(), 4)
        self.assertEqual(ce.summary_locations()["needs_review"], 4)
        self.assertEqual(len(ce.list_locations(state="needs_review")), 4)
        self.assertEqual(ce.count_locations(location_ids=[lid]), 1)
        self.assertEqual(ce.location_detail(lid)["version"], 1)
        ce.set_disposition(lid, "false_positive", expected_version=1)
        self.assertEqual(ce.location_detail(lid)["version"], 2)
        with self.assertRaises(RuntimeError):
            ce.set_disposition(lid, "open", expected_version=1)
        self.assertEqual(ce.location_detail(lid)["disposition"], "false_positive")
        self.assertTrue(all(r["disposition"] == "open" for r in ce.list_locations() if r["location_id"] != lid))
        self.assertEqual(ce.list_locations(q="bundle", key_type=rows[0]["key_type"])[0]["file"], path)
        self.assertEqual(len(ce.location_detail(lid)["same_fingerprint_locations"]), 1)

    def test_partial_never_resolves_and_missing_is_transition(self):
        raw = pem(ed25519.Ed25519PrivateKey.generate())
        path = os.path.join(self.tmp.name, "key")
        with open(path, "wb") as f: f.write(raw)
        rec = ce.scan_file_all(path, scope="x")[0]
        ce.apply_scan([rec], {"scan_id": "s1", "scope": "x", "complete": True})
        lid = ce.list_locations(scope="x")[0]["location_id"]
        ce.apply_scan([], {"scan_id": "s2", "scope": "x", "complete": False})
        self.assertEqual(ce.location_detail(lid)["present"], 1)
        ce.apply_scan([], {"scan_id": "s3", "scope": "x", "complete": True})
        self.assertEqual(ce.location_detail(lid)["present"], 0)
        ce.apply_scan([], {"scan_id": "s4", "scope": "x", "complete": True})
        events = ce.location_detail(lid)["events"]
        self.assertEqual([e["event_type"] for e in events].count("missing"), 1)
        ce.set_disposition(lid, "acknowledged", actor="tester")
        ce.set_disposition(lid, "rotated", actor="tester")
        events = ce.location_detail(lid)["events"]
        self.assertEqual(events[-1]["disposition"], "rotated")
        self.assertEqual(events[-2]["disposition"], "acknowledged")
        self.assertEqual(len(events), 4)

    def test_migration_idempotent_and_historical(self):
        rec = {"identity": "b" * 64, "file": "/old/key", "line": 1,
               "scope": "old", "key_type": "RSA", "encrypted": 0}
        ce.upsert([rec], now=1)
        ce.upsert([rec], now=2)
        rows = ce.list_locations(historical=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["present"], 0)
        events = ce.location_detail(rows[0]["location_id"])["events"]
        self.assertEqual([e["event_type"] for e in events].count("historical_baseline"), 1)
        ce.apply_scan([], {"scan_id": "s", "scope": "old", "complete": True})
        self.assertEqual(len(ce.list_locations(historical=1)), 1)

    def test_risk_filter_uses_location_not_prefix(self):
        for identity, path in (("a" * 64, "/home/user/.ssh/id_ed25519"),
                               ("b" * 64, "/srv/app/deploy.key")):
            ce.upsert([{"identity": identity, "file": path, "line": 1,
                        "scope": "pod-a", "key_type": "private", "encrypted": 0}], now=1)
        self.assertEqual([r["file"] for r in ce.list_locations(risk="expected")],
                         ["/home/user/.ssh/id_ed25519"])
        self.assertEqual([r["file"] for r in ce.list_locations(risk="review")],
                         ["/srv/app/deploy.key"])
        self.assertEqual(ce.count_locations(risk="review"), 1)
        self.assertEqual(ce.summary_locations()["historical"], 2)

    def test_certificate_ca_and_pagination(self):
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes
        import datetime
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(1)
                .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=1))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        blob = cert.public_bytes(serialization.Encoding.PEM)
        self.assertEqual(list(ce.detect(blob))[0][1], "certificate-ca")
        self.assertNotIn("BEGIN", str(list(ce.detect(blob))[0][:3]))
        for i in range(5):
            ce.apply_scan([{"identity": str(i) * 64, "file": "/k" + str(i), "line": 1,
                            "scope": "p", "key_type": "RSA", "encrypted": 0}],
                          {"scan_id": "s" + str(i), "scope": "p", "complete": False})
        self.assertEqual(len(ce.list_locations(scope="p", limit=2, offset=1)), 2)
        self.assertEqual(len(ce.list_coverage(scope="p", limit=2)), 2)

    def test_existing_location_schema_is_migrated_idempotently(self):
        import sqlite3
        dbpath = os.path.join(self.tmp.name, "credential_exposure.db")
        with sqlite3.connect(dbpath) as db:
            db.execute("""CREATE TABLE credential_location (
              location_id TEXT PRIMARY KEY, fingerprint TEXT, scope TEXT, file TEXT,
              line INTEGER, key_type TEXT, encrypted INTEGER, present INTEGER DEFAULT 0,
              historical INTEGER DEFAULT 0, first_seen REAL, last_seen REAL, last_scan_id TEXT)""")
        ce.init_db()
        ce.init_db()
        with sqlite3.connect(dbpath) as db:
            columns = {r[1] for r in db.execute("PRAGMA table_info(credential_location)")}
        self.assertIn("location_disposition", columns)
        self.assertIn("version", columns)

    def test_read_apis_baseline_old_db_without_scan(self):
        rec = {"identity": "c" * 64, "file": "/legacy/key", "line": 7,
               "scope": "legacy", "key_type": "RSA", "encrypted": 0}
        ce.init_db()
        ce.upsert([rec], now=1)
        ce._BASELINED.clear()
        # Simulate fresh process: only old exposure table has been populated.
        rows = ce.list_locations()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["historical"], 1)
        self.assertEqual(rows[0]["present"], 0)
        self.assertEqual(ce.count_locations(), 1)
        self.assertEqual(len(ce.list_locations(state="needs_review")), 1)
        self.assertEqual(ce.count_locations(state="needs_review"), 1)
        self.assertEqual(ce.summary_locations()["needs_review"], 1)
        self.assertEqual(ce.summary_locations()["present"], 0)
        detail = ce.location_detail(rows[0]["location_id"])
        self.assertEqual(detail["events"][0]["event_type"], "historical_baseline")
        self.assertEqual(len(ce.list_coverage()), 0)

    def test_redaction_assignments(self):
        text = 'api_key = "abcdefghijk"\n-----BEGIN RSA PRIVATE KEY-----\nx\n-----END RSA PRIVATE KEY-----'
        out = redaction.redact(text)
        self.assertNotIn("abcdefghijk", out)
        self.assertNotIn("PRIVATE KEY----", out.replace("[REDACTED PRIVATE KEY]", ""))


if __name__ == "__main__":
    unittest.main()
