"""Handwritten public starting functions. Draft only. No candidate execution."""


def interval_totals(values, ranges):
    return [sum(values[start:end]) for start, end in ranges]


def sparse_pairs(keys, distances):
    result = []
    for d in distances:
        count = 0
        for i, a in enumerate(keys):
            for j in range(i + 1, len(keys)):
                if abs(a - keys[j]) == d:
                    count += 1
        result.append(count)
    return result


def prefix_hits(words, prefixes):
    return [sum(1 for word in words if word.startswith(p)) for p in prefixes]


def hop_counts(edges, targets):
    result = []
    for target in targets:
        queue = [(0, 0)]
        seen = {0}
        distance = -1
        for node, hops in queue:
            if node == target:
                distance = hops
                break
            for src, dst in edges:
                if src == node and dst not in seen:
                    seen.add(dst)
                    queue.append((dst, hops + 1))
        result.append(distance)
    return result


def coin_counts(coins, totals):
    result = []
    for t in totals:
        costs = [0] + [t + 1] * t
        for amount in range(1, t + 1):
            for coin in coins:
                if coin <= amount:
                    costs[amount] = min(costs[amount], costs[amount - coin] + 1)
        result.append(costs[t] if costs[t] <= t else -1)
    return result


def lower_bounds(sorted_values, targets):
    result = []
    for target in targets:
        left, right = 0, len(sorted_values)
        while left < right:
            mid = (left + right) // 2
            if sorted_values[mid] < target:
                left = mid + 1
            else:
                right = mid
        result.append(left)
    return result
