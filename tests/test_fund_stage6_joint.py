"""第六阶段同批联测。只用进程管道交接合成数据，Java 不连接数据库，Vue 不调用网络。"""

import json
import os
import subprocess
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

import pytest
from app.commands.fund_stage6_review import joint
from app.services import fund_f04_release as release
from app.services import fund_stage6_close as closing
from app.services import fund_stage6_release as transition
from app.services.direction_1d_protocol import canonical, digest
from app.services.fund_daily_analysis import PERIODS

from test_fund_stage6_pipeline import case as case
from test_fund_stage6_pipeline import collect
from test_fund_stage6_pipeline import controlled as controlled
from test_fund_stage6_pipeline import linked as linked
from test_fund_stage6_pipeline import sample as sample

ROOT = Path(__file__).resolve().parents[2]
JAVA = ROOT / "02-java"
VUE = ROOT / "01-vue"
PACKAGE = "com.fundradar.core.advice"


def _invoke(command, folder, packet=None):
    data = None if packet is None else json.dumps(dict(packet, fixtureOnly=True)).encode()
    env = {key: os.environ[key] for key in ("SystemRoot", "PATH") if key in os.environ}
    env.update(TMP=str(folder), TEMP=str(folder), TMPDIR=str(folder), TZ="Asia/Shanghai")
    result = subprocess.run(command, cwd=folder, env=env, input=data, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-950:]
    if packet is not None:
        return json.loads(result.stdout.splitlines()[-1])


@pytest.fixture(scope="session")
def components(tmp_path_factory):
    folder = tmp_path_factory.mktemp("j")
    jdk = Path(os.environ["JAVA_HOME"]).resolve() / "bin"
    assert jdk.is_relative_to(JAVA / ".tools") and folder.drive == ROOT.drive
    report = JAVA / "target/surefire-reports" / f"TEST-{PACKAGE}.HoldingAdviceServiceTests.xml"
    paths = ElementTree.parse(report).find("properties/property[@name='java.class.path']").get("value")
    jars = [Path(path).resolve() for path in paths.split(os.pathsep) if path.endswith(".jar")]
    assert jars and all(p.is_relative_to(JAVA / ".m2/repository") and p.is_file() for p in jars)
    classes = folder / "classes"
    mock = classes / "mockito-extensions"
    mock.mkdir(parents=True)
    (mock / "org.mockito.plugins.MockMaker").write_text("mock-maker-subclass", encoding="ascii")
    cp = os.pathsep.join(map(str, [classes, JAVA / "target/classes", *jars]))
    package = Path(*PACKAGE.split("."))
    advice = JAVA / "src/main/java" / package
    opts = ["-XX:-UsePerfData", f"-Djava.io.tmpdir={folder}", f"-Duser.home={folder}", "-Dfile.encoding=UTF-8"]
    sources = ("DecisionServiceV2", "HoldingAdviceService", "HoldingAdvicePolicy")
    _invoke([jdk / "javac.exe", *["-J" + o for o in opts], "-proc:none", "-encoding", "UTF-8", "-cp", cp,
             "-d", classes, JAVA / "src/test/java" / package / "StageSixReadback.java",
             *[advice / (name + ".java") for name in sources]],
            folder)
    return (folder, [jdk / "java.exe", *opts, "-cp", cp, PACKAGE + ".StageSixReadback"],
            [ROOT / ".tools/node/node.exe", VUE / "tests/stage6Readback.mjs"])


