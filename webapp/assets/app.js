(() => {
"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const NANO = 1000000000n;
const NB = " ";
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

/* ---------- деньги: всё в целых числах, как на сервере ---------- */
const group = (n) => n.toString().replace(/\B(?=(\d{3})+(?!\d))/g, NB);
function fmtGram(n, places = 4) {
  n = BigInt(n);
  const frac = (n % NANO).toString().padStart(9, "0").slice(0, places).replace(/0+$/, "");
  return group(n / NANO) + (frac ? "," + frac : "");
}
function plainGram(n) {
  n = BigInt(n);
  const frac = (n % NANO).toString().padStart(9, "0").replace(/0+$/, "");
  return (n / NANO).toString() + (frac ? "." + frac : "");
}
function fmtRub(k) {
  k = BigInt(k);
  const frac = (k % 100n).toString().padStart(2, "0");
  return group(k / 100n) + (frac === "00" ? "" : "," + frac);
}
function plainRub(k) {
  k = BigInt(k);
  const frac = (k % 100n).toString().padStart(2, "0");
  return (k / 100n).toString() + (frac === "00" ? "" : "." + frac);
}
// -> {v: BigInt} или {err: "fmt" | "dec"}
function parseDec(raw, dec) {
  const s = String(raw).trim().replace(/[\s ]/g, "").replace(",", ".");
  if (!/^\d{1,12}(\.\d*)?$/.test(s)) return { err: "fmt" };
  const [w, f = ""] = s.split(".");
  if (f.length > dec) return { err: "dec" };
  return { v: BigInt(w) * 10n ** BigInt(dec) + BigInt((f + "0".repeat(dec)).slice(0, dec)) };
}
const payoutKop = (nano, rate) => (nano * BigInt(rate)) / NANO;
const gramFor = (kop, rate) => ((kop * NANO) / BigInt(rate) / 100000n) * 100000n;
const plural = (n, forms) => {
  const a = Math.abs(n) % 100, b = a % 10;
  return a > 10 && a < 20 ? forms[2] : b > 1 && b < 5 ? forms[1] : b === 1 ? forms[0] : forms[2];
};
function fmtDate(ts) {
  return new Date(ts * 1000).toLocaleString("ru-RU",
    { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }).replace(",", "");
}

/* ---------- мелочи интерфейса ---------- */
const store = {
  get(k) { try { return localStorage.getItem(k) || ""; } catch (e) { return ""; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* без хранилища тоже работает */ } },
};
const haptic = (kind = "success") => { try { tg.HapticFeedback.notificationOccurred(kind); } catch (e) { /* нет */ } };

let toastTimer;
function toast(text, bad = false) {
  const el = $("#toast");
  el.textContent = text;
  el.className = "toast" + (bad ? " bad" : "");
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, bad ? 4200 : 2400);
  haptic(bad ? "error" : "success");
}

function openSheet({ title, lead, rows = [], note, ok, no = "Назад", danger = false, onOk, onNo }) {
  $("#sheet-title").textContent = title;
  const leadEl = $("#sheet-lead");
  leadEl.hidden = !lead; leadEl.textContent = lead || "";
  $("#sheet-rows").innerHTML = rows.map(([k, v]) =>
    `<div class="kv"><dt class="k">${esc(k)}</dt><dd class="v">${esc(v)}</dd></div>`).join("");
  const noteEl = $("#sheet-note");
  noteEl.hidden = !note; noteEl.textContent = note || "";
  const okBtn = $("#sheet-ok");
  okBtn.textContent = ok;
  okBtn.className = "btn " + (danger ? "danger" : "primary");
  okBtn.disabled = false;
  okBtn.onclick = async () => {
    okBtn.disabled = true;
    try { await onOk(); closeSheet(); }
    catch (e) { toast(e.message, true); okBtn.disabled = false; }
  };
  const noBtn = $("#sheet-no");
  noBtn.textContent = no;
  noBtn.onclick = onNo ? async (e) => {
    e.preventDefault();
    try { noBtn.disabled = true; await onNo(); closeSheet(); }
    catch (err) { toast(err.message, true); }
    finally { noBtn.disabled = false; }
  } : () => closeSheet();
  $("#sheet").hidden = false;
  okBtn.focus({ preventScroll: true });
}
function closeSheet() { $("#sheet").hidden = true; }
document.addEventListener("click", (e) => { if (e.target.closest("[data-close]")) closeSheet(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSheet(); });

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); }
  catch (e) {
    const t = document.createElement("textarea");
    t.value = text; t.style.position = "fixed"; t.style.opacity = "0";
    document.body.appendChild(t); t.select();
    try { document.execCommand("copy"); } catch (err) { /* нет */ }
    t.remove();
  }
  toast("Скопировано");
}

/* ---------- запросы ---------- */
async function api(path, body = {}) {
  let r;
  try {
    r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Init-Data": (tg && tg.initData) || "" },
      body: JSON.stringify(body),
    });
  } catch (e) { throw new Error("Нет связи. Проверьте интернет и повторите"); }
  let data = {};
  try { data = await r.json(); } catch (e) { /* пустой ответ */ }
  if (r.status === 401) { showBlocked(); throw new Error(data.error || "Откройте приложение из Telegram"); }
  if (!r.ok) throw new Error(data.error || "Что-то пошло не так. Попробуйте ещё раз");
  return data;
}

/* ---------- состояние ---------- */
let S = null;
let offset = 0;
let tab = "sell";
let refreshing = false;
let sellKey = null;
let lastBuySig = null;

const now = () => Math.floor(Date.now() / 1000 + offset);

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    S = await api("/api/state");
    offset = S.now - Date.now() / 1000;
    boot();
    render();
  } catch (e) {
    if (!S) setTimeout(refresh, 3000);
  } finally { refreshing = false; }
}

function boot() {
  if (!$("#boot").hidden) {
    $("#boot").hidden = true;
    $("#app").hidden = false;
    $("#tabs").hidden = false;
    showTab(tab, true);
  }
}

