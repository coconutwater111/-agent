"""公文、人員與資料庫。app.py、agent.py、run_golden.py 共用。"""
import csv
import json
import sqlite3
from pathlib import Path

HERE = Path(__file__).parent
DB = HERE / "demo.db"

# 收件人與負責的事。要換人、加人，改這裡就好
PEOPLE = {
    "教學組長": "課程、課業輔導、教師研習、學科與語文競賽、科學展覽",
    "註冊組長": "學籍、成績、獎助學金、學雜費減免、升學",
    "訓育組長": "學生活動、藝文活動、社團、校外教學",
    "生輔組長": "學生安全、交通安全、防詐騙、性別平等、獎懲",
    "人事人員": "教職員差勤、出國、福利、訓練、公務員法規",
    "資訊人員": "資通安全、網路與設備",
}
TOPICS = ["課程教學", "研習會議", "競賽徵稿", "藝文活動", "獎助學金", "校園安全", "性別平等", "人事", "資訊", "其他"]
ACTIONS = ["要辦理", "要轉知", "僅知悉"]


def read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _connect():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("""create table if not exists results (
        doc_id text primary key, recipient text, topic text, action text, reason text, steps text, sent_to text)""")
    return conn


def save(doc_id: str, **values):
    """存 agent 的建議，或存已經傳給誰。"""
    conn = _connect()
    with conn:  # 離開時自動 commit
        conn.execute("insert or ignore into results (doc_id) values (?)", (doc_id,))
        columns = ", ".join(f"{name} = ?" for name in values)  # 欄位名稱只來自程式，不是使用者輸入
        conn.execute(f"update results set {columns} where doc_id = ?", (*values.values(), doc_id))
    conn.close()


def all_docs() -> list[dict]:
    conn = _connect()
    results = {r["doc_id"]: dict(r) for r in conn.execute("select * from results")}
    conn.close()
    empty = dict.fromkeys(["recipient", "topic", "action", "reason", "steps", "sent_to"])
    docs = []
    for row in read_csv(HERE / "docs.csv"):
        doc_id = row["編號"]
        text_file = HERE / "texts" / f"{doc_id}.txt"
        doc = {
            "id": doc_id, "subject": row["主旨"], "issuer": row["發文機關"], "doc_no": row["發文字號"],
            "date": row["發文日期"], "url": row["網址"],
            "text": text_file.read_text(encoding="utf-8") if text_file.exists() else None,
            **empty, **results.get(doc_id, {}),
        }
        doc["steps"] = json.loads(doc["steps"]) if doc["steps"] else []
        docs.append(doc)
    return docs


def get_doc(doc_id: str) -> dict | None:
    return next((d for d in all_docs() if d["id"] == doc_id), None)
