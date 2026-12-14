import subprocess
import sys
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from china_stock_sim.market.providers import http
from china_stock_sim.runtime import net_time


def test_transport_windows_exclude_json_processing(monkeypatch):
    windows = []
    opened = False

    @contextmanager
    def track(*, phase):
        assert phase in {"OPEN", "RESPONSE_BODY"}
        nonlocal opened
        assert not opened
        opened = True
        try:
            yield
        finally:
            opened = False

    def receive(size):
        assert opened and size > 1
        windows.append("body")
        return b'{}'

    def connect(request, timeout):
        assert opened and timeout == 5
        windows.append("headers")
        return nullcontext(SimpleNamespace(status=200, read=receive))

    decode = http.json.loads

    def parse(data):
        assert not opened
        windows.append("parse")
        return decode(data)

    monkeypatch.setattr(http, "network_wait", track)
    monkeypatch.setattr(http, "build_opener", lambda *_: SimpleNamespace(open=connect))
    monkeypatch.setattr(http.json, "loads", parse)
    url = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
    assert http._download(url, 5)["payload"] == {}
    assert windows == ["headers", "body", "parse"]


@pytest.mark.parametrize(("exc", "reason"), [
    (http.socket.gaierror(-2, "internal hostname"), "DNS_LOOKUP_FAILED"),
    (ConnectionResetError(http.errno.ECONNRESET, "secret remote address"), "CONNECTION_RESET"),
    (TimeoutError("secret remote endpoint"), "SOCKET_TIMEOUT"),
    (http.ssl.SSLCertVerificationError(1, "private certificate"), "TLS_CERTIFICATE_REJECTED"),
    (ValueError("private diagnostic"), "TRANSPORT_CAUSE_UNREPORTED"),
])
def test_transport_error_is_a_fixed_code_without_addresses(exc, reason):
    assert http.transport_reason(URLError(exc)) == reason


def test_market_worker_transmits_two_intervals_through_real_child_fd(monkeypatch):
    # The subprocess runs the actual HTTP worker and serializer. Only its remote endpoint is a fixture.
    records = []

    @contextmanager
    def capture(family):
        trace = net_time._Transport(True)
        begin = net_time.stamp()
        try:
            yield trace
        finally:
            records.append(trace.decode(begin, net_time.stamp()))
            trace.close()

    launch = subprocess.run
    program = """
from contextlib import nullcontext
from types import SimpleNamespace
import time
from china_stock_sim.market.providers import http
from china_stock_sim.runtime.net_time import transport_worker
def read(n):
    time.sleep(.005)
    return b'{}'
def connect(*a, **k):
    time.sleep(.005)
    return nullcontext(SimpleNamespace(status=200,read=read))
http.build_opener = lambda *a: SimpleNamespace(open=connect)
with transport_worker(): raise SystemExit(http.main())
"""

    def local(argv, **kwargs):
        assert argv[2] == "china_stock_sim.market.providers.http"
        return launch([sys.executable, "-B", "-c", program], **kwargs)

    monkeypatch.setattr(http, "transport_capture", capture)
    monkeypatch.setattr(subprocess, "run", local)
    assert http.fetch_json("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get")["payload"] == {}
    [(complete, intervals)] = records
    assert complete and len(intervals) == 2
    assert all(b[0] > a[0] for a, b in intervals)


