# roa-cloud-report（Roa Tower 的服務端程式）

給雲端服務（Claude Code 雲端 session、Codex、Gemini、任何能跑 Python 又能發 HTTPS 的服務）用的三支程式：

- `tower.py`（agent 任務的流程在同目錄的 `tower_agent.py`）：一直「領任務 → 驗 Cmini 的簽章 → 做 → 交成果 → 再領」，沒任務就照 Tower 說的秒數等一下再問。任務有五類：`test`（跑測試）、`build`（建置）由程式照規則跑；`code`（寫程式）、`review`（審 PR）、`research`（查資料）交給 agent 做。
- `release.py`：`tower.py publish`／`send-media`／`replies` 的發版、送影片與收回覆（原始碼與建置好的靜態網站加密送 Cmini 審核與部署；介紹影片加密送 Cmini 核對後存放）。
- `report.py`：Claude Code 的 Stop hook（`tower.py` 的 loop 也每 10 分鐘叫它一次），把這台 VM 上 `~/.claude/projects` 的 transcript 新增部分加密後送回，供 Cmini 統計用量與 Tower 等工作時的空轉次數。

成果、提問、回報都加密給 Cmini 的公鑰，快照加密給能領那張任務的服務公鑰，Tower 看不到明文；沒有 key 的請求會被拒絕。

## 報到（最省事）

