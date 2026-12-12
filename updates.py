"""Explicit, checksum-verified updates from this plugin's GitHub releases."""

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
from threading import Lock
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parent
UPDATE = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "agy-usage" / "update"
REPO = "bai-b/antigravity-usage"
VERSION = re.compile(r"\d+\.\d+\.\d+\Z")
UPDATE_LOCK = Lock()
# Each forward or rollback attempt has a 95-second install and 18-second verification.
UPDATE_RECOVERY_AFTER = 300
INSTALLED_MARKER = Path.home() / ".gemini" / "config" / "plugins" / "agy-usage" / ".agy-usage-release"
LOCAL_LOCK = Path.home() / ".gemini" / "config" / "plugins" / "agy-usage" / ".agy-usage-local-lock"


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        allowed = url.hostname in ("github.com", "api.github.com") or (url.hostname or "").endswith(".githubusercontent.com")
        if url.scheme != "https" or not allowed or url.username or url.password:
            raise ValueError("GitHub 返回了未知的下载地址")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, limit):
    request = Request(url, headers={"User-Agent": "Antigravity-Usage-Updater"})
    with build_opener(ProxyHandler({}), ReleaseRedirect()).open(request, timeout=12) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("GitHub 下载文件超过大小限制")
    return data


def progress(state=None, **values):
    file = UPDATE / "state.json"
    if state is None:
        try:
            result = json.loads(file.read_bytes())
            if not isinstance(result, dict):
                return {}
            if result.get("state") == "installing" and time.time() - file.stat().st_mtime >= UPDATE_RECOVERY_AFTER:
                version = result.get("version")
                if isinstance(version, str) and installed_version() == version and ready():
                    return {"state": "installed", "version": version}
                return {"state": "failed", "error": "上次更新中断，可重新检查并安装。"}
            return result
        except (OSError, ValueError):
            return {}
    UPDATE.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=UPDATE, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(json.dumps({"state": state, **values}).encode())
    try:
        temp.replace(file)
    finally:
        temp.unlink(missing_ok=True)


def latest_release():
    release = json.loads(download(f"https://api.github.com/repos/{REPO}/releases/latest", 512_000))
    latest = str(release.get("tag_name", "")).lstrip("vV")
    if not VERSION.fullmatch(latest):
        raise ValueError("无法识别 GitHub 版本标签")
    basename = f"antigravity-usage-{latest}-win-x64.zip"
    entries = {item["name"]: item for item in release.get("assets", [])}
    if basename not in entries or basename + ".sha256" not in entries:
        raise ValueError("该版本缺少 Windows 安装包或校验文件")
    current = json.loads((ROOT / "plugin.json").read_bytes())["version"]
    return {"current": current, "latest": latest, "asset": basename, "tag": release["tag_name"],
            "digest": entries[basename].get("digest"), "available": tuple(map(int, latest.split("."))) > tuple(map(int, current.split(".")))}


def unpack(data, target, release):
    prefix = release["asset"].removesuffix(".zip")
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 1000 or sum(item.file_size for item in entries) > 60 * 1024 * 1024:
            raise ValueError("安装包内容超过大小限制")
        seen = set()
        for item in entries:
            path = PurePosixPath(item.filename)
            if (not path.parts or path.parts[0] != prefix or any(x in (".", "..") or x.rstrip(". ") != x
                    or any(c in x for c in '\\:*?"<>|') for x in path.parts)
                    or stat.S_ISLNK(item.external_attr >> 16) or item.filename.casefold() in seen):
                raise ValueError("安装包含无效文件路径")
            seen.add(item.filename.casefold())
        info = json.loads(archive.read(prefix + "/plugin.json"))
        if info.get("name") != "agy-usage" or info.get("version") != release["latest"]:
            raise ValueError("安装包版本与发布信息不符")
        if not {f"{prefix}/runtime/python.exe", f"{prefix}/install.py"} <= set(archive.namelist()):
            raise ValueError("安装包缺少运行环境或安装程序")
        composer_src = archive.read(f"{prefix}/composer_status.py").decode("utf-8", "ignore") if f"{prefix}/composer_status.py" in archive.namelist() else ""
        usage_src = archive.read(f"{prefix}/usage.py").decode("utf-8", "ignore") if f"{prefix}/usage.py" in archive.namelist() else ""
        if "httpPort" not in composer_src or 'info.get("httpPort")' not in usage_src:
            raise ValueError("上游新版本尚未适配 Antigravity 2.40+ 的 HTTP 窗口协议，已阻止覆盖本地修复")
        archive.extractall(target)
    return target / prefix


