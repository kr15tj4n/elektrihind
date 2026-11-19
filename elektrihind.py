import asyncio
import base64
import math
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import Icon
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# ==============================================================================
# KONFIGURATSIOON
# ==============================================================================
TALLINN_TZ = ZoneInfo("Europe/Tallinn")
PRICE_API_BASE_URL = "https://dashboard.elering.ee/api/nps/price"
DEFAULT_VAT_RATE = 0.24  # 24% käibemaks Eestis

# Mälupuhvrid (ajavahemikud 15 min, hetkehind 60 s)
_PRICE_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
CACHE_TTL_SECONDS = 900
MAX_CACHE_ENTRIES = 200

_CURRENT_PRICE_CACHE: tuple[float, dict[str, Any]] | None = None
CURRENT_CACHE_TTL_SECONDS = 60

# Ühine HTTP klient taaskasutatavate ühenduste jaoks
_HTTP_CLIENT: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    """Tagastab ühise httpx.AsyncClient eksemplari (ühenduste taaskasutus jooksva event loopi sees)."""
    global _HTTP_CLIENT
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None

    client_loop = getattr(_HTTP_CLIENT, "_event_loop", None) if _HTTP_CLIENT is not None else None
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed or client_loop != current_loop:
        _HTTP_CLIENT = httpx.AsyncClient(timeout=10.0)
        _HTTP_CLIENT._event_loop = current_loop  # type: ignore
    return _HTTP_CLIENT


class EleringAPIError(Exception):
    """Eleringi API päringute või andmetöötluse erind."""
    pass


# ==============================================================================
# SISSEEHITATUD SVG IKOON (roheline välgunool mustal taustal)
# ==============================================================================
SVG_ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="14" fill="#000000"/>
  <path d="M36 10L16 36h14l-2 18 20-26H34l2-18z" fill="#22C55E"/>
