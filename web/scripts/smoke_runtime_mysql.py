#!/usr/bin/env python3
"""Live shared-MySQL smoke checks; defaults to an explicit isolated database."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["YATTERRA_MYSQL_DATABASE"] = os.environ.get(
    "YATTERRA_MYSQL_DATABASE", "yatterra_migration_test")
for name in ("fleet", "scan", "pwa_alerts", "usage", "feature", "maintenance"):
    os.environ["YATTERRA_%s_BACKEND" % name.upper()] = "mysql"

import fleet_monitor
import scan_svc
import pwa_alerts
import runtime_db
import usage_store
import feature_store
from tests.test_feature_store import _group, _platform


def usage_row(ts):
    row = {c: 0.0 for c in usage_store._INT_COLS}
    row.update(group_name="smoke", ts=ts, dt=10.0, mem_gib=2.0,
               gpu_mem_mib=1024.0, gpu_util_sum=3.0,
               cpu_core_seconds=1.25, mem_gib_seconds=2.5,
               gpu_mem_gib_seconds=0.125, gpu_compute_card_seconds=0.25)
    return row


def main():
    fleet = fleet_monitor.Store(backend="mysql")
    fleet.initialize()
    for i in range(5):
        fleet.append({"id": "smoke", "timestamp": 1000 + i,
                      "status": "online", "data": {}})
    assert len(fleet.history("smoke", 1000, 1004, 3)) == 3
    assert fleet.latest("smoke")["timestamp"] == 1004

    scan_svc.init_db()
    with runtime_db.tx("scan") as (_cn, cur):
        cur.execute("DELETE FROM rt_scan_finding WHERE fingerprint='smoke-finding'")
    finding = {"fingerprint": "smoke-finding", "check": "smoke", "severity": "low",
               "title": "smoke", "file": "/tmp/smoke", "line": 1,
               "snippet": "smoke", "detail": "smoke", "scope": "host",
               "category": "smoke"}
    assert scan_svc._persist([finding], 1000)[0] == 1
    assert scan_svc._persist([finding], 1001)[0] == 0
    assert abs(scan_svc.list_findings(q="smoke")["items"][0]["last_seen"] - 1001) < 1e-6

    pwa_alerts.init_db()
    with runtime_db.tx("pwa_alerts") as (_cn, cur):
        cur.execute("DELETE FROM rt_alert_event WHERE event_key IN ('smoke-event','smoke-broadcast')")
    payload = {"title": "smoke", "body": "smoke"}
    assert pwa_alerts._claim_alert("smoke-event", "event", "smoke", payload, [])
    assert not pwa_alerts._claim_alert("smoke-event", "event", "smoke", payload, [])
    assert not [e for e in pwa_alerts.list_events("smoke-reader")[0]
                if e["event_key"] == "smoke-event"]
    assert pwa_alerts._claim_alert("smoke-broadcast", "broadcast", "smoke", payload, None)
    assert any(e["event_key"] == "smoke-broadcast"
               for e in pwa_alerts.list_events("smoke-reader")[0])

    usage = usage_store.UsageStore(backend="mysql")
    usage.initialize()
    for _ in range(2):
        usage.write_tick([usage_row(1000)], 1000)
    with runtime_db.connect("usage") as cn, cn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS n FROM rt_usage_samples WHERE group_name='smoke'")
        assert cur.fetchone()["n"] == 1
        cur.execute("SELECT cpu_core_seconds FROM rt_usage_hourly WHERE group_name='smoke'")
        assert cur.fetchone()["cpu_core_seconds"] == 1.25

    os.environ["YATTERRA_FEATURE_BACKEND"] = "mysql"
    features = feature_store.FeatureStore()
    features.initialize()
    tick = ([_group(1000.0)], _platform(1000.0))
    features.write_tick(*tick, 1000.0, 1000.0)
    features.write_tick(*tick, 1000.0, 1000.0)
    assert features.summary(1000.0, 4600.0)[0][0]["n_samples"] == 1
    assert features.pressure_series(1000.0, 4600.0)[0]["gpu_avg"] == 0.1

    import maintenance_store
    maintenance = maintenance_store.MaintenanceStore(backend="mysql")
    incident = maintenance.ingest(source="smoke", source_key="smoke",
                                 fingerprint="smoke", category="pod",
                                 resource="smoke", summary="smoke")
    iid = incident if isinstance(incident, str) else incident["id"]
    version = maintenance.get_incident(iid)["version"]
    assert maintenance.update_incident(iid, version, plan={"smoke": True})
    assert not maintenance.update_incident(iid, version, status="planned")
    assert maintenance.detail(iid)["incident"]["plan"] == {"smoke": True}
    print("PASS: fleet, scan, pwa_alerts, usage, feature, maintenance live MySQL smoke checks")


if __name__ == "__main__":
    main()
