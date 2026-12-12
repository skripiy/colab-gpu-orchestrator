let dashboardState = null;
let editingExistingId = null;
let activeGdriveProfileId = null;
let settingsLoadedOnce = false;

const JOB_TEMPLATES = {
  cuda: `import platform, time
print("Node:", platform.node())
try:
    import torch
    print("PyTorch:", torch.__version__, "| CUDA available:", torch.cuda.is_available())
    if torch.cuda.is_available():
        print("GPU:", torch.cuda.get_device_name(0))
        x = torch.randn((4096, 4096), device="cuda")
        t0 = time.time()
        y = x @ x
        torch.cuda.synchronize()
        print(f"4096x4096 FP32 matmul finished in {(time.time()-t0)*1000:.2f} ms")
except ImportError:
    print("PyTorch not installed in this environment")
`,
  montecarlo: `import time, math
try:
    import torch
    device = "cuda" if torch.cuda.is_available() else "cpu"
    t0 = time.time()
    paths = 5_000_000
    steps = 30
    dt = 1.0 / 252.0
    drift = (0.12 - 0.5 * 0.35 ** 2) * dt
    vol = 0.35 * math.sqrt(dt)
    shocks = torch.randn((paths, steps), device=device) * vol + drift
    terminal = 100.0 * torch.exp(shocks.sum(dim=1))
    mean_price = terminal.mean().item()
    var_95 = torch.quantile(terminal, 0.05).item()
    print(f"Simulated {paths:,} paths on {device.upper()} in {time.time()-t0:.3f}s")
    print(f"Expected price: {mean_price:.2f} | 5% tail VaR level: {var_95:.2f}")
except Exception as e:
    print("Fallback CPU run:", e)
`,
};

function showToast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => { el.style.display = "none"; }, 3200);
}

async function apiFetch(path, options = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  const savedKey = localStorage.getItem("colab_orch_api_key") || "";
  if (savedKey) headers["X-API-Key"] = savedKey;
  const resp = await fetch(path, Object.assign({}, options, { headers }));
  if (resp.status === 401 && !window._authPromptActive) {
    window._authPromptActive = true;
    const entered = prompt("API-токен оркестратора (X-API-Key):");
    window._authPromptActive = false;
    if (entered != null) {
      localStorage.setItem("colab_orch_api_key", entered.trim());
      return apiFetch(path, options);
    }
  }
  if (!resp.ok) {
    let detail = resp.statusText;
    try {
      const errObj = await resp.json();
      detail = errObj.detail || errObj.error || JSON.stringify(errObj);
    } catch (_) {}
    throw new Error(detail);
  }
  return resp.json();
}

function switchTab(tabId) {
  document.querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabId);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === tabId);
  });
}

function copyText(txt) {
  navigator.clipboard.writeText(txt);
  showToast("Скопировано в буфер обмена");
}

function formatSec(sec) {
  if (sec == null) return "—";
  const s = Math.max(0, Math.round(sec));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m >= 60) {
    const h = Math.floor(m / 60);
    return `${h}ч ${m % 60}м`;
  }
  return `${m}м ${rem}с`;
}

