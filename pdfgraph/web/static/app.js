/* Ф2.1: логика чата — отправка вопроса, три вида сообщений, открытие листа.
   Никаких обращений к CDN: PDF.js лежит в /static/pdfjs/. */
"use strict";

const feed = document.getElementById("feed");
const form = document.getElementById("ask-form");
const input = document.getElementById("ask-input");
const viewer = document.getElementById("viewer");
const viewerHint = document.getElementById("viewer-hint");

const LAYER_RU = {
  "base": "базовый",
  "supplement": "дополнение",
  "change": "изменение",
  "unknown": "слой в базе не указан",
};

const SCOPE_RU = {
  "all": "все борта типа",
  "serials": "",
  "equipment": "опция оборудования",
};

function applicabilityRu(value) {
  if (!value) return "—";
  if (value.startsWith("serials:")) {
    return "борта " + value.slice("serials:".length).trim();
  }
  return SCOPE_RU[value] || value;
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function citationNode(citation) {
  const box = el("div", "citation");
  const docLine = el("div", "doc-line");
  docLine.append(el("span", "sheet-ref",
    `${citation.document} лист ${citation.page}`));
  if (citation.system_code) {
    docLine.append(el("span", "code", ` · код ${citation.system_code}`));
  }
  docLine.append(" ");
  docLine.append(el("span", "chip " + (citation.ok ? "ok" : "fail"),
    citation.ok ? "подтверждено" : "не подтверждено"));
  box.append(docLine);

  const metaParts = [`слой: ${LAYER_RU[citation.doc_layer] || citation.doc_layer || "—"}`,
    `применимость: ${applicabilityRu(citation.doc_applicability)}`];
  if (citation.doc_revision) metaParts.push(`ревизия: ${citation.doc_revision}`);
  /* Ф1.9б: роль документа результата карты — «как/когда выполняется». */
  if (citation.role) metaParts.push(`роль: ${citation.role}`);
  box.append(el("div", "doc-meta", metaParts.join(" · ")));

  const link = el("a", null, "открыть лист →");
  /* Ф2.2: полный просмотр в новой вкладке (масштаб/прокрутка/поиск/
     поворот); клик по номеру листа ведёт туда же.
     Ф2.4: одностраничный viewer.html из fallback убран — непрерывную
     прокрутку ведёт ?view=full; сырой PDF — последняя страховка. */
  link.href = citation.full_url || citation.link;
  link.target = "_blank";
  link.addEventListener("click", (event) => {
    event.preventDefault();
    renderThumb(citation);
    window.open(link.href, "_blank");
  });
  const sheetRef = box.querySelector(".sheet-ref");
  if (sheetRef) {
    sheetRef.style.cursor = "pointer";
    sheetRef.title = "Открыть лист на весь экран";
    sheetRef.addEventListener("click", () => {
      renderThumb(citation);
      window.open(link.href, "_blank");
    });
  }
  box.append(link);
  return box;
}

/* Ф2.2: миниатюра листа в правой панели (270px) — рендер через
   локальный pdf.js; смещение нумерации то же, что и у вьюера. */
async function renderThumb(citation) {
  viewerHint.hidden = true;
  viewer.hidden = false;
  try {
    const task = pdfjsLib.getDocument(citation.link);
    const pdf = await task.promise;
    /* Ф2.9: физическая страница считается сервером (sheet_links,
       PAGE_OFFSET из pdfgraph.gui.pdf_opener) — вручную не дублируется. */
    const physical = citation.physical_page || citation.page + 1;
    const page = await pdf.getPage(Math.min(physical, pdf.numPages));
    const viewport = page.getViewport({ scale: 0.4 });
    const canvas = document.createElement("canvas");
    canvas.width = viewport.width;
    canvas.height = viewport.height;
    await page.render({
      canvasContext: canvas.getContext("2d"), viewport,
    }).promise;
    viewer.replaceChildren(canvas);
    const full = el("button", null, "Открыть на весь экран");
    full.addEventListener("click", () =>
      window.open(citation.full_url || citation.link, "_blank"));
    viewer.append(full);
  } catch (error) {
    viewer.replaceChildren(el("p", null,
      "Просмотр недоступен: файл PDF не найден"));
  }
}

function neighborsNode(neighbors) {
  if (!neighbors || !neighbors.length) return null;
  /* Ф2.9: ссылки соседних листов строит сервер (sheet_links) — та же
     единая точка, что у цитат и карточки; открывается full-вьюер.
     К-33: соседи группируются по книге — иначе лист другой книги
     читается как «рядом в той же книге». */
  const box = el("p", "neighbors",
    "Соседние листы (может быть продолжение): ");
  neighborsByDocument(neighbors).forEach((group, index) => {
    if (index) box.append("; ");
    const label = el("span", "neighbors-book", `${group.document}: `);
    box.append(label);
    group.items.forEach((neighbor, itemIndex) => {
      if (itemIndex) box.append(", ");
      const link = el("a", null,
        `лист ${neighbor.page} — ${neighbor.label}`);
      link.href = neighbor.full_url || "#";
      link.target = "_blank";
      box.append(link);
    });
  });
  return box;
}

// К-33: соседи одной книги — одна группа, порядок как пришёл с сервера.
function neighborsByDocument(neighbors) {
  const order = [];
  const byDocument = new Map();
  neighbors.forEach((neighbor) => {
    const key = neighbor.document || "книга не указана";
    if (!byDocument.has(key)) {
      byDocument.set(key, []);
      order.push(key);
    }
    byDocument.get(key).push(neighbor);
  });
  return order.map((document) => ({
    document, items: byDocument.get(document),
  }));
}

// Ф1.9: запрошенные карты, которых нет в базе — отдельная строка, не цитата.
function techcardMissingNode(items) {
  if (!items || !items.length) return null;
  return el("p", "neighbors", "В базе не найдены: "
    + items.map((key) => `карта ${key}`).join("; "));
}

function techcardNode(card) {
  /* Ф2.5: карточка карты — крупный номер, название, трудоёмкость, листы. */
  const box = el("div", "techcard");
  box.append(el("p", "techcard-number", `Карта ${card.number}`));
  if (card.title) {
    box.append(el("p", "techcard-title", card.title));
  }
  if (card.labor) {
    box.append(el("p", "techcard-labor", `Трудоёмкость: ${card.labor}`));
  }
  /* Ф2.8: карта найдена только в дополнении — пометка применимости. */
  if (card.applicability) {
    box.append(el("p", "techcard-applicability", card.applicability));
  }
  for (const sheet of card.sheets) {
    /* Ф2.9: метка многолистовой карты; подпись кнопки — физическая
       страница (sheet_links), адрес остаётся граф-листом. */
    const part = sheet.part ? ` — ${sheet.part}` : "";
    const line = el("p", "techcard-sheet",
      `${sheet.document} лист ${sheet.page} — ${sheet.role}${part}`);
    const open = el("a", "techcard-open",
      `Открыть лист — стр. ${sheet.physical_page}`);
    open.href = sheet.full_url;
    open.target = "_blank";
    line.append(" ");
    line.append(open);
    box.append(line);
  }
  return box;
}

/* К-71: вывод сервера (`claims[0]`) — формулировка модели (К-61:
   «Сформулировано моделью …», `pdfgraph/web/app.py:404`); печатается
   первым блоком на любой ветке показа — правило К-61 «вывод — вместе с
   дословными цитатами и ссылкой на лист» действует всегда.
   Остальные `claims` — сырые подписи листов (заголовки, текст техкарты),
   они дублируют то, что и так показано в карточке листа и в цитатах
   ниже, поэтому на экран не выводятся (`.clinerules` §1 п.8: вывод,
   карточка и цитаты — разные блоки). */
function modelClaimNodes(claims) {
  const first = (claims || [])[0];
  return first ? [el("p", "answer-text", first.text)] : [];
}

function renderAnswer(message, payload) {
  if (payload.techcard && payload.techcard.length) {
    /* Ф2.5: карточный ответ вместо нарезки цитат; цитаты проверяются
       и остаются в «Доказательствах». */
    for (const card of payload.techcard) {
      message.append(techcardNode(card));
    }
    return;
  }
  const display = payload.value_display;
  if (display) {
    /* Г1: вопрос-значение — пункты норм, источник с двумя нумерациями,
       дословная цитата свёрнута (<details>, по умолчанию закрыт).
       Г2: объяснительный вопрос — та же структура; note — пометка
       fallback («Точного описания… Вот что там есть:») или честная
       фраза «описание не нашёл».
       К-71: вывод модели идёт первым блоком и здесь — правило К-61
       «вывод — вместе с дословными цитатами и ссылкой на лист»
       действует на любой ветке показа; при расхождении верна цитата. */
    for (const node of modelClaimNodes(payload.claims)) message.append(node);
    if (display.note) {
      message.append(el("p", "applicability-warning", display.note));
    }
    if (display.items && display.items.length) {
      for (const item of display.items) {
        message.append(el("p", "answer-text", "• " + item));
      }
    } else {
      /* К-33: пометка сервера («найден лист с упоминанием …, но
         числового значения на нём не указано») печатается как есть;
         жёсткая фраза остаётся только когда пометки нет вовсе. */
      const honest = payload.param_norm_missing;
      message.append(el("p", "answer-text", honest
        ? honest
        : "Нормы на листе не нашёл. Ближайшие листы — ниже."));
    }
    const source = el("p", "answer-source", display.source + " ");
    if (display.source_url) {
      const open = el("a", "sheet-link", "→ открыть лист");
      open.href = display.source_url;
      open.target = "_blank";
      source.append(open);
    }
    message.append(source);
    const details = document.createElement("details");
    details.className = "quote-fold";
    details.append(el("summary", "quote-toggle",
      "▸ Показать цитату с листа"));
    details.append(el("pre", "citation-raw", display.quote));
    message.append(details);
  } else {
    for (const node of modelClaimNodes(payload.claims)) message.append(node);
  }
  for (const citation of payload.citations) {
    message.append(citationNode(citation));
  }
  const warning = payload.applicability_warning;
  if (warning) message.append(el("p", "applicability-warning", warning));
  /* Ф2.10: статус «нормы не нашёл» для вопроса о параметре; при
     отказе-конверсии тот же текст уже показан в plate с reason. */
  const paramStatus = payload.param_norm_missing;
  if (paramStatus) message.append(el("p", "applicability-warning", paramStatus));
  const neighbors = neighborsNode(payload.neighbors);
  if (neighbors) message.append(neighbors);
  const missing = techcardMissingNode(payload.techcard_missing);
  if (missing) message.append(missing);
  appendTechcardMore(message, payload.techcard_more);
}

function renderRefusal(message, payload) {
  const plate = el("p", "reason status-plate fail",
    "Отказ: " + (payload.reason || "нет подтверждений в документах"));
  message.append(plate);
  // Ф1.9: ненайденные карты показываются и при отказе.
  const missing = techcardMissingNode(payload.techcard_missing);
  if (missing) message.append(missing);
}

/* Ф2.11: журнал промахов — кнопка обратной связи под каждым исходом.
   Подпись по исходу (решение владельца): answer → «Это не то»,
   refusal → «Ответ в документах есть», clarify → «Вопрос был понятен». */
const FEEDBACK_LABELS = {
  answer: "Это не то",
  refusal: "Ответ в документах есть",
  clarify: "Вопрос был понятен",
  /* К-21: на шаге выбора книги ответа ещё не было — жалуются на неверную
     книгу или на сам вопрос. */
  ask_engine: "Книга или вопрос не те",
};

function feedbackNode(question, payload) {
  const status = payload.status || "answer";
  const box = el("div", "feedback");
  const button = el("button", "feedback-toggle",
    FEEDBACK_LABELS[status] || "Это не то");
  box.append(button);
  button.addEventListener("click", () => {
    if (box.querySelector(".feedback-form")) return;
    const form = el("div", "feedback-form");
    const sheetInput = el("input", "feedback-input");
    sheetInput.placeholder = "Правильный документ и лист (необязательно)";
    const commentInput = el("input", "feedback-input");
    commentInput.placeholder = "Комментарий (необязательно)";
    const send = el("button", "feedback-send", "Отправить");
    send.addEventListener("click", async () => {
      const sheets = (payload.citations || []).map((citation) => ({
        document: citation.document, page: citation.page,
      }));
      try {
        await fetch("/api/feedback", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            question,
            status,
            sheets,
            correct_sheet: sheetInput.value.trim() || null,
            comment: commentInput.value.trim() || null,
          }),
        });
        form.remove();
        button.textContent = "Отмечено";
        button.disabled = true;
      } catch (error) { /* сервер недоступен — форма остаётся */ }
    });
    form.append(sheetInput, commentInput, send);
    box.append(form);
  });
  return box;
}

