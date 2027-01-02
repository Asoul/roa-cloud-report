#!/usr/bin/env python3
"""Claude Code 雲端 session 的回報程式：把 ~/.claude/projects 底下 transcript（含 subagents）新增的完整行，
用 Mini 的 age 公鑰加密後 POST 到收件匣（類型 transcript）。只用 Python 標準庫、age、curl。

  report.py hook      SessionStart／Stop／SessionEnd hook 用：在背景報到、跑 send（SessionStart 只報到），自己馬上結束，不卡 session
  report.py send      送一次：掃描、加密、POST，成功才記下每個檔送到的 offset；失敗下次補送
  report.py retry     send 遇到 429 時在背景啟動，每 10 到 15 分鐘補送，送完、移除程式或到達 RETRY_HOURS 就結束
  report.py status    印出每個檔送到哪裡、最近的紀錄
  report.py install   把 hook 寫進 ~/.claude/settings.json（install.sh 會叫）
  report.py install-codex
                      Codex 雲端：在 ~/.profile 加一段，每個 `bash -lc` 指令有 CODEX_THREAD_ID 時在背景跑 tick（Codex 的 agent 在容器外、
                      ~/.codex 唯讀、容器裡沒有 rollout，hook 和送紀錄都做不到；紀錄由 Mini 照 thread 編號向 Codex 讀）
  report.py tick      Codex 雲端每個指令：這個 thread 第一次報 start，之後最多 5 分鐘報一次 beat，其餘什麼都不做
  report.py grok-start  Grok 雲端（install.sh --grok，環境的 start 開機時跑）：背景開 grok-watch，讀 VM metadata 報到 agent、
                      一輪進行中每 5 分鐘心跳、一輪結束報 end（README「Grok 開機報到」）
  report.py checkin <install|start|beat|end> [session] [cwd]
                      向 Tower 報到這台機器或這個 session（POST /v1/checkin）：只送平台、機器編號、session、環境名、repo，
                      不送對話內容。install.sh 裝好時報 install；Claude 的 hook 在 SessionStart 報 start、Stop 報 beat、SessionEnd 報 end

key：先照舊不帶，雲端環境的 network secret 會在 proxy 補上 X-Inbox-Key。回 401（這個環境沒設 network secret）
而且有報到換來的 key（~/.roa-tower/key，tower.py enroll 寫的；權限要是 600、自己的檔且同一個 https Tower 才用）就改帶它重送，
記在 auth，之後直接帶；它也 401（被撤、過期）就再試一次不帶。測試時可用環境變數 CLOUD_INBOX_KEY 自己帶。key 都經 curl 的
stdin 設定檔送，不進 argv、不寫 log。收件匣網址由 install.sh 寫進 ~/.claude/cloud-inbox/url，
或用 CLOUD_INBOX_URL 指定。其他環境變數：
CLOUD_INBOX_PROJECTS（預設 ~/.claude/projects；底下 Tower HQ 測試串的專案目錄一律不送）、CLOUD_INBOX_HOME（狀態與 log，預設 ~/.claude/cloud-inbox）、
CLOUD_INBOX_ENV（報到時帶的環境名，選填）。

加密內容（明文，加密前 gzip）：一行 MAGIC、一行 JSON header（host、sent_at、entries：path、offset、length、
sha256），後面接各段原始位元組。age 的 STREAM 加密會發現被改或被截斷。
"""
from __future__ import annotations

import base64
import fcntl
import gzip
import hashlib
import json
import os
import random
import re
import secrets
import stat
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from collections.abc import Iterable, Iterator
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tower_security as security  # noqa: E402

