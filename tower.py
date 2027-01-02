#!/usr/bin/env python3
"""Roa Tower 領任務、驗 Mini 的簽章、執行、交成果，沒任務就照 Tower 指示等待。
只用 Python 標準庫、curl、openssl（3.x，驗 Ed25519）、age（加密成果）。任何能跑 Python、發 HTTPS 的服務都能用，不綁 Claude。

  tower.py enroll [-] [--url 網址]   用報到 token 換這台自己的 key（存在 ~/.roa-tower/key，0600），只回報用量時不用 run
  tower.py child-token [--ttl 秒]        替自己開的子 session 申請一張報到 token（權限不超過自己），印在最後一行
  tower.py report-token [--ttl 秒]       替一個小弟申請一張只回報用量的 token（不能領任務、不能再申請），印在最後一行
  tower.py run      啟動和等候時核對背景 loop 的模式，領一張 code、review 或 research，備好目錄並印說明。沒單最多看進度 tower_agent.WATCH_SECONDS 秒，末行印下一步。與 run --loop 共用領單鎖
  tower.py run --loop [--minutes 9]  同上，等待期間背景 loop 意外退出就重開，等滿 --minutes 分鐘印摘要和下一步。遇到復原停單，兩種 run 都不請舊版 loop 換版、不重開也不印手上任務。若手上委派票的同一份租約已記 401，先收妥群組、只清這份租約再回 3。其餘情況放掉還沒交給 agent 的票（準備中，或備妥還沒印說明）、不續租，印停單原因並回 2。復原記號還在時（含查不到 VM 身分）不領新單
  tower.py task-exec <指令> [參數]  在手上 code、review 任務的隔離環境執行快照程式
  tower.py runs [--self <家別> [--model M] [--effort E]]  印這台宣告能照單跑的模型與推理強度；--self 寫下開機時的設定（tower_runs.py）
  tower.py done     agent 做完手上那張：照類型收改動、回答或報告，加密交回（--gave-up "原因"：做不了，交回給 Mini 另派）
  tower.py loop     前景一直做（給腳本、常駐程序用）。啟動和送出領單前都查復原記號，桌面確認收妥才領單；復原停單後，維運排除原因再用它恢復領單。ROA_TOWER_HQ_CHAT=1 時 loop、once 不查 HQ 前景的前置條件，只送 hq-chat，不帶 client.hq_chat，收喊停和更新訊號，不預備模擬器、不送回報
  tower.py once     同 loop 的桌面復原與領單檢查，只領一張（沒任務也結束）。做完先收仍在的復原記號，收不掉照 loop 停單、通報並回 2；這張沒交件或出錯回 1，key 失效回 3
  tower.py status   目前狀態與最近的紀錄
  tower.py job-user 一次性雲端 Mac（VM 裡，ROA_DISPOSABLE_VM=1 或 Grok 的映像）建任務帳號給模擬器、Xcode 用；loop 啟動時也會做
  tower.py ask      把 stdin 的一段文字加密送給 Mini（提問；Mini 收到後轉給人看，不會即時回）
  tower.py publish <專案> <目錄> …、send-media <專案> <影片檔>、replies [--wait 分鐘]：發版、送影片、看 Mini 回覆（見 release.py）

網址取 TOWER_URL 或 ~/.roa-tower/url（install.sh、enroll 寫入）。key 依序取 TOWER_KEY（例如 Grok Runtime Secret，TOWER_KEY_ORIGIN 固定為發 key 的 HTTPS 站）、~/.roa-tower/key（enroll，0600），最後由雲端 proxy 透過 network secret 補 X-Inbox-Key（VM 看不到）。key 只經 curl 的 stdin 設定檔送，不進 argv、log 或任務。報到 key 剩不到兩天會自動 POST /v1/keys/renew。被撤或過期（401）就停下並要求重新報到。狀態與 log 在 TOWER_HOME（預設 ~/.roa-tower）。

安裝版 loop 啟動時及每 TOWER_CHORE_SECONDS 秒（預設 600），tower_agent.Chores 驗 /update.json 的 Mini 簽章、站點、時間和雜湊，全對才在安裝鎖內換檔，最後換 tower.py，在兩張任務間重開。一般模式每輪呼叫已裝的 report.py send，不等 Stop hook。TOWER_NO_UPDATE=1 只關更新。

Mac 只領 macos 任務（Worker 也照 key 篩）。sim 為 true 時開一次性 iPhone 模擬器（SIM_UDID，跑完刪除），desktop 為 true 時替雲端 Mac 的自建帳號開桌面。xcodebuild 有 scheme 時組 `xcodebuild test`，成果附 xcresulttool 的 .xcresult 摘要。

任務以 MINI_SIGNING_KEY 驗 Mini 的 Ed25519 簽章、id、對象、類型、內容雜湊、效期和 nonce，失敗就 POST reject。交件成功或 Worker 確認拒收的 nonce 才記在 seen.json 以防重播。test、build 依 runner 規則執行。code、review、research 的 agent 照 Mini 簽過的 TASK.md 工作，快照檔案一律當資料。
"""
from __future__ import annotations

import base64, getpass, hashlib, secrets
import gzip, json, re, shlex
import fcntl, os, shutil, tempfile
import signal, subprocess, sys, threading, time
from contextlib import ExitStack, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tower_security as security  # noqa: E402
import tower_unpack as unpack  # noqa: E402
from tower_security import ArtifactLimit, curl_quote, question_text, safe_glob  # noqa: E402

