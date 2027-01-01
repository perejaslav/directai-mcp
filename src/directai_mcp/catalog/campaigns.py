"""Read actions campaigns_list, campaigns_get (Campaigns.get)."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from directai_mcp.api.errors import DirectError
from directai_mcp.catalog.common import (
    GetActionParams,
    finalize,
    goal_label,
    map_accounts,
    micros_to_rubles,
    split_request,
    summarize,
    version_footer,
)
from directai_mcp.catalog.registry import Ctx, action, write_action
from directai_mcp.config import AccountEntry
from directai_mcp.fmt import money

ACTIVE_STATES = ["ON", "OFF", "SUSPENDED", "ENDED"]

LIST_FIELDS = ["Id", "Name", "Type", "Status", "State"]
GET_FIELDS = [
    "Id",
    "Name",
    "StartDate",
    "EndDate",
    "Type",
    "Status",
    "State",
    "StatusPayment",
    "StatusClarification",
    "TimeTargeting",
    "DailyBudget",
    "TimeZone",
    "ClientInfo",
    "NegativeKeywords",
    "BlockedIps",
    "ExcludedSites",
]
TEXT_FIELDS = [
    # Ровно TextCampaignFieldEnum из docs/api/v501/campaigns.wsdl (шаг 1.1, Q1).
    "CounterIds",
    "RelevantKeywords",
    "Settings",
    "BiddingStrategy",
    "PriorityGoals",
    "TrackingParams",
    "AttributionModel",
    "PackageBiddingStrategy",
    "CanBeUsedAsPackageBiddingStrategySource",
    "NegativeKeywordSharedSetIds",
    "WeeklyBudgetRollover",
]
UNIFIED_FIELDS = [
    # Ровно UnifiedCampaignFieldEnum из docs/api/v501/campaigns.wsdl (шаг 1.1, Q1).
    "CounterIds",
    "Settings",
    "BiddingStrategy",
    "PriorityGoals",
    "TrackingParams",
    "AttributionModel",
    "PackageBiddingStrategy",
    "CanBeUsedAsPackageBiddingStrategySource",
    "NegativeKeywordSharedSetIds",
    "WeeklyBudgetRollover",
]

# Типы с детальным выводом в шаге 1.1; остальные — Id/Name/Type/State + пометка.
SUPPORTED_DETAIL_TYPES = ("TEXT_CAMPAIGN", "UNIFIED_CAMPAIGN")

# long-поля стратегий с денежным смыслом (XSD Strategy*): micros -> рубли.
_MONEY_KEYS = frozenset(
    {
        "WeeklySpendLimit",
        "AverageCpa",
        "AverageCpc",
        "Cpa",
        "BidCeiling",
        "AverageCpi",
        "FilterAverageCpa",
        "FilterAverageCpc",
        "AverageCpm",
        "SpendLimit",
        "AverageCpv",
    }
)

AREA_OPTION = "ENABLE_AREA_OF_INTEREST_TARGETING"

# Поисковые площадки по WSDL (шаг 1.1: Text — 3, Unified — 5; «Карты» = Maps).
_PLACEMENT_ORDER = {
    "TEXT_CAMPAIGN": ("SearchResults", "ProductGallery", "DynamicPlaces"),
    "UNIFIED_CAMPAIGN": (
        "SearchResults",
        "ProductGallery",
        "DynamicPlaces",
        "Maps",
        "SearchOrganizationList",
    ),
}

_DAY_SHORT = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def _setting(item: dict, option: str) -> str | None:
    for block in ("TextCampaign", "UnifiedCampaign"):
        body = item.get(block)
        if isinstance(body, dict):
            for entry in body.get("Settings") or []:
                if isinstance(entry, dict) and entry.get("Option") == option:
                    return str(entry.get("Value"))
    return None


def _block(item: dict) -> dict | None:
    """Детальный блок по Type; при обоих блоках — по типу (шаг 1.1, Q6)."""
    kind = item.get("Type")
    if kind == "UNIFIED_CAMPAIGN":
        body = item.get("UnifiedCampaign")
    elif kind == "TEXT_CAMPAIGN":
        body = item.get("TextCampaign")
    else:
        body = item.get("UnifiedCampaign") or item.get("TextCampaign")
    return body if isinstance(body, dict) else None


def _fmt_limit(key: str, value: object) -> str:
    """Одно поле стратегии: деньги micros->₽, %/коэф. как есть, неясное с «?»."""
    if isinstance(value, dict):
        inner = ", ".join(f"{k}={_fmt_limit(k, v)}" for k, v in value.items())
        return "{" + inner + "}"
    if isinstance(value, list):
        return "[" + ", ".join(_fmt_limit(key, v) for v in value) + "]"
    if key in _MONEY_KEYS:
        rub = micros_to_rubles(value)
        return f"{money(rub)} ₽" if rub is not None else "—"
    if key in ("Crr", "ReserveReturn"):
        return f"{value}%"
    if key in ("GoalId", "StrategyId", "ClicksPerWeek", "RoiCoef"):
        return str(value)
    if isinstance(value, (int, float)):
        return f"{value} (?)"  # единица по XSD неочевидна (шаг 1.1, Q4)
    return str(value)


def _fmt_side(side: object) -> str:
    if not isinstance(side, dict):
        return "—"
    parts = [str(side.get("BiddingStrategyType") or "?")]
    for key, value in side.items():
        if key == "BiddingStrategyType":
            continue
        parts.append(f"{key}: {_fmt_limit(key, value)}")
    return "; ".join(parts)


def _fmt_goals(
    body: dict, names: dict[str, str], counters: dict[str, int] | None = None
) -> str:
    raw = body.get("PriorityGoals") or {}
    items = raw.get("Items") if isinstance(raw, dict) else None
    if not items:
        return "—"
    parts = []
    for goal in items:
        if not isinstance(goal, dict):
            continue
        gid = goal.get("GoalId")
        rub = micros_to_rubles(goal.get("Value"))
        label = goal_label(gid, names, counters)
        # v1.1.12: типа цели API не отдаёт (только GoalId/Value) —
        # показываем источник ценности вместо типа.
        src = goal.get("IsMetrikaSourceOfValue")
        mark = "Метрика" if src == "YES" else ("фикс" if src == "NO" else "?")
        if rub is not None:
            parts.append(f"{label}: {money(rub)} ₽ ({mark})")
        else:
            parts.append(f"{label}: — ({mark})")
    return "; ".join(parts) or "—"


def _fmt_ids(value: object) -> str:
    items = value.get("Items") if isinstance(value, dict) else value
    if not items:
        return "—"
    return ", ".join(str(i) for i in items)


def _fmt_settings(body: dict) -> str:
    parts = []
    for entry in body.get("Settings") or []:
        if isinstance(entry, dict):
            parts.append(f"{entry.get('Option')}: {entry.get('Value')}")
    return "; ".join(parts) or "—"


def _fmt_package(body: dict) -> str:
    pack = body.get("PackageBiddingStrategy")
    if isinstance(pack, dict):
        sid = pack.get("StrategyId")
        return f"id {sid}" if sid is not None else "есть"
    return "—"


def _fmt_daily(value: object) -> str:
    """v1.1.12: DailyBudget Amount (micros) + Mode (STANDARD/DISTRIBUTED)."""
    if not isinstance(value, dict):
        return "—"
    rub = micros_to_rubles(value.get("Amount"))
    mode = value.get("Mode") or "?"
    return f"{money(rub)} ₽ ({mode})" if rub is not None else "—"


def _day_profile(hours: list[int]) -> str:
    """Часы с одинаковым % — в диапазоны «10:00–19:00 (100%)» (конец — граница).

    Сверено с интерфейсом Директа (v1.1.12, тест 9): показы 9:00–18:00 —
    часы 9..17, конец интервала не включён.
    """
    runs: list[tuple[int, int, int]] = []
    start = 0
    for hour in range(1, 25):
        pct = hours[hour] if hour < 24 else None
        if pct != hours[start]:
            if hours[start] > 0:
                runs.append((start, hour, hours[start]))
            start = hour
    if not runs:
        return "0%"
    return ", ".join(f"{a:02d}:00–{b:02d}:00 ({p}%)" for a, b, p in runs)


def _fmt_schedule(time_targeting: object) -> str:
    """v1.1.12: Schedule «D,h0..h23» в таблицу Пн–Вс (эталон: Пн–Пт 10–19)."""
    tt = time_targeting if isinstance(time_targeting, dict) else {}
    sched = tt.get("Schedule")
    if isinstance(sched, dict):
        items = sched.get("Items") or []
    elif isinstance(sched, list):
        items = sched
    else:
        items = []
    profiles: dict[int, str] = {}
    if not sched:
        return "—"
    for raw in items:
        try:
            nums = [int(p) for p in str(raw).split(",")]
        except ValueError:
            continue
        if len(nums) != 25 or not 1 <= nums[0] <= 7 or any(h < 0 for h in nums[1:]):
            continue
        profiles[nums[0]] = _day_profile(nums[1:])
    if not profiles:
        return "—"
    # Docs campaigns/get: день, отсутствующий в Schedule.Items, — 100% весь день.
    default_profile = _day_profile([100] * 24)
    runs: list[list] = []
    for day in range(1, 8):
        if day not in profiles:
            profiles[day] = default_profile
        if runs and runs[-1][2] == profiles[day] and day == runs[-1][1] + 1:
            runs[-1][1] = day
        else:
            runs.append([day, day, profiles[day]])
    parts = []
    for first, last, prof in runs:
        span = _DAY_SHORT[first - 1] if first == last else (
            f"{_DAY_SHORT[first - 1]}–{_DAY_SHORT[last - 1]}")
        parts.append(f"{span} {prof}")
    return "; ".join(parts)


def _fmt_holidays(time_targeting: object) -> str:
    """v1.1.12: SuspendOnHolidays + ConsiderWorkingWeekends."""
    tt = time_targeting if isinstance(time_targeting, dict) else {}
    raw_hol = tt.get("HolidaysSchedule")
    hol = raw_hol if isinstance(raw_hol, dict) else {}
    parts = [f"остановка: {hol.get('SuspendOnHolidays') or '—'}"]
    for key in ("BidPercent", "StartHour", "EndHour"):
        if hol.get(key) is not None:
            parts.append(f"{key}={hol[key]}")
    parts.append(f"рабочие выходные: {tt.get('ConsiderWorkingWeekends') or '—'}")
    return "; ".join(parts)


def _fmt_placements(search: object, kind: object) -> str:
    """v1.1.12: типы площадок поиска с YES/NO («Карты» = Maps)."""
    found = search.get("PlacementTypes") if isinstance(search, dict) else None
    if not isinstance(found, dict):
        return "—"
    order = _PLACEMENT_ORDER.get(str(kind), tuple(found))
    parts = [f"{key} {found.get(key, '—')}" for key in order]
    return ", ".join(parts) if parts else "—"


def _short(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _block_strategy(body: dict) -> str:
    strategy = body.get("BiddingStrategy")
    if not isinstance(strategy, dict):
        return "—"
    return (
        f"поиск: {_fmt_side(strategy.get('Search'))} / "
        f"сети: {_fmt_side(strategy.get('Network'))}"
    )


def _detail(
    login: str,
    item: dict,
    body: dict | None,
    names: dict[str, str],
    counters: dict[str, int] | None = None,
) -> str:
    kind = item.get("Type")
    lines = [
        f"### {item.get('Name')} ({item.get('Id')}) [{login}]",
        f"- Тип/State/Status: {kind} / {item.get('State')} / {item.get('Status')}",
        f"- Даты: {item.get('StartDate')} — {item.get('EndDate')}",
        f"- Часовой пояс: {item.get('TimeZone')}",
        f"- Расписание: {_fmt_schedule(item.get('TimeTargeting'))}",
        f"- Праздники/выходные: {_fmt_holidays(item.get('TimeTargeting'))}",
        f"- Дневной бюджет: {_fmt_daily(item.get('DailyBudget'))}",
        f"- StatusPayment: {item.get('StatusPayment') or '—'}",
        f"- StatusClarification: {item.get('StatusClarification') or '—'}",
        f"- Интерес к региону ({AREA_OPTION}): {_setting(item, AREA_OPTION) or '—'}",
    ]
    if body is None or kind not in SUPPORTED_DETAIL_TYPES:
        lines.append("- Детали: тип не разбирается сервером (шаг 1.1: только Text/Unified).")
    else:
        strategy = body.get("BiddingStrategy")
        search = strategy.get("Search") if isinstance(strategy, dict) else None
        network = strategy.get("Network") if isinstance(strategy, dict) else None
        rollover = body.get("WeeklyBudgetRollover")
        lines += [
            f"- Стратегия поиск: {_fmt_side(search)}",
            f"- Стратегия сети: {_fmt_side(network)}",
            f"- Площадки поиска: {_fmt_placements(search, kind)}",
            f"- Цели: {_fmt_goals(body, names, counters)}",
            f"- Атрибуция: {body.get('AttributionModel') or '—'}",
            f"- TrackingParams: {body.get('TrackingParams') or '—'}",
            f"- Пакетная стратегия: {_fmt_package(body)}",
            "- Перенос недельного бюджета: "
            + (f"{rollover} (?)" if rollover is not None else "—"),
            f"- Источник пакетной стратегии: {body.get('CanBeUsedAsPackageBiddingStrategySource') or '—'}",
            f"- Общие наборы минус-фраз: {_fmt_ids(body.get('NegativeKeywordSharedSetIds'))}",
            f"- Счётчики: {_fmt_ids(body.get('CounterIds'))}",
            f"- Settings: {_fmt_settings(body)}",
        ]
    negatives = _items(item.get("NegativeKeywords"))
    lines += [
        f"- Минус-фразы ({len(negatives)}): {_join(negatives, 2000)}",
        f"- BlockedIps: {_join(_items(item.get('BlockedIps')))}",
        f"- ExcludedSites: {_join(_items(item.get('ExcludedSites')))}",
    ]
    return "\n".join(lines)


class CampaignsListParams(GetActionParams):
    include_archived: bool = False
    campaign_ids: list[int] = Field(default_factory=list)
    # B1: поиск по имени/подстроке (ambiguous при >1); lookup_days — период
    # проверки Reports для statistics_only (по умолчанию 90 дней).
    search: str | None = None
    lookup_days: int = 90


class CampaignsGetParams(GetActionParams):
    campaign_ids: list[int] = Field(min_length=1)
    full: bool = False
    lookup_days: int = 90


class CampaignsStateParams(GetActionParams):
    campaign_ids: list[int] = Field(min_length=1)
    operation: Literal["suspend", "resume", "archive", "unarchive"]


def _items(value: object) -> list:
    if isinstance(value, dict) and isinstance(value.get("Items"), list):
        return value["Items"]
    return []


def _join(items: list, limit: int = 120) -> str:
    if not items:
        return "—"
    text = ", ".join(str(i) for i in items)
    return text if len(text) <= limit else text[:limit] + "…"


def _context(ctx: Ctx, name: str, entries: list[AccountEntry], extra: str = "") -> str:
    mark = "[ПЕСОЧНИЦА] " if ctx.sandbox else ""
    accounts = ", ".join(e.login for e in entries)
    return f"{mark}{name}: {accounts}{extra}."


async def _reports_has_data(
    ctx: Ctx,
    entries: list[AccountEntry],
    campaign_ids: list[int],
    days: int = 90,
) -> bool:
    """B1: лёгкий отчёт CAMPAIGN_PERFORMANCE_REPORT для statistics_only.

    Только когда Campaigns API вернул пусто по явному ID. Поля CampaignId,
    Impressions/Clicks; период по умолчанию 90 дней (переопределяется).
    """
    from datetime import datetime, timedelta

    from directai_mcp.api.errors import DirectError

    if not campaign_ids or not entries:
        return False
    try:
        days_int = max(1, min(int(days), 365))
    except (TypeError, ValueError):
        days_int = 90
    today = datetime.now().astimezone().date()
    date_to = (today - timedelta(days=1)).isoformat()
    date_from = (today - timedelta(days=days_int)).isoformat()
    client = ctx.reports()
    try:
        import asyncio as _asyncio

        sem = _asyncio.Semaphore(3)

        async def _one(entry: AccountEntry) -> bool:
            definition = {
                "SelectionCriteria": {
                    "DateFrom": date_from,
                    "DateTo": date_to,
                    "Filter": [{
                        "Field": "CampaignId",
                        "Operator": "IN",
                        "Values": [str(i) for i in campaign_ids],
                    }],
                },
                "FieldNames": ["CampaignId", "Impressions", "Clicks"],
                "ReportType": "CAMPAIGN_PERFORMANCE_REPORT",
                "DateRangeType": "CUSTOM_DATE",
                "Format": "TSV",
                "IncludeVAT": "YES" if ctx.settings.include_vat else "NO",
            }
            try:
                async with sem:
                    _cols, rows = await client.fetch(entry.login, definition)
            except DirectError:
                return False
            return bool(rows)

        results = await _asyncio.gather(*(_one(e) for e in entries))
        return bool(any(results))
    finally:
        await client.aclose()


@action(
    "campaigns_list",
    "read",
    "Список кампаний; по умолчанию без архивных",
    ("кампании", "campaigns", "список кампаний", "campaign list"),
    CampaignsListParams,
)
async def _list(ctx: Ctx, params: BaseModel) -> str:
    assert isinstance(params, CampaignsListParams)
    criteria: dict = {}
    if params.campaign_ids:
        criteria["Ids"] = params.campaign_ids
    if not params.include_archived:
        criteria["States"] = ACTIVE_STATES
    body = {"SelectionCriteria": criteria, "FieldNames": LIST_FIELDS}
    tally: dict = {}

    async def fetch(entry: AccountEntry, client):
        return await client.get_all(
            "campaigns", dict(body), entry.login, "Campaigns", "v501",
            tally=tally,
        )

    results = await map_accounts(ctx, params.account, fetch)
    columns = ["Id", "Name", "Type", "State", "Status"]
    rows: list[dict] = []
    raw: list[dict] = []
    errors: list[str] = []
    for entry, payload in results:
        if isinstance(payload, DirectError):
            errors.append(f"⚠ {entry.login}: {payload.human_message()}")
            continue
        assert isinstance(payload, list)
        raw.extend(payload)
        for item in payload:
            rows.append(
                {
                    "_account": entry.login,
                    "Id": item.get("Id"),
                    "Name": item.get("Name"),
                    "Type": item.get("Type"),
                    "State": item.get("State"),
                    "Status": item.get("Status"),
                }
            )
    display = (["_account"] if len(results) > 1 else []) + columns
    note = (
        ", архивные исключены" if not params.include_archived else ", включая архивные"
    )
    # B1: типизированный статус на уровне ответа.
    from directai_mcp.catalog import lookup as _lookup

    api_errors = [p for _, p in results if isinstance(p, DirectError)]
    if api_errors and not rows:
        look = _lookup.failed(
            "ошибка API при campaigns_list; код ошибки Директа — в строке выше. "
            "Не трактовать как «пусто»."
        )
    elif params.search:
        needle = params.search.strip().casefold()
        hits = [r for r in rows if needle in str(r.get("Name") or "").casefold()]
        if len(hits) > 1:
            look = _lookup.ambiguous([
                {"id": str(r.get("Id")), "name": r.get("Name"),
                 "state": r.get("State")} for r in hits
            ])
        elif len(hits) == 1:
            look = _lookup.resolved_configured(
                "поиск по имени дал ровно одно совпадение.")
        else:
            look = _lookup.not_observed("поиск по имени, без периода Reports")
    elif not rows:
        if not params.campaign_ids:
            look = _lookup.build_lookup(
                "resolved", None, False,
                _lookup.empty_list_message(
                    [e.login for e, _ in results], "States/Ids"),
            )
        else:
            look = _lookup.build_lookup(
                "not_observed", None, False,
                "нет ни в Campaigns API, ни проверка Reports не запускалась "
                "(только campaigns_get проверяет Reports). "
                "Не утверждается, что кампании не существует.",
            )
    else:
        if tally.get("complete") is False:
            look = _lookup.incomplete(
                "ответ частичный: пагинация Campaigns.get не завершена; "
                "проверено не всё.")
        else:
            look = _lookup.resolved_configured(
                f"найдено кампаний: {len(rows)}.")
    out = finalize(
        ctx,
        _context(ctx, "campaigns_list", [e for e, _ in results], note),
        "campaigns_list",
        display,
        rows,
        params.limit,
        params.save_as,
        errors,
        output=params.output,
        format=params.format,
        account=params.account,
        with_version=True,
        dump_dir=params.dump_dir,
        dump_tag=params.dump_tag,
        dump_action="campaigns_list",
        dump_params=params.model_dump(),
        dump_raw={"campaigns_list": [
            dict(i, linked_to_campaign=True) for i in raw]},
        dump_fields={"FieldNames": LIST_FIELDS},
        dump_tally=tally,
        dump_logins=[e.login for e, _ in results],
        dump_scope="campaign" if params.campaign_ids else "cabinet",
        dump_lookup=look,
    )
    return out + f"\n{_lookup.lookup_line(look)}\n\n{version_footer()}"


@action(
    "campaigns_get",
    "read",
    "Полные настройки кампаний по id. Поле ENABLE_AREA_OF_INTEREST_TARGETING "
    "только читается (отменено Яндексом 31.08.2026): значение YES/NO — "
    "неуправляемое поле, см. campaign_setting_notices. "
    "Турбо-блоки, clients.site и CPM-видео через API недоступны.",
    (
        "настройки кампании",
        "campaigns",
        "параметры кампании",
        "campaign settings",
        "стратегия",
        "strategy",
        "стратегия ставок",
        "бюджет",
        "budget",
        "цели",
        "цель",
        "goals",
        "goal",
        "приоритетные цели",
        "атрибуция",
        "attribution",
        "utm",
        "метки",
        "tracking params",
        "разметка",
        "счётчик",
        "counter",
        "settings",
        "расписание",
        "schedule",
        "время показов",
        "дневной бюджет",
        "daily budget",
        "площадки",
        "placements",
    ),
    CampaignsGetParams,
)
async def _get(ctx: Ctx, params: BaseModel) -> str:
    assert isinstance(params, CampaignsGetParams)
    body = {
        "SelectionCriteria": {"Ids": params.campaign_ids},
        "FieldNames": GET_FIELDS,
        "TextCampaignFieldNames": TEXT_FIELDS,
        "UnifiedCampaignFieldNames": UNIFIED_FIELDS,
        # v1.1.12: площадки поиска (WSDL: Text — 3, Unified — 5 с Maps).
        "TextCampaignSearchStrategyPlacementTypesFieldNames": [
            "SearchResults",
            "ProductGallery",
            "DynamicPlaces",
        ],
        "UnifiedCampaignSearchStrategyPlacementTypesFieldNames": [
            "SearchResults",
            "ProductGallery",
            "DynamicPlaces",
            "Maps",
            "SearchOrganizationList",
        ],
    }
    tally: dict = {}

    async def fetch(entry: AccountEntry, client):
        return await client.get_all(
            "campaigns", dict(body), entry.login, "Campaigns", "v501",
            tally=tally,
        )

    results = await map_accounts(ctx, params.account, fetch)
    names = ctx.settings.goal_names
    columns = [
        "Id",
        "Name",
        "Type",
        "State",
        "Status",
        "StartDate",
        "EndDate",
        "TimeZone",
        "DailyBudget",
        "StatusPayment",
        "StatusClarification",
        "GeoInterest",
        "Strategy",
        "Goals",
        "Attrib",
        "Shared",
        "Counters",
        "Negatives",
    ]
    rows: list[dict] = []
    errors: list[str] = []
    details: list[str] = []
    raw: list[dict] = []
    notices_all: list[dict] = []
    from directai_mcp.catalog.notices import notices_for_settings as _notices
    for entry, payload in results:
        if isinstance(payload, DirectError):
            errors.append(f"⚠ {entry.login}: {payload.human_message()}")
            continue
        assert isinstance(payload, list)
        raw.extend(payload)
        for item in payload:
            negatives = _items(item.get("NegativeKeywords"))
            kind = item.get("Type")
            body_detail = _block(item)
            if body_detail is None or kind not in SUPPORTED_DETAIL_TYPES:
                strategy = "тип не разбирается сервером" if kind not in SUPPORTED_DETAIL_TYPES else "—"
                goals = attrib = "—"
                shared = counters = "—"
            else:
                strategy = _block_strategy(body_detail)
                goals = _fmt_goals(body_detail, names, ctx.settings.goal_counters)
                attrib = str(body_detail.get("AttributionModel") or "—")
                shared = _fmt_ids(body_detail.get("NegativeKeywordSharedSetIds"))
                counters = _fmt_ids(body_detail.get("CounterIds"))
            rows.append(
                {
                    "_account": entry.login,
                    "Id": item.get("Id"),
                    "Name": item.get("Name"),
                    "Type": kind,
                    "State": item.get("State"),
                    "Status": item.get("Status"),
                    "StartDate": item.get("StartDate"),
                    "EndDate": item.get("EndDate"),
                    "TimeZone": item.get("TimeZone"),
                    "DailyBudget": _fmt_daily(item.get("DailyBudget")),
                    "StatusPayment": item.get("StatusPayment") or "—",
                    "StatusClarification": item.get("StatusClarification") or "—",
                    "GeoInterest": _setting(item, AREA_OPTION) or "—",
                    "Strategy": _short(strategy),
                    "Goals": _short(goals),
                    "Attrib": attrib,
                    "Shared": shared,
                    "Counters": counters,
                    "Negatives": f"{len(negatives)}: {_join(negatives)}",
                }
            )
            if params.full:
                details.append(
                    _detail(entry.login, item, body_detail, names,
                            ctx.settings.goal_counters)
                )
            _body = _block(item) or {}
            for _n in _notices(_body.get("Settings")):
                notices_all.append({"campaign_id": item.get("Id"),
                                    **_n})
    display = (["_account"] if len(results) > 1 else []) + columns
    _dump_fields = {
        "FieldNames": GET_FIELDS,
        "TextCampaignFieldNames": TEXT_FIELDS,
        "UnifiedCampaignFieldNames": UNIFIED_FIELDS,
        "TextCampaignSearchStrategyPlacementTypesFieldNames": [
            "SearchResults", "ProductGallery", "DynamicPlaces"],
        "UnifiedCampaignSearchStrategyPlacementTypesFieldNames": [
            "SearchResults", "ProductGallery", "DynamicPlaces",
            "Maps", "SearchOrganizationList"],
    }
    # B1: типизированный статус. Reports-проверка — только когда Campaigns API
    # вернул пусто по явному ID (один лёгкий отчёт).
    from directai_mcp.catalog import lookup as _lookup

    api_errors = [p for _, p in results if isinstance(p, DirectError)]
    found_ids = {str(r.get("Id")) for r in rows if r.get("Id") is not None}
    want_ids = [str(c) for c in params.campaign_ids]
    missing = [c for c in want_ids if c not in found_ids]
    if api_errors and not rows:
        look = _lookup.failed(
            "ошибка API при campaigns_get; код ошибки Директа — в строке выше. "
            "Не трактовать как «пусто».")
    elif rows and not missing:
        if tally.get("complete") is False:
            look = _lookup.incomplete(
                "ответ частичный: пагинация Campaigns.get не завершена; "
                "проверено не всё.")
        else:
            look = _lookup.resolved_configured("объект найден в Campaigns API.")
    elif rows and missing:
        look = _lookup.incomplete(
            f"ответ частичный: не найдены в Campaigns API: {', '.join(missing)}; "
            f"найдено: {', '.join(sorted(found_ids)) or '—'}.")
    else:
        has_data = await _reports_has_data(
            ctx, [e for e, _ in results], params.campaign_ids,
            params.lookup_days)
        period_text = f"последние {params.lookup_days} дней"
        if has_data:
            look = _lookup.resolved_statistics_only()
        else:
            look = _lookup.not_observed(period_text)
    out = finalize(
        ctx,
        _context(ctx, "campaigns_get", [e for e, _ in results]),
        "campaigns_get",
        display,
        rows,
        params.limit,
        params.save_as,
        errors,
        output=params.output,
        format=params.format,
        account=params.account,
        with_version=True,
        dump_dir=params.dump_dir,
        dump_tag=params.dump_tag,
        dump_action="campaigns_get",
        dump_params=params.model_dump(),
        dump_raw={"campaigns_get": [
            dict(i, linked_to_campaign=True) for i in raw]},
        dump_extra=({"campaign_setting_notices": notices_all}
                    if notices_all else None),
        dump_fields=_dump_fields,
        dump_tally=tally,
        dump_logins=[e.login for e, _ in results],
        dump_scope="campaign",
        dump_lookup=look,
    )
    if details:
        out += "\n\n" + "\n\n".join(details)
    if notices_all:
        out += "\n\nПометки настроек (campaign_setting_notices, неуправляемые поля):\n"
        for _n in notices_all:
            out += (f"- кампания {_n.get('campaign_id')}: "
                    f"{_n.get('field')} ({_n.get('status')}, с {_n.get('since')}): "
                    f"{_n.get('message')} Текущее: {_n.get('value')}.\n")
    out += f"\n{_lookup.lookup_line(look)}"
    return out + f"\n\n{version_footer()}"


EXPECTED_STATE = {
    "suspend": "SUSPENDED",
    "resume": "ON",
    "archive": "ARCHIVED",
    "unarchive": "OFF",
}

REQUIRED_STATE = {
    "suspend": ("ON",),
    "resume": ("SUSPENDED",),
    "archive": ("SUSPENDED",),
    "unarchive": ("ARCHIVED",),
}

_RESULT_KEY = {
    "suspend": "SuspendResults",
    "resume": "ResumeResults",
    "archive": "ArchiveResults",
    "unarchive": "UnarchiveResults",
}


async def _prepare_state(ctx: Ctx, entry: AccountEntry, params: BaseModel) -> dict:
    assert isinstance(params, CampaignsStateParams)
    client = ctx.direct()
    try:
        items = await client.get_all(
            "campaigns",
            {
                "SelectionCriteria": {"Ids": params.campaign_ids},
                "FieldNames": ["Id", "Name", "State"],
            },
            entry.login,
            "Campaigns",
        )
    finally:
        await client.aclose()
    found = {int(i["Id"]): i for i in items if i.get("Id") is not None}
    missing = [c for c in params.campaign_ids if c not in found]
    if missing:
        raise ValueError(f"кампании не найдены: {missing}.")
    before = {cid: found[cid].get("State") for cid in params.campaign_ids}
    required = REQUIRED_STATE[params.operation]
    bad_state = [
        f"{cid}: {before[cid]}"
        for cid in params.campaign_ids
        if before[cid] not in required
    ]
    if bad_state:
        raise ValueError(
            f"операция {params.operation} требует {required}: " + "; ".join(bad_state)
        )
    expected = EXPECTED_STATE[params.operation]
    lines = [
        f"{found[cid].get('Name')} ({cid}): {before[cid]} → {expected}"
        for cid in params.campaign_ids
    ]
    warnings: list[str] = []
    if params.operation in ("suspend", "archive") and len(params.campaign_ids) > 3:
        warnings.append(
            f"Операция {params.operation} сразу для {len(params.campaign_ids)} кампаний."
        )
    return {
        "before": before,
        "requests": [
            (
                "campaigns",
                params.operation,
                {"SelectionCriteria": {"Ids": params.campaign_ids}},
            )
        ],
        "preview": "Будет выполнено:\n" + "\n".join(f"- {line}" for line in lines),
        "warnings": warnings,
    }


async def _apply_state(ctx: Ctx, entry: AccountEntry, plan) -> dict:
    from directai_mcp.api.errors import DirectError, DirectUnverifiedError

    service, method, body, version = split_request(plan.requests[0])
    params = plan.params
    assert isinstance(params, dict)
    operation = params["operation"]
    client = ctx.direct()
    try:
        try:
            result = await client.call(service, method, body, entry.login, version)
        except DirectUnverifiedError:
            raise
        except DirectError as e:
            return {
                "status": "failed",
                "lines": [f"Ошибка API: {e.human_message()}"],
                "response": {"error": e.human_message()},
            }
        items = result.get(_RESULT_KEY[operation], [])
        lines: list[str] = []
        ok = 0
        for cid, res in zip(params["campaign_ids"], items):
            errors = res.get("Errors") or []
            warns = res.get("Warnings") or []
            if errors:
                lines.append(
                    f"{cid}: ОШИБКА "
                    + "; ".join(f"{e.get('Code')}: {e.get('Message')}" for e in errors)
                )
            else:
                ok += 1
                suffix = ""
                if warns:
                    suffix = (
                        " ("
                        + "; ".join(
                            f"{w.get('Code')}: {w.get('Message')}" for w in warns
                        )
                        + ")"
                    )
                lines.append(f"{cid}: OK{suffix}")
        status = (
            "applied"
            if ok == len(params["campaign_ids"])
            else "failed"
            if ok == 0
            else "partial"
        )
        return {"status": status, "lines": lines, "response": result}
    finally:
        await client.aclose()


async def _verify_state(ctx: Ctx, entry: AccountEntry, plan) -> dict:
    params = plan.params
    assert isinstance(params, dict)
    expected = EXPECTED_STATE[params["operation"]]
    client = ctx.direct()
    try:
        items = await client.get_all(
            "campaigns",
            {
                "SelectionCriteria": {"Ids": params["campaign_ids"]},
                "FieldNames": ["Id", "State"],
            },
            entry.login,
            "Campaigns",
        )
    finally:
        await client.aclose()
    after = {int(i["Id"]): i.get("State") for i in items if i.get("Id") is not None}
    bad = [
        f"{cid}: {after.get(cid)} != {expected}"
        for cid in params["campaign_ids"]
        if after.get(cid) != expected
    ]
    if bad:
        return {
            "after": after,
            "ok": False,
            "note": "read-back НЕ подтвердил: " + "; ".join(bad),
        }
    return {"after": after, "ok": True, "note": "подтверждено read-back."}


write_action(
    "campaigns_state",
    "Остановка/возобновление/архив кампаний",
    (
        "остановить кампанию",
        "campaigns",
        "suspend",
        "resume",
        "archive",
        "состояние кампании",
        "запустить кампанию",
    ),
    CampaignsStateParams,
    prepare=_prepare_state,
    apply=_apply_state,
    verify=_verify_state,
)


class CampaignsCreateParams(GetActionParams):
    name: str
    campaign_type: Literal["TEXT_CAMPAIGN", "UNIFIED_CAMPAIGN"] = "UNIFIED_CAMPAIGN"
    start_date: str | None = None
    end_date: str | None = None
    search_strategy: str = "HIGHEST_POSITION"
    network_strategy: str = "SERVING_OFF"
    negatives: list[str] = Field(default_factory=list)
    counter_ids: list[int] = Field(default_factory=list)


class PriorityGoal(BaseModel):
    """Ключевая цель кампании — элемент PriorityGoals (docs campaigns/update).

    Формат API: PriorityGoalsUpdateItem = GoalId, Value (обязательные),
    Operation (обязательное, сейчас только SET), IsMetrikaSourceOfValue
    (необязательное). Value — валюта × 1 000 000, наружу отдаём в ₽.
    """

    goal_id: int = Field(
        gt=0,
        description=("GoalId — идентификатор цели Метрики; 12 = вовлечённые "
                     "сессии (служебная). Список целей — metrika_goals_list."),
    )
    value_rub: float = Field(
        gt=0,
        description=("Ценность конверсии в рублях (для MaxProfit — маржа с "
                     "конверсии). В API уходит в микро-единицах: ₽ × 1 000 000."),
    )
    is_metrika_source_of_value: bool = Field(
        default=False,
        description=("Источник ценности — цель Метрики (YES). API принимает "
                     "только для AVERAGE_CRR / PAY_FOR_CONVERSION_CRR."),
    )


#: Ключи параметров пакетной стратегии (нормализация — как в guard).
_PACKAGE_GOAL_KEYS = frozenset({"packagestrategy", "packagestrategyid"})


def _rub_to_micros(value: float) -> int:
    """₽ -> Value в API (микро-единицы: валюта × 1 000 000), без float."""
    micros = int(Decimal(str(value)) * 1_000_000)
    if micros <= 0:
        raise ValueError(
            f"value_rub={value} — меньше 1 000 000 микро-единиц; ценность "
            "цели в API нулевой быть не может."
        )
    return micros


def _goal_item(goal: PriorityGoal | dict) -> dict:
    """PriorityGoals.Items для campaigns/update (Operation всегда SET).

    Принимает и модель, и её дамп (params плана в read-back) — формат один.
    """
    gid = goal["goal_id"] if isinstance(goal, dict) else goal.goal_id
    rub = (goal["value_rub"] if isinstance(goal, dict) else goal.value_rub)
    metrika = (
        goal.get("is_metrika_source_of_value")
        if isinstance(goal, dict)
        else goal.is_metrika_source_of_value
    )
    return {
        "GoalId": int(gid),
        "Value": _rub_to_micros(float(rub)),
        "Operation": "SET",
        "IsMetrikaSourceOfValue": "YES" if metrika else "NO",
    }


def _goal_keys(items: list[dict]) -> set[tuple]:
    """Ключи (GoalId, Value, IsMetrikaSourceOfValue) для сверки read-back."""
    return {
        (int(i.get("GoalId")), int(i.get("Value")),
         str(i.get("IsMetrikaSourceOfValue") or ""))
        for i in items
        if isinstance(i, dict) and i.get("GoalId") is not None
    }


def _goals_of(item: dict) -> list[dict]:
    """PriorityGoals.Items из ответа Campaigns.get (для body кампании)."""
    raw = (_block(item) or {}).get("PriorityGoals")
    items = raw.get("Items") if isinstance(raw, dict) else None
    return [i for i in (items or []) if isinstance(i, dict)]


def _check_goal_ids(goals: list[PriorityGoal]) -> None:
    seen: dict[int, int] = {}
    for g in goals:
        seen[g.goal_id] = seen.get(g.goal_id, 0) + 1
    dups = sorted(gid for gid, count in seen.items() if count > 1)
    if dups:
        raise ValueError(
            "priority_goals: повторяется goal_id "
            + ", ".join(str(d) for d in dups)
            + " — набор ключевых целей уникален по GoalId."
        )


class ScheduleSpec(BaseModel):
    """Расписание показов: дни 1–7 (Пн=1) и часы 0–23.

    Часы задаются либо списком `hours`, либо интервалом
    `from_hour`–`to_hour` (конец — граница, как в интерфейсе:
    10:00–19:00 — это часы 10..18).
    """

    days: list[int] = Field(min_length=1, max_length=7)
    from_hour: int | None = Field(default=None, ge=0, le=23)
    to_hour: int | None = Field(default=None, ge=1, le=24)
    hours: list[int] | None = None

    @model_validator(mode="after")
    def _check(self) -> ScheduleSpec:
        days = list(self.days)
        if len(set(days)) != len(days):
            raise ValueError("schedule.days: дни повторяются.")
        bad = [d for d in days if not 1 <= d <= 7]
        if bad:
            raise ValueError(
                f"schedule.days: вне 1..7 (Пн=1): {bad}.")
        if self.hours is not None and (
            self.from_hour is not None or self.to_hour is not None
        ):
            raise ValueError(
                "schedule: укажите либо hours, либо from_hour+to_hour.")
        if self.hours is not None:
            hours = list(self.hours)
            # Пустой список — выключить эти дни (часы не показываются).
            if len(set(hours)) != len(hours):
                raise ValueError("schedule.hours: часы повторяются.")
            bad = [h for h in hours if not 0 <= h <= 23]
            if bad:
                raise ValueError(f"schedule.hours: вне 0..23: {bad}.")
            return self
        if self.from_hour is None or self.to_hour is None:
            raise ValueError("schedule: нужны hours либо from_hour и to_hour.")
        if self.from_hour >= self.to_hour:
            raise ValueError(
                "schedule: from_hour должен быть меньше to_hour "
                f"({self.from_hour}–{self.to_hour}).")
        return self


def _schedule_hours(spec: ScheduleSpec | dict) -> list[int]:
    """Часы показа из ScheduleSpec или его дампа (params плана)."""
    if isinstance(spec, dict):
        explicit = spec.get("hours")
        start, stop = spec.get("from_hour"), spec.get("to_hour")
    else:
        explicit = spec.hours
        start, stop = spec.from_hour, spec.to_hour
    if explicit is not None:
        return sorted({int(h) for h in explicit})
    return list(range(int(start), int(stop)))


def _schedule_pct_by_day(time_targeting: object) -> dict[int, list[int]] | None:
    """Проценты по дням (1..7 -> 24 значения). None — Schedule нет.

    Docs campaigns/get: день, отсутствующий в Schedule.Items, = 100% весь день.
    """
    tt = time_targeting if isinstance(time_targeting, dict) else {}
    sched = tt.get("Schedule")
    if not sched:
        return None
    items = sched.get("Items") if isinstance(sched, dict) else sched
    out: dict[int, list[int]] = {d: [100] * 24 for d in range(1, 8)}
    for raw in items or []:
        try:
            nums = [int(p) for p in str(raw).split(",")]
        except ValueError:
            continue
        if len(nums) != 25 or not 1 <= nums[0] <= 7:
            continue
        if any(p < 0 for p in nums[1:]):
            continue
        out[nums[0]] = nums[1:]
    return out


def _schedule_pct_rows(time_targeting: object) -> list[list[int]] | None:
    by_day = _schedule_pct_by_day(time_targeting)
    if by_day is None:
        return None
    return [list(by_day.get(d) or [100] * 24) for d in range(1, 8)]


def _schedule_holidays(time_targeting: object) -> dict | None:
    tt = time_targeting if isinstance(time_targeting, dict) else {}
    hol = tt.get("HolidaysSchedule")
    if not isinstance(hol, dict) or not hol:
        return None
    return {
        k: hol.get(k)
        for k in ("SuspendOnHolidays", "BidPercent", "StartHour", "EndHour")
    }


def _schedule_pct_items(by_day: dict[int, list[int]]) -> list[str]:
    return [
        ",".join([str(d)] + [str(p) for p in (by_day.get(d) or [0] * 24)])
        for d in range(1, 8)
    ]


def _schedule_slots(time_targeting: object) -> set[tuple[int, int]]:
    """Пары (день, час) с показами из ответа Campaigns.get."""
    tt = time_targeting if isinstance(time_targeting, dict) else {}
    sched = tt.get("Schedule")
    if isinstance(sched, dict):
        items = sched.get("Items") or []
    elif isinstance(sched, list):
        items = sched
    else:
        items = []
    slots: set[tuple[int, int]] = set()
    days_seen: set[int] = set()
    for raw in items:
        try:
            nums = [int(p) for p in str(raw).split(",")]
        except ValueError:
            continue
        if len(nums) != 25 or not 1 <= nums[0] <= 7:
            continue
        days_seen.add(nums[0])
        for hour, pct in enumerate(nums[1:]):
            if pct > 0:
                slots.add((nums[0], hour))
    for day in range(1, 8):
        if day not in days_seen:
            slots.update((day, hour) for hour in range(24))
    return slots


class CampaignsUpdateParams(GetActionParams):
    campaign_ids: list[int] = Field(min_length=1)
    # v1.17.4: расписание показов (TimeTargeting.Schedule). schedule_off —
    # снять ограничение (круглосуточно, все дни). Взаимоисключающие.
    schedule: ScheduleSpec | None = None
    schedule_off: bool = False
    end_date: str | None = None
    negatives: list[str] | None = None
    strategy: dict | None = None
    # Исключённые площадки (добавление к существующим, с дедупом).
    excluded_sites: list[str] | None = None
    # A1: любые Settings с неуправляемым полем отклоняются до API.
    settings: list[dict] | None = None
    # A9: TrackingParams с валидацией макросов (предупреждение, не блок).
    tracking_params: str | None = None
    # v1.15.0: возвращены переименование и дневной бюджет (₽). Guard:
    # mode=block — запрет до API; mode=confirm — «опасная операция»,
    # применение только с owner_confirmed=true. Недельный бюджет — в strategy
    # (WeeklySpendLimit внутри блока стратегии).
    name: str | None = None
    daily_budget: float | None = Field(default=None, gt=0)
    daily_budget_mode: Literal["STANDARD", "DISTRIBUTED"] = "STANDARD"
    # v1.16.0: ключевые цели (PriorityGoals). Режим один — «заменить набор
    # целиком» (в API Operation=SET); сброс набора (PriorityGoals=null) —
    # только явным флагом. Guard: класс «стратегии» (см. safety/guard.py).
    priority_goals: list[PriorityGoal] | None = Field(
        default=None,
        description=("Ключевые цели и их ценности в рублях; набор "
                     "заменяется целиком. Пустой список без флага "
                     "priority_goals_reset отклоняется."),
    )
    priority_goals_reset: bool = Field(
        default=False,
        description=("Явный сброс набора ключевых целей (в API "
                     "PriorityGoals=null → вовлечённые сессии). Вместе с "
                     "priority_goals использовать нельзя."),
    )

    @model_validator(mode="before")
    @classmethod
    def _goals_rules(cls, data: object) -> object:
        """v1.16.0: два правила до любого сетевого вызова.

        1) Сброс и новый набор — вместе нельзя.
        2) Как в API: ключевые цели нельзя передавать с пакетной стратегией.
        Ключи пакетной стратегии сверяются по сырым параметрам: модель их
        отбрасывает (extra=ignore), а молчаливый игнор хуже отказа.
        """
        if not isinstance(data, dict):
            return data
        goals = data.get("priority_goals")
        reset = bool(data.get("priority_goals_reset"))
        if goals is not None and reset:
            raise ValueError(
                "priority_goals и priority_goals_reset вместе нельзя: либо "
                "новый набор целей, либо явный сброс."
            )
        if goals is None and not reset:
            return data
        hit = sorted(
            str(k) for k in data
            if str(k).lower().replace("_", "") in _PACKAGE_GOAL_KEYS
        )
        if hit:
            raise ValueError(
                "ключевые цели нельзя передавать вместе с пакетной стратегией "
                f"({', '.join(hit)}) — так же и в API (docs campaigns/update). "
                "Сначала отвяжите кампанию: PackageBiddingStrategy=null и новая "
                "BiddingStrategy."
            )
        return data


def _today() -> str:
    from datetime import datetime

    return datetime.now().astimezone().date().isoformat()


async def _prepare_campaigns_create(
    ctx: Ctx, entry: AccountEntry, params: BaseModel
) -> dict:
    assert isinstance(params, CampaignsCreateParams)
    start = params.start_date or _today()
    body: dict = {"Name": params.name, "StartDate": start}
    if params.end_date:
        body["EndDate"] = params.end_date
    warnings: list[str] = []
    # v1.8.0: ЕПК по умолчанию (запрос на json/v501); legacy TEXT —
    # только явно, с предупреждением (устаревший тип для новых кампаний).
    version = "v501" if params.campaign_type == "UNIFIED_CAMPAIGN" else "v5"
    if params.campaign_type == "TEXT_CAMPAIGN":
        warnings.append(
            "TEXT_CAMPAIGN — устаревший тип для новых кампаний; "
            "по умолчанию создаётся UNIFIED_CAMPAIGN (ЕПК)."
        )
    if params.campaign_type == "TEXT_CAMPAIGN":
        body["TextCampaign"] = {
            "BiddingStrategy": {
                "Search": {"BiddingStrategyType": params.search_strategy},
                "Network": {"BiddingStrategyType": params.network_strategy},
            }
        }
        if params.counter_ids:
            body["TextCampaign"]["CounterIds"] = {"Items": params.counter_ids}
    else:
        body["UnifiedCampaign"] = {
            "BiddingStrategy": {
                "Search": {"BiddingStrategyType": params.search_strategy},
                "Network": {"BiddingStrategyType": params.network_strategy},
            }
        }
        if params.counter_ids:
            body["UnifiedCampaign"]["CounterIds"] = {"Items": params.counter_ids}
    if params.negatives:
        body["NegativeKeywords"] = {"Items": params.negatives}
    preview = (
        f"Создать {params.campaign_type} «{params.name}», старт {start}"
        + (f", конец {params.end_date}" if params.end_date else "")
        + f", стратегия {params.search_strategy}/{params.network_strategy}"
        + (f", минус-фраз: {len(params.negatives)}" if params.negatives else "")
    )
    return {
        "before": None,
        "requests": [("campaigns", "add", {"Campaigns": [body]}, version)],
        "preview": "Будет выполнено:\n- " + preview,
        "warnings": warnings,
    }


async def _verify_campaigns_created(ctx: Ctx, entry: AccountEntry, plan) -> dict:
    last = getattr(plan, "last_response", None) or {}
    created = [
        r.get("Id")
        for r in (last.get("response") or {}).get("AddResults", [])
        if r.get("Id") is not None
    ]
    if not created:
        return {"after": None, "ok": False, "note": "read-back: кампания не создана."}
    client = ctx.direct()
    try:
        found = await client.get_all(
            "campaigns",
            {
                "SelectionCriteria": {"Ids": created},
                "FieldNames": ["Id", "Name", "State"],
            },
            entry.login,
            "Campaigns",
        )
    finally:
        await client.aclose()
    have = {int(i["Id"]): i.get("Name") for i in found if i.get("Id") is not None}
    missing = [c for c in created if c not in have]
    if missing:
        return {
            "after": have,
            "ok": False,
            "note": "read-back НЕ подтвердил id: " + ", ".join(map(str, missing)),
        }
    return {
        "after": have,
        "ok": True,
        "note": f"подтверждено read-back: создана {created[0]}.",
    }


write_action(
    "campaigns_create",
    "Создание кампании (по умолчанию UNIFIED_CAMPAIGN/ЕПК)",
    ("создать кампанию", "campaigns", "add", "новая кампания"),
    CampaignsCreateParams,
    prepare=_prepare_campaigns_create,
    apply=lambda ctx, entry, plan: _apply_batch_campaigns(ctx, entry, plan),
    verify=_verify_campaigns_created,
)


async def _apply_batch_campaigns(ctx: Ctx, entry: AccountEntry, plan) -> dict:
    from directai_mcp.api.errors import DirectError, DirectUnverifiedError

    service, method, body, version = split_request(plan.requests[0])
    key = "AddResults" if method == "add" else "UpdateResults"
    labels = [c.get("Name", str(c.get("Id"))) for c in body["Campaigns"]]
    client = ctx.direct()
    try:
        try:
            result = await client.call(service, method, body, entry.login, version)
        except DirectUnverifiedError:
            raise
        except DirectError as e:
            return {
                "status": "failed",
                "lines": [f"Ошибка API: {e.human_message()}"],
                "response": {"error": e.human_message()},
            }
        lines, ok = summarize(labels, result.get(key, []))
        total = len(labels)
        status = "applied" if ok == total else "failed" if ok == 0 else "partial"
        return {"status": status, "lines": lines, "response": result}
    finally:
        await client.aclose()


def _network_type(item: dict) -> str | None:
    for block in ("TextCampaign", "UnifiedCampaign"):
        strategy = (item.get(block) or {}).get("BiddingStrategy") or {}
        network = strategy.get("Network") or {}
        if isinstance(network, dict) and network.get("BiddingStrategyType"):
            return str(network["BiddingStrategyType"])
    return None


async def _prepare_campaigns_update(
    ctx: Ctx, entry: AccountEntry, params: BaseModel
) -> dict:
    assert isinstance(params, CampaignsUpdateParams)
    from directai_mcp.catalog.notices import is_read_only
    if params.settings:
        for s in params.settings:
            if isinstance(s, dict) and is_read_only(str(s.get("Option"))):
                raise ValueError(
                    f"поле {s.get('Option')} только читается "
                    f"(campaign_setting_notices, read_only): запись запрещена."
                )
    track_warnings: list[str] = []
    if params.tracking_params is not None:
        from directai_mcp.catalog.tracking import validate_tracking_macros
        _rec, _warns = validate_tracking_macros(params.tracking_params)
        track_warnings.extend(_warns)
    given: dict = {}
    schedule_wanted = params.schedule is not None or params.schedule_off
    if params.schedule is not None and params.schedule_off:
        raise ValueError(
            "schedule и schedule_off взаимоисключающие: либо новое "
            "расписание, либо снятие ограничения (круглосуточно).")
    if schedule_wanted:
        want_hours = (_schedule_hours(params.schedule)
                      if params.schedule is not None else list(range(24)))
        want_days = (list(params.schedule.days)
                     if params.schedule is not None else list(range(1, 8)))
        given["_time_targeting"] = {
            "days": want_days, "hours": want_hours,
            "off": bool(params.schedule_off),
        }
    if params.end_date is not None:
        given["EndDate"] = params.end_date
    if params.negatives is not None:
        given["NegativeKeywords"] = {"Items": params.negatives}
    if params.strategy is not None:
        # v1.8.0: блок стратегии — по типу кампании, в тела ниже.
        given["_strategy"] = params.strategy
    if params.excluded_sites is not None:
        given["_excluded_sites_add"] = list(params.excluded_sites)
    if params.tracking_params is not None:
        given["_tracking_params"] = params.tracking_params
    if params.name is not None:
        if not params.name.strip():
            raise ValueError("name: пустое имя кампании.")
        if len(params.campaign_ids) != 1:
            raise ValueError("переименование — ровно одна кампания за план.")
        given["Name"] = params.name.strip()
    if params.daily_budget is not None:
        given["DailyBudget"] = {
            "Amount": round(params.daily_budget * 1_000_000),
            "Mode": params.daily_budget_mode,
        }
    goals_wanted = params.priority_goals is not None
    goals_reset = params.priority_goals_reset
    if goals_wanted:
        if not params.priority_goals:
            raise ValueError(
                "priority_goals: пустой список — только явный сброс "
                "priority_goals_reset=true (в API это PriorityGoals=null)."
            )
        _check_goal_ids(params.priority_goals)
        given["_priority_goals"] = [_goal_item(g) for g in params.priority_goals]
    elif goals_reset:
        given["_priority_goals_null"] = True
    if not given:
        raise ValueError(
            "укажите end_date, negatives, strategy, excluded_sites, "
            "tracking_params, name, daily_budget, priority_goals, "
            "priority_goals_reset, schedule или schedule_off.")
    client = ctx.direct()
    try:
        found = await client.get_all(
            "campaigns",
            {
                "SelectionCriteria": {"Ids": params.campaign_ids},
                # v1.8.0: Type через v501 (v5 отдаёт устаревший TEXT_CAMPAIGN
                # для ЕПК) — для выбора блока стратегии и версии запроса.
                "FieldNames": ["Id", "Name", "Type", "ExcludedSites",
                               "DailyBudget"]
                + (["TimeTargeting"] if schedule_wanted else [])
                + (["NegativeKeywords"] if params.negatives is not None else []),
                # v1.16.0: ключевые цели и пакетная стратегия — из того же
                # чтения (лишний запрос платить баллами нельзя).
                "TextCampaignFieldNames": ["BiddingStrategy", "PriorityGoals",
                                           "PackageBiddingStrategy"],
                "UnifiedCampaignFieldNames": ["BiddingStrategy", "PriorityGoals",
                                              "PackageBiddingStrategy"],
            },
            entry.login,
            "Campaigns",
            "v501",
        )
    finally:
        await client.aclose()
    names = {int(i["Id"]): i.get("Name") for i in found if i.get("Id") is not None}
    missing = [c for c in params.campaign_ids if c not in names]
    if missing:
        raise ValueError(f"кампании не найдены: {missing}.")
    types = {int(i["Id"]): i.get("Type") for i in found if i.get("Id") is not None}
    unknown = [c for c in params.campaign_ids if types.get(c) not in
               ("TEXT_CAMPAIGN", "UNIFIED_CAMPAIGN")]
    if unknown:
        raise ValueError(
            f"неизвестный тип кампаний {unknown} — обновление отклонено до API.")
    use_v501 = any(types[c] == "UNIFIED_CAMPAIGN" for c in params.campaign_ids)
    if goals_wanted or goals_reset:
        # docs campaigns/update: при заполненном PackageBiddingStrategy нельзя
        # передавать BiddingStrategy, PriorityGoals, CounterIds,
        # AttributionModel. Привязанную кампанию надо сначала отвязать.
        bound: list[str] = []
        for item in found:
            pack = (_block(item) or {}).get("PackageBiddingStrategy")
            if isinstance(pack, dict):
                bound.append(f"{int(item['Id'])} (стратегия {pack.get('StrategyId')})")
        if bound:
            raise ValueError(
                "ключевые цели нельзя передавать кампании в пакетной стратегии: "
                + ", ".join(bound)
                + ". Сначала отвяжите кампанию (PackageBiddingStrategy=null "
                "и новая BiddingStrategy) — DirectAI этого пока не делает."
            )
    if params.excluded_sites is not None:
        # Добавление к существующим (валидация из campaigns/update:
        # ≤1000 элементов, элемент ≤255 символов).
        for site in params.excluded_sites:
            if not str(site or "").strip():
                raise ValueError("excluded_sites: пустой элемент.")
            if len(str(site)) > 255:
                raise ValueError(f"excluded_sites: элемент длиннее 255: {site}.")
        current: dict[int, list[str]] = {}
        for item in found:
            raw = item.get("ExcludedSites")
            seq = raw.get("Items") if isinstance(raw, dict) else raw
            current[int(item["Id"])] = [str(s) for s in seq] if isinstance(seq, list) else []
        merged: dict[int, list[str]] = {}
        for cid in params.campaign_ids:
            seen: dict[str, str] = {}
            for site in current.get(cid, []) + params.excluded_sites:
                key = str(site).strip().casefold()
                if key and key not in seen:
                    seen[key] = str(site).strip()
            merged[cid] = list(seen.values())
            if len(merged[cid]) > 1000:
                raise ValueError(
                    f"кампания {cid}: исключений {len(merged[cid])} (лимит 1000).")
        for cid in params.campaign_ids:
            before = len(current.get(cid, []))
            new = len([s for s in params.excluded_sites
                       if str(s).strip().casefold()
                       not in {str(x).strip().casefold() for x in current.get(cid, [])}])
            dups = len(params.excluded_sites) - new
            given.setdefault("_excluded_preview", {})[cid] = (
                f"было {before}, добавляется {len(params.excluded_sites)}, "
                f"дублей {dups}, станет {len(merged[cid])}")
        given["_excluded_merged"] = merged
    bodies = [dict({"Id": cid}, **{k: v for k, v in given.items()
                                   if not k.startswith("_")})
              for cid in params.campaign_ids]
    if given.get("_strategy") is not None:
        # v1.8.0: блок стратегии — по типу кампании (v501 поддерживает оба).
        for body in bodies:
            block = ("UnifiedCampaign" if types[body["Id"]] == "UNIFIED_CAMPAIGN"
                     else "TextCampaign")
            body[block] = {"BiddingStrategy": given["_strategy"]}
    if given.get("_tracking_params") is not None:
        for body in bodies:
            block = ("UnifiedCampaign" if types[body["Id"]] == "UNIFIED_CAMPAIGN"
                     else "TextCampaign")
            body[block] = {**(body.get(block) or {}),
                           "TrackingParams": given["_tracking_params"]}
    if params.excluded_sites is not None:
        for body in bodies:
            body["ExcludedSites"] = {"Items": given["_excluded_merged"][body["Id"]]}
    if goals_wanted or goals_reset:
        # Набор целей заменяется целиком: сброс — PriorityGoals=null.
        for body in bodies:
            block = ("UnifiedCampaign" if types[body["Id"]] == "UNIFIED_CAMPAIGN"
                     else "TextCampaign")
            body[block] = {
                **(body.get(block) or {}),
                "PriorityGoals": ({"Items": given["_priority_goals"]}
                                  if goals_wanted else None),
            }
    schedule_desc: dict[int, str] = {}
    if given.get("_time_targeting") is not None:
        want = given["_time_targeting"]
        for body in bodies:
            cid = body["Id"]
            cur_tt = next(
                (i.get("TimeTargeting") for i in found if int(i["Id"]) == cid),
                None,
            )
            cur_tt = cur_tt if isinstance(cur_tt, dict) else {}
            # v1.17.5: меняются только перечисленные дни, остальные остаются
            # как были. v1.17.7: проценты нетронутых дней сохраняются.
            base = _schedule_pct_by_day(cur_tt)
            by_day_pct: dict[int, list[int]] = (
                {d: [100] * 24 for d in range(1, 8)} if base is None
                else {d: list(base.get(d) or [100] * 24) for d in range(1, 8)}
            )
            if want["off"]:
                by_day_pct = {d: [100] * 24 for d in range(1, 8)}
            else:
                hours = set(want["hours"])
                for day in want["days"]:
                    by_day_pct[day] = [100 if h in hours else 0 for h in range(24)]
            if not any(any(p > 0 for p in row) for row in by_day_pct.values()):
                raise ValueError(
                    f"кампания {cid}: в итоговом расписании нет ни одного "
                    "часа показов. Снять все показы расписанием нельзя — "
                    "это пауза кампании (campaigns_state).")
            items = _schedule_pct_items(by_day_pct)
            tt: dict = {
                "Schedule": {"Items": items},
                # Поле обязательно в TimeTargeting — сохраняем текущее.
                "ConsiderWorkingWeekends":
                    cur_tt.get("ConsiderWorkingWeekends") or "NO",
            }
            hol = cur_tt.get("HolidaysSchedule")
            if isinstance(hol, dict) and hol.get("SuspendOnHolidays"):
                tt["HolidaysSchedule"] = hol
            body["TimeTargeting"] = tt
            schedule_desc[cid] = (
                f"расписание: {_fmt_schedule(cur_tt)} → "
                f"{_fmt_schedule({'Schedule': {'Items': items}})}"
            )
    desc = []
    warnings: list[str] = list(track_warnings)
    if params.name is not None:
        desc.append(f"имя → «{params.name.strip()}»")
    budget_desc: dict[int, str] = {}
    if params.daily_budget is not None:
        from directai_mcp.safety.rules import check_ratio, load_rules

        rules = load_rules(ctx.data_dir / "rules.toml" if ctx.data_dir else None)
        for item in found:
            cid = int(item["Id"])
            raw = item.get("DailyBudget") or {}
            old = (raw.get("Amount") / 1_000_000
                   if isinstance(raw, dict) and raw.get("Amount") else None)
            budget_desc[cid] = (
                f"дневной бюджет: {f'{old:g} ₽' if old else 'нет'} → "
                f"{params.daily_budget:g} ₽ ({params.daily_budget_mode})")
            warn = check_ratio(rules.max_budget_ratio, old, params.daily_budget,
                               f"кампания {cid} дневной бюджет")
            if warn:
                warnings.append(warn)
    if params.end_date is not None:
        desc.append(f"EndDate → {params.end_date}")
    if params.negatives is not None:
        desc.append(f"минус-фразы → {len(params.negatives)} шт")
    if params.tracking_params is not None:
        desc.append("tracking_params обновлены (макросы проверены)")
    excl_desc = {}
    if params.excluded_sites is not None:
        for cid in params.campaign_ids:
            excl_desc[cid] = (
                f"исключения площадок: {given['_excluded_preview'][cid]}")
    goals_desc: dict[int, str] = {}
    if goals_wanted or goals_reset:
        names_map = ctx.settings.goal_names or {}
        counters_map = ctx.settings.goal_counters or None
        if goals_wanted:
            after_goals = _fmt_goals(
                {"PriorityGoals": {"Items": given["_priority_goals"]}},
                names_map, counters_map,
            )
        else:
            after_goals = "набор сброшен (PriorityGoals=null) → вовлечённые сессии"
        for item in found:
            cid = int(item["Id"])
            goals_desc[cid] = (
                "ключевые цели: "
                f"{_fmt_goals(_block(item) or {}, names_map, counters_map)}"
                f" → {after_goals}"
            )
        if params.strategy is None:
            warnings.append("Смена стратегии/целей сбрасывает обучение кампании.")
    if params.strategy is not None:
        desc.append("стратегия обновлена")
        warnings.append("Смена стратегии/целей сбрасывает обучение кампании.")
        new_network = (
            params.strategy.get("Network", {}).get("BiddingStrategyType")
            if isinstance(params.strategy.get("Network"), dict)
            else None
        )
        if new_network not in (None, "SERVING_OFF"):
            turned_on = [
                str(cid)
                for cid in params.campaign_ids
                if _network_type(next(i for i in found if int(i["Id"]) == cid))
                == "SERVING_OFF"
            ]
            if turned_on:
                warnings.append(
                    "Показы в сетях (РСЯ) включаются у кампаний, где были выключены: "
                    + ", ".join(turned_on)
                    + "."
                )
    lines = [f"{names[cid]} ({cid}): " + "; ".join(
        desc + ([excl_desc[cid]] if cid in excl_desc else [])
        + ([budget_desc[cid]] if cid in budget_desc else [])
        + ([goals_desc[cid]] if cid in goals_desc else [])
        + ([schedule_desc[cid]] if cid in schedule_desc else []))
        for cid in params.campaign_ids]
    from directai_mcp.catalog.precondition import _norm_neg_list, _norm_sites
    camps_pre: dict = {}
    for cid in params.campaign_ids:
        item = next(i for i in found if int(i["Id"]) == cid)
        exp: dict = {}
        if params.negatives is not None:
            exp["negatives"] = _norm_neg_list(item.get("NegativeKeywords"))
        if params.excluded_sites is not None:
            exp["excluded_sites"] = _norm_sites(item.get("ExcludedSites"))
        if given.get("_time_targeting") is not None:
            cur_tt = (item.get("TimeTargeting")
                      if isinstance(item.get("TimeTargeting"), dict) else {})
            exp["schedule"] = {
                "schedule": _schedule_pct_rows(cur_tt),
                "consider": str(cur_tt.get("ConsiderWorkingWeekends") or "NO"),
                "holidays": _schedule_holidays(cur_tt),
            }
        if exp:
            camps_pre[str(cid)] = exp
    precondition = {"campaigns": camps_pre} if camps_pre else None
    return {
        "before": names,
        "requests": [("campaigns", "update", {"Campaigns": bodies},
                      "v501" if use_v501 else "v5")],
        "preview": "Будет выполнено:\n" + "\n".join(f"- {line}" for line in lines),
        "warnings": warnings,
        "precondition": precondition,
    }


async def _verify_campaigns_updated(ctx: Ctx, entry: AccountEntry, plan) -> dict:
    import asyncio as _asyncio

    params = plan.params
    assert isinstance(params, dict)
    # v1.16.0: читаем той же версией, что и запись (v5 отдаёт ЕПК как
    # TEXT_CAMPAIGN — ключевые цели лежали бы не в том блоке).
    requests = getattr(plan, "requests", None) or []
    version = str(requests[0][3]) if requests and len(requests[0]) > 3 else "v5"
    want_goals = params.get("priority_goals")
    want_reset = bool(params.get("priority_goals_reset"))
    goals_checked = want_goals is not None or want_reset
    want_keys = _goal_keys([_goal_item(g) for g in want_goals]) if want_goals else set()
    # v1.17.5: ожидаемое расписание берём из самого тела запроса — оно уже
    # слито с текущим (меняются только указанные дни).
    sent_schedule: dict[int, dict] = {}
    for req in requests:
        if len(req) < 3 or req[1] != "update" or req[0] != "campaigns":
            continue
        for body in (req[2] or {}).get("Campaigns") or []:
            if isinstance(body, dict) and body.get("TimeTargeting"):
                sent_schedule[int(body["Id"])] = body["TimeTargeting"]
    schedule_checked = bool(sent_schedule)
    tracking_checked = params.get("tracking_params") is not None
    strategy_checked = params.get("strategy") is not None
    sent_strategy: dict[int, dict] = {}
    for req in requests:
        if len(req) < 3 or req[1] != "update" or req[0] != "campaigns":
            continue
        for body in (req[2] or {}).get("Campaigns") or []:
            if not isinstance(body, dict) or body.get("Id") is None:
                continue
            block = body.get("UnifiedCampaign") or body.get("TextCampaign") or {}
            if isinstance(block, dict) and block.get("BiddingStrategy") is not None:
                sent_strategy[int(body["Id"])] = block["BiddingStrategy"]

    def _value_matches(sent: object, got: object) -> bool:
        if isinstance(sent, dict):
            if not isinstance(got, dict):
                return False
            return all(k in got and _value_matches(v, got[k])
                       for k, v in sent.items())
        if isinstance(sent, list):
            if not isinstance(got, list) or len(sent) != len(got):
                return False
            return all(_value_matches(a, b) for a, b in zip(sent, got))
        if isinstance(sent, bool) or isinstance(got, bool):
            return sent is got
        if isinstance(sent, (int, float)) and isinstance(got, (int, float)):
            return float(sent) == float(got)
        return sent == got

    def _check(current: dict) -> list[str]:
        bad: list[str] = []
        for cid in params["campaign_ids"]:
            cur = current.get(cid, {})
            block = _block(cur) or {}
            if (
                params.get("end_date") is not None
                and cur.get("EndDate") != params["end_date"]
            ):
                bad.append(f"{cid}.EndDate: {cur.get('EndDate')!r}")
            if tracking_checked:
                sent_track = params["tracking_params"]
                if cur.get("Type") != "UNIFIED_CAMPAIGN":
                    bad.append(
                        f"{cid}.tracking_params: не удалось сравнить "
                        "(TrackingParams читается только у UNIFIED_CAMPAIGN)")
                elif "TrackingParams" not in block:
                    bad.append(
                        f"{cid}.tracking_params: не удалось сравнить (нет в read-back)")
                elif str(block.get("TrackingParams") or "") != str(sent_track):
                    bad.append(f"{cid}.tracking_params: {block.get('TrackingParams')!r}")
            if strategy_checked:
                want_strategy = sent_strategy.get(cid, params.get("strategy"))
                got_strategy = block.get("BiddingStrategy")
                if not isinstance(got_strategy, dict):
                    bad.append(
                        f"{cid}.strategy: не удалось сравнить (нет в read-back)")
                elif not _value_matches(want_strategy, got_strategy):
                    bad.append(f"{cid}.strategy: расходится")
            if params.get("negatives") is not None:
                items = (
                    (cur.get("NegativeKeywords") or {}).get("Items")
                    if isinstance(cur.get("NegativeKeywords"), dict)
                    else cur.get("NegativeKeywords")
                ) or []
                if list(items) != params["negatives"]:
                    bad.append(f"{cid}.negatives: {len(items)} шт")
            if params.get("excluded_sites") is not None:
                raw = cur.get("ExcludedSites")
                seq = raw.get("Items") if isinstance(raw, dict) else raw
                got = {str(s).strip().casefold()
                       for s in seq or [] if str(s).strip()}
                want = {str(s).strip().casefold()
                        for s in params["excluded_sites"] if str(s).strip()}
                if not want <= got:
                    bad.append(f"{cid}.excluded: {len(got)} шт")
            if params.get("name") is not None and cur.get("Name") != params["name"].strip():
                bad.append(f"{cid}.Name: {cur.get('Name')!r}")
            if params.get("daily_budget") is not None:
                amount = (cur.get("DailyBudget") or {}).get("Amount")
                want_amount = round(params["daily_budget"] * 1_000_000)
                if amount != want_amount:
                    bad.append(f"{cid}.DailyBudget: {amount!r}")
            if goals_checked:
                got_keys = _goal_keys(_goals_of(cur))
                if got_keys != want_keys:
                    bad.append(
                        f"{cid}.priority_goals: "
                        f"{sorted((g, v) for g, v, _ in got_keys)}"
                    )
            if schedule_checked and cid in sent_schedule:
                cur_tt = cur.get("TimeTargeting")
                got_pct = _schedule_pct_by_day(cur_tt)
                want_pct = _schedule_pct_by_day(sent_schedule[cid])
                has_schedule = bool(
                    isinstance(cur_tt, dict) and cur_tt.get("Schedule"))
                want_full = (
                    isinstance(want_pct, dict)
                    and all(all(p == 100 for p in want_pct[d])
                            for d in range(1, 8))
                )
                # API может не отдавать Schedule для «круглосуточно».
                if got_pct != want_pct and not (
                    want_full and not has_schedule and got_pct is None
                ):
                    bad.append(f"{cid}.schedule: проценты/часы расходятся")
        return bad

    async def _read() -> dict:
        text_fields: list[str] = []
        unified_fields: list[str] = []
        if goals_checked:
            text_fields.append("PriorityGoals")
            unified_fields.append("PriorityGoals")
        if strategy_checked:
            text_fields.append("BiddingStrategy")
            unified_fields.append("BiddingStrategy")
        # Docs campaigns/get: TrackingParams есть только в
        # UnifiedCampaignFieldNames, в TextCampaignFieldNames его нет.
        if tracking_checked:
            unified_fields.append("TrackingParams")
        read_params: dict = {
            "SelectionCriteria": {"Ids": params["campaign_ids"]},
            "FieldNames": ["Id", "Type", "Name", "EndDate", "NegativeKeywords",
                           "ExcludedSites", "DailyBudget"]
            + (["TimeTargeting"] if schedule_checked else []),
        }
        if text_fields:
            read_params["TextCampaignFieldNames"] = text_fields
        if unified_fields:
            read_params["UnifiedCampaignFieldNames"] = unified_fields
        client = ctx.direct()
        try:
            found = await client.get_all(
                "campaigns",
                read_params,
                entry.login,
                "Campaigns",
                version,
            )
        finally:
            await client.aclose()
        return {int(i["Id"]): i for i in found if i.get("Id") is not None}

    current = await _read()
    bad = _check(current)
    if bad:
        # Репликация API отставет: один повтор read-back после паузы.
        await _asyncio.sleep(10)
        current = await _read()
        bad = _check(current)
    note = "подтверждено read-back."
    if goals_checked:
        names_map = ctx.settings.goal_names or {}
        counters_map = ctx.settings.goal_counters or None
        parts = []
        for cid in params["campaign_ids"]:
            text_goals = (
                "набор отсутствует"
                if want_reset
                else _fmt_goals(_block(current.get(cid, {})) or {},
                                names_map, counters_map)
            )
            parts.append(f"{cid}: {text_goals}")
        note += " Ключевые цели после записи — " + "; ".join(parts) + "."
    if bad:
        return {
            "after": {k: v.get("EndDate") for k, v in current.items()},
            "ok": False,
            "note": "read-back НЕ подтвердил: " + "; ".join(bad),
        }
    return {
        "after": {k: v.get("EndDate") for k, v in current.items()},
        "ok": True,
        "note": note,
    }


write_action(
    "campaigns_update",
    "Изменение кампаний: даты, расписание показов (schedule: дни 1–7 и часы "
    "0–23 либо from_hour–to_hour; schedule_off — круглосуточно), минусы, "
    "исключения площадок, tracking_params, "
    "имя, дневной бюджет, стратегия, ключевые цели (priority_goals — "
    "ценности в ₽, набор заменяется целиком; сброс — priority_goals_reset) "
    "(бюджет/стратегия/цели/имя — по политике guard: "
    "block — запрет, confirm — опасная операция с owner_confirmed; "
    "ENABLE_AREA_OF_INTEREST_TARGETING только читается — запись отклоняется)",
    ("изменить кампанию", "campaigns", "update", "настройки кампании",
     "исключить площадки", "excluded", "ключевые цели", "цели кампании",
     "ценность конверсии", "priority goals", "расписание", "часы работы",
     "время показов", "time targeting", "schedule"),
    CampaignsUpdateParams,
    prepare=_prepare_campaigns_update,
    apply=lambda ctx, entry, plan: _apply_batch_campaigns(ctx, entry, plan),
    verify=_verify_campaigns_updated,
)
