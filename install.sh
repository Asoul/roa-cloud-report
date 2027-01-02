#!/bin/sh
# 在雲端環境裝 Roa Tower 的程式：Setup script 貼一行（installer、report.py、tower.py、tower_agent.py 都由 Tower Worker 發，不從 GitHub 拿）
#   curl -fsSL <Tower 網址>/install.sh -o ~/roa-install.sh（核對 SHA-256 和貼的那句話一樣）; sh ~/roa-install.sh <Tower 網址> [--no-report | --report-only [--codex] | --grok]
# 裝 age、openssl（Linux 用 apt、Mac 用 Homebrew 的 openssl@3，缺才裝）；下載 tower.py、tower_agent.py、tower_desktop.py、tower_security.py、tower_unpack.py、tower_chat.py、tower_runs.py、release.py 到 ~/.roa-tower/（領任務的循環、agent 任務、發版）；有 Claude Code 時再下載 report.py 到
# ~/.claude/cloud-inbox/、把 SessionStart／Stop／SessionEnd hook 寫進 ~/.claude/settings.json（回報用量；--no-report 不裝）。兩處都記下網址。
# --report-only：雲端環境的 Install script 用，只裝 age 和回報程式（不裝領任務的程式、bubblewrap），Claude Code 一律裝 hook；
# 加 --codex 改裝到 ~/.local/share/roa-cloud-inbox/（Codex 雲端的 ~/.codex 唯讀），每個指令的報到寫進 ~/.profile。key 由環境變數 CLOUD_INBOX_KEY 帶（README「環境設定只回報」）。
# --grok：Grok Build 雲端環境的 start 用（開機報到，README「Grok 開機報到」）：只裝 report.py 到 ~/.roa-grok/，背景跑 grok-watch；
# key 由環境變數 CLOUD_INBOX_KEY 帶（Grok 個人 secret），不裝 age、hook、領任務的程式。
# 任何一步失敗都只印出來、照樣結束碼 0：setup script 失敗會讓 session 開不起來，回報和派工不能拖垮工作。
set -u
URL="${1:-}"
URL="${URL%/}"
NO_REPORT=""
REPORT_ONLY=""
CODEX=""
GROK=""
[ $# -eq 0 ] || shift
for arg do
  case "$arg" in
    --no-report) NO_REPORT=--no-report ;;
    --report-only) REPORT_ONLY=1 ;;
    --codex) CODEX=1 ;;
    --grok) GROK=1 ;;
    *) echo "roa-tower: 看不懂的參數 $arg" ;;
  esac
done
case "${URL#https://}" in ?*/test) NO_REPORT=--no-report ;; esac
BASE="${CLOUD_INBOX_BASE:-$URL}"
DIR="$HOME/.claude/cloud-inbox"
[ -z "$CODEX" ] || DIR="$HOME/.local/share/roa-cloud-inbox"
[ -z "$GROK" ] || DIR="$HOME/.roa-grok"
TOWER="$HOME/.roa-tower"

# 下載的檔要和這裡的 SHA-256 一樣才裝（scripts/pin.py 寫）。這個檔自己的 SHA-256 在 Mini 給的那句話裡，先核對再執行
PINS='
release.py 71c7589decd48cb783887504d7d34c6af889f5274014081e3cd2b797d47c021d
report.py da34e15ba2b5782ef4ab9a94bb41fe72597633c75749c903cd043f4a5401fe08
tower.py b052e5710f5cb6ba7ee91bc644248853cc859b4beadd1be0c38c1cf9d9af47ce
tower_agent.py fc9d8e9b841b302601af025116871118cd8d25d685c67c635d94ee98552fa361
tower_chat.py f6bf9099b06260c7d81d2af14c1554c5e7eec30529c1e943e2539c8348430bf0
tower_desktop.py 77f36c9201ab0dda4767eed6c5a491a571f69de8d65891e0b70a43f0a45b79b9
tower_runs.py 494cd474ed030b52dd343b5e3c250ef665452ffc3f13dcd2ab45f7367e4359cc
tower_security.py a9b2bf82c4626d53af513c13324349dbbc84f804b4f4a301dea5bfd555265ad0
tower_unpack.py 53b9f97857c6f9427bd28634d05a4367ef5196975b351e74edca606fa7087f10
'