MINI_SIGNING_KEY = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAZGLxIgvKKd5WFQdsYT/W4hmH47+fMVSHWKNUwsPIMBE=
-----END PUBLIC KEY-----
"""
AGE_RECIPIENT = "age1q4twhsqcfmesp4m06n59vtckglqlmt458ntr6a2selw8vd4lhfjs8ts2md"  # 成果加密給 Mini（同 report.py）
RESULT_MAGIC = b"ROA-TOWER-RESULT 1\n"
LOOP_KINDS = ("test", "build")  # 背景 loop 照規則跑
AGENT_KINDS = ("code", "review", "research")  # 要 agent 動腦：run 領到就交給 agent，done 交回
ME = Path(__file__).resolve()
MAX_PAYLOAD = 30 * 1024 * 1024  # 成果一包最大 32 MiB（Tower 的 MAX_BYTES），留給 header 和加密
MAX_DOWNLOAD = 64 * 1024 * 1024  # 下載的一個檔最大（Tower 的 MAX_SNAPSHOT）
RESULT_PART_BYTES, RESULT_PART_COUNT = 16 * 1024 * 1024, 8
MAX_BUILD_CONTENT, MAX_BUILD_FILES = 128 * 1024 * 1024, 4096
PLATFORM = os.environ.get("TOWER_PLATFORM") or ("macos" if sys.platform == "darwin" else "linux")  # 測試用 TOWER_PLATFORM 換
SIM_DEVICE = "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro"  # 同 Mini（omni Spec/ios-apps.md「模擬器」）
HOME = Path(os.environ.get("TOWER_HOME") or Path.home() / ".roa-tower")
URL = (os.environ.get("TOWER_URL") or next((p.read_text() for p in (HOME / "url", Path.home() / ".claude/cloud-inbox/url") if p.exists()), "")).strip().rstrip("/")
KEY_ENV = ("TOWER_KEY",)  # 不讀 CLOUD_INBOX_KEY（只回報 key 放環境變數欄，避免蓋過 ~/.roa-tower/key）
STATUS, LOG, SEEN = (HOME / name for name in ("status.json", "tower.log", "seen.json"))
KEY_FILE, ENROLLED = HOME / "key", HOME / "enroll.json"
SNAPSHOT_KEY = HOME / "snapshot.key"  # 這台自己的 age 私鑰：Mini 把快照加密給它的公鑰（領任務時帶上），只在這台
SEALED: dict[str, dict] = {}  # 任務編號 → 明文快照 SHA-256 → 密文 SHA-256（領到時 Tower 給的）
RECIPIENT = re.compile(r"\Aage1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}\Z")  # X25519（不混後量子，age 不准混加密）
OPENSSL = next((p for p in (os.environ.get("TOWER_OPENSSL"), "/opt/homebrew/opt/openssl@3/bin/openssl", "/usr/local/opt/openssl@3/bin/openssl")
                if p and Path(p).exists()), None) or shutil.which("openssl") or "openssl"  # Mac 的 /usr/bin/openssl 是 LibreSSL
RENEW_BEFORE = 2 * 86400  # 報到的 key 剩這麼多秒就續
HEARTBEAT_SECONDS, DISK_SECONDS = 60, 2  # 後者：任務跑的時候隔多久看一次 log 大小和剩餘磁碟
LOG_CAP = 4 * 1024 * 1024  # 成果只帶 log 最後這麼多
SECRET_NAME = re.compile(r"TOKEN|SECRET|KEY|PASS|AUTH|CREDENTIAL|COOKIE", re.I)
NAME = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,99}\Z")
TASK_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
LEASE_RE = re.compile(r"\A[A-Za-z0-9._-]{1,200}\Z")
SHA = re.compile(r"\A[0-9a-f]{64}\Z")
UPDATE_LEVEL = 2  # claim 帶的 client.update：2 = 更新清單裡沒見過的檔名，Mini 簽章與雜湊都對就裝（Worker 的 GET /v1/clients 給部署前檢查）
UPDATE_NOW = threading.Event()  # Tower 回 update_required（沒帶快照公鑰）時設，Chores 立刻看一次更新清單
TASK = threading.local()  # check：這條執行緒手上 test／build 或 agent 準備時的 check_lease。別的執行緒（模擬器預備）沒有


class Rejected(Exception):
    """這張任務不能做（簽章、效期、內容不對）。"""


class Unready(OSError):
    """這台暫時做不了（鎖、pf 隔離、桌面、任務帳號），放回任務供重派。"""


REPORTABLE = (Rejected, OSError, subprocess.SubprocessError)


class LeaseLost(Exception):
    """租約沒了（取消、逾時被別人領走），停手、不交成果。"""


class Unauthorized(Exception):
    """key 被撤、過期或沒設：不重試，要重新報到。"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def log(message: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as fh:
        fh.write(f"{now().isoformat(timespec='seconds')} {message}\n")


def read_json(path: Path) -> dict:
    """狀態類的 JSON 檔（status、seen、enroll）：讀不到或壞了當空的。"""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write_status(**fields) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    with STATUS.with_suffix(".lock").open("a") as lock:  # run、done 和背景 loop 都會寫：讀、併、換檔在同一把鎖裡做完，舊快照才不會蓋掉剛寫的 halted
        fcntl.flock(lock, fcntl.LOCK_EX)
        status, tmp = read_json(STATUS), STATUS.with_suffix(f".{os.getpid()}.tmp")
        if "hq" in fields and not (fields.get("handoff") == status.get("handoff") == status.get("retire") == os.getpid() and status.get("hq_want") is (not fields["hq"])):
            status.update(retire=None, hq_want=None)  # 同 PID 換版時保留未完成的模式交接
        tmp.write_text(json.dumps({**status, **fields, "updated": now().isoformat(timespec="seconds")}, ensure_ascii=False, indent=1))
        os.replace(tmp, STATUS)


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def call(method: str, path: str, body: bytes | None = None, lease: str | None = None, out: Path | None = None,
         timeout: int = 120) -> tuple[int, bytes]:
    config = [f"url = {curl_quote(security.tower_base(URL) + path)}", f"request = {curl_quote(method)}"]
    key = own_key() if path != "/v1/enroll" else ""
    if key:
        config.append(f"header = {curl_quote(security.runner_key_header(URL) + ': ' + key)}")
    if lease:
        config.append(f"header = {curl_quote('X-Tower-Lease: ' + lease)}")
    HOME.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=HOME, prefix="body-") as fh:
        if body is not None:
            fh.write(body)
            fh.flush()
            config += [f"data-binary = {curl_quote('@' + fh.name)}", 'header = "Content-Type: application/octet-stream"']
        if out:
            config += [f"output = {curl_quote(str(out))}", f"max-filesize = {MAX_DOWNLOAD}"]
        done = subprocess.run(["curl", "-q", "--proto", "=https", "-sS", "--max-time", str(timeout), "-w", "\n%{http_code}", "-K", "-"],
                              input=("\n".join(config) + "\n").encode(), capture_output=True, timeout=timeout + 15)
    text, _, code = done.stdout.rpartition(b"\n")
    if done.returncode:
        raise OSError(f"{method} {path}: curl {done.returncode} {done.stderr.decode(errors='replace')[:200]}")
    if int(code or 0) == 401 and path != "/v1/enroll":
        raise Unauthorized("Tower 不認這把 key（被撤、過期，或還沒報到）")
    return int(code or 0), text


def own_key() -> str:
    try:
        key = "" if security.is_test_station(URL) else next((os.environ[name] for name in KEY_ENV if os.environ.get(name)), "")
        if key:
            return security.static_key(key, URL)
        if KEY_FILE.exists():
            return security.file_key(KEY_FILE, URL)
    except (OSError, ValueError) as e:
        raise Unauthorized("本機 key 的權限或 Tower 網址綁定不符；請檢查 TOWER_KEY_ORIGIN 或重新報到") from e
    return ""


def call_json(method: str, path: str, payload: dict | None = None, lease: str | None = None) -> tuple[int, dict]:
    code, text = call(method, path, None if payload is None else json.dumps(payload).encode(), lease)
    try:
        return code, json.loads(text or b"{}")
    except ValueError:
        return code, {"error": text[:200].decode(errors="replace")}


def signed_by_mini(message: bytes, sig: bytes) -> bool:
    return unpack.signed_by_mini(HOME, OPENSSL, MINI_SIGNING_KEY, message, sig)


def verify(task_id: str, envelope: str, account: str, kinds: tuple) -> tuple[dict, dict]:
    """回傳 (head, body)；不對丟 Rejected。"""
    try:
        data = json.loads(envelope)
        head, body, sig = data["task"], data["body"], base64.b64decode(data["sig"], validate=True)
    except (ValueError, KeyError, TypeError) as e:
        raise Rejected(f"envelope 格式不對：{e}") from e
    if not isinstance(head, dict) or not isinstance(body, dict):
        raise Rejected("envelope 格式不對")
    if not signed_by_mini(canonical(head), sig):
        raise Rejected("簽章不對（不是 Mini 簽的，或內容被改過）")
    try:
        expires, issued = (datetime.fromisoformat(head[field]) for field in ("expires", "issued"))
    except (KeyError, TypeError, ValueError) as e:
        raise Rejected(f"時間格式不對：{e}") from e
    checks = [
        (head.get("v") == 1, "版本不對"),
        (head.get("id") == task_id, "任務編號和領到的不同"),
        (head.get("to") in (account, "*"), f"對象是 {head.get('to')}，不是 {account}"),
        (head.get("kind") in kinds, f"不會做 {head.get('kind')} 類的任務"),
        (head.get("kind") in AGENT_KINDS or head.get("platform", "linux") == PLATFORM,
         f"任務要 {head.get('platform', 'linux')}，這台是 {PLATFORM}"),
        (expires > now(), "過期了"),
        (issued < now() + timedelta(minutes=10), "簽發時間在未來"),
        (hashlib.sha256(canonical(body)).hexdigest() == head.get("body_sha256"), "內容雜湊不合"),
        (isinstance(head.get("nonce"), str) and len(head["nonce"]) >= 16, "nonce 不對"),
        (head.get("nonce") not in read_json(SEEN), "nonce 用過了（重播）"),
        (os.environ.get("ROA_TOWER_HQ_CHAT") != "1" or "hq_chat" in body, Unready("HQ 專用模式不接一般票")),  # 排最後：票本身不對照樣拒收。若 Worker 仍把一般票租給 HQ，放回重派、不記 nonce
    ]
    if why := next((why for ok, why in checks if not ok), None):
        raise why if isinstance(why, Unready) else Rejected(why)
    return head, body


