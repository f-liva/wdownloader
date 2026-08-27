"""Avvio e monitoraggio dei download remoti dentro sessioni screen."""

import base64
import datetime
import posixpath
import re
import secrets
import shlex
import threading
import time

from app import config, ssh

_PROGRESS_RE = re.compile(
    r"(?P<pct>\d{1,3})%\[[^\]]*\]\s+(?P<size>[\d.,]+[KMGTP]?)\s+"
    r"(?P<speed>[\d.,]+[KMGTP]?B/s)(?:\s+eta\s+(?P<eta>[\dhms ]+))?.*$"
)
_FILE_RE = re.compile(
    r"Saving to:\s*['\"" + chr(0x2018) +
    r"](?P<file>[^\n'\"" + chr(0x2019) + r"]+)"
)
_ERROR_RE = re.compile(
    r"(failed:|unable to resolve|Connection refused|403 Forbidden|404 Not Found|"
    r"Name or service not known|No route to host|Connection timed out|"
    r"ERROR [45]\d\d|___DEAD___|___TIMEOUT___)",
    re.IGNORECASE,
)
_DONE_RE = re.compile(r"saved \[\d+", re.IGNORECASE)


def _get_tail_text(text: str) -> str:
    """Estrae il testo dalla coda: righe non vuote dopo l'ultimo 'Saving to:',
    oppure il testo intero se non c'è alcun 'Saving to:'."""
    file_matches = list(_FILE_RE.finditer(text))
    tail_start = file_matches[-1].end() if file_matches else 0
    tail_lines = [l.strip() for l in text[tail_start:].splitlines() if l.strip()]
    return "\n".join(tail_lines)


def parse_progress(text: str):
    """Ultima riga di avanzamento wget presente nella coda, o None.
    La coda è il testo dopo l'ultimo 'Saving to:' per evitare di abbinare
    il progresso di un episodio precedente al nome file di uno nuovo."""
    tail = _get_tail_text(text)
    for line in reversed([l.strip() for l in tail.splitlines() if l.strip()]):
        match = _PROGRESS_RE.search(line)
        if match:
            eta = match.group("eta")
            return {
                "percent": int(match.group("pct")),
                "size": match.group("size"),
                "speed": match.group("speed"),
                "eta": eta.strip() if eta else None,
            }
    return None


def _command_lines(lines: list) -> list:
    """Righe fino all'ultima riconoscibile come output del comando (compresa).

    Tutto quello che segue e' della shell che resta aperta dopo il download
    (MOTD, banner, prompt). Se nessuna riga e' riconoscibile le restituisce tutte.
    """
    for i in range(len(lines) - 1, -1, -1):
        if (_PROGRESS_RE.search(lines[i]) or _DONE_RE.search(lines[i])
                or _ERROR_RE.search(lines[i])):
            return lines[:i + 1]
    return lines


def parse_hardcopy(text: str) -> dict:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    # Il comando gira come '<download>; exec bash': finito il download lo schermo
    # continua con il MOTD del server (banner, "[+] root@server:", prompt), che non
    # dice nulla sul download ma finirebbe in 'raw' e quindi nel box in pagina.
    # Si taglia all'ultima riga prodotta davvero dal comando: avanzamento, esito o
    # errore. Se non se ne riconosce nessuna (comando non wget, output ignoto)
    # restano le ultime righe cosi' come sono: e' l'unica diagnostica disponibile.
    raw = "\n".join(_command_lines(lines)[-2:])
    progress = parse_progress(text)

    file_matches = list(_FILE_RE.finditer(text))
    last_file_match = file_matches[-1] if file_matches else None

    # Classifica error/done solo sulla coda dell'hardcopy: le righe non vuote
    # successive all'ultimo "Saving to:" (se presente), cosi' un errore
    # transitorio di un episodio precedente non oscura l'esito dell'ultimo.
    tail = _get_tail_text(text)

    if _ERROR_RE.search(tail):
        state = "error"
    elif _DONE_RE.search(tail):
        state = "done"
    elif progress is not None:
        state = "active"
    else:
        state = "unknown"

    return {
        "state": state,
        "file": last_file_match.group("file") if last_file_match else None,
        "progress": progress,
        "raw": raw,
    }


