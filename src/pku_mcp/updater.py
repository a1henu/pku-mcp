"""轻量版本检查与自更新（仅匿名请求 GitHub Release，绝不携带北大凭据或 Cookie）。"""
from importlib import metadata
import os
import re
import shutil
import subprocess
import time

import httpx

from . import auth

REPO = "a1henu/pku-mcp"
RELEASE_API = f"https://api.github.com/repos/{REPO}/releases/latest"
INSTALL_URL = f"https://github.com/{REPO}/archive/refs/heads/main.zip"
UPDATE_COMMAND = f"uv tool install --reinstall --refresh --python 3.12 {INSTALL_URL}"
CHECK_TTL = 86400
ERROR_BACKOFF = 3600


def current_version() -> str:
    try:
        return metadata.version("pku-mcp")
    except metadata.PackageNotFoundError:
        return "0.0.0"


def _version_tuple(version: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", version.lstrip("vV"))
    return tuple(int(n) for n in nums) if nums else (0,)


def is_newer(latest: str, current: str) -> bool:
    a, b = _version_tuple(latest), _version_tuple(current)
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def _cache_path():
    return auth.HOME / "cache" / "update-check.json"


def _build_notice(latest: str, current: str, release_url: str = "", title: str = "") -> dict | None:
    if not latest or not is_newer(latest, current):
        return None
    return {
        "current": current,
        "latest": latest.lstrip("vV"),
        "release_url": release_url or f"https://github.com/{REPO}/releases/latest",
        **({"title": title} if title else {}),
        "cli": "pku-mcp update",
        "command": UPDATE_COMMAND,
    }


def check_update(force: bool = False, timeout: float = 2.5) -> dict | None:
    """检查 GitHub 最新 Release。24 小时内复用缓存；断网或失败时静默返回 None，不影响正常使用。"""
    if not force and os.environ.get("PKU_MCP_NO_UPDATE_CHECK") == "1":
        return None
    current = current_version()
    path = _cache_path()
    cached = auth.read_json(path)
    now = time.time()
    if cached and not force:
        ttl = CHECK_TTL if cached.get("ok") else ERROR_BACKOFF
        if now - cached.get("checked_at", 0) < ttl:
            return _build_notice(cached.get("latest", ""), current,
                                 cached.get("release_url", ""), cached.get("title", ""))
    try:
        response = httpx.get(
            RELEASE_API,
            headers={"Accept": "application/vnd.github+json", "User-Agent": f"pku-mcp/{current}"},
            timeout=timeout,
            follow_redirects=True,
        )
        response.raise_for_status()
        data = response.json()
        latest = str(data.get("tag_name") or "").strip()
        release_url = str(data.get("html_url") or "").strip()
        title = str(data.get("name") or "").strip()
        if not latest:
            raise ValueError("missing tag_name")
        auth.write_private(path, {
            "ok": True, "checked_at": now, "latest": latest,
            "release_url": release_url, "title": title,
        })
        return _build_notice(latest, current, release_url, title)
    except Exception:  # noqa: BLE001 - 版本检查只作提醒，任何网络/解析异常都静默跳过
        prev = cached if (cached and cached.get("ok")) else {}
        auth.write_private(path, {
            "ok": False, "checked_at": now,
            "latest": prev.get("latest", ""), "release_url": prev.get("release_url", ""),
            "title": prev.get("title", ""),
        })
        return _build_notice(prev.get("latest", ""), current,
                             prev.get("release_url", ""), prev.get("title", ""))


def run_update(python: str = "3.12") -> int:
    """通过 uv tool install 更新本机 pku-mcp。"""
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit(f"找不到 uv 命令；请手动运行：\n{UPDATE_COMMAND}")
    cmd = [uv, "tool", "install", "--reinstall", "--refresh", "--python", python, INSTALL_URL]
    proc = subprocess.run(cmd)
    if proc.returncode == 0:
        try:
            _cache_path().unlink()
        except FileNotFoundError:
            pass
    return proc.returncode
