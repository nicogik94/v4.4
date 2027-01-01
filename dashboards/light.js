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
const money = amount => 'USD\u00a0' + Number(amount).toFixed(2);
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
    if (url.endsWith('/files') && response.status === 400) {
      throw new Error(uploadError(detail, result.detail?.read_issues));
    }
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
  for (const field of nodes('#p1 :is(input, textarea, select, #save):enabled, #compare-panel button:enabled, #follow textarea:enabled')) {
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

function updateCosts() {
  const fields = nodes('#options .option-name');
  const compare = fields.length === 2 && $('compare-cost').checked;
  $('cost-choice').hidden = fields.length !== 2;
  $('cost-terms').hidden = !compare;
  $('time-benefit').hidden = $('already-included').checked;
  $('add-option').hidden = compare || fields.length >= 8;
  nodes('#quotes legend').forEach((label, i) => {
    label.textContent = fields[i]?.value.trim() || 'Opción ' + (i + 1);
  });
}

function loadCosts(terms) {
  $('compare-cost').checked = Boolean(terms);
  $('deadline').value = terms?.deadline ?? '';
  $('time-unit').value = terms?.unit ?? 'day';
  $('currency').value = terms?.currency ?? 'MXN';
  $('usable-time').value = terms?.usable_time ?? '';
  $('time-value').value = terms?.time_value ?? '';
  $('already-included').checked = Boolean(terms?.already_included);
  $('quotes').replaceChildren();
  const rows = nodes('#options .option');
  for (const [i, quote] of (terms?.quotes || []).entries()) {
    const field = rows[i].quoteField;
    field.querySelector('.cost').value = quote.cost ?? '';
    field.querySelector('.duration').value = quote.duration ?? '';
    if ((quote.basis && quote.basis !== 'total') || (quote.unit && quote.unit !== terms.unit) ||
        (quote.currency && quote.currency !== terms.currency)) {
      // Never reinterpret a heterogeneous API quotation as a total in the common unit.
      field.originalQuote = quote;
      field.querySelector('.cost').value = '';
      field.querySelector('.duration').value = '';
      field.append(node('p', 'Se conserva la oferta con otra base o unidad. Para reemplazarla, completa costo y tiempo en las unidades comunes.', 'hint'));
    }
  }
}
$('compare-cost').onchange = $('already-included').onchange = updateCosts;
$('options').addEventListener('input', updateCosts);

function magnitude(field) {
  const value = field.value.trim();
  if (!value) return null;
  if (!/^\d{1,10}([.]\d{1,6})?$/.test(value)) {
    $('compare-panel').open = true;
    field.focus();
    throw new Error('Usa números desde cero y punto decimal, sin símbolos ni separadores de miles.');
  }
  return value;
}

function costData() {
  const rows = nodes('#options .option');
  if (!$('compare-cost').checked || rows.length !== 2) return null;
  const currency = $('currency').value.trim().toUpperCase();
  if (!/^[A-Z]{3}$/.test(currency)) throw new Error('Escribe la moneda con tres letras, por ejemplo MXN.');
  const unit = $('time-unit').value;
  const included = $('already-included').checked;
  return {
    quotes: rows.map(row => {
      const field = row.quoteField;
      const cost = magnitude(field.querySelector('.cost'));
      const duration = magnitude(field.querySelector('.duration'));
      if (field.originalQuote && cost == null && duration == null) return field.originalQuote;
      if (field.originalQuote && (cost == null || duration == null)) {
        throw new Error('Para reemplazar la oferta con otra unidad, completa costo y tiempo.');
      }
      return {cost, duration, currency, unit, basis: 'total'};
    }),
    deadline: magnitude($('deadline')), currency, unit,
    usable_time: included ? null : magnitude($('usable-time')),
    time_value: included ? null : magnitude($('time-value')),
    already_included: included,
  };
}

function refreshOptions() {
  const options = nodes('#options .option');
  $('start-options').hidden = options.length > 0;
  $('comparison').hidden = !options.length;
  if (options.length === 2) {
    const fields = options.map(row => row.quoteField);
    const previous = nodes('#quotes .offer');
    if (previous.some((field, i) => field !== fields[i])) {
      // The reusable lead and its value belonged to the previous pair.
      $('usable-time').value = $('time-value').value = '';
      $('already-included').checked = false;
    }
    $('quotes').replaceChildren(...fields);
  }
  updateCosts();
  options.forEach((row, i) => {
    row.querySelector('legend').textContent = 'Opción ' + (i + 1);
    row.querySelector('.remove-option').hidden = options.length <= 2;
    row.querySelector('.add-condition').hidden = row.querySelectorAll('.condition').length >= 10;
  });
}

function addCondition(row, value = {}) {
  const item = $('condition-template').content.firstElementChild.cloneNode(true);
  item.querySelector('.condition-name').value = value.name || '';
  item.querySelector('.condition-status').value = value.status || 'unknown';
  item.querySelector('.condition-evidence').value = value.evidence || '';
  item.querySelector('.remove-condition').onclick = () => { item.remove(); refreshOptions(); markDirty(); };
  row.querySelector('.requirements').append(item);
  return item;
}

function addOption(value = {}) {
  const row = $('option-template').content.firstElementChild.cloneNode(true);
  // Keep the offer (including any original API units) with its option even
  // while the cost panel is hidden or a third alternative is being edited.
  row.quoteField = $('quote-template').content.firstElementChild.cloneNode(true);
  row.querySelector('.option-name').value = value.name || '';
  for (const item of value.requirements || []) addCondition(row, item);
  row.querySelector('.add-condition').onclick = () => {
    addCondition(row).querySelector('input').focus();
    refreshOptions();
    markDirty();
  };
  row.querySelector('.remove-option').onclick = () => { row.remove(); refreshOptions(); markDirty(); };
  $('options').append(row);
  return row;
}

function loadOptions(value) {
  $('options').replaceChildren();
  $('owner').value = value?.owner || '';
  for (const option of value?.options || []) addOption(option);
  loadCosts(value?.economics);
  refreshOptions();
  $('compare-panel').open = Boolean(value);
}
$('start-options').onclick = () => {
  loadOptions({options: [{}, {}]});
  $('options').querySelector('input').focus();
  markDirty();
};
$('add-option').onclick = () => { addOption().querySelector('input').focus(); refreshOptions(); markDirty(); };
$('clear-options').onclick = () => { loadOptions(null); markDirty(); };

function optionData() {
  const options = nodes('#options .option').map(row => ({
    name: row.querySelector('.option-name').value.trim(),
    requirements: Array.from(row.querySelectorAll('.condition'), item => ({
      name: item.querySelector('.condition-name').value.trim(),
      status: item.querySelector('.condition-status').value,
      evidence: item.querySelector('.condition-evidence').value.trim(),
    })),
  }));
  if (!options.length) return null;
  const names = options.map(o => o.name.toLowerCase().replace(/\s+/g, ' ').replace(/\.+$/, ''));
  if (names.some(n => !n || /[#*<>\[\]]/.test(n)) || new Set(names).size !== names.length ||
      options.some(o => o.requirements.some(r => !r.name))) {
    $('compare-panel').open = true;
    throw new Error('Pon un nombre distinto a cada opción y completa los requisitos o quítalos.');
  }
  return {options, owner: $('owner').value.trim(), economics: costData()};
}

function formData() {
  const brief = $('brief').value.trim();
  return {
    project_name: $('name').value.trim() || brief.replace(/\s+/g, ' ').slice(0, 72),
    brief, data: $('data').value.trim(), output_language: $('language').value,
    report_mode: $('format').value,
    confidential: $('confidential').checked,
    comparison: optionData(),
  };
}

function loadForm(state = {}) {
  forgetFolder();
  $('name').value = state.project_name || '';
  $('brief').value = state.brief || '';
  $('data').value = state.data || '';
  $('language').value = state.output_language || 'es-MX';
  $('format').value = state.report_mode || 'decision_memo_pilot_plan';
  $('confidential').checked = state.confidential !== false;
  $('web-search').checked = false;
  $('risk').value = state.risk_classification || 'minimal_risk';
  $('more').open = false;
  loadOptions(state.comparison);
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
    const edits = Object.fromEntries(Object.entries(values).filter(([k, v]) => JSON.stringify(v) !== JSON.stringify(saved[k])));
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

function pageRanges(pages) {
  const ranges = [];
  for (const n of pages) {
    const previous = ranges.at(-1);
    if (previous && n === previous[1] + 1) previous[1] = n;
    else ranges.push([n, n]);
  }
  return ranges.map(([a, b]) => a === b ? String(a) : a + '–' + b).join(', ');
}

function readingNotes(issues = {}) {
  const remarks = [];
  if (issues.missing_pages?.length) {
    remarks.push('Páginas sin texto legible (' + pageRanges(issues.missing_pages) +
      '). Quita las páginas en blanco o usa reconocimiento de texto (OCR) y vuelve a adjuntar el PDF.');
  }
  if (issues.image_pages?.length) {
    remarks.push('Solo se lee el texto. Hay imágenes en las páginas ' + pageRanges(issues.image_pages) +
      '. Si contienen datos, añade una transcripción.');
  }
  if (issues.unchecked_images?.length) {
    remarks.push('Revisa las imágenes de las páginas ' + pageRanges(issues.unchecked_images) + '.');
  }
  if (issues.outside_body?.length) {
    const labels = {
      images: 'imágenes u objetos', text_boxes: 'cuadros de texto', notes: 'notas o comentarios',
      changes: 'cambios pendientes', controls: 'campos especiales', margins: 'encabezados o pies de página',
    };
    remarks.push('Quedaron fuera ' + issues.outside_body.map(key => labels[key]).join(', ') +
      '. Si importan, pasa su contenido al cuerpo del documento y vuelve a adjuntarlo.');
  }
  if (issues.other_sheets?.length) remarks.push('Hojas sin leer · ' + issues.other_sheets.join(', ') + '.');
  return remarks.join(' ');
}

function uploadError(detail, issues) {
  const notes = readingNotes(issues);
  if (notes) return notes;
  if (/max_document_chunks|text characters|document_chars/i.test(detail)) {
    return 'El texto supera los 160,000 caracteres o 160 bloques. Divide la revisión en varias decisiones. No se adjuntó una copia recortada.';
  }
  if (/byte upload limit/i.test(detail)) return 'El archivo supera 5 MB. Reduce su tamaño o divídelo en archivos de hasta 5 MB.';
  if (/unsupported (file|media)/i.test(detail)) return 'Usa un archivo PDF, DOCX, TXT, MD, CSV o XLSX.';
  if (/UTF-8/i.test(detail)) return 'Guarda el texto con codificación UTF-8 y vuelve a adjuntarlo.';
  if (/rows|csv|sheet|xlsx/i.test(detail)) return 'Revisa que la primera hoja visible tenga encabezados y filas con datos. También puedes guardar la tabla como TXT.';
  if (/storage/i.test(detail)) return 'Comprueba el espacio disponible en el equipo y vuelve a adjuntar el archivo.';
  return 'No se pudo leer el archivo. Revisa que tenga texto seleccionable y que no esté protegido por contraseña.';
}

function fileDetails(file) {
  const summary = file.parse_summary;
  let description = 'Texto guardado';
  let note = readingNotes(summary.read_issues);
  if (summary.page_count) description = summary.page_count + (summary.page_count === 1 ? ' página' : ' páginas');
  if (['csv', 'xlsx'].includes(summary.parser_kind)) {
    description = (summary.sheet_name ? 'Hoja «' + summary.sheet_name + '» · ' : '') + summary.row_count + ' filas leídas';
    note += ' Solo se usan muestras de hasta 200 filas con un máximo de 5 filas por bloque y 4 datos por fila. Se omiten las hojas ocultas. Para incluir todos los valores, adjunta la tabla como TXT.';
  }
  return [description, note.trim()];
}

function renderFiles() {
  $('files').replaceChildren();
  for (const item of files) {
    const li = node('li', '');
    const [description, note] = fileDetails(item);
    const name = node('div', item.filename);
    name.append(node('small', description));
    if (note) name.append(node('small', note, 'caution'));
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

async function attach(selected) {
  if (!selected.length) return;
  const errors = [];
  for (const file of selected) {
    try {
      if (file.size > 5_000_000) throw new Error(uploadError('byte upload limit'));
      showMessage($('upload-status'), 'Leyendo «' + file.name + '»…', 'ok');
      const form = new FormData();
      // Never include the selected directory or a relative path in a request.
      form.append('file', file, file.name);
      const result = await request(path('/files'), { method: 'POST', body: form });
      files.push(result.manifest);
      complete = false;
    } catch (error) {
      errors.push('No se adjuntó «' + file.name + '». ' + error.message);
    }
  }
  renderFiles();
  showMessage($('upload-status'), errors.join('\n'));
  const warning = $('files').querySelector('.caution');
  if (warning) warning.scrollIntoView({ block: 'nearest' });
  else $('files').scrollTop = $('files').scrollHeight;
}

$('pick').onclick = () => $('picker').click();
$('picker').onchange = () => {
  const selected = [...$('picker').files];
  $('picker').value = '';
  perform(() => attach(selected));
};

function overDocuments() {
  return page === 2 && !busy && !document.querySelector('dialog[open]');
}

window.addEventListener('dragover', event => {
  if (!event.dataTransfer.types.includes('Files')) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = overDocuments() ? 'copy' : 'none';
  $('upload-box').classList.toggle('drag', overDocuments());
});
window.addEventListener('dragleave', event => {
  if (!event.relatedTarget) $('upload-box').classList.remove('drag');
});
window.addEventListener('drop', event => {
  $('upload-box').classList.remove('drag');
  if (!event.dataTransfer.types.includes('Files')) return;
  event.preventDefault();
  if (overDocuments()) perform(() => attach([...event.dataTransfer.files]));
});
document.addEventListener('paste', event => {
  if (!overDocuments() || event.target.closest('input,textarea,[contenteditable]')) return;
  const selected = [...(event.clipboardData?.files || [])];
  if (!selected.length) return;
  event.preventDefault();
  perform(() => attach(selected));
});

// Keep names and handles in this tab, only for the current decision. Read a
// file's contents only after the operator chooses that individual result.
let entries = [], folderGeneration = 0, folderName = '', scanning = false, skipped = 0;
const supported = /\.(?:pdf|docx|txt|md|csv|xlsx)$/i;
const fold = text => text.normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();

function forgetFolder() {
  folderGeneration++;
  entries = [];
  folderName = '';
  scanning = false;
  skipped = 0;
  $('folder-input').value = $('filename').value = '';
  $('matches').replaceChildren();
  $('search-status').textContent = '';
}

function filterNames() {
  const query = fold($('filename').value.trim());
  const matches = $('matches');
  matches.replaceChildren();
  const status = $('search-status');
  if (!folderName) {
    status.textContent = 'Elige una carpeta para buscar en ella y en sus subcarpetas.';
    return;
  }
  let count = 0;
  for (const entry of entries) {
    if (!fold(entry.name).includes(query)) continue;
    if (++count > 40) continue;
    const li = node('li', '');
    const add = node('button', entry.name);
    add.append(node('small', entry.parent));
    add.onclick = () => perform(async () => {
      let file;
      try { file = entry.handle ? await entry.handle.getFile() : entry.file; }
      catch {
        status.textContent = 'No se pudo abrir ese archivo. Vuelve a elegir la carpeta.';
        return;
      }
      $('finder').close();
      await attach([file]);
    });
    li.append(add);
    matches.append(li);
  }
  status.textContent = folderName + ' · ' + (scanning ? 'Buscando… ' : '') +
    (count ? (count > 40 ? 'Primeros 40 de ' + count + '. Escribe más letras.' :
      count + (count === 1 ? ' coincidencia' : ' coincidencias')) : 'Sin coincidencias') +
    (skipped ? ' · Algunas carpetas no se pudieron leer.' : '');
}

async function collectNames(directory, parent, generation) {
  try {
    for await (const handle of directory.values()) {
      if (generation !== folderGeneration) return;
      if (handle.kind === 'directory') {
        await collectNames(handle, parent + '/' + handle.name, generation);
      } else if (supported.test(handle.name)) {
        entries.push({ name: handle.name, parent, handle });
        if (entries.length % 250 === 0) filterNames();
      }
    }
  } catch {
    if (generation === folderGeneration) skipped++;
  }
}

$('find').onclick = () => {
  filterNames();
  $('finder').showModal();
  $('filename').focus();
};
$('filename').oninput = filterNames;
$('choose-folder').onclick = async () => {
  if (!window.showDirectoryPicker) return $('folder-input').click();
  let folder;
  try { folder = await window.showDirectoryPicker({ mode: 'read' }); }
  catch (error) {
    if (error.name !== 'AbortError') $('search-status').textContent = 'No se pudo leer la carpeta. Usa «Elegir archivos» para seleccionarlos directamente.';
    return;
  }
  const generation = ++folderGeneration;
  folderName = folder.name;
  entries = [];
  skipped = 0;
  scanning = true;
  filterNames();
  await collectNames(folder, folder.name, generation);
  if (generation !== folderGeneration) return;
  scanning = false;
  filterNames();
};
$('folder-input').onchange = () => {
  const files = [...$('folder-input').files];
  if (!files.length) return;
  folderGeneration++;
  folderName = files[0].webkitRelativePath.split('/')[0];
  entries = [];
  skipped = 0;
  scanning = false;
  for (const file of files) {
    if (!supported.test(file.name)) continue;
    entries.push({ name: file.name, parent: file.webkitRelativePath.slice(0, -file.name.length - 1), file });
  }
  $('folder-input').value = '';
  filterNames();
};

function showWebChoice(data) {
  const offer = data.web_offer;
  $('web-option').hidden = !!data.confidential || !offer;
  $('web-search').checked = false;
  $('web-search').disabled = $('web-option').hidden;
  $('web-preview').open = false;
  $('web-question').textContent = offer?.question || '';
  $('web-instructions').textContent = offer?.instructions || '';
  $('web-hint').hidden = !$('web-option').hidden;
  $('web-hint').textContent = data.confidential
    ? 'Web bloqueada por confidencialidad. Puedes revisar la privacidad en Pregunta.'
    : data.web ? 'El paso web ya se registró y no se repetirá.'
    : 'Web desactivada. Se necesita presupuesto suficiente y que el paso de verificación siga pendiente.';
  $('web-warning').textContent = offer
    ? 'Claude usará solo tu pregunta para formular consultas públicas. Los buscadores pueden recibir esos términos. Hasta ' +
      offer.limit + (offer.limit === 1 ? ' búsqueda. ' : ' búsquedas. ') +
      'Reserva máxima de ' + money(offer.reserve) + ' dentro de tu tope.'
    : '';
  const updateCost = () => {
    const selected = offer && $('web-search').checked;
    $('cost-label').textContent = selected ? 'Estimación más reserva web' : 'Costo estimado';
    $('cost').textContent = money(data.estimate + (selected ? offer.reserve : 0));
  };
  $('web-search').onchange = updateCost;
  updateCost();
}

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
  if (data.comparison) add('Opciones y requisitos', data.comparison);
  for (const answer of data.answers) {
    const field = nodes('#follow textarea').find(f => f.dataset.question === answer.question);
    add(field?.labels[0]?.textContent || 'Respuesta adicional', answer.text);
  }
  for (const file of files) {
    const [description, note] = fileDetails(file);
    if (note) add(file.filename, description + '. ' + note);
  }
  for (const source of data.sources) add(source.name || 'Documento', source.parts.join('\n\n'));
  add('Además', 'V4 combina el contenido pertinente con instrucciones de análisis, referencias internas y las conclusiones de los pasos anteriores. Se envía texto, no los archivos originales.');
  $('preview-label').textContent = 'Ver contenido · ' + data.sources.length + (data.sources.length === 1 ? ' fuente' : ' fuentes');
  $('sensitive').hidden = !data.sensitive;
  $('risk-check').value = '';
  $('limit').value = data.cap.toFixed(2);
  showWebChoice(data);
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
  return ['revision', 'name', 'brief', 'data', 'comparison', 'answers', 'sources', 'spent', 'reserved', 'done', 'estimate', 'sensitive', 'confidential', 'web_offer', 'web']
    .every(field => JSON.stringify(a[field]) === JSON.stringify(b[field]));
}

async function confirmReview() {
  const searchLimit = !info.confidential && $('web-search').checked && info.web_offer?.limit;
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
    const headers = { 'X-V4-Review': token, 'X-V4-Risk': risk };
    if (searchLimit) headers['X-V4-Web-Search'] = String(searchLimit);
    await request(path('/run'), { method: 'POST', headers });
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

function showWebSources(web) {
  const list = $('web-sources');
  list.replaceChildren();
  $('web-evidence').hidden = !web;
  $('web-evidence').open = !!web && web.status !== 'cited';
  $('web-status').textContent = '';
  if (!web) return;
  const status = {
    cited: 'Consulta las páginas originales antes de tomar una decisión. Fechas de consulta en UTC.',
    no_citations: 'No se recibieron citas verificables.',
    unavailable: 'No se pudo iniciar la búsqueda dentro de los límites.',
    incomplete: 'Búsqueda incompleta. No se usaron citas parciales.',
    started: 'Se interrumpió la búsqueda. V4 no la repetirá automáticamente.',
  };
  $('web-status').textContent = (web.used == null ? '' : 'Búsquedas realizadas · ' + web.used + ' de ' + web.limit + '. ') + status[web.status];
  for (const source of web.sources) {
    let address;
    try { address = new URL(source.url); } catch { continue; }
    if (!['http:', 'https:'].includes(address.protocol) || address.username || address.password) continue;
    const item = node('li', '');
    const link = node('a', source.title || address.hostname);
    Object.assign(link, {href: address.href, target: '_blank', rel: 'noopener noreferrer', referrerPolicy: 'no-referrer'});
    item.append(link, document.createTextNode(' · ' + address.hostname + ' · ' + source.accessed_on));
    list.append(item);
  }
}

function result(data) {
  complete = true;
  active = false;
  const summary = data.result;
  showWebSources(data.confidential ? null : data.web);
  $('decision-details').hidden = !summary.details;
  $('decision-details').open = !!summary.disagreement;
  $('decision-context').textContent = summary.details || '';
  $('calculation').hidden = !summary.economics;
  $('calculation').open = false;
  $('cost-detail').textContent = summary.economics?.summary || '';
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
