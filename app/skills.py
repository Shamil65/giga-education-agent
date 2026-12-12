"""Навыки агента — инструкции шагов в отдельных файлах skills/<навык>/SKILL.md (принцип GigaCowork из кейса:
каждый шаг описан как навык с понятной инструкцией, логику можно перенести на платформу без переписывания кода).

Код шага берёт текст из раздела «Инструкция для модели» (блок ```text) и добавляет данные запроса; всё, что модель
вернула, проверяет и исправляет код (раздел «Что проверяет и исправляет код» того же файла). Методист или эксперт
может уточнить инструкцию, не трогая Python.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

SKILLS = Path(__file__).resolve().parent.parent / "skills"
_BLOCK = re.compile(r"## Инструкция для модели\s*\n+```text\n(.*?)\n```", re.S)


@lru_cache(maxsize=None)
def skill_prompt(name: str) -> str:
    """Системная инструкция навыка. Нет файла или блока — понятная ошибка при запуске, а не молчаливый пустой промпт."""
    path = SKILLS / name / "SKILL.md"
    if not path.exists():
        raise FileNotFoundError(f"нет инструкции навыка: {path}")
    m = _BLOCK.search(path.read_text(encoding="utf-8"))
    if not m:
        raise ValueError(f"{path}: нет блока «## Инструкция для модели» с ```text")
    return m.group(1)


def list_skills() -> list[dict]:
    """Каталог навыков (для /api/skills и документации): имя, описание из заголовка файла."""
    out = []
    for p in sorted(SKILLS.glob("*/SKILL.md")):
        head = p.read_text(encoding="utf-8").split("---")
        meta = dict(re.findall(r"^(\w+):\s*(.+)$", head[1], re.M)) if len(head) > 2 else {}
        out.append({"name": meta.get("name", p.parent.name), "description": meta.get("description", "")})
    return out
