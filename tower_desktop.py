"""一次性雲端 Mac 替任務帳號開自己的桌面（body.desktop），做完登出；從 tower_agent.py 拆出來（檔案行數上限），不單獨執行。
和 tower.py 放同一個目錄，由 tower_agent.py 的 desktop_module() 載入。T 是 tower.py 模組。"""
from __future__ import annotations

import ctypes
import ctypes.util
import errno
import hashlib
import json
import os
import plistlib
import re
import secrets
import select
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any, ContextManager, Literal, overload

T: Any = None  # 載入這支的 tower.py 模組
SHARING = "com.apple.screensharing"
SHARING_PLIST = f"/System/Library/LaunchDaemons/{SHARING}.plist"
SHARING_PORT = 5900
DESKTOP_SECONDS = 90
SEEN = ("DidSeeCloudSetup", "DidSeePrivacy", "DidSeeSiriSetup", "DidSeeAppearanceSetup", "DidSeeAccessibility", "DidSeeScreenTime",
        "DidSeeTouchIDSetup", "DidSeeIntelligence", "DidSeeTermsOfAddress", "DidSeeLockdownMode", "DidSeeAvatarSetup")  # 設定輔助程式不要跳出來


SCREEN_SIZE = (1920, 1080)


class _Size(ctypes.Structure):
    _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]


def screen() -> None:
    """在 runner 的 session 掛一個 SCREEN_SIZE 的虛擬螢幕，原本的螢幕鏡像它；stdin 關了就結束，螢幕跟著消失。
    螢幕共享另開的 session 照抄主控台的螢幕，一次性 Mac 的主控台只有 1280×800，放不下測試要的視窗。"""
    cg, objc = (ctypes.CDLL(ctypes.util.find_library(name)) for name in ("CoreGraphics", "objc"))
    ctypes.CDLL(ctypes.util.find_library("Foundation"))
    objc.objc_getClass.restype = objc.sel_registerName.restype = ctypes.c_void_p
    u32, ptr, width, height = ctypes.c_uint32, ctypes.c_void_p, *SCREEN_SIZE

    def send(target, name: str, *args, returns: Any = ptr):
        """args 是 (ctypes 型別, 值)。"""
        call = ctypes.CFUNCTYPE(returns, ptr, ptr, *(kind for kind, _ in args))(("objc_msgSend", objc))
        return call(target, objc.sel_registerName(name.encode()), *(value for _, value in args))

    def new(name: str):
        return send(objc.objc_getClass(name.encode()), "new")
    about = new("CGVirtualDisplayDescriptor")
    send(about, "setQueue:", (ptr, ctypes.addressof(ctypes.c_char.in_dll(ctypes.CDLL(None), "_dispatch_main_q"))), returns=None)
    for key, value in (("MaxPixelsWide", width), ("MaxPixelsHigh", height), ("ProductID", 1), ("VendorID", 1), ("SerialNum", 1)):
        send(about, f"set{key}:", (u32, value), returns=None)
    send(about, "setSizeInMillimeters:", (_Size, _Size(width / 4, height / 4)), returns=None)
    shown = send(send(objc.objc_getClass(b"CGVirtualDisplay"), "alloc"), "initWithDescriptor:", (ptr, about))
    mode = send(send(objc.objc_getClass(b"CGVirtualDisplayMode"), "alloc"), "initWithWidth:height:refreshRate:", (u32, width), (u32, height), (ctypes.c_double, 60))
    settings = new("CGVirtualDisplaySettings")
    send(settings, "setModes:", (ptr, send(objc.objc_getClass(b"NSArray"), "arrayWithObject:", (ptr, mode))), returns=None)
    if not send(shown, "applySettings:", (ptr, settings), returns=ctypes.c_bool):
        raise SystemExit("虛擬螢幕套不上")
    mine, count, online = send(shown, "displayID", returns=u32), u32(), (u32 * 8)()
    cf, cf_mode = ctypes.CDLL(ctypes.util.find_library("CoreFoundation")), None
    cf_mode = ptr.in_dll(cf, "kCFRunLoopDefaultMode")

    def spin(seconds: float) -> None:
        cf.CFRunLoopRunInMode(cf_mode, ctypes.c_double(seconds), False)

    def screens() -> list[int]:
        cg.CGGetOnlineDisplayList(8, online, ctypes.byref(count))
        return list(online[:count.value])
    end = time.monotonic() + 20
    while mine not in screens():
        if time.monotonic() > end:
            raise SystemExit("虛擬螢幕沒出現")
        spin(0.2)
    change = ptr()
    cg.CGBeginDisplayConfiguration(ctypes.byref(change))
    wrong = [cg.CGConfigureDisplayMirrorOfDisplay(change, u32(other), u32(mine)) for other in screens() if other != mine]
    if any(wrong) or cg.CGCompleteDisplayConfiguration(change, 0):  # 0：只到這個程序結束
        raise SystemExit("原本的螢幕鏡像不了虛擬螢幕")
    while cg.CGMainDisplayID() != mine:
        if time.monotonic() > end:
            raise SystemExit("虛擬螢幕沒變成主螢幕")
        spin(0.2)
    print("ready", flush=True)
    while not select.select([sys.stdin], [], [], 0)[0]:
        spin(0.5)
    send(shown, "release", returns=None)
    end = time.monotonic() + 10
    while mine in screens() and time.monotonic() < end:  # 等它真的消失：下一張登入時螢幕不能還在變
        spin(0.2)


