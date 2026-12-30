/**
 * Barcode-Erkennung ohne Abhängigkeiten für Browser ohne BarcodeDetector (Safari, Firefox).
 * Liest EAN-13 (inkl. UPC-A) und EAN-8 – die Codes auf praktisch allen Handelsprodukten.
 *
 * Vorgehen: mehrere waagerechte Bildzeilen in Graustufen, lokale Schwelle,
 * Lauflängen, Start-/Mittel-/Endzeichen suchen, Ziffern per nächstem Muster,
 * Prüfziffer prüfen. Kopfstehende Codes werden an der Parität erkannt.
 */

// Breiten (in Modulen) der vier Balken/Lücken je Ziffer im L-Code; R = L, G = L rückwärts
const L_WIDTHS = ["3211", "2221", "2122", "1411", "1132", "1231", "1114", "1312", "1213", "3112"].map((p) => [...p].map(Number));
const G_WIDTHS = L_WIDTHS.map((w) => [...w].reverse());
// Parität der linken sechs Ziffern (L/G) → führende Ziffer bei EAN-13
const PARITY = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"];
const MAX_DIGIT_ERROR = 0.38; // mittlere Abweichung je Lauf in Modulen
const MAX_GUARD_ERROR = 0.55;

/** Prüfziffer für EAN-8/EAN-13 (Gewichte 3/1 von rechts). */
export const checksumOk = (code) => {
  const digits = [...code].map(Number);
  const check = digits.pop();
  const sum = digits.reverse().reduce((acc, d, i) => acc + d * (i % 2 === 0 ? 3 : 1), 0);
  return (10 - (sum % 10)) % 10 === check;
};

/** Graustufen einer Bildzeile, gemittelt über einige Nachbarzeilen gegen Rauschen. */
const scanline = (data, width, height, y, band) => {
  const line = new Float32Array(width);
  let rows = 0;
  for (let yy = Math.max(0, y - band); yy <= Math.min(height - 1, y + band); yy++) {
    const offset = yy * width * 4;
    for (let x = 0; x < width; x++) {
      const i = offset + x * 4;
      line[x] += data[i] * 0.299 + data[i + 1] * 0.587 + data[i + 2] * 0.114;
    }
    rows++;
  }
  for (let x = 0; x < width; x++) line[x] /= rows;
  return line;
};

/** Lauflängen (in Pixeln, mit Nachkommastellen) nach lokaler Schwelle; ``runs[0]`` ist hell. */
const toRuns = (line) => {
  const n = line.length;
  const radius = Math.max(8, Math.round(n / 14));
  // Gleitendes Minimum/Maximum über Blöcke (schnell genug für ~1000 px)
  const block = Math.max(4, Math.round(radius / 2));
  const blocks = Math.ceil(n / block);
  const bMin = new Float32Array(blocks).fill(255);
  const bMax = new Float32Array(blocks);
  for (let x = 0; x < n; x++) {
    const b = (x / block) | 0;
    if (line[x] < bMin[b]) bMin[b] = line[x];
    if (line[x] > bMax[b]) bMax[b] = line[x];
  }
  const span = Math.ceil(radius / block);
  const runs = [];
  let dark = false;
  let edge = 0;
  for (let x = 0; x < n; x++) {
    const b = (x / block) | 0;
    let lo = 255;
    let hi = 0;
    for (let k = Math.max(0, b - span); k <= Math.min(blocks - 1, b + span); k++) {
      if (bMin[k] < lo) lo = bMin[k];
      if (bMax[k] > hi) hi = bMax[k];
    }
    const threshold = (lo + hi) / 2;
    // Zu wenig Kontrast = Fläche ohne Code → hell
    const isDark = hi - lo > 28 && line[x] < threshold;
    if (isDark !== dark) {
      // Kante zwischen zwei Pixeln interpolieren: genauere Breiten bei kleinen Modulen
      const prev = line[x - 1] ?? line[x];
      const frac = prev === line[x] ? 0.5 : Math.min(Math.max((prev - threshold) / (prev - line[x]), 0), 1);
      const pos = x - 1 + frac;
      runs.push(Math.max(pos - edge, 0));
      edge = pos;
      dark = isDark;
    }
  }
  runs.push(n - edge);
  return runs; // gerade Indizes hell, ungerade dunkel
};

const guardError = (runs, start, count, module) => {
  let err = 0;
  for (let i = 0; i < count; i++) err += Math.abs(runs[start + i] / module - 1);
  return err / count;
};

