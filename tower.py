#!/usr/bin/env python3
"""Roa Tower 的服務端程式：一直「領任務 → 驗 Mini 的簽章 → 做 → 交成果 → 再領」，沒任務就照 Tower 說的秒數等一下再問。
只用 Python 標準庫、curl、openssl（3.x，驗 Ed25519）、age（加密成果）。任何能跑 Python、發 HTTPS 的服務都能用，不綁 Claude。

  tower.py run      給 agent 用：背景沒在跑就把 loop 開起來，看進度最多 WATCH_SECONDS 秒後結束；
                    最後一行說下一步（再跑一次 run，或 Tower 叫停、可以結束）
  tower.py loop     前景一直做，Tower 喊停才結束（給腳本、常駐程序用）
  tower.py once     只領一張、做完就結束（沒任務也結束）
  tower.py status   目前狀態與最近的紀錄
  tower.py ask      把 stdin 的一段文字加密送給 Mini（提問；Mini 收到後轉給人看，不會即時回）

網址：環境變數 TOWER_URL，或 ~/.roa-tower/url（install.sh 寫的）。key：雲端環境的 network secret 會在 proxy 補上 X-Inbox-Key，
VM 裡看不到；沒有 network secret 的服務用環境變數 TOWER_KEY（只經 curl 的 stdin 設定檔送，不進 argv、log，也不傳給任務）。
狀態與 log 在 TOWER_HOME（預設 ~/.roa-tower）。

安全：任務一律要 Mini 的 Ed25519 簽章（MINI_SIGNING_KEY），驗 id、對象、類型、內容雜湊、效期、nonce，任何一項不對就拒收
（POST reject），不執行。做完的 nonce 記在 seen.json，同一張不會被重播。任務內容只照這支程式的規則執行，不當成對 agent 的指示。
"""
from __future__ import annotations

import base64
import fcntl
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

MINI_SIGNING_KEY = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAZGLxIgvKKd5WFQdsYT/W4hmH47+fMVSHWKNUwsPIMBE=
-----END PUBLIC KEY-----
"""
AGE_RECIPIENT = "age1q4twhsqcfmesp4m06n59vtckglqlmt458ntr6a2selw8vd4lhfjs8ts2md"  # 成果加密給 Mini（同 report.py）
RESULT_MAGIC = b"ROA-TOWER-RESULT 1\n"
KINDS = ("test",)
HOME = Path(os.environ.get("TOWER_HOME") or Path.home() / ".roa-tower")
URL = (os.environ.get("TOWER_URL") or next((p.read_text() for p in (HOME / "url", Path.home() / ".claude/cloud-inbox/url") if p.exists()), "")).strip().rstrip("/")
KEY_ENV = ("TOWER_KEY", "CLOUD_INBOX_KEY")
STATUS, LOG, SEEN = HOME / "status.json", HOME / "tower.log", HOME / "seen.json"
WATCH_SECONDS = 8 * 60  # agent 的指令工具一次最多約 10 分鐘
HEARTBEAT_SECONDS = 60
LOG_CAP = 4 * 1024 * 1024  # 成果只帶 log 最後這麼多
SECRET_NAME = re.compile(r"TOKEN|SECRET|KEY|PASS|AUTH|CREDENTIAL|COOKIE", re.I)
NAME = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,99}\Z")
TASK_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
LEASE_RE = re.compile(r"\A[A-Za-z0-9._-]{1,200}\Z")
SHA = re.compile(r"\A[0-9a-f]{64}\Z")


class Rejected(Exception):
    """這張任務不能做（簽章、效期、內容不對）。"""


class LeaseLost(Exception):
    """租約沒了（取消、逾時被別人領走），停手、不交成果。"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def log(message: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as fh:
        fh.write(f"{now().isoformat(timespec='seconds')} {message}\n")


