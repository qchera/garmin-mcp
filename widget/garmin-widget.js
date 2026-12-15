// Garmin readiness widget for Scriptable (https://scriptable.app).
// Shows what `GET <server>/widget` returns: today's verdict and the next workout.
// The server address and the widget token live only in the iOS Keychain.

const KEY_BASE = "garmin-widget.base-url";
const KEY_TOKEN = "garmin-widget.token";
const CACHE_FILE = "garmin-widget-last.json";
const REQUEST_TIMEOUT_S = 15;
const REFRESH_MIN = 30;
const REFRESH_WAITING_MIN = 15;

// ---------------------------------------------------------------------------
// Pure logic: no Scriptable API below this line until "Device".
// ---------------------------------------------------------------------------

const MONTHS = ["січ", "лют", "бер", "кві", "тра", "чер", "лип", "сер", "вер", "жов", "лис", "гру"];
const DASH = "—";

const VERDICTS = {
  hard: { words: "Можна важко", tiny: "важко", symbol: "flame.fill", tone: "hard" },
  moderate: { words: "Помірно", tiny: "помірно", symbol: "figure.walk", tone: "moderate" },
  easy: { words: "Легко або відпочинок", tiny: "легко", symbol: "leaf.fill", tone: "easy" },
};
const WAITING = { words: "Чекаю на дані", tiny: "чекаю", symbol: "hourglass", tone: "neutral" };
const TRAINED = { words: "Тренування зроблено", tiny: "зроблено", symbol: "checkmark.circle.fill", tone: "hard" };

// Every way a request can end without usable data.
// `note` goes next to saved data; `title` and `hint` are shown when nothing is saved.
// `tiny`: the user has to act, so even the circular widget must say it.
const PROBLEMS = {
  setup: { title: "Потрібне налаштування", hint: "Запусти скрипт у Scriptable", note: "Немає налаштувань", tiny: "налашт.", symbol: "gearshape.fill" },
  keychain: { title: "Keychain недоступний", hint: "Розблокуй iPhone, спробую ще", note: "Збій Keychain", symbol: "lock.fill", retrySoon: true },
  token: { title: "Перевір токен", hint: "Сервер його не прийняв", note: "Перевір токен", tiny: "токен", symbol: "key.fill" },
  address: { title: "Перевір адресу", hint: "На сервері немає /widget", note: "Перевір адресу", tiny: "адреса", symbol: "link" },
  login: { title: "Потрібен вхід у Garmin", hint: "Увійди знову на сервері", note: "Увійди в Garmin", tiny: "вхід", symbol: "person.crop.circle.badge.exclamationmark" },
  rateLimited: { title: "Garmin обмежив запити", hint: "Спробую пізніше", note: "Ліміт Garmin", symbol: "clock" },
  server: { title: "Сервер не відповідає", hint: "Спробую пізніше", note: "Збій сервера", symbol: "exclamationmark.triangle.fill", retrySoon: true },
  network: { title: "Немає зв’язку", hint: "Спробую пізніше", note: "Немає зв’язку", symbol: "wifi.slash", retrySoon: true },
};
const STALE_NOTE = "Збій Garmin";

function toNumber(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function toText(value) {
  return typeof value === "string" && value.trim() !== "" ? value.trim() : null;
}

function pad2(n) {
  return String(n).padStart(2, "0");
}

function localDay(date) {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}

// "2026-01-15" -> "15 січ"
function formatDay(day) {
  const [, month, dayOfMonth] = day.split("-").map(Number);
  return `${dayOfMonth} ${MONTHS[month - 1]}`;
}

function previousDay(now) {
  return localDay(new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1));
}

// ISO timestamp -> Date, or null when it cannot be read.
function parseTimestamp(iso) {
  if (toText(iso) === null) return null;
  // Python may send microseconds; the JS date format only promises milliseconds.
  const date = new Date(iso.replace(/\.\d+/, ""));
  return Number.isNaN(date.getTime()) ? null : date;
}

