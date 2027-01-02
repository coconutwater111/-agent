import threading
import unittest
from unittest.mock import Mock, call, patch

import agent


class AgentCacheTests(unittest.TestCase):
    def setUp(self):
        self.original_dirty = agent._SLOT_CACHE_DIRTY
        agent._SLOT_CACHE_DIRTY = True
        self.addCleanup(setattr, agent, "_SLOT_CACHE_DIRTY", self.original_dirty)

    @staticmethod
    def response(payload):
        response = Mock()
        response.json.return_value = payload
        return response

    def slot_responses(self, *, total_slots=1, slot_id=0, is_processing=False):
        return [
            self.response({"total_slots": total_slots}),
            self.response([{"id": slot_id, "is_processing": is_processing}]),
        ]

    def test_clear_cache_confirms_single_idle_slot_and_checks_erase_result(self):
        erased = self.response({"id_slot": 0, "n_erased": 42})
        with patch.object(agent.httpx, "get", side_effect=self.slot_responses()) as get:
            with patch.object(agent.httpx, "post", return_value=erased) as post:
                result = agent.clear_cache()

        model_params = {"model": agent.MODEL_NAME}
        self.assertEqual(get.call_args_list, [
            call(f"{agent.MODEL_SERVER_URL}/props", params=model_params, timeout=10),
            call(agent.SLOTS_URL, params=model_params, timeout=10),
        ])
        post.assert_called_once_with(
            agent.CACHE_URL, json=model_params, timeout=10
        )
        self.assertEqual(result, {"id_slot": 0, "n_erased": 42})
        self.assertFalse(agent._SLOT_CACHE_DIRTY)

    def test_clear_cache_refuses_multi_slot_server_without_erasing(self):
        with patch.object(
            agent.httpx, "get", side_effect=self.slot_responses(total_slots=4)
        ):
            with patch.object(agent.httpx, "post") as post:
                with self.assertRaisesRegex(agent.AgentError, "--parallel 1"):
                    agent.clear_cache()

        post.assert_not_called()
        self.assertTrue(agent._SLOT_CACHE_DIRTY)

    def test_clear_cache_refuses_endpoint_for_a_different_slot(self):
        invalid_urls = (
            "http://localhost:8080/slots/1?action=erase",
            "http://localhost:8080/slots/0?action=save",
            "http://other-host/slots/0?action=erase",
        )
        for invalid_url in invalid_urls:
            with self.subTest(url=invalid_url):
                with patch.object(agent, "CACHE_URL", invalid_url):
                    with patch.object(agent.httpx, "get") as get:
                        with patch.object(agent.httpx, "post") as post:
                            with self.assertRaises(agent.AgentError):
                                agent.clear_cache()

                get.assert_not_called()
                post.assert_not_called()

    def test_clear_cache_refuses_busy_or_unknown_slot_without_erasing(self):
        for is_processing in (True, None):
            with self.subTest(is_processing=is_processing):
                responses = self.slot_responses(is_processing=is_processing)
                with patch.object(agent.httpx, "get", side_effect=responses):
                    with patch.object(agent.httpx, "post") as post:
                        with self.assertRaises(agent.AgentError):
                            agent.clear_cache()
                post.assert_not_called()
                agent._SLOT_CACHE_DIRTY = True

    def test_clear_cache_fails_closed_on_status_or_erase_errors(self):
        with patch.object(
            agent.httpx, "get", side_effect=agent.httpx.ConnectError("offline")
        ):
            with self.assertRaises(agent.AgentError):
                agent.clear_cache()

        with patch.object(agent.httpx, "get", side_effect=self.slot_responses()):
            with patch.object(
                agent.httpx, "post", side_effect=agent.httpx.ConnectError("offline")
            ):
                with self.assertRaises(agent.AgentError):
                    agent.clear_cache()

        self.assertTrue(agent._SLOT_CACHE_DIRTY)

    def test_agent_run_clears_dirty_slot_before_model_and_marks_it_dirty_again(self):
        events = []
        erased = self.response({"id_slot": 0, "n_erased": 3})
        completion = {
            "tool_calls": [{
                "id": "done",
                "function": {"name": "done", "arguments": "{}"},
            }]
        }

        def fake_model(*_):
            events.append("model")
            return completion

        def fake_erase(*_args, **_kwargs):
            events.append("erase")
            return erased

        with patch.object(
            agent.httpx, "get",
            side_effect=self.slot_responses() + self.slot_responses(),
        ) as get:
            with patch.object(agent.httpx, "post", side_effect=fake_erase) as post:
                with patch.object(agent, "call_model", side_effect=fake_model):
                    first_result = agent._run_tool_agent(
                        "system", "first user", [],
                        lambda *_: ({"ok": True}, "done", {"ok": True}), {},
                    )
                    second_result = agent._run_tool_agent(
                        "system", "user", [],
                        lambda *_: ({"ok": True}, "done", {"ok": True}), {},
                    )

        self.assertTrue(first_result["ok"])
        self.assertTrue(second_result["ok"])
        self.assertEqual(events, ["erase", "model", "erase", "model"])
        self.assertEqual(get.call_count, 4)
        self.assertEqual(post.call_count, 2)
        self.assertTrue(agent._SLOT_CACHE_DIRTY)

    def test_agent_run_requires_single_slot(self):
        with patch.object(
            agent.httpx, "get", side_effect=self.slot_responses(total_slots=4)
        ):
            with patch.object(agent.httpx, "post") as post:
                with patch.object(agent, "call_model") as model:
                    with self.assertRaisesRegex(agent.AgentError, "--parallel 1"):
                        agent._run_tool_agent(
                            "system", "user", [],
                            lambda *_: ({"ok": True}, "done", {"ok": True}), {},
                        )

        model.assert_not_called()
        post.assert_not_called()

    def test_agent_run_does_not_send_prompt_when_slot_is_busy(self):
        with patch.object(
            agent.httpx, "get",
            side_effect=self.slot_responses(is_processing=True),
        ):
            with patch.object(agent.httpx, "post") as post:
                with patch.object(agent, "call_model") as model:
                    with self.assertRaises(agent.AgentError):
                        agent._run_tool_agent(
                            "system", "user", [],
                            lambda *_: ({"ok": True}, "done", {"ok": True}), {},
                        )

        model.assert_not_called()
        post.assert_not_called()

    def test_agent_run_does_not_send_prompt_when_erase_fails(self):
        with patch.object(agent.httpx, "get", side_effect=self.slot_responses()):
            with patch.object(
                agent.httpx, "post", side_effect=agent.httpx.ConnectError("offline")
            ):
                with patch.object(agent, "call_model") as model:
                    with self.assertRaises(agent.AgentError):
                        agent._run_tool_agent(
                            "system", "user", [],
                            lambda *_: ({"ok": True}, "done", {"ok": True}), {},
                        )

        model.assert_not_called()
        self.assertTrue(agent._SLOT_CACHE_DIRTY)

    def test_erase_http_error_is_reported_and_prompt_is_not_sent(self):
        response = agent.httpx.Response(
            400,
            json={
                "error": {
                    "message": "This server does not support slots action. Start it with `--slot-save-path`"
                }
            },
            request=agent.httpx.Request("POST", agent.CACHE_URL),
        )
        with patch.object(agent.httpx, "get", side_effect=self.slot_responses()):
            with patch.object(agent.httpx, "post", return_value=response):
                with patch.object(agent, "call_model") as model:
                    with self.assertRaisesRegex(
                        agent.AgentError, "--slot-save-path"
                    ):
                        agent._run_tool_agent(
                            "system", "user", [],
                            lambda *_: ({"ok": True}, "done", {"ok": True}), {},
                        )

        model.assert_not_called()
        self.assertTrue(agent._SLOT_CACHE_DIRTY)

    def test_clean_slot_state_skips_redundant_preflight(self):
        agent._SLOT_CACHE_DIRTY = False
        with patch.object(agent.httpx, "get") as get:
            with patch.object(agent.httpx, "post") as post:
                with patch.object(agent, "call_model", return_value={
                    "tool_calls": [{
                        "id": "done",
                        "function": {"name": "done", "arguments": "{}"},
                    }]
                }):
                    agent._run_tool_agent(
                        "system", "user", [],
                        lambda *_: ({"ok": True}, "done", {"ok": True}), {},
                    )

        get.assert_not_called()
        post.assert_not_called()
        self.assertTrue(agent._SLOT_CACHE_DIRTY)

    def test_model_agent_runs_are_serialized_across_threads(self):
        first_started = threading.Event()
        second_started = threading.Event()
        release_first = threading.Event()
        active = 0
        max_active = 0
        calls = 0
        state_lock = threading.Lock()
        reply = {
            "tool_calls": [{
                "id": "done",
                "function": {"name": "done", "arguments": "{}"},
            }]
        }

        def fake_model(*_):
            nonlocal active, max_active, calls
            with state_lock:
                calls += 1
                active += 1
                max_active = max(max_active, active)
                current = calls
            if current == 1:
                first_started.set()
                release_first.wait(2)
            else:
                second_started.set()
            with state_lock:
                active -= 1
            return reply

        def run_agent():
            return agent._run_tool_agent(
                "system", "user", [],
                lambda *_: ({"ok": True}, "done", {"ok": True}), {},
            )

        with patch.object(agent, "_prepare_slot_for_model_run"):
            with patch.object(agent, "call_model", side_effect=fake_model):
                first = threading.Thread(target=run_agent)
                second = threading.Thread(target=run_agent)
                first.start()
                self.assertTrue(first_started.wait(1))
                second.start()
                self.assertFalse(second_started.wait(0.1))
                release_first.set()
                first.join(2)
                second.join(2)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertTrue(second_started.is_set())
        self.assertEqual(calls, 2)
        self.assertEqual(max_active, 1)

    def test_direct_model_call_does_not_clear_slot_cache(self):
        response = Mock()
        response.json.return_value = {
            "choices": [{"message": {"role": "assistant", "content": "ok"}}]
        }
        with patch.object(agent.httpx, "post", return_value=response) as post:
            result = agent.call_model([{"role": "user", "content": "test"}], [])

        post.assert_called_once()
        self.assertEqual(result["content"], "ok")


if __name__ == "__main__":
    unittest.main()
