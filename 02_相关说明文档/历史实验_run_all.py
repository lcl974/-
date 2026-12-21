"""
================================================================================
多式联运路径优化 —— 真实历史数据完整计算脚本
================================================================================
作者：小算
日期：2026-12-01

用途：读取三份历史数据，按论文第 7 章模型求解，输出：
  (1) 68 天逐日的 贪心基线 vs 精确解 对比
  (2) 两个代表性日期的 δ（成本容忍带）— 铁路占比 前沿
  (3) 规模分界（多少单以内可证最优）

依赖：pip install openpyxl pulp
运行：python run_all.py

数据文件（放在同目录或改 BASE 变量）：
  线路价格参考.xlsx           —— RC→RCD→TPL 三层路径与段级价格
  出发地目的地站台库容数据.xlsx —— 节点容量（本脚本仅作参照，未接入模型）
  九域-订单-路由信息9-11月-1.xlsx —— 77,391 条历史订单
================================================================================
"""

import os, re, json, pickle, collections, datetime as dt, statistics
import openpyxl
import pulp

# ==============================================================================
# 配置
# ==============================================================================
BASE = r"C:\Users\Anji\Documents\WXWork\1688855931946909\Cache\File\2026-11"
F_PRICE = os.path.join(BASE, "线路价格参考.xlsx")
F_CAP   = os.path.join(BASE, "出发地目的地站台库容数据.xlsx")
F_ORDER = os.path.join(BASE, "九域-订单-路由信息9-11月-1.xlsx")

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
TIME_LIMIT_S = 60      # 单日求解时间上限（秒）
THREADS = 4


# ==============================================================================
# 第 1 步：读线路价格表，构建候选路径池
# ==============================================================================
def load_routes():
    """
    线路表的层级关系是三层：
        RC  （线路：起点仓 → 终点港）
         └─ RCD （整条方案，比如"公铁公"或"公路直达"，含段数 RCD_SPLIT_NUMBER）
             └─ TPL （具体的一段服务，有起终点、方式、金额）

    关键点：
      * 一个 RCD 的成本 = 它下面所有 TPL 段的"运单金额"之和（段级金额，已验证）
      * 输出候选池： (起点仓, 终点港) -> [RCD,...]
    """
    wb = openpyxl.load_workbook(F_PRICE, read_only=True, data_only=True)
    ws = wb["Sheet2"]
    hdr = None
    rows = []
    for r in ws.iter_rows(values_only=True):
        if hdr is None:
            hdr = list(r)
            continue
        rows.append(r)

    # 列索引（Sheet2 的实际列位置）
    #   13 RCD / 19 RCD_SRC / 25 RCD_DEST / 26 RCD_TRANS_MODE
    #   30 TPL_CODE / 31 LINE_ORDER / 37 TPL_SRC_WH / 41 TPL_DEST_WH
    #   56 TPL_TRANS_MODE / 61 运单金额
    iRCD, iSrc, iDest, iMode, iTPL, iLine = 13, 19, 25, 26, 30, 31
    iSWh, iDWh, iTMode, iAmt = 37, 41, 56, 61

    # 按 RCD 归组，每个 RCD 收集它的所有段
    groups = collections.defaultdict(list)
    for r in rows:
        groups[r[iRCD]].append(r)

    rcd = {}
    for code, seg_rows in groups.items():
        segs = []
        for x in sorted(seg_rows, key=lambda z: z[iLine] or 0):
            segs.append({
                "tpl":  x[iTPL],
                "mode": x[iTMode],
                "src":  str(x[iSWh]).strip() if x[iSWh] else None,
                "dest": str(x[iDWh]).strip() if x[iDWh] else None,
                "cost": x[iAmt] if isinstance(x[iAmt], (int, float)) else 0.0,
            })
        cost = sum(s["cost"] for s in segs)      # ← 路径成本 = 段金额求和
        rcd[code] = {
            "src":  str(seg_rows[0][iSrc]).strip(),    # 起点仓（RCD 级）
            "dest": str(seg_rows[0][iDest]).strip(),   # 终点港（RCD 级）
            "mode": seg_rows[0][iMode],
            "nseg": len(segs),
            "cost": cost,
            "rail_segs": sum(1 for s in segs if s["mode"] == "W"),  # 含铁路段数
            "segs": segs,
        }

    # 候选索引
    cand = collections.defaultdict(list)
    for c, v in rcd.items():
        cand[(v["src"], v["dest"])].append(c)

    wb.close()
    return rcd, dict(cand)


