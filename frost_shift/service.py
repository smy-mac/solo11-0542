import json
from math import isqrt

from . import curtain, excavation, station
from .storage import STREAMS, Storage
from .validation import Conflict, dump, fields, integer, name, require, seed_data, vector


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
                      'excavation': ('settlement',), 'survey': ()}
            snapshot = run.snapshot(tick) if subsystem is None else {t: run.get(t, tick) for t in tables[subsystem]}
            history = {t: self.store.history(t, scene, run.v) for t in
                       ('work', 'blocks', 'trials', 'incidents', 'reasons', 'readings', 'changes', 'credentials')}
            return dict(scenario=scene, version=run.v, tick=tick, config=run.config, state=run.state,
                        snapshot=snapshot, history=history, survey=run.survey_view(),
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


# A re-measurement plan is a decision tree over spans: every value a dispatched
# span may report either settles its surviving records or, while slots remain,
# continues to the best follow-up span. A record is adjudicable only when the
# same tree settles it under its own true reports; routes are never picked per
# record. Plans whose adjudicable set is strictly covered by another plan are
# dropped; remaining ties break toward larger coverage, then the lower span.
def record_verdict(flags):
    if all(flags):
        return 'sign'
    return 'reject' if not any(flags) else 'pending'


def coverage_view(coverage):
    return [dict(record=list(record), verdict=verdict) for record, verdict in sorted(coverage.items())]


def span_plan(safes, records, span, slots, measured):
    coverage, branches = {}, {}
    for value in sorted({record[span] for record in records}):
        subset = [record for record in records if record[span] == value]
        verdict = record_verdict([safes[record] for record in subset])
        branch = dict(verdict=verdict, records=[list(record) for record in subset])
        if verdict == 'pending':
            if slots > 1:
                follow = best_plan(safes, subset, slots-1, measured | {span})
                if follow is not None:
                    coverage.update(follow['coverage'])
                    branch['follow'] = follow['span']+1
                    branch['adjudicable'] = coverage_view(follow['coverage'])
        else:
            for record in subset:
                coverage[record] = verdict
        branches[str(value)] = branch
    return coverage, branches


def best_plan(safes, records, slots, measured):
    if slots < 1 or len(records) < 2:
        return None
    plans = []
    for span in range(len(records[0])):
        if span in measured or len({record[span] for record in records}) < 2:
            continue
        coverage, branches = span_plan(safes, records, span, slots, measured)
        plans.append(dict(span=span, coverage=coverage, branches=branches))
    plans = [plan for plan in plans
             if not any(set(plan['coverage']) < set(other['coverage']) for other in plans)]
    if not plans:
        return None
    plans.sort(key=lambda plan: (-len(plan['coverage']), plan['span']))
    return plans[0] if plans[0]['coverage'] else None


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
        group, _, action = operation.partition(' ')
        if group == 'survey':
            require(self.mode in ('joint', 'excavation'), '工作台隔离')
            return self.survey_action(action, data)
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

    def advance(self, data):
        n = integer(self.state['tick']+1, 1, 1000)
        frame = dict(phase=self.state['phase'], layer=self.state['layer'], minutes=[60*(n-1), 60*n])
        if self.mode in ('joint', 'station'):
            required = 'M D G' if self.mode == 'joint' else 'M D'
            fields(data, required, ('temperatures',))
            readings = data.get('temperatures', {})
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

    def survey_survivors(self, order):
        return [tuple(record) for record in order['records']
                if all(record[int(span)-1] == value for span, value in order['reports'].items())]

    def survey_safety(self, records):
        ledger = {key: dict(r=row['r']) for key, row in self.get('heat', self.state['tick']).items()}
        safes = {}
        for record in records:
            width = curtain.bottleneck(curtain.wall(self.keys, list(record), ledger))['B']
            safes[record] = excavation.loading(self.config, width, 1)['safe']
        return safes

    def survey_view(self):
        order = self.state.get('survey')
        if order is None:
            return None
        survivors = self.survey_survivors(order)
        safes = self.survey_safety(survivors)
        verdict = record_verdict(list(safes.values()))
        remaining = order['slots']-order['used']
        measured = {int(span)-1 for span in order['reports']}
        dispatched = order['dispatched']
        if verdict != 'pending':
            adjudicable = coverage_view({record: verdict for record in survivors})
            undecidable, next_span = [], None
        else:
            if dispatched is not None:
                coverage, _ = span_plan(safes, survivors, dispatched['span']-1, remaining+1, measured)
                next_span = None
            elif remaining > 0:
                plan = best_plan(safes, survivors, remaining, measured)
                coverage = plan['coverage'] if plan else {}
                next_span = plan['span']+1 if plan else None
            else:
                coverage, next_span = {}, None
            adjudicable = coverage_view(coverage)
            undecidable = [list(record) for record in survivors if record not in coverage]
        return dict(records=[list(record) for record in order['records']], slots=order['slots'],
                    used=order['used'], dispatched=dispatched, reports=order['reports'],
                    survivors=[list(record) for record in survivors], verdict=verdict,
                    next_span=next_span, adjudicable=adjudicable, undecidable=undecidable)

    def survey_action(self, action, data):
        order = self.state.get('survey')
        if action == 'open':
            fields(data, 'records slots')
            require(order is None or order['dispatched'] is None and order['used'] >= order['slots'],
                    '已有复测工单在办理')
            require(self.state['phase'] == 'freeze' and self.state['layer'] == 0 and self.state['tick'] > 0,
                    '须在冻结期、第一层未实挖且已有热账时开立')
            slots = integer(data['slots'], 1, 2)
            spans = len(self.config['distances'])
            records = data['records']
            require(isinstance(records, list) and 2 <= len(records) <= 100, '需要 2 至 100 份候选记录')
            seen, normalized = set(), []
            for record in records:
                require(isinstance(record, list) and len(record) == spans, '记录须为按原孔序的完整孔距组')
                for distance in record:
                    integer(distance, 1, 100)
                key = tuple(record)
                require(key not in seen, '候选记录重复')
                seen.add(key)
                normalized.append(list(key))
            self.state['survey'] = dict(records=normalized, slots=slots, used=0, dispatched=None,
                                        reports={}, opened=self.state['tick'])
            return dict(action='open', **self.survey_view())
        require(order is not None, '没有复测工单')
        if action == 'dispatch':
            fields(data, '')
            require(order['dispatched'] is None, '尚有已派未回的跨')
            require(order['used'] < order['slots'], '复测名额已用完')
            survivors = self.survey_survivors(order)
            safes = self.survey_safety(survivors)
            require(record_verdict(list(safes.values())) == 'pending', '复测已有明确结论，无需派单')
            measured = {int(span)-1 for span in order['reports']}
            plan = best_plan(safes, survivors, order['slots']-order['used'], measured)
            require(plan is not None, '当前记录无法通过复测裁决')
            order['used'] += 1
            order['dispatched'] = dict(span=plan['span']+1, version=self.v)
            return dict(action='dispatch', span=plan['span']+1, branches=plan['branches'],
                        **self.survey_view())
        require(action == 'report', '未知复测动作')
        fields(data, 'span distance')
        require(order['dispatched'] is not None, '没有已派未回的跨')
        span = integer(data['span'], 1, len(self.config['distances']))
        require(span == order['dispatched']['span'], '回报须为本次派出的跨')
        distance = integer(data['distance'], 1, 100)
        require(any(record[span-1] == distance for record in self.survey_survivors(order)),
                '读数与所有尚存记录矛盾')
        order['reports'][str(span)] = distance
        order['dispatched'] = None
        return dict(action='report', span=span, distance=distance, **self.survey_view())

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
                order = self.state.get('survey')
                if order is not None and target == 1:
                    verdict = record_verdict(list(self.survey_safety(self.survey_survivors(order)).values()))
                    require(verdict == 'sign', '复测工单待核，第一层不能实挖' if verdict == 'pending'
                            else '复测记录承载不足，第一层退回')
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
