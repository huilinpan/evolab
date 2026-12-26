"""Strict JSON for new evidence files. Never collapse conflicting fields."""
import json
import os


def _unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON field")
        obj[key] = value
    return obj


def _invalid_number(_):
    raise ValueError("non-finite JSON number")


def decode_json(data: bytes):
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique, parse_constant=_invalid_number)


def read_json(path):
    return decode_json(path.read_bytes())


def write_once(path, value):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode()+b"\n"
    with path.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
