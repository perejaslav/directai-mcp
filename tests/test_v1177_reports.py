"""v1.17.7: дефекты отчётов stats_* / stats_compare / metrika_direct_cpa.

Все обращения к API замоканы (respx + сокетный транспорт Метрики), без сети.
"""

import json

import httpx
import pytest

import directai_mcp.catalog.metrika_cpa as mc
import directai_mcp.catalog.stats as s
from directai_mcp.api import metrika as mk_api
from directai_mcp.catalog.registry import ACTIONS, Ctx
from directai_mcp.config import AccountEntry, Settings

RURL = "https://api.direct.yandex.com/json/v5/reports"
V501 = "https://api.direct.yandex.com/json/v501/campaigns"
V5 = "https://api.direct.yandex.com/json/v5/campaigns"


def _ctx(tmp_path, two=False, **kw):
    a = {"m": AccountEntry(alias="m", login="l1")}
    if two:
        a["n"] = AccountEntry(alias="n", login="l2")
    return Ctx(
        settings=Settings(
            auth_login="l1", accounts=a,
            accounts_path=tmp_path / "accounts.toml", **kw,
        ),
        token="t", data_dir=tmp_path,
    )


def _mock_direct(respx_mock, *, goal_conv=10, all_conv=100, cost="2400.00",
                 clicks="100", impr="1000", fail_agg=None, query="окна"):
    """Ответ Reports: с Goals — поцелевые колонки, без Goals — все цели."""
    def eff(r):
        b = json.loads(r.content)["params"]
        login = r.headers.get("Client-Login")
        goals = b.get("Goals")
        if fail_agg and login == fail_agg and not goals:
            return httpx.Response(400, json={
                "error": {"error_code": 8000, "error_string": "bad aggregate"}})
        base = {
            "CampaignId": "7", "CampaignName": "C", "Impressions": impr,
            "Clicks": clicks, "Cost": cost, "Query": query, "Date": "2026-09-14",
            "BounceRate": "10", "AvgImpressionPosition": "1",
            "AvgClickPosition": "1",
        }
        cols, vals = [], []
        for f in b["FieldNames"]:
            if f in ("Conversions", "CostPerConversion", "Revenue"):
                if goals:
                    if f == "Conversions":
                        val = goal_conv
                    elif f == "CostPerConversion":
                        val = f"{2400 / goal_conv:.2f}"
                    else:
                        val = str(5000 * goal_conv)
                    for x in goals:
                        cols.append(f"{f}_{x}_AUTO")
                        vals.append(str(val))
                else:
                    cols.append(f)
                    vals.append(str({
                        "Conversions": all_conv, "CostPerConversion": "24",
                        "Revenue": "5000.00",
                    }[f]))
            else:
                cols.append(f)
                vals.append(base.get(f, "--"))
        return httpx.Response(200, text="\t".join(cols) + "\n" + "\t".join(vals) + "\n")

    respx_mock.post(RURL).mock(side_effect=eff)
    return eff


def _mock_campaigns(respx_mock, error=None):
    if error:
        payload = {"error": {"error_code": 54, "error_string": error}}
        respx_mock.post(V501).mock(return_value=httpx.Response(200, json=payload))
        respx_mock.post(V5).mock(return_value=httpx.Response(200, json=payload))
    else:
        respx_mock.post(V501).mock(return_value=httpx.Response(200, json={"result": {"Campaigns": []}}))
        respx_mock.post(V5).mock(return_value=httpx.Response(200, json={"result": {"Campaigns": []}}))


def _pick(out, *words):
    return [line for line in out.splitlines() if all(w in line for w in words)]


async def _run(name, ctx, **kw):
    act = ACTIONS[name]
    return await act.run(ctx, act.params(campaign_ids=[7],
                                         date_from="2026-09-14",
                                         date_to="2026-09-15", **kw))


@pytest.fixture(autouse=True)
def _no_value_info(monkeypatch):
    async def v(*a):
        return {}, ""
    async def n(*a):
        return []
    monkeypatch.setattr(s, "_value_info", v)
    monkeypatch.setattr(s, "ensure_cache", n)
    # Сокетный транспорт Метрики не перехватывается respx — глушим его.
    monkeypatch.setattr(mk_api, "METRIKA_BASE", "https://api-metrika.yandex.net")


