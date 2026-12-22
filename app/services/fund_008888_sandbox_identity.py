"""008888 独立演练的目录、日期和账户边界。这里没有正式派发或重跑权限。"""

import re
from datetime import date
from pathlib import Path

from app.services.fund_008888_daily_scope import CODE
from app.services.fund_exposure_common import PROJECT, read
from app.services.fund_f03_preparation import scope_of

BASE = PROJECT / ".local-runs/daily-recovery/reports"


def require(test, key):
    if not test:
        raise ValueError("FRESH_" + key)


def folder(day, name):
    require(date.fromisoformat(day).isoformat() == day and day >= "2026-12-21"
            and re.fullmatch(r"[a-z][a-z0-9-]{2,11}", name), "NAME")
    root = BASE / day / "008888-fresh" / name
    require(root.resolve() == root and root.drive.upper() == "D:", "DIRECTORY")
    return root


def bound(batch, state=None):
    batch = Path(batch)
    require(batch.name == "batch" and batch == batch.resolve()
            and batch.parent == folder(batch.parents[2].name, batch.parent.name), "BATCH_PATH")
    path = batch / "run.json"
    require(path.resolve() == path, "BATCH_LINK")
    current = read(path)
    require((state is None or state == current) and current.get("sandbox_008888") == "FRESH_V1", "IDENTITY")
    scope = scope_of(current)
    require(scope.fund_code == CODE and scope.cutoff[:10] == batch.parents[2].name
            and scope.batch_id and not current.get("independent_rerun"), "SCOPE")
    return current