@contextmanager
def _big_screen():
    # -I 排除啟動 loop 的工作目錄，避免以 runner 身分載入 checkout 裡和標準庫同名的模組。
    argv = [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import tower_desktop; tower_desktop.screen()", str(Path(__file__).parent)]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True) as proc:
        assert proc.stdin and proc.stdout
        late = threading.Timer(60, proc.kill)
        late.start()
        try:
            if (said := proc.stdout.readline().strip()) != "ready":
                proc.kill()
                raise OSError(f"虛擬螢幕開不起來：{said or proc.stdout.read()[-200:]}")
            late.cancel()
            yield
        finally:
            late.cancel()
            proc.stdin.close()
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()


def _as_job(user, *argv: str, check=lambda: None) -> int:
    check()  # 準備桌面時傳租約檢查：失效就不組指令，組好後、啟動前再問一次。收尾（重置帳號）不傳，照做
    cmd, env = T.security.native_command(user, list(argv), {}, cwd=user.pw_dir)
    check()
    return subprocess.run(cmd, env=env, capture_output=True, timeout=60).returncode


def _launchctl(*argv: str) -> bool:
    status = subprocess.run(["/usr/bin/sudo", "-n", "/bin/launchctl", *argv], capture_output=True, timeout=30).returncode
    if argv[0] == "print" and status not in (0, 112) and not (status == 125 and argv[1].startswith("gui/")):
        raise OSError(f"launchctl {' '.join(argv)} 回傳 {status}")
    return status == 0


def _wait(test, seconds: float | None = None, check=lambda: None) -> Any:
    end = time.monotonic() + (DESKTOP_SECONDS if seconds is None else seconds)
    while True:
        check()  # 每次試之前都問：租約或隔離沒了就丟例外，不往下做
        if (ok := test()) or time.monotonic() >= end:
            return ok
        time.sleep(0.5)


def _set_password(user, password: str) -> None:
    done = subprocess.run(["/usr/bin/sudo", "-n", "/usr/bin/dscl", "."], check=True, capture_output=True, text=True, timeout=120,
                          input=f"passwd /Users/{user.pw_name} {password}\nquit\n")  # 走 stdin，ps 看不到
    if any(word in done.stdout + done.stderr for word in ("DS Error", "passwd:")):  # 互動模式換不掉照樣回 0，只印錯誤
        raise OSError(f"{user.pw_name} 的登入密碼換不掉")


SU_RULES = Path("/etc/pam.d/su")
SU_ADMINS = "account required pam_group.so no_warn group=admin,wheel ruser fail_safe".split()


def _limit_su() -> None:
    """系統原本只在 su 成 root 時才查呼叫的人是不是管理員。改成 su 成誰都查：任務帳號知道別人的密碼也切不過去。
    只擋 su。拿管理員密碼直接呼叫 sysadminctl、login 擋不到。"""
    first = re.compile(r"^[ \t]*account(?=\s|$)[^\n]*", re.M)
    rules = SU_RULES.read_bytes().decode()
    rule = first.search(rules)
    if rule and rule[0].split() == SU_ADMINS:
        return
    if not rule or rule[0].split() != [*SU_ADMINS[:-1], "root_only", SU_ADMINS[-1]]:
        raise OSError(f"{SU_RULES} 不是認得的內容，不改")
    with tempfile.NamedTemporaryFile("w") as new:
        new.write(rules[:rule.start()] + re.sub(r"[ \t]+root_only(?=[ \t])", "", rule[0]) + rules[rule.end():])
        new.flush()
        T.security._root("/usr/bin/install", "-m", "0444", "-o", "root", "-g", "wheel", new.name, str(SU_RULES))
    if not (rule := first.search(SU_RULES.read_text())) or rule[0].split() != SU_ADMINS:
        raise OSError(f"{SU_RULES} 改不掉")


def secure_account(user) -> None:
    """每張開始前和復原時：su 限管理員，任務帳號的登入密碼換成不保存的亂數。呼叫端持有 desktop.lock 的獨占鎖。
    沒做成就留復原記號：領單前的復原會再試，還是不行就停單。runner 的密碼不動：平台可能用它控制 VM。"""
    try:
        if user.pw_name != T.security.JOB_USER_NAME or os.environ.get("TOWER_JOB_USER") or not T.security.disposable_mac():
            raise OSError("不是一次性雲端 Mac 的自建任務帳號，不動登入設定")
        _limit_su()
        _set_password(user, secrets.token_hex(32))
    except (OSError, subprocess.SubprocessError):
        T.security.DESKTOP_ACTIVE.touch(mode=0o600)
        raise


def _aes_ecb(key: bytes, data: bytes) -> bytes:
    crypt, out, moved = ctypes.CDLL("/usr/lib/libSystem.B.dylib").CCCrypt, ctypes.create_string_buffer(len(data)), ctypes.c_size_t()
    crypt.argtypes = [*[ctypes.c_uint32] * 3, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t,
                      ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    if crypt(0, 0, 2, key, len(key), None, data, len(data), out, len(data), ctypes.byref(moved)):
        raise OSError("AES 加密失敗")
    return out.raw


def _program(pid: int) -> str:
    """核心記的執行檔路徑（proc_pidpath），程序自己改不了。"""
    path = ctypes.create_string_buffer(4096)
    size = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, path, len(path))
    return path.raw[:size].decode()


def _system_service(sock) -> None:
    """帳密只交給系統的螢幕共享服務。先前查過沒人在聽，不代表這條連線接到它：用 root 查這條連線另一端在誰手上，
    每個程序都要是 root 跑的、系統 LaunchDaemon 指定的那支程式。"""
    (local, mine), (remote, theirs) = sock.getsockname(), sock.getpeername()
    peer = f"n{remote}:{theirs}->{local}:{mine}"
    rows = T.security._lsof(f"-iTCP:{mine}", "-Fpufn")
    holders, pid, uid = set(), "", ""
    for row in rows.splitlines():
        if row[:1] == "p":
            pid, uid = row[1:], ""
        elif row[:1] == "u":
            uid = row[1:]
        elif row.replace("[::ffff:127.0.0.1]", "127.0.0.1") == peer:
            holders.add((pid, uid))
    program = (plistlib.loads(Path(SHARING_PLIST).read_bytes()).get("ProgramArguments") or [""])[0]
    if not (program and holders) or any(uid != "0" or _program(int(pid)) != program for pid, uid in holders):
        raise OSError("連到的不是系統的螢幕共享服務")


def sharing_login(sock, name: str, password: str, check) -> None:
    """RFB 的 Apple 帳號登入（安全類型 30：DH、AES-128-ECB）。不是主控台那個人登入時，macOS 開一個他自己的 session。"""
    def ready() -> None:
        if not _wait(lambda: select.select([sock], [], [], 0.5)[0], check=check):
            raise TimeoutError("等不到螢幕共享登入回應")

    def read(count: int) -> bytes:
        data = b""
        while len(data) < count:
            ready()
            if not (more := sock.recv(count - len(data))):
                raise OSError("螢幕共享斷線")
            data += more
        return data
    ready()  # launchd 有連線才叫起服務，它接起來先開口（RFB 的版本）之後服務端那頭才有程序拿著。只等，不讀
    _system_service(sock)  # 讀寫登入協定前先查對端：沒核對過的來源送什麼都不解析
    read(12)
    sock.sendall(b"RFB 003.889\n")
    if 30 not in read(read(1)[0]):
        raise OSError("螢幕共享不收帳號登入")
    sock.sendall(b"\x1e")
    generator, size = struct.unpack("!HH", read(4))
    prime, theirs = int.from_bytes(read(size), "big"), int.from_bytes(read(size), "big")
    mine = secrets.randbits(size * 8 - 1)
    key = hashlib.md5(pow(theirs, mine, prime).to_bytes(size, "big"), usedforsecurity=False).digest()
    block = b"".join(text.encode().ljust(64, b"\0") for text in (name, password))
    _system_service(sock)  # 送帳密前再查一次，查的就是送出帳密的這條連線
    check()
    sock.sendall(_aes_ecb(key, block) + pow(generator, mine, prime).to_bytes(size, "big"))
    if any(read(4)):
        raise OSError("任務帳號登不進螢幕共享")
    sock.sendall(b"\0")
    read(24)


def _sharing_socket():
    """服務剛關過時，bootstrap 要重試，port 也晚一點才開始聽。"""
    _launchctl("bootstrap", "system", SHARING_PLIST)
    with suppress(OSError):
        return socket.create_connection(("127.0.0.1", SHARING_PORT), 5)
    return None


SHARING_ANCHOR = "com.apple/roa-tower-sharing"  # 不放進任務帳號那個 anchor：keep_shield（別的安裝的也是）每次整份重載它


def _passes_first(line: str, main: bool) -> bool:
    """排在共享阻擋規則前面、可能先結束判定而放行的規則：block 以外的 quick，或跳到沒核對過的 anchor。"""
    words = line.split()
    name = "".join(words[1:2])
    return ("quick" in words and words[0] != "block") or (words[:1] == ["anchor"] and (main or name.startswith('"/') or ".." in name))


def guard_sharing(port: int, on: bool) -> None:
    """螢幕共享只允許 lo0，IPv4、IPv6 都適用。確認 port 無人監聽才卸規則。"""
    rule = f"block drop in quick on ! lo0 proto tcp from any to any port {port}\n"

    def pf(*argv: str, **more: str) -> list[str]:
        return [line.strip() for line in T.security._root("/sbin/pfctl", *argv, timeout=T.security.SHIELD_TIMEOUT, **more).splitlines()]
    pf("-a", SHARING_ANCHOR, "-f", "-", stdin=rule if on else "")
    if on:
        if not T.security._pf_enabled():
            T.security._root("/sbin/pfctl", "-E")
        main, call, anchors = pf("-s", "rules"), 'anchor "com.apple/*" all', pf("-a", "com.apple", "-v", "-s", "Anchors")
        sharing, block = pf("-a", SHARING_ANCHOR, "-s", "rules"), rule.strip().replace("port ", "port = ")
        # set skip 的介面整個不經 pf，規則在也沒用。-v 每行印「介面」或「介面 (skip)」：要列得出 lo0，只有它可以略過。
        faces = pf("-v", "-s", "Interfaces")
        # pf 從主規則往下判定，到 com.apple/* 照名稱順序走底下的 anchor，quick 命中就結束：排在阻擋規則前面的都不能先放行。
        if (call not in main or SHARING_ANCHOR not in anchors or not all(a.startswith("com.apple/") for a in anchors)
                or block not in sharing or not T.security._pf_enabled()
                or not {"lo0", "lo0 (skip)"}.intersection(faces)
                or any(face != "lo0 (skip)" and "(skip)" in face.split() for face in faces)
                or any(name != "lo0" and name not in faces for _, name in socket.if_nameindex())
                or any(_passes_first(line, True) for line in main[:main.index(call)] + sharing[:sharing.index(block)])
                or any(_passes_first(line, False) for a in ("com.apple", *anchors)
                       if Path(a).parts < Path(SHARING_ANCHOR).parts for line in pf("-a", a, "-s", "rules"))):
            raise OSError("pf 沒擋住本機以外的螢幕共享連線")


def _sharing_off() -> None:
    _launchctl("bootout", f"system/{SHARING}")  # launchd 不是馬上收完，port 晚一點才放，所以等到沒人在聽
    if not _launchctl("disable", f"system/{SHARING}") or not _wait(lambda: SHARING_PORT not in T.security._guarded_ports()):
        raise OSError("螢幕共享關不掉")
    guard_sharing(SHARING_PORT, False)  # 確認沒人在聽才放開


def _bootout(domain: str, identity=None) -> bool:
    probe = identity or (lambda: _launchctl("print", domain))
    old = probe()

    def gone() -> bool:
        removed = _launchctl("bootout", domain)
        current = probe()
        return not current or (removed and current != old)
    return not old or _wait(gone, 30)


def _renew_domain(user) -> None:
    """卸掉任務帳號的 user domain，連同任務載入的服務。卸掉後 distnoted 這類系統服務不到 0.1 秒就讓 launchd 重開一個（2026-12-28 真機量到），
    等不到它消失，所以認建立者和 asid：不見了或換了一個都算卸掉。"""
    domain = f"user/{user.pw_uid}"

    def identity() -> list[tuple[str, str]]:
        done = subprocess.run(["/usr/bin/sudo", "-n", "/bin/launchctl", "print", domain], capture_output=True, text=True, timeout=30)
        if done.returncode == 112:
            return []
        found = sorted((key, value.strip()) for key, value in re.findall(r"^[ \t]*(creator|asid)[ \t]*=(.*)$", done.stdout, re.M))
        if done.returncode or [key for key, _ in found] != ["asid", "creator"] or not all(value for _, value in found):
            raise OSError(f"launchctl print {domain} 回傳 {done.returncode}，認不出是哪一個")
        return found
    if not _bootout(domain, identity):
        raise OSError("任務帳號的 user domain 收不掉")


def _logout(user) -> None:
    if not _bootout(f"gui/{user.pw_uid}"):
        raise OSError("任務帳號的桌面收不掉")
    sweep(user)


SYSTEM_PROGRAMS = ("/System/", "/usr/libexec/", "/usr/sbin/", "/Library/Apple/", "/Library/Developer/PrivateFrameworks/")  # launchd 會替帳號補開的系統服務
ROOT_PROGRAMS = (*SYSTEM_PROGRAMS, "/usr/bin/", "/bin/", "/sbin/", "/Library/Developer/", "/Library/PrivilegedHelperTools/", "/private/var/protected/", "/private/var/db/", "/private/var/MobileAsset/")  # 任務寫不進去的目錄
PROGRAM_NAME = r"[A-Za-z0-9._-]{1,60}"
PROGRAM_LABEL = rf"(?:{PROGRAM_NAME}|其他程式|查不到執行檔)"


def _leftover(path: str) -> str:
    name = Path(path).name
    return name if path.startswith(ROOT_PROGRAMS) and re.fullmatch(PROGRAM_NAME, name) else "其他程式" if path else "查不到執行檔"


def sweep(user) -> None:
    """呼叫端持有 desktop.lock 的獨占鎖，避免背景程序跨任務讀到下一張的檔。"""
    def ask(*argv: str) -> str:
        done = subprocess.run([*argv, "-U", str(user.pw_uid), ".*"], capture_output=True, text=True, timeout=30)
        if done.returncode not in (0, 1) or done.stderr:  # 1：一支都沒有，但 sudo 出錯也會回 1
            refused = re.search(r"signalling pid (\d+)", done.stderr)
            listing = argv[0] == "/usr/bin/pgrep" or "sysmon" in done.stderr or "Cannot get process list" in done.stderr
            why = f"停不掉 {_leftover(_program(int(refused[1])))}" if refused else "sudo 失敗" if done.stderr.startswith("sudo:") else "列不出程序" if listing else f"pkill 回傳 {done.returncode}"
            raise OSError(f"任務帳號留下的程序收不掉（{why}）")
        return done.stdout

    T.agent().SIMS.swept = True
    for remaining in reversed(range(20)):
        try:
            ask("/usr/bin/sudo", "-n", "/usr/bin/pkill", "-STOP")  # 先停住：一直開新程序的那種，邊殺邊生會漏
            ask("/usr/bin/sudo", "-n", "/usr/bin/pkill", "-KILL")
            left = {_leftover(path) for pid in ask("/usr/bin/pgrep").split() if not (path := _program(int(pid))).startswith(SYSTEM_PROGRAMS)}
            if not left:
                return
            raise OSError(f"任務帳號留下的程序收不掉（還在跑 {'、'.join(sorted(left)[:3])}）")
        except (OSError, subprocess.TimeoutExpired):
            if not remaining:
                raise
            time.sleep(0.5)


SHARED_TEMP = ("/private/tmp", "/private/var/tmp", "/Users/Shared")  # 誰都能寫的暫存區
SHARED_CACHES = "/Library/Caches"  # 也是誰都能寫，但底下有連 root 都進不去的系統目錄：只看第一層
VAULT = r"/[^/]+/[^/]+/[0-9A-Z]/(?:com\.apple\.[^/]+(?:/[^/]+)*|dmd|[^/]+/ShortcutsSandboxCache)"  # USER_FOLDERS 底下 root 也進不去的系統保護目錄。登入過桌面的帳號另有後兩種
VAULT_PARENT = r"/[^/]+/[^/]+/[0-9A-Z]/.+"  # 系統保護目錄在子層時，它上面的目錄刪不掉：只准在單字元目錄之下
PURGE = ("import sys; sys.path.insert(0, sys.argv[1]); import tower_desktop; left = tower_desktop.purge(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4:]); "
         "print(*set(left.values())); sys.exit(1 if left else 0)")  # 只印 errno 名稱：路徑是任務給的，不出這支程序
STEPS = {"/sbin/mount": "查掛載", "/bin/realpath": "核對掛載路徑", "/sbin/umount": "卸載", "/bin/rm": "刪家目錄和工作目錄"}  # 指令失敗的步驟，其餘是清共享區；開指令前的列目錄、查擁有者、查掛載點在 _erase
LEFT = ""  # 最近一次刪不掉時接在停單通報後面的那段：只有固定的步驟和錯誤類別，加密帶給 Mini
USER_FOLDERS = Path("/private/var/folders")  # 系統替每個帳號各開一個暫存目錄


def _owned(path: Path, user) -> bool:
    try:
        return path.lstat().st_uid == user.pw_uid
    except PermissionError as e:
        if e.errno == errno.EPERM and path.parent == Path(SHARED_CACHES):  # data vault 要系統權限才建得出來
            return False
        raise


def purge(uid: int, gid: int, tops: list[str]) -> dict[str, str]:
    """_erase 用 root 另開程序跑：刪 tops 底下屬於 uid 的檔和空目錄，回傳沒清掉又不准留的路徑和各自的 errno 名稱。不跨掛載點、不刪 sunlnk、不跟符號連結。
    root 只開目錄、列項目、查擁有者。共享區別的帳號也能寫，判定後同一個名字可能換成別的項目，所以刪除、解鎖、改權限都換成任務帳號（uid、gid）的身分做。
    刪一個名字准不准看父目錄，不看項目是誰的，所以只在父目錄的權限保得住別人項目時才刪：別人的目錄要有 sticky（核心只准刪自己的）；任務帳號自己的目錄先拿掉群組和其他人的寫入，
    別的帳號換不了裡面的名字（只看權限位元，不查 ACL）。其餘留著算沒刪乾淨（EACCES）。目錄另在開進去和刪除前核對是不是同一個，被換掉就不往裡刪。
    進不去的系統保護目錄（VAULT）准留。它上面的目錄刪不掉時重列一次，只剩准留的才放過，別的錯都算沒刪乾淨。"""
    left: dict[str, str] = {}
    locked = stat.UF_IMMUTABLE | stat.UF_APPEND
    root = os.geteuid() == 0
    if root:  # 附加群組只留任務帳號的主要群組，之後每次只切有效 uid
        os.setgroups([gid])
        os.setegid(gid)

    def as_job(act, *args, **more):
        if root:
            os.seteuid(uid)
        try:
            return act(*args, **more)
        finally:
            if root:
                os.seteuid(0)

    def allowed(pattern: str, path: str) -> bool:
        return bool(re.fullmatch(re.escape(str(USER_FOLDERS)) + pattern, path))

    def unlock(parent: int, name: str, flags: int, fd: int = -1) -> None:
        if fd >= 0 and sys.platform == "darwin":
            if as_job(ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True).fchflags, fd, ctypes.c_uint(flags)):
                raise OSError(ctypes.get_errno(), "fchflags 失敗")
            return
        saved = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fchdir(parent)
            as_job(getattr(os, "lchflags"), name, flags)
        finally:
            os.fchdir(saved)
            os.close(saved)

    def clear(parent: int, name: str, path: str, dev: int, safe: bool, top: bool = False) -> bool:
        """清 parent 裡的 name，准留的系統保護項目回 True。safe：parent 的權限保得住別的帳號的項目。"""
        fd, inside, kept = -1, [], set()
        try:
            try:
                seen = os.lstat(name, dir_fd=parent)
                if seen.st_dev != dev:
                    if top or seen.st_uid == uid:
                        raise OSError(errno.EBUSY, "掛載點")
                    return False
                if stat.S_ISDIR(seen.st_mode):
                    inside = os.listdir(fd := os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent))
            except PermissionError as e:
                if e.errno == errno.EPERM and allowed(VAULT, path):
                    return True
                raise
            flags = getattr(seen, "st_flags", 0)
            mine = seen.st_uid == uid and not flags & stat.SF_NOUNLINK
            if fd >= 0:
                if not os.path.samestat(seen, os.fstat(fd)):
                    raise OSError(errno.ESTALE, "判定後目錄被換掉")
                if mine and flags & locked:  # 先解鎖目錄本身，裡面的項目才刪得掉
                    unlock(parent, name, flags & ~locked, fd)
                own, mode = seen.st_uid == uid, (stat.S_IMODE(seen.st_mode) | 0o700) & ~0o022
                if own and mode != stat.S_IMODE(seen.st_mode):  # 任務把自己的目錄改成不能寫，或開給別人寫：root 不代刪，先以它的身分改成只有它能寫
                    as_job(os.fchmod, fd, mode)
                kept = {child for child in inside if clear(fd, child, f"{path}/{child}", dev, own or bool(seen.st_mode & stat.S_ISVTX))}
            if mine:
                if not safe:  # 別人的非 sticky 目錄、不歸任務帳號的上層：名字判定後換成別人的也刪得掉，不刪
                    raise OSError(errno.EACCES, "父目錄保不住別的帳號的項目")
                if fd >= 0 and not os.path.samestat(seen, os.lstat(name, dir_fd=parent)):
                    raise OSError(errno.ESTALE, "刪除前目錄被換掉")
                if fd < 0 and flags & locked:  # 任務自己鎖住的：照原本的 rm -f 先解鎖
                    unlock(parent, name, flags & ~locked)
                try:
                    as_job(os.rmdir if fd >= 0 else os.unlink, name, dir_fd=parent)
                except OSError as e:
                    if e.errno != errno.ENOTEMPTY or not kept or not allowed(VAULT_PARENT, path) or set(os.listdir(fd)) - kept:
                        raise
                    return True
        except FileNotFoundError:
            pass
        except OSError as e:
            left[path] = errno.errorcode.get(e.errno or 0, "EIO")
        finally:
            if fd >= 0:
                os.close(fd)
        return False

    for top in tops:
        parent, name = os.path.split(top)
        try:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        except OSError as e:
            left[top] = errno.errorcode.get(e.errno or 0, "EIO")
            continue
        try:
            held = os.fstat(fd)
            clear(fd, name, top, held.st_dev, not held.st_mode & 0o022 if held.st_uid == uid else bool(held.st_mode & stat.S_ISVTX), top=True)
        finally:
            os.close(fd)
    return left


