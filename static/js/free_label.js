/* =========================================================
   free_label.js – AWI PermafrostLabel
   Free labelling: draw on web basemaps, no GeoTIFF needed.
   Mirrors label_tool.js's hand-rolled draw architecture.
   ========================================================= */

// ── Quadkey helper for Bing Maps tiles ─────────────────────
function tileToQuadkey(x, y, z) {
  let key = '';
  for (let i = z; i > 0; i--) {
    let d = 0;
    const mask = 1 << (i - 1);
    if (x & mask) d += 1;
    if (y & mask) d += 2;
    key += d;
  }
  return key;
}

const BingLayer = L.TileLayer.extend({
  getTileUrl(coords) {
    const q = tileToQuadkey(coords.x, coords.y, coords.z);
    const server = Math.floor(Math.random() * 4);
    return `https://ecn.t${server}.tiles.virtualearth.net/tiles/a${q}.jpeg?g=1`;
  }
});

// ── Basemap catalogue ───────────────────────────────────────
const BASEMAPS = [
  { id:'esri_imagery', name:'Esri World Imagery', desc:'Maxar/DigitalGlobe, zoom 23 in much of the Arctic',
    stars:5, icon:'🛰️', bg:'linear-gradient(135deg,#1a3a2a,#2d6040)', type:'xyz',
    url:'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
    attr:'© Esri, Maxar, GeoEye, Earthstar Geographics', max:23, group:'satellite' },
  { id:'esri_clarity', name:'Esri Clarity', desc:'Enhanced sharpening, often crisper than standard Esri',
    stars:5, icon:'✨', bg:'linear-gradient(135deg,#1a2a3a,#2d4060)', type:'xyz',
    url:'https://clarity.maptiles.arcgis.com/arcgis/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
    attr:'© Esri', max:23, group:'satellite' },
  { id:'google_satellite', name:'Google Maps Satellite', desc:'High-res, frequently updated, strong Arctic coverage',
    stars:5, icon:'🌐', bg:'linear-gradient(135deg,#1e3a1e,#346034)', type:'xyz_s',
    url:'https://mt{s}.google.com/vt/lyrs=s&x={x}&y={y}&z={z}', subs:['0','1','2','3'],
    attr:'© Google', max:21, group:'satellite', note:'Unofficial tiles, research use only' },
  { id:'google_hybrid', name:'Google Hybrid', desc:'Satellite plus road and place labels',
    stars:4, icon:'🗺️', bg:'linear-gradient(135deg,#1e3030,#305050)', type:'xyz_s',
    url:'https://mt{s}.google.com/vt/lyrs=y&x={x}&y={y}&z={z}', subs:['0','1','2','3'],
    attr:'© Google', max:21, group:'satellite', note:'Unofficial tiles, research use only' },
  { id:'bing_aerial', name:'Bing Aerial', desc:'Microsoft, high-res globally, strong Arctic data',
    stars:5, icon:'🔷', bg:'linear-gradient(135deg,#1a2a40,#2a4060)', type:'bing',
    attr:'© Microsoft, Bing', max:20, group:'satellite' },
  { id:'esri_topo', name:'Esri World Topo', desc:'Terrain, contours, place names for reference',
    stars:3, icon:'🏔️', bg:'linear-gradient(135deg,#c8d8c0,#a8c090)', type:'xyz',
    url:'https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}',
    attr:'© Esri', max:23, group:'reference' },
  { id:'osm', name:'OpenStreetMap', desc:'Roads, rivers, place names for context',
    stars:2, icon:'🗾', bg:'linear-gradient(135deg,#d4e8f0,#b8d4e4)', type:'xyz_s',
    url:'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', subs:'abc',
    attr:'© OpenStreetMap contributors', max:19, group:'reference' },
];

// ── State ───────────────────────────────────────────────────
let map, tileLayer, drawnItems;
let existingItems;
let freeGridLayer;
let currentMode        = 'cursor';
let activeClassId      = null;
let pendingLayer       = null;
let pendingLabels      = [];
let savedCount         = 0;
let existingCount      = 0;
let activeDrawHandler  = null;
let deleteClickHandler = null;
let activeBmId         = 'esri_imagery';
let activeBmName       = 'Esri World Imagery';
let wand               = null;
let wandAvailable      = false;
let wandBasemapIds     = new Set();
let freeGridLayersByKey = new Map();
let freeGridSelectedKey = null;
let freeGridProgress = null;

const FREE_TO_WAND_BASEMAP_ID = {
  esri_imagery: 'esri_world_imagery',
  esri_clarity: 'esri_world_imagery',
  google_satellite: 'google_satellite',
  google_hybrid: 'google_hybrid',
  bing_aerial: null,
  esri_topo: null,
  osm: null,
};

