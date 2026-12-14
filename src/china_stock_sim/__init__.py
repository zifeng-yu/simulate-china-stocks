"""前向模拟：数据、账本、规则执行与报告已就绪；策略与整体调度待接入。"""

__version__ = "0.1.0"

# Capture installed sources before lazy imports can span a release switch.
from china_stock_sim.common import validator_sources as _validator_sources  # noqa: F401