# 只回報、又沒 root 裝不了 age 時從官方發行包裝；雜湊是 GitHub release 的 digest，Mini 下載核對過
AGE_VERSION=v1.4.0
AGE_PINS='
amd64 63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd
arm64 2d6f8a8c3eb30f365103993601a71fce71e57eeccf6a4c43c42192f899eab436
'

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

fetch() {  # fetch <檔名> <目的地>
  want=$(printf '%s' "$PINS" | awk -v f="$1" '$1 == f { print $2 }')
  [ -n "$want" ] || { echo "roa-tower: $1 沒有釘雜湊，不裝"; return 1; }
  status=$(curl -q -fsS --max-time 60 --proto '=https,file' "$BASE/$1" -o "$2.tmp" -w '%{http_code}') || return 1
  case "$BASE:$status" in
    https://*:200|file:///*:000) ;;
    *) echo "roa-tower: 下載 $1 失敗（$status）"; return 1 ;;
  esac
  got=$(sha256 "$2.tmp")
  [ "$got" = "$want" ] || { rm -f "$2.tmp"; echo "roa-tower: $1 的 SHA-256 和 install.sh 釘的不同，不裝（Tower 發的程式被換過）"; return 1; }
  mv "$2.tmp" "$2"
}

swap() {  # swap <目錄> <檔…>：把本次核對過的暫存檔依序換入
  dir=$1; shift; for f do mv "$new/$f" "$dir/$f" || return 1; done
}

runner() {  # 全部下載並核對雜湊後才替換，tower.py 最後換
  new=$(mktemp -d "$TOWER/install.XXXXXXXX") || return 1
  trap 'rm -rf "$new"' EXIT
  fetch tower_unpack.py "$new/tower_unpack.py" && fetch tower_security.py "$new/tower_security.py" && fetch tower_desktop.py "$new/tower_desktop.py" && fetch tower_chat.py "$new/tower_chat.py" && fetch tower_runs.py "$new/tower_runs.py" \
    && fetch tower_agent.py "$new/tower_agent.py" && fetch release.py "$new/release.py" && fetch tower.py "$new/tower.py" || return 1
  exec 9>>"$TOWER/install.lock" && python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)' || return 1  # main 和 reporter 共用，main 結束才放
  swap "$TOWER" tower_unpack.py tower_security.py tower_desktop.py tower_chat.py tower_runs.py tower_agent.py release.py tower.py
}

reporter() (  # 回報器用自己核對過的暫存檔，不從可能已換版的 runner 目錄複製
  new=$(mktemp -d "$DIR/install.XXXXXXXX") || exit 1
  trap 'rm -rf "$new"' EXIT
  fetch tower_security.py "$new/tower_security.py" && fetch report.py "$new/report.py" && swap "$DIR" tower_security.py report.py
)

apt_get() {  # apt_get <套件…>：root 直接裝，不是 root 用 sudo -n
  SUDO=""
  [ "$(id -u)" = 0 ] || SUDO="sudo -n"
  $SUDO apt-get update -qq >/dev/null 2>&1 && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$@" >/dev/null
}

