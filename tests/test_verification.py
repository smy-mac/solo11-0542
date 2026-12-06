import tempfile
import unittest
from pathlib import Path

from frost_shift.demo import Exercise, config, cooling
from frost_shift.service import Ledger
from frost_shift.validation import Rejected


def verify_seed():
    # 双孔演示种子：初始能量均为 160，第一层 B 孔暴露热为 0。
    return dict(mode='joint', rules=1,
                holes=[dict(id=key, C=10, K=10, E=160, Emax=160) for key in 'AB'],
                distances=[4],
                layers=[dict(H=5, a=10, X=dict(A=10, B=0)),
                        dict(H=5, a=10, X=dict(A=10, B=10))],
                p0=2, c=3, beta='1/10', smax=8, Smax=18)


def loaded_beat(mass=10):
    return dict(M=mass, D=dict(A=10, B=10), G=dict(A=0, B=0),
                temperatures={'A': {'supply': -5, 'return': -4},
                              'B': {'supply': -5, 'return': -4}})


class LoadedVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'verification.sqlite'
        self.ledger = Ledger(self.path)
        self.addCleanup(self.ledger.close)
        self.ledger.init()

    def reopen(self, exercise):
        self.ledger.close()
        self.ledger = Ledger(self.path)
        exercise.ledger = self.ledger

    def prepare(self, seed=None):
        e = Exercise(self.ledger, 'loaded', seed=verify_seed() if seed is None else seed)
        e.call('step', cooling())
        e.call('excavation cut', dict(layer=1))
        e.call('station block', dict(loop='B', evidence='bench blockage'))
        return e

    def register(self, e, trial='bench-1', generation=1, mass=10):
        return e.call('station verify',
                      dict(loop='B', generation=generation, trial=trial, mass=mass))

    # ---- 试排分歧：两种安排都合用，默认取最早带载拍 ----
    def test_plan_divergence_defaults_to_earliest_loaded_tick(self):
        e = self.prepare()
        self.assertEqual(self.register(e)['result']['status'], 'pending')
        # 登记回执只表示待带载：普通 step 仍按闭锁给 B 配零。
        normal = e.call('step', loaded_beat())['result']
        self.assertEqual(normal['allocation']['B']['m'], 0)
        version_before = e.version
        tick_before = self.ledger.query(e.scene)['state']['tick']
        plan = self.ledger.plan(e.scene, dict(loop='B', beats=[loaded_beat(), loaded_beat()]))
        # 试排不占拍、不解锁、不消耗版本。
        self.assertEqual(e.version, version_before)
        self.assertEqual(self.ledger.query(e.scene)['state']['tick'], tick_before)
        early, late = plan['plans']
        self.assertTrue(early['feasible'] and late['feasible'])
        self.assertEqual([[b['allocation'][k]['m'] for k in 'AB'] for b in early['beats']],
                         [[0, 10], [10, 0]])
        self.assertEqual([b['walls']['B'] for b in early['beats']], [4, 6])
        self.assertEqual([[b['allocation'][k]['m'] for k in 'AB'] for b in late['beats']],
                         [[10, 0], [0, 10]])
        self.assertEqual([b['walls']['B'] for b in late['beats']], [6, 4])
        # 稳定默认：提前结束闭锁（最早可行带载拍），并给出另一种安排的完整对照。
        self.assertEqual(plan['default'], early['loaded_tick'])
        self.assertEqual(late['loaded_tick'], early['loaded_tick'] + 1)
        self.assertEqual([b['load']['safe'] for b in early['beats']], [True, True])
        self.assertEqual([b['load']['safe'] for b in late['beats']], [True, True])
        # 试排不写入任何分流分录。
        self.assertNotIn(tick_before + 1,
                         {row[0] for row in self.ledger.store.history('allocation', e.scene, e.version)})

    def test_plan_reports_rejection_cause_when_no_arrangement_works(self):
        e = self.prepare(seed=config())  # 未改初始能量：常规制冷后两孔各 90
        self.register(e, trial='bench-90')
        plan = self.ledger.plan(e.scene, dict(loop='B', beats=[loaded_beat(), loaded_beat()]))
        self.assertIsNone(plan['default'])
        for candidate in plan['plans']:
            self.assertFalse(candidate['feasible'])
            bearing = [r for r in candidate['reasons'] if r['reason'] == 'bearing']
            self.assertTrue(bearing)
            self.assertEqual(bearing[0]['wall'], 0)
            loaded = next(b for b in candidate['beats'] if b['loaded'])
            # 即便 B 取得设计流量并有正温差，承载保不住仍不可用于验收。
            self.assertEqual(loaded['allocation']['B']['m'], 10)
            self.assertEqual(loaded['delta'], 1)
        earliest = min(plan['plans'], key=lambda c: c['loaded_tick'])
        direct = next(b for b in earliest['beats'] if b['loaded'])
        self.assertEqual(direct['heat'], dict(A=80, B=120))

    def test_plan_distinguishes_capacity_and_temperature_failures(self):
        e = self.prepare()
        self.register(e)
        weak = loaded_beat()
        weak['D']['B'] = 9
        plan = self.ledger.plan(e.scene, dict(loop='B', beats=[weak]))
        self.assertFalse(plan['plans'][0]['feasible'])
        self.assertIn('verification_capacity',
                      [r['reason'] for r in plan['plans'][0]['reasons']])
        no_temp = loaded_beat()
        del no_temp['temperatures']['A']
        plan = self.ledger.plan(e.scene, dict(loop='B', beats=[no_temp]))
        reasons = [r['reason'] for r in plan['plans'][0]['reasons']]
        self.assertIn('incomplete_temperatures', reasons)
        flat = loaded_beat()
        flat['temperatures']['B'] = {'supply': -5, 'return': -5}
        plan = self.ledger.plan(e.scene, dict(loop='B', beats=[flat]))
        self.assertIn('non_positive_delta',
                      [r['reason'] for r in plan['plans'][0]['reasons']])

    def test_loaded_verification_rejected_in_thaw_phase(self):
        # distribute 是惰性生成器：试排校验若不立即消费，解冻守卫会被静默跳过。
        e = Exercise(self.ledger, 'thaw', seed=verify_seed())
        e.call('step', cooling())
        e.call('excavation cut', dict(layer=1))
        e.call('excavation backfill', dict(layer=1))
        e.call('excavation thaw')
        e.call('station block', dict(loop='B', evidence='thaw blockage'))
        e.call('station verify', dict(loop='B', generation=1, trial='thaw-trial', mass=10))
        with self.assertRaisesRegex(Rejected, '解冻'):
            self.ledger.plan(e.scene, dict(loop='B', beats=[loaded_beat()]))
        rejected = e.call('step', dict(loaded_beat(),
                                       verify=dict(loop='B', generation=1, trial='thaw-trial')),
                          reject=True)
        self.assertIn('解冻', rejected['rejected'])
        self.assertEqual(self.ledger.query(e.scene)['state']['phase'], 'thaw')

    # ---- 承载不足时的整笔拒绝：拍号、验修状态、实挖均保持原样 ----
    def test_loaded_step_is_rejected_whole_when_bearing_fails(self):
        e = Exercise(self.ledger, 'weak', seed=config())
        e.call('step', cooling())
        e.call('excavation cut', dict(layer=1))
        e.call('station block', dict(loop='B', evidence='bench blockage'))
        self.register(e, trial='bench-90')
        before = self.ledger.query(e.scene)
        with self.assertRaisesRegex(Rejected, '承载'):
            self.ledger.write('step', dict(scenario=e.scene, key='loaded-reject',
                                           expected_version=e.version,
                                           data=dict(loaded_beat(),
                                                     verify=dict(loop='B', generation=1, trial='bench-90'))))
        after = self.ledger.query(e.scene)
        self.assertEqual(after['state']['tick'], before['state']['tick'])
        self.assertEqual(after['state']['layer'], 1)
        self.assertEqual(after['state']['generation'], 1)
        self.assertEqual(self.ledger.version(e.scene), before['version'])
        self.assertEqual([r[3]['status'] for r in after['history']['verifications']], ['pending'])
        self.assertNotIn(before['state']['tick'] + 1,
                         {row[0] for row in self.ledger.store.history('frames', e.scene, e.version)})

    # ---- 实际放行：带载拍按预留规则配流，通过即解锁，复工仍走 excavation resume ----
    def test_loaded_step_passes_unblocks_and_survives_reopen(self):
        e = self.prepare()
        self.register(e)
        receipt = e.call('step', dict(loaded_beat(),
                                      verify=dict(loop='B', generation=1, trial='bench-1')))
        snap = receipt['result']['snapshot']
        self.assertEqual([snap['allocation'][k]['m'] for k in 'AB'], [0, 10])
        self.assertEqual(snap['walls']['']['B'], 4)
        self.assertEqual(receipt['result']['verification']['status'], 'passed')
        self.assertEqual(receipt['result']['verification']['allocation']['m'], 10)
        # 闭锁解除但工地仍停工，须按现行 excavation resume 办理。
        self.assertTrue(self.ledger.query(e.scene)['state']['stopped'])
        e.resume()
        self.assertFalse(self.ledger.query(e.scene)['state']['stopped'])
        # 通过后普通拍恢复正常分配：M=20 时 B 实流 10。
        normal = e.call('step', cooling(mass=20))['result']
        self.assertEqual(normal['allocation']['B']['m'], 10)
        self.assertEqual(normal['heat']['B']['E'], 160)
        # 重开账簿后手续历史完整、审计通过。
        self.reopen(e)
        report = self.ledger.query(e.scene)
        statuses = [r[3]['status'] for r in report['history']['verifications']]
        self.assertEqual(statuses, ['pending', 'passed'])
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_loaded_step_rechecks_live_data_and_keeps_normal_repair_path(self):
        e = self.prepare()
        self.register(e)
        # 试排用过的数据不能当实绩：未实际报送前直接带载也必须重新核对当前状态。
        self.ledger.plan(e.scene, dict(loop='B', beats=[loaded_beat()]))
        # 堵塞代次不符即拒绝，试排不改变任何实作状态。
        e.call('step', dict(loaded_beat(),
                            verify=dict(loop='B', generation=2, trial='bench-1')), reject=True)
        self.assertEqual(self.ledger.query(e.scene)['state']['tick'], 1)
        # 旧的单回路 station repair 照常办理（本案沿用其闭锁代次语义）。
        e2 = Exercise(self.ledger, 'legacy')
        e2.call('step', cooling())
        e2.call('station block', dict(loop='A', evidence='plug'))
        e2.call('station repair', dict(loop='A', generation=1, trial='legacy-trial', mass=10))
        self.assertEqual(self.ledger.query(e2.scene)['history']['blocks'][-1][3]['active'], False)

    # ---- 更正对新旧代次的影响：旧依据失效、新一代独立验收不被撤销 ----
    def test_temperature_correction_reblocks_and_requires_new_generation(self):
        e = self.prepare()
        self.register(e)
        loaded = e.call('step', dict(loaded_beat(),
                                     verify=dict(loop='B', generation=1, trial='bench-1')))
        pass_version = loaded['version']
        e.resume()
        normal = e.call('step', cooling(mass=20))
        normal_version = normal['version']
        # 把带载拍 B 回温由 -4 更正为 -5：正温差见证消失。
        corrected = e.call('station temperature',
                           dict(loop='B', tick=2, revision=1,
                                temperature={'supply': -5, 'return': -5}))
        self.assertTrue(corrected['state']['stopped'])
        self.assertEqual(corrected['state']['generation'], 2)
        rows = self.ledger.query(e.scene)['history']['verifications']
        self.assertEqual([r[3]['status'] for r in rows], ['pending', 'passed', 'invalid'])
        self.assertEqual(rows[-1][3]['invalidated_reason'], 'non_positive_delta')
        # 第二拍与已发生普通拍的实流不得改写，旧版仍能查到当时的验收。
        old = self.ledger.query(e.scene, version=pass_version, tick=2)
        self.assertEqual(old['snapshot']['allocation']['B']['m'], 10)
        self.assertEqual(
            [r[3]['status'] for r in
             self.ledger.query(e.scene, version=normal_version)['history']['verifications']],
            ['pending', 'passed'])
        # 接下来的普通拍不再给 B 配流。
        following = e.call('step', cooling(mass=20))['result']
        self.assertEqual(following['allocation']['B']['m'], 0)
        self.assertEqual(following['allocation']['A']['m'], 10)
        # 旧代次手续不能自行打开回路。
        stale = e.call('step', dict(cooling(mass=20),
                                    verify=dict(loop='B', generation=1, trial='bench-1')), reject=True)
        self.assertIn('rejected', stale)
        # 新一代验修登记并通过后方可解锁。
        self.register(e, trial='bench-2', generation=2)
        again = e.call('step', dict(loaded_beat(),
                                    verify=dict(loop='B', generation=2, trial='bench-2')))
        self.assertEqual(again['result']['verification']['status'], 'passed')
        self.assertTrue(self.ledger.audit(e.scene, pass_version)['ok'])
        self.assertTrue(self.ledger.audit(e.scene, normal_version)['ok'])
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_correction_marks_old_basis_invalid_without_revoking_later_generation(self):
        e = self.prepare()
        self.register(e, trial='t1')
        e.call('step', dict(loaded_beat(), verify=dict(loop='B', generation=1, trial='t1')))
        e.resume()
        e.call('station block', dict(loop='B', evidence='second blockage'))
        self.register(e, trial='t2', generation=2)
        e.call('step', dict(loaded_beat(), verify=dict(loop='B', generation=2, trial='t2')))
        e.resume()
        # 更正第一代带载拍：旧依据失效，但第二代独立验收仍有效，不重新闭锁、不停工。
        e.call('station temperature', dict(loop='B', tick=2, revision=1,
                                           temperature={'supply': -5, 'return': -5}))
        state = self.ledger.query(e.scene)['state']
        self.assertFalse(state['stopped'])
        self.assertEqual(state['generation'], 2)
        statuses = {r[3]['generation']: r[3]['status']
                    for r in self.ledger.query(e.scene)['history']['verifications']}
        self.assertEqual(statuses, {1: 'invalid', 2: 'passed'})
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_cli_plan_and_audit_commands(self):
        from io import StringIO
        from contextlib import redirect_stdout
        import json
        from frost_shift.__main__ import main
        db = str(self.path)
        base = ['--db', db]
        e = self.prepare()
        self.register(e)
        request = dict(scenario=e.scene, key='cli-plan', expected_version=e.version,
                       data=dict(loop='B', beats=[loaded_beat(), loaded_beat()]))
        path = Path(self.temp.name) / 'plan.json'
        path.write_text(json.dumps(request, ensure_ascii=False), encoding='utf-8')
        out = StringIO()
        with redirect_stdout(out):
            code = main([*base, 'station', 'plan', '--file', str(path)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())['default'], 2)
        out = StringIO()
        with redirect_stdout(out):
            code = main([*base, 'audit', '--scenario', e.scene])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())['ok'])


if __name__ == '__main__':
    unittest.main()