// Ф1.9б: карты раздела, не попавшие в выдачу после лимита десяти.
function appendTechcardMore(message, more) {
  if (more) message.append(el("p", "neighbors", `Ещё ${more} карт раздела`));
}

/* К-21: кнопки отработанного шага гасятся. Иначе повторный клик уходил
   на сервер вторым выбором, а сервер отвечал «Сессия потеряна»: у
   уточнения вариантов уже нет (conversation.resolve_clarification_reply
   очищает pending_options после первого выбора). */
let liveOptions = null;

function retireOptions() {
  if (!liveOptions) return;
  for (const button of liveOptions.querySelectorAll("button.option")) {
    button.disabled = true;
  }
  liveOptions = null;
}

/* К-21: шаг выбора книги двигателя приходит тем же исходом «уточнение»
   (status: ask_engine); текст шага — из payload.engine_choice.question,
   у варианта-книги нет документа и листа. */
function renderClarify(message, payload) {
  const box = el("div", "clarify");
  const choice = payload.engine_choice;
  box.append(el("p", null,
    (choice && choice.question) || "Требуется уточнение"));
  const options = el("div", "options");
  for (const option of payload.options || []) {
    const button = el("button", "option");
    button.append(el("span", null, `${option.id} — ${option.label}`));
    if (option.document || option.page !== undefined) {
      const doc = el("span", "option-doc",
        `${option.document || "—"} · раздел ${option.page ?? "—"}`);
      button.append(doc);
    }
    // Ф1.26: выбор варианта уходит с session_id и selected_option —
    // сервер резолвит выбор и ищет дальше (без цикла уточнений).
    button.addEventListener("click", () => {
      retireOptions();
      ask(option.label, option.id);
    });
    options.append(button);
  }
  box.append(options);
  message.append(box);
  liveOptions = options;
}

