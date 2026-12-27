#!/usr/bin/env python3
"""Stream CPU and GPU telemetry for this machine and remote SSH hosts as JSON lines.

Emits one JSON object per line matching Stats' Kit `FleetLine` schema:
  {"at": <epoch_ms>, "hosts": [{"label": ..., "local": ..., "state": ..., ...}]}

Hosts can be passed as positional arguments (`label=ssh_target` or `ssh_target`) or read
from stdin (`--hosts-stdin`) / a file (`--hosts-file`), one host per line (`label ssh ...`
or `label=ssh` or `host`; blank lines and `#` comments ignored).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import selectors
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SILENT_EXTRA_SECONDS = 20.0
RETRY_SECONDS = 3.0
ONCE_TIMEOUT_SECONDS = 15.0
# macOS sockaddr_un.sun_path is 104 bytes (103 usable) and OpenSSH appends 17 bytes
# (".XXXXXXXXXXXXXXXX") when binding a mux listener, capping ControlPath at 86 bytes.
UNIX_SOCKET_MAX = 86

DETAIL_PY = r'''
import glob, os, subprocess, sys, time

interval = float(sys.argv[1])
every = max(1, round(5.0 / interval))
linux = os.path.exists("/proc/stat")

def emit(lines):
    try:
        sys.stdout.write("\n".join(lines) + "\n---\n")
        sys.stdout.flush()
    except BrokenPipeError:
        sys.exit(0)

def one_line(text, default=""):
    cleaned = (text or "").replace("\n", " ").replace("\r", " ").strip()
    return cleaned or default

if linux:
    hz = os.sysconf("SC_CLK_TCK")
    try:
        with open("/proc/cpuinfo") as f:
            model = one_line(next((l.split(":", 1)[1] for l in f if l.startswith("model name")), ""))
    except OSError:
        model = ""
    clusters = None

    def ticks():
        cores = []
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("cpu") and len(line) > 3 and line[3].isdigit():
                    v = [int(x) for x in line.split()[1:9]] + [0] * 8
                    cores.append((v[0] + v[1], v[2] + v[5] + v[6] + v[7], v[3] + v[4]))
        return cores

    def diff(a, b):
        return [max(0, y - x) for x, y in zip(a, b)]

    seen, seen_at = {}, 0.0
    def busiest():
        global seen, seen_at
        now, at = {}, time.monotonic()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/" + pid + "/stat") as f:
                    s = f.read()
            except OSError:
                continue
            rparen = s.rfind(")")
            lparen = s.find("(")
            if lparen == -1 or rparen == -1:
                continue
            fields = s[rparen + 2:].split()
            if len(fields) < 13:
                continue
            name = one_line(s[lparen + 1:rparen])
            now[pid] = (int(fields[11]) + int(fields[12]), name)
        span = (at - seen_at) * hz
        rows = (
            [
                (100.0 * (t - seen[pid][0]) / span, int(pid), name)
                for pid, (t, name) in now.items()
                if pid in seen and t >= seen[pid][0]
            ]
            if span > 0
            else []
        )
        seen, seen_at = now, at
        return sorted(rows, reverse=True)[:8]

    gpu_card, gpu_kind, gpu_name = None, None, ""
    for card in sorted(glob.glob("/sys/class/drm/card[0-9]*")):
        if "-" in os.path.basename(card):
            continue
        candidates = (
            ("busy", card + "/device/gpu_busy_percent"),
            ("rc6", card + "/gt/gt0/rc6_residency_ms"),
            ("rc6", card + "/power/rc6_residency_ms"),
        )
        found = [(kind, path) for kind, path in candidates if os.access(path, os.R_OK)]
        if found:
            gpu_kind, gpu_card = found[0]
            event = {}
            try:
                with open(card + "/device/uevent") as f:
                    for l in f:
                        if "=" in l:
                            k, v = l.strip().split("=", 1)
                            event[k] = v
            except OSError:
                pass
            name = ""
            slot = event.get("PCI_SLOT_NAME", "").strip()
            if slot:
                try:
                    res = subprocess.run(["lspci", "-s", slot], capture_output=True, text=True)
                    first = res.stdout.splitlines()[0] if res.returncode == 0 and res.stdout else ""
                    if ": " in first:
                        name = first.split(": ", 1)[1].split(" (rev")[0]
                except OSError:
                    pass
            gpu_name = one_line(name, one_line(event.get("DRIVER"), "GPU"))
            break

    idle_seen = None
    def gpu():
        global idle_seen
        if gpu_card is None:
            return None
        try:
            with open(gpu_card) as f:
                v = int(f.read().strip())
        except (OSError, ValueError):
            return None
        if gpu_kind == "busy":
            return [max(0, min(100, v)), None, None, None, None, gpu_name]
        at = time.monotonic()
        before_idle, idle_seen = idle_seen, (v, at)
        if before_idle is None or at <= before_idle[1] or v < before_idle[0]:
            return None
        idle = 100.0 * (v - before_idle[0]) / ((at - before_idle[1]) * 1000.0)
        return [round(max(0.0, min(100.0, 100.0 - idle))), None, None, None, None, gpu_name]
else:
    import ctypes
    lib = ctypes.CDLL("/usr/lib/libSystem.dylib")
    lib.mach_host_self.restype = ctypes.c_uint
    lib.host_processor_info.argtypes = [
        ctypes.c_uint,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_int)),
        ctypes.POINTER(ctypes.c_uint),
    ]
    lib.host_processor_info.restype = ctypes.c_int
    lib.vm_deallocate.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
    lib.vm_deallocate.restype = ctypes.c_int
    host = lib.mach_host_self()
    task = ctypes.c_uint.in_dll(lib, "mach_task_self_").value

    def sysctl(name):
        try:
            return subprocess.run(["sysctl", "-n", name], capture_output=True, text=True).stdout.strip()
        except OSError:
            return ""

    model = one_line(sysctl("machdep.cpu.brand_string"))
    p, e = sysctl("hw.perflevel0.logicalcpu"), sysctl("hw.perflevel1.logicalcpu")
    clusters = (int(e), int(p)) if p.isdigit() and e.isdigit() else None

    def ticks():
        n, info, size = ctypes.c_uint(), ctypes.POINTER(ctypes.c_int)(), ctypes.c_uint()
        if lib.host_processor_info(host, 2, ctypes.byref(n), ctypes.byref(info), ctypes.byref(size)) != 0:
            return []
        u = [info[i] & 0xFFFFFFFF for i in range(n.value * 4)]
        lib.vm_deallocate(task, ctypes.cast(info, ctypes.c_void_p), size.value * 4)
        return [(u[4 * c] + u[4 * c + 3], u[4 * c + 1], u[4 * c + 2]) for c in range(n.value)]

    def diff(a, b):
        return [(y - x) % 2**32 for x, y in zip(a, b)]

    def busiest():
        try:
            out = subprocess.run(
                ["ps", "-Ac", "-o", "pid=,pcpu=,comm=", "-r"],
                capture_output=True,
                text=True,
                env=dict(os.environ, LC_ALL="C"),
            ).stdout
        except OSError:
            return []
        rows = []
        for line in out.splitlines()[:8]:
            pid, cpu, name = (line.split(None, 2) + ["", "", ""])[:3]
            if not pid.isdigit():
                continue
            try:
                pct_cpu = float(cpu.replace(",", "."))
            except ValueError:
                continue
            rows.append((pct_cpu, int(pid), one_line(name)))
        return rows

    io = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    V, U = ctypes.c_void_p, ctypes.c_uint
    io.IOServiceMatching.restype, io.IOServiceMatching.argtypes = V, [ctypes.c_char_p]
    io.IOServiceGetMatchingServices.argtypes = [U, V, ctypes.POINTER(U)]
    io.IOIteratorNext.restype, io.IOIteratorNext.argtypes = U, [U]
    io.IOObjectRelease.argtypes = [U]
    io.IORegistryEntryCreateCFProperty.restype, io.IORegistryEntryCreateCFProperty.argtypes = V, [U, V, V, U]
    cf.CFStringCreateWithCString.restype, cf.CFStringCreateWithCString.argtypes = V, [V, ctypes.c_char_p, U]
    cf.CFDictionaryGetValue.restype, cf.CFDictionaryGetValue.argtypes = V, [V, V]
    cf.CFNumberGetValue.restype, cf.CFNumberGetValue.argtypes = ctypes.c_bool, [V, ctypes.c_long, V]
    cf.CFGetTypeID.restype, cf.CFGetTypeID.argtypes = ctypes.c_ulong, [V]
    cf.CFNumberGetTypeID.restype = cf.CFStringGetTypeID.restype = ctypes.c_ulong
    cf.CFStringGetCString.restype, cf.CFStringGetCString.argtypes = ctypes.c_bool, [V, ctypes.c_char_p, ctypes.c_long, U]
    cf.CFRelease.restype, cf.CFRelease.argtypes = None, [V]
    UTF8 = 0x08000100
    STATS, DEVICE, DEVICE_ALT, RENDERER, TILER, MEMORY, MODEL, CORES = [
        cf.CFStringCreateWithCString(None, k.encode(), UTF8)
        for k in (
            "PerformanceStatistics",
            "Device Utilization %",
            "GPU Activity(%)",
            "Renderer Utilization %",
            "Tiler Utilization %",
            "In use system memory",
            "model",
            "gpu-core-count",
        )
    ]

    def number(ref):
        out = ctypes.c_int64()
        ok = ref and cf.CFGetTypeID(ref) == cf.CFNumberGetTypeID() and cf.CFNumberGetValue(ref, 4, ctypes.byref(out))
        return out.value if ok else None

    def text(ref):
        out = ctypes.create_string_buffer(256)
        ok = ref and cf.CFGetTypeID(ref) == cf.CFStringGetTypeID() and cf.CFStringGetCString(ref, out, 256, UTF8)
        return one_line(out.value.decode("utf-8", "replace")) if ok else None

    def held(service, key, read):
        ref = io.IORegistryEntryCreateCFProperty(service, key, None, 0)
        try:
            return read(ref)
        finally:
            if ref:
                cf.CFRelease(ref)

    accelerators, found = [], U()
    if io.IOServiceGetMatchingServices(0, io.IOServiceMatching(b"IOAccelerator"), ctypes.byref(found)) == 0:
        try:
            while True:
                service = io.IOIteratorNext(found)
                if not service:
                    break
                accelerators.append(service)
        finally:
            io.IOObjectRelease(found)

    def clamp_pct(v):
        return None if v is None else max(0, min(100, v))

    def gpu():
        for service in accelerators:
            def read_stats(d):
                if not d:
                    return None
                dev = number(cf.CFDictionaryGetValue(d, DEVICE))
                if dev is None:
                    dev = number(cf.CFDictionaryGetValue(d, DEVICE_ALT))
                ren = number(cf.CFDictionaryGetValue(d, RENDERER))
                til = number(cf.CFDictionaryGetValue(d, TILER))
                mem = number(cf.CFDictionaryGetValue(d, MEMORY))
                return [clamp_pct(dev), clamp_pct(ren), clamp_pct(til), mem]
            shares = held(service, STATS, read_stats)
            if shares and shares[0] is not None:
                return shares + [held(service, CORES, number), held(service, MODEL, text) or "GPU"]
        return None

def pct(d):
    total = sum(d)
    if total <= 0:
        return [0.0, 0.0, 100.0]
    return [100.0 * v / total for v in d]

before = ticks()
gpu()
if linux:
    busiest()
time.sleep(min(interval, 0.5))
k = 0
while True:
    now = ticks()
    if len(now) == len(before) and now:
        deltas = [diff(a, b) for a, b in zip(before, now)]
        per = [pct(d) for d in deltas]
        whole = pct([sum(d[i] for d in deltas) for i in range(3)])
        lines = ["cores %d" % len(now), "model " + model]
        if clusters:
            lines.append("clusters %d %d" % clusters)
        lines.append("load %.2f %.2f %.2f" % os.getloadavg())
        lines.append("cpu %.1f %.1f %.1f" % tuple(whole))
        lines.append("core " + " ".join("%.1f" % (c[0] + c[1]) for c in per))
        g = gpu()
        if g:
            lines.append("gpu " + " ".join("-" if v is None else str(v) for v in g))
        if k % every == 0:
            lines += ["proc %d %.1f %s" % (pid, cpu, name) for cpu, pid, name in busiest()]
        emit(lines)
        k += 1
    before = now
    time.sleep(interval)
'''

_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")
_PROC_RE = re.compile(r"^proc (\d+) (\S+) (.*)$")
_CLUSTERS_RE = re.compile(r"^(\d+) (\d+)$")
_GPU_RE = re.compile(r"^(\S+) (\S+) (\S+) (\S+) (\S+) (.+)$")


def _safe_token(value: str) -> bool:
    if not value or value.startswith("-"):
        return False
    return not any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in value)


def parse_host_spec(line: str) -> Optional[Tuple[str, str]]:
    """Parse one host specification into `(label, ssh_target)`.

    Accepts:
      - `label=ssh_target`
      - `label ssh_target [extra fields...]`
      - `ssh_target` (label equals ssh_target)

    Rejects labels or targets starting with `-` or containing whitespace/control characters.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if "=" in stripped:
        head, tail = stripped.split("=", 1)
        if not any(c.isspace() for c in head):
            label, target = head.strip(), tail.strip()
            if _safe_token(label) and _safe_token(target):
                return (label, target)
            return None
    parts = stripped.split()
    label = parts[0]
    target = parts[0] if len(parts) == 1 else parts[1]
    if _safe_token(label) and _safe_token(target):
        return (label, target)
    return None


