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

在同一台電腦安裝 llama.cpp 後，先啟動模型，再執行 `start.bat`。Windows 使用 `start_gemma.bat`；WSL 從 repository 根目錄執行 `bash ./start_gemma_wsl.sh`。兩個啟動器都設定單一 slot 與 `--slot-save-path`，並先建立 slot 目錄。第一次啟動模型會下載約 7 GB，模型視窗不要關。`start.bat` 會安裝套件、下載公文，然後打開 http://localhost:8000 。

改了程式要重開 `start.bat`。

### llama-server Slot prompt cache

背景初分與公文問答共用一把 process 內鎖，鎖涵蓋整個模型工具流程，不只是單次 HTTP 請求。每次模型任務開始前，若程式追蹤到 slot 狀態未知或自上次 erase 後曾送過模型請求，就先檢查再清除；程式啟動時狀態視為未知。成功 erase 後才標記為乾淨；每次模型任務結束或失敗後都標記為可能含有前一任務的 prompt。llama-server 的 slot 狀態 API 沒有文件化的「cache 是否非空」欄位，因此是否需要清除由這個程式內 dirty 狀態決定，不從不存在的 server 欄位推測。

檢查使用官方 `GET /props?model={MODEL_NAME}` 的 `total_slots`，必須等於 1；再讀 `GET /slots?model={MODEL_NAME}`，必須只回傳一個 slot，`id` 必須等於 `CACHE_SLOT_ID`（預設 0），而 `is_processing` 必須明確為 `false`。只有這些檢查通過才呼叫 `POST /slots/{id_slot}?action=erase`，並以 JSON body `{"model": MODEL_NAME}` 指定 router model；收到回應後驗證 `id_slot` 與 `n_erased`。`/props`、`/slots` 不可讀、回應格式不符、多 slot、slot 忙碌或 erase 失敗時，該任務停止，下一個模型提示不會送出。這些檢查、erase 與整個 Agent 操作都受同一把 process 內鎖保護，避免本程式的分類、問答及背景工作互相競態；目前 `start.bat` 使用 Uvicorn 單一 worker，不可改成多 worker 或同時啟動多個 app instance 共用模型服務。模型服務仍須只供此程式使用。

單一 slot 是必要條件。Windows 的 `start_gemma.bat` 會在使用者的 `%LOCALAPPDATA%\llama-slot-cache` 建立 slot 目錄，並傳入 `--parallel 1 --cache-ram 0 --slot-save-path`；WSL 可從 repository 根目錄執行 `bash ./start_gemma_wsl.sh`，它會以 `umask 077` 建立 `$HOME/.cache/llama-slot-cache`、確認不是 symlink、限制權限為 `700`，再用 `llama serve` 啟動相同模型及 slot 設定。build `525dba565` 的 CLI 會檢查 `--slot-save-path` 必須已是存在的目錄，並自行補上路徑分隔符；因此啟動器會先建立目錄。`POST /slots/{id_slot}` 即使 action 是 `erase`，在未設定此旗標時仍會拒絕；此旗標只啟用 slot action endpoint，本程式不呼叫 save/restore，erase 只清除指定 slot 的記憶體 prompt cache。手動啟動 WSL 時，等效命令為先執行 `install -d -m 700 "$HOME/.cache/llama-slot-cache"`，再執行 `llama serve -hf ggml-org/gemma-4-12B-it-GGUF:Q4_0 -c 4096 --port 8080 --parallel 1 --cache-ram 0 --slot-save-path "$HOME/.cache/llama-slot-cache"`。已運行的模型服務必須停止並以含此旗標的命令重新啟動，新增程式碼或重載 Web app 不會改變其啟動參數；本次修改不會操作或重啟服務。可用唯讀 `GET /props?model=...` 確認 `total_slots` 為 1，並用 `GET /slots?model=...` 確認只有一個 slot 且 `is_processing=false`。`--cache-ram 0` 關閉 server 共用的 RAM prompt cache；不要啟用 `--cache-disk`，因為此流程不清理磁碟 prompt cache。slot cache 目錄可能保存提示內容，請勿設成共用或公開可讀位置。

