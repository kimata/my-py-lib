#!/usr/bin/env python3
"""
レイアウトが変わりうる Web ページを解析するための枠組みです。

スクレイピングの対象ページは、予告なくレイアウトが変わったり、切り替えの途中で新旧の
レイアウトが混ざって配信されたりします。この枠組みでは、レイアウトごとの解析処理を
Layout として書いて LayoutParser に登録しておき、ページの内容に合うものを選んで解析します。

- 新しいレイアウトが現れたら、Layout のサブクラスを 1 つ書いて登録に加える
  (以前のレイアウトはそのまま残せるので、混在して配信されている間も両方を解析できる)
- 解析結果は validate で検査し、要素は見つかるが中身がおかしい場合も失敗として扱う
- どのレイアウトでも解析できなかった場合は、レイアウトごとの失敗理由とページの概要を載せた
  UnknownLayoutError を送出する (dump_dir を指定すると、そのページを保存する)
- 保存されたページから reduce で解析に使う部分だけを残すと、テスト用の見本になる

使い方:

    class HourlyLayout(my_lib.page_layout.Layout[Forecast]):
        name = "hourly"

        def detect(self, content):
            return len(content.xpath('//table[@class="hour"]')) != 0

        def parse(self, content):
            table = my_lib.page_layout.select_one(content, '//table[@class="hour"]', "hourly table")
            ...

    FORECAST = my_lib.page_layout.LayoutParser("forecast", [HourlyLayout(), DailyLayout()], validate)

    parsed = FORECAST.parse(content, dump_dir)
    parsed.value   # 解析結果
    parsed.layout  # 解析に使ったレイアウトの名前
"""

from __future__ import annotations

import abc
import copy
import logging
import pathlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

import lxml.html

import my_lib.time

T = TypeVar("T")

# NOTE: dump_dir に残しておくページの数 (ページの種類ごと)
DUMP_KEEP_COUNT: int = 20

# NOTE: ページの概要に載せる要素の数
_SUMMARY_ITEM_COUNT: int = 8

# NOTE: reduce で残す属性
_REDUCE_KEEP_ATTRS: frozenset[str] = frozenset({"class", "id", "rowspan", "colspan", "scope", "src", "alt"})


class LayoutError(Exception):
    """ページのレイアウトに起因するエラーの基底クラス"""


class LayoutParseError(LayoutError, ValueError):
    """ページの内容が、レイアウトの想定と合わない"""


# NOTE: レイアウトの解析中に送出された場合に「ページの内容が想定と合わない」として扱う例外。
# LayoutParseError (ValueError の派生) のほか、要素の取り出しや数値への変換で送出されるものを含める。
_MISMATCH_ERRORS = (LookupError, ValueError, AttributeError, TypeError)


@dataclass(frozen=True)
class Attempt:
    """レイアウトを 1 つ試して失敗した結果"""

    layout: str
    detected: bool
    error: str


class UnknownLayoutError(LayoutError):
    """登録されているどのレイアウトでも解析できなかった"""

    def __init__(
        self,
        page: str,
        attempts: Sequence[Attempt],
        summary: str,
        dump_path: pathlib.Path | None = None,
    ) -> None:
        self.page = page
        self.attempts = tuple(attempts)
        self.summary = summary
        self.dump_path = dump_path

        lines = [f"Failed to parse '{page}' page with any known layout"]
        lines += [
            f"  - {attempt.layout} ({'detected' if attempt.detected else 'not detected'}): {attempt.error}"
            for attempt in self.attempts
        ]
        lines.append(f"  page: {summary}")
        if dump_path is not None:
            lines.append(f"  dumped to: {dump_path}")

        super().__init__("\n".join(lines))


class Layout(abc.ABC, Generic[T]):
    """1 つのレイアウトに対する解析処理"""

    # NOTE: レイアウトの名前 (ログとエラーメッセージに使う)
    name: str

    @abc.abstractmethod
    def detect(self, content: lxml.html.HtmlElement) -> bool:
        """ページがこのレイアウトかどうかを、目印になる要素の有無で判定する"""

    @abc.abstractmethod
    def parse(self, content: lxml.html.HtmlElement) -> T:
        """ページを解析する

        内容が想定と合わない場合は LayoutParseError を送出する。
        (要素の取り出しに select / select_one を使うと、見つからない要素がエラーに載る)
        """


@dataclass(frozen=True)
class Parsed(Generic[T]):
    """解析結果と、解析に使ったレイアウトの名前"""

    value: T
    layout: str


