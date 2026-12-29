#!/usr/bin/env python3
"""Playlist Organizer for Mac: Exportify CSVs + your song files -> playlist folders."""
import csv
import ctypes
import filecmp
import io
import json
import os
import plistlib
import re
import secrets
import shlex
import shutil
import string
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.parse
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AUDIO = {".mp3", ".m4a", ".flac", ".wav", ".aif", ".aiff", ".aac", ".ogg", ".opus"}
DESKTOP = os.path.expanduser("~/Desktop")
DEFAULT_HOME = os.path.join(DESKTOP, "My Playlists")
POINTER_FILE = os.path.expanduser("~/.playlist_organizer_config.json")

CHOOSE_CSV = '''set out to ""
repeat with f in (choose file with prompt "Pick your Exportify CSV files (or the zip from Export All)" of type {"csv", "zip"} with multiple selections allowed)
set out to out & POSIX path of f & linefeed
end repeat
return out'''
CHOOSE_MUSIC = 'return POSIX path of (choose folder with prompt "Pick the folder that holds your song files")'
CHOOSE_OUTPUT = 'return POSIX path of (choose folder with prompt "Pick where to store your My Playlists output folder (or select an existing one)")'

# Extras that differ between Spotify titles and file names
NOISE = re.compile(
    r"[\(\[](?:feat|ft|with|official|lyrics?|audio)\b[^\)\]]*[\)\]]"
    r"|[\(\[][^\)\]]*remaster[^\)\]]*[\)\]]"
    r"|\s-\s[^-]*remaster.*$"
    r"|\b(?:feat|ft)\.\s.*?(?=\s-\s|$)",
    re.I,
)


def ask(script, *args):
    """Show a native Mac dialog."""
    r = subprocess.run(
        ["osascript", "-e", "on run argv\nactivate\n" + script + "\nend run", *args],
        capture_output=True,
        text=True,
    )
    if r.returncode:
        sys.exit("Cancelled." if "-128" in r.stderr else r.stderr)
    return r.stdout.rstrip("\n")


def ask_yes_no(prompt):
    script = (
        f'display dialog {json.dumps(prompt)} '
        'buttons {"Keep Here", "Move Contents"} default button "Move Contents"'
    )
    r = subprocess.run(["osascript", "-e", "activate\n" + script], capture_output=True, text=True)
    return r.returncode == 0 and "Move Contents" in r.stdout


def norm(s):
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("&", " and ").replace("'", "").replace("\u2019", "")
    return " ".join(re.sub(r"[\W_]+", " ", s).split())


def clean(s):
    return NOISE.sub("", s).strip()


def describe(path, root):
    """Read a song's tags (via Spotlight), falling back to its file name."""
    try:
        out = subprocess.run(["mdls", "-plist", "-", path], capture_output=True, timeout=20).stdout
        meta = plistlib.loads(out)
    except Exception:
        meta = {}
    stem = os.path.splitext(os.path.basename(path))[0].replace("_", " ")
    no_number = re.sub(r"^\s*(?:\d{1,2}-\d{1,2}|\d{1,3})(?:\s*[.\-)]\s*|\s+)", "", stem)
    title = meta.get("kMDItemTitle")
    names = set()
    for text in ([title] if title else [stem, no_number]):
        parts = clean(text).split(" - ")
        names |= {
            norm(" ".join(parts[i:j]))
            for i in range(len(parts))
            for j in range(i + 1, len(parts) + 1)
        }
    names.discard("")
    who = " ".join(meta.get("kMDItemAuthors") or []) + " " + os.path.relpath(path, root)
    return {
        "path": path,
        "names": names,
        "who": f" {norm(who)} ",
        "secs": meta.get("kMDItemDurationSeconds") or 0,
    }


def find(title, artists, secs, by_name):
    """Return (match, possible_match_path). A match needs the title AND an artist."""
    hits = by_name.get(norm(clean(title)), [])
    wanted = {norm(a) for a in re.split(r"[;,]", artists)} | {norm(artists)}
    wanted.discard("")

    def gap(song):
        return abs(secs - song["secs"]) if secs and song["secs"] else 0

    good = [s for s in hits if gap(s) <= 15 and any(f" {a} " in s["who"] for a in wanted)]
    if good:
        return min(good, key=gap), ""
    return None, hits[0]["path"] if hits else ""