function render() {
  $("#tab-admin").hidden = !S.me.admin;
  renderSell();
  renderBuy();
  renderRef();
  if (tab === "support") loadSupport();
  if (tab === "admin" && S.me.admin) loadAdmin();
}

function showTab(name, initial = false) {
  if (name === "admin" && !(S && S.me.admin)) name = "sell";
  tab = name;
  $$(".view").forEach((v) => { v.hidden = v.id !== "view-" + name; });
  $$(".tab").forEach((t) => t.classList.toggle("on", t.dataset.tab === name));
  if (!initial) window.scrollTo({ top: 0 });
  if (name === "ref" && S) { store.set("seenTickets", String(S.me.tickets)); renderRef(); }
  if (name === "support") loadSupport();
  if (name === "admin") loadAdmin();
}
$("#tabs").addEventListener("click", (e) => {
  const b = e.target.closest(".tab");
  if (b) showTab(b.dataset.tab);
});

/* ---------- продать ---------- */
const STATUS_SELL = {
  pending: ["Ждёт выплаты", "wait"], paid: ["Выплачено", "ok"], rejected: ["Отклонена", "bad"],
};

function renderSell() {
  const bal = BigInt(S.me.balance);
  $("#balance").textContent = fmtGram(bal);
  $("#balance-rub").textContent = bal > 0n
    ? `≈ ${fmtRub(payoutKop(bal, S.sell_rate))} ₽ по курсу ${fmtRub(S.sell_rate)} ₽`
    : "Пополните баланс, чтобы продать GRAM";
  $("#dep-address").textContent = S.cfg.address;
  $("#dep-comment").textContent = String(S.me.id);
  $("#sell-rate").textContent = fmtRub(S.sell_rate);

  $("#sells-block").hidden = S.sells.length === 0;
  $("#sells-list").innerHTML = S.sells.map((s) => {
    const [label, cls] = STATUS_SELL[s.status] || [s.status, ""];
    const why = s.status === "rejected" && s.reason ? `. ${esc(s.reason)}` : "";
    return `<li><div class="row-main"><div class="row-title">${fmtRub(s.payout)} ₽</div>
      <div class="row-sub">${fmtGram(s.amount)} GRAM, ${fmtDate(s.at)}${why}</div></div>
      <div class="row-end"><span class="tag ${cls}">${label}</span></div></li>`;
  }).join("");
  updateSellForm();
}

function sellInput() {
  const raw = $("#sell-amount").value;
  const bal = BigInt(S.me.balance), min = BigInt(S.cfg.min_sell);
  const out = { raw, bal, min, ok: false, n: null, hint: "", bad: false };
  if (!raw.trim()) {
    out.hint = bal < min ? `Чтобы продать, пополните баланс: минимум ${fmtGram(min)} GRAM`
                         : `Доступно ${fmtGram(bal, 9)} GRAM`;
    return out;
  }
  const p = parseDec(raw, 9);
  out.bad = true;
  if (p.err === "fmt") out.hint = "Введите число, например 2,5";
  else if (p.err === "dec") out.hint = "Не больше 9 знаков после запятой";
  else if (p.v <= 0n) out.hint = "Сумма должна быть больше нуля";
  else if (p.v < min) out.hint = `Минимум ${fmtGram(min)} GRAM`;
  else if (p.v > bal) out.hint = `На балансе только ${fmtGram(bal, 9)} GRAM`;
  else { out.bad = false; out.ok = true; out.n = p.v; }
  return out;
}

function updateSellForm() {
  const f = sellInput();
  const hint = $("#sell-hint");
  hint.textContent = f.hint;
  hint.className = "hint" + (f.bad ? " bad" : "");
  $("#sell-amount").classList.toggle("bad", f.bad);
  $("#sell-reveal").classList.toggle("open", f.ok);
  if (f.ok) $("#sell-get").textContent = fmtRub(payoutKop(f.n, S.sell_rate)) + " ₽";
}

$("#sell-amount").addEventListener("input", updateSellForm);
$("#sell-all").addEventListener("click", () => {
  const bal = BigInt(S.me.balance);
  if (bal <= 0n) return toast("На балансе пока нет GRAM", true);
  $("#sell-amount").value = plainGram(bal);
  updateSellForm();
});
["phone", "bank", "name"].forEach((k) => {
  const el = $("#sell-" + k);
  el.value = store.get("sell_" + k);
  el.addEventListener("input", () => el.classList.remove("bad"));
});

$("#sell-go").addEventListener("click", () => {
  const f = sellInput();
  if (!f.ok) return updateSellForm();
  const phone = $("#sell-phone").value.trim();
  const bank = $("#sell-bank").value.trim();
  const name = $("#sell-name").value.trim();
  const problems = [];
  if (phone.replace(/\D/g, "").length < 10) problems.push(["phone", "Проверьте номер телефона"]);
  if (bank.length < 2) problems.push(["bank", "Укажите банк"]);
  if (name.length < 2) problems.push(["name", "Укажите имя получателя"]);
  $$("#sell-reveal input").forEach((i) => i.classList.remove("bad"));
  if (problems.length) {
    problems.forEach(([k]) => $("#sell-" + k).classList.add("bad"));
    return toast(problems[0][1], true);
  }
  if (!sellKey) sellKey = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now());
  const amount = plainGram(f.n);
  openSheet({
    title: "Проверьте реквизиты",
    lead: "Если в данных ошибка, деньги могут уйти не туда. Отменить выплату после отправки нельзя.",
    rows: [
      ["Продаёте", `${fmtGram(f.n, 9)} GRAM`],
      ["Курс", `${fmtRub(S.sell_rate)} ₽`],
      ["Получите", `${fmtRub(payoutKop(f.n, S.sell_rate))} ₽`],
      ["Телефон", phone],
      ["Банк", bank],
      ["Получатель", name],
    ],
    ok: "Всё верно, продать",
    no: "Исправить",
    onOk: async () => {
      await api("/api/sell", { amount, phone, bank, name, rate: String(S.sell_rate), key: sellKey });
      sellKey = null;
      store.set("sell_phone", phone); store.set("sell_bank", bank); store.set("sell_name", name);
      $("#sell-amount").value = "";
      toast("Заявка принята. Напишем, когда отправим деньги");
      await refresh();
    },
  });
});

