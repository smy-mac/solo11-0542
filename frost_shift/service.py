import json
from fractions import Fraction
from itertools import product
from math import isqrt

from . import curtain, excavation, station
from .storage import STREAMS, Storage
from .validation import Conflict, Rejected, dump, fields, integer, name, require, seed_data, vector


# Dispatch orders keep the watch quota by default: when read and watch slots trade off,
# the policy spending fewer watch slots is signed even if it spends a read slot.
PREFER_KEEP = 'watch'


def dispatch_material(data, keys):
    fields(data, 'horizon scenarios read_slots watch_slots ticks')
    horizon = integer(data['horizon'], 1, 4)
    scenes = data['scenarios']
    require(isinstance(scenes, list) and 0 < len(scenes) <= 200, '情景列表无效')
    require(len(scenes) == len(set(scenes)), '情景标识重复')
    for scene in scenes:
        name(scene)
    integer(data['read_slots'], 0, 1000)
    integer(data['watch_slots'], 0, 1000)
    ticks = data['ticks']
    require(isinstance(ticks, list) and len(ticks) == horizon, '情景拍数必须与 horizon 一致')
    for index, tick in enumerate(ticks):
        require(isinstance(tick, dict), '逐拍情景必须为对象')
        require(set(tick) <= {'read', 'ops'}, '逐拍情景字段不符')
        if 'read' in tick:
            reading = tick['read']
            require(isinstance(reading, dict) and set(reading) == set(scenes), '读表标签须覆盖全部情景')
            for label in reading.values():
                require(isinstance(label, str) and 0 < len(label) <= 200, '读表标签须为非空字符串')
        ops = tick['ops']
        require(isinstance(ops, list) and 0 < len(ops) <= 100, '每拍至少一种作业')
        op_names = []
        for op in ops:
            fields(op, 'name G', ('uses_read', 'uses_watch'))
            op_names.append(name(op['name']))
            for flag in ('uses_read', 'uses_watch'):
                require(op.get(flag, False) in (True, False), f'{flag} 须为布尔值')
            grid = op['G']
            require(isinstance(grid, dict) and set(grid) == set(scenes), '作业逐孔热量须覆盖全部情景')
            for scene in scenes:
                vector(grid[scene], keys, 0, 10000)
        require(len(op_names) == len(set(op_names)), '同拍作业名重复')
    return data


