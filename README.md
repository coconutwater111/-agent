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

改了程式要重開 `start.bat`。

### 收文匯入（Story 1A）

在「文書組長」畫面可一次選取或拖曳最多 10 個 PDF、DOCX、TXT、PNG、JPEG 或 TIFF 檔案；每檔上限 20 MB、單批上限 50 MB。原始檔保存在 `uploads/`，以 SHA-256 識別及去重；文字擷取、頁面和初分狀態存入 SQLite。OCR/初分不會覆寫原檔。資料庫啟動時只做可重複執行的加欄位遷移與新增表，不會刪除或重建既有資料。

可搜尋收文編號、主旨、發文機關、日期及建議單位，並篩選待處理、Agent 處理中、初分失敗、已有建議、待 OCR、不完整、需人工處理或已傳送項目。收文預設只登錄、不送模型；需具備讀取及初分權限的人員逐批勾選「非密件／非限制資料」後，完整文件才會送交一般 Agent 初分。初分會顯示逐字原文依據、靜態職掌依據及不確定性；只有建議，不代表正式分派。

掃描 PDF/影像的 OCR 需要另行安裝 Tesseract OCR 與繁體中文語言資料（`chi_tra`）；可用 `TESSERACT_CMD` 指定執行檔，及 `TESSERACT_LANG` 覆寫語言（預設 `chi_tra+eng`）。若 OCR 不可用，原檔仍會保存並標示「待 OCR」，不會送去初分。

「掃描／整理多頁」可透過瀏覽器相機逐頁拍攝或加入 JPEG／PNG 影像，在送出前預覽、上下移動、旋轉、裁切或移除頁面，並在瀏覽器本機組成一份 PDF。相機需 HTTPS 或 localhost 並由使用者授權；不支援相機或未授權時可選影像檔。未按匯入或取消時，不會送出暫存頁面；產生的 PDF 是伺服器保存的原始上傳檔，OCR 只讀取它，不會改寫。掃描頁數最多 100 頁，生成 PDF 上限 20 MB。完整性檢查會確認檔案可讀、擷取頁面與文字達到基本門檻，不能代替公文清冊、附件或文號的人工核對。對未通過檢查的文件，具備 review 權限的人員可留下人工檢視或要求補件的理由與稽核紀錄；這不會把文件改標完整、開放初分或取代實際補件。發文機關、文號與日期尚需人工補核。

**登入與授權（provider_later）：**目前沒有設定或啟用學校登入服務。所有公文 API 在沒有 server-configured `AuthenticationProvider` 時 fail-closed；不接受 query、JSON、模型輸出或模擬畫面身分來建立登入。新增 provider 必須先驗證學校 IdP，再回傳 `auth.Principal`（subject、角色、權限、所屬收件身分及文件範圍）；provider 例外、空身分及無權限都不回公文內容。測試以 server-side 測試 provider 注入 Principal，沒有測試登入路徑可供正式請求使用。學校 IdP、角色/職務對照、登出與 session 過期尚待學校確認及 Story 5 後續實作。請勿匯入密件、機敏或有收件範圍限制的公文。

新匯入公文的正式確認、拒絕或改派只有在日後 provider 明確授予 review 權限後才可操作；每次操作需填理由，並將原始建議、最終收件人、操作者與時間寫入追加式覆核紀錄。目前沒有真實 provider，故所有這類請求皆拒絕。不能以畫面上的模擬人員身分代替授權。既有範例資料的送出功能在沒有 provider 時同樣關閉。

單位職掌目前取自 `data.PEOPLE` 靜態設定，沒有生效日期或版本管理；建議會附該設定與原文的逐字依據，但不能代表已核實的現行正式職掌。稽核表記錄收件、人工核准送 AI、初分狀態、完整性檢視及覆核操作；畫面功能不代表目前已有正式登入或角色授權。

請勿刪除 `demo.db` 或 `uploads/` 來「重設」資料。新增狀態與稽核事件採向後相容遷移，既有資料會保留。

## 評分

```powershell
.venv\Scripts\python run_golden.py
```

細節在 `golden/結果.csv`，每題會寫哪裡錯。

## 檔案

| 檔案 | 做什麼 | 可以改嗎 |
| --- | --- | --- |
| `agent.py` | 分派與問答 agent | Gemma 工具選擇與建議 |
| `data.py` | 人員名單、公文、資料庫 | 加法遷移與收文資料 |
| `ingestion.py` | 匯入、雜湊去重、原檔保存與文字/OCR 擷取 | 支援格式與完整性狀態 |
| `app.py`、`index.html` | 網頁後端與畫面 | 匯入、佇列搜尋與檢視 |
| `golden/`、`run_golden.py` | 練習題的答案與評分 | 不要改 |
| `docs.csv`、`get_docs.py` | 公文清單與下載程式 | 不要改 |

LangGraph 會一起裝 LangSmith，它是雲端追蹤服務，預設關閉。不要設定 `LANGSMITH_TRACING`。
