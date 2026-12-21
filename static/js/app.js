// 알파랩 미국 ETF 자동매매 콘솔 — 프론트엔드
// 원칙: 서버가 실패를 알려주면 그대로 화면에 보여준다. 임의로 채워 넣지 않는다.

const $ = (id) => document.getElementById(id);
let COINS = [], INTERVALS = [], ENTRY_RULES = [], started = false, timers = [];

const won = (n) => (n == null || isNaN(n)) ? "-" : Math.round(n).toLocaleString("ko-KR");
const pct = (n) => (n == null || isNaN(n)) ? "-" : `${n >= 0 ? "+" : ""}${Number(n).toFixed(2)}%`;
const cls = (n) => (n > 0 ? "up" : n < 0 ? "down" : "");
// 서버 메시지를 그대로 innerHTML 에 넣지 않는다 (사유 문자열에 파일 경로가 들어온다)
const escapeHtml = (v) => String(v ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const when = (ms) => new Date(ms).toLocaleString("ko-KR", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });

// 변경 요청(POST)에는 이 헤더를 붙인다. 서버는 이것이 없는 POST 를 거절한다(CSRF) —
// 다른 사이트의 폼 · 스크립트는 사용자 정의 헤더를 붙일 수 없다.
const CSRF_HEADER = { "X-Requested-With": "alpha-console" };

async function api(url, options) {
  const opts = { ...(options || {}) };
  opts.headers = { ...(opts.headers || {}), ...CSRF_HEADER };
  const res = await fetch(url, opts);
  let body = null;
  try { body = await res.json(); } catch (_) {}
  if (res.status === 401 || (res.status === 503 && body?.code === "AUTH_NOT_CONFIGURED")) {
    showGate(body?.code === "AUTH_NOT_CONFIGURED" ? "not_configured" : "expired");
    throw new Error(body?.detail || "인증이 필요합니다.");
  }
  if (!res.ok) throw new Error(body?.detail || `요청 실패 (HTTP ${res.status})`);
  return body;
}

// 서버 · 증권사 · AI 가 준 문자열은 HTML 로 넣지 않는다 (XSS). 기본은 글자 그대로.
function setAlert(el, message, kind) {
  if (!el) return;
  if (!message) { el.classList.add("hidden"); el.textContent = ""; return; }
  el.className = `alert alert-${kind || "error"}`;
  el.textContent = String(message);
}

// 코드가 만든 HTML(굵게 등)만 넣을 때. 안에 들어가는 바깥 문자열은 호출부가 escapeHtml 로 감싼다.
function setAlertHtml(el, html, kind) {
  if (!el) return;
  if (!html) { el.classList.add("hidden"); el.textContent = ""; return; }
  el.className = `alert alert-${kind || "error"}`;
  el.innerHTML = html;
}

// ───────── 인증 ─────────

function showGate(reason) {
  // 세션이 끊겼는데 타이머가 계속 돌면 401 을 반복하며 조용히 실패한다.
  timers.forEach(clearInterval);
  timers = [];
  started = false;
  $("authGate").classList.remove("hidden");
  $("app").classList.add("hidden");
  const pw = $("authPassword"), submit = $("authSubmit");
  if (reason === "not_configured") {
    $("authSub").textContent = "서버에 접속 비밀번호가 설정되지 않았습니다.";
    const local = ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
    setAlertHtml($("authError"), local
      ? "프로젝트 폴더의 <b>.env</b> 에 <b>APP_ACCESS_PASSWORD</b> 를 넣고 서버를 재시작하세요."
      : "배포 환경의 환경변수에 <b>APP_ACCESS_PASSWORD</b> 를 설정하세요.");
    pw.disabled = submit.disabled = true;
    return;
  }
  pw.disabled = submit.disabled = false;
  pw.value = "";
  if (reason === "expired") setAlert($("authError"), "세션이 만료되었습니다. 다시 로그인하세요.");
  pw.focus();
}

function togglePasswordVisibility() {
  const pw = $("authPassword");
  const btn = $("togglePwBtn");
  if (!pw) return;
  if (pw.type === "password") {
    pw.type = "text";
    if (btn) btn.textContent = "🙈";
  } else {
    pw.type = "password";
    if (btn) btn.textContent = "👁️";
  }
}
window.togglePasswordVisibility = togglePasswordVisibility;

async function handleLogin(e) {
  if (e && e.preventDefault) e.preventDefault();
  const pw = $("authPassword"), submit = $("authSubmit");
  const password = (pw?.value || "").trim();   // 붙여넣기 공백 제거
  if (!password) return setAlert($("authError"), "비밀번호를 입력하세요.");
  setAlert($("authError"), null);
  if (submit) { submit.disabled = true; submit.textContent = "확인 중…"; }
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST", headers: { "Content-Type": "application/json", ...CSRF_HEADER },
      body: JSON.stringify({ password }),
    });
    const body = await res.json().catch(() => null);
    if (!res.ok) return setAlert($("authError"), body?.detail || `로그인 실패 (HTTP ${res.status})`);
    if (pw) pw.value = "";
    $("authGate").classList.add("hidden");
    $("app").classList.remove("hidden");
    try {
      await boot();
    } catch (bootErr) {
      console.error("화면 초기화 중 오류:", bootErr);
    }
  } catch (err) {
    console.error("로그인 통신 오류:", err);
    setAlert($("authError"), err?.message || "로그인 요청이 실패했습니다.");
  } finally {
    if (submit) { submit.disabled = false; submit.textContent = "잠금 해제"; }
  }
}
window.handleLogin = handleLogin;

// ───────── 파라미터 폼 ─────────

const PARAM_FIELDS = [
  { k: "rsiPeriod", label: "RSI 기간", step: 1, min: 2 },
  { k: "rsiBuy", label: "RSI 매수선", step: 1, min: 1 },
  { k: "rsiSell", label: "RSI 매도선", step: 1, min: 2 },
  { k: "slowMa", label: "추세 MA 봉수", step: 1, min: 3 },
  { k: "takeProfitPct", label: "익절 %", step: 0.5, min: 0.1 },
  { k: "stopLossPct", label: "손절 %", step: 0.5, min: 0.1 },
  { k: "trailingStopPct", label: "트레일링 % (0=끔)", step: 0.5, min: 0 },
];
const DEFAULTS = { rsiPeriod: 14, rsiBuy: 35, rsiSell: 75, slowMa: 30,
                   takeProfitPct: 3.8, stopLossPct: 1.8, trailingStopPct: 1.2 };

function renderParams(hostId, prefix) {
  $(hostId).innerHTML = PARAM_FIELDS.map(f => `
    <div>
      <label class="label" for="${prefix}${f.k}">${f.label}</label>
      <input class="input" type="number" id="${prefix}${f.k}"
             value="${DEFAULTS[f.k]}" step="${f.step}" min="${f.min}">
    </div>`).join("");
}
function renderEntryRules(hostId, prefix) {
  const host = $(hostId);
  if (!host) return;
  host.innerHTML = `
    <div class="rules-head">
      <span class="label" style="margin:0">진입 조건</span>
      <select class="input input-sm" id="${prefix}entryMode">
        <option value="any">하나라도 충족 시 진입</option>
        <option value="all">전부 충족 시 진입</option>
      </select>
    </div>
    <div class="rule-grid">
      ${ENTRY_RULES.map(r => `
        <label class="rule" title="${r.desc}">
          <input type="checkbox" id="${prefix}rule_${r.key}" ${r.key === "rsiCrossUp" ? "checked" : ""}>
          <span>${r.label}</span>
        </label>`).join("")}
    </div>
    <div class="muted small" id="${prefix}ruleNote"></div>`;

  const update = () => {
    const on = ENTRY_RULES.filter(r => $(`${prefix}rule_${r.key}`).checked);
    const note = $(`${prefix}ruleNote`);
    if (!on.length) {
      note.innerHTML = `<span class="down">조건을 하나 이상 선택하세요. 선택이 없으면 RSI 상향돌파가 적용됩니다.</span>`;
    } else {
      note.textContent = on.map(r => `${r.label}: ${r.desc}`).join(" · ");
    }
  };
  ENTRY_RULES.forEach(r => $(`${prefix}rule_${r.key}`).onchange = update);
  update();
}

function readParams(prefix) {
  const p = {};
  PARAM_FIELDS.forEach(f => {
    const el = $(prefix + f.k);
    if (el) {
      const v = parseFloat(el.value);
      if (!isNaN(v)) p[f.k] = v;
    }
  });
  const rules = ENTRY_RULES.filter(r => $(`${prefix}rule_${r.key}`)?.checked).map(r => r.key);
  if (rules.length) p.entryRules = rules;
  const mode = $(`${prefix}entryMode`);
  if (mode) p.entryMode = mode.value;

  if (prefix === "bp_") {
    const stratType = $("botStrategyType") ? $("botStrategyType").value : "raoer_v4";
    if (stratType === "raoer_v4" || stratType === "raoer_v1") {
      // 엔진 메뉴가 곧 버전이다. 같은 것을 두 군데서 고르면 어긋나므로
      // 하위 '버전' 선택 칸은 없앴다.
      p.strategyType = "raoer_infinite";
      p.raoerVersion = stratType === "raoer_v4" ? "v4" : "v1";
      p.splitCount = parseInt($("bp_splitCount")?.value || "40", 10);
      p.targetProfitPct = parseFloat($("bp_targetProfitPct")?.value || "10.0");
      p.quarterCutPct = parseFloat($("bp_quarterCutPct")?.value || "25.0");
      p.raoerTrendMode = $("bp_raoerTrendMode")?.value || "off";
      p.useMacroGear = $("bp_useMacroGear") ? $("bp_useMacroGear").checked : true;
      p.locMode = $("bp_locMode")?.value || "half_half";
      p.compoundProfit = !!$("compoundProfit")?.checked;
    } else {
      p.strategyType = "quant_ai";
    }
  }
  return p;
}

// ───────── 시세 ─────────

let lastPriceAt = 0;

// 마지막 갱신 시각을 계속 갱신해 '멈춘 건지 살아있는 건지' 를 화면에서 알 수 있게 한다.
// 예전에는 세션이 끊기거나 탭이 백그라운드로 밀려도 이전 값이 그대로 남아
// 시세가 살아 있는 것처럼 보였다.
function renderFreshness() {
  const el = $("freshness");
  if (!el) return;
  if (!lastPriceAt) { el.textContent = "갱신 대기"; el.className = "fresh stale"; return; }
  const age = Math.round((Date.now() - lastPriceAt) / 1000);
  const t = new Date(lastPriceAt).toLocaleTimeString("ko-KR");
  const stale = age > 60;
  el.textContent = stale ? `${t} · ${age}초 전 (갱신 지연)` : `${t} · ${age}초 전`;
  el.className = stale ? "fresh stale" : "fresh";
}

async function loadPrices() {
  try {
    const { prices } = await api("/api/prices");
    $("tickerBar").innerHTML = prices.map(p => p.error
      ? `<div class="tick"><div class="tick-name">${escapeHtml(p.name)}</div>
           <div class="tick-price down" style="font-size:.8rem">조회 실패</div>
           <div class="tick-chg muted" title="${escapeHtml(p.error)}">${escapeHtml(p.error.slice(0, 26))}</div></div>`
      : `<div class="tick"><div class="tick-name">${escapeHtml(p.name)} (${escapeHtml(p.coin)})</div>
           <div class="tick-price">${p.price != null ? '$' + Number(p.price).toFixed(2) : '-'}</div>
           <div class="tick-chg ${cls(p.changePercent)}">${pct(p.changePercent)}</div></div>`
    ).join("");
    lastPriceAt = Date.now();
  } catch (e) {
    console.error("시세 조회 실패:", e);
  } finally {
    renderFreshness();
  }
}

// ───────── 봇 ─────────

let currentMarket = "stock"; // 항상 미국 ETF (나무증권)
let STOCKS = [];
let lastNamuhAccount = null;

// 원전 LOC 는 거래일 단위(40분할 = 40거래일)라 캔들 간격을 쓰지 않는다.
// 칸이 그대로 보이면 그 값이 매수 주기라고 오해한다.
function renderLocModeHint() {
  const el = $("locModeHint");
  const mode = $("bp_locMode")?.value;
  const native = mode === "half_half" || mode === "excel";
  if (el) {
    el.textContent = mode === "excel"
      ? "무매법.xlsx 그대로: 1회분할금 = 운용자본 ÷ 분할수(고정). 하루 한 번 0.5회분 현재가×1.15 LOC + 0.5회분 평단 LOC (사다리는 내지 않음), 평단×(1+목표%) 에 전량 매도. 매크로 기어 · AI 는 쓰지 않습니다."
      : native
      ? "하루 한 번, 미국장이 열려 있는 동안 LOC 를 걸어두고 그날 종가로 체결됩니다. 40분할 = 40거래일 — 캔들 간격은 쓰이지 않습니다."
      : (mode === "half_half_now"
          ? "캔들이 갱신될 때마다 평단을 상한으로 건 지정가로 즉시 매수합니다."
          : "캔들이 갱신될 때마다 전액 한 건을 시장가로 매수합니다.");
  }
  const intervalField = $("botIntervalField");
  if (intervalField) {
    intervalField.classList.toggle("hidden", native);
  }
}

function renderCapitalHint() {
  const el = $("capitalHint");
  if (!el) return;
  const a = lastNamuhAccount;

  if (!a) { el.textContent = "잔고 확인 중…"; el.className = "muted small"; return; }
  if (!a.connected) {
    el.textContent = "나무증권 미연동 — 계정 탭에서 API 키를 등록하세요.";
    el.className = "muted small"; return;
  }
  if (!a.balanceOk) {
    el.textContent = `잔고 조회 실패: ${a.error || "인증 확인 필요"}`;
    el.className = "small"; el.style.color = "var(--bad)"; return;
  }

  el.className = "muted small"; el.style.color = "";
  const avail = Number(a.usdAvailable || 0);
  const total = Number(a.usdTotal || 0);
  const fmt = (v) => v.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const mockTag = a.mock ? " · 🧪 모의계좌" : "";
  const bp = a.buyingPower || {};
  if (bp.krwCounted && Number(bp.krw || 0) > 0) {
    el.innerHTML = `투자가능 <b style="color:var(--accent)">$${fmt(Number(bp.total || 0))}</b>`
      + ` · 달러 $${fmt(Number(bp.usd || 0))} + 원화 ${won(bp.krw)}원`
      + ` <span class="muted">(환율 ${Number(bp.fxRate || 0).toLocaleString()}원)</span>`
      + mockTag;
  } else {
    el.innerHTML = `투자가능 달러 <b style="color:var(--accent)">$${fmt(avail)}</b>`
      + (total && Math.abs(total - avail) >= 0.01 ? ` · 총 외화자산 $${fmt(total)}` : "")
      + mockTag;
  }
  const cc = a.capitalCheck;
  if (cc && cc.committed > 0) {
    el.innerHTML += `<br>돌고 있는 봇 몫 $${fmt(cc.committed)} 제외 · 새 봇에 쓸 수 있는 돈 `
      + `<b style="color:${cc.free > 0 ? "var(--accent)" : "var(--bad)"}">$${fmt(Math.max(0, cc.free))}</b>`;
  }
}

function setMarket(market = "stock") {
  currentMarket = "stock";

  const gearField = $("macroGearField");
  if (gearField) gearField.classList.remove("hidden");
  const locField = $("bp_locMode")?.closest("div");
  if (locField) locField.classList.remove("hidden");
  renderLocModeHint();

  if ($("lblBotCoin")) $("lblBotCoin").textContent = "종목 (미국 ETF)";
  if ($("lblBotCapital")) $("lblBotCapital").textContent = "운용 자본 ($ USD)";
  if ($("botCapital")) {
    $("botCapital").value = "1000";
    $("botCapital").min = "10";
    $("botCapital").step = "10";
  }
  if ($("optBotLive")) {
    $("optBotLive").textContent = "실전 (나무증권 실주문)";
  }

  const list = STOCKS.length ? STOCKS : COINS;
  if ($("botCoin")) {
    $("botCoin").innerHTML = list.length
      ? list.map(c => `<option value="${escapeHtml(c.code)}">${escapeHtml(c.name)} (${escapeHtml(c.code)})</option>`).join("")
      : `<option value="">종목 목록을 받지 못했습니다</option>`;
    $("botCoin").disabled = !list.length;
  }
  renderCapitalHint();
}

async function deployBot() {
  const btn = $("deployBtn");
  setAlert($("deployError"), null);
  const mode = "LIVE";
  const isStock = currentMarket === "stock";

  // 만들기 **전에** 무엇이 만들어지는지 그대로 보여준다.
  const params = readParams("bp_");
  const modeLabel = "실전 — 나무증권 실주문 (미국 달러)";
  const curr = isStock ? "$" : "원";
  const summary = ["이 설정으로 봇을 만듭니다.", ""];
  summary.push(`종목      : ${$("botCoin").value}`);
  summary.push(`매매 모드 : ${modeLabel}`);
  summary.push(`운용 자본 : ${curr === "$" ? "$" : ""}${Number($("botCapital").value || 0).toLocaleString()}${curr === "원" ? "원" : ""}`);
  if (params.strategyType === "raoer_infinite") {
    const locLabel = { half_half: "라오어 원전 반반 LOC (하루 한 번 · 종가 체결)",
                       excel: "무매법 엑셀 방식 (1.15 LOC + 평단 LOC · 하루 한 번)",
                       half_half_now: "반반 지정가 즉시 체결 (봉마다)",
                       single: "단일 묶음 시장가" }[params.locMode] || params.locMode;
    if (isStock) summary.push(`체결 방식 : ${locLabel}`);
    if (!(isStock && ["half_half", "excel"].includes(params.locMode)))
      summary.push(`캔들 간격 : ${$("botInterval").value}`);
    summary.push(`분할·익절 : ${params.splitCount}분할 · +${params.targetProfitPct}%`);
    if (isStock && params.locMode === "excel") {
      summary.push(`1회분할금 : $${(Number($("botCapital").value || 0) / params.splitCount).toFixed(2)} (고정) · 기어 · AI 안 씀`);
    } else {
      if (isStock) summary.push(`매크로 기어: ${params.useMacroGear ? "켬 (목표·배수를 국면이 덮어씀)" : "끔"}`);
      if (params.compoundProfit) summary.push(params.raoerVersion === "v1"
        ? "복리 : 켬 (익절 뒤 운용자본을 그때 현금으로)" : "복리 : V4 는 원래 잔금비례라 영향 없음");
      }
  }
  summary.push("");
  summary.push("⚠️ 실제 주문이 나가며 손실이 발생할 수 있습니다. 계속하시겠습니까?");
  if (!confirm(summary.join("\n"))) return;
  btn.disabled = true; btn.textContent = "가동 중…";
  try {
    await api("/api/bot/deploy", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        coin: $("botCoin").value,
        broker: "namuh",
        // 캔들을 안 쓰는 전략이라 화면에서 칸을 숨겼다. 서버는 유효한 값을
        // 요구하므로 고정값을 보낸다 (캔들 갱신 주기로만 쓰인다).
        interval: $("botInterval").value, mode,
        capitalKrw: parseFloat($("botCapital").value), params,
      }),
    });
    await loadBots();
    showDeploy(false);
    // 봇 탭으로 이동
    const botTab = document.querySelector('.tab[data-panel="panel-bots"]');
    if (botTab) botTab.click();
  } catch (e) {
    setAlert($("deployError"), e.message);
  } finally {
    btn.disabled = false; btn.textContent = "봇 가동";
  }
}

