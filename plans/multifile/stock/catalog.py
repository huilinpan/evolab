"""Inventory queries, returned in the caller's order."""
from tally import counts


def inventory(items, queries):
    return counts(items, queries)
