#!/usr/bin/env python3
# ruff: noqa: S101
"""
my_lib.store.amazon.scrape モジュールのユニットテスト
"""

from __future__ import annotations

import unittest.mock

import lxml.html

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


def _page_from_html(html: str) -> unittest.mock.MagicMock:
    """HTML に対して実際に XPath を評価する商品ページのモックを返す"""
    root = lxml.html.fromstring(html)
    page = unittest.mock.MagicMock()
    page.find.return_value = None
    page.find_all.side_effect = lambda locator: [
        _element(element.text_content().strip()) for element in root.xpath(locator.value)
    ]
    return page


# 推奨出品が無い商品ページ（購入ボックスに価格が無く、購入ボックスの外に a-color-price がある）
_UNQUALIFIED_BUYBOX_HTML = """
<html><body>
  <div id="centerCol">
    <div id="twister">{swatch}</div>
    <div id="newerVersion_feature_div">
      <span class="a-size-base a-color-price">￥5,527</span>
    </div>
  </div>
  <div id="rightCol">
    <div id="desktop_buybox"><div id="buybox">
      <div id="unqualifiedBuyBox"><span class="a-button-text">すべての出品を見る</span></div>
    </div></div>
  </div>
</body></html>
"""


class TestFetchPriceImplBuyboxScope:
    """_fetch_price_impl が購入ボックスの外の a-color-price を拾わないことのテスト"""

    def _run(self, html: str) -> tuple[AmazonItem, unittest.mock.MagicMock]:
        item = AmazonItem.from_asin("B0F4BS5NYZ")
        with unittest.mock.patch.object(my_lib.notify.slack, "error_with_image") as notify:
            result = _fetch_price_impl(_page_from_html(html), my_lib.notify.slack.SlackEmptyConfig(), item)
        assert result is True
        return item, notify

    def test_newer_model_price_is_not_used(self):
        """「この商品には新しいモデルがあります」欄の後継機種の価格を取り込まない"""
        item, notify = self._run(_UNQUALIFIED_BUYBOX_HTML.format(swatch=""))

        assert item.price == 0
        notify.assert_not_called()

    def test_swatch_stock_text_is_not_used(self):
        """カラー選択の在庫表示があっても、後継機種の価格を取り込まない"""
        swatch = '<span class="a-size-mini a-color-price">残り1点 ご注文はお早めに</span>'
        item, notify = self._run(_UNQUALIFIED_BUYBOX_HTML.format(swatch=swatch))

        assert item.price == 0
        notify.assert_not_called()

    def test_price_inside_buybox_is_used(self):
        """購入ボックス内の a-color-price は従来どおり取り込む"""
        html = """
        <html><body>
          <div id="newerVersion_feature_div"><span class="a-color-price">￥5,527</span></div>
          <div id="buybox"><span class="a-size-medium a-color-price">￥118,259</span></div>
        </body></html>
        """
        item, _ = self._run(html)

        assert item.price == 118259

    def test_out_of_stock_text_inside_buybox(self):
        """購入ボックス内の在庫切れ表示は従来どおり価格なしとして扱う"""
        html = """
        <html><body>
          <div id="newerVersion_feature_div"><span class="a-color-price">￥5,527</span></div>
          <div id="buybox"><div id="outOfStock">
            <span class="a-color-price a-text-bold">現在在庫切れです。</span>
          </div></div>
        </body></html>
        """
        item, notify = self._run(html)

        assert item.price == 0
        notify.assert_not_called()
