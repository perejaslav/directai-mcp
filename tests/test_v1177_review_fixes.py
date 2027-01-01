"""v1.17.7 review fixes: все URL замоканы через respx."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest

import directai_mcp.catalog.adgroups as _ag  # noqa: F401
import directai_mcp.catalog.ads as _ads
import directai_mcp.catalog.bids as _bids
import directai_mcp.catalog.extensions as _ext
import directai_mcp.catalog.keywords as _kw  # noqa: F401
import directai_mcp.catalog.negatives as _neg
import directai_mcp.catalog.precondition as _pre
import directai_mcp.catalog.retargeting as _ret  # noqa: F401
from directai_mcp.api.direct import DirectClient
from directai_mcp.catalog.adgroups import _verify_adgroups_updated
from directai_mcp.catalog.campaigns import (
    _fmt_schedule,
    _schedule_pct_by_day,
    _schedule_slots,
    _verify_campaigns_updated,
)
from directai_mcp.catalog.precondition import check_precondition
from directai_mcp.catalog.registry import Ctx
from directai_mcp.catalog.retargeting import _verify_list_updated
from directai_mcp.config import AccountEntry, Settings
from directai_mcp.safety.guard import check_write
from directai_mcp.server import PLANS, do_apply_write, do_plan_write

H = "https://api.direct.yandex.com/json"
V5 = f"{H}/v5"
V501 = f"{H}/v501"
TEST_NAME = "[TEST DirectAI] Тест"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    PLANS.clear()

    async def _fast(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)
    yield
    PLANS.clear()


def _ctx(tmp_path, *, guard=False, token="t"):
    return Ctx(
        settings=Settings(
            auth_login="agency-login",
            accounts={"m": AccountEntry(alias="m", login="agency-login")},
            accounts_path=tmp_path / "accounts.toml",
            guard=guard,
        ),
        token=token,
        data_dir=tmp_path,
    )


def _entry():
    return AccountEntry(alias="m", login="agency-login")


def _ok(result):
    return httpx.Response(200, json={"result": result})


def _err(code=8000, text="bad"):
    return httpx.Response(200, json={"error": {"error_code": code,
                                              "error_string": text}})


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


# -- 1. guard: Levels в bidmodifiers.get ------------------------------------


async def test_guard_bidmodifiers_get_has_levels(respx_mock, tmp_path):
    bodies = []

    def mods(request):
        bodies.append(json.loads(request.content))
        return _ok({"BidModifiers": [{
            "Id": 5, "CampaignId": 1, "AdGroupId": None,
            "Level": "CAMPAIGN", "Type": "DESKTOP_ADJUSTMENT"}]})

    respx_mock.post(f"{V5}/bidmodifiers").mock(side_effect=mods)
    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(return_value=_ok({
            "Campaigns": [{"Id": 1, "Name": TEST_NAME,
                           "Type": "TEXT_CAMPAIGN"}]}))
    ctx = _ctx(tmp_path, guard=True)
    client = ctx.direct()
    try:
        await check_write(ctx, client, "agency-login", "bid_modifiers_set",
                          {"delete_ids": [5]})
    finally:
        await client.aclose()
    assert bodies
    levels = bodies[0]["params"]["SelectionCriteria"].get("Levels")
    assert set(levels) == {"CAMPAIGN", "AD_GROUP"}, bodies[0]


# -- 2. расписание: отсутствующий день = 100% -------------------------------


async def test_missing_schedule_day_is_100pct(respx_mock, tmp_path):
    day1 = "1," + ",".join(["50"] * 24)
    state = {"tt": {"Schedule": {"Items": [day1]},
                    "ConsiderWorkingWeekends": "NO"}}

    def campaigns(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            sent = body["params"]["Campaigns"][0]["TimeTargeting"]["Schedule"]["Items"]
            state["sent"] = sent
            state["tt"] = {"Schedule": {"Items": [sent[0]]},
                           "ConsiderWorkingWeekends": "NO"}
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
            "ExcludedSites": {"Items": []}, "TimeTargeting": state["tt"]}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=campaigns)
    out = await do_plan_write(_ctx(tmp_path), "campaigns_update", {
        "account": "m", "campaign_ids": [1],
        "schedule": {"days": [1], "hours": [10]}})
    pid = _pid(out)
    applied = await do_apply_write(_ctx(tmp_path), pid)
    assert "sent" in state, applied
    rows = {int(r.split(",")[0]): [int(x) for x in r.split(",")[1:]]
            for r in state["sent"]}
    for d in range(2, 8):
        assert all(p == 100 for p in rows[d]), (d, rows[d][:4])
    assert "read-back НЕ подтвердил" not in applied, applied
    # Старые читатели: отсутствующий день — 100%.
    pct = _schedule_pct_by_day(state["tt"])
    assert all(all(p == 100 for p in pct[d]) for d in range(2, 8))
    assert _schedule_pct_by_day(state["tt"])[2] == [100] * 24
    assert len(_schedule_slots(state["tt"])) == 1 + 24 * 6
    assert "Вт–Вс 00:00–24:00 (100%)" in _fmt_schedule(state["tt"])


# -- 3. TrackingParams: только UnifiedCampaignFieldNames --------------------


async def test_tracking_params_not_requested_for_text_campaign(respx_mock, tmp_path):
    bodies = []
    plan = SimpleNamespace(
        params={"campaign_ids": [1], "tracking_params": "utm=1"},
        requests=[("campaigns", "update", {"Campaigns": [
            {"Id": 1, "TextCampaign": {"TrackingParams": "utm=1"}}]}, "v5")])

    def campaigns(request):
        body = json.loads(request.content)
        bodies.append(body["params"])
        return _ok({"Campaigns": [{
            "Id": 1, "Type": "TEXT_CAMPAIGN",
            "TextCampaign": {"TrackingParams": "utm=1"}}]})

    respx_mock.post(f"{V5}/campaigns").mock(side_effect=campaigns)
    res = await _verify_campaigns_updated(_ctx(tmp_path), _entry(), plan)
    assert res["ok"] is False
    assert "не удалось сравнить" in res["note"]
    assert "tracking_params" in res["note"]
    sent = bodies[0]
    assert "TrackingParams" not in sent.get("TextCampaignFieldNames", [])
    assert "TrackingParams" in sent.get("UnifiedCampaignFieldNames", [])

    unified = SimpleNamespace(
        params={"campaign_ids": [1], "tracking_params": "utm=1"},
        requests=[("campaigns", "update", {"Campaigns": [
            {"Id": 1, "UnifiedCampaign": {"TrackingParams": "utm=1"}}]}, "v501")])
    bodies.clear()

    def campaigns_unified(request):
        body = json.loads(request.content)
        bodies.append(body["params"])
        return _ok({"Campaigns": [{
            "Id": 1, "Type": "UNIFIED_CAMPAIGN",
            "UnifiedCampaign": {"TrackingParams": "utm=1"}}]})

    respx_mock.post(f"{V501}/campaigns").mock(side_effect=campaigns_unified)
    res = await _verify_campaigns_updated(_ctx(tmp_path), _entry(), unified)
    assert res["ok"] is True, res
    assert "TextCampaignFieldNames" not in bodies[0]
    assert "TrackingParams" in bodies[0]["UnifiedCampaignFieldNames"]


async def test_tracking_adgroups_and_retargeting_fieldnames_allowed(
    respx_mock, tmp_path
):
    ad_bodies = []
    ad_plan = SimpleNamespace(
        params={"groups": [{"id": 2, "tracking_params": "utm=1",
                            "negatives": None}]},
        requests=[("adgroups", "update", {"AdGroups": [
            {"Id": 2, "TrackingParams": "utm=1"}]}, "v5")])

    def adgroups(request):
        ad_bodies.append(json.loads(request.content)["params"])
        return _ok({"AdGroups": [{
            "Id": 2, "Name": "g", "RegionIds": [225],
            "RestrictedRegionIds": [], "TrackingParams": "utm=1"}]})

    respx_mock.post(f"{V5}/adgroups").mock(side_effect=adgroups)
    res = await _verify_adgroups_updated(_ctx(tmp_path), _entry(), ad_plan)
    assert res["ok"] is True, res
    assert "TrackingParams" in ad_bodies[0]["FieldNames"]

    ret_bodies = []
    ret_plan = SimpleNamespace(
        params={"list_id": 1, "description": "d", "rules": None},
        requests=[("retargetinglists", "update", {"RetargetingLists": [
            {"Id": 1, "Description": "d"}]}, "v5")])

    def retargeting(request):
        ret_bodies.append(json.loads(request.content)["params"])
        return _ok({"RetargetingLists": [{
            "Id": 1, "Name": "n", "Description": "d", "Rules": []}]})

    respx_mock.post(f"{V5}/retargetinglists").mock(side_effect=retargeting)
    res = await _verify_list_updated(_ctx(tmp_path), _entry(), ret_plan)
    assert res["ok"] is True, res
    assert {"Description", "Rules"} <= set(ret_bodies[0]["FieldNames"])


# -- 4. precondition: без пустых массивов полей блоков ----------------------


async def test_precondition_no_empty_block_field_arrays(respx_mock, tmp_path):
    bodies = []

    def campaigns(request):
        body = json.loads(request.content)
        if body["method"] == "get":
            bodies.append(body["params"])
            return _ok({"Campaigns": [{
                "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
                "ExcludedSites": {"Items": []}}]})
        return _ok({"UpdateResults": [{"Id": 1}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=campaigns)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1], "excluded_sites": ["ok.ru"]})
    pid = _pid(out)
    bodies.clear()
    await do_apply_write(ctx, pid, owner_confirmed=True,
                         acknowledge_warnings=True)
    assert bodies
    assert not any("TextCampaignFieldNames" in b for b in bodies), bodies
    assert not any("UnifiedCampaignFieldNames" in b for b in bodies), bodies


# -- 5. precondition: отсутствие объекта в ответе = изменение ---------------


async def test_precondition_detects_deleted_object(respx_mock, tmp_path):
    state = {"exists": True, "updates": 0}

    def campaigns(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            state["updates"] += 1
            return _ok({"UpdateResults": [{"Id": 1}]})
        rows = [{"Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
                 "ExcludedSites": {"Items": []}}] if state["exists"] else []
        return _ok({"Campaigns": rows})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=campaigns)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1], "excluded_sites": ["ok.ru"]})
    pid = _pid(out)
    plan = PLANS.peek(pid)
    state["exists"] = False
    err = await check_precondition(ctx, "agency-login", plan)
    assert err is not None and "не найден" in err
    res = await do_apply_write(ctx, pid, owner_confirmed=True,
                               acknowledge_warnings=True)
    assert "состояние изменилось" in res
    assert state["updates"] == 0


# -- 6. precondition: HolidaysSchedule целиком -------------------------------


async def test_precondition_compares_full_holidays_schedule(respx_mock, tmp_path):
    tt = {
        "Schedule": {"Items": [",".join([str(d)] + ["100"] * 24)
                               for d in range(1, 8)]},
        "ConsiderWorkingWeekends": "NO",
        "HolidaysSchedule": {"SuspendOnHolidays": "YES", "BidPercent": 20,
                             "StartHour": 10, "EndHour": 18},
    }
    state = {"tt": tt}

    def campaigns(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
            "TimeTargeting": state["tt"]}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=campaigns)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1],
        "schedule": {"days": [2], "hours": [10]}})
    plan = PLANS.peek(_pid(out))
    state["tt"] = {**tt, "HolidaysSchedule": {
        "SuspendOnHolidays": "YES", "BidPercent": 30,
        "StartHour": 10, "EndHour": 18}}
    err = await check_precondition(ctx, "agency-login", plan)
    assert err is not None and "TimeTargeting" in err


# -- 7. bids_set по областям: отдельные превью/предупреждения ---------------


async def test_bids_scope_separate_preview_and_warnings(respx_mock, tmp_path):
    respx_mock.post(f"{V5}/keywordbids").mock(return_value=_ok({
        "KeywordBids": [
            {"KeywordId": 3, "CampaignId": 1, "AdGroupId": 2,
             "Search": {"Bid": 1_000_000}},
            {"KeywordId": 4, "CampaignId": 1, "AdGroupId": 2,
             "Search": {"Bid": 2_000_000}},
            {"KeywordId": 5, "CampaignId": 2, "AdGroupId": 3,
             "Search": {"Bid": 10_000_000}},
        ]}))
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "bids_set", {
        "account": "m", "campaign_ids": [1, 2], "search_bid": 5000})
    assert out.startswith("План "), out
    assert "CampaignId 1: поиск: фраз: 2, ставки 1.00–2.00" in out
    assert "CampaignId 2: поиск: фраз: 1, ставки 10.00" in out
    # Одно предупреждение на область и сторону (2 области, поиск).
    ratio_warnings = [ln for ln in out.splitlines()
                      if "худший случай" in ln]
    assert len(ratio_warnings) == 2, out
    assert any("фраз: 2" in ln for ln in ratio_warnings)


async def test_bids_scope_without_phrases_rejected(respx_mock, tmp_path):
    respx_mock.post(f"{V5}/keywordbids").mock(return_value=_ok({
        "KeywordBids": [
            {"KeywordId": 3, "CampaignId": 1, "AdGroupId": 2,
             "Search": {"Bid": 1_000_000}},
        ]}))
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "bids_set", {
        "account": "m", "campaign_ids": [1, 2], "search_bid": 5})
    assert "фразы не найдены" in out and "2" in out
    assert not out.startswith("План ")


# -- 8. лимиты keywordbids.get/set -------------------------------------------


async def test_keywordbids_get_and_set_chunk_limits(respx_mock, tmp_path):
    get_bodies = []

    def handler(request):
        body = json.loads(request.content)
        if body["method"] == "get":
            get_bodies.append(body["params"]["SelectionCriteria"])
            return _ok({"KeywordBids": []})
        return _ok({"SetResults": []})

    respx_mock.post(f"{V5}/keywordbids").mock(side_effect=handler)
    client = DirectClient(token="t")
    try:
        await _bids._current_bids(
            client, "login",
            _bids.BidsSetParams(account="m",
                                adgroup_ids=list(range(1, 1002))))
        await _bids._current_bids(
            client, "login",
            _bids.BidsSetParams(account="m",
                                keyword_ids=list(range(1, 10002))))
    finally:
        await client.aclose()
    ad_chunks = [b for b in get_bodies if "AdGroupIds" in b]
    kw_chunks = [b for b in get_bodies if "KeywordIds" in b]
    assert [len(c["AdGroupIds"]) for c in ad_chunks] == [1000, 1]
    assert [len(c["KeywordIds"]) for c in kw_chunks] == [10000, 1]

    # set: 11 кампаний -> два запроса (10 + 1), не один на 11.
    set_bodies = []

    def set_handler(request):
        body = json.loads(request.content)
        if body["method"] == "get":
            ids = body["params"]["SelectionCriteria"].get("CampaignIds", [])
            return _ok({"KeywordBids": [
                {"KeywordId": 100 + i, "CampaignId": cid, "AdGroupId": 1,
                 "Search": {"Bid": 1_000_000}} for i, cid in enumerate(ids)]})
        set_bodies.append(body["params"])
        return _ok({"SetResults": [
            {"CampaignId": b["CampaignId"]}
            for b in body["params"]["KeywordBids"]]})

    respx_mock.post(f"{V5}/keywordbids").mock(side_effect=set_handler)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "bids_set", {
        "account": "m", "campaign_ids": list(range(1, 12)), "search_bid": 5})
    pid = _pid(out)
    plan = PLANS.peek(pid)
    assert len(plan.requests) == 2, plan.requests
    assert [len(r[2]["KeywordBids"]) for r in plan.requests] == [10, 1]
    await do_apply_write(ctx, pid)


# -- 9. накопленные строки и ответы -----------------------------------------


async def test_partial_keeps_all_responses(respx_mock, tmp_path):
    calls = {"n": 0}

    def mods(request):
        body = json.loads(request.content)
        if body["method"] == "set" and calls["n"] == 0:
            calls["n"] += 1
            return _ok({"SetResults": [
                {"Id": 1},
                {"Errors": [{"Code": 5005, "Message": "bad"}]}]})
        return _ok({"SetResults": [{"Id": 2}]})

    respx_mock.post(f"{V5}/bidmodifiers").mock(side_effect=mods)
    plan = SimpleNamespace(
        requests=[
            ("bidmodifiers", "set", {"BidModifiers": [
                {"Id": 1, "BidModifier": 100},
                {"Id": 3, "BidModifier": 110}]}, "v5"),
            ("bidmodifiers", "set", {"BidModifiers": [
                {"Id": 2, "BidModifier": 120}]}, "v5"),
        ],
        params={},
    )
    res = await _bids._apply_modifiers(
        _ctx(tmp_path), _entry(), plan)
    assert res["status"] == "partial", res
    assert len(res["response"].get("responses") or []) == 2, res["response"]


async def test_unverified_after_success_keeps_lines_and_responses(
    respx_mock, tmp_path
):
    calls = {"n": 0}

    def mods(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return _ok({"SetResults": [{"Id": 1}]})
        raise httpx.RemoteProtocolError("Server disconnected")

    respx_mock.post(f"{V5}/bidmodifiers").mock(side_effect=mods)
    plan = SimpleNamespace(
        requests=[
            ("bidmodifiers", "set", {"BidModifiers": [
                {"Id": 1, "BidModifier": 110}]}, "v5"),
            ("bidmodifiers", "set", {"BidModifiers": [
                {"Id": 2, "BidModifier": 120}]}, "v5"),
        ],
        params={},
    )
    res = await _bids._apply_modifiers(_ctx(tmp_path), _entry(), plan)
    assert res["status"] == "unverified", res
    assert any("1: OK" in ln for ln in res["lines"]), res["lines"]
    assert len(res["response"].get("responses") or []) == 1


async def test_bids_apply_partial_and_unverified_keep_responses(
    respx_mock, tmp_path
):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return _ok({"SetResults": [{"KeywordId": 1},
                                       {"Errors": [{"Code": 5005, "Message": "x"}]}]})
        return _ok({"SetResults": [{"KeywordId": 2}]})

    respx_mock.post(f"{V5}/keywordbids").mock(side_effect=handler)
    plan = SimpleNamespace(requests=[
        ("keywordbids", "set", {"KeywordBids": [
            {"KeywordId": 1, "SearchBid": 1},
            {"KeywordId": 2, "SearchBid": 1}]}, "v5"),
        ("keywordbids", "set", {"KeywordBids": [
            {"KeywordId": 3, "SearchBid": 1}]}, "v5"),
    ])
    res = await _bids._apply_bid_results(_ctx(tmp_path), _entry(), plan,
                                         "SetResults")
    assert res["status"] == "partial"
    assert len(res["response"].get("responses") or []) == 2

    calls["n"] = 0

    def unverified(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return _ok({"SetResults": [{"KeywordId": 1}]})
        raise httpx.RemoteProtocolError("Server disconnected")

    respx_mock.post(f"{V5}/keywordbids").mock(side_effect=unverified)
    plan2 = SimpleNamespace(requests=[
        ("keywordbids", "set", {"KeywordBids": [
            {"KeywordId": 1, "SearchBid": 1}]}, "v5"),
        ("keywordbids", "set", {"KeywordBids": [
            {"KeywordId": 2, "SearchBid": 1}]}, "v5"),
    ])
    res = await _bids._apply_bid_results(_ctx(tmp_path), _entry(), plan2,
                                         "SetResults")
    assert res["status"] == "unverified"
    assert any("1: OK" in ln for ln in res["lines"]), res["lines"]
    assert len(res["response"].get("responses") or []) == 1


async def test_multi_request_applies_keep_unverified_accumulated(
    respx_mock, tmp_path
):
    calls = {"n": 0}

    def second_fails(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return _ok({"UpdateResults": [{"Id": 1}]})
        raise httpx.RemoteProtocolError("Server disconnected")

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=second_fails)
        respx_mock.post(f"{H}/{version}/adgroups").mock(side_effect=second_fails)
    plan = SimpleNamespace(requests=[
        ("campaigns", "update", {"Campaigns": [{"Id": 1}]}, "v5"),
        ("adgroups", "update", {"AdGroups": [{"Id": 2}]}, "v5")])
    res = await _neg._apply_negatives_set(_ctx(tmp_path), _entry(), plan)
    assert res["status"] == "unverified"
    assert any("1: OK" in ln for ln in res["lines"]), res["lines"]
    assert "campaigns.update" in res["response"]

    calls["n"] = 0

    def ext_handler(request):
        calls["n"] += 1
        if str(request.url).endswith("/sitelinks"):
            return _ok({"AddResults": [{"Id": 11}]})
        if calls["n"] == 1:
            return _ok({"AddResults": [{"Id": 11}]})
        raise httpx.RemoteProtocolError("Server disconnected")

    respx_mock.post(f"{V5}/sitelinks").mock(side_effect=ext_handler)
    respx_mock.post(f"{V5}/adextensions").mock(
        side_effect=httpx.RemoteProtocolError("Server disconnected"))
    ext_plan = SimpleNamespace(requests=[
        ("sitelinks", "add", {"SitelinksSets": [{"Sitelinks": []}]}, "v5"),
        ("adextensions", "add", {"AdExtensions": [{"Callout": {"CalloutText": "x"}}]}, "v5")])
    res = await _ext._apply_extensions_create(_ctx(tmp_path), _entry(), ext_plan)
    assert res["status"] == "unverified"
    assert any("11: OK" in ln for ln in res["lines"]), res["lines"]
    assert "sitelinks.add" in res["response"]

    calls["n"] = 0

    def ads_handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return _ok({"UpdateResults": [{"Id": 12}]})
        raise httpx.RemoteProtocolError("Server disconnected")

    respx_mock.post(f"{V5}/ads").mock(side_effect=ads_handler)
    respx_mock.post(f"{V501}/ads").mock(
        side_effect=httpx.RemoteProtocolError("Server disconnected"))
    ads_plan = SimpleNamespace(requests=[
        ("ads", "update", {"Ads": [{"Id": 12}]}, "v5"),
        ("ads", "update", {"Ads": [{"Id": 13}]}, "v501")])
    res = await _ads._apply_ads_update(_ctx(tmp_path), _entry(), ads_plan)
    assert res["status"] == "unverified"
    assert any("12: OK" in ln for ln in res["lines"]), res["lines"]
    assert "ads.update.v5" in res["response"]


# -- 10. precondition через ctx.direct(): запросы в статистике -------------


async def test_precondition_requests_counted_in_ctx_stats(respx_mock, tmp_path):
    def campaigns(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            return _ok({"UpdateResults": [{"Id": 1}]})
        return _ok({"Campaigns": [{
            "Id": 1, "Name": TEST_NAME, "Type": "TEXT_CAMPAIGN",
            "ExcludedSites": {"Items": []}}]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=campaigns)
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1], "excluded_sites": ["ok.ru"]})
    pid = _pid(out)
    plan = PLANS.peek(pid)
    before = ctx.collect_net().requests
    await check_precondition(ctx, "agency-login", plan)
    after = ctx.collect_net().requests
    assert after > before


# -- 11. check_precondition не роняет apply без журнала ---------------------


async def test_precondition_exception_still_writes_journal(
    respx_mock, tmp_path, monkeypatch
):
    respx_mock.post(f"{V5}/keywords").mock(return_value=_ok({
        "Keywords": [{"Id": 3, "Keyword": "x", "State": "ON",
                      "CampaignId": 1}]}))
    ctx = _ctx(tmp_path)
    out = await do_plan_write(ctx, "keywords_state", {
        "account": "m", "keyword_ids": [3], "operation": "suspend"})
    pid = _pid(out)

    async def boom(*_a, **_k):
        raise RuntimeError("constructor failed")

    monkeypatch.setattr(_pre, "check_precondition", boom)
    res = await do_apply_write(ctx, pid)
    assert "не удалось перечитать состояние перед записью" in res, res
    rows = _journal_rows(tmp_path)
    assert rows and rows[-1]["status"] == "failed"
    assert "Запись журнала" in res


# -- 12. токен не попадает в ответ и журнал ---------------------------------


async def test_exception_with_token_redacted_in_answer_and_journal(
    respx_mock, tmp_path
):
    token = "super-secret-token-12345"

    def keywords(request):
        body = json.loads(request.content)
        if body["method"] == "suspend":
            raise RuntimeError(f"boom {token}")
        return _ok({"Keywords": [{"Id": 3, "Keyword": "x", "State": "ON",
                                  "CampaignId": 1}]})

    respx_mock.post(f"{V5}/keywords").mock(side_effect=keywords)
    ctx = _ctx(tmp_path, token=token)
    out = await do_plan_write(ctx, "keywords_state", {
        "account": "m", "keyword_ids": [3], "operation": "suspend"})
    res = await do_apply_write(ctx, _pid(out))
    assert token not in res, res
    rows = _journal_rows(tmp_path)
    assert rows
    blob = json.dumps(rows[-1], ensure_ascii=False)
    assert token not in blob, blob
    assert not hasattr(_pre, "_campaign_block")
