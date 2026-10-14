import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from urllib.parse import urlparse
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from itdb_writer import (
    embed_cover, get_device_info, get_ipod_db_info, get_track_count, read_cover,
    read_tags, reset_db, sync_tracks, write_tags,
)

# ── LOGGING ──

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("ipod-sync")

# ── CONFIG ──

MUSIC_PATH  = os.environ.get("MUSIC_PATH",  "/music")
IPOD_DEVICE = os.environ.get("IPOD_DEVICE", "/dev/ipod")
IPOD_MOUNT  = os.environ.get("IPOD_MOUNT",  "/mnt/ipod")
DB_PATH     = "/app/data/tracks.db"
# Fallback-Modell NUR falls SysInfoExtended nicht vom Gerät gelesen werden kann.
# Im Normalfall wird das Modell automatisch erkannt (ipod-read-sysinfo-extended).
IPOD_MODEL  = os.environ.get("IPOD_MODEL", "MA446")

SUPPORTED_EXTENSIONS  = {".mp3", ".flac", ".aac", ".m4a", ".ogg", ".wav"}
IPOD_MUSIC_EXTENSIONS = {".mp3", ".m4a", ".aac", ".flac", ".wav"}
SYNC_LOG_MAX          = 100

# Formate, die der iPod 5.5G NICHT nativ abspielt → müssen transkodiert werden.
# FLAC (verlustfrei) → ALAC (verlustfrei). OGG (verlustbehaftet) → AAC 256k
# (verlustbehaftet → verlustbehaftet, damit die Datei nicht unnötig aufgebläht wird).
# Wert: (ffmpeg-Codec, zusätzliche ffmpeg-Argumente).
TRANSCODE_CODECS = {".flac": ("alac", []), ".ogg": ("aac", ["-b:a", "256k"])}

# ── APP ──

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: DB initialisieren, alte Transcode-Temps aufräumen, NAS-Cache im Hintergrund
    _init_db()
    for tmp in Path("/tmp").glob("*.m4a"):
        try:
            tmp.unlink()
        except Exception:
            pass
    asyncio.create_task(asyncio.to_thread(refresh_nas_cache))
    yield


app = FastAPI(lifespan=lifespan)

# ── SYNC STATE ──

_sync_lock   = threading.Lock()
_cancel_event = threading.Event()   # gesetzt = laufender Sync soll sauber abbrechen
_sync_state: dict = {
    "running": False,
    "total":   0,
    "synced":  0,
    "failed":  0,
    "current": "",
    "phase":   "",
    "speed":   "",
    "eta":     "",
    "log":     [],
}


def _update_state(**kwargs) -> None:
    with _sync_lock:
        _sync_state.update(kwargs)


def _append_log(msg: str) -> None:
    log.info(msg)
    with _sync_lock:
        _sync_state["log"].append(msg)
        if len(_sync_state["log"]) > SYNC_LOG_MAX:
            _sync_state["log"] = _sync_state["log"][-SYNC_LOG_MAX:]


def _get_state() -> dict:
    with _sync_lock:
        return dict(_sync_state)


def _cancel_requested() -> bool:
    return _cancel_event.is_set()


# ── DATABASE ──

def _init_db() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with _db() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("""
            CREATE TABLE IF NOT EXISTS nas_tracks (
                path        TEXT PRIMARY KEY,
                name        TEXT,
                relative    TEXT,
                artist      TEXT,
                album       TEXT,
                genre       TEXT,
                tracklen    INTEGER,
                year        INTEGER,
                track_nr    INTEGER DEFAULT 0,
                mtime       REAL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS synced_tracks (
                title       TEXT,
                artist      TEXT,
                album       TEXT DEFAULT '',
                synced_at   TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (title, artist, album)
            )
        """)
        # Tag-Backup: vor dem ERSTEN Schreiben werden die Original-Tags einer Datei
        # als JSON gesichert, damit "Original wiederherstellen" möglich ist.
        # (Nur Text-Tags, kein Original-Cover.)
        con.execute("""
            CREATE TABLE IF NOT EXISTS tag_backups (
                path          TEXT PRIMARY KEY,
                original_json TEXT,
                backed_up_at  TEXT DEFAULT (datetime('now'))
            )
        """)
        # Für den selektiven Sync: vom Nutzer markierte Alben (Schlüssel: artist+album).
        con.execute("""
            CREATE TABLE IF NOT EXISTS album_selected (
                artist TEXT,
                album  TEXT,
                PRIMARY KEY (artist, album)
            )
        """)
        # Migration: track_nr-Spalte ergänzen (für Album-Track-Reihenfolge in der Detailansicht).
        # Bestandseinträge bekommen 0 bis zum nächsten Voll-Rescan ("Cache"-Button).
        nas_cols = {r["name"] for r in con.execute("PRAGMA table_info(nas_tracks)")}
        if "track_nr" not in nas_cols:
            log.info("Migriere nas_tracks → track_nr-Spalte")
            con.execute("ALTER TABLE nas_tracks ADD COLUMN track_nr INTEGER DEFAULT 0")

        # Migration: alte synced_tracks (PK title,artist) auf (title,artist,album) heben.
        cols = {r["name"] for r in con.execute("PRAGMA table_info(synced_tracks)")}
        if "album" not in cols:
            log.info("Migriere synced_tracks → Album-Schlüssel")
            # Reste einer evtl. abgebrochenen früheren Migration entfernen,
            # damit das RENAME nicht an einer bestehenden _old-Tabelle scheitert.
            con.execute("DROP TABLE IF EXISTS synced_tracks_old")
            con.execute("ALTER TABLE synced_tracks RENAME TO synced_tracks_old")
            con.execute("""
                CREATE TABLE synced_tracks (
                    title       TEXT,
                    artist      TEXT,
                    album       TEXT DEFAULT '',
                    synced_at   TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (title, artist, album)
                )
            """)
            con.execute(
                "INSERT OR IGNORE INTO synced_tracks (title, artist, album, synced_at) "
                "SELECT title, artist, '', synced_at FROM synced_tracks_old"
            )
            con.execute("DROP TABLE synced_tracks_old")


@contextmanager
def _db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    finally:
        con.close()


