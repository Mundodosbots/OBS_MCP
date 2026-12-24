// Painel: troca sozinho os trechos ao vivo, pede confirmação, copia texto e busca a imagem da saída.
(function () {
  "use strict";

  function refresh(block) {
    if (document.hidden || block.dataset.busy) return;
    block.dataset.busy = "1";
    fetch(block.dataset.refresh, { credentials: "same-origin" })
      .then(function (answer) {
        if (answer.redirected) { window.location.reload(); return null; }  // a sessão acabou
        return answer.ok ? answer.text() : null;
      })
      .then(function (html) {
        if (html === null || html === block.lastHtml) return;
        var before = block.querySelector("details");
        block.innerHTML = html;
        block.lastHtml = html;
        var after = block.querySelector("details");
        if (before && after) after.open = before.open;  // aberto ou fechado, como a pessoa deixou
      })
      .catch(function () { /* rede instável: tenta de novo no próximo ciclo */ })
      .finally(function () { delete block.dataset.busy; });
  }

  document.querySelectorAll("[data-refresh]").forEach(function (block) {
    setInterval(function () { refresh(block); }, Number(block.dataset.interval));
  });

  document.addEventListener("submit", function (ev) {
    var question = ev.target.dataset.confirm;
    if (question && !window.confirm(question)) { ev.preventDefault(); return; }
    var button = ev.submitter;
    // depois do envio, senão o valor do próprio botão não iria junto
    if (button) setTimeout(function () { button.disabled = true; }, 0);
  }, true);

  // Voltar pelo navegador traz a página guardada, com o botão ainda desligado e dados velhos.
  window.addEventListener("pageshow", function (ev) { if (ev.persisted) window.location.reload(); });

  function copy(button) {
    var target = document.querySelector(button.dataset.copy);
    if (navigator.clipboard) {
      navigator.clipboard.writeText(target.textContent.trim()).then(function () { button.textContent = "Copiado!"; });
      return;
    }
    // sem https (endereço da rede local) o navegador não tem a área de transferência nova
    window.getSelection().selectAllChildren(target);
    button.textContent = document.execCommand("copy") ? "Copiado!" : "Selecionado: use Ctrl+C";
  }

  function snapshot(button) {
    var image = document.querySelector("#snap"), note = document.querySelector("#snap-msg");
    button.disabled = true;
    note.textContent = "Capturando...";
    image.onload = function () { button.disabled = false; image.hidden = false; note.textContent = ""; };
    image.onerror = function () {
      button.disabled = false;
      image.hidden = true;
      note.textContent = "Não deu para capturar a imagem. O OBS está conectado?";
    };
    image.src = "/painel/snapshot.jpg?t=" + Date.now();
  }

  document.addEventListener("click", function (ev) {
    var button = ev.target.closest("button");
    if (!button) return;
    if (button.dataset.copy) copy(button);
    if ("snapshot" in button.dataset) snapshot(button);
    if ("toggleNav" in button.dataset) document.querySelector(".nav").classList.toggle("open");
  });
})();