SCREEN_ERRORS = frozenset(("虛擬螢幕套不上", "虛擬螢幕沒出現", "原本的螢幕鏡像不了虛擬螢幕", "虛擬螢幕沒變成主螢幕"))
SAFE_OSERRORS = frozenset((
    "不是一次性雲端 Mac 的自建任務帳號，不動登入設定", "不是一次性雲端 Mac 的自建任務帳號，不重置",
    f"{SU_RULES} 不是認得的內容，不改", f"{SU_RULES} 改不掉", "AES 加密失敗", "連到的不是系統的螢幕共享服務",
    "螢幕共享斷線", "螢幕共享不收帳號登入", "任務帳號登不進螢幕共享", "pf 沒擋住本機以外的螢幕共享連線",
    "螢幕共享關不掉", "螢幕共享開不起來", "任務帳號的 user domain 收不掉", "任務帳號的桌面收不掉",
    "模擬器預備停不下來", "任務帳號的 crontab 刪不掉", "任務帳號的家目錄或暫存檔刪不掉",
    "任務帳號的 git safe.directory 設不起來", "任務帳號登入了，桌面沒起來", "虛擬螢幕開不起來",
    "列不出本機在聽的 port", "pf 載入後的規則不符", "pf 已停用", "任務帳號連不到對照用的 port",
    "pf 沒擋住任務帳號連 runner 的 port", "無法確認自建帳號仍在一次性 Mac 上", "原生模擬器工作需要獨立的 TOWER_JOB_USER",
    "無法確認一次性 Mac 的 VM 狀態", "這台沒有可用的任務隔離工具（Linux bubblewrap、macOS sandbox-exec）",
))
SAFE_OSERROR_RE = re.compile("|".join((
    r"launchctl (?:print|bootout|bootstrap|enable|disable) (?:gui|user|system)/[A-Za-z0-9._-]+ 回傳 -?\d+(?:，認不出是哪一個)?",
    r"[a-z_][a-z0-9_-]{0,30} 的登入密碼換不掉",
    rf"任務帳號留下的程序收不掉（(?:sudo 失敗|列不出程序|pkill 回傳 -?\d+|停不掉 {PROGRAM_LABEL}|還在跑 {PROGRAM_LABEL}(?:、{PROGRAM_LABEL}){{0,2}})）",
    r"lsof 回傳 -?\d+，(?:有警告或錯誤|無法確認清單完整)",
    r"(?:任務帳號的家目錄或暫存檔刪不掉：)?(?:列目錄|查擁有者|查掛載點|查掛載|核對掛載路徑|卸載|刪家目錄和工作目錄|清共享區)（(?:指令失敗|逾時|是掛載點|路徑不符|E[A-Z0-9]+(?:、E[A-Z0-9]+)*)）(?:，中止重置)?",
    r"下載快照 [0-9a-f]{12} 失敗或內容不合（HTTP \d+）",
    r"快照 [0-9a-f]{12} 解不開或解開後內容不合",
    r"這台沒有 iOS runtime(?: [0-9.]+)?（xcodebuild -downloadPlatform iOS）",
    r"交成果 [A-Za-z0-9][A-Za-z0-9._-]{0,99} 一直失敗",
    r"(?:CalledProcessError|TimeoutExpired)(?: [A-Za-z0-9._-]+)?|(?:[A-Z][A-Za-z]*Error|SubprocessError)(?: (?:E[A-Z0-9]+|\d+))?",
)))
CLEANUP_STEP_RE = re.compile(r"(關閉螢幕共享|登出任務帳號|設定帳號防護|重置任務帳號)：(.+)")
CMD_NAME_RE = re.compile(r"/(?:usr/(?:bin|sbin|libexec)|sbin|bin)/([A-Za-z0-9._-]+)")
BARE_CMDS = frozenset(("curl", "age", "age-keygen", "openssl"))