function renderDashboard(data) {
  dashboardState = data;
  const modeBadge = document.getElementById("modeBadge");
  if (data.mode === "live") {
    modeBadge.className = "badge badge-live";
    modeBadge.textContent = "● LIVE (google-colab-cli)";
  } else {
    modeBadge.className = "badge badge-mock";
    modeBadge.textContent = "● SIMULATION (Тест без трат)";
  }

  // KPIs
  const latest = (data.usage && data.usage.latest) || {};
  const bal = latest.balance_cu != null ? Number(latest.balance_cu) : null;
  const rate = latest.burn_rate_cu_per_hr != null ? Number(latest.burn_rate_cu_per_hr) : 0;

  document.getElementById("kpiBalance").textContent = bal != null ? `${bal.toFixed(2)} CU` : "Н/Д";
  document.getElementById("kpiTier").textContent = latest.tier_name || "Нажмите «Обновить баланс»";
  const pct = bal != null ? Math.min(100, Math.max(3, (bal / 200) * 100)) : 0;
  document.getElementById("kpiBalanceBar").style.width = `${pct}%`;

  document.getElementById("kpiBurnRate").textContent = `${rate.toFixed(2)} CU/ч`;
  document.getElementById("kpiActiveCount").textContent = `Активных GPU-сессий: ${data.usage.active_sessions_count}`;

  const s24 = Number(data.usage.spent_24h_cu || 0).toFixed(2);
  const s30 = Number(data.usage.spent_30d_cu || 0).toFixed(2);
  document.getElementById("kpiSpent").textContent = `${s24} / ${s30} CU`;
  document.getElementById("kpiBudgetInfo").textContent =
    `Резерв: ${data.settings.min_balance_reserve_cu} CU | Лимит/сут: ${data.settings.max_daily_burn_cu} CU`;

  const zCount = (data.zombies || []).length;
  const zEl = document.getElementById("kpiZombies");
  zEl.textContent = String(zCount);
  zEl.style.color = zCount > 0 ? "var(--danger)" : "var(--success)";
  document.getElementById("kpiZombiesSub").textContent =
    zCount > 0 ? "Обнаружены сторонние сессии! Проверьте вкладку «Баланс»" : "Аккаунт чист, утечек юнитов нет";

  document.getElementById("rawUsagePre").textContent = latest.raw_output || "Нет снимков `colab usage`";

  renderZombies(data.zombies || []);
  renderProfiles(data.profiles || []);
  renderSessionsTable(data.recent_sessions || []);
  renderJobsTable(data.recent_jobs || []);
  renderEvents(data.events || []);

  if (activeGdriveProfileId) {
    const activeP = (data.profiles || []).find((x) => x.id === activeGdriveProfileId);
    if (activeP) renderGdriveModalList(activeP);
  }

  if (!settingsLoadedOnce) {
    populateSettingsForms(data.settings);
    settingsLoadedOnce = true;
  }
}

