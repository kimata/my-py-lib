#!/usr/bin/env python3
# ruff: noqa: S101
"""
my_lib.store.amazon.scrape モジュールのユニットテスト
"""

from __future__ import annotations

import unittest.mock

import lxml.html
import pytest

import my_lib.browser
import my_lib.notify.slack
from my_lib.store.amazon.models import AmazonItem, Availability
from my_lib.store.amazon.scrape import (
    _BuyboxReading,
    _BuyboxState,
    _fetch_price_impl,
    _read_buybox,
    fetch_price,
)


def _page_from_html(html: str) -> unittest.mock.MagicMock:
    """HTML に対して実際に XPath を評価する商品ページのモックを返す"""
    root = lxml.html.fromstring(html)
    page = unittest.mock.MagicMock()
    page.find.return_value = None

    def find_all(locator: my_lib.browser.Locator) -> list[unittest.mock.MagicMock]:
        elements = []
        for found in root.xpath(locator.value):
            element = unittest.mock.MagicMock()
            element.text = found.text_content().strip()
            element.evaluate.return_value = found.text_content()
            elements.append(element)
        return elements

    page.find_all.side_effect = find_all
    return page


# 購入ボックス用のJSON価格データ（新品と中古が切り替えられる商品ページのもの）
_PRICE_DATA_JSON = (
    '{"desktop_buybox_group_1":['
    '{"displayPrice":"￥14,000","priceAmount":14000.00,"buyingOptionType":"NEW"},'
    '{"displayPrice":"￥10,900","priceAmount":10900.00,"buyingOptionType":"USED"}]}'
)

# 新品だけが表示されている商品ページのJSON価格データ
_PRICE_DATA_JSON_NEW_ONLY = (
    '{"desktop_buybox_group_1":[{"displayPrice":"￥14,000","priceAmount":14000.00,"buyingOptionType":"NEW"}]}'
)

# Amazonアウトレットが販売元であることを示すリンク
_OUTLET_SELLER_HTML = '<div id="merchant-info"><a href="/b?node=2761990051">Amazonアウトレット</a></div>'


def _buybox_html(buybox: str, outside: str = "") -> str:
    """購入ボックスの中身 (buybox) と、その外側の要素 (outside) から商品ページの HTML を作る.

    購入ボックスの外には、価格と紛らわしい表示（カラー選択の在庫表示、後継機種の価格）を置く。
    """
    return f"""
    <html><body>
      <div id="centerCol">
        <div id="twister"><span class="a-size-mini a-color-price">残り1点 ご注文はお早めに</span></div>
        <div id="newerVersion_feature_div"><span class="a-color-price">￥5,527</span></div>
        {outside}
      </div>
      <div id="rightCol"><div id="desktop_buybox"><div id="buybox">{buybox}</div></div></div>
    </body></html>
    """


def _price_data(json_text: str) -> str:
    return f'<div class="twister-plus-buying-options-price-data">{json_text}</div>'


_QUALIFIED_BUYBOX = '<div id="desktop_qualifiedBuyBox"><span class="a-color-price">140pt (1%)</span></div>'
_QUALIFIED_HTML = _buybox_html(_QUALIFIED_BUYBOX, outside=_price_data(_PRICE_DATA_JSON))

# 新品の価格が表示されない購入ボックス
_NO_NEW_PRICE_BUYBOXES = [
    ('<div id="unqualifiedBuyBox">すべての出品を見る</div>', _BuyboxState.UNQUALIFIED),
    ('<div id="outOfStock"><span>現在在庫切れです。</span></div>', _BuyboxState.OUT_OF_STOCK),
    ('<div id="usedOnlyBuybox"><div id="usedBuySection">￥25,000</div></div>', _BuyboxState.USED_ONLY),
]


