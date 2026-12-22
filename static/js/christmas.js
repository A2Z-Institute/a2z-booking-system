(() => {
  'use strict';
  // Optional decoration: failure must never interrupt the booking application.
  try {
    const dateParts = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit',
    }).formatToParts(new Date());
    const parts = Object.fromEntries(dateParts.map(part => [part.type, part.value]));
    const active = parts.month === '12' && Number(parts.day) >= 22 && Number(parts.day) <= 26;
    if (!active) return;
    const preferenceKey = 'a2z-christmas-effects';
    const read = (storage, key) => { try { return storage.getItem(key); } catch (_) { return null; } };
    const write = (storage, key, value) => { try { storage.setItem(key, value); } catch (_) { /* optional */ } };
    let local = null;
    let session = null;
    try { local = window.localStorage; session = window.sessionStorage; } catch (_) { /* optional */ }
    const layer = document.createElement('div');
    layer.className = 'a2z-christmas-layer';
    layer.setAttribute('aria-hidden', 'true');
    layer.setAttribute('inert', '');
    const lights = document.createElement('div');
    lights.className = 'a2z-christmas-lights';
    for (let i = 0; i < 40; i += 1) {
      const bulb = document.createElement('i');
      bulb.className = 'a2z-christmas-bulb';
      lights.append(bulb);
    }
    layer.append(lights);
    for (let i = 0; i < 18; i += 1) {
      const flake = document.createElement('span');
      flake.className = 'a2z-christmas-flake';
      flake.textContent = i % 3 ? '❄' : '❅';
      flake.style.left = `${i * 5.7}%`;
      flake.style.fontSize = `${17 + (i % 4) * 2}px`;
      flake.style.animationDuration = `${16 + i % 7}s`;
      flake.style.animationDelay = `${-i * 1.7}s`;
      layer.append(flake);
    }
    ['left', 'right'].forEach(side => {
      const corner = document.createElement('span');
      corner.className = 'a2z-christmas-corner';
      corner.style[side] = '2px';
      corner.textContent = '🌲';
      layer.append(corner);
    });
    document.body.append(layer);
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    const flightKey = `a2z-christmas-flight-${parts.year}-${parts.month}-${parts.day}`;
    const fly = () => {
      if (layer.hidden || reduced.matches || read(session, flightKey)) return;
      write(session, flightKey, '1');
      const sleigh = document.createElement('span');
      sleigh.className = 'a2z-christmas-sleigh';
      sleigh.textContent = '🦌 🛷🎅';
      layer.append(sleigh);
      setTimeout(() => sleigh.remove(), 10500);
    };
    const buttons = [...document.querySelectorAll('[data-christmas-toggle]')];
    const apply = enabled => {
      layer.hidden = !enabled;
      buttons.forEach(button => {
        button.hidden = false;
        button.setAttribute('aria-pressed', String(enabled));
        button.textContent = `Christmas effects: ${enabled ? 'on' : 'off'}`;
      });
      if (enabled) fly();
    };
    apply(read(local, preferenceKey) !== 'off');
    buttons.forEach(button => button.addEventListener('click', () => {
      const enabled = layer.hidden;
      write(local, preferenceKey, enabled ? 'on' : 'off');
      apply(enabled);
    }));
    const pause = () => layer.classList.toggle('a2z-christmas-paused', document.hidden);
    document.addEventListener('visibilitychange', pause);
    pause();
    // Listen only to existing success announcements; never intercept form saves.
    const announcer = document.getElementById('app-announcer');
    if (announcer) {
      let previous = '';
      new MutationObserver(() => {
        const text = announcer.textContent.trim();
        if (text === previous) return;
        previous = text;
        if (layer.hidden || reduced.matches || !/appointment.*saved|saved.*appointment/i.test(text)) return;
        const sparkle = document.createElement('span');
        sparkle.className = 'a2z-christmas-sparkle';
        sparkle.textContent = '✨';
        layer.append(sparkle);
        setTimeout(() => sparkle.remove(), 1300);
      }).observe(announcer, { childList: true, characterData: true, subtree: true });
    }
    // End effects in long-lived calendar tabs when the seasonal window ends.
    const untilEnd = Date.parse(`${parts.year}-12-27T00:00:00+05:30`) - Date.now();
    setTimeout(() => {
      layer.remove();
      buttons.forEach(button => { button.hidden = true; });
    }, Math.max(0, untilEnd));
  } catch (error) {
    console.warn('Seasonal decorations unavailable.', error);
  }
})();
