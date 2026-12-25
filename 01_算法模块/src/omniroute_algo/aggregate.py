"""聚合降维求解封装（纯 Python，零侵入现有 `scheduler.py`）。

思路：
  1. 按影响路线、时间窗、池占用、停车费的关键业务维度（源仓/城市、目的仓/城市、
     可发运日、16:00 截单标识、船离港日、集港日、候选路线签名）聚合完全同质订单；
  2. 为防止大组被强制整包塞入同一路线/日期（`scheduler.py` 不可拆单），按 `chunk_size`
     切分成代理批量单（`quantity = sum(qty)`）；
  3. 复用现有 `solve_schedule(...)` 求解代理单；
  4. 按 `Decimal` 精确回填每张原始订单的费用与分摊（尾差归末单，保证合计与代理单严丝合缝），
     并按每张原始订单自身的 `smil_leaving_time` 复核 `status / deadline / late_hours / late_penalty`。
"""
from __future__ import annotations

import time as _time
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Mapping, Sequence

from . import reasons
from .entities import Order, Route
from .scheduler import (
    ResourceBook,
    ScheduleItem,
    SchedulePolicy,
    ScheduleResult,
    STATUS_LATE,
    STATUS_ON_TIME,
    STATUS_UNASSIGNED,
    _stats,
    solve_schedule,
)
from .timewindow import resolve_window

ZERO = Decimal("0")
MONEY_Q = Decimal("0.0001")


def _split_decimal(total: Decimal, weights: Sequence[Decimal], quant: Decimal = MONEY_Q) -> list[Decimal]:
    """按权重将 Decimal 总额精确拆分；尾差落到最后一项，确保 sum(out) == total。"""
    n = len(weights)
    if n == 0:
        return []
    if n == 1:
        return [total]
    w_sum = sum(weights, ZERO)
    if w_sum <= ZERO:
        return [total if i == n - 1 else ZERO for i in range(n)]
    out: list[Decimal] = []
    used = ZERO
    for i in range(n - 1):
        share = (total * weights[i] / w_sum).quantize(quant, rounding=ROUND_HALF_UP)
        out.append(share)
        used += share
    out.append(total - used)
    return out


def _split_float(total: float, weights: Sequence[float]) -> list[float]:
    n = len(weights)
    if n == 0:
        return []
    if n == 1:
        return [total]
    w_sum = sum(weights)
    if w_sum <= 0.0:
        return [total if i == n - 1 else 0.0 for i in range(n)]
    return [total * (w / w_sum) for w in weights]


def _order_key(order: Order, routes: Sequence[Route], policy: SchedulePolicy) -> tuple:
    av = order.available_time
    sm = order.smil_leaving_time
    en = order.requestentrytime
    cutoff = int(policy.late_cutoff_hour)
    return (
        order.src_wh or "",
        order.src_city or "",
        order.dest_wh or "",
        order.dest_city or "",
        av.date() if av is not None else None,
        (av.hour >= cutoff) if av is not None else False,
        sm.date() if sm is not None else None,
        en.date() if en is not None else None,
        tuple(sorted(r.rcd for r in routes)),
    )


