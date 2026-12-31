# 公文 agent

畫面、資料庫、公文下載和評分都做好了。你要完成的是 `agent.py`，先讀 `任務書.md`。

## 怎麼跑

需要 Python 3.11 以上。模型可以跑在本機，也可以跑在另一台電腦；只有跑模型的電腦需要安裝 llama.cpp。

### 模型跑在另一台電腦

1. 在跑模型的電腦安裝 llama.cpp（只需一次）：在 PowerShell 執行 `winget install llama.cpp`。
2. 在那台電腦執行 `start_gemma.bat`。它會下載並啟動 `ggml-org/gemma-4-12B-it-GGUF:Q4_0`，使用 4096 token context、監聽 8080 埠；保持視窗開啟。
3. 確認兩台電腦在可互通的網路上，並允許模型電腦的防火牆接收 TCP 8080。用模型電腦的區域網路 IPv4 位址取代下方範例的 `192.168.1.25`。
4. 在這台跑網頁的電腦開啟命令提示字元（cmd），設定模型伺服器網址，再從同一個視窗啟動 `start.bat`：

   ```bat
   set "MODEL_URL=http://192.168.1.25:8080/v1"
   start.bat
   ```

`MODEL_URL` 必須指向模型電腦的位址，不能填 `localhost`；`localhost` 代表目前這台電腦。程式預設使用 `http://localhost:8080/v1`，同一台電腦同時跑模型和網頁時不用設定。`MODEL_NAME` 預設為 `ggml-org/gemma-4-12B-it-GGUF:Q4_0`（與 `start_gemma.bat` 啟動的模型 ID 相同），也可用環境變數覆寫。

### 模型跑在本機

在同一台電腦安裝 llama.cpp 後，先執行 `start_gemma.bat`，再執行 `start.bat`。第一次啟動模型會下載約 7 GB，模型視窗不要關。`start.bat` 會安裝套件、下載公文，然後打開 http://localhost:8000 。

目前按「Agent 分派」會顯示「分派 agent 還沒寫」，這是正常的。

改了程式要重開 `start.bat`。想清空資料，關掉程式後刪掉 `demo.db`。

## 評分

```powershell
.venv\Scripts\python run_golden.py
```

細節在 `golden/結果.csv`，每題會寫哪裡錯。

## 檔案

| 檔案 | 做什麼 | 可以改嗎 |
| --- | --- | --- |
| `agent.py` | 兩個 agent | **你寫這個**，要拆成多個檔案也可以 |
| `data.py` | 人員名單、公文、資料庫 | 不要改 |
| `app.py`、`index.html` | 網頁後端與畫面 | 想改先說 |
| `golden/`、`run_golden.py` | 練習題的答案與評分 | 不要改 |
| `docs.csv`、`get_docs.py` | 公文清單與下載程式 | 不要改 |

LangGraph 會一起裝 LangSmith，它是雲端追蹤服務，預設關閉。不要設定 `LANGSMITH_TRACING`。
