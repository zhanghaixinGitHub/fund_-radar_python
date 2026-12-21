# F02 十个领域的表结构与兼容读写

2026-12-16 · [实施手册](fund-research-repair-2026-12-16.md) · [设计第四节](../design/fund-research-repair-2026-12-16.md) · [结构检查结果](../../.local-runs/daily-recovery/reports/2026-12-16/f02-mapping.json)

## 核对结论

正式库中选定的 37 张旧表均已找到。四张新索引表均未部署。现有净值、分红、来源登记、公告研究、共享包和发布归档保留原读写路径。新索引负责把原件、披露关系、计算结果和本次使用连起来。原始文件继续留在受控位置。

[核查命令](../../app/commands/fund_daily_f02_mapping.py)只读 PostgreSQL 的系统目录，按 41 个指定表名查父表、列名、主键和有效索引。一次查询最多返回 42 行，超时 1.2 秒，等锁上限 0.2 秒。没有读取业务行、账户、来源令牌或历史正文。表名、主键和索引来自实际库。入口及用途来自代码。下表的缺口指相应入口欠缺统一可核的版本或关系，包括数据可能存于正文但无法按上述键独立定位的情况。

## 十个领域

括号内为主键，按实际顺序列出。涉及多处的表只在首次出现时展开。场内基金、基金份额总量、指数成分是容易误用的邻近数据，特意列入对照。

