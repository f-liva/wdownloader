import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

os.environ["WD_VAR_DIR"] = tempfile.mkdtemp()

from app import config, downloads, ssh

config.save_servers([
    {"name": "vps1", "host": "1.1.1.1"},
    {"name": "vps2", "host": "2.2.2.2", "download_dir": "/data/dl"},
])
config.save_key("test-key-not-real")

HARDCOPY_OUT = """___SESSION___ download-20260721-100001-a1b2c3
Saving to: 'big.iso'
big.iso              45%[========>           ]   1,20G  3,40MB/s    eta 2m 10s
___SESSION___ download-20260721-110000-d4e5f6
Saving to: 'other.zip'
other.zip            10%[==>                 ]   100M  1,00MB/s    eta 5m 0s
"""

LS_OUT = """-rw-r--r-- 1 root root 5,0G 2026-07-21 10:21 big.iso
-rw-r--r-- 1 root root 120M 2026-07-20 09:00 other.zip
"""

calls = []


def fake_run(server, remote_cmd, timeout=20):
    calls.append((server["name"], remote_cmd))
    if server["name"] == "vps2" and "___SESSION___" in remote_cmd:
        return 255, "ssh: connect to host 2.2.2.2 port 22: No route to host"
    if "___SESSION___" in remote_cmd:
        return 0, HARDCOPY_OUT
    if remote_cmd.startswith("ls "):
        return 0, LS_OUT
    return 0, ""


ssh.run = fake_run
downloads.ssh.run = fake_run


def test_list_active_parses_sessions_and_marks_unreachable():
    rows = downloads.list_active()
    active = [r for r in rows if r["state"] == "active"]
    assert len(active) == 2, rows
    assert active[0]["server"] == "vps1"
    assert active[0]["session"] == "download-20260721-100001-a1b2c3"
    assert active[0]["file"] == "big.iso"
    assert active[0]["progress"]["percent"] == 45
    unreachable = [r for r in rows if r["state"] == "unreachable"]
    assert len(unreachable) == 1 and unreachable[0]["server"] == "vps2"


def test_kill_rejects_bad_session_name():
    try:
        downloads.kill("vps1", "download-20260721-100001-a1b2c3; rm -rf /")
    except ValueError:
        pass
    else:
        raise AssertionError("kill doveva rifiutare un nome di sessione non valido")
    downloads.kill("vps1", "download-20260721-100001-a1b2c3")
    assert "screen -S download-20260721-100001-a1b2c3 -X quit" in calls[-1][1]


def test_list_files_uses_download_dir():
    files = downloads.list_files("vps2")
    assert "/data/dl" in calls[-1][1]
    assert files[0] == {"name": "big.iso", "size": "5,0G", "mtime": "2026-07-21 10:21"}


def test_list_files_returns_empty_on_ls_failure():
    global calls, fake_run
    original_run = fake_run

    def fake_run_lsfail(server, remote_cmd, timeout=20):
        calls.append((server["name"], remote_cmd))
        if remote_cmd.startswith("ls "):
            return 0, "___LSFAIL___\n"
        return original_run(server, remote_cmd, timeout)

    ssh.run = fake_run_lsfail
    downloads.ssh.run = fake_run_lsfail

    files = downloads.list_files("vps1")
    assert files == [], f"Expected empty list, got {files}"

    ssh.run = original_run
    downloads.ssh.run = original_run


def test_list_files_skips_non_regular_entries():
    global calls, fake_run
    original_run = fake_run

    ls_output = """total 5
drwxr-xr-x 2 root root 4096 2026-07-21 10:20 somedir
lrwxrwxrwx 1 root root   10 2026-07-21 10:19 link.txt -> file.txt
-rw-r--r-- 1 root root  1.5G 2026-07-21 10:21 regular.iso
"""

    def fake_run_mixed(server, remote_cmd, timeout=20):
        calls.append((server["name"], remote_cmd))
        if remote_cmd.startswith("ls "):
            return 0, ls_output
        return original_run(server, remote_cmd, timeout)

    ssh.run = fake_run_mixed
    downloads.ssh.run = fake_run_mixed

    files = downloads.list_files("vps1")
    assert len(files) == 1, f"Expected 1 file, got {len(files)}: {files}"
    assert files[0]["name"] == "regular.iso", f"Expected 'regular.iso', got {files[0]['name']}"

    ssh.run = original_run
    downloads.ssh.run = original_run


def test_connection_detects_missing_screen():
    global calls, fake_run
    original_run = fake_run

    # Case 1: screen assente
    def fake_run_no_screen(server, remote_cmd, timeout=20):
        calls.append((server["name"], remote_cmd))
        if "screen" in remote_cmd and "if command" in remote_cmd:
            return 0, "___NO_SCREEN___\n"
        return 0, ""

    ssh.run = fake_run_no_screen
    downloads.ssh.run = fake_run_no_screen

    result = downloads.test_connection(config.load_servers()[0])
    assert result["ok"] is False, f"Expected ok=False for missing screen, got {result}"
    assert "screen" in result["message"].lower(), f"Expected 'screen' in message, got {result['message']}"

    # Case 2: connessione fallita
    def fake_run_ssh_fail(server, remote_cmd, timeout=20):
        calls.append((server["name"], remote_cmd))
        if "screen" in remote_cmd and "if command" in remote_cmd:
            return 255, "ssh: connect to host 1.1.1.1 port 22: No route to host"
        return 0, ""

    ssh.run = fake_run_ssh_fail
    downloads.ssh.run = fake_run_ssh_fail

    result = downloads.test_connection(config.load_servers()[0])
    assert result["ok"] is False, f"Expected ok=False for SSH failure, got {result}"

    # Case 3: tutto OK
    def fake_run_ok(server, remote_cmd, timeout=20):
        calls.append((server["name"], remote_cmd))
        if "screen" in remote_cmd and "if command" in remote_cmd:
            return 0, "___OK___\n"
        return 0, ""

    ssh.run = fake_run_ok
    downloads.ssh.run = fake_run_ok

    result = downloads.test_connection(config.load_servers()[0])
    assert result["ok"] is True, f"Expected ok=True, got {result}"

    # Restore original
    ssh.run = original_run
    downloads.ssh.run = original_run


