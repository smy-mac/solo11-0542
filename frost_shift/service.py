import json
from fractions import Fraction
from itertools import product
from math import isqrt

from . import curtain, excavation, station
from .storage import STREAMS, Storage
from .validation import Conflict, Rejected, dump, fields, integer, name, require, seed_data, vector


# 节流核定单（离线训练评分专用）的受理与试算参数。
CERT_SCHEMA = 1
CERT_MAX_TICKS = 6
CERT_MAX_TIERS = 4
CERT_MAX_REVIEWS = 4
CERT_STATUS_ISSUED = 'issued'
CERT_STATUS_NO_PLAN = 'no_scorable_plan'


def reading_pair(row):
    """读数行可能是测温对象本身，也可能是带 tick/revision 的持久化行，统一取供回温。"""
    if not row:
        return None
    return {'supply': row['supply'], 'return': row['return']}


def simulate_interval(config, keys, facts, pumps, base_readings=None, review_readings=None):
    """按候选泵量重跑一个区间的配流、换热、整数墙厚结转与承载核对。

    固定事实（逐孔需求、G、每拍在位层、初始能量、实挖/回填位置）来自核定单或
    签发时账簿；读数可被复核情景或签发后的正式更正整体替换。返回每拍证据、
    每次实挖的承载余量与全部停工/失据原因。
    """
    end = facts['end_tick']
    tick_keys = [str(t) for t in range(1, end + 1)]
    initial = facts.get('initial_E') or {hole['id']: hole['E'] for hole in config['holes']}
    energy = dict(initial)
    cumulative = Fraction(0)
    rows = {}
    failures = []
    total_flow = 0
    for tk in tick_keys:
        tick = int(tk)
        tick_fact = facts['ticks'][tk]
        pump = integer(pumps[tk], 0, 1000)
        if base_readings is not None:
            tick_base = base_readings.get(tk) or base_readings.get(tick) or {}
        else:
            tick_base = tick_fact.get('readings') or {}
        readings = {key: reading_pair(tick_base.get(key)) for key in keys}
        if review_readings:
            overrides = review_readings.get(tk) or review_readings.get(tick) or {}
            for key, temp in overrides.items():
                readings[key] = {'supply': temp['supply'], 'return': temp['return']}
        present = {key: temp for key, temp in readings.items() if temp is not None}
        allocation = list(station.distribute(config['holes'], {}, 'freeze', pump,
                                             tick_fact['D'], present))
        flows, allocations, cooling, exchanges = {}, {}, {}, {}
        for key, entry in allocation:
            flow = entry['m']
            flows[key] = flow
            total_flow += flow
            exchanged = station.exchange(flow, readings.get(key))
            cooling[key] = exchanged['Q']
            exchanges[key] = dict(Q=exchanged['Q'], missing=exchanged['missing'])
            allocations[key] = dict(entry)
            if exchanged['missing']:
                failures.append(dict(code='missing_temperature', tick=tick, hole=key,
                                     reason=f'第{tick}拍回路 {key} 有实流但缺测温，按原规则将停工'))
        layer = tick_fact['layer']
        exposure = excavation.exposure(config, keys, layer)
        ledger = {}
        for hole in config['holes']:
            key = hole['id']
            item = curtain.heat(hole, energy[key], cooling[key], tick_fact['G'][key], exposure[key])
            ledger[key] = item
            energy[key] = item['E']
        edges = curtain.wall(keys, config['distances'], ledger)
        wall = curtain.bottleneck(edges)
        settlement = excavation.settlement(config, 'freeze', ledger, cumulative)
        cumulative = Fraction(settlement['S'])
        if not settlement['increment_ok']:
            failures.append(dict(code='settlement_increment', tick=tick,
                                 reason=f'第{tick}拍沉降增量超限'))
        if not settlement['cumulative_ok']:
            failures.append(dict(code='settlement_cumulative', tick=tick,
                                 reason=f'第{tick}拍累计沉降超限'))
        inplace = excavation.loading(config, wall['B'], layer)
        if not inplace['safe']:
            failures.append(dict(code='bearing', tick=tick, layer=layer,
                                 reason=f'第{tick}拍在位第{layer}层承载不足：墙厚 B={wall["B"]} dm，'
                                        f'余量 {inplace["margin"]} kPa'))
        rows[tk] = dict(tick=tick, phase='freeze', layer=layer, pump=pump,
                        demand=dict(tick_fact['D']), flows=flows, total_flow=sum(flows.values()),
                        allocation=allocations, exchange=exchanges, G=dict(tick_fact['G']),
                        X=exposure, heat=ledger, edges=edges, wall=wall,
                        settlement=settlement, load=inplace)
    cuts = []
    for cut in facts.get('cuts', []):
        tick = cut['tick']
        layer = cut['layer']
        wall = rows[str(tick)]['wall']
        load = excavation.loading(config, wall['B'], layer)
        check = dict(tick=tick, version=cut.get('version'), action='cut', layer=layer,
                     B=wall['B'], bottlenecks=list(wall['bottlenecks']),
                     P=load['P'], A=load['A'], margin=load['margin'], safe=load['safe'])
        cuts.append(check)
        if not load['safe']:
            ordinal = '一二三四五六七八九'[layer - 1] if 1 <= layer <= 9 else str(layer)
            failures.append(dict(code='cut_bearing', tick=tick, layer=layer,
                                 reason=f'第{ordinal}层实挖缺乏依据（目标层 {layer}，第{tick}拍办理）：'
                                        f'试算墙厚 B={wall["B"]} dm，承载 A={load["A"]} kPa '
                                        f'< 需求 P={load["P"]} kPa，余量 {load["margin"]} kPa'))
    return dict(ok=not failures, ticks=rows, cuts=cuts, failures=failures, total_flow=total_flow)


