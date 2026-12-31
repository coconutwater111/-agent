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


class IngestionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.previous_db = data.DB
        self.previous_upload_dir = data.UPLOAD_DIR
        data.DB = root / "test.db"
        data.UPLOAD_DIR = root / "uploads"
        self.client = TestClient(app.app)

    def tearDown(self):
        self.client.close()
        data.DB = self.previous_db
        data.UPLOAD_DIR = self.previous_upload_dir
        self.temporary.cleanup()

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
        connection.commit()
        connection.close()

        connection = data._connect()
        preserved = connection.execute(
            "select doc_id, recipient, reason from results where doc_id = 'D007'"
        ).fetchone()
        result_columns = {row["name"] for row in connection.execute("pragma table_info(results)")}
        tables = {row["name"] for row in connection.execute(
            "select name from sqlite_master where type='table'"
        )}
        connection.close()

        self.assertEqual(tuple(preserved), ("D007", "教學組長", "既有理由"))
        self.assertTrue({"evidence", "responsibility_basis", "uncertainty"} <= result_columns)
        self.assertTrue({"ingested_documents", "audit_events"} <= tables)

    def test_import_is_deduplicated_and_keeps_original_after_classification(self):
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
                "/api/ingest", files=[("files", ("通知.txt", payload, "text/plain"))]
            )
            duplicate = self.client.post(
                "/api/ingest", files=[("files", ("副本.txt", payload, "text/plain"))]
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
        self.assertEqual(len([d for d in data.all_docs() if d["id"] == imported["id"]]), 1)
        connection = data._connect()
        events = connection.execute(
            "select event_type from audit_events where doc_id = ?", (imported["id"],)
        ).fetchall()
        connection.close()
        self.assertEqual([row["event_type"] for row in events],
                         ["received", "classification_processing", "classification_classified"])

    def test_batch_import_accepts_multiple_files_and_reports_unsupported_file(self):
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

    def test_failed_classification_preserves_document_and_does_not_retry_duplicate(self):
        payload = SAMPLE_TEXT.encode("utf-8")
        with patch.object(agent, "assign", side_effect=agent.AgentError("model unavailable")) as mocked:
            first = self.client.post(
                "/api/ingest", files=[("files", ("notice.txt", payload, "text/plain"))]
            )
            duplicate = self.client.post(
                "/api/ingest", files=[("files", ("notice-copy.txt", payload, "text/plain"))]
            )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["documents"][0]["classification_status"], "error")
        self.assertTrue(duplicate.json()["documents"][0]["duplicate"])
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(
            data.original_path(first.json()["documents"][0]["id"]).read_bytes(), payload
        )

    def test_classification_claim_is_idempotent_and_interrupted_work_is_retryable(self):
        record, _ = ingestion.ingest("notice.txt", SAMPLE_TEXT.encode("utf-8"))
        self.assertTrue(data.claim_ingested_classification(record["doc_id"]))
        self.assertFalse(data.claim_ingested_classification(record["doc_id"]))
        data.recover_abandoned_classifications()
        self.assertEqual(
            data.get_ingested_document(record["doc_id"])["classification_status"], "error"
        )
        self.assertTrue(data.claim_ingested_classification(record["doc_id"]))

    def test_scan_waits_for_ocr_and_is_not_classified(self):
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
