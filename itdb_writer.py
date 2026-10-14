"""
iTunesDB Writer via libgpod ctypes
Liest Metadaten via mutagen und schreibt sie in die iTunesDB
"""
import base64
import ctypes
import logging
import os
import re
import threading
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (
    ID3, ID3NoHeaderError, APIC,
    TIT2, TPE1, TPE2, TALB, TCON, TCOM, TDRC, TRCK, COMM,
)
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggvorbis import OggVorbis

log = logging.getLogger(__name__)

# ── LIBGPOD ──

_lib = None
_lib_lock = threading.Lock()


def get_lib() -> ctypes.CDLL:
    global _lib
    with _lib_lock:
        if _lib is None:
            lib = ctypes.CDLL("/usr/lib/x86_64-linux-gnu/libgpod.so.4")
            _setup_signatures(lib)
            _verify_abi(lib)
            _lib = lib
    return _lib


def _verify_abi(lib: ctypes.CDLL) -> None:
    """
    Sanity-Check für das manuell gespiegelte Itdb_Track-Struct.

    Die ctypes-Definition von Itdb_Track muss exakt zum ABI der geladenen
    libgpod passen — sonst landen Tag-Werte an falschen Offsets (stille
    Daten-Korruption in der iTunesDB). Dieser Test schreibt einen Marker in
    .title und liest ihn über den C-Pointer zurück. Schlägt das fehl, hat
    sich das Struct-Layout geändert (z. B. nach libgpod-Update) und wir
    brechen LAUT ab, statt die DB zu zerschießen.
    """
    marker = b"__abi_selftest__"
    track_ptr = lib.itdb_track_new()
    if not track_ptr:
        raise RuntimeError("ABI-Check: itdb_track_new() lieferte NULL")
    try:
        t = Itdb_Track.from_address(track_ptr)
        t.title = lib.g_strdup(marker)
        got = ctypes.string_at(t.title) if t.title else b""
        if got != marker:
            raise RuntimeError(
                f"libgpod-ABI passt nicht zum Itdb_Track-Struct "
                f"(erwartet {marker!r}, gelesen {got!r}). "
                f"Vermutlich wurde libgpod aktualisiert — Struct in itdb_writer.py prüfen."
            )
        log.info("libgpod-ABI-Check OK")
    finally:
        lib.itdb_track_free(track_ptr)


def _setup_signatures(lib: ctypes.CDLL) -> None:
    lib.itdb_parse.restype              = ctypes.c_void_p
    lib.itdb_parse.argtypes             = [ctypes.c_char_p, ctypes.c_void_p]
    lib.itdb_write.restype              = ctypes.c_bool
    lib.itdb_write.argtypes             = [ctypes.c_void_p, ctypes.c_void_p]
    lib.itdb_free.restype               = None
    lib.itdb_free.argtypes              = [ctypes.c_void_p]
    lib.itdb_new.restype                = ctypes.c_void_p
    lib.itdb_new.argtypes               = []
    lib.itdb_set_mountpoint.restype     = None
    lib.itdb_set_mountpoint.argtypes    = [ctypes.c_void_p, ctypes.c_char_p]
    lib.itdb_track_new.restype          = ctypes.c_void_p
    lib.itdb_track_new.argtypes         = []
    lib.itdb_track_add.restype          = None
    lib.itdb_track_add.argtypes         = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    lib.itdb_track_free.restype         = None
    lib.itdb_track_free.argtypes        = [ctypes.c_void_p]
    lib.itdb_playlist_mpl.restype       = ctypes.c_void_p
    lib.itdb_playlist_mpl.argtypes      = [ctypes.c_void_p]
    lib.itdb_playlist_new.restype       = ctypes.c_void_p
    lib.itdb_playlist_new.argtypes      = [ctypes.c_char_p, ctypes.c_bool]
    lib.itdb_playlist_set_mpl.restype   = None
    lib.itdb_playlist_set_mpl.argtypes  = [ctypes.c_void_p]
    lib.itdb_playlist_add.restype       = None
    lib.itdb_playlist_add.argtypes      = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    lib.itdb_playlist_add_track.restype = None
    lib.itdb_playlist_add_track.argtypes= [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    lib.itdb_cp_track_to_ipod.restype   = ctypes.c_bool
    lib.itdb_cp_track_to_ipod.argtypes  = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p]
    lib.itdb_track_set_thumbnails_from_data.restype  = ctypes.c_bool
    lib.itdb_track_set_thumbnails_from_data.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
    lib.itdb_tracks_number.restype      = ctypes.c_int
    lib.itdb_tracks_number.argtypes     = [ctypes.c_void_p]
    lib.g_free.restype                  = None
    lib.g_free.argtypes                 = [ctypes.c_void_p]
    lib.g_strdup.restype                = ctypes.c_void_p
    lib.g_strdup.argtypes               = [ctypes.c_char_p]


