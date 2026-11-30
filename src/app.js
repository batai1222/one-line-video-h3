"use strict";

const get = (id) => document.getElementById(id);
const STANDARD_EXAMPLE = "一艘红色纸船沿着清澈的溪流缓缓漂过，阳光在水面闪动。镜头贴近水面跟拍，能听见轻柔的流水声，画面干净没有文字和水印。";
const REFERENCE_EXAMPLE = "参考 <Picture 1> 中的主角形象，傍晚柔和暖光下他在街角咖啡馆窗边微笑抬头，镜头缓慢推进，保留柔和的室内交谈与杯碟轻响。";
const ALLOWED_IMAGES = new Set(["image/png", "image/jpeg", "image/webp"]);
const ACTIVE_STATUSES = new Set(["submitted", "confirming", "queued", "running", "saving"]);
const HISTORY_DATE = new Intl.DateTimeFormat("zh-CN", { dateStyle: "short", timeStyle: "medium", hour12: false });
const JOB_LABELS = {
  submitted: "已提交",
  confirming: "确认中",
  queued: "排队中",
  running: "生成中",
  saving: "保存中",
  complete: "已保存",
  failed: "生成失败",
  cancelled: "已取消",
  unknown: "原站暂无记录",
  unchecked: "待查询",
  paused: "已暂停查询",
  auth: "待连接",
};

let config = null;
let sending = false;
let generateAfterLogin = false;
let currentMode = "standard";
let currentPreset = "768x448";
let currentFilter = "all";
let mainTaskId = null;       // Starts empty ("等待生成") on launch; tracks tasks created in current session
let detailTaskId = null;     // Selected task inside fullscreen Task Center
let tasks = new Map();       // id -> task data
let taskOrder = [];          // newest first
let prevStatuses = new Map();
let syncTimer = null;
let serverRefreshTimer = null;
let toastTimer = null;
let mismatchAction = null;

// Local image states (supports file picker, drag-drop, and Ctrl+V clipboard paste)
const slotImages = { first: null, last: null }; // { file, url, width, height }
let refItems = []; // [{ id, file, url, width, height }]

async function api(url, payload, options = {}) {
  const fetchOpts = { method: options.method || (payload === undefined ? "GET" : "POST"), signal: options.signal };
  if (payload !== undefined) {
    fetchOpts.headers = { "Content-Type": "application/json" };
    fetchOpts.body = JSON.stringify(payload);
  }
  const response = await fetch(url, fetchOpts);
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.error || "请求失败，请重试。");
    error.status = response.status;
    throw error;
  }
  return result;
}

