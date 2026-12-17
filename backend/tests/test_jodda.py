"""Sincronização com a Jodda (carga, incremental, resumos) e os dados da TV multicanal."""
from datetime import timedelta

import httpx
import respx
from sqlalchemy import func, select

from app.config import TZ
from app.db import SessionLocal
from app.finance.tv_data import projection, tv_data
from app.models import JoddaSnapshot, MonthlyGoal, OrderLine
from app.sources.jodda.sync import refresh_summaries, refresh_v1, sync_orders
from app.state import get_state
from app.utils import now_utc
from tests.conftest import API

TODAY = now_utc().astimezone(TZ).date()


def line(numero: str, mk: str = "Mercado Livre", sku: str = "SKU-A", total: float = 100.0, lucro: float = 30.0,
         status: str = "Aprovado", upd: str = "2026-11-25T10:00:00Z", day=TODAY, hour: int = 10) -> dict:
    return {"numero_loja": numero, "numero": f"erp-{numero}", "data": day.isoformat(),
            "data_hora": f"{day.isoformat()}T{hour:02d}:00:00-03:00", "atualizado_em": upd,
            "marketplace": mk, "conta": "KAVRIA", "status": status, "sku": sku, "descricao": f"Produto {sku}",
            "quantidade": 1, "total": total, "comissao": 10.0, "frete": 5.0, "desconto": 0, "custo": 40.0,
            "imposto": 4.0, "lucro": lucro, "margem_pct": 30.0, "repasse": 85.0, "logistica": "fulfillment", "uf": "SP"}


def page(rows: list[dict], total: int | None = None) -> httpx.Response:
    return httpx.Response(200, json={"pedidos": rows, "total": len(rows) if total is None else total, "pagina": 1})


@respx.mock
async def test_first_sync_backfills_then_only_changes():
    first = [line("1"), line("2", mk="Shopee", total=50, lucro=20, upd="2026-11-25T11:00:00Z")]
    route = respx.get(f"{API}/pedidos").mock(side_effect=[
        page(first),  # carga histórica (mês atual)
        page([line("1", status="Cancelado", upd="2026-11-25T12:00:00Z"), line("3", upd="2026-11-25T12:00:00Z")]),
    ])
    r1 = await sync_orders()
    assert r1["novas"] == 2 and await get_state("orders_cursor") == "2026-11-25T11:00:00Z"
    assert "inicio=" in str(route.calls[0].request.url)

    r2 = await sync_orders()  # incremental: só o que mudou desde o cursor
    assert "atualizados_desde=2026-11-25T11%3A00%3A00Z" in str(route.calls[1].request.url)
    assert (r2["novas"], r2["atualizadas"]) == (1, 1)
    async with SessionLocal() as s:
        n = (await s.execute(select(func.count()).select_from(OrderLine))).scalar_one()
        cancelled = (await s.execute(select(OrderLine).where(OrderLine.order_key == "1"))).scalar_one()
    assert n == 3 and cancelled.status == "Cancelado" and cancelled.total_c == 10000
    assert await get_state("orders_cursor") == "2026-11-25T12:00:00Z"


@respx.mock
async def test_pagination_reads_all_pages():
    rows = [line(str(i)) for i in range(150)]
    respx.get(f"{API}/pedidos").mock(side_effect=[page(rows[:100], total=150), page(rows[100:], total=150)])
    assert (await sync_orders())["novas"] == 150


@respx.mock
async def test_rate_limit_waits_and_retries():
    respx.get(f"{API}/pedidos").mock(side_effect=[
        httpx.Response(429, json={"error": "limite", "code": "RATE_LIMITED"}, headers={"Retry-After": "1"}),
        page([line("9")]),
    ])
    assert (await sync_orders())["novas"] == 1


