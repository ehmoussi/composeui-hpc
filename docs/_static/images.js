// Open each image of a page in a popup, on a click, at its own size or shrunk to the window: in a
// table, the page shows it smaller. The wheel, + and -, or the buttons change its size, and a drag
// or the arrow keys move it. Escape, the close button or a click beside the image closes it. The
// link stays: a new tab opens the image alone.

/** The largest size of an image in the popup, in times its own size. */
const LARGEST_SCALE = 4;
/** How much a press on a button or a key changes the size. */
const SCALE_STEP = 1.5;
/** The part of the window that an image fills at most when it opens. */
const WINDOW_PART = 0.95;
/** How far a key moves the image, in parts of the window: right, then down. */
const MOVES = new Map([
  ["ArrowLeft", [-0.1, 0]],
  ["ArrowRight", [0.1, 0]],
  ["ArrowUp", [0, -0.1]],
  ["ArrowDown", [0, 0.1]],
  ["PageUp", [0, -0.9]],
  ["PageDown", [0, 0.9]],
]);

/**
 * Build the popup, and return the function that opens an image in it.
 * @returns {(image: HTMLImageElement) => void}
 */
function buildImagePopup() {
  const popup = document.createElement("dialog");
  popup.className = "image-popup";
  const view = document.createElement("div");
  view.className = "image-popup-view";
  // the focus goes to the view, not to the first button
  view.tabIndex = -1;
  view.autofocus = true;
  const shown = document.createElement("img");
  shown.draggable = false;
  view.append(shown);
  const buttons = document.createElement("div");
  buttons.className = "image-popup-buttons";
  popup.append(view, buttons);

  let naturalWidth = 1;
  let naturalHeight = 1;
  let openingScale = 1;
  let scale = 1;

  function fittingScale() {
    return Math.min(
      1,
      (window.innerWidth * WINDOW_PART) / naturalWidth,
      (window.innerHeight * WINDOW_PART) / naturalHeight,
    );
  }

  /**
   * Show the image at a scale within the limits, its point at (x, y) of the window kept there.
   * @param {number} wanted
   * @param {number} x
   * @param {number} y
   */
  function setScale(wanted, x = window.innerWidth / 2, y = window.innerHeight / 2) {
    const before = shown.getBoundingClientRect();
    scale = Math.min(LARGEST_SCALE, Math.max(openingScale, wanted));
    shown.style.width = `${naturalWidth * scale}px`;
    const after = shown.getBoundingClientRect();
    const growth = after.width / before.width;
    view.scrollLeft += after.left + (x - before.left) * growth - x;
    view.scrollTop += after.top + (y - before.top) * growth - y;
  }

  /**
   * @param {string} text
   * @param {string} label
   * @param {() => void} act
   */
  function addButton(text, label, act) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.setAttribute("aria-label", label);
    button.addEventListener("click", act);
    buttons.append(button);
  }
  addButton("−", "Zoom out", () => setScale(scale / SCALE_STEP));
  addButton("+", "Zoom in", () => setScale(scale * SCALE_STEP));
  addButton("×", "Close", () => popup.close());

  document.addEventListener("keydown", (event) => {
    // with Ctrl or Cmd, + and - change the size of the whole page
    if (!popup.open || event.ctrlKey || event.metaKey || event.altKey) {
      return;
    }
    if (event.key === "Escape") {
      // a browser may keep a modal dialog open on Escape without a user gesture: close it here
      popup.close();
    } else if (event.key === "+" || event.key === "=") {
      setScale(scale * SCALE_STEP);
    } else if (event.key === "-") {
      setScale(scale / SCALE_STEP);
    } else {
      const [right = 0, down = 0] = MOVES.get(event.key) ?? [];
      if (right || down) {
        // else the browser scrolls the page behind when the focus is on a button
        event.preventDefault();
        view.scrollBy(right * window.innerWidth, down * window.innerHeight);
      }
    }
  });

  popup.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      // a pinch on a touchpad comes as a wheel with Ctrl, in much smaller steps
      const turn = event.deltaY * (event.ctrlKey ? 10 : 1);
      const step = Math.min(100, Math.max(-100, turn));
      setScale(scale * Math.exp(-step / 500), event.clientX, event.clientY);
    },
    { passive: false },
  );

  let pressedBeside = false;
  let lastX = 0;
  let lastY = 0;
  view.addEventListener("pointerdown", (event) => {
    pressedBeside = event.target === view;
    lastX = event.clientX;
    lastY = event.clientY;
    // a finger scrolls the view without help
    if (!pressedBeside && event.pointerType !== "touch" && event.button === 0) {
      shown.setPointerCapture(event.pointerId);
    }
  });
  view.addEventListener("pointermove", (event) => {
    if (shown.hasPointerCapture(event.pointerId) && event.pointerType !== "touch") {
      view.scrollLeft -= event.clientX - lastX;
      view.scrollTop -= event.clientY - lastY;
      lastX = event.clientX;
      lastY = event.clientY;
    }
  });
  view.addEventListener("click", (event) => {
    // a drag from the image to beside it, or the reverse, is not a click beside it; the click's
    // target doesn't tell, as it is the view or the image that captured the pointer
    if (pressedBeside && document.elementFromPoint(event.clientX, event.clientY) === view) {
      popup.close();
    }
  });

  window.addEventListener("resize", () => {
    if (popup.open) {
      const unchanged = scale === openingScale;
      openingScale = fittingScale();
      setScale(unchanged ? openingScale : scale);
    }
  });

  document.body.append(popup);
  return (image) => {
    naturalWidth = image.naturalWidth;
    naturalHeight = image.naturalHeight;
    const onPage = image.getBoundingClientRect();
    if (onPage.width > naturalWidth) {
      // a diagram can give no size of its own: never open it smaller than on the page
      naturalWidth = onPage.width;
      naturalHeight = onPage.height;
    }
    shown.src = image.src;
    shown.alt = image.alt;
    popup.setAttribute("aria-label", image.alt);
    openingScale = fittingScale();
    scale = openingScale;
    shown.style.width = `${naturalWidth * scale}px`;
    popup.showModal();
  };
}

document.addEventListener("DOMContentLoaded", () => {
  const openImage = buildImagePopup();
  // not the icon that folds a package in Sphinx's index of the modules
  /** @type {NodeListOf<HTMLImageElement>} */
  const images = document.querySelectorAll("article img:not(.toggler)");
  for (const image of images) {
    let link = image.closest("a");
    if (link && link.href !== image.src) {
      continue; // it leads to another page
    }
    if (!link) {
      link = document.createElement("a");
      link.href = image.src;
      image.replaceWith(link);
      link.append(image);
    }
    link.classList.add("image-popup-link");
    link.addEventListener("click", (event) => {
      // a click with a modifier opens the image in a new tab, as a link does; an image not
      // loaded yet has no size, and its link opens it
      if (event.ctrlKey || event.metaKey || event.shiftKey || image.naturalWidth === 0) {
        return;
      }
      event.preventDefault();
      openImage(image);
    });
  }
});
