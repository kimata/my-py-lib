#!/usr/bin/env python3
# ruff: noqa: S101
"""
my_lib.store.amazon.scrape モジュールのユニットテスト
"""

from __future__ import annotations

import logging
import unittest.mock

import lxml.html
import pytest

import my_lib.browser
import my_lib.notify.slack
from my_lib.store.amazon.models import AmazonItem
from my_lib.store.amazon.scrape import (
    _BuyboxReading,
    _BuyboxState,
    _compare_with_buybox_reading,
    _fetch_price_impl,
    _looks_like_price,
    _read_buybox,
    fetch_price,
)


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

    def find_all(locator: my_lib.browser.Locator) -> list[unittest.mock.MagicMock]:
        elements = []
        for found in root.xpath(locator.value):
            element = _element(found.text_content().strip())
            element.evaluate.return_value = found.text_content()
            elements.append(element)
        return elements

    page.find_all.side_effect = find_all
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


# 購入ボックス用のJSON価格データ（新品と中古が切り替えられる商品ページのもの）
_PRICE_DATA_JSON = (
    '{"desktop_buybox_group_1":['
    '{"displayPrice":"￥14,000","priceAmount":14000.00,"buyingOptionType":"NEW"},'
    '{"displayPrice":"￥10,900","priceAmount":10900.00,"buyingOptionType":"USED"}]}'
)


def _buybox_html(buybox: str, outside: str = "") -> str:
    """購入ボックスの中身 (buybox) と、その外側の要素 (outside) から商品ページの HTML を作る"""
    return f"""
    <html><body>
      <div id="centerCol">
        <div id="newerVersion_feature_div"><span class="a-color-price">￥5,527</span></div>
        {outside}
      </div>
      <div id="rightCol"><div id="desktop_buybox"><div id="buybox">{buybox}</div></div></div>
    </body></html>
    """


_QUALIFIED_HTML = _buybox_html(
    '<div id="desktop_qualifiedBuyBox"><span class="a-color-price">140pt (1%)</span></div>',
    outside=f'<div class="twister-plus-buying-options-price-data">{_PRICE_DATA_JSON}</div>',
)


class TestReadBuybox:
    """_read_buybox が購入ボックスの状態と新品価格を読み取ることのテスト"""

    def test_qualified_reads_new_price_from_json(self):
        """推奨出品があるページでは、JSON価格データの新品価格を読む（中古価格は読まない）"""
        reading = _read_buybox(_page_from_html(_QUALIFIED_HTML))

        assert reading == _BuyboxReading(_BuyboxState.QUALIFIED, 14000)

    def test_qualified_without_json_has_no_price(self):
        reading = _read_buybox(_page_from_html(_buybox_html('<div id="qualifiedBuybox"></div>')))

        assert reading == _BuyboxReading(_BuyboxState.QUALIFIED, None)

    @pytest.mark.parametrize(
        ("buybox", "state"),
        [
            ('<div id="unqualifiedBuyBox">すべての出品を見る</div>', _BuyboxState.UNQUALIFIED),
            ('<div id="outOfStock"><span>現在在庫切れです。</span></div>', _BuyboxState.OUT_OF_STOCK),
            (
                '<div id="usedOnlyBuybox"><div id="usedBuySection">￥25,000</div></div>',
                _BuyboxState.USED_ONLY,
            ),
            ("", _BuyboxState.UNKNOWN),
        ],
    )
    def test_state_without_new_price(self, buybox: str, state: _BuyboxState):
        """新品の価格が表示されない状態では、ページ内に価格表示があっても価格を読まない"""
        reading = _read_buybox(_page_from_html(_buybox_html(buybox)))

        assert reading == _BuyboxReading(state, None)


class TestCompareWithBuyboxReading:
    """_compare_with_buybox_reading（状態判定方式との並走確認）のテスト"""

    def _run(self, html: str, price: int, caplog: pytest.LogCaptureFixture) -> list[str]:
        item = AmazonItem.from_asin("B0CGR586KV")
        item.price = price
        with caplog.at_level(logging.WARNING):
            _compare_with_buybox_reading(_page_from_html(html), item)
        assert item.price == price  # item は変更しない
        return [record.getMessage() for record in caplog.records]

    def test_same_price_is_silent(self, caplog: pytest.LogCaptureFixture):
        assert self._run(_QUALIFIED_HTML, 14000, caplog) == []

    def test_no_price_on_both_is_silent(self, caplog: pytest.LogCaptureFixture):
        html = _buybox_html('<div id="unqualifiedBuyBox"></div>')
        assert self._run(html, 0, caplog) == []

    def test_different_price_is_logged(self, caplog: pytest.LogCaptureFixture):
        messages = self._run(_QUALIFIED_HTML, 10900, caplog)

        assert len(messages) == 1
        assert "legacy=10900, buybox=14000 (state=qualified)" in messages[0]

    def test_price_without_buybox_price_is_logged(self, caplog: pytest.LogCaptureFixture):
        """従来方式だけが価格を取得した場合（購入ボックス外の価格の誤取得など）はログに出す"""
        html = _buybox_html('<div id="unqualifiedBuyBox"></div>')
        messages = self._run(html, 5527, caplog)

        assert len(messages) == 1
        assert "legacy=5527, buybox=0 (state=unqualified)" in messages[0]

    def test_unknown_state_is_logged(self, caplog: pytest.LogCaptureFixture):
        messages = self._run(_buybox_html(""), 0, caplog)

        assert len(messages) == 1
        assert "state=unknown" in messages[0]

    def test_browser_error_is_ignored(self, caplog: pytest.LogCaptureFixture):
        """読み取りに失敗しても、従来方式の結果には影響させない"""
        item = AmazonItem.from_asin("B0CGR586KV")
        item.price = 14000
        page = unittest.mock.MagicMock()
        page.find_all.side_effect = my_lib.browser.BrowserError("closed")

        with caplog.at_level(logging.WARNING):
            _compare_with_buybox_reading(page, item)

        assert item.price == 14000
        assert caplog.records == []


class TestFetchPriceComparesWithBuybox:
    """fetch_price が従来方式の取得後に並走確認を行うことのテスト"""

    def _run(self, impl_result: bool) -> unittest.mock.MagicMock:
        item = AmazonItem.from_asin("B0CGR586KV")
        with (
            unittest.mock.patch("my_lib.store.amazon.scrape._wait_for_product_page"),
            unittest.mock.patch("my_lib.store.amazon.scrape._fetch_price_impl", return_value=impl_result),
            unittest.mock.patch("my_lib.store.amazon.scrape._compare_with_buybox_reading") as compare,
        ):
            fetch_price(unittest.mock.MagicMock(), item)
        return compare

    def test_compared_after_page_is_read(self):
        self._run(True).assert_called_once()

    def test_not_compared_when_page_failed_to_load(self):
        self._run(False).assert_not_called()
