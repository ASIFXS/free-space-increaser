#!/usr/bin/env python3
"""Linux Drive Cleanup: see what fills your drive and clean it with clicks.

Start it:   python3 linux-drive-cleanup.py
It opens in your browser. It runs only on this computer, uses nothing but
Python's standard library, and sends nothing to the internet.

Made for Ubuntu, Debian, Mint, Fedora, RHEL, Arch, Manjaro and openSUSE. It finds
out which one you have, and you can choose it yourself in Settings.

How it stays safe
- The page can only ask for the actions written in this file. It can't send
  its own commands.
- Only this computer can connect, and only with the one-time key in the link
  that this program opens.
- Personal files go to the Trash, never straight to deletion.
- Docker data and software installed by hand can't go to the Trash. The page says so and asks first.
- Before a program is removed, a trial run shows what else would go with it. If
  that includes something Linux needs, nothing is removed.
- Steps that need administrator rights go through the normal system password
  window (pkexec). This program never sees your password.
"""
import argparse
import datetime
import fnmatch
import glob
import heapq
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.6"
HOME = os.path.realpath(os.path.expanduser("~"))
CACHE = os.path.join(HOME, ".cache")
DATA = os.environ.get("XDG_DATA_HOME") or os.path.join(HOME, ".local", "share")
TRASH = os.path.join(DATA, "Trash")
APP_ID = "linux-drive-cleanup"
IDLE_LIMIT = 15 * 60          # stop by itself after the page has been closed this long
MAX_FILES = 3000              # how many of the largest files the page lists
ENV = dict(os.environ, LC_ALL="C.UTF-8", LANG="C.UTF-8")

PAGE = r'''@@PAGE@@'''


# ---------------------------------------------------------------- helpers

def has(cmd):
    return shutil.which(cmd) is not None


def out(cmd, timeout=60, also_ok=()):
    """Run a read-only command. Returns its text, or None if it failed."""
    try:
        r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout, env=ENV)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 or r.returncode in also_ok else None


def du(paths):
    """Bytes on disk for the paths that exist."""
    paths = [p for p in paths if os.path.lexists(p)]
    if not paths:
        return 0
    try:
        r = subprocess.run(["du", "-scB1", "--"] + paths, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=ENV, timeout=600)
        return int(r.stdout.decode("utf-8", "replace").strip().splitlines()[-1].split()[0])
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def fmt(n):
    if n >= 1 << 30:                        # same units as lsblk
        return "%.1f GB" % (n / (1 << 30))
    if n >= 1 << 20:
        return "%d MB" % round(n / (1 << 20))
    return "%d KB" % round(n / 1024)


def to_bytes(text):
    """'1.2 GB' -> 1200000000"""
    m = re.match(r"([\d.]+)\s*([kKMGT]?)i?B?", (text or "").replace("\u00a0", " ").strip())
    if not m:
        return None
    return int(float(m.group(1)) * {"": 1, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}[m.group(2)])


def partition(path):
    """Size of the partition that holds path, as lsblk shows it. 0 = can't tell."""
    # Btrfs gives its folders a made-up device number, so ask for the mounted device second.
    for find in (lambda: os.stat(path).st_dev, lambda: os.stat(mount_of(path)[0]).st_rdev):
        try:
            dev = find()
            with open("/sys/dev/block/%d:%d/size" % (os.major(dev), os.minor(dev))) as f:
                return int(f.read()) * 512      # always counted in 512-byte blocks
        except (OSError, ValueError):
            continue
    return 0


def disk(path):
    s = os.statvfs(path)
    # The filesystem's own total leaves out its bookkeeping, a few GB less than lsblk shows.
    return {"total": max(partition(path), s.f_blocks * s.f_frsize), "used": (s.f_blocks - s.f_bfree) * s.f_frsize,
            "free": s.f_bavail * s.f_frsize}


def in_home(path):
    return path.startswith(HOME + os.sep)


def running(names):
    """Which of these program names are running now?"""
    found = set()
    for p in glob.glob("/proc/[0-9]*/comm"):
        try:
            with open(p) as f:
                c = f.read().strip()
        except OSError:
            continue
        if c in names:
            found.add(c)
    return found


def mount_of(path):
    """Device and mount options of the filesystem that holds path."""
    best, dev, opts = "", "", ""
    try:
        with open("/proc/self/mounts") as f:
            for line in f:
                p = line.split()
                m = p[1].replace("\\040", " ")
                if (path == m or path.startswith(m.rstrip("/") + "/")) and len(m) >= len(best):
                    best, dev, opts = m, p[0], p[3]
    except OSError:
        pass
    return dev, opts.split(",")


def mounts():
    """[(device, folder, type)] for everything mounted now."""
    try:
        with open("/proc/self/mounts") as f:
            return [(p[0], p[1].replace("\\040", " "), p[2]) for p in (line.split() for line in f) if len(p) > 2]
    except OSError:
        return []


def same_drive(a, b):
    """True when both folders share one filesystem. Btrfs splits a filesystem into parts that look separate."""
    if os.stat(a).st_dev == os.stat(b).st_dev:
        return True
    x, y = mount_of(a)[0], mount_of(b)[0]
    return x == y and x.startswith("/dev/")


def holds_mount(path):
    """True if another drive or network folder is connected somewhere inside. Never move or delete such a folder."""
    return any(folder == path or folder.startswith(path + "/") for _, folder, _ in mounts())


def mount_options(path):
    return mount_of(path)[1]


def tracks_use(path):
    """False when the drive is set to not record when files were last opened."""
    return "noatime" not in mount_options(path)


# ---------------------------------------------------------------- cleaners

def home(*parts):
    return os.path.join(HOME, *parts)


def ros_build():
    dirs = []
    for ws in glob.glob(glob.escape(HOME) + "/*_ws"):
        if os.path.isdir(os.path.join(ws, "src")):
            dirs += [os.path.join(ws, d) for d in ("build", "log") if os.path.isdir(os.path.join(ws, d))]
    return dirs


# Folders deleted without administrator rights. "busy": skip while these programs run.
FOLDERS = {
    "chrome": {"paths": lambda: [home(".cache", "google-chrome")], "busy": ["chrome"]},
    "chromium": {"paths": lambda: [home(".cache", "chromium"), home("snap", "chromium", "common", ".cache")],
                 "busy": ["chromium", "chromium-browse", "chrome"]},
    "firefox": {"paths": lambda: [home(".cache", "mozilla"), home("snap", "firefox", "common", ".cache")],
                "busy": ["firefox", "firefox-bin", "firefox-esr"]},
    "pkgcache": {"paths": lambda: [home(".cache", "pip"), home(".npm", "_cacache")]},
    "cpptools": {"paths": lambda: [home(".cache", "vscode-cpptools")], "busy": ["code"]},
    "thumbs": {"paths": lambda: [home(".cache", "thumbnails")]},
    "roslog": {"paths": lambda: [home(".ros", "log")], "busy": ["rosmaster", "roscore", "roslaunch", "ros2"]},
    "aur": {"paths": lambda: [home(".cache", "yay"), home(".cache", "paru")], "busy": ["yay", "paru", "makepkg"]},
    "aimodels": {"paths": lambda: [home(".cache", "huggingface", "hub"), home(".cache", "huggingface", "datasets"),
                                   home(".cache", "torch")]},
    "rosbuild": {"paths": ros_build},
    "gazebo": {"paths": lambda: [home(".gazebo", "models"), home(".gz", "fuel"), home(".ignition", "fuel")]},
}

# Fixed commands that need administrator rights.
ROOT_CMDS = {
    "crash": "find /var/crash /var/lib/systemd/coredump -mindepth 1 -delete 2>/dev/null; true",
}

ORDER = ["chrome", "chromium", "firefox", "syscache", "aur", "journal", "snapold", "pkgcache", "cpptools", "thumbs", "roslog",
         "crash", "trash", "autoremove", "dockerimg", "dockerbuild", "conda", "flatpak", "aimodels", "rosbuild",
         "gazebo"]

TITLES = {
    "chrome": "Chrome cache", "chromium": "Chromium cache", "firefox": "Firefox cache",
    "syscache": "Downloaded package files", "aur": "AUR build files", "journal": "Old system logs", "snapold": "Old snap versions",
    "pkgcache": "pip and npm downloads", "cpptools": "VS Code C++ index", "thumbs": "Image thumbnails",
    "roslog": "ROS logs", "crash": "Crash reports", "trash": "Trash", "autoremove": "Unused packages and old kernels",
    "dockerimg": "Docker images", "dockerbuild": "Docker build cache", "conda": "Conda downloads",
    "flatpak": "Unused Flatpak runtimes", "aimodels": "AI models and datasets", "rosbuild": "ROS build files",
    "gazebo": "Gazebo models",
}


def old_snaps():
    """Disabled snap revisions whose snap also has an active revision."""
    text = out(["snap", "list", "--all"]) if has("snap") else None
    active, old = set(), []
    for line in (text or "").splitlines()[1:]:
        p = line.split()
        if len(p) < 6 or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", p[0]) or not re.fullmatch(r"x?\d+", p[2]):
            continue
        if "disabled" in p[-1]:
            old.append((p[0], p[2]))
        else:
            active.add(p[0])
    return [x for x in old if x[0] in active]


def docker_size(kind):
    text = out(["docker", "system", "df", "--format", "{{.Type}}|{{.Reclaimable}}"])
    if text is None:
        return None
    for line in text.splitlines():
        t, _, r = line.partition("|")
        if t == kind:
            return to_bytes(r)
    return 0


def conda_bin():
    c = shutil.which("conda")
    for p in (home("miniconda3", "bin", "conda"), home("anaconda3", "bin", "conda"), home("miniforge3", "bin", "conda")):
        c = c or (p if os.path.exists(p) else None)
    return c


