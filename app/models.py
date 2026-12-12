"""Модель данных программы: запрос → граф знаний → модули → темы → часы → результаты обучения → оценочные средства.

Всё связано по ID, чтобы код мог проверить покрытие и перегенерировать точечно.
"""
from __future__ import annotations

from enum import Enum
from typing import ClassVar, Literal

from pydantic import BaseModel, Field, field_validator


class ProgramType(str, Enum):
    PK = "ПК"    # дополнительная профессиональная программа повышения квалификации (273-ФЗ, приказ № 266)
    ORP = "ОРП"  # дополнительная общеразвивающая программа (приказ № 629), без профстандартов


class HourRules(BaseModel):
    """Правила часов, вынутые из запроса. None — правило не задано, берётся значение по умолчанию шаблона."""
    total: int | None = Field(None, ge=1, le=2000, description="общий объём, ак. ч")
    practice_min_share: float | None = Field(None, ge=0, le=1, description="доля практики (ПР+ЛБ) не меньше")
    max_hours_per_day: int | None = Field(None, ge=1, le=12)
    lesson_hours: int | None = Field(None, ge=1, le=8, description="длительность одного занятия, ч")
    lessons_per_week: int | None = Field(None, ge=1, le=7)
    weeks: int | None = Field(None, ge=1, le=104)
    final_attestation_hours: int | None = Field(None, ge=0, le=40)
    internship: bool = False            # стажировка: ЛК = ПР = ЛБ = 0, всё — СРС
    split_online_offline: bool = False  # явно разделять очные и дистанционные часы


class ParsedRequest(BaseModel):
    """Результат разбора запроса методиста (шаг 2). _source — откуда значение: «из запроса» / «не указано» / «по умолчанию»."""
    program_type: ProgramType | None = None
    title: str | None = None
    hours: int | None = None
    audience: str | None = None
    entry_level: str | None = None
    form: str | None = None              # очная / очно-заочная / заочная, с ЭО и ДОТ
    duration: str | None = None
    final_attestation: str | None = None
    hour_rules: HourRules = HourRules()
    constraints: list[str] = []
    outputs: dict[str, str] = {}
    source: dict[str, str] = Field(default_factory=dict, alias="_source")

    model_config = {"populate_by_name": True}

    REQUIRED: ClassVar[tuple[str, ...]] = ("program_type", "hours", "audience", "entry_level", "form", "final_attestation")

    def missing(self) -> list[str]:
        """Обязательные поля, которых нет — по ним агент задаёт уточняющие вопросы (шаг 4)."""
        return [f for f in self.REQUIRED if getattr(self, f) in (None, "", [])]


# ---------------------------------------------------------------- граф знаний (шаг 5)

class GraphNode(BaseModel):
    id: str                       # «n1», «python.loops»
    label: str                    # «Циклы for и while»
    kind: Literal["concept", "skill", "tool"] = "concept"
    tf_codes: list[str] = []      # привязка к ТФ (только ПК), например «06.001 A/01.3»
    weight: float = Field(1.0, gt=0, description="относительная трудоёмкость")


class GraphEdge(BaseModel):
    src: str   # требует: src изучается ПОСЛЕ dst
    dst: str


class KnowledgeGraph(BaseModel):
    topic: str
    nodes: list[GraphNode]
    edges: list[GraphEdge] = []   # src «требует» dst
    confirmed: bool = False       # ✋ методист подтвердил


# ---------------------------------------------------------------- каркас (шаг 7)

class Hours(BaseModel):
    """Часы строки учебного плана. lecture/practice/lab — контактная работа, srs — самостоятельная, control — контроль."""
    lecture: int = Field(0, ge=0)
    practice: int = Field(0, ge=0)
    lab: int = Field(0, ge=0)
    srs: int = Field(0, ge=0)
    control: int = Field(0, ge=0)

    @property
    def total(self) -> int:
        return self.lecture + self.practice + self.lab + self.srs + self.control

    @property
    def contact(self) -> int:
        return self.lecture + self.practice + self.lab

    def __add__(self, other: "Hours") -> "Hours":
        return Hours(**{k: getattr(self, k) + getattr(other, k) for k in Hours.model_fields})


class LearningOutcome(BaseModel):
    id: str                                   # РО-1
    text: str
    kind: Literal["знание", "умение", "навык"] = "умение"
    tf_codes: list[str] = []


class Topic(BaseModel):
    id: str                                   # «1.2»
    title: str
    weight: float = Field(1.0, gt=0)
    hours: Hours = Hours()
    online_hours: int = Field(0, ge=0)        # из них с ДОТ (если надо разделять)
    outcomes: list[str] = []                  # ID результатов обучения
    graph_nodes: list[str] = []               # узлы графа, которые раскрывает тема
    control_form: str | None = None


class Module(BaseModel):
    id: str                                   # «1»
    title: str
    topics: list[Topic]

    @property
    def hours(self) -> Hours:
        h = Hours()
        for t in self.topics:
            h = h + t.hours
        return h


class AssessmentItem(BaseModel):
    id: str
    kind: Literal["тест", "задание", "вопрос к зачёту", "проект"]
    text: str
    outcomes: list[str]                       # какие РО проверяет
    answer: str | None = None
    criteria: list[str] = []


class Program(BaseModel):
    """Программа целиком. Реквизиты приказа, ФИО и подписи НЕ заполняются агентом (остаются полями для заполнения)."""
    request: ParsedRequest
    program_type: ProgramType
    title: str
    goal: str = ""
    graph: KnowledgeGraph | None = None
    outcomes: list[LearningOutcome] = []
    modules: list[Module] = []
    final_attestation: Hours = Hours()
    final_attestation_form: str = ""
    tasks: list[str] = []                     # задачи программы (раздел 1.2 / 1.3 ОРП)
    assessments: list[AssessmentItem] = []
    ps_refs: list[str] = []                   # «06.001 A/01.3» — только из базы
    norm_refs: list[str] = []                 # готовые строки цитирования из базы
    # реквизиты, которые агент обязан оставить пустыми
    order_number: str = ""
    order_date: str = ""
    teachers: list[str] = []
    signatures: list[str] = []

    @field_validator("order_number", "order_date")
    @classmethod
    def _must_be_empty(cls, v: str) -> str:
        if v:
            raise ValueError("реквизиты приказа агент не заполняет — это поле для методиста")
        return v

    @property
    def hours(self) -> Hours:
        h = Hours()
        for m in self.modules:
            h = h + m.hours
        return h + self.final_attestation