function renderQuestion(text) {
  const message = el("div", "message");
  message.append(el("p", "question", text));
  feed.append(message);
  return feed.lastElementChild;
}

const SESSION_KEY = "pdfgraph-last-conversation";

/* К-1: вместе с лентой сохраняется session_id — после возврата из вьюера
   выбор варианта уточнения попадает в ту же сессию. */
function saveConversation(question, payload) {
  try {
    sessionStorage.setItem(SESSION_KEY,
      JSON.stringify({ question, payload, session_id: sessionId }));
  } catch (error) { /* приватный режим — просто не восстанавливаем */ }
}

let sessionId = "";

async function ask(question, selectedOption) {
  const text = (question ?? input.value).trim();
  if (!text) return;
  if (!question) input.value = "";
  const message = renderQuestion(text);
  const pending = el("p", "answer-text", "Ищу в документах…");
  message.append(pending);
  try {
    const response = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        question: text,
        session_id: sessionId,
        selected_option: selectedOption || "",
      }),
    });
    const payload = await response.json();
    if (payload.session_id) sessionId = payload.session_id;
    pending.remove();
    /* К-21: новая реплика закрывает предыдущий шаг — его кнопки гаснут. */
    retireOptions();
    if (payload.status === "answer") renderAnswer(message, payload);
    else if (payload.status === "refusal") renderRefusal(message, payload);
    else renderClarify(message, payload);
    message.append(feedbackNode(text, payload));
    saveConversation(text, payload);
  } catch (error) {
    pending.remove();
    message.append(el("p", "reason status-plate fail",
      "Ошибка среды: сервер недоступен"));
  }
  feed.scrollTop = feed.scrollHeight;
}

