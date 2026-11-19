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
from mcp.types import Icon, ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# ==============================================================================
# KONFIGURATSIOON
# ==============================================================================
TALLINN_TZ = ZoneInfo("Europe/Tallinn")
PRICE_API_BASE_URL = "https://dashboard.elering.ee/api/nps/price"
DEFAULT_VAT_RATE = 0.24  # 24% käibemaks Eestis

# MCP tööriistade turva- ja käitumisannotatsioonid (read-only infopäringud ilma kinnitusnõudeta)
READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)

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
# SISSEEHITATUD IKOONID (roheline välgunool mustal taustal)
# ==============================================================================
# 1. Vektorformaat (SVG)
SVG_ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="14" fill="#000000"/>
  <path d="M36 10L16 36h14l-2 18 20-26H34l2-18z" fill="#22C55E"/>
</svg>"""

SVG_DATA_URI = (
    "data:image/svg+xml;base64," + base64.b64encode(SVG_ICON.encode("utf-8")).decode("ascii")
)

# 2. Rasterformaat (PNG, 128x128 supersampled) - maksimaalne ühilduvus (sh Gemini / Claude kliendid)
PNG_ICON_BASE64 = (
    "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"
)
PNG_BYTES = base64.b64decode(PNG_ICON_BASE64)
PNG_DATA_URI = f"data:image/png;base64,{PNG_ICON_BASE64}"

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "*",
    "Cache-Control": "public, max-age=86400",
}


def _build_icons() -> list[Icon]:
    """Koostab MCP serveri ikoonide nimekirja.

    Kui teenus jookseb pilveplatvormil (Railway, Render) või keskkonnas on PUBLIC_URL,
    lisatakse esimeseks absoluutne HTTPS URL, mida veebikliendid (Gemini CSP) eelistavad.
    Tagavaraks lisatakse alati standardsed PNG ja SVG data-URI-d.
    """
    icons: list[Icon] = []

    public_base = os.getenv("PUBLIC_URL")
    if not public_base and os.getenv("RAILWAY_PUBLIC_DOMAIN"):
        public_base = f"https://{os.getenv('RAILWAY_PUBLIC_DOMAIN').strip()}"
    elif not public_base and os.getenv("RENDER_EXTERNAL_URL"):
        public_base = os.getenv("RENDER_EXTERNAL_URL").strip().rstrip("/")

    if public_base:
        icons.append(
            Icon(
                src=f"{public_base}/icon.png",
                mimeType="image/png",
                sizes=["128x128"],
            )
        )

    icons.append(
        Icon(
            src=PNG_DATA_URI,
            mimeType="image/png",
            sizes=["128x128"],
        )
    )
    icons.append(
        Icon(
            src=SVG_DATA_URI,
            mimeType="image/svg+xml",
            sizes=["any"],
        )
    )
    return icons


# ==============================================================================
# MCP SDK v2 SERVERI INITSIALISEERIMINE
# ==============================================================================
mcp = MCPServer(
    name="elektrihind",
    icons=_build_icons(),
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
@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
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


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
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


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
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
@mcp.custom_route("/icon.png", methods=["GET", "OPTIONS"])
@mcp.custom_route("/favicon.ico", methods=["GET", "OPTIONS"])
@mcp.custom_route("/apple-touch-icon.png", methods=["GET", "OPTIONS"])
async def serve_icon_png(request: Request) -> Response:
    if request.method == "OPTIONS":
        return Response(headers=CORS_HEADERS)
    return Response(content=PNG_BYTES, media_type="image/png", headers=CORS_HEADERS)


@mcp.custom_route("/icon.svg", methods=["GET", "OPTIONS"])
async def serve_icon_svg(request: Request) -> Response:
    if request.method == "OPTIONS":
        return Response(headers=CORS_HEADERS)
    return Response(content=SVG_ICON, media_type="image/svg+xml", headers=CORS_HEADERS)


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
