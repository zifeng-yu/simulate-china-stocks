"""Disposable proofs for successful scheduled distribution collection."""

from datetime import timedelta
from hashlib import sha256
from json import dumps
from pathlib import Path
from sqlite3 import Error as SQLiteError
from zoneinfo import ZoneInfo

from china_stock_sim.market.contracts import aware_time
from china_stock_sim.market.freshness import collection_floor
from china_stock_sim.market.statement_changes import changes
from china_stock_sim.market.statement_fingerprint import files_unchanged, fingerprint
from china_stock_sim.market.storage import atomic_text, digest, read_json

_LIMIT = 1024 * 1024
_SHANGHAI = ZoneInfo('Asia/Shanghai')
_EVENT_KINDS = {'event', 'event_batch', 'coverage'}


def _implementation():
    package = Path(__file__).parent
    return digest({name: sha256((package / name).read_bytes()).hexdigest() for name in (
        'update.py', 'events.py', 'freshness.py', 'repository.py', 'service.py', 'raw_validation.py',
        'contracts.py', 'quality.py', 'storage.py', 'tax_facts.py',
        'statement_changes.py', 'statement_fingerprint.py', 'event_collection_reuse.py')})


class EventCollectionReuse:
    def __init__(self, updater, blocked):
        self.updater = updater
        self.repository = updater.repository
        self.blocked = blocked
        self.coverages = {}
        self.hits = 0
        self.implementation = _implementation()

    def _binding(self, code, ranges):
        return {'version': 1, 'as_of': self.updater.job['as_of'], 'code': code,
                'purpose': 'events', 'ranges': ranges, 'implementation': self.implementation}

    def _path(self, code):
        path = self.repository.root
        for part in ('data', 'state', 'verification', 'event-collection', digest(code) + '.json'):
            path /= part
            if path.is_symlink():
                raise ValueError('权益复用凭证路径不能使用符号链接')
        return path

    def _request_inputs(self, code, ranges, now):
        updater = self.updater
        specs = [('baostock', 'dividends', {'code': code, 'year': year})
                 for year in sorted({year for start, end in ranges
                                     for year in range(int(start[:4]), int(end[:4]) + 1)})]
        specs.append(('eastmoney', 'events', {'code': code}))
        result = {}
        for source, query, params in specs:
            identity = updater._request_identity(source, query, params)
            key = digest(identity)
            group = digest({'source': source, 'query': query, 'params': params})
            if self.blocked.get(group, set()) - {key}:
                return None
            previous = self.repository.request_state(key)
            if (previous.get('identity') != identity or previous.get('state') != 'OK'
                    or (previous.get('server_retry_at')
                        and aware_time(previous['server_retry_at']) > now)):
                return None
            reference = previous['raw_reference']
            result[key] = {'state_digest': digest(previous), 'raw_reference': reference}
        return result

    def _fresh(self, requests, now):
        floor = collection_floor(self.updater.job['as_of'])
        for item in requests.values():
            fetched = aware_time(item['fetched_at'])
            same_day = fetched.astimezone(_SHANGHAI).date() == now.astimezone(_SHANGHAI).date()
            if not (floor <= fetched <= now and (same_day or now - fetched <= timedelta(hours=8))):
                return False
        return True

    def _position(self, token, code, now):
        value = changes(self.repository, token, now)
        if not value or (token is not None and (value['changes'] is None or any(
                kind in _EVENT_KINDS and changed_code == code
                for kind, changed_code, _ in value['changes']))):
            return None
        return value['token']

    def _match(self, body, binding):
        if body['binding'] != binding:
            return False
        now = self.updater.clock()
        code, ranges = binding['code'], binding['ranges']
        current = self._request_inputs(code, ranges, now)
        token = self._position(body['token'], code, now)
        if current is None or token is None:
            return False
        if not self._fresh(body['requests'], now) or current != {
                key: {k: v for k, v in value.items() if k != 'fetched_at'}
                for key, value in body['requests'].items()}:
            return False
        files = body['files']
        if (not files or len(files) > 4096 or not files_unchanged(self.repository, files)
                or not self._exact_coverage(body['coverages'], code, ranges, now)):
            return False
        final = self.updater.clock()
        return (now <= final and self._fresh(body['requests'], final)
                and self._request_inputs(code, ranges, final) == current
                and self._position(token, code, final) is not None)

    def _exact_coverage(self, coverages, code, ranges, now):
        if len(coverages) != len(ranges):
            return False
        with self.repository.connection() as db:
            if db is None:
                return False
            for (start, end), receipt in zip(ranges, coverages, strict=True):
                key = digest({'code': code, 'purpose': 'events', 'start': start, 'end': end})
                row = db.execute(
                    "SELECT * FROM observations WHERE kind='coverage' AND record_key=? "
                    "ORDER BY available_at DESC,rowid DESC LIMIT 1", (key,)).fetchone()
                if row is None or aware_time(row['available_at']) > now:
                    return False
                fact = self.repository._decode(row, verify=False)
                if ({'id': fact['id'], 'payload': fact['payload'], 'raw_ref': fact['raw_ref']}
                        != receipt):
                    return False
        return True

    def permits(self, code, ranges):
        self.coverages.clear()
        if not ranges:
            return False
        try:
            path = self._path(code)
            if path.stat().st_size > _LIMIT:
                return False
            document = read_json(path)
            body = document['body']
            if document['sha256'] != digest(body) or not self._match(body, self._binding(code, ranges)):
                return False
            self.hits += len(ranges)
            return True
        except (OSError, SQLiteError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return False

    def _content(self, response):
        # Both adapters validated their physical exchange response before this point. Only this
        # Eastmoney display counter is ignored; any new source field, membership or value varies the key.
        body = {key: value for key, value in response.items() if key not in {"fetched_at", "raw_pages"}}
        if response["provider"] == "eastmoney_events":
            body["rows"] = [{k: v for k, v in row.items() if k != "EX_DIVIDEND_DAYS"}
                            for row in response["rows"]]
        return digest(body)

    def equivalent_batch(self, code, batch_key, response, end):
        """A newly fetched response can corroborate an already proved normalization for this as-of."""
        try:
            path = self._path([code, batch_key])
            if path.stat().st_size > 8192:
                return False
            envelope = read_json(path)
            body = envelope["body"]
            if (envelope["sha256"] != digest(body) or body["implementation"] != self.implementation
                    or body["as_of"] != self.updater.job["as_of"] or body["fingerprint"] != self._content(response)):
                return False
            key = digest({"code": code, "batch_key": batch_key})
            with self.repository.connection() as conn:
                row = conn.execute("SELECT id FROM observations WHERE kind='event_batch' AND record_key=? "
                                   "ORDER BY available_at DESC,rowid DESC LIMIT 1", (key,)).fetchone()
            if not row or row[0] != body["batch"]:
                return False
            prior, = self.repository.by_ids([row[0]])
            if (prior["provider"] != response["provider"] or prior["payload"]["code"] != code
                    or prior["payload"]["batch_key"] != batch_key or prior["payload"]["date"] != end
                    or aware_time(prior["available_at"]) > aware_time(response["fetched_at"])):
                return False
            original = self.repository.read_validated_raw(prior["raw_ref"])
            if self._content(original) != body["fingerprint"]:
                return False
            members = self.repository.by_ids(prior["payload"]["members"])
            # A byte-identical response is not semantically equivalent across
            # the publication date: a fact previously dated in the future
            # must be normalized using the newly observed fetch time.
            if any("PUBLICATION_DATE_AFTER_FETCH" in m["payload"].get("conflicts", ())
                   and m["payload"].get("published_date")
                   and m["payload"]["published_date"] <= aware_time(response["fetched_at"]).date().isoformat()
                   for m in members):
                return False
            return True
        except (OSError, SQLiteError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return False

    def remember_batch(self, code, batch_key, response, identity):
        try:
            value = {"implementation": self.implementation, "as_of": self.updater.job["as_of"],
                     "fingerprint": self._content(response), "batch": identity}
            atomic_text(self._path([code, batch_key]), dumps({"body": value, "sha256": digest(value)}))
        except (OSError, ValueError, TypeError):
            pass

    def remember_coverage(self, identity, payload, responses):
        self.coverages[(payload['start'], payload['end'])] = {
            'id': identity, 'payload': payload,
            'sources': ['data/raw/market/' + digest(response) + '.json' for response in responses]}

    def remember(self, code, ranges):
        if not ranges or not all(tuple(pair) in self.coverages for pair in ranges):
            return
        try:
            self._remember(code, ranges)
        except (OSError, SQLiteError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            # A successful ordinary collection stays successful if its proof cannot be published.
            pass

    def _remember(self, code, ranges):
        now = self.updater.clock()
        token = self._position(None, code, now)
        if token is None:
            return
        requests = self._request_inputs(code, ranges, now)
        if requests is None:
            return
        for item in requests.values():
            raw = self.repository._validated_raw(item['raw_reference'])
            item['fetched_at'] = raw['fetched_at']
        if not self._fresh(requests, now):
            return
        # See the exact facts accepted by the normal updater plus all visible
        # event batches and their retained members, including older members.
        deps = fingerprint(self.repository, 'events', {
            'code': code, 'knowledge_cutoff': now.isoformat()}, include_files=True)
        if deps['state'] != 'READY' or not deps['files'] or len(deps['files']) > 4096:
            return
        files = deps['files']
        if not all(item['raw_reference'] in files for item in requests.values()):
            return
        for reference in files:
            self.repository.validate_raw(reference)
        coverages = []
        for pair in ranges:
            receipt = self.coverages[tuple(pair)]
            fact = self.repository.by_ids([receipt['id']])[0]
            raw = self.repository._validated_raw(fact['raw_ref'])
            if (fact['payload'] != receipt['payload'] or raw['dependencies'] != receipt['sources']
                    or fact['raw_ref'] not in files
                    or not all(reference in files for reference in receipt['sources'])):
                return
            coverages.append({'id': fact['id'], 'payload': fact['payload'], 'raw_ref': fact['raw_ref']})
        final = self.updater.clock()
        if (final < now or not self._fresh(requests, final)
                or self._position(token, code, final) is None
                or not self._exact_coverage(coverages, code, ranges, final)
                or not files_unchanged(self.repository, files)):
            return
        body = {'binding': self._binding(code, ranges), 'token': token, 'requests': requests,
                'files': files, 'coverages': coverages}
        value = dumps({'body': body, 'sha256': digest(body)}, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False) + '\n'
        if len(value.encode('utf-8')) <= _LIMIT:
            atomic_text(self._path(code), value)
