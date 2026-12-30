'use strict';

const $ = id => document.getElementById(id);
const nodes = selector => [...document.querySelectorAll(selector)];
const questions = {
  decision_deadline: '¿Para cuándo necesitas decidir?',
  success_metric: '¿Qué resultado sería un éxito y cómo lo medirías?',
  alternatives_options: '¿Entre qué opciones estás eligiendo?',
  constraints: '¿Qué requisito o límite no puedes pasar por alto?',
  stakeholder_audience: '¿A quién afecta la decisión?',
  evidence_source_material: '¿En qué datos o fuentes te basas?',
  monitoring_kill_criteria: '¿Qué señal te haría parar o cambiar de plan?',
  budget_resource_constraints: '¿Con qué presupuesto, tiempo o equipo cuentas?',
};
const steps = [
  'Entendiendo tu pregunta', 'Explorando posibles respuestas', 'Contrastando las opciones',
  'Revisando evidencia y riesgos', 'Preparando una recomendación', 'Comprobando los argumentos',
  'Definiendo cuándo revisar la decisión', 'Redactando el informe', 'Guardando el resultado',
];
let id = '', page = 1, busy = false, dirty = false, active = false, complete = false;
let configured = false, files = [], recent = [], saved = {}, info = null, runningSince = 0;
let pollTimer, clockTimer;
const path = suffix => '/projects/' + encodeURIComponent(id) + suffix;
const money = amount => 'USD ' + Number(amount).toFixed(2);
const node = (tag, value, className = '') => {
  const element = document.createElement(tag);
  element.textContent = value;
  element.className = className;
  return element;
};

function showMessage(element, message, kind = 'warning') {
  element.textContent = message;
  element.dataset.kind = kind;
  element.hidden = !message;
}

function notify(message, kind) {
  showMessage($('notice'), message, kind);
  if (message && kind !== 'ok') $('notice').focus();
}

async function request(url, options = {}) {
  let response;
  try {
    response = await fetch(url, { ...options, mode: 'same-origin', redirect: 'error', cache: 'no-store' });
  } catch {
    throw new Error('No se pudo conectar con V4. Ábrelo de nuevo desde el escritorio para continuar.');
  }
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof result.detail === 'string' ? result.detail : '';
    if (url.endsWith('/files')) throw new Error(uploadError(detail));
    if (response.status === 403) throw new Error('Abre V4 desde el acceso directo y vuelve a intentarlo.');
    if (/^(La decisión|El |Este uso|V4 |Comprueba|Revisa|Confirma|Guarda|No queda|No se |Pega|Elige|Abre |Hay |Espera|Termina|Escribe)/.test(detail)) {
      throw new Error(detail);
    }
    throw new Error(response.status === 409
      ? 'La decisión cambió o sigue en curso. Ábrela de nuevo desde Mis decisiones.'
      : 'No se pudo guardar el cambio. Conserva el texto, revisa el espacio disponible y vuelve a intentarlo.');
  }
  return result;
}

