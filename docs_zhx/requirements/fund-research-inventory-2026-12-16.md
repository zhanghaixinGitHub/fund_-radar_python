# 12 月 16 日三只基金的 203 项待办底稿

[问题基线](fund-research-repair-2026-12-16.md) · [解决方案](../design/fund-research-repair-2026-12-16.md) · [实施手册 F01 至 F03](../implementation/fund-research-repair-2026-12-16.md)

**这是回放用的历史目录和建议处理路径。** 逐项抄录当轮补件登记，按基金、字段和所需日期关联同轮目录的影响周期。序号仅用于本表。未来处理以原键和批次为准，不按序号关联。原件对照位置见[调查第 3 节](fund-research-repair-2026-12-16.md)。本表不复制正文、账号或密钥，不进入每日模型输入。

- 原登记列保留旧值。`REUSED_VERIFIED` 为旧轮核实复用，`NEW_VERIFIED` 为旧轮新核，`REVIEW_REQUIRED` 为待复核，`NOT_ATTEMPTED` 为未尝试，`NOT_PUBLISHED` 为尚未公布，`ACCESS_REQUIRED` 为受限。新规则通过与否另验。
- 原影响列只抄录 `affects`。四期代表一日、五日、二十日、半年。空列用“未列”，不等于无影响。所需日“未填”保留空值，不能自动填今天。到期核对仍须隔离未来数据。
- 路径列按下表查具体做法。S 为原件或市场来源，C 为准备数据及计算，J 为分析或业务读回，H 为到期核对。重要性是对相应结果的初始建议，A 为该结果必需，B 为应查，C 为辅助。与原制度冲突时保留现行较严格检查。外部可得性和实际影响由当轮另判。
- F01 回放时按行留下实际权限、主备来源、原件引用或内部版本、可得状态、受影响的输出、阻塞原因、责任环节、下一步和复查条件。F03 对照旧行与新回执。没有实测的行不得写“已接通”。新增专项、公司行动及持仓变化另按当轮清单展开。

## 12 月 17 日起的增量

下列来自[现有专项定义](../../app/services/fund_daily_topics.py)。与下方 203 行历史记录分开核，不能拿旧轮状态填新项。前十二项均须查证，最后一项可选。字段前缀 `analysis_` 表示专项调查，最终仍按[逐周期审阅规则](../implementation/daily-analysis-2026-12-16.md)核实。

| 基金 | 新字段 | 复用路径 | 额外要核的内容 |
|---|---|---|---|
| 002112 | `analysis_allocation` | S01、C04 | 披露时效、权重分母、股债仓位三档情景 |
| 002112 | `analysis_bonds` | S05、C02 | 债券明细、利率、信用、现金缓冲和未披露部分 |
| 002112 | `analysis_events` | S02、S09、C07 | 重大公告、换股退市、实际受影响仓位及后续变化 |
| 002112 | `analysis_peers` | C06、C01 | 同类范围、净值和月末比较的可比性 |
| 008888 | `analysis_risk` | S08、C01 | 真实复权序列、合同基准、回撤和下跌日偏离 |
| 008888 | `analysis_breadth` | S06、S08、C04 | 双层权重、涨跌分布、缺价权重和集中度 |
| 008888 | `analysis_operations` | S10、S11 | 政策、订单、利润、回款分别取证 |
| 008888 | `analysis_flows` | S13、S08 | 份额、成交、申赎和可核资金流分别记录 |
| 017437 | `analysis_contribution` | S06、C04、C05 | 持仓连续两次常规收盘、公司行动和逐股贡献 |
| 017437 | `analysis_earnings` | S11、S06 | 收入、盈利、现金流、资本支出及估值，区分事实与指引 |
| 017437 | `analysis_macro` | S04、S10、C05 | 利率、实际收益率、宏观发布、人民币汇率与时差 |
| 017437 | `analysis_concentration` | C04、C05、J04 | 前三大、行业集中、未披露仓位和跨市风险 |
| 017437 | `aux_us_intraday` | S06 的独立辅助分支 | 可选盘中风险提示。与正式收盘分开保存、分开引用 |

## 处理路径

