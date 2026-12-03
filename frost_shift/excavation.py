from fractions import Fraction


def exposure(config, keys, layer):
    return {key: sum(item['X'][key] for item in config['layers'][:layer]) for key in keys}


def loading(config, width, layer):
    layers = config['layers'][:layer]
    demand = config['p0'] + sum(item['a'] for item in layers)
    capacity = config['c'] * width
    return dict(layer=layer, depth=sum(item['H'] for item in layers), P=demand, A=capacity,
                margin=capacity-demand, safe=layer == 0 or width > 0 and capacity >= demand)


def settlement(config, phase, ledger, cumulative):
    lost = sum(max(0, item['old']-item['E']) for item in ledger.values()) if phase == 'thaw' else 0
    increment = Fraction(config['beta']) * lost
    total = Fraction(cumulative) + increment
    return dict(lost=lost, s=str(increment), S=str(total),
                increment_ok=increment <= Fraction(config['smax']),
                cumulative_ok=total <= Fraction(config['Smax']))
