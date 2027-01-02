import unittest
from pathlib import Path


class FrontendContractTests(unittest.TestCase):
    def test_api_data_shape_is_validated_before_unit_membership_checks(self):
        source = (Path(__file__).resolve().parents[1] / "index.html").read_text(
            encoding="utf-8"
        )
        validator_start = source.index("function validateDataPayload(payload) {")
        validator_end = source.index("\n}\n", validator_start)
        validator = source[validator_start:validator_end]

        for field in ("docs", "units", "groups"):
            self.assertIn(f"!Array.isArray(payload.{field})", validator)
        self.assertIn("後端 /api/data 回應格式不相容", validator)

        initialize_start = source.index("async function initializeApp()")
        payload_read = source.index(
            'validateDataPayload(await api("/api/data"))', initialize_start
        )
        first_unit_membership = source.index("units.includes(askUnit)", payload_read)
        self.assertLess(payload_read, first_unit_membership)

    def test_agent_authorization_ui_posts_individual_decisions_and_labels_archived_values(self):
        source = (Path(__file__).resolve().parents[1] / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('api("/api/agent-authorizations", { doc_ids: [docId], decision, reason })', source)
        self.assertIn('submitAgentAuthorization(item.id, "allow")', source)
        self.assertIn('submitAgentAuthorization(item.id, "deny")', source)
        self.assertNotIn("全選待授權公文", source)
        self.assertIn("僅歷史，不是目前結果", source)
        self.assertIn("重設前歷史（不是目前結果）", source)
        self.assertIn("檢視原文與重設前歷史", source)

    def test_auth_initialization_ignores_stale_responses_and_renders_load_failures(self):
        source = (Path(__file__).resolve().parents[1] / "index.html").read_text(
            encoding="utf-8"
        )
        initialize_start = source.index("async function initializeApp() {")
        initialize_end = source.index("\nasync function logoutAccount()", initialize_start)
        initialize = source[initialize_start:initialize_end]
        self.assertIn("const generation = ++initializationVersion;", initialize)
        self.assertGreaterEqual(
            initialize.count("if (generation !== initializationVersion) return;"),
            3,
        )
        self.assertLess(
            initialize.index('validateDataPayload(await api("/api/data"))'),
            initialize.index("docs = payload.docs;"),
        )
        self.assertIn("finally {", initialize)
        self.assertIn("initializationError = error.message;", initialize)
        self.assertIn("if (initializationError)", source)
        self.assertIn("公文資料載入失敗；請重新載入後再試。", source)

    def test_agent_reassignment_button_targets_one_authorized_document(self):
        source = (Path(__file__).resolve().parents[1] / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('textContent: "重新分配"', source)
        self.assertIn('api(`/api/docs/${d.id}/reassign`, {})', source)
        self.assertIn('d.agent_access_decision === "allowed"', source)
        self.assertIn("正式收件仍須人工覆核；「改派」是人工指定收件單位。", source)
        self.assertIn('api(`/api/docs/${d.id}/review`', source)

    def test_initial_agent_rejection_can_submit_without_reason(self):
        source = (Path(__file__).resolve().parents[1] / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('if (!reason && decision !== "reject")', source)
        self.assertIn("首次拒絕 Agent 初分可留空", source)


if __name__ == "__main__":
    unittest.main()
