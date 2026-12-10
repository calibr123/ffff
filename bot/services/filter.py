"""Junk log filter: virtual machines, sandboxes and empty archives never reach a chat.

The first version only compared the hostname, and a test VM called `DESKTOP-9K2`
walked straight through. Detection is now multi-signal: the payload ships a
hardware fingerprint (CPU, GPU, system board, BIOS vendor, MAC, RAM, screen),
and an archive is additionally inspected — inside it, ``system/info.txt`` says
which machine produced the log and which files were actually taken.

Match rules are data, not code — ``VM_HOST_PATTERNS`` / ``VM_USER_PATTERNS`` in
the env extend the built-in lists without touching a release.
"""

from __future__ import annotations

import logging
import re
import zipfile
from pathlib import Path
from typing import Mapping

log = logging.getLogger("collector.filter")

# Hostname and account markers of hypervisors, sandboxes and analysis services.
# Lowercase substrings: any host that contains one of them is not a real victim.
VM_HOST_MARKERS: tuple[str, ...] = (
    "virtualbox",
    "vbox",
    "vmware",
    "qemu",
    "hyper-v",
    "hyperv",
    "parallels",
    "sandbox",
    "cuckoo",
    "any.run",
    "joesandbox",
    "virustotal",
    "virtual",
)

# Windows Sandbox ships this account, and every "quick VM" image reuses one of
# the generic ones. A real user account never looks like this.
VM_USER_MARKERS: tuple[str, ...] = (
    "wdagutilityaccount",
    "sandbox",
    "sandboxie",
    "vmuser",
    "vboxuser",
    "testuser",
)

# Hardware witnesses. A hostname is one registry write away from looking real;
# the graphics adapter and the system board are not. Covers VirtualBox
# (innotek), VMware, QEMU/KVM, Hyper-V, Xen, Parallels, Bochs and bhyve.
HARDWARE_MARKERS: tuple[str, ...] = (
    "virtualbox",
    "innotek",
    "vbox",
    "vmware",
    "qemu",
    "kvm",
    "hyper-v",
    "hyperv",
    "virtual machine",
    "virtual pc",
    "xen",
    "parallels",
    "bochs",
    "bhyve",
    "virtual cpu",
    "virtualbox graphics",
    "vmware svga",
    "red hat qxl",
    "microsoft hyper-v video",
)

# A bare Windows install and an RDP session also report a generic adapter, so
# these only count together with a small machine or a VM-looking host/user.
WEAK_HARDWARE_MARKERS: tuple[str, ...] = (
    "standard vga",
    "microsoft basic display",
)

# MAC OUI ranges that only hypervisors hand out.
VM_MAC_PREFIXES: tuple[str, ...] = (
    "08:00:27",  # VirtualBox
    "0a:00:27",  # VirtualBox host-only
    "00:0c:29",  # VMware
    "00:50:56",  # VMware
    "00:05:69",  # VMware
    "00:1c:14",  # VMware
    "52:54:00",  # QEMU / KVM
    "00:15:5d",  # Hyper-V
    "00:03:ff",  # Hyper-V
    "00:1c:42",  # Parallels
    "00:16:3e",  # Xen
    "00:0f:4b",  # Virtual Iron / Xen
)

# What a collection produces. A folder alone proves nothing — most collectors
# create their directory before they know if anything is inside — so the folder
# is only a hint and the actual files decide.
COLLECT_DIRS: tuple[str, ...] = (
    "browsers/",
    "firefox/",
    "wallets/",
    "exchanges/",
    "telegram/",
    "discord/",
    "steam/",
    "documents/",
)

SYSTEM_DIR = "system/"
INFO_MEMBER = "system/info.txt"

# Files a run writes about itself. Seeing only these means nothing was stolen.
META_NAMES: frozenset[str] = frozenset(
    {
        "report.txt",
        "run.txt",
        "index.txt",
        "profile.txt",
        "info.txt",
        "processes.txt",
        "clipboard.txt",
    }
)

MAX_MEMBERS = 5000
MAX_INFO_BYTES = 64 * 1024

# A VM usually sits on 2-4 GB with an 800x600 / 1024x768 desktop. Neither value
# alone is proof, both together are.
SMALL_RAM_GB = 3.1
SMALL_SCREEN = (1280, 800)

_RAM_RE = re.compile(r"([0-9]+(?:[.,][0-9]+)?)")
_SCREEN_RE = re.compile(r"(\d+)\s*x\s*(\d+)", re.IGNORECASE)


def _match(value: str, markers: tuple[str, ...]) -> bool:
    value = (value or "").strip().lower()
    return bool(value) and any(marker in value for marker in markers)


def _merged(custom: tuple[str, ...], builtin: tuple[str, ...]) -> tuple[str, ...]:
    """Custom env markers extend the built-ins instead of replacing them.

    Olivia's own test box is a new pattern; it must never switch off the
    VirtualBox/QEMU/Sandbox defaults that already work.
    """
    out: list[str] = []
    for marker in (*builtin, *custom):
        value = marker.strip().lower()
        if value and value not in out:
            out.append(value)
    return tuple(out)


def mac_is_vm(mac: str) -> bool:
    value = (mac or "").strip().lower().replace("-", ":")
    return any(value.startswith(prefix) for prefix in VM_MAC_PREFIXES)


def _ram_gb(value: str) -> float | None:
    found = _RAM_RE.search(value or "")
    if not found:
        return None
    try:
        return float(found.group(1).replace(",", "."))
    except ValueError:
        return None


