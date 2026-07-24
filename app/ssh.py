"""Unico punto del sistema che invoca il binario ssh."""

import os
import subprocess

from app import config


def _ssh_bin() -> str:
    return os.environ.get("WD_SSH_BIN", "ssh")


def build_argv(server: dict, remote_cmd: str) -> list[str]:
    return [
        _ssh_bin(),
        "-i", config.key_path(),
        "-p", str(server["port"]),
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={config.known_hosts_path()}",
        "-o", "ConnectTimeout=8",
        f"{server['user']}@{server['host']}",
        remote_cmd,
    ]


def run(server: dict, remote_cmd: str, timeout: int = 20) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            build_argv(server, remote_cmd),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 255, "___TIMEOUT___"
    except OSError as e:
        return 255, f"ssh binary error: {e}"
    return proc.returncode, proc.stdout + proc.stderr


def stream(server: dict, remote_cmd: str, chunk: int = 262144):
    """Esegue un comando remoto e restituisce stdout grezzo a blocchi.

    Generatore: apre ssh, cede i byte man mano che arrivano (nessun accumulo in
    memoria, adatto a file grandi) e alla fine chiude il processo. stderr resta
    separato e non inquina lo stream binario. Se il processo chiude con codice
    non-zero, solleva RuntimeError col messaggio di stderr, cosi' il chiamante
    puo' distinguere un file assente da un trasferimento riuscito.
    """
    proc = subprocess.Popen(
        build_argv(server, remote_cmd),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        while True:
            data = proc.stdout.read(chunk)
            if not data:
                break
            yield data
    finally:
        proc.stdout.close()
        err = proc.stderr.read()
        proc.stderr.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError((err or b"").decode(errors="replace").strip()[-200:]
                               or f"ssh uscito con codice {rc}")
