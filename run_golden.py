"""用標準答案測 agent。要先啟動 Gemma，並跑過 get_docs.py。

  python run_golden.py          全部
  python run_golden.py 分派      只測分派
  python run_golden.py 問答      只測問答

每一題的細節存在 golden/結果.csv。不會動到 demo.db。
"""
import csv
import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path

import httpx

import agent
import data

GOLDEN = data.HERE / "golden"
GROUPS = {"A": "練習題", "B": "沒看過的題目"}


def attempt(function, args: tuple, fields: list[str]) -> tuple[dict, str]:
    """執行 agent。一題失敗或格式不對，只算那一題錯，不影響其他題。"""
    try:
        got = function(*args)
    except Exception as e:
        return {}, str(e) if isinstance(e, agent.AgentError) else f"程式錯誤 {type(e).__name__}：{e}"
    missing = [f for f in fields if not isinstance(got, dict) or f not in got]
    return ({}, f"回傳少了 {'、'.join(missing)}") if missing else (got, "")


def contains(answer: str, expected: str) -> bool:
    """答案有沒有寫到重點。；是都要有，| 是其中一個就好，10-15 代表 10 月 15 日。"""
    text = re.sub(r"[\s,]", "", unicodedata.normalize("NFKC", answer))

    def hit(word):
        if m := re.fullmatch(r"(\d+)-(\d+)", word):
            return re.search(rf"(?<!\d)0?{m[1]}[月/\-.]0?{m[2]}(?!\d)", text)
        if word.isdigit():
            return re.search(rf"(?<!\d){word}(?!\d)", text)
        return word in text

    return all(any(hit(word) for word in part.split("|")) for part in expected.split("；"))


def test_assign(docs: dict) -> list[dict]:
    rows = []
    for g in data.read_csv(GOLDEN / "分派答案.csv"):
        row = {"題目": f"{g['編號']} {g['主旨']}", "分組": g["分組"]}
        if not docs[g["編號"]]["text"]:
            print(f"略過  {row['題目']}：沒有全文")
            continue
        got, error = attempt(agent.assign, (g["編號"],), ["recipient", "topic", "action", "reason"])
        wrong = []
        for name, key in (("收件人", "recipient"), ("主題", "topic"), ("處理動作", "action")):
            row[name] = got.get(key) in [g[name], *g[f"{name}也可以"].split("；")]
            if not row[name]:
                wrong.append(f"{name}：agent 說{got.get(key)}，答案是{g[name]}")
        if error:
            wrong = [error]
        row.update(結果="對" if not wrong else "錯", 哪裡錯="；".join(wrong),
                   agent理由=got.get("reason", ""), 標準理由=g["理由"])
        show(row)
        rows.append(row)
    return rows


def test_ask(docs: dict) -> list[dict]:
    # 照標準答案把公文傳好，問答的分數才不會受分派影響
    for g in data.read_csv(GOLDEN / "分派答案.csv"):
        data.save(g["編號"], sent_to=g["收件人"])
    rows = []
    for g in data.read_csv(GOLDEN / "問答答案.csv"):
        row = {"題目": f"{g['題號']} {g['提問的人']}：{g['問題']}", "分組": g["分組"]}
        sources = [s for s in g["出處"].split("；") if s]
        if any(not docs[s]["text"] for s in sources):
            print(f"略過  {row['題目']}：沒有全文")
            continue
        got, error = attempt(agent.ask, (g["提問的人"], g["問題"]), ["answer", "found", "sources"])
        wrong = []
        if error:
            wrong.append(error)
        elif got["found"] is not (g["找得到答案"] == "有"):
            wrong.append("應該找得到" if g["找得到答案"] == "有" else "應該說找不到")
        elif got["found"]:
            if not contains(got["answer"], g["答案要出現"]):
                wrong.append(f"答案沒寫到 {g['答案要出現']}")
            if not set(sources) <= set(got["sources"]):
                wrong.append(f"出處要有 {g['出處']}，agent 給 {'、'.join(got['sources'])}")
        row.update(結果="對" if not wrong else "錯", 哪裡錯="；".join(wrong),
                   agent回答=got.get("answer", ""), 依據=g["依據"])
        show(row)
        rows.append(row)
    return rows


def show(row: dict):
    print(f"{row['結果']}  {row['題目']}" + (f"\n    {row['哪裡錯']}" if row["哪裡錯"] else ""))


def score(rows: list, name: str) -> str:
    good = sum(1 for r in rows if r[name] is True or r[name] == "對")
    return f"{good}/{len(rows)}"


def by_group(title: str, rows: list, names: list[str]) -> list[str]:
    lines = []
    for group, note in GROUPS.items():
        if part := [r for r in rows if r["分組"] == group]:
            lines.append(f"{title}（{note}）" + "  ".join(f"{n} {score(part, n)}" for n in names))
    return lines


def main(which: str):
    rows, summary = [], []
    with tempfile.TemporaryDirectory() as folder:
        data.DB = Path(folder) / "golden.db"  # 用暫時的資料庫，不影響畫面上的資料
        docs = {d["id"]: d for d in data.all_docs()}
        if which in ("", "分派"):
            result = test_assign(docs)
            rows += result
            summary += by_group("分派", result, ["收件人", "主題", "處理動作"])
        if which in ("", "問答"):
            result = test_ask(docs)
            rows += result
            summary += by_group("問答", result, ["結果"])
    fields = ["題目", "結果", "哪裡錯", "agent理由", "標準理由", "agent回答", "依據"]
    with open(GOLDEN / "結果.csv", "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print("\n" + "\n".join(summary) + "\n\n細節在 golden/結果.csv")


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else ""
    if which not in ("", "分派", "問答"):
        raise SystemExit(__doc__)
    url = os.getenv("MODEL_URL", "http://localhost:8080/v1")
    try:
        httpx.get(f"{url}/models", timeout=10).raise_for_status()
    except httpx.HTTPError as e:
        raise SystemExit(f"連不到 Gemma（{url}），請先啟動 llama-server：{e}")
    main(which)