# --- п. 6: итог stats_compare по основной цели / нескольким целям ---

async def test_compare_totals_primary_goal(respx_mock, tmp_path):
    _mock_direct(respx_mock)
    act = ACTIONS["stats_compare"]
    for gb in ("none", "device"):
        out = await act.run(_ctx(tmp_path), act.params(
            account="l1", campaign_ids=[7],
            period_a_from="2026-09-11", period_a_to="2026-09-17",
            period_b_from="2026-09-18", period_b_to="2026-09-24",
            goals=["5", "6"], primary_goal="5", group_by=gb,
        ))
        assert "Строки — по цели 5." in out
        assert "| Конверсии (достижения) | 10 | 10 | 0 | 0.00% |" in out
        assert "| CPA, ₽ | 240.00 | 240.00 | 0.00 | 0.00% |" in out
        assert "| Расход, ₽ | 2 400.00 | 2 400.00 | 0.00 | 0.00% |" in out


async def test_compare_totals_many_goals_without_primary(respx_mock, tmp_path):
    goals = [str(i) for i in range(1, 13)]
    _mock_direct(respx_mock, goal_conv=1)
    act = ACTIONS["stats_compare"]
    out = await act.run(_ctx(tmp_path), act.params(
        account="l1", campaign_ids=[7],
        period_a_from="2026-09-11", period_a_to="2026-09-17",
        period_b_from="2026-09-18", period_b_to="2026-09-24",
        goals=goals,
    ))
    # 12 целей режутся на 2 чанка; расход/клики из агрегата без целей
    # не удваиваются, конверсии — сумма 12 целей.
    assert "| Клики | 100 | 100 | 0 | 0.00% |" in out
    assert "| Расход, ₽ | 2 400.00 | 2 400.00 | 0.00 | 0.00% |" in out
    assert "| Конверсии (достижения) | 12 | 12 | 0 | 0.00% |" in out
    assert "| CPA, ₽ | 200.00 | 200.00 | 0.00 | 0.00% |" in out


async def test_compare_totals_two_goals_without_primary(respx_mock, tmp_path):
    _mock_direct(respx_mock, goal_conv=3)
    act = ACTIONS["stats_compare"]
    out = await act.run(_ctx(tmp_path), act.params(
        account="l1", campaign_ids=[7],
        period_a_from="2026-09-11", period_a_to="2026-09-17",
        period_b_from="2026-09-18", period_b_to="2026-09-24",
        goals=["5", "6"],
    ))
    assert "| Конверсии (достижения) | 6 | 6 | 0 | 0.00% |" in out
    assert "| CPA, ₽ | 400.00 | 400.00 | 0.00 | 0.00% |" in out


# --- п. 9: metrika_direct_cpa — два прохода сопоставления ---

async def test_metrika_cpa_id_match_before_name(tmp_path, monkeypatch):
    async def _direct(*a):
        return {"1": {"name": "Окна", "clicks": 100, "cost": "9000"},
                "2": {"name": "Окна", "clicks": 50, "cost": "2400"}}, []
    async def _goals(*a, **k):
        return ["5"], {"5": "g"}, ""
    async def _table(*a, **k):
        return {"data": [{"dimensions": [{"id": "2", "name": "Окна"}],
                          "metrics": [50, 10, 10]}]}
    async def _login(*a):
        return {"1": "Окна", "2": "Окна"}, []
    for n, f in (("_direct_campaigns", _direct), ("resolve_goals", _goals),
                 ("stat_table", _table), ("_login_campaigns", _login)):
        monkeypatch.setattr(mc, n, f)
    out = await ACTIONS["metrika_direct_cpa"].run(
        _ctx(tmp_path),
        ACTIONS["metrika_direct_cpa"].params(account="l1", counter_id=9),
    )
    row1 = _pick(out, "| Окна (1) |")[0]
    row2 = _pick(out, "| Окна (2) |")[0]
    assert "| 9 000.00 | 100 | 0 | 0.0% | — | 0 |" in row1
    assert "| 2 400.00 | 50 | 50 | 100.0% | 10.0% | 10 | 20.0% | 240.00 |" in row2
    assert "| ID |" in row2
    assert "| имя |" not in row1 and "| имя |" not in row2


