/* Magic wand mode for PermafrostLabel.
 *
 * Registers as a fourth drawing mode alongside rect / poly / delete. The
 * mask it produces is provisional: it renders as a dashed polygon with
 * draggable vertices and is only written to the labels table when the
 * worker presses a class key.
 *
 * Integration (ADAPT the three callbacks):
 *
 *   const wand = new WandMode(map, {
 *     getContext: () => ({                 // what is on screen right now
 *       source: 'image',                   // or 'basemap'
 *       imageId: currentImageId,
 *       basemap: currentBasemapId,
 *       bands: currentBands,
 *       stretch: currentStretch,
 *       latLngToImagePixel: (ll) => ({col, row}),
 *     }),
 *     onCommit: (geojson, classId, meta) => saveLabel(...),
 *     onStatus: (text) => setStatusBar(text),
 *   });
 *   wand.attach();
 */

(function (global) {
  'use strict';

  const DEFAULTS = {
    endpoint: '/api/sam/predict',
    statusEndpoint: '/api/sam/status',
    pendingStyle: { color: '#4da3ff', weight: 2, dashArray: '5,4', fillOpacity: 0.18 },
    vertexRadius: 5,
    maxVertexHandles: 240,
  };

  class WandMode {
    constructor(map, opts) {
      this.map = map;
      this.o = Object.assign({}, DEFAULTS, opts);
      this.active = false;
      this.available = false;

      this.points = [];       // [{lng, lat} | {col, row}]
      this.labels = [];       // 1 include, 0 exclude
      this.pending = null;    // L.Polygon
      this.handles = [];      // L.Marker
      this.lastMeta = null;
      this.busy = false;

      this._boxStart = null;
      this._boxRect = null;

      this._onMapClick = this._onMapClick.bind(this);
      this._onMouseDown = this._onMouseDown.bind(this);
      this._onMouseMove = this._onMouseMove.bind(this);
      this._onMouseUp = this._onMouseUp.bind(this);
      this._onKeyDown = this._onKeyDown.bind(this);
    }

    async attach() {
      try {
        const res = await fetch(this.o.statusEndpoint);
        const st = await res.json();
        this.available = !!st.enabled;
        this.status = st;
      } catch (err) {
        this.available = false;
      }
      if (this.o.onAvailability) this.o.onAvailability(this.available, this.status);
      document.addEventListener('keydown', this._onKeyDown);
      return this.available;
    }

    enable() {
      if (!this.available || this.active) return;
      this.active = true;
      this.map.on('click', this._onMapClick);
      this.map.on('mousedown', this._onMouseDown);
      this.map.dragging.disable();
      this._setCursor('crosshair');
      this._status('Wand: click to segment, shift-click to subtract, drag for a box');
    }

    disable() {
      if (!this.active) return;
      this.active = false;
      this.map.off('click', this._onMapClick);
      this.map.off('mousedown', this._onMouseDown);
      this.map.dragging.enable();
      this._setCursor('');
      this.discard();
    }

    /* ---- prompting ---------------------------------------------------- */

    _onMapClick(e) {
      if (!this.active || this.busy || this._boxDragged) return;
      const include = !(e.originalEvent.shiftKey);
      this.points.push(this._promptPoint(e.latlng));
      this.labels.push(include ? 1 : 0);
      this._predict();
    }

    _onMouseDown(e) {
      if (!this.active || this.busy) return;
      this._boxStart = e.latlng;
      this._boxDragged = false;
      this.map.on('mousemove', this._onMouseMove);
      this.map.on('mouseup', this._onMouseUp);
    }

    _onMouseMove(e) {
      if (!this._boxStart) return;
      const d = this.map.latLngToContainerPoint(e.latlng)
        .distanceTo(this.map.latLngToContainerPoint(this._boxStart));
      if (d < 6) return;              // a click, not a drag
      this._boxDragged = true;
      const bounds = L.latLngBounds(this._boxStart, e.latlng);
      if (!this._boxRect) {
        this._boxRect = L.rectangle(bounds, {
          color: '#4da3ff', weight: 1, dashArray: '4,3', fillOpacity: 0.05,
        }).addTo(this.map);
      } else {
        this._boxRect.setBounds(bounds);
      }
    }

    _onMouseUp(e) {
      this.map.off('mousemove', this._onMouseMove);
      this.map.off('mouseup', this._onMouseUp);
      const start = this._boxStart;
      this._boxStart = null;
      if (this._boxRect) {
        this.map.removeLayer(this._boxRect);
        this._boxRect = null;
      }
      if (!this._boxDragged) return;
      this.box = [start, e.latlng];
      this.points = [];
      this.labels = [];
      this._predict();
      // Let the click handler see the flag, then clear it.
      setTimeout(() => { this._boxDragged = false; }, 0);
    }

    /* ---- server round trip -------------------------------------------- */

    async _predict() {
      const ctx = this.o.getContext();
      const body = {
        source: ctx.source,
        map_zoom: Math.round(this.map.getZoom()),
        points: this.points,
        labels: this.labels,
      };

      if (this.box) {
        body.box = ctx.source === 'basemap'
          ? this.box.map((ll) => ({ lng: ll.lng, lat: ll.lat }))
          : this._flattenPixelBox(this.box, ctx);
      }

      if (ctx.source === 'image') {
        body.image_id = ctx.imageId;
        body.bands = ctx.bands;
        body.stretch = ctx.stretch;
        const anchor = this._anchorPixel(ctx);
        body.col = anchor.col;
        body.row = anchor.row;
        if (ctx.level !== undefined && ctx.level !== null) body.level = ctx.level;
      } else {
        body.basemap = ctx.basemap;
        const a = this._anchorLatLng();
        body.anchor = { lng: a.lng, lat: a.lat };
      }

      this.busy = true;
      this._status('Wand: segmenting…');
      try {
        const res = await fetch(this.o.endpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data = await res.json();
        if (!res.ok) {
          this._status('Wand: ' + (data.error || res.statusText));
          this._resetPrompts();
          return;
        }
        this._render(data);
      } catch (err) {
        this._status('Wand: request failed');
        this._resetPrompts();
      } finally {
        this.busy = false;
      }
    }

    _render(data) {
      this._clearPending();
      if (!data.features || !data.features.length) {
        this._status('Wand: nothing found — try another point');
        return;
      }
      this.lastMeta = data.meta;
      this.lastScore = data.score;

      const rings = [];
      data.features.forEach((f) => {
        const g = f.geometry;
        const polys = g.type === 'MultiPolygon' ? g.coordinates : [g.coordinates];
        polys.forEach((poly) => {
          rings.push(poly.map((ring) => ring.map((c) => L.latLng(c[1], c[0]))));
        });
      });

      this.pending = L.polygon(rings, this.o.pendingStyle).addTo(this.map);
      this.pendingGeoJSON = data.features.length === 1
        ? data.features[0].geometry
        : { type: 'GeometryCollection', geometries: data.features.map((f) => f.geometry) };

      this._buildHandles();

      let msg = `Wand: score ${data.score.toFixed(2)} — press a class key to save, esc to discard`;
      if (data.clipped) msg += ' · mask hits the tile edge, consider zooming out';
      this._status(msg);
    }

    /* ---- editable vertices -------------------------------------------- */

    _buildHandles() {
      this._clearHandles();
      const latlngs = this.pending.getLatLngs();
      const total = this._countVertices(latlngs);
      if (total > this.o.maxVertexHandles) {
        // Dense masks make per-vertex handles overlap into an unusable smear.
        // Better to say so than to render 400 markers on top of each other.
        this._status(
          `Wand: ${total} vertices — too dense to edit, accept or discard`
        );
        return;
      }
      this._walkRings(latlngs, (ring, ri, path) => {
        ring.forEach((ll, vi) => {
          const m = L.marker(ll, {
            draggable: true,
            icon: L.divIcon({
              className: 'wand-vertex',
              iconSize: [this.o.vertexRadius * 2, this.o.vertexRadius * 2],
            }),
          }).addTo(this.map);
          m.on('drag', (e) => {
            ring[vi] = e.target.getLatLng();
            this.pending.setLatLngs(latlngs);
          });
          m.on('dragend', () => this._syncGeoJSON());
          m.on('contextmenu', () => {
            if (ring.length <= 4) return;   // keep a valid ring
            ring.splice(vi, 1);
            this.pending.setLatLngs(latlngs);
            this._buildHandles();
            this._syncGeoJSON();
          });
          this.handles.push(m);
        });
      });
    }

    _syncGeoJSON() {
      this.pendingGeoJSON = this.pending.toGeoJSON().geometry;
    }

    /* ---- commit / discard --------------------------------------------- */

    commit(classId) {
      if (!this.pending) return false;
      const meta = Object.assign({}, this.lastMeta, {
        source: 'sam',
        score: this.lastScore,
        n_prompts: this.points.length + (this.box ? 1 : 0),
      });
      this.o.onCommit(this.pendingGeoJSON, classId, meta);
      this._clearPending();
      this._resetPrompts();
      this._status('Wand: saved');
      return true;
    }

    discard() {
      this._clearPending();
      this._resetPrompts();
    }

    _resetPrompts() {
      this.points = [];
      this.labels = [];
      this.box = null;
    }

    _clearPending() {
      if (this.pending) {
        this.map.removeLayer(this.pending);
        this.pending = null;
      }
      this.pendingGeoJSON = null;
      this._clearHandles();
    }

    _clearHandles() {
      this.handles.forEach((m) => this.map.removeLayer(m));
      this.handles = [];
    }

    /* ---- keyboard ------------------------------------------------------ */

    _onKeyDown(ev) {
      if (!this.active) return;
      if (ev.target && /input|textarea|select/i.test(ev.target.tagName)) return;

      if (ev.key === 'Escape') {
        this.discard();
        this._status('Wand: discarded');
        ev.preventDefault();
        return;
      }
      if (this.pending && /^[0-9]$/.test(ev.key)) {
        const classId = this.o.classForKey ? this.o.classForKey(ev.key) : null;
        if (classId !== null && classId !== undefined) {
          this.commit(classId);
          ev.preventDefault();
        }
      }
    }

    /* ---- helpers ------------------------------------------------------- */

    _promptPoint(latlng) {
      const ctx = this.o.getContext();
      if (ctx.source === 'basemap') return { lng: latlng.lng, lat: latlng.lat };
      const px = ctx.latLngToImagePixel(latlng);
      return [px.col, px.row];
    }

    _anchorPixel(ctx) {
      // Anchor the supertile on the first prompt, so adding a second point
      // never silently shifts the window (and invalidates the embedding).
      if (this.points.length) {
        const p = this.points[0];
        return { col: Math.round(p[0]), row: Math.round(p[1]) };
      }
      const c = ctx.latLngToImagePixel(this.map.getCenter());
      return { col: Math.round(c.col), row: Math.round(c.row) };
    }

    _anchorLatLng() {
      if (this.points.length) return this.points[0];
      if (this.box) return this.box[0];
      return this.map.getCenter();
    }

    _flattenPixelBox(box, ctx) {
      const a = ctx.latLngToImagePixel(box[0]);
      const b = ctx.latLngToImagePixel(box[1]);
      return [a.col, a.row, b.col, b.row];
    }

    _walkRings(latlngs, fn, path) {
      path = path || [];
      if (!latlngs.length) return;
      if (latlngs[0] instanceof L.LatLng) {
        fn(latlngs, path.length, path);
        return;
      }
      latlngs.forEach((sub, i) => this._walkRings(sub, fn, path.concat(i)));
    }

    _countVertices(latlngs) {
      let n = 0;
      this._walkRings(latlngs, (ring) => { n += ring.length; });
      return n;
    }

    _setCursor(c) {
      this.map.getContainer().style.cursor = c;
    }

    _status(text) {
      if (this.o.onStatus) this.o.onStatus(text);
    }
  }

  global.WandMode = WandMode;
})(window);
