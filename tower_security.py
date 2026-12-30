"""Credential, export, and job boundaries shared by the installed Tower clients."""
from __future__ import annotations

import errno, fcntl, grp, hashlib, io, json, os, pwd, re, selectors, shutil, signal, socket, stat, subprocess, sys, tarfile, tempfile, threading, time, zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Literal, overload
from urllib.parse import urlsplit

ORIGIN = re.compile(r"https://(?:[a-z0-9.-]+|\[[0-9a-f:]+\])(?::[0-9]{1,5})?/?", re.I | re.ASCII)
UPDATE_FILES = ("tower_unpack.py", "tower_security.py", "tower_desktop.py", "tower_agent.py", "tower.py", "release.py", "report.py")  # 簽章與更新共用，先換相依檔


@contextmanager
def open_regular_beneath(root: Path, relative: Path):
    """Open a regular export input without following links in any component."""
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError("expected a relative file path")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, directory_flags)
    try:
        for component in relative.parts[:-1]:
            child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(relative.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ValueError("expected a regular file")
        with os.fdopen(fd, "rb") as stream:
            yield stream
    finally:
        os.close(directory)


def safe_glob(pattern) -> bool:
    return isinstance(pattern, str) and 0 < len(pattern) < 200 and not pattern.startswith("/") and ".." not in Path(pattern).parts


class ArtifactReader:
    """Hash exactly the bytes consumed by tar, including when the input is changing."""

    def __init__(self, stream):
        self.stream, self.digest = stream, hashlib.sha256()

    def read(self, count: int = -1) -> bytes:
        data = self.stream.read(count)
        self.digest.update(data)
        return data


class ArtifactLimit(Exception):
    """建置產物超過封存預算。"""


class OutputLimit(subprocess.SubprocessError, ArtifactLimit):
    """A subprocess exceeded its caller's output budget."""


@overload
def bounded_run(argv, *, timeout: float, limit: int = ..., check: bool = ..., text: Literal[False] = False,
                **kwargs) -> subprocess.CompletedProcess[bytes]: ...


@overload
def bounded_run(argv, *, timeout: float, limit: int = ..., check: bool = ..., text: Literal[True],
                **kwargs) -> subprocess.CompletedProcess[str]: ...


def bounded_run(argv, *, timeout: float, limit: int = 4 << 20, check: bool = False, text: bool = False, **kwargs):
    """Capture stdout within a byte budget, drain stderr, and reap the process on failure."""
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, **kwargs) as proc:
        try:
            assert proc.stdout is not None and proc.stderr is not None  # both requested with PIPE
            with selectors.DefaultSelector() as pipes:
                pipes.register(proc.stdout, selectors.EVENT_READ)
                pipes.register(proc.stderr, selectors.EVENT_READ)
                while pipes.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    for key, _ in pipes.select(remaining):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            pipes.unregister(key.fileobj)
                        elif key.fileobj is proc.stdout:
                            if len(stdout) + len(chunk) > limit:
                                raise OutputLimit(f"指令輸出超過 {limit} bytes")
                            stdout.extend(chunk)
                        else:
                            stderr.extend(chunk[:max(0, 65536 - len(stderr))])
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            raise
    if text:
        done = subprocess.CompletedProcess(argv, code, stdout.decode(), stderr.decode(errors="replace"))
    else:
        done = subprocess.CompletedProcess(argv, code, bytes(stdout), bytes(stderr))
    if check:
        done.check_returncode()
    return done


def artifact_names(repo_dir: Path, patterns: list, max_files: int, *, suffix: str = "") -> list[Path]:
    names = set()
    for pattern in filter(safe_glob, patterns):
        for path in repo_dir.glob(pattern):
            if path.name.lower().endswith(suffix) and not path.is_symlink() and path.is_file():
                names.add(path.relative_to(repo_dir))
                if len(names) > max_files:
                    raise ArtifactLimit("建置產物檔案數超過上限")
    return sorted(names)


def pack_named_artifacts(repo_dir: Path, names: list[Path], log_tail: bytes, max_content: int, max_payload: int) -> tuple[bytes, dict]:
    """把產物和 log 打成 tar.gz，header 列每個產物的路徑、大小、SHA-256。"""
    remaining = max_content - len(log_tail)
    items, out = [], io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo("build.log")
        info.size = len(log_tail)
        tar.addfile(info, io.BytesIO(log_tail))
        for relative in names:
            with ExitStack() as stack:
                try:
                    stream = stack.enter_context(open_regular_beneath(repo_dir, relative))
                except (OSError, ValueError):
                    continue
                attrs = os.fstat(stream.fileno())
                remaining -= attrs.st_size
                if remaining < 0:
                    raise ArtifactLimit("建置產物內容超過上限")
                info = tarfile.TarInfo(f"artifacts/{relative}")
                info.size, info.mode = attrs.st_size, stat.S_IMODE(attrs.st_mode) & 0o777
                reader = ArtifactReader(stream)
                tar.addfile(info, reader)
                items.append({"path": relative.as_posix(), "bytes": info.size, "sha256": reader.digest.hexdigest()})
                if out.tell() > max_payload:
                    raise ArtifactLimit("建置產物封存超過上限")
    if out.tell() > max_payload:
        raise ArtifactLimit("建置產物封存超過上限")
    return out.getvalue(), {"artifacts": items}


def curl_quote(value: str) -> str:
    if any(c in value for c in "\r\n\x00"):
        raise ValueError("curl 設定值含控制字元")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def question_text(stream, limit: int = 20_000) -> str:
    """Apply strip() and the character limit without buffering unbounded stdin."""
    chunks, seen, end = [], 0, 0
    while chunk := stream.read(4096):
        if not seen:
            chunk = chunk.lstrip()
        trimmed = chunk.rstrip()
        if trimmed:
            end = seen + len(trimmed)
            if end > limit:
                raise ValueError("提問過長")
        if seen < limit and chunk:
            chunks.append(chunk[:limit - seen])
        seen += len(chunk)
    return "".join(chunks)[:end]


def https_origin(url: str) -> str:
    if not ORIGIN.fullmatch(url):
        raise ValueError("Tower 網址需為單一 HTTPS origin")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return "https://" + (f"[{host}]" if ":" in host else host) + (f":{parsed.port}" if parsed.port not in (None, 443) else "")