function renderProfiles(profiles) {
  const grid = document.getElementById("profilesGrid");
  const host = window.location.hostname || "127.0.0.1";

  grid.innerHTML = profiles.map((p) => {
    const sess = p.active_session;
    const isReady = sess && sess.status === "READY";
    const isBusy = sess && sess.status !== "READY";
    let badgeHtml = `<span class="badge badge-stopped">ОСТАНОВЛЕН</span>`;
    if (isReady) {
      badgeHtml = `<span class="badge badge-ready">● READY (${sess.gpu_type})</span>`;
    } else if (isBusy) {
      badgeHtml = `<span class="badge badge-busy">⟳ ${sess.status} (${sess.gpu_type})</span>`;
    }

    const endpointUrl = p.local_proxy_port > 0 ? `http://${host}:${p.local_proxy_port}` : "Только пакетный API";
    const proxyErr = p.proxy_state && p.proxy_state.error
      ? `<div style="color:var(--danger);font-size:0.78rem;">⚠ ${escapeHtml(p.proxy_state.error)}</div>`
      : "";

    let telemetryHtml = "";
    if (sess) {
      const g = sess.gpu_telemetry || {};
      telemetryHtml = `
        <div class="telemetry-box">
          <div><b>GPU:</b> ${escapeHtml(g.gpu_name || sess.gpu_type)}</div>
          <div><b>VRAM:</b> ${g.vram_used_mb ? `${Math.round(g.vram_used_mb)} / ${Math.round(g.vram_total_mb)} МБ` : "—"}</div>
          <div><b>Аптайм:</b> ${formatSec(sess.uptime_sec)} (~${sess.estimated_live_spent_cu} CU)</div>
          <div><b>До автогашения:</b> ${sess.idle_remaining_sec != null ? formatSec(sess.idle_remaining_sec) : "запуск..."}</div>
          <div><b>Запросов / Активных сокетов:</b> ${sess.requests_served} / ${sess.active_connections || 0}</div>
          <div><b>Кэш:</b> ${sess.gdrive_mounted ? "Google Drive" : "Локальный (/content)"}</div>
        </div>
      `;
    }

    return `
      <div class="profile-card ${isReady ? "active-gpu" : ""}">
        <div class="profile-top">
          <div>
            <h3 class="profile-title">${escapeHtml(p.name)}</h3>
            <div style="font-family:var(--mono);font-size:0.75rem;color:var(--text-muted);">id: ${escapeHtml(p.id)}</div>
          </div>
          ${badgeHtml}
        </div>

        <p class="profile-desc">${escapeHtml(p.description)}</p>

        <div class="endpoint-box">
          <span>Шлюз: <b>${escapeHtml(endpointUrl)}</b></span>
          ${p.local_proxy_port > 0 ? `<button class="btn-sm" onclick="copyText('${endpointUrl}')">Копировать</button>` : ""}
        </div>
        ${proxyErr}

        <div class="meta-tags">
          <span class="tag">GPU: ${escapeHtml((p.gpu_chain || []).join(" → "))}</span>
          ${p.high_mem ? `<span class="tag">High-RAM</span>` : ""}
          <span class="tag">Auto-Wake: ${p.auto_wake_on_traffic ? "ВКЛ" : "ВЫКЛ"}</span>
          <span class="tag">Idle TTL: ${formatSec(p.idle_ttl_sec)}</span>
          ${p.use_gdrive_cache ? `<span class="tag">GDrive Кэш</span>` : ""}
          <span class="tag">GDrive модели: ${(p.gdrive_models || []).length}</span>
        </div>

        ${telemetryHtml}

        <div class="card-actions">
          ${
            !sess
              ? `<button class="btn-success" onclick="startProfile('${p.id}')">▶ Поднять GPU</button>`
              : `<button class="btn-danger" onclick="stopProfile('${p.id}')">⏹ Сохранить кэш и погасить</button>
                 <button class="btn-sm" onclick="touchProfile('${p.id}')">⏱ Сбросить таймер</button>`
          }
          <button class="btn-sm" onclick="openGdriveModal('${p.id}')">📦 Модели GDrive (${(p.gdrive_models || []).length})</button>
          <button class="btn-sm" style="margin-left:auto;" onclick="openProfileModal('${p.id}')">✎ Настроить</button>
        </div>
      </div>
    `;
  }).join("");
}

function renderZombies(zombies) {
  const box = document.getElementById("zombieListContainer");
  if (!zombies.length) {
    box.innerHTML = `<div style="color:var(--success);font-size:0.85rem;margin-top:8px;">✓ Неучтённых активных Colab-рантаймов не обнаружено.</div>`;
    return;
  }
  box.innerHTML = zombies.map((z) => `
    <div style="display:flex;justify-content:space-between;align-items:center;padding:8px 10px;border:1px solid rgba(239,68,68,0.4);border-radius:8px;margin-top:8px;background:rgba(239,68,68,0.1);">
      <span>⚠ Зомби-сессия: <b>${escapeHtml(z.name)}</b> (${escapeHtml(z.gpu_type)})</span>
      <button class="btn-sm btn-danger" data-zombie="${escapeHtml(z.name)}" onclick="killZombie(this.dataset.zombie)">Погасить сейчас</button>
    </div>
  `).join("");
}

