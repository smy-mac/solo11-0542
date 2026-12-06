from . import curtain, excavation
from .validation import Rejected, fields, integer, name, require, vector


# 教学账簿的配流搜索预算：孔数（2-8）与拍数（至多 4）都很小，搜索保持确定且有界。
SEARCH_LIMIT = 50000


def temperature(value):
    fields(value, 'supply return')
    supply = integer(value['supply'], -30, 30)
    returned = integer(value['return'], -30, 30)
    require(supply <= returned, '供温不能高于回温')
    return value


def exchange(flow, reading):
    return dict(Q=4 * flow * (reading['return'] - reading['supply']) if reading else 0,
                missing=flow > 0 and reading is None, reading=reading)


def distribute(holes, blocked, phase, pump, demands, readings):
    keys = [hole['id'] for hole in holes]
    pump = integer(pump, 0, 1000)
    vector(demands, keys, 0, 1000)
    require(isinstance(readings, dict) and readings.keys() <= set(keys), '未知回路测温')
    for value in readings.values():
        temperature(value)
    require(phase != 'thaw' or pump == 0 and not any(demands.values()), '解冻时泵和请求必须为零')
    remaining = pump
    for hole in holes:
        key = hole['id']
        capacity = hole['C'] if key not in blocked else 0
        flow = min(demands[key], capacity, remaining)
        remaining -= flow
        yield key, dict(M=pump, D=demands[key], C=hole['C'], effective_C=capacity,
                        m=flow, shortage=demands[key]-flow, remaining=remaining,
                        block_generation=blocked.get(key))


def _check_inputs(config, current_tick, layer, data):
    holes = config['holes']
    keys = [hole['id'] for hole in holes]
    fields(data, 'ticks floors')
    ticks = data['ticks']
    require(isinstance(ticks, list) and 1 <= len(ticks) <= 4, '待办拍须为一至四个连续拍')
    plan = []
    for index, item in enumerate(ticks):
        fields(item, 'M D G temperatures')
        tick_no = current_tick + index + 1
        integer(item['M'], 0, 1000)
        demands = vector(item['D'], keys, 0, 1000)
        ground = vector(item['G'], keys, 0, 10000)
        readings = item.get('temperatures')
        require(isinstance(readings, dict) and readings.keys() == set(keys), '逐孔供回温必须完整')
        plan.append(dict(tick=tick_no, M=item['M'], D=demands, G=ground,
                         temperatures={key: temperature(dict(readings[key])) for key in keys}))
    floors_in = data['floors']
    require(isinstance(floors_in, list) and floors_in, '至少一条保底约定')
    floors = {}
    for item in floors_in:
        fields(item, 'loop deadline amount')
        key = name(item['loop'])
        require(key in keys and key not in floors, '保底回路无效或重复')
        deadline = integer(item['deadline'], current_tick+1, current_tick+len(plan))
        amount = integer(item['amount'], 1, 4000)
        floors[key] = dict(loop=key, deadline=deadline, amount=amount, delivered=0, owed=amount)
    # 整段暴露热固定在当前层位：约定期间层位不变。
    exposure = excavation.exposure(config, keys, layer)
    return plan, floors, exposure


def _capacities(holes, blocked):
    return {hole['id']: (0 if hole['id'] in blocked else hole['C']) for hole in holes}


def _simulate_tick(config, keys, distances, energies, exposure, layer, item, flows):
    ledger = {}
    for hole in config['holes']:
        key = hole['id']
        reading = item['temperatures'].get(key)
        cooling = exchange(flows[key], reading)['Q']
        ledger[key] = curtain.heat(hole, energies[key], cooling, item['G'][key], exposure[key])
    edges = curtain.wall(keys, distances, ledger)
    wall = curtain.bottleneck(edges)
    load = excavation.loading(config, wall['B'], layer)
    return ledger, wall, load


def _reservation_split(keys, flows, owed_before):
    reserved, extra = {}, {}
    owed = dict(owed_before)
    for key in keys:
        reserved[key] = min(flows[key], owed.get(key, 0))
        owed[key] = owed.get(key, 0) - reserved[key]
        extra[key] = flows[key] - reserved[key]
    return reserved, extra


def _greedy_schedule(config, blocked, layer, plan, floors, energies):
    """按截止拍最早优先（截止相同按孔序）留量，余量回到固定孔序。"""
    keys = [hole['id'] for hole in config['holes']]
    caps = _capacities(config['holes'], blocked)
    owed = {key: floors[key]['amount'] for key in floors}
    current = dict(energies)
    schedule = []
    for item in plan:
        remaining = item['M']
        flows = {key: 0 for key in keys}
        ranked = sorted((floors[key]['deadline'], keys.index(key), key) for key in floors
                        if owed[key] > 0 and item['tick'] <= floors[key]['deadline'])
        for _, _, key in ranked:
            take = min(item['D'][key], caps[key], remaining, owed[key])
            flows[key] += take
            remaining -= take
        # 保底之外的泵量不预占：留作逐拍临时请求能力，余量留在站端。
        ledger, wall, load = _simulate_tick(config, keys, config['distances'], current,
                                            excavation.exposure(config, keys, layer), layer, item, flows)
        reserved, extra = _reservation_split(keys, flows, owed)
        for key in floors:
            if item['tick'] <= floors[key]['deadline']:
                owed[key] -= reserved[key]
        if not load['safe'] or any(owed[key] > 0 and floors[key]['deadline'] == item['tick']
                                   for key in floors):
            return None
        current = {key: ledger[key]['E'] for key in keys}
        schedule.append(dict(flows=flows, reserved=reserved, extra=extra,
                             wall=wall['B'], safe=load['safe'], energies=dict(current)))
    if any(owed.values()):
        return None
    return schedule


