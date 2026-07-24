import os
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

TMP = tempfile.mkdtemp()
os.environ["WD_VAR_DIR"] = TMP

# Finto binario ssh: stampa gli argomenti ricevuti ed esce con 0
FAKE = pathlib.Path(TMP) / "fake_ssh"
FAKE.write_text('#!/bin/sh\necho "ARGS: $*"\nexit 0\n')
FAKE.chmod(0o755)
os.environ["WD_SSH_BIN"] = str(FAKE)

from app import ssh

SERVER = {"name": "vps1", "host": "1.2.3.4", "user": "root", "port": 2222, "download_dir": "/root"}


def test_argv_contains_hardening_options():
    argv = ssh.build_argv(SERVER, "echo hi")
    assert argv[-1] == "echo hi", "il comando remoto deve essere l'ultimo argomento, non concatenato"
    assert "root@1.2.3.4" in argv
    assert "-p" in argv and "2222" in argv
    joined = " ".join(argv)
    assert "BatchMode=yes" in joined
    assert "StrictHostKeyChecking=accept-new" in joined
    assert "ConnectTimeout=8" in joined
    assert "UserKnownHostsFile=" in joined


def test_run_returns_rc_and_output():
    rc, out = ssh.run(SERVER, "echo hi")
    assert rc == 0
    assert "ARGS:" in out


def test_run_returns_timeout_marker():
    # Create a fake ssh binary that sleeps for 5 seconds
    sleep_fake = pathlib.Path(TMP) / "sleep_ssh"
    sleep_fake.write_text('#!/bin/sh\nsleep 5\n')
    sleep_fake.chmod(0o755)

    old_bin = os.environ.get("WD_SSH_BIN")
    try:
        os.environ["WD_SSH_BIN"] = str(sleep_fake)
        rc, out = ssh.run(SERVER, "echo hi", timeout=1)
        assert rc == 255, f"Expected rc=255, got {rc}"
        assert out == "___TIMEOUT___", f"Expected '___TIMEOUT___', got '{out}'"
    finally:
        if old_bin is not None:
            os.environ["WD_SSH_BIN"] = old_bin
        else:
            os.environ.pop("WD_SSH_BIN", None)


def test_run_handles_missing_binary():
    old_bin = os.environ.get("WD_SSH_BIN")
    try:
        os.environ["WD_SSH_BIN"] = "/nonexistent/ssh"
        rc, out = ssh.run(SERVER, "echo hi")
        assert rc == 255, f"Expected rc=255, got {rc}"
        assert len(out) > 0, "Expected non-empty error message"
        assert "ssh binary error" in out or "No such file" in out or "cannot open" in out, f"Unexpected error message: {out}"
    finally:
        if old_bin is not None:
            os.environ["WD_SSH_BIN"] = old_bin
        else:
            os.environ.pop("WD_SSH_BIN", None)



def test_stream_yields_stdout_in_chunks():
    # finto ssh che ignora gli argomenti e stampa un blob su stdout
    blob = pathlib.Path(TMP) / "fake_stream"
    blob.write_text('#!/bin/sh\nprintf "HELLOWORLD"\nexit 0\n')
    blob.chmod(0o755)
    import os
    os.environ["WD_SSH_BIN"] = str(blob)
    try:
        out = b"".join(ssh.stream(SERVER, "cat x", chunk=4))
        assert out == b"HELLOWORLD", out
    finally:
        os.environ["WD_SSH_BIN"] = str(FAKE)


def test_stream_raises_on_nonzero_exit():
    bad = pathlib.Path(TMP) / "fake_stream_fail"
    bad.write_text('#!/bin/sh\necho boom >&2\nexit 7\n')
    bad.chmod(0o755)
    import os
    os.environ["WD_SSH_BIN"] = str(bad)
    try:
        try:
            list(ssh.stream(SERVER, "cat x"))
        except RuntimeError as e:
            assert "boom" in str(e), str(e)
        else:
            raise AssertionError("doveva sollevare RuntimeError")
    finally:
        os.environ["WD_SSH_BIN"] = str(FAKE)

if __name__ == "__main__":
    test_argv_contains_hardening_options()
    test_run_returns_rc_and_output()
    test_run_returns_timeout_marker()
    test_run_handles_missing_binary()
    test_stream_yields_stdout_in_chunks()
    test_stream_raises_on_nonzero_exit()
    print("test_ssh OK")