def start_sentence(url: str, pin: str, token: str, page: str = "start", action: str = "照做") -> str:
    """Mini 與雲端主串共用的報到指令，附上 Mini 確認的安裝檔雜湊。"""
    return f"讀 {url}/{page} {action}；install.sh 的 SHA-256 必須是 {pin}，不合就停下回報、不要執行，{'回報' if page == 'report' else '報到'} token 是 {token}"


def private_text(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("憑證須為自己擁有的私用一般檔案")
        text = fh.read(4097)
        if len(text) > 4096:
            raise ValueError("憑證檔案大小不符")
        return text.strip()


def binding(key: str, url: str) -> dict:
    return {"origin": https_origin(url), "sha256": hashlib.sha256(key.encode()).hexdigest()}


def file_key(path: Path, url: str) -> str:
    key = private_text(path)
    if not re.fullmatch(r"rtk_[a-f0-9]{64}", key):
        raise ValueError("報到 key 格式不符")
    saved = json.loads(private_text(path.with_name("key-binding.json")))
    if saved != binding(key, url):
        raise ValueError("報到 key 與目的站未綁定，請在正確的站重新報到")
    return key


def static_key(key: str, url: str) -> str:
    if https_origin(os.environ.get("TOWER_KEY_ORIGIN", "")) != https_origin(url):
        raise ValueError("靜態 key 只可傳給 TOWER_KEY_ORIGIN 指定的站")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", key):
        raise ValueError("靜態 key 格式不符")
    return key


SYSTEM_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def native_user():
    """TOWER_JOB_USER；沒設時，一次性 Mac（disposable_mac）才讀 ensure_job_user 寫的 <TOWER_HOME>/job-user。"""
    if sys.platform != "darwin":
        return None
    name = os.environ.get("TOWER_JOB_USER") or (configured_job_user() if disposable_mac() else "")
    return checked_job_user(name) if name else None


def checked_job_user(name: str):
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", name):
        raise ValueError("TOWER_JOB_USER 名稱不合法")
    user = pwd.getpwnam(name)
    privileged = {grp.getgrnam(group).gr_gid for group in ("admin", "wheel")}
    if user.pw_uid in (0, os.geteuid()) or privileged.intersection(os.getgrouplist(name, user.pw_gid)):
        raise ValueError("TOWER_JOB_USER 須為與 runner 分開的非管理員帳號")
    return user


def desktop_modules(runner: Path) -> bool:
    return all(runner.with_name(name).is_file() for name in ("tower_agent.py", "tower_desktop.py"))


def desktop_user(runner: Path):
    """領單和執行前共用。能力篩選是我們加的，不是 Asoul 說的，避免舊 runner 略過 body.desktop 直接交件。"""
    try:
        return (desktop_modules(runner) and not os.environ.get("TOWER_JOB_USER") and native_user()) or None
    except (OSError, ValueError, KeyError):
        return None


JOB_USER_NAME = "roatowerjob"  # 一次性雲端 Mac（Grok 的 macOS VM）自己建的任務帳號。
JOB_SUDOERS = "/etc/sudoers.d/roa-tower-job"
JOB_WORK_ROOT = Path("/private/var/roa-tower-native")
DESKTOP_ACTIVE, DESKTOP_LOCK, SHIELD_LOCK = (JOB_WORK_ROOT / name for name in ("desktop-active", "desktop.lock", "shield.lock"))
GROK_MAC = ("lume", "Grok-Build")  # Grok 雲端 Mac 映像的 runner 帳號與主機名稱開頭


def desktop_lock(stack: ExitStack, refused: type[Exception], check, *, wait: bool = True):
    try:
        lock = stack.enter_context(os.fdopen(os.open(DESKTOP_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b"))
        while True:
            check()
            with suppress(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock
            if not wait:
                return None
            time.sleep(1)
    except OSError as e:
        raise refused(f"開不了桌面的鎖：{e}"[:300]) from e


def _tower_home() -> Path:
    return Path(os.environ.get("TOWER_HOME") or Path.home() / ".roa-tower")


def _sysctl(name: str) -> str:
    try:
        done = subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, timeout=10)
        return done.stdout.strip() if done.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def disposable_mac() -> bool | None:
    """有一次性訊號的 Mac 才查 VM 狀態，無法確認時回傳 None。"""
    if sys.platform == "darwin" and (
            os.environ.get("ROA_DISPOSABLE_VM") == "1"
            or (pwd.getpwuid(os.geteuid()).pw_name == GROK_MAC[0] and socket.gethostname().startswith(GROK_MAC[1]))):
        return {"0": False, "1": True}.get(_sysctl("kern.hv_vmm_present"))
    return False


def desktop_unsettled() -> bool:
    """復原記號還在、桌面未確認收妥：loop、once、兩種 run、送領單前的重查和請舊版 loop 換版共用，是就不領新單。手動帳號和確定不是一次性雲端 Mac 的不算；記號在但 VM 身分查不到（None）也算，因為下一張會共用桌面、任務帳號和 pf。"""
    return DESKTOP_ACTIVE.exists() and not os.environ.get("TOWER_JOB_USER") and disposable_mac() is not False


def configured_job_user() -> str:
    try:
        name = private_text(_tower_home() / "job-user")
    except (OSError, ValueError):
        return ""
    return name if name == JOB_USER_NAME else ""


def ensure_job_user(log=print, *, wait: bool = True) -> str | None:
    if os.environ.get("TOWER_JOB_USER") or not disposable_mac():  # 實體機不建帳號、不碰 sudo。
        return None
    home = _tower_home()
    marker, wrote_sudoers, stack = home / "job-user", False, ExitStack()
    try:
        if home.is_symlink():
            raise ValueError("TOWER_HOME 不可為符號連結")
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(home, 0o700)
        user = _create_job_user(log, stack, wait)
        if user is None:
            return None
        wrote_sudoers = True
        _verify_job_user(user)
        with tempfile.NamedTemporaryFile(mode="w", dir=home, prefix=".job-user.", delete=False) as fh:
            stack.callback(Path(fh.name).unlink, missing_ok=True)
            fh.write(JOB_USER_NAME + "\n")
            fh.flush()
            os.replace(fh.name, marker)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
        if not home.is_symlink():
            with suppress(OSError):
                marker.unlink(missing_ok=True)
        if wrote_sudoers:
            with suppress(OSError, subprocess.SubprocessError):
                _root("/bin/rm", "-f", JOB_SUDOERS)
        detail = getattr(e, "stderr", b"") or b""
        detail = detail.decode(errors="replace") if isinstance(detail, bytes) else str(detail)
        log(f"任務帳號沒設好，模擬器任務交回 Mini：{e} {detail.strip()[:200]}".strip())
        return None
    finally:
        stack.close()
    log(f"任務帳號 {JOB_USER_NAME} 設好了：Xcode、模擬器可用，test／build 用它跑")
    return JOB_USER_NAME


def job_user() -> int:  # install.sh 在 Mac 上設定任務帳號，結束碼一律為 0。
    if not disposable_mac():
        print("tower: 不是一次性雲端 Mac，不建任務帳號（要跑模擬器就自己設 TOWER_JOB_USER）")
        return 0
    ensure_job_user(lambda message: print(f"tower: {message}", flush=True), wait=False)
    return 0


def _root(*argv: str, stdin: str = "", timeout: int = 120) -> str:
    return subprocess.run(["/usr/bin/sudo", "-n", *argv], check=True, capture_output=True, text=True, timeout=timeout, input=stdin).stdout


def _create_job_user(log, stack, wait):
    runner = pwd.getpwuid(os.geteuid())
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", runner.pw_name):
        raise ValueError("runner 帳號名稱不合法")
    os.chmod(runner.pw_dir, 0o700)  # 任務帳號在 staff 群組：runner 家目錄（key、proxy 授權）不給群組讀。鎖忙延後設定時也先收緊
    _root("/usr/bin/install", "-d", "-m", "0711", "-o", runner.pw_name, "-g", "staff", str(JOB_WORK_ROOT))  # 取鎖前只建鎖的父目錄（新 VM 還沒有）
    # 我們加的，不是 Asoul 說的：各安裝共用帳號、桌面與系統狀態，重置會中斷 simctl，誤判驗證失敗會移除 sudoers。鎖留到 ensure_job_user 結束
    if not desktop_lock(stack, OSError, lambda: None, wait=wait):
        log("桌面鎖使用中，任務帳號交由 loop 或 once 啟動時再設定")
        return None
    name, home = JOB_USER_NAME, f"/Users/{JOB_USER_NAME}"
    try:
        pwd.getpwnam(name)
    except KeyError:
        used = {u.pw_uid for u in pwd.getpwall()}
        uid = next(i for i in range(600, 1000) if i not in used)
        _root("/usr/bin/dscl", ".", "-create", home)
        for key, value in (("UniqueID", str(uid)), ("PrimaryGroupID", "20"), ("UserShell", "/bin/zsh"),
                           ("NFSHomeDirectory", home), ("RealName", "Roa Tower job"), ("Password", "*"), ("IsHidden", "1")):
            _root("/usr/bin/dscl", ".", "-create", home, key, value)
        log(f"建了任務帳號 {name}（uid {uid}，非管理員，新建時沒有可用密碼）")
    user = checked_job_user(name)
    if user.pw_dir != home or Path(home).is_symlink():
        raise ValueError("任務帳號家目錄不符")
    _root("/usr/bin/install", "-d", "-m", "0700", "-o", name, "-g", "staff", home)
    with tempfile.TemporaryDirectory() as tmp:
        rule = Path(tmp) / "roa-tower-job"
        rule.write_text(f"{runner.pw_name} ALL=({name}) NOPASSWD: ALL\n")
        _root("/usr/sbin/visudo", "-cf", str(rule))
        _root("/usr/bin/install", "-m", "0440", "-o", "root", "-g", "wheel", str(rule), JOB_SUDOERS)
    return user


def _verify_job_user(user) -> None:
    def run(argv: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
        cmd, env = native_command(user, argv, {}, cwd=user.pw_dir)  # 家目錄都是 0700，先切帳號再用 env -C 切目錄。
        return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
    if run(["/usr/bin/true"]).returncode:
        raise OSError("runner 用 sudo -n -u 切不到任務帳號")
    for private in (Path(pwd.getpwuid(os.geteuid()).pw_dir), _tower_home()):
        if run(["/bin/ls", str(private)]).returncode == 0:
            raise OSError(f"任務帳號讀得到 {private}")
    if run(["/usr/bin/sudo", "-n", "/usr/bin/true"]).returncode == 0:
        raise OSError("任務帳號能提權")
    if run(["/usr/bin/xcodebuild", "-version"]).returncode:
        raise OSError("任務帳號跑不了 xcodebuild")
    listed = run(["/usr/bin/xcrun", "simctl", "list", "runtimes", "-j"])
    runtimes = (json.loads(listed.stdout or "{}").get("runtimes") or []) if listed.returncode == 0 else []
    if not any(r.get("isAvailable") and str(r.get("platform") or r.get("name") or "").startswith("iOS") for r in runtimes):
        raise OSError(f"任務帳號的 CoreSimulator 沒有可用的 iOS runtime（結束碼 {listed.returncode}）")
    git = ["/usr/bin/git", "config", "--global", "--replace-all", "safe.directory", f"{JOB_WORK_ROOT}/*"]  # 快照屬於 runner，roa-checks 濾掉 GIT_CONFIG_*。
    if run([*git, rf"^(/private/tmp|{JOB_WORK_ROOT})/\*$"], timeout=60).returncode:
        raise OSError("任務帳號的 git safe.directory 設不起來")


EXPOSED = None  # 最近一次隔離查不過的例外。這張沒交件時，tower_desktop.undelivered 取走，用固定用詞加密告訴 Mini
PF_ANCHOR, SHIELD_SECONDS, SHIELD_TIMEOUT = "com.apple/roa-tower-job", 5, 30  # /etc/pf.conf 本來就有 anchor "com.apple/*"：掛在底下就會套用，不用動主規則


def _lsof(*argv: str) -> str:
    done = subprocess.run(["/usr/bin/sudo", "-n", "/usr/sbin/lsof", "-nP", *argv], capture_output=True, text=True, timeout=SHIELD_TIMEOUT)
    if done.returncode == 1 and not (done.stdout or done.stderr):  # 不加 -w，只有這種結果能確認清單為空
        return ""
    if done.returncode != 0 or done.stderr or not re.fullmatch(r"(?:p\d+\n(?:u\d+\n)?(?:f.+\nn.+:\d+\n)+)+", done.stdout):
        raise OSError(f"lsof 回傳 {done.returncode}，{'有警告或錯誤' if done.stderr else '無法確認清單完整'}")
    return done.stdout


def _guarded_ports(user=None) -> set[int]:
    exclude = (f"-u^{user.pw_uid}",) if user is not None else ()  # 排除指定的任務帳號
    return {int(p) for p in re.findall(r"^n.*:(\d+)$", _lsof("-iTCP", "-sTCP:LISTEN", *exclude, "-Ffn"), re.M)} - {53}  # 保留本機 DNS


def _refresh_shield(user, *, probe: bool = False, check=lambda: None) -> None:
    with os.fdopen(os.open(SHIELD_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)) as lock, ExitStack() as stack:
        fcntl.flock(lock, fcntl.LOCK_EX)
        def listen(host: str, family) -> tuple:
            return stack.enter_context(socket.create_server((host, 0), family=family)).getsockname()

        def reaches(address: tuple) -> bool:
            cmd, env = native_command(user, ["/usr/bin/nc", "-z", "-G", "3", address[0], str(address[1])], {}, cwd=user.pw_dir)
            check()  # 租約沒了就不再用任務帳號開探測程序
            return subprocess.run(cmd, env=env, capture_output=True, timeout=30).returncode == 0

        def current() -> list[str]:
            return sorted(filter(None, map(str.strip, _root(*anchor, "-s", "rules", timeout=SHIELD_TIMEOUT).splitlines())))

        loopback = (("127.0.0.1", socket.AF_INET), ("::1", socket.AF_INET6))
        guarded = [listen(*at) for at in loopback] if probe else []
        ports, anchor = _guarded_ports(user), ("/sbin/pfctl", "-a", PF_ANCHOR)
        if any(address[1] not in ports for address in guarded):
            raise OSError("列不出本機在聽的 port")
        expected = sorted(f"block return out quick on lo0 proto tcp from any to any port = {port} user = {user.pw_uid}" for port in ports)  # IPv4、IPv6 都擋
        if current() != expected:
            _root(*anchor, "-f", "-", stdin="".join(f"{rule}\n" for rule in expected), timeout=SHIELD_TIMEOUT)
            if current() != expected:
                raise OSError("pf 載入後的規則不符")
        if not _pf_enabled():
            if not probe:
                raise OSError("pf 已停用")
            _root("/sbin/pfctl", "-E")
        if probe and not all(reaches(listen(*at)) for at in loopback):  # 對照 port 關閉後才釋放 shield.lock
            raise OSError("任務帳號連不到對照用的 port")
        if any(map(reaches, guarded)):
            raise OSError("pf 沒擋住任務帳號連 runner 的 port")


def _pf_enabled() -> bool:
    return "Status: Enabled" in _root("/sbin/pfctl", "-s", "info", timeout=SHIELD_TIMEOUT)


def shield_runner_ports(user, check=lambda: None) -> bool:
    if os.environ.get("TOWER_JOB_USER"):  # 手動指定的帳號不動 pf
        return False
    if not disposable_mac():
        raise OSError("無法確認自建帳號仍在一次性 Mac 上")

    _refresh_shield(user, probe=True, check=check)
    return True


def keep_shield(user, beat) -> None:
    global EXPOSED
    while not beat.done.is_set():
        try:
            _refresh_shield(user)
        except (OSError, subprocess.SubprocessError, UnicodeError) as e:
            if not beat.lost:
                EXPOSED, beat.lost = e, "runner_exposed"  # 當租約沒了處理：不交成果，逾時後重派
            beat.on_lost()
            return
        beat.done.wait(SHIELD_SECONDS)


def stop_job_group(user, pgid: int) -> None:  # 切到任務帳號，只停該任務程序群組裡的程序
    args = ["/usr/bin/pkill", "-KILL", "-g", str(pgid), "-u", str(user.pw_uid), ".*"]
    with suppress(OSError, subprocess.SubprocessError):
        cmd, env = native_command(user, args, {}, cwd=user.pw_dir)
        subprocess.run(cmd, env=env, capture_output=True, timeout=SHIELD_TIMEOUT)


@contextmanager
def ci_workspace(user, work: Path, beat, refused: type[Exception], check=lambda: None):
    """從下載快照到讀完結果都要更新 pf。等最後一次更新結束才判斷可否交件。重置失敗時留給復原，避免跨掛載點。check 是任務的 check_lease。"""
    try:
        shielded = user and shield_runner_ports(user, check)
    except (OSError, subprocess.SubprocessError, UnicodeError) as e:
        raise refused(f"無法確認任務帳號的本機連線隔離：{e}"[:300]) from e
    if user:
        work = native_workspace(user)
    else:
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
    with ExitStack() as stack:
        stack.callback(lambda: None if shielded and DESKTOP_ACTIVE.exists() else shutil.rmtree(work, ignore_errors=True))
        if shielded:
            watcher = threading.Thread(target=keep_shield, args=(user, beat), daemon=True)
            watcher.start()
            stack.callback(watcher.join)
        stack.callback(beat.done.set)
        yield work


def native_command(user, argv: list[str], extra: dict, *, cwd: str | None = None) -> tuple[list[str], dict]:
    if user is None:
        raise OSError("原生模擬器工作需要獨立的 TOWER_JOB_USER")
    disposable = disposable_mac()
    if disposable is None:
        raise OSError("無法確認一次性 Mac 的 VM 狀態")
    # 一次性 Mac 先切到任務帳號的 bootstrap，離開 runner 的 Aqua session。
    prefix = ["/usr/bin/sudo", "-n", "/bin/launchctl", "asuser", str(user.pw_uid)] if disposable else []
    env = {"PATH": SYSTEM_PATH, "LANG": "C", **extra, "HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name}
    return ([*prefix, "/usr/bin/sudo", "-n", "-H", "-u", user.pw_name, "--", "/usr/bin/env", "-i", *(["-C", cwd] if cwd else []),
             *(f"{k}={v}" for k, v in env.items()), *argv], {"PATH": "/usr/bin:/bin"})


def _native_root() -> Path:
    return Path("/private/tmp") if os.environ.get("TOWER_JOB_USER") else JOB_WORK_ROOT


def native_workspace(user) -> Path:
    """Only src is shared. Keep the broker's archive, inputs and output handles private."""
    work = Path(tempfile.mkdtemp(prefix="roa-tower-native-", dir=_native_root()))
    src = work / "src"
    src.mkdir(mode=0o700)
    acl = ("allow read,write,append,execute,delete_child,readattr,writeattr,readextattr,writeextattr,"
           "readsecurity,file_inherit,directory_inherit")
    try:
        for name in (user.pw_name, pwd.getpwuid(os.geteuid()).pw_name):
            subprocess.run(["/bin/chmod", "+a", f"user:{name} {acl}", str(src)], check=True)
    except BaseException:
        src.rmdir()
        work.rmdir()
        raise
    return work


def is_native_workspace(work: Path) -> bool:
    return work.parent == _native_root() and work.name.startswith("roa-tower-native-")


TOOLS_MOUNT = "/opt/roa-tools"  # body.tools 在沙盒裡的位置（唯讀）；python、go、node 的 bin 排在 PATH 最前面
TOOL_HOSTS = {"python": {"github.com"}, "wheel": {"files.pythonhosted.org"}, "go": {"proxy.golang.org"}, "node": {"nodejs.org"},
              "gomod": {"proxy.golang.org"}, "npm": {"registry.npmjs.org"}, "chromium": {"storage.googleapis.com"}, "deb": {"archive.ubuntu.com", "security.ubuntu.com"}}
# GOPROXY 的大寫字母編成 ! 加小寫字母，模組各段與版本都不能以點開頭。
GOMOD_URL = re.compile(r"https://proxy\.golang\.org/(?:(?!\.)(?:[a-z0-9~_.-]|![a-z])+/)+@v/(?!\.)(?:[a-z0-9~_.+-]|![a-z])+\.(?:zip|mod)")
# npm：package-lock.json 列的套件 tgz，照 npm 快取的內容定址格式放 <工具目錄>/npm/sha512/xx/yy/<其餘>，沙盒裡 npm ci 離線取用、照 lock 的 integrity 再驗一次
NPM_URL = re.compile(r"https://registry\.npmjs\.org/(?:@[a-z0-9~_-][a-z0-9~._-]*/)?[A-Za-z0-9~_-][A-Za-z0-9~._-]*/-/[A-Za-z0-9~_-][A-Za-z0-9~._+-]*\.tgz", re.ASCII)
# chromium：Playwright 用的 headless shell。Playwright CDN 自己也是轉到這個網址；Claude 雲端的白名單有 storage.googleapis.com、沒有 cdn.playwright.dev
CHROMIUM_URL = re.compile(r"https://storage\.googleapis\.com/chrome-for-testing-public/[0-9]+(?:\.[0-9]+){3}/linux64/chrome-headless-shell-linux64\.zip", re.ASCII)
URL_FORMAT = {"gomod": GOMOD_URL, "npm": NPM_URL, "chromium": CHROMIUM_URL}
ITEM_KEYS = {"npm": {"kind", "url", "sha512"}, "chromium": {"kind", "url", "sha256", "revision"}}  # 其他類是 kind、url、sha256
# 沙盒裡的 /tmp 是 bwrap 每次指令新開的 tmpfs，別的程序和帳號碰不到
NPM_CACHE = "/tmp/roa-npm"  # shared-tmp: ok bwrap 每次新開的 tmpfs
# npm 要能寫快取目錄（file: 依賴、暫存、log），所以在沙盒裡建目錄、每個套件檔連到唯讀的工具目錄，再跑原本的指令
NPM_SETUP = ('/usr/bin/mkdir -p "$npm_config_cache/_cacache" && /usr/bin/cp -rs --no-preserve=mode ' + TOOLS_MOUNT
             + '/npm "$npm_config_cache/_cacache/content-v2" && exec "$@"')
NPM_ENV = {"npm_config_cache": NPM_CACHE, "npm_config_offline": "true", "npm_config_audit": "false", "npm_config_fund": "false",
           "npm_config_update_notifier": "false"}
CHROMIUM_ENV = {"PLAYWRIGHT_BROWSERS_PATH": f"{TOOLS_MOUNT}/chromium", "FONTCONFIG_FILE": f"{TOOLS_MOUNT}/chromium/fonts.conf",
                "TZ": "Asia/Taipei"}  # 圖上的時間和 Mini 上看到的一樣
ORDER, RUNTIMES, NO_REDIRECT = tuple(TOOL_HOSTS), ("python", "go", "node"), ("node", "npm", "chromium")
PYTHON_REDIRECT_HOSTS = TOOL_HOSTS["python"] | {"release-assets.githubusercontent.com"}
GO_REDIRECT_HOSTS = {"storage.googleapis.com"}  # proxy.golang.org 的大檔轉到 GCS 的簽名網址
TOWER_FIRST_KINDS = ("python", "go")  # 限網的雲端連不到原下載站，先向 Tower 取（mini/tools.py 同步）
TOOL_BYTES, TOOLSETS_KEPT, TOOLSET_LAYOUT = 1 << 30, 3, 3  # 每份清單含快取命中的檔案，保留最近用過的幾份
TOOL_ITEMS, BULK_ITEMS = 64, {"gomod": 448, "npm": 1024}  # 項數上限：其他類合計、gomod、npm
NPM_FILE_BYTES, FILES_KEPT = 128 << 20, 3 << 30  # 每個 npm 下載額度、內容定址快取上限


class ToolSizeError(OSError):
    """工具檔案超過下載額度。"""


class ToolDigestError(OSError):
    """工具檔內容與 Mini 簽章的雜湊不合：絕不回退、不解開、不執行。"""


def _tool_url_allowed(url: str, hosts: set[str]) -> bool:
    origin = re.match(r"https://([^/?#]+)", url, re.I | re.ASCII)
    return bool(origin and origin[1].lower() in hosts and not re.search(r"[^!-~]|\\", url))


def _digest(item: dict) -> str:
    return item["sha512"] if item["kind"] == "npm" else item["sha256"]


def tool_list(tools) -> list[dict]:
    """body.tools（Mini 簽過）：[{kind, url, sha256}]（npm 是 sha512，chromium 另帶 Playwright 的 revision），各類只收固定的 HTTPS 站；
    python、go、node、chromium 各最多一個，wheel 要有 python、gomod 要有 go、npm 要有 node。"""
    if sys.platform != "linux":
        raise ValueError("tools 只在 Linux 準備")
    if not isinstance(tools, list) or not tools:
        raise ValueError("tools 要是非空的清單")
    for item in tools:
        if (not isinstance(item, dict) or not all(isinstance(value, str) for value in item.values())
                or item.get("kind") not in TOOL_HOSTS or set(item) != ITEM_KEYS.get(item["kind"], {"kind", "url", "sha256"})
                or not _tool_url_allowed(item["url"], TOOL_HOSTS[item["kind"]])
                or (item["kind"] in URL_FORMAT and not URL_FORMAT[item["kind"]].fullmatch(item["url"]))
                or not re.fullmatch(r"[0-9a-f]{128}" if item["kind"] == "npm" else r"[0-9a-f]{64}", _digest(item))
                or not re.fullmatch(r"[0-9]{1,8}", item.get("revision", "0"), re.ASCII)):
            raise ValueError("工具項目的類型、網址或雜湊不對")
    kinds = [item["kind"] for item in tools]
    bulk = [item["url"] for item in tools if item["kind"] in BULK_ITEMS]
    if len(kinds) - len(bulk) > TOOL_ITEMS or any(kinds.count(kind) > most for kind, most in BULK_ITEMS.items()):
        raise ValueError(f"tools 最多 {TOOL_ITEMS} 項，另加 {BULK_ITEMS['gomod']} 項 gomod、{BULK_ITEMS['npm']} 項 npm")
    needs = {"wheel": "python", "gomod": "go", "npm": "node"}
    if any(kinds.count(kind) > 1 for kind in (*RUNTIMES, "chromium")) or any(k in kinds and need not in kinds for k, need in needs.items()):
        raise ValueError("tools 的 python、go、node、chromium 各最多一個，有 wheel 就要有 python，有 gomod 就要有 go，有 npm 就要有 node")
    if len(set(bulk)) != len(bulk):
        raise ValueError("gomod、npm 有重複的網址")
    return tools


def _tool_mirror(tower_home: Path) -> tuple[str, str] | None:
    """從環境變數或 TOWER_HOME/url 取綁定好的 Tower 網址與 key；沒設網址時回傳 None。"""
    raw = os.environ.get("TOWER_URL", "").strip()
    if not raw and (tower_home / "url").exists():
        with open_regular_beneath(tower_home, Path("url")) as fh:
            raw = fh.read(4096).decode("utf-8").strip()
    if not raw:
        return None
    origin = https_origin(raw)
    env_key = next((os.environ[k] for k in ("TOWER_KEY", "CLOUD_INBOX_KEY") if os.environ.get(k)), "")
    return origin, static_key(env_key, origin) if env_key else file_key(tower_home / "key", origin) if (tower_home / "key").exists() else ""


def _curl_tool(config: list[str], dest: Path, budget: int, fmt: str, *, fail: bool) -> subprocess.CompletedProcess:
    import tower_unpack
    cmd = ["curl", "-q", "--globoff", "-fsS" if fail else "-sS", "--proto", "=https", "--retry", "2", "--max-time", "900",
           "--max-filesize", str(budget), "-o", str(dest), "-w", fmt, "-K", "-"]
    return subprocess.run(tower_unpack.limited_download(cmd, budget), input=("\n".join(config) + "\n").encode("ascii"),
                          capture_output=True, timeout=960)


def _fetch_tool(item: dict, dest: Path, budget: int, check=lambda: None, mirror: tuple[str, str] | None = None) -> int:
    url, kind, downloaded = item["url"], item["kind"], 0
    hosts = {"python": PYTHON_REDIRECT_HOSTS, "go": GO_REDIRECT_HOSTS, "gomod": GO_REDIRECT_HOSTS}.get(kind, TOOL_HOSTS[kind])
    mirror_error = ""
    if mirror and kind in TOWER_FIRST_KINDS:
        check()
        if budget <= 0:
            raise ToolSizeError("工具已達下載大小上限")
        origin, key = mirror
        config = [f"url = {curl_quote(f'{origin}/v1/tools/{_digest(item)}')}"]
        if key:
            config.append(f"header = {curl_quote('X-Inbox-Key: ' + key)}")
        try:
            done = _curl_tool(config, dest, budget, "%{http_code}", fail=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            mirror_error = f"；Tower 下載失敗（{type(exc).__name__}）"
        else:
            status = done.stdout.decode("ascii").strip()
            if not done.returncode and status == "200":  # 收到檔案後的檢查失敗，不能換來源
                if (size := dest.stat().st_size) > budget:
                    raise ToolSizeError("工具已達下載大小上限")
                try:
                    _verify_tool(dest, _digest(item))
                except ToolDigestError:
                    dest.unlink(missing_ok=True)
                    raise
                return size
            mirror_error = f"；Tower 下載失敗（HTTP {status}，curl {done.returncode}）"
        dest.unlink(missing_ok=True)
    for _ in range(6):
        check()  # 每次新下載、每次跟轉址前都問：租約沒了就不再連出去
        if downloaded >= budget:
            raise ToolSizeError("工具已達下載大小上限")
        done = _curl_tool([f"url = {curl_quote(url)}"], dest, budget - downloaded, "%{http_code}\n%{redirect_url}", fail=True)
        downloaded += dest.stat().st_size if dest.exists() else 0
        if done.returncode in (63, -signal.SIGXFSZ) or (done.returncode == 23 and downloaded >= budget) or downloaded > budget:
            raise ToolSizeError("工具已達下載大小上限")
        if done.returncode:
            raise OSError(f"{dest.name} 下載失敗或超過大小上限（curl {done.returncode}）{mirror_error}")
        status, _, url = done.stdout.decode("ascii").partition("\n")
        if status == "200":
            _verify_tool(dest, _digest(item))
            return downloaded
        if kind in NO_REDIRECT or status not in ("301", "302", "303", "307", "308") or not _tool_url_allowed(url, hosts):
            raise OSError(f"{dest.name} 轉址不符（HTTP {status}）{mirror_error}")
        dest.unlink(missing_ok=True)
    raise OSError(f"{dest.name} 轉址過多{mirror_error}")


def tool_hash(path: Path, *, sha512: bool = False) -> tuple[str, int]:
    digest = hashlib.sha512() if sha512 else hashlib.sha256()
    with open_regular_beneath(path.parent, Path(path.name)) as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
        return digest.hexdigest(), stream.tell()


def _verify_tool(path: Path, expected: str) -> None:
    if tool_hash(path, sha512=len(expected) == 128)[0] != expected:
        raise ToolDigestError(f"工具雜湊不合：{path.name}")


def _fetch_cached(item: dict, dest: Path, files: Path, budget: int, check=lambda: None, tower_home: Path | None = None) -> int:
    """重驗下載快取或重新下載，回傳這一項占用的清單額度。"""
    import tower_unpack
    cached = files / (digest := _digest(item))
    if not cached.is_symlink() and cached.is_file():
        if (size := cached.stat().st_size) > budget:
            raise ToolSizeError("工具已達下載大小上限")
        tower_unpack.room(dest.parent, size + 2 * (os.statvfs(dest.parent).f_frsize or 4096))
        shutil.copyfile(cached, dest)
        try:
            _verify_tool(dest, digest)
            os.utime(cached)
            return size
        except OSError:
            cached.unlink(missing_ok=True)
    mirror = _tool_mirror(tower_home) if tower_home and item["kind"] in TOWER_FIRST_KINDS else None
    block = os.statvfs(dest.parent).f_frsize or 4096
    available = tower_unpack.room(dest.parent, 2 * block + 2) - 2 * block
    limit = min(budget, available // 2)  # 下載檔與快取副本同時存在
    try:
        got = _fetch_tool(item, dest, limit, check, mirror)
    except ToolSizeError as e:
        if limit < budget:
            raise OSError(errno.ENOSPC, "工具下載與快取會用掉磁碟保留空間") from e
        raise
    tower_unpack.room(files, dest.stat().st_size + 2 * block)
    shutil.copyfile(dest, staged := dest.with_suffix(".cache"))
    staged.replace(cached)
    return got


def _prune_files(files: Path) -> None:
    kept = 0
    for path in sorted((p for p in files.iterdir() if re.fullmatch("[0-9a-f]{64}|[0-9a-f]{128}", p.name)), key=lambda p: -p.stat().st_mtime):
        if (kept := kept + path.stat().st_size) > FILES_KEPT:
            path.unlink(missing_ok=True)


def _place_package(got: Path, tree: Path, item: dict, budget) -> None:
    target = tree / "gomod" / urlsplit(item["url"]).path[1:] if item["kind"] == "gomod" else tree / "npm/sha512" / item["sha512"][:2] / item["sha512"][2:4] / item["sha512"][4:]
    if target.resolve() != target or (item["kind"] == "gomod" and target.exists()):
        raise OSError(f"{item['kind']} 路徑有連結或重複的檔")
    budget.output(tree, target, 0)  # 同卷 rename，只新增目錄和目錄項
    target.parent.mkdir(parents=True, exist_ok=True)
    got.replace(target)
    target.chmod(0o644)


def _fetch_all(ordered: list[dict], work: Path, files: Path, check, tower_home: Path) -> None:
    """先下載、驗好。npm 並行前先按剩餘額度決定批量，避免多個下載各自花掉同一份額度。並行的每個下載都拿同一份 check。"""
    import tower_unpack

    budget, bulk = TOOL_BYTES, []
    for index, item in enumerate(ordered):
        dest = work / f"{index}.{item['kind']}"
        if item["kind"] == "npm":
            bulk.append((item, dest))
        else:
            budget -= _fetch_cached(item, dest, files, budget, check, tower_home)
    with ThreadPoolExecutor(8) as pool:
        while bulk:
            block = os.statvfs(work).f_frsize or 4096
            capacity = min(budget // NPM_FILE_BYTES, tower_unpack.room(work) // (2 * NPM_FILE_BYTES + 4 * block))
            count = max(1, min(8, capacity))
            batch, bulk, limit = bulk[:count], bulk[count:], min(budget, NPM_FILE_BYTES)
            budget -= sum(pool.map(lambda pair: _fetch_cached(pair[0], pair[1], files, limit, check), batch))


def _debs_over_usr(tools: Path) -> list[str]:
    """deb 解在工具目錄，不裝進主機：在私有 mount namespace 組合唯讀工具目錄，交給 bwrap 掛入任務的 /usr。"""
    if re.search(r"[:,\\]", lower := str((tools / "debs/usr").resolve())):  # overlay 選項的分隔字元
        raise OSError("工具目錄的路徑不能疊到 /usr")
    merged = tools / ".merged-usr"
    if Path(lower) != tools.resolve() / "debs/usr" or merged.is_symlink() or not merged.is_dir():
        raise OSError("deb 掛載目錄不合法")
    return ["/usr/bin/unshare", *([] if os.geteuid() == 0 else ["--map-root-user"]), "--mount", "--propagation", "private", "/bin/sh", "-c",
            '/usr/bin/mount -t overlay overlay -o "ro,lowerdir=$2:/usr" "$1" && shift 2 && exec "$@"', "sh", str(merged.resolve()), lower]


def prepare_tools(tower_home: Path, tools, check=lambda: None) -> Path:
    """回傳沙盒唯讀的工具目錄。格式錯誤丟 ValueError，準備失敗丟 OSError。check 是任務的租約檢查：失效就照它丟的例外停手，暫存照常清。"""
    import tower_unpack  # report.py 旁邊那份 tower_security.py 沒有這支；tower.py 啟動時就載入了
    items = tool_list(tools)
    if not hasattr(tarfile, "data_filter"):
        raise OSError("主機的 Python 缺少 tarfile.data_filter，無法安全解開工具包")
    root = tower_home / "tools"
    if root.is_symlink():
        raise OSError("工具目錄不合法")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = root / hashlib.sha256(json.dumps([TOOLSET_LAYOUT, items], sort_keys=True).encode()).hexdigest()[:16]
    ordered = sorted(items, key=lambda i: ORDER.index(i["kind"]))

    def before_download() -> None:
        check()
        tower_unpack.room(root)

    with (root / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            check()  # 等別張放鎖可能拖過租約
            if dest.is_symlink():
                raise OSError("工具目錄不合法")
            if dest.is_dir():
                os.utime(dest)
                return dest
            if (files := root / "files").is_symlink():
                raise OSError("工具目錄不合法")
            files.mkdir(mode=0o700, exist_ok=True)
            with tower_unpack.staging_lock(), ExitStack() as stack, tempfile.TemporaryDirectory(prefix=".new-", dir=root) as temporary:
                before_download()  # 等待其他安裝後再確認租約與空間，含快取命中
                stack.callback(_prune_files, files)
                (tree := (work := Path(temporary).resolve()) / "tree").mkdir()
                _fetch_all(ordered, work, files, before_download, tower_home)
                sites, budget = [], tower_unpack.Budget()
                for index, item in enumerate(ordered):
                    got = work / f"{index}.{item['kind']}"
                    if item["kind"] == "python":
                        tower_unpack.runtime(got, tree, "python", budget)
                        sites = list(tree.glob("python/lib/python3.*/site-packages"))
                        if len(sites) != 1 or not (tree / "python/bin").is_dir():
                            raise OSError("python 工具包不是 install_only 的格式")
                    elif item["kind"] == "wheel":
                        tower_unpack.wheel(got, sites[0], budget)
                    elif item["kind"] == "go":
                        tower_unpack.go(got, tree, budget)
                    elif item["kind"] in RUNTIMES:
                        tower_unpack.runtime(got, tree, item["kind"], budget)
                    elif item["kind"] in BULK_ITEMS:
                        _place_package(got, tree, item, budget)
                    elif item["kind"] == "chromium":
                        tower_unpack.chromium(got, tree, item["revision"], budget)
                    else:
                        check()
                        tower_unpack.deb(got, tree / "debs", budget)
                        got.unlink()
                if any(item["kind"] == "deb" for item in ordered) and (tree / "debs/usr").is_dir():
                    budget.mkdir(tree / ".merged-usr")
                    check()
                    probe = subprocess.run([*_debs_over_usr(tree), "/usr/bin/true"], capture_output=True, text=True, timeout=60)
                    if probe.returncode:
                        raise OSError(f"這台疊不上 deb 的唯讀 /usr：{probe.stderr.strip()[-200:]}")
                tree.rename(dest)
        except (tarfile.TarError, zipfile.BadZipFile, EOFError, subprocess.SubprocessError, ValueError) as e:
            raise OSError(f"工具準備失敗（{type(e).__name__}）") from e
        for old in sorted((p for p in root.iterdir() if re.fullmatch("[0-9a-f]{16}", p.name) and p.is_dir()), key=lambda p: -p.stat().st_mtime)[TOOLSETS_KEPT:]:
            shutil.rmtree(old, ignore_errors=True)
    return dest


def job_command(tower_home: Path, repo: Path, argv: list[str], extra: dict, tools: Path | None = None) -> tuple[list[str], dict]:
    """Build an OS-isolated command. Mount the task source, never the broker's state or home; tools (prepare_tools) read-only."""
    src = repo.parent
    work = src.parent
    native = is_native_workspace(work)
    if (src.name != "src" or (not native and work.parent not in (tower_home / "work", tower_home / "agent"))
            or any(p.is_symlink() for p in (repo, src, work, work.parent))):
        raise ValueError("任務工作目錄不合法")
    if native:
        if work.stat().st_uid != os.geteuid() or work.stat().st_mode & 0o022:
            raise ValueError("原生任務工作目錄權限不符")
        return native_command(native_user(), argv, {**extra, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                                                   "GIT_CONFIG_VALUE_0": str(repo)})
    if tools is not None and (sys.platform != "linux" or tools.parent != tower_home / "tools" or tools.name == ".."
                              or tools.parent.is_symlink() or tools.is_symlink() or not tools.is_dir()):
        raise ValueError("工具目錄不合法")
    src, work = src.resolve(), work.resolve()
    home, tmp = work / "job-home", work / "job-tmp"
    for path in (home, tmp):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink():
            raise ValueError("任務暫存目錄不合法")
    system = ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/opt/homebrew"]
    if sys.platform == "darwin":
        system.extend(["/System/Library", "/System/Applications", "/Applications", "/Library/Developer"])
        if Path("/Library/Developer/CommandLineTools/usr/bin/git").is_file():
            extra = {"DEVELOPER_DIR": "/Library/Developer/CommandLineTools", **extra}
    if any(tower_home.resolve().is_relative_to(Path(path).resolve()) for path in system):
        raise ValueError("Tower 憑證目錄不可放在要給任務讀取的工具目錄")
    npm = tools is not None and (tools / "npm").is_dir()
    env = {"PATH": SYSTEM_PATH, "LANG": "C", **(NPM_ENV if npm else {}),
           **(CHROMIUM_ENV if tools is not None and (tools / "chromium").is_dir() else {}), **extra,
           "HOME": str(home), "TMPDIR": str(tmp), "XDG_CONFIG_HOME": str(home / ".config"), "GIT_CONFIG_NOSYSTEM": "1"}
    if tools is not None and (bins := [f"{TOOLS_MOUNT}/{kind}/bin" for kind in RUNTIMES if (tools / kind / "bin").is_dir()]):
        env["PATH"] = ":".join([*bins, env["PATH"]])
    # Only the inner process sees task-specified loader/shell variables.
    command = ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()),
               *(["/bin/sh", "-c", NPM_SETUP, "sh"] if npm else []), *argv]
    outer = {"PATH": "/usr/bin:/bin"}
    if sys.platform == "linux" and os.access("/usr/bin/bwrap", os.X_OK):
        flags = ["/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
                 "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        over = _debs_over_usr(tools) if tools is not None and (tools / ".merged-usr").is_dir() else []
        for name in (*system, "/etc/ld.so.cache", "/etc/alternatives", "/etc/passwd", "/etc/group"):
            path = Path(name)
            if name == "/usr" and tools is not None and over:
                flags += ["--ro-bind", str((tools / ".merged-usr").resolve()), name]
            elif path.is_symlink():
                flags += ["--symlink", os.readlink(path), name]
            elif path.exists():
                flags += ["--ro-bind", name, name]
        # 斷網沙盒只有 127.0.0.1：給固定內容的 hosts，localhost 才解得到；不掛主機那份（有 runner 的主機名稱）
        hosts = work / "job-hosts"
        if hosts.is_symlink():
            raise ValueError("任務暫存目錄不合法")
        hosts.write_text("127.0.0.1 localhost\n")
        flags += ["--ro-bind", str(hosts), "/etc/hosts"]
        for path in (src, home, tmp):
            flags += ["--bind", str(path), str(path)]
        if tools is not None:
            flags += ["--ro-bind", str(tools.resolve()), TOOLS_MOUNT]
        return [*over, *flags, "--chdir", str(repo.resolve()), "--", *command], outer
    if sys.platform == "darwin" and os.access("/usr/bin/sandbox-exec", os.X_OK):
        # Allow-listed filesystem and default-deny IPC. XPC/launch services outside the
        # sandbox must not run task code on its behalf using the broker's identity.
        reads = " ".join(f"(subpath {json.dumps(p)})" for p in system)
        writable = " ".join(f"(subpath {json.dumps(str(p))})" for p in (src, home, tmp))
        profile = ('(version 1)(deny default)(import "dyld-support.sb")(allow process-exec process-fork)(allow file-read-metadata)'
                   f"(allow file-read* file-map-executable {reads} {writable})"
                   f"(allow file-write* {writable} (literal \"/dev/null\"))"
                   '(allow file-read* (literal "/dev/null") (literal "/dev/urandom") (literal "/dev/random"))'
                   '(allow sysctl-read (sysctl-name-prefix "hw.") (sysctl-name "kern.argmax" "kern.osrelease" "kern.osversion"))')
        return ["/usr/bin/sandbox-exec", "-p", profile, *command], outer
    raise OSError("這台沒有可用的任務隔離工具（Linux bubblewrap、macOS sandbox-exec）")
