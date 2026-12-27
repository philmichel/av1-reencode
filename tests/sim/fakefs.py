"""An in-memory file system with one shared view (what an NFS client with fresh lookups sees), plus a scheduler that can stop, kill or switch a worker before or after every single call.
load(path) returns a copy of swap.py bound to it."""
import os as ros, types, threading, errno, stat, random, hashlib, builtins, io, contextlib

class Killed(BaseException): pass
class Node:
    __slots__=("ino","data","mt","ct","at","mode","n","ents","opens")
    def __init__(s,ino,d=None): s.ino=ino; s.data=d; s.mt=s.ct=s.at=0; s.mode=0o644; s.n=0; s.ents=None; s.opens=0

class World:
    def __init__(w,seed,reuse=True,p=.05,lock="good",maxsteps=200000):
        w.r=random.Random(seed); w.reuse=reuse; w.p=p; w.lock=lock; w.clock=10**18; w.nodes={}; w.next=100; w.free=[]; w.root=w.mk(dir=True); w.root.n=1
        w.locks={}; w.threads=[]; w.cur=None; w.step=0; w.trace=[]; w.main=threading.Semaphore(0); w.maxsteps=maxsteps; w.events=[]; w.expire_at=None
    # ---- fs
    def mk(w,dir=False,data=b""):
        if w.free and w.reuse: i=min(w.free); w.free.remove(i)
        else: i=w.next; w.next+=1
        n=Node(i,None if dir else data); n.ents={} if dir else None; w.nodes[i]=n; n.mt=n.ct=n.at=w.now(); return n
    def now(w): w.clock+=1000; return w.clock
    def look(w,path):
        n=w.root
        for x in [y for y in path.split("/") if y]:
            if n.ents is None: raise NotADirectoryError(errno.ENOTDIR,"",path)
            if x not in n.ents: raise FileNotFoundError(errno.ENOENT,"no such file",path)
            n=n.ents[x]
        return n
    def split(w,path): d,_,b=path.rpartition("/"); return w.look(d or "/"),b
    def drop(w,n):
        n.n-=1; n.ct=w.now(); w.gone(n)
    def gone(w,n):
        if n.n<=0 and n.opens==0 and n.ino in w.nodes: del w.nodes[n.ino]; w.free.append(n.ino)
    def put(w,path,data,mt=None):
        d,b=w.split(path); n=w.mk(data=data); n.n=1
        if b in d.ents: w.drop(d.ents[b])
        d.ents[b]=n; d.mt=d.ct=w.now(); 
        if mt: n.mt=mt
        return n
    def mkdir(w,path):
        d,b=w.split(path)
        if b in d.ents: return
        n=w.mk(dir=True); n.n=1; d.ents[b]=n; d.mt=d.ct=w.now()
    def rename(w,a,b):
        da,x=w.split(a)
        if x not in da.ents: raise FileNotFoundError(errno.ENOENT,"no such file",a)
        db,y=w.split(b); n=da.ents[x]
        if db.ents.get(y) is n: return
        if len(y.encode())>255: raise OSError(errno.ENAMETOOLONG,"name too long",b)
        if y in db.ents: w.drop(db.ents[y])
        del da.ents[x]; db.ents[y]=n; n.ct=da.mt=da.ct=db.mt=db.ct=w.now()
    def link(w,a,b):
        da,x=w.split(a)
        if x not in da.ents: raise FileNotFoundError(errno.ENOENT,"no such file",a)
        db,y=w.split(b)
        if len(y.encode())>255: raise OSError(errno.ENAMETOOLONG,"name too long",b)
        if y in db.ents: raise FileExistsError(errno.EEXIST,"exists",b)
        n=da.ents[x]; n.n+=1; n.ct=w.now(); db.ents[y]=n; db.mt=db.ct=w.now()
    def unlink(w,a):
        d,x=w.split(a)
        if x not in d.ents: raise FileNotFoundError(errno.ENOENT,"no such file",a)
        n=d.ents.pop(x); d.mt=d.ct=w.now(); w.drop(n)
    def walk(w,path="/lib"):
        out=[]
        def go(n,p):
            for x,c in sorted(n.ents.items()):
                if c.ents is None: out.append((p+"/"+x,c))
                else: go(c,p+"/"+x)
        try: go(w.look(path),path)
        except FileNotFoundError: pass
        return out
    # ---- scheduling
    def spawn(w,name,fn,after=0,kill=None):
        t=types.SimpleNamespace(name=name,sem=threading.Semaphore(0),done=False,after=after,kill=kill,ops=0,dead=False,fds={},res=None,err=None)
        def body():
            t.sem.acquire()
            try: t.res=fn()
            except Killed: t.res="KILLED"
            except BaseException as e: t.err=e; t.res=f"{type(e).__name__}: {e}"
            t.done=True
            for o in list(t.fds.values()): w.closefd(o)
            t.fds.clear(); w.note(t.name,"ENDS",str(t.res)[:160]); w.pick()
        t.th=threading.Thread(target=body,daemon=True); t.th.start(); w.threads.append(t); return t
    def note(w,*a): w.trace.append((w.step,*a))
    def pick(w):
        alive=[t for t in w.threads if not t.done and not getattr(t,'paused',False)]; run=[t for t in alive if t.after<=w.step]
        if not alive or w.step>w.maxsteps: w.main.release(); return
        t=w.r.choice(run) if run else min(alive,key=lambda t:t.after); w.cur=t; t.sem.release()
    def run(w): w.pick(); w.main.acquire(); w.cur=None
    def op(w,name,fn,*show):
        t=w.cur
        if t is None: return fn()
        if t.dead: raise Killed()
        w.step+=1; t.ops+=1
        if w.expire_at is not None and w.step>=w.expire_at: w.locks.clear(); w.expire_at=None; w.note("*","ALL LOCKS EXPIRE")
        if w.step>w.maxsteps: t.dead=True; raise Killed()
        if w.r.random()<w.p and sum(not x.done and x.after<=w.step for x in w.threads)>1 or any(x.after==w.step for x in w.threads): w.pick(); t.sem.acquire(); 
        if t.dead: raise Killed()
        if t.kill is not None and t.ops>=t.kill:
            t.dead=True
            if w.r.random()<.5:
                try: fn(); w.note(t.name,name,*show,"then KILLED")
                except OSError as e: w.note(t.name,name,*show,"-> error, then KILLED")
            else: w.note(t.name,"KILLED before",name,*show)
            raise Killed()
        try: r=fn()
        except OSError as e: w.note(t.name,name,*show,"-> "+errno.errorcode.get(e.errno,"?")); raise
        if name not in("fstat","close","fsync","read","openr"): w.note(t.name,name,*show)
        return r
    def closefd(w,o):
        n=o["node"]; n.opens-=1; w.gone(n)
        for k in [k for k,v in w.locks.items() if v is o]: del w.locks[k]

