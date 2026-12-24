"""v1.5.2 验算：A+L 极速/标准 verify=True（内部自动验算），输出 verify 摘要。"""
import sys, json, time
sys.path.insert(0, '.')
from _real_loader import *
import pandas as pd
from omniroute_algo.scheduler import SchedulePolicy, solve_schedule

def main():
    routes = load_routes(); orders = load_orders()
    idx = build_route_index(routes); limits, meta = build_limits(routes)
    st = pd.read_csv(ORDERS, encoding='utf-8-sig', dtype=str, usecols=['order_code', 'order_state'])
    al = [o for o, s in zip(orders, st.order_state) if s in ('A', 'L')]
    pairs = build_pairs(al, idx)
    out = {}
    for name, pol in (("fast", SchedulePolicy.fast()), ("standard", SchedulePolicy.standard())):
        t = time.perf_counter()
        res = solve_schedule(pairs, pol, limits, verify=True)
        wall = time.perf_counter() - t
        vr = res.verify_report
        row = {"wall_s": round(wall, 2), "elapsed_s": res.stats["elapsed_s"],
               "verify_ok": res.verify_ok,
               "error_count": len(vr.errors), "warn_count": len(vr.warnings),
               "verify_elapsed_s": round(vr.elapsed_s, 2)}
        if vr.errors:
            row["errors_sample"] = [e.as_dict() if hasattr(e, 'as_dict') else str(e) for e in vr.errors[:5]]
        out[name] = row
        print(name, json.dumps(row, ensure_ascii=False))
    open("v1.5.2_A+L_验算.json", "w", encoding="utf-8").write(json.dumps(out, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    main()
