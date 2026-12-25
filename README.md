# roa-cloud-report

Claude Code 雲端 session 的用量回報：把這台 VM 上 `~/.claude/projects` 的 transcript 新增部分加密後送到收件匣。只送加密過的內容，收件匣看不到明文；沒有寫入 key 的請求會被拒絕。

## 給雲端 session 裡的 Claude

環境設好的話，每一輪結束時 Stop hook 會在背景自動送，你不用做什麼。被要求確認或手動回報時：

1. 看有沒有裝：`test -f ~/.claude/cloud-inbox/report.py && test -f ~/.claude/cloud-inbox/url && echo 已裝`。沒裝代表這個環境的 setup script 還沒設，跟使用者說一聲就好，不要自己找網址或 key。
2. 看狀態：`python3 ~/.claude/cloud-inbox/report.py status`（每個檔送到哪個 offset、最近的紀錄，`hook Stop` 代表 hook 有跑、`sent` 代表送成功）。
3. 手動送一次（hook 沒跑、或收尾前想確定送出）：`python3 ~/.claude/cloud-inbox/report.py send`，結束碼 0 是送完了；不是 0 就看 `status` 最後幾行的錯誤，照實回報。
4. 不要印出、猜測或要求任何 key；key 由環境的 network secret 在 proxy 補上，VM 裡本來就看不到。

## 環境設定（擁有者在 claude.ai 的雲端環境設定頁）

- **Network secret**：網站填收件匣的網域；Header name `X-Inbox-Key`，Prefix 清空；Value 是這個帳號的寫入 key。
- **Setup script**：

  ```sh
  curl -fsSL <收件匣網址>/install.sh | sh -s -- <收件匣網址>
  ```

  installer 和 `report.py` 都由收件匣發（內容和這裡的檔案相同，部署收件匣時打包進去），不從這個 repo 下載，所以這個 repo 被改也不會影響已設好的環境；這裡只放說明和原始碼。installer 用 apt 裝 `age`、從收件匣下載 `report.py` 到 `~/.claude/cloud-inbox/`、記下網址，並把 Stop／SessionEnd hook 寫進 `~/.claude/settings.json`。任何一步失敗都只印訊息、照樣結束碼 0，不會讓 session 開不起來。

## 回報格式

`POST <收件匣網址>/v1/upload/transcript`，body 是 [age](https://age-encryption.org) 密文（X25519，收件人是 `report.py` 的 `PUBLIC_KEY`）。明文 gzip 過，內容是一行 `ROA-CLOUD-INBOX 1`、一行 JSON header（`host`、`sent_at`、`entries`：每段的 `path`、`offset`、`length`、`sha256`），後面接各段原始位元組。只送完整的行；收件匣回 201 才記下 offset，失敗下次從原處重送。收件匣依寫入 key 決定能寫哪些類型、每天能送多少；超量回 429，下一輪或隔天自動補送。