def read_playlists(paths):
    for p in paths:
        if p.lower().endswith(".zip"):
            with zipfile.ZipFile(p) as z:
                for n in z.namelist():
                    if n.lower().endswith(".csv") and not n.startswith("__MACOSX"):
                        yield n, z.read(n).decode("utf-8-sig", "replace")
        else:
            with open(p, encoding="utf-8-sig", errors="replace", newline="") as f:
                yield p, f.read()


def column(row, *starts):
    return next((v or "" for k, v in row.items() if k and k.lower().startswith(starts)), "")


def safe(name):
    name = re.sub(r"[/:\\\x00-\x1f]", "-", name).strip().lstrip(".")
    return name.encode()[:200].decode(errors="ignore") or "Untitled"


clonefile = getattr(ctypes.CDLL(None), "clonefile", None)  # macOS instant APFS copy
online, apple_last = False, 0


def copy(src, dst):
    part = dst + ".part"  # never leave a half-copied song behind
    if os.path.lexists(part):
        os.remove(part)
    if not (clonefile and clonefile(os.fsencode(src), os.fsencode(part), 0) == 0):
        shutil.copy2(src, part)
    os.replace(part, dst)


def describe_cached(item, known, fresh):
    """Read a song's tags only if the file is new or has changed."""
    path, root = item
    st = os.stat(path)
    stamp = [st.st_mtime_ns, st.st_size, root]
    hit = known.get(path)
    if not hit or hit[0] != stamp:
        song = describe(path, root)
        song["names"] = list(song["names"])
        hit = [stamp, song]
    if hit[1]["secs"]:  # no duration means the Mac hasn't indexed it yet: read again next time
        fresh[path] = hit
    return hit[1]


def load_pointer():
    try:
        with open(POINTER_FILE) as f:
            data = json.load(f)
            output = data.get("output")
            if isinstance(output, str) and output.strip():
                return os.path.abspath(os.path.expanduser(output))
    except (OSError, ValueError):
        pass
    return DEFAULT_HOME


def save_pointer(output):
    os.makedirs(os.path.dirname(POINTER_FILE), exist_ok=True)
    with open(POINTER_FILE, "w") as f:
        json.dump({"output": os.path.abspath(output)}, f, indent=2)


def paths(home=None):
    home = os.path.abspath(home or load_pointer())
    app = os.path.join(home, ".app")
    support = os.path.expanduser("~/Library/Application Support/Playlist Organizer")
    return {
        "home": home,
        "app": app,
        "lists": os.path.join(app, "lists"),
        "lib": os.path.join(support, "lib"),
        "settings": os.path.join(app, "settings.json"),
        "urlfile": os.path.join(support, "url.txt"),
        "log": os.path.join(support, "log.txt"),
        "organizer": os.path.join(support, "organizer.py"),
        "drop": os.path.join(home, "Add New Songs"),
        "covers": os.path.join(home, "Covers"),
        "missing": os.path.join(home, "Missing"),
    }


not_found = set()


def fetch(url):
    return subprocess.run(["curl", "-sfL", "--max-time", "20", url], capture_output=True).stdout


def get_json(url):
    try:
        return json.loads(fetch(url))
    except ValueError:
        return {}


def same(a, b):
    return norm(clean(a)) == norm(clean(b))


def apple(first, album, title):
    for entity, want, field in (("album", album, "collectionName"), ("song", title, "trackName")):
        if not want:
            continue
        global apple_last, online
        time.sleep(max(0, 3 - (time.time() - apple_last)))  # about 20 searches a minute
        apple_last = time.time()
        q = urllib.parse.urlencode({"term": f"{first} {want}", "entity": entity, "limit": 10})
        reply = get_json("https://itunes.apple.com/search?" + q)
        if "results" not in reply:
            online = False
        for r in reply.get("results", []):
            name = re.sub(r" - (?:Single|EP)$", "", r.get(field, ""))
            if norm(first) in norm(r.get("artistName", "")) and same(name, want):
                return r.get("artworkUrl100", "").replace("100x100", "600x600")
    return ""


