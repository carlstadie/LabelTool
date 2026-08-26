/* =========================================================
   label_areas.js – admin rectangle drawing for label areas
   Mirrors the rectangle-draw interaction in label_tool.js so the
   behaviour feels familiar: mousedown, drag, mouseup to commit.
   ========================================================= */

let areaMap, areaImageOverlay, areaLayerGroup;
let areaDrawActive = false;
let areaDrawStart = null;
let areaDrawMarker = null;
let areas = [];   // { id, name, geojson, layer }

document.addEventListener('DOMContentLoaded', () => {
  const meta = IMAGE_META;
  const bounds = [
    [meta.wgs84_south, meta.wgs84_west],
    [meta.wgs84_north, meta.wgs84_east],
  ];

  areaMap = L.map('area-map', { zoomControl: true });
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    opacity: 0.15, maxZoom: 22,
  }).addTo(areaMap);

  areaImageOverlay = L.imageOverlay(`/api/image/${meta.id}/preview`, bounds, {
    opacity: 1, interactive: false,
  }).addTo(areaMap);

  areaMap.fitBounds(bounds);
  areaLayerGroup = L.featureGroup().addTo(areaMap);

  (INITIAL_AREAS || []).forEach(addAreaFromServer);
  renderAreaList();
});

function addAreaFromServer(a) {
  let geom;
  try { geom = JSON.parse(a.geojson); } catch { return; }
  const layer = L.geoJSON(geom, { style: areaStyle() }).getLayers()[0];
  layer.bindTooltip(a.name || `Area ${a.id}`, { permanent: false });
  areaLayerGroup.addLayer(layer);
  areas.push({ id: a.id, name: a.name, geojson: a.geojson, layer });
}

function areaStyle() {
  return { color: '#f59e0b', weight: 2, fillOpacity: 0.12, dashArray: '5 3' };
}

function startDrawArea() {
  if (areaDrawActive) return;
  areaDrawActive = true;
  areaMap.dragging.disable();
  document.getElementById('btn-add-area').textContent = 'Drawing… drag a rectangle';

  const onMouseDown = (e) => {
    areaDrawStart = e.latlng;
    if (areaDrawMarker) areaMap.removeLayer(areaDrawMarker);
    areaDrawMarker = L.rectangle([e.latlng, e.latlng], areaStyle()).addTo(areaMap);
  };
  const onMouseMove = (e) => {
    if (!areaDrawStart) return;
    if (areaDrawMarker) areaMap.removeLayer(areaDrawMarker);
    areaDrawMarker = L.rectangle([areaDrawStart, e.latlng], areaStyle()).addTo(areaMap);
  };
  const onMouseUp = async (e) => {
    if (!areaDrawStart) return;
    areaMap.off('mousedown', onMouseDown);
    areaMap.off('mousemove', onMouseMove);
    areaMap.off('mouseup', onMouseUp);
    areaMap.dragging.enable();

    const rect = L.rectangle([areaDrawStart, e.latlng]);
    if (areaDrawMarker) { areaMap.removeLayer(areaDrawMarker); areaDrawMarker = null; }
    areaDrawStart = null;
    areaDrawActive = false;
    document.getElementById('btn-add-area').innerHTML =
      '<svg width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="1"/></svg> Add Label Area';

    const name = window.prompt('Name for this area (optional):', '') || null;
    await saveArea(rect.toGeoJSON().geometry, name);
  };

  areaMap.on('mousedown', onMouseDown);
  areaMap.on('mousemove', onMouseMove);
  areaMap.on('mouseup', onMouseUp);
}

async function saveArea(geometry, name) {
  try {
    const resp = await fetch(`/api/images/${IMAGE_META.id}/label-areas`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ geometry, name }),
    });
    if (!resp.ok) { alert('Could not save area'); return; }
    const data = await resp.json();
    addAreaFromServer({ id: data.id, name, geojson: JSON.stringify(geometry) });
    renderAreaList();
  } catch (err) {
    console.error(err);
    alert('Could not save area');
  }
}

async function deleteArea(areaId) {
  if (!confirm('Delete this label area?')) return;
  await fetch(`/api/label-areas/${areaId}`, { method: 'DELETE' });
  const idx = areas.findIndex(a => a.id === areaId);
  if (idx > -1) {
    areaLayerGroup.removeLayer(areas[idx].layer);
    areas.splice(idx, 1);
  }
  renderAreaList();
}

function focusArea(areaId) {
  const a = areas.find(x => x.id === areaId);
  if (a && a.layer.getBounds) areaMap.fitBounds(a.layer.getBounds(), { padding: [40, 40] });
}

function renderAreaList() {
  const list = document.getElementById('area-list');
  const empty = document.getElementById('area-empty');
  document.getElementById('area-count').textContent = areas.length;
  empty.style.display = areas.length ? 'none' : 'block';

  const rows = areas.map(a => `
    <div class="area-row" style="display:flex;align-items:center;gap:.5rem;padding:.5rem .6rem;border:1px solid var(--gray-200);border-radius:var(--radius);margin-bottom:.4rem;">
      <div style="width:10px;height:10px;border-radius:2px;background:#f59e0b;flex-shrink:0;"></div>
      <span style="flex:1;font-size:.83rem;">${a.name || ('Area ' + a.id)}</span>
      <button class="btn btn-ghost btn-sm" onclick="focusArea(${a.id})" title="Zoom to area">🔍</button>
      <button class="btn btn-danger btn-sm" onclick="deleteArea(${a.id})" title="Delete">✕</button>
    </div>
  `).join('');
  list.querySelectorAll('.area-row').forEach(el => el.remove());
  empty.insertAdjacentHTML('afterend', rows);
}