def _brief_text(text: str, depth: int = 0) -> str:
    """只放行本程式寫死的固定訊息與步驟，剝掉指令 stderr、stdout、路徑與未知原文。"""
    if depth > 2:
        return "OSError"
    if m := re.match(r"\A(?:GET|POST|PUT|DELETE) /\S+: (curl \d+)\b", text):
        return m[1]
    if m := re.match(r"\A(simctl [a-z]+)：", text):
        return m[1]
    if text.startswith("openssl 無法驗簽（需 OpenSSL 3+）："):
        return "openssl 無法驗簽"
    if text.startswith("age 加密失敗："):
        return "age 加密失敗"
    if text.startswith("虛擬螢幕開不起來："):
        return text if text.partition("：")[2] in SCREEN_ERRORS else "虛擬螢幕開不起來"
    if m := re.fullmatch(r"任務帳號的桌面開不起來（(.+?)），也沒收完：(.+)", text):
        return f"任務帳號的桌面開不起來（{_brief_text(m[1], depth + 1)}），也沒收完：{_brief_text(m[2], depth + 1)}"
    parts = text.split("；")
    if all(CLEANUP_STEP_RE.fullmatch(p) for p in parts):
        return "；".join(f"{m[1]}：{_brief_text(m[2], depth + 1)}" for p in parts if (m := CLEANUP_STEP_RE.fullmatch(p)))
    return text if text in SAFE_OSERRORS or SAFE_OSERROR_RE.fullmatch(text) else "OSError"


