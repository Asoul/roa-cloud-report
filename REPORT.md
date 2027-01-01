# Roa Tower：只回報 token 用量

這頁只供啟用一般回報。HQ 專用測試機直接走 `{{TOWER_URL}}/start` 第 1 節的 `--no-report` 安裝。從 HQ 切回一般模式，先照該節收尾。拿到回報 token 和安裝雜湊後，照下面做。這台若已有 `{{TOWER_URL}}` 發的派工或發版 key，且能寫 `transcript`，保留原 key，只做第 1、3 步。第 2 步會覆寫原 key。要替別台申請時，直接看「另一台雲端機器要回報時」。

## 這是什麼、可以不做

- 這台 `~/.claude/projects` 下的一般對話與子 agent 紀錄（`.jsonl`）會加密送給 Mini，供統計 token 用量和 Tower 等工作時的空轉次數。共用目錄的子 agent 不必另報到。內容是對話原文（訊息、工具呼叫和輸出），不只是數字。用 Mini 的 age 公鑰加密，Tower 只存密文，只有 Mini 的私鑰解得開。不另外上傳 key 檔、環境變數或其他檔案。對話和工具輸出裡的 token 會隨原文送出。HQ 測試串不回報。
- **不領任何工作**：換到的 key 只能寫「對話紀錄」這一種資料，Tower 會拒絕它領任務、讀任何東西、發新的 token。
- 可以不做：這台的對話裡有不該離開這台的東西，或你的規則不准上傳對話紀錄，就不做，跟人說一聲。`{{TOWER_URL}}/install.sh`、`{{TOWER_URL}}/report.py` 可以先讀。下面的安裝、報到和立刻送一次都用來啟用一般回報。HQ 專用測試機跳過這些步驟。已啟用回報的機器要切到 HQ 或停用回報，照 `{{TOWER_URL}}/start` 第 1 節「install.sh 會裝的 hook（可以不裝）」的停報順序（[公開版停報順序](https://github.com/Asoul/roa-cloud-report/blob/main/START.md#installsh-會裝的-hook可以不裝)）。

## 1. 安裝（一次）

這一步在有 Claude Code 的環境安裝一般回報 hook（HQ 專用測試機跳過，見上一節）。核對雜湊、不合或連不到網址時的處理、依賴、runner 清單、安裝鎖和換檔順序都照 `{{TOWER_URL}}/start` 第 1 節（[公開版](https://github.com/Asoul/roa-cloud-report/blob/main/START.md#1-安裝一次)），安裝輸出的最後一行是「裝好了」才繼續。

```sh
curl -fsSL {{TOWER_URL}}/install.sh -o ~/roa-install.sh &&
python3 -c 'import hashlib,sys; h=hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest(); sys.exit(0 if h==sys.argv[2] else f"SHA-256 不合：{h}")' ~/roa-install.sh <那句話給的 SHA-256> &&
sh ~/roa-install.sh {{TOWER_URL}}
```

一次性雲端 Mac 沒設 `TOWER_JOB_USER` 時，即使只回報，也會執行 `tower.py job-user`，嘗試建立任務帳號並設定該帳號的 Git 信任目錄。

## 2. 報到（一次）

執行 `python3 ~/.roa-tower/tower.py enroll - --url {{TOWER_URL}}`，從工具的私用 stdin 傳入回報 token。在終端機可省略 `-`，等隱藏提示出現再貼入。不要把 token 寫進指令列。

- 印「報到成功」、類型是 `[]`（不領工作）就對了。key 存在 `~/.roa-tower/key`（權限 600）。**不要印出、複製或貼到任何地方**，也不要寫進 commit、檔案或回覆。
- 報到失敗就向發送者或主串重拿一句。不要重試同一張，第一次若已換到 key，重用一次性 token 會撤掉它。

## 3. 立刻送一次

一般回報用 `python3 ~/.claude/cloud-inbox/report.py send` 送出，再用 `python3 ~/.claude/cloud-inbox/report.py status | tail -3` 看最近三行。回報目錄在 `CLOUD_INBOX_HOME` 未設或空字串時是 `~/.claude/cloud-inbox`，否則是它指定的目錄。`send`、`retry` 和 `status` 都用這個目錄的進度（`state.json`）、紀錄（`report.log`）和改帶報到 key 的驗證狀態（`auth`）。網址先取 `CLOUD_INBOX_URL`，沒設才讀該目錄的 `url`。自訂目錄時，兩道指令的程式路徑都換成 `"$CLOUD_INBOX_HOME/report.py"`。每次照第 1 步安裝後，從預設安裝位置複製新版 `report.py` 和 `tower_security.py` 到該目錄，確認網址指向同一站，保留原 `state.json` 接續進度。跨工作目錄執行時，用相同的絕對路徑設定，讓手動傳送、hook 和背景 `loop` 共用進度。沒有進度時從頭送，之後只送新增的。`send` 結束碼 0 可能是已送達、沒有新增資料，或前一次還在送而略過，以紀錄裡的 `sent …`（該包送達）為準。若看到 `HTTP 429`，是暫存滿了、等 Mini 收，`report.py retry` 會在背景每 10 到 15 分鐘接著送，最多 72 小時，不用留在這裡等。其他 `upload 失敗` 就回報那一行（不含 key）。送達或已排定補送時，說明回報已裝好和傳送狀態，回到原本的工作，**不用執行 `tower.py run`**。

## 另一台雲端機器要回報時

- **能領任務且能寫 `transcript` 的主串**等尚未回報的機器準備好，再執行 `python3 ~/.roa-tower/tower.py report-token`。成功時把最後一行原封不動交給那台，新開的放進第一句話。一張一台，預設 10 分鐘（`--ttl` 可指定 30 到 1800 秒），Tower 自訂每帳號每 UTC 日最多 60 張。主串的報到 key 剩 6 天內會嘗試續期，仍剩不到一天會收到 `key_expiring`。舊版主串缺少指令時，用 Mini 給的新雜湊照第 1 步更新，最後一行用 `sh ~/roa-install.sh {{TOWER_URL}} --no-report`，略過回報 hook 安裝，其餘照[第 1 步](#1-安裝一次)（含一次性雲端 Mac 的任務帳號設定）。若 Worker 回的是派工 token，指令會失敗且不顯示 token，待該站更新後再申請。
- **只回報的機器**不能發 token。第 2 步顯示「這張 token 用完了」就不要轉，請主串替其他機器申請。只有 Mini 發的多次 token 可以轉貼原句（最長 2 小時，合計最多 30 次）。「還能給 N 台用」是報到當時所有機器合計剩下的次數，每台各換一把 key。

## 這樣安全嗎（照實說）

- 你讀得到這台儲存的回報 key。Mini 發的回報 token 預設換到 30 天的 key，主串申請的最長 7 天，且不能超過申請當時主串 key 的效期。以報到印出的到期時間為準。Mini 可以單獨撤銷，撤主串也會連帶撤銷。回報 hook 不會續期，過期後要再申請、報到。Tower 記錄報到的機器、來源和申請者，Mini 定期讀取。過期或用滿後再報到會被拒絕並告警。