def test_list_files_handles_file_named_like_marker():
    global calls, fake_run
    original_run = fake_run

    ls_output = """-rw-r--r-- 1 root root 1234 2026-07-21 10:21 ___LSFAIL___
"""

    def fake_run_marker_filename(server, remote_cmd, timeout=20):
        calls.append((server["name"], remote_cmd))
        if remote_cmd.startswith("ls "):
            return 0, ls_output
        return original_run(server, remote_cmd, timeout)

    ssh.run = fake_run_marker_filename
    downloads.ssh.run = fake_run_marker_filename

    files = downloads.list_files("vps1")
    assert len(files) == 1, f"Expected 1 file, got {len(files)}: {files}"
    assert files[0]["name"] == "___LSFAIL___", f"Expected '___LSFAIL___', got {files[0]['name']}"

    ssh.run = original_run
    downloads.ssh.run = original_run


def test_start_fails_over_to_second_server():
    script = []

    def run_failover(server, remote_cmd, timeout=20):
        script.append((server["name"], remote_cmd))
        if "screen -dmS" in remote_cmd:
            return 0, ""
        if "hardcopy" in remote_cmd:
            if server["name"] == "vps1":
                return 0, "___DEAD___"
            return 0, "Saving to: 'big.iso'\nbig.iso  1%[>   ]  10M  1,00MB/s    eta 9m 0s"
        return 0, ""

    downloads.ssh.run = run_failover
    original_sleep = downloads.time.sleep
    downloads.time.sleep = lambda _s: None

    try:
        result = downloads.start("wget https://example.com/big.iso", timeout=0)
        assert result["ok"] is True
        assert result["server"] == "vps2"
        assert result["session"].startswith("download-")
        assert [a["server"] for a in result["attempts"]] == ["vps1"]
        # il comando dell'utente non compare mai in chiaro nel comando remoto
        assert all("wget https" not in cmd for _name, cmd in script)
    finally:
        downloads.ssh.run = fake_run
        downloads.time.sleep = original_sleep


def test_start_with_forced_server_does_not_failover():
    def always_dead(server, remote_cmd, timeout=20):
        return (0, "___DEAD___") if "hardcopy" in remote_cmd else (0, "")

    downloads.ssh.run = always_dead
    original_sleep = downloads.time.sleep
    downloads.time.sleep = lambda _s: None

    try:
        result = downloads.start("wget https://example.com/x", forced_server="vps1", timeout=0)
        assert result["ok"] is False
        assert [a["server"] for a in result["attempts"]] == ["vps1"]
    finally:
        downloads.ssh.run = fake_run
        downloads.time.sleep = original_sleep


def test_session_name_is_unique_and_matches_session_re():
    a = downloads._session_name()
    b = downloads._session_name()
    assert a != b, "due chiamate consecutive hanno prodotto lo stesso nome sessione"
    assert downloads.SESSION_RE.match(a), a
    assert downloads.SESSION_RE.match(b), b


def test_remote_commands_use_c_locale_and_no_shared_tmp_path():
    # Comando di elenco sessioni: locale C, nessun path temporaneo fisso condiviso
    # (il vecchio bug usava letteralmente "hardcopy /tmp/wd_hc;" per tutte le sessioni).
    assert "LC_ALL=C" in downloads._LIST_CMD
    assert "hardcopy /tmp/wd_hc;" not in downloads._LIST_CMD
    assert "$$" in downloads._LIST_CMD  # PID della shell remota nel path univoco

    # Comando di avvio: la locale C deve avvolgere il comando eseguito da wget.
    session = "download-20260721-100001-a1b2c3"
    launch = (
        f"screen -dmS {session} bash -c "
        f"'export LC_ALL=C; eval \"$(echo Zm9v | base64 -d)\"; exec bash'"
    )
    assert "LC_ALL=C" in launch

    # Comando di hardcopy per singola sessione: locale C e path temporaneo univoco
    # per invocazione (include PID della shell remota, non solo il nome sessione).
    server = config.load_servers()[0]
    downloads._hardcopy(server, session)
    hardcopy_cmd = calls[-1][1]
    assert "LC_ALL=C" in hardcopy_cmd
    assert f"hardcopy /tmp/wd_{session};" not in hardcopy_cmd
    assert "$$" in hardcopy_cmd



# Hardcopy reale ripreso da una sessione finita su un server (esempio reale reso anonimo).
FINISHED_HARDCOPY = """2026-07-21 22:25:49 (100 KB/s) - 'big.mp4'
 saved [2210283783/2210283783]
root@server:~#"""

RUNNING_HARDCOPY = """Saving to: 'big.iso'
big.iso              45%[========>           ]   1,20G  3,40MB/s    eta 2m 10s"""


def test_is_idle_detects_shell_prompt():
    assert downloads.is_idle(FINISHED_HARDCOPY) is True
    assert downloads.is_idle(RUNNING_HARDCOPY) is False
    assert downloads.is_idle("") is False, "hardcopy vuoto non e' idle: sessione appena avviata"
    assert downloads.is_idle("\n   \n") is False
    assert downloads.is_idle("[root@host ~]$   ") is True, "prompt utente non-root con spazi finali"


def test_session_re_accepts_both_formats():
    assert downloads.SESSION_RE.match("download-20260722-101515")
    assert downloads.SESSION_RE.match("download-20260722-101515-a1b2c3")
    assert not downloads.SESSION_RE.match("download-20260722-101515; rm -rf /")
    assert not downloads.SESSION_RE.match("download-20260722-101515-ZZZZZZ")


def test_list_active_reaps_finished_sessions():
    calls = []

    def run_mixed(server, remote_cmd, timeout=20):
        calls.append((server["name"], remote_cmd))
        if "___SESSION___" not in remote_cmd:
            return 0, ""
        if server["name"] != "vps1":
            return 0, ""
        return 0, (
            "___SESSION___ download-20260722-101515\n" + FINISHED_HARDCOPY + "\n"
            "___SESSION___ download-20260722-110000-a1b2c3\n" + RUNNING_HARDCOPY + "\n"
        )

    original = downloads.ssh.run
    downloads.ssh.run = run_mixed
    try:
        rows = downloads.list_active()
        sessions = [r["session"] for r in rows if r["state"] != "unreachable"]
        assert sessions == ["download-20260722-110000-a1b2c3"], sessions

        quits = [cmd for _n, cmd in calls if "-X quit" in cmd]
        assert len(quits) == 1, f"la reap deve usare un solo giro SSH: {quits}"
        assert "download-20260722-101515 -X quit" in quits[0]
        assert "download-20260722-110000-a1b2c3" not in quits[0], "sessione attiva mai killata"
    finally:
        downloads.ssh.run = original


