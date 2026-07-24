"""API HTTP dell'app WDownloader."""

import hashlib
import json
import logging
import pathlib
import re
import threading
import time
import urllib.parse

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from starlette.background import BackgroundTask

from app import config, downloads

STATIC_DIR = pathlib.Path(__file__).parent / "static"

app = FastAPI(title="WDownloader")

# Si aggancia al logger di uvicorn invece di configurarne uno proprio: quello ha
# gia' handler e livello INFO, quindi le righe finiscono nei log del container
# accanto a quelle delle richieste, senza doppioni.
log = logging.getLogger("uvicorn.error")

# Impronta della pagina, calcolata all'avvio del processo. Cambia a ogni deploy
# che tocca l'interfaccia, e serve a una scheda gia' aperta per accorgersi che
# sta eseguendo codice vecchio contro un server nuovo.
try:
    BUILD = hashlib.md5((STATIC_DIR / "index.html").read_bytes()).hexdigest()[:12]
except OSError:
    BUILD = "0"

# Numero di versione leggibile. Sta in un file unico alla radice del progetto,
# copiato nell'immagine: i file di packaging non ci arrivano (esclusi dal
# .dockerignore) e un test verifica che le tre copie non divergano.
def _leggi_versione() -> str:
    for base in (pathlib.Path(__file__).parent.parent, pathlib.Path("/app")):
        try:
            return (base / "VERSION").read_text().strip() or "?"
        except OSError:
            continue
    return "?"


VERSION = _leggi_versione()

# Senza Cache-Control il browser applica una propria euristica e puo' riusare la
# pagina in cache senza ricontrollare: dopo un aggiornamento resterebbe con il
# codice vecchio. `no-cache` obbliga a rivalidare, ma senza un validatore (ETag)
# non c'e' nulla da rivalidare, e un gateway interposto puo' comunque servire la
# copia vecchia: e' cio' che impediva alla scheda di aggiornarsi da sola.
NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}
# La shell HTML non va MAI conservata: `no-store` e' l'unico modo perche' un
# location.reload() (ed eventuali proxy) prenda sempre la pagina fresca con
# l'impronta nuova. Costa un fetch di pochi KB, non i file scaricati.
NO_STORE = {"Cache-Control": "no-store"}


@app.get("/")
def index():
    pagina = ((STATIC_DIR / "index.html").read_text()
              .replace("__BUILD__", BUILD)
              .replace("__VERSION__", VERSION))
    return HTMLResponse(pagina, headers=NO_STORE)


# Serviti alla radice perche' e' li' che i browser (e iOS) li cercano da soli,
# anche senza il <link> nella pagina.
@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC_DIR / "favicon.ico", media_type="image/x-icon",
                        headers=NO_CACHE)


@app.get("/apple-touch-icon.png", include_in_schema=False)
def apple_touch_icon():
    return FileResponse(STATIC_DIR / "apple-touch-icon.png", media_type="image/png",
                        headers=NO_CACHE)


@app.get("/api/config")
def get_config():
    return {"servers": config.load_servers(), "has_key": config.has_key(),
            "autodelete": config.get_autodelete(),
            "max_per_server": config.get_max_per_server()}


@app.post("/api/config")
def post_config(payload: dict = Body(...)):
    try:
        # Validate EVERYTHING before writing anything to disk.
        # Se "servers" e' assente dal payload, mantieni l'elenco gia' configurato
        # invece di azzerarlo silenziosamente con una lista vuota.
        servers_list = payload.get("servers")
        if servers_list is None:
            servers_list = config.load_servers()
        key = payload.get("key")
        autodelete = payload.get("autodelete")
        if autodelete is not None and not isinstance(autodelete, bool):
            raise config.ValidationError("autodelete deve essere true o false")
        max_per_server = payload.get("max_per_server")
        if max_per_server is not None:
            if isinstance(max_per_server, bool) or not isinstance(max_per_server, int) \
                    or max_per_server < 0:
                raise config.ValidationError("il limite deve essere un intero >= 0")
        config.validate_config(servers_list, key)

        # All validation passed, now write to disk
        servers = config.save_servers(servers_list)
        if autodelete is not None:
            config.save_autodelete(autodelete)
        if max_per_server is not None:
            config.save_max_per_server(max_per_server)
        if key:
            key_stripped = key.strip() if isinstance(key, str) else ""
            if key_stripped:  # Only save if key is not blank
                config.save_key(key)
    except config.ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"servers": servers, "has_key": config.has_key(),
            "autodelete": config.get_autodelete(),
            "max_per_server": config.get_max_per_server()}


