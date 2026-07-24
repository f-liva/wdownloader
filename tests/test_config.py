import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

TMP = tempfile.mkdtemp()
os.environ["WD_VAR_DIR"] = TMP

from app import config


def test_defaults_applied():
    saved = config.save_servers([{"name": "vps1", "host": "1.2.3.4"}])
    assert saved[0]["user"] == "root"
    assert saved[0]["port"] == 22
    assert saved[0]["download_dir"] == "/root"
    assert config.load_servers() == saved


def test_rejects_bad_input():
    for bad in (
        [{"host": "1.2.3.4"}],                          # name mancante
        [{"name": "a"}],                                # host mancante
        [{"name": "a", "host": "h", "port": 0}],        # porta fuori range
        [{"name": "a", "host": "h", "port": "abc"}],    # porta non numerica
        [{"name": "a", "host": "h"}, {"name": "a", "host": "h2"}],  # nomi duplicati
    ):
        try:
            config.save_servers(bad)
        except config.ValidationError:
            continue
        raise AssertionError(f"accettato input non valido: {bad}")


def test_find_server():
    config.save_servers([{"name": "vps1", "host": "1.2.3.4"}])
    assert config.find_server("vps1")["host"] == "1.2.3.4"
    try:
        config.find_server("nope")
    except KeyError:
        pass
    else:
        raise AssertionError("find_server doveva sollevare KeyError")


def test_rejects_dangerous_server_names():
    for bad_name in (
        'x" autofocus onfocus="alert(1)',
        "<img src=x>",
        "a" * 41,
    ):
        try:
            config.save_servers([{"name": bad_name, "host": "1.2.3.4"}])
        except config.ValidationError:
            continue
        raise AssertionError(f"accettato nome server non valido: {bad_name}")
    saved = config.save_servers([{"name": "vps_1.prod-eu", "host": "1.2.3.4"}])
    assert saved[0]["name"] == "vps_1.prod-eu"


def test_key_is_written_0600():
    assert config.has_key() is False
    config.save_key("-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY-----")
    assert config.has_key() is True
    mode = os.stat(config.key_path()).st_mode & 0o777
    assert mode == 0o600, f"permessi chiave {oct(mode)}, attesi 0o600"
    assert pathlib.Path(config.key_path()).read_text().endswith("\n")


def test_command_store_ricorda_dimentica():
    s = "download-20260723-101010-abc123"
    assert config.recall_command(s) is None
    config.remember_command(s, "wget https://x/y.mp4", "Film")
    assert config.recall_command(s) == {"command": "wget https://x/y.mp4", "filename": "Film"}
    config.forget_command(s)
    assert config.recall_command(s) is None
    # dimenticare qualcosa che non c'e' non deve rompere
    config.forget_command("download-20260101-000000")


def test_command_store_pota_i_piu_vecchi():
    for i in range(config._CMD_CAP + 20):
        config.remember_command(f"download-20260101-{i:06d}", f"cmd{i}", None)
    data = config._load_cmds()
    assert len(data) == config._CMD_CAP, len(data)
    # il piu' vecchio e' stato potato, il piu' recente c'e'
    assert config.recall_command("download-20260101-000000") is None
    ultimo = config._CMD_CAP + 19
    assert config.recall_command(f"download-20260101-{ultimo:06d}") is not None


def test_max_per_server():
    assert config.get_max_per_server() == 0            # default: illimitato
    assert config.save_max_per_server(3) == 3
    assert config.get_max_per_server() == 3
    for bad in (-1, "3", 2.5, True):
        try:
            config.save_max_per_server(bad)
        except config.ValidationError:
            continue
        raise AssertionError(f"doveva rifiutare {bad!r}")
    config.save_max_per_server(0)


def test_queue_add_list_remove():
    for x in config.queue_list():
        config.queue_remove(x["id"])
    a = config.queue_add("wget https://x/a.mp4", "A", "vps1")
    b = config.queue_add("wget https://x/b.mp4", None, None)
    ids = [x["id"] for x in config.queue_list()]
    assert ids == [a["id"], b["id"]], "ordine di inserimento preservato"
    assert config.queue_list()[0] == {"id": a["id"], "command": "wget https://x/a.mp4",
                                      "filename": "A", "server": "vps1"}
    assert config.queue_remove(a["id"]) is True
    assert [x["id"] for x in config.queue_list()] == [b["id"]]
    assert config.queue_remove("inesistente") is False
    config.queue_remove(b["id"])


if __name__ == "__main__":
    test_defaults_applied()
    test_rejects_bad_input()
    test_find_server()
    test_rejects_dangerous_server_names()
    test_key_is_written_0600()
    test_command_store_ricorda_dimentica()
    test_command_store_pota_i_piu_vecchi()
    test_max_per_server()
    test_queue_add_list_remove()
    print("test_config OK")