// 배정자본 중 실제로 시장에 들어간 비율. 이 값이 클수록 '배정 대비' 와
// '평단 대비' 수익률이 가까워진다 — 두 숫자가 다른 이유가 이것이다.
function investedPct(b) {
  const init = Number(b.initialKrw || 0);
  const inv = Number(b.investedKrw || 0);
  if (!init || !inv) return "0%";
  return `${Math.round(inv / init * 100)}%`;
}

// 로그를 펼쳐둔 봇. 목록이 주기적으로 다시 그려져도 펼침 상태를 잃지 않는다.
const expandedLogs = new Set();

function botCard(b) {
  const live = b.mode === "LIVE";
  const isNamuh = b.broker === "namuh";
  const isUsd = b.currency === "USD";
  const fmtCurr = (v) => isUsd
    ? `$${Number(v||0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})}`
    : won(v);
  const fmtPnl = (v) => `${Number(v||0) >= 0 ? '+' : ''}${fmtCurr(v)}${isUsd ? '' : '원'}`;
  const fmtUnits = (u) => isUsd ? `${Math.round(u||0)}주` : Number(u||0).toFixed(4);

  // 정체성 줄. 예전에는 거래소·모드·전략·회차·기어·이월을 전부 색 배지로
  // 달아 제목보다 배지가 눈에 먼저 들어왔다. 위험과 직결되는 '실전' 만
  // 색을 쓰고 나머지는 회색 글씨로 내린다.
  const meta = [
    isNamuh ? "나무증권" : "빗썸",
    b.interval,
    b.strategyType === "raoer_infinite"
      ? `무한매수 ${(b.raoerVersion || b.params?.raoerVersion || "v4").toUpperCase()}`
      : "",
  ].filter(Boolean).join(" · ");

  const state = !b.isRunning
    ? `<span class="tag tag-stop">정지됨</span>`
    : (live ? `<span class="tag tag-live">실전</span>` : `<span class="tag tag-paper">모의</span>`);

  // 부가 정보(기어·이월금)는 판단 줄 끝에 회색으로 붙인다. 카드 머리에서
  // 빼야 종목명이 먼저 읽힌다.
  const extras = [];
  if (b.macroRegime && (b.params?.useMacroGear ?? true)) {
    const mg = b.macroRegime;
    const short = mg.gear === "3_BULL" ? "3단 고속" : (mg.gear === "1_BEAR" ? "1단 방어" : "2단 순환");
    extras.push(`기어 ${short} ${mg.sizingMultiplier}x`);
  }
  if (isUsd && Number(b.budgetCarryover || 0) > 0)
    extras.push(`이월 $${Number(b.budgetCarryover).toFixed(2)}`);

  const turnPct = Math.round((Number(b.turn || 0) / Number(b.splitCount || 40)) * 100);
  const cell = (k, v, sub, title) =>
    `<div class="s"${title ? ` title="${escapeHtml(title)}"` : ""}>
       <div class="s-k">${k}</div><div class="s-v">${v}</div>
       ${sub ? `<div class="s-s">${sub}</div>` : ""}</div>`;

  const open = expandedLogs.has(b.botId);
  const logs = (b.recentLogs || []).map(l =>
    `<div class="logline"><span class="t">${l.time}</span><span class="lv-${l.level}">${escapeHtml(l.message)}</span></div>`).join("");

  return `<div class="bot">
    <div class="bot-head">
      <div class="bot-id">
        <span class="bot-title">${escapeHtml(b.coinName)} <span class="muted">(${escapeHtml(b.coin)})</span></span>
        ${state}
        <span class="bot-meta">${escapeHtml(meta)}</span>
        ${b.buyPaused ? `<span class="tag tag-paper" title="새 매수를 내지 않습니다 · 익절 매도와 쿼터 대응은 계속">⏸ 매수 멈춤</span>` : ""}
        ${b.stopAfterCycle ? `<span class="tag tag-paper" title="매수 · 익절은 평소대로 · 전량 매도로 사이클이 끝나면 새 사이클을 시작하지 않습니다">🏁 사이클 끝나면 멈춤</span>` : ""}
      </div>
      <div class="inline">
        ${b.strategyType === "raoer_infinite" && b.isRunning ? `<button class="btn btn-ghost btn-sm" data-pause="${b.botId}" data-paused="${b.buyPaused ? 1 : 0}">${b.buyPaused ? "▶ 매수 재개" : "⏸ 매수 멈춤"}</button>` : ""}
        ${b.strategyType === "raoer_infinite" && b.isRunning && !b.buyPaused ? `<button class="btn btn-ghost btn-sm" data-cycle-stop="${b.botId}" data-on="${b.stopAfterCycle ? 1 : 0}">${b.stopAfterCycle ? "🏁 멈춤 예약 취소" : "🏁 사이클 끝나면 멈춤"}</button>` : ""}
        ${b.strategyType === "raoer_infinite" ? `<button class="btn btn-ghost btn-sm" data-settings="${b.botId}">설정</button>` : ""}
        ${b.isRunning ? `<button class="btn btn-ghost btn-sm" data-stop="${b.botId}">정지</button>` : ""}
        <button class="btn btn-ghost btn-sm" data-del="${b.botId}">삭제</button>
      </div>
    </div>
    <div class="bot-stats">
      ${cell("평가자산", fmtCurr(b.equityKrw), isUsd ? `약 ${won(b.equityKrwConverted)}원` : "",
             `배정자본 ${fmtCurr(b.initialKrw)} · 시장에 들어간 원금 ${fmtCurr(b.investedKrw)}`)}
      ${cell(`수익률 <span class="s-note">배정 대비</span>`,
             `<span class="${cls(b.totalReturnPct)}">${pct(b.totalReturnPct)}</span>`,
             `${investedPct(b)} 투입`,
             "배정자본 대비. 분할매수 초반에는 '평단 대비' 보다 작게 나온다.")}
      ${cell(`평가손익 <span class="s-note">평단 대비</span>`,
             b.units > 0
               ? `<span class="${cls(b.unrealizedPnlKrw)}">${fmtPnl(b.unrealizedPnlKrw)} <span class="s-pct">${pct(b.unrealizedPnlPct)}</span></span>`
               : "-",
             b.units > 0 && isUsd ? `약 ${won(b.unrealizedPnlKrwConverted)}원` : "",
             "산 물량만 놓고 본 손익. 익절·손절 판정이 쓰는 값이 이쪽이다.")}
      ${cell("보유 · 평단", b.units > 0 ? fmtUnits(b.units) : "-",
             b.units > 0 ? fmtCurr(b.entryPrice) : "")}
      ${cell("현재가", fmtCurr(b.currentPrice),
             b.priceAgeSec != null
               ? `<span class="${b.priceAgeSec > (b.pricePollSec||10)*3 ? 'down' : ''}">${Math.round(b.priceAgeSec)}초 전</span>`
               : "")}
      ${cell("회차", `${b.turn||0}<span class="s-of"> / ${b.splitCount||40}</span>`,
             `<span class="s-bar"><i style="width:${Math.min(100, turnPct)}%"></i></span>${outlookLine(b.outlook)}`,
             outlookTitle(b.outlook))}
      ${cell("거래 · 승률", `${b.totalTrades||0}회`,
             b.totalTrades ? `${b.winRatePct}%` : "")}
    </div>
    <div class="bot-decision" title="${escapeHtml(b.lastDecision || "-")}">
      ${escapeHtml(b.lastDecision || "-")}${extras.length ? `<span class="bot-extra">${escapeHtml(extras.join(" · "))}</span>` : ""}
    </div>
    ${ledgerGapLine(b)}${previewLine(b)}
    <div class="log-toggle" data-logs="${b.botId}">${open ? "▾" : "▸"} 로그 ${(b.recentLogs || []).length}줄</div>
    <div class="logs${open ? "" : " collapsed"}" data-loglist="${b.botId}">${logs}</div>
  </div>`;
}

// 계좌 수량 < 봇 장부 — 봇이 산 주식을 앱에서 판 듯 (매도는 계좌에 있는 만큼만 건다)
function ledgerGapLine(b) {
  const g = b.ledgerGap;
  if (!g) return "";
  return `<div class="bot-decision down" style="white-space:normal">⚠️ 계좌 ${escapeHtml(b.coin)} ${g.account}주 &lt; 봇 장부 ${Number(g.ledger)}주
    (${escapeHtml(g.at || "")}) — 봇이 산 주식을 앱에서 판 것으로 보입니다. 익절 매도는 계좌에 있는 ${g.account}주만 겁니다.
    <button class="btn btn-ghost btn-sm" data-reconcile="${b.botId}" style="margin-left:.4rem">장부를 계좌에 맞추기</button></div>`;
}

// 오늘 밤 낼 주문 미리 보기 (접수 전이면 지금 시세 기준 예정)
function previewLine(b) {
  const o = b.orderPreview;
  if (!o) return "";
  const parts = [];
  if (o.sell) parts.push(`매도 ${usd(o.sell.limit)} × ${Number(o.sell.units)}주${o.sell.live ? " (걸림)" : ""}`);
  if (o.buys && o.buys.length)
    parts.push("매수 " + o.buys.map(x => `${escapeHtml(String(x.leg))} ${usd(x.limit)} × ${x.units}주`).join(" + "));
  if (o.note) parts.push(escapeHtml(o.note));
  if (!parts.length) return "";
  const head = o.placed ? "오늘 접수된 주문" : `다음 장 예정 <span class="muted">(현재가 ${usd(o.basis)} 기준 · 실제는 개장 시세로)</span>`;
  return `<div class="bot-decision small" style="white-space:normal">📋 ${head}: ${parts.join(" · ")}</div>`;
}

// 40회 소진 미리 보기 — 남은 회차 · 지금 속도로 소진까지 · 평단 대비 손실 표시
const mmdd = (iso) => iso ? `${Number(iso.slice(5, 7))}/${Number(iso.slice(8, 10))}` : "-";
function outlookLine(o) {
  if (!o) return "";
  const flag = o.level === "danger" ? `<span class="down"> · 🔴 -20% 이하</span>`
    : (o.level === "warn" ? `<span style="color:var(--warn)"> · 🟠 -15% 이하</span>` : "");
  if (o.exhausted) return `<div class="small" style="color:var(--warn);white-space:normal;line-height:1.35">소진 · 쿼터 대응 중${flag}</div>`;
  if (!o.fastestDate) return flag ? `<div class="small" style="white-space:normal;line-height:1.35">${flag}</div>` : "";
  const pace = o.paceDate ? ` · 지금 속도면 ${mmdd(o.paceDate)}` : "";
  return `<div class="small muted" style="white-space:normal;line-height:1.35">남은 ${o.remaining}회 · 빠르면 ${mmdd(o.fastestDate)}${pace}${flag}</div>`;
}
function outlookTitle(o) {
  if (!o || o.exhausted || !o.fastestDate) return "";
  return `40회 소진(쿼터 대응) 예상 — 빠르면: 남은 장마다 매수가 체결될 때 ${o.fastestDate}`
    + (o.paceDate ? ` · 지금 속도면: 이번 사이클 ${o.cycleDays}거래일 중 ${Math.round((o.pace || 0) * 100)}% 체결 → ${o.paceDays}거래일 뒤 ${o.paceDate}` : " · 사이클이 짧아 속도는 아직 계산하지 않음");
}

function bindBotList(list, byId) {
  if (!list) return;
  list.querySelectorAll("[data-logs]").forEach(el =>
    el.onclick = () => {
      const id = el.dataset.logs;
      const box = list.querySelector(`[data-loglist="${id}"]`);
      if (!box) return;
      const nowOpen = box.classList.toggle("collapsed") === false;
      if (nowOpen) expandedLogs.add(id); else expandedLogs.delete(id);
      el.textContent = `${nowOpen ? "▾" : "▸"} 로그 ${box.children.length}줄`;
    });
  list.querySelectorAll("[data-reconcile]").forEach(el =>
    el.onclick = () => reconcileBot(byId[el.dataset.reconcile] || {}));
  list.querySelectorAll("[data-pause]").forEach(el =>
    el.onclick = () => togglePause(byId[el.dataset.pause] || {}, el.dataset.paused !== "1"));
  list.querySelectorAll("[data-cycle-stop]").forEach(el =>
    el.onclick = () => toggleCycleStop(byId[el.dataset.cycleStop] || {}, el.dataset.on !== "1"));
  list.querySelectorAll("[data-settings]").forEach(el =>
    el.onclick = () => openSettings(byId[el.dataset.settings] || {}));
  list.querySelectorAll("[data-stop]").forEach(el =>
    el.onclick = () => actOnBot("/api/bot/stop", el.dataset.stop,
      liquidationNotice(byId[el.dataset.stop] || {}, "정지"),
      byId[el.dataset.stop] || {}));
  list.querySelectorAll("[data-del]").forEach(el =>
    el.onclick = () => actOnBot("/api/bot/delete", el.dataset.del,
      liquidationNotice(byId[el.dataset.del] || {}, "정지·삭제"),
      byId[el.dataset.del] || {}));
}

let restoreNoticeShown = false;

async function loadBots() {
  try {
    const { bots, maxActive, restoreSummary, workerError } = await api("/api/bot/list");
    $("botCount").textContent = `(${bots.filter(b => b.isRunning).length}/${maxActive} 가동)`;
    // 나무증권 워커에 닿지 못하면 그 봇들이 목록에서 빠진다. '없다' 로 보이면
    // 안 되므로 목록 위에 사실을 띄운다. 워커가 돌아오면 저절로 사라진다.
    setAlertHtml($("workerNotice"), workerError
      ? `<b>⚠️ 나무증권 봇을 불러오지 못했습니다.</b> ${escapeHtml(workerError)}` : "", "danger");

    // 재시작 후 대조에 걸려 보류된 봇이 있으면 알림 표시, 없으면 숨김
    const el = $("globalNotice");
    if (restoreSummary?.fatal) {
      // 상태 파일을 못 읽어 봇을 하나도 못 띄운 경우. 닫기 버튼을 두지 않는다 —
      // 빗썸에 포지션이 남아 있으면 지금 아무도 감시하지 않는 상태다.
      el.classList.remove("hidden");
      el.className = "alert alert-danger";
      el.innerHTML = `
        <b>⛔ 봇 상태를 복원하지 못했습니다.</b><br>
        ${(restoreSummary.notes || []).map(n => escapeHtml(n)).join("<br>")}`;
    } else if (restoreSummary?.held > 0 && !restoreNoticeShown) {
      el.classList.remove("hidden");
      el.className = "alert alert-danger";
      el.innerHTML = `
        <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:0.75rem;">
          <div>
            <b>재시작 후 ${restoreSummary.held}개 봇이 보류되었습니다.</b> 
            내부 기록과 나무증권 실제 보유량이 맞지 않거나 대조에 실패했습니다. 
            나무증권에서 실제 보유량을 확인하고 정리하세요.<br>
            ${(restoreSummary.notes || []).map(n => `· ${escapeHtml(n)}`).join("<br>")}
          </div>
          <button id="dismissNoticeBtn" class="btn btn-ghost btn-sm" style="white-space:nowrap; padding:0.2rem 0.6rem; font-size:0.75rem; border-color:var(--down); color:var(--down);">닫기 ✕</button>
        </div>`;
      const btn = $("dismissNoticeBtn");
      if (btn) {
        btn.onclick = async () => {
          restoreNoticeShown = true;
          el.classList.add("hidden");
          el.innerHTML = "";
          try {
            await api("/api/bot/dismiss_restore_notice", { method: "POST" });
          } catch (e) { /* ignore */ }
        };
      }
    } else if (!restoreSummary || restoreSummary.held === 0) {
      if (el && el.classList.contains("alert-danger")) {
        el.classList.add("hidden");
        el.innerHTML = "";
      }
    }
    lastBots = bots;
    renderHomeSummary();
    $("botList").innerHTML = bots.length
      ? bots.map(botCard).join("")
      : `<div class="empty">가동 중인 무한매수 봇이 없습니다. <a href="#" id="emptyDeployLink">＋ 새 봇 가동</a></div>`;
    if ($("emptyDeployLink")) $("emptyDeployLink").onclick = (e) => { e.preventDefault(); showDeploy(true); };
    bindBotList($("botList"), Object.fromEntries(bots.map(b => [b.botId, b])));
  } catch (e) { console.error("봇 목록 실패:", e); }
}

// 정지·삭제는 되돌릴 수 없다. 무엇이 얼마나 팔리는지 숫자로 보여준다.
// "청산합니다" 만으로는 그냥 넘기기 쉽다.
function liquidationNotice(b, action) {
  const isNamuh = b.broker === "namuh";
  const isUsd = b.currency === "USD" || isNamuh;
  const brokerTitle = "나무증권 (미국주식)";
  const name = `${b.coin} 봇 (${brokerTitle} · ${b.mode === "LIVE" ? "실전" : "모의투자"})`;
  const held = Number(b.units || 0) > 0;

  if (!held) {
    return `${name}\n\n보유 포지션이 없습니다. 주문은 나가지 않습니다.\n\n${action}하시겠습니까?`;
  }
  const value = Number(b.currentPrice || 0) * Number(b.units || 0);
  const pnl = Number(b.unrealizedPnlKrw || 0);
  const pnlPct = Number(b.unrealizedPnlPct || 0);
  const fmtCurr = (v) => isUsd ? `$${Number(v||0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})}` : `${won(v)}원`;
  const fmtUnits = (u) => isUsd ? Number(u||0).toFixed(4) : Number(u||0).toFixed(8);
  const lines = [
    name,
    "",
    `보유 수량 : ${fmtUnits(b.units)} ${b.coin}`,
    `평단가    : ${fmtCurr(b.entryPrice)}`,
    `현재가    : ${fmtCurr(b.currentPrice)}`,
    `평가 금액 : ${fmtCurr(value)}`,
    `평가 손익 : ${pnl >= 0 ? "+" : ""}${fmtCurr(pnl)} (${pnlPct >= 0 ? "+" : ""}${Number(pnlPct).toFixed(2)}%)`,
    "",
  ];
  if (b.mode === "LIVE") {
    lines.push(`⚠️ 위 물량 전부를 ${brokerTitle}에 시장가 매도 주문으로 냅니다.`);
    lines.push("   되돌릴 수 없고, 평가 손익이 그대로 확정됩니다.");
    if (b.strategyType === "raoer_infinite" && Number(b.turn || 0) > 1) {
      lines.push("");
      lines.push(`   무한매수 ${b.turn}/${b.splitCount}회차 진행 중입니다.`);
      lines.push("   지금 청산하면 평단을 낮추던 과정이 중단됩니다.");
    }
  } else {
    lines.push("모의투자 봇이라 실제 주문은 나가지 않습니다.");
  }
  lines.push("");
  lines.push(`${action}하시겠습니까?`);
  return lines.join("\n");
}

// 실전 봇이 물량을 들고 있으면 [확인] 한 번으로는 못 넘어가게 한다.
//
// 확인창이 아무리 자세해도 버튼 하나면 반사적으로 눌린다. 실제로 TQQQ 를
// 지우려다 28회차까지 쌓은 XRP 봇이 청산된 적이 있다 (2026-09-21, +4.01%
// 이익 실현이라 손해는 없었지만 누적 평단이 초기화됐다). 종목코드를 직접
// 쓰게 하면, 지우려던 것과 다른 종목이 떠 있을 때 손이 멈춘다.
function requireTypedConfirm(b, action) {
  const sym = String(b.coin || "").toUpperCase();
  const typed = prompt(
    `⚠️ ${sym} 실전 봇을 ${action}합니다.\n\n` +
    `보유 ${Number(b.units || 0)} ${sym} 전부가 시장가로 팔립니다. 되돌릴 수 없습니다.\n\n` +
    `지우려는 종목이 ${sym} 이 맞으면, 아래에 ${sym} 를 그대로 입력하세요.`, "");
  if (typed === null) return false;                 // 취소
  if (String(typed).trim().toUpperCase() !== sym) {
    alert(`입력한 값이 ${sym} 와 달라 중단했습니다. 아무것도 팔지 않았습니다.`);
    return false;
  }
  return true;
}