def _screen(value: str) -> tuple[int, int] | None:
    found = _SCREEN_RE.search(value or "")
    if not found:
        return None
    return int(found.group(1)), int(found.group(2))


def is_vm(
    host: str,
    user: str,
    fields: Mapping[str, str] | None = None,
    *,
    hosts: tuple[str, ...] = (),
    users: tuple[str, ...] = (),
) -> str | None:
    """Why this beacon looks like a hypervisor, or None.

    Order matters: the strongest witness is reported first so ``collector.log``
    says something actionable.
    """
    fields = fields or {}

    if mac_is_vm(fields.get("mac", "")):
        return f"MAC гипервизора: {fields.get('mac')}"

    for key in ("board", "bios", "gpu", "cpu", "os"):
        value = fields.get(key, "")
        if _match(value, HARDWARE_MARKERS):
            return f"железо {key}={value!r}"

    host_vm = _match(host, _merged(hosts, VM_HOST_MARKERS))
    user_vm = _match(user, _merged(users, VM_USER_MARKERS))

    ram = _ram_gb(fields.get("ram", ""))
    screen = _screen(fields.get("screen", ""))
    small = (
        ram is not None
        and ram <= SMALL_RAM_GB
        and screen is not None
        and screen[0] <= SMALL_SCREEN[0]
        and screen[1] <= SMALL_SCREEN[1]
    )

    weak = None
    for key in ("gpu", "cpu", "board", "bios", "os"):
        value = fields.get(key, "")
        if _match(value, WEAK_HARDWARE_MARKERS):
            weak = f"{key}={value!r}"
            break

    if host_vm:
        return f"имя хоста {host!r}"
    if user_vm:
        return f"аккаунт {user!r}"
    if small:
        return f"маленькая машина: {ram:g} GB, {screen[0]}x{screen[1]}"
    if weak and ram is not None and ram <= SMALL_RAM_GB:
        # A real PC without GPU drivers looks the same, so a generic adapter is
        # only damning on a machine with test-box amounts of memory.
        return f"слабый адаптер {weak} при {ram:g} GB"

    return None


def read_info(archive: zipfile.ZipFile) -> dict[str, str]:
    """`system/info.txt` of a payload run, parsed into a fingerprint."""
    info = None
    for candidate in archive.infolist():
        if candidate.filename.replace("\\", "/").lower() == INFO_MEMBER:
            info = candidate
            break
    if info is None or info.file_size > MAX_INFO_BYTES:
        return {}
    try:
        blob = archive.read(info).decode("utf-8", "replace")
    except (OSError, RuntimeError, zipfile.BadZipFile):
        return {}

    out: dict[str, str] = {}
    for line in blob.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip().lower()
        if key in {"cpu", "gpu", "os", "ram", "board", "bios", "mac", "screen",
                   "hostname", "username", "uptime"}:
            out[key] = value.strip()[:160]
    if "hostname" in out:
        out.setdefault("host", out["hostname"])
    if "username" in out:
        out.setdefault("user", out["username"])
    return out


def stolen_files(archive: zipfile.ZipFile) -> list[str]:
    """Members that are actual loot, not a report a collector wrote about itself."""
    out: list[str] = []
    for info in archive.infolist():
        if info.is_dir() or info.file_size == 0:
            continue
        name = info.filename.replace("\\", "/")
        lower = name.lower()
        if lower.startswith(SYSTEM_DIR):
            continue
        if lower.rsplit("/", 1)[-1] in META_NAMES:
            continue
        out.append(lower)
        if len(out) >= 64:
            break
    return out


def archive_fingerprint(path: Path) -> dict[str, str]:
    try:
        with zipfile.ZipFile(path) as archive:
            return read_info(archive)
    except (zipfile.BadZipFile, OSError):
        return {}


def archive_is_useless(path: Path) -> bool:
    """True for an archive that carries no collected data at all.

    A corrupt zip counts as useless: forwarding an unreadable blob to an admin
    is worse than dropping it, and the collector already logs the reason.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if not infos:
                return True
            if len(infos) > MAX_MEMBERS:
                return False  # big enough to be real; never scan unbounded
            return not stolen_files(archive)
    except (zipfile.BadZipFile, OSError) as exc:
        log.warning("junk filter: %s не читается (%s)", path.name, exc)
        return True


def junk_reason(
    path: Path | None,
    host: str,
    user: str,
    *,
    fields: Mapping[str, str] | None = None,
    hosts: tuple[str, ...] = (),
    users: tuple[str, ...] = (),
    skip_vm: bool = True,
    skip_empty: bool = True,
    min_uptime: int = 0,
) -> str | None:
    """Why this log should be dropped, or None when it is worth a chat message."""
    fingerprint = dict(fields or {})

    if path is not None:
        # The archive knows its own machine even when the beacon was the old
        # shape (host + user only), so it fills in whatever the POST omitted.
        for key, value in archive_fingerprint(path).items():
            fingerprint.setdefault(key, value)
        host = host or fingerprint.get("host", "")
        user = user or fingerprint.get("user", "")

    if min_uptime > 0:
        raw = (fingerprint.get("uptime") or "").strip()
        if raw.isdigit() and int(raw) < min_uptime:
            # A sample executed seconds after boot is a scanner or a sandbox,
            # never a person clicking a file.
            return f"свежая загрузка: uptime={int(raw)}s < {min_uptime}s"

    if skip_vm:
        reason = is_vm(host, user, fingerprint, hosts=hosts, users=users)
        if reason:
            return f"виртуалка: {reason}"

    if skip_empty and path is not None and archive_is_useless(path):
        return "пустой архив: ни одного собранного файла"

    return None