function showToast(msg, ms = 2800) {
  const el = get("toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, ms);
}

function showError(id, message) {
  const el = get(id);
  el.textContent = message || "";
  el.hidden = !message;
}

function promptPrefix(prompt) {
  return prompt ? Array.from(prompt.replace(/\s+/g, " ")).slice(0, 10).join("") : "早期任务";
}

function formatDuration(seconds) {
  const s = Math.max(0, Math.floor(seconds));
  const m = Math.floor(s / 60);
  return `${m} 分 ${String(s % 60).padStart(2, "0")} 秒`;
}

function taskElapsed(task) {
  const start = task.submitted;
  const end = task.finished || (Date.now() / 1000);
  return formatDuration(end - start);
}

function taskGenDuration(task) {
  if (task.startedAt && task.finished && task.finished >= task.startedAt) {
    return formatDuration(task.finished - task.startedAt);
  }
  return taskElapsed(task);
}

function updateGenerateButton() {
  const btn = get("generate");
  btn.disabled = !config || sending;
  btn.lastChild.textContent = sending ? " 正在提交…" : " 生成视频";
}

function setConnection(value) {
  config = value;
  get("connection").dataset.connected = String(Boolean(config.connected));
  get("connectionText").textContent = config.connected ? "已连接" : "连接设置";
  get("logout").hidden = !config.connected && !config.remembered;
  if (config.downloadFolder) {
    const tip = `当前下载位置：${config.downloadFolder}`;
    get("mainChangeFolderBtn").title = tip;
    get("detailChangeFolderBtn").title = tip;
  }
  const refSupported = Boolean(config.capabilities?.referenceMode);
  get("refTag").textContent = refSupported ? "角色一致" : "待检测";
  updateGenerateButton();
}

function addOptions(id, options, selected) {
  const select = get(id);
  select.replaceChildren();
  for (const [value, label] of options) {
    select.add(new Option(label, value));
  }
  select.value = String(selected);
}

// ---------- Mode & Parameters ----------
function setMode(mode) {
  if (mode === "reference" && config && !config.capabilities?.referenceMode) {
    showToast("当前原站未检测到多图参考模型，提交时可能受限。");
  }
  currentMode = mode;
  get("modeStandard").setAttribute("aria-selected", String(mode === "standard"));
  get("modeReference").setAttribute("aria-selected", String(mode === "reference"));
  get("standardImageBox").hidden = mode !== "standard";
  get("refImageBox").hidden = mode !== "reference";
  get("prompt").placeholder = mode === "reference"
    ? `例：${REFERENCE_EXAMPLE}（Ctrl+Enter 快速生成）`
    : `例：${STANDARD_EXAMPLE}（Ctrl+Enter 快速生成）`;
  showError("formError");
  checkPromptMismatch();
}

function dimensions() {
  if (currentPreset === "custom") {
    return [get("width").valueAsNumber, get("height").valueAsNumber];
  }
  return currentPreset.split("x").map(Number);
}

function setPreset(presetValue) {
  currentPreset = presetValue;
  for (const btn of get("presetPills").querySelectorAll(".pill")) {
    btn.classList.toggle("active", btn.dataset.preset === presetValue);
  }
  const custom = presetValue === "custom";
  get("customSize").hidden = !custom;
  get("width").disabled = !custom;
  get("height").disabled = !custom;
  if (custom) {
    get("advanced").open = true;
  } else {
    const [w, h] = presetValue.split("x").map(Number);
    get("width").value = w;
    get("height").value = h;
  }
  updateSummary();
}

function setFrames(framesVal) {
  get("frames").value = String(framesVal);
  for (const btn of get("durationPills").querySelectorAll(".pill")) {
    btn.classList.toggle("active", Number(btn.dataset.frames) === Number(framesVal));
  }
  updateSummary();
}

function updateSummary() {
  const [w, h] = dimensions();
  const size = w && h ? `${w} × ${h}` : "自定义尺寸";
  const framesVal = Number(get("frames").value || 124);
  const seconds = Number((framesVal / 24).toFixed(1));
  const steps = get("steps").value || 20;
  get("summary").textContent = `约 ${seconds} 秒 · ${size} · ${steps} 步`;
  get("audioLabel").textContent = get("audio").checked ? "已开启" : "静音";
  for (const btn of get("durationPills").querySelectorAll(".pill")) {
    btn.classList.toggle("active", Number(btn.dataset.frames) === framesVal);
  }
  checkPromptMismatch();
}

function resetSettings() {
  const d = config.defaults;
  setPreset(`${d.width}x${d.height}`);
  setFrames(d.frames);
  get("steps").value = d.steps;
  get("sampler").value = d.sampler;
  get("scheduler").value = d.scheduler;
  get("denoise").value = d.denoise;
  get("seed").value = "";
  get("audio").checked = d.audio;
  get("refImageSize").value = d.refImageSize || "match";
  updateSummary();
}

// Smart check when prompt mentions portrait/landscape/duration that conflicts with current settings
function checkPromptMismatch() {
  const text = get("prompt").value.trim();
  const banner = get("mismatchBanner");
  mismatchAction = null;
  if (!text) { banner.hidden = true; return; }
  const [w, h] = dimensions();
  const framesVal = Number(get("frames").value || 124);
  const hints = [];
  let targetPreset = null;
  let targetFrames = null;

  if (/(9\s*[:：]\s*16|竖屏|竖版)/.test(text) && w > h) {
    hints.push("竖屏");
    targetPreset = "448x768";
  } else if (/(16\s*[:：]\s*9|横屏|横版|宽屏)/.test(text) && h > w) {
    hints.push("横屏");
    targetPreset = "768x448";
  } else if (/(1\s*[:：]\s*1|方形|正方形)/.test(text) && w !== h) {
    hints.push("方形");
    targetPreset = "640x640";
  }
  if (/(10\s*秒|十秒)/.test(text) && Math.abs(framesVal / 24 - 10) > 2.2) {
    hints.push("约 10 秒");
    targetFrames = 243;
  } else if (/(15\s*秒|十五秒)/.test(text) && Math.abs(framesVal / 24 - 15) > 2.2) {
    hints.push("约 15 秒");
    targetFrames = 362;
  }

  if (!hints.length) {
    banner.hidden = true;
    return;
  }
  get("mismatchText").textContent = `提示词提到「${hints.join("、")}」，与当前画幅或时长设置不一致`;
  mismatchAction = () => {
    if (targetPreset) setPreset(targetPreset);
    if (targetFrames) setFrames(targetFrames);
    showToast(`已切换为 ${hints.join("、")}`);
  };
  banner.hidden = false;
}

// ---------- Image Loading, Preview, Drag-Drop, Paste, Aspect Matching ----------
async function readImageMeta(file) {
  if (!ALLOWED_IMAGES.has(file.type)) {
    throw new Error("图片需为 PNG、JPEG 或 WebP 格式。");
  }
  if (file.size > 12 * 1024 * 1024) {
    throw new Error("单张图片最大支持 12 MB。");
  }
  const url = URL.createObjectURL(file);
  try {
    const bmp = await createImageBitmap(file);
    const meta = { file, url, width: bmp.width, height: bmp.height };
    bmp.close();
    return meta;
  } catch {
    URL.revokeObjectURL(url);
    throw new Error("这张图片无法读取，请换一张图片。");
  }
}

function updateSlotUI(slot) {
  const item = slotImages[slot];
  const thumb = get(slot + "Thumb");
  const icon = get(slot + "Icon");
  const name = get(slot + "ImageName");
  const dim = get(slot + "ImageDim");
  const rm = get(slot === "first" ? "removeFirst" : "removeLast");

  if (item) {
    thumb.src = item.url;
    thumb.hidden = false;
    icon.hidden = true;
    name.textContent = item.file.name || "已粘贴图片";
    name.title = item.file.name || "剪贴板图片";
    dim.textContent = `${item.width} × ${item.height}`;
    dim.hidden = false;
    rm.hidden = false;
  } else {
    thumb.removeAttribute("src");
    thumb.hidden = true;
    icon.hidden = false;
    name.textContent = "选图 / 拖入 / 粘贴";
    name.title = "";
    dim.hidden = true;
    rm.hidden = true;
  }
  updateAspectMatchBar();
}

function computeMatchedSize(imgW, imgH) {
  // Keep pixel area close to default 768*448 (~344064 px), snapped to multiples of 32 within [256, 1280]
  const targetArea = 768 * 448;
  const ratio = imgW / imgH;
  let w = Math.sqrt(targetArea * ratio);
  let h = Math.sqrt(targetArea / ratio);
  w = Math.max(256, Math.min(1280, Math.round(w / 32) * 32));
  h = Math.max(256, Math.min(1280, Math.round(h / 32) * 32));
  return [w, h];
}

function updateAspectMatchBar() {
  const bar = get("matchAspectBar");
  const first = slotImages.first;
  if (!first || currentMode !== "standard") {
    bar.hidden = true;
    return;
  }
  const [mw, mh] = computeMatchedSize(first.width, first.height);
  const [cw, ch] = dimensions();
  if (cw === mw && ch === mh) {
    bar.hidden = true;
    return;
  }
  get("matchAspectInfo").textContent = `首帧为 ${first.width} × ${first.height}，推荐画幅 ${mw} × ${mh}`;
  bar.hidden = false;
}

async function setSlotFile(slot, file) {
  try {
    const meta = await readImageMeta(file);
    if (slotImages[slot]) URL.revokeObjectURL(slotImages[slot].url);
    slotImages[slot] = meta;
    updateSlotUI(slot);
    showError("formError");
  } catch (err) {
    showError("formError", err.message);
  }
}

function clearSlot(slot) {
  if (slotImages[slot]) {
    URL.revokeObjectURL(slotImages[slot].url);
    slotImages[slot] = null;
  }
  get(slot + "Image").value = "";
  updateSlotUI(slot);
}

function renderRefGrid() {
  const grid = get("refGrid");
  grid.replaceChildren();
  refItems.forEach((item, idx) => {
    const card = document.createElement("div");
    card.className = "ref-card";
    const img = document.createElement("img");
    img.src = item.url;
    img.alt = `参考图 ${idx + 1}`;
    const bar = document.createElement("div");
    bar.className = "ref-card-bar";
    const tagBtn = document.createElement("button");
    tagBtn.type = "button";
    tagBtn.className = "ref-insert-btn";
    tagBtn.textContent = `<Picture ${idx + 1}>`;
    tagBtn.title = "点击插入到提示词光标处";
    tagBtn.addEventListener("click", () => insertAtCursor(`<Picture ${idx + 1}>`));
    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "ref-del-btn";
    delBtn.textContent = "×";
    delBtn.title = "移除这张参考图";
    delBtn.addEventListener("click", () => {
      URL.revokeObjectURL(item.url);
      refItems = refItems.filter((x) => x.id !== item.id);
      renderRefGrid();
    });
    bar.append(tagBtn, delBtn);
    card.append(img, bar);
    grid.append(card);
  });
  get("refAddLabel").textContent = refItems.length
    ? `继续添加参考图片（已选 ${refItems.length} / 9 张）`
    : "添加参考图片（可多选 / 拖入 / Ctrl+V 粘贴）";
}

async function addRefFiles(files) {
  for (const file of files) {
    if (refItems.length >= 9) {
      showToast("最多支持 9 张参考图片。");
      break;
    }
    try {
      const meta = await readImageMeta(file);
      refItems.push({ id: Math.random().toString(36).slice(2), ...meta });
    } catch (err) {
      showError("formError", err.message);
    }
  }
  renderRefGrid();
}

function insertAtCursor(snippet) {
  const ta = get("prompt");
  const start = ta.selectionStart ?? ta.value.length;
  const end = ta.selectionEnd ?? ta.value.length;
  ta.value = ta.value.slice(0, start) + snippet + ta.value.slice(end);
  const pos = start + snippet.length;
  ta.focus();
  ta.setSelectionRange(pos, pos);
  updateCharCount();
}

async function encodeImageFile(file) {
  if (!file) return null;
  let target = file;
  // Compress large images gracefully (> 1.5 MB) keeping crisp quality up to 1600px
  if (file.size > 1536 * 1024) {
    const bmp = await createImageBitmap(file).catch(() => {
      throw new Error("这张图片无法读取，请换一张图片。");
    });
    const canvas = document.createElement("canvas");
    const ctx = canvas.getContext("2d");
    try {
      for (const edge of [1600, 1280, 960]) {
        const scale = Math.min(1, edge / Math.max(bmp.width, bmp.height));
        canvas.width = Math.max(1, Math.round(bmp.width * scale));
        canvas.height = Math.max(1, Math.round(bmp.height * scale));
        ctx.drawImage(bmp, 0, 0, canvas.width, canvas.height);
        const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/webp", 0.90));
        if (blob?.type === "image/webp" && blob.size <= 1536 * 1024) {
          target = blob;
          break;
        }
        if (blob && blob.size < target.size) target = blob;
      }
    } finally {
      bmp.close();
    }
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.onerror = () => reject(new Error("读取图片失败，请重新选取。"));
    reader.readAsDataURL(target);
  });
}