| 路径 | 初始重要性 | 处理对象 | 应查资料和验收动作 |
|---|---|---|---|
| S01 | A | 基础资料与原件 | 本类合同、招募书、费率、最新报告和经理变更。核版本、生效日、份额和报告期，目录需追到原文 |
| S02 | A | 公告和变更 | 基金公司、法定披露原文。核适用产品、份额、范围、有效期，区分新增份额和本类变化 |
| S03 | A | 日历与估值 | 交易所日历加基金估值及申赎公告。按当地时区、休市与顺延规则判定 |
| S04 | A | 汇率 | 核合同币对、定盘日和方向，公开中间价作对应核对。缺适用价时不得用实时价替代 |
| S05 | A | 指数或目标基金行情 | 以原代码查正式收盘、币种、价格或全收益口径和交易日。优先查已有合格原件，缺口再调授权源 |
| S06 | 按持仓 | 证券收盘或筛选样本 | 先对披露持仓和关系有效期。按代码、市场、价格、公司行动及交易日核证券原始响应。无关样本留排除依据 |
| S07 | C | 美股对照 | 仅作已收盘的对照。正式指数、实际持仓与合同人民币基准各自取证 |
| S08 | A | 目标基金与联接关系 | 核 008888 到 159995 再到 980017 的有效关系、权重、净值、折溢价及持仓日期。分别保留直接与穿透口径 |
| S09 | B | 关联资讯 | 公司公告和可核实报道按事件合并，核原文、首次公开时间、关联持仓和影响，转载不重复计数 |
| S10 | B | 政策和落实 | 核发布主体、适用范围、生效日和落实证据。政策意向与订单、利润分开 |
| S11 | B | 公司经营 | 按已披露持仓查财报、经营进展、订单、利润及现金流，标明权重覆盖与期间 |
| S12 | C | 机构观点 | 核公开出处、日期和原始论据。只有观点时不升级为已发生事实 |
| S13 | B | 资金和份额 | 基金份额、成交与申赎逐项核实并排除份额调整。没有真实流量时保留未知 |
| S14 | C | 社区线索 | 仅查合规公开内容。受限登记，线索需回到原始披露，不能单独定方向 |
| C01 | A | 收益、风险、稳定和执行评分 | 同份额净值、分红、适用基准、月末和比较组序列先按日期对齐，再按既有公式分项重算并读回 |
| C02 | A | 管理、持仓、流动性评分 | 经理履历与任期、持仓披露、交易量、规模和申赎分别核实。缺完整披露要标实际覆盖 |
| C03 | A | 费用与产品评分 | 按 C 类合同、费率、生效条件和产品约束逐项核算。其他份额费率不得继承 |
| C04 | A | 持仓敞口 | 按原披露总资产口径、权重和行情算贡献及未覆盖区间，禁止把已知部分放大到全部 |
| C05 | A | 境外对齐 | 逐周期核实际美股交易时段、正式收盘、人民币折算、基金估值和申赎时差，核对同一信息截点 |
| C06 | A | 同类基线 | 冻结当时比较组名单与规则，取真实日净值，按原规则核自然月末和缺日，不用当前名单回填 |
| C07 | A | 特殊证券 | 交易所、发行人公告与成交序列核换股比例、生效日、停牌和退市，保留不可交易区间 |
| C08 | A | 境外历史序列 | 拆开 C 净值、分红、合同人民币基准各自建依赖，逐个估值日核实，再交 C01 |
| C09 | A | 境外持仓与交易 | 拆开管理与策略、完整持仓、成交及申赎。区分无实现与不披露，核覆盖后交 C02 |
| J01 | A | 四周期分析 | 读取冻结事实、专项和反证，按本周期写方向、把握、改判条件和缺口影响，核同批发布回执 |
| J02 | A | 判断依据读回 | 按同账户、基金、月份及批次读有效评分和四周期版本。标明参考与正式，缺上游回到对应依赖 |
| J03 | A | 内部账本 | 只读本人有效持仓与资金版本，核对应时点和摘要，不建公共来源，不跨账户复用 |
| J04 | A | 执行条件 | 回读 C 类费率、限额、暂停、持有期与结算安排，境外核六项，未核限制可执行结论 |
| J05 | A | 持仓重叠和公告取舍 | 程序计算同账户穿透重叠，核公告影响和冲突，模型说明如何改变本次建议 |
| H01 | 到期 A | 到期核对 | 按目标日和估值日等待真实净值及分红，核实后仅更新到期核对，未来值隔离 |

## 002112 共 57 项

