import json
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import unittest
from pathlib import Path

from frost_shift.__main__ import main
from frost_shift.demo import Exercise, config
from frost_shift.service import Ledger, best_plan, span_plan


def seed3():
    seed = config()
    seed['holes'] = [dict(id=key, C=10, K=10, E=90, Emax=160) for key in 'ABC']
    seed['distances'] = [4, 4]
    seed['layers'] = [dict(H=5, a=10, X=dict(A=10, B=10, C=10)) for _ in range(2)]
    return seed


def shot(b_ground=40):
    return dict(M=30, D=dict(A=10, B=10, C=10), G=dict(A=40, B=b_ground, C=40),
                temperatures={key: {'supply': -5, 'return': -4} for key in 'ABC'})


class SurveyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'survey.sqlite'
        self.ledger = Ledger(self.path)
        self.addCleanup(self.ledger.close)
        self.ledger.init()

    def exercise(self, scene, records=None, slots=1):
        exercise = Exercise(self.ledger, scene, seed=seed3())
        exercise.call('step', shot())
        if records is not None:
            exercise.call('survey open', dict(records=records, slots=slots))
        return exercise

    def survey(self, scene, version=None):
        return self.ledger.query(scene, version)['survey']

    def test_single_slot_choice_and_realities(self):
        records = [[3, 4], [4, 4], [5, 4], [4, 5]]
        e = self.exercise('single', records=records)
        self.assertEqual(e.log[-1]['result']['next_span'], 1)
        dispatch = e.call('survey dispatch')['result']
        self.assertEqual(dispatch['span'], 1)
        self.assertEqual(dispatch['adjudicable'], [dict(record=[3, 4], verdict='sign'),
                                                   dict(record=[5, 4], verdict='reject')])
        self.assertEqual(dispatch['undecidable'], [[4, 4], [4, 5]])
        self.assertEqual(dispatch['branches']['4'], dict(verdict='pending', records=[[4, 4], [4, 5]]))
        view = self.survey('single')
        self.assertEqual(view['dispatched']['span'], 1)
        self.assertEqual(view['undecidable'], [[4, 4], [4, 5]])
        report = e.call('survey report', dict(span=1, distance=3))['result']
        self.assertEqual((report['verdict'], report['survivors']), ('sign', [[3, 4]]))
        e.call('excavation cut', dict(layer=1))
        self.assertEqual(self.ledger.query('single')['state']['layer'], 1)
        self.assertTrue(self.ledger.audit('single')['ok'])

        pending = self.exercise('single-pending', records=records)
        pending.call('survey dispatch')
        last = pending.call('survey report', dict(span=1, distance=4))['result']
        self.assertEqual(last['verdict'], 'pending')
        self.assertEqual(self.ledger.query('single-pending')['snapshot']['walls']['']['B'], 4)
        rejected = pending.call('excavation cut', dict(layer=1), True)
        self.assertIn('复测', rejected['rejected'])
        self.assertEqual(self.ledger.query('single-pending')['state']['layer'], 0)

        insufficient = self.exercise('single-reject', records=records)
        insufficient.call('survey dispatch')
        last = insufficient.call('survey report', dict(span=1, distance=5))['result']
        self.assertEqual((last['verdict'], last['survivors']), ('reject', [[5, 4]]))
        insufficient.call('excavation cut', dict(layer=1), True)
        self.assertEqual(self.ledger.query('single-reject')['state']['layer'], 0)

    def test_plan_covers_only_reachable_conclusions(self):
        safes = {(3, 4): True, (4, 4): True, (5, 4): False, (4, 5): False}
        records = sorted(safes)
        first = best_plan(safes, records, 1, set())
        self.assertEqual(first['span'], 0)
        self.assertEqual(first['coverage'], {(3, 4): 'sign', (5, 4): 'reject'})
        coverage, branches = span_plan(safes, records, 1, 1, set())
        self.assertEqual(coverage, {(4, 5): 'reject'})
        self.assertEqual(branches['4']['verdict'], 'pending')
        wider = {(3, 3): True, (5, 3): False, (4, 5): False}
        plan = best_plan(wider, sorted(wider), 1, set())
        self.assertEqual(plan['span'], 0)
        self.assertEqual(set(plan['coverage']), set(wider))

    def test_two_dispatches_branch_on_reports(self):
        records = [[3, 3], [3, 5], [5, 3], [5, 5]]
        e = self.exercise('two-slots', records=records, slots=2)
        first = e.call('survey dispatch')['result']
        self.assertEqual(first['span'], 1)
        self.assertEqual(len(first['adjudicable']), 4)
        self.assertEqual(first['branches']['3']['follow'], 2)
        self.assertEqual(first['branches']['5']['verdict'], 'reject')
        self.assertEqual(self.survey('two-slots')['undecidable'], [])
        report = e.call('survey report', dict(span=1, distance=3))['result']
        self.assertEqual((report['verdict'], report['survivors']), ('pending', [[3, 3], [3, 5]]))
        second = e.call('survey dispatch')['result']
        self.assertEqual(second['span'], 2)
        self.assertEqual(second['adjudicable'], [dict(record=[3, 3], verdict='sign'),
                                                 dict(record=[3, 5], verdict='reject')])
        last = e.call('survey report', dict(span=2, distance=3))['result']
        self.assertEqual(last['verdict'], 'sign')
        rejected = e.call('survey dispatch', {}, True)
        self.assertIn('名额', rejected['rejected'])
        e.call('excavation cut', dict(layer=1))
        self.assertEqual(self.ledger.query('two-slots')['state']['layer'], 1)
        self.assertTrue(self.ledger.audit('two-slots')['ok'])

        branch = self.exercise('two-slots-reject', records=records, slots=2)
        branch.call('survey dispatch')
        branch.call('survey report', dict(span=1, distance=3))
        branch.call('survey dispatch')
        last = branch.call('survey report', dict(span=2, distance=5))['result']
        self.assertEqual(last['verdict'], 'reject')
        branch.call('excavation cut', dict(layer=1), True)
        self.assertEqual(self.ledger.query('two-slots-reject')['state']['layer'], 0)
        self.assertTrue(self.ledger.audit('two-slots-reject')['ok'])

    def test_contradictory_report_returned_dispatch_kept(self):
        e = self.exercise('contradiction', records=[[3, 4], [5, 4]])
        e.call('survey dispatch')
        version = e.version
        rejected = e.call('survey report', dict(span=1, distance=4), True)
        self.assertIn('矛盾', rejected['rejected'])
        self.assertEqual(self.ledger.version('contradiction'), version)
        e.call('survey report', dict(span=2, distance=3), True)
        self.assertEqual(self.ledger.version('contradiction'), version)
        view = self.survey('contradiction')
        self.assertEqual(view['dispatched']['span'], 1)
        self.assertEqual(view['reports'], {})
        report = e.call('survey report', dict(span=1, distance=3))['result']
        self.assertEqual(report['verdict'], 'sign')
        e.call('survey report', dict(span=1, distance=3), True)
        self.assertTrue(self.ledger.audit('contradiction')['ok'])

    def test_sign_then_restep_recomputes_bearing(self):
        e = self.exercise('restep', records=[[3, 4], [5, 4]])
        e.call('survey dispatch')
        e.call('survey report', dict(span=1, distance=3))
        self.assertEqual(self.survey('restep')['verdict'], 'sign')
        signed = e.version
        e.call('step', shot(b_ground=50))
        query = self.ledger.query('restep')
        self.assertEqual((query['snapshot']['heat']['B']['E'], query['snapshot']['heat']['B']['r']), (80, 2))
        view = query['survey']
        self.assertEqual(view['reports'], {'1': 3})
        self.assertEqual(view['survivors'], [[3, 4]])
        self.assertEqual(view['verdict'], 'reject')
        e.call('excavation cut', dict(layer=1), True)
        self.assertEqual(self.ledger.query('restep')['state']['layer'], 0)
        self.assertEqual(self.survey('restep', signed)['verdict'], 'sign')
        self.assertTrue(self.ledger.audit('restep')['ok'])

    def test_cut_after_sign_before_restep_is_recorded(self):
        e = self.exercise('cut-first', records=[[3, 4], [5, 4]])
        e.call('survey dispatch')
        e.call('survey report', dict(span=1, distance=3))
        e.call('excavation cut', dict(layer=2), True)
        cut = e.call('excavation cut', dict(layer=1))
        self.assertEqual(cut['result']['action'], 'cut')
        query = self.ledger.query('cut-first')
        self.assertEqual(query['state']['layer'], 1)
        self.assertEqual([row[3]['action'] for row in query['history']['work']], ['cut'])
        e.call('step', shot(b_ground=50))
        self.assertTrue(self.ledger.audit('cut-first')['ok'])

    def test_sign_does_not_bypass_stoppage(self):
        e = self.exercise('stopped', records=[[3, 4], [5, 4]])
        e.call('survey dispatch')
        e.call('survey report', dict(span=1, distance=3))
        e.call('station block', dict(loop='A', evidence='plug'))
        e.call('excavation cut', dict(layer=1), True)
        self.assertEqual(self.ledger.query('stopped')['state']['layer'], 0)

    def test_open_validation_and_definite_verdict(self):
        e = self.exercise('validate')
        e.call('survey open', dict(records=[[3, 4], [3, 4]], slots=1), True)
        e.call('survey open', dict(records=[[3], [4]], slots=1), True)
        e.call('survey open', dict(records=[[3, 4], [5, 4]], slots=3), True)
        e.call('survey open', dict(records=[[3, 4]], slots=1), True)
        e.call('survey open', dict(records=[[3, 4], [5, 4]], slots=1))
        e.call('survey open', dict(records=[[3, 4], [4, 4]], slots=1), True)
        self.assertTrue(self.ledger.audit('validate')['ok'])

        fresh = Exercise(self.ledger, 'no-heat', seed=seed3())
        fresh.call('survey open', dict(records=[[3, 4], [5, 4]], slots=1), True)

        definite = self.exercise('definite', records=[[3, 4], [4, 4]])
        self.assertEqual(self.survey('definite')['verdict'], 'sign')
        definite.call('survey dispatch', {}, True)
        definite.call('excavation cut', dict(layer=1))
        self.assertEqual(self.ledger.query('definite')['state']['layer'], 1)

        spent = self.exercise('spent', records=[[3, 4], [5, 4]])
        spent.call('survey dispatch')
        spent.call('survey report', dict(span=1, distance=3))
        opened = spent.call('survey open', dict(records=[[4, 4], [4, 5]], slots=1))['result']
        self.assertEqual((opened['records'], opened['used']), ([[4, 4], [4, 5]], 0))

    def test_cli_survey_commands_and_version_query(self):
        e = self.exercise('cli', records=[[3, 4], [5, 4]])
        path = Path(self.temp.name) / 'request.json'

        def run(*argv):
            output = StringIO()
            with redirect_stdout(output):
                code = main(['--db', str(self.path), *argv])
            return code, json.loads(output.getvalue())

        path.write_text(json.dumps(dict(scenario='cli', key='dispatch', expected_version=e.version, data={})),
                        encoding='utf-8')
        code, receipt = run('survey', 'dispatch', '--file', str(path))
        self.assertEqual(code, 0)
        self.assertEqual(receipt['result']['span'], 1)
        path.write_text(json.dumps(dict(scenario='cli', key='report', expected_version=receipt['version'],
                                        data=dict(span=1, distance=3))), encoding='utf-8')
        code, receipt = run('survey', 'report', '--file', str(path))
        self.assertEqual((code, receipt['result']['verdict']), (0, 'sign'))
        code, shown = run('show', '--scenario', 'cli')
        self.assertEqual(code, 0)
        self.assertEqual(shown['survey']['verdict'], 'sign')
        code, filtered = run('survey', 'show', '--scenario', 'cli')
        self.assertEqual(code, 0)
        self.assertEqual(filtered['survey']['survivors'], [[3, 4]])
        code, report = run('audit', '--scenario', 'cli')
        self.assertEqual(code, 0)
        self.assertTrue(report['ok'])


if __name__ == '__main__':
    unittest.main()