def refresh_nas_cache(full: bool = False) -> int:
    """full=True ignoriert die mtime und liest ALLE Dateien neu (z. B. nach
    geänderter Tag-Logik), damit alte Cache-Einträge neu aufgebaut werden."""
    with _db() as con:
        existing = {r["path"]: (r["mtime"], r["track_nr"])
                    for r in con.execute("SELECT path, mtime, track_nr FROM nas_tracks")}
        to_insert = []
        seen_paths: set = set()

        for f in Path(MUSIC_PATH).rglob("*"):
            if f.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            path  = str(f)
            mtime = f.stat().st_mtime
            seen_paths.add(path)
            prev = existing.get(path)
            # Überspringen nur, wenn die Datei unverändert ist UND schon eine Track-Nr.
            # im Cache steht. track_nr==0 → erneut lesen, damit alte Einträge (vor
            # Einführung der Spalte) nachträglich ihre Nummer bekommen (Backfill).
            if not full and prev and prev[0] == mtime and prev[1]:
                continue
            rel = str(f.relative_to(MUSIC_PATH))
            try:
                tags = read_tags(path, rel=rel)
            except Exception as e:
                log.warning("Tag-Fehler %s: %s", path, e)
                tags = {}
            to_insert.append((
                path,
                tags.get("title") or f.stem,
                rel,
                tags.get("artist",   ""),
                tags.get("album",    ""),
                tags.get("genre",    ""),
                tags.get("tracklen", 0),
                tags.get("year",     0),
                tags.get("track_nr", 0),
                mtime,
            ))

        deleted = set(existing.keys()) - seen_paths
        if deleted:
            con.executemany("DELETE FROM nas_tracks WHERE path = ?", [(p,) for p in deleted])
        if to_insert:
            con.executemany(
                "INSERT OR REPLACE INTO nas_tracks "
                "(path,name,relative,artist,album,genre,tracklen,year,track_nr,mtime) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                to_insert,
            )
        count = con.execute("SELECT COUNT(*) FROM nas_tracks").fetchone()[0]

    log.info("NAS-Cache: %d Tracks (%d neu, %d gelöscht)", count, len(to_insert), len(deleted))
    _set_cached_nas_count(count)
    # synced_tracks bereinigen: gelöschte NAS-Tracks entfernen
    if deleted:
        try:
            with _db() as con:
                placeholders = ",".join("?" * len(deleted))
                stale = con.execute(
                    f"SELECT name, artist, album FROM nas_tracks WHERE path IN ({placeholders})",
                    list(deleted)
                ).fetchall()
                if stale:
                    con.executemany(
                        "DELETE FROM synced_tracks WHERE title = ? AND artist = ? AND album = ?",
                        [(r["name"], r["artist"], r["album"] or "") for r in stale]
                    )
                    log.info("synced_tracks: %d veraltete Einträge entfernt", len(stale))
        except Exception as e:
            log.warning("synced_tracks Cleanup: %s", e)
    return count


def _get_nas_tracks() -> list:
    with _db() as con:
        rows = con.execute(
            "SELECT path,name,relative,artist,album,genre,tracklen,year,track_nr "
            "FROM nas_tracks ORDER BY artist,album,track_nr,name"
        ).fetchall()
    return [dict(r) for r in rows]


_cached_nas_tracks      = 0
_cached_nas_tracks_lock = threading.Lock()


def _get_cached_nas_count() -> int:
    with _cached_nas_tracks_lock:
        return _cached_nas_tracks


def _set_cached_nas_count(count: int) -> None:
    global _cached_nas_tracks
    with _cached_nas_tracks_lock:
        _cached_nas_tracks = count


def _count_nas_tracks() -> int:
    cached = _get_cached_nas_count()
    if cached > 0:
        return cached
    try:
        with _db() as con:
            count = con.execute("SELECT COUNT(*) FROM nas_tracks").fetchone()[0]
        _set_cached_nas_count(count)
        return count
    except Exception:
        return 0


def _get_synced_keys() -> set:
    try:
        with _db() as con:
            rows = con.execute("SELECT title, artist, album FROM synced_tracks").fetchall()
        return {
            ((r["title"] or "").lower(), (r["artist"] or "").lower(), (r["album"] or "").lower())
            for r in rows
        }
    except Exception:
        return set()


def _mark_synced(name: str, artist: str, album: str = "") -> None:
    try:
        with _db() as con:
            con.execute(
                "INSERT OR REPLACE INTO synced_tracks (title, artist, album) VALUES (?, ?, ?)",
                (name, artist, album),
            )
    except Exception as e:
        log.error("mark_synced fehlgeschlagen: %s", e)


def _clear_synced() -> None:
    try:
        with _db() as con:
            con.execute("DELETE FROM synced_tracks")
    except Exception as e:
        log.error("clear_synced fehlgeschlagen: %s", e)


# ── ALBUM-AUSWAHL (selektiver Sync) ──

def _get_selected_albums() -> set:
    """Menge der ausgewählten Alben als (artist_lower, album_lower)."""
    try:
        with _db() as con:
            rows = con.execute("SELECT artist, album FROM album_selected").fetchall()
        return {((r["artist"] or "").lower(), (r["album"] or "").lower()) for r in rows}
    except Exception:
        return set()


def _set_album_selected(artist: str, album: str, selected: bool) -> None:
    with _db() as con:
        if selected:
            con.execute("INSERT OR IGNORE INTO album_selected (artist, album) VALUES (?, ?)", (artist, album))
        else:
            con.execute("DELETE FROM album_selected WHERE artist = ? AND album = ?", (artist, album))


# ── METADATEN-EDITIEREN ──

def _safe_under_music(path: str):
    """Gibt den aufgelösten Pfad zurück, wenn er eine Datei UNTERHALB von MUSIC_PATH
    ist (Schutz gegen Path-Traversal / Schreiben an beliebige Stellen). Sonst None."""
    try:
        target = Path(path).resolve()
        base   = Path(MUSIC_PATH).resolve()
        if target.is_relative_to(base) and target.is_file():
            return target
    except Exception:
        pass
    return None


def _backup_tags(path: str) -> None:
    """Sichert die Original-Tags einer Datei EINMALIG (vor dem ersten Schreiben)."""
    with _db() as con:
        if con.execute("SELECT 1 FROM tag_backups WHERE path = ?", (path,)).fetchone():
            return
        try:
            tags = read_tags(path)
        except Exception:
            tags = {}
        keep = {k: tags.get(k) for k in
                ("title", "artist", "album", "albumartist", "genre",
                 "year", "track_nr", "tracks", "composer", "comment")}
        con.execute(
            "INSERT OR IGNORE INTO tag_backups (path, original_json) VALUES (?, ?)",
            (path, json.dumps(keep, ensure_ascii=False)),
        )


def _refresh_paths(paths: list) -> None:
    """Liest Tags der angegebenen Dateien neu und aktualisiert den nas_tracks-Cache,
    damit die UI Änderungen sofort sieht."""
    with _db() as con:
        for p in paths:
            fp = Path(p)
            if not fp.is_file():
                continue
            try:
                rel  = str(fp.relative_to(MUSIC_PATH))
                tags = read_tags(p, rel=rel)
            except Exception:
                continue
            con.execute(
                "UPDATE nas_tracks SET name=?,artist=?,album=?,genre=?,tracklen=?,"
                "year=?,track_nr=?,mtime=? WHERE path=?",
                (tags.get("title") or fp.stem, tags.get("artist", ""), tags.get("album", ""),
                 tags.get("genre", ""), tags.get("tracklen", 0), tags.get("year", 0),
                 tags.get("track_nr", 0), fp.stat().st_mtime, p),
            )


# ── IPOD MOUNT ──

