import unittest
from unittest.mock import Mock, patch

import httpx

import agent


class AgentCacheTests(unittest.TestCase):
    def test_clear_cache_posts_to_configured_slot_and_returns_json(self):
        cache_url = "http://localhost:8080/slots/2?action=erase"
        response = Mock()
        response.json.return_value = {"id_slot": 2, "n_erased": 42}
        with patch.object(agent, "CACHE_URL", cache_url):
            with patch.object(agent.httpx, "post", return_value=response) as post:
                result = agent.clear_cache()

        post.assert_called_once_with(cache_url, timeout=10)
        response.raise_for_status.assert_called_once_with()
        response.json.assert_called_once_with()
        self.assertEqual(result, {"id_slot": 2, "n_erased": 42})

    def test_clear_cache_propagates_http_status_errors(self):
        cache_url = "http://localhost:8080/slots/0?action=erase"
        request = httpx.Request("POST", cache_url)
        http_response = httpx.Response(503, request=request)
        error = httpx.HTTPStatusError(
            "server unavailable", request=request, response=http_response
        )
        response = Mock()
        response.raise_for_status.side_effect = error

        with patch.object(agent, "CACHE_URL", cache_url):
            with patch.object(agent.httpx, "post", return_value=response):
                with self.assertRaises(httpx.HTTPStatusError):
                    agent.clear_cache()

        response.json.assert_not_called()

    def test_default_model_call_does_not_clear_slot_cache(self):
        response = Mock()
        response.json.return_value = {
            "choices": [{"message": {"role": "assistant", "content": "ok"}}]
        }
        with patch.object(agent, "clear_cache") as clear_cache:
            with patch.object(agent.httpx, "post", return_value=response) as post:
                result = agent.call_model([{"role": "user", "content": "test"}], [])

        post.assert_called_once()
        self.assertEqual(result["content"], "ok")
        clear_cache.assert_not_called()


if __name__ == "__main__":
    unittest.main()