/* ---------- купить ---------- */
const STATUS_BUY = {
  waiting: ["Ищем ордер", "wait"], offered: ["Есть ордер", "wait"],
  await_requisites: ["Готовим реквизиты", "wait"], await_payment: ["Ждём оплату", "wait"],
  await_receipt: ["Ждём чек", "wait"], await_address: ["Ждём адрес", "wait"],
  review: ["Проверяем оплату", "wait"], done: ["Готово", "ok"],
  cancelled: ["Отменена", "bad"], rejected: ["Отклонена", "bad"],
};

function dealRows(b, withGram = true) {
  const rows = [["Заявка", "№" + b.id]];
  if (b.order) {
    rows.push(["Курс", fmtRub(b.order.rate) + " ₽"]);
    if (withGram) rows.push(["GRAM", fmtGram(b.order.gram)]);
    rows.push(["К оплате", fmtRub(b.order.amount) + " ₽"]);
  }
  return `<div class="deal">${rows.map(([k, v]) =>
    `<div class="kv"><span class="k">${k}</span><span class="v">${esc(v)}</span></div>`).join("")}</div>`;
}

function timerLine(text, deadline) {
  return deadline
    ? `<p class="countdown">${text} <span class="timer" data-deadline="${deadline}"></span></p>` : "";
}

function supportLine() {
  return S.cfg.support ? `<p class="fine">Что-то пошло не так? Напишите оператору @${esc(S.cfg.support)}.</p>` : "";
}

function buyForm() {
  const hist = S.buys.length ? `<section class="block"><h2>Прошлые заявки</h2><ul class="rows">${
    S.buys.map((b) => {
      const [label, cls] = STATUS_BUY[b.status] || [b.status, ""];
      const done = b.status === "done" && b.order;
      const title = done ? `${fmtGram(b.order.gram)} GRAM` : `Заявка №${b.id}`;
      const sub = done ? `${fmtRub(b.order.amount)} ₽, ${fmtDate(b.changed_at)}`
                       : `на ${fmtRub(b.want)} ₽, ${fmtDate(b.created_at)}${b.reason ? ". " + esc(b.reason) : ""}`;
      return `<li><div class="row-main"><div class="row-title">${title}</div><div class="row-sub">${sub}</div></div>
        <div class="row-end"><span class="tag ${cls}">${label}</span></div></li>`;
    }).join("")}</ul></section>` : "";
  if (S.cfg.operators_sleep) return `
    <div class="notice plain">Все операторы бота спят. В данный момент купить GRAM не получится.</div>
    ${hist}`;
  return `
    <div class="rate-hero">
      <p class="big"><span id="b-rate"></span><small>₽ за 1 GRAM</small></p>
      <p id="b-rate-note"></p>
    </div>
    <label class="field">
      <span class="field-label">На какую сумму купить</span>
      <span class="input-wrap"><input id="buy-amount" inputmode="decimal" autocomplete="off" placeholder="0"><span class="suffix">₽</span></span>
    </label>
    <p class="hint" id="buy-hint" aria-live="polite"></p>
    <label class="field"><span class="field-label">Максимум платежей</span>
      <select id="buy-parts"><option value="1">До 1 платежа</option><option value="2">До 2 платежей</option><option value="3">До 3 платежей</option><option value="4">До 4 платежей</option><option value="5">До 5 платежей</option></select>
    </label>
    <button class="btn primary" data-act="buy-go" id="buy-go">Купить GRAM</button>
    <div class="notice plain">Подберём ордер и напишем в бот. Платить нужно только по реквизитам из ордера, а после оплаты обязательно прислать чек в формате PDF.</div>
    ${hist}`;
}

function buyActive(b) {
  const sup = supportLine();
  switch (b.status) {
    case "waiting":
      return `<div class="status-hero"><div class="pulse"></div><h2>Ищем ордер</h2>
        <p>Заявка №${b.id} на ${fmtRub(b.want)} ₽ принята. Ожидайте доступных ордеров. Как только появится подходящий, пришлём сообщение в бот.</p></div>
        <button class="btn secondary" data-act="cancel">Отменить заявку</button>`;
    case "offered":
      return `<div class="deal-head"><p class="big">${fmtGram(b.order.gram)}<small>GRAM</small></p></div>
        ${dealRows(b, false)}
        <div class="notice">После оплаты обязательно нужен PDF-чек. Без него GRAM не отправим.</div>
        ${timerLine("Ордер ждёт вашего ответа:", b.deadline)}
        <button class="btn primary" data-act="accept">Принять ордер</button>
        <button class="btn secondary" data-act="decline">Отклонить</button>`;
    case "await_requisites":
      return `<div class="status-hero"><div class="pulse"></div><h2>Готовим реквизиты</h2>
        <p>Обычно это занимает 1–2 минуты. Экран обновится сам, закрывать его не нужно.</p></div>
        ${dealRows(b)}
        <button class="btn ghost" data-act="cancel">Отменить заявку</button>`;
    case "await_payment":
      return `<div class="deal-head"><p class="big">${fmtRub(Math.floor(b.order.amount / b.payment_parts) + (b.payment_part === b.payment_parts ? b.order.amount % b.payment_parts : 0))}<small>₽ к оплате · платёж ${b.payment_part} из ${b.payment_parts}</small></p></div>
        <div class="copy-box"><div class="copy-text"><span class="copy-label">Реквизиты</span>
          <span class="req-text">${esc(b.requisites)}</span></div>
          <button class="copy-btn" data-copy="req" aria-label="Скопировать реквизиты"><svg viewBox="0 0 24 24"><rect x="8.5" y="8.5" width="11" height="11" rx="3"/><path d="M15.5 8.5v-1a3 3 0 0 0-3-3h-5a3 3 0 0 0-3 3v5a3 3 0 0 0 3 3h1"/></svg></button></div>
        ${timerLine("На оплату осталось", b.deadline)}
        <div class="notice">Переводите именно эту сумму и только по этим реквизитам. Потом нажмите «Я оплатил» и пришлите PDF-чек в бот.</div>
        <button class="btn primary" data-act="paid">Я оплатил</button>
        <button class="btn ghost" data-act="cancel">Отменить заявку</button>`;
    case "await_receipt":
      return `<div class="status-hero"><div class="pulse"></div><h2>Пришлите чек</h2>
        <p>Платёж ${b.payment_part} из ${b.payment_parts}. Откройте чат с ботом и прикрепите PDF-чек из банка. В приложении банка выберите «Квитанция» или «Чек» и сохраните файлом. Скриншоты и фото не подойдут.</p></div>
        <button class="btn primary" data-act="chat">Открыть чат с ботом</button>${sup}`;
    case "await_address":
      return `<div class="status-hero left"><h2>Куда отправить GRAM?</h2>
        <p>Вставьте адрес вашего кошелька TON. Его можно прислать и сообщением в чате с ботом.</p></div>
        <label class="field"><span class="field-label">Адрес кошелька</span>
        <input id="addr-input" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="UQ…"></label>
        <button class="btn primary" data-act="addr-go">Продолжить</button>${sup}`;
    case "review":
      return `<div class="status-hero"><div class="pulse"></div><h2>Проверяем оплату</h2>
        <p>Как только проверим чек и отправим GRAM, напишем в бот.</p></div>
        ${dealRows(b)}
        <div class="deal"><div class="kv"><span class="k">Кошелёк</span><span class="v mono">${esc(b.address)}</span></div></div>${sup}`;
    default:
      return buyForm();
  }
}