def brief(error: BaseException) -> str:
    """錯誤的固定用詞：只留已知的固定訊息、錯誤類別、系統指令檔名或錯誤代號，不轉錄路徑、參數或指令錯誤輸出。"""
    if type(error) is OSError and not error.errno:
        return _brief_text(str(error))
    cmd = getattr(error, "cmd", None)
    if isinstance(cmd, (list, tuple)):
        names = [m[1] for a in cmd if isinstance(a, str) and (m := CMD_NAME_RE.fullmatch(a))]
        if not names and cmd and isinstance(cmd[0], str) and Path(cmd[0]).name in BARE_CMDS:
            names = [Path(cmd[0]).name]
    else:
        names = []
    code = getattr(error, "errno", None)
    return " ".join([type(error).__name__, *names[-1:], *([errno.errorcode.get(code, str(code))] if code else [])])


def undelivered(task_id: str, error: BaseException | None, *, delivered: bool = False) -> None:
    """tower.py 的 once 領了 test、build 沒交件，或一次性 Mac 先交件後收尾沒收完時叫：把原因加密告訴 Mini，這台做完就收掉，tower.log 跟著不見。
    error 是正往上丟或收尾留下的例外，只說執行或收尾出的錯；沒有例外時只說隔離查不過（keep_shield 記的）。其他失效都是 Tower 說的，Mini 已經知道。"""
    exposed, T.security.EXPOSED = T.security.EXPOSED, None  # 取走：下一張的租約失效不再帶這次的原因
    if delivered and error is not None:
        T.log(f"{task_id} 已交件，但收尾沒收完：{error}")
    if isinstance(error, T.Unready):  # 原因已寫在放回重派的紀錄
        return
    if isinstance(error, (OSError, subprocess.SubprocessError, ValueError, KeyError)):
        why = brief(error)
    elif error is None and exposed is not None:
        why = f"租約沒了（runner_exposed），{brief(exposed)}"
    else:
        return
    prefix = "已交件，收尾沒收完" if delivered else "沒交件"
    with suppress(OSError, subprocess.SubprocessError, ValueError, T.Unauthorized):
        T.ask(text=f"{task_id} {prefix}：{why}"[:400])


