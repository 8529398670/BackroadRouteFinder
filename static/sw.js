// The service worker: what lets a downloaded route be driven with no signal.
// Registered by app.js on a secure page, scope "/".
//
// Online, nothing changes: the page and its files still come from the server
// first (the "always fresh" rule: a deploy shows on the next load), and a copy
// of each is kept in SHELL for when the network is gone. The API is never
// kept -- it is personal data -- except the language file, which every screen
// needs to say anything.
//
// Map tiles: only OpenFreeMap's, and only what an offline download put in
// TILES (offline.js). Those are served from the cache first; any other tile
// goes to the network and is not stored, so browsing the map does not quietly
// fill the phone. Their URLs carry the data's version
// (/planet/20261122_124456_pt/14/x/y.pbf), which OpenFreeMap changes every few
// weeks, so tiles are stored under the version-free /planet/_/14/x/y.pbf and a
// newer style still finds them. OpenFreeMap's style, TileJSON, sprites and
// fonts are small and kept in OFM network-first.
//
// This server's own tiles (/tiles/, app/routes/tiles.py), for those who picked
// them: the same rule, in SELF_TILES, kept under the URL without its ?v= (the
// tile set's version, which a new cut changes) so a download outlives a
// recut. Their tiles.json, fonts and sprites are kept in SELF_STATIC
// network-first.
//
// OpenStreetMap's own tile servers are never cached: their usage policy
// forbids fetching tiles ahead of use. Nor is Google's map, whose terms forbid
// storing it: its tiles are under /api/ (app/routes/google_map.py), which
// goes straight through.
//
// Every cross-origin request here is a CORS one (OpenFreeMap answers with
// access-control-allow-origin: *), so the page's Cross-Origin-Embedder-Policy
// still holds for what comes out of the cache.
const VERSION = "shell-v2";
const SHELL = VERSION;
const OFM = "ofm-static-v1";
const TILES = "ofm-tiles-v1";
const NETWORK_TIMEOUT_MS = 4000;
const OFM_HOST = "tiles.openfreemap.org";
const SELF_TILES = "self-tiles-v1";
const SELF_STATIC = "self-static-v1";
const FIXED = [
  "/",
  "/index.html",
  "/manifest.webmanifest",
  "/icon.svg",
  "/icon-192.png",
  "/icon-512.png",
  "/apple-touch-icon.png",
  "/vendor/maplibre/maplibre-gl-csp.js",
  "/vendor/maplibre/maplibre-gl-csp-worker.js",
  "/vendor/maplibre/maplibre-gl.css",
  "/vendor/fonts/bootstrap-icons.woff2",
  "/vendor/fonts/bootstrap-icons.woff",
  "/api/language",
];
// Paths that are not the app's page (static_files.py, middleware.static_asset).
const NOT_PAGES = [ "/api/" , "/login/" , "/join/" , "/mcp" ];

// Every script and stylesheet index.html loads, read from the page itself so
// the list cannot fall behind it.
async function shellFiles() {
  const files = new Set( FIXED );
  try {
    const page = await ( await fetch( "/index.html" , { cache: "no-cache" } ) ).text();
    const found = page.matchAll( /(?:src|href)="(\/[^"]+)"/g );
    for ( const match of found ) files.add( match[ 1 ] );
  } catch ( error ) {
    // Offline while installing: the fixed list is cached as it comes.
  }
  return Array.from( files );
}

self.addEventListener( "install" , ( event ) => {
  event.waitUntil( ( async () => {
    const cache = await caches.open( SHELL );
    // One at a time, so one missing file does not stop the rest.
    for ( const path of await shellFiles() ) {
      try {
        await cache.add( new Request( path , { cache: "no-cache" , credentials: "same-origin" } ) );
      } catch ( error ) { /* a file this deployment does not serve */ }
    }
    await self.skipWaiting();
  } )() );
} );

self.addEventListener( "activate" , ( event ) => {
  event.waitUntil( ( async () => {
    for ( const name of await caches.keys() ) {
      if ( name.startsWith( "shell-" ) && name !== SHELL ) await caches.delete( name );
    }
    await self.clients.claim();
  } )() );
} );

function timeout( promise , ms ) {
  return new Promise( ( resolve , reject ) => {
    const timer = setTimeout( () => reject( new Error( "timeout" ) ) , ms );
    promise.then( ( value ) => { clearTimeout( timer ); resolve( value ); } , ( error ) => { clearTimeout( timer ); reject( error ); } );
  } );
}

// The server first, its answer kept; the kept copy when it cannot be reached.
async function networkFirst( request , cacheName , key , ms ) {
  const cache = await caches.open( cacheName );
  try {
    const response = await ( ms ? timeout( fetch( request ) , ms ) : fetch( request ) );
    if ( response.ok ) cache.put( key || request , response.clone() ).catch( () => {} );
    return response;
  } catch ( error ) {
    const kept = await cache.match( key || request , { ignoreVary: true } );
    if ( kept ) return kept;
    throw error;
  }
}

// The version-free key a tile is kept under (see the top of the file).
function tileKey( url ) {
  return url.origin + url.pathname.replace( /^\/planet\/[^/]+\// , "/planet/_/" );
}

async function tile( request , url ) {
  const kept = await ( await caches.open( TILES ) ).match( tileKey( url ) );
  if ( kept ) return kept;
  return fetch( request );
}

async function selfTile( request , url ) {
  const kept = await ( await caches.open( SELF_TILES ) ).match( url.origin + url.pathname );
  if ( kept ) return kept;
  return fetch( request );
}

function isPage( request , url ) {
  return request.mode === "navigate" && !NOT_PAGES.some( ( prefix ) => url.pathname.startsWith( prefix ) );
}

self.addEventListener( "fetch" , ( event ) => {
  const request = event.request;
  if ( request.method !== "GET" ) return;
  const url = new URL( request.url );

  if ( url.origin === self.location.origin ) {
    if ( isPage( request , url ) ) {
      // Any screen (/plan, /routes, /navigate) is the same page.
      event.respondWith( networkFirst( request , SHELL , "/index.html" , NETWORK_TIMEOUT_MS ) );
      return;
    }
    if ( url.pathname === "/api/language" ) {
      event.respondWith( networkFirst( request , SHELL , "/api/language" ) );
      return;
    }
    if ( url.pathname.startsWith( "/tiles/" ) ) {
      if ( /^\/tiles\/\d+\/\d+\/\d+\.mvt$/.test( url.pathname ) ) {
        event.respondWith( selfTile( request , url ) );
      } else {
        event.respondWith( networkFirst( request , SELF_STATIC , url.origin + url.pathname ) );
      }
      return;
    }
    if ( url.pathname.startsWith( "/api/" ) || NOT_PAGES.some( ( prefix ) => url.pathname.startsWith( prefix ) ) ) return;
    if ( /\.[^/]+$/.test( url.pathname ) ) {
      event.respondWith( networkFirst( request , SHELL , url.pathname ) );
    }
    return;
  }

  if ( url.hostname === OFM_HOST ) {
    if ( /^\/planet\/[^/]+\/\d+\/\d+\/\d+\.pbf$/.test( url.pathname ) ) {
      event.respondWith( tile( request , url ) );
      return;
    }
    event.respondWith( networkFirst( request , OFM ) );
  }
  // Anything else (tile.openstreetmap.org above all) goes straight through.
} );

self.addEventListener( "message" , ( event ) => {
  if ( event.data && event.data.type === "version" && event.ports[ 0 ] ) event.ports[ 0 ].postMessage( VERSION );
} );
