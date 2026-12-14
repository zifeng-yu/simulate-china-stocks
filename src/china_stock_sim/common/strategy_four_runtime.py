"""Opt-in for a separately registered S4 account in the existing workflow."""

import tomllib

from china_stock_sim.config import local_path, valid_account_label

DEFAULT_SECONDS = 120
MAX_SECONDS = 300
DECISION_RESERVE = 30
LOCAL_CONFIG = "configs/strategy-four.local.toml"


def options(settings):
    value = settings.raw.get("strategy_four")
    try:
        path = local_path(settings.root, LOCAL_CONFIG)
        if path.is_file():
            if value is not None or path.stat().st_size > 4096:
                raise ValueError("S4_CONFIGURATION_INVALID")
            with path.open("rb") as stream:
                value = tomllib.load(stream)
    except (OSError, ValueError):
        raise ValueError("S4_CONFIGURATION_INVALID") from None
    if value is None:
        return None
    if (
        not isinstance(value, dict)
        or set(value) - {"enabled", "account_id", "budget_seconds"}
        or type(value.get("enabled")) is not bool
    ):
        raise ValueError("S4_CONFIGURATION_INVALID")
    if not value["enabled"]:
        return None
    account = value.get("account_id")
    seconds = value.get("budget_seconds", DEFAULT_SECONDS)
    if (
        not valid_account_label(account)
        or account in {a.id for a in settings.accounts}
        or type(seconds) is not int
        or not DECISION_RESERVE + 1 <= seconds <= MAX_SECONDS
    ):
        raise ValueError("S4_CONFIGURATION_INVALID")
    return account, seconds
