"""照單指定的模型與推理強度（Mini 簽在 body.run：{家別: {model?, effort?}}，協定見 README「任務」）。
巢狀 Claude 以 stream-json 的 init 核對模型。用 --self 宣告的票照常交給外層 agent。"""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

T: Any = None  # 載入這支的 tower.py
CLAUDE_MODELS = ("claude-opus-5-6", "claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-6", "claude-haiku-5-5")  # 新的在前：只寫級別時挑第一個
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")  # claude --help 的 --effort
FAMILIES = {"codex", "gemini", "grok", "other"}  # 同 Worker 的 runs.ts familyOf：其餘報到帳號是 Claude
VALUE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}\Z")
FAMILY = re.compile(r"\A[a-z]{1,20}\Z")
TOOLS = "Bash,Edit,Write,Read,Glob,Grep,TodoWrite,WebSearch,WebFetch,NotebookEdit"
BROKEN_SECONDS = 6 * 3600  # 我們加的，不是 Asoul 說的：跑不起來的模型先不宣告這麼久，Mini 改派別台，之後再試
FIX_ROUNDS = 2  # 交件被擋（answer.json 不合格式）時，同一段對話叫它改幾次
NESTED = """你在 Roa Tower 雲端替一張任務工作，這張指定用你這個模型跑。先讀 `{task}`，照裡面的工作說明做完。
TASK.md 要你執行 `tower.py done` 的那一步由外層程式代勞：不要執行 done、run 或 beat，做完直接結束，用一兩句說明做了什麼。
真的做不了時，把原因寫進 `{gave_up}` 再結束。"""


def same(fam: str, want: str, got: str) -> bool:
    """同 Mini 的 tower_dispatch_choice._same：Claude 只寫級別比前綴，寫版本換成完整 ID；其他照原字。"""
    if fam == "claude":
        if "-" not in want:
            return got.startswith(f"claude-{want}-")
        want = want if want.startswith("claude-") else "claude-" + want.replace(".", "-")
    return want == got


def claude_bin() -> str | None:
    if os.environ.get("TOWER_NO_RUNS"):
        return None
    return os.environ.get("TOWER_CLAUDE_BIN") or shutil.which("claude") or next((p for p in ("/opt/node22/bin/claude",) if Path(p).exists()), None)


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
    if claude_bin() and "*" not in (bad := broken()):
        out["claude"] = {"models": [m for m in CLAUDE_MODELS if m not in bad], "efforts": list(CLAUDE_EFFORTS)}
    if mine := declared():
        out.setdefault(mine["family"], {"models": [mine["model"]] if mine.get("model") else [], "efforts": [mine["effort"]] if mine.get("effort") else []})
    return out


def pick(body: dict, task: dict) -> dict:
    """這張要這台那一家照什麼跑：{"run": {"model"?, "effort"?, "via"}, "ran"?}，沒指定回 {}。跑不了丟 Unready 放回重派，格式不對丟 Rejected。"""
    account, run = str(task.get("account") or ""), body.get("run")
    fam = account if account in FAMILIES else "claude"
    want = run.get(fam) if isinstance(run, dict) else None
    if not want:
        return {}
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


