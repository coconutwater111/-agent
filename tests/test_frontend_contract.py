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


if __name__ == "__main__":
    unittest.main()