class TestReadBuybox:
    """_read_buybox が購入ボックスの状態と新品価格を読み取ることのテスト"""

    def test_qualified_reads_new_price_from_json(self):
        """推奨出品があるページでは、JSON価格データの新品価格を読む（中古価格は読まない）"""
        reading = _read_buybox(_page_from_html(_QUALIFIED_HTML))

        assert reading == _BuyboxReading(_BuyboxState.QUALIFIED, 14000)

    def test_qualified_without_json_has_no_price(self):
        reading = _read_buybox(_page_from_html(_buybox_html('<div id="qualifiedBuybox"></div>')))

        assert reading == _BuyboxReading(_BuyboxState.QUALIFIED, None)

    @pytest.mark.parametrize(("buybox", "state"), [*_NO_NEW_PRICE_BUYBOXES, ("", _BuyboxState.UNKNOWN)])
    def test_state_without_new_price(self, buybox: str, state: _BuyboxState):
        """新品の価格が表示されない状態では、ページ内に価格表示があっても価格を読まない"""
        reading = _read_buybox(_page_from_html(_buybox_html(buybox)))

        assert reading == _BuyboxReading(state, None)


class TestFetchPriceImpl:
    """_fetch_price_impl が購入ボックスの状態に応じて価格を設定することのテスト"""

    def _run(self, html: str) -> tuple[AmazonItem, unittest.mock.MagicMock]:
        item = AmazonItem.from_asin("B0CGR586KV")
        with unittest.mock.patch("my_lib.store.amazon.scrape._notify_price_fetch_failure") as notify:
            result = _fetch_price_impl(_page_from_html(html), my_lib.notify.slack.SlackEmptyConfig(), item)
        assert result is True
        return item, notify

    def test_new_price_is_used(self):
        """新品価格を設定する（中古価格や、購入ボックスの外の価格表示は使わない）"""
        item, notify = self._run(_QUALIFIED_HTML)

        assert item.price == 14000
        assert item.outlet_price is None
        notify.assert_not_called()

    @pytest.mark.parametrize(("buybox", "_state"), _NO_NEW_PRICE_BUYBOXES)
    def test_no_price_when_new_price_is_not_displayed(self, buybox: str, _state: _BuyboxState):
        """推奨出品なし・在庫切れ・中古のみのページでは、価格なしとし、失敗として通知しない.

        購入ボックスの外にある在庫表示（残り1点）や後継機種の価格（￥5,527）を取り込まない。
        """
        item, notify = self._run(_buybox_html(buybox))

        assert item.price == 0
        notify.assert_not_called()

    def test_unknown_buybox_is_notified(self):
        """購入ボックスの状態を判定できないページは、価格なしとし、失敗として通知する"""
        html = _buybox_html('<span class="a-size-medium a-color-price">￥118,259</span>')
        item, notify = self._run(html)

        assert item.price == 0
        notify.assert_called_once()

    def test_qualified_without_new_price_is_notified(self):
        """価格が表示される状態なのに新品価格を読めないページは、失敗として通知する"""
        item, notify = self._run(_buybox_html(_QUALIFIED_BUYBOX))

        assert item.price == 0
        notify.assert_called_once()

    def test_outlet_price_from_json(self):
        """販売元がAmazonアウトレットの場合、JSON価格データの中古価格をアウトレット価格とする"""
        html = _buybox_html(
            _QUALIFIED_BUYBOX + _OUTLET_SELLER_HTML,
            outside=_price_data(_PRICE_DATA_JSON),
        )
        item, _ = self._run(html)

        assert item.price == 14000
        assert item.outlet_price == 10900

    def test_outlet_price_falls_back_to_buybox_price(self):
        """JSON価格データに中古価格が無い場合、購入ボックスの価格をアウトレット価格とする"""
        html = _buybox_html(
            _QUALIFIED_BUYBOX + _OUTLET_SELLER_HTML,
            outside=_price_data(_PRICE_DATA_JSON_NEW_ONLY),
        )
        item, _ = self._run(html)

        assert item.price == 14000
        assert item.outlet_price == 14000

    def test_error_page_is_not_processed(self):
        """エラーページ（ご迷惑をおかけしています）は読み込み失敗として扱う"""
        item = AmazonItem.from_asin("B0CGR586KV")
        page = _page_from_html('<html><body><b class="h1">ご迷惑をおかけしています！</b></body></html>')

        with unittest.mock.patch("time.sleep"):
            result = _fetch_price_impl(page, my_lib.notify.slack.SlackEmptyConfig(), item)

        assert result is False
        assert item.price is None


