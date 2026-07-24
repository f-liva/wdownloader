import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

os.environ["WD_VAR_DIR"] = tempfile.mkdtemp()

from fastapi.testclient import TestClient

from app import config, downloads, main

client = TestClient(main.app)


def ndjson(resp):
    """Righe NDJSON della risposta di avvio, gia' decodificate."""
    import json as _j
    return [_j.loads(l) for l in resp.text.splitlines() if l.strip()]


def esito(resp):
    """Solo il risultato finale fra gli eventi di avvio."""
    return next(e["result"] for e in ndjson(resp) if e["event"] == "result")


def fake_events(seen):
    """Sostituto di start_events: registra gli argomenti ed emette eventi veri."""
    def gen(command, forced_server=None, timeout=8, filename=None):
        seen["args"] = (command, forced_server, filename)
        yield {"event": "start", "session": "download-20260721-100001", "filename": filename,
               "total": 1, "servers": ["vps1"]}
        yield {"event": "trying", "server": "vps1", "index": 1, "total": 1}
        yield {"event": "result", "result": {"ok": True, "server": "vps1",
                                             "session": "download-20260721-100001",
                                             "filename": filename, "attempts": []}}
    return gen


def test_config_roundtrip_never_leaks_key():
    response = client.post("/api/config", json={
        "servers": [{"name": "vps1", "host": "1.1.1.1"}],
        "key": "-----BEGIN OPENSSH PRIVATE KEY-----\nsecret\n-----END OPENSSH PRIVATE KEY-----",
    })
    assert response.status_code == 200

    body = client.get("/api/config").json()
    assert body["has_key"] is True
    assert body["servers"][0]["name"] == "vps1"
    assert "secret" not in response.text + str(body)


def test_invalid_server_returns_400():
    response = client.post("/api/config", json={"servers": [{"host": "no-name"}]})
    assert response.status_code == 400
    assert "detail" in response.json()


def test_downloads_endpoint_uses_downloads_module():
    original = downloads.list_active
    try:
        downloads.list_active = lambda: [{
            "server": "vps1", "session": "download-20260721-100001",
            "state": "active", "file": "big.iso",
            "progress": {"percent": 45, "size": "1,20G", "speed": "3,40MB/s", "eta": "2m 10s"},
            "raw": "",
        }]
        body = client.get("/api/downloads").json()
        assert body["downloads"][0]["progress"]["percent"] == 45
    finally:
        downloads.list_active = original


def test_start_endpoint_passes_forced_server():
    original = downloads.start_events
    seen = {}
    downloads.start_events = fake_events(seen)
    try:
        r = client.post("/api/download", json={"command": "wget https://x/y", "server": "vps1"})
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("application/x-ndjson")
        # gli eventi arrivano uno per riga, non in un unico blocco finale
        assert [e["event"] for e in ndjson(r)] == ["start", "trying", "result"]
        assert esito(r)["ok"] is True
        assert seen["args"] == ("wget https://x/y", "vps1", None)
    finally:
        downloads.start_events = original


def test_start_endpoint_rejects_empty_command():
    original = downloads.start

    def raising(command, forced_server=None, timeout=8, filename=None):
        raise ValueError("comando vuoto")
        yield          # rende la funzione un generatore, come start_events

    try:
        downloads.start = raising
        response = client.post("/api/download", json={"command": ""})
        assert response.status_code == 400
    finally:
        downloads.start = original


def test_retry_riusa_comando_memorizzato():
    sess = "download-20260723-101010-abc123"
    config.remember_command(sess, "wget https://x/y.mp4", "Film")
    seen = {}
    killed = []
    orig_ev, orig_kill = downloads.start_events, downloads.kill
    downloads.start_events = fake_events(seen)
    downloads.kill = lambda s, ss: killed.append((s, ss))
    try:
        r = client.post("/api/retry", json={"server": "vps1", "session": sess})
        assert r.status_code == 200
        # il vecchio tentativo va ripulito, e si rilancia col comando salvato
        assert killed == [("vps1", sess)]
        assert seen["args"] == ("wget https://x/y.mp4", None, "Film")
        assert esito(r)["ok"] is True
    finally:
        downloads.start_events, downloads.kill = orig_ev, orig_kill
        config.forget_command(sess)