// ── Init ────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  map = L.map('map', {
    zoomControl: true,
    attributionControl: true,
    worldCopyJump: false,
    maxBounds: [[-85, -180], [85, 180]],
    maxBoundsViscosity: 1.0,
    bounceAtZoomLimits: false,
  });
  map.setView([72, 90], 5);

  existingItems = new L.FeatureGroup();
  map.addLayer(existingItems);

  drawnItems = new L.FeatureGroup();
  map.addLayer(drawnItems);

  map.createPane('freeGridPane');
  map.getPane('freeGridPane').style.zIndex = 350;
  freeGridLayer = L.geoJSON(null, {
    pane: 'freeGridPane',
    bubblingMouseEvents: true,
    style: feature => styleFreeGridFeature(feature?.properties || {}, false),
    onEachFeature: (feature, layer) => bindFreeGridFeature(feature, layer),
  }).addTo(map);

  applyBasemap('esri_imagery');

  map.on('mousemove', e => {
    setVal('sb-lat', e.latlng.lat.toFixed(6));
    setVal('sb-lon', e.latlng.lng.toFixed(6));
  });
  map.on('zoomend', onZoomChange);
  onZoomChange();

  buildBasemapPanel();

  wand = new WandMode(map, {
    getContext: () => ({
      source: 'basemap',
      basemap: FREE_TO_WAND_BASEMAP_ID[activeBmId] || null,
    }),
    classForKey: (k) => CLASSES.find(c => c.number === parseInt(k, 10))?.id ?? null,
    onCommit: (geojson, classId, meta) => saveWandLabel(geojson, classId, meta),
    onStatus: text => setVal('sb-mode', text),
  });
  updateWandAvailabilityUi();
  wand.attach().then(ok => {
    wandAvailable = !!ok;
    const allowed = wand?.status?.wand_basemaps;
    wandBasemapIds = new Set(Array.isArray(allowed) ? allowed : []);
    updateWandAvailabilityUi();
  });

  document.addEventListener('keydown', onKeyDown);

  ['goto-lat', 'goto-lon', 'goto-zoom'].forEach(id => {
    document.getElementById(id)?.addEventListener('keydown', e => {
      if (e.key === 'Enter') gotoCoords();
    });
  });

  if (CLASSES.length) selectClass(CLASSES[0].id);
  loadExistingLabels();
  loadFreeGrid();
});

function setVal(id, val) {
  const el = document.getElementById(id);
  if (el) el.textContent = val;
}

function mpp(zoom) {
  const m = (2 * Math.PI * 6378137) / (256 * Math.pow(2, zoom));
  return m < 1 ? m.toFixed(2) + ' m/px'
       : m < 1000 ? Math.round(m) + ' m/px'
       : (m / 1000).toFixed(1) + ' km/px';
}

function onZoomChange() {
  const z = map.getZoom();
  setVal('sb-zoom', z);
  setVal('zoom-val', z);
  setVal('res-val', '~' + mpp(z));
}

function styleFreeGridFeature(props, isSelected) {
  if (props.visited) {
    return {
      color: isSelected ? '#93c5fd' : '#2563eb',
      weight: isSelected ? 2.4 : 1.3,
      fillColor: '#3b82f6',
      fillOpacity: isSelected ? 0.34 : 0.18,
      dashArray: '',
    };
  }
  return {
    color: isSelected ? '#f8fafc' : '#7abfdc',
    weight: isSelected ? 2.2 : 1.1,
    fillColor: '#8ecae6',
    fillOpacity: isSelected ? 0.14 : 0.04,
    dashArray: isSelected ? '' : '5 4',
  };
}

function setFreeGridInteractive(isInteractive) {
  const pane = map?.getPane?.('freeGridPane');
  if (!pane) return;
  // When drawing, disable pointer events on the guide grid so map clicks are not swallowed.
  pane.style.pointerEvents = isInteractive ? 'auto' : 'none';

  // Also toggle per-feature interactivity because vector layers can still consume clicks.
  if (freeGridLayer?.eachLayer) {
    freeGridLayer.eachLayer(layer => {
      layer.options.interactive = isInteractive;
      if (layer._path) layer._path.style.pointerEvents = isInteractive ? 'auto' : 'none';
    });
  }
}

function applyFreeGridLayerStyle(layer) {
  if (!layer?.feature?.properties || !layer.setStyle) return;
  layer.setStyle(styleFreeGridFeature(layer.feature.properties, layer.feature.properties.cell_key === freeGridSelectedKey));
}

function bindFreeGridFeature(feature, layer) {
  const props = feature.properties || {};
  if (props.cell_key) freeGridLayersByKey.set(props.cell_key, layer);
  applyFreeGridLayerStyle(layer);
  layer.on('click', event => {
    if (currentMode !== 'cursor') return;
    selectFreeGridCell(props.cell_key || null);
    if (event.originalEvent) L.DomEvent.stopPropagation(event.originalEvent);
  });
  layer.bindPopup(freeGridPopupHTML(props));
}

function freeGridPopupHTML(props) {
  return `<div style="font-family:'Plus Jakarta Sans',sans-serif;font-size:.8rem;min-width:150px;">
    <strong>${props.cell_label || 'Cell'}</strong>
    <div style="color:#64748b;font-size:.74rem;margin-top:.2rem;">${props.visited ? 'Visited' : 'Open'}</div>
    ${props.visited_by ? `<div style="color:#3b8ab8;font-size:.72rem;margin-top:.15rem;">by ${props.visited_by}</div>` : ''}
  </div>`;
}

function updateFreeGridPanel() {
  const panel = document.getElementById('free-grid-panel');
  if (!panel) return;
  if (!FREE_GRID_ENABLED && !freeGridLayersByKey.size) {
    panel.classList.add('hidden');
    return;
  }
  panel.classList.remove('hidden');

  setVal('grid-visited-count', freeGridProgress?.visited_cells ?? 0);
  setVal('grid-remaining-count', freeGridProgress?.remaining_cells ?? 0);
  setVal('grid-total-count', freeGridProgress?.total_cells ?? 0);

  const labelEl = document.getElementById('grid-selected-label');
  const statusEl = document.getElementById('grid-selected-status');
  const btn = document.getElementById('btn-grid-visit');
  const zoomBtn = document.getElementById('btn-grid-zoom');
  const layer = freeGridSelectedKey ? freeGridLayersByKey.get(freeGridSelectedKey) : null;
  const props = layer?.feature?.properties || null;

  if (!props) {
    if (labelEl) labelEl.textContent = 'No cell selected';
    if (statusEl) statusEl.textContent = 'Use cursor mode and click a grid cell to mark it visited.';
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Mark Cell Visited';
    }
    if (zoomBtn) zoomBtn.disabled = !freeGridLayersByKey.size;
    return;
  }

  if (labelEl) labelEl.textContent = props.cell_label || 'Selected cell';
  if (statusEl) {
    statusEl.textContent = props.visited
      ? `Visited${props.visited_by ? ` by ${props.visited_by}` : ''}${props.visited_at ? ` at ${props.visited_at}` : ''}`
      : 'Selected cell is still open.';
  }
  if (btn) {
    btn.disabled = Boolean(props.visited);
    btn.textContent = props.visited ? 'Cell Already Visited' : 'Mark Cell Visited';
  }
  if (zoomBtn) zoomBtn.disabled = false;
}

