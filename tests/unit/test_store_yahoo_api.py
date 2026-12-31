#!/usr/bin/env python3
# ruff: noqa: S101
"""my_lib.store.yahoo の API クライアントのユニットテスト."""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

import pytest
import requests

from my_lib.store.yahoo import api
from my_lib.store.yahoo.credentials import YahooApiConfig

_CONFIG = YahooApiConfig(client_id="client", secret="secret")  # noqa: S106
_CONDITION = api.SearchCondition(keyword="4549292133233", jan="4549292133233")


def _make_response(status_code: int, body: dict[str, Any]) -> requests.Response:
    """任意のステータス・JSON 本文を持つ requests.Response を組み立てる"""
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(body).encode()
    response.url = api._API_ENDPOINT
    return response


class TestSearchErrorHandling:
    """「該当なし」と「取得失敗」の区別"""

    def test_api_error_returns_empty_by_default(self):
        """既定では API エラー時も空リストを返す（従来の挙動）"""
        with mock.patch.object(api.requests, "get", return_value=_make_response(500, {})):
            assert api.search(_CONFIG, _CONDITION) == []

    def test_http_error_raises_when_requested(self):
        with (
            mock.patch.object(api.requests, "get", return_value=_make_response(500, {})),
            pytest.raises(requests.HTTPError),
        ):
            api.search(_CONFIG, _CONDITION, raise_on_error=True)

    def test_connection_error_raises_when_requested(self):
        with (
            mock.patch.object(api.requests, "get", side_effect=requests.ConnectionError("down")),
            pytest.raises(requests.ConnectionError),
        ):
            api.search(_CONFIG, _CONDITION, raise_on_error=True)

    def test_no_hit_returns_empty_even_when_requested(self):
        """API が成功して 0 件なら、例外ではなく空リスト（該当なし）"""
        body = {"totalResultsAvailable": 0, "hits": []}
        with mock.patch.object(api.requests, "get", return_value=_make_response(200, body)):
            assert api.search(_CONFIG, _CONDITION, raise_on_error=True) == []