PUBLIC_KEY = "age1q4twhsqcfmesp4m06n59vtckglqlmt458ntr6a2selw8vd4lhfjs8ts2md"
MAGIC = b"ROA-CLOUD-INBOX 1\n"
TYPE = "transcript"  # 收件匣依寫入 key 決定能不能寫這個類型、暫存最多放多少；滿了回 429，offset 不前進，Mini 收走後補送
HOME = Path(os.environ.get("CLOUD_INBOX_HOME") or Path.home() / ".claude/cloud-inbox")  # 未設或空字串都用預設，同 tower_agent.REPORT
PROJECTS = Path(os.environ.get("CLOUD_INBOX_PROJECTS") or Path.home() / ".claude/projects")
STATE = HOME / "state.json"
LOG = HOME / "report.log"
URL_FILE = HOME / "url"  # install.sh 寫入的收件匣網址
LOCAL_AGE = Path(__file__).resolve().parent / "age"  # 沒 root 裝不了系統 age 時，install.sh 從官方發行包放在本檔旁邊
PLATFORM = os.environ.get("CLOUD_INBOX_PLATFORM", "")  # 報到時帶；Codex 的 hook 指令帶 codex，其餘是 claude
PLATFORM = PLATFORM if PLATFORM in ("claude", "codex", "grok") else "claude"
AUTH = HOME / "auth"  # "key-file"：這個環境沒有 network secret，改帶報到的 key
KEY_FILE = Path(os.environ.get("TOWER_HOME") or Path.home() / ".roa-tower") / "key"  # tower.py enroll 換來的（0600）
URL = (os.environ.get("CLOUD_INBOX_URL") or (URL_FILE.read_text() if URL_FILE.exists() else "")).strip().rstrip("/")
CHUNK = 8 * 1024 * 1024  # 一次最多送多少明文；單行比這大就自己一包
MAX_BATCH_FILES = 1024  # 合法相對路徑最多 500 字元，header 連同雜湊與 offset 小於 Mini 的 1 MiB 上限
MAX_LINE = 24 * 1024 * 1024  # 比這大的單行收件匣收不下，停在那個檔
TIMEOUT = 60
RETRY_SECONDS = 600  # 收件匣 429 回的 Retry-After；Mini 每 10 分鐘收一次
RETRY_HOURS = 72  # Mini 停這麼久還沒收就不等了，下一次 hook 再送
HQ_CHAT = re.compile(r"(?:\A|-)hq-chat-[0-9a-f]{32}\Z")  # HQ 測試串的 Claude 在 TOWER_HOME/agent/hq-chat-<32 hex> 跑，專案目錄名由 cwd 轉成，結尾相同：整個略過，原檔留給同串 --resume


class InboxFull(RuntimeError):
    """這個帳號的暫存滿了，等 Mini 收（429）：offset 沒前進，之後從同一個位置接著送。"""


def log(message: str) -> None:
    try:  # Codex 任務的沙箱可能不准寫 HOME：記不了就算了，不能讓報到失敗
        HOME.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as fh:
            fh.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {message}\n")
    except OSError:
        pass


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
    staged = tempfile.NamedTemporaryFile(mode="w", dir=STATE.parent, prefix=".state.", delete=False)
    try:
        with staged:
            staged.write(json.dumps(state, indent=1, sort_keys=True))
        os.replace(staged.name, STATE)
    finally:
        Path(staged.name).unlink(missing_ok=True)


