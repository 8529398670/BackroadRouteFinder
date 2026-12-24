// Routes downloaded for driving with no signal: the trip itself (line, steps,
// stops) in IndexedDB, and the map along it in the service worker's tile
// cache (sw.js), only ever when the person presses Download.
//
// The map is the one the person sees: OpenFreeMap's vector map (Basemap's
// "english") on the public map servers, the only public one whose terms allow
// fetching ahead, or this server's own tiles when they picked those
// (Basemap.source "self"; no third party's limits, one zoom deeper). Never
// Google's, whose terms forbid it: with that on screen it is OpenFreeMap's. Each
// download remembers which (record.source; none means public), and Navigate
// switches to it by itself when the phone goes offline (Basemap.watchOffline). Which tiles a route
// needs is offline_tiles.js. Each download asks how wide a strip and how much
// detail, starting from DEFAULTS every time.
//
// Tiles are shared: two routes over the same roads keep one copy, and a tile
// is deleted only when no download still needs it. Signing out deletes them
// all, since a route says where someone goes.
const Offline = {
  DB: "backroads-offline",
  STORE: "downloads",
  TILES: "ofm-tiles-v1",
  OFM: "ofm-static-v1",
  STYLE: "https://tiles.openfreemap.org/styles/liberty",
  TILEJSON: "https://tiles.openfreemap.org/planet",
  TILE_KEY: "https://tiles.openfreemap.org/planet/_/",
  // This server's own tiles (sw.js keeps them in SELF_TILES under the URL
  // without its ?v=, and its tiles.json, fonts and sprites in SELF_STATIC).
  SELF_TILES: "self-tiles-v1",
  SELF_STATIC: "self-static-v1",
  SELF_FONTS: [ "Noto Sans Regular" , "Noto Sans Medium" , "Noto Sans Italic" ],
  SELF_SPRITES: [ "light.json" , "light.png" , "light@2x.json" , "light@2x.png" ],
  // The glyph ranges a map of English and other Latin-script names uses.
  GLYPH_RANGES: [ "0-255" , "256-511" , "512-767" , "768-1023" , "8192-8447" ],
  CONCURRENCY: 6,
  RETRIES: 2,
  DEFAULTS: { width_km: 1 , max_zoom: 16 , overview: true },
  WARN_SHARE: 0.8,

  running: false,
  cancelled: false,
  pending: null,
  offlineMode: false,

  supported() {
    return window.isSecureContext && "caches" in window && "indexedDB" in window && "serviceWorker" in navigator;
  },

  init( options ) {
    this.offlineMode = Boolean( options && options.offline );
    Dom.get( "offline-start" ).addEventListener( "click" , () => this.start() );
    Dom.get( "offline-cancel" ).addEventListener( "click" , () => { this.cancelled = true; } );
    [ "offline-width" , "offline-zoom" , "offline-overview" ].forEach( ( id ) => {
      Dom.get( id ).addEventListener( "input" , () => this.renderEstimate() );
    } );
    Dom.get( "offline-modal" ).addEventListener( "hide.bs.modal" , ( event ) => {
      // Closing the box does not stop a download, but say it carries on.
      if ( this.running ) Dom.toast( I18n.get( "offline.continues" ) , "ok" );
      void event;
    } );
    Dom.get( "offline-delete-all" ).addEventListener( "click" , () => this.confirmRemoveAll() );
    window.addEventListener( "nav" , ( event ) => {
      if ( event.detail.screen === "routes" ) this.renderList();
    } );
    Fresh.holdWhile( () => this.running );
    Dom.show( Dom.get( "offline-card" ) , this.supported() );
    return this.renderList();
  },

  // --- the database ------------------------------------------------------------

  db() {
    if ( !this.opening ) {
      this.opening = new Promise( ( resolve , reject ) => {
        const request = indexedDB.open( this.DB , 1 );
        request.onupgradeneeded = () => request.result.createObjectStore( this.STORE , { keyPath: "id" } );
        request.onsuccess = () => resolve( request.result );
        request.onerror = () => { this.opening = null; reject( request.error ); };
      } );
    }
    return this.opening;
  },

  async tx( mode , run ) {
    const db = await this.db();
    return new Promise( ( resolve , reject ) => {
      const transaction = db.transaction( this.STORE , mode );
      const store = transaction.objectStore( this.STORE );
      const request = run( store );
      transaction.oncomplete = () => resolve( request ? request.result : undefined );
      transaction.onerror = () => reject( transaction.error );
    } );
  },

  async all() {
    if ( !this.supported() ) return [];
    try {
      const rows = await this.tx( "readonly" , ( store ) => store.getAll() );
      return ( rows || [] ).sort( ( a , b ) => ( b.created_at || "" ).localeCompare( a.created_at || "" ) );
    } catch ( error ) {
      return [];
    }
  },

  get( id ) {
    return this.tx( "readonly" , ( store ) => store.get( id ) );
  },

  put( record ) {
    return this.tx( "readwrite" , ( store ) => store.put( record ) );
  },

  async hasAny() {
    return ( await this.all() ).length > 0;
  },

  async forSaved( savedId ) {
    return ( await this.all() ).find( ( record ) => record.saved_id === savedId ) || null;
  },

  // The map a download now would keep: the one on screen.
  sourceNow() {
    return typeof Basemap !== "undefined" && Basemap.effective().source === "self" ? "self" : "public";
  },

  tilesCache( source ) {
    return source === "self" ? this.SELF_TILES : this.TILES;
  },

  // One download per saved route; a route from the planner by its line.
  idFor( trip , savedId ) {
    if ( savedId ) return "saved:" + savedId;
    const line = Geo.flatten( trip.route.runs );
    let hash = 0;
    const text = line.map( ( p ) => p[ 0 ].toFixed( 4 ) + "," + p[ 1 ].toFixed( 4 ) ).join( ";" );
    for ( let i = 0 ; i < text.length ; i++ ) hash = ( hash * 31 + text.charCodeAt( i ) ) | 0;
    return "trip:" + ( hash >>> 0 ).toString( 36 );
  },

  // --- the dialog --------------------------------------------------------------

  // Ask how much to download for this trip (Planner.navigation's shape).
  open( trip , options ) {
    if ( !trip ) return;
    if ( !this.supported() ) {
      Dom.toast( I18n.get( "offline.unsupported" ) , "error" );
      return;
    }
    if ( this.running ) {
      bootstrap.Modal.getOrCreateInstance( Dom.get( "offline-modal" ) ).show();
      return;
    }
    const savedId = options && options.savedId ? options.savedId : null;
    this.pending = { trip: trip , savedId: savedId , line: Geo.flatten( trip.route.runs ) , source: this.sourceNow() };
    Dom.get( "offline-width" ).value = String( this.DEFAULTS.width_km );
    Dom.get( "offline-zoom" ).value = String( this.DEFAULTS.max_zoom );
    Dom.get( "offline-overview" ).checked = this.DEFAULTS.overview;
    Dom.text( Dom.get( "offline-route-name" ) , trip.title || "" );
    this.setBusy( false );
    Dom.show( Dom.get( "offline-progress-box" ) , false );
    Dom.text( Dom.get( "offline-status" ) , "" );
    this.renderEstimate();
    bootstrap.Modal.getOrCreateInstance( Dom.get( "offline-modal" ) ).show();
  },

  settings() {
    const width = Math.min( 5 , Math.max( 0.2 , Number( Dom.get( "offline-width" ).value ) || this.DEFAULTS.width_km ) );
    const zoom = Math.min( 16 , Math.max( 12 , Number( Dom.get( "offline-zoom" ).value ) || this.DEFAULTS.max_zoom ) );
    const settings = { width_m: Math.round( width * 1000 ) , max_zoom: zoom , overview: Dom.get( "offline-overview" ).checked };
    return this.forSource( settings , this.pending ? this.pending.source : "public" );
  },

  // What OfflineTiles.plan needs to know about the map's own tiles.
  forSource( settings , source ) {
    return source === "self"
      ? Object.assign( {} , settings , { vector_max_z: 15 , raster: false } )
      : Object.assign( {} , settings , { vector_max_z: 14 , raster: true } );
  },

  async renderEstimate() {
    if ( !this.pending || this.running ) return;
    const plan = OfflineTiles.plan( this.pending.line , this.settings() );
    const estimate = OfflineTiles.estimate( plan );
    this.pending.plan = plan;
    const tooMany = estimate.tiles > OfflineTiles.MAX_TILES;
    Dom.text( Dom.get( "offline-estimate" ) , Format.fill( "offline.estimate" , { tiles: estimate.tiles.toLocaleString() , size: this.bytes( estimate.bytes ) } ) );
    let note = tooMany ? I18n.get( "offline.too_many" ) : "";
    let warn = tooMany;
    if ( navigator.storage && navigator.storage.estimate ) {
      try {
        const room = await navigator.storage.estimate();
        const free = ( room.quota || 0 ) - ( room.usage || 0 );
        if ( !tooMany && room.quota && estimate.bytes > free * this.WARN_SHARE ) {
          note = I18n.get( "offline.quota" );
          warn = true;
        }
        Dom.text( Dom.get( "offline-storage" ) , Format.fill( "offline.storage" , { used: this.bytes( room.usage || 0 ) , quota: this.bytes( room.quota || 0 ) } ) );
      } catch ( error ) { /* no estimate: say nothing */ }
    }
    const box = Dom.get( "offline-warning" );
    Dom.text( box , note );
    Dom.show( box , note !== "" );
    Dom.get( "offline-start" ).disabled = tooMany || !navigator.onLine;
    void warn;
  },

  setBusy( busy ) {
    [ "offline-width" , "offline-zoom" , "offline-overview" ].forEach( ( id ) => { Dom.get( id ).disabled = busy; } );
    Dom.show( Dom.get( "offline-start" ) , !busy );
    Dom.show( Dom.get( "offline-cancel" ) , busy );
  },

  bytes( n ) {
    if ( n < 1024 * 1024 ) return Math.max( 1 , Math.round( n / 1024 ) ) + " KB";
    if ( n < 1024 * 1024 * 1024 ) return ( n / 1024 / 1024 ).toFixed( n < 10 * 1024 * 1024 ? 1 : 0 ) + " MB";
    return ( n / 1024 / 1024 / 1024 ).toFixed( 1 ) + " GB";
  },

  // --- downloading -------------------------------------------------------------

  async start() {
    if ( !this.pending || this.running ) return;
    const pending = this.pending;
    const settings = this.settings();
    const plan = pending.plan || OfflineTiles.plan( pending.line , settings );
    const record = {
      id: this.idFor( pending.trip , pending.savedId ),
      title: pending.trip.title || "",
      saved_id: pending.savedId,
      created_at: new Date().toISOString(),
      trip: pending.trip,
      source: pending.source || "public",
      settings: settings,
      tiles: [],
      raster: plan.raster,
      bytes: 0,
      status: "partial",
    };
    await this.download( record , plan.vector );
  },

  // Fetches what the record needs and is not cached yet; keeps the record
  // whatever happens, "complete" or "partial" (Retry carries on).
  async download( record , vector ) {
    this.running = true;
    this.cancelled = false;
    this.setBusy( true );
    Dom.show( Dom.get( "offline-progress-box" ) , true );
    Dom.text( Dom.get( "offline-status" ) , I18n.get( "offline.preparing" ) );
    if ( navigator.storage && navigator.storage.persist ) {
      try { record.persistent = await navigator.storage.persist(); } catch ( error ) { record.persistent = false; }
    }
    let failed = false;
    try {
      const self = record.source === "self";
      const template = self ? await this.prepareSelf() : await this.prepare();
      const tiles = await caches.open( this.tilesCache( record.source ) );
      const have = new Set( ( await tiles.keys() ).map( ( request ) => request.url ) );
      const keyOf = ( key ) => ( self ? window.location.origin + "/tiles/" + key + ".mvt" : this.TILE_KEY + key + ".pbf" );
      const want = vector.map( keyOf );
      record.tiles = want;
      const jobs = vector.filter( ( key , i ) => !have.has( want[ i ] ) ).map( ( key ) => ( {
        url: this.fill( template , key ),
        key: keyOf( key ),
        cache: tiles,
      } ) );
      if ( !self ) {
        const ofm = await caches.open( this.OFM );
        const rasterTemplate = this.rasterTemplate || "https://tiles.openfreemap.org/natural_earth/ne2sr/{z}/{x}/{y}.png";
        ( record.raster || [] ).forEach( ( key ) => {
          const url = this.fill( rasterTemplate , key );
          if ( !have.has( url ) ) jobs.push( { url: url , key: url , cache: ofm } );
        } );
      }
      const total = jobs.length;
      let done = 0;
      let bytes = 0;
      const report = () => {
        const share = total ? done / total : 1;
        const bar = Dom.get( "offline-progress" );
        bar.style.width = Math.round( share * 100 ) + "%";
        bar.parentElement.setAttribute( "aria-valuenow" , String( Math.round( share * 100 ) ) );
        Dom.text( Dom.get( "offline-status" ) , Format.fill( "offline.progress" , { done: done.toLocaleString() , total: total.toLocaleString() , size: this.bytes( bytes ) } ) );
      };
      report();
      const queue = jobs.slice();
      const worker = async () => {
        while ( queue.length && !this.cancelled ) {
          const job = queue.shift();
          bytes += await this.fetchTile( job );
          done++;
          if ( done % 10 === 0 || done === total ) report();
        }
      };
      await Promise.all( Array.from( { length: this.CONCURRENCY } , worker ) );
      record.bytes = ( record.bytes || 0 ) + bytes;
      record.status = this.cancelled || done < total ? "partial" : "complete";
    } catch ( error ) {
      failed = true;
      record.status = "partial";
      const quota = error && error.name === "QuotaExceededError";
      Dom.text( Dom.get( "offline-status" ) , quota ? I18n.get( "offline.quota_hit" ) : Format.fill( "offline.failed" , { message: error.message } ) );
    }
    try {
      await this.put( record );
    } catch ( error ) {
      Dom.toast( Format.fill( "offline.failed" , { message: error.message } ) , "error" );
    }
    this.running = false;
    this.setBusy( false );
    if ( !failed ) Dom.text( Dom.get( "offline-status" ) , I18n.get( record.status === "complete" ? "offline.done" : "offline.partial" ) );
    if ( record.status === "complete" ) Dom.toast( Format.fill( "offline.done_toast" , { name: record.title || I18n.get( "offline.untitled" ) } ) , "ok" );
    await this.renderList();
    if ( typeof SavedRoutes !== "undefined" && !this.offlineMode ) SavedRoutes.refresh().catch( () => {} );
  },

  // One tile, with a couple of retries; its size, or 0. An empty tile (sea,
  // desert) is a 204 or 404 from OpenFreeMap (204 from this server), and
  // counts as done.
  async fetchTile( job ) {
    const sameSite = job.url.startsWith( window.location.origin + "/" );
    for ( let attempt = 0 ; attempt <= this.RETRIES ; attempt++ ) {
      try {
        const response = await fetch( job.url , sameSite ? { credentials: "same-origin" } : { mode: "cors" , credentials: "omit" } );
        if ( response.status === 204 || response.status === 404 ) return 0;
        if ( !response.ok ) throw new Error( "HTTP " + response.status );
        const body = await response.clone().arrayBuffer();
        await job.cache.put( job.key , response );
        return body.byteLength;
      } catch ( error ) {
        if ( error && error.name === "QuotaExceededError" ) throw error;
        if ( attempt === this.RETRIES ) return 0;
        await new Promise( ( resolve ) => setTimeout( resolve , 500 * ( attempt + 1 ) ) );
      }
    }
    return 0;
  },

  fill( template , key ) {
    const [ z , x , y ] = key.split( "/" );
    return template.replace( "{z}" , z ).replace( "{x}" , x ).replace( "{y}" , y );
  },

  // The style, its TileJSON (which says the current tile URL), sprites and
  // fonts, into the service worker's OFM cache. Answers the tile URL template.
  async prepare() {
    const ofm = await caches.open( this.OFM );
    const keep = async ( url ) => {
      const response = await fetch( url , { mode: "cors" , credentials: "omit" } );
      if ( !response.ok ) throw new Error( "HTTP " + response.status + " " + url );
      await ofm.put( url , response.clone() );
      return response;
    };
    const style = await ( await keep( this.STYLE ) ).json();
    const tilejson = await ( await keep( this.TILEJSON ) ).json();
    const template = ( tilejson.tiles || [] )[ 0 ];
    if ( !template ) throw new Error( "no tile URL" );
    const raster = Object.values( style.sources || {} ).find( ( source ) => source.type === "raster" && source.tiles );
    this.rasterTemplate = raster ? raster.tiles[ 0 ] : null;
    const extra = [];
    if ( style.sprite ) [ ".json" , ".png" , "@2x.json" , "@2x.png" ].forEach( ( end ) => extra.push( style.sprite + end ) );
    const fonts = new Set();
    ( style.layers || [] ).forEach( ( layer ) => {
      const font = layer.layout && layer.layout[ "text-font" ];
      if ( Array.isArray( font ) && font.every( ( part ) => typeof part === "string" ) ) fonts.add( font.join( "," ) );
    } );
    if ( style.glyphs ) {
      fonts.forEach( ( stack ) => this.GLYPH_RANGES.forEach( ( range ) => {
        extra.push( style.glyphs.replace( "{fontstack}" , encodeURIComponent( stack ) ).replace( "{range}" , range ) );
      } ) );
    }
    await Promise.all( extra.map( ( url ) => keep( url ).catch( () => null ) ) );
    return template;
  },

  // This server's tiles.json (which says the tile set's version), fonts and
  // sprites, into SELF_STATIC. Answers the tile URL template.
  async prepareSelf() {
    const origin = window.location.origin;
    const kept = await caches.open( this.SELF_STATIC );
    const keep = async ( url ) => {
      const response = await fetch( url , { credentials: "same-origin" } );
      if ( !response.ok ) throw new Error( "HTTP " + response.status + " " + url );
      await kept.put( url , response.clone() );
      return response;
    };
    const info = await ( await keep( origin + "/tiles/tiles.json" ) ).json();
    const extra = this.SELF_SPRITES.map( ( name ) => origin + "/tiles/sprites/v4/" + name );
    this.SELF_FONTS.forEach( ( font ) => this.GLYPH_RANGES.forEach( ( range ) => {
      extra.push( origin + "/tiles/fonts/" + encodeURIComponent( font ) + "/" + range + ".pbf" );
    } ) );
    await Promise.all( extra.map( ( url ) => keep( url ).catch( () => null ) ) );
    return origin + "/tiles/{z}/{x}/{y}.mvt?v=" + encodeURIComponent( info.version || "0" );
  },

  // --- removing ----------------------------------------------------------------

  // Deletes a download and the tiles no other download still uses.
  async remove( id ) {
    const records = await this.all();
    const gone = records.find( ( record ) => record.id === id );
    if ( !gone ) return;
    const kept = new Set();
    records.filter( ( record ) => record.id !== id ).forEach( ( record ) => ( record.tiles || [] ).forEach( ( key ) => kept.add( key ) ) );
    const tiles = await caches.open( this.tilesCache( gone.source ) );
    await Promise.all( ( gone.tiles || [] ).filter( ( key ) => !kept.has( key ) ).map( ( key ) => tiles.delete( key ) ) );
    await this.tx( "readwrite" , ( store ) => store.delete( id ) );
    await this.renderList();
  },

  async removeAll() {
    if ( !this.supported() ) return;
    try {
      await caches.delete( this.TILES );
      await caches.delete( this.SELF_TILES );
      await this.tx( "readwrite" , ( store ) => store.clear() );
    } catch ( error ) { /* nothing stored */ }
  },

  async confirmRemoveAll() {
    if ( !await Dom.confirm( I18n.get( "offline.delete_all_confirm" ) ) ) return;
    await this.removeAll();
    await this.renderList();
  },

  // --- the list on the Routes screen --------------------------------------------

  async renderList() {
    const table = Dom.get( "offline-table" );
    if ( !table || !this.supported() ) return;
    const records = await this.all();
    const tbody = table.querySelector( "tbody" );
    const rows = records.map( ( record ) => this.row( record ) );
    Dom.swap( tbody , ...rows );
    Dom.show( Dom.get( "offline-empty" ) , records.length === 0 );
    Dom.show( Dom.get( "offline-delete-all" ) , records.length > 0 );
    let footer = "";
    if ( navigator.storage && navigator.storage.estimate ) {
      try {
        const room = await navigator.storage.estimate();
        footer = Format.fill( "offline.storage" , { used: this.bytes( room.usage || 0 ) , quota: this.bytes( room.quota || 0 ) } );
        if ( navigator.storage.persisted && !( await navigator.storage.persisted() ) && records.length ) footer += " " + I18n.get( "offline.not_persistent" );
      } catch ( error ) { /* say nothing */ }
    }
    Dom.text( Dom.get( "offline-footer" ) , footer );
  },

  row( record ) {
    const settings = record.settings || {};
    const buttons = [
      Dom.el( "button" , {
        class: "btn btn-sm btn-success",
        attrs: { type: "button" },
        children: [ Dom.el( "i" , { class: "bi bi-sign-turn-right" , attrs: { "aria-hidden": "true" } } ) , Dom.el( "span" , { class: "ms-1" , text: I18n.get( "offline.navigate" ) } ) ],
        on: { click: () => Navigate.start( Object.assign( {} , record.trip , { offline_id: record.id , offline_source: record.source || "public" } ) ) },
      } ),
    ];
    if ( record.status !== "complete" ) {
      buttons.push( Dom.el( "button" , {
        class: "btn btn-sm btn-outline-primary",
        attrs: { type: "button" },
        children: [ Dom.el( "i" , { class: "bi bi-arrow-clockwise" , attrs: { "aria-hidden": "true" } } ) , Dom.el( "span" , { class: "ms-1" , text: I18n.get( "offline.retry" ) } ) ],
        on: { click: () => this.retry( record ) },
      } ) );
    }
    buttons.push( Dom.el( "button" , {
      class: "btn btn-sm btn-outline-danger",
      attrs: { type: "button" },
      children: [ Dom.el( "i" , { class: "bi bi-trash" , attrs: { "aria-hidden": "true" } } ) , Dom.el( "span" , { class: "ms-1" , text: I18n.get( "offline.delete" ) } ) ],
      on: { click: () => this.remove( record.id ) },
    } ) );
    const status = record.status === "complete"
      ? Dom.badge( I18n.get( "offline.status_complete" ) , "success" )
      : Dom.badge( I18n.get( "offline.status_partial" ) , "warning" );
    return Dom.el( "tr" , { children: [
      Dom.el( "td" , { text: record.title || I18n.get( "offline.untitled" ) } ),
      Dom.el( "td" , { class: "text-nowrap" , text: Format.fill( "offline.detail" , { width: ( ( settings.width_m || 1000 ) / 1000 ).toString() , zoom: String( settings.max_zoom || 16 ) } ) } ),
      Dom.el( "td" , { class: "text-nowrap" , text: this.bytes( record.bytes || 0 ) } ),
      Dom.el( "td" , { children: [ Dom.when( record.created_at ) ] } ),
      Dom.el( "td" , { children: [ status ] } ),
      Dom.el( "td" , { class: "text-end" , children: [ Dom.rowActions( record.title || "" , buttons ) ] } ),
    ] } );
  },

  // Carries on a download that stopped part way, with the same settings.
  retry( record ) {
    if ( this.running ) return;
    if ( !navigator.onLine ) {
      Dom.toast( I18n.get( "offline.need_connection" ) , "error" );
      return;
    }
    const line = Geo.flatten( record.trip.route.runs );
    const source = record.source || "public";
    const plan = OfflineTiles.plan( line , this.forSource( record.settings || { width_m: 1000 , max_zoom: 16 , overview: true } , source ) );
    this.pending = { trip: record.trip , savedId: record.saved_id , line: line , plan: plan , source: source };
    Dom.text( Dom.get( "offline-route-name" ) , record.title || "" );
    bootstrap.Modal.getOrCreateInstance( Dom.get( "offline-modal" ) ).show();
    record.raster = plan.raster;
    this.download( record , plan.vector );
  },
};
