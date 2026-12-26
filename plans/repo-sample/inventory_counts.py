"""Count orders for requested items. Deliberately simple reference path."""


def count_orders(items: list[int], queries: list[int]) -> list[int]:
    return [sum(item == target for item in items) for target in queries]


def append_log(items, path):
    with open(path, "a") as stream:
        stream.write(str(len(items)))