# ==============================================================================
# 第 2 步：读订单表
# ==============================================================================
def load_orders():
    """
    订单表字段（与同事 to_orders 契约一致）：
      CODE / AVIABLED_TIME / SRC_WH / DEST_WH / VESSELVOYAGE / SMIL_LEAVING_TIME / 成本 ...
    """
    wb = openpyxl.load_workbook(F_ORDER, read_only=True, data_only=True)
    ws = wb["Sheet2"]
    hdr = None
    orders = []
    for r in ws.iter_rows(values_only=True):
        if hdr is None:
            hdr = list(r)
            continue
        orders.append(dict(zip(hdr, r)))
    wb.close()

    out = []
    for o in orders:
        out.append({
            "code":   o.get("CODE"),
            "avail":  o.get("AVIABLED_TIME"),
            "src":    str(o.get("SRC_WH") or "").strip(),
            "dest":   str(o.get("DEST_WH") or "").strip(),
            "real_mode": o.get("REAL_MODE"),
            "voyage": o.get("VESSELVOYAGE"),
            "cost":   o.get("成本"),
        })
    return out


# ==============================================================================
# 第 3 步：模型实现 —— 路径型 0-1 整数规划（论文 §7）
# ==============================================================================
def _make_model(orders_w, rcd, cand, want_cost=True, cost_cap=None, want_phi=False):
    """
    构造 PuLP 模型。变量：
        x[(i, rcd)] ∈ {0,1}   订单 i 是否选路径 rcd
        u[i]       ∈ {0,1}   订单 i 是否被弃单（不可分理）

    约束 §7.3 订单完整： Σ_q x_iq + u_i = 1
    """
    prob = pulp.LpProblem("multimodal", pulp.LpMinimize)
    x, u = {}, {}

    for i, od in enumerate(orders_w):
        u[i] = pulp.LpVariable(f"u{i}", cat="Binary")
        for c in cand.get((od["src"], od["dest"]), []):
            x[(i, c)] = pulp.LpVariable(f"x{i}_{c}", cat="Binary")
        # §7.3 每个订单：要么选一条路，要么弃单
        prob += pulp.lpSum(x[(i, c)] for c in cand.get((od["src"], od["dest"]), [])) + u[i] == 1

    if want_cost:
        prob += pulp.lpSum(rcd[c]["cost"] * x[(i, c)] for (i, c) in x)
    if want_phi:  # 最大化铁路承运车位数（取负变最小化）
        prob += -pulp.lpSum(x[(i, c)] for (i, c) in x if rcd[c]["rail_segs"] > 0)
    if cost_cap is not None:
        prob += pulp.lpSum(rcd[c]["cost"] * x[(i, c)] for (i, c) in x) <= cost_cap
    return prob, x, u


def _solve(prob, tl=TIME_LIMIT_S):
    prob.solve(pulp.PULP_CBC_CMD(msg=0, timeLimit=tl, threads=THREADS))
    return prob.status


