#!/usr/bin/env python3
"""Settlement daemon: turn metered usage into ledger charges, hourly.

Every closed hour, for every billable group, this daemon multiplies that hour's
physical usage (from ``usage_store``'s hourly buckets) by the current unit
prices and posts the result to the money layer as an idempotent charge.  It is
the only thing that moves money *out* of a balance on a schedule; top-ups move
money in and arrive over HTTP (see ``pay.py``).

Why hourly *closed* buckets, and not the raw 30s samples:

- the raw table only keeps 48h, so settling from it would leave a gap after any
  restart longer than that; the hourly buckets are kept 400 days and are
  recomputed from source, so they are both durable and self-healing;
- a bucket must be *closed* (its hour fully elapsed) before it is billed, or a
  partially-populated hour would be charged early and (being idempotent) never
  corrected.

Crash/restart safety comes from the charge being keyed by
``(group, period, resource)`` in ``billing_charges``: re-settling an hour that
partially succeeded only charges the keys that did not land.

The platform switch ``billing_policy.arrears_limit`` defaults to **off**. While
it is off this daemon does not charge, remind, or stop any workload — arrears
limits nothing. Turning it on (计费总览 / 计费设置) starts charging at the next
closed hour, sends low-balance reminders, and after ``BELOW_ZERO_RUNS``
consecutive runs marks the account suspended and scales the workload to 0.
``YATTERRA_BILLING_AUTO_SUSPEND=0`` still makes that path warn-only. Hours
before the switch was turned on are not back-billed.

Charges come out of each Pod's own quota (``billing_accounts``); the owner's
wallet (``wallet``) is only debited when they *allocate* to the pod.  So a pod
runs dry on its own allocation, independently of every other pod.
"""
import argparse
import fcntl
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import logutil  # noqa: E402
import siteconf  # noqa: E402
from usage_store import UsageStore, HOUR, hour_of  # noqa: E402

LOG = siteconf.path("billing_settle.log")

# Consecutive settle runs an account may sit below zero before auto-suspend
# fires.  Only consulted when auto-suspend is on (which it is by default).
_BELOW_ZERO = {}
BELOW_ZERO_RUNS = 3

# Durable suspend state.  ``_BELOW_ZERO`` keeps its historical {group: count}
# shape; pending retries live separately.  Both are persisted atomically to a
# JSON state file under the state root (env overrides + test-only globals).
_SUSPEND_PENDING = {}
STATE_FILE = None   # optional explicit path override (tests)
STATE_PATH = None   # alias for older callers
_STATE_LOADED_PATH = None
_STATE_LOCK = threading.Lock()

# 余额不足提醒的「重新武装」窗口: 同一 (组, 档位) 每 COOLDOWN_S 最多提醒一次。
# 事件键带窗口号, 所以充值后再次欠费会在新窗口重新提醒(旧的是一次性、永不再报)。
LOW_COOLDOWN_S = int(os.environ.get("YATTERRA_BILLING_LOW_COOLDOWN", "21600"))


