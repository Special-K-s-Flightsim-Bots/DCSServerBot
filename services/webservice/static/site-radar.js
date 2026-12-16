/* site-radar.js — the live map page.
 *
 * Everything is drawn in screen space: one panel-relative transform positions the base, and the
 * overlay is redrawn on every camera change or frame so symbols and type keep a constant size at
 * any zoom. Tracks arrive as DCS metres on an `event: frame` Server-Sent Events stream; a keyframe
 * is the first frame of every connection and carries each track's trail, and an epoch change (the
 * mission reloaded) wipes the picture because `e` moved.
 */
(function () {
  'use strict';

  var scopeEl = document.getElementById('scope');
  var BOOT = scopeEl && scopeEl.dataset.boot ? JSON.parse(scopeEl.dataset.boot) : {};
  var EXTENT = BOOT.extent || {};

  var mapEl = document.getElementById('map');
  var mctx = mapEl && mapEl.getContext ? mapEl.getContext('2d') : null;
  var dpr = Math.max(1, Math.min(3, window.devicePixelRatio || 1));
  var ovEl = document.getElementById('overlay');
  var cardEl = document.getElementById('card');
  var emptyEl = document.getElementById('empty');
  var pausedEl = document.getElementById('paused-band');
  var hasMap = !!(mapEl && ovEl);
  var mapLost = false;

  var CO = { blue: '#58a6ff', red: '#f85149', neutral: '#8b98a8', violet: '#b083f0' };
  // the colour IS the side: naming it FRIENDLY/HOSTILE claims a coalition the reader may not be in
  var CO_WORD = { blue: 'BLUE', red: 'RED', neutral: 'NEUTRAL', violet: 'WEAPON' };

  // ---- projection: DCS metres -> base pixels, at the manifest's finest level ----
  var levels = EXTENT.levels && EXTENT.levels.length ? EXTENT.levels : [0];
  var maxLevel = Math.max.apply(null, levels);
  var side = Math.pow(2, maxLevel);
  var tilePx = EXTENT.tile_px || 256;
  var imgW = side * tilePx, imgH = side * tilePx;
  var worldW = EXTENT.worldW || 1048576;
  var mpp = worldW / imgW;                    // metres per base pixel
  var originX = EXTENT.originX != null ? EXTENT.originX : 0;
  var originY = EXTENT.originY != null ? EXTENT.originY : 0;
  var minX = originX - worldW;
  var maxZ = originY + worldW;
  // the manifest's origin z arrives as originY; the bake puts easting on the horizontal and
  // northing down the vertical (x = north, z = east), which is what a north-up map needs
  var originZ = originY;

  var cam = { s: 1, tx: 0, ty: 0 };
  var vw = 0, vh = 0;

  //: ``cats`` is which drawing classes are shown. Decluttering a busy map is a per-operator habit,
  //: so the choice is kept in the browser, not in the config.
  var view = { symbols: 'chevron', labels: 'full', coast: true, bases: true, bull: true,
               cats: { air: true, rotary: true, ship: true, ground: true } };
  var COALITIONS = ['blue', 'red'];
  var COALITION_INK = { blue: '#5aa9ff', red: '#ff6b6b' };
  var state = { connected: false, live: false, stream: '', hz: 0, seen: [], hover: null,
                pinned: null, epoch: null, missingTiles: false, placed: false, age: 0, at: 0 };

  var TRACKS = [];         // the current picture: {id, cs, pilot, type, short, cat, co, x, z, hdg, alt, spd, trail}
  var WEAPONS = [];
  /* The airfields the telemetry names, with the elevation of each: the only ground height the map
   * knows. Sent on a keyframe as `a`, because the fog rule may cut an aerodrome's own track. */
  var AIRBASES = [];
  var FOG = document.getElementById('st-fog').textContent;

  /* The measurement line: the two contacts it joins, held by ID and re-resolved on every render,
   * because a keyframe empties TRACKS and refills it with new objects. ``linkDrag`` is the press
   * that is still being dragged; ``suppressClick`` swallows the click the release would send, and
   * the next press clears it so a click with no drag behind it is never lost. */
  var link = null;
  var linkDrag = null;
  var suppressClick = false;

  /* ------------------------------------------------------------------ projection */

  function project(x, z) { return { x: (z - originZ) / mpp, y: (originX - x) / mpp }; }
  function toScreen(p) { return { x: p.x * cam.s + cam.tx, y: p.y * cam.s + cam.ty }; }
  function unproject(px, py) {
    var bx = (px - cam.tx) / cam.s, by = (py - cam.ty) / cam.s;
    return { x: originX - by * mpp, z: originZ + bx * mpp };
  }
  function pxPerNm() { return (1852 / mpp) * cam.s; }
  function f(n) { return Math.round(n * 10) / 10; }

  /* ------------------------------------------------------------------ camera */

  /* The theatre, not the world square, is what the camera fits and clamps to. The bake lays every
   * terrain into one 2^20 m square with the theatre in a corner of it, so fitting the square shows
   * a map in one corner and empty void around it — and the void reads as "the tiles do not fit". */
  var BBOX = (EXTENT.bbox && EXTENT.bbox.length === 4) ? EXTENT.bbox : null;  // [min_z, min_x, max_z, max_x]

  function fitBox() {
    if (!imgW) return null;
    if (!BBOX) return { x0: 0, y0: 0, x1: imgW, y1: imgH };
    var a = project(BBOX[1], BBOX[2]), b = project(BBOX[3], BBOX[0]);
    return { x0: Math.min(a.x, b.x), y0: Math.min(a.y, b.y),
             x1: Math.max(a.x, b.x), y1: Math.max(a.y, b.y) };
  }

  function fitCentre() {
    if (BBOX) return { x: (BBOX[1] + BBOX[3]) / 2, z: (BBOX[0] + BBOX[2]) / 2 };
    return { x: minX + worldW / 2, z: maxZ - worldW / 2 };
  }

  function minScale() {
    var box = fitBox();
    if (!box) return 1;
    var w = Math.max(1, box.x1 - box.x0), h = Math.max(1, box.y1 - box.y0);
    return Math.max(vw / w, vh / h);
  }

  function clampCam() {
    var box = fitBox();
    if (!box) return;
    var w = (box.x1 - box.x0) * cam.s, h = (box.y1 - box.y0) * cam.s;
    if (w <= vw) cam.tx = (vw - w) / 2 - box.x0 * cam.s;
    else cam.tx = Math.min(-box.x0 * cam.s, Math.max(vw - box.x1 * cam.s, cam.tx));
    if (h <= vh) cam.ty = (vh - h) / 2 - box.y0 * cam.s;
    else cam.ty = Math.min(-box.y0 * cam.s, Math.max(vh - box.y1 * cam.s, cam.ty));
  }

  function setScale(s, ax, ay) {
    s = Math.min(6.0, Math.max(minScale(), s));
    if (ax === undefined) { ax = vw / 2; ay = vh / 2; }
    var k = s / cam.s;
    cam.tx = ax - (ax - cam.tx) * k;
    cam.ty = ay - (ay - cam.ty) * k;
    cam.s = s;
    clampCam();
    render();
  }

  function centreOn(x, z, s) {
    if (s) cam.s = Math.min(6.0, Math.max(minScale(), s));
    var p = project(x, z);
    cam.tx = vw / 2 - p.x * cam.s;
    cam.ty = vh / 2 - p.y * cam.s;
    clampCam();
    render();
  }

  /* ------------------------------------------------------------------ formatting */

  /* An absent value is a dash: a track with no speed must not read as a stopped aircraft. */
  var ABSENT = '\u2014';

  function missing(n) { return n == null || (typeof n === 'number' && !isFinite(n)); }
  function num(n) { return missing(n) ? ABSENT : Math.round(n).toLocaleString('en-US'); }

  /* An aircraft's own feet only say where the ground is at an airfield: an aerodrome at that
   * position within 30 m of its altitude is the field it stands on. Nothing else on the map reports
   * its terrain height, so away from a field the ground height is unknown and no guess is made. */
  var AERODROME_RANGE = 2000;   // metres: further from any field, a rotary is not standing on one
  var AERODROME_ALT = 30;       // metres: within this of the field's elevation is on the ground

  function onAerodrome(t) {
    if (missing(t.x) || missing(t.z) || missing(t.alt)) return false;
    for (var i = 0; i < AIRBASES.length; i++) {
      var base = AIRBASES[i];
      if (missing(base.x) || missing(base.z) || missing(base.alt)) continue;
      if (Math.abs(t.alt - base.alt) > AERODROME_ALT) continue;
      if (Math.hypot(t.x - base.x, t.z - base.z) <= AERODROME_RANGE) return true;
    }
    return false;
  }

  /* A fixed-wing aircraft with no ground speed cannot be holding altitude: the feet it reports are
   * the field it stands on, not a level it is flying. Rotary needs more than a speed — a helicopter
   * hovers at 0 kt — so it is parked only where it sits at a field's own elevation. A silent
   * contact is excluded too: its speed is an ease decaying to zero, which is a stalled feed and not
   * evidence of being parked, so it keeps its altitude. */
  function grounded(t) {
    if (missing(t.spd) || t.spd >= 5) return false;
    if ((t.silent || 0) > SILENT_AFTER) return false;
    if (t.cat === 'air') return true;
    if (t.cat === 'rotary') return onAerodrome(t);
    return false;
  }
  function altText(t) {
    if (t.cat === 'ground' || t.cat === 'ship') return 'GND';
    if (grounded(t)) return 'GND';
    return missing(t.alt) ? ABSENT : num(t.alt) + ' ft';
  }
  /* An AI aircraft carries its own name in ``Pilot``, so the card claimed a pilot for a drone: a
   * pilot that IS the unit or its group names nobody. */
  function pilotOf(t) {
    var pilot = (t.pilot || '').trim();
    if (!pilot) return '';
    var lower = pilot.toLowerCase();
    if (lower === (t.cs || '').trim().toLowerCase()) return '';
    if (lower === (t.group || '').trim().toLowerCase()) return '';
    return pilot;
  }

  /* The icon prints the level a controller reads, not the exact foot: FL250, and feet only below
   * 5,000 where a flight level would be meaningless. The card keeps the exact figure. */
  function altLabel(t) {
    if (t.cat === 'ground' || t.cat === 'ship') return 'GND';
    if (grounded(t)) return 'GND';
    if (missing(t.alt)) return ABSENT;
    return t.alt >= 5000 ? 'FL' + Math.round(t.alt / 100) : num(t.alt) + ' ft';
  }

  function speedText(t) { return missing(t.spd) ? ABSENT : num(t.spd) + ' kt'; }
  function hdgText(t) {
    return missing(t.hdg) ? ABSENT : String(Math.round(t.hdg)).padStart(3, '0') + '\u00b0';
  }
  function mach(t) {
    if (t.cat === 'ground' || t.cat === 'ship') return null;
    if (missing(t.alt) || missing(t.spd)) return null;
    var a = 661 - 0.0024 * t.alt;
    return a > 0 ? (t.spd / a).toFixed(2) : null;
  }
  function dms(v, pos, neg) {
    var h = v >= 0 ? pos : neg; v = Math.abs(v);
    var d = Math.floor(v), m = (v - d) * 60;
    return d + '\u00b0' + m.toFixed(1).padStart(4, '0') + '\u2032' + h;
  }

  /* ------------------------------------------------------------------ symbols */

  /* ------------------------------------------------------------------ base tiles */

  /* The base is the baked quadtree named by BOOT.extent.levels: the finest level whose tile is
   * still at least MIN_TILE px on screen, so a zoom step never turns the map into a blur. */
  var MIN_TILE = 110;

  function chevron(t) {
    var c = CO[t.co] || CO.neutral;
    var vlen = Math.min(44, Math.max(9, t.spd / 60 * pxPerNm() * 0.55));
    var out = '';
    if (t.spd > 0) {
      out += '<line class="vv" x1="0" y1="0" x2="0" y2="' + f(-vlen) + '" stroke="' + c + '"/>' +
             '<line class="vv-tick" x1="-3.6" y1="' + f(-vlen) + '" x2="3.6" y2="' + f(-vlen) + '" stroke="' + c + '"/>';
    }
    if (t.cat === 'air') {
      out += '<path class="sym" d="M0,-8.4 L6.4,6.4 L0,2.9 L-6.4,6.4 Z" fill="' + c + '"/>';
    } else if (t.cat === 'rotary') {
      out += '<circle class="sym" cx="0" cy="0" r="4.6" fill="none" stroke="' + c + '"/>' +
             '<path class="blade" d="M-7,-7 L7,7 M7,-7 L-7,7" stroke="' + c + '"/>';
    } else if (t.cat === 'ground') {
      out += '<rect class="sym" x="-5.4" y="-4.2" width="10.8" height="8.4" rx="1" fill="' + c + '" fill-opacity=".28" stroke="' + c + '"/>';
    } else {
      out += '<path class="sym" d="M-8.4,-3.5 L3,-3.5 L8.8,0 L3,3.5 L-8.4,3.5 Z" fill="' + c + '" fill-opacity=".28" stroke="' + c + '"/>';
    }
    return out;
  }

  function app6(t) {
    var c = CO[t.co] || CO.neutral;
    var vlen = Math.min(46, Math.max(11, t.spd / 60 * pxPerNm() * 0.55));
    var out = '';
    if (t.spd > 0) out += '<line class="vv" x1="0" y1="0" x2="0" y2="' + f(-vlen) + '" stroke="' + c + '"/>';
    var frame = '<rect x="-7.6" y="-5.4" width="15.2" height="10.8" rx=".8" fill="none" stroke="' + c + '"/>';
    if (t.co === 'red') out += '<g transform="rotate(45)">' + frame + '</g>';
    else if (t.co === 'neutral') out += '<rect x="-5.4" y="-5.4" width="10.8" height="10.8" fill="none" stroke="' + c + '"/>';
    else out += frame;
    if (t.cat === 'air') out += '<path d="M0,-3.6 L3.2,2.6 L-3.2,2.6 Z" fill="' + c + '"/>';
    else if (t.cat === 'rotary') out += '<path d="M-3.4,-3.4 L3.4,3.4 M3.4,-3.4 L-3.4,3.4" stroke="' + c + '" stroke-width="1.3"/>';
    else if (t.cat === 'ground') out += '<line x1="-4" y1="0" x2="4" y2="0" stroke="' + c + '" stroke-width="2"/>';
    else out += '<path d="M0,-3.4 L4,3 L-4,3 Z" fill="none" stroke="' + c + '" stroke-width="1.2"/>';
    return out;
  }

  function trail(t, sp) {
    var c = CO[t.co] || CO.neutral;
    var pts = t.trail || [];
    if (!pts.length) return '';
    var out = '';
    for (var i = 0; i < pts.length; i++) {
      var sp2 = toScreen(project(pts[i][0], pts[i][1]));
      var age = i / pts.length;
      out += '<circle cx="' + f(sp2.x) + '" cy="' + f(sp2.y) + '" r="' + f(1.4 + 1.2 * age) +
             '" fill="' + c + '" opacity="' + f(0.09 + 0.44 * age) + '"/>';
    }
    return out;
  }

  /* Two lines: the callsign over the short model, the level and the speed. An enemy carries no
   * callsign, so its short type takes the first line and the line below never repeats it. A track
   * with neither a callsign nor a type draws no label at all, and a class word is not a type. */
  function label(t, sp) {
    if (state.hover === t.id || state.pinned === t.id) return '';
    var type = t.short || t.type || '';
    var name = t.cs || type;
    if (!name) return '';
    var x = sp.x + 12, anchor = 'start', y1 = sp.y - 2, y2 = sp.y + 10;
    if (sp.x > vw - 150) { x = sp.x - 11; anchor = 'end'; }
    var out = '<text class="lb1" x="' + f(x) + '" y="' + f(y1) + '" text-anchor="' + anchor + '">' +
      '<tspan fill="' + (CO[t.co] || CO.neutral) + '">' + escapeText(name) + '</tspan></text>';
    if (view.labels === 'full') {
      var sub = [];
      if (type && type !== name) sub.push(escapeText(type));
      sub.push(altLabel(t));
      if (!missing(t.spd) && !grounded(t)) sub.push(Math.round(t.spd) + ' kt');
      out += '<text class="lb2" x="' + f(x) + '" y="' + f(y2) + '" text-anchor="' + anchor + '">' +
        sub.join(' \u00b7 ') + '</text>';
    }
    return out;
  }

  /* FL240 is the number a controller passes; the card keeps the feet. */
  function flText(t) {
    if (missing(t.alt) || t.cat === 'ground' || t.cat === 'ship') return null;
    return 'FL' + Math.round(t.alt / 100);
  }

  function vsText(t) {
    if (missing(t.vs)) return ABSENT;
    var v = Math.round(t.vs);
    return (v > 0 ? '+' : '') + num(v) + ' fpm';
  }
  function tileLevel() {
    var pick = levels[0];
    for (var i = 0; i < levels.length; i++) {
      if (tilePx * cam.s * Math.pow(2, maxLevel - levels[i]) >= MIN_TILE) pick = levels[i];
    }
    return pick;
  }

  /* The strip's "the base is still being built" line. The server writes it when the tiles are not
   * there yet; a tile that 404s mid-bake (the map is cut level by level) reveals it as well, so a
   * half-built map never looks like a broken one. */
  function showPendingBase() {
    if (!emptyEl || !hasMap) return;
    if (pausedEl && !pausedEl.hidden) return;
    var line = emptyEl.querySelector('p');
    if (line && line.textContent.trim()) emptyEl.hidden = false;
  }

  /* ONE canvas, not one <img> per tile. A tile per image under a single scaled container draws a
   * hairline at every join: the browser resamples each image on its own, and its edge never quite
   * lands where its neighbour's does. Painted on a canvas, each tile is placed on a device-pixel
   * edge shared with the next one, plus a one-pixel bleed, so the base reads as one picture at
   * every zoom. */
  var tileImgs = {};
  var pendingPaint = 0;

  function tileFor(level, tx, ty) {
    var k = level + '/' + tx + '/' + ty;
    var img = tileImgs[k];
    if (!img) {
      img = new Image();
      img.alt = '';
      img.decoding = 'async';
      img.onload = function () { schedulePaint(); };
      // A tile the bake has not cut yet answers 404: leave the gap and say so in the strip once.
      img.onerror = function () { state.missingTiles = true; showPendingBase(); };
      img.src = tileUrl(level, tx, ty);
      tileImgs[k] = img;
    }
    return img;
  }

  function schedulePaint() {
    if (pendingPaint) return;
    pendingPaint = window.requestAnimationFrame(function () {
      pendingPaint = 0;
      paintBase();
    });
  }

  function paintBase() {
    if (!mctx || !imgW || !BOOT.has_tiles || !hasMap) return;
    var level = tileLevel();
    var baseTile = tilePx * Math.pow(2, maxLevel - level);   // one tile of `level` in base pixels
    var size = worldW / Math.pow(2, level);                  // metres one tile of `level` covers
    var perSide = Math.pow(2, level);
    var lo = unproject(0, 0), hi = unproject(vw, vh);
    var tx0 = Math.max(0, Math.floor((Math.min(lo.z, hi.z) - originZ) / size));
    var tx1 = Math.min(perSide - 1, Math.floor((Math.max(lo.z, hi.z) - originZ) / size));
    var ty0 = Math.max(0, Math.floor((originX - Math.max(lo.x, hi.x)) / size));
    var ty1 = Math.min(perSide - 1, Math.floor((originX - Math.min(lo.x, hi.x)) / size));

    mctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    mctx.clearRect(0, 0, vw, vh);
    var keep = {};
    for (var tx = tx0; tx <= tx1; tx++) {
      for (var ty = ty0; ty <= ty1; ty++) {
        keep[level + '/' + tx + '/' + ty] = true;
        // tx is the easting index and ty the northing one: the bake cuts tiles column by column
        var left = tx * baseTile, top = ty * baseTile;
        var sx = left * cam.s + cam.tx, sy = top * cam.s + cam.ty, span = baseTile * cam.s;
        if (sx > vw || sy > vh || sx + span < 0 || sy + span < 0) continue;
        var img = tileFor(level, tx, ty);
        if (!img.complete || !img.naturalWidth) continue;
        var dx = Math.round(sx), dy = Math.round(sy);
        var dw = Math.round(sx + span) - dx, dh = Math.round(sy + span) - dy;
        mctx.drawImage(img, 0, 0, img.naturalWidth, img.naturalHeight, dx, dy, dw + 1, dh + 1);
      }
    }
    for (var stale in tileImgs) if (!keep[stale]) delete tileImgs[stale];
  }

  /* ------------------------------------------------------------------ overlay */

  function graticule() {
    var kmPerPx = 1000 / (mpp / cam.s);
    var stepKm = 50;
    var out = '';
    var lo = unproject(0, 0), hi = unproject(vw, vh);
    var x0 = Math.ceil(lo.x / (stepKm * 1000)) * stepKm * 1000;
    for (var x = x0; x <= hi.x; x += stepKm * 1000) {
      var sx = toScreen(project(x, 0)).x;
      out += '<line class="grat" x1="' + f(sx) + '" y1="0" x2="' + f(sx) + '" y2="' + vh + '"/>';
      out += '<text class="glab" x="' + f(sx + 4) + '" y="14">' + Math.round(x / 1000) + ' km</text>';
    }
    var z0 = Math.ceil(Math.min(lo.z, hi.z) / (stepKm * 1000)) * stepKm * 1000;
    for (var z = z0; z <= Math.max(lo.z, hi.z); z += stepKm * 1000) {
      var sy = toScreen(project(0, z)).y;
      out += '<line class="grat" x1="0" y1="' + f(sy) + '" x2="' + vw + '" y2="' + f(sy) + '"/>';
      out += '<text class="glab" x="6" y="' + f(sy - 5) + '">' + Math.round(z / 1000) + ' km</text>';
    }
    return out;
  }

  function airfields() {
    if (!view.bases || !BOOT.airbases || !BOOT.airbases.length) return '';
    var out = '';
    var shown = 0;
    for (var i = 0; i < BOOT.airbases.length; i++) {
      var a = BOOT.airbases[i];
      var sp = toScreen(project(a.x, a.z));
      if (sp.x < -30 || sp.x > vw + 30 || sp.y < -30 || sp.y > vh + 30) continue;
      shown++;
      out += '<g class="ab" transform="translate(' + f(sp.x) + ',' + f(sp.y) + ')">' +
             '<path d="M0,-4.6 L4.6,0 L0,4.6 L-4.6,0 Z" fill="none" stroke="#e8a33d" stroke-width="1.2"/>' +
             '<circle class="abm" r="1.1" fill="#e8a33d"/></g>';
      if (view.labels === 'full' && shown <= 40) {
        out += '<text class="abn" x="' + f(sp.x + 8) + '" y="' + f(sp.y + 3.4) + '">' +
               escapeText(a.name) + '</text>';
      }
    }
    return out;
  }

  /* The mission's bullseye, one per coalition that defines one. It is a fixed point of the
   * theatre, not a track: a cross in a ring, in the coalition's colour, drawn while the layer is on
   * and at every zoom — a reference you cannot find at the zoom you need it is not a reference. */
  function bullseyes() {
    if (!view.bull || !BOOT.bullseyes) return '';
    var out = '';
    for (var i = 0; i < COALITIONS.length; i++) {
      var coa = COALITIONS[i];
      var point = BOOT.bullseyes[coa];
      if (!point) continue;
      var sp = toScreen(project(point.x, point.z));
      if (sp.x < -40 || sp.x > vw + 40 || sp.y < -40 || sp.y > vh + 40) continue;
      out += '<g class="be" transform="translate(' + f(sp.x) + ',' + f(sp.y) + ')">' +
             '<circle class="ber" r="8" fill="none" stroke="' + COALITION_INK[coa] + '" stroke-width="1.2"/>' +
             '<path d="M-11,0H11M0,-11V11" stroke="' + COALITION_INK[coa] + '" stroke-width="1"/>' +
             '<circle class="bem" r="1.6" fill="' + COALITION_INK[coa] + '"/></g>' +
             '<text class="ben" x="' + f(sp.x + 13) + '" y="' + f(sp.y + 3.4) + '" fill="' +
             COALITION_INK[coa] + '">BULLSEYE ' + coa.toUpperCase() + '</text>';
    }
    return out;
  }

  /* Place names, from the manifest, drawn at screen size: a baked label is a fixed size in the
   * picture, so it is a speck when zoomed out and a wall of text when zoomed in. DECLUTTER keeps
   * the cities only; FULL shows every place in view, capped so one crowded corner cannot bury the
   * map in text. */
  function places() {
    var towns = BOOT.towns || [];
    if (!view.coast || !towns.length) return '';
    var out = '', shown = 0;
    var cap = view.labels === 'full' ? 60 : 18;
    for (var i = 0; i < towns.length; i++) {
      var t0 = towns[i];
      if (view.labels !== 'full' && !t0.city) continue;
      var sp = toScreen(project(t0.x, t0.z));
      if (sp.x < -60 || sp.x > vw + 60 || sp.y < -20 || sp.y > vh + 20) continue;
      if (shown++ >= cap) break;
      out += '<g class="tw"><circle class="twm" cx="' + f(sp.x) + '" cy="' + f(sp.y) + '" r="' +
             (t0.city ? 2.2 : 1.4) + '"/></g>' +
             '<text class="twn' + (t0.city ? ' city' : '') + '" x="' + f(sp.x + 5) + '" y="' +
             f(sp.y + 3.2) + '">' + escapeText(t0.name) + '</text>';
    }
    return out;
  }

  /* An airfield name comes from the terrain's own Beacons.lua, so it is not ours to trust as markup. */
  function escapeText(text) {
    return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function tracks() {
    var out = '';
    TRACKS.forEach(function (t) {
      if (view.cats[t.cat] === false) return;
      var sp = toScreen(project(t.x, t.z));
      if (sp.x < -40 || sp.x > vw + 40 || sp.y < -40 || sp.y > vh + 40) return;
      var active = state.hover === t.id || state.pinned === t.id;
      var quiet = (t.silent || 0) > SILENT_AFTER;
      out += '<g class="trk ' + (t.co || 'neutral') + (active ? ' act' : '') +
             (quiet ? ' stale' : '') + '">';
      out += trail(t, sp);
      out += '<g transform="translate(' + f(sp.x) + ',' + f(sp.y) + ')">';
      out += '<g transform="rotate(' + (t.hdg || 0) + ')">' + (view.symbols === 'app6' ? app6(t) : chevron(t)) + '</g>';
      out += '</g>';
      out += label(t, sp);
      out += '<circle class="hit" cx="' + f(sp.x) + '" cy="' + f(sp.y) + '" r="18" data-id="' + t.id + '"/>';
      out += '</g>';
    });
    WEAPONS.forEach(function (w) {
      var sp = toScreen(project(w.x, w.z));
      if (sp.x < -4 || sp.x > vw + 4 || sp.y < -4 || sp.y > vh + 4) return;
      out += '<circle class="sym" cx="' + f(sp.x) + '" cy="' + f(sp.y) + '" r="2.2" fill="' + (CO[w.co] || CO.violet) + '"/>';
    });
    return out;
  }

  function render() {
    if (!hasMap || !imgW) return;
    paintBase();
    ovEl.innerHTML = graticule() + places() + airfields() + bullseyes() + tracks() +
                     linkLayer() + rubber();
    updateScaleBar();
    updateReadouts();
    if (state.hover || state.pinned) paintCard(trackById(state.hover || state.pinned));
  }

  /* ------------------------------------------------------------------ card */

  /* A DOM attribute is a STRING and a track id is a NUMBER: ``getAttribute('data-id')`` compared
   * with ``===`` against the id never matched, so a hovered or clicked symbol resolved to no track
   * and the card never opened. Both sides are compared as text, which cannot miss. */
  function trackById(id) {
    var key = String(id);
    for (var i = 0; i < TRACKS.length; i++) if (String(TRACKS[i].id) === key) return TRACKS[i];
    return null;
  }

  /* ------------------------------------------------------------------ the measurement line */

  /* Bearing from a to b on a north-up map: DCS x is northing and z is easting, so the angle is
   * measured from north towards east. */
  function linkBearing(a, b) {
    return (Math.atan2(b.z - a.z, b.x - a.x) * 180 / Math.PI + 360) % 360;
  }
  function bearingText(deg) {
    return String(Math.round(deg) % 360).padStart(3, '0') + '\u00b0';
  }
  /* Close range is where a tenth of a mile matters; past 10 nm the tenth is noise. */
  function distanceText(metres) {
    var nm = metres / 1852;
    return (nm < 10 ? nm.toFixed(1) : String(Math.round(nm))) + ' nm';
  }
  function linkText(a, b) {
    return bearingText(linkBearing(a, b)) + ' \u00b7 ' +
           distanceText(Math.hypot(b.x - a.x, b.z - a.z));
  }

  /* The line is projected from world coordinates like a track, never drawn in screen space, so it
   * stays on both contacts through every zoom and pan. An end that stopped resolving (shot down,
   * deleted, dropped by a narrowed rule) takes the line with it instead of leaving it hanging. */
  function linkLayer() {
    if (!link) return '';
    var a = trackById(link.a), b = trackById(link.b);
    if (!a || !b) { link = null; return ''; }
    var pa = toScreen(project(a.x, a.z)), pb = toScreen(project(b.x, b.z));
    var mx = (pa.x + pb.x) / 2, my = (pa.y + pb.y) / 2;
    return '<g class="lnk">' +
      '<line class="lnkline" x1="' + f(pa.x) + '" y1="' + f(pa.y) + '" x2="' + f(pb.x) +
        '" y2="' + f(pb.y) + '"/>' +
      '<circle class="lnkend" cx="' + f(pa.x) + '" cy="' + f(pa.y) + '" r="3.2"/>' +
      '<circle class="lnkend" cx="' + f(pb.x) + '" cy="' + f(pb.y) + '" r="3.2"/>' +
      '<text class="lnklab" x="' + f(mx) + '" y="' + f(my - 8) + '" text-anchor="middle">' +
        linkText(a, b) + '</text></g>';
  }

  /* The rubber band of a link drag in progress: from the pressed contact to the pointer. */
  function rubber() {
    if (!linkDrag || !linkDrag.moved) return '';
    var a = trackById(linkDrag.from);
    if (!a) return '';
    var r = scopeEl.getBoundingClientRect();
    var pa = toScreen(project(a.x, a.z));
    return '<line class="lnkrubber" x1="' + f(pa.x) + '" y1="' + f(pa.y) + '" x2="' +
           f(linkDrag.cx - r.left) + '" y2="' + f(linkDrag.cy - r.top) + '"/>';
  }

  function paintCard(t) {
    if (!t) { cardEl.hidden = true; return; }
    var m = mach(t);
    // a side grant names the track FRIENDLY or HOSTILE; without one only its colour is known
    var tag = t.fo ? String(t.fo).toUpperCase() : (CO_WORD[t.co] || '');
    cardEl.className = 'sc-card ' + (t.fo === 'hostile' ? 'red' : t.fo === 'friendly' ? 'blue'
                                     : (t.co || 'neutral'));
    // a ground unit never climbs, never reaches a flight level and has no Mach: those rows are
    // aircraft rows and are printed only for something that flies. A parked aircraft is on the
    // ground too, so it keeps its heading and loses the rows that describe flight.
    var flies = t.cat === 'air' || t.cat === 'rotary';
    var parked = grounded(t);
    cardEl.innerHTML =
      '<div class="bar"></div>' +
      '<div class="hd">' +
        (tag ? '<div class="co"><i></i>' + escapeText(tag) + '</div>' : '') +
        '<div class="cs">' + escapeText(t.cs || t.group || t.type || '') + '</div>' +
        ((t.cs || t.group) && t.type
          ? '<div class="ty">' + escapeText(t.type) + '</div>' : '') + '</div>' +
      '<div class="gr">' +
        (pilotOf(t) ? '<div class="k">Pilot</div><div class="v dim">' + escapeText(pilotOf(t)) + '</div>' : '') +
        '<div class="k">Hdg</div><div class="v">' + hdgText(t) + '</div>' +
        (parked ? '' : '<div class="k">GS</div><div class="v">' + speedText(t) + '</div>') +
        (flies ? '<div class="k">Alt</div><div class="v">' + altText(t) + '</div>' : '') +
        (flies && !parked ? '<div class="k">VS</div><div class="v">' + vsText(t) + '</div>' : '') +
        (flies && !parked ? '<div class="k">FL</div><div class="v">' +
                  (flText(t) === null ? ABSENT : flText(t)) + '</div>' : '') +
        (flies && !parked ? '<div class="k">Mach</div><div class="v">' + (m === null ? ABSENT : m) + '</div>' : '') +
        (missing(t.fuel) ? '' : '<div class="k">Fuel</div><div class="v">' + num(t.fuel) + ' kg</div>') +
        ((t.silent || 0) > SILENT_AFTER
          ? '<div class="k">Silent</div><div class="v dim">' + Math.round(t.silent) + ' s</div>' : '') +
      '</div>';
    cardEl.hidden = false;
    placeCard(t);
  }
  function placeCard(t) {
    if (cardEl.hidden) return;
    var sp = toScreen(project(t.x, t.z));
    var w = 232, h = cardEl.offsetHeight || 190;
    var x = sp.x + 22, y = sp.y - h / 2;
    if (x + w > vw - 10) x = sp.x - w - 22;
    if (x < 10) x = 10;
    y = Math.max(10, Math.min(vh - h - 10, y));
    cardEl.style.left = f(x) + 'px';
    cardEl.style.top = f(y) + 'px';
  }

  /* ------------------------------------------------------------------ strip */

  function updateScaleBar() {
    var kmPerPx = 1000 / (mpp / cam.s) / 1000;
    var opts = [10, 20, 25, 50, 100, 200], pick = opts[0];
    for (var i = 0; i < opts.length; i++) if (opts[i] / kmPerPx <= 150) pick = opts[i];
    var wpx = Math.round(pick / kmPerPx);
    document.getElementById('scale').innerHTML =
      '<span class="bar" style="width:' + wpx + 'px"><i></i><i></i></span>' +
      '<span>' + pick + ' km \u00b7 ' + Math.round(pick / 1.852) + ' nm</span>';
  }

  var connectedAt = 0;

  /* Why the telemetry is absent, in the words of the switch that turned it off. */
  var REASON_TEXT = {
    'radar off': 'radar service off in radar.yaml',
    'tacview off': 'tacview export off in the mission',
    'paused': 'The server is paused',
    'offline': 'server not running',
    'idle': 'telemetry read on another node',
    'closed': 'reader stopped',
    'unreachable': 'telemetry port not answering',
    'stale': 'no fresh frames'
  };

  /* The rate the page is ACTUALLY drawn at: the reader's ``publish_hz`` is a promise, and a promise
   * covering four seconds of frozen clock is not what the reader sees. */
  function noteArrival() {
    var now = Date.now();
    state.seen.push(now);
    var cut = now - 8000;
    while (state.seen.length && state.seen[0] < cut) state.seen.shift();
    var span = now - state.seen[0];
    state.hz = state.seen.length > 1 && span > 0 ? (state.seen.length - 1) * 1000 / span : 0;
  }

  //: A track that has not moved for this long is drawn dimmed: an airborne symbol that sits still
  //: for minutes draws the eye to nothing.
  var SILENT_AFTER = 30;

  //: A picture older than this is not live, whatever the feed's own state says.
  var STALE_AFTER = 2.5;

  function updateReadouts() {
    var st = document.getElementById('st-state');
    var dot = st.querySelector('.dot');
    /* CONNECTED is the Tacview feed, not the page's own socket: the socket opens for a server that
     * is not even running, and calling that "connected" tells the reader their telemetry is coming
     * when the picture is a still. */
    if (!state.connected) {
      dot.className = 'dot pause';
      st.querySelector('.word').textContent = 'RECONNECTING';
      st.querySelector('.sub').textContent = 'asking again shortly';
    } else if (state.stream === 'live' && state.age > STALE_AFTER) {
      /* The feed says live but the picture has stopped moving: saying CONNECTED over a still map is
       * the same lie an open socket told. The age comes from the node, not from the page's clock. */
      dot.className = 'dot pause';
      st.querySelector('.word').textContent = 'STALE';
      st.querySelector('.sub').textContent = 'no update for ' + Math.round(state.age) + ' s';
    } else if (state.stream === 'live') {
      dot.className = 'dot run';
      st.querySelector('.word').textContent = 'CONNECTED';
      st.querySelector('.sub').textContent = state.hz
        ? 'tacview live \u00b7 ' + state.hz.toFixed(1) + ' Hz' : 'tacview live';
    } else if (state.stream === 'paused') {
      dot.className = 'dot pause';
      st.querySelector('.word').textContent = 'PAUSED';
      st.querySelector('.sub').textContent = REASON_TEXT['paused'];
    } else {
      /* The reason is the point: "tacview off" beside a server whose Tacview is on is an answer
       * nobody can act on, so each stop says which switch or which end is the quiet one. */
      dot.className = 'dot pause';
      st.querySelector('.word').textContent = state.stream === 'offline' ? 'OFFLINE' : 'NO TACVIEW';
      st.querySelector('.sub').textContent = REASON_TEXT[state.stream] || state.stream || 'no telemetry';
    }
    document.getElementById('st-tracks').textContent = TRACKS.length;
    document.getElementById('st-fog').textContent = FOG;
  }

  /* ------------------------------------------------------------------ frames */

  /* A map page whose mission ended (or whose server stopped) moves to the message state the
   * server would have rendered on a fresh load: the map and its furniture leave the DOM, the
   * empty notice carries the state's own sentence, and the clock reads an em dash. */
  function leaveMap(frame) {
    mapLost = true;
    hasMap = false;
    TRACKS = [];
    WEAPONS = [];
    state.hover = null;
    state.pinned = null;
    link = null;
    linkDrag = null;
    tileImgs = {};
    if (pendingPaint) {
      window.cancelAnimationFrame(pendingPaint);
      pendingPaint = 0;
    }
    var doomed = scopeEl.querySelectorAll('#map, #overlay, #paused-band, #card, .sc-panel, ' +
                                           '.sc-scale, .sc-north, .sc-boxzoom');
    doomed.forEach(function (el) { if (el.parentNode) el.parentNode.removeChild(el); });
    mapEl = null;
    mctx = null;
    ovEl = null;
    cardEl = null;
    pausedEl = null;
    missionSec = null;
    if (clockEl) clockEl.textContent = ABSENT;
    if (emptyEl) {
      emptyEl.className = 'sc-empty sc-nomap';
      emptyEl.hidden = false;
      var line = emptyEl.querySelector('p');
      if (line) line.textContent = frame.st === 'offline' ? BOOT.not_running : BOOT.no_mission;
    }
    updateReadouts();
  }

  function applyFrame(frame) {
    if (!frame) return;
    // the age is measured here, from when a frame last arrived: the node's own number describes
    // the store, and a stream that stopped entirely would keep printing its last good value
    state.at = Date.now();
    state.age = 0;
    if (typeof frame.fog === 'string') FOG = frame.fog;
    var wipe = state.epoch !== null && frame.e !== state.epoch;
    if (wipe || frame.k) {
      TRACKS = [];
      WEAPONS = [];
    }
    // the airfields ride the keyframe, and a delta that changed them: a field spawned mid-mission
    // is new ground, and a rotary parked on it must read GND before the next connection
    if (frame.a) AIRBASES = frame.a;
    state.epoch = frame.e;
    // which tracks this frame moved: any other track is standing still, and a contact that has not
    // moved for minutes is not a live aircraft whatever its altitude says
    var touched = {};
    (frame.u || []).forEach(function (row) { touched[row.id] = 1; upsert(TRACKS, row, true); });
    var step = state.prevAt ? Math.min(30, (state.at - state.prevAt) / 1000) : 0;
    state.prevAt = state.at;
    TRACKS.forEach(function (t) { t.silent = touched[t.id] ? 0 : (t.silent || 0) + step; });
    (frame.w || []).forEach(function (row) { upsert(WEAPONS, row, false); });
    (frame.g || []).forEach(function (id) {
      TRACKS = TRACKS.filter(function (t) { return t.id !== id; });
      WEAPONS = WEAPONS.filter(function (w) { return w.id !== id; });
    });
    state.live = (frame.st === 'live');
    state.stream = String(frame.st || '');
    if (pausedEl) pausedEl.hidden = (frame.st !== 'paused');
    // a map page whose mission ended or whose server stopped leaves the map for the message
    // state; the DOM is flipped once because the page's boot model cannot be re-fetched in place
    if (BOOT.map_visible !== false && !mapLost && frame.mission === false &&
        frame.st !== 'live' && frame.st !== 'paused') {
      leaveMap(frame);
      return;
    }
    // a mission on another theatre is another map, its own tiles and its own manifest: the boot
    // payload cannot be re-fitted around it, so the page reloads rather than drawing old tiles
    // under new tracks
    if (frame.theatre && BOOT.extent && BOOT.extent.theatre &&
        theatreKey(frame.theatre) !== theatreKey(BOOT.extent.theatre)) {
      location.reload();
      return;
    }
    // a page booted without a map (no mission or not running) loads itself once the first live
    // mission frame arrives, so a mission starting while the page is open appears by itself; a
    // page that lost its map to the message state reloads the same way when a live mission returns
    if ((BOOT.map_visible === false || mapLost) && frame.st === 'live' && frame.mission !== false) {
      if (!window.__scopeReloading) {
        window.__scopeReloading = true;
        location.reload();
      }
      return;
    }
    var at = clockSeconds(frame.clock);
    if (at !== null) {
      if (missionSec === null || at >= missionSec || wipe) missionSec = at;
    } else {
      missionSec = null;
    }
    render();
  }

  /* The wire's track form: {id,x,z,alt,hdg,c,k,s,n,g,p,t}. The renderer keeps its own names, so
   * one function translates and every field the wire does not carry (type, speed) stays absent
   * rather than becoming a zero. */
  /* A class word is not a type: the symbol already says FixedWing, Vehicle or Ship, and a label
   * that repeats it — or prints it instead of the model — is noise the reader cannot remove. */
  var CLASS_WORDS = ['air', 'fixedwing', 'fixed', 'wing', 'rotary', 'helicopter', 'sea', 'ground',
                     'vehicle', 'weapon', 'missile', 'bomb', 'projectile', 'static', 'ship'];
  function cleanType(value) {
    var text = String(value || '').trim();
    return CLASS_WORDS.indexOf(text.toLowerCase()) >= 0 ? '' : text;
  }

  function viewOf(row) {
    return {
      id: row.id,
      x: row.x, z: row.z,
      alt: missing(row.alt) ? null : row.alt,
      hdg: missing(row.hdg) ? null : row.hdg,
      spd: missing(row.spd) ? null : row.spd,
      cat: row.cat || '',
      co: CO[row.s] ? row.s : 'neutral',
      cs: row.n || '',
      type: cleanType(row.ty),
      short: cleanType(row.ty_short),
      pilot: row.p || '',
      group: row.g || '',
      fuel: missing(row.fuel) ? null : row.fuel,
      // "fo" is set only by a controller grant; "vs" is measured on the node
      fo: row.fo || '',
      vs: missing(row.vs) ? null : row.vs
    };
  }

  function upsert(list, row, isTrack) {
    var rec = viewOf(row);
    var pts = (row.t || []).map(function (p) { return [p[0], p[1]]; });
    for (var i = 0; i < list.length; i++) {
      if (list[i].id === row.id) {
        var merged = Object.assign(list[i], rec);
        merged.trail = (isTrack && pts.length) ? pts : (list[i].trail || []);
        return;
      }
    }
    rec.trail = isTrack ? pts : [];
    list.push(rec);
  }

  /* ------------------------------------------------------------------ interaction */

  var drag = null;

  /* A press that does not MOVE is a click. Panning used to start on mousedown and re-render on the
   * first mousemove, which replaced the symbol under the cursor before the click could land on it —
   * so no track could be selected at all. Movement past a few pixels is what makes it a drag. */
  var DRAG_SLOP = 4;

  /* Shift and drag a box: the camera fits what is inside it. */
  var boxZoom = null;
  var boxEl = document.createElement('div');
  boxEl.className = 'sc-boxzoom';
  scopeEl.appendChild(boxEl);

  function drawBox(b) {
    var r = scopeEl.getBoundingClientRect();
    boxEl.style.display = 'block';
    boxEl.style.left = (Math.min(b.x0, b.x1) - r.left) + 'px';
    boxEl.style.top = (Math.min(b.y0, b.y1) - r.top) + 'px';
    boxEl.style.width = Math.abs(b.x1 - b.x0) + 'px';
    boxEl.style.height = Math.abs(b.y1 - b.y0) + 'px';
  }

  function zoomToBox(b) {
    boxEl.style.display = 'none';
    var r = scopeEl.getBoundingClientRect();
    var x0 = Math.min(b.x0, b.x1) - r.left, x1 = Math.max(b.x0, b.x1) - r.left;
    var y0 = Math.min(b.y0, b.y1) - r.top, y1 = Math.max(b.y0, b.y1) - r.top;
    if (x1 - x0 < 10 || y1 - y0 < 10) return false;    // a stray shift-click is not a box
    var a = unproject(x0, y0), c = unproject(x1, y1);
    var p1 = project(a.x, a.z), p2 = project(c.x, c.z);
    var w = Math.max(Math.abs(p2.x - p1.x), 1), h = Math.max(Math.abs(p2.y - p1.y), 1);
    var s = Math.min(6.0, Math.max(minScale(), Math.min((vw * 0.94) / w, (vh * 0.94) / h)));
    cam.s = s;
    cam.tx = vw / 2 - ((p1.x + p2.x) / 2) * s;
    cam.ty = vh / 2 - ((p1.y + p2.y) / 2) * s;
    state.placed = true;
    clampCam();
    render();
    return true;
  }

  scopeEl.addEventListener('mousedown', function (e) {
    if (e.button !== 0) return;
    if (e.target.closest('.sc-panel, .sc-card, .sc-scale, .sc-north, .sc-status')) return;
    suppressClick = false;          // a new press, so a stale release click is no longer pending
    // a press on a contact starts a measurement drag; a press anywhere else pans the map
    var hitEl = e.target.closest ? e.target.closest('.hit') : null;
    if (hitEl && hitEl.getAttribute('data-id') != null) {
      linkDrag = { from: hitEl.getAttribute('data-id'), x: e.clientX, y: e.clientY,
                   cx: e.clientX, cy: e.clientY, moved: false };
      state.hover = null;
      if (!state.pinned) cardEl.hidden = true;
      return;
    }
    if (e.shiftKey) {
      boxZoom = { x0: e.clientX, y0: e.clientY, x1: e.clientX, y1: e.clientY };
      drawBox(boxZoom);
      return;
    }
    drag = { x: e.clientX, y: e.clientY, tx: cam.tx, ty: cam.ty, moved: false };
  });
  window.addEventListener('mousemove', function (e) {
    if (boxZoom) {
      boxZoom.x1 = e.clientX; boxZoom.y1 = e.clientY; drawBox(boxZoom); return;
    }
    if (linkDrag) {
      linkDrag.cx = e.clientX; linkDrag.cy = e.clientY;
      if (!linkDrag.moved) {
        if (Math.abs(e.clientX - linkDrag.x) < DRAG_SLOP &&
            Math.abs(e.clientY - linkDrag.y) < DRAG_SLOP) return;
        linkDrag.moved = true;
        scopeEl.classList.add('linking');
      }
      render();
      return;
    }
    if (drag) {
      if (!drag.moved) {
        if (Math.abs(e.clientX - drag.x) < DRAG_SLOP && Math.abs(e.clientY - drag.y) < DRAG_SLOP) return;
        drag.moved = true;
        scopeEl.classList.add('drag');
      }
      cam.tx = drag.tx + (e.clientX - drag.x);
      cam.ty = drag.ty + (e.clientY - drag.y);
      clampCam(); render(); return;
    }
    if (!e.target.closest || !e.target.closest('#scope')) return;
    var r = scopeEl.getBoundingClientRect();
    var p = unproject(e.clientX - r.left, e.clientY - r.top);
    document.getElementById('st-pos').textContent =
      Math.round(p.x / 1000) + ' km E  ' + Math.round(p.z / 1000) + ' km N';
    hoverAt(e.clientX, e.clientY);
  });
  window.addEventListener('mouseup', function (e) {
    if (boxZoom) {
      var box = boxZoom;
      boxZoom = null;
      // the release of a real box zoom dispatches a click; that click is not a map click
      if (zoomToBox(box)) suppressClick = true;
      return;
    }
    if (linkDrag) {
      var held = linkDrag;
      linkDrag = null;
      scopeEl.classList.remove('linking');
      if (held.moved) {
        // the release target is asked for by POSITION: the render replaced the element under the
        // pointer while the drag moved, so the event's own target is a stale node
        var ux = e.clientX != null ? e.clientX : held.cx;
        var uy = e.clientY != null ? e.clientY : held.cy;
        var over = document.elementFromPoint(ux, uy);
        var overHit = over && over.closest ? over.closest('.hit') : null;
        var to = overHit ? overHit.getAttribute('data-id') : null;
        if (to != null && String(to) !== String(held.from)) link = { a: held.from, b: to };
        suppressClick = true;
        render();
      }
      return;
    }
    if (drag) {
      // a pan release still dispatches a click; it is not a click on open map
      if (drag.moved) suppressClick = true;
      drag = null;
      scopeEl.classList.remove('drag');
    }
  });

  /* HOVER BY POSITION, NOT BY EVENT: showing a card re-renders the overlay, which replaces the very
   * element the pointer is on — and a mouseout for a removed node is not delivered, so the card
   * stayed behind with the aircraft it was drawn for. The pointer's position is asked for instead. */
  function hoverAt(clientX, clientY) {
    if (state.pinned || linkDrag) return;
    var el = document.elementFromPoint(clientX, clientY);
    var hit = el && el.closest ? el.closest('.hit') : null;
    var track = hit ? trackById(hit.getAttribute('data-id')) : null;
    var id = track ? track.id : null;
    if (id === state.hover) return;
    state.hover = id;
    if (track) paintCard(track); else cardEl.hidden = true;
    render();
  }

  if (ovEl) ovEl.addEventListener('click', function (e) {
    // the click a drag release produces is not a pin, and the scope must not read it as a map click
    if (suppressClick) { suppressClick = false; e.stopPropagation(); return; }
    var hit = e.target.closest ? e.target.closest('.hit') : null;
    if (!hit) return;
    var id = hit.getAttribute('data-id');
    var track = trackById(id);
    if (!track) return;
    state.pinned = String(state.pinned) === String(track.id) ? null : track.id;
    state.hover = null;
    if (state.pinned) paintCard(trackById(state.pinned)); else cardEl.hidden = true;
    render();
  });

  /* A click on open map dismisses the card and the measurement line. The overlay ignores the
   * pointer, so an empty spot is the scope itself: this listener has to sit on the scope, not on
   * the overlay, or the click never arrives. */
  scopeEl.addEventListener('click', function (e) {
    if (suppressClick) { suppressClick = false; return; }
    if (e.target.closest && e.target.closest('.hit')) return;   // the pin handler owns this one
    if (!state.pinned && !link) return;
    state.pinned = null;
    cardEl.hidden = true;
    link = null;
    render();
  });

  scopeEl.addEventListener('wheel', function (e) {
    e.preventDefault();
    state.placed = true;
    var r = scopeEl.getBoundingClientRect();
    setScale(cam.s * Math.exp(-e.deltaY * 0.0016), e.clientX - r.left, e.clientY - r.top);
  }, { passive: false });

  window.addEventListener('keydown', function (e) {
    var step = 70;
    if (e.key === 'Escape') {
      if (link || linkDrag) { link = null; linkDrag = null; render(); }
      return;
    }
    if (e.key === 'ArrowLeft') cam.tx += step;
    else if (e.key === 'ArrowRight') cam.tx -= step;
    else if (e.key === 'ArrowUp') cam.ty += step;
    else if (e.key === 'ArrowDown') cam.ty -= step;
    else if (e.key === '+' || e.key === '=') { setScale(cam.s * 1.25); return; }
    else if (e.key === '-') { setScale(cam.s / 1.25); return; }
    else return;
    e.preventDefault(); clampCam(); render();
  });

  var zinEl = document.getElementById('zin');
  var zoutEl = document.getElementById('zout');
  var zfitEl = document.getElementById('zfit');
  if (zinEl) zinEl.addEventListener('click', function () { setScale(cam.s * 1.3); });
  if (zoutEl) zoutEl.addEventListener('click', function () { setScale(cam.s / 1.3); });
  if (zfitEl) zfitEl.addEventListener('click', function () {
    var c = fitCentre();
    centreOn(c.x, c.z, minScale());
  });
  document.querySelectorAll('[data-pan]').forEach(function (b) {
    b.addEventListener('click', function () {
      var d = b.getAttribute('data-pan'), s = 140;
      if (d === 'n') cam.ty += s; if (d === 's') cam.ty -= s;
      if (d === 'w') cam.tx += s; if (d === 'e') cam.tx -= s;
      clampCam(); render();
    });
  });

  document.querySelectorAll('[data-layer]').forEach(function (b) {
    b.addEventListener('click', function () {
      var k = b.getAttribute('data-layer');
      view[k] = !view[k];
      b.setAttribute('aria-pressed', String(view[k]));
      render();
    });
  });
  document.querySelectorAll('[data-seg]').forEach(function (b) {
    b.addEventListener('click', function () {
      var k = b.getAttribute('data-seg');
      view[k] = b.getAttribute('data-val');
      document.querySelectorAll('[data-seg="' + k + '"]').forEach(function (o) {
        o.setAttribute('aria-pressed', String(o === b));
      });
      render();
    });
  });

  /* Which classes are drawn is a habit, so it is remembered per browser. A hidden class is only
   * not drawn: the track stays in the picture and reappears the moment the box is ticked again. */
  var CAT_KEY = 'radar.cats';
  try {
    var kept = JSON.parse(localStorage.getItem(CAT_KEY) || 'null');
    if (kept) Object.keys(view.cats).forEach(function (k) { if (k in kept) view.cats[k] = !!kept[k]; });
  } catch (err) { /* a private window keeps no habit, and that is fine */ }
  function paintCats() {
    document.querySelectorAll('[data-cat]').forEach(function (b) {
      var k = b.getAttribute('data-cat');
      b.setAttribute('aria-pressed', String(view.cats[k] !== false));
    });
  }
  document.querySelectorAll('[data-cat]').forEach(function (b) {
    b.addEventListener('click', function () {
      var k = b.getAttribute('data-cat');
      view.cats[k] = view.cats[k] === false;
      paintCats();
      try { localStorage.setItem(CAT_KEY, JSON.stringify(view.cats)); } catch (err) { /* ignore */ }
      render();
    });
  });
  paintCats();

  /* Once a second the strip re-reads how long ago a frame arrived, so a feed that dies without
   * closing its socket turns from CONNECTED to STALE instead of freezing on a still map. */
  setInterval(function () {
    if (!state.at) return;
    state.age = (Date.now() - state.at) / 1000;
    updateReadouts();
  }, 1000);

  var pickBtn = document.getElementById('pick-btn');
  var pickMenu = document.getElementById('pick-menu');
  pickBtn.addEventListener('click', function (e) {
    e.stopPropagation();
    pickMenu.hidden = !pickMenu.hidden;
    pickBtn.setAttribute('aria-expanded', String(!pickMenu.hidden));
  });
  document.addEventListener('click', function () { pickMenu.hidden = true; });
  pickMenu.addEventListener('click', function (e) {
    var b = e.target.closest('button');
    if (!b) return;
    var id = b.getAttribute('data-id');
    var url = new URL(location.href);
    url.searchParams.set(BOOT.server_param || 'server', id);
    location.href = url.toString();
  });

  /* ------------------------------------------------------------------ fullscreen */

  /* The button toggles browser fullscreen on the page root. The body class is applied in the
   * fullscreenchange handler, not on click, so Esc and browser-initiated exits restore the site
   * chrome and the button's label too. Without the API the button is hidden. */
  var fsBtn = document.getElementById('fs-btn');
  function fullscreenElement() {
    return document.fullscreenElement || document.webkitFullscreenElement || null;
  }
  function paintFullscreen() {
    var active = fullscreenElement() === document.documentElement;
    document.body.classList.toggle('fs-active', active);
    if (!fsBtn) return;
    var label = active ? fsBtn.getAttribute('data-exit-label')
                       : fsBtn.getAttribute('data-enter-label');
    if (label) {
      fsBtn.setAttribute('aria-label', label);
      fsBtn.setAttribute('title', label);
    }
    fsBtn.setAttribute('aria-pressed', String(active));
  }
  function requestFullscreen() {
    var root = document.documentElement;
    if (root.requestFullscreen) return root.requestFullscreen();
    if (root.webkitRequestFullscreen) return root.webkitRequestFullscreen();
    return null;
  }
  function exitFullscreen() {
    if (document.exitFullscreen) return document.exitFullscreen();
    if (document.webkitExitFullscreen) return document.webkitExitFullscreen();
    return null;
  }
  if (fsBtn) {
    if (!(document.documentElement.requestFullscreen ||
          document.documentElement.webkitRequestFullscreen)) {
      fsBtn.hidden = true;
    } else {
      fsBtn.setAttribute('data-enter-label', fsBtn.getAttribute('aria-label'));
      fsBtn.addEventListener('click', function () {
        var result = fullscreenElement() ? exitFullscreen() : requestFullscreen();
        if (result && result.catch) result.catch(paintFullscreen);
      });
      document.addEventListener('fullscreenchange', paintFullscreen);
      document.addEventListener('webkitfullscreenchange', paintFullscreen);
      paintFullscreen();
    }
  }

  /* ------------------------------------------------------------------ clock */

  function pad(n) { return String(n).padStart(2, '0'); }

  /* The mission's clock, in seconds of the day. The strip prints the value the server computed
   * from the mission's own date and start time; every frame carries it again, so a refresh, a
   * reconnect or a throttled tab re-syncs instead of drifting away from the real mission time. */
  /* A tile address is the export's base path plus the tile's own path, and the base may already
   * carry the query that names its server: appending '/level/tx/ty' after the query builds a path
   * inside the query and the request answers 404 for every tile. */
  function tileUrl(level, tx, ty) {
    var href = BOOT.tiles_href || '';
    var at = href.indexOf('?');
    var base = at < 0 ? href : href.slice(0, at);
    var query = at < 0 ? '' : href.slice(at);
    // the theatre and the recipe belong in the address: tiles are cached, and the same server can
    // load another map without its address changing, which would keep the old coast on screen
    var key = 't=' + encodeURIComponent(theatreKey(BOOT.extent && BOOT.extent.theatre)) +
              '&r=' + encodeURIComponent((BOOT.extent && BOOT.extent.recipe) || 0);
    return base + '/' + level + '/' + tx + '/' + ty + (query ? query + '&' : '?') + key;
  }

  function theatreKey(name) {
    return String(name || '').toLowerCase().replace(/[^a-z0-9]/g, '');
  }

  function clockSeconds(text) {
    var parts = String(text || '').split(':').map(Number);
    if (parts.length !== 3 || parts.some(isNaN)) return null;
    return ((parts[0] * 3600) + (parts[1] * 60) + parts[2]) % 86400;
  }

  var clockEl = document.getElementById('clock');
  var missionSec = clockSeconds(clockEl.textContent);

  /* Local ticking is only honest while a live feed is fresh: the node stamps the telemetry clock
   * on each frame, so a stale or non-live feed keeps the last value frozen rather than drifting. */
  function feedLive() {
    return state.stream === 'live' && state.at > 0 &&
           (Date.now() - state.at) / 1000 <= STALE_AFTER;
  }

  function clockText(seconds) {
    return pad(Math.floor(seconds / 3600)) + ':' +
           pad(Math.floor(seconds / 60) % 60) + ':' + pad(seconds % 60);
  }

  function tick() {
    if (feedLive() && missionSec !== null) {
      missionSec = (missionSec + 1) % 86400;
    }
    clockEl.textContent = missionSec === null ? ABSENT : clockText(missionSec);
    updateReadouts();
    render();
  }

  /* ------------------------------------------------------------------ stream */

  /* WHY THIS RECONNECTS BY HAND: an EventSource retries a broken CONNECTION by itself, but a
   * response that is not 200 — which is what a restarting bot answers for a few seconds, and what a
   * proxy answers with 502 while it waits — fails the stream permanently. The page then sat on
   * RECONNECTING forever, with no timer left to try again. So every failure closes the stream and
   * opens a new one on a backoff of its own. */
  var es = null;
  var retryMs = 1500;
  var retryTimer = null;

  function scheduleRetry() {
    if (retryTimer) return;
    retryTimer = setTimeout(function () { retryTimer = null; connect(); }, retryMs);
    retryMs = Math.min(Math.round(retryMs * 2), 15000);
  }

  function connect() {
    if (typeof EventSource === 'undefined') { poll(); return; }
    var url = (BOOT.stream_href || (location.pathname.replace(/\/$/, '') + '/stream'));
    // the boot address may already name its server: a second "?server=" makes the value
    // "…?server=…", no server matches it, and the stream answers nothing but errors
    if (BOOT.server && url.indexOf('?') < 0) {
      url += '?' + encodeURIComponent(BOOT.server_param || 'server') + '=' + encodeURIComponent(BOOT.server);
    }
    var source;
    try {
      source = new EventSource(url);
    } catch (err) {
      state.connected = false;
      updateReadouts();
      scheduleRetry();
      return;
    }
    es = source;
    source.addEventListener('frame', function (ev) {
      state.connected = true;
      noteArrival();
      try { applyFrame(JSON.parse(ev.data)); } catch (err) { /* a malformed frame is skipped */ }
    });
    source.onopen = function () { state.connected = true; retryMs = 1500; updateReadouts(); };
    source.onerror = function () {
      state.connected = false;
      updateReadouts();
      if (es === source) { es = null; }
      try { source.close(); } catch (err) { /* already closed */ }
      scheduleRetry();
    };
  }

  function poll() {
    state.connected = false;
    updateReadouts();
  }

  /* ------------------------------------------------------------------ boot */

  function resize() {
    vw = scopeEl.clientWidth;
    vh = scopeEl.clientHeight;
    if (mapEl && mctx) {
      // the canvas is the size of the SCREEN, not of the map: one bitmap means no tile joins at all
      mapEl.width = Math.round(vw * dpr);
      mapEl.height = Math.round(vh * dpr);
      mapEl.style.width = vw + 'px';
      mapEl.style.height = vh + 'px';
    }
    if (ovEl) ovEl.setAttribute('viewBox', '0 0 ' + vw + ' ' + vh);
    if (!hasMap) return;
    // the first layout is the first honest size: fitting before it fits a zero-sized screen and
    // leaves the camera at a zoom nobody asked for
    if (!state.placed && vw > 0 && vh > 0) {
      state.placed = true;
      var c = fitCentre();
      centreOn(c.x, c.z, minScale());
      return;
    }
    clampCam();
    render();
  }

  var resizeObserver = null;
  if (hasMap) {
    window.addEventListener('resize', resize);
    // a flex child can still be 0x0 when this script runs: observe the scope so the camera is fitted
    // to the size the map actually got, not to a zero-sized screen
    if (window.ResizeObserver) {
      resizeObserver = new window.ResizeObserver(function () { resize(); });
      resizeObserver.observe(scopeEl);
    }
    resize();

    // initial camera: the whole theatre, never the world square around it
    (function () {
      var c = fitCentre();
      centreOn(c.x, c.z, minScale());
    })();
  }

  if (!BOOT.has_tiles) { showPendingBase(); }

  connect();
  setInterval(tick, 1000);

  // a hook the render harness uses to hand the page a synthetic keyframe
  window.__scope = {
    feed: function (frame) { applyFrame(frame); },
    // advance every contact's silent clock: a harness has no wall clock to wait on, and this is the
    // same bookkeeping ``applyFrame`` does for a contact the frame left out
    silence: function (seconds) {
      TRACKS.forEach(function (t) { t.silent = (t.silent || 0) + seconds; });
      render();
    },
    hover: function (id) { state.hover = id; state.pinned = id; paintCard(trackById(id)); render(); },
    view: function (k, v) { view[k] = v; render(); },
    camera: function (x, z, s) { centreOn(x, z, s); },
    // the measurement line's ends, by the ids the page holds between frames
    link: function () { return link ? { a: link.a, b: link.b } : null; },
    // the geometry a harness reads to check placement and zoom: the camera, the fitted box and the
    // screen position of one grid of points, so a pin can compare pixels instead of eyeballing
    math: function () {
      var box = fitBox();
      return { vw: vw, vh: vh, cam: { tx: cam.tx, ty: cam.ty, s: cam.s },
               minScale: minScale(), box: box, level: tileLevel(),
               here: function (x, z) { return toScreen(project(x, z)); } };
    },
    tiles: function () {
      var count = 0, loaded = 0;
      for (var k in tileImgs) {
        count++;
        if (tileImgs[k].complete && tileImgs[k].naturalWidth > 0) loaded++;
      }
      return { level: tileLevel(), count: count, loaded: loaded, missing: state.missingTiles };
    }
  };
})();