age_local() (  # 沒 root、沒 sudo 的 Linux：從 GitHub 官方發行包裝到回報程式旁邊，雜湊和這裡釘的（release 的 digest）一樣才用
  case "$(uname -m)" in x86_64|amd64) arch=amd64 ;; aarch64|arm64) arch=arm64 ;; *) echo "roa-tower: 不認得的架構 $(uname -m)"; exit 1 ;; esac
  want=$(printf '%s' "$AGE_PINS" | awk -v a="$arch" '$1 == a { print $2 }')
  mkdir -p "$DIR" && chmod 700 "$DIR" && tmp=$(mktemp -d "$DIR/age.XXXXXXXX") || exit 1
  trap 'rm -rf "$tmp"' EXIT
  curl -q -fsSL --max-time 120 --proto '=https' --proto-redir '=https' -o "$tmp/age.tgz" \
    "https://github.com/FiloSottile/age/releases/download/$AGE_VERSION/age-$AGE_VERSION-linux-$arch.tar.gz" || exit 1
  [ "$(sha256 "$tmp/age.tgz")" = "$want" ] || { echo "roa-tower: age 發行包的 SHA-256 不符，不裝"; exit 1; }
  tar -xzf "$tmp/age.tgz" -C "$tmp" age/age && chmod 755 "$tmp/age/age" && mv "$tmp/age/age" "$DIR/age" && echo "roa-tower: age 裝在 $DIR/age"
)

main() (
  case "$URL" in https://*) ;; *) echo "roa-tower: 需要 HTTPS Tower 網址"; return 1 ;; esac
  # The staging harness supplies a private directory of already verified release assets.
  case "$BASE" in "$URL"|file:///*) ;; *) echo "roa-tower: 程式來源須與 Tower 相同"; return 1 ;; esac
  [ -z "$GROK" ] || { grok_checkin; return; }
  [ -z "$REPORT_ONLY" ] || { [ "$NO_REPORT" != --no-report ] || { echo "roa-tower: --report-only 不能和 --no-report 一起用"; return 1; }; report; return; }
  missing=""
  command -v age >/dev/null 2>&1 || missing="$missing age"
  if [ "$(uname -s)" = Darwin ]; then  # Mac（例如 Grok 的雲端機器）：系統的 openssl 是 LibreSSL，驗不了 Ed25519，要 Homebrew 的 OpenSSL 3
    [ -x /opt/homebrew/opt/openssl@3/bin/openssl ] || [ -x /usr/local/opt/openssl@3/bin/openssl ] || missing="$missing openssl@3"
    if [ -n "$missing" ]; then
      command -v brew >/dev/null 2>&1 || { echo "roa-tower: 沒有 Homebrew，裝不了$missing"; return 1; }
      # shellcheck disable=SC2086
      HOMEBREW_NO_AUTO_UPDATE=1 brew install -q $missing >/dev/null || { echo "roa-tower: brew 裝$missing 失敗"; return 1; }
    fi
  else
    command -v openssl >/dev/null 2>&1 || missing="$missing openssl"
    [ -x /usr/bin/bwrap ] || missing="$missing bubblewrap"
    if [ -n "$missing" ]; then
      # shellcheck disable=SC2086
      apt_get $missing || { echo "roa-tower: apt 裝$missing 失敗"; return 1; }
    fi
  fi
  mkdir -p "$TOWER" && chmod 700 "$TOWER" || return 1
  if [ -f "$TOWER/key" ] && [ "$(cat "$TOWER/url" 2>/dev/null)" != "$URL" ]; then
    echo "roa-tower: 這個目錄已有其他站的 key，請使用獨立 HOME 安裝其他 Tower"
    return 1
  fi
  runner || return 1
  printf '%s\n' "$URL" > "$TOWER/url"
  echo "roa-tower: tower.py 裝好了（$TOWER/tower.py）"
  # 一次性雲端 Mac（VM 裡，ROA_DISPOSABLE_VM=1 或 Grok 的映像）建模擬器、Xcode 用的任務帳號；實體 Mac 只印一句、不動
  [ "$(uname -s)" != Darwin ] || python3 "$TOWER/tower.py" job-user
  [ "$NO_REPORT" != --no-report ] || { echo "roa-tower: 照 --no-report 不裝回報用量的 hook"; return 0; }
  [ -d "$HOME/.claude" ] || command -v claude >/dev/null 2>&1 || return 0
  report
)

