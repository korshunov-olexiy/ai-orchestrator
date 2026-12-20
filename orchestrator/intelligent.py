"""Conservative, explainable first-launch preference from scoped quota observations.
No network calls in quota decisions, no model quality guesses or new cooldowns.
The existing runtime remains authoritative for permissions, launch and failover.
"""
from dataclasses import dataclass, asdict
import math
import time

DEFAULT = {'mode': 'fixed', 'reserve_percent': 15, 'switch_margin_percent': 20,
           'auto_reasoning': True, 'max_reasoning': 'high', 'model_preferences': {}}


def validate_policy(value):
    if not isinstance(value, dict) or set(value) - DEFAULT.keys():
        raise ValueError('routing_policy: invalid fields')
    result = DEFAULT | value
    if result['mode'] not in ('fixed', 'adaptive'):
        raise ValueError('routing_policy.mode: fixed|adaptive')
    for key in ('reserve_percent', 'switch_margin_percent'):
        if type(result[key]) is not int or not 0 <= result[key] <= 100:
            raise ValueError('routing_policy.' + key + ': 0..100')
    if type(result['auto_reasoning']) is not bool or result['max_reasoning'] not in ('medium','high','xhigh'):
        raise ValueError('routing_policy: auto_reasoning (bool), max_reasoning (medium|high|xhigh)')
    from .model_registry import validate_preferences
    result['model_preferences'] = validate_preferences(result['model_preferences'])
    return result


@dataclass(frozen=True)
class Candidate:
    agent: str
    status: str
    remaining: float | None = None
    family: str | None = None
    observed_at: float | None = None


def _family_headroom(rows, family, now):
    """Only complete, current windows count; disabled is not an unknown limit."""
    selected = [r for r in rows if r.family == family and r.window in ('5h', 'weekly')]
    if len(selected) != 2 or {r.window for r in selected} != {'5h', 'weekly'}:
        return None
    values = []
    for row in selected:
        # Even disabled windows must be from a current observation.
        if not row.observed_at <= now < row.expires_at:
            return None
        if row.quality == 'disabled':
            continue
        if row.quality != 'reported':
            return None
        v = row.remaining_percent
        if row.status(now) not in ('fresh', 'exhausted') or type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 100:
            return None
        values.append(v)
    return (min(values), min(r.observed_at for r in selected)) if values else None


def candidates(state, cfg, order, now=None):
    from .usage import Monitor, UsageSnapshot
    from .failover import standard
    from .routing import FAMILIES, route_key
    now = time.time() if now is None else now
    blocked = {r['agent'] for r in state.all('SELECT agent FROM quota_state WHERE blocked_until>?', (now,))}
    try:
        monitor = Monitor(state.root, cfg)
    except (OSError, ValueError, RuntimeError, TypeError):
        return [Candidate(a, 'local_cooldown' if a in blocked else 'cache_unavailable') for a in order]
    result = []
    try:
        for agent in order:
            if agent in blocked:
                result.append(Candidate(agent, 'local_cooldown')); continue
            if not cfg['usage']['enabled'] or not standard(cfg['agents'][agent], agent):
                result.append(Candidate(agent, 'unsupported')); continue
            try:
                item = monitor.cached(agent)
            except (OSError, ValueError, RuntimeError, TypeError):
                result.append(Candidate(agent, 'cache_unavailable')); continue
            if item.get('last_attempt_status') != 'ok':
                result.append(Candidate(agent, 'unknown_or_failed_probe')); continue
            try:
                rows = [UsageSnapshot(**r) for r in item.get('rows', []) if r.get('provider') == agent]
                if agent == 'codex':
                    families = ('Codex',)
                else:
                    # Manual model settings retain their original semantics.
                    families = tuple(f for f in FAMILIES if route_key(f) not in blocked)
                    if not cfg.get('agy_auto_models') or cfg.get('agy_quota_family'):
                        result.append(Candidate(agent, 'pinned_or_unavailable_model_route')); continue
                known = [(f, x) for f in families if (x := _family_headroom(rows, f, now)) is not None]
                # A partially known group cannot prove that the whole provider is exhausted.
                if not known or (agent == 'agy' and len(known) != len(families) and not any(x[0] > 0 for _, x in known)):
                    result.append(Candidate(agent, 'unknown_or_stale')); continue
                family, (remaining, obs) = max(known, key=lambda item: item[1][0])
                result.append(Candidate(agent, 'exhausted' if remaining == 0 else 'observed', remaining, family, obs))
            except (TypeError, ValueError, KeyError, AttributeError, OSError):
                result.append(Candidate(agent, 'unknown_or_invalid_cache'))
    finally:
        monitor.close()
    return result


