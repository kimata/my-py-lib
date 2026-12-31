#!/usr/bin/env python3
"""
スクレイピングで Amazon の価格情報を取得するライブラリです。

Usage:
  scrape.py [-c CONFIG] [-t ASIN] [-s DATA_PATH] [-D]

Options:
  -c CONFIG         : CONFIG を設定ファイルとして読み込んで実行します。
                      [default: tests/fixtures/config.example.yaml]
  -t ASIN           : 価格情報を取得する ASIN。[default: B01MUZOWBH]
  -s DATA_PATH      : ブラウザのデータを格納するディレクトリ。[default: data]
  -D                : デバッグモードで動作します。
"""

from __future__ import annotations

import dataclasses
import enum
import io
import json
import logging
import pathlib
import random
import time
from typing import TYPE_CHECKING

import PIL.Image

import my_lib.browser
import my_lib.browser.helpers
import my_lib.notify.slack
from my_lib.browser import Page, Xpath
from my_lib.store.amazon.models import AmazonItem, Availability

if TYPE_CHECKING:
    from typing import Any

    from my_lib.browser import Element

# デフォルトのSlack設定（空設定）
_DEFAULT_SLACK_CONFIG: my_lib.notify.slack.SlackEmptyConfig = my_lib.notify.slack.SlackEmptyConfig()

# Amazonアウトレット判定用のXPath
# node=2761990051 は Amazonアウトレット専用ページへのリンク
_AMAZON_OUTLET_SELLER_XPATH = '//div[@id="merchant-info"]//a[contains(@href, "node=2761990051")]'

# 価格データJSON用のXPath
_PRICE_DATA_XPATH = '//div[contains(@class, "twister-plus-buying-options-price-data")]'

# 中古品セクションのXPath
# このセクションが存在する場合、buybox は中古品を表示しているため新品価格の取得対象外とする
_USED_BUY_SECTION_XPATH = '//div[@id="usedBuySection"]'

# 推奨出品（カートボックスを獲得した出品）が無い場合の購入ボックスの XPath
# この場合、購入ボックスには「すべての出品を見る」ボタンだけが表示され、価格は表示されない
_UNQUALIFIED_BUYBOX_XPATH = '//div[@id="unqualifiedBuyBox"]'

# 購入ボックスの状態ごとの XPath（_read_buybox で使用）
_QUALIFIED_BUYBOX_XPATH = '//div[@id="qualifiedBuybox" or @id="desktop_qualifiedBuyBox"]'
_OUT_OF_STOCK_BUYBOX_XPATH = '//div[@id="outOfStock"]'


def _click_if_present(page: Page, xpath: str) -> bool:
    """指定 XPath の要素が存在すればクリックする（存在しなければ何もしない）。"""
    element = page.find(Xpath(xpath))
    if element is None:
        return False
    try:
        element.click()
    except my_lib.browser.BrowserError:
        return False
    return True


def _inner_html(element: Element) -> str | None:
    """要素の innerHTML を取得する（属性ではなく DOM プロパティ）。"""
    result = element.evaluate("el => el.innerHTML")
    return str(result) if result is not None else None


def _extract_price_from_json(page: Page, buying_option_type: str) -> int | None:
    """ページ内のJSON価格データから、指定した種別（NEW / USED）の価格を取得する.

    Returns:
        価格。取得できない場合は None
    """
    try:
        elems = page.find_all(Xpath(_PRICE_DATA_XPATH))
        if not elems:
            return None

        inner_html = _inner_html(elems[0])
        if not inner_html:
            return None

        data = json.loads(inner_html)
        for item in data.get("desktop_buybox_group_1", []):
            if item.get("buyingOptionType") == buying_option_type:
                return int(item["priceAmount"])
    except (json.JSONDecodeError, KeyError, ValueError):
        logging.debug("Failed to extract %s price from JSON", buying_option_type)
    return None


def _extract_outlet_price_from_json(page: Page) -> int | None:
    """ページ内のJSON価格データからアウトレット価格（USED）を取得する.

    Returns:
        アウトレット価格。取得できない場合は None
    """
    return _extract_price_from_json(page, "USED")


class _BuyboxState(enum.StrEnum):
    """購入ボックスの状態."""

    QUALIFIED = "qualified"  # 推奨出品があり、価格が表示されている
    USED_ONLY = "used_only"  # 中古品だけが表示されている
    UNQUALIFIED = "unqualified"  # 推奨出品が無く、「すべての出品を見る」だけが表示されている
    OUT_OF_STOCK = "out_of_stock"  # 在庫切れ・取り扱いなし
    UNKNOWN = "unknown"  # 上記のどれにも当てはまらない


@dataclasses.dataclass(frozen=True)
class _BuyboxReading:
    """購入ボックスの状態と、そこから読み取った新品価格."""

    state: _BuyboxState
    new_price: int | None  # 新品価格。新品の価格が表示されていない場合は None