def write_status(**fields) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    try:
        status = json.loads(STATUS.read_text())
    except (OSError, ValueError):
        status = {}
    status.update(fields, updated=now().isoformat(timespec="seconds"), pid=os.getpid())
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, ensure_ascii=False, indent=1))
    os.replace(tmp, STATUS)


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


# ---------------------------------------------------------------- HTTP（curl，key 只走 stdin）


def curl_quote(value: str) -> str:
    if any(c in value for c in "\r\n\x00"):
        raise ValueError("curl 設定值含控制字元")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def call(method: str, path: str, body: bytes | None = None, lease: str | None = None, out: Path | None = None,
         timeout: int = 120) -> tuple[int, bytes]:
    config = [f"url = {curl_quote(URL + path)}", f"request = {curl_quote(method)}"]
    key = next((os.environ[name] for name in KEY_ENV if os.environ.get(name)), "")
    if key:
        config.append(f"header = {curl_quote('X-Inbox-Key: ' + key)}")
    if lease:
        config.append(f"header = {curl_quote('X-Tower-Lease: ' + lease)}")
    with tempfile.NamedTemporaryFile(dir=HOME, prefix="body-") as fh:
        if body is not None:
            fh.write(body)
            fh.flush()
            config += [f"data-binary = {curl_quote('@' + fh.name)}", 'header = "Content-Type: application/octet-stream"']
        if out:
            config.append(f"output = {curl_quote(str(out))}")
        done = subprocess.run(["curl", "-sS", "--max-time", str(timeout), "-w", "\n%{http_code}", "-K", "-"],
                              input=("\n".join(config) + "\n").encode(), capture_output=True, timeout=timeout + 15)
    text, _, code = done.stdout.rpartition(b"\n")
    if done.returncode:
        raise OSError(f"{method} {path}: curl {done.returncode} {done.stderr.decode(errors='replace')[:200]}")
    return int(code or 0), text


def call_json(method: str, path: str, payload: dict | None = None, lease: str | None = None) -> tuple[int, dict]:
    code, text = call(method, path, None if payload is None else json.dumps(payload).encode(), lease)
    try:
        return code, json.loads(text or b"{}")
    except ValueError:
        return code, {"error": text[:200].decode(errors="replace")}


# ---------------------------------------------------------------- 驗任務


def verify(task_id: str, envelope: str, account: str) -> tuple[dict, dict]:
    """回傳 (head, body)；不對丟 Rejected。"""
    try:
        data = json.loads(envelope)
        head, body, sig = data["task"], data["body"], base64.b64decode(data["sig"], validate=True)
    except (ValueError, KeyError, TypeError) as e:
        raise Rejected(f"envelope 格式不對：{e}") from e
    if not isinstance(head, dict) or not isinstance(body, dict):
        raise Rejected("envelope 格式不對")
    with tempfile.TemporaryDirectory(dir=HOME) as tmp:
        Path(tmp, "key.pem").write_text(MINI_SIGNING_KEY)
        Path(tmp, "msg").write_bytes(canonical(head))
        Path(tmp, "sig").write_bytes(sig)
        done = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", "key.pem", "-rawin", "-in", "msg", "-sigfile", "sig"],
                              cwd=tmp, capture_output=True, timeout=30)
    if done.returncode:
        if b"Signature Verification Failure" in done.stdout:
            raise Rejected("簽章不對（不是 Mini 簽的，或內容被改過）")
        raise OSError("openssl 無法驗簽（需 OpenSSL 3+）：" + done.stderr.decode(errors="replace")[:200])
    try:
        expires = datetime.fromisoformat(head["expires"])
        issued = datetime.fromisoformat(head["issued"])
    except (KeyError, TypeError, ValueError) as e:
        raise Rejected(f"時間格式不對：{e}") from e
    checks = [
        (head.get("v") == 1, "版本不對"),
        (head.get("id") == task_id, "任務編號和領到的不同"),
        (head.get("to") in (account, "*"), f"對象是 {head.get('to')}，不是 {account}"),
        (head.get("kind") in KINDS, f"不會做 {head.get('kind')} 類的任務"),
        (expires > now(), "過期了"),
        (issued < now() + timedelta(minutes=10), "簽發時間在未來"),
        (hashlib.sha256(canonical(body)).hexdigest() == head.get("body_sha256"), "內容雜湊不合"),
        (isinstance(head.get("nonce"), str) and len(head["nonce"]) >= 16, "nonce 不對"),
        (head.get("nonce") not in seen(), "nonce 用過了（重播）"),
    ]
    for ok, why in checks:
        if not ok:
            raise Rejected(why)
    return head, body


