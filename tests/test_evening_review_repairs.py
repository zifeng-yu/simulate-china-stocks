"""Regression coverage for attachment accounting, recovery proofs and model status."""

import io
import json
import sys
from datetime import datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from execution_fixtures import CODES, execution_book, set_quote
from test_models import FAKE_CREDENTIAL, model_project, prevent_network_and_real_credentials
from test_project_completion_audit import completed_workflow

from china_stock_sim import cli
from china_stock_sim.application.archive_finance import scheduling_identity
from china_stock_sim.application.workflow_due import PROOF_VERSION, WorkflowDueReuse
from china_stock_sim.market.disclosure_collect import MIB, DisclosureCollector, state_value
from china_stock_sim.market.providers import disclosures as http
from china_stock_sim.market.providers.http import HTTPProviderError
from china_stock_sim.market.statement_changes import install

assert execution_book and model_project and prevent_network_and_real_credentials


def test_pdf_accounting_survives_restart(tmp_path):
    now = datetime.fromisoformat("2026-11-25T20:00:00+08:00")
    init = {"seconds": 0, "batches": 0, "directories": 0, "pdf_count": 0, "pdf_bytes": 0}
    path = tmp_path / "data/state/disclosures/test-target.json"
    path.parent.mkdir(parents=True)

    def make(f):
        app = DisclosureCollector(tmp_path, clock=lambda: now, sleeper=lambda _: None, transport=f)
        app.target_path = path
        app.state = state_value(path, init)
        app.cutoff = now + timedelta(hours=12)
        app._reset_run()
        app._load_cooldown()
        app._start_batch(70, keep_from="2026-11-23")
        return app

    def reject(*a, **kw):
        raise http.DisclosureHTTPError(message="fixture", body_bytes=0, status_code=404)

    for _ in range(2):
        c = make(reject)
        for _ in range(4):
            with pytest.raises(HTTPProviderError):
                c._request("pdf", {"source": "cninfo"})
        assert c.state["pdf_bytes"] == 0
    PdfWriter = pytest.importorskip("pypdf").PdfWriter
    from china_stock_sim.market.disclosure_text import pdf_pages

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    output = io.BytesIO()
    writer.write(output)
    raw = output.getvalue()
    c = make(lambda *a, **kw: (raw, now.isoformat(), "fixture"))
    downloaded = c._request("pdf", {"source": "cninfo"})[0]
    assert downloaded == raw
    assert len(pdf_pages(downloaded, 5)) == 1
    assert state_value(path, {})["pdf_count"] == 9 and c.state["pdf_bytes"] == len(raw)

    def failed(n):
        def fail(*a, **kw):
            raise http.DisclosureHTTPError(message="fixture", body_bytes=n)

        return fail

    for n, charged in [(33, 33), (None, 12 * MIB), (-1, 12 * MIB), (12 * MIB + 1, 12 * MIB)]:
        c = make(failed(n))
        before = c.state["pdf_bytes"]
        with pytest.raises(HTTPProviderError):
            c._request("pdf", {"source": "sse"})
        assert state_value(path, {})["pdf_bytes"] == before + charged


@pytest.mark.parametrize("scenario,expected", [("404", 0), ("bad", 4), ("read_timeout", 0)])
def test_worker_reports_observed_bytes(monkeypatch, scenario, expected):
    stdin = SimpleNamespace(
        buffer=io.BytesIO(
            json.dumps(
                ["pdf", {"source": "cninfo", "path": "finalpage/2026-11-25/123.pdf"}, 5, 1024]
            ).encode()
        )
    )
    err = io.StringIO()
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(sys, "stderr", err)

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def getheader(self, key):
            return None

        def read1(self, _):
            if scenario == "read_timeout":
                raise TimeoutError()
            if getattr(self, "sent", False):
                return b""
            self.sent = True
            return b"junk"

    def open_(*a, **kw):
        if scenario == "404":
            raise HTTPError("https://fixture.invalid", 404, "absent", {}, None)
        return Response()

    monkeypatch.setattr(http, "build_opener", lambda *_: SimpleNamespace(open=open_))
    assert http.main() == 2
    issue = json.loads(err.getvalue())
    assert issue.get("body_bytes") == expected
    monkeypatch.setattr(
        http.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=2, stderr=err.getvalue().encode()),
    )
    with pytest.raises(http.DisclosureHTTPError) as exc:
        http.request("pdf", {"source": "cninfo", "path": "finalpage/2026-11-25/123.pdf"}, 5)
    assert exc.value.body_bytes == expected


