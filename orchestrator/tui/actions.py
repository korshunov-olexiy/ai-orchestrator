from dataclasses import dataclass
from typing import Callable
from .services import Workspace, View, overview, tasks, quotas

SECTIONS = ('Діалог','Завдання','Сесії','Агенти','Workflow','Пам’ять','Проєкти','Налаштування','Система')


@dataclass(frozen=True)
class Action:
    id: str
    title: str
    category: str
    keywords: str
    cli: str
    handler: Callable[[Workspace], View]
    description: str
    permission: str = 'read'
    confirm: bool = False
    effects: str = 'читання'
    schema: tuple = ()
    context: str = 'project'

    def matches(self, query):
        def match(word):
            chars=iter(word.casefold())
            return all(c in chars for c in query.casefold().strip())
        return any(match(field) for field in (self.title,self.category,self.keywords,self.cli,self.id))


def help_view(ctx):
    return View('Довідка', ('Ctrl+P  Команди','Tab / Shift+Tab  Фокус','Esc  Назад',
        'Ctrl+C  Від’єднати інтерфейс','',*(a.title+' — '+a.description for a in ACTIONS.values())))


ACTIONS = {a.id:a for a in (
    Action('status','Стан проєкту','Діалог','проєкт project dialog','status',overview,'Остання спроба і черга'),
    Action('tasks','Історія завдань','Завдання','список tasks history','/tasks',tasks,'По 50 записів'),
    Action('quota','Квоти агентів','Агенти','ліміти limits usage','quota list',quotas,'Лише кеш, без запиту',context='installation'),
    Action('help','Довідка','Система','клавіші keys','/help',help_view,'Навігація',context='installation'),
)}


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str = 'text'
    default: str = ''
    choices: tuple = ()
    required: bool = False

    def parse(self,value):
        if self.kind=='bool':
            if type(value)!=bool:
                raise ValueError(self.label)
            return value
        if not isinstance(value,str) or (self.required and not value.strip()):
            raise ValueError(self.label)
        if self.choices and value not in self.choices:
            raise ValueError(self.label)
        if self.kind=='int':
            if not value and not self.required:
                return None
            if not value.isdecimal() or len(value)>12 or (self.name=='task' and int(value)<1):
                raise ValueError(self.label)
            return int(value)
        return value


def choice(name,label,*choices):
    return Field(name,label,'choice',choices[0],choices)


def add(key,title,section,cli,fn,fields=(),effect='',description='',keywords=''):
    if key in ACTIONS:
        raise ValueError(key)
    ACTIONS[key]=Action(key,title,SECTIONS[section],keywords,cli,fn,description or effect or title,
                        'write' if effect else 'read',bool(effect),effect or 'читання',fields)


def dispatch(action,ctx,values,confirmed):
    if action is not ACTIONS.get(action.id) or action.confirm and not confirmed:
        raise ValueError('Потрібне підтвердження')
    if action.confirm:
        from ..engine import load_config
        if load_config(ctx.root)!=ctx.cfg:
            raise ValueError('Конфігурацію змінено. Перезапустіть TUI.')
    fields={f.name:f.parse(values[f.name]) for f in action.schema}
    if action.id in ('basic','advanced') and 'revision' in values:
        fields['revision']=values['revision']
    return action.handler(ctx,fields) if action.schema or action.confirm else action.handler(ctx)


from . import workspace as ws
from functools import partial

task=Field('task','ID завдання','int',required=True)
prompt=Field('prompt','Завдання','multiline')
request=Field('request','ID запиту','request',required=True)
agent=choice('agent','Агент','codex','agy')
refresh=Field('refresh','Оновити кеш','bool')
route=(choice('primary','Основний','','codex','agy'),choice('fallback','Резерв','','codex','agy','none'),
       choice('routing','Політика','','fixed','adaptive'),Field('model','ID моделі (з кешу)'),
       Field('safe','SAFE','bool'),Field('mcp','Вимагати MCP','bool'),Field('no_wait','Без очікування','bool'),
       Field('seconds','Ліміт очікування, с','int'),Field('fresh','Нові сесії','bool'))
