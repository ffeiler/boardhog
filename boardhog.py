#!/usr/bin/env python3
"""Monitor py-spinnaker2 board locks."""

from __future__ import annotations

import argparse
import fcntl
import glob
import ipaddress
import json
import math
import os
import pwd
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path


PROC = Path("/proc")
CONFIG_POINTER = Path("/etc/opt/spinnaker/SPINNAKER_CONFIG_PATH")
DEFAULT_CONFIG_ROOT = Path("/mnt/spinnaker")
NETWORK_CONFIG = "spinnaker2_network_config.yml"
LOCKS_DIR = "locks"
LOCK_PREFIX = "BOARD_"
STM_PREFIX = "STM_"
LOCK_SUFFIX = ".lock"

BOARD_TYPES = {
    "201": "single-chip",
    "248": "48-node",
}

SYMBOLS = {
    "free": "○",
    "short": "●",
    "medium": "●",
    "long": "●",
    "missing": "?",
}
STATE_WIDTH = max(len(state) for state in SYMBOLS)
SYMBOL_WIDTH = max(len(symbol) for symbol in SYMBOLS.values())
# A holder that exited without a usable open time has no age; it reads medium so an unknown age never lands in long.
DEAD_UNKNOWN_STATE = "medium"
# A holder older than this reads long, its dot in the accent; --long-after sets it in minutes.
LONG_AFTER_SECONDS = 15 * 60

# Terminal styles: bold, dim and one accent, #e46212, always bold so it survives a terminal without colour.
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
ACCENT = "\x1b[1;38;2;228;98;18m"
RESET = "\x1b[0m"

# Live view: the alternate screen with the cursor hidden and line wrap off, so a long line is clipped instead of
# scrolling the frame. LEAVE_SCREEN undoes each in reverse.
ENTER_SCREEN = "\x1b[?1049h\x1b[?25l\x1b[?7l"
LEAVE_SCREEN = "\x1b[?7h\x1b[?25h\x1b[?1049l"
HOME = "\x1b[H"
CLEAR_LINE = "\x1b[K"
CLEAR_BELOW = "\x1b[J"
# Key hints: a hint whose toggle is on shows bold, the rest dim.
LIVE_KEYS = (("a", "all"), ("d", "details"), ("w", "waiting"), ("s", "stm"), ("l", "log"), ("q", "quit"))
CHANGE_LOG_LINES = 2
# Header names per network-config board type; another type shows as its raw value.
TYPE_NAMES = {"248": "spinn48", "201": "spinn1"}

# Boards cabled into one machine, in IP order. The network config does not mark them, so they are listed here.
CABLED_GROUPS = (("192.168.1.21", "192.168.1.22", "192.168.1.23"),)
# Top, middle and bottom of the bracket drawn over cabled members held by one process, indexed by plain.
BRACKETS = {False: ("┌", "├", "└"), True: ("/", "|", "\\")}
# The bracket on a waiter line between a bracket's top and bottom rows, indexed by plain.
BRACKET_LINE = {False: "│", True: "|"}
# The bracket on a member row inside a bracket's span that the bracket's process does not hold, indexed by plain.
PASS = {False: "│", True: ":"}

# The one STM controller request boardhog sends: firmware status (0x64) to board_dest 0, the frame's own controller.
# Each request overwrites the controller's single reply address, so it goes out only under the frame's STM lock.
# Never send 0x62, 0x22, 0x41 or 0x43, and never SNMP.
STM_PORT = 8
STM_MAGIC = 0x722ACCE7
STM_STATUS = 0x64
STM_STATUS_REQUEST = struct.pack("<BBBBIII", 0, STM_STATUS, 0, 0, 0, 0, STM_MAGIC)
STM_REPLY_SECONDS = 0.25
# The live view checks the controllers this often while `s` is on, and redraws this soon after a check lands.
STM_PROBE_INTERVAL = 60
# Turning `s` back on checks again, but never sooner than this after the last round began.
STM_PROBE_MIN_GAP = 5
PROBE_REDRAW = 0.2
# Check results the stm line names, in the accent.
PROBE_FAULTS = ("unreachable", "no reply")
# Held by a check from taking a frame's STM lock to letting it go, and by the live view's lock scan, so the view never
# lists its own check as the lock's holder.
PROBE_GATE = threading.Lock()

DEV_INODE_RE = re.compile(r"^([0-9a-fA-F]+:[0-9a-fA-F]+):(\d+)$")
PID_RE = re.compile(r"^-?\d+$")


@dataclass(frozen=True)
class Board:
    ip: str
    machine: str | None = None
    board_id: int | None = None
    board_type: str | None = None
    n_boards: int = 1
    configured: bool = True
    # The address of the STM controller that manages the board's frame, None for a machine without one.
    stm_ip: str | None = None
    # A frame's STM controller in place of a board: `ip` is its address and its lock file is STM_<ip>.lock.
    is_stm: bool = False

    @property
    def lock_name(self) -> str:
        prefix = STM_PREFIX if self.is_stm else LOCK_PREFIX
        return f"{prefix}{self.ip.replace('.', '_')}{LOCK_SUFFIX}"

    @property
    def label(self) -> str:
        if not self.machine:
            return "unconfigured"
        if self.n_boards > 1 and self.board_id is not None:
            return f"{self.machine}[{self.board_id}]"
        return self.machine

    @property
    def type_label(self) -> str | None:
        return BOARD_TYPES.get(str(self.board_type), self.board_type) if self.board_type else None


@dataclass(frozen=True)
class Holder:
    pid: str
    user: str
    command: str
    age_seconds: int | None
    script: str | None = None
    alive: bool = True
    # proc: a PID /proc/locks records; fd: the reader's own process with the lock file open; none: a held lock no recorded PID or readable descriptor accounts for.
    source: str = "proc"
    dead_pid: str | None = None
    # The lock file's mtime, kept for a holder that exited when it is later than host boot.
    opened_at: float | None = None

    @property
    def hidden(self) -> bool:
        """The lock is held, yet neither a recorded PID nor a descriptor this reader can read holds it."""
        return self.source == "none"


@dataclass(frozen=True)
class LockPids:
    holders: list[str] = field(default_factory=list)
    waiters: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class StmProbe:
    """One check of a frame's STM controller."""

    # ok, lock held (the read skipped), unreachable (no echo answered) or no reply (ICMP answered, the read did not).
    state: str
    icmp: bool
    udp_ms: float | None
    # time.time() once the echoes answered or timed out.
    checked_at: float