// ---------- Stage & Task Rendering (Dual clean views, no DOM reparenting!) ----------
function renderStageView(prefix, task) {
  const stageEl = get(prefix + "Stage");
  const labelEl = get(prefix + "StageLabel");
  const titleEl = get(prefix + "StatusTitle");
  const textEl = get(prefix + "StatusText");
  const progWrap = get(prefix + "ProgressWrap");
  const progBar = get(prefix + "ProgressBar");
  const progPct = get(prefix + "ProgressPct");
  const elapsedEl = get(prefix + "Elapsed");
  const retryBtn = get(prefix + "RetryBtn");
  const cancelBtn = get(prefix + "CancelBtn");
  const videoEl = get(prefix + "Video");

  if (!task) {
    stageEl.dataset.state = "empty";
    labelEl.hidden = false;
    titleEl.textContent = prefix === "main" ? "等待生成" : "请选择左侧任务";
    textEl.textContent = prefix === "main"
      ? "生成完成后，视频会自动保存到本机并在这里播放。"
      : "点击左侧任意任务查看进度或播放成片。";
    progWrap.hidden = true;
    elapsedEl.hidden = true;
    retryBtn.hidden = true;
    cancelBtn.hidden = true;
    if (videoEl.getAttribute("src")) {
      videoEl.pause();
      videoEl.removeAttribute("src");
      videoEl.load();
    }
    videoEl.hidden = true;
    return;
  }

  const st = task.status;
  if (st === "complete" && task.videoUrl) {
    stageEl.dataset.state = "complete";
    labelEl.hidden = true;
    if (videoEl.getAttribute("src") !== task.videoUrl) {
      videoEl.src = task.videoUrl;
    }
    videoEl.hidden = false;
    return;
  }

  // Non-complete: hide and stop video
  if (videoEl.getAttribute("src")) {
    videoEl.pause();
    videoEl.removeAttribute("src");
    videoEl.load();
  }
  videoEl.hidden = true;
  labelEl.hidden = false;

  const isActive = ACTIVE_STATUSES.has(st);
  stageEl.dataset.state = isActive ? "busy" : (st === "failed" || st === "cancelled" ? "failed" : "paused");
  elapsedEl.hidden = !isActive;
  if (isActive) {
    elapsedEl.textContent = `已用时 ${taskElapsed(task)}（含排队）`;
  }

  // Progress bar
  if (st === "running" && task.maxSteps) {
    progWrap.hidden = false;
    progBar.classList.remove("indeterminate");
    const pct = Math.max(0, Math.min(100, task.percent ?? 0));
    progBar.style.width = `${pct}%`;
    progPct.textContent = `${pct}%`;
  } else if (st === "running" || st === "saving") {
    progWrap.hidden = false;
    progBar.classList.add("indeterminate");
    progBar.style.width = "";
    progPct.textContent = st === "saving" ? "保存中" : "处理中";
  } else {
    progWrap.hidden = true;
  }

  retryBtn.hidden = !(st === "paused" || st === "unknown" || st === "auth");
  cancelBtn.hidden = !(st === "queued" || st === "running" || st === "submitted" || st === "confirming");

  switch (st) {
    case "running":
      titleEl.textContent = task.stage || "正在生成视频";
      textEl.textContent = task.maxSteps
        ? `当前第 ${task.step} / ${task.maxSteps} 步 · 生成完成后自动下载到本机。`
        : "正在原站显卡上计算，完成后将自动保存到本机。";
      break;
    case "queued":
      titleEl.textContent = Number.isInteger(task.ahead) ? `排队第 ${task.ahead + 1} 名` : "正在排队";
      textEl.textContent = task.ahead
        ? `前方还有 ${task.ahead} 个待处理任务。`
        : "已排在队首，等待原站释放计算位。";
      break;
    case "saving":
      titleEl.textContent = "成片已出，正在保存到本机";
      textEl.textContent = task.message || "下载完成后可直接离线播放。";
      break;
    case "confirming":
      titleEl.textContent = "正在确认提交结果";
      textEl.textContent = "正在核对原站队列，请勿重复提交。";
      break;
    case "failed":
      titleEl.textContent = "生成失败";
      textEl.textContent = task.message || "原站未返回失败详情。";
      break;
    case "cancelled":
      titleEl.textContent = "任务已取消";
      textEl.textContent = task.message || "已手动取消该任务。";
      break;
    case "auth":
      titleEl.textContent = "连接需要重新登录";
      textEl.textContent = "请点击右上角连接设置，登录后自动恢复跟踪。";
      break;
    case "paused":
    case "unknown":
      titleEl.textContent = st === "unknown" ? "原站暂无该任务记录" : "自动查询已暂停";
      textEl.textContent = task.message || "可点击「重新查询任务」再次核对原站。";
      break;
    default:
      titleEl.textContent = task.stage || "已提交，正在查询状态";
      textEl.textContent = "原站正在接收任务，稍后显示排队或进度。";
  }
}

