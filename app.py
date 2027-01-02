"""網頁後端。agent 的邏輯在 agent.py，這裡只負責接收請求與存檔。

啟動：python -m uvicorn app:app --port 8000
"""
import io
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, urlunsplit

from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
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


def _classify_authorized_document(doc_id: str) -> None:
    try:
        result = agent.assign(doc_id)
        if result.get("recipient") and result["recipient"] not in data.UNITS:
            raise agent.AgentError("初分結果包含不在目前名錄中的單位；已停止保存並交由人工處理。")
        data.save(doc_id, **{
            **result,
            "steps": json.dumps(result["steps"], ensure_ascii=False),
        })
        data.update_agent_classification_status(doc_id, classification_status="classified")
    except agent.AgentError as error:
        data.update_agent_classification_status(
            doc_id, classification_status="error", detail=str(error)
        )
    except Exception as error:
        _LOGGER.exception("Unexpected classification failure for %s", doc_id)
        try:
            data.update_agent_classification_status(
                doc_id, classification_status="error",
                detail=f"初分程式錯誤：{type(error).__name__}",
            )
        except Exception:
            _LOGGER.exception("Could not save classification failure for %s", doc_id)


def _classification_readiness(document: dict) -> tuple[bool, str]:
    if document.get("ingestion_status"):
        ready = (
            document["ingestion_status"] == "ready"
            and bool(document.get("page_texts"))
            and all(isinstance(text, str) and text.strip() for text in document["page_texts"])
            and len("".join(document.get("page_texts", [])).strip()) >= ingestion.MIN_TEXT_CHARACTERS
        )
        return ready, document.get("status_detail") or (
            "" if ready else "OCR／完整性檢查未通過；需人工處理，未送交 Agent。"
        )
    text = document.get("text")
    ready = isinstance(text, str) and len(text.strip()) >= ingestion.MIN_TEXT_CHARACTERS
    return ready, "" if ready else "既有公文缺少足夠文字內容；需人工處理，未送交 Agent。"


def _schedule_authorized_classification(
    doc_id: str,
    *,
    legacy_ready: bool = False,
    allow_classified: bool = False,
    actor: str = "system",
) -> bool:
    if not data.claim_authorized_classification(
        doc_id,
        legacy_ready=legacy_ready,
        allow_classified=allow_classified,
        actor=actor,
    ):
        return False
    try:
        _CLASSIFICATION_EXECUTOR.submit(_classify_authorized_document, doc_id)
    except RuntimeError as error:
        data.update_agent_classification_status(
            doc_id, classification_status="error",
            detail="無法排入背景初分工作。",
        )
        _LOGGER.warning("Could not schedule authorized classification for %s: %s", doc_id, error)
        return False
    return True


def _try_schedule_authorized_classification(
    doc_id: str, *, reassign: bool = False, actor: str = "system"
) -> bool:
    document = data.get_doc(doc_id)
    if document is None:
        return False
    readiness, detail = _classification_readiness(document)
    if not readiness:
        data.update_agent_classification_status(
            doc_id, classification_status="blocked", detail=detail
        )
        return False
    return _schedule_authorized_classification(
        doc_id,
        legacy_ready=not bool(document.get("ingestion_status")),
        allow_classified=reassign,
        actor=actor,
    )


def schedule_ingested_classification(doc_id: str) -> dict:
    if not _try_schedule_authorized_classification(doc_id):
        raise HTTPException(409, "此公文尚未授權、未通過完整性檢查，或已在處理中。")
    return find(doc_id)


def sweep_pending_classifications() -> int:
    data.block_unapproved_pending_classifications()
    scheduled = 0
    for doc_id in data.pending_authorized_classification_ids():
        if _try_schedule_authorized_classification(doc_id):
            scheduled += 1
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
    reason: str = Field(default="", max_length=2000)


