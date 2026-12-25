"""隔离目录运行 Java 持仓策略、只读接口和 Vue 组件。无订单、无正式报告写入。"""

import hashlib
import json
import os
import subprocess
import tempfile
import textwrap
import zipfile
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic

from sqlalchemy import text

from app.services.fund_008888_sandbox_identity import CODE, bound, require
from app.services.fund_exposure_common import PROJECT
from app.services.fund_f04_release import _domestic

ROOT = PROJECT.parent
JAVA = ROOT / "02-java"
POLICY = Path("com/fundradar/core/advice/HoldingAdvicePolicy")
# 锁定原服务的唯一只读 SQL，代码变更后先复核查询及字段转换，不能动态执行任意源码中的 SQL。
PERSONAL_QUERY = "e01fdb87cfeffaab10c81dbdff4ed4d26c6cf4f05c8965fc6566ba4af856cd81"


def _personal_query():
    source = JAVA / "src/main/java" / POLICY.parent / "HoldingAdviceService.java"
    method = source.read_text("utf-8").split("JsonNode personal(UUID user,String code) {")[1]
    sql = textwrap.dedent(method.split('"""')[1]).strip()
    require(hashlib.sha256(sql.encode()).hexdigest() == PERSONAL_QUERY, "PERSONAL_QUERY_CHANGED")
    return sql


def _normalize(account):
    raw = account.get("rule")
    if raw is not None:
        account["rule"] = dict(ruleId=raw.get("rule_id"), takeProfitPct=raw.get("take_profit_pct"),
                               reduceDrawdownPct=raw.get("reduce_drawdown_pct"), source=raw,
                               downsideBasis=(raw.get("rule_params") or {}).get("downsideBasis", "DRAWDOWN"))
    position = account["position"]
    require(position and position.get("fundCode") == CODE and Decimal(str(position["shares"])) > 0,
            "NO_POSITIVE_POSITION")
    for item in [position, *account["portfolio"]]:
        if isinstance(item.get("navDate"), list):
            item["navDate"] = date(*item["navDate"]).isoformat()
    complete = all(item.get("marketValue") is not None and not str(item.get("issue") or "").strip()
                   for item in account["portfolio"])
    account["portfolioComplete"] = complete
    if complete:
        total = sum(Decimal(str(r["marketValue"])) for r in account["portfolio"])
        account["portfolioMarketValue"] = format(total, "f")
        if total > 0 and position.get("marketValue") is not None:
            pct = Decimal(str(position["marketValue"])) * 100 / total
            account["knownWeightPct"] = str(pct.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
    return account


def personal(batch, state):
    from app.commands.holding_advice_inventory import core_engine

    bound(batch, state)
    sql = _personal_query()
    engine = core_engine()
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            raw = conn.execute(text(sql), {"u": state["owner_user_id"], "c": CODE}).scalar_one()
        return _normalize(json.loads(raw))
    finally:
        engine.dispose()


_STRATEGY = """import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.fundradar.core.advice.HoldingAdvicePolicy;
import com.fundradar.core.advice.HoldingAdviceInputs;
import com.fundradar.core.prediction.MultiPredictionClient;
import com.fundradar.core.integration.ai.AiServiceProperties;
import org.springframework.web.client.RestClient;
import com.fundradar.core.simulation.SimulationAccounting;
import java.time.Instant;
import java.math.BigDecimal;

class Decision {
    static BigDecimal qty(ObjectNode p, String key) {
        if (!p.hasNonNull(key)) return null;
        try {return new BigDecimal(p.get(key).asText());} catch(NumberFormatException e){return null;}
    }
    public static void main(String[] args) throws Exception {
        var json = new ObjectMapper();
        var input = json.readTree(System.in);
        var personal = input.get("personal");
        var p = (ObjectNode)personal.get("position");
        p.put("availableShares", SimulationAccounting.sellableShares(
            qty(p,"shares"), qty(p,"availableShares"), qty(p,"frozenShares"), p.path("issue").asText(null)
        ).toPlainString());
        var policy = new HoldingAdvicePolicy(json);
        var rating = input.get("rating");
        var review = input.get("review");
        if (input.has("transport")) {
            var config = new AiServiceProperties();
            config.setBaseUrl(input.path("transport").get("url").asText());
            config.setToken(input.path("transport").get("token").asText());
            var client = new MultiPredictionClient(RestClient.builder(), config, json);
            rating = client.rating("008888");
            review = HoldingAdviceInputs.currentPrediction("008888", client, json);
        }
        var result = HoldingAdviceInputs.decide(policy,"008888", personal, rating, review,
            input.get("diagnosis"), Instant.parse(input.get("at").asText()), true,
            input.path("alipayEstimate").asBoolean(false));
        json.writeValue(System.out, result);
    }
}
"""


def _run(args, work, data, cwd, key):
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "ComSpec", "PATHEXT") if key in os.environ}
    env.update(TEMP=str(work), TMP=str(work), TMPDIR=str(work), HOME=str(work), USERPROFILE=str(work),
               PATH=os.pathsep.join(map(str, (Path(args[0]).parent, Path(env.get("SystemRoot", "")) / "System32"))))
    # 仅纯策略进程有这个边界。没有标准输出且临时目录没有变化才允许原请求再执行一次。
    def snapshot():
        files = {}
        for path in work.iterdir():
            info = path.stat()
            files[path.name] = info.st_size, info.st_mtime_ns, info.st_ino
        return files

    policy = key == "JAVA_POLICY" and cwd == work and Path(args[0]).name.lower() == "java.exe"
    deadline = monotonic() + 45
    payload = json.dumps(data, ensure_ascii=False).encode("utf8")
    before = snapshot() if policy else None
    for attempt in range(2):
        label = key + ("_RETRY" if attempt else "")
        remaining = deadline - monotonic()
        require(remaining > 0, label + "_TIMEOUT")
        try:
            completed = subprocess.run(args, cwd=cwd, input=payload, capture_output=True, env=env,
                                       timeout=remaining, check=False)
        except subprocess.TimeoutExpired:
            raise ValueError("FRESH_" + label + "_TIMEOUT") from None
        except OSError:
            if attempt:
                raise ValueError("FRESH_JAVA_POLICY_RETRY_FAILED") from None
            raise
        require(monotonic() <= deadline, label + "_TIMEOUT")
        if completed.returncode == 0:
            return completed.stdout.decode("utf8")
        # 错误输出可能包含个人输入，既不落日志，也不返回给调用者。
        require(policy and not attempt and completed.returncode == 0xC0000005
                and not completed.stdout and not completed.stderr and snapshot() == before, label + "_FAILED")