`MODEL_SERVER_URL` 預設由 `MODEL_URL` 移除結尾 `/v1` 得出；`SLOTS_URL` 預設為 `{MODEL_SERVER_URL}/slots`，`CACHE_URL` 預設為 `{SLOTS_URL}/{CACHE_SLOT_ID}?action=erase`。router mode 的 GET 狀態查詢以 query parameter 指定 `model`；POST erase 則以 JSON body `{"model": MODEL_NAME}` 指定路由模型。自訂端點時可分別設定這些環境變數，且狀態與 erase URL 必須指向同一服務及同一 slot。`agent.clear_cache()` 也會先驗證單 slot 與 idle 狀態，不是公開 Web API。erase 只清指定 slot 的 prompt cache，不會釋放或修復活動請求的 KV capacity。參考與目前服務 build 相符的 [CLI 選項定義](https://github.com/ggml-org/llama.cpp/blob/525dba565/common/arg.cpp#L3802-L3814)、[server API 文件](https://github.com/ggml-org/llama.cpp/blob/525dba565/tools/server/README.md)、[router POST handler](https://github.com/ggml-org/llama.cpp/blob/525dba565/tools/server/server-models.cpp#L2621-L2628) 及 [slot action handler](https://github.com/ggml-org/llama.cpp/blob/525dba565/tools/server/server-context.cpp#L6345-L6367)。

### 收文匯入（Story 1A）

在「文書組長」畫面可一次選取或拖曳最多 10 個 PDF、DOCX、TXT、PNG、JPEG 或 TIFF 檔案；每檔上限 20 MB、單批上限 50 MB。原始檔保存在 `uploads/`，以 SHA-256 識別及去重；文字擷取、頁面和初分狀態存入 SQLite。OCR/初分不會覆寫原檔。資料庫啟動時只做可重複執行的加欄位遷移與新增表，不會刪除或重建既有資料。

可搜尋收文編號、主旨、發文機關、日期及建議單位，並篩選待處理、Agent 處理中、初分失敗、已有建議、待 OCR、不完整、需人工處理或已傳送項目。文書人員可從單位群組查看待確認與已確認數量，再選取該單位的文件清單及單件詳情。所有新上傳及既有未決公文都只登錄、不送模型，集中在獨立的「Agent 授權」頁；舊資料庫的建議／分派紀錄也會列入待確認。具備完整公文讀取及初分權限的人員必須逐筆選擇「允許 Agent 讀取」或「拒絕／機密，不給 Agent」；決策原子寫入並記錄操作人、時間、決定及理由，決策後立即離開待授權清單，且相反決定不能覆蓋。拒絕只封鎖 Agent 讀取，不刪除原始公文。允許即表示人工確認該文件非密件／非限制資料；只有 OCR 與完整性檢查通過後，才會自動排入背景初分並將全文傳送至畫面顯示的 `MODEL_URL`。未授權、待 OCR 或不完整文件不會送出，並留給人工處理。啟動時會復原中斷中的處理狀態，並只掃描已明確允許且符合完整性條件的 pending 文件；原子 claim 防止重複工作。模型失敗保留文件並顯示錯誤，授權人員可重試。初分會顯示逐字原文依據、靜態職掌依據及不確定性；只有建議，不代表正式分派。

已完成初分且仍有逐筆 Agent 讀取授權的文件，可在單件詳情按「重新分配」重新執行 Agent 初分。這只更新該文件的 Agent 建議，不會改動已確認的正式收件單位；新建議會回到待人工覆核狀態。此操作再次檢查授權及完整性，並以原子 claim 避免同一文件重複排程。

### 重設既有初分結果

若要讓既有公文依新名錄重新逐筆授權與初分，先停止 `app.py`／Uvicorn 及背景工作，再從 repository 根目錄執行（將路徑換成確定要處理的資料庫）：

```bash
./.venv/bin/python reset_classifications.py --database /absolute/path/to/demo.db
```

工具會先顯示解析後的資料庫完整路徑、筆數與唯一的新備份路徑，再要求輸入包含該完整路徑的確認文字；不同意或確認不完全相同時不會修改資料。備份以 SQLite backup API 建立並檢查完整性，拒絕覆寫既有備份；之後才套用加欄位／新增表遷移，並在單一交易內完成重設。工具可重複執行，不會重複保存相同快照，也不會呼叫模型。

重設會把舊建議、分派值、分類狀態及 Agent 授權封存於資料庫的 `legacy_classification_snapshots`，清空目前建議與分派欄位，並讓 `docs.csv`、既有收文及結果中的每份公文回到待逐筆授權狀態；`ai_processing_allowed` 會設為 false。既有初分歷史、覆核／稽核事件、帳號與 session、原始檔、上傳紀錄及 OCR 文字保留。頁面會將封存內容標成「僅歷史，不是目前結果」，不會把舊單位值推測映射到新名錄。重設後只有人員逐筆允許且完整性檢查通過的公文才可送交 Agent；拒絕或尚未決定的文件不會送模型。請保護備份與資料庫檔案，兩者都包含公文相關敏感資訊。

初分執行時由 `agent.py` 載入 `unit_directory.py`：模型讀取文件後，以公務事項檢索名錄職掌，程式只接受本次檢索回傳且名錄明列的處室／組別，並驗證單位職掌與公文證據都是逐字摘錄。沒有足夠依據時不提出特定單位；名錄自己標示組名、權責或現行性待確認時，輸出會保留人工覆核提醒。單位名錄取自提供的初分摘要，並非核定分文權責表；部署前仍須由校方確認正式名稱、代碼及現行權責。新帳號、改派和 UI 選項均使用該名錄。程式不會自動遷移既有資料庫內的收件值；不在名錄的歷史值會明確提示為舊值，須人工處理。

實際支援路徑與 OCR、授權及模型失敗分支見 [Story 1A 操作流程](story-1a-flow.md)。

掃描 PDF/影像的 OCR 需要另行安裝 Tesseract OCR 與繁體中文語言資料（`chi_tra`）。在 Ubuntu／WSL 執行 `sudo apt update && sudo apt install tesseract-ocr tesseract-ocr-chi-tra`，再以 `tesseract --list-langs` 確認列出 `chi_tra`；Windows 安裝時也需包含繁體中文 trained data。可用 `TESSERACT_CMD` 指定執行檔，及 `TESSERACT_LANG` 覆寫語言（預設 `chi_tra+eng`）。若 OCR binary 或語言資料不可用，原檔仍會保存並標示「待 OCR」，不會送去初分。

PDF、PNG、JPEG 與 TIFF 收文詳情會逐頁顯示原始頁面影像及對應擷取／OCR 文字；預覽會重新讀取並驗證保存原檔的 SHA-256，且限縮輸出影像尺寸。DOCX 目前顯示文字擷取內容，但不提供 Word 實際分頁影像（其分頁會依 Word 版面引擎而異）；請用「下載原始檔」核對 Word 頁面。

「掃描／整理多頁」可透過瀏覽器相機逐頁拍攝或加入 JPEG／PNG 影像；每頁可預覽、上下移動、旋轉 90 度、裁切或還原／移除，並在本機組成新的衍生 PDF。來源影像不會被改寫；只有按「產生 PDF 並匯入」才上傳衍生 PDF，取消或影像解碼失敗時不會建立收文。相機需 HTTPS 或 localhost 並由使用者授權；不支援相機或未授權時可選影像檔。限制為最多 100 頁、每頁最多 40 百萬像素、整批最多 100 百萬來源像素、單一影像最多 20 MB、生成 PDF 最多 20 MB；超限或無效檔案會顯示錯誤且不加入，已加入但解碼失敗的頁面會保留在編輯器供移除或重試。完整性檢查會確認檔案可讀、擷取頁面與文字達到基本門檻，不能代替公文清冊、附件或文號的人工核對。對未通過檢查的文件，具備 review 權限的人員可留下人工檢視或要求補件的理由與稽核紀錄；這不會把文件改標完整、開放初分或取代實際補件。發文機關、文號與日期尚需人工補核。

**本機帳號登入：**沒有預設帳密、公開註冊或訪客登入。先在本機終端建立第一個管理員；命令會隱藏帳號密碼輸入，只有帳號名稱由終端回顯：

```powershell
.\.venv\Scripts\python manage_accounts.py bootstrap-admin
```

此 bootstrap 僅在尚無管理員時成功，密碼至少 12 個字元並以 Argon2id 雜湊保存。管理員可用 `.\.venv\Scripts\python manage_accounts.py create-account` 互動式建立文書人員或綁定收件人的 teacher 帳號；也可經已登入且具 `accounts:manage` 權限的 `/api/auth/accounts` 管理帳號。帳號資料及 server-side session 由 SQLite additive migration 新增，不會刪除或重建既有資料。登入失敗訊息一致；每個來源 IP 與帳號每 15 分鐘最多 5 次失敗。Session cookie 為 Secure、HttpOnly、SameSite=Strict，8 小時到期；登出會撤銷伺服器端 session。寫入請求需同源登入及 CSRF token。

若要重設既有帳號密碼，請在 WSL 的 repository 根目錄執行 `./.venv/bin/python manage_accounts.py reset-password`（或使用該環境的 Python 執行 `python manage_accounts.py reset-password`）。CLI 會先詢問帳號，再以隱藏輸入要求新密碼及確認；密碼不可放在命令列。成功時會原子更新 Argon2id hash、撤銷該帳號的所有有效 session，並新增不含密碼或 hash 的 `auth_audit_events` 紀錄。帳號不存在時不會詢問密碼或修改資料；若尚未建立第一位管理員，請先執行 `python manage_accounts.py bootstrap-admin`。

角色權限由伺服器從資料庫帳號決定：`admin` 可讀取全部公文、初分、匯入、覆核、對選定收件單位的收文提問及管理帳號；`clerk` 可讀取全部公文、初分、匯入及覆核；`teacher` 只能讀取綁定收件人已收到的公文並對自己的收文提問。teacher 的收件人身分不從請求本文決定。Agent 初分只是建議；確認、改派及非首次的拒絕仍需具 `documents:review` 權限、填寫理由，並寫入追加式覆核紀錄。只有首次拒絕 Agent 初分可不填理由。本機帳號只代表此應用程式的管理員指派，不能代替學校正式身分驗證及角色對照。

單位職掌目前取自 `unit_directory.py`，沒有生效日期或版本管理；`data.PEOPLE` 是該名錄的相容性選項映射，不再維護獨立的職稱清單。名錄原始來源註記與個別疑義一併保留；模型輸出仍只是初分建議，須由具權限人員覆核；首次拒絕 Agent 初分可不填理由，其他確認、拒絕或改派均須留下覆核理由。資料庫中舊帳號綁定及舊收件值不會在啟動時自動改名或刪除；若舊帳號收件值不是現行名錄單位，它仍只會比對原本完全相同的歷史收件值，不能作為新的初分／改派選項。稽核表記錄收件、Agent 讀取授權決定、初分狀態、完整性檢視及覆核操作。

請勿刪除 `demo.db` 或 `uploads/` 來「重設」資料。新增狀態與稽核事件採向後相容遷移，既有資料會保留。

## 評分

```powershell
.venv\Scripts\python run_golden.py
```

細節在 `golden/結果.csv`，每題會寫哪裡錯。
此評分資料集包含舊版練習單位名稱；它未隨本次名錄更新，故分派收件人分數不代表新名錄路由驗證。執行評分仍會連接已設定的 Gemma 模型。

執行離線測試（不呼叫模型）：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

## 檔案

| 檔案 | 做什麼 | 可以改嗎 |
| --- | --- | --- |
| `agent.py` | 分派與問答 agent | Gemma 工具選擇與建議 |
| `unit_directory.py` | 初分候選單位及職掌來源 | 名錄確認後更新 |
| `data.py` | 單位選項、公文、資料庫 | 加法遷移與收文資料 |
| `ingestion.py` | 匯入、雜湊去重、原檔保存與文字/OCR 擷取 | 支援格式與完整性狀態 |
| `app.py`、`index.html` | 網頁後端與畫面 | 匯入、佇列搜尋與檢視 |
| `golden/`、`run_golden.py` | 練習題的答案與評分 | 不要改 |
| `docs.csv`、`get_docs.py` | 公文清單與下載程式 | 不要改 |

LangGraph 會一起裝 LangSmith，它是雲端追蹤服務，預設關閉。不要設定 `LANGSMITH_TRACING`。
