"use strict";

const $ = (id) => document.getElementById(id);
const dateInput = $("date");
const barcodeInput = $("barcode");
const nameInput = $("name");
const brandInput = $("brand");
const amountInput = $("amount");
const caloriesInput = $("calories");
let selectedBarcode = "";
let scanner = null;
let cameraStream = null;
let scannerStarting = false;
let closeAfterStart = false;
let scanHandled = false;
let diaryRequest = 0;
let lookupRequest = 0;
const cameraPreferenceKey = "scalecentric.camera";
let cameraPreference = null;
let cameraStorageError = false;
try {
  cameraPreference = localStorage.getItem(cameraPreferenceKey);
} catch (error) {
  console.warn("Could not read the camera preference:", error);
  cameraStorageError = true;
}

function saveCameraPreference(value) {
  cameraPreference = value;
  try {
    localStorage.setItem(cameraPreferenceKey, value);
    cameraStorageError = false;
  } catch (error) {
    console.warn("Could not save the camera preference:", error);
    cameraStorageError = true;
  }
}

function validGtin(barcode) {
  let sum = 0;
  for (let i = barcode.length - 2, weight = 3; i >= 0; i--, weight = 4 - weight) {
    sum += Number(barcode[i]) * weight;
  }
  return (10 - sum % 10) % 10 === Number(barcode[barcode.length - 1]);
}

function expandUpce(barcode) {
  const [system, a, b, c, d, e, last, check] = barcode;
  if (last <= "2") return `${system}${a}${b}${last}0000${c}${d}${e}${check}`;
  if (last === "3") return `${system}${a}${b}${c}00000${d}${e}${check}`;
  if (last === "4") return `${system}${a}${b}${c}${d}00000${e}${check}`;
  return `${system}${a}${b}${c}${d}${e}0000${last}${check}`;
}

function validScannedBarcode(barcode, format) {
  if (!/^[0-9]+$/.test(barcode)) return false;
  if (format === "UPC_E") {
    return /^[01][0-9]{7}$/.test(barcode) && validGtin(expandUpce(barcode));
  }
  const lengths = { EAN_8: 8, UPC_A: 12, EAN_13: 13, ITF: 14 };
  if (format && lengths[format] !== barcode.length) return false;
  if (![8, 12, 13, 14].includes(barcode.length)) return false;
  return validGtin(barcode) ||
    (!format && /^[01][0-9]{7}$/.test(barcode) && validGtin(expandUpce(barcode)));
}

function localDate() {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
}

function formatNumber(number) {
  return new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(number);
}

async function request(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Something went wrong. Please try again.");
  return data;
}

function updateCalculation() {
  const amount = Number(amountInput.value);
  const calories = Number(caloriesInput.value);
  $("calculated").textContent = amountInput.value && caloriesInput.value && amount > 0 && calories >= 0
    ? `${formatNumber(amount * calories / 100)} kcal` : "— kcal";
}

async function loadEntries() {
  const requestId = ++diaryRequest;
  const container = $("entries");
  container.textContent = "Loading diary…";
  try {
    const data = await request(`/api/entries?date=${encodeURIComponent(dateInput.value)}`);
    if (requestId !== diaryRequest) return;
    container.replaceChildren();
    $("total").textContent = formatNumber(data.entries.reduce((sum, item) => sum + item.calories, 0));
    $("entry-count").textContent = `${data.entries.length} ${data.entries.length === 1 ? "item" : "items"}`;
    if (!data.entries.length) {
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.innerHTML = '<div class="empty-icon" aria-hidden="true">◌</div><h3>Nothing logged just yet</h3><p>Your food story starts here. Add your first item to see it appear in your diary.</p>';
      container.append(empty);
      return;
    }
    data.entries.forEach((item) => {
      const row = document.createElement("div");
      row.className = "entry";
      const icon = document.createElement("div");
      icon.className = "entry-icon";
      icon.textContent = "✳";
      const details = document.createElement("div");
      details.className = "entry-details";
      const name = document.createElement("strong");
      name.textContent = item.name;
      const meta = document.createElement("span");
      meta.textContent = [item.brand, `${formatNumber(item.amount)} g/ml`].filter(Boolean).join(" · ");
      details.append(name, meta);
      const calories = document.createElement("div");
      calories.className = "entry-calories";
      calories.textContent = `${formatNumber(item.calories)} kcal`;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "remove";
      remove.textContent = "×";
      remove.setAttribute("aria-label", `Remove ${item.name}`);
      remove.addEventListener("click", async () => {
        remove.disabled = true;
        try {
          await request(`/api/entries/${item.id}`, { method: "DELETE" });
          await loadEntries();
        } catch (error) {
          $("entry-message").textContent = error.message;
          remove.disabled = false;
        }
      });
      row.append(icon, details, calories, remove);
      container.append(row);
    });
  } catch (error) {
    if (requestId !== diaryRequest) return;
    container.textContent = `Couldn't load your diary: ${error.message}`;
    $("total").textContent = "—";
    $("entry-count").textContent = "";
  }
}

