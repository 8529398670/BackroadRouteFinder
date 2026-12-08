# TODO

## Expand from Ohio to the whole USA
Done: maps live on disk (memory-mapped, searched in a corridor per route) and build in bounded memory (`routing.build_memory_mb`), so the US fits a 4 GB machine. Next:
- Build the whole US once on the target machine and time it (Ohio: 2½ min at 512 MB; expect hours for the US, and about 60 GB free disk while it runs).
- Long trips: a cross-country corridor reads millions of roads. A coarse first pass on main roads only (or contraction of the backroads between junctions) would bound it.
- Give place search the new area (it already uses the graph's bounding box).

## Other routing engines
Done: Valhalla, OSRM, OpenRouteService, GraphHopper, TomTom, HERE, Mapbox and Google can be asked beside our own router (app/routing/providers/), each route measured on our map and scored the same way. Next:
- Stadia Maps (hosted Valhalla with a key, more options than the public server).
- Use other engines' routes as hints for ours (e.g. a corridor), not only as competitors.
- Self-host GraphHopper with a backroads custom model, so it is not limited by a free tier.

### Notes from before, on each engine
- **GraphHopper**, self-hosted (Java): "custom models" can change `priority` by `road_class` per request (`motorway`, `trunk`, `primary` x0.1), with CH turned off for flexible mode. Fast, turn-by-turn, multi-state. Runs as a second container/process.
- **Valhalla**, self-hosted: `costing_options.auto.use_highways` (0-1), `use_tolls`, `use_tracks`, `use_living_streets`. `use_highways` covers only freeways, so US/state routes need more (e.g. its `exclude_polygons`, or a custom costing build).
- **OSRM** with a custom Lua profile: very fast, but the weights are fixed when the graph is built, so the "how hard to avoid" slider means one graph per setting.
- **Public demo servers** (valhalla1.openstreetmap.de, router.project-osrm.org): no setup, but rate limits, no uptime promise, and only their default options.
- **OpenRouteService** (hosted, free key): `avoid_features` (highways, tollways, ferries) and avoid polygons.
- **HERE Routing v8**: `avoid[features]`, `avoid[areas]`, `avoid[segments]` per request.
- **Google Directions**: only `avoid=highways|tolls|ferries`, which leaves US and state routes in play. Not enough on its own.

## Routing quality
- Turn costs are in (app/routing/turns.py): angle, traffic signals, mapped and implied stop signs. Next:
  - mapped turn restrictions (OSM `type=restriction` relations: no_left_turn, only_straight_on, ...), which the edge-based graph can now forbid;
  - tune the seconds against real drives (record a few GPS traces, compare);
  - only ~28k stop signs are mapped in Ohio, so most stops are inferred from which road is bigger; 4-way stops between equal roads get 2 s of "caution" only.
- Speed: a route reads its corridor's roads from disk and searches them (0.3–4 s across Ohio). A* or a bidirectional search inside the corridor would cut that.
- Snap a start/destination to the road it is on, not the nearest one, when a point sits between two parallel roads (driveway-aware).
- Scenic or "curvy" scoring: prefer winding roads, rivers, forests (sinuosity from the geometry, landuse from OSM).
- Turn-by-turn: done. Steps come from the drawn line and the roads it follows (`steps.py`), with roundabouts (and which exit), ramps with their exit numbers and signs, merges and forks read from the map (`maneuvers.py`). The Navigate screen speaks them, follows the GPS, reroutes and keeps going offline. Next:
  - lane guidance (OSM `turn:lanes`);
  - another engine's own maneuvers (OSRM `steps=true`, Valhalla) for a route it planned that was not nudged or locked;
  - maps built before format 5 have no roundabouts or exit numbers: rebuild them on the Map data screen.
- Avoid a road or area the user draws on the map.
- Live traffic and closures (needs a data source).

## App
- Scheduled job (`registry.register`) to re-download the extract and rebuild the graph monthly, loading the new graph without a restart.
- Send to phone: done (public link, GPX and other files, Google and Apple Maps links, the phone's share sheet). Next: a deep link into OsmAnd or Organic Maps that opens the GPX track for navigation.

## Next phase: self-hosted map tiles
Offline downloads (offline.js, sw.js) fetch OpenFreeMap's vector tiles today: the only public map whose terms allow fetching ahead (OpenStreetMap's tile servers forbid it). The next phase serves the map from the EliteDesk instead:
- A PMTiles extract (OpenMapTiles schema, e.g. a Protomaps or OpenFreeMap planet cut to the built map areas), rebuilt with the road graph, served by this app with HTTP byte ranges.
- A local copy of the liberty style, its sprites and its glyphs under `/tiles/`, so nothing on the page comes from another site; the CSP can then drop tile.openstreetmap.org and tiles.openfreemap.org.
- `basemap.js` pointed at it for both map choices (the raster "local" one drawn from the same vector tiles).
- Offline downloads read from it, with no third party's limits, and can go past zoom 14.