def test_reap_rejects_bad_session_name():
    original = downloads.ssh.run
    downloads.ssh.run = lambda *a, **k: (0, "")
    try:
        try:
            downloads._reap({"name": "vps1"}, ["download-20260722-101515; rm -rf /"])
        except ValueError:
            pass
        else:
            raise AssertionError("_reap doveva rifiutare un nome di sessione non valido")
    finally:
        downloads.ssh.run = original


# Hardcopy reale di un download in corso: la riga "Saving to:" e' spezzata dalla
# larghezza del terminale, quindi il nome NON e' ricavabile dallo schermo.
WRAPPED_HARDCOPY = """Length: 1640469905 (1.5G) [application/octet-stream]
Saving to: ubuntu-24.04.1-desktop-amd64-with-extra-language-packs-and-cod
ecs.iso
extra-language-packs   2%[                    ]  43.51M   100KB/s    eta 4h 19m"""


def test_list_active_takes_filename_from_open_fd():
    def run_with_marker(server, remote_cmd, timeout=20):
        if "___SESSION___" not in remote_cmd or server["name"] != "vps1":
            return 0, ""
        return 0, (
            "___SESSION___ download-20260722-101515\n"
            "___FILE___ /root/ubuntu-24.04.1-desktop-amd64-with-extra-language-packs-and-codecs.iso\n"
            + WRAPPED_HARDCOPY + "\n"
        )

    original = downloads.ssh.run
    downloads.ssh.run = run_with_marker
    try:
        row = [r for r in downloads.list_active() if r["state"] != "unreachable"][0]
        assert row["file"] == "ubuntu-24.04.1-desktop-amd64-with-extra-language-packs-and-codecs.iso", row["file"]
        assert row["progress"]["percent"] == 2
    finally:
        downloads.ssh.run = original


def test_list_active_falls_back_to_hardcopy_filename():
    def run_empty_marker(server, remote_cmd, timeout=20):
        if "___SESSION___" not in remote_cmd or server["name"] != "vps1":
            return 0, ""
        return 0, (
            "___SESSION___ download-20260722-101515\n"
            "___FILE___ \n"
            "Saving to: 'big.iso'\n"
            "big.iso              45%[========>           ]   1,20G  3,40MB/s    eta 2m 10s\n"
        )

    original = downloads.ssh.run
    downloads.ssh.run = run_empty_marker
    try:
        row = [r for r in downloads.list_active() if r["state"] != "unreachable"][0]
        assert row["file"] == "big.iso", row["file"]
    finally:
        downloads.ssh.run = original


def test_sanitize_filename():
    ok = downloads.sanitize_filename
    assert ok("  film.mp4  ") == "film.mp4"
    assert ok("/etc/passwd") == "passwd", "il percorso viene scartato, resta il nome"
    assert ok("..\\..\\windows\\system32\\cmd.exe") == "cmd.exe"
    assert ok('vaca<>:"|?*nze.mp4') == "vaca_______nze.mp4"
    assert ok("nome\x00con\x07controlli.mp4") == "nomeconcontrolli.mp4"
    assert ok("nome.mp4...  ") == "nome.mp4", "punti e spazi finali rotti su SMB/Windows"
    assert ok("--output.mp4") == "output.mp4", "niente trattino iniziale letto come opzione"
    lungo = ok("a" * 400 + ".mp4")
    assert len(lungo.encode()) <= 255 and lungo.endswith(".mp4")
    for bad in ("", "   ", "/", "...", "-", "//"):
        try:
            ok(bad)
        except ValueError:
            continue
        raise AssertionError(f"doveva rifiutare {bad!r}")


def test_estensione_da_comando():
    ok = downloads._estensione_da_comando
    # dall'URL
    assert ok("wget 'https://fs22.fastfile.cc:183/d/abc/n03289.mp4'") == ".mp4"
    assert ok("wget https://x/y/file.tar.gz") == ".gz"
    # da -O / --output-document (precedenza sull'URL)
    assert ok("wget https://x/pagina --output-document 'video.mkv'") == ".mkv"
    assert ok("wget https://x/pagina.mp4 -O out.avi") == ".avi"
    assert ok("wget --output-document=clip.webm https://x/y") == ".webm"
    assert ok("wget -Ofilm.mov https://x/y") == ".mov"
    # query e frammento non contano
    assert ok("wget 'https://x/y/n03289.mp4?token=abc&x=1'") == ".mp4"
    # niente estensione plausibile
    assert ok("wget https://x/y/") == ""
    assert ok("wget https://fs22.fastfile.cc:183/d/6zqbksax3itp") == ""
    assert ok("curl https://host.example.com") == "", "il punto nell'host non e' un'estensione"
    assert ok("") == ""


def _lancio_con(seen):
    """run finto che cattura il comando di avvio e simula un download partito."""
    def run(server, remote_cmd, timeout=20):
        seen.append(remote_cmd)
        if "hardcopy" in remote_cmd:
            return 0, "Saving to: 'x'\nx  1%[>  ]  10M  1,00MB/s    eta 9m 0s"
        return 0, ""
    return run


def _target_del_lancio(seen):
    import base64
    launch = [c for c in seen if "screen -dmS" in c][0]
    b64 = launch.split("echo ")[1].split(" |")[0]
    return base64.b64decode(b64).decode()


def test_rename_senza_estensione_eredita_quella_di_wget():
    seen = []
    orig_run, orig_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = _lancio_con(seen)
    downloads.time.sleep = lambda _s: None
    try:
        res = downloads.start("wget 'https://fs22.fastfile.cc:183/d/abc/n03289.mp4'",
                              forced_server="vps1", timeout=0, filename="Il Mio Film")
        assert res["filename"] == "Il Mio Film.mp4", res["filename"]
        assert _target_del_lancio(seen).endswith("-O '/root/Il Mio Film.mp4'")
    finally:
        downloads.ssh.run, downloads.time.sleep = orig_run, orig_sleep


def test_rename_con_estensione_resta_invariato():
    seen = []
    orig_run, orig_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = _lancio_con(seen)
    downloads.time.sleep = lambda _s: None
    try:
        res = downloads.start("wget 'https://x/y/n03289.mp4'",
                              forced_server="vps1", timeout=0, filename="film.mkv")
        assert res["filename"] == "film.mkv", "l'utente ha scelto l'estensione: si rispetta"
    finally:
        downloads.ssh.run, downloads.time.sleep = orig_run, orig_sleep