def deezer(first, title, album):
    """Return (image link, True if it is from the wanted album)."""
    global online
    q = urllib.parse.urlencode({"q": f'artist:"{first}" track:"{title}"'})
    reply = get_json("https://api.deezer.com/search?" + q)
    online = "data" in reply
    other = ""
    for r in reply.get("data", []):
        if norm(first) in norm(r["artist"]["name"]) and same(r["title"], title):
            url = r["album"].get("cover_xl") or ""
            if same(r["album"].get("title", ""), album):
                return url, True
            other = other or url
    return other, False


def cover_name(artists, title, album):
    return safe(f"{artists.split(',')[0].strip()} - {album or title}")


def cover(covers_dir, row, artists, title, album):
    """Saved or hand-added image first, then the CSV link, Apple, Deezer."""
    name = cover_name(artists, title, album)
    for ext in (".jpg", ".jpeg", ".png"):
        saved = os.path.join(covers_dir, name + ext)
        if os.path.exists(saved):
            with open(saved, "rb") as f:
                return f.read()
    memo, misses = os.path.join(covers_dir, ".not_found.json"), {}
    try:
        with open(memo) as f:
            misses = json.load(f)
    except (OSError, ValueError):
        pass
    if name in not_found or time.time() - misses.get(name, 0) < 7 * 86400:
        return None
    first = artists.split(",")[0].strip()
    STATE["message"] = "Finding cover art: " + name
    url, searched = column(row, "album image url"), False
    if not url:
        searched = True
        url, exact = deezer(first, title, album)
        if not exact:
            url = apple(first, album, title) or url
    data = fetch(url) if url else b""
    if not data.startswith((b"\xff\xd8", b"\x89PNG")):
        not_found.add(name)
        if searched and online and not url:
            misses[name] = time.time()
            with open(memo, "w") as f:
                json.dump(misses, f)
        return None
    ext = ".png" if data.startswith(b"\x89PNG") else ".jpg"
    with open(os.path.join(covers_dir, name + ext), "wb") as f:
        f.write(data)
    return data


def add_art(path, get_image):
    """Make sure a copy has cover art. Returns False if it still has none."""
    from mutagen.aiff import AIFF
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC
    from mutagen.mp3 import MP3
    from mutagen.mp4 import MP4, MP4Cover
    from mutagen.wave import WAVE

    ext = os.path.splitext(path)[1].lower()
    kinds = {".mp3": MP3, ".m4a": MP4, ".flac": FLAC, ".aif": AIFF, ".aiff": AIFF, ".wav": WAVE}
    if ext not in kinds:
        return False
    try:
        f = kinds[ext](path)
        if ext == ".flac":
            has = bool(f.pictures)
        elif ext == ".m4a":
            has = bool(f.tags and f.tags.get("covr"))
        else:
            has = bool(f.tags and f.tags.getall("APIC"))
        if has:
            return True
        data = get_image()
        if not data:
            return False
        png = data.startswith(b"\x89PNG")
        mime = "image/png" if png else "image/jpeg"
        if ext == ".flac":
            pic = Picture()
            pic.type, pic.mime, pic.data = 3, mime, data
            f.add_picture(pic)
        else:
            if f.tags is None:
                f.add_tags()
            if ext == ".m4a":
                kind = MP4Cover.FORMAT_PNG if png else MP4Cover.FORMAT_JPEG
                f.tags["covr"] = [MP4Cover(data, imageformat=kind)]
            else:
                f.tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
        if ext == ".mp3":
            f.save(v2_version=3)
        else:
            f.save()
        return True
    except Exception as e:
        print("  Couldn't add art to", os.path.basename(path), "-", e)
        return False


def ensure_lib(lib_dir):
    os.makedirs(lib_dir, exist_ok=True)
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    try:
        import mutagen  # noqa: F401
    except ImportError:
        print("Installing the cover art add-on (one time)...")
        if subprocess.run([sys.executable, "-m", "pip", "install", "--target", lib_dir, "mutagen"]).returncode:
            sys.exit("Couldn't install the cover art add-on. Check your internet and run again.")


