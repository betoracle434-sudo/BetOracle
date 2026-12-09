/* BetOracle: theme (dark/light), footer fix and winning-rate card, all in ONE file.
   Add to <head> of every page:  <script src="theme.js"></script> */
(function () {
  var CSS = ':root{--red:#e63b2e}' +
  ':root[data-theme=light]{color-scheme:light;--navy:#0b1e3f;--bg:#fff;--sf:#fff;--mut:#f1f3f7;--tx:#162036;--t2:#5f6b82;--bd:#e3e7ef;--bd2:#c3cbdd;--ok:#14733f;--okb:#e2f4ea;--no:#c0332a;--nob:#fde8e6;--gd:#1c4fa0;--gdb:#e6eefb;--wn:#7a5200;--wnb:#fff1cf;--chip:#0b1e3f;--me:rgba(230,59,46,.10);--bar:#14733f}' +
  ':root[data-theme=dark]{color-scheme:dark;--navy:#050505;--bg:#000;--sf:#0d0d0d;--mut:#1a1a1a;--tx:#f2f2f2;--t2:#9a9a9a;--bd:#262626;--bd2:#3a3a3a;--ok:#5fd49a;--okb:#0f2e22;--no:#ff7a70;--nob:#3a1412;--gd:#9cc0ff;--gdb:#13213f;--wn:#ffd479;--wnb:#33270a;--chip:#e63b2e;--me:rgba(230,59,46,.18);--bar:#5fd49a}' +
  'body{min-height:100dvh;display:flex;flex-direction:column;background:var(--bg);color:var(--tx)}' +
  'body main{flex:1;width:100%;display:flex;flex-direction:column}body main .clr{align-self:flex-start}' +
  'body main .ft{position:static;margin:auto -12px -40px;padding:14px 12px calc(88px + env(safe-area-inset-bottom));background:transparent;border-top:1px solid var(--bd)}' +
  '.gear{flex:0 0 auto;width:34px;height:34px;border:1px solid rgba(255,255,255,.35);border-radius:50%;display:inline-flex;align-items:center;justify-content:center;color:#fff}.gear svg{width:18px;height:18px}' +
  '.bo-wr{margin:10px 0 4px;padding:12px;display:flex;gap:14px;align-items:center;background:var(--sf);border:1px solid var(--bd);border-radius:14px}' +
  '.bo-wr .pc{flex:0 0 auto;font-size:30px;font-weight:800;letter-spacing:-1px;color:var(--ok)}' +
  '.bo-wr .tx{flex:1;min-width:0;font-size:14px}.bo-wr small{display:block;margin-top:2px;font-size:12px;color:var(--t2)}' +
  '.bo-wr .tr{height:6px;margin-top:6px;border-radius:3px;background:var(--nob);overflow:hidden}.bo-wr .tr i{display:block;height:100%;background:var(--ok);border-radius:3px}' +
  '.xh{text-align:center;margin:18px 0 14px}.xh img{width:64px;height:64px;border-radius:16px}.xh h1{margin:10px 0 2px;font-size:22px}.xh p{margin:0;color:var(--t2);font-size:14px}' +
  '.xc{margin:0 0 12px;padding:14px;background:var(--sf);border:1px solid var(--bd);border-radius:14px}.xc h2{margin:0 0 8px;font-size:16px}' +
  '.xl{display:block;margin:12px 0 4px;font-size:13px;color:var(--t2);font-weight:600}' +
  '.xw{position:relative}.xw button{position:absolute;right:6px;top:5px;height:36px;padding:0 10px;border:0;background:transparent;color:var(--t2);font-weight:600;cursor:pointer}' +
  '.xi{width:100%;height:46px;padding:0 14px;border:2px solid var(--bd2);border-radius:12px;background:var(--sf);color:var(--tx);font:inherit}.xi:focus{outline:none;border-color:var(--red)}' +
  '.xb{width:100%;height:48px;margin-top:14px;border:0;border-radius:24px;background:var(--red);color:#fff;font-weight:700;font-size:16px;cursor:pointer;transition:transform .12s}.xb:active{transform:scale(.97)}.xb:disabled{opacity:.6}' +
  '.xb.o{background:transparent;color:var(--tx);border:1px solid var(--bd2)}' +
  '.xs{display:flex;gap:4px;padding:3px;background:var(--mut);border-radius:20px}.xs button{flex:1;height:34px;border:0;border-radius:17px;background:transparent;color:var(--tx);font-weight:600;cursor:pointer}.xs button.on{background:var(--chip);color:#fff}' +
  '.xr{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 0;border-top:1px solid var(--bd)}.xr small{display:block;color:var(--t2);font-size:12px}' +
  '.xe{min-height:20px;margin-top:10px;color:var(--no);font-size:13px}' +
  '.xk{appearance:none;-webkit-appearance:none;flex:0 0 auto;width:46px;height:28px;border-radius:14px;background:var(--bd2);position:relative;cursor:pointer;transition:background .2s}' +
  '.xk::after{content:"";position:absolute;top:3px;left:3px;width:22px;height:22px;border-radius:50%;background:#fff;transition:transform .2s}.xk:checked{background:var(--red)}.xk:checked::after{transform:translateX(18px)}';

  var K = "bo_theme", r = document.documentElement, mq = matchMedia("(prefers-color-scheme:dark)");
  function pref() { try { return localStorage.getItem(K) || "system"; } catch (e) { return "system"; } }
  function apply() {
    var p = pref(), t = p === "system" ? (mq.matches ? "dark" : "light") : p;
    r.setAttribute("data-theme", t);
    document.querySelectorAll("meta[name=theme-color]").forEach(function (m) { m.remove(); });
    var m = document.createElement("meta"); m.name = "theme-color"; m.content = t === "dark" ? "#000000" : "#0b1e3f"; document.head.appendChild(m);
  }
  window.BO = { getTheme: pref, setTheme: function (p) { try { localStorage.setItem(K, p); } catch (e) {} apply(); } };
  (mq.addEventListener ? mq.addEventListener("change", apply) : mq.addListener(apply));
  var st = document.createElement("style"); st.textContent = CSS; document.head.appendChild(st);
  apply();
  var LOGO = "data:image/jpeg;base64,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";
  window.BO.logo = LOGO;

  /* Winning rate: read from the "record" your /api/matches already returns: {won,total,days?} */
  function wr(rec) {
    if (!rec || !rec.total) return;
    var anchor = document.getElementById("title") || document.querySelector(".xh");
    if (!anchor) return;
    var el = document.getElementById("bo-wr");
    if (!el) { el = document.createElement("div"); el.id = "bo-wr"; el.className = "bo-wr"; anchor.parentNode.insertBefore(el, document.getElementById("title") ? anchor : anchor.nextSibling); }
    var p = Math.round(rec.won * 100 / rec.total);
    el.innerHTML = '<div class="pc">' + p + '%</div><div class="tx"><b>' + rec.won + " of " + rec.total + ' picks won</b><small>' +
      (rec.days ? "Last " + rec.days + " days. " : "Track record. ") + 'Every pick is saved before kickoff and losses are shown.</small><div class="tr"><i style="width:' + p + '%"></i></div></div>';
  }
  var of = window.fetch;
  window.fetch = function (u) {
    var p = of.apply(this, arguments);
    if (/\/api\/matches/.test(String(u))) p.then(function (x) { return x.clone().json(); }).then(function (j) { wr(j.record); }).catch(function () {});
    return p;
  };

  document.addEventListener("DOMContentLoaded", function () {
    var lg = document.getElementById("logo"), fv = document.getElementById("fav");
    if (lg) lg.src = LOGO; if (fv) fv.href = LOGO;
    var b = document.querySelector(".bar");
    if (b && !/settings|auth/.test(location.pathname)) {
      var a = document.createElement("a"); a.className = "gear"; a.href = "settings.html"; a.setAttribute("aria-label", "Settings");
      a.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>';
      b.appendChild(a);
    }
    if (/auth/.test(location.pathname)) { /* show the track record on the sign up page too */
      var o = {}; new Intl.DateTimeFormat("en-CA", { timeZone: "Africa/Lagos", year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date()).forEach(function (x) { o[x.type] = x.value; });
      fetch("/api/matches?date=" + o.year + "-" + o.month + "-" + o.day).catch(function () {});
    }
  });
})();