# Il suffisso esadecimale e' opzionale: le sessioni avviate a riga di comando
# hanno il nome senza suffisso e vivono sugli stessi server, quindi vanno elencate
# (e ripulite) anche loro.
SESSION_RE = re.compile(r"^download-\d{8}-\d{6}(-[0-9a-f]{6})?$")

_SESSION_MARK = "___SESSION___"

# Una sessione e' "idle" quando il comando e' finito e si vede il prompt della shell:
# il download dentro screen resta vivo per `exec bash`, altrimenti l'output sparirebbe
# subito. Stessa euristica di pulizia delle sessioni concluse e inattive.
_PROMPT_RE = re.compile(r"[#$]\s*$")

# Un solo giro SSH per server: elenca le sessioni download-* e ne stampa l'hardcopy.
# LC_ALL=C forza l'output inglese di wget/screen (un locale diverso, es. italiano,
# rompe il riconoscimento di errori e nome file basato su regex in inglese).
# Il file temporaneo di hardcopy include il PID della shell remota ($$) e il nome
# sessione: e' univoco per iterazione, cosi' due poll concorrenti (piu' schede aperte,
# polling ravvicinato) non si cancellano a vicenda l'hardcopy con un rm -f condiviso.
_LIST_CMD = (
    "export LC_ALL=C; "
    "for s in $(screen -ls | grep -oE '[0-9]+\\.download-[0-9]{8}-[0-9]{6}(-[0-9a-f]{6})?'); do "
    "n=${s#*.}; hc=/tmp/wd_hc_$$_$n; mk=/tmp/wd_file_$n; "
    "echo \"___SESSION___ $n\"; "
    # Nome del file dal processo, non dallo schermo: l'hardcopy manda a capo la riga
    # "Saving to:" alla larghezza del terminale e la perde del tutto quando scorre via.
    # Il file davvero in scrittura e' l'unico fd su file regolare di wget/curl.
    "f=''; r=0; "
    "for k in $(pgrep -P \"${s%%.*}\" 2>/dev/null); do "
    # La shell della sessione ha figli solo finche' il comando gira: e' il segnale
    # di "vivo" indipendente dal prompt, che su alcuni server (banner MOTD, PS1
    # personalizzato) non e' riconoscibile o non e' nemmeno l'ultima riga visibile.
    "if [ -n \"$(pgrep -P \"$k\" 2>/dev/null)\" ]; then r=1; fi; "
    "for g in \"$k\" $(pgrep -P \"$k\" 2>/dev/null); do "
    "for fd in /proc/$g/fd/*; do t=$(readlink \"$fd\" 2>/dev/null); "
    "case \"$t\" in /dev/*|/proc/*|socket:*|pipe:*|anon_inode:*|*' (deleted)'|'') ;; "
    "/*) f=\"$t\";; esac; done; done; done; "
    # A download finito il processo non esiste piu' e il percorso non e' piu'
    # leggibile da /proc: mentre e' in corso lo si annota accanto alla sessione,
    # sullo stesso server, cosi' a fine download si sa ancora quale file guardare.
    "if [ -n \"$f\" ]; then printf '%s' \"$f\" > \"$mk\"; "
    "elif [ -s \"$mk\" ]; then f=$(cat \"$mk\"); fi; "
    "echo \"___FILE___ $f\"; "
    "echo \"___RUNNING___ $r\"; "
    # Insieme all'esistenza si porta la dimensione reale del file (byte): vale sia
    # a download concluso sia mentre e' in corso (file parziale che cresce).
    "if [ -n \"$f\" ] && [ -e \"$f\" ]; then echo \"___EXISTS___ 1 $(stat -c %s \"$f\" 2>/dev/null)\"; "
    "else echo '___EXISTS___ 0'; fi; "
    "screen -S \"$s\" -X hardcopy \"$hc\"; sleep 0.2; "
    "cat \"$hc\" 2>/dev/null; rm -f \"$hc\"; done"
)

