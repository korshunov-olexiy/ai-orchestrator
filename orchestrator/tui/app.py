"""One screen, one reader at a time. No runtime lifecycle ownership."""
import asyncio
import os
import signal
from pathlib import Path

from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.screen import ModalScreen
from rich.text import Text

from .actions import ACTIONS, SECTIONS, dispatch
from .form import Form, Preview
from .services import Workspace, View, safe


class Palette(ModalScreen):
    def __init__(self, category=None):
        super().__init__()
        self.category=category

    BINDINGS = [('escape','dismiss','Назад')]

    def compose(self):
        with Vertical():
            yield Input(placeholder='Пошук команд / Search')
            yield OptionList()

    def on_mount(self):
        self.fill('')
        self.query_one(Input).focus()

    def fill(self, value):
        menu = self.query_one(OptionList)
        menu.clear_options()
        menu.add_options([Option(Text(a.title),id=a.id) for a in ACTIONS.values() if (not self.category or a.category==self.category) and a.matches(value)])
        menu.highlighted = 0 if menu.option_count else None

    def on_input_changed(self,event):
        self.fill(event.value)

    def on_key(self,event):
        if isinstance(self.focused,Input) and event.key in ('up','down','enter'):
            menu = self.query_one(OptionList)
            if event.key=='enter':
                menu.action_select()
            else:
                menu.focus()
            event.stop()

    def on_option_list_option_selected(self,event):
        self.dismiss(event.option.id)


