import subprocess
import unittest
from unittest.mock import patch

import yaml

import clickhouse_svc
import db_svc
import kafka_svc
import minio_svc


CREDS = {
    "mysql_root_password": "mysql-secret",
    "redis_password": "redis-secret",
    "qdrant_api_key": "qdrant-secret",
    "postgres_password": "postgres-secret",
}


def deployments(text):
    return [d for d in yaml.safe_load_all(text) if d and d.get("kind") == "Deployment"]


class InfraHardeningTests(unittest.TestCase):
    def test_single_writer_budgets_and_probes(self):
        cases = [
            (deployments(db_svc.manifest(CREDS)), {
                "mysql": ("512Mi", "1Gi", 3306),
                "redis": ("64Mi", "512Mi", 6379),
                "qdrant": ("512Mi", "2Gi", 6333),
                "postgres": ("256Mi", "1Gi", 5432),
            }),
            (deployments(minio_svc.manifest({"access_key": "ak", "secret": "sk"})),
             {"minio": ("256Mi", "2Gi", 9000)}),
            (deployments(clickhouse_svc.manifest({"user": "clickhouse", "password": "pw"})),
             {"langfuse-clickhouse": ("4Gi", "6Gi", 8123)}),
            (deployments(kafka_svc.manifest()), {"kafka": ("1Gi", "2Gi", 9092)}),
        ]
        for docs, expected in cases:
            for dep in docs:
                name = dep["metadata"]["name"]
                self.assertEqual(dep["spec"]["replicas"], 1)
                self.assertEqual(dep["spec"]["strategy"]["type"], "Recreate")
                container = dep["spec"]["template"]["spec"]["containers"][0]
                request, limit, port = expected[name]
                self.assertEqual(container["resources"]["requests"]["memory"], request)
                self.assertEqual(container["resources"]["limits"]["memory"], limit)
                for probe in ("livenessProbe", "readinessProbe"):
                    self.assertIn(probe, container)
                self.assertEqual(container["livenessProbe"]["tcpSocket"]["port"], port)

    def test_preserved_readiness_exec_and_redis_auth(self):
        docs = {d["metadata"]["name"]: d for d in deployments(db_svc.manifest(CREDS))}
        for name, probe in (("mysql", "readinessProbe"), ("postgres", "readinessProbe"),
                            ("redis", "readinessProbe")):
            container = docs[name]["spec"]["template"]["spec"]["containers"][0]
            self.assertEqual(container[probe]["exec"]["command"][0], "sh")
        redis = docs["redis"]["spec"]["template"]["spec"]["containers"][0]
        for probe in ("livenessProbe", "readinessProbe"):
            self.assertIn(probe, redis)
        command = redis["readinessProbe"]["exec"]["command"]
        self.assertIn('REDISCLI_AUTH="$REDIS_PASSWORD"', command[2])
        self.assertNotIn("redis-secret", " ".join(command))
        self.assertIn("--maxmemory", redis["command"])
        self.assertIn("256mb", redis["command"])
        self.assertIn("--maxmemory-policy", redis["command"])
        self.assertIn("noeviction", redis["command"])

    @patch("db_svc.subprocess.run")
    def test_redis_exec_uses_positional_args_and_pod_secret(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "PONG\n", "")
        db_svc._redis_exec("ACL", "LOAD")
        argv = run.call_args.args[0]
        self.assertEqual(argv[-3:], ["redis-cli", "ACL", "LOAD"])
        self.assertIn('REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli "$@"', argv)
        self.assertNotIn("redis-secret", argv)

    @patch("clickhouse_svc.subprocess.run")
    def test_clickhouse_exec_uses_pod_secret(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, "", "")
        clickhouse_svc._ch_exec("SELECT 1")
        argv = run.call_args.args[0]
        self.assertIn('"$CLICKHOUSE_USER"', argv[-1])
        self.assertIn('"$CLICKHOUSE_PASSWORD"', argv[-1])
        self.assertNotIn("pw", argv)


if __name__ == "__main__":
    unittest.main()
