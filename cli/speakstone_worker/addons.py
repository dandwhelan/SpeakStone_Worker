"""Keep the player's installed SpeakStone add-ons up to date (owner 2026-11-24: players who run the Worker should always
have the newest add-on).

What it does, for every WoW game folder wowtext.find_games() finds (_retail_, _forever_, ...):
- looks at the SpeakStone add-ons already in Interface/AddOns (the base add-on and every voice pack). It never installs
  an add-on the player does not have, and leaves alone a folder that is a link/junction, holds `.git`, holds a
  `.no-auto-update` file, or whose version it cannot read (a development copy);
- asks GitHub for each one's latest release (api.github.com/repos/dandwhelan/<folder>/releases/latest; every add-on
  folder is named after its repo, and each `vX.Y.Z` tag's release carries `<folder>-vX.Y.Z[-forever].zip`, made by the
  BigWigs packager in the repo's release.yml). No key is sent to GitHub, and only GitHub's own hosts are followed;
- updates only while WoW for that game folder is not running, and only when the release is newer than what is
  installed (a hand-uploaded pack whose GitHub release is older than CurseForge's is never downgraded);
- downloads into a staging folder, checks the size against GitHub's, the zip's checksums, that every entry sits under
  `<folder>/` (no `..`, no absolute path, no link) and that `<folder>/<folder>.toc` says the release's version, then
  swaps the folder in whole: rename the old folder out, rename the new one in, delete the old one.

Never a backup folder inside Interface/AddOns: a `.backup_*` there made WoW hang for minutes at logout (questwow
CLAUDE.md). The staging folder is the Worker's own data folder when it is on the same disk as WoW (so the swap is two
renames); otherwise it is `<game folder>/.SpeakStoneWorker_update`, outside Interface. A swap cut short (power cut) is
put back at the next run from what is left in the staging folder.

The base add-on is updated before the packs of that game folder, and the packs wait when it could not be: packs from
6.1.1 on store long lines in parts that an older base add-on cannot play.
"""
import http.client
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from . import __version__

OWNER = "dandwhelan"
API = "https://api.github.com/repos/{owner}/{repo}/releases/latest"
REPOS_API = "https://api.github.com/users/{owner}/repos?per_page=100&type=owner"
ALLOWED_HOSTS = ("api.github.com", "github.com", "objects.githubusercontent.com",
                 "release-assets.githubusercontent.com")
BASE_ADDONS = ("SpeakStone_Main", "SpeakStone_Forever_Main")
SUPPORTED_GAMES = ("_retail_", "_forever_")
BASE_FOR_GAME = {"_retail_": "SpeakStone_Main", "_forever_": "SpeakStone_Forever_Main"}
RETIRED_ADDONS = frozenset({"SpeakStone_Pack_Chatter"})   # replaced by Part1/2/3; never offered as a new install
RETIRED_REPLACEMENTS = {
    "SpeakStone_Pack_Chatter": (
        "SpeakStone_Pack_Chatter_Part1",
        "SpeakStone_Pack_Chatter_Part2",
        "SpeakStone_Pack_Chatter_Part3",
    ),
}
PRESETS = {
    "_retail_": (
        ("starter", "Retail Starter", "Base add-on + current expansions (Midnight, The War Within) + Chatter",
         ("SpeakStone_Main", "SpeakStone_Pack_Midnight", "SpeakStone_Pack_TheWarWithin",
          "SpeakStone_Pack_Chatter_Part1", "SpeakStone_Pack_Chatter_Part2", "SpeakStone_Pack_Chatter_Part3")),
        ("full", "Full Retail", "Base add-on + every Retail voice pack", None),
    ),
    "_forever_": (
        ("starter", "Forever Starter", "Forever base add-on + Audio Pack 1 + Forever Chatter",
         ("SpeakStone_Forever_Main", "SpeakStone_Forever_Audio_Pack1", "SpeakStone_Forever_Chatter")),
        ("full", "Full Forever", "Forever base add-on + every WoW Forever voice pack", None),
    ),
}
KNOWN_ADDONS = {
    "_retail_": (
        "SpeakStone_Main",
        "SpeakStone_Pack_Classic_Part1",
        "SpeakStone_Pack_Classic_Part2",
        "SpeakStone_Pack_TheBurningCrusade",
        "SpeakStone_Pack_WrathoftheLichKing",
        "SpeakStone_Pack_Cataclysm_Part1",
        "SpeakStone_Pack_Cataclysm_Part2",
        "SpeakStone_Pack_MistsofPandaria",
        "SpeakStone_Pack_WarlordsofDraenor",
        "SpeakStone_Pack_Legion",
        "SpeakStone_Pack_BattleforAzeroth",
        "SpeakStone_Pack_Shadowlands",
        "SpeakStone_Pack_Dragonflight",
        "SpeakStone_Pack_TheWarWithin",
        "SpeakStone_Pack_Midnight",
        "SpeakStone_Pack_Chatter_Part1",
        "SpeakStone_Pack_Chatter_Part2",
        "SpeakStone_Pack_Chatter_Part3",
    ),
    "_forever_": (
        "SpeakStone_Forever_Main",
        "SpeakStone_Forever_Audio_Pack1",
        "SpeakStone_Forever_Audio_Pack2",
        "SpeakStone_Forever_Audio_Pack3",
        "SpeakStone_Forever_Chatter",
    ),
}
FRIENDLY_NAMES = {
    "SpeakStone_Main": "SpeakStone (base add-on)",
    "SpeakStone_Forever_Main": "SpeakStone Forever (base add-on)",
    "SpeakStone_Pack_Classic_Part1": "Classic (Part 1)",
    "SpeakStone_Pack_Classic_Part2": "Classic (Part 2)",
    "SpeakStone_Pack_TheBurningCrusade": "The Burning Crusade",
    "SpeakStone_Pack_WrathoftheLichKing": "Wrath of the Lich King",
    "SpeakStone_Pack_Cataclysm_Part1": "Cataclysm (Part 1)",
    "SpeakStone_Pack_Cataclysm_Part2": "Cataclysm (Part 2)",
    "SpeakStone_Pack_MistsofPandaria": "Mists of Pandaria",
    "SpeakStone_Pack_WarlordsofDraenor": "Warlords of Draenor",
    "SpeakStone_Pack_Legion": "Legion",
    "SpeakStone_Pack_BattleforAzeroth": "Battle for Azeroth",
    "SpeakStone_Pack_Shadowlands": "Shadowlands",
    "SpeakStone_Pack_Dragonflight": "Dragonflight",
    "SpeakStone_Pack_TheWarWithin": "The War Within",
    "SpeakStone_Pack_Midnight": "Midnight",
    "SpeakStone_Pack_Chatter_Part1": "Chatter (Part 1)",
    "SpeakStone_Pack_Chatter_Part2": "Chatter (Part 2)",
    "SpeakStone_Pack_Chatter_Part3": "Chatter (Part 3)",
    "SpeakStone_Forever_Audio_Pack1": "Forever Audio Pack 1",
    "SpeakStone_Forever_Audio_Pack2": "Forever Audio Pack 2",
    "SpeakStone_Forever_Audio_Pack3": "Forever Audio Pack 3",
    "SpeakStone_Forever_Chatter": "Forever Chatter",
}
NAME_RE = re.compile(r"^SpeakStone_(?:Main|Forever_Main|Pack_[A-Za-z0-9_]{1,60}|Forever_[A-Za-z0-9_]{1,60})$")
DEV_MARKER = ".no-auto-update"
MAX_ZIP_BYTES = 1_000_000_000          # the biggest pack zip is ~520 MB (CurseForge's cap is ~513 MB)
MAX_UNPACKED_BYTES = 3_000_000_000      # audio is stored, not compressed: anything far bigger is not a pack
MAX_ENTRIES = 200_000
CHECK_EVERY = 6 * 3600                  # GitHub allows 60 unauthenticated calls an hour; one look is one per add-on
RETRY_AFTER_FAILURE = 3600
API_TIMEOUT = 15
DOWNLOAD_TIMEOUT = 120                  # per read, not for the whole file
STATE_NAME = "addon_update.json"
STAGE_NAME = "addon_update"             # in the Worker's data folder
GAME_STAGE_NAME = ".SpeakStoneWorker_update"   # in the game folder, only when the data folder is on another disk
JOB_NAME = "job.json"


