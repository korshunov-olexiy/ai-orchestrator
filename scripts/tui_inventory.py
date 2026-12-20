"""Generate the public inventory without opening any user database."""
import argparse
import inspect
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from orchestrator import cli, console
from orchestrator.tui.actions import ACTIONS

READ = set('status show queue jobs logs workflows project.list sessions.list sessions.show route.history quota.list models.list profile.show workflow.status failover.list failover.show tasks usage context tools conversations settings help progress'.split())
GLOBAL = set('quota models doctor failover.pin-cli mcp backup runtime settings ui theme'.split())


def walk(parser, prefix=''):
    fields = []
    for a in parser._actions:
        if isinstance(a,argparse._SubParsersAction):
            for name,p in a.choices.items():
                yield from walk(p,(prefix+' '+name).strip())
            continue
        if a.dest=='action' and a.choices:
            continue
        label='/'.join(a.option_strings) or a.dest
        if a.choices:
            label+=' ('+', '.join(a.choices)+')'
        if a.default!=argparse.SUPPRESS:
            label+='='+repr(a.default)
        if a.required:
            label+='*'
        fields.append(label)
    for group in parser._mutually_exclusive_groups:
        fields.append('XOR '+', '.join(a.dest for a in group._group_actions))
    variants = next((a.choices for a in parser._actions if a.dest=='action' and a.choices
                     and not isinstance(a,argparse._SubParsersAction)),None)
    for suffix in variants or ('',):
        yield (prefix+' '+suffix).strip() or 'ai-agent',', '.join(fields)


def config(data,prefix=''):
    for k,v in data.items():
        name=prefix+k
        if isinstance(v,dict) and v:
            yield from config(v,name+'.')
        else:
            yield f'- `{name}` ({type(v).__name__}) = `{json.dumps(v,ensure_ascii=False)}`'


ALIASES={
    'start':'send', 'sessions refresh':'sessions','/sessions':'sessions','models refresh':'models',
    'runtime start':'runtime','runtime stop':'runtime','workflow resume':'workflow',
    'workflow cancel':'workflow','workflow pause':'workflow','/workflow':'workflow','/progress':'workflows',
    '/profile':'profile','mcp setup':'registration','mcp link':'registration','mcp unlink':'registration',
    '/mcp':'bridge','failover doctor':'doctor','/quota':'quota','/new':'send','/continue':'resume',
    '/resume':'resume','/agent':'send','/model':'send','/routing':'send','/status':'status',
    '/search':'search','/queue':'queue','/file':'send','/jobs':'jobs','/logs':'stream','/attach':'stream',
    '/verify':'send','/pipeline':'send','/review':'review','/pause':'pause','/stop':'stop','/backup':'backup',
    'index update':'index','index disable':'index','index symbol':'index','note':'memory_add',
    '/ui':'advanced','/theme':'advanced',
}
CLI_ONLY={
    'ai-agent':'Вхід, --classic, --help та --version належать до запуску процесу',
    'doctor':'Повний друк діагностики CLI. В UI є відфільтрований doctor --failover',
    'sessions':'Обов’язкова підкоманда нижче',
    'quota':'Потрібна підкоманда',
    'mcp':'Потрібна підкоманда',
    'project':'Потрібна підкоманда',
    'detach':'Esc від’єднує цей UI без впливу на інші клієнти',
    '/detach':'Esc від’єднує цей UI',
    '/exit':'Ctrl+C закриває UI',
    '/quit':'Ctrl+C закриває UI',
    'attach':'Лише CLI для прямої прив’язки UUID до існуючого завдання. Для нової прив’язки bind, для перегляду stream',
}


def main():
    print('# Інвентар Control Center\n')
    print('Генератор scripts/tui_inventory.py. * обов’язковий аргумент, XOR взаємовиключення.')
    print('None означає відсутність явного вибору. run_options застосовується до start, run, resume.')
    print('attach з UUID прив’язує історію, /attach лише переглядає події. quota list --refresh оновлює кеш.')
    print('У колонці ефектів наведено консервативну межу дозволів. CLI-only лишає чинні перевірки й підтвердження в CLI.\n')
    print('|Команда|Параметри|Scope / ефект|Action / екран / тест|\n|---|---|---|---|')
    source=console.HELP+' '+ ' '.join(re.findall(r"'(/[a-z]+)'",inspect.getsource(console.interactive)))
    slash=sorted(set(re.findall(r"/[a-z]+",source)))
    for cmd,flags in [*walk(cli.parser()),*((s,'classic') for s in slash)]:
        key=cmd.lstrip('/').replace(' ','.')
        scope='інсталяція' if key.split('.')[0] in GLOBAL else 'проєкт'
        effect='читання' if key in READ else 'можливий запис або процес'
        action=next((a for a in ACTIONS.values() if a.cli==cmd),None)
        action=action or ACTIONS.get(ALIASES.get(cmd))
        ui='CLI-only · '+CLI_ONLY[cmd] if not action and cmd!='tui' else ''
        if action:
            suite='WorkspaceTests' if action.category in ('Діалог','Завдання','Сесії','Агенти') else 'Administration'
            ui=f'{action.id} · {action.category} · {suite}'
            if action.confirm:
                effect=action.effects
        if cmd=='tui':
            ui='launch · Діалог · test_pty'
        print(f'|{cmd}|{flags}|{scope} / {effect}|{ui}|')
    print('|TUI analytics, export_stats|період, агент, походження, модель, категорія, сторінка|проєкт / приватний експорт|Агенти · Analytics|')
    print('\nПозначено відповідний набір тестів, а не доказ виконання кожної дії. Фільтри форм покривають щоденні дії. CLI-only для автоматизації --json, --verbose, --no-previews, --output, --ack-interrupted, mass clear all, --until, прив’язки --task та лімітів безпеки. Для наявного діалогу вкажіть parent у send. --path відповідає switch. Вікно TUI завжди відділене від Runtime.\n')
    print('## Конфігурація · settings, basic, advanced\n')
    print('Команди agents, env, preflight і history змінюйте у приватному файлі вручну через ризик витоку та виконання коду. Збереження інших полів проходить через preview з контролем змін і резервною копією.\n')
    print('engine.load_config перевіряє команди, ролі, bridge, ліміти. renderer.validate перевіряє ui і usage (120–300 с, пороги 0–100). intelligent.validate_policy перевіряє routing_policy.\n')
    print(*config(json.loads((ROOT/'config.example.json').read_text())),sep='\n')


if __name__=='__main__':
    main()
