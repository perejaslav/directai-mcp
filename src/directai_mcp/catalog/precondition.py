"""v1.17.7: защита от потерянного обновления.

Перед записью перечитываем те же поля, что читал prepare, и сравниваем со
снимком из плана. Изменилось или перечитать не удалось — ничего не пишем.
"""

from __future__ import annotations

from typing import Any

CONFLICT_TEXT = (
    "состояние изменилось после создания плана, пересоберите план"
)
READ_ERROR_PREFIX = "не удалось перечитать состояние перед записью"


def _norm_neg_list(values: object) -> list[str]:
    from directai_mcp.catalog.negatives import _items, _norm_negative

    items = values.get("Items") if isinstance(values, dict) else values
    if not isinstance(items, list):
        items = _items(values)
    return sorted({_norm_negative(p) for p in items} - {""})


def _norm_sites(values: object) -> list[str]:
    raw = values.get("Items") if isinstance(values, dict) else values
    return sorted({str(s).strip().casefold() for s in (raw or [])
                   if str(s).strip()})


def _canon(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _canon(v) for k, v in sorted(value.items(), key=lambda x: str(x[0]))}
    if isinstance(value, list):
        return sorted((_canon(v) for v in value), key=repr)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return ""
    return str(value)


def _norm_text(value: object) -> str:
    return "" if value is None else str(value)


async def _read_campaigns(client, login, ids, version, field_names, block_fields):
    read_params: dict = {
        "SelectionCriteria": {"Ids": sorted({int(i) for i in ids})},
        "FieldNames": field_names,
    }
    if block_fields:
        read_params["TextCampaignFieldNames"] = list(block_fields)
        read_params["UnifiedCampaignFieldNames"] = list(block_fields)
    items = await client.get_all(
        "campaigns",
        read_params,
        login,
        "Campaigns",
        version,
    )
    return {int(i["Id"]): i for i in items if isinstance(i, dict) and i.get("Id") is not None}


async def _read_adgroups(client, login, ids, fields):
    items = await client.get_all(
        "adgroups",
        {"SelectionCriteria": {"Ids": sorted({int(i) for i in ids})},
         "FieldNames": fields},
        login,
        "AdGroups",
    )
    return {int(i["Id"]): i for i in items if isinstance(i, dict) and i.get("Id") is not None}