add('send','Нове повідомлення',0,'run',ws.submit,
    (prompt,Field('parent','Продовжити діалог завдання №','int'),Field('file','Або файл у проєкті'),
     choice('mode','Режим','failover','pipeline','verify','review'),Field('revisions','Ліміт ревізій','int','2'),
     *route,request),'Запуск агентів або перевірок з дозволами профілю','Новий діалог або продовження','new continue send /file')
add('draft','Створити без запуску',0,'new',lambda c,v:ws.submit(c,v|{'draft':True}),(prompt,request),'Зберегти запит')
add('resume','Відновити',1,'resume',ws.submit,(task,*route),'Продовжити через Runtime')
for key,title in [('pause','Призупинити'),('stop','Зупинити')]:
    add(key,title,1,key,partial(ws.control,action=key),(task,),title+' завдання або його workflow')
add('stream','Перегляд подій',0,'logs',ws.events,(task,Field('after','Курсор (порожньо — продовжити, 0 — від початку)','int')),keywords='attach журнал')
for key,title,section,cli in [('queue','Черга',1,'queue'),('show','Стан завдання',1,'show'),
                              ('jobs','Фонові команди',1,'jobs'),('tools','Інструменти',1,'/tools'),
                              ('context','Бюджет контексту',0,'/context'),('conversations','Діалоги',2,'/conversations'),
                              ('history','Історія маршруту',3,'route history'),('failover','Перемикання',3,'failover list')]:
    fields=(task,) if key in ('show','tools','context','history') else ()
    add(key,title,section,cli,lambda c,v=None,k=key,t=title:ws.records(c,v or {},k,t),fields)
add('sessions','Пошук сесій',2,'sessions list',ws.sessions,
    (Field('search','Пошук'),choice('agent','Агент','','codex','agy'),choice('sort','Порядок','time','agent','dialog'),
     refresh,Field('diag','Діагностика','bool')),'Перевірити каталог історії та оновити метадані')
add('bind','Імпортувати сесію',2,'sessions import',ws.bind,(agent,Field('sid','UUID',required=True),prompt,request),
    'Прив’язати UUID до нового завдання без запуску')
add('models','Реєстр моделей',3,'models list',ws.models,(agent,refresh),'За вибором запитати метадані CLI')
add('limits','Оновити квоти',3,'quota refresh',ws.refresh,effect='Запитати CLI без модельного ходу')
add('explain','Пояснити маршрут',3,'route explain',ws.explain,(prompt,))
add('projects','Проєкти',6,'project list',ws.projects)
add('switch','Змінити проєкт',6,'--path',ws.select_project,(Field('path','Каталог Git',required=True),))
add('usage','Використання',3,'/usage',ws.usage)
for key,title,section,cli,fields,effect in (
    ('handoff','Передати агенту',1,'handoff',(task,agent),'Передати незавершену роботу після перевірки межі'),
    ('review','Ревізія',1,'review',(task,),'Запросити окрему ревізію завершеного завдання'),
    ('block','Встановити cooldown',3,'quota set',(agent,Field('seconds','Секунди','int',required=True)),'Заблокувати маршрут для всіх проєктів цієї інсталяції'),
    ('clear','Очистити cooldown',3,'quota clear',(agent,),'Зняти локальне блокування та позначити ручне втручання'),
    ('probe','Виміряти квоту agy',3,'quota probe',(),'Оновити виміри маршрутизатора й можливий cooldown'),
    ('pin','Зафіксувати CLI',8,'failover pin-cli',(),'Змінити довірені відбитки обох CLI. Спочатку перевірте файли.'),
):
    add(key,title,section,cli,partial(ws.command,key=key),fields,effect)

from . import control as admin, settings
from ..schema import KINDS

add('workflows','Усі процеси Workflow',4,'workflows',admin.workflows)
add('workflow','Кроки та керування',4,'workflow status',admin.workflows,
    (Field('workflow','ID workflow','int',required=True),choice('action','Дія','status','pause','resume','cancel'),
     Field('ack','Після перевірки наслідків — причина відновлення')), 'Зміна стану всього процесу для дій крім status')
add('profile','Довірені перевірки',4,'profile show',admin.profile)
add('trust','Довіряти профілю',4,'profile trust',admin.profile,(Field('file','Перевірений файл у проєкті',required=True),),
    'Дозволяє виконання команд профілю. Спочатку прочитайте файл.')
