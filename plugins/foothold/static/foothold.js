/* Foothold manager page behaviour: help toggle, section navigation, pending-change tracking,
 * table add/remove rows and the server-picker reload. Strings come from data attributes. */
(function () {
  'use strict';

  var messages = document.getElementById('fh-messages');
  var labels = messages && JSON.parse(messages.dataset.labels);
  function message(key, values) {
    return labels[key].replace(/\{(\w+)\}/g, function (_, name) { return values[name]; });
  }

  // Keep the browser's constraints, focus and invalid events. Supply only the text.
  function bindValidation(target) {
    var localized = new Set();
    function clearMessages() {
      localized.forEach(function (field) { field.setCustomValidity(''); });
      localized.clear();
    }
    target.addEventListener('invalid', function (event) {
      var field = event.target;
      var state = field.validity;
      if (state.customError) return; // The mission filename has its own live check.
      var text;
      if (state.badInput) text = labels.number;
      else if (state.valueMissing) {
        var required = {mission_asset: 'zip', base: 'base', preset_name: 'preset', era_defaults: 'era'};
        text = labels[required[field.name]] || (field.type === 'file' ? labels.file :
          field.matches('select, [type=radio]') ? labels.choice : labels.required);
      } else if (state.patternMismatch) {
        text = field.pattern === '[0-7]{1,4}' ? labels.iff : labels.pattern;
      } else if (state.rangeUnderflow) text = message('min', {min: field.min});
      else if (state.rangeOverflow) text = message('max', {max: field.max});
      else if (state.stepMismatch) text = Number(field.step || 1) === 1 ? labels.integer : message('step', {step: field.step});
      else if (state.tooLong) text = message('length', {max: field.maxLength});
      if (text) {
        field.setCustomValidity(text);
        localized.add(field);
      }
    }, true);
    // A radio choice can correct a different input in the group.
    target.addEventListener('input', clearMessages);
    target.addEventListener('change', clearMessages);
    target.addEventListener('reset', clearMessages);
    var reset = target.querySelector('[data-reset-options]');
    if (reset) reset.addEventListener('click', clearMessages);
  }
  document.querySelectorAll('form[data-fh-validation]').forEach(bindValidation);

  /* help toggle */
  function bindHelp(btn) {
    var help = document.getElementById(btn.getAttribute('aria-controls'));
    if (!help) return;
    btn.addEventListener('click', function () {
      var open = btn.getAttribute('aria-expanded') === 'true';
      btn.setAttribute('aria-expanded', open ? 'false' : 'true');
      help.hidden = open;
    });
  }
  document.querySelectorAll('.cfg-q[aria-controls]').forEach(bindHelp);

  var removal = document.getElementById('fh-removal');
  if (removal) {
    var consent = removal.querySelector('[name="delete_from_disk"]');
    var confirmRemoval = removal.querySelector('button[type="submit"]');
    var removeLabel = confirmRemoval.textContent;
    consent.checked = false;
    consent.addEventListener('change', function () {
      confirmRemoval.disabled = consent.required && !consent.checked;
      confirmRemoval.textContent = !consent.required && consent.checked ? confirmRemoval.dataset.deleteLabel : removeLabel;
    });
    removal.querySelector('form').addEventListener('submit', function () {
      confirmRemoval.disabled = true;
    });
    removal.addEventListener('cancel', function () {
      window.location.replace(removal.querySelector('a').href);
    });
    removal.showModal();
  }

  var releaseBadge = document.querySelector('[data-latest]');
  if (releaseBadge) {
    var releaseUrl = new URL(releaseBadge.dataset.latest, window.location.href);
    if (releaseBadge.dataset.active) releaseUrl.searchParams.set('active', releaseBadge.dataset.active);
    var missionRows = document.querySelectorAll('[data-mission-release]');
    if (missionRows.length) releaseUrl.searchParams.set('missions', '1');
    fetch(releaseUrl, {cache:'no-store'}).then(function (response) {
      return response.json();
    }).then(function (info) {
      releaseBadge.textContent = info.label || releaseBadge.dataset.offline;
      releaseBadge.dataset.status = info.status;
      var update = document.querySelector('[data-update-missions]');
      if (update && info.status === 'available') update.classList.add('primary');
      if (!missionRows.length || !info.tag) return;
      var captions = document.querySelector('[data-mission-status]').dataset;
      var matches = new Set((info.matches || []).map(function (pair) { return JSON.stringify(pair); }));
      missionRows.forEach(function (row) {
        var source = row.dataset.missionRelease;
        var badge = document.createElement('span');
        badge.className = 'tag';
        if (source === info.tag) {
          badge.textContent = captions.current;
        } else if (row.dataset.copyReleases.split(' ').includes(info.tag)) {
          badge.textContent = captions.copied;
        } else if (matches.has(JSON.stringify([source, row.dataset.map]))) {
          badge.classList.add('ok');
          badge.textContent = info.available;
          badge.title = captions.review;
        } else if (source.localeCompare(info.tag, 'en', {numeric:true}) < 0) {
          badge.textContent = info.matches ? captions.full : captions.offline;
        } else {
          return;
        }
        row.appendChild(badge);
      });
    }).catch(function () {
      releaseBadge.textContent = releaseBadge.dataset.offline;
    });
  }

  /* Load the selected instance’s Config files. */
  document.querySelectorAll('input[data-pick-server]').forEach(function (radio) {
    radio.addEventListener('change', function () {
      var href = radio.getAttribute('data-href');
      if (href) window.location.assign(href);
    });
  });

  var importForm = document.querySelector('[data-import-targets]');
  if (importForm) {
    var importTargets = importForm.querySelectorAll('input[type="checkbox"]');
    var fileSource = importForm.querySelector('[name="source"][value="file"]');
    var localLabels = document.querySelectorAll('[data-local-label]');
    localLabels.forEach(function (label) { label.dataset.missionLabel = label.textContent; });
    var importButton = importForm.querySelector('[name="import_action"]');
    var mizPanels = importForm.querySelectorAll('[data-miz-panel]');
    var reviewOne = importButton && importButton.textContent;
    var refreshImport = function () {
      mizPanels.forEach(function (panel) {
        var selected = importForm.querySelector('[name="source"]:checked');
        panel.hidden = !selected || selected.value !== panel.dataset.mizPanel;
        panel.querySelectorAll('input,select').forEach(function (el) { el.disabled = panel.hidden; });
      });
      if (fileSource) {
        var local = fileSource.checked;
        importForm.querySelector('[data-source-file]').hidden = !local;
        var picker = importForm.querySelector('[name="config_file"]');
        picker.disabled = !local;
        localLabels.forEach(function (label) {
          label.textContent = local ? label.dataset.localLabel : label.dataset.missionLabel;
        });
        if (local && picker.files.length) document.querySelector('[data-file-title]').textContent = picker.files[0].name;
        importForm.querySelector('[data-source-mission]').hidden = local;
        importForm.querySelectorAll('[name="import_mode"]').forEach(function (mode) {
          mode.disabled = (mode.value === 'file' || mode.value === 'template') !== local;
        });
      }
      if (fileSource || mizPanels.length) {
        var replace = importForm.querySelector('[value="replace"]').checked;
        importForm.querySelector('[data-keep-note]').hidden = replace;
        importForm.querySelector('[data-replace-note]').hidden = !replace;
      }
      var picked = importForm.querySelectorAll('input[type="checkbox"]:checked').length;
      if (importButton && (fileSource || importTargets.length)) importButton.disabled = !picked;
      if (importButton && importButton.dataset.many) {
        var requiredFile = importForm.querySelector('input[type=file]:required:enabled');
        importButton.disabled = !picked || !!(requiredFile && !requiredFile.files.length);
        importForm.querySelector('[data-import-count]').textContent = message('selected', {n: picked});
        importButton.textContent = picked > 1 ? importButton.dataset.many : reviewOne;
      }
    };
    importForm.addEventListener('change', refreshImport);
    refreshImport();
    importForm.querySelectorAll('[data-import-select]').forEach(function (button) {
      button.addEventListener('click', function () {
        importTargets.forEach(function (target) {
          target.checked = button.getAttribute('data-import-select') === 'all';
        });
        refreshImport();
      });
    });
  }

  /* Full mission review: show the filename the server will use, keeping the folder fixed. */
  document.querySelectorAll('form[data-mission-file]').forEach(function (picker) {
    var file = picker.querySelector('input[type=file]');
    var label = picker.querySelector('label');
    file.addEventListener('change', function () {
      if (!file.files.length) return;
      label.textContent = label.dataset.reading;
      picker.requestSubmit();
    });
  });

  document.querySelectorAll('.fh-rotation [name$="add_rotation"]').forEach(function (rotation) {
    var loadOptions = rotation.closest('.fh-rotation').querySelector('[data-load-options]');
    var launch = loadOptions.querySelector('[data-launch]');
    var load = loadOptions.querySelector('[data-load]');
    var choices = loadOptions.querySelector('[data-load-choices]');
    var cancel = loadOptions.querySelector('[data-cancel-load]');
    if (cancel) cancel.addEventListener('click', function () {
      load.checked = false;
      load.dispatchEvent(new Event('change', {bubbles:true}));
      load.focus();
    });
    function refreshRotation() {
      if (launch) {
        var rows = rotation.closest('[data-server]').querySelectorAll('[name="mission_id"]:checked');
        rotation.disabled = !rows.length;
        if (rotation.disabled) rotation.checked = false;
      }
      loadOptions.hidden = loadOptions.disabled = !rotation.checked;
      if (!rotation.checked) loadOptions.querySelectorAll('input[data-summary]').forEach(function (box) {
        if (!box.closest('[data-load-choices]')) box.checked = false;
      });
      if (choices) {
        choices.hidden = choices.disabled = !load.checked;
        if (!load.checked) choices.querySelectorAll('[required]').forEach(function (input) { input.checked = false; });
      }
      if (launch) {
        var select = launch.querySelector('select');
        var enabled = !!loadOptions.querySelector('input:checked');
        launch.hidden = select.disabled = !enabled;
        select.required = enabled;
        var ids = Array.from(rows, function (box) { return box.value; });
        Array.from(select.options).forEach(function (opt) {
          opt.hidden = opt.disabled = !!opt.value && !ids.includes(opt.value);
        });
        if (!enabled) select.value = '';
        else if (ids.length === 1) select.value = ids[0];
        else if (!ids.includes(select.value)) select.value = '';
      }
    }
    (launch ? rotation.closest('[data-server]') : rotation.closest('.fh-rotation')).addEventListener('change', refreshRotation);
    refreshRotation();
  });
  function updateWarehouseChoice(box) {
    var stock = box.form.elements['warehouses.' + box.value];
    stock.disabled = !box.checked;
    if (stock.disabled) stock.checked = false;
  }
  document.querySelectorAll('.fh-batch [name="mission_id"]').forEach(function (box) {
    box.addEventListener('change', function () { updateWarehouseChoice(box); });
    updateWarehouseChoice(box);
  });
  document.querySelectorAll('[data-batch-select]').forEach(function (button) {
    button.addEventListener('click', function () {
      button.form.querySelectorAll('[name="mission_id"]').forEach(function (box) {
        box.checked = button.dataset.batchSelect === 'all';
        updateWarehouseChoice(box);
      });
      button.form.querySelectorAll('[data-server]').forEach(function (server) {
        server.dispatchEvent(new Event('change', {bubbles: true}));
      });
    });
  });
  // Keep the native POST: its response can be the next step, the results or the Config editor.
  var batchProgress = document.querySelector('dialog[data-batch-progress]');
  if (batchProgress) {
    var batchForm = batchProgress.closest('form');
    var download = batchForm.hasAttribute('data-profiles');
    var create = batchForm.querySelector(download ? 'button[value="mission"]' : 'button[name="create"]');
    if (!download && create && batchForm.querySelector('input[type="checkbox"][required]')) {
      function checkConfirmations() {
        create.disabled = !!batchForm.querySelector('input[type="checkbox"][required]:enabled:not(:checked)');
      }
      batchForm.addEventListener('change', checkConfirmations);
      window.addEventListener('pageshow', checkConfirmations);
      checkConfirmations();
    }
    if (batchProgress.open) batchProgress.close();
    batchProgress.addEventListener('cancel', function (event) { event.preventDefault(); });
    batchProgress.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') event.preventDefault();
    });
    // The full download's first submit opens its confirmation dialog. Wait for
    // that handler before showing progress for the confirmed native POST.
    (download ? document : batchForm).addEventListener('submit', function (event) {
      if (event.target !== batchForm) return;
      if (batchProgress.open) {
        event.preventDefault();
        return;
      }
      if (event.defaultPrevented || (create && event.submitter !== create)) return;
      // Disabling the submitter here would drop create=1 from the request.
      if (create) {
        create.classList.add('busy');
        create.setAttribute('aria-busy', 'true');
      }
      batchProgress.showModal();
    });
    window.addEventListener('pageshow', function (event) {
      if (!event.persisted) return;
      batchProgress.close();
      if (create) {
        create.classList.remove('busy');
        create.removeAttribute('aria-busy');
      }
    });
  }
  var batchStep = document.querySelector('form[data-advance-batch]');
  if (batchStep) batchStep.requestSubmit();

  // Only watch launches still in flight. Never refresh the editor over unsaved changes.
  document.querySelectorAll('[data-load-status]').forEach(function (notice) {
    var words = JSON.parse(notice.dataset.words);
    async function checkLoad() {
      var result;
      try {
        var response = await fetch(notice.dataset.loadStatus, {cache:'no-store'});
        result = response.ok ? await response.json() : {state:'unknown'};
      } catch (_) {
        result = {state:'unknown'};
      }
      if (result.state === 'pending') {
        window.setTimeout(checkLoad, 2000);
        return;
      }
      var loaded = result.state === 'loaded';
      notice.classList.add(loaded ? 'ok' : 'bad');
      notice.querySelector('.dot').className = 'dot ' + (loaded ? 'run' : 'dead');
      notice.querySelector('strong').textContent = words[result.state] || words.unknown;
      notice.querySelector('[data-reason]').textContent = result.message ? ' · ' + result.message : '';
    }
    window.setTimeout(checkLoad, 2000);
  });

  function bindMissionName(nameField) {
    var proposedName = document.querySelector('[data-mission-filename]');
    var nameError = document.getElementById('foothold-name-error');
    var installButton = nameField.form.querySelector('button[value="mission"]');
    var refreshFilename = function () {
      var name = nameField.value.trim().replace(/\.miz\.orig$/i, '.miz');
      if (!/\.miz$/i.test(name)) name += '.miz';
      var valid = /^[A-Za-z0-9][A-Za-z0-9_. ()-]{0,185}\.miz$/i.test(name) &&
        !/^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]) *\./i.test(name);
      var variants = nameField.form.querySelector('[name="use_profiles"]:checked');
      var taken = !variants && name.toLowerCase() === nameField.dataset.conflict.toLowerCase();
      var error = !valid ? nameField.dataset.invalid : taken ? nameField.dataset.exists : '';
      if (proposedName) proposedName.textContent = valid ? name : '';
      nameError.textContent = error;
      nameField.setCustomValidity(error);
      installButton.disabled = !!error;
    };
    nameField.addEventListener('input', refreshFilename);
    refreshFilename();
  }

  var uploadName = document.getElementById('foothold-upload-name');
  if (uploadName) {
    var uploadDialog = uploadName.closest('dialog');
    if (uploadDialog && uploadDialog.showModal) {
      uploadDialog.close();
      uploadDialog.showModal();
      uploadDialog.addEventListener('cancel', function (event) {
        event.preventDefault();
        uploadName.form.querySelector('button[value="cancel"]').click();
      });
    }
    bindMissionName(uploadName);
    var uploadConfig = uploadName.form.querySelector('[name="update_config"]');
    var uploadButton = uploadName.form.querySelector('button[value="mission"]');
    var uploadHint = uploadName.form.querySelector('[data-upload-hint]');
    var defaultHint = uploadHint.textContent;
    var refreshUpload = function () {
      uploadHint.textContent = uploadConfig.checked ? uploadHint.dataset.review : defaultHint;
      uploadButton.textContent = uploadConfig.checked ? uploadButton.dataset.review : uploadButton.dataset.upload;
    };
    uploadConfig.addEventListener('change', refreshUpload);
    refreshUpload();
    uploadName.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') {
        event.preventDefault();
        uploadButton.focus();
      }
    });
  }

  var downloadName = document.getElementById('foothold-download-name');
  if (downloadName) {
    var review = downloadName.form;
    var tabs = review.querySelectorAll('.fh-tabs button');
    function showReviewTab(active) {
      tabs.forEach(function (tab) {
        var id = tab.getAttribute('aria-controls');
        tab.setAttribute('aria-pressed', String(id === active));
        document.getElementById(id).hidden = id !== active;
      });
    }
    tabs.forEach(function (tab) {
      tab.addEventListener('click', function () { showReviewTab(tab.getAttribute('aria-controls')); });
    });
    review.querySelectorAll('[data-go]').forEach(function (button) {
      button.addEventListener('click', function () { showReviewTab(button.dataset.go); });
    });
    review.addEventListener('invalid', function (event) {
      showReviewTab(event.target.closest('#fh-options') ? 'fh-options' : 'fh-files');
    }, true);
    var dcsOptions = review.querySelectorAll('[name^="dcs."]:not([name^="dcs.f10."])');
    var extended = review.querySelector('[data-f10]');
    var view = review.querySelector('[name="dcs.optionsView"]');
    var role = review.querySelector('[data-f10-role]');
    function showLayers() {
      if (!extended) return;
      extended.hidden = extended.disabled = (view.value || view.dataset.default) !== 'optview_extended';
      if (extended.hidden) return;
      extended.querySelectorAll('[data-f10-panel]').forEach(function (panel) {
        panel.hidden = panel.dataset.f10Panel !== role.value;
        if (panel.hidden) return;
        var choice = panel.querySelector('select').value;
        var mask = panel.querySelector('[type=hidden]').value;
        var locked = choice === 'optview_onlymap' || choice === 'optview_myaircraft';
        var allies = choice === 'optview_onlyallies';
        panel.querySelectorAll('[type=checkbox]').forEach(function (box, bit) {
          box.disabled = locked || (allies && bit % 3 !== 0);
          box.checked = !box.disabled && mask[bit] === '1';
        });
        panel.querySelector('[data-f10-lock]').textContent = locked ? labels.hideUnits : allies ? labels.allies : '';
      });
    }
    if (extended) extended.addEventListener('change', function (event) {
      if (event.target.type !== 'checkbox') return;
      var panel = event.target.closest('[data-f10-panel]');
      var mask = panel.querySelector('[type=hidden]');
      // Disabled layers retain their choices if the role switches back to a wider view.
      mask.value = Array.from(panel.querySelectorAll('[type=checkbox]'), function (box, bit) {
        return box.disabled ? mask.value[bit] : box.checked ? '1' : '0';
      }).join('');
    });
    var useOptions = review.querySelector('[name="use_options"]');
    var optionEditor = review.querySelector('#fh-option-editor');
    var resetOptions = review.querySelector('[data-reset-options]');
    var updateConfig = review.querySelector('[name="update_config"]');
    var configPreview = review.querySelector('[data-config-preview]');
    var refreshOptions = function () {
      var customize = useOptions && useOptions.checked;
      if (optionEditor) optionEditor.hidden = optionEditor.disabled = !customize;
      showLayers();
      if (configPreview) configPreview.hidden = !updateConfig.checked;
      var count = 0;
      dcsOptions.forEach(function (input) {
        var changed = customize && !!input.value;
        input.closest('.fh-option').toggleAttribute('data-changed', changed);
        if (changed) count++;
      });
      var badge = review.querySelector('[data-option-count]');
      var variants = review.querySelector('[name="use_profiles"]:checked');
      badge.hidden = count === 0;
      review.querySelector('[data-custom-mission]').hidden = count === 0 && !variants;
      badge.textContent = count;
      if (resetOptions) resetOptions.disabled = !count;
      review.querySelector('[data-options-quick]').textContent = count;
      var summary = count ? message('dcsOptions', {n: count}) : labels.keepDcs;
      if (optionEditor) review.querySelector('[data-options-status]').textContent = summary;
      var source = review.elements.warehouse_source;
      var warehouse = source && !source.disabled && source.value
        ? review.elements.keep_warehouses.labels[0].textContent.trim() + ' · ' + source.selectedOptions[0].text + ' · ' : '';
      review.querySelector('[data-install-summary]').textContent =
        (updateConfig.checked ? updateConfig.dataset.checkedSummary : updateConfig.dataset.uncheckedSummary) + ' · ' +
        warehouse +
        Array.from(review.querySelectorAll('.fh-rotation input[data-summary]:checked:enabled'), function (box) {
          if (box.hasAttribute('data-load') && review.elements.load_choice?.value === 'later') return '';
          return box.dataset.summary + ' · ';
        }).join('') +
        summary;
    };
    if (resetOptions) resetOptions.addEventListener('click', function () {
      dcsOptions.forEach(function (input) { input.value = ''; });
      if (extended) {
        role.selectedIndex = 0;
        extended.querySelectorAll('[data-original]').forEach(function (input) { input.value = input.dataset.original; });
      }
      refreshOptions();
    });
    review.addEventListener('change', refreshOptions);
    review.addEventListener('fh-refresh', refreshOptions);
    refreshOptions();
    bindMissionName(downloadName);
    downloadName.focus();
    downloadName.setSelectionRange(0, downloadName.value.replace(/\.miz$/i, '').length);
  }

  // Rebuild row indexes, list operations and Discard defaults from the saved Config.
  // Carry over only view state. Copying input values here would replay edits.
  function replaceEditor(form, next, scroller, bind) {
    var top = scroller.scrollTop;
    var start = scroller.getBoundingClientRect().top;
    var anchor = Array.from(form.querySelectorAll('.cfg-cat[open] [data-search-key]')).find(function (field) {
      return field.getBoundingClientRect().bottom > Math.max(0, start);
    });
    var offset = anchor && anchor.getBoundingClientRect().top;
    var panes = '.cfg-nav, .cfg-tbl, [data-list-rows], [data-warehouses]';
    var positions = Array.from(form.querySelectorAll(panes), function (pane) {
      return [pane.scrollLeft, pane.scrollTop];
    });

    // Carry the current view across this save only, even when every category is closed.
    var selected = form.querySelector('[data-nav-section][aria-current]');
    next.querySelectorAll('[data-section] > details.cfg-cat').forEach(function (panel) {
      var old = document.getElementById(panel.parentElement.id)?.querySelector('details.cfg-cat');
      if (old) panel.open = old.open;
    });
    form.replaceWith(next);
    bindValidation(next);
    next.querySelectorAll('.cfg-q[aria-controls]').forEach(bindHelp);
    bind(next, selected ? selected.dataset.navSection : null);

    function pair(selector, restore) {
      var controls = next.querySelectorAll(selector);
      form.querySelectorAll(selector).forEach(function (old, i) {
        if (controls[i]) restore(old, controls[i]);
      });
    }
    pair('[data-role-panel]', function (old, panel) {
      if (!old.hidden) panel.dispatchEvent(new Event('fh-reveal', {bubbles:true}));
    });
    pair('[data-stage], [data-equipment-tab], [data-equipment-side], [data-restriction]', function (old, tab) {
      if (old.getAttribute('aria-pressed') === 'true' && tab.getAttribute('aria-pressed') !== 'true') tab.click();
    });
    pair('[data-toggle-grid], .cfg-q[aria-controls]', function (old, toggle) {
      if (old.getAttribute('aria-expanded') !== toggle.getAttribute('aria-expanded')) toggle.click();
    });
    pair('details:not(.cfg-cat)', function (old, details) { details.open = old.open; });
    var oldMods = form.querySelector('[data-weapon-mods]');
    var newMods = next.querySelector('[data-weapon-mods]');
    if (oldMods && newMods && oldMods.checked !== newMods.checked) {
      newMods.checked = oldMods.checked;
      newMods.dispatchEvent(new Event('change'));
    }
    pair('[data-location-mission], [data-weapon-type], [data-location-weapon], [data-list-filter], ' +
         '[data-template-search], [data-settings-search]', function (old, filter) {
      if (filter.value === old.value) return;
      filter.value = old.value;
      filter.dispatchEvent(new Event(filter.matches('select') ? 'change' : 'input'));
    });
    next.querySelectorAll(panes).forEach(function (pane, i) {
      if (positions[i]) pane.scrollTo(positions[i][0], positions[i][1]);
    });
    var match = anchor && next.querySelector('[data-search-key="' + CSS.escape(anchor.dataset.searchKey) + '"]');
    scroller.scrollTop = match && match.getClientRects().length ?
      scroller.scrollTop + match.getBoundingClientRect().top - offset : top;
  }

  (function bindEditor(form, restoredCategory) {
  if (!form) return;

  // Only listeners outside the form and observers outlive a form replacement.
  var lifetime = new AbortController();
  var signal = lifetime.signal;
  var scrollPanel = form.closest('main.wrap');

  var metadata = form.querySelector('#fh-weapon-search');
  var saveButton = form.querySelector('.cfg-save');
  var reviewedButton = form.querySelector('[name="review_additions"]');
  var validateButton = form.querySelector('[data-validate]');
  var validation = form.querySelector('[data-validation]');
  if (validateButton && validateButton.getAttribute('formaction') !== '#') {
    form.addEventListener('submit', async function (event) {
      if (event.submitter !== validateButton) return;
      event.preventDefault();
      validateButton.disabled = true;
      var draft = new URLSearchParams(new FormData(form));
      var result;
      try {
        var response = await fetch(validateButton.formAction, {
          method:'POST', headers:{Accept:'application/json'}, body:draft, redirect:'error'
        });
        if (!response.ok) throw new Error();
        result = await response.json();
      } catch {
        result = {ok:false, message:labels.validateFailed};
      } finally {
        validateButton.disabled = false;
      }
      if (draft.toString() !== new URLSearchParams(new FormData(form)).toString()) return;
      validation.toggleAttribute('data-error', !result.ok);
      validation.textContent = result.message;
      validation.hidden = false;
    });
  }
  var footer = form.querySelector('.cfg-foot');
  var summary = form.querySelector('[data-pending-summary]');
  var breakdown = form.querySelector('[data-pending-break]');
  var discardButton = form.querySelector('[data-discard]');
  var saveStatus = form.querySelector('[data-save-status]');
  var scroller = scrollPanel || document.scrollingElement;
  if (footer && saveStatus) {
    var lastTop = scroller.scrollTop;
    (scrollPanel || document).addEventListener('scroll', function () {
      var top = scroller.scrollTop;
      if (top === lastTop) return;
      var idle = (!saveButton || saveButton.disabled) && (saveStatus.hidden || saveStatus.dataset.state === 'saved');
      footer.toggleAttribute('data-tucked', idle && top > lastTop && top > 0 &&
        top + scroller.clientHeight < scroller.scrollHeight - 1);
      lastTop = top;
    }, {passive:true, signal});
  }
  function showSaveStatus(target, state, text) {
    target.closest('.cfg-foot').removeAttribute('data-tucked');
    target.dataset.state = state;
    target.textContent = text || target.dataset[state];
    target.hidden = false;
  }
  if (saveButton && saveStatus) {
    form.addEventListener('submit', async function (event) {
      if (event.submitter && event.submitter !== saveButton) return;
      event.preventDefault();
      if (saveButton.disabled || form.hasAttribute('aria-busy')) return;
      var draft = new URLSearchParams(new FormData(form));
      var controls = form.querySelectorAll('.cfg-tools, .cfg-split, .cfg-foot-actions');
      form.setAttribute('aria-busy', 'true');
      controls.forEach(function (part) { part.inert = true; });
      saveButton.disabled = true;
      showSaveStatus(saveStatus, 'saving');
      try {
        var headers = {Accept:'application/json'};
        if (metadata) headers['X-Foothold-Weapon-Catalog'] = metadata.dataset.digest;
        var response = await fetch(saveButton.formAction, {
          method:'POST', headers:headers, body:draft, redirect:'error'
        });
        if (!response.ok) throw new Error();
        var result = await response.json();
        if (!result.ok) {
          showSaveStatus(saveStatus, 'error', result.message || saveStatus.dataset.failed);
          return;
        }
        var template = document.createElement('template');
        template.innerHTML = result.form;
        var next = template.content.querySelector('#foothold-form');
        if (!next || !next.querySelector('[name="config_revision"]').value) throw new Error();
        // The server omits the index only when the verified catalog is unchanged.
        if (metadata && !next.querySelector('#fh-weapon-search')) next.prepend(metadata);
        lifetime.abort();
        replaceEditor(form, next, scroller, bindEditor);
        showSaveStatus(next.querySelector('[data-save-status]'), 'saved');
      } catch {
        showSaveStatus(saveStatus, 'error', saveStatus.dataset.failed);
      } finally {
        form.removeAttribute('aria-busy');
        controls.forEach(function (part) { part.inert = false; });
        saveButton.disabled = false;
      }
    });
  }
  var jumpTop = form.querySelector('[data-jump-top]');
  if (jumpTop && 'IntersectionObserver' in window) {
    var title = document.getElementById('fh-editor-title');
    var titleObserver = new IntersectionObserver(function (entries) {
      jumpTop.hidden = entries[entries.length - 1].isIntersecting;
    }, {root: scrollPanel});
    titleObserver.observe(title);
    signal.addEventListener('abort', function () { titleObserver.disconnect(); });
    jumpTop.addEventListener('click', function () {
      title.focus({preventScroll:true});
      (scrollPanel || window).scrollTo({top:0});
    });
  }
  var instanceSwitch = document.getElementById('fh-instance-switch');
  if (instanceSwitch) form.querySelector('.cfg-tools .spacer').after(instanceSwitch.content.cloneNode(true));
  var changeInstance = document.querySelector('[data-change-instance]');
  var menus = Array.from(form.querySelectorAll('.fh-update-menu'), function (menu) {
    var toggle = menu.querySelector('[aria-controls]');
    var items = document.getElementById(toggle.getAttribute('aria-controls'));
    function show(open) {
      toggle.setAttribute('aria-expanded', String(open));
      items.hidden = !open;
    }
    toggle.addEventListener('click', function () { show(items.hidden); });
    menu.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') { show(false); toggle.focus(); }
    });
    function closeOutside(e) { if (!menu.contains(e.target)) show(false); }
    document.addEventListener('click', closeOutside, {signal});
    document.addEventListener('focusin', closeOutside, {signal});
    return function (pending) {
      toggle.disabled = pending;
      toggle.title = pending ? toggle.dataset.configReviewPending : '';
      if (pending) show(false);
    };
  });
  var reviewButtons = form.querySelectorAll('[data-config-review-url]');
  reviewButtons.forEach(function (button) {
    button.addEventListener('click', function () {
      window.location.assign(button.getAttribute('data-config-review-url'));
    });
  });
  var pattern = form.getAttribute('data-unsaved-pattern') || '{count}';
  var unsavedWord = form.getAttribute('data-unsaved-word') || '';
  var zeroText = footer ? footer.getAttribute('data-pending-zero') || '' : '';

  var eraSelect = form.querySelector('[data-era-defaults]');
  var eraChoice = form.querySelector('[data-era-choice]');
  var eraApply = form.querySelector('[name="era_defaults"][value="apply"]');
  var activeEraDefault = '';
  var eraRows = new Map(Array.from(form.querySelectorAll('[data-era-row]'), function (input) {
    return [input, {saved: input.getAttribute('data-saved-checked') === 'true',
                    defaults: JSON.parse(input.getAttribute('data-era-row')),
                    manual: null, override: null}];
  }));

  function eraChecked(input, fallback) {
    var row = eraRows.get(input);
    if (!row) return fallback;
    if (row.manual !== null) return row.manual;
    return Object.prototype.hasOwnProperty.call(row.defaults, activeEraDefault)
      ? row.defaults[activeEraDefault] : row.saved;
  }
  if (eraSelect && eraChoice) {
    var eraChoices = JSON.parse(eraSelect.getAttribute('data-era-defaults'));
    function resetEraChoice() {
      var show = eraChoices.indexOf(eraSelect.value) >= 0;
      eraChoice.hidden = !show;
      eraChoice.querySelectorAll('input').forEach(function (radio) {
        radio.disabled = !show;
        radio.checked = false;
      });
    }
    eraSelect.addEventListener('change', resetEraChoice);
    form.addEventListener('reset', function () {
      window.setTimeout(resetEraChoice, 0);
    });
  }

  form.querySelectorAll('[data-untick-source]').forEach(function (prompt) {
    var source = document.getElementById(prompt.getAttribute('data-untick-source'));
    var choice = prompt.querySelector('input');
    if (!source || !choice) return;
    var target = prompt.getAttribute('data-untick-value');
    function resetUntickChoice() {
      var value = source.type === 'checkbox' ? String(source.checked) : source.value;
      var literal = value.replace(/^(['"])(.*)\1$/, '$2').toLowerCase();
      prompt.hidden = source.disabled || literal !== target;
      choice.disabled = prompt.hidden;
      choice.checked = false;
    }
    source.addEventListener('change', resetUntickChoice);
    form.addEventListener('reset', function () {
      window.setTimeout(resetUntickChoice, 0);
    });
  });

  form.querySelectorAll('[data-config-example]').forEach(function (example) {
    var source = document.getElementById(example.getAttribute('data-config-example-for'));
    if (!source) return;
    var format = example.getAttribute('data-config-example');
    function refreshExample() {
      example.textContent = format.split('{value}').join(source.value);
    }
    source.addEventListener('input', refreshExample);
    form.addEventListener('reset', function () {
      window.setTimeout(refreshExample, 0);
    });
  });

  // Era defaults also update locked template rows. Only an explicit override suppresses them.
  function pendingEraDefault(input) {
    var row = eraRows.get(input);
    return row && !row.override && Object.prototype.hasOwnProperty.call(row.defaults, activeEraDefault)
      && row.defaults[activeEraDefault] !== row.saved;
  }

  function isChangedField(field) {
    var controls = field.querySelectorAll('input, select, textarea');
    for (var i = 0; i < controls.length; i += 1) {
      var ctrl = controls[i];
      if (cancelPicker && !ctrl.name && ctrl.closest('.fh-picker')) continue;
      if (pendingEraDefault(ctrl) && !ctrl.closest('[data-removed-row]')) return true;
      if (ctrl.matches(':disabled') || ctrl.closest('tr[hidden], li[hidden]')) continue;
      if (ctrl.type !== 'hidden' && ctrl.closest('[data-locations]')) continue;
      if (ctrl.hasAttribute('data-saved-template')) {
        if (ctrl.value !== ctrl.dataset.savedTemplate) return true;
        continue;
      }
      if (ctrl.hasAttribute('data-saved-checked')) {
        if (ctrl.checked !== (ctrl.getAttribute('data-saved-checked') === 'true')) return true;
        continue;
      }
      if (ctrl.matches('input[name^="rm."], [data-select-all], [data-pick-server], [data-list-pick], [data-list-all], [data-list-add], [data-list-filter], [data-weapon-type], [data-weapon-mods], [data-template-search], [name="era_defaults"], [name="untick_table"]')) continue;
      if (ctrl.type === 'hidden') {
        if (ctrl.getAttribute('data-bucket-op') === '1') return true;
        if (ctrl.name.startsWith('add.') && ctrl.name.endsWith('.aircraft')) return true;
        continue;
      }
      var templateRow = ctrl.closest('tr[data-add-row-template]');
      if (templateRow) {
        if (templateRow.hidden) continue;
        if (ctrl.type === 'checkbox') {
          if (ctrl.checked) return true;
        } else if (ctrl.value !== '') {
          return true;
        }
        continue;
      }
      if (ctrl.type === 'checkbox' || ctrl.type === 'radio') {
        if (ctrl.checked !== ctrl.defaultChecked) return true;
      } else if (ctrl.tagName === 'SELECT') {
        var sel = ctrl.options[ctrl.selectedIndex];
        if (sel && !sel.defaultSelected) return true;
      } else if (ctrl.type === 'number' && ctrl.closest('.cfg-tuple-row')) {
        if (ctrl.valueAsNumber !== Number(ctrl.defaultValue)) return true;
      } else if (ctrl.value !== ctrl.defaultValue) {
        return true;
      }
    }
    var rows = field.querySelectorAll('tbody tr');
    for (var r = 0; r < rows.length; r += 1) {
      if (rows[r].hasAttribute('data-removed-row')) return true;
    }
    return false;
  }

  function updatePending() {
    if (validation) validation.hidden = true;
    var total = 0;
    var parts = [];
    form.querySelectorAll('section[data-section]').forEach(function (section) {
      var count = 0;
      if (!section.hidden) section.querySelectorAll('.cfg-field[data-field]').forEach(function (field) {
        field.querySelectorAll('[data-row-changed]').forEach(function (badge) {
          var row = badge.closest('tr');
          var checkbox = row.querySelector('[data-saved-checked]');
          badge.hidden = !checkbox || row.hidden || (!pendingEraDefault(checkbox) &&
            (checkbox.matches(':disabled') || checkbox.checked === (checkbox.getAttribute('data-saved-checked') === 'true')));
        });
        var fieldChanged = !field.hidden && isChangedField(field);
        var badge = field.querySelector('[data-modified]');
        if (badge) badge.hidden = !fieldChanged;
        if (fieldChanged) count += 1;
      });
      var sectionBadge = section.querySelector('[data-section-badge]');
      if (count > 0) {
        total += count;
        parts.push(section.getAttribute('data-section-name') + ' ' + count);
      }
      if (sectionBadge) {
        sectionBadge.hidden = count === 0;
        if (count > 0) sectionBadge.textContent = pattern.replace('{count}', count);
      }
      var navLink = form.querySelector('.cfg-nav a[data-nav-section="' + section.id + '"]');
      if (navLink) {
        var existing = navLink.querySelector('.cfg-badge');
        if (count > 0) {
          if (!existing) {
            existing = document.createElement('span');
            existing.className = 'cfg-badge warn';
            navLink.appendChild(existing);
          }
          existing.textContent = count + ' ' + unsavedWord;
        } else if (existing) {
          existing.remove();
        }
      }
    });
    if (saveButton) saveButton.disabled = total === 0 || form.hasAttribute('aria-busy');
    if (saveStatus && !form.hasAttribute('aria-busy')) saveStatus.hidden = true;
    if (footer && total) footer.removeAttribute('data-tucked');
    if (reviewedButton) reviewedButton.disabled = total !== 0;
    reviewButtons.forEach(function (button) {
      button.disabled = total !== 0;
      button.title = total === 0 ? '' : button.getAttribute('data-config-review-pending');
    });
    menus.forEach(function (disable) { disable(total !== 0); });
    if (changeInstance) {
      changeInstance.inert = total !== 0;
      changeInstance.setAttribute('aria-disabled', String(total !== 0));
      changeInstance.title = total ? changeInstance.dataset.configReviewPending : '';
    }
    if (summary) summary.textContent = total === 0 ? zeroText : pattern.replace('{count}', total);
    if (breakdown) {
      breakdown.hidden = total === 0;
      breakdown.textContent = total === 0 ? '' : ' · ' + parts.join(' · ');
    }
    if (discardButton) discardButton.hidden = total === 0;
  }

  form.addEventListener('input', function (event) {
    // Text edits need immediate feedback. Switches and selects also fire change.
    if (!event.target.matches('select, [type=checkbox], [type=radio], [type=search]')) updatePending();
  });

  /* Move between the existing editors without resetting form values or locks. */
  form.querySelectorAll('section[data-section]').forEach(function (section) {
    var panels = Array.from(section.querySelectorAll('[data-role-panel]'));
    if (!panels.length) return;
    var tabs = section.querySelectorAll('[data-role]');
    var choice = 'Red';
    function open(panel) {
      var role = panel.dataset.roleName;
      if (cancelPicker && panel.hidden && section.querySelector('.fh-picker')) cancelPicker();
      if (panel.dataset.choice === 'Blue' || (panel.dataset.choice === 'Red' &&
          (panel.querySelector('[data-choice-target]') || panel.querySelector('[data-template-search]')))) {
        choice = panel.dataset.choice;
      }
      panels.forEach(function (item) { item.hidden = item !== panel; });
      tabs.forEach(function (tab) { tab.setAttribute('aria-pressed', String(tab.dataset.role === role)); });
    }
    function openRole(role) {
      var choices = panels.filter(function (panel) { return panel.dataset.roleName === role; });
      open(choices.find(function (panel) { return panel.dataset.choice === choice; }) || choices[0]);
    }
    tabs.forEach(function (tab) {
      tab.addEventListener('click', function () { openRole(tab.dataset.role); });
    });
    section.querySelectorAll('[data-choice-target]').forEach(function (button) {
      button.addEventListener('click', function () {
        open(panels.find(function (panel) { return panel.dataset.rolePanel === button.dataset.choiceTarget; }));
      });
    });
    function reveal(event) {
      var panel = event.target.closest('[data-role-panel]');
      if (panel) open(panel);
    }
    section.addEventListener('invalid', reveal, true);
    section.addEventListener('fh-reveal', reveal);
    openRole(tabs.length ? tabs[0].dataset.role : panels[0].dataset.roleName);
  });

  form.querySelectorAll('[data-stage-source]').forEach(function (bar) {
    var source = form.querySelector('select[name="f.' + CSS.escape(bar.dataset.stageSource) + '"]');
    var buttons = Array.from(bar.querySelectorAll('[data-stage]'));
    var panels = bar.parentNode.querySelectorAll('[data-stage-panel]');
    function view(name) {
      panels.forEach(function (panel) { panel.hidden = panel.dataset.stagePanel !== name; });
      buttons.forEach(function (button) { button.setAttribute('aria-pressed', String(button.dataset.stage === name)); });
    }
    function markUsed() {
      var used = source ? modeLiteral(source) : bar.dataset.used;
      buttons.forEach(function (button) { button.querySelector('span').hidden = button.dataset.stage !== used; });
      view(buttons.some(function (button) { return button.dataset.stage === used; }) ? used : buttons[0].dataset.stage);
    }
    buttons.forEach(function (button) {
      button.addEventListener('click', function () { view(button.dataset.stage); });
    });
    markUsed();
    if (source) source.addEventListener('change', markUsed);
    form.addEventListener('reset', function () { window.setTimeout(markUsed, 0); });
    bar.parentNode.addEventListener('invalid', function (event) {
      var panel = event.target.closest('[data-stage-panel]');
      if (panel) view(panel.dataset.stagePanel);
    }, true);
  });

  form.querySelectorAll('[data-toggle-grid]').forEach(function (button) {
    var grid = document.getElementById(button.getAttribute('aria-controls'));
    function expand(open) {
      grid.hidden = !open;
      button.setAttribute('aria-expanded', String(open));
    }
    button.addEventListener('click', function () { expand(grid.hidden); });
    grid.addEventListener('invalid', function () { expand(true); }, true);
  });

  /* table controls */
  var tableResetters = [];

  function rowSelectable(row) {
    if (!row || row.hasAttribute('data-add-row-template')) return false;
    if (row.hidden) return false;
    if (row.getAttribute('data-row-disabled') === 'true') return false;
    if (row.getAttribute('aria-disabled') === 'true') return false;
    return true;
  }

  form.querySelectorAll('.cfg-tblwrap').forEach(function (wrap) {
    var table = wrap.querySelector('.cfg-tbl table');
    var removeButton = wrap.querySelector('[data-rm-selected]');
    if (!table || !table.tBodies.length) return;
    var tbody = table.tBodies[0];
    var selected = null;

    function setSelected(row) {
      if (selected && selected !== row) {
        selected.classList.remove('is-selected');
        selected.removeAttribute('aria-selected');
      }
      selected = row || null;
      if (selected) {
        selected.classList.add('is-selected');
        selected.setAttribute('aria-selected', 'true');
      }
      if (removeButton) removeButton.disabled = !selected;
    }

    function toggle(row) {
      if (!rowSelectable(row)) return;
      if (selected === row) setSelected(null);
      else setSelected(row);
    }

    function tableKey() {
      var key = wrap.getAttribute('data-table-key');
      if (key) return key;
      var templateInput = wrap.querySelector('tr[data-add-row-template] input[name^="add."]');
      if (!templateInput) return '';
      var rest = templateInput.getAttribute('name').slice(4);
      var dot = rest.lastIndexOf('.');
      return dot >= 0 ? rest.slice(0, dot) : rest;
    }

    var callsigns = wrap.hasAttribute('data-callsigns');
    if (callsigns) {
      function rename(event) {
        var input = event.target;
        if (!input.matches('[data-callsign]') || input.disabled) return;
        input.readOnly = false;
        input.select();
      }
      tbody.addEventListener('dblclick', rename);
      tbody.addEventListener('keydown', function (event) {
        if (event.key === 'F2' || event.key === 'Enter' && event.target.readOnly) {
          if (!event.target.matches('[data-callsign]')) return;
          event.preventDefault();
          rename(event);
        } else if (event.key === 'Enter' && event.target.matches('input')) {
          event.preventDefault();
          event.target.blur();
        }
      });
      tbody.addEventListener('focusin', function (event) {
        var row = event.target.closest('tr');
        if (rowSelectable(row)) setSelected(row);
      });
      tbody.addEventListener('focusout', function (event) {
        var input = event.target;
        if (!input.matches('[data-callsign]')) return;
        input.value = input.value.trim() || input.defaultValue;
        input.readOnly = true;
        updatePending();
      });
    }
    var stageAdd = wrap.querySelector('[data-stage-add]');
    if (stageAdd) {
      stageAdd.addEventListener('click', function () {
        var rows = tbody.querySelectorAll('tr:not([hidden])');
        var last = rows.length ? rows[rows.length - 1].querySelectorAll('input') : null;
        var row = tbody.insertRow();
        row.tabIndex = 0;
        row.setAttribute('data-added-row', '');
        ['player', 'amount'].forEach(function (key, index) {
          var input = document.createElement('input');
          input.type = 'number';
          input.min = '0';
          input.step = 'any';
          input.required = true;
          input.className = 'cfg-input mono';
          input.name = 'nested.' + tableKey() + '.' + key;
          input.setAttribute('aria-label', table.tHead.rows[0].cells[index].textContent);
          input.value = last ? last[index].valueAsNumber + (index === 0 ? 1 : 0) : 0;
          row.insertCell().appendChild(input);
        });
        setSelected(row);
        row.querySelector('input').focus();
        updatePending();
      });
      tbody.addEventListener('focusin', function (event) { setSelected(event.target.closest('tr')); });
    }

    var search = wrap.querySelector('[data-template-search]');
    if (search) {
      var count = wrap.querySelector('[data-template-count]');
      var templates = Array.from(tbody.querySelectorAll('tr[data-row-index]'), function (row) {
        var cell = row.cells[0];
        return {row: row, input: row.querySelector('input[type="checkbox"]'),
                text: (cell.title + ' ' + cell.firstChild.textContent).toLowerCase()};
      });
      function filterTemplates() {
        var query = search.value.trim().toLowerCase();
        var total = 0;
        var enabled = 0;
        templates.forEach(function (item) {
          item.row.toggleAttribute('data-filtered', !item.text.includes(query));
          if (item.row.hidden) return;
          total += 1;
          if (item.input.checked) enabled += 1;
        });
        if (selected && selected.hasAttribute('data-filtered')) setSelected(null);
        count.textContent = enabled + ' / ' + total + ' ' + count.dataset.templateCount;
      }
      search.addEventListener('input', filterTemplates);
      search.addEventListener('keydown', function (event) { if (event.key === 'Enter') event.preventDefault(); });
      wrap.addEventListener('change', filterTemplates);
      wrap.addEventListener('modechange', filterTemplates);
      tableResetters.push(filterTemplates);
      filterTemplates();
    }
    tableResetters.push(function () { setSelected(null); });
    wrap.addEventListener('modechange', function () {
      if (!rowSelectable(selected)) setSelected(null);
    });

    tbody.addEventListener('click', function (event) {
      if (event.target.closest('input, select, textarea, label, button, a')) return;
      var row = event.target.closest('tr');
      if (!row || row.parentNode !== tbody || !rowSelectable(row)) return;
      setSelected(row);
    });

    tbody.addEventListener('keydown', function (event) {
      if (event.key !== ' ' && event.key !== 'Enter' && event.key !== 'Spacebar') return;
      var row = event.target;
      if (!row || row.tagName !== 'TR' || row.parentNode !== tbody || !rowSelectable(row)) return;
      event.preventDefault();
      toggle(row);
    });

    if (removeButton) {
      removeButton.addEventListener('click', function () {
        if (!selected) return;
        var row = selected;
        if (!rowSelectable(row)) { setSelected(null); return; }
        if (removeButton.dataset.confirm && !window.confirm(removeButton.dataset.confirm)) return;
        var index = row.getAttribute('data-row-index');
        if (index !== null && index !== '') {
          row.hidden = true;
          row.setAttribute('data-removed-row', '');
          var input = document.createElement('input');
          input.type = 'hidden';
          if (stageAdd || callsigns) row.querySelectorAll('input').forEach(function (cell) { cell.disabled = true; });
          input.name = stageAdd || callsigns ? 'nested.' + tableKey() + '.remove' : 'rm.' + tableKey();
          input.value = index;
          input.setAttribute('data-rm-input', '1');
          wrap.appendChild(input);
        } else {
          row.remove();
        }
        setSelected(null);
        if (search) filterTemplates();
        if (refreshEscorts && /^(Blue|Red)CapPlaneEnabled$/.test(tableKey())) refreshEscorts(false);
        updatePending();
      });
    }
  });

  var cancelPicker;
  form.querySelectorAll('[data-add-row]').forEach(function (button) {
    var wrap = button.closest('.cfg-tblwrap');
    var template = wrap.querySelector('tr[data-add-row-template]');
    if (!template) return;
    // Blank template inputs must never be posted.
    var body = template.parentNode;
    template.remove();
    template.hidden = false;
    template.removeAttribute('data-add-row-template');
    template.setAttribute('data-added-row', '');
    template.setAttribute('tabindex', '0');
    if (button.hasAttribute('data-pick-aircraft')) {
      button.addEventListener('click', function () {
        if (cancelPicker) cancelPicker();
        else openAircraftPicker(button, wrap, body, template);
      });
      return;
    }
    button.addEventListener('click', function () {
      var callsigns = wrap.hasAttribute('data-callsigns');
      var selected = callsigns && body.querySelector('.is-selected');
      var row = !callsigns && body.querySelector('[data-added-row]');
      if (!row) row = body.appendChild(template.cloneNode(true));
      if (selected) row.querySelector('select').value = selected.querySelector('select')
        ? selected.querySelector('select').value : selected.cells[0].textContent;
      var first = row.querySelector('input:not([type="hidden"])');
      if (first) first.focus();
      if (wrap === escortWrap) refreshEscorts(false);
      updatePending();
    });
  });

  var modeEra = form.querySelector('select[name="f.Era"], input[name="f.Era"]:not([type="hidden"])');
  var modePvp = form.querySelector('select[name="f.PvP"], input[name="f.PvP"]:not([type="hidden"])');
  var pvpSection = form.querySelector('[data-pvp-only]');
  var pvpLink = pvpSection && form.querySelector('.cfg-nav a[data-nav-section="' + pvpSection.id + '"]');
  var pvpFields = pvpSection && pvpSection.querySelector('fieldset');
  var modeRows = Array.from(form.querySelectorAll('[data-mode-states]'), function (row) {
    var box = row.querySelector('[data-saved-checked]');
    var control = {row: row, box: box, fallback: row.querySelector('input[type="hidden"]'),
                   states: JSON.parse(row.getAttribute('data-mode-states')),
                   checked: box.getAttribute('data-saved-checked') === 'true'};
    box.addEventListener('change', function () { control.checked = box.checked; });
    return control;
  });
  var modeTables = Array.from(form.querySelectorAll('[data-mode-locks]'), function (table) {
    return {table: table, locks: JSON.parse(table.getAttribute('data-mode-locks'))};
  });

  function modeLiteral(input) {
    if (!input) return '';
    return input.type === 'checkbox' ? String(input.checked)
      : input.value.replace(/^(['"])(.*)\1$/, '$2').toLowerCase();
  }

  function refreshCheckboxModes(reset) {
    var pvp = modeLiteral(modePvp);
    if (pvpSection) {
      var hidePvp = pvp !== 'true';
      pvpSection.hidden = hidePvp;
      pvpFields.disabled = hidePvp;
      pvpLink.hidden = hidePvp;
      pvpLink.style.display = hidePvp ? 'none' : '';
    }
    var key = modeLiteral(modeEra) + '|' + pvp;
    modeRows.forEach(function (control) {
      if (reset) control.checked = control.box.getAttribute('data-saved-checked') === 'true';
      var state = control.states[key];
      if (!state) return;
      var row = control.row;
      var removed = row.hasAttribute('data-removed-row');
      row.hidden = state[0] || removed;
      row.toggleAttribute('data-rule-hidden', state[0]);
      row.setAttribute('data-row-disabled', state[1] || state[0] ? 'true' : 'false');
      row.setAttribute('aria-disabled', state[1] || state[0] ? 'true' : 'false');
      control.box.checked = eraChecked(control.box, control.checked) && !state[2];
      control.box.disabled = state[1] || row.hidden;
      control.fallback.disabled = control.box.disabled;
    });
    modeTables.forEach(function (control) {
      if (!(key in control.locks)) return;
      var locked = control.locks[key];
      control.table.querySelectorAll('[data-add-row], input[name^="add."], input[name^="rm."]').forEach(function (input) {
        input.disabled = locked;
      });
    });
    form.querySelectorAll('.cfg-tblwrap').forEach(function (wrap) {
      wrap.dispatchEvent(new Event('modechange'));
    });
  }

  if ((modeRows.length || modeTables.length) && modeEra) {
    modeEra.addEventListener('change', function () { refreshCheckboxModes(false); });
  }
  if ((pvpSection || modeRows.length || modeTables.length) && modePvp) {
    modePvp.addEventListener('change', function () { refreshCheckboxModes(false); });
  }

  /* Evaluate the Config's authored conditions for the current form choices. */
  var ruleSources = new Map();
  var ruleSourceControls = new Map();
  var intendedChecks = new Map(modeRows.map(function (row) { return [row.box, row]; }));
  var liveBooleanChoices = new Map();

  function ruleValue(name, initial) {
    if (!ruleSources.has(name)) {
      var safeName = CSS.escape(name);
      var source = form.querySelector('[name="f.' + safeName + '"]:not([type=hidden]), [data-rule-source="' + safeName + '"]');
      ruleSources.set(name, source);
      if (source) ruleSourceControls.set(source, name);
    }
    var control = ruleSources.get(name);
    if (!control) return initial;
    if (liveBooleanChoices.has(control)) return String(liveBooleanChoices.get(control));
    if (intendedChecks.has(control)) return String(eraChecked(control, intendedChecks.get(control).checked));
    return modeLiteral(control);
  }

  function matchingSource(condition) {
    return condition[0].find(function (source) {
      return condition[1].indexOf(ruleValue(source[0], source[1])) >= 0;
    });
  }

  function conditionMatches(condition) {
    return !!matchingSource(condition);
  }

  function conditionState(rule) {
    var locks = rule.legacy && conditionMatches(rule.legacy) ? [rule.legacy] : rule.locked;
    return {
      visible: rule.visible.every(conditionMatches),
      locked: locks.length !== 0 && locks.every(conditionMatches),
      locks: locks
    };
  }

  function lockReason(state) {
    return state.locks.map(function (condition) {
      var key = matchingSource(condition)[0];
      var source = ruleSources.get(key);
      var label = source && source.closest('[data-field]').querySelector('.cfg-key');
      var values = Array.from(new Set(condition[1]));
      var name = label ? label.textContent.trim() : key;
      var expected = values.length === 1 && {true: labels.on, false: labels.off}[values[0]];
      if (!expected) {
        expected = values.map(function (value) {
          var option = source && source.options && Array.from(source.options).find(function (item) {
            return modeLiteral(item) === value;
          });
          return option ? option.textContent.trim() : value;
        }).join(' ' + labels.or + ' ');
      }
      return message('condition', {label: name, value: expected});
    }).join(' ' + labels.and + ' ');
  }

  function duration(seconds) {
    var total = Math.round(seconds);
    var parts = [];
    if (total >= 3600) parts.push(Math.floor(total / 3600) + 'h');
    if (total % 3600 >= 60) parts.push(Math.floor(total % 3600 / 60) + 'm');
    if (total % 60 || !parts.length) parts.push(total % 60 + 's');
    return parts.join(' ');
  }

  /* Time bases are seconds or another setting key in this Config. */
  var timePreviews = Array.from(form.querySelectorAll('[data-time-preview]'), function (note) {
    var input = note.closest('label').querySelector('input');
    var rule = JSON.parse(note.getAttribute('data-time-rule'));
    function parseTimes(spec) {
      return spec.split('|').map(function (item) {
        var pair = item.split(':');
        var source = (pair[1] || '').trim();
        if (source && !Number.isFinite(Number(source))) {
          ruleValue(source, '');
          var ref = ruleSources.get(source);
          if (ref) ref.addEventListener('input', refresh);
        }
        return {label: pair[0].trim(), source: source};
      });
    }
    var side = parseTimes(note.getAttribute('data-time-preview'));
    var shared = rule && parseTimes(note.getAttribute('data-time-shared'));
    function refresh() {
      var times = rule && conditionState(rule).visible ? shared : side;
      var rendered = [];
      for (var item of times) {
        var value = Number.isFinite(Number(item.source)) ? item.source : ruleValue(item.source, '');
        var seconds = Number(value) * input.valueAsNumber;
        if (!item.label || !value || !Number.isFinite(seconds) || seconds < 0) {
          note.textContent = '';
          return;
        }
        rendered.push(item.label + ' ' + duration(seconds));
      }
      note.textContent = rendered.join(' • ');
    }
    input.addEventListener('input', refresh);
    input.addEventListener('change', refresh);
    return refresh;
  });

  var liveFields = Array.from(form.querySelectorAll('[data-live-field]'), function (field) {
    var control = field.querySelector('[data-live-boolean]');
    if (control) liveBooleanChoices.set(control, control.getAttribute('data-saved-checked') === 'true');
    return {field: field, group: field.querySelector('fieldset.cfg-control'),
            note: field.querySelector('[data-lock-note]'), help: field.querySelector('[data-inline-help]'),
            control: control, rule: JSON.parse(field.getAttribute('data-live-field'))};
  });
  var liveRows = Array.from(form.querySelectorAll('[data-live-row]'), function (row) {
    return {row: row, controls: row.querySelectorAll('input, select, textarea'),
            rule: JSON.parse(row.getAttribute('data-live-row'))};
  });
  // Keep the table editable when only individual rows are locked.
  var rowLockNotes = new Map();
  var checkboxLocks = Array.from(form.querySelectorAll('[data-row-lock]'), function (row) {
    return {row: row, rule: JSON.parse(row.dataset.rowLock)};
  });
  liveRows.concat(checkboxLocks).forEach(function (item) {
    if (!item.rule.locked.length) return;
    var field = item.row.closest('[data-field]');
    if (!rowLockNotes.has(field)) {
      var note = document.createElement('span');
      note.className = 'cfg-hint';
      note.setAttribute('data-row-lock-note', '');
      field.querySelector('.cfg-label').appendChild(note);
      rowLockNotes.set(field, {note: note, rows: []});
    }
    item.originalTitle = item.row.cells[0].title;
    rowLockNotes.get(field).rows.push(item);
  });

  function refreshRowLockNotes(group, field) {
    var conditions = new Set();
    var locked = field.querySelector('fieldset.cfg-control:disabled');
    group.rows.forEach(function (item) {
      var state = conditionState(item.rule);
      var reason = !locked && !item.row.hidden && state.locked ? lockReason(state) : '';
      if (reason) {
        conditions.add(reason);
        item.row.title = message('locked', {reason: reason});
      } else {
        item.row.removeAttribute('title');
      }
      item.row.cells[0].title = [item.originalTitle, item.row.title].filter(Boolean).join('\n');
    });
    group.note.hidden = !conditions.size;
    group.note.textContent = conditions.size ? message('someLocked', {reason: Array.from(conditions).join('; ')}) : '';
  }

  var liveCells = Array.from(form.querySelectorAll('[data-live-cell]'), function (cell) {
    return {row: cell.closest('tr'), input: cell.querySelector('input'), note: cell.querySelector('[data-live-unavailable]'),
            rules: JSON.parse(cell.getAttribute('data-live-cell'))};
  });

  var aircraftLists = [];
  function equipmentTabs(nav) {
    var tabs = nav.querySelectorAll('[data-equipment-tab]');
    var panels = Array.from(nav.closest('section').querySelectorAll('[data-equipment-panel]'));
    var title = nav.querySelector('[data-equipment-title]');
    var selected = tabs[0].dataset.equipmentTab;
    var side = 'Blue';
    var restriction = 'era';

    function coalition(key) {
      if (key === 'allowedPlanesModern' || key.startsWith('allowedPlanesBlue')) return 'Blue';
      if (key.startsWith('allowedPlanesRed')) return 'Red';
      return '';
    }

    function refresh() {
      var pvp = ruleValue('PvP', 'false') === 'true';
      var era = ruleValue('Era', '');
      var name = {coldwar: 'Cold War', gulfwar: 'Gulf War', modern: 'Modern', vietnam: 'Vietnam'}[era] || era;
      var keys = panels.filter(function (panel) {
        var field = panel.querySelector('[data-field]');
        return field && !field.hidden;
      }).map(function (panel) { return panel.dataset.equipmentKey; });
      var split = pvp && ruleValue('PvPSeparateAircraftLists', 'false') === 'true'
        && keys.some(function (key) { return coalition(key) === 'Blue'; })
        && keys.some(function (key) { return coalition(key) === 'Red'; });
      var both = keys.includes('ForbiddWeaponsInAllEra')
        && (keys.includes('restrictedWeapons') || keys.includes('restrictedWeaponsVietnam'));
      if (pvp && selected === 'Locations') selected = 'Aircraft';
      tabs.forEach(function (tab) {
        if (tab.dataset.equipmentTab === 'Locations') {
          tab.disabled = pvp;
          tab.textContent = labels.locations + (pvp ? ' (PvE)' : '');
        }
        tab.setAttribute('aria-pressed', String(tab.dataset.equipmentTab === selected));
      });
      title.hidden = selected !== 'Aircraft';
      title.textContent = (name ? name + ' · ' : '') + (!pvp ? 'PvE' : split ? 'PvP' : 'PvP · ' + labels.shared);
      nav.querySelectorAll('[data-equipment-side]').forEach(function (button) {
        button.hidden = selected !== 'Aircraft' || !split;
        button.setAttribute('aria-pressed', String(side === button.dataset.equipmentSide));
      });
      nav.querySelectorAll('[data-restriction]').forEach(function (button) {
        button.hidden = selected !== 'Restrictions' || !both;
        button.setAttribute('aria-pressed', String(restriction === button.dataset.restriction));
        if (button.dataset.restriction === 'era') {
          button.textContent = keys.includes('restrictedWeaponsVietnam') ? 'Vietnam' : 'Cold War / Gulf War';
        }
      });
      panels.forEach(function (panel) {
        var key = panel.dataset.equipmentKey;
        panel.hidden = panel.dataset.equipmentPanel !== selected
          || (selected === 'Aircraft' && split && !!coalition(key) && coalition(key) !== side)
          || (selected === 'Restrictions' && both && (key === 'ForbiddWeaponsInAllEra') !== (restriction === 'all'));
      });
    }

    function reveal(event) {
      var panel = event.target.closest('[data-equipment-panel]');
      if (!panel) return;
      selected = panel.dataset.equipmentPanel;
      side = coalition(panel.dataset.equipmentKey) || side;
      restriction = panel.dataset.equipmentKey === 'ForbiddWeaponsInAllEra' ? 'all' : 'era';
      refresh();
    }
    nav.closest('section').addEventListener('fh-reveal', reveal);
    nav.closest('section').addEventListener('invalid', reveal, true);
    nav.addEventListener('click', function (event) {
      var button = event.target.closest('button');
      if (!button) return;
      selected = button.dataset.equipmentTab || selected;
      side = button.dataset.equipmentSide || side;
      restriction = button.dataset.restriction || restriction;
      refresh();
    });
    return refresh;
  }

  function escortEditor(wrap) {
    var table = wrap.querySelector('table');
    var columns = JSON.parse(wrap.dataset.escorts);
    var initialEra = ruleValue('Era', '');
    var sources = new Map(Array.from(form.querySelectorAll('[data-rule-source]'), function (box) {
      return [box.dataset.ruleSource, box];
    }));
    var lists = new Map(Array.from(form.querySelectorAll('[data-list-key]'), function (list) {
      return [list.dataset.listKey, list];
    }));
    columns.forEach(function (column) {
      column.options.forEach(function (item) { item.box = sources.get(column.source + '.' + item.id); });
    });
    wrap.addEventListener('change', function (event) {
      if (event.target.matches('select')) event.target.dataset.manual = event.target.value;
    });

    function refresh(reset) {
      var eraChanged = initialEra !== ruleValue('Era', '');
      var locked = wrap.closest('fieldset:disabled');
      var rows = Array.from(table.tBodies[0].rows);
      var editable = new Set();
      columns.forEach(function (column) {
        var visible = !column.rule.visible || conditionState(column.rule).visible;
        table.tHead.rows[0].cells[column.index].hidden = !visible;
        var active = null;
        column.lists.forEach(function (key) {
          var list = lists.get(key);
          if (!list || list.closest('[data-field]').hidden) return;
          if (!active) active = new Set();
          list.querySelectorAll('[data-list="active"] [data-value]').forEach(function (item) {
            active.add(item.dataset.value);
          });
        });
        var enabled = column.options.filter(function (item) {
          return item.box && item.box.checked && !item.box.closest('[data-removed-row]');
        });
        var preferred = enabled.find(function (item) {
          return item.preferred && conditionState(item.preferred).visible;
        }) || enabled[0];
        var labels = new Map();
        enabled.forEach(function (item) { labels.set(item.label, (labels.get(item.label) || 0) + 1); });
        var options = document.createDocumentFragment();
        enabled.forEach(function (item) {
          var text = labels.get(item.label) > 1 ? item.label + ' — ' + item.id : item.label;
          options.appendChild(new Option(text, item.id));
        });
        if (!preferred) options.appendChild(new Option('Dynamic', ''));
        rows.forEach(function (row) {
          var cell = row.cells[column.index];
          var select = cell.querySelector('select');
          var added = row.hasAttribute('data-added-row');
          var aircraft = added ? row.querySelector('input').value.trim() : row.dataset.aircraft;
          var admits = visible && (!active || active.has(aircraft));
          if (admits) editable.add(row);
          cell.hidden = !visible;
          select.disabled = !admits;
          if (reset) delete select.dataset.manual;
          var stored = select.dataset.savedTemplate;
          var value = select.dataset.manual || stored;
          select.replaceChildren(options.cloneNode(true));
          if (!enabled.some(function (item) { return item.id === value; })) {
            if (admits && !locked && preferred && (eraChanged || added)) value = preferred.id;
            else if (value || preferred) select.add(new Option(value ? 'Unavailable: ' + value : 'Dynamic', value));
          }
          select.value = value;
        });
      });
      rows.forEach(function (row) {
        var disabled = !editable.has(row);
        row.setAttribute('aria-disabled', String(disabled && !row.hasAttribute('data-added-row')));
        row.cells[1].querySelectorAll('input').forEach(function (input) { input.disabled = disabled; });
      });
      wrap.dispatchEvent(new Event('modechange'));
    }
    wrap.addEventListener('input', function (event) {
      if (event.target.name === 'escort.new.key') refresh(false);
    });
    return refresh;
  }

  var escortWrap = form.querySelector('[data-escorts]');
  var refreshEscorts = escortWrap && escortEditor(escortWrap);
  var equipmentNav = form.querySelector('[data-equipment-nav]');
  var refreshEquipment = equipmentNav && equipmentTabs(equipmentNav);

  // Share one display preference until the era, Allow Mods or the Config changes.
  var modSwitches = form.querySelectorAll('[data-weapon-mods]');
  var allowMods = form.querySelector('[name="f.AllowMods"]:not([type=hidden])');
  var modDefault, showMods, modRefresh = [];
  function setShowMods(show) {
    modSwitches.forEach(function (box) { box.checked = show; });
    if (showMods === show) return;
    showMods = show;
    modRefresh.forEach(function (refresh) { refresh(); });
  }
  modSwitches.forEach(function (box) {
    box.addEventListener('change', function (event) {
      event.stopPropagation();
      setShowMods(box.checked);
    });
  });

  function refreshLiveRules(reset) {
    if (reset) {
      liveBooleanChoices.forEach(function (value, input) {
        liveBooleanChoices.set(input, input.getAttribute('data-saved-checked') === 'true');
      });
    }
    timePreviews.forEach(function (refresh) { refresh(); });
    liveFields.forEach(function (item) {
      var result = conditionState(item.rule);
      item.field.hidden = !result.visible;
      item.field.style.display = result.visible ? '' : 'none';
      item.group.disabled = !result.visible || result.locked;
      if (item.note) {
        item.note.hidden = !result.locked;
        item.note.lastElementChild.textContent = result.locked ? message('while', {reason: lockReason(result)}) : '';
        if (item.help) item.help.hidden = result.locked;
      }
      if (item.control) {
        var forced = result.locked && (item.rule.value === 'true' || item.rule.value === 'false');
        item.control.checked = forced ? item.rule.value === 'true' : liveBooleanChoices.get(item.control);
      }
    });
    liveRows.forEach(function (item) {
      var result = conditionState(item.rule);
      var unavailable = result.locked || !result.visible;
      item.row.hidden = !result.visible || item.row.hasAttribute('data-removed-row');
      item.row.toggleAttribute('data-rule-hidden', !result.visible);
      item.row.toggleAttribute('data-row-disabled', unavailable);
      item.row.setAttribute('aria-disabled', String(unavailable));
      item.controls.forEach(function (input) { input.disabled = unavailable; });
    });
    rowLockNotes.forEach(refreshRowLockNotes);
    liveCells.forEach(function (item) {
      var states = item.rules.map(conditionState);
      var visible = states.every(function (state) { return state.visible; });
      item.note.hidden = visible;
      item.input.hidden = !visible;
      item.input.disabled = !visible || item.row.hidden || item.row.hasAttribute('data-row-disabled')
        || states.some(function (state) { return state.locked; });
    });
    if (refreshEquipment) refreshEquipment();
    if (modSwitches.length) {
      var allowed = modeLiteral(allowMods) === 'true' && !allowMods.matches(':disabled');
      if (reset || modDefault !== allowed) {
        modDefault = allowed;
        setShowMods(allowed);
      }
    }
    aircraftLists.forEach(function (refresh) { refresh(); });
    if (refreshEscorts) refreshEscorts(reset);
  }

  if (refreshEquipment || modSwitches.length || liveFields.length || liveRows.length || rowLockNotes.size || liveCells.length || timePreviews.length) {
    refreshLiveRules(false);
    form.addEventListener('change', function (event) {
      var input = event.target;
      if (liveBooleanChoices.has(input)) liveBooleanChoices.set(input, input.checked);
      if (input === modeEra) modDefault = undefined;
      if (input === allowMods || input === modeEra || ruleSourceControls.has(input)) refreshLiveRules(false);
    });
  }

  function refreshEraRows(reset) {
    activeEraDefault = eraSelect && eraApply && eraApply.checked && !eraApply.disabled
      ? eraSelect.value : '';
    eraRows.forEach(function (row, input) {
      if (reset) {
        row.manual = null;
        if (row.override) row.override.remove();
        row.override = null;
      }
      var mode = intendedChecks.get(input);
      if (!mode || !mode.states[modeLiteral(modeEra) + '|' + modeLiteral(modePvp)]) {
        input.checked = eraChecked(input, row.saved);
      }
    });
    refreshCheckboxModes(false);
    refreshLiveRules(false);
  }

  if (eraRows.size) {
    form.addEventListener('change', function (event) {
      var input = event.target;
      var row = eraRows.get(input);
      if (row) {
        row.manual = input.checked;
        if (!row.override) {
          row.override = document.createElement('input');
          row.override.type = 'hidden';
          row.override.name = 'era_override';
          row.override.value = JSON.stringify(JSON.parse(input.getAttribute('data-era-identity')));
          form.appendChild(row.override);
        }
      }
      if (row || input === eraSelect || input.name === 'era_defaults') refreshEraRows(false);
    });
  }

  /* string-list editor (.cfg-list): two panes of selectable ids, hidden ops on save */
  function listHidden(field, key, name, value) {
    var input = document.createElement('input');
    input.type = 'hidden';
    input.name = name;
    input.value = value;
    input.setAttribute('data-bucket-op', '1');
    input.setAttribute('data-list-op-key', key);
    field.querySelector('.cfg-control').appendChild(input);
    return input;
  }

  // Aircraft aliases mirror the desktop search. Membership still comes from the Config.
  var aircraftAliases = new Map([
    ['FA-18C_HORNET F/A-18C', 'Hornet|F/A-18'], ['FA-18E FA-18F F/A-18E F/A-18F', 'Super Hornet|F/A-18'],
    ['HERCULES C-130 C-130J-30', 'Hercules|C-130'], ['A-10A A-10C A-10C_2', 'Warthog|Thunderbolt II'],
    ['AV8BNA', 'Harrier|AV-8B'], ['KA-50 KA-50_3', 'Black Shark'], ['UH-1H', 'Huey'],
    ['OH58D OH-58D', 'Kiowa|OH-58'], ['M-2000C', 'Mirage 2000'], ['AJS37', 'Viggen'], ['JF-17', 'Thunder'],
    ['A-4E-C', 'Skyhawk'], ['A-7E-CORSAIR-II', 'Corsair II'], ['F-100D', 'Super Sabre'], ['MV-22B', 'Osprey'],
    ['J-11A SU-27 SU-33', 'Flanker'], ['SU-25 SU-25T', 'Frogfoot'], ['MIG-19P', 'Farmer'], ['YAK-52', 'Yak']
  ].flatMap(function (entry) {
    return entry[0].split(' ').map(function (id) { return [id, entry[1]]; });
  }));
  var aircraftFamilies = {
    'AH-64': 'Apache', 'CH-47': 'Chinook', 'F-14': 'Tomcat', 'F-15': 'Eagle',
    'F-16': 'Viper|Fighting Falcon|F-16', 'F-4E': 'Phantom II', 'MIG-21': 'Fishbed', 'MIG-29': 'Fulcrum',
    'F4U-': 'Corsair', 'F-5E': 'Tiger II', 'F-86': 'Sabre', 'MIG-15': 'Fagot', 'L-39': 'Albatros',
    'P-51': 'Mustang', 'P-47': 'Thunderbolt|Jug', 'BF-109': 'Messerschmitt', 'FW-190': 'Focke-Wulf',
    'MI-24': 'Hind', 'MI-8': 'Hip', 'SA342': 'Gazelle'
  };

  function aircraftNames(id) {
    if (id === 'MIG-29 FULCRUM') return 'Fulcrum|MiG-29A|MiG-29A Fulcrum';
    var names = aircraftAliases.get(id);
    if (!names) {
      var family = Object.keys(aircraftFamilies).find(function (prefix) { return id.startsWith(prefix); });
      names = aircraftFamilies[family] || '';
    }
    return names;
  }

  function aircraftTerms(id) {
    return (id + '|' + aircraftNames(id)).toUpperCase().replace(/[^\p{L}\p{N}|]/gu, '');
  }

  // Build one searchable entry for each actual choice. The original DCS ID
  // remains the membership key and is the only value used for edits.
  var weaponData = metadata ? JSON.parse(metadata.dataset.index) : {};
  var modIds = new Set(metadata && metadata.dataset.mods ? JSON.parse(metadata.dataset.mods) : []);
  function markMod(parent, id) {
    if (!modIds.has(id)) return;
    var badge = document.createElement('span');
    badge.className = 'cfg-badge warn';
    badge.setAttribute('data-mod-badge', '');
    badge.textContent = labels.modBadge;
    parent.appendChild(badge);
  }
  function showHiddenMods(note, count) {
    note.hidden = !count;
    note.textContent = count ? message('hiddenMods', {n: count}) : '';
  }
  var weaponIndex = new Map();
  function normalizedWeapon(text) {
    return text.toUpperCase().replace(/[^\p{L}\p{N}]/gu, '');
  }
  // Family names belong to weapon searches, not the individual aircraft picker.
  var carrierAliases = {
    'F-4E-45MC': 'F4|F4E|PHANTOM', 'F-104G': 'F104|STARFIGHTER', 'F-100D': 'F100', F111C: 'F111|AARDVARK',
    'F-15C': 'F15', 'F-15ESE': 'F15|F15E|MUDHEN|STRIKEEAGLE', 'F-15EX': 'F15|EAGLEII',
    'F-16C_50': 'F16C|F16CBLOCK50', 'F-16V': 'POBIT|F16VPOBIT', 'F-22A': 'F22|RAPTOR',
    'A-29B': 'A29|SUPERTUCANO', JAS39GRIPEN: 'JAS39|GRIPEN', 'BRONCO-OV-10A': 'BRONCO|OV10|OV10A',
    'AH-6L': 'AH6|LITTLEBIRD', 'AH-6': 'LITTLEBIRD', 'OH-6A': 'OH6|CAYUSE|LOACH',
    'UH-60L': 'UH60|BLACKHAWK', 'UH-60': 'BLACKHAWK', 'SU-30SM': 'SU30|FLANKERC', 'SU-30': 'FLANKERC',
    'FA-18C_HORNET': 'F18|F18C|FA18C', 'A-4E-C': 'A4|A4E', 'A-7E-CORSAIR-II': 'A7|A7E',
    'A-10A': 'A10', 'A-10C': 'A10', 'A-10C_2': 'A10|A10C|A10CII', AV8BNA: 'AV8|HARRIERB',
    EUROFIGHTER: 'TYPHOON|EF2000|EUROFIGHTERTYPHOON', SYN_TYPHOONFGR4: 'EUROFIGHTER|TYPHOON|EF2000|EUROFIGHTERTYPHOON',
    'JF-17': 'DRAGON', 'M-2000C': 'M2000|MIRAGE|MIRAGE2000C', M2000D: 'MIRAGE|MIRAGE2000D',
    'MI-28NE': 'MI28|HAVOC', 'J-11A': 'J11|FLANKERL', 'SU-33': 'SEAFLANKER', 'MIG-19P': 'MIG19',
    'MIG-21BIS': 'MIG21', 'KA-50': 'SHARK', 'KA-50_3': 'SHARK', 'MI-24P': 'MI24', 'MI-8MT': 'MI8',
    'AH-64D_BLK_II': 'AH64|AH64D', 'CH-47FBL1': 'CH47|CH47F', 'MV-22B': 'V22|MV22',
    'C-130J-30': 'C130J|HERC|SUPERHERCULES', MOSQUITOFBMKVI: 'MOSQUITO', 'BF-109K-4': 'BF109'
  };
  var carrierFamilies = {
    'F-14A': 'F14|F14A', 'F-14B': 'F14|F14B', 'F-5E': 'F5|F5E|TIGER', 'F-86': 'F86|F86F',
    'MIG-15': 'MIG15', 'MIG-29': 'MIG29', 'MIRAGE-F1': 'MIRAGE|MIRAGEF1', 'L-39': 'L39|MAYA',
    'C-101': 'C101|AVIOJET', SA342: 'SA342', 'MB-339': 'MB339', 'P-47': 'P47|P47D', 'P-51': 'P51|P51D',
    SPITFIRE: 'SPITFIRE', 'F4U-': 'F4U', 'FW-190': 'FW190'
  };
  var carriers = new Map(), planeTerms = new Set(), rocketPods = new Map();
  function carrierTerms(name) {
    if (!carriers.has(name)) {
      var id = name.toUpperCase();
      var family = Object.keys(carrierFamilies).find(function (prefix) { return id.startsWith(prefix); });
      var terms = (aircraftTerms(id) + '|' + (carrierAliases[id] || carrierFamilies[family] || '')).split('|').filter(Boolean);
      terms.forEach(function (term) { planeTerms.add(term); });
      carriers.set(name, terms.join('|'));
    }
    return carriers.get(name);
  }
  function carrierIndex(names) { return '|' + names.map(carrierTerms).join('|') + '|'; }
  Object.values(weaponData).forEach(function (data) {
    data[1].forEach(carrierTerms);
    if (!data[2]?.nurs) return;
    var pod = data[0][0].match(/^(.+?) pod/i);
    if (!pod) return;
    var key = normalizedWeapon(pod[1]);
    rocketPods.set(key, (rocketPods.get(key) || '') + carrierIndex(data[2].nurs));
  });
  function weaponEntry(id) {
    if (weaponIndex.has(id)) return weaponIndex.get(id);
    var data = Object.hasOwn(weaponData, id) ? weaponData[id] : [[], []];
    var label = data[0][0] || (id.startsWith('weapons.') ? id.replace(/^weapons\.[^.]+\./, '').replace(/_/g, ' ') : id);
    var names = [label].concat(data[0].slice(1)).map(normalizedWeapon);
    var mounts = Object.create(null);
    Object.entries(data[2] || {}).forEach(function (pair) { mounts[pair[0]] = carrierIndex(pair[1]); });
    var entry = { label: label, sort: label.toUpperCase(), id: id.toUpperCase(),
      aircraft: carrierIndex(data[1]), mounts: mounts,
      normalized: normalizedWeapon(id), names: '|' + names.join('|') + '|' };
    weaponIndex.set(id, entry);
    return entry;
  }
  function weaponOrder(a, b) {
    var x = weaponEntry(a).sort, y = weaponEntry(b).sort;
    return x === y ? (a === b ? 0 : a < b ? -1 : 1) : x < y ? -1 : 1;
  }
  function storeFamily(word) {
    if (/^ROCKETS?$/.test(word)) return 'nurs';
    if (/^(FUEL|DROP)?TANKS?$/.test(word)) return 'droptanks';
    if (/^(ADAPTER|RACK)S?$/.test(word)) return 'adapters';
    if (/^TORPEDO(ES)?$/.test(word)) return 'torpedoes';
    var match = word.match(/^(BOMB|MISSILE|CONTAINER|GUNMOUNT|SHELL)S?$/);
    return match && match[1].toLowerCase() + 's';
  }
  function weaponQuery(text, type) {
    var term = text.trim().toUpperCase(), word = normalizedWeapon(term);
    var role = /^(ASM|ANTISHIP(MISSILES?)?)$/.test(word) ? '|ASM|' :
      /^(ARM|ANTIRADAR|ANTIRADIATION(MISSILES?)?)$/.test(word) ? '|ARM|' : '';
    // Resolve the longest aircraft name once, at either end of the search.
    var plane = planeTerms.has(word) ? word : '', store = '', qualifier = word;
    var parts = term.split(/\s+/).map(normalizedWeapon);
    var family = storeFamily(parts.at(-1)) || storeFamily(parts[0]);
    if (family) qualifier = (storeFamily(parts.at(-1)) ? parts.slice(0, -1) : parts.slice(1)).join('');
    var split = 0;
    for (var i = 0; i < parts.length - 1; i++) {
      split += parts[i].length;
      var left = word.slice(0, split), right = word.slice(split);
      if (left.length > plane.length && planeTerms.has(left)) { plane = left; store = right; }
      if (right.length > plane.length && planeTerms.has(right)) { plane = right; store = left; }
    }
    if (storeFamily(store)) { family = storeFamily(store); store = ''; }
    if (store === 'PODS' || store === 'GUNPODS') store = store.slice(0, -1);
    var carrier = plane && '|' + plane + '|';
    var wrongPod = rocketPods.has(store) && !rocketPods.get(store).includes(carrier);
    var designation = /^(BLU|CBU)(\d|$)/.test(store);
    return function (id) {
      var entry = weaponEntry(id);
      if (type && !entry.id.startsWith(type)) return false;
      function matches(value) { return entry.normalized.includes(value) || entry.names.includes(value); }
      if (family && !store) {
        // A shared rack can carry different weapon types on different aircraft.
        var supported = id.startsWith('weapons.' + family + '.') ? entry.aircraft : entry.mounts[family];
        if (supported && (supported.includes(carrier || qualifier) || (!carrier && matches(qualifier)))) return true;
        if (carrier || !qualifier) return false;
      }
      if (carrier) {
        if (!wrongPod && entry.aircraft.includes(carrier) &&
            (!store || (designation ? entry.names.includes('|' + store) : matches(store)))) return true;
        return !!store && (matches(word) || entry.aircraft.includes(word));
      }
      if (role) return entry.names.includes(role);
      return entry.id.includes(term) || entry.sort.includes(term) ||
        (!!word && (matches(word) || entry.aircraft.includes(word)));
    };
  }
  form.querySelectorAll('[data-weapon-type]').forEach(function (select) {
    select.add(new Option(labels.allTypes, '', true, true));
    ['bombs', 'containers', 'missiles', 'droptanks', 'nurs', 'adapters', 'gunmounts', 'shells', 'torpedoes']
      .forEach(function (type) { select.add(new Option(labels[type], 'WEAPONS.' + type.toUpperCase() + '.')); });
  });

  // Match weaponcatalog._ID_RE. A full ID can also be the prefix of a different store.
  function isWeaponId(value) {
    return /^weapons\.[a-z0-9_]+\.\S+(?: +\S+)*$/.test(value);
  }

  // A native datalist filters by the literal option value, hiding alias matches.
  var weaponChoices;
  function weaponSuggestions(input, container, type, choose) {
    var results = container.querySelector('[data-weapon-suggestions]');
    var add = container.querySelector('[data-location-add]');
    var hiddenMods = input.parentElement.querySelector('[data-mod-count]');
    function refresh() {
      hide();
      var value = input.value.trim();
      if (!value && !(type && type.value)) return;
      if (!weaponChoices) {
        var ids = new Set();
        form.querySelectorAll('#location-weapons option, [data-weapon] [data-value]').forEach(function (item) {
          ids.add(item.dataset.value || item.value);
        });
        weaponChoices = Array.from(ids).sort(weaponOrder);
      }
      if (!showMods && modIds.has(value)) {
        showHiddenMods(hiddenMods, 1);
        return;
      }
      if (weaponChoices.includes(value)) {
        if (add) add.disabled = false;
        return;
      }
      var matches = weaponQuery(value, '');
      var found = false, hidden = 0;
      weaponChoices.forEach(function (id) {
        if (!matches(id)) return;
        found = true;
        if (type && type.value && !weaponEntry(id).id.startsWith(type.value)) return;
        if (!showMods && modIds.has(id)) { hidden++; return; }
        var option = document.createElement('button');
        option.type = 'button';
        option.className = 'btn';
        option.value = id;
        option.textContent = weaponEntry(id).label + ' · ' + id;
        markMod(option, id);
        results.appendChild(option);
      });
      showHiddenMods(hiddenMods, hidden);
      results.hidden = !results.childElementCount;
      if (add) add.disabled = !value || (found && !isWeaponId(value));
    }
    function hide() {
      showHiddenMods(hiddenMods, 0);
      results.hidden = true;
      results.replaceChildren();
      if (add) add.disabled = true;
    }
    results.addEventListener('click', function (event) {
      var option = event.target.closest('button');
      if (!option) return;
      input.value = option.value;
      hide();
      if (add) add.disabled = false;
      choose();
      input.focus();
    });
    results.addEventListener('keydown', function (event) {
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        event.preventDefault();
        var target = event.key === 'ArrowDown' ? event.target.nextElementSibling : event.target.previousElementSibling;
        (target || input).focus();
      } else if (event.key === 'Escape') {
        input.focus();
      }
    });
    input.addEventListener('input', refresh);
    modRefresh.push(function () {
      if (input.value || type?.value) input.dispatchEvent(new Event('input'));
    });
    if (type) type.addEventListener('change', refresh);
    input.addEventListener('keydown', function (event) {
      if (results.hidden || (event.key === 'Enter' && isWeaponId(input.value.trim()))) return;
      if (event.key === 'Escape' && type) {
        input.value = '';
        hide();
      }
      if (event.key === 'ArrowDown' || event.key === 'Enter') {
        event.preventDefault();
        event.stopImmediatePropagation();
        if (event.key === 'Enter' && results.childElementCount === 1) results.firstChild.click();
        else results.firstChild.focus();
      }
    });
    return hide;
  }

  var listRestorers = [];

  form.querySelectorAll('[data-locations]').forEach(function (picker) {
    var field = picker.closest('[data-field]');
    var catalog = JSON.parse(picker.dataset.catalog);
    var original = JSON.parse(picker.dataset.rules);
    var mission = picker.querySelector('[data-location-mission]');
    var weapon = picker.querySelector('[data-location-weapon]');
    var warehouses = picker.querySelector('[data-warehouses]');
    var selected = picker.querySelector('[data-location-selected]');
    var saved = picker.querySelector('[data-location-saved]');
    var apply = picker.querySelector('[data-location-apply]');
    var summary = picker.querySelector('[data-location-summary]');
    var picked = new Set();
    var edits = new Map();

    function button(container, label, action) {
      var element = document.createElement('button');
      element.type = 'button';
      element.className = 'btn';
      element.textContent = label;
      element.addEventListener('click', action);
      container.appendChild(element);
      return element;
    }
    function rules() {
      var result = new Map(Object.entries(original[mission.value] || {}));
      edits.forEach(function (change) {
        if (change[0] === mission.value) result.set(change[1], change[2]);
      });
      return result;
    }
    function names() {
      return Array.from(warehouses.querySelectorAll('input:checked'), function (box) { return box.value; }).sort();
    }
    function same(left, right) {
      return left.length === right.length && left.every(function (name) { return right.includes(name); });
    }
    function describe() {
      var current = rules();
      var locations = names();
      var changes = 0;
      var replaces = false;
      var warnings = new Set();
      picked.forEach(function (id) {
        var before = current.get(id) || [];
        if (!same(before, locations)) {
          changes += 1;
          if (before.length) replaces = true;
        }
        var restrictions = form.querySelectorAll('[data-equipment-panel="Restrictions"] [data-list="active"]');
        restrictions.forEach(function (pane) {
          if (!pane.closest('[data-field]').hidden && pane.querySelector('[data-value="' + CSS.escape(id) + '"]')) {
            warnings.add(message('restricted', {id: id}));
          }
        });
      });
      apply.disabled = !changes || !locations.length;
      summary.textContent = message('selected', {n: picked.size}) + ' · ' + message('warehouses', {n: locations.length})
        + (replaces && locations.length ? '. ' + labels.replace : '')
        + (warnings.size ? ' · ' + Array.from(warnings).join(' ') : '');
    }
    function showSelection() {
      selected.replaceChildren();
      picked.forEach(function (id) {
        button(selected, weaponEntry(id).label + ' ×', function () { picked.delete(id); showSelection(); }).title = id;
      });
      describe();
    }
    function select(names) {
      warehouses.querySelectorAll('input').forEach(function (box) { box.checked = names.includes(box.value); });
      showSelection();
    }
    function clear() {
      picked.clear();
      weapon.value = '';
      hideWeapons();
      select([]);
    }
    function showRules() {
      saved.replaceChildren();
      rules().forEach(function (allowed, id) {
        if (!allowed.length) return;
        var row = document.createElement('div');
        row.className = 'cfg-switches';
        var edit = button(row, weaponEntry(id).label, function () {
          picked.clear();
          picked.add(id);
          select(allowed);
        });
        edit.title = id;
        edit.setAttribute('data-location-edit', '');
        var label = document.createElement('span');
        label.className = 'cfg-hint';
        label.textContent = allowed.join(', ');
        row.appendChild(label);
        button(row, labels.remove, function () {
          picked.delete(id);
          stage(id, []);
          sync();
        }).setAttribute('data-location-remove', '');
        saved.appendChild(row);
      });
      if (!saved.childElementCount) saved.textContent = labels.noRules;
    }
    function stage(id, allowed) {
      var key = JSON.stringify([mission.value, id]);
      var before = original[mission.value] || {};
      if (same(Object.hasOwn(before, id) ? before[id] : [], allowed)) edits.delete(key);
      else edits.set(key, [mission.value, id, allowed]);
    }
    function sync() {
      field.querySelectorAll('input[name="location"]').forEach(function (input) { input.remove(); });
      edits.forEach(function (change) { listHidden(field, 'location', 'location', JSON.stringify(change)); });
      showRules();
      showSelection();
      updatePending();
    }
    function loadMission() {
      warehouses.replaceChildren();
      catalog[mission.value].forEach(function (name) {
        var label = document.createElement('label');
        label.className = 'cfg-chk';
        var input = document.createElement('input');
        input.type = 'checkbox';
        input.value = name;
        label.append(input, name);
        warehouses.appendChild(label);
      });
      clear();
      showRules();
    }
    function add() {
      if (!weapon.value.trim() || picker.querySelector('[data-location-add]').disabled) return;
      picked.add(weapon.value.trim());
      weapon.value = '';
      hideWeapons();
      showSelection();
    }
    var hideWeapons = weaponSuggestions(weapon, picker, picker.querySelector('[data-weapon-type]'), add);
    mission.addEventListener('change', loadMission);
    weapon.addEventListener('keydown', function (event) {
      if (event.key === 'Enter') { event.preventDefault(); add(); }
    });
    picker.querySelector('[data-location-add]').addEventListener('click', add);
    picker.querySelector('[data-location-clear]').addEventListener('click', clear);
    warehouses.addEventListener('change', describe);
    apply.addEventListener('click', function () {
      var allowed = names();
      picked.forEach(function (id) { stage(id, allowed); });
      sync();
    });
    equipmentNav.addEventListener('click', describe);
    listRestorers.push(function () { edits.clear(); loadMission(); });
    loadMission();
  });

  function configAircraftIds() {
    var ids = new Map();
    form.querySelectorAll('[data-aircraft-list]:not([data-weapon]) [data-value]:not([data-suggested])').forEach(function (item) {
      var id = item.dataset.value;
      ids.set(id.toUpperCase(), id);
    });
    return ids;
  }

  function openAircraftPicker(button, wrap, body, template) {
    var picker = document.getElementById('fh-aircraft-picker').content.firstElementChild.cloneNode(true);
    var search = picker.querySelector('[type=search]');
    var custom = picker.querySelector('[data-custom]');
    var customBox = picker.querySelector('#fh-picker-custom');
    var input = customBox.querySelector('input');
    var select = picker.querySelector('[data-select]');
    var options = picker.querySelector('[data-options]');
    var chosen = picker.querySelector('[data-chosen]');
    var accept = picker.querySelector('[data-accept]');
    var remove = wrap.querySelector('[data-rm-selected]');
    var selected = new Map();
    var listed = new Set();
    // Include both active and available aircraft from this Config, including unsaved edits.
    var ids = configAircraftIds();

    function checkCustom() {
      var id = input.value.trim();
      var key = id.toUpperCase();
      var duplicate = listed.has(key) || selected.has(key);
      select.disabled = !id || duplicate;
      picker.querySelector('[data-error]').textContent = duplicate
        ? picker.dataset.duplicate.replace('{value}', function () { return id; }) : '';
    }

    function showSelected() {
      chosen.replaceChildren();
      selected.forEach(function (id, key) {
        var chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'btn';
        chip.textContent = id + ' ×';
        chip.addEventListener('click', function () {
          selected.delete(key);
          var checkbox = Array.from(options.querySelectorAll('input')).find(function (box) { return box.value === id; });
          if (checkbox) checkbox.checked = false;
          showSelected();
          search.focus();
        });
        chosen.appendChild(chip);
      });
      accept.disabled = !selected.size;
      accept.querySelector('span').textContent = selected.size ? ' (' + selected.size + ')' : '';
      checkCustom();
    }

    function filter() {
      var query = search.value.toUpperCase().replace(/[^\p{L}\p{N}]/gu, '');
      var count = 0;
      var labels = options.querySelectorAll('label');
      labels.forEach(function (label) {
        label.hidden = !label.dataset.terms.includes(query);
        if (!label.hidden) count++;
      });
      options.querySelector('p').hidden = count > 0;
      options.scrollTop = 0;
      picker.querySelector('[data-count]').textContent = count + ' / ' + labels.length;
    }

    function populate() {
      listed.clear();
      body.querySelectorAll('tr:not([data-removed-row])').forEach(function (row) {
        listed.add(row.cells[0].title.toUpperCase());
      });
      options.replaceChildren();
      Array.from(ids.keys()).sort().forEach(function (key) {
        if (listed.has(key)) return;
        var id = ids.get(key);
        var label = document.createElement('label');
        label.dataset.terms = aircraftTerms(key);
        var box = document.createElement('input');
        box.type = 'checkbox';
        box.value = id;
        box.checked = selected.has(key);
        label.append(box, id);
        var name = aircraftNames(key).split('|')[0];
        if (name && name.toUpperCase() !== key) {
          var hint = document.createElement('small');
          hint.textContent = name;
          label.appendChild(hint);
        }
        options.appendChild(label);
      });
      var empty = document.createElement('p');
      empty.textContent = picker.dataset.empty;
      options.appendChild(empty);
      filter();
      checkCustom();
    }

    function close() {
      remove.removeEventListener('click', populate);
      picker.remove();
      button.setAttribute('aria-expanded', 'false');
      cancelPicker = null;
    }

    function showCustom(show) {
      customBox.hidden = !show;
      custom.setAttribute('aria-expanded', String(show));
      input.value = '';
      checkCustom();
      (show ? input : search).focus();
    }

    picker.querySelector('strong').textContent = button.dataset.pickAircraft;
    search.addEventListener('input', filter);
    custom.addEventListener('click', function () { showCustom(customBox.hidden); });
    input.addEventListener('input', checkCustom);
    select.addEventListener('click', function () {
      var id = input.value.trim();
      var key = id.toUpperCase();
      selected.set(key, ids.get(key) || id);
      showCustom(false);
      showSelected();
      populate();
    });
    options.addEventListener('change', function (event) {
      var box = event.target;
      if (box.checked) selected.set(box.value.toUpperCase(), box.value);
      else selected.delete(box.value.toUpperCase());
      showSelected();
    });
    // Staging is local to this picker. Only confirmed rows belong to the editor form.
    picker.addEventListener('input', function (event) { event.stopPropagation(); });
    picker.addEventListener('change', function (event) { event.stopPropagation(); });
    picker.addEventListener('keydown', function (event) {
      if (event.key === 'Escape') {
        event.preventDefault();
        close();
        button.focus();
      } else if (event.key === 'Enter' && event.target.tagName === 'INPUT') {
        event.preventDefault();
        if (event.target === input) select.click();
      }
    });
    picker.querySelector('[data-cancel]').addEventListener('click', function () { close(); button.focus(); });
    accept.addEventListener('click', function () {
      selected.forEach(function (id) {
        var row = template.cloneNode(true);
        row.cells[0].title = id;
        row.querySelector('[data-aircraft-id]').textContent = id;
        row.querySelector('[type=hidden]').value = id;
        var box = row.querySelector('[type=checkbox]');
        box.value = id;
        box.checked = true;
        box.setAttribute('aria-label', id);
        body.appendChild(row);
      });
      close();
      updatePending();
      button.focus();
    });
    cancelPicker = close;
    remove.addEventListener('click', populate);
    button.setAttribute('aria-expanded', 'true');
    wrap.appendChild(picker);
    populate();
    search.focus({preventScroll:true});
    picker.scrollIntoView({block:'nearest'});
  }

  var aircraftIds = configAircraftIds();
  form.querySelectorAll('.cfg-list').forEach(function (list) {
    var field = list.closest('.cfg-field');
    var key = list.getAttribute('data-list-key');
    if (!field || !key) return;
    var control = field.querySelector('.cfg-control');
    var locked = list.getAttribute('data-list-locked') === '1';
    var aircraft = list.hasAttribute('data-aircraft-list'); // Shared two-pane membership controls.
    var weapon = list.dataset.weapon;
    var search = aircraft && list.querySelector('[data-list-filter]');
    var ds = list.dataset;
    var txt = {
      selected: ds.textSelected || '',
      items: ds.textItems || '',
      commented: ds.textCommented || '',
      word: ds.textWord || '',
      select: ds.textSelect || '',
      selectCommented: ds.textSelectCommented || '',
      noteIn: ds.textNoteIn || '',
      noteOut: ds.textNoteOut || '',
      noteNone: ds.textNoteNone || ''
    };

    function pane(which) {
      return list.querySelector('.cfg-list-pane[data-list="' + which + '"]');
    }
    function rowEls(p) {
      return Array.prototype.slice.call(p.querySelectorAll('.cfg-list-row'));
    }
    function valuesIn(which) {
      var p = pane(which);
      if (!p) return [];
      return rowEls(p).map(function (r) { return r.getAttribute('data-value'); });
    }
    function picks(p) {
      return rowEls(p).filter(function (r) {
        var pick = r.querySelector('[data-list-pick]');
        return !r.hidden && !pick.disabled && pick.checked;
      });
    }

    var original = Object.create(null);
    var ap = pane('active');
    var cp = pane('commented');
    var type = list.querySelector('[data-weapon-type]');
    var nav = list.querySelector('[data-weapon-nav]');
    var hits = [], currentHit = null, savedScroll = null;
    var modCount = weapon && type.parentElement.querySelector('[data-mod-count]');
    var hiddenActive = 0, hiddenAvailable = 0;
    var noneSelected = weapon && ap.querySelector('[data-list-none]').textContent;
    if (weapon) {
      [ap, cp].forEach(function (p) {
        var choices = rowEls(p);
        choices.forEach(function (row) {
          row.querySelector('.cfg-list-id').textContent = weaponEntry(row.dataset.value).label;
          markMod(row.querySelector('.cfg-list-pick'), row.dataset.value);
        });
        choices.sort(function (a, b) { return weaponOrder(a.dataset.value, b.dataset.value); });
        p.querySelector('[data-list-rows]').replaceChildren(...choices, p.querySelector('[data-list-none]'));
      });
    }
    if (aircraft && !weapon) {
      // Suggestions have no Lua row in this list. The existing catalog operation
      // posts an addition only while a suggestion is checked.
      var localIds = new Set(valuesIn('active').concat(valuesIn('commented')).map(function (id) {
        return id.toUpperCase();
      }));
      var choices = rowEls(cp);
      aircraftIds.forEach(function (id, upper) {
        if (localIds.has(upper)) return;
        var row = makeRow(id, true);
        row.setAttribute('data-suggested', '');
        choices.push(row);
      });
      choices.sort(function (a, b) {
        var x = a.dataset.value.toUpperCase(), y = b.dataset.value.toUpperCase();
        return x < y ? -1 : x > y ? 1 : 0;
      });
      cp.querySelector('[data-list-rows]').replaceChildren(...choices, cp.querySelector('[data-list-none]'));
    }
    var snapshot = {};
    ['active', 'commented'].forEach(function (which) {
      var p = pane(which);
      if (!p) return;
      snapshot[which] = rowEls(p).map(function (r) { return r.cloneNode(true); });
      rowEls(p).forEach(function (r) {
        original[r.getAttribute('data-value')] = r.hasAttribute('data-suggested') ? 'catalog' : which;
      });
    });
    var desired = Object.create(null);

    function opsFor(value) {
      var orig = original[value] || 'absent';
      var des = Object.prototype.hasOwnProperty.call(desired, value) ? desired[value] : orig;
      if (orig === des) return [];
      if (orig === 'catalog') return des === 'active' ? ['add'] : [];
      if (orig === 'absent') return des === 'commented' ? ['add', 'deactivate'] : (des === 'active' ? ['add'] : []);
      if (des === 'absent') return ['remove'];
      if (orig === 'active' && des === 'commented') return ['deactivate'];
      if (orig === 'commented' && des === 'active') return ['activate'];
      return [];
    }

    function syncOps() {
      control.querySelectorAll('input[data-bucket-op="1"]').forEach(function (input) {
        if (input.getAttribute('data-list-op-key') === key) input.remove();
      });
      var order = { add: 0, deactivate: 1, activate: 2, remove: 3 };
      var pending = [];
      Object.keys(desired).forEach(function (value) {
        opsFor(value).forEach(function (op) { pending.push({ op: op, value: value }); });
      });
      pending.sort(function (a, b) { return order[a.op] - order[b.op]; });
      pending.forEach(function (item) {
        listHidden(field, key, 'sl.' + key + '.' + item.op, item.value);
      });
    }

    function showHit(index, reveal) {
      if (currentHit) currentHit.removeAttribute('data-weapon-current');
      currentHit = hits[index];
      nav.hidden = !search.value.trim() && !type?.value;
      nav.querySelector('[role=status]').textContent = message('matches', {n: hits.length <= 1 ? hits.length :
        (index + 1) + ' / ' + hits.length});
      nav.querySelectorAll('button').forEach(function (button) { button.hidden = hits.length < 2; });
      if (!currentHit) return;
      currentHit.setAttribute('data-weapon-current', '');
      // Only a new search or explicit navigation should move the list.
      if (!reveal) return;
      var pane = ap.querySelector('[data-list-rows]');
      var row = currentHit.getBoundingClientRect(), box = pane.getBoundingClientRect();
      if (row.top < box.top || row.bottom > box.bottom) {
        pane.scrollTop += row.top - box.top - (pane.clientHeight - row.height) / 2;
      }
    }
    function stepHit(delta) {
      if (hits.length) showHit((hits.indexOf(currentHit) + delta + hits.length) % hits.length, true);
    }
    function paintEquipment(p, reveal) {
      var term = search.value.trim().toUpperCase(), normalized = normalizedWeapon(term);
      var rows = rowEls(p), filtering = !!(term || type?.value);
      var matches = weapon && weaponQuery(term, type.value);
      function match(row) {
        if (weapon) return matches(row.dataset.value);
        var id = row.dataset.value.toUpperCase();
        if (!row.dataset.terms) row.dataset.terms = aircraftTerms(id);
        return id.includes(term) || !!normalized && row.dataset.terms.includes(normalized);
      }
      var count = rows.length;
      var hidden = 0;
      function hideRow(row) {
        var hide = filtering && !match(row);
        if (!hide && weapon && !showMods && modIds.has(row.dataset.value)) {
          hidden++;
          hide = true;
        }
        if (row.hidden !== hide) row.hidden = hide;
        if (hide) count--;
        return hide;
      }
      if (p === cp) {
        rows.forEach(hideRow);
        hiddenAvailable = hidden;
      } else {
        var scroller = p.querySelector('[data-list-rows]');
        if (filtering && savedScroll === null) savedScroll = scroller.scrollTop;
        var previous = hits.indexOf(currentHit);
        hits = rows.filter(function (row) {
          var hit = weapon ? !hideRow(row) && filtering : filtering && match(row);
          row.toggleAttribute('data-weapon-hit', hit);
          return hit;
        });
        hiddenActive = hidden;
        var index = hits.indexOf(currentHit);
        showHit(index >= 0 ? index : Math.max(0, Math.min(previous, hits.length - 1)), reveal);
        if (!filtering && savedScroll !== null) {
          scroller.scrollTop = savedScroll;
          savedScroll = null;
        }
      }
      p.querySelector('[data-list-n]').textContent = p === cp ? message('matches', {n: count}) : count;
      if (weapon) {
        showHiddenMods(modCount, hiddenAvailable + hiddenActive);
        if (p === ap) {
          if (count !== rows.length) p.querySelector('[data-list-n]').textContent = count + ' / ' + rows.length;
          p.querySelector('[data-list-none]').textContent = rows.length ? labels.noMatches : noneSelected;
        }
      }
      p.querySelector('[data-list-none]').hidden = count !== 0;
      var empty = cp.querySelector('[data-list-none]');
      empty.textContent = hits.length ? '→ ' + ap.getAttribute('aria-label') + ' · ' + message('matches', {n: hits.length}) : labels.noMatches;
      if (selectedAircraft) selectAircraft(selectedAircraft);
    }

    function paint(p) {
      if (!p) return;
      if (aircraft) return paintEquipment(p, false);
      var rows = rowEls(p);
      var sel = picks(p);
      rows.forEach(function (r) {
        r.classList.toggle('sel', r.querySelector('[data-list-pick]').checked);
      });
      var shown = rows.filter(function (r) { return !r.hidden && !r.querySelector('[data-list-pick]').disabled; });
      var all = p.querySelector('[data-list-all]');
      if (all) {
        all.disabled = shown.length === 0;
        all.checked = shown.length > 0 && shown.every(function (r) {
          return r.querySelector('[data-list-pick]').checked;
        });
        all.indeterminate = sel.length > 0 && !all.checked;
      }
      var tag = p.querySelector('[data-list-sel]');
      if (tag) {
        tag.hidden = sel.length === 0;
        tag.textContent = sel.length === 0 ? '' : txt.selected.replace('{n}', String(sel.length));
      }
      p.querySelectorAll('[data-list-op]').forEach(function (b) {
        if (b.getAttribute('data-list-op') === 'add') return;
        b.disabled = locked || sel.length === 0;
      });
      var n = p.querySelector('[data-list-n]');
      if (n) {
        n.textContent = (p.getAttribute('data-list') === 'commented'
          ? txt.commented.replace('{count}', String(rows.length))
          : txt.items.replace('{count}', String(rows.length)));
      }
      var none = p.querySelector('[data-list-none]');
      if (none) none.hidden = rows.length > 0;
    }

    function makeRow(value, quiet) {
      var li = document.createElement('li');
      li.className = 'cfg-list-row';
      li.setAttribute('data-value', value);
      if (quiet && original[value] === 'catalog') li.setAttribute('data-suggested', '');
      var label = document.createElement(aircraft ? 'div' : 'label');
      label.className = 'cfg-list-pick';
      var check = document.createElement('input');
      check.type = 'checkbox';
      check.setAttribute('data-list-pick', '');
      check.value = value;
      check.setAttribute('aria-label', aircraft ? value : (quiet ? txt.selectCommented : txt.select).replace('{value}', value));
      if (aircraft) check.checked = !quiet;
      label.appendChild(check);
      if (quiet && !aircraft) {
        var mark = document.createElement('span');
        mark.className = 'cfg-list-mark';
        mark.setAttribute('aria-hidden', 'true');
        mark.textContent = '--';
        label.appendChild(mark);
      }
      var id = document.createElement('span');
      id.className = 'mono cfg-list-id';
      id.title = value;
      id.textContent = weapon ? weaponEntry(value).label : value;
      label.appendChild(id);
      if (weapon) markMod(label, value);
      if (aircraft && check.checked !== (original[value] === 'active')) {
        var change = document.createElement('span');
        change.className = check.checked ? 'cfg-badge' : 'cfg-badge warn';
        change.dataset.aircraftChange = check.checked ? 'added' : 'removed';
        change.textContent = check.checked ? ds.added : ds.removed;
        label.appendChild(change);
      }
      if (quiet && !aircraft) {
        var word = document.createElement('span');
        word.className = 'cfg-list-w';
        word.textContent = txt.word;
        label.appendChild(word);
      }
      li.appendChild(label);
      return li;
    }

    function insertRow(p, value, quiet) {
      var ul = p.querySelector('[data-list-rows]');
      var next = aircraft && rowEls(p).find(function (row) {
        if (weapon) return weaponOrder(row.dataset.value, value) > 0;
        var a = row.dataset.value.toUpperCase(), b = value.toUpperCase();
        return a > b || (a === b && row.dataset.value > value);
      });
      var row = makeRow(value, quiet);
      ul.insertBefore(row, next || p.querySelector('[data-list-none]') || null);
      return row;
    }

    function clearFilter(p) {
      var fin = p.querySelector('[data-list-filter]');
      if (fin && fin.value) fin.value = '';
      rowEls(p).forEach(function (r) { r.hidden = false; });
    }

    function run(p, op, entry) {
      var rows = entry ? [entry] : picks(p);
      if (!rows.length || locked) return;
      var scroll = aircraft && [ap, cp].map(function (side) {
        var pane = side.querySelector('[data-list-rows]');
        return [pane, pane.scrollTop];
      });
      rows.forEach(function (r) {
        var v = r.getAttribute('data-value');
        r.remove();
        if (op === 'deactivate') {
          var targetCommented = pane('commented');
          desired[v] = 'commented';
          if (targetCommented) {
            if (!aircraft) clearFilter(targetCommented);
            insertRow(targetCommented, v, true);
            paint(targetCommented);
          }
        } else if (op === 'activate') {
          var targetActive = pane('active');
          desired[v] = 'active';
          if (targetActive) {
            insertRow(targetActive, v, false);
            paint(targetActive);
          }
        } else if (op === 'remove') {
          desired[v] = 'absent';
        }
      });
      paint(p);
      if (aircraft && !weapon && ain.value) checkCustomId();
      syncOps();
      if (refreshEscorts && key.startsWith('allowedPlanes')) refreshEscorts(false);
      updatePending();
      if (scroll) scroll.forEach(function (pair) { pair[0].scrollTop = pair[1]; });
    }

    function wire(p) {
      if (!p) return;
      p.addEventListener('change', function (e) {
        var t = e.target;
        if (t.matches('[data-list-pick]')) {
          if (aircraft) {
            run(p, t.checked ? 'activate' : 'deactivate', t.closest('.cfg-list-row'));
            return;
          }
          paint(p);
        } else if (t.matches('[data-list-all]')) {
          rowEls(p).forEach(function (r) {
            var pick = r.querySelector('[data-list-pick]');
            if (!r.hidden && !pick.disabled) pick.checked = t.checked;
          });
          paint(p);
        }
      });
      p.addEventListener('click', function (e) {
        var b = e.target.closest('[data-list-op]');
        if (!b || b.disabled || !p.contains(b) || b.getAttribute('data-list-op') === 'add') return;
        run(p, b.getAttribute('data-list-op'));
      });
    }

    var ain = list.querySelector('[data-list-add]');
    var pop = ap ? ap.querySelector('.cfg-list-pop') : null;
    var note = pop ? pop.querySelector('[data-list-note]') : null;
    var addBtn = list.querySelector('[data-list-op="add"]');
    var opts = pop ? Array.prototype.slice.call(pop.querySelectorAll('[role="option"]')) : [];

    function openPop(open) {
      if (!pop || !ain) return;
      pop.hidden = !open;
      ain.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    function showNote(text) {
      opts.forEach(function (o) {
        o.hidden = true;
        o.classList.remove('on');
        o.setAttribute('aria-selected', 'false');
      });
      note.textContent = text;
      note.hidden = false;
      openPop(true);
    }

    function filter() {
      var q = ain.value.trim();
      addBtn.disabled = locked || q === '';
      if (q === '') { openPop(false); return; }
      if (valuesIn('active').indexOf(q) !== -1) {
        showNote(txt.noteIn.replace('{value}', q));
        return;
      }
      if (valuesIn('commented').indexOf(q) !== -1) {
        showNote(txt.noteOut.replace('{value}', q));
        return;
      }
      var lq = q.toLowerCase();
      var shown = 0;
      opts.forEach(function (o) {
        var hit = shown < 8 && o.getAttribute('data-value').toLowerCase().indexOf(lq) !== -1;
        o.hidden = !hit;
        o.classList.remove('on');
        o.setAttribute('aria-selected', 'false');
        if (hit) shown += 1;
      });
      note.hidden = shown > 0;
      if (!shown) note.textContent = txt.noteNone;
      openPop(true);
    }

    function pick(value) {
      ain.value = value;
      addBtn.disabled = locked;
      openPop(false);
    }

    function doAdd() {
      var v = ain.value.trim();
      if (!v || locked || addBtn.disabled) return;
      if (valuesIn('active').indexOf(v) !== -1 || valuesIn('commented').indexOf(v) !== -1) {
        if (aircraft) checkCustomId();
        else filter();
        return;
      }
      var added = insertRow(ap, v, false);
      desired[v] = 'active';
      paint(ap);
      if (weapon && added.hidden) revealWeapon(v);
      syncOps();
      if (refreshEscorts && key.startsWith('allowedPlanes')) refreshEscorts(false);
      updatePending();
      ain.value = '';
      addBtn.disabled = true;
      if (aircraft) {
        showCustom(false);
        selectAircraft(added);
        added.querySelector('input').focus();
      } else {
        openPop(false);
        ain.focus();
      }
    }

    if (ain && pop && addBtn && note) {
      ain.addEventListener('input', filter);
      ain.addEventListener('keydown', function (e) {
        var vis = opts.filter(function (o) { return !o.hidden; });
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          if (!vis.length) return;
          e.preventDefault();
          var cur = vis.indexOf(vis.filter(function (o) { return o.classList.contains('on'); })[0]);
          var i = e.key === 'ArrowDown'
            ? Math.min(cur + 1, vis.length - 1)
            : Math.max(cur - 1, cur < 0 ? 0 : cur);
          vis.forEach(function (o) {
            o.classList.remove('on');
            o.setAttribute('aria-selected', 'false');
          });
          vis[i].classList.add('on');
          vis[i].setAttribute('aria-selected', 'true');
          vis[i].scrollIntoView({ block: 'nearest' });
        } else if (e.key === 'Enter') {
          e.preventDefault();
          var on = vis.filter(function (o) { return o.classList.contains('on'); })[0];
          if (on) pick(on.getAttribute('data-value'));
          else doAdd();
        } else if (e.key === 'Escape') {
          openPop(false);
        }
      });
      pop.addEventListener('mousedown', function (e) {
        var o = e.target.closest('[role="option"]');
        if (o) {
          e.preventDefault();
          pick(o.getAttribute('data-value'));
        }
      });
      addBtn.addEventListener('click', doAdd);
      document.addEventListener('click', function (e) {
        if (!ap.querySelector('.cfg-list-find').contains(e.target)) openPop(false);
      }, {signal});
    }

    // Aircraft and weapon checkboxes are membership switches. Selecting the name is only for removal.
    var selectedAircraft = null;
    function selectAircraft(row) {
      if (selectedAircraft) selectedAircraft.classList.remove('sel');
      selectedAircraft = row && !row.hidden && list.contains(row) ? row : null;
      var badge = selectedAircraft && selectedAircraft.querySelector('[data-required-by]');
      remove.disabled = locked || !selectedAircraft || !!badge ||
        (original[selectedAircraft.dataset.value] === 'catalog' && cp.contains(selectedAircraft));
      if (selectedAircraft) selectedAircraft.classList.add('sel');
      if (!selectedAircraft) {
        info.textContent = instructions;
        return;
      }
      var active = ap.contains(selectedAircraft);
      var key = weapon ? (active ? 'inList' : 'notInList') : (active ? 'allowed' : 'notAllowed');
      info.textContent = message(badge ? 'usedBy' : key, {
        id: selectedAircraft.dataset.value, list: weapon, reason: badge && badge.title
      });
    }

    function showCustom(open) {
      custom.setAttribute('aria-expanded', String(open));
      list.querySelector('[data-aircraft-add]').hidden = !open;
      ain.value = '';
      if (weapon) hideCustomWeapons();
      checkCustomId();
      if (open) ain.focus();
    }

    var suggestedFilter = '', previousFilter = '';
    function checkCustomId() {
      var value = ain.value.trim();
      var active = valuesIn('active'), available = valuesIn('commented');
      if (!weapon) {
        var upper = value.toUpperCase();
        function sameId(id) { return id.toUpperCase() === upper; }
        value = active.find(sameId) || available.find(sameId) || value;
        var next = available.includes(value) ? value : '';
        if (next !== suggestedFilter) {
          if (!suggestedFilter || search.value !== suggestedFilter) previousFilter = search.value;
          suggestedFilter = next;
          search.value = next || previousFilter;
          searchEquipment();
        }
      }
      var error = active.includes(value) ? txt.noteIn.replace('{value}', function () { return value; })
        : available.includes(value) ? (weapon ? labels.availableWeapon : labels.availableAircraft) : '';
      var hidden = weapon && !showMods && modIds.has(value);
      if (hidden) error = '';
      list.querySelector('[data-aircraft-error]').textContent = error;
      addBtn.disabled = locked || !value || !!error || hidden ||
        (weapon && !isWeaponId(value) && (!list.querySelector('[data-weapon-suggestions]').hidden ||
          !list.querySelector('[data-aircraft-add] [data-mod-count]').hidden));
    }

    function searchEquipment() {
      currentHit?.removeAttribute('data-weapon-current');
      currentHit = null;
      paintEquipment(ap, true);
      paint(cp);
    }

    function revealWeapon(id) {
      search.value = id;
      type.selectedIndex = 0;
      searchEquipment();
    }

    if (aircraft) {
      var custom = list.querySelector('[data-custom-aircraft]');
      var remove = list.querySelector('[data-remove-aircraft]');
      var info = list.querySelector('[data-aircraft-info]');
      var instructions = info.textContent;
      if (weapon) {
        var hideCustomWeapons = weaponSuggestions(ain, list, null, function () {
          revealWeapon(ain.value);
          checkCustomId();
        });
        type.addEventListener('change', searchEquipment);
        modRefresh.push(searchEquipment);
      }
      search.addEventListener('input', searchEquipment);
      search.addEventListener('keydown', function (event) {
        if (event.key !== 'Enter') return;
        event.preventDefault();
        stepHit(event.shiftKey ? -1 : 1);
      });
      nav.addEventListener('mousedown', function (event) { event.preventDefault(); });
      nav.querySelector('[data-prev]').addEventListener('click', function () { stepHit(-1); });
      nav.querySelector('[data-next]').addEventListener('click', function () { stepHit(1); });
      custom.addEventListener('click', function () { showCustom(custom.getAttribute('aria-expanded') !== 'true'); });
      ain.addEventListener('input', checkCustomId);
      ain.addEventListener('keydown', function (event) {
        if (event.key === 'Enter') { event.preventDefault(); doAdd(); }
        if (event.key === 'Escape') { showCustom(false); custom.focus(); }
      });
      addBtn.addEventListener('click', doAdd);
      function selectRow(event) {
        var row = event.target.closest('.cfg-list-row');
        if (row) selectAircraft(row);
      }
      list.addEventListener('click', selectRow);
      list.addEventListener('focusin', selectRow);
      remove.addEventListener('click', function () {
        if (!selectedAircraft || remove.disabled) return;
        if (window.confirm(message(weapon ? 'removeWeapon' : 'removeAircraft', {id: selectedAircraft.dataset.value}))) {
          run(selectedAircraft.closest('[data-list]'), 'remove', selectedAircraft);
        }
      });
    } else if (cp) {
      var fin = cp.querySelector('[data-list-filter]');
      if (fin) {
        fin.addEventListener('input', function () {
          var q = fin.value.trim().toLowerCase();
          rowEls(cp).forEach(function (r) {
            r.hidden = q !== '' && r.getAttribute('data-value').toLowerCase().indexOf(q) === -1;
          });
          paint(cp);
        });
      }
    }

    if (ds.requirements) {
      var requirements = JSON.parse(ds.requirements);
      var automatic = new Map();
      function refreshRequired() {
        if (field.hidden && !automatic.size) return;
        var required = new Map();
        if (!field.hidden) requirements.forEach(function (rule) {
          if (!rule.when.every(conditionMatches)) return;
          rule.items.forEach(function (value) {
            if (!required.has(value)) required.set(value, new Set());
            required.get(value).add(rule.reason);
          });
        });
        var active = new Map(rowEls(ap).map(function (row) { return [row.dataset.value, row]; }));
        automatic.forEach(function (prior, value) {
          if (required.has(value)) return;
          active.get(value).remove();
          active.delete(value);
          desired[value] = prior;
          if (prior === 'commented') insertRow(cp, value, true);
          automatic.delete(value);
        });
        required.forEach(function (reasons, value) {
          if (active.has(value)) return;
          var candidate = rowEls(cp).find(function (row) { return row.dataset.value === value; });
          automatic.set(value, candidate ? 'commented' : 'absent');
          if (candidate) candidate.remove();
          insertRow(ap, value, false);
          desired[value] = 'active';
        });
        rowEls(ap).forEach(function (row) {
          var value = row.dataset.value;
          var pick = row.querySelector('[data-list-pick]');
          var badge = row.querySelector('[data-required-by]');
          pick.disabled = required.has(value);
          if (!pick.disabled) {
            if (badge) badge.remove();
            return;
          }
          pick.checked = aircraft;
          if (!badge) {
            badge = document.createElement('span');
            badge.className = 'cfg-badge';
            badge.setAttribute('data-required-by', '');
            row.querySelector('.cfg-list-pick').appendChild(badge);
          }
          badge.textContent = automatic.has(value) ? ds.activated : ds.required;
          badge.title = Array.from(required.get(value)).join(', ');
        });
        paint(ap);
        paint(cp);
        syncOps();
      }
      aircraftLists.push(refreshRequired);
      refreshRequired();
    }

    wire(ap);
    wire(cp);
    paint(ap);
    paint(cp);

    listRestorers.push(function () {
      ['active', 'commented'].forEach(function (which) {
        var p = pane(which);
        if (!p) return;
        var ul = p.querySelector('[data-list-rows]');
        if (!ul) return;
        rowEls(p).forEach(function (r) { r.remove(); });
        (snapshot[which] || []).forEach(function (clone) {
          ul.insertBefore(clone.cloneNode(true), p.querySelector('[data-list-none]') || null);
        });
        clearFilter(p);
        paint(p);
      });
      desired = Object.create(null);
      if (automatic) automatic.clear();
      if (aircraft) {
        selectAircraft(null);
        showCustom(false);
      } else if (ain) {
        ain.value = '';
        addBtn.disabled = true;
        openPop(false);
      }
      syncOps();
    });
  });

  if (discardButton) {
    discardButton.addEventListener('click', function () {
      if (cancelPicker) cancelPicker();
      form.reset();
      form.querySelectorAll('tbody tr').forEach(function (row) {
        if (row.hasAttribute('data-added-row')) {
          row.remove();
        } else if (!row.hasAttribute('data-add-row-template')) {
          if (row.hasAttribute('data-removed-row') && row.closest('[data-stage-panel], [data-callsigns]')) {
            row.querySelectorAll('input').forEach(function (cell) { cell.disabled = false; });
          }
          row.hidden = false;
          row.removeAttribute('data-removed-row');
        }
      });
      form.querySelectorAll('input[type="hidden"][data-rm-input="1"]').forEach(function (input) {
        input.remove();
      });
      tableResetters.forEach(function (reset) { reset(); });
      form.querySelectorAll('input[type="hidden"][data-bucket-op="1"]').forEach(function (input) {
        input.remove();
      });
      listRestorers.forEach(function (restore) { restore(); });
      refreshCheckboxModes(true);
      refreshLiveRules(true);
      if (eraRows.size) refreshEraRows(true);
      updatePending();
    });
  }

  // Count the final state once after all change handlers have applied the Config rules.
  form.addEventListener('change', updatePending);
  updatePending();

  /* Use the same tab, side and grid navigation for search and saved Config additions. */
  function revealSetting(field) {
    openCategory(field.closest('[data-section]'));
    field.dispatchEvent(new Event('fh-reveal', {bubbles:true}));
    var grid = field.querySelector('[data-toggle-grid][aria-expanded="false"]');
    if (grid) grid.click();
    field.focus({preventScroll:true});
    field.scrollIntoView({block:'start'});
  }

  var firstAddition = form.querySelector('[data-first-addition]');
  function newBadge() {
    var tag = document.createElement('span');
    tag.className = 'fh-new';
    tag.textContent = firstAddition.dataset.label;
    return tag;
  }
  var freshFields = Array.from(form.querySelectorAll('[data-new-items]'));
  freshFields.forEach(function (field) {
    var ids = new Set(JSON.parse(field.dataset.newItems));
    var section = field.closest('[data-section]');
    var link = form.querySelector('[data-nav-section="' + section.id + '"]');
    if (link && !link.querySelector('.fh-new')) link.appendChild(newBadge());
    var panel = field.closest('[data-role-panel],[data-equipment-panel]');
    if (panel) {
      section.querySelectorAll('[data-role],[data-choice-target],[data-equipment-tab]').forEach(function (btn) {
        if ((btn.dataset.role && btn.dataset.role === panel.dataset.roleName) ||
            (btn.dataset.choiceTarget && btn.dataset.choiceTarget === panel.dataset.rolePanel) ||
            (btn.dataset.equipmentTab && btn.dataset.equipmentTab === panel.dataset.equipmentPanel)) {
          btn.classList.add('fh-new-dot');
        }
      });
    }
    if (ids.size) {
      field.querySelectorAll('td[title],li.cfg-list-row[data-value],tr[data-aircraft]').forEach(function (item) {
        if (!ids.has(item.title || item.dataset.value || item.dataset.aircraft)) return;
        var row = item.closest('tr,li');
        row.classList.add('fh-added');
        if (field.querySelector('[data-template-search]')) item.appendChild(newBadge());
        else if (row.closest('[data-weapon]')) row.querySelector('.cfg-list-pick').appendChild(newBadge());
      });
    }
    if (!field.querySelector('.fh-added')) field.querySelector('.cfg-key').after(newBadge());
  });
  var viewedCategory = null;
  async function visitCategory(section) {
    if (!reviewedButton || !freshFields.length || section === viewedCategory) return;
    var previous = viewedCategory;
    viewedCategory = section;
    if (!previous || previous.dataset.reviewing) return;
    var fields = previous.querySelectorAll('[data-new-items]');
    if (!fields.length) return;
    // Send only the Config identity, revision and marker keys, even with unsaved edits.
    var body = new URLSearchParams();
    form.querySelectorAll(':scope > input[type="hidden"]').forEach(function (input) {
      body.append(input.name, input.value);
    });
    body.set('review_additions', '1');
    fields.forEach(function (field) { body.append('review_key', field.dataset.searchKey); });
    previous.dataset.reviewing = '1';
    try {
      var response = await fetch(form.action, {method:'POST', body:body, keepalive:true});
      if (!response.ok || !(await response.json()).ok) return;
    } catch (error) {
      return; // Keep the markers visible if the review could not be saved.
    } finally {
      delete previous.dataset.reviewing;
    }
    form.querySelector('[data-nav-section="' + previous.id + '"] .fh-new')?.remove();
    previous.querySelectorAll('.fh-new').forEach(function (tag) { tag.remove(); });
    previous.querySelectorAll('.fh-new-dot,.fh-added').forEach(function (item) {
      item.classList.remove('fh-new-dot', 'fh-added');
    });
    fields.forEach(function (field) { delete field.dataset.newItems; });
    freshFields = freshFields.filter(function (field) { return field.hasAttribute('data-new-items'); });
    if (!freshFields.length) firstAddition.hidden = reviewedButton.hidden = true;
  }
  if (freshFields.length) {
    firstAddition.hidden = false;
    firstAddition.addEventListener('click', function () {
      var field = freshFields.find(function (item) { return !item.hidden && !item.closest('section').hidden; });
      if (!field) return;
      revealSetting(field);
      if (field.closest('[data-role-panel]')) field.closest('[data-section]').scrollIntoView({block:'start'});
      var row = field.querySelector('.fh-added:not([hidden])');
      if (row) row.scrollIntoView({block:'nearest'});
    });
  }

  /* section list and settings search */
  var nav = form.querySelector('.cfg-nav');
  var search = nav && nav.querySelector('[data-settings-search]');
  if (search) {
    var results = nav.querySelector('[data-search-results]');
    var index;
    function normalize(value) { return value.toLowerCase().replace(/[\s_.-]+/g, ''); }
    function findSettings() {
      var query = normalize(search.value);
      results.replaceChildren();
      results.hidden = !query;
      nav.toggleAttribute('data-searching', !!query);
      if (!query) return;
      if (!index) index = Array.from(form.querySelectorAll('[data-search-key]'), function (field) {
        var label = field.querySelector('.cfg-key').textContent.trim();
        return {field:field, section:field.closest('[data-section]'), label:label,
          terms:normalize(label) + ' ' + normalize(field.dataset.searchKey) + ' ' + normalize(field.dataset.linkedKeys || '')};
      });
      index.forEach(function (item) {
        var field = item.field;
        if (field.hidden || item.section.hidden || !item.terms.includes(query)) return;
        if (field.closest('[data-equipment-panel="Locations"]') && ruleValue('PvP', 'false') === 'true') return;
        var button = document.createElement('button');
        button.type = 'button';
        button.textContent = item.label;
        var category = document.createElement('small');
        category.textContent = item.section.dataset.sectionName;
        button.appendChild(category);
        button.addEventListener('click', function () {
          search.value = '';
          findSettings();
          revealSetting(field);
        });
        results.appendChild(button);
      });
      if (!results.childElementCount) results.textContent = results.dataset.empty;
    }
    search.addEventListener('input', function (event) { event.stopPropagation(); findSettings(); });
    search.addEventListener('keydown', function (event) {
      if (event.key !== 'Enter') return;
      event.preventDefault();
      if (results.firstElementChild) results.firstElementChild.click();
    });
    form.addEventListener('change', function () { if (search.value) findSettings(); });
    form.addEventListener('reset', function () { setTimeout(findSettings, 0); });
  }
  if (!nav) return;
  var categories = new Map();
  var initial = nav.querySelector('[data-nav-section][aria-current]');
  var current = null;
  function mark(section) {
    if (section === current) return;
    if (current) categories.get(current).link.removeAttribute('aria-current');
    current = section;
    visitCategory(section);
    if (!section) return;
    var link = categories.get(section).link;
    link.setAttribute('aria-current', 'true');
    if (nav.scrollWidth > nav.clientWidth) {
      nav.scrollLeft = Math.max(0, link.offsetLeft - nav.clientWidth / 3);
    }
  }
  function openCategory(section) {
    if (!categories.has(section) || section.hidden) return;
    var item = categories.get(section);
    item.panel.open = true;
    item.link.setAttribute('aria-expanded', 'true');
    mark(section);
  }

  // The sidebar navigates even when the target is open. Only its summary toggles it.
  nav.querySelectorAll('[data-nav-section]').forEach(function (link) {
    var section = document.getElementById(link.dataset.navSection);
    var panel = section.querySelector('details.cfg-cat');
    var heading = panel.querySelector('summary');
    categories.set(section, {link:link, panel:panel});
    link.removeAttribute('aria-current');
    link.setAttribute('aria-expanded', String(panel.open));
    link.addEventListener('click', function (event) {
      if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) openCategory(section);
    });
    panel.addEventListener('toggle', function () {
      // Initial rendering, navigation and inline Save also queue native toggle events.
      if (link.getAttribute('aria-expanded') === String(panel.open)) return;
      link.setAttribute('aria-expanded', String(panel.open));
      if (panel.open) mark(section);
      else if (current === section) mark(null);
      heading.scrollIntoView({block:'nearest'});
    });
    panel.addEventListener('invalid', function () {
      panel.open = true;
      link.setAttribute('aria-expanded', 'true');
    }, true);
    panel.addEventListener('focusin', function (event) {
      if (panel.open && event.target !== heading) mark(section);
    });
  });
  function followHash() {
    openCategory(document.getElementById(location.hash.slice(1)));
  }
  window.addEventListener('hashchange', followHash, {signal});
  if (restoredCategory === undefined) followHash();
  if (!current) {
    var selected = document.getElementById(restoredCategory === undefined ? initial?.dataset.navSection : restoredCategory);
    if (categories.get(selected)?.panel.open && !selected.hidden) mark(selected);
  }
  if (freshFields.length && reviewedButton) {
    window.addEventListener('pagehide', function () { visitCategory(null); }, {signal});
  }
  })(document.getElementById('foothold-form'));
})();
