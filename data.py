"""公文、人員與資料庫。app.py、agent.py、run_golden.py 共用。"""
import csv
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from unit_directory import UNIT_BY_NAME, UNIT_RESPONSIBILITIES, unit_hierarchy

HERE = Path(__file__).parent
DB = HERE / "demo.db"
UPLOAD_DIR = HERE / "uploads"
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY: set[str] = set()

# 目前可供新初分、改派及新帳號使用的收件單位；舊資料不會因此被遷移。
UNITS = UNIT_RESPONSIBILITIES
# Keep the old name as a compatibility alias for callers outside this application.
PEOPLE = UNITS
TOPICS = ["課程教學", "研習會議", "競賽徵稿", "藝文活動", "獎助學金", "校園安全", "性別平等", "人事", "資訊", "其他"]
ACTIONS = ["要辦理", "要轉知", "僅知悉"]


def read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def ensure_schema():
    """Apply the additive database migrations for the currently configured DB."""
    _ensure_schema()


def _ensure_schema():
    database = str(Path(DB).resolve())
    with _SCHEMA_LOCK:
        if database in _SCHEMA_READY:
            return
        conn = sqlite3.connect(DB, timeout=30)
        try:
            conn.execute("begin immediate")
            conn.row_factory = sqlite3.Row
            conn.execute("""create table if not exists results (
                doc_id text primary key, recipient text, topic text, action text, reason text,
                steps text, sent_to text, evidence text, responsibility_basis text,
                uncertainty text, department text, division text,
                co_units text not null default '[]', confidence real,
                review_required integer not null default 1)""")
            result_columns = {row["name"] for row in conn.execute("pragma table_info(results)")}
            result_migrations = {
                "evidence": "text",
                "responsibility_basis": "text",
                "uncertainty": "text",
                "department": "text",
                "division": "text",
                "co_units": "text not null default '[]'",
                "confidence": "real",
                "review_required": "integer not null default 1",
            }
            for column, definition in result_migrations.items():
                if column not in result_columns:
                    conn.execute(f"alter table results add column {column} {definition}")
            conn.execute("""create table if not exists ingested_documents (
                doc_id text primary key,
                sha256 text not null unique,
                original_filename text not null,
                stored_path text not null,
                file_type text not null,
                subject text not null,
                issuer text not null,
                doc_no text not null,
                date text not null,
                source text not null default 'legacy-import',
                page_count integer not null,
                page_texts text not null,
                text text not null,
                ingestion_status text not null,
                status_detail text not null,
                classification_status text not null default 'pending',
                classification_detail text not null default '',
                ai_processing_allowed integer not null default 0,
                review_status text not null default 'pending',
                integrity_review_status text not null default 'pending',
                created_at text not null
            )""")
            ingested_columns = {
                row["name"] for row in conn.execute("pragma table_info(ingested_documents)")
            }
            if "source" not in ingested_columns:
                conn.execute(
                    "alter table ingested_documents add column source text not null default 'legacy-import'"
                )
            if "review_status" not in ingested_columns:
                conn.execute(
                    "alter table ingested_documents add column review_status text not null default 'pending'"
                )
            if "ai_processing_allowed" not in ingested_columns:
                conn.execute(
                    "alter table ingested_documents add column ai_processing_allowed integer not null default 0"
                )
            if "integrity_review_status" not in ingested_columns:
                conn.execute(
                    "alter table ingested_documents add column integrity_review_status text not null default 'pending'"
                )
            conn.execute(
                """update ingested_documents set integrity_review_status = 'not_required'
                   where ingestion_status = 'ready' and integrity_review_status = 'pending'"""
            )
            conn.execute("""create table if not exists audit_events (
                event_id integer primary key,
                doc_id text not null,
                event_type text not null,
                actor text not null,
                details text not null,
                created_at text not null
            )""")
            conn.execute("create index if not exists audit_events_doc_id on audit_events(doc_id, event_id)")
            conn.execute("""create table if not exists review_events (
                review_id integer primary key,
                doc_id text not null,
                decision text not null,
                original_suggestion text not null,
                selected_recipient text,
                actor text not null,
                reason text not null,
                created_at text not null
            )""")
            conn.execute("create index if not exists review_events_doc_id on review_events(doc_id, review_id)")
            conn.execute("""create table if not exists integrity_review_events (
                review_id integer primary key,
                doc_id text not null,
                decision text not null,
                actor text not null,
                reason text not null,
                created_at text not null
            )""")
            conn.execute(
                "create index if not exists integrity_review_events_doc_id on integrity_review_events(doc_id, review_id)"
            )
            conn.execute("""create table if not exists classification_runs (
                run_id integer primary key,
                doc_id text not null,
                recipient text not null,
                department text,
                division text,
                co_units text not null default '[]',
                confidence real,
                review_required integer not null default 1,
                topic text not null,
                action text not null,
                reason text not null,
                evidence text not null,
                responsibility_basis text not null,
                uncertainty text not null,
                steps text not null,
                created_at text not null
            )""")
            run_columns = {
                row["name"] for row in conn.execute("pragma table_info(classification_runs)")
            }
            run_migrations = {
                "department": "text",
                "division": "text",
                "co_units": "text not null default '[]'",
                "confidence": "real",
                "review_required": "integer not null default 1",
            }
            for column, definition in run_migrations.items():
                if column not in run_columns:
                    conn.execute(
                        f"alter table classification_runs add column {column} {definition}"
                    )
            conn.execute(
                "create index if not exists classification_runs_doc_id on classification_runs(doc_id, run_id)"
            )
            conn.execute("""create table if not exists legacy_classification_snapshots (
                snapshot_id integer primary key,
                doc_id text not null,
                snapshot_sha256 text not null,
                payload text not null,
                captured_at text not null,
                unique(doc_id, snapshot_sha256)
            )""")
            conn.execute(
                """create index if not exists legacy_classification_doc_id
                   on legacy_classification_snapshots(doc_id, snapshot_id)"""
            )
            conn.execute("""create table if not exists agent_access_authorizations (
                doc_id text primary key,
                decision text not null default 'pending'
                    check(decision in ('pending', 'allowed', 'denied')),
                actor text not null default '',
                reason text not null default '',
                decided_at text,
                classification_status text not null default 'pending'
                    check(classification_status in ('pending', 'processing', 'classified', 'error', 'blocked')),
                classification_detail text not null default '',
                created_at text not null,
                updated_at text not null
            )""")
            conn.execute("""create table if not exists agent_access_events (
                event_id integer primary key,
                doc_id text not null,
                decision text not null check(decision in ('allow', 'deny')),
                actor text not null,
                reason text not null default '',
                created_at text not null
            )""")
            conn.execute(
                "create index if not exists agent_access_events_doc_id on agent_access_events(doc_id, event_id)"
            )
            conn.execute(
                "create index if not exists agent_access_queue on agent_access_authorizations(decision, classification_status)"
            )
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                """insert or ignore into agent_access_authorizations (
                       doc_id, decision, classification_status, classification_detail, created_at, updated_at
                   )
                   select doc_id, 'pending', classification_status, classification_detail, created_at, created_at
                   from ingested_documents"""
            )
            conn.execute(
                """insert or ignore into agent_access_authorizations (
                       doc_id, decision, classification_status, created_at, updated_at
                   )
                   select doc_id, 'pending',
                       case when trim(coalesce(recipient, '')) != ''
                                  or trim(coalesce(sent_to, '')) != ''
                            then 'classified' else 'pending' end,
                       ?, ?
                   from results""",
                (now, now),
            )
            conn.execute("""create table if not exists auth_accounts (
                account_id text primary key,
                username text not null collate nocase unique,
                password_hash text not null,
                role text not null,
                person text,
                active integer not null default 1,
                created_at text not null,
                created_by text not null,
                last_login_at text
            )""")
            conn.execute("""create table if not exists auth_sessions (
                session_hash text primary key,
                account_id text not null,
                csrf_hash text not null,
                created_at integer not null,
                expires_at integer not null,
                revoked_at integer,
                foreign key (account_id) references auth_accounts(account_id)
            )""")
            conn.execute(
                "create index if not exists auth_sessions_account_id on auth_sessions(account_id)"
            )
            conn.execute(
                "create index if not exists auth_sessions_expiry on auth_sessions(expires_at)"
            )
            conn.execute("""create table if not exists auth_login_attempts (
                rate_key text primary key,
                window_started_at integer not null,
                failures integer not null
            )""")
            conn.execute("""create table if not exists auth_audit_events (
                audit_id integer primary key,
                account_id text not null,
                username text not null,
                event_type text not null,
                actor text not null,
                details text not null,
                created_at text not null
            )""")
            conn.execute(
                "create index if not exists auth_audit_events_account_id on auth_audit_events(account_id, audit_id)"
            )
            conn.commit()
            _SCHEMA_READY.add(database)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _connect():
    _ensure_schema()
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def account_count(role: str | None = None) -> int:
    conn = _connect()
    try:
        if role is None:
            row = conn.execute("select count(*) from auth_accounts").fetchone()
        else:
            row = conn.execute(
                "select count(*) from auth_accounts where role = ?", (role,)
            ).fetchone()
        return int(row[0])
    finally:
        conn.close()


