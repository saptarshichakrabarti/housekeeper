// HTMX replaces the folder controls, so handle their clicks on the document.
document.addEventListener(
  'click',
  (event) => {
    const modal = () => document.getElementById('folder-browser');

    const openButton = event.target.closest('#control-pick-folder');
    if (openButton) {
      const box = modal();
      if (box) box.hidden = false; // reveal; HTMX (hx-get on the button) fills the body
      return;
    }

    const useButton = event.target.closest('.folder-use');
    if (useButton) {
      const input = document.getElementById('control-path');
      if (input && useButton.dataset.path) input.value = useButton.dataset.path;
      const box = modal();
      if (box) box.hidden = true;
      return;
    }

    if (event.target.closest('.folder-close')) {
      const box = modal();
      if (box) box.hidden = true;
      return;
    }

    // Click on the backdrop itself (not its panel) closes the modal.
    const box = modal();
    if (box && !box.hidden && event.target === box) box.hidden = true;
  },
  true,
);