def measure(cid):
    """How much one item would free. size None = can't tell, off = can't be cleaned here."""
    if cid == "aur" and system().key != "pacman":
        return {"size": 0, "na": True}
    if cid in FOLDERS:
        spec = FOLDERS[cid]
        busy = running(spec.get("busy", []))
        return {"size": du(spec["paths"]()), "busy": bool(busy)}
    if cid == "trash":
        return {"size": du([os.path.join(TRASH, d) for d in ("files", "info", "expunged")])}
    if cid == "syscache":
        now = system()
        return {"size": now.cache_size()} if now.cache_cmd else {"size": 0, "na": True}
    if cid == "journal":
        if not os.path.isdir("/var/log/journal"):
            return {"size": 0}
        n = du(["/var/log/journal"])
        return {"size": None if n is None else max(0, n - SETTINGS["keepLogs"] * (1 << 20))}
    if cid == "crash":
        return {"size": du(["/var/crash", "/var/lib/systemd/coredump"])}
    if cid == "snapold":
        if not has("snap"):
            return {"size": 0, "na": True}
        n = 0
        for name, rev in old_snaps():
            try:
                n += os.stat("/var/lib/snapd/snaps/%s_%s.snap" % (name, rev)).st_size
            except OSError:
                pass
        return {"size": n}
    if cid == "autoremove":
        now = system()
        if not now.tool:
            return {"size": 0, "na": True}
        names = now.unneeded()
        if names is None:
            return {"size": None, "off": "%s has a problem and may need a repair first." % now.tool}
        STATE["unneeded"] = (now.key, names)
        found = now.details(names)
        bad = sorted(n for n, d in found.items() if d[1])
        r = {"size": sum(d[0] for d in found.values()), "list": names}
        if bad:
            r["off"] = "Left alone, because it includes " + ", ".join(bad[:3]) + "."
        return r
    if cid in ("dockerimg", "dockerbuild"):
        if not has("docker"):
            return {"size": 0, "na": True}
        n = docker_size("Images" if cid == "dockerimg" else "Build Cache")
        return {"size": n} if n is not None else {"size": None, "off": "Your user can't use Docker directly. Open Docker in the Everything tab to see it with your password."}
    if cid == "conda":
        return {"size": du([home(d, "pkgs") for d in ("miniconda3", "anaconda3", "miniforge3", ".conda")])
                if conda_bin() else 0, "na": not conda_bin()}
    if cid == "flatpak":
        return {"size": None} if has("flatpak") else {"size": 0, "na": True}
    raise KeyError(cid)


def places(cid):
    """Where an item is on this computer."""
    if cid in FOLDERS:
        found = FOLDERS[cid]["paths"]()
    elif cid == "syscache":
        found = system().cache_places()
    elif cid == "conda":
        found = [home(d, "pkgs") for d in ("miniconda3", "anaconda3", "miniforge3", ".conda")]
    else:
        found = {"trash": [TRASH], "journal": ["/var/log/journal"], "crash": ["/var/crash", "/var/lib/systemd/coredump"],
                 "snapold": ["/var/lib/snapd/snaps"], "dockerimg": ["/var/lib/docker"], "dockerbuild": ["/var/lib/docker"],
                 "flatpak": ["/var/lib/flatpak"]}.get(cid, [])
    return [p.rstrip("/") for p in found if os.path.isdir(p)]


def show_in_files(path):
    """Open the person's file manager with this item selected, or at least open the folder it is in."""
    if not os.path.isabs(path) or os.path.normpath(path) != path or not os.path.lexists(path):
        raise Refused("%s isn't there any more. Scan again." % path)
    folder = os.path.dirname(path)
    if not os.access(folder, os.R_OK | os.X_OK):
        raise Refused("Only the administrator can open %s, so your file manager can't show it." % folder)
    uri, name, spot = "file://" + urllib.parse.quote(os.fsencode(path)), "org.freedesktop.FileManager1", "/org/freedesktop/FileManager1"
    for cmd in (["gdbus", "call", "--session", "--dest", name, "--object-path", spot, "--method", name + ".ShowItems",
                 "['%s']" % uri, ""],
                ["dbus-send", "--session", "--print-reply", "--dest=" + name, spot, name + ".ShowItems",
                 "array:string:" + uri, "string:"]):
        if has(cmd[0]) and out(cmd, 15) is not None:
            return {"how": "item"}
    if not has("xdg-open"):
        raise Refused("No file manager was found. The item is at %s" % path)
    subprocess.Popen(["xdg-open", folder], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"how": "folder"}


# ---------------------------------------------------------------- packages: what is the same on every Linux

PROTECTED = [
    # the base system and its package tools
    "apt", "dpkg", "rpm", "rpm-*", "dnf", "dnf5", "dnf-*", "yum", "libdnf*", "zypper", "libzypp", "pacman", "pacman-mirrorlist",
    "*-keyring", "base", "filesystem", "setup", "sudo", "bash", "coreutils*", "util-linux*", "shadow*", "pam", "init",
    "systemd", "systemd-*", "udev", "libc6", "glibc", "glibc-*", "python3", "python3-minimal", "python", "dbus", "dbus-*",
    "pkexec", "polkit", "polkit-*", "polkitd", "policykit-1", "policykit-desktop-privileges", "selinux-policy*",
    "*-release", "*-release-*", "openSUSE-*", "patterns-base-*", "patterns-gnome-*", "patterns-kde-*",
    # starting up: kernels, firmware, boot loader, drives
    "grub*", "shim*", "efibootmgr", "dracut*", "mkinitcpio*", "initramfs-tools*", "kernel", "kernel-*", "linux", "linux-lts*",
    "linux-zen*", "linux-hardened*", "linux-cachyos*", "linux[0-9]*", "linux-generic*", "linux-image-generic*",
    "linux-firmware*", "*-ucode", "microcode_ctl", "cryptsetup*", "lvm2", "zfsutils-linux", "btrfs-progs", "btrfsprogs",
    "e2fsprogs", "xfsprogs", "snapper",
    # network, sound, Bluetooth
    "network-manager", "NetworkManager", "NetworkManager-*", "networkmanager", "netplan.io", "wpasupplicant",
    "wpa_supplicant", "iwd", "openssh-server", "bluez", "pipewire", "pipewire-*", "wireplumber", "pulseaudio",
    # the desktop and graphics driver
    "ubuntu-desktop*", "ubuntu-minimal", "ubuntu-standard", "ubuntu-session", "ubuntu-server*", "ubuntu-release-upgrader*",
    "kubuntu-desktop*", "xubuntu-desktop*", "lubuntu-desktop*", "ubuntu-mate-desktop*", "ubuntu-budgie-desktop*",
    "ubuntu-unity-desktop*", "mint-meta-*", "pop-desktop*", "elementary-desktop*", "task-*desktop*", "manjaro-system",
    "gnome-shell", "gnome-session*", "gnome-core", "mutter*", "gdm", "gdm3", "lightdm", "sddm", "plasma-desktop",
    "plasma-workspace", "plasma6-desktop", "plasma6-workspace", "kwin", "kwin-*", "kwin6", "cinnamon", "xfce4",
    "xfce4-session", "sway", "hyprland", "xorg", "xorg-server", "xorg-x11-server-*", "xserver-xorg", "xserver-xorg-core",
    "xwayland", "xorg-xwayland", "nvidia", "nvidia-lts", "nvidia-open*", "nvidia-dkms*", "nvidia-utils", "nvidia-driver-*",
    "linux-modules-nvidia-*", "akmod-nvidia*", "xorg-x11-drv-nvidia*", "snapd", "flatpak",
]
BIN_DIRS = ("/usr/bin/", "/bin/", "/usr/sbin/", "/sbin/", "/usr/games/", "/usr/local/bin/")
PKG_NAME = re.compile(r"[A-Za-z0-9@_][A-Za-z0-9@._+:~^-]*")


def is_protected(name, extra=()):
    if name.startswith("linux-") and name.endswith(os.uname().release):
        return True
    return any(fnmatch.fnmatchcase(name, p) for p in PROTECTED) or any(fnmatch.fnmatchcase(name, p) for p in extra)


def quoted(names):
    return " ".join(shlex.quote(n) for n in names)


class System:
    """Works on any Linux: caches, files, snap and Flatpak. Knows no system packages."""
    key, tool, label = "other", None, "Other Linux"
    pkexec_help = "Install the polkit package of your system."
    cache_cmd = None

    def packages(self):
        """[{id, name, ver, size, about, files, when, manual, locked, needed}]"""
        return []

    def closure(self, ids):
        """Every package that would go if these are removed. None = the package tool refuses."""
        return None

    def remove_cmds(self, chosen, full):
        return []

    def unneeded(self):
        """Packages nothing needs any more. None = can't tell."""
        return []

    def unneeded_cmds(self, names):
        return self.remove_cmds(names, names)

    def details(self, ids):
        """{id: (bytes, locked)} for installed packages."""
        ids = set(ids)
        return {p["id"]: (p["size"], p["locked"]) for p in self.packages() if p["id"] in ids}

    def cache_places(self):
        return []

    def cache_size(self):
        return du(self.cache_places())


class Apt(System):
    key, tool, label = "apt", "apt", "Ubuntu, Debian, Mint"
    pkexec_help = "Install it with: sudo apt install pkexec"
    run = "/usr/bin/env DEBIAN_FRONTEND=noninteractive LC_ALL=C.UTF-8 apt-get -y -o DPkg::Lock::Timeout=60"
    cache_cmd = "apt-get clean"

    def cache_places(self):
        return ["/var/cache/apt/archives"]

    def rows(self, names=()):
        fields = ["binary:Package", "Version", "Installed-Size", "Essential", "Protected", "Priority",
                  "db:Status-Status", "Pre-Depends", "Depends", "Provides", "binary:Summary"]
        text = out(["dpkg-query", "-W", "-f", "\\t".join("${%s}" % f for f in fields) + "\\n"] + sorted(names))
        for line in (text or "").splitlines():
            p = line.split("\t")
            if len(p) == len(fields) and p[6] == "installed":
                locked = "yes" in (p[3], p[4]) or p[5] in ("required", "important") or is_protected(p[0].split(":")[0])
                yield p, locked

    def details(self, ids):
        return {p[0]: (int(p[2] or 0) * 1024, locked) for p, locked in self.rows(ids)} if ids else {}

    @staticmethod
    def depends(text):
        return {m.split(":")[0] for m in re.findall(r"(?:^|[,|]\s*)([a-z0-9][a-z0-9+.:-]+)", text)}

    def packages(self):
        manual = set((out(["apt-mark", "showmanual"]) or "").split())
        raw, needed, provides, result = list(self.rows()), {}, {}, []
        for p, _ in raw:
            for v in self.depends(p[9]):
                provides.setdefault(v, set()).add(p[0].split(":")[0])
        for p, _ in raw:
            me = p[0].split(":")[0]
            for d in self.depends(p[7] + ", " + p[8]):
                for target in {d} | provides.get(d, set()):
                    if target != me:
                        needed.setdefault(target, set()).add(me)
        for p, locked in raw:
            name, files, when = p[0].split(":")[0], [], 0
            for lst in ("/var/lib/dpkg/info/%s.list" % p[0], "/var/lib/dpkg/info/%s.list" % name):
                try:
                    with open(lst, errors="replace") as f:
                        files = f.read().splitlines()
                    when = os.stat(lst).st_mtime
                    break
                except OSError:
                    continue
            result.append({"id": p[0], "name": name, "ver": p[1], "size": int(p[2] or 0) * 1024, "about": p[10],
                           "files": files, "when": when, "manual": p[0] in manual or name in manual, "locked": locked,
                           "needed": len(needed.get(name, ()))})
        return result

    def simulate(self, args):
        text = out(["apt-get", "-s", "-o", "Debug::NoLocking=1"] + args, 120)
        if text is None or re.search(r"^Inst ", text, re.M):     # a removal must never install something else
            return None
        return {n for n in re.findall(r"^(?:Remv|Purg) (\S+)", text, re.M) if PKG_NAME.fullmatch(n)}

    def closure(self, ids):
        return self.simulate(["remove", "--"] + sorted(ids))

    def unneeded(self):
        sim = self.simulate(["autoremove"])
        return None if sim is None else sorted(sim)

    def remove_cmds(self, chosen, full):
        return [self.run + " remove -- " + quoted(chosen)]

    def unneeded_cmds(self, names):
        return [self.run + " autoremove"]