def compact_trial(trial):
    """供方案比较与检索摘要使用的紧凑 verdict。"""
    return dict(ok=trial['ok'], total_flow=trial['total_flow'],
                walls={tk: row['wall']['B'] for tk, row in trial['ticks'].items()},
                cuts=[dict(tick=cut['tick'], layer=cut['layer'], B=cut['B'],
                           margin=cut['margin'], safe=cut['safe']) for cut in trial['cuts']],
                failures=[dict(code=f['code'], tick=f.get('tick'), layer=f.get('layer'),
                               reason=f['reason']) for f in trial['failures']])


def parse_cert_application(data, keys):
    fields(data, 'end_tick tiers', ('reviews',))
    end = integer(data['end_tick'], 1, CERT_MAX_TICKS)
    tick_keys = [str(t) for t in range(1, end + 1)]
    tiers_in = data['tiers']
    require(isinstance(tiers_in, dict), 'tiers 须为按拍键控的泵量档对象')
    require(set(tiers_in) == set(tick_keys), f'tiers 须恰好覆盖第1至{end}拍，键为 {tick_keys}')
    tiers = {}
    for tk in tick_keys:
        raw = tiers_in[tk]
        require(isinstance(raw, list) and 1 <= len(raw) <= CERT_MAX_TIERS,
                f'第{tk}拍泵量档须为 1 至 {CERT_MAX_TIERS} 个整数')
        values = [integer(value, 0, 1000) for value in raw]
        require(len(set(values)) == len(values), f'第{tk}拍泵量档不得重复')
        tiers[tk] = values
    reviews = []
    raw_reviews = data.get('reviews', [])
    require(isinstance(raw_reviews, list) and len(raw_reviews) <= CERT_MAX_REVIEWS,
            f'复核情景至多 {CERT_MAX_REVIEWS} 种')
    seen = set()
    for index, review in enumerate(raw_reviews, 1):
        fields(review, 'readings', ('id',))
        rid = name(review.get('id') or f'R{index}')
        require(rid not in seen, '复核情景标识重复')
        seen.add(rid)
        readings_in = review['readings']
        require(isinstance(readings_in, dict), '情景 readings 须按拍键控')
        overrides = {}
        for tick_key, hole_map in readings_in.items():
            require(isinstance(tick_key, str) and tick_key.isdigit(), '情景拍号须为十进制字符串')
            tick = integer(int(tick_key), 1, end)
            require(isinstance(hole_map, dict), f'第{tick}拍情景读数须按孔键控')
            clean = {}
            for hole, temp in hole_map.items():
                hole = name(hole)
                require(hole in keys, f'情景含未知回路 {hole}')
                clean[hole] = station.temperature(temp)
            overrides[str(tick)] = clean
        reviews.append(dict(id=rid, readings=overrides))
    return end, tiers, reviews