function selectFreeGridCell(cellKey) {
  if (freeGridSelectedKey === cellKey) return;
  const prev = freeGridSelectedKey ? freeGridLayersByKey.get(freeGridSelectedKey) : null;
  freeGridSelectedKey = cellKey;
  if (prev) applyFreeGridLayerStyle(prev);
  if (cellKey) {
    const next = freeGridLayersByKey.get(cellKey);
    if (next) {
      applyFreeGridLayerStyle(next);
      next.openPopup();
    }
  }
  updateFreeGridPanel();
}

async function loadFreeGrid() {
  if (!freeGridLayer) return;
  try {
    const resp = await fetch('/api/free-grid');
    if (!resp.ok) return;
    const data = await resp.json();

    freeGridLayersByKey.clear();
    freeGridLayer.clearLayers();
    if (data.features?.length) freeGridLayer.addData(data);
    freeGridProgress = data.progress || null;

    if (freeGridSelectedKey && !freeGridLayersByKey.has(freeGridSelectedKey)) freeGridSelectedKey = null;
    if (freeGridSelectedKey) {
      const selected = freeGridLayersByKey.get(freeGridSelectedKey);
      if (selected) applyFreeGridLayerStyle(selected);
    }

    if (!existingCount && data.features?.length) {
      const bounds = freeGridLayer.getBounds();
      if (bounds?.isValid?.()) {
        map.fitBounds(bounds.pad(0.05), { maxZoom: 12, animate: false });
      }
    }
    setFreeGridInteractive(currentMode === 'cursor');
    updateFreeGridPanel();
  } catch (err) {
    console.error('Free grid load error:', err);
  }
}

async function markSelectedGridVisited() {
  if (!freeGridSelectedKey) return;
  const btn = document.getElementById('btn-grid-visit');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Saving…';
  }
  try {
    const resp = await fetch('/api/free-grid/visit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cell_key: freeGridSelectedKey }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.error || 'Failed to mark cell visited');

    const layer = freeGridLayersByKey.get(freeGridSelectedKey);
    if (layer?.feature?.properties) {
      layer.feature.properties.visited = true;
      layer.feature.properties.visited_by = data.visited_by || WORKER_NAME;
      layer.feature.properties.visited_at = data.visited_at || null;
      layer.setPopupContent(freeGridPopupHTML(layer.feature.properties));
      applyFreeGridLayerStyle(layer);
    }
    freeGridProgress = data.progress || freeGridProgress;
    updateFreeGridPanel();
  } catch (err) {
    alert(err.message || 'Failed to mark cell visited');
    updateFreeGridPanel();
  }
}

function zoomToFreeGrid() {
  if (!freeGridLayer) return;
  const bounds = freeGridLayer.getBounds?.();
  if (!bounds || !bounds.isValid?.()) return;
  map.fitBounds(bounds.pad(0.05), { maxZoom: 13, animate: true });
}

// ── Basemaps ────────────────────────────────────────────────
function applyBasemap(id) {
  const bm = BASEMAPS.find(b => b.id === id);
  if (!bm) return;

  activeBmId = id;
  activeBmName = bm.name;

  if (tileLayer) map.removeLayer(tileLayer);

  if (bm.type === 'bing') {
    tileLayer = new BingLayer('', { maxZoom: bm.max || 20, attribution: bm.attr, noWrap: true }).addTo(map);
  } else {
    const opts = {
      maxZoom: bm.max || 19,
      attribution: bm.attr,
      noWrap: true,
    };
    if (bm.subs) {
      opts.subdomains = bm.subs;
    } else if (typeof bm.url === 'string' && bm.url.includes('{s}')) {
      opts.subdomains = 'abc';
    }
    tileLayer = L.tileLayer(bm.url, opts).addTo(map);
  }
  tileLayer.bringToBack();
  if (drawnItems) drawnItems.bringToFront();

  const ribbonEl = document.getElementById('current-bm-name');
  if (ribbonEl) ribbonEl.textContent = bm.name.split(' ').slice(0, 3).join(' ');
  setVal('sb-basemap', bm.name);

  document.querySelectorAll('.bm-item').forEach(el => {
    el.classList.toggle('active', el.dataset.bmId === id);
  });
  updateWandAvailabilityUi();
}

function updateWandAvailabilityUi() {
  const btn = document.getElementById('btn-wand');
  if (!btn) return;
  const mappedId = FREE_TO_WAND_BASEMAP_ID[activeBmId] || null;
  const isGoogle = activeBmId.startsWith('google_');
  const eligible = wandAvailable && mappedId && wandBasemapIds.has(mappedId) && !isGoogle;
  btn.style.display = eligible ? '' : 'none';
  if (!eligible && currentMode === 'wand') setMode('cursor');
}

function buildBasemapPanel() {
  const list = document.getElementById('bm-list');
  if (!list) return;
  let lastGroup = null;
  BASEMAPS.forEach(bm => {
    if (bm.group !== lastGroup) {
      lastGroup = bm.group;
      const lbl = document.createElement('div');
      lbl.className = 'bm-section-label';
      lbl.textContent = bm.group === 'satellite' ? '— Satellite Imagery —' : '— Reference Maps —';
      list.appendChild(lbl);
    }
    const item = document.createElement('div');
    item.className = 'bm-item' + (bm.id === activeBmId ? ' active' : '');
    item.dataset.bmId = bm.id;
    const stars = '<span class="bm-stars">' + '★'.repeat(bm.stars) +
                  '<span class="off">' + '★'.repeat(5 - bm.stars) + '</span></span>';
    item.innerHTML = `
      <div class="bm-thumb" style="background:${bm.bg};">${bm.icon}</div>
      <div class="bm-info">
        <div class="bm-name">${bm.name}</div>
        <div style="display:flex;align-items:center;gap:.35rem;margin-top:.05rem;">${stars}<span class="bm-desc">${bm.desc}</span></div>
        ${bm.note ? `<div class="bm-note">⚠ ${bm.note}</div>` : ''}
      </div>`;
    item.addEventListener('click', () => applyBasemap(bm.id));
    list.appendChild(item);
  });
}