class Rpm(System):
    """What Fedora and openSUSE share: the rpm database. The removal itself goes through dnf or zypper."""

    def protected_names(self):
        return []

    def table(self, tag):
        """{package id: set of values} for a repeated rpm tag."""
        found = {}
        text = out(["rpm", "-qa", "--qf", "[%{=NAME}.%{=ARCH}\\t%{" + tag + "}\\n]"], 180)
        for line in (text or "").splitlines():
            pid, _, value = line.partition("\t")
            found.setdefault(pid, []).append(value)
        return found

    def basics(self):
        text = out(["rpm", "-qa", "--qf", "%{NAME}\\t%{ARCH}\\t%{VERSION}-%{RELEASE}\\t%{LONGSIZE}\\t%{INSTALLTIME}\\t%{SUMMARY}\\n"])
        extra = self.protected_names()
        for line in (text or "").splitlines():
            p = line.split("\t", 5)
            if len(p) == 6 and p[0] != "gpg-pubkey" and PKG_NAME.fullmatch(p[0]):
                yield p, is_protected(p[0], extra)

    def details(self, ids):
        found = {}
        for p, locked in self.basics():
            pid = p[0] + "." + p[1]
            if pid in ids:
                found[pid] = (found.get(pid, (0, 0))[0] + int(p[3] or 0), locked)
        return found

    def packages(self):
        manual, files = self.manual(), self.table("FILENAMES")
        requires, providers, needed, result = self.table("REQUIRENAME"), {}, {}, {}
        for pid, names in self.table("PROVIDENAME").items():
            for n in names:
                providers.setdefault(n, set()).add(pid)
        wanted = {r for rs in requires.values() for r in rs if r.startswith("/")}
        for pid, names in files.items():
            for n in wanted.intersection(names):
                providers.setdefault(n, set()).add(pid)
        for pid, names in requires.items():
            for n in set(names):
                for target in providers.get(n, ()):
                    if target != pid:
                        needed.setdefault(target, set()).add(pid)
        for p, locked in self.basics():
            pid, size, when = p[0] + "." + p[1], int(p[3] or 0), int(p[4] or 0)
            if pid in result:                    # several versions side by side, such as kernels
                result[pid]["size"] += size
                continue
            result[pid] = {"id": pid, "name": p[0], "ver": p[2], "size": size, "about": p[5], "files": files.get(pid, []),
                           "when": when, "manual": manual is None or pid in manual, "locked": locked,
                           "needed": len(needed.get(pid, ()))}
        return list(result.values())

    def closure(self, ids):
        """rpm's own trial removal names what still needs these. Add that and ask again until nothing does."""
        by_nevra = {"%s-%s.%s" % (p[0], p[2], p[1]): p[0] + "." + p[1] for p, _ in self.basics()}
        full = set(ids)
        for _ in range(200):
            try:
                r = subprocess.run(["rpm", "-e", "--test", "--allmatches", "--"] + sorted(full), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=ENV, timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                return None
            if r.returncode == 0:
                return full
            more = set()
            for n in re.findall(r"is needed by \(installed\) (\S+)", r.stdout.decode("utf-8", "replace")):
                pid = by_nevra.get(re.sub(r"-\d+:", "-", n))
                if pid:
                    more.add(pid)
            if not more - full:
                return None
            full |= more
        return None

    def remove_cmds(self, chosen, full):
        # rpm checks once more, as administrator, that this exact list can go without anything else
        return ["rpm -e --test --allmatches -- %s && %s %s" % (quoted(full), self.remover, quoted(full))]


class Dnf(Rpm):
    key, tool, label = "dnf", "dnf", "Fedora, RHEL, Rocky, AlmaLinux"
    pkexec_help = "Install it with: sudo dnf install polkit"
    cache_cmd = "dnf clean all"
    remover = "dnf -y --setopt=clean_requirements_on_remove=False remove"

    def query(self, what):
        text = out(["dnf", "-q", "--disablerepo=*", "repoquery", what, "--qf", "%{name}.%{arch}\\n"], 180)
        return None if text is None else {n for n in text.replace("\\n", "\n").split() if PKG_NAME.fullmatch(n)}

    def manual(self):
        return self.query("--userinstalled")

    def unneeded(self):
        names = self.query("--unneeded")
        return None if names is None else sorted(names)

    def cache_places(self):
        return ["/var/cache/dnf", "/var/cache/libdnf5"]

    def protected_names(self):
        names = []
        for path in glob.glob("/etc/dnf/protected.d/*.conf") + glob.glob("/usr/share/dnf5/libdnf.conf.d/*protected*"):
            try:
                with open(path) as f:
                    names += re.findall(r"^[\w.+*-]+$", f.read(), re.M)
            except OSError:
                pass
        return names


class Zypper(Rpm):
    key, tool, label = "zypper", "zypper", "openSUSE"
    pkexec_help = "Install it with: sudo zypper install polkit"
    cache_cmd = "zypper --non-interactive clean --all"
    remover = "zypper --non-interactive --no-refresh remove --no-clean-deps"

    def manual(self):
        try:
            with open("/var/lib/zypp/AutoInstalled") as f:
                auto = {l.strip() for l in f if l.strip() and not l.startswith("#")}
        except OSError:
            return None
        return {p[0] + "." + p[1] for p, _ in self.basics() if p[0] not in auto}

    def unneeded(self):
        text = out(["zypper", "--non-interactive", "--no-refresh", "packages", "--unneeded"], 180, range(100, 107))   # 100 to 106 are notes, not failures
        if text is None:
            return None
        names = set()
        for line in text.splitlines():
            p = [c.strip() for c in line.split("|")]
            if len(p) == 5 and p[0].startswith("i") and PKG_NAME.fullmatch(p[2]):
                names.add(p[2] + "." + p[4])
        return sorted(names)

    def cache_places(self):
        return ["/var/cache/zypp"]


class Pacman(System):
    key, tool, label = "pacman", "pacman", "Arch, Manjaro, EndeavourOS"
    pkexec_help = "Install it with: sudo pacman -S polkit"
    cache_cmd = "pacman -Sc --noconfirm"
    DB = "/var/lib/pacman/local"

    @staticmethod
    def fields(path):
        data, key = {}, None
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f.read().splitlines():
                    if re.fullmatch(r"%[A-Z0-9]+%", line):
                        key = line.strip("%")
                        data[key] = []
                    elif line and key:
                        data[key].append(line)
        except OSError:
            pass
        return data

    def cache_places(self):
        text = out(["pacman-conf", "CacheDir"]) if has("pacman-conf") else None
        return [d for d in (text or "/var/cache/pacman/pkg/").splitlines() if d.startswith("/")]

    def cache_size(self):
        """Only package files that aren't the installed version: pacman -Sc keeps those."""
        kept, size = {e for e in os.listdir(self.DB)} if os.path.isdir(self.DB) else set(), 0
        for d in self.cache_places():
            try:
                for e in os.scandir(d):
                    m = re.match(r"(.+)-[^-]+\.pkg\.tar(\.\w+)?(\.sig)?$", e.name)
                    if m and m.group(1) not in kept and e.is_file(follow_symlinks=False):
                        size += e.stat().st_blocks * 512
            except OSError:
                continue
        return size

    def packages(self):
        bare = lambda d: re.split(r"[<>=:]", d)[0].strip()
        raw = {}
        for d in os.listdir(self.DB) if os.path.isdir(self.DB) else []:
            info = self.fields(os.path.join(self.DB, d, "desc"))
            if info.get("NAME") and PKG_NAME.fullmatch(info["NAME"][0]):
                info["files"] = ["/" + f for f in self.fields(os.path.join(self.DB, d, "files")).get("FILES", ())]
                raw[info["NAME"][0]] = info
        providers, needed = {n: {n} for n in raw}, {}
        for n, info in raw.items():
            for v in info.get("PROVIDES", ()):
                providers.setdefault(bare(v), set()).add(n)
        for n, info in raw.items():
            for d in info.get("DEPENDS", ()):
                for target in providers.get(bare(d), ()):
                    if target != n:
                        needed.setdefault(target, set()).add(n)
        base = {bare(d) for d in raw.get("base", {}).get("DEPENDS", ())}
        one = lambda info, k, default="": (info.get(k) or [default])[0]
        return [{"id": n, "name": n, "ver": one(i, "VERSION"), "size": int(one(i, "SIZE", 0)), "about": one(i, "DESC"),
                 "files": i["files"], "when": int(one(i, "INSTALLDATE", 0)), "manual": one(i, "REASON", "0") == "0",
                 "locked": n in base or is_protected(n), "needed": len(needed.get(n, ()))} for n, i in raw.items()]

    def trial(self, flags, names):
        text = out(["pacman", flags, "--print-format", "%n", "--"] + sorted(names))
        return None if text is None else {n for n in text.split() if PKG_NAME.fullmatch(n)}

    def closure(self, ids):
        return self.trial("-Rcp", ids)

    def unneeded(self):
        names = (out(["pacman", "-Qdtq"]) or "").split()
        if not names:
            return []
        full = self.trial("-Rsp", names)
        return None if full is None else sorted(full)

    def remove_cmds(self, chosen, full):
        return ["pacman -R --noconfirm -- " + quoted(full)]      # pacman stops if anything else needs these


SYSTEMS = {c.key: c() for c in (Apt, Dnf, Pacman, Zypper, System)}
FAMILY = {"debian": "apt", "ubuntu": "apt", "fedora": "dnf", "rhel": "dnf", "centos": "dnf", "arch": "pacman",
          "suse": "zypper", "opensuse": "zypper", "sles": "zypper"}


def os_release():
    try:
        with open("/etc/os-release") as f:
            return {k: v.strip().strip("\"'") for k, _, v in (line.partition("=") for line in f if "=" in line)}
    except OSError:
        return {}


def here(key):
    """Can this system's package tool be used on this computer?"""
    if key == "other":
        return True
    if os.path.exists("/run/ostree-booted") or os_release().get("ID") == "steamos":
        return False                             # the system part is read-only there
    return has(SYSTEMS[key].tool) and (has("rpm") or key not in ("dnf", "zypper"))


def detect():
    rel = os_release()
    for word in [rel.get("ID", "")] + rel.get("ID_LIKE", "").split():
        key = FAMILY.get(word) or FAMILY.get(word.split("-")[0])
        if key and here(key):
            return key
    return "other"


def system():
    key = SETTINGS["system"]
    return SYSTEMS[key if key in SYSTEMS and here(key) else detect()]


# ---------------------------------------------------------------- settings

CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "linux-drive-cleanup", "settings.json")
CHOICES = {"system": ["auto"] + list(SYSTEMS), "fileMonths": [3, 6, 12, 24], "progMonths": [1, 3, 6, 12],
           "keepLogs": [50, 200, 500, 1000], "theme": ["auto", "light", "dark"]}
