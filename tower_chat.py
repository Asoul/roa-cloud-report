"""Tower lease mailbox and the first HQ chat runner (Claude, text only)."""
from __future__ import annotations

import base64, contextlib, json, os, queue
import subprocess, threading, time, uuid

LIMIT = 256 * 1024
LAST = 4096  # the Worker's highest sequence number in a stream
FULL = {"status": "error", "error": "雲端對話已達通道上限"}
RESERVE = 64  # numbers kept for the whole answer and the terminal event; progress stops before them
PIECE = 16_000  # characters in one packet: canonical JSON spends at most 12 bytes on each, so the sealed packet stays under LIMIT


def packet(task, stream, seq, message):
    return {"chat": task, "stream": stream, "seq": seq, "message": message}


def unpack(task, stream, seq, data):
    message = data.get("message")
    if not isinstance(message, dict) or data != packet(task, stream, seq, message):
        raise ValueError("Tower chat frame does not match its address")
    return message


def path(task, stream, seq):
    return f"/v1/tasks/{task}/chat/1/{stream}/{seq}"


def age(args, data):
    result = subprocess.run(args, input=data, capture_output=True, timeout=15)
    if result.returncode or not result.stdout:
        raise OSError("Tower chat could not open or seal a frame")
    return result.stdout


def pieces(text):
    return [text[at:at + PIECE] for at in range(0, len(text), PIECE)] or [""]


def read_output(stream, pending):
    for line in stream:
        try:
            pending.put(json.loads(line))
        except (ValueError, RecursionError):
            continue
    pending.put(None)