async function reconcileBot(b) {
  const g = b.ledgerGap || {};
  const gone = Number(g.ledger || b.units || 0) - Number(g.account || 0);
  if (!confirm(`${b.coin} 봇 장부를 계좌 수량에 맞출까요?\n\n· 계좌에 없는 약 ${gone}주를 앱에서 직접 판 것으로 적습니다.\n`
    + `· 체결가를 알 수 없어 지금 시세(${usd(b.currentPrice)})로 적습니다 — 실현손익은 추정치입니다.\n`
    + `· 판 돈은 봇 현금으로 돌아오고, 회차는 그대로입니다.\n· 걸린 주문이 있으면 장 마감 정산 뒤에만 됩니다.`)) return;
  try {
    const r = await api("/api/bot/reconcile", { method: "POST", headers: { "Content-Type": "application/json" },
                                                body: JSON.stringify({ botId: b.botId }) });
    alert(r.changed ? `맞췄습니다: 장부 ${r.ledger}주 → ${r.held}주 (@${usd(r.price)} 추정)` : `계좌(${r.held}주)가 장부 이상이라 고칠 것이 없습니다.`);
    await loadBots();
  } catch (e) { alert(e.message); }
}

// 점검 카드 — 아침 점검 보고와 같은 내용. 문제가 있으면 빨갛게, 펼치면 전체
async function loadHealth(fresh) {
  const card = $("healthCard");
  if (!card) return;
  if (fresh) $("healthHead").textContent = "🩺 점검 중…";
  try {
    const r = await api(`/api/health/check${fresh ? "?fresh=true" : ""}`);
    card.classList.toggle("bad", !r.ok);
    $("healthHead").innerHTML = r.ok
      ? `🩺 점검 <b class="up">✅ 이상 없음</b> <span class="muted small">${escapeHtml(r.at)}</span>`
      : `🩺 점검 <b class="down">🚨 확인 필요</b> ${escapeHtml(r.alerts.join(" · "))} <span class="muted small">${escapeHtml(r.at)}</span>`;
    $("healthBody").textContent = r.lines.join("\n");
    if (!r.ok) card.open = true;
  } catch (e) {
    card.classList.add("bad");
    $("healthHead").textContent = `🩺 점검을 불러오지 못했습니다: ${e.message}`;
  }
}

async function togglePause(b, pause) {
  const msg = pause
    ? `${b.coin} 매수를 멈출까요?\n\n· 새 회차(첫 매수 포함)를 내지 않습니다 — 회차는 그대로 멈춰 있습니다.\n· 익절 매도와 40회 소진 쿼터 대응은 계속합니다.\n· 오늘 걸린 매수 LOC 는 취소할 수 있으면 취소합니다.`
    : `${b.coin} 매수를 다시 시작할까요? 다음 장부터 ${Number(b.turn || 0) + 1}회차를 냅니다.`;
  if (!confirm(msg)) return;
  try {
    await api("/api/bot/pause_buy", { method: "POST", headers: { "Content-Type": "application/json" },
                                      body: JSON.stringify({ botId: b.botId, paused: pause }) });
    await loadBots();
  } catch (e) { alert(e.message); }
}

async function toggleCycleStop(b, on) {
  const holding = Number(b.units || 0) > 0;
  const msg = on
    ? (holding
        ? `${b.coin} — 이번 사이클이 끝나면 멈출까요?\n\n· 지금 사이클(${b.turn || 0}회차)은 매수 · 익절 모두 평소대로 갑니다.\n· 전량 매도로 사이클이 끝나는 순간 '매수 멈춤' 으로 바뀌어 새 1회차를 내지 않습니다.\n· 그 뒤 '매수 재개' 로 다시 돌리거나 봇을 정지하면 됩니다.`
        : `${b.coin} — 지금 들고 있는 주식이 없어 사이클이 이미 끝난 상태입니다.\n바로 '매수 멈춤' 으로 바꿔 새 사이클을 시작하지 않을까요? (오늘 걸린 첫 매수 LOC 는 취소할 수 있으면 취소합니다)`)
    : `${b.coin} — '사이클 끝나면 멈춤' 예약을 취소할까요? 사이클이 끝나면 평소처럼 새 사이클을 시작합니다.`;
  if (!confirm(msg)) return;
  try {
    await api("/api/bot/stop_after_cycle", { method: "POST", headers: { "Content-Type": "application/json" },
                                             body: JSON.stringify({ botId: b.botId, on }) });
    await loadBots();
  } catch (e) { alert(e.message); }
}

// 돌고 있는 봇의 버전 · 기어 · 익절 목표 · 복리 바꾸기 (장부는 그대로)
let settingsBot = null;
function openSettings(b) {
  const dlg = $("settingsDlg");
  if (!dlg || !b.botId) return;
  settingsBot = b;
  const p = b.params || {};
  const excel = p.locMode === "excel";
  $("sdCoin").textContent = `${b.coin || ""}`;
  $("sdVersion").value = p.raoerVersion || b.raoerVersion || "v4";
  $("sdVersion").disabled = excel;
  $("sdTp").value = p.targetProfitPct ?? 10;
  $("sdGear").checked = !!p.useMacroGear;
  $("sdGear").disabled = excel;
  $("sdGearNote").textContent = excel ? "엑셀 방식은 목표 · 1회분할금이 고정이라 기어를 쓰지 않습니다"
    : "켜면 국면이 목표 · 매수 배수를 덮어씁니다";
  $("sdCompound").checked = !!p.compoundProfit;
  const seed = Number(b.seedKrw || b.initialKrw || 0), init = Number(b.initialKrw || 0);
  $("sdSeed").innerHTML = seed && Math.abs(seed - init) > 0.005
    ? `운용자본 <b>${usd(seed)}</b> <span class="muted">(처음 ${usd(init)} · 복리로 바뀜)</span>`
    : `운용자본 <b>${usd(init)}</b> <span class="muted">· 1회분 ${usd(init / Number(b.splitCount || p.splitCount || 40))}</span>`;
  setAlert($("sdMsg"), "", "");
  $("sdSave").disabled = false;
  $("sdCompare").disabled = excel;
  $("sdCmpBox").innerHTML = excel ? `<span class="muted small">과거 비교는 반반 LOC 방식만 지원합니다.</span>` : "";
  dlg.showModal();
}

// 과거 비교 표 — cols: [[제목, 요약], …]. 두 번째 열부터 첫 열보다 나으면 초록 · 나쁘면 빨강
function simTable(r, cols) {
  const rows = [["평균 수익률 %", "avgReturnPct", 1], ["중간값 %", "medianReturnPct", 1],
    ["최악 수익률 %", "worstReturnPct", 1], ["수익 난 구간 %", "winRatePct", 1],
    ["평균 최대낙폭 %", "avgMaxDrawdownPct", -1], ["최악 최대낙폭 %", "worstMaxDrawdownPct", -1],
    ["1년 평균 익절 횟수", "avgCycles", 0], ["쿼터 매도 겪은 구간 %", "quarterRunsPct", -1]];
  const a = cols[0][1];
  const cell = (v, f, better, i) => {
    if (i === 0 || better === 0) return `<td class="mono">${v[f]}</td>`;
    const d = v[f] - a[f];
    const cls = Math.abs(d) < 0.005 ? "" : ((better > 0 ? d > 0 : d < 0) ? "up" : "down");
    return `<td class="mono ${cls}">${v[f]}</td>`;
  };
  return `<div class="tbl-wrap" style="margin-top:.4rem"><table class="small" style="width:100%">
    <thead><tr><th></th>${cols.map(c => `<th>${escapeHtml(c[0])}</th>`).join("")}</tr></thead><tbody>
    ${rows.map(([k, f, better]) => `<tr><td>${k}</td>${cols.map((c, i) => cell(c[1], f, better, i)).join("")}</tr>`).join("")}
    </tbody></table></div>
    <p class="muted small" style="margin:.35rem 0 0">${escapeHtml(r.coin)} ${escapeHtml(r.from)} ~ ${escapeHtml(r.to)} · 시작일을 ${r.stepDays}거래일씩 옮긴
    1년 구간 ${a.runs}개 · 운용자본 ${usd(r.capital)} · 슬리피지·세금 없음. 과거 성적은 앞으로를 보장하지 않습니다.</p>`;
}

// 새 봇 폼 — 만들기 전에 이 종목 · 설정의 과거 성적. 같은 설정의 V1 / V4 를 나란히 보여 준다
async function deploySim() {
  const box = $("deploySimBox");
  const p = readParams("bp_");
  const coin = $("botCoin")?.value;
  const capital = Number($("botCapital")?.value || 0);
  if (p.strategyType !== "raoer_infinite") { box.innerHTML = `<span class="muted small">무한매수 엔진만 볼 수 있습니다.</span>`; return; }
  if (p.locMode !== "half_half") { box.innerHTML = `<span class="muted small">과거 성적은 반반 LOC 방식만 지원합니다 (엑셀 방식은 아직 없음).</span>`; return; }
  if (!coin || !(capital >= 10)) { box.innerHTML = `<span class="down small">종목과 운용자본($10 이상)을 먼저 정하세요.</span>`; return; }
  const other = p.raoerVersion === "v1" ? "v4" : "v1";
  box.innerHTML = `<span class="muted small">${escapeHtml(coin)} 과거 5년 시세로 돌리는 중…</span>`;
  $("deploySimBtn").disabled = true;
  try {
    const r = await api("/api/backtest/compare", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ coin, capital, years: 5, base: p, alt: { ...p, raoerVersion: other } }) });
    box.innerHTML = simTable(r, [[`이 설정 (${p.raoerVersion.toUpperCase()})`, r.results.base],
                                 [`${other.toUpperCase()} 로 하면`, r.results.alt]]);
  } catch (e) {
    box.innerHTML = `<span class="down small">${escapeHtml(e.message)}</span>`;
  } finally {
    $("deploySimBtn").disabled = false;
  }
}

async function compareSettings() {
  const b = settingsBot;
  if (!b) return;
  const p = b.params || {};
  const alt = { ...p, raoerVersion: $("sdVersion").value, targetProfitPct: parseFloat($("sdTp").value),
                useMacroGear: $("sdGear").checked, compoundProfit: $("sdCompound").checked };
  const box = $("sdCmpBox");
  box.innerHTML = `<span class="muted small">과거 5년 시세로 돌리는 중…</span>`;
  $("sdCompare").disabled = true;
  try {
    const r = await api("/api/backtest/compare", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ coin: b.coin, capital: Number(b.seedKrw || b.initialKrw || 0), years: 5, base: p, alt }) });
    box.innerHTML = simTable(r, [["지금 설정", r.results.base], ["바꿀 설정", r.results.alt]]);
  } catch (e) {
    box.innerHTML = `<span class="down small">${escapeHtml(e.message)}</span>`;
  } finally {
    $("sdCompare").disabled = false;
  }
}

async function saveSettings() {
  const b = settingsBot;
  if (!b) return;
  const p = b.params || {};
  const body = { botId: b.botId };
  const v = $("sdVersion").value, tp = parseFloat($("sdTp").value), gear = $("sdGear").checked, cp = $("sdCompound").checked;
  if (v !== (p.raoerVersion || "v4")) body.raoerVersion = v;
  if (!isNaN(tp) && tp !== Number(p.targetProfitPct)) body.targetProfitPct = tp;
  if (gear !== !!p.useMacroGear) body.useMacroGear = gear;
  if (cp !== !!p.compoundProfit) body.compoundProfit = cp;
  if (Object.keys(body).length === 1) { setAlert($("sdMsg"), "바뀐 것이 없습니다.", "warn"); return; }
  const live = b.mode === "LIVE";
  if (live && !confirm(`실전 봇 ${b.coin} 의 설정을 바꿉니다. 계속할까요?`)) return;
  $("sdSave").disabled = true;
  try {
    const r = await api("/api/bot/settings", { method: "POST", headers: { "Content-Type": "application/json" },
                                               body: JSON.stringify(body) });
    setAlert($("sdMsg"), r.desc ? `바꿨습니다 — ${r.desc}` : "바뀐 것이 없습니다.", "ok");
    await loadBots();
    setTimeout(() => $("settingsDlg")?.close(), 1200);
  } catch (e) {
    setAlert($("sdMsg"), e.message, "danger");
    $("sdSave").disabled = false;
  }
}

async function actOnBot(url, botId, message, bot) {
  const b = bot || {};
  const guarded = b.mode === "LIVE" && Number(b.units || 0) > 0;
  if (!confirm(message)) return;
  if (guarded && !requireTypedConfirm(b, url.endsWith("delete") ? "삭제" : "정지")) return;
  try {
    await api(url, { method: "POST", headers: { "Content-Type": "application/json" },
                     body: JSON.stringify({ botId }) });
    await loadBots();
  } catch (e) { alert(e.message); }
}

// ───────── 무매법 표 (무매법.xlsx) ─────────

const usd = (n, d = 2) => (n == null || isNaN(n)) ? "-"
  : `${n < 0 ? "-" : ""}$${Math.abs(Number(n)).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d })}`;
const qty = (n) => (n == null || isNaN(n)) ? "-" : Number(n).toLocaleString("en-US", { maximumFractionDigits: 4 });
const mumaOpen = new Set();   // 새로고침해도 펼친 종목은 펼친 채로 둔다

function mumaVerifyCell(r) {
  const v = r.verify;
  if (!v) return `<td class="muted">-</td>`;
  if (!v.qtyOk) return `<td class="down" title="계좌 ${qty(v.accountQty)}주 · 봇 장부 ${qty(r.units)}주">❌ 계좌 ${qty(v.accountQty)}주</td>`;
  if (!v.avgDiff) return `<td class="up">✅ 일치</td>`;
  return `<td class="up" title="계좌 평단 ${usd(v.accountAvg, 4)}">✅ 평단차 ${v.avgDiff > 0 ? "+" : ""}${v.avgDiff.toFixed(4)}</td>`;
}

function renderMumaStatus(data) {
  const rows = data.rows.map(r => `<tr>
    <td>${r.no}</td><td><b>${escapeHtml(r.ticker)}</b></td>
    <td class="muted" style="font-family:inherit; max-width:170px; overflow:hidden; text-overflow:ellipsis" title="${escapeHtml(r.name || "")}">${escapeHtml(r.name || "")}</td>
    <td>${usd(r.seed)}</td><td>${usd(r.unitBudget)}</td>
    <td>${r.turn}/${r.splitCount}</td>
    <td>${usd(r.invested)}</td><td>${usd(r.value)}</td><td>${qty(r.units)}</td>
    <td>${usd(r.price)}</td><td>${r.units > 0 ? usd(r.avg, 4) : "-"}</td>
    <td class="${cls(r.pnlPct)}">${r.units > 0 ? pct(r.pnlPct) : "-"}</td>
    <td class="${cls(r.pnl)}">${r.units > 0 ? usd(r.pnl) : "-"}</td>
    <td class="flag">${r.splitFlag ? "Y" : ""}</td><td class="flag">${escapeHtml(r.quarterFlag)}</td>
    ${mumaVerifyCell(r)}</tr>`).join("");
  const s = data.summary;
  $("mumaStatus").innerHTML = data.rows.length ? `<div class="tbl-wrap"><table>
    <thead><tr><th>순번</th><th>종목티커</th><th>종목이름</th><th>총SEED</th><th>1회분할금</th><th>횟수</th>
      <th>총투자금</th><th>현평가액</th><th>총개수</th><th>현재가</th><th>평단가</th><th>손익률</th><th>손익금</th>
      <th title="손익률 -20% 이하">스플릿법</th><th title="30회 이상">분할매도</th><th title="증권사 잔고와 개수·평단 대조">잔고검증</th></tr></thead>
    <tbody>${rows}<tr class="muma-sum"><td colspan="3">SUM</td><td>${usd(s.seed)}</td><td>${usd(s.unitBudget)}</td><td></td>
      <td>${usd(s.invested)}</td><td>${usd(s.value)}</td><td>${qty(s.units)}</td><td></td><td></td>
      <td class="${cls(s.pnlPct)}">${pct(s.pnlPct)}</td><td class="${cls(s.pnl)}">${usd(s.pnl)}</td><td colspan="3"></td></tr></tbody>
    </table></div>` : `<div class="empty">나무증권(미국주식) 봇이 없습니다. 자동매매 봇 탭에서 가동하면 여기에 표가 생깁니다.</div>`;
}

function renderMumaBot(r) {
  const p = r.plan;
  const orders = [
    ...(p.sell ? [{ side: "매도", ...p.sell }] : []),
    ...p.buys.map(b => ({ side: "매수", ...b })),
  ].map(o => `<tr${o.units === 0 ? ' class="muted" style="opacity:.55"' : ""}><td class="${o.side === "매도" ? "down" : "up"}">${o.side}</td><td style="font-family:inherit">${escapeHtml(o.leg)}</td>
    <td>${escapeHtml(o.type)}</td><td>${usd(o.price)}</td><td>${qty(o.units)}</td><td>${usd(o.amount)}</td></tr>`).join("");
  const ladder = p.ladder.map(l => `<tr><td>+${l.level}주</td><td>×${l.mult.toFixed(2)}</td><td>${usd(l.price)}</td><td>${l.units}</td></tr>`).join("");
  const recs = r.records.map(t => `<tr>
    <td>${escapeHtml((t.time || "").slice(0, 10))}</td><td>${usd(t.price)}</td>
    <td class="${t.units < 0 ? "down" : ""}">${qty(t.units)}</td><td>${usd(t.amount)}</td><td>${usd(t.cumAmount)}</td>
    <td>${t.count}</td><td>${qty(t.shares)}</td><td>${usd(t.avg, 4)}</td><td class="${cls(t.pnlPct)}">${pct(t.pnlPct)}</td></tr>`).join("");
  const open = mumaOpen.has(r.botId) ? " open" : "";
  return `<details class="muma-bot" data-bot="${escapeHtml(r.botId)}"${open}>
    <summary><b>${escapeHtml(r.ticker)}</b>
      <span class="muted small">1회분할금 ${usd(p.unitBudget)} · 0.5회 ${usd(p.halfBudget)}</span>
      <span class="muted small">${r.turn}/${r.splitCount}회 · ${qty(r.units)}주 · 평단 ${r.units > 0 ? usd(r.avg, 4) : "-"}</span>
      ${r.isRunning ? "" : `<span class="badge">정지</span>`}</summary>
    <div class="muma-body">
      <div class="muma-grid">
        <div><div class="muted small">당일 주문</div>
          ${orders ? `<div class="tbl-wrap" style="margin-top:.4rem"><table>
            <thead><tr><th>구분</th><th>주문</th><th>종류</th><th>가격</th><th>개수</th><th>금액</th></tr></thead>
            <tbody>${orders}</tbody></table></div>`
            : `<div class="empty">${r.price > 0 ? `1회분할금 ${usd(p.unitBudget)} 으로는 현재가 ${usd(r.price)} 짜리 1주도 살 수 없습니다.` : "현재가를 아직 받지 못했습니다."}</div>`}
          ${p.zeroLegs ? `<div class="muma-note" style="color:var(--warn)">⚠ ${p.zeroLegs.allZero ? "두 LOC 다리가 모두 0주라 이 표대로면 오늘은 사지 않습니다" : `${escapeHtml(p.zeroLegs.legs.join(" · "))} 가 0주입니다`}.
            0.5회분할금 ${usd(p.halfBudget)} 이 주가의 절반보다 작아 반올림하면 0 이 됩니다.
            1주씩 사려면 1회분할금 ${usd(p.zeroLegs.minUnitBudget)} 이상 (SEED ${usd(p.zeroLegs.minSeed, 0)} 이상 · ${r.splitCount}분할) 이 필요합니다.</div>` : ""}
          ${p.hasPosition ? "" : `<div class="muma-note">보유가 없어 엑셀 주문표는 비어 있습니다. 첫날은 1회분할금으로 삽니다.</div>`}</div>
        <div><div class="muted small">추가 매수 사다리 (각 단 1주 LOC)</div>
          ${ladder ? `<div class="tbl-wrap" style="margin-top:.4rem"><table>
            <thead><tr><th>단</th><th>현가대비</th><th>가격</th><th>개수</th></tr></thead>
            <tbody>${ladder}</tbody></table></div>` : `<div class="empty">${p.hasPosition ? "현재가의 0.30배까지 더 살 단이 없습니다." : "보유가 생기면 계산합니다."}</div>`}
          <div class="muma-note">종가가 k단 아래로 마감하면 1~k단이 모두 체결돼 그날 1회분할금을 거의 다 씁니다.</div></div>
      </div>
      <div class="muted small" style="margin-top:.8rem">매수 기록 (이번 사이클)</div>
      ${recs ? `<div class="tbl-wrap" style="margin-top:.4rem"><table>
        <thead><tr><th>날짜</th><th>체결가</th><th>수량</th><th>총가격</th><th>누적가격</th><th>횟수</th><th>총 주수</th><th>평단</th><th>손익률</th></tr></thead>
        <tbody>${recs}</tbody></table></div>` : `<div class="empty">이번 사이클의 체결이 아직 없습니다.</div>`}
    </div></details>`;
}