form.addEventListener("submit", (event) => {
  event.preventDefault();
  ask();
});

/* К-1: «Новый диалог» — сброс сессии уточнений, ленты и просмотра.
   Иначе выбор варианта нового вопроса уходил бы в старую сессию. */
const newDialog = document.getElementById("new-dialog");
if (newDialog) {
  newDialog.addEventListener("click", () => {
    sessionId = "";
    retireOptions();
    feed.replaceChildren();
    try {
      sessionStorage.removeItem(SESSION_KEY);
    } catch (error) { /* приватный режим — сохранять нечего */ }
    viewer.replaceChildren();
    viewer.hidden = true;
    viewerHint.hidden = false;
    input.value = "";
    input.focus();
  });
}

/* Ф2.2: «Назад к ответу» возвращает в чат с тем же вопросом —
   последняя переписка хранится в sessionStorage и восстанавливается
   при загрузке страницы (в т.ч. после history.back() из вьюера). */
(function restoreConversation() {
  try {
    const saved = sessionStorage.getItem(SESSION_KEY);
    if (!saved) return;
    const { question, payload, session_id: savedSession } = JSON.parse(saved);
    /* К-1: session_id восстанавливается вместе с лентой. */
    sessionId = savedSession || "";
    const message = renderQuestion(question);
    if (payload.status === "answer") renderAnswer(message, payload);
    else if (payload.status === "refusal")
      renderRefusal(message, payload);
    else renderClarify(message, payload);
    message.append(feedbackNode(question, payload));
  } catch (error) { /* повреждённая запись — начинаем с пустой ленты */ }
})();
