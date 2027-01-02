"""解開快照和工具包、核對交件回答，管理一張票的大小、檔數、路徑和磁碟上限。從 tower.py、tower_security.py 拆出來（檔案行數上限），不單獨執行。
要和它們放同一個目錄，tower.py 啟動時載入。上限都是我們加的，不是 Asoul 說的：避免一包就把 VM 的磁碟塞滿，連狀態和收尾都寫不進去。"""
from __future__ import annotations

import errno, fcntl, hashlib, json, os, re, shutil, stat, subprocess, tarfile, tempfile, time, zipfile
from contextlib import suppress
from pathlib import Path, PurePosixPath

UNPACK_BYTES, UNPACK_FILES, PATH_BYTES = 4 << 30, 200_000, 1024  # 一張票的快照合計一份額度，工具清單另一份
DISK_FREE = 1 << 30  # 磁碟剩不到這麼多就不開工，做到一半也停
LOG_BYTES = 1 << 30  # 任務的 log 在磁碟上最多這麼大（交回的只有尾端）


class UnpackLimit(tarfile.TarError):
    """解開後超過上限。"""


class Budget:
    """tarfile 解一個項目前、zip 開始解之前先扣，扣不夠就停，還沒寫的不寫。"""

    def __init__(self) -> None:
        self.bytes, self.files = UNPACK_BYTES, UNPACK_FILES

    def take(self, name: str, size: int) -> None:
        self.bytes, self.files = self.bytes - size, self.files - 1
        if self.bytes < 0 or self.files < 0:
            raise UnpackLimit(f"解開後超過 {UNPACK_BYTES >> 30} GiB 或 {UNPACK_FILES} 個檔")
        if len(name.encode(errors="surrogateescape")) > PATH_BYTES:
            raise UnpackLimit(f"路徑超過 {PATH_BYTES} bytes")

    def tar(self, member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
        self.take(member.name, member.size)
        return tarfile.data_filter(member, path)

    def zip(self, path: Path) -> None:
        with zipfile.ZipFile(path) as pack:  # 解的時候最多只讀出這裡寫的大小
            for info in pack.infolist():
                self.take(info.filename, info.file_size)


def out_of_space(error: Exception) -> bool:
    return isinstance(error, OSError) and error.errno == errno.ENOSPC


def room(path: Path) -> None:
    if (free := shutil.disk_usage(path).free) < DISK_FREE:
        raise OSError(errno.ENOSPC, f"磁碟只剩 {free >> 20} MiB，不到 {DISK_FREE >> 20} MiB")


def overflow(work: Path, log: Path) -> str:
    """任務跑的時候定時看：log 太大或磁碟快滿就回原因，由 tower.py 停掉任務。"""
    if log.stat().st_size > LOG_BYTES:
        return f"log 超過 {LOG_BYTES >> 20} MiB"
    try:
        room(work)
    except OSError as e:
        return e.strerror if e.errno == errno.ENOSPC and e.strerror else str(e)
    return ""


ANSWER_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float)}


def answer_problem(answer, schema: dict) -> str | None:
    """送出前按 Mini check_answer 支援的 schema 欄位核對，回報第一個錯誤的位置。"""
    if not isinstance(answer, dict):
        return "answer.json 要是一個 JSON 物件"
    return _answer_problem(answer, schema, "answer.json")


def _answer_problem(value, schema: dict, where: str) -> str | None:
    kind = schema.get("type")
    if kind in ANSWER_TYPES and (not isinstance(value, ANSWER_TYPES[kind])
                                 or (kind in ("integer", "number") and isinstance(value, bool))):
        return f"{where} 要是 {kind}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{where} 要是 {schema['enum']} 之一"
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        for key in schema.get("required") or []:
            if key not in value:
                return f"{where} 少了 {key}"
        for key, item in value.items():
            if key in props:
                if wrong := _answer_problem(item, props[key], f"{where}.{key}"):
                    return wrong
            elif schema.get("additionalProperties") is False:
                return f"{where} 多了 {key}"
    if isinstance(value, list) and isinstance(items := schema.get("items"), dict):
        for index, item in enumerate(value):
            if wrong := _answer_problem(item, items, f"{where}[{index}]"):
                return wrong
    return None