function renderSessionsTable(rows) {
  const tbody = document.getElementById("sessionsTableBody");
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:var(--text-muted);">Сессий пока не было</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map((r) => `
    <tr>
      <td style="font-family:var(--mono);">${escapeHtml(r.colab_session_name)}</td>
      <td>${escapeHtml(r.profile_id)}</td>
      <td><b>${escapeHtml(r.gpu_type)}</b>${r.high_mem ? " (High-RAM)" : ""}</td>
      <td>${escapeHtml(r.mode)}</td>
      <td>${escapeHtml(r.status)}${r.stop_reason ? ` <span style="color:var(--text-muted);">(${escapeHtml(r.stop_reason)})</span>` : ""}</td>
      <td>${r.requests_served || 0}</td>
      <td style="font-family:var(--mono);">${Number(r.estimated_spent_cu || 0).toFixed(4)} CU</td>
    </tr>
  `).join("");
}

function renderJobsTable(rows) {
  const tbody = document.getElementById("jobsTableBody");
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="6" style="color:var(--text-muted);">Задач пока не запускалось</td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map((j) => `
    <tr>
      <td style="font-family:var(--mono);">${escapeHtml(j.job_id)}</td>
      <td>${escapeHtml(j.gpu_requested)}</td>
      <td>${escapeHtml(j.status)}</td>
      <td>${j.returncode != null ? j.returncode : "—"}</td>
      <td style="font-family:var(--mono);">${Number(j.estimated_spent_cu || 0).toFixed(4)} CU</td>
      <td>${new Date(j.created_at * 1000).toLocaleTimeString()}</td>
    </tr>
  `).join("");
}

function renderEvents(events) {
  const box = document.getElementById("eventLogsBox");
  box.innerHTML = events.map((ev) => {
    const ts = new Date(ev.created_at * 1000).toLocaleTimeString();
    return `<div class="log-line log-${ev.level}">[${ts}] [${escapeHtml(ev.level)}] [${escapeHtml(ev.component)}] ${escapeHtml(ev.message)}</div>`;
  }).join("");
}

function populateSettingsForms(s) {
  document.getElementById("setMinReserve").value = s.min_balance_reserve_cu;
  document.getElementById("setMaxDaily").value = s.max_daily_burn_cu;
  document.getElementById("setPollInterval").value = s.usage_poll_interval_sec;
  document.getElementById("setAutoKillZombies").checked = Boolean(s.auto_kill_zombies);

  document.getElementById("setExecMode").value = s.execution_mode || "auto";
  document.getElementById("setColabBin").value = s.colab_cli_bin || "colab";
  document.getElementById("setPublicHost").value = s.public_ssh_host || "";
  document.getElementById("setPublicPort").value = s.public_ssh_port || 2222;
  document.getElementById("setSshUser").value = s.ssh_tunnel_user || "colabtunnel";
  document.getElementById("setDeadmanSec").value = s.deadman_timeout_sec || 300;
  document.getElementById("setGdriveDir").value = s.gdrive_cache_dir || "colab-gpu-cache";
  document.getElementById("setApiToken").value = s.api_token || "";
  document.getElementById("setRcloneConfig").value = s.rclone_config || "";
  document.getElementById("patPortHint").textContent = s.public_ssh_port || 2222;
}

// --- Actions ---
async function startProfile(id) {
  try {
    await apiFetch(`/api/v1/profiles/${id}/start`, { method: "POST" });
    showToast(`Запуск GPU для профиля '${id}' инициирован...`);
    await pollDashboard();
  } catch (e) {
    showToast(`Ошибка запуска: ${e.message}`);
  }
}

async function stopProfile(id) {
  try {
    showToast(`Сохраняем кэш и гасим '${id}'...`);
    const res = await apiFetch(`/api/v1/profiles/${id}/stop`, { method: "POST" });
    showToast(`GPU погашен (потрачено ~${res.spent_cu || 0} CU)`);
    await pollDashboard();
  } catch (e) {
    showToast(`Ошибка остановки: ${e.message}`);
  }
}

async function touchProfile(id) {
  await apiFetch(`/api/v1/profiles/${id}/touch`, { method: "POST" });
  showToast("Таймер простоя сброшен");
  await pollDashboard();
}

async function refreshUsage() {
  try {
    await apiFetch("/api/v1/usage/refresh", { method: "POST" });
    showToast("Баланс Compute Units обновлён");
    await pollDashboard();
  } catch (e) {
    showToast(`Ошибка опроса баланса: ${e.message}`);
  }
}

async function applyMockBalance() {
  const val = parseFloat(document.getElementById("mockBalanceInput").value || "200");
  await apiFetch("/api/v1/usage/mock-balance", {
    method: "POST",
    body: JSON.stringify({ balance_cu: val }),
  });
  showToast(`Тестовый баланс установлен: ${val} CU`);
  await pollDashboard();
}

async function killZombie(name) {
  await apiFetch(`/api/v1/zombies/${encodeURIComponent(name)}/kill`, { method: "POST" });
  showToast(`Зомби-сессия ${name} погашена`);
  await pollDashboard();
}

async function saveBudgetSettings() {
  const patch = {
    min_balance_reserve_cu: parseFloat(document.getElementById("setMinReserve").value || "15"),
    max_daily_burn_cu: parseFloat(document.getElementById("setMaxDaily").value || "60"),
    usage_poll_interval_sec: parseInt(document.getElementById("setPollInterval").value || "120", 10),
    auto_kill_zombies: document.getElementById("setAutoKillZombies").checked,
  };
  await apiFetch("/api/v1/settings", { method: "PUT", body: JSON.stringify(patch) });
  showToast("Лимиты бюджета сохранены");
  await pollDashboard();
}

async function saveNetworkSettings() {
  const token = document.getElementById("setApiToken").value.trim();
  const patch = {
    execution_mode: document.getElementById("setExecMode").value,
    colab_cli_bin: document.getElementById("setColabBin").value.trim() || "colab",
    public_ssh_host: document.getElementById("setPublicHost").value.trim(),
    public_ssh_port: parseInt(document.getElementById("setPublicPort").value || "2222", 10),
    ssh_tunnel_user: document.getElementById("setSshUser").value.trim() || "colabtunnel",
    deadman_timeout_sec: parseInt(document.getElementById("setDeadmanSec").value || "300", 10),
    gdrive_cache_dir: document.getElementById("setGdriveDir").value.trim() || "colab-gpu-cache",
    api_token: token,
    rclone_config: document.getElementById("setRcloneConfig").value,
  };
  await apiFetch("/api/v1/settings", { method: "PUT", body: JSON.stringify(patch) });
  if (token) localStorage.setItem("colab_orch_api_key", token);
  else localStorage.removeItem("colab_orch_api_key");
  document.getElementById("patPortHint").textContent = String(patch.public_ssh_port);
  showToast("Сетевые настройки сохранены");
  await pollDashboard();
}

async function loadSshInfo() {
  try {
    const info = await apiFetch("/api/v1/ssh-info");
    document.getElementById("sshAuthKeyPre").textContent = info.authorized_keys_entry;
  } catch (_) {}
}

async function rotateSshKey() {
  if (!confirm("Перевыпустить SSH-ключ туннеля? Старый ключ в authorized_keys на сервере перестанет работать.")) return;
  const info = await apiFetch("/api/v1/ssh-info/rotate", { method: "POST" });
  document.getElementById("sshAuthKeyPre").textContent = info.authorized_keys_entry;
  showToast("SSH-ключ обновлён");
}

function loadJobTemplate(key) {
  document.getElementById("jobScriptCode").value = JOB_TEMPLATES[key] || "";
}

async function submitJob() {
  const btn = document.getElementById("btnRunJob");
  const gpu_type = document.getElementById("jobGpuType").value;
  const script_code = document.getElementById("jobScriptCode").value;
  btn.disabled = true;
  btn.textContent = "⏳ Выполняется на Colab GPU...";
  try {
    const res = await apiFetch("/api/v1/jobs", {
      method: "POST",
      body: JSON.stringify({ gpu_type, script_code, wait: true }),
    });
    document.getElementById("jobResultBox").style.display = "block";
    document.getElementById("jobResultPre").textContent =
      `Статус: ${res.status} (код ${res.returncode})\n` +
      `--- STDOUT ---\n${res.stdout || "(пусто)"}\n` +
      (res.stderr ? `--- STDERR ---\n${res.stderr}` : "");
    await pollDashboard();
  } catch (e) {
    showToast(`Ошибка задачи: ${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "▶ Выполнить на Colab GPU";
  }
}