function renderMainPanel() {
  const task = mainTaskId ? tasks.get(mainTaskId) : null;
  renderStageView("main", task);

  const spec = get("mainSpec");
  if (task?.params) {
    const p = task.params;
    const secs = Number((p.frames / 24).toFixed(1));
    spec.textContent = `${p.width} × ${p.height} · 约 ${secs} 秒${p.mode === "reference" ? " · 多图参考" : ""}`;
  } else {
    spec.textContent = "MP4 · 24 FPS";
  }

  const ready = Boolean(task && task.status === "complete" && task.videoUrl);
  get("mainFooter").hidden = !ready;
  const savedEl = get("mainSavedPath");
  if (ready && task.savedPath) {
    const mb = task.fileSize ? ` (${(task.fileSize / (1024 * 1024)).toFixed(1)} MB)` : "";
    savedEl.textContent = `已保存：${task.savedPath}${mb}`;
    savedEl.hidden = false;
  } else {
    savedEl.hidden = true;
  }
}

function renderDetailPanel() {
  const dialog = get("historyDialog");
  if (!dialog.open) return;
  const task = detailTaskId ? tasks.get(detailTaskId) : null;
  renderStageView("detail", task);

  const promptCard = get("detailPromptCard");
  if (!task) {
    promptCard.hidden = true;
    get("detailFooter").hidden = true;
    get("detailSavedPath").hidden = true;
    return;
  }

  promptCard.hidden = false;
  get("fullPrompt").textContent = task.prompt || "（早期版本提交的任务，未记录提示词）";
  get("copyPromptBtn").hidden = !task.prompt;
  get("detailReuseBtn").hidden = !task.prompt && !task.params;

  // Parameter tags
  const tagsEl = get("detailParamTags");
  tagsEl.replaceChildren();
  const addTag = (txt) => {
    const s = document.createElement("span");
    s.className = "param-tag";
    s.textContent = txt;
    tagsEl.append(s);
  };
  if (task.params) {
    const p = task.params;
    if (p.mode === "reference") addTag(`多图参考 (${p.refCount || 0}张)`);
    else if (p.hasFirst && p.hasLast) addTag("首尾帧");
    else if (p.hasFirst) addTag("首帧图生");
    else addTag("纯文生视频");
    addTag(`${p.width} × ${p.height}`);
    addTag(`约 ${Number((p.frames / 24).toFixed(1))} 秒`);
    addTag(`${p.steps} 步`);
    addTag(p.audio ? "含声音" : "静音");
  }
  if (task.seed !== undefined && task.seed !== null) addTag(`种子 ${task.seed}`);
  if (task.finished) addTag(`耗时 ${taskGenDuration(task)}`);

  // Input thumbnails
  const thumbsEl = get("detailThumbs");
  thumbsEl.replaceChildren();
  if (task.thumbs?.length) {
    for (const tname of task.thumbs) {
      const img = document.createElement("img");
      img.src = `/api/thumbs/${tname}`;
      img.alt = "输入图片缩略图";
      thumbsEl.append(img);
    }
    thumbsEl.hidden = false;
  } else {
    thumbsEl.hidden = true;
  }

  // Footer
  const ready = task.status === "complete" && Boolean(task.videoUrl);
  get("detailFooter").hidden = false;
  get("detailOpenFolderBtn").hidden = !ready;
  get("detailDownloadActions").hidden = !ready;
  get("confirmDeleteAllBtn").hidden = !ready;
  hideDeleteConfirm();

  const savedEl = get("detailSavedPath");
  if (ready && task.savedPath) {
    const mb = task.fileSize ? ` (${(task.fileSize / (1024 * 1024)).toFixed(1)} MB)` : "";
    savedEl.textContent = `已保存：${task.savedPath}${mb}`;
    savedEl.hidden = false;
  } else {
    savedEl.hidden = true;
  }
}

function buildTaskMetaText(task) {
  let label = JOB_LABELS[task.status] || JOB_LABELS.unchecked;
  if (task.status === "queued" && Number.isInteger(task.ahead)) {
    label = `排队第 ${task.ahead + 1} 名`;
  } else if (task.status === "running" && task.maxSteps) {
    label = `采样 ${task.step}/${task.maxSteps} (${task.percent ?? 0}%)`;
  } else if (task.status === "running" && task.stage) {
    label = task.stage.replace(/^正在/, "");
  }
  const timePart = (ACTIVE_STATUSES.has(task.status) || task.finished)
    ? taskGenDuration(task)
    : HISTORY_DATE.format(task.submitted * 1000);
  return { label, text: `${label} · ${timePart}` };
}

function renderTaskListInto(ul, items, isPopup) {
  const existing = new Map();
  for (const li of ul.children) {
    if (li.dataset.taskId) existing.set(li.dataset.taskId, li);
  }
  const desiredIds = new Set(items.map((t) => t.id));
  for (const [id, li] of existing) {
    if (!desiredIds.has(id)) li.remove();
  }
  let cursor = ul.firstElementChild;
  for (const task of items) {
    let li = existing.get(task.id);
    if (!li) {
      li = document.createElement("li");
      li.dataset.taskId = task.id;
      const btn = document.createElement("button");
      btn.type = "button";
      const title = document.createElement("strong");
      const meta = document.createElement("small");
      const barTrack = document.createElement("span");
      barTrack.className = "mini-progress";
      barTrack.hidden = true;
      const barFill = document.createElement("i");
      barTrack.append(barFill);
      btn.append(title, meta, barTrack);
      btn.addEventListener("click", () => {
        if (isPopup) {
          hideTaskPopup();
          openTaskScreen(task.id);
        } else {
          selectTask(task.id);
        }
      });
      li.append(btn);
    }
    const btn = li.firstElementChild;
    const title = btn.children[0];
    const meta = btn.children[1];
    const barTrack = btn.children[2];
    const barFill = barTrack.firstElementChild;
    const prefix = promptPrefix(task.prompt);
    if (title.textContent !== prefix) title.textContent = prefix;
    const info = buildTaskMetaText(task);
    if (meta.textContent !== info.text) meta.textContent = info.text;
    const cls = ACTIVE_STATUSES.has(task.status) ? "st-running" : task.status === "complete" ? "st-complete" : task.status === "failed" ? "st-failed" : "";
    if (meta.className !== cls) meta.className = cls;

    if (task.status === "running" || task.status === "saving") {
      barTrack.hidden = false;
      if (task.maxSteps) {
        barFill.className = "";
        barFill.style.width = `${Math.max(2, Math.min(100, task.percent ?? 0))}%`;
      } else {
        barFill.className = "indeterminate";
        barFill.style.width = "";
      }
    } else {
      barTrack.hidden = true;
    }

    const activeId = isPopup ? mainTaskId : detailTaskId;
    if (activeId && task.id === activeId) btn.setAttribute("aria-current", "true");
    else btn.removeAttribute("aria-current");

    if (li !== cursor) {
      ul.insertBefore(li, cursor);
    } else {
      cursor = cursor.nextElementSibling;
    }
  }
}

