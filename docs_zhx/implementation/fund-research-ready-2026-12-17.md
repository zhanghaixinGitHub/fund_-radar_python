# F05 正式实跑前的接入与核验

2026-12-17，北京时间。**原入口已接入，正式实跑尚未开始。** 本次在原 PostgreSQL 数据库增加四张研究索引表，核对了真实账户、评分、资料和权限。三条定时任务继续暂停，没有建立另一套调度，没有启动新预测、补跑旧批次或改写历史评分。本文接续[总体实施手册](fund-research-repair-2026-12-16.md)。

## 1. 下一轮前先看什么

| 核验对象 | 12 月 17 日已查到 | 仍需具备的条件 |
|---|---|---|
| 共用资料 | 数据库为 20261216_48。三只均为本人正份额，2026 年 11 月评分原件、评分读回和前次四周期均可核。 | 12 月 16 日四种境内指数均缺截点前的本地收取凭据。新批次要先留当日原件，再在原任务里分基金查变。三只均缺新批次交易条件证明。 |
| 002112 | 已核德邦净值、分红覆盖及三条指数取件权限。已核估值日 747 日。 | 月评所需股、债两组历史序列在已登记输入中各缺 726 个日期。中债基准身份及用途许可未核，不以同名指数替代。三档仓位仍须当轮资产、持仓及债券明细。 |
| 008888 | 已核 747 个估值日。评级所需国证 980017 有 726 日，华夏官网合同基准有 688 日。两只冻结同类份额各有 726 日净值。 | 10 月 8 日至 11 月 30 日还缺 38 个基准交易日。税后活期口径、同类分红覆盖未核。指数、合同基准和场内价格分开处理。 |
| 017437 | 07:00 截点。已公布的本份额估值样本 750 日。按三季报的 10 只股票、纳指、汇率和估值映射等展开 31 项。可读回招募书和季报。 | 8 类来源尚未匹配正式授权。缺实际交易状态、同版公开依据及完整跨市映射。月评纳指、中间价、利率在该口径各缺 729 个日期。行业不明时不报科技权重。 |
| 原轮缺口 | 017437 的 19 条历史线索对应 12 个原始请求，均缺同请求原件回执。三只旧公告目录都未完整通过。 | 100 条历史行情和 3 份报告沿用旧待办。不得补签，不能将后来取到的版本当成旧轮已公开。 |

日期计数按对应输入的日历和口径计算。相同日期可以同时缺多种资料，不相加估算下载量。分红覆盖表示同步器有覆盖记录，不代表每个日期都发生分红。017437 的已公布净值样本不能用来推断尚未核实的开市、估值或申赎日。

## 2. 实际运行入口

1. 继续使用原初始化、补件、单基金处理、总指挥和结束核验。新接入从北京时间 **2026-12-18 起下一个获准批次**适用。这个日期不会唤醒任务。002112、008888 用 00:30，017437 用 07:00。继续核首次开启的原会话、账户、正份额、运行目录、原窗口和 120 分钟上限。无正份额直接跳过。旧轮仍用原规则。
2. [运行接入](../../app/services/fund_ready_runtime.py)按原项目的绑定进入。读三年原始依赖后把缺日交给原净值和分红入口。逐日清单留在内存，运行状态只写依赖、计数和版本摘要。同批变更账户、份额、截点、月评原件或中途撤掉所需组件时中止。
3. [境内来源](../../app/services/fund_ready_sources.py)优先核对截点前原件和权限。查变另取同请求响应，只允许请求编号等无业务影响的已核差异。按基金、字段、日期分别提交短事务，未验通过即回滚。没有早期原件时保留待核，不反复下载已经来不及证明的旧收盘。公告走[逐页与逐篇核验](../../app/services/fund_ready_notices.py)，覆盖检查与条款影响分别验收。
4. [专项组装](../../app/services/fund_ready_research.py)从当次目录和逐项回执重建输入。缺行仍留缺。只将已验日线补入空位，价格、交易日或来源冲突停止冻结。上日比较价不充作独立历史收盘。没有合格回执时返回 `WAITING_SOURCE_REPAIR`。只有实际资料可决定评分、预测及建议是否成立。
5. [账户读取](../../app/services/fund_ready_account.py)独立核对原持仓和交易条件。原工单模板填写审阅者后，调用 `AccountReaders.stage_conditions`，提供同轮全量工单、结构化条款、原件清单及复核摘要，走既有工单合并入口。境内核份额条件，008888 另核重叠，017437 核四周期各六项。账户版本变动须重核。
6. 四周期冻结后先核原件和清单读回，再生成一份 `comparison.json`。正式审阅仍使用完整输入。对照包不充当发布凭证，省下多少模型用量须由 F05 实测。可在原会话和原时限内通过下方命令重新校验和按编号展开。

## 3. 准备与复查命令