def seen() -> dict:
    try:
        return json.loads(SEEN.read_text())
    except (OSError, ValueError):
        return {}


def remember(nonce: str) -> None:
    """做完（交了成果或拒收）才記：做到一半 VM 重開、重領同一張還能做。"""
    keep = {k: v for k, v in seen().items() if v > time.time() - 60 * 86400}
    keep[nonce] = time.time()
    SEEN.write_text(json.dumps(keep))


# ---------------------------------------------------------------- 做 test


def safe_extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:*") as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(dest, filter="data")
                return
            for member in tar.getmembers():  # Python 3.11 以前沒有 filter：自己擋絕對路徑、..、連結、裝置
                target = (dest / member.name).resolve()
                if not target.is_relative_to(dest.resolve()) or member.islnk() or member.isdev() or (
                        member.issym() and (os.path.isabs(member.linkname) or ".." in Path(member.linkname).parts)):
                    raise Rejected(f"快照裡有不安全的路徑：{member.name}")
            tar.extractall(dest)
    except tarfile.TarError as e:
        raise Rejected(f"快照不安全或損毀：{e}") from e


def toolchain() -> dict:
    out = {"os": " ".join(os.uname()[i] for i in (0, 2, 4))}
    for name, args in (("node", ["--version"]), ("python", ["--version"]), ("go", ["version"]), ("bun", ["--version"])):
        exe = shutil.which("python3" if name == "python" else name)
        if exe:
            try:
                done = subprocess.run([exe, *args], capture_output=True, text=True, timeout=30)
                out[name] = (done.stdout.strip() or done.stderr.strip()).splitlines()[0][:200]
            except (OSError, subprocess.SubprocessError, IndexError):
                pass
    return out


class Beat(threading.Thread):
    """每 HEARTBEAT_SECONDS 續租；租約沒了就叫 on_lost（砍掉跑到一半的測試）。"""

    def __init__(self, task_id: str, lease: str, on_lost, every: float = HEARTBEAT_SECONDS):
        super().__init__(daemon=True)
        self.task_id, self.lease, self.on_lost, self.every = task_id, lease, on_lost, every
        self.done, self.lost, self.stop = threading.Event(), "", False

    def run(self) -> None:
        while not self.done.wait(self.every):
            try:
                code, reply = call_json("POST", f"/v1/tasks/{self.task_id}/heartbeat", lease=self.lease)
            except (OSError, subprocess.SubprocessError) as e:
                log(f"heartbeat {self.task_id} 失敗（下次再試）：{e}")
                continue
            if code == 409:
                self.lost = reply.get("error") or "lease_lost"
                self.on_lost()
                return
            self.stop = self.stop or bool(reply.get("stop"))


