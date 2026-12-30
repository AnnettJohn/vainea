/* Ein Tipp auf einen State wechselt die Farbbühne und Akzentfarbe. Ein zweiter Tipp
   hebt die Auswahl wieder auf, denn die Angabe ist freiwillig. Ohne
   JavaScript funktioniert das Formular genauso. */
(function () {
  var hero = document.querySelector("[data-presale-hero]");
  if (!hero) return;
  var radios = hero.querySelectorAll('input[name="state"]');
  var current = hero.querySelector('input[name="state"]:checked');

  radios.forEach(function (radio) {
    radio.addEventListener("click", function () {
      if (radio === current) {
        radio.checked = false;
        current = null;
        return;
      }
      current = radio;
      hero.style.setProperty("--accent", radio.dataset.hex);
      hero.dataset.state = radio.value;
      hero.querySelectorAll("[data-slide]").forEach(function (slide) {
        slide.classList.toggle("is-active", slide.dataset.slide === radio.value);
      });
    });
  });
})();
