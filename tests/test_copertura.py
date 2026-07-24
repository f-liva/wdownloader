"""Copertura dei pull a segmenti e avanzamento mostrato in GUI.

Un download manager chiede il file a pezzi: nessuna singola richiesta consegna
tutto. La copertura tiene l'unione degli intervalli consegnati per (server,
file). Conta due momenti diversi:

  - i byte USCITI dal server (per l'avanzamento): precedono di qualche MB di
    buffer quelli scritti dal client, quindi la percentuale mostrata e' cappata
    a 99 finche' il pull non e' davvero concluso;
  - la CONCLUSIONE del pull, decisa in `_fine_pull` (un BackgroundTask che gira
    dopo che uvicorn ha inviato tutta la risposta, cioe' a connessioni chiuse):
    solo allora la percentuale arriva a 100 e, se l'autodelete e' acceso, il
    file viene cancellato.
"""

import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
os.environ.setdefault("WD_VAR_DIR", tempfile.mkdtemp())

from app import main


def _pulisci():
    main._coperture.clear()


def _inizia(server, file, size):
    main._inizia_copertura(server, file, size)


def _fusi(server, file):
    return main._coperture[(server, file)]["fusi"]


def test_unione_fonde_adiacenti_e_sovrapposti():
    assert main._unisci([], (0, 9)) == [(0, 9)]
    assert main._unisci([(0, 9)], (10, 19)) == [(0, 19)]      # adiacenti
    assert main._unisci([(0, 9)], (5, 19)) == [(0, 19)]       # sovrapposti
    assert main._unisci([(0, 9)], (20, 29)) == [(0, 9), (20, 29)]  # buco
    assert main._unisci([(10, 19)], (0, 9)) == [(0, 19)]      # fuori ordine


def test_registra_ritorna_true_a_copertura_piena():
    _pulisci()
    _inizia("v", "f", 100)
    assert main._registra_segmento("v", "f", 0, 50) is False
    assert main._registra_segmento("v", "f", 50, 50) is True    # bytes completi
    # ...ma il pull non e' concluso finche' _fine_pull non gira
    assert main._coperture[("v", "f")]["flushed"] is False


def test_segmenti_fuori_ordine_completano():
    _pulisci()
    _inizia("v", "f", 100)
    assert main._registra_segmento("v", "f", 60, 40) is False
    assert main._registra_segmento("v", "f", 0, 30) is False
    assert main._registra_segmento("v", "f", 30, 30) is True


def test_buco_non_completa():
    """Il caso pericoloso: byte sufficienti ma non contigui."""
    _pulisci()
    _inizia("v", "f", 100)
    assert main._registra_segmento("v", "f", 0, 40) is False
    assert main._registra_segmento("v", "f", 60, 40) is False
    assert main._registra_segmento("v", "f", 0, 40) is False   # ritentato uguale
    assert _fusi("v", "f") == [(0, 39), (60, 99)]


def test_senza_inizio_il_segmento_si_ignora():
    _pulisci()
    assert main._registra_segmento("v", "f", 0, 50) is False
    assert ("v", "f") not in main._coperture


def test_file_diversi_non_si_mescolano():
    _pulisci()
    for k in [("v", "a", 100), ("v", "b", 100), ("w", "b", 100)]:
        _inizia(*k)
    assert main._registra_segmento("v", "a", 0, 100) is True
    assert main._registra_segmento("v", "b", 0, 50) is False
    assert main._registra_segmento("w", "b", 50, 50) is False   # altro server


def test_segmento_interrotto_conta_solo_i_byte_usciti():
    _pulisci()
    _inizia("v", "f", 100)
    assert main._registra_segmento("v", "f", 0, 30) is False
    assert main._registra_segmento("v", "f", 50, 50) is False   # resta il buco 30..49
    assert main._registra_segmento("v", "f", 30, 20) is True


def test_ripresa_conserva_i_segmenti_gia_presi():
    _pulisci()
    _inizia("v", "f", 100)
    main._registra_segmento("v", "f", 0, 40)
    _inizia("v", "f", 100)                        # ripresa / altro segmento
    assert _fusi("v", "f") == [(0, 39)]
    _inizia("v", "f", 200)                         # file diverso: si riparte
    assert _fusi("v", "f") == []


