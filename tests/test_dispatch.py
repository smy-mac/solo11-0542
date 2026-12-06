import json
import tempfile
import unittest
from fractions import Fraction
from io import StringIO
from contextlib import redirect_stdout
from pathlib import Path

from frost_shift.__main__ import main
from frost_shift.demo import Exercise, cooling, warming
from frost_shift.service import Ledger, first_step
from frost_shift.validation import Rejected


def handover_material(read_slots=1, watch_slots=1):
    return dict(
        horizon=2, scenarios=['east', 'west'],
        read_slots=read_slots, watch_slots=watch_slots,
        ticks=[
            dict(read=dict(east='E', west='W'),
                 ops=[
                     dict(name='cover-A',
                          G=dict(east=dict(A=10, B=60), west=dict(A=0, B=100))),
                     dict(name='cover-B',
                          G=dict(east=dict(A=100, B=0), west=dict(A=60, B=10))),
                     dict(name='watch', uses_watch=True,
                          G=dict(east=dict(A=40, B=40), west=dict(A=40, B=40)))]),
            dict(ops=[dict(name='natural',
                           G=dict(east=dict(A=40, B=10), west=dict(A=10, B=40)))])])


def thaw_tick(g, dispatch=None):
    data = dict(M=0, D=dict(A=0, B=0), G=g)
    if dispatch is not None:
        data['dispatch'] = dispatch
    return data


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'dispatch.sqlite'
        self.ledger = Ledger(self.path)
        self.addCleanup(lambda: self.ledger.close())
        self.ledger.init()

    def reopen(self, exercise=None):
        self.ledger.close()
        self.ledger = Ledger(self.path)
        if exercise:
            exercise.ledger = self.ledger

    def handover(self, scene='joint-thaw'):
        # Cooling, first real cut, backfill and the first thaw tick, reported 40/40.
        e = Exercise(self.ledger, scene)
        e.call('step', cooling())
        e.call('excavation cut', dict(layer=1))
        e.call('excavation backfill', dict(layer=1))
        e.call('excavation thaw')
        receipt = e.call('step', warming(40))
        heat = receipt['result']['heat']
        self.assertEqual((heat['A']['E'], heat['B']['E']), (50, 50))
        self.assertEqual(receipt['state']['S'], '8')
        return e

    def test_handover_baseline_and_sign_read_plan_by_default(self):
        e = self.handover()
        receipt = e.call('dispatch', handover_material())
        result = receipt['result']
        self.assertTrue(result['issued'])
        self.assertEqual(result['first_step'], dict(read=True, ops=['cover-A', 'cover-B']))
        self.assertEqual(result['slots'], dict(read=1, watch=1))
        # The watch alternative is preserved and the kept quota is visible on the order.
        runner = result['selection']['runner_up']
        self.assertEqual(runner['first_step'], dict(read=False, ops=['watch']))
        self.assertIn('watch', runner['preference'])
        view = self.ledger.query(e.scene)['dispatch']
        self.assertEqual(view['status'], 'active')
        self.assertEqual(view['progress'], 0)
        self.assertEqual(view['remaining_scenarios'], ['east', 'west'])
        self.assertEqual(view['slots_left'], dict(read=1, watch=1))
        # Issuing does not advance the tick.
        self.assertEqual(receipt['state']['tick'], 2)

    def test_read_plan_release_gate_and_legal_finish(self):
        e = self.handover()
        e.call('dispatch', handover_material())
        # Neither cover may be reported before the reading arrives.
        blocked = e.call('step', thaw_tick(dict(A=10, B=60), dict(op='cover-A')), reject=True)
        self.assertIn('读表', blocked['rejected'])
        # A plain step cannot bypass the dispatch gate either.
        with self.assertRaises(Rejected):
            e.call('step', thaw_tick(dict(A=10, B=60)))
        # Reading E releases cover-A only; cover-B and a G contradicting east are refused.
        self.assertIn('作业', e.call('step', thaw_tick(dict(A=100, B=0),
                                                       dict(read='E', op='cover-B')), reject=True)['rejected'])
        self.assertIn('排斥', e.call('step', thaw_tick(dict(A=0, B=100),
                                                       dict(read='E', op='cover-A')), reject=True)['rejected'])
        receipt = e.call('step', thaw_tick(dict(A=10, B=60), dict(read='E', op='cover-A')))
        self.assertEqual((receipt['result']['heat']['A']['E'],
                          receipt['result']['heat']['B']['E']), (40, 0))
        self.assertEqual(receipt['result']['settlement']['']['s'], '6')
        view = self.ledger.query(e.scene)
        self.assertEqual(view['dispatch']['remaining_scenarios'], ['east'])
        self.assertEqual(view['dispatch']['slots_left'], dict(read=0, watch=1))
        self.assertEqual(view['state']['tick'], 3)
        # Illegal last tick (40,40) leaves every persisted fact untouched.
        before = self.ledger.query(e.scene)
        refusal = e.call('step', thaw_tick(dict(A=40, B=40)), reject=True)
        self.assertIn('排斥', refusal['rejected'])
        after = self.ledger.query(e.scene)
        self.assertEqual(after['state']['tick'], before['state']['tick'])
        self.assertEqual(after['snapshot']['heat']['A']['E'], before['snapshot']['heat']['A']['E'])
        self.assertEqual(after['state']['S'], before['state']['S'])
        self.assertEqual(after['dispatch']['slots_used'], before['dispatch']['slots_used'])
        # The compatible east finish still goes through and reaches the archive entry.
        final = e.call('step', thaw_tick(dict(A=40, B=10)))
        self.assertEqual((final['result']['heat']['A']['E'],
                          final['result']['heat']['B']['E']), (0, 0))
        self.assertEqual(final['state']['S'], '18')
        self.assertEqual(self.ledger.query(e.scene)['dispatch']['status'], 'completed')
        closed = e.call('excavation close')
        self.assertEqual(closed['state']['phase'], 'closed')
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_watch_plan_when_read_quota_unavailable(self):
        e = self.handover()
        receipt = e.call('dispatch', handover_material(read_slots=0, watch_slots=1))
        self.assertEqual(receipt['result']['first_step'], dict(read=False, ops=['watch']))
        # No reading is expected on this order.
        self.assertIn('不安排读表', e.call('step',
            thaw_tick(dict(A=40, B=40), dict(read='E', op='watch')), reject=True)['rejected'])
        self.assertIn('作业', e.call('step',
            thaw_tick(dict(A=10, B=60), dict(op='cover-A')), reject=True)['rejected'])
        watched = e.call('step', thaw_tick(dict(A=40, B=40), dict(op='watch')))
        self.assertEqual((watched['result']['heat']['A']['E'],
                          watched['result']['heat']['B']['E']), (10, 10))
        self.assertEqual(watched['result']['settlement']['']['s'], '8')
        view = self.ledger.query(e.scene)['dispatch']
        self.assertEqual(view['remaining_scenarios'], ['east', 'west'])
        self.assertEqual(view['slots_left'], dict(read=0, watch=0))
        # The shared (40,40) tick excluded nothing, but no whole segment contains a
        # (40,40) final inflow: it must still be refused.
        self.assertIn('排斥', e.call('step', thaw_tick(dict(A=40, B=40)), reject=True)['rejected'])
        final = e.call('step', thaw_tick(dict(A=10, B=40)))
        self.assertEqual((final['result']['heat']['A']['E'],
                          final['result']['heat']['B']['E']), (0, 0))
        self.assertEqual(final['state']['S'], '18')
        e.call('excavation close')
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_no_quota_refusal_points_at_archive_not_increment(self):
        e = self.handover()
        refusal = e.call('dispatch', handover_material(0, 0), reject=True)
        self.assertEqual(refusal['rejected'], '没有任何派工安排能让全部情景到期归档')
        # One-hole covers pass every per-tick limit; the failure is at the archive
        # boundary, never a per-tick settlement breach.
        self.assertTrue(refusal['diagnostics'])
        self.assertTrue(all(item['reason'] == 'not_archivable'
                            for item in refusal['diagnostics']))
        entries = {item['scenario']: item for item in refusal['diagnostics']}
        self.assertEqual(set(entries), {'east', 'west'})
        # Each scenario is finishable with its own correct cover, but a wrong cover
        # leaves 40 kJ at the final tick: the worst ending is what blocks a joint order.
        self.assertTrue(all(item['standalone_finishable'] for item in refusal['diagnostics']))
        self.assertTrue(all(sum(item['residual'].values()) == 40
                            for item in refusal['diagnostics']))
        self.assertTrue(all(item['failed_tick'] == 2 for item in refusal['diagnostics']))
        # Refusal consumes no version and the account keeps reporting normally.
        self.assertEqual(self.ledger.query(e.scene)['state']['tick'], 2)

    def test_reopen_resumes_order_progress(self):
        e = self.handover('reopen-case')
        e.call('dispatch', handover_material())
        e.call('step', thaw_tick(dict(A=60, B=10), dict(read='W', op='cover-B')))
        self.reopen(e)
        view = self.ledger.query(e.scene)['dispatch']
        self.assertEqual(view['status'], 'active')
        self.assertEqual(view['remaining_scenarios'], ['west'])
        self.assertEqual(view['slots_left'], dict(read=0, watch=1))
        self.assertEqual(view['progress'], 1)
        final = e.call('step', thaw_tick(dict(A=10, B=40)))
        self.assertEqual((final['result']['heat']['A']['E'],
                          final['result']['heat']['B']['E']), (0, 0))
        e.call('excavation close')
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_accounts_without_order_step_as_before(self):
        e = self.handover('plain-account')
        receipt = e.call('step', warming(40))
        self.assertEqual(receipt['state']['tick'], 3)
        self.assertIsNone(self.ledger.query(e.scene)['dispatch'])
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_dispatch_requires_thawing_joint_account(self):
        fresh = Exercise(self.ledger, 'freezing')
        fresh.call('step', cooling())
        with self.assertRaisesRegex(Rejected, '解冻'):
            fresh.call('dispatch', handover_material())
        # Non-joint ledgers are not eligible either.
        station_book = Exercise(self.ledger, 'station-book', mode='station')
        with self.assertRaisesRegex(Rejected, '联合账'):
            station_book.call('dispatch', handover_material())

    def test_per_hole_zero_rejects_total_offset(self):
        # Three holes: total G equals total frost, but one hole keeps its frost. The
        # aggregate balance must not be allowed to offset another hole's residual.
        from frost_shift.service import DispatchPlanner
        from frost_shift.demo import config as base_config
        cfg = base_config()
        cfg['holes'] = [dict(id=h, C=10, K=10, E=20, Emax=160) for h in 'ABC']
        cfg['distances'] = [4, 4]
        base = dict(horizon=1, scenarios=['s'], read_slots=0, watch_slots=0)
        unbalanced = dict(base, ticks=[dict(ops=[
            dict(name='o', G=dict(s=dict(A=20, B=40, C=0)))])])
        planner = DispatchPlanner(cfg, ['A', 'B', 'C'], unbalanced,
                                  {h: 20 for h in 'ABC'}, '0')
        self.assertEqual(planner.search(), [])
        balanced = dict(base, ticks=[dict(ops=[
            dict(name='o', G=dict(s=dict(A=20, B=20, C=20)))])])
        self.assertTrue(DispatchPlanner(cfg, ['A', 'B', 'C'], balanced,
                                        {h: 20 for h in 'ABC'}, '0').search())

    def test_reissue_only_after_completion(self):
        e = self.handover('reissue')
        e.call('dispatch', handover_material())
        with self.assertRaisesRegex(Rejected, '不能重签'):
            e.call('dispatch', handover_material())
        e.call('step', thaw_tick(dict(A=10, B=60), dict(read='E', op='cover-A')))
        with self.assertRaisesRegex(Rejected, '不能重签'):
            e.call('dispatch', handover_material())
        e.call('step', thaw_tick(dict(A=40, B=10)))
        e.call('excavation close')
        # A completed, archived account cannot take another order either.
        with self.assertRaisesRegex(Rejected, '归档'):
            e.call('dispatch', handover_material())

    def test_cli_roundtrip_and_audit(self):
        e = self.handover('cli-case')
        base = ['--db', str(self.path)]
        request = dict(scenario=e.scene, key='cli-order', expected_version=e.version,
                       data=handover_material())
        path = Path(self.temp.name) / 'order.json'
        path.write_text(json.dumps(request), encoding='utf-8')
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*base, 'dispatch', '--file', str(path)]), 0)
        self.assertTrue(json.loads(output.getvalue())['result']['issued'])
        e.version += 1
        for key, g, info, expected in [
                ('cli-t2', dict(A=10, B=60), dict(read='E', op='cover-A'), (40, 0)),
                ('cli-t3', dict(A=40, B=10), None, (0, 0))]:
            payload = thaw_tick(g, info)
            path.write_text(json.dumps(dict(scenario=e.scene, key=key,
                                             expected_version=e.version, data=payload)),
                            encoding='utf-8')
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(main([*base, 'step', '--file', str(path)]), 0)
            receipt = json.loads(output.getvalue())
            self.assertEqual((receipt['result']['heat']['A']['E'],
                              receipt['result']['heat']['B']['E']), expected)
            e.version = receipt['version']
        output = StringIO()
        with redirect_stdout(output):
            code = main([*base, 'audit', '--scenario', e.scene])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output.getvalue())['ok'])


if __name__ == '__main__':
    unittest.main()
