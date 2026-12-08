"""Durable, model-independent NIGHTMARE alarms and checkpoint events."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time

import quota

SCHEMA = '''
CREATE TABLE IF NOT EXISTS alarms (
  job TEXT PRIMARY KEY, generation INTEGER NOT NULL, due REAL, state TEXT NOT NULL,
  failures INTEGER NOT NULL, snapshot TEXT, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alarm_events (
  id INTEGER PRIMARY KEY, job TEXT NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alarm_checkpoints (
  job TEXT PRIMARY KEY, revision INTEGER NOT NULL, body TEXT NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS alarm_workers (
  name TEXT PRIMARY KEY, pid INTEGER NOT NULL, observed REAL NOT NULL
);
'''


def install_schema(db):
    db.executescript(SCHEMA)


@contextmanager
def database(path):
    with closing(sqlite3.connect(path, timeout=15)) as db:
        db.row_factory = sqlite3.Row
        install_schema(db)
        yield db


def event(db, job, now, kind, detail):
    db.execute('INSERT INTO alarm_events(job,at,kind,detail) VALUES(?,?,?,?)',
               (job, now, kind, json.dumps(detail, allow_nan=False)))


def read(db, job):
    row = db.execute('SELECT * FROM alarms WHERE job=?', (job,)).fetchone()
    return dict(row) if row else None


def describe(db, job, worker_name='supervisor'):
    row = read(db, job)
    if not row:
        return None
    if row['due'] is not None:
        due = datetime.fromtimestamp(row['due'], timezone.utc)
        row.update(due_utc=due.isoformat(), due_local=due.astimezone().isoformat())
    worker = db.execute('SELECT pid,observed FROM alarm_workers WHERE name=?', (worker_name,)).fetchone()
    if worker:
        row['worker_last_seen'] = dict(worker)
    return row


def save_checkpoint(db, job, body, now):
    data = json.dumps(body, ensure_ascii=False, allow_nan=False)
    if len(data.encode('utf-8')) > 256_000:
        raise ValueError('Checkpoint exceeds 256 KB')
    with db:
        db.execute('''INSERT INTO alarm_checkpoints VALUES(?,1,?,?)
            ON CONFLICT(job) DO UPDATE SET revision=revision+1,body=excluded.body,updated=excluded.updated''',
                   (job, data, now))
        event(db, job, now, 'checkpoint', {})


def refresh(db, job, now, sample, *, grace=300, force=False):
    """Compare generation after quota I/O, so two wakeups cannot both renew."""
    if not 300 <= grace <= 600:
        raise ValueError('Alarm grace must be 300–600 seconds')
    previous = read(db, job)
    if previous and (previous['state'] != 'armed' or previous['due'] > now and not force):
        return previous, False
    snapshot = sample()
    with db:
        db.execute('BEGIN IMMEDIATE')
        if read(db, job) != previous:
            return read(db, job), False
        generation = 1 if previous is None else previous['generation'] + 1
        failures = 0 if snapshot else (previous['failures'] if previous else 0) + 1
        state, due, reason = 'armed', None, 'quota_unavailable'
        if snapshot:
            limiting = 'week' if snapshot['week']['usedPercent'] >= 100 else 'hours'
            due = snapshot[limiting]['resetsAt'] + grace
            reason = 'weekly_reset' if limiting == 'week' else 'five_hour_reset'
        elif failures >= 5:
            state = 'blocked'
        else:
            due = now + min(1800, 60 * 2 ** (failures - 1))
        db.execute('''INSERT INTO alarms VALUES(?,?,?,?,?,?,?) ON CONFLICT(job) DO UPDATE SET
          generation=excluded.generation,due=excluded.due,state=excluded.state,failures=excluded.failures,
          snapshot=excluded.snapshot,reason=excluded.reason''',
                   (job, generation, due, state, failures, json.dumps(snapshot) if snapshot else None, reason))
        event(db, job, now, 'armed' if previous is None else 'rearmed',
              {'generation': generation, 'due': due, 'state': state, 'reason': reason})
    return read(db, job), True


def close_in_transaction(db, job, now, reason):
    changed = db.execute("UPDATE alarms SET due=NULL,state='closed',reason=? WHERE job=? AND state<>'closed'",
                         (reason, job)).rowcount
    if changed:
        event(db, job, now, 'closed', {'reason': reason})


def defer_to_week(db, job, now, due):
    with db:
        changed = db.execute("""UPDATE alarms SET generation=generation+1,due=?,reason='weekly_reset'
          WHERE job=? AND state='armed' AND (due<>? OR reason<>'weekly_reset')""", (due, job, due)).rowcount
        if changed:
            event(db, job, now, 'weekly_wait', {'due': due})


def metadata(clock=time.time):
    import antos
    import antos_core as core
    now = clock()
    sample = antos.take_snapshot(lambda: quota.report(codex=True), now, require_timestamp=True)
    return sample if sample and core.quota_values(sample, now) else None


def watch(db, path, job):
    from antos import controller_lock
    with controller_lock(path, '.alarm-worker.lock'):
        while (row := read(db, job)) and row['state'] == 'armed':
            now = time.time()
            with db:
                db.execute('INSERT OR REPLACE INTO alarm_workers VALUES(?,?,?)', (job, os.getpid(), now))
            if row['due'] <= now:
                current, changed = refresh(db, job, now, metadata)
                if changed:
                    with db:
                        event(db, job, now, 'woke', {'generation': current['generation'], 'reason': current['reason']})
            time.sleep(5)


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('action', choices=('arm', 'watch', 'show', 'checkpoint', 'cancel'))
    parser.add_argument('job')
    parser.add_argument('--file', type=Path)
    args = parser.parse_args()
    with database(args.db) as db:
        if args.action == 'watch':
            watch(db, args.db, args.job)
        elif args.action == 'arm':
            refresh(db, args.job, time.time(), metadata)
        elif args.action == 'checkpoint':
            save_checkpoint(db, args.job, json.loads(args.file.read_bytes()), time.time())
        elif args.action == 'cancel':
            with db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'").fetchone() and db.execute(
                        "SELECT 1 FROM jobs WHERE id=? AND status NOT IN ('completed','blocked','cancelled')",(args.job,)).fetchone():
                    raise ValueError('Use the controller cancel command for an active job')
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gate_registry'").fetchone() and db.execute(
                        'SELECT 1 FROM gate_registry WHERE job=?',(args.job,)).fetchone() and not db.execute(
                        'SELECT 1 FROM gate_terminal WHERE job=?',(args.job,)).fetchone():
                    raise ValueError('An acceptance-bound alarm closes through the gate or a trusted controller cancellation')
                close_in_transaction(db, args.job, time.time(), 'completed_or_cancelled')
        row = describe(db, args.job, args.job) or {}
        if 'worker_last_seen' in row:
            row['worker'] = row.pop('worker_last_seen')
        print(json.dumps(row, ensure_ascii=True))


if __name__ == '__main__':
    cli()