function renderBuy() {
  const b = S.buy;
  const last = S.buys[0];
  const sig = b ? [b.id, b.status, b.order ? b.order.id : 0, b.has_receipt].join(":")
                : "form:" + (S.buy_rate ? 1 : 0) + ":" + (last ? last.id + last.status : "");
  const view = $("#view-buy");
  if (sig !== lastBuySig) {
    lastBuySig = sig;
    view.innerHTML = b ? buyActive(b) : buyForm();
  }
  if (!b && !S.cfg.operators_sleep) updateBuyForm();
  tickTimers();
}

function buyInput() {
  const el = $("#buy-amount");
  const out = { ok: false, bad: false, hint: "", kop: null };
  if (S.cfg.operators_sleep) { out.hint = "Все операторы бота спят. В данный момент купить GRAM не получится."; out.bad = true; return out; }
  if (!S.buy_rate) { out.hint = "Курс ещё не установлен. Загляните чуть позже"; out.bad = true; return out; }
  if (!el.value.trim()) { out.hint = `От ${fmtRub(S.cfg.min_buy)} до ${fmtRub(S.cfg.max_buy)} ₽`; return out; }
  const p = parseDec(el.value, 2);
  out.bad = true;
  if (p.err === "fmt") out.hint = "Введите сумму, например 5000";
  else if (p.err === "dec") out.hint = "Не больше 2 знаков после запятой";
  else if (p.v < BigInt(S.cfg.min_buy)) out.hint = `Минимум ${fmtRub(S.cfg.min_buy)} ₽`;
  else if (p.v > BigInt(S.cfg.max_buy)) out.hint = `Максимум ${fmtRub(S.cfg.max_buy)} ₽`;
  else {
    out.bad = false; out.ok = true; out.kop = p.v;
    out.gram = gramFor(p.v, S.buy_rate.rate);
    out.hint = `Около ${fmtGram(out.gram)} GRAM. Точную сумму покажем в ордере`;
  }
  return out;
}

function updateBuyForm() {
  if (!$("#buy-amount")) return;
  const r = S.buy_rate;
  $("#b-rate").textContent = r ? fmtRub(r.rate) : "нет";
  $("#b-rate-note").textContent = !r ? "Курс ещё не установлен. Загляните чуть позже."
    : r.fresh ? "Курс на сегодня. Обновляется каждое утро."
              : "Новый курс ещё не опубликован, действует последний.";
  const f = buyInput();
  const hint = $("#buy-hint");
  hint.textContent = f.hint;
  hint.className = "hint" + (f.bad && $("#buy-amount").value.trim() ? " bad" : f.ok ? " ok" : "");
  $("#buy-go").disabled = !r;
}

function confirmCancel() {
  openSheet({
    title: "Отменить заявку?", lead: "Если вы уже перевели деньги, не отменяйте: пришлите чек.",
    ok: "Да, отменить", no: "Оставить", danger: true,
    onOk: async () => { await api("/api/buy/cancel", { id: S.buy.id }); toast("Заявка отменена"); await refresh(); },
  });
}