def setup(p=None):
    p = p or paths()
    for d in (p["lists"], p["lib"], p["drop"], p["covers"], p["missing"]):
        os.makedirs(d, exist_ok=True)
    save_pointer(p["home"])
    ensure_lib(p["lib"])

    # Build a double-click app on the Desktop, so Terminal is only needed once
    me, target = os.path.abspath(__file__), p["organizer"]
    if me != target:
        shutil.copy2(me, target)
        log = shlex.quote(p["log"])
        cmd = " ".join(map(shlex.quote, [sys.executable, "-X", "utf8", target]))
        script = "do shell script " + json.dumps(f"{cmd} > {log} 2>&1 &", ensure_ascii=False)
        app = os.path.join(DESKTOP, "Playlist Organizer.app")
        if subprocess.run(["osacompile", "-o", app, "-e", script]).returncode:
            print("Couldn't create the app icon.")
        else:
            old = os.path.join(p["home"], "Update My Playlists.command")
            if os.path.exists(old):
                os.remove(old)


def title_case(source):
    return string.capwords(os.path.splitext(os.path.basename(source))[0].replace("_", " "))


def scan(root, skip_home=None):
    files = []
    skip_home = os.path.abspath(skip_home or load_pointer())
    for folder, dirs, names in os.walk(root):
        abs_folder = os.path.abspath(folder)
        dirs[:] = [
            d
            for d in dirs
            if not d.startswith(".")
            and os.path.abspath(os.path.join(abs_folder, d)) != skip_home
            and not (folder.rstrip("/") == DESKTOP and d.startswith("My Playlists"))
        ]
        files += [
            (os.path.join(folder, n), root)
            for n in names
            if not n.startswith(".") and os.path.splitext(n)[1].lower() in AUDIO
        ]
    return files


def nfc(s):
    return unicodedata.normalize("NFC", s)


STATE = {"busy": False, "message": "Ready", "done": 0, "total": 0}
TOKEN = secrets.token_urlsafe(16)
LOCK = threading.Lock()


def status(message, done=0, total=0):
    STATE.update(message=message, done=done, total=total)


def load_settings(p=None):
    p = p or paths()
    try:
        with open(p["settings"]) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(data, p=None):
    p = p or paths()
    os.makedirs(p["app"], exist_ok=True)
    with open(p["settings"], "w") as f:
        json.dump(data, f, indent=2)


def merge_move(src_dir, dst_dir):
    os.makedirs(dst_dir, exist_ok=True)
    for root, dirs, files in os.walk(src_dir, topdown=False):
        rel = os.path.relpath(root, src_dir)
        target_root = dst_dir if rel == "." else os.path.join(dst_dir, rel)
        os.makedirs(target_root, exist_ok=True)
        for name in files:
            src_file = os.path.join(root, name)
            dst_file = os.path.join(target_root, name)
            if os.path.exists(dst_file):
                if os.path.isfile(src_file) and os.path.isfile(dst_file) and filecmp.cmp(src_file, dst_file, shallow=False):
                    os.remove(src_file)
                else:
                    base, ext = os.path.splitext(dst_file)
                    n = 2
                    cand = f"{base} {n}{ext}"
                    while os.path.exists(cand):
                        n += 1
                        cand = f"{base} {n}{ext}"
                    shutil.move(src_file, cand)
            else:
                shutil.move(src_file, dst_file)
        if root != src_dir:
            try:
                os.rmdir(root)
            except OSError:
                pass


