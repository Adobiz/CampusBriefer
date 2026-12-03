"""campus-agent：校园事务聚合的规范化层最小核心。

模块划分：

- ``models``     统一实体（pydantic），与 ``schema/canonical.schema.yaml`` 对应。
- ``connectors`` 平台采集契约（Connector / ConnectorError / dedupe_events）。
- ``store``      SQLite 持久化：events / items / sources / 审计 / 同步水位。
- ``extract``    RawEvent -> Item 的规则抽取与溯源片段。
- ``ingest``     摄取流水线：硬键幂等、软键去重合并、冲突标记、对账。
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