async function lookup() {
  const barcode = barcodeInput.value.trim();
  if (!/^[0-9]{8,14}$/.test(barcode)) {
    $("lookup-message").textContent = "Enter a barcode with 8 to 14 digits.";
    return;
  }
  selectedBarcode = "";
  const requestId = ++lookupRequest;
  nameInput.value = "";
  brandInput.value = "";
  caloriesInput.value = "";
  updateCalculation();
  $("lookup-message").textContent = "Looking up product…";
  const button = $("lookup-form").querySelector("button");
  button.disabled = true;
  try {
    const product = await request(`/api/products/${encodeURIComponent(barcode)}`);
    if (requestId !== lookupRequest || barcodeInput.value.trim() !== barcode) return;
    selectedBarcode = barcode;
    nameInput.value = product.name;
    brandInput.value = product.brand;
    caloriesInput.value = product.calories_per_100 ?? "";
    $("lookup-message").textContent = product.calories_per_100 === null
      ? "No calorie value found. Check the label and enter it below."
      : "Product found! Check the details and enter your amount.";
    updateCalculation();
  } catch (error) {
    if (requestId === lookupRequest && barcodeInput.value.trim() === barcode) $("lookup-message").textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

async function stopScanner() {
  if (scannerStarting) {
    closeAfterStart = true;
    return false;
  }
  let stopped = true;
  try {
    if (scanner) scanner.stop();
  } catch (error) {
    $("lookup-message").textContent = `Could not stop the scanner: ${error.message || error}`;
    stopped = false;
  } finally {
    scanner = null;
    if (cameraStream) cameraStream.getTracks().forEach(track => track.stop());
    cameraStream = null;
    $("scanner").srcObject = null;
    $("scanner-panel").hidden = true;
    $("scan-button").disabled = false;
  }
  return stopped;
}

$("scan-button").addEventListener("click", async () => {
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
    $("lookup-message").textContent = "Camera access requires HTTPS (or localhost) and a supported browser. You can enter the barcode instead.";
    return;
  }
  if (!window.ZXingBrowser) {
    $("lookup-message").textContent = "The scanner couldn't load. Check your internet connection or enter the barcode instead.";
    return;
  }
  $("lookup-message").textContent = "";
  $("scan-button").disabled = true;
  $("scanner-panel").hidden = false;
  $("camera-select").disabled = true;
  $("camera-info").textContent = "";
  scannerStarting = true;
  closeAfterStart = false;
  scanHandled = false;
  let candidate = "";
  let candidateCount = 0;
  let candidateTime = 0;
  let cameraId = cameraPreference || "";
  try {
    const formats = ZXingBrowser.BarcodeFormat;
    const reader = new ZXingBrowser.BrowserMultiFormatReader(undefined, {
      delayBetweenScanAttempts: 100, delayBetweenScanSuccess: 100
    });
    reader.possibleFormats = [formats.EAN_13, formats.EAN_8, formats.UPC_A, formats.UPC_E, formats.ITF];
    cameraStream = await navigator.mediaDevices.getUserMedia({
      audio: false,
      video: {
        ...(cameraId ? { deviceId: { exact: cameraId } } : { facingMode: { ideal: "environment" } }),
        width: { ideal: 1280 }, height: { ideal: 720 }
      }
    });
    if (closeAfterStart) {
      scannerStarting = false;
      await stopScanner();
      return;
    }
    let track = cameraStream.getVideoTracks()[0];
    let devices = [];
    if (navigator.mediaDevices.enumerateDevices) {
      try {
        devices = (await navigator.mediaDevices.enumerateDevices()).filter(device => device.kind === "videoinput" && device.deviceId);
        const select = $("camera-select");
        select.replaceChildren(new Option("Automatic (rear preferred)", ""));
        devices.forEach((device, index) => {
          select.add(new Option(device.label || `Camera ${index + 1}`, device.deviceId));
        });
        $("camera-selection").hidden = devices.length < 2;
      } catch (error) {
        console.warn("Could not list cameras:", error);
        $("camera-info").textContent = "Could not list available cameras. You can still scan with the current camera.";
        $("camera-selection").hidden = true;
      }
    }
    if (closeAfterStart) {
      scannerStarting = false;
      await stopScanner();
      return;
    }
    if (cameraPreference === null) {
      const cameraZero = devices.find(device =>
        /\bcamera(?:2)?[\s_-]+0\b/i.test(device.label) && !/\bfront\b|\bfacing user\b/i.test(device.label));
      if (cameraZero) {
        cameraId = cameraZero.deviceId;
        if (track?.getSettings?.().deviceId !== cameraId) {
          cameraStream.getTracks().forEach(item => item.stop());
          cameraStream = null;
          try {
            cameraStream = await navigator.mediaDevices.getUserMedia({
              audio: false,
              video: { deviceId: { exact: cameraId }, width: { ideal: 1280 }, height: { ideal: 720 } }
            });
          } catch (error) {
            console.warn("Could not open camera 0:", error);
            cameraId = "";
            if (closeAfterStart) {
              scannerStarting = false;
              await stopScanner();
              return;
            }
            $("lookup-message").textContent = "Camera 0 could not be opened; using the browser's default camera.";
            cameraStream = await navigator.mediaDevices.getUserMedia({
              audio: false,
              video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } }
            });
          }
          track = cameraStream.getVideoTracks()[0];
        }
      }
    }
    if (closeAfterStart) {
      scannerStarting = false;
      await stopScanner();
      return;
    }
    if (devices.some(device => device.deviceId === cameraId)) $("camera-select").value = cameraId;
    if (track?.label) {
      $("camera-info").textContent = [`Using: ${track.label}`, $("camera-info").textContent].filter(Boolean).join(" ");
    }
    if (cameraStorageError) {
      $("camera-info").textContent += " Your camera choice could not be saved in this browser.";
    }
    if (track && typeof track.getCapabilities === "function") {
      try {
        const capabilities = track.getCapabilities();
        if (capabilities.focusMode?.includes("continuous")) {
          const constraints = track.getConstraints();
          await track.applyConstraints({
            ...constraints,
            advanced: [...(constraints.advanced || []), { focusMode: "continuous" }]
          });
        }
      } catch (error) {
        console.warn("Could not enable continuous autofocus:", error);
        $("lookup-message").textContent = "Couldn't request autofocus. Try moving farther away or use manual barcode entry.";
      }
    }
    if (closeAfterStart) {
      scannerStarting = false;
      await stopScanner();
      return;
    }
    const video = $("scanner");
    video.srcObject = cameraStream;
    await video.play();
    scanner = await reader.decodeFromVideoElement(video, async (result, error) => {
        if (error) {
          const kind = error.getKind?.();
          if (!["NotFoundException", "ChecksumException", "FormatException"].includes(kind)) {
            console.error("Barcode scanner failed:", error);
            $("lookup-message").textContent = "The scanner stopped unexpectedly. Try again or enter the barcode manually.";
            await stopScanner();
          }
          return;
        }
        if (!result || scanHandled || closeAfterStart) return;
        const decoded = result.getText();
        const format = formats[result.getBarcodeFormat()];
        if (!validScannedBarcode(decoded, format)) return;
        const now = Date.now();
        if (decoded !== candidate || now - candidateTime > 2000) {
          candidate = decoded;
          candidateCount = 0;
        }
        candidateTime = now;
        if (++candidateCount < 3) return;
        scanHandled = true;
        barcodeInput.value = decoded;
        selectedBarcode = "";
        lookupRequest++;
        if (await stopScanner()) {
          $("lookup-message").textContent = "Compare this number with the package, then tap Look up. You can correct it first.";
        }
      });
    scannerStarting = false;
    $("camera-select").disabled = false;
    if (closeAfterStart && await stopScanner() && scanHandled) {
      $("lookup-message").textContent = "Compare this number with the package, then tap Look up. You can correct it first.";
    }
  } catch (error) {
    scannerStarting = false;
    const cancelled = closeAfterStart;
    const stopped = await stopScanner();
    if (!cancelled && stopped) {
      const missingCamera = cameraId && ["NotFoundError", "OverconstrainedError"].includes(error.name);
      if (missingCamera) {
        $("camera-select").value = "";
        saveCameraPreference("");
      }
      $("lookup-message").textContent = `Camera couldn't start. ${missingCamera ? "Try scanning again with the automatic camera. " : "Check camera permissions or enter the barcode instead. "}(${error.message || error})`;
    }
  }
});