function renderMumaRealized(rz, elId = "perfRealized") {
  if (!$(elId)) return;
  if (!rz || !rz.rows.length) return $(elId).innerHTML = `<div class="empty">아직 실현된 매도가 없습니다.</div>`;
  const head = rz.months.map(m => `<th>${escapeHtml(m.replace("-", "."))}</th>`).join("");
  const body = rz.rows.map(r => `<tr><td><b>${escapeHtml(r.ticker)}</b></td>${rz.months.map(m => {
    const v = r.byMonth[m];
    return `<td class="${cls(v)}">${v == null ? "" : usd(v)}</td>`;
  }).join("")}<td class="${cls(r.total)}"><b>${usd(r.total)}</b></td></tr>`).join("");
  $(elId).innerHTML = `<div class="tbl-wrap"><table><thead><tr><th>TICKER</th>${head}<th>합계</th></tr></thead>
    <tbody>${body}</tbody></table></div>`;
}

function renderMumaCycles(list, elId = "perfCycles") {
  if (!$(elId)) return;
  if (!list || !list.length) return $(elId).innerHTML = `<div class="empty">아직 끝난 사이클이 없습니다.</div>`;
  const body = list.map(c => {
    const period = `${escapeHtml(c.start || "?")} → ${c.open ? "<b>진행 중</b>" : escapeHtml(c.end)}`;
    const pnl = c.open ? `${usd(c.pnl)}${c.unrealized != null ? ` <span class="muted small">(평가 ${usd(c.unrealized)})</span>` : ""}` : usd(c.pnl);
    const ret = c.open || c.returnPct == null ? "-" : `${c.returnPct.toFixed(2)}%`;
    return `<tr data-cycle="${escapeHtml(`${c.botId}|${c.start}`)}" title="눌러서 차트로 보기"><td><b>${escapeHtml(c.ticker || "?")}</b></td><td>${period}</td><td>${c.days ?? "-"}일</td>
      <td>${c.buys}${c.quarters ? ` <span class="muted small">· 쿼터 ${c.quarters}</span>` : ""}</td>
      <td>${usd(c.maxInvested)}${c.inherited ? ` <span class="muted small" title="체결 일지에 없는 물량을 이어받은 사이클 — 매도 원가로 보정">*</span>` : ""}</td>
      <td class="${cls(c.pnl)}">${pnl}</td><td class="${c.open ? "" : cls(c.pnl)}">${ret}</td></tr>`;
  }).join("");
  const done = list.filter(c => !c.open);
  const sum = done.reduce((a, c) => a + c.pnl, 0);
  const avgDays = done.length ? Math.round(done.reduce((a, c) => a + (c.days || 0), 0) / done.length) : 0;
  $(elId).innerHTML = `<div class="tbl-wrap"><table>
    <thead><tr><th>종목</th><th>기간</th><th>걸린 날</th><th>매수 횟수</th><th>최대 투입금</th><th>실현손익</th><th>수익률</th></tr></thead>
    <tbody>${body}${done.length ? `<tr class="muma-sum"><td colspan="2">끝난 사이클 ${done.length}개</td><td>평균 ${avgDays}일</td><td></td><td></td>
      <td class="${cls(sum)}"><b>${usd(sum)}</b></td><td></td></tr>` : ""}</tbody></table></div>`;
}

async function loadPerfTables() {
  try {
    const data = await api("/api/muma/table");
    renderMumaRealized(data.realized);
    renderMumaCycles(data.cycles);
    fillCycleSelect(data.cycles || []);
    $("perfCycles")?.querySelectorAll("tr[data-cycle]").forEach(tr => tr.onclick = () => {
      $("chartCycle").value = tr.dataset.cycle;
      loadCycleChart(true);
      $("cycleChart").scrollIntoView({ behavior: "smooth", block: "center" });
    });
  } catch (e) {
    if ($("perfCycles")) $("perfCycles").innerHTML = `<div class="alert alert-error">사이클 성과를 불러오지 못했습니다: ${escapeHtml(e.message)}</div>`;
  }
}

// ───────── 사이클 차트 ─────────
// 한 축(달러 가격)에 종가 · 평단 · 익절선을 겹치고, 체결은 ▲ 매수 · ▼ 매도 모양으로 찍는다.
// 색은 검증한 팔레트 (어두운 바탕 #141821 기준 · 색약 구분 통과) — 모양 · 범례 · 표가 함께 있어 색만으로 읽지 않는다.
const CC = { price: "#3b82f6", avg: "#d97706", tp: "#8b5cf6", buy: "#22c55e", sell: "#ef4444" };
let chartKey = null, chartData = null, chartAt = 0;

function fillCycleSelect(list) {
  const sel = $("chartCycle");
  if (!sel) return;
  if (!list.length) { sel.innerHTML = ""; $("cycleChart").innerHTML = `<div class="empty">아직 사이클이 없습니다.</div>`; return; }
  const prev = sel.value;
  sel.innerHTML = list.map(c => {
    const v = `${c.botId}|${c.start}`;
    const lab = `${c.ticker} · ${c.start.slice(5)} → ${c.open ? "진행 중" : c.end.slice(5)}`
      + (c.open ? "" : ` · ${c.pnl >= 0 ? "+" : "-"}$${Math.abs(c.pnl).toFixed(2)}`);
    return `<option value="${escapeHtml(v)}">${escapeHtml(lab)}</option>`;
  }).join("");
  const keep = [...sel.options].some(o => o.value === prev);
  if (keep) sel.value = prev;
  else {
    const open = list.find(c => c.open) || list[list.length - 1];
    sel.value = `${open.botId}|${open.start}`;
  }
  sel.onchange = () => loadCycleChart(true);
  // 같은 사이클이면 다시 받지 않는다 (진행 중이면 5분마다 새로)
  const stale = chartKey !== sel.value || (chartData?.open && Date.now() - chartAt > 300000);
  if (stale) loadCycleChart(false);
}

async function loadCycleChart(force) {
  const sel = $("chartCycle"), box = $("cycleChart");
  if (!sel || !sel.value) return;
  const [botId, start] = sel.value.split("|");
  if (force || chartKey !== sel.value) box.style.opacity = chartData ? ".5" : "1";   // 다시 받는 동안 이전 그림을 흐리게
  try {
    const d = await api(`/api/muma/cycle_chart?botId=${encodeURIComponent(botId)}&start=${encodeURIComponent(start)}`);
    chartKey = sel.value; chartData = d; chartAt = Date.now();
    renderCycleChart(d);
  } catch (e) {
    box.innerHTML = `<div class="alert alert-error">차트를 불러오지 못했습니다: ${escapeHtml(e.message)}</div>`;
  } finally { box.style.opacity = "1"; }
}

function renderCycleChart(d) {
  const box = $("cycleChart");
  const prices = d.prices || [], ev = d.events || [];
  const buys = ev.filter(e => e.side === "buy"), sells = ev.filter(e => e.side === "sell");
  const lastAvg = d.avg?.length ? d.avg[d.avg.length - 1].avg : null;
  const realized = sells.reduce((a, e) => a + (e.pnl || 0), 0);
  $("chartSummary").textContent = `${d.ticker} · ${d.start} → ${d.open ? "진행 중" : d.end} · 매수 ${buys.length}회`
    + (sells.length ? ` · 매도 ${sells.length}회` : "")
    + (lastAvg ? ` · ${d.open ? "지금" : "마지막"} 평단 $${lastAvg.toFixed(2)}` : "")
    + (d.open ? "" : ` · 실현 ${realized >= 0 ? "+" : "-"}$${Math.abs(realized).toFixed(2)}`);

  // 날짜 축: 일봉 날짜 + 체결 날짜(시세가 없을 때도 체결은 보이게)
  const dates = [...new Set([...prices.map(p => p.date), ...ev.map(e => e.date)])].sort();
  if (!dates.length) { box.innerHTML = `<div class="empty">그릴 데이터가 없습니다.</div>`; return; }
  const close = Object.fromEntries(prices.map(p => [p.date, p.close]));
  const avgAt = (dt) => {                       // 그날 장 마감 뒤 평단 (사이클 밖이면 없음)
    if (dt < d.start || (d.end && dt > d.end)) return null;
    let v = null;
    for (const a of d.avg) { if (a.date <= dt) v = a.avg; else break; }
    return v;
  };
  const tpOf = (a) => (a != null && d.tpPct) ? a * (1 + d.tpPct / 100) : null;
  const series = dates.map(dt => ({ dt, c: close[dt] ?? null, a: avgAt(dt), t: tpOf(avgAt(dt)),
                                    ev: ev.filter(e => e.date === dt) }));
  const vals = series.flatMap(r => [r.c, r.a, r.t]).concat(ev.map(e => e.price)).filter(v => v != null && v > 0);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const pad = (hi - lo) * 0.08 || hi * 0.05;
  lo -= pad; hi += pad;

  const W = Math.max(320, box.clientWidth - 24), H = 300, M = { l: 52, r: 64, t: 10, b: 26 };
  const iw = W - M.l - M.r, ih = H - M.t - M.b;
  const x = (i) => M.l + (dates.length === 1 ? iw / 2 : (i / (dates.length - 1)) * iw);
  const y = (v) => M.t + (1 - (v - lo) / (hi - lo)) * ih;
  const path = (key, step) => {
    let dstr = "", pen = false, prevY = null;
    series.forEach((r, i) => {
      const v = r[key];
      if (v == null) { pen = false; return; }
      const X = x(i).toFixed(1), Y = y(v).toFixed(1);
      if (!pen) dstr += `M${X},${Y}`;
      else dstr += step ? `H${X}V${Y}` : `L${X},${Y}`;
      pen = true; prevY = Y;
    });
    return dstr;
  };
  // 눈금 4개 · 날짜 5개 (흐리게)
  const ticks = [0, 1, 2, 3].map(k => lo + (hi - lo) * (k + 0.5) / 4);
  const xIdx = [...new Set([0, 0.25, 0.5, 0.75, 1].map(f => Math.round(f * (dates.length - 1))))];
  const tri = (cx, cy, up) => (cx = +cx, cy = +cy, up)
    ? `M${cx},${cy - 6}L${cx + 6},${cy + 5}L${cx - 6},${cy + 5}Z` : `M${cx},${cy + 6}L${cx + 6},${cy - 5}L${cx - 6},${cy - 5}Z`;
  const marks = ev.map(e => {
    const i = dates.indexOf(e.date);
    return `<path d="${tri(x(i).toFixed(1), y(e.price).toFixed(1), e.side === "buy")}" fill="${e.side === "buy" ? CC.buy : CC.sell}"
      stroke="#141821" stroke-width="2" paint-order="stroke"/>`;
  }).join("");
  // 오른쪽 끝 직접 표시 — 마지막 평단 · 익절선만 (점마다 숫자를 달지 않는다)
  const lastRow = [...series].reverse().find(r => r.a != null);
  const endLabels = lastRow ? [["평단", lastRow.a, CC.avg], ["익절선", lastRow.t, CC.tp]].filter(r => r[1] != null)
    .map(([k, v, c]) => `<g><line x1="${W - M.r + 4}" x2="${W - M.r + 12}" y1="${y(v)}" y2="${y(v)}" stroke="${c}" stroke-width="2"/>
      <text x="${W - M.r + 15}" y="${y(v) + 4}" fill="var(--text)" font-size="11">$${v.toFixed(2)}</text></g>`).join("") : "";

  const legend = `<div class="cc-legend">
    <span><i class="cc-key" style="border-color:${CC.price}"></i>종가</span>
    <span><i class="cc-key" style="border-color:${CC.avg}"></i>평단</span>
    ${d.tpPct ? `<span><i class="cc-key dash" style="border-color:${CC.tp}"></i>익절선 (평단 +${d.tpPct}%${d.open ? "" : " · 지금 목표 기준"})</span>` : ""}
    <span><svg width="12" height="12" viewBox="-6 -6 12 12"><path d="${tri(0, 0, true)}" fill="${CC.buy}"/></svg>매수 체결</span>
    <span><svg width="12" height="12" viewBox="-6 -6 12 12"><path d="${tri(0, 0, false)}" fill="${CC.sell}"/></svg>매도 체결</span>
    ${d.priceError ? `<span class="down">${escapeHtml(d.priceError)}</span>` : ""}</div>`;

  box.innerHTML = legend + `<svg class="cc-plot" viewBox="0 0 ${W} ${H}" role="img" aria-label="${escapeHtml(d.ticker)} 사이클 차트">
    ${ticks.map(v => `<line x1="${M.l}" x2="${W - M.r}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)" stroke-width="1"/>
      <text x="${M.l - 6}" y="${y(v) + 4}" text-anchor="end" fill="var(--muted)" font-size="11">$${v.toFixed(v >= 100 ? 0 : 2)}</text>`).join("")}
    ${xIdx.map(i => `<text x="${x(i)}" y="${H - 6}" text-anchor="middle" fill="var(--muted)" font-size="11">${dates[i].slice(5).replace("-", "/")}</text>`).join("")}
    <path d="${path("t", true)}" fill="none" stroke="${CC.tp}" stroke-width="1.5" stroke-dasharray="5 4"/>
    <path d="${path("a", true)}" fill="none" stroke="${CC.avg}" stroke-width="2"/>
    <path d="${path("c", false)}" fill="none" stroke="${CC.price}" stroke-width="2" stroke-linejoin="round"/>
    ${marks}${endLabels}
    <line id="ccHair" x1="0" x2="0" y1="${M.t}" y2="${M.t + ih}" stroke="var(--muted)" stroke-width="1" visibility="hidden"/>
    <rect id="ccHit" x="${M.l}" y="${M.t}" width="${iw}" height="${ih}" fill="transparent" tabindex="0"/>
  </svg>
  <div class="cc-tip" id="ccTip" hidden></div>
  <details class="cc-table"><summary>체결 표로 보기 (${ev.length}건)</summary><div class="tbl-wrap"><table>
    <thead><tr><th>날짜</th><th>구분</th><th>수량</th><th>체결가</th><th>체결 뒤 평단</th><th>손익</th></tr></thead><tbody>
    ${ev.map(e => `<tr><td>${escapeHtml(e.date)}</td><td>${e.side === "buy" ? "▲ 매수" : "▼ " + escapeHtml(e.action === "SELL" ? "전량 매도" : e.action === "SELL_QUARTER" ? "쿼터 매도" : "일부 매도")}</td>
      <td>${e.units}</td><td>${usd(e.price)}</td><td>${e.avgAfter != null ? usd(e.avgAfter) : "-"}</td>
      <td class="${e.side === "sell" ? cls(e.pnl) : ""}">${e.side === "sell" ? usd(e.pnl) : ""}</td></tr>`).join("")}
    </tbody></table></div></details>`;

  // 십자선 · 툴팁 — 가장 가까운 날짜에 붙는다. 그날의 모든 값을 한 번에 보여 준다
  const svg = box.querySelector("svg.cc-plot"), hit = $("ccHit"), hair = $("ccHair"), tip = $("ccTip");
  const show = (i) => {
    const r = series[i];
    hair.setAttribute("x1", x(i)); hair.setAttribute("x2", x(i)); hair.setAttribute("visibility", "visible");
    tip.replaceChildren();
    const head = document.createElement("div"); head.className = "k"; head.textContent = r.dt; tip.appendChild(head);
    const line = (color, label, v, dash) => {
      if (v == null) return;
      const row = document.createElement("div"); row.className = "row";
      const key = document.createElement("i"); key.className = "cc-key" + (dash ? " dash" : ""); key.style.borderColor = color;
      const val = document.createElement("span"); val.className = "v"; val.textContent = `$${v.toFixed(2)}`;
      const lab = document.createElement("span"); lab.className = "k"; lab.textContent = label;
      row.append(key, val, lab); tip.appendChild(row);
    };
    line(CC.price, "종가", r.c); line(CC.avg, "평단", r.a); line(CC.tp, "익절선", r.t, true);
    r.ev.forEach(e => {
      const row = document.createElement("div");
      row.textContent = `${e.side === "buy" ? "▲ 매수" : "▼ 매도"} ${e.units}주 @ $${e.price.toFixed(2)}`
        + (e.side === "sell" ? ` (${e.pnl >= 0 ? "+" : "-"}$${Math.abs(e.pnl).toFixed(2)})` : "");
      row.style.color = e.side === "buy" ? "var(--up)" : "var(--down)";
      tip.appendChild(row);
    });
    tip.hidden = false;
    const scale = svg.getBoundingClientRect().width / W;
    const off = svg.getBoundingClientRect().left - box.getBoundingClientRect().left;
    const px = off + x(i) * scale, boxW = box.clientWidth;
    // 십자선 오른쪽에 두고, 넘치면 왼쪽으로 넘긴다
    tip.style.left = `${px + 12 + tip.offsetWidth > boxW - 8 ? px - 12 - tip.offsetWidth : px + 12}px`;
    tip.style.top = `${svg.getBoundingClientRect().top - box.getBoundingClientRect().top + 8}px`;
  };
  const nearest = (clientX) => {
    const rect = svg.getBoundingClientRect();
    const sx = (clientX - rect.left) * (W / rect.width);
    return Math.max(0, Math.min(dates.length - 1, Math.round((sx - M.l) / (iw || 1) * (dates.length - 1))));
  };
  let kb = dates.length - 1;
  hit.addEventListener("pointermove", (e) => { kb = nearest(e.clientX); show(kb); });
  hit.addEventListener("pointerleave", () => { tip.hidden = true; hair.setAttribute("visibility", "hidden"); });
  hit.addEventListener("focus", () => show(kb));
  hit.addEventListener("blur", () => { tip.hidden = true; hair.setAttribute("visibility", "hidden"); });
  hit.addEventListener("keydown", (e) => {
    if (e.key === "ArrowLeft") { kb = Math.max(0, kb - 1); show(kb); e.preventDefault(); }
    if (e.key === "ArrowRight") { kb = Math.min(dates.length - 1, kb + 1); show(kb); e.preventDefault(); }
  });
}