function toggleBasemapPanel() {
  document.getElementById('bm-panel').classList.toggle('hidden');
}

function toggleGoto() {
  const panel = document.getElementById('goto-panel');
  panel.classList.toggle('hidden');
  if (!panel.classList.contains('hidden')) document.getElementById('goto-lat').focus();
}

function gotoCoords() {
  const lat = parseFloat(document.getElementById('goto-lat').value);
  const lon = parseFloat(document.getElementById('goto-lon').value);
  const zoom = parseInt(document.getElementById('goto-zoom').value, 10) || 12;
  if (isNaN(lat) || isNaN(lon)) return;
  map.setView([lat, lon], zoom);
  document.getElementById('goto-panel').classList.add('hidden');
}

// ── Drawing Modes ───────────────────────────────────────────
function setMode(mode) {
  if (activeDrawHandler)  { activeDrawHandler.disable(); activeDrawHandler = null; }
  if (deleteClickHandler) { map.off('click', deleteClickHandler); deleteClickHandler = null; }
  if (wand && mode !== 'wand') wand.disable();
  if (drawMarker) { map.removeLayer(drawMarker); drawMarker = null; }
  drawStart = null;

  currentMode = mode;
  setVal('sb-mode', mode);
  setFreeGridInteractive(mode === 'cursor');

  ['btn-cursor','btn-rectangle','btn-point','btn-polygon','btn-wand','btn-delete'].forEach(id => {
    document.getElementById(id)?.classList.remove('active','active-danger');
  });
  const modeToBtn = { cursor:'btn-cursor', rectangle:'btn-rectangle', point:'btn-point', stream:'btn-stream', polygon:'btn-polygon', wand:'btn-wand', delete:'btn-delete' };
  const btn = document.getElementById(modeToBtn[mode] || 'btn-cursor');
  btn?.classList.add(mode === 'delete' ? 'active-danger' : 'active');

  if (mode === 'rectangle') {
    startRectangleDraw();
  } else if (mode === 'point') {
    startPointDraw();
  } else if (mode === 'stream') {
    startStreamDraw();
  } else if (mode === 'polygon') {
    startPolygonDraw();
  } else if (mode === 'wand') {
    if (document.getElementById('btn-wand')?.style.display === 'none') {
      setVal('sb-mode', 'Wand unavailable for this basemap');
      setMode('cursor');
      return;
    }
    wand?.enable();
  } else if (mode === 'delete') {
    map.dragging.disable();
    deleteClickHandler = e => {
      const entry = findEntryAtPoint(e.latlng);
      if (entry) deleteLabel(entry);
    };
    map.on('click', deleteClickHandler);
  } else if (mode === 'cursor') {
    map.dragging.enable();
  }
}

let drawStart = null;
let drawMarker = null;
let polygonVertices = [];
let polygonMarkers = [];
let polygonOnClick = null;
let polygonOnDblClick = null;
let polygonOnContextMenu = null;
let streamVertices = [];
let streamMarkers = [];
let streamOnMouseDown = null;
let streamOnMouseMove = null;
let streamOnMouseUp = null;
let streamOnContextMenu = null;
let streamTempLine = null;
let streamIsDrawing = false;

function startPointDraw() {
  map.dragging.disable();

  const onClick = e => {
    map.off('click', onClick);
    const pt = L.circleMarker(e.latlng, {
      radius: 6,
      color: '#7abfdc',
      weight: 2,
      fillColor: '#7abfdc',
      fillOpacity: 0.25,
    });
    onShapeCreated({ layer: pt, layerType: 'point' });
  };

  map.on('click', onClick);
  activeDrawHandler = { disable: () => map.off('click', onClick) };
}