// --- Modal CRUD ---
function openProfileModal(profileId = null) {
  editingExistingId = profileId;
  const delBtn = document.getElementById("btnDeleteProfile");
  const idInput = document.getElementById("pfId");

  if (profileId && dashboardState) {
    const p = (dashboardState.profiles || []).find((x) => x.id === profileId);
    if (!p) return;
    document.getElementById("modalTitle").textContent = `Редактирование профиля: ${p.id}`;
    idInput.value = p.id;
    idInput.disabled = true;
    document.getElementById("pfName").value = p.name;
    document.getElementById("pfDesc").value = p.description;
    document.getElementById("pfGpuChain").value = (p.gpu_chain || []).join(", ");
    document.getElementById("pfLocalPort").value = p.local_proxy_port;
    document.getElementById("pfRemotePort").value = p.remote_service_port;
    document.getElementById("pfIdleTtl").value = p.idle_ttl_sec;
    document.getElementById("pfMaxRuntime").value = p.max_runtime_sec;
    document.getElementById("pfHighMem").checked = Boolean(p.high_mem);
    document.getElementById("pfAutoWake").checked = Boolean(p.auto_wake_on_traffic);
    document.getElementById("pfGdriveCache").checked = Boolean(p.use_gdrive_cache);
    document.getElementById("pfArchiveEnv").checked = Boolean(p.archive_env);
    document.getElementById("pfCacheSubdirs").value = (p.cache_subdirs || []).join(", ");
    document.getElementById("pfBootstrap").value = p.bootstrap_script || "";
    document.getElementById("pfPreStop").value = p.pre_stop_script || "";
    delBtn.style.display = "inline-block";
  } else {
    document.getElementById("modalTitle").textContent = "Создание нового GPU-профиля";
    idInput.value = "";
    idInput.disabled = false;
    document.getElementById("pfName").value = "";
    document.getElementById("pfDesc").value = "";
    document.getElementById("pfGpuChain").value = "L4, T4";
    document.getElementById("pfLocalPort").value = 8210;
    document.getElementById("pfRemotePort").value = 8210;
    document.getElementById("pfIdleTtl").value = 300;
    document.getElementById("pfMaxRuntime").value = 7200;
    document.getElementById("pfHighMem").checked = false;
    document.getElementById("pfAutoWake").checked = true;
    document.getElementById("pfGdriveCache").checked = true;
    document.getElementById("pfArchiveEnv").checked = false;
    document.getElementById("pfCacheSubdirs").value = "models, cache";
    document.getElementById("pfBootstrap").value = "#!/usr/bin/env bash\nset -euo pipefail\n# Запустите ваш сервис на 127.0.0.1:<порт>\n";
    document.getElementById("pfPreStop").value = "#!/usr/bin/env bash\nsync || true\n";
    delBtn.style.display = "none";
  }
  document.getElementById("profileModalBackdrop").classList.add("open");
}