def _find_ipod_device():
    """
    Findet das iPod-Blockgerät robust — auch OHNE /dev/ipod-Symlink:
      1. Bevorzugt /dev/ipod (udev-Regel), falls vorhanden.
      2. Sonst scannt /sys/block nach einem entfernbaren Apple-/iPod-Gerät (z. B. /dev/sde).
    Damit ist die App unabhängig von der udev-Regel, die NAS-Updates/Reboots gern zurücksetzen.
    Gibt einen Path (z. B. /dev/sde) zurück oder None.
    """
    dev = Path(IPOD_DEVICE)
    if dev.exists():
        return dev.resolve()
    try:
        for blk in sorted(Path("/sys/block").glob("sd*")):
            try:
                if (blk / "removable").read_text().strip() != "1":
                    continue
                vendor = (blk / "device" / "vendor").read_text(errors="replace").strip()
                model  = (blk / "device" / "model").read_text(errors="replace").strip()
            except Exception:
                continue
            if "Apple" in vendor or "iPod" in model:
                return Path("/dev") / blk.name
    except Exception as e:
        log.debug("_find_ipod_device: %s", e)
    return None


def _real_device() -> Path:
    """Echtes iPod-Blockgerät (z. B. /dev/sde) — über Symlink oder /sys-Scan."""
    dev = _find_ipod_device()
    return dev if dev else Path(IPOD_DEVICE).resolve()


def ipod_connected() -> bool:
    return _find_ipod_device() is not None


def is_mounted() -> bool:
    return subprocess.run(
        ["mountpoint", "-q", IPOD_MOUNT], capture_output=True
    ).returncode == 0


def _ipod_data_partition(real: Path) -> str:
    """
    Findet die Datenpartition des iPods — die GRÖSSTE Partition statt fix „Partition 2".
    HDD-iPods (Video/Classic) haben sde1 (Firmware) + sde2 (Daten); Flash-Nanos (6G/7G) haben
    nur sde1. Gibt es gar keine Partitionstabelle, wird die ganze Platte genommen.
    """
    dev_name = real.name
    parts = []
    try:
        for p in Path(f"/sys/block/{dev_name}").glob(f"{dev_name}*"):
            try:
                parts.append((int((p / "size").read_text().strip()), p.name))
            except Exception:
                continue
    except Exception as e:
        log.debug("_ipod_data_partition: %s", e)
    if parts:
        parts.sort()                       # größte Partition zuletzt
        return f"/dev/{parts[-1][1]}"
    return str(real)                       # keine Partitionen → ganze Platte


def _do_mount() -> bool:
    real      = _real_device()
    dev_name  = real.name
    data_part = _ipod_data_partition(real)
    # Eventuelle NAS-Automounts dieses Geräts lösen (egal welche Partition).
    for suffix in ["", "1", "2", "3"]:
        subprocess.run(["umount", "-l", f"/mnt/@usb/{dev_name}{suffix}"], capture_output=True)
    subprocess.run(["umount", "-l", IPOD_MOUNT], capture_output=True)
    os.makedirs(IPOD_MOUNT, exist_ok=True)
    result = subprocess.run(["mount", data_part, IPOD_MOUNT], capture_output=True)
    if result.returncode != 0:
        log.error("Mount fehlgeschlagen (%s): %s", data_part, result.stderr.decode())
    return result.returncode == 0


def ensure_mounted() -> bool:
    if is_mounted():
        return True
    return _do_mount()


def _ensure_sysinfo_extended() -> bool:
    """
    Liest Modell + Artwork-Formate direkt aus der iPod-Firmware (ipod-read-sysinfo-extended)
    und schreibt eine SysInfoExtended. libgpod bevorzugt diese Datei und erkennt damit JEDES
    iPod-Modell automatisch korrekt — kein hartes Modell, generisch für alle Geräte.
    Gibt True zurück, wenn die Datei anschließend vorhanden ist.
    """
    dev_dir     = Path(IPOD_MOUNT) / "iPod_Control" / "Device"
    sysinfo_ext = dev_dir / "SysInfoExtended"
    # Schon vom Gerät erzeugt? Dann nichts tun (gilt pro iPod, da auf dessen Dateisystem).
    if sysinfo_ext.exists() and sysinfo_ext.stat().st_size > 0:
        return True
    dev_dir.mkdir(parents=True, exist_ok=True)
    try:
        real = str(_real_device())   # z. B. /dev/sde
        res  = subprocess.run(
            ["ipod-read-sysinfo-extended", real, IPOD_MOUNT],
            capture_output=True, timeout=60,
        )
        if res.returncode == 0 and sysinfo_ext.exists() and sysinfo_ext.stat().st_size > 0:
            log.info("SysInfoExtended automatisch vom Gerät erzeugt (%s)", real)
            return True
        log.warning("ipod-read-sysinfo-extended ohne Erfolg (rc=%s): %s",
                    res.returncode, res.stderr.decode(errors="replace")[:200])
    except FileNotFoundError:
        log.warning("ipod-read-sysinfo-extended nicht installiert (Paket libgpod-common) "
                    "— Fallback auf IPOD_MODEL=%s", IPOD_MODEL)
    except Exception as e:
        log.warning("SysInfoExtended: %s", e)
    return False


def _device_unsupported() -> bool:
    """
    Touch-Nanos (6G/7G) und späte Modelle nutzen das Format iTunesCDB / iTunes Library.itlp —
    das kann libgpod NICHT schreiben (nur lesen). Solche Geräte erkennen, damit Sync/Reset
    NICHT die Musikdateien löschen und dann an der DB scheitern (kaputter Zustand).
    """
    itunes = Path(IPOD_MOUNT) / "iPod_Control" / "iTunes"
    return (itunes / "iTunesCDB").exists() or (itunes / "iTunes Library.itlp").exists()


def _ensure_music_dirs() -> None:
    music_dir = Path(IPOD_MOUNT) / "iPod_Control" / "Music"
    for i in range(50):
        (music_dir / f"F{str(i).zfill(2)}").mkdir(parents=True, exist_ok=True)
    # iTunes-Ordner sicherstellen (fehlt nach iTunes-Restore) — sonst error_no_itunes_dir
    (Path(IPOD_MOUNT) / "iPod_Control" / "iTunes").mkdir(parents=True, exist_ok=True)

    # Geräte-Erkennung: bevorzugt echtes SysInfoExtended direkt vom Gerät (generisch für JEDEN
    # iPod). Nur wenn das nicht klappt (Tool fehlt / Gerät liefert nichts), als Fallback eine
    # minimale SysInfo mit dem konfigurierbaren Modell schreiben.
    # Hinweis: "MA446" OHNE "x"-Präfix — mit "xMA446" matcht libgpod kein Modell → keine Cover.
    if not _ensure_sysinfo_extended():
        sysinfo = Path(IPOD_MOUNT) / "iPod_Control" / "Device" / "SysInfo"
        sysinfo.parent.mkdir(parents=True, exist_ok=True)
        content = sysinfo.read_text() if sysinfo.exists() else ""
        if f"ModelNumStr: {IPOD_MODEL}" not in content:
            sysinfo.write_text(f"ModelNumStr: {IPOD_MODEL}\n")