def deliver_single_use(task_id: str, lease: str, nonce: str | None, result: dict, beat, job_user, check_lease, retired: bool) -> bool:
    """只限確定一次性、領到即 retire 的雲端 Mac：在收尾前先同步重驗 pf 隔離與租約，確認結果有效就先交件並停續租，再進收尾停單收機。
    收尾失敗仍保留記號、記原因、不領第二張。其他機器維持先收尾再交件。"""
    if not (retired and nonce and job_user and not os.environ.get("TOWER_JOB_USER") and T.security.disposable_mac() is True):
        return False
    try:
        T.security._refresh_shield(job_user)
    except (OSError, subprocess.SubprocessError, UnicodeError) as e:
        if not beat.lost:
            T.security.EXPOSED, beat.lost = e, "runner_exposed"
        raise T.LeaseLost("租約沒了（runner_exposed）") from e
    check_lease()
    T.submit(task_id, lease, T.seal(result["header"], result["log"]))
    T.remember(nonce)
    beat.done.set()
    return True


def _stuck(why: str, stop: bool = False) -> bool:
    """這次沒刪乾淨：記下原因回 False，呼叫端 30 秒內再試；stop 是不再試、中止重置。
    檔名、掛載路徑、系統錯誤訊息裡的路徑和指令的錯誤輸出都是任務給的：log、拒收原因和停單通報只帶固定的步驟和錯誤類別。"""
    global LEFT
    LEFT = f"\n刪不掉：{why}"
    T.log(f"任務帳號的檔刪不乾淨：{why}")
    if stop:
        raise OSError(f"{why}，中止重置") from None
    return False


def _erase(user, keep: Path | None) -> bool:
    global LEFT
    LEFT, step = "", "列目錄"
    try:
        folders = [path for path in USER_FOLDERS.iterdir() if not path.is_symlink() and path.is_dir() and not path.is_mount()]
        found = [path for root in (*folders, Path(SHARED_CACHES)) for path in root.iterdir()]
        roots = [Path(user.pw_dir), *(path for path in T.security.JOB_WORK_ROOT.iterdir() if path != keep and T.security.is_native_workspace(path))]
        step = "查擁有者"
        own = [path for path in found if _owned(path, user)]
        step = "查掛載點"
        if any(path.is_mount() for path in roots) or any(not path.is_symlink() and path.is_mount() for path in own):
            return _stuck("查掛載點（是掛載點）")
    except OSError as e:
        return _stuck(f"{step}（{errno.errorcode.get(e.errno or 0, 'EIO')}）", stop=True)
    # sunlnk：系統保護的暫存目錄本身，root 也刪不掉。留著目錄，刪裡面的。共享區別人也能寫：不把完整路徑交給另一支 rm，由 purge 對著開著的父目錄判定，換成任務帳號的身分刪
    try:
        for line in reversed(T.security._root("/sbin/mount").splitlines()):  # Xcode 把 Metal 工具鏈的映像掛在家目錄裡（2026-12-28 真機），掛著就刪不掉。後掛的先卸
            path = line.partition(" on ")[2].rpartition(" (")[0]
            if path.startswith(user.pw_dir + "/"):
                if T.security._root("/bin/realpath", path) != path + "\n":
                    return _stuck("核對掛載路徑（路徑不符）")
                T.security._root("/sbin/umount", "-f", path)
        T.security._root("/bin/rm", "-rfx", "--", *map(str, roots), timeout=600)
        T.security._root(sys.executable, "-I", "-B", "-c", PURGE, str(Path(__file__).parent), str(user.pw_uid), str(user.pw_gid), *SHARED_TEMP, *map(str, own), timeout=600)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        late, shared = isinstance(e, subprocess.TimeoutExpired), e.cmd[2] == sys.executable
        kinds = sorted(set(str(e.stdout or "").split()) & set(errno.errorcode.values())) if shared and not late else []
        return _stuck(f"{STEPS.get(e.cmd[2], '清共享區')}（{'逾時' if late else '、'.join(kinds) or '指令失敗'}）", stop=late)
    return True


