// The same first-run dialog is hosted by two different frontends. Limit the
// focus boundary to its actual lifetime; their close/skip handlers still own
// the transition to search or to the launch-mode chooser.
(() => {
  const box = document.getElementById("setup-screen") || document.getElementById("onboard");
  if (!box) return;
  const heading = box.querySelector("h1");
  const isOpen = () => box.isConnected && !box.hidden && !box.classList.contains("done");
  const tabbables = () => Array.from(box.querySelectorAll(
    'button:not(:disabled), input:not(:disabled), select:not(:disabled), [href], [tabindex="0"]'
  )).filter(el => el.tabIndex >= 0 && el.getClientRects().length && getComputedStyle(el).visibility !== "hidden");

  // The indexing card sits above the first-run dialog and is its only
  // external control. Include it without exposing the search UI underneath.
  const cancel = document.getElementById("idx-cancel");
  const liveCancel = () => cancel && !cancel.disabled && cancel.getClientRects().length;
  const enter = () => {
    if (isOpen() && !box.contains(document.activeElement) &&
        !(liveCancel() && document.activeElement === cancel)) heading.focus({preventScroll:true});
  };
  function contain(event) {
    if (!isOpen() || event.key !== "Tab" || event.ctrlKey || event.altKey || event.metaKey) return;
    const items = tabbables();
    if (liveCancel()) {
      items.push(cancel);
      const here = items.indexOf(document.activeElement);
      const next = here < 0 ? (event.shiftKey ? items.length - 1 : 0)
        : (here + (event.shiftKey ? -1 : 1) + items.length) % items.length;
      event.preventDefault();
      items[next].focus();
      return;
    }
    const first = items[0], last = items[items.length - 1];
    const current = document.activeElement;
    if (!first || !items.includes(current) || (event.shiftKey ? current === first : current === last)) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  }
  window.addEventListener("keydown", contain, true);
  document.addEventListener("focusin", enter, true);
  new MutationObserver(enter).observe(box, {attributes:true, attributeFilter:["hidden", "class"]});
  enter();
})();