@respx.mock
async def test_tv_data_combines_jodda_kpis_and_channels():
    respx.get(f"{API}/pedidos").mock(return_value=page([
        line("1", total=100, lucro=30), line("2", total=200, lucro=50, hour=11),
        line("3", mk="Shopee", total=50, lucro=20, hour=12),
        line("4", mk="Shopee", total=80, lucro=10, status="Cancelado", hour=13),
    ]))
    respx.get(f"{API}/vendas/resumo").mock(return_value=httpx.Response(200, json={
        "faturamento": 350.0, "pedidos": 3, "ticket_medio": 116.67, "unidades": 3, "lucro": 90.0,
        "margem_pct": 28.57, "imposto": 12.0, "previsao_mes": 1000.0,
        "ads": {"ml": 10.0, "shopee": 0, "amazon": 0, "margem_pos_ads_pct": 25.71},
        "por_marketplace": [], "serie_diaria": [], "top_produtos": [], "avisos": []}))
    respx.get(f"{API}/ads/resumo").mock(return_value=httpx.Response(200, json={"totais": {
        "gasto_total": 10.0, "receita_ads_total": 80.0, "acos_pct": 12.5, "roas": 8.0, "participacao_ads_pct": 2.86,
        "por_marketplace": [{"marketplace": "Mercado Livre", "gasto": 10.0}]}}))
    await sync_orders()
    await refresh_summaries()
    async with SessionLocal() as s:
        s.add(MonthlyGoal(month=TODAY.strftime("%Y-%m"), goal_c=100000))
        await s.commit()
        assert (await s.execute(select(func.count()).select_from(JoddaSnapshot))).scalar_one() == 4
        d = await tv_data(s, now_utc())

    t = d["totals"]
    assert t["faturamento_c"] == 35000 and t["lucro_c"] == 9000 and t["lucro_antes_ads_c"] == 10000
    assert t["margem_bp"] == 2857 and t["margem_pos_ads_bp"] == 2571 and t["cancelados_mes"] == 1
    # projeção = fórmula do painel v1 (só há vendas hoje: dias completos zerados)
    assert d["goal"]["atingido_bp"] == 3500 and d["goal"]["projecao_c"] == (None if TODAY.day == 1 else 35000)
    assert d["fonte_ml"] == "jodda"
    ch = {c["marketplace"]: c for c in d["channels"]}
    assert ch["Mercado Livre"]["faturamento_c"] == 30000 and ch["Mercado Livre"]["pedidos"] == 2
    assert ch["Shopee"]["faturamento_c"] == 5000  # cancelado fora
    assert ch["Mercado Livre"]["ads_c"] == 1000
    assert [f["marketplace"] for f in d["feed"]][:2] == ["Shopee", "Mercado Livre"]  # mais recente primeiro
    assert d["rolling"][-1]["por_canal"]["Mercado Livre"] == 30000
    assert d["ads"]["roas_x100"] == 800 and d["ads"]["tacos_bp"] == 286


async def test_tv_snapshot_requires_key():
    from app.main import app

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/api/tv/snapshot")).status_code == 401
        ok = await c.get("/api/tv/snapshot?key=chave-tv")
    assert ok.status_code == 200 and "channels" in ok.json()


def _mock_summaries(ml_ads: float = 10.0):
    respx.get(f"{API}/vendas/resumo").mock(return_value=httpx.Response(200, json={
        "faturamento": 1000.0, "pedidos": 10, "ticket_medio": 100.0, "unidades": 10, "lucro": 290.0,
        "margem_pct": 30.0, "imposto": 40.0, "previsao_mes": 3000.0,
        "ads": {"ml": ml_ads, "shopee": 0, "amazon": 0, "margem_pos_ads_pct": 29.0},
        "por_marketplace": [], "serie_diaria": [], "top_produtos": [], "avisos": []}))
    respx.get(f"{API}/ads/resumo").mock(return_value=httpx.Response(200, json={"totais": {
        "gasto_total": ml_ads, "receita_ads_total": 80.0, "acos_pct": 12.5, "roas": 8.0, "participacao_ads_pct": 1.0,
        "por_marketplace": [{"marketplace": "Mercado Livre", "gasto": ml_ads, "receita_ads": 80.0}]}}))


