"""Transactional market change positions for incremental statement review."""

import sqlite3
from uuid import uuid4
from zoneinfo import ZoneInfo

from china_stock_sim.market.contracts import aware_time

_LIMIT = 5000
_TRIGGERS = {
    'statement_observation_insert': (
        'CREATE TRIGGER statement_observation_insert AFTER INSERT ON observations BEGIN '
        'INSERT INTO statement_changes(kind, code, session) VALUES(NEW.kind, NEW.code, NEW.session); END'),
    'statement_observation_update': (
        'CREATE TRIGGER statement_observation_update AFTER UPDATE ON observations BEGIN '
        "INSERT INTO statement_changes(kind, code, session) VALUES('reset', '', ''); END"),
    'statement_observation_delete': (
        'CREATE TRIGGER statement_observation_delete AFTER DELETE ON observations BEGIN '
        "INSERT INTO statement_changes(kind, code, session) VALUES('reset', '', ''); END"),
}


def _generation(db):
    rows = dict(db.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN (?, ?, ?)",
        tuple(_TRIGGERS)))
    if rows != _TRIGGERS:
        return None
    generation = db.execute('SELECT generation FROM statement_change_generation').fetchone()
    return generation[0] if generation else None


def install(repository):
    """Explicit maintenance. Never invoked by read, init, update or workflow."""
    if not repository.path.is_file():
        return {'state': 'NOT_FOUND', 'reason': 'MARKET_DATABASE_NOT_INITIALIZED'}
    with repository.writer(), repository.connection(write=True) as db:
        db.execute('BEGIN IMMEDIATE')
        if _generation(db):
            return {'state': 'ALREADY_APPLIED'}
        db.execute('CREATE TABLE statement_change_generation(generation TEXT PRIMARY KEY)')
        db.execute('CREATE TABLE statement_changes('
                   'sequence INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, '
                   'code TEXT NOT NULL, session TEXT NOT NULL)')
        db.execute('CREATE INDEX statement_observation_availability ON observations(available_at)')
        db.execute('INSERT INTO statement_change_generation VALUES(?)', (uuid4().hex,))
        for sql in _TRIGGERS.values():
            db.execute(sql)
    return {'state': 'APPLIED'}


def changes(repository, checkpoint, cutoff):
    """Return one consistent prefix plus facts crossing the knowledge boundary."""
    utc = ZoneInfo('UTC')
    upper = aware_time(cutoff).astimezone(utc).isoformat()
    try:
        identity = repository.path.stat()
        with repository.connection() as db:
            if db is None:
                return None
            db.execute('BEGIN')
            generation = _generation(db)
            if not generation:
                return None
            sequence = db.execute('SELECT COALESCE(MAX(sequence), 0) FROM statement_changes').fetchone()[0]
            token = {'generation': generation, 'identity': [identity.st_dev, identity.st_ino],
                     'sequence': sequence, 'cutoff': upper}
            if not checkpoint:
                return {'token': token, 'changes': None}
            if (checkpoint['generation'] != generation or checkpoint['identity'] != token['identity']
                    or not 0 <= checkpoint['sequence'] <= sequence or checkpoint['cutoff'] > upper):
                return {'token': token, 'changes': None}
            rows = db.execute(
                'SELECT sequence,kind,code,session FROM statement_changes WHERE sequence > ? '
                'ORDER BY sequence LIMIT ?',
                (checkpoint['sequence'], _LIMIT + 1)).fetchall()
            visible = db.execute(
                'SELECT kind,code,session FROM observations WHERE available_at > ? AND available_at <= ? LIMIT ?',
                (checkpoint['cutoff'], upper, _LIMIT + 1)).fetchall()
            current = repository.path.stat()
            if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                return None
            if len(rows) > _LIMIT or len(visible) > _LIMIT or len(rows) != sequence - checkpoint['sequence']:
                return {'token': token, 'changes': None}
            scope = {tuple(row)[1:] for row in rows} | {tuple(row) for row in visible}
            if any(r[0] == 'reset' for r in scope):
                return {'token': token, 'changes': None}
            return {'token': token, 'changes': sorted(scope)}
    except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
        return None
