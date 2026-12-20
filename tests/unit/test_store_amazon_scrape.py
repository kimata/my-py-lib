#!/usr/bin/env python3
# ruff: noqa: S101
"""
my_lib.store.amazon.scrape モジュールのユニットテスト
"""

from __future__ import annotations

import unittest.mock

import my_lib.notify.slack
from my_lib.store.amazon.models import AmazonItem
from my_lib.store.amazon.scrape import _fetch_price_impl, _looks_like_price


class TestLooksLikePrice:
    """_looks_like_price 関数のテスト"""

    def test_accepts_price_text(self):
        """通貨記号・単位を含むテキストは価格とみなす"""
        assert _looks_like_price("￥118,259")
        assert _looks_like_price("¥1,099")
        assert _looks_like_price("118,259円")

    def test_rejects_stock_text(self):
        """在庫表示は価格とみなさない"""
        assert not _looks_like_price("残り1点 ご注文はお早めに")
        assert not _looks_like_price("残り9点（入荷予定あり）")
        assert not _looks_like_price("")


def _element(text: str) -> unittest.mock.MagicMock:
    element = unittest.mock.MagicMock()
    element.text = text
    return element


def _page_with_color_price(text: str) -> unittest.mock.MagicMock:
    """価格要素がなく、a-color-price だけが存在する商品ページのモックを返す"""
    page = unittest.mock.MagicMock()
    page.find.return_value = None

    def find_all(xpath: object) -> list[unittest.mock.MagicMock]:
        if "a-color-price" in str(xpath):
            return [_element(text)]
        return []

    page.find_all.side_effect = find_all
    return page


class TestFetchPriceImplColorPriceFallback:
    """_fetch_price_impl の a-color-price フォールバックのテスト"""

    def test_stock_text_is_not_parsed_as_price(self):
        """「残りN点」の在庫数を価格として取り込まない"""
        item = AmazonItem.from_asin("B0FD1P65Z3")
        page = _page_with_color_price("残り1点 ご注文はお早めに")

        result = _fetch_price_impl(page, my_lib.notify.slack.SlackEmptyConfig(), item)

        assert result is True
        assert item.price == 0

    def test_price_text_is_parsed(self):
        """価格表記であれば従来どおり取り込む"""
        item = AmazonItem.from_asin("B0FD1P65Z3")
        page = _page_with_color_price("￥118,259")

        result = _fetch_price_impl(page, my_lib.notify.slack.SlackEmptyConfig(), item)

        assert result is True
        assert item.price == 118259