$("stop-scan").addEventListener("click", stopScanner);
$("camera-select").addEventListener("change", async () => {
  saveCameraPreference($("camera-select").value);
  $("camera-select").disabled = true;
  if (await stopScanner()) $("scan-button").click();
});
$("lookup-form").addEventListener("submit", (event) => {
  event.preventDefault();
  lookup();
});
barcodeInput.addEventListener("input", () => { selectedBarcode = ""; lookupRequest++; });
[amountInput, caloriesInput].forEach((input) => input.addEventListener("input", updateCalculation));
dateInput.addEventListener("change", () => { if (dateInput.value) loadEntries(); });
$("entry-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!dateInput.reportValidity()) return;
  const button = $("add-button");
  button.disabled = true;
  $("entry-message").textContent = "";
  try {
    await request("/api/entries", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        date: dateInput.value, name: nameInput.value, brand: brandInput.value,
        barcode: selectedBarcode, amount: Number(amountInput.value),
        calories_per_100: Number(caloriesInput.value)
      })
    });
    lookupRequest++;
    nameInput.value = "";
    brandInput.value = "";
    caloriesInput.value = "";
    barcodeInput.value = "";
    amountInput.value = "100";
    selectedBarcode = "";
    $("lookup-message").textContent = "";
    $("entry-message").textContent = "Added to your diary.";
    updateCalculation();
    await loadEntries();
  } catch (error) {
    $("entry-message").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

dateInput.value = localDate();
loadEntries();