def test_retry_senza_comando_memorizzato_e_404():
    r = client.post("/api/retry", json={"server": "vps1", "session": "download-20260101-000000"})
    assert r.status_code == 404


def test_retry_campi_obbligatori():
    assert client.post("/api/retry", json={"server": "vps1"}).status_code == 400
    assert client.post("/api/retry", json={"session": "x"}).status_code == 400


def test_queue_remove_endpoint():
    it = config.queue_add("wget https://x/z.mp4", None, None)
    assert client.post("/api/queue-remove", json={}).status_code == 400
    assert client.post("/api/queue-remove", json={"id": "nope"}).status_code == 404
    r = client.post("/api/queue-remove", json={"id": it["id"]})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert all(x["id"] != it["id"] for x in config.queue_list())


def test_config_salva_max_per_server():
    r = client.post("/api/config", json={"max_per_server": 4})
    assert r.status_code == 200 and r.json()["max_per_server"] == 4
    assert client.get("/api/config").json()["max_per_server"] == 4
    # tipi errati rifiutati
    assert client.post("/api/config", json={"max_per_server": -1}).status_code == 400
    assert client.post("/api/config", json={"max_per_server": "3"}).status_code == 400
    config.save_max_per_server(0)


def test_config_rejects_wrong_types():
    response = client.post("/api/config", json={"servers": "abc"})
    assert response.status_code == 400
    assert "detail" in response.json()

    response = client.post("/api/config", json={"servers": [123]})
    assert response.status_code == 400
    assert "detail" in response.json()

    response = client.post("/api/config", json={"servers": [], "key": 123})
    assert response.status_code == 400
    assert "detail" in response.json()


def test_download_unknown_server_is_404():
    # Usa la funzione downloads.start reale (le altre funzioni di test ripristinano
    # il proprio monkeypatch in finally, quindi qui punta gia' all'implementazione vera).
    response = client.post("/api/download", json={"command": "wget https://x/y", "server": "doesnotexist"})
    assert response.status_code == 404
    assert "detail" in response.json()


def test_missing_body_fields_are_400():
    response = client.post("/api/kill", json={})
    assert response.status_code == 400
    assert "detail" in response.json()

    response = client.post("/api/config/test", json={})
    assert response.status_code == 400
    assert "detail" in response.json()


def test_index_is_served():
    response = client.get("/")
    assert response.status_code == 200
    assert "WDownloader" in response.text


def test_index_escapes_quotes():
    response = client.get("/")
    assert response.status_code == 200
    source = response.text
    assert "&quot;" in source
    assert "&#39;" in source


def test_config_not_persisted_when_request_fails():
    # Configure a valid server
    response = client.post("/api/config", json={"servers": [{"name": "vps1", "host": "1.1.1.1"}]})
    assert response.status_code == 200

    # Verify the server is saved
    body = client.get("/api/config").json()
    assert len(body["servers"]) == 1
    assert body["servers"][0]["name"] == "vps1"

    # Send invalid config with wrong key type
    response = client.post("/api/config", json={"servers": [], "key": 123})
    assert response.status_code == 400
    assert "detail" in response.json()

    # Verify the server is still there (not overwritten)
    body = client.get("/api/config").json()
    assert len(body["servers"]) == 1
    assert body["servers"][0]["name"] == "vps1"


def test_blank_key_is_ignored():
    # Send config with valid servers and blank key (only spaces)
    response = client.post("/api/config", json={
        "servers": [{"name": "vps1", "host": "1.1.1.1"}],
        "key": "   "
    })
    assert response.status_code == 200

    # Verify config was saved
    body = client.get("/api/config").json()
    assert len(body["servers"]) == 1
    assert body["servers"][0]["name"] == "vps1"


def test_config_with_only_key_keeps_existing_servers():
    # Configura un server esistente.
    response = client.post("/api/config", json={"servers": [{"name": "vps1", "host": "1.1.1.1"}]})
    assert response.status_code == 200

    # Invia un payload col solo campo "key": i server non devono essere azzerati.
    response = client.post("/api/config", json={
        "key": "-----BEGIN OPENSSH PRIVATE KEY-----\nsecret2\n-----END OPENSSH PRIVATE KEY-----",
    })
    assert response.status_code == 200

    body = client.get("/api/config").json()
    assert len(body["servers"]) == 1
    assert body["servers"][0]["name"] == "vps1"
    assert body["has_key"] is True