def remember(nonce: str) -> None:
    """交件成功或 Worker 確認拒收（reject）才記：做到一半 VM 重開、拒收沒送到，重領同一張還能做。"""
    with SEEN.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        stamp = time.time()
        keep = {key: value for key, value in read_json(SEEN).items() if value > stamp - 60 * 86400}
        keep[nonce] = stamp
        write_private(SEEN, json.dumps(keep))


def reject(task_id: str, lease: str, nonce: str | None, why: object) -> str:
    """任務本身不對就拒收，不再派。這台或網路的暫時故障（OSError、逾時）改成放回去，剩下的次數還能重派。別的錯誤訊息可能帶內容，Tower 看得到的原因只寫類別。"""
    retry = isinstance(why, (OSError, subprocess.SubprocessError))
    said, nonce, why = ("放回重派", None, why if isinstance(why, Unready) else type(why).__name__) if retry else ("拒收", nonce, why)
    try:
        code, reply = call_json("POST", f"/v1/tasks/{task_id}/reject", {"reason": str(why), **({"retry": True} if retry else {})}, lease)
    except (OSError, subprocess.SubprocessError) as e:
        code, reply = 0, e
    if code == 200 and nonce:
        remember(nonce)
    return f"{task_id} " + {200: f"{said}：{why}", 409: f"放棄：{said}時租約沒了"}.get(code, f"{said}未確認（HTTP {code} {reply}），不記 nonce：{why}")


def toolchain(repo_dir: Path, extra_env: dict, tools: Path | None = None) -> dict:
    out = {"os": " ".join(os.uname()[i] for i in (0, 2, 4)), "platform": PLATFORM}
    versions = {"node": ["node", "--version"], "python": ["python3", "--version"], "go": ["go", "version"], "bun": ["bun", "--version"]}
    if PLATFORM == "macos":
        versions.update(macos=["sw_vers", "-productVersion"], xcode=["xcodebuild", "-version"])
    for name, args in versions.items():
        with suppress(OSError, subprocess.SubprocessError):
            done = as_job(repo_dir, args, extra_env, tools, text=True, timeout=60)
            text = (done.stdout.strip() or done.stderr.strip()).splitlines()
            if done.returncode == 0 and text:
                out[name] = " ".join(text)[:200]
    return out


class Beat(threading.Thread):
    """每隔 every 秒續租，租約沒了就叫 on_lost。until 用本機單調時鐘，從送出領單或上次成功續租的請求起算 term 秒，避免兩機時差和本機校時影響租期。"""

    def __init__(self, task_id: str, lease: str, on_lost, every: float = HEARTBEAT_SECONDS, term: float = 300, until: float = float("inf")):
        super().__init__(daemon=True)
        self.task_id, self.lease, self.on_lost, self.every, self.term, self.until = task_id, lease, on_lost, every, term, until
        self.done, self.lost, self.stop = threading.Event(), "", False

    def run(self) -> None:
        while not self.done.wait(self.every):
            try:
                asked, (code, reply) = time.monotonic(), call_json("POST", f"/v1/tasks/{self.task_id}/heartbeat", lease=self.lease)
            except Unauthorized:
                asked, code, reply = 0.0, 409, {"error": "unauthorized"}  # 和租約沒了走下面同一段：記原因、叫 on_lost、結束
            except (OSError, subprocess.SubprocessError) as e:
                log(f"heartbeat {self.task_id} 失敗（下次再試）：{e}")
                continue
            if code == 409:
                self.lost = reply.get("error") or "lease_lost"
                self.on_lost()
                return
            if code == 200 and type(reply.get("lease_until")) in (int, float):
                self.until = asked + self.term
            self.stop = self.stop or bool(reply.get("stop"))


