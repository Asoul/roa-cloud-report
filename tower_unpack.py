"""解開快照和工具包、打包程式改動，管一張票的大小、檔數、路徑和磁碟上限。從 tower.py、tower_security.py 拆出來（檔案行數上限），不單獨執行。
要和它們放同一個目錄，tower.py 啟動時載入。上限都是我們加的，不是 Asoul 說的：避免一包就把 VM 的磁碟塞滿，連狀態和收尾都寫不進去。"""
from __future__ import annotations

import errno, fcntl, io, os, pwd, re, shutil, stat, subprocess, sys, tarfile, zipfile
from contextlib import contextmanager
from functools import partial
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import cast

UNPACK_BYTES, UNPACK_FILES, PATH_BYTES = 4 << 30, 200_000, 1024  # 一張票的快照合計一份額度，工具清單另一份
DISK_FREE = 1 << 30  # 磁碟剩不到這麼多就不開工，做到一半也停
LOG_BYTES = 1 << 30  # 任務的 log 在磁碟上最多這麼大（交回的只有尾端）


class UnpackLimit(tarfile.TarError):
    """解開後超過上限。"""


def copy_member(src, out, size: int) -> None:
    while size > 0:
        chunk = src.read(min(size, 1 << 20))
        if not chunk:
            raise tarfile.ReadError("封存內容長度不符")
        room(Path(out.name).parent, len(chunk))
        out.write(chunk)
        size -= len(chunk)


class Archive(tarfile.TarFile):
    """Keep the byte budget on the actual write path, including sparse files."""

    def makefile(self, member, targetpath):
        self.fileobj.seek(member.offset_data)
        with open(targetpath, "wb") as out:
            if member.sparse is None:
                copy_member(self.fileobj, out, member.size)
            else:
                for offset, length in member.sparse:
                    out.seek(offset)
                    copy_member(self.fileobj, out, length)
                out.truncate(member.size)

    def makelink(self, tarinfo, targetpath):
        # Older tarfile versions silently copy file contents when link creation fails.
        if tarinfo.islnk() and os.path.abspath(tarinfo._link_target) == os.path.abspath(targetpath):
            raise tarfile.TarError("硬連結不能指向自己")
        if os.path.lexists(targetpath):
            os.unlink(targetpath)
        if tarinfo.issym():
            os.symlink(tarinfo.linkname, targetpath)
        else:
            os.link(tarinfo._link_target, targetpath)

    def makelink_with_filter(self, tarinfo, targetpath, filter_function, extraction_root):
        self.makelink(tarinfo, targetpath)


