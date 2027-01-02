"""Local account authentication and provider-independent authorization."""

import hashlib
import hmac
import ipaddress
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import HTTPException, Request

import data

SESSION_COOKIE_NAME = "local_account_session"
CSRF_COOKIE_NAME = "local_account_csrf"
SESSION_TTL_SECONDS = 8 * 60 * 60
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_FAILURE_LIMIT = 5
PASSWORD_MIN_LENGTH = 12
ROLES = frozenset({"admin", "clerk", "teacher"})
ROLE_PERMISSIONS = {
    "admin": frozenset({
        "documents:read_all", "documents:ingest", "documents:classify",
        "documents:review", "documents:ask_as_any", "accounts:manage",
    }),
    "clerk": frozenset({
        "documents:read_all", "documents:ingest", "documents:classify",
        "documents:review",
    }),
    "teacher": frozenset({"documents:read_assigned"}),
}

_PASSWORD_HASHER = PasswordHasher()
_DUMMY_PASSWORD_HASH = _PASSWORD_HASHER.hash(secrets.token_urlsafe(32))


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str] = frozenset()
    permissions: frozenset[str] = frozenset()
    person: str | None = None
    document_ids: frozenset[str] = frozenset({"*"})


class AuthenticationProvider(Protocol):
    def authenticate(self, request: Request) -> Principal | None:
        """Return a principal only after verifying the request's identity."""


def normalize_username(username: str) -> str:
    value = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,63}", value):
        raise ValueError("帳號需為 3 至 64 個英文字母、數字、點、底線或連字號。")
    return value


def validate_password(password: str) -> None:
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"密碼至少需要 {PASSWORD_MIN_LENGTH} 個字元。")
    if len(password) > 256:
        raise ValueError("密碼不可超過 256 個字元。")


def hash_password(password: str) -> str:
    validate_password(password)
    return _PASSWORD_HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _PASSWORD_HASHER.verify(password_hash, password)
    except (InvalidHashError, VerifyMismatchError, TypeError):
        return False


def create_account(
    username: str,
    password: str,
    role: str,
    person: str | None = None,
    *,
    created_by: str,
    require_no_admin: bool = False,
) -> dict:
    username = normalize_username(username)
    validate_password(password)
    if role not in ROLES:
        raise ValueError("角色必須是 admin、clerk 或 teacher。")
    if role == "teacher":
        if not isinstance(person, str) or not person.strip():
            raise ValueError("teacher 帳號必須綁定名錄中的收件單位。")
        person = person.strip()
        if person not in data.UNITS:
            raise ValueError("teacher 帳號必須綁定名錄中的處室或組別。")
    elif person is not None:
        raise ValueError("只有 teacher 帳號可設定收件人姓名。")
    return data.create_account(
        account_id=secrets.token_urlsafe(18),
        username=username,
        password_hash=hash_password(password),
        role=role,
        person=person,
        created_by=created_by,
        require_no_admin=require_no_admin,
    )


def _session_cookie_token(request: Request) -> str:
    return request.cookies.get(SESSION_COOKIE_NAME, "")


def _session_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _csrf_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_local_session(request: Request) -> dict | None:
    token = _session_cookie_token(request)
    if not token:
        return None
    return data.get_auth_session(_session_hash(token), int(time.time()))


def _principal_from_session(session: dict) -> Principal | None:
    role = session.get("role")
    permissions = ROLE_PERMISSIONS.get(role)
    if permissions is None:
        return None
    if role == "teacher" and not session.get("person"):
        return None
    return Principal(
        subject=session["username"],
        roles=frozenset({role}),
        permissions=permissions,
        person=session.get("person"),
    )


def current_principal(request: Request) -> Principal | None:
    provider = getattr(request.app.state, "auth_provider", None)
    if provider is not None:
        try:
            principal = provider.authenticate(request)
        except Exception:
            return None
        return principal if isinstance(principal, Principal) and principal.subject.strip() else None
    session = get_local_session(request)
    return _principal_from_session(session) if session else None


