from inventory_counts import count_orders


def render_report():
    orders = [i % 300 for i in range(4096)]
    queries = list(range(320)) + [0, 0]
    return sum(count_orders(orders, queries))
