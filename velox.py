#!/usr/bin/env python3
"""
VELOX - Fast, Exact, Verified backup TUI.
Cross-platform: Windows (robocopy engine) + Linux/macOS (rsync or native engine).
Pure standard library. Python 3.8+.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

APP = "VELOX"
VERSION = "2.1.0"
IS_WIN = os.name == "nt"
SEP = os.sep

# ============================================================================
#  Small utilities
# ============================================================================

class VeloxError(Exception):
    pass


class Cancelled(Exception):
    pass


def human_size(n) -> str:
    if n is None:
        return "-"
    n = float(n)
    neg = n < 0
    n = abs(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            if unit == "B":
                s = "%d %s" % (int(round(n)), unit)
            elif n >= 100:
                s = "%.0f %s" % (n, unit)
            elif n >= 10:
                s = "%.1f %s" % (n, unit)
            else:
                s = "%.2f %s" % (n, unit)
            return ("-" if neg else "") + s
        n /= 1024.0
    return str(n)


def human_int(n) -> str:
    try:
        return "{:,}".format(int(n))
    except Exception:
        return str(n)


def human_time(sec) -> str:
    if sec is None:
        return "--:--:--"
    try:
        sec = float(sec)
    except Exception:
        return "--:--:--"
    if math.isnan(sec) or math.isinf(sec) or sec < 0:
        return "--:--:--"
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h >= 100:
        return "%dh %02dm" % (h, m)
    return "%02d:%02d:%02d" % (h, m, s)


def human_speed(bps) -> str:
    if bps is None or bps <= 0 or math.isnan(bps) or math.isinf(bps):
        return "-"
    return human_size(bps) + "/s"


def human_duration_short(sec) -> str:
    try:
        sec = float(sec)
    except Exception:
        return "-"
    if math.isnan(sec) or math.isinf(sec) or sec < 0:
        return "-"
    if sec < 60:
        return "%ds" % int(round(sec))
    if sec < 3600:
        return "%dm %02ds" % (int(sec // 60), int(sec % 60))
    return "%dh %02dm" % (int(sec // 3600), int((sec % 3600) // 60))


def trunc(s: str, n: int) -> str:
    if n <= 0:
        return ""
    if len(s) <= n:
        return s
    if n == 1:
        return "…"
    return s[: n - 1] + "…"


def trunc_mid(s: str, n: int) -> str:
    if n <= 0:
        return ""
    if len(s) <= n:
        return s
    if n <= 3:
        return "…"[:n]
    keep = n - 1
    left = keep // 3
    right = keep - left
    return s[:left] + "…" + s[-right:]


def config_dir() -> Path:
    if IS_WIN:
        base = os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "Velox"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "velox"


def state_dir() -> Path:
    if IS_WIN:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "Velox"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "velox"


def load_config() -> dict:
    try:
        p = config_dir() / "config.json"
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def save_config(cfg: dict) -> None:
    try:
        d = config_dir()
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "config.json.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, d / "config.json")
    except Exception:
        pass


def clean_path_input(s: str) -> str:
    s = (s or "").strip().strip('"').strip("'").strip()
    if not s:
        return ""
    s = os.path.expandvars(os.path.expanduser(s))
    return s


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(p)))


def same_path(a: str, b: str) -> bool:
    return _norm(a) == _norm(b)


def is_within(child: str, parent: str) -> bool:
    try:
        c = _norm(child)
        p = _norm(parent)
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False  # different drives on Windows


def is_root_path(p: str) -> bool:
    p = os.path.abspath(p)
    return os.path.dirname(p) == p


def nearest_existing_dir(p: str) -> str:
    cur = os.path.abspath(p)
    while cur and not os.path.isdir(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return cur


def open_in_file_manager(path: str) -> None:
    try:
        if IS_WIN:
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


# ============================================================================
#  Job resolution (source / destination semantics)
# ============================================================================

@dataclass
class Job:
    kind: str            # 'dir' or 'file'
    src: str             # absolute source (folder or file)
    dst: str             # absolute final target (folder for dir kind, file path for file kind)
    copy_src: str        # folder given to the copy engine
    copy_dst: str        # destination folder given to the copy engine
    file_filter: str     # '' for folder jobs, file name for single-file jobs
    mirror: bool
    include_folder: bool = False   # ON: copy the source folder itself inside Destination

    @property
    def src_parent_empty(self) -> bool:
        return not self.file_filter


def _leaf(p: str) -> str:
    return os.path.basename(os.path.normpath(os.path.abspath(p)))


def _same_name(a: str, b: str) -> bool:
    return os.path.normcase(a) == os.path.normcase(b)


def resolve_job(source_text: str, dest_text: str, mirror: bool, include_folder: bool = False) -> Job:
    """Turn user input into a fully resolved, validated job.

    Folder sources:
      include_folder=False -> Destination is the exact target folder and receives only the source contents.
      include_folder=True  -> the source folder itself is placed inside Destination (Destination\\folder-name).
    """
    src_raw = clean_path_input(source_text)
    dst_raw = clean_path_input(dest_text)
    if not src_raw:
        raise VeloxError("Enter a source folder or file.")
    if not dst_raw:
        raise VeloxError("Enter a destination folder.")

    src = os.path.abspath(src_raw)
    dst_in = os.path.abspath(dst_raw)
    dst_had_trailing_sep = dst_raw.endswith("/") or dst_raw.endswith("\\")

    if not os.path.exists(src):
        raise VeloxError("Source not found: %s" % src)

    if os.path.isdir(src):
        if is_root_path(src):
            raise VeloxError("Source cannot be a drive root. Pick a folder inside it.")
        # Destination itself is always a folder, never a file.
        if os.path.exists(dst_in) and not os.path.isdir(dst_in):
            raise VeloxError("Destination exists and is a file: %s" % dst_in)
        if is_root_path(dst_in) and not include_folder:
            raise VeloxError("Destination cannot be a drive root.")
        # Folder OFF -> Destination receives the source contents (exact target folder).
        # Folder ON  -> Destination is the parent; the source folder itself lands inside it.
        target = os.path.join(dst_in, _leaf(src)) if include_folder else dst_in
        target = os.path.abspath(target)
        if is_root_path(target):
            raise VeloxError("Destination cannot be a drive root.")
        if same_path(target, src):
            raise VeloxError("Destination resolves to the source folder itself. Pick its parent folder or turn Folder OFF.")
        if is_within(target, src):
            raise VeloxError("Destination cannot be inside the source folder.")
        if is_within(src, target):
            raise VeloxError("Source cannot be inside the destination folder (recursion).")
        return Job(kind="dir", src=src, dst=target, copy_src=src, copy_dst=target, file_filter="",
                   mirror=mirror, include_folder=bool(include_folder))

    # ---- single file source ----
    if not os.path.isfile(src):
        raise VeloxError("Source is not a regular file or folder: %s" % src)
    name = os.path.basename(src)

    if dst_had_trailing_sep:
        target = os.path.join(dst_in, name)
    elif os.path.isdir(dst_in):
        target = os.path.join(dst_in, name)
    elif os.path.exists(dst_in):
        if not _same_name(os.path.basename(dst_in), name):
            raise VeloxError("Destination file exists with a different name. Use a folder or the same file name.")
        target = dst_in
    else:
        if _same_name(os.path.basename(dst_in), name):
            target = dst_in
        else:
            target = os.path.join(dst_in, name)

    target = os.path.abspath(target)
    if same_path(target, src):
        raise VeloxError("Source and destination are the same file.")
    if is_root_path(target):
        raise VeloxError("Destination cannot be a drive root.")
    parent = os.path.dirname(target)
    if is_root_path(parent) and parent == target:
        raise VeloxError("Invalid destination.")
    return Job(kind="file", src=src, dst=target, copy_src=os.path.dirname(src), copy_dst=parent, file_filter=name, mirror=False)


# ============================================================================
#  Run state (shared between engine worker thread and UI)
# ============================================================================

class RunState:
    def __init__(self):
        self.lock = threading.Lock()
        self.d = {
            "phase": "scan",
            "order": ["scan", "copy", "verify"],
            "determinate": False,
            "bytes_done": 0,
            "bytes_total": 0,
            "files_done": 0,
            "files_total": 0,
            "current": "",
            "info": "",
            "result": None,
            "cancelling": False,
        }
        self.finished = threading.Event()
        self.cancel = threading.Event()

    def update(self, **kw):
        with self.lock:
            self.d.update(kw)

    def snap(self) -> dict:
        with self.lock:
            return dict(self.d)


# ============================================================================
#  Robocopy engine (Windows)
# ============================================================================

RE_ROBO_FILE = re.compile(r"^\t[^\t\*]*\t+\s*(\d+)\t(.+)$")
RE_ROBO_DIR = re.compile(r"^\t[^\t\*]*\t(.+\\)$")
RE_ROBO_EXTRA = re.compile(r"^\t\s*\*EXTRA\b")
RE_ROBO_MISMATCH = re.compile(r"^\t\s*\*MISMATCH\b")
RE_ROBO_PCT = re.compile(r"^\s*(\d+(?:[.,]\d+)?)%\s*$")

NO_WINDOW = 0x08000000 if IS_WIN else 0


class LogTail:
    """Incrementally reads a UTF-16LE robocopy /UNILOG file as it grows."""

    def __init__(self, path: Path):
        self.path = str(path)
        self.pos = 0
        self.pending = ""

    def tokens(self):
        try:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                data = f.read()
        except FileNotFoundError:
            return []
        except OSError:
            return []
        if len(data) % 2:
            data = data[:-1]
        if not data:
            return []
        self.pos += len(data)
        text = self.pending + data.decode("utf-16-le", errors="replace")
        parts = re.split(r"[\r\n]", text)
        self.pending = parts[-1]
        out = [p for p in parts[:-1] if p]
        return out


class RobocopyEngine:
    name = "robocopy"
    display = "robocopy"

    def __init__(self, log_dir: Path, threads: int, state: RunState):
        self.log_dir = log_dir
        self.threads = threads
        self.state = state
        self.exe = shutil.which("robocopy") or os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "robocopy.exe")

    # ---- helpers ---------------------------------------------------------
    def _run(self, args, tail, on_token, cancel, poll=0.1):
        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=NO_WINDOW)
        cancelled = False
        while True:
            if cancel.is_set():
                cancelled = True
                try:
                    proc.kill()
                except Exception:
                    pass
                break
            rc = proc.poll()
            for tok in tail.tokens():
                on_token(tok)
            if rc is not None:
                break
            time.sleep(poll)
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        for tok in tail.tokens():
            on_token(tok)
        return proc.returncode if proc.returncode is not None else -1, cancelled

    def _scan(self, job: Job, mirror_scan: bool, tag: str, cancel):
        log = self.log_dir / (tag + ".log")
        if job.kind == "dir":
            mode = "/MIR" if mirror_scan else "/E"
            args = [self.exe, job.copy_src, job.copy_dst, mode]
        else:
            args = [self.exe, job.copy_src, job.copy_dst, job.file_filter]
        args += ["/L", "/COPY:DAT", "/DCOPY:DAT", "/XJ", "/R:0", "/W:0", "/NP", "/BYTES", "/UNILOG:" + str(log)]
        tail = LogTail(log)
        acc = {"files": 0, "bytes": 0, "extras": 0, "mismatches": 0}

        def on_token(tok):
            if RE_ROBO_MISMATCH.match(tok):
                # e.g. a file in the source where the destination has a folder (or vice versa)
                acc["mismatches"] += 1
                self.state.update(info="Found %s conflicting path(s) between file and folder" % human_int(acc["mismatches"]))
                return
            if RE_ROBO_EXTRA.match(tok):
                acc["extras"] += 1
                self.state.update(info="Found %s files · %s to copy · %s extra" % (
                    human_int(acc["files"]), human_size(acc["bytes"]), human_int(acc["extras"])),
                    files_done=acc["files"], bytes_done=acc["bytes"])
                return
            m = RE_ROBO_FILE.match(tok)
            if m:
                acc["files"] += 1
                acc["bytes"] += int(m.group(1))
                self.state.update(info="Found %s files · %s to copy%s" % (
                    human_int(acc["files"]), human_size(acc["bytes"]),
                    (" · %s extra" % human_int(acc["extras"])) if acc["extras"] else ""),
                    files_done=acc["files"], bytes_done=acc["bytes"])
            # directory header tokens are ignored

        rc, cancelled = self._run(args, tail, on_token, cancel)
        return {"files": acc["files"], "bytes": acc["bytes"], "extras": acc["extras"],
                "mismatches": acc["mismatches"], "exit": rc, "cancelled": cancelled, "log": str(log)}

    # ---- public engine API ----------------------------------------------
    def scan(self, job: Job, cancel):
        res = self._scan(job, job.mirror, "scan", cancel)
        if res["cancelled"]:
            raise Cancelled()
        if res["exit"] >= 8:
            raise VeloxError("Scan failed (robocopy exit code %d). See log: %s" % (res["exit"], res["log"]))
        if res["mismatches"]:
            raise VeloxError("Destination has %s conflicting path(s): a file exists where the source has a folder (or vice versa). Rename or remove them and retry. Log: %s"
                             % (human_int(res["mismatches"]), res["log"]))
        return {"files": res["files"], "bytes": res["bytes"], "extras": res["extras"]}

    def choose_multithread(self, plan) -> bool:
        files = plan["files"]
        if files < 64:
            return False
        avg = plan["bytes"] / float(files) if files else 0
        return avg < 64 * 1024 * 1024

    def copy(self, job: Job, plan, cancel):
        use_mt = self.choose_multithread(plan)
        log = self.log_dir / "copy.log"
        if job.kind == "dir":
            args = [self.exe, job.copy_src, job.copy_dst, "/MIR" if job.mirror else "/E"]
        else:
            args = [self.exe, job.copy_src, job.copy_dst, job.file_filter]
        args += ["/COPY:DAT", "/DCOPY:DAT", "/XJ", "/R:3", "/W:2", "/BYTES"]
        if use_mt:
            args += ["/NP", "/MT:%d" % self.threads]
        args += ["/UNILOG:" + str(log)]

        total_bytes = plan["bytes"]
        total_files = plan["files"]
        self.state.update(phase="copy", determinate=(total_bytes > 0 or total_files == 0),
                          bytes_total=total_bytes, files_total=total_files,
                          bytes_done=0, files_done=0, current="", info="Copying with robocopy" + (" (multi-thread %d)" % self.threads if use_mt else ""))

        tail = LogTail(log)
        cs = {"done_bytes": 0, "done_files": 0, "cur_file": "", "cur_size": 0, "cur_pct": 0.0, "cur_dir": job.copy_src.rstrip("\\/") + "\\"}
        cancelled = [False]

        def finalize_current():
            if cs["cur_file"]:
                cs["done_bytes"] += int(cs["cur_size"] * (cs["cur_pct"] / 100.0))
                cs["done_files"] += 1

        def on_token(tok):
            if use_mt:
                m = RE_ROBO_FILE.match(tok)
                if m:
                    cs["done_bytes"] += int(m.group(1))
                    cs["done_files"] += 1
                    cs["cur_file"] = m.group(2)
                    self.state.update(bytes_done=min(cs["done_bytes"], total_bytes) if total_bytes else cs["done_bytes"],
                                      files_done=cs["done_files"], current=cs["cur_file"])
                return
            # single-thread: file line marks the START of a file, then % tokens stream
            m = RE_ROBO_FILE.match(tok)
            if m:
                if cs["cur_file"]:
                    finalize_current()
                cs["cur_size"] = int(m.group(1))
                cs["cur_file"] = m.group(2)
                cs["cur_pct"] = 0.0
                shown = job.copy_src.rstrip("\\/") + "\\" + cs["cur_file"]
                self.state.update(bytes_done=min(cs["done_bytes"], total_bytes) if total_bytes else cs["done_bytes"],
                                  files_done=cs["done_files"], current=shown)
                return
            m = RE_ROBO_PCT.match(tok)
            if m and cs["cur_file"]:
                try:
                    p = float(m.group(1).replace(",", "."))
                except ValueError:
                    return
                cs["cur_pct"] = min(100.0, p)
                processed = cs["done_bytes"] + cs["cur_size"] * (cs["cur_pct"] / 100.0)
                if total_bytes:
                    processed = min(processed, total_bytes)
                self.state.update(bytes_done=int(processed), files_done=cs["done_files"],
                                  current=job.copy_src.rstrip("\\/") + "\\" + cs["cur_file"])
                return
            m = RE_ROBO_DIR.match(tok)
            if m:
                cs["cur_dir"] = m.group(1)

        def run_wrapper():
            rc, cancelled_flag = self._run(args, tail, on_token, cancel)
            cancelled[0] = cancelled_flag
            return rc

        rc = run_wrapper()
        if not use_mt and cs["cur_file"]:
            # last file: use its percentage for the final byte count
            processed = cs["done_bytes"] + int(cs["cur_size"] * (cs["cur_pct"] / 100.0))
            cs["done_bytes_final"] = processed
        else:
            cs["done_bytes_final"] = cs["done_bytes"]
        if cancelled[0]:
            raise Cancelled()
        ok = rc < 8
        return {"ok": ok, "exit": rc, "use_mt": use_mt, "log": str(log),
                "bytes_done": cs["done_bytes_final"], "files_done": cs["done_files"]}

    def verify(self, job: Job, cancel):
        res = self._scan(job, job.mirror, "verify", cancel)
        if res["cancelled"]:
            raise Cancelled()
        ok = (res["exit"] < 8 and res["files"] == 0 and res["mismatches"] == 0
              and (not job.mirror or res["extras"] == 0))
        return {"ok": ok, "files": res["files"], "bytes": res["bytes"], "extras": res["extras"],
                "mismatches": res["mismatches"], "exit": res["exit"], "log": res["log"]}


# ============================================================================
#  Filesystem helpers shared by native engine + deep verify
# ============================================================================

REPARSE_FLAG = 0x400


def force_remove_file(path: str) -> None:
    try:
        os.remove(path)
    except PermissionError:
        try:
            os.chmod(path, 0o666)
        except OSError:
            pass
        os.remove(path)


def rmtree_force(path: str) -> None:
    if os.path.islink(path) or not os.path.isdir(path):
        try:
            force_remove_file(path)
        except OSError:
            try:
                os.rmdir(path)
            except OSError:
                pass
        return
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            force_remove_file(os.path.join(root, f))
        for d in dirs:
            p = os.path.join(root, d)
            try:
                os.rmdir(p)
            except OSError:
                try:
                    os.chmod(p, 0o777)
                except OSError:
                    pass
                try:
                    os.rmdir(p)
                except OSError:
                    pass
    try:
        os.rmdir(path)
    except PermissionError:
        try:
            os.chmod(path, 0o777)
        except OSError:
            pass
        os.rmdir(path)


def walk_tree(root: str, cancel=None):
    """Return (files, dirs, skipped) for root. files = [(rel, path, size, mtime_ns)].
    Symlinks / junctions / reparse points are skipped (never followed)."""
    files = []
    dirs = []
    skipped = 0
    stack = [("", root)]
    while stack:
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        rel_dir, path = stack.pop()
        try:
            with os.scandir(path) as it:
                items = list(it)
        except OSError:
            continue
        for e in items:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            attrs = getattr(st, "st_file_attributes", 0)
            if (attrs & REPARSE_FLAG) or e.is_symlink():
                skipped += 1
                continue
            rel = e.name if rel_dir == "" else rel_dir + SEP + e.name
            try:
                if e.is_dir(follow_symlinks=False):
                    dirs.append(rel)
                    stack.append((rel, e.path))
                elif e.is_file(follow_symlinks=False):
                    files.append((rel, e.path, st.st_size, st.st_mtime_ns))
            except OSError:
                continue
    return files, dirs, skipped


def sha256_file(path: str, cancel, on_bytes=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb", buffering=0) as f:
        while True:
            if cancel.is_set():
                raise Cancelled()
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            if on_bytes is not None:
                on_bytes(len(chunk))
    return h.hexdigest()


# ============================================================================
#  Rsync engine (Linux / macOS, when rsync is installed)
# ============================================================================

class RsyncEngine:
    name = "rsync"
    display = "rsync"

    def __init__(self, log_dir: Path, threads: int, state: RunState):
        self.log_dir = log_dir
        self.threads = threads
        self.state = state
        self.exe = shutil.which("rsync") or "rsync"

    def _env(self):
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        env["LANG"] = "C"
        return env

    def _specs(self, job: Job):
        if job.kind == "dir":
            return job.copy_src.rstrip("/\\") + "/", job.copy_dst.rstrip("/\\") + "/"
        return job.src, job.copy_dst.rstrip("/\\") + "/"

    @staticmethod
    def _stat_int(text, key):
        m = re.search(re.escape(key) + r":\s*([\d,]+)", text)
        if not m:
            return 0
        try:
            return int(m.group(1).replace(",", ""))
        except ValueError:
            return 0

    def _dry(self, job: Job, mirror_scan: bool, tag: str, cancel):
        src, dst = self._specs(job)
        outfile = self.log_dir / (tag + ".out")
        errfile = self.log_dir / (tag + ".err")
        args = [self.exe, "-a", "-n", "--stats", "--no-human-readable", "--no-inc-recursive"]
        if job.kind == "dir" and mirror_scan:
            args.append("--delete")
        args += [src, dst]
        cancelled = False
        with open(outfile, "wb") as of, open(errfile, "wb") as ef:
            proc = subprocess.Popen(args, stdout=of, stderr=ef, env=self._env())
            while proc.poll() is None:
                if cancel.is_set():
                    cancelled = True
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    break
                time.sleep(0.08)
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
        rc = proc.returncode if proc.returncode is not None else -1
        try:
            text = outfile.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        err = ""
        try:
            err = errfile.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
        files = self._stat_int(text, "Number of regular files transferred")
        nbytes = self._stat_int(text, "Total transferred file size")
        extras = 0
        if job.kind == "dir" and mirror_scan:
            extras = self._stat_int(text, "Number of deleted files")
        return {"files": files, "bytes": nbytes, "extras": extras, "exit": rc, "cancelled": cancelled, "err": err}

    def scan(self, job: Job, cancel):
        res = self._dry(job, job.mirror, "scan", cancel)
        if res["cancelled"]:
            raise Cancelled()
        if res["exit"] not in (0, 24):
            raise VeloxError("Scan failed (rsync exit code %d). %s" % (res["exit"], trunc(res["err"], 200)))
        return {"files": res["files"], "bytes": res["bytes"], "extras": res["extras"]}

    def copy(self, job: Job, plan, cancel):
        import queue as _queue

        src, dst = self._specs(job)
        errfile = self.log_dir / "copy.err"
        args = [self.exe, "-a", "--info=progress2", "--no-inc-recursive", "--outbuf=L"]
        if job.kind == "dir" and job.mirror:
            args.append("--delete")
        args += [src, dst]
        total_bytes = plan["bytes"]
        total_files = plan["files"]
        self.state.update(phase="copy", determinate=(total_bytes > 0), bytes_total=total_bytes,
                          files_total=total_files, bytes_done=0, files_done=0, current="",
                          info="Copying with rsync")
        q = _queue.Queue()
        ef = open(errfile, "wb")
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=ef, env=self._env())

        def reader():
            try:
                while True:
                    chunk = proc.stdout.read(4096)
                    if not chunk:
                        break
                    q.put(chunk)
            except Exception:
                pass
            finally:
                q.put(None)

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        re_pct = re.compile(r"(\d+)%")
        re_xfr = re.compile(r"xfr#(\d+)")
        buf = ""
        cancelled = False
        files_done = 0
        bytes_done = 0
        done = False

        def handle_line(line):
            nonlocal files_done, bytes_done
            m = re_pct.search(line)
            if not m:
                return
            pct = min(100, int(m.group(1)))
            bytes_done = int(total_bytes * pct / 100.0) if total_bytes else total_bytes
            mf = re_xfr.search(line)
            if mf:
                try:
                    files_done = min(total_files, int(mf.group(1)))
                except ValueError:
                    pass
            self.state.update(bytes_done=bytes_done, files_done=files_done)

        while True:
            if cancel.is_set():
                cancelled = True
                try:
                    proc.kill()
                except Exception:
                    pass
                break
            try:
                chunk = q.get(timeout=0.1)
            except _queue.Empty:
                if proc.poll() is not None:
                    # drain remaining
                    while True:
                        try:
                            c = q.get_nowait()
                        except _queue.Empty:
                            break
                        if c is None:
                            done = True
                            break
                        buf += c.decode("utf-8", errors="replace")
                        parts = re.split(r"[\r\n]", buf)
                        buf = parts[-1]
                        for line in parts[:-1]:
                            handle_line(line)
                    break
                continue
            if chunk is None:
                break
            buf += chunk.decode("utf-8", errors="replace")
            parts = re.split(r"[\r\n]", buf)
            buf = parts[-1]
            for line in parts[:-1]:
                handle_line(line)

        try:
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        th.join(timeout=1.0)
        try:
            ef.close()
        except Exception:
            pass
        rc = proc.returncode if proc.returncode is not None else -1
        if cancelled:
            raise Cancelled()
        ok = rc in (0, 24)
        err = ""
        if not ok:
            try:
                err = errfile.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                pass
        if ok:
            bytes_done = total_bytes
            files_done = total_files
        return {"ok": ok, "exit": rc, "bytes_done": bytes_done, "files_done": files_done,
                "error": (None if ok else "rsync failed (exit code %d). %s" % (rc, trunc(err, 200)))}

    def verify(self, job: Job, cancel):
        res = self._dry(job, job.mirror, "verify", cancel)
        if res["cancelled"]:
            raise Cancelled()
        ok = res["exit"] in (0, 24) and res["files"] == 0 and (not job.mirror or res["extras"] == 0)
        return {"ok": ok, "files": res["files"], "bytes": res["bytes"], "extras": res["extras"],
                "exit": res["exit"], "log": str(self.log_dir / "verify.out")}


# ============================================================================
#  Native Python engine (fallback for Linux/macOS without rsync; also universal)
# ============================================================================

class NativeEngine:
    name = "native"
    display = "native python"

    def __init__(self, log_dir: Path, threads: int, state: RunState):
        self.log_dir = log_dir
        self.threads = threads
        self.state = state

    def _diff(self, job: Job):
        cancel = self.state.cancel
        if job.kind == "file":
            st = os.stat(job.src)
            files = [(job.file_filter, job.src, st.st_size, st.st_mtime_ns)]
            dirs = []
            skipped = 0
        else:
            files, dirs, skipped = walk_tree(job.src, cancel=cancel)

        to_copy = []
        found_bytes = 0
        for rel, path, size, mtime in files:
            if cancel.is_set():
                raise Cancelled()
            dst = os.path.join(job.copy_dst, rel)
            need = True
            try:
                if not os.path.isdir(dst) and os.path.isfile(dst):
                    ds = os.stat(dst)
                    need = ds.st_size != size or abs(ds.st_mtime - mtime / 1e9) > 2.0
            except OSError:
                need = True
            if need:
                to_copy.append((rel, path, dst, size))
                found_bytes += size
                if len(to_copy) % 32 == 0:
                    self.state.update(info="Found %s files · %s to copy" % (human_int(len(to_copy)), human_size(found_bytes)),
                                      files_done=len(to_copy), bytes_done=found_bytes)

        extras = []
        if job.mirror and job.kind == "dir":
            src_files = set(f[0] for f in files)
            src_dirs = set(dirs)
            stack = [("", job.copy_dst)]
            while stack:
                if cancel.is_set():
                    raise Cancelled()
                rel_dir, path = stack.pop()
                try:
                    with os.scandir(path) as it:
                        items = list(it)
                except OSError:
                    continue
                for e in items:
                    rel = e.name if rel_dir == "" else rel_dir + SEP + e.name
                    try:
                        st = e.stat(follow_symlinks=False)
                        attrs = getattr(st, "st_file_attributes", 0)
                        if e.is_symlink() or (attrs & REPARSE_FLAG):
                            extras.append(("file", rel, e.path))
                            continue
                        if e.is_dir(follow_symlinks=False):
                            if rel in src_files:
                                continue  # file will replace this dir during copy
                            if rel in src_dirs:
                                stack.append((rel, e.path))
                            else:
                                extras.append(("dir", rel, e.path))
                        else:
                            if rel not in src_files and rel not in src_dirs:
                                extras.append(("file", rel, e.path))
                    except OSError:
                        continue
        return to_copy, extras, found_bytes, skipped

    def scan(self, job: Job, cancel):
        to_copy, extras, found_bytes, skipped = self._diff(job)
        return {"files": len(to_copy), "bytes": found_bytes, "extras": len(extras)}

    def copy(self, job: Job, plan, cancel):
        to_copy, extras, found_bytes, skipped = self._diff(job)
        total_bytes = found_bytes
        total_files = len(to_copy)
        self.state.update(phase="copy", determinate=(total_bytes > 0), bytes_total=total_bytes,
                          files_total=total_files, bytes_done=0, files_done=0, current="",
                          info="Copying with native engine (%d threads)" % self.threads)
        lock = threading.Lock()
        done = {"bytes": 0, "files": 0}
        errors = []

        def worker(item):
            rel, src, dst, size = item
            if cancel.is_set():
                raise Cancelled()
            try:
                parent = os.path.dirname(dst)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                if os.path.isdir(dst) and not os.path.islink(dst):
                    rmtree_force(dst)
                elif os.path.lexists(dst):
                    try:
                        os.chmod(dst, 0o666)
                    except OSError:
                        pass
                    force_remove_file(dst)
                with open(src, "rb") as fi, open(dst, "wb") as fo:
                    while True:
                        if cancel.is_set():
                            raise Cancelled()
                        buf = fi.read(1024 * 1024)
                        if not buf:
                            break
                        fo.write(buf)
                        n = len(buf)
                        with lock:
                            done["bytes"] += n
                            bd = done["bytes"]
                        self.state.update(bytes_done=min(bd, total_bytes) if total_bytes else bd, current=rel)
                try:
                    shutil.copystat(src, dst)
                except OSError:
                    pass
                with lock:
                    done["files"] += 1
                    fd = done["files"]
                self.state.update(files_done=fd)
            except Cancelled:
                raise
            except Exception as e:
                with lock:
                    errors.append((rel, str(e)))

        try:
            if len(to_copy) > 1 and self.threads > 1:
                with ThreadPoolExecutor(max_workers=min(self.threads, 16, len(to_copy))) as ex:
                    futs = [ex.submit(worker, it) for it in to_copy]
                    for f in futs:
                        try:
                            f.result()
                        except Cancelled:
                            pass
            else:
                for it in to_copy:
                    try:
                        worker(it)
                    except Cancelled:
                        break
            if cancel.is_set():
                raise Cancelled()
            # mirror: remove extras
            for kind, rel, path in extras:
                if cancel.is_set():
                    raise Cancelled()
                try:
                    if kind == "dir":
                        if os.path.isdir(path) and not os.path.islink(path):
                            rmtree_force(path)
                        else:
                            force_remove_file(path)
                    else:
                        if os.path.isdir(path) and not os.path.islink(path):
                            rmtree_force(path)
                        elif os.path.lexists(path):
                            force_remove_file(path)
                except Exception as e:
                    errors.append((rel, str(e)))
        except Cancelled:
            raise

        ok = not errors
        error = None
        if errors:
            rel, msg = errors[0]
            error = "%d file(s) failed to copy/remove. First: %s (%s)" % (len(errors), rel, trunc(msg, 120))
            try:
                with open(self.log_dir / "copy-errors.log", "w", encoding="utf-8") as f:
                    for rel, msg in errors:
                        f.write("%s\t%s\n" % (rel, msg))
            except OSError:
                pass
        return {"ok": ok, "exit": 0 if ok else 8, "bytes_done": done["bytes"], "files_done": done["files"],
                "error": error}

    def verify(self, job: Job, cancel):
        to_copy, extras, found_bytes, skipped = self._diff(job)
        ok = len(to_copy) == 0 and (not job.mirror or len(extras) == 0)
        return {"ok": ok, "files": len(to_copy), "bytes": found_bytes, "extras": len(extras),
                "exit": 0, "log": ""}


# ============================================================================
#  Deep verification (SHA-256) - cross-platform
# ============================================================================

def deep_verify(job: Job, state: RunState, cancel) -> dict:
    t0 = time.time()
    if job.kind == "file":
        st = os.stat(job.src)
        files = [(os.path.basename(job.src), job.src, st.st_size, st.st_mtime_ns)]
        skipped = 0
    else:
        files, dirs, skipped = walk_tree(job.src, cancel=cancel)
    total_files = len(files)
    total_bytes = sum(f[2] for f in files)
    state.update(phase="hash", determinate=True, bytes_total=total_bytes * 2, files_total=total_files,
                 bytes_done=0, files_done=0, current="",
                 info="SHA-256 verification · %s files · %s" % (human_int(total_files), human_size(total_bytes)))

    mismatches = []
    errors = []
    counter = {"bytes": 0, "files": 0}

    def on_bytes(n):
        counter["bytes"] += n
        bd = counter["bytes"]
        if bd % (8 * 1024 * 1024) < n:
            state.update(bytes_done=min(bd, total_bytes * 2))

    for rel, src_path, size, mtime in files:
        if cancel.is_set():
            raise Cancelled()
        state.update(current=rel)
        dst_path = job.dst if job.kind == "file" else os.path.join(job.dst, rel)
        try:
            dst_ok = os.path.isfile(dst_path)
            dst_size = os.path.getsize(dst_path) if dst_ok else None
        except OSError:
            dst_size = None
        if dst_size is None:
            mismatches.append(rel + "  (missing in destination)")
            counter["bytes"] += size * 2
        elif dst_size != size:
            mismatches.append(rel + "  (size differs: source %s, destination %s)" % (human_size(size), human_size(dst_size)))
            counter["bytes"] += size * 2
        else:
            try:
                h1 = sha256_file(src_path, cancel, on_bytes)
                h2 = sha256_file(dst_path, cancel, on_bytes)
                if h1 != h2:
                    mismatches.append(rel + "  (content differs)")
            except Cancelled:
                raise
            except OSError as e:
                errors.append(rel + "  (unreadable: %s)" % e)
                counter["bytes"] += size * 2
        counter["files"] += 1
        state.update(bytes_done=min(counter["bytes"], total_bytes * 2), files_done=counter["files"])

    all_bad = mismatches + errors
    return {"ok": len(all_bad) == 0, "checked": counter["files"], "bytes": total_bytes,
            "mismatches": all_bad[:50], "mismatch_count": len(all_bad), "skipped": skipped,
            "time": time.time() - t0}


# ============================================================================
#  Backup worker (runs in a background thread)
# ============================================================================

def run_backup(source_text: str, dest_text: str, opts: dict, state: RunState) -> None:
    t0 = time.time()
    job = None
    engine = None
    log_dir = None
    plan = None
    copy_res = None
    verify_res = None
    hash_res = None
    scan_time = copy_time = verify_time = hash_time = 0.0
    status = "ok"
    error = None
    try:
        job = resolve_job(source_text, dest_text, opts["mirror"], opts.get("include_folder", False))
        os.makedirs(job.copy_dst, exist_ok=True)
        base_log = state_dir() / "logs" / time.strftime("%Y%m%d-%H%M%S")
        log_dir = base_log
        suffix = 1
        while True:
            try:
                log_dir.mkdir(parents=True, exist_ok=False)
                break
            except FileExistsError:
                suffix += 1
                log_dir = base_log.parent / ("%s-%d" % (base_log.name, suffix))
        if IS_WIN:
            engine = RobocopyEngine(log_dir, opts["threads"], state)
        elif shutil.which("rsync"):
            engine = RsyncEngine(log_dir, opts["threads"], state)
        else:
            engine = NativeEngine(log_dir, opts["threads"], state)

        order = ["scan", "copy", "verify"] + (["hash"] if opts.get("deep") else [])
        state.update(order=order, phase="scan", determinate=False, bytes_done=0, bytes_total=0,
                     files_done=0, files_total=0, current="", info="Scanning source and destination...")

        # ---- 1) scan ----
        ts = time.time()
        plan = engine.scan(job, state.cancel)
        scan_time = time.time() - ts
        if state.cancel.is_set():
            raise Cancelled()
        need_copy = plan["files"] > 0 or (job.mirror and plan["extras"] > 0)

        if need_copy and plan["bytes"] > 0:
            free = shutil.disk_usage(nearest_existing_dir(job.copy_dst)).free
            if free < plan["bytes"]:
                raise VeloxError("Not enough free space on destination drive: need %s, free %s."
                                 % (human_size(plan["bytes"]), human_size(free)))

        # ---- 2) copy ----
        if need_copy:
            state.update(phase="copy", determinate=(plan["bytes"] > 0), bytes_total=plan["bytes"],
                         files_total=plan["files"], bytes_done=0, files_done=0, current="",
                         info="Starting copy...")
            tc = time.time()
            copy_res = engine.copy(job, plan, state.cancel)
            copy_time = time.time() - tc
            if state.cancel.is_set():
                raise Cancelled()
            if not copy_res.get("ok"):
                status = "failed"
                error = copy_res.get("error") or ("Copy failed (exit code %s)." % copy_res.get("exit"))
            else:
                # ---- 3) verify (fast re-scan) ----
                state.update(phase="verify", determinate=False, bytes_done=0, bytes_total=0,
                             files_done=0, files_total=0, current="", info="Verifying copied files...")
                tv = time.time()
                verify_res = engine.verify(job, state.cancel)
                verify_time = time.time() - tv
                if state.cancel.is_set():
                    raise Cancelled()
                if not verify_res.get("ok"):
                    status = "failed"
                    conflicts = verify_res.get("mismatches", 0) or 0
                    if conflicts:
                        error = "Verification failed: %s path(s) conflict between a file and a folder in source and destination." % human_int(conflicts)
                    else:
                        error = "Verification failed: %s file(s) still need copying%s." % (
                            human_int(verify_res.get("files", 0)),
                            (", %s extra item(s) remain" % human_int(verify_res.get("extras", 0))) if job.mirror else "")
        else:
            verify_res = {"ok": True, "files": 0, "bytes": 0, "extras": plan.get("extras", 0),
                          "skipped": True, "exit": 0, "log": ""}

        # ---- 4) deep verify (optional) ----
        if opts.get("deep") and status != "failed":
            th = time.time()
            hash_res = deep_verify(job, state, state.cancel)
            hash_time = time.time() - th
            if state.cancel.is_set():
                raise Cancelled()
            if not hash_res["ok"]:
                status = "failed"
                error = "Deep verification found %s differing file(s)." % human_int(hash_res.get("mismatch_count", 0))

        if status == "ok":
            status = "ok" if need_copy else "uptodate"

    except Cancelled:
        status = "cancelled"
        error = None
    except VeloxError as e:
        status = "failed"
        error = str(e)
    except Exception as e:  # unexpected
        status = "failed"
        error = "Unexpected error: %s: %s" % (type(e).__name__, e)
    finally:
        total_time = time.time() - t0
        snap = state.snap()
        if plan is not None and status in ("ok", "uptodate"):
            copied_files = plan["files"]
            copied_bytes = plan["bytes"]
        elif copy_res is not None and copy_res.get("ok"):
            copied_files = plan["files"] if plan else copy_res.get("files_done", 0)
            copied_bytes = plan["bytes"] if plan else copy_res.get("bytes_done", 0)
        elif copy_res is not None:
            copied_files = copy_res.get("files_done", 0)
            copied_bytes = copy_res.get("bytes_done", 0)
        elif snap.get("phase") == "copy":
            copied_files = snap.get("files_done", 0)
            copied_bytes = snap.get("bytes_done", 0)
        else:
            copied_files, copied_bytes = 0, 0
        avg_speed = (copied_bytes / copy_time) if copy_time > 0 else 0
        result = {
            "status": status, "error": error, "job": job,
            "engine": engine.display if engine else "",
            "opts": dict(opts),
            "plan": plan or {"files": 0, "bytes": 0, "extras": 0},
            "copy": copy_res, "verify": verify_res, "deep": hash_res,
            "scan_time": scan_time, "copy_time": copy_time, "verify_time": verify_time,
            "hash_time": hash_time, "total_time": total_time,
            "copied_files": copied_files, "copied_bytes": copied_bytes,
            "avg_speed": avg_speed,
            "log_dir": str(log_dir) if log_dir else "",
        }
        state.update(result=result)
        state.finished.set()


# ============================================================================
#  Terminal layer (Windows + POSIX, pure stdlib)
# ============================================================================

def get_clipboard() -> str:
    try:
        if IS_WIN:
            try:
                import tkinter
                root = tkinter.Tk()
                root.withdraw()
                try:
                    return root.clipboard_get()
                finally:
                    root.destroy()
            except Exception:
                pass
            exe = shutil.which("powershell") or os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
            out = subprocess.run([exe, "-NoProfile", "-Command", "Get-Clipboard -Raw"], capture_output=True, timeout=3,
                                 creationflags=NO_WINDOW)
            if out.returncode == 0:
                return out.stdout.decode("utf-8", "replace").rstrip("\r\n")
        else:
            for cmd in (["wl-paste", "--no-newline"], ["xclip", "-o", "-selection", "clipboard"], ["xsel", "--clipboard", "--output"]):
                if shutil.which(cmd[0]):
                    out = subprocess.run(cmd, capture_output=True, timeout=1.5)
                    if out.returncode == 0:
                        return out.stdout.decode("utf-8", "replace")
    except Exception:
        pass
    return ""


class Terminal:
    """Real terminal: VT output, raw-key input on both Windows and POSIX."""

    def __init__(self):
        self.is_win = IS_WIN
        self._old_termios = None
        self._fd = None
        self._pending = b""
        self._keys = []
        self.width, self.height = self._query_size()

    # ---- setup / teardown ------------------------------------------------
    def _query_size(self):
        try:
            sz = shutil.get_terminal_size(fallback=(100, 30))
            w, h = int(sz.columns), int(sz.lines)
        except Exception:
            w, h = 100, 30
        return max(20, w), max(6, h)

    def refresh_size(self):
        w, h = self._query_size()
        if (w, h) != (self.width, self.height):
            self.width, self.height = w, h
            return True
        return False

    def _enable_vt_win(self):
        self._win_old_out = None
        self._win_old_in = None
        try:
            import ctypes
            k = ctypes.windll.kernel32
            # output: enable VT sequences (ANSI colours, cursor, alt screen)
            hout = k.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if k.GetConsoleMode(hout, ctypes.byref(mode)):
                self._win_old_out = (hout, mode.value)
                k.SetConsoleMode(hout, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            # input: disable QuickEdit so accidental clicks don't freeze the TUI
            hin = k.GetStdHandle(-10)
            imode = ctypes.c_uint32()
            if k.GetConsoleMode(hin, ctypes.byref(imode)):
                self._win_old_in = (hin, imode.value)
                new_in = (imode.value & ~0x0040) | 0x0080  # clear QUICK_EDIT, set EXTENDED_FLAGS
                k.SetConsoleMode(hin, new_in)
        except Exception:
            pass

    def _restore_win_modes(self):
        try:
            import ctypes
            k = ctypes.windll.kernel32
            if getattr(self, "_win_old_in", None):
                hin, imode = self._win_old_in
                k.SetConsoleMode(hin, imode)
                self._win_old_in = None
            if getattr(self, "_win_old_out", None):
                hout, omode = self._win_old_out
                k.SetConsoleMode(hout, omode)
                self._win_old_out = None
        except Exception:
            pass

    def enter(self):
        if self.is_win:
            self._enable_vt_win()
        else:
            import termios
            import tty
            self._fd = sys.stdin.fileno()
            self._old_termios = termios.tcgetattr(self._fd)
            tty.setraw(self._fd)
        self.write("\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H")
        self.flush()

    def leave(self):
        try:
            self.write("\x1b[0m\x1b[?25h\x1b[?1049l")
            self.flush()
        except Exception:
            pass
        if not self.is_win and self._old_termios is not None:
            try:
                import termios
                termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_termios)
            except Exception:
                pass
            self._old_termios = None
        if self.is_win:
            self._restore_win_modes()

    # ---- output ----------------------------------------------------------
    def write(self, s):
        try:
            sys.stdout.write(s)
        except Exception:
            pass

    def flush(self):
        try:
            sys.stdout.flush()
        except Exception:
            pass

    def draw(self, rows):
        parts = []
        for i, row in enumerate(rows[: self.height]):
            parts.append("\x1b[%d;1H%s\x1b[0m\x1b[K" % (i + 1, row))
        self.write("".join(parts))
        self.flush()

    # ---- input -----------------------------------------------------------
    @staticmethod
    def _translate_char(ch):
        if ch in ("\r", "\n"):
            return ("enter",)
        if ch == "\x03":
            return ("ctrl_c",)
        if ch == "\x1b":
            return ("esc",)
        if ch in ("\x7f", "\x08"):
            return ("backspace",)
        if ch == "\t":
            return ("tab",)
        if ch == "\x15":
            return ("ctrl_u",)
        if ch == "\x16":
            return ("ctrl_v",)
        if ord(ch) < 32:
            return None
        return ("char", ch)

    def read_key(self, timeout=0.1):
        if self._keys:
            return self._keys.pop(0)
        if self.is_win:
            return self._read_key_win(timeout)
        return self._read_key_posix(timeout)

    def _read_key_win(self, timeout):
        import msvcrt
        deadline = time.time() + timeout
        while True:
            while msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    ch2 = msvcrt.getwch()
                    name = {"H": "up", "P": "down", "K": "left", "M": "right",
                            "G": "home", "O": "end", "S": "delete",
                            "I": "pgup", "Q": "pgdn", ";": "f1",
                            "\x0f": "backtab"}.get(ch2)
                    if name:
                        return (name,)
                    continue
                key = self._translate_char(ch)
                if key is not None:
                    return key
            if time.time() >= deadline:
                return None
            time.sleep(0.01)

    def _read_key_posix(self, timeout):
        import select
        if self._pending:
            key = self._parse_pending()
            if key is not None:
                return key
        try:
            r, _, _ = select.select([sys.stdin], [], [], timeout)
        except (OSError, ValueError):
            time.sleep(timeout)
            return None
        if not r:
            return None
        try:
            data = os.read(sys.stdin.fileno(), 1024)
        except OSError:
            return None
        if not data:
            return None
        self._pending += data
        return self._parse_pending()

    def _parse_pending(self):
        b = self._pending
        if not b:
            return None
        if b[0] == 0x1B:
            if len(b) == 1:
                self._pending = b""
                return ("esc",)
            if b[1:2] in (b"[", b"O"):
                i = 2
                while i < len(b) and not (0x40 <= b[i] <= 0x7E):
                    i += 1
                if i >= len(b):
                    self._pending = b""
                    return ("esc",)
                seq = b[: i + 1]
                self._pending = b[i + 1:]
                final = chr(seq[-1])
                if seq[1:2] == b"O":
                    return {"A": ("up",), "B": ("down",), "C": ("right",), "D": ("left",),
                            "H": ("home",), "F": ("end",), "P": ("f1",)}.get(final)
                if final == "A":
                    return ("up",)
                if final == "B":
                    return ("down",)
                if final == "C":
                    return ("right",)
                if final == "D":
                    return ("left",)
                if final == "H":
                    return ("home",)
                if final == "F":
                    return ("end",)
                if final == "Z":
                    return ("backtab",)
                if final == "~":
                    num = seq[2:-1].decode("ascii", "ignore")
                    return {"1": ("home",), "4": ("end",), "7": ("home",), "8": ("end",),
                            "3": ("delete",), "5": ("pgup",), "6": ("pgdn",), "11": ("f1",)}.get(num)
                return None
            self._pending = b[1:]
            return self._parse_pending()
        for n in (1, 2, 3, 4):
            if len(b) >= n:
                try:
                    ch = b[:n].decode("utf-8")
                except UnicodeDecodeError:
                    if n == 4:
                        self._pending = b[1:]
                        return None
                    continue
                self._pending = b[n:]
                return self._translate_char(ch)
        # incomplete UTF-8 sequence: wait for more bytes
        self._pending = b""
        return None


# ============================================================================
#  Styling and row helpers
# ============================================================================

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
REV = "\x1b[7m"


def fg(n):
    return "\x1b[38;5;%dm" % n


C_ACCENT = fg(45)      # cyan        primary accent
C_ACCENT2 = fg(39)     # azure       secondary accent
C_TEAL = fg(37)        # soft teal   active borders
C_BORDER = fg(238)     # quiet gray  panel borders
C_MUTED = fg(246)      # secondary text
C_DIM = fg(240)        # faint text / hints
C_TEXT = fg(255)       # primary text
C_OK = fg(42)          # green
C_WARN = fg(214)       # amber
C_ERR = fg(203)        # red
C_PURPLE = fg(141)     # SHA-256 accent
BG_TEAL = "\x1b[48;5;23m"   # primary-action pill / selected row
BG_PILL = "\x1b[48;5;236m"  # quiet badge background
LAYOUT_MAX = 112            # widest content column; wider terminals get calm margins

SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPIN_ASCII = "|/-\\"


def spin_char(ascii_only=False) -> str:
    frames = SPIN_ASCII if ascii_only else SPIN
    return frames[int(time.time() * 10) % len(frames)]


ANSI_TOKEN_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def ansi_len(s):
    return len(ANSI_TOKEN_RE.sub("", s or ""))


def ansi_cut(s, limit):
    """Keep at most `limit` visible characters from s, never splitting an ANSI escape."""
    if limit <= 0:
        return ""
    if "\x1b" not in s:
        return s[:limit]
    parts = []
    used = 0
    cut = False
    pos = 0
    last_end = 0
    for m in ANSI_TOKEN_RE.finditer(s):
        seg = s[pos:m.start()]
        last_end = m.end()
        if seg:
            take = limit - used
            if take <= 0:
                cut = True
                break
            if len(seg) > take:
                parts.append(seg[:take])
                used += take
                cut = True
                break
            parts.append(seg)
            used += len(seg)
        if used >= limit:
            cut = True
            break
        parts.append(m.group(0))
        pos = m.end()
    else:
        seg = s[pos:]
        if seg:
            take = limit - used
            if take < 0:
                take = 0
            parts.append(seg[:take])
            if len(seg) > take:
                cut = True
    out = "".join(parts)
    if cut:
        out += RESET
    return out


def row_render(spans, width):
    """spans: list of (text, style). Returns visible-width-exact ANSI string.
    Text may itself contain ANSI colour codes; visible width ignores them."""
    out = []
    used = 0
    for text, style in spans:
        if not text:
            continue
        if used >= width:
            break
        t = ansi_cut(text, width - used)
        if not t:
            continue
        used += ansi_len(t)
        out.append((style + t + RESET) if style else t)
    if used < width:
        out.append(" " * (width - used))
    return "".join(out)


def blank_row(width):
    return " " * width


def layout_column(width):
    """Centered, width-capped work column: (left_padding, column_width)."""
    col = max(1, min(width, LAYOUT_MAX))
    return (width - col) // 2, col


def place_row(row, width, left):
    """Place one already-rendered column row on a full-width canvas row."""
    left = max(0, min(left, width))
    right = max(0, width - left - ansi_len(row))
    return (" " * left) + row + (" " * right)


def rule_row(width, color=None):
    """Quiet hairline that spans the work column."""
    color = color or C_BORDER
    return row_render([(" ", ""), ("─" * max(1, width - 2), color), (" ", "")], width)


def footer_stack(width, height, hint_row):
    """Hairline + contextual key hints; compact heights skip the hairline."""
    if height < 18:
        return [hint_row]
    return [rule_row(width, C_BORDER), hint_row]


def screen_header(width, height, subtitle, engine_name):
    """Top breathing room + masthead + gap; compact heights keep only the brand row."""
    head = render_header(width, subtitle, None, engine_name)
    if height < 18:
        return head[:1]
    if height >= 20:
        return [blank_row(width)] + head + [blank_row(width)]
    return head + [blank_row(width)]


def hint_spans(pairs):
    """Render [(key, description), ...] as a compact one-line key hint."""
    spans = [("  ", "")]
    for i, (key, desc) in enumerate(pairs):
        if i:
            spans.append(("  ·  ", C_DIM))
        spans.append((key, (C_ACCENT if i == 0 else C_TEAL) + BOLD))
        if desc:
            spans.append((" " + desc, C_MUTED))
    return spans


def pick_hint(variants, width):
    for pairs in variants:
        spans = hint_spans(pairs)
        if sum(len(t) for t, _ in spans) <= width:
            return spans
    return hint_spans(variants[-1])


def wrap_text(text, width):
    import textwrap
    if width < 10:
        return [text[:width]]
    lines = []
    for para in str(text).splitlines() or [""]:
        lines.extend(textwrap.wrap(para, width=width, break_long_words=True, break_on_hyphens=False) or [""])
    return lines


def input_spans(text, cursor, focused, inner, placeholder=""):
    if not focused:
        if text:
            return [(trunc(text, inner), C_TEXT)]
        return [(placeholder, C_DIM)]
    cursor = max(0, min(cursor, len(text)))
    if cursor > inner - 1:
        start = cursor - (inner - 1)
    else:
        start = 0
    vis = text[start:start + inner]
    c = cursor - start
    before = vis[:c]
    at = vis[c:c + 1] if c < len(vis) else " "
    after = vis[c + 1:]
    spans = []
    if start > 0 and before:
        # dim the indicator not to confuse cursor position: keep first visible char normal
        pass
    if before:
        spans.append((before, C_TEXT))
    spans.append((at, REV + C_TEXT))
    if after:
        spans.append((after, C_TEXT))
    return spans


# ============================================================================
#  Screen rendering
# ============================================================================

def clean_msg(s, limit=110):
    s = str(s or "").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    return trunc(s, limit)


def stage_strip(phase, order, width):
    """[✓ Scan] ── [● Copy] ── [ Verify ] ── [ SHA-256 ]"""
    labels = {"scan": "Scan", "copy": "Copy", "verify": "Verify", "hash": "SHA-256"}
    cur_idx = order.index(phase) if phase in order else 0
    spans = []
    for i, key in enumerate(order):
        label = labels.get(key, key)
        if i < cur_idx:
            spans.append((" ✓ %s " % label, C_OK))
        elif i == cur_idx:
            spans.append((" ● %s " % label, REV + BOLD + C_ACCENT))
        else:
            spans.append((" ○ %s " % label, C_DIM))
        if i < len(order) - 1:
            spans.append(("──", C_DIM))
    return row_render(spans, width)


def bar(width, ratio, color=C_ACCENT, style="block"):
    if width < 1:
        return ""
    ratio = max(0.0, min(1.0, float(ratio or 0.0)))
    if style == "line":
        n = int(round(ratio * width))
        return color + ("━" * n) + C_DIM + ("─" * (width - n)) + RESET
    filled = int(round(ratio * width))
    if 0 < filled < width and ratio > 0:
        return color + ("█" * filled) + C_DIM + ("░" * (width - filled)) + RESET
    return (color if filled else C_DIM) + ("█" * filled) + ("░" * (width - filled)) + RESET


def framed_panel(title, span_rows, width, border_color=C_DIM, title_color=C_ACCENT + BOLD, badge="", badge_color=None):
    """span_rows: list of span-lists (each [(text, style), ...]); every row is cropped to the panel content width."""
    cw = width - 6
    rows = []
    left = "╭─ "
    tb = (" " + badge + " ") if badge else ""
    k = width - 2 - 1 - len(left) - len(title) - len(tb) - 1
    if k < 1:
        k = 1
    bcol = badge_color or border_color
    rows.append(row_render([(" ", ""), ("╭─ ", border_color), (title, title_color), (" ", border_color),
                            ("─" * k, border_color), (tb, bcol), ("╮", border_color), (" ", "")], width))
    for spans in span_rows:
        body = row_render(spans, cw)
        rows.append(" " + border_color + "│" + RESET + " " + body + " " + border_color + "│" + RESET + " ")
    rows.append(row_render([(" ", ""), ("╰" + "─" * (width - 4) + "╯", border_color), (" ", "")], width))
    return rows


def fit_ansi(line, width):
    """Pad/crop a plain (non-ANSI) text line."""
    line = line or ""
    if len(line) > width:
        return line[: width - 1] + "…"
    return line + " " * (width - len(line))


def fmt_count(n):
    return human_int(n)


def eta_from(rate, remaining):
    if rate is None or rate <= 0 or remaining is None or remaining < 0:
        return None
    return remaining / rate


def clamp_ratio(done, total, cap=0.999):
    if not total or total <= 0:
        return 0.0
    return min(cap, max(0.0, float(done) / float(total)))


def render_header(width, subtitle="", opts=None, engine_name=""):
    """Masthead: accent bar + brand + quiet tagline, engine pill on the right, hairline rule below."""
    brand = [(" ", ""), ("▌", C_ACCENT + BOLD), (" VELOX", C_TEXT + BOLD)]
    right = []
    if engine_name:
        right = [(" ● ", BG_PILL + C_ACCENT + BOLD), (engine_name + " ", BG_PILL + C_TEXT), (" ", "")]
    rw = sum(len(t) for t, _ in right)
    left = list(brand)
    sub = subtitle or ""
    if sub:
        room = width - 8 - 5 - rw - 2
        if room >= 4:
            left += [("  │  ", C_BORDER), (trunc(sub, room), C_MUTED)]
    lw = sum(len(t) for t, _ in left)
    if rw and lw + rw > width:
        right = []
        rw = 0
    gap = max(0, width - lw - rw)
    line1 = row_render(left + [(" " * gap, "")] + right, width)
    line2 = rule_row(width, C_BORDER)
    return [line1, line2]


# ============================================================================
#  History + path completion
# ============================================================================

def history_file() -> Path:
    return state_dir() / "history.json"


def load_history():
    try:
        with open(history_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data[:12]
    except Exception:
        pass
    return []


def save_history(items):
    try:
        d = state_dir()
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "history.json.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items[:12], f, indent=2)
        os.replace(tmp, d / "history.json")
    except Exception:
        pass


def complete_path(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return text
    quote = ""
    if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0]:
        quote = raw[0]
        raw = raw[1:-1]
    p = os.path.expandvars(os.path.expanduser(raw))
    try:
        import glob as _glob
        pattern = _glob.escape(p) + "*"
        matches = sorted(_glob.glob(pattern))
        if not matches and p.endswith(("/", "\\")):
            matches = []
        if not matches:
            return text
        norm = [m + os.sep if os.path.isdir(m) else m for m in matches]
        prefix = os.path.commonprefix(norm)
        if len(norm) == 1:
            prefix = norm[0]
        if prefix and prefix != raw:
            return (quote + prefix + quote) if quote else prefix
    except Exception:
        pass
    return text


# ============================================================================
#  Application
# ============================================================================

# ============================================================================
#  Application (queue builder + simultaneous multi-job dashboard)
# ============================================================================

FOCUS_SRC, FOCUS_DST, FOCUS_MIRROR, FOCUS_DEEP, FOCUS_THREADS, FOCUS_FOLDER = range(6)
QUEUE_BASE = 6

STATUS_COLORS = {"ok": C_OK, "uptodate": C_ACCENT, "cancelled": C_WARN, "failed": C_ERR}
STATUS_ICONS = {"ok": "✔", "uptodate": "≡", "cancelled": "■", "failed": "✖"}
STATUS_TITLES = {"ok": "COMPLETE", "uptodate": "UP TO DATE", "cancelled": "CANCELLED", "failed": "FAILED"}


def path_contains(child, parent):
    """True when child == parent or child is lexically inside parent."""
    c = _norm(child)
    p = _norm(parent)
    if c == p:
        return True
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def jobs_conflict(a, b):
    """Reject batches where one job writes into what another job reads or writes."""
    if path_contains(a.dst, b.src) or path_contains(b.dst, a.src):
        return True
    if path_contains(a.dst, b.dst) or path_contains(b.dst, a.dst):
        return True
    return False


class App:
    def __init__(self):
        self.term = Terminal()
        self.screen = "form"          # form | running | done | help
        self.help_back = "form"       # screen to restore when help closes
        self.help_scroll = 0
        self.running = True
        self.focus = FOCUS_SRC
        self.fields = [{"text": "", "cursor": 0}, {"text": "", "cursor": 0}]
        self.opts = {
            "mirror": False,
            "deep": True,
            "threads": min(16, max(4, os.cpu_count() or 8)),
            "include_folder": False,
        }
        self.queue = []               # specs waiting to start
        self.last_batch = []          # specs of the batch currently shown / last run
        self.form_error = ""
        self.form_notice = ""
        self.history = load_history()
        self.runtimes = []            # live job records for the current batch
        self.selected = 0
        self.confirm = None           # None | {"mode": "all"} | {"mode": "job", "idx": i}
        self.started_at = 0.0
        self._dirty = True
        self._last_draw = 0.0

    # ---- generic helpers -------------------------------------------------
    def opt_snapshot(self):
        return {"mirror": bool(self.opts["mirror"]), "deep": bool(self.opts["deep"]),
                "threads": int(self.opts["threads"]),
                "include_folder": bool(self.opts.get("include_folder", False))}

    @staticmethod
    def engine_label():
        return "robocopy" if IS_WIN else ("rsync" if shutil.which("rsync") else "native")

    def start_index(self):
        return QUEUE_BASE + len(self.queue)

    def focus_count(self):
        return 7 + len(self.queue)

    def focus_queue_idx(self):
        if QUEUE_BASE <= self.focus < self.start_index():
            return self.focus - QUEUE_BASE
        return None

    def cur_field(self):
        if self.focus == FOCUS_SRC:
            return self.fields[0]
        if self.focus == FOCUS_DST:
            return self.fields[1]
        return None

    def set_field(self, idx, text, cursor=None):
        self.fields[idx]["text"] = text
        self.fields[idx]["cursor"] = len(text) if cursor is None else max(0, min(cursor, len(text)))

    def move_focus(self, delta):
        self.focus = (self.focus + delta) % self.focus_count()
        self._dirty = True

    def insert_text(self, s):
        f = self.cur_field()
        if f is None:
            return
        c = f["cursor"]
        f["text"] = f["text"][:c] + s + f["text"][c:]
        f["cursor"] = c + len(s)
        self.form_error = ""

    def paste_clipboard(self):
        text = get_clipboard().replace("\r", "").replace("\n", "").strip()
        if text:
            self.insert_text(text.strip('"'))

    def path_complete(self):
        f = self.cur_field()
        if f is None or not f["text"]:
            return
        new = complete_path(f["text"])
        if new != f["text"]:
            self.set_field(self.focus, new)

    def selected_runtime(self):
        if not self.runtimes:
            return None
        self.selected = max(0, min(self.selected, len(self.runtimes) - 1))
        return self.runtimes[self.selected]

    # ---- queue management ------------------------------------------------
    def _job_event(self, r, text, level="info"):
        r["events"].append((time.time(), text, level))
        if len(r["events"]) > 300:
            del r["events"][: len(r["events"]) - 300]

    def _conflict_with_queue(self, job, skip_idx=-1):
        for i, q in enumerate(self.queue):
            if i == skip_idx:
                continue
            j = q["job"]
            if same_path(j.src, job.src) and same_path(j.dst, job.dst):
                return "Job is already in the queue (#%d)." % (i + 1)
            if jobs_conflict(j, job):
                return ("Conflicts with queued job #%d (%s → %s): a source or destination overlaps it. "
                        "Overlapping jobs cannot run together safely." % (
                            i + 1, trunc_mid(j.src, 34), trunc_mid(j.dst, 34)))
        return None

    def add_current_to_queue(self):
        src_text = self.fields[0]["text"].strip()
        dst_text = self.fields[1]["text"].strip()
        if not src_text:
            self.form_error = "Enter a source folder or file."
            self.focus = FOCUS_SRC
            return False
        if not dst_text:
            self.form_error = "Enter a destination folder."
            self.focus = FOCUS_DST
            return False
        try:
            job = resolve_job(src_text, dst_text, self.opts["mirror"], self.opts.get("include_folder", False))
        except VeloxError as e:
            self.form_error = str(e)
            return False
        except Exception as e:
            self.form_error = "Invalid path: %s" % e
            return False
        err = self._conflict_with_queue(job)
        if err:
            self.form_error = err
            return False
        self.queue.append({"src_text": src_text, "dst_text": dst_text, "job": job,
                           "opts": self.opt_snapshot()})
        self.set_field(0, "")
        self.set_field(1, "")
        self.focus = FOCUS_SRC
        self.form_error = ""
        n = len(self.queue)
        self.form_notice = "Job #%d added — press Enter on the empty Source to start %d job%s." % (
            n, n, "" if n == 1 else "s")
        return True

    def remove_queue(self, idx):
        if 0 <= idx < len(self.queue):
            removed = self.queue.pop(idx)
            self.form_notice = "Removed job: %s → %s" % (
                trunc_mid(removed["job"].src, 36), trunc_mid(removed["job"].dst, 36))
            if self.focus >= self.focus_count():
                self.focus = self.start_index()
            self.form_error = ""

    def toggle_queue_opt(self, idx, flag):
        if not (0 <= idx < len(self.queue)):
            return
        q = self.queue[idx]
        new_opts = dict(q["opts"])
        new_opts.setdefault("include_folder", False)
        if flag == "mirror":
            new_opts["mirror"] = not new_opts["mirror"]
        elif flag == "deep":
            new_opts["deep"] = not new_opts["deep"]
        elif flag == "folder":
            if getattr(q.get("job"), "kind", "dir") == "file":
                self.form_error = ""
                self.form_notice = "Folder applies to folder sources only — file jobs always copy the file itself."
                self._dirty = True
                return
            new_opts["include_folder"] = not new_opts.get("include_folder", False)
        elif flag == "threads_delta":
            pass
        try:
            job = resolve_job(q["src_text"], q["dst_text"], new_opts["mirror"], new_opts.get("include_folder", False))
        except VeloxError as e:
            self.form_error = str(e)
            return
        err = self._conflict_with_queue(job, skip_idx=idx)
        if err:
            self.form_error = err
            return
        q["opts"] = new_opts
        q["job"] = job
        self.form_error = ""
        if flag == "folder":
            what = "NEST (copy the folder itself)" if new_opts["include_folder"] else "FLAT (contents only)"
            self.form_notice = "Job #%d updated: folder %s" % (idx + 1, what)
        elif flag == "mirror":
            self.form_notice = "Job #%d updated: mode %s" % (
                idx + 1, "MIRROR (extras deleted)" if new_opts["mirror"] else "add / update")
        elif flag == "deep":
            self.form_notice = "Job #%d updated: SHA-256 %s" % (idx + 1, "ON" if new_opts["deep"] else "OFF")

    def adjust_queue_threads(self, idx, delta):
        if not (0 <= idx < len(self.queue)):
            return
        q = self.queue[idx]
        o = dict(q["opts"])
        o["threads"] = max(1, min(64, int(o["threads"]) + delta))
        q["opts"] = o

    def start_all(self):
        """Start every queued job simultaneously (adds the currently typed job first if present)."""
        s = self.fields[0]["text"].strip()
        d = self.fields[1]["text"].strip()
        if s or d:
            if s and d:
                if not self.add_current_to_queue():
                    return
            else:
                self.form_error = "Finish both Source and Destination (or clear them) before starting."
                return
        if not self.queue:
            self.form_error = "Queue is empty — add a job first (Enter on Destination)."
            return
        specs = []
        for i, q in enumerate(self.queue):
            try:
                job = resolve_job(q["src_text"], q["dst_text"], q["opts"]["mirror"],
                                  q["opts"].get("include_folder", False))
            except VeloxError as e:
                self.form_error = "Job #%d: %s" % (i + 1, e)
                return
            specs.append({"src_text": q["src_text"], "dst_text": q["dst_text"],
                          "job": job, "opts": dict(q["opts"])})
        self.last_batch = specs
        self.queue = []
        self.form_error = ""
        self.form_notice = ""
        self.focus = FOCUS_SRC
        self.runtimes = []
        self.confirm = None
        now = time.time()
        self.started_at = now
        for i, spec in enumerate(specs):
            st = RunState()
            st.update(events=[])
            r = {
                "idx": i, "src_text": spec["src_text"], "dst_text": spec["dst_text"],
                "job": spec["job"], "opts": spec["opts"], "state": st, "worker": None,
                "result": None, "events": [], "last_phase": None, "finished_at": None,
                "started_at": now,
                "mon": {"phase": None, "t0": now, "samples": [], "speed": 0.0},
            }
            self._job_event(r, "Scan: comparing %s  →  %s" % (spec["job"].src, spec["job"].dst), "accent")
            self._job_event(r, "Mode: %s · Folder %s · SHA-256 %s · %d thread(s)" % (
                "MIRROR (extras deleted)" if spec["opts"]["mirror"] else "add / update (nothing deleted)",
                "nest (whole folder)" if spec["opts"].get("include_folder") else "flat (contents only)",
                "on" if spec["opts"]["deep"] else "off", spec["opts"]["threads"]),
                "warn" if spec["opts"]["mirror"] else "dim")
            t = threading.Thread(target=run_backup,
                                 args=(spec["src_text"], spec["dst_text"], spec["opts"], st),
                                 daemon=True, name="velox-job-%d" % (i + 1))
            r["worker"] = t
            self.runtimes.append(r)
            t.start()
        self.screen = "running"
        self.selected = 0
        self._dirty = True

    def restart_batch(self):
        if not self.last_batch:
            return
        self.queue = []
        err = None
        for spec in self.last_batch:
            try:
                job = resolve_job(spec["src_text"], spec["dst_text"], spec["opts"]["mirror"],
                                  spec["opts"].get("include_folder", False))
            except VeloxError as e:
                if err is None:
                    err = str(e)
                continue
            self.queue.append({"src_text": spec["src_text"], "dst_text": spec["dst_text"],
                               "job": job, "opts": dict(spec["opts"])})
        self.set_field(0, "")
        self.set_field(1, "")
        self.focus = FOCUS_SRC
        self.form_error = ""
        self.form_notice = ""
        if err is not None:
            # a source/destination of the batch changed since it ran: show it on the form
            self.screen = "form"
            self.selected = 0
            self.runtimes = []
            self.form_error = "Cannot rerun the whole batch: %s" % err
            return
        self.start_all()
        if self.screen != "running":
            self.screen = "form"

    # ---- runtime polling -------------------------------------------------
    def _poll_job_events(self, r, snap):
        phase = snap.get("phase")
        if snap.get("result") is not None:
            return
        events = r["events"]
        if phase != r["last_phase"]:
            r["last_phase"] = phase
            if phase == "copy":
                if events and events[-1][1].startswith("Scan:"):
                    self._job_event(r, "Scan complete: %s file(s), %s to copy" % (
                        fmt_count(snap.get("files_total", 0)), human_size(snap.get("bytes_total", 0))), "info")
                info = snap.get("info") or "Copying"
                self._job_event(r, "%s — %s file(s), %s" % (
                    info, fmt_count(snap.get("files_total", 0)), human_size(snap.get("bytes_total", 0))), "accent")
            elif phase == "verify":
                self._job_event(r, "Copy pass finished — verifying file tree (fast re-scan)", "accent")
            elif phase == "hash":
                self._job_event(r, "Deep verification — hashing every file with SHA-256 (source + destination)", "accent")
        if phase == "scan":
            info = snap.get("info") or ""
            if info and not info.startswith("Scanning"):
                line = "Scan: " + info
                if events and events[-1][1].startswith("Scan:"):
                    events[-1] = (time.time(), line, "accent")
                elif not events or events[-1][1] != line:
                    self._job_event(r, line, "accent")

    def _finish_runtime(self, r, res):
        r["result"] = res
        r["finished_at"] = time.time()
        status = res.get("status")
        job = res.get("job") or r["job"]
        if status == "ok":
            ver = res.get("verify") or {}
            deep = res.get("deep")
            if ver.get("ok") and (deep is None or deep.get("ok")):
                if not r["opts"].get("mirror") and (res.get("plan") or {}).get("files", 0) == 0 and (res.get("plan") or {}).get("extras", 0) > 0:
                    self._job_event(r, "Mirror complete: extras removed and tree verified.", "ok")
                else:
                    self._job_event(r, "Backup complete and verified.", "ok")
            elif ver.get("ok"):
                self._job_event(r, "Copy and tree verification passed; deep verification reported differences.", "warn")
            else:
                self._job_event(r, "Tree verification found files still needing copy.", "warn")
        elif status == "uptodate":
            self._job_event(r, "Already up to date — nothing needed copying.", "ok")
        elif status == "failed" and res.get("error"):
            self._job_event(r, res["error"], "err")
        elif status == "cancelled":
            self._job_event(r, "Cancelled by user", "warn")
        if status != "cancelled":
            add_hist = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "source": job.src if job else r["src_text"],
                "dest": job.dst if job else r["dst_text"],
                "opts": res.get("opts", r["opts"]),
                "status": status,
                "files": res.get("copied_files", 0),
                "bytes": res.get("copied_bytes", 0),
                "seconds": res.get("total_time", 0.0),
                "engine": res.get("engine", ""),
            }
            self.history = [add_hist] + [h for h in self.history if not (
                isinstance(h, dict) and h.get("source") == add_hist["source"] and h.get("dest") == add_hist["dest"])][:11]
            save_history(self.history)

    def poll_runtime_jobs(self):
        now = time.time()
        all_done = True
        for r in self.runtimes:
            if r["result"] is not None:
                continue
            snap = r["state"].snap()
            self._poll_job_events(r, snap)
            res = snap.get("result")
            w = r["worker"]
            if res is not None:
                if w is not None and w.is_alive():
                    try:
                        w.join(timeout=0.05)
                    except Exception:
                        pass
                if w is None or not w.is_alive():
                    self._finish_runtime(r, res)
            if r["result"] is None:
                all_done = False
        if self.screen == "running" and all_done and self.runtimes:
            self.screen = "done"
            self.selected = max(0, min(self.selected, len(self.runtimes) - 1))
            self.confirm = None
            self._dirty = True

    def _request_cancel(self, mode, idx=None):
        reqs = []
        if mode == "all":
            reqs = [r for r in self.runtimes if r["result"] is None]
        elif idx is not None and 0 <= idx < len(self.runtimes):
            r = self.runtimes[idx]
            if r["result"] is None:
                reqs = [r]
        for r in reqs:
            r["state"].cancel.set()
            r["state"].update(cancelling=True)
            self._job_event(r, "Cancelling — stopping engine...", "warn")
        self.confirm = None
        self._dirty = True

    # ---- form input ------------------------------------------------------
    def on_key_form(self, key):
        kind = key[0]
        qi = self.focus_queue_idx()
        start_i = self.start_index()
        f = self.cur_field()
        is_text = f is not None

        if kind == "f1" or (kind == "char" and key[1] == "?" and not is_text):
            self.open_help()
            return
        if kind == "ctrl_c":
            self.running = False
            return
        if kind == "esc":
            if is_text and f["text"]:
                self.set_field(self.focus, "")
                self.form_error = ""
            elif qi is not None:
                self.focus = FOCUS_FOLDER
            else:
                self.running = False
            self._dirty = True
            return
        if kind == "up":
            self.move_focus(-1)
            return
        if kind == "down":
            self.move_focus(1)
            return
        if kind == "tab":
            if is_text:
                self.path_complete()
            else:
                self.move_focus(1)
            self._dirty = True
            return
        if kind == "backtab":
            self.move_focus(-1)
            return

        # ---- focused queued job row ----
        if qi is not None:
            if kind == "enter":
                self.start_all()
            elif kind in ("delete", "backspace"):
                self.remove_queue(qi)
            elif kind == "left":
                self.toggle_queue_opt(qi, "mirror")
            elif kind == "right":
                self.toggle_queue_opt(qi, "mirror")
            elif kind == "char":
                ch = key[1]
                low = ch.lower()
                if ch == " ":
                    self.toggle_queue_opt(qi, "mirror")
                elif low == "x":
                    self.remove_queue(qi)
                elif low == "d":
                    self.toggle_queue_opt(qi, "deep")
                elif low == "m":
                    self.toggle_queue_opt(qi, "mirror")
                elif low == "f":
                    self.toggle_queue_opt(qi, "folder")
                elif ch in ("+", "="):
                    self.adjust_queue_threads(qi, 1)
                elif ch == "-":
                    self.adjust_queue_threads(qi, -1)
                elif low == "s":
                    self.start_all()
                elif low == "q":
                    self.running = False
            self._dirty = True
            return

        # ---- normal rows ----
        if kind == "enter":
            if self.focus == FOCUS_SRC:
                if self.fields[0]["text"].strip():
                    self.focus = FOCUS_DST
                    self.form_error = ""
                elif self.queue:
                    self.start_all()
                else:
                    self.form_error = "Enter a source folder or file."
            elif self.focus == FOCUS_DST:
                if (not self.fields[0]["text"].strip() and not self.fields[1]["text"].strip()
                        and self.queue):
                    self.start_all()
                else:
                    self.add_current_to_queue()
            elif self.focus == FOCUS_MIRROR:
                self.opts["mirror"] = not self.opts["mirror"]
            elif self.focus == FOCUS_DEEP:
                self.opts["deep"] = not self.opts["deep"]
            elif self.focus == FOCUS_FOLDER:
                self.opts["include_folder"] = not self.opts.get("include_folder", False)
            elif self.focus == start_i or self.focus == FOCUS_THREADS:
                self.start_all()
        elif kind == "left":
            if self.focus == FOCUS_MIRROR:
                self.opts["mirror"] = not self.opts["mirror"]
            elif self.focus == FOCUS_DEEP:
                self.opts["deep"] = not self.opts["deep"]
            elif self.focus == FOCUS_FOLDER:
                self.opts["include_folder"] = not self.opts.get("include_folder", False)
            elif self.focus == FOCUS_THREADS:
                self.opts["threads"] = max(1, self.opts["threads"] - 1)
            elif is_text and f["cursor"] > 0:
                f["cursor"] -= 1
        elif kind == "right":
            if self.focus == FOCUS_MIRROR:
                self.opts["mirror"] = not self.opts["mirror"]
            elif self.focus == FOCUS_DEEP:
                self.opts["deep"] = not self.opts["deep"]
            elif self.focus == FOCUS_FOLDER:
                self.opts["include_folder"] = not self.opts.get("include_folder", False)
            elif self.focus == FOCUS_THREADS:
                self.opts["threads"] = min(64, self.opts["threads"] + 1)
            elif is_text and f["cursor"] < len(f["text"]):
                f["cursor"] += 1
        elif kind == "home":
            if is_text:
                f["cursor"] = 0
        elif kind == "end":
            if is_text:
                f["cursor"] = len(f["text"])
        elif kind == "delete":
            if is_text and f["cursor"] < len(f["text"]):
                c = f["cursor"]
                f["text"] = f["text"][:c] + f["text"][c + 1:]
        elif kind == "backspace":
            if is_text and f["cursor"] > 0:
                c = f["cursor"]
                f["text"] = f["text"][: c - 1] + f["text"][c:]
                f["cursor"] = c - 1
                self.form_error = ""
        elif kind == "ctrl_u":
            if is_text:
                self.set_field(self.focus, "")
                self.form_error = ""
        elif kind == "ctrl_v":
            if is_text:
                self.paste_clipboard()
        elif kind == "char":
            ch = key[1]
            if is_text:
                if ord(ch) >= 32:
                    self.insert_text(ch)
            elif ch == " ":
                if self.focus == FOCUS_MIRROR:
                    self.opts["mirror"] = not self.opts["mirror"]
                elif self.focus == FOCUS_DEEP:
                    self.opts["deep"] = not self.opts["deep"]
                elif self.focus == FOCUS_FOLDER:
                    self.opts["include_folder"] = not self.opts.get("include_folder", False)
                elif self.focus == start_i:
                    self.start_all()
            elif ch in ("+", "="):
                self.opts["threads"] = min(64, self.opts["threads"] + 1)
            elif ch == "-":
                self.opts["threads"] = max(1, self.opts["threads"] - 1)
            elif ch.lower() == "s":
                self.start_all()
            elif ch.lower() == "m":
                self.opts["mirror"] = not self.opts["mirror"]
            elif ch.lower() == "d":
                self.opts["deep"] = not self.opts["deep"]
            elif ch.lower() == "f":
                self.opts["include_folder"] = not self.opts.get("include_folder", False)
            elif ch.lower() == "q":
                self.running = False
        self._dirty = True

    # ---- running / done input -------------------------------------------
    def on_key_running(self, key):
        kind = key[0]
        if self.confirm is not None:
            confirm = self.confirm
            if kind == "enter" or (kind == "char" and key[1].lower() == "y"):
                self._request_cancel(confirm["mode"], confirm.get("idx"))
            else:
                self.confirm = None
                self._dirty = True
            return
        if kind == "f1" or (kind == "char" and key[1] == "?"):
            self.open_help()
            return
        n = len(self.runtimes)
        if not n:
            if kind in ("ctrl_c", "esc"):
                self.running = False
            return
        if kind in ("up", "backtab"):
            self.selected = (self.selected - 1) % n
            self._dirty = True
        elif kind in ("down", "tab"):
            self.selected = (self.selected + 1) % n
            self._dirty = True
        elif kind == "home":
            self.selected = 0
            self._dirty = True
        elif kind == "end":
            self.selected = n - 1
            self._dirty = True
        elif kind == "delete" or (kind == "char" and key[1].lower() == "x"):
            r = self.selected_runtime()
            if r is not None and r["result"] is None:
                self.confirm = {"mode": "job", "idx": self.selected}
                self._dirty = True
        elif kind in ("esc", "ctrl_c") or (kind == "char" and key[1].lower() == "q"):
            if any(r["result"] is None for r in self.runtimes):
                self.confirm = {"mode": "all"}
                self._dirty = True

    def on_key_done(self, key):
        kind = key[0]
        n = len(self.runtimes)
        if kind == "f1" or (kind == "char" and key[1] == "?"):
            self.open_help()
            return
        if kind in ("ctrl_c", "esc"):
            self.running = False
        elif kind == "up":
            if n:
                self.selected = (self.selected - 1) % n
                self._dirty = True
        elif kind in ("down", "tab"):
            if n:
                self.selected = (self.selected + 1) % n
                self._dirty = True
        elif kind == "backtab":
            if n:
                self.selected = (self.selected - 1) % n
                self._dirty = True
        elif kind == "char":
            ch = key[1].lower()
            if ch == "q":
                self.running = False
            elif ch == "r":
                self.restart_batch()
            elif ch == "n":
                self.screen = "form"
                self.queue = []
                self.runtimes = []
                self.confirm = None
                self.selected = 0
                self.focus = FOCUS_SRC
                self.set_field(0, "")
                self.set_field(1, "")
                self.form_error = ""
                self.form_notice = ""
                self._dirty = True
            elif ch == "e":
                r = self.selected_runtime()
                if r is not None:
                    job = (r["result"] or {}).get("job") or r["job"]
                    open_in_file_manager(job.dst)
            elif ch == "l":
                r = self.selected_runtime()
                if r is not None:
                    ld = ((r["result"] or {}).get("log_dir") or "")
                    if ld:
                        open_in_file_manager(ld)

    # ---- built-in guide (F1 / ?) ----------------------------------------
    def open_help(self):
        if self.screen != "help":
            self.help_back = self.screen
        self.screen = "help"
        self.help_scroll = 0
        self._dirty = True

    def close_help(self):
        self.screen = self.help_back
        if self.screen == "running" and self.runtimes and all(r["result"] is not None for r in self.runtimes):
            self.screen = "done"
            self.selected = max(0, min(self.selected, len(self.runtimes) - 1))
        self._dirty = True

    def on_key_help(self, key):
        kind = key[0]
        page = max(1, self.term.height - 6)
        if kind == "ctrl_c":
            self.running = False
        elif kind in ("esc", "f1", "backspace") or (kind == "char" and key[1] in ("?", "q")):
            self.close_help()
        elif kind == "up":
            self.help_scroll = max(0, self.help_scroll - 1)
        elif kind == "down":
            self.help_scroll += 1
        elif kind == "pgup":
            self.help_scroll = max(0, self.help_scroll - page)
        elif kind == "pgdn":
            self.help_scroll += page
        elif kind == "home":
            self.help_scroll = 0
        elif kind == "end":
            self.help_scroll = 10 ** 9
        self._dirty = True

    def _help_footer(self, w):
        variants = [
            [("↑↓", "scroll"), ("PgUp/PgDn", "page"), ("Home/End", "top / bottom"), ("Esc", "close")],
            [("↑↓", "scroll"), ("PgUp/PgDn", "page"), ("Esc", "close")],
            [("↑↓", "scroll"), ("Esc", "close")],
        ]
        return row_render(pick_hint(variants, w), w)

    def draw_help(self, w, h):
        full_w = w
        pad, w = layout_column(w)
        header = screen_header(w, h, "Help & guide", self.engine_label())
        cw = w - 6
        lines = build_guide_lines(GUIDE_CONTENT, cw)
        footer_rendered = footer_stack(w, h, self._help_footer(w))
        visible = max(1, h - len(header) - 2 - len(footer_rendered))
        total = len(lines)
        max_scroll = max(0, total - visible)
        try:
            self.help_scroll = int(self.help_scroll)
        except Exception:
            self.help_scroll = 0
        self.help_scroll = max(0, min(self.help_scroll, max_scroll))
        start = self.help_scroll
        end = min(total, start + visible)
        shown = list(lines[start:end])
        while len(shown) < visible:
            shown.append([(" ", "")])
        badge = ("%d–%d of %d" % (start + 1, end, total)) if total > visible else ""
        rows = list(header)
        rows += framed_panel("Guide", shown, w, border_color=C_BORDER, title_color=C_TEXT + BOLD,
                             badge=badge, badge_color=(BG_PILL + C_MUTED + BOLD) if badge else None)
        while len(rows) < h - len(footer_rendered):
            rows.append(blank_row(w))
        rows = rows[:h - len(footer_rendered)] + footer_rendered
        return [place_row(r, full_w, pad) for r in rows]

    # ---- main loop -------------------------------------------------------
    def run(self):
        self.term.enter()
        try:
            while self.running:
                now = time.time()
                key = self.term.read_key(timeout=0.05)
                if key is not None:
                    if self.screen == "form":
                        self.on_key_form(key)
                    elif self.screen == "running":
                        self.on_key_running(key)
                    elif self.screen == "done":
                        self.on_key_done(key)
                    elif self.screen == "help":
                        self.on_key_help(key)
                    if not self.running:
                        break
                active_bg = (self.screen == "help" and self.help_back == "running"
                             and any(r["result"] is None for r in self.runtimes))
                if self.screen == "running" or active_bg:
                    self.poll_runtime_jobs()
                    if (self.screen == "help" and self.help_back == "running" and self.runtimes
                            and all(r["result"] is not None for r in self.runtimes)):
                        self.help_back = "done"
                interval = 0.05 if (self.screen == "running" or active_bg) else 0.1
                if self._dirty or (now - self._last_draw) >= interval:
                    self.render()
                    self._dirty = False
                    self._last_draw = now
        finally:
            if self.screen == "running":
                for r in self.runtimes:
                    if r["result"] is None:
                        try:
                            r["state"].cancel.set()
                        except Exception:
                            pass
                deadline = time.time() + 2.0
                for r in self.runtimes:
                    w = r["worker"]
                    if r["result"] is None and w is not None and w.is_alive():
                        try:
                            w.join(timeout=max(0.05, deadline - time.time()))
                        except Exception:
                            pass
            self.term.leave()

    def render(self):
        if self.term.refresh_size():
            try:
                self.term.write("\x1b[2J")
                self.term.flush()
            except Exception:
                pass
        w, h = self.term.width, self.term.height
        if w < 64 or h < 16:
            rows = [row_render([(" VELOX ", C_ACCENT + BOLD), ("— terminal too small", C_WARN)], w),
                    row_render([(" Resize to at least 64 x 16 (now %dx%d)" % (w, h), C_MUTED)], w)]
            self.term.draw(rows)
            return
        if self.screen == "form":
            rows = self.draw_form(w, h)
        elif self.screen == "running":
            rows = self.draw_running(w, h)
        elif self.screen == "help":
            rows = self.draw_help(w, h)
        else:
            rows = self.draw_done(w, h)
        rows = rows[:h]
        self.term.draw(rows)
    # ---- form screen -----------------------------------------------------
    def _field_row(self, inner, idx, label, placeholder):
        focused = self.focus == idx
        f = self.fields[idx]
        label_w = 14
        spans = [("▸ " if focused else "  ", C_ACCENT + BOLD if focused else ""),
                 (label, C_ACCENT + BOLD if focused else C_MUTED),
                 (" " * max(1, label_w - len(label)), "")]
        room = max(8, inner - 2 - label_w)
        text = f["text"]
        if focused:
            if text:
                spans += input_spans(text, f["cursor"], True, room)
            else:
                spans += [(" ", REV + C_TEXT), (" " + trunc(placeholder, max(1, room - 2)), C_DIM)]
        elif text:
            spans.append((trunc_mid(text, room), C_TEXT))
        else:
            spans.append((placeholder, C_DIM))
        return spans

    def _preview_row(self, cw):
        """Live one-line preview of where the typed job will land (shown only when both paths resolve)."""
        src_text = self.fields[0]["text"].strip()
        dst_text = self.fields[1]["text"].strip()
        if not src_text or not dst_text:
            return None
        include = bool(self.opts.get("include_folder", False))
        try:
            job = resolve_job(src_text, dst_text, self.opts["mirror"], include)
        except Exception:
            return None
        arrow = C_ACCENT2 + BOLD
        name_col = C_TEXT + BOLD
        if job.kind == "dir":
            sname = os.path.basename(job.src.rstrip("\\/")) or job.src
            if include:
                lead = [("  →  ", arrow), ("Folder ", C_MUTED), (sname, name_col), (" → ", C_DIM)]
                used = sum(len(t) for t, _ in lead)
                hint_txt = "   ·   Folder ON = copy the folder itself"
                if cw - used - len(hint_txt) >= 22:
                    return lead + [(trunc_mid(job.dst, cw - used - len(hint_txt)), C_ACCENT), (hint_txt, C_DIM)]
                return lead + [(trunc_mid(job.dst, max(8, cw - used)), C_ACCENT)]
            lead = [("  →  ", arrow), ("Contents of ", C_MUTED), (sname, name_col), (" → ", C_DIM)]
            used = sum(len(t) for t, _ in lead)
            hint_txt = "   ·   Folder ON copies the whole folder"
            if cw - used - len(hint_txt) >= 22:
                return lead + [(trunc_mid(job.dst, cw - used - len(hint_txt)), C_ACCENT), (hint_txt, C_DIM)]
            return lead + [(trunc_mid(job.dst, max(8, cw - used)), C_ACCENT)]
        fname = os.path.basename(job.src)
        lead = [("  →  ", arrow), ("File ", C_MUTED), (fname, name_col), (" → ", C_DIM)]
        used = sum(len(t) for t, _ in lead)
        return lead + [(trunc_mid(job.dst, max(8, cw - used)), C_ACCENT)]

    def _options_row(self, cw):
        def opt(idx, label, value_spans):
            focused = self.focus == idx
            return [("▸ " if focused else "  ", C_ACCENT + BOLD if focused else ""),
                    (label, C_ACCENT + BOLD if focused else C_MUTED)] + value_spans

        sep = "   " if cw >= 64 else "  "
        mir_on = bool(self.opts["mirror"])
        mir_col = (C_WARN + BOLD) if mir_on else (C_TEXT if self.focus == FOCUS_MIRROR else C_MUTED)
        mir_val = [(" " + ("ON" if mir_on else "OFF"), mir_col)]
        sha_on = bool(self.opts["deep"])
        sha_col = (C_OK + BOLD) if sha_on else (C_TEXT if self.focus == FOCUS_DEEP else C_MUTED)
        sha_val = [(" " + ("ON" if sha_on else "OFF"), sha_col)]
        tfoc = self.focus == FOCUS_THREADS
        key_col = C_ACCENT + BOLD if tfoc else C_MUTED
        num_col = C_ACCENT + BOLD if tfoc else C_TEXT + BOLD
        val = [(" −", key_col), ("%2d" % self.opts["threads"], num_col), (" +", key_col)]
        fld_on = bool(self.opts.get("include_folder", False))
        fld_col = (C_ACCENT2 + BOLD) if fld_on else (C_TEXT if self.focus == FOCUS_FOLDER else C_MUTED)
        fld_val = [(" " + ("ON" if fld_on else "OFF"), fld_col)]
        spans = opt(FOCUS_MIRROR, "Mirror", mir_val) + [(sep, "")]
        spans += opt(FOCUS_DEEP, "SHA-256", sha_val) + [(sep, "")]
        spans += opt(FOCUS_THREADS, "Threads", val) + [(sep, "")]
        spans += opt(FOCUS_FOLDER, "Folder", fld_val)
        return spans

    def _start_row(self, cw):
        focused = self.focus == self.start_index()
        n = len(self.queue)
        count = ("%d job%s" % (n, "" if n == 1 else "s")) if n else "no jobs yet"
        if not n:
            if focused:
                return [("  ", ""), (" Start all · no jobs yet ", BG_PILL + C_MUTED + BOLD)]
            return [("  Start all", C_DIM), ("   ·   ", C_DIM), ("no jobs yet", C_DIM)]
        if focused:
            spans = [("  ", ""), (" Start all · %s " % count, BG_TEAL + C_TEXT + BOLD)]
        else:
            spans = [("  Start all", C_ACCENT + BOLD), ("   ·   ", C_DIM), (count, C_MUTED)]
        used = sum(len(t) for t, _ in spans)
        hint = " Enter "
        gap = cw - used - len(hint)
        if gap > 1:
            spans += [(" " * gap, ""), (hint, BG_PILL + C_ACCENT + BOLD)]
        return spans

    def _queue_row(self, idx, cw):
        q = self.queue[idx]
        focused = self.focus == QUEUE_BASE + idx
        bg = BG_TEAL if focused else ""
        o = q["opts"]
        j = q["job"]
        mode = "MIR" if o["mirror"] else "ADD"
        mode_style = (C_WARN + BOLD) if o["mirror"] else C_TEAL
        nest_txt = "NEST" if o.get("include_folder", False) else "FLAT"
        nest_style = (C_ACCENT2 + BOLD) if o.get("include_folder", False) else C_DIM
        deep_txt = "SHA " if o["deep"] else "fast"
        deep_style = (C_PURPLE + BOLD) if o["deep"] else C_DIM
        right = [(mode, bg + mode_style), ("  ", bg), (nest_txt, bg + nest_style), ("  ", bg),
                 (deep_txt, bg + deep_style), ("  ", bg), ("T%-2d" % o["threads"], bg + C_MUTED)]
        right_len = 3 + 2 + 4 + 2 + 4 + 2 + 3
        prefix_len = 6
        route = "%s → %s" % (j.src, j.dst)
        route_room = max(8, cw - prefix_len - right_len - 2)
        route = trunc_mid(route, route_room)
        gap = max(1, cw - prefix_len - len(route) - right_len)
        path_style = bg + (C_TEXT + BOLD if focused else C_TEXT)
        spans = [("▸ " if focused else "  ", (C_ACCENT + BOLD + bg) if focused else ""),
                 ("%2d  " % (idx + 1), bg + ((C_ACCENT2 + BOLD) if focused else C_MUTED))]
        if " → " in route:
            left, right_path = route.split(" → ", 1)
            spans += [(left, path_style), (" → ", bg + C_ACCENT2 + BOLD), (right_path, path_style)]
        else:
            spans.append((route, path_style))
        spans += [(" " * gap, bg)] + right
        return spans

    def _form_footer(self, w):
        qi = self.focus_queue_idx()
        start_i = self.start_index()
        src_empty = not self.fields[0]["text"].strip()
        dst_empty = not self.fields[1]["text"].strip()
        n_q = len(self.queue)
        run_hint = "start %d job%s" % (n_q, "" if n_q == 1 else "s")
        if self.focus == FOCUS_SRC and src_empty and n_q:
            variants = [
                [("Enter", run_hint), ("Ctrl+V", "paste a new path"), ("F1", "help"), ("Esc", "quit")],
                [("Enter", run_hint), ("F1", "help"), ("Esc", "quit")],
                [("Enter", run_hint), ("Esc", "quit")],
            ]
        elif self.focus == FOCUS_SRC:
            variants = [
                [("Enter", "next"), ("Tab", "complete path"), ("Ctrl+V", "paste"), ("F1", "help"), ("Esc", "quit")],
                [("Enter", "next"), ("Tab", "complete"), ("F1", "help"), ("Esc", "quit")],
                [("Enter", "next"), ("Tab", "complete"), ("Esc", "quit")],
            ]
        elif self.focus == FOCUS_DST and src_empty and dst_empty and n_q:
            variants = [
                [("Enter", run_hint), ("↑", "add another job"), ("F1", "help"), ("Esc", "quit")],
                [("Enter", run_hint), ("F1", "help"), ("Esc", "quit")],
                [("Enter", run_hint), ("Esc", "quit")],
            ]
        elif self.focus == FOCUS_DST:
            variants = [
                [("Enter", "add to queue"), ("Tab", "complete path"), ("Ctrl+V", "paste"), ("F1", "help"), ("Esc", "quit")],
                [("Enter", "add job"), ("Tab", "complete"), ("F1", "help"), ("Esc", "quit")],
                [("Enter", "add job"), ("Tab", "complete"), ("Esc", "quit")],
            ]
        elif self.focus == FOCUS_MIRROR:
            variants = [
                [("←/→", "toggle Mirror — OFF keeps extras in destination, ON deletes them"), ("F1", "help"), ("Esc", "quit")],
                [("←/→", "Mirror OFF keeps extras, ON deletes them"), ("F1", "help"), ("Esc", "quit")],
                [("←/→", "toggle Mirror"), ("F1", "help"), ("Esc", "quit")],
                [("←/→", "toggle Mirror"), ("Esc", "quit")],
            ]
        elif self.focus == FOCUS_DEEP:
            variants = [
                [("←/→", "toggle SHA-256 — ON hashes every file on both sides"), ("F1", "help"), ("Esc", "quit")],
                [("←/→", "toggle SHA-256 deep verify"), ("F1", "help"), ("Esc", "quit")],
                [("←/→", "toggle SHA-256"), ("Esc", "quit")],
            ]
        elif self.focus == FOCUS_THREADS:
            variants = [
                [("←/→", "or −/+ workers (1–64)"), ("Enter", "start all"), ("F1", "help"), ("Esc", "quit")],
                [("←/→", "workers"), ("−/+", "adjust"), ("Enter", "start"), ("Esc", "quit")],
            ]
        elif self.focus == FOCUS_FOLDER:
            variants = [
                [("←/→", "toggle Folder — ON copies the folder itself inside Destination, OFF copies only its contents"),
                 ("F1", "help"), ("Esc", "quit")],
                [("←/→", "Folder ON = whole folder inside Destination, OFF = contents only"), ("F1", "help"), ("Esc", "quit")],
                [("←/→", "Folder ON = whole folder, OFF = contents only"), ("F1", "help"), ("Esc", "quit")],
                [("←/→", "toggle Folder (nest / flat)"), ("Esc", "quit")],
                [("←/→", "toggle Folder"), ("Esc", "quit")],
            ]
        elif qi is not None:
            variants = [
                [("Enter", "start all"), ("←/→", "mirror"), ("F", "folder"), ("D", "SHA"), ("+/−", "threads"),
                 ("Del", "remove"), ("Esc", "back")],
                [("Enter", "start all"), ("←/→", "mirror"), ("F", "folder"), ("D", "SHA"), ("Del", "remove"),
                 ("Esc", "back")],
                [("Enter", "start"), ("←/→", "mirror"), ("F", "folder"), ("Del", "remove"), ("Esc", "back")],
                [("Enter", "start"), ("F", "folder"), ("Esc", "back")],
            ]
        else:
            variants = [
                [("Enter", "start all jobs in parallel"), ("↑↓", "move"), ("F1", "help"), ("Esc", "quit")],
                [("Enter", "start all"), ("F1", "help"), ("Esc", "quit")],
                [("Enter", "start"), ("Esc", "quit")],
            ]
        return pick_hint(variants, w)

    def _empty_queue_rows(self, cw, room):
        """Quiet three-line welcome inside the empty Queue panel (drops lines as space shrinks)."""
        head = [("  ◌  ", C_TEAL + BOLD), ("No jobs yet", C_TEXT + BOLD),
                (" — add as many as you like.", C_DIM)]
        if room <= 1:
            return [[("  ◌  ", C_TEAL + BOLD), ("No jobs yet", C_TEXT + BOLD),
                     (" — enter a Source and Destination above.", C_DIM)]]
        step = [("   ", ""),
                (" 1 ", BG_PILL + C_ACCENT + BOLD), ("Source", C_TEXT),
                ("  →  ", C_DIM),
                (" 2 ", BG_PILL + C_ACCENT + BOLD), ("Destination", C_TEXT),
                ("  →  ", C_DIM),
                (" 3 ", BG_PILL + C_ACCENT + BOLD), ("Enter to start", C_TEXT)]
        rows = [head, step]
        if room >= 3:
            full = "Tab completes paths  ·  Ctrl+V pastes  ·  SHA-256 deep verify is on by default"
            mid = "Tab completes  ·  Ctrl+V pastes  ·  SHA-256 deep verify ON"
            short = "Tab completes  ·  Ctrl+V pastes  ·  SHA-256 ON"
            tip = full if cw >= len(full) + 3 else (mid if cw >= len(mid) + 3 else short)
            rows.append([("   " + tip, C_DIM)])
        return rows[:room]

    def draw_form(self, w, h):
        full_w = w
        pad, w = layout_column(w)
        cw = w - 6
        compact = h < 18
        header = screen_header(w, h, "Multi-job backup", self.engine_label())
        footer_rows = footer_stack(w, h, row_render(self._form_footer(w), w))
        body_room = max(1, h - len(header) - len(footer_rows))
        qi = self.focus_queue_idx()

        job_rows = [
            self._field_row(cw, FOCUS_SRC, "Source", "Folder or file path"),
            self._field_row(cw, FOCUS_DST, "Destination", "Target folder path"),
        ]
        preview = self._preview_row(cw)
        if preview is not None:
            job_rows.append(preview)
        if not compact:
            job_rows.append([(" ", "")])
        job_rows.append(self._options_row(cw))
        job_rows.append(self._start_row(cw))
        block = list(framed_panel("New job", job_rows, w,
                                  border_color=C_BORDER,
                                  title_color=(C_TEXT + BOLD) if qi is None else C_MUTED))
        if self.form_error:
            block.append(row_render([("  ✖  ", C_ERR + BOLD), (trunc(self.form_error, w - 7), C_ERR)], w))
        elif self.form_notice:
            block.append(row_render([("  ✔  ", C_OK + BOLD), (trunc(self.form_notice, w - 7), C_OK)], w))

        n = len(self.queue)
        avail = body_room - len(block)
        if avail >= 3:
            gap = 1 if avail >= 5 else 0
            panel_rows = max(1, avail - gap - 2)
            if n == 0:
                q_rows = self._empty_queue_rows(cw, min(3, panel_rows))
                q_badge, q_bcol = "", None
            else:
                anchor = qi if qi is not None else n - 1
                q_content = min(n, panel_rows)
                q_start = self._window_start(n, q_content, anchor)
                q_end = min(n, q_start + q_content)
                q_rows = [self._queue_row(i, cw) for i in range(q_start, q_end)]
                if n > q_content:
                    q_badge = "%d–%d of %d" % (q_start + 1, q_end, n)
                else:
                    q_badge = "%d job%s" % (n, "" if n == 1 else "s")
                q_bcol = BG_PILL + C_MUTED + BOLD
            if gap:
                block.append(blank_row(w))
            block += framed_panel("Queue", q_rows, w, border_color=C_BORDER,
                                  title_color=(C_TEXT + BOLD) if qi is not None else C_MUTED,
                                  badge=q_badge, badge_color=q_bcol)

        if len(block) > body_room:
            block = block[:body_room]
        free = max(0, body_room - len(block))
        top = free // 2
        rows = list(header) + [blank_row(w)] * top + block + [blank_row(w)] * (free - top) + footer_rows
        if len(rows) > h:
            rows = rows[:h]
        while len(rows) < h:
            rows.append(blank_row(w))
        return [place_row(r, full_w, pad) for r in rows]

    # ---- views / metrics -------------------------------------------------
    @staticmethod
    def _window_start(n, content, anchor):
        if n <= content:
            return 0
        start = anchor - content // 2
        if start < 0:
            start = 0
        if start > n - content:
            start = n - content
        return start

    def _track_runtime(self, r, snap, now):
        mon = r["mon"]
        phase = snap.get("phase")
        b = float(snap.get("bytes_done") or 0)
        if mon["phase"] != phase:
            mon["phase"] = phase
            mon["t0"] = now
            mon["samples"] = []
        if mon["samples"] and b < mon["samples"][-1][1] - 1:
            mon["samples"] = []
            mon["t0"] = now
        mon["samples"].append((now, b))
        while len(mon["samples"]) > 2 and (now - mon["samples"][0][0]) > 5.0:
            mon["samples"].pop(0)
        first = mon["samples"][0]
        last = mon["samples"][-1]
        dt = last[0] - first[0]
        speed = 0.0
        if dt >= 0.4:
            speed = (last[1] - first[1]) / dt
        elif (now - mon["t0"]) >= 0.8:
            speed = b / max(0.001, now - mon["t0"])
        if speed < 0 or math.isnan(speed) or math.isinf(speed):
            speed = 0.0
        mon["speed"] = speed
        return speed

    def _view_runtime(self, r, now):
        snap = r["state"].snap()
        phase = snap.get("phase") or "scan"
        speed = self._track_runtime(r, snap, now)
        total = float(snap.get("bytes_total") or 0)
        done = float(snap.get("bytes_done") or 0)
        ft = int(snap.get("files_total") or 0)
        fd = int(snap.get("files_done") or 0)
        det = total > 0
        if det:
            done = max(0.0, min(done, total))
        ratio = clamp_ratio(done, total, 0.999) if det else 0.0
        eta = None
        if det and speed > 1:
            eta = max(0.0, (total - done) / speed)
        return {"finished": False, "status": "running", "phase": phase, "done": done, "total": total,
                "files_done": fd, "files_total": ft, "determinate": det, "ratio": ratio,
                "speed": speed, "elapsed": max(0.0, now - r["started_at"]), "eta": eta,
                "current": snap.get("current") or "", "info": snap.get("info") or "",
                "cancelling": bool(snap.get("cancelling"))}

    def _view_finished(self, r):
        res = r["result"] or {}
        plan = res.get("plan") or {}
        status = res.get("status") or "failed"
        total = float(plan.get("bytes") or 0)
        ft = int(plan.get("files") or 0)
        if status in ("ok", "uptodate"):
            done, fd, det, ratio = total, ft, True, 1.0
        else:
            done = float(res.get("copied_bytes") or 0)
            fd = int(res.get("copied_files") or 0)
            det = total > 0 or done > 0
            ratio = clamp_ratio(done, total, 1.0) if total > 0 else 0.0
        return {"finished": True, "status": status, "phase": "done", "done": done, "total": total,
                "files_done": fd, "files_total": ft, "determinate": det, "ratio": ratio,
                "speed": float(res.get("avg_speed") or 0), "elapsed": float(res.get("total_time") or 0),
                "eta": 0.0, "current": "", "info": "", "cancelling": False}

    def _view(self, r, now):
        if r["result"] is not None:
            return self._view_finished(r)
        return self._view_runtime(r, now)

    @staticmethod
    def _indeterminate_bar(bar_w, now):
        win = max(4, bar_w // 4)
        pos = int((now * 18) % (bar_w + win * 2)) - win
        left = max(0, min(bar_w, pos))
        mid_end = max(0, min(bar_w, pos + win))
        return C_DIM + "─" * left + C_ACCENT + "━" * (mid_end - left) + C_DIM + "─" * (bar_w - mid_end) + RESET

    @staticmethod
    def _phase_title(phase):
        return {"scan": "Scanning", "copy": "Copying", "verify": "Verifying tree",
                "hash": "SHA-256 hashing", "done": "Done"}.get(phase, phase)

    # ---- running view pieces --------------------------------------------
    def _job_right(self, r, v, compact):
        if not v["finished"]:
            phase = v["phase"]
            spin = spin_char()
            if v["determinate"]:
                barw = 6 if compact else 10
                filled = int(round(v["ratio"] * barw))
                color = C_PURPLE if phase == "hash" else C_ACCENT
                spans = [("[", C_DIM)]
                if filled:
                    spans.append(("█" * filled, color))
                if barw - filled:
                    spans.append(("░" * (barw - filled), C_DIM))
                spans.append(("] ", C_DIM))
                if compact:
                    spans.append(("%3.0f%%" % (v["ratio"] * 100.0), C_ACCENT + BOLD))
                else:
                    spans.append(("%4.1f%%" % (v["ratio"] * 100.0), C_ACCENT + BOLD))
                    spans.append(("  %s / %s" % (human_size(v["done"]), human_size(v["total"])), C_MUTED))
                eta_txt = human_time(v["eta"])
                spans += [("  ETA ", C_DIM), (eta_txt, C_WARN + BOLD if v["eta"] is not None else C_DIM)]
                if compact:
                    spans.append(("  " + spin, C_ACCENT))
                if phase == "hash" and not compact:
                    spans += [("  SHA ", C_DIM), (spin, C_PURPLE + BOLD)]
                return spans
            label = self._phase_title(phase).split(" ")[0]
            if phase == "hash":
                label = "SHA-256"
            found = human_size(v["done"]) if v["done"] > 0 else ""
            tail = ("  " + found) if found else ""
            return [(spin + " ", C_ACCENT + BOLD), (label + tail, C_ACCENT)]
        res = r["result"] or {}
        status = v["status"]
        plan = res.get("plan") or {}
        if status == "ok":
            spans = [("✔ ", C_OK + BOLD), (human_size(res.get("copied_bytes", 0)), C_TEXT),
                     (" · %s f" % fmt_count(plan.get("files", 0)), C_MUTED),
                     (" · " + human_time(res.get("total_time", 0)), C_MUTED)]
            if not compact:
                ver = res.get("verify") or {}
                deep = res.get("deep")
                spans += [(" · ", C_DIM), ("T✔" if ver.get("ok") else "T✖", C_OK if ver.get("ok") else C_WARN + BOLD)]
                if deep is not None:
                    spans += [(" ", ""), ("H✔" if deep.get("ok") else "H✖", C_OK if deep.get("ok") else C_ERR + BOLD)]
            return spans
        if status == "uptodate":
            return [("≡ ", C_ACCENT + BOLD), ("up to date", C_ACCENT), (" · " + human_time(res.get("total_time", 0)), C_MUTED)]
        if status == "cancelled":
            return [("■ ", C_WARN + BOLD), ("cancelled", C_WARN), (" · " + human_size(res.get("copied_bytes", 0)), C_MUTED)]
        err = clean_msg(res.get("error") or "failed", 34)
        spans = [("✖ ", C_ERR + BOLD), ("FAILED", C_ERR + BOLD)]
        if not compact:
            spans.append((" · " + err, C_DIM))
        return spans

    def _job_row(self, r, v, cw, is_selected):
        compact = cw < 96
        right = self._job_right(r, v, compact)
        right_len = sum(len(t) for t, _ in right)
        room = cw - right_len - 2
        if room < 12 and not compact:
            compact = True
            right = self._job_right(r, v, compact)
            right_len = sum(len(t) for t, _ in right)
            room = cw - right_len - 2
        if v["finished"]:
            icon = STATUS_ICONS.get(v["status"], "•")
            icol = STATUS_COLORS.get(v["status"], C_MUTED) + BOLD
        else:
            icon = spin_char()
            icol = (C_WARN if v.get("cancelling") else C_ACCENT) + BOLD
        mode_txt = "M" if r["opts"]["mirror"] else "A"
        mode_col = C_WARN + BOLD if r["opts"]["mirror"] else C_MUTED
        route = "%s → %s" % (r["job"].src, r["job"].dst)
        prefix_len = 9
        path_room = max(8, room - prefix_len)
        route_txt = trunc_mid(route, path_room)
        gap = max(1, cw - prefix_len - len(route_txt) - right_len)
        spans = [("▸ " if is_selected else "  ", C_ACCENT + BOLD if is_selected else ""),
                 ("%2d " % (r["idx"] + 1), C_MUTED), (icon, icol), (" ", ""), (mode_txt, mode_col), (" ", ""),
                 (route_txt, C_TEXT + BOLD if is_selected else C_TEXT),
                 (" " * gap, "")]
        spans += right
        return spans

    def _overview_rows(self, views, now, cw):
        n = len(views)
        finished = [v for v in views if v["finished"]]
        running_views = [v for v in views if not v["finished"]]
        hash_views = [v for v in running_views if v["phase"] == "hash"]
        all_det = all(v["finished"] or v["determinate"] for v in views)
        active = [v for v in views if v["finished"] or v["determinate"]]
        g_total = 0.0
        g_done = 0.0
        g_fd = 0
        g_ft = 0
        for v in active:
            if not v["finished"] and v["phase"] == "hash":
                # hashing counts both sides (2x payload): the transfer itself is complete
                g_total += v["total"] / 2.0
                g_done += v["total"] / 2.0
                g_fd += v["files_total"]
                g_ft += v["files_total"]
            else:
                g_total += v["total"]
                g_done += v["done"]
                g_fd += v["files_done"]
                g_ft += v["files_total"]
        g_speed = sum(v["speed"] for v in running_views if v["phase"] != "hash")
        det = all_det and (g_total > 0 or not running_views)
        g_eta = None
        if det and running_views:
            if g_speed > 1:
                g_eta = max(0.0, (g_total - g_done) / g_speed)
            ratio = min(clamp_ratio(g_done, g_total, 1.0), 0.999)
            if g_total == 0:
                ratio = 0.0
        elif det:
            g_eta = 0.0
            if g_total > 0:
                ratio = clamp_ratio(g_done, g_total, 1.0)
            else:
                ratio = 0.0
        else:
            ratio = 0.0
        elapsed = max(0.0, now - self.started_at)
        barw = max(12, min(30, cw - 58))
        spin = spin_char()
        if det:
            bar_str = bar(barw, ratio, C_ACCENT)
            pct_spans = [("%5.1f%%" % (ratio * 100.0), C_ACCENT + BOLD)]
        else:
            bar_str = self._indeterminate_bar(barw, now)
            pct_spans = [("  " + spin + "  ", C_ACCENT + BOLD)]
        row1 = [(" ", ""), (bar_str, ""), ("  ", "")] + pct_spans + [
            ("   Jobs ", C_MUTED), ("%d / %d" % (len(finished), n), C_TEXT + BOLD), (" done", C_MUTED)]
        if running_views and det:
            row1.append(("   " + spin, C_ACCENT))
        if det:
            left = max(0.0, g_total - g_done)
            left_txt = human_size(left)
        else:
            left_txt = "--"
        total_txt = human_size(g_total) if (g_total > 0 or det) else "scanning…"
        row2 = [(" Sent ", C_MUTED), (human_size(g_done), C_TEXT + BOLD), (" / " + total_txt, C_MUTED),
                ("   Left ", C_MUTED), (left_txt, C_TEXT + BOLD),
                ("   Files ", C_MUTED), (fmt_count(g_fd), C_TEXT + BOLD),
                (" / " + (fmt_count(g_ft) if g_ft > 0 else "?"), C_MUTED)]
        if hash_views and cw >= 88:
            row2 += [("   SHA-256 checking %d job(s)" % len(hash_views), C_PURPLE + BOLD)]
        elif not all_det and cw >= 96:
            row2 += [("   (totals grow as scans finish)", C_DIM)]
        row3 = [(" Speed ", C_MUTED), (human_speed(g_speed), C_ACCENT + BOLD),
                ("   Elapsed ", C_MUTED), (human_time(elapsed), C_TEXT),
                ("   ETA ", C_MUTED), (human_time(g_eta) if det else "--:--:--", C_WARN + BOLD if (det and g_eta is not None) else C_DIM)]
        if cw >= 92:
            counts = {}
            for v in views:
                counts[v["status"]] = counts.get(v["status"], 0) + 1
            row3 += [("    Run ", C_MUTED), (str(len(running_views)), C_ACCENT + BOLD),
                     ("  ✔ ", C_OK), (str(counts.get("ok", 0)), C_OK + BOLD),
                     ("  ≡ ", C_ACCENT), (str(counts.get("uptodate", 0)), C_ACCENT + BOLD),
                     ("  ✖ ", C_ERR), (str(counts.get("failed", 0)), C_ERR + BOLD),
                     ("  ■ ", C_WARN), (str(counts.get("cancelled", 0)), C_WARN + BOLD)]
        return [row1, row2, row3]

    def _cancel_modal_row(self, r, cw):
        if self.confirm.get("mode") == "all":
            run_n = sum(1 for x in self.runtimes if x["result"] is None)
            q_long = "Cancel all %d running job(s)?" % run_n
            q_short = "Cancel all %d job(s)?" % run_n
        else:
            idx = self.confirm.get("idx", 0)
            r = self.runtimes[idx]
            q_long = "Cancel job #%d (%s → %s)?" % (
                idx + 1, trunc_mid(r["job"].src, 24), trunc_mid(r["job"].dst, 24))
            q_short = "Cancel job #%d?" % (idx + 1)
        long_row = [("  ⚠  ", C_ERR + BOLD), (q_long, C_WARN + BOLD), ("    ", ""),
                    ("Y / Enter", C_ACCENT + BOLD), (" confirm", C_MUTED), ("  ·  ", C_DIM),
                    ("Esc / N", C_ACCENT + BOLD), (" keep running", C_MUTED)]
        if sum(len(t) for t, _ in long_row) > cw:
            long_row = [("  ⚠  ", C_ERR + BOLD), (q_short, C_WARN + BOLD), ("    ", ""),
                        ("Y", C_ACCENT + BOLD), (" confirm", C_MUTED), ("  ·  ", C_DIM),
                        ("Esc", C_ACCENT + BOLD), (" keep running", C_MUTED)]
        return long_row

    def _running_footer(self, w):
        variants = [
            [("↑↓", "select"), ("X", "cancel job"), ("Esc", "cancel all"), ("?", "help")],
            [("↑↓", "select"), ("X", "cancel job"), ("Esc", "cancel all")],
            [("↑↓", "select"), ("X", "cancel"), ("Esc", "all")],
        ]
        return row_render(pick_hint(variants, w), w)

    # ---- detail rows (running + finished) -------------------------------
    def _running_detail_rows(self, r, v, cw):
        if v["finished"]:
            return self._finished_detail_rows(r, r["result"] or {}, cw)
        phase = v["phase"]
        spin = spin_char()
        barw = max(10, min(26, cw - 52))
        title = self._phase_title(phase)
        if v["determinate"]:
            bar_str = bar(barw, v["ratio"], C_PURPLE if phase == "hash" else C_ACCENT)
            row1 = [(" ", ""), (bar_str, ""), ("  ", ""), ("%5.1f%%" % (v["ratio"] * 100.0), C_ACCENT + BOLD),
                    ("   " + title + "  " + spin, C_ACCENT if not v["cancelling"] else C_WARN),
                    ("   (cancelling…)" if v["cancelling"] else "", C_WARN)]
        else:
            row1 = [(" ", ""), (self._indeterminate_bar(barw, time.time()), ""), ("  ", ""),
                    ("  " + spin + "  " + title, C_ACCENT + BOLD),
                    ("   (cancelling…)" if v["cancelling"] else "", C_WARN)]
        opts = r["opts"]
        mode_txt = "MIRROR (extras deleted)" if opts["mirror"] else "ADD / UPDATE"
        row3 = [(" Speed ", C_MUTED), (human_speed(v["speed"]), C_ACCENT + BOLD),
                ("   Elapsed ", C_MUTED), (human_time(v["elapsed"]), C_TEXT),
                ("   ETA ", C_MUTED),
                (human_time(v["eta"]) if v["determinate"] else "--:--:--", C_WARN + BOLD if v["eta"] is not None else C_DIM)]
        used3 = sum(len(t) for t, _ in row3)
        extras3 = [
            [("   Mode ", C_MUTED), (mode_txt, C_WARN if opts["mirror"] else C_ACCENT2 + BOLD)],
        ]
        if getattr(r.get("job"), "kind", "dir") == "dir":
            extras3.append([(" · Folder %s" % ("nest" if opts.get("include_folder") else "flat"), C_DIM)])
        extras3 += [
            [(" · %d workers" % opts["threads"], C_DIM)],
            [(" · SHA-256 %s" % ("on" if opts["deep"] else "off"), C_DIM)],
        ]
        for ex in extras3:
            ex_len = sum(len(t) for t, _ in ex)
            if used3 + ex_len <= cw:
                row3 += ex
                used3 += ex_len
        if v["determinate"]:
            left = max(0.0, v["total"] - v["done"])
            sent_label = " Hashed " if phase == "hash" else " Sent "
            full2 = [(sent_label, C_MUTED), (human_size(v["done"]), C_TEXT + BOLD), (" / " + human_size(v["total"]), C_MUTED),
                     ("   Left ", C_MUTED), (human_size(left), C_TEXT + BOLD),
                     ("   Files ", C_MUTED), (fmt_count(v["files_done"]), C_TEXT + BOLD),
                     (" / " + fmt_count(v["files_total"]), C_MUTED)]
            if sum(len(t) for t, _ in full2) <= cw:
                row2 = full2
            else:
                row2 = [(sent_label, C_MUTED), (human_size(v["done"]), C_TEXT + BOLD), (" / " + human_size(v["total"]), C_MUTED),
                        ("   Left ", C_MUTED), (human_size(left), C_TEXT + BOLD)]
        elif phase == "scan":
            flabel = "   Files needing copy " if cw >= 84 else "   Files "
            row2 = [(" Found ", C_MUTED), (human_size(v["done"]), C_TEXT + BOLD),
                    (flabel, C_MUTED), (fmt_count(v["files_done"]), C_TEXT + BOLD)]
            info = v["info"] or "Comparing source and destination…"
            room2 = cw - sum(len(t) for t, _ in row2) - 3
            if room2 >= 12:
                row2.append(("   " + trunc(info, room2), C_DIM))
        elif phase == "verify":
            phrase = "re-scanning both trees to confirm every file is in place…"
            row2 = [(" Verifying ", C_MUTED), (phrase, C_TEXT)]
            if sum(len(t) for t, _ in row2) > cw - 12:
                row2 = [(" Verifying ", C_MUTED), ("re-scanning both trees…", C_TEXT)]
            info = v["info"] or ""
            room2 = cw - sum(len(t) for t, _ in row2) - 3
            if info and room2 >= 10:
                row2.append(("   " + trunc(info, room2), C_DIM))
        else:
            row2 = [(" Copying ", C_MUTED), ("zero-byte / small files", C_TEXT),
                    ("   Files ", C_MUTED), (fmt_count(v["files_done"]), C_TEXT + BOLD),
                    (" / " + fmt_count(v["files_total"]), C_MUTED)]
        src_room = max(10, (cw - 28) // 2)
        dst_room = max(10, cw - 28 - src_room)
        row4 = [(" Source ", C_MUTED), (trunc_mid(r["job"].src, src_room), C_TEXT),
                ("  →  Target ", C_MUTED), (trunc_mid(r["job"].dst, dst_room), C_TEXT)]
        cur = v["current"]
        if not cur:
            if phase == "scan":
                cur = "Comparing names, sizes and timestamps on both sides..."
            elif phase == "verify":
                cur = "Re-scanning source and destination to confirm the copy..."
            elif phase == "hash":
                cur = "Preparing SHA-256 hashing..."
            elif phase == "copy":
                cur = "Preparing copy..."
        row5 = [(" Current ", C_MUTED), (trunc_mid(cur, cw - 10), C_TEXT if cur else C_DIM)]
        return [row1, row2, row3, row4, row5]

    def _verification_spans(self, res, cw):
        status = res.get("status")
        ver = res.get("verify") or {}
        deep = res.get("deep")
        opts = res.get("opts") or {}
        if status == "cancelled":
            return [(" Verify  ", C_MUTED), ("not run — backup was cancelled", C_WARN)]
        base = [(" Verify  ", C_MUTED)]
        cbase = [(" Verify  ", C_MUTED)]
        if status == "uptodate":
            base += [("✔ tree scan", C_OK), (" — nothing needed copying", C_DIM)]
            cbase += [("✔ tree scan", C_OK), (" — up to date", C_DIM)]
        elif status == "ok":
            if ver.get("ok"):
                base += [("✔ tree", C_OK), (" (0 file(s) left to copy)", C_DIM)]
                cbase += [("✔ tree", C_OK), (" (0 left)", C_DIM)]
            else:
                base += [("✖ tree", C_WARN + BOLD), (" (%s file(s) still need copying)" % fmt_count(ver.get("files", 0)), C_WARN)]
                cbase += [("✖ tree", C_WARN + BOLD), (" (%s left)" % fmt_count(ver.get("files", 0)), C_WARN)]
        else:
            if ver.get("ok"):
                base.append(("✔ tree", C_OK))
                cbase.append(("✔ tree", C_OK))
            elif ver:
                base.append(("✖ tree", C_WARN + BOLD))
                cbase.append(("✖ tree", C_WARN + BOLD))
                if ver.get("files"):
                    base.append((" (%s file(s) need copying)" % fmt_count(ver.get("files")), C_WARN))
                    cbase.append((" (%s left)" % fmt_count(ver.get("files")), C_WARN))
            else:
                base.append(("— tree verification did not run", C_DIM))
                cbase.append(("— tree n/a", C_DIM))
        base2 = list(base)
        cbase2 = list(cbase)
        if deep is not None:
            base.append(("   ·   ", C_DIM))
            cbase.append(("  ·  ", C_DIM))
            if deep.get("ok"):
                extra = ""
                if deep.get("skipped"):
                    extra = " · %s symlink/junction item(s) skipped" % fmt_count(deep.get("skipped"))
                base += [("✔ SHA-256", C_OK), (" %s file(s), %s hashed on both sides%s" % (
                    fmt_count(deep.get("checked", 0)), human_size(deep.get("bytes", 0)), extra), C_DIM)]
                cbase += [("✔ SHA-256", C_OK), (" %s file(s), %s" % (
                    fmt_count(deep.get("checked", 0)), human_size(deep.get("bytes", 0))), C_DIM)]
            else:
                base += [("✖ SHA-256", C_ERR + BOLD), (" %s file(s) differ or are missing" % fmt_count(deep.get("mismatch_count", 0)), C_ERR)]
                cbase += [("✖ SHA-256", C_ERR + BOLD), (" %s file(s) differ/missing" % fmt_count(deep.get("mismatch_count", 0)), C_ERR)]
        elif status in ("ok", "uptodate") and opts.get("deep") is False:
            base += [("   ·   ", C_DIM), ("SHA-256 off (quick tree verification only)", C_DIM)]
            cbase += [("  ·  ", C_DIM), ("SHA-256 off", C_DIM)]
        if sum(len(t) for t, _ in base) <= cw:
            return base
        if sum(len(t) for t, _ in cbase) <= cw:
            return cbase
        if deep is not None and deep.get("ok"):
            short = cbase2 + [("  ·  ", C_DIM), ("✔ SHA-256", C_OK)]
            if sum(len(t) for t, _ in short) <= cw:
                return short
        return cbase

    def _finished_detail_rows(self, r, res, cw):
        job = res.get("job") or r["job"]
        opts = res.get("opts") or r["opts"]
        plan = res.get("plan") or {}
        status = res.get("status") or "failed"
        col = STATUS_COLORS.get(status, C_MUTED)
        icon = STATUS_ICONS.get(status, "•")
        title = STATUS_TITLES.get(status, str(status).upper())
        prefix_len = len(icon + "  " + title + "  —  ")
        room = max(12, cw - prefix_len)
        if status == "ok":
            delete_only = (not opts.get("mirror") and plan.get("files", 0) == 0 and plan.get("extras", 0) > 0)
            if delete_only:
                note = "destination mirrored — %s extra item(s) removed, everything else verified" % fmt_count(plan.get("extras", 0))
                if len(note) > room:
                    note = "mirrored — %s extra item(s) removed" % fmt_count(plan.get("extras", 0))
            else:
                note = "copied and verified successfully"
        elif status == "uptodate":
            note = "destination already contains every file from source — nothing needed copying"
            if len(note) > room:
                note = "already up to date — nothing needed copying"
        elif status == "cancelled":
            note = "stopped by user; files already copied remain — run again to finish incrementally"
            if len(note) > room:
                note = "stopped by user — run again to finish incrementally"
        else:
            note = clean_msg(res.get("error") or "unknown error", room)
        note = trunc(note, room)
        row1 = [(icon + "  ", col + BOLD), (title, col + BOLD), ("  —  " + note, C_TEXT if status in ("ok", "uptodate") else col)]
        copied_f = int(res.get("copied_files", 0))
        copied_b = float(res.get("copied_bytes", 0))
        avg = human_speed(res.get("avg_speed", 0))
        status_word = "Copied" if status in ("ok", "uptodate") else ("Copied so far" if status == "cancelled" else "Copied before failure")
        plan_span = [("   ·   plan ", C_DIM), ("%s file(s), %s" % (fmt_count(plan.get("files", 0)), human_size(plan.get("bytes", 0))), C_TEXT)]
        avg_span = [("   ·   average ", C_DIM), (avg, C_ACCENT + BOLD)]
        row2 = [(" %s " % status_word, C_MUTED), ("%s file(s), %s" % (fmt_count(copied_f), human_size(copied_b)), C_TEXT + BOLD)]
        used2 = sum(len(t) for t, _ in row2)
        if used2 + sum(len(t) for t, _ in avg_span) <= cw:
            row2 += avg_span
            used2 += sum(len(t) for t, _ in avg_span)
        if used2 + sum(len(t) for t, _ in plan_span) <= cw:
            row2 += plan_span
        mode_txt = "MIRROR (extras deleted)" if opts.get("mirror") else "ADD / UPDATE (nothing deleted)"
        row3 = [(" Mode ", C_MUTED), (mode_txt, C_WARN if opts.get("mirror") else C_ACCENT2 + BOLD)]
        used3 = sum(len(t) for t, _ in row3)
        folder_txt = "nest (whole folder)" if opts.get("include_folder") else "flat (contents only)"
        chunks3 = []
        if getattr(job, "kind", "dir") == "dir":
            chunks3.append([("   ·   folder ", C_MUTED), (folder_txt, C_TEXT)])
        for chunk in chunks3 + [[("   ·   engine ", C_MUTED), (res.get("engine") or "-", C_TEXT)],
                      [("   ·   workers ", C_MUTED), (str(opts.get("threads", "-")), C_TEXT)],
                      [("   ·   SHA-256 ", C_MUTED), ("on" if opts.get("deep") else "off", C_OK if opts.get("deep") else C_DIM)]]:
            clen = sum(len(t) for t, _ in chunk)
            if used3 + clen <= cw:
                row3 += chunk
                used3 += clen
        has_hash = (res.get("deep") is not None or opts.get("deep"))
        t_full = [(" Time ", C_MUTED), ("Scan ", C_DIM), (human_time(res.get("scan_time", 0)), C_TEXT),
                  ("   Copy ", C_DIM), (human_time(res.get("copy_time", 0)), C_TEXT),
                  ("   Verify ", C_DIM), (human_time(res.get("verify_time", 0)), C_TEXT)]
        if has_hash:
            t_full += [("   SHA-256 ", C_DIM), (human_time(res.get("hash_time", 0)), C_TEXT)]
        t_full += [("   Total ", C_DIM), (human_time(res.get("total_time", 0)), C_ACCENT + BOLD)]
        if sum(len(t) for t, _ in t_full) <= cw:
            row4 = t_full
        else:
            t_compact = [(" Time ", C_MUTED), ("scan ", C_DIM), (human_time(res.get("scan_time", 0)), C_TEXT)]
            used4 = sum(len(t) for t, _ in t_compact)
            total_chunk = [(" · total ", C_DIM), (human_time(res.get("total_time", 0)), C_ACCENT + BOLD)]
            total_len = sum(len(t) for t, _ in total_chunk)
            opts_chunks = [
                [(" · copy ", C_DIM), (human_time(res.get("copy_time", 0)), C_TEXT)],
                [(" · verify ", C_DIM), (human_time(res.get("verify_time", 0)), C_TEXT)],
            ]
            if has_hash:
                opts_chunks.append([(" · sha ", C_DIM), (human_time(res.get("hash_time", 0)), C_TEXT)])
            for ch in opts_chunks:
                clen = sum(len(t) for t, _ in ch)
                if used4 + clen + total_len <= cw:
                    t_compact += ch
                    used4 += clen
            if used4 + total_len <= cw:
                t_compact += total_chunk
            row4 = t_compact
        src_room = max(10, (cw - 28) // 2)
        dst_room = max(10, cw - 28 - src_room)
        row5 = [(" Source ", C_MUTED), (trunc_mid(job.src, src_room), C_TEXT),
                ("  →  Target ", C_MUTED), (trunc_mid(job.dst, dst_room), C_TEXT)]
        row6 = self._verification_spans(res, cw)
        row7 = [(" Logs ", C_MUTED), (trunc_mid(res.get("log_dir") or "-", cw - 8), C_DIM)]
        return [row1, row2, row3, row4, row5, row6, row7]

    def _problem_plain_lines(self, r):
        res = r["result"] or {}
        out = []
        deep = res.get("deep")
        ver = res.get("verify") or {}
        if res.get("status") == "failed" and res.get("error"):
            out.append(res["error"])
        if deep is not None and not deep.get("ok"):
            for m in deep.get("mismatches", [])[:12]:
                out.append("SHA-256: " + m)
            if deep.get("mismatch_count", 0) > 12:
                out.append("... and %d more differing file(s)" % (deep.get("mismatch_count", 0) - 12))
        if res.get("status") == "ok" and ver and not ver.get("ok"):
            out.append("%s file(s) still need copying — run the backup again" % fmt_count(ver.get("files", 0)))
        return out

    # ---- running screen --------------------------------------------------
    def draw_running(self, w, h):
        full_w = w
        if not self.runtimes:
            return [blank_row(full_w)]
        pad, w = layout_column(w)
        now = time.time()
        views = [self._view(r, now) for r in self.runtimes]
        n = len(self.runtimes)
        self.selected = max(0, min(self.selected, n - 1))
        sel_r = self.runtimes[self.selected]
        sel_v = views[self.selected]
        cw = w - 6

        header = screen_header(w, h, "Backup in progress", self.engine_label())
        want_overview = h >= 21
        modal_rows = [self._cancel_modal_row(sel_r, cw)] if self.confirm is not None else []
        detail_rows = self._running_detail_rows(sel_r, sel_v, cw)
        footer_rendered = footer_stack(w, h, self._running_footer(w))
        modal_h = len(modal_rows) + (1 if modal_rows else 0)

        def jobs_space_for(drows, with_overview):
            fixed = len(header) + (5 if with_overview else 0) + modal_h + (len(drows) + 2) + len(footer_rendered)
            return h - fixed

        jobs_space = jobs_space_for(detail_rows, want_overview)
        if jobs_space < 3 and want_overview:
            want_overview = False
            jobs_space = jobs_space_for(detail_rows, want_overview)
        if jobs_space < 3:
            allowed = h - len(header) - (5 if want_overview else 0) - modal_h - 3 - len(footer_rendered) - 2
            if allowed < 1:
                allowed = 1
            detail_rows = detail_rows[:allowed]
            jobs_space = jobs_space_for(detail_rows, want_overview)
            if jobs_space < 3 and want_overview:
                want_overview = False
                jobs_space = jobs_space_for(detail_rows, want_overview)
        jobs_content = max(1, min(n, jobs_space - 2))
        jobs_panel_h = jobs_content + 2
        leftover = h - len(header) - (5 if want_overview else 0) - modal_h - jobs_panel_h - (len(detail_rows) + 2) - len(footer_rendered)
        activity_content = 0
        if leftover >= 4:
            activity_content = leftover - 2

        rows = list(header)
        if want_overview:
            any_running = any(not v["finished"] for v in views)
            rows += framed_panel("Overview", self._overview_rows(views, now, cw), w, border_color=C_BORDER,
                                 title_color=C_TEXT + BOLD, badge=("● LIVE" if any_running else "DONE"),
                                 badge_color=BG_PILL + ((C_OK if any_running else C_MUTED) + BOLD))
        if modal_rows:
            for mr in modal_rows:
                rows.append(row_render(mr, w))
            rows.append(blank_row(w))

        # ---- jobs panel ----
        j_start = self._window_start(n, jobs_content, self.selected)
        j_end = min(n, j_start + jobs_content)
        job_rows = [self._job_row(self.runtimes[i], views[i], cw, i == self.selected) for i in range(j_start, j_end)]
        if n > jobs_content:
            j_badge = "%d–%d of %d" % (j_start + 1, j_end, n)
        else:
            j_badge = "%d job%s" % (n, "" if n == 1 else "s")
        rows += framed_panel("Jobs", job_rows, w, border_color=C_BORDER, title_color=C_TEXT + BOLD,
                             badge=j_badge, badge_color=BG_PILL + C_MUTED + BOLD)

        # ---- selected job detail ----
        if sel_v["finished"]:
            dcol = STATUS_COLORS.get(sel_v["status"], C_DIM)
        else:
            dcol = C_ACCENT2
        rows += framed_panel("Job %d" % (self.selected + 1), detail_rows, w, border_color=C_BORDER,
                             title_color=C_TEXT + BOLD,
                             badge=("DONE" if sel_v["finished"] else "RUNNING"),
                             badge_color=BG_PILL + dcol + BOLD)

        # ---- activity of selected job ----
        if activity_content > 0:
            evs = sel_r["events"][-activity_content:]
            ev_rows = [self._event_row(ev) for ev in evs]
            while len(ev_rows) < activity_content:
                ev_rows.append([(" ", "")])
            rows += framed_panel("Job %d activity" % (self.selected + 1), ev_rows, w, border_color=C_BORDER,
                                 title_color=C_MUTED)

        body_room = h - len(footer_rendered)
        if len(rows) > body_room:
            rows = rows[:body_room]
        while len(rows) < body_room:
            rows.append(blank_row(w))
        rows += footer_rendered
        return [place_row(r, full_w, pad) for r in rows]
    def _event_row(self, ev):
        ts, text, level = ev
        col = {"info": C_MUTED, "accent": C_ACCENT, "warn": C_WARN, "err": C_ERR, "dim": C_DIM, "ok": C_OK}.get(level, C_MUTED)
        icon = {"info": "•", "accent": "▸", "warn": "!", "err": "✖", "dim": "·", "ok": "✔"}.get(level, "•")
        clock = time.strftime("%H:%M:%S", time.localtime(ts))
        return [("[%s] " % clock, C_DIM), (icon + " ", col + BOLD), (text, col)]

    # ---- done screen -----------------------------------------------------
    def _done_summary(self, views, now):
        counts = {"ok": 0, "uptodate": 0, "failed": 0, "cancelled": 0}
        for v in views:
            counts[v["status"]] = counts.get(v["status"], 0) + 1
        n = len(views)
        good = counts["ok"] + counts["uptodate"]
        if counts["failed"] > 0 and good > 0:
            title, icon, col = "Completed with failures", "✖", C_ERR
            headline = "%d of %d job(s) failed — select a job below to see what went wrong." % (counts["failed"], n)
        elif counts["failed"] > 0:
            title, icon, col = "Batch failed", "✖", C_ERR
            headline = "No job finished successfully — select a job below to see what went wrong."
        elif counts["cancelled"] > 0 and good > 0:
            title, icon, col = "Completed — some jobs cancelled", "■", C_WARN
            headline = "%d job(s) were cancelled before finishing; run them again to complete the backup." % counts["cancelled"]
        elif counts["cancelled"] > 0:
            title, icon, col = "Batch cancelled", "■", C_WARN
            headline = "All jobs were cancelled before finishing; nothing was verified."
        else:
            title, icon, col = "Batch complete", "✔", C_OK
            if all(v["status"] == "uptodate" for v in views):
                headline = "All %d job(s) were already up to date — nothing needed copying." % n
            else:
                headline = "All %d job(s) finished and passed verification." % n
        copied_f = 0
        copied_b = 0.0
        copy_time = 0.0
        last_finish = self.started_at
        for r in self.runtimes:
            res = r["result"] or {}
            copied_f += int(res.get("copied_files") or 0)
            copied_b += float(res.get("copied_bytes") or 0)
            if float(res.get("copy_time") or 0) > 0:
                copy_time += float(res.get("copy_time") or 0)
            if r["finished_at"]:
                last_finish = max(last_finish, r["finished_at"])
        wall = max(0.0, last_finish - self.started_at)
        avg = (copied_b / copy_time) if copy_time > 0 else 0.0
        return {"counts": counts, "title": title, "icon": icon, "col": col, "headline": headline,
                "copied_files": copied_f, "copied_bytes": copied_b, "wall": wall, "avg_speed": avg, "n": n}

    def _done_summary_rows(self, summary, cw):
        c = summary["counts"]
        col = summary["col"]
        row1 = [(summary["icon"] + "  ", col + BOLD), (summary["title"], col + BOLD)]
        counts = [
            [("    ✔ ", C_OK), ("Complete %d" % c["ok"], C_OK + BOLD)],
            [("   ≡ ", C_ACCENT), ("Up to date %d" % c["uptodate"], C_ACCENT + BOLD)],
            [("   ✖ ", C_ERR), ("Failed %d" % c["failed"], C_ERR + BOLD)],
            [("   ■ ", C_WARN), ("Cancelled %d" % c["cancelled"], C_WARN + BOLD)],
        ]
        used = sum(len(t) for t, _ in row1)
        for chunk in counts:
            clen = sum(len(t) for t, _ in chunk)
            if used + clen <= cw:
                row1 += chunk
                used += clen
        row2 = [("   " + summary["headline"], C_TEXT if col == C_OK else col)]
        row3 = [(" Total copied ", C_MUTED), ("%s file(s), %s" % (fmt_count(summary["copied_files"]), human_size(summary["copied_bytes"])), C_TEXT + BOLD)]
        used = sum(len(t) for t, _ in row3)
        tail = [
            [("   ·   wall time ", C_MUTED), (human_time(summary["wall"]), C_TEXT)],
            [("   ·   avg transfer speed ", C_MUTED), (human_speed(summary["avg_speed"]), C_ACCENT + BOLD)],
        ]
        if used + len(human_time(summary["wall"])) + 40 > cw:
            tail[0] = [(" · wall ", C_MUTED), (human_time(summary["wall"]), C_TEXT)]
            tail[1] = [(" · avg ", C_MUTED), (human_speed(summary["avg_speed"]), C_ACCENT + BOLD)]
        for chunk in tail:
            clen = sum(len(t) for t, _ in chunk)
            if used + clen <= cw:
                row3 += chunk
                used += clen
        return [row1, row2, row3]

    def _done_footer(self, w):
        variants = [
            [("↑↓", "select"), ("E", "open folder"), ("L", "logs"), ("R", "run again"), ("N", "new batch"), ("?", "help"), ("Q", "quit")],
            [("↑↓", "select"), ("E", "open"), ("L", "logs"), ("R", "rerun"), ("N", "new"), ("Q", "quit")],
            [("E", "open"), ("L", "logs"), ("R", "rerun"), ("N", "new"), ("Q", "quit")],
            [("R", "rerun"), ("N", "new"), ("Q", "quit")],
        ]
        return row_render(pick_hint(variants, w), w)

    def draw_done(self, w, h):
        full_w = w
        if not self.runtimes:
            return [blank_row(full_w)]
        pad, w = layout_column(w)
        now = time.time()
        views = [self._view(r, now) for r in self.runtimes]
        n = len(self.runtimes)
        self.selected = max(0, min(self.selected, n - 1))
        sel_r = self.runtimes[self.selected]
        sel_res = sel_r["result"] or {}
        cw = w - 6
        summary = self._done_summary(views, now)
        summary_rows = self._done_summary_rows(summary, cw)
        detail_rows = self._finished_detail_rows(sel_r, sel_res, cw)
        problem_lines = self._problem_plain_lines(sel_r)
        problem_rows = []
        for ln in problem_lines:
            for wl in wrap_text(ln, cw - 6):
                problem_rows.append([(" ! " + wl, C_ERR)])
        footer_rendered = footer_stack(w, h, self._done_footer(w))
        header = screen_header(w, h, "Batch report", self.engine_label())

        def jobs_space_for(srows, drows):
            fixed = len(header) + (len(srows) + 2) + (len(drows) + 2) + len(footer_rendered)
            return h - fixed

        jobs_space = jobs_space_for(summary_rows, detail_rows)
        if jobs_space < 3 and len(summary_rows) > 2:
            summary_rows = summary_rows[:2]
            jobs_space = jobs_space_for(summary_rows, detail_rows)
        if jobs_space < 3 and len(summary_rows) > 1:
            summary_rows = summary_rows[:1]
            jobs_space = jobs_space_for(summary_rows, detail_rows)
        if jobs_space < 3:
            allowed = h - len(header) - (len(summary_rows) + 2) - 3 - len(footer_rendered) - 2
            if allowed < 1:
                allowed = 1
            detail_rows = detail_rows[:allowed]
            jobs_space = jobs_space_for(summary_rows, detail_rows)
            if jobs_space < 3 and len(summary_rows) > 1:
                summary_rows = summary_rows[:1]
                jobs_space = jobs_space_for(summary_rows, detail_rows)
        jobs_content = max(1, min(n, jobs_space - 2))
        jobs_panel_h = jobs_content + 2
        leftover = h - len(header) - (len(summary_rows) + 2) - jobs_panel_h - (len(detail_rows) + 2) - len(footer_rendered)

        rows = list(header)
        rows += framed_panel("Summary", summary_rows, w, border_color=C_BORDER,
                             title_color=C_TEXT + BOLD, badge=time.strftime("%H:%M:%S"),
                             badge_color=BG_PILL + C_MUTED + BOLD)

        # ---- results list ----
        j_start = self._window_start(n, jobs_content, self.selected)
        j_end = min(n, j_start + jobs_content)
        job_rows = [self._job_row(self.runtimes[i], views[i], cw, i == self.selected) for i in range(j_start, j_end)]
        if n > jobs_content:
            j_badge = "%d–%d of %d" % (j_start + 1, j_end, n)
        else:
            j_badge = "%d job%s" % (n, "" if n == 1 else "s")
        rows += framed_panel("Jobs", job_rows, w, border_color=C_BORDER, title_color=C_TEXT + BOLD,
                             badge=j_badge, badge_color=BG_PILL + C_MUTED + BOLD)

        # ---- selected job detail ----
        st_col = STATUS_COLORS.get(views[self.selected]["status"], C_DIM)
        rows += framed_panel("Job %d" % (self.selected + 1), detail_rows, w, border_color=C_BORDER,
                             title_color=C_TEXT + BOLD,
                             badge=STATUS_TITLES.get(views[self.selected]["status"], "JOB"),
                             badge_color=BG_PILL + st_col + BOLD)

        # ---- problems (priority) or activity for the selected job ----
        if leftover >= 3 and problem_rows:
            take = min(len(problem_rows), leftover - 2)
            if take > 0:
                rows += framed_panel("Needs attention", problem_rows[:take], w,
                                     border_color=C_ERR, title_color=C_ERR + BOLD,
                                     badge="job %d" % (self.selected + 1),
                                     badge_color=BG_PILL + C_ERR + BOLD)
        elif leftover >= 4:
            take = leftover - 2
            evs = sel_r["events"][-take:]
            ev_rows = [self._event_row(ev) for ev in evs]
            while len(ev_rows) < take:
                ev_rows.append([(" ", "")])
            rows += framed_panel("Job %d activity" % (self.selected + 1), ev_rows, w, border_color=C_BORDER,
                                 title_color=C_MUTED)

        body_room = h - len(footer_rendered)
        if len(rows) > body_room:
            rows = rows[:body_room]
        while len(rows) < body_room:
            rows.append(blank_row(w))
        rows += footer_rendered
        return [place_row(r, full_w, pad) for r in rows]


# ============================================================================
#  Entry point
# ============================================================================

GUIDE_CONTENT = [
    ("h", "Quick start"),
    ("p", "VELOX copies and verifies files in parallel. Every job runs in its own thread with its own progress, speed, ETA and log."),
    ("p", "A complete Persian tutorial sits next to velox.py: run 'python velox.py --guide' to print its exact path."),
    ("kv", "1", "Type or paste a Source (folder or single file) and press Enter."),
    ("kv", "2", "Type the Destination folder and press Enter to add the job to the queue."),
    ("kv", "3", "Repeat for as many jobs as you need; each job can use its own Mirror, SHA-256, Threads and Folder options."),
    ("kv", "4", "Press Enter on the empty Source (or move to 'Start all' and press Enter). All queued jobs run at the same time."),
    ("h", "Paths & destinations"),
    ("kv", "Folder OFF", "Default: Destination is the exact target folder (created if missing) and receives only the contents of the source folder — no extra folder level is added."),
    ("kv", "Folder ON", "Destination is the parent folder: the source folder itself is placed inside it, so Destination\\FolderName is created and holds the copy. Use this when you want the whole folder copied as a folder."),
    ("kv", "File", "For a single file, enter a destination folder (the file keeps its name) or a full file path with the same file name. The Folder option only applies to folder sources."),
    ("kv", "Preview", "When both paths are valid, a '→' line under the fields shows the result: 'Contents of NAME → path' with Folder OFF, or 'Folder NAME → Destination\\NAME' with Folder ON."),
    ("kv", "Editing", "Source/Destination accept normal typing, Home/End, Delete, Backspace, Ctrl+U (clear) and Ctrl+V (paste)."),
    ("kv", "Tab", "Completes the path from disk. Spaces in paths are fine — no quotes are needed in these fields."),
    ("kv", "Rules", "Drive roots cannot be sources. A destination inside the source, a source inside the destination, a Folder ON destination that resolves to the source itself, or overlapping queued jobs are rejected."),
    ("h", "Job options"),
    ("kv", "Mirror OFF", "Default and safe: files are added or updated in the destination; nothing there is ever deleted."),
    ("kv", "Mirror ON", "Exact mirror: files and folders in the destination that do not exist in the source are deleted."),
    ("kv", "SHA-256 ON", "Default: after copying, every file is hashed on both sides and compared byte for byte."),
    ("kv", "SHA-256 OFF", "Faster: only the file tree is re-scanned (names, sizes, timestamps). Same-size, same-time edits may be missed."),
    ("kv", "Threads", "Workers per job (1–64). More workers can speed up many small files. Each job keeps its own value."),
    ("p", "Options apply to jobs added next (Mirror, SHA-256, Threads and Folder); you can also change them on any queued job."),
    ("h", "Queue"),
    ("kv", "Add", "Enter on Destination adds the typed pair with the current options."),
    ("kv", "Edit row", "Focus a queued job: Left/Right or M toggles Mirror, F toggles Folder (FLAT / NEST), D toggles SHA-256, + / - changes threads."),
    ("kv", "Remove", "Delete, Backspace or X removes the focused queued job."),
    ("kv", "Start", "Enter on the empty Source or Destination, Enter or S on a queued row, Enter on 'Start all', or S from any option row starts the whole queue."),
    ("p", "There is no fixed job limit; the queue scrolls. If only one field is filled, starting stops with an error instead of guessing."),
    ("h", "While jobs run"),
    ("kv", "Overview", "Combined bar, total sent / left, files, combined speed, elapsed time, ETA and counts per status."),
    ("kv", "Jobs", "One row per job: state, mode, route, mini bar, percent, bytes, ETA or result. Up/Down selects a job."),
    ("kv", "Detail", "The selected job's full bar, sent / left, files, speed, elapsed, ETA, source → target, current file and verification state."),
    ("kv", "Activity", "Timestamped events for the selected job: scan, copy, verify, SHA-256, warnings and errors."),
    ("kv", "Cancel job", "X or Delete asks to cancel only the selected job; Y or Enter confirms."),
    ("kv", "Cancel all", "Esc, Ctrl+C or Q asks to cancel every running job; Y or Enter confirms."),
    ("kv", "Help", "F1 or ? opens this guide. Jobs keep running while it is open; Esc returns."),
    ("p", "Cancelling stops the engine quickly. Files already copied stay in place; run the batch again to finish incrementally."),
    ("h", "Results & verification"),
    ("kv", "Complete", "Tree verification found nothing left to copy, and SHA-256 matched every file when deep verify was on."),
    ("kv", "Up to date", "Nothing needed copying; existing files were checked."),
    ("kv", "Failed", "Copy, tree verification or SHA-256 reported a problem. The error and first differing files are listed."),
    ("kv", "Cancelled", "Stopped by you before finishing; no verification is claimed."),
    ("kv", "E / L", "Open the selected job's destination folder or its log folder."),
    ("kv", "R", "Run the same batch again with the same jobs and options (incremental resume)."),
    ("kv", "N / Q", "Start a fresh batch / quit."),
    ("p", "What is verified: (1) a scan before copying, (2) a dry re-scan after copying that must need zero copies, (3) with SHA-256 on, a full hash comparison of both sides. A file/folder name conflict in the destination stops the job with a clear error."),
    ("h", "Command line"),
    ("kv", "Usage", "python velox.py [SOURCE DESTINATION] [options]"),
    ("kv", "--mirror", "Start with Mirror ON (default OFF)."),
    ("kv", "--deep / --no-deep", "Turn SHA-256 deep verification on (default) or off."),
    ("kv", "--threads N", "Set workers per job (1–64)."),
    ("kv", "--folder / --no-folder", "Copy the whole source folder inside Destination (ON) or only its contents (OFF, default)."),
    ("kv", "-V / -h", "Show version / command-line summary."),
    ("p", "If both SOURCE and DESTINATION are given, the job is pre-filled and ready to add or start."),
    ("h", "Logs, history & troubleshooting"),
    ("kv", "Logs", "Every job keeps its engine logs in a unique folder under %LOCALAPPDATA%\\Velox\\logs (Windows) or ~/.local/state/velox/logs (Linux/macOS)."),
    ("kv", "History", "Finished jobs are recorded in history.json next to the logs folder."),
    ("kv", "No space", "A job stops before copying when free space on the destination drive is less than the planned bytes."),
    ("kv", "Conflicts", "If a file exists where the source has a folder (or vice versa), rename or remove the conflicting item, then rerun."),
    ("kv", "Small window", "64 x 16 is the minimum size; enlarge the terminal for more queue rows and activity lines."),
    ("kv", "Long paths", "Windows long paths are handled by robocopy; Unicode names are preserved."),
    ("h", "Keyboard reference"),
    ("kv", "Form", "Up/Down move · Tab complete/next · Shift+Tab back · Left/Right/Space toggle · Enter next/add · Enter on empty Source starts the queue · Del/X remove queued job · S start · M Mirror · D SHA-256 · F Folder · +/- threads · Esc clear/back/quit · Ctrl+C quit · F1 help"),
    ("kv", "Running", "Up/Down/Tab select · Home/End first/last · X/Delete cancel selected · Esc/Ctrl+C/Q cancel all · Y confirm · F1/? help"),
    ("kv", "Results", "Up/Down select · E open destination · L open logs · R run batch again · N new batch · Q/Esc quit · F1/? help"),
    ("kv", "Help", "Up/Down scroll · PgUp/PgDn page · Home/End top/bottom · Esc, ? or F1 close"),
]


def build_guide_lines(content, width):
    """Turn GUIDE_CONTENT into styled, wrapped rows for the given content width."""
    key_w = 18
    out = []
    for item in content:
        kind = item[0]
        if kind == "h":
            if out:
                out.append([("", "")])
            out.append([("  ▸ ", C_ACCENT), (item[1], C_TEXT + BOLD)])
        elif kind == "p":
            for ln in wrap_text(item[1], max(12, width - 4)):
                out.append([("    " + ln, C_MUTED)])
        elif kind == "kv":
            key, desc = item[1], item[2]
            first_col = 2 + key_w
            room = max(10, width - first_col)
            parts = wrap_text(desc, room)
            for i, ln in enumerate(parts):
                if i == 0:
                    out.append([("  " + key.ljust(key_w), C_ACCENT), (ln, C_MUTED)])
                else:
                    out.append([(" " * first_col, ""), (ln, C_MUTED)])
    return out


HELP_TEXT = """VELOX - Fast, Exact, Verified multi-job backup TUI

