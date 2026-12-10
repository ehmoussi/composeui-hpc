// Open each image of a page at its own size in a popup, on a click: in a table, it is shrunk.
// A click anywhere or Escape closes it. The link stays: a new tab opens the image alone.
document.addEventListener("DOMContentLoaded", () => {
  const popup = document.createElement("dialog");
  popup.className = "image-popup";
  const shown = document.createElement("img");
  popup.append(shown);
  popup.addEventListener("click", () => popup.close());
  // a browser may keep a modal dialog open on Escape without a user gesture: close it here
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && popup.open) {
      popup.close();
    }
  });
  document.body.append(popup);

  for (const image of document.querySelectorAll("article img")) {
    if (image.closest("a")) {
      continue;
    }
    const link = document.createElement("a");
    link.href = image.src;
    link.title = image.alt;
    link.className = "image-popup-link";
    link.addEventListener("click", (event) => {
      // a click with a modifier opens the image in a new tab, as a link does
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) {
        return;
      }
      event.preventDefault();
      shown.src = image.src;
      shown.alt = image.alt;
      popup.showModal();
    });
    image.replaceWith(link);
    link.append(image);
  }
});
