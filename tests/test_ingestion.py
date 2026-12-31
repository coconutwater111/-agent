import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import agent
import app
import auth
import data
import ingestion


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
        data.DB = root / "test.db"
        data.UPLOAD_DIR = root / "uploads"
        self.client = TestClient(app.app)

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
                "recipient": "教學組長",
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

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(duplicate.status_code, 200, duplicate.text)
        imported = first.json()["documents"][0]
        self.assertFalse(imported["duplicate"])
        self.assertEqual(imported["classification_status"], "classified")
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
                         ["received", "ai_processing_cleared",
                          "classification_processing", "classification_classified"])

    def test_batch_import_accepts_multiple_files_and_reports_unsupported_file(self):
        self.authorize("documents:read_all", "documents:ingest", "documents:classify")
        fake_result = {
            "recipient": "教學組長",
            "topic": "課程教學",
            "action": "要辦理",
            "reason": "文件說明課業輔導作業。",
            "evidence": SAMPLE_TEXT[:20],
            "responsibility_basis": "課業輔導",
            "uncertainty": "建議仍需覆核。",
            "steps": [],
        }
        with patch.object(agent, "assign", return_value=fake_result):
            response = self.client.post(
                "/api/ingest",
                data={"allow_ai": "true"},
                files=[
                    ("files", ("one.txt", SAMPLE_TEXT.encode("utf-8"), "text/plain")),
                    ("files", ("two.txt", (SAMPLE_TEXT + "補充事項。").encode("utf-8"), "text/plain")),
                    ("files", ("virus.exe", b"not executable", "application/octet-stream")),
                ],
            )
        self.assertEqual(response.status_code, 200, response.text)
        outcomes = response.json()["documents"]
        self.assertEqual(len(outcomes), 3)
        self.assertTrue(all(outcome.get("id") for outcome in outcomes[:2]))
        self.assertIn("不支援", outcomes[2]["error"])
        self.assertEqual(len([d for d in response.json()["items"] if d.get("original_filename")]), 2)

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
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["documents"][0]["classification_status"], "error")
        self.assertTrue(duplicate.json()["documents"][0]["duplicate"])
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(
            data.original_path(first.json()["documents"][0]["id"]).read_bytes(), payload
        )

    def test_authorized_retry_recovers_failed_classification_without_changing_original(self):
        self.authorize("documents:read_all", "documents:ingest", "documents:classify")
        payload = SAMPLE_TEXT.encode("utf-8")
        result = {
            "recipient": "教學組長",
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
            self.assertEqual(
                imported.json()["documents"][0]["classification_status"], "error"
            )
            retried = self.client.post(f"/api/docs/{doc_id}/assign", json={})

        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["classification_status"], "classified")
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
            "classification_processing", "classification_error",
            "classification_processing", "classification_classified",
        ])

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
            "recipient": "教學組長",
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
            classified = self.client.post(
                f"/api/docs/{document['id']}/classify",
                json={"reason": "已核實非密件，允許一般 Agent 處理"},
            )
        self.assertEqual(classified.status_code, 200, classified.text)
        mocked.assert_called_once_with(document["id"])
        stored = data.get_ingested_document(document["id"])
        self.assertTrue(stored["ai_processing_allowed"])
        self.assertEqual(stored["classification_status"], "classified")
        connection = data._connect()
        clearance = connection.execute(
            """select actor, details from audit_events where doc_id = ?
               and event_type = 'ai_processing_cleared'""", (document["id"],)
        ).fetchone()
        connection.close()
        self.assertEqual(clearance["actor"], "test-subject")
        self.assertEqual(clearance["details"], "已核實非密件，允許一般 Agent 處理")

    def test_classification_claim_is_idempotent_and_interrupted_work_is_retryable(self):
        record, _ = ingestion.ingest(
            "notice.txt", SAMPLE_TEXT.encode("utf-8"), ai_processing_allowed=True
        )
        self.assertTrue(data.claim_ingested_classification(record["doc_id"]))
        self.assertFalse(data.claim_ingested_classification(record["doc_id"]))
        data.recover_abandoned_classifications()
        self.assertEqual(
            data.get_ingested_document(record["doc_id"])["classification_status"], "error"
        )
        self.assertTrue(data.claim_ingested_classification(record["doc_id"]))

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
            f"/api/docs/{record['doc_id']}/send", json={"to": "教學組長"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(data.get_doc(record["doc_id"])["sent_to"])

    def test_api_fails_closed_even_when_request_contains_a_person(self):
        response = self.client.get("/api/data")
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("docs", response.json())
        answer = self.client.post(
            "/api/ask", json={"person": "教學組長", "question": "請列出公文內容"}
        )
        self.assertEqual(answer.status_code, 401)
        self.assertNotIn(SAMPLE_TEXT, answer.text)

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
        data.save("D007", sent_to="教學組長")
        data.save("D009", sent_to="註冊組長")
        principal = self.authorize(
            "documents:read_assigned",
            person="教學組長",
            document_ids=frozenset({"D007", "D009"}),
        )
        listing = self.client.get("/api/data")
        self.assertEqual(listing.status_code, 200, listing.text)
        ids = {document["id"] for document in listing.json()["docs"]}
        self.assertIn("D007", ids)
        self.assertNotIn("D009", ids)

        spoof = self.client.post(
            "/api/ask", json={"person": "註冊組長", "question": "讀其他人的公文"}
        )
        self.assertEqual(spoof.status_code, 403)

        with patch.object(agent, "ask", return_value={"answer": "ok", "found": False, "sources": []}) as ask:
            own = self.client.post(
                "/api/ask", json={"person": "教學組長", "question": "我的公文呢？"}
            )
        self.assertEqual(own.status_code, 200, own.text)
        ask.assert_called_once_with("教學組長", "我的公文呢？", allowed_doc_ids={"D007", "D009"})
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

    def test_review_actions_require_permission_reason_and_keep_original_suggestion(self):
        fake_result = {
            "recipient": "教學組長",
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

        app.app.state.auth_provider = _TestProvider(auth.Principal(
            subject="no-review-permission",
            permissions=frozenset({"documents:read_all"}),
            document_ids=frozenset({"*"}),
        ))
        denied = self.client.post(
            f"/api/docs/{doc_id}/review",
            json={"decision": "confirm", "recipient": "教學組長", "reason": "確認"},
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
            ("confirm", "教學組長", "確認 AI 建議"),
            ("reassign", "註冊組長", "依權責改派"),
            ("reject", None, "拒絕不適用的建議"),
        ]:
            response = self.client.post(
                f"/api/docs/{doc_id}/review",
                json={"decision": decision, "recipient": recipient, "reason": reason},
            )
            self.assertEqual(response.status_code, 200, response.text)

        final = data.get_doc(doc_id)
        self.assertEqual(final["recipient"], "教學組長")
        self.assertIsNone(final["sent_to"])
        self.assertEqual(final["review_status"], "rejected")
        connection = data._connect()
        events = connection.execute(
            """select decision, original_suggestion, selected_recipient, actor, reason, created_at
               from review_events where doc_id = ? order by review_id""", (doc_id,)
        ).fetchall()
        connection.close()
        self.assertEqual([row["decision"] for row in events], ["confirm", "reassign", "reject"])
        self.assertTrue(all(row["original_suggestion"] == "教學組長" for row in events))
        self.assertEqual([row["selected_recipient"] for row in events],
                         ["教學組長", "註冊組長", None])
        self.assertTrue(all(row["actor"] == "verified-test-reviewer" for row in events))
        self.assertEqual([row["reason"] for row in events],
                         ["確認 AI 建議", "依權責改派", "拒絕不適用的建議"])
        self.assertTrue(all(row["created_at"] for row in events))

    def test_legacy_send_endpoint_cannot_bypass_review_audit(self):
        data.save("D007", recipient="教學組長", topic="課程教學", action="要辦理", reason="建議")
        self.authorize("documents:review", document_ids=frozenset({"D007"}))
        response = self.client.post("/api/docs/D007/send", json={"to": "註冊組長"})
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
                "recipient": "教學組長", "topic": "課程教學", "action": "要辦理",
                "reason": "reason", "evidence": SAMPLE_TEXT[:20],
                "responsibility_basis": "課業輔導", "uncertainty": "覆核",
            }, "a1"),
            call("read_document", {"doc_id": record["doc_id"]}, "a2"),
            call("finish_assignment", {
                "recipient": "教學組長", "topic": "課程教學", "action": "要辦理",
                "reason": "reason", "evidence": "未出現在原文的引句",
                "responsibility_basis": "課業輔導", "uncertainty": "覆核",
            }, "a3"),
            call("list_responsibilities", {}, "a4"),
            call("finish_assignment", {
                "recipient": "教學組長", "topic": "課程教學", "action": "要辦理",
                "reason": "依據原文事項及職掌", "evidence": SAMPLE_TEXT[:20],
                "responsibility_basis": "課業輔導", "uncertainty": "仍需人工覆核",
            }, "a5"),
        ])
        with patch.object(agent, "call_model", side_effect=lambda *_: next(replies)):
            result = agent.assign(record["doc_id"])

        self.assertEqual(result["evidence"], SAMPLE_TEXT[:20])
        self.assertEqual(result["responsibility_basis"], "課業輔導")
        self.assertEqual([step["ok"] for step in result["steps"]],
                         [False, True, False, True, True])


if __name__ == "__main__":
    unittest.main()
