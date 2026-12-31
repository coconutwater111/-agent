"""公文、人員與資料庫。app.py、agent.py、run_golden.py 共用。"""
import csv
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
DB = HERE / "demo.db"
UPLOAD_DIR = HERE / "uploads"
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY: set[str] = set()

# 收件人與負責的事。要換人、加人，改這裡就好
PEOPLE = {
    "教學組長": "課程、課業輔導、教師研習、學科與語文競賽、科學展覽",
    "註冊組長": "學籍、成績、獎助學金、學雜費減免、升學",
    "訓育組長": "學生活動、藝文活動、社團、校外教學",
    "生輔組長": "學生安全、交通安全、防詐騙、性別平等、獎懲",
    "人事人員": "教職員差勤、出國、福利、訓練、公務員法規",
    "資訊人員": "資通安全、網路與設備",
}
TOPICS = ["課程教學", "研習會議", "競賽徵稿", "藝文活動", "獎助學金", "校園安全", "性別平等", "人事", "資訊", "其他"]
ACTIONS = ["要辦理", "要轉知", "僅知悉"]


def read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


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
                steps text, sent_to text)""")
            result_columns = {row["name"] for row in conn.execute("pragma table_info(results)")}
            for column in ("evidence", "responsibility_basis", "uncertainty"):
                if column not in result_columns:
                    conn.execute(f"alter table results add column {column} text")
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
                page_count integer not null,
                page_texts text not null,
                text text not null,
                ingestion_status text not null,
                status_detail text not null,
                classification_status text not null default 'pending',
                classification_detail text not null default '',
                created_at text not null
            )""")
            conn.execute("""create table if not exists audit_events (
                event_id integer primary key,
                doc_id text not null,
                event_type text not null,
                actor text not null,
                details text not null,
                created_at text not null
            )""")
            conn.execute("create index if not exists audit_events_doc_id on audit_events(doc_id, event_id)")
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


def save(doc_id: str, **values):
    """存 agent 的建議，或存已經傳給誰。"""
    conn = _connect()
    try:
        with conn:  # 離開時自動 commit
            conn.execute("insert or ignore into results (doc_id) values (?)", (doc_id,))
            columns = ", ".join(f"{name} = ?" for name in values)  # 欄位名稱只來自程式，不是使用者輸入
            if columns:
                conn.execute(f"update results set {columns} where doc_id = ?", (*values.values(), doc_id))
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
                    doc_no, date, page_count, page_texts, text, ingestion_status,
                    status_detail, classification_status, classification_detail, created_at
                ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?)""",
                (
                    document["doc_id"], document["sha256"], document["original_filename"],
                    document["stored_path"], document["file_type"], document["subject"],
                    document["issuer"], document["doc_no"], document["date"],
                    document["page_count"], json.dumps(document["page_texts"], ensure_ascii=False),
                    document["text"], document["ingestion_status"], document["status_detail"], now,
                ),
            )
            conn.execute(
                "insert into audit_events (doc_id, event_type, actor, details, created_at) values (?, ?, ?, ?, ?)",
                (document["doc_id"], "received", "system", document["ingestion_status"], now),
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
            if cursor.rowcount:
                conn.execute(
                    "insert into audit_events (doc_id, event_type, actor, details, created_at) values (?, ?, ?, ?, ?)",
                    (doc_id, f"classification_{classification_status}", "system", detail, now),
                )
    finally:
        conn.close()


def claim_ingested_classification(doc_id: str) -> bool:
    """Atomically claim an eligible document so duplicate requests cannot classify it twice."""
    now = datetime.now(timezone.utc).isoformat()
    conn = _connect()
    try:
        with conn:
            cursor = conn.execute(
                """update ingested_documents
                   set classification_status = 'processing', classification_detail = ''
                   where doc_id = ? and ingestion_status = 'ready'
                   and classification_status in ('pending', 'error', 'classified')""",
                (doc_id,),
            )
            if cursor.rowcount:
                conn.execute(
                    "insert into audit_events (doc_id, event_type, actor, details, created_at) values (?, ?, ?, ?, ?)",
                    (doc_id, "classification_processing", "system", "", now),
                )
                return True
            return False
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
                "select doc_id from ingested_documents where classification_status = 'processing'"
            ).fetchall()
            if rows:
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


def all_docs() -> list[dict]:
    conn = _connect()
    try:
        results = {r["doc_id"]: dict(r) for r in conn.execute("select * from results")}
        ingested = [dict(r) for r in conn.execute("select * from ingested_documents order by created_at, doc_id")]
    finally:
        conn.close()
    empty = dict.fromkeys(["recipient", "topic", "action", "reason", "steps", "sent_to"])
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
        doc["steps"] = json.loads(doc["steps"]) if doc["steps"] else []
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
        row["steps"] = json.loads(row["steps"]) if row["steps"] else []
        docs.append(row)
    return docs


def get_doc(doc_id: str) -> dict | None:
    return next((d for d in all_docs() if d["id"] == doc_id), None)