Usage:
  velox.py [SOURCE DESTINATION] [options]

Options:
  --mirror          Mirror mode: delete items in destination that are not in source
  --no-mirror       Turn Mirror off (default)
  --deep            Enable SHA-256 deep verification (default: on)
  --no-deep         Skip SHA-256 deep verification (quick tree verify only)
  --threads N       Parallel workers per job (default: auto, 1-64)
  --folder          Copy the whole source folder itself INSIDE Destination (Destination\\FolderName)
  --no-folder       Copy only the contents of the source folder into Destination (default)
  --guide           Print the path of the full Persian tutorial (آموزش_VELOX.md)
  -h, --help        Show this help
  -V, --version     Show version

Full guide:
  Inside VELOX press F1 (or ? outside text fields) for the complete built-in manual.
  A detailed Persian tutorial sits next to velox.py in the file: آموزش_VELOX.md

Queue workflow:
  Enter on Destination adds the current Source -> Destination pair to the queue.
  Repeat to queue as many different jobs as you like. "Start all" runs all of them
  simultaneously, each with its own progress bar, sent/left size, speed, elapsed
  time, ETA, files, current item and activity log.
  The Folder option decides where a folder source lands:
    OFF (default)   Destination is the exact target folder and receives only the
                    contents of the source folder (no extra folder level).
    ON              Destination is the parent folder; the source folder itself is
                    copied inside it, so Destination\\FolderName is created.
  For a single file, give a folder (or a full file path with the same file name).
  Jobs with overlapping sources/destinations are rejected, so parallel jobs can
  never read what another job is writing or write over each other.