async def test_metrika_cpa_name_unambiguous_both_sides(tmp_path, monkeypatch):
    """Имя совпадает, но в Директе две кампании с этим именем — не угадываем."""
    async def _direct(*a):
        return {"1": {"name": "Окна", "clicks": 100, "cost": "9000"},
                "2": {"name": "Окна", "clicks": 50, "cost": "2400"}}, []
    async def _goals(*a, **k):
        return ["5"], {"5": "g"}, ""
    async def _table(*a, **k):
        return {"data": [{"dimensions": [{"id": "99", "name": "Окна"}],
                          "metrics": [50, 10, 10]}]}
    async def _login(*a):
        return {"1": "Окна", "2": "Окна"}, []
    for n, f in (("_direct_campaigns", _direct), ("resolve_goals", _goals),
                 ("stat_table", _table), ("_login_campaigns", _login)):
        monkeypatch.setattr(mc, n, f)
    out = await ACTIONS["metrika_direct_cpa"].run(
        _ctx(tmp_path),
        ACTIONS["metrika_direct_cpa"].params(account="l1", counter_id=9),
    )
    row1 = _pick(out, "| Окна (1) |")[0]
    row2 = _pick(out, "| Окна (2) |")[0]
    for line in (row1, row2):
        assert "| 0 | 0.0% | — | 0 |" in line
        assert "| имя |" not in line
    assert "Визиты кампаний других логинов: Окна (99): 50 визитов." in out


# --- п. 10: group_weekday_rows до локализации имён целей ---

async def test_weekday_goal_names_keep_conversions(respx_mock, tmp_path):
    _mock_direct(respx_mock)
    out = await _run("stats_campaigns", _ctx(tmp_path, goal_names={"5": "Заявка"}),
                     account="l1", goals=["5"], group_by="weekday")
    assert "| 1 | Пн | 1 | 7 | C | 1000 | 100 | 10.00% | 2 400.00 |" in out
    assert "Conversions_Заявка (5)_AUTO" in out
    row = _pick(out, "| 1 | Пн |")[0]
    assert "| 10 |" in row
    assert "Итого: Показы: 1 000; Клики: 100;" in out
    assert "Конверсии: 10; CPA: 240.00 ₽; CR: 10.00%." in out


# --- п. 11: ошибка агрегата одного кабинета ---

async def test_agg_error_shown_and_total_from_rows(respx_mock, tmp_path):
    _mock_direct(respx_mock, fail_agg="l2")
    out = await _run("stats_campaigns", _ctx(tmp_path, two=True),
                     account="all", goals=["5"])
    assert "⚠ l2" in out and "bad aggregate" in out
    assert "Расход: 4 800.00 ₽" in out
    assert "Конверсии: 20; CPA: 240.00 ₽; CR: 10.00%." in out


async def test_agg_error_shown_in_custom(respx_mock, tmp_path):
    _mock_direct(respx_mock, fail_agg="l2")
    out = await _run("stats_custom", _ctx(tmp_path, two=True),
                     account="all", goals=["5"],
                     field_names=["CampaignId", "CampaignName", "Impressions",
                                  "Clicks", "Cost", "Conversions"])
    assert "⚠ l2" in out and "bad aggregate" in out
    assert "Расход: 4 800.00 ₽" in out
    assert "Конверсии: 20; CPA: 240.00 ₽" in out


# --- п. 12: ошибка resolve_auto_goals ---

@pytest.mark.parametrize("name", ["stats_campaigns", "stats_custom"])
async def test_auto_goals_api_error_not_plain_cpa(respx_mock, tmp_path, name):
    _mock_direct(respx_mock)
    _mock_campaigns(respx_mock, error="No rights")
    kw = {}
    if name == "stats_custom":
        kw["field_names"] = ["CampaignId", "CampaignName", "Impressions",
                             "Clicks", "Cost", "Conversions"]
    out = await _run(name, _ctx(tmp_path), account="l1", **kw)
    assert "⚠ l1" in out and "No rights" in out
    assert "у кампании нет ключевых целей" not in out
    assert "ошибка" in out.lower()
    assert "Конверсии: 100" in out