class DispatchPlanner:
    """Belief-state search over one fixed multi-tick scenario segment.

    A policy is a decision tree: at each tick it either reads the meter (branching on
    the material's labels) or acts on the current belief, then branches on the G
    vector the chosen operation actually produces per scenario.
    """

    def __init__(self, config, keys, material, energies, cumulative):
        self.config, self.keys = config, keys
        self.material = material
        self.scenarios = list(material['scenarios'])
        # Each scenario keeps an independent copy: belief pruning must not mutate the
        # handover state later reused by refusal diagnostics.
        self.energies = {scene: dict(energies) for scene in self.scenarios}
        self.totals = {scene: Fraction(cumulative) for scene in self.scenarios}

    def roll(self, scene, energies, cumulative, gvec):
        ledger = {}
        for hole in self.config['holes']:
            key = hole['id']
            ledger[key] = curtain.heat(hole, energies[key], 0, gvec[key], 0)
        result = excavation.settlement(self.config, 'thaw', ledger, cumulative)
        if not (result['increment_ok'] and result['cumulative_ok']):
            return None
        return {key: item['E'] for key, item in ledger.items()}, result['S']

    def diagnose(self, read_left, watch_left):
        # Evaluate every scenario in isolation under the same quota limits. Each entry
        # says whether any standalone continuation reaches the archive and, when at
        # least one continuation leaves frost behind, reports the worst residual, so a
        # refusal never confuses an end-of-segment archive failure with a tick breach.
        report = []
        for scene in self.scenarios:
            solo_material = self.solo_material(scene)
            outcome = self.worst_ending(scene, 0, dict(self.energies[scene]),
                                        self.totals[scene], read_left, watch_left, solo_material)
            if outcome is None:
                report.append(dict(scenario=scene, failed_tick=0, reason='settlement_limit',
                                   g=solo_material['ticks'][0]['ops'][0]['G'][scene]))
            else:
                limit_tick, finishable, residual = outcome
                report.append(dict(scenario=scene, failed_tick=limit_tick,
                                   reason='not_archivable' if residual else 'joint_uncoverable',
                                   standalone_finishable=finishable, residual=residual))
        return report

    def worst_ending(self, scene, index, energies, total, read_left, watch_left, material):
        # None when every available op breaches a settlement limit at this tick;
        # otherwise (earliest tick that can fail, whether some path reaches zero,
        # worst residual frost among the paths that do not).
        if index == len(material['ticks']):
            residual = {key: energies[key] for key in self.keys if energies[key]}
            return index, not residual, residual
        endings = []
        for op in material['ticks'][index]['ops']:
            if int(op.get('uses_read', False)) > read_left or \
                    int(op.get('uses_watch', False)) > watch_left:
                continue
            outcome = self.roll(scene, energies, total, op['G'][scene])
            if outcome is None:
                continue
            ending = self.worst_ending(scene, index+1, dict(outcome[0]), outcome[1],
                                       read_left-int(op.get('uses_read', False)),
                                       watch_left-int(op.get('uses_watch', False)), material)
            if ending is not None:
                endings.append(ending)
        if not endings:
            return None
        limit_tick = min(item[0] for item in endings)
        finishable = any(item[1] for item in endings)
        worst = max((sum(item[2].values()), item[2]) for item in endings)[1]
        return limit_tick, finishable, worst

    def solo_material(self, scene):
        # The isolated planner indexes G by its own (single) scenario id: remap every
        # per-scenario G table and reading label onto that id while keeping the values.
        ticks = []
        for tick in self.material['ticks']:
            solo_tick = dict(ops=[dict(op, G={scene: op['G'][scene]}) for op in tick['ops']])
            if 'read' in tick:
                solo_tick['read'] = {scene: tick['read'][scene]}
            ticks.append(solo_tick)
        return dict(self.material, scenarios=[scene], ticks=ticks)

    def search(self):
        roots = self.build(0, tuple(self.scenarios), self.energies, self.totals,
                           self.material['read_slots'], self.material['watch_slots'],
                           {scene: dict(read=0, watch=0) for scene in self.scenarios})
        unique = {}
        for node in roots:
            unique.setdefault(dump(node), node)
        policies = list(unique.values())
        pareto = [policy for policy in policies
                  if not any(self.dominates(other, policy) for other in policies)]
        pareto.sort(key=lambda node: (max(item['watch'] for item in node['usage'].values()),
                                      max(item['read'] for item in node['usage'].values()),
                                      dump(node)))
        return pareto

    @staticmethod
    def dominates(left, right):
        if left is right:
            return False
        no_worse = all(left['usage'][scene]['read'] <= right['usage'][scene]['read'] and
                       left['usage'][scene]['watch'] <= right['usage'][scene]['watch']
                       for scene in left['usage'])
        strictly_less = any(left['usage'][scene]['read'] < right['usage'][scene]['read'] or
                            left['usage'][scene]['watch'] < right['usage'][scene]['watch']
                            for scene in left['usage'])
        return no_worse and strictly_less

    def build(self, index, belief, energies, totals, read_left, watch_left, usage):
        if index == len(self.material['ticks']):
            # The original entry can only archive when every hole actually reaches zero.
            if all(all(energies[scene][key] == 0 for key in self.keys) for scene in belief):
                return [dict(tick=index, read=False, branches=[], terminal=True,
                             usage={scene: dict(usage[scene]) for scene in belief})]
            return []
        tick = self.material['ticks'][index]
        nodes = []
        # Defensive deep copies: sibling branches share belief ids but must never share
        # the mutable per-scenario state a deeper recursion prunes to its own belief.
        energies = {scene: dict(energies[scene]) for scene in belief}
        totals = {scene: totals[scene] for scene in belief}
        usage = {scene: dict(usage[scene]) for scene in belief}
        for read_now in ((True, False) if 'read' in tick and read_left >= 1 else (False,)):
            if read_now:
                labels = {}
                for scene in belief:
                    labels.setdefault(tick['read'][scene], []).append(scene)
                options = {label: self.label_options(index, group, energies, totals,
                                                     read_left, watch_left, usage, read_now)
                           for label, group in labels.items()}
                if any(not choices for choices in options.values()):
                    continue
                for combo in product(*options.values()):
                    branches, next_usage = [], {scene: dict(usage[scene]) for scene in belief}
                    for (label, choices), choice in zip(labels.items(), combo):
                        branch, branch_usage = choice
                        branches.append(dict(observation=label, **branch))
                        for scene, spent in branch_usage.items():
                            next_usage[scene] = spent
                    nodes.append(dict(tick=index, read=True, branches=branches,
                                      terminal=False, usage=next_usage))
            else:
                for op in tick['ops']:
                    built = self.op_branch(index, op, belief, energies, totals,
                                           read_left, watch_left, usage, read_now)
                    if built is None:
                        continue
                    for branch, next_usage in built:
                        nodes.append(dict(tick=index, read=False,
                                          branches=[dict(observation='', **branch)],
                                          terminal=False, usage=next_usage))
        return nodes

    def label_options(self, index, group, energies, totals, read_left, watch_left, usage, read_now):
        choices = []
        for op in self.material['ticks'][index]['ops']:
            built = self.op_branch(index, op, tuple(group), energies, totals,
                                   read_left, watch_left, usage, read_now)
            if built is not None:
                choices.extend(built)
        return choices

    def op_branch(self, index, op, belief, energies, totals, read_left, watch_left, usage, read_now):
        cost_read = (1 if read_now else 0) + int(op.get('uses_read', False))
        cost_watch = int(op.get('uses_watch', False))
        if cost_read > read_left or cost_watch > watch_left:
            return None
        rolled, grouped = {}, {}
        for scene in belief:
            outcome = self.roll(scene, energies[scene], totals[scene], op['G'][scene])
            if outcome is None:
                return None
            new_energy, new_total = outcome
            rolled[scene] = (dict(new_energy), new_total)
            grouped.setdefault(dump(op['G'][scene]), []).append(scene)
        children = {}
        for gkey, group in grouped.items():
            child_energies = {scene: dict(rolled[scene][0]) for scene in group}
            child_totals = {scene: rolled[scene][1] for scene in group}
            child_usage = {scene: dict(usage[scene],
                                       read=usage[scene]['read']+cost_read,
                                       watch=usage[scene]['watch']+cost_watch)
                           for scene in group}
            child_list = self.build(index+1, tuple(group), child_energies, child_totals,
                                    read_left-cost_read, watch_left-cost_watch, child_usage)
            if not child_list:
                return None
            children[gkey] = (group, child_list)
        # G-groups are disjoint; cross-products only combine sub-policies within groups.
        choices = []
        for combo in product(*(child_list for _, child_list in children.values())):
            next_usage, g_branches = {}, []
            for (gkey, (group, _)), child in zip(children.items(), combo):
                g_branches.append(dict(observation=gkey, op=op['name'],
                                       scenarios=list(group), next=child))
                for scene in group:
                    next_usage[scene] = child['usage'][scene]
            choices.append((dict(op=op['name'], groups={gkey: list(group)
                                                        for gkey, (group, _) in children.items()},
                                 g_branches=g_branches), next_usage))
        return choices


