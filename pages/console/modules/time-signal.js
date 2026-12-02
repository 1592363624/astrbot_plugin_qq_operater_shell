// 报时模块：固定时间点 / 固定周期规则管理，全局开关、目标群与文案
const bridge = window.AstrBotPluginPage;

const MODES = [
  ["daily", "时间点"],
  ["interval", "周期"],
];

// 周期规则快捷值（分钟）
const QUICK_INTERVALS = [
  [30, "30 分钟"],
  [60, "1 小时"],
  [120, "2 小时"],
  [1440, "每天"],
];

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

// iframe 沙箱无 allow-modals，危险操作使用两段式按钮确认
function twoStepConfirm(btn, confirmText, action) {
  if (btn.dataset.armed === "1") {
    clearTimeout(Number(btn.dataset.timer || 0));
    const label = btn.dataset.label || btn.textContent;
    delete btn.dataset.armed;
    delete btn.dataset.timer;
    delete btn.dataset.label;
    btn.classList.remove("armed");
    btn.textContent = label;
    action();
    return;
  }
  btn.dataset.armed = "1";
  btn.dataset.label = btn.textContent;
  btn.textContent = confirmText;
  btn.classList.add("armed");
  btn.dataset.timer = String(
    setTimeout(() => {
      const original = btn.dataset.label;
      delete btn.dataset.armed;
      delete btn.dataset.timer;
      delete btn.dataset.label;
      btn.classList.remove("armed");
      if (original) btn.textContent = original;
    }, 3000),
  );
}

function rowShell() {
  const row = el("div");
  row.style.display = "flex";
  row.style.alignItems = "center";
  row.style.gap = "8px";
  row.style.padding = "8px 0";
  row.style.borderBottom = "1px solid var(--border)";
  return row;
}

function grow(node) {
  node.style.flex = "1";
  node.style.minWidth = "0";
  return node;
}

function intervalText(minutes) {
  const value = Number(minutes) || 0;
  if (value >= 60 && value % 60 === 0) {
    return `每 ${value / 60} 小时`;
  }
  return `每 ${value} 分钟`;
}

function ruleTitle(rule) {
  if (rule.type === "daily") return `每天 ${rule.time}`;
  return intervalText(rule.every);
}

// 服务端返回 "YYYY-MM-DD HH:MM"，面板展示为 "MM-DD HH:MM"
function fmtNext(value) {
  if (!value || typeof value !== "string") return "—";
  return value.slice(5);
}