let ccResize = null;
window.addEventListener("resize", () => {
  clearTimeout(ccResize);
  ccResize = setTimeout(() => { if (chartData && $("cycleChart")?.offsetParent) renderCycleChart(chartData); }, 200);
});

async function loadMuma() {
  try {
    const data = await api("/api/muma/table");
    renderMumaStatus(data);
    $("mumaBots").innerHTML = data.rows.map(renderMumaBot).join("") || `<div class="empty">-</div>`;
    $("mumaBots").querySelectorAll("details.muma-bot").forEach(d => d.addEventListener("toggle", () => {
      d.open ? mumaOpen.add(d.dataset.bot) : mumaOpen.delete(d.dataset.bot);
    }));
    renderMumaRealized(data.realized);
    renderMumaCycles(data.cycles);
    const warn = data.accountError ? `증권사 잔고를 받지 못해 잔고검증을 비웠습니다: ${data.accountError}`
      : (data.rows.some(r => r.verify && !r.verify.qtyOk)
        ? "봇 장부와 계좌 수량이 다른 종목이 있습니다. 계좌에 봇 몫이 아닌 물량이 섞여 있으면 그럴 수 있습니다." : "");
    setAlert($("mumaAlert"), warn, "warn");
  } catch (e) {
    $("mumaStatus").innerHTML = `<div class="alert alert-error">무매법 표를 불러오지 못했습니다: ${escapeHtml(e.message)}</div>`;
  }
}

// ───────── 국내 PEAD · 기준선 스윙 (모의) ─────────

const PEAD_KIND = {
  BUY: "슬롯 매수",
  STOP_LOSS: "시가이탈 손절",
  TRAIL_MA20: "20일선 추세익절",
  TIME_EXIT: "만기 청산",
  MANUAL: "수동 청산",
};
let peadPollFast = null;

async function loadPead() {
  try {
    renderPead(await api("/api/namuh/pead"));
  } catch (e) {
    setAlert($("peadAlert"), `국내 PEAD 상태를 불러오지 못했습니다: ${e.message}`, "error");
  }
}

function renderPead(s) {
  if (!$("panel-pead")) return;
  if ($("peadEnabled")) $("peadEnabled").checked = !!s.enabled;

  const sm = s.scanMeta || {};
  const scanBtn = $("peadScanBtn");
  if (scanBtn) {
    scanBtn.disabled = !!sm.scanning;
    scanBtn.textContent = sm.scanning
      ? `⏳ 스캔 중 (${sm.done || 0}/${sm.total || "?"})`
      : "🔍 지금 전종목 스캔";
  }
  if (sm.scanning) {
    if (!peadPollFast) peadPollFast = setInterval(() => {
      if (!$("panel-pead").classList.contains("hidden")) loadPead();
    }, 1500);
  } else if (peadPollFast) {
    clearInterval(peadPollFast);
    peadPollFast = null;
  }

  setAlert(
    $("peadAlert"),
    !s.running ? "PEAD 엔진이 돌고 있지 않습니다 (APP_PEAD 확인)" : (s.lastError ? s.lastError : ""),
    s.running ? "warn" : "error"
  );

  // 설정 입력칸 동기화 (사용자가 입력 중일 때는 덮어쓰지 않는다)
  const p = s.params || {};
  const activeId = document.activeElement?.id || "";
  const syncVal = (id, val) => {
    const el = $(id);
    if (el && activeId !== id && val != null) el.value = val;
  };
  syncVal("peadApprovalMode", p.approvalMode || "SEMI");
  syncVal("peadIndexSma", String(p.indexSmaPeriod || 60));
  syncVal("peadCandidateMult", String(p.candidateMultiplier || 2));
  syncVal("peadSeedKrw", Math.round(p.seedKrw || 10000000));
  syncVal("peadMaxSlots", p.maxSlots || 5);
  syncVal("peadMinOpYoy", p.minOpYoyPct ?? 25);
  syncVal("peadMinVolRatio", p.minVolRatio ?? 3.0);
  syncVal("peadMinDayGain", p.minDayGainPct ?? 4.0);
  syncVal("peadExitMa", p.exitMaPeriod ?? 20);
  if ($("peadRequireSmart") && activeId !== "peadRequireSmart") {
    $("peadRequireSmart").checked = p.requireSmartMoney !== false;
  }

  // Zone 1: 시장 기준 이평선(기본 60일 수급선) 신호등 + 포트폴리오 요약
  const reg = s.regime || {};
  const baseMa = p.indexSmaPeriod || reg.smaPeriod || 60;
  const fmtIdx = (label, idx) => {
    if (!idx) return `<span><b>${label}</b> <span class="muted">수신 전</span></span>`;
    const c = idx.bull ? "up" : "down";
    const maNum = idx.smaPeriod || baseMa;
    return `<span><b>${label}</b> ${Number(idx.price).toLocaleString("ko-KR")} `
      + `<span class="${c}" style="font-weight:700">(${pct(idx.diffPct)} · ${idx.bull ? `${maNum}일선 위` : `${maNum}일선 아래`})</span></span>`;
  };
  const kofr = reg.kofr
    ? `<b>KOFR 파킹</b> 연 ~${p.parkingRatePct || 3.25}%`
    : `<b>유휴 파킹</b> 연 ${p.parkingRatePct || 3.25}%`;
  $("peadRegimeBox").innerHTML = `
    <div class="pead-regime-items">
      <span><b>${escapeHtml(reg.gateLabel || "시장 신호등 대기")}</b></span>
      <span class="muted">|</span>
      ${fmtIdx("코스피", reg.kospi)}
      <span class="muted">·</span>
      ${fmtIdx("코스닥", reg.kosdaq)}
      <span class="muted">·</span>
      <span>${kofr}</span>
    </div>
    <div class="muted small">${sm.lastScanAt ? `최근 스캔 ${escapeHtml(sm.lastScanAt)}` : "스캔 대기 중"}</div>`;

  const m = s.summary || {};
  const won0 = (v) => `${Math.round(v || 0).toLocaleString("ko-KR")}원`;
  const maxSlots = m.maxSlots || p.maxSlots || 5;
  const held = s.positions || [];
  const idleSlots = m.idleSlots != null ? m.idleSlots : Math.max(0, maxSlots - held.length);
  const mult = p.candidateMultiplier || 2;
  const recLimit = m.recommendationLimit != null ? m.recommendationLimit : (idleSlots * mult);
  const slotBudget = m.slotBudgetKrw || Math.round((p.seedKrw || 10000000) / maxSlots);
  const exitMa = p.exitMaPeriod || 20;

  $("peadSummary").innerHTML = `<div class="metrics">
    <div class="metric"><div class="metric-k">총 가상 평가자산</div>
      <div class="metric-v ${cls(m.totalReturnPct)}">${won0(m.totalEquityKrw)} <span class="small">(${pct(m.totalReturnPct)})</span></div></div>
    <div class="metric"><div class="metric-k">누적 실현 손익</div>
      <div class="metric-v ${cls(m.realizedPnlKrw)}">${(m.realizedPnlKrw || 0) >= 0 ? "+" : ""}${won0(m.realizedPnlKrw)}</div></div>
    <div class="metric"><div class="metric-k">보유 평가 손익</div>
      <div class="metric-v ${cls(m.unrealizedPnlKrw)}">${(m.unrealizedPnlKrw || 0) >= 0 ? "+" : ""}${won0(m.unrealizedPnlKrw)}</div></div>
    <div class="metric"><div class="metric-k">KOFR 파킹 이자 · 유휴현금</div>
      <div class="metric-v up">+${won0(m.parkingInterestKrw)} <span class="muted small">(${won0(m.idleCashKrw)})</span></div></div>
    <div class="metric"><div class="metric-k">슬롯 운용 현황</div>
      <div class="metric-v">${held.length} / ${maxSlots}칸 <span class="muted small">(빈 ${idleSlots}칸)</span></div></div>
    <div class="metric"><div class="metric-k">청산 건수 · 승률</div>
      <div class="metric-v">${m.closedTrades || 0}건 · ${m.winRate == null ? "-" : m.winRate + "%"}</div></div>
  </div>`;

  // Zone 2: 내 5개 슬롯 시각 보드
  if ($("peadSlotsHead")) {
    $("peadSlotsHead").innerHTML =
      `💼 내 ${maxSlots}개 슬롯 현황 <span class="pead-count-pill">운용 ${held.length}칸 · 빈 슬롯 ${idleSlots}칸</span>`;
  }
  const slotCards = [];
  for (let i = 0; i < maxSlots; i++) {
    const h = held[i];
    if (h) {
      slotCards.push(`
        <div class="pead-slot filled">
          <div class="pead-slot-top">
            <span class="pead-slot-num">슬롯 ${i + 1} · 보유 ${h.holdDays || 0}일차</span>
            <button class="btn btn-ghost btn-danger btn-sm" style="padding:.15rem .45rem;font-size:.72rem"
              data-pead-close="${escapeHtml(h.code)}" data-pead-name="${escapeHtml(h.name)}">청산</button>
          </div>
          <div class="pead-slot-name" title="${escapeHtml(h.name)} (${escapeHtml(h.code)})">
            ${escapeHtml(h.name)} <span class="muted small">(${escapeHtml(h.code)})</span>
          </div>
          <div class="pead-slot-pnl ${cls(h.netPct)}">
            ${pct(h.netPct)} <span class="small">(${h.unrealizedPnl >= 0 ? "+" : ""}${won0(h.unrealizedPnl)})</span>
          </div>
          <div class="pead-slot-rows">
            <div class="pead-slot-row"><span class="muted">매수 → 현재</span><span>${won0(h.entry)} → ${won0(h.price)}</span></div>
            <div class="pead-slot-row"><span class="muted">수량</span><span>${Number(h.qty).toLocaleString()}주</span></div>
            <div class="pead-slot-row"><span class="muted">자동 손절선</span><span class="down">${won0(h.stopPrice)}</span></div>
            <div class="pead-slot-row"><span class="muted">${exitMa}일 익절선</span><span>${h.sma20 ? won0(h.sma20) : "-"}</span></div>
          </div>
        </div>`);
    } else {
      slotCards.push(`
        <div class="pead-slot empty">
          <div class="pead-slot-num">슬롯 ${i + 1} · 비어 있음</div>
          <div style="font-weight:700;color:var(--text);font-size:.94rem;font-family:var(--mono)">${won0(slotBudget)}</div>
          <div class="small up" style="font-size:.76rem">💰 KOFR 금리 파킹 중</div>
          <div class="small" style="font-size:.72rem;color:var(--faint)">아래 추천 기업에서 선택</div>
        </div>`);
    }
  }
  $("peadSlotsBoard").innerHTML = `<div class="pead-slot-grid">${slotCards.join("")}</div>`;
  $("peadSlotsBoard").querySelectorAll("[data-pead-close]").forEach(b => {
    b.onclick = () => closePeadPos(b.dataset.peadClose, b.dataset.peadName);
  });

  // Zone 3: 남은 빈 슬롯 × 배수(기본 2배수) 추천 기업 선택 카드
  const recs = s.recommendations || s.watchlist || [];
  if ($("peadRecHead")) {
    $("peadRecHead").innerHTML =
      `🎯 추천 기업 선택 <span class="pead-count-pill">남은 슬롯 ${idleSlots}칸 × ${mult}배수 = 최대 ${recLimit}개 기업</span>`;
  }
  if ($("peadRecSub")) {
    $("peadRecSub").textContent = idleSlots <= 0
      ? "모든 슬롯이 채워져 추천 목록을 잠시 닫았습니다"
      : `현재 ${recs.length}개 기업 표시 중 · 원치 않는 기업은 [제외]하면 다음 순위 후보로 교체됩니다`;
  }

  const fmtSigned = (n) => {
    const v = Math.round(Number(n) || 0);
    return `${v >= 0 ? "+" : ""}${v.toLocaleString("ko-KR")}`;
  };
  const chip = (ok, text) => `<span class="pead-chip ${ok ? "ok" : "miss"}">${ok ? "✔" : "✕"} ${text}</span>`;

  if (idleSlots <= 0) {
    $("peadRecommendations").innerHTML =
      `<div class="empty">${maxSlots}개 슬롯이 모두 운용 중입니다. 보유 종목이 청산되어 빈 슬롯이 생기면 <b>남은 슬롯 × ${mult}배수</b>만큼 추천 기업이 자동으로 열립니다.</div>`;
  } else if (!recs.length) {
    $("peadRecommendations").innerHTML =
      `<div class="empty">표시할 추천 기업이 없습니다. 상단 <b>[🔍 지금 전종목 스캔]</b>을 누르면 코스피200·코스닥150 중 상위 <b>최대 ${recLimit}개 기업</b>만 깔끔하게 추려줍니다.</div>`;
  } else {
    const renderCard = (c, idx) => {
      const ck = c.checks || {};
      const passedCnt = c.passedChecks != null ? c.passedChecks : Object.values(ck).filter(Boolean).length;
      const totalCnt = c.totalChecks || 5;
      const ratioPct = Math.min(100, Math.round((passedCnt / Math.max(1, totalCnt)) * 100));
      const isStrongNear = !c.passed && passedCnt >= 4;
      const cardCls = c.passed ? "is-pass" : (isStrongNear ? "is-strong-near" : "is-weak-near");
      const meterCls = c.passed ? "pass" : (isStrongNear ? "strong" : "near");
      const estQty = c.estQty || Math.max(1, Math.floor(slotBudget / Math.max(1, c.price || 1)));
      const badge = c.passed
        ? `<span class="pead-status-badge pead-status-pass">🌟 강력추천 · 5/5 올패스 (${c.score}점)</span>`
        : isStrongNear
          ? `<span class="pead-status-badge pead-status-strong">⚡ 유력후보 · ${passedCnt}/${totalCnt} 충족 (${c.score}점)</span>`
          : `<span class="pead-status-badge pead-status-near">차선 · ${passedCnt}/${totalCnt} 충족 (${c.score}점)</span>`;
      const warnHtml = (!c.passed && (c.failReasons || []).length)
        ? `<div class="pead-warn-line">⚠️ 미충족 항목: ${escapeHtml(c.failReasons.slice(0, 2).join(" · "))}</div>`
        : "";
      const btnCls = c.passed ? "btn-pead-pass" : (isStrongNear ? "btn-pead-strong" : "btn-ghost");
      const btnLabel = c.passed
        ? "🚀 빈 슬롯에 바로 담기 (전 조건 충족)"
        : isStrongNear
          ? "📥 조건 확인 후 슬롯에 담기 (4/5 충족)"
          : "📥 조건 확인 후 슬롯에 담기";
      return `
        <div class="pead-rec-card ${cardCls}">
          <div class="pead-rec-head">
            <div style="display:flex;align-items:center;gap:.45rem;flex-wrap:wrap;min-width:0">
              <span class="pead-rank">#${c.rank || (idx + 1)}</span>
              <span class="pead-stock-title">${escapeHtml(c.name)}</span>
              <span class="muted small">(${escapeHtml(c.code)} · ${escapeHtml((c.market || "").toUpperCase())})</span>
              <span class="${cls(c.dayGainPct)} small mono" style="font-weight:700">${pct(c.dayGainPct)}</span>
            </div>
            ${badge}
          </div>

          <div class="pead-meter">
            <span style="color:${c.passed ? "#86efac" : (isStrongNear ? "#93c5fd" : "var(--muted)")}">
              ${c.passed ? "✅ 5대 관문 100% 통과" : `충족도 ${passedCnt}/${totalCnt} (${ratioPct}%)`}
            </span>
            <div class="pead-meter-track">
              <div class="pead-meter-fill ${meterCls}" style="width:${c.passed ? 100 : ratioPct}%"></div>
            </div>
            <span class="mono">${c.score}점</span>
          </div>

          <div class="pead-catalyst">
            <div><b>실적·재료:</b> ${escapeHtml(c.peadBadge || "실적 데이터 확인")}</div>
            ${c.disclosure ? `<div class="muted small" style="margin-top:.15rem">📄 ${escapeHtml(c.disclosure)}</div>` : ""}
            ${warnHtml}
          </div>

          <div class="pead-kv3">
            <div class="pead-kv-box">
              <div class="pead-kv-k">1슬롯 매수 예상</div>
              <div class="pead-kv-v">${won0(c.price)}</div>
              <div class="pead-kv-sub">약 ${Number(estQty).toLocaleString()}주 (${won0(c.slotBudgetKrw || slotBudget)})</div>
            </div>
            <div class="pead-kv-box">
              <div class="pead-kv-k">자동 손절선 (기준시가)</div>
              <div class="pead-kv-v down">${won0(c.stopPrice)}</div>
              <div class="pead-kv-sub">매수가 대비 ${pct(c.stopPct)}</div>
            </div>
            <div class="pead-kv-box">
              <div class="pead-kv-k">익절 기준 (${exitMa}일선)</div>
              <div class="pead-kv-v up">상단 열림</div>
              <div class="pead-kv-sub">${exitMa}일선 이탈 시 자동 익절</div>
            </div>
          </div>

          <div class="pead-chips">
            ${chip(ck.market200, `시장${baseMa}일선`)}
            ${chip(ck.stock200, `종목${baseMa}일선 ${pct(c.sma200DiffPct)}`)}
            ${chip(ck.pead, "실적서프라이즈")}
            ${chip(ck.volume, `거래량 ${Number(c.volRatio || 0).toFixed(1)}배`)}
            ${chip(ck.smartMoney, `외인 ${fmtSigned(c.foreignNet)} · 기관 ${fmtSigned(c.instNet)}`)}
          </div>

          <div class="pead-rec-actions">
            <button class="btn ${btnCls} btn-sm btn-buy"
              data-pead-buy="${escapeHtml(c.code)}"
              data-pead-name="${escapeHtml(c.name)}"
              data-pead-passed="${c.passed ? "1" : "0"}"
              data-pead-fail="${escapeHtml((c.failReasons || [])[0] || "")}">
              ${btnLabel}
            </button>
            <button class="btn btn-ghost btn-sm" data-pead-reject="${escapeHtml(c.code)}" title="목록에서 빼고 다음 후보 보기">제외</button>
          </div>
        </div>`;
    };

    const passList = recs.filter(c => c.passed);
    const nearList = recs.filter(c => !c.passed);
    let htmlOut = "";
    if (passList.length) {
      htmlOut += `
        <div class="pead-pass-banner">
          <span>🌟 <b>전 관문(5/5) 완벽 충족 종목 ${passList.length}개 포착!</b> — 초록색 강조 카드를 우선 검토하세요</span>
          <span class="small" style="color:#bbf7d0">60일 수급선 · 실적 서프라이즈 · 거래량 · 수급 올패스</span>
        </div>
        <div class="pead-rec-grid">${passList.map((c, i) => renderCard(c, i)).join("")}</div>`;
      if (nearList.length) {
        htmlOut += `
          <div class="pead-sub-divider">
            <span>📋 부분 충족 · 차순위 관심 후보 (${nearList.length}개 기업)</span>
            <span class="small">4/5 충족 유력 후보는 파란 테두리로 표시됩니다</span>
          </div>
          <div class="pead-rec-grid">${nearList.map((c, i) => renderCard(c, passList.length + i)).join("")}</div>`;
      }
    } else {
      const strongCnt = nearList.filter(c => (c.passedChecks || 0) >= 4).length;
      if (strongCnt > 0) {
        htmlOut += `
          <div class="pead-sub-divider" style="margin-top:0">
            <span style="color:#93c5fd">⚡ 5개 중 4개 핵심 조건을 충족한 유력 후보 ${strongCnt}곳이 상단에 강조되어 있습니다</span>
            <span class="small">파란색 강조 카드 우선 확인</span>
          </div>`;
      }
      htmlOut += `<div class="pead-rec-grid">${recs.map((c, i) => renderCard(c, i)).join("")}</div>`;
    }
    $("peadRecommendations").innerHTML = htmlOut;

    $("peadRecommendations").querySelectorAll("[data-pead-buy]").forEach(b => {
      b.onclick = () => approvePead(
        b.dataset.peadBuy,
        b.dataset.peadName,
        b.dataset.peadPassed !== "1",
        b.dataset.peadFail
      );
    });
    $("peadRecommendations").querySelectorAll("[data-pead-reject]").forEach(b => {
      b.onclick = () => rejectPead(b.dataset.peadReject);
    });
  }

  // 가상 체결 내역 (하단 접기)
  const tr = s.trades || [];
  if ($("peadTradesCount")) $("peadTradesCount").textContent = tr.length ? `(${tr.length}건)` : "(0건)";
  $("peadTrades").innerHTML = tr.length ? `<div class="tbl-wrap"><table>
    <thead><tr><th>일시</th><th>종목</th><th>구분</th><th>체결가</th><th>수량</th><th>보유일</th><th>손익(수익률)</th><th>사유</th></tr></thead>
    <tbody>${tr.map(t => `<tr>
      <td>${escapeHtml(t.date.slice(5))} ${escapeHtml(t.time)}</td>
      <td><b>${escapeHtml(t.name)}</b> <span class="muted small">(${escapeHtml(t.code)})</span></td>
      <td>${escapeHtml(PEAD_KIND[t.kind] || t.kind)}</td>
      <td>${won0(t.price)}</td>
      <td>${Number(t.qty).toLocaleString()}주</td>
      <td>${t.kind === "BUY" ? "-" : (t.holdDays || 0) + "일"}</td>
      <td class="${cls(t.pnl)}">${t.kind === "BUY" ? "-" : `${t.pnl >= 0 ? "+" : ""}${won0(t.pnl)} (${pct(t.pct)})`}</td>
      <td class="reason">${escapeHtml(t.reason || "")}${t.mfePct != null ? ` · 최고 +${t.mfePct}% / 최저 ${t.maePct}%` : ""}</td>
    </tr>`).join("")}</tbody></table></div>` : `<div class="empty">아직 가상 체결 기록이 없습니다.</div>`;

  // 규칙 요약 및 로그
  $("peadRules").innerHTML =
    `운용 모드: <b>${p.approvalMode === "AUTO" ? "100% 자동(15:18)" : "반자동 카드 선택"}</b> · `
    + `시드 ${won0(p.seedKrw)} (${maxSlots}슬롯 · 슬롯당 ${won0(slotBudget)} · 추천 표시 = 남은 슬롯 × ${mult}배수) · `
    + `1단계 지수·종목 ${p.indexSmaPeriod}일선 위 & 발표 전 20일 상승률 +${p.maxPrior20dGainPct}% 이하 · `
    + `2단계 영업이익 흑자 & YoY +${p.minOpYoyPct}% 이상(또는 흑자전환·잠정공시, 유상증자/CB 자동 제외) · `
    + `3단계 거래량 ${p.minVolRatio}배 이상 & 양봉(+${p.minDayGainPct}~+${p.maxDayGainPct}%, 윗꼬리 ${Math.round((p.maxWickRatio || 0.38) * 100)}% 이하) & ${p.requireSmartMoney ? "외인·기관 순매수 필수" : "수급 무관"} · `
    + `4단계 기준봉 시가 이탈 즉시 손절 / ${exitMa}일선 종가 이탈 익절 / 최대 ${p.maxHoldDays}거래일 보유 · 매도 제비용 ${p.costPct}% 차감`;
  $("peadLogs").innerHTML = (s.logs || []).map(l => `${escapeHtml(l.time)} [${escapeHtml(l.level)}] ${escapeHtml(l.message)}`).join("<br>");
}

