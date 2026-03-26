(function () {
  const refreshSeconds = Number(window.__DASHBOARD_REFRESH_SECONDS__ || 8);
  let latestSnapshot = window.__DASHBOARD_INITIAL__ || {};

  function text(elementId, value) {
    const el = document.getElementById(elementId);
    if (!el) return;
    el.textContent = value == null ? "-" : String(value);
  }

  function escapeHtml(value) {
    return String(value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function renderSimpleList(listId, rows, formatter) {
    const container = document.getElementById(listId);
    if (!container) return;
    if (!Array.isArray(rows) || rows.length === 0) {
      container.innerHTML = '<li class="empty">暂无数据</li>';
      return;
    }
    container.innerHTML = rows.map(formatter).join("");
  }

  function renderCases(rows) {
    const tbody = document.getElementById("case-queue-body");
    if (!tbody) return;
    if (!Array.isArray(rows) || rows.length === 0) {
      tbody.innerHTML = '<tr><td class="empty" colspan="7">暂无可操作案件</td></tr>';
      return;
    }
    tbody.innerHTML = rows
      .map(function (item) {
        const missing = Array.isArray(item.missing_materials) && item.missing_materials.length > 0
          ? item.missing_materials.map(escapeHtml).join(", ")
          : "-";
        return (
          "<tr>" +
          '<td><a href="/cases/' + encodeURIComponent(item.case_id) + '">' + escapeHtml(item.case_id) + "</a></td>" +
          "<td>" + escapeHtml(item.status) + "</td>" +
          "<td>" + escapeHtml(item.carrier_code || "-") + "</td>" +
          "<td>" + missing + "</td>" +
          "<td>" + escapeHtml(item.payment_status || "-") + "</td>" +
          "<td>" + escapeHtml(item.delivery_status || "-") + "</td>" +
          "<td>" + escapeHtml(item.updated_ago || "-") + "</td>" +
          "</tr>"
        );
      })
      .join("");
  }

  function renderWorkers(rows) {
    const tbody = document.getElementById("worker-status-body");
    if (!tbody) return;
    if (!Array.isArray(rows) || rows.length === 0) {
      tbody.innerHTML = '<tr><td class="empty" colspan="7">暂无工作器心跳</td></tr>';
      return;
    }
    tbody.innerHTML = rows
      .map(function (item) {
        const levelClass = "level-" + escapeHtml(item.level || "muted");
        const errorHint = item.last_error_summary
          ? ' title="' + escapeHtml(item.last_error_summary) + '"'
          : "";
        return (
          "<tr>" +
          "<td>" + escapeHtml(item.worker_type || item.worker_key) + "</td>" +
          '<td class="' + levelClass + '"' + errorHint + ">" + escapeHtml(item.freshness) + "</td>" +
          "<td>" + escapeHtml(item.current_stage || "-") + "</td>" +
          "<td>" + escapeHtml(item.last_seen_ago || "-") + "</td>" +
          "<td>" + escapeHtml(item.last_success_ago || "-") + "</td>" +
          "<td>" + escapeHtml(item.backlog_count) + "</td>" +
          "<td>" + escapeHtml(item.processed_count) + "</td>" +
          "</tr>"
        );
      })
      .join("");
  }

  function render(snapshot) {
    const metrics = snapshot.metrics || {};
    text("metric-open-cases", metrics.open_cases || 0);
    text("metric-ocr-backlog", metrics.ocr_backlog || 0);
    text("metric-mail-unmatched", metrics.mail_unmatched || 0);
    text("metric-needs-review", metrics.needs_review || 0);
    text("generatedAt", "数据更新时间：" + (snapshot.generated_at || "--"));

    renderSimpleList("bottleneck-list", snapshot.bottlenecks || [], function (item) {
      const level = "level-" + escapeHtml(item.level || "muted");
      return (
        '<li><div class="item-title ' + level + '">' +
        escapeHtml(item.title || "未命名") +
        "</div><div class=\"item-detail\">" +
        escapeHtml(item.detail || "") +
        "</div></li>"
      );
    });

    renderSimpleList("signal-list", snapshot.intervention_signals || [], function (item) {
      const level = "level-" + escapeHtml(item.level || "muted");
      return (
        '<li><div class="item-title ' + level + '">' +
        escapeHtml(item.label || "未命名信号") +
        "： " +
        escapeHtml(item.value) +
        "</div></li>"
      );
    });

    renderCases(snapshot.case_queue || []);
    renderWorkers(snapshot.worker_status || []);
  }

  async function refresh() {
    try {
      const response = await fetch("/api/dashboard", { cache: "no-store" });
      if (!response.ok) return;
      latestSnapshot = await response.json();
      render(latestSnapshot);
    } catch (error) {
      console.error("dashboard refresh failed", error);
    }
  }

  render(latestSnapshot);
  window.setInterval(refresh, refreshSeconds * 1000);
})();
