// 群签到模块：概览 / 今日榜 / 成员榜 / 卡片预览 / 参数设置
const bridge = window.AstrBotPluginPage;

const SORT_TABS = [
  ["total", "累计天数"],
  ["points", "积分"],
  ["streak", "连签"],
  ["month", "本月活跃"],
];

const QUOTE_SOURCES = [
  ["poetry", "内置诗词"],
  ["hitokoto", "一言"],
  ["file", "本地词库"],
  ["off", "不显示"],
];

const COLOR_MODES = [
  ["daily", "每日轮换"],
  ["user", "按用户固定"],
  ["fixed", "固定色号"],
];

const BG_MODES = [
  ["auto", "自动昼夜"],
  ["day", "强制浅色"],
  ["night", "强制深色"],
];

// 参数表单定义：key 对应后端 settings 字段，config 对应插件配置键
const SETTING_FIELDS = [
  { key: "enabled", config: "checkin_enabled", label: "启用群签到", kind: "bool", hint: "关闭后不响应签到与排行指令" },
  { key: "cmd_names", config: "checkin_cmd_names", label: "签到指令名", kind: "list", hint: "逗号分隔，精确匹配；修改后需重载插件" },
  { key: "points_min", config: "checkin_points_min", label: "单次积分下限", kind: "int", min: 0, max: 100000 },
  { key: "points_max", config: "checkin_points_max", label: "单次积分上限", kind: "int", min: 0, max: 100000 },
  { key: "bonus_top", config: "checkin_bonus_top", label: "额外奖励名次", kind: "int", min: 0, max: 1000, hint: "当日前 N 名额外加分，0 表示不设奖励" },
  { key: "bonus_min", config: "checkin_bonus_min", label: "额外奖励下限", kind: "int", min: 0, max: 100000 },
  { key: "bonus_max", config: "checkin_bonus_max", label: "额外奖励上限", kind: "int", min: 0, max: 100000 },
  { key: "re_mute", config: "checkin_re_mute", label: "重复签到禁言（秒）", kind: "int", min: 0, max: 86400, hint: "0 表示只提醒不禁言" },
  { key: "label_sign", config: "checkin_label_sign", label: "累计天数标签", kind: "text" },
  { key: "label_rank", config: "checkin_label_rank", label: "名次标签", kind: "text" },
  { key: "label_active", config: "checkin_label_active", label: "活跃标签", kind: "text" },
  { key: "footer", config: "checkin_footer", label: "卡片底部文案", kind: "text", hint: "变量：{nickname} {total} {rank} {points} {streak} {active} {gain} {date} {group}" },
  { key: "quote_source", config: "checkin_quote_source", label: "文案来源", kind: "select", options: QUOTE_SOURCES },
  { key: "quote_file", config: "checkin_quote_file", label: "本地词库路径", kind: "text", hint: "文案来源选「本地词库」时生效" },
  { key: "color_mode", config: "checkin_color_mode", label: "配色模式", kind: "select", options: COLOR_MODES },
  { key: "color_fixed", config: "checkin_color_fixed", label: "固定色号（1-16）", kind: "int", min: 1, max: 16, hint: "仅「固定色号」模式生效：1赤 2朱砂 3橙 4金 5黄绿 6草绿 7青绿 8青 9天蓝 10蓝 11靛蓝 12蓝紫 13紫 14品红 15玫红 16珊瑚" },
  { key: "bg_mode", config: "checkin_bg_mode", label: "背景模式", kind: "select", options: BG_MODES, hint: "自动：19:00-07:00 使用深色背景" },
  { key: "show_avatar", config: "checkin_show_avatar", label: "卡片显示头像", kind: "bool" },
  { key: "rank_size", config: "checkin_rank_size", label: "排行榜人数", kind: "int", min: 3, max: 30 },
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

function formatTime(iso) {
  if (!iso || typeof iso !== "string") return "";
  return iso.replace("T", " ").slice(11, 19);
}

export const checkinModule = {
  id: "checkin",
  title: "群签到",
  description: "彩虹签到：配色按日轮换、昼夜卡片、积分与名次奖励；在此查看今日榜、成员榜并调整展示参数",

  async mount(root, shell) {
    const { setStatus } = shell;
    const state = {
      summary: null,
      group: null,
      groupId: "",
      sort: "total",
      preview: null,
      previewUser: "",
      previewTheme: "",
      busy: false,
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
      state.preview = null;
      state.previewUser = "";
      renderPreview();
      loadGroup();
    });
    toolbar.appendChild(groupSelect);

    const refreshBtn = el("button", "btn", "刷新");
    refreshBtn.addEventListener("click", () => {
      setStatus("");
      loadSummary();
    });
    toolbar.appendChild(refreshBtn);

    const previewBtn = el("button", "btn", "预览卡片");
    previewBtn.addEventListener("click", () => {
      const member = (state.group?.members || [])[0];
      if (!member) {
        setStatus("先有签到记录才能预览卡片", true);
        return;
      }
      openPreview(member.user_id);
    });
    toolbar.appendChild(previewBtn);

    const countInfo = el("span", "count-info");
    toolbar.appendChild(countInfo);
    root.appendChild(toolbar);

    // ---------- 群详情 / 预览 / 参数 ----------
    const groupPanel = el("div", "checkin-group");
    root.appendChild(groupPanel);

    const previewPanel = el("div", "preview-panel");
    previewPanel.hidden = true;
    root.appendChild(previewPanel);

    const settingsBox = el("details", "settings-box");
    settingsBox.appendChild(
      el("summary", "", "签到参数（保存后立即生效，指令名需重载插件）"),
    );
    const settingsPanel = el("div", "settings-panel");
    settingsBox.appendChild(settingsPanel);
    root.appendChild(settingsBox);

    // ==================== 数据加载 ====================

    async function loadSummary() {
      if (state.busy) return;
      state.busy = true;
      try {
        const data = await bridge.apiGet("checkin/summary");
        state.summary = data;
        renderStats();
        renderGroupSelect();
        renderSettings();
        const groups = data.groups || [];
        if (!groups.length) {
          state.groupId = "";
          state.group = null;
          renderGroup();
          return;
        }
        if (!groups.some((g) => g.group_id === state.groupId)) {
          state.groupId = groups[0].group_id;
        }
        groupSelect.value = state.groupId;
        await loadGroup();
      } catch (e) {
        setStatus(`加载失败：${e.message}`, true);
      } finally {
        state.busy = false;
      }
    }

    async function loadGroup() {
      if (!state.groupId) return;
      try {
        const data = await bridge.apiGet("checkin/group", {
          group_id: state.groupId,
          sort: state.sort,
          limit: 200,
        });
        state.group = data;
        renderGroup();
      } catch (e) {
        setStatus(`加载群数据失败：${e.message}`, true);
      }
    }

    // ==================== 渲染 ====================

    function renderStats() {
      const s = state.summary || {};
      const settings = s.settings || {};
      statGrid.innerHTML = "";
      const cards = [
        ["今日签到", `${s.today_count || 0}`, s.date || ""],
        ["参与群", `${s.group_count || 0}`, "已产生签到记录的群"],
        ["签到成员", `${s.user_count || 0}`, "各群成员数之和"],
        [
          "当前规则",
          `${settings.points_min ?? "-"}~${settings.points_max ?? "-"} 分`,
          `前 ${settings.bonus_top ?? 0} 名 +${settings.bonus_min ?? 0}~${settings.bonus_max ?? 0}`,
        ],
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
      const groups = state.summary?.groups || [];
      groupSelect.innerHTML = "";
      if (!groups.length) {
        groupSelect.appendChild(new Option("暂无签到群", ""));
        groupSelect.disabled = true;
        return;
      }
      groupSelect.disabled = false;
      for (const g of groups) {
        const name = g.group_name ? `${g.group_name}（${g.group_id}）` : g.group_id;
        groupSelect.appendChild(
          new Option(`${name} · 今日 ${g.today_count}`, g.group_id),
        );
      }
      groupSelect.value = state.groupId;
    }

    function renderGroup() {
      const data = state.group;
      countInfo.textContent = "";
      if (!state.groupId || !data) {
        groupPanel.innerHTML =
          '<div class="empty">还没有群产生签到记录。在群里发一次「签到」后回到这里刷新即可。</div>';
        return;
      }
      countInfo.textContent = `共 ${data.user_count} 人 · 累计 ${data.sign_total} 次签到`;

      groupPanel.innerHTML = "";

      const head = el("div", "card card-head-row");
      const title = el("div");
      title.appendChild(el("div", "card-title", data.group_name || `群 ${data.group_id}`));
      title.appendChild(
        el(
          "div",
          "card-meta",
          `群号 ${data.group_id} · 今日已签 ${(data.today || []).length} 人 · ${data.date}`,
        ),
      );
      head.appendChild(title);
      groupPanel.appendChild(head);

      const grid = el("div", "checkin-columns");

      // 今日签到顺序
      const todayBox = el("div", "card");
      todayBox.appendChild(el("div", "card-title", "今日签到顺序"));
      const todayList = el("div", "today-list");
      if (!(data.today || []).length) {
        todayList.appendChild(el("div", "empty small", "今天还没有人签到"));
      } else {
        for (const item of data.today) {
          const row = el("button", "today-item");
          row.innerHTML = `<span class="today-rank">${item.rank}</span>
            <span class="today-name">${esc(item.name)}</span>
            <span class="today-time">${esc(formatTime(item.time))}</span>`;
          row.addEventListener("click", () => openPreview(item.user_id));
          todayList.appendChild(row);
        }
      }
      todayBox.appendChild(todayList);
      grid.appendChild(todayBox);

      // 成员榜
      const memberBox = el("div", "card");
      const memberHead = el("div", "card-head");
      memberHead.appendChild(el("div", "card-title", "成员榜"));
      const tabs = el("div", "filters");
      for (const [key, label] of SORT_TABS) {
        const btn = el(
          "button",
          "filter-btn" + (key === state.sort ? " active" : ""),
          label,
        );
        btn.dataset.sort = key;
        btn.addEventListener("click", () => {
          state.sort = key;
          tabs.querySelectorAll(".filter-btn").forEach((b) => {
            b.classList.toggle("active", b.dataset.sort === key);
          });
          loadGroup();
        });
        tabs.appendChild(btn);
      }
      memberHead.appendChild(tabs);
      memberBox.appendChild(memberHead);

      const table = document.createElement("table");
      table.className = "table";
      table.innerHTML = `<thead><tr>
          <th>#</th><th>昵称</th><th class="num">累计</th><th class="num">连签</th>
          <th class="num">积分</th><th class="num">本月</th><th>最近</th><th></th>
        </tr></thead>`;
      const tbody = document.createElement("tbody");
      data.members.forEach((m, i) => {
        const tr = document.createElement("tr");
        tr.innerHTML = `<td class="muted">${i + 1}</td>
          <td><span class="member-name">${esc(m.name)}${m.today ? '<span class="dot" title="今日已签"></span>' : ""}</span>
            <span class="muted small">${esc(m.user_id)}</span></td>
          <td class="num">${m.total}</td>
          <td class="num">${m.streak}</td>
          <td class="num">${m.points}</td>
          <td class="num">${m.month_days}</td>
          <td class="muted">${esc(m.last || "-")}</td>
          <td><button class="btn tiny">预览</button></td>`;
        tr.querySelector("button").addEventListener("click", () => openPreview(m.user_id));
        tbody.appendChild(tr);
      });
      table.appendChild(tbody);
      memberBox.appendChild(table);
      grid.appendChild(memberBox);

      groupPanel.appendChild(grid);
    }

    function renderPreview() {
      if (!state.preview) {
        previewPanel.hidden = true;
        previewPanel.innerHTML = "";
        return;
      }
      previewPanel.hidden = false;
      previewPanel.innerHTML = "";

      const head = el("div", "card-head");
      head.appendChild(
        el("div", "card-title", `卡片预览 · ${state.preview.nickname || state.previewUser}`),
      );
      const themeWrap = el("div", "filters");
      for (const [key, label] of [["", "自动"], ["day", "浅色"], ["night", "深色"]]) {
        const btn = el(
          "button",
          "filter-btn" + (key === state.previewTheme ? " active" : ""),
          label,
        );
        btn.addEventListener("click", () => openPreview(state.previewUser, key));
        themeWrap.appendChild(btn);
      }
      head.appendChild(themeWrap);
      const close = el("button", "btn", "关闭");
      close.addEventListener("click", () => {
        state.preview = null;
        renderPreview();
      });
      head.appendChild(close);
      previewPanel.appendChild(head);

      const img = document.createElement("img");
      img.className = "preview-img";
      img.src = state.preview.image;
      img.alt = "签到卡片预览";
      previewPanel.appendChild(img);
      previewPanel.appendChild(
        el(
          "div",
          "card-meta",
          `今日第 ${state.preview.rank} 位 · 色号 ${state.preview.color_index} · ${
            state.preview.night ? "深色背景" : "浅色背景"
          }`,
        ),
      );
    }

    async function openPreview(userId, theme) {
      if (!state.groupId || !userId) return;
      const nextTheme = theme === undefined ? state.previewTheme : theme;
      try {
        const params = { group_id: state.groupId, user_id: userId };
        if (nextTheme) params.theme = nextTheme;
        const data = await bridge.apiGet("checkin/preview", params);
        state.preview = data;
        state.previewUser = userId;
        state.previewTheme = nextTheme;
        renderPreview();
      } catch (e) {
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
          await bridge.apiPost("checkin/settings", payload);
          setStatus("签到参数已保存");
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
      state.preview = null;
    };
  },
};