</svg>"""

ICON_DATA_URI = (
    "data:image/svg+xml;base64," + base64.b64encode(SVG_ICON.encode("utf-8")).decode("ascii")
)

# ==============================================================================
# MCP SDK v2 SERVERI INITSIALISEERIMINE
# ==============================================================================
mcp = MCPServer(
    name="elektrihind",
    icons=[
        Icon(
            src=ICON_DATA_URI,
            mimeType="image/svg+xml",
            sizes=["any"],
        )
    ],
)


# ==============================================================================
# ABIFUNKTSIOONID JA PUHVERDUS
# ==============================================================================
def _clean_cache(now: float) -> None:
    """Eemaldab mälupuhvrist aegunud kirjed, vältides mäluleket pikaajalisel tööl."""
    expired_keys = [k for k, (cached_at, _) in _PRICE_CACHE.items() if now - cached_at >= CACHE_TTL_SECONDS]
    for k in expired_keys:
        _PRICE_CACHE.pop(k, None)

    if len(_PRICE_CACHE) > MAX_CACHE_ENTRIES:
        sorted_keys = sorted(_PRICE_CACHE.keys(), key=lambda k: _PRICE_CACHE[k][0])
        for k in sorted_keys[: len(_PRICE_CACHE) - 100]:
            _PRICE_CACHE.pop(k, None)


def _eur_mwh_to_cents_kwh(
    eur_mwh: float,
    vat_rate: float = DEFAULT_VAT_RATE,
    extra_cents_kwh: float = 0.0,
) -> tuple[float, float]:
    """Teisendab EUR/MWh -> senti/kWh ja tagastab (base_cents, total_cents).

    Lisatasu (extra_cents_kwh) liidetakse samas käibemaksurežiimis nagu vat_rate.
    """
    base_cents = round((eur_mwh / 10.0) * (1.0 + vat_rate), 2)
    total_cents = round(base_cents + extra_cents_kwh, 2)
    return base_cents, total_cents


async def _fetch_prices_for_range(start_dt: datetime, end_dt: datetime) -> list[dict[str, Any]]:
    """Pärib API-st Eesti (EE) elektrihinnad antud UTC ajavahemikus koos veakäsitluse ja puhvriga."""
    start_iso = start_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end_iso = end_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.999Z")
    cache_key = f"{start_iso}_{end_iso}"

    now = time.time()
    _clean_cache(now)

    if cache_key in _PRICE_CACHE:
        return _PRICE_CACHE[cache_key][1]

    client = _get_http_client()
    try:
        resp = await client.get(
            PRICE_API_BASE_URL,
            params={"start": start_iso, "end": end_iso},
        )
        resp.raise_for_status()
        payload = resp.json()
    except httpx.TimeoutException:
        raise EleringAPIError("Päring Eleringi hinnaandmete serverile aegus (timeout).")
    except httpx.HTTPStatusError as exc:
        raise EleringAPIError(f"Eleringi API tagastas veakoodi: {exc.response.status_code}.")
    except httpx.RequestError as exc:
        raise EleringAPIError(f"Eleringi API serveriga ei õnnestunud ühendust luua: {exc}.")
    except Exception as exc:
        raise EleringAPIError(f"Ootamatu viga andmete pärimisel: {exc}")

    ee_prices = payload.get("data", {}).get("ee", [])
    # Puhverdame ainult siis, kui andmeid reaalselt leiti (väldib tühja vastuse 15 min lukustamist enne kella 14:00)
    if ee_prices:
        _PRICE_CACHE[cache_key] = (now, ee_prices)
    return ee_prices


def _format_slot(
    item: dict[str, Any],
    vat_rate: float = DEFAULT_VAT_RATE,
    extra_cents_kwh: float = 0.0,
) -> dict[str, Any]:
    """Vormindab ühe ajapunkti loetavaks struktuuriks Eesti ajas."""
    dt_local = datetime.fromtimestamp(item["timestamp"], tz=TALLINN_TZ)
    eur_mwh = float(item["price"])
    base_cents, total_cents = _eur_mwh_to_cents_kwh(eur_mwh, vat_rate, extra_cents_kwh)
    return {
        "timestamp": item["timestamp"],
        "time": dt_local.strftime("%Y-%m-%d %H:%M"),
        "hour_label": dt_local.strftime("%H:%M"),
        "eur_mwh_net": round(eur_mwh, 2),
        "cents_kwh_base": base_cents,
        "cents_kwh_total": total_cents,
    }


# ==============================================================================
# MCP TÖÖRIISTAD
# ==============================================================================
@mcp.tool()
async def get_current_electricity_price(
    include_vat: bool = True,
    margin_and_grid_cents: float = 0.0,
) -> dict[str, Any]:
    """Tagastab hetkel Eestis kehtiva Nord Pool elektri börsihinna.

    Args:
        include_vat: Kas lisada Eesti käibemaks (24%). Vaikimisi True.
        margin_and_grid_cents: Valikuline elektrimüüja marginaal + võrgutasu (senti/kWh) samas
            käibemaksurežiimis nagu 'include_vat' (kui True, siis koos KM-ga; kui False, siis ilma KM-ta).
    """
    global _CURRENT_PRICE_CACHE
    now = time.time()

    # Kontrollime lühiajalist hetkehinna puhvrit (60 s)
    data: list[dict[str, Any]] = []
    if _CURRENT_PRICE_CACHE is not None and now - _CURRENT_PRICE_CACHE[0] < CURRENT_CACHE_TTL_SECONDS:
        data = [_CURRENT_PRICE_CACHE[1]]
    else:
        client = _get_http_client()
        try:
            resp = await client.get(f"{PRICE_API_BASE_URL}/EE/current")
            resp.raise_for_status()
            data = resp.json().get("data", [])
            if data:
                _CURRENT_PRICE_CACHE = (now, data[0])
        except httpx.TimeoutException:
            return {"error": "Päring Eleringi hetkehinna serverile aegus (timeout)."}
        except httpx.HTTPStatusError as exc:
            return {"error": f"Eleringi API tagastas veakoodi: {exc.response.status_code}."}
        except httpx.RequestError as exc:
            return {"error": f"Eleringi API-ga ei õnnestunud ühendust luua: {exc}."}
        except Exception as exc:
            return {"error": f"Ootamatu viga hetkehinna pärimisel: {exc}"}

    if not data:
        return {"error": "Hetke elektrihinda ei õnnestunud andmeallikast kätte saada."}

    vat = DEFAULT_VAT_RATE if include_vat else 0.0
    current = _format_slot(data[0], vat_rate=vat, extra_cents_kwh=margin_and_grid_cents)
    # Eemaldame sisemise timestampi avalikust vastusest
    current.pop("timestamp", None)
    return {
        "region": "EE",
        "vat_included": include_vat,
        "extra_cents_added": margin_and_grid_cents,
        "current": current,
    }


@mcp.tool()
async def get_daily_electricity_prices(
    day: str = "today",
    include_vat: bool = True,
    margin_and_grid_cents: float = 0.0,
) -> dict[str, Any]:
    """Tagastab Eesti elektri börsihinnad terveks päevaks (tänane, homne või kindel kuupäev).

    NB! Homse päeva hinnad avaldatakse tavaliselt pärast kella 14:00 Eesti aja järgi.

    Args:
        day: 'today', 'tomorrow' või kuupäev formaadis 'YYYY-MM-DD'.
        include_vat: Kas lisada 24% käibemaks. Vaikimisi True.
        margin_and_grid_cents: Valikuline marginaal + võrgutasu (senti/kWh) samas
            käibemaksurežiimis nagu 'include_vat' (kui True, siis koos KM-ga; kui False, siis ilma KM-ta).
    """
    now_local = datetime.now(TALLINN_TZ)
    day_clean = str(day).strip().lower()
    if day_clean == "today":
        target_date = now_local.date()
    elif day_clean == "tomorrow":
        target_date = (now_local + timedelta(days=1)).date()
    else:
        try:
            target_date = datetime.strptime(day_clean, "%Y-%m-%d").date()
        except ValueError:
            return {
                "error": f"Vigane kuupäeva formaat: '{day}'. Kasuta väärtust 'today', 'tomorrow' või formaati 'YYYY-MM-DD' (nt '2026-11-19')."
            }

    # Fikseerime seinaaja 00:00:00 ja 23:59:59 (hoiab ära suve/talveaja 23h/25h üleminekuvead)
    start_local = datetime(target_date.year, target_date.month, target_date.day, 0, 0, 0, tzinfo=TALLINN_TZ)
    end_local = datetime(target_date.year, target_date.month, target_date.day, 23, 59, 59, tzinfo=TALLINN_TZ)

    try:
        raw_items = await _fetch_prices_for_range(start_local, end_local)
    except EleringAPIError as exc:
        return {"error": str(exc)}

    if not raw_items:
        return {
            "date": str(target_date),
            "status": "no_data",
            "message": "Selle kuupäeva hindu pole veel avaldatud (homse hinnad ilmuvad tavaliselt kella 14:00 paiku).",
        }

    vat = DEFAULT_VAT_RATE if include_vat else 0.0
    slots = [_format_slot(item, vat_rate=vat, extra_cents_kwh=margin_and_grid_cents) for item in raw_items]
    for s in slots:
        s.pop("timestamp", None)

    prices_total = [s["cents_kwh_total"] for s in slots]
    prices_base = [s["cents_kwh_base"] for s in slots]

    min_slot = min(slots, key=lambda x: x["cents_kwh_total"])
    max_slot = max(slots, key=lambda x: x["cents_kwh_total"])

    return {
        "date": str(target_date),
        "vat_included": include_vat,
        "summary": {
            "average_cents_kwh": round(sum(prices_total) / len(prices_total), 2),
            "average_base_cents_kwh": round(sum(prices_base) / len(prices_base), 2),
            "min": min_slot,
            "max": max_slot,
            "data_points": len(slots),
        },
        "prices": slots,
    }


@mcp.tool()
async def find_cheapest_window(
    duration_hours: float = 2.0,
    lookahead_hours: int = 24,
    contiguous: bool = True,
    include_vat: bool = True,
    margin_and_grid_cents: float = 0.0,
) -> dict[str, Any]:
    """Leiab eelseisvast ajavahemikust kõige odavama tarbimisakna (nt pesumasina, boileri või elektriauto jaoks).

    Args:
        duration_hours: Kui pikka tööaega vaja on tundides (nt 1.0, 2.5, 4.0).
        lookahead_hours: Mitu tundi ettepoole alates praegusest hetkest otsida (vaikimisi 24h, max 36h).
        contiguous: True = järjestikune katkematu ajavahemik (nt pesumasin);
                    False = suvalised odavaimad ajavahemikud kokku (nt nutikas boiler/aku).
        include_vat: Kas arvestada 24% käibemaksuga.
        margin_and_grid_cents: Valikuline marginaal + võrgutasu (senti/kWh) samas
            käibemaksurežiimis nagu 'include_vat' (kui True, siis koos KM-ga; kui False, siis ilma KM-ta).
    """
    if math.isnan(duration_hours) or math.isinf(duration_hours) or duration_hours <= 0:
        return {"error": "duration_hours peab olema positiivne lõplik arv."}
    if math.isnan(lookahead_hours) or math.isinf(lookahead_hours) or lookahead_hours <= 0:
        return {"error": "lookahead_hours peab olema positiivne lõplik arv."}

    now_local = datetime.now(TALLINN_TZ)
    # Pärime Eleringist alati alates jooksva täistunni algusest, et mitte kaotada tunnipõhiseid kirjeid
    search_start = now_local.replace(minute=0, second=0, microsecond=0)
    search_end = search_start + timedelta(hours=min(int(lookahead_hours), 36))

    try:
        raw_items = await _fetch_prices_for_range(search_start, search_end)
    except EleringAPIError as exc:
        return {"error": str(exc)}

    if len(raw_items) < 2:
        return {"error": "Tuleviku hinnaandmeid pole piisavalt või andmeallikas pole neid veel avaldanud."}

    # Tuvastame andmete sammu pikkuse dünaamiliselt (15 min vs 60 min)
    step_seconds = raw_items[1]["timestamp"] - raw_items[0]["timestamp"]
    step_hours = step_seconds / 3600.0
    slots_needed = max(1, round(duration_hours / step_hours))

    vat = DEFAULT_VAT_RATE if include_vat else 0.0
    all_slots = [_format_slot(item, vat_rate=vat, extra_cents_kwh=margin_and_grid_cents) for item in raw_items]

    # Filtreerime välja ainult need slotid, mille kehtivusaeg pole veel täielikult möödas
    # (sloti lõpp = sloti timestamp + step_seconds)
    now_ts = now_local.timestamp()
    slots = [s for s in all_slots if s["timestamp"] + step_seconds > now_ts]

    if len(slots) < slots_needed:
        return {
            "error": f"Avaldatud tulevikuandmeid on ainult {round(len(slots) * step_hours, 2)} tunniks, "
                     f"küsitud akna pikkus on {duration_hours} tundi."
        }

    if contiguous:
        best_avg = float("inf")
        best_slice: list[dict[str, Any]] = []
        for i in range(len(slots) - slots_needed + 1):
            window = slots[i : i + slots_needed]
            avg_price = sum(s["cents_kwh_total"] for s in window) / slots_needed
            if avg_price < best_avg:
                best_avg = avg_price
                best_slice = window

        # Arvutame akna lõpu otse viimase sloti timestampist
        end_ts = best_slice[-1]["timestamp"] + step_seconds
        end_dt = datetime.fromtimestamp(end_ts, tz=TALLINN_TZ)

        cleaned_slice = [{k: v for k, v in s.items() if k != "timestamp"} for s in best_slice]
        avg_base = sum(s["cents_kwh_base"] for s in cleaned_slice) / slots_needed
        return {
            "mode": "contiguous",
            "requested_hours": duration_hours,
            "best_window_start": cleaned_slice[0]["time"],
            "best_window_end": end_dt.strftime("%Y-%m-%d %H:%M"),
            "average_cents_kwh": round(best_avg, 2),
            "average_base_cents_kwh": round(avg_base, 2),
            "slots": cleaned_slice,
        }
    else:
        cheapest_slots = sorted(slots, key=lambda x: x["cents_kwh_total"])[:slots_needed]
        cheapest_slots.sort(key=lambda x: x["timestamp"])

        cleaned_slots = [{k: v for k, v in s.items() if k != "timestamp"} for s in cheapest_slots]
        avg_price = sum(s["cents_kwh_total"] for s in cleaned_slots) / slots_needed
        avg_base = sum(s["cents_kwh_base"] for s in cleaned_slots) / slots_needed
        return {
            "mode": "non_contiguous",
            "requested_hours": duration_hours,
            "average_cents_kwh": round(avg_price, 2),
            "average_base_cents_kwh": round(avg_base, 2),
            "recommended_slots": cleaned_slots,
        }


# ==============================================================================
# KOHANDATUD MARSRUUDID (IKOON JA TERVISEKONTROLL)
# ==============================================================================
@mcp.custom_route("/favicon.ico", methods=["GET"])
@mcp.custom_route("/apple-touch-icon.png", methods=["GET"])
async def serve_favicon(request: Request) -> Response:
    return Response(content=SVG_ICON, media_type="image/svg+xml")


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "elektrihind"})


if __name__ == "__main__":
    mcp.run(
        transport="streamable-http",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT") or "8000"),
        stateless_http=True,
    )