function renderTaskLists() {
  const ordered = taskOrder.map((id) => tasks.get(id)).filter(Boolean);
  const activeCount = ordered.filter((t) => ACTIVE_STATUSES.has(t.status)).length;
  const badge = get("activeBadge");
  badge.textContent = String(activeCount);
  badge.hidden = activeCount === 0;

  // Hover popup list
  get("popupCount").textContent = `${ordered.length} 条`;
  get("popupEmpty").hidden = ordered.length > 0;
  get("popupTaskList").hidden = ordered.length === 0;
  renderTaskListInto(get("popupTaskList"), ordered, true);

  // Fullscreen task center list (filtered)
  const filtered = ordered.filter((t) => {
    if (currentFilter === "active") return ACTIVE_STATUSES.has(t.status);
    if (currentFilter === "complete") return t.status === "complete";
    return true;
  });
  get("fullCount").textContent = `${ordered.length} 条`;
  get("fullEmpty").hidden = filtered.length > 0;
  renderTaskListInto(get("fullTaskList"), filtered, false);
}

function selectTask(taskId) {
  if (detailTaskId !== taskId) {
    get("detailDownloadFeedback").hidden = true;
  }
  detailTaskId = taskId;
  renderTaskLists();
  renderDetailPanel();
}

function openTaskScreen(taskId) {
  hideTaskPopup();
  const dialog = get("historyDialog");
  // Pause main video so audio never doubles
  get("mainVideo").pause();
  if (taskId) detailTaskId = taskId;
  else if (!detailTaskId && taskOrder.length) detailTaskId = taskOrder[0];
  if (!dialog.open) dialog.showModal();
  renderTaskLists();
  renderDetailPanel();
}

// ---------- Hover Popup (JS controlled, never sticks on dialog close) ----------
let popupHideTimer = null;
function showTaskPopup() {
  if (get("historyDialog").open) return;
  clearTimeout(popupHideTimer);
  get("taskPopup").hidden = false;
}
function scheduleTaskPopupHide() {
  clearTimeout(popupHideTimer);
  popupHideTimer = setTimeout(() => { get("taskPopup").hidden = true; }, 160);
}
function hideTaskPopup() {
  clearTimeout(popupHideTimer);
  get("taskPopup").hidden = true;
}

get("taskMenu").addEventListener("pointerenter", showTaskPopup);
get("taskMenu").addEventListener("pointerleave", scheduleTaskPopupHide);

// ---------- Unified Lightweight Frontend Sync ----------
async function syncJobs() {
  try {
    const data = await api("/api/jobs", undefined, { signal: AbortSignal.timeout(10000) });
    const nextMap = new Map();
    const nextOrder = [];
    let newlyCompleted = null;

    for (const item of data.jobs) {
      const prev = prevStatuses.get(item.id);
      if (prev && ACTIVE_STATUSES.has(prev) && item.status === "complete") {
        newlyCompleted = item;
      }
      prevStatuses.set(item.id, item.status);
      nextMap.set(item.id, item);
      nextOrder.push(item.id);
    }
    tasks = nextMap;
    taskOrder = nextOrder;

    if (mainTaskId && !tasks.has(mainTaskId)) {
      mainTaskId = null;
    }
    if (detailTaskId && !tasks.has(detailTaskId)) {
      detailTaskId = taskOrder[0] || null;
    }

    if (newlyCompleted) {
      showToast(`「${promptPrefix(newlyCompleted.prompt)}」已生成完成并保存到本机！`, 4200);
    }

    renderTaskLists();
    renderMainPanel();
    renderDetailPanel();

    const hasActive = nextOrder.some((id) => ACTIVE_STATUSES.has(tasks.get(id)?.status));
    scheduleNextSync(hasActive ? 1400 : 8000);
  } catch {
    scheduleNextSync(4000);
  }
}

function scheduleNextSync(delay) {
  clearTimeout(syncTimer);
  syncTimer = setTimeout(syncJobs, delay);
}

// Smooth 1-second local elapsed timer update
setInterval(() => {
  const hasActive = taskOrder.some((id) => ACTIVE_STATUSES.has(tasks.get(id)?.status));
  if (!hasActive) return;
  const mainSel = mainTaskId ? tasks.get(mainTaskId) : null;
  if (mainSel && ACTIVE_STATUSES.has(mainSel.status) && !get("mainElapsed").hidden) {
    get("mainElapsed").textContent = `已用时 ${taskElapsed(mainSel)}（含排队）`;
  }
  const detailSel = detailTaskId ? tasks.get(detailTaskId) : null;
  if (detailSel && ACTIVE_STATUSES.has(detailSel.status) && !get("detailElapsed").hidden) {
    get("detailElapsed").textContent = `已用时 ${taskElapsed(detailSel)}（含排队）`;
  }
  renderTaskLists();
}, 1000);

// ---------- Actions: Download, Open Folder, Reuse, Cancel, Retry, Delete ----------
function taskForScope(scope) {
  const id = scope === "detail" ? detailTaskId : mainTaskId;
  return id ? tasks.get(id) : null;
}

async function handleDownload(scope, feedbackId) {
  const task = taskForScope(scope);
  if (!task || !task.videoUrl) return;
  const fb = get(feedbackId);
  fb.hidden = true;
  const controls = window.pywebview?.api;
  if (!controls?.download_video) {
    // Graceful browser fallback when opened in a standalone browser window
    const a = document.createElement("a");
    a.href = task.downloadUrl;
    a.download = task.savedName || `MiniMax-H3-${task.id.slice(0, 8)}.mp4`;
    document.body.append(a);
    a.click();
    a.remove();
    return;
  }
  const btns = [get("mainDownloadBtn"), get("detailDownloadBtn"), get("mainChangeFolderBtn"), get("detailChangeFolderBtn")];
  btns.forEach((b) => { b.disabled = true; });
  try {
    const res = await controls.download_video(task.id);
    if (res.error) throw new Error(res.error);
    fb.textContent = res.exists ? `文件已在 ${res.path}` : `已下载到 ${res.path}`;
    fb.classList.add("feedback-ok");
    fb.hidden = false;
    showToast(res.exists ? "目标目录已有该视频" : "已下载到目标文件夹");
  } catch (err) {
    fb.textContent = err.message;
    fb.classList.remove("feedback-ok");
    fb.hidden = false;
  } finally {
    btns.forEach((b) => { b.disabled = false; });
  }
}

async function handleChangeFolder(feedbackId) {
  const controls = window.pywebview?.api;
  const fb = get(feedbackId);
  if (!controls?.choose_download_folder) {
    showToast("请在桌面窗口中更改默认下载文件夹。");
    return;
  }
  try {
    const res = await controls.choose_download_folder();
    if (res.error) throw new Error(res.error);
    if (res.folder) {
      if (config) config.downloadFolder = res.folder;
      const tip = `当前下载位置：${res.folder}`;
      get("mainChangeFolderBtn").title = tip;
      get("detailChangeFolderBtn").title = tip;
      fb.textContent = `下载位置已改为 ${res.folder}`;
      fb.classList.add("feedback-ok");
      fb.hidden = false;
      showToast("已记住新的下载位置");
    }
  } catch (err) {
    fb.textContent = err.message;
    fb.classList.remove("feedback-ok");
    fb.hidden = false;
  }
}

