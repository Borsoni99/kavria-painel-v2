"""Dados da TV multicanal.

Mercado Livre: AO VIVO do painel v1 (mês, hoje, dia a dia, últimas vendas, Ads) — a Jodda chega com
até 2 h de atraso, não vê cancelamentos e soma o frete pago pelo comprador ao faturamento.
Shopee, TikTok Shop e Amazon: os pedidos da Jodda guardados aqui (lucro antes do Ads) e o Ads dela.
Se o painel v1 não responder, tudo volta para os números da Jodda (resumos do mês e de hoje).
Produtos com maior lucro: pedidos da Jodda dos 4 canais (o v1 não expõe lucro por produto) − Ads do produto.
Projeção do mês: a mesma fórmula do painel v1 (realizado + média dos dias completos × dias restantes).
Valores em centavos (_c) e pontos-base (_bp).
"""
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import TZ
from app.models import JoddaSnapshot, MonthlyGoal, OrderLine, Setting
from app.utils import month_key, to_cents

ML = "Mercado Livre"
CHANNELS = [ML, "Shopee", "Amazon", "Tiktok Shop"]
ADS_KEYS = {ML: "ml", "Shopee": "shopee", "Amazon": "amazon"}  # chaves de vendas/resumo → ads
DEFAULT_SETTINGS = {
    "margin_green_bp": 2000, "margin_yellow_bp": 1000,
    "sound_enabled": True, "sound_threshold_c": 10000, "sound_volume": 80,
}
APPROVED = "Aprovado"
V1_MAX_AGE_S = 300  # o v1 é lido a cada 30 s; mais velho que isso, considera fora do ar
FEED_SIZE = 6
TOP_PRODUTOS = 5


def bp(num: float | None, den: float | None) -> int | None:
    return round(num * 10000 / den) if num is not None and den else None


def pct_bp(value) -> int | None:
    return None if value is None else round(float(value) * 100)


async def get_settings_row(session: AsyncSession) -> dict:
    row = await session.get(Setting, "dashboard")
    return {**DEFAULT_SETTINGS, **((row.value if row else None) or {})}


async def _snap(session: AsyncSession, key: str) -> tuple[dict | None, str | None]:
    row = await session.get(JoddaSnapshot, key)
    return (row.data, row.fetched_at.isoformat()) if row else (None, None)


def _month_bounds(today: date) -> tuple[date, date]:
    first = today.replace(day=1)
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return first, nxt - timedelta(days=1)


def projection(first: date, last: date, today: date, daily_c: dict[date, int], realized_c: int) -> int | None:
    """Igual ao painel v1: realizado + média dos dias completos do mês × dias que faltam depois de hoje."""
    complete = [first + timedelta(days=i) for i in range((today - first).days)]
    if not complete:
        return None
    avg = sum(daily_c.get(d, 0) for d in complete) / len(complete)
    return round(realized_c + avg * (last - today).days)


def _new_channel() -> dict:
    return {"faturamento_c": 0, "lucro_c": 0, "pedidos": set(), "hoje_c": 0, "hoje_lucro_c": 0,
            "hoje_pedidos": set(), "imposto_c": 0}


def produtos_lucro(lines: list[OrderLine], first: date, last: date, ads_prod: dict | None,
                   ads_ml_c: int | None) -> list[dict]:
    """Produtos (SKU, todos os canais somados) com maior lucro no mês, já descontado o Ads de cada um.

    O Ads por produto é o da Jodda, que só fecha no dia seguinte. Com o gasto ao vivo do ML (ads_ml_c), o
    que falta (o gasto de hoje) é dividido entre os produtos na proporção do que cada um gastou no mês."""
    prod: dict[str, dict] = {}
    for ln in lines:
        if ln.status != APPROVED or not first <= ln.day <= last:
            continue
        p = prod.setdefault(ln.sku, {"faturamento_c": 0, "lucro_antes_c": 0, "unidades": 0, "nomes": Counter()})
        p["faturamento_c"] += ln.total_c
        p["lucro_antes_c"] += ln.lucro_c
        p["unidades"] += ln.quantidade
        p["nomes"][ln.descricao or ln.sku] += 1

    data = ads_prod or {}
    if (data.get("periodo") or {}).get("start_date") != first.isoformat():
        data = {}  # resumo do mês passado (virada do mês)
    spend = {r["chave"]: to_cents(r.get("gasto")) or 0 for r in data.get("linhas") or []}
    total = sum(spend.values())
    gasto_ml = next((to_cents(m.get("gasto")) or 0 for m in (data.get("totais") or {}).get("por_marketplace") or []
                     if m["marketplace"] == ML), 0)
    falta = max(0, ads_ml_c - gasto_ml) if ads_ml_c is not None and gasto_ml else 0

    out = []
    for sku, p in prod.items():
        gasto = spend.get(sku, 0)
        ads_c = gasto + (round(falta * gasto / total) if total else 0)
        lucro = p["lucro_antes_c"] - ads_c
        out.append({"sku": sku, "descricao": p["nomes"].most_common(1)[0][0], "unidades": p["unidades"],
                    "faturamento_c": p["faturamento_c"], "lucro_antes_ads_c": p["lucro_antes_c"], "ads_c": ads_c,
                    "lucro_c": lucro, "margem_bp": bp(lucro, p["faturamento_c"])})
    out.sort(key=lambda p: -p["lucro_c"])
    return out[:TOP_PRODUTOS]


