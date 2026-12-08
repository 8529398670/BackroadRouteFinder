#!/usr/bin/env node
// Checks the tile maths behind offline downloads (static/js/offline_tiles.js):
// tile numbers, the corridor along a route, and the zoom and size limits.
// node scripts/check_tiles.js
const assert = require( "assert" );
const fs = require( "fs" );
const path = require( "path" );
const vm = require( "vm" );

const source = fs.readFileSync( path.join( __dirname , ".." , "static" , "js" , "offline_tiles.js" ) , "utf8" );
const page = {};
vm.createContext( page );
vm.runInContext( source + "\nglobalThis.OfflineTiles = OfflineTiles;" , page );
const T = page.OfflineTiles;

const checks = [];
function check( name , run ) { checks.push( [ name , run ] ); }

// The standard slippy-map numbering, worked out here independently.
function slippy( lat , lon , z ) {
  const n = 2 ** z;
  const rad = lat * Math.PI / 180;
  return [ Math.floor( ( lon + 180 ) / 360 * n ) , Math.floor( ( 1 - Math.asinh( Math.tan( rad ) ) / Math.PI ) / 2 * n ) ];
}

check( "zoom 0 is one tile" , () => {
  assert.strictEqual( T.lon2x( -83 , 0 ) , 0 );
  assert.strictEqual( T.lat2y( 40 , 0 ) , 0 );
} );

check( "zoom 1 quadrants" , () => {
  assert.deepStrictEqual( [ T.lon2x( 0.1 , 1 ) , T.lat2y( 0.1 , 1 ) ] , [ 1 , 0 ] );
  assert.deepStrictEqual( [ T.lon2x( -0.1 , 1 ) , T.lat2y( -0.1 , 1 ) ] , [ 0 , 1 ] );
} );

check( "Columbus at zoom 14 matches the slippy formula" , () => {
  const [ x , y ] = slippy( 39.9612 , -82.9988 , 14 );
  assert.deepStrictEqual( [ T.lon2x( -82.9988 , 14 ) , T.lat2y( 39.9612 , 14 ) ] , [ x , y ] );
} );

check( "latitude is clamped at the map's edge" , () => {
  assert.strictEqual( T.lat2y( 89.9 , 5 ) , 0 );
  assert.strictEqual( T.lat2y( -89.9 , 5 ) , 31 );
} );

// 10 km due east at 40N; at z14 a tile is about 1.87 km across there.
const east = [ [ 40 , -83 ] , [ 40 , -83 + 10000 / ( 111195 * Math.cos( 40 * Math.PI / 180 ) ) ] ];

check( "a 10 km line at zoom 14, 1 km wide, is a short band of tiles" , () => {
  const tiles = T.corridor( east , 1000 , 14 , 14 );
  // 10 km / 1.87 km = 5.3 columns, so 6-7; 1 km tall is 1-2 rows.
  assert.ok( tiles.size >= 6 && tiles.size <= 16 , "got " + tiles.size );
  const ys = new Set( Array.from( tiles ).map( ( key ) => Number( key.split( "/" )[ 2 ] ) ) );
  const xs = Array.from( tiles ).map( ( key ) => Number( key.split( "/" )[ 1 ] ) );
  assert.ok( ys.size <= 2 );
  // Contiguous: every column between the ends is there.
  for ( let x = Math.min( ...xs ) ; x <= Math.max( ...xs ) ; x++ ) assert.ok( xs.includes( x ) , "missing column " + x );
} );

check( "a wider corridor never has fewer tiles" , () => {
  const narrow = T.corridor( east , 500 , 10 , 14 ).size;
  const wide = T.corridor( east , 3000 , 10 , 14 ).size;
  assert.ok( wide >= narrow , wide + " < " + narrow );
} );

check( "detail past zoom 15 adds no vector tiles (they stop at 14)" , () => {
  const at16 = T.plan( east , { width_m: 1000 , max_zoom: 16 , overview: false } );
  const at18 = T.plan( east , { width_m: 1000 , max_zoom: 18 , overview: false } );
  assert.strictEqual( Math.max( ...Object.keys( at16.perZoom ).map( Number ) ) , 14 );
  assert.strictEqual( at18.vector.length , at16.vector.length );
  const at12 = T.plan( east , { width_m: 1000 , max_zoom: 12 , overview: false } );
  assert.strictEqual( Math.max( ...Object.keys( at12.perZoom ).map( Number ) ) , 11 );
} );

check( "the overview of a long trip stays small" , () => {
  // Seattle to Miami, corner to corner of the country.
  const long = [ [ 47.61 , -122.33 ] , [ 25.76 , -80.19 ] ];
  const box = T.bbox( long , 0 , T.OVERVIEW_MAX_Z , 0.1 ).size;
  const plan = T.plan( long , { width_m: 1000 , max_zoom: 16 , overview: true } );
  const low = Object.keys( plan.perZoom ).filter( ( z ) => Number( z ) <= T.OVERVIEW_MAX_Z ).reduce( ( sum , z ) => sum + plan.perZoom[ z ] , 0 );
  assert.ok( low <= T.OVERVIEW_MAX_TILES , "overview " + low );
  assert.ok( box > T.OVERVIEW_MAX_TILES , "the test trip should be long enough to need trimming" );
  assert.ok( plan.raster.length > 0 );
} );

check( "x wraps across the antimeridian" , () => {
  // A point just west of the line, with a corridor reaching past it.
  const tiles = T.corridor( [ [ 0 , 179.9995 ] ] , 4000 , 5 , 5 );
  const xs = new Set( Array.from( tiles ).map( ( key ) => Number( key.split( "/" )[ 1 ] ) ) );
  assert.ok( xs.has( 31 ) && xs.has( 0 ) , Array.from( xs ).join( "," ) );
  assert.ok( xs.size <= 2 );
} );

check( "the estimate counts every tile" , () => {
  const plan = T.plan( east , { width_m: 1000 , max_zoom: 16 , overview: true } );
  const estimate = T.estimate( plan );
  assert.strictEqual( estimate.tiles , plan.vector.length + plan.raster.length );
  assert.ok( estimate.bytes > 0 );
} );

let failed = 0;
checks.forEach( ( [ name , run ] ) => {
  try {
    run();
    console.log( "ok   " + name );
  } catch ( error ) {
    failed++;
    console.log( "FAIL " + name + ": " + error.message );
  }
} );
if ( failed ) {
  console.log( failed + " of " + checks.length + " failed" );
  process.exit( 1 );
}
console.log( "all " + checks.length + " passed" );