def choose_output():
    status("Pick your output folder in the window that opened (check behind the browser)")
    picked = os.path.abspath(ask(CHOOSE_OUTPUT))
    old_p = paths()
    old_home = old_p["home"]

    # If the user picked a parent folder instead of the My Playlists folder itself,
    # keep/create "My Playlists" inside it unless they already picked a My Playlists folder.
    base = os.path.basename(picked.rstrip("/"))
    new_home = picked if base == "My Playlists" or os.path.isdir(os.path.join(picked, ".app")) else os.path.join(picked, "My Playlists")
    new_home = os.path.abspath(new_home)

    if new_home == old_home:
        setup(paths(new_home))
        return f"Output folder is already {new_home}."

    if (new_home + os.sep).startswith(old_home + os.sep):
        return "Pick a folder outside your current output folder."
    old_settings = load_settings(old_p)
    moved = False
    if os.path.isdir(old_home) and os.listdir(old_home):
        if ask_yes_no(f"Move existing playlists, CSVs, and settings from:\n{old_home}\n\nto:\n{new_home}?"):
            merge_move(old_home, new_home)
            moved = True

    new_p = paths(new_home)
    setup(new_p)
    merged_settings = {**old_settings, **load_settings(new_p)}
    if merged_settings:
        save_settings(merged_settings, new_p)

    return f"{'Moved and switched' if moved else 'Switched'} output folder to {new_home}. Click Organize to refresh the playlists."


def add_playlists():
    p = paths()
    status("Pick your files in the window that opened (check behind the browser)")
    added = 0
    for source, text in read_playlists([x for x in ask(CHOOSE_CSV).split("\n") if x]):
        rows = list(csv.DictReader(io.StringIO(text, newline="")))
        if rows and column(rows[0], "track name"):
            name = safe(title_case(source))
            if name in ("Missing", "Covers", "Add New Songs"):
                name += " (playlist)"
            with open(os.path.join(p["lists"], name + ".csv"), "w", encoding="utf-8", newline="") as f:
                f.write(text)
            added += 1
    return f"Added {added} playlist(s)." if added else "No Exportify playlists found in those files."


def combine():
    p = paths()
    status("Pick the CSVs to combine in the window that opened (check behind the browser)")
    headers, songs, seen = [], [], set()
    for source, text in read_playlists([x for x in ask(CHOOSE_CSV).split("\n") if x]):
        reader = csv.DictReader(io.StringIO(text, newline=""))
        rows = list(reader)
        if not rows or not column(rows[0], "track name"):
            continue
        headers += [h for h in reader.fieldnames if h not in headers]
        for row in rows:
            key = column(row, "track uri", "spotify id") or (
                norm(column(row, "track name")),
                norm(column(row, "artist name")),
            )
            if key not in seen:
                seen.add(key)
                songs.append(row)
    if not songs:
        return "No Exportify playlists found in those files."
    path, n = os.path.join(p["home"], "All Songs.csv"), 2
    while os.path.exists(path):
        path, n = os.path.join(p["home"], f"All Songs {n}.csv"), n + 1
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=headers, extrasaction="ignore")
        w.writeheader()
        w.writerows(songs)
    subprocess.run(["open", "-R", path])
    return f"Saved {len(songs)} songs to {os.path.basename(path)} (repeats removed)."


def choose_music():
    p = paths()
    status("Pick your music folder in the window that opened (check behind the browser)")
    music = ask(CHOOSE_MUSIC)
    settings = load_settings(p)
    settings["music"] = music
    save_settings(settings, p)
    return "Music folder saved."


