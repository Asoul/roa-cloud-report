#!/usr/bin/env python3
"""Claude Code 雲端 session 的回報程式：把 ~/.claude/projects 底下 transcript（含 subagents）新增的完整行，
用 Mini 的 age 公鑰加密後 POST 到收件匣（類型 transcript）。只用 Python 標準庫、age、curl。

  report.py hook      Stop／SessionEnd hook 用：在背景跑 send，自己馬上結束，不卡 session
  report.py send      送一次：掃描、加密、POST，成功才記下每個檔送到的 offset；失敗下次補送
  report.py status    印出每個檔送到哪裡、最近的紀錄
  report.py install   把 hook 寫進 ~/.claude/settings.json（install.sh 會叫）

key：先照舊不帶，雲端環境的 network secret 會在 proxy 補上 X-Inbox-Key。回 401（這個環境沒設 network secret）
而且有報到換來的 key（~/.roa-tower/key，tower.py enroll 寫的；權限要是 600、自己的檔且同一個 https Tower 才用）就改帶它重送，
記在 auth，之後直接帶；它也 401（被撤、過期）就再試一次不帶。測試時可用環境變數 CLOUD_INBOX_KEY 自己帶。key 都經 curl 的
stdin 設定檔送，不進 argv、不寫 log。收件匣網址由 install.sh 寫進 ~/.claude/cloud-inbox/url，
或用 CLOUD_INBOX_URL 指定。其他環境變數：
CLOUD_INBOX_PROJECTS（預設 ~/.claude/projects）、CLOUD_INBOX_HOME（狀態與 log，預設 ~/.claude/cloud-inbox）。

加密內容（明文，加密前 gzip）：一行 MAGIC、一行 JSON header（host、sent_at、entries：path、offset、length、
sha256），後面接各段原始位元組。age 的 STREAM 加密會發現被改或被截斷。
"""
from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import re
import secrets
import stat
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

PUBLIC_KEY = "age1q4twhsqcfmesp4m06n59vtckglqlmt458ntr6a2selw8vd4lhfjs8ts2md"
MAGIC = b"ROA-CLOUD-INBOX 1\n"
TYPE = "transcript"  # 收件匣依寫入 key 決定能不能寫這個類型、每日限量多少；超量回 429，offset 不前進，之後補送
HOME = Path(os.environ.get("CLOUD_INBOX_HOME", Path.home() / ".claude/cloud-inbox"))
PROJECTS = Path(os.environ.get("CLOUD_INBOX_PROJECTS", Path.home() / ".claude/projects"))
STATE = HOME / "state.json"
LOG = HOME / "report.log"
URL_FILE = HOME / "url"  # install.sh 寫入的收件匣網址
AUTH = HOME / "auth"  # "key-file"：這個環境沒有 network secret，改帶報到的 key
KEY_FILE = Path(os.environ.get("TOWER_HOME") or Path.home() / ".roa-tower") / "key"  # tower.py enroll 換來的（0600）
KEY_RE = re.compile(r"\A[A-Za-z0-9_-]{16,200}\Z")
URL = (os.environ.get("CLOUD_INBOX_URL") or (URL_FILE.read_text() if URL_FILE.exists() else "")).strip().rstrip("/")
CHUNK = 8 * 1024 * 1024  # 一次最多送多少明文；單行比這大就自己一包
MAX_LINE = 24 * 1024 * 1024  # 比這大的單行收件匣收不下，停在那個檔
TIMEOUT = 60


