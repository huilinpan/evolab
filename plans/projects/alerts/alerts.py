"""Return active alerts in input order, once per source and incident."""
from policy import incident_key


def active_alerts(records):
    seen = set()
    labels = []
    for source, code, state in records:
        key = incident_key(source, code)
        if state == "open" and key not in seen:
            labels.append([source, code])
            seen.add(key)
    return labels
