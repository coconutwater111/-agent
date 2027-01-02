import io
import hashlib
import json
import sqlite3
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import agent
import app
import auth
import data
import ingestion
import manage_accounts
import unit_directory


SAMPLE_TEXT = (
    "本校應依課業輔導規定安排課程與教師，並於期限前完成相關名冊及經費資料報送。"
    "請各承辦單位確認作業時程、檢核文件內容並通知相關人員配合辦理。"
)


def make_pdf(page_texts):
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: f"<< /Type /Pages /Kids [{' '.join(f'{3 + index * 2} 0 R' for index in range(len(page_texts)))}] /Count {len(page_texts)} >>".encode(),
    }
    font_id = 3 + len(page_texts) * 2
    for index, text in enumerate(page_texts):
        page_id = 3 + index * 2
        content_id = page_id + 1
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>"
        ).encode()
        escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode("latin-1")
        objects[content_id] = b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"
    objects[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number in range(1, font_id + 1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode() + objects[number] + b"\nendobj\n")
    xref_offset = len(pdf)
    pdf.extend(f"xref\n0 {font_id + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010} 00000 n \n".encode())
    pdf.extend(
        f"trailer\n<< /Size {font_id + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(pdf)


class _TestProvider:
    def __init__(self, value=None, error=None):
        self.value = value
        self.error = error

    def authenticate(self, request):
        if self.error:
            raise self.error
        return self.value


class IngestionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.previous_db = data.DB
        self.previous_upload_dir = data.UPLOAD_DIR
        self.previous_auth_provider = app.app.state.auth_provider
        app.app.state.auth_provider = None
        data.DB = root / "test.db"
        data.UPLOAD_DIR = root / "uploads"
        self.client = TestClient(app.app, base_url="https://testserver")

    def tearDown(self):
        self.client.close()
        app.app.state.auth_provider = self.previous_auth_provider
        data.DB = self.previous_db
        data.UPLOAD_DIR = self.previous_upload_dir
        self.temporary.cleanup()

    def authorize(self, *permissions, person=None, document_ids=frozenset({"*"})):
        principal = auth.Principal(
            subject="test-subject",
            roles=frozenset({"test"}),
            permissions=frozenset(permissions),
            person=person,
            document_ids=frozenset(document_ids),
        )
        app.app.state.auth_provider = _TestProvider(principal)
        return principal

    def create_account(self, username="admin", password="secure-test-passphrase", role="admin", person=None):
        return auth.create_account(
            username, password, role, person, created_by="test-setup"
        )

    def login_account(self, username="admin", password="secure-test-passphrase"):
        return self.client.post(
            "/api/auth/login",
            headers={"Origin": "https://testserver"},
            json={"username": username, "password": password},
        )

    def allow_in_database(self, doc_id):
        document = next(item for item in data.all_docs() if item["id"] == doc_id)
        data.ensure_agent_access_records([document])
        return data.decide_agent_access(
            [doc_id], decision="allow", actor="test-setup",
            reason="isolated test authorization",
        )

    def decide_access(self, doc_ids, decision="allow", reason="已確認非密件"):
        return self.client.post(
            "/api/agent-authorizations",
            json={"doc_ids": doc_ids, "decision": decision, "reason": reason},
        )

    def csrf_headers(self):
        return {"X-CSRF-Token": self.client.cookies.get(auth.CSRF_COOKIE_NAME, "")}

    def wait_for_classification(self, doc_id, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            document = data.get_ingested_document(doc_id)
            if document["classification_status"] in {"classified", "error", "blocked"}:
                return document
            time.sleep(0.01)
        self.fail(f"classification did not finish for {doc_id}")

    def test_page_revalidates_embedded_frontend_code(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("cache-control"), "no-cache, must-revalidate")

    def test_additive_migration_preserves_existing_suggestion(self):
        data.DB.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(data.DB)
        connection.execute("""create table results (
            doc_id text primary key, recipient text, topic text, action text,
            reason text, steps text, sent_to text)""")
        connection.execute(
            "insert into results values (?, ?, ?, ?, ?, ?, ?)",
            ("D007", "教學組長", "課程教學", "要辦理", "既有理由", "[]", None),
        )
        connection.execute("""create table ingested_documents (
            doc_id text primary key, sha256 text not null unique,
            original_filename text not null, stored_path text not null,
            file_type text not null, subject text not null, issuer text not null,
            doc_no text not null, date text not null, page_count integer not null,
            page_texts text not null, text text not null,
            ingestion_status text not null, status_detail text not null,
            classification_status text not null default 'pending',
            classification_detail text not null default '', created_at text not null
        )""")
        connection.execute(
            """insert into ingested_documents values (
                'INlegacy', 'legacy-hash', 'legacy.txt', 'legacy.txt', 'txt',
                '舊收文', '舊機關', '', '', 1, '["舊頁面"]', '舊內容',
                'ready', '', 'classified', '', '2025-01-01T00:00:00+00:00'
            )"""
        )
        connection.commit()
        connection.close()

        connection = data._connect()
        preserved = connection.execute(
            "select doc_id, recipient, reason from results where doc_id = 'D007'"
        ).fetchone()
        legacy_ingested = connection.execute(
            """select doc_id, text, source, ai_processing_allowed, review_status,
                      integrity_review_status
               from ingested_documents where doc_id = 'INlegacy'"""
        ).fetchone()
        result_columns = {row["name"] for row in connection.execute("pragma table_info(results)")}
        tables = {row["name"] for row in connection.execute(
            "select name from sqlite_master where type='table'"
        )}
        connection.close()

        self.assertEqual(tuple(preserved), ("D007", "教學組長", "既有理由"))
        self.assertEqual(
            tuple(legacy_ingested),
            ("INlegacy", "舊內容", "legacy-import", 0, "pending", "not_required"),
        )
        self.assertTrue({"evidence", "responsibility_basis", "uncertainty"} <= result_columns)
        self.assertTrue(
            {"ingested_documents", "audit_events", "integrity_review_events"} <= tables
        )

    def test_import_is_deduplicated_and_keeps_original_after_classification(self):
        self.authorize("documents:read_all", "documents:ingest", "documents:classify")
        assignments = []

        def fake_assign(doc_id):
            assignments.append(doc_id)
            return {
                "recipient": "教務處／教學發展中心",
                "topic": "課程教學",
                "action": "要辦理",
                "reason": "文件說明課業輔導作業。",
                "evidence": SAMPLE_TEXT[:20],
                "responsibility_basis": "課業輔導",
                "uncertainty": "建議仍需文書人員覆核。",
                "steps": [{"label": "讀公文", "detail": "完成", "ok": True}],
            }

        payload = SAMPLE_TEXT.encode("utf-8")
        with patch.object(agent, "assign", side_effect=fake_assign) as mocked:
            first = self.client.post(
                "/api/ingest", data={"allow_ai": "true"},
                files=[("files", ("通知.txt", payload, "text/plain"))]
            )
            duplicate = self.client.post(
                "/api/ingest", data={"allow_ai": "true"},
                files=[("files", ("副本.txt", payload, "text/plain"))]
            )
            imported = first.json()["documents"][0]
            self.assertEqual(imported["classification_status"], "blocked")
            mocked.assert_not_called()
            decision = self.decide_access([imported["id"]])
            self.assertEqual(decision.status_code, 200, decision.text)
            completed = self.wait_for_classification(imported["id"])
            repeated = self.client.post(f"/api/docs/{imported['id']}/assign", json={})

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(duplicate.status_code, 200, duplicate.text)
        self.assertEqual(repeated.status_code, 409)
        self.assertFalse(imported["duplicate"])
        self.assertEqual(completed["classification_status"], "classified")
        self.assertTrue(duplicate.json()["documents"][0]["duplicate"])
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(assignments, [imported["id"]])

        record = data.get_ingested_document(imported["id"])
        source = data.original_path(imported["id"])
        self.assertEqual(source.read_bytes(), payload)
        self.assertEqual(record["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(record["source"], "browser_upload")
        self.assertTrue(record["created_at"])
        self.assertEqual(len([d for d in data.all_docs() if d["id"] == imported["id"]]), 1)
        connection = data._connect()
        events = connection.execute(
            "select event_type from audit_events where doc_id = ?", (imported["id"],)
        ).fetchall()
        connection.close()
        self.assertEqual([row["event_type"] for row in events],
                         ["received", "classification_blocked",
                          "agent_access_allow", "classification_processing",
                          "classification_classified"])

    def test_batch_import_accepts_multiple_files_and_reports_unsupported_file(self):
        self.authorize("documents:read_all", "documents:ingest", "documents:classify")
        fake_result = {
            "recipient": "教務處／教學發展中心",
            "topic": "課程教學",
            "action": "要辦理",
            "reason": "文件說明課業輔導作業。",
            "evidence": SAMPLE_TEXT[:20],
            "responsibility_basis": "課業輔導",
            "uncertainty": "建議仍需覆核。",
            "steps": [],
        }
        with patch.object(agent, "assign", return_value=fake_result) as mocked:
            response = self.client.post(
                "/api/ingest",
                data={"allow_ai": "true"},
                files=[
                    ("files", ("one.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain")),
                    ("files", ("two.txt", (SAMPLE_TEXT + "補充事項。").encode("utf-8"), "text/plain")),
                    ("files", ("virus.exe", b"not executable", "application/octet-stream")),
                ],
            )
            ids = [row["id"] for row in response.json()["documents"] if row.get("id")]
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(all(not row.get("classification_status") == "processing"
                                for row in response.json()["documents"][:2]))
            decisions = [self.decide_access([doc_id]) for doc_id in ids]
            self.assertTrue(all(decision.status_code == 200 for decision in decisions),
                            [decision.text for decision in decisions])
            completed = [self.wait_for_classification(doc_id) for doc_id in ids]
        self.assertEqual(response.status_code, 200, response.text)
        outcomes = response.json()["documents"]
        self.assertEqual(len(outcomes), 3)
        self.assertTrue(all(outcome.get("id") for outcome in outcomes[:2]))
        self.assertIn("不支援", outcomes[2]["error"])
        self.assertEqual(len([d for d in response.json()["items"] if d.get("original_filename")]), 2)
        self.assertTrue(all(document["classification_status"] == "classified" for document in completed))
        self.assertEqual(mocked.call_count, 2)

    def test_unreadable_pdf_keeps_original_and_duplicate_is_reported_without_success(self):
        self.authorize("documents:read_all", "documents:ingest")
        payload = b"%PDF-1.4\nnot a valid PDF document"
        with patch.object(agent, "assign") as mocked:
            first = self.client.post(
                "/api/ingest",
                files=[("files", ("broken.pdf", payload, "application/pdf"))],
            )
            duplicate = self.client.post(
                "/api/ingest",
                files=[("files", ("broken-copy.pdf", payload, "application/pdf"))],
            )

        self.assertEqual(first.status_code, 200, first.text)
        outcome = first.json()["documents"][0]
        self.assertEqual(outcome["ingestion_status"], "incomplete")
        self.assertIn("讀取失敗", outcome["status_detail"])
        self.assertEqual(outcome["classification_status"], "blocked")
        self.assertTrue(duplicate.json()["documents"][0]["duplicate"])
        self.assertEqual(duplicate.json()["documents"][0]["id"], outcome["id"])
        record = data.get_ingested_document(outcome["id"])
        self.assertEqual(record["source"], "browser_upload")
        self.assertEqual(data.original_path(outcome["id"]).read_bytes(), payload)
        mocked.assert_not_called()

    def test_failed_classification_preserves_document_and_does_not_retry_duplicate(self):
        self.authorize("documents:read_all", "documents:ingest", "documents:classify")
        payload = SAMPLE_TEXT.encode("utf-8")
        with patch.object(agent, "assign", side_effect=agent.AgentError("model unavailable")) as mocked:
            first = self.client.post(
                "/api/ingest", data={"allow_ai": "true"},
                files=[("files", ("notice.txt", payload, "text/plain"))]
            )
            duplicate = self.client.post(
                "/api/ingest", data={"allow_ai": "true"},
                files=[("files", ("notice-copy.txt", payload, "text/plain"))]
            )
            imported_id = first.json()["documents"][0]["id"]
            decision = self.decide_access([imported_id])
            self.assertEqual(decision.status_code, 200, decision.text)
            completed = self.wait_for_classification(first.json()["documents"][0]["id"])
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(completed["classification_status"], "error")
        self.assertTrue(duplicate.json()["documents"][0]["duplicate"])
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(
            data.original_path(first.json()["documents"][0]["id"]).read_bytes(), payload
        )

    def test_authorized_retry_recovers_failed_classification_without_changing_original(self):
        self.authorize("documents:read_all", "documents:ingest", "documents:classify")
        payload = SAMPLE_TEXT.encode("utf-8")
        result = {
            "recipient": "教務處／教學發展中心",
            "topic": "課程教學",
            "action": "要辦理",
            "reason": "文件說明課業輔導作業。",
            "evidence": SAMPLE_TEXT[:20],
            "responsibility_basis": "課業輔導",
            "uncertainty": "建議仍需覆核。",
            "steps": [],
        }
        with patch.object(agent, "assign", side_effect=[
            agent.AgentError("temporary model failure"), result,
        ]) as mocked:
            imported = self.client.post(
                "/api/ingest",
                data={"allow_ai": "true"},
                files=[("files", ("retry.txt", payload, "text/plain"))],
            )
            doc_id = imported.json()["documents"][0]["id"]
            decision = self.decide_access([doc_id])
            self.assertEqual(decision.status_code, 200, decision.text)
            self.assertEqual(self.wait_for_classification(doc_id)["classification_status"], "error")
            retried = self.client.post(f"/api/docs/{doc_id}/assign", json={})
            completed = self.wait_for_classification(doc_id)

        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(completed["classification_status"], "classified")
        self.assertEqual(mocked.call_count, 2)
        self.assertEqual(data.original_path(doc_id).read_bytes(), payload)
        self.assertIsNone(data.get_doc(doc_id)["sent_to"])
        connection = data._connect()
        statuses = [
            row["event_type"] for row in connection.execute(
                """select event_type from audit_events where doc_id = ?
                   and event_type like 'classification_%' order by event_id""", (doc_id,)
            )
        ]
        connection.close()
        self.assertEqual(statuses, [
            "classification_blocked",
            "classification_processing", "classification_error",
            "classification_processing", "classification_classified",
        ])

    def test_agent_reassignment_is_single_document_authorized_and_preserves_reviewed_assignment(self):
        self.authorize(
            "documents:read_all", "documents:ingest", "documents:classify",
            "documents:review",
        )
        results = [
            {
                "recipient": "教務處／教學發展中心",
                "topic": "課程教學",
                "action": "要辦理",
                "reason": "依據原文初分。",
                "evidence": SAMPLE_TEXT[:20],
                "responsibility_basis": "課業輔導",
                "uncertainty": "建議人工覆核。",
                "steps": [],
            },
            {
                "recipient": "教務處／註冊組",
                "topic": "課程教學",
                "action": "轉請承辦",
                "reason": "重新分析後建議註冊組。",
                "evidence": SAMPLE_TEXT[10:30],
                "responsibility_basis": "註冊管理",
                "uncertainty": "建議人工覆核。",
                "steps": [],
            },
        ]
        calls = []
        rerun_started = threading.Event()
        release_rerun = threading.Event()

        def fake_assign(doc_id):
            calls.append(doc_id)
            if len(calls) == 2:
                rerun_started.set()
                release_rerun.wait(timeout=3)
            return results[len(calls) - 1]

        try:
            with patch.object(agent, "assign", side_effect=fake_assign) as mocked:
                imported = self.client.post(
                    "/api/ingest",
                    data={"allow_ai": "true"},
                    files=[
                        ("files", ("first.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain")),
                        ("files", ("second.txt", (SAMPLE_TEXT + "補充").encode("utf-8"), "text/plain")),
                    ],
                )
                first_id, second_id = [
                    row["id"] for row in imported.json()["documents"]
                ]
                self.assertEqual(self.decide_access([first_id]).status_code, 200)
                self.assertEqual(self.wait_for_classification(first_id)["classification_status"], "classified")
                self.assertEqual(
                    self.client.post(
                        f"/api/docs/{first_id}/review",
                        json={
                            "decision": "confirm",
                            "recipient": "教務處／教學發展中心",
                            "reason": "確認原建議",
                        },
                    ).status_code,
                    200,
                )

                unauthorized = self.client.post(
                    f"/api/docs/{second_id}/reassign", json={}
                )
                self.assertEqual(unauthorized.status_code, 409)
                self.assertEqual(mocked.call_count, 1)

                scheduled = self.client.post(
                    f"/api/docs/{first_id}/reassign", json={}
                )
                self.assertEqual(scheduled.status_code, 200, scheduled.text)
                self.assertTrue(rerun_started.wait(timeout=2))
                duplicate = self.client.post(
                    f"/api/docs/{first_id}/reassign", json={}
                )
                self.assertEqual(duplicate.status_code, 409)
                self.assertEqual(mocked.call_count, 2)
                release_rerun.set()
                completed = self.wait_for_classification(first_id)
        finally:
            release_rerun.set()

        self.assertEqual(calls, [first_id, first_id])
        self.assertEqual(completed["classification_status"], "classified")
        self.assertEqual(data.get_ingested_document(second_id)["classification_status"], "blocked")
        final = data.get_doc(first_id)
        self.assertEqual(final["recipient"], "教務處／註冊組")
        self.assertEqual(final["sent_to"], "教務處／教學發展中心")
        self.assertEqual(final["review_status"], "pending")
        connection = data._connect()
        review_count = connection.execute(
            "select count(*) from review_events where doc_id = ?", (first_id,)
        ).fetchone()[0]
        rerun_event = connection.execute(
            """select actor, details from audit_events
               where doc_id = ? and event_type = 'classification_reassignment_requested'""",
            (first_id,),
        ).fetchone()
        connection.close()
        self.assertEqual(review_count, 1)
        self.assertEqual(rerun_event["actor"], "test-subject")
        self.assertIn("sent_to_preserved", rerun_event["details"])

    def test_ai_processing_requires_explicit_human_clearance_and_permission(self):
        self.authorize("documents:read_all", "documents:ingest")
        payload = SAMPLE_TEXT.encode("utf-8")
        with patch.object(agent, "assign") as mocked:
            response = self.client.post(
                "/api/ingest",
                files=[("files", ("unreviewed.txt", payload, "text/plain"))],
            )
        self.assertEqual(response.status_code, 200, response.text)
        document = response.json()["documents"][0]
        self.assertEqual(document["classification_status"], "blocked")
        mocked.assert_not_called()

        with patch.object(agent, "assign") as mocked:
            unauthorized = self.client.post(
                f"/api/docs/{document['id']}/classify",
                json={"reason": "文件非密件，允許一般 Agent 處理"},
            )
        self.assertEqual(unauthorized.status_code, 403)
        mocked.assert_not_called()

        result = {
            "recipient": "教務處／教學發展中心",
            "topic": "課程教學",
            "action": "要辦理",
            "reason": "文件事項",
            "evidence": SAMPLE_TEXT[:20],
            "responsibility_basis": "課業輔導",
            "uncertainty": "需覆核",
            "steps": [],
        }
        self.authorize("documents:read_all", "documents:classify", "documents:ingest")
        with patch.object(agent, "assign", return_value=result) as mocked:
            classified = self.decide_access(
                [document["id"]], reason="已核實非密件，允許一般 Agent 處理",
            )
            completed = self.wait_for_classification(document["id"])
        self.assertEqual(classified.status_code, 200, classified.text)
        mocked.assert_called_once_with(document["id"])
        stored = data.get_ingested_document(document["id"])
        self.assertTrue(stored["ai_processing_allowed"])
        self.assertEqual(completed["classification_status"], "classified")
        connection = data._connect()
        clearance = connection.execute(
            """select actor, reason from agent_access_events where doc_id = ?
               and decision = 'allow'""", (document["id"],)
        ).fetchone()
        connection.close()
        self.assertEqual(clearance["actor"], "test-subject")
        self.assertEqual(clearance["reason"], "已核實非密件，允許一般 Agent 處理")

    def test_classification_claim_is_idempotent_and_interrupted_work_is_retryable(self):
        record, _ = ingestion.ingest("notice.txt", SAMPLE_TEXT.encode("utf-8"))
        self.allow_in_database(record["doc_id"])
        barrier = threading.Barrier(8)
        outcomes = []
        workers = [
            threading.Thread(target=lambda: (barrier.wait(), outcomes.append(
                data.claim_ingested_classification(record["doc_id"])
            )))
            for _ in range(8)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(3)
            self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes.count(True), 1)
        data.recover_abandoned_classifications()
        self.assertEqual(
            data.get_ingested_document(record["doc_id"])["classification_status"], "error"
        )
        self.assertTrue(data.claim_ingested_classification(record["doc_id"]))

    def test_startup_sweep_classifies_only_ready_cleared_pending_documents_once(self):
        cleared, _ = ingestion.ingest("cleared.txt", SAMPLE_TEXT.encode("utf-8"))
        self.allow_in_database(cleared["doc_id"])
        uncleared, _ = ingestion.ingest(
            "uncleared.txt", (SAMPLE_TEXT + "另一件公文").encode("utf-8")
        )
        incomplete, _ = ingestion.ingest("short.txt", "內容太短".encode("utf-8"))
        self.allow_in_database(incomplete["doc_id"])
        fake_result = {
            "recipient": "教務處／教學發展中心", "topic": "課程教學", "action": "要辦理",
            "reason": "依據原文", "evidence": SAMPLE_TEXT[:20],
            "responsibility_basis": "課業輔導", "uncertainty": "建議人工覆核",
            "steps": [],
        }
        with patch.object(agent, "assign", return_value=fake_result) as mocked:
            self.assertEqual(app.sweep_pending_classifications(), 1)
            completed = self.wait_for_classification(cleared["doc_id"])
            self.assertEqual(app.sweep_pending_classifications(), 0)

        self.assertEqual(completed["classification_status"], "classified")
        self.assertEqual(
            data.get_ingested_document(uncleared["doc_id"])["classification_status"],
            "blocked",
        )
        self.assertEqual(
            data.get_ingested_document(incomplete["doc_id"])["classification_status"],
            "blocked",
        )
        mocked.assert_called_once_with(cleared["doc_id"])
        connection = data._connect()
        blocked_events = connection.execute(
            """select doc_id, details from audit_events where event_type = 'classification_blocked'
               order by event_id"""
        ).fetchall()
        connection.close()
        self.assertEqual({row["doc_id"] for row in blocked_events},
                         {uncleared["doc_id"]})
        self.assertTrue(all(row["details"] for row in blocked_events))

    def test_classification_route_returns_while_model_worker_is_blocked(self):
        self.authorize("documents:read_all", "documents:classify")
        record, _ = ingestion.ingest(
            "background.txt", SAMPLE_TEXT.encode("utf-8")
        )
        self.allow_in_database(record["doc_id"])
        model_started = threading.Event()
        release_model = threading.Event()
        request_done = threading.Event()
        responses = []

        def blocked_assign(_doc_id):
            model_started.set()
            if not release_model.wait(5):
                raise RuntimeError("test model release timed out")
            return {"steps": []}

        def send_request():
            try:
                responses.append(self.client.post(f"/api/docs/{record['doc_id']}/assign", json={}))
            finally:
                request_done.set()

        with patch.object(agent, "assign", side_effect=blocked_assign):
            request_thread = threading.Thread(target=send_request)
            request_thread.start()
            try:
                self.assertTrue(model_started.wait(1))
                self.assertTrue(request_done.wait(1), "HTTP request waited for the model")
                self.assertEqual(responses[0].status_code, 200, responses[0].text)
                self.assertEqual(responses[0].json()["classification_status"], "processing")
            finally:
                release_model.set()
                request_thread.join(2)
            self.wait_for_classification(record["doc_id"])

    def test_assignment_groups_and_status_polling_are_scoped_and_compact(self):
        self.authorize("documents:read_all")
        data.save("D007", recipient="教務處／教學發展中心")
        data.save("D009", recipient="教務處／註冊組", sent_to="教務處／註冊組")
        listing = self.client.get("/api/data")
        self.assertEqual(listing.status_code, 200, listing.text)
        groups = {item["unit"]: item for item in listing.json()["groups"]}
        self.assertEqual(groups["教務處／教學發展中心"]["awaiting_count"], 1)
        self.assertEqual(groups["教務處／教學發展中心"]["confirmed_count"], 0)
        self.assertEqual(groups["教務處／註冊組"]["awaiting_count"], 0)
        self.assertEqual(groups["教務處／註冊組"]["confirmed_count"], 1)

        imported, _ = ingestion.ingest("private.txt", SAMPLE_TEXT.encode("utf-8"))
        status = self.client.get("/api/classification-status")
        self.assertEqual(status.status_code, 200, status.text)
        item = next(row for row in status.json()["docs"] if row["id"] == imported["doc_id"])
        self.assertEqual(item["classification_status"], "pending")
        self.assertNotIn("text", item)
        self.assertNotIn(SAMPLE_TEXT, status.text)

    def test_api_targets_only_directory_units_and_leaves_legacy_values_unmapped(self):
        self.authorize("documents:read_all")
        data.save("D007", recipient="教學組長", topic="課程教學", reason="舊版建議")

        listing = self.client.get("/api/data")
        payload = listing.json()
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(payload["units"], list(data.UNITS))
        self.assertIsInstance(payload["docs"], list)
        self.assertIsInstance(payload["groups"], list)
        self.assertNotIn("教學組長", payload["units"])
        self.assertEqual({group["unit"] for group in payload["groups"]}, set(data.UNITS))
        self.assertEqual(data.get_doc("D007")["recipient"], "教學組長")

        with self.assertRaisesRegex(ValueError, "recipient must be a configured unit"):
            data.record_review(
                "D007",
                decision="reassign",
                recipient="教學組長",
                actor="reviewer",
                reason="must use a current unit",
            )

    def test_legacy_teacher_scope_can_read_only_its_exactly_assigned_documents(self):
        data.save("D007", sent_to="教學組長")
        with patch.object(agent, "_run_tool_agent", return_value={
            "answer": "ok", "found": False, "sources": [], "steps": [],
        }) as run_agent:
            result = agent.ask("教學組長", "請問公文內容？", allowed_doc_ids={"D007"})

        self.assertFalse(result["found"])
        self.assertEqual(run_agent.call_args.args[1], "老師的問題：請問公文內容？")

    def test_legacy_document_without_ingestion_clearance_cannot_be_sent_to_model(self):
        self.authorize("documents:read_all", "documents:classify")
        with patch.object(agent, "assign") as mocked:
            response = self.client.post("/api/docs/D007/assign", json={})
        self.assertEqual(response.status_code, 409)
        self.assertIn("Agent 授權頁", response.json()["detail"])
        mocked.assert_not_called()

    def test_model_info_does_not_expose_url_credentials_or_query_tokens(self):
        self.authorize("documents:classify")
        configured_url = "https://user:secret@example.test/v1?token=private#fragment"
        with patch.object(agent, "MODEL_URL", configured_url):
            response = self.client.get("/api/model-info")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["model_url"], "https://example.test/v1")
        self.assertNotIn("secret", response.text)
        self.assertNotIn("private", response.text)

    def test_ingestion_requires_read_all_and_respects_document_scope_in_response(self):
        app.app.state.auth_provider = _TestProvider(auth.Principal(
            subject="ingest-only", permissions=frozenset({"documents:ingest"})
        ))
        denied = self.client.post(
            "/api/ingest",
            files=[("files", ("private.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain"))],
        )
        self.assertEqual(denied.status_code, 403)
        self.assertFalse(any(document.get("original_filename") for document in data.all_docs()))

        self.authorize(
            "documents:read_all", "documents:ingest",
            document_ids=frozenset({"D007"}),
        )
        response = self.client.post(
            "/api/ingest",
            files=[("files", ("scoped.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain"))],
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([document["id"] for document in response.json()["items"]], ["D007"])
        self.assertNotIn(SAMPLE_TEXT, response.text)

    def test_agent_authorization_queue_includes_existing_documents_and_requires_full_staff_access(self):
        self.authorize("documents:read_all", "documents:classify")
        data.save("D007", recipient="教務處／教學發展中心", topic="課程教學", reason="既有建議")
        response = self.client.get("/api/agent-authorizations")
        self.assertEqual(response.status_code, 200, response.text)
        items = response.json()["items"]
        self.assertTrue(any(item["id"] == "D007" for item in items))
        existing = next(item for item in items if item["id"] == "D007")
        self.assertIn("待確認讀取授權", existing["status"])

        self.authorize("documents:classify")
        denied = self.client.get("/api/agent-authorizations")
        self.assertEqual(denied.status_code, 403)

    def test_existing_suggestion_requires_authorization_but_is_not_reclassified(self):
        self.authorize("documents:read_all", "documents:classify")
        data.save("D007", recipient="教務處／教學發展中心", topic="課程教學", reason="既有建議")
        with patch.object(agent, "assign") as mocked:
            response = self.decide_access(["D007"])
        self.assertEqual(response.status_code, 200, response.text)
        decision = response.json()["decisions"][0]
        self.assertEqual(decision["decision"], "allowed")
        self.assertEqual(decision["classification_status"], "classified")
        self.assertFalse(any(item["id"] == "D007" for item in response.json()["items"]))
        mocked.assert_not_called()

    def test_scoped_user_cannot_read_or_decide_authorization_for_another_document(self):
        record, _ = ingestion.ingest(
            "restricted.txt", ("UNIQUE_RESTRICTED_MARKER " + SAMPLE_TEXT).encode("utf-8")
        )
        doc_id = record["doc_id"]
        data.ensure_agent_access_records([data.get_doc(doc_id)])
        app.app.state.auth_provider = _TestProvider(auth.Principal(
            subject="scoped-user",
            permissions=frozenset({"documents:read_assigned", "documents:classify"}),
            person="教務處／教學發展中心",
            document_ids=frozenset(),
        ))
        read = self.client.get(f"/api/docs/{doc_id}")
        queue = self.client.get("/api/agent-authorizations")
        decision = self.client.post(
            "/api/agent-authorizations",
            json={"doc_ids": [doc_id], "decision": "allow", "reason": "test"},
        )
        self.assertEqual(read.status_code, 404)
        self.assertEqual(queue.status_code, 403)
        self.assertEqual(decision.status_code, 403)
        self.assertNotIn("UNIQUE_RESTRICTED_MARKER", read.text + queue.text + decision.text)
        self.assertEqual(data.get_agent_access_records([doc_id])[doc_id]["decision"], "pending")

    def test_agent_access_decisions_are_single_document_and_denial_keeps_original_out_of_agent(self):
        self.authorize("documents:read_all", "documents:ingest", "documents:classify")
        first = self.client.post(
            "/api/ingest",
            files=[("files", ("first.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain"))],
        ).json()["documents"][0]
        second = self.client.post(
            "/api/ingest",
            files=[("files", ("second.txt", (SAMPLE_TEXT + "補充段落").encode(), "text/plain"))],
        ).json()["documents"][0]

        with patch.object(agent, "assign") as mocked:
            deny = self.decide_access([second["id"]], "deny", "機密，拒絕 Agent 讀取")
            self.assertEqual(deny.status_code, 200, deny.text)
            batch = self.decide_access([first["id"], second["id"]], "allow")
            self.assertEqual(batch.status_code, 400, batch.text)
            mocked.assert_not_called()

        records = data.get_agent_access_records([first["id"], second["id"]])
        self.assertEqual(records[first["id"]]["decision"], "pending")
        self.assertEqual(records[second["id"]]["decision"], "denied")
        self.assertEqual(records[second["id"]]["classification_status"], "blocked")
        self.assertTrue(data.original_path(second["id"]).is_file())
        self.assertEqual(
            self.client.post(f"/api/docs/{second['id']}/assign", json={}).status_code, 409,
        )
        connection = data._connect()
        event = connection.execute(
            """select actor, decision, reason, created_at from agent_access_events
               where doc_id = ? order by event_id""", (second["id"],)
        ).fetchone()
        connection.close()
        self.assertEqual(tuple(event)[:3], ("test-subject", "deny", "機密，拒絕 Agent 讀取"))
        self.assertTrue(event["created_at"])

    def test_repeated_allow_is_idempotent_and_does_not_schedule_a_second_agent_call(self):
        self.authorize("documents:read_all", "documents:ingest", "documents:classify")
        document = self.client.post(
            "/api/ingest",
            files=[("files", ("repeat.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain"))],
        ).json()["documents"][0]
        result = {
            "recipient": "教務處／教學發展中心", "topic": "課程教學", "action": "要辦理",
            "reason": "依據原文", "evidence": SAMPLE_TEXT[:20],
            "responsibility_basis": "課業輔導", "uncertainty": "建議人工覆核",
            "steps": [],
        }
        with patch.object(agent, "assign", return_value=result) as mocked:
            first = self.decide_access([document["id"]])
            self.assertEqual(first.status_code, 200, first.text)
            self.wait_for_classification(document["id"])
            repeated = self.decide_access([document["id"]])
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertFalse(repeated.json()["decisions"][0]["changed"])

        self.assertEqual(mocked.call_count, 1)
        connection = data._connect()
        count = connection.execute(
            """select count(*) from agent_access_events
               where doc_id = ? and decision = 'allow'""", (document["id"],)
        ).fetchone()[0]
        connection.close()
        self.assertEqual(count, 1)

    def test_scan_waits_for_ocr_and_is_not_classified(self):
        self.authorize("documents:read_all", "documents:ingest")
        from PIL import Image
        import io

        output = io.BytesIO()
        Image.new("RGB", (20, 20), "white").save(output, format="PNG")
        payload = output.getvalue()
        with patch.object(ingestion, "_ocr_available", return_value=False), \
                patch.object(agent, "assign") as mocked:
            response = self.client.post(
                "/api/ingest", files=[("files", ("scan.png", payload, "image/png"))]
            )
        self.assertEqual(response.status_code, 200, response.text)
        imported = response.json()["documents"][0]
        self.assertEqual(imported["ingestion_status"], "needs_ocr")
        self.assertEqual(imported["classification_status"], "blocked")
        self.assertEqual(mocked.call_count, 0)
        self.assertEqual(data.original_path(imported["id"]).read_bytes(), payload)

    def test_incomplete_documents_have_audited_human_review_without_becoming_ready(self):
        self.authorize("documents:read_all", "documents:ingest")
        payload = SAMPLE_TEXT[:10].encode("utf-8")
        imported = self.client.post(
            "/api/ingest",
            files=[("files", ("short.txt", payload, "text/plain"))],
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        doc_id = imported.json()["documents"][0]["id"]

        with patch.object(agent, "assign") as mocked:
            denied = self.client.post(
                f"/api/docs/{doc_id}/integrity-review",
                json={"decision": "reviewed", "reason": "檢視頁面"},
            )
        self.assertEqual(denied.status_code, 403)
        mocked.assert_not_called()

        self.authorize("documents:read_all", "documents:review")
        first = self.client.post(
            f"/api/docs/{doc_id}/integrity-review",
            json={"decision": "reviewed", "reason": "已檢視原檔，仍需補齊內容"},
        )
        second = self.client.post(
            f"/api/docs/{doc_id}/integrity-review",
            json={"decision": "resubmission_requested", "reason": "請補上缺漏頁面"},
        )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["ingestion_status"], "incomplete")
        self.assertEqual(second.json()["classification_status"], "blocked")
        self.assertEqual(second.json()["integrity_review_status"], "resubmission_requested")
        self.assertFalse(data.get_ingested_document(doc_id)["ai_processing_allowed"])
        self.assertEqual(data.original_path(doc_id).read_bytes(), payload)

        connection = data._connect()
        events = connection.execute(
            """select decision, actor, reason from integrity_review_events
               where doc_id = ? order by review_id""", (doc_id,)
        ).fetchall()
        connection.close()
        self.assertEqual(
            [tuple(row) for row in events],
            [
                ("reviewed", "test-subject", "已檢視原檔，仍需補齊內容"),
                ("resubmission_requested", "test-subject", "請補上缺漏頁面"),
            ],
        )

    def test_integrity_review_cannot_change_ready_document_or_accept_unknown_decisions(self):
        record, _ = ingestion.ingest("ready.txt", SAMPLE_TEXT.encode("utf-8"))
        self.authorize("documents:read_all", "documents:review")
        for decision in ("reviewed", "accepted", "resubmission_requested"):
            response = self.client.post(
                f"/api/docs/{record['doc_id']}/integrity-review",
                json={"decision": decision, "reason": "檢查狀態"},
            )
            self.assertEqual(response.status_code, 400)
        stored = data.get_ingested_document(record["doc_id"])
        self.assertEqual(stored["ingestion_status"], "ready")
        self.assertEqual(stored["integrity_review_status"], "not_required")
        connection = data._connect()
        count = connection.execute(
            "select count(*) from integrity_review_events where doc_id = ?",
            (record["doc_id"],),
        ).fetchone()[0]
        connection.close()
        self.assertEqual(count, 0)

    def test_multi_page_tiff_tracks_every_scan_page_without_ocr(self):
        from PIL import Image
        import io

        output = io.BytesIO()
        first = Image.new("RGB", (20, 20), "white")
        second = Image.new("RGB", (20, 20), "black")
        first.save(output, format="TIFF", save_all=True, append_images=[second])
        first.close()
        second.close()
        payload = output.getvalue()
        with patch.object(ingestion, "_ocr_available", return_value=False):
            record, created = ingestion.ingest("scans.tiff", payload)

        self.assertTrue(created)
        self.assertEqual(record["ingestion_status"], "needs_ocr")
        self.assertEqual(record["page_count"], 2)
        self.assertEqual(data.get_ingested_document(record["doc_id"])["page_texts"], ["", ""])
        self.assertEqual(data.original_path(record["doc_id"]).read_bytes(), payload)

    def test_multi_page_pdf_routes_ocr_text_to_the_matching_page(self):
        payload = make_pdf(["x", "y"])
        recognized = [
            "OCR text for the first page with enough content to pass integrity validation.",
            "OCR text for the second page with enough content to pass integrity validation.",
        ]
        with patch.object(ingestion, "_ocr_available", return_value=True), \
                patch.object(ingestion, "_ocr_image", side_effect=recognized) as ocr:
            record, created = ingestion.ingest("scanned.pdf", payload)

        self.assertTrue(created)
        self.assertEqual(record["ingestion_status"], "ready")
        pages = data.get_ingested_document(record["doc_id"])["page_texts"]
        self.assertEqual(pages, recognized)
        self.assertEqual(ocr.call_count, 2)

    def test_multi_page_tiff_routes_each_frame_through_ocr(self):
        from PIL import Image
        import io

        output = io.BytesIO()
        first = Image.new("RGB", (20, 20), "white")
        second = Image.new("RGB", (20, 20), "black")
        first.save(output, format="TIFF", save_all=True, append_images=[second])
        first.close()
        second.close()
        recognized = [
            "Recognized first scanned page with enough content for validation.",
            "Recognized second scanned page with enough content for validation.",
        ]
        with patch.object(ingestion, "_ocr_available", return_value=True), \
                patch.object(ingestion, "_ocr_image", side_effect=recognized) as ocr:
            record, created = ingestion.ingest("scans.tiff", output.getvalue())

        self.assertTrue(created)
        self.assertEqual(record["ingestion_status"], "ready")
        self.assertEqual(data.get_ingested_document(record["doc_id"])["page_texts"], recognized)
        self.assertEqual(ocr.call_count, 2)

    def test_docx_import_extracts_text_without_changing_original(self):
        from docx import Document
        import io

        source = io.BytesIO()
        document = Document()
        document.add_paragraph(SAMPLE_TEXT)
        document.save(source)
        payload = source.getvalue()
        record, created = ingestion.ingest("函文.docx", payload)

        self.assertTrue(created)
        self.assertEqual(record["ingestion_status"], "ready")
        self.assertIn(SAMPLE_TEXT, data.get_doc(record["doc_id"])["text"])
        self.assertEqual(data.original_path(record["doc_id"]).read_bytes(), payload)

    def test_multi_page_pdf_keeps_page_order_and_text(self):
        first = "First page contains a sufficiently long notice for extraction and integrity validation."
        second = "Second page contains follow-up information and must remain in its original page order."
        payload = make_pdf([first, second])
        record, created = ingestion.ingest("multi-page.pdf", payload)

        self.assertTrue(created)
        self.assertEqual(record["ingestion_status"], "ready")
        self.assertEqual(record["page_count"], 2)
        stored = data.get_ingested_document(record["doc_id"])
        self.assertIn("First page", stored["page_texts"][0])
        self.assertIn("Second page", stored["page_texts"][1])
        self.assertLess(stored["text"].index("First page"), stored["text"].index("Second page"))
        self.assertEqual(data.original_path(record["doc_id"]).read_bytes(), payload)

    def test_imported_document_cannot_be_formally_sent_without_authentication(self):
        record, _ = ingestion.ingest("notice.txt", SAMPLE_TEXT.encode("utf-8"))
        response = self.client.post(
            f"/api/docs/{record['doc_id']}/send", json={"to": "教務處／教學發展中心"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(data.get_doc(record["doc_id"])["sent_to"])

    def test_api_fails_closed_even_when_request_contains_a_person(self):
        response = self.client.get("/api/data")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("docs", response.json())
        answer = self.client.post(
            "/api/ask", json={"person": "教務處／教學發展中心", "question": "請列出公文內容"}
        )
        self.assertEqual(answer.status_code, 401)
        self.assertNotIn(SAMPLE_TEXT, answer.text)

    def test_auth_status_and_data_are_closed_until_account_login(self):
        record, _ = ingestion.ingest("private.txt", SAMPLE_TEXT.encode("utf-8"))
        status = self.client.get("/api/auth/status")
        self.assertEqual(status.json(), {"authenticated": False})
        self.assertEqual(self.client.post("/api/auth/guest").status_code, 404)
        cross_origin_login = self.client.post(
            "/api/auth/login",
            headers={"Origin": "https://evil.example"},
            json={"username": "admin", "password": "untrusted"},
        )
        self.assertEqual(cross_origin_login.status_code, 403)
        denied = self.client.get("/api/data")
        self.assertEqual(denied.status_code, 401)
        self.assertNotIn(SAMPLE_TEXT, denied.text)
        self.assertNotIn(record["doc_id"], denied.text)

    def test_bootstrap_cli_creates_only_first_full_permission_admin(self):
        with patch("builtins.input", return_value="First.Admin"), patch(
            "manage_accounts.getpass.getpass",
            side_effect=["test-bootstrap-secret-123", "test-bootstrap-secret-123"],
        ):
            account = manage_accounts.bootstrap_admin()
        self.assertEqual(account["username"], "first.admin")
        self.assertEqual(account["role"], "admin")
        self.assertNotIn("test-bootstrap-secret-123", account["password_hash"])
        self.assertTrue(auth.verify_password(account["password_hash"], "test-bootstrap-secret-123"))
        self.assertEqual(data.account_count("admin"), 1)
        with self.assertRaisesRegex(ValueError, "已存在管理員"):
            manage_accounts.bootstrap_admin()

    def test_password_reset_rotates_password_revokes_sessions_and_audits(self):
        old_password = "legacy-test-password-123"
        new_password = "rotated-test-password-456"
        account = self.create_account(
            username="reset-user", password=old_password
        )
        self.login_account("reset-user", old_password)
        other_client = TestClient(app.app, base_url="https://testserver")
        try:
            second_login = other_client.post(
                "/api/auth/login",
                headers={"Origin": "https://testserver"},
                json={"username": "reset-user", "password": old_password},
            )
            self.assertEqual(second_login.status_code, 200, second_login.text)
            session_tokens = [
                self.client.cookies.get(auth.SESSION_COOKIE_NAME),
                other_client.cookies.get(auth.SESSION_COOKIE_NAME),
            ]
            original_hash = data.get_account("reset-user")["password_hash"]

            with patch("builtins.input", return_value="reset-user"), patch(
                "manage_accounts.getpass.getpass",
                side_effect=[new_password, new_password],
            ):
                result = manage_accounts.reset_password_interactive()

            self.assertEqual(result["account_id"], account["account_id"])
            self.assertEqual(result["sessions_revoked"], 2)
            updated = data.get_account("reset-user")
            self.assertNotEqual(updated["password_hash"], original_hash)
            self.assertFalse(auth.verify_password(updated["password_hash"], old_password))
            self.assertTrue(auth.verify_password(updated["password_hash"], new_password))

            connection = data._connect()
            sessions = connection.execute(
                "select revoked_at from auth_sessions where account_id = ?",
                (account["account_id"],),
            ).fetchall()
            audit = connection.execute(
                """select account_id, username, event_type, actor, details, created_at
                   from auth_audit_events where audit_id = ?""",
                (result["audit_id"],),
            ).fetchone()
            connection.close()
            self.assertEqual(len(sessions), 2)
            self.assertTrue(all(row["revoked_at"] is not None for row in sessions))
            self.assertEqual(audit["account_id"], account["account_id"])
            self.assertEqual(audit["username"], "reset-user")
            self.assertEqual(audit["event_type"], "password_reset")
            self.assertEqual(audit["actor"], "local-cli")
            self.assertEqual(audit["details"], "sessions_revoked=2")
            self.assertTrue(audit["created_at"])
            self.assertNotIn(new_password, repr(dict(audit)))

            for client, token in zip((self.client, other_client), session_tokens):
                denied = client.get("/api/data")
                self.assertEqual(denied.status_code, 401)
                self.assertNotIn(token, denied.text)

            fresh_client = TestClient(app.app, base_url="https://testserver")
            try:
                old_login = fresh_client.post(
                    "/api/auth/login",
                    headers={"Origin": "https://testserver"},
                    json={"username": "reset-user", "password": old_password},
                )
                self.assertEqual(old_login.status_code, 401)
                new_login = fresh_client.post(
                    "/api/auth/login",
                    headers={"Origin": "https://testserver"},
                    json={"username": "reset-user", "password": new_password},
                )
                self.assertEqual(new_login.status_code, 200, new_login.text)
            finally:
                fresh_client.close()
        finally:
            other_client.close()

    def test_password_reset_rejects_unknown_account_before_password_prompt(self):
        with patch("builtins.input", return_value="not-created"), patch(
            "manage_accounts.getpass.getpass"
        ) as password_prompt:
            with self.assertRaisesRegex(ValueError, "bootstrap-admin"):
                manage_accounts.reset_password_interactive()
        password_prompt.assert_not_called()
        self.assertEqual(data.account_count(), 0)
        connection = data._connect()
        self.assertEqual(
            connection.execute("select count(*) from auth_audit_events").fetchone()[0],
            0,
        )
        connection.close()

    def test_password_reset_does_not_accept_credentials_as_arguments(self):
        with patch("sys.stderr", io.StringIO()), patch(
            "builtins.input"
        ) as account_prompt, patch("manage_accounts.getpass.getpass") as password_prompt:
            result = manage_accounts.main([
                "reset-password", "reset-user", "password-from-argv",
            ])
        self.assertEqual(result, 2)
        account_prompt.assert_not_called()
        password_prompt.assert_not_called()

    def test_account_login_uses_generic_errors_and_revocable_secure_session(self):
        record, _ = ingestion.ingest("private.txt", SAMPLE_TEXT.encode("utf-8"))
        self.create_account()
        unknown = self.login_account("not-a-user", "bad-password")
        wrong_password = self.login_account(password="wrong-password")
        self.assertEqual(unknown.status_code, 401)
        self.assertEqual(unknown.json(), wrong_password.json())
        self.assertNotIn(SAMPLE_TEXT, unknown.text + wrong_password.text)
        disabled = data.get_account("admin")
        connection = data._connect()
        connection.execute(
            "update auth_accounts set active = 0 where account_id = ?",
            (disabled["account_id"],),
        )
        connection.commit()
        connection.close()
        disabled_login = self.login_account()
        self.assertEqual(disabled_login.status_code, 401)
        self.assertEqual(disabled_login.json(), wrong_password.json())
        connection = data._connect()
        connection.execute(
            "update auth_accounts set active = 1 where account_id = ?",
            (disabled["account_id"],),
        )
        connection.commit()
        connection.close()

        login = self.login_account()
        self.assertEqual(login.status_code, 200, login.text)
        self.assertEqual(login.json()["role"], "admin")
        self.assertNotIn("password", login.json())
        cookies = login.headers.get_list("set-cookie")
        session_cookie = next(value.lower() for value in cookies if auth.SESSION_COOKIE_NAME in value)
        csrf_cookie = next(value.lower() for value in cookies if auth.CSRF_COOKIE_NAME in value)
        for attribute in ("secure", "httponly", "samesite=strict"):
            self.assertIn(attribute, session_cookie)
        self.assertIn("secure", csrf_cookie)
        self.assertIn("samesite=strict", csrf_cookie)
        self.assertNotIn("httponly", csrf_cookie)
        self.assertIn(f"max-age={auth.SESSION_TTL_SECONDS}", session_cookie)

        connection = data._connect()
        stored_session = connection.execute(
            "select session_hash, csrf_hash from auth_sessions"
        ).fetchone()
        connection.close()
        self.assertNotEqual(stored_session["session_hash"], self.client.cookies.get(auth.SESSION_COOKIE_NAME))
        self.assertNotEqual(stored_session["csrf_hash"], self.client.cookies.get(auth.CSRF_COOKIE_NAME))
        listing = self.client.get("/api/data")
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual(listing.headers["cache-control"], "no-store")
        self.assertIn(record["doc_id"], {item["id"] for item in listing.json()["docs"]})

        session_token = self.client.cookies.get(auth.SESSION_COOKIE_NAME)
        logout = self.client.post("/api/auth/logout", headers=self.csrf_headers())
        self.assertEqual(logout.status_code, 200)
        replay = TestClient(app.app, base_url="https://testserver")
        try:
            denied = replay.get(
                "/api/data",
                headers={"Cookie": f"{auth.SESSION_COOKIE_NAME}={session_token}"},
            )
            self.assertEqual(denied.status_code, 401)
            self.assertNotIn(SAMPLE_TEXT, denied.text)
            denied_write = replay.post(
                "/api/auth/accounts",
                headers={"Cookie": f"{auth.SESSION_COOKIE_NAME}={session_token}"},
                json={
                    "username": "should-not-exist",
                    "password": "test-should-not-exist",
                    "role": "clerk",
                },
            )
            self.assertEqual(denied_write.status_code, 401)
            self.assertIsNone(data.get_account("should-not-exist"))
        finally:
            replay.close()

    def test_account_session_expiry_and_write_csrf(self):
        self.create_account()
        self.login_account()
        csrf = self.client.cookies.get(auth.CSRF_COOKIE_NAME)
        create_body = {
            "username": "clerk-one",
            "password": "test-clerk-secret-123",
            "role": "clerk",
        }
        missing_csrf = self.client.post("/api/auth/accounts", json=create_body)
        self.assertEqual(missing_csrf.status_code, 403)
        created = self.client.post(
            "/api/auth/accounts", json=create_body,
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(created.status_code, 201, created.text)
        accounts = self.client.get("/api/auth/accounts")
        self.assertEqual(accounts.status_code, 200)
        self.assertEqual(accounts.json()["accounts"][1]["username"], "clerk-one")
        self.assertNotIn("password_hash", accounts.text)

        expires_at = int(time.time()) + auth.SESSION_TTL_SECONDS + 1
        with patch("auth.time.time", return_value=expires_at):
            expired = self.client.get("/api/data")
            expired_write = self.client.post(
                "/api/auth/accounts",
                headers={"X-CSRF-Token": csrf},
                json={
                    "username": "expired-write",
                    "password": "test-expired-write",
                    "role": "clerk",
                },
            )
        self.assertEqual(expired.status_code, 401)
        self.assertNotIn("docs", expired.json())
        self.assertEqual(expired_write.status_code, 401)
        self.assertIsNone(data.get_account("expired-write"))

    def test_admin_role_gate_teacher_scope_and_csrf_protected_question(self):
        data.save("D007", sent_to="教務處／教學發展中心")
        data.save("D009", sent_to="教務處／註冊組")
        self.create_account()
        self.login_account()
        with patch.object(agent, "ask", return_value={
            "answer": "ok", "found": False, "sources": [],
        }) as ask:
            admin_answer = self.client.post(
                "/api/ask",
                headers=self.csrf_headers(),
                json={"person": "教務處／教學發展中心", "question": "該單位收到哪些公文？"},
            )
        self.assertEqual(admin_answer.status_code, 200, admin_answer.text)
        ask.assert_called_once_with("教務處／教學發展中心", "該單位收到哪些公文？", allowed_doc_ids={"D007"})
        invalid_admin_target = self.client.post(
            "/api/ask",
            headers=self.csrf_headers(),
            json={"person": "不存在單位", "question": "任意查詢"},
        )
        self.assertEqual(invalid_admin_target.status_code, 403)
        self.client.post("/api/auth/logout", headers=self.csrf_headers())

        created = auth.create_account(
            "teacher-one", "test-teacher-secret-123", "teacher",
            "教務處／教學發展中心", created_by="admin",
        )
        self.assertEqual(created["person"], "教務處／教學發展中心")
        self.login_account("teacher-one", "test-teacher-secret-123")
        ids = {document["id"] for document in self.client.get("/api/data").json()["docs"]}
        self.assertIn("D007", ids)
        self.assertNotIn("D009", ids)
        self.assertEqual(self.client.get("/api/auth/accounts").status_code, 403)

        headers = self.csrf_headers()
        with patch.object(agent, "assign") as assign:
            denied_assignment = self.client.post(
                "/api/docs/D007/assign", headers=headers, json={}
            )
        self.assertEqual(denied_assignment.status_code, 403)
        self.assertNotIn(SAMPLE_TEXT, denied_assignment.text)
        assign.assert_not_called()
        denied_review = self.client.post(
            "/api/docs/D007/review",
            headers=headers,
            json={"decision": "confirm", "recipient": "教務處／教學發展中心", "reason": "test"},
        )
        self.assertEqual(denied_review.status_code, 403)
        self.assertNotIn(SAMPLE_TEXT, denied_review.text)
        spoof = self.client.post(
            "/api/ask",
            headers=headers,
            json={"person": "教務處／註冊組", "question": "讀其他人的公文"},
        )
        self.assertEqual(spoof.status_code, 403)
        with patch.object(agent, "ask", return_value={
            "answer": "ok", "found": False, "sources": [],
        }) as ask:
            own = self.client.post(
                "/api/ask",
                headers=headers,
                json={"person": "教務處／教學發展中心", "question": "我的公文呢？"},
            )
        self.assertEqual(own.status_code, 200, own.text)
        ask.assert_called_once_with("教務處／教學發展中心", "我的公文呢？", allowed_doc_ids=None)

    def test_login_rate_limit_applies_to_ip_and_account(self):
        self.create_account()
        for _ in range(auth.LOGIN_FAILURE_LIMIT):
            response = self.login_account(password="wrong-password")
            self.assertEqual(response.status_code, 401)
        limited = self.login_account()
        self.assertEqual(limited.status_code, 429)
        self.assertNotIn(SAMPLE_TEXT, limited.text)

    def test_invalid_or_failed_provider_never_returns_document_content(self):
        record, _ = ingestion.ingest("notice.txt", SAMPLE_TEXT.encode("utf-8"))
        app.app.state.auth_provider = _TestProvider(error=RuntimeError(SAMPLE_TEXT))
        response = self.client.get(f"/api/ingested/{record['doc_id']}/original")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(SAMPLE_TEXT, response.text)

        app.app.state.auth_provider = _TestProvider(value={"subject": "forged"})
        response = self.client.get("/api/data")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn(SAMPLE_TEXT, response.text)

    def test_teacher_reads_only_own_received_documents_and_cannot_spoof_person(self):
        data.save("D007", sent_to="教務處／教學發展中心")
        data.save("D009", sent_to="教務處／註冊組")
        principal = self.authorize(
            "documents:read_assigned",
            person="教務處／教學發展中心",
            document_ids=frozenset({"D007", "D009"}),
        )
        listing = self.client.get("/api/data")
        self.assertEqual(listing.status_code, 200, listing.text)
        ids = {document["id"] for document in listing.json()["docs"]}
        self.assertIn("D007", ids)
        self.assertNotIn("D009", ids)

        spoof = self.client.post(
            "/api/ask", json={"person": "教務處／註冊組", "question": "讀其他人的公文"}
        )
        self.assertEqual(spoof.status_code, 403)

        with patch.object(agent, "ask", return_value={"answer": "ok", "found": False, "sources": []}) as ask:
            own = self.client.post(
                "/api/ask", json={"person": "教務處／教學發展中心", "question": "我的公文呢？"}
            )
        self.assertEqual(own.status_code, 200, own.text)
        ask.assert_called_once_with("教務處／教學發展中心", "我的公文呢？", allowed_doc_ids={"D007", "D009"})
        self.assertEqual(principal.subject, "test-subject")

    def test_authenticated_but_unauthorized_cannot_list_or_assign(self):
        app.app.state.auth_provider = _TestProvider(auth.Principal(subject="reader-only"))
        listing = self.client.get("/api/data")
        self.assertEqual(listing.status_code, 403)
        classify = self.client.post("/api/docs/D007/assign", json={})
        self.assertEqual(classify.status_code, 403)
        self.assertNotIn(SAMPLE_TEXT, listing.text + classify.text)

    def test_document_id_scope_is_enforced_before_original_is_returned(self):
        record, _ = ingestion.ingest("notice.txt", SAMPLE_TEXT.encode("utf-8"))
        self.authorize("documents:read_all", document_ids=frozenset({"some-other-doc"}))
        response = self.client.get(f"/api/ingested/{record['doc_id']}/original")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(SAMPLE_TEXT, response.text)

    def test_page_preview_renders_original_pdf_with_authorization_and_page_bounds(self):
        payload = make_pdf([
            "First page contains enough text to pass the ingestion threshold and test page rendering.",
            "Second page contains different text and must remain a separate original page.",
        ])
        record, _ = ingestion.ingest("pages.pdf", payload)
        route = f"/api/ingested/{record['doc_id']}/pages"

        unauthorized = self.client.get(f"{route}/1/preview")
        self.assertEqual(unauthorized.status_code, 401)

        self.authorize("documents:read_all", document_ids=frozenset({"some-other-doc"}))
        out_of_scope = self.client.get(f"{route}/1/preview")
        self.assertEqual(out_of_scope.status_code, 404)

        self.authorize("documents:read_all")
        first = self.client.get(f"{route}/1/preview")
        second = self.client.get(f"{route}/2/preview")
        missing = self.client.get(f"{route}/3/preview")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.headers["content-type"], "image/jpeg")
        self.assertTrue(first.content.startswith(b"\xff\xd8\xff"))
        self.assertNotEqual(first.content, second.content)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(data.original_path(record["doc_id"]).read_bytes(), payload)

    def test_page_preview_supports_multipage_tiff_and_rejects_docx_rendering(self):
        from PIL import Image

        first = Image.new("RGB", (40, 30), "red")
        second = Image.new("RGB", (40, 30), "blue")
        output = io.BytesIO()
        first.save(output, format="TIFF", save_all=True, append_images=[second])
        first.close()
        second.close()
        tiff, _ = ingestion.ingest("pages.tiff", output.getvalue())
        self.authorize("documents:read_all")
        preview = self.client.get(f"/api/ingested/{tiff['doc_id']}/pages/2/preview")
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertTrue(preview.content.startswith(b"\xff\xd8\xff"))

        from docx import Document

        document = Document()
        document.add_paragraph(SAMPLE_TEXT)
        docx_content = io.BytesIO()
        document.save(docx_content)
        docx, _ = ingestion.ingest("notice.docx", docx_content.getvalue())
        unsupported = self.client.get(f"/api/ingested/{docx['doc_id']}/pages/1/preview")
        self.assertEqual(unsupported.status_code, 415)

    def test_ocr_text_is_displayable_alongside_its_unchanged_original_pdf_page(self):
        payload = make_pdf(["", ""])
        recognized = iter(["第一頁辨識文字 " * 8, "第二頁辨識文字 " * 8])
        with patch.object(ingestion, "_ocr_available", return_value=True), \
                patch.object(ingestion, "_ocr_image", side_effect=lambda image: next(recognized)):
            record, _ = ingestion.ingest("scanned-pages.pdf", payload)

        stored = data.get_ingested_document(record["doc_id"])
        self.assertEqual(stored["ingestion_status"], "ready")
        self.assertTrue(stored["page_texts"][0].startswith("第一頁"))
        self.assertTrue(stored["page_texts"][1].startswith("第二頁"))
        self.authorize("documents:read_all")
        first = self.client.get(f"/api/ingested/{record['doc_id']}/pages/1/preview")
        second = self.client.get(f"/api/ingested/{record['doc_id']}/pages/2/preview")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(data.original_path(record["doc_id"]).read_bytes(), payload)

    def test_review_actions_require_permission_reason_and_keep_original_suggestion(self):
        fake_result = {
            "recipient": "教務處／教學發展中心",
            "topic": "課程教學",
            "action": "要辦理",
            "reason": "初分理由",
            "evidence": SAMPLE_TEXT[:20],
            "responsibility_basis": "課業輔導",
            "uncertainty": "建議覆核",
            "steps": [],
        }
        self.authorize(
            "documents:read_all", "documents:ingest", "documents:classify",
            "documents:review",
        )
        with patch.object(agent, "assign", return_value=fake_result):
            ingested = self.client.post(
                "/api/ingest",
                data={"allow_ai": "true"},
                files=[("files", ("review.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain"))],
            )
            doc_id = ingested.json()["documents"][0]["id"]
            self.assertEqual(ingested.json()["documents"][0]["classification_status"], "blocked")
            self.assertEqual(self.decide_access([doc_id]).status_code, 200)
            self.wait_for_classification(doc_id)

        app.app.state.auth_provider = _TestProvider(auth.Principal(
            subject="no-review-permission",
            permissions=frozenset({"documents:read_all"}),
            document_ids=frozenset({"*"}),
        ))
        denied = self.client.post(
            f"/api/docs/{doc_id}/review",
            json={"decision": "confirm", "recipient": "教務處／教學發展中心", "reason": "確認"},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertIsNone(data.get_doc(doc_id)["sent_to"])

        reviewer = auth.Principal(
            subject="verified-test-reviewer",
            roles=frozenset({"clerk"}),
            permissions=frozenset({"documents:read_all", "documents:review"}),
            document_ids=frozenset({"*"}),
        )
        app.app.state.auth_provider = _TestProvider(reviewer)
        for decision, recipient, reason in [
            ("confirm", "教務處／教學發展中心", "確認 AI 建議"),
            ("reassign", "教務處／註冊組", "依權責改派"),
            ("reject", None, "拒絕不適用的建議"),
        ]:
            response = self.client.post(
                f"/api/docs/{doc_id}/review",
                json={"decision": decision, "recipient": recipient, "reason": reason},
            )
            self.assertEqual(response.status_code, 200, response.text)

        final = data.get_doc(doc_id)
        self.assertEqual(final["recipient"], "教務處／教學發展中心")
        self.assertIsNone(final["sent_to"])
        self.assertEqual(final["review_status"], "rejected")
        connection = data._connect()
        events = connection.execute(
            """select decision, original_suggestion, selected_recipient, actor, reason, created_at
               from review_events where doc_id = ? order by review_id""", (doc_id,)
        ).fetchall()
        connection.close()
        self.assertEqual([row["decision"] for row in events], ["confirm", "reassign", "reject"])
        self.assertTrue(all(row["original_suggestion"] == "教務處／教學發展中心" for row in events))
        self.assertEqual([row["selected_recipient"] for row in events],
                         ["教務處／教學發展中心", "教務處／註冊組", None])
        self.assertTrue(all(row["actor"] == "verified-test-reviewer" for row in events))
        self.assertEqual([row["reason"] for row in events],
                         ["確認 AI 建議", "依權責改派", "拒絕不適用的建議"])
        self.assertTrue(all(row["created_at"] for row in events))

    def test_initial_agent_suggestion_can_be_rejected_without_reason_but_later_rejection_cannot(self):
        self.authorize(
            "documents:read_all", "documents:ingest", "documents:classify",
            "documents:review",
        )
        fake_result = {
            "recipient": "教務處／教學發展中心",
            "topic": "課程教學",
            "action": "要辦理",
            "reason": "初分理由",
            "evidence": SAMPLE_TEXT[:20],
            "responsibility_basis": "課業輔導",
            "uncertainty": "建議覆核",
            "steps": [],
        }
        with patch.object(agent, "assign", return_value=fake_result):
            imported = self.client.post(
                "/api/ingest",
                data={"allow_ai": "true"},
                files=[("files", ("reject.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain"))],
            )
            doc_id = imported.json()["documents"][0]["id"]
            self.assertEqual(self.decide_access([doc_id]).status_code, 200)
            self.assertEqual(self.wait_for_classification(doc_id)["classification_status"], "classified")

        invalid_recipient = self.client.post(
            f"/api/docs/{doc_id}/review",
            json={"decision": "reject", "recipient": "教務處／註冊組"},
        )
        self.assertEqual(invalid_recipient.status_code, 400)
        data.save(doc_id, sent_to="教務處／教學發展中心")
        previous_assignment_rejection = self.client.post(
            f"/api/docs/{doc_id}/review", json={"decision": "reject"}
        )
        self.assertEqual(previous_assignment_rejection.status_code, 400)
        data.save(doc_id, sent_to=None)
        rejected = self.client.post(
            f"/api/docs/{doc_id}/review", json={"decision": "reject"}
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["review_status"], "rejected")

        repeated_empty_rejection = self.client.post(
            f"/api/docs/{doc_id}/review", json={"decision": "reject"}
        )
        confirm_without_reason = self.client.post(
            f"/api/docs/{doc_id}/review",
            json={"decision": "confirm", "recipient": "教務處／教學發展中心"},
        )
        self.assertEqual(repeated_empty_rejection.status_code, 400)
        self.assertEqual(confirm_without_reason.status_code, 400)
        connection = data._connect()
        events = connection.execute(
            "select decision, reason from review_events where doc_id = ?", (doc_id,)
        ).fetchall()
        connection.close()
        self.assertEqual([(row["decision"], row["reason"]) for row in events], [("reject", "")])

    def test_local_roles_gate_review_routes_and_keep_suggestions_unconfirmed(self):
        record, _ = ingestion.ingest("unassigned.txt", SAMPLE_TEXT.encode("utf-8"))
        doc_id = record["doc_id"]
        data.update_ingested_status(doc_id, classification_status="classified")
        data.save(
            doc_id,
            recipient="教務處／教學發展中心",
            topic="課程教學",
            action="要辦理",
            reason="依建議內容及職掌初分",
            evidence=SAMPLE_TEXT[:20],
            responsibility_basis="課業輔導",
            uncertainty="需人工覆核",
        )

        suggestion = data.get_doc(doc_id)
        self.assertEqual(suggestion["recipient"], "教務處／教學發展中心")
        self.assertIsNone(suggestion["sent_to"])
        self.assertEqual(suggestion["review_status"], "pending")

        unauthenticated_original = self.client.get(
            f"/api/ingested/{doc_id}/original"
        )
        unauthenticated_review = self.client.post(
            f"/api/docs/{doc_id}/review",
            json={"decision": "confirm", "recipient": "教務處／教學發展中心", "reason": "確認"},
        )
        self.assertEqual(unauthenticated_original.status_code, 401)
        self.assertEqual(unauthenticated_review.status_code, 401)
        self.assertNotIn(SAMPLE_TEXT, unauthenticated_original.text)
        self.assertNotIn(SAMPLE_TEXT, unauthenticated_review.text)

        auth.create_account(
            "teacher-reader", "test-teacher-reader-secret", "teacher",
            "教務處／註冊組", created_by="test-setup",
        )
        auth.create_account(
            "review-clerk", "test-review-clerk-secret", "clerk",
            created_by="test-setup",
        )
        self.login_account("teacher-reader", "test-teacher-reader-secret")
        out_of_scope_original = self.client.get(
            f"/api/ingested/{doc_id}/original"
        )
        forbidden_review = self.client.post(
            f"/api/docs/{doc_id}/review",
            headers=self.csrf_headers(),
            json={"decision": "confirm", "recipient": "教務處／教學發展中心", "reason": "確認"},
        )
        self.assertEqual(out_of_scope_original.status_code, 404)
        self.assertEqual(forbidden_review.status_code, 403)
        self.assertNotIn(SAMPLE_TEXT, out_of_scope_original.text)
        self.assertNotIn(SAMPLE_TEXT, forbidden_review.text)
        self.assertIsNone(data.get_doc(doc_id)["sent_to"])

        self.client.post("/api/auth/logout", headers=self.csrf_headers())
        self.login_account("review-clerk", "test-review-clerk-secret")
        csrf = self.csrf_headers()
        missing_csrf = self.client.post(
            f"/api/docs/{doc_id}/review",
            json={"decision": "confirm", "recipient": "教務處／教學發展中心", "reason": "確認"},
        )
        self.assertEqual(missing_csrf.status_code, 403)
        self.assertIsNone(data.get_doc(doc_id)["sent_to"])

        confirmed = self.client.post(
            f"/api/docs/{doc_id}/review",
            headers=csrf,
            json={"decision": "confirm", "recipient": "教務處／教學發展中心", "reason": "承辦權責確認"},
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        final = data.get_doc(doc_id)
        self.assertEqual(final["sent_to"], "教務處／教學發展中心")
        self.assertEqual(final["review_status"], "confirmed")
        self.assertEqual(data.original_path(doc_id).read_bytes(), SAMPLE_TEXT.encode("utf-8"))
        connection = data._connect()
        event = connection.execute(
            "select actor, decision from review_events where doc_id = ?", (doc_id,)
        ).fetchone()
        connection.close()
        self.assertEqual(event["actor"], "review-clerk")
        self.assertEqual(event["decision"], "confirm")

    def test_legacy_send_endpoint_cannot_bypass_review_audit(self):
        data.save("D007", recipient="教務處／教學發展中心", topic="課程教學", action="要辦理", reason="建議")
        self.authorize("documents:review", document_ids=frozenset({"D007"}))
        response = self.client.post("/api/docs/D007/send", json={"to": "教務處／註冊組"})
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(data.get_doc("D007")["sent_to"])

    def test_assignment_requires_exact_document_and_responsibility_evidence(self):
        record, _ = ingestion.ingest("notice.txt", SAMPLE_TEXT.encode("utf-8"))

        def call(name, arguments, call_id):
            return {"tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }]}

        replies = iter([
            call("finish_assignment", {
                "recipient": "教務處／課務組", "topic": "課程教學", "action": "要辦理",
                "reason": "reason", "evidence": SAMPLE_TEXT[:20],
                "responsibility_basis": "課程規劃", "uncertainty": "覆核",
                "co_units": [], "confidence": 0.6,
            }, "a1"),
            call("read_document", {"doc_id": record["doc_id"]}, "a2"),
            call("search_responsibilities", {"query": "課程規劃"}, "a3"),
            call("finish_assignment", {
                "recipient": "教務處／註冊組", "topic": "課程教學", "action": "要辦理",
                "reason": "reason", "evidence": "未出現在原文的引句",
                "responsibility_basis": "大學部招生試務", "uncertainty": "覆核",
                "co_units": [], "confidence": 0.6,
            }, "a4"),
            call("finish_assignment", {
                "recipient": "教務處／課務組", "topic": "課程教學", "action": "要辦理",
                "reason": "依據原文事項及職掌", "evidence": SAMPLE_TEXT[:20],
                "responsibility_basis": "課程規劃", "uncertainty": "仍需人工覆核",
                "co_units": [], "confidence": 0.8,
            }, "a5"),
        ])
        with patch.object(agent, "_prepare_slot_for_model_run"):
            with patch.object(agent, "call_model", side_effect=lambda *_: next(replies)):
                result = agent.assign(record["doc_id"])

        self.assertEqual(result["evidence"], SAMPLE_TEXT[:20])
        self.assertEqual(result["recipient"], "教務處／課務組")
        self.assertEqual(result["department"], "教務處")
        self.assertEqual(result["division"], "課務組")
        self.assertEqual(result["co_units"], [])
        self.assertEqual(result["review_required"], True)
        self.assertEqual(result["responsibility_basis"], "課程規劃")
        self.assertIn("來源名錄不是核定分文權責表", result["uncertainty"])
        self.assertEqual([step["ok"] for step in result["steps"]],
                         [False, True, True, False, True])

    def test_routing_directory_is_unique_and_retrieval_stays_with_exact_units(self):
        names = [unit.name for unit in unit_directory.UNIT_DIRECTORY]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(data.UNITS), set(unit_directory.UNIT_NAMES))
        matches = unit_directory.search_units("國科會研究計畫展延結案")
        self.assertIn("研究發展處／計畫業務服務中心", {unit.name for unit in matches})
        self.assertTrue(all(unit.name in unit_directory.UNIT_BY_NAME for unit in matches))
        self.assertFalse(any(not unit.routable for unit in matches))
        self.assertEqual(unit_directory.search_units("ZXQJKP839"), [])
        self.assertEqual(
            unit_directory.unit_hierarchy("教務處／課務組"),
            ("教務處", "課務組"),
        )
        self.assertEqual(unit_directory.unit_hierarchy("稽核室"), ("稽核室", None))
        self.assertEqual(
            unit_directory.unit_hierarchy("原住民族學生資源中心"),
            ("學生事務處", "原住民族學生資源中心"),
        )

    def test_source_uncertainty_is_preserved_in_runtime_assignment_result(self):
        record, _ = ingestion.ingest("notice.txt", SAMPLE_TEXT.encode("utf-8"))

        def call(name, arguments, call_id):
            return {"tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }]}

        replies = iter([
            call("read_document", {"doc_id": record["doc_id"]}, "a1"),
            call("search_responsibilities", {
                "query": "科技服務組 ISMS 授權軟體 電腦教室",
            }, "a2"),
            call("finish_assignment", {
                "recipient": "電子計算機中心／科技服務組",
                "topic": "資訊",
                "action": "要辦理",
                "reason": "涉及授權軟體管理。",
                "evidence": SAMPLE_TEXT[:20],
                "responsibility_basis": "授權軟體",
                "uncertainty": "職掌有重疊，需人工確認",
                "co_units": [],
                "confidence": 0.7,
            }, "a3"),
        ])
        with patch.object(agent, "_prepare_slot_for_model_run"):
            with patch.object(agent, "call_model", side_effect=lambda *_: next(replies)):
                result = agent.assign(record["doc_id"])

        self.assertIn("名錄待確認事項：", result["uncertainty"])
        self.assertIn("正式分文須確認", result["uncertainty"])

    def test_assignment_can_return_no_unit_when_directory_has_no_relevant_candidate(self):
        record, _ = ingestion.ingest("notice.txt", SAMPLE_TEXT.encode("utf-8"))

        def call(name, arguments, call_id):
            return {"tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }]}

        replies = iter([
            call("read_document", {"doc_id": record["doc_id"]}, "a1"),
            call("search_responsibilities", {"query": "青色蘋果基金"}, "a2"),
            call("finish_assignment", {
                "recipient": "",
                "topic": "其他",
                "action": "要辦理",
                "reason": "名錄中沒有足夠依據對應單位。",
                "evidence": SAMPLE_TEXT[:20],
                "responsibility_basis": "",
                "uncertainty": "名錄候選不足，需人工確認。",
                "co_units": [],
                "confidence": 0.4,
            }, "a3"),
        ])
        with patch.object(agent, "_prepare_slot_for_model_run"):
            with patch.object(agent, "call_model", side_effect=lambda *_: next(replies)):
                result = agent.assign(record["doc_id"])

        self.assertEqual(result["recipient"], "")
        self.assertEqual(result["responsibility_basis"], "")
        self.assertIn("人工覆核", result["uncertainty"])


if __name__ == "__main__":
    unittest.main()
