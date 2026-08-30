/* Verification modal: activity track on a map, elevation profile underneath,
   the two synchronised. Hovering either one moves the cursor on the other, so
   a borderline detection can be judged on evidence rather than on a number. */
(function () {
  "use strict";

  const dialog = document.getElementById("verify");
  if (!dialog) return;

  const els = {
    title: document.getElementById("verify-title"),
    map: document.getElementById("verify-map"),
    svg: document.getElementById("verify-profile"),
    readout: document.getElementById("verify-readout"),
    list: document.getElementById("verify-list"),
    scope: document.getElementById("verify-scope"),
  };

  const PROFILE = { w: 1000, h: 200, padL: 46, padR: 12, padT: 12, padB: 22 };

  let state = null;   // {data, map, focusId, range:[i0,i1], cursorMarker}

  // -- geometry helpers -----------------------------------------------------
  function bounds(lons, lats, i0, i1) {
    let w = 180, s = 90, e = -180, n = -90;
    for (let i = i0; i <= i1; i++) {
      if (lons[i] < w) w = lons[i];
      if (lons[i] > e) e = lons[i];
      if (lats[i] < s) s = lats[i];
      if (lats[i] > n) n = lats[i];
    }
    return [[w, s], [e, n]];
  }

  /* Index window covering `metres` of travel either side of the focus point. */
  function windowAround(dist, index, metres) {
    let i0 = index, i1 = index;
    while (i0 > 0 && dist[index] - dist[i0] < metres) i0--;
    while (i1 < dist.length - 1 && dist[i1] - dist[index] < metres) i1++;
    return [i0, i1];
  }

  // -- elevation profile ----------------------------------------------------
  function drawProfile() {
    const { data, range, focusId } = state;
    const { dist, ele } = data.points;
    const [i0, i1] = range;
    const focus = data.detections.find((d) => d.id === focusId);

    let lo = Infinity, hi = -Infinity;
    for (let i = i0; i <= i1; i++) {
      if (ele[i] < lo) lo = ele[i];
      if (ele[i] > hi) hi = ele[i];
    }
    // Always keep the summit's own altitude in frame: the whole question is
    // how far below it the track topped out.
    if (focus) { lo = Math.min(lo, focus.ele); hi = Math.max(hi, focus.ele); }
    const pad = Math.max(8, (hi - lo) * 0.12);
    lo -= pad; hi += pad;

    const x0 = dist[i0], x1 = Math.max(dist[i1], dist[i0] + 1);
    const X = (i) => PROFILE.padL + ((dist[i] - x0) / (x1 - x0)) * (PROFILE.w - PROFILE.padL - PROFILE.padR);
    const Y = (v) => PROFILE.padT + (1 - (v - lo) / (hi - lo)) * (PROFILE.h - PROFILE.padT - PROFILE.padB);
    state.X = X; state.Y = Y; state.scale = { lo, hi, x0, x1 };

    // One point per horizontal pixel is plenty; long activities stay smooth.
    const step = Math.max(1, Math.floor((i1 - i0) / 900));
    let d = "";
    for (let i = i0; i <= i1; i += step) d += (d ? "L" : "M") + X(i).toFixed(1) + " " + Y(ele[i]).toFixed(1);
    d += "L" + X(i1).toFixed(1) + " " + Y(ele[i1]).toFixed(1);

    const area = d + `L${X(i1).toFixed(1)} ${PROFILE.h - PROFILE.padB}L${X(i0).toFixed(1)} ${PROFILE.h - PROFILE.padB}Z`;

    const ticks = [lo + pad, (lo + hi) / 2, hi - pad].map(
      (v) => `<g><line x1="${PROFILE.padL}" y1="${Y(v).toFixed(1)}" x2="${PROFILE.w - PROFILE.padR}" y2="${Y(v).toFixed(1)}" class="grid"/>` +
             `<text x="4" y="${(Y(v) + 4).toFixed(1)}" class="axis">${Math.round(v)}</text></g>`
    ).join("");

    let marks = "";
    for (const det of data.detections) {
      if (det.index < i0 || det.index > i1) continue;
      const x = X(det.index).toFixed(1);
      const cls = det.id === focusId ? "poi focus" : "poi";
      marks += `<line x1="${x}" y1="${PROFILE.padT}" x2="${x}" y2="${PROFILE.h - PROFILE.padB}" class="${cls}"/>`;
      // The POI's official altitude, so the gap is visible at a glance.
      const y = Y(det.ele).toFixed(1);
      marks += `<line x1="${(x - 40)}" y1="${y}" x2="${(+x + 40)}" y2="${y}" class="${cls} target"/>`;
    }

    els.svg.innerHTML =
      `<defs><linearGradient id="fill" x1="0" x2="0" y1="0" y2="1">
         <stop offset="0%" stop-color="var(--accent)" stop-opacity=".28"/>
         <stop offset="100%" stop-color="var(--accent)" stop-opacity="0"/>
       </linearGradient></defs>` +
      ticks +
      `<path d="${area}" fill="url(#fill)"/>` +
      `<path d="${d}" class="track"/>` +
      marks +
      `<line id="verify-crosshair" class="crosshair" y1="${PROFILE.padT}" y2="${PROFILE.h - PROFILE.padB}" style="display:none"/>` +
      `<circle id="verify-dot" class="dot" r="4" style="display:none"/>`;
  }

  // -- cursor synchronisation ----------------------------------------------
  function moveCursor(index) {
    const { data, X, Y } = state;
    const { lon, lat, ele, dist } = data.points;
    const cross = document.getElementById("verify-crosshair");
    const dot = document.getElementById("verify-dot");
    if (cross) {
      cross.setAttribute("x1", X(index)); cross.setAttribute("x2", X(index));
      cross.style.display = "";
    }
    if (dot) {
      dot.setAttribute("cx", X(index)); dot.setAttribute("cy", Y(ele[index]));
      dot.style.display = "";
    }
    els.readout.textContent = `${Math.round(ele[index])} m · km ${(dist[index] / 1000).toFixed(2)}`;
    if (state.cursorMarker) state.cursorMarker.setLngLat([lon[index], lat[index]]);
  }

  function indexFromX(px) {
    const { data, range, scale } = state;
    const { dist } = data.points;
    const ratio = (px - PROFILE.padL) / (PROFILE.w - PROFILE.padL - PROFILE.padR);
    const target = scale.x0 + ratio * (scale.x1 - scale.x0);
    let [i0, i1] = range;
    while (i1 - i0 > 1) {                 // binary search on cumulative distance
      const mid = (i0 + i1) >> 1;
      if (dist[mid] < target) i0 = mid; else i1 = mid;
    }
    return i0;
  }

  els.svg.addEventListener("mousemove", (e) => {
    if (!state) return;
    const rect = els.svg.getBoundingClientRect();
    moveCursor(indexFromX(((e.clientX - rect.left) / rect.width) * PROFILE.w));
  });

  // -- map ------------------------------------------------------------------
  function buildMap() {
    const { data, range } = state;
    const { lon, lat } = data.points;
    const coords = [];
    for (let i = 0; i < lon.length; i++) coords.push([lon[i], lat[i]]);

    const map = new maplibregl.Map({
      container: els.map,
      style: {
        version: 8,
        sources: { osm: { type: "raster", tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"], tileSize: 256, attribution: "© OpenStreetMap" } },
        layers: [{ id: "osm", type: "raster", source: "osm" }],
      },
      bounds: bounds(lon, lat, range[0], range[1]),
      fitBoundsOptions: { padding: 40, maxZoom: 17 },
    });
    state.map = map;

    map.on("load", () => {
      map.addSource("trk", { type: "geojson", data: { type: "Feature", geometry: { type: "LineString", coordinates: coords } } });
      map.addLayer({ id: "trk-halo", type: "line", source: "trk", paint: { "line-color": "#fff", "line-width": 6, "line-opacity": 0.8 } });
      map.addLayer({ id: "trk", type: "line", source: "trk", paint: { "line-color": "#d0432c", "line-width": 2.5 } });

      for (const det of data.detections) {
        const el = document.createElement("div");
        el.className = "poi-marker" + (det.id === state.focusId ? " focus" : "");
        el.title = `${det.name} — ${Math.round(det.ele)} m`;
        new maplibregl.Marker({ element: el }).setLngLat([det.lon, det.lat])
          .setPopup(new maplibregl.Popup({ offset: 12 }).setHTML(
            `<strong>${det.name}</strong><br>${Math.round(det.ele)} m`))
          .addTo(map);
      }

      const cursor = document.createElement("div");
      cursor.className = "cursor-marker";
      state.cursorMarker = new maplibregl.Marker({ element: cursor })
        .setLngLat([lon[range[0]], lat[range[0]]]).addTo(map);

      // Hovering the map drives the profile, same as the reverse.
      map.on("mousemove", (e) => {
        const p = e.lngLat;
        const k = Math.cos((p.lat * Math.PI) / 180);
        let best = -1, bestD = Infinity;
        for (let i = range[0]; i <= range[1]; i++) {
          const dx = (lon[i] - p.lng) * k, dy = lat[i] - p.lat;
          const d = dx * dx + dy * dy;
          if (d < bestD) { bestD = d; best = i; }
        }
        if (best >= 0) moveCursor(best);
      });
    });
  }

  // -- detection cards ------------------------------------------------------
  function renderList() {
    const { data } = state;
    els.list.innerHTML = data.detections.map((d) => {
      const kind = d.kind === "peak" ? "sommet" : "col";
      const alt = d.alt_delta_m === null ? "—" : (d.alt_delta_m > 0 ? "+" : "") + Math.round(d.alt_delta_m) + " m";
      const status = d.verdict === "accepted" ? "validé à la main"
        : d.verdict === "rejected" ? "écarté à la main"
        : d.confidence === "confirmed" ? "retenu" : "à arbitrer";
      const t = data.thresholds;
      const limit = d.kind === "peak"
        ? `seuils : ≤ ${t.peak_radius_m} m · ≥ −${t.peak_alt_tolerance_m} m · ≥ ${t.peak_min_dwell_s} s`
        : `seuils : ≤ ${t.pass_radius_m} m · ±${t.pass_alt_tolerance_m} m`;
      return `<article class="verify-card ${d.id === state.focusId ? "focus" : ""}" data-id="${d.id}">
        <header><strong>${d.name}</strong> <span class="muted">${kind} · ${Math.round(d.ele)} m</span>
          <span class="pill">${status}</span></header>
        <p class="muted small">distance ${d.min_distance_m} m · écart d'altitude ${alt} · ${d.dwell_s} s sur place<br>${limit}</p>
        <div class="verify-actions">
          <button data-verdict="accepted" ${d.verdict === "accepted" ? "disabled" : ""}>Valider</button>
          <button data-verdict="rejected" ${d.verdict === "rejected" ? "disabled" : ""}>Écarter</button>
          <button data-verdict="auto" class="link">rendre à la détection</button>
        </div></article>`;
    }).join("");
  }

  els.list.addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-verdict]");
    if (!btn) return;
    const card = btn.closest(".verify-card");
    const id = card.dataset.id;
    btn.disabled = true;

    const body = new FormData();
    body.append("verdict", btn.dataset.verdict);
    const resp = await fetch(`/api/ascents/${id}/verdict`, { method: "POST", body });
    if (!resp.ok) { btn.disabled = false; return; }

    const det = state.data.detections.find((d) => String(d.id) === id);
    det.verdict = btn.dataset.verdict;
    renderList();
    // The row on the page behind reflects the decision without a reload.
    const row = document.querySelector(`[data-review-row="${id}"]`);
    if (row) row.classList.add("settled");
  });

  els.list.addEventListener("mouseover", (e) => {
    const card = e.target.closest(".verify-card");
    if (!card || !state) return;
    const det = state.data.detections.find((d) => String(d.id) === card.dataset.id);
    if (det) moveCursor(det.index);
  });

  // -- scope toggle ---------------------------------------------------------
  els.scope.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-scope]");
    if (!btn || !state) return;
    els.scope.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b === btn));
    const { dist } = state.data.points;
    const focus = state.data.detections.find((d) => d.id === state.focusId) || state.data.detections[0];
    state.range = btn.dataset.scope === "all" || !focus
      ? [0, dist.length - 1]
      : windowAround(dist, focus.index, Number(btn.dataset.scope));
    drawProfile();
    const { lon, lat } = state.data.points;
    state.map.fitBounds(bounds(lon, lat, state.range[0], state.range[1]), { padding: 40, maxZoom: 17 });
  });

  // -- entry point ----------------------------------------------------------
  async function open(activityId, focusId) {
    const resp = await fetch(`/api/activities/${activityId}/track`);
    if (!resp.ok) {
      alert("Trace GPS indisponible pour cette activité.");
      return;
    }
    const data = await resp.json();
    const focus = data.detections.find((d) => d.id === focusId) || data.detections[0];
    const range = focus ? windowAround(data.points.dist, focus.index, 500) : [0, data.points.dist.length - 1];

    state = { data, focusId: focus ? focus.id : null, range, map: null, cursorMarker: null };
    els.title.textContent = data.activity.name || "Activité";
    els.scope.querySelectorAll("button").forEach((b) => b.classList.toggle("on", b.dataset.scope === "500"));

    dialog.showModal();
    drawProfile();
    renderList();
    if (state.map) state.map.remove();
    els.map.innerHTML = "";
    buildMap();
    if (!data.has_altitude) els.readout.textContent = "aucune donnée d'altitude sur cette activité";
  }

  dialog.addEventListener("close", () => {
    if (state && state.map) { state.map.remove(); state.map = null; }
  });

  document.addEventListener("click", (e) => {
    const trigger = e.target.closest("[data-verify]");
    if (trigger) {
      e.preventDefault();
      open(Number(trigger.dataset.verify), Number(trigger.dataset.ascent || 0));
    }
    if (e.target.closest("[data-verify-close]")) dialog.close();
  });
})();