def _umount() -> None:
    # Gepufferte Writes (u. a. die frisch geschriebene iTunesDB) auf den Flash
    # zwingen, BEVOR ausgehängt wird — sonst droht beim Eject Datenverlust.
    os.sync()
    # Erst sauber aushängen; nur wenn das fehlschlägt (Device busy) lazy als Fallback.
    if subprocess.run(["umount", IPOD_MOUNT], capture_output=True).returncode != 0:
        subprocess.run(["umount", "-l", IPOD_MOUNT], capture_output=True)


def get_ipod_space() -> dict:
    try:
        stat  = os.statvfs(IPOD_MOUNT)
        total = stat.f_blocks * stat.f_frsize
        free  = stat.f_bfree  * stat.f_frsize
        used  = total - free
        return {
            "total_gb": round(total / 1e9, 1),
            "free_gb":  round(free  / 1e9, 1),
            "used_gb":  round(used  / 1e9, 1),
        }
    except Exception:
        return {"total_gb": 0, "free_gb": 0, "used_gb": 0}


# ── SYNC ──

def _transcode(src: Path):
    """Transkodiert ein vom iPod nicht abspielbares Format (FLAC/OGG) nach M4A
    (ALAC bzw. AAC) mit persistentem Cache. Gibt Pfad zurück oder None bei Fehler."""
    codec, extra = TRANSCODE_CODECS.get(src.suffix.lower(), ("alac", []))
    h          = hashlib.md5(str(src).encode()).hexdigest()[:8]
    cache_dir  = Path("/app/data/transcoded")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{h}_{src.stem[:40]}.m4a"

    # Der Schluessel ist nur der Dateipfad. Aendern sich Tags oder Cover der
    # Quelldatei, bliebe die alte Fassung sonst liegen und landete unveraendert
    # auf dem iPod -- deshalb zusaetzlich die Aenderungszeit vergleichen.
    # Bewusst nicht ueber den Schluessel geloest: das wuerde den gesamten
    # Bestand entwerten und einen kompletten Neudurchlauf erzwingen.
    if cached.exists() and cached.stat().st_size > 0:
        try:
            veraltet = cached.stat().st_mtime < src.stat().st_mtime
        except OSError:
            veraltet = False
        if not veraltet:
            log.info("Transcode-Cache hit: %s", src.name)
            return cached
        log.info("Transcode-Cache veraltet, wird neu erzeugt: %s", src.name)
        cached.unlink(missing_ok=True)

    result = subprocess.run(
        ["ffmpeg", "-i", str(src), "-map", "0:a", "-c:a", codec, *extra,
         str(cached), "-y", "-loglevel", "error"],
        capture_output=True,
        timeout=120,
    )
    if result.returncode != 0:
        log.warning("Transkodierung fehlgeschlagen (%s → %s): %s", src.suffix.lower(), codec, src.name)
        cached.unlink(missing_ok=True)
        return None
    return cached


def _build_sync_queue(nas_tracks: list, synced_keys: set, transcode_flac: bool = True,
                      selected_albums: set = None):
    """
    Baut Sync-Queue auf:
    - Überspringt bereits gesyngte Tracks (Key: title+artist+album)
    - selected_albums (optional): nur Tracks dieser Alben (artist_lower, album_lower) aufnehmen
      → selektiver Sync. None = alle Alben (Voll-Sync).
    - Transkodiert FLAC→ALAC und OGG→AAC (iPod 5.5G spielt beide nicht nativ)
    - transcode_flac=False: FLAC/OGG werden komplett übersprungen (kein Transkodieren).
    Gibt (to_sync, tmp_files) zurück. Transcode-Caches sind persistent → tmp_files leer.
    """
    to_sync:   list = []
    tmp_files: list = []
    transcode_exts = set(TRANSCODE_CODECS)  # {".flac", ".ogg"}

    pending = [
        t for t in nas_tracks
        if (
            (t.get("name", "").lower(), t.get("artist", "").lower(), t.get("album", "").lower())
            not in synced_keys
        )
    ]

    if selected_albums is not None:
        pending = [
            t for t in pending
            if (t.get("artist", "").lower(), t.get("album", "").lower()) in selected_albums
        ]

    tc_pending = [t for t in pending if Path(t["path"]).suffix.lower() in transcode_exts]
    if tc_pending and not transcode_flac:
        _append_log(f"{len(tc_pending)} FLAC/OGG-Tracks übersprungen (Transkodierung deaktiviert)")

    tc_total = len(tc_pending) if transcode_flac else 0
    tc_done  = 0
    if tc_total:
        _update_state(phase="transcoding")
        _append_log(f"{tc_total} FLAC/OGG-Tracks werden für den iPod transkodiert...")

    for track in pending:
        if _cancel_requested():
            _append_log("Abbruch — Transkodierung gestoppt.")
            break
        name   = track.get("name",   "")
        artist = track.get("artist", "")
        album  = track.get("album",  "")
        rel    = track.get("relative", "")
        src    = Path(track["path"])

        if src.suffix.lower() in transcode_exts:
            if not transcode_flac:
                continue  # FLAC/OGG abgewählt → überspringen
            tc_done += 1
            _update_state(current=f"{name} ({tc_done}/{tc_total})")
            transcoded = _transcode(src)
            if transcoded is None:
                _append_log(f"⚠️ Übersprungen (Transkodierung fehlgeschlagen): {name}")
                continue
            # "art": Originaldatei, da die transkodierte Kopie kein eingebettetes Cover hat
            to_sync.append({"path": str(transcoded), "name": name, "artist": artist, "album": album, "art": str(src), "rel": rel})
        else:
            to_sync.append({"path": str(src), "name": name, "artist": artist, "album": album, "art": str(src), "rel": rel})

    return to_sync, tmp_files


def _check_space(to_sync: list) -> bool:
    """Prüft ob genug Speicher auf dem iPod vorhanden ist."""
    total_size = sum(
        os.path.getsize(t["path"])
        for t in to_sync
        if os.path.exists(t["path"]) and os.path.getsize(t["path"]) > 0
    )
    space      = get_ipod_space()
    free_bytes = space.get("free_gb", 0) * 1e9
    needed_gb  = round(total_size / 1e9, 1)
    free_gb    = space.get("free_gb", 0)

    if total_size > free_bytes:
        _append_log(f"⚠️ Nicht genug Speicher: {needed_gb} GB benötigt, {free_gb} GB frei — Sync abgebrochen")
        return False

    _append_log(f"Speichercheck: {needed_gb} GB benötigt, {free_gb} GB frei ✓")
    return True


