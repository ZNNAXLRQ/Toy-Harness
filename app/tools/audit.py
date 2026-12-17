"""异步审计端口实现（B）：值脱敏后序列化，委托 StateStore 落 audit_logs。"""

import json
from typing import Any, Mapping, Sequence

from app.common.api.state_store import AuditView, StateStore
from app.common.security import redact, redact_values


class DefaultAuditService:
    """实现 ``app.common.api.audit_service.AuditService`` 端口。"""

    def __init__(self, store: StateStore) -> None:
        self.store = store

    async def log(
        self,
        *,
        action: str,
        actor: str,
        session_id: str | None = None,
        detail: Mapping[str, Any] | str | None = None,
    ) -> AuditView:
        if isinstance(detail, Mapping):
            # 先按值脱敏再 JSON 序列化：避免引号/反斜杠转义后漏掉密钥替换。
            text = json.dumps(redact_values(dict(detail)), ensure_ascii=False)
        elif detail is not None:
            text = redact(detail)
        else:
            text = None
        return await self.store.record_audit(
            action=action,
            actor=actor,
            session_id=session_id,
            detail=text,
        )

    async def query(
        self, *, session_id: str | None = None, limit: int = 100
    ) -> Sequence[AuditView]:
        return await self.store.query_audits(session_id=session_id, limit=limit)


__all__ = ["DefaultAuditService"]
