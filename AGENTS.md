# AGENTS.md — elektrihind (Remote MCP Server)

## 1. Projekti ülevaade
**elektrihind** on avalik kaug-MCP (*Model Context Protocol*) server, mis vahendab Eesti (`EE`) Nord Pooli elektri börsihindu Eleringi avalikust andmeallikast. Server on mõeldud kasutamiseks veebipõhistes AI-klientides (nt Gemini, Claude) üle **Streamable HTTP** transpordi.

### Põhiprintsiibid
* **Avalik ligipääs:** Server peab olema vabalt loetav ilma autentimiseta (ei mingit Bearer-tokenit ega API-võtme kontrolli).
* **Pidev protsess (Stateful/Long-running):** Majutatakse pideva protsessina (nt Railway või Render *Web Service*), mitte *serverless*-funktsioonina, et säilitada mälupuhver (*in-memory cache*) ja vältida välise API liigset koormamist.
* **Kerge ja ühefaililine tuum:** Kogu serveri põhiloogika paikneb ühes selges Pythoni failis (`elektrihind.py`).

---

## 2. Tehnoloogiapakk ja sõltuvused
* **Keel:** Python 3.11+
* **MCP raamistik:** Ametlik `mcp` Python SDK v2+ (`mcp.server.mcpserver.MCPServer`), `stateless_http=True`, transport `streamable-http`.
* **HTTP klient:** `httpx` (asünkroonsed päringud `httpx.AsyncClient` abil).
* **Ajavööndid:** Standardteek `zoneinfo.ZoneInfo("Europe/Tallinn")` + `tzdata` pakett.
* **Veebivastused:** `starlette.requests.Request` ja `starlette.responses.{Response, JSONResponse}` kohandatud marsruutide jaoks.

### `requirements.txt`
```text
mcp[cli]>=2.0.0
httpx>=0.27.0
tzdata>=2024.1
starlette>=0.35.0
```

---

## 3. Projekti struktuur
```text
elektrihind/
├── AGENTS.md           # Käesolev juhend AI-agentidele
├── requirements.txt    # Pythoni sõltuvused
├── railway.toml        # Railway ehitus- ja käivitusseaded
├── Procfile            # Alternatiivsete platvormide (Render/Heroku) käivituskäsk
├── icon.png            # Serveri logo/ikoon (PNG)
├── elektrihind.py      # MCP serveri täielik lähtekood
└── README.md           # Lühike käivitus- ja ühendamisjuhend
```

---

## 4. Väline API ja äriloogika reeglid

### Hinnaandmete API (Elering Dashboard)
* **Baas-URL:** `https://dashboard.elering.ee/api/nps/price`
* **Hetkehind:** `GET https://dashboard.elering.ee/api/nps/price/EE/current`
* **Ajavahemiku hinnad:** `GET https://dashboard.elering.ee/api/nps/price?start=<UTC_ISO>&end=<UTC_ISO>`
  * `start` ja `end` peavad olema UTC ajavööndis formaadis `YYYY-MM-DDTHH:MM:SS.000Z` / `.999Z`.
  * Vastusest loetakse massiiv `payload["data"]["ee"]`, kus iga kirje sisaldab `timestamp` (Unix epoch sekundites) ja `price` (`EUR/MWh`).

### Arvutused ja andmetöötlus
1. **Ajavöönd:** Kõik sisendkuupäevad (`today`, `tomorrow`, `YYYY-MM-DD`) ja väljundi ajatemplid teisendatakse alati Eesti aega (`Europe/Tallinn`).
2. **Hinna teisendamine:**
   * Andmeallikas tagastab hinna ühikus `EUR/MWh` (ilma käibemaksuta).
   * Valem: `cents_kwh_base = (eur_mwh / 10.0) * (1.0 + vat_rate)`, `cents_kwh_total = cents_kwh_base + extra_cents_kwh`
   * Lisatasu `extra_cents_kwh` sisestatakse alati samas käibemaksurežiimis nagu `include_vat` (kui `True`, siis koos KM-ga; kui `False`, siis ilma KM-ta).
   * Vaikimisi käibemaks (`DEFAULT_VAT_RATE`) on `0.24` (24%).
   * Tulemused ümardatakse 2 komakohani (`round(..., 2)`).
3. **Dünaamiline ajasamm (15 min vs 60 min):**
   * Ära eelda fikseeritud 1-tunnist sammu. Arvuta sammu pikkus dünaamiliselt kahe esimese andmepunkti vahest:
     `step_seconds = raw_items[1]["timestamp"] - raw_items[0]["timestamp"]`
   * Arvuta vajalike slottide arv: `slots_needed = max(1, round(duration_hours / (step_seconds / 3600.0)))`.
4. **Mälupuhver (In-Memory Cache):**
   * Hoia ajavahemiku päringute vastuseid sõnastikus `_PRICE_CACHE` TTL-iga **900 sekundit (15 minutit)**.
   * Puhvri võti on `f"{start_iso}_{end_iso}"`.
5. **Homsete hindade erisus:**
   * Homse päeva hinnad avaldab Nord Pool tavaliselt pärast kella **14:00** Eesti aja järgi. Kui homse kohta andmed puuduvad, tagasta viisakas selgitav staatus (`status: "no_data"`), mitte veateade (*exception*).

---

## 5. MCP tööriistade spetsifikatsioon

