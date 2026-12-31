"""網頁後端。agent 的邏輯在 agent.py，這裡只負責接收請求與存檔。

啟動：python -m uvicorn app:app --port 8000
"""
import json

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import agent
import auth
import data
import ingestion

app = FastAPI(title="公文 agent 練習版")
app.state.auth_provider = None


@app.on_event("startup")
def recover_interrupted_ingestions():
    data.recover_abandoned_classifications()


class Send(BaseModel):
    to: str


class Review(BaseModel):
    decision: str
    recipient: str | None = None
    reason: str = Field(min_length=1, max_length=2000)


class AIProcessingClearance(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class IntegrityReview(BaseModel):
    decision: str
    reason: str = Field(min_length=1, max_length=2000)


class Question(BaseModel):
    person: str
    question: str


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class AccountCreation(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)
    role: str
    person: str | None = None


@app.middleware("http")
async def protect_authenticated_writes(request: Request, call_next):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        session = auth.get_local_session(request)
        if session and not auth.verify_csrf(request, session):
            response = JSONResponse({"detail": "CSRF 驗證失敗。"}, status_code=403)
            response.headers["Cache-Control"] = "no-store"
            return response
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(agent.AgentError)
def agent_failed(_: Request, error: agent.AgentError):
    return JSONResponse({"detail": str(error)}, status_code=502)


def find(doc_id: str) -> dict:
    doc = data.get_doc(doc_id)
    if doc is None:
        raise HTTPException(404, "沒有這份公文")
    return doc


def classify_ingested_document(doc_id: str) -> dict:
    if not data.claim_ingested_classification(doc_id):
        raise HTTPException(409, "此公文目前無法初分；請確認完整性檢查及 Agent 處理授權。")
    try:
        result = agent.assign(doc_id)
        data.save(doc_id, **{
            **result,
            "steps": json.dumps(result["steps"], ensure_ascii=False),
        })
        data.update_ingested_status(doc_id, classification_status="classified")
    except agent.AgentError as error:
        data.update_ingested_status(doc_id, classification_status="error", detail=str(error))
        raise
    except Exception as error:
        data.update_ingested_status(
            doc_id, classification_status="error",
            detail=f"初分程式錯誤：{type(error).__name__}",
        )
        raise
    return find(doc_id)


@app.get("/")
def page():
    return FileResponse(data.HERE / "index.html")


@app.get("/api/auth/status")
def auth_status(request: Request):
    principal = auth.current_principal(request)
    if principal is None:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "username": principal.subject,
        "role": next(iter(principal.roles), ""),
        "person": principal.person,
    }