def first_step(node):
    if node['read']:
        return dict(read=True, ops=sorted({branch['op'] for branch in node['branches']}))
    return dict(read=False, ops=[node['branches'][0]['op']])



class Ledger:
    def __init__(self, path, after_station=None):
        self.store = Storage(path)
        self.db = self.store.db
        self.after_station = after_station

    def close(self):
        self.store.close()

    def init(self):
        with self.store.transaction():
            self.store.schema(create=True)
        return {'schema': 1}

    def write(self, operation, request):
        fields(request, 'scenario key expected_version', ('data',))
        scene, key = name(request['scenario']), name(request['key'])
        expected = integer(request['expected_version'], 0, 2**63-2)
        data = request.get('data', {})
        with self.store.transaction():
            self.store.schema()
            prior = self.db.execute('SELECT request,receipt FROM events WHERE scenario=? AND key=?',
                                    (scene, key)).fetchone()
            canonical = dump([operation, dict(request, data=data)])
            if prior:
                if prior[0] != canonical:
                    raise Conflict('请求键已用于不同载荷')
                return json.loads(prior[1])
            row = self.db.execute('SELECT seed FROM scenarios WHERE id=?', (scene,)).fetchone()
            if operation == 'seed':
                if row or expected != 0:
                    raise Conflict('种子不可更改，开账版本必须为零')
                config = seed_data(data)
                self.db.execute('INSERT INTO scenarios VALUES(?,?)', (scene, dump(config)))
            else:
                require(row is not None, '场景不存在')
                config = json.loads(row[0])
                current = self.version(scene)
                if expected != current:
                    raise Conflict(f'场景版本冲突，当前 {current}')
            run = Commit(self, scene, expected+1, config)
            result = run.apply(operation, data)
            run.put('state', 0, '', run.state)
            receipt = dict(scenario=scene, key=key, version=run.v, tick=run.state['tick'],
                           operation=operation, result=result, state=run.state)
            self.db.execute('INSERT INTO events VALUES(?,?,?,?,?)', (scene, run.v, key, canonical, dump(receipt)))
            return receipt

    def version(self, scene):
        return self.db.execute('SELECT COALESCE(MAX(v),0) FROM events WHERE scenario=?', (scene,)).fetchone()[0]

    def query(self, scene, version=None, tick=None, subsystem=None):
        with self.store.transaction(write=False):
            self.store.schema()
            run = self.view(scene, version)
            tick = run.state['tick'] if tick is None else integer(tick, 0, run.state['tick'])
            tables = {'station': ('allocation', 'exchange'), 'curtain': ('heat', 'edges', 'walls'),
                      'excavation': ('settlement',)}
            snapshot = run.snapshot(tick) if subsystem is None else {t: run.get(t, tick) for t in tables[subsystem]}
            history = {t: self.store.history(t, scene, run.v) for t in
                       ('work', 'blocks', 'trials', 'incidents', 'reasons', 'readings',
                        'changes', 'credentials', 'orders')}
            order_rows = history['orders']
            dispatch = None
            if order_rows:
                order = order_rows[-1][3]
                dispatch = dict(status=order['status'], issued_tick=order['issued_tick'],
                                horizon=order['horizon'], progress=order['progress'],
                                scenarios=order['scenarios'],
                                remaining_scenarios=order['remaining_scenarios'],
                                slots=dict(read=order['read_slots'], watch=order['watch_slots']),
                                slots_used=dict(read=order['read_used'], watch=order['watch_used']),
                                slots_left=dict(read=order['read_slots']-order['read_used'],
                                                watch=order['watch_slots']-order['watch_used']),
                                first_step=order['first_step'], selection=order['selection'])
            return dict(scenario=scene, version=run.v, tick=tick, config=run.config, state=run.state,
                        snapshot=snapshot, history=history, dispatch=dispatch,
                        actual=excavation.loading(run.config, run.get('walls', run.state['tick']).get('', {}).get('B', 0),
                                                  run.state['layer']) if run.mode in ('joint', 'excavation') else None)

    def view(self, scene, version):
        name(scene)
        current = self.version(scene)
        require(current > 0, '场景不存在')
        v = current if version is None else integer(version, 1, current)
        config = json.loads(self.db.execute('SELECT seed FROM scenarios WHERE id=?', (scene,)).fetchone()[0])
        return Commit(self, scene, v, config, view=True)

    def audit(self, scene, version=None):
        with self.store.transaction(write=False):
            self.store.schema()
            name(scene)
            current = self.version(scene)
            require(current > 0, '场景不存在')
            target = current if version is None else integer(version, 1, current)
            replay = Ledger(':memory:')
            try:
                replay.init()
                raw = list(self.db.execute('SELECT v,key,request,receipt FROM events WHERE scenario=? AND v<=? ORDER BY v',
                                           (scene, target)))
                for v, key, event, receipt in raw:
                    try:
                        operation, request = json.loads(event)
                        if request['scenario'] != scene or request['key'] != key or request['expected_version'] != v-1:
                            return dict(ok=False, field=f'events[{v}].identity',
                                        evidence=dict(scenario=scene, key=key, request=request))
                        result = replay.write(operation, request)
                    except (ValueError, TypeError, KeyError, sqlite3.Error) as error:
                        return dict(ok=False, field='events.request', evidence={'version': v, 'reason': str(error)})
                    difference = first_difference(json.loads(receipt), result, f'events[{v}].receipt')
                    if difference:
                        return dict(ok=False, **difference)
                seed_sql = 'SELECT seed FROM scenarios WHERE id=?'
                expected_seed = json.loads(replay.db.execute(seed_sql, (scene,)).fetchone()[0])
                stored_seed = json.loads(self.db.execute(seed_sql, (scene,)).fetchone()[0])
                difference = first_difference(stored_seed, expected_seed, 'seed')
                if difference:
                    return dict(ok=False, **difference)
                for table in STREAMS:
                    difference = first_difference(self.store.history(table, scene, target),
                                                  replay.store.history(table, scene, target), table)
                    if difference:
                        return dict(ok=False, **difference)
                view = self.view(scene, target)
                return dict(ok=True, scenario=scene, version=view.v, tick=view.state['tick'],
                            snapshot=view.snapshot(view.state['tick']),
                            changes=self.store.history('changes', scene, view.v))
            finally:
                replay.close()