async function handleOpenLocation(scope) {
  const task = taskForScope(scope);
  if (!task) return;
  const controls = window.pywebview?.api;
  if (!controls?.open_file_location) {
    showToast(task.savedPath ? `文件位置：${task.savedPath}` : "仅桌面窗口支持定位文件");
    return;
  }
  const res = await controls.open_file_location(task.id);
  if (res?.error) showToast(res.error);
}

function reuseTaskParams(scope) {
  const task = taskForScope(scope);
  if (!task) return;
  if (task.prompt) {
    get("prompt").value = task.prompt;
    updateCharCount();
  }
  const p = task.params;
  if (p) {
    if (p.mode === "reference" || p.mode === "standard") setMode(p.mode);
    const presetKey = `${p.width}x${p.height}`;
    const hasPreset = ["768x448", "448x768", "640x640", "1280x736"].includes(presetKey);
    if (hasPreset) {
      setPreset(presetKey);
    } else if (p.width && p.height) {
      get("width").value = p.width;
      get("height").value = p.height;
      setPreset("custom");
    }
    if (p.frames) setFrames(p.frames);
    if (p.steps) get("steps").value = p.steps;
    if (p.sampler) get("sampler").value = p.sampler;
    if (p.scheduler) get("scheduler").value = p.scheduler;
    if (p.denoise !== undefined) get("denoise").value = p.denoise;
    if (typeof p.audio === "boolean") get("audio").checked = p.audio;
    if (p.refImageSize) get("refImageSize").value = p.refImageSize;
  }
  if (task.seed !== undefined && task.seed !== null) {
    get("seed").value = task.seed;
    get("advanced").open = true;
  }
  updateSummary();
  if (get("historyDialog").open) {
    get("historyDialog").close();
  }
  get("prompt").focus();
  showToast("已填入该任务的提示词、画幅、时长与种子");
}

async function handleRetryTask(scope) {
  const task = taskForScope(scope);
  if (!task) return;
  if (task.status === "auth" && !config?.connected) {
    openLogin(false);
    return;
  }
  try {
    await api(`/api/jobs/${task.id}/retry`, {});
    await syncJobs();
  } catch (err) {
    showToast(err.message);
  }
}

async function handleCancelTask(scope) {
  const task = taskForScope(scope);
  if (!task) return;
  try {
    await api(`/api/jobs/${task.id}/cancel`, {});
    showToast("已发送取消请求");
    await syncJobs();
  } catch (err) {
    showToast(err.message);
  }
}

function hideDeleteConfirm() {
  get("deleteConfirmWrap").hidden = true;
  get("detailDeleteBtn").hidden = false;
}

async function performDelete(deleteFile) {
  const task = taskForScope("detail");
  if (!task) return;
  try {
    await api(`/api/jobs/${task.id}${deleteFile ? "?deleteFile=1" : ""}`, undefined, { method: "DELETE" });
    hideDeleteConfirm();
    showToast(deleteFile ? "已删除记录与本地视频" : "已移除记录");
    await syncJobs();
  } catch (err) {
    showToast(err.message);
  }
}

// ---------- Submit ----------
async function submit() {
  if (sending || !config) return;
  const prompt = get("prompt").value.trim();
  if (!prompt) {
    showError("formError", "请写一句你想生成的画面。");
    get("prompt").focus();
    return;
  }
  if (!get("generator").checkValidity()) {
    get("advanced").open = true;
    get("generator").reportValidity();
    return;
  }
  if (currentMode === "standard" && slotImages.last && !slotImages.first) {
    showError("formError", "使用尾帧时，请同时添加首帧。");
    return;
  }
  if (currentMode === "reference" && refItems.length === 0) {
    showError("formError", "多图参考模式请至少添加 1 张参考图片。");
    return;
  }
  if (!config.connected) {
    openLogin(true);
    return;
  }

  sending = true;
  showError("formError");
  updateGenerateButton();
  const [width, height] = dimensions();
  const payload = {
    mode: currentMode,
    prompt,
    width,
    height,
    frames: Number(get("frames").value),
    steps: get("steps").valueAsNumber,
    seed: get("seed").value ? get("seed").valueAsNumber : null,
    sampler: get("sampler").value,
    scheduler: get("scheduler").value,
    denoise: get("denoise").valueAsNumber,
    audio: get("audio").checked,
  };
  try {
    if (currentMode === "standard") {
      [payload.firstImage, payload.lastImage] = await Promise.all([
        encodeImageFile(slotImages.first?.file),
        encodeImageFile(slotImages.last?.file),
      ]);
    } else {
      payload.refImageSize = get("refImageSize").value;
      payload.refImages = await Promise.all(refItems.map((it) => encodeImageFile(it.file)));
    }
    const created = await api("/api/jobs", payload);
    mainTaskId = created.id;
    detailTaskId = created.id;
    get("mainDownloadFeedback").hidden = true;
    showToast("任务已提交，可继续输入下一条");
    await syncJobs();
  } catch (error) {
    showError("formError", error.message);
    if (error.status === 401) {
      setConnection({ ...config, connected: false });
      openLogin(true);
    }
  } finally {
    sending = false;
    updateGenerateButton();
  }
}

// ---------- Login & Server Status ----------
function openLogin(continueAfter) {
  if (!config) return;
  generateAfterLogin = continueAfter;
  get("baseUrl").value = config.baseUrl || "";
  get("username").value = config.username || "";
  get("password").value = "";
  get("remember").checked = config.remembered || !config.connected;
  get("useProxy").checked = Boolean(config.useProxy);
  get("password").placeholder = (config.connected && config.authMode === "basic")
    ? "保持当前密码可留空（仅改代理或地址）"
    : "无认证可留空";
  get("loginButton").textContent = continueAfter ? "连接并生成" : (config.connected ? "保存 / 重新连接" : "连接");
  showError("loginError");
  get("loginDialog").showModal();
  (config.baseUrl ? get("password") : get("baseUrl")).focus();
}

