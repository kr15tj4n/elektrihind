import base64
import os
import time
from datetime import datetime, timedelta, timezone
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

# Mälupuhver elektrihindade API päringutele (TTL 15 min)
_PRICE_CACHE: dict[str, tuple[float, list[dict]]] = {}
CACHE_TTL_SECONDS = 900
MAX_CACHE_ENTRIES = 200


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
        del _PRICE_CACHE[k]

    if len(_PRICE_CACHE) > MAX_CACHE_ENTRIES:
        # Kustutame vanimad kirjed, et puhver ei kasvaks piiramatult
        sorted_keys = sorted(_PRICE_CACHE.keys(), key=lambda k: _PRICE_CACHE[k][0])
        for k in sorted_keys[: len(_PRICE_CACHE) - 100]:
            del _PRICE_CACHE[k]


def _eur_mwh_to_cents_kwh(
    eur_mwh: float,
    vat_rate: float = DEFAULT_VAT_RATE,
    extra_cents_kwh: float = 0.0,
) -> float:
    """Teisendab EUR/MWh -> senti/kWh, lisab käibemaksu ja valikulise lisatasu samas käibemaksurežiimis."""
    base_cents = (eur_mwh / 10.0) * (1.0 + vat_rate)
    return round(base_cents + extra_cents_kwh, 2)


async def _fetch_prices_for_range(start_dt: datetime, end_dt: datetime) -> list[dict]:
    """Pärib API-st Eesti (EE) elektrihinnad antud UTC ajavahemikus koos veakäsitluse ja puhvriga."""
    start_iso = start_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end_iso = end_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.999Z")
    cache_key = f"{start_iso}_{end_iso}"

    now = time.time()
    _clean_cache(now)

    if cache_key in _PRICE_CACHE:
        cached_at, cached_data = _PRICE_CACHE[cache_key]
        if now - cached_at < CACHE_TTL_SECONDS:
            return cached_data

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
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
    _PRICE_CACHE[cache_key] = (now, ee_prices)
    return ee_prices


def _format_slot(
    item: dict,
    vat_rate: float = DEFAULT_VAT_RATE,
    extra_cents_kwh: float = 0.0,
) -> dict:
    """Vormindab ühe ajapunkti loetavaks struktuuriks Eesti ajas."""
    dt_local = datetime.fromtimestamp(item["timestamp"], tz=TALLINN_TZ)
    eur_mwh = float(item["price"])
    base_cents = round((eur_mwh / 10.0) * (1.0 + vat_rate), 2)
    total_cents = round(base_cents + extra_cents_kwh, 2)
    return {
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
) -> dict:
    """Tagastab hetkel Eestis kehtiva Nord Pool elektri börsihinna.

    Args:
        include_vat: Kas lisada Eesti käibemaks (24%). Vaikimisi True.
        margin_and_grid_cents: Valikuline elektrimüüja marginaal + võrgutasu (senti/kWh) samas
            käibemaksurežiimis nagu 'include_vat' (kui True, siis koos KM-ga; kui False, siis ilma KM-ta).
    """
    vat = DEFAULT_VAT_RATE if include_vat else 0.0
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{PRICE_API_BASE_URL}/EE/current")
            resp.raise_for_status()
            data = resp.json().get("data", [])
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

    current = _format_slot(data[0], vat_rate=vat, extra_cents_kwh=margin_and_grid_cents)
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
) -> dict:
    """Tagastab Eesti elektri börsihinnad terveks päevaks (tänane, homne või kindel kuupäev).

    NB! Homse päeva hinnad avaldatakse tavaliselt pärast kella 14:00 Eesti aja järgi.

    Args:
        day: 'today', 'tomorrow' või kuupäev formaadis 'YYYY-MM-DD'.
        include_vat: Kas lisada 24% käibemaks. Vaikimisi True.
        margin_and_grid_cents: Valikuline marginaal + võrgutasu (senti/kWh) samas
            käibemaksurežiimis nagu 'include_vat' (kui True, siis koos KM-ga; kui False, siis ilma KM-ta).
    """
    now_local = datetime.now(TALLINN_TZ)
    day_clean = day.strip().lower()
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

    start_local = datetime(target_date.year, target_date.month, target_date.day, 0, 0, tzinfo=TALLINN_TZ)
    end_local = start_local + timedelta(days=1) - timedelta(seconds=1)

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
) -> dict:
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
    if duration_hours <= 0:
        return {"error": "duration_hours peab olema suurem kui 0."}
    if lookahead_hours <= 0:
        return {"error": "lookahead_hours peab olema suurem kui 0."}

    now_local = datetime.now(TALLINN_TZ)
    minute_floor = (now_local.minute // 15) * 15
    search_start = now_local.replace(minute=minute_floor, second=0, microsecond=0)
    search_end = search_start + timedelta(hours=min(lookahead_hours, 36))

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
    slots = [_format_slot(item, vat_rate=vat, extra_cents_kwh=margin_and_grid_cents) for item in raw_items]

    if len(slots) < slots_needed:
        return {
            "error": f"Avaldatud andmeid on ainult {round(len(slots) * step_hours, 2)} tunniks, "
                     f"küsitud akna pikkus on {duration_hours} tundi."
        }

    if contiguous:
        best_avg = float("inf")
        best_slice = []
        for i in range(len(slots) - slots_needed + 1):
            window = slots[i : i + slots_needed]
            avg_price = sum(s["cents_kwh_total"] for s in window) / slots_needed
            if avg_price < best_avg:
                best_avg = avg_price
                best_slice = window

        end_dt = datetime.strptime(best_slice[-1]["time"], "%Y-%m-%d %H:%M") + timedelta(seconds=step_seconds)
        avg_base = sum(s["cents_kwh_base"] for s in best_slice) / slots_needed
        return {
            "mode": "contiguous",
            "requested_hours": duration_hours,
            "best_window_start": best_slice[0]["time"],
            "best_window_end": end_dt.strftime("%Y-%m-%d %H:%M"),
            "average_cents_kwh": round(best_avg, 2),
            "average_base_cents_kwh": round(avg_base, 2),
            "slots": best_slice,
        }
    else:
        cheapest_slots = sorted(slots, key=lambda x: x["cents_kwh_total"])[:slots_needed]
        cheapest_slots.sort(key=lambda x: x["time"])
        avg_price = sum(s["cents_kwh_total"] for s in cheapest_slots) / slots_needed
        avg_base = sum(s["cents_kwh_base"] for s in cheapest_slots) / slots_needed
        return {
            "mode": "non_contiguous",
            "requested_hours": duration_hours,
            "average_cents_kwh": round(avg_price, 2),
            "average_base_cents_kwh": round(avg_base, 2),
            "recommended_slots": cheapest_slots,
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
        port=int(os.getenv("PORT", "8000")),
        stateless_http=True,
    )
