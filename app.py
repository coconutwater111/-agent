"""網頁後端。agent 的邏輯在 agent.py，這裡只負責接收請求與存檔。

啟動：python -m uvicorn app:app --port 8000
"""
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import agent
import auth
import data
import ingestion

app = FastAPI(title="公文 agent 練習版")
app.state.auth_provider = None
_CLASSIFICATION_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="classification")
_LOGGER = logging.getLogger(__name__)


def _classify_claimed_document(doc_id: str) -> None:
    try:
        result = agent.assign(doc_id)
        data.save(doc_id, **{
            **result,
            "steps": json.dumps(result["steps"], ensure_ascii=False),
        })
        data.update_ingested_status(doc_id, classification_status="classified")
    except agent.AgentError as error:
        data.update_ingested_status(doc_id, classification_status="error", detail=str(error))
    except Exception as error:
        _LOGGER.exception("Unexpected classification failure for %s", doc_id)
        try:
            data.update_ingested_status(
                doc_id, classification_status="error",
                detail=f"初分程式錯誤：{type(error).__name__}",
            )
        except Exception:
            _LOGGER.exception("Could not save classification failure for %s", doc_id)


def schedule_ingested_classification(doc_id: str) -> dict:
    if not data.claim_ingested_classification(doc_id):
        raise HTTPException(409, "此公文目前無法初分；請確認完整性檢查及 Agent 處理授權。")
    try:
        _CLASSIFICATION_EXECUTOR.submit(_classify_claimed_document, doc_id)
    except RuntimeError as error:
        data.update_ingested_status(
            doc_id, classification_status="error",
            detail="無法排入背景初分工作。",
        )
        raise HTTPException(503, "目前無法排入背景初分工作。") from error
    return find(doc_id)


def sweep_pending_classifications() -> int:
    data.block_unapproved_pending_classifications()
    scheduled = 0
    for doc_id in data.pending_ingested_classification_ids():
        if data.claim_ingested_classification(doc_id):
            try:
                _CLASSIFICATION_EXECUTOR.submit(_classify_claimed_document, doc_id)
                scheduled += 1
            except RuntimeError:
                _LOGGER.exception("Could not schedule pending classification for %s", doc_id)
                data.update_ingested_status(
                    doc_id, classification_status="error",
                    detail="無法排入背景初分工作。",
                )
    return scheduled


@app.on_event("startup")
def recover_interrupted_ingestions():
    data.recover_abandoned_classifications()
    sweep_pending_classifications()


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


def assignment_group_counts(documents: list[dict]) -> list[dict]:
    groups = {
        unit: {"unit": unit, "awaiting_count": 0, "confirmed_count": 0}
        for unit in data.PEOPLE
    }
    for document in documents:
        sent_to = document.get("sent_to")
        recipient = document.get("recipient")
        if sent_to in groups:
            groups[sent_to]["confirmed_count"] += 1
        elif (
            recipient in groups
            and document.get("review_status") not in {"rejected", "confirmed", "reassigned"}
        ):
            groups[recipient]["awaiting_count"] += 1
    return list(groups.values())


def safe_model_endpoint() -> str:
    try:
        parts = urlsplit(agent.MODEL_URL)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return "設定的 MODEL_URL"
    if not parts.scheme or not hostname:
        return "設定的 MODEL_URL"
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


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
    documents = auth.visible_documents(principal)
    return {
        "people": list(data.PEOPLE),
        "docs": documents,
        "groups": assignment_group_counts(documents),
    }


@app.get("/api/model-info")
def model_info(request: Request):
    auth.require_permission(request, "documents:classify")
    return {"model_url": safe_model_endpoint()}


@app.get("/api/classification-status")
def classification_status(request: Request):
    principal = auth.require_principal(request)
    documents = auth.visible_documents(principal)
    fields = (
        "id", "recipient", "topic", "action", "reason", "evidence",
        "responsibility_basis", "uncertainty", "steps", "sent_to",
        "review_status", "classification_status", "classification_detail",
    )
    return {
        "docs": [{field: document.get(field) for field in fields} for document in documents],
        "groups": assignment_group_counts(documents),
    }