_FILE_MARK = "___FILE___"
_RUNNING_MARK = "___RUNNING___"
_EXISTS_MARK = "___EXISTS___"
_DISK_MARK = "___DISK___"

# Ultimo spazio disco noto per server: {nome: {"free": byte, "total": byte}} oppure
# None se irraggiungibile. Popolato a ogni giro di list_active (il df viaggia nello
# stesso comando SSH, quindi non costa una connessione in piu').
_disco = {}

# Ultimo conteggio dei download ATTIVI per server (state active/unknown), aggiornato
# a ogni list_active. Serve a decidere se un nuovo download va messo in coda e a
# quali server lo scheduler puo' assegnare le voci in coda.
_ultimo_attivi = {}
_sched_lock = threading.Lock()


def _disk_prefix(server: dict) -> str:
    """Snippet che emette '___DISK___ <liberi_kb> <totali_kb>' per la download_dir.

    df -Pk: formato POSIX, dimensioni in KB. Colonne: 2=totale, 4=disponibile.
    """
    d = shlex.quote(server.get("download_dir") or "/")
    return (f"echo \"{_DISK_MARK} "
            f"$(df -Pk {d} 2>/dev/null | awk 'END{{print $4\" \"$2}}')\"; ")


def _leggi_disco(out: str):
    """Estrae (free_bytes, total_bytes) dalla riga ___DISK___, o None."""
    for line in out.splitlines():
        if line.startswith(_DISK_MARK):
            campi = line[len(_DISK_MARK):].split()
            if len(campi) == 2 and campi[0].isdigit() and campi[1].isdigit():
                return int(campi[0]) * 1024, int(campi[1]) * 1024
            return None
    return None


def _check_session(session: str) -> str:
    if not SESSION_RE.match(session or ""):
        raise ValueError(f"nome sessione non valido: {session!r}")
    return session


def is_idle(hardcopy: str) -> bool:
    """True quando il comando e' finito e l'ultima riga visibile e' un prompt di shell."""
    lines = [l.rstrip() for l in hardcopy.splitlines() if l.strip()]
    return bool(lines) and bool(_PROMPT_RE.search(lines[-1]))


def _reap(server: dict, sessions: list) -> None:
    """Chiude in un solo giro SSH le sessioni da archiviare.

    Sono quelle finite il cui file non esiste piu' e i doppioni conclusi sullo
    stesso file. Toglie sessione e marker: il file non viene mai cancellato qui.
    """
    if not sessions:
        return
    script = "".join(
        f"screen -S {_check_session(s)} -X quit; rm -f /tmp/wd_file_{s}; " for s in sessions
    )
    ssh.run(server, script + "true", timeout=25)


def _duplicati_da_chiudere(righe: list) -> list:
    """Sessioni concluse superflue perche' un'altra riguarda gia' lo stesso file.

    Lo stesso file puo' avere piu' sessioni: avviato due volte dall'app, oppure
    una volta dall'app e una a riga di comando (es. wget lanciato a mano). Il file
    pero' e' uno solo, e mostrarlo due volte confonde. Si tiene la sessione piu'
    recente (i nomi contengono la data, quindi l'ordine alfabetico e' cronologico)
    e si chiudono le altre. Il file non viene toccato.

    Le sessioni ATTIVE non si toccano mai: due download in corso sullo stesso
    file sono un conflitto vero, che va visto e non nascosto.
    """
    per_file = {}
    for r in righe:
        if not r.get("file"):
            continue
        per_file.setdefault(r["file"], []).append(r)

    superflue = []
    for gruppo in per_file.values():
        conclusi = sorted((r for r in gruppo if r["state"] == "done"),
                          key=lambda r: r["session"])
        if not conclusi:
            continue
        attivi = [r for r in gruppo if r["state"] not in ("done", "error")]
        # Se qualcuno sta scrivendo quel file adesso, le voci concluse sono stantie.
        tenuti = [] if attivi else conclusi[-1:]
        superflue += [r["session"] for r in conclusi if r not in tenuti]
    return superflue


