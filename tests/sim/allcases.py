"""Exhaustive: worker killed after its k-th change, then every sequence of person actions, then (optionally) a recovery killed after its m-th change, more actions, then healthy runs.
usage: allcases.py swap.py depth1 crash2(0/1) depth2 part parts ext [show case]"""
import sys,itertools,collections,random
from fakefs import *
SW,D1,C2,D2,PART,PARTS,EXT=sys.argv[1],int(sys.argv[2]),int(sys.argv[3]),int(sys.argv[4]),int(sys.argv[5]),int(sys.argv[6]),sys.argv[7]
SHOW=eval(sys.argv[8]) if len(sys.argv)>8 else None
T0=1262304000_123456789; d="/lib/video"; o=f"{d}/clip.{EXT}"; f=f"{d}/clip.mp4"; CHG={"create","write","rename","link","unlink","utime"}
hidden=lambda p:"/.av1-reencode-" in p
class Run:
    def __init__(s,reuse=True):
        w=s.w=World(7,reuse=reuse,p=0); s.m=load(SW,w,steps=lambda n:None)
        for x in ("/lib","/lib/video","/lib/away","/work"): w.mkdir(x)
        w.put(o,b"ORIG"+b"o"*36,T0); w.put(d+"/second.txt",b"other"); w.look(d).mt=1300000000_987654321; NEW=b"NEW1"+b"n"*6; w.put("/work/n",NEW); s.src={NEW:w.look(o).data}; s.duty={w.look(o).data}; s.NEW=NEW; s.k=0; s.acts=[]; s.d=d
        op=w.op; s.chg=0; s.killat=None
        def cop(name,fn,*show):
            t=w.cur
            r=op(name,fn,*show)
            if t is not None and name in CHG and not(name=="create" and "/locks/" in str(show)):
                s.chg+=1
                if s.killat is not None and s.chg>=s.killat: t.dead=True; w.note(t.name,"KILLED"); raise Killed()
            return r
        w.op=cop
    def go(s,name,fn,killat=None):
        s.chg=0; s.killat=killat; t=s.w.spawn(name,fn); s.w.run(); s.killat=None; s.w.locks.clear(); return t
    def first(s,killat): 
        def fn(): j=s.m.Journal("/j"); return s.m.replace(o,"/work/n",f,s.m.identity(o),hashlib.sha256(s.NEW).hexdigest(),j)["end"]
        return s.go("A",fn,killat)
    def rec(s,killat=None): return s.go("R",lambda:s.m.recover(s.m.Journal("/j")),killat)
    def vis(s): return [(p,n) for p,n in s.w.walk() if not hidden(p) and not p.endswith("second.txt")]
    def reps(s,c):
        out=[c]
        while c in s.src: c=s.src[c]; out.append(c)
        return out
    def options(s):
        v=s.vis(); names=[p for p,_ in v]; out=[]
        for p,n in v:
            out+=[("delete",p),("edit",p),("editdate",p),("replace",p),("away",p)]
            for q in (d+"/nicer.mkv",o,f):
                if q not in names and (("ren",p,q) not in out): out.append(("ren",p,q))
        for q in {o,f}: 
            if q not in names: out.append(("create",q))
        return out
    def act(s,a):
        w=s.w; k,p=a[:2]; s.k+=1; P=b"PERSON%d"%s.k; s.acts.append(a); w.note("person",*a)
        if k in("ren","away"): w.rename(p,a[2] if k=="ren" else "/lib/away/%d-"%s.k+p.split("/")[-1]); return
        if k=="create": w.put(p,P+b"c"*(5+s.k)); s.duty.add(w.look(p).data); return
        n=w.look(p); c=n.data
        if k in("delete","replace"):
            rest=[x.data for q,x in s.vis() if q!=p]
            for x in s.reps(c):
                if x in s.duty and (k=="replace" and p==o and c.startswith(b"ORIG") or not any(x in s.reps(y) for y in rest)): s.duty.discard(x)
            if k=="delete": w.unlink(p)
            else: w.put(p,P+b"r"*(5+s.k)); s.duty.add(w.look(p).data)
        else:
            new=(P+b"e"*50)[:len(c)] if k=="editdate" else P+b"e"*(len(c)-6+s.k); s.src[new]=c; n.data=new; s.duty.add(new); n.mt=n.ct=w.now()
            if c in s.duty and c.startswith(b"PERSON"): s.duty.discard(c)
    def check(s):
        bad=[]; w=s.w; r=s.rec(); r=s.rec()
        def look(when):
            v=[n.data for _,n in s.vis()]; al=[n.data for _,n in w.walk()]
            for x in s.duty:
                if not any(x in s.reps(y) for y in v):
                    k="LOST" if not any(x in s.reps(y) for y in al) else "HIDDEN"
                    if x in s.src and any(set(s.reps(x))&set(s.reps(y)) for y in v): k+=" EDIT ONLY"
                    bad.append((when,k,x[:7].decode()))
        look("recover")
        if [x for x in w.look("/j").ents if x not in("done","locks") and not x.endswith(".tmp")]: bad.append(("recover","STUCK",str(r.res)[:150]))
        t=s.go("Y",lambda:s.m.ready(d+"/second.txt",s.m.Journal("/j")))
        if t.err: bad.append(("ready","REFUSED",str(t.res)[:150]))
        look("ready")
        if any(hidden(p) for p,_ in w.walk()): bad.append(("ready","LEFTOVER",""))
        return bad