def fetch_tree(task_id: str, lease: str, body: dict, work: Path, check_lease=lambda: None) -> Path:
    """下載這張任務的快照解到 work/src/<repo>，回傳 repo 目錄；body 有 git 就做成只有這一版的 git repo。"""
    if not isinstance(files := body.get("files"), list) or not files or not isinstance(body.get("repo"), str) or not NAME.match(body["repo"].lower()):
        raise Rejected("快照或 repo 不對")
    repo_dir, sealed, budget = work / "src" / body["repo"], SEALED.pop(task_id, {}), unpack.Budget()
    for item in files:
        sha, where = item.get("sha256"), item.get("dir")
        if not (isinstance(sha, str) and SHA.match(sha)) or not (where == "." or re.fullmatch(r"\.\./[A-Za-z0-9][A-Za-z0-9._-]{0,99}", str(where))):
            raise Rejected(f"快照描述不對：{item}")
        archive, cipher = work / f"{sha}.tar.gz", sealed.get(sha)  # 封存的：下載密文、用這台的私鑰解開，再比對 Mini 簽的明文雜湊
        got = work / f"{sha}.age" if cipher else archive
        check_lease()  # 每份下載前都問：已失去租約或隔離就不下載這一份。解開後的授權、快照的 Git 指令各自再問
        unpack.room(work)
        code, text = call("GET", f"/v1/tasks/{task_id}/files/{cipher or sha}", lease=lease, out=got, timeout=600)
        if code == 409:
            raise LeaseLost("下載快照時租約沒了")
        if code != 200 or security.tool_hash(got)[0] != (cipher or sha):
            raise OSError(f"下載快照 {sha[:12]} 失敗或內容不合（HTTP {code}）")
        if cipher:
            check_lease()  # 下載可能很久：下載中失效就不開解密的程序
            done = subprocess.run(["age", "-d", "-i", str(SNAPSHOT_KEY), "-o", str(archive), str(got)], capture_output=True, timeout=600)
            got.unlink()
            if done.returncode or security.tool_hash(archive)[0] != sha:
                raise OSError(f"快照 {sha[:12]} 解不開或解開後內容不合")
        unpack.snapshot(archive, (repo_dir / where).resolve() if where != "." else repo_dir, budget, Rejected)
        archive.unlink()
    repo_dir.mkdir(parents=True, exist_ok=True)
    if security.is_native_workspace(work) and (user := security.native_user()) is not None:
        security.own_checkout(user, repo_dir, check_lease)  # 結束前查過租約：交出頂層期間失效就不給 search
        subprocess.run(["/bin/chmod", "+a", f"user:{user.pw_name} allow search", str(work)], check=True)  # Grant search only after all broker-side archive writes and extraction have finished.
    as_job(repo_dir, ["/usr/bin/true"], {}, check=True, timeout=30)
    if body.get("git"):  # 只有這一版、沒有歷史的 git repo，給要 git ls-files、origin/main 的測試
        git_snapshot(repo_dir, f"snapshot {body.get('sha', '')}")
        git(repo_dir, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo_dir


def as_job(repo_dir: Path, argv: list[str], extra_env: dict, tools: Path | None = None, **run) -> subprocess.CompletedProcess:
    (check := getattr(TASK, "check", lambda: None))()  # 租約或隔離已知失效就丟例外：快照的 Git、toolchain、xcresult 一支都不再開
    cmd, env = security.job_command(HOME, repo_dir, argv, extra_env, tools)
    check()
    return subprocess.run(cmd, env=env, cwd=repo_dir, capture_output=True, **run)


def git(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return as_job(repo_dir, ["/usr/bin/git", "-c", "user.name=tower", "-c", "user.email=tower@invalid", "-c", "core.hooksPath=/dev/null", *args], {}, check=check, timeout=300)


def git_snapshot(repo_dir: Path, message: str) -> None:
    if not (repo_dir / ".git").exists():
        git(repo_dir, "init", "-q", "-b", "main")
    git(repo_dir, "add", "-A")
    git(repo_dir, "commit", "-q", "--allow-empty", "--no-verify", "-m", message)


def run_ci_test(task_id: str, lease: str, body: dict, attempt: int, lease_seconds: float = 300, lease_until: float = float("inf"), *,
                retired: bool = False, nonce: str | None = None, native_batch: bool = False) -> dict:
    files, command, timeout = body.get("files"), body.get("command") or xcodebuild_command(body.get("xcodebuild")), body.get("timeout")
    env_extra, artifacts, fail_artifacts, procs, sent, result, cleanup_error = body.get("env") or {}, body.get("artifacts"), body.get("fail_artifacts"), [], False, {}, None

    def kill() -> None:
        for proc in procs:
            if job_user and beat.lost != "runner_exposed" and proc.poll() is None:  # 隔離沒了就不等它自己收尾
                proc.terminate()  # sudo relays TERM to its command running under the separate UID.
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
            if job_user:  # TERM 只到最外層的 bash，它開的子程序還在用任務帳號跑，會讀到下一張的檔
                security.stop_job_group(job_user, proc.pid)
            if not job_user or proc.poll() is None:
                with_suppress(lambda: os.killpg(proc.pid, signal.SIGKILL))

    beat = Beat(task_id, lease, kill, min(HEARTBEAT_SECONDS, lease_seconds / 3), lease_seconds, lease_until)

    def check_lease() -> None:
        if beat.lost or time.monotonic() >= beat.until:  # 續租連不上或回 5xx 就收不到失效訊號：過了最後確認的截止時間也停
            raise Unauthorized("key 被撤或過期") if beat.lost == "unauthorized" else LeaseLost(f"租約沒了（{beat.lost or '續租沒成功，過了截止時間'}）")

    try:
        with ExitStack() as stack:
            TASK.check = check_lease
            stack.callback(vars(TASK).clear)
            stack.callback(beat.done.set)
            stack.push(lambda _, error, __: check_lease() if not sent and isinstance(error, REPORTABLE) else None)  # 租約已失效就停手，不拒收、不記 nonce
            if body.get("sim") and PLATFORM != "macos":
                raise Rejected("要模擬器的任務只在 Mac 做")
            if (not isinstance(files, list) or not files or not isinstance(command, str) or not command.strip()
                    or not isinstance(timeout, int) or not 60 <= timeout <= 4 * 3600 or not isinstance(env_extra, dict)
                    or not isinstance(body.get("repo"), str) or not NAME.match(body["repo"])
                    or any(x is not None and not (isinstance(x, list) and x and all(safe_glob(p) for p in x)) for x in (artifacts, fail_artifacts))):
                raise Rejected("test／build 內容不對")
            parts = body.get("artifact_parts")
            if parts is not None and (type(parts) is not int or not 1 <= parts <= RESULT_PART_COUNT or not artifacts):
                raise Rejected("分段成果需要列出產物與分段上限")
            desktop = body.get("desktop") is True
            requires_reset = native_batch or parts is not None
            # Resolve the job account once. A missing account must not fall back to the ordinary sandbox for a native batch.
            job_user = security.desktop_user(ME) if desktop or requires_reset else security.native_user()
            if requires_reset and not native_batch_ready(job_user):
                raise Unready("同機續批與分段成果需要可重置任務帳號的一次性 Mac")
            beat.start()  # 等別的安裝放桌面的鎖、開桌面、開模擬器都可能超過租約，一開始就續租
            if (desktop or body.get("sim")) and not job_user:
                raise Unready("開桌面需要自建的任務帳號、tower_agent.py 和 tower_desktop.py" if desktop else "這台沒有任務帳號（TOWER_JOB_USER），不做模擬器任務")
            ordinary = not desktop and job_user and not os.environ.get("TOWER_JOB_USER")
            if ordinary:  # 獨占是我們加的。同 UID 並行或放鎖再清，舊程序都能讀下一張的檔。
                security.desktop_lock(stack, Unready, check_lease)
                if not security.desktop_modules(ME):
                    raise Unready("重置任務帳號需要 tower_agent.py 和 tower_desktop.py")
            workspace = security.ci_workspace(job_user, HOME / "work" / task_id, beat, Unready, check_lease)
            work = stack.enter_context(agent().desktop_module().desktop(job_user, check_lease, workspace, delivered=lambda: sent) if desktop else workspace)
            check_lease()
            if ordinary:
                stack.enter_context(agent().desktop_module().session(job_user, "ordinary", check_lease, work, lambda: sent))
            repo_dir = fetch_tree(task_id, lease, body, work, check_lease)
            check_lease()
            env = {str(k): str(v) for k, v in env_extra.items() if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))
                   and not SECRET_NAME.search(str(k))}
            out_log, began, sim = work / "test.log", time.monotonic(), None
            env.update(xenv := xcode_env(body.get("xcode")) if PLATFORM == "macos" else {})
            try:
                if body.get("sim"):
                    sim = Simulator(task_id, body.get("runtime"), xenv)
                    env.update(SIM_UDID=sim.udid, SIM_HOST="tower", CHECK_HERE="1")
                try:  # 沙盒斷網：body.tools 的釘版工具先在外面下載、驗雜湊、裝好（tower_security.prepare_tools）
                    tools = security.prepare_tools(HOME, body["tools"], check_lease) if "tools" in body else None
                except ValueError as e:
                    raise Rejected(f"tools 不對：{e}") from e
                except OSError as e:
                    if unpack.out_of_space(e):
                        raise
                    tools, code, status = None, 70, "failed"
                    out_log.write_text(f"[tower] 工具沒裝好：{e}"[:400] + "\n", encoding="utf-8")
                else:
                    check_lease()
                    cmd, outer_env = security.job_command(HOME, repo_dir, ["/bin/bash", "-c", command], env, tools)
                    with out_log.open("wb") as fh:
                        check_lease()
                        procs.append(subprocess.Popen(cmd, cwd=repo_dir, env=outer_env, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True))
                        ends, code, full, stalled, idle = time.monotonic() + timeout, None, "", "", unpack.IdleWatch(work, out_log, timeout, body.get("idle_timeout"))
                        while code is None and not (beat.lost or full or stalled) and (left := min(ends, beat.until) - time.monotonic()) > 0:
                            with suppress(subprocess.TimeoutExpired):
                                code = procs[0].wait(timeout=min(left, DISK_SECONDS))
                            full, stalled = unpack.overflow(work, out_log), idle.check()
                        if code is None:  # 任務逾時、最後確認的租期用完（續租只逾時或回 5xx 不會叫 on_lost），或建立程序時就失去保護（on_lost 當時還看不到它）：收掉程序群組
                            beat.lost = beat.lost or ("" if full or stalled or time.monotonic() >= ends else "續租沒成功，過了截止時間")  # 因租期用完而停就記住，免得 kill 途中晚到的 200 把這張交成 timeout
                            kill()
                        fh.write(f"\n[tower] 停掉任務：{full or stalled}\n".encode() if (full or stalled) else b"")
                        code, status = procs[0].wait(), "failed" if full else "timeout" if code is None else "failed" if code else "passed"
            finally:
                if job_user:  # 指令自己結束也收：留在背景的程序不帶到下一張
                    kill()
                procs.clear()
                if sim:
                    sim.delete()
            check_lease()
            with out_log.open("rb") as stream:
                stream.seek(max(0, (log_bytes := stream.seek(0, os.SEEK_END)) - LOG_CAP))
                tail = stream.read(LOG_CAP)
            extra: dict = {"artifacts": []} if artifacts is not None else {}
            if (want := artifacts if status == "passed" else fail_artifacts if status == "failed" else None) is not None:
                try:
                    if status == "passed" or security.artifact_names(repo_dir, want, MAX_BUILD_FILES):
                        tail, extra = (pack_artifacts(repo_dir, want, tail, max_payload=parts * RESULT_PART_BYTES)
                                       if parts else pack_artifacts(repo_dir, want, tail))
                        if parts and extra.get("artifacts"):
                            extra["result_parts"] = unpack.upload_result_parts(
                                tail, RESULT_PART_BYTES, seal=age_seal, check_lease=check_lease, refused=Rejected,
                                put=lambda index, data: call("PUT", f"/v1/tasks/{task_id}/result-parts/{index}", data, lease),
                            )
                            tail = b""
                except ArtifactLimit:
                    status, extra = ("too_large", extra) if status == "passed" else (status, {**extra, "fail_artifacts_omitted": "too_large"})
            header = {"task": task_id, "repo": body["repo"], "sha": body.get("sha"), "status": status, "exit_code": code, "seconds": round(time.monotonic() - began, 1),
                      "toolchain": toolchain(repo_dir, xenv, tools), "host": host_id(), "attempt": attempt, "log_bytes": log_bytes, "log_sha256": hashlib.sha256(tail).hexdigest(),
                      "truncated": log_bytes > LOG_CAP, "finished_at": now().isoformat(timespec="seconds"), "platform": PLATFORM, **extra,
                      **({"sim": {"from": sim.source, "seconds": sim.seconds}} if sim else {}),
                      **({"xcresult": xcresults(repo_dir, began, **({"extra_env": xenv} if xenv else {}))} if PLATFORM == "macos" else {})}
            result = {"header": header, "log": tail, "stop": beat.stop or retired, "sent": False}
            if retired and not requires_reset and security.desktop_modules(ME):
                sent = result["sent"] = agent().desktop_module().deliver_single_use(task_id, lease, nonce, result, beat, job_user, check_lease, retired)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        if not sent:
            raise
        cleanup_error = e
    sent or check_lease()
    return {**result, **({"cleanup_error": cleanup_error} if cleanup_error else {})}


