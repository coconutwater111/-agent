import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import agent
import data
import reset_classifications


class ClassificationResetTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = self.root / "legacy.db"
        self.previous_database = data.DB
        data.DB = self.database
        data._SCHEMA_READY.discard(str(self.database.resolve()))
        self.original = self.root / "original.txt"
        self.original.write_text("原始公文與 OCR 內容", encoding="utf-8")
        self.sha256 = hashlib.sha256(self.original.read_bytes()).hexdigest()
        self._create_legacy_database()

    def tearDown(self):
        data.DB = self.previous_database
        self.temporary.cleanup()

    def _create_legacy_database(self):
        connection = sqlite3.connect(self.database)
        connection.executescript("""
            create table results (
                doc_id text primary key, recipient text, topic text, action text,
                reason text, steps text, sent_to text, evidence text,
                responsibility_basis text, uncertainty text
            );
            create table ingested_documents (
                doc_id text primary key, sha256 text not null unique,
                original_filename text not null, stored_path text not null,
                file_type text not null, subject text not null, issuer text not null,
                doc_no text not null, date text not null, page_count integer not null,
                page_texts text not null, text text not null, ingestion_status text not null,
                status_detail text not null, classification_status text not null,
                classification_detail text not null, created_at text not null
            );
            create table classification_runs (
                run_id integer primary key, doc_id text not null, recipient text not null,
                topic text not null, action text not null, reason text not null,
                evidence text not null, responsibility_basis text not null,
                uncertainty text not null, steps text not null, created_at text not null
            );
            create table review_events (
                review_id integer primary key, doc_id text not null, decision text not null,
                original_suggestion text not null, selected_recipient text, actor text not null,
                reason text not null, created_at text not null
            );
            create table audit_events (
                event_id integer primary key, doc_id text not null, event_type text not null,
                actor text not null, details text not null, created_at text not null
            );
            create table auth_accounts (
                account_id text primary key, username text not null collate nocase unique,
                password_hash text not null, role text not null, person text,
                active integer not null default 1, created_at text not null,
                created_by text not null, last_login_at text
            );
            create table auth_sessions (
                session_hash text primary key, account_id text not null, csrf_hash text not null,
                created_at integer not null, expires_at integer not null, revoked_at integer,
                foreign key (account_id) references auth_accounts(account_id)
            );
            insert into results values (
                'D007', '歷史處室／舊組', '課程教學', '要辦理', '舊分類理由',
                '[]', '舊收件人', '舊證據', '舊職掌依據', '待確認的舊權責'
            );
            insert into ingested_documents values (
                'INlegacy', '""" + self.sha256 + """', 'original.txt', '""" + str(self.original) + """',
                'txt', '舊公文主旨', '舊機關', '文號', '2025-01-01', 1,
                '["原始公文與 OCR 內容"]', '原始公文與 OCR 內容', 'ready', '',
                'classified', '', '2025-01-01T00:00:00+00:00'
            );
            insert into classification_runs values (
                1, 'D007', '歷史處室／舊組', '課程教學', '要辦理', 'run history',
                '舊證據', '舊職掌依據', '舊不確定性', '[]', '2025-01-01T00:00:00+00:00'
            );
            insert into review_events values (
                1, 'D007', 'confirm', '歷史處室／舊組', '歷史處室／舊組',
                'historical-reviewer', '歷史覆核理由', '2025-01-02T00:00:00+00:00'
            );
            insert into audit_events values (
                1, 'D007', 'legacy_event', 'historical-actor', 'preserve me',
                '2025-01-03T00:00:00+00:00'
            );
            insert into auth_accounts values (
                'account-1', 'admin', 'existing-hash', 'admin', null, 1,
                '2025-01-01T00:00:00+00:00', 'setup', null
            );
            insert into auth_sessions values ('session-1', 'account-1', 'csrf', 1, 9999999999, null);
        """)
        connection.commit()
        connection.close()

    def test_reset_adds_schema_archives_old_state_and_preserves_source_history_and_accounts(self):
        result = reset_classifications.reset_database(self.database)

        self.assertEqual(result.documents_reset, 2)
        self.assertEqual(result.snapshots_added, 2)
        self.assertTrue(result.backup.is_file())
        backup = sqlite3.connect(result.backup)
        self.assertEqual(backup.execute("pragma integrity_check").fetchone()[0], "ok")
        self.assertEqual(
            backup.execute("select recipient from results where doc_id = 'D007'").fetchone()[0],
            "歷史處室／舊組",
        )
        backup.close()

        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        current = connection.execute(
            "select * from results where doc_id = 'D007'"
        ).fetchone()
        ingested = connection.execute(
            "select * from ingested_documents where doc_id = 'INlegacy'"
        ).fetchone()
        authorization = connection.execute(
            "select * from agent_access_authorizations where doc_id = 'D007'"
        ).fetchone()
        archived = json.loads(connection.execute(
            "select payload from legacy_classification_snapshots where doc_id = 'D007'"
        ).fetchone()[0])
        archived_ingested = json.loads(connection.execute(
            "select payload from legacy_classification_snapshots where doc_id = 'INlegacy'"
        ).fetchone()[0])
        result_columns = {
            row[1] for row in connection.execute("pragma table_info(results)")
        }
        run_columns = {
            row[1] for row in connection.execute("pragma table_info(classification_runs)")
        }
        retained_counts = {
            table: connection.execute(f"select count(*) from {table}").fetchone()[0]
            for table in ("classification_runs", "review_events", "auth_accounts", "auth_sessions")
        }
        prior_audit_count = connection.execute(
            "select count(*) from audit_events where event_type = 'legacy_event'"
        ).fetchone()[0]
        connection.close()

        self.assertTrue(
            {"department", "division", "co_units", "confidence", "review_required"}
            <= result_columns
        )
        self.assertTrue(
            {"department", "division", "co_units", "confidence", "review_required"}
            <= run_columns
        )
        self.assertEqual(current["recipient"], None)
        self.assertEqual(current["sent_to"], None)
        self.assertEqual(current["co_units"], "[]")
        self.assertEqual(current["review_required"], 1)
        self.assertEqual(ingested["text"], "原始公文與 OCR 內容")
        self.assertEqual(ingested["classification_status"], "pending")
        self.assertEqual(ingested["review_status"], "pending")
        self.assertEqual(ingested["ai_processing_allowed"], 0)
        self.assertEqual(ingested["integrity_review_status"], "not_required")
        self.assertEqual(authorization["decision"], "pending")
        self.assertEqual(authorization["classification_status"], "pending")
        self.assertEqual(archived["results"]["recipient"], "歷史處室／舊組")
        self.assertEqual(archived["results"]["sent_to"], "舊收件人")
        self.assertEqual(archived_ingested["ingested"]["classification_status"], "classified")
        self.assertEqual(retained_counts, {
            "classification_runs": 1, "review_events": 1,
            "auth_accounts": 1, "auth_sessions": 1,
        })
        self.assertEqual(
            prior_audit_count,
            1,
        )
        self.assertEqual(
            hashlib.sha256(self.original.read_bytes()).hexdigest(),
            self.sha256,
        )
        documents = {document["id"]: document for document in data.all_docs()}
        self.assertIsNone(documents["D007"]["recipient"])
        self.assertEqual(
            documents["D007"]["legacy_classification"]["results"]["recipient"],
            "歷史處室／舊組",
        )
        self.assertEqual(
            documents["INlegacy"]["legacy_classification"]["ingested"]["classification_status"],
            "classified",
        )
        self.assertTrue(all(
            document["agent_access_decision"] == "pending"
            for document in documents.values()
        ))
        self.assertEqual(
            data.pending_authorized_classification_ids(),
            [],
        )

    def test_reset_is_idempotent_and_does_not_duplicate_snapshots(self):
        first = reset_classifications.reset_database(self.database)
        second = reset_classifications.reset_database(self.database)
        self.assertEqual(first.snapshots_added, 2)
        self.assertEqual(second.snapshots_added, 0)
        connection = sqlite3.connect(self.database)
        self.assertEqual(
            connection.execute("select count(*) from legacy_classification_snapshots").fetchone()[0],
            2,
        )
        connection.close()

    def test_reset_forces_additive_migration_when_target_schema_is_cached(self):
        data._SCHEMA_READY.add(str(self.database.resolve()))

        result = reset_classifications.reset_database(self.database)

        self.assertEqual(result.documents_reset, 2)
        connection = sqlite3.connect(self.database)
        columns = {row[1] for row in connection.execute("pragma table_info(results)")}
        current = connection.execute(
            "select recipient, department, division from results where doc_id = 'D007'"
        ).fetchone()
        authorization = connection.execute(
            "select decision, classification_status from agent_access_authorizations where doc_id = 'D007'"
        ).fetchone()
        connection.close()
        self.assertTrue({"department", "division"} <= columns)
        self.assertEqual(current, (None, None, None))
        self.assertEqual(authorization, ("pending", "pending"))
        self.assertEqual(data.pending_authorized_classification_ids(), [])

    def test_reset_clears_stale_results_and_error_runs_to_individual_authorization(self):
        stale_ids = [f"stale-{index}" for index in range(4)]
        error_ids = [f"error-{index}" for index in range(7)]
        stale_recipient = "已廢止處室／舊組"
        self.assertNotIn(stale_recipient, data.UNITS)
        connection = sqlite3.connect(self.database)
        for doc_id in stale_ids:
            connection.execute(
                """insert into results (
                       doc_id, recipient, topic, action, reason, steps, sent_to,
                       evidence, responsibility_basis, uncertainty
                   ) values (?, ?, '課程教學', '要辦理', '舊建議', '[]', ?, '舊證據', '舊職掌', '待確認')""",
                (doc_id, stale_recipient, "既有收件值"),
            )
        original_files = {}
        for index, doc_id in enumerate(error_ids):
            original = self.root / f"{doc_id}.txt"
            original_text = f"原始公文與 OCR 內容 {index}"
            original.write_text(original_text, encoding="utf-8")
            original_files[doc_id] = (original, hashlib.sha256(original.read_bytes()).hexdigest())
            connection.execute(
                """insert into ingested_documents (
                       doc_id, sha256, original_filename, stored_path, file_type,
                       subject, issuer, doc_no, date, page_count, page_texts, text,
                       ingestion_status, status_detail, classification_status,
                       classification_detail, created_at
                   ) values (?, ?, ?, ?, 'txt', ?, '發文機關', ?, '2026-01-01', 1,
                             ?, ?, 'ready', '', 'error', 'cache erase HTTP 400',
                             '2026-01-01T00:00:00+00:00')""",
                (
                    doc_id,
                    hashlib.sha256(f"{doc_id}-{index}".encode()).hexdigest(),
                    original.name,
                    str(original),
                    f"錯誤公文 {index}",
                    f"文號-{index}",
                    json.dumps([original_text], ensure_ascii=False),
                    original_text,
                ),
            )
        connection.commit()
        connection.close()

        data.ensure_schema()
        connection = sqlite3.connect(self.database)
        connection.execute(
            """update agent_access_authorizations
               set decision = 'allowed', actor = 'reviewer', reason = '已確認',
                   decided_at = '2026-01-02T00:00:00+00:00'
               where doc_id in ({})""".format(
                ",".join("?" for _ in stale_ids + error_ids)
            ),
            (*stale_ids, *error_ids),
        )
        connection.execute(
            "update ingested_documents set ai_processing_allowed = 1 where doc_id like 'error-%'"
        )
        connection.commit()
        connection.close()

        with patch.object(agent, "assign") as assign:
            reset_classifications.reset_database(self.database)

        assign.assert_not_called()
        connection = sqlite3.connect(self.database)
        connection.row_factory = sqlite3.Row
        reset_results = {
            row["doc_id"]: row["recipient"]
            for row in connection.execute(
                "select doc_id, recipient from results where doc_id like 'stale-%'"
            )
        }
        reset_ingested = {
            row["doc_id"]: dict(row)
            for row in connection.execute(
                "select doc_id, text, page_texts, classification_status, ai_processing_allowed from ingested_documents where doc_id like 'error-%'"
            )
        }
        reset_authorizations = {
            row["doc_id"]: (row["decision"], row["classification_status"])
            for row in connection.execute(
                """select doc_id, decision, classification_status
                   from agent_access_authorizations
                   where doc_id like 'stale-%' or doc_id like 'error-%'"""
            )
        }
        archived_count = connection.execute(
            """select count(*) from legacy_classification_snapshots
               where doc_id like 'stale-%' or doc_id like 'error-%'"""
        ).fetchone()[0]
        snapshots = {
            row["doc_id"]: json.loads(row["payload"])
            for row in connection.execute(
                """select doc_id, payload from legacy_classification_snapshots
                   where doc_id like 'stale-%' or doc_id like 'error-%'"""
            )
        }
        connection.close()

        self.assertEqual(set(reset_results), set(stale_ids))
        self.assertTrue(all(recipient is None for recipient in reset_results.values()))
        self.assertEqual(set(reset_ingested), set(error_ids))
        self.assertTrue(all(
            row["classification_status"] == "pending"
            and row["ai_processing_allowed"] == 0
            and row["text"] == json.loads(row["page_texts"])[0]
            for row in reset_ingested.values()
        ))
        self.assertEqual(
            reset_authorizations,
            {doc_id: ("pending", "pending") for doc_id in stale_ids + error_ids},
        )
        self.assertEqual(archived_count, len(stale_ids) + len(error_ids))
        self.assertEqual(
            {
                doc_id: snapshots[doc_id]["results"]["recipient"]
                for doc_id in stale_ids
            },
            {doc_id: stale_recipient for doc_id in stale_ids},
        )
        self.assertTrue(all(
            snapshots[doc_id]["ingested"]["classification_status"] == "error"
            for doc_id in error_ids
        ))
        self.assertEqual(data.pending_authorized_classification_ids(), [])
        for original, digest in original_files.values():
            self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), digest)

    def test_cli_refuses_to_mutate_without_exact_path_confirmation(self):
        original_bytes = self.database.read_bytes()
        output = io.StringIO()
        with patch("builtins.input", return_value="no"), redirect_stdout(output):
            status = reset_classifications.main(["--database", str(self.database)])

        self.assertEqual(status, 1)
        self.assertIn(str(self.database.resolve()), output.getvalue())
        self.assertEqual(self.database.read_bytes(), original_bytes)
        self.assertEqual(
            list(self.root.glob("*.before-classification-reset-*")),
            [],
        )

    def test_reset_rolls_back_snapshots_and_current_state_when_update_fails(self):
        data.ensure_schema()
        connection = sqlite3.connect(self.database)
        connection.execute("""
            create trigger fail_reset before update of recipient on results
            begin select raise(abort, 'simulated reset failure'); end
        """)
        connection.commit()
        connection.close()

        with self.assertRaises(sqlite3.IntegrityError):
            reset_classifications.reset_database(self.database)

        connection = sqlite3.connect(self.database)
        self.assertEqual(
            connection.execute("select recipient from results where doc_id = 'D007'").fetchone()[0],
            "歷史處室／舊組",
        )
        self.assertEqual(connection.execute("select count(*) from legacy_classification_snapshots").fetchone()[0], 0)
        connection.close()


if __name__ == "__main__":
    unittest.main()
