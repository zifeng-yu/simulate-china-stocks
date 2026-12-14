"""Small, read-only presentation of one target's accounting evidence."""
import json
import math
from datetime import timedelta

from china_stock_sim.common.fees import aware_time
from china_stock_sim.runtime.net_time import read_target_net


def _seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _display_minutes(value):
    rounded = f"{value / 60:.2f}"
    for limit in (90, 150):
        if rounded == f"{limit:.2f}" and value != limit * 60:
            return ("略高于" if value > limit * 60 else "略低于") + str(limit)
    return rounded


def timing_text(metric):
    unknown = "业务净用时待核，缺本目标计时证据 · 150分钟可接受线与90分钟争取目标均待核"
    if (not isinstance(metric, dict) or metric.get("budget_seconds") != 5400
            or metric.get("measurement_scope", "workflow_net_runtime") != "workflow_net_runtime"):
        return unknown
    lo, hi, net = (metric.get(k) for k in ("lower_seconds", "upper_seconds", "net_seconds"))
    state = metric.get("state")
    delivered = metric.get("delivery_complete") is True
    if state == "EXACT" and all(_seconds(v) for v in (net, lo, hi)) and lo == net == hi:
        duration = f"业务净用时 {_display_minutes(net)} 分钟"
    elif state == "BOUNDED" and _seconds(lo) and _seconds(hi) and lo <= hi and net is None:
        duration = f"业务净用时 {_display_minutes(lo)} 至 {_display_minutes(hi)} 分钟"
    else:
        return ("已交付 · " if delivered and state == "UNAVAILABLE" else "") + unknown
    verdict = metric.get("within_time_budget")
    if delivered:
        status = "已交付"
        acceptable = ("在150分钟可接受线内" if hi <= 9000 else
                      "超过150分钟可接受线" if lo > 9000 else "150分钟可接受线待核")
    else:
        status = "交付尚未证实"
        acceptable = "超过150分钟可接受线" if lo > 9000 else "150分钟可接受线待定"
    if verdict is False and lo > 5400:
        stretch = "超过90分钟争取目标"
    elif delivered and verdict is True and hi <= 5400:
        stretch = "达到90分钟争取目标"
    else:
        stretch = "90分钟争取目标待核" if delivered else "90分钟争取目标待定"
    return f"{duration} · {status} · {acceptable}，{stretch}"


def _closed_dashboard_summary(root, day, target, now):
    path = root / "reports/dashboard-snapshots/native-delivery-context.json"
    if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        return None
    with path.open("rb") as stream:
        raw = stream.read(32769)
    if len(raw) > 32768:
        return None
    row = json.loads(raw)
    at = aware_time(row["sampled_at"])
    metric = row.get("net_timing")
    if (row.get("session") == day and row.get("target_session") == target
            and now - timedelta(minutes=5) <= at <= now and row.get("complete") is True
            and row.get("coverage_complete") is True and isinstance(metric, dict)
            and metric.get("measurement_scope") == "workflow_net_runtime"
            and metric.get("delivery_complete") is True and metric.get("budget_seconds") == 5400):
        return metric
    return None


def target_timing(root, day, target, now, *, through=None, delivered=False, dashboard=False):
    """The live dashboard checks delivery. Other surfaces may reuse its fresh closed sample."""
    now = aware_time(now)
    if day and target and not dashboard:
        try:
            cached = _closed_dashboard_summary(root, day, target, now)
            if cached:
                return cached
        except (OSError, ValueError, TypeError, KeyError):
            pass
    if day and target:
        try:
            return read_target_net(root, day, target, now=now, through=through, delivered=delivered)
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return {"state": "UNAVAILABLE", "budget_seconds": 5400, "net_seconds": None,
            "lower_seconds": None, "upper_seconds": None, "within_time_budget": None,
            "delivery_complete": False, "as_of": now.isoformat()}
