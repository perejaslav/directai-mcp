"""v1.17.7 misc: журнал по кабинету, CSV/MD, минус-слова, токен в данных."""

import csv
import json
import sqlite3

import httpx
import pytest

import directai_mcp.catalog.campaigns as _cm  # noqa: F401 (реестр)
from directai_mcp.catalog.keywords import (
    _kw_blocked_by_minus,
    _kw_content_words,
    _prepare_keywords_add,
    _validate_kw_text,
)
from directai_mcp.catalog.registry import ACTIONS, Ctx
from directai_mcp.config import AccountEntry, Settings
from directai_mcp.fmt import render_table, save_csv, save_report_table
from directai_mcp.safety import journal as journal_mod
from directai_mcp.server import PLANS, do_apply_write, do_get_log, do_plan_write

H = "https://api.direct.yandex.com/json"
V5 = f"{H}/v5"
LEGIT = "utm_source=yandex&token=promo123"
TOKEN = "super-secret-token-12345"


@pytest.fixture(autouse=True)
def _clean_plans():
    PLANS.clear()
    yield
    PLANS.clear()


def _ctx(tmp_path, *, token="t", accounts=None):
    accounts = accounts or {"m": AccountEntry(alias="m", login="agency-login")}
    return Ctx(
        settings=Settings(
            auth_login="agency-login",
            accounts=accounts,
            accounts_path=tmp_path / "accounts.toml",
        ),
        token=token,
        data_dir=tmp_path,
    )


def _entry():
    return AccountEntry(alias="m", login="agency-login")


def _ok(result):
    return httpx.Response(200, json={"result": result})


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


# -- 16. журнал: фильтр по кабинету до LIMIT ---------------------------------


def test_get_log_filters_by_account_in_sql(tmp_path):
    ctx = _ctx(tmp_path, accounts={
        "m": AccountEntry(alias="m", login="login-a"),
        "n": AccountEntry(alias="n", login="login-b"),
    })
    conn = journal_mod.connect(tmp_path)
    try:
        # Записи login-a старше пяти записей login-b.
        for i in range(2):
            journal_mod.insert(
                conn, plan_id=f"p-a{i}", action="keywords_state",
                account_login="login-a", params={}, before=None, requests=[],
                response=None, after=None, status="applied", summary=f"A{i}")
        for i in range(5):
            journal_mod.insert(
                conn, plan_id=f"p-b{i}", action="keywords_state",
                account_login="login-b", params={}, before=None, requests=[],
                response=None, after=None, status="applied", summary=f"B{i}")
    finally:
        conn.close()
    out = do_get_log(ctx, limit=3, account="m")
    assert out.count("\n") == 2
    assert "@login-a" in out and "@login-b" not in out
    assert "A1" in out and "A0" in out
    all_out = do_get_log(ctx, limit=3, account="all")
    assert all_out.count("\n") == 3
    assert "B4" in all_out and "B3" in all_out and "B2" in all_out
    assert "A1" not in all_out


# -- 17. отчёты: CSV через csv.writer, MD без разрыва таблицы ----------------


@pytest.mark.parametrize("kind", ["save_csv", "save_report_table"])
def test_csv_quoting_roundtrip(tmp_path, kind):
    columns = ["Name", "Cost", "Note", "Empty"]
    rows = [
        {"Name": ' окна; "дешево"\nсрочно ', "Cost": 12.5,
         "Note": "a\r\nb; c", "Empty": None},
        {"Name": "просто", "Cost": None, "Note": "x;y", "Empty": ""},
    ]
    if kind == "save_csv":
        path = save_csv(tmp_path / "exports", "report", columns, rows)
    else:
        path = save_report_table(tmp_path / "reports", "stats_summary",
                                 "m", "контекст", columns, rows, "csv")
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        parsed = list(csv.reader(f, delimiter=";"))
    assert parsed[0] == columns
    assert parsed[1] == [' окна; "дешево"\nсрочно ', "12,5", "a\r\nb; c", ""]
    assert parsed[2] == ["просто", "", "x;y", ""]


def test_render_table_escapes_pipes_and_newlines():
    context = "Контекст | с трубой\nи переносом"
    columns = ["A | B", "C"]
    rows = [{"A | B": "x|y\r\nz", "C": "p\rq\nr"}]
    out = render_table(context, columns, rows, 10, with_totals=False)
    assert out.startswith(context + "\n\n")
    table = out.split("\n\n", 1)[1].split("\n")
    assert table[0] == r"| A \| B | C |"
    assert table[2] == r"| x\|y z | p q r |"
    assert len(table) == 3


# -- 18. минус-слова в ключевых фразах ---------------------------------------


