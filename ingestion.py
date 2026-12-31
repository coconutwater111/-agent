"""Safe file ingestion and text extraction for incoming school documents."""
import hashlib
import io
import os
import shutil
import zipfile
from pathlib import Path

import pdfplumber

import data

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_BATCH_FILES = 10
MAX_BATCH_BYTES = 50 * 1024 * 1024
MAX_PDF_PAGES = 300
MIN_TEXT_CHARACTERS = 50
SUPPORTED_TYPES = {".pdf", ".docx", ".txt", ".png", ".jpg", ".jpeg", ".tif", ".tiff"}


def _safe_filename(filename: str) -> str:
    normalized = (filename or "").replace("\\", "/").split("/")[-1]
    normalized = "".join(char for char in normalized if char.isprintable()).strip()
    if not normalized or len(normalized) > 255:
        raise ValueError("檔名不可空白或超過 255 個字元")
    if Path(normalized).suffix.lower() not in SUPPORTED_TYPES:
        raise ValueError(f"不支援此檔案格式：{Path(normalized).suffix or '無副檔名'}")
    return normalized


def _ocr_available() -> bool:
    command = os.getenv("TESSERACT_CMD")
    return Path(command).is_file() if command else bool(shutil.which("tesseract"))


def _ocr_image(image):
    import pytesseract

    command = os.getenv("TESSERACT_CMD")
    if command:
        pytesseract.pytesseract.tesseract_cmd = command
    return pytesseract.image_to_string(image, lang=os.getenv("TESSERACT_LANG", "chi_tra+eng"))


def _extract_pdf(content: bytes) -> tuple[list[str], str]:
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        if not pdf.pages:
            return [], "PDF 沒有任何頁面"
        if len(pdf.pages) > MAX_PDF_PAGES:
            return [], f"頁數超過上限 {MAX_PDF_PAGES}，請拆分後再匯入"
        page_texts = [(page.extract_text() or "").strip() for page in pdf.pages]
        if not any(len(text) < 20 for text in page_texts):
            return page_texts, ""
        if not _ocr_available():
            return page_texts, "部分頁面沒有可擷取文字；尚未安裝 Tesseract OCR，已保留原始 PDF 並標示待 OCR"
        try:
            import pypdfium2 as pdfium

            rendered = pdfium.PdfDocument(content)
            try:
                for index, text in enumerate(page_texts):
                    if len(text) >= 20:
                        continue
                    page = rendered[index]
                    bitmap = page.render(scale=2)
                    image = bitmap.to_pil()
                    try:
                        page_texts[index] = _ocr_image(image).strip()
                    finally:
                        image.close()
                        bitmap.close()
                        page.close()
            finally:
                rendered.close()
        except Exception as error:
            return page_texts, f"OCR 失敗，原始 PDF 已保留：{error}"
        return page_texts, ""


