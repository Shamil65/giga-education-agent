"""Граф знаний (шаг 5): узлы — понятия/навыки, рёбра «A требует B» (B изучается раньше A).

Модель предлагает граф → код проверяет (неизвестные узлы, петли, циклы, изолированные узлы)
→ строит порядок изучения (топологическая сортировка) и уровни → методист подтверждает.
"""
from __future__ import annotations

from collections import defaultdict

from .hours import Issue
from .models import KnowledgeGraph, Program


def check_graph(g: KnowledgeGraph) -> list[Issue]:
    issues: list[Issue] = []
    ids = [n.id for n in g.nodes]
    known = set(ids)
    for d in {i for i in ids if ids.count(i) > 1}:
        issues.append(Issue("ошибка", "graph.duplicate", "узел объявлен дважды", d))
    for e in g.edges:
        for end in (e.src, e.dst):
            if end not in known:
                issues.append(Issue("ошибка", "graph.unknown_node", f"ребро {e.src} → {e.dst} ссылается на неизвестный узел", end))
        if e.src == e.dst:
            issues.append(Issue("ошибка", "graph.self_loop", "узел требует сам себя", e.src))
    cyc = find_cycle(g)
    if cyc:
        issues.append(Issue("ошибка", "graph.cycle", "циклическая зависимость: " + " → ".join(cyc)))
    linked = {e.src for e in g.edges} | {e.dst for e in g.edges}
    if len(g.nodes) > 1:
        for n in g.nodes:
            if n.id not in linked:
                issues.append(Issue("предупреждение", "graph.isolated", "узел не связан с остальными", n.id))
    return issues


def _deps(g: KnowledgeGraph) -> dict[str, list[str]]:
    deps: dict[str, list[str]] = defaultdict(list)
    for e in g.edges:
        deps[e.src].append(e.dst)
    return deps


def find_cycle(g: KnowledgeGraph) -> list[str] | None:
    deps = _deps(g)
    color: dict[str, int] = {}
    stack: list[str] = []

    def dfs(u: str) -> list[str] | None:
        color[u] = 1
        stack.append(u)
        for v in deps.get(u, []):
            if color.get(v) == 1:
                return stack[stack.index(v):] + [v]
            if color.get(v) is None:
                r = dfs(v)
                if r:
                    return r
        stack.pop()
        color[u] = 2
        return None

    for n in g.nodes:
        if color.get(n.id) is None:
            r = dfs(n.id)
            if r:
                return r
    return None


def topo_order(g: KnowledgeGraph) -> list[str]:
    """Порядок изучения: сначала то, что требуется. При равенстве — порядок, в котором узлы предложены."""
    if find_cycle(g):
        raise ValueError("в графе есть цикл — порядок изучения не определён")
    pos = {n.id: i for i, n in enumerate(g.nodes)}
    need = {n.id: set() for n in g.nodes}
    for e in g.edges:
        if e.src in need and e.dst in need:
            need[e.src].add(e.dst)
    order: list[str] = []
    done: set[str] = set()
    while len(order) < len(need):
        ready = sorted((u for u in need if u not in done and need[u] <= done), key=pos.get)
        u = ready[0]
        order.append(u)
        done.add(u)
    return order


def levels(g: KnowledgeGraph) -> dict[str, int]:
    """Уровень узла = длина самой длинной цепочки требований до него (0 — можно начинать сразу)."""
    deps = _deps(g)
    lvl: dict[str, int] = {}
    for u in topo_order(g):
        lvl[u] = 1 + max((lvl[v] for v in deps.get(u, []) if v in lvl), default=-1)
    return lvl


def order_violations(program: Program) -> list[Issue]:
    """Тема, раскрывающая узел A, не должна идти раньше темы, раскрывающей узел B, если A требует B."""
    g = program.graph
    if not g:
        return []
    first: dict[str, int] = {}
    idx = 0
    titles: dict[int, str] = {}
    for m in program.modules:
        for t in m.topics:
            titles[idx] = t.id
            for node in t.graph_nodes:
                first.setdefault(node, idx)
            idx += 1
    issues = []
    for e in g.edges:
        if e.src in first and e.dst in first and first[e.src] < first[e.dst]:
            issues.append(Issue("ошибка", "graph.order",
                                f"тема {titles[first[e.src]]} ({e.src}) идёт раньше темы {titles[first[e.dst]]} ({e.dst}), которую требует"))
    covered = set(first)
    for n in g.nodes:
        if n.id not in covered:
            issues.append(Issue("предупреждение", "graph.uncovered", "узел графа не раскрыт ни в одной теме", n.id))
    return issues


def to_mermaid(g: KnowledgeGraph) -> str:
    """Граф для показа методисту (Mermaid). Стрелка идёт от того, что изучается раньше."""
    lines = ["graph LR"]
    for n in g.nodes:
        label = n.label.replace('"', "'")
        lines.append(f'  {n.id}["{label}"]')
    for e in g.edges:
        lines.append(f"  {e.dst} --> {e.src}")
    return "\n".join(lines)