def decide(order, rows, policy):
    policy = validate_policy(policy)
    effective = list(order)
    available = [r for r in rows if r.status != 'local_cooldown']
    reason = 'fixed_priority'
    if policy['mode'] == 'adaptive':
        reason = 'insufficient_comparable_observations'
        if len(available) >= 2:
            first = available[0]
            known = [r for r in available if r.remaining is not None and r.status in ('observed', 'exhausted')]
            if first in known:
                best = max(known, key=lambda r: r.remaining)
                if (best.agent != first.agent and best.remaining > first.remaining
                        and best.remaining >= policy['reserve_percent']
                        and (first.remaining == 0 or (first.remaining <= policy['reserve_percent']
                             and best.remaining - first.remaining >= policy['switch_margin_percent']))):
                    effective = [best.agent] + [a for a in order if a != best.agent]
                    reason = 'quota_headroom_preference'
                else:
                    reason = 'priority_preserved'
        else:
            reason = 'no_alternative'
    return {'mode': policy['mode'], 'reason': reason, 'configured_order': list(order),
            'effective_order': effective, 'next_candidate': next((a for a in effective if any(r.agent == a and r.status != 'local_cooldown' for r in rows)), None), 'candidates': [asdict(r) for r in rows],
            'policy': policy, 'advisory': True}


def explain(state, cfg, order):
    return decide(order, candidates(state, cfg, order), cfg.get('routing_policy', DEFAULT))


def eligible(state, task, cfg, order, full, fresh, attempts):
    """No policy-based switch of an existing conversation, workflow or manual model."""
    if cfg.get('routing_policy', DEFAULT)['mode'] != 'adaptive' or len(order) < 2:
        return False
    from .memory import sensitive
    if (not full or fresh or cfg.get('review') or cfg.get('selected_model') or cfg.get('codex_model')
            or sensitive(task['prompt']) or state.one('SELECT 1 FROM steps WHERE task=?', (task['id'],))
            or state.one('SELECT 1 FROM native_sessions WHERE conversation_id=?', (task['conversation_id'],))
            or state.one('SELECT 1 FROM tasks WHERE conversation_id=? AND id<>?', (task['conversation_id'], task['id']))):
        return False
    if attempts or state.one('SELECT 1 FROM runs WHERE task_id=?', (task['id'],)):
        return False
    return True


def task_profile(prompt):
    from .model_registry import classify_task
    return classify_task(prompt)


def first_launch_order(state, task, cfg, order, full, fresh, attempts):
    if not eligible(state, task, cfg, order, full, fresh, attempts):
        return order
    from .engine import say
    result = explain(state, cfg, order)
    result['task_profile'] = task_profile(task['prompt'])
    import json
    state.event(task['id'], None, 'routing_decision', json.dumps(result, ensure_ascii=False))
    if result['effective_order'] != list(order):
        say('Адаптивний маршрут: ' + ' → '.join(result['effective_order']) + ' · запас квоти (оцінка)', 'system_info')
    return result['effective_order']


def rank_agy_routes(routes, now, ttl, blocked, policy):
    """Rank families by *current structured* observations; preserve model order inside a family."""
    from .routing import assess, route_key
    candidates = []
    for family, model, windows in routes:
        if route_key(family) in blocked or 'agy:model:'+model in blocked:
            continue
        result = assess(windows, routes.observed_at, now, ttl)
        if result.availability != 'available' or result.observed_remaining is None:
            continue
        if any(c.agent == family for c in candidates):
            continue
        candidates.append(Candidate(family, 'observed', 100*result.observed_remaining))
    order = [c.agent for c in candidates]
    decision = decide(order, candidates, policy)
    if decision['effective_order'] != order:
        preferred = decision['effective_order'][0]
        routes.sort(key=lambda r: r[0] != preferred)
        return decision
    return None


def format_decision(decision):
    if decision.get('task_profile'):
        p=decision['task_profile']
        yield 'Тип завдання (оцінка): '+p['kind']+' · '+p['complexity']
    if 'mode' not in decision:
        if 'model' in decision: yield 'Модель: '+decision['model']+' · reasoning '+decision['reasoning']
        elif 'model_order' in decision: yield 'Порядок моделей: '+' → '.join(decision['model_order'])
        yield 'Підстава: '+decision['reason']
        return
    if decision.get('model_plan'):
        plan=decision['model_plan']; yield 'План Codex: '+plan['model']+' · reasoning '+plan['reasoning']
    elif 'model_plan' in decision: yield 'Reasoning: налаштування CLI (немає підтвердженого плану)'
    yield 'Політика: ' + decision['mode'] + ' · ' + decision['reason']
    yield 'Налаштовано: ' + ' → '.join(decision['configured_order'])
    yield 'Рекомендація: ' + ' → '.join(decision['effective_order'])
    yield 'Перший без локального cooldown: ' + (decision.get('next_candidate') or 'немає')
    for row in decision['candidates']:
        remaining = row.get('remaining')
        pct = f'{remaining:.2f}%' if remaining is not None else '?'
        yield f"  {row['agent']} · {row.get('family') or '—'} · {pct} · {row['status']}"
    yield 'Оцінка, не гарантія запуску; дозволи, моделі та cooldown перевіряє runtime.'