def lex_three_stage(orders_w, rcd, cand, delta=0.0, tl=TIME_LIMIT_S):
    """
    论文 §7.9.3 的三阶段字典序（+第 4 阶段），而不是大 M 加权。
    （大 M 加权在规模稍大时会因数值问题失败——这是我第一次踩的坑。）

      Z1 = min Σu_i                         最大服务数
      Z2 = min ΣC x    s.t. Σu = Z1         固定服务数后最小成本
      Z3 = max Φ       s.t. Σu=Z1, C ≤ (1+δ)Z2    预算内最大化铁路
      Z4 = min ΣC x    s.t. Σu=Z1, Φ ≥ Φ*, C ≤ (1+δ)Z2   固定铁路后压成本
    """
    n = len(orders_w)
    if n == 0:
        return None

    # ---- 阶段 1 ----
    p1, x1, u1 = _make_model(orders_w, rcd, cand, want_cost=False)
    p1 += pulp.lpSum(u1[i] for i in u1)
    if _solve(p1, tl) != 1:
        return {"stage": "Z1_timeout", "n": n}
    Z1 = int(round(pulp.value(p1.objective)))

    # ---- 阶段 2 ----
    p2, x2, u2 = _make_model(orders_w, rcd, cand, want_cost=True)
    p2 += pulp.lpSum(u2[i] for i in u2) == Z1
    if _solve(p2, tl) != 1:
        return {"stage": "Z2_timeout", "n": n, "Z1": Z1}
    Z2 = pulp.value(p2.objective)

    # ---- 阶段 3 ----
    p3, x3, u3 = _make_model(orders_w, rcd, cand, want_cost=False, want_phi=True,
                             cost_cap=(1 + delta) * Z2 + 1e-4)
    p3 += pulp.lpSum(u3[i] for i in u3) == Z1
    ok3 = _solve(p3, tl) == 1
    phi = int(round(pulp.value(-pulp.value(p3.objective)))) if ok3 else None

    # ---- 阶段 4 ----
    z4 = None
    if phi is not None:
        p4, x4, u4 = _make_model(orders_w, rcd, cand, want_cost=True,
                                 cost_cap=(1 + delta) * Z2 + 1e-4)
        p4 += pulp.lpSum(u4[i] for i in u4) == Z1
        p4 += pulp.lpSum(x4[(i, c)] for (i, c) in x4 if rcd[c]["rail_segs"] > 0) >= phi
        if _solve(p4, tl) == 1:
            z4 = pulp.value(p4.objective)

    served = n - Z1
    return {
        "n": n, "Z1": Z1, "Z2": Z2, "Phi": phi, "Z4": z4,
        "served": served,
        "theta": (phi / served) if (phi is not None and served > 0) else 0.0,
        "delta": delta,
    }


# ==============================================================================
# 第 4 步：贪心基线（同事平台的 F2 口径）
# ==============================================================================
def greedy(orders_w, rcd, cand):
    """
    逐单贪心：每单选成本最低的那条可行路。
    这正是同事 BaselineSolver 的做法，用作对照基线。
    """
    total, rail, served = 0.0, 0, 0
    for od in orders_w:
        cs = cand.get((od["src"], od["dest"]), [])
        if not cs:
            continue
        best = min(cs, key=lambda c: (rcd[c]["cost"], c))
        served += 1
        total += rcd[best]["cost"]
        if rcd[best]["rail_segs"] > 0:
            rail += 1
    return {"served": served, "cost": total, "rail": rail,
            "theta": (rail / served) if served else 0.0}


