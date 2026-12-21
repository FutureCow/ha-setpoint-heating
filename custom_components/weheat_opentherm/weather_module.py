"""Weersvoorspelling module: windchill- en zoncorrectie."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from astral import Observer
from astral.sun import elevation

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .solar_forecast import async_get_pv_forecast

_LOGGER = logging.getLogger(__name__)

# Windchill JAG/TI formule is alleen geldig bij T ≤ 10°C en v ≥ 4.8 km/h
_WINDCHILL_TEMP_MAX = 10.0
_WINDCHILL_SPEED_MIN = 4.8  # km/h
# Boven 10°C loopt de correctie lineair af tot 0 bij deze temperatuur, zodat
# er geen sprong zit op de geldigheidsgrens van de formule.
_WINDCHILL_FADE_END = 13.0
# De stooklijn is ingesteld en geleerd bij gewone wind. Alleen het verschil
# boven dat van deze windsnelheid telt mee, zodat een lichte bries niets doet.
_WINDCHILL_BASE_WIND = 10.0  # km/h

_MAX_SUN_CORRECTION = 4.0  # °C
# Onder deze zonshoogte geen zoncorrectie. Nodig omdat "partlycloudy" ook
# 's nachts gebruikt wordt (alleen "sunny" heeft een nachtvariant).
_SUN_MIN_ELEVATION = 5.0  # graden

SUN_SOURCE_PV = "pv-prognose"
SUN_SOURCE_WEATHER = "weer"
SUN_SOURCE_MIXED = "gemengd"


def _windchill_temperature(temp_c: float, wind_kmh: float) -> float:
    """Bereken gevoelstemperatuur (JAG/TI formule).

    Args:
        temp_c: Luchttemperatuur in °C.
        wind_kmh: Windsnelheid in km/h.

    Returns:
        Gevoelstemperatuur in °C; gelijk aan temp_c buiten geldig bereik.
    """
    if temp_c > _WINDCHILL_TEMP_MAX or wind_kmh < _WINDCHILL_SPEED_MIN:
        return temp_c
    v016 = wind_kmh**0.16
    return 13.12 + 0.6215 * temp_c - 11.37 * v016 + 0.3965 * temp_c * v016


def _excess_chill(temp_c: float, wind_kmh: float) -> float:
    """Gevoelsverschil bij wind_kmh minus dat bij _WINDCHILL_BASE_WIND (≥ 0)."""
    actual = temp_c - _windchill_temperature(temp_c, wind_kmh)
    base = temp_c - _windchill_temperature(temp_c, _WINDCHILL_BASE_WIND)
    return max(0.0, actual - base)


def _windchill_delta(temp_c: float, wind_kmh: float) -> float:
    """Extra gevoelsverschil door wind boven de basiswind, in buiten-°C (≥ 0).

    Tussen 10°C en _WINDCHILL_FADE_END wordt het verschil bij 10°C gebruikt,
    lineair afgebouwd naar 0. Dit is géén aanvoer-correctie:
    heating_curve.calculate_windchill_correction rekent het via de stooklijn
    om naar aanvoer-°C.
    """
    if temp_c >= _WINDCHILL_FADE_END:
        return 0.0
    if temp_c > _WINDCHILL_TEMP_MAX:
        at_limit = _excess_chill(_WINDCHILL_TEMP_MAX, wind_kmh)
        fade = (_WINDCHILL_FADE_END - temp_c) / (_WINDCHILL_FADE_END - _WINDCHILL_TEMP_MAX)
        return at_limit * fade
    return _excess_chill(temp_c, wind_kmh)


def _sun_correction(condition: str, sun_by_condition: dict[str, float]) -> float:
    """Opwarmreductie door zonne-instraling op basis van het weertype."""
    return sun_by_condition.get(condition, 0.0)


def _sun_is_up(hass: HomeAssistant, forecast_time: str | None) -> bool:
    """True als de zon midden in het voorspelde uur boven _SUN_MIN_ELEVATION staat.

    Zonder (leesbaar) tijdstip wordt de zon als op beschouwd, zodat de
    correctie dan alleen op de condition blijft leunen.
    """
    when: datetime | None = dt_util.parse_datetime(forecast_time) if forecast_time else None
    if when is None:
        return True
    # Rechtstreeks met astral (zit in HA): de hulpfunctie get_astral_location
    # verdwijnt in HA 2027.7 en haar opvolger bestaat pas sinds 2026.7.
    observer = Observer(hass.config.latitude, hass.config.longitude, hass.config.elevation)
    middle_of_hour = dt_util.as_utc(when) + timedelta(minutes=30)
    return elevation(observer, middle_of_hour) >= _SUN_MIN_ELEVATION


_KMH_PER_UNIT = {"m/s": 3.6, "mph": 1.60934, "kn": 1.852, "ft/s": 1.09728}


def _to_kmh(wind_speed: float, unit: str) -> float:
    """Converteer windsnelheid naar km/h (onbekende eenheid: km/h)."""
    return wind_speed * _KMH_PER_UNIT.get(unit, 1.0)


def to_celsius(temp: float, unit: str) -> float:
    """Converteer temperatuur naar °C."""
    return (temp - 32.0) * 5.0 / 9.0 if unit == "°F" else temp


async def async_get_forecast_corrections(
    hass: HomeAssistant,
    weather_entity: str,
    hours: int,
    sun_sunny: float,
    sun_partlycloudy: float,
) -> tuple[float, float, str | None]:
    """Haal weersvoorspelling op en bereken correcties voor het opgegeven venster.

    De zoncorrectie per uur komt bij voorkeur uit de PV-prognose van het energiedashboard
    (fractie van volle zon × sun_sunny); valt die weg, dan uit het weertype.

    Args:
        hass: Home Assistant instantie.
        weather_entity: Entity-ID van de weer-entiteit.
        hours: Aantal uren vooruit te kijken (1-6).
        sun_sunny: Zoncorrectie (°C) bij volledig zonnig weer.
        sun_partlycloudy: Zoncorrectie (°C) bij deels bewolkt weer.

    Returns:
        Tuple (windchill_delta, zon_correctie, zon_bron):
        - windchill_delta: buiten-°C, maximum over venster (ergste kou)
        - zon_correctie: aanvoer-°C, gemiddelde over venster (verwachte zonneopbrengst)
        - zon_bron: SUN_SOURCE_PV, SUN_SOURCE_WEATHER of SUN_SOURCE_MIXED; None zonder data
    """
    sun_by_condition = {
        "sunny": sun_sunny,
        "partlycloudy": sun_partlycloudy,
    }
    try:
        response = await hass.services.async_call(
            "weather",
            "get_forecasts",
            {"entity_id": weather_entity, "type": "hourly"},
            blocking=True,
            return_response=True,
        )
        forecasts: list[dict] = response.get(weather_entity, {}).get("forecast", [])
    except Exception as exc:  # noqa: BLE001
        _LOGGER.warning("Kan weersvoorspelling niet ophalen voor %s: %s", weather_entity, exc)
        return 0.0, 0.0, None

    # Bepaal windsnelheidseenheid van de weer-entiteit
    state = hass.states.get(weather_entity)
    attrs = state.attributes if state else {}
    wind_unit = attrs.get("wind_speed_unit") or "km/h"
    temp_unit = attrs.get("temperature_unit") or "°C"

    pv = await async_get_pv_forecast(hass)

    windchill_values: list[float] = []
    sun_values: list[float] = []
    sources: set[str] = set()

    for entry in forecasts[:hours]:
        condition = str(entry.get("condition") or "")
        # Zonder temperatuur geen windchill: 0 °C invullen zou bij wind een
        # correctie geven die niets met het echte weer te maken heeft.
        if (raw_temp := entry.get("temperature")) is not None:
            temp = to_celsius(float(raw_temp), temp_unit)
            wind = _to_kmh(float(entry.get("wind_speed") or 0.0), wind_unit)
            windchill_values.append(_windchill_delta(temp, wind))

        forecast_time = entry.get("datetime")
        hour_start = dt_util.parse_datetime(forecast_time) if forecast_time else None
        fraction = pv.sun_fraction(hour_start) if pv and hour_start else None
        if fraction is not None:
            sources.add(SUN_SOURCE_PV)
            sun = fraction * sun_sunny
        else:
            sources.add(SUN_SOURCE_WEATHER)
            sun = (
                _sun_correction(condition, sun_by_condition)
                if _sun_is_up(hass, forecast_time)
                else 0.0
            )
        sun_values.append(sun)

    if not sun_values:
        return 0.0, 0.0, None

    wc = round(max(windchill_values, default=0.0), 2)
    sc = round(
        min(_MAX_SUN_CORRECTION, sum(sun_values) / len(sun_values)),
        2,
    )
    source = sources.pop() if len(sources) == 1 else (SUN_SOURCE_MIXED if sources else None)
    return wc, sc, source
