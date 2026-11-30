/* THE LOAD CHART'S HOVER READOUT.
 *
 * Pointing at the big chart draws a crosshair on the bucket under the pointer and prints that
 * bucket's figures. Every number is computed by the page module and shipped beside the chart as a
 * JSON block (`data-load-hover` names it), so this file positions and prints — it reads no clock,
 * no series and no unit of its own.
 *
 * The listener is DELEGATED: the live stream re-renders the panel, so a handler bound to the
 * chart's own element would be thrown away with the markup it was attached to. Per-plot data is
 * cached in a WeakMap keyed by the plot element, so a re-render starts from a fresh entry and a
 * pointer moving across one chart never re-parses another's rows.
 *
 * The JSON rides ON the element (`data-load-hover`), never in an inline <script> block: the
 * console ships no inline script, and the browser decodes the attribute's entities before this
 * file parses it.
 *
 * Without this file the chart is unchanged; the readout is an enhancement, never the only way to
 * reach a figure (the KPI band and the axis labels stay in the markup).
 */
(() => {
  const cache = new WeakMap();
  let active = null;

  function specFor(plot) {
    if (cache.has(plot)) return cache.get(plot);
    let spec = null;
    try {
      spec = JSON.parse(plot.getAttribute('data-load-hover') || 'null');
    } catch (error) {
      spec = null;
    }
    cache.set(plot, spec);
    return spec;
  }

  function hide(plot) {
    if (!plot) return;
    const group = plot.querySelector('.ld-hover');
    const tip = plot.querySelector('.ld-tip');
    if (group) group.hidden = true;
    if (tip) tip.hidden = true;
  }

  function show(plot, spec, row, rect) {
    const svg = plot.querySelector('.ld-svg');
    const group = plot.querySelector('.ld-hover');
    const tip = plot.querySelector('.ld-tip');
    if (!svg || !group || !tip) return;

    const line = group.querySelector('.ld-cross');
    const dotA = group.querySelector('.ld-dot.a');
    const dotB = group.querySelector('.ld-dot.b');
    if (line) {
      line.setAttribute('x1', row.x);
      line.setAttribute('x2', row.x);
    }
    [[dotA, row.ya], [dotB, row.yb]].forEach(([dot, y]) => {
      if (!dot) return;
      if (y === null || y === undefined) {
        dot.hidden = true;
        return;
      }
      dot.setAttribute('cx', row.x);
      dot.setAttribute('cy', y);
      dot.hidden = false;
    });
    group.hidden = false;

    const head = tip.querySelector('.ld-tip-t');
    const first = tip.querySelector('.ld-tip-v.a em');
    const second = tip.querySelector('.ld-tip-v.b em');
    if (head) head.textContent = row.t;
    if (first) first.textContent = row.a;
    if (second) second.textContent = row.b;

    /* Placed beside the crosshair, flipped to its left near the right edge so the box never leaves
       the card. Measured AFTER the text is set, so a wide reading ("1,204") still fits. */
    tip.hidden = false;
    const plotRect = plot.getBoundingClientRect();
    const view = svg.viewBox.baseVal;
    const scale = rect.width ? view.width / rect.width : 1;
    const at = rect.left - plotRect.left + parseFloat(row.x) / scale;
    const gap = 14;
    const fits = at + gap + tip.offsetWidth <= plotRect.width;
    tip.style.left = (fits ? at + gap : Math.max(0, at - gap - tip.offsetWidth)) + 'px';
    tip.style.top = (svg.offsetTop || 0) + 6 + 'px';
  }

  document.addEventListener('pointermove', (event) => {
    const target = event.target;
    const plot = target && typeof target.closest === 'function'
      ? target.closest('.ld-plot') : null;
    if (active && active !== plot) {
      hide(active);
      active = null;
    }
    if (!plot) return;

    const spec = specFor(plot);
    const svg = plot.querySelector('.ld-svg');
    if (!spec || !spec.rows || !spec.rows.length || !svg) return;
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;

    const view = svg.viewBox.baseVal;
    const box = spec.box || {};
    const x = (event.clientX - rect.left) * (view.width / rect.width);
    if (x < box.left || x > box.right || event.clientY < rect.top
        || event.clientY > rect.bottom) {
      hide(plot);
      active = plot;
      return;
    }

    let nearest = null;
    let distance = Infinity;
    spec.rows.forEach((row) => {
      const gap = Math.abs(parseFloat(row.x) - x);
      if (gap < distance) {
        distance = gap;
        nearest = row;
      }
    });
    if (!nearest) return;
    active = plot;
    show(plot, spec, nearest, rect);
  });
})();