def test_joint_readback_and_close(linked, components, tmp_path_factory):
    folder, java, vue = components
    front = collect(linked)
    code, cutoff = front["fund_code"], front["cutoff"]
    keys = dict(owner_hash=front["scope"]["owner_hash"], batch_id=front["fund_batch"], cutoff=cutoff)
    assert not front["approved"] and front["comparison"]["decision"]["status"] == "FULL_REQUIRED"
    assert set(front["periods"]) == set(PERIODS) and all(not row["official"] for row in front["periods"].values())

    def decide(source, forecast):
        computed = _invoke(java, folder, dict(fundCode=code, rating=source["ratingSnapshot"],
                                              report=source, forecast=forecast, checkedAt=source["generatedAt"],
                                              generate=True))
        assert computed["decision"] == "HOLD", computed["missingOptionalFactors"]
        assert computed["periodAssessments"] == forecast["review"]["periods"]
        assert computed["strategyVersion"] == release.VERSION and computed["adviceState"] == "QUALIFIED"
        assert computed["missingOptionalFactors"]
        assessment = computed["qualityAssessment"]
        if code == "008888":
            assert "估算分" in assessment and "当期实测占" in assessment
        else:
            assert assessment.startswith("已核实当期")
        assert source["positionSnapshot"]["navDate"] == front["market"]["dates"][-1] < cutoff[:10]
        assert forecast["window"]["targetNavDate"] > cutoff[:10]
        if code != "017437":
            assert len(computed["adviceBrief"]["companies"]) == 10
        metadata = ("reportId", "fundCode", "ownerHash", "generatedAt", "applicability", "applicabilityMessage",
                    "personalSnapshot", "positionSnapshot", "ratingSnapshot", "predictionSnapshot", "diagnosisSnapshot")
        return dict(computed, **{k: source[k] for k in metadata if k in source})

    pack = transition.handoff(code, inputs=front["positive"], decide=decide, **keys)
    summary = pack["summary"]
    assert front["binding"] == summary["binding"] == front["maintenance"]["scope"]
    assert summary["release_hash"] == digest({k: pack[k] for k in ("report", "forecast", "quality")})
    checked = pack["state"]["checked_at"]
    result = _invoke(java, folder, dict(fundCode=code, ownerHash=keys["owner_hash"], checkedAt=checked,
                                       report=pack["report"], forecast=pack["forecast"],
                                       rating=pack["report"]["ratingSnapshot"]))
    report = result.pop("report")
    assert canonical(report) == canonical(pack["report"])
    assert result == dict(reads=2, foreignRejected=True, rejectedChanges=2)
    pages = _invoke(vue, folder, dict(report=report, captures=[page["captured_at"] for page in pack["pages"]]))
    visible = release.check_pages(report, pages, cutoff=datetime.fromisoformat(cutoff),
                                  checked_at=datetime.fromisoformat(checked))
    assert visible["views"] == 2
    assert not summary["rating_complete"] and not summary["advice_complete"]
    assert summary["rating_delivered"] and summary["advice_delivered"]
    pack["pages"] = pages
    summary.update(visible)
    positive = closing.run(code, **keys, directory=tmp_path_factory.mktemp("c"), handoff=pack, verified=True,
                           release_id=summary["release_id"], release_hash=summary["release_hash"])
    assert positive["final"] and positive["status"] == "SIMULATED_CONFIRMED", positive
    negative = closing.run(code, **keys, directory=tmp_path_factory.mktemp("n"), verified=False,
                           release_id=None, release_hash=None)
    assert not negative["final"] and negative["status"] == "BLOCKED"
    assert positive["binding"] == negative["binding"] == front["binding"]
    assert positive["release_hash"] == summary["release_hash"]
    assert not negative["release_hash"] and not negative["event_confirmed"]
    assert summary["rating_hash"] == digest(report["ratingSnapshot"])
    assert summary["periods_hash"] == digest(report["periodAssessments"])
    receipt = dict(fixture_only=True, production_accepted=0, scope=front["scope"], binding=front["binding"],
                   fund_code=code, cutoff=cutoff, batch_id=keys["batch_id"], approved=front["approved"],
                   maintenance_hash=digest(front["maintenance"]), manifest_hash=digest(front["manifest"]),
                   market=front["market"], input_hashes=front["input_hashes"],
                   isolated_input=front["positive"]["packet_hash"], window=pack["state"]["window"],
                   position_day=report["positionSnapshot"]["navDate"], rating_day=report["ratingSnapshot"]["asOfDate"],
                   missing=len(report["missingOptionalFactors"]), repeat_requests=front["market"]["repeat_requests"],
                   rating_coverage=front["rating"]["coverage"], rating_readback=front["rating"]["read_back"],
                   blocked_periods=list(front["periods"]),
                   preview=front["comparison"]["decision"]["status"], generated=report["adviceState"],
                   release=summary, java=result, vue=dict(visible, companies=len(pages[0]["companies"]),
                   periods=len(pages[0]["periods"])), close=positive, blocked=negative)
    context = {"stage3-review": {"cutoffs": {code: cutoff}},
               "stage4-review": {"isolated": {"T15": {"samples": {code: {"coverage": receipt["rating_coverage"]}}}}}}
    joint(code, dict(receipt, content_hash=digest(receipt)), context)
    # 即使重新计算外层摘要，也不能把错批、缺期、旧页或未确认结束混入验收。
    for part, field, bad in (
        ("scope", "owner_hash", digest("elsewhere")), ("release", "periods", 3), ("release", "rating_complete", True),
        ("release", "cross_market_checks", 6), ("java", "foreignRejected", False),
        ("vue", "visible_hash", digest("old")),
        ("close", "binding", digest("other")), ("close", "release_hash", digest("stale")),
        ("close", "event_confirmed", False), ("close", "real_end_verified", True), ("blocked", "finish", True),
    ):
        wrong = deepcopy(receipt)
        wrong[part][field] = bad
        with pytest.raises(ValueError, match="STAGE6_"):
            joint(code, dict(wrong, content_hash=digest(wrong)), context)
    path = tmp_path_factory.getbasetemp() / f"stage6-{code}.json"
    with path.open("xb") as stream:
        stream.write(canonical(dict(receipt, content_hash=digest(receipt))).encode())
    assert json.loads(path.read_bytes())["content_hash"] == digest(receipt)
