#!/bin/sh
# 在 Claude Code 雲端環境裝回報程式：Setup script 貼一行
#   curl -fsSL https://raw.githubusercontent.com/Asoul/roa-cloud-report/main/install.sh | sh -s -- <收件匣網址>
# 裝 age（apt）、下載 report.py 到 ~/.claude/cloud-inbox/、記下網址、把 Stop／SessionEnd hook 寫進 ~/.claude/settings.json。
# 任何一步失敗都只印出來、照樣結束碼 0：setup script 失敗會讓 session 開不起來，回報不能拖垮工作。
set -u
URL="${1:-}"
BASE="${CLOUD_INBOX_BASE:-https://raw.githubusercontent.com/Asoul/roa-cloud-report/main}"
DIR="$HOME/.claude/cloud-inbox"

main() {
  [ -n "$URL" ] || { echo "cloud-inbox: 少了收件匣網址（install.sh <網址>）"; return 1; }
  if ! command -v age >/dev/null 2>&1; then
    SUDO=""
    [ "$(id -u)" = 0 ] || SUDO="sudo -n"
    $SUDO apt-get update -qq >/dev/null && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq age >/dev/null \
      || { echo "cloud-inbox: apt 裝 age 失敗"; return 1; }
  fi
  mkdir -p "$DIR" && chmod 700 "$DIR" || return 1
  curl -fsSL --max-time 60 "$BASE/report.py" -o "$DIR/report.py.tmp" && mv "$DIR/report.py.tmp" "$DIR/report.py" \
    || { echo "cloud-inbox: 下載 report.py 失敗"; return 1; }
  printf '%s\n' "$URL" > "$DIR/url"
  python3 "$DIR/report.py" install
}

main && echo "cloud-inbox: 裝好了（${DIR}）" || echo "cloud-inbox: 沒裝完，這個 session 不會回報"
exit 0