async def test_compare_auto_goals_api_error(respx_mock, tmp_path):
    _mock_direct(respx_mock)
    _mock_campaigns(respx_mock, error="No rights")
    act = ACTIONS["stats_compare"]
    out = await act.run(_ctx(tmp_path), act.params(
        account="l1", period_a_from="2026-09-11", period_a_to="2026-09-17",
        period_b_from="2026-09-18", period_b_to="2026-09-24",
    ))
    assert "No rights" in out
    assert "у кампании нет ключевых целей" not in out


# --- п. 13: CostPerConversion = расход/конверсии ---

def test_cost_per_conversion_from_cost():
    cols = ["Query", "Cost", "Conversions_1_AUTO", "Revenue_1_AUTO",
            "CostPerConversion_1_AUTO"]
    rows = [
        {"Query": "q", "Cost": "2400.00", "Conversions_1_AUTO": "1",
         "Revenue_1_AUTO": "500.00", "CostPerConversion_1_AUTO": "2400.00"},
        {"Query": "q", "Cost": "2400.00", "Conversions_1_AUTO": "9",
         "Revenue_1_AUTO": "4500.00", "CostPerConversion_1_AUTO": "266.67"},
    ]
    grouped, _ = s.group_query_rows(cols, rows)
    assert grouped[0]["Conversions_1_AUTO"] == "10"
    assert grouped[0]["Revenue_1_AUTO"] == "5000"
    assert grouped[0]["CostPerConversion_1_AUTO"] == "480"

    wcols = ["Date", "Cost", "Conversions_1_AUTO", "Revenue_1_AUTO",
             "CostPerConversion_1_AUTO"]
    wrows = [{"Date": "2026-09-14", **r} for r in rows]
    _, wout, _ = s.group_weekday_rows(wcols, wrows)
    assert wout[0]["Conversions_1_AUTO"] == "10"
    assert wout[0]["CostPerConversion_1_AUTO"] == "480"


async def test_report_cost_per_conversion_from_cost(respx_mock, tmp_path):
    _mock_direct(respx_mock)
    out = await _run("stats_search_queries", _ctx(tmp_path),
                     account="l1", goals=["5"])
    assert "| 10 | 240.00 | 10.00% | 10 | 240 |" in out


# --- п. 14: group_query_rows / group_weekday_rows не теряют _account ---

async def test_grouped_queries_keep_account(respx_mock, tmp_path):
    _mock_direct(respx_mock)
    out = await _run("stats_search_queries", _ctx(tmp_path, two=True),
                     account="all", goals=["5"])
    rows = _pick(out, "| окна |")
    assert len(rows) == 2
    assert any("| l1 |" in r for r in rows)
    assert any("| l2 |" in r for r in rows)
    assert not any("| — | 7 |" in r for r in rows)


async def test_grouped_weekday_keeps_account(respx_mock, tmp_path):
    _mock_direct(respx_mock)
    out = await _run("stats_campaigns", _ctx(tmp_path, two=True),
                     account="all", goals=["5"], group_by="weekday")
    rows = _pick(out, "| Пн |")
    assert len(rows) == 2
    assert any("| l1 |" in r for r in rows)
    assert any("| l2 |" in r for r in rows)


# --- п. 19: знак Δ = A−B, Δ% = (A−B)/B×100 ---

async def test_compare_delta_sign_a_minus_b(respx_mock, tmp_path):
    cols = ("CampaignId\tCampaignName\tImpressions\tClicks\tCost\t"
            "BounceRate\tAvgImpressionPosition\tAvgClickPosition\tConversions\n")
    row_a = "7\tCamp\t200000\t10000\t110000.00\t29.41\t3.61\t2.85\t170\n"
    row_b = "7\tCamp\t200000\t11947\t158260.00\t35.15\t3.41\t2.70\t322\n"
    respx_mock.post(RURL).mock(side_effect=[
        httpx.Response(200, text=cols + row_a),
        httpx.Response(200, text=cols + row_a),
        httpx.Response(200, text=cols + row_b),
        httpx.Response(200, text=cols + row_b),
    ])
    act = ACTIONS["stats_compare"]
    out = await act.run(_ctx(tmp_path), act.params(
        account="l1", campaign_ids=[7],
        period_a_from="2026-09-11", period_a_to="2026-09-17",
        period_b_from="2026-09-18", period_b_to="2026-09-24",
        goals=["5"],
    ))
    assert "| Клики | 10 000 | 11 947 | -1 947 | -16.30% |" in out
    assert "| CTR, % | 5.00 | 5.97 | -0.97 п.п. | -16.30% |" in out
    assert "| Расход, ₽ | 110 000.00 | 158 260.00 | -48 260.00 | -30.49% |" in out
    assert "| Конверсии (достижения) | 170 | 322 | -152 | -47.20% |" in out
    assert "| CPA, ₽ | 647.06 | 491.49 | +155.57 | +31.65% |" in out
    assert "| Ср. позиция показов | 3.61 | 3.41 | +0.20 | — |" in out