# ── TRACK STRUCT ──

class Itdb_Track(ctypes.Structure):
    _fields_ = [
        ("itdb",             ctypes.c_void_p),
        ("title",            ctypes.c_void_p),
        ("ipod_path",        ctypes.c_void_p),
        ("album",            ctypes.c_void_p),
        ("artist",           ctypes.c_void_p),
        ("genre",            ctypes.c_void_p),
        ("filetype",         ctypes.c_void_p),
        ("comment",          ctypes.c_void_p),
        ("category",         ctypes.c_void_p),
        ("composer",         ctypes.c_void_p),
        ("grouping",         ctypes.c_void_p),
        ("description",      ctypes.c_void_p),
        ("podcasturl",       ctypes.c_void_p),
        ("podcastrss",       ctypes.c_void_p),
        ("chapterdata",      ctypes.c_void_p),
        ("subtitle",         ctypes.c_void_p),
        ("tvshow",           ctypes.c_void_p),
        ("tvepisode",        ctypes.c_void_p),
        ("tvnetwork",        ctypes.c_void_p),
        ("albumartist",      ctypes.c_void_p),
        ("keywords",         ctypes.c_void_p),
        ("sort_artist",      ctypes.c_void_p),
        ("sort_title",       ctypes.c_void_p),
        ("sort_album",       ctypes.c_void_p),
        ("sort_albumartist", ctypes.c_void_p),
        ("sort_composer",    ctypes.c_void_p),
        ("sort_tvshow",      ctypes.c_void_p),
        ("id",               ctypes.c_uint32),
        ("size",             ctypes.c_uint32),
        ("tracklen",         ctypes.c_int32),
        ("cd_nr",            ctypes.c_int32),
        ("cds",              ctypes.c_int32),
        ("track_nr",         ctypes.c_int32),
        ("tracks",           ctypes.c_int32),
        ("bitrate",          ctypes.c_int32),
        ("samplerate",       ctypes.c_uint16),
        ("samplerate_low",   ctypes.c_uint16),
        ("year",             ctypes.c_int32),
    ]


# ── TAG READING ──

