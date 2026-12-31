"""Provider-independent authentication and authorization boundaries.

No identity provider is configured by default. A future adapter must derive
Principal values from verified identity claims, never from request fields.
"""
import logging
from dataclasses import dataclass
from typing import Protocol

from fastapi import HTTPException, Request

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str] = frozenset()
    permissions: frozenset[str] = frozenset()
    person: str | None = None
    document_ids: frozenset[str] = frozenset()


class AuthenticationProvider(Protocol):
    def authenticate(self, request: Request) -> Principal | None:
        """Return a principal only after verifying the request's identity."""


def require_principal(request: Request) -> Principal:
    provider = getattr(request.app.state, "auth_provider", None)
    if provider is None:
        raise HTTPException(401, "尚未設定學校登入服務；請先完成身分驗證設定。")
    try:
        principal = provider.authenticate(request)
    except Exception:
        logger.warning("Authentication provider failed; request denied")
        raise HTTPException(401, "登入驗證失敗，未提供公文資料。") from None
    if not isinstance(principal, Principal) or not principal.subject.strip():
        raise HTTPException(401, "登入驗證失敗，未提供公文資料。")
    return principal


def require_permission(request: Request, permission: str) -> Principal:
    principal = require_principal(request)
    if permission not in principal.permissions:
        raise HTTPException(403, "目前身分沒有執行此操作的權限。")
    return principal


def require_document_scope(principal: Principal, doc_id: str):
    if "*" not in principal.document_ids and doc_id not in principal.document_ids:
        raise HTTPException(404, "找不到可存取的公文")


def require_document_read(request: Request, doc_id: str) -> tuple[Principal, dict]:
    principal = require_principal(request)
    if not ({"documents:read_all", "documents:read_assigned"} & principal.permissions):
        raise HTTPException(403, "目前身分沒有查閱公文的權限。")
    require_document_scope(principal, doc_id)
    import data

    document = data.get_doc(doc_id)
    if document is None:
        raise HTTPException(404, "找不到可存取的公文")
    if "documents:read_all" not in principal.permissions:
        if ("documents:read_assigned" not in principal.permissions
                or not principal.person or document["sent_to"] != principal.person):
            raise HTTPException(404, "找不到可存取的公文")
    return principal, document


def visible_documents(principal: Principal) -> list[dict]:
    import data

    if "documents:read_all" in principal.permissions:
        return [
            document for document in data.all_docs()
            if "*" in principal.document_ids or document["id"] in principal.document_ids
        ]
    if "documents:read_assigned" not in principal.permissions or not principal.person:
        raise HTTPException(403, "目前身分沒有查閱公文的權限。")
    return [
        document for document in data.all_docs()
        if document["sent_to"] == principal.person
        and ("*" in principal.document_ids or document["id"] in principal.document_ids)
    ]
