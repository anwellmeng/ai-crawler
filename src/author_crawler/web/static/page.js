'use strict';
// A placeholder page until the React one. Text goes in with textContent only.
const $ = (id) => document.getElementById(id);
const say = (text) => { $('message').textContent = text; };

async function call(method, path, body) {
  const options = { method, headers: { 'X-Requested-With': 'author-crawler' } };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const reply = await fetch(path, options);
  if (reply.status === 401) signedOut();
  const data = reply.status === 204 ? null : await reply.json().catch(() => null);
  if (!reply.ok) throw new Error((data && data.detail) || 'Something went wrong.');
  return data;
}

function signedOut() {
  $('signed-in').hidden = true;
  $('signed-out').hidden = false;
}

function showKey(status) {
  let text = 'No key saved.';
  if (status.configured) {
    text = `A key was saved on ${new Date(status.set_at).toLocaleDateString()}.`;
    if (status.state === 'rejected') text += ' Anthropic has since refused it: save a new one.';
  }
  $('key-status').textContent = text;
  $('remove-key').hidden = !status.configured;
}

function onSubmit(id, work) {
  $(id).addEventListener('submit', (event) => {
    event.preventDefault();
    say('Saving...');
    work().catch((error) => say(error.message));
  });
}

onSubmit('key-form', async () => {
  const key = $('key').value;
  $('key').value = '';
  showKey(await call('PUT', '/api/key', { key }));
  say('Key saved.');
});

onSubmit('settings-form', async () => {
  await call('PUT', '/api/settings', {
    reuse_days: Number($('reuse-days').value), time_zone: $('time-zone').value.trim(),
  });
  say('Settings saved.');
});

$('remove-key').addEventListener('click', () => {
  call('DELETE', '/api/key').then((status) => { showKey(status); say('Key removed.'); })
    .catch((error) => say(error.message));
});

$('sign-out').addEventListener('click', () => {
  call('POST', '/auth/logout').then(() => { signedOut(); say('Signed out.'); })
    .catch((error) => say(error.message));
});

async function start() {
  const reply = await fetch('/api/me');
  if (reply.status === 401) {
    signedOut();
    if (new URLSearchParams(location.search).get('signin') === 'refused') {
      say("This Google account isn't approved for Author Crawler.");
    }
    return;
  }
  if (!reply.ok) throw new Error('Something went wrong. Reload the page to try again.');
  const me = await reply.json();
  $('name').textContent = me.name || me.email;
  $('signed-in').hidden = false;
  showKey(await call('GET', '/api/key'));
  const settings = await call('GET', '/api/settings');
  $('reuse-days').value = settings.reuse_days;
  $('time-zone').value = settings.time_zone;
}

start().catch((error) => say(error.message));
