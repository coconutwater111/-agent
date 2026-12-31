"""下載 docs.csv 裡的公文並取出文字：python get_docs.py

PDF 存在 pdf/，文字存在 texts/。可以重跑，已完成的會跳過。
"""
import ssl
import time
import urllib.request

import pdfplumber

from data import HERE, read_csv


def download(url: str) -> bytes:
    # 新版 Python 對憑證格式較嚴格，部分學校網站會被擋。這裡只放寬格式，仍會驗證憑證與網域
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30, context=ctx) as res:
        content = res.read()
    if b"%PDF" not in content[:1024]:
        raise ValueError("網站回傳的不是 PDF")
    return content


def main():
    for folder in ("pdf", "texts"):
        (HERE / folder).mkdir(exist_ok=True)
    docs, missing = read_csv(HERE / "docs.csv"), []
    for doc in docs:
        doc_id = doc["編號"]
        pdf, txt = HERE / "pdf" / f"{doc_id}.pdf", HERE / "texts" / f"{doc_id}.txt"
        if txt.exists():
            continue
        try:
            if not pdf.exists():
                pdf.write_bytes(download(doc["網址"]))
                time.sleep(1)  # 不要連續打學校網站
            with pdfplumber.open(pdf) as p:
                text = "\n".join(page.extract_text() or "" for page in p.pages)
            if len(text.strip()) < 50:
                raise ValueError("取不到文字，可能是掃描檔")
            txt.write_text(text, encoding="utf-8")
            print(doc_id, "完成", doc["主旨"])
        except Exception as e:
            missing.append(doc_id)
            print(doc_id, "失敗：", e)
    print(f"{len(docs) - len(missing)}/{len(docs)} 份有全文")
    if missing:
        print("用瀏覽器打開 docs.csv 裡的網址，存成 pdf/編號.pdf，再跑一次：", "、".join(missing))


if __name__ == "__main__":
    main()
