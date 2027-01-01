"""Frozen, bounded V3.3 reference tasks. No candidate implementations or prompts."""
from collections import Counter
from itertools import accumulate, combinations, groupby, pairwise
from math import prod
from os.path import commonprefix
from random import Random

from evolab.contracts import digest


def _brackets(text):
    depth = 0
    for char in text:
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return False
    return depth == 0


def _peak(values):
    totals = [0, *accumulate(values)]
    return max(b - a for i, a in enumerate(totals) for b in totals[i:])


# Each record has a group, result type, requirement, independently labelled
# example and its reversal, and a small trusted reference for unseen inputs.
TASKS = {
    "magnitude": ("aggregate", "int", "返回各整数绝对值之和。", 6, 6,
                  lambda x: sum(v if v >= 0 else -v for v in x)),
    "energy": ("aggregate", "int", "返回各整数平方之和。", 12, 12,
               lambda x: sum(prod((n, n)) for n in x)),
    "spread": ("aggregate", "int", "返回最大值减最小值，空列表返回零。", 4, 4,
               lambda x: sorted(x)[-1] - sorted(x)[0] if x else 0),
    "lower_median": ("aggregate", "int", "返回较小的中位数，空列表返回零。", 0, 0,
                     lambda x: sorted(x)[(len(x)-1)//2] if x else 0),
    "opposites": ("aggregate", "int", "统计下标严格递增且两数之和为零的下标对。", 2, 2,
                  lambda x: sum(a+b == 0 for a,b in combinations(x,2))),
    "peak_sum": ("aggregate", "int", "返回最大连续子数组之和，允许空子数组。", 2, 2, _peak),

    "running": ("sequence", "list[int]", "按原顺序返回所有非空前缀的和。", [2,0,2,2], [0,2,0,2],
                lambda x: list(accumulate(x))),
    "deltas": ("sequence", "list[int]", "按顺序返回每对相邻整数的后项减前项。", [-4,4,-2], [2,-4,4],
               lambda x: [b-a for a,b in pairwise(x)]),
    "rotate_left": ("sequence", "list[int]", "将首项移到末尾，空列表保持为空。", [-2,2,0,2], [2,-2,2,0],
                    lambda x: [x[(i+1)%len(x)] for i in range(len(x))]),
    "positive_indices": ("sequence", "list[int]", "从零开始按升序返回所有正数的下标。", [0,2], [1,3],
                         lambda x: [i for i in range(len(x)) if x[i] > 0]),
    "partition_sign": ("sequence", "list[int]", "将非负数移到负数之前，两组内均保持原顺序。", [2,2,0,-2], [0,2,2,-2],
                       lambda x: sorted(x,key=lambda n:n < 0)),
    "leaders": ("sequence", "list[int]", "按原顺序保留严格大于右侧所有数的元素，最后一个元素保留。", [2,0], [2],
                lambda x: [v for i,v in enumerate(x) if all(v > n for n in x[i+1:])]),

    "ascending": ("predicate", "bool", "判断序列是否非递减。", False, False,
                  lambda x: sorted(x) == x),
    "mirror": ("predicate", "bool", "判断整数序列是否为回文。", False, False,
               lambda x: all(a == b for a,b in zip(x,reversed(x)))),
    "neighbors": ("predicate", "bool", "判断是否存在相等的相邻元素。", False, False,
                  lambda x: any(len(list(g)) > 1 for _,g in groupby(x))),
    "triple_zero": ("predicate", "bool", "判断是否存在连续三项之和为零。", True, True,
                    lambda x: any(a+b+c == 0 for a,b,c in zip(x,x[1:],x[2:]))),
    "all_positive": ("predicate", "bool", "判断是否所有数都严格为正，空列表返回真。", False, False,
                     lambda x: min(x,default=1) > 0),
    "balanced_cut": ("predicate", "bool", "判断能否切成两个非空连续部分且两侧的和相等。", False, False,
                     lambda x: any(2*s == sum(x) for s in accumulate(x[:-1]))),

    "digit_sum": ("text", "int", "返回文本中所有 ASCII 数字的数值之和。", 2, 2,
                  lambda x: sum(ord(c)-48 for c in x if 48 <= ord(c) <= 57)),
    "word_count": ("text", "int", "按连续空白切分，返回非空词的数量。", 2, 2,
                   lambda x: sum(not k for k,_ in groupby(x,key=str.isspace))),
    "initials": ("text", "str", "按空白切分，按顺序拼接各词首字符。", "ab", "b2",
                 lambda x: "".join(next(g) for k,g in groupby(x,key=str.isspace) if not k)),
    "first_single": ("text", "str", "返回第一个只出现一次的字符，若没有则返回空串。", "a", "2",
                     lambda x: next((k for k,n in Counter(x).items() if n==1),"")),
    "compact": ("text", "str", "删除所有空白字符，保持其余字符顺序。", "aA2bb", "bb2Aa",
                lambda x: "".join(c for c in x if not c.isspace())),
    "brackets": ("text", "bool", "只考虑英文圆括号，判断嵌套是否正确闭合。", True, True, _brackets),

    "frequencies": ("words", "dict[str,int]", "返回各字符串的出现次数。",
                    {"ab":2,"a":1,"aa":1}, {"ab":2,"a":1,"aa":1}, lambda x: dict(Counter(x))),
    "longest": ("words", "str", "返回第一个最长的字符串，空列表返回空串。", "ab", "aa",
                lambda x: max(x,key=len,default="")),
    "common": ("words", "str", "返回所有字符串的最长公共前缀，空列表返回空串。", "a", "a",
               commonprefix),
    "by_size": ("words", "dict[str,list[str]]", "按字符数的十进制字符串分组，同组保留输入次序。",
                {"2":["ab","ab","aa"],"1":["a"]}, {"2":["aa","ab","ab"],"1":["a"]},
                lambda x: {str(n):list(g) for n,g in groupby(sorted(x,key=len),key=len)}),
    "short_first": ("words", "list[str]", "按长度升序稳定排序。", ["a","ab","ab","aa"], ["a","aa","ab","ab"],
                    lambda x: [v for n in sorted(set(map(len,x))) for v in x if len(v)==n]),
    "palindromes": ("words", "list[str]", "保留所有回文字符串，空串也是回文，保持原序。", ["a","aa"], ["aa","a"],
                    lambda x: [v for v in x if list(v)==list(reversed(v))]),
}

BASE = {"list[int]":[2,-2,2,0], "str":" aA2 bb ", "list[str]":["ab","a","ab","aa"]}
BOUNDARIES = {
    "list[int]": [[],[0],[-99],[99,99],[0,0,0],[1,-1,0],[1,2,3],[-5,-1,-3],[2,1,2],[1]*32],
    "str": [""," ","0","()","())(",")(","((a))","a\tb\n3","é中🙂","a"*32,"２3A"],
    "list[str]": [[],[""],["","A","a",""],["中","中国","中"],["aba","aa","b"],["a"*12]*32],
}
CONSTRAINTS = {
    "list[int]":"最多 32 个整数，取值从 -99 至 99。",
    "str":"最多 32 个 Unicode 字符，区分大小写。",
    "list[str]":"最多 32 项，每项至多 12 个字符，区分大小写。",
}


def kind(name):
    return {"text":"str","words":"list[str]"}.get(TASKS[name][0],"list[int]")


def profile(name):
    _, result, text, *_ = TASKS[name]
    arg = kind(name)
    return arg, result, text, [CONSTRAINTS[arg]]


def valid(name, data):
    if len(data) > 32:
        return False
    if kind(name) == "list[int]":
        return all(-99 <= i <= 99 for i in data)
    return kind(name) != "list[str]" or all(len(w) <= 12 for w in data)


def samples(name):
    rng = Random(int(digest(["general-v1", name]),16))
    for _ in range(512):
        n = rng.randint(2,32)
        if kind(name) == "list[int]":
            width = rng.choice([2,9,99])
            yield [rng.randint(-width,width) for _ in range(n)]
        elif kind(name) == "str":
            yield "".join(rng.choices("abZ9 2()\t\n中🙂()03",k=n))
        else:
            prefix = rng.choice(["","","中","a"])
            yield [prefix+rng.choice(["","Z","a","a","aba","b ","🙂","中","é","aA"]) for _ in range(n)]
