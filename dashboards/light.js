'use strict';

const $ = id => document.getElementById(id);

function notify(message) {
  $('notice').textContent = message;
  $('notice').hidden = !message;
}

async function request(path, options) {
  let response;
  try {
    response = await fetch(path, { ...options, mode: 'same-origin', redirect: 'error' });
  } catch {
    throw new Error('No se pudo conectar con V4. Ábrelo de nuevo desde el escritorio para continuar.');
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof result.detail === 'string' ? result.detail : 'No se pudo guardar el cambio. Vuelve a intentarlo.');
  }
  return result;
}

function displayKey(configured) {
  $('key-state').textContent = configured
    ? 'Clave guardada en Windows. Solo rellena este campo si quieres cambiarla.'
    : 'Guardarla no genera cargos. El análisis usa la API de pago de Anthropic.';
}

$('key-form').addEventListener('submit', async event => {
  event.preventDefault();
  const field = $('credential');
  const body = field.value.trim();
  field.value = '';
  try {
    await request('/light/key', { method: 'POST', body });
    displayKey(true);
  } catch (error) {
    $('key-state').textContent = error.message;
    field.focus();
  }
});

$('quit').addEventListener('click', async () => {
  try {
    await request('/light/close', { method: 'POST' });
    $('quit').disabled = true;
    document.querySelector('.settings').hidden = true;
    notify('V4 está cerrado. Puedes cerrar esta pestaña y volver desde el acceso del escritorio.');
  } catch (error) {
    notify(error.message);
  }
});

request('/light/status').then(result => {
  displayKey(result.configured);
  if (result.alternate) notify('El puerto habitual estaba ocupado. V4 eligió otro libre. Puedes continuar aquí.');
}).catch(error => notify(error.message));
