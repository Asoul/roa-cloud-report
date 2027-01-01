#!/bin/sh
# 在雲端環境裝 Roa Tower 的程式：Setup script 貼一行（installer、report.py、tower.py、tower_agent.py 都由 Tower Worker 發，不從 GitHub 拿）
#   curl -fsSL <Tower 網址>/install.sh -o ~/roa-install.sh（核對 SHA-256 和貼的那句話一樣）; sh ~/roa-install.sh <Tower 網址> [--no-report]
# 裝 age、openssl（Linux 用 apt、Mac 用 Homebrew 的 openssl@3，缺才裝）；下載 tower.py、tower_agent.py、tower_desktop.py、tower_security.py、tower_unpack.py、tower_chat.py、tower_runs.py、release.py 到 ~/.roa-tower/（領任務的循環、agent 任務、發版）；有 Claude Code 時再下載 report.py 到
# ~/.claude/cloud-inbox/、把 Stop／SessionEnd hook 寫進 ~/.claude/settings.json（回報用量；--no-report 不裝）。兩處都記下網址。
# 任何一步失敗都只印出來、照樣結束碼 0：setup script 失敗會讓 session 開不起來，回報和派工不能拖垮工作。
set -u
URL="${1:-}"
URL="${URL%/}"
NO_REPORT="${2:-}"
BASE="${CLOUD_INBOX_BASE:-$URL}"
DIR="$HOME/.claude/cloud-inbox"
TOWER="$HOME/.roa-tower"

# 下載的檔要和這裡的 SHA-256 一樣才裝（scripts/pin.py 寫）。這個檔自己的 SHA-256 在 Mini 給的那句話裡，先核對再執行
PINS='
release.py 71c7589decd48cb783887504d7d34c6af889f5274014081e3cd2b797d47c021d
report.py f03195cd70369dc0fa1442bc99a1bdc2536d18a4233bd4b5787539efafbb110a
tower.py e7911215b75488ccd9bdb1bc3c975dc643594fc6bd5a0579d06a6b6be65d758f
tower_agent.py 68b6b5ced52ad24103cb0364b906cbad7b5fbc5ae18248b4e6115ca6bad34b42
tower_chat.py 1a9976323fac21f448a0422aca216f56d3442593e12155ca97f5c66f3062ef5b
tower_desktop.py 77f36c9201ab0dda4767eed6c5a491a571f69de8d65891e0b70a43f0a45b79b9
tower_runs.py a08894085b7d6c3b6fe093d5b4d6631da31b8472e97dbe28548eea724aaeb81a
tower_security.py 37a49985ef878b15dd7699ca97ab2411a3b37e741280ceca567c4edd2defc2a9
tower_unpack.py 2ad3845a4e88086a8fccaa17f17980403ac423d454402a2ab3ec9690b7cf40dc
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

main() (
  case "$URL" in https://*) ;; *) echo "roa-tower: 需要 HTTPS Tower 網址"; return 1 ;; esac
  # The staging harness supplies a private directory of already verified release assets.
  case "$BASE" in "$URL"|file:///*) ;; *) echo "roa-tower: 程式來源須與 Tower 相同"; return 1 ;; esac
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
      SUDO=""
      [ "$(id -u)" = 0 ] || SUDO="sudo -n"
      # shellcheck disable=SC2086
      $SUDO apt-get update -qq >/dev/null && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $missing >/dev/null \
        || { echo "roa-tower: apt 裝$missing 失敗"; return 1; }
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
  mkdir -p "$DIR" && chmod 700 "$DIR" || return 1
  reporter || return 1
  printf '%s\n' "$URL" > "$DIR/url"
  python3 "$DIR/report.py" install
)

main && echo "roa-tower: 裝好了" || echo "roa-tower: 沒裝完（看上面哪一步失敗）"
exit 0
