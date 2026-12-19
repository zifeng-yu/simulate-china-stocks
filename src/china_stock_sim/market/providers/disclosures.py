"""Bounded public disclosure transport. No arbitrary network addresses or redirects."""

import json
import re
import subprocess
import sys
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from china_stock_sim.market.providers.http import (
    HTTPProviderError,
    _NoRedirect,
    retry_after,
    transport_reason,
)
from china_stock_sim.market.repository import timestamp
from china_stock_sim.runtime.net_time import network_wait, transport_capture, transport_worker

CN = "https://www.cninfo.com.cn"
REFERER = CN + "/new/commonUrl?url=disclosure/list/notice"
SSE = "https://www.sse.com.cn"
SZSE = "https://www.szse.cn"
PDF_BYTES = 12 * 1024 * 1024
JSON_BYTES = 2_000_000


def attachment(source, path):
    """Return a tagged, validated route, not a supplier-controlled URL."""
    patterns = {
        "cninfo": r"finalpage/\d{4}-\d{2}-\d{2}/[0-9]+\.[pP][dD][fF]",
        "sse": r"/disclosure/listedinfo/announcement/c/new/\d{4}-\d{2}-\d{2}/[A-Za-z0-9_-]+\.pdf",
        "szse": r"/disc/disk\d{2}/finalpage/\d{4}-\d{2}-\d{2}/[A-Za-z0-9_-]+\.pdf",
    }
    hosts = {"cninfo": "https://static.cninfo.com.cn/", "sse": "https://static.sse.com.cn",
             "szse": "https://disc.static.szse.cn"}
    if not isinstance(path, str) or source not in patterns or not re.fullmatch(patterns[source], path):
        raise ValueError("公告附件地址不在允许范围")
    return hosts[source] + path


def endpoint(kind, params):
    if kind == "pdf":
        return attachment(params["source"], params["path"]), None, REFERER, PDF_BYTES
    if kind == "issuers":
        if params["market"] not in ("SH", "SZ"):
            raise ValueError("未知市场")
        # The vendor serves both markets in this file despite its name.
        return CN + "/new/data/szse_stock.json", None, REFERER, JSON_BYTES
    if kind == "cninfo":
        return CN + "/new/hisAnnouncement/query", urlencode(params).encode(), REFERER, JSON_BYTES
    if kind == "sse":
        return ("https://query.sse.com.cn/security/stock/queryCompanyBulletin.do?"
                + urlencode(params), None, SSE + "/disclosure/listedinfo/announcement/", JSON_BYTES)
    if kind == "szse":
        return (
            SZSE + "/api/disc/announcement/annList",
            json.dumps(params).encode(),
            SZSE + "/disclosure/listed/notice/index.html",
            JSON_BYTES,
        )
    raise ValueError("未知公告来源")


class DisclosureHTTPError(HTTPProviderError):
    def __init__(self, *, body_bytes=None, transport_reason=None, transport_phase=None, **issue):
        super().__init__(**issue)
        self.body_bytes = body_bytes
        self.transport_reason = transport_reason
        self.transport_phase = transport_phase


def request(kind, params, timeout, *, max_bytes=None):
    """Exactly one request. Parent kills the worker if the transfer stalls/trickles."""
    url, _, _, limit = endpoint(kind, params)
    if max_bytes is not None:
        limit = min(limit, max_bytes)
    try:
        with transport_capture('disclosure') as trace:
            result = trace.run(
                subprocess.run,
                [sys.executable, "-m", __name__], input=json.dumps(
                    [kind, params, timeout, limit], ensure_ascii=True).encode(),
                capture_output=True, timeout=timeout, check=False,
            )
    except subprocess.TimeoutExpired as exc:
        raise DisclosureHTTPError(message="公告请求达到总超时", retryable=True,
                                  transport_reason="WORKER_TIMEOUT", transport_phase=getattr(trace, "last_phase", None) or "WORKER") from exc
    if result.returncode:
        try:
            issue = json.loads(result.stderr)
        except ValueError:
            raise HTTPProviderError("公告采集子进程失败", retryable=True) from None
        raise DisclosureHTTPError(**issue)
    return result.stdout, timestamp(), url