| 领域 | 已有表和主键 | 写入与读回 | 仍需对应的证据 |
|---|---|---|---|
| 基金基础 | `fund_master(fund_master_id)`、`fund_share_class(fund_code)`、`fund_profile(fund_profile_id)`、`fund_manager_assignment(fund_manager_assignment_id)`、`fund_manager_profile_version(profile_version_id)` | [目录同步](../../app/repositories/fund_sync.py)写产品、份额、档案和任职。[档案读取](../../app/repositories/fund_read.py)按代码查。[当轮档案](../../app/services/fund_daily_profiles.py)保留开工规则 | 同基金同来源档案按当前值更新。产品到份额、费率、经理、合同须绑定生效区间和披露版本，不能拿今天的档案解释旧批次 |
| 基金净值 | `nav_daily(fund_code,nav_date,source_id)`、`fund_dividend(fund_code,source_id,source_event_key)`、`prediction_fact_version(fact_id)`、`source_sync_cursor(source_id,dataset_code,entity_key)` | [净值及分红写入](../../app/repositories/fund_sync.py)、[官网适配](../../app/services/official_fund_nav.py)、[事实归档与读取](../../app/services/prediction_features.py) | 历史事实按基金、类型、来源键、内容摘要去重。旧选择器允许公开时间为空，不能单靠入库时间证明截点前公开。要另核原文版本、分红口径及更正链 |
| 股票行情 | 个股原始响应和回执在 D 盘。邻近表为 `fund_exchange_daily(fund_code,trade_date,source_id)`、`direction_1d_source_version(version_id)` | [行情采集与复核](../../app/services/fund_exposure_quotes.py)按请求和摘要找原响应。[日线版本](../../app/repositories/direction_1d.py)保存基金来源。[证据检查](../../app/services/fund_daily_evidence.py)逐条比对 | 场内基金日线不能顶替股票收盘。按市场、证券、时段、复权口径、公司行动和原始响应定位，保留发布时间依据与可用时刻 |
| 指数行情 | `market_index_catalog(source_id,index_code)`、`market_index_classification(source_id,classification_code)`、`index_weight_snapshot(source_id,index_code,weight_date,constituent_code)`、`benchmark_series(benchmark_code)`、`benchmark_nav_daily(benchmark_code,nav_date)` | [市场参考数据](../../app/repositories/market_reference_sync.py)维护目录和权重。[基准存取](../../app/repositories/benchmark_series.py)与[按日补查](../../app/services/fund_daily_supplements.py)分开 | 目录和授权标记不能证明当日值。另绑定发布方代码、币种、价格或全收益、调样版本和目标基金关系。中债全价总值内部编号仍待核 |
| 基金持仓 | `fund_composition_cache(cache_key)`、`fund_share_snapshot(fund_code,trade_date,source_id)`、`fund_rating_evidence(evidence_hash)` | [报告发布](../../app/services/fund_holdings_publication.py)留原披露。[穿透读取](../../app/services/fund_composition.py)和[缓存](../../app/services/fund_composition_cache.py)校验输入 | 基金份额总量不能推出证券仓位。须绑定报告期、披露时间、总资产或净资产分母、已披露范围、持仓到公司及行业的有效关系。未披露部分保持未知 |
| 基金公告 | `news_item(news_id)`、`news_source_reference(reference_id)`、`market_event(event_id)`、`event_relation(relation_id)`、`fund_analysis_event_parse(cache_key)` | [公告补查](../../app/services/fund_daily_supplements.py)调用市场准备和原文复查。[解析缓存](../../app/integrations/fund_information_analysis.py)与[已审核事件查询](../../app/repositories/event_read.py)各有用途 | 事件到实体已有唯一键，缺按披露版本生效和失效的关系。核产品、适用份额及暂停、更正。目录、解析成功均不能直接作为通过回执 |
| 公司研究 | `news_research_bundle(bundle_hash)`、`news_research_card(bundle_hash,sample_id)`、`fund_analysis_event_parse` | [研究保存](../../app/services/news_research_storage.py)按资料集、修订号追加。[精确读回](../../app/repositories/news_research.py)复核卡片和摘要 | 研究卡片已有公司、报告和事件，不能由卡片存在推断有预测资格。需补原件、财报期间、已实现或计划、解析和计算版本及实际引用者 |
| 宏观政策 | 已有 `news_item`、`market_event`、`event_relation`，汇率和利率的原始响应在资料包 | [目录采样](../../app/services/fund_pilot_collection.py)、[利率与政策补查](../../app/services/fund_daily_supplements.py)、[汇率证据](../../app/services/fund_daily_evidence.py) | 按发布机关、币种方向、报价单位、定盘时刻或政策生效范围区分。另核公布、收到、可用、核实和本轮截点，不能用网页日期补零点 |
| 行业研究 | 已有 `news_research_card`、`event_relation`、`market_index_classification`、`fund_composition_cache` | [资料调查](../../app/services/fund_daily_discovery.py)写观察和线索。[持仓主题](../../app/services/fund_composition.py)及[复查计划](../../app/services/fund_daily_refresh.py)按实际关系读 | 指数行业分类不能代替基金实际暴露。事件合并保留原来源和观点性质，区分政策落实、行业资金及社区讨论。比较组、行业到公司关系按披露版本回查 |
| 资料证据 | 见下表，共 11 张旧表 | [共用原件](../../app/services/original_downloads.py)、[混合读取](../../app/services/material_file_access.py)、[发布归档](../../app/services/prediction_release_evidence.py) | 现有路径、字节摘要、业务摘要、发布编号各有含义。还需独立关联授权边界、来源版本、查变回执、实际使用批次和更正依赖 |

### 资料证据的键与边界

