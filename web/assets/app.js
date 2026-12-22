"use strict";

const $ = id => document.getElementById(id);
const labels = {new:"新建任务", queue:"任务队列", history:"任务历史", models:"模型管理", settings:"系统设置", job:"任务详情", result:"结果预览"};
const stages = [
  {key:"asr", role:"asr", label:"语音识别", hint:"生成带时间戳的文本"},
  {key:"correction", role:"llm", label:"文本纠错", hint:"修正识别文本"},
  {key:"plan", role:"embedding", label:"语义向量", hint:"辅助章节切点规划"},
  {key:"describe", role:"llm", label:"内容导读", hint:"生成章节导读"},
  {key:"titles", role:"llm", label:"标题生成", hint:"生成切片标题"}
];
const statusNames = {queued:"排队中", running:"处理中", done:"已完成", completed:"已完成", pending:"等待中",
  failed:"失败", cancelled:"已取消", interrupted:"已中断"};
const phaseNames = {prepare:"预处理", asr:"语音识别", correction:"文本纠错", plan:"语义规划", describe:"内容导读", titles:"标题生成", export:"导出结果"};
const roleNames = {asr:"语音识别", embedding:"语义向量", llm:"语言模型"};
const state = {page:"new", id:"", models:[], manager:null, bootstrap:null, presets:[],
  choices:{}, items:[], mode:"single", options:{}, uploading:0, ready:false, resultIndex:0, requestSerial:0,
  offsets:{queue:0,history:0}};
