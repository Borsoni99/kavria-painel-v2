"""Vendas da Shopee com o Ads rateado, para a tela "Margem por venda (com Ads)" do painel v1.

Mesma regra do Mercado Livre no v1: o gasto do anúncio de um produto num dia é rateado entre as vendas
daquele produto no mesmo dia, proporcional ao valor de cada uma. O que não cai em venda nenhuma (dia sem
venda do produto, ou gasto que a Jodda não liga a um produto) é informado à parte.
As linhas saem no formato da tela do v1 (AdsSaleRow).
"""
from collections import defaultdict
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import TZ
from app.models import JoddaSnapshot, OrderLine

SHOPEE = "Shopee"
ADS_DAY_PREFIX = "ads_shopee:"  # jodda_snapshots: um registro por dia {"sku": {sku: centavos}, "sem_produto_c": n}


def _split(total: int, weights: list[int]) -> list[int]:
    """Divide centavos na proporção dos pesos; a soma é sempre o total."""
    base = sum(weights)
    if not base:
        weights, base = [1] * len(weights), len(weights)
    parts = [total * w // base for w in weights]
    rest = sorted(range(len(weights)), key=lambda i: -(total * weights[i] % base))
    for i in rest[:total - sum(parts)]:
        parts[i] += 1
    return parts


def _bp(num: int, den: int) -> int | None:
    return round(num * 10000 / den) if den else None


async def shopee_sales(session: AsyncSession, d_from: date, d_to: date) -> dict:
    lines = list((await session.execute(select(OrderLine).where(
        OrderLine.marketplace == SHOPEE, OrderLine.day >= d_from, OrderLine.day <= d_to,
    ).order_by(OrderLine.sale_ts.desc(), OrderLine.id))).scalars())
    ads_days = {row.key[len(ADS_DAY_PREFIX):]: row.data for row in (await session.execute(select(JoddaSnapshot).where(
        JoddaSnapshot.key >= ADS_DAY_PREFIX + d_from.isoformat(),
        JoddaSnapshot.key <= ADS_DAY_PREFIX + d_to.isoformat()))).scalars()}

    groups: dict[tuple, list[OrderLine]] = defaultdict(list)
    orders: dict[str, list[OrderLine]] = defaultdict(list)
    for ln in lines:
        orders[ln.order_key].append(ln)
        if ln.status == "Aprovado":
            groups[(ln.sku, ln.day.isoformat())].append(ln)

    ads: dict[int, int] = {}
    sem_venda = 0
    for day, data in ads_days.items():
        sem_venda += data.get("sem_produto_c") or 0
        for sku, cost in (data.get("sku") or {}).items():
            sales = groups.get((sku, day))
            if not sales:
                sem_venda += cost
                continue
            for ln, part in zip(sales, _split(cost, [x.total_c for x in sales])):
                ads[ln.id] = part

    rows = []
    for key, items in orders.items():
        valid = [x for x in items if x.status == "Aprovado"]
        counted = bool(valid)
        used = valid or items
        first = used[0]
        total = {k: sum(getattr(x, k) for x in used) for k in (
            "total_c", "comissao_c", "frete_c", "desconto_c", "repasse_c", "custo_c", "imposto_c", "lucro_c")}
        ads_c = sum(ads.get(x.id, 0) for x in used)
        rows.append({
            "channel": "shopee", "order_id": key, "pack_id": None, "status": first.status,
            "ts": first.sale_ts.astimezone(TZ).isoformat(),
            "comprador": {"nome": "Cliente Shopee" + (f" · {first.uf}" if first.uf else ""), "apelido": None},
            "counted": counted, "motivo": None if counted else "status:cancelled", "logistic_type": first.logistica,
            "itens": [{
                "item_id": None, "sku": x.sku, "title": x.descricao, "qtd": x.quantidade,
                "unit_price_c": round(x.total_c / (x.quantidade or 1)), "thumbnail": None,
                "ads_dia_c": ((ads_days.get(x.day.isoformat()) or {}).get("sku") or {}).get(x.sku, 0),
                "vendas_dia": len(groups.get((x.sku, x.day.isoformat()), [])),
            } for x in used],
            "bruto_c": total["total_c"], "tarifa_c": total["comissao_c"], "frete_c": total["frete_c"],
            "cupom_c": total["desconto_c"], "liquido_c": total["repasse_c"], "cmv_c": total["custo_c"],
            "imposto_c": total["imposto_c"], "entrega_c": 0, "lucro_c": total["lucro_c"],
            "margem_bp": _bp(total["lucro_c"], total["total_c"]),
            "ads_c": ads_c, "lucro_apos_ads_c": total["lucro_c"] - ads_c,
            "margem_apos_ads_bp": _bp(total["lucro_c"] - ads_c, total["total_c"]),
            "missing_skus": [x.sku for x in used if not x.custo_c],
        })
    return {"rows": rows, "ads_sem_venda_c": sem_venda}