$("#view-buy").addEventListener("input", (e) => { if (e.target.id === "buy-amount") updateBuyForm(); });
$("#view-buy").addEventListener("click", (e) => {
  const act = e.target.closest("[data-act]");
  if (!act || !S) return;
  const b = S.buy;
  switch (act.dataset.act) {
    case "buy-go": {
      const f = buyInput();
      if (!f.ok) return updateBuyForm();
      openSheet({
        title: "Всё верно?",
        rows: [["Сумма", fmtRub(f.kop) + " ₽"], ["Максимум платежей", "до " + $("#buy-parts").value], ["Курс", fmtRub(S.buy_rate.rate) + " ₽"],
               ["Получите", "около " + fmtGram(f.gram) + " GRAM"]],
        note: "Дальше подберём ордер. Когда он появится, придёт сообщение в бот.",
        ok: "Да, оставить заявку", no: "Изменить",
        onOk: async () => {
          await api("/api/buy", { amount: plainRub(f.kop), rate: String(S.buy_rate.rate), payment_parts: Number($("#buy-parts").value) });
          toast("Заявка принята. Ожидайте ордер");
          await refresh();
        },
      });
      break;
    }
    case "cancel": confirmCancel(); break;
    case "accept":
      api("/api/buy/accept", { id: b.id, order: b.order.id })
        .then(() => { haptic(); return refresh(); }).catch((err) => { toast(err.message, true); refresh(); });
      break;
    case "decline":
      openSheet({
        title: "Отклонить предложенный ордер?",
        lead: "Выберите, что сделать с вашей заявкой. В любом случае этот ордер больше не будет вам предложен.",
        ok: "Отклонить и удалить заявку",
        no: "Только отклонить ордер",
        danger: true,
        onOk: async () => {
          await api("/api/buy/decline", { id: b.id, order: b.order.id, remove_buy: true });
          toast("Ордер отклонён, заявка удалена");
          await refresh();
        },
        onNo: async () => {
          await api("/api/buy/decline", { id: b.id, order: b.order.id, remove_buy: false });
          toast("Ордер отклонён. Заявка остаётся активной");
          await refresh();
        },
      });
      break;
    case "paid":
      openSheet({
        title: "Вы уже оплатили?", lead: "Нажимайте, только когда деньги переведены. Следом пришлите PDF-чек в бот.",
        ok: "Да, я оплатил", no: "Ещё нет",
        onOk: async () => { await api("/api/buy/paid", { id: b.id }); await refresh(); },
      });
      break;
    case "chat": if (tg) tg.close(); break;
    case "addr-go": {
      const address = $("#addr-input").value.trim();
      if (address.length < 10) return toast("Вставьте адрес кошелька целиком", true);
      openSheet({
        title: "Проверьте адрес", lead: "После отправки GRAM перевод не отменить.",
        rows: [["Кошелёк", address], ["Сумма", fmtGram(b.order.gram) + " GRAM"]],
        ok: "Всё верно", no: "Исправить",
        onOk: async () => { await api("/api/buy/address", { id: b.id, address }); haptic(); await refresh(); },
      });
      break;
    }
  }
});

/* ---------- таймеры ---------- */
let expiredPing = 0;
function tickTimers() {
  $$("[data-deadline]").forEach((el) => {
    const left = Number(el.dataset.deadline) - now();
    const s = Math.max(0, left);
    el.textContent = String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
    if (left <= 0 && Date.now() - expiredPing > 5000) { expiredPing = Date.now(); refresh(); }
  });
}
setInterval(tickTimers, 1000);

/* ---------- рефералы ---------- */
function renderRef() {
  const tickets = S.me.tickets;
  $("#tickets").textContent = tickets;
  const link = S.ref.link;
  $("#ref-link").innerHTML = link ? esc(link).replace(/([\/?=])/g, "$1<wbr>") : "Ссылка появится через минуту";
  $("#ref-share").hidden = !link;
  $("#ref-stat").textContent = `Приглашено: ${S.ref.invited}. Всего ${tickets} ${plural(tickets, ["билет", "билета", "билетов"])}.`;
  $("#ref-dot").hidden = tab === "ref" || tickets <= Number(store.get("seenTickets") || 0);
}
$("#ref-share").addEventListener("click", () => {
  const link = S.ref.link;
  const url = "https://t.me/share/url?url=" + encodeURIComponent(link) +
    "&text=" + encodeURIComponent("Меняю GRAM на рубли и обратно. Заходи по моей ссылке:");
  if (tg && tg.openTelegramLink) tg.openTelegramLink(url); else window.open(url, "_blank");
});

document.addEventListener("click", (e) => {
  const c = e.target.closest("[data-copy]");
  if (!c || !S) return;
  const req = S.buy && S.buy.requisites || "";
  const phone = req.split(/\r?\n/).map(line => line.trim()).find(Boolean) || "";
  const map = { address: S.cfg.address, comment: String(S.me.id), link: S.ref.link, req: phone };
  if (map[c.dataset.copy]) {
    const value = c.dataset.copy === "req"
      ? String(map.req).split(/\r?\n/).map(line => line.trim()).find(Boolean) || ""
      : map[c.dataset.copy];
    copyText(value);
  }
});

/* ---------- поддержка ---------- */
let supportBusy = false;
let supportTopic = "Покупка";
async function loadSupport() {
  try {
    const data = await api("/api/support/state");
    $("#support-note").textContent = data.enabled
      ? "Ответы поддержки также придут в чат с ботом."
      : "Чат поддержки пока не настроен администратором.";
    $("#support-send").disabled = !data.enabled || supportBusy;
    $("#support-telegram").hidden = !S.cfg.support;
    const list = $("#support-messages");
    list.innerHTML = data.messages.length ? data.messages.map(m => {
      const mine = m.sender !== "admin";
      return `<li class="support-message ${mine ? "mine" : "theirs"}">
        <div class="support-message-head">${mine ? "Вы" : "Поддержка"}<span>${fmtDate(m.created_at)}</span></div>
        <div class="support-message-text">${esc(m.text)}</div>
      </li>`;
    }).join("") : '<li class="empty">Обращений пока нет</li>';
  } catch (e) { /* обновится при следующем открытии */ }
}
$("#support-topics").addEventListener("click", (e) => {
  const button = e.target.closest("[data-support-topic]");
  if (!button) return;
  supportTopic = button.dataset.supportTopic;
  $$("#support-topics .topic").forEach((el) => {
    const active = el === button;
    el.classList.toggle("on", active);
    el.setAttribute("aria-pressed", String(active));
  });
});
$("#support-text").addEventListener("input", () => {
  $("#support-length").textContent = `${$("#support-text").value.length} / 1000 символов`;
});
$("#support-send").addEventListener("click", async () => {
  const field = $("#support-text"), value = field.value.trim();
  const order = $("#support-order").value.trim();
  if (!value || supportBusy) return;
  if (order && !/^\d{1,12}$/.test(order)) return toast("Проверьте номер заявки", true);
  supportBusy = true; $("#support-send").disabled = true;
  try {
    await api("/api/support/send", { text: value, category: supportTopic, order_id: order });
    field.value = ""; $("#support-order").value = "";
    $("#support-length").textContent = "До 1000 символов";
    toast("Сообщение отправлено");
    await loadSupport();
  } catch (e) { toast(e.message, true); }
  finally { supportBusy = false; $("#support-send").disabled = false; }
});
$("#support-telegram").addEventListener("click", () => {
  if (!S.cfg.support) return;
  const url = "https://t.me/" + encodeURIComponent(S.cfg.support);
  if (tg && tg.openTelegramLink) tg.openTelegramLink(url); else window.open(url, "_blank");
});
/* ---------- админ ---------- */
let A = null;
const ORDER_STATUS = { open: ["Свободен", "ok"], offered: ["Предложен", "wait"], taken: ["Принят", "wait"] };

