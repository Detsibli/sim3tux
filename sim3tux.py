#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
#
# sim3tux: installs The Sims 3 on Linux from your own discs
# Copyright (C) 2026 detsibli <https://github.com/detsibli>
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along with
# this program. If not, see <https://www.gnu.org/licenses/>.
#
# Additional term under section 7(b) of the License: modified versions must keep
# the credit to detsibli, with the link above, in the program's About page or
# other legal notices.
"""sim3tux, the Sims 3 disc installer for Linux (GTK 4 / libadwaita).

Installs from your own ISO files and runs the game with Proton, through umu-run.
Run as your normal user, not with sudo.
"""
import contextlib
import ctypes.util
import functools
import hashlib
import json
import logging
import os
import platform
import re
import shlex
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
import zlib
from pathlib import Path

GUI_HELP = """This app needs Python GTK 4 (4.10+) and libadwaita (1.5+). Install them with:
  Ubuntu/Debian: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
  Fedora:        sudo dnf install python3-gobject gobject-introspection gtk4 libadwaita
  Arch:          sudo pacman -S python-gobject gtk4 libadwaita
  openSUSE:      sudo zypper install python3-gobject typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1"""

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402
except (ImportError, ValueError) as e:
    raise SystemExit(f"{GUI_HELP}\n\nThe error was: {e}")

PATCH_URL = ("https://akamai.cdn.ea.com/eadownloads/u/f/sims/sims3/"
             "patches/TS3_1.67.2.0240xx_update.exe")
# In release order, which is also the install order.
PACKS = [
    ("BASE", "The Sims 3 (base game)"), ("EP1", "World Adventures"),
    ("SP1", "High-End Loft Stuff"), ("EP2", "Ambitions"), ("SP2", "Fast Lane Stuff"),
    ("EP3", "Late Night"), ("SP3", "Outdoor Living Stuff"), ("EP4", "Generations"),
    ("SP4", "Town Life Stuff"), ("EP5", "Pets"), ("SP5", "Master Suite Stuff"),
    ("EP6", "Showtime"), ("SP6", "Katy Perry's Sweet Treats"), ("SP7", "Diesel Stuff"),
    ("EP7", "Supernatural"), ("SP8", "70s, 80s, & 90s Stuff"), ("EP8", "Seasons"),
    ("SP9", "Movie Stuff"), ("EP9", "University Life"), ("EP10", "Island Paradise"),
    ("EP11", "Into the Future"),
]
NAMES = dict(PACKS)
ABOUT = {
    "BASE": "The main game. Everything else needs it.",
    "EP1": "Travel to China, Egypt and France, explore tombs and collect relics.",
    "EP2": "Hands-on jobs such as firefighter, ghost hunter, stylist and architect.",
    "EP3": "City nightlife with bars, clubs, bands, celebrities and vampires.",
    "EP4": "More for every age: boarding school, proms, pranks, weddings and memories.",
    "EP5": "Cats, dogs and horses you can create, play and breed.",
    "EP6": "Perform on stage as a singer, acrobat or magician, plus genies.",
    "EP7": "Witches, werewolves, fairies, zombies and alchemy.",
    "EP8": "Weather, the four seasons, festivals and aliens.",
    "EP9": "Go to university, earn a degree and join social groups.",
    "EP10": "Houseboats, scuba diving, mermaids and running a resort.",
    "EP11": "Visit the future, with Plumbots, jetpacks and hoverboards.",
    "SP1": "Sleek modern furniture and electronics.",
    "SP2": "Cars, with matching furniture and clothes.",
    "SP3": "Patio furniture, grills, hot tubs and garden decor.",
    "SP4": "Items and buildings for libraries, gyms, laundromats and parks.",
    "SP5": "Bedroom and bathroom furniture, sleepwear and formal wear.",
    "SP6": "Candy-themed furniture, clothes and hairstyles.",
    "SP7": "Diesel-brand clothes and furniture.",
    "SP8": "Retro clothes, hair and furniture from three decades.",
    "SP9": "Western, horror and superhero sets and costumes.",
}
SETUP_RE = re.compile(r"^sims3(?:(ep|sp)(\d+))?setup\.exe$", re.I)
NAME, OLD_NAME = "sim3tux", "sims3-installer"
RECORD = "sims3_installed.json"
SETTINGS = "sims3_settings.json"
CONFIG = Path(GLib.get_user_config_dir()) / NAME / "installs.json"
SELECTIONS = CONFIG.with_name("discs.json")
PATCH_CHOICE = CONFIG.with_name("superpatch.json")
DESKTOP = Path(GLib.get_user_data_dir()) / "applications" / "sims3-linux.desktop"
BAD_FILESYSTEMS = {"ntfs", "ntfs3", "fuseblk", "exfat", "vfat"}


UMU_URL = ("https://github.com/Open-Wine-Components/umu-launcher/releases/"
           "download/1.4.4/umu-launcher-1.4.4-zipapp.tar")
UMU_SHA256 = "eb590691841f7fad3fc3ad8fd5db4ccb87849fe7948e62b28ece7a4ee48cc851"
DATA = Path(GLib.get_user_data_dir()) / NAME
os.environ["PATH"] = f"{os.environ.get('PATH', '')}:{DATA / 'umu'}"
# This runs as root through pkexec, which asks for the password.
DRIVERS = ("libgl1-mesa-dri:i386", "libvulkan1:i386", "mesa-vulkan-drivers:i386")
DRIVER_SETUP = f"""set -e
export DEBIAN_FRONTEND=noninteractive
dpkg --add-architecture i386
apt-get update
apt-get install -y {' '.join(DRIVERS)}
"""


VERSION = "1.0.0"
LOG = Path(GLib.get_user_state_dir()) / NAME / "app.log"
GAME_LOG = LOG.with_name("game.log")  # what the last game start printed
log = logging.getLogger("sims3")


class HomeAsTilde(logging.Formatter):
    def format(self, record):
        return super().format(record).replace(str(Path.home()), "~")


def move_old_settings():
    """Carry on from the settings of this app's first name, sims3-installer."""
    moved = False
    for base in (GLib.get_user_config_dir(), GLib.get_user_data_dir(),
                 GLib.get_user_state_dir()):
        old, new = Path(base) / OLD_NAME, Path(base) / NAME
        if old.is_dir() and not new.exists():
            old.rename(new)
            moved = True
    return moved


def refresh_play_scripts():
    """The scripts that start the game name files in the folders that were just moved."""
    for prefix in map(Path, read_json(CONFIG, [])):
        settings = read_settings(prefix)
        if ((prefix / "play.sh").exists() and not made_with_wine(prefix)
                and not shortcut_current(prefix, settings)):
            try:
                make_shortcut(prefix, settings)
                log.info("Updated %s", prefix / "play.sh")
            except OSError as err:
                log.warning("play.sh not updated: %s", err)


def start_logging():
    moved = move_old_settings()
    LOG.parent.mkdir(parents=True, exist_ok=True)
    if LOG.exists() and LOG.stat().st_size > 5_000_000:
        LOG.replace(LOG.with_suffix(".old.log"))
    formatter = HomeAsTilde("%(asctime)s %(levelname)s %(message)s")
    for handler in (logging.FileHandler(LOG), logging.StreamHandler()):
        handler.setFormatter(formatter)
        log.addHandler(handler)
    log.setLevel(logging.DEBUG)

    def crashed(kind, value, trace):
        log.error("Unhandled error", exc_info=(kind, value, trace))

    sys.excepthook = crashed
    threading.excepthook = lambda a: crashed(a.exc_type, a.exc_value, a.exc_traceback)
    if moved:
        refresh_play_scripts()


def log_system():
    log.info("=== sim3tux %s ===", VERSION)
    try:
        name = platform.freedesktop_os_release().get("PRETTY_NAME", "unknown")
    except OSError:
        name = "unknown"
    log.info("System: %s, kernel %s, %s, Python %s", name, platform.release(),
             platform.machine(), platform.python_version())
    log.info("GTK %s.%s, libadwaita %s.%s, session %s", Gtk.get_major_version(),
             Gtk.get_minor_version(), Adw.get_major_version(), Adw.get_minor_version(),
             os.environ.get("XDG_SESSION_TYPE", "unknown"))
    log.info("Processor: %s, fix: %s", *processor())
    log.info("umu-run: %s", shutil.which("umu-run"))
    log.info("Proton builds: %s", proton_builds() or "none")
    if shutil.which("lspci"):
        for line in capture(["lspci"], show_output=False)[1].splitlines():
            if "VGA" in line or "3D controller" in line:
                log.info("GPU: %s", line)


class Stop(Exception):
    pass


class Cancelled(Stop):
    pass


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2))


def capture(cmd, show_output=True):
    log.debug("RUN %s", shlex.join(cmd))
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                env=dict(os.environ, LC_ALL="C"))
    except FileNotFoundError:
        log.debug("EXIT 127: %s is not installed", cmd[0])
        return 127, f"{cmd[0]} is not installed"
    out = result.stdout + result.stderr
    log.debug("EXIT %s %s", result.returncode, out.strip()[-4000:] if show_output else "")
    return result.returncode, out


# ---------- setup of Proton ----------

def installed_package(name):
    code, out = capture(["dpkg-query", "-W", "-f=${Status}", name])
    return code == 0 and "install ok installed" in out


def ready():
    return bool(shutil.which("umu-run"))


def install_drivers():
    code, out = capture(["pkexec", "sh", "-c", DRIVER_SETUP])
    if code in (126, 127):
        raise Stop("Permission was not given, so the graphics libraries were not installed.")
    if code:
        raise Stop("Installation failed:\n" + out[-1500:])


def install_umu():
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "umu.tar"
        try:
            with urllib.request.urlopen(UMU_URL, timeout=60) as src:
                archive.write_bytes(src.read())
        except OSError as err:
            raise Stop(f"Could not download umu-launcher: {err}")
        if hashlib.sha256(archive.read_bytes()).hexdigest() != UMU_SHA256:
            raise Stop("The umu-launcher download failed its checksum. Nothing was installed.")
        with tarfile.open(archive) as tar:
            DATA.mkdir(parents=True, exist_ok=True)
            tar.extractall(DATA, filter="data")
    target = DATA / "umu" / "umu-run"
    if not target.is_file():
        raise Stop("The download did not contain umu-run.")
    target.chmod(0o755)


def set_up():
    if not ready():
        install_umu()
    # Steam users usually have the 32-bit graphics libraries already.
    if can_auto_install() and not all(map(installed_package, DRIVERS)):
        install_drivers()


# ---------- what is already installed ----------

def steam_roots():
    home = Path.home()
    roots = [home / ".steam/root", home / ".steam/steam", home / ".local/share/Steam",
             home / ".steam/debian-installation",
             home / "snap/steam/common/.local/share/Steam",
             home / ".var/app/com.valvesoftware.Steam/.local/share/Steam"]
    return list(dict.fromkeys(r.resolve() for r in roots if r.is_dir()))


def proton_builds():
    """Return [(path, label)] for Proton from Steam, ProtonPlus and similar tools."""
    folders = [Path("/usr/share/steam/compatibilitytools.d")]
    for root in steam_roots():
        folders.append(root / "compatibilitytools.d")
        libraries = [root]
        try:  # Steam libraries on other drives
            text = (root / "steamapps/libraryfolders.vdf").read_text(errors="replace")
            libraries += [Path(x) for x in re.findall(r'"path"\s+"([^"]+)"', text)]
        except OSError:
            pass
        folders += [lib / "steamapps/common" for lib in libraries]
    found = {}
    for folder in folders:
        try:
            for build in folder.iterdir():
                if (build / "proton").is_file():
                    found[str(build.resolve())] = build.name
        except OSError:
            continue

    def newest_ge_first(item):
        name = item[1]
        return ("GE-Proton" in name, [int(n) for n in re.findall(r"\d+", name)])

    return sorted(found.items(), key=newest_ge_first, reverse=True)


# ---------- commands to show when something is missing ----------

COMMANDS = {
    "apt-get": {
        "proton": "sudo dpkg --add-architecture i386\nsudo apt update\n"
                  "sudo apt install libgl1-mesa-dri:i386 libvulkan1:i386 "
                  "mesa-vulkan-drivers:i386",
        "tools": "sudo apt install udisks2 util-linux",
        "7zip": "sudo apt install 7zip",
    },
    "dnf": {
        "proton": "sudo dnf install mesa-dri-drivers.i686 vulkan-loader.i686 "
                  "mesa-vulkan-drivers.i686",
        "tools": "sudo dnf install udisks2 util-linux",
        "7zip": "sudo dnf install 7zip",
    },
    "pacman": {
        "proton": "# Enable the multilib repository in /etc/pacman.conf first\n"
                  "sudo pacman -Syu lib32-mesa lib32-vulkan-icd-loader\n"
                  "# plus the lib32 Vulkan driver for your graphics card",
        "tools": "sudo pacman -S udisks2 util-linux",
        "7zip": "sudo pacman -S 7zip",
    },
    "zypper": {
        "proton": "sudo zypper install Mesa-dri-32bit libvulkan1-32bit\n"
                  "# plus the 32-bit Vulkan driver for your graphics card",
        "tools": "sudo zypper install udisks2 util-linux-systemd",
        "7zip": "sudo zypper install 7zip",
    },
}


def package_manager():
    return next((m for m in COMMANDS if shutil.which(m)), None)


def commands_for(need):
    manager = package_manager()
    if manager:
        text = COMMANDS[manager][need]
    else:
        text = {"proton": "# Install your distro's 32-bit graphics and Vulkan drivers",
                "tools": "# Install udisks2 and util-linux", "7zip": "# Install 7-Zip"}[need]
    if need == "proton" and not shutil.which("umu-run"):
        text += ("\n\n# umu-launcher: the Install button can add it without a password,"
                 "\n# or see https://github.com/Open-Wine-Components/umu-launcher")
    return text


def can_auto_install():
    return bool(shutil.which("apt-get") and shutil.which("pkexec"))


# ---------- discs ----------

def mount(iso):
    code, out = capture(["udisksctl", "loop-setup", "-r", "-f", iso])
    found = re.search(r"(/dev/loop\d+)", out)
    if code or not found:
        raise Stop(f"Could not attach {iso}\n{out}")
    dev = found.group(1)
    for _ in range(20):  # the desktop may automount it first
        capture(["udisksctl", "mount", "-b", dev])
        code, out = capture(["findmnt", "-n", "-o", "TARGET", "--source", dev])
        if code == 0 and out.strip():
            return dev, Path(out.strip().splitlines()[0])
        time.sleep(0.25)
    unmount(dev)
    raise Stop(f"Could not mount {iso}")


def unmount(dev):
    capture(["udisksctl", "unmount", "-b", dev])
    capture(["udisksctl", "loop-delete", "-b", dev])


def find_setup(folder):
    for path in sorted(folder.iterdir()):
        match = SETUP_RE.match(path.name)
        if match:
            kind, num = match.groups()
            return path, f"{kind.upper()}{int(num)}" if kind else "BASE"
    raise Stop("No Sims 3 setup program was found on this disc.")


def identify(iso):
    dev, folder = mount(iso)
    try:
        return find_setup(folder)[1]
    finally:
        unmount(dev)


# ---------- Proton ----------

def tree_size(folder):
    """Bytes in a folder. Never follows links: Proton links z: to the whole computer."""
    total, stack = 0, [folder]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue  # installers delete temporary files as they go
        except OSError:
            continue
    return total


def gigabytes(size):
    return f"{size / 1e9:.1f} GB" if size >= 1e9 else f"{size / 1e6:.0f} MB"


def prefix_processes(prefix):
    """Processes belonging to this game folder, and to no other one."""
    prefix = str(prefix)
    try:
        info = os.stat(prefix)
        server_dir = f"server-{info.st_dev:x}-{info.st_ino:x}"
    except OSError:
        server_dir = None
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            environ = (entry / "environ").read_bytes().split(b"\0")
            value = next((os.fsdecode(e[11:]) for e in environ
                          if e.startswith(b"WINEPREFIX=")), "").rstrip("/")
            ours = value == prefix or value.startswith(prefix + "/")
            if not ours and server_dir:
                ours = os.path.basename(os.readlink(entry / "cwd")) == server_dir
            if ours:
                found.append(int(entry.name))
        except OSError:
            continue
    return found


def stop_windows(prefix):
    """Close every Windows program running in this folder."""
    for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
        deadline = time.time() + wait
        pids = prefix_processes(prefix)
        for pid in pids:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        while pids and time.time() < deadline:
            time.sleep(0.2)
            pids = prefix_processes(prefix)
        if not pids:
            return
    raise Stop("Some Windows programs could not be closed.")


# Once an installer has closed, how long to wait for leftovers that write nothing.
LEFTOVER_LIMIT = 180


def wait_for(proc, cancel=None, tick=None):
    """Wait for a process, reporting progress and stopping early when cancelled."""
    while True:
        try:
            return proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            if cancel and cancel.is_set():
                raise Cancelled("Cancelled")
            if tick:
                tick()


DEFAULT_SETTINGS = {"proton": "", "graphics": True, "fps": 60}


def read_settings(prefix):
    saved = read_json(prefix / SETTINGS, {})
    return {key: saved.get(key, value) for key, value in DEFAULT_SETTINGS.items()}


def save_settings(prefix, settings):
    write_json(prefix / SETTINGS, {"runner": "proton", **settings})


def made_with_wine(prefix):
    """Versions before 1.6 could install with plain Wine."""
    return read_json(prefix / SETTINGS, {}).get("runner", "wine") != "proton"


def run_windows(prefix, settings, args, extra_paths=(), cancel=None, tick=None):
    """Run a Windows program and wait until everything it started has exited."""
    env = dict(os.environ, WINEPREFIX=str(prefix), GAMEID="0")
    env.pop("PROTONPATH", None)  # without it, umu uses the latest UMU-Proton
    if settings["proton"]:
        env["PROTONPATH"] = settings["proton"]
    if extra_paths:  # let Proton's container see the disc
        env["PRESSURE_VESSEL_FILESYSTEMS_RW"] = ":".join(map(str, extra_paths))
    log.info("RUN umu-run %s", shlex.join(map(str, args)))
    log.info("ENV %s", {k: env[k] for k in ("WINEPREFIX", "PROTONPATH", "GAMEID",
                        "PRESSURE_VESSEL_FILESYSTEMS_RW") if k in env})
    started = time.time()
    with open(LOG, "a") as out:
        proc = subprocess.Popen(["umu-run", *map(str, args)], env=env, cwd=prefix,
                                stdout=out, stderr=subprocess.STDOUT)
        try:
            code = wait_for(proc, cancel, tick)
            # Installers can hand over to a second program and exit early.
            time.sleep(1)
            if prefix_processes(prefix):
                log.info("Waiting for Proton to finish")
            closed = time.time()
            while prefix_processes(prefix):
                if cancel and cancel.is_set():
                    raise Cancelled("Cancelled")
                idle = tick() if tick else None
                if idle is None:  # this step can't measure activity, so go by time alone
                    idle = time.time() - closed > LEFTOVER_LIMIT
                if idle:
                    log.info("Background programs are idle; not waiting any longer")
                    break
                time.sleep(1)
        except Cancelled:
            log.info("Cancelled: closing Windows programs")
            stop_windows(prefix)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            raise
    log.info("EXIT %s after %.0f s", code, time.time() - started)
    return code


def create_prefix(prefix, settings, cancel=None, tick=None):
    code = run_windows(prefix, settings, [""], cancel=cancel, tick=tick)
    if not (prefix / "drive_c").is_dir():
        raise Stop(f"Proton could not set up the game folder (code {code}).")


# ---------- checks and rollback ----------

def game_folders(prefix):
    """Names of installed Sims 3 game and pack folders."""
    return {p.parent.parent.name
            for p in prefix.glob("drive_c/Program Files*/*/*/Game/Bin")}


def game_version(prefix):
    for path in prefix.glob("drive_c/Program Files*/*/The Sims 3/Game/Bin/skuversion.txt"):
        try:
            found = re.search(r"\d+\.\d+[\d.]*", path.read_text(errors="replace"))
        except OSError:
            continue
        if found:
            return found.group(0)
    return None


def patched(prefix):
    """True if the game is already at 1.67 or newer, so the Super Patch has nothing to do."""
    found = re.match(r"1\.(\d+)", game_version(prefix) or "")
    return bool(found) and int(found[1]) >= 67


def patch_problem(path):
    """Why a chosen file can't be the Super Patch, or None if it looks usable."""
    try:
        with open(path, "rb") as source:
            header = source.read(2)
        size = os.path.getsize(path)
    except OSError as err:
        return f"The file could not be read: {err.strerror}"
    if header != b"MZ":
        return "This is not a Windows program. The download may be incomplete or a web page."
    if SETUP_RE.match(os.path.basename(path)):
        return "This is a disc installer, not the Super Patch."
    if size < 1_000_000:
        return f"This file is only {size // 1000} KB, so it is not the full patch."
    return None


def changed_since(prefix, started):
    """Bytes in the program folders written since a moment, overwritten files included."""
    total = 0
    for root in prefix.glob("drive_c/Program Files*"):
        for folder, _folders, files in os.walk(root):
            for name in files:
                try:
                    info = os.lstat(os.path.join(folder, name))
                except OSError:
                    continue
                if info.st_ctime >= started:
                    total += info.st_size
    return total


def registered_games(prefix):
    """The Sims entries that installers have made in the Windows registry."""
    try:
        text = (prefix / "system.reg").read_text(errors="replace")
    except OSError:
        return set()
    return {key for key in re.findall(r"^\[(.+?)\]", text, re.M) if "sims" in key.lower()}


def restore_point(prefix):
    return prefix.with_name(f".{prefix.name}.sims3-restore")


def delete_tree(folder):
    if folder.is_symlink() or folder.resolve() in (Path.home().resolve(), Path("/")):
        raise Stop(f"Refusing to delete {folder}")
    if folder.exists():
        log.info("DELETE %s", folder)
        try:
            shutil.rmtree(folder)
        except PermissionError:  # folders copied from a disc can be read-only
            for path, _folders, _files in os.walk(folder):
                os.chmod(path, 0o700)
            shutil.rmtree(folder)


