"""Safely archive and reset current classification state in an explicit SQLite DB."""

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import uuid

import data


RESULT_FIELDS = (
    "recipient", "department", "division", "co_units", "confidence",
    "review_required", "topic", "action", "reason", "steps", "sent_to",
    "evidence", "responsibility_basis", "uncertainty",
)
RESULT_RESET_VALUES = {
    "recipient": None,
    "department": None,
    "division": None,
    "co_units": "[]",
    "confidence": None,
    "review_required": 1,
    "topic": None,
    "action": None,
    "reason": None,
    "steps": None,
    "sent_to": None,
    "evidence": None,
    "responsibility_basis": None,
    "uncertainty": None,
}


@dataclass(frozen=True)
class ResetSummary:
    database: Path
    backup: Path
    documents_reset: int
    snapshots_added: int
    authorizations_created: int
    authorizations_reset: int


def resolve_database(value: str | Path) -> Path:
    path = Path(value).expanduser()
    if path.is_symlink():
        raise ValueError("資料庫路徑不可是 symlink，請傳入實際資料庫檔案路徑。")
    try:
        path = path.resolve(strict=True)
    except FileNotFoundError as error:
        raise ValueError(f"資料庫不存在：{path}") from error
    if not path.is_file():
        raise ValueError(f"資料庫不是一般檔案：{path}")
    return path


