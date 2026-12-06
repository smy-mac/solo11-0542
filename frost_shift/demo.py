"""Synthetic exercises driven through the same ledger commands as the CLI."""
from .validation import Rejected, require


def config(mode='joint', limit=18):
    return dict(mode=mode, rules=1, holes=[dict(id=key, C=10, K=10, E=90, Emax=160) for key in 'AB'],
                distances=[4], layers=[dict(H=5, a=10, X=dict(A=10, B=10)) for _ in range(2)],
                p0=2, c=3, beta='1/10', smax=8, Smax=limit)


def cooling(ground=40, missing=False, a_return=-4, mass=20):
    temperatures = {'B': {'supply': -5, 'return': -4}}
    if not missing:
        temperatures['A'] = {'supply': -5, 'return': a_return}
    return dict(M=mass, D=dict(A=10, B=10), temperatures=temperatures, G=dict(A=ground, B=ground))


def warming(ground):
    return dict(M=0, D=dict(A=0, B=0), G=dict(A=ground, B=ground))


class DemoInterruption(RuntimeError):
    pass


class Exercise:
    def __init__(self, ledger, scene, mode='joint', limit=18, seed=None):
        self.ledger, self.scene, self.version = ledger, scene, 0
        self.log = []
        self.call('seed', config(mode, limit) if seed is None else seed)

    def call(self, op, data=None, reject=False):
        key = str(len(self.log)+1)
        request = dict(scenario=self.scene, expected_version=self.version, key=key, data=data or {})
        try:
            receipt = self.ledger.write(op, request)
        except Rejected as error:
            if not reject:
                raise
            receipt = dict(operation=op, key=key, rejected=str(error), version=self.version)
            if getattr(error, 'diagnostics', None) is not None:
                receipt['diagnostics'] = error.diagnostics
        else:
            require(not reject, f'演示预期拒绝 {op}')
            self.version = receipt['version']
        self.log.append(receipt)
        return receipt

    def resume(self, reject=False):
        # In a repeat run the local receipt still identifies the historical basis.
        state = next(item['state'] for item in reversed(self.log) if 'state' in item)
        return self.call('excavation resume', dict(generation=state['generation'], basis_version=self.version), reject)


def run_demo(ledger, case):
    ledger.init()
    exercises = []

    def start(label, mode='joint', limit=18):
        exercise = Exercise(ledger, 'demo-'+label, mode, limit)
        exercises.append(exercise)
        return exercise

    def station_cases():
        for blocked in (False, True):
            e = start(f'station-{int(blocked)}', 'station')
            if blocked:
                e.call('station block', dict(loop='A', evidence='exercise blockage'))
            request = cooling(mass=15)
            del request['G']
            e.call('station step', request)
            if blocked:
                e.call('station repair', dict(loop='A', generation=1, trial='trial', mass=0), True)
                e.call('station repair', dict(loop='A', generation=1, trial='trial', mass=10))

    def curtain_cases():
        for q in (40, 0):
            e = start(f'curtain-{q}', 'curtain')
            e.call('curtain step', dict(credential=dict(id='heat-1', tick=1, Q=dict(A=q, B=40), G=dict(A=40, B=40))))

    def excavation_cases():
        for energy in (90, 160):
            # 2/4 dm radii at distance 4 yield 2 dm, 3/3 yield 4 dm.
            e = start(f'excavation-{energy}', 'excavation')
            e.call('excavation step', dict(credential=dict(id='wall-1', tick=1, old=dict(A=90, B=90),
                                                          E=dict(A=90 if energy == 90 else 50, B=energy), distances=[4])))
            e.call('excavation cut', dict(layer=1), energy != 90)
        e = start('excavation-thaw', 'excavation')
        e.call('excavation step', dict(credential=dict(id='wall-1', tick=1, old=dict(A=90, B=90),
                                                      E=dict(A=90, B=90), distances=[4])))
        e.call('excavation cut', dict(layer=1))
        e.call('excavation backfill', dict(layer=1))
        e.call('excavation thaw')
        for tick, old, new in ((2, 90, 40), (3, 40, 0)):
            e.call('excavation step', dict(credential=dict(id=f'wall-{tick}', tick=tick,
                        old=dict(A=old, B=old), E=dict(A=new, B=new), distances=[4])))
        e.resume()
        e.call('excavation close')

    def late():
        for branch in ('normal', 'late', 'reverse'):
            e = start('temperature-'+branch)
            e.call('step', cooling())
            e.call('excavation cut', dict(layer=1))
            e.call('excavation cut', dict(layer=2), True)
            e.call('step', cooling(30, missing=branch == 'late'))
            if branch == 'late':
                e.call('station temperature', dict(loop='A', tick=2, revision=0, temperature={'supply': -5, 'return': -4}))
                e.resume(True)
                e.call('step', cooling(30))
                e.resume()
            if branch == 'reverse':
                e.call('station temperature', dict(loop='A', tick=1, revision=1, temperature={'supply': -5, 'return': -5}))

    def block():
        e = start('blocked-normal')
        e.call('step', cooling())
        e.call('step', cooling())
        e = start('blocked-recovery')
        e.call('step', cooling())
        e.call('station block', dict(loop='A', evidence='exercise blockage'))
        e.call('step', cooling())
        e.call('station repair', dict(loop='A', generation=1, trial='nine', mass=9), True)
        e.call('station repair', dict(loop='A', generation=1, trial='ten', mass=10))
        def interrupt(tick):
            raise DemoInterruption(f'第 {tick} 拍站端写入后中断')

        original = ledger.after_station
        ledger.after_station = interrupt
        try:
            # If the request already committed, this retrieves its original receipt.
            e.call('step', cooling(a_return=-3))
        except DemoInterruption as error:
            committed = ledger.query(e.scene)
            require(committed['state']['tick'] == 2 and committed['snapshot']['heat']['A']['E'] == 50,
                    '中断后已提交热账异常')
            interruption = dict(interrupted=str(error), persisted_tick=2, E=50)
        else:
            interruption = None
        finally:
            ledger.after_station = original
        if interruption is not None:
            e.call('step', cooling(a_return=-3))
        e.resume()
        e.call('excavation cut', dict(layer=1))
        if interruption is not None:
            e.log.append(interruption)

    def thaw():
        for branch, ground, limit in [('normal', 40, 18), ('recovery', 50, 18), ('cumulative', 50, 17)]:
            e = start('thaw-'+branch, limit=limit)
            e.call('step', cooling())
            e.call('excavation cut', dict(layer=1))
            e.call('excavation backfill', dict(layer=1))
            e.call('excavation thaw')
            e.call('step', warming(ground))
            e.call('step', warming(40))
            if branch == 'normal':
                e.call('step', warming(40))
            else:
                e.resume(branch == 'cumulative')
            e.call('excavation close', reject=branch == 'cumulative')

    cases = dict(station=station_cases, curtain=curtain_cases, excavation=excavation_cases,
                 temperature=late, blockage=block, thaw=thaw)
    for key, task in cases.items():
        if case in ('all', key):
            task()
    return {e.scene: e.log for e in exercises}
