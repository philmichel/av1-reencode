"""usage: fuzz.py swap.py seconds seed0 [mode flags]   flags: kill lost person sneaky second folder reuse"""
import sys,time,random,json,collections,traceback,threading
from fakefs import *
SW=sys.argv[1]
T0=1262304000_123456789; D0=1300000000_987654321
def one(seed,flags,verbose=False,ext=None):
    r=random.Random(seed*7919+1); ext=ext or r.choice(("wmv","mp4")); w=World(seed,reuse="reuse" in flags,p=r.choice((.003,.01,.03,.1,.3,.6)),lock=r.choice(("good","none")) if "lost" in flags else "good")
    if "lost" in flags and w.lock=="good": w.expire_at=r.randrange(20,600)
    s=load(SW,w,steps=lambda n:None if False else None); w.mkdir("/lib"); w.mkdir("/lib/video"); w.mkdir("/work"); w.mkdir("/lib/away"); d="/lib/video"; o=f"{d}/clip.{ext}"; f=f"{d}/clip.mp4"
    ORIG=b"ORIG"+b"o"*36; n0=w.put(o,ORIG,T0); w.put(d+"/second.txt",b"other"); w.look(d).mt=D0
    src={}; duty={ORIG}; known=set(); cnt=[0]
    def reps(c):
        out=[c]
        while c in src: c=src[c]; out.append(c)
        return out
    hidden=lambda p:"/.av1-reencode-" in p
    def visible(ex=None): return [n.data for p,n in w.walk() if not hidden(p) and p!=ex]
    def destroy(p,c):
        for x in reps(c):
            if x in duty and not any(x in reps(y) for y in visible(p)): duty.discard(x)
    def job(k):
        def go():
            j=s.Journal("/j"); NEW=(b"NEW%d"%k)+b"n"*6
            try: ident=s.identity(o); cur=w.look(o).data
            except FileNotFoundError: return "no source"
            if cur.startswith(b"NEW"): return "already done"
            src[NEW]=cur; w.put(f"/work/n{k}",NEW)
            q=s.replace(o,f"/work/n{k}",f,ident,hashlib.sha256(NEW).hexdigest(),j); return q["end"]
        return go
    def rec(): return s.recover(s.Journal("/j"))
    def person():
        for _ in range(r.choice((1,1,2,3))):
            def act():
                vis=[(p,n) for p,n in w.walk() if not hidden(p) and not p.endswith("second.txt")]
                kinds=["delete","delete","rename","replace","edit","touch","create","swapnames","moveaway","edit-newdate"]
                if "sneaky" in flags: kinds+=["sneaky"]*3
                k=r.choice(kinds); cnt[0]+=1; P=b"PERSON%d"%cnt[0]
                if k=="create" or not vis:
                    p=r.choice((o,f,d+"/clip (2).mp4"))
                    if p in [q for q,_ in vis]: return "nothing"
                    w.put(p,P+b"c"*r.randrange(5,30)); duty.add(w.look(p).data); known.add(p); return f"creates {p}"
                p,n=r.choice(vis); c=n.data
                if k=="delete": destroy(p,c); w.unlink(p)
                elif k=="rename":
                    q=r.choice((d+"/nicer.mkv",o,f))
                    if any(q==x for x,_ in vis): return "nothing"
                    w.rename(p,q); known.add(q); return f"renames {p} to {q}"
                elif k=="moveaway":
                    q="/lib/away/"+p.split("/")[-1]
                    if any(q==x for x,_ in vis): return "nothing"
                    w.rename(p,q); return f"moves {p} away"
                elif k=="replace":
                    if p==o: [duty.discard(x) for x in reps(c)]   # their decision, documented
                    destroy(p,c); w.put(p,P+b"r"*r.randrange(5,30)); duty.add(w.look(p).data)
                elif k in("edit","sneaky","edit-newdate"):
                    new=(P+b"e"*50)[:len(c)] if k!="edit" else P+b"e"*r.randrange(5,40); src[new]=c
                    if c in duty and not c.startswith((b"ORIG",b"NEW")): duty.discard(c)
                    n.data=new; duty.add(new); n.ct=w.now()
                    if k!="sneaky": n.mt=w.now()
                elif k=="touch": n.mt=n.ct=w.now()
                elif k=="swapnames": return "nothing"
                return f"{k} {p} ({c[:8]})"
            z=[None]
            def g(): z[0]=act()
            w.op("PERSON",g); w.note("person",z[0])
            for _ in range(r.choice((0,1,5,40))): w.op("sleep",lambda:None)
    L=r.randrange(60,400)
    w.spawn("A",job(1),kill=r.randrange(10,330) if "kill" in flags and r.random()<.6 else None)
    for k in range(r.choice((0,1,1,2)) if ("lost" in flags or "kill" in flags) else 1): w.spawn("BC"[k],rec,after=r.randrange(1,500),kill=r.randrange(5,250) if "kill" in flags and r.random()<.3 else None)
    if "person" in flags: w.spawn("P",person,after=r.randrange(1,450))
    if "second" in flags: w.spawn("D",job(2),after=r.randrange(100,700),kill=r.randrange(10,330) if "kill" in flags and r.random()<.3 else None)
    w.run()
    if w.step>w.maxsteps: return "ENDLESS",w,None
    bad=[]; w.lock="good"; w.locks.clear(); w.p=0
    def look(when):
        vis=visible(); allc=[n.data for p,n in w.walk()]
        for x in duty:
            if not any(x in reps(y) for y in vis):
                kind="LOST" if not any(x in reps(y) for y in allc) else "HIDDEN"
                if kind=="LOST" and o in known: kind+=" (old name reused)"
                if x in src and any(set(reps(x))&set(reps(y)) for y in vis): kind+=" EDIT ONLY"
                bad.append((when,kind,x[:9].decode()))
    out=[]
    for i in range(2):
        t=w.spawn(f"E{i}",rec); w.run(); out.append(t.res)
    look("after recover")
    j=w.look("/j").ents; op=[x for x in j if x not in("done","locks") and not x.endswith(".tmp")]; hid=[p for p,_ in w.walk() if hidden(p)]
    if op: bad.append(("after recover","STUCK",str(out[-1])[:200]))
    if hid: bad.append(("after recover","LEFTOVER",",".join(p[-12:] for p in hid)))
    t=w.spawn("R",lambda:s.ready(d+"/second.txt",s.Journal("/j"))); w.run()
    if t.err: bad.append(("ready","REFUSED",str(t.res)[:200]))
    look("after ready"); hid=[p for p,_ in w.walk() if hidden(p)]
    if hid: bad.append(("after ready","LEFTOVER",",".join(p[-12:] for p in hid)))
    res=[(t.name,t.res) for t in w.threads]
    for t in w.threads:
        if t.err is not None and type(t.err).__name__ not in("SwapError","Unresolved","OSError","FileNotFoundError","FileExistsError"): bad.append(("worker","EXCEPTION",f"{type(t.err).__name__}: {t.err}"))
    return bad,w,dict(ext=ext,res=res,duty=[x[:9] for x in duty],files=[(p,n.data[:9]) for p,n in w.walk()])
def show(seed,flags):
    b,w,i=one(seed,flags); print("seed",seed,b); print(i)
    for x in w.trace: print("  ",*[str(y).replace("/lib/video/","") for y in x])
if __name__=="__main__":
    flags=set(sys.argv[4:]); 
    if sys.argv[2]=="show": show(int(sys.argv[3]),flags); sys.exit()
    end=time.time()+float(sys.argv[2]); seed=int(sys.argv[3]); c=collections.Counter(); ex={}; n=0
    while time.time()<end:
        b,w,i=one(seed,flags); n+=1
        if b=="ENDLESS": b=[("run","ENDLESS","")]
        if n==1 or n%500==0: pass
        for x in {(y[0],y[1],y[2] if y[1] in("EXCEPTION",) else "") for y in b}: 
            c[x]+=1; L=len(w.trace)
            if x not in ex or L<ex[x][1]: ex[x]=(seed,L,[y for y in b if y[:2]==x[:2]][0])
        seed+=1
    print(n,"runs",sorted(flags)); 
    for x,k in c.most_common(): print(f"{k:6d}",x,"shortest: seed",ex[x][0],ex[x][2])