def aggregate_order_routes(
    order_routes: Sequence[tuple[Order, Sequence[Route]]],
    *,
    policy: SchedulePolicy | None = None,
    chunk_size: int = 20,
) -> tuple[list[tuple[Order, list[Route]]], dict[str, list[Order]], int]:
    """将订单聚合切块为代理单。

    返回：`(proxy_order_routes, members_map, group_count)`。
    """
    policy = policy or SchedulePolicy()
    cs = max(1, int(chunk_size))
    if cs <= 1:
        pairs = [(o, list(rs)) for o, rs in order_routes]
        return pairs, {o.order_code: [o] for o, _ in pairs}, len(pairs)

    groups: dict[tuple, list[tuple[Order, list[Route]]]] = defaultdict(list)
    passthrough: list[tuple[Order, list[Route]]] = []
    members_map: dict[str, list[Order]] = {}

    for order, routes in order_routes:
        rlist = list(routes)
        if not rlist:
            # 无线路订单不参与聚合，原样透传以便精确追溯 NO_ROUTE 单号
            passthrough.append((order, rlist))
            members_map[order.order_code] = [order]
            continue
        k = _order_key(order, rlist, policy)
        groups[k].append((order, rlist))

    agg_pairs: list[tuple[Order, list[Route]]] = []
    for g_idx, members in enumerate(groups.values()):
        routes = members[0][1]
        # 按可发运时间、单号稳定排序，保证结果可复现
        members.sort(key=lambda pair: (
            pair[0].available_time or pair[0].smil_leaving_time or 0,
            pair[0].order_code,
        ))
        for c_idx in range(0, len(members), cs):
            chunk = members[c_idx:c_idx + cs]
            if len(chunk) == 1:
                o = chunk[0][0]
                agg_pairs.append((o, routes))
                members_map[o.order_code] = [o]
                continue
            orig_orders = [o for o, _ in chunk]
            rep = orig_orders[0]
            # 保守取最早可发运？不，同日且同截单标识下取最晚可发运不会提前；
            # 离港时间取最早，避免掩盖组内实际会迟到的订单。
            av_vals = [o.available_time for o in orig_orders if o.available_time is not None]
            sm_vals = [o.smil_leaving_time for o in orig_orders if o.smil_leaving_time is not None]
            total_qty = sum(float(o.quantity or 1.0) for o in orig_orders)
            pcode = f"__AGG_{g_idx}_{c_idx // cs}"
            proxy = replace(
                rep,
                order_code=pcode,
                available_time=max(av_vals) if av_vals else rep.available_time,
                smil_leaving_time=min(sm_vals) if sm_vals else rep.smil_leaving_time,
                quantity=total_qty,
            )
            agg_pairs.append((proxy, routes))
            members_map[pcode] = orig_orders

    agg_pairs.extend(passthrough)
    return agg_pairs, members_map, len(groups) + len(passthrough)