/** Beste Ziffer für vier Läufe; liefert [ziffer, parität] oder null. */
const matchDigit = (runs, start) => {
  const w = runs.slice(start, start + 4);
  const total = w[0] + w[1] + w[2] + w[3];
  const norm = w.map((v) => (v * 7) / total);
  let best = null;
  let bestErr = Infinity;
  for (const [parity, table] of [["L", L_WIDTHS], ["G", G_WIDTHS]]) {
    table.forEach((pattern, digit) => {
      const err = (Math.abs(norm[0] - pattern[0]) + Math.abs(norm[1] - pattern[1]) + Math.abs(norm[2] - pattern[2]) + Math.abs(norm[3] - pattern[3])) / 4;
      if (err < bestErr) {
        bestErr = err;
        best = [digit, parity];
      }
    });
  }
  return bestErr <= MAX_DIGIT_ERROR ? best : null;
};

/** Versucht EAN-13 bzw. EAN-8 ab dem dunklen Lauf ``i`` (Startzeichen). */
const decodeAt = (runs, i, digitsPerSide) => {
  const count = 3 + digitsPerSide * 4 + 5 + digitsPerSide * 4 + 3;
  if (i + count > runs.length) return null;
  const modules = 3 + digitsPerSide * 7 * 2 + 5 + 3;
  let width = 0;
  for (let k = i; k < i + count; k++) width += runs[k];
  const module = width / modules;
  if (module <= 0) return null;
  // Ruhezonen links und rechts (großzügig, Bildränder erlaubt)
  const before = runs[i - 1] ?? Infinity;
  const after = runs[i + count] ?? Infinity;
  if (before < module * 3 || after < module * 3) return null;
  const middle = i + 3 + digitsPerSide * 4;
  const end = middle + 5 + digitsPerSide * 4;
  if (guardError(runs, i, 3, module) > MAX_GUARD_ERROR) return null;
  if (guardError(runs, middle, 5, module) > MAX_GUARD_ERROR) return null;
  if (guardError(runs, end, 3, module) > MAX_GUARD_ERROR) return null;

  const half = (start) => {
    const out = [];
    for (let d = 0; d < digitsPerSide; d++) {
      const m = matchDigit(runs, start + d * 4);
      if (!m) return null;
      out.push(m);
    }
    return out;
  };
  let left = half(i + 3);
  let right = left && half(middle + 5);
  if (!right) return null;
  const all = (side, parity) => side.every((m) => m[1] === parity);
  // Rückwärts gelesen erscheinen die rechten Ziffern (R-Code) links als G-Code,
  // die linken rechts in vertauschter Reihenfolge und Parität
  if (all(left, "G") && (digitsPerSide === 6 || all(right, "G"))) {
    [left, right] = [
      right.map(([digit, parity]) => [digit, parity === "L" ? "G" : "L"]).reverse(),
      left.reverse(),
    ];
  } else if (!all(right, "L") || (digitsPerSide === 4 && !all(left, "L"))) {
    return null;
  }
  const digits = (side) => side.map((m) => m[0]).join("");
  let code = digits(left) + digits(right);
  if (digitsPerSide === 6) {
    const first = PARITY.indexOf(left.map((m) => m[1]).join(""));
    if (first < 0) return null;
    code = `${first}${code}`;
  }
  return checksumOk(code) ? code : null;
};

const decodeRuns = (runs) => {
  for (let i = 1; i < runs.length; i += 2) {
    const code = decodeAt(runs, i, 6) || decodeAt(runs, i, 4);
    if (code) return code;
  }
  return null;
};

/**
 * Sucht einen EAN-Code in RGBA-Bilddaten (z. B. aus ``getImageData``).
 * ``rows``: Anzahl der Suchzeilen, gleichmäßig über das mittlere Bild verteilt.
 */
export const decodeImageData = ({ data, width, height }, { rows = 24 } = {}) => {
  const band = Math.max(1, Math.round(height / 200));
  for (let r = 0; r < rows; r++) {
    // Von der Mitte nach außen, da der Code meist mittig gehalten wird
    const offset = Math.ceil(r / 2) * (r % 2 ? 1 : -1);
    const y = Math.round(height / 2 + (offset * height * 0.9) / rows);
    if (y < 0 || y >= height) continue;
    const runs = toRuns(scanline(data, width, height, y, band));
    const code = decodeRuns(runs);
    if (code) return code;
  }
  return null;
};
