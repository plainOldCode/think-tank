/* 정체 배지 (DKSH M8XW3NR8-DKSH) — 보드 헤더에 열린 정체 수. 자기완결. */
(function () {
  function refresh() {
    var el = document.getElementById("stallbadge");
    if (!el) return;
    fetch("/stalls")
      .then(function (r) { return r.ok ? r.json() : { items: [] }; })
      .then(function (d) {
        var items = (d && d.items) || [];
        el.style.display = items.length ? "" : "none";
        el.textContent = "⚠ 정체 " + items.length;
        el.title = items.map(function (s) {
          return "[" + s.rule + "] " + s.issue_id + " " + s.elapsed_min + "분 — " + s.diagnosis;
        }).join("\n") + (items.length ? "\n\n자세히: tt stalls" : "");
      })
      .catch(function () { el.style.display = "none"; });
  }
  refresh();
  setInterval(refresh, 60000);
  window.ttStallRefresh = refresh;
})();