# ==============================================================================
# 主流程
# ==============================================================================
def main():
    print("=" * 76)
    print("第 1 步：读取数据")
    print("=" * 76)
    rcd, cand = load_routes()
    orders = load_orders()
    print(f"  候选路径池 RCD : {len(rcd)}")
    print(f"  起终点组合      : {len(cand)}")
    print(f"  订单总数        : {len(orders)}")

    # ---- 覆盖率检查 ----
    covered = sum(1 for o in orders if cand.get((o["src"], o["dest"])))
    print(f"  订单→候选池覆盖 : {covered}/{len(orders)} = {covered/len(orders)*100:.2f}%")

    # 每单候选数分布
    dist = collections.Counter(len(cand.get((o["src"], o["dest"]), [])) for o in orders)
    print(f"  每单候选数分布  : {dict(sorted(dist.items()))}")

    # ---- 按自然日分组（时间分解，论文 §10.5）----
    byday = collections.defaultdict(list)
    for o in orders:
        if isinstance(o["avail"], dt.datetime):
            byday[o["avail"].date()].append(o)
    days = sorted(byday)
    print(f"  覆盖天数        : {len(days)}")
    sizes = [len(byday[d]) for d in days]
    print(f"  单日订单数 min/中位/max : {min(sizes)} / {int(statistics.median(sizes))} / {max(sizes)}")

    # ==================================================================
    print()
    print("=" * 76)
    print("第 2 步：68 天逐日求解 —— 贪心 vs 精确解（三阶段字典序）")
    print("=" * 76)
    results = []
    ok_days, timeout_days = [], []
    for d in days:
        w = byday[d]
        g = greedy(w, rcd, cand)
        r = lex_three_stage(w, rcd, cand, delta=0.0)

        rec = {
            "date": str(d), "n": len(w),
            "greedy_cost": g["cost"], "greedy_rail": g["rail"],
            "Z1": r.get("Z1"), "Z2": r.get("Z2"),
            "Phi": r.get("Phi"), "theta": r.get("theta"),
            "status": r.get("stage", "ok"),
        }
        results.append(rec)
        if r.get("Z2") is not None and r.get("stage") is None:
            ok_days.append(rec)
        else:
            timeout_days.append(rec)
        flag = "OK " if rec["status"] == "ok" else "TO "
        print(f"  {d} {flag} n={len(w):>5}  贪心=¥{g['cost']:>12,.0f}  "
              f"精确={('¥%.0f' % r['Z2']) if r.get('Z2') is not None else '—':>13}  "
              f"Φ={r.get('Phi')}")

    # ---- 汇总 ----
    print()
    print("-" * 76)
    print("规模分界统计：")
    print(f"  60s 内解出 : {len(ok_days)}/{len(days)} 天")
    if ok_days:
        print(f"  解出最大规模 : {max(r['n'] for r in ok_days)} 单")
    if timeout_days:
        print(f"  超时最小规模 : {min(r['n'] for r in timeout_days)} 单")

    diffs = [r["greedy_cost"] - r["Z2"] for r in ok_days]
    total_greedy = sum(r["greedy_cost"] for r in results)
    print(f"  全量贪心总成本 : ¥{total_greedy:,.2f}")
    if diffs:
        print(f"  精确 vs 贪心   : 平均差 ¥{statistics.mean(diffs):.4f}，最大差 ¥{max(diffs):.4f}")

    # ==================================================================
    print()
    print("=" * 76)
    print("第 3 步：δ 前沿（成本容忍带 — 铁路占比），两个代表日期")
    print("=" * 76)
    frontier = {}
    for target_date in ["2026-08-18", "2026-09-01"]:
        d = dt.date.fromisoformat(target_date)
        if d not in byday:
            print(f"  {target_date} 无数据，跳过")
            continue
        w = byday[d]
        print(f"\n  {target_date}（{len(w)} 单）")
        rows = []
        for delta in [0, 0.02, 0.05, 0.10, 0.20]:
            r = lex_three_stage(w, rcd, cand, delta=delta)
            if r and r.get("Phi") is not None:
                rows.append(r)
                print(f"    δ={delta:<5} 成本=¥{r['Z2']:>12,.0f}  Φ={r['Phi']:>4}  "
                      f"θ={r['theta']*100:>5.1f}%  Z4=¥{(r['Z4'] or 0):>12,.0f}")
            else:
                print(f"    δ={delta:<5} 求解失败/超时")
        frontier[target_date] = rows

    # ==================================================================
    # 落盘
    json.dump({"daily": results, "frontier": frontier},
              open(os.path.join(OUT_DIR, "result_all.json"), "w"),
              ensure_ascii=False, indent=1, default=str)
    pickle.dump({"rcd": rcd, "cand": cand, "orders": orders},
                open(os.path.join(OUT_DIR, "data.pkl"), "wb"))

    print()
    print("=" * 76)
    print(f"完成。结果已写入 {OUT_DIR}")
    print("  result_all.json  逐日结果 + δ前沿")
    print("  data.pkl         预处理后的候选池与订单（供后续复用）")
    print("=" * 76)


if __name__ == "__main__":
    main()