class UpdateError(Exception):
    """Why one add-on was not updated, in plain words."""


# --------------------------------------------------------------------------
# Versions and the installed add-ons
# --------------------------------------------------------------------------

def parse_version(text):
    m = re.match(r"^v?(\d+(?:\.\d+){0,3})$", (text or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def _norm(v):
    return v + (0,) * (4 - len(v))


def is_newer(candidate, current):
    a, b = parse_version(candidate), parse_version(current)
    return a is not None and b is not None and _norm(a) > _norm(b)


def same_version(a, b):
    a, b = parse_version(a), parse_version(b)
    return a is not None and b is not None and _norm(a) == _norm(b)


def toc_version(text):
    m = re.search(r"^##\s*Version:\s*(\S+)", text or "", re.M)
    return m.group(1) if m else None


def _is_link(p):
    """A symlink, or on Windows a junction or any other reparse point (how a dev links a git clone into AddOns)."""
    try:
        st = os.lstat(p)
    except OSError:
        return True                                   # cannot even look at it: leave it alone
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)   # FILE_ATTRIBUTE_REPARSE_POINT


def dev_reason(folder):
    """Why this add-on folder must not be touched, or '' when it may be updated."""
    if _is_link(folder):
        return "a linked folder"
    if (folder / ".git").exists():
        return "a git folder"
    if (folder / DEV_MARKER).exists():
        return f"marked {DEV_MARKER}"
    return ""


def installed_addons(game):
    """[(name, folder, version or None, dev reason)] for every SpeakStone add-on in this game folder, base add-ons first."""
    addons = game / "Interface" / "AddOns"
    out = []
    try:
        names = sorted(p.name for p in addons.iterdir() if NAME_RE.match(p.name))
    except OSError:
        return out
    for name in names:
        folder = addons / name
        reason = dev_reason(folder)
        if not reason and not folder.is_dir():
            continue
        version = None
        if not reason:
            try:
                version = toc_version((folder / f"{name}.toc").read_text(encoding="utf-8", errors="replace"))
            except OSError:
                version = None
        out.append((name, folder, version, reason))
    out.sort(key=lambda r: (r[0] not in BASE_ADDONS, r[0]))
    return out


# --------------------------------------------------------------------------
# Is WoW running from this game folder?
# --------------------------------------------------------------------------

_WOW_EXE = re.compile(r"^wow[a-z0-9_-]*\.exe$", re.I)     # Wow.exe, WowClassic.exe, WowT.exe, WowB.exe, Wow-64.exe


def _image_path(pid):
    import ctypes
    from ctypes import wintypes
    k = ctypes.windll.kernel32
    k.OpenProcess.restype = ctypes.c_void_p
    h = k.OpenProcess(0x1000, False, int(pid))              # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if k.QueryFullProcessImageNameW(ctypes.c_void_p(h), 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        k.CloseHandle(ctypes.c_void_p(h))


def wow_processes():
    """[(exe name, full path or None)] for every running WoW game program. A path that cannot be read is None."""
    out = []
    if sys.platform == "win32":
        from .update import _process_table
        for pid, (_parent, name) in _process_table().items():
            if _WOW_EXE.match(name or "") and name != "wowvoiceproxy.exe":     # voice chat helper, not the game
                try:
                    out.append((name, _image_path(pid)))
                except Exception:
                    out.append((name, None))
        return out
    # Linux/Wine: the game shows up as a process whose command line names the exe
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return out
    for pid in pids:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = f.read(4096).split(b"\0")
        except OSError:
            continue
        for a in args[:3]:
            s = a.decode("utf-8", errors="replace").replace("\\", "/")
            base = s.rsplit("/", 1)[-1]
            if _WOW_EXE.match(base):
                out.append((base, None))                  # a Wine path is not the Linux path: treat as "maybe here"
                break
    return out


def wow_running_in(game, procs=None):
    """True when WoW may be running from this game folder. A WoW whose path cannot be read counts as running here."""
    procs = wow_processes() if procs is None else procs
    want = os.path.normcase(os.path.abspath(str(game)))
    for _name, path in procs:
        if not path:
            return True
        if os.path.normcase(os.path.abspath(os.path.dirname(path))) == want:
            return True
    return False


# --------------------------------------------------------------------------
# GitHub (no key, https, GitHub's own hosts only, redirects included)
# --------------------------------------------------------------------------

def url_allowed(url):
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    return u.scheme == "https" and (u.hostname or "").lower() in ALLOWED_HOSTS and not u.username and not u.password


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not url_allowed(newurl):
            raise urllib.error.URLError(f"redirect to a host that is not allowed (HTTP {code})")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            for h in ("Authorization", "Cookie"):           # never sent anyway; make sure nothing carries one on
                new.remove_header(h)
        return new


_OPENER = urllib.request.build_opener(_CheckedRedirects)


def _request(url, accept):
    # Deliberately no Authorization header: GitHub's public releases need no key, and the worker key is the site's.
    return urllib.request.Request(url, headers={"User-Agent": f"SpeakStoneWorker/{__version__}", "Accept": accept})


def http_json(url, timeout=API_TIMEOUT):
    if not url_allowed(url):
        raise UpdateError("not a GitHub https link")
    try:
        with _OPENER.open(_request(url, "application/vnd.github+json"), timeout=timeout) as r:
            return json.loads(r.read(2_000_000).decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code in (403, 429):
            raise UpdateError("GitHub is limiting requests; trying again later") from None
        raise UpdateError(f"GitHub answered HTTP {e.code}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise UpdateError(f"could not reach GitHub ({type(e).__name__})") from None


def http_download(url, dest, expected, timeout=DOWNLOAD_TIMEOUT):
    """Save `url` to `dest`, refusing anything past `expected` bytes."""
    if not url_allowed(url):
        raise UpdateError("download link is not on GitHub")
    got = 0
    try:
        with _OPENER.open(_request(url, "application/octet-stream"), timeout=timeout) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                got += len(chunk)
                if got > expected:
                    raise UpdateError("the download is bigger than GitHub said")
                f.write(chunk)
    except urllib.error.HTTPError as e:
        raise UpdateError(f"download failed (HTTP {e.code})") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise UpdateError(f"download failed ({type(e).__name__})") from None
    return got


def pick_release(name, data):
    """A GitHub 'latest release' answer -> {"version", "url", "size"}. Raises UpdateError."""
    if not isinstance(data, dict):
        raise UpdateError("the release answer was not understood")
    version = (data.get("tag_name") or "").strip().lstrip("v")
    if parse_version(version) is None:
        raise UpdateError("the release has no version number")
    zips = []
    for a in data.get("assets") or []:
        if not isinstance(a, dict):
            continue
        n = a.get("name") or ""
        if n.lower().endswith(".zip") and n.startswith(f"{name}-"):
            zips.append(a)
    if len(zips) != 1:
        raise UpdateError(f"release {version} has {'no' if not zips else 'more than one'} add-on zip")
    a = zips[0]
    url, size = a.get("browser_download_url") or "", a.get("size")
    if not url_allowed(url):
        raise UpdateError("the release link points somewhere other than GitHub")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_ZIP_BYTES:
        raise UpdateError("the release zip's size is missing or too big")
    rel = {"version": version, "url": url, "size": size}
    notes = (data.get("body") or "").strip() if isinstance(data.get("body"), str) else ""
    if notes:
        rel["notes"] = notes
    return rel


def latest_release(name, get=http_json):
    """-> release dict, or None when the add-on has no release on GitHub."""
    data = get(API.format(owner=OWNER, repo=name))
    return None if data is None else pick_release(name, data)


# --------------------------------------------------------------------------
# Checking and unpacking the zip
# --------------------------------------------------------------------------

def _bad_entry(name, folder):
    if not name or "\\" in name or "\x00" in name or name.startswith("/") or ":" in name:
        return True
    parts = name.split("/")
    if any(p in ("..", ".") for p in parts):
        return True
    return parts[0] != folder or (len(parts) == 1)


def check_zip(path, name, version):
    """Refuse a zip that is not exactly this add-on at this version. -> list of ZipInfo to unpack."""
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as e:
        raise UpdateError(f"the download is not a good zip ({type(e).__name__})") from None
    with z:
        infos = z.infolist()
        if not infos or len(infos) > MAX_ENTRIES:
            raise UpdateError("the zip is empty or holds too many files")
        total = 0
        for i in infos:
            if _bad_entry(i.filename, name):
                raise UpdateError(f"the zip holds a file outside {name}/ ({i.filename[:80]!r})")
            if stat.S_ISLNK(i.external_attr >> 16):
                raise UpdateError("the zip holds a link")
            total += i.file_size
        if total > MAX_UNPACKED_BYTES:
            raise UpdateError("the zip unpacks to far more than an add-on")
        toc = f"{name}/{name}.toc"
        try:
            got = toc_version(z.read(toc).decode("utf-8", errors="replace"))
        except KeyError:
            raise UpdateError(f"the zip has no {toc}") from None
        if not same_version(got, version):
            raise UpdateError(f"the zip's .toc says {got}, the release says {version}")
        try:
            bad = z.testzip()
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError) as e:
            raise UpdateError(f"the zip is damaged ({type(e).__name__})") from None
        if bad:
            raise UpdateError(f"the zip is damaged ({bad[:80]})")
        return infos


def unpack(path, infos, dest):
    """Write each entry under `dest` (which then holds `<name>/`), never anywhere else."""
    root = os.path.realpath(dest)
    with zipfile.ZipFile(path) as z:
        for i in infos:
            target = os.path.realpath(os.path.join(root, *i.filename.split("/")))
            if os.path.commonpath([root, target]) != root or target == root:
                raise UpdateError(f"the zip holds a file outside the add-on ({i.filename[:80]!r})")
            if i.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            left = i.file_size
            with z.open(i) as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    left -= len(chunk)
                    if left < 0:
                        raise UpdateError("a file in the zip is bigger than it says")
                    out.write(chunk)


# --------------------------------------------------------------------------
# Staging and the swap
# --------------------------------------------------------------------------

def _dev(p):
    try:
        return os.stat(p).st_dev
    except OSError:
        return None


def stage_root(install, game):
    """A folder on the same disk as the game's AddOns folder, outside Interface, for the download and the swap."""
    own = Path(install) / STAGE_NAME
    try:
        own.mkdir(parents=True, exist_ok=True)
    except OSError:
        own = None
    addons = game / "Interface" / "AddOns"
    if own is not None and _dev(own) is not None and _dev(own) == _dev(addons):
        return own
    return game / GAME_STAGE_NAME


def _rmtree(p):
    shutil.rmtree(p, ignore_errors=True)


def _stranded(job, name, target):
    """True when the player's add-on is only in this job's `old/` folder (moved out, never replaced or put back).
    Such a job folder must be kept: deleting it would delete the add-on."""
    return (job / "old" / name).is_dir() and not os.path.lexists(target)


def recover(install, games, log=lambda s: None):
    """Finish what a cut-short run left: put back an add-on folder that was moved out and never replaced, then clear
    the staging folders. A job whose add-on cannot be put back yet (the folder is locked) is kept for the next run."""
    roots = [Path(install) / STAGE_NAME] + [g / GAME_STAGE_NAME for g in games]
    for root in roots:
        try:
            jobs = [j for j in root.iterdir() if j.is_dir()] if root.is_dir() else []
        except OSError:
            continue
        for job in jobs:
            keep = False
            try:
                info = json.loads((job / JOB_NAME).read_text(encoding="utf-8"))
                target, name = Path(info["addons"]) / info["name"], info["name"]
                if NAME_RE.match(name) and _stranded(job, name, target):
                    try:
                        os.rename(job / "old" / name, target)
                        log(f"add-ons: put {name} back after an update was cut short")
                    except OSError as e:
                        keep = True
                        log(f"add-ons: could not put {name} back yet ({type(e).__name__}); trying again next run")
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if not keep:
                _rmtree(job)
        if root.name == GAME_STAGE_NAME:
            try:
                root.rmdir()
            except OSError:
                pass


def swap_in(new, target, old, still_safe, rename=os.rename):
    """Replace `target` with `new`; the old folder goes to `old` and is put back if anything fails."""
    if not still_safe():
        raise UpdateError("WoW was started; will update when it is closed")
    try:
        rename(target, old)
    except OSError as e:
        raise UpdateError(f"the add-on folder is in use ({type(e).__name__})") from None
    try:
        rename(new, target)
    except OSError as e:
        try:
            rename(old, target)
        except OSError:
            pass                                       # recover() puts it back on the next run
        raise UpdateError(f"could not move the new add-on in ({type(e).__name__})") from None
    _rmtree(old)


def update_one(install, game, name, folder, release, running=wow_running_in, download=http_download,
               log=lambda s: None):
    """Download, check and swap in one add-on. Raises UpdateError. -> the new version."""
    root = stage_root(install, game)
    job = root / f"{name}-{os.getpid()}-{int(time.time())}"
    job.mkdir(parents=True, exist_ok=False)
    try:
        (job / JOB_NAME).write_text(json.dumps({"addons": str(folder.parent), "name": name}), encoding="utf-8")
        need = release["size"] * 2 + 50_000_000
        try:
            if shutil.disk_usage(job).free < need:
                raise UpdateError("not enough free disk space")
        except OSError:
            pass
        zpath = job / f"{name}.zip"
        got = download(release["url"], zpath, release["size"])
        if got != release["size"] or zpath.stat().st_size != release["size"]:
            raise UpdateError("the download is not the size GitHub said")
        infos = check_zip(zpath, name, release["version"])
        unpack(zpath, infos, job / "new")
        zpath.unlink()
        (job / "old").mkdir()
        if dev_reason(folder):
            raise UpdateError("the folder became a linked or development copy")
        swap_in(job / "new" / name, folder, job / "old" / name, lambda: not running(game))
        return release["version"]
    finally:
        if _stranded(job, name, folder):
            # swap_in moved the add-on out and could neither move the new one in nor put the old one back. Its only
            # copy is in this job folder: keep the folder (and its job.json) so recover() puts it back next run.
            log(f"add-ons: {name} is kept in {job} until it can be put back")
        else:
            _rmtree(job)
        if root.name == GAME_STAGE_NAME:
            try:
                root.rmdir()
            except OSError:
                pass


# --------------------------------------------------------------------------
# One run over every game folder
# --------------------------------------------------------------------------

def run(install, games, latest=latest_release, update=update_one, running=wow_running_in, log=lambda s: None):
    """Update what can be updated. -> {"games": {game folder name: {...}}, "updated_base": bool, "errors": int}."""
    recover(install, games, log)
    cache, out, updated_base, errors = {}, {}, False, 0
    stop_asking = None
    for game in games:
        g = {"folder": str(game), "updated": [], "waiting": [], "skipped": [], "problems": [], "checked": 0}
        out[game.name] = g
        base_blocked = False
        for name, folder, version, reason in installed_addons(game):
            if reason:
                g["skipped"].append(f"{name} ({reason})")
                continue
            if parse_version(version) is None:
                g["skipped"].append(f"{name} (version not readable)")
                continue
            if stop_asking:
                g["problems"].append(f"{name}: {stop_asking}")
                continue
            if name not in cache:
                try:
                    cache[name] = latest(name)
                except UpdateError as e:
                    cache[name] = e
                    if "limiting" in str(e) or "could not reach" in str(e):
                        stop_asking = str(e)
            rel = cache[name]
            if isinstance(rel, UpdateError):
                g["problems"].append(f"{name}: {rel}")
                errors += 1
                if name in BASE_ADDONS:
                    base_blocked = True
                continue
            g["checked"] += 1
            if rel is None or not is_newer(rel["version"], version):
                continue
            if name not in BASE_ADDONS and base_blocked:
                g["waiting"].append(f"{name} {rel['version']} (after the base add-on)")
                continue
            if running(game):
                g["waiting"].append(f"{name} {rel['version']}")
                if name in BASE_ADDONS:
                    base_blocked = True
                continue
            log(f"add-ons: updating {game.name}/{name} {version} -> {rel['version']}")
            try:
                new = update(install, game, name, folder, rel, running=running, log=log)
            except UpdateError as e:
                g["problems"].append(f"{name}: {e}")
                errors += 1
                if name in BASE_ADDONS:
                    base_blocked = True
                log(f"add-ons: {game.name}/{name} not updated: {e}")
                continue
            except Exception as e:                                # never let one add-on take the run down
                g["problems"].append(f"{name}: {type(e).__name__}")
                errors += 1
                if name in BASE_ADDONS:
                    base_blocked = True
                log(f"add-ons: {game.name}/{name} not updated: {type(e).__name__}: {e}")
                continue
            g["updated"].append(f"{name} to {new}")
            snippet = format_release_notes(rel.get("notes") or "")
            if snippet:
                g.setdefault("notes", {})[name] = {"version": new, "text": snippet}
            if name in BASE_ADDONS:
                updated_base = True
            log(f"add-ons: updated {game.name}/{name} to {new}")
        if g["waiting"]:
            log(f"add-ons: {game.name}: waiting for WoW to close: {', '.join(g['waiting'])}")
    return {"games": out, "updated_base": updated_base, "errors": errors}


# --------------------------------------------------------------------------
# Catalog discovery, missing/new add-on detection, ignore list, fresh install
# --------------------------------------------------------------------------

def game_for_addon(name):
    """Which WoW game folder an add-on belongs to ('_retail_' or '_forever_'), or None."""
    if not name or not NAME_RE.match(name):
        return None
    if name.startswith("SpeakStone_Forever_"):
        return "_forever_"
    return "_retail_"


def friendly_name(name):
    """Plain-English label for an add-on folder name."""
    if name in FRIENDLY_NAMES:
        return FRIENDLY_NAMES[name]
    s = name
    for prefix in ("SpeakStone_Pack_", "SpeakStone_Forever_"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    s = s.replace("_", " ")
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    return s


def _sort_catalog_names(names):
    return sorted(set(names), key=lambda n: (n not in BASE_ADDONS, n))


def fetch_catalog(get=http_json):
    """Ask GitHub once for all public SpeakStone add-on repos under OWNER. -> {'_retail_': [...], '_forever_': [...]}."""
    data = get(REPOS_API.format(owner=OWNER))
    if not isinstance(data, list):
        raise UpdateError("could not read the add-on list from GitHub")
    cat = {g: [] for g in SUPPORTED_GAMES}
    for repo in data:
        if not isinstance(repo, dict):
            continue
        if repo.get("archived") or repo.get("disabled"):
            continue
        name = repo.get("name") or ""
        if not NAME_RE.match(name) or name in RETIRED_ADDONS:
            continue
        game = game_for_addon(name)
        if game in cat:
            cat[game].append(name)
    return {g: _sort_catalog_names(v) for g, v in cat.items()}


def catalog_or_fallback(get=http_json):
    """Live GitHub catalog, or the built-in KNOWN_ADDONS list if GitHub cannot be reached. -> (catalog, from_github)."""
    try:
        cat = fetch_catalog(get=get)
        if any(cat.values()):
            return cat, True
    except Exception:
        pass
    return {g: list(v) for g, v in KNOWN_ADDONS.items()}, False


def _get_setting(st, key, default=None):
    if st is None:
        return default
    try:
        return st[key]
    except KeyError:
        return default


def ignored_for(st, game_name):
    """Set of add-on names ignored for `game_name`."""
    raw = _get_setting(st, "ignored_addons", {}) or {}
    if not isinstance(raw, dict):
        return set()
    vals = raw.get(game_name) or []
    return {str(v) for v in vals if isinstance(v, str)}


def ignore_addons(st, game_name, names):
    """Mark one or more add-ons as ignored for `game_name` so they no longer alert."""
    raw = _get_setting(st, "ignored_addons", {}) or {}
    updated = {k: list(v) for k, v in raw.items() if isinstance(v, (list, tuple, set))}
    cur = set(updated.get(game_name) or [])
    cur.update(n for n in names if isinstance(n, str) and NAME_RE.match(n))
    updated[game_name] = sorted(cur)
    st["ignored_addons"] = updated
    return updated[game_name]


def unignore_addons(st, game_name, names):
    """Remove one or more add-ons from the ignore list for `game_name`."""
    raw = _get_setting(st, "ignored_addons", {}) or {}
    updated = {k: list(v) for k, v in raw.items() if isinstance(v, (list, tuple, set))}
    cur = set(updated.get(game_name) or [])
    cur.difference_update(names)
    if cur:
        updated[game_name] = sorted(cur)
    else:
        updated.pop(game_name, None)
    st["ignored_addons"] = updated
    return updated.get(game_name, [])


def format_bytes(n):
    """Human-readable byte size (e.g. '412 MB', '2.1 GB')."""
    n = max(0, int(n or 0))
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f} GB"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.0f} MB"
    if n >= 1_000:
        return f"{n / 1_000:.0f} KB"
    return f"{n} B"


def format_release_notes(body, max_lines=4, max_chars=300):
    """Short plain-text excerpt from a GitHub release body."""
    if not body or not isinstance(body, str):
        return ""
    lines = []
    for raw in body.splitlines():
        s = raw.strip()
        if not s or s.startswith("<!--"):
            continue
        s = re.sub(r"^#+\s*", "", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)   # markdown links -> label
        lines.append(s)
        if len(lines) >= max_lines:
            break
    out = "\n".join(lines).strip()
    if len(out) > max_chars:
        out = out[:max_chars - 3].rstrip() + "..."
    return out


def preset_addons(game_name, preset_key, catalog=None):
    """Return the ordered list of add-on names for a preset ('starter' or 'full') in `game_name`."""
    cat = list((catalog or {}).get(game_name) or KNOWN_ADDONS.get(game_name, ()))
    for key, _title, _desc, members in PRESETS.get(game_name, ()):
        if key == preset_key:
            if members is None:
                return _sort_catalog_names(cat)
            allowed = set(cat)
            return _sort_catalog_names([m for m in members if m in allowed] or list(members))
    return []


def folder_size(path):
    """Total bytes on disk under `path` (best effort, never follows symlinks)."""
    total = 0
    try:
        for root, _dirs, files in os.walk(path, followlinks=False):
            for fn in files:
                try:
                    total += os.lstat(os.path.join(root, fn)).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def detect_retired(game):
    """Return [(retired_name, (replacement_names...))] for retired SpeakStone packs present in `game` (ignoring dev copies)."""
    found = []
    addons_dir = game / "Interface" / "AddOns"
    for name, replacements in sorted(RETIRED_REPLACEMENTS.items()):
        folder = addons_dir / name
        if os.path.lexists(folder) and not dev_reason(folder) and folder.is_dir():
            found.append((name, tuple(replacements)))
    return found


def check_health(game):
    """Inspect installed SpeakStone add-ons in `game` for broken/incomplete installs (skipping dev folders).
    -> list of {"addon", "code", "message", "fix"}."""
    issues = []
    gname = game.name
    if gname not in SUPPORTED_GAMES:
        return issues
    rows = installed_addons(game)
    base_name = BASE_FOR_GAME[gname]
    base_ver = None
    max_pack_ver = None
    has_non_dev_pack = False
    for name, folder, version, reason in rows:
        if reason:
            continue                                       # never flag dev/git/linked folders
        if name == base_name:
            base_ver = version
        else:
            has_non_dev_pack = True
        toc = folder / f"{name}.toc"
        if not toc.is_file() or parse_version(version) is None:
            issues.append({
                "addon": name,
                "code": "missing_toc",
                "message": f"{friendly_name(name)}: missing or unreadable .toc file",
                "fix": "reinstall",
            })
            continue
        if name != base_name:
            if max_pack_ver is None or is_newer(version, max_pack_ver):
                max_pack_ver = version
            sounds = folder / "Sounds"
            has_audio = False
            try:
                if sounds.is_dir():
                    has_audio = any(
                        p.is_file() and p.suffix.lower() in (".ogg", ".wav", ".mp3")
                        for p in sounds.iterdir()
                    )
            except OSError:
                has_audio = False
            if not has_audio:
                issues.append({
                    "addon": name,
                    "code": "empty_sounds",
                    "message": f"{friendly_name(name)}: Sounds folder is missing or empty",
                    "fix": "reinstall",
                })
    all_names = {n for n, *_ in rows}
    if has_non_dev_pack and base_name not in all_names:
        issues.insert(0, {
            "addon": base_name,
            "code": "missing_base",
            "message": f"{friendly_name(base_name)} is missing (voice packs need it to play)",
            "fix": "install",
        })
    elif base_ver and max_pack_ver and is_newer(max_pack_ver, base_ver):
        # Packs >= 6.1.1 store split long lines that older base add-ons cannot play
        if parse_version(base_ver) and parse_version(base_ver) < (6, 1, 1) and parse_version(max_pack_ver) >= (6, 1, 1):
            msg = f"{friendly_name(base_name)} v{base_ver} is older than packs (v{max_pack_ver}) - long lines will not play"
        else:
            msg = f"{friendly_name(base_name)} v{base_ver} is older than installed packs (v{max_pack_ver})"
        issues.insert(0, {
            "addon": base_name,
            "code": "outdated_base",
            "message": msg,
            "fix": "update",
        })
    return issues


def detect_catalog_changes(games, catalog, prev_state=None, ignored=None):
    """Compare installed add-ons in each supported game folder against `catalog`.
    First time a game's catalog is seen: seeds `seen_catalog` so existing packs show as missing/available, not 'new'.
    Later runs: any newly published repo not yet installed or ignored is flagged in `new_addons`.
    -> {"games": {game_name: {"missing": [...], "new_addons": [...], "missing_base": bool, "available": [...],
                              "retired": [...]}},
        "seen_catalog": {game_name: [...]}}."""
    prev_state = prev_state or {}
    ignored = ignored or {}
    prev_seen_map = prev_state.get("seen_catalog") or {}
    prev_games = prev_state.get("games") or {}
    seen_catalog = {k: list(v) for k, v in prev_seen_map.items() if isinstance(v, list)}
    out = {}
    for game in games:
        gname = game.name
        if gname not in SUPPORTED_GAMES:
            continue
        inst = {name for name, *_ in installed_addons(game)}
        ign = set(ignored.get(gname) or [])
        avail = _sort_catalog_names(catalog.get(gname) or [])
        prev_seen = set(prev_seen_map.get(gname) or [])
        prev_new = set((prev_games.get(gname) or {}).get("new_addons") or [])
        if prev_seen:
            just_found = [n for n in avail if n not in prev_seen and n not in inst and n not in ign]
        else:
            just_found = []
        new_list = [n for n in avail if (n in prev_new or n in just_found) and n not in inst and n not in ign]
        missing_list = [n for n in avail if n not in inst and n not in ign and n not in new_list]
        base = BASE_FOR_GAME[gname]
        missing_base = (base not in inst) and (base not in ign)
        retired_list = [name for name, _rep in detect_retired(game)]
        seen_catalog[gname] = sorted(prev_seen | set(avail))
        out[gname] = {
            "missing": missing_list,
            "new_addons": new_list,
            "missing_base": missing_base,
            "available": avail,
            "retired": retired_list,
        }
    return {"games": out, "seen_catalog": seen_catalog}


def addon_alerts(install, st=None, state=None):
    """Read saved catalog state + settings (no network) and return active missing/new/retired add-on alerts.
    -> {"missing_base": [(gname, base)], "missing": {gname: [...]}, "new": {gname: [...]},
        "retired": {gname: [...]}, "summary": str, "fingerprint": str}."""
    from . import wowtext
    state = load_state(install) if state is None else state
    detect_missing = bool(_get_setting(st, "detect_missing_addons", True))
    detect_new = bool(_get_setting(st, "detect_new_addons", True))
    missing_base, missing, new_map, retired_map = [], {}, {}, {}
    games = state.get("games") or {}
    for gname in sorted(games):
        if gname not in SUPPORTED_GAMES:
            continue
        g = games[gname] or {}
        ign = ignored_for(st, gname)
        if detect_new:
            n_list = [n for n in (g.get("new_addons") or []) if n not in ign]
            if n_list:
                new_map[gname] = n_list
        if detect_missing:
            m_list = [n for n in (g.get("missing") or []) if n not in ign]
            if m_list:
                missing[gname] = m_list
            base = BASE_FOR_GAME[gname]
            if g.get("missing_base") and base not in ign:
                missing_base.append((gname, base))
        if detect_missing or detect_new:
            r_list = [n for n in (g.get("retired") or []) if n not in ign]
            if r_list:
                retired_map[gname] = r_list
    parts = []
    if missing_base:
        gnames = ", ".join(wowtext.GAME_NAMES.get(g, g) for g, _ in missing_base)
        parts.append(f"SpeakStone not installed in {gnames}")
    total_retired = sum(len(v) for v in retired_map.values())
    if total_retired:
        parts.append(f"{total_retired} retired pack{'s' if total_retired != 1 else ''} to replace")
    total_new = sum(len(v) for v in new_map.values())
    if total_new:
        parts.append(f"{total_new} new add-on{'s' if total_new != 1 else ''} available")
    elif not missing_base and not total_retired:
        total_missing = sum(len(v) for v in missing.values())
        if total_missing:
            parts.append(f"{total_missing} add-on{'s' if total_missing != 1 else ''} available to install")
    summary = "; ".join(parts)
    fp_data = {"b": missing_base, "m": missing, "n": new_map, "r": retired_map}
    fingerprint = json.dumps(fp_data, sort_keys=True) if parts else ""
    return {
        "missing_base": missing_base,
        "missing": missing,
        "new": new_map,
        "retired": retired_map,
        "summary": summary,
        "fingerprint": fingerprint,
    }


def preview_install(install, game, names, latest=latest_release, ensure_base=True):
    """Fetch release metadata and disk space before downloading anything.
    -> {"items": [{"name", "version", "size", "notes", "release"}], "problems": [...],
        "total_bytes": int, "needed_bytes": int, "free_bytes": int or None, "enough_space": bool}."""
    valid, seen = [], set()
    for n in names:
        if n not in seen and NAME_RE.match(n or ""):
            seen.add(n)
            valid.append(n)
    already = {n for n, *_ in installed_addons(game)}
    base = BASE_FOR_GAME.get(game.name)
    if ensure_base and base and base not in already and base not in seen and any(n != base for n in valid):
        valid.insert(0, base)
        seen.add(base)
    valid.sort(key=lambda n: (n not in BASE_ADDONS, n))
    items, problems = [], []
    for name in valid:
        if name in already:
            continue
        try:
            rel = latest(name)
        except UpdateError as e:
            problems.append(f"{name}: {e}")
            continue
        if rel is None:
            problems.append(f"{name}: no release on GitHub yet")
            continue
        items.append({
            "name": name,
            "version": rel["version"],
            "size": rel["size"],
            "notes": format_release_notes(rel.get("notes") or ""),
            "release": rel,
        })
    total_bytes = sum(i["size"] for i in items)
    largest = max((i["size"] for i in items), default=0)
    # Final unpacked audio is ~1x zip size + staging headroom for the largest single zip
    needed_bytes = total_bytes + largest + (50_000_000 if items else 0)
    free_bytes = None
    try:
        probe = game if game.exists() else Path(install)
        free_bytes = shutil.disk_usage(probe).free
    except OSError:
        pass
    enough_space = True if free_bytes is None else free_bytes >= needed_bytes
    return {
        "items": items,
        "problems": problems,
        "total_bytes": total_bytes,
        "needed_bytes": needed_bytes,
        "free_bytes": free_bytes,
        "enough_space": enough_space,
    }


def install_one(install, game, name, release, running=wow_running_in, download=http_download,
                log=lambda s: None):
    """Download, verify and move a brand-new add-on into Interface/AddOns/<name>. Raises UpdateError. -> version."""
    if not NAME_RE.match(name or ""):
        raise UpdateError(f"{name!r} is not a SpeakStone add-on")
    addons_dir = game / "Interface" / "AddOns"
    target = addons_dir / name
    if os.path.lexists(target):
        reason = dev_reason(target)
        if reason:
            raise UpdateError(f"{name} is {reason} and cannot be touched")
        raise UpdateError(f"{name} is already installed")
    if running(game):
        raise UpdateError("WoW is running; close it before installing add-ons")
    addons_dir.mkdir(parents=True, exist_ok=True)
    root = stage_root(install, game)
    job = root / f"install-{name}-{os.getpid()}-{int(time.time())}"
    job.mkdir(parents=True, exist_ok=False)
    try:
        (job / JOB_NAME).write_text(json.dumps({"addons": str(addons_dir), "name": name}), encoding="utf-8")
        need = release["size"] * 2 + 50_000_000
        try:
            if shutil.disk_usage(job).free < need:
                raise UpdateError("not enough free disk space")
        except OSError:
            pass
        zpath = job / f"{name}.zip"
        got = download(release["url"], zpath, release["size"])
        if got != release["size"] or zpath.stat().st_size != release["size"]:
            raise UpdateError("the download is not the size GitHub said")
        infos = check_zip(zpath, name, release["version"])
        unpack(zpath, infos, job / "new")
        zpath.unlink()
        if running(game):
            raise UpdateError("WoW was started; will install when it is closed")
        if os.path.lexists(target):
            raise UpdateError(f"{name} appeared while downloading")
        try:
            os.rename(job / "new" / name, target)
        except OSError as e:
            raise UpdateError(f"could not move the new add-on in ({type(e).__name__})") from None
        return release["version"]
    finally:
        _rmtree(job)
        if root.name == GAME_STAGE_NAME:
            try:
                root.rmdir()
            except OSError:
                pass


_RUN_LOCK = threading.Lock()
_HELD = threading.local()                                   # how deep this thread is inside exclusive()
LOCK_NAME = "addon_update.lock"


def _lock_file(install):
    """Hold a lock across processes (the service and a menu window may both run an update): an exclusive lock on the
    first byte of addon_update.lock. -> open file to keep, or None when another process holds it."""
    p = Path(install) / LOCK_NAME
    try:
        fh = open(p, "a+b")
    except OSError:
        return None
    try:
        fh.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        fh.close()
        return None


def _unlock_file(fh):
    try:
        fh.seek(0)
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass
    fh.close()


MENU_WAIT = 30                     # seconds a menu action waits for a running add-on check before giving up
LOCK_POLL = 0.25
WAITING = "add-ons: another add-on update is running; waiting for it to finish..."


def _acquire(install, wait, on_wait):
    """-> the lock file, held together with _RUN_LOCK, or None when another run still has it after `wait` seconds.
    `on_wait(WAITING)` is called once, when the first try finds it busy and there is time to wait."""
    deadline = time.monotonic() + wait
    told = False
    while True:
        if _RUN_LOCK.acquire(blocking=False):
            fh = _lock_file(install)
            if fh is not None:
                return fh
            _RUN_LOCK.release()
        if time.monotonic() >= deadline:
            return None
        if not told and on_wait:
            told = True
            try:
                on_wait(WAITING)
            except Exception:
                pass
        time.sleep(LOCK_POLL)


@contextmanager
def exclusive(install, wait=0, on_wait=None):
    """Hold the add-on lock (other threads of this process and other processes) for one piece of work.
    Yields True when held, False when another run still has it after `wait` seconds (0: one try, for the background
    run). Nested use in the same thread is allowed and never waits."""
    if getattr(_HELD, "depth", 0):
        _HELD.depth += 1
        try:
            yield True
        finally:
            _HELD.depth -= 1
        return
    fh = _acquire(install, wait, on_wait)
    if fh is None:
        yield False
        return
    _HELD.depth = 1
    try:
        yield True
    finally:
        _HELD.depth = 0
        _unlock_file(fh)
        _RUN_LOCK.release()


BUSY = "another add-on update is still running; try again in a minute"


def _locked(busy):
    """Run an add-on menu action under the add-on lock, waiting up to MENU_WAIT seconds for a running check (its `log`
    says so). When the check still has it, return `busy()` with BUSY as its problem instead of touching any folder or
    the state file."""
    def wrap(fn):
        @wraps(fn)
        def inner(install, *a, **kw):
            with exclusive(install, wait=MENU_WAIT, on_wait=kw.get("log")) as held:
                if not held:
                    out = busy()
                    out["problems"] = [BUSY]
                    return out
                return fn(install, *a, **kw)
        return inner
    return wrap


def _update_state_after_install(install, game_name, installed_names, notes_map=None):
    """Remove newly installed add-ons from saved missing/new lists and store any release notes."""
    if not installed_names and not notes_map:
        return
    try:
        st = load_state(install)
        games = st.setdefault("games", {})
        g = games.get(game_name)
        if not isinstance(g, dict):
            return
        done = set(installed_names or ())
        if "missing" in g:
            g["missing"] = [n for n in g["missing"] if n not in done]
        if "new_addons" in g:
            g["new_addons"] = [n for n in g["new_addons"] if n not in done]
        if BASE_FOR_GAME.get(game_name) in done:
            g["missing_base"] = False
        if notes_map:
            g.setdefault("notes", {}).update(notes_map)
        save_state(install, st)
    except OSError:
        pass


@_locked(lambda: {"installed": [], "waiting": [], "installed_base": False, "notes": {}})
def install_addons(install, game, names, latest=latest_release, installer=install_one,
                   running=wow_running_in, ensure_base=True, releases=None, log=lambda s: None):
    """Install one or more SpeakStone add-ons into `game` (base add-on first; packs wait if base fails).
    `releases`: optional {name: release_dict} already fetched by preview_install().
    -> {"installed": [...], "waiting": [...], "problems": [...], "installed_base": bool, "notes": {name: ...}}."""
    valid = []
    seen = set()
    for n in names:
        if n not in seen and NAME_RE.match(n or ""):
            seen.add(n)
            valid.append(n)
    already = {n for n, *_ in installed_addons(game)}
    base = BASE_FOR_GAME.get(game.name)
    if ensure_base and base and base not in already and base not in seen and any(n != base for n in valid):
        valid.insert(0, base)
        seen.add(base)
    valid.sort(key=lambda n: (n not in BASE_ADDONS, n))
    out = {"installed": [], "waiting": [], "problems": [], "installed_base": False, "notes": {}}
    installed_names = []
    base_blocked = False
    releases = releases or {}
    for name in valid:
        if name in already:
            continue
        if name not in BASE_ADDONS and base_blocked:
            out["waiting"].append(f"{name} (after the base add-on)")
            continue
        if running(game):
            out["waiting"].append(name)
            if name in BASE_ADDONS:
                base_blocked = True
            continue
        try:
            rel = releases[name] if name in releases else latest(name)
        except UpdateError as e:
            out["problems"].append(f"{name}: {e}")
            if name in BASE_ADDONS:
                base_blocked = True
            continue
        if rel is None:
            out["problems"].append(f"{name}: no release on GitHub yet")
            if name in BASE_ADDONS:
                base_blocked = True
            continue
        log(f"add-ons: installing {game.name}/{name} {rel['version']}")
        try:
            ver = installer(install, game, name, rel, running=running, log=log)
        except UpdateError as e:
            out["problems"].append(f"{name}: {e}")
            if name in BASE_ADDONS:
                base_blocked = True
            log(f"add-ons: {game.name}/{name} not installed: {e}")
            continue
        except Exception as e:
            out["problems"].append(f"{name}: {type(e).__name__}")
            if name in BASE_ADDONS:
                base_blocked = True
            log(f"add-ons: {game.name}/{name} not installed: {type(e).__name__}: {e}")
            continue
        out["installed"].append(f"{name} {ver}")
        installed_names.append(name)
        snippet = format_release_notes(rel.get("notes") or "")
        if snippet:
            out["notes"][name] = {"version": ver, "text": snippet}
        if name in BASE_ADDONS:
            out["installed_base"] = True
        log(f"add-ons: installed {game.name}/{name} {ver}")
    _update_state_after_install(install, game.name, installed_names, out["notes"])
    return out


def uninstall_one(game, name, running=wow_running_in):
    """Remove one SpeakStone add-on folder from `game` (never touches dev/git/linked folders, WoW must be closed).
    -> bytes freed. Raises UpdateError."""
    if not NAME_RE.match(name or ""):
        raise UpdateError(f"{name!r} is not a SpeakStone add-on")
    folder = game / "Interface" / "AddOns" / name
    if not os.path.lexists(folder):
        raise UpdateError(f"{name} is not installed")
    reason = dev_reason(folder)
    if reason:
        raise UpdateError(f"{name} is {reason} and cannot be removed")
    if running(game):
        raise UpdateError("WoW is running; close it before removing add-ons")
    freed = folder_size(folder)
    try:
        shutil.rmtree(folder)
    except OSError as e:
        raise UpdateError(f"could not remove {name} ({type(e).__name__})") from None
    return freed


@_locked(lambda: {"removed": [], "freed_bytes": 0})
def uninstall_addons(install, game, names, st=None, running=wow_running_in, auto_ignore=True, log=lambda s: None):
    """Uninstall one or more SpeakStone add-ons from `game`, optionally adding them to `ignored_addons` so they do
    not immediately re-alert as missing. -> {"removed": [...], "problems": [...], "freed_bytes": int}."""
    out = {"removed": [], "problems": [], "freed_bytes": 0}
    removed_names = []
    for name in names:
        try:
            freed = uninstall_one(game, name, running=running)
        except UpdateError as e:
            out["problems"].append(f"{name}: {e}")
            continue
        out["removed"].append(name)
        out["freed_bytes"] += freed
        removed_names.append(name)
        log(f"add-ons: removed {game.name}/{name} ({format_bytes(freed)} freed)")
    if removed_names and auto_ignore and st is not None:
        ignore_addons(st, game.name, removed_names)
    return out


@_locked(lambda: {"repaired": [], "waiting": []})
def repair_addons(install, game, issues, latest=latest_release, installer=install_one,
                  updater=update_one, running=wow_running_in, log=lambda s: None):
    """Repair health issues reported by `check_health(game)` while WoW is closed.
    -> {"repaired": [...], "waiting": [...], "problems": [...]}."""
    out = {"repaired": [], "waiting": [], "problems": []}
    if running(game):
        out["waiting"] = [i["addon"] for i in issues]
        return out
    seen = set()
    ordered = sorted(issues, key=lambda i: (i["addon"] not in BASE_ADDONS, i["addon"]))
    for issue in ordered:
        name = issue["addon"]
        if name in seen or not NAME_RE.match(name or ""):
            continue
        seen.add(name)
        folder = game / "Interface" / "AddOns" / name
        if os.path.lexists(folder) and dev_reason(folder):
            out["problems"].append(f"{name}: {dev_reason(folder)}")
            continue
        try:
            rel = latest(name)
        except UpdateError as e:
            out["problems"].append(f"{name}: {e}")
            continue
        if rel is None:
            out["problems"].append(f"{name}: no release on GitHub yet")
            continue
        try:
            if not os.path.lexists(folder):
                ver = installer(install, game, name, rel, running=running, log=log)
            else:
                ver = updater(install, game, name, folder, rel, running=running, log=log)
        except UpdateError as e:
            out["problems"].append(f"{name}: {e}")
            continue
        out["repaired"].append(f"{name} ({ver})")
        log(f"add-ons: repaired {game.name}/{name} ({ver})")
    _update_state_after_install(install, game.name, [r.split(" ")[0] for r in out["repaired"]])
    return out


@_locked(lambda: {"installed": [], "removed": [], "waiting": [], "freed_bytes": 0})
def replace_retired(install, game, retired_pairs=None, latest=latest_release, installer=install_one,
                    running=wow_running_in, log=lambda s: None):
    """For each retired pack in `game`: install any missing replacement packs first, then remove the retired folder.
    -> {"installed": [...], "removed": [...], "waiting": [...], "problems": [...], "freed_bytes": int}."""
    pairs = detect_retired(game) if retired_pairs is None else list(retired_pairs)
    out = {"installed": [], "removed": [], "waiting": [], "problems": [], "freed_bytes": 0}
    if not pairs:
        return out
    if running(game):
        out["waiting"] = [old for old, _rep in pairs]
        return out
    for old_name, replacements in pairs:
        inst_res = install_addons(install, game, list(replacements), latest=latest, installer=installer,
                                  running=running, ensure_base=True, log=log)
        out["installed"].extend(inst_res["installed"])
        out["waiting"].extend(inst_res["waiting"])
        out["problems"].extend(inst_res["problems"])
        if inst_res["problems"] or inst_res["waiting"]:
            continue                                       # keep the old pack until replacements succeeded
        try:
            freed = uninstall_one(game, old_name, running=running)
        except UpdateError as e:
            out["problems"].append(f"{old_name}: {e}")
            continue
        out["removed"].append(old_name)
        out["freed_bytes"] += freed
        log(f"add-ons: replaced retired {game.name}/{old_name} ({format_bytes(freed)} freed)")
    # Clear retired list in saved state for any removed pack
    if out["removed"]:
        try:
            st = load_state(install)
            g = (st.get("games") or {}).get(game.name)
            if isinstance(g, dict) and "retired" in g:
                gone = set(out["removed"])
                g["retired"] = [r for r in g["retired"] if r not in gone]
                save_state(install, st)
        except OSError:
            pass
    return out


# --------------------------------------------------------------------------
# State, the Settings lines and the background loop
# --------------------------------------------------------------------------

def _state_path(install):
    return Path(install) / STATE_NAME


def load_state(install):
    try:
        d = json.loads(_state_path(install).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(install, state):
    p = _state_path(install)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def due(state, now=None, every=CHECK_EVERY):
    now = time.time() if now is None else now
    last = state.get("last_check", 0) or 0
    wait = RETRY_AFTER_FAILURE if (state.get("errors") or state.get("waiting")) else every
    return now - last >= min(wait, every)


def status_lines(install, enabled=True):
    """The add-on update status for the Settings screen, one line per game folder."""
    if not enabled:
        return ["Add-on updates: off"]
    st = load_state(install)
    games = st.get("games") or {}
    if not st.get("last_check"):
        return ["Add-on updates: not checked yet (the background service looks every few hours)"]
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(st["last_check"]))
    lines = []
    for gname, g in sorted(games.items()):
        parts = []
        if g.get("updated"):
            parts.append("updated " + ", ".join(g["updated"]))
        if g.get("waiting"):
            parts.append("waiting for WoW to close: " + ", ".join(g["waiting"]))
        if g.get("problems"):
            parts.append("not updated: " + "; ".join(g["problems"][:3]) + (" ..." if len(g["problems"]) > 3 else ""))
        if not parts:
            parts.append("up to date" if g.get("checked") or not g.get("skipped") else "nothing to update")
        if g.get("skipped"):
            parts.append("left alone: " + ", ".join(g["skipped"]))
        lines.append(f"Add-ons ({gname}): " + "; ".join(parts))
    if not lines:
        lines.append("Add-on updates: no SpeakStone add-on found")
    lines.append(f"Add-ons last checked: {when}")
    return lines


def check_and_update(install, wow_folder="", roots=None, log=lambda s: None,
                     update_installed=True, check_catalog=False, catalog_get=http_json, ignored=None, **kw):
    """One full run, saved to the state file. -> the run's result, or None when another run is in progress."""
    with exclusive(install) as held:
        if not held:
            return None
        return _check_and_update(install, wow_folder, roots, log, update_installed, check_catalog, catalog_get,
                                 ignored, **kw)


def _check_and_update(install, wow_folder, roots, log, update_installed, check_catalog, catalog_get, ignored, **kw):
    from . import wowtext
    games = wowtext.find_games(roots if roots is not None else wowtext.candidate_roots(wow_folder or None))
    prev = load_state(install)
    if update_installed:
        res = run(install, games, log=log, **kw)
    else:
        res = {"games": {g.name: {"folder": str(g), "updated": [], "waiting": [], "skipped": [],
                                  "problems": [], "checked": 0} for g in games},
               "updated_base": False, "errors": 0}
    state = {
        "last_check": time.time(),
        "errors": res["errors"],
        "waiting": sum(len(g["waiting"]) for g in res["games"].values()),
        "games": res["games"],
    }
    if prev.get("seen_catalog"):
        state["seen_catalog"] = prev["seen_catalog"]
    if prev.get("last_notified"):
        state["last_notified"] = prev["last_notified"]
    if check_catalog:
        cat, from_gh = catalog_or_fallback(get=catalog_get)
        det = detect_catalog_changes(games, cat, prev_state=prev, ignored=ignored)
        state["seen_catalog"] = det["seen_catalog"]
        state["catalog_live"] = from_gh
        for gname, info in det["games"].items():
            g = state["games"].setdefault(gname, {"folder": "", "updated": [], "waiting": [],
                                                  "skipped": [], "problems": [], "checked": 0})
            g.update(info)
    else:
        # Preserve any previously detected missing/new/retired info when running an update-only pass
        prev_games = prev.get("games") or {}
        for gname, g in state["games"].items():
            pg = prev_games.get(gname) or {}
            for k in ("missing", "new_addons", "missing_base", "available", "retired"):
                if k in pg:
                    g[k] = pg[k]
    # Preserve cached release notes across runs (merging any newly updated ones on top)
    prev_games = prev.get("games") or {}
    for gname, g in state["games"].items():
        prev_notes = (prev_games.get(gname) or {}).get("notes")
        if isinstance(prev_notes, dict) and prev_notes:
            merged_notes = dict(prev_notes)
            merged_notes.update(g.get("notes") or {})
            g["notes"] = merged_notes
    try:
        save_state(install, state)
    except OSError:
        pass
    return res


def scan_catalog(install, wow_folder="", roots=None, ignored=None, catalog_get=http_json, log=lambda s: None):
    """Fetch the catalog and record missing/new add-ons without downloading any updates. -> state dict or None."""
    res = check_and_update(install, wow_folder=wow_folder, roots=roots, log=log,
                           update_installed=False, check_catalog=True, catalog_get=catalog_get, ignored=ignored)
    return load_state(install) if res is not None else None


def maybe_update(install, settings, log=lambda s: None, now=None, runner=check_and_update, on_alert=None,
                 auto_installer=install_addons):
    """For the background loop: run when the setting is on and a look is due. -> True when a base add-on was replaced
    (its WorkerReceipt.lua is then the empty shipped one, so the WoW-text send should run straight after)."""
    upd_on = bool(_get_setting(settings, "update_addons", True))
    det_missing = bool(_get_setting(settings, "detect_missing_addons", True))
    det_new = bool(_get_setting(settings, "detect_new_addons", True))
    auto_new = bool(_get_setting(settings, "auto_install_new_addons", False))
    want_catalog = det_missing or det_new or auto_new
    if runner is not check_and_update:
        if not upd_on or not due(load_state(install), now):
            return False
        res = runner(install, settings["wow_folder"], log=log)
        if res is None:
            return False
        n = sum(len(g["updated"]) for g in res["games"].values())
        log(f"add-ons: checked, {n} updated" + (f", {res['errors']} problems" if res["errors"] else ""))
        return bool(res["updated_base"])
    if not (upd_on or want_catalog) or not due(load_state(install), now):
        return False
    with exclusive(install) as held:               # the run, the auto-install and the alert save all write state
        if not held:
            return False
        return _maybe_update(install, settings, log, runner, on_alert, auto_installer,
                             upd_on, det_missing, det_new, auto_new, want_catalog)


def _maybe_update(install, settings, log, runner, on_alert, auto_installer,
                  upd_on, det_missing, det_new, auto_new, want_catalog):
    res = runner(install, settings["wow_folder"], log=log,
                 update_installed=upd_on, check_catalog=want_catalog,
                 ignored=_get_setting(settings, "ignored_addons", {}))
    if res is None:
        return False
    n = sum(len(g["updated"]) for g in res["games"].values())
    if upd_on:
        log(f"add-ons: checked, {n} updated" + (f", {res['errors']} problems" if res["errors"] else ""))
    if auto_new:
        st_cur = load_state(install)
        auto_done = []
        for gname, g in (st_cur.get("games") or {}).items():
            if gname not in SUPPORTED_GAMES or g.get("missing_base"):
                continue                                   # only auto-install into games where SpeakStone is installed
            ign = ignored_for(settings, gname)
            to_get = [x for x in (g.get("new_addons") or []) if x not in ign]
            folder = g.get("folder")
            if to_get and folder:
                ires = auto_installer(install, Path(folder), to_get, ensure_base=False, log=log)
                auto_done.extend(ires.get("installed") or [])
        if auto_done:
            msg = f"Auto-installed {len(auto_done)} new add-on{'s' if len(auto_done) != 1 else ''}: " + ", ".join(auto_done[:3])
            log(f"add-ons: {msg}")
            if on_alert:
                try:
                    on_alert(msg)
                except Exception:
                    pass
    if det_missing or det_new:
        alerts = addon_alerts(install, settings)
        if alerts["summary"]:
            st = load_state(install)
            if alerts["fingerprint"] != st.get("last_notified"):
                st["last_notified"] = alerts["fingerprint"]
                try:
                    save_state(install, st)
                except OSError:
                    pass
                log(f"add-ons: {alerts['summary']}")
                if on_alert:
                    try:
                        on_alert(alerts["summary"])
                    except Exception:
                        pass
    return bool(res["updated_base"])