async function refreshServer() {
  const button = get("refreshServer");
  button.disabled = true;
  get("serverSummary").textContent = "正在查询原站…";
  try {
    const status = await api("/api/server-status", undefined, { signal: AbortSignal.timeout(15000) });
    let summary = `服务器可用 · ${status.pending} 条排队 · ${status.running} 条正在生成`;
    if (!status.mine.length) summary += "。你当前没有排队或运行中的任务。";
    get("serverSummary").textContent = summary;
    get("wsStatusHint").textContent = status.wsConnected ? "实时进度通道已连接" : "HTTP 轮询模式";

    const metrics = get("serverMetrics");
    let showMetrics = false;
    if (status.gpu) {
      get("gpuName").textContent = status.gpu.name;
      get("gpuText").textContent = `显存 ${status.gpu.vramUsedGB} / ${status.gpu.vramTotalGB} GB (${status.gpu.vramPercent}%)`;
      get("gpuBar").style.width = `${status.gpu.vramPercent}%`;
      get("gpuMetric").hidden = false;
      showMetrics = true;
    } else {
      get("gpuMetric").hidden = true;
    }
    if (status.ram) {
      get("ramText").textContent = `${status.ram.usedGB} / ${status.ram.totalGB} GB (${status.ram.percent}%)`;
      get("ramBar").style.width = `${status.ram.percent}%`;
      get("ramMetric").hidden = false;
      showMetrics = true;
    } else {
      get("ramMetric").hidden = true;
    }
    if (status.estWaitSeconds > 0) {
      get("serverEstWait").textContent = `按近期均值（约 ${formatDuration(status.avgGenSeconds)}/条）估算，新任务预计等待约 ${formatDuration(status.estWaitSeconds)}`;
      get("serverEstWait").hidden = false;
      showMetrics = true;
    } else {
      get("serverEstWait").hidden = true;
    }
    metrics.hidden = !showMetrics;

    const posList = get("serverPositions");
    posList.replaceChildren();
    for (const entry of status.mine) {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      const state = entry.running ? "正在生成" : `排队第 ${entry.position} 名`;
      btn.textContent = `${promptPrefix(entry.prompt || tasks.get(entry.id)?.prompt)} · ${state}`;
      btn.addEventListener("click", () => {
        get("serverDialog").close();
        openTaskScreen(entry.id);
      });
      li.append(btn);
      posList.append(li);
    }
  } catch (error) {
    get("serverMetrics").hidden = true;
    get("serverPositions").replaceChildren();
    get("serverSummary").textContent = error.status === 401
      ? "连接原站后可以查询服务器状态。"
      : "服务器暂时不可用，无法取得队列状态。";
    get("wsStatusHint").textContent = "";
  } finally {
    button.disabled = false;
  }
}

// ---------- Tooltips ----------
const tooltip = get("fieldHelp");
let helpAnchor = null;
let hideHelpTimer = null;

function hideHelp() {
  clearTimeout(hideHelpTimer);
  helpAnchor?.removeAttribute("aria-describedby");
  helpAnchor = null;
  tooltip.hidden = true;
}
function showHelp(button) {
  hideHelp();
  helpAnchor = button;
  tooltip.textContent = button.dataset.help;
  tooltip.hidden = false;
  button.setAttribute("aria-describedby", tooltip.id);
  const anchor = button.getBoundingClientRect();
  const left = Math.max(12, Math.min(anchor.left, window.innerWidth - tooltip.offsetWidth - 12));
  const below = anchor.bottom + 6;
  const top = below + tooltip.offsetHeight + 12 <= window.innerHeight
    ? below : Math.max(12, anchor.top - tooltip.offsetHeight - 6);
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
}
function scheduleHelpHide() {
  clearTimeout(hideHelpTimer);
  hideHelpTimer = setTimeout(hideHelp, 180);
}
for (const button of document.querySelectorAll(".help")) {
  button.addEventListener("pointerenter", () => showHelp(button));
  button.addEventListener("pointerleave", scheduleHelpHide);
  button.addEventListener("focus", () => showHelp(button));
  button.addEventListener("blur", hideHelp);
  button.addEventListener("click", () => showHelp(button));
}
tooltip.addEventListener("pointerenter", () => clearTimeout(hideHelpTimer));
tooltip.addEventListener("pointerleave", scheduleHelpHide);
window.addEventListener("resize", hideHelp);
window.addEventListener("scroll", hideHelp);
document.addEventListener("pointerdown", (e) => { if (!e.target.closest(".help, #fieldHelp")) hideHelp(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && helpAnchor) hideHelp(); });

// ---------- Event Listeners ----------
function updateCharCount() {
  const len = get("prompt").value.length;
  get("charCount").textContent = `${len} / 8000`;
  get("clearPrompt").hidden = len === 0;
  checkPromptMismatch();
}

get("modeStandard").addEventListener("click", () => setMode("standard"));
get("modeReference").addEventListener("click", () => setMode("reference"));
get("prompt").addEventListener("input", updateCharCount);
get("prompt").addEventListener("keydown", (e) => {
  if (e.ctrlKey && e.key === "Enter") {
    e.preventDefault();
    get("generator").requestSubmit(get("generate"));
  }
});
get("example").addEventListener("click", () => {
  get("prompt").value = currentMode === "reference" ? REFERENCE_EXAMPLE : STANDARD_EXAMPLE;
  updateCharCount();
  get("prompt").focus();
});
get("clearPrompt").addEventListener("click", () => {
  get("prompt").value = "";
  updateCharCount();
  get("prompt").focus();
});
for (const chip of get("promptChips").querySelectorAll(".chip")) {
  chip.addEventListener("click", () => {
    const ta = get("prompt");
    const add = chip.dataset.append;
    if (!ta.value.includes(add.replace(/^，/, ""))) {
      ta.value = (ta.value.trim() ? ta.value.trimEnd() + add : add.replace(/^，/, ""));
      updateCharCount();
    }
    ta.focus();
  });
}
get("applyMismatch").addEventListener("click", () => { if (mismatchAction) mismatchAction(); });

for (const btn of get("presetPills").querySelectorAll(".pill")) {
  btn.addEventListener("click", () => setPreset(btn.dataset.preset));
}
for (const btn of get("durationPills").querySelectorAll(".pill")) {
  btn.addEventListener("click", () => setFrames(btn.dataset.frames));
}
for (const id of ["frames", "width", "height", "steps", "audio"]) {
  get(id).addEventListener("input", updateSummary);
  get(id).addEventListener("change", updateSummary);
}
get("reset").addEventListener("click", resetSettings);

// Standard image inputs & drag-drop
for (const slot of ["first", "last"]) {
  const inp = get(slot + "Image");
  inp.addEventListener("change", () => {
    if (inp.files[0]) setSlotFile(slot, inp.files[0]);
  });
  get(slot === "first" ? "removeFirst" : "removeLast").addEventListener("click", () => clearSlot(slot));
  const zone = get(slot + "DropZone");
  zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("dragover"); });
  zone.addEventListener("dragleave", () => zone.classList.remove("dragover"));
  zone.addEventListener("drop", (e) => {
    e.preventDefault();
    zone.classList.remove("dragover");
    const f = e.dataTransfer?.files?.[0];
    if (f) setSlotFile(slot, f);
  });
}
get("matchAspectBtn").addEventListener("click", () => {
  if (!slotImages.first) return;
  const [mw, mh] = computeMatchedSize(slotImages.first.width, slotImages.first.height);
  const key = `${mw}x${mh}`;
  if (["768x448", "448x768", "640x640", "1280x736"].includes(key)) {
    setPreset(key);
  } else {
    get("width").value = mw;
    get("height").value = mh;
    setPreset("custom");
  }
  showToast(`已按首帧比例匹配画幅 ${mw} × ${mh}`);
  updateAspectMatchBar();
});

// Reference images input & drag-drop
get("refImagesInput").addEventListener("change", (e) => {
  if (e.target.files?.length) addRefFiles(Array.from(e.target.files));
  e.target.value = "";
});
const refDrop = get("refDropZone");
refDrop.addEventListener("dragover", (e) => { e.preventDefault(); refDrop.classList.add("dragover"); });
refDrop.addEventListener("dragleave", () => refDrop.classList.remove("dragover"));
refDrop.addEventListener("drop", (e) => {
  e.preventDefault();
  refDrop.classList.remove("dragover");
  if (e.dataTransfer?.files?.length) addRefFiles(Array.from(e.dataTransfer.files));
});