def collect_cert_facts(view, end):
    """从已提交账簿固定核定所需事实：原档泵量、逐孔请求、温度、G、在位层与作业位置。"""
    keys = view.keys
    ticks = {}
    original_total = 0
    for tick in range(1, end + 1):
        tk = str(tick)
        frame = view.get('frames', tick).get('')
        require(isinstance(frame, dict), f'第{tick}拍帧账不存在，无法核定到末拍 {end}')
        allocations = view.get('allocation', tick)
        require(isinstance(allocations, dict) and all(key in allocations for key in keys),
                f'第{tick}拍配流账不完整')
        readings_rows = view.get('readings', tick) or {}
        m0 = allocations[keys[0]]['M']
        demand = {key: allocations[key]['D'] for key in keys}
        for key in keys:
            original_total += allocations[key]['m']
        temperatures = {key: reading_pair(readings_rows.get(key)) for key in keys}
        ground = frame.get('G')
        require(isinstance(ground, dict) and set(ground) == set(keys), f'第{tick}拍地下水热量账缺失')
        ticks[tk] = dict(M0=m0, D=demand, G={key: integer(ground[key], 0, 10000) for key in keys},
                         layer=frame['layer'], phase=frame.get('phase'),
                         readings=temperatures, frame_X=frame.get('X'))
    work = []
    for tick, _object, version, record in view.history('work'):
        if record.get('action') in ('cut', 'backfill') and tick <= end:
            work.append(dict(tick=tick, version=version, action=record['action'], layer=record['layer']))
    work.sort(key=lambda item: (item['version'], item['tick']))
    cuts = [item for item in work if item['action'] == 'cut']
    return dict(end_tick=end, scenario=view.scene, issued_version=view.v,
                initial_E={hole['id']: hole['E'] for hole in view.config['holes']},
                ticks=ticks, work=work, cuts=cuts, original_flow_total=original_total)


def certify_eligibility(view, facts):
    require(view.config.get('mode') == 'joint', '节流核定单仅受理联合（joint）模式账')
    for tk, tick_fact in facts['ticks'].items():
        require(tick_fact['phase'] == 'freeze',
                f'第{tk}拍账簿阶段为 {tick_fact["phase"]}，指定区间须始终处于冻结阶段')
    require(facts['cuts'], '区间内没有成功办理的 excavation cut，不予核定')
    for tick, _object, _version, record in view.history('reasons'):
        if tick <= facts['end_tick'] and record.get('reason') in (
                'blocked', 'upstream_block', 'missing_temperature'):
            raise Rejected(f'区间第{tick}拍存在堵塞或缺温记录（{record.get("reason")}），不予受理')
    for _tick, _object, _version, record in view.history('blocks'):
        block_tick = record.get('tick')
        if record.get('active') is True and isinstance(block_tick, int) and block_tick <= facts['end_tick']:
            raise Rejected(f'区间第{block_tick}拍存在回路堵塞，不予受理')


def enumerate_plans(config, keys, facts, tiers, tick_keys):
    choices = [sorted(set(tiers[tk])) for tk in tick_keys]
    plans = []
    for index, combo in enumerate(product(*choices)):
        pumps = {tk: value for tk, value in zip(tick_keys, combo)}
        trial = simulate_interval(config, keys, facts, pumps)
        code = '/'.join(str(pumps[tk]) for tk in tick_keys)
        plans.append(dict(index=index, code=code, pumps=pumps, trial=trial,
                          feasible=trial['ok'],
                          saving=facts['original_flow_total'] - trial['total_flow']))
    return plans