Server (`name="elektrihind"`) peab registreerima järgmised kolm `@mcp.tool()` funktsiooni. Kõikidele tööriistadele määratakse `annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)`, et AI-kliendid (Gemini, Claude) mõistaksid päringute ohutust ega küsiks kasutajalt iga kord kinnitust.

### 1. `get_current_electricity_price`
* **Parameetrid:**
  * `include_vat: bool = True`
  * `margin_and_grid_cents: float = 0.0` (müüja marginaal + võrgutasu senti/kWh samas käibemaksurežiimis nagu `include_vat`)
* **Väljund:** Hetkel Eestis kehtiv hind (`time`, `hour_label`, `eur_mwh_net`, `cents_kwh_base`, `cents_kwh_total`) koos metaandmetega (`region: "EE"`, `vat_included`, `extra_cents_added`).

### 2. `get_daily_electricity_prices`
* **Parameetrid:**
  * `day: str = "today"` (toetab väärtusi `"today"`, `"tomorrow"` ja `"YYYY-MM-DD"`)
  * `include_vat: bool = True`
  * `margin_and_grid_cents: float = 0.0` (samas käibemaksurežiimis nagu `include_vat`)
* **Väljund:**
  * `summary`: päeva keskmine koguhind (`average_cents_kwh`), keskmine börsihind (`average_base_cents_kwh`), odavaim ajapunkt (`min`), kalleim ajapunkt (`max`) ja andmepunktide arv (`data_points`).
  * `prices`: kogu päeva ajapunktide massiiv (`time`, `hour_label`, `eur_mwh_net`, `cents_kwh_base`, `cents_kwh_total`).

### 3. `find_cheapest_window`
* **Parameetrid:**
  * `duration_hours: float = 2.0`
  * `lookahead_hours: int = 24` (maksimaalselt 36 tundi alates jooksvast veerandtunnist)
  * `contiguous: bool = True` (`True` = libiseva akna algoritm katkematu tsükli jaoks, nt pesumasin; `False` = odavaimad üksikud slotid kokku, nt nutikas boiler/aku)
  * `include_vat: bool = True`
  * `margin_and_grid_cents: float = 0.0` (samas käibemaksurežiimis nagu `include_vat`)
* **Väljund:**
  * `contiguous=True` korral: `best_window_start`, `best_window_end`, `average_cents_kwh`, `average_base_cents_kwh` ja `slots`.
  * `contiguous=False` korral: `average_cents_kwh`, `average_base_cents_kwh` ja ajaliselt järjestatud `recommended_slots`.

---

## 6. Ikoonid ja kohandatud HTTP marsruudid

Et MCP kliendid kuvaksid serverile visuaalse ikooni nii protokolli metadata kui ka domeeni *favicon*'i kaudu:
1. **Sisseehitatud PNG ja SVG:** Hoia rohelise välgunoolega mustal taustal ikoone (nii 128x128 PNG kui ka SVG) stringina otse koodis (ei sõltu välistest failidest).
2. **MCP Metadata:** Anna `MCPServer` konstruktorile ette:
   * `Icon(src=PNG_DATA_URI, mimeType="image/png", sizes=["128x128"])` (esmane valik veebiklientidele nagu Gemini ja Claude, mis ei kuva SVG data-URI-sid)
   * `Icon(src=SVG_DATA_URI, mimeType="image/svg+xml", sizes=["any"])`
3. **Kohandatud HTTP marsruudid (`@mcp.custom_route`):**
   * `GET /icon.png`, `GET /favicon.ico`, `GET /apple-touch-icon.png` -> tagastavad `Response(content=PNG_BYTES, media_type="image/png")`
   * `GET /icon.svg` -> tagastab `Response(content=SVG_ICON, media_type="image/svg+xml")`
   * `GET /health` -> tagastab `JSONResponse({"status": "ok", "service": "elektrihind"})`

---

## 7. Majutus ja käivitamine (Railway / Render)
* **Railway:** Kasutab automaatselt faili `railway.toml` (`builder = "RAILPACK"`, `startCommand = "python elektrihind.py"`, `healthcheckPath = "/health"`).
* **Render:** Web Service, Build Command `pip install -r requirements.txt`, Start Command `python elektrihind.py`.
* **Keskkonnamuutujad:**
  * `HOST`: vaikimisi `"0.0.0.0"`
  * `PORT`: loetakse keskkonnast `int(os.getenv("PORT", "8000"))` (platvorm määrab automaatselt).
* **Avalik MCP lõpp-punkt:** `https://<teenuse-domeen>/mcp`

---

## 8. Arendusjuhised agentidele
* **Koodistiil:** Kasuta tüübivihjeid (*type hints*) kõigil funktsioonidel ja selgeid eestikeelseid *docstring*'e MCP tööriistadel (LLM kasutab neid tööriista valimiseks ja parameetrite täitmiseks).
* **Veakäsitlus:** Väldi tooreste *traceback*'ide lekkimist MCP vastustesse; tagasta sisulised veakirjeldused võtmega `{"error": "..."}`.
* **Laiendamine:** Uute tööriistade (nt `https://dashboard.elering.ee/api/system` elektrisüsteemi tootmise/tarbimise) lisamisel järgi sama mustrit: asünkroonne `httpx` päring, lühike TTL-puhver ja kompaktne eestikeelsete väljadega JSON-väljund.