function change(url, body, method = 'POST') {
  return request(url, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
}

// A pending save or navigation owns its snapshot until the whole action settles.
// Leave unrelated controls (including file selection) and pre-disabled fields alone.
const lockedEditors = new Set();
function lockDraft() {
  for (const field of nodes('#p1 :is(input, textarea, select, #save):enabled, #follow textarea:enabled')) {
    lockedEditors.add(field);
    field.disabled = true;
  }
}

async function perform(task) {
  if (busy) return;
  busy = true;
  notify('');
  $('workspace').setAttribute('aria-busy', 'true');
  try { await task(); }
  catch (error) { notify(error.message); }
  finally {
    for (const field of lockedEditors) field.disabled = false;
    lockedEditors.clear();
    busy = false;
    $('workspace').removeAttribute('aria-busy');
  }
}

function setKeyStatus(hasKey) {
  configured = hasKey;
  $('key-state').textContent = hasKey
    ? 'Clave guardada en Windows. Escribe otra solo si quieres sustituirla.'
    : 'Guardarla no genera cargos. El análisis usa la API de pago de Anthropic.';
}

function openKey() {
  setKeyStatus(configured);
  $('credentials').showModal();
  $('credential').focus();
}

$('key-form').addEventListener('submit', async event => {
  event.preventDefault();
  const field = $('credential');
  const body = field.value.trim();
  field.value = '';
  try {
    await request('/light/key', { method: 'POST', body });
    setKeyStatus(true);
    $('credentials').close();
    if (page === 3 && !active) {
      const cap = $('limit').value, choice = $('risk-check').value;
      await perform(async () => {
        const previous = info;
        await review();
        if (info !== previous && sameInput(previous, info) && previous.cap === info.cap) {
          $('limit').value = cap;
          $('risk-check').value = choice;
        }
      });
    } else {
      notify('Clave guardada en Windows. Aún no se ha hecho ningún envío con esta clave.', 'ok');
    }
  } catch (error) {
    $('key-state').textContent = error.message;
    field.focus();
  }
});
$('credentials').addEventListener('close', () => { $('credential').value = ''; });
$('settings-open').onclick = openKey;
$('key-inline').onclick = openKey;
nodes('[data-close]').forEach(button => { button.onclick = () => $(button.dataset.close).close(); });

function show(pageNumber, focus = true) {
  page = pageNumber;
  for (let i = 1; i <= 4; i++) $('p' + i).hidden = i !== page;
  for (const step of nodes('.steps button')) {
    const number = Number(step.dataset.page);
    step.classList.toggle('past', number < page);
    if (number === page) step.setAttribute('aria-current', 'step');
    else step.removeAttribute('aria-current');
    step.disabled = active || number === page || (number === 4 && (!complete || dirty));
  }
  $('intro').hidden = page !== 1;
  $('context').hidden = page === 1;
  $('recents').hidden = page !== 1 || !recent.length;
  $('edit').hidden = active;
  $('side-title').textContent = saved.project_name || '';
  $('side-info').textContent = files.length === 1 ? '1 archivo adjunto' : files.length + ' archivos adjuntos';
  $('privacy').textContent = active ? 'El análisis está en curso con Anthropic.'
    : page === 4 ? 'La decisión y el informe están guardados en este equipo.'
      : 'Nada sale del equipo hasta que confirmes el envío.';
  $('before').hidden = active;
  $('in-progress').hidden = !active;
  for (const name of ['quit', 'projects-open', 'settings-open']) $(name).disabled = active;
  if (focus) {
    const heading = page === 3 ? $(active ? 'in-progress' : 'before').querySelector('h1')
      : $('p' + page).querySelector('h1');
    heading.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  }
}

function formData() {
  const brief = $('brief').value.trim();
  return {
    project_name: $('name').value.trim() || brief.replace(/\s+/g, ' ').slice(0, 72),
    brief, data: $('data').value.trim(), output_language: $('language').value,
    report_mode: $('format').value,
  };
}

function loadForm(state = {}) {
  $('name').value = state.project_name || '';
  $('brief').value = state.brief || '';
  $('data').value = state.data || '';
  $('language').value = state.output_language || 'es-MX';
  $('format').value = state.report_mode || 'decision_memo_pilot_plan';
  $('risk').value = state.risk_classification || 'minimal_risk';
  $('more').open = false;
  saved = { ...formData(), risk: $('risk').value };
  $('save').textContent = id ? 'Guardado' : 'Guardar borrador';
  dirty = false;
  $('featured').replaceChildren();
  $('questions').replaceChildren();
  $('extra-questions').open = false;
  $('preview').replaceChildren();
  info = null;
  showMessage($('upload-status'), '');
}

function markDirty() {
  dirty = true;
  if ($('notice').dataset.kind === 'ok') notify('');
  $('save').textContent = 'Guardar cambios';
  document.querySelector('.steps [data-page="4"]').disabled = true;
}

$('p1').addEventListener('input', markDirty);
$('follow').addEventListener('input', markDirty);
window.addEventListener('beforeunload', event => {
  if (dirty || busy) {
    event.preventDefault();
    event.returnValue = true;
  }
});

async function saveForm() {
  const values = formData();
  if (!values.brief) {
    if (page === 1) $('brief').reportValidity();
    throw new Error('Escribe tu decisión para poder guardarla.');
  }
  lockDraft();
  const risk = $('risk').value;
  if (!id) {
    const { project_name: name, ...rest } = values;
    const created = await change('/projects', {
      ...rest, name, risk_classification: risk, risk_rationale: 'Guided input',
    });
    id = created.project_id;
  } else {
    const edits = Object.fromEntries(Object.entries(values).filter(([k, v]) => v !== saved[k]));
    if (Object.keys(edits).length) await change(path('/input'), edits, 'PATCH');
    if (risk !== saved.risk) await saveRisk(risk);
  }
  saved = { ...values, risk };
  $('name').value = values.project_name;
  $('save').textContent = 'Guardado';
  dirty = false;
}

async function saveRisk(risk) {
  await change(path('/risk-classification'), { classification: risk, rationale: 'Reviewed by the operator' });
  $('risk').value = saved.risk = risk;
}

async function listProjects() {
  const all = await request('/projects');
  recent = all.filter(item => item.project_type === 'strategic_audit');
  function populate(list, entries) {
    list.replaceChildren();
    for (const item of entries) {
      const button = node('button', item.name);
      const statuses = Object.values(item.phase_status);
      const label = statuses.includes('running') ? 'En curso' : statuses.includes('failed') ? 'Para reanudar'
        : statuses.includes('stale') ? 'Con cambios' : item.phase_status.report === 'completed' ? 'Ver resultado' : 'Borrador';
      button.append(node('small', label));
      button.onclick = () => perform(async () => {
        $('projects').close();
        await openProject(item.project_id);
      });
      const li = node('li', '');
      li.append(button);
      list.append(li);
    }
    if (!entries.length) list.append(node('li', 'Tus decisiones guardadas aparecerán aquí.', 'hint'));
  }
  populate($('list'), recent);
  populate($('recent'), recent.slice(0, 2));
  $('recents').hidden = page !== 1 || !recent.length;
}

async function keepDraft() {
  if (dirty && page === 1) return saveForm();
  if (dirty && page === 2) return saveAnswers();
  lockDraft();
}

async function openProject(projectId) {
  await keepDraft();
  const url = '/projects/' + encodeURIComponent(projectId);
  const [state, status, uploaded] = await Promise.all([
    request(url + '/state'), request('/light' + url), request(url + '/files'),
  ]);
  id = projectId;
  loadForm(state);
  files = uploaded.files;
  complete = status.complete;
  if (status.active) return watch(status);
  if (complete) return result(status);
  if (status.failed || status.done) return review();
  show(1);
}

function renderQuestions(cycle) {
  $('featured').replaceChildren();
  $('questions').replaceChildren();
  $('extra-questions').open = false;
  const all = cycle.latest_cycle?.questions || [];
  $('follow').hidden = !all.length;
  $('extra-questions').hidden = all.length <= 1;
  for (const [i, question] of all.entries()) {
    const field = node('textarea', '');
    field.rows = 2;
    field.id = 'answer-' + i;
    field.dataset.question = question.question_id;
    const answer = cycle.answers.filter(a => a.question_id === question.question_id).at(-1);
    field.value = field.defaultValue = answer?.status === 'answered' ? answer.answer_text : '';
    const label = node('label', questions[question.source_gap] || '¿Qué más conviene tener en cuenta?');
    label.htmlFor = field.id;
    $(i === 0 ? 'featured' : 'questions').append(label, field);
  }
}

async function saveAnswers() {
  lockDraft();
  for (const field of nodes('#follow textarea')) {
    const value = field.value.trim();
    if (value === field.defaultValue) continue;
    await change(path('/clarifications/answers'), {
      question_id: field.dataset.question, status: value ? 'answered' : 'unavailable', answer_text: value,
    });
    field.defaultValue = value;
  }
  dirty = false;
}

function uploadError(detail) {
  if (/byte|size|exceed/i.test(detail)) return 'El archivo es demasiado grande. Divídelo en archivos de hasta 5 MB.';
  return 'No se pudo leer el archivo. Revisa que tenga texto seleccionable y que no esté protegido por contraseña.';
}

function renderFiles() {
  $('files').replaceChildren();
  for (const item of files) {
    const li = node('li', '');
    const name = node('div', item.filename);
    name.append(node('small', 'Guardado en este equipo'));
    const remove = node('button', 'Quitar', 'text');
    remove.setAttribute('aria-label', 'Quitar ' + item.filename);
    remove.onclick = () => perform(async () => {
      await request(path('/files/' + encodeURIComponent(item.file_id)), { method: 'DELETE' });
      files = files.filter(file => file.file_id !== item.file_id);
      complete = false;
      renderFiles();
      showMessage($('upload-status'), 'Archivo retirado de esta decisión.', 'ok');
    });
    li.append(name, remove);
    $('files').append(li);
  }
  show(2, false);
}

async function upload(file) {
  const form = new FormData();
  form.append('file', file);
  const result = await request(path('/files'), { method: 'POST', body: form });
  files.push(result.manifest);
  complete = false;
  renderFiles();
}

$('pick').onclick = () => $('picker').click();
$('picker').onchange = () => perform(async () => {
  const file = $('picker').files[0];
  $('picker').value = '';
  if (file) await upload(file);
});

function showPreview(data) {
  info = data;
  complete = active = false;
  setKeyStatus(data.configured);
  $('preview-brief').textContent = data.brief;
  const preview = $('preview');
  preview.replaceChildren();
  const add = (name, text) => {
    preview.append(node('h2', name), node('p', text));
  };
  add('Nombre', data.name);
  if (data.data) add('Contexto', data.data);
  for (const answer of data.answers) {
    const field = nodes('#follow textarea').find(f => f.dataset.question === answer.question);
    add(field?.labels[0]?.textContent || 'Respuesta adicional', answer.text);
  }
  for (const source of data.sources) add(source.name || 'Documento', source.parts.join('\n\n'));
  add('Además', 'V4 combina el contenido pertinente con instrucciones de análisis, referencias internas y las conclusiones de los pasos anteriores. Se envía texto, no los archivos originales.');
  $('preview-label').textContent = 'Ver contenido · ' + data.sources.length + (data.sources.length === 1 ? ' fuente' : ' fuentes');
  $('sensitive').hidden = !data.sensitive;
  $('risk-check').value = '';
  $('limit').value = data.cap.toFixed(2);
  $('cost').textContent = money(data.estimate);
  $('consumed').textContent = (configured ? 'Clave guardada en Windows. ' : '') +
    (data.spent ? 'Usado hasta ahora ' + money(data.spent) + '. ' : '') +
    (data.reserved ? 'Reserva por respuestas sin confirmar ' + money(data.reserved) + '. Se descuenta del disponible.' : '');
  showMessage($('problem'), data.message);
  showMessage($('block'), data.blocked);
  $('missing-key').hidden = configured;
  $('run').textContent = data.failed || data.done ? 'Confirmar y reanudar' : 'Confirmar y analizar';
  $('run').disabled = !!data.blocked || !configured;
  show(3);
}

async function review() {
  const value = await request('/light' + path('?review=true'));
  if (value.active) return watch(value);
  if (value.complete) return result(value);
  showPreview(value);
}

for (const option of $('risk').options) $('risk-check').append(option.cloneNode(true));
$('risk-check').onchange = () => $('risk-check').setCustomValidity('');
$('limit').oninput = () => $('limit').setCustomValidity('');

function sameInput(a, b) {
  return ['revision', 'name', 'brief', 'data', 'answers', 'sources', 'spent', 'reserved', 'done', 'estimate', 'sensitive']
    .every(field => JSON.stringify(a[field]) === JSON.stringify(b[field]));
}

async function confirmReview() {
  const cap = $('limit').valueAsNumber;
  const risk = info.sensitive ? $('risk-check').value : info.risk;
  if (!risk) {
    $('risk-check').setCustomValidity('Elige el nivel de riesgo para esta decisión.');
    $('risk-check').reportValidity();
    return;
  }
  if (!(cap > info.spent + info.reserved)) {
    $('limit').setCustomValidity('El tope debe superar el importe consumido y la reserva.');
  }
  if (!$('limit').reportValidity()) return;
  let token = info.review;
  if (cap !== info.cap || risk !== info.risk) {
    if (cap !== info.cap) await change(path('/budget'), { max_total_cost_usd: cap });
    if (risk !== info.risk) await saveRisk(risk);
    const current = await request('/light' + path('?review=true'));
    if (current.complete || current.active) return review();
    if (!sameInput(info, current) || current.blocked || current.cap !== cap || current.risk !== risk) {
      showPreview(current);
      notify('Se ha actualizado la decisión. Revisa el contenido antes de confirmar.');
      return;
    }
    token = current.review;
  }
  $('run').disabled = true;
  try {
    await request(path('/run'), { method: 'POST', headers: { 'X-V4-Review': token, 'X-V4-Risk': risk } });
    watch({ done: info.done, steps: info.steps });
  } catch (error) {
    $('run').disabled = false;
    await review();
    throw error;
  }
}

function fillProgress(data) {
  $('progress').max = data.steps;
  $('progress').value = data.done;
  $('done').textContent = data.done + ' de ' + data.steps + ' pasos listos';
  $('progress-text').textContent = steps[data.done] || 'Guardando el resultado';
}

function updateClock() {
  const seconds = Math.max(0, Math.floor((Date.now() - runningSince) / 1000));
  $('elapsed').textContent = [Math.floor(seconds / 60), seconds % 60].map(n => String(n).padStart(2, '0')).join(':');
}

function watch(data) {
  active = true;
  complete = false;
  runningSince = data.started ? Date.parse(data.started) : Date.now();
  clearInterval(clockTimer);
  clearTimeout(pollTimer);
  clockTimer = setInterval(updateClock, 1000);
  updateClock();
  fillProgress(data);
  show(3);
  pollTimer = setTimeout(checkProgress, 600);
}

async function checkProgress() {
  try {
    const data = await request('/light' + path(''));
    if (!data.active) {
      clearInterval(clockTimer);
      active = false;
      if (data.complete) return result(data);
      return await review();
    }
    fillProgress(data);
    if (data.started) runningSince = Date.parse(data.started);
    pollTimer = setTimeout(checkProgress, 1200);
  } catch (error) {
    clearInterval(clockTimer);
    active = false;
    show(3, false);
    $('run').disabled = true;
    notify(error.message + ' Vuelve a abrir la decisión para comprobar el último avance.');
  }
}

function result(data) {
  complete = true;
  active = false;
  const summary = data.result;
  for (const field of ['recommendation', 'why', 'change', 'risks', 'next']) {
    $(field === 'next' ? 'action' : field).textContent = summary[field] || 'El informe no especifica este punto. Revísalo antes de decidir.';
  }
  for (const format of ['pdf', 'docx']) $(format).href = path('/export/' + format);
  show(4);
  $('side-info').textContent = 'Análisis guardado · ' + money(data.spent) + ' de ' + money(data.cap);
}

async function navigate(target) {
  if (active || target === page) return;
  if (page === 1) await saveForm();
  if (page === 2) await saveAnswers();
  if (target === 1) return show(1);
  if (target === 2) {
    const [uploaded, cycle] = await Promise.all([
      request(path('/files')), change(path('/clarifications/cycles'), {}),
    ]);
    files = uploaded.files;
    renderQuestions(cycle);
    renderFiles();
    show(2);
    return;
  }
  return review();
}

nodes('[data-page]').forEach(button => {
  button.onclick = () => perform(() => navigate(Number(button.dataset.page)));
});
$('next').onclick = () => perform(() => navigate(2));
$('to-review').onclick = () => perform(() => navigate(3));
$('run').onclick = () => perform(confirmReview);
$('save').onclick = () => perform(async () => {
  const label = $('save').textContent;
  $('save').textContent = 'Guardando…';
  try { await saveForm(); }
  catch (error) {
    $('save').textContent = label;
    throw error;
  }
  await listProjects();
  notify('Decisión guardada. Puedes retomarla en Mis decisiones.', 'ok');
});
$('projects-open').onclick = () => perform(async () => {
  await keepDraft();
  await listProjects();
  $('projects').showModal();
});
$('new').onclick = () => {
  $('projects').close();
  id = '';
  files = [];
  complete = false;
  loadForm();
  show(1);
  $('brief').focus();
};
$('advanced').addEventListener('click', event => {
  if (!dirty && !busy) return;
  event.preventDefault();
  perform(async () => {
    await keepDraft();
    location.assign('/advanced');
  });
});
$('quit').onclick = () => perform(async () => {
  await keepDraft();
  await request('/light/close', { method: 'POST' });
  clearTimeout(pollTimer);
  clearInterval(clockTimer);
  for (const element of [$('steps'), $('workspace'), document.querySelector('.bar nav')]) element.hidden = true;
  notify('V4 está cerrado. Puedes cerrar esta pestaña y volver desde el acceso del escritorio.', 'ok');
});
loadForm();
perform(async () => {
  const status = await request('/light/status');
  setKeyStatus(status.configured);
  if (status.alternate) notify('El puerto habitual estaba ocupado. V4 eligió otro libre. Puedes continuar aquí.', 'ok');
  await listProjects();
});
