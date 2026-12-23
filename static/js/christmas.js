(() => {
  'use strict';
  const stylesUrl = document.currentScript?.dataset.christmasStyles;
  let started = false;
  const startDecorations = () => {
    if (started) return;
    started = true;
    const idle = window.requestIdleCallback || (callback => window.setTimeout(callback, 0));
    idle(() => {
  // Optional decoration: failure must never interrupt the booking application.
  try {
    const dateParts = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Kolkata', year: 'numeric', month: '2-digit', day: '2-digit',
    }).formatToParts(new Date());
    const parts = Object.fromEntries(dateParts.map(part => [part.type, part.value]));
    const active = parts.month === '12' && Number(parts.day) >= 22 && Number(parts.day) <= 26;
    if (!active) return;
    let styleLink = null;
    if (stylesUrl) {
      const style = document.createElement('link');
      style.rel = 'stylesheet';
      style.href = stylesUrl;
      styleLink = style;
      document.head.append(style);
    }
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
    for (let i = 0; i < 28; i += 1) {
      const bulb = document.createElement('i');
      bulb.className = 'a2z-christmas-bulb';
      lights.append(bulb);
    }
    layer.append(lights);
    for (let i = 0; i < 10; i += 1) {
      const flake = document.createElement('span');
      flake.className = 'a2z-christmas-flake';
      flake.textContent = i % 3 ? '❄' : '❅';
      flake.style.left = `${i * 10.5}%`;
      flake.style.fontSize = `${17 + (i % 4) * 2}px`;
      flake.style.animationDuration = `${16 + i % 7}s`;
      flake.style.animationDelay = `${-i * 1.7}s`;
      layer.append(flake);
    }
    ['left', 'right'].forEach(side => {
      const corner = document.createElement('span');
      corner.className = `a2z-christmas-corner a2z-christmas-corner-${side}`;
      corner.style[side] = '2px';
      corner.innerHTML = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 90 55"><g stroke="#28563c" stroke-width="3" stroke-linecap="round"><path d="M0 4 L76 22 M8 6 L4 28 M18 8 L12 34 M28 11 L22 37 M38 13 L32 41 M48 16 L43 42 M58 18 L54 40 M18 8 L27 0 M30 11 L41 1 M43 14 L55 4 M56 18 L69 10 M67 21 L80 17"/></g><g fill="#c92639"><circle cx="13" cy="35" r="5"/><circle cx="22" cy="39" r="4"/><circle cx="39" cy="43" r="4"/></g><path d="M58 25 Q43 17 42 26 Q43 34 58 28 Q74 17 76 26 Q76 35 58 28 L51 46 L60 39 L67 46 L62 28" fill="#dfb447" stroke="#af8128" stroke-width="1"/></svg>';
      layer.append(corner);
    });
    if (styleLink) {
      layer.style.display = 'none';
      styleLink.addEventListener('load', () => { layer.style.display = ''; }, { once: true });
    }
    document.body.append(layer);
    const logo = document.querySelector('.brand-logo');
    if (logo) {
      const hat = document.createElement('span');
      hat.className = 'a2z-christmas-hat';
      hat.textContent = '🎅';
      layer.append(hat);
      const placeHat = () => {
        const rect = logo.getBoundingClientRect();
        hat.style.left = `${rect.left + rect.width * 0.35}px`;
        hat.style.top = `${Math.max(2, rect.top - 10)}px`;
      };
      placeHat();
      window.addEventListener('resize', placeHat, { passive: true });
    }
    if (document.body.dataset.userRole === 'student') {
      const globe = document.createElement('span');
      globe.className = 'a2z-christmas-globe';
      globe.textContent = '🔮🎄';
      layer.append(globe);
    }
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    let flightTimer = null;
    let finishTimer = null;
    let currentSleigh = null;
    let seasonEnded = false;
    const stopFlight = () => {
      window.clearTimeout(flightTimer);
      window.clearTimeout(finishTimer);
      flightTimer = null;
      finishTimer = null;
      currentSleigh?.remove();
      currentSleigh = null;
    };
    const fly = (replay = false) => {
      if (seasonEnded || layer.hidden || document.hidden || reduced.matches) return;
      if (!replay && (currentSleigh || flightTimer !== null)) return;
      stopFlight();
      const sleigh = document.createElement('span');
      sleigh.className = 'a2z-christmas-sleigh';
      const team = document.createElement('span');
      team.className = 'a2z-christmas-sleigh-team';
      team.textContent = '🦌 🛷🎅';
      sleigh.append(team);
      currentSleigh = sleigh;
      layer.append(sleigh);
      // One ten-second pass followed by a three-second empty gap.
      finishTimer = window.setTimeout(() => {
        sleigh.remove();
        currentSleigh = null;
        finishTimer = null;
        if (seasonEnded || layer.hidden || document.hidden || reduced.matches) return;
        flightTimer = window.setTimeout(() => {
          flightTimer = null;
          fly();
        }, 3000);
      }, 10000);
    };
    const buttons = [...document.querySelectorAll('[data-christmas-toggle]')];
    const effectSwitch = document.createElement('button');
    effectSwitch.type = 'button';
    effectSwitch.className = 'a2z-christmas-switch';
    effectSwitch.setAttribute('role', 'switch');
    effectSwitch.setAttribute('data-christmas-toggle', '');
    effectSwitch.textContent = '🎄 Christmas';
    const switchTrack = document.createElement('span');
    switchTrack.className = 'a2z-christmas-switch-track';
    switchTrack.setAttribute('aria-hidden', 'true');
    effectSwitch.append(switchTrack);
    // Keep the control outside the inert decoration layer so it remains usable.
    effectSwitch.hidden = true;
    document.body.append(effectSwitch);
    buttons.push(effectSwitch);
    if (styleLink) {
      styleLink.addEventListener('load', () => { effectSwitch.hidden = false; }, { once: true });
    }
    const apply = enabled => {
      layer.hidden = !enabled;
      buttons.forEach(button => {
        if (button === effectSwitch) {
          button.hidden = Boolean(styleLink && layer.style.display === 'none');
          button.setAttribute('aria-checked', String(enabled));
          button.setAttribute('aria-label', `Christmas effects: ${enabled ? 'on' : 'off'}`);
          button.title = `Turn Christmas effects ${enabled ? 'off' : 'on'}`;
        } else {
          button.hidden = false;
          button.setAttribute('aria-pressed', String(enabled));
          button.textContent = `Christmas effects: ${enabled ? 'on' : 'off'}`;
        }
      });
      if (!enabled) stopFlight();
      else if (!document.hidden) fly();
    };
    const replayButtons = [...document.querySelectorAll('[data-christmas-replay]')];
    replayButtons.forEach(button => {
      button.hidden = false;
      button.addEventListener('click', () => {
        if (layer.hidden) { write(local, preferenceKey, 'on'); apply(true); }
        fly(true);
      });
    });
    apply(read(local, preferenceKey) !== 'off');
    if (!layer.hidden) {
      const greetingKey = `a2z-christmas-greeting-${parts.year}-${parts.month}-${parts.day}`;
      if (!read(session, greetingKey)) {
        write(session, greetingKey, '1');
        const greeting = document.createElement('span');
        greeting.className = 'a2z-christmas-greeting';
        greeting.textContent = 'Merry Christmas, Team A2Z 🎄';
        layer.append(greeting);
        setTimeout(() => greeting.remove(), 4500);
      }
    }
    buttons.forEach(button => button.addEventListener('click', () => {
      const enabled = layer.hidden;
      write(local, preferenceKey, enabled ? 'on' : 'off');
      apply(enabled);
    }));
    const pause = () => {
      layer.classList.toggle('a2z-christmas-paused', document.hidden);
      if (document.hidden) stopFlight();
      else fly();
    };
    document.addEventListener('visibilitychange', pause);
    pause();
    reduced.addEventListener?.('change', () => {
      if (reduced.matches) stopFlight();
      else fly();
    });
    // Listen only to existing success announcements; never intercept form saves.
    const announcer = document.getElementById('app-announcer');
    if (announcer) {
      let previous = '';
      new MutationObserver(() => {
        const text = announcer.textContent.trim();
        if (text === previous) return;
        previous = text;
        if (layer.hidden || reduced.matches || !/^(?:appointment (?:added|updated|saved)\.|\d+ appointments created\.)$/i.test(text)) return;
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
      seasonEnded = true;
      stopFlight();
      layer.remove();
      effectSwitch.remove();
      [...buttons, ...replayButtons].forEach(button => { button.hidden = true; });
    }, Math.max(0, untilEnd));
  } catch (error) {
    console.warn('Seasonal decorations unavailable.', error);
  }
    });
  };
  if (document.querySelector('[data-calendar]')) {
    document.addEventListener('a2z:calendar-ready', startDecorations, { once: true });
  } else if (document.readyState === 'complete') {
    startDecorations();
  } else {
    window.addEventListener('load', startDecorations, { once: true });
  }
})();