DEFAULTS = {"system": "auto", "fileMonths": 6, "progMonths": 3, "keepLogs": 200, "theme": "auto", "skip": []}
SETTINGS = dict(DEFAULTS)


def good_settings(data):
    """Keeps only known names with allowed values."""
    good = {k: data[k] for k, allowed in CHOICES.items() if data.get(k) in allowed and not isinstance(data.get(k), bool)}
    if isinstance(data.get("skip"), list):
        good["skip"] = [i for i in ORDER if i in data["skip"]]
    return good


def load_settings():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            data = json.load(f)
        SETTINGS.update(good_settings(data) if isinstance(data, dict) else {})
    except (OSError, ValueError):
        pass


def save_settings(data):
    good = good_settings(data)
    if good.get("system") and good["system"] != "auto" and not here(good["system"]):
        raise Refused("%s isn't on this computer, so that choice can't work here." % SYSTEMS[good["system"]].tool)
    SETTINGS.update(good)
    os.makedirs(os.path.dirname(CONFIG), exist_ok=True)
    with open(CONFIG + ".new", "w", encoding="utf-8") as f:
        json.dump(SETTINGS, f, indent=2)
    os.replace(CONFIG + ".new", CONFIG)


# ---------------------------------------------------------------- programs

def usage(paths, installed):
    """(last opened or None, True if this can be known)"""
    last = 0
    for p in paths:
        try:
            last = max(last, os.stat(p).st_atime)
        except OSError:
            pass
    if not last:
        return None, False
    return (last if last > installed + 86400 else None), True


def list_programs():
    rows, tracked, now, owned = [], tracks_use("/usr"), system(), {}
    for p in now.packages():
        files = p.pop("files")
        for x in files:
            if x.startswith(HAND_PLACES) and x not in owned:
                owned[x] = p["name"]
        bins = [x for x in files if x.startswith(BIN_DIRS) and not x.endswith("/")]
        app = any(x.startswith("/usr/share/applications/") and x.endswith(".desktop") for x in files)
        last, known = usage(bins, p["when"]) if tracked else (None, False)
        p.update(src="pkg", kind="app" if app else "tool" if bins else "part", since=p.pop("when"), last=last, known=known)
        rows.append(p)
    if has("snap"):
        for line in (out(["snap", "list"]) or "").splitlines()[1:]:
            p = line.split()
            if len(p) < 6 or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", p[0]):
                continue
            size, when = 0, 0
            try:
                st = os.stat("/var/lib/snapd/snaps/%s_%s.snap" % (p[0], p[2]))
                size, when = st.st_size, st.st_mtime
            except OSError:
                pass
            part = p[0] in ("snapd", "bare", "firmware-updater", "snapd-desktop-integration") or \
                re.search(r"\b(base|core|snapd|kernel|gadget)\b", p[-1]) or \
                re.match(r"(core\d*|gnome-\d|gtk-common|mesa-|kf\d|cups$)", p[0])
            rows.append({"id": p[0], "src": "snap", "name": p[0], "ver": p[1], "size": size, "about": "Snap app",
                         "kind": "part" if part else "app", "manual": not part, "locked": bool(part), "needed": 0,
                         "since": when, "last": None, "known": False})
    if has("flatpak"):
        for scope in ("user", "system"):
            text = out(["flatpak", "list", "--app", "--" + scope, "--columns=application,name,version,size"])
            for line in (text or "").splitlines():
                p = (line.split("\t") + ["", "", ""])[:4]
                if re.fullmatch(r"[A-Za-z0-9_.-]+", p[0]) and "." in p[0]:
                    rows.append({"id": scope + "/" + p[0], "src": "flatpak", "name": p[1] or p[0], "ver": p[2],
                                 "size": to_bytes(p[3]) or 0, "about": "Flatpak app", "kind": "app", "manual": True,
                                 "locked": False, "needed": 0, "since": 0, "last": None, "known": False})
    STATE["programs"] = {(r["src"], r["id"]): r for r in rows}
    STATE["owned"] = owned if now.tool else None
    return {"rows": rows, "tracked": tracked, "system": now.key, "opt": sorted({top_place(x) for x in owned} - {""})}


def preview_removal(items):
    """What would really be removed for this selection."""
    chosen = [STATE["programs"][k] for k in items]
    pkgs = sorted(r["id"] for r in chosen if r["src"] == "pkg")
    extra, blocked = [], [r["name"] for r in chosen if r["locked"]]
    size = sum(r["size"] for r in chosen if r["src"] != "pkg")
    if pkgs and not blocked:
        now = system()
        full = now.closure(pkgs)
        if full is None:
            return {"error": "%s won't remove this selection. Linux may need part of it, or %s may need a repair first."
                             % (now.tool, now.tool)}
        found = now.details(full)
        blocked = sorted(n for n, d in found.items() if d[1])
        extra = sorted(full - set(pkgs))
        size += sum(d[0] for d in found.values())
        STATE["sim"] = (now.key, pkgs, sorted(full))
    return {"extra": extra, "blocked": blocked, "size": size, "names": [r["name"] for r in chosen]}


# ---------------------------------------------------------------- personal files

TYPES = {
    "video": "mp4 mkv mov avi webm m4v wmv flv mpg mpeg",
    "photo": "jpg jpeg png gif webp heic tif tiff bmp svg raw cr2 nef arw dng psd xcf",
    "audio": "mp3 wav flac m4a ogg opus aac",
    "document": "pdf doc docx odt xls xlsx ods ppt pptx odp txt md csv epub tex rtf",
    "installer": "deb iso run appimage img exe msi rpm dmg apk",
    "archive": "zip tar gz tgz xz bz2 7z rar zst",
    "recording": "bag mcap db3 pcd ply las laz",
    "model": "pt pth onnx safetensors gguf ckpt h5 weights engine",
}
EXT = {e: t for t, exts in TYPES.items() for e in exts.split()}
APP_DIRS = {"node_modules", "__pycache__", "snap", "miniconda3", "anaconda3", "miniforge3", "venv", "site-packages"}


class Scan:
    """Walks the home folder (a size tree for the map, and the largest personal files), then the rest of the drive."""

    def __init__(self):
        self.seen, self.bytes, self.done, self.error, self.result = 0, 0, False, None, None
        self.sizes, self.hidden, self.links, self.finished, self.system_rows = {}, [], set(), False, []
        self.lock, self.looked, self.inside = threading.Lock(), False, {}
        self.closed = set()

    def run(self):
        try:
            self.heap, self.n, self.skip = [], 0, set()
            self.allow(HOME)
            tree = self.walk(HOME, "", False)
            self.collect(tree, HOME)
            limit = max(tree["s"] * 0.002, 1)
            self.prune(tree, limit)
            files = [f[2] for f in sorted(self.heap, key=lambda x: (-x[0], x[1]))]
            STATE["files"] = {f["p"] for f in files}
            self.result = {"tree": tree, "files": files, "tracked": tracks_use(HOME), "home": HOME, "count": self.n}
        except Exception as e:  # shown on the page
            self.error = str(e)
        self.done = True
        try:
            if not self.error:
                self.rest()
        except Exception as e:
            self.error = str(e)
        self.finished = True

    def allow(self, top):
        """Stay on the filesystem of top. Mounted folders are skipped, except the parts of one Btrfs filesystem."""
        device = mount_of(top)[0]
        self.devs, self.stops = {os.stat(top).st_dev}, set()
        for dev, folder, kind in mounts():
            try:
                if kind == "btrfs" and dev == device:
                    self.devs.add(os.stat(folder).st_dev)
                elif folder != top:
                    self.stops.add(folder)
            except OSError:
                self.stops.add(folder)

    def collect(self, tree, path):
        """Remember the size of every folder over 1 MB."""
        stack = [(tree, path)]
        while stack:
            node, path = stack.pop()
            if node["s"] >= 1000000:
                self.sizes[path] = node["s"]
                stack += [(c, os.path.join(path, c["n"])) for c in node["c"] if "f" not in c]

    def add(self, path, size):
        """Change the size of a folder and of everything it is in."""
        with self.lock:
            self.sizes[path] = max(0, self.sizes.get(path, 0) + size)
            while path != "/":
                path = os.path.dirname(path)
                self.sizes[path] = max(0, self.sizes.get(path, 0) + size)

    def rest(self):
        self.allow("/")
        self.skip = {HOME}
        size = self.sizes.get(HOME, 0)
        self.collect(self.walk("/", "", True), "/")
        if same_drive(HOME, "/"):
            self.sizes[HOME] = 0
            self.add(HOME, size)
        self.system_rows = system_rows(self.sizes)
        text = out(["docker"] + DF, 45) if has("docker") else None
        if text:
            STATE["docker"]["rows"] = docker_rows(text)

    def walk(self, path, name, app):
        node = {"n": name, "s": 0, "c": []}
        if app:
            node["a"] = 1
        stack = [(path, node, app)]
        order = []
        while stack:
            path, node, app = stack.pop()
            order.append(node)
            try:
                entries = list(os.scandir(path))
            except OSError:
                self.hidden.append(path)
                continue
            if not app and any(e.name == "pyvenv.cfg" for e in entries):
                app = node["a"] = 1
            for e in entries:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if st.st_dev not in self.devs or e.path in self.stops or e.path in self.skip:
                        continue
                    a = app or e.name.startswith(".") or e.name in APP_DIRS
                    child = {"n": e.name, "s": st.st_blocks * 512, "c": []}
                    if a:
                        child["a"] = 1
                    node["c"].append(child)
                    stack.append((e.path, child, a))
                elif stat.S_ISREG(st.st_mode):
                    if st.st_nlink > 1:
                        if (st.st_dev, st.st_ino) in self.links:
                            continue
                        self.links.add((st.st_dev, st.st_ino))
                    size = st.st_blocks * 512
                    self.seen += 1
                    self.bytes += size
                    node["s"] += size
                    if app or e.name.startswith("."):
                        continue
                    self.n += 1
                    if size > 20e6:
                        node["c"].append({"n": e.name, "s": size, "f": 1})
                        node["s"] -= size       # added back with the children below
                    if len(self.heap) < MAX_FILES or size > self.heap[0][0]:
                        ext = e.name.rsplit(".", 1)[-1].lower() if "." in e.name else ""
                        item = (size, self.n, {"p": e.path, "s": size, "t": EXT.get(ext, "other"),
                                               "m": st.st_mtime, "o": max(st.st_atime, st.st_mtime)})
                        (heapq.heappush if len(self.heap) < MAX_FILES else heapq.heapreplace)(self.heap, item)
        for node in reversed(order):            # children come after their parent, so add up backwards
            node["s"] += sum(c["s"] for c in node["c"])
        return order[0]

    def prune(self, tree, limit):
        stack = [tree]
        while stack:
            node = stack.pop()
            kids = sorted((c for c in node.get("c", ()) if c["s"] >= limit), key=lambda c: -c["s"])
            if node.get("a"):
                kids = kids[:12]
            node["c"] = kids
            rest = node["s"] - sum(c["s"] for c in kids)
            stack += [c for c in kids if c.get("c")]
            if kids and rest >= limit:
                node["c"] = kids + [{"n": "Smaller items", "s": rest, "r": 1}]
            if not node["c"]:
                del node["c"]


