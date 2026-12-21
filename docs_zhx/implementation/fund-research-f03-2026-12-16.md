# F03 自动补件、计算与三只基金专项

2026-12-16 · 开发和隔离回放记录。对应[实施手册第四节](fund-research-repair-2026-12-16.md)及[专项设计第五、六节](../design/fund-research-repair-2026-12-16.md)。

**本次验收的是程序在给定授权、原件与日历下的行为。** 真实资料没有随测试补齐。三条任务仍暂停，没有修改调度、开启后台采集、运行真实账户、写入正式库或重新发布历史结果。第二阶段的四张新表仍未迁移。原来的时限、正份额条件、原件及发布记录继续保留。

本轮开始时，前端版本为 `ce9c53b`，有 2 项原有改动。Java 版本为 `31d9604`，无未提交改动。Python 版本为 `d120d40`，已有 163 项改动。本次仅在 Python 工程补充服务、命令、隔离测试、回放记录和文档。统一入口 `dev.ps1` 的 SHA-256 为 `7DB6A6679F36F4394D9EB27F94CA2AE691D4E0B622A4A01FCC1E03BEF292CEA7`，复核时未变。

## 1. 一轮如何执行

1. 从[初始化](../../app/services/fund_daily_prediction.py)、[单只处理](../../app/commands/fund_daily_fund.py)或[交接](../../app/commands/fund_daily_commander.py)进入。由[运行后端](../../app/services/fund_daily_runtime.py)显式传入同一份[准备服务](../../app/services/fund_f03_preparation.py)。先核本人正份额、基金、账户、批次和原计划窗口。空持仓跳过。续办缺少原服务、换账户、换基金或改截点会中止。
2. 按上一个已完成月份、估值日及同类名单先列原始依赖。将缺失的净值日交[增量同步](../../app/services/fund_f03_nav.py)，核对后保存并读回 `simulation-market-refresh.json` 和 `run.json` 的 `scheduled_market_refresh`。真实抓取时间单独保留，晚抓到的原件进入预测前仍须另验截点前的公开依据。
3. [字段选源](../../app/services/fund_f03_sources.py)在同一锁内重查授权与主备现有版本。只在缺少可用版本时取件，取回后再次读原件核对。来源冲突、旧版更正、已知尚未发布或停牌各自留痕。网页目录只经[调查入口](../../app/services/fund_daily_discovery.py)提供待核线索。公告逐页核数量、原件和条款。[补件分派](../../app/services/fund_daily_supplements.py)继续保留未配置字段的原有路径。
4. [评分准备](../../app/services/fund_f03_rating.py)使用本轮固定的[原件引用](../../app/services/fund_daily_rating_sources.py)，分开处理取数、计算、发布与读回。已有评分为空也能列出缺项。[发布流程](../../app/services/fund_rating_pipeline.py)在同一数据库事务内核批次、原始输入、发表记录及各项权重，失败撤回整次切换。先前已发布的 008888 旧格式仅允许完整重演，新增发布仍要求新格式。
5. 按 F02 独立回执把已核事实放到指定字段。[影响判断](../../app/services/fund_f03_impact.py)分开计算评分、一日、五日、二十日、半年、建议和到期核对。各周期单独核相反证据、主方向、可能翻转的事实和改判条件。尚未发生的事只记风险，辅助线索受限可降低把握，到期项只影响到期核对。
6. [四期冻结](../../app/services/fund_evidence_workflow.py)固定同版事实、待办、模型、算法和规则。复用前重验引用及四个周期的输入。个人持仓和执行条件按建议的实际核对时间单独读回，由[质量校验](../../app/services/fund_daily_quality.py)和[发布核对](../../app/services/fund_daily_quality_readback.py)分别检查。重复进入同一业务阶段先读已有结果，不重做结算、发布或保存整份输入。

## 2. 验收项目和证据