def test_start_endpoint_passes_filename():
    seen = {}
    original = downloads.start_events
    downloads.start_events = fake_events(seen)
    try:
        r = client.post("/api/download", json={"command": "wget https://x/y",
                                                "filename": "film.mp4"})
        assert seen["args"][2] == "film.mp4"
        assert esito(r)["filename"] == "film.mp4"

        client.post("/api/download", json={"command": "wget https://x/y", "filename": ""})
        assert seen["args"][2] is None, "nome vuoto equivale a nessun nome"
    finally:
        downloads.start_events = original


def test_icons_are_served():
    for path, ctype, magic in (
        ("/favicon.ico", "image/x-icon", b"\x00\x00\x01\x00"),
        ("/apple-touch-icon.png", "image/png", b"\x89PNG"),
    ):
        r = client.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-type"] == ctype, (path, r.headers["content-type"])
        assert r.content.startswith(magic), f"{path}: contenuto non e' un'immagine valida"


def test_index_links_icons():
    html = client.get("/").text
    assert 'rel="icon"' in html and "/favicon.ico" in html
    assert 'rel="apple-touch-icon"' in html


BLOB = b"0123456789" * 10          # 100 byte, contenuto noto


def _fake_pull(size=100, name="film e vacanze.mp4"):
    """Sostituisce stat/stream: lo stream serve la fetta richiesta di BLOB."""
    seen = {}

    def stat(server, file):
        return size, name

    def stream(server, file, start=0, length=None):
        seen["start"], seen["length"] = start, length
        data = BLOB[start:(start + length) if length is not None else None]
        return iter([data])

    return stat, stream, seen


def _patch(stat, stream):
    orig = (downloads.stat_download, downloads.stream_download)
    downloads.stat_download, downloads.stream_download = stat, stream
    return orig


def _unpatch(orig):
    downloads.stat_download, downloads.stream_download = orig


def test_pull_streams_file_with_headers():
    stat, stream, _ = _fake_pull()
    orig = _patch(stat, stream)
    try:
        r = client.get("/api/pull?server=vps1&file=film%20e%20vacanze.mp4")
        assert r.status_code == 200
        assert r.content == BLOB
        assert r.headers["content-length"] == "100"
        assert r.headers["accept-ranges"] == "bytes"
        # RFC 5987: nome UTF-8 con spazi codificato
        assert "filename*=UTF-8''film%20e%20vacanze.mp4" in r.headers["content-disposition"]
        assert r.headers["content-type"] == "application/octet-stream"
    finally:
        _unpatch(orig)


def test_pull_range_returns_206_partial():
    stat, stream, seen = _fake_pull()
    orig = _patch(stat, stream)
    try:
        r = client.get("/api/pull?server=vps1&file=x", headers={"Range": "bytes=10-19"})
        assert r.status_code == 206, r.status_code
        assert r.content == BLOB[10:20]
        assert r.headers["content-range"] == "bytes 10-19/100"
        assert r.headers["content-length"] == "10"
        assert seen == {"start": 10, "length": 10}
    finally:
        _unpatch(orig)


def test_pull_range_open_ended_resumes_to_eof():
    stat, stream, seen = _fake_pull()
    orig = _patch(stat, stream)
    try:
        # forma usata dai client per riprendere: "dal byte 90 in poi"
        r = client.get("/api/pull?server=vps1&file=x", headers={"Range": "bytes=90-"})
        assert r.status_code == 206
        assert r.content == BLOB[90:]
        assert r.headers["content-range"] == "bytes 90-99/100"
        assert seen == {"start": 90, "length": 10}
    finally:
        _unpatch(orig)


def test_pull_range_suffix_returns_last_bytes():
    stat, stream, seen = _fake_pull()
    orig = _patch(stat, stream)
    try:
        r = client.get("/api/pull?server=vps1&file=x", headers={"Range": "bytes=-5"})
        assert r.status_code == 206
        assert r.content == BLOB[-5:]
        assert r.headers["content-range"] == "bytes 95-99/100"
    finally:
        _unpatch(orig)


def test_pull_range_beyond_eof_is_416():
    stat, stream, _ = _fake_pull()
    orig = _patch(stat, stream)
    try:
        r = client.get("/api/pull?server=vps1&file=x", headers={"Range": "bytes=500-600"})
        assert r.status_code == 416, r.status_code
        assert r.headers["content-range"] == "bytes */100"
    finally:
        _unpatch(orig)