def expand_schedule_items(
    proxy_items: Sequence[ScheduleItem],
    members_map: Mapping[str, Sequence[Order]],
    *,
    policy: SchedulePolicy | None = None,
) -> list[ScheduleItem]:
    """将代理单结果按 Decimal 精确拆分回原始逐单，并复核每单自身时间窗与迟到罚金。"""
    policy = policy or SchedulePolicy()
    out: list[ScheduleItem] = []

    for it in proxy_items:
        chunk = members_map.get(it.order_code)
        if not chunk:
            out.append(it)
            continue
        if len(chunk) == 1 and chunk[0].order_code == it.order_code:
            out.append(it)
            continue

        q_floats = [float(o.quantity or 1.0) for o in chunk]
        q_decs = [Decimal(str(q)) for q in q_floats]

        freights = _split_decimal(it.freight, q_decs)
        holdings = _split_decimal(it.holding_cost, q_decs)
        congestions = _split_decimal(it.congestion_cost, q_decs)
        over_caps = _split_float(it.overflow_capacity, q_floats)
        over_stos = _split_float(it.overflow_storage, q_floats)
        over_pens = [
            (
                Decimal(str(round(over_caps[i], 4))) * policy.capacity_overflow_penalty
                + Decimal(str(round(over_stos[i], 4))) * policy.storage_overflow_penalty
            )
            if (over_caps[i] > 1e-9 or over_stos[i] > 1e-9) else ZERO
            for i in range(len(chunk))
        ]

        is_assigned = it.status in (STATUS_ON_TIME, STATUS_LATE) and it.arrival is not None
        for idx, o in enumerate(chunk):
            status = it.status
            deadline = it.deadline
            late_hours = it.late_hours
            late_pen = it.late_penalty
            item_reasons = list(it.reasons)
            class_reasons = list(it.class_reasons)

            if is_assigned:
                w = resolve_window(
                    o,
                    hard=False,
                    mode=policy.deadline_mode,
                    cutoff_hour=policy.late_cutoff_hour,
                    shift_hours=policy.late_shift_hours,
                )
                deadline = w.deadline
                item_dispatch = it.dispatch
                item_arrival = it.arrival
                item_shifted = it.shifted_days
                if w.dispatch is not None and it.dispatch is not None:
                    day_diff = (it.dispatch.date() - w.dispatch.date()).days
                    if day_diff >= 0:
                        # 平移整天差：保留该单自身的最早可发运时刻（时分秒），不借用代理单/其他单的时刻
                        item_dispatch = w.dispatch + timedelta(days=day_diff)
                        if item_arrival is not None:
                            item_arrival = it.arrival + (item_dispatch - it.dispatch)
                        item_shifted = day_diff
                if deadline is not None and item_arrival > deadline:
                    status = STATUS_LATE
                    late_hours = max(0.0, (item_arrival - deadline).total_seconds() / 3600.0)
                    late_pen = (
                        policy.late_order_penalty
                        + Decimal(str(round(late_hours, 4))) * policy.late_hour_penalty
                    )
                    if reasons.LATE_DEADLINE not in item_reasons and reasons.SAILING_PASSED not in item_reasons:
                        item_reasons.append(reasons.LATE_DEADLINE)
                    if "LATE" not in class_reasons:
                        class_reasons.append("LATE")
                else:
                    status = STATUS_ON_TIME
                    late_hours = 0.0
                    late_pen = ZERO
                    item_reasons = [
                        r for r in item_reasons
                        if r not in (reasons.LATE_DEADLINE, reasons.SAILING_PASSED)
                    ]
                    class_reasons = [r for r in class_reasons if r != "LATE"]

                # 按回填后的真实超容/迟到刷新 category
                if over_caps[idx] > 1e-9 or over_stos[idx] > 1e-9 or status == STATUS_LATE:
                    category = "NON_TRANSPORTABLE"
                else:
                    category = "TRANSPORTABLE"
            elif status == STATUS_UNASSIGNED:
                late_hours = 0.0
                late_pen = ZERO
                category = "UNASSIGNED"
            else:
                category = it.category

            # 每单自身停车（待装）天数与停车费：按该单自身 arrival / requestentrytime 复算，
            # 不能直接均摊代理单的 holding_cost（各单到港日/集港日可能不同）。
            if is_assigned and item_arrival is not None:
                hold_ref = (o.requestentrytime
                            if (getattr(policy, "holding_mode", "entry") == "entry"
                                and getattr(o, "requestentrytime", None) is not None)
                            else deadline)
                if hold_ref is not None and item_arrival < hold_ref:
                    holding_days = max(0, (hold_ref.date() - item_arrival.date()).days)
                else:
                    holding_days = 0
                holding_cost = policy.holding_per_day * Decimal(holding_days) * q_decs[idx]
            else:
                holding_days = 0
                holding_cost = ZERO
            total_cost = freights[idx] + holding_cost + congestions[idx] + late_pen + over_pens[idx]
            q_sum = sum(q_floats)
            ratio = (q_floats[idx] / q_sum) if q_sum > 0.0 else 0.0
            scaled_usage = tuple(
                {**u, "qty": float(u["qty"]) * ratio}
                for u in (it.usage or ())
            )
            out.append(replace(
                it,
                order_code=o.order_code,
                quantity=q_floats[idx],
                status=status,
                dispatch=item_dispatch if is_assigned else it.dispatch,
                arrival=item_arrival if is_assigned else it.arrival,
                shifted_days=item_shifted if is_assigned else it.shifted_days,
                deadline=deadline,
                late_hours=late_hours,
                freight=freights[idx],
                holding_days=holding_days,
                holding_cost=holding_cost,
                congestion_cost=congestions[idx],
                late_penalty=late_pen,
                overflow_capacity=over_caps[idx],
                overflow_storage=over_stos[idx],
                overflow_penalty=over_pens[idx],
                total_cost=total_cost,
                usage=scaled_usage,
                reasons=tuple(item_reasons),
                class_reasons=tuple(class_reasons),
                category=category,
            ))

    return out