add('notes','Записи пам’яті',5,'/memory',partial(admin.notes,op='list'))
add('search','Пошук у пам’яті',5,'search',partial(admin.notes,op='search'),(Field('query','Запит',required=True),))
add('stats','Статистика пам’яті',5,'memory stats',partial(admin.notes,op='stats'))
for op,label in [('add','Додати'),('edit','Замінити'),('archive','Архівувати'),('delete','Видалити'),
                 ('export','Експортувати'),('import-trusted','Імпортувати довірений файл')]:
    if op=='add':
        fields=(choice('value','Тип запису',*KINDS,'dependency','resolved_issue'),)
    elif op in ('export','import-trusted'):
        fields=(Field('value','Назва в exports без .jsonl',required=True),)
    else:
        fields=(Field('value','ID запису','int',required=True),)
    if op in ('add','edit'):
        fields+=(Field('text','Текст без секретів','multiline',required=True),)
    add('memory_'+op,label+' · пам’ять',5,'memory '+op,partial(admin.notes,op=op),fields,label+' дані проєкту')
add('index','Індекс коду',5,'index search',admin.index,
    (choice('action','Операція','search','symbol','update','disable'),Field('query','Пошук')),
    'update індексує дозволені файли, disable видаляє індекс')
add('github','Стан GitHub',6,'gh-status',partial(admin.system,op='github'),effect='Виконати gh repo view')
add('settings','Значення та типові параметри',7,'/settings',settings.listing)
for name,label,keys in [('basic','Основні параметри',settings.BASIC),('advanced','Розширені параметри',sorted(set(settings.FIELDS)-settings.PROTECTED))]:
    add(name,label,7,'config.json',settings.edit,
        (choice('key','Поле',*keys),Field('value','Значення (рядки без лапок, решта JSON)','multiline'),Field('reset','Типове значення','bool')),
        'Підготувати попередній перегляд')
for op,title,cli,fields,effect in (
    ('runtime','Керування Runtime','runtime status',(choice('action','Дія','status','start','stop'),),'start обробляє чергу, stop зупиняє Runtime'),
    ('installation','Версія та BUILD','--version',(), ''),
    ('doctor','Діагностика маршрутів','doctor --failover',(),'Перевірити CLI, Git, реєстрацію та сховище'),
    ('backup','Резервна копія','backup',(),'Створити приватну копію SQLite'),
    ('checkpoint','Контрольна точка','/checkpoint',(task,),'Зберегти відбиток Git без коміту'),
):
    add(op,title,8,cli,partial(admin.system,op=op),fields,effect)
add('evidence','Докази операцій',8,'evidence',admin.evidence,
    (Field('run','ID спроби','int',required=True),choice('action','Дія','list','manual','resolve'),
     Field('item','ID помилки','int'),Field('retry','ID повтору','int'),Field('reason','Причина засвідчення')),
    'manual записує рішення користувача, resolve перевіряє повтор')
add('bridge','Стан MCP',8,'mcp status',admin.bridge)
add('registration','Реєстрація MCP',8,'mcp check',admin.bridge,
    (choice('action','Дія','check','setup','link','unlink'),Field('owner','Каталог власника для link')),
    'setup змінює реєстрацію CLI. link і unlink змінюють прив’язку інсталяції.')
add('project_add','Зареєструвати проєкт',6,'project add',admin.project_add,
    (Field('name','Назва',required=True),Field('path','Каталог Git',required=True)),'Додати наявний Git root')
add('transition','Деталі переходу',3,'failover show',admin.transition,
    (Field('number','ID переходу','int',required=True),))
add('session_info','Перевірена сесія',2,'sessions show',admin.session_info,
    (agent,Field('sid','UUID',required=True)), 'Звірити метадані та належність проєкту')

from .analytics import analytics
filters=(Field('days','Останні N днів (0 — всі)','int','0'),choice('agent','Агент','','codex','agy'),
         choice('source','Джерело','','local_cli','mock','unknown'),Field('model','Запитана модель'),
         Field('category','Тип або роль'),Field('page','Сторінка','int','1'))
add('analytics','Аналітика',3,'statistics',analytics,filters,keywords='stats metrics статистика')
add('export_stats','Експорт статистики',3,'export stats',analytics,filters+(choice('format','Формат','json','csv'),),
    'Створити приватний файл статистики без історії')