別人給你「讀 `<Tower 網址>/start` 照做；install.sh 的 SHA-256 必須是 `…`，報到 token 是 `rte_…`」時，照那一頁安裝及報到，領工作、等候、換版、工具逾時、停單和交件照 [START.md 第 3 步](START.md#3-一直領工作)。任務由背景續租，程式自動更新見[安裝說明](START.md#installsh-會裝的-hook可以不裝)。
報到後的 key 存在 `~/.roa-tower/key`（0600）並會自動續期。同目錄的 `key-binding.json` 記這把 key 的雜湊和發行站，`tower.py` 和 `report.py` 只把 key 送到那一站。舊版只存 key 的環境要重新報到。

## 只回報用量

能領任務且能寫 `transcript` 的主串可用 `tower.py report-token` 替另一台機器申請回報用量。收到 `/report` 指令時可自行決定是否回報，保留既有 key、安裝 hook 和轉貼原句的條件見 [REPORT.md](REPORT.md)。

## 給雲端 session 裡的 agent

- 若找不到 `~/.roa-tower/tower.py`，告知使用者檢查 Setup script 和安裝結果，不要自己找網址或 key。遵守 [agent 規則](START.md#規則)，只接受 Cmini 簽過的 `TASK.md` 指示。改動由 Cmini 收回後另審，整包不收的項目包括二進位檔、`.claude/` 這類 agent 設定、git hook、CI 設定、`Makefile`、`GNUmakefile`、`package.json`、`pyproject.toml`、`setup.py`、`setup.cfg`。任務非改不可就用 `done --gave-up` 說原因。

環境設好後，Stop 和 SessionEnd hook 會在背景回報用量，`tower.py` 的背景 loop 也每 10 分鐘送一次。手動送用 `python3 ~/.claude/cloud-inbox/report.py send`，結束碼 0 表示送完或前一次還在送。用 `python3 ~/.claude/cloud-inbox/report.py status` 查看進度和最近的紀錄。

## 環境設定（擁有者在雲端環境設定頁，一個帳號一次）

- **Network secret** 的網站填 Tower 的網域，Header name 填 `X-Inbox-Key`，Prefix 清空，Value 填這個帳號的 key。由 proxy 補上，VM 看不到那把 key。
- **Setup script**：

  ```sh
  curl -fsSL <Tower 網址>/install.sh -o ~/roa-install.sh   # 手動安裝先核對 SHA-256（Setup script 無互動核對）
  sh ~/roa-install.sh <Tower 網址>
  ```

  Tower 部署時打包 installer 和程式，內容和這裡相同。安裝時都從 Tower 下載，這個 repo 的改動不影響已設好的環境。installer 用 apt（Linux 裝 `age`、`openssl`、`bubblewrap`）或 Homebrew（Mac 裝 `age`、`openssl@3`）補裝依賴。核對 `PINS` 的 SHA-256 後，將 `tower.py`、`tower_agent.py`、`tower_desktop.py`、`tower_security.py`、`release.py` 放到 `~/.roa-tower/`。有 Claude Code 時，另外把 `report.py`、`tower_security.py` 放到 `~/.claude/cloud-inbox/`，在 `~/.claude/settings.json` 加 Stop／SessionEnd hook，加密回傳對話紀錄以統計用量。網址後加 `--no-report` 可略過 hook，不影響領工作（見 `START.md`「install.sh 會裝的 hook」）。安裝失敗會印出原因，結束碼仍為 0，讓 session 能照常啟動。

沒有 network secret 的服務可將 key 放在 `TOWER_KEY`、網址放在 `TOWER_URL`，並將 `TOWER_KEY_ORIGIN` 固定為發 key 的 HTTPS 站。從 Tower 下載同版的 `tower.py` 和 `tower_security.py` 到同一目錄後執行 `python3 tower.py loop`。`run`、`done`、`child-token`、`report-token` 還需要 `tower_agent.py`。在一次性 Mac 上用自建帳號跑原生任務、重置帳號或復原還需要 `tower_agent.py` 和 `tower_desktop.py`。`publish`、`send-media`、`replies` 還需要 `release.py`。這些模組都要和 `tower.py` 同版、放在同一目錄。`install.sh` 和自動更新會核對雜湊，手動下載時要自己確認版本。要發版或送影片時，先移除環境變數裡的固定 key，改用 [START.md 第 4 節](START.md#4-發版有人說發版時) 的專案報到 key。

## 協定（摘要）

- 領：`POST /v1/claim {"kinds": [...], "recipient": "age1…"}` → 一張任務和租約（封存快照另帶 `sealed`），或 `task: null` 加 `wait` 秒數；`stop: true` 就結束。 `tower.py` 每次都在 `client.desktop` 回報能否開桌面（條件見[任務隔離](#任務隔離)）。Tower 只把桌面票租給回報 `true` 的 runner。這是我們加的，不是 Asoul 說的，因為舊 runner 會略過 `desktop` 欄位，沒開桌面就交件。未回報或回報 `false` 仍能領普通票，略過桌面票不耗嘗試次數。
- 任務 envelope 是 `{"task": head, "body": body, "sig": base64}`。head 含 `v、id、to、kind、body_sha256、issued、expires、nonce`。Cmini 用 Ed25519 簽 head 的 canonical JSON。簽章、對象、效期、內容雜湊或 nonce 不符時，`tower.py` 送 `POST /v1/tasks/<id>/reject`，不執行。
  五類任務都只在交件成功或拒收回 200 後，才持有 `seen.lock` 把驗過的 nonce 寫入 `seen.json`，並將 `TOWER_HOME` 設為 0700。拒收回 409 記為放棄，回 5xx 或連不上則在 `tower.log` 記「拒收未確認」和原因。這些情況不記 nonce，仍符合條件的任務可重派。
- 做任務時用 `POST /v1/tasks/<id>/heartbeat` 續租，間隔為 1 分鐘或租期的三分之一，取較短者。回 409 就停手。領單的回覆帶租期 `lease_seconds`。`test`、`build` 從送出領單請求時起算租期，用本機的 `time.monotonic()` 計時，兩台機器的時差和本機校時都不影響截止時間。領單和續租回覆的 `lease_until` 是 Tower 的時間（毫秒）。續租回 HTTP 200 且 `lease_until` 是數字，才從送出該次請求時重新起算租期。連不上、回 5xx 或回覆為空時，沿用上次確認的截止時間。runner 在等桌面鎖、清理舊桌面前、準備桌面、下載快照前後、啟動指令前和指令結束後檢查租約，最後一次檢查在收尾後、加密成果前。檢查時已到期限就停手，不交件也不拒收。`test`、`build` 準備階段的所有拒收情況（含下方「任務隔離」各項）都先檢查租約。若已知租約或 key 失效，runner 不送拒收、不記 nonce。指令執行中不另設租約計時器。若租約在加密或重試期間才到期，runner 仍可能送出交件請求，Tower 會回 409。租約逾時後，只有未取消、未過期且還有嘗試次數的任務才會重派。快照用 `GET /v1/tasks/<id>/files/<sha256>` 下載（只有拿著租約時可以）。
- 交成果用 `POST /v1/tasks/<id>/result`。`tower.py` 把一行 `ROA-TOWER-RESULT 1`、一行 JSON header 和內容依序串起來，先用 gzip 壓縮，再用 [age](https://age-encryption.org) 加密給 `AGE_RECIPIENT`。header 包含 `task`、`status`、`seconds`、`log_sha256`。`test`、`build` 另帶 `exit_code`、`toolchain`，交回最多 4 MiB 的 log 尾端。指令成功且指定 `artifacts` 時交含 `build.log` 和產物的 tar.gz，封存超限則交 log 尾端，狀態為 `too_large`。`code`、`review`、`research` 另帶 `kind`。`done` 帶 `answer`（未指定 schema 時是 `null`），`research` 交報告、`code` 和 `review` 交 `git diff --binary`。`gave_up` 帶 `reason`，內容留空。`code` 的 `artifacts` 可指定 1–16 個相對 glob，每個 1–199 字元且不能有 `..` 路徑段。`done` 只從 diff 排除符合 glob 的 PNG 一般檔案（副檔名不分大小寫，跳過符號連結，最多 64 張），用同一份名單把截圖放在 `artifacts/`、diff 放在 `build.log`，打包成 tar.gz。兩者合計最多 128 MiB，封存上限 30 MiB。超限時精簡截圖或改動再跑 `done`。Cmini 收件時檢查解壓後的 tar 上限 128 MiB，並驗 PNG 格式。沒有符合的 PNG 一般檔案時只交 diff。
- 回報用 `POST /v1/upload/transcript`，body 是 age 密文（收件人是 `report.py` 的 `PUBLIC_KEY`）。加密前先用 gzip 壓縮一行 `ROA-CLOUD-INBOX 1`、一行 JSON header（`host`、`sent_at`、`entries`）和各段原始位元組。只送完整的行，201 才記下 offset。這個帳號的暫存滿了（Cmini 還沒收走）回 429，`report.py retry` 會在背景每 10 到 15 分鐘從上次成功的位置補送，最多 72 小時。

## 任務隔離

- `test`、`build`、快照的 git 指令和 `task-exec` 預設都在沙盒跑。Linux 用 bubblewrap（`/usr/bin/bwrap`，主機要准它建 namespace），macOS 用 sandbox-exec。沙盒啟動失敗就不執行指令。裡面沒有對外網路，只看得到這張任務的快照（可寫）、專用的 HOME 與暫存目錄、唯讀的系統工具目錄（`/usr`、`/bin`、`/sbin`、`/lib`、`/lib64`、`/opt/homebrew`，macOS 另有 `/System/Library`、`/System/Applications`、`/Applications`、`/Library/Developer`）和下列唯讀工具，看不到 runner 的家目錄和 key。Linux 沙盒的 `/etc/hosts` 只有 `127.0.0.1 localhost`，可連同一個沙盒內啟動的服務。伺服器和瀏覽器要放在同一次 `task-exec` 裡。其他依賴要隨快照提供或裝在系統工具目錄。指令不繼承 runner 的環境變數。`PATH` 預設為 `/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`，`LANG` 預設為 `C`。只有 `test`、`build` 的工作指令會再帶入任務 body 裡經過篩選的 `env`。
- Linux 的 `test`、`build`、`code`、`review` 可在 Cmini 簽過的 body 指定 `tools`。主機的 Python 須有 `tarfile.data_filter`。`tower.py` 在沙盒外用 HTTPS 下載，每份清單上限 1 GiB，從快取取用的檔案也計入。每次轉址都檢查目的站，逐檔核對 SHA-256（`npm` 是 SHA-512）才安裝。格式不對就拒收。`test`、`build` 下載或安裝失敗時不跑工作指令，在 log 寫原因，交回 `failed`（結束碼 70）。`code`、`review` 由 `tower.py run` 領單後先續租再裝工具，`TASK.md` 列出工具或安裝失敗原因。每次 `task-exec` 都依領單時的清單確認工具，被擠掉就重裝，裝不起來回 70、不跑指令。
  - `python` 最多一份，從 `github.com` 下載 python-build-standalone 的 `install_only` 包，轉址另准 `release-assets.githubusercontent.com`。`wheel` 只收 `files.pythonhosted.org`，須同時指定 `python`。直接解進該 Python 的 site-packages，`.data` 下只裝 `purelib`、`platlib`，不執行套件程式。
  - `go` 最多一份，限 Linux x86-64。只從 `proxy.golang.org` 下載 `GOTOOLCHAIN` 用的工具鏈模組 zip，只准轉址到 `storage.googleapis.com`。原本用 `dl.google.com` 的 tar.gz 時，須將 `url` 改為 `https://proxy.golang.org/golang.org/toolchain/@v/v0.0.1-go<版本>.linux-amd64.zip`，`sha256` 也要換成這份 zip 的雜湊。所有檔案都要在同一個 `golang.org/toolchain@v0.0.1-go<版本>.linux-amd64/` 下，且須在包內的 bin 資料夾有 go 執行檔。解到新建的 `go` 目錄，bin 資料夾和 `pkg/tool/` 下的檔案給 0755，其餘給 0644。
  - `gomod` 須和 `go` 一起指定，最多 448 項，網址不可重複。只收 `https://proxy.golang.org/<模組>/@v/<版本>.zip` 或同路徑的 `.mod`，轉址只准 `storage.googleapis.com`。模組路徑各段與版本都不能以 `.` 開頭，大寫字母寫成 `!` 加小寫字母。檔案按原路徑放在 `/opt/roa-tools/gomod/` 下。沙盒內設定 `GOPROXY=file:///opt/roa-tools/gomod` 可離線讀取已提供的 `.zip` 和 `.mod`，Go 會核對 repo 的 `go.sum` 已列出的雜湊。若 Go 快取還沒有 `.info`，`go mod download` 會失敗。
  - `node` 最多一份，只從 `nodejs.org` 下載，不准轉址。請依 runner 架構選官方包，例如 x86-64 用 `linux-x64.tar.gz`。包裡只能有一個頂層資料夾，須在包內的 bin 資料夾有 node 執行檔，解開後改名為 `node`。
  - `~/.roa-tower/tools/<清單雜湊>` 保留最近用過的 3 份工具目錄，命中就免下載。換清單時，先到 `~/.roa-tower/tools/files/<雜湊>` 找下載檔，重驗雜湊後沿用。準備工具成功或失敗都會從最久沒用的下載檔開始刪，直到下載快取不超過 3 GiB。當次的工具目錄唯讀掛到沙盒 `/opt/roa-tools`。有 Python、Go、Node 時，`/opt/roa-tools/<python|go|node>/bin` 依序排在任務自訂或預設 `PATH` 最前面。
  - `npm` 是 `package-lock.json` 列的套件 tgz，每項帶 `sha512`（將 lock 的 `integrity` 中 SHA-512 摘要解碼為 128 位小寫十六進位），只收 `registry.npmjs.org/<套件>/-/<檔>.tgz`，不准轉址，要同時指定 `node`，網址不可重複，最多 1024 項，每檔上限 128 MiB。照 npm 快取的內容定址格式放在 `/opt/roa-tools/npm`，不執行任何套件的程式。每次開沙盒時在自己的 `/tmp/roa-npm` 建快取、檔案連到唯讀的那份，並設 `npm_config_cache`、`npm_config_offline=true`，備齊 lock 所需套件後可離線執行 `npm ci`，npm 會再照 lock 驗一次。
  - `chromium` 最多一份，是 Playwright 用的 Linux x86-64 headless shell，另帶 Playwright 的 `revision`（1 到 8 位數字的字串）。只收 `storage.googleapis.com/chrome-for-testing-public/<版本>/linux64/chrome-headless-shell-linux64.zip`，不准轉址。ZIP 須含 `chrome-headless-shell-linux64/chrome-headless-shell` 且不得含符號連結。解到 `/opt/roa-tools/chromium/chromium_headless_shell-<revision>/`，並設 `PLAYWRIGHT_BROWSERS_PATH` 和 `FONTCONFIG_FILE`（字型讀 `/usr/share/fonts`），預設 `TZ=Asia/Taipei`。
  - `deb` 只收 `archive.ubuntu.com` 和 `security.ubuntu.com`。即使沿用快取，也會重驗 deb 雜湊並查系統版本。缺少或版本不同才用 `dpkg -i` 裝進主機（需 root 或 `sudo -n` 權限），沙盒唯讀取用 `/usr`。
- macOS 原生任務使用可執行 Xcode 與 CoreSimulator 的專用非管理員帳號，可用 `TOWER_JOB_USER` 指定。手動指定時，Tower 核對帳號名稱格式、UID 和群組。維運需確保這個帳號不能提權，也不能讀取 runner 的家目錄、key 和 proxy 的授權。自建帳號由 Tower 檢查，見下方。設定後，所有 `test`、`build`（含快照的 git 指令、模擬器的建立、執行、刪除與讀取結果）都用這個帳號和它的 HOME 執行，不套 sandbox-exec，可連網。手動指定的帳號不重置，後一張可讀到 HOME 裡先前的建置快取。`task-exec` 仍用沙盒。沒有任務帳號時，`tower.py` 在下載快照前就拒收模擬器任務。由 `sim-run` 派出的 CI 測試遭拒或沒人領時，會回原位照原路徑跑。符合分流表的 CI 桌面段可帶桌面票。Tower 只篩選誰能領。沒帶票、沒人領或遭拒時，由派工入口決定是否回原路徑。
- 設了 `ROA_DISPOSABLE_VM=1` 或使用 Grok 映像（runner 帳號 `lume`、主機名稱以 `Grok-Build` 開頭）的 Mac，若 `kern.hv_vmm_present` 為 1 就是一次性雲端 Mac，查不到時不啟動原生指令。為避免任務透過 runner 的 Aqua 工作階段截圖或傳送 Apple Events，這些 VM 的 runner 先用 `sudo -n /bin/launchctl asuser <任務 UID>` 以 root 切到任務帳號的 user domain，再用 `sudo -n -H -u <任務帳號>` 降權。手動指定帳號也一樣，切換失敗不退回原工作階段。使用任務帳號的 `test`、`build` 指令結束、逾時或中止時，Tower 會結束該程序群組。
  - 有任務帳號和 `tower_agent.py` 的 VM，背景 `loop` 沒領到單、回覆沒有 `reason`、沒喊停且 `wait` 大於 0 時預備 iOS 模擬器。第一次只清帳號下舊的 `tower-base` 和 `tower-ready`。底片開機後等負載下降（最多 120 秒），關機再複製一台開著等。建立底片或新機時先寫語言、地區與輔助使用偏好，失敗時可由任務腳本補寫。
    機型、iOS 和 Xcode 都相符才用備機（`ready`，最多等 60 秒確認或重新開機）或現複製底片（`base`）。底片不派給任務。預備中、規格不符或取用失敗時直接新建（`new`），用完刪除。預備或取用出錯後，這輪 `loop` 停止預備。若同一個 `loop` 自開始預備後曾清理帳號程序，下次閒置可再備。重置帳號會刪掉備機並清空預備狀態，下次閒置從頭備。成果 header 的 `sim.from` 與 `sim.seconds` 記錄來源及取得模擬器的秒數。
- 一次性雲端 Mac 沒設 `TOWER_JOB_USER` 時，`install.sh`（`tower.py job-user`）以及 `loop`、`once` 啟動時會準備 `roatowerjob`。新建時沒有可用密碼。沿用同名帳號時，帳號設定流程不檢查也不重設密碼。每次都核對 UID 與 root、runner 不同，且不屬於 `admin` 或 `wheel` 群組。桌面登入與復原時另行換密碼，見下方桌面流程。`/etc/sudoers.d/roa-tower-job` 只授權 runner 切到這個帳號。runner 的家目錄與 `~/.roa-tower` 會改成 0700。
  - 驗證時同樣先切換工作階段並降權，再由 `env -C` 進入 `roatowerjob` 的家目錄（0700）。確認它讀不到 runner 的家目錄與 `~/.roa-tower`、不能提權、能跑 `xcodebuild`，且 CoreSimulator 有可用的 iOS runtime。
  - runner 在自己持有的 `/private/var/roa-tower-native`（0711）下解開快照。驗證通過後，Tower 在任務帳號的 Git 全域設定（預設 `~/.gitconfig`）寫入 `safe.directory=/private/var/roa-tower-native/*`，取代試跑用的 `/private/tmp/*`。即使 roa-checks 濾掉 `GIT_CONFIG_*`，Git 仍能讀取 runner 的快照。
  - 全部通過才寫入 `~/.roa-tower/job-user`（0600，不跟符號連結）。設定失敗時會記錄原因，並嘗試移除 `job-user` 和本次安裝的 `/etc/sudoers.d/roa-tower-job`。
  - 在 Grok 上，任務帳號仍能用 `ps` 看到 runner 的 `exec-daemon` 指令列裡的 token。pf 只限制連線，無法隱藏 token。用 `sandbox-exec` 包住整張任務會讓 SwiftPM、Swift macro 和 roa-checks 的內層沙盒無法啟動，因此 Tower 用 pf（anchor `com.apple/roa-tower-job`）限制本機連線。
  - 使用自建任務帳號的原生 `test`、`build`，每張下載快照前，Tower 擋住任務帳號從本機連其他帳號（含 runner 和 root）正在監聽的 TCP port，保留 DNS 的 53 和只有任務帳號在用的 port。Tower 以任務帳號分別試連 IPv4 和 IPv6，兩邊都要連不到受保護的 port、連得到對照 port。確認失敗時先檢查租約。若已收到取消、租約失效或 key 失效的通知，或已到最後一次確認的租約期限，就停手，不拒收也不記 nonce。租約仍有效才送拒收，Worker 確認後標成拒收，是否重跑由派工入口決定。手動指定 `TOWER_JOB_USER` 的任務不動 pf。
  - 自建帳號的各安裝共用 `shield.lock`。初次確認和監看都在鎖內取樣、逐條核對 pf 規則，不同就重載並讀回。初次確認等對照 port 關閉才放鎖，避免別的安裝把它也封鎖。從準備桌面或下載快照前到讀完結果，每輪確認 pf 仍啟用，等 5 秒再刷新。等鎖和查詢也要時間，期間新開的 port 或舊版覆寫的規則可能仍允許連線。監看時 pf 停用、查詢或重載失敗、讀回不符就停止任務，不交成果。
  - `test`、`build` 的 body 帶布林值 `desktop: true` 時，一次性雲端 Mac 替自建任務帳號開桌面，供 Mac app 測試和截圖。領取時和執行前用同一個判定，確認機器是一次性雲端 Mac、使用自建帳號且 `tower.py` 同目錄有 `tower_agent.py` 和 `tower_desktop.py`（不比對版本）。領到後若缺檔、沒有任務帳號、帳號已消失或不再符合資格（UID 與 root 或 runner 相同，或屬於 `admin`、`wheel` 群組）、手動指定帳號或無法確認是一次性雲端 Mac，就在下載快照前拒收，不動螢幕共享或現有桌面。
  - 同台各安裝共用 `/private/var/roa-tower-native` 的 `desktop.lock`、`shield.lock` 和復原記號 `desktop-active`（0600，任務帳號不可寫）。先拿 `desktop.lock`，再拿 `shield.lock`。使用自建帳號的普通原生任務、桌面任務和復原都獨占 `desktop.lock`，從準備工作目錄前持有到收尾完成，有開虛擬螢幕還要等它釋放。獨占和清理是我們加的，不是 Asoul 說的。同帳號並行或先放鎖再清，舊程序都能讀到下一張的檔。
    `test`、`build` 從等鎖前就續租，鎖忙每秒重試，不拒收。開鎖檔或上鎖出錯才因鎖拒收。取得鎖後確認 pf 隔離、建立工作目錄，再檢查租約。這時已取消、key 或租約失效就停手，保留原有記號，不關共享、不登出、不換密碼、不下載，也不交件或拒收。
    自建帳號的普通原生任務（`test`、`build` 未設 `desktop: true`）缺 `tower_agent.py` 或 `tower_desktop.py` 時，無法重置帳號，租約有效就於下載前拒收。遇到舊記號先復原，再於下載前建立本次記號。任務結束、逾時或失去租約都在鎖內重置，成功才刪記號。`loop`、`once` 啟動時若自建帳號和兩個模組都備妥，也會重置，鎖忙就交給持鎖的任務收尾。
    重置前確認是一次性雲端 Mac 的自建 `roatowerjob`，家目錄是 `/Users/roatowerjob` 且不是符號連結。先清理程序（含脫離程序群組的，判定見下段），等背景模擬器預備停止，重試期限為 60 秒。若 `launchctl print user/<uid>` 回傳 0，就用 `launchctl bootout user/<uid>` 卸載再查，重試期限為 30 秒。只有 112 算 user domain 已消失。確認 crontab 刪除或原本就沒有，再清一次程序。
    清除 HOME（含 LaunchAgent、`~/.zshenv` 和建置快取）和舊工作目錄，復原時保留本次剛建的工作目錄。共享區只刪該帳號的檔案和空目錄，保留 `sunlnk` 目錄。範圍含 `/private/tmp`、`/private/var/tmp`、`/Users/Shared`、`/private/var/folders` 下該帳號的暫存區，以及 `/Library/Caches` 第一層屬於它的項目及其內容。混有他人檔案而無法清空時算失敗。清理不跨掛載點，HOME、待刪工作目錄或該帳號的暫存區、快取項目本身是掛載點時，整批暫不刪除。遇到這些掛載點或刪檔指令回傳非零，從第一次嘗試起算，30 秒內會再試，每道指令最多 600 秒。刪完再清一次程序，重建 HOME（0700）和 Git `safe.directory`。失敗就保留記號與未清完的工作目錄，不交件，復原前不再領單。租約或 key 失效時仍按失效處理。`/Volumes` 下未卸載的磁碟映像不在清理範圍。全新 VM 只跑一張可避免沿用舊任務資料。
  - 桌面任務收尾時關螢幕共享、登出任務帳號並清理程序，密碼還沒換過就更換。清理自建帳號時，在獨占鎖下用 `pkill -U <任務 UID> '.*'` 先送 STOP 再送 KILL，再用 `pgrep` 重查，並向核心查每個程序的執行檔路徑。只准剩 `/System/`、`/usr/libexec/`、`/usr/sbin/`、`/Library/Apple/`、`/Library/Developer/PrivateFrameworks/` 下的執行檔。這些目錄包含 launchd 會補開的系統服務，路徑本身無法證明啟動來源。還有別的程序就等 0.5 秒再試，最多 20 次。單次指令逾時為 30 秒。重試完仍有程序，或指令失敗、逾時、印出錯誤，都算沒收完。程序路徑只記在本機的 `tower.log`。桌面收妥後，runner 在刪記號前用 `rm -rfx` 清除本次工作目錄（最多 600 秒）。目錄本身是掛載點或清除失敗就保留記號，不交件，留待復原。桌面任務正常收尾不重置 HOME，下一張仍可能讀到舊檔，桌面登入也可能載入先前留下的 LaunchAgent。舊記號分不出是哪種任務留的，復原時收妥桌面後一律重置帳號，成功才刪記號。
    查 TCP 監聽清單和連線對端時，`lsof` 不加 `-w`。回傳 1 且標準輸出和標準錯誤皆空才算沒有符合的項目。回傳 0 時，標準錯誤須為空且清單至少要有一個程序。每個程序至少要列出一個檔案描述符，每個描述符都要有位址和埠號。其他結果（含警告、缺欄位或回傳 0 卻沒有輸出）及逾時都算查詢失敗。關共享時確認 TCP 5900 無人監聽才卸掉共享的 pf 規則。`launchctl print gui/<uid>` 回傳 0 表示仍有桌面，112 或 125 表示已無桌面，其他代碼視為查詢失敗。
    前置清理開始前就建立或沿用復原記號。前置清理失敗時，有效租約的任務會拒收，記號留待復原。收尾未完成也保留記號，在 `tower.log` 記下失敗步驟。`lsof` 回報警告時只記結束碼和錯誤類別，不轉送警告中的路徑。這張任務自己開的桌面收尾未完成時，不論是開桌面失敗後收不掉，還是指令做完後收不掉，這張都不交件也不拒收，租約逾時後能否重派見上方「協定（摘要）」的續租說明。開桌面失敗且已收妥才拒收。收到租約或 key 失效通知的任務照原本的失效處理，沒收完一樣留著記號。
    `loop`、`once` 啟動時先查記號。所有領單指令在續 key、取快照公鑰後，送出請求前再查一次。手動指定 `TOWER_JOB_USER` 或確定非一次性 Mac 時略過。有記號時兩種 `run` 都等候，`loop`、`once` 等獨占鎖，拿到後重查，記號還在才復原。查不到 `kern.hv_vmm_present` 就保留記號，不動共享、桌面或密碼。缺復原模組、VM 身分不明或復原失敗時，記錄 `halted` 和原因，以結束碼 2 停單。這是我們加的，不是 Asoul 說的，因為下一張會共用桌面、任務帳號和 pf。已領的任務收不掉舊桌面時，租約仍有效才在下載前拒收。
    停單後，runner 透過加密提問通道送出一次 `desktop_halted` 通報，包含本機識別碼和固定說明，不傳 `tower.log`。送不出去就記在 `tower.log`，仍然停單。前景停單訊息與交件方式見 [START.md 第 3 步](START.md#3-一直領工作)。同一安裝的 `loop` 和 `once` 共用 `loop.lock`。兩種 `run` 共用 `run.lock`，只有拿到鎖的前景會啟動或替換背景 loop。每次更新 `status.json` 都在 `status.lock` 下讀取、合併再換檔，`run` 和 `done` 不會蓋掉 loop 剛寫的 `halted`。
  - **維運恢復領單**　依 `tower.log` 排除原因，補齊和 `tower.py` 同版的 `tower_security.py`、`tower_agent.py`、`tower_desktop.py`，再執行 `python3 ~/.roa-tower/tower.py loop`。有記號就先復原，收妥才領單，失敗會再次停單。背景 `loop` 缺 `tower_desktop.py` 時的自動補檔條件見[安裝說明](START.md#installsh-會裝的-hook可以不裝)。`once` 不自動補檔。
  - 開桌面時，Tower 在獨占鎖下清理舊桌面並確認所有帳號都沒在監聽 TCP 5900，才啟動虛擬螢幕。新 session 沿用登入當下的主控台解析度，實測的 Grok 映像主控台是 1280×800。runner 在自己的 session 用 Python 隔離模式（`-I`）啟動螢幕程序，不把目前工作目錄自動加入模組搜尋路徑。它用 `CGVirtualDisplay` 建立 1920×1080 虛擬主螢幕，讓原螢幕鏡像它。收尾三步跑完後，不論成敗，runner 都關掉螢幕程序的 stdin。螢幕程序釋放虛擬螢幕，最多輪詢 10 秒等它消失，沒消失也結束。runner 最多等這個程序 20 秒，逾時就強制結束它。
  - Tower 在 pf anchor `com.apple/roa-tower-sharing` 擋下從 `lo0` 以外進入 TCP 5900 的 IPv4 和 IPv6 連線。Tower 先確認 pf 已啟用、主規則有 `anchor "com.apple/*" all`、能列出 anchor 並讀回封鎖規則。pf 在 `com.apple/*` 按子 anchor 的名稱順序執行，`quick` 命中就結束。Tower 會查主規則、`com.apple` 下較早的 anchor（含子層）和共享 anchor 內排在封鎖前的規則。若有 `block` 以外的 `quick`、先跳往未核對的 anchor，或引用上層或絕對路徑，就拒收。Tower 也比對 `pfctl -v -s Interfaces` 和系統介面清單。pf 列不出 `lo0`、漏掉任何其他介面，或在 `lo0` 以外標了 `(skip)`（略過過濾），就拒收。確認擋住才透過 stdin 設定一次性密碼、啟用螢幕共享。
  - Tower 從本機連 TCP 5900 登入任務帳號，另開獨立的 session。launchd 收到連線才啟動共享服務，所以 Tower 先等服務端有資料可讀但不讀，再用 root 的 `lsof` 比對連線兩端的 IP 和埠號，找出持有服務端連線的所有程序。每個都要由 root 執行，且核心記錄的執行檔路徑等於系統 LaunchDaemon `com.apple.screensharing` 指定的程式。通過才開始讀寫登入協定，送出帳密前對同一條連線再核對一次。任一次查詢失敗、找不到對端或有一個程序不符，就不再讀寫、不送帳密，收尾後拒收，收尾未完成時照上面「收尾分三步」那一項。共用桌面會截到 runner 的畫面，登出 runner 會讓整台斷線。登入成功或失敗都換成不保存的亂數密碼。
  - 清理舊桌面前（工作目錄建好後）、準備桌面、啟用共享、等待登入回應與 Dock、送帳密前和下載前，Tower 都會檢查租約和本機連線隔離的狀態。收到失效訊號，或續租沒成功、過了最後確認的租約截止時間，就中止，不下載、不交件也不拒收。清理舊桌面前就失效的不動桌面（見上方鎖那一項），已建立記號的先收尾。初次確認隔離失敗時，照上方本機連線隔離的規則處理。虛擬螢幕或桌面開啟失敗則收尾後拒收。登入前，Tower 嘗試讓自建帳號略過設定輔助程式、停用它的閒置螢幕保護程式，這兩類指令回傳非零不算失敗。再把它加入系統的螢幕共享允許群組 `com.apple.access_screensharing`，這一項失敗就收尾後拒收。收尾時不還原已生效的設定。登入後 Tower 會等 Dock 啟動。首次登入若被設定輔助程式擋住，Dock 就不會啟動，等不到 Dock 就收尾後拒收。Dock 啟動後停用共享並確認 TCP 5900 無人監聽，才移除共享的 pf 規則並下載快照。任務結束後先收尾，再照上面螢幕那一項釋放虛擬螢幕，最後放開獨占鎖。收尾的步驟、判定和未完成時的結果都照上面「收尾分三步」那一項。
- 實體 Mac 一律不建帳號、不改 sudo、不動 pf，也不讀 `job-user`。指定 `TOWER_JOB_USER` 時，實體 Mac 的 runner 只須能用 `sudo -n -H -u <任務帳號>` 執行指令，無須 root。手動指定帳號的機器都不動 pf。