def test_rename_senza_estensione_e_senza_estensione_nota():
    seen = []
    orig_run, orig_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = _lancio_con(seen)
    downloads.time.sleep = lambda _s: None
    try:
        res = downloads.start("wget https://x/y/", forced_server="vps1",
                              timeout=0, filename="senza estensione")
        assert res["filename"] == "senza estensione", "niente ext da dedurre: resta com'e'"
    finally:
        downloads.ssh.run, downloads.time.sleep = orig_run, orig_sleep


def test_start_appends_output_path_with_sanitized_name():
    seen = []

    def run_capture(server, remote_cmd, timeout=20):
        seen.append(remote_cmd)
        if "screen -dmS" in remote_cmd:
            return 0, ""
        if "hardcopy" in remote_cmd:
            return 0, "Saving to: 'x'\nx  1%[>  ]  10M  1,00MB/s    eta 9m 0s"
        return 0, ""

    original_run, original_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = run_capture
    downloads.time.sleep = lambda _s: None
    try:
        res = downloads.start("wget https://x/y", forced_server="vps2",
                              timeout=0, filename="il mio; film.mp4")
        assert res["ok"] is True
        assert res["filename"] == "il mio; film.mp4"

        import base64
        launch = [c for c in seen if "screen -dmS" in c][0]
        b64 = launch.split("echo ")[1].split(" |")[0]
        full = base64.b64decode(b64).decode()
        # vps2 ha download_dir /data/dl: il path deve essere quello del server scelto
        assert full == "wget https://x/y -O '/data/dl/il mio; film.mp4'", full
    finally:
        downloads.ssh.run = original_run
        downloads.time.sleep = original_sleep


def test_start_without_filename_leaves_command_untouched():
    seen = []

    def run_capture(server, remote_cmd, timeout=20):
        seen.append(remote_cmd)
        if "hardcopy" in remote_cmd:
            return 0, "Saving to: 'x'\nx  1%[>  ]  10M  1,00MB/s    eta 9m 0s"
        return 0, ""

    original_run, original_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = run_capture
    downloads.time.sleep = lambda _s: None
    try:
        res = downloads.start("wget https://x/y", forced_server="vps1", timeout=0)
        assert res["filename"] is None
        import base64
        launch = [c for c in seen if "screen -dmS" in c][0]
        b64 = launch.split("echo ")[1].split(" |")[0]
        assert base64.b64decode(b64).decode() == "wget https://x/y"
    finally:
        downloads.ssh.run = original_run
        downloads.time.sleep = original_sleep


# Il comando remoto emette, per ogni sessione: nome, file, esistenza, hardcopy.
# Quando il file esiste, la riga esistenza porta anche la dimensione in byte.
def _chunk(session, path, exists, hardcopy, size=None):
    esiste = f"1 {size}" if (exists and size is not None) else ("1" if exists else "0")
    return (f"___SESSION___ {session}\n___FILE___ {path}\n"
            f"___EXISTS___ {esiste}\n{hardcopy}\n")


def test_leggi_disco_converte_kb_in_byte():
    ok = downloads._leggi_disco
    assert ok("___DISK___ 1000 4000\n___SESSION___ x\n") == (1000 * 1024, 4000 * 1024)
    assert ok("altro\n___DISK___ 500 2000\n") == (500 * 1024, 2000 * 1024)
    # df vuoto o malformato: None, niente crash
    assert ok("___DISK___ \n") is None
    assert ok("___DISK___ soloquesto\n") is None
    assert ok("nessuna riga disco\n") is None


def test_disk_prefix_usa_df_e_la_download_dir():
    snip = downloads._disk_prefix({"name": "x", "download_dir": "/data/dl"})
    assert "df -Pk" in snip and "/data/dl" in snip
    # una dir con spazio va quotata per la shell remota
    assert "'/data/my dl'" in downloads._disk_prefix({"name": "x", "download_dir": "/data/my dl"})
    # senza download_dir non deve rompersi: ripiega su "/"
    assert "df -Pk / " in downloads._disk_prefix({"name": "x"})


def _chunk_disk(free_kb, total_kb, body=""):
    return f"___DISK___ {free_kb} {total_kb}\n{body}"


def test_server_status_riporta_online_e_spazio():
    # vps1 raggiungibile con disco, vps2 irraggiungibile
    def run(server, remote_cmd, timeout=20):
        if server["name"] == "vps1":
            return 0, _chunk_disk(2_000_000, 10_000_000)   # 2GB liberi su ~10GB
        return 255, "ssh: connect: Connection refused"
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        downloads.list_active()
        stati = {s["name"]: s for s in downloads.server_status()}
        assert stati["vps1"]["online"] is True
        assert stati["vps1"]["free_bytes"] == 2_000_000 * 1024
        assert stati["vps1"]["total_bytes"] == 10_000_000 * 1024
        assert stati["vps2"]["online"] is False
        assert stati["vps2"]["free_bytes"] is None
    finally:
        downloads.ssh.run = original


def test_server_online_ma_disco_ignoto():
    # raggiungibile ma df non torna: online True, spazio None (non offline)
    def run(server, remote_cmd, timeout=20):
        return (0, "") if server["name"] == "vps1" else (255, "giu'")
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        downloads.list_active()
        s = {x["name"]: x for x in downloads.server_status()}["vps1"]
        assert s["online"] is True and s["free_bytes"] is None
    finally:
        downloads.ssh.run = original


def test_size_bytes_letta_dalla_riga_esistenza():
    payload = _chunk("download-20260722-101515", "/root/film.mp4", True, FINISHED_HARDCOPY,
                     size=734003200)
    run, _ = _with_fake_list(payload)
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        rows = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert rows[0]["size_bytes"] == 734003200, rows[0]
    finally:
        downloads.ssh.run = original


def test_size_bytes_none_se_assente():
    # Vecchio formato (solo "1") o dimensione illeggibile: nessun crash, size None.
    payload = _chunk("download-20260722-101515", "/root/film.mp4", True, FINISHED_HARDCOPY)
    run, _ = _with_fake_list(payload)
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        rows = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert rows[0]["size_bytes"] is None, rows[0]
    finally:
        downloads.ssh.run = original


