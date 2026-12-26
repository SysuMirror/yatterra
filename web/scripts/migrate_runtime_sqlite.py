#!/usr/bin/env python3
"""Back up and copy a runtime SQLite store into its shared MySQL schema.

Writers for the selected store must be stopped before --apply. The operation is
idempotent; it never deletes destination rows. Dry-run is the default.
"""
import argparse
import hashlib
import importlib
import json
import os
import sqlite3
import sys
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime_db

STORES = {
    "terminal": ("terminal_registry", "terminal_sessions.db"),
    "fleet": ("fleet_monitor", "fleet_metrics.db"),
    "scan": ("scan_svc", "scan_results.db"),
    "pwa_alerts": ("pwa_alerts", "pwa_alerts.db"),
    "maintenance": ("maintenance_store", "maintenance.db"),
    "usage": ("usage_store", "usage_meter.db"),
    "feature": ("feature_store", "features.db"),
}


def backup(source, directory):
    source = Path(source)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = directory / (source.name + "." + stamp + ".bak")
    src = sqlite3.connect("file:%s?mode=ro" % source, uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.chmod(target, 0o600)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    return target, digest


def import_rows(source, module, apply=False):
    src = sqlite3.connect("file:%s?mode=ro" % source, uri=True)
    src.row_factory = sqlite3.Row
    summary = {}
    try:
        # Derived from the module name; needed for the summary (dry-run) too, so
        # it must be bound before the `if apply:` block (else UnboundLocalError).
        store = module.__name__.replace("_store", "").replace("_registry", "").replace("_svc", "").replace("_monitor", "")
        tables = [r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        if apply:
            runtime_db.execute_ddl(store, module.MYSQL_DDL)
            if store == "terminal" and hasattr(module, "Registry"):
                # Existing MySQL tables need columns added before row import.
                module.Registry(path=str(source), backend="mysql")._mysql_migrate()
        context = runtime_db.connect("migration") if apply else nullcontext(None)
        with context as cn:
            for name in tables:
                if store == "terminal" and name == "terminal_restore_locks":
                    summary[name] = 0  # ephemeral leases must never be migrated
                    continue
                columns = [r[1] for r in src.execute("PRAGMA table_info(%s)" % name)]
                quoted = ",".join("`%s`" % c for c in columns)
                rows = src.execute("SELECT * FROM %s" % name).fetchall()
                summary[name] = len(rows)
                if not apply:
                    continue
                with cn.cursor() as cur:
                    placeholders = ",".join(["%s"] * len(columns))
                    updates = ",".join("`%s`=VALUES(`%s`)" % (c, c) for c in columns)
                    sql = "INSERT INTO %s (%s) VALUES (%s) ON DUPLICATE KEY UPDATE %s" % (
                        runtime_db.table(name), quoted, placeholders, updates)
                    for offset in range(0, len(rows), 500):
                        batch = rows[offset:offset + 500]
                        cur.executemany(sql, [tuple(row[c] for c in columns) for row in batch])
                    primary = [r[1] for r in src.execute("PRAGMA table_info(%s)" % name) if r[5]]
                    if primary:
                        keys = ",".join("`%s`" % c for c in primary)
                        source_keys = {tuple(row[c] for c in primary) for row in rows}
                        where = " AND ".join("`%s`=%%s" % c for c in primary)
                        matched = 0
                        for key in source_keys:
                            cur.execute("SELECT 1 FROM %s WHERE %s LIMIT 1" % (runtime_db.table(name), where), key)
                            matched += bool(cur.fetchone())
                        if matched != len(source_keys):
                            raise RuntimeError("primary-key mismatch for %s: source=%d matched=%d" % (
                                name, len(source_keys), matched))
                    else:
                        cur.execute("SELECT COUNT(*) AS n FROM %s" % runtime_db.table(name))
                        count = cur.fetchone()["n"]
                        if count < len(rows):
                            raise RuntimeError("row count mismatch for %s: source=%d destination=%d" % (
                                name, len(rows), count))
    finally:
        src.close()
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("store", choices=STORES)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--backup-dir", type=Path, default=Path("/opt/yatterra/backups/runtime-sqlite"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    module_name, filename = STORES[args.store]
    source = args.source or Path("/opt/yatterra") / filename
    if args.store == "pwa_alerts" and args.source is None:
        source = Path("/opt/yatterra/web") / filename
    if args.store == "fleet" and args.source is None:
        source = Path("/opt/yatterra/web") / filename
    module = importlib.import_module(module_name)
    if args.apply:
        saved, digest = backup(source, args.backup_dir)
        print("backup=%s sha256=%s" % (saved, digest))
    summary = import_rows(source, module, args.apply)
    print(json.dumps({"store": args.store, "applied": args.apply, "tables": summary}, ensure_ascii=False))


if __name__ == "__main__":
    main()