@pytest.mark.parametrize(
    "enabled,configured,live",
    [
        (False, True, False),
        (True, True, False),
        (True, False, False),
        (False, False, False),
        (True, True, True),
    ],
)
def test_model_check_reports_scheduler_flag(
    model_project, monkeypatch, capsys, enabled, configured, live
):
    p = model_project / "configs/default.toml"
    s = p.read_text()
    i = s.index("[strategies.llm]")
    if enabled:
        p.write_text(s[:i] + s[i:].replace("enabled = false", "enabled = true", 1))
    if not configured:
        (model_project / ".env").unlink()
    calls = []

    def client(*args):
        calls.append(1)
        return SimpleNamespace(
            complete=lambda *a, **kw: SimpleNamespace(
                text='{"ok":true}', finish_reason="stop", usage={}
            )
        )

    monkeypatch.setattr(cli, "create_model_client", client)
    cmd = ["--root", str(model_project), "model-check"] + (["--live"] if live else [])
    assert cli.main(cmd) == (0 if configured else 2)
    raw = capsys.readouterr().out
    result = json.loads(raw)
    assert FAKE_CREDENTIAL not in raw and result["configured"] == configured
    assert (
        result["strategy_enabled"] == enabled
        and result["network_tested"] == live
        and len(calls) == int(live)
    )


def test_disclosure_only_and_late_bar(execution_book, monkeypatch):
    book = execution_book
    app = completed_workflow(book)
    install(book.market.repository)
    app.deadline = monotonic() + 3600
    app.observing = False
    app.due_reuse = WorkflowDueReuse(app)
    schedule = app._schedule()
    calls = []
    original = book.statement_input_changes

    def query(*a, **kw):
        calls.append(1)
        return original(*a, **kw)

    monkeypatch.setattr(book, "statement_input_changes", query)
    assert app._due("LLM", schedule) == []
    now = book._now().isoformat()
    book.market.repository.put(
        "disclosure",
        [
            {
                "code": CODES[0],
                "date": "2026-11-02",
                "document_id": "fixture:test",
                "available_at": now,
            }
        ],
        {"provider": "fixture", "fetched_at": now},
    )
    assert app._due("LLM", schedule) == []
    assert len(calls) == 1 and app.due_reuse.hits == 1
    set_quote(book, CODES[0], "2026-11-02", price="11.00", preclose="10.00", fetched=now)
    assert app._due("LLM", schedule) == app._calculate_due("LLM", schedule) and len(calls) == 3


@pytest.mark.parametrize(
    "market_change,policy,should_reuse",
    [
        ("disclosure_coverage", "S1", True),
        ("disclosure_document", "S1-LT", True),
        ("disclosure", "S4", False),
        ("unclassified", "LLM-Daily", False),
        ("mixed", "LLM-Daily", False),
        ("missing_delta", "LLM-Daily", False),
        ("legacy_proof", "LLM-Daily", False),
        ("changed_guard", "LLM-Daily", False),
        ("changed_dependency", "LLM-Daily", False),
    ],
)
def test_persisted_due_boundaries(tmp_path, market_change, policy, should_reuse):
    from china_stock_sim.common.policies import policy_digest
    from china_stock_sim.ledger.decision_evidence import verification_identity
    from china_stock_sim.market.storage import write_json

    now = datetime.fromisoformat("2026-11-25T19:00:00+08:00")
    schedule = {
        "completed_session": "2026-11-25",
        "planning_target": "2026-11-26",
        "trading_sessions": ["2026-11-25"],
        "state": "READY",
    }
    changes = {
        "mixed": [("disclosure", "", ""), ("bar", "SH600000", "2026-11-25")],
        "missing_delta": None,
    }.get(
        market_change,
        [(market_change if not market_change.startswith("changed_") else "disclosure", "", "")],
    )
    book = SimpleNamespace(
        workflow_due_guard=lambda a: "changed" if market_change == "changed_guard" else "book",
        get_account_policy=lambda *a: {"policy": {"strategy_id": policy}},
    )
    market = SimpleNamespace(
        statement_changes=lambda t, **kw: {
            "token": "after",
            "changes": changes if t == "start" else [],
        },
        statement_dependencies_unchanged=lambda _: market_change != "changed_dependency",
    )
    app = SimpleNamespace(
        root=tmp_path,
        scheduled=True,
        run_id="fixture",
        _now=lambda: now,
        _remaining=lambda: 100,
        ledger=book,
        market=market,
        settings=SimpleNamespace(accounts=[SimpleNamespace(id="A")]),
    )
    guard = WorkflowDueReuse(app)
    position = (guard._boundary(now, schedule), "book", None)
    proof = {
        "version": PROOF_VERSION,
        "validator": scheduling_identity(verification_identity()),
        "account": "A",
        "position": guard._key(position),
        "token": "start",
        "files": {},
    }
    if market_change == "legacy_proof":
        proof.pop("version")
    write_json(guard._checkpoint("A"), {"proof": proof, "sha256": policy_digest(proof)})
    assert WorkflowDueReuse(app).confirmed_empty("A", schedule) == should_reuse