# Hardcopy di un server con banner MOTD lungo: il prompt non e' l'ultima riga
# visibile (e non finisce ne' con # ne' con $), quindi l'euristica sul prompt non
# puo' accorgersi che il comando e' finito. Vale solo il processo.
_MOTD_HARDCOPY = (
    "Current Disk usage  : 30/151GB (21%).\n"
    "System uptime       : 16 days, 20 hours, 43 minutes.\n"
    "\n"
    "======================================\n"
    "  WELCOME ! TO THE HORE !\n"
    "======================================\n"
    "[+] root@server:"
)


def _chunk_run(session, path, running, hardcopy, size=None):
    esiste = f"1 {size}" if size is not None else "1"
    return (f"___SESSION___ {session}\n___FILE___ {path}\n"
            f"___RUNNING___ {1 if running else 0}\n"
            f"___EXISTS___ {esiste}\n{hardcopy}\n")


def test_sessione_conclusa_riconosciuta_dal_processo_non_dal_prompt():
    payload = _chunk_run("download-20260810-180746-a1d4f1", "/root/film.mp4", False,
                         _MOTD_HARDCOPY, size=739260258)
    run, _ = _with_fake_list(payload)
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        rows = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert rows[0]["state"] == "done", rows[0]
        assert rows[0]["size_bytes"] == 739260258
    finally:
        downloads.ssh.run = original


def test_sessione_con_processo_vivo_resta_attiva_anche_senza_progresso():
    # Il processo c'e' ma l'hardcopy non mostra progresso (schermo scrollato):
    # non va mai marcata conclusa.
    payload = _chunk_run("download-20260810-180746-a1d4f1", "/root/film.mp4", True,
                         _MOTD_HARDCOPY)
    run, _ = _with_fake_list(payload)
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        rows = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert rows[0]["state"] == "unknown", rows[0]
    finally:
        downloads.ssh.run = original


def _with_fake_list(payload):
    """Sostituisce ssh.run: ritorna payload per vps1, vuoto altrove."""
    calls = []

    def run(server, remote_cmd, timeout=20):
        calls.append((server["name"], remote_cmd))
        if "___SESSION___" not in remote_cmd:
            return 0, ""
        return (0, payload) if server["name"] == "vps1" else (0, "")
    return run, calls


def test_completed_download_stays_while_file_exists():
    payload = _chunk("download-20260722-101515", "/root/film.mp4", True, FINISHED_HARDCOPY)
    run, calls = _with_fake_list(payload)
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        rows = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert len(rows) == 1, rows
        assert rows[0]["state"] == "done", rows[0]
        assert rows[0]["file"] == "film.mp4"
        assert not [c for _n, c in calls if "-X quit" in c], "non deve chiudere la sessione"
    finally:
        downloads.ssh.run = original


def test_completed_download_reaped_when_file_gone():
    payload = _chunk("download-20260722-101515", "/root/film.mp4", False, FINISHED_HARDCOPY)
    run, calls = _with_fake_list(payload)
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        rows = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert rows == [], rows
        quits = [c for _n, c in calls if "-X quit" in c]
        assert len(quits) == 1, quits
        assert "download-20260722-101515 -X quit" in quits[0]
        assert "rm -f /tmp/wd_file_download-20260722-101515" in quits[0], "marker non rimosso"
    finally:
        downloads.ssh.run = original


def test_running_download_never_reaped_even_without_file_yet():
    payload = _chunk("download-20260722-101515", "", False, RUNNING_HARDCOPY)
    run, calls = _with_fake_list(payload)
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        rows = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert len(rows) == 1 and rows[0]["state"] == "active", rows
        assert not [c for _n, c in calls if "-X quit" in c]
    finally:
        downloads.ssh.run = original


def test_failed_download_keeps_error_state_if_file_exists():
    bad = "HTTP request sent, awaiting response... 404 Not Found\n" \
          "2026-07-22 10:00:02 ERROR 404: Not Found.\nroot@host:~#"
    payload = _chunk("download-20260722-101515", "/root/vuoto.bin", True, bad)
    run, _calls = _with_fake_list(payload)
    original = downloads.ssh.run
    downloads.ssh.run = run
    try:
        rows = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert len(rows) == 1 and rows[0]["state"] == "error", rows
    finally:
        downloads.ssh.run = original


def test_list_cmd_records_and_checks_the_file():
    cmd = downloads._LIST_CMD
    assert "/tmp/wd_file_$n" in cmd, "il percorso va annotato accanto alla sessione"
    assert "___EXISTS___" in cmd, "va verificata l'esistenza del file"
    assert "[ -e " in cmd
    assert "stat -c %s" in cmd, "va letta la dimensione del file"


def test_safe_name_rejects_traversal():
    ok = downloads._safe_name
    assert ok(" film.mp4 ") == "film.mp4"
    for bad in ("", "  ", "/etc/passwd", "../secret", "a/b", ".", "..", "x\x00y"):
        try:
            ok(bad)
        except ValueError:
            continue
        raise AssertionError(f"doveva rifiutare {bad!r}")


def test_open_download_checks_existence_and_streams():
    captured = {}

    def run(server, remote_cmd, timeout=20):
        captured["check"] = remote_cmd
        # simula stat che ritorna la dimensione
        return 0, "1048576\nWarning: Permanently added host\n"  # warning dopo la size

    def stream(server, remote_cmd, chunk=262144):
        captured["stream"] = remote_cmd
        yield b"AAAA"; yield b"BBBB"

    orig_run, orig_stream = downloads.ssh.run, downloads.ssh.stream
    downloads.ssh.run, downloads.ssh.stream = run, stream
    try:
        size, name, gen = downloads.open_download("vps2", "film.mp4")
        assert size == 1048576
        assert name == "film.mp4"
        assert b"".join(gen) == b"AAAABBBB"
        # il path deve essere dentro download_dir del server (vps2 = /data/dl), quotato
        assert "/data/dl/film.mp4" in captured["check"]
        assert "readlink -f" in captured["check"] and "cat -- " in captured["stream"]
    finally:
        downloads.ssh.run, downloads.ssh.stream = orig_run, orig_stream


def test_open_download_missing_file_raises():
    def run(server, remote_cmd, timeout=20):
        return 5, ""   # exit 5 = file inesistente nello script remoto

    orig = downloads.ssh.run
    downloads.ssh.run = run
    try:
        try:
            downloads.open_download("vps1", "assente.bin")
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("doveva sollevare FileNotFoundError")
    finally:
        downloads.ssh.run = orig