class LayoutParser(Generic[T]):
    """登録されたレイアウトの中から、ページに合うものを選んで解析する"""

    def __init__(
        self,
        page: str,
        layouts: Sequence[Layout[T]],
        validate: Callable[[T], None] | None = None,
    ) -> None:
        """
        Args:
            page: ページの種類を表す名前 (ログ、エラーメッセージ、保存するファイルの名前に使う)
            layouts: 解析に使うレイアウト (目印が見つかったものの中では、先に書いたものを優先する)
            validate: 解析結果を検査する関数。結果がおかしい場合は LayoutParseError を送出する
        """
        names = [layout.name for layout in layouts]
        if len(set(names)) != len(names):
            raise ValueError(f"Duplicate layout name: {names}")

        self.page = page
        self.layouts = tuple(layouts)
        self._validate = validate

    def parse(self, content: lxml.html.HtmlElement, dump_dir: pathlib.Path | None = None) -> Parsed[T]:
        """ページを解析する

        Args:
            content: 解析するページ
            dump_dir: どのレイアウトでも解析できなかったページを保存するディレクトリ

        Raises:
            UnknownLayoutError: どのレイアウトでも解析できなかった
        """
        detected = {layout.name: layout.detect(content) for layout in self.layouts}

        # NOTE: 目印が見つかったレイアウトから試す。見つからなかったものも、目印だけが変わった
        # 場合に備えて、また失敗の理由をエラーに載せるために、最後に試す。
        attempts: list[Attempt] = []
        for layout in sorted(self.layouts, key=lambda layout: not detected[layout.name]):
            try:
                value = layout.parse(content)
                if self._validate is not None:
                    self._validate(value)
            except _MISMATCH_ERRORS as e:
                error = str(e) if isinstance(e, LayoutParseError) else f"{type(e).__name__}: {e}"
                attempts.append(Attempt(layout=layout.name, detected=detected[layout.name], error=error))
                continue

            for attempt in attempts:
                if attempt.detected:
                    # NOTE: 目印はあるのに解析できないのは、そのレイアウトが少し変わった兆候
                    logging.warning(
                        "Layout '%s' was detected on '%s' page but failed (%s); parsed with '%s' instead",
                        attempt.layout,
                        self.page,
                        attempt.error,
                        layout.name,
                    )
            logging.debug("Parsed '%s' page with layout '%s'", self.page, layout.name)

            return Parsed(value=value, layout=layout.name)

        raise UnknownLayoutError(
            self.page,
            attempts,
            summarize(content),
            dump(content, dump_dir, self.page) if dump_dir is not None else None,
        )


def select(content: lxml.html.HtmlElement, xpath: str, what: str, count: int | None = None) -> list[Any]:
    """xpath に合うものを全て返す

    1 つも見つからない場合と、個数が count と違う場合は LayoutParseError を送出する。

    Args:
        content: 探す範囲の要素
        xpath: 探す対象の XPath
        what: 探しているものの名前 (エラーメッセージに使う)
        count: 想定している個数 (None の場合は 1 つ以上)
    """
    found: Any = content.xpath(xpath)

    if not isinstance(found, list) or len(found) == 0:
        raise LayoutParseError(f"{what} not found (xpath: {xpath})")
    if count is not None and len(found) != count:
        raise LayoutParseError(f"{what}: expected {count}, found {len(found)} (xpath: {xpath})")

    return found


def select_one(content: lxml.html.HtmlElement, xpath: str, what: str) -> Any:
    """xpath に合う最初のものを返す (見つからない場合は LayoutParseError)"""
    return select(content, xpath, what)[0]


def text(element: lxml.html.HtmlElement) -> str:
    """要素のテキストを、前後の空白を除き、連続する空白を 1 つにまとめて返す"""
    return " ".join(element.text_content().split())


def number(value: str, what: str) -> float:
    """単位などが付いた文字列 (例: "3℃", "0.5mm") から数値を取り出す

    数値が含まれない場合は LayoutParseError を送出する。
    """
    match = re.search(r"[-+]?\d+(?:\.\d+)?", value)
    if match is None:
        raise LayoutParseError(f"{what}: no number in {value!r}")

    return float(match.group(0))


def summarize(content: lxml.html.HtmlElement) -> str:
    """ページの概要 (題名、表の class、見出し) を、エラーメッセージ用の文字列にする"""
    title = content.findtext(".//title")
    tables = list(dict.fromkeys(table.get("class") or "-" for table in content.iter("table")))
    headings = [text(heading) for heading in content.xpath("//h1|//h2|//h3")]

    return (
        f"title={title.strip() if title is not None else None!r}, "
        f"tables={tables[:_SUMMARY_ITEM_COUNT]}, "
        f"headings={headings[:_SUMMARY_ITEM_COUNT]}"
    )


def dump(content: lxml.html.HtmlElement, dump_dir: pathlib.Path, page: str) -> pathlib.Path | None:
    """ページを dump_dir に保存する (新しいレイアウトの解析処理を書くための資料にする)

    同じ page のファイルは新しい順に DUMP_KEEP_COUNT 個だけ残す。
    保存に失敗した場合は、警告を記録して None を返す。
    """
    path = dump_dir / f"{page}_{my_lib.time.now().strftime('%Y%m%d_%H%M%S_%f')}.html"

    try:
        dump_dir.mkdir(parents=True, exist_ok=True)
        path.write_bytes(lxml.html.tostring(content, encoding="utf-8"))

        for old_path in sorted(dump_dir.glob(f"{page}_*.html"), reverse=True)[DUMP_KEEP_COUNT:]:
            old_path.unlink()
    except OSError:
        logging.warning("Failed to dump '%s' page to %s", page, dump_dir, exc_info=True)
        return None

    return path


def reduce(content: lxml.html.HtmlElement, keep_xpaths: Sequence[str]) -> lxml.html.HtmlElement:
    """ページから、指定した要素とその祖先・子孫だけを残した複製を返す

    テスト用の見本を作るために、解析に関係しない部分 (広告、スクリプト、記事など) を落とす。
    属性は構造を表すもの (class、id など) だけを残し、コメントは全て落とす。

    Args:
        content: 元のページ
        keep_xpaths: 残す要素の XPath (見つからないものがあれば LayoutParseError)
    """
    reduced = copy.deepcopy(content)

    keep: set[Any] = set()
    for xpath in keep_xpaths:
        for element in select(reduced, xpath, "element to keep"):
            keep.add(element)
            keep.update(element.iterancestors())
            keep.update(element.iterdescendants())

    for element in list(reduced.iter()):
        # NOTE: tag が文字列ではないものは、コメントや処理命令
        if element.getparent() is not None and (element not in keep or not isinstance(element.tag, str)):
            element.drop_tree()

    for element in reduced.iter():
        for name in set(element.attrib) - _REDUCE_KEEP_ATTRS:
            del element.attrib[name]

    return reduced
