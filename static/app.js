const $ = (sel) => document.querySelector(sel);

let currentPendingItemId = null;
let currentPlanId = null;

function showMsg(text, isError) {
  const el = $("#msg");
  el.textContent = text;
  el.className = "msg " + (isError ? "err" : "ok");
  el.hidden = false;
}

async function api(path, body) {
  const opt = body === undefined
    ? {}
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const resp = await fetch(path, opt);
  const data = await resp.json().catch(() => ({ ok: false, error: "响应解析失败" }));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || `请求失败（${resp.status}）`);
  }
  return data;
}

const BAG_STATE = { available: "在库", planned: "已入方案", picked: "已领待报", reported: "已入桶" };
const ITEM_STATE = { waiting: "待领", picked: "已领待报", reported: "已入桶" };

async function refresh() {
  const st = await api("/api/state");
  const barrel = st.barrel;

  $("#new-barrel-card").hidden = !!(barrel && barrel.status === "OPEN");
  $("#bags-card").hidden = !barrel || barrel.status !== "OPEN";
  $("#plan-card").hidden = !barrel || barrel.status !== "OPEN";
  $("#pick-card").hidden = !barrel || barrel.status !== "OPEN";
  $("#seal-card").hidden = !barrel;
  $("#log-card").hidden = !barrel || st.reported_log.length === 0;

  if (!barrel) {
    $("#barrel-info").innerHTML = "<p>尚未建桶。</p>";
    return;
  }

  const pct = barrel.current_percent === null ? "—" : barrel.current_percent + "%";
  $("#barrel-info").innerHTML = `
    <table class="kv">
      <tr><th>状态</th><td>${barrel.status === "OPEN" ? "调配中" : "已封桶"}</td></tr>
      <tr><th>桶内总重</th><td>${barrel.total_weight} 克（上限 ${barrel.weight_cap} 克）</td></tr>
      <tr><th>色料重</th><td>${barrel.colorant_weight} 克</td></tr>
      <tr><th>当前色料比</th><td>${pct}（目标 ${barrel.target_percent}%，${barrel.ratio_ok ? "已达标" : "未达标"}）</td></tr>
      ${barrel.seal_token ? `<tr><th>合格签</th><td class="seal">${barrel.seal_token}</td></tr>` : ""}
    </table>`;

  $("#bags-stats").textContent = `（${st.bag_count}/28 袋，合计 ${st.bag_weight_sum}/10000 克）`;
  $("#bags-table tbody").innerHTML = st.bags.map(b => `
    <tr>
      <td>${b.code}</td><td>${b.total_weight}</td><td>${b.colorant_weight}</td>
      <td>${BAG_STATE[b.state] || b.state}</td>
      <td>${b.state === "available" ? `<button data-del="${b.id}">删除</button>` : ""}</td>
    </tr>`).join("");
  document.querySelectorAll("[data-del]").forEach(btn => {
    btn.onclick = async () => {
      try { await api(`/api/bags/${btn.dataset.del}/delete`, {}); showMsg("已删除", false); }
      catch (e) { showMsg(e.message, true); }
      refresh();
    };
  });

  const plan = st.plan;
  currentPlanId = plan ? plan.id : null;
  if (plan) {
    const done = plan.items.filter(i => i.state === "reported").length;
    $("#plan-info").innerHTML = `
      <p>方案 #${plan.id}：增重 ${plan.added_weight} 克，共 ${plan.items.length} 袋，已入桶 ${done} 袋。</p>
      ${plan.stale_reason ? `<p class="warn">${plan.stale_reason}</p>` : ""}
      <ol>${plan.items.map(i => `
        <li>袋 ${i.code}（标称 ${i.total_weight} 克 / 色料 ${i.colorant_weight} 克）— ${ITEM_STATE[i.state]}
          ${i.state === "reported" ? `（实称 ${i.actual_total} 克 / ${i.actual_colorant} 克）` : ""}</li>`).join("")}
      </ol>`;
  } else {
    $("#plan-info").innerHTML = "<p class='muted'>尚无方案，请点击“计算方案”。</p>";
  }

  currentPendingItemId = st.pending ? st.pending.item_id : null;
  $("#pending-info").innerHTML = st.pending
    ? `<p class="warn">袋 ${st.pending.code} 已领出，待实称上报；上报前暂停领料。</p>`
    : "";
  $("#report-form").hidden = !st.pending;

  $("#seal-info").innerHTML = barrel.seal_token
    ? `<p class="seal">已封桶，合格签：${barrel.seal_token}（${barrel.sealed_at}）</p>` : "";

  $("#log-table tbody").innerHTML = st.reported_log.map(r => `
    <tr><td>${r.code}</td><td>${r.actual_total}</td><td>${r.actual_colorant}</td><td>${r.reported_at}</td></tr>`).join("");
}

$("#barrel-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/barrel", {
      total_weight: +f.total_weight.value,
      colorant_weight: +f.colorant_weight.value,
      weight_cap: +f.weight_cap.value,
      target_percent: +f.target_percent.value,
    });
    showMsg("建桶成功", false); f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#bag-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/bags", {
      code: f.code.value,
      total_weight: +f.total_weight.value,
      colorant_weight: +f.colorant_weight.value,
    });
    showMsg("已录入", false); f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#plan-btn").onclick = async () => {
  try {
    const r = await api("/api/plan", {});
    showMsg(`方案 #${r.plan_id}：增重 ${r.added_weight} 克，袋号 ${r.bag_codes.join("、") || "（无需加袋）"}`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#pick-btn").onclick = async () => {
  try {
    // 带上当前页面看到的方案号：换了方案后旧页面只会被提示刷新，不会扣新方案的袋。
    const r = await api("/api/pick", { plan_id: currentPlanId });
    showMsg(`领到袋 ${r.code}（标称 ${r.nominal_total} 克 / 色料 ${r.nominal_colorant} 克），请实称上报`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#report-form").onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    const r = await api("/api/report", {
      item_id: currentPendingItemId,
      actual_total: +f.actual_total.value,
      actual_colorant: +f.actual_colorant.value,
    });
    showMsg(r.duplicate ? "重报已忽略，只记账一次" : "已入桶记账", false);
    f.reset();
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

$("#seal-btn").onclick = async () => {
  try {
    const r = await api("/api/seal", {});
    showMsg(`封桶完成，合格签：${r.seal_token}`, false);
  } catch (err) { showMsg(err.message, true); }
  refresh();
};

refresh();
