// 基础设置模块：全局发送间隔 + 反馈待办行为参数
const bridge = window.AstrBotPluginPage;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function fieldWrap(label, control, hint) {
  const wrap = el("div", "field");
  wrap.appendChild(el("label", "", label));
  wrap.appendChild(control);
  if (hint) wrap.appendChild(el("div", "card-meta", hint));
  return wrap;
}

function makeCard(title, description) {
  const card = el("div", "card");
  const head = el("div", "card-head");
  head.appendChild(el("div", "card-title", title));
  card.appendChild(head);
  if (description) card.appendChild(el("div", "card-meta", description));
  return card;
}

export const settingsModule = {
  id: "settings",
  title: "基础设置",
  description: "全局发送间隔与反馈待办行为参数",

  async mount(root, shell) {
    const { setStatus } = shell;
    const state = { busy: false };

    const cards = el("div", "settings-box open");
    cards.style.display = "grid";
    cards.style.gap = "12px";
    root.appendChild(cards);

    // ---------- 全局 ----------
    const generalCard = makeCard("全局", "影响群发、批量踢人、签到通知等所有消息的发送节奏");
    const generalGrid = el("div", "settings-grid");

    const intervalInput = document.createElement("input");
    intervalInput.type = "number";
    intervalInput.className = "input";
    intervalInput.step = "0.1";
    intervalInput.min = "0.1";
    intervalInput.max = "60";
    generalGrid.appendChild(
      fieldWrap(
        "消息发送间隔（秒）",
        intervalInput,
        "两次发送之间的等待秒数，0.1~60；值越大批量操作越慢，但更不容易被风控",
      ),
    );
    generalCard.appendChild(generalGrid);

    const generalActions = el("div", "card-actions");
    const generalSave = el("button", "btn primary", "保存");
    generalActions.appendChild(generalSave);
    generalCard.appendChild(generalActions);
    cards.appendChild(generalCard);

    // ---------- 反馈待办 ----------
    const todoCard = makeCard("反馈待办", "群友反馈登记为待办后的抓取与回复行为");
    const todoGrid = el("div", "settings-grid");

    const ownerInput = document.createElement("input");
    ownerInput.type = "text";
    ownerInput.className = "input";
    ownerInput.placeholder = "例如 10001,10002";
    todoGrid.appendChild(
      fieldWrap(
        "允许添加待办的 QQ",
        ownerInput,
        "逗号分隔，最多 20 个；仅这些 QQ 引用消息回复「加待办」才会登记，留空则不启用",
      ),
    );

    const sizeInput = document.createElement("input");
    sizeInput.type = "number";
    sizeInput.className = "input";
    sizeInput.min = "1";
    sizeInput.max = "50";
    sizeInput.step = "1";
    todoGrid.appendChild(
      fieldWrap(
        "上下文抓取条数",
        sizeInput,
        "登记时抓取被引用消息前后各 N 条聊天记录，1~50；依赖历史消息接口",
      ),
    );

    const useLlmInput = document.createElement("input");
    useLlmInput.type = "checkbox";
    todoGrid.appendChild(
      fieldWrap(
        "启用 AI 摘要",
        useLlmInput,
        "登记时用聊天模型总结聊天记录与截图；需多模态模型才能识别图片",
      ),
    );

    const replyInput = document.createElement("input");
    replyInput.type = "checkbox";
    todoGrid.appendChild(
      fieldWrap(
        "启用操作反馈",
        replyInput,
        "登记/完成待办时回复确认消息；关闭后成功时静默处理，出错仍会提示",
      ),
    );

    const autoDeleteInput = document.createElement("input");
    autoDeleteInput.type = "checkbox";
    todoGrid.appendChild(
      fieldWrap(
        "完成后自动删除",
        autoDeleteInput,
        "开启后待办完成并回复报告人即自动从列表移除，不再保留已完成记录",
      ),
    );
    todoCard.appendChild(todoGrid);

    const todoActions = el("div", "card-actions");
    const todoSave = el("button", "btn primary", "保存");
    todoActions.appendChild(todoSave);
    todoCard.appendChild(todoActions);
    cards.appendChild(todoCard);

    // ---------- 数据 ----------
    function render(data) {
      const general = data?.general || {};
      const todo = data?.feedback_todo || {};
      intervalInput.value = general.send_interval ?? 1;
      ownerInput.value = (todo.todo_owner_qqs || []).join(",");
      sizeInput.value = todo.todo_context_size ?? 10;
      useLlmInput.checked = todo.todo_use_llm !== false;
      replyInput.checked = todo.todo_reply_feedback !== false;
      autoDeleteInput.checked = !!todo.todo_auto_delete_done;
    }

    async function load(silent = false) {
      if (!silent) setStatus("加载中…");
      try {
        const data = await bridge.apiGet("settings/summary");
        render(data);
        if (!silent) setStatus("");
        return true;
      } catch (e) {
        setStatus(`加载失败：${e.message}`, true);
        return false;
      }
    }

    function splitQqs(text) {
      return String(text || "")
        .split(/[,，\s]+/)
        .map((item) => item.trim())
        .filter(Boolean);
    }

    generalSave.addEventListener("click", async () => {
      if (state.busy) return;
      state.busy = true;
      generalSave.disabled = true;
      try {
        await bridge.apiPost("settings/general", {
          send_interval: intervalInput.value,
        });
        const ok = await load(true);
        if (ok) setStatus("设置已保存");
      } catch (e) {
        setStatus(`保存失败：${e.message}`, true);
      } finally {
        state.busy = false;
        generalSave.disabled = false;
      }
    });

    todoSave.addEventListener("click", async () => {
      if (state.busy) return;
      state.busy = true;
      todoSave.disabled = true;
      try {
        await bridge.apiPost("settings/feedback-todo", {
          todo_owner_qqs: splitQqs(ownerInput.value),
          todo_context_size: Number(sizeInput.value) || 0,
          todo_use_llm: useLlmInput.checked,
          todo_reply_feedback: replyInput.checked,
          todo_auto_delete_done: autoDeleteInput.checked,
        });
        const ok = await load(true);
        if (ok) setStatus("设置已保存");
      } catch (e) {
        setStatus(`保存失败：${e.message}`, true);
      } finally {
        state.busy = false;
        todoSave.disabled = false;
      }
    });

    await load();

    return () => {
      setStatus("");
    };
  },
};
