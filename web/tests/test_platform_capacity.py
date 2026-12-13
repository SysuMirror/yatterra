"""Read-only mocked tests; never contact the live cluster."""
import concurrent.futures
import json
import io
import sys
import unittest
from unittest import mock
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import platform_capacity as cap


def pod(name, node="node-a"):
    return {"metadata": {"name": name}, "spec": {"nodeName": node, "containers": [{
        "resources": {"requests": {"cpu": "250m", "memory": "1Gi"},
                      "limits": {"cpu": "1", "memory": "2Gi"}}}]},
        "status": {"phase": "Running", "containerStatuses": [{"restartCount": 2}]}}


class CapacityTests(unittest.TestCase):
    def setUp(self):
        cap.reset_cache_for_tests()
        self.addCleanup(cap.reset_cache_for_tests)

    def test_redis_metrics_and_missing_hit_rate(self):
        with patch.object(cap.db_svc, "_redis_exec", side_effect=[
                "keyspace_hits:3\nkeyspace_misses:1\n", "used_memory:1024\nmaxmemory:0\n"]):
            out = cap._redis()
        self.assertEqual(out["hit_rate"], 0.75)
        self.assertEqual(out["memory_max_bytes"], 0)
        with patch.object(cap.db_svc, "_redis_exec", return_value="keyspace_hits:0\n"):
            self.assertIsNone(cap._redis()["hit_rate"])

    def test_mysql_and_postgres_logical_sizes(self):
        with patch.object(cap.db_svc, "_mysql_exec", return_value="123\n"):
            self.assertEqual(cap._mysql(), {"logical_bytes": 123})
        with patch.object(cap.db_svc, "_pg_exec", return_value="456\n"):
            self.assertEqual(cap._postgres(), {"logical_bytes": 456})

    def test_clickhouse_kafka_qdrant_numeric_only(self):
        with patch.object(cap.clickhouse_svc, "_ch_query", return_value=[{"bytes": "99"}]):
            self.assertEqual(cap._clickhouse(), {"parts_bytes": 99})
        with patch.object(cap.kafka_svc, "_kafka_exec", return_value="88 /var/lib/kafka/data\n"):
            self.assertEqual(cap._kafka(), {"log_dir_bytes": 88})
        payloads = [{"result": {"collections": [{"name": "a"}]}},
                    {"result": {"points_count": 7, "config": {"params": {"vectors": {"size": 3}}}}}]
        with patch.object(cap, "_command", return_value="10.0.0.1"), \
                patch.object(cap.kb_service, "_qdrant_api_key", return_value="test"), \
                patch.object(cap.urllib.request, "urlopen", side_effect=[
                    unittest.mock.MagicMock(__enter__=unittest.mock.MagicMock(return_value=io.BytesIO(json.dumps(p).encode())),
                                            __exit__=unittest.mock.MagicMock(return_value=False)) for p in payloads]) as q:
            self.assertEqual(cap._qdrant(), {"collection_count": 1, "points": 7, "vectors": 3})
            self.assertEqual(q.call_count, 2)

    def test_storage_dedupes_device_and_mount(self):
        rows = {"mysql-x": {"node": "node-a", "deployment": "mysql"},
                "redis-x": {"node": "node-b", "deployment": "redis"}}
        df = "Filesystem 1B-blocks Used Available Capacity Mounted on\n/dev/sda 100 40 60 40% /\n"
        with patch.object(cap, "_command", return_value=df):
            out = cap._storage(rows)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["total_bytes"], 100)
        same_node = {"mysql-x": {"node": "node-a", "deployment": "mysql"},
                     "redis-x": {"node": "node-a", "deployment": "redis"}}
        with patch.object(cap, "_command", return_value=df):
            self.assertEqual(len(cap._storage(same_node)), 1)

    def test_cluster_rollup_missing_usage_is_null(self):
        pods = json.dumps({"items": [pod("mysql-a"), pod("mysql-b")]})
        deps = json.dumps({"items": [{"metadata": {"name": "mysql"}}]})
        with patch.object(cap, "_command", side_effect=[pods, deps, ""]):
            rows, _ = cap._cluster()
        row = cap._row_for(rows, "mysql")
        self.assertEqual(row["replicas"], 2)
        self.assertEqual(row["restarts"], 4)
        self.assertEqual(row["cpu_request_cores"], 0.5)
        self.assertIsNone(row["cpu_used_cores"])

    def test_cache_singleflight_and_partial_errors_sanitized(self):
        deploy = json.dumps({"items": [{"metadata": {"name": "mysql"}}]})
        pods = json.dumps({"items": [pod("mysql-a")]})
        calls = []

        def command(*args, **kwargs):
            calls.append(args)
            if "df" in args:
                return "/dev/sda 100 40 60 40% /\n"
            return pods if "pods" in args else deploy

        def run(name, deployment):
            calls.append(name)
            if name == "mysql":
                return name, {"logical": None}, "MYSQL_UNAVAILABLE"
            return name, {"logical": None}, None

        with patch.object(cap, "_command", side_effect=command), \
                patch.object(cap, "_collect", side_effect=run):
            with patch.object(cap, "TIMEOUT", 0.5):
                first = cap.snapshot()
                second = cap.snapshot()
        self.assertIs(first, second)
        self.assertEqual(calls.count("mysql"), 1)
        self.assertIn("MYSQL_UNAVAILABLE", first["warnings"])
        self.assertEqual(first["services"][0]["name"], "mysql")
        self.assertIsInstance(first["services"], list)
        self.assertNotIn("secret", json.dumps(first))

    def test_collector_sanitizes_exceptions(self):
        with patch.object(cap, "_mysql", side_effect=RuntimeError("password=secret")):
            name, result, warning = cap._collect("mysql", "mysql")
        self.assertEqual(warning, "MYSQL_UNAVAILABLE")
        self.assertIsNone(result["logical"])

    def test_timeout_returns_code_without_raw_error(self):
        import time
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = executor.submit(time.sleep, 0.2)
        with patch.object(cap, "TIMEOUT", 0.01):
            done = list(cap.concurrent_done([future]))
        executor.shutdown(wait=False)
        self.assertEqual(done, [])

    def test_kubernetes_failure_is_stable_code(self):
        with patch.object(cap, "_command", side_effect=RuntimeError("token=secret")):
            out = cap.snapshot()
        self.assertEqual(out["services"], {})
        self.assertEqual(out["warnings"], [{"code": "KUBERNETES_UNAVAILABLE"}])
        self.assertNotIn("secret", json.dumps(out))
