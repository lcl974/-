import sys, time, json
from _real_loader import *
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule

def main():
    routes=load_routes(); orders=load_orders(); idx=build_route_index(routes); limits,meta=build_limits(routes)
    import pandas as pd
    st=pd.read_csv(ORDERS,encoding="utf-8-sig",dtype=str,usecols=["order_code","order_state"])
    al=[o for o,s in zip(orders,st.order_state) if s in ("A","L")]
    pairs=build_pairs(al,idx)
    t=time.perf_counter(); res=solve_schedule(pairs,SchedulePolicy.standard(),limits,verify=True,verify_expect_rail_legs=3); wall=time.perf_counter()-t
    rep=res.verify_report
    print("wall",round(wall,2),"verify_ok",res.verify_ok,"errors",len(rep.errors),"warns",len(rep.warnings),"verify_s",rep.elapsed_s)
    print("summary",json.dumps(rep.summary,ensure_ascii=False,default=str)[:1200])
    print("errors sample",rep.errors[:5])
    print("warn sample",[(getattr(w,"code",None),getattr(w,"order_code",None),getattr(w,"detail",None)) for w in rep.warnings[:5]])
    print("trial",[(x.get("mode"),x.get("elapsed_s")) for x in res.stats.get("trials",[])])
    open("real_al_standard_verify.json","w",encoding="utf-8").write(json.dumps(rep.as_dict(),ensure_ascii=False,default=str,indent=2))

if __name__ == "__main__":
    main()