| 层次 | 已有表和键 | 可沿用的内容与限制 |
|---|---|---|
| 来源 | `source_registry(source_id)`、`source_sync_run(sync_run_id)` | [登记查询](../../app/repositories/source_registry.py)和[接口检查](../../app/repositories/market_reference_sync.py)已有来源代码、许可范围、接口名单、核验时间、保留天数和限速。另核实际主体、用途、版本和有效期，不继承其他来源的许可 |
| 定位与解析 | `material_source_location(location)`、`material_extracted_content(source_hash)`、`material_page_representation(source_hash,engine,page_index)`、`material_document_content(source_hash,policy)` | [材料仓库](../../app/services/material_content.py)按路径或摘要定位。位置可变，提取器版本已在列中但不在提取表主键中。新解析要把授权域、原件摘要、解析器与规则版本共同固定 |
| 冻结输入 | `direction_1d_input_revision(revision_sequence)`、`prediction_feature_snapshot(snapshot_id)`、`prediction_task_input` | 后者没有主键，唯一索引为 `(generation_task_id,research_run_id,fund_code)`，空值按相同处理。[任务输入](../../app/services/prediction_task_inputs.py)和[冻结来源](../../app/commands/fund_prediction_v2_sources.py)继续保留各自身份和摘要。共用事实不覆盖各周期的差异 |
| 发布 | `prediction_review_v2_release(release_id)`、`prediction_release_evidence(content_hash)` | [正式发布](../../app/services/prediction_review_v2_publication.py)和共用证据同事务。新索引不能代替业务发布、回读或验收。旧整包和已有引用包都须可还原 |

## 新增范围和回切

[版本 20261216_48](../../alembic/versions/20261216_48_research_evidence.py)接在 `20261126_47` 之后。以下为[模型](../../app/models/fund_evidence_v1.py)和[仓库](../../app/repositories/fund_evidence_index.py)中的新结构，仅描述代码。正式库结构核查没有执行迁移。

| 新表与主键 | 作用 |
|---|---|
| `research_evidence_node(id)` | 来源、解析、事实、按业务日使用的关系、结果、冻结清单分别按规范化摘要固定版本。`kind,lookup_key` 找候选，精确读回校验内容与父版本 |
| `research_evidence_edge(parent,child,role)` | 区分输入依赖与更正关系。只沿实际依赖查受影响的计算，保留旧结果和原链 |
| `research_evidence_relation(id)` | 按授权域、对象、关系类型、披露时间和有效期反查。生效日包含在内，截止日不含在内。更正不得提前影响历史查询 |
| `research_evidence_use(id)` | 核对事实版本、账号范围摘要、单只基金、批次、截点和查变凭据。即便原件共用，每只基金仍须独立核实 |

1. **先读旧版。** 用 [R02 的受控读取](../../app/services/daily_shared_inputs.py)还原原冻结数据，用[清单历史](../../app/services/fund_daily_supplement_history.py)恢复原序。新引用缺件、错版或越权时停止使用该条，不能退回当前最新版。`source_hash`、`content_hash` 等同名列以各自写入算法为准。
2. **只对新内容试写。** [索引服务](../../app/services/fund_evidence_index.py)用 `register` 登记版本，`affected` 查相关基金，`certify` 核授权、关系、时间和本轮查变，`inspect_use` 按原范围读回。[冻结清单](../../app/services/fund_evidence_manifest.py)用 `resolve_packet` 读旧包，`freeze_manifest` 和 `read_manifest` 处理新清单。文件先校验再发布引用，数据库索引由调用方统一提交。保留 `attempted_source`、`attempted_at`、`summary`、`next_source`、`evidence_ref`、`evidence_sha256`、`observations` 和 `public_sources`。每轮按 `refresh_plan` 独立核变化，引用不得指回待办自身。
3. **切换与回切。** 原包与新引用逐项复原相符后才可切换。回切只停新路径写入，保留新格式读取和已用版本。遵守 [R04 的保留规则](fund-research-storage-2026-12-16.md)，不改旧表、不回填、不删除、不据本次检查认定生产验收。

## 复查

从工作区运行下列命令。报告按原字节重读，已存在且不同会报错并保留原件。部署后另建新的检查基线。本次 [6 项隔离测试](../../tests/test_fund_daily_f02_mapping.py)覆盖只读保护、名单、组合键顺序、无主键和缺表的区别，以及重复或非法返回。未读取数据内容，无法由此确认生产记录完整性、查询速度或恢复能力。

```powershell
. .\dev-env.ps1
Set-Location -LiteralPath .\03-python
& .\.venv\Scripts\python.exe -B -X utf8 -m app.commands.fund_daily_f02_mapping
```
