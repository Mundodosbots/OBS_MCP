/*
  Dados ao vivo das telas em HTML. O sistema põe este arquivo sozinho no começo de toda tela.
  O que cada atributo faz está em app/screens/guide.py, que é o que o agente lê antes de escrever uma tela.

  Pergunta ao sistema a cada 2 s, preenche a página e se recarrega quando há uma versão nova dela. Se o sistema parar,
  a página segue com os últimos dados.
*/
(() => {
  "use strict";
  const own = document.currentScript.dataset;
  const zone = own.fuso;
  const POLL_MS = 2000;
  const listeners = [];
  const lists = new WeakMap(), tickers = new WeakMap(), sizes = new WeakMap();
  let fitted = new WeakMap();
  let data = JSON.parse(document.getElementById("vivo-dados").textContent);
  let lastText = "", leaving = false;

  /* ------------------------------------------------------------------ som */
  // Sem "som" marcado na tela, nada nela toca: o áudio sairia pelo PC do OBS e poderia ir ao ar.
  if (!("som" in own)) {
    const media = HTMLMediaElement.prototype;
    const muted = Object.getOwnPropertyDescriptor(media, "muted");
    const autoplay = Object.getOwnPropertyDescriptor(media, "autoplay");
    const hush = (element) => { if (!muted.get.call(element)) muted.set.call(element, true); };
    const hushInside = (node) => {
      if (node instanceof HTMLMediaElement) hush(node);
      else if (node.querySelectorAll) node.querySelectorAll("video, audio").forEach(hush);
    };
    Object.defineProperty(media, "muted", { ...muted, set() { hush(this); } });
    Object.defineProperty(media, "autoplay", { ...autoplay, set(on) { hush(this); autoplay.set.call(this, on); } });
    const play = media.play;
    media.play = function () { hush(this); return play.call(this); };
    for (const name of ["play", "volumechange"]) addEventListener(name, (event) => hushInside(event.target), true);
    new MutationObserver((changes) => changes.forEach((change) => change.addedNodes.forEach(hushInside)))
      .observe(document, { childList: true, subtree: true });
    const output = Object.getOwnPropertyDescriptor(BaseAudioContext.prototype, "destination");
    const silent = new WeakMap();
    Object.defineProperty(AudioContext.prototype, "destination", { get() {
      if (!silent.has(this)) {
        const gain = this.createGain();
        gain.gain.value = 0;
        gain.connect(output.get.call(this));
        silent.set(this, gain);
      }
      return silent.get(this);
    } });
    if (window.speechSynthesis) speechSynthesis.speak = () => {};
  }

  /* ----------------------------------------------------- avisos de defeito */
  // Quem escreve a tela não vê o navegador do OBS: os erros vão para o sistema, que os mostra em ver_tela.
  const problems = new Set();
  const report = (text) => {
    text = String(text).slice(0, 300);
    if (problems.has(text) || problems.size >= 10) return;
    problems.add(text);
    fetch(`/defeito?tela=${own.tela}&v=${own.versao}`, { method: "POST", body: text }).catch(() => {});
  };
  addEventListener("error", (event) => {
    const broken = event.target;
    if (broken instanceof Element) report(`não carregou: ${broken.currentSrc || broken.src || broken.href || broken.tagName}`);
    else report(`${event.message} (linha ${event.lineno})`);
  }, true);
  addEventListener("unhandledrejection", (event) => report(`promessa sem tratamento: ${event.reason}`));
  document.addEventListener("securitypolicyviolation", (event) =>
    report(`bloqueado pela segurança (${event.effectiveDirective}): ${event.blockedURI}`));

  /* ------------------------------------------------------------- relógio */
  const WORDS = /\[([^\]]*)\]|YYYY|MMMM|MMM|MM|dddd|ddd|DD|HH|mm|ss|\b(?:YY|M|D|H)\b/g;  // [de] sai como está, sem os colchetes
  const parts = new Intl.DateTimeFormat("pt-BR", {
    timeZone: zone, hourCycle: "h23", weekday: "long", day: "2-digit", month: "long", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  const monthNumber = new Intl.DateTimeFormat("pt-BR", { timeZone: zone, month: "2-digit" });
  const formatted = (pattern, date = new Date()) => {
    const now = Object.fromEntries(parts.formatToParts(date).map((part) => [part.type, part.value]));
    const values = {
      YYYY: now.year, MMMM: now.month, MMM: now.month.slice(0, 3), MM: monthNumber.format(date), dddd: now.weekday,
      ddd: now.weekday.slice(0, 3), DD: now.day, HH: now.hour, mm: now.minute, ss: now.second,
      YY: now.year.slice(2), M: Number(monthNumber.format(date)), D: Number(now.day), H: Number(now.hour),
    };
    return pattern.replace(WORDS, (word, plain) => plain ?? values[word]);
  };
  const tick = () => {
    document.querySelectorAll("[data-relogio]").forEach((element) => put(element, formatted(element.dataset.relogio)));
    setTimeout(tick, 1000 - (Date.now() % 1000));
  };

  /* --------------------------------------------------------- preenchimento */
  // "programa.nome" procura nos dados; ".titulo", com o ponto na frente, no item da lista; "." é o próprio item.
  // Com "|" vale o primeiro que existir: "programa.nome | radio.nome".
  const read = (paths, item) => {
    for (const path of paths.split("|").map((text) => text.trim())) {
      let value = path.startsWith(".") ? item : data;
      for (const key of path.split(".")) if (key) value = value?.[key] ?? value?.[simple(key)];
      if (filled(value ?? "")) return value;
    }
    return "";
  };
  // O sistema guarda os nomes sem acento, espaço nem maiúscula ("Outros Produtos" vira outros_produtos): aqui valem os dois.
  const simple = (name) => name.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase()
    .replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  const filled = (value) => (Array.isArray(value) ? value.length > 0 : value !== "" && value !== false);
  const put = (element, text) => { if (element.textContent !== text) element.textContent = text; };
  const show = (element, on) => { if (element.hidden === on) element.hidden = !on; };
  const source = (element, address) => {
    if ((element.getAttribute("src") || "") !== address) address ? element.setAttribute("src", address) : element.removeAttribute("src");
    show(element, Boolean(address));
  };
  const qr = (text) => (text ? `/qr?d=${encodeURIComponent(text)}` : "");

  const written = new WeakMap();  // o texto que já estava no HTML: vale enquanto a frase (textos.x) não for escrita
  const BINDINGS = {
    "data-vivo": (element, path, item) => {
      if (!written.has(element)) written.set(element, path.includes("textos.") ? element.textContent : "");
      put(element, String(read(path, item)) || written.get(element));
    },
    "data-vivo-src": (element, path, item) => source(element, read(path, item)),
    "data-vivo-qr": (element, path, item) => source(element, qr(read(path, item))),
    "data-vivo-fundo": (element, path, item) => {
      const address = read(path, item);
      element.style.backgroundImage = address ? `url("${address}")` : "";
    },
    "data-vivo-barra": (element, path, item) => {
      const value = read(path, item);
      show(element, value !== "");
      element.style.width = `${Number(value) || 0}%`;
    },
    // ".atual:agora, .passou:velho" põe a classe depois dos dois-pontos quando o valor existe
    "data-vivo-classe": (element, rules, item) => rules.split(",").forEach((rule) => {
      const [path, name] = rule.split(":");
      element.classList.toggle(name.trim(), filled(read(path, item)));
    }),
    "data-se": (element, path, item) => show(element, filled(read(path, item))),
    "data-se-nao": (element, path, item) => show(element, !filled(read(path, item))),
    "data-letreiro": (element, path, item) => ticker(element, read(path, item) || []),
    "data-lista": (element, path, item) => list(element, read(path, item) || []),
  };
  const fill = (root, item) => {
    const scope = root === document ? null : root;
    for (const [name, work] of Object.entries(BINDINGS)) {
      const found = [...root.querySelectorAll(`[${name}]`)];
      if (scope?.matches(`[${name}]`)) found.unshift(root);
      for (const element of found) {
        // o que está dentro de um item de lista é preenchido com os dados dele, e não com os de fora
        const inside = element === root ? scope : element.closest("[data-item]");
        if (inside === scope) work(element, element.getAttribute(name), item);
      }
    }
  };

  /* --------------------------------------------------------- texto que cabe */
  // Diminui a letra até o texto caber no espaço dele. data-ajusta="28": nunca menor que 28 px.
  const adjust = (element) => {
    if (!sizes.has(element)) sizes.set(element, parseFloat(getComputedStyle(element).fontSize));
    const full = sizes.get(element), least = Number(element.dataset.ajusta) || full / 2;
    element.style.fontSize = "";
    for (let size = full; size > least && overflows(element);) {
      size = Math.max(size - Math.max(1, full / 40), least);
      element.style.fontSize = `${size}px`;
    }
  };
  const overflows = (element) => element.scrollWidth > element.clientWidth + 1
    || element.scrollHeight > element.clientHeight + 1 + spill(getComputedStyle(element));
  // Numa linha apertada (line-height: 1), a letra alta passa um pouco dela, e isso não é falta de espaço.
  const pen = document.createElement("canvas").getContext("2d");
  const spill = (style) => {
    pen.font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
    const { fontBoundingBoxAscent: up, fontBoundingBoxDescent: down } = pen.measureText("x");
    return Math.max(0, (up + down - parseFloat(style.lineHeight)) / 2) || 0;  // "normal" não é número, e nele nada passa
  };
  const adjustAll = (root = document) => root.querySelectorAll("[data-ajusta]").forEach((element) => {
    const key = [element.textContent, element.querySelectorAll("[hidden]").length, element.clientWidth].join("|");
    if (fitted.get(element) === key) return;  // nada mudou dentro dele
    fitted.set(element, key);
    adjust(element);
  });

  /* ------------------------------------------------------ lugar da câmera */
  // A câmera fica atrás da tela. Se o lugar dela está todo pintado, ninguém a vê, e quem escreveu a tela não percebe.
  const solid = ({ backgroundColor, backgroundImage }) => !/^rgba|\/|transparent/.test(backgroundColor)
    || (backgroundImage !== "none" && !/rgba|\/ 0|transparent/.test(backgroundImage));
  const checkWindows = () => document.querySelectorAll('meta[name="janela"]').forEach((meta) => {
    const [x, y, width, height] = meta.content.split(",").map(Number);
    const covers = [[.5, .5], [.15, .2], [.85, .2], [.15, .8], [.85, .8]].map(([across, down]) =>
      document.elementsFromPoint(x + across * width, y + down * height).find((element) => solid(getComputedStyle(element))));
    if (covers.every(Boolean)) report(`<${covers[0].localName}> está pintado por cima do lugar da câmera (${meta.content}), e ela não `
      + "vai aparecer: deixe ali um buraco, como em guia_das_telas");
  });

  /* ------------------------------------------------------------------ listas */
  const ENTRIES = {
    subir: [{ opacity: 0, transform: "translateY(24px)" }, { opacity: 1, transform: "none" }],
    lado: [{ opacity: 0, transform: "translateX(40px)" }, { opacity: 1, transform: "none" }],
    aparecer: [{ opacity: 0 }, { opacity: 1 }],
  };
  const list = (element, rows) => {
    let state = lists.get(element);
    if (!state) {
      const template = element.querySelector(":scope > template");
      if (!template) return report(`data-lista="${element.dataset.lista}" precisa de um <template> dentro`);
      state = { template, first: 0, shown: null };
      lists.set(element, state);
    }
    state.rows = Array.isArray(rows) ? rows.slice(Number(element.dataset.pular) || 0) : [];
    if (state.first >= state.rows.length) state.first = 0;
    draw(element, state);
    turnEvery(element, state);
  };
  const sizeOf = (element, rows) => Number(element.dataset.mostra) || rows.length;
  const visible = (element, state) => {
    const { rows } = state, size = sizeOf(element, rows);
    if (element.dataset.segue) {  // os que vêm depois dos que a outra lista está mostrando
      const other = document.getElementById(element.dataset.segue), leader = lists.get(other);
      if (!leader) return [];
      const taken = Math.min(sizeOf(other, leader.rows), rows.length);
      return Array.from({ length: Math.min(size, rows.length - taken) }, (_, n) => rows[(leader.first + taken + n) % rows.length]);
    }
    if (rows.length <= size) return rows;
    if (element.dataset.centro) {  // mantém à vista o item marcado, com um antes dele
      const marked = rows.findIndex((row) => filled(read(element.dataset.centro, row)));
      const start = Math.min(Math.max(marked - 1, 0), rows.length - size);
      return rows.slice(start, start + size);
    }
    return Array.from({ length: size }, (_, n) => rows[(state.first + n) % rows.length]);
  };
  const draw = (element, state) => {
    if (element.id) document.querySelectorAll(`[data-segue="${CSS.escape(element.id)}"]`).forEach((follower) => {
      if (lists.has(follower)) draw(follower, lists.get(follower));
    });
    const rows = visible(element, state), key = JSON.stringify(rows);
    if (key === state.shown) return;
    const entry = state.shown === null ? null : ENTRIES[element.dataset.animacao || "subir"];
    state.shown = key;
    element.querySelectorAll(":scope > [data-item]").forEach((old) => old.remove());
    rows.forEach((row, n) => {
      const made = state.template.content.cloneNode(true).firstElementChild;
      made.dataset.item = n;
      element.append(made);
      fill(made, row);
      adjustAll(made);
      if (entry) made.animate(entry, { duration: 600, delay: n * 90, easing: "cubic-bezier(.2,.8,.2,1)", fill: "backwards" });
    });
  };
  const turnEvery = (element, state) => {
    const size = sizeOf(element, state.rows);
    const seconds = Number(element.dataset.troca ?? data.troca_s) || 0;
    const wanted = state.rows.length > size && !element.dataset.centro && !element.dataset.segue ? seconds : 0;
    if (state.seconds === wanted) return;
    clearInterval(state.timer);
    state.seconds = wanted;
    if (wanted) state.timer = setInterval(() => {
      if (!element.isConnected) return clearInterval(state.timer);
      state.first = (state.first + size) % state.rows.length;
      draw(element, state);
    }, wanted * 1000);
  };

  /* ---------------------------------------------------------------- letreiro */
  // Anda sem emenda. Texto novo entra na volta seguinte, sem recomeçar o que está passando.
  const ticker = (element, rows) => {
    let state = tickers.get(element);
    if (!state) {
      element.style.overflow = "hidden";
      element.style.whiteSpace = "nowrap";
      state = { track: document.createElement("div") };
      state.track.style.cssText = "display:inline-flex;will-change:transform";
      element.replaceChildren(state.track);
      tickers.set(element, state);
    }
    state.wanted = rows.map((row) => String(row?.titulo ?? row?.nome ?? row)).filter(Boolean);
    if (!state.running) run(element, state);
  };
  const run = (element, state) => {
    if (!element.isConnected || !state.wanted.length || !element.clientWidth) {
      state.running = false;
      state.track.replaceChildren();
      return;
    }
    state.running = true;
    const key = JSON.stringify(state.wanted);
    if (key !== state.key || state.width !== element.clientWidth) {
      state.key = key;
      state.width = element.clientWidth;
      const group = () => {
        const made = document.createElement("span");
        made.style.cssText = "display:inline-flex;flex:none";
        for (const text of state.wanted) {
          const words = document.createElement("span"), mark = document.createElement("span");
          words.className = "letreiro-texto";
          words.textContent = text;
          mark.className = "letreiro-separador";
          mark.style.padding = "0 .9em";
          mark.textContent = element.dataset.separador || "•";
          made.append(words, mark);
        }
        return made;
      };
      state.track.replaceChildren(group());
      state.length = state.track.firstChild.offsetWidth;
      const copies = Math.ceil(element.clientWidth / Math.max(state.length, 1)) + 1;
      for (let n = 1; n < copies; n += 1) state.track.append(group());
    }
    const speed = Number(element.dataset.velocidade) || 110;
    const trip = state.track.animate([{ transform: "none" }, { transform: `translateX(${-state.length}px)` }],
      { duration: (1000 * state.length) / speed });
    trip.onfinish = () => run(element, state);
  };

  /* ------------------------------------------------------------- atualização */
  const apply = () => {
    fill(document, null);
    adjustAll();
    for (const work of listeners) call(work);
  };
  const call = (work) => {
    try {
      work(data);
    } catch (error) {
      report(`radio.aoMudar: ${error}`);
    }
  };
  const poll = async () => {
    try {
      const seen = document.hidden ? 0 : 1;
      const reply = await fetch(`/dados?tela=${own.tela}&v=${own.versao}&visivel=${seen}`, { cache: "no-store" });
      if (!reply.ok) return;
      const text = await reply.text();
      if (text === lastText) return;
      const fresh = JSON.parse(text);
      if (String(fresh.tela.versao) !== own.versao) return await renew();  // se não der agora, tenta na próxima volta
      lastText = text;
      data = fresh;
      apply();
    } catch {
      // o sistema está parado: continua com o que tem
    }
  };
  const renew = async () => {
    if (leaving || !(await fetch(location.pathname, { cache: "no-store" })).ok) return;
    leaving = true;
    location.replace(location.pathname);
  };
  const keepPolling = async () => {
    await poll();
    if (!leaving) setTimeout(keepPolling, POLL_MS);
  };
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });

  window.radio = {
    get dados() { return data; },
    aoMudar(work) { listeners.push(work); if (document.readyState !== "loading") call(work); },
    formato: formatted,
    qr,
  };
  addEventListener("DOMContentLoaded", () => {
    apply();
    tick();
    document.fonts.ready.then(() => {
      fitted = new WeakMap();  // a letra certa chegou: o que cabia pode não caber
      adjustAll();
    });
    keepPolling();
    setTimeout(checkWindows, 200);
  });
})();
