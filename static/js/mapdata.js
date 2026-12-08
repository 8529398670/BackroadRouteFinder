// The Map data screen (/admin/map-data), owner only.
//
// Pick any US states (or the whole country) and any other countries, download their OpenStreetMap
// extracts from Geofabrik, and build each into a map of its own (or several
// into one joined map). Every built map is used: each route opens the one
// that covers its points, and a trip across areas gets a joined map built for
// it (app/routing/maps.py). No shell, no restart. The work runs on the server one task at a time
// (app/routing/tasks.py); while it runs this screen asks for its output every
// two seconds.
const MapData = {
  data: null,
  picked: new Set(),
  timer: 0,

  async init( me ) {
    if ( !me.is_owner ) return;
    Dom.show( Dom.get( "map-data-panel" ) , true );
    Dom.get( "mapdata-filter" ).addEventListener( "input" , () => this.renderStates() );
    Dom.get( "mapdata-us" ).addEventListener( "change" , ( event ) => {
      if ( event.target.checked ) this.picked.add( "us" ); else this.picked.delete( "us" );
      this.renderStates();
    } );
    Dom.onPress( Dom.get( "mapdata-select-downloaded" ) , () => {
      this.picked = new Set( [ ...this.data.areas , ...this.data.countries ].filter( ( a ) => a.downloaded ).map( ( a ) => a.slug ) );
      this.renderStates();
    } );
    Dom.onPress( Dom.get( "mapdata-select-none" ) , () => {
      this.picked.clear();
      this.renderStates();
    } );
    Dom.onPress( Dom.get( "mapdata-download" ) , () => this.download() );
    Dom.onPress( Dom.get( "mapdata-build" ) , () => this.build( false ) );
    Dom.onPress( Dom.get( "mapdata-join" ) , () => this.build( true ) );
    Dom.onPress( Dom.get( "mapdata-cancel" ) , () => this.cancel() );
    window.addEventListener( "nav" , () => {
      if ( Nav.current() === "map-data" ) this.load();
    } );
    await this.load();
  },

  async load() {
    try {
      this.data = await Api.request( "/api/owner/mapdata" );
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    this.render();
  },

  // While something is running or waiting, ask again soon.
  schedule() {
    window.clearTimeout( this.timer );
    const d = this.data;
    const busy = d && ( ( d.task && d.task.state === "running" ) || d.waiting.length > 0 );
    if ( busy ) this.timer = window.setTimeout( () => this.load() , 2000 );
    // The planner hears about a new map once it is in.
    if ( this.wasBusy && !busy && typeof Planner !== "undefined" && Planner.refreshSources ) Planner.refreshSources();
    this.wasBusy = busy;
  },

  render() {
    this.renderLoaded();
    this.renderTask();
    this.renderStates();
    this.renderGraphs();
    this.renderTilesNotes();
    this.renderExtracts();
    this.schedule();
  },

  // --- helpers ----------------------------------------------------------------

  bytes( n ) {
    if ( n >= 1e9 ) return ( n / 1e9 ).toFixed( 1 ) + " GB";
    if ( n >= 1e6 ) return Math.round( n / 1e6 ) + " MB";
    if ( n >= 1e3 ) return Math.round( n / 1e3 ) + " KB";
    return n + " B";
  },

  when( iso ) {
    return iso ? new Date( iso ).toLocaleString() : "";
  },

  // Any area by its slug: the whole US, a state or a country.
  area( slug ) {
    if ( slug === "us" ) return this.data.us;
    return this.data.areas.find( ( a ) => a.slug === slug ) || this.data.countries.find( ( a ) => a.slug === slug ) || null;
  },

  areaName( slug ) {
    const area = this.area( slug );
    return area ? area.name : slug;
  },

  areasLabel( slugs ) {
    return slugs.map( ( slug ) => this.areaName( slug ) ).join( ", " );
  },

  badge( kind , text ) {
    return Dom.el( "span" , { class: "badge text-bg-" + kind , text: text } );
  },

  // --- the maps built, in a line ---------------------------------------------

  renderLoaded() {
    const graphs = this.data.graphs;
    const parts = [];
    if ( graphs.length === 0 ) {
      parts.push( Dom.el( "div" , { class: "small" , text: I18n.get( "mapdata.loaded_missing" ) } ) );
    } else {
      const open = graphs.filter( ( g ) => g.open ).map( ( g ) => this.areasLabel( g.areas ) );
      parts.push( Dom.el( "div" , { class: "fw-semibold" , text: Format.fill( "mapdata.maps_count" , {
        areas: graphs.filter( ( g ) => g.kind === "area" ).length , joined: graphs.filter( ( g ) => g.kind === "joined" ).length,
      } ) } ) );
      parts.push( Dom.el( "div" , { class: "small text-body-secondary" , text: open.length
        ? Format.fill( "mapdata.open_now" , { maps: open.join( "; " ) } ) : I18n.get( "mapdata.open_none" ) } ) );
    }
    graphs.filter( ( g ) => g.error ).forEach( ( g ) => {
      parts.push( Dom.el( "div" , { class: "small text-danger" , text: this.areasLabel( g.areas ) + ": " + g.error } ) );
    } );
    Dom.swap( Dom.get( "mapdata-loaded" ) , ...parts );
  },

  // --- the running (or last) task ---------------------------------------------

  renderTask() {
    const task = this.data.task;
    Dom.show( Dom.get( "mapdata-task-card" ) , Boolean( task ) );
    if ( !task ) return;
    Dom.text( Dom.get( "mapdata-task-title" ) , task.title );
    const kinds = { running: "info" , done: "success" , failed: "danger" , cancelled: "secondary" };
    Dom.swap( Dom.get( "mapdata-task-state" ) , this.badge( kinds[ task.state ] || "secondary" ,
      task.state === "running" ? Format.fill( "mapdata.task_step" , { step: task.step + 1 , steps: task.steps } ) : I18n.get( "mapdata.task_" + task.state ) ) );
    Dom.show( Dom.get( "mapdata-cancel" ) , task.state === "running" );
    const log = Dom.get( "mapdata-log" );
    const atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 8;
    Dom.text( log , task.lines.join( "\n" ) );
    if ( atEnd ) log.scrollTop = log.scrollHeight;
    // A download prints "(42%)": show it as a bar.
    let percent = -1;
    if ( task.state === "running" ) {
      for ( let i = task.lines.length - 1 ; i >= 0 ; i-- ) {
        const line = task.lines[ i ];
        const match = /\((\d+)%\)\s*$/.exec( line );
        if ( match ) { percent = Number( match[ 1 ] ); break; }
        if ( /^(downloading|reading|building|\$)/.test( line ) ) break;
      }
    }
    Dom.show( Dom.get( "mapdata-progress-wrap" ) , percent >= 0 );
    if ( percent >= 0 ) {
      Dom.get( "mapdata-progress" ).style.width = percent + "%";
      Dom.get( "mapdata-progress-wrap" ).setAttribute( "aria-valuenow" , String( percent ) );
    }
    // Tasks waiting their turn, each one can be taken off the queue.
    const waiting = this.data.waiting.map( ( item ) => {
      const drop = this.actionButton( "bi-x-lg" , "mapdata.unqueue" , "secondary" , () => this.cancel( item.id ) );
      return Dom.el( "li" , { class: "list-group-item d-flex flex-wrap align-items-center gap-2 px-0" , children: [
        Dom.el( "span" , { class: "me-auto" , text: item.title } ) , drop,
      ] } );
    } );
    Dom.swap( Dom.get( "mapdata-waiting" ) , ...waiting );
    Dom.show( Dom.get( "mapdata-waiting-wrap" ) , waiting.length > 0 );
  },

  // --- picking areas ----------------------------------------------------------

  renderStates() {
    if ( !this.data ) return;
    const usPicked = this.picked.has( "us" );
    const us = Dom.get( "mapdata-us" );
    us.checked = usPicked;
    Dom.text( Dom.get( "mapdata-us-note" ) , Format.fill( "mapdata.approx" , { size: this.bytes( this.data.us.approx_mb * 1e6 ) } ) +
      ( this.data.us.downloaded ? " · " + I18n.get( "mapdata.downloaded" ) : "" ) );
    const filter = Dom.get( "mapdata-filter" ).value.trim().toLowerCase();
    const matches = ( a ) => !filter || a.name.toLowerCase().includes( filter ) || ( a.group || "" ).toLowerCase().includes( filter );
    const items = this.data.areas.filter( matches ).map( ( area ) => this.areaBox( area , usPicked ) );
    Dom.swap( Dom.get( "mapdata-states" ) , ...items );
    Dom.show( Dom.get( "mapdata-states-none" ) , items.length === 0 );
    this.renderCountries( matches , filter !== "" );
    this.renderSummary();
  },

  // One area's tick box, in a grid column.
  areaBox( area , disabled ) {
    const id = "mapdata-area-" + area.slug;
    const input = Dom.el( "input" , { class: "form-check-input" , attrs: { type: "checkbox" , id: id } } );
    input.checked = this.picked.has( area.slug );
    input.disabled = Boolean( disabled );
    input.addEventListener( "change" , () => {
      if ( input.checked ) this.picked.add( area.slug ); else this.picked.delete( area.slug );
      this.renderSummary();
      this.renderGroupCounts();
    } );
    const size = area.downloaded ? this.bytes( area.downloaded.bytes ) : Format.fill( "mapdata.approx" , { size: this.bytes( area.approx_mb * 1e6 ) } );
    const label = Dom.el( "label" , { class: "form-check-label" , attrs: { for: id } , children: [
      Dom.el( "span" , { text: area.name + " " } ),
      Dom.el( "span" , { class: "small text-body-secondary" , text: size } ),
      area.downloaded ? Dom.el( "i" , { class: "bi bi-check-circle-fill text-success ms-1" , attrs: { title: I18n.get( "mapdata.downloaded" ) , "aria-label": I18n.get( "mapdata.downloaded" ) } } ) : null,
    ].filter( Boolean ) } );
    return Dom.el( "div" , { class: "col" , children: [ Dom.el( "div" , { class: "form-check mb-0" , children: [ input , label ] } ) ] } );
  },

  // Every other country, one collapsible section per continent. A filter
  // opens the sections it matches in and hides the rest; without one, a
  // section stays as it was left (open when something in it is ticked).
  open: new Set(),

  renderCountries( matches , filtering ) {
    const groups = new Map();
    this.data.countries.forEach( ( country ) => {
      if ( !groups.has( country.group ) ) groups.set( country.group , [] );
      groups.get( country.group ).push( country );
    } );
    const sections = [];
    groups.forEach( ( list , group ) => {
      const shown = list.filter( matches );
      if ( filtering && shown.length === 0 ) return;
      const id = "mapdata-group-" + group.toLowerCase().replace( /[^a-z]+/g , "-" );
      const ticked = list.some( ( c ) => this.picked.has( c.slug ) );
      const open = filtering || this.open.has( group ) || ticked;
      const body = Dom.el( "div" , { class: "row row-cols-1 row-cols-sm-2 row-cols-lg-3 row-cols-xxl-4 g-1 mapdata-states" , children: shown.map( ( c ) => this.areaBox( c , false ) ) } );
      const collapse = Dom.el( "div" , { class: "accordion-collapse collapse" + ( open ? " show" : "" ) , attrs: { id: id } , children: [
        Dom.el( "div" , { class: "accordion-body p-2" , children: [ body ] } ),
      ] } );
      collapse.addEventListener( "shown.bs.collapse" , () => this.open.add( group ) );
      collapse.addEventListener( "hidden.bs.collapse" , () => this.open.delete( group ) );
      const button = Dom.el( "button" , {
        class: "accordion-button py-2" + ( open ? "" : " collapsed" ),
        attrs: { type: "button" , "data-bs-toggle": "collapse" , "data-bs-target": "#" + id , "aria-expanded": String( open ) , "aria-controls": id },
        children: [
          Dom.el( "span" , { class: "me-2" , text: group } ),
          Dom.el( "span" , { class: "badge text-bg-primary me-2" , attrs: { "data-group-count": group } } ),
          Dom.el( "span" , { class: "small text-body-secondary" , text: Format.fill( "mapdata.group_count" , { n: list.length } ) } ),
        ],
      } );
      sections.push( Dom.el( "div" , { class: "accordion-item" , children: [ Dom.el( "h4" , { class: "accordion-header" , children: [ button ] } ) , collapse ] } ) );
    } );
    Dom.swap( Dom.get( "mapdata-countries" ) , ...sections );
    Dom.show( Dom.get( "mapdata-countries-none" ) , sections.length === 0 );
    this.renderGroupCounts();
  },

  // How many are ticked in each continent, on its header.
  renderGroupCounts() {
    Dom.all( "#mapdata-countries [data-group-count]" ).forEach( ( badge ) => {
      const group = badge.getAttribute( "data-group-count" );
      const n = this.data.countries.filter( ( c ) => c.group === group && this.picked.has( c.slug ) ).length;
      Dom.text( badge , n ? Format.fill( "mapdata.group_ticked" , { n: n } ) : "" );
      Dom.show( badge , n > 0 );
    } );
  },

  // What is picked: the slugs the server is sent (the whole US wins over its
  // states; countries go beside it).
  pickedSlugs() {
    const countries = new Set( this.data.countries.map( ( c ) => c.slug ) );
    const picked = [ ...this.picked ].filter( ( s ) => s !== "us" );
    if ( this.picked.has( "us" ) ) return [ "us" , ...picked.filter( ( s ) => countries.has( s ) ) ].sort();
    return picked.sort();
  },

  sizeOf( slug ) {
    const area = this.area( slug );
    return area.downloaded ? area.downloaded.bytes : area.approx_mb * 1e6;
  },

  renderSummary() {
    const slugs = this.pickedSlugs();
    const toFetch = slugs.filter( ( slug ) => !this.area( slug ).downloaded );
    const total = slugs.reduce( ( sum , slug ) => sum + this.sizeOf( slug ) , 0 );
    const fetchBytes = toFetch.reduce( ( sum , slug ) => sum + this.sizeOf( slug ) , 0 );
    Dom.text( Dom.get( "mapdata-summary" ) , slugs.length === 0 ? I18n.get( "mapdata.summary_none" ) : Format.fill( "mapdata.summary" , {
      count: slugs.length, size: this.bytes( total ), fetch: this.bytes( fetchBytes ),
    } ) );
    // Building works within routing.build_memory_mb and keeps the rest on
    // disk: the finished map is about 1.4 times the extract (Ohio: 330 MB ->
    // 450 MB), and while it builds, its working files need about 5 times.
    const warn = Dom.get( "mapdata-warning" );
    let text = "";
    if ( this.data.disk_free_bytes && fetchBytes + total * 5 > this.data.disk_free_bytes ) {
      text = Format.fill( "mapdata.warn_disk" , { free: this.bytes( this.data.disk_free_bytes ) } );
    }
    Dom.text( warn , text );
    Dom.show( warn , text !== "" );
    const noBuild = Dom.get( "mapdata-no-build" );
    Dom.text( noBuild , I18n.get( "mapdata.no_osmium" ) );
    Dom.show( noBuild , !this.data.can_build );
    // Busy is fine: a new task waits its turn.
    Dom.get( "mapdata-download" ).disabled = slugs.length === 0;
    Dom.get( "mapdata-build" ).disabled = slugs.length === 0 || !this.data.can_build;
    Dom.get( "mapdata-join" ).disabled = slugs.length < 2 || !this.data.can_build;
  },

  // --- actions ----------------------------------------------------------------

  async run( body ) {
    try {
      this.data = await Api.post( "/api/owner/mapdata/run" , body );
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    this.render();
    Dom.get( "mapdata-task-card" ).scrollIntoView( { behavior: "smooth" , block: "nearest" } );
  },

  async download() {
    const slugs = this.pickedSlugs();
    const missing = slugs.filter( ( slug ) => !this.area( slug ).downloaded );
    if ( missing.length === 0 ) {
      if ( !( await Dom.confirm( I18n.get( "mapdata.confirm_fresh" ) ) ) ) return;
      return this.run( { areas: slugs , download: "all" , build: false } );
    }
    return this.run( { areas: slugs , download: "missing" , build: false } );
  },

  // Each ticked area into a map of its own, or (join) all into one map.
  async build( join ) {
    const slugs = this.pickedSlugs();
    if ( slugs.includes( "us" ) && !( await Dom.confirm( I18n.get( "mapdata.confirm_us" ) ) ) ) return;
    return this.run( { areas: slugs , download: "missing" , build: true , join: join } );
  },

  // The running task, or (id) a waiting one off the queue.
  async cancel( id ) {
    if ( id === undefined && !( await Dom.confirm( I18n.get( "mapdata.confirm_cancel" ) ) ) ) return;
    try {
      this.data = await Api.post( "/api/owner/mapdata/cancel" , id === undefined ? {} : { id: id } );
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    this.render();
  },

  async remove( kind , name , label ) {
    const confirms = { map: "mapdata.confirm_delete_map" , tiles: "mapdata.confirm_delete_tiles" , extract: "mapdata.confirm_delete_extract" };
    if ( !( await Dom.confirm( Format.fill( confirms[ kind ] , { name: label } ) ) ) ) return;
    try {
      this.data = await Api.post( "/api/owner/mapdata/delete" , { kind: kind , name: name } );
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    Dom.toast( Format.fill( "mapdata.deleted" , { name: label } ) , "ok" );
    this.render();
  },

  // Cut an area's map tiles, or (again) cut them anew.
  async cutTiles( slug , again , label ) {
    try {
      this.data = await Api.post( "/api/owner/mapdata/tiles" , { areas: [ slug ] , again: again } );
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    Dom.toast( Format.fill( "mapdata.tiles_queued" , { name: label } ) , "ok" );
    this.render();
  },

  // "20250105" as "2025-01-05".
  planet( text ) {
    return /^\d{8}$/.test( text ) ? text.slice( 0 , 4 ) + "-" + text.slice( 4 , 6 ) + "-" + text.slice( 6 ) : text;
  },

  // --- built maps and downloaded extracts --------------------------------------

  actionButton( icon , key , kind , onClick ) {
    return Dom.el( "button" , {
      class: "btn btn-sm btn-outline-" + kind,
      attrs: { type: "button" },
      children: [ Dom.el( "i" , { class: "bi " + icon , attrs: { "aria-hidden": "true" } } ) , Dom.el( "span" , { text: " " + I18n.get( key ) } ) ],
      on: { click: onClick },
    } );
  },

  renderGraphs() {
    const table = Dom.get( "mapdata-graphs" );
    const busy = this.data.task && this.data.task.state === "running";
    const rows = this.data.graphs.map( ( graph ) => {
      const label = this.areasLabel( graph.areas );
      const del = this.actionButton( "bi-trash" , "mapdata.delete" , "danger" , () => this.remove( "map" , graph.region , label ) );
      del.disabled = busy;
      const badges = [
        this.badge( graph.kind === "area" ? "secondary" : "info" , I18n.get( "mapdata.kind_" + graph.kind ) ),
        graph.open ? this.badge( "success" , I18n.get( "mapdata.open_badge" ) ) : null,
        graph.error ? this.badge( "danger" , I18n.get( "mapdata.broken_badge" ) ) : null,
      ].filter( Boolean );
      const actions = [ del ];
      let tilesLine = null;
      if ( graph.kind === "area" ) {
        const slug = graph.areas[ 0 ];
        const t = graph.tiles;
        tilesLine = Dom.el( "div" , { class: "small text-body-secondary" , text: t ? Format.fill( "mapdata.tiles_have" , {
          size: this.bytes( t.bytes ) , planet: this.planet( t.planet ) , zoom: t.max_zoom } ) : I18n.get( "mapdata.tiles_none" ) } );
        if ( this.data.can_build_tiles ) {
          const cut = this.actionButton( "bi-grid-3x3" , t ? "mapdata.tiles_cut_again" : "mapdata.tiles_cut" , "secondary" , () => this.cutTiles( slug , Boolean( t ) , label ) );
          cut.disabled = busy;
          actions.unshift( cut );
        }
        if ( t ) {
          const delTiles = this.actionButton( "bi-trash" , "mapdata.tiles_delete" , "danger" , () => this.remove( "tiles" , slug , label ) );
          delTiles.disabled = busy;
          actions.push( delTiles );
        }
      }
      return Dom.el( "tr" , { children: [
        Dom.el( "td" , { children: [
          Dom.el( "div" , { text: label } ),
          tilesLine,
          Dom.el( "div" , { class: "d-flex flex-wrap gap-1 mt-1" , children: badges } ),
          graph.error ? Dom.el( "div" , { class: "small text-danger" , text: graph.error } ) : null,
        ].filter( Boolean ) } ),
        Dom.el( "td" , { class: "text-nowrap" , text: this.bytes( graph.file.bytes ) } ),
        Dom.el( "td" , { class: "text-nowrap" , text: this.when( graph.file.modified ) } ),
        Dom.el( "td" , { children: [ Dom.el( "div" , { class: "d-flex flex-wrap gap-1" , children: actions } ) ] } ),
      ] } );
    } );
    Dom.swap( table.querySelector( "tbody" ) , ...rows );
    if ( rows.length === 0 ) Pager.empty( table );
  },

  // Notes above the maps table: what map tiles need, and the shared world.
  renderTilesNotes() {
    const d = this.data;
    const busy = d.task && d.task.state === "running";
    const parts = [];
    if ( !d.can_build_tiles ) parts.push( Dom.el( "div" , { text: I18n.get( "mapdata.tiles_no_pmtiles" ) } ) );
    if ( !d.tiles_enabled ) parts.push( Dom.el( "div" , { text: I18n.get( "mapdata.tiles_off" ) } ) );
    if ( d.world_tiles ) {
      const del = this.actionButton( "bi-trash" , "mapdata.tiles_delete" , "danger" , () => this.remove( "tiles" , "world" , I18n.get( "mapdata.tiles_world_name" ) ) );
      del.disabled = busy;
      parts.push( Dom.el( "div" , { class: "d-flex flex-wrap align-items-center gap-2" , children: [
        Dom.el( "span" , { text: Format.fill( "mapdata.tiles_world" , { size: this.bytes( d.world_tiles.bytes ) } ) } ) , del,
      ] } ) );
    }
    Dom.swap( Dom.get( "mapdata-tiles-notes" ) , ...parts );
    Dom.show( Dom.get( "mapdata-tiles-notes" ) , parts.length > 0 );
  },

  renderExtracts() {
    Dom.text( Dom.get( "mapdata-folder" ) , this.data.folder );
    Dom.text( Dom.get( "mapdata-disk" ) , this.data.disk_free_bytes ? Format.fill( "mapdata.disk_free" , { free: this.bytes( this.data.disk_free_bytes ) } ) : "" );
    const table = Dom.get( "mapdata-extracts" );
    const busy = this.data.task && this.data.task.state === "running";
    const all = [ this.data.us , ...this.data.areas , ...this.data.countries ].filter( ( a ) => a.downloaded );
    const rows = all.map( ( area ) => {
      const update = this.actionButton( "bi-arrow-repeat" , "mapdata.update" , "secondary" ,
        () => this.run( { areas: [ area.slug ] , download: "all" , build: false } ) );
      const del = this.actionButton( "bi-trash" , "mapdata.delete" , "danger" , () => this.remove( "extract" , area.slug , area.name ) );
      update.disabled = busy;
      del.disabled = busy;
      return Dom.el( "tr" , { children: [
        Dom.el( "td" , { text: area.name } ),
        Dom.el( "td" , { class: "text-nowrap" , text: this.bytes( area.downloaded.bytes ) } ),
        Dom.el( "td" , { class: "text-nowrap" , text: this.when( area.downloaded.modified ) } ),
        Dom.el( "td" , { children: [ Dom.el( "div" , { class: "d-flex flex-wrap gap-1" , children: [ update , del ] } ) ] } ),
      ] } );
    } );
    Dom.swap( table.querySelector( "tbody" ) , ...rows );
    if ( rows.length === 0 ) Pager.empty( table );
  },
};
