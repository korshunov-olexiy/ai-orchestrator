"""Only signal a process group owned by a child of this runtime."""
import os
import signal
import subprocess
from .state import identity


def track(proc: subprocess.Popen) -> None:
    proc.birth=identity(proc.pid)


def terminate(proc: subprocess.Popen, grace: float=2) -> None:
    # The process is a new session leader. Never target a recycled leader.
    def send(sig):
        current=identity(proc.pid)
        if current and current!='zombie' and current!=getattr(proc,'birth',None):
            return
        if not current:
            if proc.poll() is None or not getattr(proc,'birth',None): return
            # A reaped leader may leave members of the original session.
            if os.path.exists(f'/proc/{proc.pid}'): return
        if current=='zombie' and proc.returncode is not None: return
        try: os.killpg(proc.pid,sig)
        except ProcessLookupError: pass
    send(signal.SIGTERM)
    try: proc.wait(timeout=grace)
    except subprocess.TimeoutExpired: pass
    send(signal.SIGKILL)
    proc.wait(timeout=3)


# A short isolated exec stage owns a duplicate of the flock only until it
# publishes its session ID. After exec neither the CLI nor its children have it.
# If the worker dies before the write, the stage itself still holds the flock.
_REGISTER = """
import os, signal, sys
fd = int(sys.argv[1])
with open('/proc/self/stat') as f:
    birth = f.read().rsplit(')',1)[1].split()[19]
with open('/proc/sys/kernel/random/boot_id') as f:
    boot = f.read().strip()
record = ('%s %d %s\\n' % (boot, os.getpid(), birth)).encode()
if os.write(fd, record) != len(record):
    sys.exit(125)
os.close(fd)
for name in ('SIGPIPE','SIGXFZ','SIGXFSZ'):
    if hasattr(signal,name):
        signal.signal(getattr(signal,name),signal.SIG_DFL)
try:
    os.execvp(sys.argv[2], sys.argv[2:])
except OSError as exc:
    print(exc.strerror,file=sys.stderr)
    sys.exit(127)
"""


def spawn(argv, *, locks=(), **options):
    """Keep the real process PID and session across exec. Never use preexec_fn in threads."""
    import sys
    if locks:
        fd, = locks
        argv=[sys.executable,'-I','-S','-B','-c',_REGISTER,str(fd),*argv]
    return subprocess.Popen(argv,start_new_session=True,pass_fds=locks,**options)


def previous_group(owner):
    """Called under exclusive flock. Check for surviving work from this boot."""
    from pathlib import Path
    owner.seek(0)
    boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    for line in owner:
        old_boot, group, birth=line.split()
        if old_boot!=boot: continue
        pid=int(group)
        if pid<=1 or not birth.isdecimal(): raise ValueError('Invalid session record')
        current=identity(pid)
        if current and current not in ('zombie',birth): continue
        try:
            os.killpg(pid,0)  # Existence test only. The leader may already have exited.
        except ProcessLookupError:
            continue
        return pid
    owner.seek(0)
    owner.truncate()
    return None