def build():
    p = paths()
    setup(p)
    music = load_settings(p).get("music")
    if not any(n.endswith(".csv") for n in os.listdir(p["lists"])):
        return "Add a playlist first (button 1)."
    if not music or not os.path.isdir(music):
        return "Choose your music folder first (button 2)."
    status("Looking through your music folder...")
    by_name = {}
    files = scan(music, skip_home=p["home"]) + scan(p["drop"], skip_home=p["home"])
    cache_file, known, fresh = os.path.join(p["app"], "tags.json"), {}, {}
    try:
        with open(cache_file) as f:
            known = json.load(f)
    except (OSError, ValueError):
        pass
    files = [x for x in files if os.path.exists(x[0])]
    with ThreadPoolExecutor(8) as pool:
        for done, song in enumerate(pool.map(lambda x: describe_cached(x, known, fresh), files), 1):
            status(f"Reading song files: {done} of {len(files)}", done, len(files))
            for n in song["names"]:
                by_name.setdefault(n, []).append(song)

    with open(cache_file, "w") as f:
        json.dump(fresh, f)

    report = [["Playlist", "Position", "Title", "Artist", "Status"]]
    no_art = []
    total = have = 0
    tagged = {}  # one finished copy (with cover art) per song, shared with later playlists
    for filename in sorted(os.listdir(p["lists"])):
        if not filename.endswith(".csv"):
            continue
        name = filename[:-4]
        with open(os.path.join(p["lists"], filename), encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        folder = os.path.join(p["home"], name)
        os.makedirs(folder, exist_ok=True)
        existing, numbered, placed = {}, {}, {}
        for n in sorted(os.listdir(folder)):
            stem, ext = os.path.splitext(n)
            if ext.lower() in AUDIO:
                existing.setdefault(nfc(stem), []).append(os.path.join(folder, n))
                m = re.match(r"\d{2,} - (.+)", stem)  # made by the earlier, numbered version
                if m:
                    numbered.setdefault(nfc(m[1]), []).append(os.path.join(folder, n))
        m3u, missing = ["#EXTM3U"], []
        for i, row in enumerate(rows, 1):
            total += 1
            status(f"{name}: song {i} of {len(rows)}", i, len(rows))
            title = column(row, "track name")
            artists = column(row, "artist name").replace(";", ", ")
            album = column(row, "album name")
            try:
                secs = float(column(row, "duration", "track duration")) / 1000
            except ValueError:
                secs = 0
            label = safe(f"{artists} - {title}")
            key = nfc(label)
            if key in placed:  # listed twice in the playlist: one file is enough
                have += 1
                m3u.append(placed[key])
                report.append([name, i, title, artists, "Added"])
                continue
            old = existing.get(key, []) + numbered.get(key, [])
            song, maybe = find(title, artists, secs, by_name)
            source = song["path"] if song else key  # what counts as the same song
            master = tagged.get(source)
            if old:  # already organized: just drop any number from the name
                path = old[0]
                target = os.path.join(folder, label + os.path.splitext(path)[1].lower())
                if path != target and not os.path.exists(target):
                    os.rename(path, target)
                    path = target
                for extra in old[1:]:  # remove only exact duplicate copies
                    if (
                        os.path.exists(extra)
                        and not os.path.samefile(extra, path)
                        and filecmp.cmp(extra, path, shallow=False)
                    ):
                        os.remove(extra)
            elif song:
                path = os.path.join(folder, label + os.path.splitext(song["path"])[1].lower())
                copy(master or song["path"], path)  # a clone of the finished copy if there is one
            else:
                missing.append({**row, "Possible match": maybe})
                report.append([name, i, title, artists, "Missing"])
                continue
            have += 1
            placed[key] = path
            m3u.append(path)
            report.append([name, i, title, artists, "Added"])
            if not add_art(path, lambda: cover(p["covers"], row, artists, title, album)):
                no_art.append([name, artists, title, cover_name(artists, title, album) + ".jpg"])
            elif master is None:
                tagged[source] = path
            elif (old and os.stat(master).st_mtime_ns != os.stat(path).st_mtime_ns  # clones share a timestamp
                    and filecmp.cmp(master, path, shallow=False)):
                copy(master, path)  # identical separate copy from before: share the space instead

        with open(os.path.join(folder, name + ".m3u8"), "w", encoding="utf-8") as f:
            f.write("\n".join(m3u) + "\n")
        gap = os.path.join(p["missing"], name + ".csv")
        if missing:
            with open(gap, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(missing[0]), extrasaction="ignore")
                w.writeheader()
                w.writerows(missing)
        elif os.path.exists(gap):
            os.remove(gap)

    art_list = os.path.join(p["missing"], "_Cover art needed.csv")
    if no_art:
        with open(art_list, "w", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerows([["Playlist", "Artist", "Title", "Save image in Covers as"]] + no_art)
    elif os.path.exists(art_list):
        os.remove(art_list)
    with open(os.path.join(p["home"], "Summary.csv"), "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows(report)

    return f"Done! {have} of {total} songs organized. {total - have} missing, {len(no_art)} without cover art."


PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Playlist Organizer</title>
<style>:root{color-scheme:light dark}body{font:16px -apple-system,sans-serif;max-width:620px;margin:40px auto;padding:0 20px}
button{font:inherit;padding:10px 14px;margin:4px 4px 4px 0;border-radius:8px;border:1px solid #8886;cursor:pointer}
#go{background:#137a39;color:#fff}button:disabled{opacity:.4}progress{width:100%;height:14px}small{opacity:.75;word-break:break-word}</style>
<h1>Playlist Organizer</h1>
<p><button class="job" onclick="post('add')">1. Add playlists</button><button class="job" onclick="post('music')">2. Choose music folder</button><button class="job" id="go" onclick="post('organize')">3. Organize</button></p>
<p id="msg">Connecting...</p><progress id="bar" value="0"></progress>
<p><small id="info"></small></p>
<p><button class="job" onclick="post('output')">Choose output folder</button><button class="job" onclick="post('combine')">Combine CSVs into one</button></p>
<p><button onclick="post('home')">Open Output Folder</button><button onclick="post('missing')">Open Missing</button><button onclick="post('drop')">Open Add New Songs</button><button class="job" onclick="post('quit')">Quit</button></p>
<script>
const post=a=>fetch('/'+a,{method:'POST',headers:{'X-Token':'__TOKEN__'}});
async function poll(){
 try{const s=await(await fetch('/status')).json();
  msg.textContent=s.message;bar.max=s.total||1;
  if(s.busy&&!s.total)bar.removeAttribute('value');else bar.value=s.done;
  info.textContent='Output: '+(s.output||'')+' | Music folder: '+(s.music||'not chosen')+' | Playlists: '+(s.playlists.join(', ')||'none yet');
  document.querySelectorAll('.job').forEach(b=>b.disabled=s.busy);
 }catch(e){msg.textContent='The app is closed. Double-click Playlist Organizer to reopen it.'}
 setTimeout(poll,600)}
poll()
</script>"""

JOBS = {
    "add": add_playlists,
    "music": choose_music,
    "output": choose_output,
    "organize": build,
    "combine": combine,
}


def run_job(job):
    try:
        status(job(), 1, 1)
    except SystemExit as e:  # a cancelled or failed Mac dialog
        status(str(e))
    except Exception as e:
        traceback.print_exc()
        status(f"Something went wrong: {e}")
    finally:
        STATE["busy"] = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def local(self):
        return self.headers.get("Host") == f"127.0.0.1:{self.server.server_port}"

    def send(self, body, kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.local():
            return self.send_error(403)
        if self.path == "/":
            self.send(PAGE.replace("__TOKEN__", TOKEN).encode(), "text/html")
        elif self.path == "/status":
            p = paths()
            lists = sorted(n[:-4] for n in os.listdir(p["lists"]) if n.endswith(".csv")) if os.path.isdir(p["lists"]) else []
            self.send(
                json.dumps(
                    dict(STATE, output=p["home"], music=load_settings(p).get("music"), playlists=lists)
                ).encode()
            )
        else:
            self.send_error(404)

    def do_POST(self):
        if not self.local() or self.headers.get("X-Token") != TOKEN:
            return self.send_error(403)
        action = self.path.strip("/")
        p = paths()
        folder_map = {"home": p["home"], "missing": p["missing"], "drop": p["drop"]}
        with LOCK:
            if action in JOBS and not STATE["busy"]:
                STATE.update(busy=True, message="Starting...", done=0, total=0)
                threading.Thread(target=run_job, args=(JOBS[action],), daemon=True).start()
            elif action in folder_map:
                subprocess.run(["open", folder_map[action]])
            elif action == "quit" and not STATE["busy"]:
                threading.Thread(target=self.server.shutdown).start()
        self.send(b"{}")


def main():
    p = paths()
    urlfile = p["urlfile"]
    installed = os.path.abspath(__file__) == os.path.abspath(p["organizer"])
    if installed and os.path.exists(urlfile):  # already running: just show the window
        with open(urlfile) as f:
            running = f.read().strip()
        if running and b"playlists" in fetch(running + "status"):
            webbrowser.open(running)
            return
    setup(p)
    p = paths()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    url = f"http://127.0.0.1:{server.server_port}/"
    print("Playlist Organizer is running at", url, "- keep this window open.")
    with open(p["urlfile"], "w") as f:
        f.write(url)
    webbrowser.open(url)
    server.serve_forever()
    print("Closed. You can close this window.")


if __name__ == "__main__":
    main()