async def test_compare_delta_percent_base_b_not_a(respx_mock, tmp_path):
    cols = ("CampaignId\tCampaignName\tImpressions\tClicks\tCost\t"
            "BounceRate\tAvgImpressionPosition\tAvgClickPosition\tConversions\n")
    row_a = "7\tCamp\t100\t10\t100.00\t10\t1\t1\t10\n"
    row_b = "7\tCamp\t200\t20\t200.00\t10\t1\t1\t20\n"
    respx_mock.post(RURL).mock(side_effect=[
        httpx.Response(200, text=cols + row_a),
        httpx.Response(200, text=cols + row_a),
        httpx.Response(200, text=cols + row_b),
        httpx.Response(200, text=cols + row_b),
    ])
    act = ACTIONS["stats_compare"]
    out = await act.run(_ctx(tmp_path), act.params(
        account="l1", campaign_ids=[7],
        period_a_from="2026-09-11", period_a_to="2026-09-17",
        period_b_from="2026-09-18", period_b_to="2026-09-24",
        goals=["5"],
    ))
    # Δ% = (A−B)/B: (−100)/200 = −50% (не −100% от базы A).
    assert "| Показы | 100 | 200 | -100 | -50.00% |" in out
    assert "| Конверсии (достижения) | 10 | 20 | -10 | -50.00% |" in out


# --- этап 2: п. 1–4 ---

def _cmp_params(**kw):
    return ACTIONS["stats_compare"].params(
        account="l1", campaign_ids=[7],
        period_a_from="2026-09-11", period_a_to="2026-09-17",
        period_b_from="2026-09-18", period_b_to="2026-09-24", **kw,
    )


@pytest.mark.parametrize("gb", ["none", "device"])
async def test_compare_goal_request_error_no_fake_drop(respx_mock, tmp_path, gb):
    """Ошибка запроса с целями в A: конверсии/CR/CPA и Δ по ним — «—»."""
    base_eff = _mock_direct(respx_mock, goal_conv=10)

    def eff(r):
        b = json.loads(r.content)["params"]
        if b["SelectionCriteria"]["DateFrom"] == "2026-09-11" and b.get("Goals"):
            return httpx.Response(200, json={
                "error": {"error_code": 8000, "error_string": "bad goals"}})
        return base_eff(r)

    respx_mock.post(RURL).mock(side_effect=eff)
    _mock_campaigns(respx_mock)
    out = await ACTIONS["stats_compare"].run(_ctx(tmp_path), _cmp_params(
        goals=["5"], primary_goal="5", group_by=gb))
    assert "bad goals" in out
    assert "| Показы | 1 000 | 1 000 | 0 | 0.00% |" in out
    if gb == "none":
        assert "| Конверсии (достижения) | — | 10 | — | — |" in out
        assert "| CR, % | — | 10.00 | — | — |" in out
        assert "| CPA, ₽ | — | 240.00 | — | — |" in out
    else:
        assert "| Итого | Конверсии (достижения) | — | 10 | — | — |" in out
        assert "| Итого | CR, % | — | 10.00 | — | — |" in out
        assert "| Итого | CPA, ₽ | — | 240.00 | — | — |" in out


