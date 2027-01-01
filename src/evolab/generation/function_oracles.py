"""Controller-owned behavior profiles. No candidate, model, or worker dependencies."""
from itertools import groupby
from random import Random

from evolab.contracts import digest
from evolab.generation import general_profiles as suite
from evolab.generation.function_spec import Example, check_inputs, check_value

# Tiny cross-checks supplement any user-labelled rows. None is a source template.
PUBLIC = {
    "runs-v1": [[], [-1], [2,2,2], [-3,-3,0,-3,2,2], [0,1,0,1], [2**62]*2],
    "unique-strings-v1": [[], [""], ["a","A","a"," A","a "], ["沪","🙂","沪"], ["é","é","é"]],
    "closed-intervals-v1": [[], [[3,3]], [[5,2],[1,2]], [[2,4],[5,6]],
                            [[-3,-1],[-5,-3],[9,9],[1,3],[3,4]], [[1,9],[2,4],[9,1]]],
}
SEEDS = {"runs-v1": 91381, "unique-strings-v1": 78151, "closed-intervals-v1": 46349}


def expected(reference, values):
    if reference in suite.TASKS:
        return suite.TASKS[reference][-1](values)
    if reference == "runs-v1":
        return [[v, len(list(group))] for v, group in groupby(values)]
    if reference == "unique-strings-v1":
        return [s for i,s in enumerate(values) if s not in values[:i]]
    if reference == "closed-intervals-v1":
        # Sweep start points before end points at the same coordinate.
        endpoints = [(point, side) for pair in values for side, point in enumerate(sorted(pair))]
        answer, depth = [], 0
        for point, side in sorted(endpoints):
            if depth == 0:
                start = point
            depth += 1 if side == 0 else -1
            if depth == 0:
                answer.append([start,point])
        return answer
    raise ValueError("unregistered reference")


def _samples(reference):
    if reference in suite.TASKS:
        yield from suite.samples(reference)
        return
    rng = Random(SEEDS[reference])
    for _ in range(512):
        size = rng.randint(3, 64)
        if reference == "runs-v1":
            yield [v for _ in range(size) for v in [rng.randrange(-8,9)] * rng.randint(1,4)]
        elif reference == "unique-strings-v1":
            yield [rng.choice([""," Ω","é","é","A","a","a ","中","📖",str(rng.randint(0,99))])
                   for _ in range(size)]
        else:
            rows = []
            for _ in range(size):
                a = rng.randrange(-120, 121)
                rows.append([a,a+rng.randrange(-8,9)])
            yield rows


def cases(spec, *, public_only=False, exclude=()):
    public = list(spec.examples)
    if not spec.reference or spec.example_origin != "user":
        return public, []
    name, = spec.args
    seen = set()
    for case in public:
        values = case.inputs[name]
        if digest(expected(spec.reference, values)) != digest(case.expected):
            raise ValueError("invalid_spec · 示例期望与注册判据冲突。")
        seen.add(digest(values))

    def add(rows, values):
        key = digest(values)
        if key in seen:
            return
        seen.add(key)
        item = Example(inputs={name:values}, expected=expected(spec.reference, values))
        check_inputs(spec, item.inputs)
        check_value(spec.result, item.expected, spec.limits)
        rows.append(item)

    boundaries = (suite.BOUNDARIES[suite.kind(spec.reference)]
                  if spec.reference in suite.TASKS else PUBLIC[spec.reference])
    for values in boundaries:
        add(public, values)
    if public_only:
        return public, []
    seen.update(digest(values) for values in exclude)
    private = []
    for values in _samples(spec.reference):
        add(private, values)
        if len(private) == 128:
            return public, private
    raise ValueError("insufficient independent cases")
