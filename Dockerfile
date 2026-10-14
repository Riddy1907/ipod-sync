# ACHTUNG: Die Debian-Release (bookworm) ist bewusst gepinnt.
# itdb_writer.py spiegelt das Itdb_Track-C-Struct manuell via ctypes — dieses
# Layout ist an die libgpod-Version aus bookworm (0.8.x) gekoppelt. Ein Wechsel
# auf eine neue Debian-Release kann das Struct-Layout ändern und zu stiller
# iTunesDB-Korruption führen. Vor einem Upgrade den ABI-Self-Test
# (_verify_abi in itdb_writer.py) prüfen — er bricht beim Start laut ab,
# falls das Layout nicht mehr passt.
FROM python:3.11-slim-bookworm

RUN apt-get update && apt-get install -y \
    ffmpeg \
    libgpod4 \
    libgpod-common \
    && rm -rf /var/lib/apt/lists/*
# libgpod-common liefert "ipod-read-sysinfo-extended": liest Modell + Artwork-Formate direkt
# aus der iPod-Firmware → automatische Geräteerkennung für JEDES iPod-Modell (kein Hardcoding).

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

WORKDIR /app
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