def parse_host_specs(lines: Iterable[str]) -> List[Tuple[str, str]]:
    hosts: List[Tuple[str, str]] = []
    seen = set()
    for line in lines:
        spec = parse_host_spec(line)
        if spec is None or spec[0] in seen:
            continue
        seen.add(spec[0])
        hosts.append(spec)
    return hosts


def split_blocks(buf: bytes) -> Tuple[List[bytes], bytes]:
    """Split a raw byte stream on line-aligned `---` block terminators."""
    while buf.startswith(b"---\n"):
        buf = buf[4:]
    delim = b"\n---\n"
    if delim not in buf:
        return [], buf
    parts = buf.split(delim)
    rest = parts.pop()
    return parts, rest


def _three_floats(text: Optional[str]) -> Optional[List[float]]:
    if not text:
        return None
    parts = text.strip().split()
    if len(parts) != 3:
        return None
    try:
        vals = [float(x) for x in parts]
    except ValueError:
        return None
    return vals if all(math.isfinite(v) for v in vals) else None


def _known_number(text: str) -> Optional[float]:
    if not _NUM_RE.match(text):
        return None
    return float(text)


def _known_int(text: str) -> Optional[int]:
    if not text.isdigit():
        return None
    return int(text)


def gpu_of(text: Optional[str]) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    match = _GPU_RE.match(text.strip())
    if not match:
        return None
    device_s, renderer_s, tiler_s, memory_s, cores_s, model = match.groups()
    busy = _known_number(device_s)
    if busy is None:
        return None
    return {
        "model": model,
        "cores": _known_int(cores_s),
        "device": busy,
        "renderer": _known_number(renderer_s),
        "tiler": _known_number(tiler_s),
        "memory": _known_number(memory_s),
    }


