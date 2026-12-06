import json
import re
from fractions import Fraction


class Rejected(ValueError):
    code = 2

    def __init__(self, reason, diagnostics=None):
        super().__init__(reason)
        self.diagnostics = diagnostics


class Conflict(Rejected):
    code = 3


def require(ok, reason):
    if not ok:
        raise Rejected(reason)


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def load(path):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, f'重复字段 {key}')
            result[key] = value
        return result

    def invalid(value):
        raise Rejected(f'禁止非整数 JSON 数值 {value}')

    with open(path, encoding='utf-8') as stream:
        return json.load(stream, object_pairs_hook=pairs, parse_float=invalid, parse_constant=invalid)


def fields(value, required, optional=()):
    require(isinstance(value, dict), '要求 JSON 对象')
    required = set(required.split())
    require(required <= value.keys() <= required | set(optional),
            f'字段不符，必填 {sorted(required)}，可选 {sorted(optional)}')
    return value


def integer(value, low, high):
    require(type(value) is int and low <= value <= high, f'要求整数 [{low}, {high}]')
    return value


def name(value):
    require(isinstance(value, str) and 0 < len(value) <= 200 and value.strip() == value,
            '要求非空标识（最多200字符）')
    return value


def rational(value, high):
    require(type(value) is int or isinstance(value, str) and re.fullmatch(r'-?[0-9]+(?:/[0-9]+)?', value),
            '要求整数或有理数字符串')
    try:
        result = Fraction(value)
    except (ValueError, ZeroDivisionError) as error:
        raise Rejected('无效有理数') from error
    require(0 <= result <= high, f'有理数须在 [0, {high}]')
    return str(result)


def vector(value, keys, low, high):
    require(isinstance(value, dict) and value.keys() == set(keys), '逐孔字段必须完整且唯一')
    return {key: integer(value[key], low, high) for key in keys}


def seed_data(data):
    fields(data, 'mode rules holes distances layers p0 c beta smax Smax')
    require(data['mode'] in ('joint', 'station', 'curtain', 'excavation'), '未知工作台')
    integer(data['rules'], 1, 1)
    holes = data['holes']
    require(isinstance(holes, list) and 2 <= len(holes) <= 8, '需要 2 至 8 个孔')
    ids = []
    for hole in holes:
        fields(hole, 'id C K E Emax')
        ids.append(name(hole['id']))
        integer(hole['C'], 1, 1000)
        integer(hole['K'], 1, 1000)
        integer(hole['E'], 0, integer(hole['Emax'], 1, 1000000))
    require(len(ids) == len(set(ids)), '重复孔号')
    distances = data['distances']
    require(isinstance(distances, list) and len(distances) == len(ids)-1, '必须覆盖所有相邻边')
    for distance in distances:
        integer(distance, 1, 100)
    layers = data['layers']
    require(isinstance(layers, list) and 2 <= len(layers) <= 4, '需要 2 至 4 层')
    for layer in layers:
        fields(layer, 'H a X')
        integer(layer['H'], 1, 100)
        integer(layer['a'], 1, 1000)
        vector(layer['X'], ids, 0, 10000)
    integer(data['p0'], 0, 1000)
    integer(data['c'], 1, 1000)
    return dict(data, beta=rational(data['beta'], 1), smax=rational(data['smax'], 1000000),
                Smax=rational(data['Smax'], 1000000))
