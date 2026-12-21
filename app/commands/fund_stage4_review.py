"""阶段 4 的只读验收。固定日期的历史样本与实际预取分开重读，不签发用途凭据。"""

import argparse
import json
from datetime import datetime
from hashlib import sha256

from app.commands import fund_daily_f03_review as f03
from app.commands import fund_daily_ready as ready
from app.commands.fund_stage3_review import ROOT, load
from app.integrations.market_fund_reports import read_source
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_evidence_quotes import provider_symbol
from app.services.fund_exposure_common import now, read
from app.services.fund_f03_impact import require
from app.services.fund_f03_rating import plan_rating
from app.services.fund_news_identity import _profile
from app.services.fund_ready_account import AccountReaders
from app.services.fund_ready_index_precision import owner_id
from app.services.fund_ready_sources_receipts import original, permission, receipt, receipt_id, request, validate
from app.services.fund_stage4_notices import REVIEWED
from app.services.fund_workflow_materials import workflow_root
from app.services.prediction_trial_v2 import storage_check

OUT = ROOT / "stage4-review.json"
PINS = {
    "stage4-prefetch": "139f0dbbbcb8a6faacebdc116b14a6942251779d0ad488ed40d8330236efb25b",
    "stage3-review": "ce58615fb5232dda73408c2b8ed606ebff15c94ee45f69d9aafd322fe001baab",
    "r02-storage": "46917a1bd37be489860f6903eb73ee9446a4698dfed74ac6ee13f925bd746e57",
}


def _shared(record):
    proof = record["payload"]
    repeat = proof["repeat"]
    require(
        proof["one_base"]
        and not proof["historical_files_replaced"]
        and repeat["complete"]
        and not repeat["published_bytes"]
        and not repeat["objects_created"]
        and not repeat["references_created"]
        and repeat["reference_hits"] == 4
        and len(proof["restored_file_sha256"]) == 4
        and proof["restored_file_sha256"] == {k: v["file_sha256"] for k, v in proof["originals"].items()},
        "STAGE4_SHARING",
    )
    return dict(historical_proof="r02-storage", base=proof["one_base"], restored=4, repeat_added_bytes=0)


def _actual(report):
    items = report["summary"]["items"]
    require(
        report["request_count"] == 4
        and not report["recheck_requests"]
        and report["rerun_equal"]
        and len(items) == len({i["locator"] for i in items}) == 4
        and sum(len(i["consumers"]) for i in items) == 6,
        "STAGE4_PREFETCH",
    )
    verified = {}
    from app.db.session import get_engine

    with get_engine().begin() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        instant = now()
        grant = permission(connection, instant)
        for item in items:
            symbol, period = item["symbol"], item["period"]
            source = receipt(item["locator"])
            require(
                item["observed"]
                and receipt_id(source) == item["locator"]
                and source["sha256"] == item["raw_sha256"]
                and source["received_at"] == item["received_at"]
                and source["params"]["ts_code"] == provider_symbol(symbol) == item["provider_symbol"]
                and period == "2026-12-17"
                and "2026-12-17T17:00:00+08:00" <= item["received_at"] < report["summary"]["cutoff"],
                "STAGE4_RECEIPT",
            )
            validate(source, request(symbol, period), grant, instant)
            raw = original(source)
            verified[symbol] = dict(
                consumers=item["consumers"],
                bytes=len(raw),
                observed_at=item["received_at"],
                status=item["status"],
                reason=item.get("reason"),
            )
    require(
        set(verified) == {"000300.SH", "000905.SH", "980017.SZ", "000171.SH"}
        and verified["000171.SH"]["status"] == "PENDING"
        and not report["released"],
        "STAGE4_MAPPING",
    )
    return dict(verified=verified, consumers=6, requests=4, repeat_requests=0, production_use=0)