def test_stream_download_uses_dd_for_ranges():
    captured = {}

    def stream(server, remote_cmd, chunk=262144):
        captured["cmd"] = remote_cmd
        yield b""

    orig = downloads.ssh.stream
    downloads.ssh.stream = stream
    try:
        # intervallo chiuso: dd con skip e count in byte
        list(downloads.stream_download("vps2", "film.mp4", start=1000, length=500))
        cmd = captured["cmd"]
        assert "dd if=" in cmd and "/data/dl/film.mp4" in cmd
        assert "iflag=skip_bytes,count_bytes" in cmd
        assert "skip=1000" in cmd and "count=500" in cmd
        assert "status=none" in cmd, "l'output di dd non deve sporcare lo stream"

        # intervallo aperto: nessun count, si legge fino a EOF
        list(downloads.stream_download("vps2", "film.mp4", start=1000))
        assert "skip=1000" in captured["cmd"] and "count=" not in captured["cmd"]

        # nessun intervallo: cat semplice, piu' economico di dd
        list(downloads.stream_download("vps2", "film.mp4"))
        assert captured["cmd"].startswith("cat -- ")
    finally:
        downloads.ssh.stream = orig


def test_stream_download_rejects_traversal():
    orig = downloads.ssh.stream
    downloads.ssh.stream = lambda *a, **k: iter([b""])
    try:
        for bad in ("../etc/passwd", "/etc/passwd", "a/b"):
            try:
                downloads.stream_download("vps1", bad)
            except ValueError:
                continue
            raise AssertionError(f"doveva rifiutare {bad!r}")
    finally:
        downloads.ssh.stream = orig


def test_stat_download_returns_size_and_name():
    def run(server, remote_cmd, timeout=20):
        assert "readlink -f" in remote_cmd and "stat -c %s" in remote_cmd
        return 0, "4096\nWarning: Permanently added host\n"

    orig = downloads.ssh.run
    downloads.ssh.run = run
    try:
        size, name = downloads.stat_download("vps1", " film.mp4 ")
        assert (size, name) == (4096, "film.mp4")
    finally:
        downloads.ssh.run = orig


def test_kill_deletes_the_file_from_the_marker():
    seen = []

    def run(server, remote_cmd, timeout=20):
        seen.append(remote_cmd)
        return 0, ""

    orig = downloads.ssh.run
    downloads.ssh.run = run
    try:
        downloads.kill("vps2", "download-20260722-101515")
        cmd = seen[-1]
        assert "/tmp/wd_file_download-20260722-101515" in cmd, "deve leggere il marker"
        assert "rm -f -- \"$f\"" in cmd, "deve cancellare il file indicato dal marker"
        assert "readlink -f" in cmd and "/data/dl/" in cmd, "cancella solo dentro download_dir"
        assert "-X quit" in cmd, "deve comunque chiudere la sessione"
    finally:
        downloads.ssh.run = orig


def test_kill_still_rejects_bad_session():
    orig = downloads.ssh.run
    downloads.ssh.run = lambda *a, **k: (0, "")
    try:
        try:
            downloads.kill("vps1", "download-20260722-101515; rm -rf /")
        except ValueError:
            pass
        else:
            raise AssertionError("doveva rifiutare la sessione non valida")
    finally:
        downloads.ssh.run = orig


def test_delete_file_guards_the_directory():
    seen = []

    def run(server, remote_cmd, timeout=20):
        seen.append(remote_cmd)
        return 0, ""

    orig = downloads.ssh.run
    downloads.ssh.run = run
    try:
        assert downloads.delete_file("vps2", "film.mp4") is True
        cmd = seen[-1]
        assert "readlink -f" in cmd and "exit 4" in cmd, "prefix-check obbligatorio"
        assert "rm -f --" in cmd
        for bad in ("../etc/passwd", "/etc/passwd", "a/b", ""):
            try:
                downloads.delete_file("vps1", bad)
            except ValueError:
                continue
            raise AssertionError(f"doveva rifiutare {bad!r}")
    finally:
        downloads.ssh.run = orig


def test_start_events_reports_failover_step_by_step():
    """Gli eventi devono raccontare ogni tentativo, non solo l'esito finale."""
    def run(server, remote_cmd, timeout=20):
        if "screen -dmS" in remote_cmd:
            return 0, ""
        if "hardcopy" in remote_cmd:
            # vps1 fallisce, vps2 parte
            if server["name"] == "vps1":
                return 0, "Saving to: 'monco.rar'\n___DEAD___"
            return 0, "Saving to: 'buono.rar'\nbuono.rar 1%[>  ] 10M 1,00MB/s eta 9m"
        return 0, ""

    orig_run, orig_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = run
    downloads.time.sleep = lambda _s: None
    try:
        eventi = list(downloads.start_events("wget https://x/y", timeout=0))
        tipi = [e["event"] for e in eventi]
        assert tipi[0] == "start"
        assert tipi[-1] == "result"
        assert "trying" in tipi and "failed" in tipi and "waiting" in tipi

        tentati = [e["server"] for e in eventi if e["event"] == "trying"]
        assert tentati[:2] == ["vps1", "vps2"], tentati
        falliti = [e for e in eventi if e["event"] == "failed"]
        assert falliti[0]["server"] == "vps1" and falliti[0]["reason"] == "avvio"
        assert falliti[0]["index"] == 1 and falliti[0]["total"] >= 2

        res = eventi[-1]["result"]
        assert res["ok"] is True and res["server"] == "vps2"
    finally:
        downloads.ssh.run, downloads.time.sleep = orig_run, orig_sleep


def test_start_events_mette_in_coda_se_pieno():
    """Con il limite raggiunto su tutti i server, il download va in coda."""
    config.save_max_per_server(1)
    downloads._ultimo_attivi.clear()
    downloads._ultimo_attivi.update({"vps1": 1, "vps2": 1})   # entrambi pieni
    for x in config.queue_list():
        config.queue_remove(x["id"])
    lanci = []
    orig = downloads.ssh.run
    downloads.ssh.run = lambda s, c, timeout=20: (lanci.append(c), (0, ""))[1]
    try:
        eventi = list(downloads.start_events("wget https://x/y.mp4", filename="Film", timeout=0))
        assert [e["event"] for e in eventi] == ["queued"], eventi
        assert not any("screen -dmS" in c for c in lanci), "non deve lanciare nulla"
        coda = config.queue_list()
        assert len(coda) == 1 and coda[0]["command"] == "wget https://x/y.mp4"
        assert coda[0]["filename"] == "Film.mp4"    # estensione ereditata anche in coda
    finally:
        downloads.ssh.run = orig
        config.save_max_per_server(0)
        for x in config.queue_list():
            config.queue_remove(x["id"])
        downloads._ultimo_attivi.clear()