CODE={}
def st(n): return types.SimpleNamespace(st_uid=0,st_ino=n.ino,st_size=len(n.data) if n.data is not None else 4096,st_mtime_ns=n.mt,st_ctime_ns=n.ct,st_atime_ns=n.at,st_nlink=n.n,st_ctime=n.ct/1e9,st_mode=(stat.S_IFDIR if n.ents is not None else stat.S_IFREG)|n.mode)

def load(path,w,steps=None):
    """swap.py with os, open, fcntl and time replaced"""
    m=types.ModuleType("swap"); 
    os=types.SimpleNamespace(**{k:getattr(ros,k) for k in dir(ros) if k.startswith("O_") or k in("POSIX_FADV_DONTNEED",)})
    os.R_OK,os.W_OK=4,2; os.geteuid=lambda:0; os.access=lambda *a:True
    os.environ={}; os.path=types.SimpleNamespace(join=ros.path.join,dirname=ros.path.dirname,basename=ros.path.basename,splitext=ros.path.splitext,abspath=lambda p:p)
    cnt=[1000]
    def isdir(p):
        try: return w.look(p).ents is not None
        except OSError: return False
    os.path.isdir=lambda p:w.op("isdir",lambda:isdir(p),p); os.path.exists=lambda p:w.op("exists",lambda:any(1 for _ in [0]) and _ex(p),p)
    def _ex(p):
        try: w.look(p); return True
        except OSError: return False
    os.path.lexists=os.path.exists
    def fdnew(n,flags,path):
        cnt[0]+=1; o=dict(node=n,pos=0,path=path); n.opens+=1; (w.cur.fds if w.cur else mainfds)[cnt[0]]=o; return cnt[0]
    mainfds={}
    F=lambda fd:(w.cur.fds if w.cur else mainfds)[fd]
    def _open(p,flags,mode=0o777,dir_fd=None):
        def go():
            if dir_fd is not None:
                d=F(dir_fd)["node"]
                if p not in d.ents: raise FileNotFoundError(errno.ENOENT,"no",p)
                return fdnew(d.ents[p],flags,p)
            try: n=w.look(p)
            except FileNotFoundError:
                if not flags&ros.O_CREAT: raise
                n=w.put(p,b"")
                n.mode=mode
                return fdnew(n,flags,p)
            if flags&ros.O_EXCL: raise FileExistsError(errno.EEXIST,"exists",p)
            return fdnew(n,flags,p)
        return w.op("create" if flags&ros.O_CREAT else "openr",go,p)
    os.open=_open
    os.fstat=lambda fd:w.op("fstat",lambda:st(F(fd)["node"]))
    os.stat=lambda p,dir_fd=None,follow_symlinks=True:w.op("stat",lambda:st(F(dir_fd)["node"].ents[p] if dir_fd else w.look(p)),p)
    os.lstat=lambda p:w.op("lstat",lambda:st(w.look(p)),p)
    def _close(fd):
        def go(): w.closefd((w.cur.fds if w.cur else mainfds).pop(fd))
        return go()
    os.close=_close
    os.fsync=lambda fd:w.op("fsync",lambda:None)
    os.posix_fadvise=lambda *a:None
    def _read(fd,n):
        def go():
            o=F(fd); b=o["node"].data[o["pos"]:o["pos"]+n]; o["pos"]+=len(b); return b
        return w.op("read",go)
    os.read=_read
    def _readv(fd,bufs): b=_read(fd,len(bufs[0])); bufs[0][:len(b)]=b; return len(b)
    os.readv=_readv
    def _chmod(p,mode): n=w.look(p); n.mode=mode; n.ct=w.now()
    os.chmod=lambda p,mode:w.op("chmod",lambda:_chmod(p,mode),p)
    def _write(fd,b):
        def go(): n=F(fd)["node"]; n.data+=bytes(b); n.mt=n.ct=w.now(); return len(b)
        return w.op("write",go)
    os.write=_write
    def _fchmod(fd,mode): n=F(fd)["node"]; n.mode=mode; n.ct=w.now()
    os.fchmod=lambda fd,mode:w.op("fchmod",lambda:_fchmod(fd,mode))
    os.rename=lambda a,b:w.op("rename",lambda:w.rename(a,b),a,b); os.link=lambda a,b:w.op("link",lambda:w.link(a,b),a,b); os.unlink=lambda a:w.op("unlink",lambda:w.unlink(a),a)
    os.listdir=lambda p:w.op("list",lambda:list(w.look(p).ents),p)
    def _ut(p,ns): n=w.look(p); n.at,n.mt=ns; n.ct=w.now()
    os.utime=lambda p,ns:w.op("utime",lambda:_ut(p,ns),p)
    def mkd(p,exist_ok=False):
        q=""
        for x in p.strip("/").split("/"): q+="/"+x; w.mkdir(q)
    os.makedirs=mkd
    class TF(io.StringIO):
        pass
    @contextlib.contextmanager
    def fopen(p,mode="r"):
        if "w" in mode:
            fd=_open(p,ros.O_CREAT|ros.O_WRONLY); buf=io.StringIO(); f=types.SimpleNamespace(write=buf.write,fileno=lambda:fd)
            def fl(): n=F(fd)["node"]; n.data=buf.getvalue().encode()
            f.flush=fl
            try: yield f; fl()
            finally: 
                if not(w.cur and w.cur.dead): _close(fd)
        else:
            fd=_open(p,0); 
            try:
                if "b" in mode:
                    left=[F(fd)["node"].data]
                    yield types.SimpleNamespace(read=lambda n=0:left.pop() if left else b"")
                else:
                    data=w.op("read",lambda:F(fd)["node"].data); yield types.SimpleNamespace(read=lambda:data.decode())
            finally:
                if not(w.cur and w.cur.dead): _close(fd)
    def flock(fd,how):
        def go():
            o=F(fd); k=o["node"].ino
            if w.lock=="none": return
            if w.locks.get(k) is not None and w.locks[k] is not o: raise BlockingIOError(errno.EAGAIN,"busy")
            w.locks[k]=o
        return w.op("flock",go)
    class T: 
        pass
    t0=[0.0]
    def sleep(s): t0[0]+=s; w.op("sleep",lambda:None); 
    import json,uuid,time as rt
    fakes=dict(os=os,open=fopen,time=types.SimpleNamespace(sleep=sleep,monotonic=lambda:t0[0]*20,time=lambda:w.clock/1e9),fcntl=types.SimpleNamespace(flock=flock,LOCK_EX=2,LOCK_NB=4))
    if path not in CODE: CODE[path]=compile("\n".join("import contextlib, errno, hashlib, json, mmap, random, stat, uuid" if l.startswith("import contextlib") else l for l in open(path).read().split("\n")),path,"exec")
    m.__dict__.update(fakes); exec(CODE[path],m.__dict__); 
    r=random.Random(w.r.random()); m.random=r; m.uuid=types.SimpleNamespace(uuid4=lambda:types.SimpleNamespace(hex="%032x"%r.getrandbits(128)))
    if steps is not None: m._step=lambda n:(w.note(w.cur.name if w.cur else "main","step",n),steps(n))
    return m
