"""Cutoff-consistent display queries shared by every account in a publication."""

from contextlib import contextmanager
from inspect import Parameter, signature

from china_stock_sim.ledger.report_inputs import ReportDeferred
from china_stock_sim.market.raw_validation import RawValidationScope
from china_stock_sim.market.storage import digest


class _DisplayEvidence(RawValidationScope):
    """Remember verified raw identities until the HTML switch, including evicted bodies."""

    def __init__(self, root):
        super().__init__(root)
        self.guards = {}
        self.changed = False
        self.replay = False

    def read(self, reference, active=None):
        try:
            result = super().read(reference, active)
        except (OSError, ValueError, TypeError):
            self.replay = True
            raise
        if result.identities is None or len(self.guards) + len(result.identities) > 8192:
            self.replay = True
        else:
            for name, identity in result.identities.items():
                if self.guards.setdefault(name, identity) != identity:
                    self.changed = True
        return result

    def check(self, market):
        try:
            valid = not self.changed and self._unchanged(self.guards)
        except (OSError, ValueError):
            valid = False
        if valid and self.replay:
            queries = market.capture()
            if queries is not None:
                valid = ReportMarket(market.source, market.cutoff).matches(queries)
        if not valid:
            raise ReportDeferred("REPORT_INPUT_CHANGED")


@contextmanager
def display_evidence(source):
    repository = getattr(source, "repository", None)
    if not callable(getattr(repository, "validation_scope", None)):
        yield None
        return
    evidence = _DisplayEvidence(repository.root)
    try:
        with repository.validation_scope(evidence):
            yield evidence
    finally:
        evidence.close()


class ReportMarket:
    METHODS = {"prices": 3, "security": 1, "calendar_operation": 2, "index_quote": 2}

    def __init__(self, source, cutoff):
        self.source = source
        self.cutoff = cutoff
        self.values = {}
        self.proofs = {}
        self.complete = True

    def query(self, method, args):
        key = (method, *args)
        if key not in self.values:
            try:
                call = getattr(self.source, method)
                # Older display adapters implement only index_quote(code, session).
                if method == "index_quote" and not any(
                    p.name == "knowledge_cutoff" or p.kind == Parameter.VAR_KEYWORD
                    for p in signature(call).parameters.values()
                ):
                    result = call(*args)
                else:
                    result = call(*args, knowledge_cutoff=self.cutoff)
                state, data = (
                    (result.get("state"), result.get("data"))
                    if isinstance(result, dict)
                    else (result.state, result.data)
                )
                self.proofs[key] = digest([state, data])
                self.values[key] = result
            except Exception:
                self.complete = False
                raise
        return self.values[key]

    def __getattr__(self, name):
        if name not in self.METHODS:
            raise AttributeError(name)
        return lambda *args, **kwargs: self.query(name, args)

    def capture(self):
        if self.complete and len(self.proofs) <= 2048:
            return [[*key, checksum] for key, checksum in sorted(self.proofs.items())]
        return None

    def matches(self, rows):
        if not isinstance(rows, list) or len(rows) > 2048:
            return False
        for row in rows:
            if not isinstance(row, list) or len(row) < 3:
                return False
            method, *args, checksum = row
            if (
                self.METHODS.get(method) != len(args)
                or not all(isinstance(a, str) and len(a) <= 100 for a in args)
                or (method == "calendar_operation" and args[0] != "previous_session")
            ):
                return False
            try:
                self.query(method, args)
            except Exception:
                return False
            if self.proofs[(method, *args)] != checksum:
                return False
        return True