function formatTime(date) {
  return `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
}

// 430 -> "7 год 10 хв"
function formatDuration(minutes) {
  const total = toNumber(minutes);
  if (total === null) return DASH;
  const rounded = Math.round(total);
  const hours = Math.floor(rounded / 60);
  const rest = rounded % 60;
  if (hours === 0) return `${rest} хв`;
  return rest === 0 ? `${hours} год` : `${hours} год ${rest} хв`;
}

function formatNumber(value) {
  const number = toNumber(value);
  return number === null ? DASH : String(Math.round(number));
}

function formatHrv(hrv) {
  const { last_night: last, low, high } = hrv || {};
  if (toNumber(last) === null) return DASH;
  if (toNumber(low) === null || toNumber(high) === null) return formatNumber(last);
  return `${formatNumber(last)} · норма ${formatNumber(low)}–${formatNumber(high)}`;
}

// The codes say a condition was not met; an unknown value gives the same code as a bad one.
function describeReason(code, data) {
  const hrv = data.hrv || {};
  switch (code) {
    case "readiness":
      return { text: "низька готовність", known: true };
    case "hrv":
      return toNumber(hrv.last_night) === null || toNumber(hrv.low) === null
        ? { text: "немає даних HRV", known: false }
        : { text: "HRV нижче норми", known: true };
    case "body_battery":
      return toNumber(data.body_battery) === null
        ? { text: "немає Body Battery", known: false }
        : { text: "мало Body Battery", known: true };
    case "sleep":
      return toNumber((data.sleep || {}).total_min) === null
        ? { text: "немає даних про сон", known: false }
        : { text: "мало сну", known: true };
    case "recovery":
      return { text: "ще відновлення", known: true };
    default:
      return null;
  }
}

// One short reason. For "easy", recovery over 24 h decides on its own, so it goes first;
// otherwise the server's order, with real values before missing ones.
function mainReason(data) {
  if (data.verdict !== "moderate" && data.verdict !== "easy") return null;
  const codes = Array.isArray(data.reasons) ? data.reasons : [];
  if (data.verdict === "easy" && codes.includes("recovery")) return describeReason("recovery", data).text;
  const reasons = codes.map((code) => describeReason(code, data)).filter((reason) => reason !== null);
  const reason = reasons.find((item) => item.known) || reasons[0];
  return reason ? reason.text : null;
}

// Accepts only https and returns the base without a trailing slash, or null.
// A pasted ".../widget" or ".../mcp" address works too.
function normalizeBaseUrl(input) {
  const value = String(input || "").trim();
  if (!/^https:\/\/[^\s/?#@]+(\/[^\s?#]*)?$/i.test(value)) return null;
  return value.replace(/\/+$/, "").replace(/\/(widget|mcp)$/i, "").replace(/\/+$/, "");
}

function parseJson(text) {
  try {
    return JSON.parse(text);
  } catch (error) {
    return null;
  }
}

function isWidgetData(data) {
  return data !== null && typeof data === "object" && /^\d{4}-\d{2}-\d{2}$/.test(data.date);
}

// HTTP status and body -> { data } or { problem }.
function readResponse(status, body) {
  const json = parseJson(body);
  if (status === 200) return isWidgetData(json) ? { data: json } : { problem: "server" };
  if (status === 401) return { problem: "token" };
  if (status === 404) return { problem: "address" };
  const code = json && json.error;
  if (code === "login_required") return { problem: "login" };
  if (code === "rate_limited") return { problem: "rateLimited" };
  return { problem: "server" };
}

function reportScore(report) {
  return toNumber((report.readiness || {}).score);
}

// Label and value pairs; empty when the report has no number at all.
function reportMetrics(report) {
  const metrics = [
    ["Готовність", formatNumber(reportScore(report))],
    ["Сон", formatDuration((report.sleep || {}).total_min)],
    ["HRV", formatHrv(report.hrv)],
    ["Body Battery", formatNumber(report.body_battery)],
  ];
  return metrics.some(([, value]) => value !== DASH) ? metrics : [];
}

// Yesterday's numbers for a day without a verdict yet: the server's `previous`, or the phone's
// own copy saved yesterday. Anything older, or without a single number, is dropped.
function yesterdayReport(data, isToday, now) {
  const report = isToday ? data.previous : data;
  if (!isWidgetData(report) || report.date !== previousDay(now)) return null;
  return reportMetrics(report).length > 0 ? report : null;
}

// Decides what to show. `result` is { data } or { problem }; `saved` is the last good response.
function buildView(result, saved, now) {
  const data = result.data || saved;
  const problem = result.problem ? PROBLEMS[result.problem] : null;
  if (!data) {
    return {
      kind: "message",
      title: problem.title,
      hint: problem.hint,
      symbol: problem.symbol,
      tiny: problem.tiny || null,
      retrySoon: Boolean(problem.retrySoon),
    };
  }

  const isToday = data.date === localDay(now);
  const verdict = (isToday && VERDICTS[data.verdict]) || WAITING;
  const waiting = verdict === WAITING;
  const trained = isToday && data.trained_today === true;
  const reason = waiting ? null : mainReason(data);
  const yesterday = waiting ? yesterdayReport(data, isToday, now) : null;
  const yesterdayScore = yesterday && reportScore(yesterday) !== null ? formatNumber(reportScore(yesterday)) : null;

  // When the shown data was received: a time for today, otherwise a date.
  const received = parseTimestamp(data.generated_at);
  const receivedToday = received !== null && isToday && localDay(received) === data.date;
  const dataDay = yesterday ? yesterday.date : received !== null ? localDay(received) : data.date;
  const asOf = receivedToday && !yesterday ? formatTime(received) : formatDay(dataDay);
  const noteText = problem ? problem.note : isToday && data.stale === true ? STALE_NOTE : null;

  return {
    kind: "day",
    waiting,
    trained,
    headline: trained ? TRAINED : verdict,
    verdict,
    detail: trained ? [verdict.words, reason].filter(Boolean).join(" · ") : reason,
    score: isToday && !yesterday && reportScore(data) !== null ? formatNumber(reportScore(data)) : null,
    // For widgets without room for the metrics column.
    yesterdayLine: yesterdayScore === null ? null : trained ? `${verdict.words} · вчора ${yesterdayScore}` : `Вчора · готовність ${yesterdayScore}`,
    metricsTitle: yesterday ? "Вчора" : null,
    metrics: yesterday ? reportMetrics(yesterday) : isToday ? reportMetrics(data) : [],
    nextLabel: trained ? "Наступного разу" : "Наступне",
    next: toText(data.next_workout),
    asOf,
    // Set when this is not a fresh answer for today; always shown.
    note: noteText ? `${noteText} · дані ${asOf}` : isToday ? null : `Дані за ${asOf}`,
    noteSymbol: problem ? problem.symbol : "clock",
    actionTiny: (problem && problem.tiny) || null,
    actionTitle: problem && problem.tiny ? problem.title : null,
    footer: receivedToday ? `Оновлено ${formatDay(data.date)}, ${formatTime(received)}` : `Оновлено ${formatDay(data.date)}`,
    retrySoon: waiting,
  };
}

function inlineText(view) {
  if (view.kind === "message") return view.title;
  if (view.actionTitle) return view.actionTitle;
  const age = view.note && !view.waiting ? ` (${view.asOf})` : "";
  if (view.trained) return view.next ? `Зроблено${age} · далі ${view.next}` : `Тренування зроблено${age}`;
  return `${view.verdict.words}${age}${view.next ? ` · ${view.next}` : ""}`;
}

// Never later than just after midnight: yesterday's verdict must not stay on screen.
function nextRefresh(view, now) {
  const minutes = view.retrySoon ? REFRESH_WAITING_MIN : REFRESH_MIN;
  const planned = new Date(now.getTime() + minutes * 60 * 1000);
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 1);
  return planned < midnight ? planned : midnight;
}

// ---------------------------------------------------------------------------
// Device: Keychain, saved response, network.
// ---------------------------------------------------------------------------

// { base, token }, or { problem }: nothing stored yet is not the same as a failed read.
function readSettings() {
  try {
    if (!Keychain.contains(KEY_BASE) || !Keychain.contains(KEY_TOKEN)) return { problem: "setup" };
    return { base: Keychain.get(KEY_BASE), token: Keychain.get(KEY_TOKEN) };
  } catch (error) {
    return { problem: "keychain" };
  }
}

function cachePath(files) {
  return files.joinPath(files.libraryDirectory(), CACHE_FILE);
}

function readSaved() {
  try {
    const files = FileManager.local();
    const path = cachePath(files);
    const data = files.fileExists(path) ? parseJson(files.readString(path)) : null;
    return isWidgetData(data) ? data : null;
  } catch (error) {
    return null;
  }
}

function save(data) {
  try {
    const files = FileManager.local();
    files.writeString(cachePath(files), JSON.stringify(data));
  } catch (error) {
    // The widget still works without a saved copy.
  }
}

function forgetSaved() {
  const files = FileManager.local();
  const path = cachePath(files);
  if (files.fileExists(path)) files.remove(path);
}

async function fetchWidget(settings) {
  const request = new Request(`${settings.base}/widget`);
  request.headers = { Authorization: `Bearer ${settings.token}`, Accept: "application/json" };
  request.timeoutInterval = REQUEST_TIMEOUT_S;
  // A redirect could carry the token to another host.
  request.onRedirect = () => null;
  try {
    const body = await request.loadString();
    return readResponse(request.response.statusCode, body);
  } catch (error) {
    // Nothing is logged: the error may describe the request.
    return { problem: "network" };
  }
}

async function loadView() {
  const settings = readSettings();
  const result = settings.problem ? settings : await fetchWidget(settings);
  if (result.data) save(result.data);
  return buildView(result, readSaved(), new Date());
}

// ---------------------------------------------------------------------------
// Layout.
// ---------------------------------------------------------------------------

function color(light, dark) {
  return Color.dynamic(new Color(light), new Color(dark));
}

function palette() {
  return {
    background: color("#FFFFFF", "#1C1C1E"),
    primary: color("#1C1C1E", "#F2F2F7"),
    secondary: color("#66666B", "#A1A1A8"),
    attention: color("#A34A00", "#FFB340"),
    hard: color("#1B7A38", "#30D158"),
    moderate: color("#A34A00", "#FFB340"),
    easy: color("#0A5FC2", "#6CB4FF"),
    neutral: color("#66666B", "#A1A1A8"),
  };
}

// `tint` is left out on the Lock Screen: iOS colours those widgets itself.
function addLine(parent, text, font, tint, lines = 1, scale = 0.8) {
  const element = parent.addText(text);
  element.font = font;
  element.lineLimit = lines;
  element.minimumScaleFactor = scale;
  if (tint) element.textColor = tint;
  return element;
}

function addSymbol(parent, name, size, tint) {
  const symbol = SFSymbol.named(name) || SFSymbol.named("circle.fill");
  symbol.applyFont(Font.semiboldSystemFont(size));
  const element = parent.addImage(symbol.image);
  element.imageSize = new Size(size, size);
  if (tint) element.tintColor = tint;
  return element;
}

function addRow(parent) {
  const row = parent.addStack();
  row.layoutHorizontally();
  row.centerAlignContent();
  return row;
}

function addNext(parent, view, colors, size, lines, scale = 0.75) {
  addLine(parent, view.nextLabel, Font.systemFont(11), colors.secondary);
  addLine(parent, view.next || "Невідомо", Font.semiboldSystemFont(size), view.next ? colors.primary : colors.secondary, lines, scale);
}

function addFooter(parent, view, colors) {
  const row = addRow(parent);
  if (view.note) {
    addSymbol(row, view.noteSymbol, 10, colors.attention);
    row.addSpacer(4);
  }
  addLine(row, view.note || view.footer, Font.systemFont(10), view.note ? colors.attention : colors.secondary, 1, 0.7);
}

// `rowGap: null` makes the gaps flexible, so the rows spread over the height of the parent.
function addMetrics(parent, view, colors, { labelSize = 11, valueSize = 12, titleGap = 5, rowGap = 6 } = {}) {
  if (view.metricsTitle) {
    addLine(parent, view.metricsTitle, Font.semiboldSystemFont(11), colors.secondary);
    parent.addSpacer(titleGap);
  }
  view.metrics.forEach(([label, value], index) => {
    if (index > 0) parent.addSpacer(rowGap);
    const row = addRow(parent);
    addLine(row, label, Font.systemFont(labelSize), colors.secondary);
    row.addSpacer(6);
    row.addSpacer();
    addLine(row, value, Font.semiboldSystemFont(valueSize), colors.primary, 1, 0.7);
  });
}

function layoutMessage(widget, view, colors) {
  addSymbol(widget, view.symbol, 20, colors.secondary);
  widget.addSpacer(8);
  addLine(widget, view.title, Font.semiboldSystemFont(16), colors.primary, 2);
  widget.addSpacer(4);
  addLine(widget, view.hint, Font.systemFont(12), colors.secondary, 2);
  widget.addSpacer();
}

function layoutSmall(widget, view, colors) {
  const header = addRow(widget);
  addSymbol(header, view.headline.symbol, 18, colors[view.headline.tone]);
  header.addSpacer();
  if (view.score !== null) {
    addLine(header, "Готовність", Font.systemFont(11), colors.secondary);
    header.addSpacer(4);
    addLine(header, view.score, Font.semiboldRoundedSystemFont(17), colors.primary);
  }
  widget.addSpacer(5);
  addLine(widget, view.headline.words, Font.semiboldSystemFont(16), colors[view.headline.tone], 2);
  const detail = view.yesterdayLine || view.detail;
  if (detail) addLine(widget, detail, Font.systemFont(11), colors.secondary, 1, 0.7);
  widget.addSpacer();
  addNext(widget, view, colors, 16, 1);
  widget.addSpacer(4);
  addFooter(widget, view, colors);
}

function addHeadline(parent, view, colors, scale = 0.8) {
  const row = addRow(parent);
  addSymbol(row, view.headline.symbol, 18, colors[view.headline.tone]);
  row.addSpacer(6);
  addLine(row, view.headline.words, Font.semiboldSystemFont(17), colors[view.headline.tone], 2, scale);
  if (view.detail) {
    parent.addSpacer(2);
    addLine(parent, view.detail, Font.systemFont(12), colors.secondary, 2);
  }
}

function layoutMedium(widget, view, colors) {
  const body = widget.addStack();
  body.layoutHorizontally();
  const left = body.addStack();
  left.layoutVertically();
  // The text may shrink more than elsewhere: two-line texts must fit the height of the smallest iPhones.
  addHeadline(left, view, colors, 0.5);
  left.addSpacer();
  // Stretches the column to all the width the metrics leave; a spacer beside it would take half.
  addRow(left).addSpacer();
  addNext(left, view, colors, 17, 2, 0.5);
  if (view.metrics.length > 0) {
    body.addSpacer(12);
    const right = body.addStack();
    right.layoutVertically();
    right.size = new Size(154, 0);
    addMetrics(right, view, colors, { labelSize: 12, valueSize: 15, titleGap: 2, rowGap: null });
  }
  widget.addSpacer(6);
  addFooter(widget, view, colors);
}

// Same blocks as medium, one under another.
function layoutLarge(widget, view, colors) {
  addHeadline(widget, view, colors);
  widget.addSpacer(20);
  addNext(widget, view, colors, 22, 2);
  widget.addSpacer(20);
  addMetrics(widget, view, colors);
  widget.addSpacer();
  addFooter(widget, view, colors);
}

function layoutRectangular(widget, view) {
  const isMessage = view.kind === "message";
  const header = addRow(widget);
  addSymbol(header, isMessage ? view.symbol : view.headline.symbol, 13);
  header.addSpacer(4);
  addLine(header, isMessage ? view.title : view.headline.words, Font.semiboldSystemFont(14), null, 1, 0.7);
  if (isMessage) {
    addLine(widget, view.hint, Font.systemFont(12), null, 2);
    return;
  }
  const score = view.score === null ? null : `Готовність ${view.score}`;
  const second = view.note || view.yesterdayLine || [score, view.trained ? view.verdict.words : view.detail].filter(Boolean).join(" · ");
  if (second) addLine(widget, second, Font.systemFont(12), null, 1, 0.65);
  addLine(widget, `${view.nextLabel}: ${view.next || "невідомо"}`, Font.mediumSystemFont(13), null, 1, 0.75);
}

function layoutCircular(widget, view) {
  widget.addAccessoryWidgetBackground = true;
  const center = (element) => {
    const row = addRow(widget);
    row.addSpacer();
    element(row);
    row.addSpacer();
  };
  widget.addSpacer();
  if (view.kind === "message") {
    center((row) => addSymbol(row, view.symbol, 20));
    if (view.tiny) center((row) => addLine(row, view.tiny, Font.mediumSystemFont(10), null, 1, 0.7));
  } else {
    const bottom = view.actionTiny || (view.note ? view.asOf : view.headline.tiny);
    center((row) => addSymbol(row, view.actionTiny ? view.noteSymbol : view.headline.symbol, 13));
    if (view.score !== null) center((row) => addLine(row, view.score, Font.semiboldRoundedSystemFont(20)));
    center((row) => addLine(row, bottom, Font.mediumSystemFont(10), null, 1, 0.7));
  }
  widget.addSpacer();
}

// iOS keeps one image and one text here.
function layoutInline(widget, view) {
  const symbol = view.kind === "message" ? view.symbol : view.actionTitle ? view.noteSymbol : view.headline.symbol;
  addSymbol(widget, symbol, 14);
  addLine(widget, inlineText(view), Font.systemFont(14), null);
}

function buildWidget(view, family, now) {
  const widget = new ListWidget();
  widget.refreshAfterDate = nextRefresh(view, now);

  if (family === "accessoryInline") layoutInline(widget, view);
  else if (family === "accessoryCircular") layoutCircular(widget, view);
  else if (family === "accessoryRectangular") layoutRectangular(widget, view);
  else {
    const colors = palette();
    widget.backgroundColor = colors.background;
    widget.setPadding(14, 14, 12, 14);
    if (view.kind === "message") layoutMessage(widget, view, colors);
    else if (family === "medium") layoutMedium(widget, view, colors);
    else if (family === "small" || !family) layoutSmall(widget, view, colors);
    else layoutLarge(widget, view, colors);
  }
  return widget;
}

// ---------------------------------------------------------------------------
// Running inside the app: settings and previews.
// ---------------------------------------------------------------------------

async function showInfo(title, message) {
  const alert = new Alert();
  alert.title = title;
  alert.message = message;
  alert.addAction("Гаразд");
  await alert.presentAlert();
}

// Returns true when new settings were stored.
async function askSettings(current) {
  let address = current ? current.base : "";
  while (true) {
    const alert = new Alert();
    alert.title = "Сервер Garmin";
    alert.message = "Адреса сервера і токен віджета. Вони зберігаються лише в Keychain цього iPhone.";
    alert.addTextField("https://адреса-сервера", address);
    alert.addSecureTextField(current ? "Токен (порожньо — без змін)" : "Токен віджета", "");
    alert.addAction("Зберегти");
    alert.addCancelAction("Скасувати");
    if ((await alert.presentAlert()) === -1) return false;

    address = alert.textFieldValue(0).trim();
    const base = normalizeBaseUrl(address);
    const token = alert.textFieldValue(1).trim() || (current ? current.token : "");
    if (!base) {
      await showInfo("Перевір адресу", "Вона має починатися з https:// і не містити пробілів чи параметрів.");
    } else if (!token || /\s/.test(token)) {
      await showInfo("Перевір токен", "Він не може бути порожнім або містити пробіли.");
    } else {
      Keychain.set(KEY_BASE, base);
      Keychain.set(KEY_TOKEN, token);
      forgetSaved();
      return true;
    }
  }
}

async function runInApp() {
  if (readSettings().problem === "setup" && !(await askSettings(null))) return;
  while (true) {
    const menu = new Alert();
    menu.title = "Віджет Garmin";
    menu.addAction("Малий віджет");
    menu.addAction("Середній віджет");
    menu.addAction("Змінити налаштування");
    menu.addCancelAction("Закрити");
    const choice = await menu.presentAlert();
    if (choice === 0) await buildWidget(await loadView(), "small", new Date()).presentSmall();
    else if (choice === 1) await buildWidget(await loadView(), "medium", new Date()).presentMedium();
    else if (choice === 2) {
      const current = readSettings();
      await askSettings(current.problem ? null : current);
    } else return;
  }
}

async function main() {
  if (config.runsInApp) await runInApp();
  else Script.setWidget(buildWidget(await loadView(), config.widgetFamily, new Date()));
  Script.complete();
}

await main();