def list_active() -> list:
    rows = []
    for server in config.load_servers():
        rc, out = ssh.run(server, _disk_prefix(server) + _LIST_CMD, timeout=25)
        if rc != 0:
            _disco[server["name"]] = None
            rows.append({
                "server": server["name"],
                "session": None,
                "state": "unreachable",
                "file": None,
                "progress": None,
                "raw": out.strip()[-200:],
            })
            continue
        # Raggiunto: sempre un dict (online). Se il df non torna, disco ignoto ma
        # il server resta online — None e' riservato all'irraggiungibile.
        disco = _leggi_disco(out)
        _disco[server["name"]] = {"free": disco[0], "total": disco[1]} if disco \
            else {"free": None, "total": None}
        finished = []
        del_server = []
        for chunk in out.split(_SESSION_MARK)[1:]:
            header, _, body = chunk.partition("\n")
            session = header.strip()
            if not SESSION_RE.match(session):
                continue
            open_file = None
            if body.startswith(_FILE_MARK):
                line, _, body = body.partition("\n")
                open_file = line[len(_FILE_MARK):].strip() or None

            running = None
            if body.startswith(_RUNNING_MARK):
                line, _, body = body.partition("\n")
                running = line[len(_RUNNING_MARK):].strip() == "1"

            exists = False
            size_bytes = None
            if body.startswith(_EXISTS_MARK):
                line, _, body = body.partition("\n")
                campi = line[len(_EXISTS_MARK):].split()
                exists = bool(campi) and campi[0] == "1"
                if exists and len(campi) > 1 and campi[1].isdigit():
                    size_bytes = int(campi[1])

            # Comando finito (si vede il prompt): la sessione si chiude SOLO quando
            # il file scaricato non c'e' piu' sul server. Finche' esiste la scheda
            # resta visibile come completata.
            # Il processo e' la verita'; il prompt resta come ripiego per gli screen
            # avviati da versioni precedenti (il marker manca nel loro output).
            idle = (not running) if running is not None else is_idle(body)
            if idle and not exists:
                finished.append(session)
                continue

            parsed = parse_hardcopy(body)
            if open_file:
                parsed["file"] = posixpath.basename(open_file)
            if idle and parsed["state"] != "error":
                parsed["state"] = "done"
            parsed["size_bytes"] = size_bytes
            del_server.append({"server": server["name"], "session": session, **parsed})

        superflue = set(_duplicati_da_chiudere(del_server))
        finished += list(superflue)
        rows += [r for r in del_server if r["session"] not in superflue]
        _reap(server, finished)

    # Conteggio attivi per server (per il limite di concorrenza e lo scheduler).
    att = {}
    for r in rows:
        if r["state"] in ("active", "unknown"):
            att[r["server"]] = att.get(r["server"], 0) + 1
    for s in config.load_servers():
        att.setdefault(s["name"], 0)
    _ultimo_attivi.clear()
    _ultimo_attivi.update(att)
    return rows


def active_counts() -> dict:
    """Copia dell'ultimo conteggio attivi per server (0 dove non ce ne sono)."""
    return dict(_ultimo_attivi)


def server_status() -> list:
    """Stato per server per la GUI: online e spazio libero sulla download_dir.

    Legge l'ultimo disco noto raccolto da list_active, quindi va chiamata dopo
    (l'endpoint fa cosi'): nessuna connessione SSH aggiuntiva.
    """
    stati = []
    for server in config.load_servers():
        d = _disco.get(server["name"])
        stati.append({
            "name": server["name"],
            "online": d is not None,
            "free_bytes": d["free"] if d else None,
            "total_bytes": d["total"] if d else None,
        })
    return stati


def kill(server_name: str, session: str) -> None:
    """Ferma il download e cancella dal server il file (anche parziale).

    Il percorso non arriva dal client: si rilegge dal marker che la sessione ha
    lasciato sul server, e viene cancellato solo se sta dentro download_dir,
    cosi' un marker manomesso non puo' far cancellare file altrove.
    """
    server = config.find_server(server_name)
    _check_session(session)
    qdir = shlex.quote(server["download_dir"].rstrip("/") + "/")
    mk = f"/tmp/wd_file_{session}"
    ssh.run(
        server,
        f"if [ -s {mk} ]; then f=$(cat {mk}); "
        f"r=$(readlink -f -- \"$f\" 2>/dev/null); "
        f"case \"$r/\" in {qdir}*) rm -f -- \"$f\";; esac; fi; "
        f"screen -S {session} -X quit; rm -f {mk}",
        timeout=20,
    )
    config.forget_command(session)      # eliminato: niente piu' da rilanciare


