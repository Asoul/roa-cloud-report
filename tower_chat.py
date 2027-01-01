"""Tower lease mailbox and the first HQ chat runner (Claude, text only)."""
from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

LIMIT = 256 * 1024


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


def read_output(stream, pending):
    for line in stream:
        try:
            pending.put(json.loads(line))
        except (ValueError, RecursionError):
            continue
    pending.put(None)


class Claude:
    def __init__(self, tower, cwd):
        self.tower, self.cwd = tower, cwd
        self.session = None
        self.proc = None
        self.joins = {}

    def start(self, msg):
        self.lines, self.joins = queue.Queue(), {}
        if not (runs := self.tower.runs()) or not (cli := runs.claude_bin()):
            raise OSError("Claude runner unavailable")
        config = [arg for flag, key in (("--model", "model"), ("--effort", "effort")) if msg.get(key) for arg in (flag, msg[key])]
        if not all(runs.VALUE.fullmatch(value) for value in config[1::2]):
            raise ValueError("invalid Claude model or effort")
        env = {name: value for name, value in os.environ.items() if name not in (
            *self.tower.KEY_ENV, "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
        )}
        session_id = self.session or str(uuid.uuid4())
        proc = subprocess.Popen(
            [cli, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
             "--verbose", "--replay-user-messages", "--include-partial-messages", "--tools", "",
             "--setting-sources", "", "--strict-mcp-config", *config, "--resume" if self.session else "--session-id", session_id],
            cwd=self.cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        self.proc, self.session = proc, session_id
        self.reader = threading.Thread(target=read_output, args=(proc.stdout, self.lines), daemon=True)
        self.reader.start()
        self.send(msg["text"], str(uuid.uuid4()))

    def send(self, text, ident):
        message = {"type": "user", "uuid": ident, "session_id": self.session,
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
        def signal_process(sig):
            with contextlib.suppress(ProcessLookupError):
                try:
                    os.killpg(proc.pid, sig)
                except PermissionError:
                    proc.send_signal(sig)

        with contextlib.suppress(OSError):
            proc.stdin.close()
        for delay, sig in ((0.4, signal.SIGTERM), (3, signal.SIGKILL)):
            try:
                proc.wait(timeout=delay)
                break
            except subprocess.TimeoutExpired:
                signal_process(sig)
        proc.wait(timeout=3)
        self.reader.join(timeout=1)
        proc.stdout.close()


class Runner:
    def __init__(self, tower, cur):
        self.tower, self.cur = tower, cur
        self.lease, self.task = cur["lease"], cur["id"]
        self.cmd = self.ev = 1
        self.active = None
        self.finished = {}
        self.read = set()
        self.claude = Claude(tower, Path(cur["dir"]))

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
            if request in self.finished:
                self.emit("done", turn_id=turn, **self.finished[request])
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
            elif op == "join":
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
        self.emit("done", turn_id=turn, **self.finished[request])
        self.active = None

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
            if chunks:
                self.emit("delta", turn_id=turn, text="".join(chunks))
                chunks.clear()
            if kind == "user" and (ident := self.claude.joins.pop(line.get("uuid"), None)):
                self.read.add(ident)
                self.emit("joined", turn_id=turn, id=ident, read=True)
            elif kind == "result":
                if line.get("is_error"):
                    self.finish("error", error="雲端 Claude 未完成這一輪")
                else:
                    self.finish("ok", text=str(line.get("result") or ""))
            elif line is None:
                self.finish("error", error="雲端 Claude 已結束")
        if chunks:
            self.emit("delta", turn_id=turn, text="".join(chunks))

    def run(self):
        self.emit("ready", recipient=self.tower.snapshot_recipient())
        deadline = time.monotonic() + 600
        try:
            while self.active or time.monotonic() < deadline:
                self.tower.agent().check_lease(self.cur)
                before = self.cmd
                self.command()
                self.output()
                if self.active or self.cmd != before:
                    deadline = time.monotonic() + 600
                time.sleep(0.5 if self.active else 2)
        finally:
            self.claude.close()
