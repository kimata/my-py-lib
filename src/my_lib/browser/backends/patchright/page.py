"""Patchright バックエンドの Page 実装。

Page は Browser の ``page()`` / ``tab()`` スコープ内でのみ存在し、スコープ終了時に
``close()`` でタブごと閉じられる。タブに紐づくリソース（CDP セッション・Frame・
Dispatcher・Route・ElementHandle）は Playwright がタブ単位で解放する。

閉じる前の about:blank 退避について:
    サイトのページを表示したままタブを閉じると、unload を契機にサイトの service worker 等が
    「閉じかけのタブ」へ attach されることがある（メルカリの GTM service worker、Amazon）。
    Playwright の node ドライバは iframe / worker 以外のターゲットを
    ``session.detach().catch(() => {})`` で切り離すが、親セッションが既に閉じていると失敗し、
    子セッションを破棄しないまま接続のセッション表に残す。この子セッションが閉じたタブの
    セッションを参照し続け、Patchright の RouteImpl がリクエストごとに登録して解除しない
    ``Fetch.requestPaused`` リスナー経由で Page・Frame・Request・レスポンス本文が丸ごと
    解放されなくなる（lens-fleama でドライバのヒープが 1 タブあたり 1〜2MB 増え、2〜3 日で
    ``JavaScript heap out of memory`` により停止した実障害）。
    そのため閉じる前に about:blank へ遷移し、unload 起因の attach をセッションが生きている
    うちに済ませる。
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from my_lib.browser.backends.patchright.element import PatchrightElement, _to_selector, wrap_handle
from my_lib.browser.backends.patchright.frame import PatchrightFrame
from my_lib.browser.backends.patchright.handle_registry import registry_for
from my_lib.browser.exceptions import NavigationError, WaitTimeoutError
from my_lib.browser.locator import Locator
from my_lib.browser.types import ScreenshotSpec

if TYPE_CHECKING:
    from patchright.sync_api import CDPSession as PwCDPSession
    from patchright.sync_api import Page as PwPage

# 1 タブでこの回数を超えてナビゲーションしたら警告する。
# タブの寿命は「1 つの作業」に限定する設計なので、超過はスコープが広すぎる兆候。
NAVIGATION_WARN_THRESHOLD = 200

_BLANK_URL = "about:blank"
# about:blank への退避のタイムアウト（ミリ秒）。退避は解放のための補助なので短く切る。
_PARK_TIMEOUT_MS = 5000
# 退避後、unload 起因のターゲット attach / detach が落ち着くのを待つ時間（秒）。
# 実測では 0 秒だと Amazon で取りこぼしが残り、0.5 秒で解消した。
PARK_SETTLE_SEC = 0.5


class PatchrightPage:
    """Playwright Page をラップした Page 実装。"""

    def __init__(self, pw_page: PwPage, *, ua_session: PwCDPSession | None = None) -> None:
        self._page = pw_page
        # NOTE: 台帳は生の Page に紐づく（Frame スコープ等でラッパーが複数生成されるため）。
        self._registry = registry_for(pw_page)
        # NOTE: UA 上書きはこの CDP セッションが生きている間だけ有効なので、タブと共に閉じる。
        self._ua_session = ua_session
        self._navigation_count = 0

    @property
    def raw(self) -> PwPage:
        """内部の Playwright Page（テスト・診断用）。"""
        return self._page

    def close(self) -> None:
        """タブを閉じ、タブに紐づくリソースを解放する（Browser のスコープ終了時に呼ばれる）。"""
        with contextlib.suppress(Exception):
            self._registry.dispose_all()
        self._park()
        if self._ua_session is not None:
            with contextlib.suppress(Exception):
                self._ua_session.detach()
            self._ua_session = None
        with contextlib.suppress(Exception):
            self._page.close()

    def _park(self) -> None:
        """閉じる前に about:blank へ退避する（理由はモジュール冒頭の説明を参照）。"""
        try:
            if self._page.url == _BLANK_URL:
                # 何も開いていないタブには unload で動くものが無い。
                return
            self._page.goto(_BLANK_URL, wait_until="domcontentloaded", timeout=_PARK_TIMEOUT_MS)
        except Exception:
            # NOTE: タブのクラッシュ等で退避できなくても、閉じる処理は続ける。
            logging.debug("Failed to park page on about:blank before closing")
            return
        time.sleep(PARK_SETTLE_SEC)

    def goto(self, url: str) -> None:
        # ナビゲーション後のハンドルは使えないので、実行コンテキストが生きている間に全て解放する。
        self._registry.dispose_all()
        self._navigation_count += 1
        if self._navigation_count == NAVIGATION_WARN_THRESHOLD:
            logging.warning(
                "同じタブで %d 回ナビゲーションしています。page() のスコープが広すぎる可能性があります: %s",
                self._navigation_count,
                url,
            )
        try:
            self._page.goto(url, wait_until="domcontentloaded")
        except Exception as e:
            raise NavigationError(str(e)) from e

    @property
    def url(self) -> str:
        return self._page.url

    @property
    def title(self) -> str:
        return self._page.title()

    @property
    def content(self) -> str:
        return self._page.content()

    def find(self, locator: Locator) -> PatchrightElement | None:
        # NOTE: find / find_all は ElementHandle で返す（理由は element.py 冒頭の NOTE 参照）。
        self._registry.flush()
        found = self._page.query_selector(_to_selector(locator, relative=False))
        return wrap_handle(found, self._registry) if found is not None else None

    def find_all(self, locator: Locator) -> list[PatchrightElement]:
        self._registry.flush()
        handles = self._page.query_selector_all(_to_selector(locator, relative=False))
        return [wrap_handle(h, self._registry) for h in handles]

    def exists(self, locator: Locator, *, visible: bool = True) -> bool:
        loc = self._page.locator(_to_selector(locator, relative=False))
        if loc.count() == 0:
            return False
        return loc.first.is_visible() if visible else True

    def wait_present(self, locator: Locator, *, timeout: float = 30.0) -> PatchrightElement:
        # NOTE: state="attached" は DOM 存在のみを待つ（可視不問）。
        #       Selenium の presence_of_element_located 相当。
        loc = self._page.locator(_to_selector(locator, relative=False)).first
        try:
            loc.wait_for(state="attached", timeout=timeout * 1000)
        except Exception as e:
            raise WaitTimeoutError(str(e)) from e
        return PatchrightElement(loc)

    def wait_visible(self, locator: Locator, *, timeout: float = 30.0) -> PatchrightElement:
        # NOTE: 複数マッチ時は「いずれかが可視になる」を待つ（Selenium の
        # visibility_of_any_elements_located 相当）。.first 固定だと DOM 先頭の
        # 不可視要素（例: Amazon の hidden な rhf-footer）にロックされ、
        # 後方に可視の要素があってもタイムアウトする。
        loc = self._page.locator(_to_selector(locator, relative=False)).filter(visible=True).first
        try:
            loc.wait_for(state="visible", timeout=timeout * 1000)
        except Exception as e:
            raise WaitTimeoutError(str(e)) from e
        return PatchrightElement(loc)

    def wait_clickable(self, locator: Locator, *, timeout: float = 30.0) -> PatchrightElement:
        # Playwright はクリック時に自動でアクショナビリティを待つため、可視待ちで代替する。
        return self.wait_visible(locator, timeout=timeout)

    def wait_absent(self, locator: Locator, *, timeout: float = 30.0) -> None:
        loc = self._page.locator(_to_selector(locator, relative=False)).first
        try:
            loc.wait_for(state="hidden", timeout=timeout * 1000)
        except Exception as e:
            raise WaitTimeoutError(str(e)) from e

    def wait_text(self, locator: Locator, text: str, *, timeout: float = 30.0) -> None:
        try:
            self._page.locator(_to_selector(locator, relative=False)).first.filter(has_text=text).wait_for(
                state="visible", timeout=timeout * 1000
            )
        except Exception as e:
            raise WaitTimeoutError(str(e)) from e

    def wait_until(self, predicate_js: str, *, timeout: float = 30.0) -> None:
        try:
            self._page.wait_for_function(predicate_js, timeout=timeout * 1000)
        except Exception as e:
            raise WaitTimeoutError(str(e)) from e

    def evaluate(self, script: str, *args: object, main_world: bool = False) -> Any:
        # NOTE: Patchright は既定で、ページ自身のスクリプトから隔離された世界で実行する。
        return self._page.evaluate(script, list(args) if args else None, isolated_context=not main_world)

    def screenshot(self, spec: ScreenshotSpec | None = None) -> bytes:
        full = bool(spec and spec.full_page)
        return self._page.screenshot(full_page=full)

    @contextlib.contextmanager
    def frame(self, locator: Locator) -> Iterator[PatchrightFrame]:
        frame_locator = self._page.frame_locator(_to_selector(locator, relative=False))
        yield PatchrightFrame(self._page, frame_locator, self._registry)
        # NOTE: FrameLocator はステートレスなので明示的な戻り処理は不要。

    def refresh(self) -> None:
        self._registry.dispose_all()
        self._page.reload()

    def set_viewport(self, width: int, height: int) -> None:
        self._page.set_viewport_size({"width": width, "height": height})
