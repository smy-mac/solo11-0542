from math import isqrt


def heat(hole, old, cooling, ground, exposure):
    loss = ground + exposure
    raw = old + cooling - loss
    new = min(hole['Emax'], max(0, raw))
    spill = max(0, raw-hole['Emax'])
    deficit = max(0, -raw)
    if old + cooling + deficit != new + loss + spill:
        raise ArithmeticError('逐孔热量不守恒')
    return dict(old=old, Q=cooling, G=ground, X=exposure, W=loss, E=new,
                spill=spill, deficit=deficit, r=isqrt(new//hole['K']))


def edge(left, right, distance):
    overlap = left + right - distance
    thickness, position = 0, None
    if overlap > 0:
        best = max(((min(isqrt(left**2-x**2), isqrt(right**2-(distance-x)**2)), -x)
                    for x in range(max(0, distance-right), min(distance, left)+1)), default=None)
        if best is not None:
            thickness, position = best[0]*2, -best[1]
    status = ('continuous' if thickness else 'grid_zero' if overlap > 0 else
              'contact' if overlap == 0 else 'separated')
    return dict(left=left, right=right, d=distance, overlap=overlap, T=thickness,
                x=position, status=status)


def wall(keys, distances, ledger):
    return {str(i): dict(edge(ledger[left]['r'], ledger[right]['r'], d), holes=[left, right])
            for i, (left, right, d) in enumerate(zip(keys, keys[1:], distances), 1)}


def bottleneck(edges):
    width = min(item['T'] for item in edges.values())
    return dict(B=width, bottlenecks=[key for key, item in edges.items() if item['T'] == width],
                continuous=width > 0)