def make_restore_point(prefix, cancel, tick):
    target = restore_point(prefix)
    part = target.with_name(target.name + ".part")
    delete_tree(part)
    log.info("Copying %s -> %s", prefix, target)
    proc = subprocess.Popen(["cp", "-a", "--reflink=auto", "--", str(prefix), str(part)])
    try:
        code = wait_for(proc, cancel, lambda: tick(part))
    except Cancelled:
        proc.kill()
        proc.wait()
        delete_tree(part)
        raise
    if code:
        delete_tree(part)
        raise Stop("The restore point could not be made. Nothing was changed.")
    part.rename(target)


def go_back(prefix):
    """Replace the game folder with its restore point."""
    point = restore_point(prefix)
    if not point.is_dir():
        raise Stop("The restore point is missing, so nothing was undone.")
    stop_windows(prefix)
    delete_tree(prefix)
    point.rename(prefix)
    log.info("Restored %s", prefix)


def set_drive(prefix, folder, dev):
    devices = prefix / "dosdevices"
    devices.mkdir(exist_ok=True)
    for name, target in (("d:", folder), ("d::", dev)):
        link = devices / name
        if link.is_symlink():
            link.unlink()
        link.symlink_to(target)


def find_game(prefix):
    """The program that starts the game itself, skipping EA's launcher."""
    for pattern in ("*/*/Game/Bin", "**/Game/Bin"):
        # The main game first: packs live in folders with longer names.
        folders = sorted((prefix / "drive_c").glob(f"Program Files*/{pattern}"),
                         key=lambda p: len(str(p)))
        files = [{f.name.lower(): f for f in folder.glob("*.[eE][xX][eE]")}
                 for folder in folders]
        # Disc installs use TS3W.exe. The rest are only fallbacks.
        for name in ("ts3w.exe", "ts3.exe", "sims3launcherw.exe", "sims3launcher.exe"):
            for found in files:
                if name in found:
                    return found[name]
    return None


def desktop_quote(value):
    value = re.sub(r'([\\"`$])', r"\\\1", value).replace("%", "%%")
    return '"' + value.replace("\\", "\\\\") + '"'


def shortcut_script(prefix, settings, game):
    env = [f"WINEPREFIX={shlex.quote(str(prefix))}", "GAMEID=0"]
    if settings["proton"]:
        env.append(f"PROTONPATH={shlex.quote(settings['proton'])}")
    if settings["fps"]:
        env.append(f"DXVK_FRAME_RATE={settings['fps']}")
    if has_cpu_fix(prefix):
        env.append(f"WINEDLLOVERRIDES={shlex.quote(LOADER_OVERRIDE)}")
    tool = shlex.quote(shutil.which("umu-run") or "umu-run")
    fallback = ""
    if settings["proton"].startswith("/"):
        # If that build was removed, let umu fetch a current one.
        fallback = '[ -d "$PROTONPATH" ] || export PROTONPATH=GE-Proton\n'
    return ("#!/bin/sh\n" + "".join(f"export {e}\n" for e in env) + fallback
            + f"cd {shlex.quote(str(game.parent))} || exit 1\n"
            + f"LOG={shlex.quote(str(GAME_LOG))}\n"
            + 'if { true >>"$LOG"; } 2>/dev/null; then exec >"$LOG" 2>&1; fi\n'
            + f"exec {tool} {shlex.quote(game.name)}\n")


def make_shortcut(prefix, settings):
    game = find_game(prefix)
    if not game:
        return False
    script = prefix / "play.sh"
    script.write_text(shortcut_script(prefix, settings, game))
    script.chmod(0o755)
    return True


def shortcut_file(kind):
    """Where the applications menu or desktop shortcut goes, or None."""
    if kind == "menu":
        return DESKTOP
    folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP)
    if not folder or not os.path.isdir(folder) or Path(folder) == Path.home():
        return None
    return Path(folder) / "The Sims 3.desktop"


def has_shortcut(kind, prefix):
    path = shortcut_file(kind)
    try:
        return bool(path) and desktop_quote(str(prefix / "play.sh")) in path.read_text()
    except OSError:
        return False


def add_shortcut(kind, prefix, settings):
    if not shortcut_current(prefix, settings) and not make_shortcut(prefix, settings):
        raise Stop("The game was not found in this folder.")
    path = shortcut_file(kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[Desktop Entry]\nType=Application\nName=The Sims 3\n"
                    f"Exec={desktop_quote(str(prefix / 'play.sh'))}\n"
                    "Icon=applications-games\nCategories=Game;\n")
    log.info("SHORTCUT added: %s", path)
    if kind == "desktop":  # Ubuntu's desktop only starts files that are marked as trusted
        path.chmod(0o755)
        capture(["gio", "set", str(path), "metadata::trusted", "true"])


def remove_shortcut(kind, prefix):
    if has_shortcut(kind, prefix):
        shortcut_file(kind).unlink()
        log.info("SHORTCUT removed: %s", shortcut_file(kind))


def shortcut_current(prefix, settings):
    game = find_game(prefix)
    try:
        return bool(game) and (prefix / "play.sh").read_text() == shortcut_script(
            prefix, settings, game)
    except OSError:
        return False


