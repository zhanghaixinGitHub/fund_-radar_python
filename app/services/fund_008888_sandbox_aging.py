"""从已登记的合并半年报原页重算应收账龄，仅作经营背景，不改变本轮签收。"""

import re
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from hashlib import sha256

from app.services import fund_008888_exposure as exposure
from app.services import fund_008888_operations_watch as operations
from app.services.direction_1d_protocol import digest
from app.services.fund_008888_sandbox_identity import CODE, bound, require
from app.services.fund_exposure_common import read
from app.services.fund_f03_preparation import scope_of

REPORTS = {"688012.SH": ("中微公司", "1225482884", 131), "688072.SH": ("拓荆科技", "1225486631", 155)}
NUMBER = r"([0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{2})"


def _compare(text, net):
    head = "5、应收账款(1)按账龄披露√适用□不适用单位：元币种：人民币账龄期末账面余额期初账面余额"
    require(text.count(head) == 1, "AGING_HEADER")
    _, table = text.split(head)
    section, separator, rest = table.partition("(2)按坏账计提方法分类披露")
    require(separator and "账面余额坏账准备账面价值" in rest, "AGING_ALLOWANCE")
    short = re.match("1年以内（含1年）" + NUMBER * 2, section)
    total = re.search("合计" + NUMBER * 2 + "$", section)
    require(short and total, "AGING_ROWS")
    rows = []
    for i in (1, 2):
        gross, recent = (Decimal(x[i].replace(",", "")) for x in (total, short))
        require(0 < recent <= gross, "AGING_VALUE")
        if i == 1:
            allowance = gross - Decimal(net)
            require(allowance >= 0 and f"{allowance:,.2f}" in rest and f"{Decimal(net):,.2f}" in rest,
                    "AGING_NET")
        old = gross - recent
        rows.append([f"{old / 100_000_000:.4f}", f"{old * 100 / gross:.3f}"])
    return rows


def _one(code, index, statements, cutoff):
    name, key, number = REPORTS[code]
    row = statements["companies"][code]
    report, = [r for r in index["sources"][code]["financials"] if r["values"]["endDate"] == "2026-06-30"]
    require(row["name"] == name and report["id"] == key and "半年度报告" in report["title"], "AGING_ISSUER")
    operations._catalog(dict(name=name, code=code), report, cutoff)
    raw, ref = exposure.lookup_original(report["url"], "pdf", 20_000_000, version=key)
    require(ref == report["original"] and sha256(raw).hexdigest() == ref["sha256"] == row["reports"]["previous"]
            and len(raw) == ref["byte_count"], "AGING_DOCUMENT")
    with operations.PDF_LOCK, exposure.document_pdfium(raw) as doc:
        require(len(doc) == report["pages"] and number <= len(doc), "AGING_PAGE")
        with closing(doc[number - 1]) as page, closing(page.get_textpage()) as content:
            text = exposure._text(content.get_text_bounded())
    current, start = _compare(text, row["receivables"]["previous_cny"])
    return dict(name=name, june=current, opening=start, document=key, page=number, sha256=ref["sha256"])


def verify(batch, state):
    scope = scope_of(bound(batch, state))
    cutoff = datetime.fromisoformat(scope.cutoff)
    ledger = read(batch / "supplement-funds" / f"{CODE}.json")
    require(ledger["job_id"] == scope.batch_id and ledger["fund_code"] == CODE
            and ledger["window"] == state["window"], "AGING_SCOPE")
    rows, gaps = [], []
    try:
        row, = [r for r in ledger["items"] if r["field"] == "analysis_operations"]
        statements = row["observations"]["local_checks"]["statements"]
        index = exposure._local(exposure.ISSUERS)
        require(statements["version"] == digest([statements["companies"], statements["summary"]])
                and statements["summary"]["period"] == "2026-09-30" and digest(index) == exposure.ISSUER_REFS
                and index["fundCode"] == CODE and datetime.fromisoformat(index["storage"]["checked_at"]) <= cutoff,
                "AGING_VERSION")
    except exposure.INVALID:
        index = None
    for code in REPORTS:
        try:
            require(index, "AGING_INDEX")
            rows.append(_one(code, index, statements, cutoff))
        except exposure.INVALID:
            gaps.append(code)
    return dict(as_of="2026-06-30", opening_date="2025-12-31", verified=len(rows) == 2, rows=rows, missing=gaps,
                columns="超过一年应收账款账面余额（亿元）、占全部应收账款账面余额的比例（%）",
                limits="已核半年报合并口径，未扣坏账准备。仅作历史背景，不能推断三季度账龄、逾期或逐单回款。",
                prediction_eligible=False, formal=False)