def xcodebuild_command(spec) -> str | None:
    """body.xcodebuild = {project 或 workspace, scheme, destination?, only?, skip?, test_plan?} → xcodebuild test 指令。"""
    if not isinstance(spec, dict) or not isinstance(spec.get("scheme"), str):
        return None
    args = ["xcodebuild", "test", "-scheme", spec["scheme"], "-resultBundlePath", "../tower-result.xcresult",
            "-derivedDataPath", "../DerivedData"]
    for flag in ("project", "workspace", "test_plan"):
        if isinstance(spec.get(flag), str):
            args += ["-testPlan" if flag == "test_plan" else f"-{flag}", spec[flag]]
    args += [f"-only-testing:{t}" for t in spec.get("only") or [] if isinstance(t, str)]
    args += [f"-skip-testing:{t}" for t in spec.get("skip") or [] if isinstance(t, str)]
    if (dest := spec.get("destination")) in (None, ""):
        return shlex.join(args) + ' -destination "platform=iOS Simulator,id=$SIM_UDID"'
    return shlex.join([*args, "-destination", dest]) if isinstance(dest, str) else None


def xcode_env(version) -> dict:
    """body.xcode（例如 "27.2"）：挑 /Applications 裡版本對得上的 Xcode 設 DEVELOPER_DIR；找不到就用預設的。"""
    valid = isinstance(version, str) and re.fullmatch(r"\d+(\.\d+)*", version)
    for app in sorted(Path("/Applications").glob("Xcode*.app")) if valid else ():
        getattr(TASK, "check", lambda: None)()  # 每個 Xcode 讀版本前都問：租約或隔離沒了就不再開程序
        with suppress(OSError, subprocess.SubprocessError):  # 讀不出版本的那個 Xcode 跳過
            found = subprocess.run(["/usr/libexec/PlistBuddy", "-c", "Print :CFBundleShortVersionString", str(app / "Contents/version.plist")],
                                   capture_output=True, text=True, timeout=30).stdout.strip()
            if found == version or found.startswith(version + "."):
                return {"DEVELOPER_DIR": str(app / "Contents/Developer")}
    return {}


def pick_simulator(runtime, env: dict) -> tuple[str, str]:
    """（機型, runtime）：最新的 iOS，或 runtime 指定的版本開頭。"""
    listed = json.loads(simctl("list", "runtimes", "available", "-j", env=env))["runtimes"]
    ios = [r for r in listed if r.get("platform", r.get("name", "")).startswith("iOS") and r.get("isAvailable", True)
           and (not runtime or str(r.get("version", "")).startswith(str(runtime)))]
    if not ios:
        raise OSError(f"這台沒有 iOS runtime{f' {runtime}' if runtime else ''}（xcodebuild -downloadPlatform iOS）")
    chosen = max(ios, key=lambda r: [int(x) for x in re.findall(r"\d+", str(r.get("version", "0")))])
    types = [t["identifier"] for t in chosen.get("supportedDeviceTypes", []) if "iPhone" in t.get("name", "")]
    return SIM_DEVICE if not types or SIM_DEVICE in types else types[-1], chosen["identifier"]


def boot(udid: str, env: dict) -> str:  # 開機等到能用，回傳 udid；開不起來就刪掉
    try:
        simctl("boot", udid, env=env)
        simctl("bootstatus", udid, "-b", timeout=600, env=env)
    except BaseException:
        remove(udid, env)
        raise
    return udid


def remove(udid: str, env: dict) -> None:
    with_suppress(lambda: simctl("shutdown", udid, env=env))
    with_suppress(lambda: simctl("delete", udid, env=env))


class Simulator:
    """一次性的 iPhone 模擬器，跑完刪掉。一次性雲端 Mac 上的 SimPool 也會先寫好偏好。"""

    def __init__(self, task_id: str, runtime=None, extra_env: dict | None = None):
        self.env, began, name = extra_env or {}, time.monotonic(), f"tower-{task_id}"[:60]
        device, chosen = pick_simulator(runtime, self.env)
        pooled = agent().SIMS.take if (ME.parent / "tower_agent.py").exists() and security.disposable_mac() else None
        self.udid, self.source = pooled(name, device, chosen, self.env) if pooled else (boot(simctl("create", name, device, chosen, env=self.env).strip(), self.env), "new")
        self.seconds = round(time.monotonic() - began, 1)
        log(f"模擬器 {self.udid}（{device}，{chosen}，{self.source}，{self.seconds} 秒）")

    def delete(self) -> None:
        remove(self.udid, self.env)


def simctl(*args: str, timeout: int = 300, env: dict | None = None) -> str:
    (check := (lambda: None) if args[0] in ("shutdown", "delete") else getattr(TASK, "check", lambda: None))()
    cmd, outer = security.native_command(security.native_user(), ["/usr/bin/xcrun", "simctl", *args], env or {})
    check()  # 關機、刪除是收尾，失效後照做，其餘不再開
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=outer)
    if done.returncode:
        raise OSError(f"simctl {args[0]}：{done.stderr.strip()[:300]}")
    return done.stdout


def xcresults(repo_dir: Path, began: float, extra_env: dict | None = None) -> list:
    """這次跑出來的 .xcresult 各一份摘要（xcresulttool get test-results summary），最多 5 份、每份 20 個失敗。"""
    src, out, cutoff = repo_dir.parent, [], time.time() - (time.monotonic() - began) - 5
    for bundle in sorted(src.rglob("*.xcresult")):
        if bundle.is_symlink() or not bundle.is_dir() or bundle.stat().st_mtime < cutoff or len(out) >= 5:
            continue
        item: dict = {"path": str(bundle.relative_to(src.parent))}
        try:
            done = as_job(repo_dir, ["/usr/bin/xcrun", "xcresulttool", "get", "test-results", "summary", "--path", str(bundle)], extra_env or {}, text=True, timeout=300)
            data = json.loads(done.stdout) if done.returncode == 0 else {}
            item.update({k: data.get(k) for k in ("result", "totalTestCount", "passedTests", "failedTests", "skippedTests",
                                                  "expectedFailures", "devicesAndConfigurations") if k in data})
            item["failures"] = [{"test": f.get("testName"), "target": f.get("targetName"), "text": str(f.get("failureText"))[:500]}
                                for f in (data.get("testFailures") or [])[:20]]
            if done.returncode:
                item["error"] = done.stderr.strip()[:300]
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            item["error"] = str(e)[:300]
        out.append(item)
    return out