| 编号 | 实现和可核结果 | 隔离用例 |
|---|---|---|
| T10 | 002112 只查缺失日期段。德邦官网和 Tushare 均有授权时同段比对，一致时优先官网，官网不可用时可取备用来源，冲突日隔离。核单位和累计净值、页码、总量、重复日及分红记录。境内按核实的交易日补缺，017437 用明确的估值日和上次成功日期。回执损坏、预算耗尽或存储异常会停止。拒绝、限流、资料未发布及程序错误分别记录 | [净值及分红](../../tests/test_fund_f03_nav.py) · [主备与原件](../../tests/test_fund_f03_sources.py) |
| T12 | [002112 专项](../../app/services/fund_f03_domestic.py)逐日核四个指数、月末及同类缺日，识别换股、退市、停牌与失效价格，核利率、信用和流动性。披露仓位和股债加减最多五个百分点的两档假设分别计算，方向分歧降低把握。031931 仅按条款作用范围判断 | [境内专项](../../tests/test_fund_f03_domestic.py) |
| T13 | 008888 经 159995 穿透至 980017。区分已知、未覆盖、无有效价格的权重。复权净值与合同基准同窗核最大回撤差、基准下跌同段额外损失和下跌日偏离。价格与净值分列，份额变化只作线索。核政策、订单、利润、现金、本人重叠和 033193 条款 | [境内专项](../../tests/test_fund_f03_domestic.py) · [原风险计算](../../app/services/fund_daily_chip_risk.py) |
| T14 | [017437 行情](../../app/services/fund_f03_us_market.py)按北京时间 07:00 反查实际交易时段，覆盖冬夏令时、提前收市、跨市假期、停牌、连续正式收盘与公司行动。应有日和可核日分列，拒绝盘中价、事后才公开的行情和代理替代。区分官方中间价、合同汇率、市场价，分算人民币基准的 90% 部分和存款部分。[专项](../../app/services/fund_f03_us.py)样例有 26 个预测引用，建议另核四期各六项 | [境外专项](../../tests/test_fund_f03_us.py) · [账户隔离](../../tests/test_fund_f03_preparation.py) |
| T15 | 008888 五项权重按原规则处理，沿用最多三个月，默认 50 分须标明。002112、017437 允许有实测的部分分。实测、沿用、默认、区间和缺失共 100%，拒绝零实测、错月及过期沿用。预计跨年日期不计入历史成绩。缺目标日净值、来源冲突或分红未核实时不借旧值。内存数据库模拟七类发布失败，均保留旧批次 | [评分](../../tests/test_fund_f03_rating.py) · [历史](../../tests/test_fund_f03_rating_history.py) · [到期日](../../tests/test_fund_f03_outcome.py) · [到期净值](../../tests/test_fund_f03_outcome_nav.py) |
| T16 | 模拟五日方向缺少可能翻转的事实，其他三个周期仍能独立通过。到期未公布保留待办。未核的目录、越权账户、跨期替换及被更正的版本不能冒充已核证据 | [七项判断](../../tests/test_fund_f03_impact.py) · [冻结和再读](../../tests/test_fund_f03_workflow.py) · [原入口重复处理](../../tests/test_fund_f03_preparation.py) |

额外核了两处容易误判的边界。计算三年收益要保留 37 个自然月的月末基准，2026 年 12 月 16 日运行仍要能取 2023 年 11 月末。境外只合并实际指定且日历上连续的缺日。结束验收若发现评分有关键阻断项，则阻止完整分通过，仍允许符合原规则的部分分或估算分。复查时再次核对评分月份、五类权重和建议执行回执。

## 3. 复核方法

最终合并回归共 1,286 项通过，包含 F03 新增的 381 项，耗时 103.78 秒。测试客户端提示将来会停止支持当前使用的 httpx 接口，本轮未升级依赖。该耗时只代表隔离测试，真实资料获取和模型处理用时待实跑。

[只读回放与样例检查](../../app/commands/fund_daily_f03_review.py)对照[第一阶段逐项记录](../../.local-runs/daily-recovery/reports/2026-12-16/f01-inventory.json)和[第二阶段旧回执](../../.local-runs/daily-recovery/reports/2026-12-16/f02-replay.json)。原清单 203 项中 002112 有 57 项、008888 有 111 项、017437 有 35 项。另有 13 项专项和可选项。216 个唯一键逐一演练缺件影响，共 1,512 个输出位置。原 109 个复用键均能对上，原 30 个未尝试项仍按原状态保留。此处的数量表示规则覆盖，正式新增通过为 0。

