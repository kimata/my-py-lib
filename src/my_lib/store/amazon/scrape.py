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
import re
import time
import traceback
from typing import TYPE_CHECKING

import PIL.Image

import my_lib.browser
import my_lib.browser.helpers
import my_lib.notify.slack
from my_lib.browser import Page, Xpath
from my_lib.store.amazon.models import AmazonItem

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

# 購入ボックスの XPath
# a-color-price は購入ボックスの外（カラー選択の在庫表示、「この商品には新しいモデルが
# あります」欄の後継機種の価格など）にも使われるため、価格の探索は購入ボックス内に限定する
_BUYBOX_XPATH = '//div[@id="buybox"]'

# 推奨出品（カートボックスを獲得した出品）が無い場合の購入ボックスの XPath
# この場合、購入ボックスには「すべての出品を見る」ボタンだけが表示され、価格は表示されない
_UNQUALIFIED_BUYBOX_XPATH = '//div[@id="unqualifiedBuyBox"]'

# 購入ボックスの状態ごとの XPath（_read_buybox で使用）
_QUALIFIED_BUYBOX_XPATH = '//div[@id="qualifiedBuybox" or @id="desktop_qualifiedBuyBox"]'
_OUT_OF_STOCK_BUYBOX_XPATH = '//div[@id="outOfStock"]'

# 価格表記に含まれる通貨記号・単位
_PRICE_MARKER_PATTERN = re.compile(r"[¥￥円]")


def _looks_like_price(text: str) -> bool:
    """テキストが価格表記（通貨記号・単位を含む）かどうかを判定する.

    a-color-price は価格だけでなく「残り1点 ご注文はお早めに」のような在庫表示にも
    使われるため、通貨記号のないテキストを価格として解釈しないようにする。
    """
    return _PRICE_MARKER_PATTERN.search(text) is not None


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


def _compare_with_buybox_reading(page: Page, item: AmazonItem) -> None:
    """従来方式で取得した価格を、購入ボックスの状態から読み取った価格と突き合わせる.

    NOTE: 状態判定方式（_read_buybox）へ切り替える前の並走確認用。item は変更せず、
    食い違いをログに出すだけ。
    """
    try:
        reading = _read_buybox(page)
    except my_lib.browser.BrowserError:
        logging.debug("Failed to read buybox: %s", item.url)
        return

    legacy_price = item.price or 0
    buybox_price = reading.new_price or 0
    if reading.state is _BuyboxState.UNKNOWN or legacy_price != buybox_price:
        logging.warning(
            "Buybox reading mismatch: legacy=%d, buybox=%d (state=%s): %s",
            legacy_price,
            buybox_price,
            reading.state.value,
            item.url,
        )


def _fetch_price_impl(
    page: Page,
    slack_config: my_lib.notify.slack.HasErrorConfig | my_lib.notify.slack.SlackEmptyConfig,
    item: AmazonItem,
) -> bool:
    """価格情報を取得して item を更新する.

    Returns:
        True: 正常に処理完了（価格取得成功または在庫切れ）
        False: ページ読み込み失敗
    """
    PRICE_ELEM_LIST: list[dict[str, str]] = [
        {
            "xpath": '//span[contains(@class, "apexPriceToPay")]/span[@aria-hidden]',
            "type": "html",
        },
        {
            "xpath": '//span[contains(@class, "priceToPay")]/span[@aria-hidden]',
            "type": "text",
        },
        {
            "xpath": '//span[contains(@class, "priceBlockBuyingPriceString")]',
            "type": "text",
        },
    ]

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

    # 中古品セクションが存在する場合、新品価格は取得対象外
    if len(page.find_all(Xpath(_USED_BUY_SECTION_XPATH))) > 0:
        logging.info("Used item detected (usedBuySection), skipping price: %s", item.url)
        item.price = 0
        return True

    price_text = ""
    for price_elem in PRICE_ELEM_LIST:
        elements = page.find_all(Xpath(price_elem["xpath"]))
        if len(elements) == 0:
            continue

        logging.debug('xpath: "%s', price_elem["xpath"])

        if price_elem["type"] == "html":
            inner_html = _inner_html(elements[0])
            if inner_html is not None:
                price_text = inner_html.strip()
        else:
            price_text = elements[0].text
        break

    if price_text == "":
        color_price_elems = page.find_all(Xpath(f'{_BUYBOX_XPATH}//span[contains(@class, "a-color-price")]'))
        no_item_elems = page.find_all(
            Xpath(
                '//div[contains(@class, "a-box-inner") and contains(@class, "a-padding-medium")]'
                '/span[contains(text(), "ありません")]'
            )
        )
        if len(color_price_elems) != 0:
            price_text = color_price_elems[0].text
            if price_text in {"現在在庫切れです。", "この商品は現在お取り扱いできません。"}:
                logging.warning("Price is NOT displayed: %s", item.url)
                item.price = 0
                return True
            if not _looks_like_price(price_text):
                # 在庫表示（「残り1点 ご注文はお早めに」等）で、価格は表示されていない
                logging.info('Price is NOT displayed (text="%s"): %s', price_text, item.url)
                item.price = 0
                return True
        elif len(no_item_elems) != 0:
            item.price = 0
            return True
        elif len(page.find_all(Xpath(_UNQUALIFIED_BUYBOX_XPATH))) != 0:
            logging.info("Price is NOT displayed (no featured offer): %s", item.url)
            item.price = 0
            return True
        else:
            logging.warning("Unable to fetch price: %s", item.url)

            my_lib.notify.slack.error_with_image(
                slack_config,
                "価格取得に失敗",
                f"{item.url}\nprice_text='{price_text}'",
                my_lib.notify.slack.AttachImage(
                    data=PIL.Image.open(io.BytesIO(page.screenshot())),
                    text="スクリーンショット",
                ),
            )
            item.price = 0
            return True

    try:
        m = re.match(r".*?(\d{1,3}(?:,\d{3})*)", re.sub(r"[^0-9][0-9]+個", "", price_text))
        if m is None:
            raise ValueError(f"Failed to parse price: {price_text}")
        item.price = int(m.group(1).replace(",", ""))

        # buybox が Amazonアウトレットの場合、outlet_price を取得
        # NOTE: buybox が新品の場合、「その他の出品者」にあるアウトレット価格は取得されない
        if len(page.find_all(Xpath(_AMAZON_OUTLET_SELLER_XPATH))) > 0:
            # JSONデータから USED 価格を取得（新品とアウトレットが混在する場合に対応）
            outlet_price = _extract_outlet_price_from_json(page)
            if outlet_price is not None:
                item.outlet_price = outlet_price
                logging.debug("Amazon Outlet price from JSON: %d", item.outlet_price)
            else:
                # JSONデータがない場合はbuybox価格を使用
                item.outlet_price = item.price
                logging.debug("Amazon Outlet price from buybox: %d", item.outlet_price)
    except Exception:
        logging.warning('Unable to parse "%s": %s.', price_text, item.url)

        my_lib.notify.slack.error_with_image(
            slack_config,
            "価格取得に失敗",
            f"{item.url}\n{traceback.format_exc()}",
            my_lib.notify.slack.AttachImage(
                data=PIL.Image.open(io.BytesIO(page.screenshot())),
                text="スクリーンショット",
            ),
        )
        item.price = 0
        return True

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
    try:
        page.goto(item.url)
        _wait_for_product_page(page)

        if _fetch_price_impl(page, slack_config, item):
            _compare_with_buybox_reading(page, item)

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