def test_percentuale_cappata_a_99_finche_non_concluso():
    """I byte usciti precedono il client: mostrare 100% e sparire mentre il
    client e' ancora indietro e' proprio l'inganno da evitare."""
    _pulisci()
    _inizia("v", "f", 200)
    assert main._progresso("v", "f") == {"size": 200, "delivered": 0, "segments": 0,
                                         "done": False, "percent": 0}
    main._registra_segmento("v", "f", 0, 50)
    assert main._progresso("v", "f")["percent"] == 25
    main._registra_segmento("v", "f", 50, 150)         # tutti i byte usciti
    p = main._progresso("v", "f")
    assert p["delivered"] == 200 and p["done"] is False and p["percent"] == 99
    main._fine_pull("v", "f", cancella=False)          # risposta inviata del tutto
    assert main._progresso("v", "f") == {"size": 200, "delivered": 200, "segments": 1,
                                         "done": True, "percent": 100}


def test_fine_pull_cancella_solo_a_connessioni_chiuse_e_copertura_piena():
    _pulisci()
    cancellati = []
    orig = main.downloads.delete_file
    main.downloads.delete_file = lambda s, f: cancellati.append((s, f))
    try:
        _inizia("v", "f", 100)                     # pending 1
        main._registra_segmento("v", "f", 0, 100)  # copertura piena
        main._fine_pull("v", "f", cancella=True)   # pending 0 + piena -> cancella
        assert cancellati == [("v", "f")]
        assert main._coperture[("v", "f")]["flushed"] is True
    finally:
        main.downloads.delete_file = orig


def test_fine_pull_non_cancella_se_una_connessione_resta_aperta():
    """Due segmenti in parallelo: finche' uno e' aperto non si conclude."""
    _pulisci()
    cancellati = []
    orig = main.downloads.delete_file
    main.downloads.delete_file = lambda s, f: cancellati.append((s, f))
    try:
        _inizia("v", "f", 100)                     # pending 1
        _inizia("v", "f", 100)                     # pending 2
        main._registra_segmento("v", "f", 0, 100)  # copertura piena
        main._fine_pull("v", "f", cancella=True)   # pending 1: non ancora
        assert cancellati == [] and main._coperture[("v", "f")]["flushed"] is False
        main._fine_pull("v", "f", cancella=True)   # pending 0: ora si'
        assert cancellati == [("v", "f")]
    finally:
        main.downloads.delete_file = orig


def test_fine_pull_non_cancella_se_copertura_incompleta():
    """Connessione chiusa ma file preso solo a meta' (client scollegato)."""
    _pulisci()
    cancellati = []
    orig = main.downloads.delete_file
    main.downloads.delete_file = lambda s, f: cancellati.append((s, f))
    try:
        _inizia("v", "f", 100)
        main._registra_segmento("v", "f", 0, 40)   # solo 40 su 100
        main._fine_pull("v", "f", cancella=True)
        assert cancellati == [] and main._coperture[("v", "f")]["flushed"] is False
    finally:
        main.downloads.delete_file = orig


def test_fine_pull_non_cancella_se_autodelete_spento():
    _pulisci()
    cancellati = []
    orig = main.downloads.delete_file
    main.downloads.delete_file = lambda s, f: cancellati.append((s, f))
    try:
        _inizia("v", "f", 100)
        main._registra_segmento("v", "f", 0, 100)
        main._fine_pull("v", "f", cancella=False)
        assert cancellati == []
        assert main._progresso("v", "f")["done"] is True     # concluso comunque
    finally:
        main.downloads.delete_file = orig


def test_traccia_pull_conta_ma_non_conclude():
    """Il generatore registra i byte per l'avanzamento, ma non conclude ne'
    cancella: quello spetta a _fine_pull."""
    _pulisci()
    cancellati = []
    orig = main.downloads.delete_file
    main.downloads.delete_file = lambda s, f: cancellati.append((s, f))
    try:
        _inizia("v", "f", 100)
        list(main._traccia_pull(iter([b"x" * 60, b"x" * 40]), 0, "v", "f"))
        assert _fusi("v", "f") == [(0, 99)]
        assert cancellati == [], "il generatore non deve cancellare"
        assert main._coperture[("v", "f")]["flushed"] is False
    finally:
        main.downloads.delete_file = orig


def test_conteggio_non_dipende_dalla_finalizzazione():
    """Se il generatore non viene mai chiuso, i byte gia' consegnati restano
    registrati: uvicorn abbandona il generatore sincrono nel threadpool senza
    eseguirne il `finally`, quindi il conteggio deve avvenire man mano."""
    _pulisci()
    _inizia("v", "f", 200)
    g = main._traccia_pull(iter([b"a" * 40, b"b" * 40]), 0, "v", "f")
    next(g)
    next(g)                       # ripreso: il primo blocco e' confermato
    del g                         # abbandonato, nessun close() esplicito
    assert _fusi("v", "f") == [(0, 39)]