function splitGroups(text) {
  return String(text || "")
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

export const timeSignalModule = {
  id: "time-signal",
  title: "报时",
  description: "按固定时间点或固定周期在群内自动报时，可单独启停每条规则",

  async mount(root, shell) {
    const { setStatus } = shell;
    const state = { data: null, busy: false, mode: "daily" };

    // ---------- 工具栏 ----------
    const toolbar = el("div", "toolbar");

    const enableLabel = el("label");
    enableLabel.style.display = "flex";
    enableLabel.style.alignItems = "center";
    enableLabel.style.gap = "6px";
    const enableCheck = document.createElement("input");
    enableCheck.type = "checkbox";
    enableLabel.appendChild(enableCheck);
    enableLabel.appendChild(el("span", "", "启用报时"));
    enableLabel.title = "总开关，关闭后所有报时规则都不会触发";
    toolbar.appendChild(enableLabel);

    const refreshBtn = el("button", "btn", "刷新");
    refreshBtn.addEventListener("click", () => {
      setStatus("");
      load();
    });
    toolbar.appendChild(refreshBtn);

    const countInfo = el("span", "count-info");
    toolbar.appendChild(countInfo);
    root.appendChild(toolbar);

    // ---------- 规则列表 ----------
    const rulesCard = el("div", "card");
    rulesCard.appendChild(el("div", "card-title", "报时规则"));
    rulesCard.appendChild(
      el(
        "div",
        "card-meta",
        "时间点规则每天到点触发一次；周期规则以 00:00 为起点对齐。总开关关闭时所有规则都不触发。",
      ),
    );
    const rulesList = el("div", "list");
    rulesList.style.marginTop = "10px";
    rulesCard.appendChild(rulesList);
    root.appendChild(rulesCard);

    // ---------- 添加规则 ----------
    const addCard = el("div", "card");
    addCard.style.marginTop = "12px";
    addCard.appendChild(el("div", "card-title", "添加规则"));

    const modeRow = el("div", "filters");
    modeRow.style.marginTop = "8px";
    const modeBtns = {};
    for (const [key, label] of MODES) {
      const btn = el(
        "button",
        "filter-btn" + (key === state.mode ? " active" : ""),
        label,
      );
      btn.addEventListener("click", () => setMode(key));
      modeBtns[key] = btn;
      modeRow.appendChild(btn);
    }
    addCard.appendChild(modeRow);

    const form = el("div", "settings-grid");
    form.style.marginTop = "10px";

    const timeField = el("div", "field");
    timeField.appendChild(el("label", "", "时间点"));
    const timeInput = document.createElement("input");
    timeInput.type = "time";
    timeInput.className = "input";
    timeInput.value = "09:00";
    timeField.appendChild(timeInput);
    timeField.appendChild(
      el("div", "card-meta", "每天到这个时刻发送一次报时"),
    );
    form.appendChild(timeField);

    const everyField = el("div", "field");
    everyField.appendChild(el("label", "", "间隔（分钟，1-1440）"));
    const everyInput = document.createElement("input");
    everyInput.type = "number";
    everyInput.className = "input";
    everyInput.min = "1";
    everyInput.max = "1440";
    everyInput.value = "60";
    everyField.appendChild(everyInput);

    const quick = el("div", "card-actions");
    quick.style.marginTop = "6px";
    for (const [value, label] of QUICK_INTERVALS) {
      const qbtn = el("button", "btn tiny", label);
      qbtn.addEventListener("click", () => {
        everyInput.value = String(value);
      });
      quick.appendChild(qbtn);
    }
    everyField.appendChild(quick);
    everyField.appendChild(
      el("div", "card-meta", "例如每 30 分钟会在整点与半点触发"),
    );
    form.appendChild(everyField);
    addCard.appendChild(form);

    const addActions = el("div", "card-actions");
    addActions.style.marginTop = "10px";
    const addBtn = el("button", "btn primary", "添加规则");
    addActions.appendChild(addBtn);
    addCard.appendChild(addActions);
    root.appendChild(addCard);

    // ---------- 报时参数 ----------
    const settingsBox = el("details", "settings-box");
    settingsBox.appendChild(
      el("summary", "", "报时参数（目标群、文案）"),
    );
    const settingsPanel = el("div", "settings-panel");

    const settingsGrid = el("div", "settings-grid");
    const groupsField = el("div", "field");
    groupsField.appendChild(el("label", "", "报时群号"));
    const groupsInput = document.createElement("input");
    groupsInput.type = "text";
    groupsInput.className = "input";
    groupsInput.placeholder = "留空表示所有群，例如 123456,789012";
    groupsField.appendChild(groupsInput);
    groupsField.appendChild(
      el("div", "card-meta", "逗号分隔，最多 50 个；留空则发送到机器人所在的所有群"),
    );
    settingsGrid.appendChild(groupsField);

    const templateField = el("div", "field");
    templateField.style.gridColumn = "1 / -1";
    templateField.appendChild(el("label", "", "报时文案"));
    const templateInput = document.createElement("textarea");
    templateInput.rows = 3;
    templateInput.placeholder = "现在时间 {time}";
    templateField.appendChild(templateInput);
    templateField.appendChild(
      el(
        "div",
        "card-meta",
        "支持变量：{time} {date} {weekday} {greeting}；用 \\n 表示换行",
      ),
    );
    settingsGrid.appendChild(templateField);
    settingsPanel.appendChild(settingsGrid);

    const settingsActions = el("div", "card-actions");
    settingsActions.style.marginTop = "10px";
    const saveBtn = el("button", "btn primary", "保存参数");
    settingsActions.appendChild(saveBtn);
    settingsPanel.appendChild(settingsActions);
    settingsBox.appendChild(settingsPanel);
    root.appendChild(settingsBox);

    // ==================== 交互 ====================

    function setMode(mode) {
      state.mode = mode;
      for (const [key, btn] of Object.entries(modeBtns)) {
        btn.classList.toggle("active", key === mode);
      }
      timeField.hidden = mode !== "daily";
      everyField.hidden = mode !== "interval";
    }

    async function addRule() {
      if (state.busy) return;
      const body = { type: state.mode };
      if (state.mode === "daily") {
        if (!/^\d{2}:\d{2}$/.test(timeInput.value)) {
          setStatus("请选择有效的时间点", true);
          return;
        }
        body.time = timeInput.value;
      } else {
        const every = Number(everyInput.value);
        if (!Number.isInteger(every) || every < 1 || every > 1440) {
          setStatus("间隔必须是 1-1440 的整数分钟", true);
          return;
        }
        body.every = every;
      }

      addBtn.disabled = true;
      try {
        const res = await bridge.apiPost("time_signal/rule/add", body);
        setStatus(res.message || "已添加规则");
        await load(true);
      } catch (e) {
        setStatus(`添加失败：${e.message}`, true);
      } finally {
        addBtn.disabled = false;
      }
    }

    async function toggleRule(rule, checkbox) {
      checkbox.disabled = true;
      try {
        const res = await bridge.apiPost("time_signal/rule/toggle", {
          id: rule.id,
          enabled: checkbox.checked,
        });
        setStatus(res.message || "规则状态已保存");
        await load(true);
      } catch (e) {
        checkbox.checked = !checkbox.checked;
        setStatus(`保存失败：${e.message}`, true);
      } finally {
        checkbox.disabled = false;
      }
    }

    async function deleteRule(rule, btn) {
      btn.disabled = true;
      try {
        const res = await bridge.apiPost("time_signal/rule/delete", {
          id: rule.id,
        });
        setStatus(res.message || "已删除规则");
        await load(true);
      } catch (e) {
        setStatus(`删除失败：${e.message}`, true);
      } finally {
        btn.disabled = false;
      }
    }

    // ==================== 渲染 ====================

    function renderRules(rules) {
      rulesList.innerHTML = "";
      if (!rules.length) {
        rulesList.appendChild(
          el("div", "empty small", "还没有报时规则，在下方添加一条。"),
        );
        return;
      }

      for (const rule of rules) {
        const row = rowShell();
        const main = el("div");
        main.appendChild(el("div", "", ruleTitle(rule)));
        const meta = rule.enabled
          ? `下次触发 ${fmtNext(rule.next_run)}`
          : "已停用";
        main.appendChild(el("div", "card-meta", meta));
        row.appendChild(grow(main));

        const toggleLabel = el("label");
        toggleLabel.style.display = "flex";
        toggleLabel.style.alignItems = "center";
        toggleLabel.style.gap = "4px";
        const toggle = document.createElement("input");
        toggle.type = "checkbox";
        toggle.checked = !!rule.enabled;
        toggle.addEventListener("change", () => toggleRule(rule, toggle));
        toggleLabel.appendChild(toggle);
        toggleLabel.appendChild(el("span", "small", "启用"));
        row.appendChild(toggleLabel);

        const delBtn = el("button", "btn tiny danger", "删除");
        delBtn.addEventListener("click", () =>
          twoStepConfirm(delBtn, "再点一次确认", () => deleteRule(rule, delBtn)),
        );
        row.appendChild(delBtn);

        rulesList.appendChild(row);
      }
    }

    function render(data) {
      const settings = data?.settings || {};
      enableCheck.checked = !!settings.enabled;
      groupsInput.value = (settings.groups || []).join(",");
      templateInput.value = settings.template || "";

      const rules = data?.rules || [];
      const enabledCount = rules.filter((rule) => rule.enabled).length;
      countInfo.textContent = `共 ${rules.length} 条规则 · 启用 ${enabledCount} 条`;
      renderRules(rules);
    }

    async function load(silent = false) {
      if (state.busy) return;
      state.busy = true;
      if (!silent) setStatus("加载中…");
      try {
        state.data = await bridge.apiGet("time_signal/summary");
        render(state.data);
        if (!silent) setStatus("");
      } catch (e) {
        setStatus(`加载失败：${e.message}`, true);
      } finally {
        state.busy = false;
      }
    }

    // ==================== 绑定 ====================

    addBtn.addEventListener("click", addRule);

    enableCheck.addEventListener("change", async () => {
      const next = enableCheck.checked;
      enableCheck.disabled = true;
      try {
        await bridge.apiPost("time_signal/settings", {
          time_signal_enabled: next,
        });
        setStatus(next ? "已启用报时" : "已关闭报时");
        await load(true);
      } catch (e) {
        enableCheck.checked = !next;
        setStatus(`保存失败：${e.message}`, true);
      } finally {
        enableCheck.disabled = false;
      }
    });

    saveBtn.addEventListener("click", async () => {
      if (state.busy) return;
      saveBtn.disabled = true;
      try {
        await bridge.apiPost("time_signal/settings", {
          time_signal_groups: splitGroups(groupsInput.value),
          time_signal_template: templateInput.value,
        });
        setStatus("报时参数已保存");
        await load(true);
      } catch (e) {
        setStatus(`保存失败：${e.message}`, true);
      } finally {
        saveBtn.disabled = false;
      }
    });

    setMode(state.mode);

    // ---------- 启动 ----------
    await load();

    return () => {
      setStatus("");
    };
  },
};
