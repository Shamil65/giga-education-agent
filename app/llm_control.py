"""Local model budget reservations, audit and validated-result cache (no network)."""
from __future__ import annotations
import contextlib
import datetime as dt
import hashlib
import json
import math
import threading
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT/'data/curated/llm_budget.json'
DEFAULT_CONFIG = {
    'daily_limit_rub': None,
    'demo_reserve_rub': 0,
    'run_limit_rub': None,
    'test_run_limit_rub': None,
    'cache_ttl_hours': 168,
}
STATE = ROOT/'logs/llm_budget_state.json'
AUDIT = ROOT/'logs/llm_events.jsonl'
CACHE = ROOT/'data/cache/llm_validated'
MSK = dt.timezone(dt.timedelta(hours=3))
_lock = threading.RLock()
_key_locks = {}

class BudgetStop(RuntimeError): pass

def today(): return dt.datetime.now(MSK).date().isoformat()

def config() -> dict:
    try:
        overrides = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
    except FileNotFoundError:
        return DEFAULT_CONFIG.copy()
    except (OSError, ValueError):
        raise BudgetStop('Не удалось прочитать локальную конфигурацию бюджета моделей') from None
    if not isinstance(overrides, dict):
        raise BudgetStop('Конфигурация бюджета моделей должна быть JSON-объектом')

    settings = {**DEFAULT_CONFIG, **overrides}
    optional_limits = {'daily_limit_rub', 'run_limit_rub', 'test_run_limit_rub'}
    for key in DEFAULT_CONFIG:
        value = settings[key]
        if key in optional_limits and value is None:
            continue
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise BudgetStop('Некорректная конфигурация бюджета моделей')
    daily_limit = settings['daily_limit_rub']
    if daily_limit is not None and settings['demo_reserve_rub'] > daily_limit:
        raise BudgetStop('Резерв больше бюджета')
    return settings

@contextlib.contextmanager
def file_lock(path):
    path.parent.mkdir(parents=True,exist_ok=True)
    with _lock: lock=_key_locks.setdefault(str(path),threading.RLock())
    with lock, path.open('a+') as f:
        try: import fcntl
        except ImportError: fcntl=None
        if fcntl: fcntl.flock(f,fcntl.LOCK_EX)
        try: yield
        finally:
            if fcntl: fcntl.flock(f,fcntl.LOCK_UN)

def write_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(value,ensure_ascii=False),encoding='utf-8');tmp.replace(path)

def event(**fields):
    with file_lock(AUDIT.with_suffix('.lock')):
        with AUDIT.open('a',encoding='utf-8') as f:
            f.write(json.dumps({'ts':dt.datetime.now(MSK).isoformat(),**fields},ensure_ascii=False)+'\n')

def historical(usage_log,price):
    total=0.
    if not usage_log.exists():return total
    for line in usage_log.read_text(encoding='utf-8').splitlines():
        if not line.strip():continue
        try:
            r=json.loads(line)
            stamp=dt.datetime.fromisoformat(r['ts'])
            # Old logs used the server's local time; new ones include the offset.
            if stamp.astimezone(MSK).date().isoformat()!=today() or r.get('request_id'):continue
            rub=r.get('rub')
            if rub is None:
                p=price(r['model'])
                if p is None:raise ValueError('unknown historical price')
                rub=((r.get('prompt') or 0)*p[0]+(r.get('completion') or 0)*p[1])/1e6
                if not (r.get('prompt') or r.get('completion')) and r.get('total'):rub=r['total']*max(p)/1e6
            if not math.isfinite(rub) or rub<0:raise ValueError('invalid cost')
            total+=rub
        except (ValueError,KeyError,TypeError) as e:raise BudgetStop('Не удалось проверить журнал расходов моделей: '+str(e)) from None
    return total

def read_state():
    try:return json.loads(STATE.read_text(encoding='utf-8')) if STATE.exists() else {}
    except ValueError:raise BudgetStop('Повреждён журнал резервов моделей') from None

def estimate(body,price):
    p=price(body.get('model',''))
    if p is None:raise BudgetStop('Нет тарифа модели: платный вызов заблокирован')
    # UTF-8 bytes + overhead is deliberately conservative; output uses the full token limit.
    source=body.get('messages',body.get('input',[]))
    tokens=len(json.dumps(source,ensure_ascii=False).encode('utf-8'))+256
    return tokens*p[0]/1e6+body.get('max_tokens',0)*p[1]/1e6

def reserve(body,run_id,purpose,run_limit,usage_log,price,step,attempt):
    amount=estimate(body,price);cfg=config();day=today()
    with file_lock(STATE.with_suffix('.lock')):
        state=read_state();records=state.setdefault(day,{})
        spent=historical(usage_log,price)+sum(r['rub'] for r in records.values())
        run_spent=sum(r['rub'] for r in records.values() if r['run_id']==run_id)
        cap=cfg['daily_limit_rub']
        if cap is not None:
            cap-=cfg['demo_reserve_rub'] if purpose=='test' else 0
            if spent+amount>cap:
                raise BudgetStop(f'Суточный бюджет приложения: учтено/зарезервировано {spent:.2f} ₽; предел {cap:.2f} ₽. Требуется до {amount:.2f} ₽.')
        if run_limit is not None and run_spent+amount>run_limit:
            raise BudgetStop(f'Бюджет запуска: учтено/зарезервировано {run_spent:.2f} ₽; предел {run_limit:.2f} ₽. Требуется до {amount:.2f} ₽. Качество не упрощается — платный шаг остановлен.')
        rid=uuid.uuid4().hex
        records[rid]={'rub':amount,'run_id':run_id,'purpose':purpose,'step':step,'attempt':attempt,'status':'reserved'}
        write_json(STATE,state)
    return day,rid,amount

def settle(ticket,rub,status):
    day,rid,reserved=ticket
    if rub is None:rub=reserved
    if not math.isfinite(rub) or rub<0:rub=reserved
    with file_lock(STATE.with_suffix('.lock')):
        state=read_state();state[day][rid].update(rub=rub,status=status);write_json(STATE,state)

def cache_key(payload):
    # Any app code change invalidates results, as do exact prompts, schema, model, parameters.
    code=hashlib.sha256()
    for path in sorted((ROOT/'app').glob('*.py')):code.update(path.read_bytes())
    raw=json.dumps({'version':code.hexdigest(),'payload':payload},ensure_ascii=False,sort_keys=True,default=str)
    return hashlib.sha256(raw.encode()).hexdigest()

def cached(path):
    try:
        r=json.loads(path.read_text(encoding='utf-8'))
        age=(dt.datetime.now(MSK)-dt.datetime.fromisoformat(r['ts'])).total_seconds()
        return r['value'] if 0<=age<=config()['cache_ttl_hours']*3600 else None
    except (OSError,ValueError,KeyError,TypeError):return None

def put_cache(path,value):
    write_json(path,{'ts':dt.datetime.now(MSK).isoformat(),'value':value})
