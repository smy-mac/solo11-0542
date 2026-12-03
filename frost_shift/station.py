from .validation import fields, integer, require, vector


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
