"""一次性雲端 Mac 替任務帳號開自己的桌面（body.desktop），做完登出；從 tower_agent.py 拆出來（檔案行數上限），不單獨執行。
和 tower.py 放同一個目錄，由 tower_agent.py 的 desktop() 載入。T 是 tower.py 模組。"""
from __future__ import annotations

import ctypes
import ctypes.util
import hashlib
import os
import secrets
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

T: Any = None  # 載入這支的 tower.py 模組（tower_agent.py 的 desktop() 設）
SHARING = "com.apple.screensharing"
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


def _as_job(user, *argv: str) -> int:
    cmd, env = T.security.native_command(user, list(argv), {}, cwd=user.pw_dir)
    return subprocess.run(cmd, env=env, capture_output=True, timeout=60).returncode


def _launchctl(*argv: str) -> bool:
    status = subprocess.run(["/usr/bin/sudo", "-n", "/bin/launchctl", *argv], capture_output=True, timeout=30).returncode
    if argv[0] == "print" and status not in (0, 112):
        raise OSError(f"launchctl {' '.join(argv)} 回傳 {status}")
    return status == 0


def _wait(test, seconds: float | None = None) -> Any:
    end = time.monotonic() + (DESKTOP_SECONDS if seconds is None else seconds)
    while not (ok := test()) and time.monotonic() < end:
        time.sleep(0.5)
    return ok


def _set_password(user, password: str) -> None:
    T.security._root("/usr/bin/dscl", ".", stdin=f"passwd /Users/{user.pw_name} {password}\nquit\n")  # 走 stdin，ps 看不到