def read_tags(path: str, rel: str = None) -> dict:
    p = Path(path)
    tags: dict = {}
    try:
        ext = p.suffix.lower()
        if ext == ".mp3":
            audio = MP3(path)
            id3   = ID3(path)
            tags["title"]       = str(id3.get("TIT2", p.stem))
            tags["artist"]      = str(id3.get("TPE1", ""))
            tags["album"]       = str(id3.get("TALB", ""))
            tags["genre"]       = str(id3.get("TCON", ""))
            tags["composer"]    = str(id3.get("TCOM", ""))
            tags["albumartist"] = str(id3.get("TPE2", ""))
            tags["comment"]     = str(id3.get("COMM", ""))
            trck = str(id3.get("TRCK", "0"))
            tags["track_nr"]    = int(trck.split("/")[0]) if trck else 0
            tags["tracks"]      = int(trck.split("/")[1]) if "/" in trck else 0
            tdrc = str(id3.get("TDRC", "0"))
            tags["year"]        = int(str(tdrc)[:4]) if tdrc and str(tdrc)[:4].isdigit() else 0
            tags["tracklen"]    = int(audio.info.length * 1000)
            tags["bitrate"]     = audio.info.bitrate // 1000
            tags["samplerate"]  = int(audio.info.sample_rate)
            tags["filetype"]    = "MP3-File"
        elif ext in {".m4a", ".aac"}:
            audio = MP4(path)
            t     = audio.tags or {}
            tags["title"]       = str(t.get("\xa9nam", [p.stem])[0])
            tags["artist"]      = str(t.get("\xa9ART", [""])[0])
            tags["album"]       = str(t.get("\xa9alb", [""])[0])
            tags["genre"]       = str(t.get("\xa9gen", [""])[0])
            tags["composer"]    = str(t.get("\xa9wrt", [""])[0])
            tags["albumartist"] = str(t.get("aART",   [""])[0])
            trkn                = t.get("trkn", [(0, 0)])[0]
            tags["track_nr"]    = trkn[0] if trkn else 0
            tags["tracks"]      = trkn[1] if trkn and len(trkn) > 1 else 0
            tags["year"]        = int(str(t.get("\xa9day", ["0"])[0])[:4]) if t.get("\xa9day") else 0
            tags["tracklen"]    = int(audio.info.length * 1000)
            tags["bitrate"]     = int(audio.info.bitrate / 1000) if audio.info.bitrate else 0
            tags["samplerate"]  = int(audio.info.sample_rate)
            tags["filetype"]    = "AAC-File"
        elif ext in {".flac", ".ogg"}:
            # FLAC und OGG nutzen beide Vorbis-Comments → gleiche Leselogik.
            audio = FLAC(path) if ext == ".flac" else OggVorbis(path)
            def _g(k):
                v = audio.get(k)
                return str(v[0]) if v else ""
            tags["title"]       = _g("title") or p.stem
            tags["artist"]      = _g("artist")
            tags["album"]       = _g("album")
            tags["genre"]       = _g("genre")
            tags["composer"]    = _g("composer")
            tags["albumartist"] = _g("albumartist")
            trck = _g("tracknumber")
            tags["track_nr"]    = int(trck.split("/")[0]) if trck.split("/")[0].isdigit() else 0
            date = _g("date") or _g("year")
            tags["year"]        = int(date[:4]) if date[:4].isdigit() else 0
            tags["tracklen"]    = int(audio.info.length * 1000)
            tags["samplerate"]  = int(audio.info.sample_rate)
            tags["filetype"]    = "FLAC-File" if ext == ".flac" else "Ogg-File"
        else:
            f = MutagenFile(path, easy=True)
            tags["title"]       = str(f.get("title",  [p.stem])[0]) if f else p.stem
            tags["artist"]      = str(f.get("artist", [""])[0])     if f else ""
            tags["album"]       = str(f.get("album",  [""])[0])     if f else ""
            tags["tracklen"]    = int(f.info.length * 1000)          if f else 0
            tags["filetype"]    = "Audio-File"
    except Exception as e:
        # Untagged Dateien (z. B. "doesn't start with an ID3 tag") sind der Normalfall
        # → debug statt warning, damit der Voll-Rescan das Log nicht zuspamt.
        log.debug("read_tags(%s): %s", path, e)
        tags["_error"] = str(e)

    # Defaults für fehlende Felder
    defaults = {
        "title": p.stem, "artist": "", "album": "", "genre": "",
        "composer": "", "albumartist": "", "comment": "",
        "track_nr": 0, "tracks": 0, "year": 0,
        "tracklen": 0, "bitrate": 0, "samplerate": 44100,
        "filetype": "Audio-File",
    }
    for k, v in defaults.items():
        tags.setdefault(k, v)

    # Fallback bei komplett fehlenden Tags (viele Dateien sind untagged):
    # Metadaten aus der Ordnerstruktur <Interpret>/<Album>/<NN Titel>.ext ableiten.
    if rel and not tags.get("artist") and not tags.get("album"):
        rp = Path(rel).parts
        if len(rp) >= 3:
            tags["artist"] = rp[0]
            tags["album"]  = rp[1]
        elif len(rp) == 2:
            tags["artist"] = rp[0]
        m = re.match(r"^\s*(\d{1,3})[.\s\-_]+(.+)$", p.stem)
        if m:
            tags["track_nr"] = tags.get("track_nr") or int(m.group(1))
            tags["title"]    = m.group(2).strip()

    # Track-Nr. aus dem Dateinamen ableiten, falls die Tags KEINE enthalten (häufig:
    # "03 - Titel.flac", "03. Titel.flac", "03 Titel.flac"). Nur die Nummer wird gesetzt,
    # der Titel bleibt unangetastet — wichtig für die korrekte Album-Reihenfolge.
    if not tags.get("track_nr"):
        m = re.match(r"^\s*(\d{1,3})[.\s\-_]", p.stem)
        if m:
            tags["track_nr"] = int(m.group(1))

    # Kein Track-Interpret gesetzt? Viele M4A/iTunes-Alben haben nur den Albuminterpret.
    # Diesen als Interpret übernehmen, sonst landen die Tracks unter „Unbekannt" und
    # verschwinden aus dem Album (genau der „Cover gewählt → Titel weg"-Effekt).
    if not tags.get("artist") and tags.get("albumartist"):
        tags["artist"] = tags["albumartist"]

    tags["size"] = os.path.getsize(path)
    return tags


