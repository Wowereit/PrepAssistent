/**
 * Barcode-Scanner für das Panel. Wählt den besten verfügbaren Weg:
 *
 * 1. Home Assistant Companion App: nativer Scanner der App (auch ohne HTTPS).
 * 2. Browser mit Kamera (nur HTTPS/localhost): Live-Bild, erkannt per
 *    BarcodeDetector (Chrome/Android) oder dem eigenen EAN-Decoder (Safari, Firefox).
 * 3. Immer möglich: Foto aufnehmen bzw. auswählen oder Nummer eintippen.
 *
 * ``scan()`` liefert den Code als String oder ``null`` bei Abbruch.
 */

const { esc } = await import(new URL(`./prep-common.js${new URL(import.meta.url).search}`, import.meta.url));
const { decodeImageData } = await import(new URL(`./prep-barcode.js${new URL(import.meta.url).search}`, import.meta.url));

const WANTED_FORMATS = ["ean_13", "ean_8", "upc_a", "upc_e", "code_128", "code_39", "itf", "qr_code", "data_matrix"];
const FRAME_INTERVAL = 120; // ms zwischen zwei Erkennungsversuchen
const MAX_WIDTH = 960; // Videobild für den eigenen Decoder verkleinern
// Der eigene Decoder muss denselben Code zweimal hintereinander lesen (gegen Fehllesungen)
const CONFIRMATIONS = 2;

let detectorPromise;
/** BarcodeDetector mit den unterstützten Wunschformaten oder null. */
const nativeDetector = () => {
  detectorPromise ??= (async () => {
    if (!("BarcodeDetector" in window)) return null;
    try {
      const supported = await window.BarcodeDetector.getSupportedFormats();
      const formats = WANTED_FORMATS.filter((f) => supported.includes(f));
      return formats.length ? new window.BarcodeDetector({ formats }) : null;
    } catch {
      return null;
    }
  })();
  return detectorPromise;
};

/** Nativer Scanner der Companion App verfügbar? */
const externalApp = (hass) => {
  const ext = hass?.auth?.external;
  // Ohne Zugriff auf den bisherigen Befehls-Handler würden wir dessen Befehle verschlucken
  if (!ext?.config?.hasBarCodeScanner || typeof ext.fireMessage !== "function") return null;
  if (typeof ext.addCommandHandler !== "function" || typeof ext._commandHandler !== "function") return null;
  return ext;
};

export const liveCameraAvailable = () => Boolean(window.isSecureContext && navigator.mediaDevices?.getUserMedia);

export class BarcodeScanner {
  /** host: Element im Shadow-DOM, in das das Overlay gezeichnet wird. */
  constructor({ hass, i18n, host }) {
    this.hass = hass;
    this.i18n = i18n;
    this.host = host;
  }

  _t(key, params) {
    return this.i18n.t(key, params);
  }

  async scan() {
    const ext = externalApp(this.hass);
    if (ext) {
      const result = await this._scanExternal(ext);
      if (result.code || result.reason !== "alternative_options") return result.code || null;
      // „Manuell eingeben“ in der App → eigenes Overlay ohne Kamera
      return this._scanOverlay({ camera: false });
    }
    return this._scanOverlay({ camera: liveCameraAvailable() });
  }

  abort() {
    if (this._abortExternal) this._abortExternal();
    if (this._el) this._finish(null);
  }

  // ------------------------------------------------------- Companion App