RUN=""; [ -z "$REPORT_ONLY" ] || RUN=$(od -An -N6 -tx1 /dev/urandom 2>/dev/null | tr -dc 0-9a-f)
ilog() {  # ilog <步驟> <true|false> [錯誤碼]：安裝紀錄（POST /v1/install-log，不用 key、只收固定格式），只給 --report-only；送不到不影響安裝
  [ -n "$REPORT_ONLY" ] || return 0
  curl -q -fsS --max-time 10 --proto '=https' -o /dev/null -H 'Content-Type: application/json' \
    -d "{\"platform\":\"$([ -n "$CODEX" ] && echo codex || echo claude)\",\"step\":\"$1\",\"ok\":$2,\"code\":\"${3:-}\",\"key\":$([ -n "${CLOUD_INBOX_KEY:-}" ] && echo true || echo false),\"run\":\"$RUN\"}" \
    "$URL/v1/install-log" >/dev/null 2>&1 || true
}

report() {  # 回報器：先報到再裝 age 和 hook，後面哪步失敗 Mini 的 sessions 也看得到這台（Claude 寫 ~/.claude/settings.json，--codex 寫 ~/.profile）
  ilog start true "$([ -n "${CLOUD_INBOX_KEY:-}" ] || echo no_key)"
  mkdir -p "$DIR" && chmod 700 "$DIR" || { ilog report_py false not_writable; return 1; }
  reporter || { ilog report_py false download; return 1; }
  printf '%s\n' "$URL" > "$DIR/url"
  ilog report_py true
  # Claude 的環境此時可能還沒有 key，留給 SessionStart
  if CLOUD_INBOX_HOME="$DIR" CLOUD_INBOX_PLATFORM="${CODEX:+codex}" python3 "$DIR/report.py" checkin install; then echo "roa-tower: 已向 Tower 報到"; ilog checkin true
  else echo "roa-tower: 還沒向 Tower 報到（$(tail -n 1 "$DIR/report.log" 2>/dev/null | cut -c1-300)）；session 開始時會再報"
    ilog checkin false "$(tail -n 1 "$DIR/report.log" 2>/dev/null | sed -n 's/.*HTTP \([0-9][0-9][0-9]\).*/http_\1/p')"; fi
  # Codex 的紀錄不在容器裡（Mini 照 thread 編號向 Codex 讀），不用 age
  [ -n "$CODEX" ] || command -v age >/dev/null 2>&1 || [ -x "$DIR/age" ] || if [ "$(uname -s)" = Darwin ]; then HOMEBREW_NO_AUTO_UPDATE=1 brew install -q age >/dev/null
    else apt_get age || age_local; fi || { echo "roa-tower: 裝不了 age"; ilog age false; return 1; }
  if [ -n "$CODEX" ]; then python3 "$DIR/report.py" install-codex || { ilog profile false; return 1; }; ilog profile true
  else python3 "$DIR/report.py" install || { ilog hook false; return 1; }; ilog hook true; fi
  ilog done true
}

grok_checkin() {  # Grok 開機報到：只要 report.py（報到不加密、不需要 age），背景讀 VM metadata 報到與心跳
  [ -n "${CLOUD_INBOX_KEY:-}" ] || { echo "roa-tower: 沒有報到 key（Grok 個人 secret），不報到"; return 1; }
  mkdir -p "$DIR" && chmod 700 "$DIR" || return 1
  reporter || return 1
  printf '%s\n' "$URL" > "$DIR/url"
  CLOUD_INBOX_HOME="$DIR" CLOUD_INBOX_PLATFORM=grok python3 "$DIR/report.py" grok-start || return 1
  echo "roa-tower: Grok 開機報到在背景跑（log $DIR/report.log）"
}

main && echo "roa-tower: 裝好了" || echo "roa-tower: 沒裝完（看上面哪一步失敗）"
exit 0