def init_state() -> dict:
    """讀既有 state.json；還沒有就持短鎖建立，避免並發的 checkin 與 send 產生不同 host 或覆寫 offsets。"""
    STATE.parent.mkdir(parents=True, exist_ok=True)
    with (STATE.parent / "state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load_state()
        if not STATE.exists():
            save_state(state)
        return state


def complete_lines(fh, rel: str, offset: int) -> bytes:
    info = os.fstat(fh.fileno())
    if not stat.S_ISREG(info.st_mode):
        return b""
    if info.st_size < offset:
        log(f"skip {rel}: 檔案變短（{info.st_size} < {offset}），不再送這個檔")
    if info.st_size <= offset:
        return b""
    fh.seek(offset)
    data = fh.read(CHUNK)
    end = data.rfind(b"\n")
    if end < 0:
        data += fh.read(max(0, MAX_LINE - len(data)))
        end = data.find(b"\n")
        if end < 0 and len(data) >= MAX_LINE:
            log(f"skip {rel}: offset {offset} 的單行超過 {MAX_LINE} bytes")
    return data[:end + 1]


def pending(state: dict) -> Iterator[tuple[str, int, bytes]]:
    """依檔名排序，只從選取的專案目錄與實際開啟的一般檔案讀取。"""
    if not PROJECTS.is_dir() or PROJECTS.is_symlink() or any(HQ_CHAT.search(part) for part in PROJECTS.resolve().parts):
        return
    rootfd = os.open(PROJECTS, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for directory, dirs, names, parentfd in os.fwalk(".", dir_fd=rootfd, follow_symlinks=False):
            dirs[:] = sorted(d for d in dirs if not HQ_CHAT.search(d))
            for name in sorted(names):
                if not name.endswith(".jsonl"):
                    continue
                rel = (Path(directory) / name).as_posix()
                offset = int(state["offsets"].get(rel, 0))
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parentfd)
                    with os.fdopen(fd, "rb") as fh:
                        data = complete_lines(fh, rel, offset)
                    if data:
                        yield rel, offset, data
                except OSError as e:
                    log(f"skip {rel}: {type(e).__name__}: {e}")
    finally:
        os.close(rootfd)


def batches(parts: Iterable[tuple[str, int, bytes]]) -> Iterator[list[tuple[str, int, bytes]]]:
    group, size = [], 0
    for part in parts:
        if group and (len(group) >= MAX_BATCH_FILES or size + len(part[2]) > CHUNK):
            yield group
            group, size = [], 0
        group.append(part)
        size += len(part[2])
    if group:
        yield group


def bundle(host: str, parts: list[tuple[str, int, bytes]]) -> bytes:
    header = {"host": host, "sent_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "entries": [{"path": rel, "offset": offset, "length": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                          for rel, offset, data in parts]}
    return gzip.compress(MAGIC + json.dumps(header).encode() + b"\n" + b"".join(d for _, _, d in parts), mtime=0)


def enrolled_key() -> str:
    """報到換來的 key；只送到 https 且同一個 Tower，檔案要是自己的一般檔、權限 600、內容像 key。值不寫 log。"""
    try:
        return security.file_key(KEY_FILE, URL)
    except FileNotFoundError:
        return ""
    except (ValueError, OSError) as e:
        log(f"不用報到的 key：{e}")
        return ""


def upload(ciphertext: bytes, key: str, path: str = f"/v1/upload/{TYPE}", content_type: str = "application/octet-stream",
           timeout: int = TIMEOUT) -> tuple[int, str, str]:
    """POST 一次，回傳 (HTTP 狀態碼, body, 錯誤說明)；curl 失敗狀態碼是 0。"""
    try:
        fh = tempfile.NamedTemporaryFile(dir=HOME, suffix=".age")
    except OSError:
        fh = tempfile.NamedTemporaryFile(suffix=".age")
    with fh:
        fh.write(ciphertext)
        fh.flush()
        config = [f'url = "{security.https_origin(URL)}{path}"', f'data-binary = "@{fh.name}"', f'header = "Content-Type: {content_type}"']
        if key:
            config.append(f'header = "X-Inbox-Key: {key}"')
        done = subprocess.run(["curl", "-q", "--proto", "=https", "-sS", "--max-time", str(timeout), "-w", "\n%{http_code}", "-K", "-"],
                              input="\n".join(config) + "\n", capture_output=True, text=True, timeout=timeout + 10)
    body, _, code = done.stdout.rpartition("\n")
    status = int(code) if code.isdigit() and not done.returncode else 0
    return status, body, f"curl {done.returncode} HTTP {code or '-'} {body[:200]} {done.stderr.strip()[:200]}"


def post(ciphertext: bytes) -> str:
    """POST 密文，回傳收件匣給的 id；失敗丟 RuntimeError。帶哪把 key 見檔頭；換了就記進 AUTH。"""
    key = os.environ.get("CLOUD_INBOX_KEY", "")
    if key:
        tries = [security.static_key(key, URL)]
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
    raise (InboxFull if status == 429 else RuntimeError)(f"upload 失敗：{error}")


def background(*command: str) -> None:
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *command], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def retry() -> int:
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / "retry.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        log(f"收件匣暫存滿了，等 Mini 收，每 10 到 15 分鐘再送一次，最多 {RETRY_HOURS} 小時")
        end = time.time() + RETRY_HOURS * 3600
        while (delay := RETRY_SECONDS + random.randrange(300)) <= end - time.time():
            time.sleep(delay)  # 錯開，不要每台同時送
            if time.time() > end:  # VM 休眠後才醒來
                break
            if not Path(__file__).is_file() or send(retrying=True) == 0:
                return 0
        return 1


def send(*, retrying: bool = False) -> int:
    HOME.mkdir(parents=True, exist_ok=True)
    age = shutil.which("age") or (str(LOCAL_AGE) if os.access(LOCAL_AGE, os.X_OK) else "")
    if not age or not shutil.which("curl") or not URL:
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
        state = init_state()
        sent = 0
        while True:
            before = sent
            for group in batches(pending(state)):
                plain = bundle(state["host"], group)
                done = subprocess.run([age, "-r", PUBLIC_KEY], input=plain, capture_output=True, timeout=TIMEOUT)
                if done.returncode:
                    log(f"age 加密失敗：{done.stderr.decode(errors='replace')[:200]}")
                    return 1
                try:
                    blob = post(done.stdout)
                except (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
                    log(str(e))
                    save_state(state)
                    if isinstance(e, InboxFull) and not retrying:
                        background("retry")
                    return 1
                for rel, offset, data in group:
                    state["offsets"][rel] = offset + len(data)
                save_state(state)
                sent += sum(len(d) for _, _, d in group)
                log(f"sent {blob} files={len(group)} bytes={sum(len(d) for _, _, d in group)}")
            if before == sent:
                break
        if not sent:
            save_state(state)
        return 0


CHECKIN_EVENTS = {"SessionStart": "start", "Stop": "beat", "SessionEnd": "end"}
REPO_RE = re.compile(r"[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?\Z")


def hook_input() -> tuple[str, str, str]:
    """hook 的 stdin 事件 JSON：(事件名, session_id, cwd)；讀不到的是空字串。"""
    try:
        data = json.load(sys.stdin)
    except (ValueError, OSError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    event, session, cwd = (str(data.get(k) or "") for k in ("hook_event_name", "session_id", "cwd"))
    return event, session, cwd


def repo_of(cwd: str) -> str:
    """cwd 所在 git repo 的 origin，只留 owner/name（網址裡的帳密和主機都不送）。"""
    if not cwd:
        return ""
    try:
        done = subprocess.run(["git", "-C", cwd, "config", "--get", "remote.origin.url"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    m = REPO_RE.search(done.stdout.strip())
    return m.group(1)[:120] if m else ""


def checkin(event: str, session: str = "", cwd: str = "", machine: str = "", *, env: str | None = None, repo: str | None = None) -> int:
    """POST /v1/checkin：報到這台機器（install）或這個 session（start、beat、end）；帶哪把 key 同 post()，失敗只記 log、回 1。
    install 用一次性的機器編號：setup script 的快照會被很多台 VM 共用，state 的 host 要等各台第一次用到才產生。"""
    if not URL:
        log("checkin：沒有收件匣網址，先跑 install.sh")
        return 1
    if event == "install":
        machine = secrets.token_hex(16)
    elif not machine:
        machine = init_state()["host"]
    body = {"event": event, "platform": PLATFORM, "machine": machine, "session": session[:100],
            "env": (os.environ.get("CLOUD_INBOX_ENV", "") if env is None else env)[:120],
            "repo": repo_of(cwd or os.getcwd()) if repo is None else repo[:120]}
    error = "沒有可用的 key"
    try:
        key = os.environ.get("CLOUD_INBOX_KEY", "")
        if key:
            tries = [security.static_key(key, URL)]
        else:
            use_file = AUTH.exists() and AUTH.read_text().strip() == "key-file"
            tries = [enrolled_key(), ""] if use_file else ["", enrolled_key()]
        for sent in dict.fromkeys(tries):  # 沒有報到的 key 時兩個都是空字串，只試一次
            status, _, error = upload(json.dumps(body).encode(), sent, "/v1/checkin", "application/json", 20)
            if status in (200, 201):
                log(f"checkin {event} {session or '-'} ok")
                return 0
            if status != 401:
                break
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        error = f"{type(e).__name__}: {e}"
    log(f"checkin {event} 失敗：{error}")
    return 1


# Grok Build 雲端（README「Grok 開機報到」）：沒有 SessionStart／SessionEnd hook，環境的 start 在開機時跑 install.sh --grok，
# 它叫 grok-start 在背景開 grok-watch。VM 的 metadata socket 有 agent id、來源、repo；turn/id 只在一輪進行中才有。
GROK_SOCKET = os.environ.get("CURSOR_AGENT_SOCKET") or "/run/cursor/api.sock"
GROK_POLL = 60  # 每分鐘看一次這輪還在不在
GROK_BEAT = 300  # 一輪進行中每 5 分鐘心跳。我們加的：Mini 的「正在跑」看 SESSION_IDLE_MS，5 分鐘夠細、一天一台最多 288 次寫入
GROK_HOURS = 7 * 24  # VM 睡著時程序就沒了；保險上限
GROK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")
GROK_TEXT_RE = re.compile(r"[^\x00-\x1f\x7f]{0,300}")


def grok_meta(name: str) -> str:
    """讀 VM metadata 一個值（文件：docs.grok.com cloud-agent/metadata）；讀不到、格式怪的回空字串。"""
    try:
        done = subprocess.run(["curl", "-q", "-fsS", "--max-time", "5", "--unix-socket", GROK_SOCKET,
                               f"http://cursor-agent/v1/meta-data/{name}"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    value = done.stdout.strip() if done.returncode == 0 else ""
    if value.startswith("{"):  # 文件只給 curl 範例；回 JSON 時取 value 欄
        try:
            value = str(json.loads(value).get("value") or "")
        except (ValueError, AttributeError):
            value = ""
    return value if GROK_TEXT_RE.fullmatch(value) else ""


GROK_HOOKS_RE = re.compile(r"Last installed by agent (bc-[0-9a-f-]{36})\b")


def grok_agent() -> tuple[str, str, str]:
    """(agent id, 來源, repo owner/name)。Linux 讀 metadata socket。macOS 沒有 socket（2027-01-02 實測 /run 不存在），
    改讀 Grok 在 agent 開始工作時裝 git hook 寫的 ~/.cursor/agent-hooks/<repo 路徑的 base64>/README.md；沒 repo 的 session 沒有。"""
    agent = grok_meta("agent/id")
    if agent:
        m = REPO_RE.search(grok_meta("workspace/repo-url"))
        return agent, grok_meta("agent/source").lower(), m.group(1)[:120] if m else ""
    best = (0.0, "", "")
    for readme in (Path.home() / ".cursor/agent-hooks").glob("*/README.md"):
        name = readme.parent.name.replace("-", "+").replace("_", "/")
        try:
            m = GROK_HOOKS_RE.search(readme.read_text(errors="replace")[:8000])
            when, path = readme.stat().st_mtime, base64.b64decode(name + "=" * (-len(name) % 4)).decode()
        except (OSError, ValueError):
            continue
        if m and when > best[0]:
            best = (when, m.group(1), path)
    return best[1], "", repo_of(best[2]) if best[2].startswith("/") else ""


def grok_start() -> int:
    """install.sh --grok 叫的：背景開 grok-watch，自己馬上結束，不拖住 agent 開機。"""
    HOME.mkdir(parents=True, exist_ok=True)
    background("grok-watch")
    return 0


def grok_watch(sleep=time.sleep, now=time.time) -> int:
    """報到這個 Grok agent（start），一輪進行中每 GROK_BEAT 秒心跳（beat），一輪結束報 end、下一輪再 beat。
    同一台只跑一個（鎖）。讀不到 turn/id（macOS 沒有 metadata socket）時不分輪，開著就每 GROK_BEAT 秒心跳；結束由 Mini 輪詢報。"""
    HOME.mkdir(parents=True, exist_ok=True)
    with (HOME / "grok-watch.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        agent, source, repo = "", "", ""
        for _ in range(36):  # socket 剛開機可能還沒好（文件說重試）；macOS 的 hook 說明檔在 agent 開始工作才寫，最多等 3 分鐘
            agent, source, repo = grok_agent()
            if agent:
                break
            sleep(5)
        session = agent if GROK_ID_RE.fullmatch(agent) else ""
        env = (source or "grok")[:40]
        log(f"grok-watch：agent {session or '(找不到 id)'} 來源 {source or '-'} repo {repo or '-'}")
        checkin("start", session, env=env, repo=repo)
        last_turn = grok_meta("turn/id") if session else ""
        running, seen_turn, last = True, bool(last_turn), now()
        deadline = now() + GROK_HOURS * 3600
        while now() < deadline:
            sleep(GROK_POLL)
            turn = grok_meta("turn/id") if session else ""
            seen_turn = seen_turn or bool(turn)
            if turn or not seen_turn:  # 這輪還在，或根本讀不到 turn（不分輪，只心跳）
                if not running or turn != last_turn or now() - last >= GROK_BEAT:
                    checkin("beat", session, env=env, repo=repo)
                    running, last, last_turn = True, now(), turn
            elif running:
                checkin("end", session, env=env, repo=repo)
                running, last_turn = False, ""
    return 0


def hook() -> int:
    """hook 的 stdin 是事件 JSON；記一行就在背景報到、送，自己馬上回 0（SessionStart 只報到，不送）。"""
    event, session, cwd = hook_input()
    log(f"hook {event or '?'}")
    if event in CHECKIN_EVENTS:
        background("checkin", CHECKIN_EVENTS[event], session, cwd)
    if event != "SessionStart":
        background("send")
    return 0


def read_settings(path: Path) -> dict | None:
    """讀 JSON 物件設定檔；不存在是空的，壞掉或連結失效印出原因並回 None（不改原檔）。"""
    try:
        settings = json.loads(path.read_text())
        if not isinstance(settings, dict):
            raise ValueError("最外層必須是 JSON 物件")
        return settings
    except FileNotFoundError:
        if path.is_symlink():
            print(f"設定檔連結失效，未修改 {path}", file=sys.stderr)
            return None
        return {}
    except (OSError, ValueError) as e:
        print(f"無法讀取設定檔，未修改 {path}（{e}）", file=sys.stderr)
        return None


def write_atomic(path: Path, text: str) -> bool:
    """寫到連結指向的檔（保留 symlink），先寫暫存再換。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        target = path.resolve()
        staged = tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False)
        try:
            with staged:
                staged.write(text)
            os.replace(staged.name, target)
        finally:
            Path(staged.name).unlink(missing_ok=True)
        return True
    except OSError as e:
        print(f"無法寫入設定檔 {path}（{e}）", file=sys.stderr)
        return False


def add_hook(hooks: dict, event: str, command: str, timeout: int) -> int:
    """同一指令已在就沿用，沒有就加在最後；回傳它是這個事件的第幾組（Codex 的信任紀錄用組號）。"""
    groups = hooks.setdefault(event, [])
    for i, group in enumerate(groups):
        if any(h.get("command") == command for h in group.get("hooks", [])):
            return i
    groups.append({"hooks": [{"type": "command", "command": command, "timeout": timeout}]})
    return len(groups) - 1


def install() -> int:
    settings_path = Path.home() / ".claude/settings.json"
    settings = read_settings(settings_path)
    if settings is None:
        return 1
    command = f"{sys.executable} {Path(__file__).resolve()} hook"
    hooks = settings.setdefault("hooks", {})
    for event in ("SessionStart", "Stop", "SessionEnd"):
        add_hook(hooks, event, command, 10)
    if not write_atomic(settings_path, json.dumps(settings, indent=2) + "\n"):
        return 1
    print(f"hook 已寫入 {settings_path}")
    return 0


PROFILE_MARK = "# roa-cloud-inbox codex"
TICK_SECONDS = 300  # 同一個 thread 最多 5 分鐘報一次 beat；我們加的，不是 Asoul 說的：每個指令都報太吵，列表 60 分內有心跳就算跑著


def install_codex() -> int:
    """~/.profile 加（或換掉舊的）一行：Codex 每個指令跑 `bash -lc`，有 CODEX_THREAD_ID 時在背景 tick，輸出全丟掉不卡指令。
    用 PATH 上的 python3：Codex 的 runtime 換版時 python 的完整路徑會變。"""
    import shlex

    here = Path(__file__).resolve()
    line = (f'[ -z "${{CODEX_THREAD_ID:-}}" ] || (CLOUD_INBOX_PLATFORM=codex CLOUD_INBOX_HOME={shlex.quote(str(here.parent))} '
            f'python3 {shlex.quote(str(here))} tick </dev/null >/dev/null 2>&1 &) {PROFILE_MARK}')
    profile = Path.home() / ".profile"
    try:
        kept = [row for row in profile.read_text().splitlines() if not row.endswith(PROFILE_MARK)]
    except FileNotFoundError:
        kept = []
    except OSError as e:
        print(f"無法讀取 {profile}（{e}）", file=sys.stderr)
        return 1
    if not write_atomic(profile, "\n".join([*kept, line]) + "\n"):
        return 1
    print(f"Codex 每個指令的報到已寫入 {profile}")
    return 0


def tick() -> int:
    """Codex 雲端每個指令叫一次：thread 第一次報 start，之後照 TICK_SECONDS 報 beat。機器編號用這台容器的 session，不寫檔也穩定。"""
    thread = os.environ.get("CODEX_THREAD_ID", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}", thread):
        return 0
    mark = Path(tempfile.gettempdir()) / f"roa-cloud-inbox-{thread}"
    try:
        seen = mark.stat().st_mtime
    except OSError:
        seen = None
    if seen is not None and time.time() - seen < TICK_SECONDS:
        return 0
    try:
        mark.touch()
    except OSError:
        pass
    box = os.environ.get("CODEX_CAAS_SESSION_ID") or os.environ.get("CODEX_ENVIRONMENT_ID") or thread
    return checkin("start" if seen is None else "beat", thread, os.getcwd(), hashlib.sha256(box.encode()).hexdigest()[:32])


def status() -> int:
    state = load_state()
    print(json.dumps({"url": URL, "projects": str(PROJECTS), "host": state["host"], "offsets": state["offsets"]}, indent=1))
    if LOG.exists():
        print("".join(LOG.read_text().splitlines(keepends=True)[-20:]), end="")
    return 0


if __name__ == "__main__":
    commands = {"hook": hook, "send": send, "retry": retry, "status": status, "install": install, "install-codex": install_codex, "tick": tick,
                "grok-start": grok_start, "grok-watch": grok_watch}
    if len(sys.argv) in (3, 4, 5) and sys.argv[1] == "checkin" and sys.argv[2] in ("install", *CHECKIN_EVENTS.values()):
        sys.exit(checkin(*sys.argv[2:]))
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    sys.exit(commands[sys.argv[1]]())
