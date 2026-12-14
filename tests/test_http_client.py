"""Tests for the HTTPS transport backend (autoindex parsing, download, retries, config)."""
from __future__ import annotations

import threading
import urllib.error
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hima_download.config import Settings, settings
from hima_download.downloader import run_jobs
from hima_download.ftp_client import FTPClient, RemoteNotFound
from hima_download.http_client import (
    HTTPClient,
    create_client,
    parse_autoindex_html,
    remote_path_to_url,
)
from hima_download.planner import iter_timelines, plan_jobs


_SAMPLE_AUTOINDEX = """\
<html>
<head><title>Index of /nrt/himawari/himawari/L2/PAR/021/202612/11/04/</title></head>
<body>
<h1>Index of /nrt/himawari/himawari/L2/PAR/021/202612/11/04/</h1><hr><pre><a href="../">../</a>
<a href="subdir/">subdir/</a>                                             11-Dec-2026 04:00                   -
<a href="H09_20261211_0400_RFL021_FLDK.02801_02401.nc">H09_20261211_0400_RFL021_FLDK.02801_02401.nc</a>       11-Dec-2026 04:21            49002401
<a href="H09_20261211_0400_rFL021_FLDK.02701_02601.nc">H09_20261211_0400_rFL021_FLDK.02701_02601.nc</a>       11-Dec-2026 04:21            52994015
<a href="NC_H09_20261211_0400_L2CLP010_FLDK.02401_02401.nc">NC_H09_20261211_0400_L2CLP010_FLDK.02401_02401.nc</a>  11-Dec-2026 04:57            27626633
</pre><hr></body>
</html>
"""


def test_parse_autoindex_html_extracts_files_and_skips_dirs():
    entries = parse_autoindex_html(_SAMPLE_AUTOINDEX)
    assert entries == [
        ("H09_20261211_0400_RFL021_FLDK.02801_02401.nc", 49002401),
        ("H09_20261211_0400_rFL021_FLDK.02701_02601.nc", 52994015),
        ("NC_H09_20261211_0400_L2CLP010_FLDK.02401_02401.nc", 27626633),
    ]


def test_remote_path_to_url_strips_pub_himawari():
    base = "https://ghrsst.jaxa.jp/nrt/himawari/himawari/"
    assert (
        remote_path_to_url(base, "/pub/himawari/L2/PAR/021/202612/11/04", is_dir=True)
        == "https://ghrsst.jaxa.jp/nrt/himawari/himawari/L2/PAR/021/202612/11/04/"
    )
    assert (
        remote_path_to_url(
            base,
            "/pub/himawari/L2/PAR/021/202612/11/04/H09_20261211_0400_RFL021_FLDK.02801_02401.nc",
        )
        == "https://ghrsst.jaxa.jp/nrt/himawari/himawari/L2/PAR/021/202612/11/04/H09_20261211_0400_RFL021_FLDK.02801_02401.nc"
    )
    assert remote_path_to_url(base, "/", is_dir=True) == "https://ghrsst.jaxa.jp/nrt/himawari/himawari/"


def test_settings_validate_http_vs_ftp():
    s_http = Settings(
        ftp_user="",
        ftp_pass="",
        http_base_url="https://ghrsst.jaxa.jp/nrt/himawari/himawari",
    )
    assert s_http.use_http is True
    s_http.validate()

    s_bad = Settings(ftp_user="", ftp_pass="", http_base_url="ftp://invalid")
    with pytest.raises(RuntimeError, match="HIMA_HTTP_BASE_URL"):
        s_bad.validate()

    s_ftp = Settings(ftp_user="", ftp_pass="", http_base_url="")
    assert s_ftp.use_http is False
    with pytest.raises(RuntimeError, match="HIMA_FTP_USER"):
        s_ftp.validate()