@pytest.mark.parametrize("provider", ["http", "disclosures", "worker"])
@pytest.mark.parametrize(
    "failure", ["descriptor_before_fork", "after_request", "exec_denied", "unlocated_error"]
)
def test_public_worker_only_falls_back_before_process_creation(
    tmp_path, monkeypatch, provider, failure
):
    """Use actual Popen, request pipe and provider serializers; only sources are fixtures."""
    import errno
    import json
    import os
    from pathlib import Path

    from china_stock_sim.market.providers import baostock, disclosures
    from china_stock_sim.runtime import recording

    fixture = tmp_path / "sitecustomize.py"
    fixture.write_text("""
import os
from pathlib import Path
from contextlib import nullcontext
from types import SimpleNamespace
import urllib.request
def dispatched():
    with Path(os.environ["NET_TEST_DISPATCH_FILE"]).open("a") as out:
        out.write("dispatch\\n")
def opener(*args):
    def open_request(*args,**kwargs):
        dispatched()
        return nullcontext(SimpleNamespace(status=200,read=lambda _: b"{}"))
    return SimpleNamespace(open=open_request)
urllib.request.build_opener=opener
if os.environ["NET_TEST_PROVIDER"]=="worker":
    import baostock
    ok=lambda *a,**k: SimpleNamespace(error_code="0",error_msg="")
    baostock.login=ok
    baostock.logout=ok
    def calendar(*args,**kwargs):
        dispatched()
        return SimpleNamespace(error_code="0",error_msg="",fields=["day"],next=lambda:False)
    baostock.query_trade_dates=calendar
""")
    marker = tmp_path / "dispatch"
    denied = tmp_path / "not-executable"
    denied.write_text("test data")
    denied.chmod(0o600)
    monkeypatch.setenv("NET_TEST_PROVIDER", provider)
    monkeypatch.setenv("NET_TEST_DISPATCH_FILE", str(marker))
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join([str(tmp_path), str(Path(net_time.__file__).resolve().parents[2])]),
    )
    monkeypatch.setattr(recording, "_identity", lambda _: {"state": "UNAVAILABLE"})
    launch = subprocess._fork_exec
    communicate = subprocess.Popen.communicate
    attempt = []

    def guard(*args):
        env = args[5] or []
        authenticated = any(row.startswith(b"CHINA_STOCK_SIM_NET_TRACE=") for row in env)
        if args[0][1:2] == ["-m"] and args[0][2].startswith("china_stock_sim.market.providers."):
            attempt.append(authenticated)
            if failure == "descriptor_before_fork" and authenticated:
                raise PermissionError(errno.EPERM, "fixture fd policy")
            if failure == "exec_denied":
                args = (args[0], [os.fsencode(denied)], *args[2:])
        return launch(*args)

    def after(*args, **kwargs):
        output = communicate(*args, **kwargs)
        if failure == "after_request" and marker.exists():
            raise OSError(errno.EBADF, "fixture post-dispatch pipe failure")
        return output

    def request():
        if provider == "http":
            return http.fetch_json(
                "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get", timeout=8
            )
        if provider == "disclosures":
            return disclosures.request("issuers", {"market": "SH"}, 8)
        return baostock.BaoStockProvider(timeout=8).fetch(
            "calendar", {"start_date": "2026-12-03", "end_date": "2026-12-03"}
        )

    def business():
        with monkeypatch.context() as local:
            local.setattr(subprocess, "_fork_exec", guard)
            local.setattr(subprocess.Popen, "communicate", after)
            if failure == "unlocated_error":

                def unplaced(*args, **kwargs):
                    attempt.append(True)
                    raise PermissionError(errno.EPERM, "no verified pre-spawn traceback")

                local.setattr(subprocess, "run", unplaced)
            if failure == "descriptor_before_fork":
                assert request()
            else:
                with pytest.raises((OSError, baostock.ProviderError)):
                    request()
        return {"state": "COMPLETE"}, 0

    # The source call count is written by the actual child after its input was read.
    recording.run_observed(tmp_path, "workflow", business)
    assert attempt == ([True, False] if failure == "descriptor_before_fork" else [True])
    assert (marker.read_text().splitlines() if marker.exists() else []) == (
        ["dispatch"] if failure in ("descriptor_before_fork", "after_request") else []
    )
    if failure == "descriptor_before_fork":
        (path,) = tmp_path.glob("logs/runtime/*/*.jsonl")
        receipts = [json.loads(line) for line in path.read_text().splitlines()]
        assert (
            next(row for row in receipts if row.get("kind") == "workflow.net_transport")[
                "net_coverage"
            ]
            is False
        )


def test_descriptor_fallback_preserves_total_request_deadline(tmp_path, monkeypatch):
    import errno
    import time

    marker = tmp_path / "dispatch"
    attempts = []

    def refuse(*args):
        attempts.append(1)
        time.sleep(0.025)
        raise PermissionError(errno.EPERM, "unavailable descriptor")

    monkeypatch.setattr(subprocess, "_fork_exec", refuse)
    trace = net_time._Transport(True)
    try:
        # The child has no chance to read its request, even after the failed construction.
        with pytest.raises(subprocess.TimeoutExpired):
            trace.run(
                subprocess.run,
                [
                    sys.executable,
                    "-c",
                    "import sys;open(sys.argv[1],'w').write(sys.stdin.read())",
                    str(marker),
                ],
                input="dispatched",
                text=True,
                capture_output=True,
                timeout=0.005,
            )
    finally:
        trace.close()
    assert attempts == [1] and not marker.exists()