def run_sync(transcode_flac: bool = True, only_selected: bool = False) -> None:
    """Sync-Hauptfunktion — läuft in eigenem Thread, unabhängig vom Browser.
    only_selected=True: nur die vom Nutzer markierten Alben synchronisieren."""
    _update_state(running=True, total=0, synced=0, failed=0, current="", phase="mounting",
                  speed="", eta="", log=[])

    selected_albums = None
    if only_selected:
        selected_albums = _get_selected_albums()
        if not selected_albums:
            _append_log("Keine Alben ausgewählt — nichts zu synchronisieren.")
            _update_state(running=False, phase="done")
            return
        _append_log(f"Selektiver Sync: {len(selected_albums)} ausgewählte Alben.")

    _append_log("Cache wird aktualisiert...")
    refresh_nas_cache()

    _append_log("iPod wird gemountet...")
    if not ensure_mounted():
        _append_log("ERROR: Mount fehlgeschlagen")
        _update_state(running=False, phase="error")
        return

    if _device_unsupported():
        _append_log("⛔ Nicht unterstütztes Modell (Nano 6G/7G, iTunesCDB-Format) — libgpod kann dessen "
                    "Datenbank nicht schreiben. Sync abgebrochen. Dieses Gerät nur mit iTunes/Finder verwalten.")
        _update_state(running=False, phase="error")
        return

    _ensure_music_dirs()

    nas_tracks = _get_nas_tracks()
    _append_log(f"NAS: {len(nas_tracks)} Tracks")

    _append_log("Lese iPod-Tracks aus iTunesDB...")
    existing_count, ipod_keys = get_ipod_db_info(IPOD_MOUNT)
    _append_log(f"iPod: {existing_count} Tracks in iTunesDB")
    _set_cached_track_count(existing_count)

    # Source of Truth ist AUSSCHLIESSLICH die iTunesDB des angeschlossenen Geräts (ipod_keys).
    # Dadurch ist der Sync automatisch pro Gerät korrekt: ein anderer iPod (z. B. ein leerer
    # Nano) wird NICHT fälschlich als „schon synchronisiert" behandelt. Keine globale Merkliste
    # mehr — jedes Gerät kennt über seine eigene Datenbank, was drauf ist.
    synced_keys = ipod_keys

    to_sync, tmp_files = _build_sync_queue(nas_tracks, synced_keys, transcode_flac, selected_albums)

    if not to_sync:
        _append_log("iPod ist bereits aktuell.")
        _update_state(running=False, phase="done")
        return

    if not _check_space(to_sync):
        _update_state(running=False, phase="error")
        return

    total = len(to_sync)
    _append_log(f"{total} neue Tracks werden gesynct...")
    _update_state(phase="syncing", total=total, synced=0)

    synced_count = 0
    failed_count = 0
    sync_start   = time.time()

    def on_track(result: dict) -> None:
        nonlocal synced_count, failed_count
        synced_count += 1

        elapsed = time.time() - sync_start
        speed   = f"{synced_count / elapsed:.1f} Tracks/s" if elapsed > 2 else ""
        eta     = ""
        if elapsed > 2 and synced_count > 0:
            remaining = int((total - synced_count) / (synced_count / elapsed))
            eta = f"~{remaining // 60}:{str(remaining % 60).zfill(2)} verbleibend"

        if result["ok"]:
            _update_state(synced=synced_count, current=result["msg"], speed=speed, eta=eta)
            _append_log(f"[{synced_count}/{total}] OK: {result['msg']}")
        else:
            failed_count += 1
            _update_state(synced=synced_count, failed=failed_count, speed=speed, eta=eta)
            _append_log(f"[{synced_count}/{total}] ERROR: {result['msg']}")

    def on_write(cancelled: bool) -> None:
        # Direkt vor dem unteilbaren itdb_write — Schreibphase anzeigen.
        _update_state(phase="writing", current="")
        _append_log("Abbruch — schreibe Datenbank sicher…" if cancelled else "Schreibe iTunesDB...")

    results = sync_tracks(
        IPOD_MOUNT,
        [t["path"] for t in to_sync],
        on_track=on_track,
        art_paths={t["path"]: t["art"] for t in to_sync},
        rel_paths={t["path"]: t["rel"] for t in to_sync},
        should_cancel=_cancel_requested,
        on_write=on_write,
    )

    # Cover-Diagnose: zeigt, ob Thumbnails erzeugt wurden ("set"), libgpod sie nicht
    # erzeugen konnte ("failed" → meist gdk-pixbuf-Problem) oder kein Bild da war ("nocover").
    art_set    = sum(1 for r in results if r.get("art") == "set")
    art_failed = sum(1 for r in results if r.get("art") == "failed")
    art_none   = sum(1 for r in results if r.get("art") == "nocover")
    _append_log(f"Cover: {art_set} auf iPod geschrieben, {art_failed} fehlgeschlagen, {art_none} ohne Bild")
    if art_failed and not art_set:
        _append_log("⚠️ Kein einziges Cover konnte erzeugt werden — vermutlich fehlt libgpod der gdk-pixbuf-Support im Container.")

    for tmp in tmp_files:
        try:
            tmp.unlink(missing_ok=True)
        except Exception as e:
            log.warning("Temp-Datei konnte nicht gelöscht werden: %s", e)

    cancelled = any(r.get("cancelled") for r in results)
    ok_count  = synced_count - failed_count
    if cancelled:
        summary = f"Sync abgebrochen: {ok_count} Tracks geschrieben, Datenbank sicher gespeichert"
    else:
        summary = f"Sync abgeschlossen: {ok_count} Tracks geschrieben"
    if failed_count:
        summary += f", {failed_count} fehlgeschlagen"
    _append_log(summary + ".")
    _cancel_event.clear()
    _update_state(running=False, phase="done", synced=synced_count, failed=failed_count)


# ── TRACK-COUNT CACHE ──
# Vermeidet itdb_parse bei jedem /api/status Poll (alle 3s)

_cached_ipod_tracks      = 0
_cached_ipod_tracks_lock = threading.Lock()


def _get_cached_track_count() -> int:
    with _cached_ipod_tracks_lock:
        return _cached_ipod_tracks


def _set_cached_track_count(count: int) -> None:
    global _cached_ipod_tracks
    with _cached_ipod_tracks_lock:
        _cached_ipod_tracks = count


# ── API ──

@app.get("/api/status")
def api_status() -> dict:
    connected = ipod_connected()
    nas_count = _count_nas_tracks()
    if not connected:
        _set_cached_track_count(0)
        return {"connected": False, "nas_tracks": nas_count, "ipod_tracks": 0, "ipod_space": {}}
    try:
        ensure_mounted()
        ipod_tracks = _get_cached_track_count()
        if ipod_tracks == 0:
            ipod_tracks = get_track_count(IPOD_MOUNT)
            _set_cached_track_count(ipod_tracks)
        return {
            "connected":   True,
            "nas_tracks":  nas_count,
            "ipod_tracks": ipod_tracks,
            "ipod_space":  get_ipod_space(),
        }
    except Exception as e:
        log.error("api_status: %s", e)
        return {"connected": True, "error": str(e), "nas_tracks": nas_count,
                "ipod_tracks": 0, "ipod_space": {}}


@app.get("/api/nas/tracks")
def api_nas_tracks() -> list:
    return _get_nas_tracks()


class AlbumSel(BaseModel):
    artist:   str
    album:    str
    selected: bool


