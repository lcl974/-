import json, sys, time
from pathlib import Path
sys.path.insert(0, "D:/2026-12-21-09-28-59")
from _real_loader import *  # noqa
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule

def main():
    scope = sys.argv[1] if len(sys.argv) > 1 else "full"
    routes=load_routes(); orders=load_orders(); idx=build_route_index(routes); limits,meta=build_limits(routes)
    import pandas as pd
    st=pd.read_csv(ORDERS,encoding="utf-8-sig",dtype=str,usecols=["order_code","order_state"])
    state=dict(zip(st.order_code, st.order_state))
    if scope=="al":
        orders=[o for o in orders if state.get(o.order_code) in ("A","L")]
    pairs=build_pairs(orders,idx)
    t=time.perf_counter(); res=solve_schedule(pairs, SchedulePolicy.fast(), limits, verify=False); wall=time.perf_counter()-t
    recs=[[it.order_code, it.status, it.route.rcd if it.route else None,
           it.route.trans_mode if it.route else None,
           it.dispatch.strftime("%Y-%m-%d") if it.dispatch else None,
           it.arrival.strftime("%Y-%m-%d") if it.arrival else None,
           int(round(float(it.freight))), it.shifted_days,
           int(round(it.late_hours*100)), state.get(it.order_code),
           int(it.holding_days)] for it in res.items]
    Path(f"v14_items_{scope}.json").write_text(json.dumps({"wall_s":round(wall,2),"records":recs},ensure_ascii=False),encoding="utf-8")
    print("v14",scope,"wall", round(wall,2), "records", len(recs))

if __name__=="__main__": main()