def reset_account(user, keep: Path | None = None) -> None:
    """任務帳號回到剛建好的樣子，下一張才看不到、也不會執行上一張留的東西（程序、LaunchAgent、crontab、~/.zshenv、建置快取、暫存檔）。
    呼叫端持有 desktop.lock 的獨占鎖。任一步沒確認就丟例外，由呼叫端留記號停單。keep 是這張剛建好的工作目錄。"""
    global LEFT
    LEFT = ""
    home = f"/Users/{T.security.JOB_USER_NAME}"
    if ((user.pw_name, user.pw_dir) != (T.security.JOB_USER_NAME, home) or Path(home).is_symlink()
            or os.environ.get("TOWER_JOB_USER") or not T.security.disposable_mac()):  # 下面用 root 刪整個家目錄，不是自建帳號一律不做
        raise OSError("不是一次性雲端 Mac 的自建任務帳號，不重置")

    def idle() -> bool:
        sweep(user)
        return T.agent().SIMS.discard()

    if not _wait(idle, 60):  # 背景的模擬器預備也用這個帳號，要先停，否則它會再開程序
        raise OSError("模擬器預備停不下來")
    _renew_domain(user)  # 先收 domain 再收程序，launchd 才不會把任務留的服務補開
    cron = subprocess.run(["/usr/bin/sudo", "-n", "/usr/bin/crontab", "-u", user.pw_name, "-r"], stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=30)
    if cron.returncode and "no crontab" not in cron.stderr:
        raise OSError("任務帳號的 crontab 刪不掉")
    sweep(user)
    if not _wait(lambda: _erase(user, keep), 30):
        raise OSError("任務帳號的家目錄或暫存檔刪不掉" + LEFT.replace("\n刪不掉：", "：", 1))
    _renew_domain(user)  # 上面重開的那個可能趕在刪檔前載入了家目錄的 LaunchAgent
    sweep(user)  # 剛才准留的系統服務可能還記著舊的偏好設定，會寫回新的家目錄
    T.security._root("/usr/bin/install", "-d", "-m", "0700", "-o", user.pw_name, "-g", "staff", home)
    if _as_job(user, "/usr/bin/git", "config", "--global", "--replace-all", "safe.directory", f"{T.security.JOB_WORK_ROOT}/*"):
        raise OSError("任務帳號的 git safe.directory 設不起來")


def _desktop_on(user, reset_password, check) -> None:
    check()  # 下面每一步開程序前都再問：租約或隔離沒了就不寫下一項設定、不加群組
    for key in SEEN:
        _as_job(user, "/usr/bin/defaults", "write", "com.apple.SetupAssistant", key, "-bool", "true", check=check)
    for key, field in (("LastSeenCloudProductVersion", "-productVersion"), ("LastSeenBuddyBuildVersion", "-buildVersion")):
        check()
        seen = subprocess.run(["/usr/bin/sw_vers", field], capture_output=True, text=True, timeout=30).stdout.strip()
        _as_job(user, "/usr/bin/defaults", "write", "com.apple.SetupAssistant", key, "-string", seen, check=check)
    _as_job(user, "/usr/bin/touch", f"{user.pw_dir}/.skipbuddy", check=check)  # 第一次登入前就要有，否則設定輔助程式擋著，Dock 不會起來
    _as_job(user, "/usr/bin/defaults", "-currentHost", "write", "com.apple.screensaver", "idleTime", "-int", "0", check=check)
    check()  # 群組成員資格收尾後還留著：加之前再問
    T.security._root("/usr/sbin/dseditgroup", "-o", "edit", "-a", user.pw_name, "-t", "user", "com.apple.access_screensharing")
    with ExitStack() as stack:
        password = secrets.token_hex(16)
        try:
            check()
            guard_sharing(SHARING_PORT, True)  # 先擋住本機以外的連線，才設密碼、開共享
            check()
            _set_password(user, password)
            check()
            _launchctl("enable", f"system/{SHARING}")
            if not (sock := _wait(_sharing_socket, 30, check)):  # 共享的 port 要到 bootstrap 才開：開之前先問
                raise OSError("螢幕共享開不起來")
            stack.enter_context(sock)
            check()
            sock.settimeout(DESKTOP_SECONDS)
            sharing_login(sock, user.pw_name, password, check)
        finally:
            reset_password()
        if not _wait(lambda: _as_job(user, "/usr/bin/pgrep", "-u", str(user.pw_uid), "-x", "Dock", check=check) == 0, check=check):
            raise OSError("任務帳號登入了，桌面沒起來")
    _sharing_off()  # 畫面留著，port 不留


@overload
def desktop(user, check, workspace: ContextManager[Path], *, open_desktop: bool = True, delivered=...) -> ContextManager[Path]: ...
@overload
def desktop(user, check=..., *, open_desktop: bool = True, delivered=...) -> ContextManager[None]: ...
@contextmanager
def desktop(user, check=lambda: None, workspace: ContextManager[Path | None] = nullcontext(), *, open_desktop: bool = True, delivered=lambda: False):
    """清理上次的桌面。需要桌面時另開，做完登出。桌面和螢幕共享是整台的狀態：開到收完都拿著各安裝共用的鎖。
    別的安裝正常持鎖就等它放，拿到鎖才看記號。check 是任務的 check_lease：租約或隔離沒了就丟例外，等鎖和開桌面時都問。"""
    if os.environ.get("TOWER_JOB_USER") or not T.security.disposable_mac():
        raise T.Unready("只有一次性雲端 Mac 的自建任務帳號能開桌面")
    with ExitStack() as stack:
        T.security.desktop_lock(stack, T.Unready, check)
        # 同一台機器共用 pf 規則，等鎖期間不能由 workspace 重載。
        work = stack.enter_context(workspace)
        check()  # 驗 pf、探測連線、建工作目錄可能拖過租約：失效就不動桌面，記號留給下次復原
        with session(user, "desktop" if open_desktop else "recover", check, work, delivered):
            yield work


@contextmanager
def session(user, mode: Literal["desktop", "recover", "ordinary"], check=lambda: None, work: Path | None = None, delivered=lambda: False):
    """持有獨占鎖時先復原舊記號。使用帳號的任務另負責自己的收尾，即使租約已失效。work 是這張的工作目錄，復原時不刪。
    獨占到收尾、普通和桌面任務做完都重置帳號，是我們加的，不是 Asoul 說的：同機任務共用帳號、桌面和系統狀態。"""
    marker, open_desktop = T.security.DESKTOP_ACTIVE, mode == "desktop"
    marked = opened = password_reset = lost = False
    opening_error, failing = None, "任務帳號的桌面開不起來" if open_desktop else "上次的桌面收不掉"

    def reset_password() -> None:
        nonlocal password_reset
        secure_account(user)
        password_reset = True

    def cleanup(before_open: bool = False) -> None:
        active, failed = marker.exists(), []
        if before_open and not active:
            marker.touch(mode=0o600, exist_ok=False)
        steps = [("關閉螢幕共享", _sharing_off), ("登出任務帳號", lambda: _logout(user))]
        if active and not password_reset:
            steps.append(("設定帳號防護", reset_password))
        if active:  # 這張自己的收尾連工作目錄一起清。上一張沒收完的記號分不出是哪種任務留的，一樣重置，只留這張剛建的工作目錄
            steps.append(("重置任務帳號", lambda: reset_account(user, None if marked else work)))
        for name, action in steps:
            try:
                action()
            except (OSError, subprocess.SubprocessError, ValueError) as e:
                failed.append(f"{name}：{brief(e)}")
        if failed:
            T.log(f"任務帳號的桌面沒收完：{'；'.join(failed)}")
            raise OSError("；".join(failed))
        if active and not before_open:
            marker.unlink()

    screens = ExitStack()  # 登出後才收虛擬螢幕
    try:
        if open_desktop or marker.exists():
            cleanup(before_open=open_desktop)
        if mode == "ordinary":
            check()
            failing = "開始前設不好帳號防護"
            reset_password()  # 桌面任務在登入後換，見 _desktop_on
            check()
            marker.touch(mode=0o600, exist_ok=False)
            marked = True
        elif open_desktop:
            marked, password_reset = True, False
            check()
            began = time.monotonic()
            screens.enter_context(_big_screen())
            _desktop_on(user, reset_password, check)
            T.log(f"任務帳號的桌面開好了（{time.monotonic() - began:.1f} 秒）")
        opened = True
        yield
    except (OSError, subprocess.SubprocessError, ValueError, struct.error, T.LeaseLost, T.Unauthorized) as e:
        lost = isinstance(e, (T.LeaseLost, T.Unauthorized))
        if opened or lost:
            raise
        opening_error = brief(e)
        raise T.Unready(f"{failing}：{e}"[:300]) from e
    finally:
        if marked:
            try:
                with screens:
                    if open_desktop:
                        try:
                            cleanup()
                        except OSError:  # 剛做完時系統服務還在寫檔，一次常收不乾淨；復原時同一套再跑就過。先再收一次，仍要全過才交件
                            cleanup()
                    else:
                        reset_account(user)
                        marker.unlink()
            except (OSError, subprocess.SubprocessError, ValueError) as left:
                if not lost:
                    if not delivered():
                        check()
                    if opening_error is not None:
                        raise OSError(f"任務帳號的桌面開不起來（{opening_error}），也沒收完：{brief(left)}"[:300]) from left
                    raise
        if not lost and not delivered() and (marked or opening_error is not None):
            check()


