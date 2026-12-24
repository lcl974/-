"""v1.5.2 全量 98,330 单：极速档。"""
import sys, time, json
sys.path.insert(0, '.')
from _real_loader import *
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule

def main():
    routes=load_routes(); orders=load_orders(); idx=build_route_index(routes); limits,meta=build_limits(routes)
    pairs=build_pairs(orders,idx)
    pol=SchedulePolicy.fast()
    t=time.perf_counter(); res=solve_schedule(pairs,pol,limits,verify=False); wall=time.perf_counter()-t
    s=summarize(res,wall)
    print(json.dumps({k:v for k,v in s.items() if k not in ("trials","gap_top")},ensure_ascii=False,indent=1))
    open('v1.5.2_full_fast.json','w',encoding='utf-8').write(json.dumps(s,ensure_ascii=False,indent=2))

if __name__ == '__main__':
    main()
