import sys, time, json
from _real_loader import *
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule
import pandas as pd

def main():
    routes=load_routes(); orders=load_orders(); idx=build_route_index(routes); limits,meta=build_limits(routes)
    st=pd.read_csv(ORDERS,encoding="utf-8-sig",dtype=str,usecols=["order_code","order_state"])
    al=[o for o,s in zip(orders,st.order_state) if s in ("A","L")]
    pairs=build_pairs(al,idx)
    # 去掉 0 库容的 经南库（视为未配数据）
    lim2=dict(limits); lim2.pop("storage:SMPV经南库",None)
    t=time.perf_counter(); res=solve_schedule(pairs,SchedulePolicy.fast(),lim2,verify=False); wall=time.perf_counter()-t
    s=summarize(res,wall)
    print(json.dumps({k:s[k] for k in ["wall_s","on_time","late","unassigned","slot_over","with_overflow_storage","freight_total","holding_cost_total","congestion_cost_total","reasons"]},ensure_ascii=False))
    open("real_al_fast_no_zero_storage.json","w",encoding="utf-8").write(json.dumps(s,ensure_ascii=False,indent=2))

if __name__=="__main__": main()
