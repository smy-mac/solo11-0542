import tempfile
import unittest
from pathlib import Path

from frost_shift.__main__ import main
from frost_shift.demo import Exercise
from frost_shift.service import Ledger
from frost_shift.validation import Rejected, dump


def small_seed():
    # 双孔演示小账：第一层暴露热全部为零，第二层保持模板值。
    return dict(mode='joint', rules=1,
                holes=[dict(id=key, C=10, K=10, E=90, Emax=160) for key in 'AB'],
                distances=[4],
                layers=[dict(H=5, a=10, X=dict(A=0, B=0)),
                        dict(H=5, a=10, X=dict(A=10, B=10))],
                p0=2, c=3, beta='1/10', smax=8, Smax=18)


def reading():
    return {key: {'supply': -5, 'return': -4} for key in 'AB'}  # 1 °C 温差 -> 每公斤 4 kJ


def planned_tick(tick_no, pump, ground):
    return dict(M=pump, D=dict(A=10, B=10), G=dict(ground), temperatures=reading())


def plan_payload(ticks, floors):
    return dict(ticks=ticks, floors=floors)


def floors_10_by(last_a, last_b):
    return [dict(loop='A', deadline=last_a, amount=10),
            dict(loop='B', deadline=last_b, amount=10)]


def step_data(pump, ground, temps=True):
    data = dict(M=pump, D=dict(A=10, B=10), G=dict(ground))
    if temps:
        data['temperatures'] = reading()
    return data


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'dispatch.sqlite'
        self.ledger = Ledger(self.path)
        self.addCleanup(lambda: self.ledger.close())
        self.ledger.init()

    def open_small_account(self, scene='small'):
        e = Exercise(self.ledger, scene, seed=small_seed())
        # 照常制冷一拍：Q=40 与地下水热 40 相抵，拍末能量维持 90 kJ，墙厚 4 dm。
        snap = e.call('step', step_data(20, dict(A=40, B=40)))['result']
        self.assertEqual([snap['heat'][key]['E'] for key in 'AB'], [90, 90])
        self.assertEqual(snap['walls']['']['B'], 4)
        e.call('excavation cut', dict(layer=1))
        return e

    def test_signing_finds_safe_schedule_and_posts_reserved_flows(self):
        e = self.open_small_account()
        ticks = [planned_tick(2, 10, dict(A=30, B=0)),
                 planned_tick(3, 10, dict(A=0, B=30))]
        receipt = e.call('station dispatch', plan_payload(ticks, floors_10_by(3, 3)))
        agreement = receipt['result']['agreement']
        self.assertEqual([agreement['ticks'][0]['flows'][key] for key in 'AB'], [10, 0])
        self.assertEqual([agreement['ticks'][1]['flows'][key] for key in 'AB'], [0, 10])
        self.assertTrue(all(row['safe'] and row['wall'] == 4 for row in agreement['ticks']))
        report = self.ledger.query(e.scene)
        self.assertEqual(report['dispatch']['status'], 'active')
        self.assertEqual([report['dispatch']['floors'][key]['owed'] for key in 'AB'], [10, 10])

        first = e.call('step', step_data(10, dict(A=30, B=0)))['result']
        self.assertEqual([first['heat'][key]['E'] for key in 'AB'], [100, 90])
        self.assertEqual(first['walls']['']['B'], 4)
        self.assertEqual([first['allocation'][key]['reserved'] for key in 'AB'], [10, 0])
        report = self.ledger.query(e.scene)
        self.assertEqual([(report['dispatch']['floors'][key]['delivered'],
                          report['dispatch']['floors'][key]['owed']) for key in 'AB'],
                         [(10, 0), (0, 10)])

        second = e.call('step', step_data(10, dict(A=0, B=30)))['result']
        self.assertEqual([second['heat'][key]['E'] for key in 'AB'], [100, 100])
        self.assertEqual(second['walls']['']['B'], 4)
        self.assertEqual(self.ledger.query(e.scene)['dispatch']['status'], 'done')
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_reversed_full_allocations_break_wall_and_cannot_be_posted(self):
        e = self.open_small_account('reversed')
        ticks = [planned_tick(2, 10, dict(A=30, B=0)),
                 planned_tick(3, 10, dict(A=0, B=30))]
        # 签单方必须自己找到守得住的配法（先 A 后 B），不能接受把两笔整量反过来的配流。
        agreement = e.call('station dispatch', plan_payload(ticks, floors_10_by(3, 3)))['result']['agreement']
        self.assertEqual([row['flows'] for row in agreement['ticks']],
                         [dict(A=10, B=0), dict(A=0, B=10)])
        # 反序整量配流在第一拍就会把墙厚打成零，整段核验必须拒绝。
        from frost_shift import station
        config = self.ledger.query(e.scene)['config']
        ledger, wall, load = station._simulate_tick(
            config, ['A', 'B'], [4], dict(A=90, B=90),
            dict(A=0, B=0), 1, ticks[0], dict(A=0, B=10))
        self.assertEqual((wall['B'], load['safe']), (0, False))
        self.assertEqual(ledger['A']['E'], 60)
        self.assertEqual(ledger['B']['E'], 130)
        # 中途墙厚缺口不能靠“到期总量仍可凑足”放过：第一拍实拍若违背留量即被保底核验拦下。
        crooked = step_data(10, dict(A=30, B=0))
        crooked['D'] = dict(A=0, B=10)
        before = e.version
        e.call('step', crooked, True)
        self.assertEqual(e.version, before)
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_temporary_request_uses_only_unoccupied_pump_capacity(self):
        e = self.open_small_account('three-tick')
        ticks = [planned_tick(2, 10, dict(A=0, B=0)),
                 planned_tick(3, 10, dict(A=0, B=0)),
                 planned_tick(4, 10, dict(A=0, B=0))]
        agreement = e.call('station dispatch',
                           plan_payload(ticks, floors_10_by(2, 4)))['result']['agreement']
        self.assertEqual([row['flows'] for row in agreement['ticks']],
                         [dict(A=10, B=0), dict(A=0, B=10), dict(A=0, B=0)])
        first = e.call('step', step_data(10, dict(A=0, B=0)))['result']
        self.assertEqual([first['heat'][key]['E'] for key in 'AB'], [130, 90])
        report = self.ledger.query(e.scene)
        self.assertEqual([(report['dispatch']['floors'][key]['delivered'],
                          report['dispatch']['floors'][key]['owed']) for key in 'AB'],
                         [(10, 0), (0, 10)])
        # A 临时申请第二拍额外 10 kg：该拍泵量已被 B 的留量占满，临时请求拿不到量。
        second = e.call('step', step_data(10, dict(A=0, B=0)))['result']
        self.assertEqual([second['allocation'][key]['m'] for key in 'AB'], [0, 10])
        self.assertEqual(second['allocation']['A']['extra'], 0)
        self.assertEqual([second['heat'][key]['E'] for key in 'AB'], [130, 130])
        # 第三拍无留量，泵量回到孔序分配，两笔保底均已结清。
        third = e.call('step', step_data(10, dict(A=0, B=0)))['result']
        self.assertEqual([third['allocation'][key]['m'] for key in 'AB'], [10, 0])
        self.assertEqual(self.ledger.query(e.scene)['dispatch']['status'], 'done')
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_expiring_shortfall_rejects_step_and_keeps_ledger_then_resumes(self):
        e = self.open_small_account('shortfall')
        ticks = [planned_tick(2, 10, dict(A=30, B=0)),
                 planned_tick(3, 10, dict(A=0, B=30))]
        e.call('station dispatch', plan_payload(ticks, floors_10_by(3, 3)))
        first = e.call('step', step_data(10, dict(A=30, B=0)))
        self.assertEqual(first['result']['heat']['A']['E'], 100)
        version_before = e.version
        with self.assertRaisesRegex(Rejected, 'B') as caught:
            e.call('step', step_data(9, dict(A=0, B=30)))
        self.assertIn('欠 1 kg', str(caught.exception))
        # 拒绝不消耗版本，A 已实收、上拍热账和 B 的欠量保持原样。
        self.assertEqual(e.version, version_before)
        state = self.ledger.query(e.scene)
        self.assertEqual(state['state']['tick'], 2)
        self.assertEqual(state['snapshot']['heat']['A']['E'], 100)
        self.assertEqual(state['dispatch']['floors']['B']['owed'], 10)
        # 回滚后没有为失败拍产生新的约定版本，最近一行仍停在第二拍成功提交的版本。
        rows = state['history']['dispatch']
        self.assertEqual([row[0:3] for row in rows], [[0, '1', 4], [0, '1', version_before]])
        self.assertEqual(rows[-1][3]['status'], 'active')

        # 关库重开后按原条件报 10 kg，可以结清；重送成功的原请求只能取回原回执。
        original = dict(scenario=e.scene, key=first['key'], expected_version=first['version']-1,
                        data=step_data(10, dict(A=30, B=0)))
        self.ledger.close()
        self.ledger = Ledger(self.path)
        e.ledger = self.ledger
        self.assertEqual(self.ledger.write('step', original), first)
        closing = e.call('step', step_data(10, dict(A=0, B=30)))
        self.assertEqual([closing['result']['heat'][key]['E'] for key in 'AB'], [100, 100])
        self.assertEqual(self.ledger.query(e.scene)['dispatch']['status'], 'done')
        self.assertEqual(self.ledger.write('step', original), first)
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_layer_is_locked_while_agreement_is_active(self):
        e = self.open_small_account('locked')
        ticks = [planned_tick(2, 10, dict(A=0, B=0)), planned_tick(3, 10, dict(A=0, B=0))]
        e.call('station dispatch', plan_payload(ticks, floors_10_by(3, 3)))
        e.call('step', step_data(10, dict(A=0, B=0)))
        e.call('excavation cut', dict(layer=2), True)
        e.call('excavation backfill', dict(layer=1), True)
        e.call('step', step_data(10, dict(A=0, B=0)))
        self.assertEqual(self.ledger.query(e.scene)['dispatch']['status'], 'done')
        # 结清后层位作业恢复办理（回填第一层）。
        e.call('excavation backfill', dict(layer=1))
        self.assertEqual(self.ledger.query(e.scene)['state']['layer'], 0)
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_search_recovers_when_greedy_order_breaks_the_wall(self):
        # 首拍 B 带 30 kJ 地下水热：按孔序先给 A 会把 B 的墙打薄，
        # 签单方必须改出先 B 后 A 的配流，整段仍守 4 dm 墙厚并结清两笔保底。
        seed = small_seed()
        e = Exercise(self.ledger, 'reorder', seed=seed)
        e.call('step', step_data(20, dict(A=40, B=40)))
        e.call('excavation cut', dict(layer=1))
        rd = reading()
        t1 = dict(M=10, D=dict(A=10, B=10), G=dict(A=0, B=30), temperatures=rd)
        t2 = dict(M=10, D=dict(A=10, B=10), G=dict(A=0, B=0), temperatures=rd)
        agreement = e.call('station dispatch',
                           plan_payload([t1, t2], floors_10_by(3, 3)))['result']['agreement']
        self.assertEqual([row['flows'] for row in agreement['ticks']],
                         [dict(A=0, B=10), dict(A=10, B=0)])
        self.assertEqual([row['wall'] for row in agreement['ticks']], [4, 4])
        first = e.call('step', step_data(10, dict(A=0, B=30)))['result']
        self.assertEqual([first['heat'][key]['E'] for key in 'AB'], [90, 100])
        second = e.call('step', step_data(10, dict(A=0, B=0)))['result']
        self.assertEqual([second['heat'][key]['E'] for key in 'AB'], [130, 100])
        self.assertEqual(self.ledger.query(e.scene)['dispatch']['status'], 'done')
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_infeasible_submission_is_rejected_without_version_change(self):
        e = self.open_small_account('infeasible')
        version_before = e.version
        ticks = [planned_tick(2, 10, dict(A=30, B=0)),
                 planned_tick(3, 9, dict(A=0, B=30))]
        e.call('station dispatch', plan_payload(ticks, floors_10_by(3, 3)), True)
        self.assertEqual(e.version, version_before)
        self.assertIsNone(self.ledger.query(e.scene)['dispatch'])
        self.assertTrue(self.ledger.audit(e.scene)['ok'])

    def test_cli_dispatch_command_and_audit_exit_codes(self):
        import json
        request_dir = Path(self.temp.name)
        seed_path = request_dir / 'seed.json'
        seed_path.write_text(json.dumps(dict(scenario='cli', key='seed', expected_version=0,
                                             data=small_seed())), encoding='utf-8')
        base = ['--db', str(self.path)]
        self.assertEqual(main([*base, 'seed', '--file', str(seed_path)]), 0)
        for index, payload in enumerate([
                dict(scenario='cli', key='cool', expected_version=1,
                     data=step_data(20, dict(A=40, B=40))),
                dict(scenario='cli', key='cut', expected_version=2, data=dict(layer=1))], 1):
            path = request_dir / f'req-{index}.json'
            path.write_text(json.dumps(payload), encoding='utf-8')
            if index == 1:
                argv = [*base, 'step', '--file', str(path)]
            else:
                argv = [*base, 'excavation', 'cut', '--file', str(path)]
            self.assertEqual(main(argv), 0)
        ticks = [planned_tick(2, 10, dict(A=30, B=0)), planned_tick(3, 10, dict(A=0, B=30))]
        dispatch = dict(scenario='cli', key='dispatch', expected_version=3,
                        data=plan_payload(ticks, floors_10_by(3, 3)))
        path = request_dir / 'dispatch.json'
        path.write_text(json.dumps(dispatch), encoding='utf-8')
        self.assertEqual(main([*base, 'station', 'dispatch', '--file', str(path)]), 0)
        self.assertEqual(main([*base, 'audit', '--scenario', 'cli']), 0)


if __name__ == '__main__':
    unittest.main()