@app.post("/api/album/select")
def api_album_select(req: AlbumSel) -> dict:
    """Album für den selektiven Sync markieren/abwählen."""
    _set_album_selected(req.artist, req.album, req.selected)
    return {"ok": True}


@app.get("/api/albums/selected")
def api_albums_selected() -> list:
    """Liste der aktuell ausgewählten Alben (für die Häkchen im UI)."""
    with _db() as con:
        rows = con.execute("SELECT artist, album FROM album_selected").fetchall()
    return [{"artist": r["artist"], "album": r["album"]} for r in rows]


@app.post("/api/albums/select-clear")
def api_albums_select_clear() -> dict:
    """Gesamte Album-Auswahl leeren."""
    with _db() as con:
        con.execute("DELETE FROM album_selected")
    return {"ok": True}


@app.get("/api/ipod/keys")
def api_ipod_keys() -> list:
    """
    Composite-Keys (title␟artist␟album, alles lowercase) aller Tracks in der iTunesDB
    — für die ✓-Markierung "ist auf iPod" in der Musikliste.
    Achtung: itdb_parse ist teuer → NICHT im 3s-Status-Poll aufrufen, sondern nur
    beim Laden und nach einem Sync.
    """
    if not ipod_connected():
        return []
    try:
        ensure_mounted()
        _, keys = get_ipod_db_info(IPOD_MOUNT)
        return ["␟".join((t, a, al)) for (t, a, al) in keys]
    except Exception as e:
        log.error("api_ipod_keys: %s", e)
        return []


@app.get("/api/track/info")
def api_track_info(path: str) -> dict:
    """Vollständige Tags einer Datei (zum Vorbefüllen des Edit-Panels)."""
    target = _safe_under_music(path)
    if not target:
        return {}
    try:
        return read_tags(str(target), rel=str(target.relative_to(Path(MUSIC_PATH).resolve())))
    except Exception as e:
        log.error("api_track_info: %s", e)
        return {}


class TagWrite(BaseModel):
    paths:  list[str]
    fields: dict


class CoverSet(BaseModel):
    paths: list[str]
    data:  str            # Base64 (optional als data-URL)
    mime:  str = "image/jpeg"


class PathList(BaseModel):
    paths: list[str]


class TagWriteItem(BaseModel):
    path:   str
    fields: dict


class TagWriteMulti(BaseModel):
    items: list[TagWriteItem]


@app.post("/api/tags/write")
def api_tags_write(req: TagWrite) -> dict:
    """Schreibt Tag-Felder in eine oder mehrere Dateien (Song- bzw. album-weites Edit)."""
    paths = [str(t) for t in (_safe_under_music(p) for p in req.paths) if t]
    if not paths:
        return {"ok": False, "msg": "Keine gültigen Pfade"}
    written, errors = 0, []
    for p in paths:
        try:
            _backup_tags(p)
            write_tags(p, req.fields)
            written += 1
        except Exception as e:
            log.error("tags_write %s: %s", p, e)
            errors.append(f"{Path(p).name}: {e}")
    _refresh_paths(paths)
    return {"ok": written > 0, "written": written, "errors": errors}


@app.post("/api/cover/set")
def api_cover_set(req: CoverSet) -> dict:
    """Bettet ein Cover-Bild in eine oder mehrere Dateien ein (album-weit für alle Tracks)."""
    paths = [str(t) for t in (_safe_under_music(p) for p in req.paths) if t]
    if not paths:
        return {"ok": False, "msg": "Keine gültigen Pfade"}
    try:
        raw = base64.b64decode(req.data.split(",")[-1])
    except Exception:
        return {"ok": False, "msg": "Bilddaten ungültig"}
    if not raw:
        return {"ok": False, "msg": "Leeres Bild"}
    written, errors = 0, []
    for p in paths:
        try:
            embed_cover(p, raw, req.mime)
            written += 1
        except Exception as e:
            log.error("cover_set %s: %s", p, e)
            errors.append(f"{Path(p).name}: {e}")
    _refresh_paths(paths)   # Cache konsistent halten (Cover ändert mtime)
    return {"ok": written > 0, "written": written, "errors": errors}


# ── COVER ONLINE SUCHEN (iTunes + MusicBrainz/Cover Art Archive) ──

_HTTP_UA = "KINAS-iPod-Sync/2.0 ( ipod-sync )"


def _http_get(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _HTTP_UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _itunes_search(term: str, country: str, limit: int = 12) -> list:
    url = (f"https://itunes.apple.com/search?term={urllib.parse.quote(term)}"
           f"&entity=album&limit={limit}&country={country}")
    try:
        return json.loads(_http_get(url)).get("results", [])
    except Exception as e:
        log.warning("itunes: %s", e)
        return []


def _clean_album(album: str) -> str:
    """Entfernt nachgestellte Klammerzusätze wie ' (2017)', ' (Deluxe Edition)', ' [Remastered]'
    — die verhindern sonst exakte MusicBrainz-Treffer."""
    cleaned = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]\s*$", "", album or "").strip()
    return cleaned or album


def _itunes_covers(artist: str, album: str, country: str, term: str = None) -> list:
    if term:
        res = _itunes_search(term, country, 20)
    else:
        # 1. Kombiniert; 2. Fallback: nur Artist, dann nach Albumnamen filtern.
        res = _itunes_search(f"{artist} {album}".strip(), country) if (artist or album) else []
        if not res and artist:
            allr = _itunes_search(artist, country, 50)
            al   = album.lower().strip()
            res  = [r for r in allr if al and al in (r.get("collectionName", "").lower())] or allr
    out = []
    for r in res:
        art = r.get("artworkUrl100") or ""
        if art:
            out.append({"artist": r.get("artistName", ""), "album": r.get("collectionName", ""),
                        "thumb": art, "url": art.replace("100x100", "600x600"), "src": "iTunes"})
    return out


def _musicbrainz_covers(artist: str, album: str, term: str = None) -> list:
    """Sucht Release-Groups bei MusicBrainz und liefert Cover-Art-Archive-Bilder."""
    if term:
        q = urllib.parse.quote(term)
    else:
        if not (artist or album):
            return []
        # Gefelderte, präzise Suche (Interpret UND bereinigter Albumtitel ohne „(2017)" usw.).
        parts = []
        if artist:
            parts.append(f'artist:"{artist}"')
        if album:
            parts.append(f'releasegroup:"{_clean_album(album)}"')
        q = urllib.parse.quote(" AND ".join(parts))
    url = f"https://musicbrainz.org/ws/2/release-group/?query={q}&fmt=json&limit=8"
    out = []
    try:
        for rg in json.loads(_http_get(url)).get("release-groups", []):
            mbid = rg.get("id")
            if not mbid:
                continue
            ac     = rg.get("artist-credit") or []
            credit = ac[0].get("name", "") if ac else ""
            out.append({"artist": credit, "album": rg.get("title", ""),
                        "thumb": f"https://coverartarchive.org/release-group/{mbid}/front-250",
                        "url":   f"https://coverartarchive.org/release-group/{mbid}/front-500",
                        "src": "MusicBrainz"})
    except Exception as e:
        log.warning("musicbrainz: %s", e)
    return out