def _v1_snapshot(ads_c: int = 2500) -> dict:
    now_ts = now_utc().astimezone(TZ).isoformat()
    days = [{"day": (TODAY.replace(day=1) + timedelta(days=i)).isoformat(), "bruto_c": 10000, "lucro_c": 4000, "vendas": 1}
            for i in range(TODAY.day - 1)] + [{"day": TODAY.isoformat(), "bruto_c": 20000, "lucro_c": 8000, "vendas": 2}]
    return {
        "month": TODAY.strftime("%Y-%m"),
        "totals": {"bruto_c": 80000, "vendas": 5, "canceladas": 1, "lucro_c": 30000, "imposto_c": 4000},
        "hoje": {"bruto_c": 20000, "vendas": 2, "lucro_c": 8000},
        "daily": days, "rolling": days,
        "feed": [{"order_id": "200001", "grupo": "p1", "ts": now_ts, "title": "Capa", "sku": "ACSC", "qtd": 1,
                  "bruto_c": 10000, "lucro_c": 4000, "margem_bp": 4000, "logistic_type": "fulfillment"}],
        "ads": {"disponivel": True, "investimento_c": ads_c, "receita_ads_c": 12000},
    }


@respx.mock
async def test_mercado_livre_live_from_v1_replaces_jodda():
    """ML inteiro vem do painel v1 (a Jodda atrasa, não vê cancelamento e soma frete); os outros canais, da Jodda."""
    respx.get(f"{API}/pedidos").mock(return_value=page([
        line("1", total=1000, lucro=300),  # ML pela Jodda: ignorado com o v1 no ar
        line("2", mk="Shopee", total=50, lucro=20, hour=0),
    ]))
    _mock_summaries(ml_ads=10.0)
    v1 = respx.get("http://v1.test/api/tv/snapshot").mock(return_value=httpx.Response(200, json=_v1_snapshot()))
    await sync_orders()
    await refresh_summaries()
    assert await refresh_v1() is True and v1.calls[0].request.url.params["key"] == "chave-v1"
    async with SessionLocal() as s:
        d = await tv_data(s, now_utc())
    t, a, h = d["totals"], d["ads"], d["hoje"]
    ch = {c["marketplace"]: c for c in d["channels"]}
    assert d["fonte_ml"] == "ao vivo" and ch["Mercado Livre"]["fonte"] == "ao vivo"
    assert (ch["Mercado Livre"]["faturamento_c"], ch["Mercado Livre"]["pedidos"], ch["Mercado Livre"]["hoje_c"]) == (80000, 5, 20000)
    assert t["faturamento_c"] == 85000 and t["pedidos"] == 6 and t["cancelados_mes"] == 1
    assert t["lucro_antes_ads_c"] == 32000 and t["lucro_c"] == 32000 - 2500 and t["margem_bp"] == round(32000 * 10000 / 85000)
    assert h["bruto_c"] == 25000 and h["vendas"] == 3 and h["lucro_c"] == 10000
    assert a["fonte_ml"] == "ao vivo" and a["investimento_c"] == 2500 and a["receita_ads_c"] == 12000
    assert a["tacos_bp"] == round(2500 * 10000 / 85000) and a["roas_x100"] == 480
    assert d["feed"][0]["order_id"] == "Mercado Livre:200001" and {f["marketplace"] for f in d["feed"]} == {"Mercado Livre", "Shopee"}
    assert d["rolling"][-1]["por_canal"]["Mercado Livre"] == 20000 and d["rolling"][-1]["por_canal"]["Shopee"] == 5000
    if TODAY.day > 1:  # média dos dias completos (só ML: R$ 100/dia) × dias restantes depois de hoje
        from app.finance.tv_data import _month_bounds
        last = _month_bounds(TODAY)[1]
        assert d["goal"]["projecao_c"] == 85000 + 10000 * (last - TODAY).days