def log(message: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as fh:
        fh.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {message}\n")


def load_state() -> dict:
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    state.setdefault("offsets", {})
    if not state.get("host"):
        state["host"] = secrets.token_hex(16)  # 第一次送才產生，所以 setup script 的快照不會讓每台 VM 同一個
    return state


def save_state(state: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, STATE)


def pending(state: dict) -> list[tuple[str, int, bytes]]:
    """(相對路徑, offset, 新增的完整行) 依檔名排序；每段不超過 CHUNK，除非單行就比 CHUNK 大。"""
    out = []
    for path in sorted(PROJECTS.rglob("*.jsonl")) if PROJECTS.is_dir() else []:
        rel = path.relative_to(PROJECTS).as_posix()
        offset = int(state["offsets"].get(rel, 0))
        try:
            size = path.stat().st_size
            if size < offset:
                log(f"skip {rel}: 檔案變短（{size} < {offset}），不再送這個檔")
                continue
            if size == offset:
                continue
            with path.open("rb") as fh:
                fh.seek(offset)
                data = fh.read(CHUNK)
                end = data.rfind(b"\n")
                if end < 0:  # 還沒寫完一行，或一行比 CHUNK 大
                    data += fh.read(max(0, MAX_LINE - len(data)))
                    end = data.find(b"\n")
                    if end < 0:
                        if len(data) >= MAX_LINE:
                            log(f"skip {rel}: offset {offset} 的單行超過 {MAX_LINE} bytes")
                        continue
                out.append((rel, offset, data[: end + 1]))
        except OSError as e:
            log(f"skip {rel}: {type(e).__name__}: {e}")
    return out


def batches(parts: list[tuple[str, int, bytes]]) -> list[list[tuple[str, int, bytes]]]:
    out: list[list[tuple[str, int, bytes]]] = [[]]
    size = 0
    for part in parts:
        if out[-1] and size + len(part[2]) > CHUNK:
            out.append([])
            size = 0
        out[-1].append(part)
        size += len(part[2])
    return [b for b in out if b]


def bundle(host: str, parts: list[tuple[str, int, bytes]]) -> bytes:
    header = {"host": host, "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "entries": [{"path": rel, "offset": offset, "length": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                          for rel, offset, data in parts]}
    return gzip.compress(MAGIC + json.dumps(header).encode() + b"\n" + b"".join(d for _, _, d in parts), mtime=0)


def enrolled_key() -> str:
    """報到換來的 key；只送到 https 且同一個 Tower，檔案要是自己的一般檔、權限 600、內容像 key。值不寫 log。"""
    try:
        info = KEY_FILE.lstat()
        tower_url = KEY_FILE.parent / "url"
        same_site = not tower_url.exists() or tower_url.read_text().strip().rstrip("/") == URL.rstrip("/")
    except OSError:
        return ""
    if not URL.startswith("https://") or not same_site:
        log(f"不用 {KEY_FILE}：收件匣網址不是 https 或和 {tower_url} 不同站")
        return ""
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        log(f"不用 {KEY_FILE}：不是自己的一般檔或權限不是 600（{stat.filemode(info.st_mode)}）")
        return ""
    try:
        key = KEY_FILE.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return ""
    if not KEY_RE.match(key):
        log(f"不用 {KEY_FILE}：內容不像 key")
        return ""
    return key


def upload(ciphertext: bytes, key: str) -> tuple[int, str, str]:
    """POST 一次，回傳 (HTTP 狀態碼, body, 錯誤說明)；curl 失敗狀態碼是 0。"""
    with tempfile.NamedTemporaryFile(dir=HOME, suffix=".age") as fh:
        fh.write(ciphertext)
        fh.flush()
        config = [f'url = "{URL.rstrip("/")}/v1/upload/{TYPE}"', f'data-binary = "@{fh.name}"', 'header = "Content-Type: application/octet-stream"']
        if key:
            config.append(f'header = "X-Inbox-Key: {key}"')
        done = subprocess.run(["curl", "-sS", "--max-time", str(TIMEOUT), "-w", "\n%{http_code}", "-K", "-"],
                              input="\n".join(config) + "\n", capture_output=True, text=True, timeout=TIMEOUT + 10)
    body, _, code = done.stdout.rpartition("\n")
    status = int(code) if code.isdigit() and not done.returncode else 0
    return status, body, f"curl {done.returncode} HTTP {code or '-'} {body[:200]} {done.stderr.strip()[:200]}"


def post(ciphertext: bytes) -> str:
    """POST 密文，回傳收件匣給的 id；失敗丟 RuntimeError。帶哪把 key 見檔頭；換了就記進 AUTH。"""
    key = os.environ.get("CLOUD_INBOX_KEY", "")
    if key:
        tries = [key]
    else:
        use_file = AUTH.exists() and AUTH.read_text().strip() == "key-file"
        tries = ["file", ""] if use_file else ["", "file"]
    error = ""
    for i, how in enumerate(tries):
        sent_key = enrolled_key() if how == "file" else how
        if how == "file" and not sent_key:
            continue
        status, body, error = upload(ciphertext, sent_key)
        if status == 201:
            blob_id = str(json.loads(body)["id"])
            if not key:
                mode = "key-file" if how == "file" else "proxy"
                if (AUTH.read_text().strip() if AUTH.exists() else "proxy") != mode:
                    AUTH.write_text(mode + "\n")
                    log(f"改帶報到的 key（{KEY_FILE}）" if how == "file" else "改回 network secret（不帶 key）")
            return blob_id
        if status != 401 or i == len(tries) - 1:
            break
        if how == "file":
            log("報到的 key 被拒（401，被撤或過期；要重新報到：tower.py enroll），改試不帶 key")
    raise RuntimeError(f"upload 失敗：{error}")


def send() -> int:
    HOME.mkdir(parents=True, exist_ok=True)
    if not shutil.which("age") or not shutil.which("curl") or not URL:
        log("找不到 age、curl 或收件匣網址，先跑 install.sh")
        return 1
    with (HOME / "send.lock").open("w") as lock:
        deadline = time.monotonic() + 120  # 前一次還在送就等它，送完再補這輪新增的
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    log("前一次 send 還在跑，這次略過")
                    return 0
                time.sleep(1)
        state = load_state()
        sent, groups = 0, batches(pending(state))
        while groups:
            group = groups.pop(0)
            plain = bundle(state["host"], group)
            done = subprocess.run(["age", "-r", PUBLIC_KEY], input=plain, capture_output=True, timeout=TIMEOUT)
            if done.returncode:
                log(f"age 加密失敗：{done.stderr.decode(errors='replace')[:200]}")
                return 1
            try:
                blob = post(done.stdout)
            except (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
                log(str(e))
                save_state(state)
                return 1
            for rel, offset, data in group:
                state["offsets"][rel] = offset + len(data)
            save_state(state)
            sent += sum(len(d) for _, _, d in group)
            log(f"sent {blob} files={len(group)} bytes={sum(len(d) for _, _, d in group)}")
            if not groups:  # 比 CHUNK 大的檔這輪只送了一段，接著送
                groups = batches(pending(state))
        if not sent:
            save_state(state)
        return 0


def hook() -> int:
    """hook 的 stdin 是事件 JSON；記一行就在背景送，自己馬上回 0。"""
    try:
        event = json.load(sys.stdin).get("hook_event_name", "?")
    except (ValueError, AttributeError):
        event = "?"
    log(f"hook {event}")
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "send"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return 0


def install() -> int:
    settings_path = Path.home() / ".claude/settings.json"
    try:
        settings = json.loads(settings_path.read_text())
    except (OSError, ValueError):
        settings = {}
    command = f"{sys.executable} {Path(__file__).resolve()} hook"
    hooks = settings.setdefault("hooks", {})
    for event in ("Stop", "SessionEnd"):
        groups = hooks.setdefault(event, [])
        if not any(h.get("command") == command for g in groups for h in g.get("hooks", [])):
            groups.append({"hooks": [{"type": "command", "command": command, "timeout": 10}]})
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings, indent=2) + "\n")
    print(f"hook 已寫入 {settings_path}")
    return 0


def status() -> int:
    state = load_state()
    print(json.dumps({"url": URL, "projects": str(PROJECTS), "host": state["host"], "offsets": state["offsets"]}, indent=1))
    if LOG.exists():
        print("".join(LOG.read_text().splitlines(keepends=True)[-20:]), end="")
    return 0


if __name__ == "__main__":
    commands = {"hook": hook, "send": send, "status": status, "install": install}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    sys.exit(commands[sys.argv[1]]())