def test_pull_multipart_range_falls_back_to_whole_file():
    stat, stream, _ = _fake_pull()
    orig = _patch(stat, stream)
    try:
        # piu' intervalli: non li serviamo, si risponde col file intero (200)
        r = client.get("/api/pull?server=vps1&file=x", headers={"Range": "bytes=0-9,20-29"})
        assert r.status_code == 200
        assert r.content == BLOB
    finally:
        _unpatch(orig)


def test_pull_missing_file_is_404():
    def raising(server, file):
        raise FileNotFoundError("file non disponibile")
    orig = downloads.stat_download
    downloads.stat_download = raising
    try:
        assert client.get("/api/pull?server=vps1&file=x").status_code == 404
    finally:
        downloads.stat_download = orig


def test_pull_bad_name_is_400():
    def raising(server, file):
        raise ValueError("nome file non valido")
    orig = downloads.stat_download
    downloads.stat_download = raising
    try:
        assert client.get("/api/pull?server=vps1&file=..%2Fx").status_code == 400
    finally:
        downloads.stat_download = orig


def test_parse_range_forms():
    from app.main import parse_range, RangeNotSatisfiable
    assert parse_range("bytes=0-99", 100) == (0, 99)
    assert parse_range("bytes=10-", 100) == (10, 99)
    assert parse_range("bytes=-5", 100) == (95, 99)
    assert parse_range("bytes=0-500", 100) == (0, 99), "end oltre EOF va troncato"
    assert parse_range(None, 100) is None
    assert parse_range("", 100) is None
    assert parse_range("bytes=0-9", None) is None, "senza dimensione niente Range"
    assert parse_range("items=0-9", 100) is None, "unita' diversa da bytes"
    assert parse_range("bytes=abc", 100) is None
    for bad in ("bytes=500-600", "bytes=100-", "bytes=-0"):
        try:
            parse_range(bad, 100)
        except RangeNotSatisfiable:
            continue
        raise AssertionError(f"doveva rifiutare {bad}")



def test_autodelete_setting_roundtrip():
    r = client.post("/api/config", json={"servers": [{"name": "vps1", "host": "1.1.1.1"}],
                                          "autodelete": True})
    assert r.status_code == 200
    assert r.json()["autodelete"] is True
    assert client.get("/api/config").json()["autodelete"] is True

    # salvare i soli server non deve spegnere l'impostazione
    client.post("/api/config", json={"servers": [{"name": "vps1", "host": "1.1.1.1"}]})
    assert client.get("/api/config").json()["autodelete"] is True

    client.post("/api/config", json={"autodelete": False})
    assert client.get("/api/config").json()["autodelete"] is False

    assert client.post("/api/config", json={"autodelete": "si"}).status_code == 400


def test_pull_autodelete_removes_file_only_when_complete():
    main._coperture.clear()
    stat, stream, _ = _fake_pull()
    cancellati = []
    orig = _patch(stat, stream)
    orig_del, orig_auto = downloads.delete_file, config.get_autodelete
    downloads.delete_file = lambda s, f: cancellati.append((s, f))
    config.get_autodelete = lambda: True
    try:
        r = client.get("/api/pull?server=vps1&file=x")
        assert r.status_code == 200 and len(r.content) == 100
        assert cancellati == [("vps1", "x")], "file intero consegnato: va cancellato"
    finally:
        _unpatch(orig)
        downloads.delete_file, config.get_autodelete = orig_del, orig_auto


def test_pull_autodelete_skipped_on_partial_range():
    """Un solo Range parziale non copre il file: la copertura resta incompleta,
    quindi niente cancellazione. (Con tutti i segmenti invece cancella: vedi
    test_copertura.)"""
    main._coperture.clear()          # niente copertura residua da altri test sul file "x"
    stat, stream, _ = _fake_pull()
    cancellati = []
    orig = _patch(stat, stream)
    orig_del, orig_auto = downloads.delete_file, config.get_autodelete
    downloads.delete_file = lambda s, f: cancellati.append((s, f))
    config.get_autodelete = lambda: True
    try:
        r = client.get("/api/pull?server=vps1&file=x", headers={"Range": "bytes=0-9"})
        assert r.status_code == 206
        assert cancellati == [], "copertura incompleta: non deve cancellare"
    finally:
        _unpatch(orig)
        downloads.delete_file, config.get_autodelete = orig_del, orig_auto