function startStreamDraw() {
  map.dragging.disable();
  streamVertices = [];
  streamMarkers = [];
  streamTempLine = null;
  streamIsDrawing = false;

  const addVertexMarker = latlng => {
    const m = L.circleMarker(latlng, {
      radius: 2.5,
      color: '#7abfdc',
      weight: 1,
      fillColor: '#fff',
      fillOpacity: 0.9,
      interactive: false,
    });
    m.addTo(map);
    streamMarkers.push(m);
  };

  const clearStreamMarkers = () => {
    streamMarkers.forEach(m => { try { map.removeLayer(m); } catch (_) {} });
    streamMarkers = [];
  };

  const updateTempLine = () => {
    if (streamTempLine) map.removeLayer(streamTempLine);
    if (streamVertices.length < 2) return;
    const pts = streamVertices.map(v => [v.lat, v.lng]);
    streamTempLine = L.polyline(pts, {
      color: '#7abfdc',
      weight: 2,
      opacity: 0.8,
      lineJoin: 'round',
      lineCap: 'round',
      interactive: false,
    }).addTo(map);
  };

  const pushVertex = latlng => {
    const last = streamVertices[streamVertices.length - 1];
    if (last) {
      const a = map.latLngToContainerPoint(last);
      const b = map.latLngToContainerPoint(latlng);
      // Skip near-duplicates to keep tracing responsive.
      if (a.distanceTo(b) < 6) return;
    }
    streamVertices.push(latlng);
    addVertexMarker(latlng);
    updateTempLine();
  };

  const finalizeStream = () => {
    if (streamVertices.length < 3) {
      alert('Stream polygon requires at least 3 points. Hold left mouse and trace, then right-click to close.');
      return;
    }

    map.off('mousedown', streamOnMouseDown);
    map.off('mousemove', streamOnMouseMove);
    map.off('mouseup', streamOnMouseUp);
    map.off('contextmenu', streamOnContextMenu);

    const pts = streamVertices.map(v => [v.lat, v.lng]);
    if (streamTempLine) map.removeLayer(streamTempLine);
    clearStreamMarkers();

    const poly = L.polygon(pts, {
      color: '#7abfdc',
      weight: 2,
      fillOpacity: 0.1,
      lineJoin: 'round',
      lineCap: 'round',
      smoothFactor: 0,
    });

    streamVertices = [];
    streamOnMouseDown = null;
    streamOnMouseMove = null;
    streamOnMouseUp = null;
    streamOnContextMenu = null;
    streamTempLine = null;
    streamIsDrawing = false;

    onShapeCreated({ layer: poly, layerType: 'polygon' });
  };

  streamOnMouseDown = e => {
    if (e.originalEvent && e.originalEvent.button !== 0) return;
    streamIsDrawing = true;
    pushVertex(e.latlng);
  };

  streamOnMouseMove = e => {
    if (!streamIsDrawing) return;
    pushVertex(e.latlng);
  };

  streamOnMouseUp = e => {
    if (!streamIsDrawing) return;
    pushVertex(e.latlng);
    streamIsDrawing = false;
  };

  streamOnContextMenu = e => {
    if (e.originalEvent) e.originalEvent.preventDefault();
    finalizeStream();
  };

  map.on('mousedown', streamOnMouseDown);
  map.on('mousemove', streamOnMouseMove);
  map.on('mouseup', streamOnMouseUp);
  map.on('contextmenu', streamOnContextMenu);

  activeDrawHandler = { disable: () => {
    if (streamOnMouseDown) map.off('mousedown', streamOnMouseDown);
    if (streamOnMouseMove) map.off('mousemove', streamOnMouseMove);
    if (streamOnMouseUp) map.off('mouseup', streamOnMouseUp);
    if (streamOnContextMenu) map.off('contextmenu', streamOnContextMenu);
    streamVertices = [];
    streamOnMouseDown = null;
    streamOnMouseMove = null;
    streamOnMouseUp = null;
    streamOnContextMenu = null;
    streamIsDrawing = false;
    clearStreamMarkers();
    if (streamTempLine) { map.removeLayer(streamTempLine); streamTempLine = null; }
  }};
}

function startRectangleDraw() {
  map.dragging.disable();
  drawStart = null;
  drawMarker = null;

  const onMouseDown = e => {
    drawStart = e.latlng;
    if (drawMarker) map.removeLayer(drawMarker);
    drawMarker = L.marker(drawStart, { opacity: 0.5 }).addTo(map);
  };
  const onMouseMove = e => {
    if (!drawStart) return;
    if (drawMarker) map.removeLayer(drawMarker);
    drawMarker = L.rectangle([[drawStart.lat, drawStart.lng], [e.latlng.lat, e.latlng.lng]],
      { color:'#7abfdc', weight:2, fillOpacity:0.1 }).addTo(map);
  };
  const onMouseUp = e => {
    if (!drawStart) return;
    map.off('mousedown', onMouseDown);
    map.off('mousemove', onMouseMove);
    map.off('mouseup', onMouseUp);

    const rect = L.rectangle([[drawStart.lat, drawStart.lng], [e.latlng.lat, e.latlng.lng]],
      { color:'#7abfdc', weight:2, fillOpacity:0.1 });

    if (drawMarker) map.removeLayer(drawMarker);
    drawStart = null;
    drawMarker = null;
    onShapeCreated({ layer: rect, layerType: 'rectangle' });
  };

  map.on('mousedown', onMouseDown);
  map.on('mousemove', onMouseMove);
  map.on('mouseup', onMouseUp);
  activeDrawHandler = { disable: () => {
    map.off('mousedown', onMouseDown);
    map.off('mousemove', onMouseMove);
    map.off('mouseup', onMouseUp);
  }};
}

function startPolygonDraw() {
  map.dragging.disable();
  polygonVertices = [];
  let tempLine = null;

  const addVertexMarker = latlng => {
    const m = L.circleMarker(latlng, { radius:4, color:'#7abfdc', weight:2, fillColor:'#fff', fillOpacity:1 });
    m.addTo(map);
    polygonMarkers.push(m);
  };
  const clearVertexMarkers = () => {
    polygonMarkers.forEach(m => { try { map.removeLayer(m); } catch (_) {} });
    polygonMarkers = [];
  };

  polygonOnClick = e => {
    polygonVertices.push(e.latlng);
    addVertexMarker(e.latlng);
    if (polygonVertices.length >= 2) {
      const pts = polygonVertices.map(v => [v.lat, v.lng]);
      if (tempLine) map.removeLayer(tempLine);
      tempLine = L.polyline(pts, { color:'#7abfdc', weight:2, opacity:0.7, lineJoin:'round', lineCap:'round' }).addTo(map);
    }
  };

  polygonOnDblClick = () => {
    if (polygonVertices.length < 3) { alert('Polygon requires at least 3 points'); return; }
    map.off('click', polygonOnClick);
    map.off('dblclick', polygonOnDblClick);
    map.off('contextmenu', polygonOnContextMenu);

    const pts = polygonVertices.map(v => [v.lat, v.lng]);
    if (tempLine) map.removeLayer(tempLine);
    clearVertexMarkers();

    const poly = L.polygon(pts, { color:'#7abfdc', weight:2, fillOpacity:0.1, lineJoin:'round', lineCap:'round', smoothFactor:0 });

    polygonVertices = [];
    polygonOnClick = null;
    polygonOnDblClick = null;
    polygonOnContextMenu = null;
    onShapeCreated({ layer: poly, layerType: 'polygon' });
  };

  // Right-click closes polygon immediately to avoid double-click completion lag.
  polygonOnContextMenu = e => {
    if (e.originalEvent) e.originalEvent.preventDefault();
    polygonOnDblClick();
  };

  map.on('click', polygonOnClick);
  map.on('dblclick', polygonOnDblClick);
  map.on('contextmenu', polygonOnContextMenu);
  activeDrawHandler = { disable: () => {
    if (polygonOnClick) map.off('click', polygonOnClick);
    if (polygonOnDblClick) map.off('dblclick', polygonOnDblClick);
    if (polygonOnContextMenu) map.off('contextmenu', polygonOnContextMenu);
    polygonVertices = [];
    polygonOnClick = null;
    polygonOnDblClick = null;
    polygonOnContextMenu = null;
    clearVertexMarkers();
    if (tempLine) { map.removeLayer(tempLine); tempLine = null; }
  }};
}

