"""照單指定的模型與推理強度（Mini 簽在 body.run：{家別: {model?, effort?}}，協定見 README「任務」）。
巢狀 Claude 以 stream-json 的 init 核對模型。用 --self 宣告的票照常交給外層 agent。"""
from __future__ import annotations

import contextlib, errno, fcntl, io, json, os, re, runpy
import select, shutil, signal, stat, subprocess, sys, threading, time
from pathlib import Path
from typing import Any

T: Any = None  # 載入這支的 tower.py
API = 2  # tower.py 的 runs() 只載入同版：缺檔、換檔到一半或放錯版都照缺模組處理
# 我們加的，不是 Asoul 說的：巢狀 Claude 的模型與強度是固定白名單，只宣告這版承諾支援的配對；清單外的明確指定即使 CLI 支援也不宣告，Tower 不派給這台。
CLAUDE_MODELS = ("claude-opus-5-6", "claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-6", "claude-haiku-5-5")  # 新的在前：只寫級別時挑第一個
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")  # claude --help 的 --effort
VALUE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}\Z")
FAMILY = re.compile(r"\A[a-z]{1,20}\Z")
TOOLS = "Edit,Write,Read,Glob,Grep,TodoWrite,WebSearch,WebFetch,NotebookEdit"
EXEC_TOOL = "mcp__tower__task_exec"
ENV = {
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "LC_ALL", "LC_COLLATE",
    "LC_CTYPE", "LC_MESSAGES", "LC_MONETARY", "LC_NUMERIC", "LC_TIME", "TZ", "TMPDIR",
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL", "TOWER_HOME", "TOWER_URL", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
} | {name for proxy in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY") for name in (proxy, proxy.lower())}
CHAT_ENV = ENV - {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "TOWER_HOME", "TOWER_URL"}  # HQ 串只用受管登入，沒有工具要找 Tower
CHAT_UNAVAILABLE = "少了相容的 tower_chat.py"
# 我們加的，不是 Asoul 說的：init 核實跑出別的模型時，這台先不宣告那個指定模型這麼久，到期自動恢復。不停的話同一台會一再領到、開巢狀 Claude 又放回，白耗訂閱額度和票的嘗試次數。
BROKEN_SECONDS = 6 * 3600
STARTS = 3  # 我們加的，不是 Asoul 說的。暫時起不來先讓同一份租約再試，設上限以免一直佔票。
TAIL_SECONDS = 30  # 主指令結束後最多再讀這麼久的輸出。bwrap 的 PID namespace 隨主指令收掉整組，macOS 背景程序可能還開著寫入端
FIX_ROUNDS = 2  # 交件被擋（answer.json 不合格式）時，同一段對話叫它改幾次。成本上限是我們加的，不是 Asoul 說的：格式一直錯就不再叫醒模型耗用訂閱額度
NESTED = "你在 Roa Tower 雲端替一張任務工作，這張指定用你這個模型跑。先讀 `{task}`，照裡面的規則和工作說明做完。"


def same(fam: str, want: str, got: str) -> bool:
    """同 Mini 的 tower_dispatch_choice._same：Claude 只寫級別比前綴，寫版本換成完整 ID；其他照原字。"""
    if fam == "claude":
        if "-" not in want:
            return got.startswith(f"claude-{want}-")
        want = want if want.startswith("claude-") else "claude-" + want.replace(".", "-")
    return want == got


def claude_bin() -> str | None:
    """依序找指定路徑或 PATH 與備援路徑，回傳可執行的一般檔絕對路徑，避免 Popen 切換到任務目錄後指到別處。"""
    if os.environ.get("TOWER_NO_RUNS"):
        return None
    given = os.environ.get("TOWER_CLAUDE_BIN")
    path = shutil.which(given) if given else shutil.which("claude") or shutil.which("/opt/node22/bin/claude")
    return str(Path(path).absolute()) if path and os.path.isfile(path) else None


def chat() -> Any:
    """宣告、接票和委派啟動共用：同目錄有 tower_chat.py 且載得進有 Runner 的版本。換版到一半載不進來回 None。"""
    with contextlib.suppress(Exception):
        if (path := T.ME.with_name("tower_chat.py")).is_file():
            return runner if callable(runner := runpy.run_path(str(path))["Runner"]) and callable(getattr(runner, "run", None)) else None
    return None


def chat_missing() -> str:
    return ("未設 ROA_TOWER_HQ_CHAT=1" if os.environ.get("ROA_TOWER_HQ_CHAT") != "1"
            else "CLAUDE_CODE_REMOTE 不是 true" if os.environ.get("CLAUDE_CODE_REMOTE") != "true"
            else "設了 TOWER_NO_RUNS" if os.environ.get("TOWER_NO_RUNS")
            else "找不到可執行的 claude" if not claude_bin()
            else "" if chat() else CHAT_UNAVAILABLE)


def declared() -> dict | None:
    """開機者寫下的自身設定 {"family", "model"?, "effort"?}；沒有或格式不對是 None。"""
    mine = T.read_json(T.HOME / "runs.json")
    if not (isinstance(mine, dict) and isinstance(mine.get("family"), str) and FAMILY.match(mine["family"])):
        return None
    if not all(isinstance(mine.get(k), str) and VALUE.match(mine[k]) for k in ("model", "effort") if mine.get(k) is not None):
        return None
    return {k: mine[k] for k in ("family", "model", "effort") if mine.get(k)}


def broken() -> dict[str, float]:
    now = time.time()
    got = T.read_json(T.HOME / "runs-broken.json")
    return {k: v for k, v in got.items() if isinstance(v, (int, float)) and v > now} if isinstance(got, dict) else {}


def mark_broken(model: str) -> None:
    T.write_private(T.HOME / "runs-broken.json", json.dumps({**broken(), model: time.time() + BROKEN_SECONDS}))


def offer() -> dict:
    """claim 的 client.runs。"""
    out: dict[str, dict] = {}
    if claude_bin():
        bad = broken()
        out["claude"] = {"models": [m for m in CLAUDE_MODELS if m not in bad], "efforts": list(CLAUDE_EFFORTS)}
    if mine := declared():
        out.setdefault(mine["family"], {"models": [mine["model"]] if mine.get("model") else [], "efforts": [mine["effort"]] if mine.get("effort") else []})
    return out


def claim_offer() -> dict:
    return {"runs": offer(), **({} if chat_missing() else {"hq_chat": ["claude"]})}


def pick(fam: str, want: Any, body: dict, task: dict, kind: str) -> dict:
    """回這張指定的 {"run": {"model"?, "effort"?, "via"}, "ran"?}，HQ 串另帶 "hq_chat"。跑不了丟 Unready 放回重派，格式不對丟 Rejected。"""
    if "hq_chat" in body:
        if (kind != "research" or fam != "claude" or body["hq_chat"] != "claude"
                or not re.fullmatch(r"hq-chat-[a-f0-9]{32}", task["id"]) or set(body) != {"prompt", "hq_chat"}
                or task.get("attempt") != 1 or chat_missing() not in ("", CHAT_UNAVAILABLE)):  # 換檔載不進來時保留原租約給 _chat 重試
            raise T.Rejected("無法開始這張 HQ 雲端串")
        return {"hq_chat": "claude", "run": {"via": "claude"}}
    if not (isinstance(want, dict) and set(want) <= {"model", "effort"} and all(isinstance(v, str) and VALUE.match(v) for v in want.values())):
        raise T.Rejected("body.run 格式不對")
    have = offer().get(fam) or {"models": [], "efforts": []}
    model = next((m for m in have["models"] if same(fam, want["model"], m)), None) if "model" in want else None
    effort = next((e for e in have["efforts"] if e == want["effort"]), None) if "effort" in want else None
    if ("model" in want and not model) or ("effort" in want and not effort):
        raise T.Unready(f"這台跑不了指定的 {fam} {want}")
    spec = {k: v for k, v in (("model", model), ("effort", effort)) if v}
    if fam == "claude" and claude_bin():
        return {"run": {**spec, "via": "claude"}}
    mine = declared() or {}
    return {"run": {**spec, "via": "self"}, "ran": {k: mine[k] for k in ("model", "effort") if mine.get(k)}}


def _lock(cur: dict):
    return (T.agent().agent_dir() / f"{cur['id']}.{cur.get('attempt', 0)}.delegate").open("w")


def _acquire(lock) -> bool:
    with contextlib.suppress(BlockingIOError):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    return False


def _spawn(ticket: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(T.HOME / "delegate.out", flags, 0o600), "ab") as out:
        info = os.fstat(out.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("delegate.out 必須是只有一個連結的一般檔")
        os.fchmod(out.fileno(), 0o600)
        subprocess.Popen([sys.executable, str(T.ME), "runs", "--delegate", ticket], stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def say(base: Path) -> tuple[str, str, str]:
    """TASK.md 給巢狀 Claude 的「跑指令」「做完」「做不了」。"""
    return (f'要在快照裡跑指令，用 `{EXEC_TOOL}`，例如 `{{"argv":["python3","-m","unittest"]}}`。',
            "直接結束這一輪，用一兩句說明做了什麼（外層程式代為交件，不要自己執行 done、run 或 beat）",
            f"把原因寫進 `{base / 'gave_up.txt'}` 再結束這一輪")


def _group_running(pgid: Any) -> bool:
    if type(pgid) is not int or pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
    except OSError as e:
        # macOS 對只剩殭屍的程序群組回 EPERM。
        if e.errno == errno.ESRCH or (sys.platform == "darwin" and e.errno == errno.EPERM):
            return False
        raise
    return True


def stop_group(proc: subprocess.Popen, grace: float) -> bool:
    """巢狀 Claude 和 HQ 子程序共用的收尾：整個程序群組先 TERM，等 grace 秒還在就 KILL，再最多等 1 秒回收。群組收妥回 True。"""
    with contextlib.suppress(OSError):  # 已經結束：Linux 回 ESRCH，macOS 對只剩殭屍的程序群組回 EPERM
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)
    if proc.poll() is None or _group_running(proc.pid):
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    deadline = time.monotonic() + 1
    while (running := proc.poll() is None or _group_running(proc.pid)) and time.monotonic() < deadline:
        time.sleep(0.02)
    return not running


def result_ok(event: dict) -> bool:
    return event.get("subtype") == "success" and event.get("is_error") is False


def start(cur: dict) -> None:
    """先記一次，核對到 init 才扣回。delegate 啟動後沒來得及記失敗就中斷，也不會無限重開。"""
    if cur.get("starts", 0) >= STARTS:
        return _failed(cur, "巢狀 Claude 的 delegate 啟動中斷", foreground=True)
    cur["starts"] = cur.get("starts", 0) + 1
    if not T.agent().save_current({"starts": cur["starts"]}, cur):
        return
    try:
        T.agent().start_beat()
        if not claude_bin():
            return _failed(cur, "巢狀 claude 起不來", foreground=True)
        _spawn(f"{cur['id']}.{cur['attempt']}")
    except OSError as e:
        _failed(cur, f"巢狀 Claude 的 delegate 開不起來：{type(e).__name__}", foreground=True)


def busy() -> bool:
    """delegate 和 Claude 都收妥才重開並補續租。失效的租約直接收掉。"""
    A = T.agent()
    if not (cur := A.agent_current()) or not cur.get("delegated"):
        return False
    if A.wrong_mode(cur):  # 模式不符不重開也不清，不領新票
        return True
    with _lock(cur) as lock:
        acquired = _acquire(lock)
        held = A.agent_current()
        if not held or any(held.get(k) != cur.get(k) for k in ("id", "attempt", "lease")):
            return bool(held)
        owner, pgid = held.get("owner", held.get("chat_owner")), held.get("pgid")
        if not acquired or _group_running(pgid):
            if not (type(owner) is int and owner > 1 and type(pgid) is int and pgid > 1):
                return True
            try:
                exited = os.waitpid(owner, os.WNOHANG)[0] == owner
            except ChildProcessError:  # run 重開後，delegate 不一定是自己的子程序
                try:
                    os.kill(owner, 0)
                    return True
                except OSError as error:
                    exited = isinstance(error, ProcessLookupError)
            if exited and (latest := A.agent_current()) and all(latest.get(k) == held.get(k) for k in ("id", "attempt", "lease", "owner", "chat_owner", "pgid")):
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pgid, signal.SIGKILL)
                A.save_current({"owner": None}, held)  # 已送 KILL，後續只等 pgid 消失
            return True
        if A.lease_lost(held):
            return bool(_release(held, foreground=True))
        if pgid and not A.save_current({"pgid": None}, held):
            return True
    A.deliver(held)
    return True


def _release(cur: dict, why: object = None, *, foreground: bool = False) -> int:
    """沒有原因就只收票。delegate 在鎖內留下 401，前景確認群組結束才清除。"""
    A, pending = T.agent(), not foreground and bool(cur.get("pgid"))
    lost = A.lease_lost(cur)
    revoked = isinstance(why, T.Unauthorized) or lost == "unauthorized"
    try:
        if why is None or lost or revoked or isinstance(why, T.LeaseLost):
            if cur.get("hq_chat"):
                T.log(f"HQ chat {cur['id']} 租約失效，不結案")
        elif not pending:
            T.log(T.reject(cur["id"], cur["lease"], cur.get("nonce"), T.Unready(why) if isinstance(why, str) else why))
    except T.Unauthorized:
        revoked = True
    finally:
        if (revoked and not foreground) or (pending and isinstance(why, T.LeaseLost)):
            A.save_current({"lost": "unauthorized" if revoked else "lease_lost"}, cur)
        elif not pending:
            A.finish_agent(cur, remember_it=False, count=False)
    if revoked:
        raise T.Unauthorized("key 被撤或過期")
    return int(pending)


def _failed(cur: dict, why: str, *, foreground: bool = False) -> None:
    if cur["starts"] >= STARTS:
        _release(cur, f"{why}（試了 {cur['starts']} 次）", foreground=foreground)


def _exec_tail(argv: list[str], ticket: str) -> tuple[int, str]:
    """沿用 task-exec 的租約檢查和結束碼，合併 stdout、stderr 並只留最後 LOG_CAP。輸出端用 pipe：Linux 經 /dev/stdout、/dev/stderr 重開 socket 會回 ENXIO。"""
    tail, (reading, writing), until = bytearray(), os.pipe(), float("inf")

    def keep() -> None:  # 期限到就關掉讀端結束，不等還開著寫入端的背景程序
        with os.fdopen(reading, "rb", buffering=0) as stream:
            while (left := until - time.monotonic()) > 0:
                if select.select([stream], [], [], min(left, TAIL_SECONDS))[0]:
                    if not (chunk := stream.read(1 << 16)):
                        return
                    tail.extend(chunk)
                    del tail[:-T.LOG_CAP]

    reader = threading.Thread(target=keep, daemon=True)
    reader.start()
    try:  # task-exec 自己印的拒絕原因（租約或 attempt 不符回 2、工具沒裝好回 70）也走這條管線，回給 Claude
        with open(writing, "w", encoding="utf-8", buffering=1, closefd=False) as said, contextlib.redirect_stderr(said):
            code = T.agent().task_exec(argv, ticket=ticket, stdin=subprocess.DEVNULL, stdout=writing, stderr=subprocess.STDOUT)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        code = 70
        os.write(writing, str(e).encode(errors="replace"))
    finally:
        until = time.monotonic() + TAIL_SECONDS
        os.close(writing)
    reader.join()
    return code, bytes(tail).decode(errors="replace")


def _task_exec(ticket: str) -> int:
    """給巢狀 Claude 的 stdio MCP，指令及輸出由這份租約的 task-exec 處理。"""
    tool = {"name": "task_exec", "description": "在任務的快照隔離環境執行指令",
            "inputSchema": {"type": "object", "properties": {"argv": {"type": "array", "minItems": 1,
                            "items": {"type": "string"}}}, "required": ["argv"], "additionalProperties": False}}
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue  # 通知沒有回應
        method = request.get("method")
        params = request.get("params")
        params = params if isinstance(params, dict) else {}
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            version = params.get("protocolVersion")
            response["result"] = {"protocolVersion": version if version in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25") else "2025-11-25",
                                  "capabilities": {"tools": {}}, "serverInfo": {"name": "tower", "version": "1"}}
        elif method == "ping":
            response["result"] = {}
        elif method == "tools/list":
            response["result"] = {"tools": [tool]}
        elif method == "tools/call" and params.get("name") == tool["name"]:
            args = params.get("arguments")
            argv = args.get("argv") if isinstance(args, dict) else None
            if not (isinstance(args, dict) and set(args) == {"argv"} and isinstance(argv, list) and argv and argv[0]
                    and all(isinstance(arg, str) and "\x00" not in arg for arg in argv)):
                response["error"] = {"code": -32602, "message": "argv 必須是以指令開頭的字串陣列"}
            else:
                code, output = _exec_tail(argv, ticket)
                response["result"] = {"content": [{"type": "text", "text": f"exit {code}\n{output}"}], "isError": code != 0}
        else:
            response["error"] = {"code": -32601, "message": "找不到方法"}
        print(json.dumps(response), flush=True)
    return 0


def _launch(cur: dict, prompt: str, session: str | None, lock) -> dict:
    A, base, run = T.agent(), Path(cur["dir"]), cur["run"]
    got: dict[str, Any] = {"model": None, "session": session, "error": "沒收到成功的 result", "lost": False}
    with A._submit_lock(cur) as slock:
        fcntl.flock(slock, fcntl.LOCK_EX)
        if A.lease_lost(cur) or not A.save_current({"ran": None, "starts": cur["starts"]}, cur):
            return {**got, "lost": True}
    if not (exe := claude_bin()):  # TOWER_NO_RUNS 或找不到 claude：初跑和重開都不啟動
        return got
    # Claude 的檔案工具只碰任務目錄。快照命令一律經明確配置的 MCP 交給 Tower 沙盒。
    allowed = ["WebSearch", "WebFetch"]
    config = []
    if cur.get("repo"):
        mcp = {"mcpServers": {"tower": {"command": sys.executable,
                "args": ["-I", str(T.ME), "runs", "--task-exec", f"{cur['id']}.{cur['attempt']}"],
                "env": {"TOWER_HOME": str(T.HOME), "PATH": os.environ.get("PATH", os.defpath)}}}}
        config = ["--mcp-config", json.dumps(mcp)]
        allowed.append(EXEC_TOOL)
    argv = [exe, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits", "--restricted", "--strict-mcp-config",
            "--permission-prompts", "none", "--tools", TOOLS, *config, "--allowedTools", *allowed, *(["--model", run["model"]] if run.get("model") else []),
            *(["--effort", run["effort"]] if run.get("effort") else []), *(["--resume", session] if session else [])]
    invalid_model = False

    def read(stream) -> None:
        nonlocal invalid_model
        for line in stream:
            with contextlib.suppress(ValueError, AttributeError):
                event = json.loads(line)
                if event.get("type") == "system" and event.get("subtype") == "init" and got["model"] is None:
                    model = event.get("model")
                    got.update(model=model if isinstance(model, str) else None, session=event.get("session_id") or got["session"])
                    ran = {"model": got["model"], **({"effort": run["effort"]} if run.get("effort") else {})}
                    if invalid_model := A.awaiting_model({"run": run, "ran": ran}):
                        return
                    A.save_current({"ran": ran, "starts": cur["starts"] - 1}, cur)
                elif event.get("type") == "result" and got["model"]:
                    got["error"] = None if result_ok(event) else (event.get("subtype") or "error")

    try:  # stderr 接 delegate 自己的（delegate.out，在 TOWER_HOME）：任務目錄裡沒有 runner 會寫的診斷檔可以換成連結。鎖傳給子程序：delegate 被砍了，它還在跑就不會開第二份
        proc = subprocess.Popen(argv, cwd=base, env={k: v for k, v in os.environ.items() if k in ENV}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                pass_fds=[lock.fileno()], start_new_session=True)
    except OSError:
        return got
    cur["pgid"], tracked = proc.pid, False
    with contextlib.suppress(OSError):
        tracked = A.save_current({"pgid": proc.pid}, cur)
    reader = threading.Thread(target=read, args=(proc.stdout,), daemon=True)
    reader.start()
    assert proc.stdin is not None
    with contextlib.suppress(OSError):
        if tracked:
            proc.stdin.write(prompt.encode())
        proc.stdin.close()
    while proc.poll() is None:
        if tracked:
            reader.join(timeout=5)
        got["lost"] = not tracked or bool(A.lease_lost(cur))
        if invalid_model or got["lost"]:
            break
        if not reader.is_alive():
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
    if not stop_group(proc, 30):
        return got  # 留著 pgid 給 run 收尾；reader 可能仍持有 stdout 的讀取鎖
    cur["pgid"] = None
    A.save_current({"pgid": None}, cur)
    reader.join(timeout=30)
    if reader.is_alive():
        return {**got, "error": "巢狀 Claude 輸出未關閉"}
    with contextlib.suppress(OSError):
        proc.stdout.close()  # type: ignore[union-attr]
    if proc.returncode != 0 and not got["error"] and not got["lost"]:
        got["error"] = f"exit {proc.returncode}"
    return got


def _done(cur: dict, args: list[str]) -> tuple[int, str]:
    with contextlib.redirect_stdout(out := io.StringIO()):
        try:
            code = T.agent().agent_done(args, delegate=cur)
        except (OSError, subprocess.SubprocessError):
            _release(cur, "巢狀 Claude 交件失敗")
            return 1, ""
    message = out.getvalue().strip()
    T.log(f"delegate {cur['id']}：{message[-400:]}")
    return code, message


def _chat(cur: dict, lock) -> int:
    """HQ 雲端串一份租約只開一次。正常結束走中性結案，Tower 確認了才由 reject 記 nonce；通道故障或 delegate 重開就放回；租約失效什麼都不送。"""
    A, why, runner = T.agent(), T.Unready("HQ 雲端串的 delegate 中斷"), None
    if not cur.get("chat_started") and not (runner := chat()):  # 換版到一半載不進來：先不記 chat_started，留著租約等相容版，限次後照通道故障放回
        T.log(f"HQ chat {cur['id']} 等相容的 tower_chat.py")
        return _failed(cur, "HQ 雲端串通道故障：tower_chat.py 載不進來") or 1
    if runner and A.save_current({"chat_started": True}, cur):
        try:
            runner(T, cur, lock).run()
            why = T.Rejected("HQ 雲端串已結束")
        except (T.LeaseLost, T.Unauthorized, T.Unready) as error:
            why = error
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            why = T.Unready(f"HQ 雲端串通道故障：{type(error).__name__}")
    return _release(cur, why)


def delegate(ticket: str) -> int:
    A = T.agent()
    if not (cur := A.agent_current()) or not cur.get("delegated") or ticket != f"{cur['id']}.{cur['attempt']}" or A.wrong_mode(cur):
        return 0
    with _lock(cur) as lock:
        if not _acquire(lock):
            return 0
        held = A.agent_current()
        if not held or any(held.get(k) != cur.get(k) for k in ("id", "attempt", "lease")) or held.get("pgid"):
            return 0
        status, error = A.deliver(held, accepting=True)
        if status is not None or error:
            if status and status.get("state") == "halted":
                A.halted(status, quiet=True)
            elif error:
                return _release(cur, error)
            return 0
        if held.get("hq_chat"):
            return _chat(held, lock)
        base, run, session = Path(cur["dir"]), cur["run"], None
        gave_up = Path("gave_up.txt")
        prompt = NESTED.format(task=base / "TASK.md")
        for _ in range(FIX_ROUNDS + 1):
            got = _launch(cur, prompt, session, lock)
            if got["lost"] or A.lease_lost(cur):
                return _release(cur)
            if cur.get("pgid"):  # 群組沒收妥：留著記錄給 run 收掉，之後才補跑、放回或收票
                return 1
            wanted = run.get("model")
            if not got["model"]:  # 沒開起來或沒收到 init，多半是暫時的：不記這台跑不了，限次再試
                _failed(cur, "巢狀 claude 起不來")
                return 1
            if wanted and got["model"] != wanted:  # 核實到別的模型：不交件，放回讓別台照指定跑，這台先不宣告這個模型
                mark_broken(wanted)
                _release(cur, f"巢狀 claude 實際模型 {got['model']}，不是指定的 {wanted}")
                return 1
            if got["error"]:  # 沒有成功的 result（跑到一半出錯、額度、逾時，或只送 init 就結束）：放回，別的帳號的機器可能做得完
                _release(cur, f"巢狀 claude {got['model']} 沒跑完：{got['error']}")
                return 1
            args = []
            try:
                with T.security.open_regular_beneath(base, gave_up) as stream:
                    reason = stream.read(4000 * 4).decode(errors="replace").strip()[:4000]
                    args = ["--gave-up", reason or "沒寫原因"]
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                _release(cur, "讀不到巢狀 Claude 的 gave_up.txt")
                return 1
            code, message = _done(cur, args)
            lost = A.lease_lost(cur)
            if code != 1 or lost:
                return 3 if lost == "unauthorized" else code
            prompt, session = f"外層程式交件時被擋下：{message[-1000:]}。照 TASK.md 改好就結束，不要執行 done。", got["session"]
        return _done(cur, ["--gave-up", f"指定的 {run} 改了 {FIX_ROUNDS} 次仍交不出合格的成果"])[0]


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--delegate":
        try:
            return delegate(argv[1])
        except T.Unauthorized as error:
            return T.agent().unauthorized(error)
    if len(argv) == 2 and argv[0] == "--task-exec" and argv[1]:
        return _task_exec(argv[1])
    if argv[:1] == ["--self"] and len(argv) >= 2 and FAMILY.match(argv[1]):
        rest, mine = argv[2:], {"family": argv[1]}
        while len(rest) >= 2 and rest[0] in ("--model", "--effort") and VALUE.match(rest[1]):
            mine[rest[0][2:]], rest = rest[1], rest[2:]
        if rest:
            return main(["--usage"])
        T.write_private(T.HOME / "runs.json", json.dumps(mine))
    elif argv:
        print("用法：tower.py runs [--self <家別> [--model M] [--effort E]]", file=sys.stderr)
        return 2
    print(json.dumps(offer(), ensure_ascii=False))
    return 0