async def test_compare_empty_goals_response_is_real_zero(respx_mock, tmp_path):
    """Успешный пустой ответ с целями = настоящие 0, не ошибка."""
    base_eff = _mock_direct(respx_mock, goal_conv=10)

    def eff(r):
        b = json.loads(r.content)["params"]
        if b["SelectionCriteria"]["DateFrom"] == "2026-09-11" and b.get("Goals"):
            return httpx.Response(200, text="\t".join(b["FieldNames"]) + "\n")
        return base_eff(r)

    respx_mock.post(RURL).mock(side_effect=eff)
    _mock_campaigns(respx_mock)
    out = await ACTIONS["stats_compare"].run(_ctx(tmp_path), _cmp_params(
        goals=["5"], primary_goal="5"))
    assert "| Конверсии (достижения) | 0 | 10 | -10 | -100.00% |" in out
    assert "| CR, % | 0.00 | 10.00 | -10.00 п.п. | -100.00% |" in out
    assert "| CPA, ₽ | — | 240.00 | — | — |" in out


@pytest.mark.parametrize("gb", ["none", "device"])
async def test_compare_config_primary_outside_goals_fallback(respx_mock, tmp_path, gb):
    """Основная цель из конфига вне goals — CPA по сумме целей отчёта."""
    _mock_direct(respx_mock, goal_conv=10)
    _mock_campaigns(respx_mock)
    ctx = _ctx(tmp_path, primary_goal_by_account={"m": "99"})
    out = await ACTIONS["stats_compare"].run(ctx, _cmp_params(
        goals=["5", "6"], group_by=gb))
    assert "99" in out
    assert "не входит в цели отчёта" in out
    assert "CPA по всем целям отчёта" in out
    assert "Строки — по цели" not in out
    conv = ("| Итого | Конверсии (достижения) | 20 | 20 | 0 | 0.00% |"
            if gb == "device"
            else "| Конверсии (достижения) | 20 | 20 | 0 | 0.00% |")
    cpa = ("| Итого | CPA, ₽ | 120.00 | 120.00 | 0.00 | 0.00% |"
           if gb == "device"
           else "| CPA, ₽ | 120.00 | 120.00 | 0.00 | 0.00% |")
    assert conv in out
    assert cpa in out


async def test_compare_explicit_primary_outside_goals_rejected(respx_mock, tmp_path):
    _mock_direct(respx_mock)
    with pytest.raises(ValueError):
        await ACTIONS["stats_compare"].run(_ctx(tmp_path), _cmp_params(
            goals=["5", "6"], primary_goal="99"))


@pytest.mark.parametrize("group_by", [None, "weekday"])
async def test_revenue_header_crm_goal_with_name(respx_mock, tmp_path,
                                                 monkeypatch, group_by):
    """v1.1.29: «Выручка CRM» не теряется при локализации имени цели."""
    async def _vt(*a):
        return {"5": "crm"}, ""
    monkeypatch.setattr(s, "_value_info", _vt)
    _mock_direct(respx_mock)
    kw = {"group_by": group_by} if group_by else {}
    out = await _run("stats_campaigns", _ctx(tmp_path, goal_names={"5": "Заявка"}),
                     account="l1", goals=["5"], **kw)
    assert "Выручка CRM_5_AUTO" in out
    assert "Ценность целей (условная)_Заявка (5)_AUTO" not in out


def _mock_auto_goals_mixed(respx_mock, ok_logins):
    def eff(r):
        if r.headers.get("Client-Login") in ok_logins:
            return httpx.Response(200, json={"result": {"Campaigns": [
                {"Id": 7, "TextCampaign": {
                    "PriorityGoals": {"Items": [{"GoalId": 5}]}}}]}})
        return httpx.Response(200, json={
            "error": {"error_code": 54, "error_string": "No rights"}})
    respx_mock.post(V501).mock(side_effect=eff)
    respx_mock.post(V5).mock(
        return_value=httpx.Response(200, json={"result": {"Campaigns": []}}))


@pytest.mark.parametrize("name", ["stats_campaigns", "stats_custom"])
async def test_mixed_auto_goals_error_label_small(respx_mock, tmp_path, name):
    _mock_direct(respx_mock)
    _mock_auto_goals_mixed(respx_mock, {"l1"})
    kw = {}
    if name == "stats_custom":
        kw["field_names"] = ["CampaignId", "CampaignName", "Impressions",
                             "Clicks", "Cost", "Conversions"]
    out = await _run(name, _ctx(tmp_path, two=True), account="all", **kw)
    assert "кабинет l2: ключевые цели не определены (ошибка)" in out
    assert "кабинет l2: без ключевых целей" not in out
    assert "⚠ l2: не удалось определить ключевые цели" in out