def ready():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as channel:
            channel.settimeout(.6)
            channel.connect(("127.0.0.1", 43827))
            channel.send(b"agy-usage:ping")
            return channel.recv(64) == b"agy-usage:ready"
    except OSError:
        return False


def run_install(folder):
    subprocess.run([str(folder / "runtime" / "python.exe"), "-X", "utf8", "-B", str(folder / "install.py"), "install"],
                   cwd=folder, timeout=95, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def installed_version():
    try:
        return INSTALLED_MARKER.read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None


def verify_install(version):
    deadline = time.monotonic() + 18
    while time.monotonic() < deadline:
        if installed_version() == version and ready():
            return
        time.sleep(.4)
    raise OSError("更新后未能连接当前 Antigravity 窗口")


def apply_update(incoming, backup):
    release = json.loads((incoming / "plugin.json").read_bytes())
    version = release["version"]
    try:
        run_install(incoming)
        verify_install(version)
        progress("installed", version=version)
    except (OSError, subprocess.SubprocessError):
        try:
            run_install(backup)
            verify_install(json.loads((backup / "plugin.json").read_bytes())["version"])
            progress("rolled-back", version=version)
        except (OSError, subprocess.SubprocessError):
            progress("failed", error="新版启动失败，旧版备份仍在本机更新目录。")


def update_action(action, expected=None):
    if action == "update-check":
        try:
            return latest_release() | {"update": progress()}
        except (OSError, ValueError, KeyError, TypeError):
            return {"error": "暂时无法从 GitHub 检查更新。"}
    if LOCAL_LOCK.is_file():
        return {"error": "当前已启用本地优化锁（.agy-usage-local-lock），已阻止自动覆盖。如需升级到上游版，请先删除该文件。"}
    if not UPDATE_LOCK.acquire(blocking=False):
        return {"error": "正在准备另一项更新。"}
    try:
        release = latest_release()
        if not release["available"] or expected != release["latest"] or not ready():
            return {"error": "版本或窗口状态已变化，请重新检查更新。"}
        root = UPDATE / "job"
        if progress().get("state") == "installing":
            return {"error": "正在应用上一项更新。"}
        if root.exists():
            root = root.resolve(strict=True)
            if root.parent != UPDATE.resolve(strict=True) or root.name != "job":
                return {"error": "本机更新目录位置异常。"}
            shutil.rmtree(root)
        root.mkdir(parents=True)
        base = f"https://github.com/{REPO}/releases/download/{release['tag']}/{release['asset']}"
        checksum = download(base + ".sha256", 4096).decode("ascii").split()
        if len(checksum) != 2 or not re.fullmatch(r"[a-fA-F0-9]{64}", checksum[0]) or checksum[1].lstrip("*") != release["asset"]:
            raise ValueError("校验文件格式有误")
        data = download(base, 32 * 1024 * 1024)
        digest = sha256(data).hexdigest()
        if digest != checksum[0].lower() or release["digest"] not in (None, "sha256:" + digest):
            raise ValueError("安装包校验失败")
        incoming = unpack(data, root, release)
        backup = root / "previous"
        shutil.copytree(ROOT, backup, ignore=shutil.ignore_patterns("__pycache__", ".agy-usage-release"))
        progress("installing", version=release["latest"])
        subprocess.Popen([str(incoming / "runtime" / "pythonw.exe"), "-B", str(backup / "updates.py"),
                          str(incoming), str(backup)], cwd=root, creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"installing": True}
    except (OSError, ValueError, KeyError, TypeError, BadZipFile) as error:
        try:
            progress("failed", error="更新包未通过下载或安装校验。")
        except OSError:
            pass
        return {"error": str(error) if isinstance(error, ValueError) else "暂时无法从 GitHub 检查或下载安装包。"}
    finally:
        UPDATE_LOCK.release()


if __name__ == "__main__":
    apply_update(Path(sys.argv[1]), Path(sys.argv[2]))
