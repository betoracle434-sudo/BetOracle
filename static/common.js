/* BetOracle shared helpers. Load it at the END of <head> in index.html and match.html. */
(function () {
  var st = {};
  try { st = JSON.parse(localStorage.getItem("bo_settings") || "{}"); } catch (e) {}

  /* Time format from Settings: "14:45" -> "2:45 PM" when 12h is chosen */
  window.BO_T = function (t) {
    if (st.tf !== "12" || !/^\d{2}:\d{2}$/.test(t || "")) return t;
    var h = +t.slice(0, 2);
    return (h % 12 || 12) + ":" + t.slice(3) + (h < 12 ? " AM" : " PM");
  };
  /* Opening tab from Settings */
  window.BO_tab = function () {
    return ["all", "live", "scheduled", "finished"].indexOf(st.tab) >= 0 ? st.tab : "all";
  };

  var css = "html,body{overflow-x:hidden;max-width:100%}" +
    "body{padding-bottom:calc(58px + env(safe-area-inset-bottom))}" +
    ".mt{grid-template-columns:72px minmax(0,1fr) 22px!important}" +
    ".bofoot{position:fixed;left:0;right:0;bottom:0;z-index:4;padding:10px 12px calc(10px + env(safe-area-inset-bottom));" +
    "font-size:12px;line-height:1.35;color:var(--t2);text-align:center;background:var(--bg);border-top:1px solid var(--bd)}" +
    "@media (min-width:900px){.in,.tools,main,.db{max-width:900px!important}}";
  var s = document.createElement("style");
  s.textContent = css;
  document.head.appendChild(s);

  document.addEventListener("DOMContentLoaded", function () {
    var old = document.querySelectorAll(".ft");
    for (var i = 0; i < old.length; i++) old[i].remove();
    var f = document.createElement("footer");
    f.className = "bofoot";
    f.textContent = "Picks come from team form and head-to-head stats. No odds and no booking codes. Bet responsibly, 18+ only.";
    document.body.appendChild(f);
  });
})();