def pack_artifacts(repo_dir: Path, patterns: list, log_tail: bytes, *, max_payload: int | None = None) -> tuple[bytes, dict]:
    names = security.artifact_names(repo_dir, patterns, MAX_BUILD_FILES)
    limit = MAX_PAYLOAD if max_payload is None else max_payload
    packed, header = security.pack_named_artifacts(repo_dir, names, log_tail, MAX_BUILD_CONTENT, limit)
    # ISIZE in the locally produced gzip includes tar headers and padding.
    if max_payload is not None and int.from_bytes(packed[-4:], "little") > MAX_BUILD_CONTENT:
        raise ArtifactLimit("建置產物解壓後超過上限")
    return packed, header


def with_suppress(fn) -> None:
    with suppress(OSError):
        fn()


def host_id() -> str:
    HOME.mkdir(parents=True, exist_ok=True)
    if not (path := HOME / "host").exists():
        path.write_text(secrets.token_hex(16))
    return path.read_text().strip()


def seal(header: dict, log_bytes: bytes) -> bytes:
    plain = RESULT_MAGIC + json.dumps(header).encode() + b"\n" + log_bytes
    payload, timeout = (plain, 600) if header.get("kind") == "media" else (gzip.compress(plain, mtime=0), 120)
    return age_seal(payload, timeout)


def age_seal(payload: bytes, timeout: int = 120) -> bytes:
    done = subprocess.run(["age", "-r", AGE_RECIPIENT], input=payload, capture_output=True, timeout=timeout)
    if done.returncode:
        raise OSError("age 加密失敗：" + done.stderr.decode(errors="replace")[:200])
    return done.stdout


def submit(task_id: str, lease: str, sealed: bytes) -> None:
    for wait in (0, 10, 30, 60):
        time.sleep(wait)
        code, text = 0, "連不上或逾時".encode()
        with suppress(OSError, subprocess.SubprocessError):  # 和 5xx 一樣再送
            code, text = call("POST", f"/v1/tasks/{task_id}/result", sealed, lease)
        if code == 201:
            return
        if code == 409:
            raise LeaseLost("交成果時租約沒了")
        log(f"交成果 {task_id} HTTP {code} {text[:200].decode(errors='replace')!r}，稍後再試")
    raise OSError(f"交成果 {task_id} 一直失敗")


def renew_if_due(before: float = RENEW_BEFORE) -> None:
    """報到的 key 剩不到 before 秒就續；續不了只記 log（到期後 401 再停）。"""
    info = read_json(ENROLLED)
    if (not info or any(os.environ.get(k) for k in KEY_ENV) or float(info.get("expires", 0)) / 1000 - time.time() > before
            or time.time() - float(info.get("renewed_at", 0)) < 3600):  # 效期本來就短於兩天的 key 一小時最多續一次
        return
    info["renewed_at"] = time.time()
    code, reply = call_json("POST", "/v1/keys/renew")
    if code == 200:
        info["expires"] = reply["expires"]
        write_private(ENROLLED, json.dumps(info))
        log(f"key 續到 {datetime.fromtimestamp(reply['expires'] / 1000, timezone.utc).isoformat(timespec='minutes')}")
    else:
        log(f"key 續不了：HTTP {code} {reply}")


def snapshot_recipient() -> str:
    return unpack.snapshot_recipient(HOME, SNAPSHOT_KEY, RECIPIENT)


def native_batch_ready(desktop_user) -> bool:
    return PLATFORM == "macos" and desktop_user is not None


def claim(kinds: tuple) -> tuple[dict, dict | None]:
    """領一張 kinds 裡的：回傳 (Tower 的回覆, 任務)，喊停或沒任務時任務是 None。任務的 id、lease 已是驗過格式的字串。"""
    renew_if_due()
    installed, hq = ME.resolve().parent == HOME.resolve() and not os.environ.get("TOWER_NO_UPDATE"), os.environ.get("ROA_TOWER_HQ_CHAT") == "1"
    payload: dict = {"kinds": ["hq-chat"] if hq else list(kinds)}  # 舊 Worker 不認得 hq-chat，照既有規則回 kinds_not_allowed，不建立租約
    try:
        payload["recipient"] = snapshot_recipient()
    except (OSError, subprocess.SubprocessError) as e:  # 沒有公鑰只領得到沒封存的任務，其他照常
        log(f"快照公鑰：{e}")
    desktop_user = security.desktop_user(ME)
    payload["client"] = {"code": code_hash(), "update": UPDATE_LEVEL if installed else 0, "desktop": bool(desktop_user),
                         **({"native_batch": True} if not hq and kinds == LOOP_KINDS and native_batch_ready(desktop_user) else {}),
                         **({"busy": True} if security.simulator_busy(PLATFORM, log) else {}), **(r.claim_offer() if kinds == AGENT_KINDS and (r := runs()) else {})}
    if security.desktop_unsettled() or (kinds == AGENT_KINDS and read_json(STATUS).get("state") == "halted"):
        return ({"wait": 15} if kinds == AGENT_KINDS else {"wait": 0, "reason": "desktop_unsettled"}), None
    if hq and kinds == AGENT_KINDS and ((missing := getattr(r, "chat_missing", None)) is None or "hq_chat" not in payload["client"]):  # 只擋前景。背景不宣告、不帶 client.hq_chat，照送 hq-chat 收喊停和更新訊號
        raise Unready(f"HQ 專用模式條件不齊（{missing() if missing else '少了同版的 tower_runs.py'}），不領一般票")
    asked, (code, reply) = time.monotonic(), call_json("POST", "/v1/claim", payload)
    if code != 200:
        raise OSError(f"領任務失敗：HTTP {code} {reply}")
    if reply.get("update_required"):  # 封存的任務要新版（快照公鑰）才領得到：叫背景執行緒馬上更新，不等 10 分鐘
        UPDATE_NOW.set()
    if reply.get("stop") or not (task := reply.get("task")):
        return reply, None
    if not isinstance(task, dict):
        raise ValueError("任務格式不對")
    task.update(id=str(task.get("id") or ""), lease=str(task.get("lease") or ""), until=asked + float(task.get("lease_seconds") or 300), account=str(reply.get("account") or ""))
    if not TASK_ID.match(task["id"]) or not LEASE_RE.match(task["lease"]):  # id 會進路徑和 curl 設定，先擋
        raise ValueError("任務 id 或 lease 格式不對")
    SEALED[task["id"]] = {k: v for k, v in sealed.items() if SHA.match(str(k)) and SHA.match(str(v))} if isinstance(sealed := task.get("sealed") or {}, dict) else {}
    return reply, task


