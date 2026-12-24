# Backroad Route Finder

A route planner that, by default, keeps you on the backroads: it works to keep the time spent on main roads (freeways, US routes, major state routes) as low as it can, crossing or briefly using them only where that leads to a better backroad path.

It routes on its own road graph, built from OpenStreetMap. Each minute on a main road counts several times over (8× by default; the slider goes from "Balanced" 3× to "Max" 25× and beyond), so a main road is used only where every way around it is that many times slower. Every route is shown next to the plain fastest route, with the time on main roads for both. Times include turns, traffic signals and stop signs (mapped in OpenStreetMap, or implied where a smaller road meets a bigger one), which is what makes a backroads time realistic: those routes turn and stop far more often.

Any US state (or the whole US) and any other country can be downloaded and built from the Map data screen. See [TODO.md](TODO.md) for what the whole US still needs, and for other engines worth trying.

## Running it

```bash
scripts/run.sh            # starts the server (creates .venv the first time)
scripts/login.sh          # a login link for the owner
```

The map data: the owner opens **Admin → Map data**, ticks any US states (or the whole country) or other countries, and presses **Download and build**. The server downloads the extracts from Geofabrik and builds each into a map of its own; nothing already built is built again.

Every built map is used at once, with no map "in use" to pick: each route opens the smallest map with roads near all its points (`app/routing/maps.py`), the first time one needs it, and closes maps left unused (`routing.open_maps`, `routing.map_idle_minutes`). A trip that crosses from one area into another (Ohio to Michigan, Jordan to Israel) gets a map joined from those areas, plus any downloaded area bordering them inside the trip's box, built in the background the first time someone plans it (`routing.join_max_mb` caps its size); the other engines answer meanwhile, and the planner page plans the trip again once the join is ready. The owner can also join ticked areas by hand. Nothing is ever downloaded except by the owner. A point on no map at all is planned by the other engines alone (the Sources switch *Off our map, ask the other engines*). Building needs osmium, once:

```bash
.venv/bin/pip install -r app/requirements-build.txt
```

The same from the shell:

```bash
scripts/run.sh manage fetch-osm --state ohio --state indiana
scripts/run.sh manage build-graph --state ohio --state indiana   # writes mapdata/indiana_ohio.graph/
```

Everything lives in `~/.config/backroad-route-finder/mapdata/`, beside `control.db` and `instances/` and outside every instance, so backups leave it out and every instance plans on the same maps. Each map has `<name>.json` beside it naming the areas it holds. At start, a downloaded area with no map of its own (one built only into a joined map) is built on its own in the background.

### Maps stay on disk

A map is a directory of arrays (`<region>.graph/`), read through memory maps rather than loaded, so the server opens it in a fraction of a second and holds only the roads the routes in hand are using. Each route is searched in a corridor round its points, which widens if the way round needs it. On Ohio the server's own memory stays around 300 MB, where it used to be about 1.7 GB. Routes take 0.3–4 s, and about twice that with five alternatives.

Building streams too: node locations go through an on-disk osmium index, and the big sorts and joins work a bucket at a time within `routing.build_memory_mb` (512 MB by default; `--memory-mb` on the command line). Ohio builds in about 2½ minutes with a peak footprint near 580 MB, where it used to need 1.1 GB. The finished map is about 1.4× the extract on disk (Ohio: 330 MB → 430 MB), and building needs about 5× the extract free while it runs. So the whole US (about 15 GB as a map) can be built and served on a machine with 4 GB of RAM, given the disk.

A map from before this format (`<region>.npz`) is converted the first time the server starts, or by hand with `scripts/run.sh manage convert-graph`. The Docker image has osmium compiled in (a build stage of its own in `docker/Dockerfile`), so the Map data screen works there too.

### Google's map and place search