class Center(App):
    TITLE = 'ai-agent Control Center'
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [('ctrl+p','commands','Команди'),('escape','back','Назад'),
                ('ctrl+c','quit','Вийти')]
    CSS = """
    Screen { background: $surface; }
    #status {height: 1; background: $primary; text-style: bold; padding: 0 1;}
    #bar {height: 1; background: $panel;}
    Button {min-width: 7; width: auto; height: 1; border: none; padding: 0 1;}
    Button:focus {text-style: reverse;}
    #menu {width: 21; border-right: solid $primary;}
    #body {padding: 0 1;}
    #title {height: 1; color: $accent; text-style: bold;}
    #rows {height: 1fr; padding: 0; border: none;}
    #hint {height: 1; background: $panel;}
    #info {width: 26; padding: 1; background: $panel;}
    Palette {align: center middle; background: $background 75%;}
    Palette Vertical {width: 90%; max-width: 60; height: 90%; background: $panel;}
    Palette Input {height: 3;}
    Palette OptionList {height: 1fr;}
    """

    def __init__(self,root,cfg):
        super().__init__()
        self.root, self.cfg, self.path = root,cfg,Path.cwd()
        self.current = 'status'
        self.previous = []
        self.ticket = 0
        self.next_page = 0
        self.handlers = {}
        self.follow = self.cursor = 0
        self.busy = False
        self.reading = False
        self.cursors = {}
        if not cfg['ui']['color'] or cfg['ui']['theme']=='mono' or 'NO_COLOR' in os.environ:
            self.theme = 'textual-dark'
            self.ansi_color = True

    def compose(self) -> ComposeResult:
        yield Static('ai-agent',id='status',markup=False)
        with Horizontal(id='bar'):
            yield Button('Меню',id='drawer')
            yield Button('Команди',id='commands')
            yield Button('Назад',id='back')
            yield Button('Ще',id='more')
        with Horizontal():
            yield OptionList(*(Option(t,id=str(i)) for i,t in enumerate(SECTIONS)),id='menu')
            with Vertical(id='body'):
                yield Static('Діалог',id='title',markup=False)
                yield OptionList(id='rows')
                yield Button('Нове повідомлення',id='send')
            yield Static('',id='info',markup=False)
        yield Static('Ctrl+P Команди   Ctrl+C Вихід',id='hint',markup=False)

    def on_mount(self):
        if not self.is_headless:
            loop = asyncio.get_running_loop()
            for s in (signal.SIGTERM,signal.SIGHUP,signal.SIGINT):
                self.handlers[s] = signal.signal(s,lambda *_: loop.call_soon_threadsafe(self.exit))
        self.layout_for_size()
        self.open_action('status')
        self.set_interval(.5,self.poll)

    def on_unmount(self):
        for sig,handler in self.handlers.items():
            signal.signal(sig,handler)

    def on_resize(self, event):
        if len(self.screen_stack)==1 and self.query("#menu"):
            self.layout_for_size(event.size)

    def layout_for_size(self,size=None):
        w,h = size or self.size
        self.query_one('#menu').display = w>=96
        self.query_one('#body').display = True
        self.query_one('#info').display = w>=120
        self.query_one('#hint').display = h>=10
        self.query_one('#bar').display = w>=30 and h>=6
        self.query_one('#drawer',Button).label = 'Розділи' if w>=60 else 'Меню'

    def action_commands(self):
        if not self.busy and len(self.screen_stack)==1:
            self.push_screen(Palette(),self.open_action)

    def action_back(self):
        if self.busy:
            return
        if self.follow:
            self.reading=False
            self.follow=0
            self.ticket+=1
            self.query_one('#title',Static).update(f'Від’єднано · cursor {self.cursor}')
            return
        if self.current!='status' and not self.previous:
            self.open_action('status',remember=False)
        elif self.previous:
            self.open_action(self.previous.pop(),remember=False)
        else:
            self.layout_for_size()

    def on_button_pressed(self,event):
        match event.button.id:
            case 'send': self.open_action('send')
            case 'drawer':
                self.query_one('#menu').display = True
                self.query_one('#body').display = self.size.width>=60
                self.query_one('#menu').focus()
            case 'commands': self.action_commands()
            case 'back': self.action_back()
            case 'more': self.open_action(self.current,self.next_page)

    def on_option_list_option_selected(self,event):
        if event.option_list.id=='menu':
            if self.busy:
                return
            category = SECTIONS[int(event.option.id)]
            action = next((a.id for a in ACTIONS.values() if a.category==category),None)
            if action:
                self.push_screen(Palette(category),self.open_action)
            else:
                self.ticket += 1
                self.layout_for_size()
                self.show_result(self.ticket,View(category,('Немає доступних дій',)))

    def open_action(self,key,before=0,remember=True,values=None):
        if self.busy or len(self.workers)>=3:
            return
        if key and values is None and (ACTIONS[key].schema or ACTIONS[key].confirm):
            def submitted(data):
                if data is not None:
                    self.open_action(key,values=data)
            self.push_screen(Form(ACTIONS[key],safe(self.path.name)),submitted)
            return
        if not key:
            return
        if key=='stream':
            last=self.cursors.get((self.path,values['task']),0)
            if values['after']=='':
                values['after']=str(last)
        self.follow=0
        self.cursor=0
        if remember and self.current!=key and not ACTIONS[self.current].schema and not ACTIONS[self.current].confirm:
            self.previous = (self.previous+[self.current])[-20:]
        self.current = key
        self.ticket += 1
        self.layout_for_size()
        self.query_one('#rows',OptionList).clear_options()
        self.query_one('#more').display = False
        self.query_one('#title',Static).update('Завантаження…')
        self.pending=values
        self.busy=ACTIONS[key].confirm
        self.reading=True
        self.fetch(self.ticket,key,Workspace(self.root,self.path,self.cfg,self.size.width,before),values)

    def poll(self):
        if self.follow and not self.reading and len(self.screen_stack)==1:
            self.reading=True
            self.fetch(self.ticket,'stream',Workspace(self.root,self.path,self.cfg,self.size.width),
                       {'task':str(self.follow),'after':str(self.cursor)},True)

    @work(thread=True)
    def fetch(self,ticket,key,ctx,values,append=False):
        try:
            action = ACTIONS[key]
            view=dispatch(action,ctx,values or {},values is not None)
        except ValueError as exc:
            view=View('Перевірте параметри',(safe(exc)[:180],))
        except Exception:
            view = View('Дію не завершено',('Перевірте Git, сховище й чергу перед повтором.',))
        self.call_from_thread(self.show_result,ticket,view,append,(values or {}).get("task"))

    def show_result(self,ticket,view,append=False,tid=None):
        if self.ticket!=ticket:
            return
        self.reading=False
        self.busy=False
        if view.revision:
            values=self.pending
            key=self.current
            self.busy=True
            def apply(ok):
                self.busy=False
                if ok:
                    self.open_action(key,values=values|{'revision':view.revision})
                else:
                    self.open_action('settings')
            self.push_screen(Preview(view.lines),apply)
            return
        self.pending=None
        if self.current in ('basic','advanced') and view.header=='Збережено':
            from ..engine import load_config
            self.cfg=load_config(self.root)
        if tid and view.cursor:
            if len(self.cursors)>=100:
                self.cursors.pop(next(iter(self.cursors)))
            self.cursors[self.path,str(tid)]=view.cursor
        self.follow,self.cursor=view.follow,view.cursor
        if view.path:
            self.path=view.path
            self.previous.clear()
            self.open_action("status",remember=False)
            return
        page = self.screen_stack[0]
        if append or self.current=='stream':
            page.query_one('#status',Static).update(safe(f'{self.path.name} · {view.header}'))
        if self.current=='status':
            page.query_one('#status',Static).update(view.header)
            page.query_one('#info',Static).update('\n'.join(view.lines))
        page.query_one('#title',Static).update(ACTIONS[self.current].title if self.current=='status' else view.header)
        rows = page.query_one('#rows',OptionList)
        if not append and rows.option_count:
            rows.clear_options()
        if view.lines:
            options=[]
            for line in view.lines[:100]:
                label=safe(line[:8192])
                if len(line)>8192:
                    label+='… [скорочено · CLI logs]'
                options.append(Option(Text(label)))
            if rows.option_count+len(options)>100:
                retained=list(rows.options)[len(options)-100:] if len(options)<100 else []
                rows.clear_options()
                options=retained+options
            rows.add_options(options)
            if append:
                rows.highlighted=rows.option_count-1
        elif not append and not view.follow:
            rows.add_option('Немає записів')
        self.next_page = view.before
        page.query_one('#more').display = bool(view.before)
        if not append and len(self.screen_stack)==1:
            rows.focus()