def start_game(prefix):
    """Start the installed game and return the process to follow."""
    settings = read_settings(prefix)
    if not shortcut_current(prefix, settings) and not make_shortcut(prefix, settings):
        raise Stop("The game was not found in this folder.")
    log.info("PLAY %s", prefix)
    # In its own session, so the game stays open when this app is closed.
    return subprocess.Popen([str(prefix / "play.sh")], start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def game_running(prefix):
    game = find_game(prefix)
    for pid in prefix_processes(prefix) if game else []:
        try:
            if game.name.lower() in Path(f"/proc/{pid}/cmdline").read_text(
                    errors="replace").lower():
                return True
        except OSError:
            pass  # it has just closed
    return False


def count_packs(codes):
    """For example "Base game + 11 expansions and 9 stuff packs installed"."""
    counts = [(sum(c.startswith("EP") for c in codes), "expansion"),
              (sum(c.startswith("SP") for c in codes), "stuff pack")]
    parts = [f"{n} {word}{'' if n == 1 else 's'}" for n, word in counts if n]
    return "Base game" + (f" + {' and '.join(parts)}" if parts else "") + " installed"


def saves_folder(prefix):
    """The game's Documents folder if it holds saved games, or None."""
    for saves in sorted(prefix.glob("drive_c/users/*/Documents/Electronic Arts/*/Saves")):
        try:
            if any(saves.iterdir()):
                return saves.parent.resolve()
        except OSError:
            continue
    return None


def backup_saves(prefix):
    """Proton keeps saves inside the game folder, so copy them out before removal."""
    saves = saves_folder(prefix)
    if not saves or not saves.is_relative_to(prefix.resolve()):
        return None  # none, or already outside
    target = Path.home() / f"Sims3-saves-{time.strftime('%Y%m%d-%H%M%S')}"
    log.info("Backing up saves %s -> %s", saves, target)
    shutil.copytree(saves, target, symlinks=True)
    return target


# ---------- graphics card ----------

BACKUP = ".before-sims3-installer"  # the old name, so existing backups are still found
# The rule the game uses to rate a brand's best cards. Our card takes its place.
BEST_CARD_RULE = {0x1002: "HD 29?0", 0x10de: "8800"}


def card_name(text, vendor):
    """A plain name: the game's files give * and ? a special meaning."""
    inner = re.findall(r"\[([^\]]+)\]", text)
    name = (inner[-1] if inner else text).split("/")[0]
    name = " ".join(re.sub(r"\((TM|R)\)|[^A-Za-z0-9 ]", " ", name).split())
    return name or {0x1002: "Radeon", 0x10de: "GeForce"}.get(vendor, "Graphics card")


@functools.lru_cache(maxsize=1)
def card_in_computer():
    """(vendor, device, name) of the main graphics card, or None."""
    cards = []
    for device in Path("/sys/bus/pci/devices").glob("*"):
        try:
            if not (device / "class").read_text().startswith("0x03"):
                continue
            vendor = int((device / "vendor").read_text(), 16)
            number = int((device / "device").read_text(), 16)
        except (OSError, ValueError):
            continue
        try:
            memory = int((device / "mem_info_vram_total").read_text())
        except (OSError, ValueError):
            memory = 0
        # Separate cards beat graphics built into the processor.
        cards.append((vendor == 0x10de, memory, vendor, number, device.name))
    if not cards:
        return None
    _, _, vendor, number, slot = max(cards)
    name = ""
    if shutil.which("lspci"):
        out = capture(["lspci", "-s", slot], show_output=False)[1]
        name = out.split(": ", 1)[-1].split(" (rev")[0].strip()
    return vendor, number, card_name(name, vendor)


def card_seen_by_game(prefix):
    """What the game wrote about the card when it last ran, or None."""
    try:
        path = next(p for p in game_documents(prefix).glob("*")
                    if p.name.lower() == "deviceconfig.log")
        text = path.read_text(errors="replace")
    except (Stop, StopIteration, OSError):
        return None
    ids = re.search(r"Vendor:\s*([0-9a-f]{4}),\s*Device:\s*([0-9a-f]{4})", text, re.I)
    if not ids:
        return None
    vendor, number = (int(x, 16) for x in ids.groups())
    name = re.search(r"Name \(driver\):[ \t]*(.+)", text)
    match = re.search(r"Found:\s*(\d+),\s*Matched:\s*(\d+)", text)
    rating = re.search(r"GPU:\s*(\d+)\s+GPU Memory:\s*(\d+)\s+CPU:\s*(\d+)", text)
    return {"rating": tuple(map(int, rating.groups())) if rating else None,
            "card": (vendor, number, card_name(name.group(1) if name else "", vendor)),
            "known": bool(match) and match.group(1) != "0" and match.group(2) != "0",
            "time": path.stat().st_mtime}


def graphics_files(prefix):
    """Pairs of (GraphicsCards.sgr, GraphicsRules.sgr), one per game folder."""
    pairs = []
    for folder in sorted(prefix.glob("drive_c/Program Files*/*/*/Game/Bin")):
        names = {f.name.lower(): f for f in folder.iterdir()}
        if "graphicscards.sgr" in names and "graphicsrules.sgr" in names:
            pairs.append((names["graphicscards.sgr"], names["graphicsrules.sgr"]))
    return pairs


def add_card(text, card):
    """Add a card to GraphicsCards.sgr. Returns (new text, name the game will use)."""
    vendor, number, name = card
    end = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    for index, line in enumerate(lines):
        ids = re.match(r'\s*vendor\s+"[^"]*"((?:\s+0x[0-9a-f]+)+)', line, re.I)
        if not ids or vendor not in [int(x, 16) for x in ids.group(1).split()]:
            continue
        indent = "\t"
        for entry in lines[index + 1:]:
            if re.match(r"\s*(vendor|end)\b", entry, re.I):
                break
            known = re.match(r'(\s*)card\s+0x([0-9a-f]+)\s+"([^"]*)"', entry, re.I)
            if known:
                indent = known.group(1)
                if int(known.group(2), 16) == number:
                    return text, known.group(3)
        lines.insert(index + 1, f'{indent}card 0x{number:04x} "{name}"')
        return end.join(lines) + (end if text.endswith("\n") else ""), name
    raise Stop("The game's card list has no section for this brand of card.")


def rate_card(text, vendor, name):
    """Give the card the top rating in GraphicsRules.sgr."""
    rule = BEST_CARD_RULE.get(vendor)
    if f'"*{name}*"' in text or not rule:
        return text
    if f'"*{rule}*"' not in text:
        raise Stop("The rating for this brand of card was not found in the game's rules.")
    return text.replace(f'"*{rule}*"', f'"*{name}*"', 1)


def fix_texture_memory(text):
    """Stop the game from assuming 32 MB when it can't measure the card's memory."""
    return re.sub(
        r"(if\s*\(\s*\$textureMemory\s*==\s*0\s*\)\s*?\r?\n\s*seti\s+textureMemory\s+)32"
        r"(\s*?\r?\n\s*)(setb\s+textureMemorySizeOK\s+false)", r"\g<1>1024\2# \3", text, count=1)


def rate_processor(text):
    """Rate every processor as the best, since the game underrates modern ones."""
    return re.sub(r"(seti\s+cpuLevel(?:Uber|High|Medium|Low)\s+)\d+", r"\g<1>4", text)


def set_up_graphics(prefix):
    """Teach the game about this computer's graphics card. Returns the card's name."""
    seen = card_seen_by_game(prefix)
    # Proton can present a different card to the game, so its own log is the best source.
    card = seen["card"] if seen else card_in_computer()
    if not card:
        raise Stop("No graphics card was found.")
    pairs = graphics_files(prefix)
    if not pairs:
        raise Stop("The game's graphics files were not found.")
    log.info("GRAPHICS card %04x:%04x %s, from %s", *card,
             "the game" if seen else "the computer")
    changes = []
    for cards, rules in pairs:  # work everything out before writing anything
        card_text, name = add_card(cards.read_bytes().decode("latin-1"), card)
        rule_text = rules.read_bytes().decode("latin-1")
        rule_text = rate_processor(fix_texture_memory(rate_card(rule_text, card[0], name)))
        changes += [(cards, card_text), (rules, rule_text)]
    for path, text in changes:
        if path.read_bytes() != text.encode("latin-1"):
            backup = path.with_name(path.name + BACKUP)
            if not backup.exists():
                shutil.copy2(path, backup)
            path.write_bytes(text.encode("latin-1"))
            log.info("GRAPHICS changed %s", path)
    return card[2]


def undo_graphics(prefix):
    for pair in graphics_files(prefix):
        for path in pair:
            backup = path.with_name(path.name + BACKUP)
            if backup.exists():
                backup.replace(path)
                log.info("GRAPHICS restored %s", path)


def graphics_unfinished(prefix):
    """True when the rules still hold settings that this app would correct."""
    for _cards, rules in graphics_files(prefix):
        text = rules.read_bytes().decode("latin-1")
        if rate_processor(fix_texture_memory(text)) != text:
            return True
    return False


def graphics_status(prefix):
    """(description, whether it is set up, whether setting it up would help)."""
    files = [f for pair in graphics_files(prefix) for f in pair]
    ready = any(f.with_name(f.name + BACKUP).exists() for f in files)
    seen, unfinished = card_seen_by_game(prefix), graphics_unfinished(prefix)
    if ready and not unfinished and (
            not seen or seen["time"] < max(f.stat().st_mtime for f in files)):
        return "Set up. Start the game once, then come back to check.", True, False
    if not seen:
        card = card_in_computer()
        found = card[2] if card else "no graphics card"
        return f"{'Partly' if ready else 'Not'} set up. Found {found}.", ready, bool(card)
    name = seen["card"][2]
    if not seen["known"]:
        return f"The game doesn't recognise your {name}", ready, True
    text = f"The game recognises your {name}"
    if seen["rating"]:
        text += ("\nIts ratings: graphics {} of 5, graphics memory {} of 4, processor {} of 4"
                 .format(*seen["rating"]))
    return text, True, unfinished


# ---------- processor ----------

S3SS_URL = ("https://github.com/sims3fiend/Sims3SettingsSetter/releases/download/1.6.3/"
            "Sims3SettingsSetter.asi")
S3SS_SHA256 = "69ce87ee84528748ee1f19c1f7cb2183e8e8cb7f7cae57cdb64098a7ebcdc13a"
S3SS_PAGE = "https://github.com/sims3fiend/Sims3SettingsSetter"
# The small loader that makes the game pick up .asi files. The game loads it as wininet.dll.
LOADER_URL = ("https://github.com/ThirteenAG/Ultimate-ASI-Loader/releases/download/v9.7.4/"
              "Ultimate-ASI-Loader.zip")
LOADER_SHA256 = "952cebfc30d525afc2bdbaca954329d405ded3aa688a83027354dae14dfd5c5f"
LOADER_DLL_SHA256 = "d5a059aa467a7a7127c8f6169f79fa63ff0f55986ee9eb2fd9a281bebf2aa2e6"
LOADER_OVERRIDE = "wininet=n,b"
# Intel 12th generation and newer: Alder, Raptor, Meteor, Arrow, Lunar and Panther Lake.
NEW_INTEL = {0x97, 0x9a, 0xbe, 0xb7, 0xba, 0xbf, 0xaa, 0xac, 0xb5, 0xc5, 0xc6, 0xbd, 0xcc}


def processor():
    """(name, need): need is "required", "optional" or "none"."""
    try:
        text = Path("/proc/cpuinfo").read_text()
    except OSError:
        text = ""

    def field(name):
        found = re.search(rf"^{name}\s*:\s*(.+)$", text, re.M)
        return found.group(1).strip() if found else ""

    name = " ".join(re.sub(r"\((R|TM)\)|\bCPU\b|@.*|\d+-Core Processor", " ",
                           field("model name")).split()) or "Unknown processor"
    family, model = (int(field(f) or 0) for f in ("cpu family", "model"))
    if field("vendor_id") == "GenuineIntel":
        hybrid = Path("/sys/devices/cpu_atom").exists()
        new = hybrid or family > 6 and family != 15 or family == 6 and model in NEW_INTEL
        return name, "required" if new else "none"
    # Ryzens with several core groups can gain from better thread placement.
    groups = set()
    for path in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cache/index3/shared_cpu_list"):
        try:
            groups.add(path.read_text().strip())
        except OSError:
            continue
    return name, "optional" if len(groups) > 1 else "none"


PROCESSOR_ADVICE = {
    "required": "Recommended: without this fix, disc versions of the game crash at the start "
                "on Intel 12th generation and newer.",
    "optional": "No fix needed. Your processor has several groups of cores, so this mod may "
                "make the game a little smoother.",
    "none": "No fix needed for this processor.",
}


def fetch_checked(url, checksum):
    """Download a file and make sure it is exactly the one this app was tested with."""
    log.info("Downloading %s", url)
    try:
        with urllib.request.urlopen(url, timeout=60) as source:
            data = source.read()
    except OSError as err:
        raise Stop(f"The download failed: {err}")
    if hashlib.sha256(data).hexdigest() != checksum:
        raise Stop("The download failed its checksum, so it was not used.")
    return data


def has_cpu_fix(prefix):
    game = find_game(prefix)
    return bool(game) and (game.parent / "Sims3SettingsSetter.asi").exists()


def is_our_loader(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() == LOADER_DLL_SHA256


def install_cpu_fix(prefix):
    game = find_game(prefix)
    if not game:
        raise Stop("The game was not found in this folder.")
    loader = game.parent / "wininet.dll"
    if loader.exists() and not is_our_loader(loader):
        raise Stop("Another mod already uses wininet.dll in the game's Bin folder.")
    mod = fetch_checked(S3SS_URL, S3SS_SHA256)
    archive = fetch_checked(LOADER_URL, LOADER_SHA256)
    with tempfile.TemporaryFile() as file:
        file.write(archive)
        with zipfile.ZipFile(file) as source:
            loader.write_bytes(source.read("dinput8.dll"))
    (game.parent / "Sims3SettingsSetter.asi").write_bytes(mod)
    log.info("CPU FIX installed in %s", game.parent)


def remove_cpu_fix(prefix):
    game = find_game(prefix)
    if not game:
        return
    (game.parent / "Sims3SettingsSetter.asi").unlink(missing_ok=True)
    loader = game.parent / "wininet.dll"
    if loader.exists() and is_our_loader(loader) and not list(game.parent.glob("*.asi")):
        loader.unlink()
    log.info("CPU FIX removed from %s", game.parent)


# ---------- the game's own options ----------

# From the NRaas quick start guide: hide objects, high tree detail, and no in-game shop,
# memories or interactive loading screens.
GAME_OPTIONS = {"objecthiding": "1", "treequality": "3", "enableingamestore": "0",
                "enablememories": "0", "enableinteractiveloading": "0"}


def options_file(prefix):
    try:
        return next((p for p in game_documents(prefix).glob("*")
                     if p.name.lower() == "options.ini"), None)
    except Stop:
        return None


def read_options(path):
    text = path.read_bytes().decode("utf-8", "surrogateescape")
    return text, {k.lower(): v for k, v in
                  re.findall(r"^[ \t]*(\w+)[ \t]*=[ \t]*([^\r\n]*?)[ \t]*\r?$", text, re.M)}


def options_set(prefix):
    """True or False, or None before the game has made its options file."""
    path = options_file(prefix)
    if not path:
        return None
    try:
        values = read_options(path)[1]
    except OSError:
        return None
    return all(values.get(k) == v for k, v in GAME_OPTIONS.items())


def set_game_options(prefix):
    path = options_file(prefix)
    if not path:
        raise Stop("Start the game once to its main menu and quit, then try again.")
    if prefix_processes(prefix):
        raise Stop("Quit the game first. It saves its own options when it closes.")
    text, values = read_options(path)
    end = "\r\n" if "\r\n" in text else "\n"
    for key, value in GAME_OPTIONS.items():
        if key in values:
            text = re.sub(rf"^([ \t]*{key}[ \t]*=[ \t]*)[^\r\n]*", rf"\g<1>{value}", text,
                          count=1, flags=re.M | re.I)
        else:
            line = f"{key} = {value}{end}"
            text = re.sub(r"^\[options\][ \t]*\r?\n", lambda m, line=line: m.group(0) + line,
                          text, count=1, flags=re.M | re.I)
    backup = path.with_name(path.name + BACKUP)
    if not backup.exists():
        shutil.copy2(path, backup)
    path.write_bytes(text.encode("utf-8", "surrogateescape"))
    log.info("OPTIONS set in %s", path)


# ---------- mods ----------

MTS_PAGE = ("https://modthesims.info/wiki.php?title="
            "Game_Help:Installing_Sims_3_Package_Files/Setup_and_Files")
FRAMEWORK = {
    "page": MTS_PAGE, "download": "http://chii.modthesims.info/FrameworkSetup.zip",
    "browser": "http://chii.modthesims.info/FrameworkSetup.zip",
    "file": re.compile(r"^FrameworkSetup.*\.zip$", re.I), "avoid": None,
}
NRAAS = "Twallan and Chain_Reaction"
MODS = [
    {**FRAMEWORK, "key": "nointro", "title": "No Intro", "from": "Mod The Sims",
     "by": "Rick",
     "about": "Skips the opening movies.", "package": re.compile(r"no[\W_]*intro", re.I)},
    {**FRAMEWORK, "key": "nosparkles", "title": "No Build Sparkles", "from": "Mod The Sims",
     "by": "HystericalParoxysm",
     "about": "Removes the sparkles when you build.",
     "package": re.compile(r"no[\W_]*build\w*spark", re.I)},
    {"key": "errortrap", "title": "NRaas ErrorTrap", "from": "NRaas", "by": NRAAS,
     "about": "Catches script errors and helps prevent save corruption.",
     "page": "https://www.nraas.net/community/ErrorTrap", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_ErrorTrap_P167_V100.zip",
     # ErrorTrap checks the game's build, so only the disc version of 1.67 will do.
     "file": re.compile(r"^NRaas_ErrorTrap.*167(?!.*steam).*\.zip$", re.I),
     "avoid": re.compile(r"^NRaas_ErrorTrap.*\.zip$", re.I),
     "package": re.compile(r"NRaas_ErrorTrap", re.I),
     "hint": "On the ErrorTrap page, pick the 1.67 download that is not the Steam one."},
    {"key": "overwatch", "title": "NRaas Overwatch", "from": "NRaas", "by": NRAAS,
     "about": "Cleans up stuck Sims, junk and errors while you play.",
     "page": "https://www.nraas.net/community/Overwatch", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_Overwatch_V123.zip",
     "file": re.compile(r"^(CR_)?NRaas_Overwatch(?!.*(tuning|popup)).*\.zip$", re.I),
     "avoid": None, "package": re.compile(r"NRaas_Overwatch", re.I),
     "hint": "On the Overwatch page, pick the main download for 1.67, not Tunings."},
    {"key": "traveler", "title": "NRaas Traveler", "from": "NRaas", "by": NRAAS,
     "about": "Fixes game-breaking bugs when Sims travel or move between worlds.",
     "page": "https://www.nraas.net/community/Traveler", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_Traveler_V90.zip",
     "file": re.compile(r"^NRaas_Traveler(?!.*tuning).*\.zip$", re.I), "avoid": None,
     "package": re.compile(r"NRaas_Traveler(?!.*tuning)", re.I),
     "hint": "On the Traveler page, pick the main download for 1.67."},
    {"key": "nocd", "title": "NRaas NoCD", "from": "NRaas", "by": NRAAS,
     "about": "Lets the game start without its disc in the drive. Only for discs you own.",
     "page": "https://www.nraas.net/community/NoCD", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_NoCD_V1.zip",
     "file": re.compile(r"^NRaas_NoCD(?!.*medieval).*\.zip$", re.I),
     "avoid": None, "package": re.compile(r"NRaas_NoCD(?!.*medieval)", re.I),
     "hint": "On the NoCD page, pick the main download for 1.67."},
    {"key": "register", "title": "NRaas Register", "from": "NRaas", "by": NRAAS, "optional": True,
     "about": "Controls town roles and services, such as paparazzi and tourists.",
     "page": "https://www.nraas.net/community/Register", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_Register_V81.zip",
     "file": re.compile(r"^NRaas_Register(?!.*tuning).*\.zip$", re.I), "avoid": None,
     "package": re.compile(r"NRaas_Register(?!.*tuning)", re.I),
     "hint": "On the Register page, pick the main download for 1.67."},
    {"key": "traffic", "title": "NRaas Traffic", "from": "NRaas", "by": NRAAS, "optional": True,
     "about": "Cuts down the number of unneeded cars in town.",
     "page": "https://www.nraas.net/community/Traffic", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_Traffic_V21.zip",
     "file": re.compile(r"^NRaas_Traffic(?!.*tuning).*\.zip$", re.I), "avoid": None,
     "package": re.compile(r"NRaas_Traffic(?!.*tuning)", re.I),
     "hint": "On the Traffic page, pick the main download for 1.67."},
    {"key": "mastercontroller", "title": "NRaas MasterController", "from": "NRaas", "by": NRAAS,
     "optional": True, "about": "A large menu for changing Sims and resetting the town.",
     "page": "https://www.nraas.net/community/MasterController", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_MasterController_V135.zip",
     "file": re.compile(r"^NRaas_MasterController(_V\d+[a-z]?)?( ?\(\d+\))?\.zip$", re.I),
     "avoid": None, "package": re.compile(r"^NRaas_MasterController(_V\d+)?\.package$", re.I),
     "hint": "On the MasterController page, pick the main download, not a module."},
    {"key": "gohere", "title": "NRaas GoHere", "from": "NRaas", "by": NRAAS, "optional": True,
     "about": "Fixes routing errors, when Sims get stuck finding their way.",
     "page": "https://www.nraas.net/community/GoHere", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_GoHere_V46.zip",
     "file": re.compile(r"^NRaas_GoHere(?!.*tuning).*\.zip$", re.I), "avoid": None,
     "package": re.compile(r"NRaas_GoHere(?!.*tuning)", re.I),
     "hint": "On the GoHere page, pick the main download for 1.67."},
    {"key": "consigner", "title": "NRaas Consigner", "from": "NRaas", "by": NRAAS, "optional": True,
     "about": "Fixes errors with consignment shop registers.",
     "page": "https://www.nraas.net/community/Consigner", "download": None,
     "browser": "https://www.nraas.net/community/download/NRaas_Consigner_V22.zip",
     "file": re.compile(r"^NRaas_Consigner(?!.*tuning).*\.zip$", re.I), "avoid": None,
     "package": re.compile(r"NRaas_Consigner(?!.*tuning)", re.I),
     "hint": "On the Consigner page, pick the main download for 1.67."},
]
# Seconds to wait for a direct download before opening the mod's page instead.
BROWSER_WAIT = 60


def package_lines(folder):
    return [f"PackedFile {folder}/{'*/' * n}*.package" for n in range(5)]


# The standard file from Mod The Sims, with the Windows line endings the game's own files use.
RESOURCE_CFG = "\r\n".join([
    "Priority 501",
    "DirectoryFiles Files/... autoupdate",
    "Priority 1000", *package_lines("Overrides"),
    "Priority 500", *package_lines("Packages"),
    "Priority 499", *package_lines("Test"),
    "Priority -50", *package_lines("Probation"),
    "Priority 500", "PackedFile DCCache/*.dbc", ""])
# What versions before 1.11.1 wrote.
SHORT_RESOURCE_CFG = "\n".join([
    "Priority 500", *package_lines("Packages"), "",
    "Priority 1000", *package_lines("Overrides"), ""])
GAME_CACHES = ("CASPartCache.package", "compositorCache.package", "scriptCache.package",
               "simCompositorCache.package", "socialCache.package")


def game_documents(prefix):
    """The game's own Documents folder, where it reads mods and keeps saves."""
    users = prefix / "drive_c/users"
    # Translated editions use a translated folder name, so look before assuming.
    for found in sorted(users.glob("*/Documents/Electronic Arts/*")):
        if found.is_dir() and re.search(r"sims.*3", found.name, re.I):
            return found.resolve()
    homes = [users / n for n in ("steamuser", GLib.get_user_name()) if (users / n).is_dir()]
    if not homes:
        raise Stop("The game's Documents folder was not found. Start the game once, "
                   "then try again.")
    return (homes[0] / "Documents").resolve() / "Electronic Arts" / "The Sims 3"


def installed_mod(mod, documents):
    mods = documents / "Mods"
    if mods.is_dir():
        for path in mods.rglob("*.package"):
            if mod["package"].search(path.name):
                return path
    return None


def resource_cfg(documents):
    """The file that tells the game to load mods, however its name is capitalised."""
    mods = documents / "Mods"
    if mods.is_dir():
        for path in mods.iterdir():
            if path.name.lower() == "resource.cfg":
                return path
    return None


def write_resource_cfg(documents):
    """Make Resource.cfg, or complete one from an older version. Others are left alone."""
    config = resource_cfg(documents)
    if config and config.read_bytes() != SHORT_RESOURCE_CFG.encode():
        return
    config = config or documents / "Mods" / "Resource.cfg"
    config.write_bytes(RESOURCE_CFG.encode())
    log.info("Wrote %s", config)


def download_edition(prefix):
    """True for EA's download edition, which runs SecuROM activation before the game."""
    try:
        text = (prefix / "system.reg").read_text(errors="replace")
    except OSError:
        return False
    entry = re.search(r"^\[Software\\\\(?:Wow6432Node\\\\)?Sims\\\\The Sims 3\](.*?)(?=^\[|\Z)",
                      text, re.M | re.S | re.I)
    return bool(entry and re.search(r'^"SKU"=dword:00000007$', entry.group(1), re.M))


DOWNLOAD_EDITION = ("This is EA's download edition of the game. Each time it starts, it runs EA's "
                    "SecuROM activation first, and mods only load after that has passed. NoCD "
                    "does not change this.")


def mods_check(prefix, documents):
    """Whether mods can load, and whether the game got that far: (good, title, text)."""
    packages = sorted((documents / "Mods").rglob("*.package")) if documents else []
    if not packages:
        return None, "No mods installed yet", ""
    broken = []
    for path in packages:
        try:
            with open(path, "rb") as source:
                if source.read(3) != b"DBP":
                    broken.append(path.name)
        except OSError:
            broken.append(path.name)
    if broken:
        return False, "Some mod files are damaged", (
            f"Delete these and install them again: {', '.join(broken)}")
    if not resource_cfg(documents):
        return False, "Resource.cfg is missing", "Install any mod below to put it back."
    count = f"{len(packages)} mod files are in the right place and readable."
    # The game writes this when it loads scripts, and adding a mod deletes it.
    if (documents / "scriptCache.package").exists():
        return True, "The game has started with these mods in place", (
            f"{count} To see them in the game, click City Hall or a computer and look for NRaas.")
    started = any((documents / n).exists() for n in ("DeviceConfig.log", "Options.ini"))
    if not started and download_edition(prefix):
        return False, "The game has not started yet, so no mods have loaded", (
            f"{count} {DOWNLOAD_EDITION}")
    return None, "Start the game once to load the mods", (
        f"{count} Come back here afterwards to see whether the game got to them.")


def install_mod(mod, archive, documents):
    """Copy a mod's .package files out of its zip. Returns the file names."""
    packages = documents / "Mods" / "Packages"
    added = []
    try:
        with zipfile.ZipFile(archive) as source:
            for item in source.infolist():
                name = item.filename.replace("\\", "/").rsplit("/", 1)[-1]
                if not name.lower().endswith(".package") or not mod["package"].search(name):
                    continue
                if item.file_size > 50_000_000:
                    raise Stop(f"{name} is far too large for this mod.")
                data = source.read(item)
                if data[:3] != b"DBP":
                    raise Stop(f"{name} is not a Sims 3 package.")
                packages.mkdir(parents=True, exist_ok=True)
                (packages / name).write_bytes(data)
                added.append(name)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as err:
        raise Stop(f"{Path(archive).name} could not be opened: {err}")
    if not added:
        raise Stop(f"{Path(archive).name} does not contain {mod['title']}.")
    write_resource_cfg(documents)
    clear_game_caches(documents)
    log.info("MOD %s: %s -> %s", mod["key"], added, packages)
    return added


MOD_SOURCES = "sims3_mods.json"
SOURCE_TEXT = {"downloads": "Installed from your Downloads folder ({})",
               "chosen": "Installed from the file you chose ({})",
               "direct": "Installed. This app downloaded it."}


def remember_source(prefix, mod, source, archive):
    known = read_json(prefix / MOD_SOURCES, {})
    known[mod["key"]] = [source, Path(archive).name]
    write_json(prefix / MOD_SOURCES, known)


def downloads_folder():
    return Path(GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
                or Path.home() / "Downloads")


def find_download(mod):
    """The newest finished download of a mod, or None."""
    try:
        files = sorted((p for p in downloads_folder().iterdir() if mod["file"].match(p.name)),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        return next((p for p in files if zipfile.is_zipfile(p)), None)
    except OSError:
        return None


def fetch(url, target, progress=None):
    request = urllib.request.Request(url, headers={"User-Agent": f"sim3tux/{VERSION}"})
    log.info("Downloading %s", url)
    with urllib.request.urlopen(request, timeout=30) as src, open(target, "wb") as out:
        got = 0
        while chunk := src.read(262144):
            out.write(chunk)
            got += len(chunk)
            if progress:
                progress(got)


# ---------- Tiny UI Fix ----------

# A script that makes a package to scale the interface, fitted to this game and its mods.
TINY_PAGE = "https://modthesims.info/d/681624/tiny-ui-fix-for-the-sims-3.html"
TINY_VERSION = "1.5.3"
TINY_FILES = {  # name: (checksum, addresses to try in turn)
    "powershell.tar.gz": (
        "8c0150127a24e1d2058b725d205fde9c64217934f9ff7bb1b5e14ccc68a2d798",
        ["https://github.com/PowerShell/PowerShell/releases/download/v7.6.11/"
         "powershell-7.6.11-linux-x64.tar.gz"]),
    "tiny-ui-fix.zip": (
        "438bcf1a09690ade78aed407a28355785d4e422ebf31df3ff9b04009360529f9",
        ["https://github.com/just-harry/tiny-ui-fix-for-ts3/releases/download/v1.5.3/"
         "tiny-ui-fix-for-ts3.zip"]),
    "s3pi.7z": (  # the library it uses, with the checksum and addresses its script lists
        "4597fcd8119d8e4d4daf40c80eef0c72cfcefff05315e526d40189a3bdaed804",
        ["https://sourceforge.net/projects/s3pi/files/17-0520-1823/"
         "s3pi_17-0520-1823.7z/download",
         "https://web.archive.org/web/20231221192710if_/https://master.dl.sourceforge.net/"
         "project/s3pi/17-0520-1823/s3pi_17-0520-1823.7z?viasf=1"]),
}
TINY_TOOLS = DATA / "tiny-ui-fix"
TINY_RECORD = "sims3_tinyui.json"
TINY_SIZES = [1.25, 1.5, 1.75, 2.0, 2.5, 3.0]
TINY_LIMIT = 20 * 60
TINY_DOWNLOAD = 74_300_000  # bytes in all three files
# What the script prints as it goes, how far along that is, and what to call it.
TINY_STEPS = [
    ("Trying to find your installation", 0.03, "Starting"),
    ("Checking the game folder", 0.08, "Looking through the game's files"),
    ("Finding resources across", 0.15, "Finding the menus and text"),
    ("Extracting assemblies", 0.3, "Reading the game's code"),
    ("Scaling the resources of the package", 0.4, "Making menus and text bigger"),
    ("Scaling images", 0.55, "Making the mouse pointer bigger"),
    ("Identifying layout-win-procs", 0.6, "Making menus and text bigger"),
    ("Applying the DuringUIScaling assembly patches", 0.65, "Fitting your mods to the new size"),
    ("generated UI-scaled package", 0.85, "Saving"),
    ("A UI-scaled package file was generated", 1.0, "Finishing"),
]
# On Linux the script asks for its folders by hand, because it does not pass on the ones it
# was given. This hands them over.
TINY_CALL = "Get-Sims3InstallationStateOnOtherOperatingSystems"
TINY_STARTER = """$ErrorActionPreference = 'Continue'
$Given = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot given.json) |
    ConvertFrom-Json -AsHashtable
& (Join-Path $PSScriptRoot Use-TinyUIFixForTS3.ps1) @Given
"""


def seven_zip():
    return next((tool for tool in ("7z", "7zz", "7za") if shutil.which(tool)), None)


def set_up_tiny(say, cancel=None):
    """Download the Tiny UI Fix and what it needs, once. Nothing is installed system-wide."""
    if (TINY_TOOLS / "ready").exists():
        return
    if platform.machine() not in ("x86_64", "AMD64"):
        raise Stop("This needs a 64-bit Intel or AMD computer.")
    if not seven_zip():
        raise Stop("7-Zip is needed to unpack a download. Install it with:\n"
                   + commands_for("7zip"))
    part = TINY_TOOLS.with_name("tiny-ui-fix.part")
    delete_tree(part)
    part.mkdir(parents=True)
    finished = 0

    def progress(got):
        if cancel and cancel.is_set():
            raise Cancelled("Cancelled")
        got = min(finished + got, TINY_DOWNLOAD)
        say(0.9 * got / TINY_DOWNLOAD,
            f"Downloading: {gigabytes(got)} of {gigabytes(TINY_DOWNLOAD)}")

    try:
        for name, (checksum, addresses) in TINY_FILES.items():
            for address in addresses:
                try:
                    progress(0)
                    fetch(address, part / name, progress)
                    if hashlib.sha256((part / name).read_bytes()).hexdigest() == checksum:
                        break
                    log.warning("Wrong checksum: %s", address)
                except OSError as err:
                    log.warning("Download failed: %s: %s", address, err)
            else:
                raise Stop(f"{name} could not be downloaded, or it was not the expected file.")
            finished += (part / name).stat().st_size
        say(0.93, "Unpacking")
        with tarfile.open(part / "powershell.tar.gz") as tar:
            tar.extractall(part / "powershell", filter="data")
        (part / "powershell/pwsh").chmod(0o755)
        with zipfile.ZipFile(part / "tiny-ui-fix.zip") as source:
            source.extractall(part / "script")
        library = part / "script/Binaries/DBPF"
        library.mkdir(parents=True, exist_ok=True)
        code, _text = capture([seven_zip(), "x", "-y", f"-o{library}", str(part / "s3pi.7z")])
        if code or not list(library.glob("s3pi.*.dll")):
            raise Stop("The s3pi library could not be unpacked.")
        script = part / "script/Use-TinyUIFixForTS3.ps1"
        text = script.read_bytes().decode("utf-8")
        call = re.compile(rf"^(\s*){TINY_CALL}(?=\r?$)", re.M)
        text, changed = call.subn(
            rf"\g<1>{TINY_CALL} $OverrideSims3Path $OverrideSims3UserDataPath "
            "$OverrideSims3GamePackPaths", text)
        if changed != 1:
            raise Stop("The Tiny UI Fix script is not the expected version.")
        script.write_bytes(text.encode("utf-8"))
        (part / "script/start.ps1").write_text(TINY_STARTER)
        for name in TINY_FILES:
            (part / name).unlink()
        (part / "ready").write_text(TINY_VERSION)
        delete_tree(TINY_TOOLS)
        part.rename(TINY_TOOLS)
    finally:
        delete_tree(part)


def tiny_package(documents):
    return documents / "Mods/TinyUIFix/tiny-ui-fix.package"


def pack_folders(prefix):
    game = find_game(prefix)
    base = game.parents[2] if game else None
    return [folder for folder in sorted(base.parent.glob("The Sims 3 *"))
            if (folder / "GameData/Shared/Resource.cfg").exists()] if base else []


def tiny_basis(prefix, documents):
    """What the package was made from. When this changes, it has to be made again."""
    mods = documents / "Mods"
    made = tiny_package(documents)
    return ([[str(p.relative_to(mods)), p.stat().st_size] for p in sorted(mods.rglob("*.package"))
             if p != made] + [folder.name for folder in pack_folders(prefix)]
            + [game_version(prefix)])


def tiny_state(prefix, documents):
    """(size in use or None, whether it still matches the mods and packs)."""
    if not documents or not tiny_package(documents).exists():
        return None, True
    saved = read_json(prefix / TINY_RECORD, {})
    return saved.get("size"), saved.get("basis") == tiny_basis(prefix, documents)


TINY_LINE = "PackedFile TinyUIFix/tiny-ui-fix.package"


def without_tiny(text):
    """Resource.cfg without the lines that load the package."""
    return re.sub(rf"^Priority \d+\r?\n{re.escape(TINY_LINE)}\r?\n(?:Priority 0\r?\n)?(?:\r?\n)?",
                  "", text, flags=re.M)


def load_tiny_last(documents):
    """Give the package the highest priority, above every mod it has copied parts from."""
    config = resource_cfg(documents)
    if not config:
        (documents / "Mods").mkdir(parents=True, exist_ok=True)
        write_resource_cfg(documents)
        config = resource_cfg(documents)
    text = without_tiny(config.read_bytes().decode("latin-1"))
    top = max([int(n) for n in re.findall(r"^\s*Priority\s+(\d+)", text, re.M)], default=0)
    config.write_bytes(f"Priority {top + 100}\r\n{TINY_LINE}\r\nPriority 0\r\n\r\n{text}"
                       .encode("latin-1"))


def clear_game_caches(documents):
    for cache in GAME_CACHES:  # the game rebuilds these; stale ones hide new mods
        (documents / cache).unlink(missing_ok=True)


def run_tiny(command, folder, env, say, cancel):
    """Run the script, following what it prints. Returns its exit code."""
    started, step = time.time(), 0
    with open(LOG, "a") as out:
        out.seek(0, os.SEEK_END)
        start = out.tell()
        proc = subprocess.Popen(command, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                stdout=out, stderr=subprocess.STDOUT, start_new_session=True)

        def tick():
            nonlocal step
            if time.time() - started > TINY_LIMIT:
                raise Stop("The Tiny UI Fix took too long and was stopped. Nothing was changed.")
            with open(LOG, "rb") as source:
                source.seek(start)
                printed = source.read().decode("utf-8", "replace")
            step = max([step] + [n for n, (text, _f, _s) in enumerate(TINY_STEPS)
                                 if text in printed])
            _text, fraction, name = TINY_STEPS[step]
            minutes, seconds = divmod(int(time.time() - started), 60)
            say(fraction, f"{name} ({minutes}:{seconds:02})")

        try:
            return wait_for(proc, cancel, tick)
        except Stop:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            raise


def make_tiny(prefix, documents, size, say, cancel=None):
    """Make the package that scales the interface for this game and its current mods.

    say(fraction, text) hears how far along it is.
    """
    game = find_game(prefix)
    if not game:
        raise Stop("The game was not found in this folder.")
    share = 0 if (TINY_TOOLS / "ready").exists() else 0.5  # of the bar, for the download
    set_up_tiny(lambda part, text: say(share * part, text), cancel)
    names = [p.name for p in (documents / "Mods").rglob("*.package")]
    patches = ["Nucleus", "VanillaCoreCompatibilityPatch"]
    if any(n.startswith("NRaas_") for n in names):
        patches.append("CompatibilityPatchesForNRaasMods")
    if any(n.startswith("ld_SmoothPatch") for n in names):
        patches.append("CompatibilityPatchForSmoothPatch")
    nucleus = {"UIScale": size, "TextScale": size}
    if shutil.which("ffmpeg"):  # it resizes the pictures of the mouse pointers
        nucleus["CursorScale"] = size
    script = TINY_TOOLS / "script"
    write_json(script / "given.json", {
        "NonInteractive": True, "OverrideSims3Path": str(game.parents[2]),
        "OverrideSims3UserDataPath": str(documents),
        "OverrideSims3GamePackPaths": [str(f) for f in pack_folders(prefix)],
        "PatchsetLoadOrder": patches, "PatchsetConfiguration": {"Nucleus": nucleus}})
    package, config = tiny_package(documents), resource_cfg(documents)
    old_config = config.read_bytes() if config else None
    spare = package.with_name("tiny-ui-fix.before")
    package.parent.mkdir(parents=True, exist_ok=True)
    finished = False
    if package.exists():
        package.replace(spare)
    try:
        load_tiny_last(documents)
        env = dict(os.environ)
        if not ctypes.util.find_library("icuuc"):
            env["DOTNET_SYSTEM_GLOBALIZATION_INVARIANT"] = "1"
        command = [str(TINY_TOOLS / "powershell/pwsh"), "-NoLogo", "-NoProfile",
                   "-NonInteractive", "-File", str(script / "start.ps1")]
        log.info("RUN %s (size %s, %s)", shlex.join(command), size, patches)
        code = run_tiny(command, script, env,
                        lambda part, text: say(share + (1 - share) * part, text), cancel)
        log.info("EXIT %s", code)
        with contextlib.suppress(OSError), open(package, "rb") as made:
            if made.read(4) == b"DBPF" and package.stat().st_size > 100_000:
                write_json(prefix / TINY_RECORD, {
                    "size": size, "version": TINY_VERSION,
                    "basis": tiny_basis(prefix, documents)})
                clear_game_caches(documents)
                spare.unlink(missing_ok=True)
                finished = True
                return
        raise Stop("The Tiny UI Fix did not make its file. Nothing in the game was changed. "
                   "Choose Copy the Log in the menu at the top to see why.")
    finally:
        if not finished:  # put everything back
            package.unlink(missing_ok=True)
            if spare.exists():
                spare.replace(package)
            else:
                with contextlib.suppress(OSError):
                    package.parent.rmdir()
            if old_config is not None:
                config.write_bytes(old_config)


def remove_tiny(prefix, documents):
    folder = tiny_package(documents).parent
    if folder.is_dir():
        shutil.rmtree(folder)
    config = resource_cfg(documents)
    if config:
        config.write_bytes(without_tiny(config.read_bytes().decode("latin-1")).encode("latin-1"))
    (prefix / TINY_RECORD).unlink(missing_ok=True)
    clear_game_caches(documents)
    log.info("Tiny UI Fix removed from %s", documents)


# ---------- other launchers ----------

FAUGUS_FLATPAK = "io.github.Faugus.faugus-launcher"
LUTRIS_FLATPAK = "net.lutris.Lutris"


def has_flatpak(app):
    return any((base / "flatpak/app" / app).is_dir()
               for base in (Path("/var/lib"), Path.home() / ".local/share"))


def faugus_file():
    """Where the installed Faugus keeps its games, or None without Faugus."""
    if shutil.which("faugus-launcher"):
        new = Path(GLib.get_user_data_dir()) / "faugus-launcher/games.json"
        old = Path(GLib.get_user_config_dir()) / "faugus-launcher/games.json"
        return old if old.exists() and not new.exists() else new
    if has_flatpak(FAUGUS_FLATPAK):
        base = Path.home() / ".var/app" / FAUGUS_FLATPAK
        new = base / "data/faugus-launcher/games.json"
        old = base / "config/faugus-launcher/games.json"
        return old if old.exists() and not new.exists() else new
    return None


def lutris_command():
    if shutil.which("lutris"):
        return ["lutris"]
    if has_flatpak(LUTRIS_FLATPAK) and shutil.which("flatpak"):
        return ["flatpak", "run", LUTRIS_FLATPAK]
    return None


def faugus_runner(settings):
    proton = settings["proton"]
    if proton.startswith("/"):
        path = Path(proton)
        return path.name if path.parent.name == "compatibilitytools.d" else proton
    return "Proton-GE Latest"


def save_faugus(path, games):
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(".games.json.sims3")
    part.write_text(json.dumps(games, indent=4, ensure_ascii=False), encoding="utf-8")
    part.replace(path)


def launch_variables(arguments, prefix, settings):
    """Bring our own variables in a list of launch variables up to date."""
    kept = re.sub(r"\s*\bDXVK_FRAME_RATE=\S*", "", arguments or "")
    kept = kept.replace(f"WINEDLLOVERRIDES={LOADER_OVERRIDE}", "")
    ours = [f"DXVK_FRAME_RATE={settings['fps']}"] if settings["fps"] else []
    if has_cpu_fix(prefix):
        ours.append(f"WINEDLLOVERRIDES={LOADER_OVERRIDE}")
    return " ".join(kept.split() + ours)


def update_faugus(prefix, settings):
    path, game = faugus_file(), find_game(prefix)
    games = read_json(path, []) if path and game else []
    ours = [g for g in games if isinstance(g, dict) and g.get("path") == str(game)]
    for entry in ours:
        entry["launch_arguments"] = launch_variables(entry.get("launch_arguments"),
                                                     prefix, settings)
    if ours:
        save_faugus(path, games)


def add_to_faugus(prefix, settings):
    """Add the game to Faugus. Returns its title there, or None if already added."""
    path, game = faugus_file(), find_game(prefix)
    if not path:
        raise Stop("Faugus Launcher was not found.")
    if not game:
        raise Stop("The game was not found in this folder.")
    games = []
    if path.exists():
        try:
            games = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise Stop(f"Faugus's game list could not be read, so it was not changed: {err}")
        if not isinstance(games, list):
            raise Stop("Faugus's game list has an unknown format, so it was not changed.")
        if any(isinstance(g, dict) and g.get("path") == str(game) for g in games):
            return None
        shutil.copy2(path, path.with_name("games.json.before-sims3"))
    same = next((g for g in games if isinstance(g, dict) and g.get("prefix") == str(prefix)
                 and "sims3launcher" in str(g.get("path")).lower()), None)
    if same:  # added by an older version, which pointed at EA's launcher
        same["path"] = str(game)
        save_faugus(path, games)
        return same.get("title")
    ids = {g.get("gameid") for g in games if isinstance(g, dict)}
    number = next(n for n in range(1, len(ids) + 3)
                  if ("the-sims-3" if n == 1 else f"the-sims-3-{n}") not in ids)
    title = "The Sims 3" if number == 1 else f"The Sims 3 ({number})"
    entry = dict.fromkeys((
        "launch_arguments", "game_arguments", "mangohud", "gamemode", "sdl_enabled",
        "addapp_enabled", "addapp", "addapp_bat", "addapp_delay", "addapp_first", "cover",
        "lossless_enabled", "lossless_multiplier", "lossless_flow", "lossless_performance",
        "lossless_hdr", "lossless_present", "icon"), "")
    entry["launch_arguments"] = launch_variables("", prefix, settings)
    entry.update(gameid="the-sims-3" if number == 1 else f"the-sims-3-{number}",
                 title=title, path=str(game),
                 prefix=str(prefix), runner=faugus_runner(settings), playtime=0,
                 hidden=False, no_sleep=False, category=False)
    games.append(entry)
    save_faugus(path, games)
    log.info("Added to Faugus (%s): %s", path, entry)
    return title


def lutris_script(prefix, settings):
    game = find_game(prefix)
    if not game:
        raise Stop("The game was not found in this folder.")
    proton = settings["proton"]
    version = Path(proton).name if proton.startswith("/") else "ge-proton"
    script = {
        "name": "The Sims 3", "game_slug": "the-sims-3", "slug": "the-sims-3-from-iso",
        "version": "Existing install", "runner": "wine",  # Lutris runs Proton through it
        "script": {"game": {"exe": str(game), "prefix": str(prefix),
                            "working_dir": str(game.parent)},
                   "wine": {"version": version}},
    }
    env = {"DXVK_FRAME_RATE": str(settings["fps"])} if settings["fps"] else {}
    if env:
        script["script"]["system"] = {"env": env}
    if has_cpu_fix(prefix):
        script["script"]["wine"]["overrides"] = {"wininet": "n,b"}
    target = DATA / "lutris-the-sims-3.yaml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(script, indent=2))  # JSON is valid YAML
    return target


def in_faugus(game):
    path = faugus_file()
    games = read_json(path, []) if path else []
    return isinstance(games, list) and any(
        isinstance(g, dict) and g.get("path") == str(game) for g in games)


def in_lutris(game):
    flatpak = Path.home() / ".var/app" / LUTRIS_FLATPAK
    for base in (Path(GLib.get_user_config_dir()), Path(GLib.get_user_data_dir()),
                 flatpak / "config", flatpak / "data"):
        for config in (base / "lutris/games").glob("*.yml"):
            try:  # long paths are wrapped over several lines
                text = re.sub(r"\s+", " ", config.read_text(errors="replace"))
            except OSError:
                continue
            if str(game) in text:
                return True
    return False


# Steam keeps added games in a small binary file: a type byte, a name, then a value.
VDF_MAP, VDF_TEXT, VDF_INT, VDF_END = 0, 1, 2, 8


def read_vdf(data):
    """Read a binary VDF map. Raises ValueError for anything unexpected."""
    position = 0

    def text():
        nonlocal position
        end = data.index(b"\0", position)
        value = data[position:end].decode("utf-8", "surrogateescape")
        position = end + 1
        return value

    def level():
        nonlocal position
        result = {}
        while True:
            if position >= len(data):
                raise ValueError("the file ends too early")
            kind = data[position]
            position += 1
            if kind == VDF_END:
                return result
            name = text()
            if kind == VDF_MAP:
                result[name] = level()
            elif kind == VDF_TEXT:
                result[name] = text()
            elif kind == VDF_INT:
                if position + 4 > len(data):
                    raise ValueError("the file ends too early")
                result[name] = struct.unpack_from("<i", data, position)[0]
                position += 4
            else:
                raise ValueError(f"unknown value type {kind}")

    result = level()
    if position != len(data):
        raise ValueError("unexpected data at the end")
    return result


def write_vdf(values):
    out = b""
    for name, value in values.items():
        key = name.encode("utf-8", "surrogateescape") + b"\0"
        if isinstance(value, dict):
            out += bytes([VDF_MAP]) + key + write_vdf(value)
        elif isinstance(value, int):
            out += bytes([VDF_INT]) + key + struct.pack("<i", value)
        else:
            out += (bytes([VDF_TEXT]) + key
                    + value.encode("utf-8", "surrogateescape") + b"\0")
    return out + bytes([VDF_END])


def steam_accounts():
    """Config folders of the Steam accounts here, the last one used first."""
    for root in steam_roots():
        if "snap" in root.parts or ".var" in root.parts:
            continue  # sandboxed copies can't run Proton through umu
        found = [d / "config" for d in (root / "userdata").glob("*")
                 if d.name.isdigit() and d.name != "0" and (d / "config").is_dir()]
        if not found:
            continue
        try:
            text = (root / "config/loginusers.vdf").read_text(errors="replace")
        except OSError:
            text = ""
        recent = next((int(i) - 76561197960265728 for i, body in
                       re.findall(r'"(\d{17})"\s*\{([^}]*)\}', text)
                       if re.search(r'"MostRecent"\s*"1"', body, re.I)), None)
        return sorted(found, key=lambda d: (d.parent.name == str(recent), d.stat().st_mtime),
                      reverse=True)
    return []


def steam_running():
    for entry in Path("/proc").iterdir():
        try:
            if (entry.name.isdigit() and entry.stat().st_uid == os.getuid()
                    and (entry / "comm").read_text().strip() == "steam"
                    and (entry / "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"):
                return True
        except (OSError, IndexError):
            continue
    return False


def close_steam():
    if not shutil.which("steam"):
        raise Stop("Close Steam yourself, then try again.")
    log.info("RUN steam -shutdown")
    subprocess.Popen(["steam", "-shutdown"], start_new_session=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 45
    while steam_running():
        if time.time() > deadline:
            raise Stop("Steam did not close. Close it yourself, then try again.")
        time.sleep(0.5)


def read_shortcuts(path):
    if not path.exists():
        return {}
    shortcuts = read_vdf(path.read_bytes()).get("shortcuts", {})
    if not isinstance(shortcuts, dict):
        raise ValueError("it has an unknown layout")
    return shortcuts


def in_steam(prefix):
    try:
        shortcuts = read_shortcuts(steam_accounts()[0] / "shortcuts.vdf")
    except (IndexError, OSError, ValueError):
        return False
    return any(isinstance(entry, dict) and str(prefix / "play.sh") in
               str(entry.get("Exe") or entry.get("exe")) for entry in shortcuts.values())


def add_to_steam(prefix, settings):
    """Add the game to Steam's library. Steam must be closed, or it undoes the change."""
    accounts = steam_accounts()
    if not accounts:
        raise Stop("No Steam account was found. Sign in to Steam once, then try again.")
    if steam_running():
        raise Stop("Steam is still open. Close it, then try again.")
    script = prefix / "play.sh"
    if not shortcut_current(prefix, settings) and not make_shortcut(prefix, settings):
        raise Stop("The game was not found in this folder.")
    path = accounts[0] / "shortcuts.vdf"
    try:
        shortcuts = read_shortcuts(path)
    except (OSError, ValueError) as err:
        raise Stop(f"Steam's list of added games could not be read, so it was not changed: {err}")
    if in_steam(prefix):
        return
    if path.exists():
        shutil.copy2(path, path.with_name("shortcuts.vdf.before-sims3"))
    exe, name = f'"{script}"', "The Sims 3"
    appid = (zlib.crc32((exe + name).encode()) | 0x80000000) - 0x100000000
    number = max((int(k) for k in shortcuts if k.isdigit()), default=-1) + 1
    shortcuts[str(number)] = {
        "appid": appid, "AppName": name, "Exe": exe, "StartDir": f'"{prefix}"', "icon": "",
        "ShortcutPath": "", "LaunchOptions": "", "IsHidden": 0, "AllowDesktopConfig": 1,
        "AllowOverlay": 1, "OpenVR": 0, "Devkit": 0, "DevkitGameID": "",
        "DevkitOverrideAppID": 0, "LastPlayTime": 0, "FlatpakAppID": "", "tags": {},
    }
    part = path.with_name(".shortcuts.vdf.sims3")
    part.write_bytes(write_vdf({"shortcuts": shortcuts}))
    part.replace(path)
    log.info("Added to Steam (%s)", path)


SHORTCUTS = {"menu": "Applications menu", "desktop": "Desktop"}
LAUNCHERS = {**SHORTCUTS, "steam": "Steam", "faugus": "Faugus Launcher", "lutris": "Lutris"}


def launcher_problem(key):
    """Why the game can't be added to a launcher, or None."""
    if key in SHORTCUTS:
        return None if shortcut_file(key) else "No desktop folder was found"
    if key == "steam" and not steam_accounts():
        if any("snap" in r.parts or ".var" in r.parts for r in steam_roots()):
            return "The Snap and Flatpak versions of Steam can't start this game"
        return ("Sign in to Steam once first" if shutil.which("steam")
                else "Not found on this computer")
    if (key == "faugus" and not faugus_file()) or (key == "lutris" and not lutris_command()):
        return "Not found on this computer"
    return None


def in_launcher(key, prefix):
    if key in SHORTCUTS:
        return has_shortcut(key, prefix)
    if key == "steam":
        return in_steam(prefix)
    game = find_game(prefix)
    return bool(game) and (in_faugus if key == "faugus" else in_lutris)(game)


# ---------- removal ----------

def desktop_files():
    """Shortcuts in the applications menu and on the desktop."""
    folders = {Path(GLib.get_user_data_dir()) / "applications",
               Path.home() / ".local/share/applications"}
    desktop = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DESKTOP)
    if desktop:
        folders.add(Path(desktop))
    return [f for folder in folders for f in folder.glob("*.desktop")]


def delete_shortcuts_to(pattern):
    """Delete shortcuts a launcher made for a game it no longer has."""
    for path in desktop_files():
        try:
            if re.search(rf"^Exec=.*{pattern}", path.read_text(errors="replace"), re.M):
                path.unlink()
                log.info("SHORTCUT removed: %s", path)
        except OSError:
            continue


def steam_entries(prefix):
    """(file, its entries, the ones for this folder) for each Steam account that has any."""
    found = []
    for account in steam_accounts():
        path = account / "shortcuts.vdf"
        try:
            entries = read_shortcuts(path)
        except (OSError, ValueError):
            continue
        ours = {key for key, entry in entries.items() if isinstance(entry, dict)
                and str(prefix / "play.sh") in str(entry.get("Exe") or entry.get("exe"))}
        if ours:
            found.append((path, entries, ours))
    return found


def remove_from_steam(prefix):
    found = steam_entries(prefix)
    if found and steam_running():
        raise Stop("Steam is still open. Close it, then try again.")
    for path, entries, ours in found:
        kept = [entry for key, entry in entries.items() if key not in ours]
        part = path.with_name(".shortcuts.vdf.sims3")
        part.write_bytes(write_vdf({"shortcuts": {str(n): e for n, e in enumerate(kept)}}))
        part.replace(path)
        path.with_name("shortcuts.vdf.before-sims3").unlink(missing_ok=True)
        log.info("Removed from Steam (%s)", path)


def faugus_entries(prefix):
    path = faugus_file()
    games = read_json(path, []) if path else []
    if not isinstance(games, list):
        return path, [], []
    return path, games, [g for g in games if isinstance(g, dict) and (
        str(g.get("prefix")).rstrip("/") == str(prefix)
        or str(g.get("path")).startswith(f"{prefix}/"))]


def remove_from_faugus(prefix):
    path, games, ours = faugus_entries(prefix)
    if not ours:
        return
    save_faugus(path, [g for g in games if g not in ours])
    path.with_name("games.json.before-sims3").unlink(missing_ok=True)
    for entry in ours:
        if entry.get("gameid"):
            name = re.escape(str(entry["gameid"]))
            delete_shortcuts_to(rf"faugus.*--game[ =]['\"]?{name}['\"]?(\s|$)")
    log.info("Removed from Faugus (%s)", path)


def lutris_entries(prefix):
    """(settings file, database) for each time Lutris has this folder."""
    flatpak = Path.home() / ".var/app" / LUTRIS_FLATPAK
    config, data = Path(GLib.get_user_config_dir()), Path(GLib.get_user_data_dir())
    found = []
    for base, store in ((config, data), (data, data),
                        (flatpak / "config", flatpak / "data"),
                        (flatpak / "data", flatpak / "data")):
        for path in (base / "lutris/games").glob("*.yml"):
            try:  # long paths are wrapped over several lines
                text = re.sub(r"\s+", " ", path.read_text(errors="replace"))
            except OSError:
                continue
            if f"{prefix}/" in text:
                found.append((path, store / "lutris/pga.db"))
    return found


def lutris_running():
    for entry in Path("/proc").iterdir():
        try:
            if entry.name.isdigit() and entry.stat().st_uid == os.getuid() and any(
                    os.path.basename(os.fsdecode(a)) == "lutris"
                    for a in (entry / "cmdline").read_bytes().split(b"\0")[:2]):
                return True
        except OSError:
            continue
    return False


def remove_from_lutris(prefix):
    found = lutris_entries(prefix)
    if found and lutris_running():
        raise Stop("Lutris is still open. Close it, then try again.")
    for config, database in found:
        if database.exists():
            try:
                with contextlib.closing(sqlite3.connect(database, timeout=5)) as db, db:
                    ids = [row[0] for row in db.execute(
                        "SELECT id FROM games WHERE configpath = ?", (config.stem,))]
                    tables = {row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'")}
                    for number in ids:
                        if "games_categories" in tables:
                            db.execute("DELETE FROM games_categories WHERE game_id = ?",
                                       (number,))
                        db.execute("DELETE FROM games WHERE id = ?", (number,))
            except sqlite3.Error as err:
                raise Stop(f"Lutris's library could not be changed: {err}")
            for number in ids:
                delete_shortcuts_to(rf"lutris:rungameid/{number}(\D|$)")
        config.unlink(missing_ok=True)
        log.info("Removed from Lutris (%s)", config)


def places_left(prefix):
    """Everything outside the game folder that still belongs to it."""
    left = [SHORTCUTS[kind] for kind in SHORTCUTS if has_shortcut(kind, prefix)]
    left += ["Steam"] if steam_entries(prefix) else []
    left += ["Faugus Launcher"] if faugus_entries(prefix)[2] else []
    left += ["Lutris"] if lutris_entries(prefix) else []
    return left


def restore_copies(prefix):
    point = restore_point(prefix)
    return [p for p in (point, point.with_name(point.name + ".part")) if p.exists()]


def removal_problem(prefix):
    """Why the folder must not be deleted, or None."""
    real, home = prefix.resolve(), Path.home().resolve()
    if home.is_relative_to(real) or os.path.ismount(real):
        return "That folder is not safe to remove."
    if prefix.exists() and not any((prefix / name).exists()
                                   for name in (RECORD, "drive_c", "system.reg")):
        return "This does not look like a game folder that this app made."
    chosen = [*read_json(SELECTIONS, {}).values(), read_json(PATCH_CHOICE, None)]
    inside = [Path(p) for p in chosen if isinstance(p, str) and os.path.exists(p)
              and Path(p).resolve().is_relative_to(real)]
    inside += [Path(folder, name) for folder, _folders, names in os.walk(real)
               for name in names if name.lower().endswith((".iso", ".mdf", ".nrg"))]
    if inside:
        return ("Your own disc or patch files are in the game folder. Move them out first:\n"
                + "\n".join(sorted({str(p) for p in inside})[:5]))
    return None


def remove_everything(prefix, keep_saves):
    """Delete a game and all traces of it. Returns (saves copy, what could not be removed)."""
    problem = removal_problem(prefix)
    if problem:
        raise Stop(problem)
    log.info("REMOVE %s, keep saves: %s", prefix, keep_saves)
    if prefix.exists():
        stop_windows(prefix)
    saved = backup_saves(prefix) if keep_saves and prefix.exists() else None
    problems, reopen = [], False
    try:
        if steam_running() and steam_entries(prefix):
            close_steam()
            reopen = True
    except Stop as err:
        log.warning("Steam: %s", err)
    for remove in (remove_from_steam, remove_from_faugus, remove_from_lutris):
        try:
            remove(prefix)
        except (Stop, OSError) as err:
            problems.append(str(err))
    if reopen:
        subprocess.Popen(["steam"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for kind in SHORTCUTS:
        try:
            remove_shortcut(kind, prefix)
        except OSError as err:
            problems.append(str(err))
    for folder in (*restore_copies(prefix), prefix):
        try:
            delete_tree(folder)
        except OSError as err:
            problems.append(f"{folder} could not be deleted completely: {err.strerror}")
    left = places_left(prefix)
    if not prefix.exists() and not left:
        others = [p for p in read_json(CONFIG, []) if p != str(prefix)]
        write_json(CONFIG, others)
        if not others:
            GAME_LOG.unlink(missing_ok=True)
            delete_tree(TINY_TOOLS)
            (DATA / "lutris-the-sims-3.yaml").unlink(missing_ok=True)
    if left:
        problems.append(f"Still listed in: {', '.join(left)}.")
    log.info("REMOVED %s, problems: %s", prefix, problems)
    return saved, problems


def registry_sections(prefix):
    """The registry as [key, text] pairs, joined again they are the same file."""
    text = (prefix / "system.reg").read_bytes().decode("latin-1")
    parts = re.split(r"^(?=\[)", text, flags=re.M)
    return [[(re.match(r"\[(.*?)\] ?\d*", part) or ["", ""])[1].replace("\\\\", "\\"), part]
            for part in parts]


def plain(name):
    """A pack name without the marks that differ between places."""
    name = re.sub(r"\\x[0-9a-f]{4}", "", name).lower()
    name = name.replace("&", "").replace("'s ", " ")  # EA writes "Katy Perry Sweet Treats"
    return re.sub(r"[^a-z0-9]", "", name).removeprefix("thesims3")


def installed_packs(prefix):
    """Packs in the registry: {name: (code, folder)}."""
    codes = {plain(name): code for code, name in PACKS if code != "BASE"}
    packs = {}
    for key, body in registry_sections(prefix):
        found = re.fullmatch(r"Software\\(?:Wow6432Node\\)?Sims\\(The Sims 3 .+)", key, re.I)
        place = re.search(r'^"Install Dir"="[Cc]:\\\\(.+?)(?:\\\\)?"$', body, re.M)
        if not found or not place:
            continue
        folder = prefix / "drive_c" / place[1].replace("\\\\", "/")
        programs = [m[1].upper() + str(int(m[2])) for f in folder.glob("Game/Bin/*")
                    if (m := re.fullmatch(r"TS3(EP|SP)(\d+)\.exe", f.name, re.I))]
        code = programs[0] if programs else codes.get(plain(found[1]))
        packs[found[1]] = code, folder
    return packs


def installed_codes(prefix):
    """What is installed, going by this app's record and by what is really there."""
    record = read_json(prefix / RECORD, [])
    try:
        packs = list(installed_packs(prefix).values())
    except OSError:
        packs = []  # no registry yet
    there = {code for code, folder in packs if any(folder.glob("Game/Bin/*.[eE][xX][eE]"))}
    gone = {code for code, _folder in packs} - there
    if find_game(prefix):
        there.add("BASE")
        if patched(prefix):
            there.add("PATCH")
        elif game_version(prefix):
            gone.add("PATCH")  # an older version, whatever the record says
    else:
        gone |= {"BASE", "PATCH"}
    codes = [c for c in record if c not in gone]
    return codes + [c for c in [*NAMES, "PATCH"] if c in there and c not in codes]


def games_here():
    """Installed games that this version can work with."""
    return [p for p in map(Path, read_json(CONFIG, []))
            if (p / RECORD).exists() and find_game(p) and not made_with_wine(p)]


def clean_removed_packs(prefix, before):
    """Delete what the Windows uninstaller left of packs that are gone. Returns their names."""
    packs = {**installed_packs(prefix), **before}  # the codes are only sure beforehand
    gone = {name: (code, folder) for name, (code, folder) in packs.items()
            if not any(folder.glob("Game/Bin/*.[eE][xX][eE]"))}
    if not gone:
        return []
    names = {plain(name) for name in gone}
    tags = {f"sims3_{code[:2].lower()}{int(code[2:]):02}" for code, _f in gone.values() if code}

    def belongs(key, body):
        last = re.fullmatch(r"Software\\(?:Wow6432Node\\)?(?:Electronic Arts\\)?Sims\\"
                            r"(The Sims 3 [^\\]+)(?:\\.*)?", key, re.I)
        if last:
            return plain(last[1]) in names
        core = re.search(r"\\EA Core\\Installed Games\\(sims3_[es]p\d\d)", key, re.I)
        if core:
            return core[1].lower() in tags
        if re.search(r"\\CurrentVersion\\Uninstall\\[^\\]+$", key, re.I):
            title = re.search(r'^"DisplayName"="(.*)"$', body, re.M)
            return bool(title and "sims" in title[1].lower() and plain(title[1]) in names)
        return False

    stop_windows(prefix)  # an open registry would be written back over this
    sections = registry_sections(prefix)
    kept = [body for key, body in sections if not belongs(key, body)]
    log.info("REGISTRY removed: %s", [key for key, body in sections if belongs(key, body)])
    part = prefix / ".system.reg.sims3"
    part.write_bytes("".join(kept).encode("latin-1"))
    part.replace(prefix / "system.reg")
    programs = [p.resolve() for p in prefix.glob("drive_c/Program Files*")]
    for _code, folder in gone.values():
        if folder.name.lower().startswith("the sims 3 ") and any(
                folder.resolve().is_relative_to(p) for p in programs):
            delete_tree(folder)
    for root in ("users", "ProgramData"):
        for link in (prefix / "drive_c" / root).rglob("*.lnk"):
            if "sims" in link.name.lower() and plain(link.stem) in names:
                link.unlink()
    codes = {code for code, _folder in gone.values()}
    write_json(prefix / RECORD, [c for c in read_json(prefix / RECORD, []) if c not in codes])
    return [NAMES.get(code, name) for name, (code, _folder) in gone.items()]


# ---------- about ----------

APP_ID = "io.github.detsibli.sim3tux"
TAGLINE = "Teaching a penguin to speak Simlish"
AUTHOR, AUTHOR_PAGE = "detsibli", "https://github.com/detsibli"
REPO = f"{AUTHOR_PAGE}/{NAME}"
ICON_PAGE = ("https://www.deviantart.com/smnmhmdy/art/"
             "Sims-4-Flat-Modern-Minimalistic-Icon-756268888")
ICON_LICENCE = "https://creativecommons.org/licenses/by-sa/3.0/"
NRAAS_PAGE = "https://www.nraas.net/community"
CREDITS = {
    "Icon by": [f"SmnMhmdy {ICON_PAGE}"],
    "NRaas mods by": [f"Twallan, who created them {NRAAS_PAGE}",
                      "Chain_Reaction, who maintains them https://github.com/Chain-Reaction/NRaas",
                      f"The NRaas Industries community {NRAAS_PAGE}"],
    "Other mods by": ["Rick (No Intro) https://modthesims.info/d/342922",
                      "HystericalParoxysm (No Build Sparkles) https://modthesims.info/d/343257",
                      f"Just Harry (Tiny UI Fix) {TINY_PAGE}",
                      f"sims3fiend (Sims 3 Settings Setter) {S3SS_PAGE}"],
    "Also in Sims 3 Settings Setter": [
        "LazyDuchess (Smooth Patch) https://modthesims.info/d/658759/smooth-patch-2-1.html",
        "Just Harry (several patches) https://github.com/just-harry",
        "Arro (split-level lighting) https://arro-now.tumblr.com",
        f"thepancake1 (animation blending) {S3SS_PAGE}"],
    "Mod framework and guides by": ["Mod The Sims https://modthesims.info",
                                    f"NRaas Industries {NRAAS_PAGE}"],
    "Built with": ["umu-launcher https://github.com/Open-Wine-Components/umu-launcher",
                   "Ultimate ASI Loader by ThirteenAG "
                   "https://github.com/ThirteenAG/Ultimate-ASI-Loader",
                   "s3pi by Peter L Jones and Inge Jones https://sourceforge.net/projects/s3pi/",
                   "Mono.Cecil by Jb Evain https://github.com/jbevain/cecil",
                   "PowerShell https://github.com/PowerShell/PowerShell"],
}


def app_icon(window):
    theme = Gtk.IconTheme.get_for_display(window.get_display())
    return APP_ID if theme.has_icon(APP_ID) else "applications-games"


def about_dialog(window):
    about = Adw.AboutDialog(
        application_name=NAME, application_icon=app_icon(window), version=VERSION,
        developer_name=AUTHOR, developers=[f"{AUTHOR} {AUTHOR_PAGE}"], website=REPO,
        issue_url=f"{REPO}/issues",
        copyright=f"\u00a9 2026 {AUTHOR}", license_type=Gtk.License.GPL_3_0,
        comments=f"{TAGLINE}.\n\nInstalls The Sims 3 and its packs from your own discs, "
                 "and runs them with Proton.\n\nThis is a free and open source fan project. It "
                 "is not made or endorsed by Electronic Arts. The Sims is a trademark of "
                 "Electronic Arts.")
    for title, people in CREDITS.items():
        about.add_credit_section(title, people)
    about.add_legal_section(
        "Application icon", "\u00a9 2018 SmnMhmdy", Gtk.License.CUSTOM,
        f'<a href="{ICON_PAGE}">Sims 4 Flat-Modern-Minimalistic Icon</a> by SmnMhmdy, used '
        f'under the <a href="{ICON_LICENCE}">Creative Commons Attribution-ShareAlike 3.0 '
        "licence</a>.\n\nChanges: resized, and the area around the circle made transparent.")
    return about


# ---------- interface ----------

class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=NAME,
                         default_width=680, default_height=760)
        self.busy = False
        self.playing = {}  # game folder: the running process
        self.done = []  # what the chosen folder already has
        self.last_toast = None
        self.installing = False
        self.fresh_choices()
        self.pages_opened = False
        self.cancel = threading.Event()
        self.tiny_cancel = threading.Event()
        self.settings = dict(DEFAULT_SETTINGS)
        self.prefix = None
        saved = read_json(SELECTIONS, {})
        self.isos = {c: f for c, f in saved.items() if c in NAMES and os.path.isfile(f)}
        self.patch_file = read_json(PATCH_CHOICE, None)
        if not self.patch_file or not os.path.isfile(self.patch_file):
            self.patch_file = None
        self.rows = {}
        self.nav = Adw.NavigationView()
        self.toasts = Adw.ToastOverlay(child=self.nav)
        self.set_content(self.toasts)
        self.connect("close-request", self.on_close)
        for name, callback in (("open-log", self.open_log), ("copy-log", self.copy_log),
                               ("about", lambda: about_dialog(self).present(self))):
            action = Gio.SimpleAction(name=name)
            action.connect("activate", lambda _a, _p, run=callback: run())
            self.add_action(action)
        self.show_welcome()

    # helpers
    def page(self, title, *widgets, action=None, back=True, style="suggested-action"):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      margin_top=18, margin_bottom=18, margin_start=12, margin_end=12)
        for widget in widgets:
            box.append(widget)
        scroll = Gtk.ScrolledWindow(child=Adw.Clamp(child=box), vexpand=True)
        view = Adw.ToolbarView(content=scroll)
        menu = Gio.Menu()
        logs = Gio.Menu()
        logs.append("Open the Log", "win.open-log")
        logs.append("Copy the Log", "win.copy-log")
        menu.append_section(None, logs)
        menu.append(f"About {NAME}", "win.about")
        header = Adw.HeaderBar()
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                       primary=True, tooltip_text="Main menu"))
        view.add_top_bar(header)
        if action:
            button = Gtk.Button(label=action[0], halign=Gtk.Align.CENTER,
                                margin_top=10, margin_bottom=10)
            button.add_css_class(style)
            button.add_css_class("pill")
            button.connect("clicked", lambda _b: action[1]())
            view.add_bottom_bar(button)
            self.action_button = button
        page = Adw.NavigationPage(title=title, child=view, can_pop=back)
        log.info("PAGE %s", title)
        self.nav.push(page)

    def row(self, title, subtitle="", button=None, callback=None):
        row = Adw.ActionRow(title=title, subtitle=subtitle, use_markup=False)
        if button:
            widget = Gtk.Button(label=button, valign=Gtk.Align.CENTER)
            widget.connect("clicked", lambda _b: (
                log.info("CLICK %s: %s", title, button), callback()))
            row.add_suffix(widget)
        return row

    def group(self, title, rows, description=""):
        group = Adw.PreferencesGroup(title=title, description=description)
        for row in rows:
            group.add(row)
        return group

    def alert(self, heading, body, choices=(("ok", "OK"),), then=None):
        log.info("DIALOG %s: %s", heading, body)
        dialog = Adw.MessageDialog(transient_for=self, heading=heading, body=body)
        for key, label in choices:
            dialog.add_response(key, label)
            if key == "delete":
                dialog.set_response_appearance(key, Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response(choices[0][0])
        dialog.connect("response", lambda _d, answer: (
            log.info("ANSWER %s: %s", heading, answer), then and then(answer)))
        dialog.present()

    def ask(self, heading, body, choices):
        """Ask a question from the worker thread and wait for the answer."""
        done, answer = threading.Event(), []

        def show():
            self.alert(heading, body, choices,
                       lambda a: (answer.append(a), done.set()))
            return False

        GLib.idle_add(show)
        done.wait()
        return answer[0]

    def toast(self, title, timeout=5):
        """Show a short message, replacing the last one."""
        self.clear_toast()
        self.last_toast = Adw.Toast(title=title, timeout=timeout)
        self.toasts.add_toast(self.last_toast)

    def clear_toast(self):
        if self.last_toast:
            self.last_toast.dismiss()
            self.last_toast = None

    def in_background(self, work, finished):
        self.busy = True

        def target():
            try:
                result, error = work(), None
            except Stop as err:
                log.warning("Stopped: %s", err)
                result, error = None, str(err)
            except Exception as err:  # show it instead of dying silently
                log.exception("Unexpected error")
                result, error = None, str(err)

            def done():
                self.busy = False
                finished(result, error)
                return False

            GLib.idle_add(done)

        threading.Thread(target=target, daemon=True).start()

    def pick(self, method, title, then, iso=False, exe=False):
        dialog = Gtk.FileDialog(title=title)
        if iso or exe:
            filters = Gio.ListStore.new(Gtk.FileFilter)
            only = Gtk.FileFilter(name="ISO images" if iso else "Windows programs")
            only.add_suffix("iso" if iso else "exe")
            filters.append(only)
            dialog.set_filters(filters)

        def done(source, result):
            try:
                value = getattr(source, method + "_finish")(result)
            except GLib.Error:
                return  # cancelled
            then(value)

        getattr(dialog, method)(self, None, done)

    def on_close(self, _window):
        if self.installing:
            self.ask_cancel()
        elif self.busy:
            self.toast("Please finish the current step first")
        return self.busy

    def home(self):
        self.nav.replace([])
        self.show_welcome()

    # step 0
    def show_welcome(self):
        hello = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        hello.append(Gtk.Image(icon_name=app_icon(self), pixel_size=96, margin_bottom=6))
        name = Gtk.Label(label=NAME)
        name.add_css_class("title-1")
        hello.append(name)
        hello.append(Gtk.Label(label=TAGLINE, wrap=True))
        about = Gtk.Label(label="Install The Sims 3 from your own disc images", wrap=True)
        about.add_css_class("dim-label")
        hello.append(about)
        games = games_here()
        start = [self.game_row(prefix) for prefix in games]
        start.append(self.row("Install another copy", "In a different folder", "Start",
                              self.show_runner) if games else
                     self.row("Install The Sims 3", "Step by step", "Start", self.show_runner))
        self.page("Welcome", hello, self.group("", [
            *start,
            self.row("Mods, graphics and launchers", "Add mods, set up graphics, or add to Steam, "
                     "Faugus or Lutris", "Open", self.show_extras),
            self.row("Uninstall", "Remove the game or a single pack", "Open",
                     self.show_uninstall),
        ]), back=False)

    def game_row(self, prefix):
        """An installed game on the first page, with a way straight to its discs."""
        codes = installed_codes(prefix)
        if "PATCH" not in codes:
            row = self.row("The Sims 3 is partly installed",
                           f"The 1.67 update is not installed yet\n{prefix}",
                           "Continue", lambda: self.add_packs(prefix))
        else:
            row = self.row("The Sims 3", f"{count_packs(codes)}\n{prefix}",
                           "Add packs", lambda: self.add_packs(prefix))
            row.set_tooltip_text("\n".join(NAMES[c] for c in NAMES if c in codes))
            play = Gtk.Button(valign=Gtk.Align.CENTER)
            play.add_css_class("suggested-action")
            play.connect("clicked", lambda _b: self.play(prefix, play))
            self.show_playing(prefix, play)
            row.add_suffix(play)
        row.set_subtitle_lines(0)
        tick = Gtk.Image(icon_name="object-select-symbolic")
        tick.add_css_class("success")
        row.add_prefix(tick)
        return row

    def show_playing(self, prefix, button):
        """Keep a Play button in step with the game for as long as it is on screen."""
        def update():
            running = prefix in self.playing
            button.set_label("Running" if running else "Play")
            button.set_sensitive(not running)
            return running and button.get_root() is not None

        if update() or prefix in self.playing:
            GLib.timeout_add(500, update)

    def play(self, prefix, button):
        if self.busy or prefix in self.playing:
            return
        if not ready():
            self.alert("umu-launcher is needed", "It runs the game through Proton. The next "
                       "page can install it.", then=lambda _a: self.show_runner())
            return
        if game_running(prefix):
            self.toast("The Sims 3 is already running")
            return
        try:
            process = start_game(prefix)
        except (Stop, OSError) as err:
            self.alert("The game could not be started", str(err))
            return
        started = time.time()
        self.playing[prefix] = process
        self.show_playing(prefix, button)
        self.toast("Starting The Sims 3. This can take a minute.")

        def follow():
            code = process.poll()
            if code is None:
                return True
            del self.playing[prefix]
            seconds = time.time() - started
            log.info("PLAY ended with code %s after %.0f seconds", code, seconds)
            if code and seconds < 30:
                self.clear_toast()
                self.alert("The Sims 3 closed right away", f"It ended with code {code}. To see "
                           "why, choose Copy the Log in the menu at the top.")
            return False

        GLib.timeout_add(500, follow)

    def add_packs(self, prefix):
        """Go straight to the discs of an installed game, keeping its settings."""
        if self.busy:
            return
        if not ready():
            return self.show_runner()  # umu-launcher has gone missing, so start there
        self.prefix = prefix
        self.use_installed(prefix)
        self.show_discs()

    def use_installed(self, prefix):
        """Keep the Proton version and settings the game was installed with."""
        self.settings = read_settings(prefix)
        saved = self.settings["proton"]
        if saved.startswith("/") and not Path(saved, "proton").is_file():
            builds = proton_builds()
            self.settings["proton"] = builds[0][0] if builds else "GE-Proton"
        # Mods, graphics and launchers have their own page once the game is installed.
        self.adding = True
        self.wanted_mods, self.wanted_launchers, self.want_cpu_fix = set(), set(), False

    def fresh_choices(self):
        """What a new installation starts with."""
        self.adding = False
        self.wanted_mods = {mod["key"] for mod in MODS if not mod.get("optional")}
        self.wanted_launchers = {"menu"}
        self.want_cpu_fix = processor()[1] == "required"

    def open_log(self):
        try:
            Gio.AppInfo.launch_default_for_uri(LOG.as_uri(), None)
        except GLib.Error as err:
            self.alert("Could not open the log", f"{err.message}\n{LOG}")

    def copy_log(self):
        lines = LOG.read_text(errors="replace").splitlines()[-5000:]
        if GAME_LOG.exists():
            lines += ["", "=== Last game start ==="]
            lines += GAME_LOG.read_text(errors="replace").splitlines()[-1000:]
        self.get_clipboard().set("\n".join(lines).replace(str(Path.home()), "~"))
        self.toast("Log copied")

    # step 1
    def show_runner(self):
        self.fresh_choices()
        builds, ok = proton_builds(), ready()
        rows = [
            self.row("Proton", f"{len(builds)} version(s) found on this computer" if builds
                     else "None found. The version chosen below is downloaded on first use."),
            self.row("umu-launcher", "Ready" if ok else
                     "Needed to run Proton outside Steam. Not installed yet.",
                     None if ok else "Install", self.start_setup),
        ]
        if not ok:
            manual = Gtk.Button(label="Commands", valign=Gtk.Align.CENTER)
            manual.connect("clicked", lambda _b: self.show_commands("proton"))
            rows[1].add_suffix(manual)
        self.versions = [(path, f"{name} (installed)") for path, name in builds]
        self.versions += [("GE-Proton", "Download latest GE-Proton"),
                          ("", "Download latest UMU-Proton")]
        self.version_row = Adw.ComboRow(
            title="Proton version",
            model=Gtk.StringList.new([label for _, label in self.versions]))
        self.page("Step 1 of 7: Proton",
                  self.group("What the game needs", rows,
                             "Proton runs Windows games on Linux."),
                  self.group("", [self.version_row],
                             "Installed versions are not downloaded again. If the game or an "
                             "installer won't start, try a different one."),
                  action=("Next", self.show_location))

    def show_commands(self, need, heading="Commands to run"):
        text = commands_for(need)
        label = Gtk.Label(label=text, selectable=True, wrap=True, xalign=0)
        label.add_css_class("monospace")
        dialog = Adw.MessageDialog(
            transient_for=self, heading=heading,
            body="Run these in a terminal, then reopen this app.", extra_child=label)
        dialog.add_response("close", "Close")
        dialog.add_response("copy", "Copy")
        dialog.set_close_response("close")
        dialog.connect("response", lambda _d, a: a == "copy"
                       and self.get_clipboard().set(text))
        dialog.present()

    def start_setup(self):
        if self.busy:
            return

        def finished(_result, error):
            self.clear_toast()
            self.nav.pop()
            self.show_runner()
            if error:
                self.alert("Setup did not finish", error,
                           (("ok", "OK"), ("commands", "Show commands")),
                           lambda a: a == "commands" and self.show_commands("proton"))
            elif not can_auto_install():
                self.show_commands("proton", "Check your graphics drivers")

        def confirmed(answer):
            if answer == "go":
                self.toast("Installing. This can take several minutes.", timeout=0)
                self.in_background(set_up, finished)

        self.alert("Install umu-launcher?",
                   "This downloads umu-launcher, plus 32-bit graphics libraries if they are "
                   "missing. Adding those asks for your password." if can_auto_install() else
                   "This downloads umu-launcher. Afterwards you see the command for your "
                   "system's 32-bit graphics libraries, in case they are missing.",
                   (("cancel", "Cancel"), ("go", "Install")), confirmed)

    # step 2
    def show_location(self):
        if self.busy or not ready():
            return self.alert("Not ready", "Install umu-launcher first.")
        self.settings = {**DEFAULT_SETTINGS,
                         "proton": self.versions[self.version_row.get_selected()][0]}
        self.location_row = self.row("No folder selected",
                                     "Pick a folder on any Linux-formatted drive",
                                     "Choose", self.choose_location)
        self.prefix = None
        self.page("Step 2 of 7: Location",
                  self.group("Where should the game go?", [self.location_row]),
                  action=("Next", self.show_discs))

    def choose_location(self):
        self.pick("select_folder", "Choose a drive and folder",
                  lambda f: self.set_location(f.get_path()))

    def set_location(self, chosen):
        if not chosen:
            return self.alert("Unsupported", "Choose a folder on a local drive.")
        base = Path(chosen)
        prefix = base if (base / RECORD).exists() else base / "The Sims 3"
        _, out = capture(["findmnt", "-n", "-o", "FSTYPE", "-T", str(base)])
        kind = out.strip()
        if kind in BAD_FILESYSTEMS:
            return self.alert("That drive won't work",
                              f"It is formatted as {kind}. Choose an ext4 or btrfs drive.")
        if not os.access(base, os.W_OK):
            return self.alert("No permission", "You can't write to that folder.")
        if prefix.exists() and not (prefix / RECORD).exists() and any(prefix.iterdir()):
            return self.alert("Folder not empty", f"{prefix} already has other files.")
        installed = read_json(prefix / RECORD, []) or find_game(prefix)
        if installed and made_with_wine(prefix):
            return self.wine_notice()
        self.prefix = prefix.resolve()
        if find_game(prefix):
            self.use_installed(prefix)
        elif self.adding:
            self.fresh_choices()
        free = shutil.disk_usage(base).free / 1e9
        self.location_row.set_title(str(self.prefix))
        self.location_row.set_subtitle(f"{free:.0f} GB free, {kind or 'unknown filesystem'}")

    def wine_notice(self):
        self.alert("This game was installed with Wine",
                   "An older version of this app installed it, and this version uses Proton "
                   "only. Remove it under Uninstall and install it again, or choose another "
                   "folder.")

    # step 3
    def show_discs(self):
        if not self.prefix:
            return self.alert("No folder", "Choose where to install first.")
        self.done = installed_codes(self.prefix)
        self.isos = {c: iso for c, iso in self.isos.items() if c not in self.done}
        self.rows = {}
        for code, name in PACKS:
            row = Adw.ActionRow(title=name, use_markup=False, subtitle_lines=0)
            tick = Gtk.Image(icon_name="object-select-symbolic")
            tick.add_css_class("success")
            row.add_prefix(tick)
            choose = Gtk.Button(valign=Gtk.Align.CENTER)
            choose.connect("clicked", lambda _b, c=code: self.choose_iso(c))
            clear = Gtk.Button(icon_name="edit-clear-symbolic", valign=Gtk.Align.CENTER,
                               tooltip_text="Remove this selection")
            clear.connect("clicked", lambda _b, c=code: self.set_iso(c, None))
            row.add_suffix(choose)
            row.add_suffix(clear)
            self.rows[code] = (row, tick, choose, clear)
        self.summary = self.row("", "Select several ISOs and they are matched "
                                "automatically", "Select many", self.choose_many)
        for code, _ in PACKS:
            self.update_disc(code)
        self.patch_row = Adw.ActionRow(title="1.67 Super Patch", use_markup=False,
                                       subtitle_lines=0)
        self.patch_tick = Gtk.Image(icon_name="object-select-symbolic")
        self.patch_tick.add_css_class("success")
        self.patch_row.add_prefix(self.patch_tick)
        self.patch_choose = Gtk.Button(valign=Gtk.Align.CENTER)
        self.patch_choose.connect("clicked", lambda _b: self.choose_patch())
        self.patch_clear = Gtk.Button(icon_name="edit-clear-symbolic",
                                      valign=Gtk.Align.CENTER,
                                      tooltip_text="Download it instead")
        self.patch_clear.connect("clicked", lambda _b: self.set_patch(None))
        self.patch_row.add_suffix(self.patch_choose)
        self.patch_row.add_suffix(self.patch_clear)
        self.update_patch()
        self.page("Add packs" if self.adding else "Step 3 of 7: Discs",
                  self.group("", [self.summary]),
                  self.group("Base game", [self.rows["BASE"][0]]),
                  self.group("Update", [self.patch_row],
                             "" if "PATCH" in self.done else
                             "Already downloaded it? Choose the file to skip the download."),
                  self.group("Expansion packs",
                             [self.rows[c][0] for c, _ in PACKS if c.startswith("EP")],
                             "Large add-ons with new ways to play, usually with a new town. "
                             "Leave the ones you don't own empty."),
                  self.group("Stuff packs",
                             [self.rows[c][0] for c, _ in PACKS if c.startswith("SP")],
                             "Smaller add-ons with furniture, clothes and decor around a "
                             "theme. They add little or no new gameplay."),
                  action=("Next", self.show_review if self.adding else self.show_mods_step))

    def update_disc(self, code):
        row, tick, choose, clear = self.rows[code]
        installed = code in self.done
        path = None if installed else self.isos.get(code)
        if path:
            text = f"Selected: {os.path.basename(path)}\nFolder: {os.path.dirname(path)}"
        else:
            text = "Already installed" if installed else "Nothing selected"
        row.set_subtitle(f"{ABOUT[code]}\n{text}")
        row.set_sensitive(not installed)
        tick.set_visible(bool(path) or installed)
        choose.set_visible(not installed)
        choose.set_label("Change" if path else "Choose ISO")
        clear.set_visible(bool(path))
        self.summary.set_title(f"{len(self.isos)} disc(s) selected")

    def set_iso(self, code, path):
        if path:
            self.isos[code] = path
        else:
            self.isos.pop(code, None)
        log.info("DISC %s = %s", code, path or "cleared")
        write_json(SELECTIONS, self.isos)
        if code in self.rows:
            self.update_disc(code)

    def saved_patch(self):
        """The chosen patch, or one an earlier run downloaded into the game folder."""
        if self.patch_file and os.path.isfile(self.patch_file):
            return Path(self.patch_file)
        earlier = self.prefix / "sims3_superpatch_1.67.exe"
        return earlier if earlier.is_file() else None

    def update_patch(self):
        path = self.saved_patch()
        if self.patch_file and path:
            text = f"Selected: {path.name}\nFolder: {path.parent}"
            if "1.67" not in path.name:
                text += "\nThe name doesn't mention 1.67, so check it is the right file."
        elif path:
            text = "Already downloaded in the game folder"
        else:
            text = "Nothing selected. It will be downloaded from EA."
        installed = "PATCH" in self.done
        if installed:
            text = (f"Already installed: version {game_version(self.prefix) or '1.67'}\n"
                    "It won't run again when you add packs.")
        self.patch_row.set_subtitle(text)
        self.patch_row.set_sensitive(not installed)
        self.patch_choose.set_visible(not installed)
        self.patch_tick.set_visible(bool(path) or installed)
        self.patch_choose.set_label("Change" if self.patch_file else "Choose file")
        self.patch_clear.set_visible(bool(self.patch_file) and not installed)

    def set_patch(self, path):
        problem = patch_problem(path) if path else None
        if problem:
            log.warning("PATCH rejected %s: %s", path, problem)
            return self.alert("That file can't be used", problem)
        self.patch_file = path
        log.info("PATCH = %s", path or "download")
        write_json(PATCH_CHOICE, path)
        self.update_patch()

    def choose_patch(self):
        if not self.busy:
            self.pick("open", "Choose the 1.67 Super Patch",
                      lambda f: self.set_patch(f.get_path()), exe=True)

    def check_isos(self, paths, expected=None):
        def work():
            results = []
            for path in paths:
                try:
                    results.append((path, identify(path), None))
                except (Stop, OSError) as err:
                    results.append((path, None, str(err)))
            return results

        def finished(results, error):
            self.clear_toast()
            problems = [error] if error else []
            for path, code, failure in results or []:
                name = os.path.basename(path)
                if failure:
                    log.warning("DISC rejected %s: %s", path, failure)
                    problems.append(f"{name}: {failure}")
                elif expected and code != expected:
                    problems.append(f"{name} is {NAMES.get(code, code)}, "
                                    f"not {NAMES[expected]}.")
                elif code not in self.rows:
                    problems.append(f"{name}: unknown pack {code}.")
                elif code in self.done:
                    problems.append(f"{name}: {NAMES[code]} is already installed.")
                else:
                    self.set_iso(code, path)
            for code in self.rows:
                self.update_disc(code)
            if problems:
                self.alert("Some discs were not added", "\n\n".join(problems))

        log.info("Reading discs: %s", paths)
        if expected:
            self.rows[expected][0].set_subtitle(f"Reading {paths[0]} ...")
        self.toast("Reading disc images...")
        self.in_background(work, finished)

    def choose_iso(self, code):
        if not self.busy:
            self.pick("open", f"ISO for {NAMES[code]}",
                      lambda f: self.check_isos([f.get_path()], code), iso=True)

    def choose_many(self):
        if not self.busy:
            self.pick("open_multiple", "Select your ISOs",
                      lambda files: self.check_isos([f.get_path() for f in files]),
                      iso=True)

    def discs_ready(self):
        """Check the disc page, explaining any problem."""
        if "BASE" not in self.isos and "BASE" not in self.done:
            self.alert("Base game missing", "Choose the base game ISO.")
            return False
        if self.patch_file:
            problem = patch_problem(self.patch_file)
            if problem:
                self.alert("Check the Super Patch file", problem)
                return False
        if not self.isos and "PATCH" in self.done:
            self.alert("Nothing to do", "Choose at least one ISO.")
            return False
        return True

    # step 4
    def installed_mods(self):
        try:
            documents = game_documents(self.prefix)
        except Stop:
            return set()  # nothing is installed here yet
        return {m["key"] for m in MODS if installed_mod(m, documents)}

    def show_mods_step(self):
        if self.busy or not self.discs_ready():
            return
        present = self.installed_mods()

        def toggled(check, key):
            (self.wanted_mods.add if check.get_active() else self.wanted_mods.discard)(key)
            log.info("MOD choice %s: %s", key, check.get_active())

        groups = {"Mod The Sims": [], "NRaas": [], "optional": []}
        for mod in MODS:
            row = Adw.ActionRow(title=mod["title"], use_markup=False, subtitle_lines=0)
            here = mod["key"] in present
            state = ("\nAlready installed" if here else
                     "\nFound in your Downloads folder" if find_download(mod) else "")
            row.set_subtitle(f"{mod['about']} By {mod['by']}.{state}")
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER, sensitive=not here,
                                    active=mod["key"] in self.wanted_mods and not here)
            check.connect("toggled", toggled, mod["key"])
            row.add_prefix(check)
            row.set_activatable_widget(check)
            groups["optional" if mod.get("optional") else mod["from"]].append(row)
        intro = Gtk.Label(wrap=True, xalign=0, label=(
            "These free, fan-made mods are highly recommended, so they are already ticked. "
            "They are added after the game is installed."))
        self.page("Step 4 of 7: Recommended mods", intro,
                  self.group("From Mod The Sims", groups["Mod The Sims"],
                             "Downloaded by this app."),
                  self.group("From NRaas", groups["NRaas"],
                             "Downloaded through your web browser, which opens by itself when "
                             "the game is installed. This app then installs the files."),
                  self.group("Optional, from NRaas", groups["optional"],
                             "Downloaded the same way. NRaas suggests adding these only "
                             "when you need them."),
                  action=("Next", self.show_graphics_step))

    # step 5
    def limit_row(self, settings, changed):
        """A list of frame limits."""
        rates = [60, 30, 0]
        display = self.get_display()
        for monitor in display.get_monitors():
            rate = round(monitor.get_refresh_rate() / 1000)
            if rate > 60 and rate not in rates:
                rates.insert(1, rate)
        if settings["fps"] not in rates:
            rates.append(settings["fps"])
        names = [f"{r} fps" if r else "No limit" for r in rates]
        row = Adw.ComboRow(title="Limit the frame rate", model=Gtk.StringList.new(names),
                           subtitle="The game has no working limit of its own, so the card can "
                                    "run hot for nothing. 60 is a good choice.",
                           selected=rates.index(settings["fps"]))
        row.connect("notify::selected", lambda r, _p: changed(rates[r.get_selected()]))
        return row

    def processor_choice(self):
        row = Adw.ActionRow(title="Sims 3 Settings Setter (S3SS)", use_markup=False,
                            subtitle=PROCESSOR_ADVICE[processor()[1]], subtitle_lines=0)
        check = Gtk.CheckButton(valign=Gtk.Align.CENTER, active=self.want_cpu_fix)

        def toggled(button):
            self.want_cpu_fix = button.get_active()
            log.info("CPU FIX choice %s", self.want_cpu_fix)

        check.connect("toggled", toggled)
        row.add_prefix(check)
        row.set_activatable_widget(check)
        return row

    def show_graphics_step(self):
        if self.busy:
            return
        card = card_in_computer()
        row = Adw.ActionRow(title="Set up my graphics card", use_markup=False, subtitle_lines=0,
                            subtitle=f"Found {card[2]}" if card else "No graphics card was found")
        check = Gtk.CheckButton(valign=Gtk.Align.CENTER, sensitive=bool(card),
                                active=bool(card) and self.settings["graphics"])

        def toggled(button):
            self.settings["graphics"] = button.get_active()
            log.info("GRAPHICS choice %s", button.get_active())

        def limited(fps):
            self.settings["fps"] = fps
            log.info("FPS choice %s", fps)

        check.connect("toggled", toggled)
        row.add_prefix(check)
        row.set_activatable_widget(check)
        self.page("Step 5 of 7: Graphics and processor",
                  self.group("Graphics card", [row],
                             "The Sims 3 is older than most graphics cards and may treat a "
                             "modern one as a weak one. This adds your card to the game's "
                             "graphics files, GraphicsCards.sgr and GraphicsRules.sgr, and "
                             "corrects its ratings. The originals are kept."),
                  self.group("Processor", [self.processor_choice()], processor()[0]),
                  self.group("Frame rate", [self.limit_row(self.settings, limited)]),
                  action=("Next", self.show_launcher_step))

    # step 6
    def show_launcher_step(self):
        if self.busy:
            return

        def toggled(check, key):
            chosen = self.wanted_launchers
            (chosen.add if check.get_active() else chosen.discard)(key)
            log.info("LAUNCHER choice %s: %s", key, check.get_active())

        rows = []
        for key, name in LAUNCHERS.items():
            problem, added = launcher_problem(key), in_launcher(key, self.prefix)
            usable = not problem and not added
            here = "A shortcut" if key in SHORTCUTS else "Found on this computer"
            row = self.row(name, "Already added" if added else problem or here)
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER, sensitive=usable,
                                    active=usable and key in self.wanted_launchers)
            check.connect("toggled", toggled, key)
            row.add_prefix(check)
            row.set_activatable_widget(check)
            rows.append(row)
        self.page("Step 6 of 7: Shortcuts and launchers",
                  self.group("Add The Sims 3 to", rows,
                             "Choose where you want to start the game from. You can change "
                             "this later."),
                  action=("Next", self.show_review))

    # step 7
    def show_review(self):
        if self.busy or not self.discs_ready():
            return
        present = self.installed_mods()
        mods = [m["title"] for m in MODS
                if m["key"] in self.wanted_mods and m["key"] not in present]
        rows = [self.row(NAMES[c], self.isos[c]) for c, _ in PACKS if c in self.isos]
        ready_rows = [
            self.row("Location", str(self.prefix)),
            self.row("Proton version", self.version_name()),
            self.row("Super Patch", "Already installed, so it is skipped" if "PATCH" in self.done
                     else str(self.saved_patch() or "Will be downloaded from EA"))]
        if not self.adding:
            limit = self.settings["fps"]
            ready_rows += [
                self.row("Recommended mods", ", ".join(mods) or "None"),
                self.row("Graphics", ("Set up my card, " if self.settings["graphics"] else "")
                         + (f"limit to {limit} frames per second" if limit
                            else "no frame limit")),
                self.row("Processor", "Install S3SS" if self.want_cpu_fix else "No fix"),
                self.row("Add the game to", ", ".join(self.chosen_launchers()) or "Nothing")]
        self.page("Review" if self.adding else "Step 7 of 7: Review",
                  self.group("Ready to install", ready_rows),
                  self.group("Discs, in order", rows,
                             "Each installer opens in turn. Keep its default folder."),
                  action=("Install", self.start_install))

    def chosen_launchers(self):
        return [name for key, name in LAUNCHERS.items() if key in self.wanted_launchers
                and not launcher_problem(key) and not in_launcher(key, self.prefix)]

    def version_name(self):
        proton = self.settings["proton"]
        return Path(proton).name if proton else "Latest UMU-Proton"

    def start_install(self):
        if self.busy:
            return
        self.status = Gtk.Label(wrap=True, xalign=0, label="Preparing...")
        self.status.add_css_class("title-4")
        self.detail = Gtk.Label(wrap=True, xalign=0)
        self.detail.add_css_class("dim-label")
        self.step_bar = Gtk.ProgressBar(show_text=True, text="This step")
        self.bar = Gtk.ProgressBar(show_text=True)
        self.output = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                   wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8,
                                   bottom_margin=8, left_margin=8, right_margin=8)
        scroll = Gtk.ScrolledWindow(child=self.output, height_request=260)
        self.output_box = Gtk.Revealer(child=Gtk.Frame(child=scroll), reveal_child=False)
        self.output_button = Gtk.Button(label="Show details", halign=Gtk.Align.START)
        self.output_button.connect("clicked", lambda _b: self.toggle_output())
        self.results = []
        self.result_label = Gtk.Label(wrap=True, xalign=0)
        self.result_label.add_css_class("success")
        self.page("Installing", self.status, self.detail, self.step_bar, self.bar,
                  self.result_label, self.output_button, self.output_box,
                  back=False, action=("Cancel and undo", self.ask_cancel),
                  style="destructive-action")
        self.cancel.clear()
        self.installing = True
        self.undo = None
        self.original_isos = dict(self.isos)
        self.log_position = LOG.stat().st_size if LOG.exists() else 0
        GLib.timeout_add(400, self.follow_log)
        self.in_background(self.install, self.installed)

    def toggle_output(self):
        show = not self.output_box.get_reveal_child()
        self.output_box.set_reveal_child(show)
        self.output_button.set_label("Hide details" if show else "Show details")
        if show:
            GLib.timeout_add(300, self.scroll_output)  # once it has opened

    def scroll_output(self):
        buffer = self.output.get_buffer()
        mark = buffer.create_mark(None, buffer.get_end_iter(), False)
        self.output.scroll_to_mark(mark, 0, False, 0, 0)
        buffer.delete_mark(mark)
        return False

    def follow_log(self):
        """Copy new log lines into the text box."""
        try:
            with open(LOG, "rb") as source:
                end = source.seek(0, os.SEEK_END)
                source.seek(max(self.log_position, end - 65536))
                data = source.read(65536)
                cut = data.rfind(b"\n") + 1  # leave half-written lines for next time
                self.log_position = source.tell() - len(data) + cut
        except OSError:
            data, cut = b"", 0
        lines = [line for line in data[:cut].decode(errors="replace").splitlines()
                 if " DEBUG " not in line]
        if lines:
            text = "\n".join(lines).replace("\0", "") + "\n"
            buffer = self.output.get_buffer()
            adjustment = self.output.get_vadjustment()
            at_end = (adjustment.get_value() + adjustment.get_page_size()
                      >= adjustment.get_upper() - 40)
            buffer.insert(buffer.get_end_iter(), text)
            extra = buffer.get_line_count() - 2000
            if extra > 0:
                buffer.delete(buffer.get_start_iter(), buffer.get_iter_at_line(extra)[1])
            if at_end:  # don't pull the view down while someone is reading
                self.scroll_output()
        return self.installing

    # progress, called from the worker thread
    def begin(self, text, weight):
        """Start a step. Its weight is its share of the overall bar."""
        self.weight, self.logged = weight, 0
        self.step_started = time.time()
        log.info("PROGRESS %s", text)
        GLib.idle_add(lambda: self.status.set_label(text) and False)
        self.report(None, "")

    def report(self, fraction, detail):
        """Show progress in this step; a fraction of None means it can't be measured."""
        overall = (self.finished + self.weight * (fraction or 0)) / self.total
        if fraction is not None and int(fraction * 10) > self.logged:
            self.logged = int(fraction * 10)
            log.info("PROGRESS about %d%% - %s", self.logged * 10, detail)

        def update():
            self.detail.set_label(detail)
            if fraction is None:
                self.step_bar.set_text("Working...")
                self.step_bar.pulse()
            else:
                self.step_bar.set_fraction(min(fraction, 1))
                self.step_bar.set_text(f"This step: about {min(fraction, 1):.0%}")
            self.bar.set_fraction(min(overall, 1))
            self.bar.set_text(f"Overall: about {min(overall, 1):.0%}")
            return False

        GLib.idle_add(update)

    def end(self):
        self.report(1.0, "")
        self.finished += self.weight
        self.weight = 0

    def elapsed(self):
        seconds = int(time.time() - self.step_started)
        return f"{seconds // 60}:{seconds % 60:02d}"

    def tick_waiting(self):
        self.report(None, f"Running for {self.elapsed()}")

    def disk_tick(self, before, expected=None):
        """Measure an installer by how much the game folder has grown."""
        state = {"checked": 0.0, "size": before, "changed": time.time(), "quiet": False}

        def tick():
            now = time.time()
            if now - state["checked"] >= 3:
                size = tree_size(self.prefix)
                if size != state["size"]:
                    state.update(size=size, changed=now, quiet=False)
                state["checked"] = time.time()
            written = max(0, state["size"] - before)
            text = f"{gigabytes(written)} written"
            if expected:
                text += f", the disc holds {gigabytes(expected)}"
            text += f". Running for {self.elapsed()}."
            if now - state["changed"] > 60:
                text += (" No new files for a minute: check whether an installer window is "
                         "waiting for you, or the game launcher needs closing.")
                if not state["quiet"]:
                    state["quiet"] = True
                    log.info("No new files for a minute")
            # The disc size is only an estimate, so hold back the last few percent.
            known = expected and written > 0
            self.report(min(written / expected, 0.95) if known else None, text)
            return now - state["changed"] > LEFTOVER_LIMIT

        return tick

    def check_cancel(self):
        if self.cancel.is_set():
            raise Cancelled("Cancelled")

    def step(self, name, args, extra=(), expected=None, patch=False):
        """Run one installer and check for itself whether it worked."""
        while True:
            self.check_cancel()
            started = time.time() - 1
            before, folders = tree_size(self.prefix), game_folders(self.prefix)
            entries = registered_games(self.prefix)
            code = run_windows(self.prefix, self.settings, args, extra, self.cancel,
                               self.disk_tick(before, expected))
            written = changed_since(self.prefix, started)
            new = sorted(game_folders(self.prefix) - folders)
            registered = bool(registered_games(self.prefix) - entries)
            if patch:
                version = game_version(self.prefix)
                worked = code == 0 or written > 1_000_000
                if version:
                    good = worked and version.startswith("1.67")
                else:  # no version to read, so go by what the patch did
                    earlier = "PATCH" in read_json(self.prefix / RECORD, [])
                    good = written > 1_000_000 or (code == 0 and earlier)
                found = f"The game's version is {version or 'unknown'}."
            else:
                good = (written >= max(50_000_000, (expected or 0) * 0.1)
                        and (registered or code == 0))
                found = (f"New game files: {', '.join(new)}." if new
                         else "No new game folder was made.")
            found += f" {gigabytes(written)} was written, and the installer ended with code {code}."
            log.info("CHECK %s: %s Registered: %s. %s", name, found, registered,
                     "PASSED" if good else "FAILED")
            self.check_cancel()
            if good:
                return self.add_result(name)
            answer = self.ask(f"{name} doesn't seem to have installed", found,
                              (("stop", "Stop"), ("accept", "It did install"),
                               ("retry", "Try again")))
            self.check_cancel()
            if answer == "accept":
                return self.add_result(name)
            if answer == "stop":
                raise Stop(f"Stopped at {name}.")

    def add_result(self, name):
        self.results.append(name)
        text = "\n".join(f"\u2713 {done} installed" for done in dict.fromkeys(self.results))
        GLib.idle_add(lambda: self.result_label.set_label(text) and False)

    def download_patch(self):
        target = self.prefix / "sims3_superpatch_1.67.exe"
        part = target.with_suffix(".part")
        log.info("Downloading %s", PATCH_URL)
        try:
            with urllib.request.urlopen(PATCH_URL, timeout=60) as src, open(part, "wb") as out:
                size, got, shown = int(src.headers.get("Content-Length") or 0), 0, 0.0
                while chunk := src.read(262144):
                    self.check_cancel()
                    out.write(chunk)
                    got += len(chunk)
                    if time.time() - shown > 0.3:
                        shown = time.time()
                        of = f" of {gigabytes(size)}" if size else ""
                        self.report(got / size if size else None,
                                    f"Downloaded {gigabytes(got)}{of}")
            if size and got != size:
                raise OSError("the connection closed early")
        except OSError as err:
            part.unlink(missing_ok=True)
            raise Stop(f"The Super Patch download failed: {err}\n\nDownload it from\n"
                       f"{PATCH_URL}\nand choose the file on the Discs page.")
        part.rename(target)
        return target

    def prepare_undo(self, done):
        """Decide how this run can be undone before anything is changed."""
        prefix, point = self.prefix, restore_point(self.prefix)
        if point.is_dir():
            answer = self.ask("An earlier run was interrupted",
                              "A restore point from before it still exists.",
                              (("stop", "Cancel"), ("keep", "Keep current files"),
                               ("back", "Go back")))
            if answer == "stop":
                raise Stop("Nothing was changed.")
            if answer == "back":
                go_back(prefix)
                raise Stop("The earlier state is back. Start again to continue.")
            delete_tree(point)
        if not done and not (prefix.exists() and find_game(prefix)):
            self.undo = "delete"  # nothing was installed here before
            return
        size = tree_size(prefix)
        _, kind = capture(["findmnt", "-n", "-o", "FSTYPE", "-T", str(prefix)])
        needed = size + sum(os.path.getsize(f) for f in self.isos.values())
        choices = [("stop", "Cancel"), ("skip", "Continue without")]
        if kind.strip() == "btrfs" or shutil.disk_usage(prefix).free > needed * 1.1:
            text = (f"This copies your current game ({gigabytes(size)}) so that cancelling "
                    "can put it back. The copy is deleted when you finish.")
            choices.append(("make", "Make restore point"))
        else:
            text = (f"There isn't enough free space for one (about {gigabytes(needed)} "
                    "is needed), so cancelling could not undo this run.")
        answer = self.ask("Make a restore point first?", text, choices)
        if answer == "stop":
            raise Stop("Nothing was changed.")
        if answer == "make":
            self.begin("Making a restore point", 0)
            make_restore_point(prefix, self.cancel, lambda part: self.report(
                min(tree_size(part) / max(size, 1), 1), f"Copying {gigabytes(size)}"))
            self.undo = "restore"

    def install(self):
        try:
            return self.run_install()
        except Cancelled:
            self.finished, self.weight = 0, 0
            message = self.roll_back()
            raise Cancelled(message)

    def roll_back(self):
        """Undo this run. Returns a message describing what happened."""
        prefix = self.prefix
        log.info("Rolling back (%s)", self.undo)
        GLib.idle_add(lambda: self.status.set_label("Undoing changes...") and False)
        self.isos = dict(self.original_isos)
        write_json(SELECTIONS, self.isos)
        if self.undo == "restore":
            go_back(prefix)
            return "Your game is back to how it was before this run."
        if self.undo == "delete":
            saved = None
            if prefix.exists():
                stop_windows(prefix)
                saved = backup_saves(prefix)
                delete_tree(prefix)
            write_json(CONFIG, [p for p in read_json(CONFIG, []) if p != str(prefix)])
            note = f" Saves were copied to {saved}." if saved else ""
            return f"Everything this run added was removed.{note}"
        return "Stopped. There was no restore point, so any files already added are still there."

    def run_install(self):
        prefix, settings = self.prefix, self.settings
        queue = [c for c, _ in PACKS if c in self.isos]
        done = installed_codes(prefix)
        sizes = {c: os.path.getsize(self.isos[c]) for c in queue}
        need_patch = "BASE" in queue or "PATCH" not in done
        patch_weight = 0.7e9
        self.total = (0.3e9 + sum(max(v, 0.3e9) for v in sizes.values())
                      + patch_weight * need_patch)
        self.finished, self.weight = 0, 0
        self.prepare_undo(done)
        self.check_cancel()
        if self.undo == "delete" and (prefix / RECORD).exists() and made_with_wine(prefix):
            log.info("Clearing an unfinished Wine setup")
            stop_windows(prefix)
            delete_tree(prefix)

        prefix.mkdir(parents=True, exist_ok=True)
        write_json(prefix / RECORD, done)
        save_settings(prefix, settings)
        write_json(CONFIG, sorted(set(read_json(CONFIG, [])) | {str(prefix)}))

        def mark(code):
            if code not in done:
                done.append(code)
            write_json(prefix / RECORD, done)

        def patch():
            undo_graphics(prefix)  # the patch replaces these files with its own
            exe, weight = self.saved_patch(), patch_weight
            if exe:
                log.info("Using the Super Patch at %s", exe)
            else:
                self.begin("Downloading the 1.67 Super Patch", patch_weight * 0.4)
                exe = self.download_patch()
                self.end()
                weight = patch_weight * 0.6
            self.begin("Running the 1.67 Super Patch", weight)
            self.step("The Super Patch", [exe], (exe.parent,), patch=True)
            mark("PATCH")
            self.end()

        self.begin("Setting up the Windows environment", 0.3e9)
        create_prefix(prefix, settings, self.cancel, self.tick_waiting)
        self.end()

        for index, code in enumerate(queue):
            self.check_cancel()
            iso = self.isos[code]
            self.begin(f"Installing {NAMES[code]} (disc {index + 1} of {len(queue)})",
                       max(sizes[code], 0.3e9))
            dev, folder = mount(iso)
            try:
                set_drive(prefix, folder, dev)
                setup = find_setup(folder)[0]
                self.step(NAMES[code], [setup], (folder, Path(iso).parent), sizes[code])
            finally:
                unmount(dev)
            mark(code)
            self.isos.pop(code, None)
            write_json(SELECTIONS, self.isos)
            self.end()
            if code == "BASE" and not patched(prefix):
                patch()
        # Packs leave a 1.67 game at 1.67, and there the Super Patch only stops with an error.
        if "PATCH" in installed_codes(prefix):
            mark("PATCH")
            log.info("PATCH not needed, the game is at %s", game_version(prefix) or "1.67")
        else:
            patch()
        self.check_cancel()
        if settings["graphics"]:  # last, because the Super Patch resets these files
            try:
                set_up_graphics(prefix)
            except (Stop, OSError) as err:
                log.warning("GRAPHICS not set up: %s", err)
        if self.want_cpu_fix:
            try:
                install_cpu_fix(prefix)
            except (Stop, OSError, zipfile.BadZipFile) as err:
                log.warning("CPU FIX not installed: %s", err)
        self.check_cancel()
        shortcut = make_shortcut(prefix, settings)
        self.undo = None
        self.report(1.0, "Finished")
        delete_tree(restore_point(prefix))
        return shortcut

    def ask_cancel(self):
        if not self.installing or self.cancel.is_set():
            return
        effect = {
            "delete": f"This closes the installer and deletes\n{self.prefix}",
            "restore": "This closes the installer and puts your game back to how it was.",
        }.get(self.undo, "This closes the installer. There is no restore point, so files "
                         "it already added will stay.")

        def answered(answer):
            if answer != "cancel" or not self.installing:
                return
            log.info("Cancel requested")
            self.cancel.set()
            self.action_button.set_sensitive(False)
            self.action_button.set_label("Cancelling...")

        self.alert("Cancel the installation?", effect,
                   (("continue", "Keep installing"), ("cancel", "Cancel")), answered)

    def installed(self, shortcut, error):
        cancelled = self.cancel.is_set()
        self.follow_log()
        self.installing = False
        self.nav.replace([])
        self.show_welcome()
        if error and cancelled:
            self.alert("Cancelled", error)
        elif error and self.undo:
            self.alert("Installation stopped",
                       f"{error}\n\nKeep what is installed so you can continue later, "
                       "or undo this run?",
                       (("keep", "Keep"), ("undo", "Undo")), self.after_stop)
        elif error:
            self.alert("Installation stopped", error)
        elif shortcut:
            self.show_finish(self.prefix,
                             "Finished" if self.adding else "The Sims 3 is installed",
                             "Installed: " + ", ".join(dict.fromkeys(self.results)),
                             self.wanted_mods)
            # One at a time, so that their questions don't pile up.
            wanted = [k for k in LAUNCHERS if k in self.wanted_launchers
                      and not launcher_problem(k) and not in_launcher(k, self.prefix)]
            self.add_launchers(wanted, self.start_chosen_mods)
        else:
            self.alert("Finished", "The game itself was not found, so no "
                                   "shortcuts were made. Check the install folder.")

    def start_chosen_mods(self):
        if self.documents and self.selected_mods():
            self.start_mods()

    def after_stop(self, answer):
        if answer == "undo":
            self.toast("Undoing changes...")
            self.in_background(self.roll_back, lambda message, error: self.alert(
                "Could not undo everything" if error else "Undone", error or message))
        else:
            point = restore_point(self.prefix)
            self.in_background(lambda: delete_tree(point), lambda _r, error:
                               error and self.alert("Restore point not deleted", error))

    # mods and launchers
    def show_extras(self):
        if self.busy:
            return
        installs = games_here()
        if not installs:
            if any(find_game(Path(p)) for p in read_json(CONFIG, [])):
                return self.wine_notice()
            return self.alert("No game found", "Install The Sims 3 with this app first.")
        if len(installs) == 1:
            return self.show_finish(installs[0], "Mods, graphics and launchers")
        self.page("Which installation?", self.group("", [
            self.row("The Sims 3", str(path), "Open",
                     lambda p=path: self.show_finish(p, "Mods, graphics and launchers"))
            for path in installs]))

    def show_finish(self, prefix, title, intro="", ticked=None):
        self.extras_prefix = prefix
        self.extras_settings = read_settings(prefix)
        if ((prefix / "play.sh").exists()
                and not shortcut_current(prefix, self.extras_settings)):
            make_shortcut(prefix, self.extras_settings)
        self.waiting = set()
        try:
            documents = game_documents(prefix)
            note = f"They go into {documents / 'Mods'}"
        except Stop as err:
            documents, note = None, str(err)
        self.documents = documents
        if documents and resource_cfg(documents):
            try:
                write_resource_cfg(documents)
            except OSError as err:
                log.warning("Resource.cfg not updated: %s", err)
        self.mod_rows, self.mod_targets = {}, set()
        self.last_event, self.done_button = None, None
        self.just_installed, self.pages_opened = bool(intro), False
        self.status_row = Adw.ActionRow(use_markup=False, subtitle_lines=0)
        self.status_tick = Gtk.Image(icon_name="object-select-symbolic")
        self.status_tick.add_css_class("success")
        self.status_spinner = Gtk.Spinner(valign=Gtk.Align.CENTER)
        self.status_row.add_prefix(self.status_tick)
        self.status_row.add_prefix(self.status_spinner)
        self.check_row = Adw.ActionRow(use_markup=False, subtitle_lines=0)
        self.check_icon = Gtk.Image()
        self.check_row.add_prefix(self.check_icon)
        rows = [self.check_row]
        for mod in MODS:
            row = Adw.ActionRow(title=mod["title"], use_markup=False, subtitle_lines=0)
            check = Gtk.CheckButton(valign=Gtk.Align.CENTER,
                                    active=(not mod.get("optional") if ticked is None
                                            else mod["key"] in ticked))
            row.add_prefix(check)
            row.set_activatable_widget(check)
            choose = Gtk.Button(label="Choose file", valign=Gtk.Align.CENTER,
                                tooltip_text="Use a zip you already downloaded")
            choose.connect("clicked", lambda _b, m=mod: self.choose_mod(m))
            row.add_suffix(choose)
            tick = Gtk.Image(icon_name="object-select-symbolic")
            tick.add_css_class("success")
            spinner = Gtk.Spinner(valign=Gtk.Align.CENTER)
            row.add_prefix(tick)
            row.add_prefix(spinner)
            self.mod_rows[mod["key"]] = (row, check, choose, tick, spinner)
            rows.append(row)
        self.update_mods()
        go = Gtk.Button(label="Install selected mods", halign=Gtk.Align.START,
                        sensitive=documents is not None)
        go.add_css_class("suggested-action")
        go.connect("clicked", lambda _b: self.start_mods())
        folder = Gtk.Button(label="Open mods folder", halign=Gtk.Align.START,
                            sensitive=documents is not None)
        folder.connect("clicked", lambda _b: self.open_mods_folder())
        buttons = Gtk.Box(spacing=8)
        buttons.append(go)
        buttons.append(folder)

        self.launcher_rows, self.lutris_open, launchers = {}, False, []
        for key, name in LAUNCHERS.items():
            row = Adw.ActionRow(title=name, use_markup=False, subtitle_lines=0)
            tick = Gtk.Image(icon_name="object-select-symbolic")
            tick.add_css_class("success")
            row.add_prefix(tick)
            add = Gtk.Button(label="Add", valign=Gtk.Align.CENTER)
            add.connect("clicked", lambda _b, k=key: self.change_launcher(k))
            row.add_suffix(add)
            self.launcher_rows[key] = (row, tick, add)
            launchers.append(row)
        self.update_launchers()
        head = [Gtk.Label(label=intro, wrap=True, xalign=0)] if intro else []
        self.page(title, *head, self.group("", [self.status_row]),
                  self.group("Shortcuts and launchers", launchers,
                             "Where you can start the game from."),
                  self.group("Graphics and performance", [
                      self.graphics_row(), self.limit_row(self.extras_settings, self.set_limit),
                      self.processor_row(), self.options_row(), *self.tiny_rows()]),
                  self.group("Mods", rows, note), buttons,
                  action=("Done", self.finish_done))
        self.done_button = self.action_button
        self.update_status()
        page = self.nav.get_visible_page()

        def refresh():  # Lutris adds the game in its own time
            if self.nav.get_visible_page() is not page:
                return False
            self.update_launchers()
            self.update_graphics()
            self.update_options()
            self.update_check()
            self.update_tiny()
            return True

        GLib.timeout_add_seconds(3, refresh)

    def graphics_row(self):
        row = Adw.ActionRow(title="Graphics card", use_markup=False, subtitle_lines=0)
        tick = Gtk.Image(icon_name="object-select-symbolic")
        tick.add_css_class("success")
        row.add_prefix(tick)
        fix = Gtk.Button(label="Set up", valign=Gtk.Align.CENTER)
        fix.connect("clicked", lambda _b: self.change_graphics(set_up_graphics))
        undo = Gtk.Button(label="Undo", valign=Gtk.Align.CENTER,
                          tooltip_text="Put the game's original graphics files back")
        undo.connect("clicked", lambda _b: self.change_graphics(undo_graphics))
        row.add_suffix(fix)
        row.add_suffix(undo)
        self.graphics_widgets = row, tick, fix, undo
        self.update_graphics()
        return row

    def update_graphics(self):
        row, tick, fix, undo = self.graphics_widgets
        text, ready, helps = graphics_status(self.extras_prefix)
        row.set_subtitle(text)
        tick.set_visible(ready and not helps)
        fix.set_visible(helps)
        undo.set_visible(any(f.with_name(f.name + BACKUP).exists()
                             for pair in graphics_files(self.extras_prefix) for f in pair))

    def change_graphics(self, change):
        try:
            change(self.extras_prefix)
            self.extras_settings["graphics"] = change is set_up_graphics
            save_settings(self.extras_prefix, self.extras_settings)
        except (Stop, OSError) as err:
            self.alert("The graphics files were not changed", str(err))
        self.update_graphics()

    def processor_row(self):
        row = Adw.ActionRow(title="Processor", use_markup=False, subtitle_lines=0)
        tick = Gtk.Image(icon_name="object-select-symbolic")
        tick.add_css_class("success")
        row.add_prefix(tick)
        button = Gtk.Button(valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda _b: self.change_cpu_fix())
        row.add_suffix(button)
        self.processor_widgets = row, tick, button
        self.update_processor()
        return row

    def update_processor(self):
        row, tick, button = self.processor_widgets
        name, need = processor()
        here = has_cpu_fix(self.extras_prefix)
        text = PROCESSOR_ADVICE[need]
        if here:
            text = "S3SS is installed. Press Insert in the game to open it."
            if need != "required":
                text += (" Your processor does not need it, so remove it if the game "
                         "does not start.")
        row.set_subtitle(f"{name}\n{text}")
        tick.set_visible(here or need != "required")
        button.set_label("Remove S3SS" if here else "Install S3SS")

    def change_cpu_fix(self):
        if self.busy:
            return
        prefix = self.extras_prefix
        change = remove_cpu_fix if has_cpu_fix(prefix) else install_cpu_fix

        def finished(_result, error):
            self.clear_toast()
            if error:
                self.alert("S3SS was not changed", error)
            self.save_launch()
            self.update_processor()

        self.toast("Changing S3SS...", timeout=0)
        self.in_background(lambda: change(prefix), finished)

    def suggested_size(self):
        """How much bigger a 1080p-sized interface has to be on the largest screen here."""
        height = 1080
        for monitor in self.get_display().get_monitors():
            area = monitor.get_geometry()
            scale = getattr(monitor, "get_scale", monitor.get_scale_factor)()
            height = max(height, min(area.width, area.height) * scale)
        if height <= 1200:
            return None  # the interface was made for this
        return min(TINY_SIZES, key=lambda size: abs(size - height / 1080))

    def tiny_rows(self):
        size, _current = tiny_state(self.extras_prefix, self.documents)
        self.tiny_size = size if size in TINY_SIZES else self.suggested_size() or 1.25
        best = self.suggested_size()

        def chosen(row, _property):
            self.tiny_size = TINY_SIZES[row.get_selected()]
            self.update_tiny()

        sizes = Adw.ComboRow(title="Interface size", selected=TINY_SIZES.index(self.tiny_size),
                             model=Gtk.StringList.new([f"{n:g}\u00d7" for n in TINY_SIZES]),
                             subtitle=f"{best:g}\u00d7 suits your screen" if best
                             else "Your screen does not need this, but you can still use it")
        sizes.connect("notify::selected", chosen)
        row = Adw.ActionRow(title=f"Tiny UI Fix {TINY_VERSION}", use_markup=False,
                            subtitle_lines=0)
        tick = Gtk.Image(icon_name="object-select-symbolic")
        tick.add_css_class("success")
        row.add_prefix(tick)
        page = Gtk.Button(label="Website", valign=Gtk.Align.CENTER)
        page.connect("clicked", lambda _b: self.open_uri(TINY_PAGE))
        make = Gtk.Button(valign=Gtk.Align.CENTER)
        make.connect("clicked", lambda _b: self.change_tiny(make_it=True))
        remove = Gtk.Button(label="Remove", valign=Gtk.Align.CENTER)
        remove.connect("clicked", lambda _b: self.change_tiny(make_it=False))
        for button in (page, remove, make):
            row.add_suffix(button)
        self.tiny_widgets = row, tick, make, remove
        self.tiny_label = Gtk.Label(xalign=0, hexpand=True, wrap=True)
        self.tiny_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
        stop = Gtk.Button(label="Cancel", valign=Gtk.Align.CENTER)
        stop.connect("clicked", lambda _b: self.stop_tiny())
        self.tiny_stop = stop
        words = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, hexpand=True,
                        valign=Gtk.Align.CENTER)
        words.append(self.tiny_label)
        words.append(self.tiny_bar)
        line = Gtk.Box(spacing=12, margin_top=10, margin_bottom=10, margin_start=14,
                       margin_end=14)
        line.append(words)
        line.append(stop)
        self.tiny_progress = Adw.PreferencesRow(child=line, activatable=False, visible=False)
        self.update_tiny()
        return [sizes, row, self.tiny_progress]

    def show_tiny_progress(self, fraction, text):
        if not self.tiny_cancel.is_set():
            self.tiny_label.set_label(text)
        self.tiny_bar.set_fraction(min(fraction, 1))
        return False

    def stop_tiny(self):
        log.info("Tiny UI Fix cancel requested")
        self.tiny_cancel.set()
        self.tiny_stop.set_sensitive(False)
        self.tiny_label.set_label("Cancelling...")

    def update_tiny(self):
        row, tick, make, remove = self.tiny_widgets
        size, current = tiny_state(self.extras_prefix, self.documents)
        installed = bool(self.documents) and tiny_package(self.documents).exists()
        if not installed:
            text = ("Not installed. Do this after adding your mods. The first time downloads "
                    "about 74 MB.")
        elif not current:
            text = "Your mods or packs changed since this was made. Press Update."
        else:
            text = f"Installed at {size:g}\u00d7"
        if not shutil.which("ffmpeg"):
            text += ("\nThe mouse pointer keeps its normal size, because ffmpeg is not "
                     "installed.")
        working = self.tiny_progress.get_visible()
        if working:  # the bar says how it is going
            text = "Working on it"
        row.set_subtitle(f"By Just Harry. Makes menus, text and the pointer bigger.\n{text}")
        tick.set_visible(installed and current and not working)
        remove.set_visible(installed and not working)
        make.set_label("Update" if installed else "Install")
        make.set_visible(bool(self.documents) and not working
                         and not (installed and current and size == self.tiny_size))

    def change_tiny(self, make_it):
        if self.busy:
            return
        prefix, documents, size = self.extras_prefix, self.documents, self.tiny_size
        if self.waiting and make_it:
            return self.alert("Mods are still arriving", "Wait for them, or press Finish without "
                              "the rest, and do this last.")

        def work():
            if prefix_processes(prefix):
                raise Stop("Close the game first.")
            if make_it:
                make_tiny(prefix, documents, size, lambda fraction, text: GLib.idle_add(
                    self.show_tiny_progress, fraction, text), self.tiny_cancel)
            else:
                remove_tiny(prefix, documents)

        def finished(_result, error):
            self.tiny_progress.set_visible(False)
            if error and not self.tiny_cancel.is_set():
                self.alert("The interface size was not changed", error)
            self.update_tiny()
            self.update_check()

        self.tiny_cancel.clear()
        self.tiny_stop.set_sensitive(True)
        self.show_tiny_progress(0, "Starting")
        self.tiny_progress.set_visible(make_it)
        self.update_tiny()
        self.in_background(work, finished)

    def options_row(self):
        row = Adw.ActionRow(title="Recommended game options", use_markup=False, subtitle_lines=0)
        tick = Gtk.Image(icon_name="object-select-symbolic")
        tick.add_css_class("success")
        row.add_prefix(tick)
        button = Gtk.Button(label="Apply", valign=Gtk.Align.CENTER)
        button.connect("clicked", lambda _b: self.apply_options())
        row.add_suffix(button)
        self.option_widgets = row, tick, button
        self.update_options()
        return row

    def update_options(self):
        row, tick, button = self.option_widgets
        state = options_set(self.extras_prefix)
        about = ("Turns off the in-game shop, memories and interactive loading screens, and "
                 "sets tree detail to high.")
        row.set_subtitle(about + "\n" + {
            None: "Start the game to its main menu and quit, then come back here.",
            True: "Applied", False: "Not applied"}[state])
        tick.set_visible(state is True)
        button.set_visible(state is False)

    def apply_options(self):
        try:
            set_game_options(self.extras_prefix)
        except (Stop, OSError) as err:
            self.alert("The options were not changed", str(err))
        self.update_options()

    def set_limit(self, fps):
        log.info("FPS changed to %s", fps)
        self.extras_settings["fps"] = fps
        self.save_launch()

    def save_launch(self):
        """Pass a changed limit or processor fix on to everything that starts the game."""
        try:
            save_settings(self.extras_prefix, self.extras_settings)
            make_shortcut(self.extras_prefix, self.extras_settings)
            update_faugus(self.extras_prefix, self.extras_settings)
        except OSError as err:
            return self.alert("The change was not saved", str(err))
        if in_launcher("lutris", self.extras_prefix):
            self.alert("Update Lutris too",
                       "Lutris keeps its own copy. In the game's Configure window there, set "
                       f"DXVK_FRAME_RATE to {self.extras_settings['fps'] or 'nothing'} under "
                       "System options, and under Runner options make sure the DLL override "
                       + ("wininet = n,b is listed." if has_cpu_fix(self.extras_prefix)
                          else "wininet is not listed."))

    def update_launchers(self):
        for key, (row, tick, add) in self.launcher_rows.items():
            problem = launcher_problem(key)
            added = in_launcher(key, self.extras_prefix)
            if added:
                text = "Added"
                if key == "faugus":
                    text += ". If Faugus was open, close it fully and start it again."
            elif problem:
                text = problem
            elif key == "lutris" and self.lutris_open:
                text = "Click Install in the Lutris window to finish"
            else:
                text = "Not added yet"
            row.set_subtitle(text)
            tick.set_visible(added)
            add.set_label("Remove" if added else "Add")
            add.set_visible(not problem and (not added or key in SHORTCUTS))

    def change_launcher(self, key):
        if key in SHORTCUTS and in_launcher(key, self.extras_prefix):
            try:
                remove_shortcut(key, self.extras_prefix)
            except OSError as err:
                self.alert("Not removed", str(err))
            return self.update_launchers()
        self.add_launchers([key])

    def add_launchers(self, keys, then=None):
        """Add the game to each launcher in turn, then carry on."""
        if self.busy:
            return
        if not keys:
            return then and then()

        def done(error=None):
            if error:
                log.warning("LAUNCHER %s: %s", keys[0], error)
                self.alert(f"Not added to {LAUNCHERS[keys[0]]}", error)
            self.update_launchers()
            self.add_launchers(keys[1:], then)

        if keys[0] == "steam" and steam_running():
            return self.ask_restart_steam(done)
        add = {"menu": lambda: add_shortcut("menu", self.extras_prefix, self.extras_settings),
               "desktop": lambda: add_shortcut("desktop", self.extras_prefix,
                                               self.extras_settings),
               "faugus": self.add_faugus, "lutris": self.open_lutris,
               "steam": lambda: add_to_steam(self.extras_prefix, self.extras_settings)}
        try:
            add[keys[0]]()
        except (Stop, OSError) as err:
            return done(str(err))
        done()

    def ask_restart_steam(self, done):
        def answered(answer):
            if answer != "restart":
                return done()
            self.toast("Restarting Steam...", timeout=0)

            def work():
                close_steam()
                add_to_steam(self.extras_prefix, self.extras_settings)

            def finished(_result, error):
                self.clear_toast()
                if not steam_running() and shutil.which("steam"):
                    subprocess.Popen(["steam"], start_new_session=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                done(error)

            self.in_background(work, finished)

        self.alert("Restart Steam?",
                   "Steam only notices a new game when it starts. Restarting it stops any game "
                   "or download running in Steam.",
                   (("cancel", "Not now"), ("restart", "Restart Steam")), answered)

    def update_mods(self):
        sources = read_json(self.extras_prefix / MOD_SOURCES, {})
        for mod in MODS:
            row, check, _choose, tick, spinner = self.mod_rows[mod["key"]]
            found = self.documents and installed_mod(mod, self.documents)
            waiting = mod["key"] in self.waiting and not found
            if found:
                source, name = sources.get(mod["key"], (None, ""))
                state = SOURCE_TEXT.get(source, f"Installed ({found.name})").format(name)
                self.waiting.discard(mod["key"])
            elif waiting:
                state = "Waiting for it to arrive in your Downloads folder"
                if self.pages_opened:
                    state += f". {mod.get('hint', '')}"
            else:
                state = f"Not installed. From {mod['from']}."
            row.set_subtitle(f"{mod['about']} By {mod['by']}.\n{state}")
            tick.set_visible(bool(found))
            spinner.set_visible(waiting)
            spinner.set_spinning(waiting)
            check.set_visible(not found and not waiting)
            check.set_active(check.get_active() and not found)
        self.update_check()
        self.update_status()

    def update_check(self):
        good, title, text = mods_check(self.extras_prefix, self.documents)
        if title != self.check_row.get_title():
            log.info("MODS CHECK %s. %s", title, text)
        self.check_row.set_title(title)
        self.check_row.set_subtitle(text)
        self.check_icon.set_from_icon_name(
            {True: "object-select-symbolic", False: "dialog-warning-symbolic"}.get(
                good, "dialog-information-symbolic"))
        for name, on in (("success", good is True), ("warning", good is False)):
            (self.check_icon.add_css_class if on else self.check_icon.remove_css_class)(name)

    def update_status(self, event=None):
        """Sum up the mods at the top of the page, and what the Done button will do."""
        self.last_event = event or self.last_event
        names = {m["key"]: m["title"] for m in MODS}
        done = [k for k in self.mod_targets if self.documents and installed_mod(
            next(m for m in MODS if m["key"] == k), self.documents)]
        left = [names[k] for k in names if k in self.waiting]
        self.status_row.set_visible(bool(self.mod_targets or self.just_installed))
        if not self.mod_targets:
            title, text = "Everything is finished", "You can start the game now."
        else:
            title = f"{len(done)} of {len(self.mod_targets)} mods installed"
            if left:
                text = f"Watching {downloads_folder()} for: {', '.join(left)}"
            elif len(done) == len(self.mod_targets):
                title = f"All {len(done)} mods are installed"
                text = "Everything is finished. You can start the game now."
            else:
                text = "Some mods are not installed. See the list below."
        if self.last_event:
            text = f"{self.last_event}\n{text}"
        self.status_row.set_title(title)
        self.status_row.set_subtitle(text)
        self.status_tick.set_visible(not left and len(done) == len(self.mod_targets))
        self.status_spinner.set_visible(bool(left))
        self.status_spinner.set_spinning(bool(left))
        if self.done_button:
            self.done_button.set_label("Finish without the rest" if left else "Done")

    def finish_done(self):
        if self.busy:
            return
        self.waiting = set()
        self.home()

    def announce_mods(self):
        """Tell someone who is still looking at their browser that the mods are in."""
        if self.waiting or self.is_active():
            return
        note = Gio.Notification.new("Your Sims 3 mods are installed")
        note.set_body(self.status_row.get_title())
        self.get_application().send_notification("mods", note)

    def open_mods_folder(self):
        folder = self.documents / "Mods" / "Packages"
        folder.mkdir(parents=True, exist_ok=True)
        self.open_uri(folder.as_uri())

    def open_uri(self, uri):
        log.info("OPEN %s", uri)
        try:
            Gio.AppInfo.launch_default_for_uri(uri, None)
        except GLib.Error as err:
            self.alert("Could not open it", f"{err.message}\n{uri}")

    def selected_mods(self):
        return [m for m in MODS if self.mod_rows[m["key"]][1].get_active()]

    def start_mods(self):
        if self.busy:
            return
        chosen = self.selected_mods()
        if not chosen:
            return self.alert("Nothing to install", "Tick at least one mod.")
        documents, prefix = self.documents, self.extras_prefix
        self.mod_targets |= {m["key"] for m in chosen}
        self.update_status("Installing mods...")

        def work():
            manual, failed, caught = [], [], []
            with tempfile.TemporaryDirectory() as tmp:
                fetched = {}
                for mod in chosen:
                    archive, source = find_download(mod), "downloads"
                    url = mod["download"]
                    if not archive and url:
                        try:
                            if url not in fetched:
                                fetched[url] = Path(tmp) / f"{len(fetched)}.zip"
                                fetch(url, fetched[url])
                            if zipfile.is_zipfile(fetched[url]):
                                archive, source = fetched[url], "direct"
                        except OSError as err:
                            log.warning("Download failed: %s", err)
                    if not archive:
                        manual.append(mod)
                        continue
                    try:
                        install_mod(mod, archive, documents)
                        remember_source(prefix, mod, source, archive)
                        if source == "downloads":
                            caught.append(archive.name)
                    except Stop as err:
                        log.warning("MOD %s failed: %s", mod["key"], err)
                        failed.append(f"{mod['title']}: {err}")
            return manual, failed, caught

        def finished(result, error):
            manual, failed, caught = result or ([], [], [])
            self.last_event = (f"Already in your Downloads folder, so installed from there: "
                               f"{', '.join(dict.fromkeys(caught))}" if caught else None)
            self.update_mods()
            if error or failed:
                self.alert("Some mods were not installed", error or "\n\n".join(failed))
            if manual:
                self.download_in_browser(manual)

        self.in_background(work, finished)

    def download_in_browser(self, mods):
        """NRaas turns away automatic downloads, so let the user's own browser fetch them."""
        self.waiting = {m["key"] for m in mods}
        self.update_mods()
        for link in dict.fromkeys(m["browser"] for m in mods):
            self.open_uri(link)
        self.last_event = "Opened your web browser to download the rest"
        self.update_status()
        page, started = self.nav.get_visible_page(), time.time()
        self.pages_opened = False
        GLib.timeout_add_seconds(2, lambda: self.watch_downloads(page, started))

    def watch_downloads(self, page, started):
        """Install awaited mods when their zips show up in Downloads."""
        if self.nav.get_visible_page() is not page:
            return False
        if time.time() - started > 1800:
            self.waiting = set()
            self.last_event = ("Stopped watching your Downloads folder after 30 minutes. Click "
                               "Install selected mods to go on.")
            self.update_mods()
            return False
        if self.busy:
            return True
        for mod in MODS:
            if mod["key"] not in self.waiting:
                continue
            archive = find_download(mod)
            if archive:
                self.waiting.discard(mod["key"])
                self.add_mod_file(mod, archive, "downloads")
                self.announce_mods()
                continue
            wrong = mod["avoid"] and next(
                (p for p in downloads_folder().glob("*.zip")
                 if mod["avoid"].match(p.name) and p.stat().st_mtime > started), None)
            if wrong:
                self.waiting.discard(mod["key"])
                self.update_mods()
                self.alert("That is a different version",
                           f"{wrong.name} is not the 1.67 disc version.\n\n{mod['hint']}")
        if self.waiting and not self.pages_opened and time.time() - started > BROWSER_WAIT:
            # The direct links did not work, so fall back to the mods' own pages.
            self.pages_opened = True
            log.info("No download after %s s, opening the pages", BROWSER_WAIT)
            for link in dict.fromkeys(m["page"] for m in MODS if m["key"] in self.waiting):
                self.open_uri(link)
            self.update_mods()
        return bool(self.waiting)

    def add_mod_file(self, mod, archive, source):
        self.mod_targets.add(mod["key"])
        try:
            install_mod(mod, archive, self.documents)
            remember_source(self.extras_prefix, mod, source, archive)
            where = "Found in Downloads" if source == "downloads" else "From your file"
            self.last_event = f"{where}: {Path(archive).name}. {mod['title']} is now installed."
        except (Stop, OSError) as err:
            log.warning("MOD %s failed: %s", mod["key"], err)
            self.alert(f"{mod['title']} was not installed", str(err))
        self.update_mods()

    def choose_mod(self, mod):
        if self.busy or not self.documents:
            return

        def chosen(file):
            path = Path(file.get_path())
            if mod["avoid"] and mod["avoid"].match(path.name) and not mod["file"].match(path.name):
                return self.alert("That is a different version",
                                  f"{path.name} is not the 1.67 disc version.\n\n{mod['hint']}")
            self.add_mod_file(mod, path, "chosen")

        self.pick("open", f"Zip for {mod['title']}", chosen)

    def add_faugus(self):
        add_to_faugus(self.extras_prefix, self.extras_settings)

    def open_lutris(self):
        script = lutris_script(self.extras_prefix, self.extras_settings)
        command = [*lutris_command(), "-i", str(script)]
        log.info("RUN %s", shlex.join(command))
        subprocess.Popen(command, start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.lutris_open = True

    # uninstall
    def show_uninstall(self):
        rows = []
        for path in read_json(CONFIG, []):
            here = Path(path).exists()
            row = self.row("Installation", path if here else
                           f"{path}\nThis folder is gone, or its drive is not connected.",
                           "Remove game" if here else "Clean up",
                           lambda p=path: self.confirm_remove(Path(p)))
            if here:
                one = Gtk.Button(label="Remove a pack", valign=Gtk.Align.CENTER)
                one.connect("clicked", lambda _b, p=path: self.remove_pack(Path(p)))
                row.add_suffix(one)
            rows.append(row)
        rows.append(self.row("Installed somewhere else?", "Point to its folder",
                             "Browse", self.browse_install))
        self.page("Uninstall", self.group("", rows))

    def browse_install(self):
        def chosen(folder):
            path = Path(folder.get_path())
            if not (path / RECORD).exists():
                return self.alert("Not found", "This installer did not set up that folder.")
            write_json(CONFIG, sorted(set(read_json(CONFIG, [])) | {str(path)}))
            self.nav.pop()
            self.show_uninstall()

        self.pick("select_folder", "Choose the game folder", chosen)

    def remove_pack(self, prefix):
        if self.busy:
            return
        if made_with_wine(prefix):
            return self.wine_notice()
        settings = read_settings(prefix)
        exe = prefix / "drive_c/windows/system32/uninstaller.exe"
        self.toast("Opening the Windows uninstaller...")

        def work():
            before = installed_packs(prefix)
            run_windows(prefix, settings, [exe])
            return clean_removed_packs(prefix, before)

        def finished(names, error):
            if error:
                return self.alert("The pack was not fully removed", error)
            if not find_game(prefix):
                return self.confirm_remove(prefix)
            if names:
                self.home()  # the first page lists the packs
                self.alert("Pack removed", f"{', '.join(names)}: the files and registry "
                                           "entries are deleted.")
            else:
                self.alert("Nothing was removed", "All your packs are still installed.")

        self.in_background(work, finished)

    def confirm_remove(self, prefix):
        if self.busy:
            return
        problem = removal_problem(prefix)
        if problem:
            return self.alert("Not removed", problem)
        items = []
        if prefix.exists():
            items.append(f"The whole folder {prefix}, with the game, packs, mods, settings and "
                         "its Windows registry")
        if restore_copies(prefix):
            items.append("The restore point copy of the game")
        places = places_left(prefix)
        if places:
            items.append(f"The game's entry in: {', '.join(places)}")
        if not items:
            write_json(CONFIG, [p for p in read_json(CONFIG, []) if p != str(prefix)])
            return self.finish_removal((None, []), None, False)
        text = "This deletes, without using the Trash:\n" + "".join(
            f"\n\u2022 {item}" for item in items)
        if prefix.exists() and prefix_processes(prefix):
            text += "\n\nThe game or one of its programs is running and will be closed."
        if "Faugus Launcher" in places:
            text += "\n\nIf Faugus is open, close it first."
        if "Steam" in places and steam_running():
            text += ("\n\nSteam will restart, which stops any game or download running in it.")
        choices = [("cancel", "Cancel")]
        saves = saves_folder(prefix)
        if saves and saves.is_relative_to(prefix.resolve()):
            text += "\n\nYou have saved games. They can be copied to your home folder first."
            choices.append(("keep", "Keep saves, delete the rest"))
        elif saves:
            text += f"\n\nYour saved games are outside this folder and stay:\n{saves}"
        choices.append(("delete", "Delete everything"))

        def answered(answer):
            if answer in ("keep", "delete"):
                self.remove_game(prefix, keep_saves=answer == "keep")

        self.alert("Delete The Sims 3 completely?", text, tuple(choices), answered)

    def remove_game(self, prefix, keep_saves=True):
        here = prefix.exists()
        self.toast("Deleting The Sims 3...", timeout=0)
        self.in_background(lambda: remove_everything(prefix, keep_saves),
                           lambda result, error: self.finish_removal(result, error, here))

    def finish_removal(self, result, error, here):
        self.clear_toast()
        self.home()
        if error:
            return self.alert("Not removed", error)
        saved, problems = result
        note = f"\n\nYour saves were copied to {saved}" if saved else ""
        if problems:
            return self.alert("Not everything was removed", "\n".join(problems) + note
                              + "\n\nOpen Uninstall again to retry.")
        if not here:
            return self.alert("Entries removed", "Nothing on this computer points to that folder "
                              "any more. If it is on a drive that is not connected, the game "
                              "files are still on it.")
        self.alert("Completely removed", "No game files, registry entries, shortcuts or "
                   f"launcher entries are left.{note}\n\nYour ISO files and the mod zips in "
                   "Downloads were not touched.")


class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_activate(self):
        window = self.props.active_window or Window(self)
        window.present()
        missing = [t for t in ("udisksctl", "findmnt") if not shutil.which(t)]
        if missing:
            window.show_commands("tools", "Missing: " + ", ".join(missing))


if __name__ == "__main__":
    if "--version" in sys.argv:
        print(VERSION)
    else:
        start_logging()
        log_system()
        App().run()