def run_ci_test(task_id: str, lease: str, body: dict, attempt: int, lease_seconds: float = 300) -> dict:
    """下載快照、解開、跑指令；回傳成果 header 和 log。租約沒了丟 LeaseLost。"""
    files, command, timeout = body.get("files"), body.get("command"), body.get("timeout")
    env_extra = body.get("env") or {}
    if (not isinstance(files, list) or not files or not isinstance(command, str) or not command.strip()
            or not isinstance(timeout, int) or not 60 <= timeout <= 4 * 3600 or not isinstance(env_extra, dict)
            or not isinstance(body.get("repo"), str) or not NAME.match(body["repo"])):
        raise Rejected("test 內容不對")
    work = HOME / "work" / task_id
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    src = work / "src"
    repo_dir = src / body["repo"]
    try:
        for item in files:
            sha, where = item.get("sha256"), item.get("dir")
            if not (isinstance(sha, str) and SHA.match(sha)) or not (where == "." or re.fullmatch(r"\.\./[a-z0-9][a-z0-9._-]{0,99}", str(where))):
                raise Rejected(f"快照描述不對：{item}")
            archive = work / f"{sha}.tar.gz"
            code, text = call("GET", f"/v1/tasks/{task_id}/files/{sha}", lease=lease, out=archive, timeout=600)
            if code == 409:
                raise LeaseLost("下載快照時租約沒了")
            if code != 200 or hashlib.sha256(archive.read_bytes()).hexdigest() != sha:
                raise OSError(f"下載快照 {sha[:12]} 失敗或內容不合（HTTP {code}）")
            safe_extract(archive, (repo_dir / where).resolve() if where != "." else repo_dir)
            archive.unlink()
        if body.get("git"):  # 只有這一版、沒有歷史的 git repo，給要 git ls-files、origin/main 的測試
            for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.name=tower", "-c", "user.email=tower@invalid",
                         "commit", "-q", "--no-verify", "-m", f"snapshot {body.get('sha', '')}"], ["update-ref", "refs/remotes/origin/main", "HEAD"]):
                subprocess.run(["git", *args], cwd=repo_dir, check=True, capture_output=True, timeout=300)
        env = {k: v for k, v in os.environ.items() if not SECRET_NAME.search(k)}
        env.update({str(k): str(v) for k, v in env_extra.items() if not SECRET_NAME.search(str(k))})
        out_log = work / "test.log"
        began = time.monotonic()
        with out_log.open("wb") as fh:
            proc = subprocess.Popen(["bash", "-c", command], cwd=repo_dir, env=env, stdin=subprocess.DEVNULL, stdout=fh,
                                    stderr=subprocess.STDOUT, start_new_session=True)

            def kill() -> None:
                with_suppress(lambda: os.killpg(proc.pid, signal.SIGKILL))

            beat = Beat(task_id, lease, kill, min(HEARTBEAT_SECONDS, lease_seconds / 3))
            beat.start()
            try:
                code = proc.wait(timeout=timeout)
                status = "passed" if code == 0 else "failed"
            except subprocess.TimeoutExpired:
                kill()
                code, status = proc.wait(), "timeout"
            finally:
                beat.done.set()
        if beat.lost:
            raise LeaseLost(f"跑的時候租約沒了（{beat.lost}）")
        data = out_log.read_bytes()
        tail = data[-LOG_CAP:]
        header = {"task": task_id, "repo": body["repo"], "sha": body.get("sha"), "status": status, "exit_code": code,
                  "seconds": round(time.monotonic() - began, 1), "toolchain": toolchain(), "host": host_id(),
                  "attempt": attempt, "log_bytes": len(data), "log_sha256": hashlib.sha256(tail).hexdigest(),
                  "truncated": len(tail) < len(data), "finished_at": now().isoformat(timespec="seconds")}
        return {"header": header, "log": tail, "stop": beat.stop}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def with_suppress(fn) -> None:
    try:
        fn()
    except (OSError, ProcessLookupError):
        pass


def host_id() -> str:
    path = HOME / "host"
    if not path.exists():
        path.write_text(secrets.token_hex(16))
    return path.read_text().strip()