@app.post("/api/docs/{doc_id}/assign")
def assign(doc_id: str, request: Request):
    principal, _ = auth.require_document_read(request, doc_id)
    if "documents:classify" not in principal.permissions:
        raise HTTPException(403, "目前身分沒有執行初分的權限。")
    ingested = data.get_ingested_document(doc_id)
    if ingested is None:
        raise HTTPException(
            409,
            "此既有公文沒有完整性與非限制資料授權紀錄，不能自動送往模型。",
        )
    if not ingested["ai_processing_allowed"]:
        raise HTTPException(403, "尚未由人員確認此文件可送一般 Agent 處理。")
    return schedule_ingested_classification(doc_id)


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
    return schedule_ingested_classification(doc_id)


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
            if created and document["ingestion_status"] == "ready" and document["ai_processing_allowed"]:
                schedule_ingested_classification(document["doc_id"])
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
                "classification_detail": data.get_ingested_document(document["doc_id"])["classification_detail"],
            })
        except ValueError as error:
            outcomes.append({"filename": upload.filename, "error": str(error)})
        finally:
            upload.file.close()
    items = auth.visible_documents(principal)
    return {
        "documents": outcomes,
        "items": items,
        "groups": assignment_group_counts(items),
    }


@app.get("/api/ingested/{doc_id}/original")
def original(doc_id: str, request: Request):
    _, accessible = auth.require_document_read(request, doc_id)
    document = data.get_ingested_document(doc_id)
    path = data.original_path(doc_id)
    if document is None or path is None or accessible["id"] != doc_id:
        raise HTTPException(404, "找不到原始收文檔案")
    return FileResponse(path, filename=document["original_filename"])


@app.get("/api/ingested/{doc_id}/pages/{page_number}/preview")
def ingested_page_preview(doc_id: str, page_number: int, request: Request):
    _, accessible = auth.require_document_read(request, doc_id)
    document = data.get_ingested_document(doc_id)
    path = data.original_path(doc_id)
    if document is None or path is None or accessible["id"] != doc_id:
        raise HTTPException(404, "找不到原始收文檔案")
    if page_number < 1 or page_number > document["page_count"]:
        raise HTTPException(404, "找不到指定頁面")

    max_dimension = 2048
    try:
        if document["file_type"] == "pdf":
            import pypdfium2 as pdfium

            pdf = pdfium.PdfDocument(path)
            try:
                if page_number > len(pdf):
                    raise HTTPException(404, "找不到指定頁面")
                page = pdf[page_number - 1]
                try:
                    width, height = page.get_size()
                    if width <= 0 or height <= 0:
                        raise ValueError("PDF 頁面尺寸不正確")
                    scale = min(1.5, max_dimension / max(width, height))
                    bitmap = page.render(scale=scale)
                    try:
                        image = bitmap.to_pil()
                        try:
                            rgb = image.convert("RGB")
                            try:
                                output = io.BytesIO()
                                rgb.save(output, format="JPEG", quality=85, optimize=True)
                                content = output.getvalue()
                            finally:
                                rgb.close()
                        finally:
                            image.close()
                    finally:
                        bitmap.close()
                finally:
                    page.close()
            finally:
                pdf.close()
        elif document["file_type"] in {"png", "jpg", "jpeg", "tif", "tiff"}:
            from PIL import Image

            with Image.open(path) as source:
                if page_number > getattr(source, "n_frames", 1):
                    raise HTTPException(404, "找不到指定頁面")
                source.seek(page_number - 1)
                if source.width * source.height > 40_000_000:
                    raise ValueError("影像頁面解析度超過安全上限")
                image = source.convert("RGB")
                try:
                    image.thumbnail((max_dimension, max_dimension))
                    output = io.BytesIO()
                    image.save(output, format="JPEG", quality=85, optimize=True)
                    content = output.getvalue()
                finally:
                    image.close()
        else:
            raise HTTPException(415, "此文件格式沒有可用的逐頁影像預覽，請開啟原始檔。")
    except HTTPException:
        raise
    except Exception as error:
        _LOGGER.warning(
            "Could not render original page %s for %s: %s",
            page_number, doc_id, type(error).__name__,
        )
        raise HTTPException(422, "無法產生此頁的影像預覽；原始檔未變更。") from error

    return Response(
        content=content,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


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