def delete_file(server_name: str, filename: str) -> bool:
    """Cancella un file dalla download_dir del server. True se rimosso."""
    server, q, _name = _resolve(server_name, filename)
    qdir = shlex.quote(server["download_dir"].rstrip("/") + "/")
    rc, _out = ssh.run(
        server,
        f"f=$(readlink -f -- {q} 2>/dev/null) || exit 3; "
        f"case \"$f/\" in {qdir}*) ;; *) exit 4;; esac; "
        f"rm -f -- {q}",
        timeout=20,
    )
    return rc == 0


def list_files(server_name: str) -> list:
    server = config.find_server(server_name)
    directory = shlex.quote(server["download_dir"])
    rc, out = ssh.run(
        server,
        f"ls -lht --time-style=+%Y-%m-%d\\ %H:%M {directory} 2>/dev/null || echo ___LSFAIL___",
        timeout=20,
    )
    if rc != 0 or out.strip() == "___LSFAIL___":
        return []
    files = []
    for line in out.splitlines():
        parts = line.split(None, 7)
        if len(parts) < 8 or not line.startswith("-"):
            continue
        files.append({"name": parts[7], "size": parts[4], "mtime": f"{parts[5]} {parts[6]}"})
    return files


def _safe_name(filename: str) -> str:
    """Nome file accettabile per il pull: nessun percorso, nessuna traversal."""
    name = (filename or "").strip()
    if not name or "/" in name or "\x00" in name or name in (".", ".."):
        raise ValueError(f"nome file non valido: {filename!r}")
    return name


def _resolve(server_name: str, filename: str):
    """Valida server e nome file, ritorna (server, percorso remoto quotato, nome)."""
    server = config.find_server(server_name)
    name = _safe_name(filename)
    remote = posixpath.join(server["download_dir"], name)
    return server, shlex.quote(remote), name


def stat_download(server_name: str, filename: str):
    """Verifica che il file sia dentro la download_dir e ne ritorna (size, name).

    realpath + controllo del prefisso impediscono che un symlink o un nome
    costruito ad arte porti fuori dalla cartella dei download.
    Solleva FileNotFoundError se il file non c'e' o e' fuori dalla cartella.
    """
    server, q, name = _resolve(server_name, filename)
    qdir = shlex.quote(server["download_dir"].rstrip("/") + "/")
    rc, out = ssh.run(
        server,
        f"f=$(readlink -f -- {q} 2>/dev/null) || exit 3; "
        f"case \"$f/\" in {qdir}*) ;; *) exit 4;; esac; "
        f"[ -f {q} ] || exit 5; stat -c %s -- {q}",
        timeout=20,
    )
    if rc != 0:
        raise FileNotFoundError(f"file non disponibile su {server_name}: {name}")
    # ssh.run fonde stdout+stderr: un eventuale warning "known hosts" puo' finire
    # dopo la dimensione. Si prende quindi la riga di sole cifre, non l'ultima.
    size = next((int(l) for l in out.splitlines() if l.strip().isdigit()), None)
    return size, name


def stream_download(server_name: str, filename: str, start: int = 0, length: int = None):
    """Generatore dei byte del file, eventualmente di un solo intervallo.

    Per le richieste Range usa `dd` con seek per byte: salta direttamente
    all'offset invece di scorrere il file dall'inizio, quindi resta immediato
    anche su file da diversi GB.
    """
    server, q, _name = _resolve(server_name, filename)
    if start or length is not None:
        # bs=1M con skip_bytes/count_bytes: l'offset e' in byte ma le letture
        # restano a blocchi grandi, cosi' il seek non costa una scansione.
        cmd = (f"dd if={q} bs=1M iflag=skip_bytes,count_bytes "
               f"skip={int(start)} status=none")
        if length is not None:
            cmd += f" count={int(length)}"
    else:
        cmd = f"cat -- {q}"
    return ssh.stream(server, cmd)