@app.post("/api/config/test")
def test_config(payload: dict = Body(...)):
    if "server" not in payload:
        raise HTTPException(status_code=400, detail="campo 'server' obbligatorio")
    try:
        server = config.find_server(payload["server"])
    except KeyError:
        raise HTTPException(status_code=404, detail="server non trovato")
    return downloads.test_connection(server)


@app.get("/api/downloads")
def get_downloads():
    # list_active PRIMA: raccoglie lo spazio disco e il conteggio attivi nello
    # stesso giro SSH. schedule_queue usa quei conteggi per far partire le voci in
    # coda sui server tornati liberi; server_status li rilegge senza altre SSH.
    downloads_now = downloads.list_active()
    downloads.schedule_queue()
    return {"downloads": downloads_now, "servers": downloads.server_status(),
            "queue": config.queue_list(), "max_per_server": config.get_max_per_server(),
            "has_key": config.has_key(), "build": BUILD, "version": VERSION}


@app.post("/api/queue-remove")
def post_queue_remove(payload: dict = Body(...)):
    qid = payload.get("id")
    if not qid:
        raise HTTPException(status_code=400, detail="campo 'id' obbligatorio")
    if not config.queue_remove(qid):
        raise HTTPException(status_code=404, detail="voce di coda non trovata")
    return {"ok": True}


def _stream_avvio(gen):
    """Trasforma il generatore di eventi di avvio in una risposta NDJSON.

    Le validazioni stanno prima del primo yield: un comando vuoto o un server
    inesistente restano errori HTTP, non righe dello stream. NDJSON (un oggetto
    per riga) invece di un blocco finale perche' il failover puo' durare decine
    di secondi e la pagina deve poter dire su quale server sta provando.
    """
    try:
        primo = next(gen)
    except KeyError:
        raise HTTPException(status_code=404, detail="server non trovato")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except StopIteration:
        raise HTTPException(status_code=500, detail="avvio senza esito")

    def righe():
        yield json.dumps(primo) + "\n"
        for ev in gen:
            yield json.dumps(ev) + "\n"

    return StreamingResponse(righe(), media_type="application/x-ndjson")


@app.post("/api/download")
def post_download(payload: dict = Body(...)):
    """Avvia il download trasmettendo gli eventi man mano che accadono."""
    gen = downloads.start_events(payload.get("command", ""), payload.get("server") or None,
                                 filename=payload.get("filename") or None)
    return _stream_avvio(gen)


@app.post("/api/retry")
def post_retry(payload: dict = Body(...)):
    """Rilancia un download fallito riusando il comando memorizzato.

    Il comando originale (senza la nostra -O) e' stato salvato all'avvio: qui lo
    si ripesca dalla sessione, si toglie il vecchio tentativo (sessione + file
    parziale) e si riparte da capo con il failover, senza reincollare nulla.
    """
    session = payload.get("session")
    if not payload.get("server") or not session:
        raise HTTPException(status_code=400, detail="campi 'server' e 'session' obbligatori")
    meta = config.recall_command(session)
    if not meta:
        raise HTTPException(status_code=404,
                            detail="comando non memorizzato: impossibile rilanciare")
    try:
        downloads.kill(payload["server"], session)   # best-effort: pulisce il vecchio
    except Exception:
        pass
    gen = downloads.start_events(meta["command"], None, filename=meta.get("filename"))
    return _stream_avvio(gen)


@app.post("/api/kill")
def post_kill(payload: dict = Body(...)):
    for field in ("server", "session"):
        if field not in payload:
            raise HTTPException(status_code=400, detail=f"campo '{field}' obbligatorio")
    try:
        downloads.kill(payload["server"], payload["session"])
    except KeyError:
        raise HTTPException(status_code=404, detail="server non trovato")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


@app.get("/api/files")
def get_files(server: str):
    try:
        return {"files": downloads.list_files(server)}
    except KeyError:
        raise HTTPException(status_code=404, detail="server non trovato")