function setList(el, html) {
  if (el.contains(document.activeElement) && document.activeElement.tagName === "INPUT") return;
  if (el.dataset.sig !== html) { el.dataset.sig = html; el.innerHTML = html; }
}

async function loadAdmin() {
  try { A = await api("/api/admin/state"); } catch (e) { return; }
  const owner = A.role === "owner";
  $$("[data-owner-only]").forEach((el) => { el.hidden = !owner; });
  if (owner) {
    const st = A.stats;
    $("#adm-operators-state").textContent = A.operators_sleep ? "Сейчас закрыт: операторы спят." : "Сейчас открыт: операторы работают.";
    $("#adm-admin-add").addEventListener("click", async () => {
  const user = $("#adm-admin-id").value.trim();
  if (!/^\\d{1,15}$/.test(user) || Number(user) <= 0) return toast("Введите числовой Telegram ID", true);
  if (await adminCall("/api/admin/admins/add", { user: Number(user) }, "Администратор добавлен")) {
    $("#adm-admin-id").value = "";
  }
});
$("#adm-admins").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-admin-remove]");
  if (!b) return;
  const user = Number(b.dataset.adminRemove);
  openSheet({
    title: "Удалить администратора?",
    rows: [["Telegram ID", String(user)]],
    ok: "Удалить", no: "Назад", danger: true,
    onOk: async () => {
      await api("/api/admin/admins/remove", { user });
      toast("Администратор удалён");
      await loadAdmin();
    },
  });
});

$("#adm-operators-toggle").textContent = A.operators_sleep ? "Открыть бота" : "Закрыть бота (операторы спят)";
    $("#adm-stats").textContent =
      `Пользователей: ${st.users}. На балансах ${fmtGram(st.held)} GRAM. Выплат в очереди: ${st.sells_pending}. Покупок в работе: ${st.buys_active}.`;
    $("#adm-rate-note").textContent = A.buy_rate == null ? "Курс ещё ни разу не вводили, покупка закрыта."
      : A.buy_rate_day === A.today ? `Сегодня действует ${fmtRub(A.buy_rate)} ₽.`
      : `Сегодня курс ещё не введён, действует прошлый: ${fmtRub(A.buy_rate)} ₽.`;
    $("#adm-sell-now").textContent = fmtRub(S.sell_rate);
    $("#adm-address-now").textContent = A.deposit_address;
    $("#adm-address-source").textContent = A.deposit_address_saved
      ? "Сохранён здесь, в админке. Переменная DEPOSIT_ADDRESS на Render не используется."
      : "Взят из переменной DEPOSIT_ADDRESS на Render.";
    if (document.activeElement.id !== "adm-min-buy")
      $("#adm-min-buy").value = A.min_buy_saved ? plainRub(A.min_buy) : "";
    if (document.activeElement.id !== "adm-support")
      $("#adm-support").value = A.support_username_saved ? A.support_username : "";
    $("#adm-settings-source").textContent =
      "Минимум: " + (A.min_buy_saved ? "значение из админки" : "Render") +
      "; поддержка: " + (A.support_username_saved ? "значение из админки" : "Render") + ".";
    if (!$("#adm-order-rate").value && A.buy_rate != null && document.activeElement.id !== "adm-order-rate")
      $("#adm-order-rate").value = plainRub(A.buy_rate);
    setList($("#adm-admins"), A.admins.map((a) =>
      `<li><div class="row-main"><div class="row-title">${a.id}</div><div class="row-sub">${a.role === "owner" ? "Владелец" : "Администратор"}</div></div>` +
      (a.role === "admin" ? `<button class="btn danger mini" data-admin-remove="${a.id}">Удалить</button>` : "") + "</li>").join(""));
    $("#adm-wait-block").hidden = A.waiting.length === 0;
    setList($("#adm-buys"), A.buys.length ? A.buys.map((b) => {
      const status = STATUS_BUY[b.status] || [b.status, ""];
      return '<li class="col"><div class="row-main">' +
        '<div class="row-title">Заявка №' + b.id + ': ' + esc(b.name || "без имени") + ' (ID ' + b.user + ')</div>' +
        '<div class="row-sub">' + fmtRub(b.want) + ' ₽ · ' + status[0] + (b.order_id ? ' · ордер №' + b.order_id : '') + '</div>' +
        '</div><div class="row-form"><input data-buy-reason="' + b.id + '" maxlength="300" placeholder="Причина закрытия" autocomplete="off">' +
        '<button class="btn danger mini" data-adm="del-buy" data-id="' + b.id + '">Удалить заявку</button></div></li>';
    }).join("") : '<li><div class="row-sub">Активных заявок нет</div></li>');
    setList($("#adm-wait"), A.waiting.map((w) =>
      `<li><div class="row-main"><div class="row-title">Заявка №${w.id}, ${esc(w.name || "без имени")}</div>
       <div class="row-sub">хочет купить на ${fmtRub(w.want)} ₽</div></div></li>`).join(""));
    $("#adm-dep-block").hidden = A.unassigned.length === 0;
    setList($("#adm-deps"), A.unassigned.map((d) =>
      `<li class="col"><div class="row-title">${fmtGram(d.amount, 9)} GRAM</div>
       <div class="row-sub">Комментарий: ${esc(d.comment) || "пусто"}. Отправитель: ${esc(d.source.slice(0, 6))}…${esc(d.source.slice(-4))}. ${fmtDate(d.at)}</div>
       <div class="row-form"><input inputmode="numeric" placeholder="Номер пользователя" data-dep-user="${d.id}">
       <button class="btn primary mini" data-adm="assign" data-id="${d.id}">Зачислить</button></div></li>`).join(""));
  }
  setList($("#adm-orders"), A.orders.length ? A.orders.map((o) => {
    const [label, cls] = ORDER_STATUS[o.status] || [o.status, ""];
    const g = fmtGram(gramFor(BigInt(o.amount), o.rate));
    return `<li><div class="row-main"><div class="row-title">№${o.id}: ${fmtRub(o.amount)} ₽ по ${fmtRub(o.rate)} ₽</div>
      <div class="row-sub">${g} GRAM <span class="tag ${cls}">${label}</span></div></div>` +
      (owner ? `<button class="btn secondary mini" data-adm="del-order" data-id="${o.id}">Отменить</button>` : "") + "</li>";
  }).join("") : `<li><div class="row-sub">Ордеров пока нет</div></li>`);
}