def decide(batch, payload):
    """本地编译产物只启动请求客户端和策略，不启动 Spring 容器。"""
    bound(batch)
    if "transport" in payload:
        import re

        require(re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]{1,5}", payload["transport"]["url"])
                and "rating" not in payload and "review" not in payload, "TRANSPORT_SCOPE")
    classes = JAVA / "target/classes"
    for stem in (POLICY, POLICY.parent / "HoldingAdviceInputs",
                 Path("com/fundradar/core/prediction/MultiPredictionClient"),
                 Path("com/fundradar/core/simulation/SimulationAccounting")):
        require((classes / stem.with_suffix(".class")).stat().st_mtime >=
                (JAVA / "src/main/java" / stem.with_suffix(".java")).stat().st_mtime, "JAVA_REBUILD_REQUIRED")
    with tempfile.TemporaryDirectory(dir=batch, prefix=".strategy-") as part:
        work = Path(part)
        source = work / "Decision.java"
        source.write_text(_STRATEGY, encoding="utf-8")
        jar, = (JAVA / "target").glob("fund-core-*.jar")
        paths = [classes]
        with zipfile.ZipFile(jar) as archive:
            for name in ("jackson-databind", "jackson-core", "jackson-annotations", "spring-web", "spring-core",
                         "spring-beans", "spring-context", "commons-logging", "jspecify", "slf4j-api",
                         "micrometer-commons", "micrometer-observation"):
                prefix = "2." if name.startswith("jackson-") else ""
                entry, = (path for path in archive.namelist() if path.startswith(f"BOOT-INF/lib/{name}-" + prefix)
                          and path[len(f"BOOT-INF/lib/{name}-")].isdigit()
                          and path.endswith(".jar") and "/" not in path[13:])
                dest = work / f"{name}.jar"
                dest.write_bytes(archive.read(entry))
                paths.append(dest)
        java, = (JAVA / ".tools/jdk17").glob("jdk-17*/bin/java.exe")
        args = [java, "-XX:-UsePerfData", f"-Djava.io.tmpdir={work}",
                "-Dfile.encoding=UTF-8", "-cp", os.pathsep.join(map(str, paths)), "--source", "17", source]
        return json.loads(_run(args, work, payload, work, "JAVA_POLICY"))


# 仅用 Vite 内存加载真实组件。无监听端口、无浏览器、无后端请求。
_RENDER = """
import {readFileSync} from 'node:fs'
import {resolve} from 'node:path'
import {createServer} from 'vite'
import vue from '@vitejs/plugin-vue'
import {h, createSSRApp} from 'vue'
import {renderToString} from '@vue/server-renderer'
const report = JSON.parse(readFileSync(0, 'utf8'))
const server = await createServer({configFile:false, envFile:false, plugins:[vue()],
  resolve:{alias:{'@':resolve('src')}}, server:{middlewareMode:true, hmr:false, watch:null},
  optimizeDeps:{noDiscovery:true,include:[]}, cacheDir:process.env.TEMP, appType:'custom',logLevel:'silent'})
try {
  const {default:Details} = await server.ssrLoadModule('/src/components/HoldingAdviceDetails.vue')
  const app = createSSRApp({render:()=>h('section', [
    h('h2',report.adviceBrief.action),h(Details,{report,brief:report.adviceBrief,simplified:true})
  ])})
  process.stdout.write(await renderToString(app))
} finally { await server.close() }
"""


class _Panel(HTMLParser):
    def __init__(self):
        super().__init__()
        self.panel = []
        self.rows = []
        self.row = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        if (tag == "td" or (tag == "th" and ("scope", "row") in attrs)) and self.row is not None:
            self.row.append("")

    def handle_data(self, data):
        self.panel.append(data)
        if self.row:
            self.row[-1] += data

    def handle_endtag(self, tag):
        if tag == "tr":
            if self.row:
                self.rows.append("".join(self.row))
            self.row = None


def render(batch, report, cutoff, *, read_only=False):
    bound(batch)
    require(report.get("fundCode") == CODE and report.get("adviceBrief"), "ADVICE_BODY_MISSING")
    scratch = Path(tempfile.gettempdir()) if read_only else batch
    require(scratch.drive.upper() == "D:", "PAGE_SCRATCH")
    with tempfile.TemporaryDirectory(dir=scratch, prefix=".page-") as part:
        args = [ROOT / ".tools/node/node.exe", "--input-type=module", "-e", _RENDER]
        html = _run(args, Path(part), report, ROOT / "01-vue", "VUE_SSR")
    parser = _Panel()
    parser.feed(html)
    parser.close()
    page = dict(panel="".join(parser.panel), companies=parser.rows)
    _domestic(report, page, cutoff)
    return html
