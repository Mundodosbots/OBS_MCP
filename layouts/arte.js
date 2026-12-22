// Parte comum dos layouts: lê os campos da URL e recomeça a animação quando a arte sai do preview e vai ao ar.
// O OBS só mantém a página aberta enquanto ela aparece, então abrir a página já é começar a animação.
const fields = new URLSearchParams(location.search);
const field = (name) => (fields.get(name) || "").trim();

addEventListener("obsSourceActiveChanged", (event) => {
  if (!event.detail.active) return;
  document.body.classList.remove("go");
  void document.body.offsetWidth; // obriga o navegador a recomeçar as animações
  document.body.classList.add("go");
});
