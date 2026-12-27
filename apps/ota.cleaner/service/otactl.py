#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PlaidBox L4 后台服务：OTA 弹窗固件清理 + 固件补丁 (ota.cleaner v2.0.0)

用途：只删除「当前中控弹窗的软件更新」对应的已下载固件，不清理其他版本、不碰地图/游戏包、
不碰应用商店与系统分区。全部逻辑基于原厂 DataValue 与 Tesla 官方 OTA 暂存目录：

  - 固件暂存：/var/spool/zen-updater、/var/spool/updater
  - 待装版本：GUI_softwareUpdateVersion（配合 Available / State / Progress 等联锁）
  - 清理后提示复位：/usr/local/bin/update-progress reset，失败则回退 DataValue 复位

安全联锁（任一不满足即拒绝删除）：
  P 档驻车、未处于刷写/安装阶段（含 gostaged / in-syncterm 探测）、未预约安装、
  非地图/游戏更新、下载进度不在 1..99、且能读到有效的当前弹窗版本。

所有文件位于 /opt/games/var/Plugin.ota.cleaner（可用 OTA_DATA_DIR 覆盖）。
"""
from __future__ import annotations

import csv
import http.server
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

APP_ID = "ota.cleaner"
VERSION = "2.1.2"
DATA_DIR = Path(os.environ.get("OTA_DATA_DIR", "/opt/games/var/Plugin.ota.cleaner"))
STATUSBAR_DIR = Path(os.environ.get("OTA_STATUSBAR_DIR", "/run/appstore/statusbar"))
CONFIG_FILE = DATA_DIR / "config.json"
STATE_FILE = DATA_DIR / "state.json"
LAST_SCAN_FILE = DATA_DIR / "last_scan.json"
ACTIONS_FILE = DATA_DIR / "actions.jsonl"
LOG_FILE = DATA_DIR / "ota.log"

BIND = "127.0.0.1"
PORT = 49541
UPDATE_PROGRESS_BIN = "/usr/local/bin/update-progress"
DEFAULT_SPOOL_ROOTS = ("/var/spool/zen-updater", "/var/spool/updater")

# 原厂软件更新相关 DataValue
DV = {
    "available": "GUI_softwareUpdateAvailable",
    "version": "GUI_softwareUpdateVersion",
    "status": "GUI_softwareUpdateStatus",
    "state": "GUI_softwareUpdateState",
    "progress": "GUI_softwareUpdateProgress",
    "download_progress": "GUI_softwareUpdatePackageDownloadProgress",
    "scheduled": "GUI_softwareUpdateScheduled",
    "auto_scheduled": "GUI_softwareUpdateAutoScheduled",
    "in_progress": "GUI_softwareUpdateInProgress",
    "gateway_in_progress": "GUI_softwareUpdateGatewayInProgress",
    "mandatory": "GUI_softwareUpdateUndismissable",
    "wifi_wait": "GUI_softwareUpdateWifiWait",
    "map": "GUI_softwareUpdateIsMapUpdate",
    "game": "GUI_softwareUpdateIsGameUpdate",
}
GEAR_KEYS = ("VAPI_gear", "GUI_shiftState")
VERSION_RE = re.compile(r"(?<!\d)(\d{4}(?:\.\d{1,4}){2,3})(?!\d)(?!\.\d)")
TEXT_SUFFIXES = (
    ".json", ".txt", ".info", ".manifest", ".version", ".xml", ".plist", ".yaml", ".yml",
    ".cfg", ".conf", ".ini", ".log", ".md", ".csv",
)
OTA_HINT_RE = re.compile(r"ota|update|firmware|staged|sentinel|swupdate|zen|package|payload|image", re.I)
BUSY_STATE_RE = re.compile(r"^(Installing|InstallStaged|InstallInProgress|InstallWaitingForReboot)", re.I)

DEFAULT_CONFIG = {
    "clear_popup_state": True,
    "stop_updater_while_cleaning": True,
}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    line = f"[{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}] {msg}"
    print(line, flush=True)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save_json(path: Path, obj) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    raw = load_json(CONFIG_FILE, {})
    if isinstance(raw, dict):
        for k in DEFAULT_CONFIG:
            if k in raw:
                cfg[k] = bool(raw[k])
    return cfg


def state() -> dict:
    st = load_json(STATE_FILE, {})
    return st if isinstance(st, dict) else {}


def state_set(**kw) -> None:
    st = state()
    st.update(kw)
    st["updated_at"] = now_iso()
    save_json(STATE_FILE, st)


def run_cmd(cmd: list[str], timeout: int = 8, env: dict | None = None) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd, capture_output=True, timeout=timeout, env=env,
            text=True, errors="replace",
        )
        return p.returncode, (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")
    except FileNotFoundError:
        return 127, "not found"
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as exc:
        return 1, str(exc)


def http_get(url: str, timeout: int = 4) -> tuple[int, str]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "PlaidBox-OTA-Cleaner"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read().decode("utf-8", "replace")
        except OSError:
            return exc.code, ""
    except (urllib.error.URLError, OSError, ValueError):
        return 0, ""


def fmt_size(n: int) -> str:
    n = max(0, int(n))
    units = ("B", "KB", "MB", "GB", "TB")
    v = float(n)
    for u in units:
        if v < 1024 or u == units[-1]:
            return f"{v:.0f} {u}" if u == "B" else f"{v:.1f} {u}"
        v /= 1024.0
    return f"{n} B"


# --------------------------------------------------------------------------- #
# DataValue 读取与解析
# --------------------------------------------------------------------------- #
def parse_dv_csv(text: str) -> dict[str, str]:
    """解析 DebugService:4035 CSV 或 ldvs 的 KEY,VALUE 行。"""
    out: dict[str, str] = {}
    reader = csv.reader(io.StringIO(text))
    header = None
    for row in reader:
        if len(row) < 2:
            continue
        first = row[0].strip()
        if header is None and first.lower() in ("name", "key", "datavalue", "dv", "variable"):
            header = row
            continue
        for idx in range(0, min(2, len(row) - 1)):
            k = row[idx].strip()
            v = row[idx + 1].strip()
            if re.fullmatch(r"[A-Za-z0-9_.:-]{3,}", k) and "_" in k and k.lower() not in (
                "true", "false", "invalid", "string", "int", "bool",
            ):
                out[k] = v
                break
    return out


def parse_bool(val) -> bool | None:
    if val is None:
        return None
    s = str(val).strip().strip("'\"").strip().lower()
    if s in ("", "<invalid>", "invalid", "sna", "unknown", "none", "null"):
        return None
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return None


def as_int(val) -> int | None:
    if val is None:
        return None
    m = re.search(r"-?\d+", str(val))
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


def extract_version(val) -> str:
    if val is None:
        return ""
    s = str(val).strip().strip("'\"")
    if not s or s.lower() in ("<invalid>", "invalid", "sna"):
        return ""
    m = VERSION_RE.search(s)
    return m.group(1) if m else ""


def normalize_gear(val) -> str:
    s = str(val or "").strip().strip("'\"").upper()
    if s in ("P", "PARK", "PARKED"):
        return "P"
    if s in ("D", "DRIVE"):
        return "D"
    if s in ("R", "REVERSE", "REV"):
        return "R"
    if s in ("N", "NEUTRAL"):
        return "N"
    return "UNKNOWN"


def fetch_data_values() -> tuple[dict[str, str], list[str]]:
    """一次拉取 CenterDisplay 的 DataValue（4035 CSV + ldvs），并补读档位。"""
    values: dict[str, str] = {}
    sources: list[str] = []
    rc, txt = http_get(
        "http://127.0.0.1:4035/Debug/get_data_values?format=csv&show_invalid=true", timeout=3
    )
    if rc == 200 and txt.strip():
        values.update(parse_dv_csv(txt))
        sources.append("DebugService:4035")
    ldvs = shutil.which("ldvs")
    if ldvs:
        r, o = run_cmd([ldvs, "CenterDisplay"], timeout=4)
        if r == 0 and o.strip():
            values.update(parse_dv_csv(o))
            sources.append("ldvs:CenterDisplay")

    def pick(key: str, service: str = "CenterDisplay") -> str:
        if key in values:
            return values[key]
        if ldvs:
            r, o = run_cmd([ldvs, service, key], timeout=3)
            if r == 0 and o.strip():
                # 单键输出可能是 "value" 或 "KEY,value"
                line = o.strip().splitlines()[-1].strip()
                if "," in line and line.split(",", 1)[0].strip() == key:
                    line = line.split(",", 1)[1].strip()
                values[key] = line.strip("'\"")
                return values[key]
        get_local = shutil.which("get-local-dv") or "/usr/local/bin/get-local-dv"
        if os.path.isfile(get_local):
            r, o = run_cmd([get_local, service, key], timeout=3)
            if r == 0 and o.strip():
                values[key] = o.strip().splitlines()[-1].strip().strip("'\"")
                return values[key]
        return ""

    for key in list(DV.values()) + ["GUI_softwareUpdateAutoScheduled", "GUI_softwareUpdateScheduled"]:
        pick(key)
    gear_raw = pick(GEAR_KEYS[0], "VehicleService")
    if not normalize_gear(gear_raw) or normalize_gear(gear_raw) == "UNKNOWN":
        gear_raw = pick(GEAR_KEYS[1], "CenterDisplay")
    values["_gear_raw"] = gear_raw
    return values, sources


def read_installed_version() -> str:
    for p in ("/etc/tesla-version", "/etc/product-release", "/etc/swver", "/etc/version"):
        try:
            txt = Path(p).read_text(encoding="utf-8", errors="replace")[:4096]
        except OSError:
            continue
        v = extract_version(txt)
        if v:
            return v
    return ""


def port_probe_busy() -> str:
    """复刻 toolbox check_ota_flashing_busy 的 gostaged / in-syncterm 探测。"""
    if os.environ.get("OTA_TEST_MODE") == "1":
        return ""
    curl = shutil.which("curl")
    probes = (
        ("http://127.0.0.1:20564/gostaged%20status", "gostaged=in_progress"),
        ("http://127.0.0.1:20564/in-syncterm", "in-syncterm=true"),
        ("http://127.0.0.1:28496/gostaged%20status", "trove-gostaged=in_progress"),
    )
    for url, mark in probes:
        token = mark.split(":", 1)[1]
        if curl:
            r, o = run_cmd(
                [curl, "-sS", "--noproxy", "*", "--connect-timeout", "1", "--max-time", "1", url],
                timeout=2,
            )
            if r == 0 and token in o:
                return mark
        else:
            rc, body = http_get(url, timeout=1)
            if rc == 200 and token in body:
                return mark
    return ""


def offline_mount_busy() -> str:
    mounts = Path(os.environ.get("OTA_PROC_MOUNTS", "/proc/mounts"))
    try:
        txt = mounts.read_text(encoding="utf-8", errors="replace")
    except OSError:
        txt = ""
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ("/tmp/newusr", "/newusr"):
            return f"检测到已挂载 OTA 镜像 {parts[1]}"
    if Path("/dev/mapper/offline-package").exists():
        return "检测到 offline-package 设备已激活"
    return ""


# --------------------------------------------------------------------------- #
# OTA 状态与联锁
# --------------------------------------------------------------------------- #
def ota_state(dvs: dict[str, str] | None = None, sources: list[str] | None = None,
              installed: str | None = None) -> dict:
    if dvs is None:
        dvs, sources = fetch_data_values()
    sources = sources or []

    def dv(key: str) -> str:
        return str(dvs.get(DV[key], "") or "").strip().strip("'\"")

    def flag(key: str) -> bool | None:
        return parse_bool(dvs.get(DV[key]))

    raw_version = dv("version")
    pending = extract_version(raw_version)
    flags = {k: flag(k) for k in (
        "available", "scheduled", "auto_scheduled", "in_progress", "gateway_in_progress",
        "mandatory", "wifi_wait", "map", "game",
    )}
    update_state = dv("state") if dv("state").lower() not in ("<invalid>",) else ""
    update_status = dv("status") if dv("status").lower() not in ("<invalid>",) else ""
    progress = as_int(dv("progress"))
    download_progress = as_int(dv("download_progress"))
    gear = normalize_gear(dvs.get("_gear_raw"))

    blocks: list[str] = []
    warnings: list[str] = []

    if not pending:
        blocks.append("未读到当前弹窗更新版本（GUI_softwareUpdateVersion 为空或无效）")
    if flags["available"] is False:
        blocks.append("当前没有待安装的更新弹窗（GUI_softwareUpdateAvailable=false）")
    if flags["map"] is True:
        blocks.append("当前是导航地图更新，不是车机固件，本应用不处理")
    if flags["game"] is True:
        blocks.append("当前是游戏/内容包更新，不是车机固件，本应用不处理")
    if flags["scheduled"] is True:
        blocks.append("已预约安装时间，请先在车机取消预约后再清理")
    if flags["auto_scheduled"] is True:
        blocks.append("已开启自动预约安装，请先关闭预约/自动安装后再清理")
    if flags["in_progress"] is True or flags["gateway_in_progress"] is True:
        blocks.append("车机正在安装或网关正在刷写更新，严禁清理")
    if update_state and BUSY_STATE_RE.match(update_state):
        blocks.append(f"软件更新状态为 {update_state}，处于安装/刷写阶段，严禁清理")
    if download_progress is not None and 1 <= download_progress <= 99:
        blocks.append(f"固件仍在下载/校验中（{download_progress}%），请等下载完成后再清理")
    busy = port_probe_busy()
    if busy:
        blocks.append(f"底层刷写状态机忙碌（{busy}），严禁清理")
    mount_busy = offline_mount_busy()
    if mount_busy:
        blocks.append(mount_busy + "，可能即将进入安装，拒绝清理")
    if gear != "P":
        blocks.append("无法确认当前为驻车 P 档（仅允许 P 档清理）" if gear == "UNKNOWN"
                      else f"当前档位为 {gear}，仅允许驻车 P 档清理")
    if flags["mandatory"] is True:
        warnings.append("系统将此次更新标记为不可关闭/强制更新，清理后可能再次收到推送")
    if flags["available"] is None:
        warnings.append("未能读取 GUI_softwareUpdateAvailable（将仅依赖版本号判断）")

    cur_installed = installed if installed is not None else read_installed_version()

    return {
        "pending_version": pending,
        "raw_version": raw_version,
        "installed_version": cur_installed,
        "update_status": update_status,
        "update_state": update_state,
        "progress": progress,
        "download_progress": download_progress,
        "gear": gear,
        "gear_raw": dvs.get("_gear_raw", ""),
        "flags": flags,
        "blocks": blocks,
        "warnings": warnings,
        "can_delete": not blocks,
        "dv_sources": sources,
        "at": now_iso(),
    }


def is_ready_for_fallback(st: dict) -> bool:
    """无版本标识时，是否允许把唯一的固件暂存项视为当前弹窗固件。"""
    if not st.get("pending_version"):
        return False
    if st.get("blocks"):
        return False
    return st.get("flags", {}).get("available") is True


# --------------------------------------------------------------------------- #
# 固件暂存扫描
# --------------------------------------------------------------------------- #
def spool_roots() -> list[Path]:
    override = os.environ.get("OTA_SPOOL_ROOTS")
    if override:
        return [Path(x) for x in override.split(os.pathsep) if x.strip()]
    return [Path(x) for x in DEFAULT_SPOOL_ROOTS]


def version_regex(version: str):
    parts = [re.escape(p) for p in version.split(".") if p]
    if len(parts) < 3:
        return None
    return re.compile(r"(?<!\d)" + r"[._-]".join(parts) + r"(?!\d)")


def tree_size(root: Path, max_entries: int = 50000) -> tuple[int, int]:
    total = 0
    files = 0
    seen = 0
    stack = [root]
    while stack and seen < max_entries:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    seen += 1
                    if seen > max_entries:
                        break
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(Path(e.path))
                        elif e.is_file(follow_symlinks=False):
                            st = e.stat(follow_symlinks=False)
                            total += st.st_size
                            files += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return total, files


def iter_metadata_texts(root: Path, max_depth: int = 3, max_files: int = 400):
    """产出目录内浅层小型元数据文件的文本（不跟随符号链接）。"""
    root = Path(root)
    base_depth = len(root.parts)
    checked = 0
    for dp, dn, fn in os.walk(root, topdown=True, followlinks=False):
        d = Path(dp)
        depth = len(d.parts) - base_depth
        dn[:] = [x for x in dn if not (d / x).is_symlink() and depth < max_depth]
        for name in fn:
            if checked >= max_files:
                return
            p = d / name
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                st = p.stat()
                if st.st_size > 262144:
                    continue
                low = name.lower()
                if not (low.endswith(TEXT_SUFFIXES) or OTA_HINT_RE.search(name)
                        or low.startswith(("sentinel", "staged", "version", "manifest"))):
                    continue
                checked += 1
                data = p.read_bytes()
                if b"\x00" in data[:1024]:
                    continue
                yield d, p, data.decode("utf-8", "ignore")
            except OSError:
                continue


def dir_mentions_version(root: Path, vre, max_depth: int = 3, max_files: int = 400) -> str:
    """在目录内浅层查找文件名或小型元数据文件里的版本号，返回证据说明。"""
    root = Path(root)
    base_depth = len(root.parts)
    for dp, dn, fn in os.walk(root, topdown=True, followlinks=False):
        d = Path(dp)
        depth = len(d.parts) - base_depth
        dn[:] = [x for x in dn if not (d / x).is_symlink() and depth < max_depth]
        if vre.search(d.name):
            return f"目录名匹配 {d.name}"
        for name in fn + dn:
            if vre.search(name):
                rel = (d / name).relative_to(root)
                return f"文件名匹配 {rel}"
    for d, p, text in iter_metadata_texts(root, max_depth, max_files):
        if vre.search(text):
            return f"元数据匹配 {p.relative_to(root)}"
    return ""


def other_version_in_dir(root: Path, vre) -> str:
    """目录元数据里出现、但不属于当前版本的其他版本号（有则绝不做唯一项回退）。"""
    root = Path(root)
    base_depth = len(root.parts)
    for dp, dn, fn in os.walk(root, topdown=True, followlinks=False):
        d = Path(dp)
        depth = len(d.parts) - base_depth
        dn[:] = [x for x in dn if not (d / x).is_symlink() and depth < 3]
        for name in fn:
            for mm in VERSION_RE.finditer(name):
                if not vre.search(mm.group(1)):
                    return mm.group(1)
    for _d, _p, text in iter_metadata_texts(root):
        for mm in VERSION_RE.finditer(text):
            if not vre.search(mm.group(1)):
                return mm.group(1)
    return ""


def scan_spool(st: dict, allow_fallback: bool = True) -> dict:
    """扫描固件 spool，只挑出对应当前弹窗版本暂存项。"""
    version = st.get("pending_version") or ""
    vre = version_regex(version) if version else None
    roots_info: list[dict] = []
    candidates: list[dict] = []
    errors: list[str] = []

    roots = spool_roots()
    nonempty: list[Path] = []
    pre = []  # (root, entries, matched, kept)
    for root in roots:
        info = {"path": str(root), "exists": False, "empty": True, "entries": [], "error": ""}
        roots_info.append(info)
        try:
            if root.is_symlink():
                info["error"] = "暂存目录本身是符号链接，跳过"
                errors.append(f"{root}: symlink root skipped")
                continue
            if not root.exists():
                continue
            if not root.is_dir():
                info["error"] = "不是目录"
                continue
            info["exists"] = True
            entries = sorted(os.scandir(root), key=lambda e: e.name)
        except OSError as exc:
            info["error"] = str(exc)
            errors.append(f"{root}: {exc}")
            continue
        if entries:
            nonempty.append(root)
        info["empty"] = not entries
        matched = []
        kept = []
        for e in entries:
            p = Path(e.path)
            item = {"path": str(p), "name": e.name, "kind": "dir" if e.is_dir(follow_symlinks=False) else "file",
                    "is_symlink": e.is_symlink()}
            info["entries"].append(e.name)
            if e.is_symlink():
                item.update({"reason": "符号链接，不处理", "size": 0})
                kept.append(item)
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    size, files = tree_size(p)
                else:
                    size, files = e.stat(follow_symlinks=False).st_size, 1
            except OSError as exc:
                item.update({"reason": f"无法读取: {exc}", "size": 0})
                kept.append(item)
                errors.append(f"{p}: {exc}")
                continue
            item["size"] = size
            item["files"] = files
            item["size_text"] = fmt_size(size)
            try:
                item["mtime"] = datetime.fromtimestamp(e.stat(follow_symlinks=False).st_mtime).strftime("%Y-%m-%d %H:%M")
            except (OSError, ValueError, OverflowError):
                item["mtime"] = ""
            reason = ""
            if vre is not None and vre.search(e.name):
                reason = "名称包含当前版本号"
            elif vre is not None and e.is_dir(follow_symlinks=False):
                ev = dir_mentions_version(p, vre)
                if ev:
                    reason = ev
            elif vre is not None and e.is_file(follow_symlinks=False) and size <= 262144:
                low = e.name.lower()
                if low.endswith(TEXT_SUFFIXES) or OTA_HINT_RE.search(e.name) or low.startswith(
                        ("sentinel", "staged", "version", "manifest")):
                    try:
                        data = p.read_bytes()
                        if b"\x00" not in data[:1024] and vre.search(data.decode("utf-8", "ignore")):
                            reason = "元数据包含当前版本号"
                    except OSError:
                        pass
            if reason:
                item["reason"] = reason
                item["match_basis"] = "version"
                matched.append(item)
            else:
                # 记录目录/文件里明确出现的其他版本号，避免把别的版本误当成当前弹窗
                other = ""
                if vre is not None:
                    try:
                        for mm in VERSION_RE.finditer(e.name):
                            if not vre.search(mm.group(1)):
                                other = mm.group(1)
                                break
                        if not other and e.is_dir(follow_symlinks=False):
                            other = other_version_in_dir(p, vre)
                        elif not other and size <= 262144:
                            low = e.name.lower()
                            if low.endswith(TEXT_SUFFIXES) or OTA_HINT_RE.search(e.name) or low.startswith(
                                    ("sentinel", "staged", "version", "manifest")):
                                data = p.read_bytes()
                                if b"\x00" not in data[:1024]:
                                    for mm in VERSION_RE.finditer(data.decode("utf-8", "ignore")):
                                        if not vre.search(mm.group(1)):
                                            other = mm.group(1)
                                            break
                    except OSError:
                        other = ""
                if other:
                    item["other_version"] = other
                    item["reason"] = f"包含其他版本号 {other}，保留不动"
                else:
                    item["reason"] = "未包含当前弹窗版本号，保留不动"
                kept.append(item)
        pre.append((root, entries, matched, kept))

    # 回退：如果整个固件 spool 只有唯一一个非空根目录且只有一个顶层暂存项，且版本/联锁都成立，
    # 该项无任何版本标识、也无其他版本号，才可认定为当前弹窗对应的暂存固件。
    # 删除后的复核（allow_fallback=False）绝不使用回退，避免把残留的其他版本当成当前版本。
    fallback_info = ""
    matched_total = sum(len(x[2]) for x in pre)
    if allow_fallback and matched_total == 0:
        nonempty_pre = [x for x in pre if x[1]]
        if len(nonempty_pre) == 1:
            root, entries, matched, kept = nonempty_pre[0]
            if (len(entries) == 1 and len(kept) == 1 and not kept[0].get("is_symlink")
                    and not kept[0].get("other_version") and is_ready_for_fallback(st)):
                item = dict(kept[0])
                item["reason"] = "固件 spool 中唯一暂存项，对应当前弹窗版本（无版本文件名/元数据）"
                item["match_basis"] = "single_spool_entry"
                kept = [k for k in kept if k["path"] != item["path"]]
                idx = [i for i, x in enumerate(pre) if x[0] == root][0]
                pre[idx] = (root, entries, [item], kept)
                fallback_info = f"{root} 仅有一个暂存项，已按当前弹窗版本认定"

    for root, entries, matched, kept in pre:
        for it in matched:
            it["root"] = str(root)
            candidates.append(it)
        kept_map = {k["path"]: k for k in kept}
        for info in roots_info:
            if info["path"] == str(root):
                info["matched"] = len(matched)
                info["kept"] = [
                    {"name": k["name"], "kind": k["kind"], "size": k["size"], "size_text": k["size_text"],
                     "reason": k["reason"]} for k in kept
                ]
                info["entry_details"] = [
                    {"name": e.name,
                     "kind": "dir" if e.is_dir(follow_symlinks=False) else "file",
                     "size": (kept_map.get(str(Path(e.path)), {}) or {}).get("size", 0)}
                    for e in entries
                ]
                break

    total = sum(int(c.get("size", 0)) for c in candidates)
    return {
        "version": version,
        "at": now_iso(),
        "roots": roots_info,
        "candidates": candidates,
        "total_size": total,
        "total_size_text": fmt_size(total),
        "fallback": fallback_info,
        "errors": errors,
    }


def scan_ota() -> dict:
    st = ota_state()
    scan = scan_spool(st)
    scan["state"] = st
    scan["ok"] = bool(st.get("pending_version")) and not scan.get("errors")
    if not st.get("pending_version"):
        scan["error"] = "未读到当前弹窗更新版本，不扫描/不删除"
    save_json(LAST_SCAN_FILE, {k: v for k, v in scan.items() if k != "state"})
    log(f"scan: version={st.get('pending_version') or '-'} candidates={len(scan['candidates'])} "
        f"bytes={scan['total_size']} blocks={len(st.get('blocks', []))}")
    return scan


# --------------------------------------------------------------------------- #
# 安全删除
# --------------------------------------------------------------------------- #
def safe_remove(path: Path, root: Path) -> tuple[bool, int, str]:
    """只删除 root 的直接子项；不跟随符号链接，不删除 root 本身。"""
    try:
        path = Path(path)
        root = Path(root)
        if path.parent != root:
            return False, 0, "拒绝：不是暂存目录的直接子项"
        if path.name in ("", ".", ".."):
            return False, 0, "拒绝：非法名称"
        if path.is_symlink():
            return False, 0, "拒绝：符号链接"
        if not root.exists() or root.is_symlink():
            return False, 0, "拒绝：暂存目录不存在或为符号链接"
        size, _ = (tree_size(path) if path.is_dir() else (path.stat().st_size, 1))
        if path.is_dir():
            # 自底向上删除，绝不跟随符号链接
            for dp, dn, fn in os.walk(path, topdown=False, followlinks=False):
                d = Path(dp)
                for name in fn:
                    f = d / name
                    if f.is_symlink() or f.is_file():
                        f.unlink()
                for name in dn:
                    sub = d / name
                    if sub.is_symlink():
                        sub.unlink()
                    else:
                        sub.rmdir()
            path.rmdir()
        else:
            path.unlink()
        return True, size, ""
    except OSError as exc:
        return False, 0, str(exc)


def dv_write(key: str, value: str) -> dict:
    """走 sdv（原厂全局广播）写入，失败回退 DebugService 4035。"""
    sdv = shutil.which("sdv") or "/usr/local/bin/sdv"
    attempts = []
    if os.path.isfile(sdv):
        r, o = run_cmd([sdv, key, str(value)], timeout=4)
        attempts.append({"method": "sdv", "rc": r, "output": o.strip()[:160]})
        if r == 0:
            return {"ok": True, "key": key, "value": value, "via": "sdv"}
    q = urllib.parse.urlencode({"name": key, "value": str(value)})
    rc, body = http_get(f"http://127.0.0.1:4035/set_data_value?{q}", timeout=4)
    attempts.append({"method": "http:4035", "rc": rc, "output": body.strip()[:160]})
    return {"ok": rc == 200, "key": key, "value": value, "via": "http", "attempts": attempts}


def reset_popup_state(version: str) -> dict:
    """删除完成后复位原厂更新提示：优先官方 update-progress reset，再按需回退 DataValue。"""
    result = {"ok": False, "via": [], "fallback_used": False, "readback": {}}
    if os.path.isfile(UPDATE_PROGRESS_BIN) and os.access(UPDATE_PROGRESS_BIN, os.X_OK):
        r, o = run_cmd([UPDATE_PROGRESS_BIN, "reset"], timeout=6)
        result["via"].append({"method": "update-progress reset", "rc": r, "output": o.strip()[:200]})
        if r == 0:
            result["ok"] = True
    dvs, _ = fetch_data_values()
    after = ota_state(dvs, [])
    still = (after.get("pending_version") == version) or (after.get("flags", {}).get("available") is True)
    if not result["ok"] or still:
        result["fallback_used"] = True
        writes = []
        before = {DV[k]: str(dvs.get(DV[k], "") or "") for k in (
            "available", "status", "scheduled", "wifi_wait", "progress", "download_progress",
            "state", "version", "mandatory",
        )}
        reset_items = [
            (DV["available"], "false"),
            (DV["mandatory"], "false"),
            (DV["status"], "None"),
            (DV["scheduled"], "false"),
            (DV["wifi_wait"], "false"),
            (DV["progress"], "0"),
            (DV["download_progress"], "0"),
            (DV["state"], "InstallInit"),
            (DV["version"], " "),
        ]
        for key, val in reset_items:
            writes.append(dv_write(key, val))
        result["via"].extend(writes)
        dvs2, _ = fetch_data_values()
        after2 = ota_state(dvs2, [])
        result["readback"] = {
            "before": before,
            "after_version": after2.get("pending_version", ""),
            "after_available": after2.get("flags", {}).get("available"),
            "after_state": after2.get("update_state", ""),
        }
        ok_reset = all(w.get("ok") for w in writes) if writes else False
        result["ok"] = ok_reset and not (
            after2.get("pending_version") == version or after2.get("flags", {}).get("available") is True
        )
    result["state"] = after if not result["fallback_used"] else after2
    return result


def sv_services() -> list[str]:
    return ["zen-updater", "updater"]


def sv_status(svc: str) -> str:
    sv = shutil.which("sv")
    if not sv:
        return "absent"
    r, o = run_cmd([sv, "status", svc], timeout=3)
    txt = o.strip()
    if txt.startswith("run:"):
        return "run"
    if txt.startswith("down:"):
        return "down"
    return "unknown"


def stop_updaters() -> dict:
    """清理前短暂停止 zen-updater / updater，返回原状态用于恢复。"""
    info = {}
    if not shutil.which("sv"):
        return info
    for svc in sv_services():
        st = sv_status(svc)
        info[svc] = st
        if st == "run":
            run_cmd(["sv", "force-stop", svc], timeout=4)
    time.sleep(0.2)
    return info


def restore_updaters(before: dict) -> None:
    if not before or not shutil.which("sv"):
        return
    for svc, st in before.items():
        if st == "run":
            run_cmd(["sv", "start", svc], timeout=4)


def append_action(rec: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with ACTIONS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:
        log(f"append_action failed: {exc}")


def recent_actions(limit: int = 20) -> list[dict]:
    try:
        lines = ACTIONS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-max(1, min(limit, 100)):]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def sync_fs() -> None:
    try:
        if hasattr(os, "sync"):
            os.sync()
            return
    except OSError:
        pass
    if shutil.which("sync"):
        run_cmd(["sync"], timeout=5)


def delete_pending(confirm: str, clear_popup: bool | None = None) -> dict:
    cfg = config()
    if clear_popup is None:
        clear_popup = bool(cfg.get("clear_popup_state", True))
    st = ota_state()
    version = st.get("pending_version") or ""
    confirm_clean = str(confirm or "").strip()
    if not version:
        return {"ok": False, "error": "未读到当前弹窗更新版本，已拒绝删除", "state": st}
    if confirm_clean != version:
        return {"ok": False, "error": f"确认版本不一致：需要 {version}，收到 {confirm_clean or '空'}", "state": st}
    if st.get("blocks"):
        return {"ok": False, "error": "安全联锁未通过，已拒绝删除", "blocks": st["blocks"], "state": st}

    scan = scan_spool(st)
    candidates = scan.get("candidates") or []
    if not candidates:
        return {
            "ok": False,
            "error": f"未在固件暂存目录中找到与当前弹窗版本 {version} 对应的固件，未删除任何文件",
            "state": st, "scan": scan,
        }
    # 再次核对每个候选：必须位于允许的 spool 根目录的直接子项
    allowed_roots = {str(p): p for p in spool_roots()}
    for c in candidates:
        root = c.get("root") or ""
        if root not in allowed_roots:
            return {"ok": False, "error": f"候选路径不在允许的固件暂存目录内: {c.get('path')}", "state": st}

    before_sv = {}
    if cfg.get("stop_updater_while_cleaning", True):
        before_sv = stop_updaters()
    deleted, failures = [], []
    freed = 0
    try:
        for c in candidates:
            root = allowed_roots[c["root"]]
            ok, size, err = safe_remove(Path(c["path"]), root)
            if ok:
                deleted.append({"path": c["path"], "size": size, "size_text": fmt_size(size), "reason": c.get("reason", "")})
                freed += size
            else:
                failures.append({"path": c["path"], "error": err})
        sync_fs()
        popup = {"skipped": True}
        remaining = scan_spool(st, allow_fallback=False).get("candidates") or []
        if not remaining and clear_popup:
            popup = reset_popup_state(version)
        elif remaining:
            popup = {"skipped": True, "reason": f"仍有 {len(remaining)} 项未删除，未复位弹窗状态"}
    finally:
        restore_updaters(before_sv)

    after_scan = scan_spool(ota_state(), allow_fallback=False)
    ok = bool(deleted) and not failures and not after_scan.get("candidates")
    rec = {
        "at": now_iso(),
        "action": "delete",
        "version": version,
        "ok": ok,
        "deleted": deleted,
        "failed": failures,
        "freed_bytes": freed,
        "freed_text": fmt_size(freed),
        "remaining": len(after_scan.get("candidates") or []),
        "popup_reset": popup,
        "services_before": before_sv,
        "clear_popup": clear_popup,
    }
    append_action(rec)
    state_set(pending_version=version, last_action="delete", last_result=rec)
    try:
        update_statusbar()
    except Exception as exc:  # noqa: BLE001
        log(f"statusbar refresh failed: {exc}")
    log(f"delete: version={version} ok={ok} deleted={len(deleted)} failed={len(failures)} freed={freed}")
    out = dict(rec)
    if failures and deleted:
        out["error"] = "部分候选删除失败，详见 failed 列表"
    elif failures:
        out["error"] = "删除失败，详见 failed 列表"
    elif not deleted:
        out["error"] = "没有删除任何文件"
    return out


# --------------------------------------------------------------------------- #
# 固件补丁（仅 INFOZ 2026.26.200.11 x86_64）
# 来源：ZZctines/tesla-infoz-smart-summon-utils + ZZctines/tesla-infoz-drive-modes-tlssc + ZZctines/tesla-infoz-fsd-control
# 原理：把原厂库复制到 /var/car-menu/*.patch，在副本上按偏移改字节，
#       再 bind-mount 回 /usr/tesla/UI/lib/ 原路径；重启/断电后挂载失效。
#       应用前逐个校验 200.11 原字节，固件升级（OTA）后自动拒绝，不会写坏文件。
# --------------------------------------------------------------------------- #
FW_TARGET = "INFOZ 2026.26.200.11 (x86_64)"
PATCH_ROOT = Path(os.environ.get("OTA_PATCH_ROOT", "/var/car-menu"))
XPIN_PATH = Path(os.environ.get("OTA_XPIN_PATH", "/sys/kernel/security/xpin/enforce"))

PATCH_LIBS = {
    "gui": {
        "title": "libQtCarGUI.so",
        "orig": "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0",
        "copy": "libGUI.patch",
        "size": 87861240,
        "services": ["qtcar"],
    },
    "utils": {
        "title": "libQtCarUtils.so",
        "orig": "/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0",
        "copy": "libUtils.patch",
        "size": None,
        "services": ["qtcar", "qtcar-vehicle"],
    },
    "vapi": {
        "title": "libQtCarVAPI.so",
        "orig": "/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0",
        "copy": "libVAPI.patch",
        "size": None,
        "services": ["qtcar-vehicle"],
    },
}

# 每个特性可单独勾选；patch 的 offset/orig/new 均来自上游仓库 patches.txt（已逐条核对）
# checks 是只读校验项（不写入），用于确认上游注释要求保持原样的位置。
PATCH_FEATURES = [
    {
        "id": "smart_summon",
        "name": "智能召唤 1000m 限值",
        "source": "ZZctines/tesla-infoz-smart-summon-utils",
        "desc": "固定智能召唤 Travel / Proximity 距离限值为 1000.0f（readDasSmartSummonMessage Type14）",
        "patches": [
            {"lib": "gui", "offset": 47460321, "orig": "c5f857c06685c90f85b2010000c5fa114318", "new": "c7431800007a449090909090909090909090"},
            {"lib": "gui", "offset": 47460353, "orig": "c5f857c06685c90f8582010000c5fa11431c", "new": "c7431c00007a449090909090909090909090"},
        ],
    },
    {
        "id": "no_gui_restart",
        "name": "配置变化不自动重启 GUI",
        "source": "ZZctines/tesla-infoz-smart-summon-utils",
        "desc": "配置变化触发器恒返回 1，修改配置不再重启 QtCar 进程（个别配置需手动 sv restart qtcar 才生效）",
        "patches": [
            {"lib": "utils", "offset": 4706215, "orig": "e8a474e3ff", "new": "b801000000"},
        ],
    },
    {
        "id": "accel_modes",
        "name": "加速模式多档位",
        "source": "ZZctines/tesla-infoz-drive-modes-tlssc",
        "desc": "加速模式多一档并按性能版外观显示（GUI 4 处：switchLabels / updatePosition / requestToSwitchPosition）",
        "patches": [
            {"lib": "gui", "offset": 66735133, "orig": "0f85bd000000", "new": "909090909090"},
            {"lib": "gui", "offset": 66735205, "orig": "e866303bfe", "new": "e9e9020000"},
            {"lib": "gui", "offset": 66641082, "orig": "be03000000", "new": "be02000000"},
            {"lib": "gui", "offset": 66641136, "orig": "400fb6f68d4602c3", "new": "b8020000009090c3"},
        ],
    },
    {
        "id": "traction_slider",
        "name": "牵引力控制滑块恒显示",
        "source": "ZZctines/tesla-infoz-drive-modes-tlssc",
        "desc": "DrivingControlsPanel::setupControls 两处 hasTractionControlSlider() 恒返回 1",
        "patches": [
            {"lib": "gui", "offset": 68907263, "orig": "e89c1b1afe", "new": "b801000000"},
            {"lib": "gui", "offset": 68910466, "orig": "e8190f1afe", "new": "b801000000"},
        ],
    },
    {
        "id": "tlssc",
        "name": "TLSSC 红绿灯停车 / 绿灯跟随",
        "source": "ZZctines/tesla-infoz-drive-modes-tlssc",
        "desc": "GUI 侧 5 处 + VAPI 侧 5 处门控放开（含 CN 国家位图）；isFSDStopsControlEnabled 保持原样跟随用户开关",
        "patches": [
            {"lib": "gui", "offset": 63998624, "orig": "55534883ec28", "new": "b001c3909090"},
            {"lib": "gui", "offset": 63998800, "orig": "415455534883ec20", "new": "b001c39090909090"},
            {"lib": "gui", "offset": 63998976, "orig": "4883ec08", "new": "b001c390"},
            {"lib": "gui", "offset": 63866224, "orig": "55534883ec28", "new": "b001c3909090"},
            {"lib": "gui", "offset": 64092203, "orig": "48", "new": "68"},
            {"lib": "vapi", "offset": 7697056, "orig": "55534883ec28", "new": "b001c3909090"},
            {"lib": "vapi", "offset": 7697232, "orig": "415455534883ec20", "new": "b001c39090909090"},
            {"lib": "vapi", "offset": 7697408, "orig": "4883ec08", "new": "b001c390"},
            {"lib": "vapi", "offset": 7564656, "orig": "55534883ec28", "new": "b001c3909090"},
            {"lib": "vapi", "offset": 7666624, "orig": "4883ec08", "new": "b001c390"},
        ],
        "checks": [
            {"lib": "vapi", "offset": 7697456, "expect": "55534883ec28", "desc": "isFSDStopsControlEnabled 保持原样（跟随用户开关）"},
        ],
    },
    {
        "id": "auto_shift",
        "name": "自动换挡",
        "source": "ZZctines/tesla-infoz-drive-modes-tlssc",
        "desc": "GUI 侧 2 处 + VAPI 侧 2 处自动换挡能力恒真",
        "patches": [
            {"lib": "gui", "offset": 63861024, "orig": "4883ec08", "new": "b001c390"},
            {"lib": "gui", "offset": 63861072, "orig": "55534883", "new": "b001c390"},
            {"lib": "vapi", "offset": 7559456, "orig": "4883ec08", "new": "b001c390"},
            {"lib": "vapi", "offset": 7559504, "orig": "55534883", "new": "b001c390"},
        ],
    },
    {
        "id": "ap_speed_limit",
        "name": "AP 速度限制",
        "source": "ZZctines/tesla-infoz-drive-modes-tlssc",
        "desc": "VAPI 侧 2 处分支放行 AP 速度限制",
        "patches": [
            {"lib": "vapi", "offset": 7900101, "orig": "83e07f", "new": "83c880"},
            {"lib": "vapi", "offset": 7932238, "orig": "83e001", "new": "31c090"},
        ],
    },
    {
        "id": "uss_ten_zone",
        "name": "超声波雷达10分区显示",
        "source": "ZZctines/tesla-infoz-drive-modes-tlssc",
        "desc": "VAPI updateValue 恒走标准/USS 分支 + 状态对象输入改回 RUBBERBAND_status",
        "patches": [
            {"lib": "vapi", "offset": 10066855, "orig": "0f85e3000000", "new": "909090909090"},
            {"lib": "vapi", "offset": 10068915, "orig": "01f33e00", "new": "091e3f00"},
        ],
    },
    {
        "id": "fsd_control",
        "name": "FSD 控制权",
        "source": "ZZctines/tesla-infoz-fsd-control",
        "desc": "放开 FSD 控制权与相关能力（12 个函数恒 true：FSD 控制/批准区域/应用/允许 FSD 控制/允许自动启用/驻车启动/面板启动/驻车启动偏好/目的地行为/DAS 驻车启动/DAS 全自动驾驶/全自动驾驶启用；GUI 12 处 + VAPI 12 处，共 24 处）",
        "patches": [
            {"lib": "gui", "offset": 63995552, "orig": "4157415641554154", "new": "b001c39090554154"},
            {"lib": "vapi", "offset": 7693984, "orig": "4157415641554154", "new": "b001c39090554154"},
            {"lib": "gui", "offset": 63981584, "orig": "4155415455534883", "new": "b001c39090534883"},
            {"lib": "vapi", "offset": 7680016, "orig": "4155415455534883", "new": "b001c39090534883"},
            {"lib": "gui", "offset": 63857824, "orig": "415455534883ec20", "new": "b001c3909083ec20"},
            {"lib": "vapi", "offset": 7556256, "orig": "415455534883ec20", "new": "b001c3909083ec20"},
            {"lib": "gui", "offset": 64005184, "orig": "4883ec08e887436b", "new": "b001c3909087436b"},
            {"lib": "vapi", "offset": 7703616, "orig": "4883ec08e837e5e5", "new": "b001c3909037e5e5"},
            {"lib": "gui", "offset": 63860672, "orig": "415455534883ec20", "new": "b001c3909083ec20"},
            {"lib": "vapi", "offset": 7559104, "orig": "415455534883ec20", "new": "b001c3909083ec20"},
            {"lib": "gui", "offset": 64004080, "orig": "415455534883ec20", "new": "b001c3909083ec20"},
            {"lib": "vapi", "offset": 7702512, "orig": "415455534883ec20", "new": "b001c3909083ec20"},
            {"lib": "gui", "offset": 64004512, "orig": "415455534883ec20", "new": "b001c3909083ec20"},
            {"lib": "vapi", "offset": 7702944, "orig": "415455534883ec20", "new": "b001c3909083ec20"},
            {"lib": "gui", "offset": 64004352, "orig": "4156534883ec2864", "new": "b001c39090ec2864"},
            {"lib": "vapi", "offset": 7702784, "orig": "4156534883ec2864", "new": "b001c39090ec2864"},
            {"lib": "gui", "offset": 64004672, "orig": "4155415455534883", "new": "b001c39090534883"},
            {"lib": "vapi", "offset": 7703104, "orig": "4155415455534883", "new": "b001c39090534883"},
            {"lib": "gui", "offset": 47042240, "orig": "4155415455534883", "new": "b001c39090534883"},
            {"lib": "vapi", "offset": 7968896, "orig": "4155415455534883", "new": "b001c39090534883"},
            {"lib": "gui", "offset": 47040880, "orig": "55534883ec286448", "new": "b001c39090286448"},
            {"lib": "vapi", "offset": 7967536, "orig": "55534883ec286448", "new": "b001c39090286448"},
            {"lib": "gui", "offset": 47041008, "orig": "55534883ec286448", "new": "b001c39090286448"},
            {"lib": "vapi", "offset": 7967664, "orig": "55534883ec286448", "new": "b001c39090286448"},
        ],
    },
]


def is_test_mode() -> bool:
    return os.environ.get("OTA_TEST_MODE") == "1"


def bind_mounts() -> set:
    """返回当前被挂载覆盖的文件路径集合（/proc/mounts，可用 OTA_PROC_MOUNTS 覆盖）。"""
    mp = Path(os.environ.get("OTA_PROC_MOUNTS", "/proc/mounts"))
    try:
        txt = mp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    out = set()
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].startswith("/"):
            out.add(parts[1])
    return out


def feature_map() -> dict:
    return {f["id"]: f for f in PATCH_FEATURES}


def visible_lib_path(lib_key: str) -> Path:
    """库当前对外可见的内容源：被 bind-mount 覆盖时读副本，否则读原厂库。"""
    lib = PATCH_LIBS[lib_key]
    orig = Path(lib["orig"])
    copy_path = PATCH_ROOT / lib["copy"]
    if str(orig) in bind_mounts() and copy_path.is_file():
        return copy_path
    return orig


def _read_at(path: Path, offset: int, length: int):
    if length <= 0:
        return b""
    try:
        with path.open("rb") as f:
            f.seek(offset)
            data = f.read(length)
            return data if len(data) == length else None
    except (OSError, ValueError):
        return None


def _feature_state(feat: dict) -> str:
    all_new, all_orig = True, True
    for p in feat["patches"]:
        orig_b = bytes.fromhex(p["orig"])
        new_b = bytes.fromhex(p["new"])
        cur = _read_at(visible_lib_path(p["lib"]), p["offset"], len(orig_b))
        if cur is None:
            return "missing"
        if cur != new_b:
            all_new = False
        if cur != orig_b:
            all_orig = False
    if all_new:
        return "applied"
    if all_orig:
        return "pristine"
    return "mismatch"


def _feature_checks(feat: dict) -> list:
    out = []
    for chk in feat.get("checks") or []:
        exp = bytes.fromhex(chk["expect"])
        cur = _read_at(visible_lib_path(chk["lib"]), chk["offset"], len(exp))
        out.append({
            "desc": chk["desc"], "lib": chk["lib"], "offset": chk["offset"],
            "ok": bool(cur is not None and cur == exp),
            "found": cur.hex() if cur is not None else None,
        })
    return out


def _plan_for_features(fids: list) -> dict:
    fmap = feature_map()
    plan: dict = {}
    for fid in fids:
        for p in fmap[fid]["patches"]:
            item = dict(p)
            item["feature"] = fid
            plan.setdefault(p["lib"], []).append(item)
    return plan


def patch_gates() -> dict:
    """应用/还原补丁前的安全联锁（比 OTA 清理更宽松：不要求有更新弹窗）。"""
    st = ota_state()
    flags = st.get("flags") or {}
    blocks: list = []
    gear = st.get("gear") or "UNKNOWN"
    if gear != "P":
        blocks.append("无法确认当前为驻车 P 档（仅允许 P 档应用补丁）" if gear == "UNKNOWN"
                      else f"当前档位为 {gear}，仅允许驻车 P 档应用补丁")
    if flags.get("in_progress") is True or flags.get("gateway_in_progress") is True:
        blocks.append("车机正在安装或网关正在刷写软件更新，禁止应用/还原固件补丁")
    if st.get("update_state") and BUSY_STATE_RE.match(st.get("update_state", "")):
        blocks.append(f"软件更新状态为 {st.get('update_state')}，处于安装/刷写阶段，禁止应用/还原补丁")
    busy = port_probe_busy()
    if busy:
        blocks.append(f"底层刷写状态机忙碌（{busy}），禁止应用/还原补丁")
    mount_busy = offline_mount_busy()
    if mount_busy:
        blocks.append(mount_busy + "，禁止应用/还原补丁")
    return {"blocks": blocks, "can_apply": not blocks, "gear": gear, "at": now_iso()}


def patch_status() -> dict:
    libs = []
    for key, lib in PATCH_LIBS.items():
        orig = Path(lib["orig"])
        copy_path = PATCH_ROOT / lib["copy"]
        info = {
            "key": key, "title": lib["title"], "orig": str(orig), "copy": str(copy_path),
            "mounted": str(orig) in bind_mounts(), "orig_exists": orig.is_file(),
            "copy_exists": copy_path.is_file(), "expected_size": lib.get("size"),
            "orig_size": None,
        }
        try:
            if orig.is_file():
                info["orig_size"] = orig.stat().st_size
        except OSError:
            pass
        libs.append(info)
    feats = []
    for f in PATCH_FEATURES:
        state = _feature_state(f)
        feats.append({
            "id": f["id"], "name": f["name"], "desc": f["desc"], "source": f["source"],
            "state": state, "applied": state == "applied", "pristine": state == "pristine",
            "patch_count": len(f["patches"]), "libs": sorted({p["lib"] for p in f["patches"]}),
            "checks": _feature_checks(f),
        })
    return {
        "ok": True, "firmware_target": FW_TARGET, "patch_root": str(PATCH_ROOT),
        "libs": libs, "features": feats,
        "applied_features": [f["id"] for f in feats if f["applied"]],
        "gates": patch_gates(), "at": now_iso(),
    }


def bind_mount_file(copy_path: Path, orig: str):
    if is_test_mode():
        return True, "test-mode skip mount"
    rc, out = run_cmd(["mount", "--bind", str(copy_path), orig], timeout=12)
    if rc != 0:
        return False, out.strip()[:300]
    rc2, out2 = run_cmd(["mount", "-o", "remount,bind,exec,nosuid,nodev", orig], timeout=12)
    if rc2 != 0:
        return False, ("remount: " + out2.strip())[:300]
    return True, "mounted"


def umount_file(orig: str):
    if is_test_mode():
        return True, "test-mode skip umount"
    rc, out = run_cmd(["umount", orig], timeout=12)
    if rc != 0:
        return False, out.strip()[:300]
    return True, "unmounted"


def restart_services(services: list) -> list:
    out = []
    if not services:
        return out
    if is_test_mode():
        return [{"svc": s, "rc": 0, "out": "test-mode skip restart"} for s in services]
    if not shutil.which("sv"):
        return [{"svc": s, "rc": 127, "out": "sv not found"} for s in services]
    for s in services:
        rc, txt = run_cmd(["sv", "restart", s], timeout=25)
        out.append({"svc": s, "rc": rc, "out": txt.strip()[:200]})
        time.sleep(0.3)
    return out


def _ordered_services(services) -> list:
    return sorted(set(services), key=lambda x: (0 if x == "qtcar" else 1, x))


def xpin_snapshot() -> str:
    try:
        return XPIN_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def xpin_write(val: str) -> bool:
    try:
        XPIN_PATH.write_text(val + "\n", encoding="utf-8")
        return True
    except OSError:
        return False


def apply_patches(features: list) -> dict:
    """按所选特性打补丁。未选择的库会被还原为原厂（整个补丁集按本次选择重建）。"""
    if not isinstance(features, (list, tuple)):
        return {"ok": False, "error": "features 必须是数组"}
    fmap = feature_map()
    wanted, unknown = [], []
    for raw in features:
        fid = str(raw).strip()
        if not fid:
            continue
        if fid not in fmap:
            unknown.append(fid)
        elif fid not in wanted:
            wanted.append(fid)
    if unknown:
        return {"ok": False, "error": "未知补丁特性: " + ", ".join(unknown)}
    if not wanted:
        return {"ok": False, "error": "未选择任何补丁特性（恢复原厂请点「恢复原厂」）"}
    gates = patch_gates()
    if gates["blocks"]:
        return {"ok": False, "error": "安全联锁未通过，已拒绝应用补丁", "blocks": gates["blocks"], "gates": gates}

    plan = _plan_for_features(wanted)

    # 1) 只读预检：基线大小 + 原字节（已打补丁的副本即 new 字节也接受）
    for lib_key, items in plan.items():
        lib = PATCH_LIBS[lib_key]
        vis = visible_lib_path(lib_key)
        if not vis.is_file():
            return {"ok": False, "error": f"找不到 {lib['title']} 库文件（{vis}），可能不适用于当前固件"}
        try:
            size = vis.stat().st_size
        except OSError as exc:
            return {"ok": False, "error": f"读取 {lib['title']} 失败: {exc}"}
        exp_size = lib.get("size")
        if exp_size and size != int(exp_size):
            return {"ok": False, "error": f"{lib['title']} 大小 {size} 与 {FW_TARGET} 基线 {exp_size} 不一致，已拒绝（固件可能已升级）"}
        for it in items:
            orig_b, new_b = bytes.fromhex(it["orig"]), bytes.fromhex(it["new"])
            cur = _read_at(vis, it["offset"], len(orig_b))
            if cur not in (orig_b, new_b):
                return {
                    "ok": False,
                    "error": f"{lib['title']} 偏移 {it['offset']} 原字节不匹配 {FW_TARGET} 基线，已拒绝（固件可能已升级）",
                    "lib": lib_key, "offset": it["offset"], "feature": it["feature"],
                }

    test = is_test_mode()
    xpin_before = xpin_snapshot()
    xpin_changed = False
    if not test and xpin_before == "1":
        xpin_changed = xpin_write("0")
    results: list = []
    errors: list = []
    warnings: list = []
    touched: list = []
    svc_res: list = []

    try:
        for lib_key, lib in PATCH_LIBS.items():
            orig = Path(lib["orig"])
            copy_path = PATCH_ROOT / lib["copy"]
            items = plan.get(lib_key) or []
            mounted = str(orig) in bind_mounts()

            if not items:
                # 不在本次选择内：若之前挂载了补丁副本则还原原厂
                if mounted:
                    uok, umsg = umount_file(str(orig))
                    if uok:
                        results.append({"lib": lib_key, "action": "reverted_unselected", "ok": True})
                        touched.extend(lib["services"])
                    else:
                        errors.append(f"{lib['title']} 还原（卸载）失败: {umsg}")
                if copy_path.exists():
                    try:
                        copy_path.unlink()
                    except OSError:
                        pass
                continue

            if mounted:
                uok, umsg = umount_file(str(orig))
                if not uok:
                    errors.append(f"{lib['title']} 卸载旧挂载失败: {umsg}")
                    continue
            if not orig.is_file():
                errors.append(f"{lib['title']} 原厂库不存在: {orig}")
                continue
            exp_size = lib.get("size")
            try:
                osize = orig.stat().st_size
            except OSError as exc:
                errors.append(f"读取 {lib['title']} 失败: {exc}")
                continue
            if exp_size and osize != int(exp_size):
                errors.append(f"{lib['title']} 大小 {osize} 与基线 {exp_size} 不一致，已跳过")
                continue
            bad = None
            for it in items:
                exp = bytes.fromhex(it["orig"])
                if _read_at(orig, it["offset"], len(exp)) != exp:
                    bad = it
                    break
            if bad is not None:
                errors.append(f"{lib['title']} 原厂字节校验失败（偏移 {bad['offset']}），已跳过")
                continue

            tmp = copy_path.with_name(copy_path.name + ".new")
            try:
                PATCH_ROOT.mkdir(parents=True, exist_ok=True)
                if tmp.exists():
                    tmp.unlink()
                shutil.copyfile(orig, tmp)
                try:
                    os.chmod(tmp, 0o644)
                except OSError:
                    pass
                with tmp.open("r+b") as f:
                    for it in items:
                        f.seek(it["offset"])
                        f.write(bytes.fromhex(it["new"]))
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                for it in items:
                    exp = bytes.fromhex(it["new"])
                    if _read_at(tmp, it["offset"], len(exp)) != exp:
                        raise OSError(f"打补丁后校验失败（偏移 {it['offset']}）")
                os.replace(tmp, copy_path)
            except OSError as exc:
                errors.append(f"{lib['title']} 生成补丁副本失败: {exc}")
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                continue

            mok, mmsg = bind_mount_file(copy_path, str(orig))
            if not mok:
                errors.append(f"{lib['title']} bind-mount 失败: {mmsg}")
                continue
            touched.extend(lib["services"])
            results.append({
                "lib": lib_key, "action": "patched", "ok": True,
                "patches": len(items), "copy": str(copy_path), "orig": str(orig),
                "test_mode": bool(test),
            })

        for fid in wanted:
            for chk in _feature_checks(fmap[fid]):
                if not chk["ok"]:
                    warnings.append(f"{fmap[fid]['name']} 检查项不符: {chk['desc']}（偏移 {chk['offset']}）")

        svc_res = restart_services(_ordered_services(touched))
        for s in svc_res:
            if s.get("rc") != 0:
                errors.append(f"服务重启失败 {s.get('svc')}: {s.get('out')}")
    finally:
        if xpin_changed:
            xpin_write("1")

    ok = not errors
    rec = {
        "at": now_iso(), "action": "patch_apply", "ok": ok, "features": wanted,
        "results": results, "errors": errors, "warnings": warnings,
        "services": svc_res, "test_mode": test,
    }
    append_action(rec)
    state_set(last_patch_action="apply", last_patch_result=rec)
    log(f"patch apply: features={wanted} ok={ok} errors={len(errors)}")
    out = dict(rec)
    if errors:
        out["error"] = "; ".join(errors)
    return out


def revert_patches() -> dict:
    gates = patch_gates()
    if gates["blocks"]:
        return {"ok": False, "error": "安全联锁未通过，已拒绝还原补丁", "blocks": gates["blocks"], "gates": gates}
    test = is_test_mode()
    xpin_before = xpin_snapshot()
    xpin_changed = False
    if not test and xpin_before == "1":
        xpin_changed = xpin_write("0")
    unmounted: list = []
    removed: list = []
    errors: list = []
    touched: list = []
    svc_res: list = []
    try:
        for key, lib in PATCH_LIBS.items():
            orig = str(lib["orig"])
            copy_path = PATCH_ROOT / lib["copy"]
            if orig in bind_mounts():
                uok, umsg = umount_file(orig)
                if uok:
                    unmounted.append(orig)
                    touched.extend(lib["services"])
                else:
                    errors.append(f"{lib['title']} 卸载失败: {umsg}")
            if copy_path.exists():
                try:
                    copy_path.unlink()
                    removed.append(str(copy_path))
                except OSError as exc:
                    errors.append(f"删除副本失败 {copy_path}: {exc}")
        svc_res = restart_services(_ordered_services(touched))
        for s in svc_res:
            if s.get("rc") != 0:
                errors.append(f"服务重启失败 {s.get('svc')}: {s.get('out')}")
    finally:
        if xpin_changed:
            xpin_write("1")

    not_pristine = []
    for lib_key, lib in PATCH_LIBS.items():
        vis = visible_lib_path(lib_key)
        if not vis.is_file():
            continue
        for feat in PATCH_FEATURES:
            for p in feat["patches"]:
                if p["lib"] != lib_key:
                    continue
                exp = bytes.fromhex(p["orig"])
                cur = _read_at(vis, p["offset"], len(exp))
                if cur is not None and cur != exp:
                    not_pristine.append(f"{lib['title']}@{p['offset']}")
    rec = {
        "at": now_iso(), "action": "patch_revert", "ok": not errors,
        "unmounted": unmounted, "removed": removed, "errors": errors,
        "services": svc_res, "pristine": not not_pristine,
        "not_pristine": sorted(set(not_pristine))[:20], "test_mode": test,
    }
    append_action(rec)
    state_set(last_patch_action="revert", last_patch_result=rec)
    log(f"patch revert: ok={rec['ok']} unmounted={len(unmounted)} errors={len(errors)}")
    out = dict(rec)
    if errors:
        out["error"] = "; ".join(errors)
    return out



# --------------------------------------------------------------------------- #
# 顶栏状态胶囊
# --------------------------------------------------------------------------- #
def update_statusbar(st: dict | None = None) -> None:
    try:
        if not STATUSBAR_DIR.is_dir():
            return
        if st is None:
            st = ota_state()
        ver = st.get("pending_version") or ""
        if ver:
            obj = {
                "app_id": APP_ID,
                "label": "OTA",
                "detail": f"待装 {ver}"[:32],
                "title": "OTA 弹窗固件清理",
                "subtitle": f"当前弹窗 {ver} · 点击查看并清理固件",
                "dot": "amber",
                "online": True,
                "theme": "auto",
                "display_mode": "compact",
                "anchor": "auto_left",
                "show_dot": True,
                "updated_at": now_iso(),
            }
        else:
            obj = {
                "app_id": APP_ID,
                "label": "OTA",
                "detail": "无更新",
                "title": "OTA 弹窗固件清理",
                "subtitle": "当前没有待安装的软件更新",
                "dot": "green",
                "online": True,
                "theme": "auto",
                "display_mode": "compact",
                "anchor": "auto_left",
                "show_dot": True,
                "updated_at": now_iso(),
            }
        tmp = STATUSBAR_DIR / f"{APP_ID}.json.tmp.{os.getpid()}"
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATUSBAR_DIR / f"{APP_ID}.json")
    except OSError as exc:
        log(f"statusbar skipped: {exc}")


def status(full: bool = False) -> dict:
    st = ota_state()
    out = {
        "ok": True,
        "app": APP_ID,
        "version": VERSION,
        "state": st,
        "config": config(),
        "last_action": state().get("last_result"),
        "spool_roots": [str(p) for p in spool_roots()],
    }
    if full:
        out["recent"] = recent_actions(10)
        out["last_scan"] = load_json(LAST_SCAN_FILE, None)
    return out


# --------------------------------------------------------------------------- #
# HTTP 服务
# --------------------------------------------------------------------------- #
def html_path() -> Path:
    return Path(__file__).resolve().parent.parent / "http" / "index.html"


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = f"PlaidBoxOtaCleaner/{VERSION}"

    def log_message(self, fmt, *args):
        log(f"HTTP {self.address_string()} {fmt % args}")

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send(self, code: int, obj, html: bool = False):
        body = obj.encode("utf-8") if html else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "text/html; charset=utf-8" if html else "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 65536:
                return {}
            obj = json.loads(self.rfile.read(n).decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except (ValueError, OSError):
            return {}

    def _serve_html(self):
        try:
            html = html_path().read_text(encoding="utf-8")
            return self._send(200, html, html=True)
        except OSError:
            return self._send(404, {"ok": False, "error": "index.html missing"})

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = u.path
        try:
            if path in ("/", "/index.html"):
                return self._serve_html()
            if path == "/api/status":
                full = urllib.parse.parse_qs(u.query).get("full", ["0"])[0] in ("1", "true", "yes")
                return self._send(200, status(full=full))
            if path == "/api/scan":
                return self._send(200, scan_ota())
            if path == "/api/log":
                q = urllib.parse.parse_qs(u.query)
                try:
                    limit = int(q.get("limit", ["20"])[0])
                except ValueError:
                    limit = 20
                return self._send(200, {"ok": True, "actions": recent_actions(limit)})
            if path == "/api/diag":
                st = ota_state()
                return self._send(200, {"ok": True, "state": st, "scan": scan_spool(st)})
            if path == "/api/patches":
                return self._send(200, patch_status())
            return self._send(404, {"ok": False, "error": "not found"})
        except Exception as exc:  # noqa: BLE001
            log(f"GET error: {exc}")
            return self._send(500, {"ok": False, "error": str(exc)})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/scan":
                return self._send(200, scan_ota())
            if path == "/api/delete":
                body = self._body()
                if "confirm" not in body:
                    return self._send(400, {"ok": False, "error": "missing confirm version"})
                cp = body.get("clear_popup")
                return self._send(200, delete_pending(str(body.get("confirm", "")), None if cp is None else bool(cp)))
            if path == "/api/config":
                body = self._body()
                cfg = config()
                for k in DEFAULT_CONFIG:
                    if k in body:
                        cfg[k] = bool(body[k])
                save_json(CONFIG_FILE, cfg)
                return self._send(200, {"ok": True, "config": cfg})
            if path == "/api/patches/apply":
                body = self._body()
                feats = body.get("features")
                if not isinstance(feats, list):
                    return self._send(400, {"ok": False, "error": "missing features"})
                return self._send(200, apply_patches([str(x) for x in feats]))
            if path == "/api/patches/revert":
                return self._send(200, revert_patches())
            return self._send(404, {"ok": False, "error": "not found"})
        except Exception as exc:  # noqa: BLE001
            log(f"POST error: {exc}")
            return self._send(500, {"ok": False, "error": str(exc)})


class Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def watcher_loop() -> None:
    while True:
        try:
            update_statusbar()
        except Exception as exc:  # noqa: BLE001
            log(f"watcher error: {exc}")
        time.sleep(20)


def serve() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        httpd = Server((BIND, PORT), Handler)
    except OSError as exc:
        log(f"bind {BIND}:{PORT} failed: {exc}")
        return 1
    log(f"serving on http://{BIND}:{PORT} version={VERSION}")
    try:
        update_statusbar()
    except Exception:  # noqa: BLE001
        pass
    t = threading.Thread(target=watcher_loop, name="ota-statusbar", daemon=True)
    t.start()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "serve":
        return serve()
    if cmd == "status":
        out = status(full="--full" in sys.argv)
    elif cmd == "scan":
        out = scan_ota()
    elif cmd == "delete":
        if len(sys.argv) < 3:
            out = {"ok": False, "error": "usage: delete <version> [--no-clear]"}
        else:
            clear = None
            if "--no-clear" in sys.argv:
                clear = False
            out = delete_pending(sys.argv[2], clear)
    elif cmd == "patches":
        out = patch_status()
    elif cmd == "patch-apply":
        feats = []
        for a in sys.argv[2:]:
            if a == "all":
                feats.extend(f["id"] for f in PATCH_FEATURES)
            else:
                feats.extend(x.strip() for x in a.split(",") if x.strip())
        out = apply_patches(feats)
    elif cmd == "patch-revert":
        out = revert_patches()
    elif cmd == "statusbar":
        update_statusbar()
        out = {"ok": True}
    elif cmd == "token":
        out = {"ok": True, "note": "local-only app, no remote token"}
    else:
        out = {"ok": False, "error": f"unknown command: {cmd}"}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
