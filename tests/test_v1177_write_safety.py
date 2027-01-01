"""v1.17.7: безопасность записи — guard, расписание, потерянные обновления,
журнал при сбоях, partial, честный read-back, превью ставок, moderate."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

import directai_mcp.catalog.adgroups as _ag  # noqa: F401 (реестр)
import directai_mcp.catalog.ads as _ads  # noqa: F401 (реестр)
import directai_mcp.catalog.bids as _bids  # noqa: F401 (реестр)
import directai_mcp.catalog.campaigns as _cm  # noqa: F401 (реестр)
import directai_mcp.catalog.extensions as _ext  # noqa: F401 (реестр)
import directai_mcp.catalog.keywords as _kw  # noqa: F401 (реестр)
import directai_mcp.catalog.negatives as _neg  # noqa: F401 (реестр)
import directai_mcp.catalog.retargeting as _ret  # noqa: F401 (реестр)
from directai_mcp.api.direct import DirectClient
from directai_mcp.catalog.adgroups import _verify_adgroups_updated
from directai_mcp.catalog.ads import _verify_ads_state
from directai_mcp.catalog.bids import _verify_bids_set
from directai_mcp.catalog.campaigns import _verify_campaigns_updated
from directai_mcp.catalog.registry import Ctx
from directai_mcp.catalog.retargeting import _verify_list_updated
from directai_mcp.config import AccountEntry, Settings
from directai_mcp.safety.guard import GuardBlocked, check_write
from directai_mcp.server import PLANS, do_apply_write, do_plan_write

H = "https://api.direct.yandex.com/json"
V5 = f"{H}/v5"
V501 = f"{H}/v501"
TEST_NAME = "[TEST DirectAI] Тест"
COMBAT_NAME = "ПОИСК | Бой"


@pytest.fixture(autouse=True)
def _clean_plans(monkeypatch):
    PLANS.clear()
    # Ускоряем паузы ретраев/read-back в тестах.
    async def _fast_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)
    yield
    PLANS.clear()


def _ctx(tmp_path, *, guard=True, mode="block", retargeting=False):
    settings = Settings(
        auth_login="agency-login",
        accounts={"m": AccountEntry(alias="m", login="agency-login")},
        accounts_path=tmp_path / "accounts.toml",
        guard=guard,
        guard_mode=mode,
        retargeting_write_enabled=retargeting,
    )
    return Ctx(settings=settings, token="t", data_dir=tmp_path)


def _entry():
    return AccountEntry(alias="m", login="agency-login")


def _ok(result):
    return httpx.Response(200, json={"result": result})


def _err(code=8000, text="bad"):
    return httpx.Response(200, json={"error": {"error_code": code, "error_string": text}})


def _pid(out):
    assert out.startswith("План "), out
    return out.split()[1].rstrip(":")


def _journal_rows(tmp_path):
    path = tmp_path / "journal.sqlite"
    if not path.exists():
        return []
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM operations ORDER BY id")]
    finally:
        conn.close()


def _plan_status(tmp_path, plan_id):
    doc = json.loads((tmp_path / "plans" / f"{plan_id}.json").read_text("utf8"))
    return doc.get("status")


# -- общий мир для guard -----------------------------------------------------


def _mock_world(respx_mock, *, camp_name=COMBAT_NAME, tt=None):
    def campaigns(request):
        body = json.loads(request.content)
        method = body.get("method")
        if method == "update":
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": camp_name, "Type": "TEXT_CAMPAIGN",
            "State": "ON",
            "NegativeKeywords": {"Items": []},
            "ExcludedSites": {"Items": []},
            **({"TimeTargeting": tt} if tt is not None else {}),
        }]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=campaigns)
        respx_mock.post(f"{H}/{version}/adgroups").mock(return_value=_ok({
            "AdGroups": [{"Id": 2, "CampaignId": 1, "Name": "g",
                          "RegionIds": [225], "RestrictedRegionIds": [],
                          "NegativeKeywords": {"Items": []}}]}))
    respx_mock.post(f"{V5}/keywords").mock(return_value=_ok({
        "Keywords": [{"Id": 3, "Keyword": "x", "AdGroupId": 2,
                      "CampaignId": 1, "State": "ON"}]}))
    respx_mock.post(f"{V5}/dictionaries").mock(return_value=_ok({
        "GeoRegions": [
            {"GeoRegionId": 225, "GeoRegionName": "Россия"},
            {"GeoRegionId": 213, "GeoRegionName": "Москва"},
        ]}))
    respx_mock.post(f"{V5}/ads").mock(return_value=_ok({
        "Ads": [{"Id": 9, "AdGroupId": 2, "CampaignId": 1,
                 "State": "ON", "Status": "ACCEPTED"}]}))
    respx_mock.post(f"{V5}/bidmodifiers").mock(return_value=_ok({
        "BidModifiers": [{"Id": 5, "CampaignId": 1, "AdGroupId": None,
                          "Level": "CAMPAIGN", "Type": "DESKTOP_ADJUSTMENT",
                          "DesktopAdjustment": {"BidModifier": 0}}]}))


# -- 1. guard: реальные поля моделей -----------------------------------------


GUARD_CASES = [
    ("adgroups_create", {
        "groups": [{"name": "n", "campaign_id": 1, "region_ids": [225]}]}),
    ("adgroups_update", {"groups": [{"id": 2, "name": "new"}]}),
    ("keywords_update", {"items": [{"id": 3, "keyword": "y"}]}),
    ("campaigns_state", {"campaign_ids": [1], "operation": "suspend"}),
    ("ads_state", {"ad_ids": [9], "operation": "suspend"}),
    ("negatives_set", {
        "campaign_ids": [1], "negatives": ["x"], "mode": "replace"}),
    ("campaigns_update", {"campaign_ids": [1], "negatives": ["x"]}),
    ("bid_modifiers_set", {"delete_ids": [5]}),
]


@pytest.mark.parametrize("action,params", GUARD_CASES)
async def test_guard_block_refuses_combat_campaign(
    respx_mock, tmp_path, action, params
):
    _mock_world(respx_mock)
    out = await do_plan_write(
        _ctx(tmp_path), action, {"account": "m", **params})
    assert out.startswith("Заблокировано защитой"), out
    assert len(PLANS) == 0


@pytest.mark.parametrize("action,params", GUARD_CASES)
async def test_guard_confirm_marks_danger(
    respx_mock, tmp_path, action, params
):
    _mock_world(respx_mock)
    out = await do_plan_write(
        _ctx(tmp_path, mode="confirm"), action, {"account": "m", **params})
    assert out.startswith("План "), out
    assert "ОПАСНАЯ ОПЕРАЦИЯ" in out, out
    assert "нужно подтверждение владельца" in out, out


@pytest.mark.parametrize("action,params", [
    ("adgroups_create", {"groups": []}),
    ("adgroups_update", {"groups": []}),
    ("keywords_update", {"items": []}),
    ("keywords_state", {"keyword_ids": []}),
    ("campaigns_state", {"campaign_ids": []}),
    ("ads_state", {"ad_ids": []}),
])
async def test_guard_empty_ids_hard_block(tmp_path, action, params):
    with pytest.raises(GuardBlocked):
        await check_write(
            _ctx(tmp_path), None, "agency-login", action, params)


async def test_guard_combat_allowed_still_pass(respx_mock, tmp_path):
    _mock_world(respx_mock)
    respx_mock.post(f"{V5}/keywordbids").mock(return_value=_ok({
        "KeywordBids": [{"KeywordId": 3, "AdGroupId": 2, "CampaignId": 1,
                         "Search": {"Bid": 1_000_000}}]}))
    ctx = _ctx(tmp_path)
    cases = [
        ("adgroups_update", {
            "groups": [{"id": 2, "regions": ["Россия"],
                        "regions_mode": "add"}]}),
        ("keywords_state", {"keyword_ids": [3], "operation": "suspend"}),
        ("negatives_set", {"campaign_ids": [1], "negatives": ["x"],
                           "mode": "add"}),
        ("campaigns_update", {"campaign_ids": [1],
                              "excluded_sites": ["ok.ru"]}),
        ("bids_set", {"campaign_ids": [1], "search_bid": 5}),
    ]
    for action, params in cases:
        out = await do_plan_write(
            ctx, action, {"account": "m", **params})
        assert out.startswith("План "), (action, out)


# -- 2. расписание: проценты не теряются -------------------------------------


def _pct_items(pct=50):
    return [",".join([str(d)] + [str(pct)] * 24) for d in range(1, 8)]


async def test_schedule_preserves_untouched_day_percent(respx_mock, tmp_path):
    tt = {"Schedule": {"Items": _pct_items(50)},
          "ConsiderWorkingWeekends": "NO"}
    _mock_world(respx_mock, camp_name=TEST_NAME, tt=tt)
    out = await do_plan_write(_ctx(tmp_path), "campaigns_update", {
        "account": "m", "campaign_ids": [1],
        "schedule": {"days": [6], "from_hour": 10, "to_hour": 18}})
    pid = _pid(out)
    plan = PLANS.peek(pid)
    items = plan.requests[0][2]["Campaigns"][0]["TimeTargeting"]["Schedule"]["Items"]
    by_day = {raw.split(",")[0]: raw for raw in items}
    for day in ("1", "2", "3", "4", "5", "7"):
        assert by_day[day] == ",".join([day] + ["50"] * 24), by_day[day]
    day6 = by_day["6"].split(",")[1:]
    assert day6 == ["100" if 10 <= h < 18 else "0" for h in range(24)]
    assert "50%" in out and "Пн–Пт 00:00–24:00 (50%)" in out


async def test_schedule_verify_compares_percentages(respx_mock, tmp_path):
    sent_items = [",".join([str(d)] + (["50"] * 24 if d == 1 else ["0"] * 24))
                  for d in range(1, 8)]
    sent = {"Schedule": {"Items": sent_items}}
    plan = SimpleNamespace(
        params={"campaign_ids": [1]},
        requests=[("campaigns", "update", {"Campaigns": [
            {"Id": 1, "TimeTargeting": sent}]}, "v5")])
    wrong_items = [",".join([str(d)] + (["100"] * 24 if d == 1 else ["0"] * 24))
                   for d in range(1, 8)]
    respx_mock.post(f"{V5}/campaigns").mock(return_value=_ok({
        "Campaigns": [{"Id": 1,
                       "TimeTargeting": {"Schedule": {"Items": wrong_items}}}]}))
    res = await _verify_campaigns_updated(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is False
    assert "1.schedule" in res["note"]
    respx_mock.post(f"{V5}/campaigns").mock(return_value=_ok({
        "Campaigns": [{"Id": 1, "TimeTargeting": sent}]}))
    res = await _verify_campaigns_updated(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is True


# -- 3. потерянное обновление ------------------------------------------------


async def test_lost_update_negatives_two_add_plans(respx_mock, tmp_path):
    state = {"items": []}
    writes = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            writes["n"] += 1
            state["items"] = list(
                body["params"]["Campaigns"][0]["NegativeKeywords"]["Items"])
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
            "NegativeKeywords": {"Items": list(state["items"])}}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    out1 = await do_plan_write(ctx, "negatives_set", {
        "account": "m", "campaign_ids": [1], "negatives": ["один"]})
    out2 = await do_plan_write(ctx, "negatives_set", {
        "account": "m", "campaign_ids": [1], "negatives": ["два"]})
    pid1, pid2 = _pid(out1), _pid(out2)
    res1 = await do_apply_write(ctx, pid1)
    assert "статус applied" in res1, res1
    res2 = await do_apply_write(ctx, pid2)
    assert "состояние изменилось после создания плана, пересоберите план" in res2
    assert writes["n"] == 1
    assert state["items"] == ["один"]
    rows = _journal_rows(tmp_path)
    assert any("состояние изменилось после создания плана" in r["summary"]
               for r in rows)
    assert _plan_status(tmp_path, pid2) == "failed"


async def test_lost_update_order_of_set_ignored(respx_mock, tmp_path):
    state = {"items": ["a", "b"]}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            state["items"] = list(
                body["params"]["Campaigns"][0]["NegativeKeywords"]["Items"])
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
            "NegativeKeywords": {"Items": list(state["items"])}}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "negatives_set", {
        "account": "m", "campaign_ids": [1], "negatives": ["c"]})
    pid = _pid(out)
    state["items"] = ["b", "a"]  # тот же набор, другой порядок
    res = await do_apply_write(ctx, pid)
    assert "статус applied" in res, res


async def test_lost_update_excluded_sites(respx_mock, tmp_path):
    state = {"sites": []}
    writes = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            writes["n"] += 1
            state["sites"] = list(
                body["params"]["Campaigns"][0]["ExcludedSites"]["Items"])
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
            "ExcludedSites": {"Items": list(state["sites"])}}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    o1 = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1], "excluded_sites": ["a.ru"]})
    o2 = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1], "excluded_sites": ["b.ru"]})
    r1 = await do_apply_write(ctx, _pid(o1))
    assert "статус applied" in r1, r1
    r2 = await do_apply_write(ctx, _pid(o2))
    assert "состояние изменилось после создания плана" in r2
    assert writes["n"] == 1
    assert state["sites"] == ["a.ru"]


async def test_lost_update_schedule(respx_mock, tmp_path):
    state = {"items": _pct_items(50)}
    writes = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            writes["n"] += 1
            state["items"] = list(
                body["params"]["Campaigns"][0]["TimeTargeting"]["Schedule"]["Items"])
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
            "TimeTargeting": {"Schedule": {"Items": list(state["items"])},
                              "ConsiderWorkingWeekends": "NO"}}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    o1 = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1],
        "schedule": {"days": [6], "hours": [10]}})
    o2 = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1],
        "schedule": {"days": [7], "hours": [11]}})
    r1 = await do_apply_write(ctx, _pid(o1))
    assert "статус applied" in r1, r1
    r2 = await do_apply_write(ctx, _pid(o2))
    assert "состояние изменилось после создания плана" in r2
    assert writes["n"] == 1


async def test_lost_update_adgroup_regions(respx_mock, tmp_path):
    _mock_world(respx_mock, camp_name=TEST_NAME)
    state = {"regions": [225]}
    writes = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            writes["n"] += 1
            state["regions"] = list(
                body["params"]["AdGroups"][0]["RegionIds"])
            return _ok({"UpdateResults": [{"Id": 2}]})
        return _ok({"AdGroups": [{
            "Id": 2, "CampaignId": 1, "Name": "g",
            "RegionIds": list(state["regions"]),
            "RestrictedRegionIds": []}]})

    respx_mock.post(f"{V5}/adgroups").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    o1 = await do_plan_write(ctx, "adgroups_update", {
        "account": "m",
        "groups": [{"id": 2, "regions": ["Москва"], "regions_mode": "add"}]})
    o2 = await do_plan_write(ctx, "adgroups_update", {
        "account": "m",
        "groups": [{"id": 2, "regions": ["Россия"], "regions_mode": "add"}]})
    r1 = await do_apply_write(ctx, _pid(o1))
    assert "статус applied" in r1, r1
    r2 = await do_apply_write(ctx, _pid(o2))
    assert "состояние изменилось после создания плана" in r2
    assert writes["n"] == 1
    assert state["regions"] == [213, 225]


def _ad_records():
    return [
        {"Id": 12, "Type": "TEXT_AD", "AdGroupId": 5, "CampaignId": 1,
         "TextAd": {"Title": "Заголовок", "Text": "Текст объявления",
                    "Href": "https://example.com", "DisplayUrlPath": "test",
                    "AdExtensions": []}},
        {"Id": 11, "Type": "RESPONSIVE_AD", "AdGroupId": 5, "CampaignId": 1,
         "ResponsiveAd": {"Titles": [{"Title": "Заголовок"}],
                          "Texts": [{"Text": "Текст объявления"}],
                          "Href": "https://example.com",
                          "DisplayUrlPath": "test", "AdExtensions": []}},
    ]


async def test_lost_update_ad_extensions(respx_mock, tmp_path):
    state = {"ext": []}
    writes = {"n": 0}

    def ads_handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            writes["n"] += 1
            ad = body["params"]["Ads"][0]
            state["ext"] = [
                e["AdExtensionId"]
                for e in (ad.get("TextAd", {}).get("CalloutSetting", {})
                          .get("AdExtensions") or [])]
            return _ok({"UpdateResults": [{"Id": ad["Id"]}]})
        recs = _ad_records()
        recs[0]["TextAd"]["AdExtensions"] = [
            {"AdExtensionId": i} for i in state["ext"]]
        return _ok({"Ads": recs})

    respx_mock.post(f"{V5}/ads").mock(side_effect=ads_handler)
    respx_mock.post(f"{V5}/adextensions").mock(side_effect=lambda req: _ok({
        "AdExtensions": [{"Id": 101}, {"Id": 102}]}
        if json.loads(req.content)["method"] == "get" else {}))
    ctx = _ctx(tmp_path)
    base = {"account": "m", "ad_ids": [12], "display_url_path": "test",
            "extension_mode": "add"}
    o1 = await do_plan_write(ctx, "ads_update",
                             {**base, "ad_extension_ids": [101]})
    o2 = await do_plan_write(ctx, "ads_update",
                             {**base, "ad_extension_ids": [102]})
    r1 = await do_apply_write(ctx, _pid(o1))
    assert "статус applied" in r1, r1
    r2 = await do_apply_write(ctx, _pid(o2))
    assert "состояние изменилось после создания плана" in r2
    assert writes["n"] == 1
    assert state["ext"] == [101]


async def test_lost_update_shared_set(respx_mock, tmp_path):
    _mock_world(respx_mock, camp_name=TEST_NAME)
    state = {"items": []}
    writes = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            writes["n"] += 1
            state["items"] = list(
                body["params"]["NegativeKeywordSharedSets"][0]["NegativeKeywords"])
            return _ok({"UpdateResults": [{"Id": 5}]})
        return _ok({"NegativeKeywordSharedSets": [{
            "Id": 5, "NegativeKeywords": {"Items": list(state["items"])}}]})

    respx_mock.post(f"{V5}/negativekeywordsharedsets").mock(side_effect=handler)
    ctx = _ctx(tmp_path, guard=False)
    o1 = await do_plan_write(ctx, "negatives_set", {
        "account": "m", "update_shared_set": {"id": 5, "negatives": ["a"]}})
    o2 = await do_plan_write(ctx, "negatives_set", {
        "account": "m", "update_shared_set": {"id": 5, "negatives": ["b"]}})
    r1 = await do_apply_write(ctx, _pid(o1))
    assert "статус applied" in r1, r1
    r2 = await do_apply_write(ctx, _pid(o2))
    assert "состояние изменилось после создания плана" in r2
    assert writes["n"] == 1


async def test_precondition_read_error_blocks_write(respx_mock, tmp_path):
    state = {"items": [], "fail": False}
    writes = {"n": 0}

    def handler(request):
        if state["fail"]:
            return _err(53, "auth")
        body = json.loads(request.content)
        if body["method"] == "update":
            writes["n"] += 1
            state["items"] = list(
                body["params"]["Campaigns"][0]["NegativeKeywords"]["Items"])
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
            "NegativeKeywords": {"Items": list(state["items"])}}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "negatives_set", {
        "account": "m", "campaign_ids": [1], "negatives": ["a"]})
    pid = _pid(out)
    state["fail"] = True
    res = await do_apply_write(ctx, pid)
    assert "не удалось перечитать состояние" in res
    assert writes["n"] == 0
    rows = _journal_rows(tmp_path)
    assert rows and rows[-1]["status"] == "failed"


# -- 4. сбой без журнала -----------------------------------------------------


async def test_transport_error_write_is_unverified_and_journaled(
    respx_mock, tmp_path
):
    reads = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "suspend":
            raise httpx.RemoteProtocolError("Server disconnected")
        reads["n"] += 1
        return _ok({"Keywords": [{"Id": 3, "Keyword": "x", "State": "ON",
                                  "CampaignId": 1}]})

    respx_mock.post(f"{V5}/keywords").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "keywords_state", {
        "account": "m", "keyword_ids": [3], "operation": "suspend"})
    pid = _pid(out)
    res = await do_apply_write(ctx, pid)
    assert "статус unverified" in res, res
    assert "Запись журнала" in res
    rows = _journal_rows(tmp_path)
    assert rows and rows[-1]["status"] == "unverified"
    assert _plan_status(tmp_path, pid) != "applying"


async def test_arbitrary_exception_in_apply_is_unverified_and_journaled(
    respx_mock, tmp_path
):
    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "suspend":
            raise RuntimeError("boom")
        return _ok({"Keywords": [{"Id": 3, "Keyword": "x", "State": "ON",
                                  "CampaignId": 1}]})

    respx_mock.post(f"{V5}/keywords").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "keywords_state", {
        "account": "m", "keyword_ids": [3], "operation": "suspend"})
    res = await do_apply_write(ctx, _pid(out))
    assert "статус unverified" in res, res
    assert "boom" in res
    rows = _journal_rows(tmp_path)
    assert rows and rows[-1]["status"] == "unverified"


async def test_arbitrary_exception_in_verify_still_journaled(
    respx_mock, tmp_path
):
    gets = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "suspend":
            return _ok({"SuspendResults": [{"Id": 3}]})
        gets["n"] += 1
        if gets["n"] == 1:
            return _ok({"Keywords": [{"Id": 3, "Keyword": "x", "State": "ON",
                                      "CampaignId": 1}]})
        raise ValueError("read fail")

    respx_mock.post(f"{V5}/keywords").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "keywords_state", {
        "account": "m", "keyword_ids": [3], "operation": "suspend"})
    res = await do_apply_write(ctx, _pid(out))
    assert "статус unverified" in res, res
    assert "read-back не удался" in res
    rows = _journal_rows(tmp_path)
    assert rows and rows[-1]["status"] == "unverified"


async def test_cancelled_error_is_not_swallowed(
    respx_mock, tmp_path, monkeypatch
):
    respx_mock.post(f"{V5}/keywords").mock(return_value=_ok({
        "Keywords": [{"Id": 3, "Keyword": "x", "State": "ON",
                      "CampaignId": 1}]}))
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "keywords_state", {
        "account": "m", "keyword_ids": [3], "operation": "suspend"})
    pid = _pid(out)
    original = DirectClient.call

    async def fake_call(self, service, method, *a, **k):
        if method == "suspend":
            raise asyncio.CancelledError()
        return await original(self, service, method, *a, **k)

    monkeypatch.setattr(DirectClient, "call", fake_call)
    with pytest.raises(asyncio.CancelledError):
        await do_apply_write(ctx, pid)


# -- 5a. ложный failed на 5xx / не-JSON / без result ------------------------


@pytest.mark.parametrize("kind", ["504", "text", "noresult"])
async def test_write_ambiguous_response_unverified_then_confirmed(
    respx_mock, tmp_path, kind
):
    gets = {"n": 0}
    writes = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "suspend":
            writes["n"] += 1
            if kind == "504":
                return httpx.Response(504, text="gateway")
            if kind == "text":
                return httpx.Response(200, text="<html>oops</html>")
            return httpx.Response(200, json={"unexpected": True})
        gets["n"] += 1
        state = "ON" if gets["n"] == 1 else "SUSPENDED"
        return _ok({"Keywords": [{"Id": 3, "Keyword": "x", "State": state,
                                  "CampaignId": 1}]})

    respx_mock.post(f"{V5}/keywords").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "keywords_state", {
        "account": "m", "keyword_ids": [3], "operation": "suspend"})
    res = await do_apply_write(ctx, _pid(out))
    assert writes["n"] == 1
    assert "статус unverified" in res, res
    assert "Read-back: подтверждено read-back." in res, res


async def test_read_5xx_retried(respx_mock, monkeypatch):
    route = respx_mock.post(f"{V5}/campaigns").mock(side_effect=[
        httpx.Response(504, text="gateway"),
        httpx.Response(504, text="gateway"),
        _ok({"Campaigns": [{"Id": 1}]}),
    ])
    client = DirectClient(token="t")
    result = await client.call("campaigns", "get", {}, "login")
    assert result == {"Campaigns": [{"Id": 1}]}
    assert route.call_count == 3
    await client.aclose()


# -- 5b. partial вместо failed ----------------------------------------------


async def test_partial_bid_modifiers_keeps_success_lines(
    respx_mock, tmp_path
):
    calls = {"n": 0}

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "get":
            return _ok({"BidModifiers": [{
                "Id": 5, "CampaignId": 1, "Level": "CAMPAIGN",
                "Type": "DESKTOP_ADJUSTMENT",
                "DesktopAdjustment": {"BidModifier": 50}}]})
        if body["method"] == "add":
            return _ok({"AddResults": [{"Id": 901}]})
        calls["n"] += 1
        return _err(8000, "bad")

    respx_mock.post(f"{V5}/bidmodifiers").mock(side_effect=handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "bid_modifiers_set", {
        "account": "m",
        "add_items": [{"campaign_id": 1, "kind": "DESKTOP",
                       "bid_modifier": 110}],
        "set_items": [{"id": 5, "bid_modifier": 80}],
    })
    res = await do_apply_write(ctx, _pid(out), acknowledge_warnings=True)
    assert "статус partial" in res, res
    assert "901: OK" in res
    assert "Ошибка API" in res
    rows = _journal_rows(tmp_path)
    assert rows[-1]["status"] == "partial"
    assert "AddResults" in (rows[-1]["response_json"] or "")


async def test_partial_negatives_keeps_success_lines(respx_mock, tmp_path):
    def campaigns_handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{"Id": 1, "Name": TEST_NAME,
                                   "Type": "TEXT_CAMPAIGN",
                                   "NegativeKeywords": {"Items": []}}]})

    def adgroups_handler(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            return _err(8000, "bad")
        return _ok({"AdGroups": [{"Id": 2, "CampaignId": 1,
                                  "NegativeKeywords": {"Items": []}}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(
            side_effect=campaigns_handler)
    respx_mock.post(f"{V5}/adgroups").mock(side_effect=adgroups_handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "negatives_set", {
        "account": "m", "campaign_ids": [1], "adgroup_ids": [2],
        "negatives": ["x"], "mode": "add"})
    res = await do_apply_write(ctx, _pid(out))
    assert "статус partial" in res, res
    assert "1: OK" in res
    assert "Ошибка API" in res
    rows = _journal_rows(tmp_path)
    assert rows[-1]["status"] == "partial"
    assert "UpdateResults" in (rows[-1]["response_json"] or "")


async def test_partial_extensions_keeps_success_lines(respx_mock, tmp_path):
    def handler(request):
        body = json.loads(request.content)
        url = str(request.url)
        if url.endswith("/adextensions"):
            if body["method"] == "get":
                return _ok({"AdExtensions": []})
            return _err(8000, "bad")
        if url.endswith("/sitelinks"):
            return _ok({"AddResults": [{"Id": 11}]})
        return _ok({"AddResults": []})

    for svc in ("sitelinks", "adextensions", "adimages"):
        respx_mock.post(f"{V5}/{svc}").mock(side_effect=handler)
    ctx = _ctx(tmp_path, guard=False)
    out = await do_plan_write(ctx, "extensions_create", {
        "account": "m",
        "sitelinks": [{"title": "Каталог",
                       "href": "https://example.com/catalog"}],
        "callouts": ["Доставка"],
    })
    res = await do_apply_write(ctx, _pid(out))
    assert "статус partial" in res, res
    assert "11: OK" in res
    assert "Ошибка API" in res


async def test_partial_ads_update_keeps_success_lines(respx_mock, tmp_path):
    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "get":
            return _ok({"Ads": _ad_records()})
        ad = body["params"]["Ads"][0]
        if ad["Id"] == 12:
            return _ok({"UpdateResults": [{"Id": 12}]})
        return _err(8000, "bad")

    respx_mock.post(f"{V5}/ads").mock(side_effect=handler)
    respx_mock.post(f"{V501}/ads").mock(side_effect=handler)
    ctx = _ctx(tmp_path, guard=False)
    out = await do_plan_write(ctx, "ads_update", {
        "account": "m", "ad_ids": [12, 11], "display_url_path": "test"})
    res = await do_apply_write(ctx, _pid(out))
    assert "статус partial" in res, res
    assert "12: OK" in res
    assert "Ошибка API" in res


# -- 6a. bids_set: read-back реально сверяет ставки -------------------------


@pytest.mark.parametrize("scope,value", [
    ("campaign_ids", 1), ("adgroup_ids", 2)])
async def test_bids_verify_compares_scope_bids(
    respx_mock, tmp_path, scope, value
):
    params = {"account": "m", "search_bid": 50.0, scope: [value]}
    plan = SimpleNamespace(params=params)
    respx_mock.post(f"{V5}/keywordbids").mock(return_value=_ok({
        "KeywordBids": [{"KeywordId": 3, "CampaignId": 1, "AdGroupId": 2,
                         "Search": {"Bid": 1_000_000},
                         "Network": {"Bid": 1_000_000}}]}))
    res = await _verify_bids_set(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is False
    assert "3.search" in res["note"]
    respx_mock.post(f"{V5}/keywordbids").mock(return_value=_ok({
        "KeywordBids": [{"KeywordId": 3, "CampaignId": 1, "AdGroupId": 2,
                         "Search": {"Bid": 50_000_000},
                         "Network": {"Bid": 1_000_000}}]}))
    res = await _verify_bids_set(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is True


# -- 6b. verify сверяет каждое записанное поле ------------------------------


async def test_verify_campaigns_tracking_and_strategy(respx_mock, tmp_path):
    ctx, entry = _ctx(tmp_path), _entry()
    tracking_plan = SimpleNamespace(
        params={"campaign_ids": [1], "tracking_params": "utm_source=yandex"},
        requests=[("campaigns", "update", {"Campaigns": [
            {"Id": 1,
             "UnifiedCampaign": {"TrackingParams": "utm_source=yandex"}}]}, "v501")])
    respx_mock.post(f"{V501}/campaigns").mock(return_value=_ok({
        "Campaigns": [{"Id": 1, "Type": "UNIFIED_CAMPAIGN",
                       "UnifiedCampaign": {"TrackingParams": "utm_source=other"}}]}))
    res = await _verify_campaigns_updated(ctx, entry, tracking_plan)
    assert res["ok"] is False
    assert "tracking_params" in res["note"]
    respx_mock.post(f"{V501}/campaigns").mock(return_value=_ok({
        "Campaigns": [{"Id": 1, "Type": "UNIFIED_CAMPAIGN",
                       "UnifiedCampaign": {"TrackingParams": "utm_source=yandex"}}]}))
    res = await _verify_campaigns_updated(ctx, entry, tracking_plan)
    assert res["ok"] is True

    strategy = {"Search": {"BiddingStrategyType": "HIGHEST_POSITION"}}
    strategy_plan = SimpleNamespace(
        params={"campaign_ids": [1], "strategy": strategy},
        requests=[("campaigns", "update", {"Campaigns": [
            {"Id": 1, "TextCampaign": {"BiddingStrategy": strategy}}]}, "v5")])
    respx_mock.post(f"{V5}/campaigns").mock(return_value=_ok({
        "Campaigns": [{"Id": 1, "TextCampaign": {"BiddingStrategy": {
            "Search": {"BiddingStrategyType": "AVERAGE_CPC"},
            "Network": {"BiddingStrategyType": "SERVING_OFF"}}}}]}))
    res = await _verify_campaigns_updated(ctx, entry, strategy_plan)
    assert res["ok"] is False
    assert "strategy" in res["note"]
    respx_mock.post(f"{V5}/campaigns").mock(return_value=_ok({
        "Campaigns": [{"Id": 1, "TextCampaign": {"BiddingStrategy": {
            "Search": {"BiddingStrategyType": "HIGHEST_POSITION",
                       "AverageBid": 1_000_000},
            "Network": {"BiddingStrategyType": "SERVING_OFF"}}}}]}))
    res = await _verify_campaigns_updated(ctx, entry, strategy_plan)
    assert res["ok"] is True


async def test_verify_adgroups_negatives_and_tracking(respx_mock, tmp_path):
    plan = SimpleNamespace(
        params={"groups": [{"id": 2, "negatives": ["Тест"],
                            "tracking_params": "utm=1"}]},
        requests=[("adgroups", "update", {"AdGroups": [
            {"Id": 2, "NegativeKeywords": {"Items": ["Тест"]},
             "TrackingParams": "utm=1"}]}, "v5")])
    respx_mock.post(f"{V5}/adgroups").mock(return_value=_ok({
        "AdGroups": [{"Id": 2, "Name": "g", "RegionIds": [225],
                      "RestrictedRegionIds": [],
                      "NegativeKeywords": {"Items": ["другое"]},
                      "TrackingParams": "utm=2"}]}))
    res = await _verify_adgroups_updated(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is False
    assert "negatives" in res["note"]
    assert "tracking_params" in res["note"]
    respx_mock.post(f"{V5}/adgroups").mock(return_value=_ok({
        "AdGroups": [{"Id": 2, "Name": "g", "RegionIds": [225],
                      "RestrictedRegionIds": [],
                      "NegativeKeywords": {"Items": ["тест"]},
                      "TrackingParams": "utm=1"}]}))
    res = await _verify_adgroups_updated(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is True


async def test_verify_retargeting_rules_and_description(respx_mock, tmp_path):
    api_rules = [{"Operator": "ALL", "Arguments": [{"ExternalId": 5}]}]
    plan = SimpleNamespace(
        params={"list_id": 1, "description": "new",
                "rules": [{"operator": "ALL",
                           "arguments": [{"external_id": 5}]}]},
        requests=[("retargetinglists", "update", {"RetargetingLists": [
            {"Id": 1, "Description": "new", "Rules": api_rules}]}, "v5")])
    respx_mock.post(f"{V5}/retargetinglists").mock(return_value=_ok({
        "RetargetingLists": [{
            "Id": 1, "Name": "n", "Description": "old",
            "Rules": [{"Operator": "ALL", "Arguments": [{"ExternalId": 6}]}]}]}))
    res = await _verify_list_updated(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is False
    assert "description" in res["note"]
    assert "rules" in res["note"]
    respx_mock.post(f"{V5}/retargetinglists").mock(return_value=_ok({
        "RetargetingLists": [{
            "Id": 1, "Name": "n", "Description": "new",
            "Rules": [{"Operator": "ALL",
                       "Arguments": [{"ExternalId": 5,
                                      "MembershipLifeSpan": 30}]}]}]}))
    res = await _verify_list_updated(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is True


# -- 7. bids_set по кампании/группе: старые ставки и предупреждения --------


async def test_bids_set_scope_preview_and_ratio_warning(respx_mock, tmp_path):
    respx_mock.post(f"{V5}/keywordbids").mock(return_value=_ok({
        "KeywordBids": [
            {"KeywordId": 3, "CampaignId": 1, "AdGroupId": 2,
             "Search": {"Bid": 1_000_000}, "Network": {"Bid": 1_000_000}},
            {"KeywordId": 4, "CampaignId": 1, "AdGroupId": 2,
             "Search": {"Bid": 2_000_000}, "Network": {"Bid": 2_000_000}},
        ]}))
    ctx = _ctx(tmp_path, guard=False)
    out = await do_plan_write(ctx, "bids_set", {
        "account": "m", "campaign_ids": [1], "search_bid": 5000})
    assert out.startswith("План "), out
    assert "фраз: 2" in out
    assert "1.00" in out and "2.00" in out
    assert "порог 2.0" in out
    assert "acknowledge_warnings=true" in out


@pytest.mark.parametrize("extra", [
    {"keyword_ids": [3]},
    {"adgroup_ids": [2]},
])
async def test_bids_set_mixed_scopes_rejected(respx_mock, tmp_path, extra):
    respx_mock.post(f"{V5}/keywordbids").mock(return_value=_ok({
        "KeywordBids": [{"KeywordId": 3, "CampaignId": 1, "AdGroupId": 2,
                         "Search": {"Bid": 1_000_000}}]}))
    ctx = _ctx(tmp_path, guard=False)
    out = await do_plan_write(ctx, "bids_set", {
        "account": "m", "campaign_ids": [1], **extra, "search_bid": 5})
    assert out.startswith("Ошибка подготовки"), out
    assert "что-то одно" in out
    assert len(PLANS) == 0


async def test_bids_set_campaign_and_adgroup_mixed_rejected(
    respx_mock, tmp_path
):
    respx_mock.post(f"{V5}/keywordbids").mock(return_value=_ok({
        "KeywordBids": [{"KeywordId": 3, "CampaignId": 1, "AdGroupId": 2,
                         "Search": {"Bid": 1_000_000}}]}))
    ctx = _ctx(tmp_path, guard=False)
    out = await do_plan_write(ctx, "bids_set", {
        "account": "m", "campaign_ids": [1], "adgroup_ids": [2],
        "search_bid": 5})
    assert out.startswith("Ошибка подготовки"), out
    assert "что-то одно" in out


# -- 8. ads_state moderate: Status, а не State ------------------------------


async def test_ads_state_moderate_uses_status(respx_mock, tmp_path):
    captured = []

    def handler(request):
        body = json.loads(request.content)
        captured.append(body["params"])
        return _ok({"Ads": [{"Id": 9, "State": "OFF",
                             "Status": "PREACCEPTED"}]})

    respx_mock.post(f"{V5}/ads").mock(side_effect=handler)
    plan = SimpleNamespace(params={"ad_ids": [9], "operation": "moderate"})
    res = await _verify_ads_state(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is True, res
    assert any("Status" in (p.get("FieldNames") or []) for p in captured)


async def test_ads_state_moderate_rejected_not_confirmed(respx_mock, tmp_path):
    respx_mock.post(f"{V5}/ads").mock(return_value=_ok({
        "Ads": [{"Id": 9, "State": "OFF", "Status": "REJECTED"}]}))
    plan = SimpleNamespace(params={"ad_ids": [9], "operation": "moderate"})
    res = await _verify_ads_state(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is False