@dataclass(frozen=True)
class Row:
    board: Board
    lock_path: Path
    holder: Holder | None
    lock_file_exists: bool
    waiters: tuple[Holder, ...] = ()
    lock_mtime: float | None = None
    # The row of the frame's STM lock, one object shared by every board of the frame; None for a machine without one.
    frame_stm: Row | None = None
    # A PID that holds this board's lock is blocked on its frame's STM lock.
    waiting_on_stm: bool = False
    # On a frame's STM row, the last check of its controller; None when none ran.
    probe: StmProbe | None = None

    @property
    def state(self) -> str:
        if not self.lock_file_exists:
            return "missing"
        if self.holder is None:
            return "free"
        if self.holder.alive:
            return age_state(self.holder.age_seconds)
        if self.holder.opened_at is None:
            return DEAD_UNKNOWN_STATE
        return age_state(int(time.time() - self.holder.opened_at))


def read_config_root(pointer: Path = CONFIG_POINTER) -> Path:
    try:
        value = pointer.read_text().strip()
    except OSError:
        return DEFAULT_CONFIG_ROOT
    return Path(value) if value else DEFAULT_CONFIG_ROOT


def parse_network_config(path: Path) -> list[tuple[str, dict[str, str]]]:
    machines: list[tuple[str, dict[str, str]]] = []
    name: str | None = None
    data: dict[str, str] = {}

    try:
        lines = path.read_text().splitlines()
    except OSError:
        return machines

    for raw_line in lines:
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")):
            if name is not None:
                machines.append((name, data))
            # A top-level "name:" opens a machine; a top-level "key: value" closes the open one and belongs to none.
            name = line[:-1].strip() if line.endswith(":") else None
            data = {}
            continue
        if name is None or ":" not in line:
            continue
        key, value = line.strip().split(":", 1)
        data[key.strip()] = value.strip().strip("'\"")

    if name is not None:
        machines.append((name, data))
    return machines


def configured_boards(config_root: Path) -> list[Board]:
    boards: list[Board] = []

    for machine, data in parse_network_config(config_root / NETWORK_CONFIG):
        start_ip = data.get("ETH_IP_START")
        if not start_ip:
            continue
        try:
            n_boards = int(data.get("n_boards", "1"))
            # Board addresses and lock names are IPv4 across the SpiNNaker2 stack, so any other start is skipped.
            first_ip = ipaddress.IPv4Address(start_ip)
        except ValueError:
            continue

        stm_ip = stm_address(data.get("STM_IP"))
        for board_id in range(n_boards):
            boards.append(
                Board(
                    ip=str(first_ip + board_id),
                    machine=machine,
                    board_id=board_id,
                    board_type=data.get("type"),
                    n_boards=n_boards,
                    stm_ip=stm_ip,
                )
            )

    return boards


def stm_address(value: str | None) -> str | None:
    """A frame's STM_IP as an IPv4 address; a machine without one, or with `STM_IP: None`, gets None."""
    try:
        return str(ipaddress.IPv4Address(value)) if value else None
    except ValueError:
        return None


def inventory(config_root: Path, locks_dir: Path, include_unconfigured: bool) -> list[Board]:
    boards = {board.ip: board for board in configured_boards(config_root)}

    if include_unconfigured:
        pattern = str(locks_dir / f"{LOCK_PREFIX}*{LOCK_SUFFIX}")
        for lock_file in glob.glob(pattern):
            ip = ip_from_lock_name(Path(lock_file).name)
            # A dangling link is no lock file: nothing can hold it, so it adds no board.
            if ip and ip not in boards and os.path.exists(lock_file):
                boards[ip] = Board(ip=ip, configured=False)

    return sorted(boards.values(), key=lambda board: ip_key(board.ip))


def ip_from_lock_name(name: str) -> str | None:
    if not name.startswith(LOCK_PREFIX) or not name.endswith(LOCK_SUFFIX):
        return None
    parts = name[len(LOCK_PREFIX) : -len(LOCK_SUFFIX)].split("_")
    if len(parts) != 4 or not all(part.isdigit() for part in parts):
        return None
    ip = ".".join(parts)
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        return None
    return ip


def ip_key(ip: str) -> tuple[int, ...]:
    return tuple(int(part) for part in ip.split("."))


def ip_suffix(ip: str) -> str:
    return ".".join(ip.split(".")[2:])


def proc_locks(path: Path | None = None) -> dict[tuple[str, str], LockPids]:
    locks: dict[tuple[str, str], LockPids] = {}

    try:
        lines = (path or PROC / "locks").read_text().splitlines()
    except OSError:
        return locks

    for line in lines:
        fields = line.split()
        for index, token in enumerate(fields[:-1]):
            if not PID_RE.match(token):
                continue
            match = DEV_INODE_RE.match(fields[index + 1])
            if match and token != "-1":
                entry = locks.setdefault((match.group(1).lower(), match.group(2)), LockPids())
                # A "->" line is a process blocked on the lock; every other line holds it.
                (entry.waiters if "->" in fields else entry.holders).append(token)
            break

    return locks


def lock_key(path: Path) -> tuple[str, str] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    device = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}"
    return (device.lower(), str(stat.st_ino))


