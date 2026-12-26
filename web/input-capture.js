import { modifierBits } from './input-soft-keyboard.js';

// The input queue owns wire state. Only synthesize a transition when the
// corresponding physical key isn't already holding that same wire key.
export function createModifierCapture({ held, mapWireCode, key, keyTap, endCapture }) {
  let active = false;
  let synthetic = '';
  let escapeTimer = null;

  function selectModifier(next) {
    if (synthetic === next) return;
    if (synthetic && !held.has(mapWireCode(synthetic))) key('up', synthetic);
    synthetic = next;
    if (next && !held.has(mapWireCode(next))) key('down', next);
  }

  function handle(code, event, optionKey) {
    const down = event.type === 'keydown';
    if (escapeTimer !== null && (code !== 'Escape' || !down)) {
      clearTimeout(escapeTimer);
      escapeTimer = null;
      keyTap('Escape');
      if (code === 'Escape') return true;
    }
    // Ignore repeats after the long press has released capture.
    if (code === 'Escape' && event.repeat && !held.has(code)) return true;
    if (!optionKey) return false;
    if (code === optionKey) {
      active = down;
      if (!down) selectModifier('');
      return true;
    }
    if (!down || modifierBits[code]) return false;
    if (code === 'Escape' && !active && !held.size &&
        !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
      escapeTimer = setTimeout(endCapture, 2000);
      return true;
    }
    if (active && !(code === 'Escape' && synthetic)) {
      selectModifier(code.startsWith('Arrow') ? 'ControlLeft' : 'MetaLeft');
    }
    return false;
  }

  function afterKeyUp(code) {
    if (synthetic !== 'ControlLeft' || !code.startsWith('Arrow')) return;
    for (const other of held) if (other.startsWith('Arrow')) return;
    selectModifier('');
  }

  function modifiers(flags, pointer = false) {
    if (!active) return flags;
    if (!held.has('AltLeft') && !held.has('AltRight')) flags &= ~modifierBits.AltLeft;
    // Control is only for the arrow chord, never for a subsequent click.
    return flags | (pointer ? modifierBits.MetaLeft : (modifierBits[synthetic] || 0));
  }

  function reset() {
    clearTimeout(escapeTimer);
    escapeTimer = null;
    active = false;
    synthetic = '';
  }

  return {
    handle, afterKeyUp, modifiers, reset,
    get active() { return active; },
    get synthetic() { return synthetic; },
  };
}
