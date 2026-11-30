// 资料卡模块：群成员列表 / 卡片实时预览 / 展示参数
const bridge = window.AstrBotPluginPage;

const BG_MODES = [
  ["auto", "自动昼夜"],
  ["day", "强制浅色"],
  ["night", "强制深色"],
];

const SETTING_FIELDS = [
  { key: "enabled", config: "profile_enabled", label: "启用资料卡", kind: "bool", hint: "关闭后资料卡指令不响应" },
  { key: "cmd_names", config: "profile_cmd_names", label: "触发指令名", kind: "list", hint: "逗号分隔，精确匹配；修改后需重载插件" },
  { key: "groups", config: "profile_groups", label: "仅限群号", kind: "list", hint: "留空表示所有群可用" },
  { key: "allow_other", config: "profile_allow_other", label: "允许查看他人", kind: "bool", hint: "关闭后只能看自己的资料卡" },
  { key: "bg_mode", config: "profile_bg_mode", label: "昼夜模式", kind: "select", options: BG_MODES, hint: "自动：19:00-07:00 使用深色面板" },
  { key: "show_honor", config: "profile_show_honor", label: "显示群荣誉徽章", kind: "bool" },
  { key: "show_level_icons", config: "profile_show_level_icons", label: "显示等级图标", kind: "bool" },
  { key: "footer", config: "profile_footer", label: "卡片底部文案", kind: "text", hint: "变量：{group} {card} {nickname} {level} {title} {join} {last} {days} {date}" },
  { key: "cache_ttl", config: "profile_cache_ttl", label: "成员信息缓存（秒）", kind: "int", min: 0, max: 3600, hint: "0 表示每次实时查询" },
  { key: "cooldown", config: "profile_cooldown", label: "指令冷却（秒）", kind: "int", min: 0, max: 600, hint: "0 表示不限制" },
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

const SEX_LABEL = { male: "男", female: "女", unknown: "未知" };

export const profileModule = {
  id: "profile",
  title: "资料卡",
  description: "群成员名片卡：左侧头像 + 右侧面板，按性别取色、昼夜自动切换；在此挑选成员预览并调整展示参数",

  async mount(root, shell) {
    const { setStatus } = shell;
    const state = {
      summary: null,
      groups: [],
      groupId: "",
      members: [],
      filter: "",
      selected: "",
      preview: null,
      theme: "",
      previewSeq: 0,
    };

    // ---------- 概览 ----------
    const statGrid = el("div", "stat-grid");
    root.appendChild(statGrid);

    // ---------- 工具栏 ----------
    const toolbar = el("div", "toolbar");
    const groupSelect = document.createElement("select");
    groupSelect.className = "select";
    groupSelect.addEventListener("change", () => {
      state.groupId = groupSelect.value;
      state.filter = "";
      searchInput.value = "";
      state.preview = null;
      state.selected = "";
      renderPreview();
      loadMembers();
    });
    toolbar.appendChild(groupSelect);

    const searchInput = document.createElement("input");
    searchInput.className = "input";
    searchInput.placeholder = "搜索昵称 / QQ号";
    searchInput.addEventListener("input", () => {
      state.filter = searchInput.value.trim();
      renderMembers();
    });
    toolbar.appendChild(searchInput);

    const refreshBtn = el("button", "btn", "刷新");
    refreshBtn.addEventListener("click", () => {
      setStatus("");
      loadSummary(true);
    });
    toolbar.appendChild(refreshBtn);

    const countInfo = el("span", "count-info");
    toolbar.appendChild(countInfo);
    root.appendChild(toolbar);

    // ---------- 主体：成员列表 + 预览 ----------
    const columns = el("div", "profile-columns");
    const listCard = el("div", "card");
    const listHead = el("div", "card-head");
    listHead.appendChild(el("div", "card-title", "群成员"));
    listCard.appendChild(listHead);
    const listWrap = el("div", "member-table-wrap");
    listCard.appendChild(listWrap);
    columns.appendChild(listCard);

    const previewPanel = el("div", "preview-panel");
    previewPanel.hidden = true;
    columns.appendChild(previewPanel);
    root.appendChild(columns);

    // ---------- 参数 ----------
    const settingsBox = el("details", "settings-box");
    settingsBox.appendChild(
      el("summary", "", "资料卡参数（保存后立即生效，指令名需重载插件）"),
    );
    const settingsPanel = el("div", "settings-panel");
    settingsBox.appendChild(settingsPanel);
    root.appendChild(settingsBox);

    // ==================== 数据加载 ====================

    async function loadSummary(force = false) {
      try {
        const data = await bridge.apiGet("profile/summary");
        state.summary = data;
        state.groups = data.groups || [];
        renderStats();
        renderGroupSelect();
        renderSettings();
        if (data.error) setStatus(data.error, true);
        if (!state.groups.length) {
          state.groupId = "";
          state.members = [];
          state.preview = null;
          renderMembers();
          renderPreview();
          return;
        }
        if (!state.groups.some((g) => g.group_id === state.groupId)) {
          state.groupId = state.groups[0].group_id;
        }
        groupSelect.value = state.groupId;
        await loadMembers(force);
      } catch (e) {
        setStatus(`加载失败：${e.message}`, true);
      }
    }

    async function loadMembers(force = false) {
      if (!state.groupId) return;
      countInfo.textContent = "正在拉取成员…";
      try {
        const data = await bridge.apiGet("profile/members", {
          group_id: state.groupId,
          refresh: force ? 1 : 0,
        });
        state.members = data.members || [];
        countInfo.textContent = `共 ${data.count || state.members.length} 人`;
        renderMembers();
        if (state.members.length) {
          await openPreview(state.members[0].user_id);
        }
      } catch (e) {
        countInfo.textContent = "";
        setStatus(`加载成员失败：${e.message}`, true);
      }
    }

    // ==================== 渲染 ====================

    function renderStats() {
      const s = state.summary || {};
      const settings = s.settings || {};
      statGrid.innerHTML = "";
      const cards = [
        ["状态", settings.enabled ? "已启用" : "已关闭", (settings.cmd_names || []).join(" / ")],
        ["可查看他人", settings.allow_other ? "允许" : "仅自己", settings.allow_other ? "支持 @某人 / QQ号" : "只回应自己的资料卡"],
        ["昼夜", BG_MODES.find(([k]) => k === settings.bg_mode)?.[1] || "-", settings.show_honor ? "显示群荣誉徽章" : "不显示群荣誉"],
        ["缓存 / 冷却", `${settings.cache_ttl ?? 0}s / ${settings.cooldown ?? 0}s`, "成员信息缓存 / 指令冷却"],
      ];
      for (const [label, value, sub] of cards) {
        const card = el("div", "stat-card");
        card.appendChild(el("div", "stat-label", label));
        card.appendChild(el("div", "stat-value", value));
        card.appendChild(el("div", "stat-sub", sub));
        statGrid.appendChild(card);
      }
    }

    function renderGroupSelect() {
      groupSelect.innerHTML = "";
      if (!state.groups.length) {
        groupSelect.appendChild(new Option("暂无可用群", ""));
        groupSelect.disabled = true;
        return;
      }
      groupSelect.disabled = false;
      for (const g of state.groups) {
        const name = g.group_name ? `${g.group_name}（${g.group_id}）` : g.group_id;
        groupSelect.appendChild(new Option(name, g.group_id));
      }
      groupSelect.value = state.groupId;
    }

    function visibleMembers() {
      const key = state.filter.toLowerCase();
      const list = key
        ? state.members.filter(
            (m) =>
              String(m.name || "").toLowerCase().includes(key) ||
              String(m.nickname || "").toLowerCase().includes(key) ||
              String(m.user_id).includes(key),
          )
        : state.members;
      return list.slice(0, 300);
    }

    function renderMembers() {
      listWrap.innerHTML = "";
      if (!state.groupId) {
        listWrap.appendChild(
          el("div", "empty", "还没有拿到群列表。确认机器人已登录 QQ 后点「刷新」。"),
        );
        return;
      }
      const members = visibleMembers();
      if (!members.length) {
        listWrap.appendChild(el("div", "empty small", "没有匹配的成员"));
        return;
      }
      const table = document.createElement("table");
      table.className = "table";
      table.innerHTML = `<thead><tr>
          <th>成员</th><th class="num">等级</th><th>头衔</th><th class="num">性别</th>
        </tr></thead>`;
      const tbody = document.createElement("tbody");
      for (const m of members) {
        const tr = document.createElement("tr");
        if (m.user_id === state.selected) tr.className = "active-row";
        tr.innerHTML = `<td><span class="member-name">${esc(m.name)}</span>
            <span class="muted small">${esc(m.user_id)}</span></td>
          <td class="num">${esc(m.level_text || "-")}</td>
          <td class="muted">${esc(m.title || "-")}</td>
          <td class="num muted">${esc(SEX_LABEL[m.sex] || "-")}</td>`;
        tr.addEventListener("click", () => openPreview(m.user_id));
        tbody.appendChild(tr);
      }
      table.appendChild(tbody);
      listWrap.appendChild(table);
    }

    function renderPreview() {
      if (!state.preview) {
        previewPanel.hidden = true;
        previewPanel.innerHTML = "";
        return;
      }
      previewPanel.hidden = false;
      previewPanel.innerHTML = "";

      const fields = state.preview.fields || {};
      const head = el("div", "card-head");
      head.appendChild(el("div", "card-title", fields.name || state.selected));
      const themeWrap = el("div", "filters");
      for (const [key, label] of [["", "自动"], ["day", "浅色"], ["night", "深色"]]) {
        const btn = el(
          "button",
          "filter-btn" + (key === state.theme ? " active" : ""),
          label,
        );
        btn.addEventListener("click", () => openPreview(state.selected, key));
        themeWrap.appendChild(btn);
      }
      head.appendChild(themeWrap);
      previewPanel.appendChild(head);

      const img = document.createElement("img");
      img.className = "preview-img wide";
      img.src = state.preview.image;
      img.alt = "资料卡预览";
      previewPanel.appendChild(img);

      const chips = [
        fields.group ? `群：${fields.group}` : "",
        `等级 ${fields.level || "-"}`,
        `头衔 ${fields.title || "-"}`,
        `入群 ${fields.join || "-"}`,
        `发言 ${fields.last || "-"}`,
        fields.honors?.length ? `徽章：${fields.honors.join("、")}` : "",
      ].filter(Boolean);
      previewPanel.appendChild(el("div", "card-meta", chips.join(" · ")));
    }

    async function openPreview(userId, theme) {
      if (!state.groupId || !userId) return;
      const nextTheme = theme === undefined ? state.theme : theme;
      const seq = ++state.previewSeq;
      state.selected = userId;
      renderMembers();
      try {
        const params = { group_id: state.groupId, user_id: userId };
        if (nextTheme) params.theme = nextTheme;
        const data = await bridge.apiGet("profile/preview", params);
        if (seq !== state.previewSeq) return; // 快速切换时丢弃旧结果
        state.preview = data;
        state.theme = nextTheme;
        renderPreview();
      } catch (e) {
        if (seq !== state.previewSeq) return;
        state.preview = null;
        renderPreview();
        setStatus(`预览失败：${e.message}`, true);
      }
    }

    // ==================== 参数设置 ====================

    function buildControl(field, value) {
      if (field.kind === "bool") {
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = !!value;
        return { node: input, read: () => input.checked };
      }
      if (field.kind === "select") {
        const select = document.createElement("select");
        select.className = "select";
        for (const [key, label] of field.options) select.appendChild(new Option(label, key));
        select.value = value;
        return { node: select, read: () => select.value };
      }
      if (field.kind === "int") {
        const input = document.createElement("input");
        input.type = "number";
        input.className = "input";
        input.value = value ?? 0;
        if (field.min !== undefined) input.min = field.min;
        if (field.max !== undefined) input.max = field.max;
        return { node: input, read: () => Number(input.value) || 0 };
      }
      const input = document.createElement("input");
      input.type = "text";
      input.className = "input";
      input.value = field.kind === "list" ? (value || []).join(",") : value ?? "";
      const read =
        field.kind === "list"
          ? () =>
              input.value
                .split(/[,，\s]+/)
                .map((v) => v.trim())
                .filter(Boolean)
          : () => input.value;
      return { node: input, read };
    }

    function renderSettings() {
      const settings = state.summary?.settings;
      if (!settings) return;
      settingsPanel.innerHTML = "";

      const grid = el("div", "settings-grid");
      const readers = [];
      for (const field of SETTING_FIELDS) {
        const { node, read } = buildControl(field, settings[field.key]);
        readers.push([field, read]);
        const wrap = el("div", "field");
        wrap.appendChild(el("label", "", field.label));
        wrap.appendChild(node);
        if (field.hint) wrap.appendChild(el("div", "card-meta", field.hint));
        grid.appendChild(wrap);
      }
      settingsPanel.appendChild(grid);

      const actions = el("div", "card-actions");
      const saveBtn = el("button", "btn primary", "保存参数");
      saveBtn.addEventListener("click", async () => {
        const payload = {};
        for (const [field, read] of readers) payload[field.config] = read();
        saveBtn.disabled = true;
        try {
          await bridge.apiPost("profile/settings", payload);
          setStatus("资料卡参数已保存");
          await loadSummary();
        } catch (e) {
          setStatus(`保存失败：${e.message}`, true);
        } finally {
          saveBtn.disabled = false;
        }
      });
      actions.appendChild(saveBtn);
      settingsPanel.appendChild(actions);
    }

    // ---------- 启动 ----------
    await loadSummary();

    return () => {
      state.previewSeq += 1;
      state.preview = null;
    };
  },
};
