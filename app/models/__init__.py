"""由 AI 服务维护的 SQLAlchemy 领域模型。"""

from app.models import direction_1d as direction_1d  # 显式登记独立证据表，防止后续迁移误删。
from app.models import fund_evidence_v1 as fund_evidence_v1  # 研究资料版本、关系和逐批次引用。
from app.models import fund_manager_directory as fund_manager_directory  # 经理目录与原基金市场同步范围分开。
from app.models import fund_rating as fund_rating  # 公共评级与个人预测分开存储。
from app.models import material_content as material_content  # 提取信息独立存储，不保留二进制原件。
from app.models.analysis import (
    AnalysisModelRelease,
    BacktestRun,
    FeatureSnapshot,
    ForecastResult,
)
from app.models.benchmark import BenchmarkNavDaily, BenchmarkSeries
from app.models.cash_forecast import CashForecastRecord
from app.models.cash_planned_research import CashPlannedResearchBinding
from app.models.cash_policy_freeze import CashPolicyFreezeRecord
from app.models.cash_prediction_attempt import CashPredictionAttemptRecord
from app.models.cash_reinvestment import CashResearchRun, CashSampleBatch, CashSampleLabel, CashSampleRecord
from app.models.cash_source_observation import CashSourceObservation
from app.models.event import EventRelation, MarketEvent, NewsItem, NewsSourceReference
from app.models.fund import (
    FundDividend,
    FundManagerAssignment,
    FundMaster,
    FundProfile,
    FundShareClass,
    FundShareSnapshot,
    NavDaily,
    SourceRegistry,
    SourceSyncCursor,
    SourceSyncRun,
)
from app.models.historical_nav_sample import (
    HistoricalNavSampleBatch,
    HistoricalNavSampleLabel,
    HistoricalNavSampleRecord,
)
from app.models.market_reference import (
    FundExchangeDaily,
    IndexWeightSnapshot,
    MarketIndexCatalog,
    MarketIndexClassification,
)
from app.models.news_research import NewsResearchBundleRow, NewsResearchCardRow

__all__ = [
    "CashForecastRecord",
    "CashPlannedResearchBinding",
    "CashPolicyFreezeRecord",
    "CashPredictionAttemptRecord",
    "CashResearchRun",
    "CashSampleBatch",
    "CashSampleLabel",
    "CashSampleRecord",
    "CashSourceObservation",
    "BacktestRun",
    "BenchmarkNavDaily",
    "BenchmarkSeries",
    "AnalysisModelRelease",
    "EventRelation",
    "FeatureSnapshot",
    "ForecastResult",
    "FundDividend",
    "FundExchangeDaily",
    "FundManagerAssignment",
    "FundMaster",
    "FundProfile",
    "FundShareClass",
    "FundShareSnapshot",
    "HistoricalNavSampleBatch",
    "HistoricalNavSampleLabel",
    "HistoricalNavSampleRecord",
    "MarketEvent",
    "MarketIndexCatalog",
    "MarketIndexClassification",
    "NavDaily",
    "NewsItem",
    "NewsSourceReference",
    "NewsResearchBundleRow",
    "NewsResearchCardRow",
    "SourceRegistry",
    "SourceSyncCursor",
    "SourceSyncRun",
    "IndexWeightSnapshot",
]