class RangeNotSatisfiable(ValueError):
    """Range sintatticamente valido ma fuori dai limiti del file."""


# Copertura dei trasferimenti a segmenti. Un download manager chiede il file a
# pezzi con richieste Range separate: nessuna di esse, da sola, dice quanto del
# file e' arrivato. Qui si tiene l'unione degli intervalli consegnati per
# (server, file): serve sia a mostrare l'avanzamento del pull nel browser sia a
# cancellare il file quando la copertura e' piena (se l'autodelete e' acceso).
# Ogni voce: {"size", "fusi", "done", "t"} con t = time.monotonic() dell'ultimo
# aggiornamento, usato solo per ripulire le voci concluse.
_coperture = {}
_lock_coperture = threading.Lock()
_TTL_CONCLUSE = 60      # secondi: quanto una copertura completata resta leggibile
_TTL_ABBANDONO = 3600   # secondi: rete di sicurezza per voci mai concluse (client
                        # scollegato: il BackgroundTask potrebbe non essere girato)


def _unisci(intervalli, nuovo):
    """Unione di intervalli inclusivi, ordinati e fusi. Restituisce una lista nuova."""
    fusi = []
    for start, end in sorted(intervalli + [nuovo]):
        # `start <= ultimo_end + 1` fonde anche gli intervalli adiacenti ma non
        # sovrapposti (…99 e 100…), che e' esattamente come li chiede un
        # download manager: senza il +1 la copertura non risulterebbe mai piena.
        if fusi and start <= fusi[-1][1] + 1:
            fusi[-1] = (fusi[-1][0], max(fusi[-1][1], end))
        else:
            fusi.append((start, end))
    return fusi


def _mancanti(fusi, size, quanti=4):
    """Intervalli non ancora coperti, per capire *cosa* manca leggendo un log."""
    buchi, cursore = [], 0
    for start, end in fusi:
        if start > cursore:
            buchi.append((cursore, start - 1))
        cursore = max(cursore, end + 1)
    if cursore < size:
        buchi.append((cursore, size - 1))
    return buchi[:quanti], len(buchi)


def _inizia_copertura(server: str, file: str, size: int) -> None:
    """Prepara (o riusa) la voce di copertura per un pull che sta per iniziare, e
    ne conta una connessione aperta in piu' (`pending`).

    Se esiste gia' con la stessa dimensione la si conserva: e' una ripresa (o un
    altro segmento in parallelo) e i tratti gia' presi non vanno persi. Se la
    dimensione e' cambiata il file e' un altro e si riparte da zero. Nell'occasione
    si buttano le voci gia' concluse e vecchie, cosi' la mappa non cresce.
    """
    if not size:
        return
    ora = time.monotonic()
    chiave = (server, file)
    with _lock_coperture:
        for k in [k for k, v in _coperture.items()
                  if (v["flushed"] and ora - v["t"] > _TTL_CONCLUSE)
                  or ora - v["t"] > _TTL_ABBANDONO]:
            _coperture.pop(k, None)
        e = _coperture.get(chiave)
        if not e or e["size"] != size:
            e = _coperture[chiave] = {"size": size, "fusi": [], "flushed": False,
                                      "pending": 0, "t": ora}
        e["pending"] += 1
        e["flushed"] = False       # una nuova connessione: il pull non e' concluso


def _fine_pull(server: str, file: str, cancella: bool) -> None:
    """Chiamata da un BackgroundTask quando uvicorn ha FINITO di inviare la
    risposta (non quando i byte entrano nei buffer): e' il momento piu' vicino al
    completamento reale lato client che il server possa osservare.

    Quando non restano connessioni aperte e la copertura e' piena, il pull e'
    concluso: si segna `flushed` (la GUI puo' sparire l'indicatore) e, se
    l'autodelete e' acceso, si cancella il file. Farlo qui e non a "byte inviati"
    evita di cancellare mentre il client sta ancora scaricando dai buffer.
    """
    chiave = (server, file)
    with _lock_coperture:
        e = _coperture.get(chiave)
        if not e:
            return
        e["pending"] = max(0, e["pending"] - 1)
        e["t"] = time.monotonic()
        completo = e["fusi"] == [(0, e["size"] - 1)]
        finito = e["pending"] == 0 and completo
        e["flushed"] = finito
    if finito:
        log.info("pull %s/%s concluso (tutte le connessioni chiuse, copertura piena)",
                 server, file)
        if cancella:
            try:
                downloads.delete_file(server, file)
                log.info("eliminato %s/%s dopo il completamento del pull", server, file)
            except Exception:
                # La cancellazione non deve far fallire nulla, ma nemmeno sparire
                # in silenzio: un errore SSH qui e' indistinguibile da un pull
                # mai completato.
                log.exception("eliminazione di %s/%s fallita", server, file)