  _scanExternal(ext) {
    return new Promise((resolve) => {
      const previous = ext._commandHandler;
      let done = false;
      const finish = (result) => {
        if (done) return;
        done = true;
        this._abortExternal = null;
        if (ext._commandHandler === wrapper) ext._commandHandler = previous;
        resolve(result);
      };
      // Den Handler der App nur für die Dauer des Scans umhüllen, alle anderen Befehle weiterreichen
      const wrapper = (msg) => {
        if (msg.command !== "bar_code/scan_result" && msg.command !== "bar_code/aborted") return previous(msg);
        if (msg.id !== undefined) {
          try {
            ext.fireMessage({ id: msg.id, type: "result", success: true, result: null });
          } catch {
            // App-Bridge möglicherweise bereits getrennt
          }
        }
        if (msg.command === "bar_code/scan_result") {
          try {
            ext.fireMessage({ type: "bar_code/close" });
          } catch {
            // ignorieren
          }
          finish({ code: String(msg.payload?.rawValue || "").trim() || null });
        } else {
          finish({ code: null, reason: msg.payload?.reason });
        }
        return true;
      };
      this._abortExternal = () => finish({ code: null, reason: "aborted" });
      ext.addCommandHandler(wrapper);
      try {
        ext.fireMessage({
          type: "bar_code/scan",
          payload: {
            title: this._t("scan.title"),
            description: this._t("scan.description"),
            alternative_option_label: this._t("scan.alternative"),
          },
        });
      } catch {
        finish({ code: null, reason: "error" });
      }
    });
  }

  // ------------------------------------------------------------ Overlay

