// 工具箱模块：潜水成员查询与批量踢出、群发消息
const bridge = window.AstrBotPluginPage;

const MAX_LIMIT = 50;
const MAX_SILENT_DAYS = 3650;
const MAX_MESSAGE_LEN = 2000;

const MODES = [
  ["silent", "潜水清退"],
  ["broadcast", "群发消息"],
];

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

// 秒级时间戳 → 本地时间字符串；0 / 非法值显示占位符
function fmtTime(ts) {
  const value = Number(ts);
  if (!Number.isFinite(value) || value <= 0) return "—";
  const date = new Date(value * 1000);
  if (Number.isNaN(date.getTime())) return "—";
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(
    date.getDate(),
  )} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

// 受限 iframe 内 confirm 会被拦截，危险操作改用两段式按钮确认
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

export const toolboxModule = {
  id: "toolbox",
  title: "工具箱",
  description: "潜水成员查询与批量踢出、群发消息",

  async mount(root, shell) {
    const { setStatus } = shell;
    const state = {
      mode: "silent",
      groups: [],
      groupId: "",
      members: [],
      selected: new Set(),
      broadcastGroups: new Set(),
      ready: false,
      busy: false,
    };

    // ==================== 顶部切换 ====================
    const navBar = el("div", "toolbar");
    const tabs = el("div", "filters");
    const tabButtons = new Map();
    for (const [key, label] of MODES) {
      const btn = el("button", "filter-btn" + (key === state.mode ? " active" : ""), label);
      btn.addEventListener("click", () => setMode(key));
      tabs.appendChild(btn);
      tabButtons.set(key, btn);
    }
    navBar.appendChild(tabs);
    root.appendChild(navBar);

    // ==================== 潜水清退 ====================
    const silentCard = el("div", "card");
    silentCard.appendChild(el("div", "card-title", "潜水清退"));
    silentCard.appendChild(
      el(
        "div",
        "card-meta",
        "按最后发言时间与进群时间升序排列，自动排除群主、管理员和机器人自身；需要机器人在目标群拥有管理员权限。",
      ),
    );

    const silentToolbar = el("div", "toolbar");

    const groupSelect = document.createElement("select");
    groupSelect.className = "select";
    groupSelect.addEventListener("change", () => {
      state.groupId = groupSelect.value;
      state.members = [];
      state.selected.clear();
      renderMembers();
    });
    silentToolbar.appendChild(groupSelect);

    const limitInput = document.createElement("input");
    limitInput.type = "number";
    limitInput.className = "input";
    limitInput.min = "1";
    limitInput.max = String(MAX_LIMIT);
    limitInput.value = "20";
    limitInput.style.width = "90px";
    silentToolbar.appendChild(limitInput);

    const daysInput = document.createElement("input");
    daysInput.type = "number";
    daysInput.className = "input";
    daysInput.min = "0";
    daysInput.max = String(MAX_SILENT_DAYS);
    daysInput.value = "0";
    daysInput.style.width = "100px";
    silentToolbar.appendChild(daysInput);

    const queryBtn = el("button", "btn", "查询名单");
    queryBtn.addEventListener("click", () => {
      loadSilent(false).catch(() => {});
    });
    silentToolbar.appendChild(queryBtn);

    silentCard.appendChild(silentToolbar);
    silentCard.appendChild(
      el(
        "div",
        "card-meta",
        `数量范围 1~${MAX_LIMIT}，静默天数填 0 表示不按发言时间过滤（从未发言者始终保留）。`,
      ),
    );

    const tableWrap = el("div", "member-table-wrap");
    const table = document.createElement("table");
    table.className = "table";
    table.innerHTML = `<thead><tr>
        <th>#</th><th>成员</th><th>进群时间</th><th>最后发言</th>
        <th style="width:48px">选择</th>
      </tr></thead>`;
    const tbody = document.createElement("tbody");
    table.appendChild(tbody);

    const checkAll = document.createElement("input");
    checkAll.type = "checkbox";
    checkAll.addEventListener("change", () => {
      state.selected.clear();
      if (checkAll.checked) {
        for (const m of state.members) state.selected.add(Number(m.user_id));
      }
      renderMembers();
    });
    table.querySelector("thead th:last-child").textContent = "";
    table.querySelector("thead th:last-child").appendChild(checkAll);

    tableWrap.appendChild(table);
    silentCard.appendChild(tableWrap);

    const silentFooter = el("div", "toolbar");
    const selectedInfo = el("span", "count-info", "已选 0 / 共 0 人");
    silentFooter.appendChild(selectedInfo);

    const kickBtn = el("button", "btn danger", "踢出选中成员");
    kickBtn.addEventListener("click", () => {
      if (!state.selected.size) {
        setStatus("请先勾选要踢出的成员", true);
        return;
      }
      setStatus(`将踢出群 ${state.groupId} 的 ${state.selected.size} 名成员，再点一次按钮确认`);
      twoStepConfirm(kickBtn, "再点一次确认踢出", doKick);
    });
    silentFooter.appendChild(kickBtn);
    silentCard.appendChild(silentFooter);
    root.appendChild(silentCard);

    // ==================== 群发消息 ====================
    const broadcastCard = el("div", "card");
    broadcastCard.hidden = true;
    broadcastCard.appendChild(el("div", "card-title", "群发消息"));
    broadcastCard.appendChild(
      el(
        "div",
        "card-meta",
        "仅支持纯文本，单条最多 2000 字；需要机器人已在目标群内。发送间隔沿用插件「消息发送间隔」配置。",
      ),
    );

    const broadcastToolbar = el("div", "toolbar");
    const selectAllBtn = el("button", "btn tiny", "全选");
    const clearAllBtn = el("button", "btn tiny", "清空");
    broadcastToolbar.appendChild(selectAllBtn);
    broadcastToolbar.appendChild(clearAllBtn);
    const groupInfo = el("span", "count-info", "已选 0 / 共 0 群");
    broadcastToolbar.appendChild(groupInfo);
    broadcastCard.appendChild(broadcastToolbar);

    const groupListWrap = el("div", "member-table-wrap");
    const groupListBox = el("div", "");
    groupListWrap.appendChild(groupListBox);
    broadcastCard.appendChild(groupListWrap);

    const field = el("div", "field");
    field.appendChild(el("label", "", "消息内容"));
    const textarea = document.createElement("textarea");
    textarea.maxLength = MAX_MESSAGE_LEN;
    textarea.rows = 5;
    textarea.placeholder = "输入要发送的纯文本消息…";
    field.appendChild(textarea);
    const charInfo = el("div", "count-info", `0 / ${MAX_MESSAGE_LEN}`);
    field.appendChild(charInfo);
    broadcastCard.appendChild(field);

    textarea.addEventListener("input", () => {
      charInfo.textContent = `${textarea.value.length} / ${MAX_MESSAGE_LEN}`;
    });

    const broadcastActions = el("div", "card-actions");
    const sendBtn = el("button", "btn primary", "发送");
    sendBtn.addEventListener("click", () => {
      const message = textarea.value.trim();
      const count = state.broadcastGroups.size;
      if (!message) {
        setStatus("请输入消息内容", true);
        return;
      }
      if (message.length > MAX_MESSAGE_LEN) {
        setStatus(`消息内容不能超过 ${MAX_MESSAGE_LEN} 字`, true);
        return;
      }
      if (!count) {
        setStatus("请先勾选要发送的群", true);
        return;
      }
      setStatus(`将发送到 ${count} 个群，再点一次按钮确认`);
      twoStepConfirm(sendBtn, `再点一次确认发送（${count} 个群）`, doBroadcast);
    });
    broadcastActions.appendChild(sendBtn);
    broadcastCard.appendChild(broadcastActions);

    const resultBox = el("div", "");
    broadcastCard.appendChild(resultBox);
    root.appendChild(broadcastCard);

    // ==================== 渲染 ====================
    function setMode(mode) {
      state.mode = mode;
      silentCard.hidden = mode !== "silent";
      broadcastCard.hidden = mode !== "broadcast";
      for (const [key, btn] of tabButtons) {
        btn.classList.toggle("active", key === mode);
      }
      setStatus("");
    }

    function renderGroupSelect() {
      groupSelect.innerHTML = "";
      if (!state.groups.length) {
        groupSelect.appendChild(new Option("暂无可管理的群", ""));
        groupSelect.disabled = true;
        state.groupId = "";
        return;
      }
      groupSelect.disabled = false;
      for (const g of state.groups) {
        const label = g.group_name
          ? `${g.group_name}（${g.group_id}）`
          : String(g.group_id);
        groupSelect.appendChild(new Option(label, String(g.group_id)));
      }
      if (!state.groups.some((g) => String(g.group_id) === state.groupId)) {
        state.groupId = String(state.groups[0].group_id);
      }
      groupSelect.value = state.groupId;
    }

    function renderMembers() {
      tbody.innerHTML = "";
      const members = state.members;
      selectedInfo.textContent = `已选 ${state.selected.size} / 共 ${members.length} 人`;

      if (!members.length) {
        const tr = document.createElement("tr");
        const td = el("td", "muted", state.groupId ? "暂无名单，点击「查询名单」" : "请先选择群");
        td.colSpan = 5;
        tr.appendChild(td);
        tbody.appendChild(tr);
        checkAll.checked = false;
        checkAll.indeterminate = false;
        return;
      }

      members.forEach((m, index) => {
        const uid = Number(m.user_id);
        const tr = document.createElement("tr");

        tr.appendChild(el("td", "muted", String(index + 1)));

        const nameTd = document.createElement("td");
        nameTd.appendChild(
          el("span", "member-name", m.card || m.nickname || String(uid)),
        );
        nameTd.appendChild(document.createTextNode(" "));
        nameTd.appendChild(el("span", "small muted", `QQ ${uid}`));
        tr.appendChild(nameTd);

        tr.appendChild(el("td", "muted", fmtTime(m.join_time)));
        tr.appendChild(
          el(
            "td",
            m.last_sent_time ? "muted" : "muted small",
            m.last_sent_time ? fmtTime(m.last_sent_time) : "从未发言",
          ),
        );

        const checkTd = document.createElement("td");
        const box = document.createElement("input");
        box.type = "checkbox";
        box.checked = state.selected.has(uid);
        const toggle = (checked) => {
          if (checked) state.selected.add(uid);
          else state.selected.delete(uid);
          box.checked = checked;
          selectedInfo.textContent = `已选 ${state.selected.size} / 共 ${members.length} 人`;
          updateCheckAll();
        };
        box.addEventListener("click", (event) => {
          event.stopPropagation();
          toggle(box.checked);
        });
        checkTd.appendChild(box);
        tr.appendChild(checkTd);

        tr.addEventListener("click", () => toggle(!state.selected.has(uid)));
        tbody.appendChild(tr);
      });

      updateCheckAll();
    }

    function updateCheckAll() {
      const total = state.members.length;
      const selected = state.selected.size;
      checkAll.checked = total > 0 && selected === total;
      checkAll.indeterminate = selected > 0 && selected < total;
    }

    function renderBroadcastGroups() {
      groupListBox.innerHTML = "";
      groupInfo.textContent = `已选 ${state.broadcastGroups.size} / 共 ${state.groups.length} 群`;
      if (!state.groups.length) {
        groupListBox.appendChild(
          el("div", "empty small", "暂无可管理的群，请确认机器人已加入群聊"),
        );
        return;
      }
      for (const g of state.groups) {
        const gid = Number(g.group_id);
        const row = document.createElement("label");
        row.style.display = "flex";
        row.style.alignItems = "center";
        row.style.gap = "8px";
        row.style.padding = "6px 4px";
        row.style.borderBottom = "1px solid var(--border)";
        row.style.cursor = "pointer";

        const box = document.createElement("input");
        box.type = "checkbox";
        box.checked = state.broadcastGroups.has(gid);
        box.addEventListener("change", () => {
          if (box.checked) state.broadcastGroups.add(gid);
          else state.broadcastGroups.delete(gid);
          groupInfo.textContent = `已选 ${state.broadcastGroups.size} / 共 ${state.groups.length} 群`;
        });
        row.appendChild(box);

        const name = el(
          "span",
          "member-name",
          g.group_name ? `${g.group_name}（${gid}）` : String(gid),
        );
        row.appendChild(name);
        groupListBox.appendChild(row);
      }
    }

    selectAllBtn.addEventListener("click", () => {
      state.broadcastGroups.clear();
      for (const g of state.groups) state.broadcastGroups.add(Number(g.group_id));
      renderBroadcastGroups();
    });

    clearAllBtn.addEventListener("click", () => {
      state.broadcastGroups.clear();
      renderBroadcastGroups();
    });

    function updateDisabledState() {
      queryBtn.disabled = !state.ready || state.busy;
      sendBtn.disabled = !state.ready;
    }

    // ==================== 数据交互 ====================
    async function loadGroups() {
      setStatus("加载中…");
      try {
        const data = await bridge.apiGet("memberops/groups");
        state.groups = Array.isArray(data.groups) ? data.groups : [];
        state.ready = state.groups.length > 0;
        renderGroupSelect();
        renderBroadcastGroups();
        if (!state.ready) {
          renderMembers();
          setStatus("没有可管理的群，请确认机器人已登录并加入群聊", true);
        } else {
          setStatus("");
          // 首次进入自动拉一次名单，避免表格空着还要手动点「查询名单」
          await loadSilent(true);
        }
      } catch (e) {
        state.groups = [];
        state.ready = false;
        renderGroupSelect();
        renderBroadcastGroups();
        renderMembers();
        setStatus(`加载群列表失败：${e.message}`, true);
      } finally {
        updateDisabledState();
      }
    }

    async function loadSilent(quiet) {
      if (!state.groupId || state.busy) return;
      state.busy = true;
      updateDisabledState();
      if (!quiet) setStatus("加载中…");
      try {
        const limit = Math.max(
          1,
          Math.min(Number(limitInput.value) || 20, MAX_LIMIT),
        );
        const silentDays = Math.max(
          0,
          Math.min(Number(daysInput.value) || 0, MAX_SILENT_DAYS),
        );
        limitInput.value = String(limit);
        daysInput.value = String(silentDays);
        const data = await bridge.apiGet("memberops/silent", {
          group_id: state.groupId,
          limit,
          silent_days: silentDays,
        });
        state.members = Array.isArray(data.members) ? data.members : [];
        state.selected.clear();
        renderMembers();
        if (!quiet) {
          setStatus(
            state.members.length
              ? `群 ${state.groupId} 共 ${state.members.length} 人符合条件`
              : `群 ${state.groupId} 没有符合条件的潜水成员`,
          );
        }
      } catch (e) {
        state.members = [];
        state.selected.clear();
        renderMembers();
        if (!quiet) setStatus(`查询失败：${e.message}`, true);
        throw e;
      } finally {
        state.busy = false;
        updateDisabledState();
      }
    }

    async function doKick() {
      const ids = [...state.selected];
      if (!ids.length) {
        setStatus("请先勾选要踢出的成员", true);
        return;
      }
      kickBtn.disabled = true;
      setStatus(`正在踢出 ${ids.length} 名成员…`);
      try {
        const data = await bridge.apiPost("memberops/kick", {
          group_id: Number(state.groupId),
          user_ids: ids,
          confirm: true,
        });
        const kicked = Array.isArray(data.kicked) ? data.kicked : [];
        const failed = Array.isArray(data.failed) ? data.failed : [];
        let text = data.message || `成功 ${kicked.length} 人，失败 ${failed.length} 人`;
        if (failed.length) {
          const brief = failed
            .slice(0, 5)
            .map((f) => `${f.user_id}（${f.error}）`)
            .join("；");
          text += `\n失败详情：${brief}`;
          if (failed.length > 5) text += `；其余 ${failed.length - 5} 人未展示`;
        }
        try {
          await loadSilent(true);
        } catch (_) {
          /* 重新查询失败不覆盖本次踢出结果 */
        }
        setStatus(text, kicked.length === 0);
      } catch (e) {
        setStatus(`踢出失败：${e.message}`, true);
      } finally {
        kickBtn.disabled = false;
      }
    }

    async function doBroadcast() {
      const message = textarea.value.trim();
      const groups = [...state.broadcastGroups];
      sendBtn.disabled = true;
      setStatus(`正在发送到 ${groups.length} 个群…`);
      try {
        const data = await bridge.apiPost("memberops/broadcast", {
          message,
          groups,
        });
        const ok = Array.isArray(data.ok) ? data.ok : [];
        const failed = Array.isArray(data.failed) ? data.failed : [];

        resultBox.innerHTML = "";
        resultBox.appendChild(
          el(
            "div",
            "card-meta",
            `成功 ${ok.length} 个群${ok.length ? `：${ok.join("、")}` : ""}`,
          ),
        );
        if (failed.length) {
          const lines = failed
            .slice(0, 10)
            .map((f) => `${f.group_id}（${f.error}）`)
            .join("；");
          let text = `失败 ${failed.length} 个群：${lines}`;
          if (failed.length > 10) text += `；其余 ${failed.length - 10} 个未展示`;
          resultBox.appendChild(el("div", "card-meta", text));
        }
        setStatus(data.message || "发送完成", ok.length === 0);
      } catch (e) {
        setStatus(`发送失败：${e.message}`, true);
      } finally {
        updateDisabledState();
      }
    }

    // ---------- 启动 ----------
    renderGroupSelect();
    renderMembers();
    renderBroadcastGroups();
    await loadGroups();

    return () => {
      root.querySelectorAll(".btn.armed").forEach((btn) => {
        clearTimeout(Number(btn.dataset.timer || 0));
      });
    };
  },
};
