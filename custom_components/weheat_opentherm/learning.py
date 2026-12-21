"""Adaptieve stooklijn: leert offsets per curve-punt uit werkelijke kamer-afwijking."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

# Tuning constants
_LEARNING_INTERVAL = timedelta(hours=1)
_BUCKET_MIN_SAMPLES = 30          # min observaties per buitentemp-bucket
_BUCKET_MAX_AGE = timedelta(days=7)
_ERROR_DEADBAND = 0.3             # °C — geen aanpassing binnen deze afwijking
_MAX_OFFSET = 5.0                 # °C — maximale drift t.o.v. originele curve
_STABLE_TARGET_MIN = 60           # min — geen doeltemp-wijziging in deze periode
_STABLE_OUTDOOR_RATE = 1.0        # °C/uur — max buitentemp-veranderingssnelheid
_OUTDOOR_REF_INTERVAL = timedelta(minutes=10)
_SAVE_INTERVAL = 300              # seconden — minimale tijd tussen twee schrijfacties
_PUMP_HEATING_STATE = "heating"   # state van de WeHeat status-sensor bij verwarmen
# Pomp maakt tapwater: de kamer krijgt dan geen warmte, maar dat ligt niet aan
# de stooklijn. Tijdens deze standen wordt niets gemeten, in beide richtingen.
_PUMP_SKIP_STATES = frozenset({"dhw", "legionella_prevention"})
# Pomp draait, maar het aanvoerwater blijft ruim onder het setpoint: de pomp
# levert niet meer (begrensd, stille modus, te klein bij vorst). Een hoger
# setpoint geeft dan geen extra warmte, dus "te koud" zegt niets over de
# stooklijn. Bij een gewone start loopt het water hooguit ~5 min achter;
# pas na 30 min aaneen telt het als tekort. Ontdooien onderbreekt dat niet.
_PUMP_RUNNING_STATES = frozenset({_PUMP_HEATING_STATE, "defrosting"})
_FLOW_SHORTFALL = 2.0             # °C onder het setpoint
_FLOW_SHORTFALL_TIME = timedelta(minutes=30)


def storage_key(entry_id: str) -> str:
    """Sleutel van de opgeslagen leerstaat voor één config entry."""
    return f"weheat_opentherm/{entry_id}_learning"


class LearningEngine:
    """Beheert het leerproces voor de 5 stooklijn-offsets.

    Werking:
      1. Elke coordinator-tick: indien stabiel (geen doeltemp-wijziging, trage
         buitentemp), bewaar (kamer_error) in de bucket van afgeronde buitentemp.
         Te warm terwijl de pomp niet verwarmt telt niet: dat komt door zon of
         weer, niet door de stooklijn. Tijdens tapwater telt niets mee. Te koud
         terwijl de pomp het setpoint al 30 min niet haalt telt ook niet.
      2. Eén keer per uur: per curve-punt het dichtstbijzijnde bucket bekijken,
         en bij persistente afwijking >0.3°C de offset met learning_rate aanpassen.
      3. Offsets begrensd op ±5°C t.o.v. originele curve.
      4. Curve-verandering door gebruiker (buiten- of aanvoerwaarde) →
         offsets + buckets gereset.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialiseer engine met persistent storage."""
        self._hass = hass
        self._store: Store = Store(hass, STORAGE_VERSION, storage_key(entry_id))
        self._loaded = False
        self._data: dict[str, Any] = self._default_data()
        # Niet opgeslagen: na een herstart begint de 30 minuten opnieuw.
        self._shortfall_since = None
        self._short_of_setpoint = False
        # True zolang er een schrijfactie klaarstaat, zie _schedule_save.
        self._save_pending = False

    @property
    def short_of_setpoint(self) -> bool:
        """True als de pomp het setpoint al minstens 30 minuten niet haalt."""
        return self._short_of_setpoint

    @staticmethod
    def _default_data() -> dict[str, Any]:
        """Lege beginstaat."""
        return {
            "offsets": [0.0, 0.0, 0.0, 0.0, 0.0],
            "buckets": {},
            "curve_signature": None,
            "last_target_temp": None,
            "last_target_change_iso": None,
            "last_outdoor_temp": None,
            "last_outdoor_iso": None,
            "outdoor_stable": False,
            "last_learn_iso": None,
        }

    async def async_load(self) -> None:
        """Laad de geserialiseerde staat (idempotent)."""
        if self._loaded:
            return
        stored = await self._store.async_load()
        if stored:
            merged = self._default_data()
            merged.update(stored)
            # Sanity check: offsets altijd 5 elementen
            offsets = merged.get("offsets") or []
            if len(offsets) != 5:
                merged["offsets"] = [0.0] * 5
            self._data = merged
        self._loaded = True

    @property
    def offsets(self) -> list[float]:
        """Huidige offsets per curve-punt (sorted by outdoor temp)."""
        return list(self._data["offsets"])

    def apply_offsets(self, curve_points: list[list[float]]) -> list[list[float]]:
        """Pas geleerde offsets toe op de 5 curve-punten (sorted by outdoor temp)."""
        sorted_points = sorted(curve_points[:5], key=lambda p: p[0])
        offsets = self._data["offsets"]
        return [
            [p[0], p[1] + (offsets[i] if i < len(offsets) else 0.0)]
            for i, p in enumerate(sorted_points)
        ]

    async def async_reset(self) -> None:
        """Reset alle geleerde offsets en bucket-data."""
        self._data = self._default_data()
        # async_save schrijft meteen en laat een klaarstaande schrijfactie
        # vervallen; de volgende tick moet dus een nieuwe kunnen plannen.
        self._save_pending = False
        await self._store.async_save(self._data)
        _LOGGER.info("Adaptieve stooklijn gereset")

    async def async_tick(
        self,
        outdoor_temp: float,
        room_temp: float,
        target_temp: float,
        curve_points: list[list[float]],
        learning_rate: float,
        heatpump_status: str | None = None,
        flow_setpoint: float | None = None,
        clamped: int = 0,
        flow_temp: float | None = None,
        price_boost: float = 0.0,
    ) -> None:
        """Voer één observatie-cyclus uit en mogelijk een leerstap.

        heatpump_status: rauwe state van de WeHeat status-sensor, of None als
        die niet gekoppeld is.
        flow_setpoint: het berekende aanvoersetpoint; ligt dat niet boven de
        kamertemperatuur, dan kan de verwarming de kamer niet opwarmen.
        clamped: +1 als het setpoint op t_max is begrensd, -1 bij t_min, anders 0.
        Een afwijking in de richting van de grens kan de stooklijn dan niet
        oplossen; meetellen zou de offsets alleen laten oplopen.
        flow_temp: gemeten aanvoertemperatuur, of None. Blijft die met draaiende
        pomp 30 min ruim onder het setpoint, dan telt "te koud" niet mee: de
        pomp levert niet meer, hoe hoog het setpoint ook is.
        price_boost: de prijscorrectie in het setpoint. Een positieve correctie
        (goedkope stroom) telt niet mee in dat tekort: een sprong van +1,5
        haalt de pomp vaak pas na een uur, en dat zegt niets over de stooklijn.
        """
        await self.async_load()
        now = dt_util.utcnow()

        # Detecteer curve-wijziging door gebruiker → reset
        sig = self._curve_signature(curve_points)
        if self._data["curve_signature"] == self._legacy_signature(curve_points):
            # Opslag van vóór v2.4.0 (alleen buitentemperaturen): zelfde lijn,
            # dus overnemen zonder de geleerde offsets te wissen.
            self._data["curve_signature"] = sig
        if (
            self._data["curve_signature"] is not None
            and self._data["curve_signature"] != sig
        ):
            _LOGGER.info("Stooklijn handmatig gewijzigd; offsets gereset")
            self._data["offsets"] = [0.0] * 5
            self._data["buckets"] = {}
        self._data["curve_signature"] = sig

        # Bewaak doeltemp-wijziging
        if self._data["last_target_temp"] != target_temp:
            self._data["last_target_temp"] = target_temp
            self._data["last_target_change_iso"] = now.isoformat()

        flow_demand = (
            flow_setpoint - max(price_boost, 0.0) if flow_setpoint is not None else None
        )
        short_of_setpoint = self._update_shortfall(
            heatpump_status, flow_demand, flow_temp, now
        )

        if learning_rate <= 0.0:
            self._schedule_save()
            return

        # Stabiliteitschecks
        outdoor_stable = self._update_and_check_outdoor(outdoor_temp, now)
        target_stable = self._check_target_stable(now)

        # Observatie als alles stabiel is
        error = target_temp - room_temp
        pump_not_heating = (
            heatpump_status is not None and heatpump_status != _PUMP_HEATING_STATE
        )
        setpoint_below_room = flow_setpoint is not None and flow_setpoint <= room_temp
        overheated_without_heating = error < 0 and (
            pump_not_heating or setpoint_below_room
        )
        against_limit = (error > 0 and clamped > 0) or (error < 0 and clamped < 0)
        pump_cannot_deliver = error > 0 and short_of_setpoint
        making_hot_water = heatpump_status in _PUMP_SKIP_STATES
        if (
            not making_hot_water
            and not pump_cannot_deliver
            and outdoor_stable
            and target_stable
            and not overheated_without_heating
            and not against_limit
        ):
            self._observe(outdoor_temp, error, now)

        # Eens per uur: leerstap
        last_learn_iso = self._data.get("last_learn_iso")
        if last_learn_iso is None:
            self._data["last_learn_iso"] = now.isoformat()
        else:
            last_learn = dt_util.parse_datetime(last_learn_iso)
            if last_learn and (now - last_learn) >= _LEARNING_INTERVAL:
                self._run_learn_step(curve_points, learning_rate, now)
                self._data["last_learn_iso"] = now.isoformat()

        self._schedule_save()

    def _update_shortfall(
        self,
        heatpump_status: str | None,
        flow_demand: float | None,
        flow_temp: float | None,
        now,
    ) -> bool:
        """Houd bij of de pomp het setpoint al 30 minuten aaneen niet haalt.

        flow_demand is het setpoint zonder positieve prijscorrectie.
        Alleen met status-sensor: zonder status is niet te zien of de pomp
        draait, en stilstaand water koelt ook af tot onder het setpoint.
        """
        running = heatpump_status in _PUMP_RUNNING_STATES
        if (
            not running
            or flow_temp is None
            or flow_demand is None
            or flow_demand - flow_temp <= _FLOW_SHORTFALL
        ):
            if self._short_of_setpoint:
                _LOGGER.info("Pomp haalt het setpoint weer; leren telt 'te koud' weer mee")
            self._shortfall_since = None
            self._short_of_setpoint = False
            return False

        if self._shortfall_since is None:
            self._shortfall_since = now
        short = now - self._shortfall_since >= _FLOW_SHORTFALL_TIME
        if short and not self._short_of_setpoint:
            _LOGGER.info(
                "Pomp haalt het setpoint al 30 min niet (aanvoer %.1f, setpoint "
                "zonder prijsbonus %.1f); 'te koud' telt niet mee voor het leren",
                flow_temp,
                flow_demand,
            )
        self._short_of_setpoint = short
        return short

    @staticmethod
    def _curve_signature(curve_points: list[list[float]]) -> str:
        """Stabiele hash van alle punten (buiten- én aanvoertemperatuur)."""
        pts = sorted((p[0], p[1]) for p in curve_points[:5])
        return ";".join(f"{x:.1f},{y:.1f}" for x, y in pts)

    @staticmethod
    def _legacy_signature(curve_points: list[list[float]]) -> str:
        """Signatuur tot v2.3.4: alleen de buitentemperaturen."""
        sorted_x = sorted(p[0] for p in curve_points[:5])
        return ",".join(f"{x:.1f}" for x in sorted_x)

    def _observe(self, outdoor_temp: float, error: float, now) -> None:
        """Voeg observatie toe aan het juiste bucket."""
        bucket = int(round(outdoor_temp))
        key = str(bucket)
        b = self._data["buckets"].setdefault(
            key, {"sum": 0.0, "count": 0, "last_iso": now.isoformat()}
        )
        b["sum"] += error
        b["count"] += 1
        b["last_iso"] = now.isoformat()

    def _update_and_check_outdoor(self, outdoor_temp: float, now) -> bool:
        """True als buitentemp ≥10 min stabiel is met rate <1°C/u.

        De snelheid wordt eens per 10 min gemeten; daartussen geldt de laatste
        uitkomst, zodat elke tick een observatie kan opleveren.
        """
        last = self._data.get("last_outdoor_temp")
        last_iso = self._data.get("last_outdoor_iso")

        if last is None or last_iso is None:
            self._data["last_outdoor_temp"] = outdoor_temp
            self._data["last_outdoor_iso"] = now.isoformat()
            return False

        last_dt = dt_util.parse_datetime(last_iso)
        if last_dt is None:
            return False

        delta = now - last_dt
        if delta < _OUTDOOR_REF_INTERVAL:
            return bool(self._data.get("outdoor_stable"))

        rate_per_hour = abs(outdoor_temp - last) / delta.total_seconds() * 3600
        # Verschuif referentie voor volgende cyclus
        self._data["last_outdoor_temp"] = outdoor_temp
        self._data["last_outdoor_iso"] = now.isoformat()
        self._data["outdoor_stable"] = rate_per_hour < _STABLE_OUTDOOR_RATE
        return self._data["outdoor_stable"]

    def _check_target_stable(self, now) -> bool:
        """True als de doeltemperatuur ≥60 min ongewijzigd is."""
        last_change = self._data.get("last_target_change_iso")
        if not last_change:
            return False
        last_dt = dt_util.parse_datetime(last_change)
        if last_dt is None:
            return False
        return (now - last_dt) >= timedelta(minutes=_STABLE_TARGET_MIN)

    def _run_learn_step(
        self,
        curve_points: list[list[float]],
        learning_rate: float,
        now,
    ) -> None:
        """Pas offsets aan op basis van bucket-statistieken."""
        buckets = self._data["buckets"]

        # Verwijder verouderde buckets
        cutoff = now - _BUCKET_MAX_AGE
        for key in list(buckets.keys()):
            last_iso = buckets[key].get("last_iso")
            if last_iso:
                ts = dt_util.parse_datetime(last_iso)
                if ts and ts < cutoff:
                    del buckets[key]

        if not buckets:
            return

        sorted_x = sorted(p[0] for p in curve_points[:5])
        per_curve_errors: dict[int, list[float]] = {i: [] for i in range(len(sorted_x))}

        for key, b in buckets.items():
            if b["count"] < _BUCKET_MIN_SAMPLES:
                continue
            mean_err = b["sum"] / b["count"]
            bucket_temp = float(key)
            closest_idx = min(
                range(len(sorted_x)),
                key=lambda i: abs(sorted_x[i] - bucket_temp),
            )
            per_curve_errors[closest_idx].append(mean_err)

        offsets = list(self._data["offsets"])
        changed = False
        for idx, errors in per_curve_errors.items():
            if not errors:
                continue
            avg_err = sum(errors) / len(errors)
            if abs(avg_err) < _ERROR_DEADBAND:
                continue
            # error > 0 → kamer te koud → flow temp omhoog
            delta = learning_rate if avg_err > 0 else -learning_rate
            new_offset = max(-_MAX_OFFSET, min(_MAX_OFFSET, offsets[idx] + delta))
            new_offset = round(new_offset, 2)
            if new_offset != offsets[idx]:
                offsets[idx] = new_offset
                changed = True

        self._data["offsets"] = offsets

        # Decay buckets: recente data weegt zwaarder. Som en aantal met
        # dezelfde factor, anders verschuift het gemiddelde bij het afronden.
        for b in buckets.values():
            b["sum"] *= 0.5
            b["count"] *= 0.5

        if changed:
            _LOGGER.info(
                "Adaptieve stooklijn: nieuwe offsets %s op basis van %d buckets",
                offsets,
                len(buckets),
            )

    def _schedule_save(self) -> None:
        """Plan een schrijfactie over 5 min, tenzij er al een klaarstaat.

        async_delay_save schuift het schrijfmoment bij elke aanroep op. Met een
        aanroep per minuut zou er tijdens bedrijf nooit geschreven worden en
        waren de geleerde offsets na een crash of stroomuitval weg.
        """
        if self._save_pending:
            return
        self._save_pending = True
        self._store.async_delay_save(self._data_to_save, _SAVE_INTERVAL)

    def _data_to_save(self) -> dict[str, Any]:
        """Geef de actuele staat; Store roept dit aan op het schrijfmoment."""
        self._save_pending = False
        return self._data
