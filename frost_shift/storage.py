import json
import sqlite3
from contextlib import contextmanager

from .validation import dump


class StorageError(Exception):
    pass


# Evidence streams have separate identities and retention rules. Revisions never update old rows.
STREAMS = ('loops', 'holes', 'neighbors', 'layers', 'frames', 'allocation', 'readings',
           'exchange', 'heat', 'edges', 'walls', 'settlement', 'work', 'blocks',
           'trials', 'incidents', 'reasons', 'credentials', 'changes', 'orders', 'state')


class Storage:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.db.execute('PRAGMA busy_timeout=5000')

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self, write=True):
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            if self.db.in_transaction:
                self.db.execute('ROLLBACK')
            raise

    def schema(self, create=False):
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if version == 2:
            return
        if version == 1:
            # Thaw dispatch orders need their own evidence stream.
            self.db.execute('''CREATE TABLE orders(
                scenario TEXT REFERENCES scenarios(id), tick INTEGER, object TEXT,
                v INTEGER, data TEXT NOT NULL, PRIMARY KEY(scenario,tick,object,v))''')
            self.db.execute('CREATE INDEX orders_version ON orders(scenario,v)')
            self.db.execute('PRAGMA user_version=2')
            return
        if version != 0 or not create or self.db.execute('SELECT name FROM sqlite_master').fetchone():
            raise StorageError(f'未初始化或未知模式版本 {version}')
        self.db.execute('CREATE TABLE scenarios(id TEXT PRIMARY KEY, seed TEXT NOT NULL)')
        self.db.execute('''CREATE TABLE events(
            scenario TEXT REFERENCES scenarios(id), v INTEGER, key TEXT NOT NULL,
            request TEXT NOT NULL, receipt TEXT NOT NULL,
            PRIMARY KEY(scenario,v), UNIQUE(scenario,key))''')
        for table in STREAMS:
            self.db.execute(f'''CREATE TABLE {table}(
                scenario TEXT REFERENCES scenarios(id), tick INTEGER, object TEXT,
                v INTEGER, data TEXT NOT NULL, PRIMARY KEY(scenario,tick,object,v))''')
            self.db.execute(f'CREATE INDEX {table}_version ON {table}(scenario,v)')
        for table, columns in {'frames': 'tick', 'readings': "tick,object,json_extract(data, '$.revision')",
                               'credentials': 'object', 'trials': 'object', 'work': 'object'}.items():
            self.db.execute(f'CREATE UNIQUE INDEX {table}_identity ON {table}(scenario,{columns})')
        self.db.execute('PRAGMA user_version=2')

    def put(self, table, scene, tick, obj, version, data):
        self.db.execute(f'INSERT INTO {table} VALUES(?,?,?,?,?)', (scene, tick, obj, version, dump(data)))

    def latest(self, table, scene, tick, version):
        rows = self.db.execute(f'''SELECT t.object,t.data FROM {table} t JOIN
            (SELECT object,MAX(v) AS v FROM {table} WHERE scenario=? AND tick=? AND v<=?
             GROUP BY object) r ON r.object=t.object AND r.v=t.v
            WHERE t.scenario=? AND t.tick=? ORDER BY t.object''', (scene, tick, version, scene, tick))
        return {key: json.loads(data) for key, data in rows}

    def history(self, table, scene, version):
        rows = self.db.execute(f'''SELECT tick,object,v,data FROM {table}
                                WHERE scenario=? AND v<=? ORDER BY v,tick,object''', (scene, version))
        return [[tick, obj, v, json.loads(data)] for tick, obj, v, data in rows]