def log(msg):
    logutil.write(LOG, f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")


def _state_path():
    for override in (STATE_FILE, STATE_PATH):
        if isinstance(override, (str, os.PathLike)) and str(override).strip():
            return str(override)
    for name in ("YATTERRA_BILLING_STATE", "YATTERRA_BILLING_SETTLE_STATE",
                 "YATTERRA_BILLING_STATE_FILE"):
        val = os.environ.get(name)
        if val and val.strip():
            return val.strip()
    try:
        path = siteconf.path("billing_settle_state.json")
    except Exception:
        return ""
    if isinstance(path, (str, os.PathLike)) and str(path).strip():
        return str(path)
    return ""


def _normalize_pending(rec):
    if not isinstance(rec, dict):
        return None
    try:
        attempts = int(rec.get("attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0
    try:
        since = float(rec.get("since") or 0)
    except (TypeError, ValueError):
        since = 0.0
    try:
        updated = float(rec.get("updated_at") or 0)
    except (TypeError, ValueError):
        updated = 0.0
    return {
        "attempts": max(0, attempts),
        "last_error": str(rec.get("last_error") or "")[:300],
        "since": since,
        "updated_at": updated,
        "stage": str(rec.get("stage") or "stop"),
    }


def _ensure_state_loaded():
    """Load below-zero counters and pending suspend retries once per path.

    Missing/corrupt state is fatal-free (starts empty); the daemon lock remains
    the only writer in production, and the file is replaced atomically.
    """
    global _STATE_LOADED_PATH
    path = _state_path()
    if not path:
        return
    with _STATE_LOCK:
        if _STATE_LOADED_PATH == path:
            return
        _STATE_LOADED_PATH = path
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    below = data.get("below_zero")
    if isinstance(below, dict):
        for group, value in below.items():
            if isinstance(value, dict):
                value = value.get("count", value.get("runs", 0))
            try:
                count = int(value)
            except (TypeError, ValueError):
                continue
            if count > 0 and group not in _BELOW_ZERO:
                _BELOW_ZERO[group] = count
    pending = data.get("suspend_pending")
    if isinstance(pending, dict):
        for group, rec in pending.items():
            norm = _normalize_pending(rec)
            if norm is not None and group not in _SUSPEND_PENDING:
                _SUSPEND_PENDING[group] = norm


def _save_state():
    """Atomically persist counters/pending retries; never raises."""
    path = _state_path()
    if not path:
        return
    payload = {
        "version": 1,
        "updated_at": round(time.time(), 3),
        "below_zero": {str(g): int(c) for g, c in _BELOW_ZERO.items()
                       if int(c) > 0},
        "suspend_pending": {str(g): dict(rec)
                            for g, rec in _SUSPEND_PENDING.items()},
    }
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _record_pending(group, stage, error="", increment=False, now=None):
    ts = time.time() if now is None else now
    rec = _SUSPEND_PENDING.get(group)
    if rec is None:
        rec = {"attempts": 0, "last_error": "", "since": ts,
               "updated_at": ts, "stage": stage or "stop"}
        _SUSPEND_PENDING[group] = rec
    if increment:
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
    if stage:
        rec["stage"] = stage
    if error is not None:
        rec["last_error"] = str(error)[:300]
    rec["updated_at"] = ts
    return rec


def _auto_suspend_enabled():
    """When the arrears switch is on, zero balance suspends unless this is off."""
    val = os.environ.get("YATTERRA_BILLING_AUTO_SUSPEND", "1").strip().lower()
    return val not in ("0", "false", "no", "off")


def _store_fn(name):
    """A real function on billing_store, never a MagicMock auto-attribute."""
    import billing_store
    fn = billing_store.__dict__.get(name)
    return fn if callable(fn) else None


def _arrears_limits_resources():
    """Off unless the store says so. Missing or failing policy stays off."""
    fn = _store_fn("arrears_limits_resources")
    if fn is None:
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _settle_floor():
    fn = _store_fn("settle_floor")
    if fn is None:
        return None
    try:
        return fn()
    except Exception:
        return None


def settle_hours(since, until, actor="settle", dry_run=False):
    """Charge every closed hour bucket in ``[since, until)``.

    Returns ``{"hours": n, "charged_cents": n, "groups": n}``.  ``since``/``until``
    are epoch seconds; only hours that have fully elapsed are considered.
    A live run while the arrears switch is off returns ``skipped`` and posts
    nothing. Dry-run still previews the numbers.
    """
    import billing_core
    import billing_store
    import groups

    if not dry_run and not _arrears_limits_resources():
        return {"hours": 0, "charged_cents": 0, "groups": 0, "skipped": True}

    internal = groups.internal_groups()   # 平台内部组 → 免计费(黑名单模式)
    store = UsageStore()
    now_hour = hour_of(time.time())
    until = min(int(until), now_hour)          # never bill the in-progress hour
    h = hour_of(since)
    prices = billing_store.get_prices()
    charged = 0
    charged_groups = set()
    hours = 0
    while h < until:
        _series, per_group = store.summary(h, h + HOUR, "hour")
        hours += 1
        for row in per_group:
            g = row.get("group_name")
            if not g:
                continue
            if g in internal:
                continue          # 内部组不计费
            acct = billing_store.get_account(g)
            if acct is not None and not int(acct.get("billable") or 0):
                continue
            rows = billing_core.breakdown(row, prices)
            cost = sum(r["cost_cents"] for r in rows)
            if cost <= 0:
                continue
            charged_groups.add(g)
            if dry_run:
                charged += cost
                continue
            charged += billing_store.charge_period(
                g, h, h + HOUR, rows, actor=actor,
                note=f"hour {time.strftime('%Y-%m-%d %H:%M', time.localtime(h))}")
        h += HOUR
    return {"hours": hours, "charged_cents": charged, "groups": len(charged_groups)}


def settle_range(since=None, until=None, actor="settle", dry_run=False):
    """Settle from the last settled hour (or ``since``) up to ``until`` (now)."""
    import billing_store
    now = int(until or time.time())
    if since is None:
        since = billing_store.last_settled() or (now - 2 * HOUR)
        # last_settled() is a period_end (exclusive); start there.
        # Enabling the switch records a floor so earlier hours are not billed.
        floor = _settle_floor()
        if floor:
            since = max(int(since), int(floor))
    if int(since) >= hour_of(now):
        return {"hours": 0, "charged_cents": 0, "groups": 0}
    return settle_hours(int(since), now, actor=actor, dry_run=dry_run)


# ── tiered enforcement ───────────────────────────────────────────
def enforce(accounts=None):
    """Warn / suspend accounts that are out of credit.

    No-op while the arrears switch is off: no reminder and no resource limit.
    When it is on: below ``warn_ratio`` → one push per window; at or below zero
    → alert, and after ``BELOW_ZERO_RUNS`` consecutive runs suspend the pod
    unless ``YATTERRA_BILLING_AUTO_SUSPEND=0``.
    """
    import billing_store
    import billing_core  # noqa: F401  (kept for symmetry / future use)
    import groups

    if not _arrears_limits_resources():
        return {"warned": [], "suspended": [], "skipped": True}

    _ensure_state_loaded()
    internal = groups.internal_groups()
    # An account row can outlive its group (deleted / renamed pod).  Such rows
    # carry a zero balance forever and used to be re-warned every window, so the
    # operator got recurring "余额不足" pushes for a group that does not exist.
    # Skipping them is safe: when groups.json is unreadable we fall back to the
    # old behaviour (no filtering).
    try:
        known = set(groups.load_state().get("groups", {}).keys()) or None
    except Exception:
        known = None
    out = {"warned": [], "suspended": [], "suspend_pending": [],
           "suspend_retried": []}
    rows = accounts if accounts is not None else billing_store.list_accounts()
    auto = _auto_suspend_enabled()
    for acct in rows:
        g = acct.get("group_name")
        if not g or not int(acct.get("billable") or 0):
            continue
        if known is not None and g not in known:
            continue          # 组已不存在 → 遗留账户行, 不提醒/不停机
        if g in internal:
            continue          # 内部组不提醒、不停机
        if acct.get("status") == billing_store.STATUS_CLOSED:
            _BELOW_ZERO.pop(g, None)
            _SUSPEND_PENDING.pop(g, None)
            continue
        balance = int(acct.get("balance_cents") or 0)
        ratio = billing_store.balance_ratio(acct)
        if balance <= 0:
            _BELOW_ZERO[g] = _BELOW_ZERO.get(g, 0) + 1
        else:
            _BELOW_ZERO.pop(g, None)
            # Paid/top-up cancels any pending "stop after suspend" retry.
            _SUSPEND_PENDING.pop(g, None)
        if balance <= 0:
            _notify_low(g, balance, ratio, severe=True)
            out["warned"].append(g)
            status = acct.get("status")
            pending = _SUSPEND_PENDING.get(g)
            if auto and pending is not None:
                # Resume a previously failed suspend/stop attempt.  Only retry
                # when the account is still suspended (or still active because
                # the status write itself failed).
                if status == billing_store.STATUS_ACTIVE:
                    try:
                        billing_store.set_account(g, status=billing_store.STATUS_SUSPENDED)
                    except Exception as exc:
                        _record_pending(g, "suspend",
                                        f"{type(exc).__name__}: {exc}",
                                        increment=True)
                        log(f"auto-suspend {g} retry failed: {type(exc).__name__}: {exc}")
                        out["suspend_pending"].append(g)
                        continue
                    out["suspended"].append(g)
                    log(f"auto-suspend {g} balance={balance} (retry)")
                if status in (billing_store.STATUS_ACTIVE, billing_store.STATUS_SUSPENDED):
                    if _attempt_pending_stop(g, out, retried=True):
                        log(f"auto-stop {g} retry succeeded")
                    else:
                        out["suspend_pending"].append(g)
                        log(f"auto-stop {g} retry failed: "
                            f"{(_SUSPEND_PENDING.get(g) or {}).get('last_error', '')}")
            elif auto and _BELOW_ZERO.get(g, 0) >= BELOW_ZERO_RUNS \
                    and status == billing_store.STATUS_ACTIVE:
                try:
                    billing_store.set_account(g, status=billing_store.STATUS_SUSPENDED)
                except Exception as exc:
                    _record_pending(g, "suspend",
                                    f"{type(exc).__name__}: {exc}",
                                    increment=True)
                    log(f"auto-suspend {g} failed: {type(exc).__name__}: {exc}")
                    out["suspend_pending"].append(g)
                    continue
                out["suspended"].append(g)
                log(f"auto-suspend {g} balance={balance}")
                _record_pending(g, "stop", "", increment=False)
                if not _attempt_pending_stop(g, out, retried=False):
                    out["suspend_pending"].append(g)
                    log(f"auto-stop {g} failed: "
                        f"{(_SUSPEND_PENDING.get(g) or {}).get('last_error', '')}")
        elif ratio is not None and ratio < float(acct.get("warn_ratio") or 0.2):
            _notify_low(g, balance, ratio, severe=False)
            out["warned"].append(g)
    _save_state()
    return out


def _attempt_pending_stop(group, out, retried=False):
    """Try scaling the suspended group to 0 and update persisted retry state."""
    rec = _SUSPEND_PENDING.get(group)
    if rec is None:
        rec = _record_pending(group, "stop", "", increment=False)
    rec["attempts"] = int(rec.get("attempts") or 0) + 1
    rec["stage"] = "stop"
    rec["updated_at"] = time.time()
    ok, err = _stop_pod_result(group)
    if ok:
        _SUSPEND_PENDING.pop(group, None)
        if retried:
            out.setdefault("suspend_retried", []).append(group)
            if group not in out.setdefault("suspended", []):
                out["suspended"].append(group)
        return True
    rec["last_error"] = str(err or "stop failed")[:300]
    rec["updated_at"] = time.time()
    return False


def _stop_pod_result(group):
    """Scale a suspended group to 0.  Returns (ok, error_text)."""
    try:
        import lifecycle
        res = lifecycle.stop_group(group)
        if isinstance(res, dict) and res.get("ok"):
            log(f"auto-stop {group} (suspended, scaled to 0)")
            return True, ""
        err = (res.get("error") or res.get("msg")) if isinstance(res, dict) else "unexpected stop result"
        err = str(err or "stop failed")
        log(f"auto-stop {group} failed: {err}")
        return False, err
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        log(f"auto-stop {group} failed: {err}")
        return False, err


def _stop_pod(group):
    """Scale a just-suspended Pod down to 0 so 停机 is real, not just a flag.

    A suspended account whose workload keeps running is toothless (it keeps
    burning quota at a negative balance), and the Pod web entry would stay up —
    which makes the fallback page's「资源已冻结」branch unreachable.  Best-effort:
    any failure is logged and never breaks settlement.
    """
    ok, _err = _stop_pod_result(group)
    return ok


def _notify_low(group, balance, ratio, severe):
    """At most one notification per (group, state) per LOW_COOLDOWN_S window.

    The event key carries a rolling window number, so a group that stays low is
    re-warned each window, and one that tops up then dips again is warned afresh
    (the old key was one-shot forever).
    """
    try:
        import pwa_alerts
        yuan = balance / 100.0
        tip = "已欠费" if severe else "余额偏低"
        body = (f"组「{group}」{tip}：当前余额 ¥{yuan:.2f}"
                + (f"（额度使用 {ratio * 100:.0f}%）" if ratio is not None else "")
                + "。请及时充值，否则资源可能被降级或停机。")
        if severe:
            wallet_hint = _wallet_hint(group)
            if wallet_hint:
                body += wallet_hint
        state = "zero" if severe else "low"
        window = int(time.time() // max(LOW_COOLDOWN_S, 1))
        pwa_alerts.notify_event(
            f"billing-low:{group}:{state}:{window}", group,
            f"余额不足提醒 · {group}", body,
            url=f"/billing?group={group}", kind="billing-low",
        )
    except Exception as exc:
        log(f"notify failed group={group}: {type(exc).__name__}: {exc}")


def _wallet_hint(group, max_show=3):
    """Best-effort suffix pointing the owner(s) at their wallet, for the zero state.

    Money now lives in a per-user wallet and must be *allocated* to this pod, so a
    zero balance is often "wallet still has funds, pod was never topped up".
    Returns "" when nothing useful can be read (never raises).
    """
    try:
        import groups
        import wallet
        owners = (groups.load_state()["groups"].get(group) or {}).get("owners") or []
        parts = []
        for name in owners[:max_show]:
            acct = wallet.get_account(name)
            if not acct:
                continue
            parts.append(f"{name} ¥{int(acct.get('balance_cents') or 0) / 100.0:.2f}")
        if not parts:
            return ""
        tail = " 等" if len(owners) > max_show else ""
        return (f"（所属人钱包余额：{' · '.join(parts)}{tail}，"
                "可在「我的 Pod 额度」把钱包额度分配给该 Pod。）")
    except Exception:
        return ""


def run_once(actor="settle"):
    res = settle_range(actor=actor)
    enf = enforce()
    log(f"settle ok hours={res['hours']} charged={res['charged_cents']}c "
        f"groups={res['groups']} warned={len(enf['warned'])} suspended={len(enf['suspended'])}")
    return res


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="settle once and exit")
    parser.add_argument("--interval", type=int, default=HOUR, help="seconds between runs")
    parser.add_argument("--since", type=int, default=None, help="epoch start (catch-up)")
    parser.add_argument("--until", type=int, default=None, help="epoch end")
    parser.add_argument("--dry-run", action="store_true", help="compute but do not charge")
    args = parser.parse_args()

    os.umask(0o027)
    lock_path = siteconf.path("billing_settle.lock")
    Path(lock_path).parent.mkdir(parents=True, exist_ok=True)

    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.exit(1, "Another billing settle worker owns this lock\n")

        if args.dry_run or args.since is not None or args.until is not None:
            res = settle_range(args.since, args.until, dry_run=args.dry_run)
            log(f"settle(dry={args.dry_run}) hours={res['hours']} "
                f"charged={res['charged_cents']}c groups={res['groups']}")
            return

        stop = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())

        log(f"billing_settle start interval={args.interval}s "
            f"auto_suspend={_auto_suspend_enabled()}")
        while not stop.is_set():
            started = time.monotonic()
            try:
                run_once()
            except Exception as exc:
                log(f"settle failed: {type(exc).__name__}: {exc}")
                if args.once:
                    raise
            if args.once:
                break
            stop.wait(max(5, args.interval - (time.monotonic() - started)))


_ensure_state_loaded()


if __name__ == "__main__":
    main()