let toastTimer, pollBusy = false, pollFailures = 0, nextPollAt = 0;

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null) continue;
    if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2), value);
    else if (key === "class") node.className = value;
    else if (["checked","disabled","selected","multiple","controls","required","open"].includes(key)) node[key] = Boolean(value);
    else if (key === "value") node.value = value;
    else node.setAttribute(key, String(value));
  }
  for (const child of children.flat(Infinity)) {
    if (child !== null && child !== undefined && child !== false) node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "icon"); svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", "#i-" + name); svg.append(use); return svg;
}
function toast(message) {
  $("toast").textContent = message; $("toast").classList.add("visible");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => $("toast").classList.remove("visible"), 4200);
}
function act(fn) {
  return async event => {
    try { await fn(event); } catch (error) { toast(error.message || String(error)); }
  };
}
function button(text, fn, cls="secondary", glyph="", extra={}) {
  return el("button", Object.assign({type:"button", class:cls, onclick:act(fn)}, extra), glyph && icon(glyph), text);
}
function link(text, href, glyph="", cls="button", extra={}) {
  return el("a", Object.assign({class:cls, href}, extra), glyph && icon(glyph), text);
}
async function api(path, method="GET", body, extra={}) {
  const headers = Object.assign({"X-AutoSlice-CSRF":"1"}, extra);
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch(path, {method, headers, credentials:"same-origin",
      body:body === undefined ? undefined : JSON.stringify(body)});
  } catch (_) { throw new Error("无法连接服务，请检查服务状态"); }
  if (response.status === 401 && path !== "/ui/session") { showLogin(); throw new Error("请重新登录"); }
  let data;
  try { data = await response.json(); } catch (_) { throw new Error("服务器返回了无法读取的响应"); }
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "请求失败 · " + response.status);
  return data;
}
function showLogin() {
  if (!$("login-dialog").open) $("login-dialog").showModal();
}
function modal(title, body, actions=[]) {
  $("modal-title").textContent = title;
  $("modal-body").replaceChildren(body);
  $("modal-actions").replaceChildren(...actions);
  if (!$("modal").open) $("modal").showModal();
}
function closeModal() { if ($("modal").open) $("modal").close(); }
function heading(title, description, eyebrow="") {
  return el("div",{class:"page-heading"}, eyebrow && el("div",{class:"eyebrow"},eyebrow),
    el("h1",{},title), el("p",{},description));
}
function section(num, title, desc, ...content) {
  return el("section",{class:"card"},el("div",{class:"section-head"},el("span",{class:"section-number"},num),
    el("div",{},el("h2",{},title),el("p",{},desc))), ...content);
}
function bytes(n) {
  if (!Number.isFinite(n)) return "大小未知";
  if (n >= 1073741824) return (n / 1073741824).toFixed(1) + " GB";
  if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
  return Math.max(1, Math.round(n / 1024)) + " KB";
}
function duration(n) {
  if (typeof n !== "number" || !Number.isFinite(n)) return "—";
  const sec = Math.max(0, Math.floor(n));
  return [Math.floor(sec / 3600), Math.floor(sec / 60) % 60, sec % 60].map(v => String(v).padStart(2,"0")).join(":");
}
function dateTime(t) { return t ? new Date(t * 1000).toLocaleString("zh-CN", {hour12:false}) : "—"; }
function clone(obj) { return JSON.parse(JSON.stringify(obj)); }
function randomId() {
  const b = new Uint8Array(16); crypto.getRandomValues(b);
  return Array.from(b, x => x.toString(16).padStart(2,"0")).join("");
}
function statusTag(s) {
  const kind = s === "done" || s === "completed" || s === "running" ? "accent" : s === "failed" ? "error" : s === "cancelled" ? "warn" : "";
  return el("span",{class:"tag " + kind},statusNames[s] || s || "未知");
}
function modelFor(id) { return state.models.find(m => m.id === id); }
function defaultChoices() {
  const result = {};
  for (const stage of stages) {
    const m = state.models.find(x => x.role === stage.role && x.default) || state.models.find(x => x.role === stage.role);
    if (m) result[stage.key] = {id:m.id, parameters:{}};
  }
  return result;
}
function activeStage(key) {
  if (key === "correction" && state.bootstrap?.correction_mode === "off") return false;
  if (key === "describe" && state.options.timestamps_only && !state.options.descriptions) return false;
  if (key === "titles" && state.options.timestamps_only) return false;
  return true;
}
function modelDocument(choices) {
  const selected = {};
  for (const s of stages) if (activeStage(s.key) && choices[s.key]) selected[s.key] = clone(choices[s.key]);
  return {stages:selected};
}
function setConnected(ok, label) {
  $("connection").classList.toggle("offline", !ok);
  $("connection").lastElementChild.textContent = label;
}
async function refreshModels() {
  try {
    const data = await api("/v1/gui/models");
    state.models = data.models; state.manager = data.manager;
    setConnected(true,"服务在线");
  } catch (e) {
    state.manager = null; setConnected(false,"模型管理器离线"); throw e;
  }
}
async function refreshPresets() { state.presets = (await api("/v1/model-presets")).presets; }
async function initialize() {
  const session = await api("/ui/session");
  if (!session.authenticated) { showLogin(); return; }
  $("logout").classList.toggle("hidden", !session.key_required);
  state.bootstrap = await api("/v1/gui/bootstrap");
  state.options = clone(state.bootstrap.settings);
  state.mode = state.options.mode;
  await Promise.allSettled([refreshModels(), refreshPresets()]);
  state.choices = defaultChoices(); state.ready = true;
  if (state.options.preset && state.presets.includes(state.options.preset)) {
    try { await applyPreset(state.options.preset, false); } catch (e) { toast(e.message); }
  }
  route();
}
function navigate(page, id="") { location.hash = page + (id ? "/" + id : ""); }
function route() {
  if (!state.ready) return;
  const parts = location.hash.slice(1).split("/");
  const page = Object.hasOwn(labels, parts[0]) ? parts[0] : "new";
  const id = /^[0-9a-f]{12}$/.test(parts[1] || "") ? parts[1] : "";
  state.page = (page === "job" || page === "result") && !id ? "queue" : page;
  state.id = id; state.requestSerial++;
  $("crumb").textContent = labels[state.page];
  for (const b of $("navigation").querySelectorAll("button")) {
    const selected = b.dataset.page === state.page || (["job","result"].includes(state.page) && b.dataset.page === "history");
    b.classList.toggle("active", selected);
    if (selected) b.setAttribute("aria-current","page"); else b.removeAttribute("aria-current");
  }
  $("main").replaceChildren();
  if (state.page === "new") renderNew();
  else if (state.page === "queue" || state.page === "history") act(renderJobs)();
  else if (state.page === "job") act(renderJob)();
  else if (state.page === "result") act(renderResult)();
  else if (state.page === "models") act(renderModels)();
  else if (state.page === "settings") renderSettings();
  window.scrollTo(0,0);
}
function modeControl(onChange, selected) {
  return el("div",{class:"segmented",role:"group","aria-label":"处理模式"},
    ...[["single","单视频"],["batch","批量处理"]].map(([key,label]) =>
      button(label, () => onChange(key), "segment" + (selected === key ? " selected" : ""), "", {"aria-pressed":selected === key})));
}
function fileInput() {
  const input = el("input",{type:"file",multiple:true,accept:"video/*,audio/*,.mkv,.ts,.flac,.m4a",class:"hidden",
    onchange:act(async e => { await uploadFiles(Array.from(e.target.files)); e.target.value = ""; })});
  return input;
}
function renderNew() {
  const input = fileInput();
  const drop = el("div",{class:"drop-zone"},el("div",{class:"drop-icon"},icon("upload")),
    el("strong",{},"拖放视频到此处"),el("p",{},"支持常见视频格式，也可添加音频素材"),
    el("div",{class:"button-row"},button("选择文件",() => input.click(),"primary small","upload"),
      button("浏览素材",() => browseMaterials(""),"secondary small","folder")));
  for (const type of ["dragenter","dragover"]) drop.addEventListener(type,e => {e.preventDefault(); drop.classList.add("dragging");});
  for (const type of ["dragleave","drop"]) drop.addEventListener(type,e => {e.preventDefault(); drop.classList.remove("dragging");});
  drop.addEventListener("drop",act(e => uploadFiles(Array.from(e.dataTransfer.files))));
  const sources = section("01","素材与处理方式","选择本机文件或容器内已授权的素材",
    el("div",{class:"mode-row"},el("span",{class:"field-label"},"处理模式"),modeControl(key => {
      if (key === "single" && state.items.length > 1) { toast("单视频模式请只保留一个素材"); return; }
      state.mode = key; renderNew();
    },state.mode)),drop,input,el("div",{id:"sources",class:"file-list"}));
  const models = section("02","模型与参数","按处理阶段选择已注册模型",
    el("div",{id:"model-fields",class:"model-grid"}),
    el("div",{id:"presets",class:"preset-row"}));
  const options = section("03","输出设置","设置切片规则与输出内容", optionFields(state.options, () => {renderModelFields(); renderSummary();}));
  const summary = el("aside",{class:"card summary",id:"summary"});
  $("main").replaceChildren(heading("新建任务","配置素材、模型与输出规则，检查执行计划后启动。","任务工作台"),
    el("div",{class:"new-layout"},el("div",{class:"stack"},sources,models,options),summary,
      el("div",{class:"mobile-action",id:"mobile-action"})));
  renderSources(); renderModelFields(); renderPresets(); renderSummary();
}
function renderSources() {
  const box = $("sources"); if (!box) return;
  const rows = state.items.map((item,i) => el("div",{class:"file-row"},icon("film"),
    el("div",{class:"file-name"},item.name,el("small",{},bytes(item.size) + " · " + (item.upload_id ? "已上传" : "容器素材") + (item.model_config ? " · 独立模型配置" : ""))),
    button("配置",() => editItem(i),"text-button"),button("",() => {state.items.splice(i,1); renderSources(); renderSummary();},"icon-button","x",{"aria-label":"移除 " + item.name})));
  if (state.uploading) rows.push(el("div",{class:"inline-note"},"正在上传 " + state.uploading + " 个文件…"));
  box.replaceChildren(...rows);
}
async function uploadFiles(files) {
  if (!files.length) return;
  if (state.items.length + files.length > 100) throw new Error("每次最多添加 100 个素材");
  if (state.mode === "single" && state.items.length + files.length > 1) state.mode = "batch";
  state.uploading += files.length; renderSources(); renderSummary();
  const errors = [];
  for (const file of files) {
    try {
      if (file.size > state.bootstrap.max_upload_gb * 1073741824) throw new Error("超过上传大小限制");
      const response = await fetch("/v1/gui/uploads?" + new URLSearchParams({name:file.name}), {
        method:"POST", credentials:"same-origin", headers:{"X-AutoSlice-CSRF":"1","Content-Type":"application/octet-stream"}, body:file});
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || "上传失败");
      if (state.items.some(x => x.name === data.name && x.sha256 === data.sha256)) throw new Error("已添加相同素材");
      state.items.push(data);
    } catch (e) { errors.push(file.name + " · " + e.message); }
    state.uploading--; renderSources();
  }
  if (state.page === "new") renderNew();
  if (errors.length) toast(errors.join("；"));
}
async function browseMaterials(path) {
  const data = await api("/v1/gui/materials?" + new URLSearchParams({path}));
  const selected = new Map();
  const list = el("div",{class:"browser-list"});
  const entries = data.entries.map(entry => {
    if (entry.directory) return button(entry.name,() => browseMaterials(entry.path),"browser-entry","folder");
    const check = el("input",{type:"checkbox",onchange:e => {if (e.target.checked) selected.set(entry.path,entry); else selected.delete(entry.path);}});
    return el("label",{class:"browser-entry"},icon("film"),el("span",{class:"file-name"},entry.name,el("small",{},bytes(entry.size))),check);
  });
  list.append(...(entries.length ? entries : [el("p",{class:"empty"},"此目录没有可选素材")]));
  const body = el("div",{class:"stack"},el("div",{class:"toolbar"},el("span",{class:"mono"},data.path || "已授权的素材目录"),
    data.parent !== null && button("返回上级",() => browseMaterials(data.parent),"secondary small","folder")),list,
    data.truncated && el("p",{class:"muted"},"仅显示前 2000 项，请进入子目录。"));
  modal("浏览容器素材",body,[button("取消",closeModal),button("添加所选",() => {
    for (const entry of selected.values()) {
      if (state.items.length >= 100) break;
      if (!state.items.some(x => x.video_path === entry.path)) state.items.push({video_path:entry.path,name:entry.name,size:entry.size});
    }
    if (state.items.length > 1) state.mode = "batch";
    closeModal(); renderNew();
  },"primary","check")]);
}
const paramLabels = {
  asr_language:"识别语言", asr_min_segment:"最短分段秒数", asr_max_segment:"最长分段秒数",
  asr_min_silence:"最短静音秒数", asr_noise_db:"静音阈值", llm_max_tokens:"最大输出 Tokens",
  llm_context_limit:"上下文上限", llm_temperature:"温度", embedding_batch_size:"批次大小",
  accuracy:"精度等级", precision:"精度等级", sequence:"序列长度", temperature:"温度", tokens:"Tokens"
};
function isPrecisionParameter(name, spec) {
  return ["accuracy", "precision", "accuracy_level", "precision_level"].includes(name) ||
    ["--accuracy-level", "--precision", "--precision-level"].includes(spec.flag);
}
function stageField(stage, choices, changed) {
  const available = state.models.filter(m => m.role === stage.role);
  const choice = choices[stage.key];
  const current = choice && modelFor(choice.id);
  const select = el("select",{"aria-label":stage.label + "模型",disabled:!available.length,
    onchange:e => {choices[stage.key] = {id:e.target.value,parameters:{}}; field.replaceWith(stageField(stage,choices,changed)); changed();}});
  if (!available.length) select.append(el("option",{},"无可用注册模型"));
  for (const m of available) select.append(el("option",{value:m.id,selected:choice?.id === m.id},m.model_id + " · " + m.revision));
  const fields = current ? Object.entries(current.parameters || {}).map(([name,spec]) => {
    let input;
    const value = choice.parameters?.[name] ?? spec.default;
    const update = val => {choice.parameters ||= {}; choice.parameters[name] = val; changed();};
    if (spec.choices) {
      input = el("select",{onchange:e => update(spec.choices[e.target.selectedIndex])},
        ...spec.choices.map(v => el("option",{selected:v === value},String(v))));
    } else if (spec.type === "bool") {
      input = el("input",{type:"checkbox",checked:value,onchange:e => update(e.target.checked)});
    } else {
      input = el("input",{type:spec.type === "string" ? "text" : "number",value,
        min:spec.min,max:spec.max,step:spec.type === "int" ? "1" : "any",required:true,
        oninput:e => {if (e.target.validity.valid) update(spec.type === "string" ? e.target.value : Number(e.target.value));}});
    }
    const precision = isPrecisionParameter(name, spec);
    const field = el("label",{class:"field"},precision ? "精度等级" : paramLabels[spec.app] || paramLabels[name] || name,input,
      (spec.min !== undefined || spec.max !== undefined) && el("small",{}, "范围 " + (spec.min ?? "不限") + " – " + (spec.max ?? "不限")));
    return {precision, field};
  }) : [];
  const precisionFields = fields.filter(f => f.precision).map(f => f.field);
  const otherFields = fields.filter(f => !f.precision).map(f => f.field);
  const skipped = !activeStage(stage.key);
  const field = el("div",{class:"model-field"},el("div",{class:"model-top"},el("strong",{},stage.label),
    el("span",{class:"tag" + (skipped ? "" : " accent")},skipped ? "已跳过" : roleNames[stage.role])),
    skipped ? el("p",{class:"muted"},stage.hint + " · 当前设置不使用") : select,
    !skipped && precisionFields.length > 0 && el("div",{class:"precision-fields stack"},...precisionFields),
    !skipped && el("div",{class:"model-foot"},el("small",{},current ? stage.hint : "请检查 Model Manager"),
      otherFields.length > 0 && el("details",{},el("summary",{},"参数"),el("div",{class:"stack param-fields"},...otherFields))));
  return field;
}
function renderModelFields() {
  if (!$("model-fields")) return;
  $("model-fields").replaceChildren(...stages.map(s => stageField(s,state.choices,renderSummary)));
}
function renderPresets() {
  const box = $("presets"); if (!box) return;
  const select = el("select",{"aria-label":"模型预设",onchange:act(e => applyPreset(e.target.value))},
    el("option",{value:""},"选择模型预设"),...state.presets.map(n => el("option",{value:n,selected:n === state.options.preset},n)));
  box.replaceChildren(el("span",{class:"field-label"},"配置预设"),select,button("保存预设",savePreset,"secondary small","file"));
}
async function applyPreset(name, redraw=true) {
  if (!name) {state.options.preset = ""; return;}
  const data = await api("/v1/model-presets/" + encodeURIComponent(name));
  const snap = data.snapshot, choices = defaultChoices();
  for (const s of stages) {
    const model = snap.stages?.[s.key] || snap.models?.[s.role];
    if (model) choices[s.key] = {id:model.id,parameters:clone(model.parameters || {})};
  }
  state.choices = choices; state.options.preset = name;
  if (redraw) {renderModelFields(); renderPresets(); renderSummary(); toast("已应用预设 " + name);}
}
function savePreset() {
  const name = el("input",{type:"text",placeholder:"例如 lecture_zh",maxlength:64,required:true});
  modal("保存模型预设",el("label",{class:"field"},"预设名称",name,el("small",{},"使用英文字母、数字、下划线或连字符。相同名称会覆盖现有预设。")),
    [button("取消",closeModal),button("保存",async () => {
      if (!name.reportValidity()) return;
      if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(name.value)) throw new Error("预设名称格式无效");
      await api("/v1/model-presets/" + encodeURIComponent(name.value),"PUT",modelDocument(state.choices));
      state.options.preset = name.value; await refreshPresets(); closeModal(); renderPresets(); toast("预设已保存");
    },"primary","check")]);
}
function editItem(index) {
  const item = state.items[index], choices = clone(item.model_config || state.choices);
  const grid = el("div",{class:"model-grid"},...stages.map(s => stageField(s,choices,() => {})));
  modal("素材模型配置 · " + item.name,grid,[button("使用全局配置",() => {delete item.model_config; closeModal(); renderSources();}),
    button("保存配置",() => {
      if (!Array.from(grid.querySelectorAll("input")).every(i => i.reportValidity())) return;
      item.model_config = choices; closeModal(); renderSources(); renderSummary();
    },"primary","check")]);
}
function optionFields(options, changed) {
  if (!options.target) options.chapter_mode = "semantic";
  const chapter = el("select",{"aria-label":"章节策略",onchange:e => {
    options.chapter_mode = e.target.value;
    if (options.chapter_mode === "semantic") options.target = null;
    else if (!options.target) {options.target = [120,210]; targetMin.value = 120; targetMax.value = 210;}
    changed();
  }},...([["balanced","均衡"],["strict","严格"],["semantic","按话题"]] ).map(([v,l]) =>
    el("option",{value:v,selected:options.chapter_mode === v},l)));
  const useTarget = el("input",{type:"checkbox",checked:Array.isArray(options.target),disabled:options.chapter_mode === "semantic",
    onchange:e => {
      options.target = e.target.checked ? [120,210] : null;
      if (!options.target) {options.chapter_mode = "semantic"; chapter.value = "semantic";}
      updateTarget(); changed();
    }});
  const targetMin = el("input",{type:"number",min:"1",step:"1",required:true,value:options.target?.[0] || 120,
    oninput:e => {if (Array.isArray(options.target)) options.target[0] = Number(e.target.value); changed();}});
  const targetMax = el("input",{type:"number",min:"1",step:"1",required:true,value:options.target?.[1] || 210,
    oninput:e => {if (Array.isArray(options.target)) options.target[1] = Number(e.target.value); changed();}});
  const targetBox = el("div",{class:"field-grid"},el("label",{class:"field"},"最短秒数",targetMin),el("label",{class:"field"},"最长秒数",targetMax));
  function updateTarget() {
    targetBox.classList.toggle("hidden", !Array.isArray(options.target) || options.chapter_mode === "semantic");
    useTarget.checked = Array.isArray(options.target) && options.chapter_mode !== "semantic";
    useTarget.disabled = options.chapter_mode === "semantic";
  }
  chapter.addEventListener("change",() => {updateTarget();});
  updateTarget();
  const check = (key,label) => el("label",{class:"check"},el("input",{type:"checkbox",checked:options[key],
    disabled:key !== "timestamps_only" && !options.timestamps_only,
    onchange:e => {
      options[key] = e.target.checked;
      if (key === "timestamps_only" && !options[key]) {options.descriptions = false; options.no_subtitles = false;}
      if (key === "timestamps_only") updateChecks();
      changed();
    }}),label);
  const checks = el("div",{class:"checks"},check("timestamps_only","仅输出时间戳"),
    check("descriptions","时间戳模式生成导读"),check("no_subtitles","时间戳模式不输出字幕"));
  function updateChecks() {
    const keys = ["descriptions","no_subtitles"];
    Array.from(checks.querySelectorAll("input")).slice(1).forEach((input,i) => {
      input.disabled = !options.timestamps_only; input.checked = Boolean(options[keys[i]]);
    });
  }
  return el("div",{class:"stack"},el("label",{class:"field"},"章节策略",chapter),
    el("label",{class:"check"},useTarget,"设置目标时长"),targetBox,
    checks);
}
function renderSummary() {
  const box = $("summary"); if (!box) return;
  const timeline = el("ol",{class:"timeline"},...stages.map(s => {
    const model = modelFor(state.choices[s.key]?.id);
    return el("li",{},el("strong",{},s.label),el("small",{},activeStage(s.key) ? (model ? model.model_id + " · " + model.revision : "未选择") : "当前设置跳过"));
  }));
  const can = state.items.length > 0 && state.uploading === 0 && Boolean(state.manager) &&
    stages.every(s => !activeStage(s.key) || modelFor(state.choices[s.key]?.id));
  const previewButton = button("检查并预览计划",previewPlan,"primary full","arrow",{disabled:!can});
  box.replaceChildren(el("div",{class:"summary-head"},el("div",{class:"summary-title"},icon("layers"),el("h2",{},"执行概览")),
    el("p",{},"启动前核对模型与处理顺序")),
    el("div",{class:"summary-body"},
      el("div",{class:"summary-meta"},el("span",{class:"muted"},"处理模式"),el("span",{class:"tag accent"},state.mode === "single" ? "单视频" : "批量处理")),
      el("div",{class:"summary-meta"},el("span",{class:"muted"},"素材数量"),el("strong",{},state.items.length + " 个")),
      el("div",{class:"timeline-label"},state.items.some(i => i.model_config) ? "全局阶段与模型" : "阶段与模型"),timeline,
      state.items.some(i => i.model_config) && el("p",{class:"muted"},"部分素材使用独立模型配置。"),previewButton,
      !state.manager && button("重新连接",async () => {
        await refreshModels(); state.choices = Object.assign(defaultChoices(),state.choices); renderModelFields(); renderSummary();
      },"secondary full","refresh"),
      el("p",{class:"summary-note"},!state.manager ? "请先连接 Model Manager" : "预览通过后才会启动任务")));
  const mobile = $("mobile-action");
  if (mobile) mobile.replaceChildren(el("span",{class:"muted"},state.items.length + " 个素材"),
    button("检查并预览计划",previewPlan,"primary","arrow",{disabled:!can}));
}
function requestBody() {
  const items = state.items.map(item => {
    const row = item.upload_id ? {upload_id:item.upload_id} : {video_path:item.video_path};
    if (item.model_config) row.model_config = modelDocument(item.model_config);
    return row;
  });
  const o = state.options;
  return {mode:state.mode,items,model_config:modelDocument(state.choices),chapter_mode:o.chapter_mode,
    target:o.chapter_mode === "semantic" ? null : o.target,timestamps_only:o.timestamps_only,
    descriptions:o.descriptions,no_subtitles:o.no_subtitles};
}
function validateForm() {
  if (state.mode === "single" && state.items.length !== 1) throw new Error("单视频模式需要一个素材");
  if (state.options.target && (!(state.options.target[0] > 0) || !(state.options.target[1] > state.options.target[0])))
    throw new Error("最长时长必须大于最短时长");
  const fields = $("main").querySelectorAll("input[required]");
  for (const field of fields) if (!field.reportValidity()) throw new Error("请检查模型参数和输出设置");
}
async function previewPlan() {
  validateForm();
  const body = requestBody();
  modal("检查执行计划",el("p",{class:"muted"},"正在验证模型、权重、素材与缓存…"),[button("关闭",closeModal)]);
  let plan;
  try { plan = await api("/v1/gui/plan","POST",body); }
  catch (e) {modal("配置检查失败",el("p",{class:"error-text"},e.message),[button("关闭",closeModal)]); return;}
  if (!$("modal").open) return;
  const order = plan.model_load_order || [];
  const rows = (plan.phases || []).filter(p => p.action === "cached");
  const actions = {model:"模型推理",cached:"缓存命中",local:"本地处理"};
  const taskNames = new Map((plan.tasks || []).map(t => [t.id,(t.source || "").split(/[\\/]/).pop() || t.id]));
  const phaseRows = (plan.phases || []).map(p => el("tr",{},el("td",{},taskNames.get(p.task_id) || p.task_id?.slice(0,8) || "—"),
    el("td",{},phaseNames[p.phase] || p.phase),el("td",{},actions[p.action] || p.action),
    el("td",{},p.model ? p.model.model_id + " · " + p.model.revision : "—",
      p.model && el("div",{class:"mono muted"},JSON.stringify(p.model.parameters || {})))));
  const content = el("div",{class:"stack"},
    el("div",{class:"inline-note"}, plan.reuse_job_id ? "发现相同任务，将打开已有任务 " + plan.reuse_job_id :
      "配置检查通过 · " + (plan.tasks || []).length + " 个任务 · " +
      (state.mode === "single" ? "单视频" : "批量处理") + " · " + rows.length + " 个缓存阶段"),
    el("h3",{},"模型加载顺序"),
    order.length ? el("ol",{class:"timeline"},...order.map(m => el("li",{},el("strong",{},m.id + " · " + m.revision),
      el("small",{},(phaseNames[m.phase] || m.phase) + " · " + JSON.stringify(m.parameters || {})))))
      : el("p",{class:"muted"},"当前计划无需加载模型。"),
    el("details",{},el("summary",{},"查看各素材阶段"),el("div",{class:"table-wrap"},el("table",{},
      el("thead",{},el("tr",{},...["任务","阶段","操作","模型"].map(t => el("th",{},t)))),el("tbody",{},...phaseRows)))),
    el("details",{},el("summary",{},"查看任务模型配置"),el("pre",{},JSON.stringify((plan.tasks || []).map(t => ({
      source:taskNames.get(t.id),models:t.models,stages:t.stages})),null,2))),
    el("p",{class:"muted"},plan.note === undefined ? "" : "实际执行时会再次检查缓存与媒体状态。"));
  const key = randomId();
  let submitting = false;
  const start = button(plan.reuse_job_id ? "打开已有任务" : "确认并启动",async () => {
    if (submitting) return; submitting = true; start.disabled = true;
    try {
      const job = await api("/v1/gui/jobs","POST",body,{"Idempotency-Key":key});
      closeModal(); toast(job.gui_reused ? "已复用已有任务" : "任务已提交");
      state.items = []; navigate("job",job.id);
    } finally {submitting = false; start.disabled = false;}
  },"primary","play");
  modal("执行计划预览",content,[button("返回修改",closeModal),start]);
}
function tag(text, kind="") { return el("span",{class:"tag " + kind},text); }
function table(headers, rows) {
  return el("div",{class:"table-wrap"},el("table",{},el("thead",{},el("tr",{},...headers.map(h => el("th",{},h)))),el("tbody",{},...rows)));
}
async function renderJobs() {
  const page = state.page, serial = state.requestSerial;
  const offset = state.offsets[page] || 0;
  const data = await api("/v1/gui/jobs?" + new URLSearchParams({scope:page,offset:String(offset),limit:"50"}));
  if (serial !== state.requestSerial) return;
  if (offset && !data.jobs.length) {state.offsets[page] = Math.max(0,offset-50); return renderJobs();}
  const rows = data.jobs.map(j => el("tr",{},el("td",{},el("strong",{},j.name),el("div",{class:"mono muted"},j.id)),
    el("td",{},j.kind === "batch" ? "批量处理" : j.kind === "slice" ? "单视频" : j.kind),
    el("td",{},statusTag(j.status)),el("td",{},dateTime(j.created)),
    el("td",{},button("查看",() => navigate("job",j.id),"secondary small","arrow"))));
  $("main").replaceChildren(heading(labels[page],page === "queue" ? "查看正在执行和等待处理的任务。" : "查看已结束的任务、结果与日志。"),
    el("section",{class:"card"},el("div",{class:"toolbar"},el("h2",{},page === "queue" ? "运行队列" : "历史记录"),
      button("刷新",renderJobs,"secondary small","refresh")),
      rows.length ? table(["任务","模式","状态","创建时间","操作"],rows) : el("p",{class:"empty"},page === "queue" ? "当前没有排队或运行中的任务" : "暂无已结束的任务"),
      data.total > 50 && el("div",{class:"toolbar pagination"},el("span",{class:"muted"},"共 " + data.total + " 个任务"),
        el("div",{class:"button-row"},button("上一页",() => {state.offsets[page] -= 50; return renderJobs();},"secondary small","",{disabled:offset === 0}),
          button("下一页",() => {state.offsets[page] += 50; return renderJobs();},"secondary small","",{disabled:offset + 50 >= data.total})))));
}
function confirmAction(title, text, action, label="确认") {
  modal(title,el("p",{},text),[button("返回",closeModal),button(label,async () => {await action(); closeModal();},"primary")]);
}
function stat(label, value) { return el("div",{class:"detail-stat"},el("small",{},label),el("strong",{},value || "—")); }
function showTaskStages(task) {
  const rows = (task.phase_runs || []).map(r => el("tr",{},el("td",{},phaseNames[r.phase] || r.phase),
    el("td",{},statusNames[r.status] || r.status),el("td",{},r.model ? r.model.model_id + " · " + r.model.revision : "—"),
    el("td",{},duration(r.wall_seconds ?? r.seconds)),el("td",{},r.error || "")));
  const s = task.model_stats || {};
  const metrics = el("div",{class:"detail-grid"},
    stat("模型加载次数",s.loads === undefined ? "—" : String(s.loads)),
    stat("加载耗时",duration(s.load_seconds)),stat("推理耗时",duration(s.inference_seconds)),
    stat("HTTP 请求",s.http_requests === undefined ? "—" : String(s.http_requests)),
    stat("输入 Tokens",s.input_tokens == null ? "—" : String(s.input_tokens)),
    stat("输出 Tokens",s.output_tokens == null ? "—" : String(s.output_tokens)));
  modal("阶段记录 · " + (task.source_name || task.id),el("div",{class:"stack"},metrics,
    rows.length ? table(["阶段","状态","模型","耗时","错误"],rows) : el("p",{class:"muted"},"暂无阶段记录")),
    [button("关闭",closeModal)]);
}
function showSnapshot(job) {
  const p = job.params || {};
  const snapshots = job.kind === "batch" ? (p.items || []).map(i => ({name:i.source_name,models:i.model_snapshot})) :
    [{name:p.source_name,models:p.model_snapshot}];
  modal("任务配置快照",el("pre",{},JSON.stringify({options:p.options || {
    target:p.target,chapter_mode:p.chapter_mode,timestamps_only:p.timestamps_only,
    descriptions:p.descriptions,no_subtitles:p.no_subtitles},snapshots},null,2)),[button("关闭",closeModal)]);
}
async function renderJob() {
  const id = state.id, serial = state.requestSerial;
  const [detail, manager] = await Promise.all([api("/v1/gui/jobs/" + id + "/detail"),
    api("/v1/manager/status").catch(() => null)]);
  if (serial !== state.requestSerial) return;
  const job = detail.job, running = ["queued","running"].includes(job.status);
  const elapsed = (running ? Date.now()/1000 : job.updated) - job.created;
  const total = detail.tasks.reduce((sum,t) => sum + (t.phase_progress?.total || 0),0);
  const complete = detail.tasks.reduce((sum,t) => sum + (t.phase_progress?.completed || 0),0);
  const active = manager?.active_model;
  const op = manager?.operation;
  const modelState = op ? ({checking:"校验中",loading:"加载中",switching:"切换中",unloading:"释放中"}[op.state] || op.state) :
    manager?.model_process?.state === "ready" ? "已就绪" : manager?.model_process?.state === "starting" ? "加载中" : manager ? "未运行" : "状态不可用";
  const cache = detail.tasks.reduce((sum,t) => sum + (t.cache_hits || 0),0);
  const actions = [];
  if (running) actions.push(button("取消任务",() => confirmAction("取消任务","当前任务将停止，已保存的进度可用于恢复。",async () => {
    await api("/v1/jobs/" + id + "/cancel","POST"); toast("已请求取消"); await renderJob();
  },"取消任务"),"danger","x"));
  if (["failed","cancelled"].includes(job.status) && !detail.stopping) actions.push(button("恢复任务",() => confirmAction("恢复任务",
    "将使用保存的任务配置和检查点重新排队。",async () => {await api("/v1/jobs/" + id + "/resume","POST"); toast("已重新排队"); await renderJob();},"恢复"),"primary","refresh"));
  if (!running) actions.push(button("查看结果",() => navigate("result",id),"secondary","play"));
  actions.push(button("任务日志",() => showLogs(id),"secondary","file"));
  actions.push(button("配置快照",() => showSnapshot(job),"secondary","layers"));
  const rows = detail.tasks.map(t => {
    const retry = job.kind === "batch" && !running && ["failed","cancelled"].includes(t.status);
    return el("tr",{},el("td",{},t.source_name || t.id),el("td",{},statusTag(t.status)),
      el("td",{},phaseNames[t.current_phase] || "—"),el("td",{},t.phase_progress ? t.phase_progress.completed + " / " + t.phase_progress.total : "—"),
      el("td",{},t.error || "",button("阶段记录",() => showTaskStages(t),"secondary small"),
        retry && !detail.stopping && button("单项重试",async () => {
        await api("/v1/jobs/" + id + "/batch/retry","POST",{task_ids:[t.id]}); toast("已提交重试"); await renderJob();
      },"secondary small","refresh")));
  });
  $("main").replaceChildren(heading(job.name,"任务 " + id + " · " + dateTime(job.created)),
    el("section",{class:"card"},el("div",{class:"toolbar"},el("div",{class:"button-row"},statusTag(job.status),
      el("strong",{},detail.stopping ? "正在停止" : job.message || "")),
      el("div",{class:"button-row"},...actions)),
      el("div",{class:"detail-grid"},stat("当前阶段",running ? phaseNames[job.step] || job.step || "等待调度" : statusNames[job.status]),
        stat("运行模型",running && active ? active.model_id + " · " + active.revision : "—"),
        stat("模型状态",running ? modelState : "—"),stat("任务耗时",duration(elapsed)),
        stat("当前素材",running ? detail.tasks.find(t => t.id === job.current_task)?.source_name || "—" : "—"),
        stat("缓存命中",String(cache))),
      total ? el("div",{},el("p",{class:"muted"},"已完成阶段 " + complete + " / " + total),
        el("progress",{value:complete,max:total})) : el("p",{class:"muted"},"阶段进度尚未生成"),
      job.error && el("p",{class:"error-text"},job.error)),
    el("section",{class:"card detail-card"},el("h2",{},"素材处理状态"),
      rows.length ? table(["素材","状态","阶段","完成阶段","操作"],rows) :
        el("div",{},...detail.inputs.map(i => el("p",{class:"muted"},i.name)))));
}
async function showLogs(id) {
  const data = await api("/v1/gui/jobs/" + id + "/logs");
  if (!data.logs.length) {modal("任务日志",el("p",{class:"muted"},"日志尚未生成"),[button("关闭",closeModal)]); return;}
  const select = el("select",{"aria-label":"日志来源",onchange:act(() => loadLog())},
    ...data.logs.map(n => el("option",{value:n},n === "service" ? "服务日志" : "素材 " + n)));
  const pre = el("pre",{},"加载中…"), full = link("打开完整日志","#","","button small",{target:"_blank",rel:"noopener"});
  async function loadLog() {
    const url = "/v1/gui/jobs/" + id + "/log?" + new URLSearchParams({name:select.value});
    full.href = url;
    const response = await fetch(url,{headers:{Range:"bytes=-262144"},credentials:"same-origin"});
    if (!response.ok) throw new Error("日志读取失败");
    pre.textContent = await response.text();
  }
  modal("任务日志",el("div",{class:"stack"},select,el("p",{class:"muted"},"显示最近 256 KB，可打开完整日志。"),pre),
    [full,button("刷新",loadLog,"secondary","refresh"),button("关闭",closeModal)]);
  await loadLog();
}
function fileUrl(id,path,download=false) {
  return "/v1/gui/jobs/" + id + "/file?" + new URLSearchParams({path,...(download ? {download:"true"} : {})});
}
async function renderResult() {
  const id = state.id, serial = state.requestSerial;
  const [results, detail] = await Promise.all([api("/v1/gui/jobs/" + id + "/results"),api("/v1/gui/jobs/" + id + "/detail")]);
  if (serial !== state.requestSerial) return;
  const tasks = results.tasks;
  if (state.resultIndex >= tasks.length) state.resultIndex = 0;
  const holder = el("div",{class:"stack"});
  const select = el("select",{"aria-label":"选择结果素材",onchange:act(async e => {
    state.resultIndex = Number(e.target.value); await draw();
  })},...tasks.map((t,i) => el("option",{value:String(i),selected:i === state.resultIndex},t.name || t.id)));
  async function draw() {
    const task = tasks[state.resultIndex];
    if (!task) {holder.replaceChildren(el("p",{class:"empty"},"尚无可预览的结果")); return;}
    const input = detail.inputs.find(i => i.index === task.source_index);
    const meta = input ? await api("/v1/gui/jobs/" + id + "/sources/" + input.index).catch(() => null) : null;
    const stream = meta?.streams?.find(s => s.codec_type === "video");
    const info = el("div",{class:"detail-grid"},stat("原始素材",task.name),stat("时长",duration(meta?.duration)),
      stat("画面尺寸",stream ? stream.width + " × " + stream.height : "音频或未知"),stat("处理耗时",duration(task.active_seconds)));
    const player = el("div",{});
    function play(chapter) {
      const video = el("video",{class:"result-video",controls:true,preload:"metadata",src:fileUrl(id,chapter.video)});
      if (chapter.subtitle) video.append(el("track",{kind:"subtitles",label:"中文字幕",srclang:"zh",
        src:"/v1/gui/jobs/" + id + "/subtitle?" + new URLSearchParams({path:chapter.subtitle}),default:""}));
      player.replaceChildren(el("h3",{},chapter.title),video,
        link("下载视频",fileUrl(id,chapter.video,true),"download","button small"));
      player.scrollIntoView({behavior:"smooth",block:"nearest"});
    }
    const chapters = task.chapters.map(c => el("tr",{},el("td",{},c.index),el("td",{},c.title),
      el("td",{},duration(c.start) + " – " + duration(c.end)),el("td",{},el("div",{class:"button-row"},
        c.video && button("播放",() => play(c),"secondary small","play"),
        c.video && link("下载",fileUrl(id,c.video,true),"download","button small"),
        c.subtitle && button("字幕",async () => {
          const r = await fetch(fileUrl(id,c.subtitle),{credentials:"same-origin"});
          if (!r.ok) throw new Error("字幕读取失败");
          modal("字幕预览 · " + c.title,el("pre",{},await r.text()),[button("关闭",closeModal)]);
        },"secondary small","file")))));
    const files = task.files.filter(f => f.type !== ".mp4").map(f =>
      el("div",{class:"file-row"},icon("file"),el("span",{class:"file-name"},f.name,el("small",{},bytes(f.size))),
        link("下载",fileUrl(id,f.path,true),"download","button small")));
    holder.replaceChildren(el("section",{class:"card"},el("h2",{},"原始素材"),info),
      el("section",{class:"card"},el("h2",{},"切片列表"),chapters.length ?
        table(["序号","标题","时间范围","操作"],chapters) : el("p",{class:"empty"},"暂无切片"),player),
      el("section",{class:"card"},el("h2",{},"结果文件"),el("div",{class:"file-list"},...files)));
  }
  $("main").replaceChildren(heading("结果预览","查看切片、字幕和任务产物。"),
    el("div",{class:"stack"},el("section",{class:"card"},el("div",{class:"toolbar"},
      el("div",{class:"button-row"},button("返回任务",() => navigate("job",id),"secondary small","arrow"),
        button("任务日志",() => showLogs(id),"secondary small","file")),
      ["done","failed","cancelled"].includes(detail.job.status) && link("批量导出","/v1/gui/jobs/" + id + "/export","download","button small")),
      tasks.length > 1 && el("label",{class:"field"},"结果素材",select)),holder));
  await draw();
}
async function renderModels() {
  const serial = state.requestSerial;
  let failure = "";
  try {await refreshModels();} catch (e) {failure = e.message;}
  if (serial !== state.requestSerial) return;
  const manager = state.manager, active = manager?.active_model;
  const rows = failure ? [] : state.models.map(m => {
    const running = active && active.id === m.id;
    const validate = button("验证",async () => {
      const result = await api("/v1/gui/models/validate","POST",{role:m.role,id:m.id});
      toast(result.valid ? "权重与配置校验通过" : "校验未通过");
    },"secondary small","shield");
    return el("tr",{},el("td",{},el("strong",{},m.model_id),el("div",{class:"mono muted"},m.id)),
      el("td",{},m.revision),el("td",{},roleNames[m.role] || m.role),
      el("td",{},tag(({available:"文件存在",unavailable:"文件缺失",not_configured:"未配置"}[m.weights_status] || "未知"),
        m.weights_status === "available" ? "accent" : "warn")),
      el("td",{},running ? statusTag("running") : "未运行"),
      el("td",{},m.serve_configured === true ? "已配置" : "未确认"),el("td",{},validate));
  });
  const details = failure ? el("p",{class:"error-text"},failure) :
    rows.length ? table(["模型","版本","用途","权重缓存","运行状态","Serve","操作"],rows) : el("p",{class:"empty"},"没有注册模型");
  const params = failure ? [] : state.models.map(m => el("details",{class:"plan-block"},
    el("summary",{},m.model_id + " · " + m.revision),
    Object.keys(m.parameters || {}).length ? el("div",{class:"stack"},...Object.entries(m.parameters).map(([k,s]) =>
      el("p",{class:"mono"},k + " · " + s.type + " · 默认 " + JSON.stringify(s.default) +
        (s.min !== undefined ? " · 最小 " + s.min : "") + (s.max !== undefined ? " · 最大 " + s.max : "") +
        (s.choices ? " · 选项 " + s.choices.join(", ") : "")))) : el("p",{},"未注册可调参数")));
  $("main").replaceChildren(heading("模型管理","查看宿主机注册模型与管理器的实时状态。"),
    el("div",{class:"stack"},el("section",{class:"card"},
      el("div",{class:"toolbar"},el("h2",{},"模型注册表"),button("刷新",renderModels,"secondary small","refresh")),details),
      el("section",{class:"card"},el("h2",{},"调度策略"),
        el("p",{class:"inline-note"},state.bootstrap.scheduler),
        manager?.external_processes?.length || manager?.external_listeners?.length
          ? el("p",{class:"error-text"},"检测到外部进程或监听端口。管理器不会关闭外部进程。") : null),
      el("section",{class:"card"},el("h2",{},"注册参数"),...params)));
}
function renderSettings() {
  const options = clone(state.bootstrap.settings);
  const mode = modeControl(key => {options.mode = key; updateMode();},options.mode);
  function updateMode() {
    for (const b of mode.querySelectorAll("button")) {
      const selected = b.textContent === (options.mode === "single" ? "单视频" : "批量处理");
      b.classList.toggle("selected",selected); b.setAttribute("aria-pressed",String(selected));
    }
  }
  const preset = el("select",{"aria-label":"默认预设",onchange:e => {options.preset = e.target.value;}},
    el("option",{value:""},"无默认预设"),...state.presets.map(p => el("option",{value:p,selected:p === options.preset},p)));
  const form = el("div",{class:"stack"},el("label",{class:"field"},"默认处理模式",mode),
    el("label",{class:"field"},"默认模型预设",preset),optionFields(options,() => {}));
  $("main").replaceChildren(heading("系统设置","管理工作台默认值并查看服务配置。"),
    el("div",{class:"stack"},el("section",{class:"card"},el("h2",{},"新任务默认值"),form,
      el("div",{class:"button-row"},button("保存默认值",async () => {
        if (options.target && (!(options.target[0] > 0) || !(options.target[1] > options.target[0]))) throw new Error("目标时长无效");
        const data = await api("/v1/gui/settings","PUT",options);
        state.bootstrap.settings = data.settings; toast("默认值已保存");
      },"primary","check"))),
      el("section",{class:"card"},el("h2",{},"服务信息"),el("div",{class:"detail-grid"},
        stat("版本","V" + state.bootstrap.version),stat("纠错模式",state.bootstrap.correction_mode),
        stat("上传限制",state.bootstrap.max_upload_gb + " GB")),
        el("h3",{},"授权素材目录"),state.bootstrap.input_roots.length ?
          el("ul",{},...state.bootstrap.input_roots.map(p => el("li",{class:"mono"},p))) :
          el("p",{class:"muted"},"未配置目录，可使用文件上传。"),
        el("p",{class:"muted"},"素材目录和管理器连接由服务端配置。"))));
}
for (const b of $("navigation").querySelectorAll("button")) b.addEventListener("click",() => navigate(b.dataset.page));
$("modal-close").addEventListener("click",closeModal);
$("login-form").addEventListener("submit",act(async e => {
  e.preventDefault(); $("login-error").textContent = "";
  try {
    await api("/ui/session","POST",{key:$("login-key").value});
    $("login-key").value = ""; $("login-dialog").close(); await initialize();
  } catch (err) {$("login-error").textContent = err.message;}
}));
$("login-dialog").addEventListener("cancel",e => {if (!state.ready) e.preventDefault();});
$("logout").addEventListener("click",act(async () => {
  await api("/ui/session","DELETE"); state.ready = false; state.items = []; $("main").replaceChildren(); showLogin();
}));
window.addEventListener("hashchange",route);
window.addEventListener("online",() => {pollFailures = 0; nextPollAt = 0;});
setInterval(async () => {
  if (!state.ready || pollBusy || $("modal").open || $("login-dialog").open || document.hidden) return;
  if (Date.now() < nextPollAt) return;
  if (!["queue","history","job"].includes(state.page)) return;
  pollBusy = true;
  try {
    if (state.page === "job") await renderJob(); else await renderJobs();
    pollFailures = 0; nextPollAt = 0; setConnected(true,"服务在线");
  } catch (_) {
    pollFailures++; nextPollAt = Date.now() + Math.min(60000,4000 * Math.pow(2,pollFailures));
    setConnected(false,"服务连接中断");
  }
  finally {pollBusy = false;}
},4000);
act(initialize)();