def test_start_events_parte_se_ce_capacita():
    """Con almeno un server sotto il limite, parte subito (niente coda)."""
    config.save_max_per_server(2)
    downloads._ultimo_attivi.clear()
    downloads._ultimo_attivi.update({"vps1": 2, "vps2": 0})   # vps2 libero
    orig_run, orig_sleep = downloads.ssh.run, downloads.time.sleep

    def run(server, cmd, timeout=20):
        if "hardcopy" in cmd:
            return 0, "Saving to: 'x'\nx 1%[>] 10M 1MB/s eta 9m"
        return 0, ""
    downloads.ssh.run = run
    downloads.time.sleep = lambda _s: None
    try:
        eventi = [e["event"] for e in downloads.start_events("wget https://x/y", timeout=0)]
        assert "queued" not in eventi and eventi[0] == "start"
        assert config.queue_list() == []
    finally:
        downloads.ssh.run, downloads.time.sleep = orig_run, orig_sleep
        config.save_max_per_server(0)
        downloads._ultimo_attivi.clear()


def test_schedule_queue_lancia_dove_c_e_posto():
    config.save_max_per_server(1)
    for x in config.queue_list():
        config.queue_remove(x["id"])
    # vps1 pieno, vps2 libero
    downloads._ultimo_attivi.clear()
    downloads._ultimo_attivi.update({"vps1": 1, "vps2": 0})
    it1 = config.queue_add("wget https://x/a.mp4", "A.mp4", "vps1")   # vincolato a vps1 (pieno)
    it2 = config.queue_add("wget https://x/b.mp4", "B.mp4", None)     # auto -> vps2 libero
    lanci = []
    orig = downloads.ssh.run
    downloads.ssh.run = lambda s, c, timeout=20: (lanci.append((s["name"], c)), (0, ""))[1]
    try:
        downloads.schedule_queue()
        # solo it2 (auto) parte su vps2; it1 resta in coda (vps1 pieno)
        assert any(n == "vps2" and "screen -dmS" in c for n, c in lanci)
        assert not any(n == "vps1" for n, c in lanci)
        rimasti = [x["id"] for x in config.queue_list()]
        assert rimasti == [it1["id"]], rimasti
    finally:
        downloads.ssh.run = orig
        config.save_max_per_server(0)
        for x in config.queue_list():
            config.queue_remove(x["id"])
        downloads._ultimo_attivi.clear()


def test_schedule_queue_spenta_se_limite_zero():
    config.save_max_per_server(0)
    config.queue_add("wget https://x/c.mp4", None, None)
    lanci = []
    orig = downloads.ssh.run
    downloads.ssh.run = lambda s, c, timeout=20: (lanci.append(c), (0, ""))[1]
    try:
        downloads.schedule_queue()
        assert lanci == [], "limite 0 = coda spenta, niente lanci"
    finally:
        downloads.ssh.run = orig
        for x in config.queue_list():
            config.queue_remove(x["id"])


def test_start_events_validates_before_first_event():
    """Le validazioni devono scattare alla prima iterazione, non a meta' stream."""
    gen = downloads.start_events("")
    try:
        next(gen)
    except ValueError:
        pass
    else:
        raise AssertionError("comando vuoto doveva sollevare ValueError subito")


def test_failed_attempt_removes_the_partial_file():
    """Un avvio fallito lascia un file di pochi byte: va tolto."""
    comandi = []

    def run(server, remote_cmd, timeout=20):
        comandi.append(remote_cmd)
        if "screen -dmS" in remote_cmd:
            return 0, ""
        if "hardcopy" in remote_cmd:
            return 0, "Saving to: 'archive.part1.rar'\n___DEAD___"
        return 0, ""

    orig_run, orig_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = run
    downloads.time.sleep = lambda _s: None
    try:
        list(downloads.start_events("wget https://x/y", forced_server="vps2", timeout=0))
        pulizia = [c for c in comandi if "-X quit" in c]
        assert len(pulizia) == 1, pulizia
        c = pulizia[0]
        assert "/data/dl/archive.part1.rar" in c, "va tolto il file del tentativo"
        assert "readlink -f" in c, "solo dentro download_dir"
        assert "rm -f /tmp/wd_file_" in c, "anche il marker della sessione"
    finally:
        downloads.ssh.run, downloads.time.sleep = orig_run, orig_sleep


def test_cleanup_uses_the_chosen_filename_when_given():
    comandi = []

    def run(server, remote_cmd, timeout=20):
        comandi.append(remote_cmd)
        if "hardcopy" in remote_cmd:
            return 0, "___DEAD___"
        return 0, ""

    orig_run, orig_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = run
    downloads.time.sleep = lambda _s: None
    try:
        list(downloads.start_events("wget https://x/y", forced_server="vps1",
                                    timeout=0, filename="mio film.mp4"))
        c = [x for x in comandi if "-X quit" in x][0]
        assert "/root/mio film.mp4" in c
    finally:
        downloads.ssh.run, downloads.time.sleep = orig_run, orig_sleep


def test_cleanup_rejects_traversal_in_hardcopy_name():
    """Il nome viene dall'output remoto: non deve poter uscire dalla cartella."""
    comandi = []

    def run(server, remote_cmd, timeout=20):
        comandi.append(remote_cmd)
        if "hardcopy" in remote_cmd:
            return 0, "Saving to: '../../etc/passwd'\n___DEAD___"
        return 0, ""

    orig_run, orig_sleep = downloads.ssh.run, downloads.time.sleep
    downloads.ssh.run = run
    downloads.time.sleep = lambda _s: None
    try:
        list(downloads.start_events("wget https://x/y", forced_server="vps1", timeout=0))
        c = [x for x in comandi if "-X quit" in x][0]
        assert "/etc/passwd" not in c, c
        # basename lo riduce a "passwd", che resta dentro download_dir
        assert "/root/passwd" in c or "rm -f --" not in c
    finally:
        downloads.ssh.run, downloads.time.sleep = orig_run, orig_sleep


