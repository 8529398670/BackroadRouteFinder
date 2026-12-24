// The Live screen: drive to a target that can change at any time, from
// wherever the car is now, with every route on offer.
//
// Nothing is planned ahead or saved. The target is an address (place search),
// coordinates, a Google or Apple Maps link (POST /api/live/resolve, which also
// follows short links), a tap on the map, or a place shared to the installed
// app from another one (the manifest's share_target opens /live?url=&text=).
// It is kept in localStorage only, so a reload plans again from it.
//
// Every route the planner's own options give (Planner.requestBody: engines,
// alternatives, road rules) is planned from the car to the target and shown
// at once: a strip of chips and faint lines on the map, each one tappable.
// The picked one is driven by Navigate (navigate.js), whose guidance panel
// (#nav-live) is moved in here while this screen shows.
//
// Refreshing: our own router plans again every QUICK_MS (cheap, ours); the
// other engines (which spend their quotas) only when the target or the
// options change, when the car leaves every route on offer, on Refresh, and
// when the signal comes back. A car that drives onto another of the routes
// on offer is following that one now: it is picked, with no new plan.
const LiveNav = {
  TARGET: "live-target",
  QUICK_MS: 60000,
  // A plan from the car after leaving every route: at most this often, unless asked.
  OFF_PLAN_MS: 20000,
  // On another route: within this (plus the fix's uncertainty, up to ON_SLACK_M)
  // for the last SWITCH_FIXES fixes.
  ON_M: 40,
  ON_SLACK_M: 40,
  SWITCH_FIXES: 3,
  // Other engines' routes older than this say how old they are.
  AGE_MS: 120000,

  target: null,
  // Each route on offer: { route , at , line , cum }, quickest first.
  routes: [],
  picked: -1,
  turn: 0,
  busy: false,
  shown: false,
  timer: null,
  lastOffPlan: 0,
  recent: [],
  updatedAt: null,
  searchTimer: null,
  pendingFull: false,

  init() {
    this.target = this.loadTarget();
    const input = Dom.get( "live-target" );
    Dom.onSubmit( Dom.get( "live-form" ) , ( event ) => {
      event.preventDefault();
      return this.submit( input.value );
    } );
    input.addEventListener( "input" , () => {
      Dom.show( Dom.get( "live-clear" ) , input.value !== "" );
      window.clearTimeout( this.searchTimer );
      this.searchTimer = window.setTimeout( () => this.suggest( input.value ) , 400 );
    } );
    input.addEventListener( "focus" , () => { if ( input.value.trim() === "" || this.target && input.value === this.target.label ) this.suggest( "" ); } );
    input.addEventListener( "keydown" , ( event ) => { if ( event.key === "Escape" ) this.closeResults(); } );
    document.addEventListener( "click" , ( event ) => {
      if ( !event.target.closest( ".live-target" ) ) this.closeResults();
    } );
    Dom.get( "live-clear" ).addEventListener( "click" , () => {
      input.value = "";
      Dom.show( Dom.get( "live-clear" ) , false );
      this.setTarget( null );
      input.focus();
    } );
    Dom.onPress( Dom.get( "live-paste" ) , () => this.paste() );
    Dom.onPress( Dom.get( "live-refresh" ) , () => this.plan( "full" ) );
    window.addEventListener( "nav" , ( event ) => {
      if ( event.detail.screen === "live" ) this.show();
      else if ( this.shown ) this.leave();
    } );
    window.addEventListener( "gps" , ( event ) => this.onFix( event.detail ) );
    window.addEventListener( "planner-options" , () => { if ( this.target ) this.plan( "full" ); } );
    window.addEventListener( "online" , () => {
      if ( this.target && ( this.pendingFull || this.shown ) ) this.plan( "full" );
    } );
    this.renderTarget();
  },

  // --- the screen ------------------------------------------------------------------

  show() {
    this.shown = true;
    // Navigate's guidance, here while this screen shows.
    Dom.get( "live-guide" ).appendChild( Dom.get( "nav-live" ) );
    Planner.settingsInPanel( true );
    Navigate.tapHandler = ( lat , lon ) => this.tapped( lat , lon );
    Navigate.pickHandler = ( index ) => this.pick( index , true );
    Navigate.previewing = !Navigate.active;
    Gps.start( "live" );
    Navigate.show();
    this.renderTarget();
    this.renderRoutes();
    this.renderStatus();
    const shared = this.sharedText();
    if ( shared ) {
      Dom.text( Dom.get( "live-status" ) , I18n.get( "live.shared_target" ) );
      this.submit( shared );
    } else if ( this.target && !this.routes.length ) {
      this.plan( "full" );
    }
    this.schedule();
  },

  leave() {
    this.shown = false;
    this.closeResults();
    Dom.get( "navigate-panel" ).appendChild( Dom.get( "nav-live" ) );
    Planner.settingsInPanel( false );
    const panel = bootstrap.Offcanvas.getInstance( Dom.get( "plan-settings" ) );
    if ( panel ) panel.hide();
    Navigate.previewing = false;
    Navigate.tapHandler = null;
    Gps.stop( "live" );
    Navigate.render();
    Navigate.resizeMaps();
    // A live drive goes on behind another screen; with none, stop refreshing.
    if ( !Navigate.isLive() ) window.clearTimeout( this.timer );
  },

  // /live?url=&text=&title= from the phone's share sheet: the place shared.
  sharedText() {
    const params = new URLSearchParams( window.location.search );
    const parts = [ "url" , "text" , "title" ].map( ( name ) => ( params.get( name ) || "" ).trim() ).filter( Boolean );
    if ( !parts.length ) return "";
    window.history.replaceState( null , "" , Nav.pathOf( "live" ) );
    // A link, if any part has one; else the shared text itself (an address).
    return parts.find( ( part ) => /https?:\/\//i.test( part ) ) || parts.join( " " );
  },

  // --- the target ----------------------------------------------------------------------

  loadTarget() {
    try {
      const saved = JSON.parse( window.localStorage.getItem( this.TARGET ) || "null" );
      if ( saved && Number.isFinite( saved.lat ) && Number.isFinite( saved.lon ) ) return saved;
    } catch ( _error ) { /* private mode, or something else wrote it */ }
    return null;
  },

  setTarget( target ) {
    this.target = target;
    try {
      if ( target ) window.localStorage.setItem( this.TARGET , JSON.stringify( target ) );
      else window.localStorage.removeItem( this.TARGET );
    } catch ( _error ) { /* the target still works, it just is not kept */ }
    this.closeResults();
    this.renderTarget();
    this.clearRoutes();
    if ( target ) {
      if ( target.label && !target.dropped ) Planner.rememberPlaces( [ target ] );
      this.plan( "full" );
    } else {
      this.renderStatus();
    }
    this.schedule();
  },

  renderTarget() {
    const input = Dom.get( "live-target" );
    if ( document.activeElement !== input ) input.value = this.target ? this.target.label || this.coordsText( this.target ) : "";
    Dom.show( Dom.get( "live-clear" ) , input.value !== "" );
  },

  coordsText( point ) {
    return Format.fill( "live.coords" , { lat: point.lat.toFixed( 5 ) , lon: point.lon.toFixed( 5 ) } );
  },

  // Enter, a paste, a share: coordinates go straight there, a link is read on
  // the server, anything else is a place search.
  async submit( text ) {
    const value = String( text || "" ).trim();
    if ( value === "" ) return;
    const coords = Planner.parseCoords( value );
    if ( coords ) {
      this.setTarget( { lat: coords.lat , lon: coords.lon , label: this.coordsText( coords ) } );
      return;
    }
    if ( /https?:\/\/|maps\.apple|goo\.gl/i.test( value ) ) {
      Dom.text( Dom.get( "live-status" ) , I18n.get( "live.resolving" ) );
      try {
        const point = await Api.post( "/api/live/resolve" , { text: value.slice( 0 , 2000 ) } );
        this.setTarget( { lat: point.lat , lon: point.lon , label: point.label || this.coordsText( point ) } );
      } catch ( error ) {
        this.renderStatus();
        App.showError( Format.fill( "live.bad_link" , { message: error.message } ) );
      }
      return;
    }
    await this.suggest( value , true );
  },

  async paste() {
    let text = "";
    try {
      text = navigator.clipboard && navigator.clipboard.readText ? await navigator.clipboard.readText() : "";
    } catch ( _error ) {
      text = "";
    }
    if ( !text.trim() ) {
      Dom.toast( I18n.get( "live.paste_failed" ) , "error" );
      Dom.get( "live-target" ).focus();
      return;
    }
    Dom.get( "live-target" ).value = text.trim();
    await this.submit( text );
  },

  closeResults() {
    Dom.show( Dom.get( "live-results" ) , false );
  },

  // Recent places matching what is typed, then place search's answers.
  // pickOne: Enter was pressed; a single answer is taken at once.
  async suggest( text , pickOne ) {
    const query = String( text || "" ).trim();
    const menu = Dom.get( "live-results" );
    if ( Planner.parseCoords( query ) || /https?:\/\//i.test( query ) ) {
      this.closeResults();
      return;
    }
    const lower = query.toLowerCase();
    const recent = ( Planner.places || [] ).filter( ( place ) => lower === "" || place.name.toLowerCase().includes( lower ) ).slice( 0 , 5 );
    const row = ( place , isRecent ) => Dom.el( "button" , {
      class: "list-group-item list-group-item-action d-flex align-items-center gap-2",
      attrs: { type: "button" },
      children: [
        Dom.el( "i" , { class: "bi " + ( isRecent ? "bi-clock-history" : "bi-geo-alt" ) + " text-body-secondary" , attrs: { "aria-hidden": "true" } } ),
        Dom.el( "span" , { class: "text-truncate" , text: place.name } ),
      ],
      on: { click: () => this.setTarget( { lat: place.lat , lon: place.lon , label: place.name } ) },
    } );
    if ( query.length < 2 ) {
      Dom.swap( menu , ...recent.map( ( place ) => row( place , true ) ) );
      Dom.show( menu , recent.length > 0 );
      return;
    }
    if ( Planner.status && !Planner.status.place_search ) {
      Dom.swap( menu , ...recent.map( ( place ) => row( place , true ) ) ,
        Dom.el( "div" , { class: "list-group-item small text-body-secondary" , text: I18n.get( "plan.search_off" ) } ) );
      Dom.show( menu , true );
      return;
    }
    let places = [];
    let source = "";
    try {
      const fix = Gps.last;
      const near = fix ? "&near=" + [ fix.lat - 1 , fix.lon - 1 , fix.lat + 1 , fix.lon + 1 ].map( ( v ) => v.toFixed( 4 ) ).join( "," ) : "";
      const lang = Planner.mapLabels === "english" ? "&lang=en" : "";
      ( { places , source } = await Api.request( "/api/geocode?q=" + encodeURIComponent( query ) + near + lang ) );
    } catch ( error ) {
      App.showError( Format.fill( "live.search_failed" , { message: error.message } ) );
      return;
    }
    if ( Dom.get( "live-target" ).value.trim() !== query ) return;
    if ( pickOne && places.length === 1 && !recent.length ) {
      this.setTarget( { lat: places[ 0 ].lat , lon: places[ 0 ].lon , label: places[ 0 ].name } );
      return;
    }
    const rows = [ ...recent.map( ( place ) => row( place , true ) ) , ...places.map( ( place ) => row( place , false ) ) ];
    if ( !rows.length ) rows.push( Dom.el( "div" , { class: "list-group-item small text-body-secondary" , text: I18n.get( "plan.search_none" ) } ) );
    if ( source === "google" && places.length ) rows.push( Planner.googleRow() );
    Dom.swap( menu , ...rows );
    Dom.show( menu , true );
  },

  // A tap on the map: asked first, so a tap while driving never moves the target.
  tapped( lat , lon ) {
    if ( !this.shown ) return;
    const point = { lat: lat , lon: lon };
    Dom.toast( Format.fill( "live.dropped_pin" , { lat: lat.toFixed( 5 ) , lon: lon.toFixed( 5 ) } ) , "ok" , {
      text: I18n.get( "live.go_here" ),
      run: () => this.setTarget( { lat: lat , lon: lon , label: this.coordsText( point ) , dropped: true } ),
    } );
  },

  // --- planning ------------------------------------------------------------------------

  // A refresh on our own router every QUICK_MS while there is a target.
  schedule() {
    window.clearTimeout( this.timer );
    if ( !this.target ) return;
    this.timer = window.setTimeout( () => {
      if ( this.target && ( this.shown || Navigate.isLive() ) ) this.plan( "quick" );
      this.schedule();
    } , this.QUICK_MS );
  },

  // kind "full": every engine the planner offers; "quick": ours only, the
  // other engines' last routes kept.
  async plan( kind ) {
    if ( !this.target ) return;
    const fix = Gps.last;
    if ( !fix ) {
      Dom.text( Dom.get( "live-status" ) , I18n.get( "live.no_gps" ) );
      this.pendingFull = true;
      return;
    }
    const sources = Planner.usableSources();
    if ( !sources.length ) {
      App.showError( I18n.get( "plan.sources_need_one" ) );
      return;
    }
    if ( kind === "quick" ) {
      // Nothing cheap to ask, or a full plan already on its way.
      if ( !sources.includes( "ours" ) || this.busy ) return;
    }
    if ( !navigator.onLine ) {
      this.pendingFull = true;
      Dom.text( Dom.get( "live-status" ) , I18n.get( "live.offline" ) );
      return;
    }
    const asked = kind === "quick" ? [ "ours" ] : sources;
    const body = Planner.requestBody( [ { lat: fix.lat , lon: fix.lon } , { lat: this.target.lat , lon: this.target.lon } ] , asked );
    const turn = ++this.turn;
    const target = this.target;
    this.busy = true;
    if ( kind === "full" ) this.pendingFull = false;
    Dom.text( Dom.get( "live-status" ) , I18n.get( kind === "quick" ? "live.updating" : "live.planning" ) );
    let result;
    try {
      result = await Api.post( "/api/route" , body );
    } catch ( error ) {
      if ( turn !== this.turn ) return;
      this.busy = false;
      if ( error.offline ) {
        this.pendingFull = true;
        Dom.text( Dom.get( "live-status" ) , I18n.get( "live.offline" ) );
      } else {
        Dom.text( Dom.get( "live-status" ) , Format.fill( "live.failed" , { message: error.message } ) );
      }
      return;
    }
    if ( turn !== this.turn || target !== this.target ) return;
    this.busy = false;
    const now = Date.now();
    const fresh = ( result.routes || [] ).filter( ( route ) => route.runs && route.runs.length ).map( ( route ) => this.entry( route , now ) );
    const kept = kind === "quick" ? this.routes.filter( ( each ) => each.route.source !== "ours" ) : [];
    this.updatedAt = new Date( now );
    this.offer( [ ...fresh , ...kept ] );
  },

  entry( route , at ) {
    const line = Geo.flatten( route.runs );
    return { route: route , at: at , line: line , cum: Geo.cumulative( line ) };
  },

  clearRoutes() {
    this.turn++;
    this.busy = false;
    this.routes = [];
    this.picked = -1;
    if ( Navigate.isLive() ) Navigate.drop();
    Navigate.previewing = this.shown;
    if ( this.shown ) Navigate.show();
    this.renderRoutes();
  },

  // New routes on offer: keep driving the same way if one of them goes it.
  offer( routes ) {
    routes.sort( ( a , b ) => a.route.seconds - b.route.seconds );
    const before = this.picked >= 0 ? this.routes[ this.picked ] : null;
    this.routes = routes;
    if ( !routes.length ) {
      this.picked = -1;
      if ( Navigate.isLive() ) Navigate.drop();
      this.renderRoutes();
      Dom.text( Dom.get( "live-status" ) , I18n.get( "live.none" ) );
      return;
    }
    let index = before ? routes.indexOf( before ) : -1;
    if ( index < 0 && before ) index = this.closest( before , routes );
    // First time: the best of what was asked for, as the planner picks it
    // (not the quickest kept only for comparison).
    if ( index < 0 ) index = Math.max( 0 , routes.findIndex( ( each ) => !each.route.compare ) );
    this.picked = -1;
    this.pick( index , false , true );
    Dom.show( Dom.get( "nav-off-route" ) , false );
    this.renderStatus();
  },

  // The new route that goes the way the old one did from here: the lowest
  // average distance from the old line over its first few kilometres, the
  // same engine's first.
  closest( old , routes ) {
    let best = -1;
    let bestScore = Infinity;
    routes.forEach( ( entry , index ) => {
      const total = entry.cum[ entry.cum.length - 1 ] || 0;
      const reach = Math.min( total , 4000 );
      let sum = 0;
      let count = 0;
      for ( let along = 0 ; along <= reach ; along += 250 ) {
        const point = entry.line[ Geo.indexAt( entry.cum , along ) ];
        const on = point && Geo.snap( old.line , old.cum , point[ 0 ] , point[ 1 ] , 0 , old.line.length );
        if ( on ) { sum += on.off; count++; }
      }
      if ( !count ) return;
      const score = sum / count + ( entry.route.source === old.route.source ? 0 : 25 );
      if ( score < bestScore ) { bestScore = score; best = index; }
    } );
    return best;
  },

  // Drive route index. byHand: a tap (said aloud); refresh: new lines for the
  // same way, said nothing.
  pick( index , byHand , refresh ) {
    const entry = this.routes[ index ];
    if ( !entry ) return;
    const changed = index !== this.picked;
    this.picked = index;
    const trip = this.trip( index );
    if ( !Navigate.active || !Navigate.isLive() ) {
      Navigate.previewing = false;
      Navigate.start( trip , { stay: true } );
      if ( this.shown ) Navigate.show();
    } else if ( changed || refresh ) {
      Navigate.swap( trip , !byHand );
    }
    if ( byHand && changed ) Navigate.say( Format.fill( "live.switched" , { route: this.routeName( entry ) } ) );
    this.renderRoutes();
  },

  trip( index ) {
    const entry = this.routes[ index ];
    const route = entry.route;
    const body = Planner.requestBody( [] );
    return {
      live: true,
      title: this.target ? this.target.label || this.coordsText( this.target ) : "",
      route: { runs: route.runs , steps: route.steps || [] , seconds: route.seconds , meters: route.meters },
      stops: [],
      options: { penalty: body.penalty , road_rules: body.road_rules , road_factors: body.road_factors , sources: [ route.source || "ours" ] },
      others: this.routes.map( ( other , j ) => ( j === index ? null : { runs: other.route.runs , pick: j } ) ).filter( Boolean ),
    };
  },

  routeName( entry ) {
    return Planner.routeTitle( entry.route );
  },

  // --- following the car -------------------------------------------------------------------

  onFix( fix ) {
    this.recent.push( fix );
    if ( this.recent.length > this.SWITCH_FIXES ) this.recent.shift();
    if ( !this.shown ) return;
    if ( !Navigate.active ) Navigate.previewFix( fix );
    // Waiting for a position to plan from.
    if ( this.target && this.pendingFull && !this.busy ) this.plan( "full" );
  },

  // Navigate: the car has left the route being driven. Another route on
  // offer it is on now is the one it is following; on none of them, plan
  // again from here with every engine. now: the Reroute button.
  offRoute( fix , now ) {
    fix = fix || Gps.last;
    if ( !fix || !this.target ) return;
    if ( !now ) {
      const found = this.onWhich();
      if ( found >= 0 && found !== this.picked ) {
        this.pick( found , false );
        Navigate.say( Format.fill( "live.following" , { route: this.routeName( this.routes[ found ] ) } ) );
        return;
      }
      // On another route but not for long enough yet: wait for the next fixes.
      if ( this.nearOther( fix ) ) return;
      if ( Date.now() - this.lastOffPlan < this.OFF_PLAN_MS || this.busy ) return;
    }
    this.lastOffPlan = Date.now();
    Dom.text( Dom.get( "nav-off-text" ) , I18n.get( navigator.onLine ? "navigate.rerouting" : "navigate.reroute_offline" ) );
    Dom.show( Dom.get( "nav-off-route" ) , true );
    this.plan( "full" );
  },

  nearOther( fix ) {
    const limit = this.ON_M + Math.min( fix.accuracy || 0 , this.ON_SLACK_M );
    return this.routes.some( ( entry , index ) => {
      if ( index === this.picked ) return false;
      const on = Geo.snap( entry.line , entry.cum , fix.lat , fix.lon , 0 , entry.line.length );
      return on && on.off <= limit;
    } );
  },

  // The route on offer the last few fixes all sit on (the nearest), or -1.
  onWhich() {
    const fixes = this.recent.slice( -this.SWITCH_FIXES );
    if ( fixes.length < this.SWITCH_FIXES ) return -1;
    let best = -1;
    let bestOff = Infinity;
    this.routes.forEach( ( entry , index ) => {
      if ( index === this.picked ) return;
      let worst = 0;
      for ( const fix of fixes ) {
        const on = Geo.snap( entry.line , entry.cum , fix.lat , fix.lon , 0 , entry.line.length );
        const limit = this.ON_M + Math.min( fix.accuracy || 0 , this.ON_SLACK_M );
        if ( !on || on.off > limit ) return;
        worst = Math.max( worst , on.off );
      }
      if ( worst < bestOff ) { bestOff = worst; best = index; }
    } );
    return best;
  },

  arrived() {
    window.clearTimeout( this.timer );
    Dom.text( Dom.get( "live-status" ) , I18n.get( "live.arrived" ) );
  },

  // Navigate's End on a live trip: the target goes too.
  stopped() {
    this.routes = [];
    this.picked = -1;
    this.target = null;
    try { window.localStorage.removeItem( this.TARGET ); } catch ( _error ) { /* nothing kept */ }
    window.clearTimeout( this.timer );
    this.turn++;
    this.busy = false;
    this.renderTarget();
    this.renderRoutes();
    this.renderStatus();
    Navigate.previewing = this.shown;
    if ( this.shown ) Navigate.show();
  },

  // Another screen started a trip of its own: this one ends.
  end() {
    if ( !Navigate.isLive() && !this.routes.length ) return;
    this.stopped();
  },

  // --- showing the routes ------------------------------------------------------------------------

  renderRoutes() {
    const strip = Dom.get( "live-routes" );
    if ( !this.routes.length ) {
      Dom.swap( strip );
      Dom.show( strip , false );
      return;
    }
    const quickest = this.routes[ 0 ].route.seconds;
    const now = Date.now();
    const chips = this.routes.map( ( entry , index ) => {
      const route = entry.route;
      const extra = route.seconds - quickest;
      const sub = [
        Format.distance( route.meters ),
        index === 0 ? I18n.get( "live.fastest" ) : Format.fill( "live.slower" , { time: Format.duration( extra ) } ),
      ];
      if ( now - entry.at > this.AGE_MS ) sub.push( Format.fill( "live.age" , { min: Math.round( ( now - entry.at ) / 60000 ) } ) );
      const on = index === this.picked;
      return Dom.el( "button" , {
        class: "btn live-route " + ( on ? "btn-primary" : "btn-outline-secondary" ),
        attrs: { type: "button" , "aria-pressed": on ? "true" : "false" },
        children: [
          Dom.el( "div" , { class: "live-route-time" , text: Format.duration( route.seconds ) } ),
          Dom.el( "div" , { class: "live-route-sub text-truncate" , text: this.routeName( entry ) } ),
          Dom.el( "div" , { class: "live-route-sub" , text: sub.join( " · " ) } ),
        ],
        on: { click: () => this.pick( index , true ) },
      } );
    } );
    Dom.swap( strip , ...chips );
    Dom.show( strip , true );
    const current = chips[ this.picked ];
    if ( current && current.scrollIntoView ) current.scrollIntoView( { block: "nearest" , inline: "nearest" } );
  },

  renderStatus() {
    let text;
    if ( !this.target ) text = I18n.get( "live.no_target" );
    else if ( !Gps.last ) text = I18n.get( "live.no_gps" );
    else if ( this.updatedAt ) text = Format.fill( "live.updated" , { time: this.updatedAt.toLocaleTimeString( [] , { hour: "numeric" , minute: "2-digit" } ) } );
    else text = "";
    Dom.text( Dom.get( "live-status" ) , text );
  },
};
