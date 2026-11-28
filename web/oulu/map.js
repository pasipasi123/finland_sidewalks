/* global L */
const element = id => document.getElementById(id);
const format = new Intl.NumberFormat('fi-FI', {maximumFractionDigits: 1});
const percent = value => value === null ? '—' : `${format.format(value)} %`;
const labelPercent = new Intl.NumberFormat('fi-FI', {minimumFractionDigits: 1, maximumFractionDigits: 1});
const labelKm = new Intl.NumberFormat('fi-FI', {maximumFractionDigits: 2});
const lineZoom = 15;
const tileURL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png';

function coverageClass(value) {
  if (value === null) return 'empty';
  if (value < 1) return 'p1';
  if (value < 5) return 'p5';
  if (value < 10) return 'p10';
  if (value < 25) return 'p25';
  if (value < 50) return 'p50';
  return 'p100';
}

async function load(name) {
  const response = await fetch(name);
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${name}`);
  return response.json();
}

function enableFullscreen() {
  const page = element('map-page');
  const button = element('fullscreen');
  const expanded = () => page.classList.contains('map-expanded');
  function updateButton() {
    const active = expanded() || document.fullscreenElement === page;
    button.textContent = active ? 'Poistu koko näytöstä' : 'Koko näyttö';
  }
  document.addEventListener('fullscreenchange', updateButton);
  button.addEventListener('click', async () => {
    if (document.fullscreenElement === page) {
      await document.exitFullscreen();
      return;
    }
    if (!expanded() && document.fullscreenEnabled) {
      try {
        await page.requestFullscreen();
        return;
      } catch {
        // Embedded browsers can deny native fullscreen.
      }
    }
    page.classList.toggle('map-expanded');
    updateButton();
  });
}

function enableTrackpadZoom(map) {
  const container = map.getContainer();
  element('map-page').addEventListener('wheel', event => {
    // Chromium delivers trackpad pinches as wheel events with Ctrl set.
    if (!event.ctrlKey) return;
    event.preventDefault();
    if (event.target === container) return;

    // The table and other controls sit outside the Leaflet container.
    event.stopPropagation();
    const {left, right, top, bottom} = container.getBoundingClientRect();
    container.dispatchEvent(new WheelEvent('wheel', {
      deltaMode: event.deltaMode,
      deltaY: event.deltaY,
      clientX: Math.max(left, Math.min(event.clientX, right)),
      clientY: Math.max(top, Math.min(event.clientY, bottom)),
    }));
  }, {capture: true, passive: false});
}

function show(data, sidewalks) {
  element('explorer').hidden = false;
  const map = L.map('map', {minZoom: 8, maxZoom: 19});
  enableFullscreen();
  enableTrackpadZoom(map);
  const colorScale = element('color-scale');
  function updatePalette() {
    element('map-page').dataset.palette = colorScale.value;
  }
  colorScale.addEventListener('change', updatePalette);
  updatePalette();
  const compact = matchMedia('(max-width: 690px)');
  const list = element('district-list');
  list.open = !compact.matches;
  map.attributionControl.setPrefix('<a href="https://leafletjs.com/">Leaflet</a>');
  if (!(location.hostname === '127.0.0.1' && new URLSearchParams(location.search).has('no-tiles'))) {
    L.tileLayer(tileURL, {
      attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
      className: 'muted-tiles',
      maxZoom: 19,
    }).addTo(map);
  }
  map.createPane('sidewalks').style.zIndex = 420;
  map.getPane('sidewalks').style.pointerEvents = 'none';
  map.createPane('district-labels').style.zIndex = 440;
  map.getPane('district-labels').style.pointerEvents = 'none';

  const paths = new Map(), buttons = new Map();
  const labels = L.layerGroup().addTo(map);
  const lineLayer = L.geoJSON(sidewalks, {
    pane: 'sidewalks', interactive: false,
    style: {color: '#bf1749', weight: 3, opacity: 0.95},
  });
  let selected = null;
  let selectionPoint = null;
  const outlines = L.featureGroup();
  const sorted = [...data.districts].sort((a, b) =>
    (b.percent ?? -1) - (a.percent ?? -1) || a.name.localeCompare(b.name, 'fi'));

  function style(district) {
    const near = map.getZoom() >= lineZoom;
    const active = district === selected;
    return {
      color: active ? '#9c123b' : '#23366a', weight: active ? 3 : 1.2,
      opacity: 0.9, className: `coverage-area ${coverageClass(district.percent)}`,
      fillOpacity: near ? (active ? 0.07 : 0) : 0.74,
      dashArray: district.percent === null ? '4 4' : null,
    };
  }

  function setSelection(district, point = null) {
    const previous = selected;
    selected = district;
    selectionPoint = point;
    if (previous && previous !== selected) {
      buttons.get(previous.id).removeAttribute('aria-current');
      paths.get(previous.id).setStyle(style(previous));
    }
    if (selected) {
      buttons.get(selected.id).setAttribute('aria-current', 'true');
      paths.get(selected.id).setStyle(style(selected)).bringToFront();
    }
    refreshLabels();
  }

  for (const district of sorted) {
    const outline = L.geoJSON(district.geometry, {
      style: () => style(district),
      bubblingMouseEvents: false,
    }).addTo(outlines).on('click', event => {
      if (selected === district) setSelection(null);
      else setSelection(district, event.latlng);
    });
    paths.set(district.id, outline);
    const row = element('ranking').insertRow();
    const cell = row.insertCell();
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = district.name;
    button.addEventListener('click', () => {
      setSelection(district);
      if (compact.matches) list.open = false;
      map.fitBounds(outline.getBounds(), {maxZoom: lineZoom, ...padding()});
    });
    cell.append(button);
    row.insertCell().textContent = percent(district.percent);
    buttons.set(district.id, button);
  }
  outlines.addTo(map);
  map.on('click', () => {
    if (selected) setSelection(null);
  });
  element('explorer').addEventListener('keydown', event => {
    if (selected && event.key === 'Escape') setSelection(null);
  });

  function padding() {
    return {paddingTopLeft: [28, 28], paddingBottomRight: [!compact.matches && list.open ? 260 : 28, 28]};
  }

  const centre = data.districts.filter(district =>
    ['Pokkinen', 'Vaara', 'Vanhatulli', 'Hollihaka', 'Tuira', 'Raksila'].includes(district.name));
  function downtown() {
    const bounds = L.latLngBounds(centre.flatMap(d => [paths.get(d.id).getBounds().getSouthWest(), paths.get(d.id).getBounds().getNorthEast()]));
    map.fitBounds(bounds.pad(.4), {maxZoom: lineZoom - 1, ...padding()});
  }
  element('downtown').addEventListener('click', downtown);
  element('all').addEventListener('click', () => map.fitBounds(outlines.getBounds(), padding()));

  function refreshLabels() {
    labels.clearLayers();
    const near = map.getZoom() >= lineZoom;
    const view = map.getBounds();
    const candidates = [];
    for (const district of data.districts) {
      const active = district === selected;
      const point = view.contains(district.label) ? district.label : active && selectionPoint;
      if (!point || !view.contains(point)) continue;
      const bounds = paths.get(district.id).getBounds();
      const corner = map.latLngToContainerPoint(bounds.getNorthWest());
      const opposite = map.latLngToContainerPoint(bounds.getSouthEast());
      if (!active && Math.min(opposite.x - corner.x, opposite.y - corner.y) < 25) continue;
      const text = document.createElement('div');
      text.className = 'district-label-box';
      if (active) text.classList.add('is-selected');
      const result = district.percent === null ? '—' : `${labelPercent.format(district.percent)} %`;
      text.textContent = `${district.name} · ${result}`;
      if (near && district.percent !== null) {
        const distance = document.createElement('span');
        distance.className = 'district-label-distance';
        distance.textContent = `${labelKm.format(district.coveredM / 1000)} / ${labelKm.format(district.streetM / 1000)} km`;
        text.append(distance);
      }
      const icon = L.divIcon({className: 'district-label', html: text, iconSize: [0, 0], iconAnchor: [0, 0]});
      const marker = L.marker(point, {icon, pane: 'district-labels', interactive: false, keyboard: false});
      marker.addTo(labels);
      if (active) candidates.unshift({marker, text});
      else candidates.push({marker, text});
    }

    // Use the rendered widths and heights, including the optional second line.
    const occupied = [];
    const overlapping = [];
    for (const {marker, text} of candidates) {
      const rect = text.getBoundingClientRect();
      if (occupied.some(r => r.left < rect.right && r.right > rect.left && r.top < rect.bottom && r.bottom > rect.top)) {
        overlapping.push(marker);
      } else {
        occupied.push(rect);
      }
    }
    for (const marker of overlapping) labels.removeLayer(marker);
  }

  function refreshZoom() {
    const near = map.getZoom() >= lineZoom;
    if (near) lineLayer.addTo(map);
    else lineLayer.remove();
    for (const district of data.districts) paths.get(district.id).setStyle(style(district));
    element('map-mode').textContent = near ? 'Punaiset viivat näyttävät jalkakäytävät.' : 'Lähennä nähdäksesi jalkakäytävät.';
  }
  map.on('zoomend', refreshZoom);
  map.on('moveend', refreshLabels);
  downtown();
  refreshZoom();
  refreshLabels();
  new ResizeObserver(() => map.invalidateSize({pan: false})).observe(map.getContainer());
  element('city-percent').textContent = percent(data.percent);
  element('status').hidden = true;
}

try {
  show(...await Promise.all([load('./districts.json?v=oulu-myllytie-1'), load('./sidewalks.json?v=oulu-myllytie-1')]));
} catch (error) {
  element('explorer').hidden = true;
  element('status').textContent = 'Kartan lataus epäonnistui. Päivitä sivu ja yritä uudelleen.';
  console.error(error);
}