def _spawn() -> None:
    with (T.HOME / "delegate.out").open("a") as out:
        subprocess.Popen([sys.executable, str(T.ME), "runs", "--delegate"], stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def awaiting_model(cur: dict) -> bool:
    run = cur.get("run") or {}
    model = (cur.get("ran") or {}).get("model")
    return run.get("via") == "claude" and (not model or model != run.get("model", model))


def busy() -> bool:
    """手上有交給 delegate 的票就不領新的 agent 任務。delegate 不在了（VM 重開、被砍）：租約還在就重開它，沒了就收掉這張。"""
    A = T.agent()
    if not (cur := A.agent_current()) or not cur.get("delegated"):
        return False
    with _lock(cur) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    if A.lease_lost(cur):
        A.finish_agent(cur, remember_it=False, count=False)
        return False
    A.deliver(cur)
    return True


def _release(cur: dict, why: str) -> None:
    T.log(T.reject(cur["id"], cur["lease"], cur.get("nonce"), T.Unready(why)))
    T.agent().finish_agent(cur, remember_it=False, count=False)


def _launch(cur: dict, prompt: str, session: str | None) -> dict:
    A, base, run = T.agent(), Path(cur["dir"]), cur["run"]
    got: dict[str, Any] = {"model": None, "session": session, "error": None, "lost": False}
    with A._submit_lock(cur) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if A.lease_lost(cur) or not A.save_current({"ran": None}, cur):
            return {**got, "lost": True}
    argv = [claude_bin() or "claude", "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits",
            "--allowedTools", TOOLS, *(["--model", run["model"]] if run.get("model") else []),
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
                    if invalid_model := awaiting_model({"run": run, "ran": ran}):
                        return
                    A.save_current({"ran": ran}, cur)
                elif event.get("type") == "result":
                    got["error"] = (event.get("subtype") or "error") if event.get("is_error") else None

    try:
        with (base / "delegate.err").open("ab") as err:
            proc = subprocess.Popen(argv, cwd=cur.get("repo") or base, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, start_new_session=True)
    except OSError:
        return got
    reader = threading.Thread(target=read, args=(proc.stdout,), daemon=True)
    reader.start()
    assert proc.stdin is not None
    with contextlib.suppress(OSError):
        proc.stdin.write(prompt.encode())
        proc.stdin.close()
    while proc.poll() is None:
        reader.join(timeout=5)
        got["lost"] = bool(A.lease_lost(cur))
        if invalid_model or got["lost"]:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=30)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            break
        if not reader.is_alive():
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
    reader.join(timeout=30)
    with contextlib.suppress(OSError):
        proc.stdout.close()  # type: ignore[union-attr]
    if proc.returncode and not got["error"] and not got["lost"]:
        got["error"] = f"exit {proc.returncode}"
    return got


def _done(cur: dict, args: list[str]) -> tuple[int, str]:
    with contextlib.redirect_stdout(out := io.StringIO()):
        try:
            code = T.agent().agent_done(args)
        except (OSError, subprocess.SubprocessError):
            _release(cur, "巢狀 Claude 交件失敗")
            return 1, ""
    message = out.getvalue().strip()
    T.log(f"delegate {cur['id']}：{message[-400:]}")
    return code, message


def delegate() -> int:
    A = T.agent()
    if not (cur := A.agent_current()) or not cur.get("delegated"):
        return 0
    with _lock(cur) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        base, run, session = Path(cur["dir"]), cur["run"], None
        gave_up = Path("gave_up.txt")
        prompt = NESTED.format(task=base / "TASK.md", gave_up=base / gave_up)
        for _ in range(FIX_ROUNDS + 1):
            got = _launch(cur, prompt, session)
            if got["lost"] or A.lease_lost(cur):
                A.finish_agent(cur, remember_it=False, count=False)
                return 0
            wanted = run.get("model")
            if not got["model"] or (wanted and got["model"] != wanted):  # 起不來或實際模型不同：不交件，放回讓別台照指定跑
                mark_broken(wanted or "*")
                _release(cur, f"巢狀 claude 實際模型 {got['model'] or '起不來'}，不是指定的 {wanted or run}")
                return 1
            if got["error"]:  # 跑到一半出錯（額度、逾時）：放回，別的帳號的機器可能做得完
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
            if code != 1 or A.lease_lost(cur):
                return code
            prompt, session = f"外層程式交件時被擋下：{message[-1000:]}。照 TASK.md 改好就結束，不要執行 done。", got["session"]
        return _done(cur, ["--gave-up", f"指定的 {run} 改了 {FIX_ROUNDS} 次仍交不出合格的成果"])[0]


def main(argv: list[str]) -> int:
    if argv == ["--delegate"]:
        return delegate()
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
