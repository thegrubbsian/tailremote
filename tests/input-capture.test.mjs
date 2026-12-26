import test from 'node:test';
import assert from 'node:assert/strict';
import { setImmediate } from 'node:timers/promises';
import { installInput } from '../web/input.js';

// Drive the desktop input boundary, including its real paste queue and held keys.
function viewer(t, options = {}) {
  const stage = Object.assign(new EventTarget(), { focus() {} });
  globalThis.window = new EventTarget();
  globalThis.document = Object.assign(new EventTarget(), { getElementById: () => null });
  t.after(() => {
    delete globalThis.window;
    delete globalThis.document;
  });
  const events = [];
  const rect = { left: 0, top: 0, width: 100, height: 100 };
  let option = 'AltRight';
  const input = installInput({
    stage, zoom: { frame: rect, viewport: rect }, touchViewer: false, softKeyboard: new EventTarget(),
    getHost: () => ({ platform: 'macos' }),
    getCaptureModifier: () => option,
    onCaptureEnd: () => { option = ''; },
    send({ type, action, code, modifiers }) {
      events.push(`${action === 'down' ? '+' : '-'}${code || type}:${modifiers}`);
    },
    onRemoteClipboardAction: () => { events.push('copy'); },
    ...options,
  });
  const dispatch = (type, fields) => stage.dispatchEvent(Object.assign(new Event(type, { cancelable: true }), fields));
  const down = (code, flags) => dispatch('keydown', { code, altKey: true, ...flags });
  const up = code => dispatch('keyup', { code, altKey: code !== 'AltRight' });
  const tap = code => { down(code); up(code); };
  const click = () => {
    const mouse = { button: 0, clientX: 10, clientY: 10, altKey: true };
    dispatch('mousedown', { ...mouse, buttons: 1 });
    window.dispatchEvent(Object.assign(new Event('mouseup'), { ...mouse, buttons: 0 }));
  };
  return { stage, input, events, down, up, tap, click };
}

test('captured copy and cut claim the remote clipboard before sending the shortcut', t => {
  const { down, up, tap, events } = viewer(t);
  down('AltRight');
  tap('KeyC');
  tap('KeyX');
  up('AltRight');
  assert.deepEqual(events, ['+MetaLeft:8', 'copy', '+KeyC:8', '-KeyC:8', 'copy', '+KeyX:8', '-KeyX:8', '-MetaLeft:0']);
});

for (const success of [true, false]) {
  test(`captured paste waits for sync and ${success ? 'preserves key order' : 'skips the failed paste'}`, async t => {
    const sync = Promise.withResolvers();
    let payload;
    const { down, up, events } = viewer(t, {
      onBeforePaste(ready) { payload = ready; return sync.promise; },
    });
    down('AltRight');
    down('KeyV');
    down('KeyV', { repeat: true });
    up('KeyV');
    up('AltRight');
    down('KeyA', { altKey: false });
    up('KeyA');
    assert.deepEqual(events, ['+MetaLeft:8']);
    assert.ok(payload instanceof Promise);
    assert.equal(await payload, undefined);
    sync.resolve(success);
    await setImmediate();
    assert.deepEqual(events, ['+MetaLeft:8', ...(success ? ['+KeyV:8', '-KeyV:8'] : []), '-MetaLeft:0', '+KeyA:0', '-KeyA:0']);
  });
}

test('Escape cancels the app switcher even when Option is released first', t => {
  const { down, tap, up, events } = viewer(t);
  down('AltRight');
  tap('Tab');
  down('Escape');
  up('AltRight');
  up('Escape');
  assert.deepEqual(events, ['+MetaLeft:8', '+Tab:8', '-Tab:8', '+Escape:8', '-MetaLeft:0', '-Escape:0']);
});

test('only a standalone Escape hold releases capture; blur cancels the timer', t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const { stage, down, up, tap, events } = viewer(t);
  down('Escape', { altKey: false });
  t.mock.timers.tick(1999);
  up('Escape');
  down('Escape', { altKey: false });
  stage.dispatchEvent(new Event('blur'));
  t.mock.timers.tick(2000);
  down('AltRight');
  tap('Tab');
  up('AltRight');
  assert.deepEqual(events, ['+Escape:0', '-Escape:0', '+MetaLeft:8', '+Tab:8', '-Tab:8', '-MetaLeft:0']);
  events.length = 0;
  down('Escape', { altKey: false });
  t.mock.timers.tick(2000);
  down('Escape', { repeat: true, altKey: false });
  up('Escape');
  tap('AltRight');
  assert.deepEqual(events, ['+AltRight:4', '-AltRight:0']);
});

test('clicks always use Command; temporary Control ends on the last arrow release', t => {
  const { down, up, tap, click, events } = viewer(t);
  down('AltRight');
  click();
  tap('Tab');
  click();
  down('ArrowUp');
  down('ArrowLeft');
  up('ArrowUp');
  click();
  up('ArrowLeft');
  click();
  up('AltRight');
  const commandClick = ['+pointer:8', '-pointer:8'];
  assert.deepEqual(events, [
    ...commandClick, '+MetaLeft:8', '+Tab:8', '-Tab:8', ...commandClick, '-MetaLeft:0',
    '+ControlLeft:2', '+ArrowUp:2', '+ArrowLeft:2', '-ArrowUp:2', ...commandClick,
    '-ArrowLeft:2', '-ControlLeft:0', ...commandClick,
  ]);
});

test('physical and captured Command share ownership in either release order', t => {
  const { down, up, tap, events } = viewer(t);
  down('MetaLeft', { metaKey: true, altKey: false });
  down('AltRight');
  tap('Tab');
  up('MetaLeft');
  tap('Tab');
  up('AltRight');
  down('AltRight');
  tap('Tab');
  down('MetaLeft', { metaKey: true });
  up('AltRight');
  down('KeyA', { metaKey: true, altKey: false });
  up('KeyA');
  up('MetaLeft');
  assert.deepEqual(events, [
    '+MetaLeft:8', '+Tab:8', '-Tab:8', '+Tab:8', '-Tab:8', '-MetaLeft:0',
    '+MetaLeft:8', '+Tab:8', '-Tab:8', '+KeyA:8', '-KeyA:8', '-MetaLeft:0',
  ]);
});

test('session retirement aborts pending paste, releases Command and disables capture', async t => {
  const sync = Promise.withResolvers();
  const { input, down, tap, events } = viewer(t, { onBeforePaste: () => sync.promise });
  down('AltRight');
  tap('KeyV');
  input.endSession();
  sync.resolve(true);
  await setImmediate();
  tap('AltRight');
  assert.deepEqual(events, ['+MetaLeft:8', '-MetaLeft:0', '+AltRight:4', '-AltRight:0']);
});
