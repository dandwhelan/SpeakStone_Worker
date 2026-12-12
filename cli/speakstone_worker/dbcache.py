"""Send the NPC dialogue lines the game itself has cached on this PC: BroadcastText rows from DBCache.bin.

Owner 2026-12-11: most retail gossip is not in the shipped game data. The live client holds only ~11k BroadcastText
rows; the rest are streamed from the server as the player meets them and written to
`<game>/Cache/ADB/<locale>/DBCache.bin`, alongside the hotfixes Blizzard pushes at login. That file therefore carries
every line this PC has been sent, with its text id, both the male and female wording, in the client's own locale, with
no clicking through gossip by anybody. It does not say who says a line or where: that link still comes from the add-on.

What it reads and sends:
- Only rows of BroadcastText (table hash 35137211) whose status is "valid" and carry data. Every other table in the
  file (items, spells, keys) stays on the PC, and nothing about the account or character is in the file to send.
- Each row's id, push id and raw bytes. The site decodes them, because the row layout changes with game builds and the
  site can be fixed in one place when it does.
- Retail (`_retail_`) and WoW Forever (`_forever_`, 1.2.38): the same file format, and Forever's cache holds Forever
  lines nobody has captured (91 rows on the owner's PC, 2026-12-11). Each is sent as its own flavour, because Forever
  reuses retail's text ids for its own wordings. Test realms are not the live game; Classic flavours are not read.

The file format (DBCD's HTFXReader, version 9): "XFTH", version, build, a 32-byte hash, then entries of
"XFTH", region, push id, unique id, table hash, record id, data size, status byte + 3 padding, data.
The game may be writing the file while it is read: parsing stops at the first entry that does not fit and keeps what
came before it.
"""
import base64
import hashlib
import json
import math
import struct
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__, sentlog
from .net import open_url

MAGIC = 0x48544658                   # "XFTH" read little-endian
BROADCAST_TEXT = 35137211            # 0x021826BB, the table hash DBCD special-cases for BroadcastText
STATUS_VALID = 1
# Each entry as (struct, names), magic first. Retail writes version 9; 7 and 8 are older clients' (DBCD's V7/V8).
ENTRIES = {
    9: (struct.Struct("<IiiiIiiB3x"), ("magic", "region", "push", "unique", "table", "record", "size", "status")),
    8: (struct.Struct("<IiiIiiB3x"), ("magic", "push", "unique", "table", "record", "size", "status")),
    7: (struct.Struct("<IiIiiB3x"), ("magic", "push", "table", "record", "size", "status")),
}
# game folder -> the site's name for the game. Forever's cache is ~15x retail's (other tables), still far under the cap.
FLAVOURS = {"_retail_": "retail", "_forever_": "forever"}
MAX_FILE_BYTES = 512 * 1024 * 1024   # far above any real cache; a bigger file is not the game's
MAX_ROW_BYTES = 16 * 1024            # a BroadcastText row is two short strings and ~46 bytes of numbers
BATCH_ROWS = 4000                    # ~1 MB of JSON, under the site's limit
STATE_NAME = "dbcache_sent.json"


class CacheError(ValueError):
    pass


def parse(raw):
    """-> (version, build, [row dict]) for every valid BroadcastText row in a DBCache.bin's bytes.
    Raises CacheError only when the header is not a hotfix cache's; a torn tail ends the list instead."""
    if len(raw) < 12:
        raise CacheError("too short to be a hotfix cache")
    magic, version, build = struct.unpack_from("<Iii", raw, 0)
    if magic != MAGIC:
        raise CacheError("not a hotfix cache")
    if version not in ENTRIES:
        raise CacheError(f"hotfix cache version {version} is not one this app reads")
    rows, walked = _walk(raw, *ENTRIES[version])
    # DBCD: some version-8 files are really version 7 (8 first shipped with no format change). Whichever layout walks
    # more of the file is the right one.
    if version == 8:
        rows7, walked7 = _walk(raw, *ENTRIES[7])
        if walked7 > walked:
            rows = rows7
    return version, build, rows


def _walk(raw, entry, names):
    """-> (BroadcastText rows, entries walked) reading every entry after the header with one layout."""
    pos, rows, walked, n = 12 + 32, [], 0, len(raw)
    while pos + entry.size <= n:
        f = dict(zip(names, entry.unpack_from(raw, pos)))
        if f["magic"] != MAGIC:
            break
        table, record, size, status = f["table"], f["record"], f["size"], f["status"]
        start = pos + entry.size
        if size < 0 or start + size > n:
            break
        if table == BROADCAST_TEXT and status == STATUS_VALID and 0 < size <= MAX_ROW_BYTES and record > 0:
            rows.append({"id": record, "push": f["push"], "data": raw[start:start + size]})
        pos = start + size
        walked += 1
    return rows, walked


def find_caches(games):
    """[(game folder, locale, [paths])] for every retail and Forever cache folder under the given game folders.
    The client writes a DBCache.bin<n>.tmp per session beside the main file and folds it in later (spoken-wow's
    reader found this), so the main file alone can miss the last session or two: every DBCache.bin* is read."""
    out = []
    for game in games:
        if game.name.lower() not in FLAVOURS:
            continue
        adb = game / "Cache" / "ADB"
        try:
            locales = sorted(p for p in adb.iterdir() if p.is_dir()) if adb.is_dir() else []
        except OSError:
            continue
        for loc in locales:
            if len(loc.name) != 4:
                continue
            try:
                # Not a link: one could point anywhere on the PC (same rule as the saved-variables reader).
                files = sorted(f for f in loc.iterdir()
                               if f.name.startswith("DBCache.bin") and f.is_file() and not f.is_symlink())
            except OSError:
                continue
            if files:
                out.append((game, loc.name, files))
    return out