# ---------------------------------------------------------------- the whole drive

# What the parts of a Linux system are. The nearest folder above a path decides.
# locked = Linux needs it, hand = not from the package tool, program = remove it in Programs, clean = in Clean up
SYSTEM_PARTS = {
    "/": ("hand", "Not part of Linux itself. You or a program made it."),
    "/usr": ("locked", "Linux itself, and parts that programs share."),
    "/usr/local": ("hand", "Installed by hand, not by your package tool, such as the CUDA Toolkit."),
    "/bin": ("locked", "Basic commands."), "/sbin": ("locked", "Basic commands."), "/lib": ("locked", "System libraries."),
    "/lib64": ("locked", "System libraries."),
    "/boot": ("locked", "Starts your PC. Old kernels are removed under Clean up, never by hand."),
    "/etc": ("locked", "System settings."),
    "/root": ("locked", "The administrator's own folder."),
    "/tmp": ("locked", "Temporary files. Linux empties this by itself."),
    "/swapfile": ("locked", "Used when your memory is full."), "/swap.img": ("locked", "Used when your memory is full."),
    "/swap": ("locked", "Used when your memory is full."),
    "/lost+found": ("locked", "Used to repair the drive."),
    "/home": ("locked", "Belongs to another user of this PC."),
    "/opt": ("hand", "Installed by hand, not by your package tool."),
    "/var": ("locked", "Working data of Linux and its services."),
    "/var/cache": ("locked", "Caches that system services use now."),
    "/var/log": ("locked", "The newest system logs."),
    "/var/lib/snapd": ("program", "Your snap apps."),
    "/var/lib/flatpak": ("program", "Your Flatpak apps."),
    "/var/lib/docker": ("locked", "Images and data that your containers use. Use docker commands to remove them."),
    "/var/lib/containerd": ("locked", "Images and data that your containers use. Use docker commands to remove them."),
    "/var/lib/dpkg": ("locked", "The list of installed packages."), "/var/lib/apt": ("locked", "The list of available packages."),
    "/var/lib/rpm": ("locked", "The list of installed packages."), "/var/lib/pacman": ("locked", "The list of installed packages."),
}
# Inside the home folder. open = the folder stays, but you can pick what's in it.
HOME_PARTS = {
    ".ssh": ("locked", "Your SSH keys. They can't be made again."),
    ".gnupg": ("locked", "Your encryption keys. They can't be made again."),
    ".password-store": ("locked", "Your saved passwords."), ".pki": ("locked", "Your certificates."),
    ".local/share/keyrings": ("locked", "Your saved passwords."),
    ".bashrc": ("locked", "Read when you open a terminal."), ".profile": ("locked", "Read when you log in."),
    ".bash_profile": ("locked", "Read when you log in."), ".zshrc": ("locked", "Read when you open a terminal."),
    ".config": ("open", "App settings. Look inside to pick single apps."),
    ".config/dconf": ("locked", "Your desktop settings."), ".config/systemd": ("locked", "Programs that start when you log in."),
    ".config/autostart": ("locked", "Programs that start when you log in."),
    ".config/linux-drive-cleanup": ("locked", "This app's settings."),
    ".local": ("open", "App data. Look inside to pick single apps."), ".local/share": ("open", "App data. Look inside to pick single apps."),
    ".local/state": ("open", "App data. Look inside to pick single apps."), ".local/bin": ("open", "Commands installed only for you."),
    ".local/share/applications": ("locked", "Your app menu entries."), ".local/share/linux-drive-cleanup": ("locked", "This app."),
    ".local/share/flatpak": ("locked", "Flatpak apps. Remove them in Programs."),
    ".cache": ("open", "App caches. The big ones are under Clean up."),
    "snap": ("locked", "Data of your snap apps. It goes when you remove the app in Programs."),
    ".var": ("locked", "Data of your Flatpak apps. It goes when you remove the app in Programs."),
}


HAND_PLACES = ("/opt/", "/usr/local/")
# Folders that belong to /usr/local itself. They stay, and what is in them can go.
FRAME = {"/usr/local/" + d for d in ("bin", "sbin", "lib", "lib64", "libexec", "share", "include", "etc", "games", "man", "src",
                                     "share/man", "share/applications", "share/fonts", "lib/pkgconfig")}


def is_frame(path):
    return path in FRAME or re.fullmatch(r"/usr/local/lib(64)?/python3(\.\d+)?(/(dist|site)-packages)?", path) is not None


def top_place(path):
    """/opt/ros/jazzy/x -> /opt/ros, /usr/local/cuda-12/x -> /usr/local/cuda-12, shared folders -> nothing"""
    parts = path.split("/")
    top = "/".join(parts[:3] if path.startswith("/opt/") else parts[:4])
    return "" if is_frame(top) or top.count("/") < (2 if path.startswith("/opt/") else 3) else top


def owner_of(path):
    """The package that a path in /opt or /usr/local belongs to, or that has something inside it."""
    owned = STATE["owned"]
    if owned is None:
        return "your package tool"              # can't be checked here, so leave it alone
    if path in owned:
        return owned[path]
    return next((name for p, name in owned.items() if p.startswith(path + "/")), None)


def by_hand(path):
    """Can this be deleted for good with a password? Only software no package tool knows about."""
    return path.startswith(HAND_PLACES) and not is_frame(path) and owner_of(path) is None


def needs_admin(path):
    """In the home folder, but made by the administrator, so a normal user can't move it."""
    st = os.lstat(path)
    return (stat.S_ISDIR(st.st_mode) and st.st_uid != os.getuid()) or not os.access(os.path.dirname(path), os.W_OK | os.X_OK)


def home_folders():
    """Desktop, Documents and so on, under the names they have in the person's language."""
    names = {"Desktop", "Documents", "Downloads", "Music", "Pictures", "Public", "Templates", "Videos"}
    try:
        with open(os.path.join(HOME, ".config", "user-dirs.dirs"), encoding="utf-8") as f:
            names |= {m.strip("/") for m in re.findall(r'^XDG_\w+_DIR="\$HOME/([^"]*)"', f.read(), re.M)}
    except (OSError, ValueError):
        pass
    return names - {""}


def clean_paths():
    """{folder: item} for everything under Clean up that is a folder."""
    found = {}
    for cid, spec in FOLDERS.items():
        for p in spec["paths"]():
            found[p] = cid
    if conda_bin():
        for d in ("miniconda3", "anaconda3", "miniforge3", ".conda"):
            found[home(d, "pkgs")] = "conda"
    found[TRASH] = "trash"
    return found


def about(path, cleaners=None, folders=None):
    """(kind, note) for any path. trash and careful can be moved to the Trash."""
    cleaners = clean_paths() if cleaners is None else cleaners
    if in_home(path):
        parts = os.path.relpath(path, HOME).split(os.sep)
        for i in range(len(parts), 0, -1):
            rel = "/".join(parts[:i])
            if os.path.join(HOME, rel) in cleaners:
                return "clean", TITLES[cleaners[os.path.join(HOME, rel)]] + ", under Clean up."
            kind = HOME_PARTS.get(rel)
            if kind and (kind[0] != "open" or i == len(parts)):
                return kind
        if len(parts) == 1 and parts[0] in (home_folders() if folders is None else folders):
            return "open", "Look inside to pick what to delete."
        if parts[0].startswith("."):
            return "careful", "App data. The app starts fresh without it."
        return "trash", ""
    if path.startswith(HAND_PLACES):
        if is_frame(path):
            return "open", "Look inside to pick what to delete."
        name = owner_of(path)
        if name:
            return "program", "From the package %s. Remove it in Programs." % name if STATE["owned"] else "Can't be checked, so it's left alone."
        return "byhand", "Installed by hand, so no package tool can remove it."
    while path not in SYSTEM_PARTS:
        path = os.path.dirname(path)
    return SYSTEM_PARTS[path]


def list_folder(path, small=False):
    """The contents of one folder, largest first. Items under 1 MB are added together, unless small is set."""
    scan, rows, count = STATE["scan"], [], 0
    sizes, cleaners, folders = scan.sizes, clean_paths(), home_folders()
    try:
        entries = list(os.scandir(path))
    except OSError:
        entries = None

    def row(p, size, folder, **more):
        kind, note = about(p, cleaners, folders)
        if kind in ("trash", "careful") and entries is not None and needs_admin(p):
            kind, note = "admin", "Made by the administrator, often by Docker. Moving it needs your password."
        rows.append(dict(p=p, s=size, d=int(folder), k=kind, t=note, **more))

    if entries is None:                         # only known from a look with a password
        inside = scan.inside.get(path)
        for p, (size, folder) in (inside or {}).items():
            row(p, size, folder)
        if inside is None:
            for p in [p for p in list(sizes) if p != "/" and os.path.dirname(p) == path]:
                row(p, sizes[p], True)
    else:
        found = []
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            folder = stat.S_ISDIR(st.st_mode)
            found.append((e.path, sizes.get(e.path) if folder else st.st_blocks * 512, folder, max(st.st_atime, st.st_mtime)))
        if small:                               # small folders weren't kept by the scan, so measure them now
            todo = [f[0] for f in found if f[1] is None][:400]
            text = out(["du", "-sxB1", "--"] + todo, 60, range(2)) if todo else ""
            known = {q: int(n) for n, _, q in (line.partition("\t") for line in (text or "").splitlines()) if n.isdigit()}
            found = [(p, known.get(p, 0) if n is None else n, d, o) for p, n, d, o in found]
        for p, size, folder, opened in found:
            if (size or 0) < 1000000 and not small:
                count += 1
                continue
            row(p, size or 0, folder, o=opened)
    rows.sort(key=lambda x: -x["s"])
    top = 1000 if small else 300
    rest = max(0, sizes.get(path, 0) - sum(x["s"] for x in rows)) + sum(x["s"] for x in rows[top:])
    return {"rows": rows[:top], "small": count + len(rows[top:]), "rest": rest,
            "locked": entries is None and path not in scan.inside}