async def test_mixed_auto_goals_error_label_large(respx_mock, tmp_path):
    _mock_direct(respx_mock)
    _mock_auto_goals_mixed(respx_mock, {"l1"})
    ctx = _ctx(tmp_path, two=True)
    for i in range(3, 7):
        alias = f"c{i}"
        ctx.settings.accounts[alias] = AccountEntry(alias=alias, login=f"l{i}")
    out = await _run("stats_campaigns", ctx, account="all")
    assert "ключевые цели не определены (ошибка): 5 кабинетов" in out
    assert "LC без целей: 5 кабинетов" not in out
    assert "⚠ l2: не удалось определить ключевые цели" in out


# --- вторая доработка этапа 2: п. 1–4 ---

async def test_compare_no_goals_detail_error_uses_aggregate(respx_mock, tmp_path):
    """Без целей conv_failed не применяется: конверсии из успешного агрегата."""
    base_eff = _mock_direct(respx_mock, all_conv=5, cost="2400.00",
                            clicks="100", impr="1000")
    calls = {"n": 0}

    def eff(r):
        b = json.loads(r.content)["params"]
        if (calls["n"] == 0
                and b["SelectionCriteria"]["DateFrom"] == "2026-09-11"):
            calls["n"] += 1
            return httpx.Response(200, json={
                "error": {"error_code": 8000, "error_string": "bad detail"}})
        calls["n"] += 1
        return base_eff(r)

    respx_mock.post(RURL).mock(side_effect=eff)
    _mock_campaigns(respx_mock)
    out = await ACTIONS["stats_compare"].run(_ctx(tmp_path), _cmp_params(
        with_conversions=True))
    assert "bad detail" in out
    assert "| Конверсии (достижения) | 5 | 5 | 0 | 0.00% |" in out
    assert "| CPA, ₽ | 480.00 | 480.00 | 0.00 | 0.00% |" in out


def _mock_attribution_models(respx_mock):
    """Отдаёт поцелевые колонки строго по AttributionModels из запроса."""
    def eff(r):
        b = json.loads(r.content)["params"]
        models = b.get("AttributionModels") or ["LC"]
        goals = b.get("Goals")
        base = {
            "CampaignId": "7", "CampaignName": "C",
            "Impressions": "1000", "Clicks": "100", "Cost": "2400.00",
            "BounceRate": "10", "AvgImpressionPosition": "1",
            "AvgClickPosition": "1",
        }
        if goals:
            cols = ["CampaignId", "CampaignName", "Impressions", "Clicks",
                    "Cost", "BounceRate", "AvgImpressionPosition",
                    "AvgClickPosition"]
            vals = [base[c] for c in cols]
            for m in models:
                cols += [f"Conversions_5_{m}", f"CostPerConversion_5_{m}",
                         f"Revenue_5_{m}"]
                vals += (["3", "800.00", "15000"] if m == "LC"
                         else ["4", "600.00", "20000"])
        else:
            cols = ["Impressions", "Clicks", "Cost", "Conversions",
                    "BounceRate", "AvgImpressionPosition", "AvgClickPosition"]
            vals = ["1000", "100", "2400.00", "7",
                    "10", "1", "1"]
        return httpx.Response(200, text="\t".join(cols) + "\n"
                              + "\t".join(vals) + "\n")

    respx_mock.post(RURL).mock(side_effect=eff)
    return eff


async def test_compare_multiple_attribution_first_only(respx_mock, tmp_path):
    """Сравнение запрашивает только первую модель и не суммирует модели."""
    _mock_attribution_models(respx_mock)
    _mock_campaigns(respx_mock)
    out = await ACTIONS["stats_compare"].run(_ctx(tmp_path), _cmp_params(
        goals=["5"], primary_goal="5", attribution=["LC", "AUTO"]))
    assert "атрибуция: LC, целей: 1" in out
    assert "AUTO" in out and "не учитываются" in out
    assert "| Конверсии (достижения) | 3 | 3 | 0 | 0.00% |" in out
    assert "| CPA, ₽ | 800.00 | 800.00 | 0.00 | 0.00% |" in out

    out1 = await ACTIONS["stats_compare"].run(_ctx(tmp_path), _cmp_params(
        goals=["5"], primary_goal="5", attribution=["LC"]))
    assert "не учитываются" not in out1
    assert "| Конверсии (достижения) | 3 | 3 | 0 | 0.00% |" in out1