def _connect(path: Path, mode: str = "rw") -> sqlite3.Connection:
    conn = sqlite3.connect(path.as_uri() + f"?mode={mode}", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def inspect_database(path: Path) -> dict:
    conn = _connect(path, "ro")
    try:
        integrity = conn.execute("pragma integrity_check").fetchone()[0]
        if integrity != "ok":
            raise ValueError(f"資料庫完整性檢查失敗：{integrity}")
        tables = {
            row["name"]
            for row in conn.execute(
                "select name from sqlite_master where type = 'table'"
            )
        }
        if not {"results", "ingested_documents"} & tables:
            raise ValueError("檔案不是可辨識的公文資料庫（缺少 results／ingested_documents）。")
        counts = {}
        for table in ("results", "ingested_documents", "agent_access_authorizations"):
            counts[table] = (
                conn.execute(f"select count(*) from {table}").fetchone()[0]
                if table in tables else 0
            )
        return {"tables": tables, "counts": counts}
    except sqlite3.DatabaseError as error:
        raise ValueError(f"無法讀取 SQLite 公文資料庫：{error}") from error
    finally:
        conn.close()


def proposed_backup_path(database: Path) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    suffix = database.suffix or ".sqlite3"
    return database.with_name(
        f"{database.stem}.before-classification-reset-{timestamp}-{uuid.uuid4().hex[:8]}{suffix}"
    )


def create_backup(database: Path, backup: Path) -> None:
    if backup.resolve(strict=False) == database:
        raise ValueError("備份路徑不可與資料庫路徑相同。")
    backup.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(
            backup,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
            0o600,
        )
        os.close(descriptor)
    except FileExistsError as error:
        raise ValueError(f"備份檔已存在，拒絕覆寫：{backup}") from error

    source = destination = None
    try:
        source = _connect(database, "ro")
        destination = sqlite3.connect(backup, timeout=30)
        source.backup(destination)
        integrity = destination.execute("pragma integrity_check").fetchone()[0]
        if integrity != "ok":
            raise sqlite3.DatabaseError(f"備份完整性檢查失敗：{integrity}")
    except Exception:
        if destination:
            destination.close()
            destination = None
        backup.unlink(missing_ok=True)
        raise
    finally:
        if source:
            source.close()
        if destination:
            destination.close()


def _has_values(values: dict, *, ignored: set[str] | None = None) -> bool:
    ignored = ignored or set()
    for key, value in values.items():
        if key in ignored:
            continue
        if value is not None and value != "" and value != "[]":
            return True
    return False


def _snapshot_payload(result, ingested, authorization) -> dict | None:
    result_values = (
        {field: result[field] for field in RESULT_FIELDS}
        if result is not None else None
    )
    if result_values and not (
        _has_values(result_values, ignored={"review_required"})
        or result_values["review_required"] != 1
    ):
        result_values = None

    ingested_values = None
    if ingested is not None:
        ingested_values = {
            "classification_status": ingested["classification_status"],
            "classification_detail": ingested["classification_detail"],
            "ai_processing_allowed": ingested["ai_processing_allowed"],
            "review_status": ingested["review_status"],
        }
        if (
            ingested_values["classification_status"] == "pending"
            and not ingested_values["classification_detail"]
            and ingested_values["ai_processing_allowed"] == 0
            and ingested_values["review_status"] == "pending"
        ):
            ingested_values = None

    authorization_values = None
    if authorization is not None:
        authorization_values = {
            "decision": authorization["decision"],
            "actor": authorization["actor"],
            "reason": authorization["reason"],
            "decided_at": authorization["decided_at"],
            "classification_status": authorization["classification_status"],
            "classification_detail": authorization["classification_detail"],
        }
        if (
            authorization_values["decision"] == "pending"
            and not authorization_values["actor"]
            and not authorization_values["reason"]
            and authorization_values["decided_at"] is None
            and authorization_values["classification_status"] == "pending"
            and not authorization_values["classification_detail"]
        ):
            authorization_values = None

    if not any((result_values, ingested_values, authorization_values)):
        return None
    return {
        "results": result_values,
        "ingested": ingested_values,
        "agent_access": authorization_values,
    }


def _ensure_target_schema(database: Path) -> None:
    configured_database = data.DB
    ready_before = set(data._SCHEMA_READY)
    target_key = str(database.resolve())
    try:
        data.DB = database
        data._SCHEMA_READY.discard(target_key)
        data.ensure_schema()
    finally:
        data.DB = configured_database
        data._SCHEMA_READY.clear()
        data._SCHEMA_READY.update(ready_before)


def reset_database(database: str | Path, *, backup_path: str | Path | None = None) -> ResetSummary:
    database = resolve_database(database)
    inspect_database(database)
    backup = Path(backup_path).expanduser().resolve(strict=False) if backup_path else proposed_backup_path(database)
    create_backup(database, backup)

    # This applies additive schema changes only; the verified pre-change backup is already complete.
    _ensure_target_schema(database)
    now = datetime.now(timezone.utc).isoformat()
    reset_id = uuid.uuid4().hex
    snapshots_added = documents_reset = authorizations_created = authorizations_reset = 0
    conn = _connect(database)
    try:
        conn.execute("begin immediate")
        results = {
            row["doc_id"]: row for row in conn.execute("select * from results")
        }
        ingested = {
            row["doc_id"]: row for row in conn.execute("select * from ingested_documents")
        }
        authorizations = {
            row["doc_id"]: row
            for row in conn.execute("select * from agent_access_authorizations")
        }
        document_ids = {
            row["編號"] for row in data.read_csv(data.HERE / "docs.csv")
        } | set(results) | set(ingested) | set(authorizations)

        for doc_id in sorted(document_ids):
            result = results.get(doc_id)
            ingested_doc = ingested.get(doc_id)
            authorization = authorizations.get(doc_id)
            payload = _snapshot_payload(result, ingested_doc, authorization)
            payload_hash = None
            if payload is not None:
                encoded = json.dumps(
                    payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
                payload_hash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                cursor = conn.execute(
                    """insert or ignore into legacy_classification_snapshots (
                           doc_id, snapshot_sha256, payload, captured_at
                       ) values (?, ?, ?, ?)""",
                    (doc_id, payload_hash, encoded, now),
                )
                snapshots_added += cursor.rowcount
                documents_reset += 1

            if result is not None:
                conn.execute(
                    """update results set
                           recipient = null, department = null, division = null,
                           co_units = '[]', confidence = null, review_required = 1,
                           topic = null, action = null, reason = null, steps = null,
                           sent_to = null, evidence = null, responsibility_basis = null,
                           uncertainty = null
                       where doc_id = ?""",
                    (doc_id,),
                )

            if ingested_doc is not None:
                conn.execute(
                    """update ingested_documents set
                           classification_status = 'pending', classification_detail = '',
                           ai_processing_allowed = 0, review_status = 'pending'
                       where doc_id = ?""",
                    (doc_id,),
                )

            current_authorization = conn.execute(
                "select * from agent_access_authorizations where doc_id = ?",
                (doc_id,),
            ).fetchone()
            if current_authorization is None:
                created_at = ingested_doc["created_at"] if ingested_doc else now
                conn.execute(
                    """insert into agent_access_authorizations (
                           doc_id, decision, actor, reason, decided_at,
                           classification_status, classification_detail,
                           created_at, updated_at
                       ) values (?, 'pending', '', '', null, 'pending', '', ?, ?)""",
                    (doc_id, created_at, now),
                )
                authorizations_created += 1
            elif (
                current_authorization["decision"] != "pending"
                or current_authorization["actor"]
                or current_authorization["reason"]
                or current_authorization["decided_at"] is not None
                or current_authorization["classification_status"] != "pending"
                or current_authorization["classification_detail"]
            ):
                conn.execute(
                    """update agent_access_authorizations set
                           decision = 'pending', actor = '', reason = '', decided_at = null,
                           classification_status = 'pending', classification_detail = '',
                           updated_at = ?
                       where doc_id = ?""",
                    (now, doc_id),
                )
                authorizations_reset += 1

            if payload is not None:
                conn.execute(
                    """insert into audit_events (
                           doc_id, event_type, actor, details, created_at
                       ) values (?, 'classification_reset', 'reset_classifications.py', ?, ?)""",
                    (
                        doc_id,
                        json.dumps(
                            {
                                "reset_id": reset_id,
                                "snapshot_sha256": payload_hash,
                                "message": "Archived old classification and reset current state to pending authorization.",
                            },
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return ResetSummary(
        database=database,
        backup=backup,
        documents_reset=documents_reset,
        snapshots_added=snapshots_added,
        authorizations_created=authorizations_created,
        authorizations_reset=authorizations_reset,
    )


def confirmation_phrase(database: Path) -> str:
    return f"RESET CLASSIFICATIONS {database}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="備份、封存舊分類並重設指定 SQLite 公文資料庫；不會呼叫模型。"
    )
    parser.add_argument("--database", required=True, help="要處理的既有 SQLite 資料庫完整路徑")
    args = parser.parse_args(argv)
    try:
        database = resolve_database(args.database)
        preview = inspect_database(database)
        backup = proposed_backup_path(database)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"拒絕執行：{error}")
        return 2

    print(f"資料庫：{database}")
    print(f"預計備份：{backup}")
    print(f"目前 results 筆數：{preview['counts']['results']}")
    print(f"目前已匯入公文筆數：{preview['counts']['ingested_documents']}")
    print(f"目前授權記錄筆數：{preview['counts']['agent_access_authorizations']}")
    print("請先停止 app.py／Uvicorn 與背景分類工作。來源公文、uploads/OCR、帳號及稽核/歷史表不會刪除；本工具不會送文件給模型。")
    phrase = confirmation_phrase(database)
    print(f"確認後請完整輸入：{phrase}")
    try:
        confirmed = input("> ")
    except EOFError:
        print("已取消；資料庫未變更。")
        return 1
    if confirmed != phrase:
        print("確認文字不符，已取消；資料庫未變更。")
        return 1

    try:
        summary = reset_database(database, backup_path=backup)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"重設失敗：{error}")
        print(f"若已建立備份，請保留：{backup}")
        return 2
    print(f"完成。備份：{summary.backup}")
    print(
        f"歸檔並重設 {summary.documents_reset} 份有舊分類/授權狀態的公文；"
        f"新增 {summary.snapshots_added} 筆歷史快照，"
        f"建立 {summary.authorizations_created} 筆授權，"
        f"重設 {summary.authorizations_reset} 筆既有授權。"
    )
    print("所有公文目前均待逐筆 Agent 授權；未排程或呼叫任何模型。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
