# ipod-sync

Weboberfläche, die Musik von der NAS auf einen klassischen iPod (Click-Wheel-
Generation) überträgt — ohne iTunes, ohne Windows. Läuft als Container auf der
NAS, der iPod hängt per USB dran.

Die iTunesDB wird direkt geschrieben: `itdb_writer.py` spiegelt das
`Itdb_Track`-Struct von libgpod über `ctypes`, weil die Python-Bindings von
libgpod für neuere Python-Versionen nicht mehr gebaut werden.

## Was es kann

- **Albumauswahl** über die Weboberfläche, Fortschritt per Server-Sent Events
- **Automatische Geräteerkennung** via `ipod-read-sysinfo-extended` — Modell und
  unterstützte Artwork-Formate kommen aus der iPod-Firmware, nichts ist fest
  verdrahtet
- **Tag-Editor** mit Rückschreiben in die Originaldateien (einzeln und für
  mehrere Titel), inklusive Wiederherstellung
- **Cover-Suche** über AcoustID-Fingerprint und Einbetten ins Artwork
- **Umwandlung** nicht abspielbarer Formate per ffmpeg

## Betrieb

```bash
cp .env.example .env    # AcoustID-Key eintragen (kostenlos auf acoustid.org)
docker compose up -d --build
```

Oberfläche auf Port `8765`. Pfade in der `docker-compose.yml` sind auf dieses
Homelab gemünzt (`/volume1/MeineMusik`, `/volume2/docker/ipod-sync`) und müssen
für andere Umgebungen angepasst werden. Der Container läuft `privileged`, weil
er Blockgeräte unter `/dev` einbinden muss.

## Achtung bei Updates

Das Basis-Abbild ist bewusst auf `python:3.11-slim-bookworm` gepinnt. Das
Struct-Layout, das `itdb_writer.py` nachbildet, hängt an libgpod 0.8.x aus
bookworm. Eine neuere Debian-Release kann das Layout verschieben und die
iTunesDB still beschädigen. Der ABI-Selbsttest (`_verify_abi`) prüft das beim
Start und bricht laut ab — vor einem Upgrade muss er durchlaufen.
