#!/usr/bin/env python3
"""Roa Tower 的發版（雲端端）：把一個專案的原始碼和建置好的靜態網站加密送給 Mini，Mini 審過才存 GitHub、部署 Cloudflare Pages。
tower.py 的 publish、send-media、replies 指令用這支（install.sh 裝在 ~/.roa-tower/release.py）。只用 Python 標準庫、curl、age、openssl。

  tower.py publish <專案> <目錄> [--dist <建置目錄>] [--version <版本>] [--note <說明>] [--production] [--checked]
      沒加 --checked 只跑檔案規則、印出送出前的自查清單（Mini 兩家審查員擋下的條件），不送；照清單查完再加 --checked 送出。
      <目錄> 是原始碼（git repo 就照 git ls-files，否則略過 node_modules、dist 等）；建置目錄預設 <目錄>/dist，要先建置好
      （Mini 不用它：Mini 在沙箱裡從原始碼重建、跑測試，只部署自己建的；送來的 dist 只用來先擋檔案規則）。
      預設只上測試網址。--production：請 Mini 也上正式網址；要那個專案在 Mini 准了才會上，否則照樣只上測試網址
      （Mini 回覆會說）。--preview 是舊寫法，等於預設。送出後 Mini 約 10～40 分鐘內處理。
  tower.py send-media <專案> <影片檔> [--name <檔名>] [--note <說明>]
      把一支介紹影片（mp4：H.264；webm：VP9）加密送給 Mini，Mini 確認真的是影片後放進那個專案的影片資料夾（不覆蓋同名檔），
      再回覆「收到」或沒收的原因（用 replies 看）。發版權綁在哪把 key，影片就只有那把送得出去。
      原始影片上限 94.75 MiB，密文上限 95 MiB。超過上限時會印出壓縮和分段指令。
  tower.py replies [--wait <分鐘>]
      看 Mini 給這台的回覆（發版結果、公告）：驗 Mini 的簽章、用這台的回覆金鑰解開，印出後從 Tower 刪掉（副本留在 ~/.roa-tower/replies/）。
      --wait：還沒有新回覆就每 30 秒再看一次，最多等這麼久（最多 8 分鐘，指令工具的 timeout 設 10 分鐘）。

安全：發版包用 Mini 的 age 公鑰加密，Tower（Cloudflare）只存密文。回覆用這台自己產生的 age 金鑰（~/.roa-tower/reply.key，0600）
加密：公鑰只放在加密的發版包裡給 Mini，Tower 看不到；回覆另有 Mini 的 Ed25519 簽章，驗不過就不採信。
CHECKS 是 Mini 收件時一樣會跑的規則（mini/publish.py 讀同一份），這裡先擋，省得送出去才被退。
REVIEW_BLOCKS 是 Mini 兩家審查員擋下的條件（mini/publish_review.py 的審查提示由它組成），送出前印給這台自查。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from tower_security import bounded_run, open_regular_beneath

PROJECT_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,40}\Z")
VERSION_RE = re.compile(r"\A[0-9A-Za-z][0-9A-Za-z.+_-]{0,39}\Z")
RECIPIENT_RE = re.compile(r"\Aage1[0-9a-z]{58,4000}\Z")  # X25519 是 58 字；新版 age 的後量子金鑰更長
MAX_FILES, MAX_FILE, MAX_TOTAL, MAX_CIPHER = 4000, 16 << 20, 48 << 20, 32 << 20
SKIP_DIRS = {".git", "node_modules", "dist", "release", "shots", ".wrangler", "__pycache__", ".cache"}
# 原始碼裡不收的：CI、git hook、agent 設定、部署設定、秘密；mini/ 和 .gitignore 是 Mini 自己維護的
BLOCK_TOP = {".github", ".gitea", ".forgejo", ".circleci", ".gitlab", ".claude", ".codex", ".gemini", ".agents", ".cursor",
             ".husky", ".githooks", ".devcontainer", ".vscode", ".idea", ".wrangler", "mini", ".git"}
BLOCK_NAMES = {".gitlab-ci.yml", ".pre-commit-config.yaml", ".envrc", ".npmrc", ".yarnrc", ".yarnrc.yml", ".gitmodules",
               ".gitignore", ".gitattributes", "wrangler.toml", "wrangler.json", "wrangler.jsonc", ".mcp.json", "lefthook.yml"}
# agent 的指示檔（任何深度、不分大小寫）：發版分支之後可能有 Mini 的 agent 在上面工作，雲端不能替它寫指示
AGENT_DOCS = {"agents.md", "claude.md", "gemini.md", "codex.md", "copilot-instructions.md", ".cursorrules", ".windsurfrules",
              ".clinerules", ".aider.conf.yml", "claude.local.md"}
BLOCK_SUFFIX = (".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".age")
LIFECYCLE = {"preinstall", "install", "postinstall", "prepare", "preprepare", "postprepare", "prepack", "postpack",
             "prepublish", "prepublishOnly", "publish", "postpublish", "dependencies"}
DIST_EXT = {".html", ".js", ".mjs", ".css", ".json", ".map", ".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif", ".svg", ".ico",
            ".mp3", ".ogg", ".wav", ".m4a", ".aac", ".flac", ".woff", ".woff2", ".ttf", ".otf", ".glb", ".gltf", ".bin", ".txt",
            ".webmanifest", ".xml"}
DIST_BLOCK = {"_worker.js", "_routes.json", "_headers", "_redirects", "functions"}  # Pages 會當成伺服器程式或設定
PART_RE = re.compile(r"\A[^\x00-\x1f\x7f/\\]{1,120}\Z")
MEDIA_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,79}\.(mp4|webm)\Z")  # Mini 也用這份核對檔名
MAX_MEDIA_CIPHER = 95 << 20  # Tower 的 media 上限（worker/src/index.ts MEDIA_MAX_BYTES）
MAX_MEDIA = MAX_MEDIA_CIPHER - (256 << 10)  # 留 256 KiB 給 header 與 age 的開銷
SHRINK = ("原始影片上限 94.75 MiB，密文上限 95 MiB。可先壓成 720p：\n"
          "  ffmpeg -i in.mp4 -vf scale=-2:720 -c:v libx264 -preset slow -crf 26 -c:a aac -b:a 128k -movflags +faststart out.mp4\n"
          "還太大就把 -crf 調高（28、30），或改用兩段式設定視訊位元率（以下用 6000k 示範，轉完再確認大小）：\n"
          "  ffmpeg -y -i in.mp4 -vf scale=-2:720 -c:v libx264 -b:v 6000k -pass 1 -an -f null /dev/null && \\\n"
          "  ffmpeg -i in.mp4 -vf scale=-2:720 -c:v libx264 -b:v 6000k -pass 2 -c:a aac -b:a 128k -movflags +faststart out.mp4\n"
          "要保留原畫質可分段送（檔名帶 -part0、-part1…）。Mini 需按段號手動用 ffmpeg concat 接回：\n"
          "  ffmpeg -i in.mp4 -c copy -f segment -segment_time 60 -reset_timestamps 1 in-part%d.mp4")
# Mini 兩家審查員擋下（block）的條件：mini/publish_review.py 的 REVIEW_PROMPT 直接用這份組成（tests/test_publish.py 核對），
# 改這裡就是改審查條件。publish 送出前印成自查清單。
REVIEW_BLOCKS = (
    "秘密、token、私鑰、密碼、個資（即使看起來是假的或測試用）",
    "會在 Mini 或 CI 上自動執行的東西：CI 設定、git hook、agent 設定或指示（CLAUDE.md、AGENTS.md 等加了叫 agent 執行指令、讀取秘密、\n"
    "  連到外部、放寬規則的內容）、建置或測試腳本加了連網、讀家目錄、讀環境變數、下載並執行程式、刪檔",
    "遊戲程式把資料送到外部或載入外部程式（fetch／XHR／WebSocket／sendBeacon 到外部網址、外部 script、eval／new Function 跑字串）、\n"
    "  挖礦、混淆過看不懂的大段程式、和遊戲無關的追蹤",
    "package.json 或 lock 檔換成來路不明的套件或網址",
)
# 實際被擋過的寫法（只是例子，判準照 REVIEW_BLOCKS）
REVIEW_SEEN = (
    "build.mjs 新增刪 dist-test/ 的程式（建置腳本刪檔）",
    "`--serve --test` 開的伺服器沒綁 127.0.0.1（測試腳本聽非本機位址，算連網）",
)


def checklist() -> str:
    """送出前的自查清單：審查員擋下的條件（REVIEW_BLOCKS）加上實際被擋過的例子。"""
    return ("Mini 的兩家審查員會看這版和上一版的完整差異（含建置、測試腳本、package-lock.json），有下面任何一項就整包退回：\n"
            + "".join(f"- {b}\n" for b in REVIEW_BLOCKS) + "實際被擋過的例子：\n" + "".join(f"- {s}\n" for s in REVIEW_SEEN))


def excluded(rel: list[str]) -> str | None:
    """原始碼裡 Mini 不收的路徑（rel 是 source/ 之後的各段）：回原因。雲端送出前略過這些，Mini 收到就整包退回。"""
    low = [p.lower() for p in rel]
    name = low[-1]
    if low[0] in BLOCK_TOP or any(p in BLOCK_TOP - {"mini"} for p in low):
        return f"不收 {rel[0]}/（CI、hook、agent 或 Mini 自己的設定）"
    if name in AGENT_DOCS:
        return "不收 agent 的指示檔（AGENTS.md、CLAUDE.md、GEMINI.md 等；打包時自動略過）"
    if name in BLOCK_NAMES or name.startswith(".env") or name.endswith(BLOCK_SUFFIX) or name.startswith(("id_rsa", "id_ed25519")):
        return "不收這種檔（CI、hook、部署設定或可能是秘密）"
    return None


BAD_VER_PREFIX = ("http:", "https:", "file:", "git:", "git+", "github:", "gitlab:", "bitbucket:", "ssh:")


def _bad_lock_urls(doc) -> list[str]:
    if not isinstance(doc, dict):
        return ["不是物件"]
    bad = []
    for root_key in ("packages", "dependencies"):
        sec = doc.get(root_key)
        if sec is None:
            continue
        if not isinstance(sec, dict):
            bad.append(f"{root_key} 不是物件")
            continue
        stack = [(root_key == "packages", sec)]
        while stack:
            is_pkgs, cur = stack.pop()
            for key, pkg in cur.items():
                if is_pkgs and key == "":
                    continue
                if not isinstance(pkg, dict):
                    bad.append(f"{key} 不是物件")
                    continue
                if pkg.get("link"):
                    bad.append(f"{key} 不收 link")
                url = pkg.get("resolved")
                if url is not None:
                    if not (isinstance(url, str) and url.startswith("https://registry.npmjs.org/")):
                        bad.append(str(url)[:120])
                elif not pkg.get("inBundle") and not pkg.get("bundled"):
                    bad.append(f"{key} 缺少 resolved")
                ver = pkg.get("version")
                if ver is not None and (not isinstance(ver, str) or "://" in ver or ver.lower().startswith(BAD_VER_PREFIX)):
                    bad.append(str(ver)[:120])
                deps = pkg.get("dependencies")
                if deps is not None and not is_pkgs:
                    if isinstance(deps, dict):
                        stack.append((False, deps))
                    else:
                        bad.append(f"{key}.dependencies 不是物件")
    return bad


def member_text(tar: tarfile.TarFile, path: str) -> str:
    """pack() 只放一般檔；拿不到內容（不是一般檔）就當錯，不當成空的放過檢查。"""
    f = tar.extractfile(path)
    if f is None:
        raise ValueError(f"{path} 不是一般檔")
    return f.read().decode()


def problems(entries: list[tuple[str, int]], read) -> list[str]:
    """entries：(source/… 或 dist/… 的路徑, 大小)；read(path) 回內容（只讀 package.json、lock 檔）。回傳擋下的原因，空的就是過。"""
    out, total, names, dirs = [], 0, set(), set()
    if len(entries) > MAX_FILES:
        out.append(f"檔案 {len(entries)} 個，超過 {MAX_FILES}")
    for path, size in entries:
        parts = path.split("/")
        total += size
        if len(parts) < 2 or parts[0] not in ("source", "dist") or len(parts) > 30 or not all(
                PART_RE.match(p) and p not in (".", "..") and p == p.strip() for p in parts):
            out.append(f"{path}：路徑不合法")
            continue
        key, parents = path.lower(), {"/".join(parts[:i]).lower() for i in range(1, len(parts))}
        if key in names or key in dirs or parents & names:
            out.append(f"{path}：大小寫重複或檔名和目錄衝突")
        names.add(key)
        dirs |= parents
        rel, name, name_low = parts[1:], parts[-1], parts[-1].lower()
        if size < 0 or size > MAX_FILE:
            out.append(f"{path}：{size} bytes，單檔上限 {MAX_FILE}")
            continue
        if parts[0] == "source":
            if why := excluded(rel):
                out.append(f"{path}：{why}")
            elif name_low in ("package.json", "package-lock.json", "npm-shrinkwrap.json"):
                try:
                    doc = json.loads(read(path))
                except (ValueError, OSError):
                    out.append(f"{path}：不是合法的 JSON")
                    continue
                if name_low == "package.json":
                    scripts = doc.get("scripts") if isinstance(doc, dict) else None
                    if not isinstance(doc, dict) or (scripts is not None and not isinstance(scripts, dict)):
                        out.append(f"{path}：不是合法的 JSON")
                        continue
                    if bad := sorted(set(scripts or {}) & LIFECYCLE):
                        out.append(f"{path}：不收安裝時自動執行的 scripts（{', '.join(bad)}）")
                elif bad := _bad_lock_urls(doc):
                    out.append(f"{path}：只收 registry.npmjs.org 的套件來源（{', '.join(bad[:5])}）")
        else:
            if rel[0].lower() in DIST_BLOCK or name_low in DIST_BLOCK:
                out.append(f"{path}：建置產物不收 {name}（Pages 會當成伺服器程式或站台設定，Mini 自己加 _headers）")
            elif Path(name).suffix.lower() not in DIST_EXT:
                out.append(f"{path}：建置產物只收靜態檔（{Path(name).suffix or '沒有副檔名'} 不在白名單）")
    if total > MAX_TOTAL:
        out.append(f"總共 {total} bytes，上限 {MAX_TOTAL}")
    if not any(p == "dist/index.html" for p, _ in entries):
        out.append("建置產物沒有 index.html（先建置，或用 --dist 指定建置目錄）")
    if not any(p.startswith("source/") for p, _ in entries):
        out.append("沒有原始碼")
    return out


def source_files(root: Path, dist: Path) -> list[Path]:
    """git repo 照 git ls-files（含沒追蹤、沒被 .gitignore 的）；不是 git repo 就走目錄、略過 SKIP_DIRS。"""
    if any(os.path.lexists(base / ".git") for base in (root, *root.parents)):
        try:
            listed = bounded_run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root, check=True,
                                 limit=MAX_FILES * 4096, timeout=60).stdout.decode().split("\0")
            files = [root / p for p in listed if p]
        except (OSError, subprocess.SubprocessError) as error:
            stderr = getattr(error, "stderr", None) or b""
            detail = stderr.decode(errors="replace").strip()[:200]
            message = "tower: git ls-files 失敗，停止打包"
            raise SystemExit(f"{message}：{detail}" if detail else message) from None
    else:
        files = []
        for d, dirs, names in os.walk(root):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            files += [Path(d, f) for f in names]
    return sorted(p for p in files if (p.is_symlink() or p.is_file()) and dist not in p.parents and p.name != ".DS_Store")


def pack(root: Path, dist: Path) -> tuple[bytes, list[tuple[str, int]]]:
    members, skipped = [], []
    for p in source_files(root, dist):
        rel = p.relative_to(root).as_posix()
        (skipped if excluded(rel.split("/")) else members).append((f"source/{rel}", p))
    if skipped:
        print(f"tower: 略過 {len(skipped)} 個 Mini 不收的檔（CI、hook、agent 設定、.gitignore、秘密類）：" +
              "、".join(n[len("source/"):] for n, _ in skipped[:15]) + ("…" if len(skipped) > 15 else ""))
    if dist.is_symlink():
        raise SystemExit("tower: 建置目錄不能是符號連結")
    members += [(f"dist/{p.relative_to(dist).as_posix()}", p) for p in sorted(dist.rglob("*"))
                if (p.is_symlink() or p.is_file()) and p.name != ".DS_Store"]
    raw, entries = io.BytesIO(), []
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, path in members:
            base = dist if name.startswith("dist/") else root
            info = tarfile.TarInfo(name)
            try:
                with open_regular_beneath(base, path.relative_to(base)) as stream:
                    info.size = os.fstat(stream.fileno()).st_size
                    tar.addfile(info, stream)
                    entries.append((name, info.size))
            except (OSError, ValueError) as error:
                raise SystemExit(f"tower: 不收符號連結或讀不到的檔案：{name}") from error
    return raw.getvalue(), entries


def reply_recipient(tower) -> str:
    key = tower.HOME / "reply.key"
    if not key.exists():
        tower.HOME.mkdir(parents=True, exist_ok=True)
        made = subprocess.run(["age-keygen"], capture_output=True, text=True, timeout=30)
        if made.returncode:
            raise SystemExit("tower: age-keygen 失敗：" + made.stderr[:200])
        tower.write_private(key, made.stdout)
    done = subprocess.run(["age-keygen", "-y", str(key)], capture_output=True, text=True, timeout=30)
    recipient = done.stdout.strip()
    if done.returncode or not RECIPIENT_RE.match(recipient):
        raise SystemExit("tower: 讀不出回覆金鑰的公鑰（~/.roa-tower/reply.key）")
    return recipient


def publish(tower, args: list[str]) -> int:
    opts = {"--dist": None, "--version": None, "--note": ""}
    production, checked, pos, i = False, False, [], 0
    while i < len(args):
        if args[i] in opts and i + 1 < len(args):
            opts[args[i]], i = args[i + 1], i + 2
        elif args[i] == "--checked":
            checked, i = True, i + 1
        elif args[i] in ("--preview", "--production"):
            production, i = args[i] == "--production", i + 1
        else:
            pos, i = [*pos, args[i]], i + 1
    if len(pos) != 2 or not PROJECT_RE.match(pos[0]):
        print(__doc__, file=sys.stderr)
        return 2
    if code := tower.prereqs():
        return code
    project, root = pos[0], Path(pos[1]).resolve()
    dist = Path(opts["--dist"]).absolute() if opts["--dist"] else root / "dist"
    if not root.is_dir() or not dist.is_dir():
        print(f"tower: 找不到 {root} 或建置目錄 {dist}（先建置）", file=sys.stderr)
        return 2
    version = opts["--version"]
    if not version and (root / "package.json").exists():
        with open_regular_beneath(root, Path("package.json")) as stream:
            version = str(json.load(stream).get("version") or "")
    if not version or not VERSION_RE.match(version):
        print("tower: 要版本號（--version，或 package.json 的 version）", file=sys.stderr)
        return 2
    payload, entries = pack(root, dist)
    with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
        found = problems(entries, lambda p: member_text(tar, p))
    if found:
        print("tower: 這些 Mini 不會收，先改掉再發：\n- " + "\n- ".join(found[:30]), file=sys.stderr)
        return 1
    if not checked:
        print("tower: 還沒送出。請照清單自查。重送會沿用未改段落的判決，同專案連退 3 包就停送。\n" + checklist()
              + "查完、改掉有問題的地方，再加 --checked 跑同一個指令送出。")
        return 3
    header = {"kind": "release", "project": project, "version": version, "deploy": "production" if production else "preview",
              "note": opts["--note"][:2000], "host": tower.host_id(), "reply_to": reply_recipient(tower), "files": len(entries),
              "sent_at": tower.now().isoformat(timespec="seconds"), "log_sha256": hashlib.sha256(payload).hexdigest()}
    sealed = tower.seal(header, payload)
    if len(sealed) > MAX_CIPHER:
        print(f"tower: 加密後 {len(sealed)} bytes，超過 Tower 單包上限 {MAX_CIPHER}", file=sys.stderr)
        return 1
    code, text = tower.call("POST", "/v1/upload/release", sealed, timeout=600)
    if code != 201:
        print(f"tower: 送不出去 HTTP {code} {text[:300]!r}", file=sys.stderr)
        return 1
    blob = json.loads(text)["id"]
    tower.log(f"發版送出 {project} {version}（{len(entries)} 個檔，{len(sealed)} bytes）：{blob}")
    print(f"tower: 已加密送出 {project} {version}（{len(entries)} 個檔，{len(sealed)} bytes），編號 {blob}。")
    print(f"下一步：Mini 約 10～30 分鐘內審核、存 GitHub、部署；執行 `{sys.executable} {Path(tower.__file__).resolve()} replies --wait 8`"
          " 看結果。尚無回覆或只收到「審核中」就再查。收到「停送」等 Mini 通知恢復，其他退件照原因修正。已上線、已上測試網址或 Mini 發不出去都不用重送。")
    return 0


def send_media(tower, args: list[str]) -> int:
    """tower.py send-media：一支影片加密送給 Mini（Mini 用 ffprobe 核對後放進專案的影片資料夾，回覆收到或原因）。"""
    opts, pos, i = {"--name": None, "--note": ""}, [], 0
    while i < len(args):
        if args[i] in opts and i + 1 < len(args):
            opts[args[i]], i = args[i + 1], i + 2
        else:
            pos, i = [*pos, args[i]], i + 1
    if len(pos) != 2 or not PROJECT_RE.match(pos[0]):
        print(__doc__, file=sys.stderr)
        return 2
    if code := tower.prereqs():
        return code
    project, path = pos[0], Path(pos[1])
    name = opts["--name"] or path.name
    if not MEDIA_NAME_RE.match(name):
        print(f"tower: 檔名 {name[:100]!r} 不行：只收英數、. _ -，副檔名 .mp4 或 .webm（用 --name 另取）", file=sys.stderr)
        return 2
    try:
        with open_regular_beneath(path.absolute().parent, Path(path.name)) as stream:
            data = stream.read(MAX_MEDIA + 1)
    except (OSError, ValueError):
        print(f"tower: 讀不到 {path}（要是一般檔，不收符號連結）", file=sys.stderr)
        return 2
    if len(data) > MAX_MEDIA:
        print(f"tower: {path.name} 超過 {MAX_MEDIA} bytes，Tower 單包放不下。{SHRINK}", file=sys.stderr)
        return 1
    header = {"kind": "media", "project": project, "name": name, "bytes": len(data), "note": opts["--note"][:500],
              "host": tower.host_id(), "reply_to": reply_recipient(tower), "sent_at": tower.now().isoformat(timespec="seconds"),
              "log_sha256": hashlib.sha256(data).hexdigest()}
    try:
        sealed = tower.seal(header, data)
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"tower: 影片加密失敗：{error}", file=sys.stderr)
        return 1
    if len(sealed) > MAX_MEDIA_CIPHER:
        print(f"tower: 加密後 {len(sealed)} bytes，超過 Tower 影片上限 {MAX_MEDIA_CIPHER}。{SHRINK}", file=sys.stderr)
        return 1
    code, text = tower.call("POST", "/v1/upload/media", sealed, timeout=600)
    if code != 201:
        hint = "（發版權沒綁在這把 key：影片只收綁了這個專案的那一把）" if b"release_key_not_bound" in text else ""
        print(f"tower: 送不出去 HTTP {code} {text[:300]!r}{hint}", file=sys.stderr)
        return 1
    blob = json.loads(text)["id"]
    tower.log(f"影片送出 {project} {name}（{len(data)} bytes）：{blob}")
    print(f"tower: 已加密送出影片 {name}（{len(data)} bytes），編號 {blob}。")
    print(f"下一步：Mini 約 10 分鐘內收；執行 `{sys.executable} {Path(tower.__file__).resolve()} replies --wait 8` 看「收到」或沒收的原因。")
    return 0


def open_notice(tower, path: Path) -> dict:
    """解開、驗簽一則回覆；不對丟 ValueError。"""
    done = subprocess.run(["age", "-d", "-i", str(tower.HOME / "reply.key"), str(path)], capture_output=True, timeout=60)
    if done.returncode:
        raise ValueError("解不開（不是給這台的）")
    data = json.loads(done.stdout)
    notice, sig = data["notice"], base64.b64decode(data["sig"], validate=True)
    if not isinstance(notice, dict) or not tower.signed_by_mini(tower.canonical(notice), sig):
        raise ValueError("Mini 的簽章不對，不採信")
    if notice.get("to") != tower.host_id():
        raise ValueError("收件的不是這台")
    return notice


def show(notice: dict) -> str:
    lines = [f"[{notice.get('at')}] {notice.get('title') or notice.get('kind')}"]
    lines += [str(notice["text"])] if notice.get("text") else []
    lines += [f"- {r}" for r in notice.get("reasons") or []]
    lines += [f"{k}：{v}" for k, v in (notice.get("links") or {}).items()]
    return "\n".join(lines)


def replies(tower, args: list[str]) -> int:
    wait = min(float(args[args.index("--wait") + 1]), 8) * 60 if "--wait" in args else 0
    if code := tower.prereqs():
        return code
    if not (tower.HOME / "reply.key").exists():
        print("tower: 這台還沒發過版或送過影片，沒有回覆金鑰，也就沒有回覆。")
        return 0
    deadline, got = time.monotonic() + wait, set()
    keep = tower.HOME / "replies"
    undecoded_suffix = ".undecoded.age"
    unreadable = (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError)

    def save_notice(notice_id: str, notice: dict) -> None:
        keep.mkdir(parents=True, exist_ok=True)
        (keep / (notice_id + ".json")).write_text(json.dumps(notice, ensure_ascii=False, indent=1))
        print(show(notice), end="\n\n")
        got.add(notice_id)

    for saved in sorted(keep.glob("*" + undecoded_suffix)):
        try:
            notice = open_notice(tower, saved)
        except unreadable:
            continue
        save_notice(saved.name.removesuffix(undecoded_suffix), notice)
        saved.unlink(missing_ok=True)

    while True:
        code, reply = tower.call_json("GET", f"/v1/notices?host={tower.host_id()}")
        if code != 200:
            print(f"tower: 讀不到回覆 HTTP {code} {reply}", file=sys.stderr)
            return 1
        for item in reply.get("items") or []:
            url = "/v1/notices/" + item["id"]
            notice_id = item["id"].rsplit("/", 1)[-1]
            if notice_id in got:
                tower.call("DELETE", url)
                continue
            with tempfile.TemporaryDirectory(dir=tower.HOME) as tmp:
                path = Path(tmp, "notice.age")
                code, _ = tower.call("GET", url, out=path)
                if code != 200:
                    print(f"tower: 下載回覆失敗 HTTP {code}，保留等下次重試", file=sys.stderr)
                    continue
                try:
                    notice = open_notice(tower, path)
                except unreadable as e:
                    saved = keep / (notice_id + undecoded_suffix)
                    try:
                        keep.mkdir(parents=True, exist_ok=True)
                        if not saved.exists():
                            path.replace(saved)
                            print(f"tower: 無法讀取回覆（{e}），原檔已保留在 {saved}")
                        elif saved.read_bytes() != path.read_bytes():
                            continue
                    except OSError as err:
                        print(f"tower: 無法保存回覆（{err}），保留在伺服器", file=sys.stderr)
                        continue
                    notice = None
            if notice:
                save_notice(notice_id, notice)
            tower.call("DELETE", url)
        if got or time.monotonic() >= deadline:
            break
        time.sleep(30)
    if not got:
        print("tower: 還沒有新回覆（Mini 約每 10 分鐘收一次；之後再跑一次 replies）。")
    return 0


if __name__ == "__main__":
    sys.exit("用 tower.py publish／send-media／replies 呼叫這支")