def main():
    body_bytes = None
    reading_body = False
    try:
        kind, params, timeout, cap = json.loads(sys.stdin.buffer.read(8192))
        url, body, referer, limit = endpoint(kind, params)
        limit = min(cap, limit)
        req = Request(url, data=body, headers={
            "Referer": referer, "User-Agent": "ChinaStockSim/0.1",
            "Content-Type": "application/json" if kind == "szse" else
            "application/x-www-form-urlencoded",
            "Accept": "application/pdf" if kind == "pdf" else "application/json",
        })
        opener = build_opener(_NoRedirect())
        with network_wait(phase="OPEN"):
            opened = opener.open(req, timeout=min(timeout, 15) if kind == "pdf" else timeout)
        with opened as response:
            if response.status != 200:
                body_bytes = 0
                raise HTTPProviderError("公告来源返回非成功状态", retryable=True)
            reading_body = True
            with network_wait(phase="RESPONSE_BODY"):
                if kind == "pdf":
                    body_bytes = 0
                    expected = response.getheader("Content-Length")
                    if expected and expected.isdecimal() and int(expected) > limit:
                        raise DisclosureHTTPError(message="公告正文超过本次字节上限", category="FORMAT",
                                                  transport_reason="PDF_SIZE_LIMIT")
                    buf = bytearray()
                    while body_bytes < limit + 1:
                        chunk = response.read1(min(65536, limit + 1 - body_bytes))
                        if not chunk:
                            break
                        buf.extend(chunk)
                        body_bytes += len(chunk)
                    if expected and expected.isdecimal() and body_bytes != int(expected):
                        raise DisclosureHTTPError(message="公告正文传输不完整", retryable=True,
                                                  transport_reason="PDF_INCOMPLETE")
                    raw = bytes(buf)
                else:
                    raw = response.read(limit + 1)
            body_bytes = len(raw)
        if len(raw) > limit:
            raise DisclosureHTTPError(message="公告正文超过本次字节上限", category="FORMAT",
                                      transport_reason="PDF_SIZE_LIMIT" if kind == "pdf" else "DIRECTORY_SIZE_LIMIT")
        if kind == "pdf" and not raw.startswith(b"%PDF-"):
            raise DisclosureHTTPError(message="公告正文非PDF", category="FORMAT", transport_reason="PDF_FORMAT_INVALID")
        sys.stdout.buffer.write(raw)
        return 0
    except HTTPError as exc:
        if not reading_body:
            body_bytes = 0
        issue = {"message": f"公告来源 HTTP {exc.code}",
                 "retryable": exc.code in (408, 425, 429) or exc.code >= 500,
                 "retry_after_seconds": retry_after(exc.headers.get("Retry-After")),
                 "status_code": exc.code}
    except HTTPProviderError as exc:
        issue = {"message": str(exc), "retryable": exc.retryable, "category": exc.category}
        if getattr(exc, "transport_reason", None):
            issue["transport_reason"] = exc.transport_reason
    except (URLError, TimeoutError, OSError, IncompleteRead) as exc:
        issue = {"message": "公告来源网络错误", "retryable": True, "transport_reason": transport_reason(exc)}
    except (ValueError, KeyError, TypeError):
        issue = {"message": "公告请求无效", "category": "FORMAT"}
    issue["transport_phase"] = "RESPONSE_BODY" if reading_body else "OPEN"
    if body_bytes is not None:
        issue["body_bytes"] = body_bytes
    sys.stderr.write(json.dumps(issue, ensure_ascii=True))
    return 2


if __name__ == "__main__":
    with transport_worker():
        raise SystemExit(main())