def first_difference(stored, replayed, path):
    if type(stored) is type(replayed):
        if isinstance(stored, dict) and stored.keys() == replayed.keys():
            for key in sorted(stored):
                result = first_difference(stored[key], replayed[key], f'{path}.{key}')
                if result:
                    return result
            return None
        if isinstance(stored, list) and len(stored) == len(replayed):
            for index, (left, right) in enumerate(zip(stored, replayed)):
                result = first_difference(left, right, f'{path}[{index}]')
                if result:
                    return result
            return None
        if not isinstance(stored, (list, dict)) and stored == replayed:
            return None
    return dict(field=path, evidence=dict(stored=stored, replayed=replayed))


class Commit:
    def __init__(self, ledger, scene, version, config, view=False):
        self.ledger = ledger
        self.store = ledger.store
        self.scene, self.v, self.config = scene, version, config
        self.mode = config['mode']
        prior = self.get('state', 0, version if view else version-1).get('')
        self.state = prior or dict(tick=0, phase='freeze', layer=0, stopped=False, generation=0,
                                   stop_tick=None, S='0')
        limit = version if view else version-1
        holes = self.get('holes', 0, limit)
        loops = self.get('loops', 0, limit)
        neighbors = self.get('neighbors', 0, limit)
        layers = self.get('layers', 0, limit)
        if holes:
            self.config = dict(config, holes=[dict(holes[key], C=loops[key]['C']) for key in
                                             sorted(holes, key=lambda key: loops[key]['order'])],
                               distances=[neighbors[str(i)]['d'] for i in range(1, len(holes))],
                               layers=[layers[str(i)] for i in range(1, len(layers)+1)])
            # Ordering belongs to the persisted device inventory.
        self.keys = [hole['id'] for hole in self.config['holes']]

    def get(self, table, tick, version=None):
        return self.store.latest(table, self.scene, tick, self.v if version is None else version)

    def put(self, table, tick, key, value):
        self.store.put(table, self.scene, tick, str(key), self.v, value)

    def history(self, table):
        return self.store.history(table, self.scene, self.v)

    def snapshot(self, tick, version=None):
        return {table: self.get(table, tick, version) for table in
                ('frames', 'allocation', 'exchange', 'heat', 'edges', 'walls', 'settlement')}

    def apply(self, operation, data):
        if operation == 'seed':
            for index, hole in enumerate(self.config['holes']):
                key = hole['id']
                self.put('loops', 0, key, dict(C=hole['C'], order=index))
                self.put('holes', 0, key, dict({k: v for k, v in hole.items() if k != 'C'}, order=index))
            for i, distance in enumerate(self.config['distances'], 1):
                self.put('neighbors', 0, i, dict(d=distance, holes=self.keys[i-1:i+1]))
            for i, layer in enumerate(self.config['layers'], 1):
                self.put('layers', 0, i, layer)
            return {'mode': self.mode, 'rules': self.config['rules']}
        require(self.state['phase'] != 'closed', '场景已归档')
        if operation in ('step', 'station step', 'curtain step', 'excavation step'):
            required = 'step' if self.mode == 'joint' else f'{self.mode} step'
            require(operation == required, '此工作台不能推进该类型的时钟')
            return self.advance(data)
        if operation == 'dispatch':
            require(self.mode == 'joint', '派工单只受理联合账')
            return self.dispatch(data)
        group, _, action = operation.partition(' ')
        require(group in ('station', 'excavation') and self.mode in ('joint', group), '工作台隔离')
        if group == 'station':
            return self.station_action(action, data)
        return self.work_action(action, data)

    def block_status(self):
        return self.get('blocks', 0)

    def active_blocks(self):
        return {key: row['generation'] for key, row in self.block_status().items() if row['active']}

    def stop(self, reason, tick, obj, retrospective=False):
        key = dump([reason, tick, obj])
        if self.get('reasons', tick).get(key):
            return
        if not self.state['stopped']:
            self.state['generation'] += 1
            self.state['stopped'] = True
            self.put('incidents', 0, self.state['generation'], dict(active=True, opened=self.state['tick']))
        self.state['stop_tick'] = self.state['tick']
        self.put('reasons', tick, key, dict(reason=reason, object=obj, retrospective=retrospective,
                                           source_version=self.v, generation=self.state['generation'],
                                           recorded_at=self.state['tick']))

    def energies(self, tick):
        if tick == 0:
            return {hole['id']: hole['E'] for hole in self.config['holes']}
        return {key: row['E'] for key, row in self.get('heat', tick).items()}

    def record_reading(self, tick, key, value, revision, source):
        reading = dict(station.temperature(value), tick=tick, arrival=self.v, revision=revision, source=source)
        self.put('readings', tick, key, reading)
        return reading

    def station_action(self, action, data):
        tick = self.state['tick']
        if action == 'temperature':
            fields(data, 'loop tick revision temperature')
            key = name(data['loop'])
            require(key in self.keys, '未知回路')
            affected = integer(data['tick'], 1, tick)
            rev = integer(data['revision'], 0, 2**63-2)
            old = self.get('readings', affected).get(key)
            if rev != (old['revision'] if old else 0):
                raise Conflict('测温修订冲突')
            reading = self.record_reading(affected, key, data['temperature'], rev+1, 'late')
            for n in range(affected, tick+1):
                self.derive(n, recalc=True)
            return dict(old=old, new=reading, affected=[affected, tick], snapshot=self.snapshot(tick))
        fields(data, 'loop evidence' if action == 'block' else 'loop generation trial mass')
        key = name(data['loop'])
        require(key in self.keys, '未知回路')
        previous = self.block_status().get(key, dict(generation=0, active=False))
        if action == 'block':
            require(not previous['active'], '回路已闭锁')
            record = dict(active=True, generation=previous['generation']+1, evidence=name(data['evidence']), tick=tick)
            self.put('blocks', 0, key, record)
            self.stop('blocked', tick, [key, record['generation']])
            return record
        require(action == 'repair', '未知站端动作')
        generation = integer(data['generation'], 1, 2**63-1)
        if generation != previous['generation']:
            raise Conflict('旧堵塞代次')
        require(previous['active'], '回路没有待验修事故')
        trial = name(data['trial'])
        if any(row[1] == trial for row in self.history('trials')):
            raise Conflict('试验凭证已使用')
        mass = integer(data['mass'], 0, 1000)
        require(mass >= self.get('loops', 0)[key]['C'], '试验量低于设计能力')
        record = dict(previous, active=False, trial=trial, mass=mass, repair_tick=tick)
        self.put('trials', tick, trial, dict(loop=key, generation=generation, mass=mass))
        self.put('blocks', 0, key, record)
        return record

    def current_order(self):
        rows = self.store.history('orders', self.scene, self.v)
        if not rows:
            return None
        return rows[-1][3]

    def dispatch(self, data):
        require(self.state['phase'] == 'thaw', '只受理已经进入解冻的账')
        require(not self.state['stopped'], '停工账不能签发派工单')
        active = self.current_order()
        require(active is None or active['status'] == 'completed', '派工单仍在执行，不能重签')
        material = dispatch_material(data, self.keys)
        tick = self.state['tick']
        energies = self.energies(tick)
        planner = DispatchPlanner(self.config, self.keys, material, energies, self.state['S'])
        pareto = planner.search()
        if not pareto:
            raise Rejected('没有任何派工安排能让全部情景到期归档',
                           diagnostics=planner.diagnose(material['read_slots'],
                                                        material['watch_slots']))
        policy = pareto[0]
        runner_up = None
        if len(pareto) > 1:
            other = pareto[1]
            if first_step(other) != first_step(policy):
                runner_up = dict(preference=f'默认保留{PREFER_KEEP}名额', first_step=first_step(other))
        order = dict(status='active', issued_tick=tick, horizon=material['horizon'],
                     scenarios=list(material['scenarios']),
                     remaining_scenarios=list(material['scenarios']),
                     read_slots=material['read_slots'], watch_slots=material['watch_slots'],
                     read_used=0, watch_used=0, progress=0,
                     cursor=policy, policy=policy, material=material,
                     selection=dict(rule=f'lexicographic({PREFER_KEEP}_slots_first)',
                                    usage=policy['usage'], runner_up=runner_up),
                     first_step=first_step(policy))
        self.put('orders', tick, self.v, order)
        return dict(issued=True, issued_tick=tick, first_step=order['first_step'],
                    slots=dict(read=material['read_slots'], watch=material['watch_slots']),
                    selection=order['selection'], scenarios=order['scenarios'])

    def enforce_dispatch(self, n, data):
        order = self.current_order()
        if order is None or order['status'] != 'active':
            return
        require(n == order['issued_tick'] + order['progress'] + 1, '派工单与报拍拍号不衔接')
        node = order['cursor']
        require(not node.get('terminal', False), '派工单已执行完毕')
        dispatch_info = data.get('dispatch', {})
        require(isinstance(dispatch_info, dict), '派工信息须为对象')
        gvec = data['G']
        progress = order['progress']
        if node['read']:
            reading = dispatch_info.get('read')
            require(reading is not None, '本拍须先人工读表，读数未到不能报拍')
            label = name(reading)
            branch = next((item for item in node['branches'] if item['observation'] == label), None)
            require(branch is not None, '读数与任何在册情景不符')
            read_cost = 1
        else:
            require('read' not in dispatch_info, '本拍派工单不安排读表')
            branch = node['branches'][0]
            read_cost = 0
        op_name = branch['op']
        if 'op' in dispatch_info:
            require(dispatch_info.get('op') == op_name, '本拍只放行派工单指定的作业')
        op = next(item for item in order['material']['ticks'][progress]['ops']
                  if item['name'] == op_name)
        read_cost += int(op.get('uses_read', False))
        watch_cost = int(op.get('uses_watch', False))
        gbranch = next((item for item in branch['g_branches']
                        if json.loads(item['observation']) == gvec), None)
        require(gbranch is not None, '报送热量与已知读数或前拍热量排斥，派工单不放行')
        require(order['read_used'] + read_cost <= order['read_slots'], '人工读表名额不足')
        require(order['watch_used'] + watch_cost <= order['watch_slots'], '双孔值守名额不足')
        child = gbranch['next']
        order['read_used'] += read_cost
        order['watch_used'] += watch_cost
        order['progress'] += 1
        order['remaining_scenarios'] = [scene for scene in order['remaining_scenarios']
                                        if scene in gbranch['scenarios']]
        order['cursor'] = child
        if child.get('terminal', False):
            order['status'] = 'completed'
        self.put('orders', n, self.v, order)

    def advance(self, data):
        n = integer(self.state['tick']+1, 1, 1000)
        frame = dict(phase=self.state['phase'], layer=self.state['layer'], minutes=[60*(n-1), 60*n])
        if self.mode in ('joint', 'station'):
            required = 'M D G' if self.mode == 'joint' else 'M D'
            fields(data, required, ('temperatures', 'dispatch'))
            readings = data.get('temperatures', {})
            if self.mode == 'joint':
                frame['G'] = vector(data['G'], self.keys, 0, 10000)
                if self.state['phase'] == 'thaw':
                    self.enforce_dispatch(n, data)
            for key, entry in station.distribute(self.config['holes'], self.active_blocks(), frame['phase'],
                                                 data['M'], data['D'], readings):
                self.put('allocation', n, key, entry)
                if key in readings:
                    self.record_reading(n, key, readings[key], 1, 'inline')
            if self.mode == 'joint':
                frame['G'] = vector(data['G'], self.keys, 0, 10000)
        else:
            fields(data, 'credential')
            proof = data['credential']
            fields(proof, 'id tick Q G' if self.mode == 'curtain' else 'id tick old E distances',
                   ('missing', 'blocked') if self.mode == 'excavation' else ())
            label = name(proof['id'])
            require(integer(proof['tick'], 1, 1000) == n, '凭证拍号不连续')
            if any(row[1] == label for row in self.history('credentials')):
                raise Conflict('凭证已使用')
            if self.mode == 'curtain':
                frame['Q'] = vector(proof['Q'], self.keys, 0, 240000)
                frame['G'] = vector(proof['G'], self.keys, 0, 10000)
            else:
                vector(proof['old'], self.keys, 0, 1000000)
                require(proof['old'] == self.energies(n-1), '凭证拍初能量不衔接')
                vector(proof['E'], self.keys, 0, 1000000)
                distances = proof['distances']
                require(isinstance(distances, list), '孔距须为列表')
                for distance in distances:
                    integer(distance, 1, 100)
                require(distances == self.config['distances'], '凭证孔距不符')
                for hole in self.config['holes']:
                    key = hole['id']
                    require(proof['E'][key] <= hole['Emax'], '凭证超出孔能量上限')
                    require(frame['phase'] != 'thaw' or proof['E'][key] <= proof['old'][key], '解冻不能补冻')
                for field in ('missing', 'blocked'):
                    keys = proof.get(field, [])
                    require(isinstance(keys, list) and all(isinstance(k, str) and k in self.keys for k in keys)
                            and len(keys) == len(set(keys)), '凭证回路标记无效')
                    frame[field] = keys
            frame['credential'] = label
            self.put('credentials', n, label, proof)
        frame['X'] = excavation.exposure(self.config, self.keys, frame['layer'])
        self.put('frames', n, '', frame)
        self.state['tick'] = n
        return self.derive(n)

    def derive(self, tick, recalc=False):
        frame = self.get('frames', tick)['']
        previous = self.snapshot(tick, self.v-1) if recalc else None
        missing = list(frame.get('missing', []))
        cooling = frame.get('Q', {})
        if self.mode in ('joint', 'station'):
            readings = self.get('readings', tick)
            for key, entry in self.get('allocation', tick).items():
                exchanged = station.exchange(entry['m'], readings.get(key))
                self.put('exchange', tick, key, exchanged)
                cooling[key] = exchanged['Q']
                if exchanged['missing']:
                    missing.append(key)
            if self.ledger.after_station:
                self.ledger.after_station(tick)
        for key in missing:
            self.stop('missing_temperature', tick, key, recalc)
        for key in frame.get('blocked', []):
            self.stop('upstream_block', tick, key, recalc)
        if self.mode != 'station':
            old = self.energies(tick-1)
            ledger = {}
            if self.mode == 'excavation':
                proof = self.get('credentials', tick)[frame['credential']]
                for hole in self.config['holes']:
                    key = hole['id']
                    new = proof['E'][key]
                    ledger[key] = dict(old=old[key], E=new, r=isqrt(new//hole['K']))
            else:
                for hole in self.config['holes']:
                    key = hole['id']
                    ledger[key] = curtain.heat(hole, old[key], cooling[key], frame['G'][key], frame['X'][key])
            for key, item in ledger.items():
                self.put('heat', tick, key, item)
            edges = curtain.wall(self.keys, self.config['distances'], ledger)
            for key, item in edges.items():
                self.put('edges', tick, key, item)
            wall = curtain.bottleneck(edges)
            self.put('walls', tick, '', wall)
            if self.mode in ('joint', 'excavation'):
                self.safety(tick, frame, ledger, wall, recalc)
        snapshot = self.snapshot(tick)
        if recalc:
            self.put('changes', tick, '', dict(previous_version=self.v-1, before=previous, after=snapshot,
                                              delta=numeric_changes(previous, snapshot)))
        return snapshot

    def safety(self, tick, frame, ledger, wall, recalc):
        previous = self.get('settlement', tick-1).get('', {}).get('S', '0')
        result = excavation.settlement(self.config, frame['phase'], ledger, previous)
        load = excavation.loading(self.config, wall['B'], frame['layer'])
        self.put('settlement', tick, '', dict(result, load=load))
        if tick == self.state['tick']:
            self.state['S'] = result['S']
        if not load['safe']:
            self.stop('bearing', tick, frame['layer'], recalc)
        if not result['increment_ok']:
            self.stop('increment_limit', tick, '', recalc)
        if not result['cumulative_ok']:
            self.stop('cumulative_limit', tick, '', recalc)
        if recalc:
            for key, work in self.get('work', tick).items():
                if work['action'] == 'cut' and not excavation.loading(self.config, wall['B'], work['layer'])['safe']:
                    self.stop('retrospective_cut', tick, key, True)

    def work_action(self, action, data):
        tick, phase, layer = (self.state[key] for key in ('tick', 'phase', 'layer'))
        width = self.get('walls', tick).get('', {}).get('B', 0)
        if action in ('cut', 'backfill'):
            fields(data, 'layer')
            target = integer(data['layer'], 1, len(self.config['layers']))
            require(tick > 0 and phase == 'freeze', '须完成制冷拍方可分层作业')
            if action == 'cut':
                require(target == layer+1 and not self.state['stopped'], '层序错误或工地停工')
                require(not any(item[3]['action'] == 'cut' and item[3]['layer'] == target
                                for item in self.history('work')), '本案已实挖过该层')
                next_layer = target
                require(excavation.loading(self.config, width, next_layer)['safe'], '目标层承载不足')
            else:
                require(target == layer, '须由最深层回填')
                next_layer = layer-1
            record = dict(action=action, layer=target, basis_version=self.v-1,
                          before=excavation.loading(self.config, width, layer),
                          after=excavation.loading(self.config, width, next_layer),
                          exposure_before=excavation.exposure(self.config, self.keys, layer),
                          exposure_after=excavation.exposure(self.config, self.keys, next_layer), B=width)
            record['depth'] = record['after']['depth']
            self.state['layer'] = next_layer
        elif action == 'thaw':
            fields(data, '')
            require(phase == 'freeze' and not self.state['stopped'] and layer == 0 and
                    any(item[3]['action'] == 'cut' for item in self.history('work')), '须开放且实挖后全部回填')
            self.state['phase'] = 'thaw'
            record = dict(action=action, E=self.energies(tick))
        elif action == 'close':
            fields(data, '')
            settled = self.get('settlement', tick).get('', {})
            require(phase == 'thaw' and not self.state['stopped'] and
                    not any(self.energies(tick).values()) and settled.get('cumulative_ok', False), '归档条件不足')
            self.state['phase'] = 'closed'
            record = dict(action=action, S=self.state['S'], E=self.energies(tick))
        else:
            require(action == 'resume', '未知开挖动作')
            fields(data, 'generation basis_version')
            generation = integer(data['generation'], 1, 2**63-1)
            basis = integer(data['basis_version'], 1, 2**63-1)
            if generation != self.state['generation'] or basis != self.v-1:
                raise Conflict('事故代次或依据版本冲突')
            require(self.state['stopped'] and tick > self.state['stop_tick'], '须在最后事故原因之后完成新拍')
            frame = self.get('frames', tick)['']
            require(not self.active_blocks() and not frame.get('blocked') and not frame.get('missing') and
                    not any(item['missing'] for item in self.get('exchange', tick).values()), '仍有堵塞或缺温')
            settled = self.get('settlement', tick)['']
            if phase == 'freeze':
                require(width > 0 and excavation.loading(self.config, width, layer)['safe'], '当前墙厚或承载不足')
            else:
                require(settled['increment_ok'] and settled['cumulative_ok'], '沉降超限')
            incident = self.get('incidents', 0)[str(generation)]
            self.put('incidents', 0, generation, dict(incident, active=False, resumed=tick, basis_version=basis))
            self.state['stopped'] = False
            record = dict(action=action, generation=generation, basis_version=basis)
        self.put('work', tick, self.v, record)
        return record


def numeric_changes(before, after):
    from fractions import Fraction

    result = {}

    def visit(left, right, path):
        if isinstance(left, dict) and isinstance(right, dict):
            for key in left.keys() & right.keys():
                visit(left[key], right[key], path+[key])
        elif type(left) is int and type(right) is int and left != right:
            result[dump(path)] = right-left
        elif path[-1] in ('s', 'S') and left != right:
            result[dump(path)] = str(Fraction(right)-Fraction(left))

    visit(before, after, [])
    return result
