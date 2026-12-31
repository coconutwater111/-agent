"""公文 agent：這個檔案由你完成，規定見 任務書.md。

- assign()：讀一份公文，判斷該傳給誰
- ask()：回答一位老師的問題，並附出處文件

call_model() 已經寫好。函式名稱、參數和回傳格式不要改，畫面和評分都靠它們。
"""
import os

import httpx

import data  # 公文 get_doc()、all_docs()，人員 PEOPLE，選項 TOPICS、ACTIONS

MODEL_URL = os.getenv("MODEL_URL", "http://localhost:8080/v1")
MODEL_NAME = os.getenv("MODEL_NAME", "gemma-4-12b-it")


class AgentError(RuntimeError):
    """agent 沒辦法完成時丟出，訊息會顯示在畫面上。"""


def call_model(messages: list, tools: list) -> dict:
    """把對話和工具清單送給 Gemma，回傳它的下一則訊息。

    tools 的格式：
        [{"type": "function", "function": {
            "name": "read_document",
            "description": "讀這份公文的全文",
            "parameters": {"type": "object", "properties": {}, "required": []}}}]

    回傳訊息的 tool_calls 是 Gemma 想用的工具。它只是「想用」，要由你的程式執行。
    """
    try:
        res = httpx.post(f"{MODEL_URL}/chat/completions", timeout=300, json={
            "model": MODEL_NAME,
            "temperature": 0,
            "messages": messages,
            "tools": tools,
            "tool_choice": "required",  # 每一步都要選一個工具
            "parallel_tool_calls": False,
            "chat_template_kwargs": {"enable_thinking": False},
        })
        res.raise_for_status()
        return res.json()["choices"][0]["message"]
    except httpx.ConnectError:
        raise AgentError(f"連不到 Gemma（{MODEL_URL}），請先啟動 llama-server")
    except httpx.HTTPStatusError as e:
        raise AgentError(f"Gemma 回傳錯誤 {e.response.status_code}：{e.response.text[:200]}")
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
        raise AgentError(f"Gemma 沒有正常回答：{e}")


def assign(doc_id: str) -> dict:
    """判斷一份公文該傳給誰。只是建議，傳送由人按。

    回傳：
        recipient  收件人，data.PEOPLE 其中一位
        topic      主題，data.TOPICS 其中一個
        action     處理動作，data.ACTIONS 其中一個
        reason     一句話說明為什麼
        steps      用過的工具，例如 [{"label": "讀公文", "detail": "", "ok": True}]
                   被程式擋下來的步驟，ok 是 False，detail 寫原因
    """
    raise AgentError("分派 agent 還沒寫")


def ask(person: str, question: str) -> dict:
    """回答一位老師的問題。這位老師收到的公文，是 sent_to 等於 person 的那些。

    回傳：
        answer   回答
        found    公文裡有沒有答案，True 或 False
        sources  出處的公文編號，例如 ["D009"]；沒有答案就是 []
        steps    和 assign() 一樣
    """
    raise AgentError("問答 agent 還沒寫")
