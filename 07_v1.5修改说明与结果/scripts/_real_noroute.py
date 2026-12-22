import sys, time, json, csv
from _real_loader import *
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule
import pandas as pd

def run(scope):
    routes=load_routes(); orders=load_orders(); idx=build_route_index(routes); limits,meta=build_limits(routes)
    if scope == "al":
        st=pd.read_csv(ORDERS,encoding="utf-8-sig",dtype=str,usecols=["order_code","order_state"])
        orders=[o for o,s in zip(orders,st.order_state) if s in ("A","L")]
    pairs=build_pairs(orders,idx)
    t=time.perf_counter(); res=solve_schedule(pairs,SchedulePolicy.fast(),limits,verify=False); wall=time.perf_counter()-t
    stt=res.stats
    rf=stt["road_fallback"]; nr=stt["no_route_od"]
    out={"scope":scope,"orders":stt["orders"],"elapsed_s":stt["elapsed_s"],"wall_s":round(wall,2),
         "no_route_orders":stt["no_route_orders"],"no_route_od":nr,
         "road_fallback":rf}
    json.dump(out,open(f"v15_noroute_{scope}.json","w",encoding="utf-8"),ensure_ascii=False,indent=1)
    # CSV 1：逐单无线路
    with open(f"v15_no_route_orders_{scope}.csv","w",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f); w.writerow(["order_code","src_wh","dest_wh","src_city","dest_city"])
        for od in nr:
            for c in od["order_codes"]:
                w.writerow([c,od["src_wh"],od["dest_wh"],od["src_city"],od["dest_city"]])
    # CSV 2：缺公路保底 OD
    with open(f"v15_missing_road_od_{scope}.csv","w",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f); w.writerow(["src_wh","dest_wh","src_city","dest_city","kind","orders",
                                     "rail_only_orders","no_route_orders","sample_order_codes"])
        for od in rf["od"]:
            w.writerow([od["src_wh"],od["dest_wh"],od["src_city"],od["dest_city"],od["kind"],od["orders"],
                        od["rail_only_orders"],od["no_route_orders"],";".join(od["order_codes"][:10])])
    print(json.dumps({k:v for k,v in out.items() if k not in ("no_route_od","road_fallback")},ensure_ascii=False))
    print("road_fallback summary", json.dumps({k:v for k,v in rf.items() if k!="od"},ensure_ascii=False))
    print("od_no_road top:", [(x["src_wh"],x["dest_wh"],x["kind"],x["orders"],x["rail_only_orders"],x["no_route_orders"]) for x in rf["od"][:12]])
    print("no_route top:", [(x["src_wh"],x["dest_wh"],x["orders"]) for x in nr[:12]])

if __name__ == "__main__":
    run(sys.argv[1] if len(sys.argv)>1 else "al")
