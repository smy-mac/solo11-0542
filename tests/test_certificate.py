"""节流核定单双孔验收用例。

覆盖任务规定的双孔小账：
- 最大可证节流量 20，(20,0) 与 (0,20) 均可签发，(10,10) 因顺序配流墙厚为 0 被拒；
- 两种测温复核情景分别击破两种同分取舍，签发回执完整标注覆盖与失据实挖；
- 签发后经正常 station temperature 正式更正：依赖拍下修使旧单当前资格失效并指出
  第一层实挖缺乏依据，另一拍下修不影响原单计分；重新搜索同分方案不能救活旧单；
- 关库重开可查签发依据与当前资格，原场景 audit 仍然通过；
- CLI certify/certificate 与无可计分方案回执。
"""
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from frost_shift.__main__ import main
from frost_shift.demo import Exercise, config
from frost_shift.service import Ledger, select_covering_scheme
from frost_shift.validation import Conflict, Rejected

SCENE = 'throttle-demo'
CERT_KEY = 'cert-main'
TIERS = {'1': [0, 10, 20], '2': [0, 10, 20], '3': [20]}
REVIEWS = [
    {'id': 'tick1-A-return-down',
     'readings': {'1': {'A': {'supply': -5, 'return': -5}}}},
    {'id': 'tick2-A-return-down',
     'readings': {'2': {'A': {'supply': -5, 'return': -5}}}},
]
FRONT_PUMPS = {'1': 20, '2': 0, '3': 20}   # 供流靠前：只撑得住第二拍下修
BACK_PUMPS = {'1': 0, '2': 20, '3': 20}    # 供流留后：只撑得住第一拍下修


class CertificateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'training.sqlite'
        self.ledger = Ledger(self.path)
        self.addCleanup(lambda: self.ledger.close())
        self.ledger.init()

    def build_example(self, scene=SCENE, cert_key=CERT_KEY, reviews=None):
        """按题述双孔种子搭出三拍小账并完成第二拍后的第一层实挖。"""
        exercise = Exercise(self.ledger, scene, seed=config())
        temp = {'supply': -5, 'return': -4}
        first_two = dict(M=20, D={'A': 10, 'B': 10}, G={'A': 20, 'B': 20},
                         temperatures={'A': dict(temp), 'B': dict(temp)})
        exercise.call('step', first_two)
        exercise.call('step', dict(first_two))
        cut = exercise.call('excavation cut', dict(layer=1))
        exercise.call('step', dict(M=20, D={'A': 10, 'B': 10}, G={'A': 30, 'B': 30},
                                   temperatures={'A': dict(temp), 'B': dict(temp)}))
        self.assertEqual(cut['result']['after']['margin'], 0)
        request = dict(scenario=scene, key=cert_key, expected_version=exercise.version,
                       data=dict(end_tick=3, tiers=dict(TIERS),
                                 reviews=REVIEWS if reviews is None else reviews))
        return exercise, request

    def certify(self, request):
        return self.ledger.certify(request)

    def test_worked_example_max_saving_and_both_scenario_tradeoffs(self):
        exercise, request = self.build_example()
        # 原账事实：第二拍两孔能量 130、墙厚 4；暴露随第一层实挖从第三拍起生效。
        snap2 = self.ledger.query(SCENE, tick=2)['snapshot']
        self.assertEqual({k: snap2['heat'][k]['E'] for k in 'AB'}, {'A': 130, 'B': 130})
        self.assertEqual(snap2['walls']['']['B'], 4)
        cert = self.certify(request)

        self.assertEqual(cert['status'], 'issued')
        self.assertEqual(cert['score'], 20)
        self.assertEqual(cert['original_flow_total'], 60)
        selected = cert['selected']
        self.assertEqual(selected['code'], '20/0/20')
        self.assertEqual(selected['pumps'], FRONT_PUMPS)
        self.assertEqual(selected['flow_total'], 40)
        self.assertEqual(selected['saving'], 20)

        # 签发泵组的各拍实流、瓶颈墙厚与实挖承载余量。
        ticks = selected['evidence']['ticks']
        self.assertEqual(ticks['1']['flows'], {'A': 10, 'B': 10})
        self.assertEqual(ticks['1']['wall']['B'], 4)
        self.assertEqual(ticks['2']['flows'], {'A': 0, 'B': 0})
        self.assertEqual({k: ticks['2']['heat'][k]['E'] for k in 'AB'}, {'A': 90, 'B': 90})
        self.assertEqual(ticks['2']['wall']['B'], 4)
        self.assertEqual(ticks['3']['flows'], {'A': 10, 'B': 10})
        self.assertEqual(ticks['3']['wall']['B'], 4)
        self.assertEqual(ticks['3']['X'], {'A': 10, 'B': 10})  # 第一层暴露第三拍生效
        self.assertEqual([c['layer'] for c in selected['evidence']['cuts']], [1])
        cut_check = selected['evidence']['cuts'][0]
        self.assertEqual((cut_check['tick'], cut_check['B'], cut_check['P'],
                          cut_check['A'], cut_check['margin'], cut_check['safe']),
                         (2, 4, 12, 12, 0, True))

        # 9 种档位组合全部试算；(10,10) 虽节流 20 但顺序配流使第二拍 E=130/50、B=0。
        plans = {p['code']: p for p in cert['search']['plans']}
        self.assertEqual(cert['search']['combinations'], 9)
        self.assertEqual(plans['10/10/20']['saving'], 20)
        self.assertFalse(plans['10/10/20']['feasible'])
        cut_failure = next(f for f in plans['10/10/20']['failures'] if f['code'] == 'cut_bearing')
        self.assertEqual(cut_failure['tick'], 2)
        self.assertEqual(cut_failure['layer'], 1)
        self.assertIn('第一层实挖缺乏依据', cut_failure['reason'])

        # 两个同分方案的情景覆盖互不包含：靠前供流撑第二拍下修，留后供流撑第一拍下修。
        comparison = {p['code']: p for p in cert['scheme_comparison']}
        self.assertEqual(set(comparison), {'20/0/20', '0/20/20'})
        self.assertEqual(comparison['20/0/20']['comparison_coverage'], ['tick2-A-return-down'])
        self.assertEqual(comparison['0/20/20']['comparison_coverage'], ['tick1-A-return-down'])

        reviews = {r['id']: r for r in cert['reviews']}
        self.assertTrue(reviews['tick1-A-return-down']['original']['ok'])
        self.assertTrue(reviews['tick2-A-return-down']['original']['ok'])
        self.assertEqual(cert['original_unsupported_reviews'], [])
        self.assertTrue(reviews['tick2-A-return-down']['schemes']['20/0/20']['ok'])
        self.assertFalse(reviews['tick1-A-return-down']['schemes']['20/0/20']['ok'])
        self.assertTrue(reviews['tick1-A-return-down']['schemes']['0/20/20']['ok'])
        self.assertFalse(reviews['tick2-A-return-down']['schemes']['0/20/20']['ok'])

        # 回执标明所选方案能撑哪些情景、在哪个情景失去哪笔实挖的承载依据。
        self.assertEqual(selected['covers'], ['tick2-A-return-down'])
        self.assertEqual(len(selected['losses']), 1)
        loss = selected['losses'][0]
        self.assertEqual(loss['review'], 'tick1-A-return-down')
        self.assertEqual(loss['walls']['2'], 0)
        self.assertFalse(loss['cuts'][0]['safe'])
        self.assertEqual(loss['cuts'][0]['margin'], -12)
        self.assertTrue(any('第一层实挖缺乏依据' in f['reason'] for f in loss['failures']))

        # 同键同载荷幂等取回原单；同键不同载荷冲突。
        self.assertEqual(self.certify(request)['id'], cert['id'])
        with self.assertRaises(Conflict):
            self.certify(dict(request, data=dict(request['data'], score_note='other')))

        # 关库重开：签发依据与当前资格均可查，原场景 audit 仍通过。
        self.ledger.close()
        self.ledger = Ledger(self.path)
        fetched = self.ledger.certificate(SCENE, key=CERT_KEY)
        self.assertEqual(fetched['issued']['score'], 20)
        self.assertEqual(fetched['issued']['selected']['pumps'], FRONT_PUMPS)
        self.assertTrue(fetched['current']['qualified'])
        self.assertEqual(fetched['current']['walls'], {'1': 4, '2': 4, '3': 4})
        self.assertTrue(self.ledger.audit(SCENE)['ok'])

    def test_selection_prefers_wider_coverage_then_stable_front_loading(self):
        ticks = ['1', '2']
        front = dict(code='front', pumps={'1': 20, '2': 0})
        back = dict(code='back', pumps={'1': 0, '2': 20})
        wider = dict(code='wider', pumps={'1': 5, '2': 5})
        chosen = select_covering_scheme(
            [front, back], {'front': ['r2'], 'back': ['r1']}, ticks)
        self.assertEqual(chosen['code'], 'front')  # 覆盖互不包含 -> 稳定靠前取舍
        chosen = select_covering_scheme(
            [front, wider], {'front': ['r2'], 'wider': ['r1', 'r2']}, ticks)
        self.assertEqual(chosen['code'], 'wider')  # 严格更广覆盖优先

    def test_cli_certify_query_and_rejection(self):
        _exercise, request = self.build_example(scene='cli-demo', cert_key='cli-cert')
        req_path = Path(self.temp.name) / 'cert-request.json'
        req_path.write_text(json.dumps(request), encoding='utf-8')
        base = ['--db', str(self.path)]

        output = StringIO()
        with redirect_stdout(output):
            code = main([*base, 'certify', '--file', str(req_path)])
        self.assertEqual(code, 0)
        receipt = json.loads(output.getvalue())
        self.assertEqual((receipt['status'], receipt['score']), ('issued', 20))
        self.assertEqual(receipt['selected']['pumps'], FRONT_PUMPS)

        # 幂等重跑同一请求文件。
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*base, 'certify', '--file', str(req_path)]), 0)
        self.assertEqual(json.loads(output.getvalue())['id'], receipt['id'])

        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main([*base, 'certificate', '--scenario', 'cli-demo',
                                   '--key', 'cli-cert']), 0)
        queried = json.loads(output.getvalue())
        self.assertEqual(queried['issued']['score'], 20)
        self.assertTrue(queried['current']['qualified'])

        # 非法申请（末拍超过六拍）退出码 2，且不产生单据。
        bad = dict(request, key='bad-cert',
                   data=dict(end_tick=7, tiers={str(t): [20] for t in range(1, 8)}))
        bad_path = Path(self.temp.name) / 'bad-cert.json'
        bad_path.write_text(json.dumps(bad), encoding='utf-8')
        output = StringIO()
        with redirect_stdout(output):
            code = main([*base, 'certify', '--file', str(bad_path)])
        self.assertEqual(code, 2)
        self.assertIn('6', json.loads(output.getvalue())['reason'])

    def test_no_positive_saving_receipt_explains_no_plan(self):
        _exercise, request = self.build_example(cert_key='cert-original-only')
        request['data']['tiers'] = {'1': [20], '2': [20], '3': [20]}
        doc = self.certify(request)
        self.assertEqual(doc['status'], 'no_scorable_plan')
        self.assertEqual(doc['score'], 0)
        self.assertIn('无可计分的方案', doc['note'])
        fetched = self.ledger.certificate(SCENE, key='cert-original-only')
        self.assertIsNone(fetched['current'])
        self.assertEqual(fetched['issued']['status'], 'no_scorable_plan')

    def test_application_validation_and_eligibility(self):
        _exercise, request = self.build_example(cert_key='cert-valid')
        # 每拍超过四档。
        bad = dict(request, key='cert-too-many-tiers',
                   data=dict(end_tick=3,
                             tiers={'1': [0, 5, 10, 15, 20], '2': TIERS['2'], '3': [20]}))
        with self.assertRaises(Rejected):
            self.certify(bad)
        # 档位不含原档。
        bad = dict(request, key='cert-missing-original',
                   data=dict(end_tick=3, tiers={'1': [0, 10], '2': TIERS['2'], '3': [20]}))
        with self.assertRaises(Rejected):
            self.certify(bad)
        # 候选档高于原档。
        bad = dict(request, key='cert-above-original',
                   data=dict(end_tick=3, tiers={'1': [10, 30], '2': TIERS['2'], '3': [20]}))
        with self.assertRaises(Rejected):
            self.certify(bad)
        # 复核情景超过四种。
        too_many_reviews = [dict(id=f'R{i}', readings={'1': {'A': {'supply': -5, 'return': -5}}})
                            for i in range(5)]
        bad = dict(request, key='cert-too-many-reviews',
                   data=dict(end_tick=3, tiers=TIERS, reviews=too_many_reviews))
        with self.assertRaises(Rejected):
            self.certify(bad)
        # 版本冲突。
        with self.assertRaises(Conflict):
            self.certify(dict(request, key='cert-version', expected_version=request['expected_version'] - 1))

        # 第三拍（实挖之后）A 孔缺温：区间存在缺温记录，不予受理。
        scene_missing = 'missing-tick'
        exercise = Exercise(self.ledger, scene_missing, seed=config())
        temp = {'supply': -5, 'return': -4}
        clean = dict(M=20, D={'A': 10, 'B': 10}, G={'A': 20, 'B': 20},
                     temperatures={'A': dict(temp), 'B': dict(temp)})
        exercise.call('step', clean)
        exercise.call('step', dict(clean))
        exercise.call('excavation cut', dict(layer=1))
        exercise.call('step', dict(M=20, D={'A': 10, 'B': 10}, G={'A': 30, 'B': 30},
                                   temperatures={'B': dict(temp)}))  # 缺 A 测温
        missing_req = dict(scenario=scene_missing, key='cert-missing',
                           expected_version=exercise.version,
                           data=dict(end_tick=3, tiers=TIERS))
        with self.assertRaisesRegex(Rejected, '缺温'):
            self.certify(missing_req)

    def test_original_unsupported_review_is_listed_separately(self):
        severe = {'id': 'severe-both-ticks-A',
                  'readings': {'1': {'A': {'supply': -5, 'return': -5}},
                               '2': {'A': {'supply': -5, 'return': -5}}}}
        _exercise, request = self.build_example(cert_key='cert-with-severe',
                                               reviews=REVIEWS + [severe])
        cert = self.certify(request)
        self.assertEqual(cert['status'], 'issued')
        self.assertEqual(cert['score'], 20)
        # 原供流在该组合情景下第二拍 A 孔能量 50/r2、B 孔 130/r3，墙厚 0，实挖失据。
        severe_record = next(r for r in cert['reviews'] if r['id'] == severe['id'])
        self.assertFalse(severe_record['original']['ok'])
        self.assertEqual(severe_record['original']['walls']['2'], 0)
        self.assertIn('cut_bearing', [f['code'] for f in severe_record['original']['failures']])
        self.assertEqual(cert['original_unsupported_reviews'], ['severe-both-ticks-A'])
        # 覆盖比较仍只使用两种原供流可支撑的情景，互不包含时稳定选靠前方案。
        self.assertEqual(cert['selected']['pumps'], FRONT_PUMPS)
        self.assertEqual(cert['selected']['comparison_coverage'], ['tick2-A-return-down'])
        self.assertNotIn('severe-both-ticks-A', cert['selected']['comparison_coverage'])
        severe_loss = next(loss for loss in cert['selected']['losses']
                           if loss['review'] == 'severe-both-ticks-A')
        self.assertTrue(any('第一层实挖缺乏依据' in f['reason'] for f in severe_loss['failures']))

    def test_formal_correction_in_two_copies_rechecks_issued_order(self):
        exercise, request = self.build_example()
        cert = self.certify(request)
        issued_version = cert['issued_version']
        self.assertEqual(issued_version, exercise.version)

        copy1 = Path(self.temp.name) / 'copy-depends-on-tick1.sqlite'
        copy2 = Path(self.temp.name) / 'copy-depends-on-tick2.sqlite'
        shutil.copy2(self.path, copy1)
        shutil.copy2(self.path, copy2)
        ledger1 = Ledger(copy1)
        ledger2 = Ledger(copy2)
        self.addCleanup(lambda: ledger1.close())
        self.addCleanup(lambda: ledger2.close())

        # 副本一：正式下修所选靠前泵组实际依赖的第一拍 A 孔回液（内联读数修订号为 1）。
        fix_tick1 = dict(scenario=SCENE, key='formal-fix-tick1-a', expected_version=issued_version,
                         data=dict(loop='A', tick=1, revision=1,
                                   temperature={'supply': -5, 'return': -5}))
        fix_receipt_1 = ledger1.write('station temperature', fix_tick1)
        self.assertEqual(fix_receipt_1['version'], issued_version + 1)
        q1 = ledger1.certificate(SCENE, key=CERT_KEY)
        self.assertFalse(q1['current']['qualified'])
        self.assertEqual(q1['current']['walls']['2'], 0)  # 第二拍试算墙厚降到 0
        self.assertTrue(any('第一层实挖缺乏依据' in f['reason']
                            for f in q1['current']['failures']))
        self.assertEqual(q1['current']['cuts'][0]['layer'], 1)
        self.assertFalse(q1['current']['cuts'][0]['safe'])
        # 签发时的分值、泵量与证据仍是旧版。
        self.assertEqual(q1['issued']['score'], 20)
        self.assertEqual(q1['issued']['selected']['pumps'], FRONT_PUMPS)
        self.assertEqual(q1['issued']['selected']['evidence']['ticks']['2']['wall']['B'], 4)
        self.assertEqual([c[3]['action'] for c in
                          ledger1.query(SCENE)['history']['work']], ['cut'])
        self.assertEqual(ledger1.query(SCENE)['history']['work'][0][3]['B'], 4)

        # 即使按新版读数重新搜索出另一组同样节流 20 的泵量，旧单仍失效，新单另立。
        research = dict(scenario=SCENE, key='cert-research-after-fix',
                        expected_version=fix_receipt_1['version'],
                        data=dict(end_tick=3, tiers=dict(TIERS)))
        new_cert = ledger1.certify(research)
        self.assertEqual((new_cert['status'], new_cert['score']), ('issued', 20))
        self.assertEqual(new_cert['selected']['pumps'], BACK_PUMPS)
        self.assertFalse(ledger1.certificate(SCENE, key=CERT_KEY)['current']['qualified'])
        self.assertTrue(ledger1.audit(SCENE)['ok'])

        # 副本二：下修另一拍（第二拍）A 孔读数；靠前泵组第二拍零流，原单仍计同样节流量。
        fix_tick2 = dict(scenario=SCENE, key='formal-fix-tick2-a', expected_version=issued_version,
                         data=dict(loop='A', tick=2, revision=1,
                                   temperature={'supply': -5, 'return': -5}))
        fix_receipt_2 = ledger2.write('station temperature', fix_tick2)
        self.assertEqual(fix_receipt_2['version'], issued_version + 1)
        q2 = ledger2.certificate(SCENE, key=CERT_KEY)
        self.assertTrue(q2['current']['qualified'])
        self.assertEqual(q2['current']['score'], 20)
        self.assertEqual(q2['current']['saving'], 20)
        self.assertEqual(q2['current']['walls'], {'1': 4, '2': 4, '3': 4})
        self.assertEqual(q2['current']['pumps'], FRONT_PUMPS)
        self.assertTrue(ledger2.audit(SCENE)['ok'])
        self.assertEqual([c[3]['action'] for c in
                          ledger2.query(SCENE)['history']['work']], ['cut'])

        # 两份源账（原件库）的第一层实挖、原回执与原核定单均保留，资格仍有效。
        source_report = self.ledger.query(SCENE)
        source_cuts = [row for row in source_report['history']['work']
                       if row[3]['action'] == 'cut']
        self.assertEqual(len(source_cuts), 1)
        self.assertEqual((source_cuts[0][0], source_cuts[0][3]['layer'], source_cuts[0][3]['B']),
                         (2, 1, 4))
        self.assertTrue(self.ledger.audit(SCENE)['ok'])
        source_cert = self.ledger.certificate(SCENE, key=CERT_KEY)
        self.assertEqual(source_cert['issued']['score'], 20)
        self.assertTrue(source_cert['current']['qualified'])


if __name__ == '__main__':
    unittest.main()
