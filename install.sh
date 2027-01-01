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
report.py 02dc55483344572183bab1828a276916b78528594fd9ba245de8a8a3b491073c
tower.py 63a86794c1a282a859ea6c4736c4990d8b34706f1ceb92bb58497fc646e7e3cf
tower_agent.py 93d31b1ecec8a98ab7f33c8aa37be55fb0c456c4df5ef0cfcfa65c725a98e373
tower_chat.py 2da0a41e72b744002d78e070468568192ff97e6ec9bbb7b5619e595f12713ab0
tower_desktop.py 77f36c9201ab0dda4767eed6c5a491a571f69de8d65891e0b70a43f0a45b79b9
tower_runs.py 07b29beec338657f5a30c0ce392c8a62b04ab8856482a2f25e73860318db57f3
tower_security.py 59acc206680a9921e74564509d7a0b06535132fc01139b6a6b3e87b7262e8093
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

main() {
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
  fetch tower_unpack.py "$TOWER/tower_unpack.py" && fetch tower_security.py "$TOWER/tower_security.py" && fetch tower_desktop.py "$TOWER/tower_desktop.py" && fetch tower_chat.py "$TOWER/tower_chat.py" && fetch tower_runs.py "$TOWER/tower_runs.py" || return 1
  fetch tower_agent.py "$TOWER/tower_agent.py" && fetch release.py "$TOWER/release.py" && fetch tower.py "$TOWER/tower.py" || return 1  # tower.py 後換：新的要用 tower_agent.py、release.py
  printf '%s\n' "$URL" > "$TOWER/url"
  echo "roa-tower: tower.py 裝好了（$TOWER/tower.py）"
  # 一次性雲端 Mac（VM 裡，ROA_DISPOSABLE_VM=1 或 Grok 的映像）建模擬器、Xcode 用的任務帳號；實體 Mac 只印一句、不動
  [ "$(uname -s)" != Darwin ] || python3 "$TOWER/tower.py" job-user
  [ "$NO_REPORT" != --no-report ] || { echo "roa-tower: 照 --no-report 不裝回報用量的 hook"; return 0; }
  [ -d "$HOME/.claude" ] || command -v claude >/dev/null 2>&1 || return 0
  mkdir -p "$DIR" && chmod 700 "$DIR" || return 1
  cp "$TOWER/tower_security.py" "$DIR/tower_security.py.tmp" && mv "$DIR/tower_security.py.tmp" "$DIR/tower_security.py" || return 1
  fetch report.py "$DIR/report.py" || return 1
  printf '%s\n' "$URL" > "$DIR/url"
  python3 "$DIR/report.py" install
}

main && echo "roa-tower: 裝好了" || echo "roa-tower: 沒裝完（看上面哪一步失敗）"
exit 0
