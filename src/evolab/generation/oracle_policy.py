"""Controller-only checks, including independent properties of the reference itself."""
from evolab.contracts import digest
from evolab.generation import function_oracles as refs
from evolab.generation import general_profiles as suite
from evolab.generation.function_spec import Example, check_inputs, check_value

PROPERTIES = {
    "runs-v1": "positive separated runs expand to the original sequence",
    "unique-strings-v1": "distinct values in order of first occurrence",
    "closed-intervals-v1": "ordered disjoint closed intervals with identical continuous coverage",
}


def consistent(name, values, answer):
    if name in suite.TASKS:
        return digest(answer) == digest(suite.TASKS[name][-1](values))
    if name == "runs-v1":
        if any(len(pair) != 2 or not 1 <= pair[1] <= len(values) for pair in answer):
            return False
        return (sum(n for _, n in answer) == len(values)
                and all(a[0] != b[0] for a, b in zip(answer, answer[1:]))
                and [v for v, n in answer for _ in range(n)] == values)
    if name == "unique-strings-v1":
        return answer == sorted(set(values), key=values.index)
    if name != "closed-intervals-v1":
        raise ValueError("unknown property")
    if (any(len(pair) != 2 or pair[0] > pair[1] for pair in answer)
            or any(a[1] >= b[0] for a, b in zip(answer, answer[1:]))):
        return False
    # Check endpoints and all open gaps without expanding huge numeric intervals.
    coords = sorted({p for pair in values + answer for p in pair})
    ranks = {p: 2*i for i, p in enumerate(coords)}

    def coverage(rows):
        return {k for pair in rows for k in range(ranks[min(pair)], ranks[max(pair)] + 1)}
    return coverage(values) == coverage(answer)


def transformations(name):
    if name == "runs-v1":
        base = [-2, -2, 1, -2]
        return base, base[::-1], lambda y: y[::-1]
    if name == "unique-strings-v1":
        base = ["A", "a", "", "A"]
        return base, base * 2, lambda y: y
    if name == "closed-intervals-v1":
        base = [[3, 5], [8, 9], [5, 2]]
        return base, [pair[::-1] for pair in base[::-1]], lambda y: y
    raise ValueError("unknown transformation")


def freeze(spec, suggestions=None):
    name = spec.reference
    policy = dict(version=1, reference=name, properties=[], layers=[], suggestions=[])
    if suggestions is not None and (not name or spec.example_origin != "user"
                                    or type(suggestions) is not list or not 1 <= len(suggestions) <= 16):
        raise ValueError("expected 1..16 proposed inputs and a registered reference")
    if spec.example_origin == "model":
        return [], [], policy
    public, _ = refs.cases(spec, public_only=True)
    layers = policy["layers"]
    layers.extend(["human"] * len(spec.examples))
    if not name:
        return public, [], policy
    layers.extend(["boundary"] * (len(public) - len(layers)))
    policy["properties"] = [PROPERTIES.get(name, "hand-labelled reversal pair")]
    key, = spec.args
    seen = {digest(row.inputs) for row in public}

    def add(inputs, layer):
        check_inputs(spec, inputs)
        fingerprint = digest(inputs)
        if fingerprint in seen and layer == "model_input":
            raise ValueError("duplicate proposed input")
        value = refs.expected(name, inputs[key])
        if fingerprint not in seen:
            public.append(Example(inputs=inputs, expected=value))
            layers.append(layer)
            seen.add(fingerprint)
        return value

    if name in suite.TASKS:
        base = suite.BASE[suite.kind(name)]
        observed = [add({key: row}, "metamorphic") for row in (base, base[::-1])]
        if digest(observed) != digest(list(suite.TASKS[name][3:5])):
            raise ValueError("oracle_conflict")
    else:
        base, changed, transform = transformations(name)
        original = add({key: base}, "metamorphic")
        actual = add({key: changed}, "metamorphic")
        if digest(transform(original)) != digest(actual):
            raise ValueError("oracle_conflict")
    for inputs in suggestions or []:
        add(inputs, "model_input")
        policy["suggestions"].append(inputs)
    _, sealed = refs.cases(spec, exclude=[r.inputs[key] for r in public])
    for row in public + sealed:
        check_value(spec.result, row.expected, spec.limits)
        if not consistent(name, row.inputs[key], row.expected):
            raise ValueError("oracle_conflict")
    return public, sealed, policy
