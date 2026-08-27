import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app import downloads

WGET_RUNNING = """--2026-07-21 10:00:01--  https://example.com/big.iso
Resolving example.com... 93.184.216.34
HTTP request sent, awaiting response... 200 OK
Length: 5368709120 (5,0G) [application/octet-stream]
Saving to: 'big.iso'

big.iso              45%[========>           ]   1,20G  3,40MB/s    eta 2m 10s
"""

WGET_DONE = """Saving to: 'big.iso'

big.iso             100%[===================>]   5,00G  4,10MB/s    in 21m 3s

2026-07-21 10:21:04 (4,10 MB/s) - 'big.iso' saved [5368709120/5368709120]
"""

WGET_404 = """--2026-07-21 10:00:01--  https://example.com/nope.iso
HTTP request sent, awaiting response... 404 Not Found
2026-07-21 10:00:02 ERROR 404: Not Found.
"""

DEAD = "___DEAD___"

CURL = """  % Total    % Received % Xferd  Average Speed   Time    Time     Time  Current
100  1234  100  1234    0     0   4321      0 --:--:-- --:--:-- --:--:--  4321
"""

EMPTY = "\n   \n"

CURLY_QUOTES = """--2026-07-21 10:00:01--  https://example.com/big.iso
Resolving example.com... 93.184.216.34
HTTP request sent, awaiting response... 200 OK
Length: 5368709120 (5,0G) [application/octet-stream]
Saving to: ‘big.iso’

big.iso              45%[========>           ]   1,20G  3,40MB/s    eta 2m 10s
"""

RETRY_THEN_SUCCESS = """--2026-07-21 10:00:01--  https://example.com/big.iso
Connection timed out
Retrying.

--2026-07-21 10:05:01--  https://example.com/big.iso
Saving to: 'big.iso'

big.iso             100%[===================>]   5,00G  4,10MB/s    in 21m 3s

2026-07-21 10:26:04 (4,10 MB/s) - 'big.iso' saved [5368709120/5368709120]
"""

REUSED_SESSION = """Saving to: 'first.iso'

first.iso           100%[===================>]   1,00G  4,10MB/s    in 5m 3s

2026-07-21 09:30:04 (4,10 MB/s) - 'first.iso' saved [1073741824/1073741824]

--2026-07-21 10:00:01--  https://example.com/second.iso
Saving to: 'second.iso'

second.iso           12%[==>                 ]   600M  3,00MB/s    eta 15m 0s
"""

TRUNCATED_SAVING_TO_LINE = """Saving to: 'big.iso
Connection refused
404 Not Found
"""

NEW_EPISODE_WITHOUT_PROGRESS = """Saving to: 'first.iso'

first.iso            45%[========>           ]   1,20G  3,40MB/s    eta 2m 10s

Saving to: 'second.iso'
"""


def test_running_download():
    result = downloads.parse_hardcopy(WGET_RUNNING)
    assert result["state"] == "active"
    assert result["file"] == "big.iso"
    assert result["progress"]["percent"] == 45
    assert result["progress"]["size"] == "1,20G"
    assert result["progress"]["speed"] == "3,40MB/s"
    assert result["progress"]["eta"] == "2m 10s"


def test_completed_download():
    result = downloads.parse_hardcopy(WGET_DONE)
    assert result["state"] == "done"
    assert result["file"] == "big.iso"
    assert result["progress"]["percent"] == 100
    assert result["progress"]["eta"] is None


def test_http_error():
    result = downloads.parse_hardcopy(WGET_404)
    assert result["state"] == "error"
    assert "404" in result["raw"]


def test_dead_session():
    result = downloads.parse_hardcopy(DEAD)
    assert result["state"] == "error"


def test_unrecognized_output_is_still_active():
    result = downloads.parse_hardcopy(CURL)
    assert result["state"] == "unknown"
    assert result["progress"] is None
    assert "4321" in result["raw"]


def test_empty_hardcopy():
    result = downloads.parse_hardcopy(EMPTY)
    assert result["state"] == "unknown"
    assert result["progress"] is None
    assert result["raw"] == ""


def test_curly_quotes_filename():
    result = downloads.parse_hardcopy(CURLY_QUOTES)
    assert result["file"] == "big.iso"


def test_retry_then_success():
    result = downloads.parse_hardcopy(RETRY_THEN_SUCCESS)
    assert result["state"] == "done"


def test_reused_session_reports_latest_episode():
    result = downloads.parse_hardcopy(REUSED_SESSION)
    assert result["file"] == "second.iso"
    assert result["state"] == "active"
    assert result["progress"]["percent"] == 12


def test_truncated_saving_to_line():
    result = downloads.parse_hardcopy(TRUNCATED_SAVING_TO_LINE)
    assert "\n" not in result["file"]
    assert result["file"] == "big.iso"
    assert result["state"] == "error"


def test_new_episode_without_progress_yet():
    result = downloads.parse_hardcopy(NEW_EPISODE_WITHOUT_PROGRESS)
    assert result["file"] == "second.iso"
    assert result["progress"] is None


# Il MOTD che alcuni server (CyberPanel) stampano da .bashrc quando il download
# finisce e la shell resta aperta con 'exec bash'.
DONE_THEN_MOTD = """Saving to: 'big.iso'

big.iso             100%[===================>]   5,00G  4,10MB/s    in 21m 3s

2026-07-21 10:21:04 (4,10 MB/s) - 'big.iso' saved [5368709120/5368709120]
======================================
 [+] root@server:
"""

RUNNING_THEN_MOTD = """Saving to: 'big.iso'

big.iso              45%[========>           ]   1,20G  3,40MB/s    eta 2m 10s
======================================
 [+] root@server:
"""

ERROR_THEN_MOTD = """--2026-07-21 10:00:01--  https://example.com/nope.iso
2026-07-21 10:00:02 ERROR 404: Not Found.
======================================
 [+] root@server:
"""


def test_motd_banner_is_not_shown_as_download_output():
    """Il banner del server dopo 'exec bash' non deve finire nel box in pagina."""
    result = downloads.parse_hardcopy(DONE_THEN_MOTD)
    assert result["state"] == "done"
    assert "root@server" not in result["raw"]
    assert "[+]" not in result["raw"]
    assert "saved" in result["raw"]


def test_motd_banner_does_not_hide_the_progress_line():
    result = downloads.parse_hardcopy(RUNNING_THEN_MOTD)
    assert "root@server" not in result["raw"]
    assert "3,40MB/s" in result["raw"]


def test_motd_banner_does_not_hide_the_error():
    result = downloads.parse_hardcopy(ERROR_THEN_MOTD)
    assert result["state"] == "error"
    assert "root@server" not in result["raw"]
    assert "404" in result["raw"]


if __name__ == "__main__":
    test_running_download()
    test_completed_download()
    test_http_error()
    test_dead_session()
    test_unrecognized_output_is_still_active()
    test_empty_hardcopy()
    test_curly_quotes_filename()
    test_retry_then_success()
    test_reused_session_reports_latest_episode()
    test_truncated_saving_to_line()
    test_new_episode_without_progress_yet()
    test_motd_banner_is_not_shown_as_download_output()
    test_motd_banner_does_not_hide_the_progress_line()
    test_motd_banner_does_not_hide_the_error()
    print("test_parse OK")