async function triggerPeadScan() {
  try {
    setAlert($("peadAlert"), null);
    renderPead(await api("/api/namuh/pead/scan", { method: "POST" }));
  } catch (e) {
    setAlert($("peadAlert"), `스캔 시작 실패: ${e.message}`, "error");
  }
}

async function savePeadParams() {
  try {
    const body = {
      approvalMode: $("peadApprovalMode")?.value || "SEMI",
      indexSmaPeriod: parseInt($("peadIndexSma")?.value || "60", 10),
      candidateMultiplier: parseInt($("peadCandidateMult")?.value || "2", 10),
      seedKrw: parseFloat($("peadSeedKrw")?.value || "10000000"),
      maxSlots: parseInt($("peadMaxSlots")?.value || "5", 10),
      minOpYoyPct: parseFloat($("peadMinOpYoy")?.value || "25"),
      minVolRatio: parseFloat($("peadMinVolRatio")?.value || "3.0"),
      minDayGainPct: parseFloat($("peadMinDayGain")?.value || "4.0"),
      exitMaPeriod: parseInt($("peadExitMa")?.value || "20", 10),
      requireSmartMoney: !!$("peadRequireSmart")?.checked,
    };
    renderPead(await api("/api/namuh/pead/params", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }));
    setAlert($("peadAlert"), "PEAD 슬롯 · 추천 배수 설정을 저장했습니다.", "ok");
  } catch (e) {
    setAlert($("peadAlert"), `설정 저장 실패: ${e.message}`, "error");
  }
}

async function approvePead(code, name, force, failReason) {
  if (force) {
    const note = failReason ? `\n(미충족 항목: ${failReason})` : "";
    if (!confirm(`${name || code}(${code}) 종목은 일부 기준이 미충족 상태입니다.${note}\n그래도 빈 슬롯에 담으시겠습니까?`)) return;
  }
  try {
    setAlert($("peadAlert"), null);
    renderPead(await api("/api/namuh/pead/approve", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, force: !!force }),
    }));
  } catch (e) {
    setAlert($("peadAlert"), `모의매수 실패: ${e.message}`, "error");
  }
}

async function rejectPead(code) {
  try {
    renderPead(await api("/api/namuh/pead/reject", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    }));
  } catch (e) {
    setAlert($("peadAlert"), `제외 실패: ${e.message}`, "error");
  }
}

async function closePeadPos(code, name) {
  if (!confirm(`${name}(${code}) 가상 보유 물량을 현재 호가로 전량 청산하시겠습니까?`)) return;
  try {
    renderPead(await api("/api/namuh/pead/close", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    }));
  } catch (e) {
    setAlert($("peadAlert"), `청산 실패: ${e.message}`, "error");
  }
}

function toggleStrategyUI() {
  const type = $("botStrategyType")?.value || "raoer_v4";
  const raoerOpts = $("raoerBotOptions");
  const quantSettings = $("quantBotSettings");

  // 캔들 간격 칸의 표시 여부는 체결 방식(원전 LOC 는 거래일 단위라 안 씀)이
  // 정한다. renderLocModeHint 가 그 판단을 한 곳에서 한다.
  renderLocModeHint();

  const isRaoer = (type === "raoer_v4" || type === "raoer_v1");
  if (raoerOpts) raoerOpts.classList.toggle("hidden", !isRaoer);
  // 진입 규칙·지표 설정을 쓰는 전략이 이 탭에 더는 없다. '전통 기술적 지표'
  // 와 '퀀트 하이브리드' 를 뺐고, 'AI 전용' 은 지표 조건을 보지 않는다
  // (trader.py 의 ai_only 분기는 decide() 를 부르지 않는다).
  // 보이면 '설정했는데 반영이 안 된다' 가 되므로 항상 감춘다.
  if (quantSettings) quantSettings.classList.add("hidden");
}

// ───────── 계정 ─────────

async function loadAccount() {}
async function loadEgressIp() {}
async function keyAction(save) {}

// ───────── 미국 증시 운영 시간 & 스케줄 ─────────

async function loadUsMarketStatus() {
  try {
    const s = await api("/api/namuh/market_status");
    const pill = $("usMarketPill");
    if (!pill) return;
    const dstLabel = s.isDst ? "서머타임(EDT)" : "표준시(EST)";
    if (s.isOpen) {
      pill.className = "pill ok";
      pill.textContent = `🟢 미국 정규장 (${s.nextCloseKst ? s.nextCloseKst + ' 마감' : '운영 중'})`;
      pill.title = `미국 증시 정규장 운영 중\n동부: ${s.easternTime} (${dstLabel})\n한국: ${s.koreanTime}\n마감: ${s.nextCloseKst || '-'}`;
    } else if (s.status === "HOLIDAY") {
      pill.className = "pill";
      pill.textContent = `🏖️ 미국 증시 휴장 (${s.holidayName || '공휴일'})`;
      pill.title = `미국 증시 공휴일 휴장: ${s.holidayName}\n동부: ${s.easternTime}\n한국: ${s.koreanTime}\n다음 개장: ${s.nextOpenKst || '-'}`;
    } else {
      pill.className = "pill";
      const nextStr = s.nextOpenKst ? (s.nextOpenKst.includes(" ") ? s.nextOpenKst.split(" ")[1] : s.nextOpenKst) : "";
      pill.textContent = `⏸️ 미국 증시 휴장 (개장 ${nextStr || '대기'})`;
      pill.title = `${s.statusText}\n동부: ${s.easternTime} (${dstLabel})\n한국: ${s.koreanTime}\n다음 개장: ${s.nextOpenKst || '-'}`;
    }
  } catch (e) {
    console.error("미국 증시 상태 조회 실패:", e);
  }
}

// ───────── 매크로 국면 감지 적응형 변속 기어 ─────────

async function loadMacroRegime() {
  try {
    const r = await api("/api/namuh/macro_regime");
    const pill = $("macroGearPill");
    if (!pill) return;
    if (r.gear === "3_BULL") {
      pill.className = "pill ok";
      pill.textContent = `🚀 3단 고속 (+${r.recommendedTargetProfitPct}%)`;
    } else if (r.gear === "1_BEAR") {
      pill.className = "pill warn";
      pill.textContent = `🛡️ 1단 방어 (0.5x)`;
    } else {
      pill.className = "pill";
      pill.textContent = `🔄 2단 순환 (+${r.recommendedTargetProfitPct}%)`;
    }
    pill.title = `${r.gearName}\n• QQQ: $${r.qqqPrice} (200일선 $${r.qqqSma200}, ${r.qqqDiffPct > 0 ? '+' : ''}${r.qqqDiffPct}%)\n• CBOE VIX: ${r.vix}\n• 매수배수: ${r.sizingMultiplier}x / 목표익절: +${r.recommendedTargetProfitPct}%\n• ${r.description}\n(클릭 시 새로고침)`;
  } catch (e) {
    console.error("매크로 기어 조회 실패:", e);
  }
}

// ───────── 나무증권 계정 ─────────

function renderCapitalAlert(a) {
  const cc = a && a.balanceOk ? a.capitalCheck : null;
  const fmt = (v) => Number(v || 0).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  if (!cc || cc.ok) return setAlert($("capitalAlert"), null);
  const per = (cc.bots || []).filter(b => b.need > 0).map(b => `${escapeHtml(b.coin)} $${fmt(b.need)}`).join(" · ");
  setAlertHtml($("capitalAlert"), `<b>⚠ 자금 한도 초과</b> — 돌고 있는 봇들이 앞으로 쓸 현금 <b>$${fmt(cc.committed)}</b>(${per})이
    주문 가능 금액 <b>$${fmt(cc.orderable)}</b>보다 <b>$${fmt(cc.shortfall)}</b> 많습니다. 회차 후반에 매수가 막힐 수 있으니 입금하거나 봇 운용 자본을 줄이세요.`, "warn");
}

// ───────── 홈 요약 ─────────
let lastBots = [];
const usd2 = (v) => `$${Number(v || 0).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2})}`;
const signed = (v, f) => `${Number(v || 0) >= 0 ? "+" : "-"}${f(Math.abs(Number(v || 0)))}`;

function renderHomeSummary() {
  if (!$("homeSummary")) return;
  const us = lastBots.filter(b => b.currency === "USD");
  const eq = us.reduce((a, b) => a + Number(b.equityKrw || 0), 0);
  const unreal = us.reduce((a, b) => a + Number(b.unrealizedPnlKrw || 0), 0);
  $("hsEquity").textContent = us.length ? usd2(eq) : "-";
  $("hsEquitySub").innerHTML = us.length
    ? `봇 ${us.length}개 · 평가손익 <span class="${cls(unreal)}">${signed(unreal, usd2)}</span>` : "가동 중인 봇 없음";

  const a = lastNamuhAccount, cc = a && a.balanceOk ? a.capitalCheck : null;
  if (cc) {
    $("hsFree").innerHTML = `<span class="${cc.ok ? "" : "down"}">${usd2(Math.max(0, cc.free))}</span>`;
    $("hsFreeSub").textContent = `주문 가능 ${usd2(cc.orderable)} − 봇 몫 ${usd2(cc.committed)}`;
  } else {
    $("hsFree").textContent = "-";
    $("hsFreeSub").textContent = a && !a.balanceOk ? "잔고 조회 실패" : "잔고 확인 중…";
  }

  const st = (RAW_TRADES_DATA.summary || {}).stocks;
  if (st) {
    $("hsRealized").innerHTML = `<span class="${cls(st.realizedPnlUsd)}">${signed(st.realizedPnlUsd, usd2)}</span>`;
    $("hsRealizedSub").textContent = `매도 ${st.totalTrades || 0}회 · 약 ${won(st.realizedPnlKrwConverted || 0)}원`;
  }
  const tax = (RAW_TRADES_DATA.summary || {}).taxTracker;
  if (tax) {
    $("hsTax").textContent = `${Number(tax.usagePct || 0).toFixed(1)}%`;
    $("hsTaxSub").textContent = `${tax.year}년 남은 ${won(tax.remainingDeductionKrw ?? 2500000)}원`;
  }
}

const ACT_LABEL = { BUY: "매수", BUY_CHUNK: "분할매수", SELL: "익절(전량)", SELL_QUARTER: "쿼터 매도", SELL_PARTIAL: "부분 매도" };
function renderHomeRecent() {
  const el = $("homeRecent");
  if (!el) return;
  const rows = (RAW_TRADES_DATA.trades || []).slice(0, 8);
  if (!rows.length) return el.innerHTML = `<div class="empty">아직 체결이 없습니다.</div>`;
  el.innerHTML = rows.map(t => {
    const sell = String(t.action || "").includes("SELL");
    const pnl = sell && t.pnlKrw != null ? ` <span class="${cls(t.pnlKrw)}">${signed(t.pnlKrw, usd2)}</span>` : "";
    return `<div class="recent-row"><span class="t">${escapeHtml(String(t.time || "").slice(5, 16))}</span>
      <b>${escapeHtml(t.coin || "")}</b>
      <span class="${sell ? "down" : "up"}">${escapeHtml(ACT_LABEL[t.action] || t.action || "")}</span>
      <span class="r" title="${escapeHtml(t.reason || "")}">${escapeHtml(shortReason(t.reason))}</span>
      <span style="font-family:var(--mono)">${Number(t.units || 0)}주 @ ${usd2(t.price)}${pnl}</span></div>`;
  }).join("");
}

// ───────── 거래 달력 ─────────
// 체결 시각(서버 UTC)을 미국 동부 날짜로 바꿔 '거래일' 칸에 넣는다. 휴장 · 조기 마감도 표시한다.
const ET_DAY = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" });
const KST_TIME = new Intl.DateTimeFormat("ko-KR", { timeZone: "Asia/Seoul", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
const calState = { y: null, m: null, sel: null, coin: "" };
const calYears = {};                       // 연도 → {holidays, halfDays}

function tradeUtc(t) {
  const m = String(t.time || "").match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):?(\d{2})?/);
  return m ? new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0))) : null;
}
const tradeDay = (t) => { const d = tradeUtc(t); return d ? ET_DAY.format(d) : null; };

async function calYear(y) {
  if (!calYears[y]) {
    try { calYears[y] = await api(`/api/calendar/us_market?year=${y}`); }
    catch (_) { calYears[y] = { holidays: {}, halfDays: {} }; }
  }
  return calYears[y];
}

async function renderCalendar() {
  const grid = $("calGrid");
  if (!grid) return;
  if (calState.y == null) {
    const now = new Date(ET_DAY.format(new Date()) + "T00:00:00");
    calState.y = now.getFullYear(); calState.m = now.getMonth();
  }
  const { y, m } = calState;
  $("calTitle").textContent = `${y}년 ${m + 1}월`;
  const mk = await calYear(y);
  const all = (RAW_TRADES_DATA.trades || []);
  // 종목 고르기 (체결이 있는 종목만)
  const coins = [...new Set(all.map(t => t.coin).filter(Boolean))].sort();
  const sel = $("calCoin");
  if (sel.options.length - 1 !== coins.length) {
    const keep = sel.value;
    sel.innerHTML = `<option value="">전체 종목</option>` + coins.map(c => `<option>${escapeHtml(c)}</option>`).join("");
    sel.value = coins.includes(keep) ? keep : "";
  }
  const trades = all.filter(t => !calState.coin || t.coin === calState.coin);
  const byDay = {};
  trades.forEach(t => { const d = tradeDay(t); if (d) (byDay[d] = byDay[d] || []).push(t); });

  const pad = (n) => String(n).padStart(2, "0");
  const first = new Date(y, m, 1), startDow = first.getDay();
  const days = new Date(y, m + 1, 0).getDate();
  const todayKey = ET_DAY.format(new Date());
  const cells = [];
  for (let i = 0; i < 42; i++) {
    const d = new Date(y, m, 1 - startDow + i);
    if (i >= 35 && d.getMonth() !== m) break;     // 6주째가 통째로 다음 달이면 그리지 않는다
    cells.push(d);
  }
  let mBuy = 0, mBuyAmt = 0, mSell = 0, mPnl = 0, mDays = 0;
  const head = ["일", "월", "화", "수", "목", "금", "토"].map(w => `<div class="cal-h">${w}</div>`).join("");
  const body = cells.map(d => {
    const key = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    const inMonth = d.getMonth() === m, wk = d.getDay() === 0 || d.getDay() === 6;
    const list = byDay[key] || [];
    const buys = list.filter(t => !String(t.action).includes("SELL")), sells = list.filter(t => String(t.action).includes("SELL"));
    const pnl = sells.reduce((a, t) => a + Number(t.pnlKrw || 0), 0);
    const buyAmt = buys.reduce((a, t) => a + Number(t.amountKrw || Number(t.units || 0) * Number(t.price || 0)), 0);
    if (inMonth && list.length) { mDays++; mBuy += buys.length; mBuyAmt += buyAmt; mSell += sells.length; mPnl += pnl; }
    const hol = (calYears[d.getFullYear()] || mk).holidays?.[key], half = (calYears[d.getFullYear()] || mk).halfDays?.[key];
    const tag = hol ? `<span class="tag-mini" title="${escapeHtml(hol)}">휴장</span>`
      : (half ? `<span class="tag-mini" title="${escapeHtml(half)}">13시 마감</span>` : "");
    const perCoin = {};
    list.forEach(t => {
      const c = perCoin[t.coin] = perCoin[t.coin] || { b: 0, s: 0 };
      if (String(t.action).includes("SELL")) c.s += Number(t.units || 0); else c.b += Number(t.units || 0);
    });
    const lines = Object.entries(perCoin).slice(0, 3).map(([c, v]) =>
      `<div class="cal-b">${escapeHtml(c)}${v.b ? ` <span class="up">▲${v.b}</span>` : ""}${v.s ? ` <span class="down">▼${v.s}</span>` : ""}</div>`).join("");
    const label = `${d.getMonth() + 1}월 ${d.getDate()}일` + (hol ? " 휴장" : "") + (half ? " 조기 마감" : "")
      + (list.length ? ` · 매수 ${buys.length}건 · 매도 ${sells.length}건` + (sells.length ? ` · 실현 ${signed(pnl, usd2)}` : "") : "");
    const c = ["cal-d", inMonth ? "" : "out", wk ? "wkend" : "", hol ? "hol" : "", list.length ? "has" : "", key === todayKey ? "today" : "",
               key === calState.sel ? "sel" : ""].filter(Boolean).join(" ");
    return `<button type="button" class="${c}" data-day="${key}" aria-label="${escapeHtml(label)}">
      <div class="cal-n"><span>${d.getDate()}</span>${tag}</div>${lines}
      ${sells.length ? `<div class="cal-p ${cls(pnl)}">${signed(pnl, usd2)}</div>` : ""}</button>`;
  }).join("");
  grid.innerHTML = head + body;
  $("calSummary").innerHTML = mDays
    ? `거래한 날 <b>${mDays}일</b> · 매수 ${mBuy}건 (${usd2(mBuyAmt)}) · 매도 ${mSell}건 · 실현 <b class="${cls(mPnl)}">${signed(mPnl, usd2)}</b>`
    : `<span class="muted">이 달에는 체결이 없습니다.</span>`;
  grid.querySelectorAll("[data-day]").forEach(b => b.onclick = () => {
    calState.sel = calState.sel === b.dataset.day ? null : b.dataset.day;
    renderCalendar();
  });
  renderCalDetail(byDay);
}

