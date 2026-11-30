// 网页反馈模块：反馈链接 / 访问令牌 / 上传限制 / 邮件通知配置
const bridge = window.AstrBotPluginPage;

// 表单分组：key 与后端 settings 字段一一对应
const SETTING_GROUPS = [
  {
    title: "基础",
    fields: [
      {
        key: "web_enabled",
        label: "启用网页反馈",
        kind: "bool",
        hint: "关闭后反馈页返回 404，「/反馈」指令也会提示未启用",
      },
      {
        key: "web_base_url",
        label: "对外地址",
        kind: "text",
        placeholder: "留空自动获取，如 https://bot.example.com:6185",
        hint: "群友能访问到的地址前缀，不要带结尾斜杠",
      },
      {
        key: "web_require_token",
        label: "链接需要令牌",
        kind: "bool",
        hint: "开启后只有带 ?t=令牌 的链接才能打开",
      },
    ],
  },
  {
    title: "上传限制",
    fields: [
      { key: "web_max_images", label: "单次最多图片数", kind: "int", min: 1, max: 9 },
      { key: "web_max_image_mb", label: "单张上限（MB）", kind: "int", min: 1, max: 50 },
    ],
  },
  {
    title: "提醒",
    fields: [
      {
        key: "web_notify_admins",
        label: "收到反馈私聊提醒管理员",
        kind: "bool",
        hint: "私聊通知允许添加待办的管理员（最多前 3 个）",
      },
    ],
  },
  {
    title: "邮件通知 SMTP",
    fields: [
      {
        key: "mail_enabled",
        label: "启用邮件通知",
        kind: "bool",
        hint: "留了邮箱的反馈在处理完成时会收到结果邮件",
      },
      { key: "smtp_host", label: "SMTP 服务器", kind: "text", placeholder: "smtp.qq.com" },
      { key: "smtp_port", label: "SMTP 端口", kind: "int", min: 1, max: 65535 },
      {
        key: "smtp_ssl",
        label: "SMTP 使用 SSL 直连",
        kind: "bool",
        hint: "端口 465 保持开启；端口 587 请关闭改用 STARTTLS",
      },
      {
        key: "smtp_user",
        label: "发件邮箱",
        kind: "text",
        placeholder: "完整的邮箱地址，如 123456@qq.com",
      },
      { key: "smtp_password", label: "授权码", kind: "password" },
      {
        key: "smtp_sender_name",
        label: "发件人显示名",
        kind: "text",
        placeholder: "问题反馈",
      },
    ],
  },
];

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export const webFeedbackModule = {
  id: "web-feedback",
  title: "网页反馈",
  description: "群友免登录反馈页：开关、对外地址、访问令牌、上传限制、邮件通知",

  async mount(root, shell) {
    const { setStatus } = shell;
    const state = {
      summary: null,
      readers: [],
      mailMeta: null,
    };

    // ---------- 链接卡片 ----------
    const linkCard = el("div", "card");
    linkCard.appendChild(el("div", "card-title", "反馈链接"));

    const linkRow = el("div", "toolbar");
    const linkInput = document.createElement("input");
    linkInput.className = "input";
    linkInput.readOnly = true;
    linkInput.placeholder = "尚未生成链接";
    linkInput.style.flex = "1";
    linkInput.style.minWidth = "240px";
    linkRow.appendChild(linkInput);

    const copyBtn = el("button", "btn tiny", "复制");
    copyBtn.addEventListener("click", async () => {
      const text = linkInput.value;
      if (!text) {
        setStatus("当前没有可复制的链接", true);
        return;
      }
      try {
        await navigator.clipboard.writeText(text);
        setStatus("链接已复制到剪贴板");
      } catch (e) {
        setStatus("复制失败，请手动选中输入框内容复制", true);
      }
    });
    linkRow.appendChild(copyBtn);

    const openLink = document.createElement("a");
    openLink.className = "btn tiny";
    openLink.target = "_blank";
    openLink.rel = "noopener";
    openLink.textContent = "在浏览器打开";
    openLink.hidden = true;
    linkRow.appendChild(openLink);

    const resetBtn = el("button", "btn danger", "重置令牌");
    resetBtn.addEventListener("click", () => twoStepConfirm(resetBtn, "再点一次确认", resetToken));
    linkRow.appendChild(resetBtn);

    linkCard.appendChild(linkRow);

    const linkHint = el("div", "card-meta", "");
    linkCard.appendChild(linkHint);
    root.appendChild(linkCard);

    // ---------- 参数区 ----------
    const settingsBox = el("details", "settings-box");
    settingsBox.open = true;
    settingsBox.appendChild(el("summary", "", "反馈页参数（保存后立即生效）"));
    const settingsPanel = el("div", "settings-panel");
    settingsBox.appendChild(settingsPanel);
    root.appendChild(settingsBox);

    // ---------- 测试邮件 ----------
    const mailCard = el("div", "card");
    mailCard.appendChild(el("div", "card-title", "测试邮件"));
    mailCard.appendChild(
      el(
        "div",
        "card-meta",
        "QQ 邮箱需在「设置 → 账户 → POP3/IMAP/SMTP 服务」中开启 SMTP 服务，密码请填页面生成的授权码（不是登录密码）",
      ),
    );

    const mailRow = el("div", "toolbar");
    const mailInput = document.createElement("input");
    mailInput.className = "input";
    mailInput.type = "text";
    mailInput.placeholder = "收件邮箱，如 123456@qq.com";
    mailInput.style.flex = "1";
    mailInput.style.minWidth = "220px";
    mailRow.appendChild(mailInput);

    const testBtn = el("button", "btn", "发送测试邮件");
    testBtn.addEventListener("click", sendTest);
    mailRow.appendChild(testBtn);
    mailCard.appendChild(mailRow);

    const mailMeta = el("div", "card-meta", "");
    mailMeta.hidden = true;
    mailCard.appendChild(mailMeta);
    state.mailMeta = mailMeta;
    root.appendChild(mailCard);

    // ==================== 危险操作确认 ====================

    // iframe 沙箱拦截 confirm，危险操作改用两段式按钮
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

    // ==================== 渲染 ====================

    function renderLink() {
      const data = state.summary || {};
      const link = data.link || "";
      linkInput.value = link;
      if (link) {
        openLink.href = link;
        openLink.hidden = false;
      } else {
        openLink.removeAttribute("href");
        openLink.hidden = true;
      }

      const notes = [];
      if (data.registered === false) {
        notes.push("公开反馈页未挂载（可能未启用面板），当前链接无法访问，请重载插件");
      }
      if (data.hint) notes.push(data.hint);
      if (!link && !notes.length) notes.push("尚未配置对外地址，无法生成可访问的链接");
      if (data.settings && !data.settings.web_enabled) {
        notes.push("网页反馈当前已关闭，群友打开链接会看到「功能已关闭」");
      }
      linkHint.textContent = notes.join(" ");
    }

    function buildControl(field, value, passwordSet) {
      if (field.kind === "bool") {
        const input = document.createElement("input");
        input.type = "checkbox";
        input.checked = !!value;
        return { node: input, read: () => input.checked };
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
      input.className = "input";
      if (field.kind === "password") {
        input.type = "password";
        input.autocomplete = "new-password";
        input.value = "";
        input.placeholder = passwordSet ? "已配置，留空不修改" : "未配置，请填写授权码";
      } else {
        input.type = "text";
        input.value = value ?? "";
        if (field.placeholder) input.placeholder = field.placeholder;
      }
      return { node: input, read: () => input.value };
    }

    function renderSettings() {
      const data = state.summary || {};
      const settings = data.settings || {};
      const passwordSet = !!data.password_set;
      settingsPanel.innerHTML = "";
      state.readers = [];

      const grid = el("div", "settings-grid");
      for (const group of SETTING_GROUPS) {
        const groupTitle = el("div", "card-meta", group.title);
        groupTitle.style.gridColumn = "1 / -1";
        grid.appendChild(groupTitle);
        for (const field of group.fields) {
          const { node, read } = buildControl(field, settings[field.key], passwordSet);
          state.readers.push([field, read]);
          const wrap = el("div", "field");
          const label = el("label", "", field.label);
          wrap.appendChild(label);
          if (field.kind === "bool") {
            label.style.display = "flex";
            label.style.alignItems = "center";
            label.style.gap = "6px";
            label.insertBefore(node, label.firstChild);
            wrap.appendChild(el("div", "card-meta", field.hint || ""));
          } else {
            wrap.appendChild(node);
            if (field.hint) wrap.appendChild(el("div", "card-meta", field.hint));
          }
          grid.appendChild(wrap);
        }
      }
      settingsPanel.appendChild(grid);

      const actions = el("div", "card-actions");
      const saveBtn = el("button", "btn primary", "保存配置");
      saveBtn.addEventListener("click", async () => {
        const payload = {};
        for (const [field, read] of state.readers) {
          const value = read();
          // 授权码留空表示不修改，直接不提交
          if (field.kind === "password" && !String(value).trim()) continue;
          payload[field.key] = value;
        }
        saveBtn.disabled = true;
        setStatus("保存中…");
        try {
          const result = await bridge.apiPost("webfeedback/settings", payload);
          if (result && result.summary) state.summary = result.summary;
          else await loadSummary();
          renderLink();
          renderSettings();
          renderMailState();
          setStatus("配置已保存");
        } catch (e) {
          setStatus(`保存失败：${e.message}`, true);
        } finally {
          saveBtn.disabled = false;
        }
      });
      actions.appendChild(saveBtn);
      settingsPanel.appendChild(actions);
    }

    function renderMailState() {
      const data = state.summary || {};
      if (data.mail_ready) {
        mailMeta.hidden = true;
        mailMeta.textContent = "";
        return;
      }
      mailMeta.hidden = false;
      mailMeta.textContent = "当前邮件通知不可用（未启用或缺发件账号）";
    }

    // ==================== 数据与操作 ====================

    async function loadSummary() {
      setStatus("加载中…");
      try {
        const data = await bridge.apiGet("webfeedback/summary");
        state.summary = data;
        renderLink();
        renderSettings();
        renderMailState();
        setStatus("");
      } catch (e) {
        setStatus(`加载失败：${e.message}`, true);
      }
    }

    async function resetToken() {
      resetBtn.disabled = true;
      setStatus("正在重置令牌…");
      try {
        const data = await bridge.apiPost("webfeedback/reset-token", {});
        if (data && data.link && state.summary) state.summary.link = data.link;
        renderLink();
        setStatus(data?.message || "旧链接已失效，请重新分发新链接");
      } catch (e) {
        setStatus(`重置失败：${e.message}`, true);
      } finally {
        resetBtn.disabled = false;
      }
    }

    async function sendTest() {
      const to = mailInput.value.trim();
      if (!to) {
        setStatus("请先填写收件邮箱", true);
        return;
      }
      testBtn.disabled = true;
      setStatus("正在发送测试邮件…");
      try {
        const data = await bridge.apiPost("webfeedback/test-mail", { to });
        setStatus(data?.message || "测试邮件已发送");
      } catch (e) {
        setStatus(`发送失败：${e.message}`, true);
      } finally {
        testBtn.disabled = false;
      }
    }

    // ---------- 启动 ----------
    await loadSummary();

    return () => {
      clearTimeout(Number(resetBtn.dataset.timer || 0));
    };
  },
};
