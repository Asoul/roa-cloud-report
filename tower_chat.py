"""Tower lease mailbox and the first HQ chat runner (Claude, text only)."""
from __future__ import annotations

import base64, contextlib, json, os, queue
import subprocess, sys, threading, time, uuid
from tower_runs import spawn  # Fail during chat() loading if a file-by-file update left the older runner installed.

LIMIT = 256 * 1024  # 封包與序號上限（同 Worker chat.ts）和保留序號是我們加的，不是 Asoul 說的，限制封包大小並讓已接受的回執和終態有序號可用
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


def write_input(stream, claude):
    """Record a failed first message before closing stdin; an interjection Claude no longer reads stays unread and the turn settles from its output. close() clears proc before it interrupts a blocked write."""
    first = True
    with contextlib.suppress(OSError), stream:
        try:
            while (data := claude.inbox.get()) is not None:
                if not claude.tower.agent().lease_lost(claude.cur):
                    stream.write(data)
                    stream.flush()
                first = False
        finally:
            claude.input_failed = first and claude.proc is not None


class Claude:
    def __init__(self, tower, cur, lock):
        self.tower, self.cur, self.lock = tower, cur, lock
        self.session: str | None = None
        self.proc = None
        self.joins = {}

    def start(self, msg):
        self.lines, self.inbox, self.joins, self.queued = queue.Queue(), queue.Queue(), {}, {}
        if not (runs := self.tower.runs()) or not (cli := runs.claude_bin()):
            raise OSError("Claude runner unavailable")
        config = [arg for flag, key in (("--model", "model"), ("--effort", "effort")) if msg.get(key) for arg in (flag, msg[key])]
        if not all(runs.VALUE.fullmatch(value) for value in config[1::2]):
            raise ValueError("invalid Claude model or effort")
        self.pending = self.session or str(uuid.uuid4())  # Only a successful result commits a new ID.
        argv = [cli, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                "--verbose", "--replay-user-messages", "--include-partial-messages", "--tools", "",
                "--setting-sources", "", "--strict-mcp-config", *config, "--resume" if self.session else "--session-id", self.pending]
        env = {name: value for name, value in os.environ.items() if name in runs.CHAT_ENV}
        (agent := self.tower.agent()).check_lease(self.cur)
        proc, tracked = spawn(argv, self.lock, agent, self.cur, env, stderr=subprocess.DEVNULL)
        self.reader = threading.Thread(target=read_output, args=(proc.stdout, self.lines), daemon=True)
        self.writer = threading.Thread(target=write_input, args=(proc.stdin, self), daemon=True)
        self.input_failed = False
        self.proc, self.runs, self.cur["pgid"] = proc, runs, proc.pid
        self.reader.start()
        self.writer.start()
        if not tracked:
            raise self.tower.LeaseLost("HQ chat lease ended")
        self.send(msg["text"], str(uuid.uuid4()))

    def send(self, text, ident):
        message = {"type": "user", "uuid": ident, "session_id": self.pending,
                   "parent_tool_use_id": None, "message": {"role": "user", "content": text}}
        self.inbox.put(data := self.tower.canonical(message) + b"\n")
        return data

    def join(self, msg):
        ident = str(uuid.uuid4())
        self.queued[msg["id"]] = (ident, self.send(msg["text"], ident))
        self.joins[ident] = msg["id"]

    def unjoin(self, msg_id):
        """Take back an interjection the writer thread has not started on. Once taken, Claude's replay or the turn's end settles it."""
        ident, data = self.queued.get(msg_id, (None, None))
        with self.inbox.mutex:  # get() holds the same lock, so the writer either already has it or never will
            if data not in self.inbox.queue:
                return False
            self.inbox.queue.remove(data)
        del self.queued[msg_id], self.joins[ident]
        return True

    def check_input(self):
        if self.input_failed:
            raise OSError("HQ chat input closed")

    def close(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        assert proc.stdout is not None
        with self.inbox.mutex:  # As in unjoin: input the writer has not taken never reaches Claude (finish reports interjections unread); a write Claude never reads ends with the group
            self.inbox.queue.clear()
            self.inbox.queue.append(None)
            self.inbox.not_empty.notify()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=0.4)
        if (proc.poll() is None or self.runs._group_running(proc.pid)) and not self.runs.stop_group(proc, 3):
            raise OSError("HQ chat process group did not stop")
        self.cur["pgid"] = None
        self.tower.agent().save_current({"pgid": None}, self.cur)
        for thread in (self.reader, self.writer):
            thread.join(timeout=1)
        if self.reader.is_alive() or self.writer.is_alive():
            raise OSError("HQ chat pipes did not close")
        proc.stdout.close()
        self.check_input()