def once(single: bool = False) -> dict:
    """領一張做完。若準備期間才出現復原記號，將原因交回 loop，先復原再領單。"""
    reply, task = claim(LOOP_KINDS)
    if not task:
        if not single and not reply.get("stop") and not reply.get("reason") and reply.get("wait", 60) and (ME.parent / "tower_agent.py").exists() and os.environ.get("ROA_TOWER_HQ_CHAT") != "1":
            agent().SIMS.prepare()  # 一次性雲端 Mac 趁沒單先備好模擬器（HQ 背景不領 test、build，不備）。帳號有任務、復原占著，或別的安裝正在備，就留待下次
        return {"stop": bool(reply.get("stop")), "wait": reply.get("wait", 60), "did": None, "reason": reply.get("reason")}
    task_id, lease, account, stop, nonce, sent, cleanup_error = task["id"], task["lease"], str(reply.get("account") or ""), False, None, False, None
    (pool := getattr(sys.modules.get("tower_agent"), "SIMS", None)) and pool.wanted.set()  # 這個安裝的模擬器預備還拿著 desktop.lock：叫它做完手上那步就放，任務不等它備完（模組載入過才可能在預備）
    write_status(state="working", task=task_id, task_started=now().isoformat(timespec="seconds"))
    log(f"領到 {task_id}（第 {task.get('attempt')} 次）")
    try:
        head, body = verify(task_id, str(task.get("envelope")), account, LOOP_KINDS)
        nonce = head["nonce"]
        keep_native = head.get("native_batch") is True
        native_batch = keep_native or "native_after" in head
        result = run_ci_test(task_id, lease, body, int(task.get("attempt") or 1), float(task.get("lease_seconds") or 300), task.get("until", float("inf")),
                             **({"native_batch": True} if native_batch else {}),
                             **({"retired": True, "nonce": nonce} if reply.get("retired") is True and not keep_native else {}))
        if not result.get("sent"):
            submit(task_id, lease, seal(result["header"], result["log"]))
            remember(nonce)
        stop, sent, cleanup_error = result["stop"], True, result.get("cleanup_error")
        did = f"{task_id} {result['header']['status']}（{result['header']['seconds']} 秒）"
    except Rejected as e:
        did = reject(task_id, lease, nonce, e)
    except LeaseLost as e:
        log(f"放棄 {task_id}：{e}")
        did = f"{task_id} 放棄：{e}"
    except (OSError, subprocess.SubprocessError) as e:  # 往上丟：loop 退避後才再領，不會馬上又領回同一張
        log(reject(task_id, lease, None, e))
        raise
    finally:
        if (cleanup_error is not None or (not sent and (sys.exc_info()[1] or security.EXPOSED))) and security.desktop_modules(ME):
            agent().desktop_module().undelivered(task_id, cleanup_error if cleanup_error is not None else sys.exc_info()[1], delivered=cleanup_error is not None)
    write_status(state="idle", task=None, last=did, done=int(json.loads(STATUS.read_text()).get("done", 0)) + 1)
    log(did)
    return {"stop": stop, "wait": 0, "did": did, "sent": sent, **({"cleanup_error": cleanup_error} if cleanup_error else {})}


def prereqs() -> int:
    missing = ("沒有 Tower 網址（TOWER_URL 或 ~/.roa-tower/url）" if not URL
               else next((f"找不到 {tool}" for tool in ("curl", OPENSSL, "age") if not shutil.which(tool)), ""))
    if missing:
        print(f"tower: {missing}，先跑 install.sh", file=sys.stderr)
        return 2
    return 0


def code_hash(path: Path | None = None) -> str:
    return hashlib.sha256((path or ME).read_bytes()).hexdigest()


def leftover_desktop() -> str:
    """別的安裝正常持鎖就等它放。拿到獨占鎖後記號還在才是殘留，這時才需要復原模組。回傳收不掉的原因，loop 收到就不領單（復原停單是我們加的，因為同機任務共用帳號、桌面和系統狀態）。"""
    try:
        with ExitStack() as stack:
            security.desktop_lock(stack, Rejected, lambda: None)
            if not security.DESKTOP_ACTIVE.exists():
                return ""
    except Rejected as e:
        return str(e)
    return agent().recover_desktop() if security.desktop_modules(ME) else "清理桌面需要 tower_agent.py 和 tower_desktop.py"  # 放鎖後由 desktop 自己拿獨占鎖、重查記號


def loop(single: bool = False) -> int:
    if code := prereqs():
        return code
    version = ""
    with suppress(OSError, subprocess.SubprocessError):
        version = subprocess.run([OPENSSL, "version"], capture_output=True, text=True, timeout=30).stdout
    if not re.match(r"OpenSSL [3-9]", version):  # LibreSSL 驗不了 Ed25519，每張都會被當成簽章不對而拒收
        print(f"tower: {OPENSSL} 是 {version.strip() or '?'}，要 OpenSSL 3（重跑 install.sh）", file=sys.stderr)
        return 2
    HOME.mkdir(parents=True, exist_ok=True)
    if not security.try_lock(lock := (HOME / "loop.lock").open("w")):
        return print("tower: 這台已經有一個 loop 在跑") or 0
    security.desktop_modules(ME) and agent().desktop_module()  # 一開始就載入：之後自動更新換掉磁碟上的檔，這個 loop 仍整套用同一版
    pid, hq = os.getpid(), os.environ.get("ROA_TOWER_HQ_CHAT") == "1"
    write_status(state="idle", loop=True, stopped=False, url=URL, pid=pid, code=code_hash(), handoff=None if single else pid, hq=hq)
    def halt(prefix: str, error: str) -> int:
        log(f"{prefix}：{error}")
        write_status(state="halted", loop=False, stopped=True, error=error[:300])  # 復原停單：run、run --loop 看到就結束，不重開
        try:
            ask(event="desktop_halted")
        except (Unauthorized, OSError, subprocess.SubprocessError, ValueError) as e:
            with_suppress(lambda: log(f"桌面停單事件上報失敗，停單照舊：{e}"))
        return 2

    log("loop 開始")
    restart, failures, ended = None, 0, None
    while True:
        if security.desktop_unsettled():  # 啟動時和每次領單前都看：上一張收尾沒確認也留著記號。查不到 VM 身分也進來，復原那一步回原因、照樣停單
            if not (single or restart or security.desktop_modules(ME)) and ME.with_name("tower_agent.py").is_file() and agent().updated():
                agent().reopen(lock)  # 啟動時缺復原模組的安裝版先照 Mini 簽的清單補齊，重開成新版才復原、領單
            if error := leftover_desktop():
                return halt("領單前沒收掉上次的桌面，記號留著", error)
        if ended is not None:  # once 領過的那張有了結果，仍在的記號也收妥：不領第二張
            return write_status(loop=False) or ended
        if not restart:  # 第一輪：復原完才備任務帳號、開背景執行緒
            security.ensure_job_user(log)
            restart = agent().start_chores(single) if ME.with_name("tower_agent.py").is_file() else threading.Event()
        if (retired := not single and (status := read_json(STATUS)).get("retire") == pid) and status.get("hq_want") is (not hq):  # 在途的領單與任務已做完，由前景照目標模式重開
            write_status(loop=False, retire=None, hq_want=None)
            return log("前景換了模式，loop 在兩張之間結束") or 0
        if restart.is_set() or retired:  # 換版只在這裡交接（自己更新了，或 run 留話說這個 loop 是舊版）：兩張之間，沒有在途領單。once 不接受留話，只領一張、照自己的結束碼結束
            agent().reopen(lock)
        try:
            got = once(single)
            failures = 0
        except Unauthorized as e:
            log(f"停下：{e}")
            write_status(state="unauthorized", loop=False, stopped=True, error=f"{e}；請 Asoul 發一張新的報到 token 再報到")
            return 3
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            failures += 1
            log(f"出錯（連續第 {failures} 次）：{e}")
            write_status(state="error", error=str(e)[:300])
            got = {"stop": False, "wait": min(600, 30 * 2 ** min(failures, 4)), "did": None}
        if err := got.get("cleanup_error"):
            return halt("交件後收尾沒收完，記號留著並停單", str(err) or type(err).__name__)
        if got["stop"]:
            write_status(state="stopped", loop=False, stopped=True)
            log("Tower 喊停，loop 結束")
            return 0
        if single and got.get("reason") != "desktop_unsettled":  # 先回頂端復原仍在的記號（收不掉照樣停單）。這張沒交件或出錯回 1
            ended = int(bool(failures) or got.get("sent") is False)
        elif got["wait"]:
            write_status(state="waiting" if failures == 0 else "error", next_ask=(now() + timedelta(seconds=got["wait"])).isoformat(timespec="seconds"))
            restart.wait(got["wait"])