function deleteSelected() {
  setMode(currentMode === 'delete' ? 'cursor' : 'delete');
}

function onShapeCreated(e) {
  if (activeDrawHandler) { activeDrawHandler.disable(); activeDrawHandler = null; }
  map.dragging.enable();
  pendingLayer = { layer: e.layer, type: e.layerType };
  document.getElementById('class-picker-overlay').style.display = 'flex';
}

// ── Class Management ────────────────────────────────────────
function selectClass(classId) {
  activeClassId = classId;
  const cls = CLASSES.find(c => c.id === classId);
  if (!cls) return;
  document.querySelectorAll('.class-item').forEach(el => el.classList.remove('selected'));
  document.getElementById('class-item-' + classId)?.classList.add('selected');
}

function isOtherClass(classId) {
  const cls = CLASSES.find(c => c.id === classId);
  if (!cls) return false;
  return cls.number === 0 || (cls.name || '').toLowerCase() === 'other';
}

function findClassByName(name) {
  const target = (name || '').trim().toLowerCase();
  if (!target) return null;
  return CLASSES.find(c => (c.name || '').trim().toLowerCase() === target) || null;
}

async function resolveOtherClassChoice() {
  const suggestions = CLASSES.filter(c => c.number !== 0).slice(0, 14)
    .map(c => `${c.number}: ${c.name}`).join('\n');
  const raw = window.prompt(
    `Other class selected.\nType an existing class number/name, or enter a new class name.\n\nExisting classes:\n${suggestions}`
  );
  if (raw === null) return null;
  const value = raw.trim();
  if (!value) return null;

  const num = Number.parseInt(value, 10);
  if (Number.isInteger(num)) {
    const byNum = CLASSES.find(c => c.number === num && c.number !== 0);
    if (byNum) return byNum.id;
  }
  const byName = findClassByName(value);
  if (byName && byName.number !== 0) return byName.id;

  const resp = await fetch('/api/classes/resolve-other', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name: value }),
  });
  if (!resp.ok) {
    let msg = 'Could not resolve class.';
    try { const d = await resp.json(); if (d?.error) msg = d.error; } catch {}
    alert(msg);
    return null;
  }
  const resolved = await resp.json();
  if (!CLASSES.find(c => c.id === resolved.id)) {
    CLASSES.push({ id: resolved.id, number: resolved.number, name: resolved.name,
                   color: resolved.color || '#9E9E9E', description: "Created from 'Other'" });
  }
  return resolved.id;
}

function cancelPending() {
  document.getElementById('class-picker-overlay').style.display = 'none';
  pendingLayer = null;
}

async function assignClass(classId) {
  document.getElementById('class-picker-overlay').style.display = 'none';
  let targetClassId = classId;
  if (isOtherClass(classId)) {
    const resolvedId = await resolveOtherClassChoice();
    if (!resolvedId) {
      if (pendingLayer) document.getElementById('class-picker-overlay').style.display = 'flex';
      return;
    }
    targetClassId = resolvedId;
  }
  selectClass(targetClassId);
  if (pendingLayer) confirmWithClass(targetClassId);
}

function confirmWithClass(classId) {
  if (!pendingLayer) return;
  const { layer, type } = pendingLayer;
  pendingLayer = null;

  const cls = CLASSES.find(c => c.id === classId);
  if (!cls) return;

  styleLayer(layer, cls.color, true);
  drawnItems.addLayer(layer);

  const entry = { layer, classId, type, saved: false, label_id: null, basemap: activeBmName };
  pendingLabels.push(entry);
  layer.bindPopup(popupHTML(cls, entry.basemap, true));
  layer.on('click', () => { if (currentMode === 'delete') deleteLabel(entry); });

  updateCounts();
  saveEntry(entry);

  if (currentMode === 'rectangle' || currentMode === 'point' || currentMode === 'stream' || currentMode === 'polygon') {
    const m = currentMode;
    setTimeout(() => setMode(m), 60);
  }
}

async function saveWandLabel(geojson, classId, meta = {}) {
  let targetClassId = classId;
  if (isOtherClass(classId)) {
    const resolvedId = await resolveOtherClassChoice();
    if (!resolvedId) {
      setVal('sb-mode', 'Wand: save cancelled');
      return;
    }
    targetClassId = resolvedId;
  }

  const cls = CLASSES.find(c => c.id === targetClassId);
  if (!cls) return;

  const geoLayer = L.geoJSON(geojson);
  const layer = geoLayer.getLayers().length === 1 ? geoLayer.getLayers()[0] : geoLayer;
  styleLayer(layer, cls.color, true);
  drawnItems.addLayer(layer);

  const entry = { layer, classId: targetClassId, type: 'polygon', saved: false, label_id: null, basemap: activeBmName, meta };
  pendingLabels.push(entry);
  layer.bindPopup(popupHTML(cls, entry.basemap, true));
  layer.on('click', () => { if (currentMode === 'delete') deleteLabel(entry); });

  updateCounts();
  await saveEntry(entry);
}

