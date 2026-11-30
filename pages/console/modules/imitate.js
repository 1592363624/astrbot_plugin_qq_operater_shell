// 模仿模块：运行状态 / 启动停止 / 原始形象与检查间隔
const bridge = window.AstrBotPluginPage;

// 参数表单定义：key 即后端配置键
const SETTING_FIELDS = [
  {
    key: "imitate_interval",
    label: "检查间隔（分钟）",
    kind: "int",
    min: 1,
    max: 1440,
    hint: "1~1440 分钟，下一轮循环起生效",
  },
  {
    key: "original_avatar",
    label: "原始头像 URL",
    kind: "text",
    hint: "停止模仿时用于恢复，支持图片地址、本地路径或 Base64",
  },
  {
    key: "original_card",
    label: "原始群名片",
    kind: "text",
    hint: "停止模仿时恢复到原目标群",
  },
];

const SETTING_LABELS = {
  imitate_interval: "检查间隔",
  original_avatar: "原始头像",
  original_card: "原始群名片",
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export const imitateModule = {
  id: "imitate",
  title: "模仿",
  description: "模仿指定群成员的头像与群名片（茄子模仿者）",

  async mount(root, shell) {
    const { setStatus } = shell;
    const state = {
      summary: null,
      groupId: "",
      busy: false,
    };
    const controls = new Map();
    let armedTimer = null;

    // ---------- 状态卡 ----------
    const statusCard = el("div", "card");
    const statusHead = el("div", "card-head");
    statusHead.appendChild(el("div", "card-title", "模仿状态"));
    const statusTag = el("span", "tag done", "已停止");
    statusHead.appendChild(statusTag);
    statusCard.appendChild(statusHead);
    const statusBody = el("div");
    statusCard.appendChild(statusBody);
    root.appendChild(statusCard);

    // ---------- 操作区 ----------
    const actionCard = el("div", "card");
    actionCard.appendChild(el("div", "card-title", "启动模仿"));
    const startRow = el("div", "card-actions");

    const groupSelect = document.createElement("select");
    groupSelect.className = "select";
    groupSelect.addEventListener("change", () => {
      state.groupId = groupSelect.value;
    });
    startRow.appendChild(groupSelect);

    const userInput = document.createElement("input");
    userInput.type = "text";
    userInput.className = "input";
    userInput.inputMode = "numeric";
    userInput.placeholder = "目标 QQ 号";
    userInput.style.width = "150px";
    startRow.appendChild(userInput);

    const startBtn = el("button", "btn primary", "开始模仿");
    startRow.appendChild(startBtn);
    actionCard.appendChild(startRow);

    const groupHint = el("div", "card-meta");
    actionCard.appendChild(groupHint);

    const stopRow = el("div", "card-actions");
    const stopBtn = el("button", "btn danger", "停止模仿");
    stopRow.appendChild(stopBtn);

    const restoreLabel = document.createElement("label");
    restoreLabel.className = "card-meta";
    restoreLabel.style.display = "flex";
    restoreLabel.style.alignItems = "center";
    restoreLabel.style.gap = "6px";
    const restoreBox = document.createElement("input");
    restoreBox.type = "checkbox";
    restoreBox.checked = true;
    restoreBox.style.width = "16px";
    restoreBox.style.height = "16px";
    restoreLabel.appendChild(restoreBox);
    restoreLabel.appendChild(
      document.createTextNode("停止时恢复原始头像与群名片"),
    );
    stopRow.appendChild(restoreLabel);
    actionCard.appendChild(stopRow);
    root.appendChild(actionCard);

    // ---------- 参数区 ----------
    const settingsBox = el("details", "settings-box");
    settingsBox.appendChild(el("summary", "", "模仿参数与原始形象"));
    const settingsPanel = el("div", "settings-panel");
    const settingsGrid = el("div", "settings-grid");

    for (const field of SETTING_FIELDS) {
      const wrap = el("div", "field");
      wrap.appendChild(el("label", "", field.label));
      let node;
      let read;
      if (field.kind === "int") {
        const input = document.createElement("input");
        input.type = "number";
        input.className = "input";
        input.min = field.min;
        input.max = field.max;
        node = input;
        read = () => Number(input.value) || 0;
      } else {
        const input = document.createElement("input");
        input.type = "text";
        input.className = "input";
        node = input;
        read = () => input.value;
      }
      wrap.appendChild(node);
      if (field.hint) wrap.appendChild(el("div", "card-meta", field.hint));
      settingsGrid.appendChild(wrap);
      controls.set(field.key, { node, read });
    }
    settingsPanel.appendChild(settingsGrid);

    const settingsActions = el("div", "card-actions");
    const saveBtn = el("button", "btn primary", "保存参数");
    settingsActions.appendChild(saveBtn);
    const captureBtn = el("button", "btn", "把当前机器人形象记为原始形象");
    settingsActions.appendChild(captureBtn);
    settingsPanel.appendChild(settingsActions);
    settingsBox.appendChild(settingsPanel);
    root.appendChild(settingsBox);

    // ==================== 渲染 ====================

    function groupName(groupId) {
      const groups = state.summary?.groups || [];
      const hit = groups.find((g) => String(g.group_id) === String(groupId));
      return hit?.group_name || "";
    }

    function renderStatus() {
      const s = state.summary || {};
      const config = s.config || {};
      const target = s.target;
      const cache = s.cache;

      statusTag.className = `tag ${s.running ? "pending" : "done"}`;
      statusTag.textContent = s.running ? "运行中" : "已停止";
      statusBody.innerHTML = "";

      if (target) {
        const name = groupName(target.group_id);
        statusBody.appendChild(
          el(
            "div",
            "card-meta",
            `目标群：${name || "未知群名"}（${target.group_id}）`,
          ),
        );
        statusBody.appendChild(
          el("div", "card-meta", `目标 QQ：${target.user_id}`),
        );
      } else {
        statusBody.appendChild(el("div", "card-meta", "目标群：未设置"));
        statusBody.appendChild(el("div", "card-meta", "目标 QQ：未设置"));
      }

      if (cache) {
        statusBody.appendChild(
          el(
            "div",
            "card-meta",
            `上次同步昵称：${cache.nickname || "-"} · 群名片：${
              cache.card || "-"
            }`,
          ),
        );
      } else {
        statusBody.appendChild(
          el("div", "card-meta", "上次同步昵称：尚未同步"),
        );
      }

      statusBody.appendChild(
        el("div", "card-meta", `检查间隔：${config.imitate_interval ?? "-"} 分钟`),
      );

      const avatarUrl = cache?.avatar_url || "";
      if (/^https:\/\//i.test(avatarUrl)) {
        const img = document.createElement("img");
        img.className = "preview-img";
        img.alt = "目标头像";
        img.src = avatarUrl;
        img.style.width = "88px";
        img.style.height = "88px";
        img.style.maxWidth = "88px";
        img.style.objectFit = "cover";
        img.style.margin = "10px 0 0";
        img.addEventListener("error", () => {
          img.hidden = true;
        });
        statusBody.appendChild(img);
      }
    }

    function renderGroups() {
      const groups = state.summary?.groups || [];
      const target = state.summary?.target;
      groupSelect.innerHTML = "";

      if (!groups.length) {
        groupSelect.appendChild(new Option("未取到群列表", ""));
        groupSelect.disabled = true;
        startBtn.disabled = true;
        groupHint.textContent = state.summary?.groups_error
          ? `未取到群列表：${state.summary.groups_error}`
          : "未取到群列表";
        return;
      }

      groupSelect.disabled = false;
      startBtn.disabled = false;
      groupHint.textContent = "";
      for (const g of groups) {
        const name = g.group_name
          ? `${g.group_name}（${g.group_id}）`
          : String(g.group_id);
        groupSelect.appendChild(new Option(name, g.group_id));
      }

      const has = (id) =>
        groups.some((g) => String(g.group_id) === String(id));
      if (target && has(target.group_id)) {
        groupSelect.value = String(target.group_id);
      } else if (state.groupId && has(state.groupId)) {
        groupSelect.value = state.groupId;
      } else {
        groupSelect.value = String(groups[0].group_id);
      }
      state.groupId = groupSelect.value;

      if (target) {
        userInput.placeholder = `当前目标 ${target.user_id}`;
        if (!userInput.value.trim()) userInput.value = String(target.user_id);
      } else {
        userInput.placeholder = "目标 QQ 号";
      }
    }

    function renderSettingsValues() {
      const config = state.summary?.config || {};
      for (const field of SETTING_FIELDS) {
        const control = controls.get(field.key);
        if (!control) continue;
        const value = config[field.key];
        if (field.kind === "int") {
          control.node.value = value ?? field.min;
        } else {
          control.node.value = value ?? "";
        }
      }
    }

    // ==================== 数据加载 ====================

    async function loadSummary() {
      if (state.busy) return;
      state.busy = true;
      try {
        const data = await bridge.apiGet("imitate/summary");
        state.summary = data;
        renderStatus();
        renderGroups();
        renderSettingsValues();
      } catch (e) {
        setStatus(`加载失败：${e.message}`, true);
      } finally {
        state.busy = false;
      }
    }

    // ==================== 操作 ====================

    function resetStopBtn() {
      if (armedTimer) {
        clearTimeout(armedTimer);
        armedTimer = null;
      }
      stopBtn.classList.remove("armed");
      stopBtn.textContent = "停止模仿";
    }

    startBtn.addEventListener("click", async () => {
      const groupId = groupSelect.value;
      const userId = userInput.value.trim();
      if (!groupId) {
        setStatus("请先选择目标群", true);
        return;
      }
      if (!/^\d+$/.test(userId) || Number(userId) <= 0) {
        setStatus("目标 QQ 号必须是正整数", true);
        return;
      }
      startBtn.disabled = true;
      try {
        const data = await bridge.apiPost("imitate/start", {
          group_id: groupId,
          user_id: userId,
        });
        setStatus(data.message || "已开始模仿");
        await loadSummary();
      } catch (e) {
        setStatus(`启动失败：${e.message}`, true);
      } finally {
        startBtn.disabled = false;
      }
    });

    stopBtn.addEventListener("click", async () => {
      if (!stopBtn.classList.contains("armed")) {
        stopBtn.classList.add("armed");
        stopBtn.textContent = "再点一次确认停止";
        armedTimer = setTimeout(resetStopBtn, 3000);
        return;
      }
      resetStopBtn();
      stopBtn.disabled = true;
      try {
        const data = await bridge.apiPost("imitate/stop", {
          restore: restoreBox.checked,
        });
        setStatus(data.message || "已停止模仿");
        await loadSummary();
      } catch (e) {
        setStatus(`停止失败：${e.message}`, true);
      } finally {
        stopBtn.disabled = false;
      }
    });

    saveBtn.addEventListener("click", async () => {
      const payload = {};
      for (const [key, control] of controls) payload[key] = control.read();
      saveBtn.disabled = true;
      try {
        const data = await bridge.apiPost("imitate/settings", payload);
        const names = (data.updated || []).map(
          (key) => SETTING_LABELS[key] || key,
        );
        setStatus(names.length ? `已保存：${names.join("、")}` : "参数已保存");
        await loadSummary();
      } catch (e) {
        setStatus(`保存失败：${e.message}`, true);
      } finally {
        saveBtn.disabled = false;
      }
    });

    captureBtn.addEventListener("click", async () => {
      captureBtn.disabled = true;
      try {
        const data = await bridge.apiPost("imitate/capture-current", {});
        setStatus(data.message || "已记录当前形象");
        await loadSummary();
      } catch (e) {
        setStatus(`记录失败：${e.message}`, true);
      } finally {
        captureBtn.disabled = false;
      }
    });

    // ---------- 启动 ----------
    await loadSummary();

    return () => {
      if (armedTimer) {
        clearTimeout(armedTimer);
        armedTimer = null;
      }
    };
  },
};
