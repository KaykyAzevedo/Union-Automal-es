(function () {
  var PUBLISH_CONFIRM = "Isso vai publicar de verdade no @union_veiculos";

  function classBase(el) {
    if (el.classList.contains("zip-status")) return "zip-status";
    return "ig-row-status";
  }

  function clear(el) {
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function show(el, kind, content) {
    if (!el) return;
    el.hidden = false;
    el.className = classBase(el) + (kind ? " is-" + kind : "");
    clear(el);
    if (typeof content === "string") el.textContent = content;
    else if (content) el.appendChild(content);
  }

  function link(href, label) {
    var a = document.createElement("a");
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener";
    a.textContent = label;
    return a;
  }

  function https(url) {
    return typeof url === "string" && url.indexOf("https://") === 0;
  }

  function paintMark(kind, permalink) {
    var root = document.getElementById("post-mark");
    if (!root) return;
    var input = root.querySelector('input[value="' + kind + '"]');
    if (input) {
      var btn = input.parentElement.querySelector("button");
      if (btn) {
        btn.classList.remove("btn-warn");
        btn.classList.add("btn-success");
        btn.setAttribute("aria-pressed", "true");
        btn.textContent = kind === "story" ? "✓ Stories postado" : "✓ Feed postado";
      }
    }
    if (!https(permalink)) return;
    var box = root.querySelector(".post-mark-links");
    if (!box) {
      box = document.createElement("p");
      box.className = "post-mark-links";
      (root.querySelector("div") || root).appendChild(box);
    }
    if (document.getElementById("ig-link-" + kind)) return;
    var a = link(permalink, kind === "story" ? "Ver story no Instagram" : "Ver feed no Instagram");
    a.id = "ig-link-" + kind;
    box.appendChild(a);
  }

  function paintRow(button) {
    var actions = button.closest(".car-actions");
    if (!actions) return;
    var form = actions.querySelector('form[action*="/postado"]');
    if (!form) return;
    var span = document.createElement("span");
    span.className = "btn btn-success btn-sm is-marked";
    span.setAttribute("aria-disabled", "true");
    span.textContent = "✓ Postado";
    form.replaceWith(span);
  }

  function detailOf(data) {
    if (!data) return "Não foi possível publicar.";
    var detail = data.detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail)) {
      var text = detail.map(function (item) {
        return item && item.msg ? item.msg : "";
      }).filter(Boolean).join(" ");
      return text || "Não foi possível publicar.";
    }
    return "Não foi possível publicar.";
  }

  function finish(button, label) {
    button.disabled = false;
    button.classList.remove("is-loading");
    button.removeAttribute("aria-busy");
    button.textContent = label;
  }

  window.unionPublishIg = function (opts) {
    var button = opts.button;
    if (!button || button.disabled) return;
    var msg = opts.note ? opts.note + "\n\n" + PUBLISH_CONFIRM : PUBLISH_CONFIRM;
    if (!window.confirm(msg)) return;
    var label = button.textContent;
    button.disabled = true;
    button.classList.add("is-loading");
    button.setAttribute("aria-busy", "true");
    button.textContent = "Publicando…";
    show(opts.statusEl, "", "Publicando…");
    fetch(opts.url, {
      method: "POST",
      headers: {"Content-Type": "application/json", "Accept": "application/json"},
      credentials: "same-origin",
      body: JSON.stringify(opts.body || {})
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        return {ok: r.ok, status: r.status, data: data};
      });
    }).then(function (res) {
      finish(button, label);
      if (!res.ok) {
        var text = detailOf(res.data);
        if (res.status === 409 && https(res.data.permalink)) {
          var wrap = document.createElement("span");
          wrap.appendChild(document.createTextNode(text + " "));
          wrap.appendChild(link(res.data.permalink, "Abrir o post"));
          show(opts.statusEl, "error", wrap);
        } else {
          show(opts.statusEl, "error", text);
        }
        return;
      }
      if (opts.mode === "row") paintRow(button);
      else paintMark(opts.kind, res.data.permalink);
      if (https(res.data.permalink)) show(opts.statusEl, "ok", link(res.data.permalink, "Ver post no Instagram"));
      else show(opts.statusEl, "ok", "Publicado no Instagram.");
    }).catch(function () {
      finish(button, label);
      show(opts.statusEl, "error", "Não foi possível publicar. Sem resposta do servidor.");
    });
  };

  function bindRows() {
    document.querySelectorAll("[data-ig-publish]").forEach(function (button) {
      if (button.dataset.igBound) return;
      button.dataset.igBound = "1";
      button.addEventListener("click", function () {
        var actions = button.closest(".car-actions");
        window.unionPublishIg({
          url: "/instagram/publicar/" + button.getAttribute("data-car") + "/" + button.getAttribute("data-ig-publish"),
          kind: button.getAttribute("data-ig-publish"),
          mode: "row",
          button: button,
          statusEl: actions ? actions.querySelector("[data-ig-status]") : null,
          body: {}
        });
      });
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bindRows);
  else bindRows();
})();