function closeProfileModal() {
  document.getElementById("profileModalBackdrop").classList.remove("open");
}

// --- Google Drive Models Modal ---
function openGdriveModal(profileId) {
  activeGdriveProfileId = profileId;
  const p = (dashboardState?.profiles || []).find((x) => x.id === profileId);
  if (!p) return;
  document.getElementById("gdriveModalTitle").textContent = `📦 Модели Google Drive — ${p.name}`;
  const defaultTarget =
    profileId === "comfyui-studio"
      ? "models/checkpoints/model.safetensors"
      : profileId === "ollama-llm"
      ? "ollama_models/model.gguf"
      : "models/model.bin";
  document.getElementById("gdTargetPath").placeholder = defaultTarget;
  renderGdriveModalList(p);
  document.getElementById("gdriveModalBackdrop").classList.add("open");
}

function closeGdriveModal() {
  activeGdriveProfileId = null;
  document.getElementById("gdriveModalBackdrop").classList.remove("open");
}

function renderGdriveModalList(profile) {
  const listEl = document.getElementById("gdriveModelsList");
  const models = profile.gdrive_models || [];
  const liveStatus = (profile.active_session && profile.active_session.models_status) || {};
  if (!models.length) {
    listEl.innerHTML = `<div style="color:var(--text-muted);font-size:0.85rem;padding:10px;border:1px dashed var(--border);border-radius:8px;">Пока нет добавленных моделей Google Drive для этого профиля.</div>`;
    return;
  }
  listEl.innerHTML = models
    .map((m) => {
      const st = liveStatus[m.name];
      let stBadge = `<span class="badge badge-stopped">Ожидает запуска GPU</span>`;
      if (st) {
        if (st.status === "ready" || st.status === "cached") {
          stBadge = `<span class="badge badge-ready">✓ ${escapeHtml(st.status)}${st.size_mb ? ` (${st.size_mb} МБ)` : ""}</span>`;
        } else if (st.status === "downloading") {
          stBadge = `<span class="badge badge-busy">⬇ Скачивается...</span>`;
        } else if (st.status === "error") {
          stBadge = `<span class="badge badge-danger">✕ Ошибка</span>`;
        }
      }
      return `
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 12px;border:1px solid var(--border);border-radius:8px;margin-bottom:8px;background:#0d1322;">
          <div style="min-width:0;flex:1;">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <b>${escapeHtml(m.name)}</b>
              <span class="tag">${escapeHtml(m.source_type || "auto")}</span>
              ${m.extract ? `<span class="tag">распаковать</span>` : ""}
              ${stBadge}
            </div>
            <div style="font-family:var(--mono);font-size:0.76rem;color:var(--text-muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:4px;">
              ${escapeHtml(m.source)} ──► ${escapeHtml(m.target_path || "models/" + m.name)}
            </div>
            ${st && st.error ? `<div style="color:var(--danger);font-size:0.76rem;margin-top:3px;">${escapeHtml(st.error)}</div>` : ""}
          </div>
          <button class="btn-sm btn-danger" data-mname="${escapeHtml(m.name)}" onclick="deleteGdriveModel(this.dataset.mname)">🗑</button>
        </div>
      `;
    })
    .join("");
}