Interactive keys (form / queue):
  Up/Down           Move between fields, options, queued jobs and Start all
  Tab               Complete a path (on Source/Destination) / move focus
  Left/Right/Space  Toggle options, adjust threads (on a queued job: mirror)
  Ctrl+V            Paste clipboard        Ctrl+U  Clear field
  Enter             Next field; on Destination = add job; on queue/Start all = start all
  Delete / X        Remove the focused queued job
  D / M / F         Toggle SHA-256 / Mirror / Folder (outside text fields or on a queued row)
  + / -             On Threads row or a queued job: adjust worker count
  S                 Start the whole queue         Esc  Clear field / back / quit
  F1  (?)           Open the full guide           Ctrl+C  Quit

Interactive keys (running):
  Up/Down, Tab      Select a job (its detail, activity and ETA are shown below)
  X / Delete        Ask to cancel the selected job (Y confirms)
  Esc / Ctrl+C / Q  Ask to cancel ALL running jobs (Y confirms)
  F1 / ?            Open the full guide

Interactive keys (results):
  Up/Down           Select a job to inspect its details / errors / logs
  R                 Run the same batch again      N  New batch
  E                 Open selected destination      L  Open selected logs folder
  Q / Esc           Quit                          F1 / ?  Open the full guide

Engines:
  Windows           robocopy (multi-thread /MT, long-path safe, Unicode logs)
  Linux / macOS     rsync when installed, otherwise built-in native parallel engine
  Verification      tree re-scan after every job + optional SHA-256 of every file
                    on both sides; logs and history are kept under the user profile
