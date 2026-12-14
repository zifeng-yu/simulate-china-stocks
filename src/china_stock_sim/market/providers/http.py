"""Small public HTTP transport with a process deadline and server cooldown metadata."""

import errno
import hashlib
import json
import math
import socket
import ssl
import subprocess
import sys
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from china_stock_sim.runtime.net_time import network_wait, transport_capture, transport_worker

from .baostock import ProviderError

MAX_BYTES = 2_000_000
ALLOWED_ENDPOINTS = {
    ("proxy.finance.qq.com", "/ifzqgtimg/appstock/app/newfqkline/get"),
    ("datacenter-web.eastmoney.com", "/api/data/v1/get"),
}


def transport_reason(exc):
    """Return a bounded diagnostic without serializing URLs, addresses, headers or message text."""
    cause = getattr(exc, 'reason', exc)
    if isinstance(cause, IncompleteRead):
        return "INCOMPLETE_RESPONSE"
    if isinstance(cause, ssl.SSLCertVerificationError):
        return 'TLS_CERTIFICATE_REJECTED'
    if isinstance(cause, ssl.SSLError):
        return 'TLS_NEGOTIATION_FAILED'
    if isinstance(cause, socket.gaierror):
        return 'DNS_LOOKUP_FAILED'
    if isinstance(cause, TimeoutError):
        return 'SOCKET_TIMEOUT'
    return {errno.ECONNRESET: 'CONNECTION_RESET', errno.EPIPE: 'CONNECTION_LOST',
            errno.ECONNREFUSED: 'CONNECTION_REFUSED', errno.ENETUNREACH: 'NETWORK_UNREACHABLE',
            errno.EHOSTUNREACH: 'HOST_UNREACHABLE', errno.ETIMEDOUT: 'SOCKET_TIMEOUT'}.get(
                getattr(cause, 'errno', None), 'TRANSPORT_CAUSE_UNREPORTED')


class HTTPProviderError(ProviderError):
    def __init__(
        self, message, *, retryable=False, retry_after_seconds=None, status_code=None, category=None,
        transport_phase=None, transport_reason=None,
    ):
        super().__init__(message, retryable=retryable, category=category,
                         transport_phase=transport_phase, transport_reason=transport_reason)
        self.retry_after_seconds = retry_after_seconds
        self.status_code = status_code


def retry_after(value: str | None, now: datetime | None = None) -> int | None:
    if not value:
        return None
    if value.strip().isdigit():
        return int(value.strip())
    try:
        timestamp = parsedate_to_datetime(value)
        if timestamp.tzinfo is None:
            return None
        return max(0, math.ceil((timestamp - (now or datetime.now(timezone.utc))).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


def _validate_url(url):
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port not in {None, 443}
        or (parsed.hostname, parsed.path) not in ALLOWED_ENDPOINTS
    ):
        raise HTTPProviderError("公开行情请求地址不在适配器白名单内")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPProviderError("公开行情接口发生重定向，需要核实来源地址")


def _download(url: str, timeout: float) -> dict:
    _validate_url(url)
    request = Request(
        url, headers={"Accept": "application/json", "User-Agent": "ChinaStockSim/0.1"}
    )
    try:
        opener = build_opener(_NoRedirect())
        with network_wait(phase="OPEN"):
            opened = opener.open(request, timeout=timeout)
        with opened as response:
            with network_wait(phase="RESPONSE_BODY"):
                raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise HTTPProviderError("公开行情响应超出大小限制", category="FORMAT")
            status = response.status
    except HTTPError as exc:
        raise HTTPProviderError(
            f"公开行情 HTTP {exc.code}",
            retryable=exc.code in {408, 425, 429} or 500 <= exc.code <= 599,
            retry_after_seconds=retry_after(exc.headers.get("Retry-After")),
            status_code=exc.code,
        ) from exc
    except IncompleteRead as exc:
        raise HTTPProviderError("公开行情响应正文未完整接收", retryable=True, category="NETWORK",
                                transport_phase="RESPONSE_BODY", transport_reason="INCOMPLETE_RESPONSE") from exc
    except (URLError, TimeoutError, OSError) as exc:
        cause = getattr(exc, "reason", exc)
        category = "TLS_REJECTED" if isinstance(cause, ssl.SSLCertVerificationError) else "NETWORK"
        raise HTTPProviderError(f"公开行情网络失败: {exc}", retryable=True, category=category) from exc
    try:
        raw_text = raw.decode("utf-8")
        payload = json.loads(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPProviderError(
            "公开行情返回非 UTF-8 JSON，不能作为成功数据", category="FORMAT"
        ) from exc
    return {
        "payload": payload,
        "raw_text": raw_text,
        "source_url": url,
        "http_status": status,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "fetched_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
    }


def fetch_json(url: str, *, timeout: float = 20) -> dict:
    """One request only; caller owns retries and must honor retry_after_seconds."""
    _validate_url(url)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("HTTP 超时必须为有限正数")
    try:
        with transport_capture('market') as trace:
            process = trace.run(
                    subprocess.run,
                [sys.executable, "-m", "china_stock_sim.market.providers.http"],
                input=json.dumps({"url": url, "timeout": timeout}),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
                check=False,
            )
    except subprocess.TimeoutExpired as exc:
        raise HTTPProviderError("公开行情请求达到总超时，子进程已终止", retryable=True, category="LOCAL_TIMEOUT",
                                transport_phase=trace.last_phase or "WORKER", transport_reason="WORKER_TIMEOUT") from exc
    except OSError as exc:
        raise HTTPProviderError("无法启动公开行情子进程") from exc
    try:
        result = json.loads(process.stdout)
    except json.JSONDecodeError as exc:
        raise HTTPProviderError("公开行情子进程没有返回有效结果", category="FORMAT") from exc
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        raise HTTPProviderError("公开行情子进程返回无效状态", category="FORMAT")
    if not result["ok"]:
        raise HTTPProviderError(
            result.get("error", "公开行情请求失败"),
            retryable=result.get("retryable") is True,
            retry_after_seconds=result.get("retry_after_seconds"),
            status_code=result.get("status_code"),
            category=result.get("category"), transport_reason=result.get("transport_reason"),
            transport_phase=result.get("transport_phase"),
        )
    if process.returncode != 0:
        raise HTTPProviderError("公开行情子进程异常退出", retryable=True)
    return result["data"]


def main():
    socket.setdefaulttimeout(10)
    try:
        request = json.loads(sys.stdin.read(8193))
        if not isinstance(request, dict) or set(request) != {"url", "timeout"}:
            raise HTTPProviderError("无效的公开行情请求")
        data = _download(request["url"], request["timeout"])
        result = {"ok": True, "data": data}
    except HTTPProviderError as exc:
        result = {
            "ok": False,
            "error": str(exc),
            "retryable": exc.retryable,
            "retry_after_seconds": exc.retry_after_seconds,
            "status_code": exc.status_code,
            "category": exc.category, "transport_phase": exc.transport_phase,
            "transport_reason": exc.transport_reason,
        }
    except Exception as exc:
        result = {
            "ok": False,
            "error": f"公开行情适配错误: {type(exc).__name__}",
            "retryable": False,
            "category": "CONFIGURATION",
        }
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    with transport_worker():
        raise SystemExit(main())