def test_pull_autodelete_skipped_when_disabled():
    main._coperture.clear()
    stat, stream, _ = _fake_pull()
    cancellati = []
    orig = _patch(stat, stream)
    orig_del, orig_auto = downloads.delete_file, config.get_autodelete
    downloads.delete_file = lambda s, f: cancellati.append((s, f))
    config.get_autodelete = lambda: False
    try:
        client.get("/api/pull?server=vps1&file=x")
        assert cancellati == []
    finally:
        _unpatch(orig)
        downloads.delete_file, config.get_autodelete = orig_del, orig_auto


def test_autodelete_wrapper_keeps_file_on_disconnect():
    """Il caso critico: client scollegato a meta' -> il file NON va cancellato."""
    from app.main import _coperture, _inizia_copertura, _traccia_pull, _fine_pull
    cancellati = []
    orig_del = downloads.delete_file
    downloads.delete_file = lambda s, f: cancellati.append((s, f))
    try:
        # consumo solo il primo blocco, poi chiudo: simula la disconnessione.
        # La connessione resta "aperta" (nessun _fine_pull) -> il file resta.
        _coperture.clear()
        _inizia_copertura("vps1", "x", 100)
        gen = _traccia_pull(iter([b"A"*50, b"B"*50]), 0, "vps1", "x")
        assert next(gen) == b"A"*50
        gen.close()
        assert cancellati == [], "trasferimento interrotto: il file deve restare"

        # consumo tutto e la risposta si chiude (_fine_pull): si cancella
        _coperture.clear()
        _inizia_copertura("vps1", "x", 100)
        gen2 = _traccia_pull(iter([b"A"*50, b"B"*50]), 0, "vps1", "x")
        assert b"".join(gen2) == b"A"*50 + b"B"*50
        assert cancellati == [], "prima di _fine_pull il file non va toccato"
        _fine_pull("vps1", "x", cancella=True)
        assert cancellati == [("vps1", "x")]
    finally:
        downloads.delete_file = orig_del


def test_pull_sets_ack_cookie_with_headers():
    stat, stream, _ = _fake_pull()
    orig = _patch(stat, stream)
    try:
        r = client.get("/api/pull?server=vps1&file=x&ack=abc123")
        assert r.status_code == 200
        assert "wd_dl_abc123=1" in r.headers.get("set-cookie", "")
        # senza token nessun cookie
        r2 = client.get("/api/pull?server=vps1&file=x")
        assert "wd_dl" not in r2.headers.get("set-cookie", "")
    finally:
        _unpatch(orig)


def test_ack_cookie_rejects_injection():
    from app.main import _ack_cookie
    assert _ack_cookie("abc123")["Set-Cookie"].startswith("wd_dl_abc123=1")
    # un token con caratteri speciali potrebbe iniettare intestazioni: va scartato
    for bad in ("", None, "a b", "a;b", "a\r\nSet-Cookie: evil=1", "a-b", "x"*33):
        assert _ack_cookie(bad) is None, f"doveva scartare {bad!r}"


def test_pull_ack_cookie_also_on_range():
    stat, stream, _ = _fake_pull()
    orig = _patch(stat, stream)
    try:
        r = client.get("/api/pull?server=vps1&file=x&ack=tok9", headers={"Range": "bytes=0-9"})
        assert r.status_code == 206
        assert "wd_dl_tok9=1" in r.headers.get("set-cookie", "")
    finally:
        _unpatch(orig)


def test_index_is_not_cached_and_carries_build():
    r = client.get("/")
    assert r.status_code == 200
    # La shell non va MAI conservata: no-store e' l'unico che garantisce a un
    # location.replace (e a un gateway interposto) di riscaricare la pagina nuova.
    assert "no-store" in r.headers.get("cache-control", "")
    assert "__BUILD__" not in r.text, "il segnaposto va sostituito dal server"
    assert main.BUILD in r.text
    assert 'const BUILD = "' + main.BUILD + '"' in r.text