[验收报告](../../.local-runs/daily-recovery/reports/2026-12-16/f03-review.json)共 5,644 字节，两次独立执行结果逐字节一致。SHA-256 摘要为 `db018f2b3757df01f5d069d78971e04ea3231781cae8be21fbe25bbb6d51292e`。报告中的分数、仓位、预测方向和价格均为测试值，不作投资依据。报告只允许首次写入和后续核对，内容不同时保留原文件并报错。

在工作区根目录按以下方式复核。使用 D 盘临时目录，先按手册核对存储。测试不连接生产库，外部请求与真实发布均用隔离样例代替。默认仅运行 F03 专项。复核全部定向回归时，将下方选取测试的两行替换为代码块后的写法，使用[本轮固定的 64 个测试入口](fund-research-f03-tests-2026-12-16.txt)。

```powershell
. .\dev-env.ps1
Set-Location -LiteralPath .\03-python
$testRoot = Join-Path 'D:/' ('frt-' + [guid]::NewGuid().ToString('N').Substring(0,10))
$cases = Get-ChildItem -LiteralPath tests -Filter 'test_fund_f03_*.py' -File
& .\.venv\Scripts\python.exe -B -X utf8 -m pytest -q -p no:cacheprovider --basetemp $testRoot @($cases.FullName)
& .\.venv\Scripts\python.exe -B -X utf8 -m app.commands.fund_daily_f03_review
```

```powershell
$cases = Get-Content -LiteralPath .\docs_zhx\implementation\fund-research-f03-tests-2026-12-16.txt -Encoding utf8
& .\.venv\Scripts\python.exe -B -X utf8 -m pytest -q -p no:cacheprovider --basetemp $testRoot @cases --tb=short --maxfail=3
```

## 4. 接入条件与回切

- 新路径默认关闭。正式接入需要完成 F02 迁移并向 `LocalDailyBackend` 提供 `Preparation`。其中 `source_factory` 绑定授权、来源与同版查询，`rating_options` 提供月末、估值日、同类和原件引用，`research_factory` 提供冻结计划、字段映射和逐项影响，`account_reader` 按本人账户版本核建议条件。缺失的真实授权或读回接口不能用样例顶替。当前新索引的直接取行情适配仅限已确认的两个境内指数，其他专用取件仍受实际来源与原有路径限制。
- 保留 100 条旧行情缺早期公开证明、3 份报告待核、中债代码和许可待核、008888 基准缺 38 个交易日、017437 跨年估值日与美股和汇率可见时间待核等事项。002112 的旧建议归档标记冲突仍待核对。保留原待办，后续只补能核实的缺口。
- 回切时停止向新批次传入准备服务。已有 F03 批次须继续按同一绑定读回或保留待办，禁止改走旧路径绕开验收。保留全部旧版、回执和新清单。没有额外进程需要停止。
- R05 的真实结束和等待后再查仍须实跑核实。下一步 F04 做持续档案、精简输入和三端同批核对。获准后才按 F05 逐只恢复原任务，核实两小时内完成情况、真实用量和磁盘增量。

## 5. 2026-12-17　阶段 4 自动维护接入

[实施手册第二十二节](fund-research-repair-2026-12-16.md)给出当前结论和复查方法。此节记录接入方式。12 月 16 日的原有验证继续保留，新旧两次的测试数量不相加。

### 窗口内怎样取件

从根目录加载 D 盘环境。下面是实际取件命令，只在已授权窗口执行。去掉 `--collect` 即为预览。命令只处理本机绑定账户中符合条件的试点份额，不新建会话或任务，不补跑旧日期。当前没有新增唤醒程序。

```powershell
. .\dev-env.ps1
Set-Location -LiteralPath .\03-python
& .\.venv\Scripts\python.exe -B -X utf8 -m app.commands.fund_stage4_maintain --collect
```

