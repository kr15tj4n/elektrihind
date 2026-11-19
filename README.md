<p align="center">
  <img src="icon.png" width="96" height="96" alt="elektrihind logo" />
</p>

<h1 align="center">elektrihind — Remote MCP Server</h1>

<p align="center">
  Avalik kaug-MCP (<em>Model Context Protocol</em>) server, mis vahendab Eesti (<code>EE</code>) Nord Pooli elektri börsihindu. Server töötab üle <strong>Streamable HTTP</strong> transpordi, teisendab ajad Eesti ajavööndisse (<code>Europe/Tallinn</code>) ning arvutab käibemaksuga (<code>24%</code>) ja valikulise võrgutasuga lõpphinna (<code>senti/kWh</code>).
</p>

---

## Tööriistad (MCP Tools)

* **`get_current_electricity_price`** — tagastab hetkel Eestis kehtiva elektri börsihinna.
* **`get_daily_electricity_prices`** — tagastab kogu päeva (`today`, `tomorrow` või `YYYY-MM-DD`) hinnad, keskmise, miinimumi ja maksimumi. *(Homse päeva hinnad avaldatakse tavaliselt pärast kella 14:00).*
* **`find_cheapest_window`** — leiab eelseisvast ajavahemikust odavaima tarbimisakna (toetab nii katkematut järjestikust tsüklit kui ka hajutatud odavaimaid tunde/veerandtunde).

---

## Lokaalne käivitamine

1. **Klooni repositoorium ja loo virtuaalkeskkond:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

2. **Paigalda sõltuvused:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Käivita server:**
   ```bash
   python elektrihind.py
   ```
   * MCP lõpp-punkt: `http://localhost:8000/mcp`
   * Tervisekontroll: `http://localhost:8000/health`
   * Ikoon: `http://localhost:8000/favicon.ico`

---

## Paigaldamine Railway-sse (Soovitatav)

Projekt sisaldab valmis `railway.toml` seadistusfaili, mis määrab Railpack ehitaja, käivituskäsu ja `/health` tervisekontrolli automaatselt.

1. Laadi projekti failid (`elektrihind.py`, `requirements.txt`, `railway.toml`, `Procfile`, `icon.png`, `AGENTS.md`, `README.md`) GitHubi repositooriumisse nimega `elektrihind`.
2. Ava [Railway](https://railway.com/) ja vali oma projektis **+ New -> GitHub Repo** (või loo uus projekt).
3. Vali repositoorium — Railway tuvastab `railway.toml` faili ja käivitab teenuse automaatselt ilma käsitsi seadistamiseta.
4. Ava teenuse vaates **Settings -> Networking -> Public Networking** ja klõpsa **Generate Domain**.
5. Kontrolli brauseris aadressi `https://<sinu-domeen>.up.railway.app/health`.

---

## Paigaldamine Renderisse (Alternatiiv)

1. Ava [Render Dashboard](https://dashboard.render.com/) ja vali **New -> Web Service**.
2. Ühenda oma repositoorium ja määra järgmised seaded:
   * **Runtime:** `Python 3`
   * **Build Command:** `pip install -r requirements.txt`
   * **Start Command:** `python elektrihind.py`
3. Keskkonnamuutujaid pole vaja lisada (`PORT` määratakse automaatselt).

---

## Ühendamine AI-klientidega (Gemini, Claude jne)

Lisa kliendi MCP-serverite seadetesse uus kaugserver:

* **Nimi:** `elektrihind`
* **Transport / Tüüp:** `Streamable HTTP` (Remote MCP)
* **Server URL:** `https://<sinu-domeen>.up.railway.app/mcp`
* **Autentimine:** Puudub (*None*)