def _extract_docx(content: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = archive.infolist()
        if len(members) > 2000 or sum(item.file_size for item in members) > 50 * 1024 * 1024:
            raise ValueError("DOCX 解壓後大小或檔案數超過安全上限")
        if archive.testzip() is not None:
            raise ValueError("DOCX 內部資料損毀")
    from docx import Document

    document = Document(io.BytesIO(content))
    lines = [paragraph.text.strip() for paragraph in document.paragraphs if paragraph.text.strip()]
    for table in document.tables:
        for row in table.rows:
            lines.append("｜".join(cell.text.strip() for cell in row.cells))
    return ["\n".join(lines)]


def _extract_image(content: bytes) -> tuple[list[str], str]:
    page_texts = []
    try:
        from PIL import Image

        with Image.open(io.BytesIO(content)) as image:
            if image.width * image.height > 40_000_000:
                return [""], "影像解析度超過安全上限"
            page_count = getattr(image, "n_frames", 1)
            if page_count > MAX_PDF_PAGES:
                return [], f"頁數超過上限 {MAX_PDF_PAGES}，請拆分後再匯入"
            if image.width * image.height * page_count > 100_000_000:
                return [""] * page_count, "影像總解析度超過安全上限"
            if not _ocr_available():
                return [""] * page_count, "尚未安裝 Tesseract OCR，已保留原始影像並標示待 OCR"
            page_texts = [""] * page_count
            for index in range(page_count):
                image.seek(index)
                frame = image.convert("RGB")
                try:
                    page_texts[index] = _ocr_image(frame).strip()
                finally:
                    frame.close()
            return page_texts, ""
    except Exception as error:
        return page_texts or [""], f"影像 OCR 失敗，原始影像已保留：{error}"


def _extract(filename: str, content: bytes) -> tuple[list[str], str]:
    extension = Path(filename).suffix.lower()
    if extension == ".pdf":
        return _extract_pdf(content)
    if extension == ".docx":
        try:
            return _extract_docx(content), ""
        except Exception as error:
            return [""], f"DOCX 讀取失敗，原始檔已保留：{error}"
    if extension == ".txt":
        try:
            text = content.decode("utf-8-sig")
            return text.split("\f"), ""
        except UnicodeDecodeError:
            return [""], "TXT 不是有效的 UTF-8 文字，原始檔已保留"
    return _extract_image(content)


def _store_original(sha256: str, filename: str, content: bytes) -> str:
    data.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    extension = Path(filename).suffix.lower()
    stored_name = f"{sha256}{extension}"
    target = data.UPLOAD_DIR / stored_name
    if target.exists():
        if target.resolve().parent != data.UPLOAD_DIR.resolve() or hashlib.sha256(target.read_bytes()).hexdigest() != sha256:
            raise ValueError("既有原始檔路徑內容不符，為避免覆寫已停止匯入")
        return stored_name
    created = False
    try:
        with target.open("xb") as original:
            created = True
            original.write(content)
    except FileExistsError:
        if (target.resolve().parent != data.UPLOAD_DIR.resolve()
                or hashlib.sha256(target.read_bytes()).hexdigest() != sha256):
            raise ValueError("原始檔儲存發生內容衝突，未覆寫既有檔案")
    except OSError:
        if created:
            target.unlink(missing_ok=True)
        raise
    return stored_name


def prepare_document(
    filename: str, content: bytes, *, ai_processing_allowed: bool = False, clearance_actor: str = ""
) -> dict:
    """Validate, persist an immutable original, and prepare page-preserving extracted text."""
    filename = _safe_filename(filename)
    if not content:
        raise ValueError("檔案是空的")
    if len(content) > MAX_FILE_BYTES:
        raise ValueError(f"單一檔案不可超過 {MAX_FILE_BYTES // (1024 * 1024)} MB")

    sha256 = hashlib.sha256(content).hexdigest()
    doc_id = f"IN{sha256}"
    extension = Path(filename).suffix.lower()
    stored_path = _store_original(sha256, filename, content)
    error = ""
    if extension == ".pdf" and b"%PDF" not in content[:1024]:
        page_texts, error = [""], "副檔名是 PDF，但檔案標頭不正確"
    elif extension in {".png", ".jpg", ".jpeg", ".tif", ".tiff"}:
        signatures = {
            ".png": content.startswith(b"\x89PNG\r\n\x1a\n"),
            ".jpg": content.startswith(b"\xff\xd8\xff"),
            ".jpeg": content.startswith(b"\xff\xd8\xff"),
            ".tif": content.startswith((b"II*\x00", b"MM\x00*")),
            ".tiff": content.startswith((b"II*\x00", b"MM\x00*")),
        }
        page_texts, error = _extract(filename, content) if signatures[extension] else ([""], "影像檔標頭與副檔名不符")
    elif extension == ".docx" and not content.startswith(b"PK"):
        page_texts, error = [""], "副檔名是 DOCX，但檔案不是有效的 Office 封裝"
    else:
        try:
            page_texts, error = _extract(filename, content)
        except Exception as extraction_error:
            page_texts, error = [""], f"檔案讀取失敗，原始檔已保留：{extraction_error}"

    if len(page_texts) > MAX_PDF_PAGES:
        page_texts, error = [], f"頁數超過上限 {MAX_PDF_PAGES}"
    combined_text = "\n\n".join(f"第 {index} 頁\n{text}" for index, text in enumerate(page_texts, 1))
    all_pages_have_text = bool(page_texts) and all(text.strip() for text in page_texts)
    enough_text = len("".join(page_texts).strip()) >= MIN_TEXT_CHARACTERS
    if error and ("Tesseract" in error or "OCR 失敗" in error):
        status = "needs_ocr"
    elif not all_pages_have_text or not enough_text or error:
        status = "incomplete"
        if not error:
            error = "頁面文字不足或有空白頁，請人工檢查原始檔"
    else:
        status = "ready"

    return {
        "doc_id": doc_id,
        "sha256": sha256,
        "original_filename": filename,
        "stored_path": stored_path,
        "file_type": extension.lstrip("."),
        "subject": Path(filename).stem,
        "issuer": "待確認",
        "doc_no": "",
        "date": "",
        "source": "browser_upload",
        "ai_processing_allowed": ai_processing_allowed,
        "clearance_actor": clearance_actor,
        "page_count": len(page_texts),
        "page_texts": page_texts,
        "text": combined_text,
        "ingestion_status": status,
        "status_detail": error,
    }


def ingest(
    filename: str, content: bytes, *, ai_processing_allowed: bool = False, clearance_actor: str = ""
) -> tuple[dict, bool]:
    return data.register_ingested_document(prepare_document(
        filename, content, ai_processing_allowed=ai_processing_allowed, clearance_actor=clearance_actor
    ))