def lock_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def boot_time() -> float | None:
    for line in (read_text(PROC / "stat") or "").splitlines():
        if line.startswith("btime "):
            try:
                return float(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def rows(config_root: Path, locks_dir: Path, include_unconfigured: bool) -> list[Row]:
    locks = proc_locks()
    boot = boot_time()
    boards = inventory(config_root, locks_dir, include_unconfigured)
    # Each frame's STM controller once by address, named after its first board.
    controllers: dict[str, Board] = {}
    for board in boards:
        if board.stm_ip:
            controllers.setdefault(board.stm_ip, Board(ip=board.stm_ip, machine=board.machine, is_stm=True))
    locked = [*boards, *controllers.values()]
    entries: dict[str, LockPids | None] = {}
    for board in locked:
        key = lock_key(locks_dir / board.lock_name)
        entries[board.lock_name] = locks.get(key) if key else None
    # One pass over /proc serves every lock whose recorded holders have all exited.
    orphaned = [
        locks_dir / board.lock_name
        for board in locked
        if (entry := entries[board.lock_name])
        and entry.holders
        and not any((PROC / pid).is_dir() for pid in entry.holders)
    ]
    fds = lock_fds(orphaned) if orphaned else {}

    def resolve(board: Board, frame_stm: Row | None = None) -> Row:
        lock_path = locks_dir / board.lock_name
        entry = entries[board.lock_name]
        mtime = lock_mtime(lock_path)
        # Only a truncating open, such as a shell's `exec 9>FILE`, moves the mtime, so one from before boot says nothing.
        opened_at = mtime if mtime is not None and boot is not None and mtime > boot else None
        held = resolve_holder(entry, lock_path, opened_at, fds) if entry else None
        waiters = tuple(holder(pid) for pid in entry.waiters) if entry else ()
        # /proc/locks records the PID that called flock on either file, so a PID among the board's holders and the
        # STM's waiters is one process that holds the board and waits for the STM.
        stm_entry = entries[frame_stm.board.lock_name] if frame_stm else None
        waiting = bool(entry and stm_entry and set(entry.holders) & set(stm_entry.waiters))
        return Row(board, lock_path, held, lock_path.exists(), waiters, mtime, frame_stm, waiting)

    stms = {ip: resolve(controller) for ip, controller in controllers.items()}
    return [resolve(board, stms.get(board.stm_ip)) for board in boards]


def stm_rows(data: list[Row]) -> list[Row]:
    """Each frame's STM row once, in address order."""
    found = {row.frame_stm.board.ip: row.frame_stm for row in data if row.frame_stm is not None}
    return sorted(found.values(), key=lambda row: ip_key(row.board.ip))


def ping(ip: str) -> bool:
    """Three ICMP echoes 0.2 s apart through the system ping, which needs no raw socket or root of its own. One answer
    is enough, so a single lost echo does not read as unreachable; with none, ping gives up 1 s after the last."""
    try:
        argv = ["ping", "-n", "-c", "3", "-i", "0.2", "-W", "1", ip]
        return subprocess.run(argv, capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def stm_status_ms(ip: str) -> float | None:
    """Milliseconds to a valid firmware-status reply from the controller at `ip`, or None on a timeout or any other
    reply: one request on a new socket, no retry."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(STM_REPLY_SECONDS)
            start = time.monotonic()
            sock.sendto(STM_STATUS_REQUEST, (ip, STM_PORT))
            reply, source = sock.recvfrom(256)
            elapsed = round((time.monotonic() - start) * 1000, 3)
    except OSError:
        return None
    if len(reply) != 16 or source != (ip, STM_PORT):
        return None
    dest, opcode, _, _, _, _, magic = struct.unpack("<BBBBIII", reply)
    return elapsed if (dest, opcode, magic) == (0, STM_STATUS, STM_MAGIC) else None


def probe_stm(ip: str, lock_path: Path) -> StmProbe:
    """One check of a frame's STM controller: three ICMP echoes, then, only while the frame's STM lock is free, one
    firmware-status read with that lock taken for the one exchange."""
    icmp = ping(ip)
    checked_at = time.time()
    if not icmp:
        return StmProbe("unreachable", False, None, checked_at)
    with PROBE_GATE:
        try:
            # Read-only and without O_CREAT, so the lock file's mtime, the hint at its last truncating open, stays put.
            fd = os.open(lock_path, os.O_RDONLY)
        except OSError:
            # A lock file removed since the scan grants no lock either.
            return StmProbe("lock held", True, None, checked_at)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            udp_ms = stm_status_ms(ip)
        except OSError:
            return StmProbe("lock held", True, None, checked_at)
        finally:
            os.close(fd)
    return StmProbe("no reply" if udp_ms is None else "ok", True, udp_ms, checked_at)


def probe_all(controllers: list[Board], locks_dir: Path) -> dict[str, StmProbe]:
    """One check of each frame's STM controller in turn, keyed by its address."""
    return {board.ip: probe_stm(board.ip, locks_dir / board.lock_name) for board in controllers}


def probe_targets(data: list[Row]) -> list[Board]:
    """The STM controllers to check: each frame's, unless its STM lock file is missing, since no lock could gate the
    read."""
    return [row.board for row in stm_rows(data) if row.lock_file_exists]


def with_probes(data: list[Row], probes: dict[str, StmProbe]) -> list[Row]:
    """The rows with each frame's STM row carrying its controller's last check from `probes`, keyed by address."""
    if not probes:
        return data
    stms = {row.board.ip: replace(row, probe=probes.get(row.board.ip)) for row in stm_rows(data)}
    return [replace(row, frame_stm=stms[row.frame_stm.board.ip]) if row.frame_stm else row for row in data]


def resolve_holder(
    entry: LockPids, lock_path: Path, opened_at: float | None, fds: dict[str, list[str]] | None = None
) -> Holder | None:
    """The lock's holder: a recorded PID still running, else the reader's own process with the lock file open, else
    the first recorded PID marked exited. Another user's descriptors are unreadable, so only the reader's own
    processes can stand in for a PID that exited. `fds` is a lock_fds() result already read for this refresh."""
    if not entry.holders:
        return None
    for pid in entry.holders:
        if (PROC / pid).is_dir():
            return holder(pid)
    dead = entry.holders[0]
    owner = fd_holder(lock_path, exclude=set(entry.waiters), fds=fds)
    if owner is not None:
        return replace(holder(owner), source="fd", dead_pid=dead)
    return Holder(
        pid=dead,
        user="?",
        command="-",
        age_seconds=None,
        alive=False,
        source="none",
        dead_pid=dead,
        opened_at=opened_at,
    )


def fd_holder(lock_path: Path, exclude: set[str], fds: dict[str, list[str]] | None = None) -> str | None:
    """A process whose descriptor on the lock file holds the lock, as a shell's does after its flock helper exits."""
    key = real_path(lock_path)
    # A lock outside the refresh's pass had a live recorded holder at its scan, which has exited since; read it afresh.
    found = fds if fds is not None and key in fds else lock_fds([lock_path])
    return next((pid for pid in found.get(key, []) if pid not in exclude), None)


def real_path(path: Path) -> str:
    try:
        return str(path.resolve())
    except (OSError, RuntimeError):
        return str(path)


def lock_fds(lock_paths: list[Path]) -> dict[str, list[str]]:
    """The PIDs whose descriptor holds the lock on each file, keyed by real path, from one pass over /proc.

    Waiters and their shells also have the file open, but their fdinfo lists no granted lock."""
    found: dict[str, list[str]] = {real_path(path): [] for path in lock_paths}
    try:
        entries = sorted((entry for entry in PROC.iterdir() if entry.name.isdigit()), key=lambda e: int(e.name))
    except OSError:
        return found
    for entry in entries:
        try:
            descriptors = list((entry / "fd").iterdir())
        except OSError:
            continue
        for fd in descriptors:
            try:
                target = os.readlink(fd)
            except OSError:
                # A descriptor closed since the listing; the process's other descriptors still count.
                continue
            if target in found and entry.name not in found[target] and holds_lock(entry / "fdinfo" / fd.name):
                found[target].append(entry.name)
    return found


def holds_lock(fdinfo: Path) -> bool:
    """Whether the open file behind a descriptor holds a lock: fdinfo lists each lock granted to it as a `lock:` line,
    so a shell that opened the file to wait for the lock does not count."""
    lines = (read_text(fdinfo) or "").splitlines()
    return any(line.startswith("lock:") and "->" not in line for line in lines)


def holder(pid: str) -> Holder:
    uid = process_uid(pid)
    user = user_from_uid(uid) if uid is not None else "unknown"
    command = read_text(PROC / pid / "comm") or "unknown"
    return Holder(pid=pid, user=user, command=command, age_seconds=process_age_seconds(pid), script=script_name(pid))


def script_name(pid: str) -> str | None:
    """What a process runs: the first argument ending .py or .sh, the module after `-m`, the first argument of a
    Python interpreter (a console script such as pytest), else argv[0]'s basename. None for an unreadable or empty
    command line."""
    try:
        raw = (PROC / pid / "cmdline").read_bytes()
    except OSError:
        return None
    argv = [part.decode(errors="replace") for part in raw.split(b"\0") if part]
    if not argv:
        return None
    program = os.path.basename(argv[0])
    if program.startswith("python"):
        # The interpreter's options come before the module, script or console script it runs; what follows is theirs.
        rest = iter(argv[1:])
        for arg in rest:
            if arg == "-m":
                return next(rest, program)
            if arg == "-c":
                return program
            if arg in ("-W", "-X"):
                next(rest, None)
            elif not arg.startswith("-"):
                return os.path.basename(arg)
        return program
    return next((os.path.basename(arg) for arg in argv if arg.endswith((".py", ".sh"))), program)


def display_command(holder: Holder) -> str:
    return holder.script or holder.command


def process_uid(pid: str) -> int | None:
    try:
        with (PROC / pid / "status").open() as handle:
            for line in handle:
                if line.startswith("Uid:"):
                    return int(line.split()[1])
    except (OSError, IndexError, ValueError):
        return None
    return None


def user_from_uid(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return f"uid={uid}"


def read_text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def process_age_seconds(pid: str) -> int | None:
    stat = read_text(PROC / pid / "stat")
    uptime = read_text(PROC / "uptime")
    if not stat or not uptime:
        return None
    try:
        tail = stat.rsplit(")", 1)[1].split()
        started_at = int(tail[19]) / os.sysconf("SC_CLK_TCK")
        return max(0, int(float(uptime.split()[0]) - started_at))
    except (IndexError, OSError, TypeError, ValueError):
        return None


def age_state(seconds: int | None) -> str:
    if seconds is None or seconds > LONG_AFTER_SECONDS:
        return "long"
    if seconds >= 60:
        return "medium"
    return "short"


def duration(seconds: int | None) -> str:
    if seconds is None:
        return "unknown"
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours:02d}h {minutes:02d}m"
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def opened_clock(holder: Holder) -> str | None:
    return None if holder.opened_at is None else time.strftime("%H:%M", time.localtime(holder.opened_at))


def age_cell(holder: Holder) -> str:
    if holder.alive:
        return duration(holder.age_seconds)
    clock = opened_clock(holder)
    # The lock file's last truncating open, a hint at when an exited holder took the lock.
    return "-" if clock is None else f"@{clock}?"


def holder_columns(holder: Holder, show_pid: bool) -> str:
    # Widths fit an age under ten days or "@HH:MM?", 15 characters of the script or kernel comm name and a PID up to
    # pid_max. A longer script name is cut to 15, as the kernel cuts comm.
    pid = f" PID={holder.pid:<7}" if show_pid else ""
    user = "hidden" if holder.hidden else holder.user
    return f"{user:<12} {age_cell(holder):<10} {display_command(holder)[:15]:<15}{pid}"


def paint(text: str, style: str, color: bool) -> str:
    return f"{style}{text}{RESET}" if color and text else text


def use_color(plain: bool, stream=None, mode: str = "auto") -> bool:
    """Whether to style: never under --plain; else --color always or never; else a non-empty NO_COLOR turns styles off,
    a non-empty FORCE_COLOR turns them on, and otherwise only a terminal gets them."""
    if plain or mode == "never":
        return False
    if mode == "always":
        return True
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return (stream or sys.stdout).isatty()


def compact(row: Row, full_ip: bool, show_pid: bool, plain: bool, mark: str = " ", color: bool = False) -> str:
    label = row.board.ip if full_ip else ip_suffix(row.board.ip)
    label_width = 15 if full_ip else 5
    symbol_width = STATE_WIDTH if plain else SYMBOL_WIDTH
    symbol = f"{status_symbol(row.state, plain):<{symbol_width}}"
    if row.holder is not None and (not row.holder.alive or row.state == "long"):
        symbol = paint(symbol, ACCENT, color)
    head = f"{label:<{label_width}}{mark}{symbol}"

    if row.state == "missing":
        return f"{head} {row.board.label} (no {row.board.lock_name})"
    if row.holder is None:
        return f"{head} {row.board.label}"
    line = f"{head} {holder_columns(row.holder, show_pid)} {paint(f'({row.board.label})', DIM, color)}"
    if not row.holder.alive:
        line += "  " + paint(f"pid {row.holder.dead_pid} exited, lock held", ACCENT, color)
    if row.waiters:
        line += "  " + paint(f"+{len(row.waiters)} waiting", DIM, color)
    if row.waiting_on_stm:
        line += "  " + paint("waiting on stm", DIM, color)
    return line


def waiter_line(
    waiter: Holder, full_ip: bool, show_pid: bool, plain: bool, mark: str = " ", color: bool = False
) -> str:
    """One process waiting for a board, under its holder row: `↳` in the dot column (`waiting` in the state column
    under --plain), the waiter's user, age and script in the holder columns, all dim; `mark` carries a bracket on."""
    tag = "waiting" if plain else "↳"
    cells = f"{tag:<{STATE_WIDTH if plain else SYMBOL_WIDTH}} {holder_columns(waiter, show_pid)}".rstrip()
    return f"{'':<{15 if full_ip else 5}}{mark}{paint(cells, DIM, color)}"


def group_marks(visible: list[Row], plain: bool, groups: tuple[tuple[str, ...], ...] = CABLED_GROUPS) -> list[str]:
    """Separator between label and state per row: a bracket over the span of two or more members of a cabled group
    that one PID holds, else a space. The span runs from the PID's first to its last member row and covers only
    rows of the group, so a row of another board splits it; a member row inside it that the PID does not hold gets
    the pass mark. Spans of two PIDs that overlap draw nothing."""
    marks = [" "] * len(visible)
    position = {row.board.ip: index for index, row in enumerate(visible)}
    top, middle, bottom = BRACKETS[plain]
    for group in groups:
        members = {position[ip] for ip in group if ip in position}
        # Compare PIDs only: a holder whose process has gone reads as user "hidden" and still counts.
        held: dict[str, list[int]] = {}
        for index in sorted(members):
            holder = visible[index].holder
            if holder:
                held.setdefault(holder.pid, []).append(index)
        spans: list[tuple[int, int, set[int]]] = []
        for indices in held.values():
            run = [indices[0]]
            for index in indices[1:] + [-1]:
                # A row of another board between two held members ends the span, so the bracket never covers it.
                if index != -1 and all(between in members for between in range(run[-1] + 1, index)):
                    run.append(index)
                    continue
                if len(run) >= 2:
                    spans.append((run[0], run[-1], set(run)))
                run = [index]
        for first, last, run in spans:
            if any(
                first <= other_last and other_first <= last
                for other_first, other_last, _ in spans
                if (other_first, other_last) != (first, last)
            ):
                continue
            marks[first], marks[last] = top, bottom
            for index in range(first + 1, last):
                marks[index] = middle if index in run else PASS[plain]
    return marks


def compact_lines(
    visible: list[Row],
    full_ip: bool,
    show_pid: bool,
    plain: bool,
    groups: tuple[tuple[str, ...], ...] = CABLED_GROUPS,
    color: bool = False,
    waiters: int = 0,
) -> list[str]:
    """One line per row, then up to `waiters` dim waiter lines in all, under their holder rows, the top board's first."""
    marks = group_marks(visible, plain, groups)
    top, middle, _ = BRACKETS[plain]
    lines: list[str] = []
    for row, mark in zip(visible, marks):
        lines.append(compact(row, full_ip, show_pid, plain, mark, color))
        shown = row.waiters[: max(waiters, 0)]
        waiters -= len(shown)
        # Under a bracket's top, middle or pass row the bracket runs on through the waiter lines to the next board.
        carry = BRACKET_LINE[plain] if mark in (top, middle, PASS[plain]) else " "
        lines += [waiter_line(waiter, full_ip, show_pid, plain, carry, color) for waiter in shown]
    return lines


def free_summary(visible: list[Row], full_ip: bool) -> str | None:
    """One line naming the free boards, consecutive addresses joined into a range."""
    runs: list[list[str]] = []
    for row in visible:
        if row.state != "free":
            continue
        ip = row.board.ip
        if runs and ip_key(ip)[:-1] == ip_key(runs[-1][-1])[:-1] and ip_key(ip)[-1] == ip_key(runs[-1][-1])[-1] + 1:
            runs[-1].append(ip)
        else:
            runs.append([ip])
    if not runs:
        return None

    def label(ip: str) -> str:
        return ip if full_ip else ip_suffix(ip)

    return "free  " + " ".join(label(run[0]) if len(run) == 1 else f"{label(run[0])}-{label(run[-1])}" for run in runs)


def detailed(row: Row) -> str:
    label = f"STM {row.board.ip}" if row.board.is_stm else row.board.ip
    prefix = f"{label:<15} ({row.board.lock_name}):"
    if row.state == "missing":
        return f"{prefix} missing lock file{probe_note(row.probe)}"
    if row.holder is None:
        return f"{prefix} free (no lock held){probe_note(row.probe)}"
    held = row.holder
    if held.alive:
        line = f"{prefix} locked by {held.user} (PID={held.pid}, CMD={display_command(held)}) for {duration(held.age_seconds)}"
        if held.dead_pid:
            line += f", recorded PID={held.dead_pid} exited"
    else:
        clock = opened_clock(held)
        opened = "open time unknown" if clock is None else f"lock file opened {clock}"
        held_by = "lock held by no fd this reader can read"
        line = f"{prefix} locked, holder PID={held.dead_pid} exited, {held_by}, {opened}"
    if row.waiting_on_stm:
        line += ", waiting on stm"
    line += probe_note(row.probe)
    for waiter in row.waiters:
        line += (
            f"\n    waiting: {waiter.user} (PID={waiter.pid}, CMD={display_command(waiter)})"
            f" for {duration(waiter.age_seconds)}"
        )
    return line


def probe_note(probe: StmProbe | None) -> str:
    """The line under a frame's STM entry under --details with its controller's last check, or nothing."""
    if probe is None:
        return ""
    timing = "" if probe.udp_ms is None else f" in {probe.udp_ms:.2f} ms"
    return f"\n    probe: {probe.state}{timing}, {duration(max(int(time.time() - probe.checked_at), 0))} ago"


def iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def holder_json(holder: Holder | None) -> dict[str, object] | None:
    if holder is None:
        return None
    return {
        "pid": holder.pid,
        "user": holder.user,
        "command": holder.command,
        "script": holder.script,
        "age_seconds": holder.age_seconds,
        "age": duration(holder.age_seconds),
        "alive": holder.alive,
        "source": holder.source,
        "dead_pid": holder.dead_pid,
        "hidden": holder.hidden,
    }


def as_json(row: Row) -> dict[str, object]:
    return {
        "ip": row.board.ip,
        "ip_suffix": ip_suffix(row.board.ip),
        "machine": row.board.machine,
        "board_id": row.board.board_id,
        "board_type": row.board.type_label,
        "configured": row.board.configured,
        "lock_name": row.board.lock_name,
        "lock_path": str(row.lock_path),
        "lock_file_exists": row.lock_file_exists,
        "lock_mtime": iso(row.lock_mtime),
        "state": row.state,
        "holder": holder_json(row.holder),
        "waiters": [holder_json(waiter) for waiter in row.waiters],
        "stm": stm_json(row.frame_stm),
        "waiting_on_stm": row.waiting_on_stm,
        "stm_probe": probe_json(row.frame_stm.probe if row.frame_stm else None),
    }


def stm_json(row: Row | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "lock_name": row.board.lock_name,
        "lock_path": str(row.lock_path),
        "lock_file_exists": row.lock_file_exists,
        "state": row.state,
        "holder": holder_json(row.holder),
        "waiters": [holder_json(waiter) for waiter in row.waiters],
    }


def probe_json(probe: StmProbe | None) -> dict[str, object] | None:
    if probe is None:
        return None
    return {
        "state": probe.state,
        "icmp": probe.icmp,
        "udp_ms": probe.udp_ms,
        "checked_at": datetime.fromtimestamp(probe.checked_at, timezone.utc).isoformat(timespec="seconds"),
    }


def status_symbol(state: str, plain: bool) -> str:
    return state if plain else SYMBOLS[state]


def is_visible(row: Row, show_all: bool) -> bool:
    if show_all:
        return True
    # Default view: only unavailable (locked) boards; free/missing rows appear under --all.
    return row.state not in ("free", "missing")


def sources(args: argparse.Namespace) -> tuple[Path, Path]:
    config_root = args.config_root or read_config_root()
    return config_root, args.locks_dir or config_root / LOCKS_DIR


def stm_line(args: argparse.Namespace, data: list[Row], color: bool) -> str | None:
    """Under --stm, one dim line naming who holds each frame's STM lock, in address order: `stm`, then each holder and
    its frame, and under --all a free or missing one by its state; then, in the accent, each frame whose controller
    failed its last check. None under --details, which lists the STM locks in full, and when none is left to show."""
    if not args.stm or args.details:
        return None
    frames = stm_rows(data)
    shown = [row for row in frames if is_visible(row, args.all)]
    faults = [row for row in frames if row.probe is not None and row.probe.state in PROBE_FAULTS]
    if not shown and not faults:
        return None
    cells = ["stm"]
    for row in shown:
        who = row.state if row.holder is None else ("hidden" if row.holder.hidden else row.holder.user)
        cells.append(f"{who} ({row.board.label})")
    line = paint("  ".join(cells), DIM, color)
    return line + "".join("  " + paint(f"{row.board.label} STM {row.probe.state}", ACCENT, color) for row in faults)


def frame_lines(
    args: argparse.Namespace, data: list[Row], color: bool, where: str, title: bool = True, waiters: int = 0
) -> list[str]:
    """The text a static run prints, line by line; the live view takes it without the title, which carries the STM
    line, and, under its `w` key, with up to `waiters` waiter lines. Under --stm --details each frame's STM lock comes
    in full before the boards, then a blank line."""
    visible = [row for row in data if is_visible(row, args.all)]
    lines: list[str] = []
    if title and not args.no_header:
        lines.append(paint("Board Status" if args.all else "Unavailable Boards", BOLD, color))
    if title and (stm := stm_line(args, data, color)):
        lines.append(stm)
    if lines:
        lines.append("")

    # A checked frame's STM lock shows even when free, so --details names every frame's last check.
    stms = (
        [row for row in stm_rows(data) if is_visible(row, args.all) or row.probe is not None]
        if args.stm and args.details
        else []
    )
    if stms:
        lines += [line for row in stms for line in detailed(row).split("\n")]
        lines.append("")

    if not data:
        return lines + [f"No boards found in {where}"]
    if not visible:
        return lines + ["No unavailable boards."]

    if args.details:
        return lines + [line for row in visible for line in detailed(row).split("\n")]
    # Under --all the free boards fold into one summary line; --plain keeps one row per board for scripts.
    collapse = args.all and not args.plain
    listed = [row for row in visible if not (collapse and row.state == "free")]
    lines += compact_lines(
        listed, full_ip=args.full_ip, show_pid=args.pid, plain=args.plain, color=color, waiters=waiters
    )
    summary = free_summary(visible, args.full_ip) if collapse else None
    if summary:
        if listed:
            lines.append("")
        lines.append(paint(summary, DIM, color))
    return lines


def print_rows(args: argparse.Namespace) -> None:
    config_root, locks_dir = sources(args)
    data = rows(config_root, locks_dir, include_unconfigured=not args.config_only)
    if args.stm:
        data = with_probes(data, probe_all(probe_targets(data), locks_dir))

    if args.json:
        visible = [row for row in data if is_visible(row, args.all)]
        print(
            json.dumps(
                [as_json(row) for row in visible],
                indent=2 if args.pretty else None,
                separators=None if args.pretty else (",", ":"),
            )
        )
        return

    color = use_color(args.plain, mode=args.color)
    print("\n".join(frame_lines(args, data, color, f"{config_root / NETWORK_CONFIG} or {locks_dir}")))


def type_counts(data: list[Row]) -> list[tuple[str, int, int]]:
    """Free and total boards per board type, in board order. A board whose holder exited counts as taken, a board
    without a lock file as not free, and a board without a type is left out."""
    counts: dict[str, list[int]] = {}
    for row in data:
        if not row.board.board_type:
            continue
        tally = counts.setdefault(TYPE_NAMES.get(str(row.board.board_type), str(row.board.board_type)), [0, 0])
        tally[0] += row.state == "free"
        tally[1] += 1
    return [(name, free, total) for name, (free, total) in counts.items()]


def live_header(data: list[Row], now: float, color: bool) -> str:
    cells = [paint("boardhog", BOLD, color), paint(time.strftime("%H:%M:%S", time.localtime(now)), DIM, color)]
    cells += [f"{name} {free}/{total} free" for name, free, total in type_counts(data)]
    return "  ".join(cells)


def live_footer(
    interval: float,
    color: bool,
    show_all: bool = False,
    details: bool = False,
    waiting: bool = False,
    log: bool = True,
    stm: bool = False,
) -> str:
    cells = [paint(f"every {interval:g}s", DIM, color)]
    active = {"a": show_all, "d": details, "w": waiting, "s": stm, "l": log, "q": False}
    cells += [paint(f"{key} {word}", BOLD if active[key] else DIM, color) for key, word in LIVE_KEYS]
    return "  ".join(cells)


def holder_key(held: Holder | None) -> str | None:
    """The PID /proc/locks records for a holder, so finding the reader's own shell behind an exited PID is no change."""
    return None if held is None else held.dead_pid or held.pid


def change_note(label: str, before: Holder | None, after: Holder | None, held_for: int | None) -> str | None:
    """One change-log entry for a board between two refreshes, or None when its holder did not change."""
    if holder_key(before) == holder_key(after):
        if before is not None and after is not None and before.alive and not after.alive:
            # A recorded PID that exited, or the reader's own process whose descriptor no longer holds the lock.
            gone = "exited" if before.source == "proc" else "let go"
            return f"{label} holder pid {before.pid} {gone}, lock held ({before.user} {display_command(before)})"
        return None
    if after is None:
        return f"{label} freed ({who_holds(before)}, held {duration(held_for)})"
    if before is not None:
        # A handover between two refreshes: one line naming both holders and how long the first held the board.
        return f"{label} {who_holds(before)} -> {who_holds(after)} (held {duration(held_for)})"
    if after.alive:
        return f"{label} taken by {after.user} {display_command(after)}"
    return f"{label} taken, holder pid {after.dead_pid} exited, lock held"


def who_holds(held: Holder) -> str:
    return f"{held.user} {display_command(held)}" if held.alive else f"hidden pid {held.dead_pid}"


def change_label(board: Board, full_ip: bool) -> str:
    """How the change log names a board, or a frame's STM as `stm frame_1`."""
    if board.is_stm:
        return f"stm {board.label}"
    return board.ip if full_ip else ip_suffix(board.ip)


class StmProber:
    """The live view's checks of the frames' STM controllers: one round at a time in a background thread, at most every
    STM_PROBE_INTERVAL seconds, so a slow ping never stalls the redraw. A finished round replaces `results` whole."""

    def __init__(self, locks_dir: Path) -> None:
        self.locks_dir = locks_dir
        self.results: dict[str, StmProbe] = {}
        self.thread: threading.Thread | None = None
        self.due = 0.0
        self.started = -math.inf

    def reset(self) -> None:
        """Forget the last results and check at the next poll, as when `s` turns on, though not within
        STM_PROBE_MIN_GAP of the last round's start."""
        self.results = {}
        self.due = self.started + STM_PROBE_MIN_GAP

    def busy(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def poll(self, controllers: list[Board], now: float) -> None:
        """Start a round over `controllers` when one is due and none is running; `now` is time.monotonic()."""
        if not controllers or self.busy() or now < self.due:
            return
        self.started = now
        self.due = now + STM_PROBE_INTERVAL
        self.thread = threading.Thread(target=self.round, args=(controllers,), daemon=True)
        self.thread.start()

    def round(self, controllers: list[Board]) -> None:
        self.results = probe_all(controllers, self.locks_dir)


class LiveView:
    """What the live view keeps between refreshes: the flags its keys toggle, the holders it last saw, when each hold
    began, and the last changes. It lives in memory only while the view runs."""

    def __init__(self, args: argparse.Namespace, where: str) -> None:
        self.args = argparse.Namespace(**vars(args))
        self.where = where
        self.seen: dict[str, Holder | None] | None = None
        self.taken_at: dict[str, float] = {}
        self.changes: deque[str] = deque(maxlen=CHANGE_LOG_LINES)
        # The `w` key: waiter lines under the holder rows. The live view alone has it; --details lists waiters too.
        self.waiting = False
        self.log = True

    def key(self, char: str) -> bool:
        """Apply one key press; True when it quits."""
        if char == "q":
            return True
        if char == "a":
            self.args.all = not self.args.all
        elif char == "d":
            self.args.details = not self.args.details
        elif char == "w":
            self.waiting = not self.waiting
        elif char == "s":
            self.args.stm = not self.args.stm
        elif char == "l":
            self.log = not self.log
        return False

    def update(self, data: list[Row], now: float) -> None:
        # STM holds are tracked while `s` is off, so turning it on logs no stale change; only their notes wait for it.
        tracked = {row.board.lock_name: row for row in [*data, *stm_rows(data)]}
        current = {name: row.holder for name, row in tracked.items()}
        if self.seen is None:
            # A hold already running when the view starts dates from its process's start, as the age column does.
            for name, held in current.items():
                if held is not None:
                    self.taken_at[name] = now - held.age_seconds if held.alive and held.age_seconds is not None else now
            self.seen = current
            return
        clock = time.strftime("%H:%M:%S", time.localtime(now))
        for name, after in current.items():
            board = tracked[name].board
            before = self.seen.get(name)
            held_for = int(now - self.taken_at.get(name, now))
            note = change_note(change_label(board, self.args.full_ip), before, after, held_for)
            if note and (self.args.stm or not board.is_stm):
                self.changes.append(f"{clock}  {note}")
            if after is None:
                self.taken_at.pop(name, None)
            elif holder_key(before) != holder_key(after):
                self.taken_at[name] = now
        self.seen = current

    def screen(self, data: list[Row], now: float, color: bool, height: int | None = None) -> list[str]:
        """Header, rows, change log and footer, each after a blank line; under `s` the STM line sits directly under the
        header. Given a height, the frame fits it: the change log is cut first, oldest entry first, then the waiter
        lines from the last board up, then the rows from the bottom; the header, its STM line and the footer stay."""
        head = [live_header(data, now, color)]
        if stm := stm_line(self.args, data, color):
            head.append(stm)
        waiters = sum(len(row.waiters) for row in data) if self.waiting else 0
        body = frame_lines(self.args, data, color, self.where, title=False, waiters=waiters)
        log = [paint(change, DIM, color) for change in self.changes] if self.log else []
        if height is not None:
            # The rest goes to the header block, the footer and the blank line under and over each.
            room = height - len(head) - 3
            shown = len(body) - len(frame_lines(self.args, data, color, self.where, title=False)) if waiters else 0
            if len(body) > room and shown:
                body = frame_lines(
                    self.args, data, color, self.where, title=False, waiters=max(shown - (len(body) - room), 0)
                )
            if len(body) > room:
                body = body[: max(room, 0)]
                while body and not body[-1]:
                    body.pop()
            # The log needs a blank line above it as well.
            keep = min(max(room - len(body) - 1, 0), len(log))
            log = log[len(log) - keep :]
        lines = [*head, "", *body]
        if log:
            lines += ["", *log]
        footer = live_footer(
            self.args.watch, color, self.args.all, self.args.details, self.waiting, self.log, self.args.stm
        )
        lines += ["", footer]
        return lines if height is None else lines[-max(height, 1) :]


def terminal_lines(stream) -> int:
    """The terminal's height, or 24 when it has none to report: not a terminal, or a pty never given a size (0)."""
    try:
        return os.get_terminal_size(stream.fileno()).lines or 24
    except (AttributeError, OSError, ValueError):
        return 24


def draw(stream, lines: list[str], height: int) -> None:
    """Overwrite the screen in place: home, each line cleared to its end, then everything below cleared, so nothing
    flickers. Lines past the terminal's height are cut; LiveView.screen already fits the frame to it."""
    shown = lines[: max(height, 1)]
    stream.write(HOME + (CLEAR_LINE + "\n").join(shown) + CLEAR_LINE + CLEAR_BELOW)
    stream.flush()


def terminate(signum: int, frame: object) -> None:
    """SIGTERM ends the live view through its finally block, which restores the terminal."""
    raise SystemExit(128 + signum)


def run_live(args: argparse.Namespace, stdin=None, stdout=None) -> int:
    """Redraw every args.watch seconds until q (exit 0), Ctrl+C (exit 130) or SIGTERM (exit 143), then restore the
    terminal. One select() on stdin is both the wait and the key reader; without a terminal on stdin it only waits."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    config_root, locks_dir = sources(args)
    view = LiveView(args, f"{config_root / NETWORK_CONFIG} or {locks_dir}")
    prober = StmProber(locks_dir)
    probing = False
    color = use_color(args.plain, stdout, args.color)
    fd = stdin.fileno() if stdin.isatty() else None
    saved = termios.tcgetattr(fd) if fd is not None else None
    previous = signal.signal(signal.SIGTERM, terminate)
    data: list[Row] | None = None
    due = 0.0
    try:
        if fd is not None:
            tty.setcbreak(fd)
        stdout.write(ENTER_SCREEN)
        while True:
            if data is None or time.monotonic() >= due:
                with PROBE_GATE:
                    data = rows(config_root, locks_dir, include_unconfigured=not args.config_only)
                view.update(data, time.time())
                due = time.monotonic() + args.watch
            # The controllers are checked when `s` turns on, or at the start under --stm, then every STM_PROBE_INTERVAL.
            if view.args.stm and not probing:
                prober.reset()
            probing = view.args.stm
            if probing:
                prober.poll(probe_targets(data), time.monotonic())
            probes = prober.results
            height = terminal_lines(stdout)
            draw(stdout, view.screen(with_probes(data, probes), time.time(), color, height), height)
            wait = max(due - time.monotonic(), 0.0)
            if probing and prober.due > time.monotonic():
                wait = min(wait, prober.due - time.monotonic())
            if prober.busy() or prober.results is not probes:
                # A round in flight shows soon after it ends, not at the next refresh.
                wait = min(wait, PROBE_REDRAW)
            if fd is None:
                time.sleep(wait)
                continue
            ready, _, _ = select.select([fd], [], [], wait)
            if ready:
                char = os.read(fd, 1).decode(errors="replace")
                if not char or view.key(char):
                    return 0
    except KeyboardInterrupt:
        return 130
    finally:
        stdout.write(LEAVE_SCREEN)
        stdout.flush()
        if saved is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        signal.signal(signal.SIGTERM, previous)


def positive_seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {text!r}") from None
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError(f"must be a positive number of seconds: {text!r}")
    return value


def positive_minutes(text: str) -> float:
    try:
        return positive_seconds(text)
    except argparse.ArgumentTypeError:
        raise argparse.ArgumentTypeError(f"must be a positive number of minutes: {text!r}") from None


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="Monitor py-spinnaker2 board locks")
    cli.add_argument("--config-root", type=Path, help="SpiNNaker config root")
    cli.add_argument("--locks-dir", type=Path, help="lock directory")
    cli.add_argument("--all", action="store_true", help="show free and missing boards too")
    cli.add_argument("--config-only", action="store_true", help="hide unconfigured lock files")
    cli.add_argument("--details", action="store_true", help="show lock file, PID, command, and age")
    cli.add_argument("--stm", action="store_true", help="name each frame's STM lock holder and check its controller")
    cli.add_argument("--full-ip", action="store_true", help="show full IPs")
    cli.add_argument("--pid", action="store_true", help="show PIDs in compact output")
    cli.add_argument("--plain", action="store_true", help="print states as words: free, short, medium, long, missing")
    cli.add_argument(
        "--long-after",
        type=positive_minutes,
        default=LONG_AFTER_SECONDS / 60,
        metavar="MINUTES",
        help="a holder older than MINUTES reads long, its dot in the accent (default %(default)g)",
    )
    cli.add_argument("--json", action="store_true", help="emit JSON")
    cli.add_argument("--pretty", action="store_true", help="pretty-print JSON")
    cli.add_argument("--no-header", action="store_true", help="omit compact/detail header")
    cli.add_argument(
        "-n",
        "--watch",
        type=positive_seconds,
        metavar="SECS",
        help=(
            "on a terminal, redraw every SECS seconds; "
            "keys a (--all), d (--details), w (waiters), s (--stm), l (log), q (quit)"
        ),
    )
    cli.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="styling: auto (a terminal, unless NO_COLOR; FORCE_COLOR forces it), always or never",
    )
    return cli


def main() -> None:
    global LONG_AFTER_SECONDS
    args = parser().parse_args()
    LONG_AFTER_SECONDS = args.long_after * 60
    try:
        # Without a terminal there is nothing to redraw, so --watch prints one static frame.
        if args.watch is not None and not args.json and sys.stdout.isatty():
            sys.exit(run_live(args))
        print_rows(args)
    except KeyboardInterrupt:
        print("\nStopped.")
    except BrokenPipeError:
        sys.stderr.close()


if __name__ == "__main__":
    main()