async def test_metrika_cpa_exact_id_before_shift(tmp_path, monkeypatch):
    """Точный ID для всех раньше ID+1e8: 1 не крадёт визиты 100000001."""
    async def _direct(*a):
        return {"1": {"name": "Окна", "clicks": 100, "cost": "9000"},
                "100000001": {"name": "Двери", "clicks": 50, "cost": "2400"}}, []
    async def _goals(*a, **k):
        return ["5"], {"5": "g"}, ""
    async def _table(*a, **k):
        return {"data": [{"dimensions": [{"id": "100000001", "name": "Двери"}],
                          "metrics": [50, 10, 10]}]}
    async def _login(*a):
        return {"1": "Окна", "100000001": "Двери"}, []
    for n, f in (("_direct_campaigns", _direct), ("resolve_goals", _goals),
                 ("stat_table", _table), ("_login_campaigns", _login)):
        monkeypatch.setattr(mc, n, f)
    out = await ACTIONS["metrika_direct_cpa"].run(
        _ctx(tmp_path),
        ACTIONS["metrika_direct_cpa"].params(account="l1", counter_id=9),
    )
    row1 = _pick(out, "| Окна (1) |")[0]
    row2 = _pick(out, "| Двери (100000001) |")[0]
    assert "| 9 000.00 | 100 | 0 | 0.0% | — | 0 |" in row1
    assert "| 2 400.00 | 50 | 50 | 100.0% | 10.0% | 10 | 20.0% | 240.00 |" in row2
    assert "| ID |" in row2
    assert "| ID+сдвиг |" not in out


@pytest.mark.parametrize("name", ["stats_campaigns", "stats_custom"])
async def test_agg_error_no_fake_lc_conversions_line(respx_mock, tmp_path, name):
    """При сбое агрегата у кабинета с целями строку «все цели, LC» не выводим."""
    _mock_direct(respx_mock, fail_agg="l2")
    kw = {}
    if name == "stats_custom":
        kw["field_names"] = ["CampaignId", "CampaignName", "Impressions",
                             "Clicks", "Cost", "Conversions"]
    out = await _run(name, _ctx(tmp_path, two=True),
                     account="all", goals=["5"], **kw)
    assert "⚠ l2" in out and "bad aggregate" in out
    assert "Расход: 4 800.00 ₽" in out
    assert "Конверсии: 20; CPA: 240.00 ₽" in out
    assert "Конверсии (все цели, LC)" not in out


async def test_agg_error_mixed_no_lc_line(respx_mock, tmp_path, monkeypatch):
    """Смешанный режим (l1 без целей, l2 с целями) — LC-строка не смешивается."""
    _mock_direct(respx_mock, fail_agg="l2")

    async def _eff(ctx, entries, params, errors=None, failed_logins=None):
        return {e.login: ([] if e.login == "l1" else ["5"]) for e in entries}, "explicit"

    monkeypatch.setattr(s, "_effective_goals", _eff)
    out = await _run("stats_campaigns", _ctx(tmp_path, two=True),
                     account="all")
    assert "⚠ l2" in out and "bad aggregate" in out
    assert "Итого по целям" in out
    assert "Итого (все кабинеты)" in out
    assert "Конверсии: 10; CPA: 240.00 ₽" in out
    assert "Конверсии (все цели, LC)" not in out


async def test_agg_error_without_goals_keeps_ordinary_conversions(
        respx_mock, tmp_path):
    """Без целей обычный итог конверсий не пропадает при сбое агрегата."""
    _mock_direct(respx_mock, fail_agg="l2")
    _mock_campaigns(respx_mock)
    out = await _run("stats_campaigns", _ctx(tmp_path, two=True),
                     account="all", with_conversions=True)
    assert "⚠ l2" in out and "bad aggregate" in out
    assert "Конверсии: 100; CPA: 24.00 ₽" in out
    assert "Конверсии (все цели, LC)" not in out