def _read_buybox(page: Page) -> _BuyboxReading:
    """購入ボックスの状態を判定し、その状態に対応する構造化データから新品価格を読み取る.

    価格らしい見た目の要素をページから探すのではなく、まず購入ボックスの状態を確定し、
    価格が表示される状態のときだけ、購入ボックス用のJSON価格データを読む。

    a-color-price などの見た目のクラスは、購入ボックスの外（カラー選択の在庫表示、
    「この商品には新しいモデルがあります」欄の後継機種の価格など）にも使われるため、
    価格の手がかりにはしない。
    """
    if page.find_all(Xpath(_USED_BUY_SECTION_XPATH)):
        return _BuyboxReading(_BuyboxState.USED_ONLY, None)
    if page.find_all(Xpath(_OUT_OF_STOCK_BUYBOX_XPATH)):
        return _BuyboxReading(_BuyboxState.OUT_OF_STOCK, None)
    if page.find_all(Xpath(_UNQUALIFIED_BUYBOX_XPATH)):
        return _BuyboxReading(_BuyboxState.UNQUALIFIED, None)
    if page.find_all(Xpath(_QUALIFIED_BUYBOX_XPATH)):
        return _BuyboxReading(_BuyboxState.QUALIFIED, _extract_price_from_json(page, "NEW"))
    return _BuyboxReading(_BuyboxState.UNKNOWN, None)


def _notify_price_fetch_failure(
    page: Page,
    slack_config: my_lib.notify.slack.HasErrorConfig | my_lib.notify.slack.SlackEmptyConfig,
    item: AmazonItem,
    detail: str,
) -> None:
    """価格を取得できなかったことを、スクリーンショット付きで通知する."""
    my_lib.notify.slack.error_with_image(
        slack_config,
        "価格取得に失敗",
        f"{item.url}\n{detail}",
        my_lib.notify.slack.AttachImage(
            data=PIL.Image.open(io.BytesIO(page.screenshot())),
            text="スクリーンショット",
        ),
    )


def _fetch_price_impl(
    page: Page,
    slack_config: my_lib.notify.slack.HasErrorConfig | my_lib.notify.slack.SlackEmptyConfig,
    item: AmazonItem,
) -> bool:
    """価格情報を取得して item を更新する.

    購入ボックスの状態を判定し（_read_buybox）、新品の価格が表示される状態のときだけ価格を
    設定する。それ以外の状態では、ページ内に価格らしい表示があっても価格を探さない。

    販売状況 (item.availability) も購入ボックスの状態から決める。推奨出品が無い場合は、
    他の出品者が新品を販売している可能性があるため、判定しない (None) 。

    Returns:
        True: 正常に処理完了（価格取得成功または在庫切れ）
        False: ページ読み込み失敗
    """
    if len(page.find_all(Xpath('//b[@class="h1" and contains(text(), "ご迷惑")]'))) != 0:
        logging.warning("Failed to load page: %s", item.url)
        time.sleep(5)
        return False

    _click_if_present(page, '//span[@id="black-curtain-yes-button"]')
    _click_if_present(
        page,
        '//span[contains(@class, "a-button")]//button[normalize-space(text()) = "ショッピングを続ける"]',
    )

    title_elem = page.find(Xpath('//*[@id="productTitle"]'))
    if title_elem is not None:
        item.name = title_elem.text.strip()
    else:
        logging.warning("Failed to fetch product title: %s", item.url)

    try:
        breadcrumb_list = page.find_all(Xpath("//div[contains(@class, 'a-breadcrumb')]//li//a"))
        item.category = next(x.text for x in breadcrumb_list)
    except StopIteration:
        logging.debug("Failed to fetch category")

    reading = _read_buybox(page)
    match reading.state:
        case _BuyboxState.USED_ONLY:
            logging.info("Used item detected (usedBuySection), skipping price: %s", item.url)
            item.price = 0
            item.availability = Availability.OUT_OF_STOCK
        case _BuyboxState.OUT_OF_STOCK:
            logging.info("Price is NOT displayed (out of stock): %s", item.url)
            item.price = 0
            item.availability = Availability.OUT_OF_STOCK
        case _BuyboxState.UNQUALIFIED:
            logging.info("Price is NOT displayed (no featured offer): %s", item.url)
            item.price = 0
        case _BuyboxState.QUALIFIED if reading.new_price is not None:
            item.price = reading.new_price
            item.availability = Availability.IN_STOCK

            # buybox が Amazonアウトレットの場合、outlet_price を取得
            # NOTE: buybox が新品の場合、「その他の出品者」にあるアウトレット価格は取得されない
            if len(page.find_all(Xpath(_AMAZON_OUTLET_SELLER_XPATH))) > 0:
                # JSONデータから USED 価格を取得（新品とアウトレットが混在する場合に対応）
                outlet_price = _extract_outlet_price_from_json(page)
                if outlet_price is not None:
                    item.outlet_price = outlet_price
                    logging.debug("Amazon Outlet price from JSON: %d", item.outlet_price)
                else:
                    # JSONデータに USED 価格がない場合はbuybox価格を使用
                    item.outlet_price = item.price
                    logging.debug("Amazon Outlet price from buybox: %d", item.outlet_price)
        case _BuyboxState.QUALIFIED | _BuyboxState.UNKNOWN:
            # 購入ボックスの状態を判定できない、または価格が表示される状態なのに
            # JSON価格データから新品価格を読めない（ページ構成の変更の可能性がある）
            logging.warning("Unable to fetch price (buybox=%s): %s", reading.state.value, item.url)
            _notify_price_fetch_failure(page, slack_config, item, f"buybox={reading.state.value}")
            item.price = 0

    return True