_COVER_NAMES = ("cover", "folder", "front", "album", "albumart", "albumartsmall", "thumb")
_COVER_EXTS  = (".jpg", ".jpeg", ".png")


def _read_folder_cover(path: str) -> bytes | None:
    """
    Fallback wenn kein Cover eingebettet ist: sucht eine Cover-Bilddatei
    (cover.jpg / folder.jpg / front.png …) im Ordner der Audiodatei.
    Viele Bibliotheken legen das Cover als Datei neben die Tracks statt es einzubetten.
    """
    try:
        d = Path(path).parent
        found = [
            f for f in d.iterdir()
            if f.is_file() and f.suffix.lower() in _COVER_EXTS and f.stem.lower() in _COVER_NAMES
        ]
        if not found:
            return None
        # Bevorzugte Reihenfolge: cover > folder > front > …
        found.sort(key=lambda f: _COVER_NAMES.index(f.stem.lower()))
        return found[0].read_bytes()
    except Exception as e:
        log.debug("_read_folder_cover(%s): %s", path, e)
    return None


def read_cover(path: str) -> bytes | None:
    """
    Liest eingebettetes Cover-Artwork (JPEG/PNG) aus der Datei. Fällt auf ein
    Ordner-Cover (cover.jpg/folder.jpg/…) zurück, wenn nichts eingebettet ist.
    Gibt die rohen Bildbytes zurück oder None, wenn gar kein Cover vorhanden ist.
    Wird sowohl für die Album-Grid-Vorschau als auch für die iPod-Thumbnails verwendet.
    """
    try:
        ext = Path(path).suffix.lower()
        if ext == ".mp3":
            for apic in ID3(path).getall("APIC"):
                if apic.data:
                    return bytes(apic.data)
        elif ext in {".m4a", ".aac"}:
            mp4 = MP4(path)
            covers = mp4.tags.get("covr") if mp4.tags else None
            if covers:
                return bytes(covers[0])
        elif ext == ".flac":
            pics = FLAC(path).pictures
            if pics:
                return bytes(pics[0].data)
        elif ext == ".ogg":
            # OGG speichert Cover als base64-kodierten FLAC-Picture-Block in metadata_block_picture.
            b64 = OggVorbis(path).get("metadata_block_picture")
            if b64:
                return bytes(Picture(base64.b64decode(b64[0])).data)
        else:
            f = MutagenFile(path)
            pics = getattr(f, "pictures", None) if f else None
            if pics:
                return bytes(pics[0].data)
    except Exception as e:
        log.debug("read_cover(%s): %s", path, e)
    # Kein eingebettetes Cover gefunden → Ordner-Cover versuchen.
    return _read_folder_cover(path)


# ── TAG WRITING ──
# Schreibt Metadaten/Cover zurück in die Originaldateien (mutagen). Nur die im
# fields-Dict übergebenen Schlüssel werden gesetzt — partielle Updates sind erlaubt
# (z. B. album-weit nur album/genre/year, ohne Titel/Track-Nr. zu berühren).

_WRITE_FIELDS = ("title", "artist", "album", "albumartist", "genre",
                 "year", "track_nr", "tracks", "composer", "comment")