def detail_of(block: str, previous: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    fields: Dict[str, str] = {}
    top: List[Dict[str, Any]] = []
    for raw_line in block.strip().splitlines():
        proc = _PROC_RE.match(raw_line)
        if proc:
            pid_s, cpu_s, name = proc.groups()
            try:
                cpu_val = float(cpu_s)
            except ValueError:
                continue
            if math.isfinite(cpu_val):
                top.append({"pid": int(pid_s), "cpu": cpu_val, "name": name})
            continue
        space = raw_line.find(" ")
        if space == -1:
            fields[raw_line] = ""
        else:
            fields[raw_line[:space]] = raw_line[space + 1 :]

    try:
        cores = int(fields.get("cores", ""))
    except ValueError:
        return None
    loads = _three_floats(fields.get("load"))
    cpu = _three_floats(fields.get("cpu"))
    if cores <= 0 or loads is None or cpu is None:
        return None

    clusters = None
    cluster_match = _CLUSTERS_RE.match(fields.get("clusters", ""))
    if cluster_match:
        clusters = {
            "efficiency": int(cluster_match.group(1)),
            "performance": int(cluster_match.group(2)),
        }

    per_core: List[float] = []
    core_text = fields.get("core", "").strip()
    if core_text:
        for tok in core_text.split():
            try:
                v = float(tok)
            except ValueError:
                continue
            if math.isfinite(v):
                per_core.append(v)

    if not top and isinstance(previous, dict) and "top" in previous:
        top = previous["top"]

    model = fields.get("model", "").strip() or None
    return {
        "cores": cores,
        "model": model,
        "clusters": clusters,
        "loads": loads,
        "cpu": {"user": cpu[0], "system": cpu[1], "idle": cpu[2]},
        "perCore": per_core,
        "top": top,
        "gpu": gpu_of(fields.get("gpu")),
    }


def _ssh_control_socket(ssh_target: str) -> Optional[str]:
    uid = os.getuid()
    digest = hashlib.sha256(ssh_target.encode("utf-8")).hexdigest()[:16]
    bases: List[str] = [tempfile.gettempdir()]
    if "/tmp" not in bases:
        bases.append("/tmp")
    for base in bases:
        directory = os.path.join(base, f"stats-fleet-ssh-{uid}")
        sock = os.path.join(directory, digest)
        if len(sock.encode("utf-8")) > UNIX_SOCKET_MAX:
            continue
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            info = os.lstat(directory)
            if stat.S_ISDIR(info.st_mode) and info.st_uid == uid and (info.st_mode & 0o077) == 0:
                return sock
        except OSError:
            continue
    return None


def _remote_shell_script(interval: float) -> str:
    return (
        f"p=$(command -v python3 || echo /usr/bin/python3)\n"
        f'exec "$p" - {interval:.3f} <<\'PY\'\n'
        f"{DETAIL_PY}\n"
        f"PY\n"
    )


def command_for_host(ssh_target: Optional[str], interval: float, *, persist: bool = True) -> List[str]:
    if ssh_target is None:
        return [sys.executable, "-u", "-c", DETAIL_PY, f"{interval:.3f}"]
    opts = [
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=2",
    ]
    sock = _ssh_control_socket(ssh_target) if persist else None
    if sock is not None:
        opts += [
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=300",
            "-o", f"ControlPath={sock}",
        ]
    else:
        opts += ["-o", "ControlPath=none"]
    remote_cmd = f"exec /bin/sh -c {shlex.quote(_remote_shell_script(interval))}"
    return ["ssh", *opts, "--", ssh_target, remote_cmd]


def _kill_process_group(proc: subprocess.Popen[bytes], proc_lock: threading.Lock) -> None:
    with proc_lock:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass


class HostWatcher:
    def __init__(
        self,
        label: str,
        ssh_target: Optional[str],
        interval: float,
        stop_event: threading.Event,
        children: Dict[subprocess.Popen[bytes], threading.Lock],
        children_lock: threading.Lock,
        once: bool = False,
    ) -> None:
        self.label = label
        self.ssh_target = ssh_target
        self.local = ssh_target is None
        self.interval = interval
        self.stop_event = stop_event
        self.children = children
        self.children_lock = children_lock
        self.once = once
        self._lock = threading.Lock()
        self._state: Any = "connecting"

    def entry(self) -> Dict[str, Any]:
        with self._lock:
            st = self._state
        if isinstance(st, dict):
            return {"label": self.label, "local": self.local, "state": "read", **st}
        return {"label": self.label, "local": self.local, "state": st}

    def has_reading(self) -> bool:
        with self._lock:
            return isinstance(self._state, dict)

    def _set_state(self, st: Any) -> None:
        with self._lock:
            self._state = st

    def _follow_once(self) -> None:
        argv = command_for_host(self.ssh_target, self.interval, persist=not self.once)
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        proc_lock = threading.Lock()
        with self.children_lock:
            self.children[proc] = proc_lock
        sel = selectors.DefaultSelector()
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        sel.register(fd, selectors.EVENT_READ)
        wait_limit = max(self.interval, 1.0) + SILENT_EXTRA_SECONDS
        deadline = time.monotonic() + wait_limit
        buf = b""
        try:
            while not self.stop_event.is_set():
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                events = sel.select(timeout=min(0.5, left))
                if not events:
                    continue
                chunk = os.read(fd, 8192)
                if not chunk:
                    return
                buf += chunk
                blocks, buf = split_blocks(buf)
                for raw_block in blocks:
                    block = raw_block.decode("utf-8", "replace")
                    with self._lock:
                        prev = self._state if isinstance(self._state, dict) else None
                    parsed = detail_of(block, prev)
                    if parsed is not None:
                        self._set_state(parsed)
                        deadline = time.monotonic() + wait_limit
                        if self.once:
                            return
        finally:
            try:
                sel.close()
            except Exception:
                pass
            try:
                proc.stdout.close()
            except Exception:
                pass
            _kill_process_group(proc, proc_lock)
            with self.children_lock:
                self.children.pop(proc, None)

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self._follow_once()
            except OSError:
                pass
            if self.stop_event.is_set():
                return
            if self.once:
                if not self.has_reading():
                    self._set_state("unreachable")
                return
            self._set_state("unreachable")
            self.stop_event.wait(RETRY_SECONDS)


def line_of(watchers: Sequence[HostWatcher], at_ms: Optional[int] = None) -> str:
    return json.dumps(
        {
            "at": int(time.time() * 1000) if at_ms is None else at_ms,
            "hosts": [w.entry() for w in watchers],
        },
        separators=(",", ":"),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Stream fleet CPU and GPU stats as JSON lines.")
    parser.add_argument("hosts", nargs="*", help="Host specs: `label=ssh_target` or `ssh_target`")
    parser.add_argument("--interval", type=float, default=1.0, help="Sample interval in seconds (default: 1.0)")
    parser.add_argument("--once", action="store_true", help="Emit one JSON line after hosts answer, then exit")
    parser.add_argument("--local", dest="local_label", default=None, help="Label for this machine")
    parser.add_argument("--no-local", action="store_true", help="Omit this machine")
    parser.add_argument("--hosts-stdin", action="store_true", help="Read host lines from stdin")
    parser.add_argument("--hosts-file", default=None, help="Read host lines from a file")
    args = parser.parse_args(argv)

    interval = max(0.5, float(args.interval))
    raw_specs: List[str] = list(args.hosts)
    if args.hosts_file:
        with open(args.hosts_file, encoding="utf-8") as f:
            raw_specs.extend(f.readlines())
    if args.hosts_stdin:
        raw_specs.extend(sys.stdin.readlines())

    remote_hosts = parse_host_specs(raw_specs)
    stop_event = threading.Event()
    children: Dict[subprocess.Popen[bytes], threading.Lock] = {}
    children_lock = threading.Lock()

    def request_stop(*_args: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    watchers: List[HostWatcher] = []
    local_label: Optional[str] = None
    if not args.no_local:
        local_label = args.local_label or socket.gethostname().split(".")[0]
        watchers.append(HostWatcher(local_label, None, interval, stop_event, children, children_lock, args.once))

    for label, target in remote_hosts:
        if local_label is not None and label == local_label:
            continue
        watchers.append(HostWatcher(label, target, interval, stop_event, children, children_lock, args.once))

    threads = [threading.Thread(target=w.run, daemon=True) for w in watchers]
    for t in threads:
        t.start()

    try:
        if args.once:
            deadline = time.monotonic() + ONCE_TIMEOUT_SECONDS
            for t in threads:
                left = deadline - time.monotonic()
                if left > 0:
                    t.join(timeout=left)
            try:
                sys.stdout.write(line_of(watchers) + "\n")
                sys.stdout.flush()
            except BrokenPipeError:
                pass
            return 0

        while not stop_event.is_set():
            if stop_event.wait(interval):
                break
            try:
                sys.stdout.write(line_of(watchers) + "\n")
                sys.stdout.flush()
            except BrokenPipeError:
                break
    finally:
        stop_event.set()
        cleanup_deadline = time.monotonic() + 1.5
        for t in threads:
            left = cleanup_deadline - time.monotonic()
            if left > 0:
                t.join(timeout=left)
        with children_lock:
            remaining = list(children.items())
        for proc, proc_lock in remaining:
            _kill_process_group(proc, proc_lock)
    return 0


if __name__ == "__main__":
    sys.exit(main())
