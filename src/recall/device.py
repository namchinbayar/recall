"""The device card: what this machine is, written by the machine.

A hand-written note about a computer is right on the day it is written and then drifts: the
kernel moves on, a desktop is swapped, a service is added. `recall device` reads the facts off the
machine itself (system, kernel, desktop, hardware, the packages worth naming, the user services
that run) and stores them as one source, `device:<hostname>`, replacing the card of the last run.
It is stored again only when something changed, so a daily timer costs one embedding per change.

RECALL_DEVICE_PACKAGES names the packages whose versions the card lists, separated by commas,
in place of the default list. Packages that are not installed are left out.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import socket
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from . import chunk, db
from .config import Settings

TAGS = ["category:devices", "device", "machine-written"]
PACKAGES = (
    "linux", "systemd", "mesa", "nvidia-utils", "pipewire", "niri", "hyprland", "sway", "gnome-shell", "plasma-desktop",
    "ghostty", "kitty", "alacritty", "fish", "zsh", "neovim", "git", "python", "uv", "nodejs", "podman", "docker",
)


def _run(*cmd: str) -> str:
    """A command's output, or nothing when it is missing, fails or takes too long."""
    if not shutil.which(cmd[0]):
        return ""
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def _read(path: str) -> str:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _system(read) -> str:
    fields = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$', read("/etc/os-release"), re.M))
    return fields.get("PRETTY_NAME") or fields.get("NAME") or platform.system()


def _cpu(read) -> str:
    info = read("/proc/cpuinfo")
    model = re.search(r"^model name\s*:\s*(.+)$", info, re.M)
    threads = len(re.findall(r"^processor\s*:", info, re.M)) or (os.cpu_count() or 0)
    name = " ".join(model.group(1).split()) if model else platform.processor()
    return f"{name} ({threads} threads)" if name and threads else name


def _memory(read) -> str:
    total = re.search(r"^MemTotal:\s*(\d+) kB", read("/proc/meminfo"), re.M)
    return f"{round(int(total.group(1)) / 1024 / 1024)} GB" if total else ""


def _gpus(run) -> list[str]:
    found = []
    for line in run("lspci").splitlines():
        if re.search(r"VGA compatible controller|3D controller|Display controller", line):
            found.append(re.sub(r"\s*\(rev \w+\)$", "", line.split(": ", 1)[-1]).strip())
    return found


def _disks(run) -> list[str]:
    out = []
    for line in run("lsblk", "-dn", "-o", "NAME,SIZE,TYPE,MODEL").splitlines():
        parts = line.split(None, 3)
        if len(parts) >= 3 and parts[2] == "disk" and not parts[0].startswith(("loop", "zram")):
            out.append(f"{parts[0]} {parts[1]}" + (f" {parts[3].strip()}" if len(parts) > 3 else ""))
    return out


def _packages(run, names: tuple[str, ...]) -> list[str]:
    """`name version` for each named package that is installed, by whichever package manager is here."""
    found: dict[str, str] = {}
    if out := run("pacman", "-Q"):
        for line in out.splitlines():
            name, _, version = line.partition(" ")
            found[name] = version
    elif out := run("dpkg-query", "-W", "-f=${db:Status-Status} ${Package} ${Version}\n"):
        for line in out.splitlines():            # a removed package keeps its old version on record
            state, _, rest = line.partition(" ")
            name, _, version = rest.partition(" ")
            if state == "installed":
                found[name] = version
    elif out := run("rpm", "-qa", "--qf", "%{NAME} %{VERSION}-%{RELEASE}\n"):
        for line in out.splitlines():
            name, _, version = line.partition(" ")
            found[name] = version
    return [f"{name} {found[name]}" for name in names if found.get(name)]


def _services(run) -> list[str]:
    out = run("systemctl", "--user", "list-units", "--type=service", "--state=running", "--no-legend", "--plain")
    names = sorted({line.split()[0].removesuffix(".service") for line in out.splitlines() if line.split()})
    return [n for n in names if not n.startswith(("dbus", "xdg-", "at-spi", "gvfs", "dconf"))]


def wanted_packages(env=os.environ) -> tuple[str, ...]:
    named = [p.strip() for p in env.get("RECALL_DEVICE_PACKAGES", "").split(",") if p.strip()]
    return tuple(named) or PACKAGES


def _session(run, env) -> dict:
    """The graphical session's variables as the user's service manager has them now. A job that
    runs for days started with its own copy, from before a login or a change of desktop, so that
    copy only fills in what the manager does not say."""
    live = dict(line.split("=", 1) for line in run("systemctl", "--user", "show-environment").splitlines() if "=" in line)
    return {key: live.get(key) or env.get(key) or "" for key in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "XDG_SESSION_TYPE")}


def collect(run=_run, read=_read, env=os.environ) -> dict:
    """What this machine is, read off the machine. Anything that cannot be read is left empty.
    `host` is the whole host name: two machines whose names differ after the first dot keep a card each."""
    now = _session(run, env)
    desktop = now["XDG_CURRENT_DESKTOP"] or now["XDG_SESSION_DESKTOP"]
    session = now["XDG_SESSION_TYPE"]
    return {
        "host": socket.gethostname(),
        "system": _system(read),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "desktop": " on ".join(p for p in (desktop, session) if p),
        "shell": Path(env.get("SHELL", "")).name,
        "cpu": _cpu(read),
        "memory": _memory(read),
        "gpus": _gpus(run),
        "disks": _disks(run),
        "packages": _packages(run, wanted_packages(env)),
        "services": _services(run),
    }


def render(facts: dict) -> str:
    """The card as text: one line per fact, lists on their own lines. No date, so two runs on an
    unchanged machine give the same words."""
    host = facts["host"].split(".")[0]
    lines = [f"{host} is a computer running {facts['system']}." if facts.get("system") else f"{host} is a computer."]

    def one(label: str, value: str) -> None:
        if value:
            lines.append(f"{label}: {value}")

    def many(label: str, values: list[str]) -> None:
        if values:
            lines.append(f"{label}: " + "; ".join(values))

    one("Kernel", " ".join(p for p in (facts.get("kernel"), facts.get("arch")) if p))
    one("Desktop", facts.get("desktop", ""))
    one("Shell", facts.get("shell", ""))
    one("Processor", facts.get("cpu", ""))
    one("Memory", facts.get("memory", ""))
    many("Graphics", facts.get("gpus") or [])
    many("Disks", facts.get("disks") or [])
    many("Packages", facts.get("packages") or [])
    many("User services running", facts.get("services") or [])
    return "\n".join(lines)


def source_of(host: str) -> str:
    return f"device:{host}"


def write(settings: Settings, facts: dict, now: datetime | None = None) -> tuple[str, bool]:
    """Store the card, replacing the last one. Returns its source and whether anything was written:
    a card that says the same as the stored one is left alone."""
    from . import ingest, sync

    text = render(facts)
    sync.refuse_secret(text)
    source = source_of(facts["host"])
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]
    # Unchanged only if every piece of the same card is there: a write cut short leaves fewer.
    stored = [(r.get("device") or {}) for r in db.chunks(settings).find({"source": source}, {"_id": 0, "device": 1})]
    pieces = len(chunk.split(text))
    if len(stored) == pieces and all(d.get("hash") == digest and d.get("pieces") == pieces for d in stored):
        return source, False
    now = now or datetime.now(timezone.utc)
    ingest.store(settings, source, f"{facts['host'].split('.')[0]}: this machine, read {now:%Y-%m-%d}", text, TAGS,
                 extra={"device": {"hash": digest, "host": facts["host"], "pieces": pieces}})
    return source, True
