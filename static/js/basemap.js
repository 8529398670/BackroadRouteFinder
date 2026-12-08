// The picture under every map (the planner's, Navigate's): one of two.
//
// - "local": OpenStreetMap's own raster tiles, names in the local script only.
// - "english": OpenFreeMap's vector tiles drawn in the browser by MapLibre
//   (static/vendor/maplibre/), whose "liberty" style puts each name's Latin
//   form (the English name where OpenStreetMap has one, else a
//   transliteration) above the local one, so Arabic, Hebrew or Cyrillic
//   places can still be read.
//
// The vector map is not a Leaflet pane: Navigate turns its map with
// leaflet-rotate, which rotates the panes by CSS, and a canvas the size of
// the map turned that way leaves corners bare. So MapLibre draws on its own
// unturned canvas under all of Leaflet's panes, told the same center, zoom
// and bearing whenever the Leaflet map moves (VectorLayer below).
//
// The choice is the user's (PlannerPrefs.map_labels); planner.js calls
// Basemap.set once it has the prefs and again when the switch is flipped.
// With no signal, Navigate overrides it (watchOffline): the vector map is the
// one an offline download keeps (offline.js, sw.js), and the person's own
// choice comes back with the signal.
// MapLibre is about 1.4 MB, so it is loaded only the first time it is needed.
//
// Where the picture comes from is the user's too (PlannerPrefs.map_source):
// "public" is the two above; "self" is this server's own map tiles
// (app/routes/tiles.py), Protomaps' vector tiles drawn by MapLibre with
// Protomaps' style (static/vendor/protomaps/basemaps.js), for both label
// choices, so nothing comes from another site. "self" is offered only once
// the owner has cut tiles (/tiles/tiles.json answers); until then, or when
// it stops answering, the public map is shown.
const Basemap = {
  labels: "local",
  source: "public",
  override: null,
  // Navigating an offline download: the source its tiles were kept from.
  offlineSource: null,
  // /tiles/tiles.json once it has answered (version, maxzoom), else null.
  selfInfo: null,
  selfChecked: null,
  maps: [],
  listeners: [],
  loading: null,
  LIBERTY: "https://tiles.openfreemap.org/styles/liberty",
  // Raster tiles failing this many times within ERROR_WINDOW_MS while
  // watching is taken as no signal (navigator.onLine stays true on a phone
  // with bars but no data).
  ERROR_LIMIT: 3,
  ERROR_WINDOW_MS: 10000,
  watching: false,
  errors: [],

  effective() {
    const source = ( this.override && this.offlineSource ) || this.source;
    return {
      labels: this.override || this.labels,
      source: source === "self" && this.selfInfo ? "self" : "public",
    };
  },

  // Whether this server has map tiles to offer; asked once per page.
  checkSelf() {
    if ( !this.selfChecked ) {
      this.selfChecked = fetch( "/tiles/tiles.json" , { credentials: "same-origin" } )
        .then( ( response ) => ( response.ok ? response.json() : null ) )
        .catch( () => null )
        .then( ( info ) => {
          this.selfInfo = info && info.version ? info : null;
          if ( this.selfInfo ) this.changed();
          return this.selfInfo;
        } );
    }
    return this.selfChecked;
  },

  setSource( source ) {
    const want = source === "self" ? "self" : "public";
    if ( want === this.source ) return;
    this.source = want;
    if ( want === "self" ) this.checkSelf();
    this.changed();
  },

  // "english" forces the vector map whatever the person chose; null gives
  // their choice back.
  setOverride( value ) {
    if ( value === this.override ) return;
    this.override = value;
    this.changed();
  },

  // Navigate, while driving: switch to the downloaded map when the signal goes.
  // source: the one an offline download kept its tiles from, if driving one.
  watchOffline( on , source ) {
    this.offlineSource = on && source ? source : null;
    if ( !this.offlineHandlers ) {
      this.offlineHandlers = {
        offline: () => { if ( this.watching ) this.goOffline(); },
        online: () => { if ( this.watching ) { this.errors = []; this.setOverride( null ); } },
      };
      window.addEventListener( "offline" , this.offlineHandlers.offline );
      window.addEventListener( "online" , this.offlineHandlers.online );
    }
    this.watching = Boolean( on );
    if ( !on ) {
      this.errors = [];
      this.setOverride( null );
      return;
    }
    if ( !navigator.onLine ) this.goOffline();
  },

  goOffline() {
    if ( this.override === "english" ) return;
    const before = this.effective();
    this.setOverride( "english" );
    const after = this.effective();
    if ( before.labels !== after.labels || before.source !== after.source ) Dom.toast( I18n.get( "navigate.offline_map" ) , "ok" );
  },

  tileFailed() {
    if ( !this.watching || this.override ) return;
    const now = Date.now();
    this.errors = this.errors.filter( ( at ) => now - at < this.ERROR_WINDOW_MS ).concat( now );
    if ( this.errors.length >= this.ERROR_LIMIT ) this.goOffline();
  },

  // Put the current picture under map; it follows later Basemap.set calls.
  add( map ) {
    const entry = { map: map , layer: null , shown: null };
    this.maps.push( entry );
    this.apply( entry );
  },

  set( labels ) {
    const want = labels === "english" ? "english" : "local";
    if ( want === this.labels ) return;
    this.labels = want;
    this.changed();
  },

  // The picture changed: every Leaflet map follows, and so does anyone
  // listening (Navigate's drive view, a MapLibre map of its own).
  changed() {
    this.maps.forEach( ( entry ) => this.apply( entry ) );
    this.listeners.forEach( ( fn ) => fn() );
  },

  listen( fn ) {
    this.listeners.push( fn );
  },

  // A MapLibre style for a map of its own (Navigate's drive view), which
  // tilts, so it cannot be Leaflet's: always vector, as the raster tiles are
  // not MapLibre's to fetch (the CSP's connect-src). The key says which one
  // it is, so a listener can tell whether anything changed.
  glKey() {
    const want = this.effective();
    return want.source + ":" + want.labels;
  },

  async glStyle() {
    await this.loadMapLibre();
    const want = this.effective();
    if ( want.source === "self" ) return this.selfStyle( want.labels );
    if ( want.labels === "english" ) return this.LIBERTY;
    // "local" on the public map: OpenFreeMap's style with each name as the
    // map's own data has it, as the raster map shows them.
    if ( !this.libertyLocal ) {
      this.libertyLocal = fetch( this.LIBERTY )
        .then( ( response ) => {
          if ( !response.ok ) throw new Error( response.statusText );
          return response.json();
        } )
        .then( ( style ) => Object.assign( {} , style , { layers: style.layers.map( ( layer ) => this.libertyNames( layer ) ) } ) )
        .catch( ( error ) => { this.libertyLocal = null; throw error; } );
    }
    return this.libertyLocal;
  },

  // Liberty puts the Latin name above the local one; "local" wants the plain
  // name only. Road numbers (ref) stay as they are.
  libertyNames( layer ) {
    const field = layer.layout && layer.layout[ "text-field" ];
    if ( !field ) return layer;
    const text = JSON.stringify( field );
    if ( text.includes( "\"ref\"" ) || !( text.includes( "name:latin" ) || text.includes( "name_en" ) || text.includes( "name:en" ) ) ) return layer;
    return Object.assign( {} , layer , { layout: Object.assign( {} , layer.layout , { "text-field": [ "coalesce" , [ "get" , "name" ] , [ "get" , "name:latin" ] ] } ) } );
  },

  async apply( entry ) {
    const want = this.effective();
    const key = want.source + ":" + want.labels;
    if ( entry.shown === key ) return;
    let layer;
    if ( want.source === "self" || want.labels === "english" ) {
      try {
        await this.loadMapLibre();
      } catch ( error ) {
        App.showError( I18n.get( "plan.map_labels_failed" ) );
        return;
      }
      const now = this.effective();
      if ( now.source + ":" + now.labels !== key ) return;
      layer = want.source === "self"
        ? new this.VectorLayer( { style: this.selfStyle( want.labels ) , attribution: I18n.get( "plan.map_attribution_self" ) } )
        : new this.VectorLayer( {
          style: this.LIBERTY,
          attribution: I18n.get( "plan.map_attribution_english" ),
        } );
      if ( want.source === "self" ) layer.on( "tileerror" , () => this.tileFailed() );
    } else {
      layer = L.tileLayer( "https://tile.openstreetmap.org/{z}/{x}/{y}.png" , {
        maxZoom: 19,
        // The app's own pages send no Referer off-site (Referrer-Policy:
        // same-origin), but OpenStreetMap's tile servers block requests that
        // carry none. The tiles alone send the site's origin, never a path.
        referrerPolicy: "strict-origin-when-cross-origin",
        // The page sends Cross-Origin-Embedder-Policy: require-corp, so an
        // image from another site loads only as a CORS request (OpenStreetMap
        // answers access-control-allow-origin: *); a plain <img> is blocked.
        crossOrigin: "anonymous",
        attribution: I18n.get( "plan.map_attribution" ),
      } );
      layer.on( "tileerror" , () => this.tileFailed() );
    }
    if ( entry.layer ) entry.map.removeLayer( entry.layer );
    entry.layer = layer;
    entry.shown = key;
    layer.addTo( entry.map );
    // Below the routes and pins, which live in their own layer groups.
    if ( layer.bringToBack ) layer.bringToBack();
  },

  loadMapLibre() {
    if ( !this.loading ) {
      const script = ( src ) => new Promise( ( resolve , reject ) => {
        const tag = document.createElement( "script" );
        tag.src = src;
        tag.onload = resolve;
        tag.onerror = reject;
        document.head.appendChild( tag );
      } );
      const css = document.createElement( "link" );
      css.rel = "stylesheet";
      css.href = "/vendor/maplibre/maplibre-gl.css";
      document.head.appendChild( css );
      this.loading = Promise.all( [ script( "/vendor/maplibre/maplibre-gl-csp.js" ) , script( "/vendor/protomaps/basemaps.js" ) ] )
        .then( () => {
          // The CSP build: the worker is a file of ours, not a blob.
          maplibregl.setWorkerUrl( "/vendor/maplibre/maplibre-gl-csp-worker.js" );
          this.VectorLayer = this.vectorLayerClass();
        } )
        .catch( ( error ) => { this.loading = null; throw error; } );
    }
    return this.loading;
  },

  // This server's map: Protomaps' "light" style over /tiles/. Tile URLs carry
  // the tile set's version, so a new cut is fetched afresh (the service
  // worker keeps downloaded tiles without it: sw.js).
  selfStyle( labels ) {
    const origin = window.location.origin;
    const info = this.selfInfo || { version: "0" , maxzoom: 15 };
    let layers = basemaps.layers( "protomaps" , basemaps.namedFlavor( "light" ) , { lang: "en" } );
    if ( labels !== "english" ) layers = layers.map( ( layer ) => this.localNames( layer ) );
    return {
      version: 8,
      glyphs: origin + "/tiles/fonts/{fontstack}/{range}.pbf",
      sprite: origin + "/tiles/sprites/v4/light",
      sources: {
        protomaps: {
          type: "vector",
          tiles: [ origin + "/tiles/{z}/{x}/{y}.mvt?v=" + encodeURIComponent( info.version ) ],
          minzoom: 0,
          maxzoom: info.maxzoom || 15,
          attribution: I18n.get( "plan.map_attribution_self" ),
        },
      },
      layers: layers,
    };
  },

  // "local": each name as the map's own data has it, with no English line.
  // Protomaps' label expressions pick name:en and the local script apart;
  // every part of one that reads name:en (and is not a road number, ref) is
  // swapped for the plain name.
  localNames( layer ) {
    if ( !layer.layout || !layer.layout[ "text-field" ] ) return layer;
    const swap = ( expr ) => {
      if ( !Array.isArray( expr ) ) return expr;
      const text = JSON.stringify( expr );
      if ( text.includes( "\"name:en\"" ) && !text.includes( "\"ref" ) ) return [ "coalesce" , [ "get" , "name" ] , [ "get" , "pgf:name" ] ];
      return expr.map( swap );
    };
    return Object.assign( {} , layer , { layout: Object.assign( {} , layer.layout , { "text-field": swap( layer.layout[ "text-field" ] ) } ) } );
  },

  // A Leaflet layer that is a MapLibre map behind the Leaflet one.
  vectorLayerClass() {
    return L.Layer.extend( {
      initialize( options ) {
        L.setOptions( this , options );
      },

      getAttribution() {
        return this.options.attribution;
      },

      onAdd( map ) {
        const box = L.DomUtil.create( "div" , "basemap-vector" );
        // Under Leaflet's panes (z-index 400 up), which draw the routes and pins.
        Object.assign( box.style , { position: "absolute" , inset: "0" , zIndex: "0" , pointerEvents: "none" } );
        map.getContainer().insertBefore( box , map.getContainer().firstChild );
        this.box = box;
        this.gl = new maplibregl.Map( Object.assign( { container: box , style: this.options.style ,
          interactive: false , attributionControl: false , fadeDuration: 0 } , this.view() ) );
        // A tile that would not load (no signal): Basemap.tileFailed counts them.
        this.gl.on( "error" , ( event ) => { if ( event && event.tile ) this.fire( "tileerror" ); } );
        map.on( "move zoom rotate viewreset" , this.sync , this );
        map.on( "zoomanim" , this.zoomTo , this );
        map.on( "resize" , this.resize , this );
      },

      onRemove( map ) {
        map.off( "move zoom rotate viewreset" , this.sync , this );
        map.off( "zoomanim" , this.zoomTo , this );
        map.off( "resize" , this.resize , this );
        this.gl.remove();
        this.box.remove();
      },

      // MapLibre's tiles are 512px to Leaflet's 256: one zoom level apart.
      // leaflet-rotate turns the map clockwise by its bearing; MapLibre's
      // bearing is the compass direction at the top, the other way round.
      view( center , zoom ) {
        const map = this._map;
        const at = center || map.getCenter();
        const bearing = typeof map.getBearing === "function" ? map.getBearing() : 0;
        return { center: [ at.lng , at.lat ] , zoom: ( zoom === undefined ? map.getZoom() : zoom ) - 1 , bearing: -bearing };
      },

      sync() {
        this.gl.jumpTo( this.view() );
      },

      // A zoom animation: go straight to where it ends.
      zoomTo( event ) {
        this.gl.jumpTo( this.view( event.center , event.zoom ) );
      },

      resize() {
        this.gl.resize();
        this.sync();
      },
    } );
  },
};
