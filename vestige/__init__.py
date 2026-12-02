"""Vestige —— 数据主体权利编排与可验证删除平台。

模块划分见 docs/ARCHITECTURE.md：
  catalog     数据地图（系统 / 数据集 / 字段 / 字段级血缘）
  discovery   PII 采样发现与人工确认
  graph       血缘闭包（影响面计算）
  requests    数据主体请求状态机与计划生成
  executor    跨系统执行引擎（租约 / 退避 / 审批门 / 死信）
  connectors  被治理系统的连接器（内置模拟数据仓库）
  evidence    证据哈希链与删除证明
"""

__version__ = "1.0.0"