def open_download(server_name: str, filename: str, start: int = 0, length: int = None):
    """stat + stream in un colpo solo. Ritorna (size, name, generator)."""
    size, name = stat_download(server_name, filename)
    return size, name, stream_download(server_name, filename, start, length)


def test_connection(server: dict) -> dict:
    rc, out = ssh.run(server, "if command -v screen >/dev/null 2>&1; then echo ___OK___; else echo ___NO_SCREEN___; fi", timeout=15)
    if rc != 0:
        return {"ok": False, "message": out.strip()[-200:] or "connessione SSH fallita"}
    if "___OK___" in out:
        return {"ok": True, "message": "OK"}
    if "___NO_SCREEN___" in out:
        return {"ok": False, "message": "screen non installato sul server"}
    return {"ok": False, "message": "esito sconosciuto dal server"}


def _session_name() -> str:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(3)
    return f"download-{stamp}-{suffix}"


def _hardcopy(server: dict, session: str) -> str:
    _check_session(session)
    # File temporaneo univoco per invocazione (PID della shell remota + nome sessione),
    # sempre rimosso; LC_ALL=C forza l'output inglese per il riconoscimento a valle.
    rc, out = ssh.run(
        server,
        f"export LC_ALL=C; hc=/tmp/wd_hc_$$_{session}; "
        f"screen -ls | grep -q '\\.{session}\\b' || {{ echo ___DEAD___; exit 0; }}; "
        f"screen -S {session} -X hardcopy \"$hc\"; sleep 0.3; "
        f"cat \"$hc\" 2>/dev/null; rm -f \"$hc\"",
        timeout=25,
    )
    return out if rc == 0 else "___DEAD___"


_FS_RESERVED_RE = re.compile(r'[<>:"|?*\\]')
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
# Un'estensione plausibile: punto + poche lettere/cifre. Serve a scartare i "punti"
# che compaiono in un host o in un path ma non sono davvero estensioni.
_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,10}$")


def _estensione_da_comando(command: str) -> str:
    """Estensione che il file avrebbe salvando col comando wget/curl dato.

    La cerca dove wget deciderebbe il nome: prima in -O/--output-document (che ha
    la precedenza), poi nell'ultima URL http(s). Ritorna '' se non ne trova una
    plausibile. Serve a conservare il tipo reale del file quando l'utente lo
    rinomina senza mettere l'estensione.
    """
    try:
        toks = shlex.split(command)
    except ValueError:
        return ""
    out, url = None, None
    i = 0
    while i < len(toks):
        t = toks[i]
        if t in ("-O", "--output-document") and i + 1 < len(toks):
            out = toks[i + 1]; i += 2; continue
        if t.startswith("--output-document="):
            out = t.split("=", 1)[1]
        elif t.startswith("-O") and len(t) > 2:
            out = t[2:]
        elif re.match(r"https?://", t):
            url = t                       # l'ultima URL vince, come per wget
        i += 1

    if out:                                   # -O: e' gia' un nome file
        base = out
    elif url:
        resto = re.sub(r"^https?://", "", url).split("?", 1)[0].split("#", 1)[0]
        if "/" not in resto.rstrip("/"):
            return ""                         # solo host, nessun path: niente file
        base = resto
    else:
        return ""
    base = base.replace("\\", "/").rstrip("/").split("/")[-1]
    _, dot, ext = base.rpartition(".")
    ext = dot + ext
    return ext if _EXT_RE.match(ext) else ""