def _write_mp3(path: str, f: dict) -> None:
    try:
        id3 = ID3(path)
    except ID3NoHeaderError:
        id3 = ID3()

    def setf(key, frame):
        id3.delall(key)
        if frame is not None:
            id3.add(frame)

    if "title"       in f: setf("TIT2", TIT2(encoding=3, text=str(f["title"])))
    if "artist"      in f: setf("TPE1", TPE1(encoding=3, text=str(f["artist"])))
    if "album"       in f: setf("TALB", TALB(encoding=3, text=str(f["album"])))
    if "albumartist" in f: setf("TPE2", TPE2(encoding=3, text=str(f["albumartist"])))
    if "genre"       in f: setf("TCON", TCON(encoding=3, text=str(f["genre"])))
    if "composer"    in f: setf("TCOM", TCOM(encoding=3, text=str(f["composer"])))
    if "year"        in f: setf("TDRC", TDRC(encoding=3, text=str(f["year"])) if f["year"] else None)
    if "comment"     in f:
        id3.delall("COMM")
        if f["comment"]:
            id3.add(COMM(encoding=3, lang="deu", desc="", text=str(f["comment"])))
    if "track_nr" in f:
        nr  = int(f.get("track_nr") or 0)
        tot = int(f.get("tracks") or 0)
        trck = f"{nr}/{tot}" if tot else (str(nr) if nr else "")
        setf("TRCK", TRCK(encoding=3, text=trck) if trck else None)
    id3.save(path)


def _write_mp4(path: str, f: dict) -> None:
    m = MP4(path)
    keymap = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb",
              "albumartist": "aART", "genre": "\xa9gen", "composer": "\xa9wrt",
              "comment": "\xa9cmt"}
    for fk, mk in keymap.items():
        if fk in f:
            m[mk] = [str(f[fk])]
    if "year" in f:
        if f["year"]:
            m["\xa9day"] = [str(f["year"])]
        else:
            m.pop("\xa9day", None)
    if "track_nr" in f:
        m["trkn"] = [(int(f.get("track_nr") or 0), int(f.get("tracks") or 0))]
    m.save()


def _write_vorbis(audio, f: dict) -> None:
    keymap = {"title": "title", "artist": "artist", "album": "album",
              "albumartist": "albumartist", "genre": "genre",
              "composer": "composer", "comment": "comment"}
    for fk, vk in keymap.items():
        if fk in f:
            audio[vk] = [str(f[fk])]
    if "year" in f:
        if f["year"]:
            audio["date"] = [str(f["year"])]
        else:
            audio.pop("date", None)
    if "track_nr" in f:
        audio["tracknumber"] = [str(int(f.get("track_nr") or 0))]
    if "tracks" in f and f["tracks"]:
        audio["tracktotal"] = [str(int(f["tracks"]))]
    audio.save()


def write_tags(path: str, fields: dict) -> None:
    """Schreibt die übergebenen Metadaten-Felder zurück in die Datei."""
    f = {k: v for k, v in fields.items() if k in _WRITE_FIELDS}
    if not f:
        return
    ext = Path(path).suffix.lower()
    if ext == ".mp3":
        _write_mp3(path, f)
    elif ext in {".m4a", ".aac"}:
        _write_mp4(path, f)
    elif ext == ".flac":
        _write_vorbis(FLAC(path), f)
    elif ext == ".ogg":
        _write_vorbis(OggVorbis(path), f)
    else:
        raise ValueError(f"Tag-Schreiben für {ext} nicht unterstützt")


