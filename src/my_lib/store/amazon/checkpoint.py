#!/usr/bin/env python3
"""
Amazon の checkpoint（bot 確認）ページを通過します。

Amazon は bot と疑ったセッションに対し、/checkpoint/continue で
「チェックボックスにチェックして次に進んでください」「☐ 私は人間です」
「ショッピングを続ける」だけのページを返すことがある（画像 CAPTCHA なし）。
このページは通常のヘッダー・フッターを含むため、フッター待機だけでは
検出できない。チェックボックスを入れると送信ボタンが有効になり、
/checkpoint/validate へ POST すると元のページへ戻る。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import my_lib.browser
from my_lib.browser import Xpath

if TYPE_CHECKING:
    from my_lib.browser import Page

_FORM_XPATH = '//form[@id="checkpointForm"]'
_CHECKBOX_XPATH = '//form[@id="checkpointForm"]//input[@id="continueCheck"]'
_SUBMIT_XPATH = '//form[@id="checkpointForm"]//button[@type="submit"]'

# 送信後にページ遷移してフォームが消えるまでの待ち時間(秒)
_SUBMIT_TIMEOUT_SEC = 30


def is_checkpoint_page(page: Page) -> bool:
    """現在のページが checkpoint ページかどうか。"""
    return page.exists(Xpath(_FORM_XPATH), visible=False)


def pass_checkpoint(page: Page) -> bool:
    """checkpoint ページなら「私は人間です」にチェックして送信する。

    Returns:
        送信してフォームが消えた(通過した)場合は True。
        checkpoint ページでない、または送信してもフォームが残った場合は False。

    """
    checkbox = page.find(Xpath(_CHECKBOX_XPATH))
    if checkbox is None:
        return False

    logging.warning("checkpoint ページを検出、「私は人間です」にチェックして送信します: %s", page.url)

    try:
        checkbox.click()
        page.wait_clickable(Xpath(_SUBMIT_XPATH)).click()
        page.wait_absent(Xpath(_FORM_XPATH), timeout=_SUBMIT_TIMEOUT_SEC)
    except my_lib.browser.BrowserError:
        logging.warning("checkpoint ページを通過できませんでした: %s", page.url, exc_info=True)
        return False

    logging.info("checkpoint ページを通過しました: %s", page.url)
    return True