@respx.mock
async def test_v1_down_falls_back_to_jodda():
    respx.get(f"{API}/pedidos").mock(return_value=page([line("1", total=1000, lucro=300)]))
    _mock_summaries(ml_ads=10.0)
    respx.get("http://v1.test/api/tv/snapshot").mock(return_value=httpx.Response(502))
    await sync_orders()
    await refresh_summaries()
    assert await refresh_v1() is False
    async with SessionLocal() as s:
        d = await tv_data(s, now_utc())
    assert d["fonte_ml"] == "jodda" and d["ads"]["fonte_ml"] == "jodda"
    assert d["ads"]["investimento_c"] == 1000 and d["totals"]["lucro_c"] == 29000 and d["totals"]["faturamento_c"] == 100000
    assert {c["marketplace"]: c["faturamento_c"] for c in d["channels"]}["Mercado Livre"] == 100000


def test_projection_matches_v1_formula():
    from datetime import date
    first, last = date(2026, 12, 1), date(2026, 12, 31)
    daily = {date(2026, 12, 1): 2000, date(2026, 12, 2): 4000, date(2026, 12, 3): 1000}
    assert projection(first, last, date(2026, 12, 3), daily, 7000) == 7000 + 3000 * 28
    assert projection(first, last, date(2026, 12, 1), daily, 2000) is None


async def _products(payload: dict, v1: dict | None = None) -> list[dict]:
    respx.get(f"{API}/pedidos").mock(return_value=page([
        line("1", sku="CARO", total=500, lucro=100),
        line("2", sku="CAPA", total=100, lucro=50), line("3", sku="CAPA", mk="Shopee", total=80, lucro=40),
        line("4", sku="CAPA", total=100, lucro=50, status="Cancelado"),
    ]))
    respx.get(f"{API}/ads/resumo", params={"nivel": "produto"}).mock(return_value=httpx.Response(200, json=payload))
    _mock_summaries(ml_ads=60.0)
    if v1:
        respx.get("http://v1.test/api/tv/snapshot").mock(return_value=httpx.Response(200, json=v1))
    await sync_orders()
    await refresh_summaries()
    if v1:
        assert await refresh_v1()
    async with SessionLocal() as s:
        return (await tv_data(s, now_utc()))["produtos_lucro"]


def _ads_produto(start) -> dict:
    return {"periodo": {"start_date": start.isoformat()}, "linhas": [{"chave": "CARO", "gasto": 45.0}, {"chave": "CAPA", "gasto": 15.0}],
            "totais": {"por_marketplace": [{"marketplace": "Mercado Livre", "gasto": 60.0}]}}


@respx.mock
async def test_top_products_ranked_by_profit_after_own_ads():
    """CARO lucra mais antes do Ads (100 x 90), mas CAPA (ML + Shopee, sem o cancelado) ganha depois dele."""
    top = await _products(_ads_produto(TODAY.replace(day=1)))
    assert [(p["sku"], p["lucro_c"], p["ads_c"], p["unidades"]) for p in top] == [("CAPA", 7500, 1500, 2), ("CARO", 5500, 4500, 1)]
    assert top[0]["margem_bp"] == round(7500 * 10000 / 18000)


@respx.mock
async def test_top_products_spread_todays_live_ads():
    """O v1 já tem R$ 80 de Ads e a Jodda R$ 60: os R$ 20 de hoje vão 75% / 25%, como o gasto do mês."""
    top = await _products(_ads_produto(TODAY.replace(day=1)), _v1_snapshot(ads_c=8000))
    assert {p["sku"]: p["ads_c"] for p in top} == {"CAPA": 2000, "CARO": 6000}


@respx.mock
async def test_top_products_ignore_last_month_ads():
    top = await _products(_ads_produto(TODAY.replace(day=1) - timedelta(days=1)))
    assert all(p["ads_c"] == 0 for p in top)


