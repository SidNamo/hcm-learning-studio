"""HCM 이 독립 오라클(파이썬 기준 구현)을 가진 능력 과제 목록.

교사가 준 테스트가 아니라 이 오라클이 능력 검증과 평가의 정답을 만든다.
사용자 정의 과제는 관리자가 승인한 사후조건(DSL)으로 추가한다(verify.CustomTask).
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Task:
    id: str
    family: str
    title: str
    desc: str
    params: str
    ret: str
    oracle: Callable
    gen: Callable

    @property
    def signature(self):
        return f"({self.params}) -> {self.ret}"


def _ints(lo=-20, hi=20, a=0, b=9):
    return lambda r: [r.randint(lo, hi) for _ in range(r.randint(a, b))]


def _word(r, a=0, b=9, alpha="abcdefghijklmnopqrstuvwxyz"):
    return "".join(r.choice(alpha) for _ in range(r.randint(a, b)))


def _fib(n):
    a, b = 0, 1
    for _ in range(n):
        a, b = b, a + b
    return a


def _collatz(n):
    c = 0
    while n != 1:
        n, c = (n // 2 if n % 2 == 0 else 3 * n + 1), c + 1
    return c


def _dedupe(xs):
    return list(dict.fromkeys(xs))


def _running(xs):
    out, s = [], 0
    for x in xs:
        s += x
        out.append(s)
    return out


def _caesar(s, k):
    return "".join(chr((ord(c) - 97 + k) % 26 + 97) for c in s)


_L = "xs: list[int]"
_T = [
    # 산술·수열
    ("gcd", "arithmetic", "최대공약수", "두 자연수(0 포함)의 최대공약수", "a: int, b: int", "int", math.gcd,
     lambda r: [r.randint(0, 400), r.randint(0, 400)]),
    ("lcm", "arithmetic", "최소공배수", "두 양의 정수의 최소공배수", "a: int, b: int", "int", math.lcm,
     lambda r: [r.randint(1, 120), r.randint(1, 120)]),
    ("factorial", "arithmetic", "팩토리얼", "0 이상 정수 n 의 n!", "n: int", "int", math.factorial, lambda r: [r.randint(0, 25)]),
    ("fibonacci", "arithmetic", "피보나치 수", "F(0)=0, F(1)=1 인 피보나치 수열의 n 번째 항", "n: int", "int", _fib, lambda r: [r.randint(0, 60)]),
    ("is_prime", "arithmetic", "소수 판정", "정수 n 이 소수이면 true", "n: int", "bool",
     lambda n: n > 1 and all(n % d for d in range(2, math.isqrt(n) + 1)), lambda r: [r.randint(-3, 900)]),
    ("digit_sum", "arithmetic", "자릿수 합", "0 이상 정수의 십진 자릿수 합", "n: int", "int",
     lambda n: sum(map(int, str(n))), lambda r: [r.randint(0, 10 ** r.randint(1, 9))]),
    ("power_mod", "arithmetic", "거듭제곱 나머지", "a^b 를 m 으로 나눈 나머지(b>=0, m>=1)", "a: int, b: int, m: int", "int",
     lambda a, b, m: pow(a, b, m), lambda r: [r.randint(0, 50), r.randint(0, 40), r.randint(1, 97)]),
    ("triangular", "arithmetic", "삼각수", "1 부터 n 까지의 합(n>=0)", "n: int", "int", lambda n: n * (n + 1) // 2, lambda r: [r.randint(0, 500)]),
    ("count_divisors", "arithmetic", "약수의 개수", "양의 정수 n 의 양의 약수 개수", "n: int", "int",
     lambda n: sum(n % d == 0 for d in range(1, n + 1)), lambda r: [r.randint(1, 300)]),
    ("collatz_steps", "arithmetic", "콜라츠 단계 수", "양의 정수 n 이 콜라츠 변환으로 1 이 될 때까지의 단계 수", "n: int", "int",
     _collatz, lambda r: [r.randint(1, 60)]),
    # 목록 알고리즘
    ("sum_list", "list", "목록 합", "정수 목록의 합(빈 목록은 0)", _L, "int", sum, lambda r: [_ints()(r)]),
    ("max_list", "list", "최댓값", "비어 있지 않은 정수 목록의 최댓값", _L, "int", max, lambda r: [_ints(a=1)(r)]),
    ("min_list", "list", "최솟값", "비어 있지 않은 정수 목록의 최솟값", _L, "int", min, lambda r: [_ints(a=1)(r)]),
    ("sort_asc", "list", "오름차순 정렬", "정수 목록을 오름차순으로 정렬(중복 유지)", _L, "list[int]", sorted, lambda r: [_ints(-9, 9)(r)]),
    ("sort_desc", "list", "내림차순 정렬", "정수 목록을 내림차순으로 정렬(중복 유지)", _L, "list[int]",
     lambda xs: sorted(xs, reverse=True), lambda r: [_ints(-9, 9)(r)]),
    ("reverse_list", "list", "목록 뒤집기", "정수 목록의 순서를 뒤집는다", _L, "list[int]", lambda xs: xs[::-1], lambda r: [_ints()(r)]),
    ("dedupe", "list", "중복 제거", "처음 나온 순서를 지키며 중복을 없앤다", _L, "list[int]", _dedupe, lambda r: [_ints(-4, 4)(r)]),
    ("count_occurrences", "list", "출현 횟수", "목록에서 값 v 가 나온 횟수", _L + ", v: int", "int",
     lambda xs, v: xs.count(v), lambda r: [_ints(-3, 3)(r), r.randint(-3, 3)]),
    ("second_largest", "list", "두 번째로 큰 값", "서로 다른 값이 둘 이상인 목록에서 두 번째로 큰 서로 다른 값", _L, "int",
     lambda xs: sorted(set(xs))[-2], lambda r: [(lambda a: a + [max(a) + r.randint(1, 5)])(_ints(a=1)(r))[:: r.choice((1, -1))]]),
    ("running_sum", "list", "누적 합", "앞에서부터의 누적 합 목록", _L, "list[int]", _running, lambda r: [_ints()(r)]),
    ("evens", "list", "짝수 거르기", "짝수만 순서대로 남긴다", _L, "list[int]", lambda xs: [x for x in xs if x % 2 == 0], lambda r: [_ints()(r)]),
    ("squares", "list", "원소 제곱", "각 원소를 제곱한다", _L, "list[int]", lambda xs: [x * x for x in xs], lambda r: [_ints()(r)]),
    ("is_sorted", "list", "정렬 여부", "오름차순(같은 값 허용)으로 정렬돼 있으면 true", _L, "bool",
     lambda xs: xs == sorted(xs), lambda r: [sorted(_ints(-5, 5)(r)) if r.random() < .5 else _ints(-5, 5)(r)]),
    ("merge_sorted", "list", "정렬 병합", "오름차순 목록 둘을 하나의 오름차순 목록으로 합친다", "a: list[int], b: list[int]", "list[int]",
     lambda a, b: sorted(a + b), lambda r: [sorted(_ints()(r)), sorted(_ints()(r))]),
    ("histogram", "list", "값별 개수", "값→개수 map", _L, "map[int, int]", lambda xs: dict(Counter(xs)), lambda r: [_ints(-3, 3)(r)]),
    # 문자열
    ("reverse_string", "string", "문자열 뒤집기", "문자열을 뒤집는다", "s: str", "str", lambda s: s[::-1], lambda r: [_word(r)]),
    ("is_palindrome", "string", "회문 판정", "앞뒤가 같은 문자열이면 true", "s: str", "bool", lambda s: s == s[::-1],
     lambda r: [(lambda w: w + w[::-1][r.randint(0, 1):] if r.random() < .5 else w)(_word(r, 0, 5, "abc"))]),
    ("count_vowels", "string", "모음 수", "소문자 영문 문자열의 모음(aeiou) 개수", "s: str", "int",
     lambda s: sum(c in "aeiou" for c in s), lambda r: [_word(r)]),
    ("caesar", "string", "카이사르 암호", "소문자 영문자를 k(0~25)칸 뒤로 민다", "s: str, k: int", "str", _caesar,
     lambda r: [_word(r), r.randint(0, 25)]),
    ("word_count", "string", "단어 수", "공백 한 칸으로 구분된 단어 수(빈 문자열은 0)", "s: str", "int",
     lambda s: len(s.split()), lambda r: [" ".join(_word(r, 1, 5) for _ in range(r.randint(0, 6)))]),
]
TASKS: dict[str, Task] = {t[0]: Task(*t) for t in _T}
FAMILIES = {"arithmetic": "정수 산술·수열", "list": "리스트 알고리즘", "string": "문자열 처리"}


def catalog():
    return [{"id": t.id, "family": t.family, "title": t.title, "description": t.desc, "signature": t.signature} for t in TASKS.values()]
