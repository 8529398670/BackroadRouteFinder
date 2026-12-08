// Which map tiles a route needs to be driven with no signal: plain maths, no
// page or network, so scripts/check_tiles.js can test it in Node.
//
// Tiles are OpenFreeMap's vector tiles (the "english" basemap, basemap.js),
// the only map here whose terms allow fetching ahead; OpenStreetMap's own tile
// servers forbid it. Its vector tiles stop at zoom 14 and MapLibre draws them
// larger past that, and MapLibre runs one zoom below Leaflet (512 px tiles), so
// Leaflet zoom z needs vector zoom min(z - 1, 14). This server's own tiles
// (Protomaps', settings.vector_max_z 15) go one zoom further, and have no
// raster.
//
// A download is:
// - the corridor: every tile within width/2 of the line, zoom CORRIDOR_MIN_Z
//   up to the chosen detail;
// - an overview (optional): the whole trip's box at low zooms, so zooming out
//   still shows where things are, and a wider strip at the middle zooms;
// - the natural_earth shaded-relief raster the style draws at zooms 0-6.
const OfflineTiles = {
  VECTOR_MAX_Z: 14,
  CORRIDOR_MIN_Z: 9,
  OVERVIEW_MAX_Z: 8,
  OVERVIEW_MAX_TILES: 300,
  OVERVIEW_STRIP_M: 10000,
  OVERVIEW_STRIP_Z: [ 9 , 10 ],
  RASTER_MAX_Z: 6,
  MAX_TILES: 15000,
  MAX_LAT: 85.05113,
  EARTH_M: 40075016.686,
  // Rough bytes per tile, by zoom, for the estimate before downloading
  // (measured: a 42 km route through Columbus averaged 17 KB a tile; a
  // little over, so the estimate errs on the large side).
  BYTES: { 15: 35000 , 14: 20000 , 13: 28000 , 12: 28000 , low: 40000 , raster: 15000 },

  lon2x( lon , z ) {
    const n = Math.pow( 2 , z );
    const x = Math.floor( ( lon + 180 ) / 360 * n );
    return ( ( x % n ) + n ) % n;
  },

  lat2y( lat , z ) {
    const n = Math.pow( 2 , z );
    const clamped = Math.max( -this.MAX_LAT , Math.min( this.MAX_LAT , lat ) );
    const rad = clamped * Math.PI / 180;
    const y = Math.floor( ( 1 - Math.log( Math.tan( rad ) + 1 / Math.cos( rad ) ) / Math.PI ) / 2 * n );
    return Math.max( 0 , Math.min( n - 1 , y ) );
  },

  // Metres across one tile at zoom z, at latitude lat.
  tileMetres( z , lat ) {
    return this.EARTH_M * Math.cos( lat * Math.PI / 180 ) / Math.pow( 2 , z );
  },

  metres( a , b ) {
    const rad = Math.PI / 180;
    const x = ( b[ 1 ] - a[ 1 ] ) * Math.cos( ( a[ 0 ] + b[ 0 ] ) / 2 * rad );
    return Math.hypot( x , b[ 0 ] - a[ 0 ] ) * 111195;
  },

  // Points along the line no more than step metres apart.
  densify( line , step ) {
    const out = [];
    for ( let i = 0 ; i < line.length ; i++ ) {
      if ( i === 0 ) { out.push( line[ 0 ] ); continue; }
      const a = line[ i - 1 ];
      const b = line[ i ];
      const parts = Math.max( 1 , Math.ceil( this.metres( a , b ) / step ) );
      for ( let k = 1 ; k <= parts ; k++ ) out.push( [ a[ 0 ] + ( b[ 0 ] - a[ 0 ] ) * k / parts , a[ 1 ] + ( b[ 1 ] - a[ 1 ] ) * k / parts ] );
    }
    return out;
  },

  // The tiles ("z/x/y") within widthM / 2 of the line, at zooms zMin..zMax.
  corridor( line , widthM , zMin , zMax , into ) {
    const out = into || new Set();
    if ( !line.length ) return out;
    const half = widthM / 2;
    for ( let z = zMin ; z <= zMax ; z++ ) {
      const lat0 = line[ 0 ][ 0 ];
      const step = Math.max( 5 , Math.min( half / 2 , this.tileMetres( z , lat0 ) / 4 ) );
      const reach = half + step;
      this.densify( line , step ).forEach( ( p ) => {
        const dLat = reach / 111195;
        const dLon = reach / ( 111195 * Math.max( 0.01 , Math.cos( p[ 0 ] * Math.PI / 180 ) ) );
        const x0 = this.lon2x( p[ 1 ] - dLon , z );
        const x1 = this.lon2x( p[ 1 ] + dLon , z );
        const y0 = this.lat2y( p[ 0 ] + dLat , z );
        const y1 = this.lat2y( p[ 0 ] - dLat , z );
        const n = Math.pow( 2 , z );
        // Across the antimeridian x1 is below x0: walk round.
        const xs = [];
        for ( let x = x0 ; ; x = ( x + 1 ) % n ) {
          xs.push( x );
          if ( x === x1 || xs.length > n ) break;
        }
        for ( const x of xs ) for ( let y = y0 ; y <= y1 ; y++ ) out.add( z + "/" + x + "/" + y );
      } );
    }
    return out;
  },

  // Every tile of the line's box (padded by padShare of its size) at zMin..zMax.
  bbox( line , zMin , zMax , padShare , into ) {
    const out = into || new Set();
    if ( !line.length ) return out;
    let south = 90 , north = -90 , west = 180 , east = -180;
    line.forEach( ( p ) => {
      south = Math.min( south , p[ 0 ] ); north = Math.max( north , p[ 0 ] );
      west = Math.min( west , p[ 1 ] ); east = Math.max( east , p[ 1 ] );
    } );
    const padLat = ( north - south ) * ( padShare || 0 );
    const padLon = ( east - west ) * ( padShare || 0 );
    for ( let z = zMin ; z <= zMax ; z++ ) {
      const x0 = this.lon2x( west - padLon , z ) , x1 = this.lon2x( east + padLon , z );
      const y0 = this.lat2y( north + padLat , z ) , y1 = this.lat2y( south - padLat , z );
      for ( let x = x0 ; x <= x1 ; x++ ) for ( let y = y0 ; y <= y1 ; y++ ) out.add( z + "/" + x + "/" + y );
    }
    return out;
  },

  // What a download takes. settings: { width_m, max_zoom (Leaflet's), overview,
  // vector_max_z (the tiles' own deepest zoom, default VECTOR_MAX_Z), raster
  // (false: the map has none) }.
  // Answers { vector: ["z/x/y"...], raster: [...], perZoom: { z: count } }.
  plan( line , settings ) {
    const deepest = settings.vector_max_z || this.VECTOR_MAX_Z;
    const top = Math.max( this.CORRIDOR_MIN_Z , Math.min( ( settings.max_zoom || 16 ) - 1 , deepest ) );
    const vector = new Set();
    this.corridor( line , settings.width_m || 1000 , this.CORRIDOR_MIN_Z , top , vector );
    const raster = new Set();
    if ( settings.overview !== false ) {
      // The whole box at the highest overview zoom that keeps it small.
      let overTop = this.OVERVIEW_MAX_Z;
      while ( overTop > 0 && this.bbox( line , 0 , overTop , 0.1 ).size > this.OVERVIEW_MAX_TILES ) overTop--;
      this.bbox( line , 0 , overTop , 0.1 , vector );
      this.corridor( line , this.OVERVIEW_STRIP_M , this.OVERVIEW_STRIP_Z[ 0 ] , Math.min( this.OVERVIEW_STRIP_Z[ 1 ] , top ) , vector );
      if ( settings.raster !== false ) this.bbox( line , 0 , Math.min( overTop , this.RASTER_MAX_Z ) , 0.1 , raster );
    }
    const perZoom = {};
    vector.forEach( ( key ) => { const z = key.split( "/" )[ 0 ]; perZoom[ z ] = ( perZoom[ z ] || 0 ) + 1; } );
    return { vector: Array.from( vector ) , raster: Array.from( raster ) , perZoom: perZoom };
  },

  estimate( plan ) {
    let bytes = 0;
    Object.keys( plan.perZoom ).forEach( ( z ) => {
      const each = this.BYTES[ z ] || ( Number( z ) > 15 ? this.BYTES[ 15 ] : this.BYTES.low );
      bytes += each * plan.perZoom[ z ];
    } );
    bytes += plan.raster.length * this.BYTES.raster;
    return { tiles: plan.vector.length + plan.raster.length , bytes: bytes };
  },
};