function styleLayer(layer, color, isPending) {
  if (layer.setStyle) {
    layer.setStyle({
      color, weight: isPending ? 2.5 : 2,
      fillColor: color, fillOpacity: isPending ? 0.28 : 0.18,
      dashArray: isPending ? '6 3' : '',
      lineJoin: 'round', lineCap: 'round',
    });
  }
}

function popupHTML(cls, basemap, unsaved) {
  return `<div style="font-family:'Plus Jakarta Sans',sans-serif;font-size:.82rem;min-width:150px;">
    <div style="display:flex;align-items:center;gap:.4rem;margin-bottom:.3rem;">
      <span style="width:10px;height:10px;border-radius:50%;background:${cls.color};display:inline-block;"></span>
      <strong>${cls.name}</strong>
    </div>
    <div style="color:#64748b;font-size:.75rem;">by ${WORKER_NAME}</div>
    <div style="color:#3b8ab8;font-size:.7rem;margin-top:.15rem;">🗺 ${basemap}</div>
    ${unsaved ? '<div style="color:#f59e0b;font-size:.72rem;margin-top:.2rem;">⬤ unsaved</div>' : ''}
  </div>`;
}

function popupExistingHTML(cls, lbl) {
  const clsName = cls?.name || lbl.class_name || 'Unknown';
  const worker = lbl.worker_name || 'unknown';
  const source = lbl.original_filename || 'Unnamed image';
  const basemap = lbl.basemap || 'n/a';
  return `<div style="font-family:'Plus Jakarta Sans',sans-serif;font-size:.82rem;min-width:170px;">
    <div style="display:flex;align-items:center;gap:.4rem;margin-bottom:.25rem;">
      <span style="width:10px;height:10px;border-radius:50%;background:${cls?.color || '#4A90D9'};display:inline-block;"></span>
      <strong>${clsName}</strong>
    </div>
    <div style="color:#64748b;font-size:.75rem;">by ${worker}</div>
    <div style="color:#64748b;font-size:.72rem;margin-top:.1rem;">source: ${source}</div>
    <div style="color:#3b8ab8;font-size:.7rem;margin-top:.15rem;">map: ${basemap}</div>
    <div style="color:#94a3b8;font-size:.7rem;margin-top:.2rem;">existing label</div>
  </div>`;
}

function wrapLongitude(lon) {
  return ((((lon + 180) % 360) + 360) % 360) - 180;
}

function looksLikeLonLatDegrees(coord) {
  return Array.isArray(coord) && coord.length >= 2 &&
    Number.isFinite(coord[0]) && Number.isFinite(coord[1]) &&
    Math.abs(coord[1]) <= 90 && Math.abs(coord[0]) <= 540;
}

function looksLikeWebMercator(coord) {
  if (!Array.isArray(coord) || coord.length < 2) return false;
  if (!Number.isFinite(coord[0]) || !Number.isFinite(coord[1])) return false;
  const max = 20037508.342789244;
  // EPSG:3857 coordinates are meters and should have Y far outside degree range.
  return Math.abs(coord[1]) > 90 &&
         Math.abs(coord[0]) <= max * 1.2 && Math.abs(coord[1]) <= max * 1.2;
}

function mercatorToWgs84(coord) {
  const x = coord[0];
  const y = coord[1];
  const lon = (x / 20037508.342789244) * 180;
  const lat = (Math.atan(Math.exp((y / 20037508.342789244) * Math.PI)) * 360 / Math.PI) - 90;
  return [lon, Math.max(-90, Math.min(90, lat))];
}

function normalizeGeometryCoordinates(node) {
  if (!Array.isArray(node)) return node;
  if (node.length >= 2 && typeof node[0] === 'number' && typeof node[1] === 'number') {
    if (looksLikeLonLatDegrees(node)) {
      return [wrapLongitude(node[0]), node[1], ...node.slice(2)];
    }
    if (looksLikeWebMercator(node)) {
      const projected = mercatorToWgs84(node);
      return [wrapLongitude(projected[0]), projected[1], ...node.slice(2)];
    }
    return [wrapLongitude(node[0]), node[1], ...node.slice(2)];
  }
  return node.map(normalizeGeometryCoordinates);
}

function normalizeGeometryForDisplay(geojson) {
  if (!geojson || !geojson.type) return null;

  if (geojson.type === 'Feature') {
    return {
      ...geojson,
      geometry: normalizeGeometryForDisplay(geojson.geometry),
    };
  }

  if (geojson.type === 'FeatureCollection' && Array.isArray(geojson.features)) {
    return {
      ...geojson,
      features: geojson.features.map(f => ({
        ...f,
        geometry: normalizeGeometryForDisplay(f.geometry),
      })),
    };
  }

  if (!Array.isArray(geojson.coordinates)) return geojson;
  return {
    ...geojson,
    coordinates: normalizeGeometryCoordinates(geojson.coordinates),
  };
}

function layerFromStoredLabel(lbl) {
  if (!lbl?.geojson) return null;
  const parsed = JSON.parse(lbl.geojson);
  const normalized = normalizeGeometryForDisplay(parsed);
  const geo = L.geoJSON(normalized, {
    pointToLayer: (_feature, latlng) => L.circleMarker(latlng, {
      radius: 6,
      weight: 2,
      fillOpacity: 0.2,
    }),
  });
  const layers = geo.getLayers();
  return layers.length ? layers[0] : null;
}