def sim_prepare(pool, agent) -> None:
    """一次性雲端 Mac 閒置時預備模擬器（SimPool._prepare 實作）。"""
    with ExitStack() as stack:  # 鎖留到 sim_drop 記完、收完才放：等鎖的任務之後才收尾，這次預備的失敗不會被那次清理算成可再試
        try:
            if not T.security.disposable_mac() or not T.security.native_user():
                pool.broken = True
                return
            if not os.environ.get("TOWER_JOB_USER") and not T.security.desktop_lock(stack, OSError, lambda: None, wait=False):
                return
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            pool.broken = True
            T.log(f"模擬器無法開始預備：{e}")
            return
        pool.swept = False
        try:
            if not pool.base:
                devices = json.loads(T.simctl("list", "devices", "-j"))["devices"]
                for d in (d for group in devices.values() for d in group if d.get("name") in ("tower-base", "tower-ready")):
                    if pool.wanted.is_set():
                        return
                    T.remove(d["udid"], {})
                device, runtime = T.pick_simulator(None, {})
                pool.key = (device, runtime, agent.developer_dir({}))
                if pool.wanted.is_set():
                    return
                pool.base = T.boot(agent.create("tower-base", device, runtime, {}), {})
                agent.settle(pool.wanted)
                T.simctl("shutdown", pool.base)
            if not pool.wanted.is_set():
                pool.ready = T.boot(T.simctl("clone", pool.base, "tower-ready").strip(), {})
                T.log("模擬器先備好了")
        except (OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
            sim_drop(pool, e)


def sim_drop(pool, error: Exception) -> None:
    T.log(f"模擬器預備失敗，任務照舊當場建：{error}")
    pool.broken = pool.broken or not pool.swept  # 備好後被任務收尾收掉程序才取用失敗，不算備壞，下次閒著再備
    for udid in filter(None, (pool.ready, pool.base)):
        T.remove(udid, {})
    pool.base = pool.ready = ""


def sim_take(pool, agent, name: str, device: str, runtime: str, env: dict) -> tuple[str, str]:
    if pool.base and not (pool.worker and pool.worker.is_alive()):
        try:
            if pool.key == (device, runtime, agent.developer_dir(env)):
                if not pool.ready:
                    return T.boot(T.simctl("clone", pool.base, "tower-task", env=env).strip(), env), "base"
                T.simctl("bootstatus", pool.ready, "-b", timeout=60, env=env)
                udid, pool.ready = pool.ready, ""
                return udid, "ready"
        except (OSError, subprocess.SubprocessError) as e:
            sim_drop(pool, e)
    return T.boot(agent.create(name, device, runtime, env), env), "new"


SIM_PREFS = {".GlobalPreferences.plist": {"AppleLanguages": '["en-TW","zh-Hant-TW"]', "AppleLocale": '"en_TW"'},
             "com.apple.Accessibility.plist": dict.fromkeys(("AccessibilityEnabled", "ApplicationAccessibilityEnabled", "AutomationEnabled"), "true")}


def sim_create(name: str, device: str, runtime: str, env: dict) -> str:
    udid = T.simctl("create", name, device, runtime, env=env).strip()
    try:
        user = T.security.native_user()
        prefs = Path(user.pw_dir if user else Path.home(), "Library/Developer/CoreSimulator/Devices", udid, "data/Library/Preferences")
        for file, values in SIM_PREFS.items():
            steps = [["-create", "binary1"]] if file == "com.apple.Accessibility.plist" else []
            for args in [*steps, *(["-replace", key, "-json", value] for key, value in values.items())]:
                (check := getattr(T.TASK, "check", lambda: None))()
                cmd, outer = T.security.native_command(user, ["/usr/bin/plutil", *args, str(prefs / file)], {})
                check()
                subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=outer, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        T.log(f"模擬器偏好沒先寫好，由任務補寫：{e}")
    except (T.LeaseLost, T.Unauthorized):  # 失效就不開機了：剛建的這台不留
        T.remove(udid, env)
        raise
    return udid


def sim_recover_desktop() -> str:
    if T.security.disposable_mac() is None:  # 記號在但查不到 VM 身分：共享、登入狀態和密碼都不動，回原因讓 loop 停單，查得到後重啟的 loop 才復原
        return "查不到這台是不是一次性雲端 Mac（kern.hv_vmm_present），確認前不動桌面"
    try:
        with desktop(T.security.checked_job_user(T.security.JOB_USER_NAME), open_desktop=False):
            T.log("領單前收掉了上次沒收完的桌面")
    except (T.Rejected, ImportError, OSError, subprocess.SubprocessError, ValueError, KeyError) as e:
        return str(e) or type(e).__name__
    return ""


def sim_enter_account(user) -> None:  # 上一個 runner 可能被強制結束，任務還用同一個帳號在跑。和任務收尾同一套：拿得到 desktop.lock 才重置，收不掉就留記號，領單前會看到
    try:
        with ExitStack() as stack:
            if T.security.desktop_lock(stack, OSError, lambda: None, wait=False) and not T.security.DESKTOP_ACTIVE.exists():
                stack.enter_context(session(user, "ordinary"))
    except (T.Rejected, OSError, subprocess.SubprocessError, ValueError) as e:
        T.log(f"啟動時沒收乾淨任務帳號：{e}")