def build_dispatch(config, blocked, current_tick, layer, energies, data):
    """校验报送并搜索可签单的逐拍留量；找不到整段可行配法即拒绝签单。"""
    plan, floors, exposure = _check_inputs(config, current_tick, layer, data)
    keys = [hole['id'] for hole in config['holes']]
    schedule = _greedy_schedule(config, blocked, layer, plan, floors, energies)
    if schedule is None:
        schedule = _search_schedule(config, blocked, layer, plan, floors, energies, exposure)
        if schedule is None:
            raise Rejected('没有能同时兑现保底并守住当前层的整段配流')
    ticks = []
    for item, row in zip(plan, schedule):
        ticks.append(dict(tick=item['tick'], M=item['M'], D=item['D'], G=item['G'],
                          temperatures=item['temperatures'], flows=row['flows'],
                          reserved=row['reserved'], extra=row['extra'],
                          wall=row['wall'], safe=row['safe'], actual=None))
    return dict(signed_tick=current_tick, layer=layer, first=plan[0]['tick'], last=plan[-1]['tick'],
                status='active', floors=floors, ticks=ticks)


def _search_schedule(config, blocked, layer, plan, floors, energies, exposure):
    """保底搜索兜底：每拍只枚举角点配量（某路欠量先满或请求/能力先满），泵余量可留空。"""
    keys = [hole['id'] for hole in config['holes']]
    caps = _capacities(config['holes'], blocked)
    seen = set()
    budget = SEARCH_LIMIT

    def candidates(item, owed):
        # 逐拍留量只锁保底所需：每路在 0、欠量角点、能力/请求角点之间取值，
        # 不强制耗尽泵量，未占用部分留给临时请求。
        points = sorted({0} | {
            min(item['D'][key], caps[key], owed.get(key, 0)) for key in keys if owed.get(key, 0) > 0
        } | {min(item['D'][key], caps[key]) for key in keys})

        def extend(prefix, used, pos):
            if pos == len(keys):
                yield tuple(prefix)
                return
            bound = min(item['D'][keys[pos]], caps[keys[pos]], item['M']-used)
            for value in points:
                if value <= bound:
                    yield from extend(prefix+[value], used+value, pos+1)
        return list(extend([], 0, 0))

    def dfs(index, current, owed):
        nonlocal budget
        if budget <= 0:
            return None
        budget -= 1
        if index == len(plan):
            return [] if not any(owed.values()) else None
        item = plan[index]
        # 记忆化只在同一拍内剪枝：带上拍索引，避免把后续拍的可行分支误判为已探索。
        state = (index, tuple(current[key] for key in keys), tuple(sorted(owed.items())))
        if state in seen:
            return None
        seen.add(state)
        for combo in candidates(item, owed):
            flows = dict(zip(keys, combo))
            ledger, wall, load = _simulate_tick(config, keys, config['distances'], current,
                                                exposure, layer, item, flows)
            if not load['safe']:
                continue
            reserved, extra = _reservation_split(keys, flows, owed)
            next_owed = dict(owed)
            for key in floors:
                if item['tick'] <= floors[key]['deadline']:
                    next_owed[key] -= reserved[key]
            if any(next_owed[key] > 0 and floors[key]['deadline'] == item['tick'] for key in floors):
                continue
            tail = dfs(index+1, {key: ledger[key]['E'] for key in keys}, next_owed)
            if tail is not None:
                return [dict(flows=flows, reserved=reserved, extra=extra, wall=wall['B'],
                             safe=True, energies={key: ledger[key]['E'] for key in keys})] + tail
        return None

    return dfs(0, dict(energies), {key: floors[key]['amount'] for key in floors})


def reserve_flows(keys, caps, pump, demands, reserved):
    """实拍逐拍留量：先按签单留量锁泵，临时请求只能使用该拍尚未占用的泵量。"""
    locked = {key: min(reserved.get(key, 0), demands[key], caps[key], pump) for key in keys}
    remaining = pump - sum(locked.values())
    flows = dict(locked)
    for key in keys:
        take = min(demands[key]-flows[key], caps[key]-flows[key], remaining)
        flows[key] += take
        remaining -= take
    return flows, locked


def prove_remainder(config, agreement, start_index, blocked, energies, layer):
    """从实际拍后状态复核尚未发生各拍：留量必须仍可逐拍交付且每拍守住当前层。"""
    keys = [hole['id'] for hole in config['holes']]
    caps = _capacities(config['holes'], blocked)
    owed = {key: agreement['floors'][key]['owed'] for key in agreement['floors']}
    current = dict(energies)
    exposure = excavation.exposure(config, keys, layer)
    for item in agreement['ticks'][start_index+1:]:
        flows, locked = reserve_flows(keys, caps, item['M'], item['D'], item['reserved'])
        ledger, wall, load = _simulate_tick(config, keys, config['distances'], current,
                                            exposure, layer, item, flows)
        for key in agreement['floors']:
            if item['tick'] <= agreement['floors'][key]['deadline']:
                owed[key] -= min(locked[key], owed[key])
        if not load['safe']:
            raise Rejected('实际报送后剩余约定无法守住当前层')
        if any(owed[key] > 0 and agreement['floors'][key]['deadline'] == item['tick']
               for key in agreement['floors']):
            overdue = next(key for key in agreement['floors']
                           if owed[key] > 0 and agreement['floors'][key]['deadline'] == item['tick'])
            raise Rejected(f"回路 {overdue} 的保底在到期拍无法结清")
        current = {key: ledger[key]['E'] for key in keys}
    for key, row in agreement['floors'].items():
        if owed[key] > 0:
            raise Rejected(f"回路 {key} 剩余保底 {owed[key]} kg 无法在截止拍前补足")
