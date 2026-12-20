"""Opt-in project knowledge. Only confirmed, current source excerpts leave the index."""
import ast
import contextlib
import hashlib
import os
from pathlib import Path
import re
import time

from .tools import names,regular,allowed
from .memory import sensitive
from .state import lock,private_dir

EXTENSIONS='py kt kts java js jsx ts tsx c h cpp hpp php rs go sql md json xml yaml yml toml ini cfg conf'.split()
SKIP={'.git','node_modules','.gradle','.venv','venv','env','build','dist','target','__pycache__','.idea','.codex','.agents'}
MAX=512*1024


def eligible(path,cfg):
    p=Path(path)
    return (p.suffix.lower()[1:] in cfg.get('index_extensions',EXTENSIONS)
            and not SKIP.intersection(x.casefold() for x in p.parts)
            and not p.name.lower().endswith(('.min.js','-lock.json','.generated.ts'))
            and allowed(p,cfg.get('exclude',())))


def stamp(fd):
    st=os.fstat(fd)
    return str((st.st_ino,st.st_ctime_ns,st.st_mtime_ns,st.st_size))


def content(fd):
    before=stamp(fd)
    with os.fdopen(os.dup(fd),'rb') as f:
        raw=f.read(MAX+1)
    if len(raw)>MAX or b'\0' in raw or stamp(fd)!=before: raise ValueError('skip')
    text=raw.decode()
    if text.count('\n')>20000 or sensitive(text): raise ValueError('private')
    return text,hashlib.sha256(raw).hexdigest(),len(raw)


def chunks(text,ext):
    lines=text.splitlines()
    symbols={}
    if ext=='py' and len(text)<131072:
        try:
            symbols={n.lineno:n.name for n in ast.walk(ast.parse(text))
                     if isinstance(n,(ast.ClassDef,ast.FunctionDef,ast.AsyncFunctionDef))}
        except (SyntaxError,ValueError,RecursionError): pass
    if not symbols:
        for i,line in enumerate(lines,1):
            m=re.search(r'\b(?:class|def|fun|fn|function|struct|interface|func|enum)\s+(\w+)',line[:500])
            if m: symbols[i]=m[1]
    i=1
    symbol=''
    while i<=len(lines):
        symbol=symbols.get(i,symbol)
        end=i
        while end<min(i+49,len(lines)) and end+1 not in symbols: end+=1
        body='\n'.join(lines[i-1:end])
        for pos in range(0,len(body),8192):
            yield i,end,symbol,body[pos:pos+8192]
        i=end+1


def refresh(state,pid,root,cfg,*,force=False):
    db=state.db
    count=0
    with lock(private_dir(state.data/f'index-{pid}')):
        db.execute('CREATE TEMP TABLE IF NOT EXISTS seen(path TEXT PRIMARY KEY)')
        db.execute('DELETE FROM seen')
        db.commit()
        with contextlib.closing(names(root,cfg.get('exclude',()))) as files:
            for path in files:
                if not eligible(path,cfg): continue
                old=state.one('SELECT * FROM documents WHERE project=? AND path=?',(pid,path))
                try:
                    with regular(root,path) as fd:
                        meta=stamp(fd)
                        same=old and old['stamp']==meta and not force
                        if not same: text,sha,size=content(fd)
                except (ValueError,OSError): continue
                with db:
                    db.execute('INSERT OR IGNORE INTO seen VALUES(?)',(path,))
                    if same: continue
                    if old and old['sha']==sha:
                        db.execute('UPDATE documents SET stamp=? WHERE id=?',(meta,old['id']))
                        continue
                    if old: db.execute('DELETE FROM documents WHERE id=?',(old['id'],))
                    ext=Path(path).suffix.lower()[1:]
                    doc=db.execute('INSERT INTO documents(project,path,language,sha,size,stamp,indexed,version) VALUES(?,?,?,?,?,?,?,1)',
                                   (pid,path,ext,sha,size,meta,time.time())).lastrowid
                    for first,last,symbol,body in chunks(text,ext):
                        key=db.execute('INSERT INTO fragments(document,first_line,last_line,symbol) VALUES(?,?,?,?)',
                                       (doc,first,last,symbol)).lastrowid
                        db.execute('INSERT INTO code_fts(rowid,symbol,body) VALUES(?,?,?)',(key,symbol,body))
                    count+=1
        with db:
            removed=db.execute('DELETE FROM documents WHERE project=? AND path NOT IN (SELECT path FROM seen)',(pid,)).rowcount
            db.execute('INSERT OR REPLACE INTO catalogs VALUES(?,?)',(pid,time.time()))
    return dict(updated=count,removed=removed)


def search(state,pid,root,query,cfg,symbol=False,since=0):
    if sensitive(query) or not state.one("SELECT 1 FROM catalogs WHERE project=?",(pid,)): return []
    words=list(dict.fromkeys(re.findall(r'\w+',query[:4096])))[:12]
    if not words: return []
    match=' OR '.join(('symbol:' if symbol else '')+'"'+w+'"' for w in words)
    hits=state.all("""SELECT d.path,d.sha,f.first_line,f.last_line,f.symbol,
        snippet(code_fts,1,'[',']',' … ',48) excerpt FROM code_fts JOIN fragments f ON f.id=code_fts.rowid
        JOIN documents d ON d.id=f.document WHERE code_fts MATCH ? AND d.project=? AND d.indexed>?
        ORDER BY bm25(code_fts,8,1),d.indexed DESC LIMIT 30""",(match,pid,since))
    checked={}
    results=[]
    for r in hits:
        path=r['path']
        if not eligible(path,cfg): continue
        if path not in checked:
            try:
                with regular(root,path) as fd: checked[path]=content(fd)[1]
            except (OSError,ValueError): checked[path]=None
        if checked[path]==r['sha']:
            results.append(dict(r))
            if len(results)>=8: break
    return results