def embed_cover(path: str, data: bytes, mime: str = "image/jpeg") -> None:
    """Bettet ein Cover-Bild (JPEG/PNG) in die Datei ein."""
    ext = Path(path).suffix.lower()
    if ext == ".mp3":
        try:
            id3 = ID3(path)
        except ID3NoHeaderError:
            id3 = ID3()
        id3.delall("APIC")
        id3.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=data))
        id3.save(path)
    elif ext in {".m4a", ".aac"}:
        m = MP4(path)
        fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
        m["covr"] = [MP4Cover(data, imageformat=fmt)]
        m.save()
    elif ext == ".flac":
        fl = FLAC(path)
        fl.clear_pictures()
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, mime, data
        fl.add_picture(pic)
        fl.save()
    elif ext == ".ogg":
        import base64
        og  = OggVorbis(path)
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, mime, data
        og["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
        og.save()
    else:
        raise ValueError(f"Cover-Schreiben für {ext} nicht unterstützt")


# ── INTERNAL HELPERS ──

def _gstrdup(lib: ctypes.CDLL, s: str):
    if not s:
        return None
    return lib.g_strdup(s.encode("utf-8"))


def _set_track_fields(lib: ctypes.CDLL, track_ptr: int, tags: dict) -> None:
    t = Itdb_Track.from_address(track_ptr)
    t.title       = _gstrdup(lib, tags.get("title", ""))
    t.album       = _gstrdup(lib, tags.get("album", ""))
    t.artist      = _gstrdup(lib, tags.get("artist", ""))
    t.genre       = _gstrdup(lib, tags.get("genre", ""))
    t.filetype    = _gstrdup(lib, tags.get("filetype", ""))
    t.composer    = _gstrdup(lib, tags.get("composer", ""))
    t.albumartist = _gstrdup(lib, tags.get("albumartist", ""))
    t.comment     = _gstrdup(lib, tags.get("comment", ""))
    t.size        = tags.get("size", 0)
    t.tracklen    = tags.get("tracklen", 0)
    t.track_nr    = tags.get("track_nr", 0)
    t.tracks      = tags.get("tracks", 0)
    t.bitrate     = tags.get("bitrate", 0)
    t.samplerate  = tags.get("samplerate", 44100)
    t.year        = tags.get("year", 0)


def _add_track_to_db(lib: ctypes.CDLL, db_ptr: int, src_path: str, art_path: str = None, rel: str = None) -> tuple[bool, str, str]:
    # Metadaten IMMER aus der Originaldatei lesen (bei FLAC: die .flac, nicht die
    # ALAC-Kopie — sonst landet der kryptische Cache-Dateiname als Titel).
    # art_path zeigt bei transkodierten Tracks auf das Original; sonst == src_path.
    # rel = Pfad relativ zur Musik-Wurzel → Fallback für untagged Dateien.
    meta_path = art_path or src_path
    tags = read_tags(meta_path, rel=rel)
    # Dateigröße muss die TATSÄCHLICH kopierte Datei sein (ALAC-Kopie bei FLAC).
    if meta_path != src_path:
        try:
            tags["size"] = os.path.getsize(src_path)
        except OSError:
            pass
    track_ptr = lib.itdb_track_new()
    if not track_ptr:
        return False, "itdb_track_new fehlgeschlagen", "nocover"
    try:
        _set_track_fields(lib, track_ptr, tags)
        lib.itdb_track_add(db_ptr, track_ptr, -1)
        mpl = lib.itdb_playlist_mpl(db_ptr)
        lib.itdb_playlist_add_track(mpl, track_ptr, -1)

        # Cover-Artwork setzen (aus Originaldatei — bei FLAC hat die ALAC-Kopie keins).
        # art_status: "set" = Thumbnail erzeugt, "failed" = libgpod konnte nicht (z. B. gdk-pixbuf
        # fehlt), "nocover" = kein Bild gefunden. Schlägt nie hart fehl — kein Abbruch des Syncs.
        art_status = "nocover"
        cover = read_cover(art_path or src_path)
        if cover:
            if lib.itdb_track_set_thumbnails_from_data(track_ptr, cover, len(cover)):
                art_status = "set"
            else:
                art_status = "failed"
                log.debug("Artwork nicht gesetzt: %s", Path(src_path).name)

        result = [None]
        def _do_copy():
            result[0] = lib.itdb_cp_track_to_ipod(track_ptr, src_path.encode(), None)

        t = threading.Thread(target=_do_copy, daemon=True)
        t.start()
        t.join(timeout=60)
        if t.is_alive():
            return False, f"Timeout beim Kopieren: {Path(src_path).name}", art_status
        if not result[0]:
            return False, f"itdb_cp_track_to_ipod fehlgeschlagen: {Path(src_path).name}", art_status
        return True, tags.get("title") or Path(meta_path).stem, art_status
    except Exception as e:
        return False, str(e), "nocover"


# ── PUBLIC API ──

def sync_tracks(ipod_mount: str, src_paths: list[str], on_track=None, art_paths: dict = None,
                rel_paths: dict = None, should_cancel=None, on_write=None) -> list[dict]:
    """
    Synct eine Liste von Tracks auf den iPod. Öffnet iTunesDB einmal für alle Tracks.
    art_paths: optionales Mapping {kopier_pfad: artwork_quell_pfad} — z. B. um bei
    transkodierten FLACs das Cover aus der Originaldatei zu lesen.
    rel_paths: optionales Mapping {kopier_pfad: relativer_pfad} — Fallback für untagged Dateien.
    should_cancel: optionale Funktion. Liefert sie True, wird die Schleife NACH dem aktuellen
      Track beendet — die iTunesDB wird aber trotzdem sauber geschrieben (committet die bis
      dahin kopierten Tracks). Dadurch ist ein Abbruch jederzeit gefahrlos: kein DB-Schaden,
      beim nächsten Sync wird einfach fortgesetzt.
    on_write: optionaler Callback (bekommt cancelled: bool), wird direkt VOR dem unteilbaren
      itdb_write aufgerufen — z. B. um die UI auf „Schreibe Datenbank" zu setzen.
    """
    lib = get_lib()
    art_paths = art_paths or {}
    rel_paths = rel_paths or {}
    db_ptr = lib.itdb_parse(ipod_mount.encode(), None)
    if not db_ptr:
        return [{"path": p, "ok": False, "msg": "iTunesDB konnte nicht geöffnet werden", "art": "nocover"} for p in src_paths]

    results   = []
    cancelled = False
    for path in src_paths:
        if should_cancel and should_cancel():
            cancelled = True
            break
        ok, msg, art = _add_track_to_db(lib, db_ptr, path, art_paths.get(path), rel_paths.get(path))
        result  = {"path": path, "ok": ok, "msg": msg, "art": art}
        results.append(result)
        if on_track:
            on_track(result)

    if on_write:
        on_write(cancelled)
    # itdb_write IMMER ausführen — auch bei Abbruch — und NIE unterbrechen. Das ist der einzige
    # Moment, in dem die Datenbank auf den Flash geschrieben wird; ein sauberer Write committet
    # die bisher kopierten Tracks konsistent und verhindert Korruption.
    write_ok = lib.itdb_write(db_ptr, None)
    lib.itdb_free(db_ptr)

    for r in results:
        r["write_ok"]  = write_ok
        r["cancelled"] = cancelled
    return results


# GList/Itdb structs fuer direkte Speicher-Traversal
class _GList(ctypes.Structure):
    pass

_GList._fields_ = [
    ("data", ctypes.c_void_p),
    ("next", ctypes.POINTER(_GList)),
    ("prev", ctypes.POINTER(_GList)),
]

class _Itdb_iTunesDB(ctypes.Structure):
    _fields_ = [("tracks", ctypes.POINTER(_GList))]


def get_track_count(ipod_mount: str) -> int:
    """Gibt die Anzahl der Tracks in der iTunesDB zurueck."""
    lib    = get_lib()
    db_ptr = lib.itdb_parse(ipod_mount.encode(), None)
    if not db_ptr:
        return 0
    count = lib.itdb_tracks_number(db_ptr)
    lib.itdb_free(db_ptr)
    return count


def get_ipod_db_info(ipod_mount: str) -> tuple:
    """
    Liest iTunesDB einmal und gibt (track_count, keys) zurueck.
    keys = set of (title.lower(), artist.lower(), album.lower())
    Kombiniert get_track_count + Track-Keys in einem einzigen itdb_parse.
    """
    lib    = get_lib()
    db_ptr = lib.itdb_parse(ipod_mount.encode(), None)
    if not db_ptr:
        return 0, set()

    keys: set = set()
    count = 0
    try:
        count = lib.itdb_tracks_number(db_ptr)
        db    = _Itdb_iTunesDB.from_address(db_ptr)
        node  = db.tracks
        while node:
            track_ptr = node.contents.data
            if track_ptr:
                try:
                    track  = Itdb_Track.from_address(track_ptr)
                    title  = ctypes.string_at(track.title).decode("utf-8",  errors="replace") if track.title  else ""
                    artist = ctypes.string_at(track.artist).decode("utf-8", errors="replace") if track.artist else ""
                    album  = ctypes.string_at(track.album).decode("utf-8",  errors="replace") if track.album  else ""
                    keys.add((title.lower(), artist.lower(), album.lower()))
                except Exception:
                    pass
            next_ptr = node.contents.next
            if not next_ptr:
                break
            node = next_ptr
    except Exception as e:
        log.warning("get_ipod_db_info: %s", e)
    finally:
        lib.itdb_free(db_ptr)

    return count, keys


class Itdb_IpodInfo(ctypes.Structure):
    # Nur die ersten vier (öffentlichen) Felder — der Rest interessiert hier nicht.
    _fields_ = [
        ("model_number",    ctypes.c_char_p),
        ("capacity",        ctypes.c_double),
        ("ipod_model",      ctypes.c_int),
        ("ipod_generation", ctypes.c_int),
    ]


def get_device_info(ipod_mount: str) -> dict:
    """
    Liest Geräteinfos (Modell, Generation, Kapazität, Seriennummer, Firmware) GENERISCH über
    libgpod aus dem angeschlossenen iPod — funktioniert für jedes Modell, nutzt die echte
    SysInfoExtended. Schlüssel passen zu denen, die das Frontend erwartet.
    """
    lib = get_lib()
    lib.itdb_device_new.restype                        = ctypes.c_void_p
    lib.itdb_device_set_mountpoint.argtypes            = [ctypes.c_void_p, ctypes.c_char_p]
    lib.itdb_device_read_sysinfo.argtypes              = [ctypes.c_void_p]
    lib.itdb_device_read_sysinfo.restype               = ctypes.c_bool
    lib.itdb_device_get_ipod_info.argtypes             = [ctypes.c_void_p]
    lib.itdb_device_get_ipod_info.restype              = ctypes.c_void_p
    lib.itdb_device_get_sysinfo.argtypes               = [ctypes.c_void_p, ctypes.c_char_p]
    lib.itdb_device_get_sysinfo.restype                = ctypes.c_void_p
    lib.itdb_device_free.argtypes                      = [ctypes.c_void_p]
    lib.itdb_info_get_ipod_model_name_string.argtypes  = [ctypes.c_int]
    lib.itdb_info_get_ipod_model_name_string.restype   = ctypes.c_char_p
    lib.itdb_info_get_ipod_generation_string.argtypes  = [ctypes.c_int]
    lib.itdb_info_get_ipod_generation_string.restype   = ctypes.c_char_p

    out: dict = {}
    dev = lib.itdb_device_new()
    if not dev:
        return out
    try:
        lib.itdb_device_set_mountpoint(dev, ipod_mount.encode())
        lib.itdb_device_read_sysinfo(dev)

        info_ptr = lib.itdb_device_get_ipod_info(dev)
        if info_ptr:
            info = Itdb_IpodInfo.from_address(info_ptr)
            if info.capacity and info.capacity > 0:
                out["Capacity"] = f"{info.capacity:.0f} GB"
            mname = lib.itdb_info_get_ipod_model_name_string(info.ipod_model)
            gname = lib.itdb_info_get_ipod_generation_string(info.ipod_generation)
            if mname:
                out["ModelFamily"] = "iPod " + mname.decode(errors="replace")
            if gname:
                out["Generation"] = gname.decode(errors="replace")

        def _sysinfo(key: str):
            p = lib.itdb_device_get_sysinfo(dev, key.encode())
            if not p:
                return None
            s = ctypes.string_at(p).decode(errors="replace")
            lib.g_free(p)
            return s or None

        model = _sysinfo("ModelNumStr")
        if model:
            out["ModelNumStr"] = model[1:] if model.startswith("x") else model
        serial = _sysinfo("SerialNumber") or _sysinfo("pszSerialNumber")
        if serial:
            out["pszSerialNumber"] = serial
        fw = _sysinfo("VisibleBuildID") or _sysinfo("visibleBuildID")
        if fw:
            out["visibleBuildID"] = fw
    except Exception as e:
        log.warning("get_device_info: %s", e)
    finally:
        lib.itdb_device_free(dev)
    return out


def reset_db(ipod_mount: str) -> None:
    """Löscht alle Tracks aus der iTunesDB und erstellt eine leere DB."""
    lib = get_lib()
    db  = lib.itdb_new()
    lib.itdb_set_mountpoint(db, ipod_mount.encode())
    mpl = lib.itdb_playlist_new(b"iPod", False)
    lib.itdb_playlist_set_mpl(mpl)
    lib.itdb_playlist_add(db, mpl, -1)
    lib.itdb_write(db, None)
    lib.itdb_free(db)