function renderCalDetail(byDay) {
  const el = $("calDetail");
  const key = calState.sel;
  if (!key) { el.innerHTML = `<div class="muted small">날짜를 누르면 그날 체결을 보여 줍니다.</div>`; return; }
  const list = (byDay[key] || []).slice().sort((a, b) => String(a.time).localeCompare(String(b.time)));
  const y = +key.slice(0, 4), info = calYears[y] || {};
  const note = info.holidays?.[key] ? ` · 휴장 (${escapeHtml(info.holidays[key])})` : (info.halfDays?.[key] ? ` · ${escapeHtml(info.halfDays[key])}` : "");
  if (!list.length) { el.innerHTML = `<div class="muted small"><b>${key}</b>${note} — 체결 없음</div>`; return; }
  const pnl = list.filter(t => String(t.action).includes("SELL")).reduce((a, t) => a + Number(t.pnlKrw || 0), 0);
  el.innerHTML = `<div class="small" style="margin-bottom:4px"><b>${key}</b> (미국 거래일)${note} · ${list.length}건
    ${list.some(t => String(t.action).includes("SELL")) ? ` · 실현 <b class="${cls(pnl)}">${signed(pnl, usd2)}</b>` : ""}</div>
    <div class="tbl-wrap"><table><thead><tr><th>한국 시각</th><th>종목</th><th>구분</th><th>수량</th><th>체결가</th><th>금액</th><th>손익</th><th>사유</th></tr></thead><tbody>
    ${list.map(t => {
      const sell = String(t.action).includes("SELL"), d = tradeUtc(t);
      return `<tr><td>${d ? escapeHtml(KST_TIME.format(d)) : "-"}</td><td><b>${escapeHtml(t.coin || "")}</b></td>
        <td class="${sell ? "down" : "up"}">${sell ? "▼" : "▲"} ${escapeHtml(ACT_LABEL[t.action] || t.action || "")}</td>
        <td>${Number(t.units || 0)}주</td><td>${usd2(t.price)}</td><td>${usd2(t.amountKrw || Number(t.units || 0) * Number(t.price || 0))}</td>
        <td class="${sell ? cls(t.pnlKrw) : ""}">${sell ? signed(t.pnlKrw, usd2) : ""}</td>
        <td class="muted" title="${escapeHtml(t.reason || "")}">${escapeHtml(shortReason(t.reason))}</td></tr>`;
    }).join("")}</tbody></table></div>`;
}

function calMove(delta) {
  if (delta === 0) {
    const now = new Date(ET_DAY.format(new Date()) + "T00:00:00");
    calState.y = now.getFullYear(); calState.m = now.getMonth();
  } else {
    const d = new Date(calState.y, calState.m + delta, 1);
    calState.y = d.getFullYear(); calState.m = d.getMonth();
  }
  calState.sel = null;
  renderCalendar();
}

function showDeploy(open) {
  const card = $("deployCard");
  if (!card) return;
  card.classList.toggle("hidden", !open);
  if (open) card.scrollIntoView({ behavior: "smooth", block: "start" });
}

// ── 나무증권 상태 배지 ──
// 잔고 결과(lastNamuhAccount)와 연결 감시(/api/namuh/conn)를 합쳐 하나로 보여 준다.
// 12/08 토큰 무효 때 시세가 조용히 공개 시세로 넘어가 있었다 — 그런 상태를 여기서 바로 보이게 한다.
let lastNamuhConn = null, lastNamuhConnErr = "";

async function loadNamuhConn() {
  try {
    lastNamuhConn = await api("/api/namuh/conn");
    lastNamuhConnErr = "";
  } catch (e) {
    lastNamuhConnErr = String(e.message || e);
  }
  renderNamuhPill();
  if ($("connDlg")?.open) renderConnDlg();
}

const COMM_ERR_RE = /통신 오류|timed out|Timeout|Connection|RemoteDisconnected|Max retries|HTTP 5\d\d|429/i;

function namuhPillState() {
  const a = lastNamuhAccount, c = lastNamuhConn;
  if (a && !a.connected) return ["", "나무증권 미연동"];
  if (lastNamuhConnErr && !c) return ["bad", "나무증권 워커 응답 없음"];
  if (c && c.state === "bad") return ["bad", c.label];
  if (a && !a.balanceOk) {
    // 잔고 조회가 실패한 이유는 대개 인증이 아니라 통신이다 (2026-09-30 22:19~22:27
    // 나무증권 서버가 응답하지 않아 '인증 실패' 로 보였다). 이유를 가려서 적는다.
    const comm = COMM_ERR_RE.test(String(a.error || ""));
    return comm ? ["warn", "나무증권 응답 지연"] : ["bad", "나무증권 인증 실패"];
  }
  if (c && c.state === "warn") return ["warn", c.label];
  if (a && a.balanceOk) {
    const usdFmt = Number(a.usdAvailable || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
    return ["ok", `나무증권 연동 · $${usdFmt}`];
  }
  return ["", c ? c.label : "나무증권 확인 중…"];
}

function renderNamuhPill() {
  const pill = $("namuhPill");
  if (!pill) return;
  const [cls, text] = namuhPillState();
  pill.className = "pill" + (cls ? " " + cls : "");
  pill.textContent = (cls === "bad" ? "⛔ " : cls === "warn" ? "⚠️ " : "") + text;
  pill.title = "눌러서 연결 상태 · 장 전 점검 보기";
}

function agoText(sec) {
  if (sec == null) return "-";
  if (sec < 60) return `${sec}초 전`;
  if (sec < 3600) return `${Math.floor(sec / 60)}분 전`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}시간 전`;
  return `${Math.floor(sec / 86400)}일 전`;
}

function renderConnDlg() {
  const box = $("connBody");
  if (!box) return;
  const c = lastNamuhConn, a = lastNamuhAccount;
  const [cls, text] = namuhPillState();
  const row = (k, v) => `<div class="kv-row"><span class="kv-k">${k}</span><span class="kv-v">${v}</span></div>`;
  const ev = (o) => o ? `${agoText(o.ago)} · <span class="muted">${escapeHtml(o.message || "")}</span>` : "없음";
  const color = cls === "ok" ? "var(--up)" : cls === "bad" ? "var(--down)" : cls === "warn" ? "#f59e0b" : "var(--muted)";
  let html = `<div style="font-weight:600; color:${color}; margin-bottom:.5rem">${escapeHtml(text)}</div>`;
  if (lastNamuhConnErr && !c) html += `<div class="alert alert-error">${escapeHtml(lastNamuhConnErr)}</div>`;
  if (c) {
    const th = c.tokenHours;
    const pre = c.preflight;
    html += (c.broken || []).map((x) => row(`⛔ ${escapeHtml(x.name)}`,
        `연속 ${x.fails}번 실패 · ${ev(x)}`)).join("")
      + row("마지막 정상 호출", agoText(c.lastOkAgo))
      + row("토큰", th == null ? "-" : `${Number(th).toFixed(1)}시간 남음${th < 1 ? " (곧 자동 갱신)" : ""}`)
      + row("인증 실패", ev(c.lastAuthFail))
      + row("공개 시세 대체", ev(c.lastFallback))
      + row("통신 실패", ev(c.lastFail))
      + row("토큰 복구", ev(c.lastRecover))
      + row("오늘 장 전 점검", pre
          ? `<span style="color:${pre.ok ? "var(--up)" : "var(--down)"}">${pre.ok ? "✅ 통과" : "⛔ 실패"}</span> · ${agoText(pre.ago)}${pre.manual ? " (수동)" : ""}${pre.tries > 1 ? ` · ${pre.tries}번째` : ""}<br><span class="muted small">${escapeHtml(pre.message || "")}</span>`
          : `아직 안 함 <span class="muted small">(미국 거래일 ${escapeHtml(c.preflightWindowEt || "")} ET 자동 · 실전 봇이 있을 때)</span>`);
  }
  if (a && a.connected && !a.balanceOk) html += row("잔고 조회", `<span class="muted">${escapeHtml(a.error || "실패")}</span>`);
  box.innerHTML = html;
}

function openConnDlg() {
  const dlg = $("connDlg");
  if (!dlg) return;
  setAlert($("connMsg"), "");
  renderConnDlg();
  dlg.showModal();
  loadNamuhConn();
}

async function runPreflightNow() {
  const btn = $("connCheck");
  btn.disabled = true;
  setAlert($("connMsg"), "점검 중… (잔고 · 체결내역 조회 · 주문 없음)", "warn");
  try {
    lastNamuhConn = await api("/api/namuh/preflight", { method: "POST" });
    lastNamuhConnErr = "";
    const pre = lastNamuhConn.preflight;
    const ok = !!(pre && pre.ok);
    setAlert($("connMsg"), ok ? "통과 — 인증 · 체결내역 조회 정상" : `실패 — ${pre ? pre.message : ""}`, ok ? "ok" : "error");
  } catch (e) {
    setAlert($("connMsg"), String(e.message || e), "error");
  } finally {
    btn.disabled = false;
    renderNamuhPill();
    renderConnDlg();
  }
}

async function loadNamuhAccount() {
  try {
    const a = await api("/api/namuh/account");
    lastNamuhAccount = a;
    renderCapitalHint();
    renderCapitalAlert(a);
    renderHomeSummary();
    renderNamuhPill();

    const stEl = $("namuhStatus");
    if (stEl) {
      stEl.innerHTML = [
        ["연동 상태", a.connected ? "등록됨" : "미등록"],
        ["앱 키", escapeHtml(a.maskedKey || "-")],
        ["계좌번호", escapeHtml(a.maskedAccount || "-")],
        ["계좌 구분", a.connected ? (a.mock ? "🧪 모의투자" : "💰 실계좌") : "-"],
        ["보관 위치", a.source === "env" ? "환경변수" : a.source === "disk" ? "서버 파일(평문)" : "-"],
        ["인증 확인", a.connected ? (a.balanceOk ? "성공 (OAuth2 토큰 정상)" : "실패") : "-"],
      ].map(([k, v]) => `<div class="kv-row"><span class="kv-k">${k}</span><span class="kv-v">${v}</span></div>`).join("")
        + `<div class="muted small" style="margin-top:.5rem">${escapeHtml(a.storageNote || "")}</div>`;
    }

    if (a.connected && a.editable) {
      $("clearNamuhKeyBtn")?.classList.remove("hidden");
    } else {
      $("clearNamuhKeyBtn")?.classList.add("hidden");
    }

    const balBox = $("namuhBalanceBox");
    if (balBox) {
      if (!a.connected) {
        balBox.innerHTML = `<div class="empty">나무증권 API 키를 등록하면 표시됩니다.</div>`;
      } else if (!a.balanceOk) {
        balBox.innerHTML = `<div class="alert alert-error">${escapeHtml(a.error || '계좌 조회 실패')}</div>`;
      } else {
        const holdings = a.holdings || [];
        const usdAvail = Number(a.usdAvailable || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
        const usdTot = Number(a.usdTotal || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
        balBox.innerHTML = `
          <div class="kv">
            <div class="kv-row"><span class="kv-k">투자가능 달러 (USD)</span><span class="kv-v" style="font-weight:700; color:var(--accent);">$${usdAvail}</span></div>
            <div class="kv-row"><span class="kv-k">총 외화자산</span><span class="kv-v">$${usdTot}</span></div>
            ${holdings.length ? holdings.map(h => `
              <div class="kv-row">
                <span class="kv-k"><b>${escapeHtml(h.symbol)}</b> (${escapeHtml(h.name || h.symbol)})</span>
                <span class="kv-v">${Number(h.quantity || 0).toFixed(4)}주 @ $${Number(h.avgPrice || 0).toFixed(2)}`
                + (h.evalAmountUsd ? ` · 평가 $${Number(h.evalAmountUsd).toFixed(2)}` : "")
                + (h.pnlUsd ? ` (${Number(h.pnlUsd) >= 0 ? "+" : ""}$${Number(h.pnlUsd).toFixed(2)})` : "")
                + `</span>
              </div>`).join("") : `<div class="kv-row"><span class="kv-k">보유 ETF</span><span class="kv-v muted">보유 주식 없음</span></div>`}
          </div>`;
      }
    }
  } catch (e) { console.error("나무증권 계정 조회 실패:", e); }
}

async function namuhKeyAction(save) {
  const appKey = $("namuhAppKeyInput")?.value.trim() || "";
  const appSecret = $("namuhAppSecretInput")?.value.trim() || "";
  const accountNo = $("namuhAccountNoInput")?.value.trim() || "";
  if (!appKey || !appSecret) return setAlert($("namuhKeyResult"), "App Key 와 App Secret 을 모두 입력하세요.");

  const btn = save ? $("saveNamuhKeyBtn") : $("testNamuhKeyBtn");
  if (btn) btn.disabled = true;
  setAlert($("namuhKeyResult"), null);
  try {
    const r = await api(save ? "/api/namuh/save" : "/api/namuh/test", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ appKey, appSecret, accountNo }),
    });
    if (save || r.success) {
      setAlert($("namuhKeyResult"),
        // 잔고는 balance 안에 있다. 최상위에서 찾으면 늘 $0.00 로 보인다.
        `연결 성공 — 주문가능 $${Number((r.balance || {}).usdAvailable || 0).toFixed(2)}` +
        (save ? " · 저장했습니다." : ""), "ok");
      if ($("namuhAppSecretInput")) $("namuhAppSecretInput").value = "";
      await loadNamuhAccount();
    } else {
      setAlert($("namuhKeyResult"), r.message || "연결 실패");
    }
  } catch (e) {
    setAlert($("namuhKeyResult"), e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function clearNamuhKey() {
  if (!confirm("나무증권 API 키를 삭제하시겠습니까?")) return;
  try {
    await api("/api/namuh/clear", { method: "POST" });
    setAlert($("namuhKeyResult"), "나무증권 키가 삭제되었습니다.", "ok");
    await loadNamuhAccount();
  } catch (e) {
    setAlert($("namuhKeyResult"), e.message);
  }
}

// ───────── 매매 일지 & 수익 정산 ─────────

let RAW_TRADES_DATA = { summary: {}, trades: [] };

async function loadTradeHistory() {
  try {
    const data = await api("/api/bot/trades");
    RAW_TRADES_DATA = data || { summary: {}, trades: [] };
    const s = RAW_TRADES_DATA.summary || {};

    // 장부를 못 읽었으면 숫자를 '누적' 이라고 부를 수 없다. 먼저 알린다.
    const warnEl = $("ledgerWarning");
    if (warnEl) {
      if (RAW_TRADES_DATA.ledgerWarning) {
        warnEl.classList.remove("hidden");
        warnEl.innerHTML = `
          <b>⛔ 체결 일지를 읽지 못했습니다.</b> 아래 숫자는 이번 재시작 이후 체결만
          반영한 것이라 누적치가 아닙니다. 과거 기록을 덮어쓰지 않도록 저장은
          막아 두었습니다.<br>
          <span class="muted small">${escapeHtml(RAW_TRADES_DATA.ledgerWarning)}</span>`;
      } else {
        warnEl.classList.add("hidden");
        warnEl.innerHTML = "";
      }
    }

    if ($("mTotalPnl")) {
      const pnl = s.totalRealizedPnlKrw || 0;
      $("mTotalPnl").innerHTML = `<span class="${cls(pnl)}">${pnl >= 0 ? "+" : ""}${won(pnl)}원</span>`;
    }
    if ($("mTotalTrades")) {
      const tot = s.totalTrades || 0;
      const win = s.winningTrades || 0;
      const lose = Math.max(0, tot - win);
      $("mTotalTrades").textContent = `${tot}회 (${win}승 ${lose}패)`;
    }
    if ($("mWinRate")) {
      const wr = s.winRatePct || 0;
      $("mWinRate").innerHTML = `<span class="${wr >= 50 ? 'up' : wr > 0 ? 'down' : ''}">${wr.toFixed(1)}%</span>`;
    }
    if ($("mTotalBuy")) $("mTotalBuy").textContent = `${won(s.totalBuyKrw || 0)}원`;
    if ($("mTotalSell")) $("mTotalSell").textContent = `${won(s.totalSellKrw || 0)}원`;

    // 해외주식 250만원 비과세 트래커 렌더링
    const tax = s.taxTracker;
    if (tax && $("taxAnnualPnlUsd")) {
      const pnlUsd = tax.annualStockPnlUsd || 0;
      const pnlKrw = tax.annualStockPnlKrw || 0;
      const remLimit = tax.remainingDeductionKrw != null ? tax.remainingDeductionKrw : 2500000;
      const estTax = tax.estimatedTaxKrw || 0;
      const pctVal = Math.min(100.0, Number(tax.usagePct || 0));

      $("taxAnnualPnlUsd").innerHTML = `<span class="${cls(pnlUsd)}">${pnlUsd >= 0 ? '+' : ''}$${Number(pnlUsd).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2})}</span>`;
      $("taxAnnualPnlKrw").innerHTML = `<span class="${cls(pnlKrw)}">${pnlKrw >= 0 ? '+' : ''}${won(pnlKrw)}원</span>`;
      $("taxRemainingLimit").textContent = `${won(remLimit)}원`;
      $("taxEstimatedAmount").innerHTML = estTax > 0 
        ? `<span class="down" style="color:var(--down); font-weight:700;">${won(estTax)}원</span>` 
        : `<span class="muted">0원 (전액 비과세)</span>`;
      $("taxFxInfo").textContent = `기준환율: ${Number(tax.fxRate || 1380).toFixed(1)}원/$`;
      $("taxUsagePct").textContent = `${pctVal.toFixed(1)}% (${won(tax.usedDeductionKrw || 0)}원 / ${won(tax.deductionLimitKrw || 2500000)}원)`;
      
      const bar = $("taxProgressBar");
      if (bar) {
        bar.style.width = `${pctVal}%`;
        if (pctVal >= 100) {
          bar.style.background = "linear-gradient(90deg, #f59e0b, #ef4444)";
        } else {
          bar.style.background = "linear-gradient(90deg, #3b82f6, #10b981)";
        }
      }
    }

    // 코인별 요약 테이블
    const coinBody = $("coinSummaryBody");
    if (coinBody) {
      const byCoin = s.byCoin || [];
      if (!byCoin.length) {
        coinBody.innerHTML = `<tr><td colspan="5" class="empty">체결된 매매 내역이 없습니다.</td></tr>`;
      } else {
        coinBody.innerHTML = byCoin.map(c => {
          const pnl = c.realizedPnlKrw || 0;
          const isUsd = c.currency === "USD";
          const pnlStr = isUsd 
            ? `${pnl >= 0 ? '+' : ''}$${Number(pnl).toFixed(2)} <span class="muted small" style="font-size:0.75rem;">(약 ${pnl >= 0 ? '+' : ''}${won(c.realizedPnlKrwConverted || 0)}원)</span>` 
            : `${pnl >= 0 ? '+' : ''}${won(pnl)}원`;
          return `
            <tr>
              <td><b>${c.coinName || c.coin}</b> <span class="muted small">(${c.coin})</span></td>
              <td>${c.totalTrades || 0}회</td>
              <td>${c.winningTrades || 0}회</td>
              <td class="${(c.winRatePct || 0) >= 50 ? 'up' : ''}">${(c.winRatePct || 0).toFixed(1)}%</td>
              <td class="${cls(pnl)}">${pnlStr}</td>
            </tr>
          `;
        }).join("");
      }
    }

    // 코인 필터 옵션 채우기
    const filterCoin = $("tradeFilterCoin");
    if (filterCoin && filterCoin.options.length <= 1 && COINS.length) {
      COINS.forEach(c => {
        const opt = document.createElement("option");
        opt.value = c.code;
        opt.textContent = `${c.name} (${c.code})`;
        filterCoin.appendChild(opt);
      });
    }

    renderTradeRecords();
    renderHomeSummary();
    renderHomeRecent();
    if ($("panel-trades") && !$("panel-trades").classList.contains("hidden")) renderCalendar();
  } catch (e) {
    console.error("매매 일지 조회 실패:", e);
  }
}

// 체결사유에서 AI 설명 본문을 잘라낸다.
//
// 저장된 사유는 이렇게 길다:
//   무한매수 27/40회차 매수 (평단 대비 +0.76%) [AI 1.0x 배수: RSI 46.9 및
//   MACD 음수권 회복 흐름의 단기 기술적 반등 국면으로, 표준 1.0배 매수
//   유지 및 빠른 현금화를 위한 목표 익절률 7.5% 설정]
//
// 일지 표에서는 '[AI 1.0x 배수]' 까지만 보여준다. 한 줄에 열이 10개라
// 설명 본문이 들어가면 나머지 숫자를 못 읽는다. 원문은 지우지 않는다 —
// 장부에 그대로 남고, 칸에 마우스를 올리면 전문이 뜨고, CSV 에도 전문이
// 나간다. 봇 로그에도 남아 있다.
function shortReason(reason) {
  const r = String(reason || "");
  // '[AI 0.5x 배수: ...]' → '[AI 0.5x 배수]'  (콜론 뒤를 버린다)
  return r.replace(/\[(AI\s*[^\]:]*?)\s*:\s*[^\]]*\]/g, "[$1]");
}

function renderTradeRecords() {
  const host = $("tradesTableBody");
  if (!host) return;

  const fCoin = $("tradeFilterCoin") ? $("tradeFilterCoin").value : "ALL";
  const fAction = $("tradeFilterAction") ? $("tradeFilterAction").value : "ALL";
  const fMode = $("tradeFilterMode") ? $("tradeFilterMode").value : "ALL";

  const filtered = (RAW_TRADES_DATA.trades || []).filter(t => {
    if (fCoin !== "ALL" && t.coin !== fCoin) return false;
    if (fAction !== "ALL" && !t.action.startsWith(fAction)) return false;
    if (fMode !== "ALL" && t.mode !== fMode) return false;
    return true;
  });

  if (!filtered.length) {
    host.innerHTML = `<tr><td colspan="10" class="empty">조건에 맞는 체결 내역이 없습니다.</td></tr>`;
    return;
  }

  host.innerHTML = filtered.map(t => {
    const isBuy = t.action.includes("BUY");
    const isSell = t.action.includes("SELL");

    let actBadge = `<span class="badge">${escapeHtml(t.action || "")}</span>`;
    if (t.action === "BUY") actBadge = `<span class="badge" style="background:rgba(34,197,94,0.18); color:var(--up);">일반매수</span>`;
    else if (t.action === "BUY_CHUNK") actBadge = `<span class="badge" style="background:rgba(34,197,94,0.18); color:var(--up);">분할매수 (T=${t.turn || 1})</span>`;
    // VR 전략은 제거했지만 옛 장부에 기록이 남아 있을 수 있다.
    else if (t.action === "BUY_VR") actBadge = `<span class="badge" style="background:rgba(34,197,94,0.18); color:var(--up);">VR매수</span>`;
    else if (t.action === "SELL") actBadge = `<span class="badge" style="background:rgba(239,68,68,0.18); color:var(--down);">전량매도(익절)</span>`;
    else if (t.action === "SELL_QUARTER") actBadge = `<span class="badge" style="background:rgba(245,158,11,0.18); color:var(--warn);">쿼터방어(손절)</span>`;
    else if (t.action === "SELL_VR") actBadge = `<span class="badge" style="background:rgba(239,68,68,0.18); color:var(--down);">VR매도</span>`;

    const pnl = t.pnlKrw != null && isSell ? t.pnlKrw : null;
    const pnlPct = t.returnPct != null && isSell ? t.returnPct : null;
    const isUsd = t.currency === "USD" || t.broker === "namuh";
    const fmtPrice = isUsd ? `$${Number(t.price||0).toFixed(2)}` : `${won(t.price)}원`;
    const fmtUnits = isUsd ? `${Math.round(t.units||0)}주` : Number(t.units||0).toFixed(8);
    const fmtAmt = isUsd ? `$${Number(t.amountKrw||0).toFixed(2)}` : `${won(t.amountKrw)}원`;
    const fmtPnlVal = pnl != null ? (isUsd ? `${pnl >= 0 ? '+' : ''}$${Number(pnl).toFixed(2)}` : `${pnl >= 0 ? '+' : ''}${won(pnl)}원`) : '-';

    return `
      <tr>
        <td class="muted small">${escapeHtml(t.time || "")}</td>
        <td><b>${escapeHtml(t.coinName || t.coin || "")}</b> <span class="muted small">(${escapeHtml(t.coin || "")})</span></td>
        <td><span class="badge ${t.mode === 'LIVE' ? 'badge-live' : 'badge-paper'}">${t.mode}</span></td>
        <td>${actBadge}</td>
        <td>${fmtPrice}</td>
        <td>${fmtUnits}</td>
        <td>${fmtAmt}</td>
        <td class="${pnl != null ? cls(pnl) : ''}">${fmtPnlVal}</td>
        <td class="${pnlPct != null ? cls(pnlPct) : ''}">${pnlPct != null ? pct(pnlPct) : '-'}</td>
        <td class="reason" title="${escapeHtml(t.reason || '')}">${escapeHtml(shortReason(t.reason)) || '-'}</td>
      </tr>
    `;
  }).join("");
}

function exportTradesToCsv() {
  const trades = RAW_TRADES_DATA.trades || [];
  if (!trades.length) return alert("내보낼 체결 내역이 없습니다.");

  const headers = ["체결시각", "종목", "종목명", "봇ID", "모드", "주문구분", "회차", "체결단가", "체결수량", "체결금액", "실현손익", "수익률(%)", "체결사유"];
  const rows = trades.map(t => [
    `"${t.time || ''}"`,
    `"${t.coin || ''}"`,
    `"${t.coinName || ''}"`,
    `"${t.botId || ''}"`,
    `"${t.mode || ''}"`,
    `"${t.action || ''}"`,
    t.turn || 0,
    t.price || 0,
    Number(t.units || 0).toFixed(4),
    t.amountKrw || 0,
    t.pnlKrw || 0,
    t.returnPct || 0,
    `"${(t.reason || '').replace(/"/g, '""')}"`
  ]);

  const csvContent = "\uFEFF" + [headers.join(","), ...rows.map(r => r.join(","))].join("\r\n");
  const blob = new Blob([csvContent], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const now = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, "");
  a.href = url;
  a.download = `namuh_bot_trade_journal_${now}.csv`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

