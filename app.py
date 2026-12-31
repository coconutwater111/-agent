"""網頁後端。agent 的邏輯在 agent.py，這裡只負責接收請求與存檔。

啟動：python -m uvicorn app:app --port 8000
"""
import json

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import agent
import data

app = FastAPI(title="公文 agent 練習版")


class Send(BaseModel):
    to: str


class Question(BaseModel):
    person: str
    question: str


@app.exception_handler(agent.AgentError)
def agent_failed(_: Request, error: agent.AgentError):
    return JSONResponse({"detail": str(error)}, status_code=502)


def find(doc_id: str) -> dict:
    doc = data.get_doc(doc_id)
    if doc is None:
        raise HTTPException(404, "沒有這份公文")
    return doc


@app.get("/")
def page():
    return FileResponse(data.HERE / "index.html")


@app.get("/api/data")
def load():
    return {"people": list(data.PEOPLE), "docs": data.all_docs()}


@app.post("/api/docs/{doc_id}/assign")
def assign(doc_id: str):
    find(doc_id)
    result = agent.assign(doc_id)
    data.save(doc_id, **{**result, "steps": json.dumps(result["steps"], ensure_ascii=False)})
    return find(doc_id)


@app.post("/api/docs/{doc_id}/send")
def send(doc_id: str, body: Send):
    find(doc_id)
    if body.to not in data.PEOPLE:
        raise HTTPException(400, "沒有這個收件人")
    data.save(doc_id, sent_to=body.to)
    return find(doc_id)


@app.post("/api/ask")
def ask(body: Question):
    return agent.ask(body.person, body.question)
