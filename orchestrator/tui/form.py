import uuid

from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Select, Static, TextArea


class Form(ModalScreen):
    BINDINGS=[('escape','dismiss','Назад')]
    CSS="""
    Form {background: $surface;}
    Form VerticalScroll {padding: 0 1;}
    Form TextArea {height: 6;}
    Form Input, Form Select {height: 3;}
    Form Checkbox {height: 3; width: 1fr;}
    Form Horizontal {height: 1;}
    Form Static {height: auto;}
    Form #error {color: $error;}
    """

    def __init__(self,action,project):
        super().__init__()
        self.action_spec=action
        self.project=project
        self.sent=False

    def compose(self):
        a=self.action_spec
        yield Static(a.title+' · '+self.project,markup=False)
        with VerticalScroll():
            for f in a.schema:
                key='f-'+f.name
                if f.kind=='bool':
                    yield Checkbox(f.label,id=key)
                    continue
                yield Static(f.label,markup=False)
                if f.kind=='multiline':
                    yield TextArea(f.default,id=key,tab_behavior='focus')
                elif f.choices:
                    yield Select([(x or 'За замовчуванням',x) for x in f.choices],
                                 value=f.default,allow_blank=False,id=key)
                else:
                    yield Input(uuid.uuid4().hex if f.kind=='request' else f.default,id=key)
            if a.confirm:
                yield Static(a.effects,markup=False)
                yield Checkbox('Підтверджую',id='approve')
        yield Static('',id='error',markup=False)
        with Horizontal():
            yield Button('Виконати',id='apply')
            yield Button('Назад',id='cancel')

    def on_button_pressed(self,event):
        if self.sent:
            return
        if event.button.id!='apply':
            self.dismiss()
            return
        a=self.action_spec
        values={}
        try:
            for f in a.schema:
                w=self.query_one('#f-'+f.name)
                values[f.name]=w.text if isinstance(w,TextArea) else w.value
                f.parse(values[f.name])
            if a.confirm and not self.query_one('#approve',Checkbox).value:
                raise ValueError('Потрібне підтвердження')
        except ValueError as e:
            self.query_one('#error',Static).update(str(e))
            return
        self.sent=True
        self.dismiss(values)


class Preview(ModalScreen):
    BINDINGS=[('escape','dismiss','Скасувати')]

    def __init__(self,lines):
        super().__init__()
        self.lines=lines

    def compose(self):
        from ..events import terminal
        with VerticalScroll():
            for line in self.lines:
                yield Static(terminal(line),markup=False)
            yield Button('Скасувати',id='cancel')
            yield Button('Застосувати',id='apply')

    def on_button_pressed(self,event):
        self.dismiss(event.button.id=='apply')