  _scanOverlay({ camera }) {
    return new Promise((resolve) => {
      this._resolve = resolve;
      this._lastCode = null;
      this._hits = 0;
      const t = (key, params) => esc(this._t(key, params));
      const el = document.createElement("div");
      el.className = "pa-scan-overlay";
      el.innerHTML = `
        <style>${STYLES}</style>
        <div class="pa-scan-box" role="dialog" aria-label="${t("scan.title")}" tabindex="-1">
          <div class="pa-scan-head">
            <h2>${t("scan.title")}</h2>
            <button class="pa-icon" data-scan="close" title="${t("scan.close")}"><ha-icon icon="mdi:close"></ha-icon></button>
          </div>
          ${
            camera
              ? `<div class="pa-scan-view">
                  <video playsinline muted autoplay></video>
                  <div class="pa-scan-frame"><span></span></div>
                </div>`
              : `<div class="pa-scan-note"><ha-icon icon="mdi:camera-off-outline"></ha-icon><span>${t("scan.no_camera")}</span></div>`
          }
          <div class="pa-scan-status" aria-live="polite">${camera ? t("scan.starting") : ""}</div>
          <div class="pa-scan-actions">
            <button class="pa-btn" data-scan="torch" hidden><ha-icon icon="mdi:flashlight"></ha-icon>${t("scan.torch")}</button>
            <label class="pa-btn"><ha-icon icon="mdi:camera"></ha-icon>${t("scan.photo")}
              <input type="file" accept="image/*" capture="environment" hidden data-scan="photo"></label>
          </div>
          <form class="pa-scan-manual" data-scan="manual">
            <label>${t("scan.manual_label")}
              <div class="pa-scan-row">
                <input name="code" inputmode="numeric" autocomplete="off" maxlength="64" placeholder="${t("scan.manual_placeholder")}">
                <button type="submit" class="pa-btn primary">OK</button>
              </div>
            </label>
          </form>
        </div>`;
      this.host.appendChild(el);
      this._el = el;
      el.addEventListener("click", (ev) => {
        if (ev.target === el) this._finish(null);
        const action = ev.target.closest?.("[data-scan]")?.dataset.scan;
        if (action === "close") this._finish(null);
        else if (action === "torch") this._toggleTorch();
      });
      el.addEventListener("change", (ev) => {
        if (ev.target.dataset.scan === "photo" && ev.target.files?.[0]) this._decodePhoto(ev.target.files[0]);
      });
      el.addEventListener("submit", (ev) => {
        ev.preventDefault();
        const code = ev.target.elements.code.value.replace(/\s+/g, "");
        if (code) this._finish(code);
      });
      el.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape") {
          ev.stopPropagation();
          this._finish(null);
        }
      });
      if (camera) {
        el.querySelector(".pa-scan-box")?.focus();
        this._startCamera();
      } else el.querySelector("input[name=code]").focus();
    });
  }

  _status(text) {
    const status = this._el?.querySelector(".pa-scan-status");
    if (status) status.textContent = text;
  }

  async _startCamera() {
    try {
      this._stream = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } },
      });
    } catch (err) {
      this._status(this._t("scan.camera_error", { error: err?.message || err?.name || String(err) }));
      return;
    }
    if (!this._el) {
      this._stopCamera();
      return;
    }
    const video = this._el.querySelector("video");
    video.srcObject = this._stream;
    await video.play().catch(() => {});
    if (!this._el) {
      this._stopCamera();
      return;
    }
    const [track] = this._stream.getVideoTracks();
    this._track = track;
    const caps = track?.getCapabilities?.() || {};
    if (caps.focusMode?.includes("continuous")) track.applyConstraints({ advanced: [{ focusMode: "continuous" }] }).catch(() => {});
    if (caps.torch) this._el.querySelector("[data-scan=torch]").hidden = false;
    this._detector = await nativeDetector();
    if (!this._el) {
      this._stopCamera();
      return;
    }
    this._status(this._t("scan.description"));
    this._loop(video);
  }

  _loop(video) {
    this._timer = setTimeout(async () => {
      if (!this._el) return;
      let code = null;
      if (video.readyState >= 2 && video.videoWidth) {
        try {
          code = this._detector ? await this._detectNative(video) : this._detectOwn(video);
        } catch {
          // Einzelne fehlgeschlagene Bilder ignorieren
        }
      }
      if (!this._el) return;
      if (code) {
        // BarcodeDetector ist zuverlässig, der eigene Decoder braucht eine Bestätigung
        this._hits = code === this._lastCode ? this._hits + 1 : 1;
        this._lastCode = code;
        if (this._detector || this._hits >= CONFIRMATIONS) {
          navigator.vibrate?.(60);
          this._finish(code);
          return;
        }
      }
      this._loop(video);
    }, FRAME_INTERVAL);
  }

  async _detectNative(source) {
    const found = await this._detector.detect(source);
    return found[0]?.rawValue || null;
  }

  _canvas(width, height) {
    this._canvasEl ??= document.createElement("canvas");
    this._canvasEl.width = width;
    this._canvasEl.height = height;
    return this._canvasEl.getContext("2d", { willReadFrequently: true });
  }

  _detectOwn(video) {
    const scale = Math.min(1, MAX_WIDTH / video.videoWidth);
    const w = Math.round(video.videoWidth * scale);
    const h = Math.round(video.videoHeight * scale);
    const ctx = this._canvas(w, h);
    ctx.drawImage(video, 0, 0, w, h);
    return decodeImageData(ctx.getImageData(0, 0, w, h));
  }

  /** Foto: in zwei Größen und um 90° gedreht versuchen. */
  async _decodePhoto(file) {
    this._status(this._t("scan.reading_photo"));
    let bitmap;
    try {
      bitmap = await createImageBitmap(file);
    } catch (err) {
      this._status(this._t("scan.camera_error", { error: err?.message || String(err) }));
      return;
    }
    let code = null;
    try {
      if (!this._el) return;
      const detector = await nativeDetector();
      if (!this._el) return;
      if (detector) {
        code = await detector.detect(bitmap).then((r) => r[0]?.rawValue || null).catch(() => null);
      }
      for (const maxSide of [1600, 1000, 700]) {
        if (code || !this._el) break;
        for (const rotate of [false, true]) {
          if (!this._el) break;
          const scale = Math.min(1, maxSide / Math.max(bitmap.width, bitmap.height));
          const w = Math.round(bitmap.width * scale);
          const h = Math.round(bitmap.height * scale);
          const ctx = rotate ? this._canvas(h, w) : this._canvas(w, h);
          if (rotate) {
            ctx.translate(h, 0);
            ctx.rotate(Math.PI / 2);
          }
          ctx.drawImage(bitmap, 0, 0, w, h);
          ctx.setTransform(1, 0, 0, 1, 0, 0);
          code = decodeImageData(rotate ? ctx.getImageData(0, 0, h, w) : ctx.getImageData(0, 0, w, h), { rows: 48 });
          if (code) break;
        }
      }
    } catch (err) {
      if (this._el) this._status(this._t("scan.camera_error", { error: err?.message || String(err) }));
      return;
    } finally {
      bitmap.close?.();
    }
    if (!this._el) return;
    if (code) this._finish(code);
    else this._status(this._t("scan.photo_not_found"));
  }

  async _toggleTorch() {
    if (!this._track) return;
    this._torch = !this._torch;
    await this._track.applyConstraints({ advanced: [{ torch: this._torch }] }).catch(() => {});
    this._el?.querySelector("[data-scan=torch]")?.classList.toggle("active", this._torch);
  }

  _stopCamera() {
    clearTimeout(this._timer);
    this._timer = null;
    this._stream?.getTracks().forEach((track) => track.stop());
    this._stream = null;
    this._track = null;
  }

  _finish(code) {
    this._stopCamera();
    this._el?.remove();
    this._el = null;
    const resolve = this._resolve;
    this._resolve = null;
    resolve?.(code);
  }
}