async function loadExistingLabels() {
  try {
    const resp = await fetch('/api/labels');
    if (!resp.ok) return;
    const items = await resp.json();

    for (const lbl of items) {
      let layer;
      try {
        layer = layerFromStoredLabel(lbl);
      } catch {
        continue;
      }
      if (!layer) continue;

      const cls = CLASSES.find(c => c.id === lbl.class_id) ||
                  { color: '#4A90D9', name: lbl.class_name || 'Unknown', id: null };
      styleLayer(layer, cls.color, false);
      if (layer.setStyle) {
        layer.setStyle({
          weight: 1.5,
          fillOpacity: 0.12,
          dashArray: '4 4',
        });
      }
      layer.bindPopup(popupExistingHTML(cls, lbl));
      existingItems.addLayer(layer);
      existingCount += 1;
    }

    if (drawnItems) drawnItems.bringToFront();
    setVal('existing-count', existingCount);

    const bounds = existingItems.getBounds?.();
    if (bounds && bounds.isValid && bounds.isValid()) {
      map.fitBounds(bounds.pad(0.15), {
        maxZoom: 12,
        animate: false,
      });
    }
  } catch (err) {
    console.error('Existing label load error:', err);
  }
}

// ── Save / Delete ───────────────────────────────────────────
async function ensureSession() {
  if (SESSION_IMAGE_ID) return SESSION_IMAGE_ID;
  const name = document.getElementById('session-name')?.value || 'Free Session';
  const resp = await fetch('/api/free_session', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  });
  const data = await resp.json();
  SESSION_IMAGE_ID = data.image_id;
  setVal('session-id-display', '#' + SESSION_IMAGE_ID);
  return SESSION_IMAGE_ID;
}

async function saveEntry(entry, options = {}) {
  if (!entry || entry.saved) return;
  try {
    const imageId = await ensureSession();
    const geom = entry.layer.toGeoJSON().geometry;
    const resp = await fetch('/api/labels', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      keepalive: Boolean(options.keepalive),
      body: JSON.stringify({
        image_id: imageId,
        geometry: geom,
        label_type: entry.type,
        class_id: entry.classId,
        tile_size_m: null,
        basemap: entry.basemap,
        source: entry.meta?.source,
        sam_score: entry.meta?.score,
      }),
    });
    if (!resp.ok) return;

    const data = await resp.json();
    entry.saved = true;
    entry.label_id = data.id;
    savedCount++;

    const cls = CLASSES.find(c => c.id === entry.classId);
    if (cls) {
      styleLayer(entry.layer, cls.color, false);
      entry.layer.getPopup()?.setContent(popupHTML(cls, entry.basemap, false));
    }
    updateCounts();
  } catch (err) {
    console.error('Save error:', err);
  }
}

async function saveAllPending() {
  const toSave = pendingLabels.filter(e => !e.saved);
  if (!toSave.length) return;
  const btn = document.getElementById('btn-save');
  if (btn) { btn.textContent = 'Saving…'; btn.disabled = true; }
  for (const entry of toSave) await saveEntry(entry);
  if (btn) { btn.textContent = 'Save'; btn.disabled = false; }
  updateCounts();
}

async function deleteLabel(entry) {
  if (entry.label_id) {
    await fetch(`/api/labels/${entry.label_id}`, { method: 'DELETE' });
    if (entry.saved) savedCount = Math.max(0, savedCount - 1);
  }
  drawnItems.removeLayer(entry.layer);
  const idx = pendingLabels.indexOf(entry);
  if (idx > -1) pendingLabels.splice(idx, 1);
  updateCounts();
}

function updateCounts() {
  const unsaved = pendingLabels.filter(e => !e.saved).length;
  setVal('saved-count', savedCount);
  setVal('unsaved-count', unsaved);
}

function findEntryAtPoint(latlng) {
  for (const entry of pendingLabels) {
    try { if (entry.layer.getBounds?.().contains(latlng)) return entry; } catch {}
    try {
      if (entry.layer.getLatLng) {
        const p = map.latLngToContainerPoint(entry.layer.getLatLng());
        const q = map.latLngToContainerPoint(latlng);
        if (p.distanceTo(q) <= 10) return entry;
      }
    } catch {}
  }
  return null;
}

// ── Finish ──────────────────────────────────────────────────
async function finishSession() {
  await saveAllPending();
  window.location.href = '/worker/queue';
}

function confirmLeave() {
  const unsaved = pendingLabels.filter(e => !e.saved).length;
  return unsaved === 0 || confirm(`${unsaved} unsaved label(s). Leave without saving?`);
}

// ── Keyboard Shortcuts ──────────────────────────────────────
function onKeyDown(e) {
  const tag = document.activeElement.tagName.toLowerCase();
  if (tag === 'input' || tag === 'select' || tag === 'textarea') return;

  if (e.key === '?') { e.preventDefault(); toggleHotkeyOverlay(HOTKEY_GROUPS); return; }

  const pickerOpen = document.getElementById('class-picker-overlay').style.display !== 'none';
  if (currentMode === 'wand' && wand?.active && wand.pending) return;

  const digitMatch = /^(?:Digit|Numpad)([0-9])$/.exec(e.code);
  if (digitMatch) {
    const num = parseInt(digitMatch[1], 10);
    const cls = CLASSES.find(c => c.number === num);
    if (!cls) return;
    e.preventDefault();
    if (pickerOpen) assignClass(cls.id);
    else if (num !== 0) selectClass(cls.id);
    return;
  }

  if (pickerOpen) { if (e.key === 'Escape') cancelPending(); return; }

  const k = e.key.toLowerCase();
  if (k === 'r')        setMode('rectangle');
  else if (k === 'o')   setMode('point');
  else if (k === 't')   setMode('stream');
  else if (k === 'p')   setMode('polygon');
  else if (k === 'w')   setMode('wand');
  else if (k === 'd')   deleteSelected();
  else if (k === 'b')   toggleBasemapPanel();
  else if (k === 'g')   toggleGoto();
  else if (k === 'escape') setMode('cursor');
  else if (k === 's')   saveAllPending();
  else if (k === 'enter') { e.preventDefault(); finishSession(); }
}

// Auto-save every 2 minutes
setInterval(() => {
  if (pendingLabels.some(e => !e.saved)) saveAllPending();
}, 120_000);

setInterval(() => {
  if (FREE_GRID_ENABLED) loadFreeGrid();
}, 60_000);