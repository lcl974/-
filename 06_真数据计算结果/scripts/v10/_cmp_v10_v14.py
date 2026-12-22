import json, collections
from datetime import date
v10_full=json.load(open("v10_items_full.json",encoding="utf-8"))["records"]
v10_al=json.load(open("v10_items_al.json",encoding="utf-8"))["records"]
v14_full=json.load(open("v14_items_full.json",encoding="utf-8"))["records"]
for scope, r10 in (("full",v10_full),("al",v10_al)):
    v14=json.load(open(f"v14_items_{scope}.json",encoding="utf-8"))["records"]
    m14={r[0]:r for r in v14}
    r14=[m14[r[0]] for r in r10]
    print("=====",scope,"orders",len(r10))
    print(" v10",dict(collections.Counter(r[1] for r in r10))," v14",dict(collections.Counter(r[1] for r in r14)))
    tab=collections.defaultdict(collections.Counter)
    for r in r10:
        st = r[1] if r[1]!="U" else "U:"+str(r[2])
        if r[1]=="F": st = "F:"+str(r[2])
        tab[st][m14[r[0]][1]]+=1
    for k,v in sorted(tab.items()): print("  ",k,dict(v))
    both=[(r,m14[r[0]]) for r in r10 if r[1]!="U" and m14[r[0]][1]!="unassigned"]
    n=len(both)
    same_rcd=sum(1 for a,b in both if a[3]==b[2])
    same_day=sum(1 for a,b in both if a[5]==b[4])
    c10=sum(a[7] for a,b in both); c14=sum(b[6] for a,b in both)
    print(f"  both assigned {n} same_rcd {same_rcd} ({same_rcd/n*100:.1f}%) same_day {same_day} ({same_day/n*100:.1f}%)")
    print(f"  cost both: v10 {c10} v14 {c14} diff {c14-c10} ({(c14-c10)/c10*100:+.2f}%)")
    if scope=="al":
        # detail on the 14 v1.4 late orders
        late14=[r for r in r10 if r[0] in {x[0] for x in r14 if x[1]=="late"}]
        for r in late14: print("   late14:", r[0], "v10", r[1], r[2], r[3], "late_h/100", r[10], "| v14", m14[r[0]][1], m14[r[0]][2], "late_h/100", m14[r[0]][8])
    dd=collections.Counter()
    for a,b in both:
        if a[3]==b[2]:
            dd[(date.fromisoformat(b[4])-date.fromisoformat(a[5])).days]+=1
    print("  same rcd dispatch diff (v14-v10) days:",dict(sorted(dd.items())))