def write_private(home: Path, path: Path, text: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as fh:
        tmp = Path(fh.name)
        try:
            fh.write(text)
            fh.flush()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def signed_by_mini(home: Path, openssl: str, public_key: str, message: bytes, sig: bytes) -> bool:
    """MINI_SIGNING_KEY 對 message 的 Ed25519 簽章對不對；本機 openssl 壞了丟 OSError（不能當成簽章不對）。"""
    with tempfile.TemporaryDirectory(dir=home) as tmp:
        Path(tmp, "key.pem").write_text(public_key)
        Path(tmp, "msg").write_bytes(message)
        Path(tmp, "sig").write_bytes(sig)
        done = subprocess.run([openssl, "pkeyutl", "-verify", "-pubin", "-inkey", "key.pem", "-rawin", "-in", "msg", "-sigfile", "sig"],
                              cwd=tmp, capture_output=True, timeout=30)
    if done.returncode and b"Signature Verification Failure" not in done.stdout:
        raise OSError("openssl 無法驗簽（需 OpenSSL 3+）：" + done.stderr.decode(errors="replace")[:200])
    return not done.returncode


def snapshot_recipient(home: Path, path: Path, recipient_pattern: re.Pattern[str]) -> str:
    """這台的快照公鑰（X25519）；第一次用時加鎖產生私鑰（600），避免 run 與背景 loop 同時覆寫。"""
    if not path.exists():
        home.mkdir(parents=True, exist_ok=True)
        with (home / "snapshot.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not path.exists():
                done = subprocess.run(["age-keygen", "-pq=false"], capture_output=True, text=True, timeout=30)
                if done.returncode:  # 舊版 age（如 Linux apt 1.1）沒有 -pq 參數，本來就只產 X25519
                    done = subprocess.run(["age-keygen"], capture_output=True, text=True, timeout=30)
                if done.returncode:
                    raise OSError(f"age-keygen 失敗：{done.stderr!s:.200}")
                write_private(home, path, done.stdout)
    done = subprocess.run(["age-keygen", "-y", str(path)], capture_output=True, text=True, timeout=30)
    recipient = done.stdout.strip()
    if done.returncode or not recipient_pattern.match(recipient):
        raise OSError(f"讀不出快照公鑰：{done.stderr!s:.200}")
    return recipient


def snapshot(archive: Path, dest: Path, budget: Budget, refused: type[Exception]) -> None:
    """解一份快照。不安全、損毀或超過上限丟 refused，磁碟寫不進去丟 OSError。"""
    dest.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:*") as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(dest, filter=budget.tar)
                return
            for member in tar:  # Python 3.11 以前沒有 filter：自己擋絕對路徑、..、連結、裝置
                budget.take(member.name, member.size)
                target = (dest / member.name).resolve()
                if not target.is_relative_to(dest.resolve()) or member.islnk() or member.isdev() or (
                        member.issym() and (os.path.isabs(member.linkname) or ".." in Path(member.linkname).parts)):
                    raise tarfile.TarError(f"不安全的路徑：{member.name}")
            tar.extractall(dest)
    except tarfile.TarError as e:
        raise refused(f"快照不安全、損毀或太大：{e}") from e


def _in_usr(name: str) -> str:
    """deb 裡的路徑換成 usr/ 底下的（/bin、/lib 這類在 Ubuntu 是連到 /usr 的連結）；/etc、/var 沙盒看不到，回空字串不解。"""
    parts = PurePosixPath(name).parts
    parts = ("usr", *parts) if parts[:1] in (("bin",), ("sbin",), ("lib",), ("lib64",)) else parts
    return "/".join(parts) if parts[:1] == ("usr",) and ".." not in parts else ""


def deb(path: Path, root: Path, budget: Budget) -> None:
    """只取出檔案放到 root/usr，不跑套件的安裝程式，不碰主機。"""
    def keep(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
        if not (name := _in_usr(member.name)) or member.isdev():
            return None
        budget.take(name, member.size)
        return tarfile.tar_filter(member.replace(name=name, linkname=_in_usr(member.linkname) if member.islnk() else member.linkname, deep=False), dest)

    root.mkdir(exist_ok=True)
    with subprocess.Popen(["/usr/bin/dpkg-deb", "--fsys-tarfile", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdout
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            tar.extractall(root, filter=keep)
        while proc.stdout.read(1 << 16):  # 結尾的補零讀完，dpkg-deb 才會正常結束
            pass
    if proc.returncode:
        raise OSError(f"dpkg-deb 解不開 {path.name}（結束碼 {proc.returncode}）")


FONT_CACHE = "/tmp/fontconfig"  # shared-tmp: ok bwrap 每次新開的 tmpfs
CHROMIUM_TOP = "chrome-headless-shell-linux64"


# 沙盒看不到 /etc/fonts，自己寫：別名、沒寫字族時用黑體、不用點陣中文
FONTS_CONF = (
    f'<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "fonts.dtd">\n<fontconfig>\n<dir>/usr/share/fonts</dir><cachedir>{FONT_CACHE}</cachedir>\n'
    '<match target="pattern">' + "".join(f'<test qual="all" name="family" compare="not_eq"><string>{f}</string></test>' for f in ("sans-serif", "serif", "monospace"))
    + '<edit name="family" mode="append_last"><string>sans-serif</string></edit></match>\n'
    + "".join(f"<alias><family>{name}</family><prefer>{''.join(f'<family>{font}</family>' for font in fonts)}</prefer></alias>\n" for name, fonts in (
        ("sans-serif", ("Liberation Sans", "Noto Sans CJK TC", "WenQuanYi Zen Hei")), ("system-ui", ("Liberation Sans", "Noto Sans CJK TC", "WenQuanYi Zen Hei")),
        ("serif", ("Liberation Serif", "Noto Serif CJK TC")), ("monospace", ("Liberation Mono", "Noto Sans Mono CJK TC"))))
    + '<match target="font"><edit name="embeddedbitmap" mode="assign"><bool>false</bool></edit><edit name="antialias" mode="assign"><bool>true</bool></edit>'
    '<edit name="hintstyle" mode="assign"><const>hintslight</const></edit></match>\n</fontconfig>\n'
)


def _unzip(pack: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path, executable, mode: str = "xb") -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with pack.open(info) as src, target.open(mode) as out:
        shutil.copyfileobj(src, out)
    target.chmod(0o755 if executable else 0o644)


def wheel(path: Path, site: Path) -> None:
    """wheel 是 zip：照 wheel 格式解到 site-packages（.data 只收 purelib、platlib），不執行任何套件的程式。"""
    with zipfile.ZipFile(path) as wheel:
        for info in wheel.infolist():
            parts = Path(info.filename).parts
            if info.filename.startswith("/") or "\\" in info.filename or ".." in parts:
                raise OSError(f"wheel 有不安全的路徑：{path.name}")
            if parts and parts[0].endswith(".data"):
                if len(parts) < 3 or parts[1] not in ("purelib", "platlib"):
                    continue
                parts = parts[2:]
            if info.is_dir() or not parts:
                continue
            if (target := site.joinpath(*parts)).resolve() != target:
                raise OSError(f"wheel 有不安全的路徑：{path.name}")
            _unzip(wheel, info, target, (info.external_attr >> 16) & 0o111, "wb")


GO_TOOLCHAIN = re.compile(r"golang\.org/toolchain@v0\.0\.1-go[0-9a-z.]+\.linux-amd64/", re.ASCII)


def go(path: Path, tree: Path) -> None:
    """將 Go 工具鏈模組 zip 解到全新的 go 目錄，還原 bin/、pkg/tool/ 的執行權限。"""
    with zipfile.ZipFile(path) as pack:
        names = pack.namelist()
        prefix = "/".join(names[0].split("/", 2)[:2]) + "/" if names else ""
        if not GO_TOOLCHAIN.fullmatch(prefix) or f"{prefix}bin/go" not in names:
            raise OSError("go 工具包不是 proxy.golang.org 的工具鏈模組")
        (tree / "go").mkdir()
        for info in pack.infolist():
            rest = info.filename[len(prefix):]
            parts = Path(rest).parts
            if not info.filename.startswith(prefix) or "\\" in rest or rest.startswith("/") or ".." in parts:
                raise OSError("go 工具包有不安全的路徑")
            if not info.is_dir() and parts:
                _unzip(pack, info, tree.joinpath("go", *parts), parts[0] == "bin" or parts[:2] == ("pkg", "tool"))


def runtime(path: Path, tree: Path, kind: str, budget: Budget) -> None:
    """node 的官方 tar.gz：只有一個頂層資料夾、裡面有 bin/<kind>，解開後改名成 <kind>。"""
    (stage := tree / f".{kind}").mkdir()
    with tarfile.open(path) as tar:
        tar.extractall(stage, filter=budget.tar)
    tops = list(stage.iterdir())
    if len(tops) != 1 or tops[0].is_symlink() or not (tops[0] / "bin" / kind).is_file():
        raise OSError(f"{kind} 工具包不是官方 tar.gz 的格式")
    tops[0].rename(tree / kind)
    stage.rmdir()


def chromium(path: Path, tree: Path, revision: str) -> None:
    """Chrome for Testing 的 headless shell zip：只收那一個頂層資料夾，照 Playwright 的瀏覽器目錄放（chromium_headless_shell-<revision>）。"""
    root, home = tree / "chromium", tree / "chromium" / f"chromium_headless_shell-{revision}"
    if root.is_symlink() or root.exists():
        raise OSError("chromium 路徑有連結或重複的檔")
    with zipfile.ZipFile(path) as pack:
        if f"{CHROMIUM_TOP}/chrome-headless-shell" not in pack.namelist():
            raise OSError("chromium 工具包沒有 chrome-headless-shell")
        for info in pack.infolist():
            parts, mode = Path(info.filename).parts, info.external_attr >> 16
            if info.filename.startswith("/") or "\\" in info.filename or ".." in parts or parts[:1] != (CHROMIUM_TOP,) or stat.S_ISLNK(mode):
                raise OSError("chromium 工具包有不安全的路徑")
            if not info.is_dir():
                _unzip(pack, info, home.joinpath(*parts), mode & 0o111)
    (home / "INSTALLATION_COMPLETE").touch()  # Playwright 認這個檔才當裝好了
    (root / "fonts.conf").write_text(FONTS_CONF)


IDLE_MIN, IDLE_MAX = 300.0, 600.0


class IdleWatch:
    """無進度偵測：out_log 大小與 work 目錄檔案寫入都靜默超過 idle_s 秒時回傳原因字串。"""

    def __init__(self, work: Path, out_log: Path, timeout: float, explicit=None):
        self.work, self.out_log = work, out_log
        if isinstance(explicit, (int, float)) and not isinstance(explicit, bool) and explicit >= 0:
            self.idle = min(float(timeout), float(explicit)) if explicit > 0 else 0.0
        elif timeout <= IDLE_MIN:
            self.idle = 0.0
        else:
            self.idle = min(float(timeout), min(IDLE_MAX, max(IDLE_MIN, round(float(timeout) / 3.0))))
        self.size = -1
        self.active_at = time.monotonic()

    def _recent_write(self, since: float) -> float | None:
        stack = [str(self.work)]
        out_name = str(self.out_log)
        while stack:
            try:
                with os.scandir(stack.pop()) as entries:
                    for entry in entries:
                        if entry.name in (".git", "node_modules") or entry.path == out_name:
                            continue
                        with suppress(OSError):
                            info = entry.stat(follow_symlinks=False)
                            if info.st_mtime > since:
                                return info.st_mtime
                            if stat.S_ISDIR(info.st_mode):
                                stack.append(entry.path)
            except OSError:
                continue
        return None

    def check(self) -> str:
        if self.idle <= 0:
            return ""
        now = time.monotonic()
        try:
            size = self.out_log.stat().st_size
        except OSError:
            size = 0
        if size != self.size:
            self.size, self.active_at = size, now
            return ""
        if now - self.active_at < self.idle:
            return ""
        wrote = self._recent_write(time.time() - self.idle)
        if wrote is not None:
            self.active_at = max(self.active_at, now - max(0.0, time.time() - wrote))
            return ""
        return f"無進度超過 {self.idle:g} 秒"


def upload_result_parts(payload: bytes, size: int, *, seal, put, check_lease, refused: type[Exception]) -> dict:
    """Seal once per part and retry with the same ciphertext while the lease is held."""
    pieces = []
    for index, offset in enumerate(range(0, len(payload), size)):
        check_lease()
        chunk = payload[offset:offset + size]
        encrypted = seal(chunk)
        digest = hashlib.sha256(encrypted).hexdigest()
        for wait in (0, 2, 5):
            time.sleep(wait)
            check_lease()
            status, receipt = 0, {}
            with suppress(OSError, subprocess.SubprocessError, ValueError):
                status, response = put(index, encrypted)
                if status in (200, 201):
                    receipt = json.loads(response)
            if status in (200, 201) and isinstance(receipt, dict) and receipt.get("sha256") == digest:
                break
            if 400 <= status < 500:
                raise refused(f"成果第 {index + 1} 段上傳失敗：HTTP {status}")
        else:
            raise OSError(f"成果第 {index + 1} 段無法確認收件")
        pieces.append({"bytes": len(chunk), "cipher_sha256": digest})
    return {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(), "parts": pieces}