def seal(header: dict, log_bytes: bytes) -> bytes:
    plain = gzip.compress(RESULT_MAGIC + json.dumps(header).encode() + b"\n" + log_bytes, mtime=0)
    done = subprocess.run(["age", "-r", AGE_RECIPIENT], input=plain, capture_output=True, timeout=120)
    if done.returncode:
        raise OSError("age 加密失敗：" + done.stderr.decode(errors="replace")[:200])
    return done.stdout


def submit(task_id: str, lease: str, sealed: bytes) -> None:
    for wait in (0, 10, 30, 60):
        time.sleep(wait)
        code, text = call("POST", f"/v1/tasks/{task_id}/result", sealed, lease)
        if code == 201:
            return
        if code == 409:
            raise LeaseLost("交成果時租約沒了")
        log(f"交成果 {task_id} HTTP {code} {text[:200]!r}，稍後再試")
    raise OSError(f"交成果 {task_id} 一直失敗")


# ---------------------------------------------------------------- 循環


def once() -> dict:
    """領一張做完。回傳 {"stop", "wait", "did"}。"""
    code, reply = call_json("POST", "/v1/claim", {"kinds": list(KINDS)})
    if code != 200:
        raise OSError(f"領任務失敗：HTTP {code} {reply}")
    task, account = reply.get("task"), str(reply.get("account") or "")
    if reply.get("stop"):
        return {"stop": True, "wait": reply.get("wait", 60), "did": None}
    if not task:
        return {"stop": False, "wait": reply.get("wait", 60), "did": None}
    if not isinstance(task, dict):
        raise ValueError("任務格式不對")
    task_id, lease = str(task.get("id") or ""), str(task.get("lease") or "")
    if not TASK_ID.match(task_id) or not LEASE_RE.match(lease):
        raise ValueError("任務 id 或 lease 格式不對")
    write_status(state="working", task=task_id, task_started=now().isoformat(timespec="seconds"))
    log(f"領到 {task_id}（第 {task.get('attempt')} 次）")
    stop, nonce = False, None
    try:
        head, body = verify(task_id, str(task.get("envelope")), account)
        nonce = head["nonce"]
        result = run_ci_test(task_id, lease, body, int(task.get("attempt") or 1), float(task.get("lease_seconds") or 300))
        submit(task_id, lease, seal(result["header"], result["log"]))
        stop = result["stop"]
        remember(nonce)
        did = f"{task_id} {result['header']['status']}（{result['header']['seconds']} 秒）"
    except Rejected as e:
        log(f"拒收 {task_id}：{e}")
        with_suppress(lambda: call_json("POST", f"/v1/tasks/{task_id}/reject", {"reason": str(e)}, lease))
        if nonce:
            remember(nonce)
        did = f"{task_id} 拒收：{e}"
    except LeaseLost as e:
        log(f"放棄 {task_id}：{e}")
        did = f"{task_id} 放棄：{e}"
    write_status(state="idle", task=None, last=did, done=int(json.loads(STATUS.read_text()).get("done", 0)) + 1)
    log(did)
    return {"stop": stop, "wait": 0, "did": did}


def prereqs() -> int:
    if not URL:
        print("tower: 沒有 Tower 網址（TOWER_URL 或 ~/.roa-tower/url），先跑 install.sh", file=sys.stderr)
        return 2
    for tool in ("curl", "openssl", "age"):
        if not shutil.which(tool):
            print(f"tower: 找不到 {tool}，先跑 install.sh", file=sys.stderr)
            return 2
    return 0


