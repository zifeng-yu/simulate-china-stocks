"""Single current pool workflow, with effective dates and retained historical facts."""

from pathlib import Path

from china_stock_sim.market.contracts import session_date
from china_stock_sim.market.preparation import Preparation
from china_stock_sim.market.repository import timestamp
from china_stock_sim.market.service import MarketDataService
from china_stock_sim.market.settings import load_market_settings
from china_stock_sim.market.update import import_preparation


def prepare_pool(root: Path, as_of: str, *, download=False, repair=False, force=False, **options):
    """First pool or month-end successor. Failure never removes the active pool."""
    load_market_settings(root)
    as_of = session_date(as_of)
    service = MarketDataService(root)
    active = service.pool(as_of)
    if active.state == "CORRUPT":
        return {"state": "NEEDS_DATA_REVIEW", "active_pool": active.as_dict(),
                "reason": "当前应生效股票池的依据损坏，须先修复；不能按首次建池重选"}
    effective = as_of
    if active.ready:
        if not force:
            month_end = service.calendar_operation("is_month_end", as_of)
            if not month_end.ready:
                return {"state": "WAITING_CALENDAR", "active_pool": active.as_dict()}
            if not month_end.data or active.data["date"] == as_of:
                return {"state": "UNCHANGED", "active_pool": active.as_dict()}
        following = service.calendar_operation("next_session", as_of)
        if not following.ready:
            return {"state": "WAITING_CALENDAR", "active_pool": active.as_dict()}
        effective = following.data
    clock = options.get("clock", timestamp)
    if active.ready and effective > as_of:
        def publish_selection():
            return import_preparation(root, as_of=as_of, effective_from=effective,
                                      selection_only=True, publication_clock=clock)
        options["publish_selection"] = publish_selection
    prepared = Preparation(root, as_of, download=download, repair=repair, **options).run()
    if prepared.get("price_ready") and prepared.get("pool", {}).get("selected"):
        imported = import_preparation(root, as_of=as_of, effective_from=effective, publication_clock=clock)
        return {"state": "POOL_PREPARED", "effective_from": effective,
                "run_id": prepared["run_id"], "import": imported, "preparation": prepared}
    if prepared.get("shared_pool"):
        return {"state": "POOL_PUBLISHED_PENDING_INPUTS", "effective_from": effective,
                "publication": prepared["shared_pool"], "preparation": prepared}
    return {"state": "KEEP_PREVIOUS" if active.ready else "WAITING_DATA",
            "active_pool": active.as_dict(), "preparation": prepared}


def prewarm_month_end_history(root, target, *, clock, budget_seconds, provider=None):
    """Stage only completed session-bar source objects. Evening selection verifies them again."""
    from datetime import timedelta
    from time import monotonic

    from china_stock_sim.config import local_path
    from china_stock_sim.market.contracts import aware_time
    from china_stock_sim.market.preparation import (
        SHANGHAI,
        load_preparation_config,
        preparation_identity,
        preparation_lock,
    )
    from china_stock_sim.market.providers import BaoStockProvider, ProviderError
    from china_stock_sim.market.repository import MarketRepository
    from china_stock_sim.market.storage import ResponseCache, digest, read_json, write_json

    now = clock().astimezone(SHANGHAI)
    if now.date().isoformat() != target or not 9 <= now.hour < 18:
        return None
    cutoff = now.isoformat()
    service = MarketDataService(root)
    on_end = service.calendar_operation("is_month_end", target, knowledge_cutoff=cutoff)
    if not on_end.ready or not on_end.data:
        return None
    window = service.calendar_operation("window", target, size=20, knowledge_cutoff=cutoff)
    if not window.ready or len(window.data) != 20 or window.data[-1] != target:
        return None
    config = load_preparation_config(root)
    normal = config["request_timeout_seconds"]
    if budget_seconds < normal or not service.pool(target, knowledge_cutoff=cutoff).ready:
        return None
    provider = provider or BaoStockProvider(timeout=normal)
    identity = preparation_identity(config, provider, target)
    run = target + "-" + digest(identity)[:16]
    cache = ResponseCache(local_path(root, "data/raw/baostock"))
    path = local_path(root, f"data/state/preparation/{run}/prewarm.json")
    deadline = monotonic() + budget_seconds
    with preparation_lock(root):
        progress = read_json(path) if path.is_file() else {"target": target, "run_id": run, "units": {}}
        dispatched = 0
        completed = 0
        for session in window.data[:-1]:
            query = {"provider": provider.provider_id, "adapter_version": provider.adapter_version,
                     "query": "session_bars", "params": {"date": session}, "vintage": run}
            key = digest(query)
            old = progress["units"].get(session, {})
            reference = old.get("raw_ref", "")
            if ((cache.directory / f"{key}.json").is_file() or old.get("state") == "CAPTURED"
                    and old.get("request_id") == key and reference and local_path(root, reference).is_file()):
                completed += 1
                continue
            if old.get("next_retry_at", "") > cutoff:
                continue
            if deadline - monotonic() < normal or dispatched >= 2:
                continue
            dispatched += 1
            try:
                raw = provider.fetch("session_bars", {"date": session})
                if (raw["provider"] != provider.provider_id or raw["adapter_version"] != provider.adapter_version
                        or aware_time(raw["fetched_at"]) > clock() or not raw["rows"]
                        or not all(row.get("date") == session for row in raw["rows"])):
                    raise ValueError("历史批次与已结束交易日不符")
                # Selection membership, exclusions, and source contents are fully verified by the evening consumer.
                reference = MarketRepository(root).save_raw(raw)
                progress["units"][session] = {"state": "CAPTURED", "request_id": key, "raw_ref": reference,
                                              "fetched_at": raw["fetched_at"]}
                completed += 1
            except (ProviderError, ValueError, KeyError, OSError) as exc:
                delay = max(60, getattr(exc, "retry_after_seconds", 0) or 0)
                progress["units"][session] = {"state": "PENDING", "request_id": key,
                        "category": getattr(exc, "category", None) or type(exc).__name__,
                        "next_retry_at": (clock() + timedelta(seconds=delay)).isoformat()}
            write_json(path, progress)
        return {"state": "READY" if completed == len(window.data)-1 else "PARTIAL",
                "session": target, "completed_sessions": completed, "requests_this_run": dispatched}