$("#adm-operators-toggle").textContent = A.operators_sleep ? "Открыть бота" : "Закрыть бота (операторы спят)";
  $("#adm-stats").textContent =
    `Пользователей: ${st.users}. На балансах ${fmtGram(st.held)} GRAM. Выплат в очереди: ${st.sells_pending}. Покупок в работе: ${st.buys_active}.`;
  $("#adm-rate-note").textContent = A.buy_rate == null ? "Курс ещё ни разу не вводили, покупка закрыта."
    : A.buy_rate_day === A.today ? `Сегодня действует ${fmtRub(A.buy_rate)} ₽.`
    : `Сегодня курс ещё не введён, действует прошлый: ${fmtRub(A.buy_rate)} ₽.`;
  $("#adm-sell-now").textContent = fmtRub(S.sell_rate);
  $("#adm-address-now").textContent = A.deposit_address;
  $("#adm-address-source").textContent = A.deposit_address_saved
    ? "Сохранён здесь, в админке. Переменная DEPOSIT_ADDRESS на Render не используется."
    : "Взят из переменной DEPOSIT_ADDRESS на Render.";
  if (document.activeElement.id !== "adm-min-buy")
    $("#adm-min-buy").value = A.min_buy_saved ? plainRub(A.min_buy) : "";
  if (document.activeElement.id !== "adm-support")
    $("#adm-support").value = A.support_username_saved ? A.support_username : "";
  $("#adm-settings-source").textContent =
    "Минимум: " + (A.min_buy_saved ? "значение из админки" : "Render") +
    "; поддержка: " + (A.support_username_saved ? "значение из админки" : "Render") + ".";
  if (!$("#adm-order-rate").value && A.buy_rate != null && document.activeElement.id !== "adm-order-rate")
    $("#adm-order-rate").value = plainRub(A.buy_rate);

  $("#adm-wait-block").hidden = A.waiting.length === 0;
  setList($("#adm-buys"), A.buys.length ? A.buys.map((b) => {
    const status = STATUS_BUY[b.status] || [b.status, ""];
    return '<li class="col"><div class="row-main">' +
      '<div class="row-title">Заявка №' + b.id + ': ' + esc(b.name || "без имени") + ' (ID ' + b.user + ')</div>' +
      '<div class="row-sub">' + fmtRub(b.want) + ' ₽ · ' + status[0] + (b.order_id ? ' · ордер №' + b.order_id : '') + '</div>' +
      '</div><div class="row-form"><input data-buy-reason="' + b.id + '" maxlength="300" placeholder="Причина закрытия" autocomplete="off">' +
      '<button class="btn danger mini" data-adm="del-buy" data-id="' + b.id + '">Удалить заявку</button></div></li>';
  }).join("") : '<li><div class="row-sub">Активных заявок нет</div></li>');
  setList($("#adm-wait"), A.waiting.map((w) =>
    `<li><div class="row-main"><div class="row-title">Заявка №${w.id}, ${esc(w.name || "без имени")}</div>
     <div class="row-sub">хочет купить на ${fmtRub(w.want)} ₽</div></div></li>`).join(""));

  setList($("#adm-orders"), A.orders.length ? A.orders.map((o) => {
    const [label, cls] = ORDER_STATUS[o.status] || [o.status, ""];
    const g = fmtGram(gramFor(BigInt(o.amount), o.rate));
    return `<li><div class="row-main"><div class="row-title">№${o.id}: ${fmtRub(o.amount)} ₽ по ${fmtRub(o.rate)} ₽</div>
      <div class="row-sub">${g} GRAM <span class="tag ${cls}">${label}</span></div></div>
      <button class="btn secondary mini" data-adm="del-order" data-id="${o.id}">Отменить</button></li>`;
  }).join("") : `<li><div class="row-sub">Ордеров пока нет</div></li>`);

  $("#adm-dep-block").hidden = A.unassigned.length === 0;
  setList($("#adm-deps"), A.unassigned.map((d) =>
    `<li class="col"><div class="row-title">${fmtGram(d.amount, 9)} GRAM</div>
     <div class="row-sub">Комментарий: ${esc(d.comment) || "пусто"}. Отправитель: ${esc(d.source.slice(0, 6))}…${esc(d.source.slice(-4))}. ${fmtDate(d.at)}</div>
     <div class="row-form"><input inputmode="numeric" placeholder="Номер пользователя" data-dep-user="${d.id}">
     <button class="btn primary mini" data-adm="assign" data-id="${d.id}">Зачислить</button></div></li>`).join(""));
}

$("#adm-operators-toggle").addEventListener("click", () => {
  if (!A) return;
  const sleep = !A.operators_sleep;
  openSheet({
    title: sleep ? "Закрыть бота?" : "Открыть бота?",
    lead: sleep ? "Покупка GRAM будет недоступна. Пополнение останется доступным, а заявки на продажу дождутся выплаты до открытия." : "Покупка снова станет доступна, а операторы смогут обрабатывать ожидающие выплаты и заявки.",
    ok: sleep ? "Закрыть бота" : "Открыть бота",
    danger: sleep,
    onOk: async () => { await api("/api/admin/operators", { sleep }); await loadAdmin(); await refresh(); },
  });
});

