"""Private bounded UTF-8 spool. Response pagination is independent of storage."""
import codecs
import os
import stat
from pathlib import Path
import re

from .events import clean,SECRET


class Spool:
    def __init__(self,path,limit):
        self.file=os.fdopen(os.open(path,os.O_WRONLY|os.O_EXCL|os.O_CREAT,0o600),'wb',buffering=0)
        self.limit=limit
        self.decoder=codecs.getincrementaldecoder('utf8')('replace')
        self.pending=''
        self.tail=bytearray()
        self.size=0
        self.lost=False
        self.error=''
        self.hiding=False

    def feed(self,data,final=False):
        text=self.pending+self.decoder.decode(data,final)
        if self.hiding:
            end=re.search(r'[\s,}"\x27]',text)
            if not end: return
            text=text[end.start():]
            self.hiding=False
        # Hold the unfinished line. For oversized lines retain a look-behind
        # and consume the remainder of a credential spanning that boundary.
        cut=len(text) if final else max(text.rfind('\n')+1,len(text)-2048)
        if cut<=0:
            self.pending=text
            return
        if not final and text[cut-1]!='\n':
            for match in SECRET.finditer(text):
                if match.start()<cut<=match.end():
                    cut=match.end()
                    self.hiding=cut==len(text)
                    break
        self.pending=text[cut:]
        self.append(clean(text[:cut]).encode())

    def append(self,data):
        if self.error: return
        try:
            # Reserve a final block to retain the end even after overflow.
            room=max(0,self.limit-min(8192,self.limit//4)-self.size)
            if room:
                part=data[:room].decode('utf8','ignore').encode()
                self.write(part)
                data=data[len(part):]
            self.tail.extend(data)
            if len(self.tail)>self.limit-self.size:
                self.lost=True
                del self.tail[:len(self.tail)-(self.limit-self.size)]
        except OSError as exc:
            self.error=f'errno={exc.errno}'
            self.lost=True

    def write(self,data):
        if self.file.write(data)!=len(data): raise OSError(5,'short write')
        self.size+=len(data)

    def close(self):
        try:
            self.feed(b'',True)
            if not self.error:
                self.write(self.tail.decode('utf8','ignore').encode())
                os.fsync(self.file.fileno())
        except OSError as exc:
            self.error=f'errno={exc.errno}'
            self.lost=True
        finally:
            self.file.close()


def page(path,offset,size=8192):
    with open(path,'rb',opener=lambda p,f:os.open(p,f|os.O_NOFOLLOW|os.O_NONBLOCK)) as f:
        meta=os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink!=1: raise ValueError('Некоректний файл журналу')
        if not 0<=offset<=meta.st_size: raise ValueError('Курсор поза журналом')
        f.seek(offset)
        raw=f.read(size)
    try: text,n=codecs.utf_8_decode(raw,'strict',offset+len(raw)>=meta.st_size)
    except UnicodeError: raise ValueError('Некоректний UTF-8 або курсор') from None
    return text,offset+n