def _aes_ecb(key: bytes, data: bytes) -> bytes:
    crypt, out, moved = ctypes.CDLL("/usr/lib/libSystem.B.dylib").CCCrypt, ctypes.create_string_buffer(len(data)), ctypes.c_size_t()
    crypt.argtypes = [*[ctypes.c_uint32] * 3, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t,
                      ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    if crypt(0, 0, 2, key, len(key), None, data, len(data), out, len(data), ctypes.byref(moved)):
        raise OSError("AES 加密失敗")
    return out.raw


def sharing_login(sock, name: str, password: str) -> None:
    """RFB 的 Apple 帳號登入（安全類型 30：DH、AES-128-ECB）。不是主控台那個人登入時，macOS 開一個他自己的 session。"""
    def read(count: int) -> bytes:
        data = b""
        while len(data) < count:
            if not (more := sock.recv(count - len(data))):
                raise OSError("螢幕共享斷線")
            data += more
        return data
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
    sock.sendall(_aes_ecb(key, block) + pow(generator, mine, prime).to_bytes(size, "big"))
    if any(read(4)):
        raise OSError("任務帳號登不進螢幕共享")
    sock.sendall(b"\0")
    read(24)


def _sharing_socket():
    """服務剛關過時，bootstrap 要重試，port 也晚一點才開始聽。"""
    _launchctl("bootstrap", "system", f"/System/Library/LaunchDaemons/{SHARING}.plist")
    with suppress(OSError):
        return socket.create_connection(("127.0.0.1", SHARING_PORT), 5)
    return None


def _sharing_off() -> None:
    _launchctl("bootout", f"system/{SHARING}")  # launchd 不是馬上收完，port 晚一點才放，所以等到沒人在聽
    if not _launchctl("disable", f"system/{SHARING}") or not _wait(lambda: SHARING_PORT not in T.security._guarded_ports()):
        raise OSError("螢幕共享關不掉")
    T.security.guard_sharing(SHARING_PORT, False)  # 確認沒人在聽才放開


def _logout(user) -> None:
    gui = f"gui/{user.pw_uid}"

    def logout() -> bool:
        _launchctl("bootout", gui)
        return not _launchctl("print", gui)

    if _launchctl("print", gui) and not _wait(logout, 30):
        raise OSError("任務帳號的桌面收不掉")


def _desktop_on(user, reset_password) -> None:
    for key in SEEN:
        _as_job(user, "/usr/bin/defaults", "write", "com.apple.SetupAssistant", key, "-bool", "true")
    for key, field in (("LastSeenCloudProductVersion", "-productVersion"), ("LastSeenBuddyBuildVersion", "-buildVersion")):
        seen = subprocess.run(["/usr/bin/sw_vers", field], capture_output=True, text=True, timeout=30).stdout.strip()
        _as_job(user, "/usr/bin/defaults", "write", "com.apple.SetupAssistant", key, "-string", seen)
    _as_job(user, "/usr/bin/touch", f"{user.pw_dir}/.skipbuddy")  # 第一次登入前就要有，否則設定輔助程式擋著，Dock 不會起來
    _as_job(user, "/usr/bin/defaults", "-currentHost", "write", "com.apple.screensaver", "idleTime", "-int", "0")
    T.security._root("/usr/sbin/dseditgroup", "-o", "edit", "-a", user.pw_name, "-t", "user", "com.apple.access_screensharing")
    with ExitStack() as stack:
        password = secrets.token_hex(16)
        try:
            T.security.guard_sharing(SHARING_PORT, True)  # 先擋住本機以外的連線，才設密碼、開共享
            _set_password(user, password)
            _launchctl("enable", f"system/{SHARING}")
            if not (sock := _wait(_sharing_socket, 30)):
                raise OSError("螢幕共享開不起來")
            stack.enter_context(sock)
            sock.settimeout(DESKTOP_SECONDS)
            sharing_login(sock, user.pw_name, password)
        finally:
            reset_password()
        if not _wait(lambda: _as_job(user, "/usr/bin/pgrep", "-u", str(user.pw_uid), "-x", "Dock") == 0):
            raise OSError("任務帳號登入了，桌面沒起來")
    _sharing_off()  # 畫面留著，port 不留


@contextmanager
def desktop(user, *, open_desktop: bool = True):
    """清理上次的桌面。需要桌面時另開，做完登出。桌面和螢幕共享是整台的狀態：開到收完都拿著各安裝共用的鎖。"""
    if os.environ.get("TOWER_JOB_USER") or not T.security.disposable_mac():
        raise T.Rejected("只有一次性雲端 Mac 的自建任務帳號能開桌面")
    with ExitStack() as stack:
        T.security.desktop_lock(stack, T.Rejected)
        with _session(user, open_desktop):
            yield


@contextmanager
def _session(user, open_desktop: bool):
    marker = T.security.DESKTOP_ACTIVE  # 0600 的空檔：關共享、登出、換密碼都確認做完才刪
    marked = password_reset = False

    def reset_password() -> None:
        nonlocal password_reset
        _set_password(user, secrets.token_hex(32))
        password_reset = True

    def cleanup() -> None:
        active, failed = marker.exists(), []
        steps = [("關閉螢幕共享", _sharing_off), ("登出任務帳號", lambda: _logout(user))]
        if active and not password_reset:
            steps.append(("輪替任務帳號密碼", reset_password))
        for name, action in steps:
            try:
                action()
            except (OSError, subprocess.SubprocessError, ValueError) as e:
                failed.append(f"{name}：{e}")
        if failed:
            T.log(f"任務帳號的桌面沒收完：{'；'.join(failed)}")
            raise OSError("；".join(failed))
        if active:
            marker.unlink()

    screens = ExitStack()  # 登出後才收虛擬螢幕
    try:
        if open_desktop or marker.exists():
            cleanup()
        if open_desktop:
            marker.touch(mode=0o600, exist_ok=False)
            marked, password_reset = True, False
            began = time.monotonic()
            screens.enter_context(_big_screen())
            _desktop_on(user, reset_password)
            T.log(f"任務帳號的桌面開好了（{time.monotonic() - began:.1f} 秒）")
    except (OSError, subprocess.SubprocessError, ValueError, struct.error) as e:
        if marked:
            with screens, suppress(OSError, subprocess.SubprocessError):
                cleanup()
        action = "任務帳號的桌面開不起來" if open_desktop else "上次的桌面收不掉"
        raise T.Rejected(f"{action}：{e}"[:300]) from e
    try:
        yield
    finally:
        if open_desktop:
            with screens:
                cleanup()