def solve_schedule_aggregated(
    order_routes: Sequence[tuple[Order, Sequence[Route]]],
    policy: SchedulePolicy | None = None,
    limits: Mapping | None = None,
    *,
    chunk_size: int = 20,
    blocks=None,
    book: ResourceBook | None = None,
    workers: int | None = None,
    verify: bool = False,
    verify_expect_rail_legs: int | None = None,
) -> ScheduleResult:
    """聚合降维求解入口：支持 `chunk_size` 配置，内部复用 `solve_schedule`。"""
    t0 = _time.perf_counter()
    policy = policy or SchedulePolicy()
    cs = max(1, int(chunk_size))

    if cs <= 1:
        res = solve_schedule(
            order_routes, policy=policy, limits=limits, blocks=blocks,
            book=book, workers=workers, verify=verify,
            verify_expect_rail_legs=verify_expect_rail_legs, chunk_size=1,
        )
        res.stats["aggregation"] = {
            "enabled": False,
            "chunk_size": 1,
            "original_orders": len(order_routes),
            "proxy_orders": len(order_routes),
            "groups": len(order_routes),
            "compression_ratio": 1.0,
        }
        return res

    t_agg = _time.perf_counter()
    agg_pairs, members_map, group_count = aggregate_order_routes(
        order_routes, policy=policy, chunk_size=cs
    )
    agg_s = _time.perf_counter() - t_agg

    t_solve = _time.perf_counter()
    proxy_res = solve_schedule(
        agg_pairs, policy=policy, limits=limits, blocks=blocks,
        book=book, workers=workers, verify=False, chunk_size=1,
    )
    solve_s = _time.perf_counter() - t_solve

    t_exp = _time.perf_counter()
    expanded_items = expand_schedule_items(proxy_res.items, members_map, policy=policy)
    exp_s = _time.perf_counter() - t_exp

    total_s = _time.perf_counter() - t0
    _KEEP_META = (
        "solver", "trial", "trials", "improve_accepted", "widen_fixed",
        "slot_over", "reserve_rigid", "reserve_slots", "candidate_trim",
        "lean_options", "fast_path", "parallel_trials", "weights",
        "no_route_orders", "no_route_od_count", "no_route_od", "road_fallback",
    )
    extra = {k: proxy_res.stats[k] for k in _KEEP_META if k in proxy_res.stats}
    extra["aggregation"] = {
        "enabled": True,
        "chunk_size": cs,
        "original_orders": len(order_routes),
        "proxy_orders": len(agg_pairs),
        "groups": group_count,
        "compression_ratio": round(len(order_routes) / max(1, len(agg_pairs)), 2),
        "agg_elapsed_s": round(agg_s, 3),
        "solve_elapsed_s": round(solve_s, 3),
        "expand_elapsed_s": round(exp_s, 3),
    }
    stats = _stats(expanded_items, total_s, extra)
    result = ScheduleResult(
        items=expanded_items,
        data_gaps=proxy_res.data_gaps,
        fallbacks=proxy_res.fallbacks,
        stats=stats,
        policy=policy,
        elapsed_s=total_s,
        trims=proxy_res.trims,
    )
    if verify:
        from .verify import verify_schedule
        base_book = book or (ResourceBook.from_limits(limits) if limits is not None else None)
        rep = verify_schedule(
            result, order_routes, limits=limits,
            book=base_book, policy=policy,
            expect_rail_legs=verify_expect_rail_legs,
        )
        result = replace(result, verify_report=rep)
        stats["verify"] = {
            "ok": rep.ok,
            "error_count": len(rep.errors),
            "warn_count": len(rep.warnings),
            "elapsed_s": round(rep.elapsed_s, 3),
        }
    return result