def sanitize_filename(filename: str) -> str:
    """Riduce un nome scelto dall'utente a un nome file valido e innocuo.

    Sanifica invece di rifiutare: toglie i percorsi (tiene solo l'ultimo segmento),
    i caratteri di controllo e quelli vietati su Windows/SMB (i file finiscono spesso
    su una condivisione), i punti e spazi finali, e il trattino iniziale che wget
    leggerebbe come opzione. Tronca a 255 byte conservando l'estensione.
    """
    name = (filename or "").strip()
    name = name.replace("\\", "/").split("/")[-1]          # via il percorso
    name = _CONTROL_RE.sub("", name)
    name = _FS_RESERVED_RE.sub("_", name)
    name = name.strip().rstrip(". ")                       # niente punti/spazi finali
    name = name.lstrip("-")                                # niente opzione mascherata
    if name in ("", ".", ".."):
        raise ValueError(f"nome file non utilizzabile: {filename!r}")

    if len(name.encode()) > 255:
        stem, dot, ext = name.rpartition(".")
        ext = (dot + ext)[:32] if dot else ""
        keep = 255 - len(ext.encode())
        stem = (stem or name).encode()[:keep].decode(errors="ignore")
        name = stem + ext
    return name


def _resolve_filename(command: str, filename):
    """Nome file definitivo: sanificato e, se privo di estensione, con quella reale
    dedotta dal comando wget. None quando non c'e' rinomina."""
    filename = sanitize_filename(filename) if filename and filename.strip() else None
    if filename and "." not in filename:
        ext = _estensione_da_comando(command)
        if ext:
            filename = sanitize_filename(filename + ext)
    return filename


def _build_launch(server: dict, command: str, filename, session: str) -> str:
    """Comando remoto che lancia il download in una sessione screen staccata.

    Il nome alternativo diventa una -O sul percorso di destinazione del server
    scelto (col failover il server si conosce solo dentro il ciclo). Il path e'
    quotato perche' il comando gira in una shell remota.
    """
    full = command
    if filename:
        target = posixpath.join(server["download_dir"], filename)
        full = f"{command} -O {shlex.quote(target)}"
    encoded = base64.b64encode(full.encode()).decode()
    return (f"screen -dmS {session} bash -c "
            f"'export LC_ALL=C; eval \"$(echo {encoded} | base64 -d)\"; exec bash'")


def launch_now(server: dict, command: str, filename) -> str:
    """Avvia subito un download su un server preciso, senza attesa di conferma.

    Usato dallo scheduler della coda: non aspetta come start_events, il prossimo
    giro di polling mostrera' la sessione come attiva (o in errore, con il tasto
    riprova). Ritorna il nome della sessione creata.
    """
    session = _session_name()
    _check_session(session)
    config.remember_command(session, command, filename)
    ssh.run(server, _build_launch(server, command, filename, session), timeout=20)
    return session


def schedule_queue() -> None:
    """Avvia le voci in coda sui server che hanno di nuovo capacita' libera.

    Si appoggia all'ultimo conteggio attivi (aggiornato da list_active): l'endpoint
    la chiama subito dopo, cosi' i numeri sono freschi. Un lock evita che due
    poll sovrapposti lancino la stessa voce due volte.
    """
    limite = config.get_max_per_server()
    if limite <= 0:
        return
    if not _sched_lock.acquire(blocking=False):
        return
    try:
        coda = config.queue_list()
        if not coda:
            return
        counts = active_counts()
        servers = {s["name"]: s for s in config.load_servers()}
        for item in coda:
            candidati = [item["server"]] if item.get("server") else list(servers.keys())
            scelto = next((n for n in candidati
                           if servers.get(n) and counts.get(n, 0) < limite), None)
            if not scelto:
                continue
            try:
                launch_now(servers[scelto], item["command"], item.get("filename"))
                counts[scelto] = counts.get(scelto, 0) + 1
                config.queue_remove(item["id"])
            except Exception:
                pass          # riprova al giro successivo
    finally:
        _sched_lock.release()


def _cleanup_cmd(server: dict, session: str, nome: str) -> str:
    """Comando remoto che chiude la sessione e toglie il file monco del tentativo.

    Un avvio fallito lascia spesso un file di pochi byte (pagina d'errore, header
    HTTP, troncone): va rimosso, altrimenti si accumula sui server. Si cancella
    solo il file di QUESTO tentativo e solo dentro download_dir.
    """
    coda = f"screen -S {session} -X quit; rm -f /tmp/wd_file_{session}"
    if not nome:
        return coda
    try:
        nome = _safe_name(posixpath.basename(nome))
    except ValueError:
        return coda
    q = shlex.quote(posixpath.join(server["download_dir"], nome))
    qdir = shlex.quote(server["download_dir"].rstrip("/") + "/")
    return (f"f=$(readlink -f -- {q} 2>/dev/null); "
            f"case \"$f/\" in {qdir}*) rm -f -- {q};; esac; " + coda)