class TestFetchPriceImplAvailability:
    """_fetch_price_impl が販売状況 (availability) を設定することのテスト"""

    def _run(self, html: str) -> AmazonItem:
        item = AmazonItem.from_asin("B0CGR586KV")
        with unittest.mock.patch("my_lib.store.amazon.scrape._notify_price_fetch_failure"):
            _fetch_price_impl(_page_from_html(html), my_lib.notify.slack.SlackEmptyConfig(), item)
        return item

    def test_price_displayed_is_in_stock(self):
        item = self._run(_QUALIFIED_HTML)

        assert item.price == 14000
        assert item.availability is Availability.IN_STOCK

    @pytest.mark.parametrize(
        "buybox",
        [
            '<div id="outOfStock"><span>現在在庫切れです。</span></div>',
            '<div id="outOfStock"><span>この商品は現在お取り扱いできません。</span></div>',
            '<div id="usedOnlyBuybox"><div id="usedBuySection">￥25,000</div></div>',
        ],
    )
    def test_out_of_stock(self, buybox: str):
        """在庫切れ・取り扱いなし・中古のみのページは、新品の販売なしと判定する"""
        item = self._run(_buybox_html(buybox))

        assert item.price == 0
        assert item.availability is Availability.OUT_OF_STOCK

    def test_no_featured_offer_is_undetermined(self):
        """推奨出品が無いページは、他の出品者が販売している可能性があるため判定しない"""
        item = self._run(_buybox_html('<div id="unqualifiedBuyBox">すべての出品を見る</div>'))

        assert item.price == 0
        assert item.availability is None

    @pytest.mark.parametrize("buybox", ["", _QUALIFIED_BUYBOX])
    def test_price_fetch_failure_is_undetermined(self, buybox: str):
        """購入ボックスの状態を判定できない・新品価格を読めないページは、販売状況を判定しない"""
        item = self._run(_buybox_html(buybox))

        assert item.price == 0
        assert item.availability is None

    def test_error_page_is_undetermined(self):
        item = AmazonItem.from_asin("B0CGR586KV")
        page = _page_from_html('<html><body><b class="h1">ご迷惑をおかけしています！</b></body></html>')

        with unittest.mock.patch("time.sleep"):
            assert _fetch_price_impl(page, my_lib.notify.slack.SlackEmptyConfig(), item) is False

        assert item.availability is None


class TestFetchPriceResetsAvailability:
    def test_failed_load_clears_previous_availability(self):
        """ページを開けなかったときは、前回の判定を残さない"""
        item = AmazonItem.from_asin("B0CGR586KV")
        item.availability = Availability.OUT_OF_STOCK
        page = unittest.mock.MagicMock()
        page.goto.side_effect = RuntimeError("navigation failed")

        result = fetch_price(page, item)

        assert result.availability is None


class TestAmazonItemAvailabilitySerialization:
    def test_round_trip(self):
        item = AmazonItem.from_asin("B0CGR586KV")
        item.availability = Availability.OUT_OF_STOCK

        data = item.to_dict()

        assert data["availability"] == "out_of_stock"
        assert AmazonItem.parse(data).availability is Availability.OUT_OF_STOCK

    def test_absent_when_undetermined(self):
        item = AmazonItem.from_asin("B0CGR586KV")
        assert "availability" not in item.to_dict()
        assert AmazonItem.parse(item.to_dict()).availability is None