def test_kw_minus_words_excluded_from_word_limit():
    assert _kw_content_words("купить окна -дешево -срочно") == ["купить", "окна"]
    assert _kw_content_words("санкт-петербург -купить") == ["санкт-петербург"]
    # 7 содержательных + 3 минус-слова: минусы в лимит 7 слов не входят.
    _validate_kw_text("а б в г д е ж -дешево -срочно -сегодня")
    with pytest.raises(ValueError, match="8 слов"):
        _validate_kw_text("а б в г д е ж и -дешево")
    # 35 символов на слово без минуса действует и для минус-слов.
    _validate_kw_text("окна -" + "а" * 35)
    with pytest.raises(ValueError, match="длиннее 35"):
        _validate_kw_text("окна -" + "а" * 36)


async def test_kw_minus_heuristic_both_directions(respx_mock, tmp_path):
    respx_mock.post(f"{V5}/adgroups").mock(return_value=_ok({
        "AdGroups": [{"Id": 10, "CampaignId": 2,
                      "NegativeKeywords": {"Items": ["-дешево"]}}]}))
    respx_mock.post(f"{V5}/campaigns").mock(return_value=_ok({
        "Campaigns": [{"Id": 2, "NegativeKeywords": {"Items": ["-двери"]}}]}))
    respx_mock.post(f"{V5}/keywords").mock(return_value=_ok({"Keywords": []}))
    own_minus = "окна купить -дешево"
    words = {w.casefold() for w in _kw_content_words(own_minus)}
    assert _kw_blocked_by_minus(words, "-дешево") is None
    assert _kw_blocked_by_minus(words, "-окна") == "-окна"
    params = ACTIONS["keywords_add"].params(account="m", adgroup_id=10, keywords=[
        {"text": own_minus}, {"text": "двери купить"}])
    prep = await _prepare_keywords_add(_ctx(tmp_path), _entry(), params)
    warns = [w for w in prep["warnings"] if "заблокирует показ" in w]
    assert warns == [
        ("«двери купить»: минус-фраза «-двери» заблокирует показ "
         "(эвристика: все слова минуса внутри фразы).")]


# -- А. токен: точное значение в данных, redact в тексте ---------------------


async def test_sanitize_obj_keeps_legit_values_and_hides_exact_token(
    respx_mock, tmp_path, monkeypatch
):
    ctx = _ctx(tmp_path, token=TOKEN)

    def campaigns(request):
        body = json.loads(request.content)
        if body["method"] == "update":
            return _ok({"UpdateResults": [{"Id": 1}, {"Id": 2}],
                        "TrackingParams": LEGIT, "Secret": TOKEN})
        return _ok({"Campaigns": [
            {"Id": 1, "Name": "[TEST DirectAI] Тест", "Type": "TEXT_CAMPAIGN",
             "ExcludedSites": {"Items": []}, "EndDate": LEGIT},
            {"Id": 2, "Name": "[TEST DirectAI] Тест", "Type": "TEXT_CAMPAIGN",
             "ExcludedSites": {"Items": []}, "EndDate": TOKEN},
        ]})

    for version in ("v5", "v501"):
        respx_mock.post(f"{H}/{version}/campaigns").mock(side_effect=campaigns)
    out = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1, 2], "excluded_sites": ["ok.ru"]})
    pid = out.split()[1].rstrip(":")
    applied = await do_apply_write(ctx, pid)
    assert "Запись журнала" in applied, applied
    assert TOKEN not in applied, applied
    row = _journal_rows(tmp_path)[-1]
    blob = json.dumps(row, ensure_ascii=False)
    assert TOKEN not in blob, blob
    assert LEGIT in row["after_json"], row["after_json"]
    assert LEGIT in row["response_json"], row["response_json"]
    assert row["after_json"].count("***") == 1
    assert row["response_json"].count("***") == 1

    # Тексты (ошибки, lines, note) по-прежнему проходят redact().
    from directai_mcp.catalog import precondition as _pre

    async def boom(*_a, **_k):
        raise RuntimeError(f"boom token={TOKEN}")

    monkeypatch.setattr(_pre, "check_precondition", boom)
    out2 = await do_plan_write(ctx, "campaigns_update", {
        "account": "m", "campaign_ids": [1], "excluded_sites": ["ok.ru"]})
    pid2 = out2.split()[1].rstrip(":")
    failed = await do_apply_write(ctx, pid2)
    assert TOKEN not in failed, failed
    assert "token=***" in failed, failed
    blob2 = json.dumps(_journal_rows(tmp_path)[-1], ensure_ascii=False)
    assert TOKEN not in blob2 and "token=***" in blob2, blob2