def select_covering_scheme(winners, comparable_coverage, tick_keys):
    """覆盖严格更广者优先；覆盖互不包含时按拍序优先靠前供流，再按枚举序稳定取舍。"""
    def ranking(item):
        index, plan = item
        covered = comparable_coverage.get(plan['code'], [])
        front_loaded = tuple(-plan['pumps'][tk] for tk in tick_keys)
        return (-len(covered), front_loaded, index)
    return min(enumerate(winners), key=ranking)[1]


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
        self.ensure_certificates()
        return {'schema': 1}

    def ensure_certificates(self):
        # 核定单是离线评分产物，独立于业务事件流；IF NOT EXISTS 兼容已初始化的旧库。
        self.db.execute('''CREATE TABLE IF NOT EXISTS certificates(
            id TEXT PRIMARY KEY, scenario TEXT NOT NULL, cert_key TEXT NOT NULL,
            issued_v INTEGER NOT NULL, status TEXT NOT NULL,
            request TEXT NOT NULL, document TEXT NOT NULL,
            UNIQUE(scenario, cert_key))''')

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
                       ('work', 'blocks', 'trials', 'incidents', 'reasons', 'readings', 'changes', 'credentials')}
            return dict(scenario=scene, version=run.v, tick=tick, config=run.config, state=run.state,
                        snapshot=snapshot, history=history,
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

    def certify(self, request):
        """签发（或幂等取回）一张节流核定单。核定不写业务事件、不改变账簿状态。"""
        fields(request, 'scenario key expected_version', ('data',))
        scene, cert_key = name(request['scenario']), name(request['key'])
        expected = integer(request['expected_version'], 0, 2**63 - 2)
        data = request.get('data', {})
        self.ensure_certificates()
        canonical = dump(['certify', dict(request, data=data)])
        with self.store.transaction():
            self.store.schema()
            prior = self.db.execute(
                'SELECT request,document FROM certificates WHERE scenario=? AND cert_key=?',
                (scene, cert_key)).fetchone()
            if prior:
                if prior[0] != canonical:
                    raise Conflict('核定单请求键已用于不同载荷')
                return json.loads(prior[1])
            current = self.version(scene)
            require(current > 0, '场景不存在')
            if expected != current:
                raise Conflict(f'场景版本冲突，当前 {current}')
            document = self.build_certificate(scene, cert_key, data, current)
            self.db.execute('INSERT INTO certificates VALUES(?,?,?,?,?,?,?)',
                            (document['id'], scene, cert_key, current, document['status'],
                             canonical, dump(document)))
            return document

    def certificate(self, scene, key=None, cert_id=None):
        """查询核定单：指定 key/id 返回签发旧版证据加当前资格复核；都不给则列全部。"""
        name(scene)
        self.ensure_certificates()
        if key is None and cert_id is None:
            rows = self.db.execute(
                'SELECT cert_key,id,issued_v,status,document FROM certificates '
                'WHERE scenario=? ORDER BY issued_v,rowid', (scene,)).fetchall()
            return dict(scenario=scene, certificates=[
                dict(key=row[0], id=row[1], issued_version=row[2], status=row[3],
                     document=json.loads(row[4])) for row in rows])
        if cert_id is not None:
            row = self.db.execute(
                'SELECT document FROM certificates WHERE id=?', (name(cert_id),)).fetchone()
        else:
            row = self.db.execute(
                'SELECT document FROM certificates WHERE scenario=? AND cert_key=?',
                (scene, name(key))).fetchone()
        require(row is not None, '节流核定单不存在')
        issued = json.loads(row[0])
        current = self.recheck_certificate(issued) if issued.get('status') == CERT_STATUS_ISSUED else None
        return dict(issued=issued, current=current)

    def recheck_certificate(self, issued):
        """以当前最新读数重新核对已签发的同一组泵量与原作业；绝不重新搜索方案。"""
        scene = issued['scenario']
        end = issued['end_tick']
        tick_keys = [str(t) for t in range(1, end + 1)]
        view = self.view(scene, None)
        live_readings, changed = {}, []
        frozen_ticks = issued['fixed_facts']['ticks']
        for tk in tick_keys:
            tick = int(tk)
            rows = view.get('readings', tick) or {}
            live_readings[tk] = {key: reading_pair(rows.get(key)) for key in view.keys}
            for key in view.keys:
                before = frozen_ticks[tk].get('readings', {}).get(key)
                after = live_readings[tk][key]
                if before != after:
                    changed.append(dict(tick=tick, hole=key, before=before, after=after))
        pumps = {tk: integer(issued['selected']['pumps'][tk], 0, 1000) for tk in tick_keys}
        trial = simulate_interval(view.config, view.keys, issued['fixed_facts'], pumps,
                                 base_readings=live_readings)
        return dict(version=view.v, state_tick=view.state['tick'],
                    qualified=trial['ok'], score=issued['score'], pumps=pumps,
                    original_flow_total=issued['original_flow_total'],
                    total_flow=trial['total_flow'],
                    saving=issued['original_flow_total'] - trial['total_flow'],
                    changed_readings=changed,
                    walls={tk: trial['ticks'][tk]['wall']['B'] for tk in tick_keys},
                    trials=trial['ticks'], cuts=trial['cuts'], failures=trial['failures'])

    def build_certificate(self, scene, cert_key, data, current_v):
        view = self.view(scene, None)
        require(view.config.get('mode') == 'joint', '节流核定单仅受理联合（joint）模式账')
        end, requested_tiers, reviews = parse_cert_application(data, view.keys)
        facts = collect_cert_facts(view, end)
        certify_eligibility(view, facts)
        tick_keys = [str(t) for t in range(1, end + 1)]
        for tk in tick_keys:
            original = facts['ticks'][tk]['M0']
            values = requested_tiers[tk]
            require(original in values, f'第{tk}拍档位必须包含原泵量 {original}')
            require(all(value <= original for value in values),
                    f'第{tk}拍候选档不得高于原档 {original}')
        plans = enumerate_plans(view.config, view.keys, facts, requested_tiers, tick_keys)
        feasible = [plan for plan in plans if plan['feasible']]
        max_saving = max((plan['saving'] for plan in feasible), default=0)
        winners = [plan for plan in feasible if max_saving > 0 and plan['saving'] == max_saving]

        review_records = []
        comparable_ids = []
        for review in reviews:
            overrides = review['readings']
            original_pumps = {tk: facts['ticks'][tk]['M0'] for tk in tick_keys}
            original_trial = simulate_interval(view.config, view.keys, facts, original_pumps,
                                               review_readings=overrides)
            results = {}
            for plan in winners:
                trial = simulate_interval(view.config, view.keys, facts, plan['pumps'],
                                           review_readings=overrides)
                results[plan['code']] = compact_trial(trial)
            record = dict(id=review['id'], readings=overrides,
                          original=compact_trial(original_trial), schemes=results)
            review_records.append(record)
            if original_trial['ok']:
                comparable_ids.append(review['id'])

        document = dict(kind='throttle_certificate', schema=CERT_SCHEMA,
                        id=f'{scene}:{cert_key}', scenario=scene, key=cert_key,
                        issued_version=current_v, end_tick=end, tick_keys=tick_keys,
                        requested_tiers={tk: requested_tiers[tk] for tk in tick_keys},
                        original_pumps={tk: facts['ticks'][tk]['M0'] for tk in tick_keys},
                        original_flow_total=facts['original_flow_total'],
                        reviews=review_records,
                        original_unsupported_reviews=[r['id'] for r in review_records
                                                      if not r['original']['ok']],
                        fixed_facts=facts,
                        notice='本单仅用于离线训练评分；实挖、热账和停复工仍按原业务办理。')

        search_summary = dict(combinations=len(plans), feasible_combinations=len(feasible),
                              max_saving=max_saving,
                              plans=[dict(code=p['code'], pumps=p['pumps'],
                                          total_flow=p['trial']['total_flow'], saving=p['saving'],
                                          feasible=p['feasible'],
                                          failures=compact_trial(p['trial'])['failures'])
                                     for p in plans])
        if not winners:
            document.update(status=CERT_STATUS_NO_PLAN, score=0, selected=None,
                            selection_rule=None, scheme_comparison=[], search=search_summary,
                            note='本次无可计分的方案：给定档位下不存在能在固定作业经过中全程满足'
                                 '配流换热、能量上下限、整数墙厚结转与实挖承载要求、且有正节流量的泵组。')
            return document

        comparable_coverage = {plan['code']: [r['id'] for r in review_records
                                              if r['id'] in comparable_ids
                                              and r['schemes'][plan['code']]['ok']]
                              for plan in winners}
        all_coverage = {plan['code']: [r['id'] for r in review_records
                                       if r['schemes'][plan['code']]['ok']]
                        for plan in winners}
        selected = select_covering_scheme(winners, comparable_coverage, tick_keys)
        selected_review_results = {r['id']: r['schemes'][selected['code']] for r in review_records}
        covers = [rid for rid, verdict in selected_review_results.items() if verdict['ok']]
        losses = []
        for record in review_records:
            verdict = selected_review_results[record['id']]
            if not verdict['ok']:
                losses.append(dict(review=record['id'],
                                   original_supported=record['original']['ok'],
                                   failures=verdict['failures'], cuts=verdict['cuts'],
                                   walls=verdict['walls']))
        evidence = dict(total_flow=selected['trial']['total_flow'],
                        ticks=selected['trial']['ticks'], cuts=selected['trial']['cuts'],
                        failures=selected['trial']['failures'])
        document.update(
            status=CERT_STATUS_ISSUED, score=max_saving,
            selection_rule='先在签发读数下取全部可行且节流量最大的泵组；复核情景中凡原供流仍能'
                           '支撑原作业者用于覆盖比较，能覆盖更广情景者优先；覆盖互不包含时由实现'
                           '按拍序稳定取舍：优先把供流靠前（泵量向量自首拍起字典序最大），再按枚举序。',
            selected=dict(code=selected['code'], pumps=selected['pumps'],
                          flow_total=selected['trial']['total_flow'], saving=max_saving,
                          covers=covers, comparison_coverage=comparable_coverage[selected['code']],
                          all_coverage=all_coverage[selected['code']], losses=losses,
                          evidence=evidence),
            scheme_comparison=[dict(code=p['code'], pumps=p['pumps'], saving=p['saving'],
                                   feasible=p['feasible'],
                                   comparison_coverage=comparable_coverage[p['code']],
                                   all_coverage=all_coverage[p['code']]) for p in winners],
            search=search_summary,
            note=f'核定最大可证节流量 {max_saving}（区间逐孔实流之和相对原账的差额），'
                 f'签发泵组 {selected["code"]}；情景覆盖 {covers}。')
        return document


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
