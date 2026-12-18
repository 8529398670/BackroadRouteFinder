// The Navigate screen: drives a route already planned, turn by turn, from
// the device's GPS (gps.js).
//
// A trip comes from the planner (Planner.navigation: the route exactly as
// shown, with the steps POST /api/route worked out for its line), from the
// planner's Navigate button or a saved route's. It is kept in sessionStorage,
// so a reload (or a newer build loading) carries on where it was.
//
// Each fix is put on the line, searching ahead of where the car last was so a
// route that comes back past itself does not jump. That gives the next step,
// the distance to it, and what is left. A car off the line for a few fixes in
// a row is off route: the rest of the trip, from where it is to the stops
// still ahead, is planned again (POST /api/route) and driven instead, at most
// once every REROUTE_MS. Turns are spoken (speechSynthesis) unless muted, and
// the screen is kept awake (Wake Lock) while driving. Stopped or crawling,
// the phone's compass (compass.js) says which way is ahead; the screen can go
// fullscreen: the panel is laid over the whole page (.nav-full), and the page
// itself goes to the browser's own full screen where there is one (not iPhone
// Safari), so menus, the steps list and messages still open over the map.
//
// Drive view (a toggle, kept per device) swaps the flat map for a tilted,
// heading-up one that follows the car like a car's own GPS: a MapLibre map of
// its own (Leaflet cannot tilt), over the Leaflet one, drawing the route
// itself. Everything else (the turn card, prompts, rerouting) is shared. It
// turns, tilts and zooms by hand; what that does to following the car is each
// person's choice (RETURN). North up locks it: a twist does nothing.
//
// The Live screen (live_nav.js) drives through this too, with its own panel
// (#nav-live moved into it) and a trip marked live: the other routes it
// offers are trip.others (tappable, each with its pick), leaving the line and
// arriving go to LiveNav, which plans with every engine, and a live trip is
// not kept for a reload (Live plans again from its target). previewing: Live
// with no target yet, a map following the car and nothing to drive.
const Navigate = {
  STORAGE: "navigate-trip",
  MUTE: "navigate-muted",
  // "north" (north always up) or "heading" (the way the car is going up).
  ORIENT: "navigate-orientation",
  // The drive view's own, heading-up unless changed.
  DRIVE_ORIENT: "navigate-drive-orientation",
  // After the map is moved by hand: "recenter" (stay until Recenter), "auto"
  // (back to the car after RETURN_MS) or "follow" (drive view: keep following
  // at the angle it was turned to). Kept on the account (PlannerPrefs.nav_return),
  // with this copy for offline and for pages with no account.
  RETURN: "navigate-return",
  RETURN_MODES: [ "recenter" , "auto" , "follow" ],
  RETURN_MS: 10000,
  // A phone on its side, as in style.css: the turn card is a left column.
  SIDE: "(orientation: landscape) and (max-height: 500px)",
  // Below this speed (m/s) the GPS heading is noise; the line's own direction is used.
  HEADING_MIN_SPEED: 1.5,
  // Heading-up puts the car this share of the map's height below the middle,
  // so more of the road ahead shows.
  AHEAD_SHARE: 0.25,
  AUTO: "navigate-auto-reroute",
  // Off the line by more than this (plus the fix's own uncertainty, up to
  // OFF_SLACK_M) for OFF_FIXES fixes in a row is off route.
  OFF_M: 50,
  OFF_SLACK_M: 50,
  OFF_FIXES: 3,
  REROUTE_MS: 20000,
  // Heading-up turns the map with the compass at most this often, and only
  // for a change of at least COMPASS_TURN_DEG.
  COMPASS_MS: 200,
  COMPASS_TURN_DEG: 3,
  ARRIVE_M: 30,
  // Spoken before a turn at these distances (when the step is longer), and at it.
  SAY_AT: [ 805 , 160 ],
  // A highway exit comes up fast: also said this far ahead.
  SAY_AT_EXIT: [ 2000 , 805 , 300 ],
  SAY_NOW_M: 30,
  WAYPOINTS_MAX: 10,
  // "map" (the flat Leaflet map) or "drive" (the tilted drive view).
  VIEW: "navigate-view",
  DRIVE_PITCH: 60,
  // MapLibre zoom: closer in town, further out at highway speed (m/s).
  DRIVE_ZOOM_SLOW: 17.2,
  DRIVE_ZOOM_FAST: 15.4,
  DRIVE_SPEED_SLOW: 6,
  DRIVE_SPEED_FAST: 30,
  // The car sits this share of the map's height below the top padding, so
  // most of the screen is the road ahead.
  DRIVE_AHEAD: 0.5,
  DRIVE_EASE_MS: 900,

  trip: null,
  line: [],
  cum: [],
  along: 0,
  next: 0,
  offCount: 0,
  lastReroute: 0,
  rerouting: false,
  spoken: {},
  following: true,
  // What was set by hand in the drive view: turn (degrees off the way being
  // followed), pitch, zoom. Each is null while the car decides.
  hand: { turn: null , pitch: null , zoom: null },
  gesture: null,
  // A finger or the mouse is down on the drive view.
  held: false,
  returnTimer: null,
  fullPanel: null,
  nativeFull: false,
  insets: { top: 0 , bottom: 0 , left: 0 },
  bearing: 0,
  arrived: false,
  active: false,
  wake: null,
  // The public view (viewer.js) when it is driving: { drive(), leave() }.
  // There is no planner or router behind it, so no rerouting.
  host: null,
  gl: null,
  glLoading: null,
  previewing: false,
  // Set by the Live screen: a tap on the map (lat, lon), a tap on another route (its pick).
  tapHandler: null,
  pickHandler: null,

  isLive() {
    return Boolean( this.trip && this.trip.live );
  },

  init() {
    this.map = null;
    Dom.get( "nav-stop" ).addEventListener( "click" , () => this.stop() );
    Dom.get( "nav-recenter" ).addEventListener( "click" , () => this.recenter() );
    Dom.get( "nav-reroute" ).addEventListener( "click" , () => {
      if ( this.isLive() ) LiveNav.offRoute( Gps.last , true );
      else this.reroute( true );
    } );
    const mute = Dom.get( "nav-mute" );
    mute.addEventListener( "click" , () => {
      this.setMuted( !this.muted() );
      if ( this.muted() && window.speechSynthesis ) window.speechSynthesis.cancel();
    } );
    const auto = Dom.get( "nav-auto" );
    auto.checked = window.localStorage.getItem( this.AUTO ) !== "off";
    auto.addEventListener( "change" , () => window.localStorage.setItem( this.AUTO , auto.checked ? "on" : "off" ) );
    this.renderMute();
    const orient = ( mode ) => {
      if ( mode === "heading" ) this.askCompass();
      this.setOrientation( mode );
    };
    Dom.get( "nav-orient" ).addEventListener( "click" , () => orient( this.orientation() === "heading" ? "north" : "heading" ) );
    Dom.all( "input[name=nav-orient-mode]" ).forEach( ( input ) => input.addEventListener( "change" , () => orient( input.value ) ) );
    Dom.all( "input[name=nav-return]" ).forEach( ( input ) => input.addEventListener( "change" , () => this.setReturnMode( input.value ) ) );
    this.renderOrientation();
    this.renderReturnMode();
    Dom.get( "nav-view" ).addEventListener( "click" , () => this.setView( this.driveOn() ? "map" : "drive" ) );
    this.renderView();
    Basemap.listen( () => this.restyleDrive() );
    window.addEventListener( "compass" , () => this.onCompass() );
    Dom.get( "nav-offline" ).addEventListener( "click" , () => { if ( this.trip ) Offline.open( this.trip , { savedId: this.trip.saved_id || null } ); } );
    // Signal back after a reroute that could not happen: try it now.
    window.addEventListener( "online" , () => {
      this.renderOffline();
      if ( this.active && this.pendingReroute && !this.isLive() ) {
        this.pendingReroute = false;
        this.reroute( true );
      }
    } );
    window.addEventListener( "offline" , () => this.renderOffline() );
    const full = Dom.get( "nav-fullscreen" );
    full.addEventListener( "click" , () => this.toggleFullscreen() );
    [ "fullscreenchange" , "webkitfullscreenchange" ].forEach( ( name ) => document.addEventListener( name , () => {
      // Left by Esc or Back: the layout goes with it.
      const on = Boolean( this.fullscreenElement() );
      if ( this.nativeFull && !on ) this.setFullscreen( false );
      this.nativeFull = on;
      this.resizeSoon();
    } ) );
    if ( window.ResizeObserver ) {
      const watch = new ResizeObserver( () => this.layout() );
      [ "nav-top" , "nav-trip" , "live-routes" , "live-form" , "live-status" ].forEach( ( id ) => { if ( Dom.get( id ) ) watch.observe( Dom.get( id ) ); } );
    }
    this.renderFullscreen();
    window.addEventListener( "gps" , ( event ) => { if ( this.active ) this.onFix( event.detail ); } );
    window.addEventListener( "gps-error" , ( event ) => { if ( this.active ) this.showGps( event.detail.message , true ); } );
    window.addEventListener( "nav" , ( event ) => {
      // Another screen: full screen was this one's.
      if ( this.fullPanel && this.fullPanel.dataset.view !== event.detail.screen ) this.setFullscreen( false );
      if ( event.detail.screen !== "navigate" ) return;
      this.show();
    } );
    window.addEventListener( "resize" , () => this.resizeMaps() );
    document.addEventListener( "visibilitychange" , () => {
      if ( !document.hidden && this.active ) this.keepAwake();
    } );
    // A reload mid-drive would lose nothing, but would interrupt a voice
    // prompt and the wake lock; a newer build waits until the trip ends.
    Fresh.holdWhile( () => this.active );
    this.restore();
  },

  // --- the trip ------------------------------------------------------------------

  // From the planner: drive this (Planner.navigation's shape). stay: the
  // Live screen, which shows the guidance in its own panel.
  start( trip , opts ) {
    const stay = Boolean( opts && opts.stay );
    // From the Navigate button's tap: iOS only asks for the compass then.
    this.askCompass();
    // Any other trip ends a live one.
    if ( !trip.live && typeof LiveNav !== "undefined" ) LiveNav.end();
    // A live trip is not kept for a reload: drop an older one that was.
    if ( trip.live ) window.sessionStorage.removeItem( this.STORAGE );
    this.load( trip );
    this.save();
    if ( stay ) return;
    if ( this.host ) {
      this.host.drive();
      this.show();
      return;
    }
    Nav.go( Nav.pathOf( "navigate" ) );
  },

  // keepView: the same drive with a new line (a reroute, another route on
  // offer), so a map moved by hand stays where it was put.
  load( trip , keepView ) {
    this.trip = trip;
    this.line = Geo.flatten( trip.route.runs );
    this.cum = Geo.cumulative( this.line );
    this.along = 0;
    this.next = 1;
    this.offCount = 0;
    this.spoken = {};
    this.arrived = false;
    if ( !keepView ) this.letGo();
    this.steps = this.stepsOf( trip.route );
    this.timeline();
    this.active = true;
    this.drawn = false;
    this.driveZoom = null;
  },

  // Live: another of the routes on offer, at once and mid-drive; the car is
  // found on its line by the next fix. quiet: the same way, planned again
  // (a refresh), so a turn already announced is not announced again.
  swap( trip , quiet ) {
    this.load( trip , true );
    if ( !this.map ) return;
    this.drawTrip( false );
    this.drawDone();
    this.render();
    this.hush = Boolean( quiet );
    if ( Gps.last ) this.onFix( Gps.last );
    this.hush = false;
  },

  save() {
    if ( this.isLive() ) return;
    try {
      window.sessionStorage.setItem( this.STORAGE , JSON.stringify( this.trip ) );
    } catch ( error ) {
      // A huge line may not fit; the trip still runs, it just will not survive a reload.
    }
  },

  restore() {
    let trip = null;
    try {
      trip = JSON.parse( window.sessionStorage.getItem( this.STORAGE ) || "null" );
    } catch ( error ) {
      trip = null;
    }
    if ( trip && trip.route && trip.route.runs ) this.load( trip );
  },

  stop() {
    const live = this.isLive();
    this.active = false;
    this.trip = null;
    window.sessionStorage.removeItem( this.STORAGE );
    Gps.stop( "navigate" );
    Compass.stop();
    Basemap.watchOffline( false );
    this.pendingReroute = false;
    this.setFullscreen( false );
    this.letGo();
    this.clearTrip();
    if ( window.speechSynthesis ) window.speechSynthesis.cancel();
    this.release();
    this.render();
    if ( live ) LiveNav.stopped();
    else if ( this.host ) this.host.leave();
    else Nav.go( Nav.pathOf( "routes" ) );
  },

  // Live is leaving its trip (a new target, or another screen's trip): no
  // spoken goodbye, no screen change.
  drop() {
    if ( !this.isLive() ) return;
    this.active = false;
    this.trip = null;
    this.offCount = 0;
    Gps.stop( "navigate" );
    Dom.show( Dom.get( "nav-off-route" ) , false );
    this.letGo();
    this.clearTrip();
    this.render();
  },

  // The ended trip's line and pins, off both maps.
  clearTrip() {
    if ( this.routeLayer ) {
      this.routeLayer.clearLayers();
      this.doneLayer.clearLayers();
      this.pinLayer.clearLayers();
    }
    const empty = { type: "FeatureCollection" , features: [] };
    [ "nav-others" , "nav-route" , "nav-done" ].forEach( ( id ) => {
      const source = this.gl && this.gl.getSource( id );
      if ( source ) source.setData( empty );
    } );
    ( this.glPins || [] ).forEach( ( pin ) => pin.remove() );
    this.glPins = [];
  },

  // Live with nothing to drive: the map follows the car.
  previewFix( fix ) {
    if ( !this.map || this.active || !fix ) return;
    this.follow( fix , true );
    this.me.update( this.dotFix( fix ) );
  },

  // The route's own steps, or (a route planned before steps existed) just
  // its start and end.
  stepsOf( route ) {
    const total = this.cum[ this.cum.length - 1 ] || 0;
    const steps = ( route.steps || [] ).slice();
    if ( steps.length >= 2 ) {
      // The server measures along its own copy of the line; put each step on ours.
      const scale = steps[ steps.length - 1 ].along_m > 0 ? total / steps[ steps.length - 1 ].along_m : 1;
      return steps.map( ( step ) => Object.assign( {} , step , { along: step.along_m * scale } ) );
    }
    const first = this.line[ 0 ] || [ 0 , 0 ];
    const last = this.line[ this.line.length - 1 ] || first;
    return [
      { type: "depart" , modifier: "" , road: "" , lat: first[ 0 ] , lon: first[ 1 ] , along: 0 , meters: total , seconds: route.seconds },
      { type: "arrive" , modifier: "" , road: "" , lat: last[ 0 ] , lon: last[ 1 ] , along: total , meters: 0 , seconds: 0 },
    ];
  },

  // Seconds still to drive from each step, so the time left at any point is
  // the rest of its step's share plus every step after it.
  timeline() {
    const after = new Array( this.steps.length ).fill( 0 );
    for ( let i = this.steps.length - 2 ; i >= 0 ; i-- ) after[ i ] = after[ i + 1 ] + ( this.steps[ i ].seconds || 0 );
    this.secondsAfter = after;
  },

  secondsLeft( along ) {
    const steps = this.steps;
    let i = 0;
    while ( i < steps.length - 1 && steps[ i + 1 ].along <= along ) i++;
    if ( i >= steps.length - 1 ) return 0;
    const span = steps[ i + 1 ].along - steps[ i ].along;
    const done = span > 0 ? ( along - steps[ i ].along ) / span : 0;
    return this.secondsAfter[ i + 1 ] + ( steps[ i ].seconds || 0 ) * ( 1 - Math.min( 1 , Math.max( 0 , done ) ) );
  },

  // --- the screen ------------------------------------------------------------------

  // Navigation is started from a route (saved, or the planner's); with no
  // trip there is nothing to show here, so go to the saved routes.
  show() {
    this.render();
    if ( !this.active && this.previewing ) {
      this.ensureMap();
      this.renderView();
      if ( this.driveOn() ) this.ensureDrive();
      window.setTimeout( () => {
        this.map.invalidateSize();
        if ( this.gl ) this.gl.resize();
        if ( Gps.last ) this.previewFix( Gps.last );
      } , 0 );
      return;
    }
    if ( !this.active ) {
      if ( this.host ) this.host.leave();
      else Nav.go( Nav.pathOf( "routes" ) );
      return;
    }
    this.ensureMap();
    this.renderView();
    if ( this.driveOn() ) this.ensureDrive();
    Basemap.watchOffline( true , this.trip && this.trip.offline_source );
    window.setTimeout( () => {
      this.map.invalidateSize();
      if ( !this.drawn ) this.drawTrip();
      if ( Gps.last && Date.now() - Gps.last.time < 15000 ) this.onFix( Gps.last );
    } , 0 );
    Gps.start( "navigate" );
    this.keepAwake();
    if ( !Gps.last ) this.showGps( I18n.get( "navigate.waiting" ) , false );
  },

  ensureMap() {
    if ( this.map ) return;
    // rotate: leaflet-rotate, for heading-up; turned by setBearing only, never by hand.
    this.map = L.map( "nav-map" , {
      zoomControl: true , attributionControl: true,
      rotate: true , bearing: 0 , rotateControl: false , touchRotate: false , shiftKeyRotate: false,
    } );
    Basemap.add( this.map );
    this.routeLayer = L.layerGroup().addTo( this.map );
    this.doneLayer = L.layerGroup().addTo( this.map );
    this.pinLayer = L.layerGroup().addTo( this.map );
    this.me = Gps.dot( this.map );
    this.map.setView( [ 40.3 , -82.8 ] , 7 );
    this.map.on( "click" , ( event ) => { if ( this.tapHandler ) this.tapHandler( event.latlng.lat , event.latlng.lng ); } );
    // Moving the map by hand stops it following until Recenter.
    this.map.on( "dragstart" , () => this.takeOver() );
    this.map.on( "dragend" , () => this.armReturn() );
  },

  drawTrip( fit ) {
    this.drawn = true;
    const styles = getComputedStyle( document.documentElement );
    const back = styles.getPropertyValue( "--plan-back" ).trim() || "#198754";
    const main = styles.getPropertyValue( "--plan-main" ).trim() || "#dc3545";
    this.routeLayer.clearLayers();
    this.pinLayer.clearLayers();
    // A shared route's public link brings the other routes it was offered
    // with: faint and dashed behind the one being driven, as the planner shows them.
    const fastest = styles.getPropertyValue( "--plan-fastest" ).trim() || "#6c757d";
    ( this.trip.others || [] ).forEach( ( other ) => other.runs.forEach( ( run ) => {
      const pickable = this.pickHandler && other.pick !== undefined;
      this.routeLayer.addLayer( L.polyline( run.coords , { color: fastest , weight: 4 , opacity: 0.6 , dashArray: "6 8" , interactive: false } ) );
      if ( !pickable ) return;
      // A wide see-through line on top, so a finger can hit it.
      const hit = L.polyline( run.coords , { color: fastest , weight: 22 , opacity: 0 , interactive: true } );
      hit.on( "click" , ( event ) => {
        L.DomEvent.stopPropagation( event );
        this.pickHandler( other.pick );
      } );
      this.routeLayer.addLayer( hit );
    } ) );
    this.trip.route.runs.forEach( ( run ) => this.routeLayer.addLayer( L.polyline( run.coords , { color: "#ffffff" , weight: 11 , opacity: 0.9 , interactive: false } ) ) );
    this.trip.route.runs.forEach( ( run ) => this.routeLayer.addLayer( L.polyline( run.coords , { color: run.main ? main : back , weight: 7 , opacity: 0.95 , interactive: false } ) ) );
    const pins = this.steps.filter( ( step ) => step.type === "waypoint" || step.type === "arrive" );
    pins.forEach( ( step , index ) => {
      const end = step.type === "arrive";
      this.pinLayer.addLayer( L.marker( [ step.lat , step.lon ] , {
        keyboard: false,
        interactive: false,
        icon: L.divIcon( {
          className: "plan-pin " + ( end ? "plan-pin-end" : "plan-pin-via" ),
          html: "<span>" + ( end ? "B" : String( index + 1 ) ) + "</span>",
          iconSize: [ 28 , 28 ],
          iconAnchor: [ 14 , 14 ],
        } ),
      } ) );
    } );
    if ( fit !== false && this.line.length > 1 ) this.map.fitBounds( L.latLngBounds( this.line ) , { padding: [ 30 , 30 ] , maxZoom: 16 } );
    this.drawDrive();
    this.renderSteps();
  },

  // The part already driven, faded, so the line ahead stands out.
  drawDone() {
    this.doneLayer.clearLayers();
    const done = this.doneLine();
    if ( done.length > 1 ) this.doneLayer.addLayer( L.polyline( done , { color: "#adb5bd" , weight: 8 , opacity: 1 , interactive: false } ) );
    this.drawDriveDone();
  },

  doneLine() {
    if ( this.along <= 0 ) return [];
    const upto = Geo.indexAt( this.cum , this.along );
    const done = this.line.slice( 0 , Math.max( 1 , upto ) );
    if ( this.at ) done.push( this.at );
    return done;
  },

  render() {
    const panel = Dom.get( "nav-live" );
    Dom.show( panel , this.active || this.previewing );
    panel.classList.toggle( "nav-idle" , !this.active );
    if ( !this.active ) {
      this.renderOffline();
      this.renderRecenter();
      return;
    }
    Dom.text( Dom.get( "nav-title" ) , this.trip.title || I18n.get( "navigate.heading" ) );
    this.renderNext();
    this.renderRecenter();
    this.renderOffline();
  },

  renderNext() {
    const step = this.steps[ Math.min( this.next , this.steps.length - 1 ) ];
    const toTurn = Math.max( 0 , step.along - this.along );
    Dom.get( "nav-next-icon" ).className = "bi " + this.icon( step ) + " nav-turn-icon";
    const badge = this.arrived ? "" : this.badge( step );
    Dom.text( Dom.get( "nav-next-exit" ) , badge );
    Dom.show( Dom.get( "nav-next-exit" ) , badge !== "" );
    Dom.text( Dom.get( "nav-next-distance" ) , this.arrived ? "" : Format.distance( toTurn ) );
    Dom.text( Dom.get( "nav-next-text" ) , this.arrived ? I18n.get( "navigate.arrived" ) : this.instruction( step ) );
    const then = this.steps[ this.next + 1 ];
    const thenText = then && !this.arrived && step.meters < 400 ? Format.fill( "navigate.then" , { what: this.instruction( then ) } ) : "";
    Dom.text( Dom.get( "nav-then" ) , thenText );
    Dom.show( Dom.get( "nav-then" ) , thenText !== "" );
    const total = this.cum[ this.cum.length - 1 ] || 0;
    const left = this.secondsLeft( this.along );
    const eta = new Date( Date.now() + left * 1000 );
    Dom.text( Dom.get( "nav-remaining" ) , Format.distance( Math.max( 0 , total - this.along ) ) + " · " + Format.duration( left ) );
    Dom.text( Dom.get( "nav-eta" ) , Format.fill( "navigate.eta" , { time: eta.toLocaleTimeString( [] , { hour: "numeric" , minute: "2-digit" } ) } ) );
    Dom.all( "#nav-steps li" ).forEach( ( item , index ) => {
      item.classList.toggle( "active" , index === this.next );
      item.classList.toggle( "text-body-tertiary" , index < this.next );
    } );
  },

  renderSteps() {
    const items = this.steps.map( ( step , index ) => Dom.el( "li" , {
      class: "list-group-item d-flex align-items-center gap-3",
      children: [
        Dom.el( "span" , { class: "nav-step-num" , text: String( index + 1 ) } ),
        Dom.el( "i" , { class: "bi " + this.icon( step ) + " fs-4" , attrs: { "aria-hidden": "true" } } ),
        Dom.el( "span" , { class: "me-auto" , text: this.instruction( step ) } ),
        step.meters > 0 ? Dom.el( "span" , { class: "small text-nowrap" , text: Format.distance( step.meters ) } ) : null,
      ].filter( Boolean ),
    } ) );
    Dom.swap( Dom.get( "nav-steps" ) , ...items );
  },

  // Download for offline: not for a route that already is, not on the
  // public view (no account to keep it for), and not with no signal.
  renderOffline() {
    const button = Dom.get( "nav-offline" );
    Dom.show( button , this.active && !this.host && !( this.trip && this.trip.offline_id ) && navigator.onLine && Offline.supported() );
  },

  renderRecenter() {
    Dom.show( Dom.get( "nav-recenter" ) , ( this.active || this.previewing ) && ( !this.following || this.handSet() ) );
  },

  muted() {
    return window.localStorage.getItem( this.MUTE ) === "1";
  },

  setMuted( on ) {
    window.localStorage.setItem( this.MUTE , on ? "1" : "0" );
    this.renderMute();
  },

  renderMute() {
    const muted = this.muted();
    const button = Dom.get( "nav-mute" );
    button.setAttribute( "aria-pressed" , String( muted ) );
    button.querySelector( "i" ).className = "bi " + ( muted ? "bi-volume-mute-fill" : "bi-volume-up-fill" );
    const label = I18n.get( muted ? "navigate.unmute" : "navigate.mute" );
    button.setAttribute( "aria-label" , label );
    button.title = label;
  },

  // Of the view showing: the flat map and the drive view each keep their own.
  orientation() {
    if ( this.driveOn() ) return window.localStorage.getItem( this.DRIVE_ORIENT ) === "north" ? "north" : "heading";
    return window.localStorage.getItem( this.ORIENT ) === "heading" ? "heading" : "north";
  },

  setOrientation( mode ) {
    const drive = this.driveOn();
    window.localStorage.setItem( drive ? this.DRIVE_ORIENT : this.ORIENT , mode );
    this.hand.turn = null;
    this.renderOrientation();
    this.renderRecenter();
    if ( drive ) {
      if ( !this.gl ) return;
      // Looking somewhere else: north turns the map where it is; the way ahead needs the car.
      if ( mode === "north" && !this.following ) this.gl.easeTo( { bearing: 0 , duration: 300 , essential: true } );
      else this.recenter();
      return;
    }
    if ( !this.map ) return;
    if ( mode === "north" ) this.map.setBearing( 0 );
    if ( Gps.last ) {
      this.follow( Gps.last );
      this.me.update( this.dotFix( Gps.last ) );
    }
    this.renderNeedle();
  },

  renderOrientation() {
    const north = this.orientation() === "north";
    const button = Dom.get( "nav-orient" );
    button.setAttribute( "aria-pressed" , String( north ) );
    const label = I18n.get( north ? "navigate.north_up" : "navigate.heading_up" );
    button.setAttribute( "aria-label" , label );
    button.title = label;
    Dom.get( north ? "nav-orient-north" : "nav-orient-heading" ).checked = true;
    if ( this.gl ) {
      if ( north ) this.gl.touchZoomRotate.disableRotation();
      else this.gl.touchZoomRotate.enableRotation();
    }
    this.renderNeedle();
  },

  // The compass needle: where north is on the screen.
  renderNeedle() {
    let turn = 0;
    if ( this.driveOn() ) turn = this.gl ? -this.gl.getBearing() : 0;
    else if ( this.map ) turn = this.map.getBearing();
    Dom.get( "nav-needle" ).style.transform = "rotate(" + Math.round( turn ) + "deg)";
  },

  // --- moved by hand ---------------------------------------------------------------------

  returnMode() {
    const mode = window.localStorage.getItem( this.RETURN );
    return this.RETURN_MODES.includes( mode ) ? mode : this.RETURN_MODES[ 0 ];
  },

  // The account's choice, from the planner's defaults.
  keepReturnMode( mode ) {
    if ( !this.RETURN_MODES.includes( mode ) ) return;
    window.localStorage.setItem( this.RETURN , mode );
    this.renderReturnMode();
  },

  async setReturnMode( mode ) {
    this.keepReturnMode( mode );
    window.clearTimeout( this.returnTimer );
    this.armReturn();
    // No account to keep it on (a public link, offline), or a read-only one: this browser only.
    if ( this.host || !navigator.onLine || Planner.viewOnly() ) return;
    try {
      await Api.post( "/api/planner/nav-return" , { nav_return: mode } );
    } catch ( error ) {
      Dom.toast( error.message , "error" );
    }
  },

  renderReturnMode() {
    Dom.get( "nav-return-" + this.returnMode() ).checked = true;
  },

  handSet() {
    return this.driveOn() && ( this.hand.turn !== null || this.hand.pitch !== null || this.hand.zoom !== null );
  },

  // Follow the car again, as the car decides.
  letGo() {
    window.clearTimeout( this.returnTimer );
    this.following = true;
    this.hand = { turn: null , pitch: null , zoom: null };
  },

  // The map is the hand's until Recenter (or armReturn's timer).
  takeOver() {
    window.clearTimeout( this.returnTimer );
    this.following = false;
    this.renderRecenter();
  },

  // "auto": back to the car once it has been left alone for a while.
  armReturn() {
    window.clearTimeout( this.returnTimer );
    if ( this.returnMode() !== "auto" || ( this.following && !this.handSet() ) ) return;
    this.returnTimer = window.setTimeout( () => this.recenter() , this.RETURN_MS );
  },

  // The drive view's gestures. Only a hand's moves carry originalEvent; the
  // camera following the car has none.
  watchGestures( gl ) {
    // The camera holds still from the first touch: moving it, even before the
    // touch is a gesture yet, would make MapLibre forget the touch. Capture, so
    // this is ahead of MapLibre's own listeners.
    const hold = () => {
      if ( !this.held ) gl.stop();
      this.held = true;
    };
    const release = ( event ) => { if ( !event.touches || event.touches.length === 0 ) this.held = false; };
    const box = gl.getCanvasContainer();
    [ "touchstart" , "mousedown" ].forEach( ( name ) => box.addEventListener( name , hold , { capture: true , passive: true } ) );
    [ "touchend" , "touchcancel" , "mouseup" , "blur" ].forEach( ( name ) => window.addEventListener( name , release , { capture: true , passive: true } ) );
    const byHand = ( name , run ) => gl.on( name , ( event ) => { if ( event.originalEvent ) run( event ); } );
    byHand( "movestart" , () => {
      window.clearTimeout( this.returnTimer );
      this.gesture = this.gesture || {};
    } );
    byHand( "dragstart" , ( event ) => {
      // Two fingers turning, tilting or pinching drift too: not a drag.
      const touches = event.originalEvent.touches;
      if ( !touches || touches.length < 2 ) this.takeOver();
    } );
    const turned = ( kind ) => {
      this.gesture = Object.assign( this.gesture || {} , { [ kind ]: true } );
      if ( kind !== "zoom" && this.returnMode() !== "follow" ) this.takeOver();
    };
    byHand( "rotatestart" , () => { if ( this.orientation() !== "north" ) turned( "turn" ); } );
    byHand( "pitchstart" , () => turned( "pitch" ) );
    byHand( "zoomstart" , () => turned( "zoom" ) );
    byHand( "moveend" , () => this.gestureEnd() );
    gl.on( "rotate" , () => this.renderNeedle() );
  },

  gestureEnd() {
    const done = this.gesture;
    this.gesture = null;
    if ( !done || !this.gl ) return;
    if ( this.following ) {
      if ( done.turn ) this.hand.turn = ( this.gl.getBearing() - this.bearing + 540 ) % 360 - 180;
      if ( done.pitch ) this.hand.pitch = this.gl.getPitch();
      if ( done.zoom ) this.hand.zoom = this.gl.getZoom();
    }
    this.renderRecenter();
    this.armReturn();
  },

  moving( fix ) {
    return Boolean( fix ) && typeof fix.heading === "number" && typeof fix.speed === "number" && fix.speed > this.HEADING_MIN_SPEED;
  },

  // The way the car is going, in degrees from north: the GPS's own heading
  // when moving, else the compass, else the line's direction where the car
  // is on it, else the last.
  headingOf( fix ) {
    if ( this.moving( fix ) ) return fix.heading;
    const compass = Compass.fresh();
    if ( compass !== null ) return compass;
    if ( this.line.length > 1 ) {
      const i = Math.min( Geo.indexAt( this.cum , this.along ) , this.line.length - 2 );
      const a = this.line[ i ];
      const b = this.line[ i + 1 ];
      const lat = ( a[ 0 ] + b[ 0 ] ) / 2 * Math.PI / 180;
      const dx = ( b[ 1 ] - a[ 1 ] ) * Math.cos( lat );
      const dy = b[ 0 ] - a[ 0 ];
      if ( dx !== 0 || dy !== 0 ) return ( Math.atan2( dx , dy ) * 180 / Math.PI + 360 ) % 360;
    }
    return this.bearing;
  },

  // Keep the car in view: north-up centres it; heading-up turns the map so
  // the way ahead is up and puts the car below the middle.
  follow( fix , animate ) {
    if ( this.driveOn() ) {
      this.driveFollow( fix , animate );
      return;
    }
    if ( !this.following || !this.map ) return;
    const zoom = Math.max( this.map.getZoom() , 16 );
    if ( this.orientation() !== "heading" ) {
      if ( this.map.getBearing() !== 0 ) this.map.setBearing( 0 );
      this.map.setView( [ fix.lat , fix.lon ] , zoom , { animate: Boolean( animate ) } );
      return;
    }
    this.bearing = this.headingOf( fix );
    // leaflet-rotate turns the map clockwise by its bearing, so the heading
    // is up when the map is turned back by it.
    this.map.setBearing( ( 360 - this.bearing ) % 360 );
    this.renderNeedle();
    // Metres per pixel at this zoom, then the point that far ahead along the heading.
    const cos = Math.cos( fix.lat * Math.PI / 180 );
    const metresPerPixel = 40075016.686 * cos / Math.pow( 2 , zoom + 8 );
    const ahead = this.map.getSize().y * this.AHEAD_SHARE * metresPerPixel;
    const rad = this.bearing * Math.PI / 180;
    const lat = fix.lat + ahead * Math.cos( rad ) / 111320;
    const lon = fix.lon + ahead * Math.sin( rad ) / ( 111320 * cos );
    this.map.setView( [ lat , lon ] , zoom , { animate: Boolean( animate ) } );
  },

  // The fix for the blue dot: stopped, the compass turns its arrow.
  dotFix( fix ) {
    if ( this.moving( fix ) ) return fix;
    const compass = Compass.fresh();
    return compass === null ? fix : Object.assign( {} , fix , { heading: compass , speed: this.HEADING_MIN_SPEED } );
  },

  // --- drive view ----------------------------------------------------------------------

  driveOn() {
    return window.localStorage.getItem( this.VIEW ) === "drive";
  },

  setView( mode ) {
    window.localStorage.setItem( this.VIEW , mode === "drive" ? "drive" : "map" );
    this.renderView();
    if ( !this.active && !this.previewing ) return;
    this.letGo();
    this.renderRecenter();
    if ( mode === "drive" ) {
      this.askCompass();
      this.ensureDrive().then( () => {
        if ( !this.gl || !this.driveOn() ) return;
        this.gl.resize();
        this.follow( Gps.last && Date.now() - Gps.last.time < 15000 ? Gps.last : this.startFix() );
      } );
      return;
    }
    if ( !this.map ) return;
    this.map.invalidateSize();
    if ( Gps.last ) {
      this.follow( Gps.last );
      this.me.update( this.dotFix( Gps.last ) );
    }
  },

  renderView() {
    const drive = this.driveOn();
    const button = Dom.get( "nav-view" );
    button.setAttribute( "aria-pressed" , String( drive ) );
    button.classList.toggle( "active" , drive );
    button.querySelector( "i" ).className = "bi " + ( drive ? "bi-badge-3d-fill" : "bi-badge-3d" );
    const label = I18n.get( "navigate.drive_view" );
    button.setAttribute( "aria-label" , label );
    button.title = label;
    Dom.show( Dom.get( "nav-drive" ) , drive && ( this.active || this.previewing ) );
    this.renderOrientation();
  },

  resizeMaps() {
    this.layout();
    if ( this.map ) this.map.invalidateSize();
    if ( this.gl ) this.gl.resize();
    if ( this.fullPanel && this.gl && this.driveOn() && Gps.last ) this.driveFollow( Gps.last );
  },

  // Once the page has taken its new shape.
  resizeSoon() {
    window.setTimeout( () => this.resizeMaps() , 50 );
  },

  // Full screen: how much of the map's edges the turn card, the trip bar and
  // Live's strip cover, for the CSS (--nav-inset-*) and the drive view's camera.
  layout() {
    const panel = this.fullPanel;
    if ( !panel ) return;
    const box = panel.getBoundingClientRect();
    const side = window.matchMedia( this.SIDE ).matches;
    const rect = ( id ) => {
      const element = Dom.get( id );
      const found = element && panel.contains( element ) ? element.getBoundingClientRect() : null;
      return found && found.height > 0 && found.width > 0 ? found : null;
    };
    const card = rect( "nav-top" );
    const trip = rect( "nav-trip" );
    const tops = [ rect( "live-form" ) , rect( "live-status" ) , side ? null : card ].filter( Boolean ).map( ( each ) => each.bottom - box.top );
    const tripHeight = trip && !side ? trip.height + 8 : 0;
    // The strip sits on the trip bar: placed first, then measured.
    panel.style.setProperty( "--nav-trip-height" , Math.round( tripHeight ) + "px" );
    const left = side ? Math.max( 0 , ...[ card , trip ].filter( Boolean ).map( ( each ) => each.right - box.left ) ) : 0;
    const bottoms = [ rect( "live-routes" ) , side ? null : trip ].filter( Boolean ).map( ( each ) => box.bottom - each.top );
    this.insets = { top: Math.max( 0 , ...tops ) , bottom: Math.max( 0 , ...bottoms ) , left: left };
    Object.entries( this.insets ).forEach( ( [ name , value ] ) => panel.style.setProperty( "--nav-inset-" + name , Math.round( value ) + "px" ) );
  },

  // Where the drive view looks before there is a fix: the start, facing along the line.
  startFix() {
    const first = this.at || this.line[ 0 ];
    return first ? { lat: first[ 0 ] , lon: first[ 1 ] , heading: null , speed: null , accuracy: 0 , time: Date.now() } : null;
  },

  ensureDrive() {
    if ( this.gl ) return Promise.resolve();
    if ( this.glLoading ) return this.glLoading;
    this.glLoading = Basemap.glStyle().then( ( style ) => {
      this.glKey = Basemap.glKey();
      const start = this.startFix() || { lat: 40.3 , lon: -82.8 };
      const gl = new maplibregl.Map( {
        container: "nav-drive",
        style: style,
        center: [ start.lon , start.lat ],
        zoom: this.DRIVE_ZOOM_SLOW,
        pitch: this.DRIVE_PITCH,
        maxPitch: 70,
        bearing: this.headingOf( null ),
        attributionControl: { compact: true },
        // An angle left near north is meant, not snapped to it.
        bearingSnap: 0,
        keyboard: false,
        fadeDuration: 0,
        // North up is locked: the mouse's turn goes with its tilt, so it is undone here.
        transformCameraUpdate: () => ( this.gesture && this.orientation() === "north" ? { bearing: 0 } : {} ),
      } );
      gl.on( "style.load" , () => this.driveLayers() );
      this.watchGestures( gl );
      // Live: a tap on another route picks it; anywhere else is a tap on the map.
      gl.on( "click" , ( event ) => {
        const hit = this.pickHandler && gl.getLayer( "nav-others" )
          ? gl.queryRenderedFeatures( [ [ event.point.x - 12 , event.point.y - 12 ] , [ event.point.x + 12 , event.point.y + 12 ] ] , { layers: [ "nav-others" ] } )
          : [];
        if ( hit.length && hit[ 0 ].properties.pick !== undefined ) this.pickHandler( Number( hit[ 0 ].properties.pick ) );
        else if ( this.tapHandler ) this.tapHandler( event.lngLat.lat , event.lngLat.lng );
      } );
      gl.on( "error" , ( event ) => { if ( event && event.tile ) Basemap.tileFailed(); } );
      this.gl = gl;
      const car = document.createElement( "div" );
      car.className = "nav-drive-car";
      car.innerHTML = "<svg viewBox=\"0 0 40 40\" width=\"40\" height=\"40\" aria-hidden=\"true\"><path d=\"M20 3 L35 35 L20 27 L5 35 Z\" fill=\"#0d6efd\" stroke=\"#fff\" stroke-width=\"3\" stroke-linejoin=\"round\"/></svg>";
      this.glCar = new maplibregl.Marker( { element: car , rotationAlignment: "map" , pitchAlignment: "map" } )
        .setLngLat( [ start.lon , start.lat ] )
        .setRotation( this.headingOf( null ) )
        .addTo( gl );
      this.glPins = [];
      this.renderOrientation();
      this.drawDrive();
    } ).catch( () => {
      this.glLoading = null;
      Dom.toast( I18n.get( "navigate.drive_failed" ) , "error" );
      this.setView( "map" );
    } );
    return this.glLoading;
  },

  // A new picture (labels, map source, no signal): the drive map follows.
  restyleDrive() {
    if ( !this.gl || Basemap.glKey() === this.glKey ) return;
    const key = Basemap.glKey();
    Basemap.glStyle().then( ( style ) => {
      if ( !this.gl || Basemap.glKey() !== key ) return;
      this.glKey = key;
      // style.load then puts the route back (driveLayers).
      this.gl.setStyle( style , { diff: false } );
    } ).catch( () => {} );
  },

  // The route's sources and layers, on top of the map's own (after every style load).
  driveLayers() {
    const gl = this.gl;
    if ( !gl || gl.getSource( "nav-route" ) ) return;
    const styles = getComputedStyle( document.documentElement );
    const back = styles.getPropertyValue( "--plan-back" ).trim() || "#198754";
    const main = styles.getPropertyValue( "--plan-main" ).trim() || "#dc3545";
    const fastest = styles.getPropertyValue( "--plan-fastest" ).trim() || "#6c757d";
    const empty = { type: "FeatureCollection" , features: [] };
    [ "nav-others" , "nav-route" , "nav-done" ].forEach( ( id ) => gl.addSource( id , { type: "geojson" , data: empty } ) );
    const width = ( low , high ) => [ "interpolate" , [ "exponential" , 1.5 ] , [ "zoom" ] , 10 , low , 18 , high ];
    const round = { "line-cap": "round" , "line-join": "round" };
    gl.addLayer( { id: "nav-others" , type: "line" , source: "nav-others" , layout: round ,
      paint: { "line-color": fastest , "line-width": width( 2 , 7 ) , "line-opacity": 0.6 , "line-dasharray": [ 1.5 , 2 ] } } );
    gl.addLayer( { id: "nav-route-casing" , type: "line" , source: "nav-route" , layout: round ,
      paint: { "line-color": "#ffffff" , "line-width": width( 6 , 22 ) , "line-opacity": 0.9 } } );
    gl.addLayer( { id: "nav-route" , type: "line" , source: "nav-route" , layout: round ,
      paint: { "line-color": [ "case" , [ "get" , "main" ] , main , back ] , "line-width": width( 4 , 15 ) , "line-opacity": 0.95 } } );
    gl.addLayer( { id: "nav-done" , type: "line" , source: "nav-done" , layout: round ,
      paint: { "line-color": "#adb5bd" , "line-width": width( 5 , 17 ) } } );
    // Tilted, a city's 3D buildings would hide the road: see through them.
    gl.getStyle().layers.filter( ( layer ) => layer.type === "fill-extrusion" )
      .forEach( ( layer ) => gl.setPaintProperty( layer.id , "fill-extrusion-opacity" , 0.45 ) );
    this.drawDrive();
  },

  drawDrive() {
    const gl = this.gl;
    if ( !gl || !this.trip ) return;
    const lonLat = ( coords ) => coords.map( ( point ) => [ point[ 1 ] , point[ 0 ] ] );
    const others = gl.getSource( "nav-others" );
    const route = gl.getSource( "nav-route" );
    if ( others && route ) {
      others.setData( { type: "FeatureCollection" , features: ( this.trip.others || [] ).flatMap( ( other ) => other.runs.map( ( run ) => (
        { type: "Feature" , properties: other.pick !== undefined ? { pick: other.pick } : {} , geometry: { type: "LineString" , coordinates: lonLat( run.coords ) } } ) ) ) } );
      route.setData( { type: "FeatureCollection" , features: this.trip.route.runs.map( ( run ) => (
        { type: "Feature" , properties: { main: Boolean( run.main ) } , geometry: { type: "LineString" , coordinates: lonLat( run.coords ) } } ) ) } );
    }
    ( this.glPins || [] ).forEach( ( pin ) => pin.remove() );
    const pins = this.steps.filter( ( step ) => step.type === "waypoint" || step.type === "arrive" );
    this.glPins = pins.map( ( step , index ) => {
      const end = step.type === "arrive";
      const element = document.createElement( "div" );
      element.className = "plan-pin nav-drive-pin " + ( end ? "plan-pin-end" : "plan-pin-via" );
      element.appendChild( Dom.el( "span" , { text: end ? "B" : String( index + 1 ) } ) );
      return new maplibregl.Marker( { element: element } ).setLngLat( [ step.lon , step.lat ] ).addTo( gl );
    } );
    this.drawDriveDone();
  },

  drawDriveDone() {
    const source = this.gl && this.gl.getSource( "nav-done" );
    if ( !source ) return;
    const done = this.doneLine();
    source.setData( done.length > 1
      ? { type: "Feature" , properties: {} , geometry: { type: "LineString" , coordinates: done.map( ( point ) => [ point[ 1 ] , point[ 0 ] ] ) } }
      : { type: "FeatureCollection" , features: [] } );
  },

  // The car stays low in the middle, the way ahead up the screen; the camera
  // drifts to the next fix rather than jumping, and pulls back with speed.
  driveFollow( fix , animate ) {
    if ( !this.gl || !fix ) return;
    const heading = this.headingOf( fix );
    this.bearing = heading;
    this.glCar.setLngLat( [ fix.lon , fix.lat ] ).setRotation( heading );
    if ( this.gesture && !this.gl.isMoving() ) this.gesture = null;
    // A camera move now would end the gesture.
    if ( !this.following || this.gesture || this.held ) return;
    const speed = typeof fix.speed === "number" ? fix.speed : 0;
    const share = Math.min( 1 , Math.max( 0 , ( speed - this.DRIVE_SPEED_SLOW ) / ( this.DRIVE_SPEED_FAST - this.DRIVE_SPEED_SLOW ) ) );
    const target = this.DRIVE_ZOOM_SLOW + ( this.DRIVE_ZOOM_FAST - this.DRIVE_ZOOM_SLOW ) * share;
    this.driveZoom = this.driveZoom === null || this.driveZoom === undefined ? target : this.driveZoom + ( target - this.driveZoom ) * 0.25;
    const north = this.orientation() === "north";
    const turn = this.hand.turn || 0;
    // Low on the screen while the way ahead is up it; in the middle otherwise.
    const ahead = north ? 0 : this.DRIVE_AHEAD * Math.max( 0 , Math.cos( turn * Math.PI / 180 ) );
    const height = this.gl.getContainer().clientHeight;
    const inset = this.insets;
    const carY = inset.top + ( height - inset.top - inset.bottom ) * ( 0.5 + ahead / 2 );
    this.gl.easeTo( {
      center: [ fix.lon , fix.lat ],
      bearing: north ? 0 : heading + turn,
      pitch: this.hand.pitch === null ? this.DRIVE_PITCH : this.hand.pitch,
      zoom: this.hand.zoom === null ? this.driveZoom : this.hand.zoom,
      // The padded area's middle is where the car goes.
      padding: { top: Math.max( 0 , Math.round( 2 * carY - height + inset.bottom ) ) , bottom: Math.round( inset.bottom ) , left: Math.round( inset.left ) , right: 0 },
      duration: animate ? this.DRIVE_EASE_MS : 0,
      easing: ( t ) => t,
      essential: true,
    } );
  },

  // --- compass and fullscreen ---------------------------------------------------------

  askCompass() {
    Compass.request().then( ( ok ) => {
      if ( !ok && Compass.denied && !this.compassWarned ) {
        this.compassWarned = true;
        Dom.toast( I18n.get( "navigate.compass_denied" ) , "error" );
      }
    } );
  },

  onCompass() {
    if ( !this.active || !this.map || !Gps.last || this.moving( Gps.last ) ) return;
    const now = Date.now();
    if ( now - ( this.compassAt || 0 ) < this.COMPASS_MS ) return;
    const heading = Compass.fresh();
    if ( heading === null ) return;
    if ( this.driveOn() || ( this.orientation() === "heading" && this.following ) ) {
      if ( Math.abs( ( heading - this.bearing + 540 ) % 360 - 180 ) < this.COMPASS_TURN_DEG ) return;
      this.follow( Gps.last );
    }
    this.compassAt = now;
    this.me.update( this.dotFix( Gps.last ) );
  },

  // The screen the guidance is on: Navigate's own, or Live's.
  panelEl() {
    return Dom.get( "nav-live" ).closest( ".view" ) || Dom.get( "navigate-panel" );
  },

  fullscreenElement() {
    return document.fullscreenElement || document.webkitFullscreenElement || null;
  },

  canFullscreen() {
    return Boolean( document.fullscreenEnabled || document.webkitFullscreenEnabled );
  },

  fullscreenOn() {
    return this.fullPanel !== null;
  },

  toggleFullscreen() {
    this.setFullscreen( !this.fullscreenOn() );
  },

  setFullscreen( on ) {
    if ( on === this.fullscreenOn() ) return;
    const panel = on ? this.panelEl() : this.fullPanel;
    panel.classList.toggle( "nav-full" , on );
    document.documentElement.classList.toggle( "nav-full-page" , on );
    this.fullPanel = on ? panel : null;
    if ( !on ) {
      this.insets = { top: 0 , bottom: 0 , left: 0 };
      [ "inset-top" , "inset-bottom" , "inset-left" , "trip-height" ].forEach( ( name ) => panel.style.removeProperty( "--nav-" + name ) );
    }
    this.renderFullscreen();
    this.resizeSoon();
    // The whole page, not the panel: what opens over the map lives outside it.
    const page = document.documentElement;
    if ( on && this.canFullscreen() && !this.fullscreenElement() ) {
      const enter = page.requestFullscreen || page.webkitRequestFullscreen;
      // Refused (a policy): the panel still covers the page.
      if ( enter ) Promise.resolve( enter.call( page , { navigationUI: "hide" } ) ).catch( () => {} );
    } else if ( !on && this.fullscreenElement() ) {
      const leave = document.exitFullscreen || document.webkitExitFullscreen;
      if ( leave ) Promise.resolve( leave.call( document ) ).catch( () => {} );
    }
  },

  renderFullscreen() {
    const on = this.fullscreenOn();
    const button = Dom.get( "nav-fullscreen" );
    button.querySelector( "i" ).className = "bi " + ( on ? "bi-fullscreen-exit" : "bi-fullscreen" );
    const label = I18n.get( on ? "navigate.exit_fullscreen" : "navigate.fullscreen" );
    button.setAttribute( "aria-label" , label );
    button.title = label;
  },

  showGps( message , bad ) {
    const box = Dom.get( "nav-gps-status" );
    box.className = "alert py-2 mb-2 small " + ( bad ? "alert-danger" : "alert-info" );
    Dom.text( box , message );
    Dom.show( box , Boolean( message ) );
  },

  recenter() {
    this.letGo();
    this.renderRecenter();
    const fix = Gps.last || ( this.driveOn() ? this.startFix() : null );
    if ( fix ) this.follow( fix , true );
  },

  // --- words and icons ---------------------------------------------------------------

  // Roundabouts, ramps, merges and forks (from the map) first; anything
  // else, or a step type this build does not know, by its modifier.
  icon( step ) {
    if ( step.type === "depart" ) return "bi-geo-alt-fill";
    if ( step.type === "waypoint" ) return "bi-geo-alt-fill";
    if ( step.type === "arrive" ) return "bi-flag-fill";
    const left = ( step.modifier || "" ).endsWith( "left" );
    if ( step.type === "roundabout" ) return "bi-arrow-counterclockwise";
    if ( step.type === "off_ramp" || step.type === "on_ramp" ) return left ? "bi-sign-turn-slight-left" : "bi-sign-turn-slight-right";
    if ( step.type === "merge" ) return left ? "bi-sign-merge-left" : "bi-sign-merge-right";
    if ( step.type === "fork" ) return left ? "bi-arrow-up-left" : "bi-arrow-up-right";
    return {
      straight: "bi-arrow-up",
      slight_left: "bi-arrow-up-left",
      left: "bi-arrow-left",
      sharp_left: "bi-arrow-down-left",
      slight_right: "bi-arrow-up-right",
      right: "bi-arrow-right",
      sharp_right: "bi-arrow-down-right",
      uturn: "bi-arrow-return-left",
    }[ step.modifier ] || "bi-arrow-up";
  },

  // The little sign by the next turn: the exit number, or which exit off a roundabout.
  badge( step ) {
    if ( step.type === "roundabout" && step.exit ) return Format.fill( "navigate.exit_badge" , { ref: String( step.exit ) } );
    if ( step.ref && ( step.type === "off_ramp" || step.type === "fork" ) ) return Format.fill( "navigate.exit_badge" , { ref: step.ref } );
    return "";
  },

  ordinal( n ) {
    return n >= 1 && n <= 8 ? I18n.get( "navigate.nth_" + n ) : Format.fill( "navigate.nth_other" , { n: n } );
  },

  instruction( step ) {
    const onto = step.road ? Format.fill( "navigate.onto" , { road: step.road } ) : "";
    const toward = step.toward ? Format.fill( "navigate.toward" , { toward: step.toward } ) : "";
    const side = ( step.modifier || "" ).endsWith( "left" ) ? "left" : "right";
    if ( step.type === "roundabout" ) {
      if ( !step.exit ) return Format.fill( "navigate.roundabout_plain" , { onto: onto } ).trim();
      return Format.fill( "navigate.roundabout" , { nth: this.ordinal( step.exit ) , onto: onto } ).trim();
    }
    if ( step.type === "off_ramp" ) {
      if ( step.ref ) return Format.fill( "navigate.off_ramp" , { ref: step.ref , toward: toward || onto } ).trim();
      return Format.fill( "navigate.off_ramp_side" , { side: I18n.get( "navigate.side_" + side ) , toward: toward || onto } ).trim();
    }
    if ( step.type === "on_ramp" ) return Format.fill( "navigate.on_ramp" , { onto: onto , toward: toward } ).trim();
    if ( step.type === "merge" ) return Format.fill( "navigate.merge_" + side , { onto: onto } ).trim();
    if ( step.type === "fork" ) return Format.fill( "navigate.fork_" + side , { onto: onto , toward: toward } ).trim();
    if ( step.type === "depart" ) return step.road ? Format.fill( "navigate.depart_on" , { road: step.road } ) : I18n.get( "navigate.depart" );
    if ( step.type === "arrive" ) return I18n.get( "navigate.arrive" );
    if ( step.type === "waypoint" ) {
      const n = this.steps.filter( ( each ) => each.type === "waypoint" ).indexOf( step ) + 1;
      return Format.fill( "navigate.waypoint" , { n: n } );
    }
    if ( step.type === "continue" ) return step.road ? Format.fill( "navigate.continue_onto" , { road: step.road } ) : I18n.get( "navigate.continue" );
    return Format.fill( "navigate.turn_" + ( step.modifier || "straight" ) , { onto: onto } ).trim();
  },

  say( text ) {
    if ( this.muted() || !window.speechSynthesis || !text ) return;
    window.speechSynthesis.cancel();
    window.speechSynthesis.speak( new SpeechSynthesisUtterance( text ) );
  },

  // --- following the GPS ---------------------------------------------------------------

  onFix( fix ) {
    if ( !this.active || !this.line.length ) return;
    this.showGps( fix.accuracy > 100 ? Format.fill( "navigate.weak" , { m: Math.round( fix.accuracy ) } ) : "" , false );
    if ( !this.map ) return;
    this.follow( fix , true );
    this.me.update( this.dotFix( fix ) );
    if ( this.arrived ) return;

    // Ahead first (a little back, for a fix that wobbles), then the whole rest
    // of the line: after a tunnel or a gap the car may be well on.
    const lo = Geo.indexAt( this.cum , this.along - 50 );
    const hi = Geo.indexAt( this.cum , this.along + 1500 ) + 1;
    let on = Geo.snap( this.line , this.cum , fix.lat , fix.lon , Math.max( 0 , lo - 1 ) , hi );
    const limit = this.OFF_M + Math.min( fix.accuracy || 0 , this.OFF_SLACK_M );
    if ( !on || on.off > limit ) {
      const rest = Geo.snap( this.line , this.cum , fix.lat , fix.lon , Math.max( 0 , lo - 1 ) , this.line.length );
      if ( rest && ( !on || rest.off < on.off ) ) on = rest;
    }
    if ( !on ) return;
    if ( on.off > limit ) {
      this.offCount++;
      if ( this.offCount >= this.OFF_FIXES ) this.offRoute( fix );
      return;
    }
    this.offCount = 0;
    Dom.show( Dom.get( "nav-off-route" ) , false );
    // Only ever forward, bar a few metres of wobble.
    if ( on.along >= this.along - 30 ) {
      this.along = Math.max( this.along , on.along );
      this.at = [ on.lat , on.lon ];
    }
    while ( this.next < this.steps.length - 1 && this.steps[ this.next ].along <= this.along + 5 ) this.next++;
    const total = this.cum[ this.cum.length - 1 ] || 0;
    if ( total - this.along < this.ARRIVE_M ) {
      this.arrived = true;
      this.next = this.steps.length - 1;
      this.say( I18n.get( "navigate.arrived" ) );
      Gps.stop( "navigate" );
      this.release();
      if ( this.isLive() ) LiveNav.arrived();
    } else {
      this.prompt();
    }
    this.drawDone();
    this.renderNext();
  },

  // Speak the next step once at each distance (if the step is longer than
  // that: just after a turn, "in half a mile" would be wrong), and at it.
  prompt() {
    const step = this.steps[ this.next ];
    if ( !step ) return;
    const toTurn = step.along - this.along;
    const previous = this.steps[ this.next - 1 ];
    const length = previous ? step.along - previous.along : toTurn;
    const said = this.spoken[ this.next ] || ( this.spoken[ this.next ] = {} );
    const what = this.instruction( step );
    if ( this.hush ) {
      // Marked as said, so the next fix speaks only what is still to come.
      if ( toTurn <= this.SAY_NOW_M ) said.now = true;
      ( step.type === "off_ramp" ? this.SAY_AT_EXIT : this.SAY_AT ).forEach( ( at ) => { if ( toTurn <= at ) said[ at ] = true; } );
      return;
    }
    if ( toTurn <= this.SAY_NOW_M ) {
      if ( !said.now ) { said.now = true; this.say( what ); }
      return;
    }
    const sayAt = step.type === "off_ramp" ? this.SAY_AT_EXIT : this.SAY_AT;
    for ( const at of sayAt ) {
      if ( toTurn <= at && length > at + 100 && !said[ at ] ) {
        sayAt.forEach( ( each ) => { if ( each >= at ) said[ each ] = true; } );
        this.say( Format.fill( "navigate.in" , { distance: Format.distance( toTurn ) , what: what } ) );
        return;
      }
    }
  },

  offRoute( fix ) {
    // Live: maybe the car took another of the routes on offer (LiveNav).
    if ( this.isLive() ) {
      LiveNav.offRoute( fix , false );
      return;
    }
    if ( this.host ) {
      Dom.text( Dom.get( "nav-off-text" ) , I18n.get( "viewer.off_route" ) );
      Dom.show( Dom.get( "nav-off-route" ) , true );
      return;
    }
    const auto = Dom.get( "nav-auto" ).checked;
    if ( !navigator.onLine ) {
      // Nothing to plan with: say so, and reroute when the signal is back.
      Dom.text( Dom.get( "nav-off-text" ) , I18n.get( "navigate.reroute_offline" ) );
      Dom.show( Dom.get( "nav-off-route" ) , true );
      if ( auto ) this.pendingReroute = true;
      return;
    }
    Dom.text( Dom.get( "nav-off-text" ) , I18n.get( auto ? "navigate.off_route_auto" : "navigate.off_route" ) );
    Dom.show( Dom.get( "nav-off-route" ) , true );
    if ( auto ) this.reroute( false , fix );
  },

  // Plan the rest of the trip again from where the car is: to the stops
  // still ahead, with the trip's own options. now: the button, which does
  // not wait out REROUTE_MS.
  async reroute( now , fix ) {
    fix = fix || Gps.last;
    if ( !fix || this.rerouting || !this.trip || this.host ) return;
    if ( !navigator.onLine ) {
      Dom.text( Dom.get( "nav-off-text" ) , I18n.get( "navigate.reroute_offline" ) );
      Dom.show( Dom.get( "nav-off-route" ) , true );
      this.pendingReroute = true;
      return;
    }
    if ( !now && Date.now() - this.lastReroute < this.REROUTE_MS ) return;
    this.lastReroute = Date.now();
    this.rerouting = true;
    const end = this.line[ this.line.length - 1 ];
    // The stops ahead, on the line past where the car got to, and always the end.
    let from = 0;
    const ahead = [];
    ( this.trip.stops || [] ).forEach( ( stop ) => {
      const on = Geo.snap( this.line , this.cum , stop.lat , stop.lon , from , this.line.length );
      if ( !on ) return;
      from = on.index;
      if ( on.along > this.along + this.ARRIVE_M ) ahead.push( { lat: stop.lat , lon: stop.lon } );
    } );
    const last = ahead[ ahead.length - 1 ];
    if ( !last || Geo.metres( last.lat , last.lon , end[ 0 ] , end[ 1 ] ) > 30 ) ahead.push( { lat: end[ 0 ] , lon: end[ 1 ] } );
    const waypoints = [ { lat: fix.lat , lon: fix.lon } ].concat( ahead.slice( -( this.WAYPOINTS_MAX - 1 ) ) );
    const options = this.trip.options || {};
    const body = {
      waypoints: waypoints,
      penalty: options.penalty || 8,
      road_rules: options.road_rules || {},
      road_factors: options.road_factors,
      sources: options.sources || [ "ours" ],
      compare_fastest: false,
      alternatives: 1,
    };
    if ( !body.road_factors ) delete body.road_factors;
    Dom.text( Dom.get( "nav-off-text" ) , I18n.get( "navigate.rerouting" ) );
    try {
      const result = await Api.post( "/api/route" , body );
      const route = ( result.routes || [] ).find( ( each ) => !each.compare );
      if ( !route ) throw new Error( I18n.get( "navigate.reroute_failed" ) );
      const shape = result.shape || [];
      const stops = ( result.snapped || [] ).filter( ( point , index ) => !shape[ index ] ).slice( 1 ).map( ( point ) => ( { lat: point.lat , lon: point.lon } ) );
      this.load( Object.assign( {} , this.trip , {
        route: { runs: route.runs , steps: route.steps || [] , seconds: route.seconds , meters: route.meters },
        stops: stops,
      } ) , true );
      this.save();
      this.drawTrip( this.following );
      this.drawDone();
      Dom.show( Dom.get( "nav-off-route" ) , false );
      this.say( I18n.get( "navigate.rerouted" ) );
      this.render();
    } catch ( error ) {
      if ( error.offline ) {
        this.pendingReroute = true;
        Dom.text( Dom.get( "nav-off-text" ) , I18n.get( "navigate.reroute_offline" ) );
      } else {
        Dom.text( Dom.get( "nav-off-text" ) , Format.fill( "navigate.reroute_error" , { message: error.message } ) );
      }
    } finally {
      this.rerouting = false;
    }
  },

  // --- the screen stays on while driving ---------------------------------------------------

  async keepAwake() {
    if ( !( "wakeLock" in navigator ) || this.wake || this.arrived ) return;
    try {
      this.wake = await navigator.wakeLock.request( "screen" );
      this.wake.addEventListener( "release" , () => { this.wake = null; } );
    } catch ( error ) {
      this.wake = null;
    }
  },

  release() {
    if ( this.wake ) this.wake.release().catch( () => {} );
    this.wake = null;
  },
};