async function addGdriveModel() {
  if (!activeGdriveProfileId) return;
  const payload = {
    name: document.getElementById("gdName").value.trim(),
    source_type: document.getElementById("gdSourceType").value,
    source: document.getElementById("gdSource").value.trim(),
    target_path: document.getElementById("gdTargetPath").value.trim(),
    extract: document.getElementById("gdExtract").checked,
    enabled: true,
    download_now: document.getElementById("gdDownloadNow").checked,
    auto_wake: document.getElementById("gdSyncAutoWake").checked,
  };
  if (!payload.name || !payload.source) {
    showToast("Укажите имя и ссылку/ID Google Drive");
    return;
  }
  try {
    await apiFetch(`/api/v1/profiles/${activeGdriveProfileId}/models`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    document.getElementById("gdName").value = "";
    document.getElementById("gdSource").value = "";
    document.getElementById("gdTargetPath").value = "";
    showToast(payload.download_now ? "Модель добавлена и скачана в GPU!" : "Модель добавлена в профиль");
    await pollDashboard();
    const updated = (dashboardState?.profiles || []).find((x) => x.id === activeGdriveProfileId);
    if (updated) renderGdriveModalList(updated);
  } catch (e) {
    showToast(`Ошибка: ${e.message}`);
  }
}

async function deleteGdriveModel(modelName) {
  if (!activeGdriveProfileId) return;
  try {
    await apiFetch(`/api/v1/profiles/${activeGdriveProfileId}/models/${encodeURIComponent(modelName)}`, {
      method: "DELETE",
    });
    showToast(`Модель '${modelName}' удалена из списка`);
    await pollDashboard();
    const updated = (dashboardState?.profiles || []).find((x) => x.id === activeGdriveProfileId);
    if (updated) renderGdriveModalList(updated);
  } catch (e) {
    showToast(`Ошибка удаления: ${e.message}`);
  }
}

async function syncAllGdriveModels() {
  if (!activeGdriveProfileId) return;
  const btn = document.getElementById("btnSyncAllGdrive");
  const auto_wake = document.getElementById("gdSyncAutoWake").checked;
  btn.disabled = true;
  btn.textContent = "⏳ Скачивание с Google Drive...";
  try {
    const res = await apiFetch(`/api/v1/profiles/${activeGdriveProfileId}/models/sync`, {
      method: "POST",
      body: JSON.stringify({ auto_wake }),
    });
    showToast(res.ok ? `Готово: обработано моделей (${(res.results || []).length})` : "Скачивание завершилось с ошибками");
    await pollDashboard();
    const updated = (dashboardState?.profiles || []).find((x) => x.id === activeGdriveProfileId);
    if (updated) renderGdriveModalList(updated);
  } catch (e) {
    showToast(`Ошибка скачивания: ${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = "⬇ Скачать все модели в GPU сейчас";
  }
}

async function saveProfileModal() {
  const existing = editingExistingId
    ? (dashboardState?.profiles || []).find((x) => x.id === editingExistingId)
    : null;
  const payload = {
    id: document.getElementById("pfId").value.trim(),
    name: document.getElementById("pfName").value.trim(),
    description: document.getElementById("pfDesc").value.trim(),
    gpu_chain: document.getElementById("pfGpuChain").value.split(",").map((s) => s.trim().toUpperCase()).filter(Boolean),
    local_proxy_port: parseInt(document.getElementById("pfLocalPort").value || "0", 10),
    remote_service_port: parseInt(document.getElementById("pfRemotePort").value || "8000", 10),
    idle_ttl_sec: parseInt(document.getElementById("pfIdleTtl").value || "300", 10),
    max_runtime_sec: parseInt(document.getElementById("pfMaxRuntime").value || "7200", 10),
    high_mem: document.getElementById("pfHighMem").checked,
    auto_wake_on_traffic: document.getElementById("pfAutoWake").checked,
    use_gdrive_cache: document.getElementById("pfGdriveCache").checked,
    archive_env: document.getElementById("pfArchiveEnv").checked,
    cache_subdirs: document.getElementById("pfCacheSubdirs").value.split(",").map((s) => s.trim()).filter(Boolean),
    bootstrap_script: document.getElementById("pfBootstrap").value,
    pre_stop_script: document.getElementById("pfPreStop").value,
    gdrive_models: existing ? existing.gdrive_models || [] : [],
  };
  try {
    await apiFetch("/api/v1/profiles", { method: "POST", body: JSON.stringify(payload) });
    closeProfileModal();
    showToast(`Профиль '${payload.id}' сохранён`);
    await pollDashboard();
  } catch (e) {
    showToast(`Ошибка сохранения: ${e.message}`);
  }
}

async function deleteCurrentProfile() {
  if (!editingExistingId) return;
  if (!confirm(`Удалить профиль '${editingExistingId}'?`)) return;
  await apiFetch(`/api/v1/profiles/${editingExistingId}`, { method: "DELETE" });
  closeProfileModal();
  showToast("Профиль удалён");
  await pollDashboard();
}

function escapeHtml(str) {
  return String(str == null ? "" : str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderIntegrationSnippets() {
  const host = window.location.hostname || "192.168.1.50";
  const origin = window.location.origin;
  document.getElementById("snippetAutoWake").textContent =
`# Ваше приложение просто стучится на локальный порт Ubuntu (например Ollama :11434):
curl http://${host}:11434/api/tags

# Если GPU спит — прокси удержит соединение, сам поднимет Colab L4/T4 + SSH-туннель,
# выполнит запрос и погасит Colab через 5 минут тишины!`;

  document.getElementById("snippetEnsureApi").textContent =
`import httpx

# Гарантировать готовность GPU перед серией тяжёлых задач:
r = httpx.post("${origin}/api/v1/profiles/comfyui-studio/ensure", timeout=300)
endpoint = r.json()["endpoint"]  # -> "http://${host}:8188"`;

  document.getElementById("snippetBatchJob").textContent =
`curl -X POST ${origin}/api/v1/jobs \\
  -H "Content-Type: application/json" \\
  -d '{"gpu_type":"L4","script_code":"import torch; print(torch.cuda.get_device_name(0))"}'`;
}

async function pollDashboard() {
  try {
    const data = await apiFetch("/api/v1/dashboard");
    renderDashboard(data);
  } catch (e) {
    console.warn("Dashboard poll failed:", e);
  }
}

window.addEventListener("DOMContentLoaded", () => {
  loadJobTemplate("cuda");
  renderIntegrationSnippets();
  loadSshInfo();
  pollDashboard();
  setInterval(pollDashboard, 3000);
});