- [境内预取](../../app/commands/fund_ready_sources.py)按真实交易日去重，跨午夜仍属于原日，00:30 整停止。[请求次数](../../app/services/fund_ready_index_window.py)按接口、参数、授权版本持久保存，首取加最多一次重试。空表或未发布至少间隔一小时。网络异常等至少五分钟，来源要求更长则服从来源。处于冷却期不消耗其他指数次数，换进程不清零。下次调用只处理已到期项，不在等待期占用模型。
- [代码与精度](../../app/services/fund_ready_index_precision.py)绑定 002112、本地账户、使用目的、真实供应商原件和中证同日原件。保留原始 `000171.CSI`，业务查询与发布仍用 `000171.SH`。没有核准转换规则时逐项检查收盘、前收和涨跌幅，显示差异留复核，冲突隔离。成功预取只证明当时收到原件。进入下一批次后，每只基金分别重新核验来源许可、关联、生效日期和查变。旧缓存不能代替截点后的查变请求。
- [财政部实际利率](../../app/services/fund_stage4_treasury.py)只认 017437 的正式用途登记、覆盖完整查询范围的许可、实际发布版本及原件摘要。发布核验方须按 `release_path` 提供市场日、原始地址、截止时刻、内容摘要、独立公开凭据及核验时刻。不能拿数据文件的更新时间补签。截点前收取和截点后查变分别使用相同版本的原文，查变回执独立。网络临时故障最多重试一次，拒绝、限流或版本变化即停。还要核基金与该宏观指标的关系才可引用。

### 原批次内怎样补缺

1. [净值和分红](../../app/services/fund_f03_nav.py)先查实际用途及授权版本，逐页、重试和落库均有保护。缺授权的来源不取，独立备用源再验权。同日冲突或旧事件消失保留异常，不提升有问题的核验时间。空表记 `EMPTY_UNRESOLVED`，已有分红记录被空表覆盖仍按冲突处理。
2. [评分资料](../../app/services/fund_stage4_rating.py)把合同分段、已存在待授权原件、真正缺日和未核公告分开。原始逐日清单留在本地，批次状态只交短回执。两只同行分红及经理记录按月份、份额和登记版本核[分页回执](../../app/services/fund_stage4_rating_pages.py)。晚到、区间外、日期占位和空响应均不升级为合格事实。[官网基准和利率](../../app/services/fund_stage4_rating_access.py)按用途核已有原件。未获许可不主动请求，缺管理人税后及计提口径不生成替代值。
3. [公告归属](../../app/services/fund_stage4_notices.py)对三份已逐篇核过的联合公告固定正文摘要。后续有本份额新目录、同一正文和相符管理人时仅确认适用范围。发现新版、撤稿或身份变化重新复核。保留尾页和完整空目录，不能拿截断列表当无公告。覆盖、条款及实际影响分别验。
4. [质量读回](../../app/services/fund_daily_quality_readback.py)把维护回执与同轮市场同步一起验，禁止凭缺失或替换的维护记录收尾。每个周期独立核相反证据，重复编号不能覆盖另一条反证。已发生且可能翻转方向的关键缺口拦对应正式输出。论坛未获准、未到期净值及建议执行条件不替代其他判断。

### 验收证据

- [当次真实收取与重复调用](../../.local-runs/daily-recovery/reports/2026-12-17/stage4-prefetch.json)保留来源编号和时间。重复调用未取新件。它没有验证次日正式查变或业务发布。
- [只读核验](../../.local-runs/daily-recovery/reports/2026-12-17/stage4-review.json)按固定输入摘要重读真实预取、历史资料及当前账户。`isolated` 下的业务数值只供隔离测试。T04 重新核过历史还原摘要，另测并发、损坏和重放。T11 核 12 月 15 日两条旧线索，缺许可和早期凭据继续拒绝。T12 至 T16 分别覆盖三只专项、权重、反证和交接。详见[测试与文件记录](../../.local-runs/daily-recovery/reports/2026-12-17/stage4-validation.json)。
- [历史初查](../../app/commands/fund_daily_source_audit.py)单独重建最初的研究观察范围与历史分红核查时刻。当前计划按更严格的授权和合同分段执行，两者不混用。
