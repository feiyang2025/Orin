"use strict";
// Standalone Car TV settings card injected into carrot_web (:7000) -> 显示与界面 -> 直播与串流.
// Communicates directly with the standalone es200-display.service on port 7001.
(() => {
  const CARTV_PORT = 7001;
  const apiBase = () => `${location.protocol}//${location.hostname}:${CARTV_PORT}`;

  window.renderCarTvSettingsCard = function renderCarTvSettingsCard() {
    const card = document.createElement("div");
    card.className = "veh-picker-card";
    card.style.marginTop = "12px";

    const head = document.createElement("div");
    head.className = "veh-picker-head";
    const title = document.createElement("div");
    title.className = "veh-picker-title";
    title.textContent = "Car TV 车机投屏设置（ES200 独立频道）";

    const status = document.createElement("span");
    status.className = "veh-picker-status manual";
    status.textContent = "检测中...";
    head.append(title, status);
    card.append(head);

    const controls = document.createElement("div");
    controls.className = "veh-picker-controls";
    controls.style.flexWrap = "wrap";

    const layoutSel = document.createElement("select");
    layoutSel.className = "veh-model-sel";
    for (const [val, lbl] of [
      ["op_left", "布局: 左 OP 右高德地图 (ES200 8:3 推荐)"],
      ["fullscreen", "布局: OP 全屏 (ES200 8:3)"],
      ["op_right", "布局: 左高德地图右 OP"],
    ]) {
      const o = document.createElement("option");
      o.value = val;
      o.textContent = lbl;
      layoutSel.append(o);
    }

    const ratioSel = document.createElement("select");
    for (const [val, lbl] of [
      [50, "OP 占比 50%"],
      [60, "OP 占比 60% (推荐)"],
      [70, "OP 占比 70%"],
    ]) {
      const o = document.createElement("option");
      o.value = String(val);
      o.textContent = lbl;
      ratioSel.append(o);
    }

    const protoSel = document.createElement("select");
    for (const [val, lbl] of [
      ["ts", "协议: 连续 MPEG-TS (低延迟推荐)"],
      ["hls", "协议: H.264 HLS"],
    ]) {
      const o = document.createElement("option");
      o.value = val;
      o.textContent = lbl;
      protoSel.append(o);
    }

    const brSel = document.createElement("select");
    for (const [val, lbl] of [
      [2000, "2.0 Mbps (省流)"],
      [3000, "3.0 Mbps (ES200 推荐)"],
      [4500, "4.5 Mbps (高清晰)"],
      [6000, "6.0 Mbps (极清)"],
    ]) {
      const o = document.createElement("option");
      o.value = String(val);
      o.textContent = lbl;
      brSel.append(o);
    }

    const applyBtn = document.createElement("button");
    applyBtn.type = "button";
    applyBtn.className = "veh-btn";
    applyBtn.textContent = "应用 Car TV 设置";

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "veh-btn";
    copyBtn.textContent = "复制 op.m3u 地址";

    const msg = document.createElement("div");
    msg.className = "veh-picker-msg";
    const m3uUrl = `${apiBase()}/op.m3u`;
    msg.textContent = `Car TV 订阅源：${m3uUrl}`;

    async function loadState() {
      try {
        const r = await fetch(`${apiBase()}/api/display/status`, { cache: "no-store" });
        const d = await r.json();
        if (!d || !d.ok) throw new Error("invalid response");
        const cfg = d.settings || {};
        layoutSel.value = cfg.layout || "fullscreen";
        ratioSel.value = String(cfg.opRatio || 60);
        protoSel.value = cfg.channelFormat || "hls";
        brSel.value = String(cfg.bitrateKbps || 5000);
        const p = d.pipeline || {};
        const enc = p.probe && p.probe.encoder ? `${p.probe.encoder}(${p.probe.hardware ? "硬件" : "软件"})` : "待检测";
        status.textContent = p.running ? `推流中 · ${p.activeOutput}` : "编码器待机";
        msg.textContent = `Car TV 订阅源：${(d.urls && d.urls.m3u) || m3uUrl} | H.264=${enc}`;
      } catch {
        status.textContent = "服务未启动";
        msg.textContent = `未连接到 es200-display.service (${apiBase()})，不影响当前 7000 网页使用。`;
      }
    }

    applyBtn.addEventListener("click", async () => {
      msg.textContent = "正在保存 Car TV 设置...";
      try {
        const r = await fetch(`${apiBase()}/api/display/settings`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            layout: layoutSel.value,
            opRatio: Number(ratioSel.value || 60),
            channelFormat: protoSel.value,
            bitrateKbps: Number(brSel.value || 5000),
          }),
        });
        const d = await r.json();
        if (d && d.ok) {
          msg.textContent = `已应用：${layoutSel.options[layoutSel.selectedIndex].text} · ${Number(brSel.value) / 1000} Mbps（订阅地址不变）`;
          loadState();
        } else {
          msg.textContent = "保存失败";
        }
      } catch (e) {
        msg.textContent = `无法连接 Car TV 服务: ${e.message || e}`;
      }
    });

    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(m3uUrl);
        msg.textContent = `已复制：${m3uUrl}（直接粘贴到 Car TV 添加源）`;
      } catch {
        msg.textContent = `请手动复制：${m3uUrl}`;
      }
    });

    controls.append(layoutSel, ratioSel, protoSel, brSel, applyBtn, copyBtn);
    card.append(controls, msg);
    loadState();
    return card;
  };
})();
