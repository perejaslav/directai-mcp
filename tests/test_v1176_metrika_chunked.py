"""v1.17.6: транспорт Метрики декодирует Transfer-Encoding: chunked и gzip.

Регрессия: большие ответы stat/v1/data (landing за 7–14 дней, region)
приходили chunked, `_mget` возвращал тело с hex-размерами чанков, и
`json.loads` падал с `bad json (Extra data: line 1 column 2)`.
"""

import gzip
import json

import pytest

from directai_mcp.catalog import metrika_goals as _mg
from directai_mcp.catalog.metrika_goals import MetrikaError


def _raw(body: bytes, *headers: str) -> bytes:
    head = ["HTTP/1.1 200 OK", *headers]
    return ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body


# -- chunked -----------------------------------------------------------------


def test_chunked_size_starts_with_digit():
    body = b"5\r\nhello\r\n0\r\n\r\n"
    status, out = _mg._parse_response(_raw(body, "Transfer-Encoding: chunked"))
    assert status == "HTTP/1.1 200 OK"
    assert out == b"hello"


def test_chunked_size_starts_with_letter():
    body = b"a\r\n0123456789\r\n0\r\n\r\n"
    _, out = _mg._parse_response(_raw(body, "Transfer-Encoding: chunked"))
    assert out == b"0123456789"


def test_chunked_multiple_chunks():
    body = b"5\r\nhello\r\n1\r\n \r\n5\r\nworld\r\n0\r\n\r\n"
    _, out = _mg._parse_response(_raw(body, "Transfer-Encoding: chunked"))
    assert out == b"hello world"


def test_chunked_extensions_and_trailers():
    body = (
        b"5;foo=bar\r\nhello\r\n"
        b"6;ext=1;flag\r\n world\r\n"
        b"0;last=yes\r\n"
        b"X-Trailer: yes\r\n"
        b"Another-Trailer: 1\r\n\r\n"
    )
    _, out = _mg._parse_response(_raw(body, "Transfer-Encoding: chunked"))
    assert out == b"hello world"


def test_chunked_headers_are_case_insensitive_and_json_parses():
    payload = {"data": [{"dimensions": [{"name": "/page"}], "metrics": [1.0]}]}
    encoded = json.dumps(payload).encode("utf-8")
    body = f"{len(encoded):x}\r\n".encode() + encoded + b"\r\n0\r\n\r\n"
    status, out = _mg._parse_response(
        _raw(body, "transfer-ENCODING: Chunked", "content-type: application/json")
    )
    assert status == "HTTP/1.1 200 OK"
    assert json.loads(out.decode("utf-8")) == payload


@pytest.mark.parametrize(
    "body",
    [
        b"",  # пустой поток
        b"5\r\nhel",  # данных меньше размера чанка
        b"5\r\nhello",  # нет CRLF после данных
        b"5\r\nhelloXX",  # после данных не CRLF
        b"5\r\nhello\r\n",  # нет нулевого чанка
        b"zz\r\nhello\r\n0\r\n\r\n",  # не hex-размер
        b"0\r\n",  # нет завершающей пустой строки трейлеров
        b"0\r\nX-Trailer: 1\r\n",  # трейлеры оборваны
    ],
)
def test_chunked_truncated_or_broken_raises_clear_error(body):
    with pytest.raises(MetrikaError, match="metrika chunked:"):
        _mg._parse_response(_raw(body, "Transfer-Encoding: chunked"))


def test_non_chunked_body_unchanged():
    _, out = _mg._parse_response(
        _raw(b'{"ok": true}', "Content-Type: application/json")
    )
    assert out == b'{"ok": true}'


# -- gzip --------------------------------------------------------------------


def test_gzip_content_encoding_decompressed():
    payload = {"data": [], "total_rows": 0}
    packed = gzip.compress(json.dumps(payload).encode("utf-8"))
    _, out = _mg._parse_response(_raw(packed, "Content-Encoding: gzip"))
    assert json.loads(out.decode("utf-8")) == payload


def test_gzip_after_chunked_decoding():
    packed = gzip.compress(b'{"ok": true}')
    body = f"{len(packed):x}\r\n".encode() + packed + b"\r\n0\r\n\r\n"
    _, out = _mg._parse_response(
        _raw(body, "Transfer-Encoding: chunked", "Content-Encoding: gzip")
    )
    assert out == b'{"ok": true}'


def test_bad_gzip_raises_clear_error():
    with pytest.raises(MetrikaError, match="metrika gzip:"):
        _mg._parse_response(_raw(b"not gzip", "Content-Encoding: gzip"))
