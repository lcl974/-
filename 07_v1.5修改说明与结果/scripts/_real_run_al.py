import sys, time, json
from _real_loader import *
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule

def main():
    routes=load_routes(); orders=load_orders(); idx=build_route_index(routes); limits,meta=build_limits(routes)
    import pandas as pd
    st=pd.read_csv(ORDERS,encoding="utf-8-sig",dtype=str,usecols=["order_code","order_state"])
    al=[o for o,s in zip(orders,st.order_state) if s in ("A","L")]
    pairs=build_pairs(al,idx)
    name=sys.argv[1] if len(sys.argv)>1 else "fast"
    pol={"fast":SchedulePolicy.fast(),"standard":SchedulePolicy.standard(),"precise":SchedulePolicy(parallel_trials=True)}[name]
    t=time.perf_counter(); res=solve_schedule(pairs,pol,limits,verify=False); wall=time.perf_counter()-t
    s=summarize(res,wall)
    print(json.dumps({k:v for k,v in s.items() if k not in ("trials","gap_top")},ensure_ascii=False,indent=1))
    print("trials",[(x.get("mode"),x.get("elapsed_s"),x.get("improve_accepted")) for x in (s.get("trials") or [])])
    open(f"real_al_{name}.json","w",encoding="utf-8").write(json.dumps(s,ensure_ascii=False,indent=2))

if __name__ == "__main__":
    main()