def test_downloads_endpoint_reports_build():
    orig = downloads.list_active
    downloads.list_active = lambda: []
    try:
        b = client.get("/api/downloads").json()
        assert b["build"] == main.BUILD, "la pagina confronta questa impronta con la sua"
    finally:
        downloads.list_active = orig


def test_icons_are_not_cached():
    for path in ("/favicon.ico", "/apple-touch-icon.png"):
        r = client.get(path)
        assert r.status_code == 200
        assert "no-cache" in r.headers.get("cache-control", ""), path


def test_index_mostra_versione_e_impronta():
    r = client.get("/")
    assert "__VERSION__" not in r.text, "il segnaposto va sostituito dal server"
    assert f'v{main.VERSION}' in r.text
    assert 'id="ver"' in r.text


def test_downloads_endpoint_reports_version():
    orig = downloads.list_active
    downloads.list_active = lambda: []
    try:
        b = client.get("/api/downloads").json()
        assert b["version"] == main.VERSION
        assert b["build"] == main.BUILD
    finally:
        downloads.list_active = orig


def test_impronta_sostituita_una_sola_volta():
    """Il segnaposto va sostituito SOLO nella dichiarazione.

    Il server rimpiazza ogni occorrenza di __BUILD__: se il codice confrontasse
    la build con quella stringa letterale, dopo la sostituzione confronterebbe
    la build con se stessa. Il guardiano diventerebbe sempre vero (o sempre
    falso) e l'auto-ricarica non scatterebbe mai.
    """
    import re
    testo = client.get("/").text
    m = re.search(r'const BUILD = "([0-9a-f]+)"', testo)
    assert m, "la dichiarazione della build non e' stata sostituita"
    assert testo.count(m.group(1)) == 1, (
        "l'impronta compare piu' volte: un confronto con il segnaposto e' stato "
        "sostituito e ora e' un confronto della build con se stessa")


def test_sorgente_non_confronta_col_segnaposto():
    """Nel sorgente il segnaposto compare solo nella dichiarazione."""
    sorgente = (main.STATIC_DIR / "index.html").read_text()
    assert sorgente.count("__BUILD__") == 1, (
        "ogni altra occorrenza verrebbe sostituita e renderebbe il confronto inutile")
    assert sorgente.count("__VERSION__") == 1

if __name__ == "__main__":
    test_config_roundtrip_never_leaks_key()
    test_invalid_server_returns_400()
    test_downloads_endpoint_uses_downloads_module()
    test_start_endpoint_passes_forced_server()
    test_start_endpoint_rejects_empty_command()
    test_retry_riusa_comando_memorizzato()
    test_retry_senza_comando_memorizzato_e_404()
    test_retry_campi_obbligatori()
    test_queue_remove_endpoint()
    test_config_salva_max_per_server()
    test_config_rejects_wrong_types()
    test_download_unknown_server_is_404()
    test_missing_body_fields_are_400()
    test_index_is_served()
    test_index_escapes_quotes()
    test_config_not_persisted_when_request_fails()
    test_blank_key_is_ignored()
    test_config_with_only_key_keeps_existing_servers()
    test_start_endpoint_passes_filename()
    test_icons_are_served()
    test_index_links_icons()
    test_pull_streams_file_with_headers()
    test_pull_range_returns_206_partial()
    test_pull_range_open_ended_resumes_to_eof()
    test_pull_range_suffix_returns_last_bytes()
    test_pull_range_beyond_eof_is_416()
    test_pull_multipart_range_falls_back_to_whole_file()
    test_pull_missing_file_is_404()
    test_pull_bad_name_is_400()
    test_parse_range_forms()
    test_autodelete_setting_roundtrip()
    test_pull_autodelete_removes_file_only_when_complete()
    test_pull_autodelete_skipped_on_partial_range()
    test_pull_autodelete_skipped_when_disabled()
    test_autodelete_wrapper_keeps_file_on_disconnect()
    test_pull_sets_ack_cookie_with_headers()
    test_ack_cookie_rejects_injection()
    test_pull_ack_cookie_also_on_range()
    test_index_is_not_cached_and_carries_build()
    test_downloads_endpoint_reports_build()
    test_icons_are_not_cached()
    test_index_mostra_versione_e_impronta()
    test_downloads_endpoint_reports_version()
    test_impronta_sostituita_una_sola_volta()
    test_sorgente_non_confronta_col_segnaposto()
    print("test_api OK")
