"""按除息日反查分红目录。只提供清单证据，不写入账本或分红核验时间。"""

import json
import re
from datetime import date, datetime, timedelta
from threading import Lock

from app.services.direction_1d_protocol import ZONE, digest
from app.services.fund_exposure_common import PROJECT, now, read, save
from app.services.fund_f03_nav_source import FIELDS, TS, Pages, SourceIssue, Transport, _ts_rows
from app.services.material_content import location_exists

ROOT = PROJECT / ".local-runs/simulation-recovery/dividend-days"
API = "fund_div"
# 账户巡检已持有跨进程锁。程序内同日查询另行串行，其他日期不必相互等待。
_LOCKS = [Lock() for _ in range(17)]


class _DayPages(Pages):
    """日期反查必须见到明确的分页终点。只有短页、空页均不够。"""

    def __init__(self, *args):
        super().__init__(*args)
        self.lengths = []

    def get(self, source, api, params):
        raw = super().get(source, api, params)
        try:
            body = json.loads(raw)
            if body.get("code") == 0:
                data = body["data"]
                if type(data.get("has_more")) is not bool:
                    raise SourceIssue("PAGINATION_UNVERIFIED")
                # 接口的 count 在非空样本也可能为 0。仅使用声明为总数的字段。
                if "total_count" in data and data.get("total", data["total_count"]) != data["total_count"]:
                    raise SourceIssue("TOTAL_CHANGED")
                rows = data["items"]
                if not isinstance(rows, list) or (params["offset"] != "0" and not rows):
                    raise SourceIssue("TRUNCATED")
                self.lengths.append(len(rows))
        except (ValueError, KeyError, AttributeError, TypeError) as exc:
            raise SourceIssue("FORMAT_CHANGED") from exc
        return raw


def _validate(rows, day, today, lengths):
    symbols = set()
    for row in rows:
        symbol = row.get("ts_code")
        if (not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}\.(OF|SH|SZ)", symbol)
                or row.get("ex_date") != day.strftime("%Y%m%d")):
            raise SourceIssue("WRONG_SHARE_OR_DAY")
        for field in ("ann_date", "imp_anndate"):
            value = row.get(field)
            if value is None:
                continue
            try:
                if not re.fullmatch(r"[0-9]{8}", value) or datetime.strptime(value, "%Y%m%d").date() > today:
                    raise SourceIssue("DIVIDEND_PUBLICATION_UNVERIFIED")
            except (TypeError, ValueError) as exc:
                raise SourceIssue("DIVIDEND_PUBLICATION_UNVERIFIED") from exc
        symbols.add(symbol)
    # 允许同一份额简版和完整版两条记录。跨页重复整行可能挤走其他份额，无法证明完整。
    seen, offset = set(), 0
    for size in lengths:
        page = {digest(row) for row in rows[offset:offset + size]}
        if seen & page:
            raise SourceIssue("PAGINATION_UNVERIFIED")
        seen.update(page)
        offset += size
    if offset != len(rows):
        raise SourceIssue("TRUNCATED")
    return sorted(symbols)


def _check(grant, transport, budget):
    budget()
    if (not grant or grant.source != TS or API not in grant.apis or grant.rate <= 0
            or grant.retention <= 0 or grant.verified.utcoffset() is None or grant.verified > now()
            or not grant.fingerprint):
        raise SourceIssue("NO_PERMISSION")
    if isinstance(transport, Transport):
        if transport.verify_grant is None or transport.verify_grant(grant, API) is not True:
            raise SourceIssue("GRANT_CHANGED")


def _edition(day, grant):
    return digest([day, TS, API, FIELDS[API], grant.fingerprint, "DIVIDEND_DAY_V1"])


def _current(entry, day, at, grant):
    # 近七天以及空目录每天复查。历史正样本每 30 日重查，绝不越过许可留存期限。
    received = datetime.fromisoformat(entry["received_at"])
    if received.utcoffset() is None or not grant.verified <= received <= now():
        raise RuntimeError("DIVIDEND_DAY_RECEIPT_TIME_INVALID")
    observed = received.astimezone(ZONE).date()
    if observed == at.date():
        return True
    if day >= at.date() - timedelta(days=7) or entry["status"] == "EMPTY":
        return False
    return now() < received + timedelta(days=min(30, grant.retention))


def day_evidence(day: date, at: datetime, *, grant, transport, budget) -> dict:
    """调用者只传本人持仓所需的真实除息日。空清单不得单独认定任何份额无分红。"""
    if type(day) is not date or not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("DIVIDEND_DAY_TIME_REQUIRED")
    at = at.astimezone(ZONE)
    clock = now().astimezone(ZONE)
    if day > at.date() or at.date() != clock.date() or at > clock:
        raise ValueError("CURRENT_DIVIDEND_DAY_TIME_REQUIRED")
    with _LOCKS[day.toordinal() % len(_LOCKS)]:
        _check(grant, transport, budget)
        index = ROOT / "current" / (_edition(day, grant) + ".json")
        entry = read(index) if location_exists(index) else None
        reuse = entry is not None and _current(entry, day, at, grant)
        # 仅引用整组已验证的分页。中途失败的回执保留，但下次用新的一组，严禁新旧拼页。
        started = datetime.fromisoformat(entry["started_at"]) if reuse else now()
        requests = 0

        def download(source_grant, api, params):
            nonlocal requests
            if reuse:
                raise RuntimeError("DIVIDEND_DAY_RECEIPT_MISSING")
            requests += 1
            return transport(source_grant, api, params)

        pages = _DayPages(ROOT / "pages", started, {TS: grant}, download, budget)
        rows = _ts_rows(pages, API, {"ex_date": day.strftime("%Y%m%d")}, limit=500)
        symbols = _validate(rows, day, at.date(), pages.lengths)
        timestamps = [datetime.fromisoformat(r["received_at"]) for r in pages.receipts]
        if min(timestamps).astimezone(ZONE).date() != max(timestamps).astimezone(ZONE).date():
            raise SourceIssue("DAY_CHANGED_DURING_PAGINATION")
        result = dict(date=day.isoformat(), symbols=symbols, count=len(rows), status="OK" if rows else "EMPTY",
                      pages=[r["request_sha256"] for r in pages.receipts], received_at=max(timestamps).isoformat())
        proof = digest([result, [r["receipt_sha256"] for r in pages.receipts]])
        pointer = dict(started_at=started.isoformat(), received_at=result["received_at"],
                       proof_sha256=proof, status=result["status"])
        _check(grant, transport, budget)
        if reuse:
            if pointer != entry:
                raise RuntimeError("DIVIDEND_DAY_RECEIPT_CHANGED")
        else:
            save(index, pointer, replace=True)
            if read(index) != pointer:
                raise OSError("DIVIDEND_DAY_INDEX_READBACK_FAILED")
        return dict(result, proof_sha256=proof, network_requests=requests)
