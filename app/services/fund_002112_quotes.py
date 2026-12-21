"""002112 已披露前十只境内股票的单日收盘。仅在核准的本版名单内收件、复核。"""

from datetime import datetime

from app.services import fund_008888_quotes as exchange
from app.services.direction_1d_protocol import ZONE
from app.services.fund_evidence_index import stamp
from app.services.fund_ready_sources_receipts import check

CODE = "002112"
SYMBOLS = ("300394.SZ", "300308.SZ", "300502.SZ", "002384.SZ", "688167.SH",
           "300548.SZ", "300570.SZ", "002281.SZ", "300620.SZ", "688668.SH")
FIRST_CUTOFF = datetime(2026, 12, 19, 0, 30, tzinfo=ZONE)
DOMAIN = "LOCAL_002112_QUOTE_V1"
CODEC = ("002112_QUOTE_CN_V1", "EXCHANGE_CLOSE_V1")


def _roster(at):
    from app.services.fund_002112_trial_account import disclosed

    # 同版报告的收取时间、原件摘要及披露顺序都要一致。报告变动后须重新核准范围。
    data = disclosed(at)
    report = data["reports"][CODE]
    symbols = [r["security"] for r in data["watch"]]
    check(data["basis"] == "DISCLOSED_ONLY" and set(data["reports"]) == {CODE}
          and tuple(symbols) == SYMBOLS and stamp(report["received_at"]) <= stamp(at), "WRONG_SHARE")
    return dict(as_of=report["endDate"], symbols=symbols,
                reports={CODE: dict(version=report["id"], received_at=report["received_at"])})


def parse(raw):
    return exchange.parse(raw, symbols=SYMBOLS)


class DebonQuotes(exchange.ChipQuotes):
    """沿用共用行情读取和查变协议。凭据仅供本账号的德邦 C 类本轮使用。"""

    code, symbols, first_cutoff = CODE, SYMBOLS, FIRST_CUTOFF
    domain, codec, section = DOMAIN, CODEC, "debon-first"
    checks, rechecks = "debon-checks", "debon-rechecks"
    roster_at, parser = staticmethod(_roster), staticmethod(parse)

    def task_symbols(self, scope, profile):
        if scope.fund_code != CODE or stamp(scope.cutoff) < stamp(FIRST_CUTOFF):
            return ()
        try:
            check(not profile.get("target_funds") and profile.get("fund_code", CODE) == CODE, "WRONG_SHARE")
            current = self.roster(scope)
            if profile.get("market_portfolio") is not None:
                portfolio = profile["market_portfolio"]
                report = portfolio["reports"][CODE]
                check(stamp(profile["market_cutoff"]) == stamp(scope.cutoff)
                      and [r["security"] for r in portfolio["watch"]] == current["symbols"]
                      and report["id"] == current["reports"][CODE]["version"]
                      and report["endDate"] == current["as_of"], "VERSION_CHANGED")
            return tuple(current["symbols"])
        except exchange.INVALID:
            self.blocked.add(scope.keys()["cutoff"])
            return ()

    def permit(self, scope, task, operation):
        check(task["fund_code"] == scope.fund_code == CODE and stamp(task["information_cutoff"]) == stamp(scope.cutoff)
              and task["field"].startswith("CLOSE:") and task["field"][6:] in self.roster(scope)["symbols"]
              and exchange._owner(CODE) == scope.owner_hash, "DENIED")
        return super().permit(scope, task, operation)


def run(period=None):
    """只重放已绑定的首收回执，不联网也不补签。"""
    return exchange._collect(period, False, book=DebonQuotes)


def acquire(period=None, *, budget=None):
    """只预取本交易日缺少的单证券行情。首收通过后仍需下一批次独立查变。"""
    return exchange._acquire(DebonQuotes, period, budget)
