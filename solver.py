"""折半枚举（meet-in-the-middle）求整袋组合。

目标：从若干袋预混釉粉中选出整袋子集，使
    sum(100*c_i - P*w_i) == P*W0 - 100*C0      （配比正好，整数精确）
且  sum(w_i) <= capacity                        （总重不超限）
并最小化 sum(w_i)                               （增重最少）

n 袋时两侧各枚举 2^(n/2) 个部分和，再按差值配对，
时间/空间均为 O(2^(n/2))：28 袋只需 2 x 2^14 = 32768 个部分和，
不逐一试遍 2^28 个组合，128 MiB 容器内轻松算完。
"""

from typing import List, Optional, Sequence, Tuple

Bag = Tuple[object, int, int]  # (标识, 标称总重 w, 色料重 c)


def find_min_weight_subset(
    bags: Sequence[Bag],
    target_percent: int,
    base_total: int,
    base_colorant: int,
    capacity: int,
) -> Optional[Tuple[list, int]]:
    """返回 (选中袋标识列表, 增重)；无解返回 None。"""
    if capacity < 0:
        return None

    # 每袋的“配比偏差贡献” d_i = 100*c_i - P*w_i（整数，可正可负）
    items = [(key, w, 100 * c - target_percent * w) for key, w, c in bags]
    n = len(items)
    half = n // 2
    left, right = items[:half], items[half:]
    need = target_percent * base_total - 100 * base_colorant

    def enumerate_side(side: Sequence[Tuple[object, int, int]]):
        """返回 dict: d 和 -> (最小重量, 掩码)。"""
        m = len(side)
        size = 1 << m
        dsum = [0] * size
        wsum = [0] * size
        for mask in range(1, size):  # 低位递推，避免逐位重算
            lsb = mask & -mask
            bit = lsb.bit_length() - 1
            prev = mask ^ lsb
            dsum[mask] = dsum[prev] + side[bit][2]
            wsum[mask] = wsum[prev] + side[bit][1]
        best = {}
        for mask in range(size):
            d, w = dsum[mask], wsum[mask]
            cur = best.get(d)
            if cur is None or w < cur[0]:
                best[d] = (w, mask)
        return best

    left_best = enumerate_side(left)
    right_best = enumerate_side(right)

    best_weight = None
    best_masks = None
    for d_l, (w_l, m_l) in left_best.items():
        hit = right_best.get(need - d_l)
        if hit is None:
            continue
        w = w_l + hit[0]
        if w <= capacity and (best_weight is None or w < best_weight):
            best_weight = w
            best_masks = (m_l, hit[1])

    if best_masks is None:
        return None

    m_l, m_r = best_masks
    chosen = [left[i][0] for i in range(half) if (m_l >> i) & 1]
    chosen += [right[i][0] for i in range(n - half) if (m_r >> i) & 1]
    return chosen, best_weight