def _registra_segmento(server: str, file: str, start: int, sent: int) -> bool:
    """Annota un tratto consegnato. True se ora il file risulta coperto tutto.

    La dimensione non arriva come argomento: si legge dalla voce creata da
    `_inizia_copertura`. Senza voce (pull mai iniziato) il tratto si ignora.
    """
    if sent <= 0:
        return False
    chiave = (server, file)
    with _lock_coperture:
        e = _coperture.get(chiave)
        if not e:
            return False
        prima = e["fusi"]
        fusi = _unisci(prima, (start, start + sent - 1))
        completo = fusi == [(0, e["size"] - 1)]
        e["fusi"] = fusi
        e["t"] = time.monotonic()
        size = e["size"]
    if completo or len(fusi) != len(prima):
        coperti = sum(e2 - s + 1 for s, e2 in fusi)
        buchi, n_buchi = _mancanti(fusi, size)
        log.info("copertura %s/%s: fino a %s -> %s/%s B, %s tratti, %s buchi %s%s",
                 server, file, start + sent - 1, coperti, size, len(fusi),
                 n_buchi, buchi, " COMPLETO" if completo else "")
    return completo


def _progresso(server: str, file: str):
    """Stato del pull in corso per (server, file), o None se non ne risulta uno.

    `percent` e' cappato a 99 finche' il pull non e' davvero concluso (`done`):
    i byte "consegnati" sono quelli usciti dal server nei buffer di rete, che
    precedono di qualche MB quelli scritti dal client. Mostrare 100% mentre il
    client e' ancora indietro (e poi sparire) e' proprio l'inganno da evitare;
    il 100% arriva solo con `done`, cioe' a connessioni chiuse.
    """
    with _lock_coperture:
        e = _coperture.get((server, file))
        if not e:
            return None
        consegnati = sum(b - a + 1 for a, b in e["fusi"])
        size = e["size"]
        done = e["flushed"]
    grezza = consegnati * 100 // size if size else 0
    return {"size": size, "delivered": consegnati, "segments": len(e["fusi"]),
            "done": done, "percent": 100 if done else min(99, grezza)}


def _traccia_pull(gen, start: int, server: str, file: str):
    """Inoltra un segmento contando i byte consegnati, per l'avanzamento in GUI.

    Vale anche per la richiesta senza Range, che qui entra con start=0: un
    download manager apre spesso la prima connessione senza Range e la chiude
    appena ha preso l'inizio del file, poi chiede il RESTO a segmenti.

    Si contano i byte davvero usciti, blocco per blocco: con la contropressione
    di uvicorn lo `yield` avanza al ritmo con cui il client legge, quindi il
    conteggio segue il download invece di schizzare in avanti. La conclusione
    (e l'eventuale cancellazione) NON si decide qui ma in `_fine_pull`, dopo che
    la risposta e' stata interamente inviata.
    """
    offset = start
    for chunk in gen:
        yield chunk
        _registra_segmento(server, file, offset, len(chunk))
        offset += len(chunk)


def parse_range(header: str, size: int):
    """Interpreta un header Range secondo RFC 7233. Ritorna (start, end) inclusivi.

    Gestisce le tre forme: `bytes=0-99`, `bytes=100-` (fino alla fine) e
    `bytes=-500` (ultimi 500 byte). Ritorna None quando l'header e' assente o in
    una forma che non sappiamo servire (piu' intervalli, unita' diversa da bytes):
    in quel caso si risponde con il file intero, come consente lo standard.
    Solleva RangeNotSatisfiable se l'intervallo cade fuori dal file.
    """
    if not header or size is None:
        return None
    header = header.strip()
    if not header.startswith("bytes=") or "," in header:
        return None                      # multipart/range non supportato: 200 intero

    spec = header[len("bytes="):].strip()
    first, sep, last = spec.partition("-")
    if not sep:
        return None

    try:
        if not first:                    # bytes=-N -> ultimi N byte
            n = int(last)
            if n <= 0:
                raise RangeNotSatisfiable(spec)
            start, end = max(0, size - n), size - 1
        else:
            start = int(first)
            end = int(last) if last else size - 1
    except ValueError as exc:
        if isinstance(exc, RangeNotSatisfiable):
            raise
        return None                      # numeri malformati: si ignora il Range

    if start > end or start >= size:
        raise RangeNotSatisfiable(spec)
    return start, min(end, size - 1)


