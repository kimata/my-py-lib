#!/usr/bin/env python3
"""
Web ページをスクレイピングして、天気に関する情報を取得します

Usage:
  weather.py [-c CONFIG] [-t TYPE] [-n COUNT] [-d DUMP_DIR] [-D]

Options:
  -c CONFIG         : CONFIG を設定ファイルとして読み込んで実行します。
                      [default: tests/fixtures/config.example.yaml]
  -t TYPE           : テストする機能を指定します。(all, yahoo, clothing, wbgt, sunset, tenki, warning)
                      [default: all]
  -n COUNT          : Yahoo天気の取得を繰り返す回数を指定します。
                      (レイアウトが混在して配信されていないかを確認できます) [default: 1]
  -d DUMP_DIR       : Yahoo天気のページを解析できなかった場合に、ページを保存するディレクトリを指定します。
  -D                : デバッグモードで動作します。
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import json
import logging
import pathlib
import re
import ssl
import tempfile
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import lxml.html

import my_lib.page_layout
import my_lib.time

TIMEOUT_SEC: int = 5

# NOTE: 1 日分の天気予報は、3 時間ごとの 8 枠 (0, 3, ..., 21 時) で持つ
SLOT_HOURS: tuple[int, ...] = tuple(range(0, 24, 3))


@dataclass(frozen=True)
class WeatherInfo:
    """天気情報"""

    text: str
    icon_url: str

    @classmethod
    def parse(cls, data: dict[str, Any]) -> WeatherInfo:
        return cls(text=str(data["text"]), icon_url=str(data["icon_url"]))


@dataclass(frozen=True)
class WindInfo:
    """風情報"""

    dir: str
    speed: int

    @classmethod
    def parse(cls, data: dict[str, Any]) -> WindInfo:
        return cls(dir=str(data["dir"]), speed=int(data["speed"]))


@dataclass(frozen=True)
class HourlyData:
    """時間ごとのデータ"""

    hour: int
    weather: WeatherInfo
    temp: float
    humi: float
    precip: float
    wind: WindInfo

    @classmethod
    def parse(cls, data: dict[str, Any]) -> HourlyData:
        return cls(
            hour=int(data["hour"]),
            weather=WeatherInfo.parse(data["weather"]),
            temp=float(data["temp"]),
            humi=float(data["humi"]),
            precip=float(data["precip"]),
            wind=WindInfo.parse(data["wind"]),
        )


@dataclass(frozen=True)
class DayData:
    """日ごとのデータ"""

    date: datetime.datetime
    # NOTE: SLOT_HOURS の各時刻に対応する 8 枠。取得できなかった枠は None。
    data: list[HourlyData | None] = field(default_factory=list)


@dataclass(frozen=True)
class WeatherResult:
    """天気取得結果"""

    today: DayData
    tomorrow: DayData


@dataclass(frozen=True)
class ClothingData:
    """服装指数データ"""

    date: datetime.datetime
    data: int


@dataclass(frozen=True)
class ClothingResult:
    """服装指数取得結果"""

    today: ClothingData
    tomorrow: ClothingData


@dataclass(frozen=True)
class WbgtDailyData:
    """WBGT 日別データ"""

    today: list[int | None] | None = None
    tomorrow: list[int | None] | None = None


@dataclass(frozen=True)
class WbgtResult:
    """WBGT 取得結果"""

    current: float | None = None
    daily: WbgtDailyData = field(default_factory=WbgtDailyData)


@dataclass(frozen=True)
class SunsetResult:
    """日没時刻取得結果"""

    today: str
    tomorrow: str


class WarningKind(enum.Enum):
    """警報・注意報の種類"""

    RAIN = "rain"  # 大雨
    LANDSLIDE = "landslide"  # 土砂災害
    STORM_SURGE = "storm_surge"  # 高潮
    WIND = "wind"  # 暴風・強風
    WIND_SNOW = "wind_snow"  # 暴風雪・風雪
    SNOW = "snow"  # 大雪
    WAVE = "wave"  # 波浪
    THUNDER = "thunder"  # 雷
    SNOW_MELTING = "snow_melting"  # 融雪
    FOG = "fog"  # 濃霧
    DRY = "dry"  # 乾燥
    AVALANCHE = "avalanche"  # なだれ
    COLD = "cold"  # 低温
    FROST = "frost"  # 霜
    ICE_ACCRETION = "ice_accretion"  # 着氷
    SNOW_ACCRETION = "snow_accretion"  # 着雪


class WarningLevel(enum.IntEnum):
    """警報・注意報の段階 (値は、大雨などに付く警戒レベルの数字に合わせてある)"""

    ADVISORY = 2  # 注意報
    WARNING = 3  # 警報
    DANGER = 4  # 危険警報
    EMERGENCY = 5  # 特別警報


@dataclass(frozen=True)
class WarningData:
    """発表中の警報・注意報"""

    kind: WarningKind
    level: WarningLevel
    name: str


@dataclass(frozen=True)
class WarningResult:
    """警報・注意報の取得結果"""

    area_code: str
    # NOTE: 段階の高い順。同じ段階の中では WarningKind の定義順
    warnings: list[WarningData] = field(default_factory=list)


@dataclass(frozen=True)
class TenkiHourlyData:
    """tenki.jp 時間ごとのデータ"""

    temp: float
    precip: float
    humi: int


@dataclass(frozen=True)
class TenkiDayData:
    """tenki.jp 日ごとのデータ"""

    date: datetime.datetime
    data: list[TenkiHourlyData] = field(default_factory=list)


@dataclass(frozen=True)
class TenkiResult:
    """tenki.jp 取得結果"""

    today: TenkiDayData
    tomorrow: TenkiDayData


def fetch_page(url: str, encoding: str | None = "UTF-8") -> lxml.html.HtmlElement:
    logging.debug("fetch %s", url)

    # NOTE: 環境省のページはこれをしないとエラーになる
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    ctx.options |= 0x4  # OP_LEGACY_SERVER_CONNECT

    data = urllib.request.urlopen(url, context=ctx, timeout=TIMEOUT_SEC)  # noqa: S310

    if encoding is not None:
        return lxml.html.fromstring(data.read().decode(encoding))
    else:
        return lxml.html.fromstring(data.read())


def parse_weather_yahoo(content: lxml.html.HtmlElement) -> WeatherInfo:
    return WeatherInfo(
        text=content.text_content().strip(),
        icon_url=content.xpath("img/@src")[0].replace("_g.", "."),
    )


def parse_wind_yahoo(content: lxml.html.HtmlElement) -> WindInfo:
    direction, speed = content.text_content().split()

    return WindInfo(dir=direction, speed=int(speed))


def _parse_date(date_text: str) -> datetime.datetime:
    """年が書かれていない日付 (例: 1月2日) を、現在に最も近い年の日付として返す"""
    match = re.search(r"(\d{1,2})月(\d{1,2})日", date_text)
    if match is None:
        raise my_lib.page_layout.LayoutParseError(f"Failed to parse date from: {date_text}")
    month, day = int(match.group(1)), int(match.group(2))

    # NOTE: 今年と決めつけると、年末に翌日 (1 月 1 日) の年を誤る
    now = my_lib.time.now().replace(tzinfo=None)
    candidates: list[datetime.datetime] = []
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            candidates.append(datetime.datetime(year, month, day))
        except ValueError:
            # NOTE: うるう年ではない年の 2 月 29 日など
            continue
    if len(candidates) == 0:
        raise my_lib.page_layout.LayoutParseError(f"Failed to parse date from: {date_text}")

    return min(candidates, key=lambda date: abs(date - now))


def parse_date_yahoo(content: lxml.html.HtmlElement, index: int) -> datetime.datetime:
    heading = my_lib.page_layout.select_one(
        content, f'(//h3/span[@class="yjSt"])[{index}]', "date heading of forecast"
    )

    return _parse_date(my_lib.page_layout.text(heading))


def parse_table_yahoo(content: lxml.html.HtmlElement, index: int) -> list[HourlyData]:
    table = my_lib.page_layout.select_one(
        content, f'(//table[@class="yjw_table2"])[{index}]', "forecast table"
    )
    # NOTE: 時刻、天気、気温、湿度、降水量、風の順に行が並んでいる。各行の先頭のセルは見出し。
    hour_row, weather_row, temp_row, humi_row, precip_row, wind_row = (
        row.xpath("./td")[1:] for row in my_lib.page_layout.select(table, ".//tr", "row of forecast table", 6)
    )

    return [
        HourlyData(
            hour=int(hour.text_content().replace("時", "").strip()),
            weather=parse_weather_yahoo(weather),
            temp=float(temp.text_content().strip()),
            humi=float(humi.text_content().strip()),
            precip=float(precip.text_content().strip()),
            wind=parse_wind_yahoo(wind),
        )
        for hour, weather, temp, humi, precip, wind in zip(
            hour_row, weather_row, temp_row, humi_row, precip_row, wind_row, strict=True
        )
    ]


def parse_clothing_yahoo(content: lxml.html.HtmlElement, index: int) -> int:
    class_name = my_lib.page_layout.select_one(
        content,
        f'(//dl[contains(@class, "indexList_item-clothing")])[{index}]//dd/p[1]/@class',
        "clothing index",
    )

    return int(class_name.split("-", 1)[1])


def _to_slots(hourly: Iterable[HourlyData]) -> list[HourlyData | None]:
    """時間ごとのデータを、SLOT_HOURS の各時刻に対応する 8 枠に並べる (データがない枠は None)"""
    data_by_hour = {data.hour: data for data in hourly}

    return [data_by_hour.get(hour) for hour in SLOT_HOURS]


class YahooTableLayout(my_lib.page_layout.Layout[WeatherResult]):
    """今日と明日の予報が、それぞれ 3 時間ごとの表で書かれているレイアウト"""

    name = "table-3h"

    def detect(self, content: lxml.html.HtmlElement) -> bool:
        return len(content.xpath('//table[@class="yjw_table2"]')) != 0

    def parse(self, content: lxml.html.HtmlElement) -> WeatherResult:
        return WeatherResult(
            today=DayData(date=parse_date_yahoo(content, 1), data=_to_slots(parse_table_yahoo(content, 1))),
            tomorrow=DayData(
                date=parse_date_yahoo(content, 2), data=_to_slots(parse_table_yahoo(content, 2))
            ),
        )


class YahooHourlyLayout(my_lib.page_layout.Layout[WeatherResult]):
    """現在の時刻から先の予報が、1 時間ごとの 1 つの表で書かれているレイアウト

    過ぎた時刻の予報は載っていないので、今日の分はその枠が None になる。
    """

    name = "hourly"

    _TABLE_XPATH = '//table[contains(@class, "pptWeather_hourList")]'

    def detect(self, content: lxml.html.HtmlElement) -> bool:
        return len(content.xpath(self._TABLE_XPATH)) != 0

    def parse(self, content: lxml.html.HtmlElement) -> WeatherResult:
        table = my_lib.page_layout.select_one(content, self._TABLE_XPATH, "hourly forecast table")

        def row(xpath: str, what: str) -> list[Any]:
            return my_lib.page_layout.select(table, f".//tr[{xpath}]/td", what)

        # NOTE: 時刻の行には、日付が変わる位置に「明日」といった区切りのセルが挟まっている。
        # 区切りのセルは他の行には無いので、時刻のセルだけを数えて他の行と対応付ける。
        day = 0
        time_list: list[tuple[int, int]] = []
        for cell in row('@class="time"', "time row"):
            label = my_lib.page_layout.text(cell)
            if label.isdecimal():
                time_list.append((day, int(label)))
            else:
                day += 1

        # NOTE: 今日と明日の分だけを使う
        hourly_by_day: tuple[list[HourlyData], list[HourlyData]] = ([], [])
        for (day, hour), weather, temp, humi, precip, wind in zip(
            time_list,
            row('@class="icon"', "weather row"),
            row('@class="temperature"', "temperature row"),
            row('@class="humidity"', "humidity row"),
            # NOTE: 降水の行は確率 (%) と量 (mm) の 2 つがあるので、単位で見分ける
            row('@class="precipitation" and td[contains(., "mm")]', "precipitation row"),
            row('@class="wind"', "wind row"),
            strict=True,
        ):
            if day >= len(hourly_by_day):
                continue

            icon = my_lib.page_layout.select_one(weather, "img", "weather icon")
            hourly_by_day[day].append(
                HourlyData(
                    hour=hour,
                    weather=WeatherInfo(
                        text=icon.get("alt", ""), icon_url=icon.get("src", "").replace("_g.", ".")
                    ),
                    temp=my_lib.page_layout.number(my_lib.page_layout.text(temp), "temperature"),
                    humi=my_lib.page_layout.number(my_lib.page_layout.text(humi), "humidity"),
                    precip=my_lib.page_layout.number(my_lib.page_layout.text(precip), "precipitation"),
                    wind=WindInfo(
                        dir=my_lib.page_layout.text(
                            my_lib.page_layout.select_one(
                                wind, './/span[contains(@class, "direction")]', "wind direction"
                            )
                        ),
                        speed=int(my_lib.page_layout.number(my_lib.page_layout.text(wind), "wind speed")),
                    ),
                )
            )

        return WeatherResult(
            today=DayData(
                date=self._parse_day_title(content, "today"),
                data=_to_slots(self._with_3h_precip(hourly_by_day[0])),
            ),
            tomorrow=DayData(
                date=self._parse_day_title(content, "tomorrow"),
                data=_to_slots(self._with_3h_precip(hourly_by_day[1])),
            ),
        )

    @staticmethod
    def _with_3h_precip(hourly: list[HourlyData]) -> list[HourlyData]:
        """降水量を、その時刻から 3 時間の合計に置き換える"""
        # NOTE: このレイアウトの降水量は 1 時間ごとの量。3 時間ごとの表のレイアウトでは
        # その時刻から 3 時間の量なので、それに合わせる。
        # どちらも表示の時点で丸められている (1mm 未満は 0.1mm 単位、1mm 以上は 1mm 単位) ので、
        # 合計しても 3 時間ごとの表の値とは完全には一致しない。(弱い雨で 0.3mm 程度まで、
        # 1 時間に 1mm 以上の雨で 1〜2mm 程度の差が出る)
        precip_by_hour = {data.hour: data.precip for data in hourly}

        return [
            dataclasses.replace(
                data,
                precip=round(sum(precip_by_hour.get(data.hour + offset, 0.0) for offset in range(3)), 1),
            )
            for data in hourly
        ]

    @staticmethod
    def _parse_day_title(content: lxml.html.HtmlElement, day: str) -> datetime.datetime:
        title = my_lib.page_layout.select_one(
            content, f'//div[@class="{day}_weather"]/div[@class="title"]', f"date of {day}"
        )

        return _parse_date(my_lib.page_layout.text(title))


def _validate_weather(result: WeatherResult) -> None:
    """天気予報の解析結果に、ありえない値が入っていないかを検査する"""
    if result.tomorrow.date - result.today.date != datetime.timedelta(days=1):
        raise my_lib.page_layout.LayoutParseError(
            f"Dates are not consecutive: {result.today.date:%Y-%m-%d}, {result.tomorrow.date:%Y-%m-%d}"
        )

    count = 0
    for day in (result.today, result.tomorrow):
        if len(day.data) != len(SLOT_HOURS):
            raise my_lib.page_layout.LayoutParseError(f"Invalid number of slots: {len(day.data)}")

        for hour, data in zip(SLOT_HOURS, day.data, strict=True):
            if data is None:
                continue
            if not (
                data.hour == hour
                and data.weather.text != ""
                and data.weather.icon_url != ""
                and -60 <= data.temp <= 60
                and 0 <= data.humi <= 100
                and 0 <= data.precip <= 1000
                and data.wind.dir != ""
                and 0 <= data.wind.speed <= 150
            ):
                raise my_lib.page_layout.LayoutParseError(f"Invalid forecast at {hour}h: {data}")
            count += 1

    if count == 0:
        raise my_lib.page_layout.LayoutParseError("No forecast found")


# NOTE: Yahoo天気の天気予報。レイアウトが増えた場合は、解析処理を書いてここに加える。
YAHOO_FORECAST: my_lib.page_layout.LayoutParser[WeatherResult] = my_lib.page_layout.LayoutParser(
    "yahoo-forecast", [YahooTableLayout(), YahooHourlyLayout()], _validate_weather
)


class YahooClothingLayout(my_lib.page_layout.Layout[ClothingResult]):
    """指数情報が、今日と明日を切り替えるタブで書かれているレイアウト"""

    name = "index-tab"

    def detect(self, content: lxml.html.HtmlElement) -> bool:
        return len(content.xpath('//dl[contains(@class, "indexList_item-clothing")]')) != 0

    def parse(self, content: lxml.html.HtmlElement) -> ClothingResult:
        # NOTE: タブの見出しに、今日と明日の日付が書かれている
        today, tomorrow = (
            _parse_date(my_lib.page_layout.text(tab))
            for tab in my_lib.page_layout.select(
                content,
                '//div[contains(@class, "indexList")]/ul[contains(@class, "tabView_navi")]//a',
                "date tab of index",
                2,
            )
        )

        return ClothingResult(
            today=ClothingData(date=today, data=parse_clothing_yahoo(content, 1)),
            tomorrow=ClothingData(date=tomorrow, data=parse_clothing_yahoo(content, 2)),
        )


def _validate_clothing(result: ClothingResult) -> None:
    """服装指数の解析結果に、ありえない値が入っていないかを検査する"""
    for clothing in (result.today, result.tomorrow):
        if not 0 <= clothing.data <= 100:
            raise my_lib.page_layout.LayoutParseError(f"Invalid clothing index: {clothing.data}")


# NOTE: Yahoo天気の服装指数。レイアウトが増えた場合は、解析処理を書いてここに加える。
YAHOO_CLOTHING: my_lib.page_layout.LayoutParser[ClothingResult] = my_lib.page_layout.LayoutParser(
    "yahoo-clothing", [YahooClothingLayout()], _validate_clothing
)


def _load_history(history_path: pathlib.Path) -> dict[str, dict[str, dict[int, HourlyData]]]:
    """覚えておいた予報を読み込む (地点 → 日付 → 時 → 予報)。読めない場合は空として扱う"""
    if not history_path.exists():
        return {}

    try:
        return {
            key: {
                date: {int(hour): HourlyData.parse(data) for hour, data in data_by_hour.items()}
                for date, data_by_hour in data_by_date.items()
            }
            for key, data_by_date in json.loads(history_path.read_text(encoding="utf-8")).items()
        }
    except (OSError, LookupError, ValueError, AttributeError, TypeError):
        logging.warning("Failed to load forecast history (%s), ignored", history_path, exc_info=True)
        return {}


def _store_history(history_path: pathlib.Path, history: dict[str, dict[str, dict[int, HourlyData]]]) -> None:
    """予報をファイルに覚えておく。書けない場合は警告だけを記録する"""
    try:
        history_path.parent.mkdir(parents=True, exist_ok=True)
        # NOTE: 書きかけのファイルを読まれないよう、別名で書いてから置き換える
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=history_path.parent, prefix=f"{history_path.name}.", delete=False
        ) as f:
            json.dump(
                {
                    key: {
                        date: {str(hour): dataclasses.asdict(data) for hour, data in data_by_hour.items()}
                        for date, data_by_hour in data_by_date.items()
                    }
                    for key, data_by_date in history.items()
                },
                f,
                ensure_ascii=False,
            )
        pathlib.Path(f.name).replace(history_path)
    except OSError:
        logging.warning("Failed to store forecast history (%s)", history_path, exc_info=True)


def complete_weather_with_history(
    result: WeatherResult, history_path: pathlib.Path, key: str
) -> WeatherResult:
    """取得できなかった枠を、以前に取得した予報で補う

    過ぎた時刻の予報が載っていないレイアウトがあるので、取得できた予報を history_path に
    覚えておき、載っていなかった枠にはそれを使う。(覚えていない枠は None のまま)

    Args:
        result: 今回取得した天気情報
        history_path: 予報を覚えておくファイル
        key: 予報の地点を区別する名前 (1 つのファイルに、複数の地点の予報を覚えておける)

    Returns:
        補った後の天気情報
    """
    history = _load_history(history_path)
    data_by_date = history.get(key, {})

    day_list: list[DayData] = []
    # NOTE: 昨日以前の分は使うことがないので、今日と明日の分だけを残す
    new_data_by_date: dict[str, dict[int, HourlyData]] = {}
    for day in (result.today, result.tomorrow):
        date = day.date.strftime("%Y-%m-%d")
        data_by_hour = data_by_date.get(date, {}) | {data.hour: data for data in day.data if data is not None}

        new_data_by_date[date] = data_by_hour
        day_list.append(dataclasses.replace(day, data=[data_by_hour.get(hour) for hour in SLOT_HOURS]))

    if new_data_by_date != data_by_date:
        _store_history(history_path, history | {key: new_data_by_date})

    return WeatherResult(today=day_list[0], tomorrow=day_list[1])


def get_weather_yahoo(
    url: str, history_path: pathlib.Path | None = None, dump_dir: pathlib.Path | None = None
) -> WeatherResult:
    """Yahoo天気から天気情報を取得する

    Args:
        url: Yahoo天気のURL
        history_path: 取得した予報を覚えておくファイル。指定すると、ページに載っていなかった枠
            (過ぎた時刻の予報が載らないレイアウトでの、今日の過ぎた時刻) を以前の予報で補う
        dump_dir: ページを解析できなかった場合に、そのページを保存するディレクトリ

    Returns:
        天気情報 (取得できなかった枠は None)

    Raises:
        my_lib.page_layout.UnknownLayoutError: ページを解析できなかった
    """
    result = YAHOO_FORECAST.parse(fetch_page(url), dump_dir).value

    if history_path is not None:
        result = complete_weather_with_history(result, history_path, url)

    return result


def get_clothing_yahoo(url: str, dump_dir: pathlib.Path | None = None) -> ClothingResult:
    """Yahoo天気から服装指数を取得する

    Args:
        url: Yahoo天気のURL
        dump_dir: ページを解析できなかった場合に、そのページを保存するディレクトリ

    Returns:
        服装指数情報

    Raises:
        my_lib.page_layout.UnknownLayoutError: ページを解析できなかった
    """
    return YAHOO_CLOTHING.parse(fetch_page(url), dump_dir).value


def parse_wbgt_current(content: lxml.html.HtmlElement) -> float | None:
    wbgt = content.xpath('//span[contains(@class, "present_num")]')

    if len(wbgt) == 0:
        return None
    else:
        return float(wbgt[0].text_content().strip())


def parse_wbgt_daily(
    content: lxml.html.HtmlElement, wbgt_measured_today: list[float | None]
) -> WbgtDailyData:
    wbgt_col_list = content.xpath('//table[contains(@class, "forecast3day")]//td[contains(@class, "day")]')

    if len(wbgt_col_list) != 35:
        logging.warning("Invalid format")
        return WbgtDailyData()

    wbgt_col_list = wbgt_col_list[8:]
    wbgt_list: list[int | None] = []
    # NOTE: 0, 3, ..., 21 時のデータが入るようにする。0 時はダミーで可。
    for i in range(27):
        if i % 9 == 0:
            # NOTE: 日付を取得しておく
            m = re.search(r"(\d+)日", wbgt_col_list[i].text_content())
            if m is None:
                raise ValueError(f"Failed to parse day from: {wbgt_col_list[i].text_content()}")
            wbgt_list.append(int(m.group(1)))
        else:
            val = wbgt_col_list[i].text_content().strip()
            if len(val) == 0:
                wbgt_list.append(None)
            else:
                wbgt_list.append(int(val))

    if wbgt_list[0] == my_lib.time.now().day:
        # NOTE: 日付が入っている部分は誤解を招くので None で上書きしておく
        wbgt_list[0] = None
        wbgt_list[9] = None

        # NOTE: 当日の過去データは実測値で差し替える。
        # day_list.php が空テーブルを返すと実測値リストが短くなるため、境界チェックを行う
        for i in range(9):
            if wbgt_list[i] is None:
                measured = wbgt_measured_today[i] if i < len(wbgt_measured_today) else None
                wbgt_list[i] = int(measured) if measured is not None else None

        return WbgtDailyData(
            today=wbgt_list[0:9],
            tomorrow=wbgt_list[9:18],
        )
    else:
        # NOTE: 昨日のデータが本日として表示されている

        # NOTE: 日付が入っている部分は誤解を招くので None で上書きしておく
        wbgt_list[9] = None
        wbgt_list[18] = None
        return WbgtDailyData(
            today=wbgt_list[9:18],
            tomorrow=wbgt_list[18:27],
        )


def get_wbgt_measured_today(url: str) -> list[float | None]:
    """環境省WBGTから当日の実測WBGT値を取得する

    Args:
        url: 環境省WBGTのURL

    Returns:
        実測WBGT値のリスト
    """
    content = fetch_page(url.replace("graph_ref_td.php", "day_list.php"))
    wbgt_col_list = content.xpath(
        '//table[contains(@class, "asc_tbl_daylist")]//td[contains(@class, "asc_body")]'
    )

    wbgt_list: list[float | None] = [None]
    for i, col in enumerate(wbgt_col_list):
        if i % 12 != 9:
            continue
        # NOTE: 0, 3, ..., 21 時のデータが入るようにする。0 時はダミーで可。
        val = col.text_content().strip()
        if val == "---":
            wbgt_list.append(None)
        else:
            wbgt_list.append(float(val))

    return wbgt_list


def get_wbgt(url: str) -> WbgtResult:
    """環境省WBGTからWBGT情報を取得する

    Args:
        url: 環境省WBGTのURL

    Returns:
        WBGT情報
    """
    # NOTE: 夏季にしか提供されないので冬は取りに行かない
    now = my_lib.time.now()

    if (now.month < 4) or ((now.month == 4) and (now.day < 20)) or (now.month > 9):
        return WbgtResult()

    # NOTE: 当日の過去時間のデータは表示されず、
    # 別ページに実測値があるので、それを取ってくる。
    wbgt_measured_today = get_wbgt_measured_today(url)

    content = fetch_page(url)

    return WbgtResult(
        current=parse_wbgt_current(content),
        daily=parse_wbgt_daily(content, wbgt_measured_today),
    )


def get_sunset_url_nao(pref: int, date: datetime.datetime) -> str:
    """国立天文台の日の入り時刻URLを生成する

    Args:
        pref: 都道府県コード
        date: 日付

    Returns:
        URL文字列
    """
    return f"https://eco.mtk.nao.ac.jp/koyomi/dni/{date.year}/s{pref:02d}{date.month:02d}.html"


def get_sunset_date_nao(pref: int, date: datetime.datetime) -> str:
    """国立天文台から指定日の日の入り時刻を取得する

    Args:
        pref: 都道府県コード
        date: 日付

    Returns:
        日の入り時刻文字列
    """
    # NOTE: XHTML で encoding が指定されているので、decode しないようにする
    content = fetch_page(get_sunset_url_nao(pref, date), None)

    sun_data = content.xpath('//table[contains(@class, "result")]//td')

    sun_info: list[dict[str, str]] = [
        {
            "day": sun_data[i + 0].text_content().strip(),
            "rise": sun_data[i + 1].text_content().strip(),
            "set": sun_data[i + 5].text_content().strip(),
        }
        for i in range(0, len(sun_data), 7)
    ]

    return sun_info[date.day - 1]["set"]


def get_sunset_nao(pref: int) -> SunsetResult:
    """国立天文台から日の入り情報を取得する

    Args:
        pref: 都道府県コード

    Returns:
        日の入り情報
    """
    now = my_lib.time.now()

    try:
        return SunsetResult(
            today=get_sunset_date_nao(pref, now),
            tomorrow=get_sunset_date_nao(pref, now + datetime.timedelta(days=1)),
        )
    except Exception:
        logging.exception("Failed to fetch sunset info.")

        return SunsetResult(today="?", tomorrow="?")


def parse_table_tenki(content: lxml.html.HtmlElement, index: int) -> list[TenkiHourlyData]:
    ROW_LIST: list[dict[str, str | int]] = [
        {"label": "temp", "index": 6, "type": "float"},
        {"label": "precip", "index": 9, "type": "float"},
        {"label": "humi", "index": 11, "type": "int"},
    ]

    day_info_by_type: dict[str, list[int | float]] = {}
    table_xpath = f'(//table[@class="forecast-point-1h"])[{index}]'
    for row_info in ROW_LIST:
        td_content_list = content.xpath(table_xpath + f"//tr[{row_info['index']}]/td")

        match row_info["type"]:
            case "int":
                day_info_by_type[str(row_info["label"])] = [int(c.text_content()) for c in td_content_list]
            case "float":
                day_info_by_type[str(row_info["label"])] = [float(c.text_content()) for c in td_content_list]
            case _:  # pragma: no cover
                pass

    return [
        TenkiHourlyData(
            temp=float(day_info_by_type["temp"][i]),
            precip=float(day_info_by_type["precip"][i]),
            humi=int(day_info_by_type["humi"][i]),
        )
        for i in range(24)
    ]


def parse_date_tenki(content: lxml.html.HtmlElement, index: int) -> datetime.datetime:
    date_text = (
        content.xpath(f'(((//table[@class="forecast-point-1h"])[{index}]/tr)[1]/td)[1]')[0]
        .text_content()
        .strip()
    )
    match = re.search(r"\d{4}年\d{1,2}月\d{1,2}日", date_text)
    if match is None:
        raise ValueError(f"Failed to parse date from: {date_text}")
    date_text = match.group(0)

    return datetime.datetime.strptime(date_text, "%Y年%m月%d日")


def get_precip_by_hour_tenki(tenki_config: dict[str, Any]) -> TenkiResult:
    content = fetch_page(tenki_config["url"])

    return TenkiResult(
        today=TenkiDayData(date=parse_date_tenki(content, 1), data=parse_table_tenki(content, 1)),
        tomorrow=TenkiDayData(date=parse_date_tenki(content, 2), data=parse_table_tenki(content, 2)),
    )


# NOTE: 気象庁の警報・注意報のデータ。府県予報区ごとのファイルに、電文の種類ごとの最新の電文が
# 並んでいる。2026 年 5 月の防災気象情報の見直しで場所と形式が変わった (以前の
# .../data/warning/{コード}.json は、応答はするが中身が 2026-05-28 で止まっている)。
JMA_WARNING_URL: str = "https://www.jma.go.jp/bosai/warning/data/r8/{office_code}.json"
# NOTE: 区域の一覧 (市区町村 → 府県予報区 の対応を引くのに使う)
JMA_AREA_URL: str = "https://www.jma.go.jp/bosai/common/const/area.json"

# NOTE: 気象庁の警報・注意報のコード (気象庁の「警報・注意報」のページが使っている対応)。
# 大雨・土砂災害・高潮は、警戒レベル 2〜5 に対応する 4 段階 (注意報・警報・危険警報・特別警報)。
# 河川の氾濫は川ごとの別のデータなので、ここには含まれない。
_JMA_WARNING_CODE: dict[str, WarningData] = {
    "33": WarningData(WarningKind.RAIN, WarningLevel.EMERGENCY, "大雨特別警報"),
    "43": WarningData(WarningKind.RAIN, WarningLevel.DANGER, "大雨危険警報"),
    "03": WarningData(WarningKind.RAIN, WarningLevel.WARNING, "大雨警報"),
    "10": WarningData(WarningKind.RAIN, WarningLevel.ADVISORY, "大雨注意報"),
    "39": WarningData(WarningKind.LANDSLIDE, WarningLevel.EMERGENCY, "土砂災害特別警報"),
    "49": WarningData(WarningKind.LANDSLIDE, WarningLevel.DANGER, "土砂災害危険警報"),
    "09": WarningData(WarningKind.LANDSLIDE, WarningLevel.WARNING, "土砂災害警報"),
    "29": WarningData(WarningKind.LANDSLIDE, WarningLevel.ADVISORY, "土砂災害注意報"),
    "38": WarningData(WarningKind.STORM_SURGE, WarningLevel.EMERGENCY, "高潮特別警報"),
    "48": WarningData(WarningKind.STORM_SURGE, WarningLevel.DANGER, "高潮危険警報"),
    "08": WarningData(WarningKind.STORM_SURGE, WarningLevel.WARNING, "高潮警報"),
    "19": WarningData(WarningKind.STORM_SURGE, WarningLevel.ADVISORY, "高潮注意報"),
    "35": WarningData(WarningKind.WIND, WarningLevel.EMERGENCY, "暴風特別警報"),
    "05": WarningData(WarningKind.WIND, WarningLevel.WARNING, "暴風警報"),
    "15": WarningData(WarningKind.WIND, WarningLevel.ADVISORY, "強風注意報"),
    "32": WarningData(WarningKind.WIND_SNOW, WarningLevel.EMERGENCY, "暴風雪特別警報"),
    "02": WarningData(WarningKind.WIND_SNOW, WarningLevel.WARNING, "暴風雪警報"),
    "13": WarningData(WarningKind.WIND_SNOW, WarningLevel.ADVISORY, "風雪注意報"),
    "36": WarningData(WarningKind.SNOW, WarningLevel.EMERGENCY, "大雪特別警報"),
    "06": WarningData(WarningKind.SNOW, WarningLevel.WARNING, "大雪警報"),
    "12": WarningData(WarningKind.SNOW, WarningLevel.ADVISORY, "大雪注意報"),
    "37": WarningData(WarningKind.WAVE, WarningLevel.EMERGENCY, "波浪特別警報"),
    "07": WarningData(WarningKind.WAVE, WarningLevel.WARNING, "波浪警報"),
    "16": WarningData(WarningKind.WAVE, WarningLevel.ADVISORY, "波浪注意報"),
    "14": WarningData(WarningKind.THUNDER, WarningLevel.ADVISORY, "雷注意報"),
    "17": WarningData(WarningKind.SNOW_MELTING, WarningLevel.ADVISORY, "融雪注意報"),
    "20": WarningData(WarningKind.FOG, WarningLevel.ADVISORY, "濃霧注意報"),
    "21": WarningData(WarningKind.DRY, WarningLevel.ADVISORY, "乾燥注意報"),
    "22": WarningData(WarningKind.AVALANCHE, WarningLevel.ADVISORY, "なだれ注意報"),
    "23": WarningData(WarningKind.COLD, WarningLevel.ADVISORY, "低温注意報"),
    "24": WarningData(WarningKind.FROST, WarningLevel.ADVISORY, "霜注意報"),
    "25": WarningData(WarningKind.ICE_ACCRETION, WarningLevel.ADVISORY, "着氷注意報"),
    "26": WarningData(WarningKind.SNOW_ACCRETION, WarningLevel.ADVISORY, "着雪注意報"),
}

# NOTE: 解除された警報・注意報も、次の電文が出るまでこの状態でデータに残る
_JMA_WARNING_STATUS_CLEARED: str = "解除"


def _fetch_json(url: str) -> Any:
    logging.debug("fetch %s", url)

    with urllib.request.urlopen(url, timeout=TIMEOUT_SEC) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))


def parse_office_code_jma(area: dict[str, Any], area_code: str) -> str:
    """気象庁の区域の一覧から、市区町村が属する府県予報区のコードを求める

    Args:
        area: 区域の一覧 (JMA_AREA_URL の内容)
        area_code: 市区町村のコード

    Returns:
        府県予報区のコード

    Raises:
        ValueError: 区域の一覧に、その市区町村のコードが無い
    """
    if area_code not in area["class20s"]:
        raise ValueError(f"気象庁の区域の一覧に、市区町村のコード {area_code} がありません")

    class15_code = area["class20s"][area_code]["parent"]
    class10_code = area["class15s"][class15_code]["parent"]

    return area["class10s"][class10_code]["parent"]


def parse_warning_jma(report_list: list[dict[str, Any]], area_code: str) -> list[WarningData]:
    """気象庁の警報・注意報のデータから、指定した市区町村に発表中のものを取り出す

    Args:
        report_list: 府県予報区ごとの警報・注意報のデータ (JMA_WARNING_URL の内容)
        area_code: 市区町村のコード

    Returns:
        発表中の警報・注意報 (段階の高い順。同じ段階の中では WarningKind の定義順)

    Raises:
        ValueError: その市区町村に、対応を知らないコードの警報・注意報が出ている
    """
    warning_by_code: dict[str, WarningData] = {}
    for report in report_list:
        for item in report["warning"].get("class20Items", []):
            if item["areaCode"] != area_code:
                continue
            for kind in item["kinds"]:
                # NOTE: 何も発表されていない区域には、コードの無い項目が 1 つだけ入っている
                if "code" not in kind or kind["status"] == _JMA_WARNING_STATUS_CLEARED:
                    continue
                code = kind["code"]
                if code not in _JMA_WARNING_CODE:
                    raise ValueError(
                        f"気象庁の警報・注意報のコード {code} ({kind['status']}) の対応が分かりません"
                    )
                warning_by_code[code] = _JMA_WARNING_CODE[code]

    kind_order = list(WarningKind)

    return sorted(warning_by_code.values(), key=lambda data: (-data.level, kind_order.index(data.kind)))


def _load_office_code(cache_path: pathlib.Path) -> dict[str, str]:
    """覚えておいた府県予報区のコード (市区町村のコード → 府県予報区のコード) を読み込む"""
    if not cache_path.exists():
        return {}

    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logging.warning("Failed to load office code cache (%s), ignored", cache_path, exc_info=True)
        return {}

    if not isinstance(cache, dict) or not all(isinstance(code, str) for code in cache.values()):
        logging.warning("Office code cache (%s) is broken, ignored", cache_path)
        return {}

    return cache


def _store_office_code(cache_path: pathlib.Path, cache: dict[str, str]) -> None:
    """府県予報区のコードをファイルに覚えておく。書けない場合は警告だけを記録する"""
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        # NOTE: 書きかけのファイルを読まれないよう、別名で書いてから置き換える
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=cache_path.parent, prefix=f"{cache_path.name}.", delete=False
        ) as f:
            json.dump(cache, f)
        pathlib.Path(f.name).replace(cache_path)
    except OSError:
        logging.warning("Failed to store office code cache (%s)", cache_path, exc_info=True)


def get_warning_jma(area_code: str, cache_path: pathlib.Path | None = None) -> WarningResult:
    """気象庁から、市区町村に発表中の警報・注意報を取得する

    Args:
        area_code: 市区町村のコード。気象庁の「警報・注意報」のページで市区町村を選んだときの
            URL に含まれる area_code (例: 東京都渋谷区は 1311300)
        cache_path: 市区町村が属する府県予報区のコードを覚えておくファイル。指定すると、
            区域の一覧 (約 260KB) を取得するのが、その市区町村について最初の 1 回だけになる

    Returns:
        警報・注意報の取得結果

    Raises:
        ValueError: 市区町村のコードが区域の一覧に無い、または対応を知らないコードの警報・注意報が出ている
    """
    cache = _load_office_code(cache_path) if cache_path is not None else {}

    if area_code in cache:
        office_code = cache[area_code]
    else:
        office_code = parse_office_code_jma(_fetch_json(JMA_AREA_URL), area_code)
        if cache_path is not None:
            _store_office_code(cache_path, {**cache, area_code: office_code})

    report_list = _fetch_json(JMA_WARNING_URL.format(office_code=office_code))

    return WarningResult(area_code=area_code, warnings=parse_warning_jma(report_list, area_code))


if __name__ == "__main__":
    # TEST Code
    import docopt

    import my_lib.config
    import my_lib.logger
    import my_lib.pretty

    assert __doc__ is not None  # noqa: S101
    args = docopt.docopt(__doc__)

    config_file = args["-c"]
    test_type = args["-t"]
    fetch_count = int(args["-n"])
    dump_dir = pathlib.Path(args["-d"]) if args["-d"] is not None else None
    debug_mode = args["-D"]

    my_lib.logger.init("test", level=logging.DEBUG if debug_mode else logging.INFO)

    config = my_lib.config.load(config_file)

    def test_yahoo_weather() -> None:
        """Yahoo天気から天気情報を取得するテスト"""
        logging.info("=" * 60)
        logging.info("Testing: get_weather_yahoo")
        logging.info("=" * 60)
        yahoo_url = config["weather"]["data"]["yahoo"]["url"]
        layout_count: dict[str, int] = {}
        for _ in range(fetch_count):
            try:
                parsed = YAHOO_FORECAST.parse(fetch_page(yahoo_url), dump_dir)
            except Exception:
                logging.exception("Failed to get Yahoo weather")
                layout_count["(failed)"] = layout_count.get("(failed)", 0) + 1
                continue
            layout_count[parsed.layout] = layout_count.get(parsed.layout, 0) + 1

            result = parsed.value
            logging.info("Layout: %s", parsed.layout)
            logging.info("Today's date: %s", result.today.date)
            logging.info("Tomorrow's date: %s", result.tomorrow.date)
            for label, day in (("Today", result.today), ("Tomorrow", result.tomorrow)):
                logging.info(
                    "%s's slots: %s",
                    label,
                    ", ".join(
                        f"{hour}h={'-' if data is None else f'{data.weather.text} {data.temp:.0f}C'}"
                        for hour, data in zip(SLOT_HOURS, day.data, strict=True)
                    ),
                )
            logging.debug("Result:\n%s", my_lib.pretty.format(result))
        logging.info("Layout count: %s", layout_count)

    def test_yahoo_clothing() -> None:
        """Yahoo天気から服装指数を取得するテスト"""
        logging.info("=" * 60)
        logging.info("Testing: get_clothing_yahoo")
        logging.info("=" * 60)
        try:
            yahoo_url = config["weather"]["data"]["yahoo"]["url"]
            result = get_clothing_yahoo(yahoo_url)
            logging.info("Today's clothing index: %d", result.today.data)
            logging.info("Tomorrow's clothing index: %d", result.tomorrow.data)
            logging.info("Result:\n%s", my_lib.pretty.format(result))
        except Exception:
            logging.exception("Failed to get clothing index")

    def test_wbgt() -> None:
        """環境省WBGTからWBGT情報を取得するテスト"""
        logging.info("=" * 60)
        logging.info("Testing: get_wbgt")
        logging.info("=" * 60)
        try:
            wbgt_url = config["wbgt"]["data"]["env_go"]["url"]
            result = get_wbgt(wbgt_url)
            if result.current is not None:
                logging.info("Current WBGT: %.1f", result.current)
            else:
                logging.info("Current WBGT: N/A (off-season)")
            if result.daily.today is not None:
                logging.info("Today's WBGT: %s", result.daily.today)
            if result.daily.tomorrow is not None:
                logging.info("Tomorrow's WBGT: %s", result.daily.tomorrow)
            logging.info("Result:\n%s", my_lib.pretty.format(result))
        except Exception:
            logging.exception("Failed to get WBGT")

    def test_sunset() -> None:
        """国立天文台から日の入り情報を取得するテスト"""
        logging.info("=" * 60)
        logging.info("Testing: get_sunset_nao")
        logging.info("=" * 60)
        try:
            pref = config["sunset"]["data"]["nao"]["pref"]
            result = get_sunset_nao(pref)
            logging.info("Today's sunset: %s", result.today)
            logging.info("Tomorrow's sunset: %s", result.tomorrow)
            logging.info("Result:\n%s", my_lib.pretty.format(result))
        except Exception:
            logging.exception("Failed to get sunset info")

    def test_tenki() -> None:
        """tenki.jp から降水確率を取得するテスト"""
        logging.info("=" * 60)
        logging.info("Testing: get_precip_by_hour_tenki")
        logging.info("=" * 60)
        try:
            tenki_config = config["tenki"]
            result = get_precip_by_hour_tenki(tenki_config)
            logging.info("Today's date: %s", result.today.date)
            logging.info("Tomorrow's date: %s", result.tomorrow.date)
            logging.info("Today's hourly data count: %d", len(result.today.data))
            if result.today.data:
                first = result.today.data[0]
                logging.info(
                    "  Sample (first): temp=%.1f, precip=%.1fmm, humi=%d%%",
                    first.temp,
                    first.precip,
                    first.humi,
                )
            logging.info("Result:\n%s", my_lib.pretty.format(result))
        except Exception:
            logging.exception("Failed to get tenki.jp data")

    def test_warning() -> None:
        """気象庁から警報・注意報を取得するテスト"""
        logging.info("=" * 60)
        logging.info("Testing: get_warning_jma")
        logging.info("=" * 60)
        try:
            area_code = config["warning"]["data"]["jma"]["area_code"]
            result = get_warning_jma(area_code)
            logging.info(
                "Warnings: %s",
                ", ".join(f"{data.name} (level {data.level.value})" for data in result.warnings) or "none",
            )
            logging.info("Result:\n%s", my_lib.pretty.format(result))
        except (urllib.error.URLError, TimeoutError, LookupError, ValueError):
            logging.exception("Failed to get warning")

    # テスト実行
    if test_type in ("all", "yahoo"):
        test_yahoo_weather()

    if test_type in ("all", "clothing"):
        test_yahoo_clothing()

    if test_type in ("all", "wbgt"):
        test_wbgt()

    if test_type in ("all", "sunset"):
        test_sunset()

    if test_type in ("all", "tenki"):
        test_tenki()

    if test_type in ("all", "warning"):
        test_warning()

    logging.info("=" * 60)
    logging.info("All tests completed")
    logging.info("=" * 60)
