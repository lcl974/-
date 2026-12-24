"""v1.5.2 正式结果：A+L 三档（默认：铁路成本回 v1.4 原口径，其余 v1.5 改动保留）。"""
import sys, time, json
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
    pops = {
        'fast': SchedulePolicy.fast(),
        'standard': SchedulePolicy.standard(),
        'precise': SchedulePolicy(parallel_trials=True),
    }
    for name in ('fast', 'standard', 'precise'):
        pol = pops[name]
        t = time.perf_counter()
        res = solve_schedule(pairs, pol, limits, verify=False)
        wall = time.perf_counter() - t
        s = summarize(res, wall)
        s['rail_pricing'] = 'off'          # v1.5.2 默认：无车皮计价
        print(f"[{name}] wall={wall:.1f}s on={s['on_time']} late={s['late']} unassigned={s['unassigned']} "
              f"overCap={s['with_overflow_capacity']}/{s['over_cap_units_total']} "
              f"freight={s['freight_total']} waste={s['rail_waste_cost_total']} total={s['total_cost']} "
              f"rail={s['rail']}")
        open(f'v1.5.2_A+L_{name}.json', 'w', encoding='utf-8').write(json.dumps(s, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