def system_rows(sizes):
    """Everything outside the home folder, once. What Clean up shows is taken out, so nothing counts twice."""
    size = lambda p: sizes.get(p, 0)
    cleaned = lambda cid: measure(cid).get("size") or 0
    rows = []

    def row(path, minus=0, kind=None):
        k, note = about(path)
        s = size(path) - minus
        if s >= 1000000:
            rows.append({"p": path, "s": s, "d": 1, "k": kind or k, "t": note})

    row("/usr", size("/usr/local"), "base")
    places = {top_place(p) for p in list(sizes) if p.startswith("/usr/local/")} - {""}
    row("/usr/local", sum(size(p) for p in places), "open")
    for p in sorted(places):
        row(p, 0, "opt")
    snaps, flatpaks = size("/var/lib/snapd"), size("/var/lib/flatpak")
    row("/var/lib/snapd", cleaned("snapold"))
    row("/var/lib/flatpak")
    for p in [p for p in list(sizes) if p != "/"]:
        top = os.path.dirname(p)
        if top == "/opt":
            row(p, 0, "opt")
        elif top == "/home" and p != HOME and not HOME.startswith(p + "/"):
            row(p)
        elif top == "/var":
            row(p, {"/var/lib": snaps + flatpaks + size("/var/lib/systemd/coredump"),
                    "/var/cache": min(size(p), cleaned("syscache")), "/var/log": min(size(p), cleaned("journal")),
                    "/var/crash": size(p)}.get(p, 0))
        elif top == "/" and p not in ("/usr", "/opt", "/home", "/var") and p != HOME and not HOME.startswith(p + "/"):
            row(p)
    rows += [x for x in list_folder("/")["rows"] if not x["d"]]
    return rows


def drive():
    """The whole drive, for the page to add up."""
    scan, cleaners = STATE["scan"], clean_paths()
    mine = list_folder(HOME)
    for x in mine["rows"]:
        inside = sum(scan.sizes.get(p, 0) for p in cleaners if p.startswith(x["p"] + "/"))
        if inside:
            x.update(s=max(0, x["s"] - inside), also=inside)
    used = disk("/")["used"] + (0 if same_drive(HOME, "/") else disk(HOME)["used"])
    return {"home": HOME, "mine": mine, "system": scan.system_rows, "used": used, "hidden": len(scan.hidden),
            "looked": scan.looked, "tracked": tracks_use(HOME),
            "docker": docker_state()}


def look_inside(job):
    """Read-only: the sizes of folders that a normal user can't open."""
    scan, found = STATE["scan"], []
    folders = [p for p in scan.hidden if not in_home(p)][:400]
    if not folders:
        job.say("There are no hidden folders to look into.")
        return True
    if not job.admin(["du -xB1 -d3 -- " + quoted(folders) + " 2>/dev/null; true"], found,
                     "du (sizes only) on %d folders your user can't open" % len(folders)):
        return False
    tops = set(folders)
    for line in found:
        n, _, path = line.partition("\t")
        if not n.isdigit() or int(n) < 1000000:
            continue
        if path not in tops:
            scan.sizes[path] = int(n)
            continue
        scan.add(path, int(n) - scan.sizes.get(path, 0))
        kind, note = about(path)
        s = int(n)
        if path in DOCKER_PLACES:
            STATE["docker"]["places"][path] = s
        elif s >= 1000000:
            scan.system_rows.append({"p": path, "s": s, "d": 1, "k": kind, "t": note})
    if has("docker"):
        read_docker(job, True)
    scan.looked = True
    job.say("Done. The Everything list now shows them.")
    return True


def open_folder(job, path):
    """Read-only: what is in one folder that a normal user can't open."""
    scan, found = STATE["scan"], []
    q = shlex.quote(path)
    if not job.admin(["du -axB1 -d1 -- %s 2>/dev/null; echo =; find %s -mindepth 1 -maxdepth 1 -type d; true" % (q, q)], found,
                     "du (sizes only) " + path):
        return False
    cut = found.index("=") if "=" in found else len(found)
    folders, inside = set(found[cut + 1:]), {}
    for line in found[:cut]:
        n, _, p = line.partition("\t")
        if n.isdigit() and os.path.dirname(p) == path and p != path:
            inside[p] = (int(n), p in folders)
            scan.closed.update({p} & folders)
        elif n.isdigit() and p == path:
            scan.sizes[path] = int(n)
    scan.inside[path] = inside
    return True


def erase(job, path):
    """Delete software that was installed by hand, for good."""
    scan = STATE["scan"]
    size = scan.sizes.get(path, 0) or (os.lstat(path).st_blocks * 512 if not os.path.isdir(path) else 0)
    job.say(path, "head")
    ok = job.admin(["rm -rf --one-file-system -- " + shlex.quote(path)])
    if not os.path.lexists(path):
        scan.add(os.path.dirname(path), -size)
        scan.sizes.pop(path, None)
        rows = [x for x in scan.system_rows if path == x["p"] or path.startswith(x["p"] + "/")]
        if rows:
            row = max(rows, key=lambda x: len(x["p"]))
            row["s"] = max(0, row["s"] - size)
            if row["p"] == path:
                scan.system_rows.remove(row)
    return ok


def check_erasable(path):
    if os.path.normpath(path) != path or os.path.realpath(path) != path and not os.path.islink(path) or not os.path.lexists(path):
        raise Refused("%s has changed. Scan again." % path)
    if os.path.realpath(os.path.dirname(path)) != os.path.dirname(path) or not by_hand(path):
        raise Refused("%s can't be deleted from here." % path)
    if holds_mount(path):
        raise Refused("Another drive is connected inside %s. Disconnect it first." % path)
    return path


# ---------------------------------------------------------------- Docker

DOCKER_PLACES = ("/var/lib/docker", "/var/lib/containerd", "/var/snap/docker")
DOCKER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
DF = ["system", "df", "-v", "--format", "{{json .}}"]


def docker_rows(text):
    """Images, containers and volumes from Docker's own report, largest first."""
    data, rows = json.loads(text), []

    def add(kind, ident, name, size, note, used=""):
        if DOCKER_ID.fullmatch(ident or ""):
            rows.append({"kind": kind, "id": ident, "n": name, "s": to_bytes(size) or 0, "t": note, "used": used})

    for i in data.get("Images") or []:
        name = i["Repository"] + ":" + i["Tag"] if i["Repository"] != "<none>" else "Unnamed image " + i["ID"].split(":")[-1][:12]
        n = int(i.get("Containers") or 0) if str(i.get("Containers") or "0").isdigit() else 0
        size = i.get("UniqueSize") if to_bytes(i.get("UniqueSize")) else i["Size"]
        add("image", i["ID"], name, size, "Image, made %s." % i.get("CreatedSince", "earlier"),
            "Used by %d container%s. Delete that first." % (n, "" if n == 1 else "s") if n else "")
    for c in data.get("Containers") or []:
        live = c.get("State") in ("running", "paused", "restarting")
        add("container", c["ID"], c["Names"], c["Size"], "Container from %s. %s." % (c["Image"], c.get("Status", "")),
            "It's running. Stop it first." if live else "")
    for v in data.get("Volumes") or []:
        n = int(v.get("Links") or 0) if str(v.get("Links") or "0").isdigit() else 0
        add("volume", v["Name"], v["Name"], v["Size"], "Volume: data that containers saved.",
            "Used by a container. Delete that first." if n else "")
    cache = sum(to_bytes(b.get("Size")) or 0 for b in data.get("BuildCache") or [])
    if cache:
        rows.append({"kind": "cache", "id": "all", "n": "Build cache", "s": cache, "t": "Your next build will be slower.", "used": ""})
    return sorted(rows, key=lambda x: -x["s"])


def docker_state():
    """What the page may show about Docker. rows None = needs a look with a password."""
    d = STATE["docker"]
    if not has("docker"):
        return None
    total = sum(x["s"] for x in d["rows"] or ())
    return {"rows": d["rows"], "size": max(total, sum(d["places"].values())), "off": d["off"]}


def read_docker(job, quiet=False):
    d, found = STATE["docker"], []
    text = out(["docker"] + DF)
    if text is None:
        if not job.admin([quoted([shutil.which("docker")] + DF) + " 2>&1"], found, "docker system df -v"):
            d["off"] = "Docker isn't running, so its images can't be listed. Start it with: sudo systemctl start docker"
            job.say(" ".join(found)[-300:] or d["off"], "err")
            return False
        d["admin"], text = True, "\n".join(found)
    try:
        d["rows"], d["off"] = docker_rows(text[text.index("{"):]), ""
    except (ValueError, KeyError):
        job.say("Docker's answer couldn't be read.", "err")
        return False
    if not quiet:
        job.say("Found %d Docker items." % len(d["rows"]))
    return True


def remove_docker(job, kind, ident):
    cmd = {"image": ["image", "rm"], "container": ["rm"], "volume": ["volume", "rm"], "cache": ["builder", "prune", "-a", "-f"]}[kind]
    cmd = ["docker"] + cmd + ([] if kind == "cache" else ["--", ident] if kind != "container" else [ident])
    d, before = STATE["docker"], sum(x["s"] for x in STATE["docker"]["rows"])
    # With a password, remove and read again in one step, so it's asked for only once.
    if d["admin"]:
        found = []
        ok = job.admin(["%s && %s" % (quoted([shutil.which("docker")] + cmd[1:]), quoted([shutil.which("docker")] + DF))], found, " ".join(cmd))
        text = next((x for x in reversed(found) if x.startswith("{")), None)
        for x in found:
            if not x.startswith("{"):
                job.say(x)
    else:
        ok = job.run(cmd)
        text = out(["docker"] + DF)
    if text:
        d["rows"] = docker_rows(text)
        gone = max(0, before - sum(x["s"] for x in d["rows"]))
        for p in d["places"]:
            cut = min(gone, d["places"][p])
            d["places"][p] -= cut
            gone -= cut
    return ok


def check_movable(paths):
    """Only things that about() lets go, and nothing twice."""
    wanted = {p for p in paths if isinstance(p, str)}
    good = []
    for p in sorted(wanted):
        if any(p.startswith(g + "/") for g in good):
            continue
        real = os.path.join(os.path.realpath(os.path.dirname(p)), os.path.basename(p))
        if real != p or not in_home(p) or os.path.normpath(p) != p or not os.path.lexists(p):
            raise Refused("%s has changed. Scan again." % p)
        if holds_mount(p):
            raise Refused("Another drive is connected inside %s. Disconnect it first." % p.replace(HOME, "~", 1))
        if about(p)[0] not in ("trash", "careful"):
            raise Refused("%s can't be deleted from here." % p.replace(HOME, "~", 1))
        good.append(p)
    if not good:
        raise Refused("Nothing is ticked.")
    return good


# ---------------------------------------------------------------- jobs

