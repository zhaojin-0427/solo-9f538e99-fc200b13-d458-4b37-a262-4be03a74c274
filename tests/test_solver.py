import itertools
import random
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from solver import find_min_weight_subset


def brute_force(bags, target, base_total, base_colorant, capacity):
    """逐一试遍所有组合（仅用于小规模对照）。"""
    best = None
    n = len(bags)
    for r in range(n + 1):
        for combo in itertools.combinations(range(n), r):
            w = sum(bags[i][1] for i in combo)
            c = sum(bags[i][2] for i in combo)
            if w > capacity:
                continue
            if 100 * (base_colorant + c) == target * (base_total + w):
                if best is None or w < best:
                    best = w
    return best


def test_matches_bruteforce_random():
    rng = random.Random(20261128)
    solved = 0
    for _ in range(300):
        n = rng.randint(0, 12)
        target = rng.choice([0, 5, 10, 12, 20, 50, 100])
        bags = []
        for i in range(n):
            w = rng.randint(1, 60)
            c = rng.randint(0, w)
            bags.append((f"b{i}", w, c))
        # 从随机子集反推桶况，保证该子集就是一个可行解（容量允许时）
        subset = [b for b in bags if rng.random() < 0.5]
        need = sum(100 * c - target * w for _, w, c in subset)
        sub_w = sum(w for _, w, _ in subset)
        base = None
        for w0 in range(0, 3001):
            if (target * w0 - need) % 100 != 0:
                continue
            c0 = (target * w0 - need) // 100
            if 0 <= c0 <= w0:
                base = (w0, c0)
                break
        if base is None:  # 该参数组合不存在合法桶况，跳过
            continue
        base_total, base_colorant = base
        capacity = max(0, sub_w + rng.randint(-30, 120))

        got = find_min_weight_subset(bags, target, base_total, base_colorant, capacity)
        want = brute_force(bags, target, base_total, base_colorant, capacity)
        if want is None:
            assert got is None
        else:
            solved += 1
            assert got is not None
            keys, added = got
            assert added == want
            chosen = {k: (w, c) for k, w, c in bags if k in keys}
            assert len(chosen) == len(keys)  # 不重复选袋
            sw = sum(w for w, _ in chosen.values())
            sc = sum(c for _, c in chosen.values())
            assert sw == added <= capacity
            assert 100 * (base_colorant + sc) == target * (base_total + sw)
    assert solved > 100  # 确保对照里有足够多的有解样本


def test_no_solution():
    # 需要 d = +100，但唯一的袋 d = -50
    bags = [("a", 100, 0)]  # d = 0 - 10*100 = -1000（目标 10%）
    assert find_min_weight_subset(bags, 10, 1000, 90, 500) is None  # need = 10000-9000=1000


def test_already_on_target_needs_nothing():
    got = find_min_weight_subset([("a", 100, 10)], 10, 1000, 100, 500)
    assert got == ([], 0)


def test_capacity_exceeded():
    # 唯一可行组合 600 克，超过剩余容量 500
    bags = [("z", 600, 110)]  # d = 11000 - 6000 = 5000（目标 10%）
    assert find_min_weight_subset(bags, 10, 1000, 50, 500) is None
    got = find_min_weight_subset(bags, 10, 1000, 50, 600)
    assert got == (["z"], 600)


def test_min_weight_preferred():
    # X+Y=300 克与 Z=600 克都能配平，必须选轻的
    bags = [("X", 100, 40), ("Y", 200, 40), ("Z", 600, 110)]
    keys, added = find_min_weight_subset(bags, 10, 1000, 50, 2000)
    assert added == 300
    assert sorted(keys) == ["X", "Y"]


def test_28_bags_performance():
    rng = random.Random(7)
    target = 12
    bags = []
    for i in range(28):
        w = rng.randint(50, 350)
        c = min(w, max(0, round(w * target / 100) + rng.randint(-5, 5)))
        bags.append((f"bag{i:02d}", w, c))
    assert sum(w for _, w, _ in bags) <= 10_000 or True  # 性能用例不受 10kg 约束
    t0 = time.perf_counter()
    find_min_weight_subset(bags, target, 2000, 240, 9000)
    elapsed = time.perf_counter() - t0
    assert elapsed < 5.0  # 实际应为几十毫秒量级
