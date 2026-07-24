"""La versione mostrata nella GUI deve coincidere con quella del pacchetto.

Il numero vive in tre file diversi (VERSION, package.yml, lzc-manifest.yml) e
l'immagine ne vede solo uno: senza questo controllo potrebbero divergere e la
GUI mostrerebbe una versione che non e' quella installata.
"""

import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

ROOT = pathlib.Path(__file__).resolve().parents[1]
LZC = ROOT / "wdownloader-lzc"


def _campo(percorso, chiave):
    testo = percorso.read_text()
    m = re.search(rf"^{chiave}:\s*(.+)$", testo, re.M)
    assert m, f"{chiave} non trovato in {percorso.name}"
    return m.group(1).strip().strip("'\"")


def test_le_tre_versioni_coincidono():
    atteso = (ROOT / "VERSION").read_text().strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", atteso), f"formato inatteso: {atteso!r}"
    assert _campo(LZC / "package.yml", "version") == atteso
    assert _campo(LZC / "lzc-manifest.yml", "version") == atteso


def test_immagine_riferita_alla_stessa_versione():
    atteso = (ROOT / "VERSION").read_text().strip()
    manifest = (LZC / "lzc-manifest.yml").read_text()
    m = re.search(r"image:\s*docker\.io/fliva/wdownloader:(\S+)", manifest)
    assert m, "riferimento all'immagine non trovato nel manifest"
    assert m.group(1) == atteso, f"il manifest punta a {m.group(1)}, non a {atteso}"


def test_la_versione_e_nel_contesto_di_build():
    """VERSION deve finire nell'immagine, altrimenti l'app mostrerebbe '?'."""
    assert "COPY VERSION" in (ROOT / "docker" / "Dockerfile").read_text()
    escluse = (ROOT / ".dockerignore").read_text().splitlines()
    assert "VERSION" not in [r.strip() for r in escluse]


def test_app_legge_la_versione():
    from app.main import VERSION
    assert VERSION == (ROOT / "VERSION").read_text().strip()
    assert VERSION != "?"


if __name__ == "__main__":
    test_le_tre_versioni_coincidono()
    test_immagine_riferita_alla_stessa_versione()
    test_la_versione_e_nel_contesto_di_build()
    test_app_legge_la_versione()
    print("test_version OK")