class AIProcessingClearance(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


class AgentAccessDecision(BaseModel):
    doc_ids: list[str] = Field(min_length=1, max_length=100)
    decision: str
    reason: str = Field(default="", max_length=2000)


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
        for unit in data.UNITS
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


def _require_agent_access_manager(request: Request) -> auth.Principal:
    principal = auth.require_permission(request, "documents:classify")
    if "documents:read_all" not in principal.permissions:
        raise HTTPException(403, "Agent 授權佇列需要完整公文讀取權限。")
    return principal


def _agent_authorization_queue(principal: auth.Principal) -> list[dict]:
    documents = auth.visible_documents(principal)
    data.ensure_agent_access_records(documents)
    authorizations = data.get_agent_access_records([document["id"] for document in documents])
    items = []
    for document in documents:
        authorization = authorizations.get(document["id"])
        if not authorization or authorization["decision"] != "pending":
            continue
        ingestion_status = document.get("ingestion_status")
        if ingestion_status == "ready":
            status = "完整性檢查通過，待授權"
        elif ingestion_status:
            status = f"{ingestion_status}，待授權"
        elif document.get("recipient") or document.get("sent_to"):
            status = "既有建議或分派，待確認讀取授權"
        elif document.get("text"):
            status = "既有資料庫公文，待確認讀取授權"
        else:
            status = "既有公文缺少可讀全文，待人工處理"
        items.append({
            "id": document["id"],
            "subject": document.get("subject") or "（無主旨）",
            "source": document.get("source") or "既有資料庫",
            "status": status,
            "ingestion_status": ingestion_status or "",
            "classification_status": authorization["classification_status"],
            "classification_detail": authorization["classification_detail"],
            "has_existing_result": bool(document.get("recipient") or document.get("sent_to")),
        })
    return items


@app.get("/")
def page():
    return FileResponse(
        data.HERE / "index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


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
        "units": list(data.UNITS),
        "docs": documents,
        "groups": assignment_group_counts(documents),
    }


@app.get("/api/model-info")
def model_info(request: Request):
    auth.require_permission(request, "documents:classify")
    return {"model_url": safe_model_endpoint()}


@app.get("/api/agent-authorizations")
def agent_authorizations(request: Request):
    principal = _require_agent_access_manager(request)
    items = _agent_authorization_queue(principal)
    return {"items": items, "pending_count": len(items)}


@app.post("/api/agent-authorizations")
def decide_agent_authorizations(body: AgentAccessDecision, request: Request):
    principal = _require_agent_access_manager(request)
    if body.decision not in {"allow", "deny"}:
        raise HTTPException(400, "decision 必須是 allow 或 deny。")
    if len(body.doc_ids) != len(set(body.doc_ids)):
        raise HTTPException(400, "同一筆批次不可重複包含公文。")
    if len(body.doc_ids) != 1:
        raise HTTPException(400, "Agent 讀取授權必須逐筆決定，每次只能選一份公文。")

    documents = auth.visible_documents(principal)
    by_id = {document["id"]: document for document in documents}
    if any(doc_id not in by_id for doc_id in body.doc_ids):
        raise HTTPException(404, "找不到可授權的公文。")
    data.ensure_agent_access_records(documents)
    legacy_readiness = {
        doc_id: _classification_readiness(by_id[doc_id])[0]
        for doc_id in body.doc_ids
        if not by_id[doc_id].get("ingestion_status")
    }
    try:
        decisions = data.decide_agent_access(
            body.doc_ids,
            decision=body.decision,
            actor=principal.subject,
            reason=body.reason,
            legacy_readiness=legacy_readiness,
        )
    except ValueError as error:
        raise HTTPException(409, str(error)) from error

    if body.decision == "allow":
        for decision in decisions:
            if decision["decision"] == "allowed" and decision["classification_status"] == "pending":
                _try_schedule_authorized_classification(decision["doc_id"])

    latest = data.get_agent_access_records(body.doc_ids)
    return {
        "decisions": [
            {
                "id": doc_id,
                "decision": latest[doc_id]["decision"],
                "classification_status": latest[doc_id]["classification_status"],
                "classification_detail": latest[doc_id]["classification_detail"],
                "changed": decision["changed"],
            }
            for doc_id, decision in zip(body.doc_ids, decisions)
        ],
        "items": _agent_authorization_queue(principal),
    }


@app.get("/api/classification-status")
def classification_status(request: Request):
    principal = auth.require_principal(request)
    documents = auth.visible_documents(principal)
    fields = (
        "id", "recipient", "department", "division", "co_units", "confidence",
        "review_required", "topic", "action", "reason", "evidence",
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
    authorization = data.get_agent_access_records([doc_id]).get(doc_id)
    if not authorization or authorization["decision"] != "allowed":
        raise HTTPException(409, "請先在 Agent 授權頁明確允許此公文。")
    if not _try_schedule_authorized_classification(doc_id):
        raise HTTPException(409, "此公文目前不能初分；請確認完整性、授權及目前處理狀態。")
    return find(doc_id)


@app.post("/api/docs/{doc_id}/reassign")
def reassign_with_agent(doc_id: str, request: Request):
    principal, _ = auth.require_document_read(request, doc_id)
    if "documents:classify" not in principal.permissions:
        raise HTTPException(403, "目前身分沒有執行初分的權限。")
    authorization = data.get_agent_access_records([doc_id]).get(doc_id)
    if not authorization or authorization["decision"] != "allowed":
        raise HTTPException(409, "請先在 Agent 授權頁明確允許此公文。")
    if not _try_schedule_authorized_classification(
        doc_id, reassign=True, actor=principal.subject
    ):
        raise HTTPException(
            409,
            "此公文目前不能重新分配；請確認逐筆授權、完整性及目前處理狀態。",
        )
    return find(doc_id)


@app.post("/api/docs/{doc_id}/classify")
def classify_after_clearance(doc_id: str, body: AIProcessingClearance, request: Request):
    principal, _ = auth.require_document_read(request, doc_id)
    if "documents:classify" not in principal.permissions:
        raise HTTPException(403, "目前身分沒有執行初分的權限。")
    authorization = data.get_agent_access_records([doc_id]).get(doc_id)
    if not authorization or authorization["decision"] != "allowed":
        raise HTTPException(409, "請先在 Agent 授權頁明確允許此公文。")
    if not _try_schedule_authorized_classification(doc_id):
        raise HTTPException(409, "此公文目前不能初分；請確認完整性、授權及目前處理狀態。")
    return find(doc_id)


@app.post("/api/ingest")
def ingest_files(
    request: Request,
    files: list[UploadFile] = File(...),
):
    principal = auth.require_permission(request, "documents:ingest")
    if "documents:read_all" not in principal.permissions:
        raise HTTPException(403, "匯入收文需要完整讀取權限，避免回傳未授權文件資料。")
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
            )
            document = data.get_ingested_document(document["doc_id"])
            if created:
                data.update_ingested_status(
                    document["doc_id"], classification_status="blocked",
                    detail=document["status_detail"] or (
                        "待於 Agent 授權頁逐筆確認；尚未送交 Agent。"
                        if document["ingestion_status"] == "ready"
                        else "文件未通過 OCR／完整性檢查；需人工處理，未送交 Agent。"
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
        and body.person in data.UNITS
    ):
        allowed_doc_ids = {
            document["id"] for document in auth.visible_documents(principal)
            if document["sent_to"] == body.person
        }
    else:
        raise HTTPException(403, "目前身分沒有查詢收文的權限。")
    return agent.ask(body.person, body.question, allowed_doc_ids=allowed_doc_ids)
