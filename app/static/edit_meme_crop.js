/* Reuse the submit cropper; persist only an explicitly cropped image on Save. */
document.addEventListener('DOMContentLoaded', () => {
  const button = document.getElementById('edit-image-crop');
  if (!button || !window.BFHMemeCrop?.choose) return;
  const form = document.getElementById('edit-joke-form');
  const input = document.getElementById('edit-cropped-image');
  const preview = document.getElementById('edit-image-preview');
  const status = document.getElementById('edit-image-status');
  const originalUrl = preview.src;
  let original, selected, previewUrl, busy = false;
  button.addEventListener('click', async () => {
    if (busy) return;
    busy = true;
    const saves = [...form.querySelectorAll('[type="submit"]')];
    const disabled = saves.map(b => b.disabled);
    saves.forEach(b => { b.disabled = true; });
    button.disabled = true;
    status.textContent = 'Loading image…';
    try {
      if (!original) {
        const response = await fetch(originalUrl, {signal: AbortSignal.timeout(15000)});
        if (!response.ok) throw new Error('Image unavailable');
        const blob = await response.blob();
        original = new File([blob], decodeURIComponent(new URL(originalUrl).pathname.split('/').pop()), {type: blob.type});
      }
      selected = await window.BFHMemeCrop.choose(selected || original);
      const files = new DataTransfer();
      if (selected !== original) files.items.add(selected);
      input.files = files.files;
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl = selected === original ? null : URL.createObjectURL(selected);
      preview.src = previewUrl || originalUrl;
      status.textContent = selected === original ? 'Full image selected. The existing image will be kept.' : 'Crop ready. Save changes to apply it.';
    } catch (_) {
      status.textContent = 'Could not load the crop tool. Your image has not changed. Please try again.';
    } finally {
      busy = false;
      button.disabled = false;
      saves.forEach((b, i) => { b.disabled = disabled[i]; });
    }
  });
  form.addEventListener('submit', event => {
    if (busy) event.preventDefault();
  });
});
