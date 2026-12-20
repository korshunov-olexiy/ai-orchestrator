"""Human-readable quota summary; no provider calls or routing changes."""
import datetime as dt
import math
import os
import shutil
import sys
import time
from .usage import UsageSnapshot
from .routing import GEMINI, CLAUDE, route_key
from .failover import standard


def stamp(value):
    try:
        return dt.datetime.fromtimestamp(value).astimezone().strftime('%d.%m.%Y о %H:%M') if value and value > 0 else 'невідомо'
    except (ValueError, OverflowError, OSError, TypeError):
        return 'невідомо'


def summary(meter, state, names=('codex','agy'), *, now=None, width=None, ascii_only=None):
    now = time.time() if now is None else now
    width = shutil.get_terminal_size((80,24)).columns if width is None else width
    if ascii_only is None:
        ascii_only = meter.cfg.get('ui',{}).get('ascii',False) or os.environ.get('TERM') == 'dumb' or not sys.stdout.isatty()
    size = max(4,min(24,width-23))
    blocked = {r['agent']:r['blocked_until'] for r in state.all('SELECT agent,blocked_until FROM quota_state WHERE blocked_until>?',(now,))}
    yield 'Доступні квоти'
    for name in names:
        item = meter.cached(name) if meter.options['enabled'] and standard(meter.cfg['agents'][name],name) else {}
        rows = {}
        for raw in item.get('rows',[]):
            try:
                row = UsageSnapshot(**raw)
                if row.provider == name: rows[row.family,row.window] = row
            except (TypeError, ValueError): continue
        families = [('Codex','Codex')] if name=='codex' else [(GEMINI,'agy · Gemini'),(CLAUDE,'agy · Claude / GPT')]
        for family,label in families:
            yield ''; yield label
            exhausted=[]; uncertain=False; active=0
            for window,title in [('5h','5 год'),('weekly','Тиждень')]:
                row=rows.get((family,window))
                if row is None:
                    uncertain=True; yield f'  {title}: невідомо'; continue
                try:
                    fresh=row.observed_at <= now < row.expires_at and (not row.reset_at or now < row.reset_at)
                    v=row.remaining_percent
                    valid=type(v) in (int,float) and math.isfinite(v) and 0<=v<=100
                except (TypeError,ValueError): fresh=valid=False
                if row.quality=='disabled' and fresh:
                    yield f'  {title}: вимкнено'; continue
                if not valid or row.quality not in ('reported','rounded'):
                    uncertain=True; yield f'  {title}: невідомо'; continue
                active+=1
                n=round(v*size/100); n=max(1,n) if v>0 else 0
                if v<100: n=min(n,size-1)
                bar=('#'*n+'-'*(size-n)) if ascii_only else ('█'*n+'░'*(size-n))
                pct=f'{v:.2f}'.rstrip('0').rstrip('.') if v else '0'
                if v and pct=='0': pct='<0.01'
                if v<100 and pct=='100': pct='<100'
                prefix='≈' if row.quality=='rounded' else ''
                yield f'  {title:7} {bar} {prefix}{pct}%'
                if not fresh: yield '  Дані застарілі'
                if not fresh or row.quality=='rounded': uncertain=True
                if v==0 and not fresh and row.reset_at and row.reset_at>now: yield '  Очікуване відновлення: '+stamp(row.reset_at)
                if fresh and v==0 and row.quality=='reported' and item.get('last_attempt_status')=='ok':
                    exhausted.append(row.reset_at)
                    yield '  Відновлення: '+stamp(row.reset_at)
            if exhausted:
                yield '  Ліміт вичерпано'
                if len(exhausted)>1 and all(exhausted): yield '  Усі вікна: '+stamp(max(exhausted))
            elif uncertain or not active or item.get('last_attempt_status')!='ok': yield '  Доступність не підтверджена'
            else: yield '  Квота доступна'
            until=max(blocked.get(name,0),blocked.get(route_key(family),0) if name=='agy' else 0)
            if until: yield '  Локальна пауза до '+stamp(until)
        if item.get('last_success_at'): yield '  Оновлено: '+stamp(item['last_success_at'])
        if item.get('last_attempt_status') not in (None,'ok','never'): yield '  Останнє оновлення не вдалося'
    if any(k.startswith('agy:model:') for k in blocked) and 'agy' in names: yield 'Окремі моделі agy заблоковані; подробиці: --verbose'
