"""Validate a methodologist's changes without spending model tokens."""
from copy import deepcopy
from dataclasses import asdict

from .models import Program
from . import hours as H


def revise(res: dict, edits: dict) -> dict:
    candidate = deepcopy(res)
    p = candidate['program']
    if set(edits) - {'goal', 'outcomes', 'topics', 'renames'}:
        raise ValueError('Неизвестные поля правки каркаса')
    if 'goal' in edits:
        goal = str(edits['goal']).strip()
        if not goal or len(goal) > 3000:
            raise ValueError('Цель должна содержать от 1 до 3000 символов')
        p['goal'] = goal
    outcomes = {o['id']: o for o in p['outcomes']}
    for oid, value in edits.get('outcomes', {}).items():
        if oid not in outcomes or not str(value).strip():
            raise ValueError('Укажите существующий РО и непустую формулировку')
        outcomes[oid]['text'] = str(value).strip()[:3000]
    topics = {t['id']: t for m in p['modules'] for t in m['topics']}
    named = {m['id']: m for m in p['modules']} | topics
    for key, value in edits.get('renames', {}).items():
        if key not in named or not str(value).strip():
            raise ValueError('Неизвестная тема/модуль или пустое название')
        named[key]['title'] = str(value).strip()[:200]
    for tid, values in edits.get('topics', {}).items():
        if tid not in topics or set(values) - {'hours', 'online_hours', 'outcomes'}:
            raise ValueError('Неизвестная тема или поле учебного плана')
        if 'hours' in values:
            hours = values['hours']
            if set(hours) != {'lecture', 'practice', 'lab', 'srs', 'control'}:
                raise ValueError('Укажите все пять видов часов')
            if any(type(v) is not int or v < 0 for v in hours.values()):
                raise ValueError('Часы должны быть целыми неотрицательными числами; дробные часы пока не поддерживаются')
        topics[tid].update(values)
    program = Program.model_validate(p)
    rules = program.request.hour_rules
    cap = rules.lesson_hours or rules.max_hours_per_day or candidate['profile']['max_per_day']
    per_week = rules.lessons_per_week or (7 if rules.internship else 5)
    cap = H.spread_cap(program.request.hours, cap, rules, per_week)
    calendar = H.build_calendar(program, cap, rules.lesson_hours, days_per_week=per_week)
    issues = H.validate(program, sessions=calendar, max_per_day=cap, days_per_week=per_week)
    errors = [i for i in issues if i.level == 'ошибка']
    if errors:
        raise ValueError('Каркас не сохранён: ' + '; '.join(f'{i.where or ""}: {i.message}' for i in errors))
    fresh = ('hours.', 'calendar.', 'coverage.', 'graph.order')
    candidate['issues'] = [i for i in candidate.get('issues', []) if not i['code'].startswith(fresh)] + [asdict(i) for i in issues]
    candidate.update(program=program.model_dump(mode='json', by_alias=True), calendar=[asdict(s) for s in calendar], hours_total=program.hours.total)
    return candidate
