/* Full mission downloads only. Profile edits stay in the dialog until explicitly saved. */
(function () {
  'use strict';
  const form = document.querySelector('form[data-profiles]');
  if (!form) return;
  const $ = (selector, root = document) => root.querySelector(selector);
  const all = (selector, root = document) => Array.from(root.querySelectorAll(selector));
  const labels = JSON.parse($('#fh-messages').dataset.labels);
  const count = (key, n) => labels[key].replace('{n}', n);
  const dialog = $('[data-review-dialog]');
  const accept = $('[data-accept]');
  const submit = $('button[value="mission"]', form);
  const installText = submit.textContent;
  const use = form.elements.use_profiles;
  const nameInput = form.elements.download_name;
  const launch = form.elements.launch;
  const keep = form.elements.keep_warehouses;
  const sourceMission = form.elements.warehouse_source;
  const preset = $('[data-preset]');
  const original = JSON.parse(form.dataset.options);
  const rows = all('.fh-option', form);
  const selected = new Set();
  let catalog, library, acceptAction, busy = false, editing, importValue, generation = 0;

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  }
  function line(container, left, right) {
    const node = el('div');
    node.append(el('span', left, 'mono'), el('span', right, 'cfg-sub'));
    container.append(node);
  }
  function error(text, inside = dialog.open) {
    const output = $(inside ? '[data-dialog-error]' : '[data-review-error]');
    output.textContent = text;
    output.hidden = !text;
    if (text) output.scrollIntoView({block: 'nearest'});
  }
  async function request(task, data = {}) {
    const body = new FormData();
    for (const key of [form.dataset.csrf, form.dataset.server]) body.set(key, form.elements[key].value);
    body.set('task', task);
    for (const [key, value] of Object.entries(data)) body.set(key, value);
    const response = await fetch(form.dataset.profiles, {method: 'POST', body});
    if (!response.headers.get('content-type')?.includes('application/json')) throw Error(labels.access);
    const result = await response.json();
    if (!response.ok) throw Error(result.error || labels.access);
    return result;
  }
  function openPanel(panel, title, action, callback) {
    generation++;
    all('[data-panel]', dialog).forEach(node => { node.hidden = node.dataset.panel !== panel; });
    $('[data-title]').textContent = title;
    $('[data-delete]').hidden = true;
    accept.textContent = action;
    accept.disabled = false;
    acceptAction = callback;
    error('', true);
    if (!dialog.open) dialog.showModal();
    $('.fh-dialog-body').scrollTop = 0;
    const field = $('[data-panel]:not([hidden]) input:not([type=hidden]), [data-panel]:not([hidden]) select', dialog);
    (field || accept).focus();
  }
  all('[data-close]', dialog).forEach(btn => btn.onclick = () => { if (!busy) dialog.close(); });
  dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
  dialog.addEventListener('close', () => { generation++; $('[data-miz]').value = ''; });
  $('form', dialog).onsubmit = async event => {
    event.preventDefault();
    if (busy || accept.disabled) return;
    busy = true;
    accept.disabled = true;
    const before = generation, caption = accept.textContent;
    accept.textContent = labels.saving;
    error('');
    try { await acceptAction(); }
    catch (e) { error(e.message); }
    finally {
      busy = false;
      if (before === generation) { accept.disabled = false; accept.textContent = caption; }
    }
  };

  // The original controls submit only differences from this package. A preset stores a full snapshot.
  const roleFields = all('[data-f10] [data-original]', form);
  const defaults = {optionsView:'optview_all', spottingDot:'3', easyCommunication:'true', RBDAI:'true',
    deck_crew:'true', speakers_enabled:'true', permitCrash:'true', externalViews:'true',
    easyFlight:'true', padlock:'true', userMarks:'true'};
  function setValue(row, value) {
    const control = $('[data-value]', row);
    const enforce = $('[data-enforce]', row);
    enforce.checked = value !== 'player';
    const fallback = defaults[row.dataset.key] || (control.options ? control.options[0].value :
      control.type === 'number' ? '0' : 'false');
    control.value = enforce.checked ? value : fallback;
    if (control.type === 'button') control.setAttribute('aria-checked', control.value);
  }
  function snapshot() {
    const values = {};
    for (const row of rows) {
      values[row.dataset.key] = $('[data-enforce]', row).checked ? $('[data-value]', row).value : 'player';
    }
    if (values.optionsView === 'optview_extended') {
      for (const field of roleFields) values[field.name.slice(4)] = field.value;
    }
    return values;
  }
  function refreshOptions(manual) {
    if (!rows.length) return;
    const values = snapshot();
    const rolesChanged = roleFields.some(field => field.value !== field.dataset.original);
    for (const row of rows) {
      const key = row.dataset.key;
      const enforced = values[key] !== 'player';
      const changed = values[key] !== original[key] ||
        (key === 'optionsView' && rolesChanged && values[key] === 'optview_extended');
      const hidden = $('input[type=hidden]', row);
      hidden.value = changed ? values[key] : '';
      hidden.dataset.default = original[key];
      const input = $('[data-value]', row);
      input.hidden = input.disabled = !enforced;
      $('[data-player]', row).hidden = enforced;
      $('[data-revert]', row).hidden = !changed;
      if (key === 'birds') {
        $('[data-birds]', row).hidden = !enforced;
        $('[data-birds]', row).value = input.value;
      }
    }
    form.dispatchEvent(new Event('fh-refresh'));
    for (const card of all('.fh-settings .card')) {
      $('[data-group-count]', card).textContent = count('enforced', all('[data-enforce]:checked', card).length)
        + ' / ' + all('[data-enforce]', card).length;
    }
    const enforced = all('[data-enforce]:checked', form).length;
    $('[data-enforced]').textContent = count('enforced', enforced) + ' · ' + (rows.length - enforced) + ' ' + labels.player;
    if (manual) preset.value = $('[data-changed]', form) ? 'custom' : '';
    $('[data-remove-options]').hidden = !library?.options.some(p => p.name === preset.value && !p.system);
  }
  function loadOptions(values, name) {
    for (const row of rows) setValue(row, values[row.dataset.key]);
    for (const field of roleFields) field.value = values[field.name.slice(4)] ?? field.dataset.original;
    preset.value = name;
    refreshOptions(false);
  }
  function optionSummary(node, values, diffOnly = false) {
    node.replaceChildren();
    for (const row of rows) {
      const value = values[row.dataset.key], input = $('[data-value]', row);
      if (diffOnly && !row.hasAttribute('data-changed')) continue;
      let text = value;
      if (value === 'player') text = labels.player;
      else if (input.options) text = Array.from(input.options).find(o => o.value === value)?.text || value;
      else if (input.type === 'button') text = input.children[value === 'true' ? 1 : 0].textContent;
      line(node, $('b', row).textContent, text);
    }
  }
  if (preset) {
    for (const row of rows) {
      const key = row.dataset.key, control = $('[data-value]', row);
      setValue(row, $('input[type=hidden]', row).value || original[key]);
      $('[data-enforce]', row).onchange = () => refreshOptions(true);
      $('[data-revert]', row).onclick = () => {
        setValue(row, original[key]);
        if (key === 'optionsView') roleFields.forEach(input => { input.value = input.dataset.original; });
        refreshOptions(true);
      };
      if (control.type === 'button') control.onclick = () => {
        setValue(row, String(control.value !== 'true'));
        refreshOptions(true);
      };
      control.oninput = () => refreshOptions(true);
      if (key === 'birds') $('[data-birds]', row).oninput = event => {
        control.value = event.target.value;
        refreshOptions(true);
      };
    }
    $('[data-f10]', form)?.addEventListener('change', () => refreshOptions(true));
    $('[data-reset-options]').addEventListener('click', () => loadOptions(original, ''));
    preset.onchange = () => loadOptions(library?.options.find(p => p.name === preset.value)?.value || original, preset.value);
    $('[data-save-options]').onclick = () => {
      if (!form.reportValidity()) return;
      const values = snapshot();
      $('[data-preset-name]').value = '';
      optionSummary($('[data-preset-preview]'), values);
      openPanel('preset', labels.presetTitle, labels.save, async () => {
        const name = $('[data-preset-name]').value.trim();
        await store('options', name, values);
        loadOptions(values, name);
      });
    };
    $('[data-remove-options]').onclick = () => remove('options', library.options.find(p => p.name === preset.value));
    refreshOptions(true);
  }

  const clock = t => [Math.floor(t / 3600), Math.floor(t / 60) % 60, t % 60].map(v => String(v).padStart(2, '0')).join(':');
  function sky(w) {
    if (!w) return labels.packageWeather;
    const clouds = w.clouds;
    return clouds.preset ? catalog.clouds[clouds.preset]?.label || clouds.preset :
      clouds.density ? labels.custom : labels.clear;
  }
  function description(value) {
    const fogMode = value.weather?.fog2?.mode;
    return [value.time == null ? labels.packageTime : clock(value.time).slice(0, value.time % 60 ? 8 : 5),
      value.date, sky(value.weather), fogMode && labels.fog + ' · ' + $('option[value="' + fogMode + '"]', $('[data-fog]')).text]
      .filter(Boolean).join(' · ');
  }
  function icon(item) {
    const paths = {sun:'M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0',
      moon:'M21 14a9 9 0 1 1-11-11 9 9 0 0 0 11 11Z', cloud:'M7 17a5 5 0 1 1 0-10 6 6 0 0 1 11 2 4 4 0 1 1 0 8z'};
    const type = item.tag.endsWith('_Night') ? 'moon' : item.tag.startsWith('CLR') ? 'sun' : 'cloud';
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(svg.namespaceURI, 'path');
    path.setAttribute('d', paths[type]);
    path.setAttribute('fill', 'none');
    path.setAttribute('stroke', 'currentColor');
    path.setAttribute('stroke-width', '1.6');
    svg.append(path);
    return svg;
  }
  function showLibrary(data) {
    library = data;
    if (preset) {
      const current = preset.value;
      preset.length = 2;
      for (const item of data.options) preset.add(new Option(item.name, item.name));
      preset.value = current;
      if (preset.selectedIndex < 0) preset.value = 'custom';
      refreshOptions(false);
    }
    const list = $('[data-profiles-list]');
    list.replaceChildren();
    for (const item of library.weather) {
      const card = el('div', undefined, 'fh-profile');
      const label = el('label'), box = el('input'), text = el('span');
      box.type = 'checkbox';
      box.checked = selected.has(item.name);
      box.dataset.unavailable = item.error || '';
      box.onchange = () => {
        if (box.checked) selected.add(item.name);
        else selected.delete(item.name);
        refreshFiles();
      };
      text.append(el('strong', item.name), el('small', item.error || description(item.value), 'cfg-sub'));
      label.append(box, icon(item), text);
      const edit = el('button', item.system ? labels.copy : labels.edit, 'fh-link');
      edit.type = 'button';
      edit.setAttribute('aria-label', edit.textContent + ' ' + item.name);
      edit.onclick = () => editProfile(item.value, item.system ? null : item);
      card.append(label, edit);
      list.append(card);
    }
    use.disabled = false;
    refreshFiles();
  }
  async function store(kind, name, value, old, remove = false) {
    if (!name) throw Error(labels.name);
    const data = await request(remove ? 'remove' : 'save', {kind, name, value:JSON.stringify(value),
      original:old?.name || '', revision:old?.revision || ''});
    if (kind === 'weather') {
      const wasSelected = old && selected.delete(old.name);
      if (!remove && (wasSelected || (!old && selected.size < 5))) selected.add(name);
    }
    showLibrary(data.library);
    dialog.close();
  }
  function remove(kind, item) {
    $('[data-confirm-list]').replaceChildren();
    $('[data-confirm-tasks]').textContent = labels.deleteItem.replace('{name}', item.name);
    $('[data-interrupt]').hidden = true;
    openPanel('confirm', labels.remove, labels.remove, () => store(kind, item.name, null, item, true));
  }
  function files() {
    let name = nameInput.value.trim().replace(/\.miz\.orig$/i, '.miz');
    if (!/\.miz$/i.test(name)) name += '.miz';
    if (!use.checked) return [{filename:name}];
    const counts = new Map();
    return library.weather.filter(p => selected.has(p.name)).map(p => {
      const n = (counts.get(p.tag) || 0) + 1;
      counts.set(p.tag, n);
      return {name:p.name, revision:p.revision, filename:name.slice(0, -4) + '_' + p.tag + (n > 1 ? ' (' + n + ')' : '') + '.miz'};
    });
  }
  function refreshFiles() {
    const outputs = files(), n = outputs.length, enabled = use.checked;
    $('[data-variants]').hidden = !enabled;
    $('[data-package-weather]').hidden = enabled;
    $('[data-selected]').textContent = enabled ? count('selected', n) : labels.packageWeather;
    $('[data-profile-count]').hidden = !enabled;
    $('[data-profile-count]').textContent = n;
    const fileCount = n === 1 ? labels.oneFile : count('files', n);
    $('[data-file-count]').textContent = fileCount;
    $('[data-weather-quick]').textContent = enabled ? outputs.map(o => o.name).join(' · ') || labels.select : labels.packageWeather;
    all('[data-profiles-list] input').forEach(box => { box.disabled = !!box.dataset.unavailable || (!box.checked && n >= 5); });
    const list = $('[data-files]');
    list.replaceChildren();
    if (!n) list.textContent = labels.select;
    const previous = launch.selectedOptions[0]?.text;
    launch.replaceChildren();
    for (const item of outputs) {
      line(list, item.filename, item.name || labels.packageWeather);
      const option = new Option(item.name || item.filename, item.filename);
      launch.add(option);
      if (option.text === previous) option.selected = true;
    }
    const rotation = form.elements.add_rotation?.checked;
    const load = rotation && (form.elements.load.checked || form.elements.autostart.checked);
    $('[data-launch]').hidden = !(enabled && load && n > 1);
    $('[data-weather-rotation]').textContent = (rotation ? labels.rotationAll : labels.noRotation)
      + (load && n ? ' · ' + labels.loadTarget + ' · ' + launch.value : '');
    form.elements.profiles.value = enabled ? JSON.stringify(outputs) : '';
    $('[data-mission-filename]').textContent = enabled ? fileCount : outputs[0].filename;
    submit.disabled = !n || !nameInput.validity.valid || (keep.checked && !sourceMission.value);
    submit.textContent = n > 1 ? count('installMany', n) : installText;
  }
  use.onchange = () => nameInput.dispatchEvent(new Event('input'));
  nameInput.addEventListener('input', refreshFiles);
  for (const field of [launch, ...all('.fh-rotation input', form)]) field.addEventListener('change', refreshFiles);
  let checking = false;
  async function showWarehouses() {
    const status = $('[data-warehouse-status]');
    $('#fh-warehouse').hidden = !keep.checked;
    sourceMission.disabled = !keep.checked;
    sourceMission.required = keep.checked;
    refreshFiles();
    form.dispatchEvent(new Event('fh-refresh'));
    if (!keep.checked || checking || sourceMission.options.length > 1) return;
    checking = true;
    status.textContent = sourceMission.dataset.loading;
    try {
      const {sources} = await request('warehouses', {
        review_revision:form.elements.review_revision.value, mission_asset:form.elements.mission_asset.value
      });
      for (const item of sources) sourceMission.add(new Option(item.name, item.value));
      if (sourceMission.dataset.previousSource) sourceMission.value = sourceMission.dataset.previousSource;
      if (!sourceMission.value) sourceMission.selectedIndex = 0;
      status.textContent = sources.length ? '' : sourceMission.dataset.empty;
    } catch (e) {
      status.textContent = e.message;
    } finally {
      checking = false;
      refreshFiles();
      form.dispatchEvent(new Event('fh-refresh'));
    }
  }
  keep.onchange = showWarehouses;
  sourceMission.onchange = refreshFiles;
  showWarehouses();
  // Profile editor
  const knot = 1852 / 3600;
  const up = 45 ** .2 * (1 - Math.exp(-(1.5 ** 4)));
  const down = (11 / 500) ** ((1.379e-6 * 11 ** 2 - 3.592e-10 * 11 ** 3 - .001844 * 11 + .9957) * .2);
  const even = x => x % 1 === .5 ? Math.round(x / 2) * 2 : Math.round(x);
  const rounded = x => Math.round(x * 1000) / 1000;
  const field = key => $('[data-field="' + key + '"]', dialog);
  const wind = key => $('[data-wind="' + key + '"]');
  const useWeather = $('[data-use-weather]'), useDate = $('[data-use-date]'), useTime = $('[data-use-time]');
  const start = $('[data-time]'), date = $('[data-date]'), cloud = $('[data-cloud]'), fog = $('[data-fog]');
  const dust = $('[data-dust]'), halo = $('[data-halo]'), crystal = $('[data-crystal]'), offset = $('[data-offset]');
  const pressure = $('[data-pressure]'), height = $('[data-height]'), convention = $('[data-convention]');
  const precip = $('[data-precip]');
  let weather, frames, point;

  function part(key) {
    all('[data-section]', dialog).forEach(panel => { panel.hidden = panel.dataset.section !== key; });
    all('[data-part]', dialog).forEach(button => button.setAttribute('aria-pressed', String(button.dataset.part === key)));
  }
  for (const button of all('[data-part]', dialog)) button.onclick = () => part(button.dataset.part);
  function activeFields() {
    start.disabled = !useTime.checked;
    date.disabled = !useDate.checked;
    $('[data-sky]').hidden = !useWeather.checked;
    for (const button of all('[data-part]', dialog)) {
      button.disabled = !useWeather.checked && button.dataset.part !== 'clouds';
    }
    if (!useWeather.checked) part('clouds');
    updateClock();
  }
  for (const box of [useWeather, useDate, useTime]) box.onchange = activeFields;
  function showSpeed(key, speed) {
    const input = $('[data-speed]', wind(key));
    input.value = Math.min(+input.max, Math.round(speed / knot));
  }
  function showDirections(skip) {
    for (const row of all('[data-wind]')) {
      const key = row.dataset.wind;
      const dir = weather.wind[key === 'linked' ? 'atGround' : key].dir;
      if (row !== skip) $('[data-dir]', row).value = rounded((dir + +convention.value) % 360) % 360;
      const arrow = $('[data-dial] span', row);
      if (arrow) arrow.style.transform = 'rotate(' + dir + 'deg)';
    }
  }
  convention.onchange = () => showDirections();
  for (const row of all('[data-wind]')) {
    const key = row.dataset.wind, input = $('[data-speed]', row);
    input.oninput = () => {
      if (!input.validity.valid) return;
      const speed = Math.min(key === 'linked' ? 106 : 50, input.valueAsNumber * knot);
      if (key === 'linked') {
        weather.wind.atGround.speed = even(speed * down);
        showSpeed('atGround', weather.wind.atGround.speed);
      } else {
        weather.wind[key].speed = speed;
        if (key === 'atGround') showSpeed('linked', even(speed * up));
      }
    };
    if (key === 'linked') continue;
    const dir = $('[data-dir]', row), dial = $('[data-dial]', row);
    dir.oninput = () => {
      if (!dir.validity.valid) return;
      weather.wind[key].dir = (dir.valueAsNumber + +convention.value) % 360;
      showDirections(row);
    };
    function pointDial(event) {
      const r = dial.getBoundingClientRect();
      const dx = event.clientX - r.left - r.width / 2, dy = event.clientY - r.top - r.height / 2;
      if (Math.hypot(dx, dy) < 3) return;
      weather.wind[key].dir = (Math.round(Math.atan2(dx, -dy) * 180 / Math.PI) + 360) % 360;
      showDirections();
    }
    dial.onpointerdown = event => { dial.setPointerCapture(event.pointerId); pointDial(event); };
    dial.onpointermove = event => { if (dial.hasPointerCapture(event.pointerId)) pointDial(event); };
    dial.onkeydown = event => {
      if (!['ArrowLeft','ArrowRight','ArrowUp','ArrowDown'].includes(event.key)) return;
      event.preventDefault();
      const delta = event.key === 'ArrowLeft' || event.key === 'ArrowDown' ? -1 : 1;
      weather.wind[key].dir = (weather.wind[key].dir + 360 + delta) % 360;
      showDirections();
    };
  }

  // Keep the original metric values until their own control is edited.
  function converted(input, value, min, max, factor, set) {
    input.min = rounded(min / factor);
    input.max = rounded(max / factor);
    input.value = rounded(value / factor);
    input.oninput = () => {
      if (input.validity.valid) set(Math.max(min, Math.min(max, input.valueAsNumber * factor)));
    };
  }
  function showPressure() {
    const factor = {mmHg:1, inHg:25.4, hPa:.750061683}[pressure.value];
    converted(field('qnh'), weather.qnh, 720, 790, factor, v => { weather.qnh = v; });
  }
  pressure.onchange = showPressure;
  function distance(key, obj, property, min, max) {
    const input = field(key), slider = $('[data-slider="' + key + '"]');
    const factor = height.value === 'ft' ? .3048 : 1;
    converted(input, obj[property], min, max, factor, v => { obj[property] = v; slider.value = v / factor; });
    slider.min = input.min;
    slider.max = input.max;
    slider.value = input.value;
    slider.oninput = () => { input.value = rounded(+slider.value); input.oninput(); };
    $('[data-units]', input.parentNode).textContent = '(' + height.value + ')';
    $('small', input.parentNode).textContent = input.min + ' – ' + input.max + ' ' + height.value;
  }
  function showCloud() {
    const custom = cloud.value === 'custom';
    const item = catalog.clouds[cloud.value];
    $('[data-custom]').hidden = !custom;
    field('base').parentNode.hidden = !cloud.value;
    if (cloud.value) distance('base', weather.clouds, 'base', item?.min ?? 300, item?.max ?? 5000);
    const warning = $('[data-base-warning]');
    warning.hidden = !item || (weather.clouds.base >= item.min && weather.clouds.base <= item.max);
    if (!warning.hidden) {
      // Permit the original imported base until the first edit.
      const input = field('base'), min = input.min, max = input.max, update = input.oninput;
      input.removeAttribute('min');
      input.removeAttribute('max');
      input.oninput = () => {
        input.min = min;
        input.max = max;
        update();
        warning.hidden = input.validity.valid;
      };
    }
    field('density').value = weather.clouds.density;
    field('thickness').value = weather.clouds.thickness;
    precip.value = weather.clouds.iprecptns;
    updatePrecipitation();
  }
  function updatePrecipitation() {
    if (cloud.value !== 'custom') return;
    const temp = +field('temp').value, density = +field('density').value;
    for (const o of precip.options) {
      const code = +o.value;
      o.disabled = !!code && (density < (code % 2 ? 5 : 9) || (code <= 2 ? temp < 0 : temp > 0));
    }
    if (precip.selectedOptions[0]?.disabled) precip.value = '0';
    weather.clouds.iprecptns = +precip.value;
  }
  cloud.onchange = () => {
    const item = catalog.clouds[cloud.value];
    weather.clouds = {preset:item ? cloud.value : null, base:item?.base ?? (cloud.value ? 2400 : 300),
      thickness:cloud.value === 'custom' ? 610 : 200, density:cloud.value === 'custom' ? 5 : 0, iprecptns:0};
    showCloud();
  };
  field('density').oninput = () => { weather.clouds.density = +field('density').value; updatePrecipitation(); };
  field('thickness').oninput = () => { weather.clouds.thickness = +field('thickness').value; };
  field('temp').oninput = updatePrecipitation;
  precip.onchange = updatePrecipitation;
  height.onchange = () => { showCloud(); showPoint(); };
  function showAir() {
    crystal.parentNode.hidden = ['auto','off'].includes(halo.value);
    dust.disabled = fog.value !== '1';
    fog.disabled = dust.checked;
    field('dust').parentNode.hidden = !dust.checked;
    $('[data-manual]').hidden = fog.value !== '4';
  }
  dust.onchange = halo.onchange = fog.onchange = showAir;
  function updateClock() {
    const absolute = (start.valueAsNumber / 1000) + frames[point].time;
    const days = Math.floor(absolute / 86400);
    $('[data-clock]').textContent = useTime.checked && Number.isFinite(absolute)
      ? labels.missionClock + ' ' + clock(absolute % 86400) + (days ? ' (+' + days + ')' : '') : labels.packageTime;
  }
  start.oninput = updateClock;
  function showPoint() {
    const list = $('[data-points]');
    list.replaceChildren();
    frames.forEach((frame, i) => {
      const b = el('button', clock(frame.time), 'btn');
      b.type = 'button';
      b.setAttribute('aria-pressed', String(i === point));
      b.onclick = () => { if (validPoint()) { point = i; showPoint(); } };
      list.append(b);
    });
    offset.value = clock(frames[point].time);
    offset.readOnly = point === 0;
    $('[data-drop-point]').disabled = point === 0;
    $('[data-add-point]').disabled = frames.length >= 10;
    distance('fogVisibility', frames[point], 'visibility', 0, 100000);
    distance('fogThickness', frames[point], 'thickness', 0, 5000);
    updateClock();
  }
  function validPoint() {
    if (!offset.validity.valid || frames.some((p, i) => i && p.time <= frames[i-1].time)) {
      error(labels.offsetError);
      return false;
    }
    error('');
    return true;
  }
  offset.oninput = () => {
    if (!offset.validity.valid) return;
    const [h,m,s] = offset.value.split(':').map(Number);
    frames[point].time = h * 3600 + m * 60 + s;
    $('[data-points]').children[point].textContent = clock(frames[point].time);
    updateClock();
  };
  $('[data-add-point]').onclick = () => {
    if (!validPoint()) return;
    const last = frames[frames.length - 1];
    frames.push({...last, time:last.time + 1200});
    point = frames.length - 1;
    showPoint();
  };
  $('[data-drop-point]').onclick = () => { frames.splice(point, 1); point--; showPoint(); };

  function editProfile(value, item, name = '') {
    editing = item;
    weather = structuredClone(value.weather || library.weather[0].value.weather);
    frames = weather.fog2?.manual || [{time:0, visibility:1500, thickness:200}];
    point = 0;
    $('[data-profile-name]').value = item?.name || name;
    useWeather.checked = !!value.weather;
    useDate.checked = !!value.date;
    useTime.checked = value.time != null;
    date.value = value.date || new Date().toISOString().slice(0, 10);
    start.value = clock(value.time ?? 25200);
    for (const [layer, values] of Object.entries(weather.wind)) showSpeed(layer, values.speed);
    showSpeed('linked', even(weather.wind.atGround.speed * up));
    showDirections();
    field('temp').value = weather.season.temperature;
    field('visibility').value = weather.visibility.distance / 1000;
    converted(field('turbulence'), weather.turbulence, 0, 6, knot, v => { weather.turbulence = v; });
    field('dust').value = weather.dust_density || 300;
    dust.checked = weather.enable_dust;
    halo.value = weather.halo.preset;
    if (crystal.options.length) crystal.value = weather.halo.crystalsPreset || crystal.options[0].value;
    fog.value = weather.fog2?.mode || 1;
    cloud.value = weather.clouds.preset || (weather.clouds.density ? 'custom' : '');
    showCloud();
    showPressure();
    showAir();
    showPoint();
    part('wind');
    activeFields();
    openPanel('profile', item ? labels.editProfile : labels.newProfile,
      !item && selected.size < 5 ? labels.saveSelect : labels.saveProfile, saveProfile);
    $('[data-delete]').hidden = !item;
  }
  function saveProfile() {
    const data = {};
    if (!useWeather.checked && !useDate.checked && !useTime.checked) throw Error(labels.profileRequired);
    for (const container of all('[data-section]', dialog)) {
      if (!useWeather.checked && container.dataset.section !== 'clouds') continue;
      for (const input of all('input, select', container)) {
        if (input.parentNode.closest('[hidden]') !== container && input.parentNode.closest('[hidden]')) continue;
        if (!input.validity.valid) {
          part(container.dataset.section);
          input.focus();
          throw Error(labels.invalid);
        }
      }
    }
    if (useDate.checked) data.date = date.value;
    if (useTime.checked) data.time = start.valueAsNumber / 1000;
    if (useWeather.checked) {
      if (fog.value === '4' && !validPoint()) { part('air'); return; }
      weather.fog2 = fog.value === '4' ? {mode:4, manual:frames} : fog.value === '2' ? {mode:2} : null;
      weather.season.temperature = +field('temp').value;
      weather.visibility.distance = +field('visibility').value * 1000;
      weather.enable_dust = dust.checked;
      weather.dust_density = dust.checked ? +field('dust').value : 0;
      weather.halo = {preset:halo.value, crystalsPreset:crystal.value};
      data.weather = weather;
    }
    return store('weather', $('[data-profile-name]').value.trim(), data, editing);
  }
  $('[data-delete]').onclick = () => remove('weather', editing);
  $('[data-new-profile]').onclick = () => editProfile({...library.weather[0].value, time:25200}, null);

  const source = $('[data-source]'), miz = $('[data-miz]'), preview = $('[data-import-preview]');
  let importKind;
  async function inspectSource() {
    const id = ++generation;
    accept.disabled = true;
    preview.replaceChildren();
    error('');
    const file = miz.files[0];
    if (!source.value && !file) return;
    preview.textContent = labels.saving;
    try {
      const result = await request('import', {kind:importKind, ...(file ? {file} : {source:source.value})});
      if (id !== generation) return;
      preview.replaceChildren();
      importValue = result.value;
      if (importKind === 'weather') {
        line(preview, labels.weather, description(importValue));
        const w = importValue.weather;
        line(preview, 'QNH', w.qnh + ' mmHg · ' + w.season.temperature + ' °C');
      } else optionSummary(preview, importValue);
      accept.disabled = false;
    } catch (e) {
      if (id === generation) { preview.replaceChildren(); error(e.message); }
    }
  }
  source.onchange = () => { miz.value = ''; inspectSource(); };
  miz.onchange = () => { source.value = ''; inspectSource(); };
  for (const button of all('[data-import]', form)) button.onclick = async () => {
    importKind = button.dataset.import;
    const isWeather = importKind === 'weather';
    source.length = 1;
    source.value = miz.value = '';
    preview.replaceChildren();
    $('[data-import-info]').textContent = isWeather ? labels.onlyWeather : labels.onlyOptions;
    openPanel('import', isWeather ? labels.importWeather : labels.importOptions,
      isWeather ? labels.reviewProfile : labels.useOptions, () => {
        if (isWeather) {
          const name = miz.files[0]?.name || source.value.split(/[\\/]/).pop();
          editProfile(importValue, null, name.replace(/\.miz$/i, '').slice(0, 48));
        } else {
          loadOptions(importValue, 'custom');
          dialog.close();
        }
      });
    accept.disabled = true;
    const id = generation;
    try {
      const result = await request('sources');
      if (id === generation) for (const ref of result.sources) source.add(new Option(ref, ref));
    } catch (e) { if (id === generation) error(e.message); }
  };

  let confirmed = false;
  form.addEventListener('formdata', event => {
    // When the packaged extended view is unchanged there is no override to submit.
    if (form.elements['dcs.optionsView']?.value !== 'optview_extended') {
      for (const input of roleFields) event.formData.delete(input.name);
    }
  });
  form.addEventListener('submit', event => {
    if (submit.hasAttribute('aria-busy')) return event.preventDefault();
    if (confirmed) return;
    event.preventDefault();
    error('');
    const outputs = files();
    if (!outputs.length) return error(labels.select);
    const list = $('[data-confirm-list]');
    list.replaceChildren();
    for (const item of outputs) line(list, item.filename, item.name || labels.packageWeather);
    const changes = el('div', undefined, 'fh-review-list');
    optionSummary(changes, snapshot(), true);
    if (changes.childElementCount) list.append(changes);
    const load = form.elements.load?.checked || form.elements.autostart?.checked;
    $('[data-confirm-tasks]').textContent = $('[data-install-summary]').textContent
      + (load ? ' · ' + labels.loadTarget + ' · ' + launch.value : '');
    $('[data-interrupt]').hidden = !form.elements.load?.checked || form.elements.load_choice?.value === 'later';
    openPanel('confirm', labels.installPreview, submit.textContent, async () => {
      if (use.checked) await request('check', {profiles:form.elements.profiles.value, download_name:nameInput.value});
      const progress = $('[data-batch-progress]', form);
      $('.mono', progress).textContent = outputs.map(item => item.filename).join(', ');
      $('.tag', progress).textContent = outputs.length === 1 ? '1 / 1' : count('files', outputs.length);
      dialog.close();
      confirmed = true;
      form.requestSubmit(submit);
      confirmed = false;
    });
  });
  async function init() {
    try {
      const data = await request('library');
      catalog = data.catalog;
      for (const [key, c] of Object.entries(catalog.clouds)) cloud.add(new Option(c.label, key));
      for (const [key, name] of Object.entries(catalog.halos)) halo.add(new Option(name, key));
      for (const [key, name] of Object.entries(catalog.crystals)) crystal.add(new Option(name, key));
      $('[data-cloud-note]').hidden = !!Object.keys(catalog.clouds).length;
      showLibrary(data.library);
    } catch (e) { error(e.message, false); }
  }
  init();
})();
