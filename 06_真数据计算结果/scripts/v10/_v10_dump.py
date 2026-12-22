import collections, json, sys, time
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path("D:/2026-12-21-09-28-59/_v10_pkg/01_算法模块/src")))
from _v10_run import load_routes, load_orders, build_route_index, build_capacities
from omniroute_algo.engine import solve
from omniroute_algo.policy import SolvePolicy
from omniroute_algo.capacity import CapacityLedger

def main():
    routes=load_routes(); orders,df=load_orders(); idx=build_route_index(routes); caps=build_capacities()
    al=[o for o,s in zip(orders,df["order_state"].tolist()) if s in ("A","L")]
    for scope, os_ in (("al",al),("full",orders)):
        pairs=[(o, list(idx.get((o.src_wh,o.dest_wh),()))) for o in os_]
        ledger=CapacityLedger(capacities=caps, road_daily_default=None)
        t=time.perf_counter(); plans=solve(pairs, policy=SolvePolicy(), ledger=ledger); wall=time.perf_counter()-t
        recs=[]; city_use=collections.Counter(); city_slots=collections.defaultdict(dict)
        for oi,p in enumerate(plans):
            c=p.candidate
            if c is None:
                recs.append([os_[oi].order_code, "U", p.reason_code, None, None, None, None, 0, 0, 0, os_[oi].real_mode, len(p.warnings)])
                continue
            w=c.window
            late = 1 if (w.deadline and c.arrival and c.arrival>w.deadline) else 0
            st = "F" if p.is_fallback else "N"
            recs.append([os_[oi].order_code, st, p.reason_code, c.route.rcd, c.route.trans_mode,
                         str(w.dispatch)[:10], str(c.arrival)[:10],
                         int(round(float(c.route.cost))), c.shifted_days, late,
                         int(round((c.arrival-w.deadline).total_seconds()/3600*100)) if late else 0,
                         c.order.real_mode, len(p.warnings)])
            for u in p.usage:
                k=u["key"]
                if k.startswith("city-road:"):
                    city_use[k]+=u["qty"]
                    city_slots[k][u["day"]]=city_slots[k].get(u["day"],0)+u["qty"]
        over={k:{"limit":(caps[k].limit if k in caps else None),
                 "over_days":({d:round(v-caps[k].limit,1) for d,v in sorted(sl.items()) if v>caps[k].limit+1e-9} if k in caps else {}),
                 "used_total":round(city_use[k],1)} for k,sl in city_slots.items()}
        out={"scope":scope,"wall_s":round(wall,2),"records":recs,"city_over":over,
             "limits":{k:v.limit for k,v in caps.items() if k.startswith("city-road:")}}
        Path(f"v10_items_{scope}.json").write_text(json.dumps(out,ensure_ascii=False),encoding="utf-8")
        print(scope,"wall",round(wall,2),"records",len(recs),"city_over",json.dumps(over,ensure_ascii=False))

if __name__=="__main__":
    main()