_FOOTER_XPATH = '//div[contains(@class, "footer") or contains(@class, "Footer")]'
_BOT_DETECT_SUBMIT_XPATH = '//form[contains(@action, "/errors/validateCaptcha")]//button[@type="submit"]'
_503_ERROR_TITLE = "ご迷惑をおかけしています"
_503_CONTINUE_LINK_XPATH = '//a[contains(@href, "ref=cs_503_link")]'


def _wait_for_product_page(page: Page) -> None:
    """商品ページのフッターが表示されるまで待機（ボット検出ページのハンドリング付き）"""
    try:
        page.wait_visible(Xpath(_FOOTER_XPATH))
    except my_lib.browser.WaitTimeoutError:
        # パターン1: ボット検出ページ（「ショッピングを続ける」ボタン付きの validateCaptcha フォーム）
        if _click_if_present(page, _BOT_DETECT_SUBMIT_XPATH):
            logging.warning("CAPTCHA 検証ページを検出、「ショッピングを続ける」をクリック: %s", page.url)
            page.wait_visible(Xpath(_FOOTER_XPATH))
            return

        # パターン2: 503 エラーページ（「ご迷惑をおかけしています！」）
        if _503_ERROR_TITLE in page.title:
            logging.warning("503 エラーページを検出、「ショッピングを続ける」をクリック: %s", page.url)
            _click_if_present(page, _503_CONTINUE_LINK_XPATH)
            time.sleep(3)

        raise


def fetch_price(
    page: Page,
    item: AmazonItem,
    slack_config: my_lib.notify.slack.HasErrorConfig
    | my_lib.notify.slack.SlackEmptyConfig = _DEFAULT_SLACK_CONFIG,
    dump_path: pathlib.Path | None = None,
) -> AmazonItem:
    # 前回の判定を持ち越さない（取得に失敗したら「判定できず」のままにする）
    item.availability = None
    try:
        page.goto(item.url)
        _wait_for_product_page(page)

        _fetch_price_impl(page, slack_config, item)

        if dump_path is not None and (item.price is None or item.price == 0):
            my_lib.browser.helpers.dump_page(
                page,
                random.randint(0, 99),  # noqa: S311
                dump_path,
            )
    except Exception:
        logging.exception("Failed to fetch price")

    return item


if __name__ == "__main__":
    # TEST Code
    import docopt

    import my_lib.config
    import my_lib.logger
    import my_lib.pretty

    assert __doc__ is not None  # noqa: S101
    args = docopt.docopt(__doc__)

    config_file = args["-c"]
    data_path = args["-s"]
    asin = args["-t"]
    debug_mode = args["-D"]

    my_lib.logger.init("test", level=logging.DEBUG if debug_mode else logging.INFO)

    config: dict[str, Any] = my_lib.config.load(config_file)

    _profile = my_lib.browser.BrowserProfile(name="Test", data_dir=pathlib.Path(data_path))
    _manager = my_lib.browser.BrowserManager(_profile)
    slack_config_parsed = my_lib.notify.slack.SlackConfig.parse(config.get("slack", {}))
    slack_config: my_lib.notify.slack.HasErrorConfig | my_lib.notify.slack.SlackEmptyConfig = (
        slack_config_parsed
        if isinstance(
            slack_config_parsed,
            my_lib.notify.slack.SlackConfig
            | my_lib.notify.slack.SlackErrorInfoConfig
            | my_lib.notify.slack.SlackErrorOnlyConfig,
        )
        else my_lib.notify.slack.SlackEmptyConfig()
    )

    dump_path = (
        pathlib.Path(config["data"]["dump"]) if "data" in config and "dump" in config["data"] else None
    )

    try:
        with _manager.page() as _page:
            item = AmazonItem.from_asin(asin)
            logging.info(my_lib.pretty.format(fetch_price(_page, item, slack_config, dump_path).to_dict()))
    finally:
        _manager.quit()