class Runner:
    def __init__(self, tower, cur, lock):
        self.tower, self.cur = tower, cur
        self.lease, self.task = cur["lease"], cur["id"]
        self.cmd = self.ev = 1
        self.active, self.full = None, False
        self.finished, self.read = {}, set()
        self.claude = Claude(tower, cur, lock)

    def call(self, method, stream, seq, data=None):
        try:
            code, value = self.tower.call(method, path(self.task, stream, seq), data, lease=self.lease, timeout=8)
        except (OSError, subprocess.SubprocessError):
            return 503, b""
        with contextlib.suppress(ValueError, AttributeError):
            error = json.loads(value).get("error") if code in (403, 409) else None
            if code == 409 and error in ("lease_lost", "cancelled"):
                raise self.tower.LeaseLost("HQ chat lease ended")
            if (code, error) in ((409, "sequence_conflict"), (403, "hq_chat_disabled")):
                raise self.tower.Unready(f"HQ 雲端串通道故障：{error}")
        return code, value

    def emit(self, op, **data):
        msg = {"op": op, **data}
        blob = age(["age", "-r", self.tower.AGE_RECIPIENT], self.tower.canonical(packet(self.task, "events", self.ev, msg)))
        if len(blob) > LIMIT:
            raise ValueError("Tower chat event is too large")
        deadline = time.monotonic() + 45  # 我們加的，不是 Asoul 說的，限制回覆送達重試時間
        while True:
            self.tower.agent().check_lease(self.cur)
            code, _ = self.call("PUT", "events", self.ev, blob)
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
        code, blob = self.call("GET", "commands", self.cmd)
        if code == 404 or code >= 500:
            return
        if code != 200:
            raise OSError("Tower chat command read failed")
        decoded = json.loads(age(["age", "-d", "-i", str(self.tower.SNAPSHOT_KEY)], blob))
        body = decoded["body"]
        if not self.tower.signed_by_mini(self.tower.canonical(body), base64.b64decode(decoded["sig"], validate=True)):
            raise ValueError("Tower chat command lacks a valid Mini signature")
        msg = unpack(self.task, "commands", self.cmd, body)
        self.tower.agent().check_lease(self.cur)  # The read may outlast a cancellation or 401 the renewer recorded: that command starts nothing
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
                else:
                    self.claude.join(msg)
            elif op == "unjoin" and self.claude.unjoin(msg["id"]):  # Still queued: it never reaches Claude and is reported unread once
                self.emit("joined", turn_id=turn, id=msg["id"], read=False)

    def finish(self, status, **result):
        assert self.active is not None
        turn, request = self.active
        self.claude.close()
        for line in list(self.claude.lines.queue):  # Replays Claude already wrote are read; the rest go out unread below
            self.replayed(turn, line)
        for ident in self.claude.joins.values():
            self.emit("joined", turn_id=turn, id=ident, read=False)
        self.finished[request] = {"status": status, **result}
        self.settle(turn, self.finished[request])
        self.active = None

    def replayed(self, turn, line):
        if isinstance(line, dict) and line.get("type") == "user" and (ident := self.claude.joins.pop(line.get("uuid"), None)):
            self.read.add(ident)
            self.emit("joined", turn_id=turn, id=ident, read=True)

    def stream(self, turn, chunks):
        for part in pieces("".join(chunks)) if chunks else ():
            if self.ev + len(self.claude.joins) > LAST - RESERVE:
                break
            self.emit("delta", turn_id=turn, text=part)
        chunks.clear()

    def output(self):
        if not self.active:
            return
        self.claude.check_input()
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
            self.replayed(turn, line)
            if kind == "result":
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
        deadline = time.monotonic() + 600  # 我們加的，不是 Asoul 說的，閒置逾時就結案並釋出租約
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
            with contextlib.suppress(OSError) if sys.exc_info()[0] else contextlib.nullcontext():  # Keep the original failure, including 401, if cleanup also fails.
                self.claude.close()
