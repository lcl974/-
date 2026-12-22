import sys, time, json, collections
from _real_loader import *
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule

def main():
    routes=load_routes(); orders=load_orders(); idx=build_route_index(routes); limits,meta=build_limits(routes)
    pairs=build_pairs(orders,idx)
    name=sys.argv[1] if len(sys.argv)>1 else "fast"
    pol={"fast":SchedulePolicy.fast(),"standard":SchedulePolicy.standard()}[name]
    t=time.perf_counter(); res=solve_schedule(pairs,pol,limits,verify=False); wall=time.perf_counter()-t
    s=summarize(res,wall)
    wc=collections.Counter(); ow=collections.Counter()
    for it in res.items:
        if it.worst_overflow:
            wc[str(it.worst_overflow[1])]+=1
        if it.overflow_capacity>0: ow["cap"]+=it.overflow_capacity
        if it.overflow_storage>0: ow["sto"]+=it.overflow_storage
    s["worst_pool_top"]=wc.most_common(15)
    # 有路线订单的结果拆分
    matched=set()
    for o,rs in pairs:
        if rs: matched.add(o.order_code)
    mm=[it for it in res.items if it.order_code in matched]
    s["matched_orders"]=len(mm)
    s["matched_status"]={k:sum(1 for it in mm if it.status==k) for k in ("on_time","late","unassigned")}
    print(json.dumps({k:v for k,v in s.items() if k not in ("trials","gap_top")},ensure_ascii=False,indent=1))
    open(f"real_full_{name}.json","w",encoding="utf-8").write(json.dumps(s,ensure_ascii=False,indent=2))

if __name__ == "__main__":
    main()
