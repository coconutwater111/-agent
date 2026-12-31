"""網頁後端。agent 的邏輯在 agent.py，這裡只負責接收請求與存檔。

啟動：python -m uvicorn app:app --port 8000
"""
import json

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

import agent
import data
import ingestion

app = FastAPI(title="公文 agent 練習版")


@app.on_event("startup")
def recover_interrupted_ingestions():
    data.recover_abandoned_classifications()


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
    ingested = data.get_ingested_document(doc_id) is not None
    if ingested and not data.claim_ingested_classification(doc_id):
        raise HTTPException(409, "此公文目前無法初分；請確認尚未有其他請求處理。")
    try:
        result = agent.assign(doc_id)
        data.save(doc_id, **{
            **result,
            "steps": json.dumps(result["steps"], ensure_ascii=False),
        })
        if ingested:
            data.update_ingested_status(doc_id, classification_status="classified")
    except agent.AgentError as error:
        if ingested:
            data.update_ingested_status(doc_id, classification_status="error", detail=str(error))
        raise
    except Exception as error:
        if ingested:
            data.update_ingested_status(
                doc_id, classification_status="error",
                detail=f"初分程式錯誤：{type(error).__name__}",
            )
        raise
    return find(doc_id)


@app.post("/api/ingest")
def ingest_files(files: list[UploadFile] = File(...)):
    if not files:
        raise HTTPException(400, "請選擇至少一個檔案")
    if len(files) > ingestion.MAX_BATCH_FILES:
        raise HTTPException(413, f"一次最多匯入 {ingestion.MAX_BATCH_FILES} 個檔案")

    outcomes = []
    total_bytes = 0
    for upload in files:
        try:
            content = upload.file.read(ingestion.MAX_FILE_BYTES + 1)
            total_bytes += len(content)
            if total_bytes > ingestion.MAX_BATCH_BYTES:
                raise ValueError(f"一次匯入總大小不可超過 {ingestion.MAX_BATCH_BYTES // (1024 * 1024)} MB")
            document, created = ingestion.ingest(upload.filename or "", content)
            document = data.get_ingested_document(document["doc_id"])
            classification_error = ""
            if (created and document["ingestion_status"] == "ready"
                    and data.claim_ingested_classification(document["doc_id"])):
                try:
                    result = agent.assign(document["doc_id"])
                    data.save(document["doc_id"], **{
                        **result,
                        "steps": json.dumps(result["steps"], ensure_ascii=False),
                    })
                    data.update_ingested_status(document["doc_id"], classification_status="classified")
                except agent.AgentError as error:
                    classification_error = str(error)
                    data.update_ingested_status(
                        document["doc_id"], classification_status="error", detail=classification_error
                    )
                except Exception as error:
                    data.update_ingested_status(
                        document["doc_id"], classification_status="error",
                        detail=f"初分程式錯誤：{type(error).__name__}",
                    )
                    raise
            elif created:
                data.update_ingested_status(
                    document["doc_id"], classification_status="blocked",
                    detail=document["status_detail"],
                )
            outcomes.append({
                "id": document["doc_id"],
                "duplicate": not created,
                "ingestion_status": document["ingestion_status"],
                "status_detail": document["status_detail"],
                "classification_status": data.get_ingested_document(document["doc_id"])["classification_status"],
                "classification_detail": classification_error,
            })
        except ValueError as error:
            outcomes.append({"filename": upload.filename, "error": str(error)})
        finally:
            upload.file.close()
    return {"documents": outcomes, "items": data.all_docs()}


@app.get("/api/ingested/{doc_id}/original")
def original(doc_id: str):
    document = data.get_ingested_document(doc_id)
    path = data.original_path(doc_id)
    if document is None or path is None:
        raise HTTPException(404, "找不到原始收文檔案")
    return FileResponse(path, filename=document["original_filename"])


@app.post("/api/docs/{doc_id}/send")
def send(doc_id: str, body: Send):
    find(doc_id)
    if data.get_ingested_document(doc_id):
        raise HTTPException(
            403,
            "此收文需要授權人員確認；目前練習版沒有可驗證的登入身分，已封鎖正式確認或改派。",
        )
    if body.to not in data.PEOPLE:
        raise HTTPException(400, "沒有這個收件人")
    data.save(doc_id, sent_to=body.to)
    return find(doc_id)


@app.post("/api/ask")
def ask(body: Question):
    return agent.ask(body.person, body.question)
