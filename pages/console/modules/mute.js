// 禁言管理模块：机器人软禁言（屏蔽指定群/用户消息）+ 真实禁言检测
const bridge = window.AstrBotPluginPage;

function esc(text) {
  return String(text ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  })[c]);
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function fmtRemaining(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  if (total >= 3600) {
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return `剩余 ${h}:${pad(m)}:${pad(s)}`;
  }
  if (total >= 60) {
    return `剩余 ${Math.floor(total / 60)} 分钟`;
  }
  return `剩余 ${total} 秒`;
}

// iframe 沙箱无 allow-modals，window.confirm 不可用，用两段式按钮确认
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

export const muteModule = {
  id: "mute",
  title: "禁言管理",
  description:
    "机器人屏蔽指定群/用户的消息：查看剩余时间、手动解除、真实禁言检测",

  async mount(root, shell) {
    const { setStatus } = shell;
    const state = {
      data: null,
      busy: false,
      mode: "group",
      real: new Map(),
      realNodes: new Map(),
    };

    // ---------- 工具栏 ----------
    const toolbar = el("div", "toolbar");
    const refreshBtn = el("button", "btn", "刷新");
    refreshBtn.addEventListener("click", () => load({ withReal: true }));
    toolbar.appendChild(refreshBtn);

    const realLabel = el("label");
    realLabel.style.display = "flex";
    realLabel.style.alignItems = "center";
    realLabel.style.gap = "6px";
    const realCheck = document.createElement("input");
    realCheck.type = "checkbox";
    realLabel.appendChild(realCheck);
    realLabel.appendChild(el("span", "", "真实禁言检测"));
    realLabel.title = "启用后调用 NapCat API 忽略被 QQ 官方禁言的用户消息";
    toolbar.appendChild(realLabel);

    const countInfo = el("span", "count-info");
    toolbar.appendChild(countInfo);
    root.appendChild(toolbar);

    realCheck.addEventListener("change", async () => {
      const next = realCheck.checked;
      realCheck.disabled = true;
      try {
        const res = await bridge.apiPost("mute/settings", {
          enable_real_mute_check: next,
        });
        realCheck.checked = !!res?.settings?.real_check;
        setStatus(realCheck.checked ? "已开启真实禁言检测" : "已关闭真实禁言检测");
      } catch (e) {
        realCheck.checked = !next;
        setStatus(`保存失败：${e.message}`, true);
      } finally {
        realCheck.disabled = false;
      }
    });

    // ---------- 两张并排卡片 ----------
    const cols = el("div");
    cols.style.display = "flex";
    cols.style.gap = "12px";
    cols.style.flexWrap = "wrap";

    const groupCard = el("div", "card");
    groupCard.style.flex = "1 1 320px";
    groupCard.appendChild(el("div", "card-title", "群禁言"));
    const groupList = el("div", "list");
    groupList.style.marginTop = "8px";
    groupCard.appendChild(groupList);
    cols.appendChild(groupCard);

    const userCard = el("div", "card");
    userCard.style.flex = "1 1 320px";
    userCard.appendChild(el("div", "card-title", "用户禁言"));
    const userList = el("div", "list");
    userList.style.marginTop = "8px";
    userCard.appendChild(userList);
    cols.appendChild(userCard);

    root.appendChild(cols);

    // ---------- 添加禁言 ----------
    const addCard = el("div", "card");
    addCard.style.marginTop = "12px";
    addCard.appendChild(el("div", "card-title", "添加禁言"));

    const addHead = el("div", "card-head");
    addHead.style.marginTop = "8px";
    const modeFilters = el("div", "filters");
    const modeBtns = {};
    for (const [key, label] of [
      ["group", "群"],
      ["user", "用户"],
    ]) {
      const btn = el(
        "button",
        "filter-btn" + (key === state.mode ? " active" : ""),
        label,
      );
      btn.addEventListener("click", () => setMode(key));
      modeBtns[key] = btn;
      modeFilters.appendChild(btn);
    }
    addHead.appendChild(modeFilters);
    addCard.appendChild(addHead);

    const form = el("div", "settings-grid");
    form.style.marginTop = "10px";

    const groupField = el("div", "field");
    groupField.appendChild(el("label", "", "群号"));
    const groupInput = document.createElement("input");
    groupInput.className = "input";
    groupInput.type = "text";
    groupInput.placeholder = "请输入群号";
    groupField.appendChild(groupInput);
    form.appendChild(groupField);

    const userField = el("div", "field");
    userField.appendChild(el("label", "", "QQ号"));
    const userInput = document.createElement("input");
    userInput.className = "input";
    userInput.type = "text";
    userInput.placeholder = "请输入要禁言的 QQ 号";
    userField.appendChild(userInput);
    form.appendChild(userField);

    const secondsField = el("div", "field");
    secondsField.appendChild(el("label", "", "时长（秒，1-86400）"));
    const secondsInput = document.createElement("input");
    secondsInput.className = "input";
    secondsInput.type = "number";
    secondsInput.min = "1";
    secondsInput.max = "86400";
    secondsInput.value = "300";
    secondsField.appendChild(secondsInput);
    const quick = el("div", "card-actions");
    quick.style.marginTop = "6px";
    for (const [label, value] of [
      ["1 分钟", 60],
      ["5 分钟", 300],
      ["1 小时", 3600],
    ]) {
      const qbtn = el("button", "btn tiny", label);
      qbtn.addEventListener("click", () => {
        secondsInput.value = String(value);
      });
      quick.appendChild(qbtn);
    }
    secondsField.appendChild(quick);
    form.appendChild(secondsField);

    addCard.appendChild(form);

    const addActions = el("div", "card-actions");
    addActions.style.marginTop = "10px";
    const addBtn = el("button", "btn primary", "添加");
    addActions.appendChild(addBtn);
    addCard.appendChild(addActions);
    root.appendChild(addCard);

    addBtn.addEventListener("click", submitAdd);

    // ==================== 交互 ====================

    function setMode(mode) {
      state.mode = mode;
      for (const [key, btn] of Object.entries(modeBtns)) {
        btn.classList.toggle("active", key === mode);
      }
      userField.hidden = mode !== "user";
    }

    async function submitAdd() {
      const groupId = groupInput.value.trim();
      const userId = userInput.value.trim();
      const seconds = Number(secondsInput.value);

      if (!/^\d+$/.test(groupId)) {
        setStatus("群号必须是数字", true);
        return;
      }
      if (state.mode === "user" && !/^\d+$/.test(userId)) {
        setStatus("QQ号必须是数字", true);
        return;
      }
      if (!Number.isInteger(seconds) || seconds < 1 || seconds > 86400) {
        setStatus("时长必须是 1-86400 的整数秒", true);
        return;
      }

      const body = { group_id: groupId, seconds };
      if (state.mode === "user") body.user_id = userId;

      addBtn.disabled = true;
      try {
        const res = await bridge.apiPost(
          state.mode === "user" ? "mute/user" : "mute/group",
          body,
        );
        setStatus(res.message || "已添加禁言");
        await load({ withReal: true });
      } catch (e) {
        setStatus(`添加失败：${e.message}`, true);
      } finally {
        addBtn.disabled = false;
      }
    }

    async function removeMute(kind, item, btn) {
      twoStepConfirm(btn, "再点一次确认", async () => {
        btn.disabled = true;
        const body =
          kind === "user"
            ? { group_id: item.group_id, user_id: item.user_id }
            : { group_id: item.group_id };
        try {
          const res = await bridge.apiPost("mute/remove", body);
          setStatus(res.message || "已解除禁言");
          await load({ withReal: true });
        } catch (e) {
          setStatus(`解除失败：${e.message}`, true);
        } finally {
          btn.disabled = false;
        }
      });
    }

    // ==================== 渲染 ====================

    function realStateText(info) {
      if (!info) return "真实状态查询中…";
      if (!info.available) return `真实状态：不可用`;
      const parts = [info.all_shut ? "全员禁言" : "未全员禁言"];
      if (info.bot_muted) {
        parts.push(`机器人被禁言 ${fmtRemaining(info.bot_remaining).replace("剩余 ", "")}`);
      } else {
        parts.push("机器人未被禁言");
      }
      return `真实状态：${parts.join(" · ")}`;
    }

    function renderGroups(items) {
      groupList.innerHTML = "";
      state.realNodes.delete("groups");
      const nodes = [];
      if (!items.length) {
        groupList.appendChild(el("div", "empty small", "暂无群禁言"));
        return;
      }
      for (const item of items) {
        const row = rowShell();
        const main = el("div");
        main.appendChild(
          el("div", "", item.group_name || `群 ${item.group_id}`),
        );
        const meta = el(
          "div",
          "card-meta",
          `群号 ${item.group_id} · ${fmtRemaining(item.remaining)}`,
        );
        main.appendChild(meta);
        const realSpan = el(
          "div",
          "card-meta",
          realStateText(state.real.get(item.group_id)),
        );
        main.appendChild(realSpan);
        nodes.push([item.group_id, realSpan]);
        row.appendChild(grow(main));

        const btn = el("button", "btn tiny danger", "解除");
        btn.addEventListener("click", () => removeMute("group", item, btn));
        row.appendChild(btn);
        groupList.appendChild(row);
      }
      state.realNodes.set("groups", nodes);
      applyReal("groups");
    }

    function renderUsers(items) {
      userList.innerHTML = "";
      state.realNodes.delete("users");
      if (!items.length) {
        userList.appendChild(el("div", "empty small", "暂无用户禁言"));
        return;
      }
      for (const item of items) {
        const row = rowShell();
        const main = el("div");
        main.appendChild(el("div", "", `@${item.user_id}`));
        main.appendChild(
          el(
            "div",
            "card-meta",
            `${item.group_name || `群 ${item.group_id}`} · ${fmtRemaining(item.remaining)}`,
          ),
        );
        row.appendChild(grow(main));

        const btn = el("button", "btn tiny danger", "解除");
        btn.addEventListener("click", () => removeMute("user", item, btn));
        row.appendChild(btn);
        userList.appendChild(row);
      }
    }

    function applyReal(kind) {
      const nodes = state.realNodes.get(kind);
      if (!nodes) return;
      for (const [groupId, span] of nodes) {
        span.textContent = realStateText(state.real.get(groupId));
      }
    }

    function render() {
      const data = state.data || {};
      const groups = data.groups || [];
      const users = data.users || [];
      countInfo.textContent = `群禁言 ${groups.length} 个 · 用户禁言 ${users.length} 个`;
      renderGroups(groups);
      renderUsers(users);
    }

    async function refreshReal() {
      const groups = state.data?.groups || [];
      const ids = [...new Set(groups.map((g) => g.group_id))];
      for (const gid of ids) {
        try {
          const info = await bridge.apiPost("mute/group-info", {
            group_id: gid,
          });
          state.real.set(gid, info);
        } catch (e) {
          state.real.set(gid, { available: false, error: e.message });
        }
        applyReal("groups");
      }
    }

    async function load({ silent = false, withReal = false } = {}) {
      if (state.busy) return;
      state.busy = true;
      if (!silent) setStatus("加载中…");
      try {
        state.data = await bridge.apiGet("mute/summary");
        realCheck.checked = !!state.data.real_check;
        render();
        if (!silent) setStatus("");
        if (withReal) await refreshReal();
      } catch (e) {
        if (!silent) setStatus(`加载失败：${e.message}`, true);
      } finally {
        state.busy = false;
      }
    }

    userField.hidden = true;

    // ---------- 启动 ----------
    await load({ withReal: true });

    const timer = setInterval(() => load({ silent: true }), 30000);

    return () => {
      clearInterval(timer);
      state.real.clear();
      state.realNodes.clear();
    };
  },
};
