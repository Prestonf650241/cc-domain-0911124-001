"""Content-addressed persistence for frozen availability comparisons.

A comparison is an immutable, self-describing artifact. Recomputing the same
specification against an unchanged ledger yields the same identifier, while any
late correction changes the folded events and therefore the digest, forcing a
new comparison rather than overwriting history.
"""

import json

from registry_bridge.errors import InvalidMessage, NotFound
from registry_bridge.feeds.message import canonical, identifier
from registry_bridge.ledger import audit
from registry_bridge.analysis import comparison

DDL = '''
CREATE TABLE IF NOT EXISTS availability_comparisons(
 comparison_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, title TEXT,
 issuers TEXT NOT NULL, holders TEXT NOT NULL, report TEXT NOT NULL,
 created_at TEXT NOT NULL, created_by TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS availability_comparisons_created
 ON availability_comparisons(created_at,comparison_id);
'''


class ComparisonArchive:
    def __init__(self, store):
        self.store = store
        if store._depth:
            raise InvalidMessage('Comparison archive must initialize outside a transaction')
        store.connection.executescript(DDL)

    def save(self, report, *, actor='operator'):
        comparison.verify_report(report)
        comparison_id = report['sha256']
        identifier(comparison_id, 'comparison_id')
        with self.store.transaction():
            existing = self.store.one(
                'SELECT comparison_id FROM availability_comparisons WHERE comparison_id=?',
                (comparison_id,),
            )
            if existing:
                return {**self.get(comparison_id), 'reused': True}
            now = self.store.clock()
            self.store.execute(
                'INSERT INTO availability_comparisons(comparison_id,sha256,title,issuers,holders,report,created_at,created_by) '
                'VALUES(?,?,?,?,?,?,?,?)',
                (
                    comparison_id, report['sha256'], report.get('title'),
                    canonical(report['issuers']), canonical(report['holders']),
                    canonical(report), now, actor,
                ),
            )
            audit.append(self.store, 'comparison.saved', actor, {
                'comparison_id': comparison_id,
                'sha256': report['sha256'],
                'issuers': report['issuers'],
                'holders': report['holders'],
            })
            return {**self.get(comparison_id), 'reused': False}

    def get(self, comparison_id):
        identifier(comparison_id, 'comparison_id')
        row = self.store.one(
            'SELECT * FROM availability_comparisons WHERE comparison_id=?',
            (comparison_id,),
        )
        if row is None:
            raise NotFound('Comparison does not exist', context={'comparison_id': comparison_id})
        return self.decode(row)

    def list(self, *, limit=100):
        from registry_bridge.feeds.message import integer
        integer(limit, 'limit', 1, 1000)
        rows = self.store.all(
            'SELECT comparison_id,sha256,title,issuers,holders,created_at,created_by '
            'FROM availability_comparisons ORDER BY created_at,comparison_id LIMIT ?',
            (limit,),
        )
        return [
            {
                'comparison_id': row['comparison_id'],
                'sha256': row['sha256'],
                'title': row['title'],
                'issuers': json.loads(row['issuers']),
                'holders': json.loads(row['holders']),
                'created_at': row['created_at'],
                'created_by': row['created_by'],
            }
            for row in rows
        ]

    def verify(self, comparison_id):
        record = self.get(comparison_id)
        check = comparison.verify_report(record['report'])
        return {
            'ok': check['ok'],
            'comparison_id': comparison_id,
            'sha256': record['sha256'],
        }

    @staticmethod
    def decode(row):
        return {
            'comparison_id': row['comparison_id'],
            'sha256': row['sha256'],
            'title': row['title'],
            'issuers': json.loads(row['issuers']),
            'holders': json.loads(row['holders']),
            'created_at': row['created_at'],
            'created_by': row['created_by'],
            'report': json.loads(row['report']),
        }