def agent():
    import tower_agent
    tower_agent.T = sys.modules[__name__]
    return tower_agent


def runs():
    """用安裝目錄現在的 tower_runs.py：檔案換過就重新載入（security.sibling_module），缺檔、載不進來或 API 不相容都不宣告指定模型。"""
    with suppress(Exception):
        if getattr(mod := security.sibling_module(ME, "tower_runs"), "API", 0) == 3:
            vars(mod)["T"] = sys.modules[__name__]
            return mod
    return None


def hold(minutes: float | None) -> int:
    return prereqs() or agent().start(minutes)


def ask(*, event: str | None = None, text: str = "") -> int:
    text = "Tower 復原上次的桌面失敗，已停止領單。細節在 VM 的 tower.log。" + getattr(sys.modules.get("tower_desktop"), "LEFT", "") if event else text  # LEFT 只有固定的步驟和錯誤類別
    with suppress(ValueError):
        text = text or question_text(sys.stdin)
    if not text:
        print("tower: 提問從 stdin 給，1～20000 字", file=sys.stderr)
        return 2
    header = {"kind": "question", "host": host_id(), "task": json.loads(STATUS.read_text()).get("task") if not event and STATUS.exists() else None,
              "asked_at": now().isoformat(timespec="seconds"), "log_sha256": hashlib.sha256(text.encode()).hexdigest(),
              **({"event": event} if event else {})}
    sealed, code, reply = seal(header, text.encode()), 0, b""
    for wait in (0, 10, 30, 60) if event else (0,):  # 停單通報同一包最多送 4 次：連不上、逾時或 5xx 才再送。提問照舊只送一次
        time.sleep(wait)
        with suppress(*((OSError, subprocess.SubprocessError) if event and wait < 60 else ())):
            code, reply = call("POST", "/v1/upload/question", sealed)
            if code < 500:
                break
    if event and code != 201:
        raise OSError(f"HTTP {code} {reply[:200]!r}")
    if not event:
        print("tower: 送出了" if code == 201 else f"tower: 送不出去 HTTP {code} {reply[:200]!r}")
    return 0 if code == 201 else 1


def write_private(path: Path, text: str) -> None:
    unpack.write_private(HOME, path, text)


def enroll(args: list[str]) -> int:
    """tower.py enroll [-] [--url 網址]：token 換這台的 key，存 KEY_FILE（0600）。一般報到 token 只能用一次。"""
    global URL
    def fail(msg: str, code: int = 2) -> int:
        print(f"tower: {msg}", file=sys.stderr)
        return code

    if "--url" in args:
        i = args.index("--url")
        URL = args[i + 1].strip().rstrip("/") if i + 1 < len(args) else ""
        args = args[:i] + args[i + 2:]
    if args not in ([], ["-"]):
        return fail("報到請從 stdin 或隱藏提示輸入 token")
    try:
        URL = security.tower_base(URL)
    except ValueError:
        return fail("報到需要 HTTPS Tower 網址")
    token = (sys.stdin.readline(128) if args == ["-"] else os.environ.get("TOWER_ENROLL_TOKEN") or (getpass.getpass("報到 token：") if sys.stdin.isatty() else "")).strip()
    if not token and args != ["-"] and not os.environ.get("TOWER_ENROLL_TOKEN") and not sys.stdin.isatty():
        return fail("請用 enroll - 從 stdin 讀報到 token")
    if not re.fullmatch(r"rte_[0-9a-f]{32}", token):
        return fail("報到 token 格式不符")
    name = f"{PLATFORM} {os.uname()[1][:40]} {host_id()[:8]}"
    code, reply = call_json("POST", "/v1/enroll", {"token": token, "name": name})
    if code != 201 or not re.fullmatch(r"rtk_[0-9a-f]{64}", str(reply.get("key", ""))):
        return fail(f"報到失敗 HTTP {code}（token 過期、用完或作廢；要一張新的）", 1)
    key = reply.pop("key")
    for path, content in ((HOME / "key-binding.json", json.dumps(security.binding(key, URL))), (KEY_FILE, key + "\n"), (HOME / "url", URL + "\n"), (ENROLLED, json.dumps(reply))):
        write_private(path, content)
    write_status(state="idle", stopped=False, error=None)
    log(f"報到成功：{reply.get('account')} key {reply.get('key_id')}")
    until = datetime.fromtimestamp(reply["expires"] / 1000, timezone.utc).isoformat(timespec="minutes")
    print(f"tower: 報到成功，帳號 {reply.get('account')}、key 編號 {reply.get('key_id')}、平台 {reply.get('platforms')}、"
          f"類型 {reply.get('kinds')}，到 {until}{'' if not reply.get('kinds') else '（快到期會自己續）'}。key 存在 {KEY_FILE}（0600），不要印出來。")
    if reply.get("kinds") and PLATFORM not in reply.get("platforms", []):  # 沒有 kinds：只回報的 key（/report），不領工作，送用量交給 report.py
        print(f"tower: 注意：這台是 {PLATFORM}，但 key 只准 {reply.get('platforms')}，領不到任務。", file=sys.stderr)
    if not reply.get("kinds"):
        spare = f"這張 token 還能給 {reply['uses_left']} 台用。" if reply.get("uses_left") else "這張 token 用完了，不要轉給別人。"
        print(f"這把 key 只回報用量、不領工作，不用執行 run。{spare}下一步：照 {URL}/report 第 3 步執行 `{sys.executable} {Path(os.environ.get('CLOUD_INBOX_HOME') or Path.home() / '.claude/cloud-inbox') / 'report.py'} send`。")  # 回報目錄同 report.py 的 HOME
    elif (ME.parent / "tower_agent.py").exists():
        print(f"下一步：{agent().again()}。")
    return 0


def show_status() -> int:
    print(json.dumps({"url": URL, **(json.loads(STATUS.read_text()) if STATUS.exists() else {})}, ensure_ascii=False, indent=1))
    if LOG.exists():
        print("".join(LOG.read_text().splitlines(keepends=True)[-20:]), end="")
    return 0


if __name__ == "__main__":
    with_args = {"enroll": enroll, "child-token": lambda rest: agent().child_token(rest), "report-token": lambda rest: agent().child_token(rest, report=True),
                 "task-exec": lambda rest: agent().task_exec(rest), "done": lambda rest: agent().agent_done(rest),
                 "runs": lambda rest: (r := runs()) and r.main(rest) or (0 if r else sys.exit("tower: 少了同版的 tower_runs.py"))}  # 後面的參數自己解析
    if sys.argv[1:2] and sys.argv[1] in with_args:
        sys.exit(with_args[sys.argv[1]](sys.argv[2:]))
    if sys.argv[1:3] == ["run", "--loop"]:
        rest = sys.argv[3:]
        if rest[:1] == ["--minutes"] and len(rest) == 2 and re.fullmatch(r"\d+(\.\d+)?", rest[1]) and 0 < float(rest[1]) <= 600:
            sys.exit(hold(float(rest[1])))
        sys.exit(hold(9) if not rest else __doc__)
    if sys.argv[1:2] in (["publish"], ["send-media"], ["replies"]):  # 在同目錄的 release.py（檔頭已把這個目錄放進 sys.path）：install.sh 先裝好它才換 tower.py
        import release
        sys.exit(getattr(release, sys.argv[1].replace("-", "_"))(sys.modules[__name__], sys.argv[2:]))
    commands = {"run": lambda: hold(None), "loop": loop, "once": lambda: loop(single=True), "status": show_status, "ask": ask,
                "beat": lambda: agent().agent_beat(), "job-user": lambda: security.job_user()}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    sys.exit(commands[sys.argv[1]]())