const STYLES = `
  .pa-scan-overlay {
    position: fixed; inset: 0; z-index: 20; display: flex; align-items: center; justify-content: center;
    background: rgba(0,0,0,.6); padding: 16px;
  }
  .pa-scan-box {
    width: min(520px, 100%); max-height: calc(100vh - 32px); overflow-y: auto;
    background: var(--card-background-color, #fff); color: var(--primary-text-color);
    border-radius: var(--ha-card-border-radius, 12px); padding: 16px; box-shadow: 0 10px 40px rgba(0,0,0,.4);
  }
  .pa-scan-head { display: flex; align-items: center; gap: 8px; margin-bottom: 12px; }
  .pa-scan-head h2 { flex: 1; margin: 0; font-size: 18px; font-weight: 500; }
  .pa-scan-view { position: relative; border-radius: 8px; overflow: hidden; background: #000; aspect-ratio: 4 / 3; }
  .pa-scan-view video { width: 100%; height: 100%; object-fit: cover; display: block; }
  .pa-scan-frame { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; pointer-events: none; }
  .pa-scan-frame span {
    width: 78%; height: 38%; border: 3px solid rgba(255,255,255,.9); border-radius: 10px;
    box-shadow: 0 0 0 9999px rgba(0,0,0,.35);
  }
  .pa-scan-frame span::after {
    content: ""; display: block; height: 2px; margin-top: calc(19% - 1px); background: var(--error-color, #db4437);
    opacity: .8; animation: pa-scan-line 1.6s ease-in-out infinite alternate;
  }
  @keyframes pa-scan-line { from { transform: translateY(-120%); } to { transform: translateY(1200%); } }
  @media (prefers-reduced-motion: reduce) { .pa-scan-frame span::after { animation: none; } }
  .pa-scan-note { display: flex; gap: 10px; align-items: flex-start; padding: 12px; border-radius: 8px;
    background: var(--secondary-background-color, #eee); font-size: 14px; }
  .pa-scan-note ha-icon { color: var(--warning-color, #ffa600); flex: none; }
  .pa-scan-status { min-height: 20px; margin: 10px 0 4px; font-size: 13.5px; color: var(--secondary-text-color); }
  .pa-scan-actions { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; }
  .pa-btn {
    display: inline-flex; align-items: center; gap: 6px; padding: 8px 14px; border-radius: 8px; cursor: pointer;
    border: 1px solid var(--divider-color); background: var(--card-background-color, #fff); color: inherit; font: inherit;
  }
  .pa-btn ha-icon { --mdc-icon-size: 18px; }
  .pa-btn.active { border-color: var(--primary-color); color: var(--primary-color); }
  .pa-btn.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: var(--primary-color); }
  .pa-btn[hidden] { display: none; }
  .pa-icon { display: inline-flex; align-items: center; justify-content: center; width: 36px; height: 36px;
    border-radius: 50%; border: none; background: none; cursor: pointer; color: var(--secondary-text-color); }
  .pa-scan-manual label { display: flex; flex-direction: column; gap: 6px; font-size: 13px; color: var(--secondary-text-color); }
  .pa-scan-row { display: flex; gap: 8px; }
  .pa-scan-row input {
    flex: 1; min-width: 0; font: inherit; color: var(--primary-text-color); padding: 8px 10px; border-radius: 8px;
    border: 1px solid var(--divider-color); background: var(--card-background-color, #fff); letter-spacing: .04em;
  }
`;
