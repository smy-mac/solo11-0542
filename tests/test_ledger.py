import json
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import threading
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import frost_shift
from frost_shift import curtain
from frost_shift.__main__ import main
from frost_shift.demo import Exercise, config, cooling, run_demo, warming
from frost_shift.service import Ledger
from frost_shift.storage import StorageError
from frost_shift.validation import Conflict, Rejected, load


ROOT = Path(__file__).resolve().parents[1]


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'training.sqlite'
        self.ledger = Ledger(self.path)
        self.addCleanup(lambda: self.ledger.close())
        self.ledger.init()

    def reopen(self, exercise=None):
        self.ledger.close()
        self.ledger = Ledger(self.path)
        if exercise:
            exercise.ledger = self.ledger

    def wall(self, scene, tick=None, version=None):
        return self.ledger.query(scene, version, tick)['snapshot']['walls']['']['B']

    def exercise(self, scene='case', mode='joint', limit=18):
        return Exercise(self.ledger, scene, mode, limit)

    def test_repository_import_and_schema(self):
        location = Path(frost_shift.__file__).resolve()
        print(location, flush=True)
        self.assertEqual(location, ROOT / 'frost_shift' / '__init__.py')
        self.assertEqual(self.ledger.init(), {'schema': 1})
        self.assertEqual(self.ledger.db.execute('PRAGMA foreign_keys').fetchone(), (1,))
        self.ledger.db.execute('PRAGMA user_version=99')
        with self.assertRaises(StorageError):
            self.ledger.init()

    def test_independent_station_dispatch_exchange_repair(self):
        e = self.exercise(mode='station')
        data = cooling(mass=15)
        del data['G']
        snap = e.call('station step', data)['result']
        self.assertEqual([snap['allocation'][key]['m'] for key in 'AB'], [10, 5])
        self.assertEqual(snap['allocation']['B']['shortage'], 5)
        self.assertEqual([snap['exchange'][key]['Q'] for key in 'AB'], [40, 20])
        e.call('station block', dict(loop='A', evidence='obstruction'))
        e.call('station block', dict(loop='A', evidence='second'), True)
        del data['temperatures']['A']
        receipt = e.call('station step', data)
        snap = receipt['result']
        self.assertEqual([snap['allocation'][key]['m'] for key in 'AB'], [0, 10])
        self.assertEqual(snap['allocation']['B']['remaining'], 5)
        self.assertEqual(snap['exchange']['A'], dict(Q=0, missing=False, reading=None))
        e.call('station repair', dict(loop='A', generation=1, trial='safe', mass=0), True)
        e.call('station repair', dict(loop='A', generation=1, trial='safe', mass=10))
        e.call('station block', dict(loop='A', evidence='new obstruction'))
        e.call('station repair', dict(loop='A', generation=1, trial='new', mass=10), True)
        e.call('station repair', dict(loop='A', generation=2, trial='safe', mass=10), True)
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_independent_curtain_geometry_and_conservation(self):
        for q, energy, radius, width in [(40, 90, 3, 4), (0, 50, 2, 0)]:
            e = self.exercise(str(q), 'curtain')
            snap = e.call('curtain step', dict(credential=dict(id='named', tick=1, Q=dict(A=q, B=40),
                          G=dict(A=40, B=40))))['result']
            self.assertEqual((snap['heat']['A']['E'], snap['heat']['A']['r'], snap['walls']['']['B']),
                             (energy, radius, width))
            self.assertEqual(snap['edges']['1']['x'], 2 if q else 1)
            e.call('step', cooling(), True)
        hole = config()['holes'][0]
        high, low = curtain.heat(hole, 90, 100, 0, 0), curtain.heat(hole, 90, 0, 100, 10)
        self.assertEqual((high['E'], high['spill'], low['E'], low['deficit']), (160, 30, 0, 20))
        for ledger in (high, low):
            self.assertEqual(ledger['old']+ledger['Q']+ledger['deficit'], ledger['E']+ledger['W']+ledger['spill'])
        for radii, status in [((2, 3), 'grid_zero'), ((2, 2), 'contact'), ((1, 2), 'separated')]:
            edge = curtain.edge(*radii, 4)
            self.assertEqual((edge['status'], edge['T']), (status, 0))
        edges = curtain.wall('ABC', [4, 4], {'A': {'r': 3}, 'B': {'r': 3}, 'C': {'r': 2}})
        self.assertEqual([item['T'] for item in edges.values()], [4, 0])
        self.assertEqual(curtain.bottleneck(edges), dict(B=0, bottlenecks=['2'], continuous=False))

    def test_late_temperature_preserves_flow_action_and_versions(self):
        e = self.exercise()
        e.call('step', cooling())
        e.call('excavation cut', dict(layer=2), True)
        cut = e.call('excavation cut', dict(layer=1))
        self.assertEqual((cut['result']['depth'], cut['result']['after']['margin']), (5, 0))
        e.call('excavation cut', dict(layer=2), True)
        missing = e.call('step', cooling(30, missing=True))
        snap = missing['result']
        self.assertEqual((snap['heat']['A']['W'], snap['heat']['A']['E'], snap['heat']['B']['E']), (40, 50, 90))
        self.assertEqual(snap['settlement']['']['load']['margin'], -12)
        version = e.version
        e.call('station temperature', dict(loop='A', tick=2, revision=0, temperature={'supply': 4, 'return': -4}), True)
        self.assertEqual(self.ledger.version(e.scene), version)
        corrected = e.call('station temperature', dict(loop='A', tick=2, revision=0,
                           temperature={'supply': -5, 'return': -4}))
        new = corrected['result']['snapshot']
        self.assertEqual(snap['allocation'], new['allocation'])
        self.assertEqual((new['heat']['A']['E'], new['settlement']['']['load']['margin']), (90, 0))
        self.assertEqual(self.wall(e.scene, 2, missing['version']), 0)
        self.assertEqual(self.wall(e.scene, 2), 4)
        e.call('station temperature', dict(loop='A', tick=2, revision=0, temperature={'supply': -5, 'return': -4}), True)
        e.resume(True)
        e.call('step', cooling(30))
        self.assertFalse(e.resume()['state']['stopped'])
        reverse = e.call('station temperature', dict(loop='A', tick=1, revision=1,
                         temperature={'supply': -5, 'return': -5}))
        self.assertEqual((reverse['state']['layer'], reverse['state']['stop_tick']), (1, 3))
        self.assertEqual(reverse['state']['generation'], 2)
        e.call('excavation resume', dict(generation=1, basis_version=e.version), True)
        report = self.ledger.query(e.scene)
        self.assertIn('retrospective_cut', [entry[3]['reason'] for entry in report['history']['reasons']])
        self.assertEqual(len([row for row in report['history']['work'] if row[3]['action'] == 'cut']), 1)
        self.assertTrue(self.ledger.audit(e.scene, version)['ok'])
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_blockage_atomic_interrupt_restart_and_idempotency(self):
        e = self.exercise()
        e.call('step', cooling())
        e.call('station block', dict(loop='A', evidence='plug'))
        snap = e.call('step', cooling())['result']
        self.assertEqual((snap['allocation']['A']['m'], snap['allocation']['B']['remaining'],
                          snap['heat']['A']['E'], snap['walls']['']['B']), (0, 10, 50, 0))
        e.call('station repair', dict(loop='A', generation=1, trial='trial', mass=9), True)
        e.call('station repair', dict(loop='A', generation=1, trial='trial', mass=10))
        e.resume(True)
        self.assertEqual(self.wall(e.scene), 0)
        request = dict(scenario=e.scene, key='restart-key', expected_version=e.version, data=cooling(a_return=-3))

        def fail(tick):
            self.assertEqual(tick, 3)
            self.assertEqual(self.ledger.store.latest('exchange', e.scene, tick, e.version+1)['A']['Q'], 80)
            raise RuntimeError('interruption')

        self.ledger.after_station = fail
        with self.assertRaisesRegex(RuntimeError, 'interruption'):
            self.ledger.write('step', request)
        self.reopen(e)
        state = self.ledger.query(e.scene)
        self.assertEqual((state['state']['tick'], state['snapshot']['heat']['A']['E']), (2, 50))
        self.assertEqual(state['history']['trials'][0][3]['mass'], 10)
        self.assertIsNone(self.ledger.db.execute('SELECT key FROM events WHERE key=?', ('restart-key',)).fetchone())
        self.assertEqual(self.ledger.db.execute('SELECT COUNT(*) FROM allocation WHERE tick=3').fetchone()[0], 0)
        receipt = self.ledger.write('step', request)
        self.assertEqual((receipt['result']['heat']['A']['E'], receipt['result']['walls']['']['B']), (90, 4))
        e.log.append(receipt)
        e.version = receipt['version']
        e.resume()
        e.call('excavation cut', dict(layer=1))
        self.assertEqual(self.ledger.write('step', request), receipt)
        with self.assertRaises(Conflict):
            self.ledger.write('step', dict(request, data=cooling()))
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_thaw_limits_after_backfill_and_reopen(self):
        for label, ground, limit, increments in [('equal', 40, 18, [8, 8, 2]),
                                                   ('recover', 50, 18, [10, 8]), ('cap', 50, 17, [10, 8])]:
            e = self.exercise(label, limit=limit)
            e.call('step', cooling())
            e.call('excavation cut', dict(layer=1))
            backfill = e.call('excavation backfill', dict(layer=1))
            self.assertEqual(backfill['result']['exposure_after'], dict(A=0, B=0))
            e.call('excavation cut', dict(layer=1), True)
            thaw = e.call('excavation thaw')
            self.assertEqual(thaw['result']['E'], dict(A=90, B=90))
            e.call('step', cooling(), True)
            for index, increment in enumerate(increments):
                receipt = e.call('step', warming(ground if index == 0 else 40))
                self.assertEqual(receipt['result']['settlement']['']['s'], str(increment))
                self.assertEqual(receipt['result']['heat']['A']['X'], 0)
                self.assertEqual(receipt['state']['S'], str(sum(increments[:index+1])))
                if index == 0:
                    self.reopen(e)
                    self.assertEqual(self.ledger.query(label)['state']['S'], str(increment))
            if label != 'equal':
                e.resume(limit == 17)
            if limit == 17:
                self.assertEqual(e.call('step', warming(40))['state']['S'], '18')
                e.resume(True)
            done = e.call('excavation close', reject=limit == 17)
            if limit == 18:
                self.assertEqual(done['state']['phase'], 'closed')
                e.call('step', warming(40), True)
            self.assertTrue(self.ledger.audit(label)['ok'])

    def test_independent_excavation_rebuilds_wall_and_settles(self):
        result = run_demo(self.ledger, 'excavation')
        passing, failing = result['demo-excavation-90'], result['demo-excavation-160']
        self.assertEqual(passing[-1]['result']['after']['margin'], 0)
        self.assertIn('rejected', failing[-1])
        self.assertEqual(self.wall('demo-excavation-160'), 2)
        e = self.exercise('independent-reopen', 'excavation')
        def step(n, old, new):
            return e.call('excavation step', {'credential': {'id': f'proof-{n}', 'tick': n,
                          'old': dict(A=old, B=old), 'E': dict(A=new, B=new), 'distances': [4]}})
        step(1, 90, 90)
        e.call('excavation cut', dict(layer=1))
        e.call('excavation backfill', dict(layer=1))
        e.call('excavation thaw')
        self.assertEqual(step(2, 90, 40)['state']['S'], '10')
        self.reopen(e)
        self.assertEqual(step(3, 40, 0)['state']['S'], '18')
        e.resume()
        self.assertEqual(e.call('excavation close')['state']['phase'], 'closed')

    def test_concurrent_versions_and_audit_tampering(self):
        e = self.exercise()
        barrier = threading.Barrier(2)

        def submit(key):
            ledger = Ledger(self.path)
            try:
                barrier.wait(timeout=5)
                ledger.write('step', dict(scenario=e.scene, key=key, expected_version=1, data=cooling()))
                return 0
            except Conflict:
                return 3
            finally:
                ledger.close()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(submit, ['one', 'two'])), [0, 3])
        self.assertEqual(self.ledger.query(e.scene)['state']['tick'], 1)
        self.ledger.db.execute("UPDATE heat SET data=json_set(data,'$.E',91) WHERE object='A'")
        report = self.ledger.audit(e.scene)
        self.assertFalse(report['ok'])
        self.assertTrue(report['field'].endswith('.E'))
        self.assertEqual(report['evidence'], dict(stored=91, replayed=90))

    def test_strict_json_and_cli_statuses(self):
        path = Path(self.temp.name)/'request.json'
        for invalid in ['{"a":1,"a":2}', '{"a":1.0}', '{"a":Infinity}']:
            path.write_text(invalid, encoding='utf-8')
            with self.assertRaises(Rejected):
                load(path)
        e = self.exercise()
        e.call('step', dict(cooling(), M=True), True)
        e.call('step', dict(cooling(), extra=0), True)
        bad = config()
        bad['beta'] = '1/0'
        with self.assertRaises(Rejected):
            self.ledger.write('seed', dict(scenario='bad', key='s', expected_version=0, data=bad))
        self.assertEqual(self.ledger.version('bad'), 0)
        path.write_text(json.dumps(dict(scenario=e.scene, key='cli', expected_version=1, data=cooling())), encoding='utf-8')
        base = ['--db', str(self.path)]
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*base, 'step', '--file', str(path)]), 0)
        self.assertEqual(json.loads(output.getvalue())['tick'], 1)
        self.ledger.db.execute("UPDATE edges SET data=json_set(data,'$.T',2)")
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*base, 'audit', '--scenario', e.scene]), 5)
        self.assertIn('edges', json.loads(output.getvalue())['field'])

    def test_demo_repeat_keeps_events_and_audits_all_scenarios(self):
        result = run_demo(self.ledger, 'all')
        self.assertEqual(len(result), 15)
        self.assertEqual(result['demo-blocked-recovery'][-1]['persisted_tick'], 2)
        counts = {scene: self.ledger.version(scene) for scene in result}
        self.reopen()
        self.assertEqual(set(run_demo(self.ledger, 'all')), set(counts))
        self.assertEqual({scene: self.ledger.version(scene) for scene in result}, counts)
        for scene in result:
            self.assertTrue(self.ledger.audit(scene)['ok'], scene)

    def test_thaw_exact_fraction_and_stale_resume_basis(self):
        seed = config()
        seed.update(beta='2/6', smax='1/3', Smax='2/3')
        e = Exercise(self.ledger, 'fraction', seed=seed)
        e.call('step', cooling())
        e.call('excavation cut', dict(layer=1))
        e.call('excavation backfill', dict(layer=1))
        e.call('excavation thaw')
        first = e.call('step', dict(warming(0), G=dict(A=1, B=0)))
        self.assertEqual(first['state']['S'], '1/3')
        second = e.call('step', warming(1))
        self.assertEqual(second['state']['S'], '1')
        self.assertTrue(second['state']['stopped'])
        with self.assertRaises(Conflict):
            self.ledger.write('excavation resume', dict(scenario=e.scene, key='old-basis',
                expected_version=e.version, data=dict(generation=1, basis_version=e.version-1)))
        self.assertEqual(self.ledger.query(e.scene)['config']['beta'], '1/3')