| 序号 | 原字段 | 所需日 | 原登记 | 原影响 | 路径 |
|---:|---|---|---|---|---|
| 1 | `MATERIALS` | 2026-12-16 | REUSED_VERIFIED | 四期 | S01 |
| 2 | `NOTICES` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S02 |
| 3 | `VALUATION_CALENDAR` | 2026-12-16 | REUSED_VERIFIED | 四期 | S03 |
| 4 | `CLOSE:000300.SH` | 2026-12-15 | REVIEW_REQUIRED | 四期 | S05 |
| 5 | `CLOSE:000905.SH` | 2026-12-15 | REVIEW_REQUIRED | 四期 | S05 |
| 6 | `CLOSE:000171.SH` | 2026-12-15 | REVIEW_REQUIRED | 四期 | S05 |
| 7 | `CLOSE:CBA00203` | 2026-12-15 | REVIEW_REQUIRED | 四期 | S05 |
| 8 | `CLOSE:000988.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 9 | `CLOSE:002281.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 10 | `CLOSE:002384.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 11 | `CLOSE:002463.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 12 | `CLOSE:300308.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 13 | `CLOSE:300394.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 14 | `CLOSE:300476.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 15 | `CLOSE:300502.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 16 | `CLOSE:300548.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 17 | `CLOSE:300570.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 18 | `CLOSE:300620.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 19 | `CLOSE:300757.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 20 | `CLOSE:300976.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 21 | `CLOSE:301205.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 22 | `CLOSE:600498.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 23 | `CLOSE:601231.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 24 | `CLOSE:603083.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 25 | `CLOSE:688167.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 26 | `CLOSE:688183.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 27 | `CLOSE:688205.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 28 | `CLOSE:688668.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 29 | `rating_return` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C01 |
| 30 | `rating_risk` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C01 |
| 31 | `rating_execution` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C01 |
| 32 | `rating_stability` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C01 |
| 33 | `rating_management` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C02 |
| 34 | `rating_holdings` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C02 |
| 35 | `rating_liquidity` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C02 |
| 36 | `rating_cost` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C03 |
| 37 | `rating_product_detail` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C03 |
| 38 | `prediction_t1` | 2026-12-16 | NOT_ATTEMPTED | 一日 | J01 |
| 39 | `prediction_t5_v1` | 2026-12-16 | NOT_ATTEMPTED | 五日 | J01 |
| 40 | `prediction_t20_v1` | 2026-12-16 | NOT_ATTEMPTED | 二十日 | J01 |
| 41 | `prediction_m6_v1` | 2026-12-16 | NOT_ATTEMPTED | 半年 | J01 |
| 42 | `prediction_exposure` | 2026-12-16 | NOT_ATTEMPTED | 四期 | C04 |
| 43 | `advice_rating` | 2026-12-16 | REVIEW_REQUIRED | 未列 | J02 |
| 44 | `advice_predictions` | 2026-12-16 | REVIEW_REQUIRED | 四期 | J02 |
| 45 | `advice_ledger` | 2026-12-16 | REUSED_VERIFIED | 未列 | J03 |
| 46 | `advice_funding` | 2026-12-16 | REUSED_VERIFIED | 未列 | J03 |
| 47 | `advice_conditions` | 2026-12-16 | REVIEW_REQUIRED | 未列 | J04 |
| 48 | `outcome_nav` | 未填 | REVIEW_REQUIRED | 四期 | H01 |
| 49 | `比较组的真实日净值和自然月末净值` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C06 |
| 50 | `换股及终止上市证券的流动性证据` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C07 |
| 51 | `discovery_basics` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S01 |
| 52 | `discovery_articles` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S09 |
| 53 | `discovery_policy` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S10 |
| 54 | `discovery_companies` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S11 |
| 55 | `discovery_research` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S12 |
| 56 | `discovery_flows` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S13 |
| 57 | `discovery_discussion` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S14 |

## 008888 共 111 项

| 序号 | 原字段 | 所需日 | 原登记 | 原影响 | 路径 |
|---:|---|---|---|---|---|
| 58 | `MATERIALS` | 2026-12-16 | REUSED_VERIFIED | 四期 | S01 |
| 59 | `NOTICES` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S02 |
| 60 | `VALUATION_CALENDAR` | 2026-12-16 | REUSED_VERIFIED | 四期 | S03 |
| 61 | `TARGET:159995` | 2026-12-16 | REUSED_VERIFIED | 四期 | S08 |
| 62 | `CLOSE:000300.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S05 |
| 63 | `CLOSE:000905.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S05 |
| 64 | `CLOSE:159995.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S05 |
| 65 | `rating_execution` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C01 |
| 66 | `rating_return` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C01 |
| 67 | `rating_risk` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C01 |
| 68 | `rating_holdings` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C02 |
| 69 | `rating_cost` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C03 |
| 70 | `rating_product_detail` | 2026-11-30 | NOT_ATTEMPTED | 未列 | C03 |
| 71 | `prediction_t1` | 2026-12-16 | NOT_ATTEMPTED | 一日 | J01 |
| 72 | `prediction_t5_v1` | 2026-12-16 | NOT_ATTEMPTED | 五日 | J01 |
| 73 | `prediction_t20_v1` | 2026-12-16 | NOT_ATTEMPTED | 二十日 | J01 |
| 74 | `prediction_m6_v1` | 2026-12-16 | NOT_ATTEMPTED | 半年 | J01 |
| 75 | `prediction_exposure` | 2026-12-16 | NOT_ATTEMPTED | 四期 | C04 |
| 76 | `prediction_target_159995` | 2026-12-15 | REVIEW_REQUIRED | 四期 | S08 |
| 77 | `advice_rating` | 2026-12-16 | REVIEW_REQUIRED | 未列 | J02 |
| 78 | `advice_predictions` | 2026-12-16 | REVIEW_REQUIRED | 四期 | J02 |
| 79 | `advice_ledger` | 2026-12-16 | REUSED_VERIFIED | 未列 | J03 |
| 80 | `advice_funding` | 2026-12-16 | REUSED_VERIFIED | 未列 | J03 |
| 81 | `advice_conditions` | 2026-12-16 | REVIEW_REQUIRED | 未列 | J04 |
| 82 | `outcome_nav` | 未填 | REVIEW_REQUIRED | 四期 | H01 |
| 83 | `prediction_company_news` | 2026-12-16 | NOT_ATTEMPTED | 四期 | S09 |
| 84 | `advice_overlap` | 2026-12-16 | NOT_ATTEMPTED | 未列 | J05 |
| 85 | `advice_announcement_tradeoff` | 2026-12-16 | NOT_ATTEMPTED | 未列 | J05 |
| 86 | `discovery_basics` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S01 |
| 87 | `discovery_articles` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S09 |
| 88 | `discovery_policy` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S10 |
| 89 | `discovery_companies` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S11 |
| 90 | `discovery_research` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S12 |
| 91 | `discovery_flows` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S13 |
| 92 | `discovery_discussion` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S14 |
| 93 | `CLOSE:603986.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 94 | `CLOSE:688256.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 95 | `CLOSE:002371.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 96 | `CLOSE:688008.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 97 | `CLOSE:688041.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 98 | `CLOSE:688012.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 99 | `CLOSE:688981.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 100 | `CLOSE:688525.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 101 | `CLOSE:688498.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 102 | `CLOSE:300604.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 103 | `CLOSE:688072.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 104 | `CLOSE:688521.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 105 | `CLOSE:600584.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 106 | `CLOSE:001309.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 107 | `CLOSE:688120.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 108 | `CLOSE:300223.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 109 | `CLOSE:002156.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 110 | `CLOSE:603501.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 111 | `CLOSE:600703.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 112 | `CLOSE:688126.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 113 | `CLOSE:600460.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 114 | `CLOSE:002049.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 115 | `CLOSE:688082.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 116 | `CLOSE:688249.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 117 | `CLOSE:688396.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 118 | `CLOSE:688702.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 119 | `CLOSE:603893.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 120 | `CLOSE:300316.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 121 | `CLOSE:688047.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 122 | `CLOSE:301269.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 123 | `CLOSE:688795.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 124 | `CLOSE:688802.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 125 | `CLOSE:688783.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 126 | `CLOSE:001248.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 127 | `CLOSE:301666.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 128 | `CLOSE:688820.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 129 | `CLOSE:688765.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 130 | `CLOSE:688781.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 131 | `CLOSE:688808.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 132 | `CLOSE:001399.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 133 | `CLOSE:688759.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 134 | `CLOSE:301682.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 135 | `CLOSE:688790.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 136 | `CLOSE:688797.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 137 | `CLOSE:688818.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 138 | `CLOSE:688813.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 139 | `CLOSE:688635.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 140 | `CLOSE:001257.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 141 | `CLOSE:603459.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 142 | `CLOSE:001365.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 143 | `CLOSE:688811.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 144 | `CLOSE:301696.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 145 | `CLOSE:688712.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 146 | `CLOSE:688785.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 147 | `CLOSE:001237.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 148 | `CLOSE:301669.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 149 | `CLOSE:001393.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 150 | `CLOSE:301531.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 151 | `CLOSE:301599.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 152 | `CLOSE:301683.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 153 | `CLOSE:688816.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 154 | `CLOSE:603407.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 155 | `CLOSE:301513.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 156 | `CLOSE:920136.BJ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 157 | `CLOSE:301687.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 158 | `CLOSE:603435.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 159 | `CLOSE:601112.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 160 | `CLOSE:301680.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 161 | `CLOSE:920193.BJ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 162 | `CLOSE:603293.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 163 | `CLOSE:001312.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 164 | `CLOSE:920189.BJ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 165 | `CLOSE:603352.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 166 | `CLOSE:603284.SH` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 167 | `CLOSE:001220.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S06 |
| 168 | `CLOSE:980017.SZ` | 2026-12-15 | REUSED_VERIFIED | 四期 | S05 |