def login_origin_allowed(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    try:
        parsed = urlsplit(origin)
        if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
            return False
        if parsed.scheme not in {"https", "http"}:
            return False
        if (parsed.hostname or "").lower() != (request.url.hostname or "").lower():
            return False
        origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        request_port = request.url.port or (443 if request.url.scheme == "https" else 80)
        return parsed.scheme == request.url.scheme and origin_port == request_port
    except ValueError:
        return False


def login(request: Request, username: str, password: str) -> tuple[str, str, dict]:
    try:
        normalized = normalize_username(username)
    except ValueError:
        normalized = username.strip().lower()[:64]
        valid_username = False
    else:
        valid_username = True

    client_host = request.client.host if request.client else "unknown"
    try:
        ip_key = ipaddress.ip_address(client_host).compressed
    except ValueError:
        ip_key = client_host.lower()
    keys = tuple(hashlib.sha256(value.encode("utf-8")).hexdigest()
                 for value in (f"ip:{ip_key}", f"username:{normalized}"))
    now = int(time.time())
    if data.login_rate_limited(keys, now, LOGIN_WINDOW_SECONDS, LOGIN_FAILURE_LIMIT):
        raise HTTPException(429, "登入失敗或暫時無法登入，請稍後再試。")

    account = data.get_account(normalized) if valid_username else None
    stored_hash = account["password_hash"] if account else _DUMMY_PASSWORD_HASH
    password_ok = verify_password(stored_hash, password)
    if not account or not account["active"] or not password_ok:
        data.record_login_failure(keys, now, LOGIN_WINDOW_SECONDS)
        raise HTTPException(401, "帳號或密碼錯誤。")
    permissions = ROLE_PERMISSIONS.get(account["role"])
    if permissions is None or (account["role"] == "teacher" and not account["person"]):
        data.record_login_failure(keys, now, LOGIN_WINDOW_SECONDS)
        raise HTTPException(401, "帳號或密碼錯誤。")

    data.clear_login_failures(keys)
    if _PASSWORD_HASHER.check_needs_rehash(stored_hash):
        data.update_account_password_hash(account["account_id"], hash_password(password))
    data.update_account_last_login(
        account["account_id"], datetime.now(timezone.utc).isoformat()
    )
    session_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    expires_at = now + SESSION_TTL_SECONDS
    data.create_auth_session(
        session_hash=_session_hash(session_token),
        account_id=account["account_id"],
        csrf_hash=_csrf_hash(csrf_token),
        created_at=now,
        expires_at=expires_at,
    )
    return session_token, csrf_token, {
        "username": account["username"],
        "role": account["role"],
        "person": account["person"],
        "expires_at": expires_at,
    }


def verify_csrf(request: Request, session: dict | None = None) -> bool:
    session = session or get_local_session(request)
    if not session:
        return False
    cookie_token = request.cookies.get(CSRF_COOKIE_NAME, "")
    header_token = request.headers.get("x-csrf-token", "")
    if not cookie_token or not header_token:
        return False
    return (
        hmac.compare_digest(cookie_token, header_token)
        and hmac.compare_digest(_csrf_hash(cookie_token), session["csrf_hash"])
    )


def revoke_session(request: Request) -> None:
    token = _session_cookie_token(request)
    if token:
        data.revoke_auth_session(_session_hash(token), int(time.time()))


def require_principal(request: Request) -> Principal:
    provider = getattr(request.app.state, "auth_provider", None)
    if provider is not None:
        try:
            principal = provider.authenticate(request)
        except Exception:
            raise HTTPException(401, "登入驗證失敗，未提供公文資料。") from None
        if not isinstance(principal, Principal) or not principal.subject.strip():
            raise HTTPException(401, "登入驗證失敗，未提供公文資料。")
        return principal
    session = get_local_session(request)
    principal = _principal_from_session(session) if session else None
    if principal is None:
        raise HTTPException(401, "請先登入。")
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
    document = data.get_doc(doc_id)
    if document is None:
        raise HTTPException(404, "找不到可存取的公文")
    if "documents:read_all" not in principal.permissions:
        if ("documents:read_assigned" not in principal.permissions
                or not principal.person or document["sent_to"] != principal.person):
            raise HTTPException(404, "找不到可存取的公文")
    return principal, document


def visible_documents(principal: Principal) -> list[dict]:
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