def merge(parsed):
    """[(version, build, rows)] from one folder's files -> {build: [row]}, one copy of each id from the newest build
    that has it: the main file and its .tmp siblings overlap, and the newest build's wording is the live one."""
    newest = {}
    for _version, build, rows in parsed:
        for r in rows:
            seen = newest.get(r["id"])
            if seen is None or build >= seen[0]:
                newest[r["id"]] = (build, r)
    by_build = {}
    for build, r in newest.values():
        by_build.setdefault(build, []).append(r)
    return by_build


def read_cache(path):
    st = path.stat()
    if st.st_size > MAX_FILE_BYTES:
        raise CacheError("too big to be the game's cache")
    with open(path, "rb") as f:          # the game may hold it open; a plain read shares it on Windows
        raw = f.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise CacheError("too big to be the game's cache")
    return parse(raw)


def row_print(locale, row, flavour="retail"):
    """What 'already sent' means: this game, this locale, this id, these exact bytes. A changed line is sent again.
    Retail's prints carry no flavour, as before 1.2.38, so nothing already sent goes again."""
    game = b"" if flavour == "retail" else flavour.encode() + b"\0"
    return hashlib.sha1(game + locale.encode() + b"\0" + str(row["id"]).encode() + b"\0" + row["data"]).hexdigest()[:16]


def _state_path(install):
    return Path(install) / STATE_NAME


def load_sent(install):
    return sentlog.load(_state_path(install))


def save_sent(install, sent, prune=False):
    sentlog.save(_state_path(install), sent, prune=prune)


def count_of(counts, name):
    """A count from the site's answer as a whole number, 0 when missing or not a number. Never raises: the rows are
    already marked sent when it is read, so an odd figure must not stop the rest of the run."""
    v = counts.get(name) if isinstance(counts, dict) else None
    if isinstance(v, bool):
        return 0
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return 0
    return int(f) if math.isfinite(f) and f > 0 else 0


def post_rows(base, key, payload, opener=open_url, timeout=60):
    """-> (True, counts dict) or (False, sentence). Never includes the key."""
    req = urllib.request.Request(base.rstrip("/") + "/api/worker/dbcache", method="POST",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                          "Content-Type": "application/json",
                                          "User-Agent": f"speakstone-worker-cli/{__version__}"})
    try:
        with opener(req, timeout=timeout) as r:
            data = json.loads(r.read(100_000).decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):
            return False, "The site cannot take cached game text yet."
        return False, f"The site refused the cached game text (HTTP {e.code})."
    except Exception:
        return False, "Could not reach the site."
    # Only the site's own answer counts: rows marked sent are never offered again.
    if not isinstance(data, dict) or not isinstance(data.get("counts"), dict):
        return False, "The site did not confirm the cached game text."
    return True, data["counts"]


def collect_and_send(install, base, key, games, poster=post_rows, say=print, log=None):
    """Send every BroadcastText row in this PC's retail and Forever caches not sent before. -> summary dict."""
    summary = {"caches": 0, "rows": 0, "sent": 0, "new": 0, "errors": []}
    caches = find_caches(games)
    if not caches:
        return summary
    sent = load_sent(install)
    clean = True                                     # every cache read and walked: only then are old prints dropped
    for game, locale, paths in caches:
        where = f"{game.name} cache ({locale})"
        flavour = FLAVOURS[game.name.lower()]
        parsed = []
        for path in paths:
            try:
                parsed.append(read_cache(path))
            except (OSError, CacheError) as e:
                # A .tmp the game is writing may not parse yet; the next look will find it whole or folded in.
                if path.name == "DBCache.bin":
                    summary["errors"].append(f"{where}: could not read it ({e})")
                    clean = False
        if not parsed:
            continue
        summary["caches"] += 1
        version = max(v for v, _, _ in parsed)
        failed = False
        count = 0
        for build, rows in sorted(merge(parsed).items()):
            summary["rows"] += len(rows)
            todo = [(r, row_print(locale, r, flavour)) for r in rows]
            todo = [(r, fp) for r, fp in todo if fp not in sent]
            for i in range(0, len(todo), BATCH_ROWS):
                chunk = todo[i:i + BATCH_ROWS]
                payload = {"protocol": 1, "flavour": flavour, "locale": locale, "build": build,
                           "cacheVersion": version,
                           "rows": [{"id": r["id"], "push": r["push"], "data": base64.b64encode(r["data"]).decode()}
                                    for r, _ in chunk]}
                ok, res = poster(base, key, payload)
                if not ok:
                    summary["errors"].append(f"{where}: {res}")
                    say(f"{where}: {res}")
                    if log:
                        log(f"{where}: NOT SENT, cached lines kept for next time ({res})")
                    failed, clean = True, False
                    break
                sent.update(fp for _, fp in chunk)
                save_sent(install, sent)
                summary["sent"] += len(chunk)
                summary["new"] += count_of(res, "new")
                count += len(chunk)
            if failed:
                break
        if count:
            say(f"{where}: sent {count} cached game lines.")
            if log:
                log(f"{where}: sent {count} cached game lines")
    if clean:
        sent.prune()                                 # rows not seen in any cache for sentlog.KEEP_DAYS
    if sent.changed:                                 # new days seen or prints dropped: at most one write a day
        try:
            save_sent(install, sent)
        except OSError:
            pass
    return summary