// Global Ctrl+V clipboard image paste
document.addEventListener("paste", (e) => {
  const items = e.clipboardData?.items;
  if (!items) return;
  const imageFiles = [];
  for (const item of items) {
    if (item.kind === "file" && item.type.startsWith("image/")) {
      const f = item.getAsFile();
      if (f) imageFiles.push(f);
    }
  }
  if (!imageFiles.length) return;
  e.preventDefault();
  if (currentMode === "reference") {
    addRefFiles(imageFiles);
    showToast(`已粘贴 ${imageFiles.length} 张参考图`);
  } else {
    const slot = !slotImages.first ? "first" : (!slotImages.last ? "last" : "first");
    setSlotFile(slot, imageFiles[0]);
    showToast(`已粘贴到${slot === "first" ? "首帧" : "尾帧"}图片`);
  }
});

// Form submit
get("generator").addEventListener("submit", (e) => { e.preventDefault(); submit(); });

// Main & Detail action buttons
get("mainDownloadBtn").addEventListener("click", () => handleDownload("main", "mainDownloadFeedback"));
get("mainChangeFolderBtn").addEventListener("click", () => handleChangeFolder("mainDownloadFeedback"));
get("mainOpenFolderBtn").addEventListener("click", () => handleOpenLocation("main"));
get("mainReuseBtn").addEventListener("click", () => reuseTaskParams("main"));
get("mainRetryBtn").addEventListener("click", () => handleRetryTask("main"));
get("mainCancelBtn").addEventListener("click", () => handleCancelTask("main"));

get("detailDownloadBtn").addEventListener("click", () => handleDownload("detail", "detailDownloadFeedback"));
get("detailChangeFolderBtn").addEventListener("click", () => handleChangeFolder("detailDownloadFeedback"));
get("detailOpenFolderBtn").addEventListener("click", () => handleOpenLocation("detail"));
get("detailReuseBtn").addEventListener("click", () => reuseTaskParams("detail"));
get("detailRetryBtn").addEventListener("click", () => handleRetryTask("detail"));
get("detailCancelBtn").addEventListener("click", () => handleCancelTask("detail"));
get("copyPromptBtn").addEventListener("click", async () => {
  const txt = taskForScope("detail")?.prompt;
  if (!txt) return;
  try {
    await navigator.clipboard.writeText(txt);
    showToast("提示词已复制到剪贴板");
  } catch {
    showToast("复制失败，请手动选中复制");
  }
});

get("detailDeleteBtn").addEventListener("click", () => {
  get("detailDeleteBtn").hidden = true;
  get("deleteConfirmWrap").hidden = false;
});
get("cancelDeleteBtn").addEventListener("click", hideDeleteConfirm);
get("confirmDeleteRecordBtn").addEventListener("click", () => performDelete(false));
get("confirmDeleteAllBtn").addEventListener("click", () => performDelete(true));

// Video preview error fallback
for (const vid of [get("mainVideo"), get("detailVideo")]) {
  vid.addEventListener("error", () => {
    if (vid.getAttribute("src")) {
      vid.hidden = true;
      showToast("视频预览失败，但可直接下载或点击「打开位置」用本地播放器播放。");
    }
  });
}

// Task Center dialog & filters
get("openHistory").addEventListener("click", () => openTaskScreen(detailTaskId || taskOrder[0]));
get("closeHistory").addEventListener("click", () => get("historyDialog").close());
get("historyDialog").addEventListener("close", () => {
  get("detailVideo").pause();
  hideTaskPopup();
  hideDeleteConfirm();
  renderMainPanel();
});
for (const tab of get("taskFilterTabs").querySelectorAll(".filter-tab")) {
  tab.addEventListener("click", () => {
    currentFilter = tab.dataset.filter;
    for (const b of get("taskFilterTabs").querySelectorAll(".filter-tab")) {
      b.classList.toggle("active", b === tab);
    }
    renderTaskLists();
  });
}

// Server dialog with auto-refresh while open
get("openServer").addEventListener("click", () => {
  get("serverDialog").showModal();
  refreshServer();
  clearInterval(serverRefreshTimer);
  serverRefreshTimer = setInterval(() => {
    if (get("serverDialog").open && !get("refreshServer").disabled) refreshServer();
  }, 4500);
});
get("refreshServer").addEventListener("click", refreshServer);
get("closeServer").addEventListener("click", () => get("serverDialog").close());
get("serverDialog").addEventListener("close", () => clearInterval(serverRefreshTimer));

// Login dialog
get("connection").addEventListener("click", () => openLogin(false));
get("closeDialog").addEventListener("click", () => get("loginDialog").close());
get("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const loginBtn = get("loginButton");
  loginBtn.disabled = true;
  get("logout").disabled = true;
  showError("loginError");
  try {
    const pwd = get("password").value;
    const uname = get("username").value.trim();
    const bUrl = get("baseUrl").value.trim();
    let res;
    if (!pwd && config?.connected && config.authMode === "basic" && uname === config.username && bUrl === config.baseUrl) {
      res = await api("/api/settings", {
        baseUrl: bUrl,
        useProxy: get("useProxy").checked,
      });
    } else {
      res = await api("/api/login", {
        baseUrl: bUrl,
        username: uname,
        password: pwd,
        remember: get("remember").checked,
        useProxy: get("useProxy").checked,
      });
    }
    setConnection(res);
    get("password").value = "";
    get("loginDialog").close();
    showToast("已连接到 ComfyUI 服务器");
    await syncJobs();
    if (generateAfterLogin) await submit();
  } catch (error) {
    showError("loginError", error.message);
  } finally {
    loginBtn.disabled = false;
    get("logout").disabled = false;
  }
});
get("logout").addEventListener("click", async () => {
  try {
    setConnection(await api("/api/logout", {}));
    get("loginDialog").close();
    showToast("已断开连接并清除保存的密码");
    await syncJobs();
  } catch (error) {
    showError("loginError", error.message);
  }
});

// ---------- Initialize ----------
async function initialize() {
  try {
    const settings = await api("/api/config");
    setConnection(settings);
    const frames = Array.from({ length: 15 }, (_, i) => 124 + i * 17);
    addOptions("frames", frames.map((v) => [
      v, `约 ${Number((v / 24).toFixed(1))} 秒（${v} 帧）` + (v === 362 ? " · 原站示例" : "")
    ]), config.defaults.frames);
    addOptions("sampler", config.samplers.map((n) => [n, n]), config.defaults.sampler);
    addOptions("scheduler", config.schedulers.map((n) => [n, n]), config.defaults.scheduler);
    resetSettings();
    updateCharCount();
    await syncJobs();
  } catch {
    showError("formError", "工具启动失败，请关闭后重新打开。");
  }
}

initialize();
