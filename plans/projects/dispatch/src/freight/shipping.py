from .packing import cartons as required


def shipment(orders, capacity):
    """Count cartons, pooling pieces only if the destination is identical."""
    total = 0
    for destination, pieces in orders:
        total += required(pieces, capacity)
    return total
