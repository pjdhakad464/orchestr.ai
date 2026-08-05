/* BrandIngest AI Builder — client-side wizard interactions */
(function () {
  "use strict";

  document.body.addEventListener("htmx:beforeRequest", function (evt) {
    var btn = evt.detail.elt;
    if (btn && btn.getAttribute("data-bi-step")) {
      updateStepIndicator(parseInt(btn.getAttribute("data-bi-step"), 10));
    }
  });

  document.body.addEventListener("htmx:afterSwap", function () {
    var workspace = document.getElementById("bi-workspace");
    if (workspace) {
      workspace.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  });

  function updateStepIndicator(activeStep) {
    document.querySelectorAll(".bi-step").forEach(function (s) {
      var step = parseInt(s.getAttribute("data-step"), 10);
      s.classList.remove("is-active", "is-done");
      if (step < activeStep) s.classList.add("is-done");
      else if (step === activeStep) s.classList.add("is-active");
    });
  }
})();