@app.post("/api/auth/login")
def account_login(body: Login, request: Request, response: Response):
    if not auth.login_origin_allowed(request):
        raise HTTPException(403, "登入來源驗證失敗。")
    session_token, csrf_token, account = auth.login(request, body.username, body.password)
    response.set_cookie(
        auth.SESSION_COOKIE_NAME,
        session_token,
        max_age=auth.SESSION_TTL_SECONDS,
        expires=auth.SESSION_TTL_SECONDS,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    response.set_cookie(
        auth.CSRF_COOKIE_NAME,
        csrf_token,
        max_age=auth.SESSION_TTL_SECONDS,
        expires=auth.SESSION_TTL_SECONDS,
        path="/",
        secure=True,
        httponly=False,
        samesite="strict",
    )
    return {"authenticated": True, **account}


@app.post("/api/auth/logout")
def account_logout(request: Request, response: Response):
    auth.revoke_session(request)
    response.delete_cookie(
        auth.SESSION_COOKIE_NAME,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )
    response.delete_cookie(
        auth.CSRF_COOKIE_NAME,
        path="/",
        secure=True,
        httponly=False,
        samesite="strict",
    )
    return {"authenticated": False}


@app.get("/api/auth/accounts")
def list_accounts(request: Request):
    auth.require_permission(request, "accounts:manage")
    return {"accounts": data.list_accounts()}


@app.post("/api/auth/accounts", status_code=201)
def add_account(body: AccountCreation, request: Request):
    principal = auth.require_permission(request, "accounts:manage")
    try:
        account = auth.create_account(
            body.username,
            body.password,
            body.role,
            body.person,
            created_by=principal.subject,
        )
    except ValueError as error:
        status_code = 409 if "已使用" in str(error) else 400
        raise HTTPException(status_code, str(error)) from error
    return {
        key: account[key]
        for key in ("account_id", "username", "role", "person", "active", "created_at", "created_by")
    }


@app.get("/api/data")
def load(request: Request):
    principal = auth.require_principal(request)
    return {"people": list(data.PEOPLE), "docs": auth.visible_documents(principal)}


@app.post("/api/docs/{doc_id}/assign")
def assign(doc_id: str, request: Request):
    principal, _ = auth.require_document_read(request, doc_id)
    if "documents:classify" not in principal.permissions:
        raise HTTPException(403, "目前身分沒有執行初分的權限。")
    ingested = data.get_ingested_document(doc_id) is not None
    if ingested and not data.get_ingested_document(doc_id)["ai_processing_allowed"]:
        raise HTTPException(403, "尚未由人員確認此文件可送一般 Agent 處理。")
    if ingested:
        return classify_ingested_document(doc_id)
    else:
        result = agent.assign(doc_id)
        data.save(doc_id, **{
            **result,
            "steps": json.dumps(result["steps"], ensure_ascii=False),
        })
        return find(doc_id)


@app.post("/api/docs/{doc_id}/classify")
def classify_after_clearance(doc_id: str, body: AIProcessingClearance, request: Request):
    principal, _ = auth.require_document_read(request, doc_id)
    if "documents:classify" not in principal.permissions:
        raise HTTPException(403, "目前身分沒有執行初分的權限。")
    document = data.get_ingested_document(doc_id)
    if document is None:
        raise HTTPException(404, "找不到可存取的收文")
    if not document["ai_processing_allowed"]:
        try:
            data.clear_ingested_for_ai(doc_id, actor=principal.subject, reason=body.reason)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
    try:
        return classify_ingested_document(doc_id)
    except agent.AgentError as error:
        raise error


@app.post("/api/ingest")
def ingest_files(
    request: Request,
    files: list[UploadFile] = File(...),
    allow_ai: bool = Form(False),
):
    principal = auth.require_permission(request, "documents:ingest")
    if "documents:read_all" not in principal.permissions:
        raise HTTPException(403, "匯入收文需要完整讀取權限，避免回傳未授權文件資料。")
    if allow_ai and not {"documents:classify", "documents:read_all"} <= principal.permissions:
        raise HTTPException(403, "此身分無權核准將文件送交一般 Agent 處理。")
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
            document, created = ingestion.ingest(
                upload.filename or "",
                content,
                ai_processing_allowed=allow_ai,
                clearance_actor=principal.subject if allow_ai else "",
            )
            document = data.get_ingested_document(document["doc_id"])
            classification_error = ""
            if (created and document["ingestion_status"] == "ready" and document["ai_processing_allowed"]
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
                    detail=document["status_detail"] or (
                        "尚未由授權人員確認此文件可送一般 Agent 處理。"
                        if not document["ai_processing_allowed"] else "文件完整性檢查未通過。"
                    ),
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
    return {"documents": outcomes, "items": auth.visible_documents(principal)}


@app.get("/api/ingested/{doc_id}/original")
def original(doc_id: str, request: Request):
    _, accessible = auth.require_document_read(request, doc_id)
    document = data.get_ingested_document(doc_id)
    path = data.original_path(doc_id)
    if document is None or path is None or accessible["id"] != doc_id:
        raise HTTPException(404, "找不到原始收文檔案")
    return FileResponse(path, filename=document["original_filename"])


@app.post("/api/docs/{doc_id}/send")
def send(doc_id: str, body: Send, request: Request):
    raise HTTPException(403, "正式確認或改派須使用 /review 並提供覆核理由。")


@app.post("/api/docs/{doc_id}/review")
def review(doc_id: str, body: Review, request: Request):
    principal = auth.require_permission(request, "documents:review")
    _, accessible = auth.require_document_read(request, doc_id)
    if accessible["id"] != doc_id:
        raise HTTPException(404, "找不到可存取的公文")
    try:
        data.record_review(
            doc_id,
            decision=body.decision,
            recipient=body.recipient,
            actor=principal.subject,
            reason=body.reason,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return find(doc_id)


@app.post("/api/docs/{doc_id}/integrity-review")
def integrity_review(doc_id: str, body: IntegrityReview, request: Request):
    principal = auth.require_permission(request, "documents:review")
    _, accessible = auth.require_document_read(request, doc_id)
    if accessible["id"] != doc_id:
        raise HTTPException(404, "找不到可存取的公文")
    try:
        data.record_integrity_review(
            doc_id,
            decision=body.decision,
            actor=principal.subject,
            reason=body.reason,
        )
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    return find(doc_id)


@app.post("/api/ask")
def ask(body: Question, request: Request):
    principal = auth.require_principal(request)
    if "documents:read_assigned" in principal.permissions:
        if not principal.person or body.person != principal.person:
            raise HTTPException(403, "只能查詢登入身分所屬的收件公文。")
        allowed_doc_ids = (
            None if "*" in principal.document_ids else set(principal.document_ids)
        )
    elif (
        "documents:ask_as_any" in principal.permissions
        and "documents:read_all" in principal.permissions
        and body.person in data.PEOPLE
    ):
        allowed_doc_ids = {
            document["id"] for document in auth.visible_documents(principal)
            if document["sent_to"] == body.person
        }
    else:
        raise HTTPException(403, "目前身分沒有查詢收文的權限。")
    return agent.ask(body.person, body.question, allowed_doc_ids=allowed_doc_ids)
