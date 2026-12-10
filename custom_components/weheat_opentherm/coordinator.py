"""DataUpdateCoordinator voor WeHeat OpenTherm aanvoertemperatuur-setpoint."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CHEAP_PREHEAT_DELTA,
    CONF_COMPENSATION_FACTOR,
    CONF_CURVE_POINTS,
    CONF_EXPENSIVE_SAVING_DELTA,
    CONF_FLOW_TEMP_SENSOR,
    CONF_FORECAST_HOURS,
    CONF_HEATPUMP_STATUS_SENSOR,
    CONF_HVAC_MODE,
    CONF_LEARNING_RATE,
    CONF_MAX_PRICE_CORRECTION,
    CONF_OUTDOOR_TEMP_SENSOR,
    CONF_PRICE_SENSOR,
    CONF_ROOM_TEMP_SENSOR,
    CONF_SETPOINT_ENTITY,
    CONF_STOOKGRENS,
    CONF_STOOKGRENS_HYSTERESE,
    CONF_SUN_PARTLYCLOUDY,
    CONF_SUN_SUNNY,
    CONF_T_MAX,
    CONF_T_MIN,
    CONF_TARGET_TEMP,
    CONF_WEATHER_ENTITY,
    DEFAULT_CHEAP_PREHEAT_DELTA,
    DEFAULT_COMPENSATION_FACTOR,
    DEFAULT_CURVE_POINTS,
    DEFAULT_EXPENSIVE_SAVING_DELTA,
    DEFAULT_FORECAST_HOURS,
    DEFAULT_HVAC_MODE,
    DEFAULT_LEARNING_RATE,
    DEFAULT_MAX_PRICE_CORRECTION,
    DEFAULT_STOOKGRENS,
    DEFAULT_STOOKGRENS_HYSTERESE,
    DEFAULT_SUN_PARTLYCLOUDY,
    DEFAULT_SUN_SUNNY,
    DEFAULT_T_MAX,
    DEFAULT_T_MIN,
    DEFAULT_TARGET_TEMP,
    DOMAIN,
    HVAC_MODE_HEAT,
    HVAC_MODE_OFF,
    KEY_CURRENT_PRICE,
    KEY_EFFECTIVE_MODE,
    KEY_FALLBACK,
    KEY_HEATPUMP_STATUS,
    KEY_HVAC_MODE,
    KEY_OFFSETS,
    KEY_OUTDOOR_TEMP,
    KEY_ROOM_TEMP,
    KEY_SHORT_OF_SETPOINT,
    KEY_T_DEFINITIEF,
    KEY_T_KAMER_COMP,
    KEY_T_PRIJS,
    KEY_T_STOOKLIJN,
    KEY_T_WINDCHILL,
    KEY_T_ZON,
    KEY_SUN_SOURCE,
)
from .energy_prices import (
    async_get_price_data,
    calculate_price_correction,
    classify_price,
)
from .heating_curve import (
    calculate_heating_curve,
    calculate_room_compensation,
    calculate_windchill_correction,
)
from .learning import LearningEngine
from .weather_module import async_get_forecast_corrections, to_celsius

_LOGGER = logging.getLogger(__name__)
_SCAN_INTERVAL = timedelta(seconds=60)

# Valt de kamer- of buitensensor weg, dan rekent de integratie eerst niet en
# houdt de ESP het laatste setpoint vast (een korte hapering mag het setpoint
# niet laten verspringen). Duurt het langer dan dit, dan rekent ze door met
# een terugval, zodat het setpoint het weer blijft volgen.
_SENSOR_GRACE = timedelta(minutes=15)
_FALLBACK_ROOM = "kamersensor weg: zonder kamercompensatie"
_FALLBACK_OUTDOOR = "buitensensor weg: temperatuur uit weer-entiteit"
# Begin van de uitval per (entry, sensor). Op moduleniveau, zodat de tijd
# doorloopt als HA de integratie na een mislukte start opnieuw probeert.
_unavailable_since: dict[tuple[str, str], datetime] = {}


class WeheatCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Berekent elke minuut het optimale OpenTherm aanvoertemperatuur-setpoint."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialiseer de coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=_SCAN_INTERVAL,
        )
        self._entry = entry
        self.learning = LearningEngine(hass, entry.entry_id)
        # Prijsindeling per prijsperiode: (prijs, indeling). Een ververste
        # prijslijst halverwege een uur mag de indeling niet omgooien.
        self._price_class: tuple[float, str] | None = None
        # Stookgrens-hysterese: onthoudt of verwarmen nu is toegestaan.
        # None = onbekend (na start of buiten HEAT) → bepaald op de stookgrens.
        self._heating_allowed: bool | None = None
        self._fallback_logged: str | None = None

    @property
    def entry(self) -> ConfigEntry:
        """Geef de config entry terug."""
        return self._entry

    def _opt(self, key: str, default: Any) -> Any:
        """Lees een optie uit de config entry met terugvalwaarde."""
        return self._entry.options.get(key, default)

    async def _async_update_data(self) -> dict[str, Any]:
        """Voer alle berekeningen uit en schrijf setpoint naar input_number."""
        data = self._entry.data

        opts = self._entry.options
        outdoor_sensor: str = data[CONF_OUTDOOR_TEMP_SENSOR]
        room_sensor: str = data[CONF_ROOM_TEMP_SENSOR]
        weather_entity: str | None = data.get(CONF_WEATHER_ENTITY)
        price_sensor: str | None = data.get(CONF_PRICE_SENSOR)
        setpoint_entity: str | None = data.get(CONF_SETPOINT_ENTITY)
        # heatpump status mag in data OF options staan (options krijgt voorrang)
        heatpump_status_sensor: str | None = (
            opts.get(CONF_HEATPUMP_STATUS_SENSOR)
            or data.get(CONF_HEATPUMP_STATUS_SENSOR)
        )
        heatpump_status: str | None = None
        if heatpump_status_sensor:
            state = self.hass.states.get(heatpump_status_sensor)
            if state is not None and state.state not in ("unknown", "unavailable", ""):
                heatpump_status = state.state
        flow_temp_sensor: str | None = (
            opts.get(CONF_FLOW_TEMP_SENSOR) or data.get(CONF_FLOW_TEMP_SENSOR)
        )
        flow_temp: float | None = (
            self._read_sensor(flow_temp_sensor) if flow_temp_sensor else None
        )

        outdoor_temp = self._read_sensor(outdoor_sensor)
        room_temp: float | None = self._read_sensor(room_sensor)
        fallbacks: list[str] = []

        if outdoor_temp is not None:
            self._sensor_ok("outdoor")
        else:
            if self._grace_expired("outdoor"):
                outdoor_temp = self._weather_temperature(weather_entity)
            if outdoor_temp is None:
                raise UpdateFailed(f"Buitentemperatuursensor {outdoor_sensor} niet beschikbaar")
            fallbacks.append(_FALLBACK_OUTDOOR)

        if room_temp is not None:
            self._sensor_ok("room")
        elif self._grace_expired("room"):
            fallbacks.append(_FALLBACK_ROOM)
        else:
            raise UpdateFailed(f"Kamertemperatuursensor {room_sensor} niet beschikbaar")

        fallback = "; ".join(fallbacks) or None
        if fallback != self._fallback_logged:
            if fallback:
                _LOGGER.warning("Terugval actief: %s", fallback)
            else:
                _LOGGER.info("Sensoren weer beschikbaar; terugval opgeheven")
            self._fallback_logged = fallback

        # Instellingen ophalen (met standaardwaarden als terugval)
        target_temp: float = self._opt(CONF_TARGET_TEMP, DEFAULT_TARGET_TEMP)
        hvac_mode: str = self._opt(CONF_HVAC_MODE, DEFAULT_HVAC_MODE)
        stookgrens: float = self._opt(CONF_STOOKGRENS, DEFAULT_STOOKGRENS)
        hysterese: float = self._opt(CONF_STOOKGRENS_HYSTERESE, DEFAULT_STOOKGRENS_HYSTERESE)

        # Bepaal effectieve modus: HEAT alleen onder de stookgrens, met
        # hysterese zodat schommelen rond de grens niet steeds aan/uit schakelt.
        # Koelen gaat via de interne stooklijn van de WeHeat — geen OpenTherm.
        if hvac_mode == HVAC_MODE_HEAT:
            heating_allowed = self._update_heating_allowed(outdoor_temp, stookgrens, hysterese)
            effective_mode = HVAC_MODE_HEAT if heating_allowed else HVAC_MODE_OFF
        else:
            self._heating_allowed = None
            effective_mode = hvac_mode

        # OFF (door gebruiker OF door stookgrens): geen setpoint schrijven.
        if effective_mode == HVAC_MODE_OFF:
            await self.learning.async_load()
            return {
                KEY_OUTDOOR_TEMP: outdoor_temp,
                KEY_ROOM_TEMP: room_temp,
                KEY_T_STOOKLIJN: 0.0,
                KEY_T_KAMER_COMP: 0.0,
                KEY_T_WINDCHILL: 0.0,
                KEY_T_ZON: 0.0,
                KEY_T_PRIJS: 0.0,
                KEY_T_DEFINITIEF: None,
                KEY_CURRENT_PRICE: 0.0,
                KEY_OFFSETS: self.learning.offsets,
                KEY_HVAC_MODE: hvac_mode,
                KEY_EFFECTIVE_MODE: HVAC_MODE_OFF,
                KEY_HEATPUMP_STATUS: heatpump_status,
                KEY_FALLBACK: fallback,
            }

        # HEAT: stooklijn-berekening (enige actieve modus naast OFF)
        t_min: float = self._opt(CONF_T_MIN, DEFAULT_T_MIN)
        t_max: float = self._opt(CONF_T_MAX, DEFAULT_T_MAX)
        factor: float = self._opt(CONF_COMPENSATION_FACTOR, DEFAULT_COMPENSATION_FACTOR)
        forecast_hours: int = int(self._opt(CONF_FORECAST_HOURS, DEFAULT_FORECAST_HOURS))
        max_price_corr: float = self._opt(CONF_MAX_PRICE_CORRECTION, DEFAULT_MAX_PRICE_CORRECTION)
        curve_points: list[list[float]] = self._opt(CONF_CURVE_POINTS, DEFAULT_CURVE_POINTS)
        learning_rate: float = self._opt(CONF_LEARNING_RATE, DEFAULT_LEARNING_RATE)
        cheap_delta: float = self._opt(CONF_CHEAP_PREHEAT_DELTA, DEFAULT_CHEAP_PREHEAT_DELTA)
        expensive_delta: float = self._opt(CONF_EXPENSIVE_SAVING_DELTA, DEFAULT_EXPENSIVE_SAVING_DELTA)
        sun_sunny: float = self._opt(CONF_SUN_SUNNY, DEFAULT_SUN_SUNNY)
        sun_partlycloudy: float = self._opt(CONF_SUN_PARTLYCLOUDY, DEFAULT_SUN_PARTLYCLOUDY)

        # Module 1: Stooklijn (met geleerde offsets) + kamercompensatie
        await self.learning.async_load()
        adjusted_curve = self.learning.apply_offsets(curve_points)
        t_stooklijn = calculate_heating_curve(outdoor_temp, adjusted_curve)
        t_kamer_comp = (
            calculate_room_compensation(target_temp, room_temp, factor)
            if room_temp is not None
            else 0.0
        )

        # Module 2: Weersvoorspelling
        t_windchill, t_zon = 0.0, 0.0
        sun_source: str | None = None
        if weather_entity:
            windchill_delta, t_zon, sun_source = await async_get_forecast_corrections(
                self.hass,
                weather_entity,
                forecast_hours,
                sun_sunny=sun_sunny,
                sun_partlycloudy=sun_partlycloudy,
            )
            # Helling van de ontwerplijn, zonder geleerde offsets: het leren
            # verschuift het niveau, maar mag de windgevoeligheid niet vergroten.
            t_windchill = calculate_windchill_correction(
                outdoor_temp, windchill_delta, curve_points
            )

        # Module 3: Dynamische energieprijzen
        t_prijs = 0.0
        current_price = 0.0
        if price_sensor:
            current_price, upcoming_prices = await async_get_price_data(self.hass, price_sensor)
            # Eén indeling per prijsperiode: pas opnieuw bepalen als de prijs wisselt.
            if self._price_class is None or self._price_class[0] != current_price:
                self._price_class = (
                    current_price,
                    classify_price(current_price, upcoming_prices),
                )
                # Zonder prijslijst (nog niet geladen) is de indeling altijd
                # "normaal". Die niet vasthouden: zodra de lijst er is, moet
                # de indeling alsnog bepaald worden.
                if len(upcoming_prices) < 2:
                    category, self._price_class = self._price_class[1], None
                else:
                    category = self._price_class[1]
            else:
                category = self._price_class[1]
            t_prijs = calculate_price_correction(
                category,
                # Kamer onbekend: reken alsof ze op het doel zit.
                room_temp if room_temp is not None else target_temp,
                target_temp,
                max_price_corr,
                cheap_delta=cheap_delta,
                expensive_delta=expensive_delta,
            )

        # Eindberekening
        raw_setpoint = t_stooklijn + t_kamer_comp + t_windchill - t_zon + t_prijs
        clamped = 1 if raw_setpoint > t_max else (-1 if raw_setpoint < t_min else 0)
        t_definitief = round(max(t_min, min(t_max, raw_setpoint)), 1)

        if setpoint_entity:
            await self._async_write_setpoint(setpoint_entity, t_definitief)

        # Voer leerstap uit (observeren + eens per uur leren) — alleen in HEAT
        # en alleen met echte sensorwaarden.
        if room_temp is not None and not fallbacks:
            await self.learning.async_tick(
                outdoor_temp=outdoor_temp,
                room_temp=room_temp,
                target_temp=target_temp,
                curve_points=curve_points,
                learning_rate=learning_rate,
                heatpump_status=heatpump_status,
                flow_setpoint=t_definitief,
                clamped=clamped,
                flow_temp=flow_temp,
                price_boost=t_prijs,
            )

        return {
            KEY_OUTDOOR_TEMP: outdoor_temp,
            KEY_ROOM_TEMP: room_temp,
            KEY_T_STOOKLIJN: t_stooklijn,
            KEY_T_KAMER_COMP: t_kamer_comp,
            KEY_T_WINDCHILL: t_windchill,
            KEY_T_ZON: t_zon,
            KEY_SUN_SOURCE: sun_source,
            KEY_T_PRIJS: t_prijs,
            KEY_T_DEFINITIEF: t_definitief,
            KEY_CURRENT_PRICE: current_price,
            KEY_OFFSETS: self.learning.offsets,
            KEY_HVAC_MODE: hvac_mode,
            KEY_EFFECTIVE_MODE: HVAC_MODE_HEAT,
            KEY_HEATPUMP_STATUS: heatpump_status,
            KEY_FALLBACK: fallback,
            KEY_SHORT_OF_SETPOINT: self.learning.short_of_setpoint,
        }

    def _update_heating_allowed(
        self, outdoor_temp: float, stookgrens: float, hysterese: float
    ) -> bool:
        """Stookgrens met hysterese.

        Uit zodra buiten ≥ stookgrens; pas weer aan als buiten < stookgrens −
        hysterese. Daartussen blijft de vorige stand staan.
        """
        if self._heating_allowed is None:
            self._heating_allowed = outdoor_temp < stookgrens
        elif self._heating_allowed and outdoor_temp >= stookgrens:
            self._heating_allowed = False
        elif not self._heating_allowed and outdoor_temp < stookgrens - hysterese:
            self._heating_allowed = True
        return self._heating_allowed

    def _grace_expired(self, sensor: str) -> bool:
        """True als deze sensor langer dan _SENSOR_GRACE onbeschikbaar is."""
        now = dt_util.utcnow()
        since = _unavailable_since.setdefault((self._entry.entry_id, sensor), now)
        return now - since >= _SENSOR_GRACE

    def _sensor_ok(self, sensor: str) -> None:
        """De sensor levert weer een waarde: uitval vergeten."""
        _unavailable_since.pop((self._entry.entry_id, sensor), None)

    def _weather_temperature(self, weather_entity: str | None) -> float | None:
        """Huidige temperatuur (°C) van de weer-entiteit, als die er is."""
        if not weather_entity:
            return None
        state = self.hass.states.get(weather_entity)
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        try:
            temp = float(state.attributes.get("temperature"))
        except (TypeError, ValueError):
            return None
        return to_celsius(temp, state.attributes.get("temperature_unit") or "°C")

    def _read_sensor(self, entity_id: str) -> float | None:
        """Lees de numerieke waarde van een sensor; geeft None bij onbeschikbaar."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            _LOGGER.warning("Kan sensorwaarde niet lezen: %s = %s", entity_id, state.state)
            return None

    async def _async_write_setpoint(self, entity_id: str, value: float) -> None:
        """Schrijf het berekende setpoint naar de input_number entiteit."""
        try:
            await self.hass.services.async_call(
                "input_number",
                "set_value",
                {"entity_id": entity_id, "value": value},
                blocking=True,
            )
            _LOGGER.debug("Setpoint %s ingesteld op %.1f°C", entity_id, value)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("Kan setpoint niet schrijven naar %s: %s", entity_id, exc)