def start_events(command: str, forced_server: str = None, timeout: int = 8,
                 filename: str = None):
    """Avvia il download raccontando i tentativi mentre avvengono.

    Generatore: emette un evento per ogni passo (server tentato, fallimento,
    esito finale) cosi' la pagina puo' dire all'utente cosa sta succedendo
    invece di restare muta per decine di secondi durante il failover.
    Le validazioni stanno prima del primo yield: chi consuma puo' intercettare
    ValueError/KeyError alla prima iterazione e rispondere con un errore HTTP.
    """
    command = (command or "").strip()
    if not command:
        raise ValueError("comando vuoto")
    if not config.has_key():
        raise ValueError("chiave SSH non configurata")

    servers = [config.find_server(forced_server)] if forced_server else config.load_servers()
    if not servers:
        raise ValueError("nessun server configurato")

    filename = _resolve_filename(command, filename)

    # Limite di concorrenza: se i server bersaglio sono gia' pieni, il download
    # va in coda invece di partire. Con un server forzato conta solo quello; in
    # Auto si va in coda solo se TUTTI sono pieni.
    limite = config.get_max_per_server()
    if limite > 0:
        counts = active_counts()
        pieni = (counts.get(forced_server, 0) >= limite if forced_server
                 else all(counts.get(s["name"], 0) >= limite for s in servers))
        if pieni:
            config.queue_add(command, filename, forced_server)
            yield {"event": "queued", "filename": filename, "server": forced_server,
                   "position": len(config.queue_list())}
            return

    session = _session_name()
    _check_session(session)
    # Si ricorda il comando originale (senza la nostra -O): serve a rilanciare il
    # download se fallisce, senza doverlo reincollare. La sessione e' la stessa
    # per tutto il failover, quindi basta memorizzarlo una volta.
    config.remember_command(session, command, filename)

    def launch_cmd(server: dict) -> str:
        return _build_launch(server, command, filename, session)

    attempts = []
    totale = len(servers)
    yield {"event": "start", "session": session, "filename": filename, "total": totale,
           "servers": [s["name"] for s in servers]}

    for i, server in enumerate(servers, 1):
        nome = server["name"]
        yield {"event": "trying", "server": nome, "index": i, "total": totale}

        rc, out = ssh.run(server, launch_cmd(server), timeout=20)
        if rc != 0:
            errore = out.strip()[-200:] or "SSH fallito"
            attempts.append({"server": nome, "error": errore})
            yield {"event": "failed", "server": nome, "index": i, "total": totale,
                   "error": errore, "reason": "connessione"}
            continue

        yield {"event": "waiting", "server": nome, "index": i, "total": totale,
               "seconds": timeout}
        time.sleep(timeout)
        parsed = parse_hardcopy(_hardcopy(server, session))
        if parsed["state"] in ("active", "done", "unknown"):
            yield {"event": "result",
                   "result": {"ok": True, "server": nome, "session": session,
                              "filename": filename, "attempts": attempts}}
            return

        errore = parsed["raw"] or "download non avviato"
        attempts.append({"server": nome, "error": errore})
        yield {"event": "failed", "server": nome, "index": i, "total": totale,
               "error": errore, "reason": "avvio"}
        # Il tentativo puo' aver gia' creato un file monco: si toglie insieme
        # alla sessione, in un solo giro SSH.
        ssh.run(server, _cleanup_cmd(server, session, filename or parsed.get("file")),
                timeout=20)

    yield {"event": "result",
           "result": {"ok": False, "server": None, "session": None,
                      "filename": filename, "attempts": attempts}}


def start(command: str, forced_server: str = None, timeout: int = 8,
          filename: str = None) -> dict:
    """Avvio senza eventi: consuma il generatore e ritorna il solo esito finale."""
    for ev in start_events(command, forced_server, timeout, filename):
        if ev["event"] == "result":
            return ev["result"]