def test_endpoint_progresso():
    _pulisci()
    from fastapi.testclient import TestClient
    client = TestClient(main.app)

    r = client.get("/api/pull-progress", params={"server": "v", "file": "assente"})
    assert r.json() == {"active": False}

    _inizia("v", "f", 100)
    main._registra_segmento("v", "f", 0, 40)
    r = client.get("/api/pull-progress", params={"server": "v", "file": "f"})
    assert r.json() == {"active": True, "size": 100, "delivered": 40,
                        "segments": 1, "done": False, "percent": 40}


def _fake_srv(dim):
    """Stub condivisi per la rotta /api/pull su un file da `dim` byte."""
    stat = lambda s, f: (dim, f)

    def stream(s, f, start=0, length=None):
        return iter([b"z" * (length if length is not None else dim)])
    return stat, stream


def test_rotta_pull_cancella_a_fine_segmenti():
    """Quattro Range fuori ordine come un download manager; la cancellazione
    scatta col BackgroundTask dell'ultima risposta (eseguito dal TestClient)."""
    _pulisci()
    from fastapi.testclient import TestClient

    DIM = 400
    cancellati = []
    stat, stream = _fake_srv(DIM)
    orig = (main.downloads.stat_download, main.downloads.stream_download,
            main.downloads.delete_file, main.config.get_autodelete)
    main.downloads.stat_download, main.downloads.stream_download = stat, stream
    main.downloads.delete_file = lambda s, f: cancellati.append(f)
    main.config.get_autodelete = lambda: True
    try:
        client = TestClient(main.app)
        segmenti = [(200, 299), (0, 99), (300, 399), (100, 199)]
        for i, (a, b) in enumerate(segmenti):
            r = client.get("/api/pull", params={"server": "v", "file": "f.rar"},
                           headers={"Range": f"bytes={a}-{b}"})
            assert r.status_code == 206 and len(r.content) == b - a + 1
            atteso = [] if i < len(segmenti) - 1 else ["f.rar"]
            assert cancellati == atteso, f"dopo {i+1} segmenti: {cancellati}"
    finally:
        (main.downloads.stat_download, main.downloads.stream_download,
         main.downloads.delete_file, main.config.get_autodelete) = orig


def test_rotta_pull_senza_range_completa_cancella():
    _pulisci()
    from fastapi.testclient import TestClient

    cancellati = []
    stat, stream = _fake_srv(100)
    orig = (main.downloads.stat_download, main.downloads.stream_download,
            main.downloads.delete_file, main.config.get_autodelete)
    main.downloads.stat_download, main.downloads.stream_download = stat, stream
    main.downloads.delete_file = lambda s, f: cancellati.append(f)
    main.config.get_autodelete = lambda: True
    try:
        r = TestClient(main.app).get("/api/pull", params={"server": "v", "file": "f.rar"})
        assert r.status_code == 200 and len(r.content) == 100
        assert cancellati == ["f.rar"]
    finally:
        (main.downloads.stat_download, main.downloads.stream_download,
         main.downloads.delete_file, main.config.get_autodelete) = orig


def test_rotta_pull_non_cancella_se_autodelete_spento():
    _pulisci()
    from fastapi.testclient import TestClient

    cancellati = []
    stat, stream = _fake_srv(100)
    orig = (main.downloads.stat_download, main.downloads.stream_download,
            main.downloads.delete_file, main.config.get_autodelete)
    main.downloads.stat_download, main.downloads.stream_download = stat, stream
    main.downloads.delete_file = lambda s, f: cancellati.append(f)
    main.config.get_autodelete = lambda: False
    try:
        client = TestClient(main.app)
        r = client.get("/api/pull", params={"server": "v", "file": "f.rar"},
                       headers={"Range": "bytes=0-99"})
        assert r.status_code == 206
        assert cancellati == []
        # avanzamento tracciato comunque, anche con autodelete spento
        assert main._progresso("v", "f.rar")["delivered"] == 100
    finally:
        (main.downloads.stat_download, main.downloads.stream_download,
         main.downloads.delete_file, main.config.get_autodelete) = orig


if __name__ == "__main__":
    for nome, fn in sorted(globals().items()):
        if nome.startswith("test_"):
            fn()
    print("test_copertura OK")