@app.get("/api/cover/search")
def api_cover_search(artist: str = "", album: str = "", term: str = "") -> list:
    """Cover-Kandidaten aus iTunes (Land via ITUNES_COUNTRY, Standard DE) UND
    MusicBrainz/Cover Art Archive — zusammengeführt. Mit `term` wird frei gesucht
    (manuelle Nachsuche), sonst gezielt nach Interpret+Album. Frontend blendet tote Bilder aus."""
    country = os.environ.get("ITUNES_COUNTRY", "DE")
    t = term.strip() or None
    out, seen = [], set()
    for c in _itunes_covers(artist, album, country, t) + _musicbrainz_covers(artist, album, t):
        key = (c["album"].lower(), c["thumb"])
        if c["thumb"] and key not in seen:
            seen.add(key)
            out.append(c)
    return out[:24]


class CoverFetch(BaseModel):
    paths: list[str]
    url:   str


@app.post("/api/cover/fetch-apply")
def api_cover_fetch_apply(req: CoverFetch) -> dict:
    """Lädt ein Cover von einer (Apple-)URL und bettet es in die Album-Tracks ein."""
    paths = [str(t) for t in (_safe_under_music(p) for p in req.paths) if t]
    if not paths:
        return {"ok": False, "msg": "Keine gültigen Pfade"}
    # SSRF-Schutz: nur bekannte Cover-Quellen zulassen (Apple/iTunes + Cover Art Archive).
    host = (urlparse(req.url).hostname or "").lower()
    allowed = ("mzstatic.com", "apple.com", "coverartarchive.org", "archive.org")
    if not (req.url.startswith("https://") and any(host == h or host.endswith("." + h) for h in allowed)):
        return {"ok": False, "msg": "URL nicht erlaubt"}
    try:
        raw = _http_get(req.url, timeout=20)
    except Exception as e:
        log.error("cover fetch: %s", e)
        return {"ok": False, "msg": f"Download fehlgeschlagen: {e}"}
    if not raw or len(raw) < 100:
        return {"ok": False, "msg": "Leeres Bild"}
    mime = "image/png" if raw[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    written, errors = 0, []
    for p in paths:
        try:
            embed_cover(p, raw, mime)
            written += 1
        except Exception as e:
            log.error("cover_apply %s: %s", p, e)
            errors.append(f"{Path(p).name}: {e}")
    _refresh_paths(paths)   # Cache konsistent halten (Cover ändert mtime)
    return {"ok": written > 0, "written": written, "errors": errors}


@app.post("/api/tags/write-multi")
def api_tags_write_multi(req: TagWriteMulti) -> dict:
    """Schreibt pro Track UNTERSCHIEDLICHE Felder (z. B. Feature-Normalisierung:
    je Track ein neuer Titel + Interpret)."""
    written, errors, done = 0, [], []
    for item in req.items:
        target = _safe_under_music(item.path)
        if not target:
            continue
        p = str(target)
        try:
            _backup_tags(p)
            write_tags(p, item.fields)
            written += 1
            done.append(p)
        except Exception as e:
            log.error("tags_write_multi %s: %s", p, e)
            errors.append(f"{Path(p).name}: {e}")
    _refresh_paths(done)
    return {"ok": written > 0, "written": written, "errors": errors}


@app.post("/api/tags/restore")
def api_tags_restore(req: PathList) -> dict:
    """Setzt die Tags der angegebenen Dateien auf den gesicherten Originalzustand zurück."""
    paths    = [str(t) for t in (_safe_under_music(p) for p in req.paths) if t]
    restored = 0
    with _db() as con:
        rows = {
            r["path"]: r["original_json"]
            for r in con.execute(
                f"SELECT path, original_json FROM tag_backups WHERE path IN "
                f"({','.join('?' * len(paths))})", paths
            )
        } if paths else {}
    for p in paths:
        if p not in rows:
            continue
        try:
            write_tags(p, json.loads(rows[p]))
            restored += 1
        except Exception as e:
            log.error("tags_restore %s: %s", p, e)
    _refresh_paths(paths)
    return {"ok": True, "restored": restored}


# -- COVER-ZWISCHENSPEICHER --
# read_cover() oeffnet fuer jedes Album die Audiodatei auf /volume1 (Festplatte)
# und liest deren Tag-Block. Beim Oeffnen der Albenansicht sind das bis zu 181
# verstreute Zugriffe und rund 150 MB -- hoerbar als Dauerrattern der Platte.
# Jedes einmal gelesene Cover landet daher hier auf /volume2 (SSD) und wird von
# dort ausgeliefert. Der Schluessel enthaelt Aenderungszeit und Groesse der
# Quelldatei: Werden Tags oder Cover geschrieben, ergibt sich automatisch ein
# neuer Schluessel, der alte Eintrag wird nie wieder gelesen.

COVER_CACHE_DIR = Path("/app/data/covers")


def _cached_cover(target: Path) -> bytes | None:
    """Cover aus dem Zwischenspeicher, sonst aus der Datei lesen und ablegen."""
    cached = None
    try:
        st  = target.stat()
        key = hashlib.sha1(
            ("%s|%d|%d" % (target, st.st_mtime_ns, st.st_size)).encode("utf-8", "surrogateescape")
        ).hexdigest()
        cached = COVER_CACHE_DIR / (key + ".img")
        if cached.is_file():
            return cached.read_bytes()
    except Exception as e:
        logging.getLogger("ipod-sync").debug("Cover-Zwischenspeicher lesen: %s", e)

    cover = read_cover(str(target))
    if cover and cached is not None:
        try:
            COVER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(".tmp")
            tmp.write_bytes(cover)
            tmp.replace(cached)          # atomar -- nie halb geschriebene Bilder
        except Exception as e:
            logging.getLogger("ipod-sync").debug("Cover-Zwischenspeicher schreiben: %s", e)
    return cover


@app.get("/api/art")
def api_art(path: str) -> Response:
    """
    Liefert das eingebettete Cover-Artwork einer NAS-Datei aus.
    Sicherheit: nur Dateien unterhalb von MUSIC_PATH werden ausgeliefert
    (Schutz gegen Path-Traversal / Auslesen beliebiger Dateien).
    """
    try:
        target = Path(path).resolve()
        base   = Path(MUSIC_PATH).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            return Response(status_code=404)
    except Exception:
        return Response(status_code=404)

    cover = _cached_cover(target)
    if not cover:
        return Response(status_code=404)

    if cover[:3] == b"\xff\xd8\xff":
        ctype = "image/jpeg"
    elif cover[:8] == b"\x89PNG\r\n\x1a\n":
        ctype = "image/png"
    else:
        ctype = "application/octet-stream"

    return Response(
        content=cover,
        media_type=ctype,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.post("/api/cache/refresh")
async def api_cache_refresh(full: bool = False) -> dict:
    count = await asyncio.to_thread(refresh_nas_cache, full)
    return {"ok": True, "tracks": count}


@app.get("/api/sync/status")
def api_sync_status() -> dict:
    return _get_state()


@app.post("/api/sync/start")
def api_sync_start(flac: bool = True, selected: bool = False) -> dict:
    if not ipod_connected():
        return {"ok": False, "msg": "iPod nicht verbunden"}
    try:
        ensure_mounted()
        if _device_unsupported():
            return {"ok": False, "msg": "Nano 6G/7G (iTunesCDB-Format) wird nicht unterstützt — nur über iTunes/Finder verwaltbar."}
    except Exception:
        pass

    # Atomar prüfen + reservieren: verhindert, dass zwei (Doppelklick-)Requests
    # je einen Sync-Thread starten und parallel die iTunesDB schreiben.
    with _sync_lock:
        if _sync_state["running"]:
            return {"ok": False, "msg": "Sync läuft bereits"}
        _sync_state["running"] = True
    _cancel_event.clear()  # evtl. alten Abbruch-Wunsch zurücksetzen

    def _sync_and_update():
        try:
            run_sync(transcode_flac=flac, only_selected=selected)
            if is_mounted():
                _set_cached_track_count(get_track_count(IPOD_MOUNT))
        except Exception as e:
            log.error("Sync-Thread abgebrochen: %s", e)
            _append_log(f"ERROR: {e}")
            _update_state(running=False, phase="error")
        finally:
            _cancel_event.clear()

    threading.Thread(target=_sync_and_update, daemon=True).start()
    return {"ok": True}


@app.post("/api/sync/cancel")
def api_sync_cancel() -> dict:
    """Fordert einen sicheren Abbruch des laufenden Syncs an: Die Track-Schleife stoppt nach
    dem aktuellen Track, danach wird die iTunesDB sauber geschrieben (kein DB-Schaden)."""
    with _sync_lock:
        running = _sync_state["running"]
    if not running:
        return {"ok": False, "msg": "Kein Sync aktiv"}
    _cancel_event.set()
    _append_log("⏹ Abbruch angefordert — aktueller Track wird beendet, dann wird die Datenbank sicher geschrieben.")
    return {"ok": True}


async def _log_stream():
    last_len = 0
    while True:
        state = _get_state()
        logs  = state["log"]
        # Robust gegen Log-Rotation (wenn Log gekürzt wird)
        if len(logs) < last_len:
            last_len = 0
        for msg in logs[last_len:]:
            yield {"data": msg}
        last_len = len(logs)
        if not state["running"] and state["phase"] in ("done", "error"):
            yield {"data": "DONE"}
            return
        await asyncio.sleep(0.5)


@app.get("/api/sync")
async def api_sync_sse():
    return EventSourceResponse(_log_stream())


@app.get("/api/sysinfo")
def api_sysinfo() -> dict:
    try:
        ensure_mounted()
        # Für (neu) angeschlossene Geräte die SysInfoExtended erzeugen, falls noch nicht da —
        # damit das echte Modell/Artwork sofort verfügbar ist und nicht erst beim Sync.
        _ensure_sysinfo_extended()
        result: dict = {}
        # Einfache SysInfo-Textdatei als Fallback einlesen.
        sysinfo_path = Path(IPOD_MOUNT) / "iPod_Control" / "Device" / "SysInfo"
        if sysinfo_path.exists():
            for line in sysinfo_path.read_text().splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    result[k.strip()] = v.strip()
        # Generische Geräteinfos über libgpod (aus SysInfoExtended) — überschreibt den Fallback
        # mit den ECHTEN Werten des angeschlossenen iPods (Modell, Generation, Kapazität, Serial).
        try:
            result.update({k: v for k, v in get_device_info(IPOD_MOUNT).items() if v})
        except Exception as e:
            log.warning("api_sysinfo device_info: %s", e)
        # Falls noch ein 'x'-Präfix in der Anzeige steckt (alte SysInfo), entfernen.
        if isinstance(result.get("ModelNumStr"), str) and result["ModelNumStr"].startswith("x"):
            result["ModelNumStr"] = result["ModelNumStr"][1:]
        return result
    except Exception as e:
        return {"error": str(e)}


@app.post("/api/eject")
def api_eject() -> dict:
    _umount()
    _set_cached_track_count(0)
    try:
        dev_name = _real_device().name
        Path(f"/sys/block/{dev_name}/device/delete").write_text("1")
        return {"ok": True}
    except Exception as e:
        log.warning("Kernel-Eject: %s", e)
        return {"ok": True, "note": str(e)}


@app.post("/api/rescan")
def api_rescan() -> dict:
    dev_name = _real_device().name
    subprocess.run(["umount", "-l", f"/mnt/@usb/{dev_name}2"], capture_output=True)
    _umount()
    _set_cached_track_count(0)
    connected = ipod_connected()
    if connected:
        _do_mount()
        if is_mounted():
            _set_cached_track_count(get_track_count(IPOD_MOUNT))
    return {"ok": True, "connected": connected}


@app.post("/api/reset")
def api_reset() -> dict:
    try:
        ensure_mounted()
        # Schutz: nicht beschreibbare Modelle (Nano 6G/7G, iTunesCDB) NICHT anfassen — sonst
        # werden die Dateien gelöscht, aber die DB lässt sich nicht aktualisieren (kaputter Zustand).
        if _device_unsupported():
            return {"ok": False, "error": "Nicht unterstütztes Modell (Nano 6G/7G, iTunesCDB-Format) — "
                    "libgpod kann dessen Datenbank nicht schreiben. Bitte über iTunes/Finder verwalten."}
        music_dir = Path(IPOD_MOUNT) / "iPod_Control" / "Music"
        deleted   = 0
        for f in music_dir.rglob("*"):
            if f.is_file() and f.suffix.lower() in IPOD_MUSIC_EXTENSIONS:
                f.unlink()
                deleted += 1
        log.info("Reset: %d Dateien gelöscht", deleted)

        # Artwork-Cache leeren (alte .ithmb-Thumbnails + ArtworkDB) für einen
        # wirklich sauberen Reset — libgpod baut beides beim nächsten Sync neu auf.
        art_dir     = Path(IPOD_MOUNT) / "iPod_Control" / "Artwork"
        art_deleted = 0
        if art_dir.is_dir():
            for f in art_dir.rglob("*"):
                if f.is_file():
                    try:
                        f.unlink()
                        art_deleted += 1
                    except OSError as e:
                        log.warning("Artwork-Datei nicht löschbar: %s (%s)", f.name, e)
            log.info("Reset: %d Artwork-Dateien gelöscht", art_deleted)

        reset_db(IPOD_MOUNT)
        _clear_synced()
        _set_cached_track_count(0)
        return {"ok": True}
    except Exception as e:
        log.error("api_reset: %s", e)
        return {"ok": False, "error": str(e)}


@app.get("/", response_class=HTMLResponse)
def ui() -> str:
    return Path("/app/static/index.html").read_text()
