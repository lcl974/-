import collections, json, sys
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path("D:/2026-12-21-09-28-59/_v10_pkg/01_算法模块/src")))
from _v10_run import load_routes, load_orders, build_route_index, build_capacities
from omniroute_algo.engine import solve
from omniroute_algo.policy import SolvePolicy
from omniroute_algo.capacity import CapacityLedger

routes=load_routes(); orders,df=load_orders(); idx=build_route_index(routes); caps=build_capacities()
for scope in ("al","full"):
    os_=orders if scope=="full" else [o for o,s in zip(orders,df["order_state"].tolist()) if s in ("A","L")]
    pairs=[(o, list(idx.get((o.src_wh,o.dest_wh),()))) for o in os_]
    ledger=CapacityLedger(capacities=caps, road_daily_default=None)
    plans=solve(pairs, policy=SolvePolicy(), ledger=ledger)
    combo=collections.Counter(); fb_modes=collections.Counter(); fb_cost=Decimal(0); norm_cost=Decimal(0)
    fb_late_hours=0.0; fb_warn=collections.Counter(); late_detail=[]
    norm_shift=collections.Counter(); fb_shift=collections.Counter()
    for p in plans:
        c=p.candidate
        if c is None:
            combo[(p.reason_code,"unassigned")]+=1; continue
        if p.is_fallback:
            combo[(p.reason_code,"fallback")]+=1; fb_modes[c.route.trans_mode]+=1; fb_cost+=c.route.cost
            fb_shift[min(c.shifted_days,30)]+=1
            w=c.window
            if w.deadline and c.arrival and c.arrival>w.deadline:
                fb_late_hours += (c.arrival-w.deadline).total_seconds()/3600
                if len(late_detail)<5:
                    late_detail.append((p.order_code, p.reason_code, c.route.rcd, str(c.window.dispatch), str(c.arrival), str(w.deadline)))
            for x in p.warnings: fb_warn[(p.reason_code,x.code)]+=1
        else:
            combo[("-", "normal")]+=1; norm_cost+=c.route.cost; norm_shift[min(c.shifted_days,30)]+=1
    print("==",scope,"orders",len(plans))
    print(" combo",dict(combo))
    print(" fb_modes",dict(fb_modes),"fb_cost",fb_cost,"norm_cost",norm_cost)
    print(" fb_warn",dict(fb_warn))
    print(" fb_late_hours",round(fb_late_hours,1),"late_detail",late_detail[:3])
    print(" norm_shift",dict(sorted(norm_shift.items())))
    print(" fb_shift",dict(sorted(fb_shift.items())))
    ov=ledger.overflows()
    print(" overflows slots",len(ov),"sum",round(sum(r["used"]-r["limit"] for r in ov),1))