def loop(single: bool = False) -> int:
    if code := prereqs():
        return code
    HOME.mkdir(parents=True, exist_ok=True)
    lock = (HOME / "loop.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("tower: 這台已經有一個 loop 在跑")
        return 0
    write_status(state="idle", loop=True, stopped=False, url=URL)
    log("loop 開始")
    failures = 0
    while True:
        try:
            got = once()
            failures = 0
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            failures += 1
            log(f"出錯（連續第 {failures} 次）：{e}")
            write_status(state="error", error=str(e)[:300])
            got = {"stop": False, "wait": min(600, 30 * 2 ** min(failures, 4)), "did": None}
        if got["stop"]:
            write_status(state="stopped", loop=False, stopped=True)
            log("Tower 喊停，loop 結束")
            return 0
        if single:
            write_status(loop=False)
            return 0
        if got["wait"]:
            write_status(state="waiting" if failures == 0 else "error", next_ask=(now() + timedelta(seconds=got["wait"])).isoformat(timespec="seconds"))
            time.sleep(got["wait"])


def agent_run() -> int:
    """給 agent：確定背景 loop 在跑，看 WATCH_SECONDS 秒的進度，最後一行說下一步。"""
    if code := prereqs():
        return code
    me = Path(__file__).resolve()
    HOME.mkdir(parents=True, exist_ok=True)
    lock, proc = (HOME / "loop.lock").open("a"), None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock, fcntl.LOCK_UN)
        with (HOME / "loop.out").open("a") as out:
            proc = subprocess.Popen([sys.executable, str(me), "loop"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        print("tower: 背景 loop 開起來了")
        time.sleep(3)
    except BlockingIOError:
        print("tower: 背景 loop 在跑")
    finally:
        lock.close()
    if proc is not None and proc.poll():  # 結束碼 0 是 Tower 喊停或別的 loop 先搶到鎖，往下看 status
        print(f"tower: 背景 loop 啟動失敗（結束碼 {proc.returncode}），看 {HOME / 'loop.out'}", file=sys.stderr)
        return 1
    print(f"tower: 看進度最多 {WATCH_SECONDS // 60} 分鐘（指令工具的 timeout 請設 10 分鐘；被提早切斷也沒關係，背景照做）", flush=True)
    deadline, last = time.monotonic() + WATCH_SECONDS, None
    while time.monotonic() < deadline:
        try:
            status = json.loads(STATUS.read_text())
        except (OSError, ValueError):
            status = {}
        line = f"{status.get('state')}｜做完 {status.get('done', 0)} 張｜目前 {status.get('task') or '-'}｜上一張 {status.get('last') or '-'}"
        if line != last:
            print(f"{now().astimezone().strftime('%H:%M:%S')} {line}", flush=True)
            if status.get("state") == "error":
                print(f"（錯誤：{status.get('error')}；loop 會自己重試）", flush=True)
            last = line
        if status.get("stopped"):
            print("Tower 喊停了，這個 session 可以結束。")
            return 0
        time.sleep(15)
    print(f"下一步：再執行 `{sys.executable} {me} run`，一直重複到這裡說可以結束為止（中間不用問人）。")
    return 0


def ask() -> int:
    text = sys.stdin.read().strip()
    if not text or len(text) > 20000:
        print("tower: 提問從 stdin 給，1～20000 字", file=sys.stderr)
        return 2
    HOME.mkdir(parents=True, exist_ok=True)
    header = {"kind": "question", "host": host_id(), "task": json.loads(STATUS.read_text()).get("task") if STATUS.exists() else None,
              "asked_at": now().isoformat(timespec="seconds"), "log_sha256": hashlib.sha256(text.encode()).hexdigest()}
    code, reply = call("POST", "/v1/upload/question", seal(header, text.encode()))
    print("tower: 送出了" if code == 201 else f"tower: 送不出去 HTTP {code} {reply[:200]!r}")
    return 0 if code == 201 else 1


def show_status() -> int:
    print(json.dumps({"url": URL, **(json.loads(STATUS.read_text()) if STATUS.exists() else {})}, ensure_ascii=False, indent=1))
    if LOG.exists():
        print("".join(LOG.read_text().splitlines(keepends=True)[-20:]), end="")
    return 0


if __name__ == "__main__":
    commands = {"run": agent_run, "loop": loop, "once": lambda: loop(single=True), "status": show_status, "ask": ask}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    sys.exit(commands[sys.argv[1]]())