def test_review_telemetry_uses_actual_dates_and_identifies_missing_proof(execution_book):
    from china_stock_sim.runtime.recording import run_observed

    book = execution_book
    workflow = completed_workflow(book)
    schedule = workflow._schedule()
    workflow.scheduled = True
    workflow.run_id = "review-probe"
    workflow.deadline = monotonic() + 100
    account = "LLM"
    guard = WorkflowDueReuse(workflow)

    def check():
        assert not guard.confirmed_empty(account, schedule)
        return book.statement_input_changes(account, schedule["completed_session"])

    before = {p for p in (book.root / "logs/runtime").glob("*/*.jsonl")}
    result = run_observed(book.root, "workflow", check)
    assert result["state"] == "READY"
    new_logs = set((book.root / "logs/runtime").glob("*/*.jsonl")) - before
    assert len(new_logs) == 1
    events = [json.loads(line) for line in new_logs.pop().read_text().splitlines()]
    proof = next(row for row in events if row.get("kind") == "workflow.due_proof")
    review = next(row for row in events if row.get("kind") == "workflow.statement_review")
    assert (
        proof["reason"] == "NO_CURRENT_PROOF"
        and proof["target_session"] == schedule["planning_target"]
    )
    assert review["reviewed_dates"] > 0 and review["active_ms"] >= 0
    assert review["account_id"] == account and review["session"] == schedule["completed_session"]


def test_unchanged_conflict_proof_expires_on_observation_visibility_without_new_write(execution_book):
    from china_stock_sim.application.workflow_due import UNCHANGED_CONFLICT_VERSION
    from china_stock_sim.common.policies import policy_digest
    from china_stock_sim.ledger.decision_evidence import verification_identity
    from china_stock_sim.market.storage import write_json

    book = execution_book
    market = book.market
    install(market.repository)
    now = [book._now().replace(hour=12, minute=0, second=0, microsecond=0)]
    future = now[0] + timedelta(minutes=1)
    set_quote(book, CODES[0], now[0].date().isoformat(), fetched=future.isoformat())
    app = SimpleNamespace(root=book.root, market=market, ledger=book, settings=book.settings,
                          run_id='sample', scheduled=True, _now=lambda: now[0], _remaining=lambda: 100)
    guard = WorkflowDueReuse(app)
    day = now[0].date().isoformat()
    schedule = {'state': 'READY', 'trading_sessions': [day], 'completed_session': day,
                'planning_target': day}
    pos = guard._position('LLM', schedule, None)
    raw = next(p for p in market.repository.objects.rglob('*') if p.is_file())
    stat = raw.stat()
    files = {str(raw.relative_to(book.root)): [stat.st_dev, stat.st_ino, stat.st_size,
                                                 stat.st_mtime_ns, stat.st_ctime_ns]}
    proof = {'version': UNCHANGED_CONFLICT_VERSION, 'validator': scheduling_identity(verification_identity()),
             'account': 'LLM', 'position': guard._key(pos), 'token': pos[2]['token'], 'files': files}
    write_json(guard._checkpoint('LLM'), {'proof': proof, 'sha256': policy_digest(proof)})
    assert guard.confirmed_empty('LLM', schedule)
    now[0] = future
    delta = market.statement_changes(proof['token'], knowledge_cutoff=future.isoformat())
    assert delta['token']['sequence'] == proof['token']['sequence'] and delta['changes']
    assert not guard.confirmed_empty('LLM', schedule)