class Budget:
    """tarfile 解一個項目前、zip 開始解之前先扣，扣不夠就停，還沒寫的不寫。"""

    def __init__(self) -> None:
        self.bytes, self.files, self.objects = UNPACK_BYTES, UNPACK_FILES, UNPACK_FILES

    def take(self, name: str, size: int) -> None:
        if size < 0:
            raise UnpackLimit("封存內容長度不符")
        self.bytes, self.files = self.bytes - size, self.files - 1
        if self.bytes < 0 or self.files < 0:
            raise UnpackLimit(f"解開後超過 {UNPACK_BYTES >> 30} GiB 或 {UNPACK_FILES} 個檔")
        if len(name.encode(errors="surrogateescape")) > PATH_BYTES:
            raise UnpackLimit(f"路徑超過 {PATH_BYTES} bytes")

    def output(self, root: Path, target: Path, size: int, *, directory: bool = False) -> None:
        """Charge missing parent directories and the member before mkdir or extraction."""
        if ".." in target.relative_to(root).parts:
            raise UnpackLimit("封存路徑含 ..")
        missing = 0 if directory and target.is_dir() else 1
        parent = target.parent
        while parent.is_relative_to(root) and parent != root and not parent.is_dir():
            missing += 1
            parent = parent.parent
        if missing > self.objects:
            raise UnpackLimit(f"解開後超過 {UNPACK_FILES} 個檔案與目錄")
        self.objects -= missing
        block = os.statvfs(root).f_frsize or 4096
        room(root, ((size + block - 1) // block + missing) * block)

    def mkdir(self, path: Path) -> None:
        parent = path.parent
        while not parent.is_dir():
            parent = parent.parent
        self.output(parent, path, 0, directory=True)
        path.mkdir(parents=True, exist_ok=True)

    def tar_size(self, member: tarfile.TarInfo) -> None:
        self.take(member.name, member.size)
        end = 0
        # CPython decodes GNU sparse maps into a list of (offset, length) pairs.
        extents = cast("list[tuple[int, int]] | None", member.sparse)
        for offset, length in extents or ():
            if offset < 0 or length < 0 or offset + length > member.size or (length and offset < end):
                raise UnpackLimit("tar sparse 範圍超出檔案")
            if length:
                end = offset + length

    def tar(self, member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
        self.tar_size(member)
        filtered = tarfile.data_filter(member, path)
        if filtered is not None:
            self.output(Path(path), Path(path) / filtered.name, filtered.size, directory=filtered.isdir())
        return filtered

    def zip(self, path: Path) -> Budget:
        with zipfile.ZipFile(path) as pack:  # 解的時候最多只讀出這裡寫的大小
            for info in pack.infolist():
                self.take(info.filename, info.file_size)
        return self


def out_of_space(error: Exception) -> bool:
    return isinstance(error, OSError) and error.errno == errno.ENOSPC


@contextmanager
def staging_lock():
    """Serialize preparation across installations of the same runner account."""
    fd = os.open(pwd.getpwuid(os.geteuid()).pw_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def room(path: Path, required: int = 0) -> int:
    free = shutil.disk_usage(path).free
    if free < DISK_FREE + required:
        raise OSError(errno.ENOSPC, f"磁碟只剩 {free >> 20} MiB，寫入後不足 {DISK_FREE >> 20} MiB")
    return free - DISK_FREE


def limited_download(argv: list[str], limit: int) -> list[str]:
    # Older curl cannot enforce --max-filesize for an unknown Content-Length.
    # Set the kernel limit in the child, including when the runner has worker threads.
    setup = """import os, resource, sys
soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
cap = int(sys.argv[1])
resource.setrlimit(resource.RLIMIT_FSIZE, (cap if soft == resource.RLIM_INFINITY else min(cap, soft), hard))
os.execvp(sys.argv[2], sys.argv[2:])
"""
    return [sys.executable, "-IS", "-c", setup, str(limit), *argv]


def overflow(work: Path, log: Path) -> str:
    """任務跑的時候定時看：log 太大或磁碟快滿就回原因，由 tower.py 停掉任務。"""
    if log.stat().st_size > LOG_BYTES:
        return f"log 超過 {LOG_BYTES >> 20} MiB"
    try:
        room(work)
    except OSError as e:
        return e.strerror if e.errno == errno.ENOSPC and e.strerror else str(e)
    return ""


def snapshot(archive: Path, dest: Path, budget: Budget, refused: type[Exception]) -> None:
    """解一份快照。不安全、損毀或超過上限丟 refused，磁碟寫不進去丟 OSError。"""
    try:
        budget.mkdir(dest)
        with Archive.open(archive, "r:*") as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(dest, filter=budget.tar)
                return
            def checked_members():
                for member in tar:
                    budget.tar_size(member)
                    target = dest / member.name
                    if (not target.resolve().is_relative_to(dest.resolve()) or member.islnk() or member.isdev() or
                            member.issym() and (os.path.isabs(member.linkname) or ".." in Path(member.linkname).parts)):
                        raise tarfile.TarError(f"不安全的路徑：{member.name}")
                    budget.output(dest, target, member.size, directory=member.isdir())
                    yield member

            tar.extractall(dest, members=checked_members())
    except tarfile.TarError as e:
        raise refused(f"快照不安全、損毀或太大：{e}") from e


def pack_code(tower, cur: dict, max_files: int, *, readonly_index: bool) -> tuple[bytes, dict, tuple[int, list[str]]]:
    """收 tower-head 之後的改動與選填 PNG。自動交回在沙盒裡另建索引，不碰 .git/index，也不讓 runner 複製任務放的連結。"""
    repo = Path(cur["repo"])
    index = Path(cur["dir"]).resolve() / "job-tmp" / f"handoff-{os.getpid()}.index" if readonly_index else None
    git = partial(tower.git, repo, index=index)
    try:
        if index is not None:
            index.unlink(missing_ok=True)
            git("read-tree", "tower-head")
        git("add", "-A")
        shots = tower.security.artifact_names(repo, cur.get("artifacts") or [], max_files, suffix=".png")
        if shots:
            git("reset", "-q", "tower-head", "--", *(f":(literal){p.as_posix()}" for p in shots))
        limit = tower.MAX_BUILD_CONTENT if shots else tower.MAX_PAYLOAD
        payload = git("diff", "--cached", "--binary", "tower-head", limit=limit).stdout
        changed: tuple[int, list[str]] = (0, [])
        if readonly_index:
            names = git("diff", "--cached", "--name-status", "tower-head", limit=limit).stdout
            with io.BytesIO(names) as lines:
                changed = names.count(b"\n"), [line.rstrip(b"\n").decode(errors="replace") for line in islice(lines, 40)]
        extra = {}
        if shots:
            payload, extra = tower.security.pack_named_artifacts(repo, shots, payload, tower.MAX_BUILD_CONTENT, tower.MAX_PAYLOAD)
        return payload, extra, changed
    finally:
        if index is not None:
            index.unlink(missing_ok=True)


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
        link = member.linkname
        if member.islnk():
            link = _in_usr(link)
            source = root / link
            if (not link or source.is_symlink() or not source.resolve(strict=True).is_relative_to(root.resolve() / "usr")
                    or not source.is_file()):
                raise tarfile.TarError("deb 硬連結來源不是工具目錄內的一般檔案")
            link = source.resolve(strict=True).relative_to(root.resolve()).as_posix()
        if name == "usr" and not member.isdir():
            raise tarfile.TarError("deb 的 usr 必須是目錄")
        filtered = tarfile.tar_filter(member.replace(name=name, linkname=link, deep=False), dest)
        budget.tar_size(filtered)
        budget.output(root, root / name, member.size, directory=member.isdir())
        return filtered

    budget.mkdir(root)
    with subprocess.Popen(["/usr/bin/dpkg-deb", "--fsys-tarfile", str(path)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdout
        with Archive.open(fileobj=proc.stdout, mode="r|") as tar:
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


def _unzip(pack: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path, executable, budget: Budget, root: Path, mode: str = "xb") -> None:
    budget.output(root, target, info.file_size)
    target.parent.mkdir(parents=True, exist_ok=True)
    with pack.open(info) as src, target.open(mode) as out:
        copy_member(src, out, info.file_size)
    target.chmod(0o755 if executable else 0o644)


def wheel(path: Path, site: Path, budget: Budget | None = None) -> None:
    """wheel 是 zip：照 wheel 格式解到 site-packages（.data 只收 purelib、platlib），不執行任何套件的程式。"""
    budget = (budget or Budget()).zip(path)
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
            _unzip(wheel, info, target, (info.external_attr >> 16) & 0o111, budget, site, "wb")


GO_TOOLCHAIN = re.compile(r"golang\.org/toolchain@v0\.0\.1-go[0-9a-z.]+\.linux-amd64/", re.ASCII)


def go(path: Path, tree: Path, budget: Budget | None = None) -> None:
    """將 Go 工具鏈模組 zip 解到全新的 go 目錄，還原 bin/、pkg/tool/ 的執行權限。"""
    budget = (budget or Budget()).zip(path)
    with zipfile.ZipFile(path) as pack:
        names = pack.namelist()
        prefix = "/".join(names[0].split("/", 2)[:2]) + "/" if names else ""
        if not GO_TOOLCHAIN.fullmatch(prefix) or f"{prefix}bin/go" not in names:
            raise OSError("go 工具包不是 proxy.golang.org 的工具鏈模組")
        budget.output(tree, tree / "go", 0, directory=True)
        (tree / "go").mkdir()
        for info in pack.infolist():
            rest = info.filename[len(prefix):]
            parts = Path(rest).parts
            if not info.filename.startswith(prefix) or "\\" in rest or rest.startswith("/") or ".." in parts:
                raise OSError("go 工具包有不安全的路徑")
            if not info.is_dir() and parts:
                _unzip(pack, info, tree.joinpath("go", *parts), parts[0] == "bin" or parts[:2] == ("pkg", "tool"), budget, tree)


def runtime(path: Path, tree: Path, kind: str, budget: Budget) -> None:
    """在私用目錄解開 runtime，只將已核對的單一頂層目錄移入工具清單。"""
    stage = tree / f".{kind}"
    budget.mkdir(stage)
    def keep(member, dest):
        parts = PurePosixPath(member.name).parts
        if kind == "python" and parts and parts[0] != "python":
            raise OSError(f"python 工具包的頂層項目不符：{parts[0][:80]!r}")
        return budget.tar(member, dest)

    with Archive.open(path) as tar:
        tar.extractall(stage, filter=keep)
    tops = list(stage.iterdir())
    if (len(tops) != 1 or tops[0].is_symlink() or not tops[0].is_dir() or
            (tops[0].name != "python" if kind == "python" else not (tops[0] / "bin" / kind).is_file())):
        raise OSError(f"{kind} 工具包不是官方 tar.gz 的格式")
    tops[0].rename(tree / kind)
    stage.rmdir()


def chromium(path: Path, tree: Path, revision: str, budget: Budget | None = None) -> None:
    """Chrome for Testing 的 headless shell zip：只收那一個頂層資料夾，照 Playwright 的瀏覽器目錄放（chromium_headless_shell-<revision>）。"""
    root, home = tree / "chromium", tree / "chromium" / f"chromium_headless_shell-{revision}"
    if root.is_symlink() or root.exists():
        raise OSError("chromium 路徑有連結或重複的檔")
    budget = (budget or Budget()).zip(path)
    with zipfile.ZipFile(path) as pack:
        if f"{CHROMIUM_TOP}/chrome-headless-shell" not in pack.namelist():
            raise OSError("chromium 工具包沒有 chrome-headless-shell")
        for info in pack.infolist():
            parts, mode = Path(info.filename).parts, info.external_attr >> 16
            if info.filename.startswith("/") or "\\" in info.filename or ".." in parts or parts[:1] != (CHROMIUM_TOP,) or stat.S_ISLNK(mode):
                raise OSError("chromium 工具包有不安全的路徑")
            if not info.is_dir():
                _unzip(pack, info, home.joinpath(*parts), mode & 0o111, budget, tree)
    budget.output(tree, home / "INSTALLATION_COMPLETE", 0)
    (home / "INSTALLATION_COMPLETE").touch()  # Playwright 認這個檔才當裝好了
    budget.output(tree, root / "fonts.conf", len(FONTS_CONF.encode()))
    (root / "fonts.conf").write_text(FONTS_CONF)