_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{1,32}$")


def _ack_cookie(token: str):
    """Cookie di conferma avvio, restituito insieme alle intestazioni.

    Il browser lo riceve nell'istante in cui la risposta comincia, quindi la
    pagina puo' fermare l'animazione di attesa esattamente quando il download
    parte davvero, invece di indovinare con un tempo fisso. Il token e' vincolato
    ad alfanumerici: finisce in un'intestazione HTTP.
    """
    if not token or not _TOKEN_RE.match(token):
        return None
    return {"Set-Cookie": f"wd_dl_{token}=1; Path=/; Max-Age=120; SameSite=Lax"}


@app.get("/api/pull")
def pull(server: str, file: str, request: Request, ack: str = None):
    """Streamma un file scaricato dal VPS direttamente al browser, via SSH.

    Il file non viene appoggiato sul NAS: passa in transito. Supporta le
    richieste Range, quindi la ripresa dopo una caduta e i download manager
    multi-segmento. Il nome nel Content-Disposition e' codificato RFC 5987
    per reggere spazi e UTF-8.
    """
    try:
        # Lo stat viene prima: serve la dimensione reale per interpretare il
        # Range, e apre una sola connessione SSH (nessuno stream sprecato).
        size, name = downloads.stat_download(server, file)
    except KeyError:
        raise HTTPException(status_code=404, detail="server non trovato")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    quoted = urllib.parse.quote(name)
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quoted}",
        "Accept-Ranges": "bytes",
    }
    headers.update(_ack_cookie(ack) or {})

    autodelete = config.get_autodelete()
    log.info("pull %s/%s: size=%s Range=%r autodelete=%s",
             server, file, size, request.headers.get("range"), autodelete)

    try:
        rng = parse_range(request.headers.get("range"), size)
    except RangeNotSatisfiable:
        raise HTTPException(status_code=416, detail="intervallo non soddisfacibile",
                            headers={"Content-Range": f"bytes */{size}",
                                     "Accept-Ranges": "bytes"})

    # Il tracciamento parte solo qui, superato il 416: cosi' una richiesta
    # respinta non lascia una connessione contata (pending) che non chiude mai.
    # `_fine_pull` gira come BackgroundTask, dopo che uvicorn ha inviato tutta la
    # risposta: e' li' che si decide conclusione e cancellazione.
    fine = None
    if size is not None:
        _inizia_copertura(server, file, size)
        fine = BackgroundTask(_fine_pull, server, file, autodelete)

    if rng is None:
        if size is not None:
            headers["Content-Length"] = str(size)
        gen = downloads.stream_download(server, file)
        if size is not None:
            gen = _traccia_pull(gen, 0, server, file)
        return StreamingResponse(gen, media_type="application/octet-stream",
                                 headers=headers, background=fine)

    start, end = rng
    length = end - start + 1
    part = downloads.stream_download(server, file, start=start, length=length)
    part = _traccia_pull(part, start, server, file)
    headers["Content-Length"] = str(length)
    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(part, status_code=206, media_type="application/octet-stream",
                             headers=headers, background=fine)


@app.get("/api/pull-progress")
def pull_progress(server: str, file: str):
    """Avanzamento del pull di un file verso il browser, dalla copertura in RAM.

    Non tocca SSH: la dimensione e i byte consegnati sono gia' in memoria, quindi
    la GUI puo' interrogarlo di frequente senza pesare sui server. Restituisce
    active=False quando non risulta alcun pull (mai iniziato, o gia' ripulito).
    """
    p = _progresso(server, file)
    if p is None:
        return {"active": False}
    return {"active": True, **p}