"""


def guide_path() -> Path:
    """Path of the full Persian tutorial shipped next to velox.py."""
    try:
        here = Path(__file__).resolve().parent
    except Exception:
        here = Path.cwd()
    return here / "آموزش_VELOX.md"


def parse_args(argv):
    opts = {"source": "", "dest": "", "mirror": None, "deep": None, "threads": None, "folder": None}
    positional = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(HELP_TEXT)
            raise SystemExit(0)
        if a in ("-V", "--version"):
            print("VELOX %s" % VERSION)
            raise SystemExit(0)
        if a in ("--guide", "--tutorial"):
            gp = guide_path()
            if gp.is_file():
                print(gp)
            else:
                print("velox: tutorial file not found next to velox.py (expected: %s)" % gp)
                raise SystemExit(1)
            raise SystemExit(0)
        if a == "--mirror":
            opts["mirror"] = True
        elif a == "--no-mirror":
            opts["mirror"] = False
        elif a == "--deep":
            opts["deep"] = True
        elif a == "--no-deep":
            opts["deep"] = False
        elif a == "--folder":
            opts["folder"] = True
        elif a == "--no-folder":
            opts["folder"] = False
        elif a == "--threads":
            i += 1
            if i >= len(argv):
                raise SystemExit("velox: --threads needs a number")
            try:
                opts["threads"] = max(1, min(64, int(argv[i])))
            except ValueError:
                raise SystemExit("velox: --threads expects an integer")
        elif a == "--":
            positional.extend(argv[i + 1:])
            break
        elif a.startswith("-") and not positional and len(a) > 1 and not os.path.exists(a):
            raise SystemExit("velox: unknown option %s (try --help)" % a)
        else:
            positional.append(a)
        i += 1
    if len(positional) > 2:
        raise SystemExit("velox: too many arguments (try --help)")
    if len(positional) >= 1:
        opts["source"] = positional[0]
    if len(positional) >= 2:
        opts["dest"] = positional[1]
    return opts


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    cli = parse_args(argv)
    app = App()
    if cli["source"]:
        app.set_field(0, cli["source"])
    if cli["dest"]:
        app.set_field(1, cli["dest"])
    if cli["mirror"] is not None:
        app.opts["mirror"] = cli["mirror"]
    if cli["deep"] is not None:
        app.opts["deep"] = cli["deep"]
    if cli["threads"] is not None:
        app.opts["threads"] = cli["threads"]
    if cli["folder"] is not None:
        app.opts["include_folder"] = cli["folder"]
    if cli["source"] and cli["dest"]:
        app.focus = app.start_index()
    elif cli["source"]:
        app.focus = FOCUS_DST
    try:
        app.run()
    except KeyboardInterrupt:
        try:
            app.term.leave()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