class Job:
    """One cleaning run. The page shows its lines live. Only one runs at a time."""

    def __init__(self, title, work):
        self.title, self.work = title, work
        self.lines, self.state, self.extra = [], "running", {}
        self.id = secrets.token_hex(4)

    def say(self, text, kind=""):
        if len(self.lines) < 20000:
            self.lines.append([kind, text])

    def start(self):
        threading.Thread(target=self.go, daemon=True).start()

    def go(self):
        before = disk(HOME)["free"], disk("/")["free"]
        try:
            ok = self.work(self)
        except Exception as e:
            self.say("Stopped: %s" % e, "err")
            ok = False
        after = disk(HOME)["free"], disk("/")["free"]
        freed = max(0, after[1] - before[1])
        if not same_drive(HOME, "/"):
            freed += max(0, after[0] - before[0])
        self.extra["freed"] = freed
        self.state = "ok" if ok else "failed"

    def run(self, cmd, show=None):
        """Run a command and pass its output to the page."""
        self.say("$ " + (show or " ".join(cmd)), "cmd")
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 universal_newlines=True, encoding="utf-8", errors="replace", env=ENV)
        except OSError as e:
            self.say(str(e), "err")
            return False
        for line in p.stdout:
            if line.strip():
                self.say(line.rstrip())
        return p.wait() == 0

    def admin(self, cmds, keep=None, show=None):
        """Run fixed commands with administrator rights, through the system's own password window."""
        if not has("pkexec"):
            self.say("This step needs pkexec, which isn't installed. " + system().pkexec_help, "err")
            return False
        self.say("Waiting for your password. Look for the system's password window, "
                 "or the terminal you started this from.", "ask")
        # Each command runs even if one before it failed; the exit code still reports the failure.
        cmd = ["pkexec", "/bin/sh", "-c", "e=0; " + "; ".join("{ %s; } || e=1" % c for c in cmds) + "; exit $e"]
        for c in [show] if show else cmds:
            self.say("# " + c.replace(Apt.run, "apt-get -y"), "cmd")
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 universal_newlines=True, encoding="utf-8", errors="replace", env=ENV)
        except OSError as e:
            self.say(str(e), "err")
            return False
        for line in p.stdout:
            if keep is not None:
                keep.append(line.rstrip("\n"))
            elif line.strip():
                self.say(line.rstrip())
        code = p.wait()
        if code in (126, 127):
            self.say("The password step was cancelled or refused, so nothing in it was changed.", "err")
        return code == 0


def remove_tree(path, job):
    """Delete a folder or file inside the home folder. Links are removed, never followed."""
    real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    if not in_home(real) or real == HOME:
        job.say("Skipped %s: it leads outside your home folder." % path, "err")
        return False
    if not os.path.islink(real) and holds_mount(real):
        job.say("Skipped %s: another drive is connected inside it." % path, "err")
        return False
    errors = []

    def retry(func, p, _):
        try:
            os.chmod(os.path.dirname(p), 0o700)
            func(p)
        except OSError as e:
            errors.append(str(e))

    try:
        if os.path.islink(real) or not os.path.isdir(real):
            os.unlink(real)
        else:
            shutil.rmtree(real, onerror=retry)
    except FileNotFoundError:
        return True
    except OSError as e:
        errors.append(str(e))
    if errors:
        job.say("%d items couldn't be deleted. First: %s" % (len(errors), errors[0]), "err")
    return not errors


def has_foreign(path):
    """Does a folder hold folders that belong to someone else, so that a normal user can't empty them?"""
    me = os.getuid()
    if os.path.islink(path) or not os.path.isdir(path):
        return False
    if os.lstat(path).st_uid != me:
        return True
    for folder, dirs, _ in os.walk(path):
        for d in dirs:
            try:
                if os.lstat(os.path.join(folder, d)).st_uid != me:
                    return True
            except OSError:
                pass
    return False


def clean(job, ids):
    ok, root = True, []
    for cid in [i for i in ORDER if i in ids]:
        title = TITLES[cid]
        if cid in FOLDERS:
            spec = FOLDERS[cid]
            job.say(title, "head")
            busy = running(spec.get("busy", []))
            if busy:
                job.say("Skipped: %s is open. Close it and clean again." % ", ".join(sorted(busy)), "err")
                ok = False
                continue
            for p in spec["paths"]():
                if os.path.lexists(p):
                    job.say("$ rm -rf " + p.replace(HOME, "~", 1), "cmd")
                    ok = remove_tree(p, job) and ok
        elif cid == "trash":
            job.say(title, "head")
            job.say("$ empty " + TRASH.replace(HOME, "~", 1), "cmd")
            for d in ("files", "info", "expunged"):
                folder = os.path.join(TRASH, d)
                names = [os.path.join(folder, n) for n in os.listdir(folder)] if os.path.isdir(folder) else []
                foreign = [p for p in names if has_foreign(p) and not holds_mount(p)]
                if foreign:                     # left there by Docker or sudo: only the administrator can delete these
                    ok = job.admin(["rm -rf --one-file-system -- " + quoted(foreign)]) and ok
                for p in names:
                    ok = remove_tree(p, job) and ok
            if STATE["scan"]:
                STATE["scan"].add(TRASH, -STATE["scan"].sizes.get(TRASH, 0))
            STATE["undo"] = []
        elif cid == "syscache":
            if system().cache_cmd:
                root.append(system().cache_cmd)
        elif cid == "journal":
            root.append("journalctl --vacuum-size=%dM" % SETTINGS["keepLogs"])
        elif cid in ROOT_CMDS:
            root.append(ROOT_CMDS[cid])
        elif cid == "snapold":
            root += ["snap remove %s --revision=%s" % s for s in old_snaps()]
        elif cid == "autoremove":
            now = system()
            names = now.unneeded()
            if names is None or (now.key, names) != STATE["unneeded"] or any(d[1] for d in now.details(names).values()):
                job.say(title, "head")
                job.say("Skipped: the package list changed since the page showed it. Scan again.", "err")
                ok = False
            elif names:
                root += now.unneeded_cmds(names)
        elif cid == "dockerimg":
            job.say(title, "head")
            ok = job.run(["docker", "image", "prune", "-a", "-f"]) and ok
        elif cid == "dockerbuild":
            job.say(title, "head")
            ok = job.run(["docker", "builder", "prune", "-a", "-f"]) and ok
        elif cid == "conda":
            job.say(title, "head")
            ok = job.run([conda_bin(), "clean", "--all", "-y"], "conda clean --all -y") and ok
        elif cid == "flatpak":
            job.say(title, "head")
            ok = job.run(["flatpak", "uninstall", "--unused", "-y", "--noninteractive"]) and ok
    if root:
        job.say("Steps that need administrator rights", "head")
        ok = job.admin(root) and ok
    return ok


def remove_programs(job, items):
    chosen = [STATE["programs"][k] for k in items if k in STATE["programs"] and not STATE["programs"][k]["locked"]]
    pkgs = sorted(r["id"] for r in chosen if r["src"] == "pkg")
    ok, root = True, []
    if pkgs:
        now = system()
        full = now.closure(pkgs)
        if full is None or (now.key, pkgs, sorted(full)) != STATE["sim"] or any(d[1] for d in now.details(full).values()):
            job.say("Nothing removed: the list is different from what you confirmed. Try again.", "err")
            return False
        root += now.remove_cmds(pkgs, sorted(full))
    root += ["snap remove " + r["id"] for r in chosen if r["src"] == "snap"]
    if root:
        ok = job.admin(root)
    for r in chosen:
        if r["src"] == "flatpak":
            scope, _, app = r["id"].partition("/")
            ok = job.run(["flatpak", "uninstall", "-y", "--noninteractive", "--" + scope, app]) and ok
    return ok