def play(k1,acts,k2=None,acts2=(),collect=None):
    s=Run(); t=s.first(k1)
    if t.res!="KILLED" and k1 is not None: return None,s
    for a in acts:
        if a not in s.options(): return None,s
        s.act(a)
    if collect=="opt1": return s.options(),s
    if k2 is not None:
        t=s.rec(k2)
        if t.res!="KILLED": return None,s
        for a in acts2:
            if a not in s.options(): return None,s
            s.act(a)
        if collect=="opt2": return s.options(),s
    return s.check(),s
if SHOW:
    b,s=play(*SHOW); print(b); print([(p,n.data[:9]) for p,n in s.w.walk()])
    for x in s.w.trace: 
        if x[2] in CHG|{"step","KILLED","ENDS"} or x[1]=="person": print("  ",*[str(y).replace("/lib/video/","") for y in x])
    sys.exit()
cnt=collections.Counter(); ex={}; n=0
def seqs(prefix_fn,depth):
    """all action lists up to depth, options asked from the state"""
    out=[()]; level=[()]
    for _ in range(depth):
        nxt=[]
        for a in level:
            opt=prefix_fn(a)
            nxt+=[a+(x,) for x in (opt or [])]
        out+=nxt; level=nxt
    return out
def rec_(case):
    global n
    b,s=play(*case)
    if b is None: return False
    n+=1
    for x in b:
        key=(x[0],x[1]); cnt[key]+=1
        L=len(case[1])+len(case[3] if len(case)>3 else ()); 
        ex.setdefault(key,[]); ex[key].append((L,case,x[2]))
    return True
kmax=0
while play(kmax+1,())[0] is not None: kmax+=1
i=0
for k1 in [*range(1,kmax+1),None]:
    for a in seqs(lambda q:play(k1,q,collect="opt1")[0],D1):
        i+=1
        if i%PARTS!=PART: continue
        if not C2: rec_((k1,a)); continue
        if k1 is None: continue
        k2=1
        while True:
            if play(k1,a,k2)[0] is None: break
            for a2 in seqs(lambda q:play(k1,a,k2,q,collect="opt2")[0],D2): rec_((k1,a,k2,a2))
            k2+=1
print(EXT,"part",PART,"changes by the worker:",kmax,"cases:",n)
for k,c in cnt.most_common():
    print(f"{c:6d}",k); seen=set()
    for L,case,x in sorted(ex[k],key=lambda z:(z[0],str(z[1])))[:4]: print("         ",case,x)