def _notices(report):
    """仅复查旧目录的签名和管理人，不改时间，不为旧批次出具新目录凭据。"""
    root = workflow_root() / "news"
    results = {}
    for code, (article, manager, checksum, tokens, other) in REVIEWED.items():
        old = report["notices"][code]
        raw_ref = read(root / "body-receipts" / code / (article + ".json"))
        raw = read_source(root, raw_ref)
        body = json.loads(raw)["data"]
        require(
            old["unresolved_in_old_ledger"] == [article]
            and raw_ref["sha256"] == sha256(raw).hexdigest() == checksum
            and _profile(code)["management_company_name"] == manager
            and body["art_code"] == article
            and manager in body["notice_title"]
            and all(word in "".join(body["notice_content"].split()) for word in tokens)
            and not old["production_accepted"],
            "STAGE4_NOTICE",
        )
        results[code] = dict(
            article=article, old_body_match=True, other_share=other, terms_accepted=False, fresh_catalog_required=True
        )
    return results


def _plans(report):
    from app.services.fund_evidence_index import Scope

    readers = AccountReaders(ready.LOCAL)
    owner = digest(owner_id())
    result = {}
    for code, cutoff in report["cutoffs"].items():
        scope = Scope(owner, code, "stage4-preview-20261217", cutoff)
        require(readers.positions(scope)["positive"], "STAGE4_HOLDING")
        options = readers.rating_options(scope)
        options.pop("dossier_ref", None)
        plan = plan_rating(code, datetime.fromisoformat(cutoff).date(), **options)
        gaps = plan["missing_dates"]
        contract = plan["maintenance"]["contract"]
        if code == "002112":
            require(
                len(gaps["term_deposit_after_tax"]) == 725
                and gaps["equity_index"] == gaps["bond_index"] == ["2026-11-27", "2026-11-30"]
                and contract["research_dates"]["count"] == 726,
                "STAGE4_CONTRACT",
            )
        elif code == "008888":
            require(
                gaps["official_benchmark"] == report["terms"]["contracts"][code]["official_missing"]
                and all(len(gaps["dividend:" + peer]) == 726 for peer in ("012630", "012970")),
                "STAGE4_CHIP",
            )
        else:
            require(all(len(gaps[k]) == 729 for k in ("ndx", "cny_fixing", "cash_rate")), "STAGE4_US")
        result[code] = dict(
            cutoff=cutoff,
            month=plan["rating_month"],
            positive=True,
            missing=plan["missing"],
            gap_counts={k: len(v) for k, v in gaps.items()},
            dates_hash=digest(gaps),
            maintenance=plan["maintenance"],
            ready=plan["ready"],
        )
    return result


def run(save=False):
    since = "2026-12-17T00:00:00+08:00"
    storage_check(since)
    data = {k: load(ROOT / (k + ".json"), v, 512 * 1024) for k, v in PINS.items()}
    older = data["stage3-review"]
    replay = f03.historical()
    require(
        replay["mapped"] == 216 and replay["output_cells"] == 1512 and replay["old_reuse_matched"] == 109,
        "STAGE4_REPLAY",
    )
    checks = f03.review()
    report = dict(
        mode="20261217_READ_ONLY",
        inputs=PINS,
        market_requests_on_review=0,
        production_writes=0,
        release_approved=False,
        T04=_shared(data["r02-storage"]),
        domestic=_actual(data["stage4-prefetch"]),
        original_notices=_notices(older),
        rating=_plans(older),
        historical=replay,
        isolated={k: v for k, v in checks.items() if k.startswith("T")},
    )
    report = json.loads(canonical(report))
    report["content_hash"] = digest(report)
    raw = canonical(report).encode()
    require(OUT.resolve() == OUT and len(raw) < 65536, "STAGE4_OUTPUT")
    storage_check(since)
    if save and not OUT.exists():
        with OUT.open("xb") as fp:
            fp.write(raw)
    if OUT.exists():
        require(load(OUT, sha256(raw).hexdigest(), 65536) == report, "STAGE4_READBACK")
    return dict(
        checked_at=now().isoformat(),
        read_back=OUT.exists(),
        bytes=len(raw),
        sha256=sha256(raw).hexdigest(),
        reviewed=216,
        verified_raw=len(report["domestic"]["verified"]),
        release_approved=False,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", action="store_true", help="仅首次保存，已有结果只读回。")
    print(canonical(run(parser.parse_args().save)))