class Claude:
    def __init__(self, tower, cur, lock):
        self.tower, self.cur, self.lock = tower, cur, lock
        self.session: str | None = None
        self.proc = None
        self.joins = {}

    def start(self, msg):
        self.lines, self.joins = queue.Queue(), {}
        if not (runs := self.tower.runs()) or not (cli := runs.claude_bin()):
            raise OSError("Claude runner unavailable")
        config = [arg for flag, key in (("--model", "model"), ("--effort", "effort")) if msg.get(key) for arg in (flag, msg[key])]
        if not all(runs.VALUE.fullmatch(value) for value in config[1::2]):
            raise ValueError("invalid Claude model or effort")
        self.pending = self.session or str(uuid.uuid4())  # Only a successful result commits a new ID.
        proc = subprocess.Popen(
            [cli, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
             "--verbose", "--replay-user-messages", "--include-partial-messages", "--tools", "",
             "--setting-sources", "", "--strict-mcp-config", *config, "--resume" if self.session else "--session-id", self.pending],
            cwd=self.cur["dir"], env={name: value for name, value in os.environ.items() if name in runs.CHAT_ENV},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pass_fds=[self.lock.fileno()], start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        self.proc, self.runs, self.cur["pgid"] = proc, runs, proc.pid
        self.reader = threading.Thread(target=read_output, args=(proc.stdout, self.lines), daemon=True)
        self.reader.start()
        if not self.tower.agent().save_current({"pgid": proc.pid}, self.cur):
            raise self.tower.LeaseLost("HQ chat lease ended")
        self.send(msg["text"], str(uuid.uuid4()))

    def send(self, text, ident):
        message = {"type": "user", "uuid": ident, "session_id": self.pending,
                   "parent_tool_use_id": None, "message": {"role": "user", "content": text}}
        proc = self.proc
        assert proc is not None and proc.stdin is not None
        proc.stdin.write(self.tower.canonical(message) + b"\n")
        proc.stdin.flush()

    def join(self, msg):
        ident = str(uuid.uuid4())
        try:
            self.send(msg["text"], ident)
        except OSError:
            return False
        self.joins[ident] = msg["id"]
        return True

    def close(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        assert proc.stdin is not None and proc.stdout is not None
        with contextlib.suppress(OSError):
            proc.stdin.close()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=0.4)
        if self.runs._group_running(proc.pid):
            self.runs.stop_group(proc, 3)
        proc.wait(timeout=3)
        deadline = time.monotonic() + 1
        while self.runs._group_running(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.reader.join(timeout=max(0, deadline - time.monotonic()))
        if self.reader.is_alive() or self.runs._group_running(proc.pid):
            raise OSError("HQ chat process group did not stop")
        proc.stdout.close()
        self.tower.agent().save_current({"pgid": None}, self.cur)  # Don't leave an idle delegate pointing at a reusable group ID.


class Runner:
    def __init__(self, tower, cur, lock):
        self.tower, self.cur = tower, cur
        self.lease, self.task = cur["lease"], cur["id"]
        self.cmd = self.ev = 1
        self.active, self.full = None, False
        self.finished, self.read = {}, set()
        self.claude = Claude(tower, cur, lock)

    def call(self, method, stream, seq, data=None):
        code, value = self.tower.call(method, path(self.task, stream, seq), data, lease=self.lease, timeout=8)
        if code in (403, 409):
            raise self.tower.LeaseLost("HQ chat lease ended")
        return code, value

    def emit(self, op, **data):
        msg = {"op": op, **data}
        blob = age(["age", "-r", self.tower.AGE_RECIPIENT], self.tower.canonical(packet(self.task, "events", self.ev, msg)))
        if len(blob) > LIMIT:
            raise ValueError("Tower chat event is too large")
        deadline = time.monotonic() + 45
        while True:
            self.tower.agent().check_lease(self.cur)
            try:
                code, _ = self.call("PUT", "events", self.ev, blob)
            except (OSError, subprocess.SubprocessError):
                code = 503
            if code in (200, 201):
                self.ev += 1
                return
            if code < 500 or time.monotonic() >= deadline:
                raise OSError("Tower chat event delivery timed out")
            time.sleep(0.5)

    def settle(self, turn, result):
        """Keep room for done and one later refusal, or report overflow without publishing a partial answer."""
        *parts, last = pieces(result.get("text", ""))
        if self.ev + len(parts) >= LAST:
            parts, result = [], FULL
        for part in parts:
            self.emit("part", turn_id=turn, text=part)
        self.emit("done", turn_id=turn, **({**result, "text": last} if "text" in result else result))

    def command(self):
        try:
            code, blob = self.call("GET", "commands", self.cmd)
        except (OSError, subprocess.SubprocessError):
            return
        if code == 404 or code >= 500:
            return
        if code != 200:
            raise OSError("Tower chat command read failed")
        decoded = json.loads(age(["age", "-d", "-i", str(self.tower.SNAPSHOT_KEY)], blob))
        body = decoded["body"]
        if not self.tower.signed_by_mini(self.tower.canonical(body), base64.b64decode(decoded["sig"], validate=True)):
            raise ValueError("Tower chat command lacks a valid Mini signature")
        msg = unpack(self.task, "commands", self.cmd, body)
        self.handle(msg)
        self.cmd += 1

    def handle(self, msg):
        op, turn = msg["op"], msg["turn_id"]
        if op == "run" and self.active is None:
            request = msg["request_id"]
            if self.ev > LAST - RESERVE:  # A whole turn can no longer be promised: one terminal, then the runner closes the ticket.
                self.full = True
                self.emit("done", turn_id=turn, full=True, **FULL)
            elif request in self.finished:
                self.settle(turn, self.finished[request])
            elif request in self.read:
                self.emit("done", turn_id=turn, status="ok", text="")
            else:
                self.active = (turn, request)
                try:
                    self.claude.start(msg)
                except (OSError, ValueError):
                    self.finish("error", error="雲端 Claude 啟動失敗")
        elif self.active and turn == self.active[0]:
            if op == "stop":
                self.finish("stopped")
            elif op == "join" and self.ev + len(self.claude.joins) < LAST - 1:  # Reserve every receipt before writing to Claude.
                if msg["id"] in self.read:
                    self.emit("joined", turn_id=turn, id=msg["id"], read=True)
                elif not self.claude.join(msg):
                    self.emit("joined", turn_id=turn, id=msg["id"], read=False)
            # A message written to Claude's stdin cannot be taken back. Its replay or the turn's end settles it.

    def finish(self, status, **result):
        assert self.active is not None
        turn, request = self.active
        self.claude.close()
        for ident in self.claude.joins.values():
            self.emit("joined", turn_id=turn, id=ident, read=False)
        self.finished[request] = {"status": status, **result}
        self.settle(turn, self.finished[request])
        self.active = None

    def stream(self, turn, chunks):
        for part in pieces("".join(chunks)) if chunks else ():
            if self.ev + len(self.claude.joins) > LAST - RESERVE:
                break
            self.emit("delta", turn_id=turn, text=part)
        chunks.clear()

    def output(self):
        if not self.active:
            return
        turn, _ = self.active
        chunks = []
        while self.active:
            try:
                line = self.claude.lines.get_nowait()
            except queue.Empty:
                break
            kind = line.get("type") if isinstance(line, dict) else ""
            if kind == "stream_event":
                event = line.get("event") or {}
                if event.get("type") == "content_block_delta" and (text := (event.get("delta") or {}).get("text")):
                    chunks.append(text)
                continue
            self.stream(turn, chunks)
            if kind == "user" and (ident := self.claude.joins.pop(line.get("uuid"), None)):
                self.read.add(ident)
                self.emit("joined", turn_id=turn, id=ident, read=True)
            elif kind == "result":
                if self.claude.runs.result_ok(line):
                    self.claude.session = self.claude.pending
                    self.finish("ok", text=str(line.get("result") or ""))
                else:
                    self.finish("error", error="雲端 Claude 未完成這一輪")
            elif line is None:
                self.finish("error", error="雲端 Claude 已結束")
        self.stream(turn, chunks)

    def run(self):
        self.emit("ready", recipient=self.tower.snapshot_recipient())
        deadline = time.monotonic() + 600
        try:
            while self.active or (not self.full and self.cmd <= LAST and time.monotonic() < deadline):
                self.tower.agent().check_lease(self.cur)
                before = self.cmd
                if self.cmd <= LAST:
                    self.command()
                self.output()
                if self.active or self.cmd != before:
                    deadline = time.monotonic() + 600
                time.sleep(0.5 if self.active else 2)
        finally:
            self.claude.close()
