// The phone's compass, for the Navigate screen when the car is stopped or
// crawling: GPS gives no heading then, so heading-up would freeze or spin.
//
// iOS asks the person first (DeviceOrientationEvent.requestPermission, from a
// tap) and gives webkitCompassHeading; Android Chrome gives an absolute
// alpha on deviceorientationabsolute. A plain deviceorientation that is not
// absolute is relative to however the phone started, so it is ignored.
//
// Readings are smoothed (a low-pass on the unit vector, so 359 and 1 average
// to 0, not 180) and passed on as a "compass" window event, at most every
// EMIT_MS and only when they move by MIN_CHANGE_DEG.
const Compass = {
  SMOOTH: 0.15,
  EMIT_MS: 100,
  MIN_CHANGE_DEG: 2,
  // iOS: a reading worse than this many degrees is left out.
  MAX_ERROR_DEG: 30,

  heading: null,
  time: 0,
  denied: false,
  listening: false,
  x: null,
  y: null,
  emitted: null,
  emittedAt: 0,

  supported() {
    return typeof window.DeviceOrientationEvent !== "undefined";
  },

  // Start listening; call from a tap (iOS asks then). Answers false when the
  // person said no or the device has no compass.
  async request() {
    if ( this.listening ) return true;
    if ( !this.supported() || this.denied ) return false;
    const ask = window.DeviceOrientationEvent.requestPermission;
    if ( typeof ask === "function" ) {
      try {
        if ( await ask.call( window.DeviceOrientationEvent ) !== "granted" ) {
          this.denied = true;
          return false;
        }
      } catch ( error ) {
        // Not from a tap, or refused: try again on the next tap.
        return false;
      }
    }
    this.handler = ( event ) => this.onReading( event );
    this.eventName = "ondeviceorientationabsolute" in window ? "deviceorientationabsolute" : "deviceorientation";
    window.addEventListener( this.eventName , this.handler );
    this.listening = true;
    return true;
  },

  stop() {
    if ( this.listening ) window.removeEventListener( this.eventName , this.handler );
    this.listening = false;
    this.heading = null;
    this.x = this.y = this.emitted = null;
  },

  // A heading read in the last few seconds, else null.
  fresh( maxAgeMs ) {
    return this.heading !== null && Date.now() - this.time < ( maxAgeMs || 2000 ) ? this.heading : null;
  },

  screenAngle() {
    const orientation = window.screen && window.screen.orientation;
    if ( orientation && typeof orientation.angle === "number" ) return orientation.angle;
    return typeof window.orientation === "number" ? window.orientation : 0;
  },

  onReading( event ) {
    let raw = null;
    if ( typeof event.webkitCompassHeading === "number" ) {
      if ( typeof event.webkitCompassAccuracy === "number" && ( event.webkitCompassAccuracy < 0 || event.webkitCompassAccuracy > this.MAX_ERROR_DEG ) ) return;
      raw = event.webkitCompassHeading;
    } else if ( typeof event.alpha === "number" && ( event.absolute || event.type === "deviceorientationabsolute" ) ) {
      raw = 360 - event.alpha;
    }
    if ( raw === null ) return;
    // The readings are for the phone held upright; a phone on its side
    // (a car mount in landscape) points the top of the screen elsewhere.
    const deg = ( raw + this.screenAngle() + 720 ) % 360;
    const rad = deg * Math.PI / 180;
    if ( this.x === null ) {
      this.x = Math.sin( rad );
      this.y = Math.cos( rad );
    } else {
      this.x += this.SMOOTH * ( Math.sin( rad ) - this.x );
      this.y += this.SMOOTH * ( Math.cos( rad ) - this.y );
    }
    this.heading = ( Math.atan2( this.x , this.y ) * 180 / Math.PI + 360 ) % 360;
    this.time = Date.now();
    const now = this.time;
    const moved = this.emitted === null ? Infinity : Math.abs( ( this.heading - this.emitted + 540 ) % 360 - 180 );
    if ( now - this.emittedAt < this.EMIT_MS || moved < this.MIN_CHANGE_DEG ) return;
    this.emitted = this.heading;
    this.emittedAt = now;
    window.dispatchEvent( new CustomEvent( "compass" , { detail: { heading: this.heading } } ) );
  },
};