async def tv_data(session: AsyncSession, now: datetime) -> dict:
    today = now.astimezone(TZ).date()
    first, last = _month_bounds(today)
    settings = await get_settings_row(session)
    goal = await session.get(MonthlyGoal, month_key(first))
    goal_c = goal.goal_c if goal else None

    mes, mes_at = await _snap(session, "vendas_mes")
    hoje_s, _ = await _snap(session, "vendas_hoje")
    ads, _ = await _snap(session, "ads_mes")
    v1, v1_at = await _snap(session, "v1")
    fresh = v1_at and (now - datetime.fromisoformat(v1_at)).total_seconds() < V1_MAX_AGE_S
    live = v1 if v1 and v1.get("month") == month_key(first) and fresh else None
    live_ads = live["ads"] if live and (live.get("ads") or {}).get("disponivel") else None

    # --- pedidos guardados (Jodda): canal, dia, feed. Com o v1 no ar, o ML sai daqui. ----------------
    since = min(first, today - timedelta(days=29))
    lines = list((await session.execute(
        select(OrderLine).where(OrderLine.day >= since).order_by(OrderLine.sale_ts))).scalars())
    ads_prod, _ = await _snap(session, "ads_produto")
    top = produtos_lucro(lines, first, last, ads_prod, live_ads["investimento_c"] if live_ads else None)
    if live:
        lines = [ln for ln in lines if ln.marketplace != ML]
    by_ch = {c: _new_channel() for c in CHANNELS}
    daily = defaultdict(lambda: defaultdict(int))
    daily_lucro = defaultdict(int)
    cancel_month = 0
    for ln in lines:
        if ln.status != APPROVED:
            if first <= ln.day <= last:
                cancel_month += 1
            continue
        daily[ln.day][ln.marketplace] += ln.total_c
        daily_lucro[ln.day] += ln.lucro_c
        if first <= ln.day <= last:
            ch = by_ch.setdefault(ln.marketplace, _new_channel())
            ch["faturamento_c"] += ln.total_c
            ch["lucro_c"] += ln.lucro_c
            ch["imposto_c"] += ln.imposto_c
            ch["pedidos"].add(ln.order_key)
            if ln.day == today:
                ch["hoje_c"] += ln.total_c
                ch["hoje_lucro_c"] += ln.lucro_c
                ch["hoje_pedidos"].add(ln.order_key)
    counts = {name: (len(c["pedidos"]), len(c["hoje_pedidos"])) for name, c in by_ch.items()}

    if live:  # Mercado Livre do painel v1
        t, h = live["totals"], live["hoje"]
        ml = by_ch[ML]
        ml.update(faturamento_c=t["bruto_c"], lucro_c=t["lucro_c"], imposto_c=t["imposto_c"],
                  hoje_c=h["bruto_c"], hoje_lucro_c=h["lucro_c"])
        counts[ML] = (t["vendas"], h["vendas"])
        cancel_month += t["canceladas"]
        days = {r["day"]: r for r in live.get("rolling") or []}
        days.update({r["day"]: r for r in live.get("daily") or []})
        for key, r in days.items():
            d = date.fromisoformat(key)
            daily[d][ML] = r["bruto_c"]
            daily_lucro[d] += r["lucro_c"]

    ads_by_mk = {m["marketplace"]: dict(m) for m in ((ads or {}).get("totais") or {}).get("por_marketplace") or []}
    jodda_ml_c = to_cents((ads_by_mk.get(ML) or {}).get("gasto")) or 0
    jodda_ml_rev_c = to_cents((ads_by_mk.get(ML) or {}).get("receita_ads")) or 0
    # O gasto por canal vem de vendas/resumo: ele inclui o que a Jodda não consegue ligar a um produto (na
    # Shopee, "nao_atribuido"), que falta em ads/resumo. Assim o card de Ads bate com o Ads descontado do lucro.
    for name, key in ADS_KEYS.items():
        if ((mes or {}).get("ads") or {}).get(key) is not None:
            ads_by_mk.setdefault(name, {"marketplace": name})["gasto"] = mes["ads"][key]
    if live_ads:
        ads_by_mk.setdefault(ML, {"marketplace": ML})["gasto"] = live_ads["investimento_c"] / 100
    month_total = sum(c["faturamento_c"] for c in by_ch.values())
    channels = []
    for name, c in by_ch.items():
        a = ads_by_mk.get(name) or {}
        channels.append({
            "marketplace": name,
            "faturamento_c": c["faturamento_c"],
            "pedidos": counts[name][0],
            "lucro_c": c["lucro_c"],
            "margem_bp": bp(c["lucro_c"], c["faturamento_c"]),
            "participacao_bp": bp(c["faturamento_c"], month_total),
            "hoje_c": c["hoje_c"],
            "hoje_pedidos": counts[name][1],
            "ads_c": to_cents(a.get("gasto")) or 0,
            "fonte": "ao vivo" if name == ML and live else "jodda",
        })
    channels.sort(key=lambda c: (CHANNELS.index(c["marketplace"]) if c["marketplace"] in CHANNELS else 99))

    rolling = []
    for i in range(29, -1, -1):
        d = today - timedelta(days=i)
        per = daily.get(d, {})
        rolling.append({"day": d.isoformat(), "total_c": sum(per.values()), "lucro_c": daily_lucro.get(d, 0),
                        "por_canal": {c: per.get(c, 0) for c in CHANNELS}})

    # --- últimas vendas: pedidos da Jodda (itens agrupados) + ML do painel v1 -------------------------
    feed, seen = [], set()
    for ln in reversed(lines):
        if ln.status != APPROVED or (ln.marketplace, ln.order_key) in seen:
            continue
        seen.add((ln.marketplace, ln.order_key))
        same = [x for x in lines if x.marketplace == ln.marketplace and x.order_key == ln.order_key and x.status == APPROVED]
        total = sum(x.total_c for x in same)
        lucro = sum(x.lucro_c for x in same)
        feed.append({
            "order_id": f"{ln.marketplace}:{ln.order_key}", "grupo": f"{ln.marketplace}:{ln.order_key}",
            "ts": ln.sale_ts.astimezone(TZ).isoformat(), "marketplace": ln.marketplace,
            "title": ln.descricao, "sku": ln.sku, "qtd": sum(x.quantidade for x in same),
            "bruto_c": total, "lucro_c": lucro, "margem_bp": bp(lucro, total), "logistic_type": ln.logistica,
        })
        if len(feed) >= FEED_SIZE:
            break
    if live:
        for f in live.get("feed") or []:
            if f.get("ts"):
                feed.append({**f, "order_id": f"{ML}:{f.get('order_id')}", "grupo": f"{ML}:{f.get('grupo') or f.get('order_id')}",
                             "marketplace": ML})
        feed.sort(key=lambda f: datetime.fromisoformat(f["ts"]), reverse=True)
        feed = feed[:FEED_SIZE]

    # --- KPIs do mês --------------------------------------------------------------------------------
    m = mes or {}
    ads_m = m.get("ads") or {}
    jodda_ads_c = sum(to_cents(ads_m.get(k)) or 0 for k in ("ml", "shopee", "amazon"))
    ml_ads_c = live_ads["investimento_c"] if live_ads else (to_cents(ads_m.get("ml")) or 0)
    ads_c = jodda_ads_c - (to_cents(ads_m.get("ml")) or 0) + ml_ads_c
    pedidos_mes = sum(n for n, _ in counts.values())
    if live or not mes:
        # Soma dos canais (ML do v1 + pedidos da Jodda dos demais)
        fat_c = month_total
        lucro_antes_c = sum(c["lucro_c"] for c in by_ch.values())
        totals = {
            "faturamento_c": fat_c, "pedidos": pedidos_mes,
            "ticket_medio_c": fat_c // pedidos_mes if pedidos_mes else None,
            "unidades": None,
            "margem_bp": bp(lucro_antes_c, fat_c),
            "imposto_c": sum(c["imposto_c"] for c in by_ch.values()),
        }
    else:
        # v1 fora do ar: os resumos da Jodda (lucro dela já vem com o Ads até ontem descontado)
        fat_c = to_cents(m.get("faturamento")) or 0
        lucro_antes_c = (to_cents(m.get("lucro")) or 0) + jodda_ads_c
        totals = {
            "faturamento_c": fat_c, "pedidos": m.get("pedidos", pedidos_mes),
            "ticket_medio_c": to_cents(m.get("ticket_medio")), "unidades": m.get("unidades"),
            "margem_bp": pct_bp(m.get("margem_pct")),
            "imposto_c": to_cents(m.get("imposto")),
        }
    lucro_c = lucro_antes_c - ads_c
    totals.update({
        "lucro_c": lucro_c,  # com Ads
        "lucro_antes_ads_c": lucro_antes_c,
        "margem_pos_ads_bp": bp(lucro_c, fat_c),
        "cancelados_mes": cancel_month,
    })

    month_daily = {d: sum(per.values()) for d, per in daily.items() if first <= d <= last}
    proj_c = projection(first, last, today, month_daily, totals["faturamento_c"])
    dias_restantes = (last - today).days + 1
    goal_block = {
        "goal_c": goal_c,
        "atingido_bp": bp(totals["faturamento_c"], goal_c),
        "projecao_c": proj_c,
        "projecao_bp": bp(proj_c, goal_c),
        "falta_por_dia_c": (max(0, goal_c - totals["faturamento_c"]) // dias_restantes) if goal_c and dias_restantes else None,
        "dias_restantes": dias_restantes,
    }

    if live or not hoje_s:
        bruto = sum(c["hoje_c"] for c in by_ch.values())
        vendas = sum(n for _, n in counts.values())
        lucro_h = sum(c["hoje_lucro_c"] for c in by_ch.values())
        hoje = {"bruto_c": bruto, "vendas": vendas, "ticket_medio_c": bruto // vendas if vendas else None,
                "lucro_c": lucro_h, "margem_bp": bp(lucro_h, bruto)}
    else:
        h = hoje_s
        hoje = {
            "bruto_c": to_cents(h.get("faturamento")) or 0,
            "vendas": h.get("pedidos", 0),
            "ticket_medio_c": to_cents(h.get("ticket_medio")),
            "lucro_c": to_cents(h.get("lucro")) or 0,
            "margem_bp": pct_bp(h.get("margem_pct")) if h.get("faturamento") else None,
        }

    at = (ads or {}).get("totais") or {}
    if ads and not ads_m:  # sem o resumo de vendas, só resta o total de ads/resumo
        invest_c = (to_cents(at.get("gasto_total")) or 0) - (jodda_ml_c if live_ads else 0) + (ml_ads_c if live_ads else 0)
    else:
        invest_c = ads_c
    receita_c = to_cents(at.get("receita_ads_total"))
    if live_ads and live_ads.get("receita_ads_c") is not None:
        receita_c = (receita_c or 0) - jodda_ml_rev_c + int(live_ads["receita_ads_c"])
    ads_block = {
        "disponivel": bool(ads) or bool(live_ads),
        "fonte_ml": "ao vivo" if live_ads else "jodda",
        "investimento_c": invest_c,
        "receita_ads_c": receita_c,
        "acos_bp": bp(invest_c, receita_c),
        "roas_x100": round(receita_c * 100 / invest_c) if receita_c and invest_c else None,
        "tacos_bp": bp(invest_c, totals["faturamento_c"]),
        "por_canal": [{"marketplace": k, "gasto_c": to_cents(v.get("gasto")) or 0} for k, v in ads_by_mk.items() if v.get("gasto")],
    }
    return {
        "month": month_key(first), "today": today.isoformat(), "settings": settings,
        "fonte_ml": "ao vivo" if live else "jodda",
        "totals": totals, "goal": goal_block, "hoje": hoje, "ads": ads_block,
        "channels": channels, "rolling": rolling, "feed": feed,
        "produtos_lucro": top,
        "avisos": m.get("avisos") or [], "summary_at": mes_at,
    }