async function adminCall(path, body, okText) {
  try { await api(path, body); toast(okText); await loadAdmin(); return true; }
  catch (e) { toast(e.message, true); return false; }
}
$("#adm-settings-go").addEventListener("click", async () => {
  const min_buy = $("#adm-min-buy").value.trim();
  const support_username = $("#adm-support").value.trim().replace(/^@/, "");
  const parsedMin = parseDec(min_buy, 2);
  if (min_buy && (parsedMin.err || parsedMin.v <= 0n)) return toast("Проверьте минимальную сумму", true);
  if (support_username && !/^[A-Za-z0-9_]{5,32}$/.test(support_username)) return toast("Проверьте username поддержки", true);
  if (await adminCall("/api/admin/settings", { min_buy, support_username }, "Настройки сохранены")) await refresh();
});
$("#adm-rate-go").addEventListener("click", async () => {
  if (await adminCall("/api/admin/rate", { rate: $("#adm-rate").value }, "Курс покупки сохранён")) { $("#adm-rate").value = ""; refresh(); }
});
$("#adm-sellrate-go").addEventListener("click", async () => {
  if (await adminCall("/api/admin/sellrate", { rate: $("#adm-sellrate").value }, "Курс продажи сохранён")) { $("#adm-sellrate").value = ""; refresh(); }
});
$("#adm-order-go").addEventListener("click", async () => {
  if (await adminCall("/api/admin/order", { amount: $("#adm-order-amount").value, rate: $("#adm-order-rate").value }, "Ордер добавлен")) {
    $("#adm-order-amount").value = ""; refresh();
  }
});
$("#adm-address-go").addEventListener("click", () => {
  const address = $("#adm-address").value.trim();
  if (address.length < 10) return toast("Вставьте адрес кошелька целиком", true);
  openSheet({
    title: "Сменить адрес для пополнения?",
    lead: "Клиенты сразу увидят новый адрес. Переводы, отправленные на старый после смены, не зачислятся автоматически.",
    rows: [["Новый адрес", address]],
    ok: "Сохранить",
    onOk: async () => {
      await api("/api/admin/address", { address });
      $("#adm-address").value = "";
      toast("Адрес сохранён");
      await loadAdmin();
      await refresh();
    },
  });
});
$("#adm-clear-db").addEventListener("click", () => {
  openSheet({
    title: "Очистить базу данных?",
    lead: "Будут удалены история покупок и продаж, переводы, чеки, реферальные данные, настройки и прочие записи. Останутся только балансы пользователей и активные ордера. Занятые ордера вернутся в свободную очередь. Это действие нельзя отменить.",
    ok: "Да, очистить базу",
    no: "Отмена",
    danger: true,
    onOk: async () => {
      await api("/api/admin/clear");
      toast("База очищена. Балансы и активные ордера сохранены");
      await refresh();
      await loadAdmin();
    },
  });
});
$("#adm-bal-go").addEventListener("click", () => {
  const user = $("#adm-bal-user").value.trim(), amount = $("#adm-bal-amount").value.trim();
  const note = $("#adm-bal-note").value.trim();
  if (!/^\d+$/.test(user) || !amount) return toast("Укажите номер пользователя и сумму", true);
  openSheet({
    title: "Изменить баланс?", rows: [["Пользователь", user], ["Сумма", amount + " GRAM"], ["Комментарий", note || "нет"]],
    ok: "Изменить", no: "Назад",
    onOk: async () => {
      await api("/api/admin/balance", { user: Number(user), amount, note });
      toast("Баланс изменён");
      $("#adm-bal-amount").value = ""; $("#adm-bal-note").value = "";
    },
  });
});
$("#view-admin").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-adm]");
  if (!b) return;
  if (b.dataset.adm === "del-order") await adminCall("/api/admin/order/cancel", { id: Number(b.dataset.id) }, "Ордер удалён");
  if (b.dataset.adm === "del-buy") {
    const reason = document.querySelector('input[data-buy-reason="' + b.dataset.id + '"]').value.trim();
    if (!reason) return toast("Укажите причину удаления заявки", true);
    openSheet({
      title: "Удалить заявку №" + b.dataset.id + "?",
      lead: "Заявка будет отклонена, пользователь получит указанную причину. Если оплата уже могла быть отправлена, проверьте её вручную.",
      rows: [["Причина", reason]],
      ok: "Удалить заявку", no: "Назад", danger: true,
      onOk: async () => {
        await api("/api/admin/buy/cancel", { id: Number(b.dataset.id), reason });
        toast("Заявка удалена");
        await loadAdmin();
        await refresh();
      },
    });
  }
  if (b.dataset.adm === "assign") {
    const input = $(`[data-dep-user="${b.dataset.id}"]`);
    if (!/^\d+$/.test(input.value.trim())) return toast("Впишите номер пользователя", true);
    await adminCall("/api/admin/deposit/assign", { id: Number(b.dataset.id), user: Number(input.value.trim()) }, "Перевод зачислен");
  }
});

/* ---------- запуск ---------- */
function showBlocked() {
  $("#boot").hidden = true; $("#app").hidden = true; $("#tabs").hidden = true;
  $("#blocked").hidden = false;
}
function applyTheme() {
  const dark = tg && tg.colorScheme ? tg.colorScheme === "dark"
    : window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  const color = dark ? "#150f26" : "#f6f3fc";
  try { tg.setHeaderColor(color); tg.setBackgroundColor(color); tg.setBottomBarColor(color); } catch (e) { /* старый клиент */ }
}

applyTheme();
if (tg) {
  try { tg.ready(); tg.expand(); tg.disableVerticalSwipes && tg.disableVerticalSwipes(); } catch (e) { /* нет */ }
  tg.onEvent && tg.onEvent("themeChanged", applyTheme);
}
const wanted = new URLSearchParams(location.search).get("tab");
if (["sell", "buy", "ref", "admin", "support"].includes(wanted)) tab = wanted;

if (!tg || !tg.initData) showBlocked();
else {
  refresh();
  setInterval(() => { if (!document.hidden) refresh(); }, 4000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
}
})();
