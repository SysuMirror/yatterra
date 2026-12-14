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

    def test_redaction_assignments(self):
        text = 'api_key = "abcdefghijk"\n-----BEGIN RSA PRIVATE KEY-----\nx\n-----END RSA PRIVATE KEY-----'
        out = redaction.redact(text)
        self.assertNotIn("abcdefghijk", out)
        self.assertNotIn("PRIVATE KEY----", out.replace("[REDACTED PRIVATE KEY]", ""))


if __name__ == "__main__":
    unittest.main()