@pytest.fixture
def mock_jaxa_server():
    payload = b"NETCDF_FAKE_PAYLOAD_" * 512  # 10240 bytes
    fname = "H09_20261211_0400_RFL021_FLDK.02801_02401.nc"
    flaky_hits = {"n": 0}
    forbidden_hits = {"n": 0}

    html = (
        '<html><body><pre><a href="../">../</a>\n'
        f'<a href="{fname}">{fname}</a> 11-Dec-2026 04:21 {len(payload)}\n'
        "</pre></body></html>\n"
    ).encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == "/L2/PAR/021/202612/11/04/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(html)
            elif self.path == f"/L2/PAR/021/202612/11/04/{fname}":
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif self.path == "/L2/PAR/021/202612/11/05/":
                flaky_hits["n"] += 1
                if flaky_hits["n"] == 1:
                    self.send_response(503)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(html)
            elif self.path == "/L2/PAR/021/202612/11/06/":
                forbidden_hits["n"] += 1
                self.send_response(403)
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        yield {
            "base_url": f"http://{host}:{port}",
            "payload": payload,
            "fname": fname,
            "flaky_hits": flaky_hits,
            "forbidden_hits": forbidden_hits,
        }
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_client_listdir_download_and_errors(mock_jaxa_server, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "max_retries", 3)
    monkeypatch.setattr(settings, "retry_backoff_sec", 0)

    c = HTTPClient(base_url=mock_jaxa_server["base_url"], timeout=5, proxy="direct")
    fname = mock_jaxa_server["fname"]
    payload = mock_jaxa_server["payload"]

    # 200 autoindex
    assert c.listdir("/pub/himawari/L2/PAR/021/202612/11/04") == [(fname, len(payload))]
    # 404 -> empty list
    assert c.listdir("/pub/himawari/L2/PAR/021/202612/01/00") == []
    # 503 transient -> retried once then succeeds
    assert c.listdir("/pub/himawari/L2/PAR/021/202612/11/05") == [(fname, len(payload))]
    assert mock_jaxa_server["flaky_hits"]["n"] == 2
    # 403 non-retryable -> raises immediately without retry
    with pytest.raises(urllib.error.HTTPError) as exc:
        c.listdir("/pub/himawari/L2/PAR/021/202612/11/06")
    assert exc.value.code == 403
    assert mock_jaxa_server["forbidden_hits"]["n"] == 1

    # Successful atomic download + progress callback
    seen_bytes: list[int] = []
    dest = tmp_path / fname
    c.download(
        f"/pub/himawari/L2/PAR/021/202612/11/04/{fname}",
        dest,
        expected_size=len(payload),
        on_bytes=seen_bytes.append,
    )
    assert dest.read_bytes() == payload
    assert sum(seen_bytes) == len(payload)
    assert not (tmp_path / f"{fname}.part").exists()

    # Size mismatch cleans up .part and raises OSError
    bad_dest = tmp_path / "bad.nc"
    with pytest.raises(OSError, match="Size mismatch"):
        c.download(
            f"/pub/himawari/L2/PAR/021/202612/11/04/{fname}",
            bad_dest,
            expected_size=len(payload) + 1,
        )
    assert not bad_dest.exists()
    assert not (tmp_path / "bad.nc.part").exists()

    # 404 -> RemoteNotFound
    with pytest.raises(RemoteNotFound):
        c.download("/pub/himawari/L2/PAR/021/202612/11/04/missing.nc", tmp_path / "m.nc")


def test_plan_and_run_jobs_end_to_end_http(mock_jaxa_server, tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "http_base_url", mock_jaxa_server["base_url"])
    monkeypatch.setattr(settings, "http_proxy", "direct")
    monkeypatch.setattr(settings, "http_timeout", 5)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "concurrency", 2)
    monkeypatch.setattr(settings, "par_include_japan", False)

    assert isinstance(create_client(), HTTPClient)

    timelines = iter_timelines(
        datetime(2026, 12, 11, 4, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc),
        ["00", "10"],
    )
    jobs = plan_jobs(None, ["PAR"], timelines)
    assert len(jobs) == 1
    assert jobs[0].local_path == tmp_path / "PAR" / "202612" / mock_jaxa_server["fname"]

    res = run_jobs(jobs)
    assert res.ok == 1
    assert res.failed == 0
    assert res.bytes == len(mock_jaxa_server["payload"])
    assert jobs[0].local_path.read_bytes() == mock_jaxa_server["payload"]

    # Clearing http_base_url restores FTPClient factory
    monkeypatch.setattr(settings, "http_base_url", "")
    assert isinstance(create_client(), FTPClient)


def test_http_client_range_resume_on_truncated_stream(tmp_path: Path):
    """Simulate a CDN/proxy (like Volterra) cutting a slow stream every 3500 bytes;
    HTTPClient must resume via Range: bytes=<offset>- and assemble the exact file."""
    payload = bytes((i % 251) for i in range(10_000))
    fname = "H09_20261214_0110_RFL021_FLDK.02801_02401.nc"
    requests_seen: list[str | None] = []
    cap_per_req = 3500

    class TruncatingRangeHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            rng = self.headers.get("Range")
            requests_seen.append(rng)
            start = 0
            if rng and rng.startswith("bytes="):
                start = int(rng[len("bytes="):].split("-", 1)[0])
            end = len(payload) - 1
            remaining = payload[start:]
            send_now = remaining[:cap_per_req]
            if start > 0:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(remaining)))
            else:
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            # Intentionally write fewer bytes than Content-Length and close the socket.
            self.wfile.write(send_now)
            self.wfile.flush()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), TruncatingRangeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        host, port = srv.server_address
        c = HTTPClient(base_url=f"http://{host}:{port}", timeout=5, proxy="direct")
        dest = tmp_path / fname
        seen_bytes: list[int] = []
        c.download(
            f"/pub/himawari/L2/PAR/021/202612/14/01/{fname}",
            dest,
            expected_size=len(payload),
            on_bytes=seen_bytes.append,
        )
        assert dest.read_bytes() == payload
        assert not (tmp_path / f"{fname}.part").exists()
        assert sum(seen_bytes) == len(payload)
        assert requests_seen == [None, "bytes=3500-", "bytes=7000-"]

        # Pre-existing .part file resumes from its offset directly.
        requests_seen.clear()
        dest2 = tmp_path / "preexisting.nc"
        (tmp_path / "preexisting.nc.part").write_bytes(payload[:6000])
        seen_bytes2: list[int] = []
        c.download(
            f"/pub/himawari/L2/PAR/021/202612/14/01/{fname}",
            dest2,
            expected_size=len(payload),
            on_bytes=seen_bytes2.append,
        )
        assert dest2.read_bytes() == payload
        assert sum(seen_bytes2) == len(payload)
        assert requests_seen == ["bytes=6000-", "bytes=9500-"]
    finally:
        srv.shutdown()
        srv.server_close()