从工作区根目录执行。第一组只读正式数据，不取新件、不创建业务轮次。输出中的 `release_approved=false` 表示本命令不批准发布。

```powershell
. .\dev-env.ps1
Set-Location -LiteralPath .\03-python
& .\.venv\Scripts\python.exe -B -X utf8 -m app.commands.fund_daily_ready
```

境内日线另有一次性预取入口。**仅限当天交易日北京时间 17:00 以后、次日截点之前**。它按本人正份额去重，两个基金共同使用的指数只收一份。原件和下一轮查变各有独立的收取时刻。本次未运行预取，未新建定时任务。若当天没有任何途径留存原件，次日会明确报缺。单项方式使用 `--fund-code` 和 `--symbol` 替代 `--held`。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 -m app.commands.fund_ready_sources --held --date (Get-Date -Format yyyy-MM-dd)
```

017437 的[受控采集接口](../../app/services/fund_ready_overseas_capture.py)要求已有授权登记、原件回执、当轮同请求核对回执和独立的同版公开证明。使用 `ReadySources.overseas.capture` 登记后，再由日常补件核验权限、关系、内容、日期和当轮查变。当前没有匹配授权，不会自行开通付费服务或把公开网页等同于获准自动取件。实际开休市或提前收市以交易所状态为准。QQQ 按对照处理。只核到季报的持仓权重时，个股行业继续留缺。

以下示例中的 `$comparisonPath` 来自本轮返回的 `f04_comparison.path`。去掉编号和原因可复查整个对照包。单次展开最多 1,024 个字符。

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 -m app.commands.fund_daily_ready --fund-code 002112 --comparison $comparisonPath --number 1 --reason VERIFY_COUNTER
```

## 4. 验证与回切

- [最终验证](../../.local-runs/daily-recovery/reports/2026-12-17/ready-validation.json)记录 1,765 项定向回归通过，耗时 131.42 秒。原测试客户端有一条依赖弃用提醒。三端健康，统一启动脚本摘要未变。原任务模型仍为 GPT-6.3 Astra 极高，执行时间仍为 00:30、00:30、07:00。未测真实模型运行消耗。
- [数据库核验](../../.local-runs/daily-recovery/reports/2026-12-17/ready-schema.json)记录版本、回滚演练、四表十个索引、主外键、唯一约束、检查约束和防改写触发器。先演练 47 到 48 并回滚到 47，部署后重连读到 48。试写行能读回，修改和删除被拦截，测试数据全部回滚。部署已经完成，不重复迁移。
- [真实原件试写](../../.local-runs/daily-recovery/reports/2026-12-17/ready-pg-readback.json)用已有沪深 300 单日原件重复登记，版本一致。两只基金关系仅从有依据的日期起生效，整笔回滚，未签发正式使用回执。
- [正式只读预检](../../.local-runs/daily-recovery/reports/2026-12-17/ready-preflight.json)与[境内来源](../../.local-runs/daily-recovery/reports/2026-12-17/ready-sources.json)、[境外历史](../../.local-runs/daily-recovery/reports/2026-12-17/ready-overseas.json)应一起看。来源报告的零生产写入只指对应取件调查。
- 出现异常先暂停对应原任务，保留新表、查变、旧原件与原发布。确需回切时，在新批次进程中设置 `FUND_DAILY_RESEARCH_WRITES=0`，不动已绑定批次和共享资料读取。已绑定批次不允许借回切跳过核验。不得删表、清库或覆盖历史。
- 新轮仍需核用户批准的原任务、实际模型、正份额、同批四周期、页面、结束事件和资源记录。完成 T18 现场核对后再按 T19、T20 记录五个连续正常交易日、特殊日和完整月。当前没有新轮的通过记录或节省比例。

回归命令沿用 [F04 用例清单](fund-research-f04-2026-12-17.md)并加上所有 `test_fund_ready*.py`。临时目录放在 D 盘短路径。

```powershell
$cases = @(Get-Content -LiteralPath .\docs_zhx\implementation\fund-research-f03-tests-2026-12-16.txt -Encoding utf8)
$cases += @((Get-ChildItem tests -Filter 'test_fund_f04_*.py' -File).FullName)
$cases += @('tests/test_fund_daily_stop_gate.py','tests/test_fund_daily_execution.py','tests/test_fund_daily_budget.py','tests/test_fund_daily_scope.py','tests/test_fund_daily_concurrency.py')
$cases += @((Get-ChildItem tests -Filter 'test_fund_ready*.py' -File).FullName)
$tempRoot = Join-Path 'D:/' ('frt-' + [guid]::NewGuid().ToString('N').Substring(0,10))
& .\.venv\Scripts\python.exe -B -X utf8 -m pytest -q -p no:cacheprovider --basetemp $tempRoot @cases --tb=short --maxfail=4
```