async def check_precondition(ctx, entry_login: str, plan) -> str | None:
    """None — состояние не изменилось; иначе текст отказа (без записи)."""
    pre = getattr(plan, "precondition", None)
    if not pre:
        return None
    action = plan.action
    client = None
    try:
        client = ctx.direct()
        changed: list[str] = []
        if action == "negatives_set":
            camps = pre.get("campaigns") or {}
            if camps:
                current = await _read_campaigns(
                    client, entry_login, list(camps), "v501",
                    ["Id", "NegativeKeywords"], [])
                for cid_s, expected in camps.items():
                    if int(cid_s) not in current:
                        changed.append(f"кампания {cid_s}: не найдена")
                        continue
                    got = _norm_neg_list(
                        current[int(cid_s)].get("NegativeKeywords"))
                    if got != list(expected):
                        changed.append(f"кампания {cid_s}: NegativeKeywords")
            groups = pre.get("adgroups") or {}
            if groups:
                current = await _read_adgroups(
                    client, entry_login, list(groups),
                    ["Id", "NegativeKeywords"])
                for gid_s, expected in groups.items():
                    if int(gid_s) not in current:
                        changed.append(f"группа {gid_s}: не найдена")
                        continue
                    got = _norm_neg_list(
                        current[int(gid_s)].get("NegativeKeywords"))
                    if got != list(expected):
                        changed.append(f"группа {gid_s}: NegativeKeywords")
            shared = pre.get("shared_set")
            if shared:
                sid = int(shared["id"])
                items = await client.get_all(
                    "negativekeywordsharedsets",
                    {"SelectionCriteria": {"Ids": [sid]},
                     "FieldNames": ["Id", "Name", "NegativeKeywords"]},
                    entry_login,
                    "NegativeKeywordSharedSets",
                )
                cur = next((i for i in items
                            if isinstance(i, dict) and i.get("Id") == sid), None)
                if cur is None:
                    changed.append(f"набор {sid}: не найден")
                else:
                    if "name" in shared and _norm_text(cur.get("Name")) != _norm_text(shared.get("name")):
                        changed.append(f"набор {sid}: Name")
                    if "negatives" in shared and _norm_neg_list(
                            cur.get("NegativeKeywords")) != list(shared["negatives"]):
                        changed.append(f"набор {sid}: NegativeKeywords")
        elif action == "campaigns_update":
            camps = pre.get("campaigns") or {}
            if camps:
                need_neg = any("negatives" in v for v in camps.values())
                need_sites = any("excluded_sites" in v for v in camps.values())
                need_tt = any("schedule" in v for v in camps.values())
                field_names = ["Id", "Type"]
                if need_neg:
                    field_names.append("NegativeKeywords")
                if need_sites:
                    field_names.append("ExcludedSites")
                if need_tt:
                    field_names.append("TimeTargeting")
                current = await _read_campaigns(
                    client, entry_login, list(camps), "v501", field_names, [])
                from directai_mcp.catalog.campaigns import (
                    _schedule_holidays,
                    _schedule_pct_rows,
                )
                for cid_s, expected in camps.items():
                    if int(cid_s) not in current:
                        changed.append(f"кампания {cid_s}: не найдена")
                        continue
                    cur = current[int(cid_s)]
                    if ("negatives" in expected and _norm_neg_list(
                            cur.get("NegativeKeywords")) != list(expected["negatives"])):
                        changed.append(f"{cid_s}: NegativeKeywords")
                    if ("excluded_sites" in expected and _norm_sites(
                            cur.get("ExcludedSites")) != list(expected["excluded_sites"])):
                        changed.append(f"{cid_s}: ExcludedSites")
                    if "schedule" in expected:
                        tt = cur.get("TimeTargeting")
                        rows = _schedule_pct_rows(tt)
                        got = {
                            "schedule": rows,
                            "consider": str(
                                (tt or {}).get("ConsiderWorkingWeekends") or "NO"
                                if isinstance(tt, dict) else "NO"),
                            "holidays": _schedule_holidays(tt),
                        }
                        if got != expected["schedule"]:
                            changed.append(f"{cid_s}: TimeTargeting")
        elif action == "adgroups_update":
            groups = pre.get("groups") or {}
            if groups:
                need_neg = any("negatives" in v for v in groups.values())
                fields = ["Id", "RegionIds", "RestrictedRegionIds"]
                if need_neg:
                    fields.append("NegativeKeywords")
                current = await _read_adgroups(
                    client, entry_login, list(groups), fields)
                from directai_mcp.catalog.adgroups import _signed
                for gid_s, expected in groups.items():
                    if int(gid_s) not in current:
                        changed.append(f"группа {gid_s}: не найдена")
                        continue
                    cur = current[int(gid_s)]
                    if "regions" in expected:
                        got_regions = sorted(
                            set(_signed(cur.get("RegionIds")))
                            | {-r for r in _signed(cur.get("RestrictedRegionIds"))})
                        if got_regions != list(expected["regions"]):
                            changed.append(f"{gid_s}: RegionIds")
                    if ("negatives" in expected and _norm_neg_list(
                            cur.get("NegativeKeywords")) != list(expected["negatives"])):
                        changed.append(f"{gid_s}: NegativeKeywords")
        elif action == "ads_update":
            ads = pre.get("ads") or {}
            if ads:
                from directai_mcp.catalog.ads import _ADS_GET_BODY, ext_ids
                items = await client.get_all(
                    "ads",
                    {"SelectionCriteria": {"Ids": sorted(int(i) for i in ads)},
                     **_ADS_GET_BODY},
                    entry_login,
                    "Ads",
                )
                current = {int(i["Id"]): i for i in items
                           if isinstance(i, dict) and i.get("Id") is not None}
                for aid_s, expected in ads.items():
                    if int(aid_s) not in current:
                        changed.append(f"объявление {aid_s}: не найдено")
                        continue
                    item = current[int(aid_s)]
                    sub = item.get("TextAd") or item.get("ResponsiveAd") or {}
                    if ext_ids(sub) != list(expected):
                        changed.append(f"{aid_s}: ad_extension_ids")
        elif action == "retargeting_list_update":
            cur_expected = pre.get("list") or {}
            lid = int(pre["id"])
            items = await client.get_all(
                "retargetinglists",
                {"SelectionCriteria": {"Ids": [lid]},
                 "FieldNames": ["Id", "Name", "Description", "Rules"]},
                entry_login,
                "RetargetingLists",
            )
            cur = next((i for i in items
                        if isinstance(i, dict) and i.get("Id") == lid), None)
            if cur is None:
                changed.append(f"условие {lid}: не найдено")
            else:
                if "name" in cur_expected and _norm_text(
                        cur.get("Name")) != _norm_text(cur_expected["name"]):
                    changed.append(f"условие {lid}: Name")
                if "description" in cur_expected and _norm_text(
                        cur.get("Description")) != _norm_text(cur_expected["description"]):
                    changed.append(f"условие {lid}: Description")
                if "rules" in cur_expected and _canon(
                        cur.get("Rules")) != _canon(cur_expected["rules"]):
                    changed.append(f"условие {lid}: Rules")
    except Exception as e:  # noqa: BLE001 (любая ошибка чтения = отказ без записи)
        msg = e.human_message() if hasattr(e, "human_message") else f"{type(e).__name__}: {e}"
        return f"{READ_ERROR_PREFIX}: {msg}; запись не выполнена"
    finally:
        if client is not None:
            await client.aclose()
    if changed:
        return (
            f"{CONFLICT_TEXT}: изменились " + "; ".join(changed)
            + ". Запись не выполнена."
        )
    return None


__all__ = ["CONFLICT_TEXT", "READ_ERROR_PREFIX", "check_precondition"]
