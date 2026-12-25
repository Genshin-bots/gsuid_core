from typing import Dict

from .models import GSC, GsIntConfig

DASHBOARD_CONFIG: Dict[str, GSC] = {
    "DataRetentionDays": GsIntConfig(
        "数据看板数据保留天数",
        "数据看板统计数据保留天数，超过将被自动清理；0 表示永久保留（默认 300）",
        300,
        options=[0, 30, 90, 180, 300, 365],
    ),
}