def move_to_trash(job, paths, folders=False):
    """Follows the freedesktop.org Trash rules, so the Files app can restore these too."""
    files, info = os.path.join(TRASH, "files"), os.path.join(TRASH, "info")
    for d in (files, info):
        os.makedirs(d, mode=0o700, exist_ok=True)
    ok, moved, total, scan = True, [], 0, STATE["scan"]
    theirs = [p for p in paths if folders and os.path.lexists(p) and needs_admin(p)]
    if theirs:                                  # take them over first, so the Trash and Undo work as usual
        me, parents = "%d:%d" % (os.getuid(), os.getgid()), {os.path.dirname(p) for p in theirs}
        parents = [d for d in parents if in_home(d) and not os.access(d, os.W_OK | os.X_OK)]
        if not job.admin((["chown %s -- %s" % (me, quoted(sorted(parents)))] if parents else []) +
                         ["chown -hR %s -- %s" % (me, quoted(theirs))]):
            return False
    for path in paths:
        try:
            st = os.lstat(path)
            real = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
            if not (stat.S_ISREG(st.st_mode) or folders and stat.S_ISDIR(st.st_mode)) or not in_home(real) or real.startswith(TRASH + os.sep):
                raise OSError("not a personal file")
            base, n = os.path.basename(real), 1
            stem, ext = os.path.splitext(base)
            name = base
            while True:
                try:
                    fd = os.open(os.path.join(info, name + ".trashinfo"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    if os.path.lexists(os.path.join(files, name)):
                        os.close(fd)
                        os.unlink(os.path.join(info, name + ".trashinfo"))
                    else:
                        break
                except FileExistsError:
                    pass
                n += 1
                name = "%s.%d%s" % (stem, n, ext)
            with os.fdopen(fd, "w") as f:
                f.write("[Trash Info]\nPath=%s\nDeletionDate=%s\n" % (
                    urllib.parse.quote(os.fsencode(real)), datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")))
            try:
                os.rename(real, os.path.join(files, name))
            except OSError:
                os.unlink(os.path.join(info, name + ".trashinfo"))
                raise
            moved.append((real, name))
            size = scan.sizes.get(real, 0) if stat.S_ISDIR(st.st_mode) else st.st_blocks * 512
            scan.add(os.path.dirname(real), -size)
            scan.add(files, size)
            scan.sizes.pop(real, None)
            total += size
            job.say("Moved to Trash: " + real.replace(HOME, "~", 1))
        except OSError as e:
            job.say("Couldn't move %s: %s" % (path.replace(HOME, "~", 1), e.strerror or e), "err")
            ok = False
    STATE["undo"] = moved
    job.extra.update(moved=[m[0] for m in moved], trashed=total)
    return ok


def undo_trash(job):
    ok = True
    for real, name in STATE["undo"]:
        try:
            if os.path.lexists(real):
                raise OSError("a file with that name is there now")
            os.makedirs(os.path.dirname(real), exist_ok=True)
            os.rename(os.path.join(TRASH, "files", name), real)
            os.unlink(os.path.join(TRASH, "info", name + ".trashinfo"))
            job.say("Put back: " + real.replace(HOME, "~", 1))
        except OSError as e:
            job.say("Couldn't put back %s: %s" % (real.replace(HOME, "~", 1), e.strerror or e), "err")
            ok = False
    STATE["undo"] = []
    return ok


# ---------------------------------------------------------------- app menu icon

ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#1240e0"/>
<rect x="12" y="12" width="24" height="40" rx="3" fill="#fff"/><rect x="40" y="12" width="12" height="22" rx="3" fill="#9db4ff"/>
<rect x="40" y="38" width="12" height="14" rx="3" fill="none" stroke="#fff" stroke-width="2.5" stroke-dasharray="4 3"/></svg>"""


def menu_paths():
    folder = os.path.join(DATA, APP_ID)
    return folder, os.path.join(folder, APP_ID + ".py"), os.path.join(DATA, "applications", APP_ID + ".desktop")


def add_to_menu():
    folder, script, entry = menu_paths()
    os.makedirs(folder, exist_ok=True)
    os.makedirs(os.path.dirname(entry), exist_ok=True)
    me = os.path.realpath(__file__)
    if me != os.path.realpath(script):
        shutil.copyfile(me, script)
    with open(os.path.join(folder, "icon.svg"), "w") as f:
        f.write(ICON)
    quoted = '"%s"' % re.sub(r'(["`$\\])', r"\\\1", script).replace("%", "%%")
    with open(entry, "w") as f:
        f.write("[Desktop Entry]\nType=Application\nName=Linux Drive Cleanup\n"
                "Comment=See what fills your drive and clean it\nExec=python3 %s\nIcon=%s\n"
                "Categories=System;Utility;\nTerminal=false\n" % (quoted, os.path.join(folder, "icon.svg")))
    return True


def remove_from_menu():
    folder, _, entry = menu_paths()
    shutil.rmtree(folder, ignore_errors=True)
    if os.path.exists(entry):
        os.unlink(entry)
    return False


# ---------------------------------------------------------------- web server

STATE = {"programs": {}, "files": set(), "undo": [], "scan": None, "job": None, "unneeded": None, "sim": None,
         "owned": None, "docker": {"rows": None, "admin": False, "places": {}, "off": ""}}
LOCK = threading.Lock()
LAUNCH_KEY = secrets.token_urlsafe(24)      # works once, in the link this program opens
SESSION_KEY = secrets.token_urlsafe(24)
LAST_SEEN = [time.monotonic()]


class Refused(Exception):
    pass


def start_job(title, work):
    with LOCK:
        if STATE["job"] and STATE["job"].state == "running":
            raise Refused("Something is still running. Wait for it to finish.")
        job = STATE["job"] = Job(title, work)
    job.start()
    return {"id": job.id}


def pairs(body):
    items = [(str(a), str(b)) for a, b in body["items"]]
    if not items or len(items) > 500 or any(i not in STATE["programs"] for i in items):
        raise Refused("That list is out of date. Scan again.")
    return items


def api(name, body):
    if name == "info":
        split = not same_drive(HOME, "/")
        now, auto = system(), detect()
        return {"os": os_release().get("PRETTY_NAME", "Linux"), "disk": disk("/"), "home": disk(HOME) if split else None,
                "menu": os.path.exists(menu_paths()[2]), "version": VERSION, "settings": SETTINGS, "defaults": DEFAULTS,
                "system": now.key, "tool": now.tool, "auto": auto,
                "systems": [{"key": k, "label": v.label, "tool": v.tool, "here": here(k)} for k, v in SYSTEMS.items()]}
    if name == "settings":
        if STATE["job"] and STATE["job"].state == "running":
            raise Refused("Something is still running. Wait for it to finish.")
        save_settings(body)
        return {}
    if name == "measure":
        if body["id"] not in ORDER:
            raise Refused("Unknown item.")
        return dict(measure(body["id"]), at=places(body["id"]))
    if name == "files/start":
        with LOCK:
            if not STATE["scan"] or STATE["scan"].finished:
                STATE["docker"].update(rows=None, admin=False, places={}, off="")
                STATE["scan"] = Scan()
                threading.Thread(target=STATE["scan"].run, daemon=True).start()
        return {}
    if name == "files/status":
        s = STATE["scan"]
        if not s:
            raise Refused("No scan yet.")
        return {"seen": s.seen, "bytes": s.bytes, "done": s.done, "error": s.error, "result": s.result if s.done else None}
    if name == "drive/status":
        s = STATE["scan"]
        if not s:
            raise Refused("No scan yet.")
        return {"seen": s.seen, "bytes": s.bytes, "done": s.finished, "error": s.error,
                "result": drive() if s.finished and not s.error else None}
    if name in ("drive/list", "drive/look", "drive/trash", "drive/unlock", "drive/erase", "docker/look", "docker/remove") and not (STATE["scan"] and STATE["scan"].finished):
        raise Refused("The scan is still running.")
    if name == "drive/list":
        path, scan = str(body["path"]), STATE["scan"]
        if not os.path.isabs(path) or os.path.realpath(path) != path or not (os.path.isdir(path) or path in scan.sizes or path in scan.closed):
            raise Refused("That folder has changed. Scan again.")
        return list_folder(path, bool(body.get("small")))
    if name == "drive/unlock":
        path, scan = str(body["path"]), STATE["scan"]
        if path not in scan.hidden and path not in scan.sizes and path not in scan.closed or os.path.normpath(path) != path:
            raise Refused("That folder has changed. Scan again.")
        return start_job("Opening a folder", lambda job: open_folder(job, path))
    if name == "drive/erase":
        path = check_erasable(str(body["path"]))
        return start_job("Deleting", lambda job: erase(job, path))
    if name == "docker/look":
        return start_job("Reading Docker", read_docker)
    if name == "docker/remove":
        kind, ident = str(body["kind"]), str(body["id"])
        row = next((x for x in STATE["docker"]["rows"] or () if (x["kind"], x["id"]) == (kind, ident)), None)
        if not row or row["used"]:
            raise Refused(row["used"] if row else "That list is out of date. Scan again.")
        return start_job("Deleting from Docker", lambda job: remove_docker(job, kind, ident))
    if name == "drive/look":
        return start_job("Looking inside", look_inside)
    if name == "drive/trash":
        paths = check_movable(body["paths"])
        return start_job("Moving to Trash", lambda job: move_to_trash(job, paths, True))
    if name == "programs":
        return list_programs()
    if name == "programs/preview":
        return preview_removal(pairs(body))
    if name == "programs/remove":
        items = pairs(body)
        return start_job("Removing programs", lambda job: remove_programs(job, items))
    if name == "clean":
        ids = set(body["ids"])
        if not ids or not ids <= set(ORDER):
            raise Refused("Unknown item.")
        return start_job("Cleaning", lambda job: clean(job, ids))
    if name == "trash":
        paths = list(body["paths"])
        if not paths or not set(paths) <= STATE["files"]:
            raise Refused("That list is out of date. Scan again.")
        return start_job("Moving to Trash", lambda job: move_to_trash(job, paths))
    if name == "undo":
        return start_job("Putting files back", undo_trash)
    if name == "job":
        job = STATE["job"]
        if not job:
            return {"state": "none"}
        since = int(body.get("since", 0))
        state, extra = job.state, dict(job.extra)     # read before the lines, so the last ones are never missed
        lines = job.lines[since:since + 2000]
        if since + len(lines) < len(job.lines):
            state = "running"
        return {"id": job.id, "title": job.title, "state": state, "lines": lines, "extra": extra}
    if name == "open":
        return show_in_files(str(body["path"]))
    if name == "menu":
        return {"menu": add_to_menu() if body["on"] else remove_from_menu()}
    if name == "ping":
        return {}
    if name == "quit":
        if STATE["job"] and STATE["job"].state == "running":
            raise Refused("Something is still running. Wait for it to finish.")
        threading.Timer(0.5, stop).start()
        return {}
    raise KeyError(name)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LinuxDriveCleanup"
    timeout = 120

    def log_message(self, *a):
        pass

    def reply(self, code, data, kind="application/json"):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(raw)

    def local(self):
        """Refuse other websites, even ones whose name points at this computer."""
        hosts = {"%s:%d" % (h, self.server.server_port) for h in ("127.0.0.1", "localhost")}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin in {"http://" + h for h in hosts})

    def do_GET(self):
        if not self.local():
            return self.reply(403, {"error": "Refused."})
        if self.path == "/":
            return self.reply(200, PAGE.encode(), "text/html")
        self.reply(404, {"error": "Not found."})

    def do_POST(self):
        global LAUNCH_KEY
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if not self.local() or not 0 <= size <= 4000000 or \
                self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            self.close_connection = True
            return self.reply(403, {"error": "Refused."})
        try:
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self.reply(400, {"error": "Bad request."})
        name = self.path[5:] if self.path.startswith("/api/") else ""
        if name == "hello":
            with LOCK:
                good = LAUNCH_KEY and hmac.compare_digest(str(body.get("key", "")).encode(), LAUNCH_KEY.encode())
                if good:
                    LAUNCH_KEY = None
            return self.reply(200, {"session": SESSION_KEY}) if good else self.reply(401, {"error": "This link was already used."})
        if not hmac.compare_digest(self.headers.get("X-Session", "").encode(), SESSION_KEY.encode()):
            return self.reply(401, {"error": "Not connected."})
        LAST_SEEN[0] = time.monotonic()
        try:
            self.reply(200, api(name, body))
        except Refused as e:
            self.reply(409, {"error": str(e)})
        except (KeyError, TypeError, ValueError):
            self.reply(400, {"error": "Bad request."})
        except OSError as e:
            self.reply(500, {"error": str(e)})
        LAST_SEEN[0] = time.monotonic()


SERVER = None


def stop():
    threading.Thread(target=SERVER.shutdown, daemon=True).start()


def watch_idle():
    while True:
        time.sleep(20)
        job, scan = STATE["job"], STATE["scan"]
        busy = (job and job.state == "running") or (scan and not scan.finished)
        if not busy and time.monotonic() - LAST_SEEN[0] > IDLE_LIMIT:
            return stop()


def main():
    global SERVER
    ap = argparse.ArgumentParser(description="See what fills your drive and clean it, in your browser.")
    ap.add_argument("--no-browser", action="store_true", help="print the link instead of opening the browser")
    ap.add_argument("--port", type=int, default=0, help="use this port (default: any free one)")
    ap.add_argument("--add-to-menu", action="store_true", help="also add it to your app menu")
    ap.add_argument("--version", action="version", version=VERSION)
    args = ap.parse_args()
    if not sys.platform.startswith("linux"):
        sys.exit("This works on Linux only.")
    if os.geteuid() == 0:
        sys.exit("Start this as your normal user, without sudo. It asks for your password when a step needs it.")
    load_settings()
    if args.add_to_menu:
        try:
            add_to_menu()
            print("Added to your app menu. Next time, open “Linux Drive Cleanup” from your apps.\n")
        except OSError as e:
            print("Couldn't add it to your app menu: %s\n" % e)
    SERVER = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    SERVER.daemon_threads = True
    url = "http://127.0.0.1:%d/#k=%s" % (SERVER.server_port, LAUNCH_KEY)
    print("Linux Drive Cleanup is running on this computer only.\nIf your browser doesn't open, open this link:\n\n  %s\n\n"
          "Keep this window open while you clean. Press Ctrl+C to stop." % url, flush=True)
    if not args.no_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    threading.Thread(target=watch_idle, daemon=True).start()
    try:
        SERVER.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        if STATE["job"] and STATE["job"].state == "running":
            print("Waiting for the running step to finish…")
            while STATE["job"].state == "running":
                time.sleep(0.2)


if __name__ == "__main__":
    main()
