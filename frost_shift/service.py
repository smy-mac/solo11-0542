import json
from math import isqrt

from . import curtain, excavation, station
from .storage import STREAMS, Storage
from .validation import Conflict, Rejected, dump, fields, integer, name, require, seed_data, vector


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
                       ('work', 'blocks', 'trials', 'verifications', 'incidents', 'reasons',
                        'readings', 'changes', 'credentials')}
            return dict(scenario=scene, version=run.v, tick=tick, config=run.config, state=run.state,
                        snapshot=snapshot, history=history,
                        actual=excavation.loading(run.config, run.get('walls', run.state['tick']).get('', {}).get('B', 0),
                                                  run.state['layer']) if run.mode in ('joint', 'excavation') else None)

    def plan(self, scene, data):
        with self.store.transaction(write=False):
            self.store.schema()
            name(scene)
            require(self.version(scene) > 0, '场景不存在')
            run = self.view(scene, self.version(scene))
            return run.plan_request(data)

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
        group, _, action = operation.partition(' ')
        require(group in ('station', 'excavation') and self.mode in ('joint', group), '工作台隔离')
        if group == 'station':
            if action == 'plan':
                require(self.mode == 'joint', '带载验修仅在联合演练办理')
                return self.plan_request(data)
            return self.station_action(action, data)
        return self.work_action(action, data)

    def block_status(self):
        return self.get('blocks', 0)

    def active_blocks(self):
        return {key: row['generation'] for key, row in self.block_status().items() if row['active']}

    def verification_rows(self):
        rows = self.history('verifications')
        return [row[3] for row in rows]

    def latest_verification(self, key):
        latest = None
        for record in self.verification_rows():
            if record['loop'] == key:
                latest = record
        return latest

    def pending_verification(self, key):
        record = self.latest_verification(key)
        if record and record['status'] == 'pending':
            return record
        return None

    def recheck_verifications(self, affected):
        # 测温更正后逐代复核：失效见证只作废旧依据；若该依据仍在支撑回路解锁，则按新一代重新闭锁。
        # 先汇总全部失效依据，再判断每路是否仍有更新代次的有效验收兜底。
        invalidated = []
        for record in self.verification_rows():
            if record['status'] != 'passed' or record['loaded_tick'] < affected:
                continue
            key = record['loop']
            reading = self.get('readings', record['loaded_tick']).get(key)
            flow = self.get('allocation', record['loaded_tick']).get(key, {}).get('m', 0)
            wall = self.get('walls', record['loaded_tick'])['']['B']
            frame = self.get('frames', record['loaded_tick'])['']
            load = excavation.loading(self.config, wall, frame['layer'])
            delta = reading['return'] - reading['supply'] if reading else 0
            if flow >= self.get('loops', 0)[key]['C'] and delta > 0 and load['safe']:
                continue
            reason = ('missing_temperature' if not reading else
                      'non_positive_delta' if delta <= 0 else 'bearing')
            invalidated.append((record, reason))
        for record, reason in invalidated:
            key = record['loop']
            self.put('verifications', record['loaded_tick'], f"{key}:{record['generation']}",
                     dict(record, status='invalid', invalidated_tick=self.state['tick'],
                          invalidated_reason=reason, source_version=self.v))
        invalid_by_loop = {}
        for record, _ in invalidated:
            invalid_by_loop.setdefault(record['loop'], []).append(record['generation'])
        for key, generations in invalid_by_loop.items():
            protected = any(row['status'] == 'passed' and row['generation'] not in generations
                            for row in self.verification_rows() if row['loop'] == key)
            current = self.block_status().get(key, dict(generation=max(generations), active=False))
            if protected or current['active'] or current['generation'] not in generations:
                continue
            new_generation = current['generation'] + 1
            self.put('blocks', 0, key, dict(active=True, generation=new_generation,
                                            evidence='temperature correction invalidates verification',
                                            tick=self.state['tick'],
                                            prior_verification=current['generation']))
            self.stop('verify_basis', self.state['tick'], [key, new_generation])

    def reserve_distribute(self, holes, blocked, phase, pump, demands, readings, target, design):
        # 带载拍：先为待验回路足额留出设计流量，其余回路再按原优先序分剩余泵量。
        remaining = pump - design
        for hole in holes:
            key = hole['id']
            if key == target:
                flow = design
            else:
                capacity = hole['C'] if key not in blocked else 0
                flow = min(demands[key], capacity, remaining)
            remaining -= flow
            yield key, dict(M=pump, D=demands[key], C=hole['C'],
                            effective_C=(design if key == target else (hole['C'] if key not in blocked else 0)),
                            m=flow, shortage=demands[key]-flow, remaining=remaining,
                            block_generation=blocked.get(key), loaded=key == target)

    def simulate(self, target, beats):
        # 纯试算：走真实的拍间能量结转与同一条结算链，但不写入任何分录、不推进拍号。
        phase = self.state['phase']
        require(phase == 'freeze', '解冻相位不能安排带载验修')
        layer = self.state['layer']
        energies = self.energies(self.state['tick'])
        blocked = self.active_blocks()
        require(target in blocked, '回路当前没有闭锁')
        pending = self.pending_verification(target)
        require(pending is not None and blocked[target] == pending['generation'], '没有待带载手续')
        design = self.get('loops', 0)[target]['C']
        require(isinstance(beats, list) and 1 <= len(beats) <= 4, '试排须给出一至四拍数据')
        for index, beat in enumerate(beats):
            fields(beat, 'M D G', ('temperatures',))
            # distribute 是生成器，必须立即消费才会执行泵量、相位与测温校验。
            list(station.distribute(self.config['holes'], blocked, phase, beat['M'], beat['D'],
                                    beat.get('temperatures', {})))
            vector(beat['G'], self.keys, 0, 10000)
        arrangements = []
        for loaded in range(len(beats)):
            current = dict(energies)
            blocks_now = dict(blocked)
            detail = []
            reasons = []
            feasible = True
            for index, beat in enumerate(beats):
                readings = beat.get('temperatures', {})
                if set(readings) != set(self.keys):
                    feasible = False
                    reasons.append(dict(tick=self.state['tick']+index+1, reason='incomplete_temperatures'))
                if index == loaded:
                    entries = dict(self.reserve_distribute(
                        self.config['holes'], blocks_now, phase, beat['M'], beat['D'], readings,
                        target, design))
                    if beat['D'][target] < design or entries[target]['m'] != design:
                        feasible = False
                        reasons.append(dict(tick=self.state['tick']+index+1, reason='verification_capacity'))
                    reading = readings.get(target)
                    if reading is None:
                        feasible = False
                        reasons.append(dict(tick=self.state['tick']+index+1, reason='incomplete_temperatures'))
                    else:
                        delta = reading['return'] - reading['supply']
                        if delta <= 0:
                            feasible = False
                            reasons.append(dict(tick=self.state['tick']+index+1, reason='non_positive_delta'))
                else:
                    entries = dict((key, dict(row, loaded=False)) for key, row in
                                   station.distribute(self.config['holes'], blocks_now, phase,
                                                      beat['M'], beat['D'], readings))
                cooling = {}
                for key in self.keys:
                    reading = readings.get(key)
                    exchanged = station.exchange(entries[key]['m'], reading)
                    cooling[key] = exchanged['Q']
                exposure = excavation.exposure(self.config, self.keys, layer)
                ledger = {}
                for hole in self.config['holes']:
                    key = hole['id']
                    ledger[key] = curtain.heat(hole, current[key], cooling[key], beat['G'][key], exposure[key])
                current = {key: row['E'] for key, row in ledger.items()}
                edges = curtain.wall(self.keys, self.config['distances'], ledger)
                wall = curtain.bottleneck(edges)
                load = excavation.loading(self.config, wall['B'], layer)
                if not load['safe']:
                    feasible = False
                    reasons.append(dict(tick=self.state['tick']+index+1, reason='bearing',
                                        layer=layer, wall=wall['B'], margin=load['margin']))
                detail.append(dict(tick=self.state['tick']+index+1, loaded=index == loaded,
                                   allocation=entries, heat=current, walls=wall, load=load,
                                   delta=(readings[target]['return'] - readings[target]['supply']
                                          if readings.get(target) else None)))
                if index == loaded:
                    blocks_now = {key: gen for key, gen in blocks_now.items() if key != target}
            arrangements.append(dict(loaded_tick=self.state['tick']+loaded+1, feasible=feasible,
                                     reasons=reasons, beats=detail))
        feasible_plans = [plan for plan in arrangements if plan['feasible']]
        default = min(feasible_plans, key=lambda plan: plan['loaded_tick'], default=None)
        return dict(scenario=self.scene, tick=self.state['tick'], layer=layer, loop=target,
                    generation=blocked[target], plans=arrangements,
                    default=default['loaded_tick'] if default else None,
                    decision=('earliest loaded tick: end the blockage as soon as every beat keeps '
                              'the current layer bearing' if default else 'no feasible arrangement'))

    def plan_request(self, data):
        fields(data, 'loop beats')
        key = name(data['loop'])
        require(key in self.keys, '未知回路')
        return self.simulate(key, data['beats'])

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
            self.recheck_verifications(affected)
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
        require(action == 'repair' or action == 'verify', '未知站端动作')
        if action == 'verify':
            require(self.mode == 'joint', '带载验修仅在联合演练办理')
            generation = integer(data['generation'], 1, 2**63-1)
            if generation != previous['generation']:
                raise Conflict('旧堵塞代次')
            require(previous['active'], '回路没有待验修事故')
            trial = name(data['trial'])
            if any(row[1] == trial for row in self.history('trials')) or \
               any(row[1] == trial for row in self.history('verifications')):
                raise Conflict('试验凭证已使用')
            mass = integer(data['mass'], 0, 1000)
            require(mass >= self.get('loops', 0)[key]['C'], '试验量低于设计能力')
            pending = self.pending_verification(key)
            require(pending is None, '该堵塞代次已登记待带载')
            record = dict(loop=key, generation=generation, status='pending', trial=trial, mass=mass,
                          registered_tick=tick)
            self.put('trials', tick, trial, dict(loop=key, generation=generation, mass=mass,
                                                  kind='loaded_verification'))
            self.put('verifications', tick, f'{key}:{generation}', record)
            return record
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
        loaded = None
        if self.mode in ('joint', 'station'):
            required = 'M D G' if self.mode == 'joint' else 'M D'
            fields(data, required, ('temperatures', 'verify'))
            readings = data.get('temperatures', {})
            marker = data.get('verify')
            if marker is not None:
                require(self.mode == 'joint', '带载验修仅在联合演练办理')
                fields(marker, 'loop generation trial')
                loaded = self.check_loaded_request(n, marker, data, readings)
            for key, entry in (self.reserve_distribute(
                    self.config['holes'], self.active_blocks(), frame['phase'],
                    data['M'], data['D'], readings, loaded['loop'], loaded['C']) if loaded else
                    station.distribute(self.config['holes'], self.active_blocks(), frame['phase'],
                                       data['M'], data['D'], readings)):
                self.put('allocation', n, key, entry)
                if key in readings:
                    self.record_reading(n, key, readings[key], 1, 'inline')
            if self.mode == 'joint':
                frame['G'] = vector(data['G'], self.keys, 0, 10000)
            frame['verify'] = loaded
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
        snapshot = self.derive(n)
        if loaded is not None:
            self.complete_loaded_request(n, loaded)
            return dict(snapshot=snapshot, verification=self.latest_verification(loaded['loop']))
        return snapshot

    def check_loaded_request(self, n, marker, data, readings):
        # 实报带载按当时层位、闭锁和实报数据重新核对；任一条件不足即整笔拒绝，不写任何分录。
        require(self.state['phase'] == 'freeze', '解冻相位不能安排带载验修')
        key = name(marker['loop'])
        require(key in self.keys, '未知回路')
        generation = integer(marker['generation'], 1, 2**63-1)
        trial = name(marker['trial'])
        blocked = self.active_blocks()
        require(key in blocked and blocked[key] == generation, '堵塞代次不符或回路未闭锁')
        pending = self.pending_verification(key)
        require(pending is not None and pending['generation'] == generation
                and pending['trial'] == trial, '待验手续与登记不符')
        design = self.get('loops', 0)[key]['C']
        require(set(readings) == set(self.keys), '带载拍测温不完整')
        require(data['D'][key] >= design, '待验回路请求低于设计流量')
        require(data['M'] >= design, '总泵量不足以预留设计流量')
        delta = readings[key]['return'] - readings[key]['supply']
        require(delta > 0, '回供温差不为正，不能作为带载见证')
        entries = dict(self.reserve_distribute(
            self.config['holes'], blocked, self.state['phase'], data['M'], data['D'], readings, key, design))
        require(entries[key]['m'] == design, '待验回路未取得设计流量')
        return dict(loop=key, generation=generation, trial=trial, C=design, delta=delta)

    def complete_loaded_request(self, n, loaded):
        key = loaded['loop']
        snapshot_wall = self.get('walls', n)['']['B']
        frame = self.get('frames', n)['']
        load = excavation.loading(self.config, snapshot_wall, frame['layer'])
        if not load['safe']:
            # 与 derive 的安全停工不同：带载拍承载失守意味着本拍不能作为验收依据，整笔拒绝。
            raise Rejected(f'带载拍第 {n} 拍承载保不住当前在位层')
        pending = self.pending_verification(key)
        record = dict(pending, status='passed', loaded_tick=n,
                      allocation=self.get('allocation', n)[key], delta=loaded['delta'],
                      wall=snapshot_wall, load=load, basis_version=self.v)
        self.put('verifications', n, f"{key}:{loaded['generation']}", record)
        previous = self.block_status()[key]
        self.put('blocks', 0, key, dict(previous, active=False, verified_tick=n,
                                        verification=loaded['generation']))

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
