"""Config persistente dell'app: server SSH e chiave privata."""

import json
import os
import pathlib
import re
import secrets

_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")


class ValidationError(ValueError):
    """Input di configurazione non valido."""


def var_dir() -> pathlib.Path:
    path = pathlib.Path(os.environ.get("WD_VAR_DIR", "/lzcapp/var"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _config_file() -> pathlib.Path:
    return var_dir() / "config.json"


def key_path() -> str:
    return str(var_dir() / "id_key")


def known_hosts_path() -> str:
    return str(var_dir() / "known_hosts")


def has_key() -> bool:
    return pathlib.Path(key_path()).exists()


def validate_key(text) -> None:
    """Validate key without writing to disk. Blank keys are allowed (silently ignored)."""
    if text is None or text == "":
        return
    if not isinstance(text, str):
        raise ValidationError("chiave deve essere una stringa")
    # Blank keys (only spaces) are silently ignored, not an error


def save_key(text: str) -> None:
    if not isinstance(text, str):
        raise ValidationError("chiave deve essere una stringa")
    text = text.strip()
    if not text:
        # Blank keys are silently ignored
        return
    path = pathlib.Path(key_path())
    # Scrittura in place (O_TRUNC, non atomica) con permessi 0600 fin dalla
    # creazione per evitare una finestra in cui il file esiste con permessi larghi.
    fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(text + "\n")


def _validate(server: dict) -> dict:
    name = str(server.get("name", "")).strip()
    host = str(server.get("host", "")).strip()
    if not name:
        raise ValidationError("nome server obbligatorio")
    if not _NAME_RE.match(name):
        raise ValidationError(
            f"nome server non valido per '{name}': solo lettere, cifre, punto, trattino e underscore, max 40 caratteri"
        )
    if not host:
        raise ValidationError(f"host obbligatorio per '{name}'")
    try:
        port = int(server.get("port", 22))
    except (TypeError, ValueError):
        raise ValidationError(f"porta non numerica per '{name}'")
    if not 1 <= port <= 65535:
        raise ValidationError(f"porta fuori range per '{name}'")
    return {
        "name": name,
        "host": host,
        "user": str(server.get("user") or "root").strip(),
        "port": port,
        "download_dir": str(server.get("download_dir") or "/root").strip(),
    }


def _load_all() -> dict:
    """Intero contenuto di config.json, {} se assente o illeggibile."""
    path = _config_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def save_servers(servers: list) -> list:
    if not isinstance(servers, list):
        raise ValidationError("servers deve essere una lista")
    for s in servers:
        if not isinstance(s, dict):
            raise ValidationError("ogni server deve essere un oggetto")
    validated = [_validate(s) for s in servers]
    names = [s["name"] for s in validated]
    if len(names) != len(set(names)):
        raise ValidationError("nomi server duplicati")
    # Si riscrive il file intero: va riletto prima, altrimenti salvare i server
    # cancellerebbe le altre impostazioni.
    data = _load_all()
    data["servers"] = validated
    _config_file().write_text(json.dumps(data, indent=2))
    return validated


def load_servers() -> list:
    return _load_all().get("servers", [])


def get_autodelete() -> bool:
    """Se True, un file consegnato per intero al browser viene tolto dal server."""
    return bool(_load_all().get("autodelete", False))


def save_autodelete(value) -> bool:
    if not isinstance(value, bool):
        raise ValidationError("autodelete deve essere true o false")
    data = _load_all()
    data["autodelete"] = value
    _config_file().write_text(json.dumps(data, indent=2))
    return value


# --- comandi memorizzati, per rilanciare un download fallito ---------------
# Il comando originale (senza la nostra -O) e l'eventuale rinomina, per sessione.
# Sta in un file suo, non in config.json, cosi' non entra in conflitto con i
# salvataggi dei server e si puo' potare senza toccare il resto.
_CMD_CAP = 200


def _cmd_file() -> pathlib.Path:
    return var_dir() / "comandi.json"


def _load_cmds() -> dict:
    path = _cmd_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def remember_command(session: str, command: str, filename=None) -> None:
    data = _load_cmds()
    data.pop(session, None)                      # reinserisce in coda (piu' recente)
    data[session] = {"command": command, "filename": filename}
    # Pota i piu' vecchi: i dict conservano l'ordine di inserimento.
    while len(data) > _CMD_CAP:
        data.pop(next(iter(data)))
    _cmd_file().write_text(json.dumps(data))


def recall_command(session: str):
    return _load_cmds().get(session)


def forget_command(session: str) -> None:
    data = _load_cmds()
    if data.pop(session, None) is not None:
        _cmd_file().write_text(json.dumps(data))


# --- limite di download in parallelo per server e coda -----------------------
def get_max_per_server() -> int:
    """Quanti download attivi al massimo per server. 0 = illimitato (coda spenta)."""
    v = _load_all().get("max_per_server", 0)
    return v if isinstance(v, int) and v >= 0 else 0


def save_max_per_server(n) -> int:
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValidationError("il limite deve essere un intero >= 0")
    data = _load_all()
    data["max_per_server"] = n
    _config_file().write_text(json.dumps(data, indent=2))
    return n


def _queue_file() -> pathlib.Path:
    return var_dir() / "coda.json"


def queue_list() -> list:
    p = _queue_file()
    if not p.exists():
        return []
    try:
        d = json.loads(p.read_text())
    except ValueError:
        return []
    return d if isinstance(d, list) else []


def queue_add(command: str, filename=None, server=None) -> dict:
    item = {"id": secrets.token_hex(4), "command": command,
            "filename": filename, "server": server}
    q = queue_list()
    q.append(item)
    _queue_file().write_text(json.dumps(q))
    return item


def queue_remove(qid: str) -> bool:
    q = queue_list()
    resto = [x for x in q if x.get("id") != qid]
    if len(resto) == len(q):
        return False
    _queue_file().write_text(json.dumps(resto))
    return True


def find_server(name: str) -> dict:
    for server in load_servers():
        if server["name"] == name:
            return server
    raise KeyError(name)


def validate_config(servers: list, key=None) -> None:
    """Validate entire config payload before any disk writes. Raises ValidationError if invalid."""
    if not isinstance(servers, list):
        raise ValidationError("servers deve essere una lista")
    for s in servers:
        if not isinstance(s, dict):
            raise ValidationError("ogni server deve essere un oggetto")
    # Validate each server (this will raise if any is invalid)
    for s in servers:
        _validate(s)
    # Check for duplicate names
    validated_names = [_validate(s)["name"] for s in servers]
    if len(validated_names) != len(set(validated_names)):
        raise ValidationError("nomi server duplicati")
    # Validate key if provided
    if key is not None:
        validate_key(key)
