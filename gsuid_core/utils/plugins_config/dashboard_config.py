from typing import Dict

from .models import GSC, GsIntConfig

DEFAULT_DATA_RETENTION_DAYS = 1000
MAX_DATA_RETENTION_DAYS = 36500

DASHBOARD_CONFIG: Dict[str, GSC] = {
    "DataRetentionDays": GsIntConfig(
        "数据看板数据保留天数",
        "每日 00:02 清理超过该天数的看板统计数据；填 0 永久保留（默认 1000，参考值：0、30、90、180、365、1000）",
        DEFAULT_DATA_RETENTION_DAYS,
        max_value=MAX_DATA_RETENTION_DAYS,
    ),
}