Whoever has a Google key, their own or the owner's shared one (Settings), gets Google's map in the planner and Google's place search by default. The key's Cloud project needs the **Map Tiles API** and **Places API (New)** switched on beside the Routes API. This server asks Google, so the key never reaches a browser, and nothing of Google's is stored here (`app/routing/google_tiles.py`, `app/routes/google_map.py`, `app/routing/geocode.py`). Without a key, or when Google refuses or finds nothing, the open map and `routing.geocoder_url` stand in. **Map and place search** in the planner's map settings picks another; a choice of *Map from this server* made before Google's map came is kept.

Navigate, Live and offline downloads never draw Google's map: its terms forbid keeping its tiles and limit its use while driving, and those maps turn and tilt.

### The map from this server (optional)

Without Google's, everyone sees the public map servers' map (OpenStreetMap's tiles, or OpenFreeMap's for English names). Anyone can pick **Map from this server** in the planner's map settings instead: the same map drawn from this server's own tiles, so the page loads nothing from other sites.

The owner's server cuts those tiles when the `pmtiles` command is installed ([go-pmtiles](https://github.com/protomaps/go-pmtiles); `brew install pmtiles` locally, built into the Docker image) and `routing.tiles_enabled` is on. Each downloaded area's tiles are cut out of [Protomaps](https://protomaps.com)' daily planet build, reading only the parts that area needs, after its map is built. Ohio takes about 25 s and 480 MB, the zoomed-out world 45 MB, and the fonts 14 MB, once. The Map data screen shows them and can cut them again or delete them (`scripts/run.sh manage build-tiles --state=ohio` by hand). They live in `<app dir>/mapdata/` beside the maps, outside backups, and are served at `/tiles/`. Until the owner cuts any, it cannot be picked.

Settings are in `config/config.yaml` under `routing:` (region, default penalty, whether secondary roads count as main, place search), editable from the Settings screen.

## Other routing engines

Beside its own router, the planner can ask other engines (the **Sources** card): Valhalla and OSRM (free public servers, no key), and OpenRouteService, GraphHopper, TomTom, HERE, Mapbox and Google (API keys). Each is asked for its own "avoid main roads" route and its alternatives; every route is then laid on our map and scored the same way (time, plus main-road minutes × the penalty), so **Use the best route** picks the winner whoever planned it, and **Show every route** lists them all, best first.

- **API keys:** everyone has a **Settings** screen whose first card, *Routing engines and API keys*, holds their own keys. The owner also has *Shared keys for everyone* (in every instance, and in control), and chooses per engine whether users may use the shared key or must bring their own (one click sets it for every engine); the shared keys live in config.yaml's `provider_keys` and the policy in `control.db`, so both are the whole server's. Someone's own key always wins over the shared one. Own keys are stored encrypted in their instance's database under that instance's own key, re-sealed on key rotation, and never shown again; each row has a **Test** button.
- **Addresses** (free and self-hosted engines) and the timeout: `providers:` in `config/config.yaml`.
- Answers are cached for 15 minutes, so moving the slider does not spend a free tier's quota.
- Code: `app/routing/providers/` (one module per engine), `app/routing/match.py` (lays a route on our map), `app/routing/sources.py` (asks them all and combines).

## How it works

- `app/routing/`: the router. `osm_parse.py` and `build_stream.py` turn the extract into arrays on disk (`mapdata/ohio.graph/`, see `disk.py`). `graph.py` maps them. `grid.py` is the spatial index (roads near a point, a route's corridor). `costs.py` weights each road for a request. `turns.py` prices every turn. `search.py` runs scipy's Dijkstra over the turns. `summarize.py` works out the main-road share and the roads used. `maneuvers.py` reads roundabouts, ramps, merges and forks off the map, and `steps.py` turns the line into turn-by-turn steps.
- `app/routes/planner.py` and `saved_routes.py`: the API (see `config/api.md`).
- `static/js/planner.js`, `map.js` (Leaflet, vendored), `export.js`, `saved_routes.js`, `account_data.js`: the screens. `navigate.js`, `gps.js` and `compass.js` drive a route; `offline.js`, `offline_tiles.js` and `static/sw.js` keep it for offline use.

## Driving

- **Turn by turn** (*Navigate*, on a planned or saved route): follows the phone's GPS, says each turn ahead (half a mile, 500 ft, now; a highway exit also at 1¼ miles), shows the distance and time left, and replans from where you are when you leave the route. It needs the page on HTTPS (the Cloudflare Tunnel) for the GPS.
- **Live** (the first screen): no planning or saving. Type or paste a target (an address, `lat, long`, a Google Maps or Apple Maps link, short links included) or tap the map, and every route the planner's options give is planned from where you are, shown side by side and on the map. Tap one to switch at once, or just drive onto it: Live follows whichever one you are on. Our own router refreshes the routes every minute; other engines (which use up their quotas) only when the target or options change, when you leave every route, or on Refresh. On Android, sharing a place from Google Maps to the installed app opens Live with it as the target.
- **Maneuvers from the map:** roundabouts ("take the second exit"), ramps with their exit number and signs ("Take exit 12A toward SR 37, Delaware"), merges and forks, from OpenStreetMap's `junction=roundabout`, `*_link` roads, `motorway_junction` exit numbers and `destination` signs. Maps built before format 5 have no roundabouts or exit numbers until they are rebuilt on the Map data screen; ramps, merges and forks work on them.
- **Heading:** moving, the GPS course; stopped or slow, the phone's compass (iOS asks the first time). Heading-up keeps the road ahead at the top.
- **Full screen** (the button on the map): the map fills the screen, upright or on its side, with the turn card and controls floating over it. An iPhone's Safari keeps its own bars; *Add to Home Screen* opens the app without them.
- **3D drive view:** two fingers turn and tilt the map (right-drag with a mouse). The compass button switches between the direction of travel up and north up, which is locked. *Map options* sets what happens after the map is moved by hand: stay until *Recenter*, go back to the car after 10 seconds, or keep following at that angle. Each account keeps its own choice.

## Offline

- **Download for offline** (the cloud button on the planner, on Navigate, or a saved route's menu) keeps the route and the map along it on the phone, so Navigate keeps working with no signal. Each download starts from a 1 km wide strip at street detail, and both can be changed for that download; the dialog estimates the size first.
- The map kept is OpenFreeMap's vector map (Google's and OpenStreetMap's own tile servers forbid fetching ahead), or this server's own tiles with *Map from this server* picked, one zoom deeper and with no third party's limits. With no signal, Navigate switches to it by itself and back when the signal returns.
- Opened with no connection, the app shows the *Offline downloads* list and Navigate only. Rerouting needs a connection; until it is back, Navigate says so and carries on along the route.
- Downloads live in the browser's storage (the service worker `static/sw.js` and IndexedDB). The browser may clear them when space runs low unless the app is added to the home screen. Signing out deletes them.

## Alternatives, exports and your data

- **Alternative routes:** the planner offers up to `routing.alternatives` routes (5 by default; *Routes to offer* on the result card), best first. Our router finds alternatives by counting the roads it already used 1.4× over and searching again, and keeps a route only if it shares under 70% of its length with the ones kept and scores within 1.5× of the best. Hover a route in the list to see it on the map, or click a line to pick it. Plans are cached on the server (15 min) and in the browser (the last 20), so going back to a request is instant, with the route you picked. A saved route remembers which alternative was picked.
- **Exports** (the *Export* menu): GPX track, GPX route (a shaping point every km, for Garmin and TomTom units that want a route), Garmin course (TCX), TomTom itinerary (ITN), KML (Google Earth, My Maps), GeoJSON, CSV, a Google Maps link (up to 9 points along the way; Google plans between them), an Apple Maps link (start and end only), and *Share…*, which hands the GPX track to another app through the phone's share sheet.
- **Your data** (Settings): one JSON file with your saved routes, planner defaults, shortcuts and themes, to download, or to load into this or another account (`GET /api/account/export`, `POST /api/account/import`). Loading skips routes you already have. API keys are left out.

Built from the python-webserver template: sign-in by login link, optional two-factor, everything stored encrypted in one SQLite file.