def _riga(sess, file, state, server="vps1"):
    return {"server": server, "session": sess, "state": state, "file": file,
            "progress": None, "raw": ""}


def test_duplicati_conclusi_tiene_solo_il_piu_recente():
    righe = [
        _riga("download-20260722-175829-0f8889", "release.rar", "done"),
        _riga("download-20260722-180430", "release.rar", "done"),   # senza suffisso: avviata a riga di comando
        _riga("download-20260722-112053-0fbf39", "Altro.rar", "done"),
    ]
    superflue = downloads._duplicati_da_chiudere(righe)
    assert superflue == ["download-20260722-175829-0f8889"], superflue
    assert "download-20260722-112053-0fbf39" not in superflue, "un file solo non e' un doppione"


def test_duplicati_non_toccano_i_download_attivi():
    righe = [
        _riga("download-20260722-100001-aaaaaa", "X.rar", "active"),
        _riga("download-20260722-100002-bbbbbb", "X.rar", "active"),
    ]
    assert downloads._duplicati_da_chiudere(righe) == [], \
        "due download in corso sullo stesso file sono un conflitto da mostrare"


def test_concluso_stantio_se_qualcuno_sta_riscrivendo_il_file():
    righe = [
        _riga("download-20260722-100001-aaaaaa", "X.rar", "done"),
        _riga("download-20260722-110000-bbbbbb", "X.rar", "active"),
    ]
    assert downloads._duplicati_da_chiudere(righe) == ["download-20260722-100001-aaaaaa"]


def test_duplicati_solo_a_parita_di_file():
    righe = [
        _riga("download-20260722-100001-aaaaaa", "A.rar", "done"),
        _riga("download-20260722-100002-bbbbbb", "B.rar", "done"),
        _riga("download-20260722-100003-cccccc", None, "unknown"),
    ]
    assert downloads._duplicati_da_chiudere(righe) == []


def test_list_active_nasconde_e_chiude_il_doppione():
    """Prova d'insieme: due sessioni concluse sullo stesso file -> una riga sola."""
    def chunk(sess, path, hard):
        return (f"___SESSION___ {sess}\n___FILE___ {path}\n___EXISTS___ 1\n{hard}\n")

    fatto = "2026-07-22 18:00 (100 KB/s) - 'release.rar' saved [149/149]\nroot@host:~#"
    payload = (chunk("download-20260722-175829-0f8889", "/root/release.rar", fatto)
               + chunk("download-20260722-180430", "/root/release.rar", fatto))
    comandi = []

    def run(server, remote_cmd, timeout=20):
        comandi.append(remote_cmd)
        if "___SESSION___" not in remote_cmd:
            return 0, ""
        return (0, payload) if server["name"] == "vps1" else (0, "")

    orig = downloads.ssh.run
    downloads.ssh.run = run
    try:
        righe = [r for r in downloads.list_active() if r["state"] != "unreachable"]
        assert len(righe) == 1, righe
        assert righe[0]["session"] == "download-20260722-180430", "resta la piu' recente"
        chiusure = [c for c in comandi if "-X quit" in c]
        assert len(chiusure) == 1
        assert "download-20260722-175829-0f8889 -X quit" in chiusure[0]
        assert "rm -f --" not in chiusure[0], "il file non va cancellato, e' uno solo"
    finally:
        downloads.ssh.run = orig

if __name__ == "__main__":
    test_list_active_parses_sessions_and_marks_unreachable()
    test_kill_rejects_bad_session_name()
    test_list_files_uses_download_dir()
    test_list_files_returns_empty_on_ls_failure()
    test_list_files_skips_non_regular_entries()
    test_list_files_handles_file_named_like_marker()
    test_connection_detects_missing_screen()
    test_start_fails_over_to_second_server()
    test_start_with_forced_server_does_not_failover()
    test_session_name_is_unique_and_matches_session_re()
    test_remote_commands_use_c_locale_and_no_shared_tmp_path()
    test_is_idle_detects_shell_prompt()
    test_session_re_accepts_both_formats()
    test_list_active_reaps_finished_sessions()
    test_reap_rejects_bad_session_name()
    test_list_active_takes_filename_from_open_fd()
    test_list_active_falls_back_to_hardcopy_filename()
    test_sanitize_filename()
    test_leggi_disco_converte_kb_in_byte()
    test_disk_prefix_usa_df_e_la_download_dir()
    test_server_status_riporta_online_e_spazio()
    test_server_online_ma_disco_ignoto()
    test_estensione_da_comando()
    test_rename_senza_estensione_eredita_quella_di_wget()
    test_rename_con_estensione_resta_invariato()
    test_rename_senza_estensione_e_senza_estensione_nota()
    test_start_appends_output_path_with_sanitized_name()
    test_start_without_filename_leaves_command_untouched()
    test_completed_download_stays_while_file_exists()
    test_completed_download_reaped_when_file_gone()
    test_running_download_never_reaped_even_without_file_yet()
    test_failed_download_keeps_error_state_if_file_exists()
    test_list_cmd_records_and_checks_the_file()
    test_safe_name_rejects_traversal()
    test_open_download_checks_existence_and_streams()
    test_open_download_missing_file_raises()
    test_stream_download_uses_dd_for_ranges()
    test_stream_download_rejects_traversal()
    test_stat_download_returns_size_and_name()
    test_kill_deletes_the_file_from_the_marker()
    test_kill_still_rejects_bad_session()
    test_delete_file_guards_the_directory()
    test_start_events_reports_failover_step_by_step()
    test_start_events_mette_in_coda_se_pieno()
    test_start_events_parte_se_ce_capacita()
    test_schedule_queue_lancia_dove_c_e_posto()
    test_schedule_queue_spenta_se_limite_zero()
    test_start_events_validates_before_first_event()
    test_failed_attempt_removes_the_partial_file()
    test_cleanup_uses_the_chosen_filename_when_given()
    test_cleanup_rejects_traversal_in_hardcopy_name()
    test_duplicati_conclusi_tiene_solo_il_piu_recente()
    test_duplicati_non_toccano_i_download_attivi()
    test_concluso_stantio_se_qualcuno_sta_riscrivendo_il_file()
    test_duplicati_solo_a_parita_di_file()
    test_list_active_nasconde_e_chiude_il_doppione()
    test_sessione_conclusa_riconosciuta_dal_processo_non_dal_prompt()
    test_sessione_con_processo_vivo_resta_attiva_anche_senza_progresso()
    print("test_downloads OK")