## 017437 共 35 项

| 序号 | 原字段 | 所需日 | 原登记 | 原影响 | 路径 |
|---:|---|---|---|---|---|
| 169 | `MATERIALS` | 2026-12-16 | NEW_VERIFIED | 四期 | S01 |
| 170 | `NOTICES` | 2026-12-16 | NEW_VERIFIED | 四期 | S02 |
| 171 | `VALUATION_CALENDAR` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S03 |
| 172 | `FX` | 2026-12-16 | NEW_VERIFIED | 四期 | S04 |
| 173 | `CLOSE:QQQ.US` | 未填 | NEW_VERIFIED | 四期 | S07 |
| 174 | `rating_return` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C01 |
| 175 | `rating_risk` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C01 |
| 176 | `rating_execution` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C01 |
| 177 | `rating_stability` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C01 |
| 178 | `rating_management` | 2026-11-30 | NEW_VERIFIED | 未列 | C02 |
| 179 | `rating_holdings` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C02 |
| 180 | `rating_liquidity` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C02 |
| 181 | `rating_cost` | 2026-11-30 | NEW_VERIFIED | 未列 | C03 |
| 182 | `rating_product_detail` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C03 |
| 183 | `prediction_t1` | 2026-12-16 | NEW_VERIFIED | 一日 | J01 |
| 184 | `prediction_t5_v1` | 2026-12-16 | NEW_VERIFIED | 五日 | J01 |
| 185 | `prediction_t20_v1` | 2026-12-16 | REVIEW_REQUIRED | 二十日 | J01 |
| 186 | `prediction_m6_v1` | 2026-12-16 | NEW_VERIFIED | 半年 | J01 |
| 187 | `prediction_exposure` | 2026-12-16 | NEW_VERIFIED | 四期 | C04 |
| 188 | `prediction_overseas_alignment` | 2026-12-16 | NEW_VERIFIED | 四期 | C05 |
| 189 | `advice_rating` | 2026-12-16 | REVIEW_REQUIRED | 未列 | J02 |
| 190 | `advice_predictions` | 2026-12-16 | REVIEW_REQUIRED | 四期 | J02 |
| 191 | `advice_ledger` | 2026-12-16 | NEW_VERIFIED | 未列 | J03 |
| 192 | `advice_funding` | 2026-12-16 | NEW_VERIFIED | 未列 | J03 |
| 193 | `advice_conditions` | 2026-12-16 | REVIEW_REQUIRED | 未列 | J04 |
| 194 | `outcome_nav` | 未填 | NOT_PUBLISHED | 四期 | H01 |
| 195 | `本C份额实际估值日净值、分红及同期合同基准，供收益、风险、目标执行和稳定性评分` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C08 |
| 196 | `管理人与策略执行、完整持仓及成交和申赎资料，供管理、持仓结构和规模流动性评分` | 2026-11-30 | REVIEW_REQUIRED | 未列 | C09 |
| 197 | `discovery_basics` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S01 |
| 198 | `discovery_articles` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S09 |
| 199 | `discovery_policy` | 2026-12-16 | NEW_VERIFIED | 四期 | S10 |
| 200 | `discovery_companies` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S11 |
| 201 | `discovery_research` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S12 |
| 202 | `discovery_flows` | 2026-12-16 | REVIEW_REQUIRED | 四期 | S13 |
| 203 | `discovery_discussion` | 2026-12-16 | ACCESS_REQUIRED | 四期 | S14 |