// ───────── 부팅 ─────────

async function boot() {
  if (started) return;
  started = true;

  const meta = await api("/api/coins");
  COINS = meta.coins; INTERVALS = meta.intervals;
  const coinOpts = COINS.map(c => `<option value="${escapeHtml(c.code)}">${escapeHtml(c.name)} (${escapeHtml(c.code)})</option>`).join("");
  const ivOpts = INTERVALS.map(i => `<option value="${i}"${i === "24h" ? " selected" : ""}>${i}</option>`).join("");
  $("botCoin").innerHTML = coinOpts;
  $("botInterval").innerHTML = ivOpts;

  ENTRY_RULES = meta.entryRules || [];
  renderEntryRules("botRules", "bp_");
  renderParams("botParams", "bp_");

  // 전략 선택기 UI 바인딩
  if ($("botStrategyType")) {
    $("botStrategyType").onchange = toggleStrategyUI;
    if ($("bp_locMode")) $("bp_locMode").onchange = renderLocModeHint;
  }
  toggleStrategyUI();
  // 매매 일지 바인딩
  if ($("refreshTradesBtn")) $("refreshTradesBtn").onclick = loadTradeHistory;
  if ($("exportTradesCsvBtn")) $("exportTradesCsvBtn").onclick = exportTradesToCsv;
  if ($("tradeFilterCoin")) $("tradeFilterCoin").onchange = renderTradeRecords;
  if ($("tradeFilterAction")) $("tradeFilterAction").onchange = renderTradeRecords;

  $("deployBtn").onclick = deployBot;
  $("deploySimBtn")?.addEventListener("click", deploySim);
  $("calPrev")?.addEventListener("click", () => calMove(-1));
  $("calNext")?.addEventListener("click", () => calMove(1));
  $("calToday")?.addEventListener("click", () => calMove(0));
  $("calCoin")?.addEventListener("change", (e) => { calState.coin = e.target.value; renderCalendar(); });
  // 종목 · 설정을 바꾸면 지난 결과를 지운다 (다른 설정의 성적으로 오해하지 않게)
  $("panel-bots")?.querySelector("#deployCard")?.addEventListener("change", (e) => {
    if (e.target.id !== "deploySimBtn" && $("deploySimBox")) $("deploySimBox").innerHTML = "";
  });
  $("openDeployBtn").onclick = () => showDeploy($("deployCard").classList.contains("hidden"));
  $("closeDeployBtn").onclick = () => showDeploy(false);
  $("goPerfBtn").onclick = () => document.querySelector('.tab[data-panel="panel-trades"]').click();
  $("stopAllBtn").onclick = async () => {
    // 무엇이 팔리는지 집계해서 보여준다.
    let bots = [];
    try { bots = (await api("/api/bot/list")).bots || []; } catch (e) { /* 아래서 일반 문구 */ }
    const live = bots.filter(b => b.isRunning && b.mode === "LIVE" && Number(b.units || 0) > 0);
    let msg;
    if (!bots.length) {
      msg = "가동 중인 봇이 없습니다. 계속하시겠습니까?";
    } else if (!live.length) {
      msg = `가동 중인 봇 ${bots.filter(b => b.isRunning).length}대를 정지합니다.\n`
          + "실전 포지션이 없어 실제 주문은 나가지 않습니다.\n\n계속하시겠습니까?";
    } else {
      const total = live.reduce((s, b) => s + Number(b.currentPrice || 0) * Number(b.units || 0), 0);
      const pnl = live.reduce((s, b) => s + Number(b.unrealizedPnlKrw || 0), 0);
      msg = ["⚠️ 실전 포지션 " + live.length + "건을 시장가로 전량 매도합니다.", ""]
        .concat(live.map(b => `  · ${b.coin} ${Number(b.units).toFixed(8)} `
                            + `(평가 ${won(Number(b.currentPrice || 0) * Number(b.units || 0))}원, `
                            + `${Number(b.unrealizedPnlKrw || 0) >= 0 ? "+" : ""}${won(b.unrealizedPnlKrw)}원)`))
        .concat(["", `합계 평가 ${won(total)}원 · 손익 ${pnl >= 0 ? "+" : ""}${won(pnl)}원`,
                 "", "되돌릴 수 없습니다. 계속하시겠습니까?"]).join("\n");
    }
    if (!confirm(msg)) return;
    // 전체 정지는 여러 종목을 한꺼번에 판다. 개별 삭제와 같은 기준으로,
    // 실전 포지션이 하나라도 있으면 타이핑을 요구한다.
    if (live.length) {
      const typed = prompt(
        `⚠️ 실전 포지션 ${live.length}건(${live.map(b => b.coin).join(", ")})을 전부 시장가로 팝니다.\n\n` +
        `되돌릴 수 없습니다. 진행하려면 전체정지 를 입력하세요.`, "");
      if (typed === null) return;
      if (String(typed).trim().replace(/\s/g, "") !== "전체정지") {
        alert("입력이 달라 중단했습니다. 아무것도 팔지 않았습니다.");
        return;
      }
    }
    try {
      const r = await api("/api/bot/stop_all", { method: "POST" });
      await loadBots(); await loadTradeHistory();
      // 장이 닫혀 팔 수 없는 봇은 정지하지 않고 남겼다 — 사실을 알린다
      if (r?.skipped?.length) alert(`${r.stoppedCount}개를 정지했습니다.\n\n팔 수 없어 정지하지 않은 봇:\n` + r.skipped.join("\n"));
    }
    catch (e) { alert(e.message); }
  };
  if ($("testKeyBtn")) $("testKeyBtn").onclick = () => keyAction(false);
  if ($("saveKeyBtn")) $("saveKeyBtn").onclick = () => keyAction(true);
  if ($("copyIpBtn")) $("copyIpBtn").onclick = () => {
    const ip = $("egressIp").textContent.trim();
    if (!/^\d{1,3}(\.\d{1,3}){3}$/.test(ip)) return alert("등록할 IP 를 아직 확인하지 못했습니다.");
    navigator.clipboard.writeText(ip).then(() => alert(`IP ${ip} 복사 완료`))
      .catch(() => prompt("아래 IP 를 복사해 등록하세요:", ip));
  };

  // 나무증권 UI 및 키 바인딩
  if ($("btnMarketCrypto")) $("btnMarketCrypto").onclick = () => setMarket("crypto");
  if ($("btnMarketStock")) $("btnMarketStock").onclick = () => setMarket("stock");
  if ($("testNamuhKeyBtn")) $("testNamuhKeyBtn").onclick = () => namuhKeyAction(false);
  if ($("saveNamuhKeyBtn")) $("saveNamuhKeyBtn").onclick = () => namuhKeyAction(true);
  if ($("clearNamuhKeyBtn")) $("clearNamuhKeyBtn").onclick = clearNamuhKey;

  try {
    const sData = await api("/api/namuh/stocks");
    if (sData && sData.stocks) {
      STOCKS = sData.stocks.map(s => ({ code: s.code, name: s.name }));
    }
  } catch (e) {
    // 목록을 못 받으면 비워 둔다. 오래된 목록을 보여주면 서버가 거부하는
    // 종목을 고르게 되거나, 고를 수 있는 종목이 숨는다.
    STOCKS = [];
    console.warn("나무증권 종목 조회 실패:", e);
  }
  if (currentMarket === "stock") setMarket("stock");
  $("tabs").querySelectorAll(".tab").forEach(tab => tab.onclick = () => {
    $("tabs").querySelectorAll(".tab").forEach(t => t.classList.remove("active"));
    tab.classList.add("active");
    document.querySelectorAll(".panel").forEach(p => p.classList.add("hidden"));
    $(tab.dataset.panel).classList.remove("hidden");
    if (tab.dataset.panel === "panel-trades") { loadTradeHistory(); loadPerfTables(); }
    if (tab.dataset.panel === "panel-muma") loadMuma();
    if (tab.dataset.panel === "panel-pead") loadPead();
    if (tab.dataset.panel === "panel-account") { loadNamuhAccount(); }
  });

  if ($("refreshMumaBtn")) $("refreshMumaBtn").onclick = () => loadMuma();
  if ($("refreshPeadBtn")) $("refreshPeadBtn").onclick = () => loadPead();
  if ($("peadScanBtn")) $("peadScanBtn").onclick = () => triggerPeadScan();
  if ($("savePeadParamsBtn")) $("savePeadParamsBtn").onclick = () => savePeadParams();
  if ($("peadEnabled")) $("peadEnabled").onchange = async (e) => {
    try {
      renderPead(await api("/api/namuh/pead/enable", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ on: e.target.checked }),
      }));
    } catch (err) { setAlert($("peadAlert"), `켜기/끄기 실패: ${err.message}`, "error"); loadPead(); }
  };
  if ($("usMarketPill")) $("usMarketPill").onclick = () => loadUsMarketStatus();
  if ($("namuhPill")) { $("namuhPill").style.cursor = "pointer"; $("namuhPill").onclick = openConnDlg; }
  if ($("connCheck")) $("connCheck").onclick = runPreflightNow;
  if ($("macroGearPill")) $("macroGearPill").onclick = () => loadMacroRegime();

  $("healthRefresh")?.addEventListener("click", (e) => { e.preventDefault(); loadHealth(true); });
  loadHealth(false);
  await Promise.allSettled([loadPrices(), loadBots(), loadTradeHistory(), loadNamuhAccount(), loadNamuhConn(), loadUsMarketStatus(), loadMacroRegime()]);
  timers.push(
    setInterval(loadPrices, 10000),
    setInterval(loadBots, 8000),
    setInterval(loadTradeHistory, 10000),
    setInterval(loadNamuhAccount, 120000),   // 잔고는 자주 안 바뀐다 · 호출 건수 절약
    setInterval(loadNamuhConn, 15000),       // 연결 상태 — 새 NH 호출 없이 기록만 읽는다
    setInterval(loadUsMarketStatus, 15000),
    setInterval(loadMacroRegime, 30000),
    setInterval(() => loadHealth(false), 600000),
    setInterval(renderFreshness, 1000),
    setInterval(() => { if (!$("panel-muma").classList.contains("hidden")) loadMuma(); }, 30000),
    setInterval(() => { if (!$("panel-trades").classList.contains("hidden")) loadPerfTables(); }, 30000),
    setInterval(() => { if ($("panel-pead") && !$("panel-pead").classList.contains("hidden")) loadPead(); }, 12000),
  );

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && started) { loadPrices(); loadBots(); loadTradeHistory(); loadUsMarketStatus(); loadMacroRegime(); }
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  $("sdSave")?.addEventListener("click", saveSettings);
  $("sdCompare")?.addEventListener("click", compareSettings);
  $("authForm").addEventListener("submit", handleLogin);
  $("authPassword").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); handleLogin(e); } });
  if ($("togglePwBtn")) {
    $("togglePwBtn").onclick = () => {
      const pw = $("authPassword");
      if (pw.type === "password") {
        pw.type = "text";
        $("togglePwBtn").textContent = "🙈";
      } else {
        pw.type = "password";
        $("togglePwBtn").textContent = "👁️";
      }
    };
  }
  $("logoutBtn").onclick = async () => {
    try { await fetch("/api/auth/logout", { method: "POST", headers: CSRF_HEADER }); } catch (_) {}
    location.reload();
  };
  try {
    const st = await (await fetch("/api/auth/status")).json();
    if (!st.configured) return showGate("not_configured");
    if (st.authenticated) {
      $("authGate").classList.add("hidden");
      $("app").classList.remove("hidden");
      return boot();
    }
    showGate();
    if (st.lockedForSeconds > 0)
      setAlert($("authError"), `로그인 시도가 너무 많습니다. ${Math.ceil(st.lockedForSeconds / 60)}분 후 다시 시도하세요.`);
  } catch (e) {
    showGate();
    setAlert($("authError"), "서버에 연결할 수 없습니다.");
  }
});