def get_account(username: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute(
            "select * from auth_accounts where username = ? collate nocase",
            (username,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_account_by_id(account_id: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute(
            "select * from auth_accounts where account_id = ?", (account_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def create_account(
    *,
    account_id: str,
    username: str,
    password_hash: str,
    role: str,
    person: str | None,
    created_by: str,
    require_no_admin: bool = False,
) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        conn.execute("begin immediate")
        if require_no_admin and conn.execute(
            "select 1 from auth_accounts where role = 'admin' limit 1"
        ).fetchone():
            raise ValueError("已存在管理員帳號；bootstrap 僅可建立第一個管理員。")
        conn.execute(
            """insert into auth_accounts (
                account_id, username, password_hash, role, person,
                active, created_at, created_by
            ) values (?, ?, ?, ?, ?, 1, ?, ?)""",
            (account_id, username, password_hash, role, person, now, created_by),
        )
        conn.commit()
        return get_account_by_id(account_id) or {}
    except sqlite3.IntegrityError as error:
        conn.rollback()
        raise ValueError("帳號名稱已使用。") from error
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_account_password_hash(account_id: str, password_hash: str) -> None:
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "update auth_accounts set password_hash = ? where account_id = ?",
                (password_hash, account_id),
            )
    finally:
        conn.close()


def update_account_last_login(account_id: str, timestamp: str) -> None:
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "update auth_accounts set last_login_at = ? where account_id = ?",
                (timestamp, account_id),
            )
    finally:
        conn.close()


def list_accounts() -> list[dict]:
    conn = _connect()
    try:
        rows = conn.execute(
            """select account_id, username, role, person, active, created_at,
                      created_by, last_login_at
               from auth_accounts order by username collate nocase"""
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def create_auth_session(
    *, session_hash: str, account_id: str, csrf_hash: str, created_at: int, expires_at: int
) -> None:
    conn = _connect()
    try:
        conn.execute("begin immediate")
        conn.execute(
            """delete from auth_sessions
               where expires_at <= ? or (revoked_at is not null and revoked_at < ?)""",
            (created_at, created_at - 24 * 60 * 60),
        )
        conn.execute(
            """insert into auth_sessions (
                session_hash, account_id, csrf_hash, created_at, expires_at
            ) values (?, ?, ?, ?, ?)""",
            (session_hash, account_id, csrf_hash, created_at, expires_at),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_auth_session(session_hash: str, now: int) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute(
            """select s.session_hash, s.account_id, s.csrf_hash, s.expires_at,
                      a.username, a.role, a.person
               from auth_sessions s
               join auth_accounts a on a.account_id = s.account_id
               where s.session_hash = ? and s.revoked_at is null
                 and s.expires_at > ? and a.active = 1""",
            (session_hash, now),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def revoke_auth_session(session_hash: str, now: int) -> None:
    conn = _connect()
    try:
        with conn:
            conn.execute(
                """update auth_sessions set revoked_at = ?
                   where session_hash = ? and revoked_at is null""",
                (now, session_hash),
            )
    finally:
        conn.close()


def reset_account_password(
    *, account_id: str, password_hash: str, actor: str
) -> dict:
    now = datetime.now(timezone.utc)
    created_at = now.isoformat()
    revoked_at = int(now.timestamp())
    conn = _connect()
    try:
        conn.execute("begin immediate")
        account = conn.execute(
            "select account_id, username from auth_accounts where account_id = ?",
            (account_id,),
        ).fetchone()
        if account is None:
            raise ValueError("找不到帳號；若尚未建立第一位管理員，請先執行 bootstrap-admin。")
        conn.execute(
            "update auth_accounts set password_hash = ? where account_id = ?",
            (password_hash, account_id),
        )
        revoked = conn.execute(
            """update auth_sessions set revoked_at = ?
               where account_id = ? and revoked_at is null""",
            (revoked_at, account_id),
        )
        details = f"sessions_revoked={revoked.rowcount}"
        audit = conn.execute(
            """insert into auth_audit_events (
                account_id, username, event_type, actor, details, created_at
            ) values (?, ?, 'password_reset', ?, ?, ?)""",
            (account["account_id"], account["username"], actor, details, created_at),
        )
        conn.commit()
        return {
            "account_id": account["account_id"],
            "username": account["username"],
            "sessions_revoked": revoked.rowcount,
            "audit_id": audit.lastrowid,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def login_rate_limited(rate_keys: tuple[str, ...], now: int, window: int, limit: int) -> bool:
    conn = _connect()
    try:
        for key in rate_keys:
            row = conn.execute(
                "select window_started_at, failures from auth_login_attempts where rate_key = ?",
                (key,),
            ).fetchone()
            if row and now - row["window_started_at"] < window and row["failures"] >= limit:
                return True
        return False
    finally:
        conn.close()


def record_login_failure(rate_keys: tuple[str, ...], now: int, window: int) -> None:
    conn = _connect()
    try:
        conn.execute("begin immediate")
        for key in rate_keys:
            row = conn.execute(
                "select window_started_at, failures from auth_login_attempts where rate_key = ?",
                (key,),
            ).fetchone()
            if not row or now - row["window_started_at"] >= window:
                conn.execute(
                    """insert into auth_login_attempts (rate_key, window_started_at, failures)
                       values (?, ?, 1)
                       on conflict(rate_key) do update set
                         window_started_at = excluded.window_started_at, failures = 1""",
                    (key, now),
                )
            else:
                conn.execute(
                    "update auth_login_attempts set failures = failures + 1 where rate_key = ?",
                    (key,),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def clear_login_failures(rate_keys: tuple[str, ...]) -> None:
    conn = _connect()
    try:
        with conn:
            conn.executemany(
                "delete from auth_login_attempts where rate_key = ?",
                [(key,) for key in rate_keys],
            )
    finally:
        conn.close()


def save(doc_id: str, **values):
    """存 agent 的建議，或存已經傳給誰。"""
    values = dict(values)
    recipient = values.get("recipient")
    if "department" not in values or "division" not in values:
        department, division = unit_hierarchy(recipient) if isinstance(recipient, str) else (None, None)
        values.setdefault("department", department)
        values.setdefault("division", division)
    values.setdefault("co_units", [])
    values.setdefault("confidence", None)
    values.setdefault("review_required", True)
    co_units = values["co_units"]
    if not isinstance(co_units, list) or any(
        not isinstance(unit, str) or unit not in UNIT_BY_NAME or not UNIT_BY_NAME[unit].routable
        for unit in co_units
    ):
        raise ValueError("co_units must be a list of routable directory units")
    if len(co_units) != len(set(co_units)):
        raise ValueError("co_units must not contain duplicate units")
    if type(values["review_required"]) is not bool or not values["review_required"]:
        raise ValueError("review_required must remain true until a human review")
    confidence = values["confidence"]
    if confidence is not None and (
        isinstance(confidence, bool)
        or not isinstance(confidence, (int, float))
        or not 0 <= confidence <= 1
    ):
        raise ValueError("confidence must be between 0 and 1 or None")
    values["co_units"] = json.dumps(co_units, ensure_ascii=False)
    values["review_required"] = int(values["review_required"])
    conn = _connect()
    try:
        with conn:  # 離開時自動 commit
            conn.execute("insert or ignore into results (doc_id) values (?)", (doc_id,))
            columns = ", ".join(f"{name} = ?" for name in values)  # 欄位名稱只來自程式，不是使用者輸入
            if columns:
                conn.execute(f"update results set {columns} where doc_id = ?", (*values.values(), doc_id))
            if {
                "recipient", "topic", "action", "reason", "evidence",
                "responsibility_basis", "uncertainty", "steps",
            } <= values.keys():
                conn.execute(
                    """insert into classification_runs (
                        doc_id, recipient, department, division, co_units, confidence,
                        review_required, topic, action, reason, evidence,
                        responsibility_basis, uncertainty, steps, created_at
                    ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        doc_id, values["recipient"], values["department"], values["division"],
                        values["co_units"], confidence, values["review_required"],
                        values["topic"], values["action"], values["reason"], values["evidence"],
                        values["responsibility_basis"], values["uncertainty"], values["steps"],
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
    finally:
        conn.close()


def register_ingested_document(document: dict) -> tuple[dict, bool]:
    """新增收文；以內容 SHA-256 去重，重複匯入只回傳既有資料。"""
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with conn:
            existing = conn.execute(
                "select * from ingested_documents where sha256 = ?", (document["sha256"],)
            ).fetchone()
            if existing:
                return dict(existing), False
            conn.execute(
                """insert into ingested_documents (
                    doc_id, sha256, original_filename, stored_path, file_type, subject, issuer,
                    doc_no, date, source, page_count, page_texts, text, ingestion_status,
                    status_detail, classification_status, classification_detail, ai_processing_allowed,
                    review_status, integrity_review_status, created_at
                    ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', 0, 'pending', ?, ?)""",
                (
                    document["doc_id"], document["sha256"], document["original_filename"],
                    document["stored_path"], document["file_type"], document["subject"],
                    document["issuer"], document["doc_no"], document["date"], document["source"],
                    document["page_count"], json.dumps(document["page_texts"], ensure_ascii=False),
                    document["text"], document["ingestion_status"], document["status_detail"],
                    "not_required" if document["ingestion_status"] == "ready" else "pending",
                    now,
                ),
            )
            conn.execute(
                "insert into audit_events (doc_id, event_type, actor, details, created_at) values (?, ?, ?, ?, ?)",
                (document["doc_id"], "received", "system", document["ingestion_status"], now),
            )
            conn.execute(
                """insert or ignore into agent_access_authorizations (
                       doc_id, decision, actor, reason, decided_at, classification_status,
                       classification_detail, created_at, updated_at
                   ) values (?, 'pending', '', '', null, 'pending', '', ?, ?)""",
                (document["doc_id"], now, now),
            )
            created = conn.execute(
                "select * from ingested_documents where doc_id = ?", (document["doc_id"],)
            ).fetchone()
            return dict(created), True
    except sqlite3.IntegrityError:
        existing = conn.execute(
            "select * from ingested_documents where sha256 = ?", (document["sha256"],)
        ).fetchone()
        if existing:
            return dict(existing), False
        raise
    finally:
        conn.close()


def ensure_agent_access_records(documents: list[dict]) -> None:
    if not documents:
        return
    now = datetime.now(timezone.utc).isoformat()
    rows = []
    for document in documents:
        status = document.get("classification_status")
        if status not in {"pending", "processing", "classified", "error", "blocked"}:
            status = "classified" if document.get("recipient") or document.get("sent_to") else "pending"
        rows.append((
            document["id"],
            status,
            document.get("classification_detail") or "",
            document.get("created_at") or now,
            now,
        ))
    conn = _connect()
    try:
        with conn:
            conn.executemany(
                """insert or ignore into agent_access_authorizations (
                       doc_id, decision, classification_status, classification_detail,
                       created_at, updated_at
                   ) values (?, 'pending', ?, ?, ?, ?)""",
                rows,
            )
    finally:
        conn.close()


def get_agent_access_records(doc_ids: list[str] | None = None) -> dict[str, dict]:
    conn = _connect()
    try:
        if doc_ids is None:
            rows = conn.execute("select * from agent_access_authorizations").fetchall()
        elif not doc_ids:
            return {}
        else:
            placeholders = ",".join("?" for _ in doc_ids)
            rows = conn.execute(
                f"select * from agent_access_authorizations where doc_id in ({placeholders})",
                doc_ids,
            ).fetchall()
        return {row["doc_id"]: dict(row) for row in rows}
    finally:
        conn.close()


def decide_agent_access(
    doc_ids: list[str],
    *,
    decision: str,
    actor: str,
    reason: str = "",
    legacy_readiness: dict[str, bool] | None = None,
) -> list[dict]:
    if decision not in {"allow", "deny"}:
        raise ValueError("decision must be allow or deny")
    if len(doc_ids) != 1 or len(doc_ids) != len(set(doc_ids)):
        raise ValueError("each authorization decision must contain exactly one unique document ID")
    legacy_readiness = legacy_readiness or {}
    reason = reason.strip()
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    changed: set[str] = set()
    try:
        conn.execute("begin immediate")
        for doc_id in doc_ids:
            ingested = conn.execute(
                "select * from ingested_documents where doc_id = ?", (doc_id,)
            ).fetchone()
            result = conn.execute(
                "select recipient, sent_to from results where doc_id = ?", (doc_id,)
            ).fetchone()
            initial_status = (
                ingested["classification_status"] if ingested
                else "classified" if result and (result["recipient"] or result["sent_to"])
                else "pending"
            )
            conn.execute(
                """insert or ignore into agent_access_authorizations (
                       doc_id, decision, classification_status, created_at, updated_at
                   ) values (?, 'pending', ?, ?, ?)""",
                (doc_id, initial_status, now, now),
            )
            current = conn.execute(
                "select decision from agent_access_authorizations where doc_id = ?",
                (doc_id,),
            ).fetchone()
            normalized_decision = {"allow": "allowed", "deny": "denied"}[decision]
            if current["decision"] not in {"pending", normalized_decision}:
                raise ValueError(f"{doc_id} 已有相反的授權決定")

        for doc_id in doc_ids:
            authorization = conn.execute(
                "select decision from agent_access_authorizations where doc_id = ?",
                (doc_id,),
            ).fetchone()
            normalized_decision = {"allow": "allowed", "deny": "denied"}[decision]
            if authorization["decision"] == normalized_decision:
                continue

            ingested = conn.execute(
                "select * from ingested_documents where doc_id = ?", (doc_id,)
            ).fetchone()
            result = conn.execute(
                "select recipient, sent_to from results where doc_id = ?", (doc_id,)
            ).fetchone()
            is_ready = False
            detail = ""
            if decision == "deny":
                classification_status = "blocked"
                detail = "使用者拒絕 Agent 讀取；原始公文保留並交由人工處理。"
            elif ingested:
                page_texts = json.loads(ingested["page_texts"])
                is_ready = (
                    ingested["ingestion_status"] == "ready"
                    and bool(page_texts)
                    and all(isinstance(text, str) and text.strip() for text in page_texts)
                    and len("".join(page_texts).strip()) >= 50
                )
                if is_ready and not (result and (result["recipient"] or result["sent_to"])):
                    classification_status = "pending"
                elif is_ready:
                    classification_status = "classified"
                else:
                    classification_status = "blocked"
                    detail = ingested["status_detail"] or (
                        "文件尚未通過文字及完整性檢查；需人工處理，未送交 Agent。"
                    )
            elif result and (result["recipient"] or result["sent_to"]):
                classification_status = "classified"
                is_ready = True
            elif legacy_readiness.get(doc_id, False):
                classification_status = "pending"
                is_ready = True
            else:
                classification_status = "blocked"
                detail = "既有公文缺少足夠文字內容；需人工處理，未送交 Agent。"

            conn.execute(
                """update agent_access_authorizations
                   set decision = ?, actor = ?, reason = ?, decided_at = ?,
                       classification_status = ?, classification_detail = ?, updated_at = ?
                   where doc_id = ? and decision = 'pending'""",
                ("allowed" if decision == "allow" else "denied", actor, reason, now,
                 classification_status, detail, now, doc_id),
            )
            if ingested:
                conn.execute(
                    """update ingested_documents
                       set ai_processing_allowed = ?, classification_status = ?,
                           classification_detail = ?
                       where doc_id = ?""",
                    (int(decision == "allow" and is_ready), classification_status, detail, doc_id),
                )
                conn.execute(
                    """insert into audit_events (doc_id, event_type, actor, details, created_at)
                       values (?, ?, ?, ?, ?)""",
                    (doc_id, f"agent_access_{decision}", actor, reason, now),
                )
            conn.execute(
                """insert into agent_access_events (doc_id, decision, actor, reason, created_at)
                   values (?, ?, ?, ?, ?)""",
                (doc_id, decision, actor, reason, now),
            )
            changed.add(doc_id)

        records = []
        for doc_id in doc_ids:
            row = conn.execute(
                "select * from agent_access_authorizations where doc_id = ?", (doc_id,)
            ).fetchone()
            records.append({**dict(row), "changed": doc_id in changed})
        conn.commit()
        return records
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def update_agent_classification_status(doc_id: str, *, classification_status: str, detail: str = ""):
    allowed = {"pending", "processing", "classified", "error", "blocked"}
    if classification_status not in allowed:
        raise ValueError(f"Unknown classification status: {classification_status}")
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with conn:
            conn.execute(
                """update agent_access_authorizations
                   set classification_status = ?, classification_detail = ?, updated_at = ?
                   where doc_id = ?""",
                (classification_status, detail, now, doc_id),
            )
            cursor = conn.execute(
                """update ingested_documents
                   set classification_status = ?, classification_detail = ?
                   where doc_id = ?""",
                (classification_status, detail, doc_id),
            )
            if cursor.rowcount:
                conn.execute(
                    """insert into audit_events (doc_id, event_type, actor, details, created_at)
                       values (?, ?, 'system', ?, ?)""",
                    (doc_id, f"classification_{classification_status}", detail, now),
                )
    finally:
        conn.close()


def update_ingested_status(doc_id: str, *, classification_status: str, detail: str = ""):
    allowed = {"pending", "processing", "classified", "error", "blocked"}
    if classification_status not in allowed:
        raise ValueError(f"Unknown classification status: {classification_status}")
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with conn:
            cursor = conn.execute(
                """update ingested_documents
                   set classification_status = ?, classification_detail = ?
                   where doc_id = ?""",
                (classification_status, detail, doc_id),
            )
            conn.execute(
                """update agent_access_authorizations
                   set classification_status = ?, classification_detail = ?, updated_at = ?
                   where doc_id = ?""",
                (classification_status, detail, now, doc_id),
            )
            if cursor.rowcount:
                conn.execute(
                    "insert into audit_events (doc_id, event_type, actor, details, created_at) values (?, ?, ?, ?, ?)",
                    (doc_id, f"classification_{classification_status}", "system", detail, now),
                )
    finally:
        conn.close()


def claim_ingested_classification(doc_id: str) -> bool:
    """Compatibility wrapper for an ingested document's authorized claim."""
    return claim_authorized_classification(doc_id)


def claim_authorized_classification(
    doc_id: str,
    *,
    legacy_ready: bool = False,
    allow_classified: bool = False,
    actor: str = "system",
) -> bool:
    """Atomically claim an authorized initial classification or explicit rerun."""
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        conn.execute("begin immediate")
        authorization = conn.execute(
            """select decision, classification_status from agent_access_authorizations
               where doc_id = ?""",
            (doc_id,),
        ).fetchone()
        if not authorization or authorization["decision"] != "allowed":
            return False
        ingested = conn.execute(
            """select ingestion_status, ai_processing_allowed from ingested_documents
               where doc_id = ?""",
            (doc_id,),
        ).fetchone()
        if ingested:
            if ingested["ingestion_status"] != "ready" or not ingested["ai_processing_allowed"]:
                return False
        elif not legacy_ready:
            return False
        eligible_statuses = (
            ("classified",) if allow_classified else ("pending", "error", "blocked")
        )
        if authorization["classification_status"] not in eligible_statuses:
            return False

        status_placeholders = ",".join("?" for _ in eligible_statuses)
        updated = conn.execute(
            f"""update agent_access_authorizations
                set classification_status = 'processing', classification_detail = '', updated_at = ?
                where doc_id = ? and decision = 'allowed'
                  and classification_status in ({status_placeholders})""",
            (now, doc_id, *eligible_statuses),
        )
        if not updated.rowcount:
            return False
        previous_assignment = conn.execute(
            "select sent_to from results where doc_id = ?", (doc_id,)
        ).fetchone()
        if ingested:
            if allow_classified:
                conn.execute(
                    """update ingested_documents
                       set classification_status = 'processing', classification_detail = '',
                           review_status = 'pending'
                       where doc_id = ?""",
                    (doc_id,),
                )
            else:
                conn.execute(
                    """update ingested_documents
                       set classification_status = 'processing', classification_detail = ''
                       where doc_id = ?""",
                    (doc_id,),
                )
        if allow_classified:
            conn.execute(
                """insert into audit_events (doc_id, event_type, actor, details, created_at)
                   values (?, 'classification_reassignment_requested', ?, ?, ?)""",
                (
                    doc_id,
                    actor,
                    json.dumps(
                        {
                            "sent_to_preserved": previous_assignment["sent_to"]
                            if previous_assignment else None,
                            "review_status": "pending",
                            "note": "Agent suggestion rerun; formal assignment remains unchanged pending human review.",
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
        if ingested:
            conn.execute(
                """insert into audit_events (doc_id, event_type, actor, details, created_at)
                   values (?, 'classification_processing', 'system', '', ?)""",
                (doc_id, now),
            )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def block_unapproved_pending_classifications() -> int:
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with conn:
            conn.execute("begin immediate")
            rows = conn.execute(
                """select doc_id, ingestion_status, ai_processing_allowed
                   from ingested_documents
                   where classification_status = 'pending'
                     and (ingestion_status != 'ready' or ai_processing_allowed = 0)"""
            ).fetchall()
            if not rows:
                return 0
            changed = 0
            for row in rows:
                reason = (
                    "等待授權人員確認此完整文件非密件／非限制資料，並同意傳送至設定的 MODEL_URL。"
                    if row["ingestion_status"] == "ready"
                    else "文件尚未通過 OCR／完整性檢查；需人工處理後才能送一般 Agent。"
                )
                cursor = conn.execute(
                    """update ingested_documents
                       set classification_status = 'blocked', classification_detail = ?
                       where doc_id = ? and classification_status = 'pending'""",
                    (reason, row["doc_id"]),
                )
                if cursor.rowcount:
                    conn.execute(
                        """update agent_access_authorizations
                           set classification_status = 'blocked', classification_detail = ?, updated_at = ?
                           where doc_id = ?""",
                        (reason, now, row["doc_id"]),
                    )
                    conn.execute(
                        """insert into audit_events (doc_id, event_type, actor, details, created_at)
                           values (?, 'classification_blocked', 'system', ?, ?)""",
                        (row["doc_id"], reason, now),
                    )
                    changed += 1
            return changed
    finally:
        conn.close()


def pending_ingested_classification_ids() -> list[str]:
    return pending_authorized_classification_ids(ingested_only=True)


def pending_authorized_classification_ids(*, ingested_only: bool = False) -> list[str]:
    conn = _connect()
    try:
        if ingested_only:
            rows = conn.execute(
                """select a.doc_id from agent_access_authorizations a
                   join ingested_documents i on i.doc_id = a.doc_id
                   where a.decision = 'allowed' and a.classification_status = 'pending'
                     and i.ingestion_status = 'ready' and i.ai_processing_allowed = 1
                   order by a.created_at, a.doc_id"""
            ).fetchall()
        else:
            rows = conn.execute(
                """select doc_id from agent_access_authorizations
                   where decision = 'allowed' and classification_status = 'pending'
                   order by created_at, doc_id"""
            ).fetchall()
        return [row["doc_id"] for row in rows]
    finally:
        conn.close()


def clear_ingested_for_ai(doc_id: str, *, actor: str, reason: str):
    if not reason.strip():
        raise ValueError("human clearance reason is required")
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with conn:
            cursor = conn.execute(
                """update ingested_documents set ai_processing_allowed = 1
                   where doc_id = ? and ingestion_status = 'ready'
                     and exists (
                         select 1 from agent_access_authorizations
                         where doc_id = ? and decision = 'allowed'
                     )""",
                (doc_id, doc_id),
            )
            if not cursor.rowcount:
                raise ValueError("document must be explicitly allowed in the Agent authorization queue")
            conn.execute(
                """insert into audit_events (doc_id, event_type, actor, details, created_at)
                   values (?, ?, ?, ?, ?)""",
                (doc_id, "ai_processing_cleared", actor, reason.strip(), now),
            )
    finally:
        conn.close()


def recover_abandoned_classifications():
    """Mark work interrupted by a process exit as retryable instead of leaving it stuck."""
    now = datetime.now(timezone.utc).isoformat()
    detail = "上次初分程序中斷；可重新執行初分"
    conn = _connect()
    try:
        with conn:
            rows = conn.execute(
                """select doc_id from agent_access_authorizations
                   where classification_status = 'processing'"""
            ).fetchall()
            if rows:
                conn.execute(
                    """update agent_access_authorizations
                       set classification_status = 'error', classification_detail = ?, updated_at = ?
                       where classification_status = 'processing'""",
                    (detail, now),
                )
                conn.execute(
                    """update ingested_documents
                       set classification_status = 'error', classification_detail = ?
                       where classification_status = 'processing'""",
                    (detail,),
                )
                conn.executemany(
                    "insert into audit_events (doc_id, event_type, actor, details, created_at) values (?, ?, ?, ?, ?)",
                    [(row["doc_id"], "classification_interrupted", "system", detail, now) for row in rows],
                )
    finally:
        conn.close()


def record_review(doc_id: str, *, decision: str, recipient: str | None, actor: str, reason: str):
    decisions = {"confirm", "reject", "reassign"}
    if decision not in decisions:
        raise ValueError(f"Unknown review decision: {decision}")
    reason = reason.strip()
    if not reason and decision != "reject":
        raise ValueError("review reason is required")
    if decision == "reject" and recipient is not None:
        raise ValueError("reject decision cannot include a recipient")
    if decision in {"confirm", "reassign"} and recipient not in UNITS:
        raise ValueError("recipient must be a configured unit")

    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with conn:
            document = conn.execute(
                "select classification_status from ingested_documents where doc_id = ?",
                (doc_id,),
            ).fetchone()
            if document and document["classification_status"] != "classified":
                raise ValueError("only successfully classified documents can be reviewed")
            result = conn.execute(
                "select recipient, sent_to from results where doc_id = ?", (doc_id,)
            ).fetchone()
            if not result or not result["recipient"]:
                raise ValueError("document has no initial assignment suggestion")
            if not reason:
                previous_review = conn.execute(
                    "select 1 from review_events where doc_id = ? limit 1", (doc_id,)
                ).fetchone()
                if (
                    decision != "reject"
                    or previous_review
                    or result["sent_to"] is not None
                ):
                    raise ValueError(
                        "review reason is required except when rejecting the initial suggestion"
                    )
            original_suggestion = result["recipient"]
            if decision == "confirm" and recipient != original_suggestion:
                raise ValueError("confirm must accept the original suggestion; use reassign to change it")

            review_status = {
                "confirm": "confirmed",
                "reject": "rejected",
                "reassign": "reassigned",
            }[decision]
            sent_to = None if decision == "reject" else recipient
            conn.execute(
                "update results set sent_to = ? where doc_id = ?", (sent_to, doc_id)
            )
            if document:
                conn.execute(
                    "update ingested_documents set review_status = ? where doc_id = ?",
                    (review_status, doc_id),
                )
            conn.execute(
                """insert into review_events (
                    doc_id, decision, original_suggestion, selected_recipient, actor, reason, created_at
                ) values (?, ?, ?, ?, ?, ?, ?)""",
                (doc_id, decision, original_suggestion, sent_to, actor, reason, now),
            )
            conn.execute(
                """insert into audit_events (doc_id, event_type, actor, details, created_at)
                   values (?, ?, ?, ?, ?)""",
                (doc_id, f"review_{decision}", actor,
                 json.dumps({"from": original_suggestion, "to": sent_to, "reason": reason},
                            ensure_ascii=False), now),
            )
    finally:
        conn.close()


def record_integrity_review(doc_id: str, *, decision: str, actor: str, reason: str):
    decisions = {"reviewed", "resubmission_requested"}
    if decision not in decisions:
        raise ValueError(f"Unknown integrity review decision: {decision}")
    if not reason.strip():
        raise ValueError("integrity review reason is required")

    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with conn:
            document = conn.execute(
                "select ingestion_status from ingested_documents where doc_id = ?",
                (doc_id,),
            ).fetchone()
            if not document:
                raise ValueError("收文不存在")
            if document["ingestion_status"] == "ready":
                raise ValueError("完整性檢查已通過，不需要此人工處理")
            conn.execute(
                "update ingested_documents set integrity_review_status = ? where doc_id = ?",
                (decision, doc_id),
            )
            conn.execute(
                """insert into integrity_review_events (doc_id, decision, actor, reason, created_at)
                   values (?, ?, ?, ?, ?)""",
                (doc_id, decision, actor, reason.strip(), now),
            )
            conn.execute(
                """insert into audit_events (doc_id, event_type, actor, details, created_at)
                   values (?, ?, ?, ?, ?)""",
                (doc_id, f"integrity_{decision}", actor, reason.strip(), now),
            )
    finally:
        conn.close()


def get_ingested_document(doc_id: str) -> dict | None:
    conn = _connect()
    try:
        row = conn.execute("select * from ingested_documents where doc_id = ?", (doc_id,)).fetchone()
        if not row:
            return None
        document = dict(row)
        document["page_texts"] = json.loads(document["page_texts"])
        return document
    finally:
        conn.close()


def original_path(doc_id: str) -> Path | None:
    document = get_ingested_document(doc_id)
    if not document:
        return None
    root = UPLOAD_DIR.resolve()
    path = (UPLOAD_DIR / document["stored_path"]).resolve()
    if path.parent != root or not path.is_file():
        return None
    if hashlib.sha256(path.read_bytes()).hexdigest() != document["sha256"]:
        return None
    return path


def _decode_co_units(value: str | None) -> list[str]:
    decoded = json.loads(value or "[]")
    if not isinstance(decoded, list) or any(not isinstance(unit, str) for unit in decoded):
        raise ValueError("stored co_units must be a JSON string array")
    return decoded


def _decode_result_row(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["co_units"] = _decode_co_units(result.get("co_units"))
    review_required = result.get("review_required")
    if review_required not in (0, 1):
        raise ValueError("stored review_required must be 0 or 1")
    result["review_required"] = bool(review_required)
    return result


def _decode_legacy_snapshot(value: str) -> dict:
    snapshot = json.loads(value)
    result = snapshot.get("results")
    if result and "co_units" in result:
        result["co_units"] = _decode_co_units(result["co_units"])
    ingested = snapshot.get("ingested")
    if ingested and "ai_processing_allowed" in ingested:
        ingested["ai_processing_allowed"] = bool(ingested["ai_processing_allowed"])
    return snapshot


def all_docs() -> list[dict]:
    conn = _connect()
    try:
        results = {
            row["doc_id"]: _decode_result_row(row)
            for row in conn.execute("select * from results")
        }
        ingested = [dict(r) for r in conn.execute("select * from ingested_documents order by created_at, doc_id")]
        authorizations = {
            row["doc_id"]: dict(row)
            for row in conn.execute("select * from agent_access_authorizations")
        }
        legacy = {
            row["doc_id"]: _decode_legacy_snapshot(row["payload"])
            for row in conn.execute(
                """select snapshot.doc_id, snapshot.payload
                   from legacy_classification_snapshots snapshot
                   where snapshot.snapshot_id = (
                       select max(previous.snapshot_id)
                       from legacy_classification_snapshots previous
                       where previous.doc_id = snapshot.doc_id
                   )"""
            )
        }
    finally:
        conn.close()
    empty = {
        "recipient": None,
        "department": None,
        "division": None,
        "co_units": [],
        "confidence": None,
        "review_required": True,
        "topic": None,
        "action": None,
        "reason": None,
        "steps": [],
        "sent_to": None,
    }
    docs = []
    for row in read_csv(HERE / "docs.csv"):
        doc_id = row["編號"]
        text_file = HERE / "texts" / f"{doc_id}.txt"
        doc = {
            "id": doc_id, "subject": row["主旨"], "issuer": row["發文機關"], "doc_no": row["發文字號"],
            "date": row["發文日期"], "url": row["網址"],
            "text": text_file.read_text(encoding="utf-8") if text_file.exists() else None,
            **empty, **results.get(doc_id, {}),
        }
        doc["legacy_classification"] = legacy.get(doc_id)
        doc["steps"] = json.loads(doc["steps"]) if doc["steps"] else []
        authorization = authorizations.get(doc_id)
        doc["agent_access_decision"] = authorization["decision"] if authorization else "pending"
        doc["classification_status"] = (
            authorization["classification_status"] if authorization
            else "classified" if doc.get("recipient") or doc.get("sent_to")
            else "pending"
        )
        doc["classification_detail"] = authorization["classification_detail"] if authorization else ""
        docs.append(doc)
    for row in ingested:
        row["page_texts"] = json.loads(row["page_texts"])
        row.update({
            "id": row["doc_id"],
            "url": f"/api/ingested/{row['doc_id']}/original",
            "steps": [],
            "recipient": None,
            "topic": None,
            "action": None,
            "reason": None,
            "evidence": None,
            "responsibility_basis": None,
            "uncertainty": None,
            "sent_to": None,
            **results.get(row["doc_id"], {}),
        })
        row["legacy_classification"] = legacy.get(row["doc_id"])
        row["steps"] = json.loads(row["steps"]) if row["steps"] else []
        authorization = authorizations.get(row["doc_id"])
        row["agent_access_decision"] = authorization["decision"] if authorization else "pending"
        if authorization:
            row["classification_status"] = authorization["classification_status"]
            row["classification_detail"] = authorization["classification_detail"]
        docs.append(row)
    return docs


def get_doc(doc_id: str) -> dict | None:
    return next((d for d in all_docs() if d["id"] == doc_id), None)