@respx.mock
async def test_shopee_ads_without_product_counts_in_card_and_profit():
    """ads/resumo deixa fora da linha da Shopee o gasto "nao_atribuido"; o card usa o total, igual ao lucro."""
    respx.get(f"{API}/pedidos").mock(return_value=page([line("2", mk="Shopee", total=50, lucro=20, hour=0)]))
    respx.get(f"{API}/vendas/resumo").mock(return_value=httpx.Response(200, json={
        "faturamento": 50.0, "pedidos": 1, "lucro": 4.0, "ads": {"ml": 10.0, "shopee": 6.0, "amazon": 0}}))
    respx.get(f"{API}/ads/resumo").mock(return_value=httpx.Response(200, json={"totais": {
        "gasto_total": 14.0, "receita_ads_total": 110.0, "nao_atribuido": {"18": 2.0}, "por_marketplace": [
            {"marketplace": "Mercado Livre", "gasto": 10.0, "receita_ads": 80.0},
            {"marketplace": "Shopee", "gasto": 4.0, "receita_ads": 30.0}]}}))
    respx.get("http://v1.test/api/tv/snapshot").mock(return_value=httpx.Response(200, json=_v1_snapshot()))
    await sync_orders()
    await refresh_summaries()
    assert await refresh_v1() is True
    async with SessionLocal() as s:
        d = await tv_data(s, now_utc())
    a, t = d["ads"], d["totals"]
    assert a["investimento_c"] == 2500 + 600 == t["lucro_antes_ads_c"] - t["lucro_c"]
    assert {c["marketplace"]: c["gasto_c"] for c in a["por_canal"]} == {"Mercado Livre": 2500, "Shopee": 600}
    assert {c["marketplace"]: c["ads_c"] for c in d["channels"]}["Shopee"] == 600
    assert a["receita_ads_c"] == 12000 + 3000


@respx.mock
async def test_shopee_sales_allocate_daily_ads_for_v1():
    """Ads do produto no dia rateado entre as vendas dele no dia; o resto vai para "sem venda"."""
    from app.sources.jodda.sync import refresh_shopee_ads_days

    respx.get(f"{API}/pedidos").mock(return_value=page([
        line("A", mk="Shopee", sku="CAPA", total=100, lucro=30), line("B", mk="Shopee", sku="CAPA", total=50, lucro=15),
        line("C", mk="Shopee", sku="CAPA", total=70, lucro=20, status="Cancelado"),
        line("M", sku="CAPA", total=900, lucro=300),  # Mercado Livre: não entra
    ]))
    respx.get(f"{API}/vendas/resumo").mock(return_value=httpx.Response(200, json={}))

    def ads(request):
        q = request.url.params
        if q["nivel"] != "produto" or "conta" not in q:
            return httpx.Response(200, json={"linhas": [{"chave": "99", "marketplaces": ["Mercado Livre"]},
                                                        {"chave": "18", "marketplaces": ["Shopee"]}]})
        assert q["conta"] == "18" and q["inicio"] == q["fim"]
        hoje = q["inicio"] == TODAY.isoformat()
        return httpx.Response(200, json={
            "linhas": [{"chave": "CAPA", "gasto": 10.0}, {"chave": "SEMVENDA", "gasto": 3.0}] if hoje else [],
            "totais": {"nao_atribuido": {"18": 2.0} if hoje else {}}})

    respx.get(f"{API}/ads/resumo").mock(side_effect=ads)
    await sync_orders()
    await refresh_summaries()
    assert await refresh_shopee_ads_days() == TODAY.day
    assert await refresh_shopee_ads_days() == min(TODAY.day, 4)  # depois, só os últimos dias

    from app.main import app
    url = f"/api/tv/shopee-sales?date_from={TODAY}&date_to={TODAY}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get(url)).status_code == 401
        assert (await c.get(url, headers={"X-Panel-Key": "chave-tv"})).status_code == 401
        d = (await c.get(url, headers={"X-Panel-Key": "chave-v1"})).json()
    rows = {r["order_id"]: r for r in d["rows"]}
    assert set(rows) == {"A", "B", "C"} and d["ads_sem_venda_c"] == 500
    assert (rows["A"]["ads_c"], rows["B"]["ads_c"], rows["C"]["ads_c"]) == (667, 333, 0)
    assert rows["A"]["lucro_apos_ads_c"] == 3000 - 667 and rows["A"]["itens"][0]["vendas_dia"] == 2
    assert rows["C"]["counted"] is False
