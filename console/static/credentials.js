const picker = document.getElementById("sdk-credential-file");
const status = document.getElementById("sdk-credential-status");
const clear = document.getElementById("sdk-credential-clear");

async function configure(body) {
  const options = body ? { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body) } : {};
  const response = await fetch("/api/settings/sdk", options);
  if (!response.ok) throw new Error(response.status === 409 ? "请先结束当前 SDK 会话" : "无法读取或保存 SDK 配置");
  const {configured} = await response.json();
  status.textContent = configured ? "已配置" : "未配置";
  clear.disabled = !configured;
}
picker.addEventListener("change", async () => {
  try {
    const file = picker.files[0];
    if (!file) return;
    if (file.size > 65536) throw new Error();
    const text = (await file.text()).trim();
    const input = JSON.parse(text.slice(text.indexOf("{"), text.lastIndexOf("}") + 1));
    const sdk = input.sdk ?? input;
    const body = {};
    for (const field of ["pair_id", "local_ip", "private_key", "public_key", "device_public_key"]) body[field] = sdk[field];
    await configure(body);
  } catch (error) {
    status.textContent = error.message === "请先结束当前 SDK 会话" ? error.message : "导入失败，请检查凭据文件";
  } finally { picker.value = ""; }
});
clear.addEventListener("click", async () => {
  if (confirm(document.documentElement.lang === "en" ? "Remove the saved SDK credentials?" : "清除已保存的 SDK 凭据？")) {
    try { await configure({clear: true}); }
    catch (error) { status.textContent = error.message; }
  }
});
configure().catch(() => { status.textContent = "无法读取配置状态"; });

const cloudPicker = document.getElementById("default-cloud-file");
cloudPicker.addEventListener("change", async () => {
  const result = document.getElementById("default-cloud-result");
  try {
    const file = cloudPicker.files[0];
    if (!file) return;
    if (file.size > 65536) throw new Error();
    const {cloud_defaults} = JSON.parse(await file.text());
    if (!cloud_defaults || Array.isArray(cloud_defaults) || typeof cloud_defaults !== "object") throw new Error();
    const r = await fetch("/api/home/studio/cloud-defaults", {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(cloud_defaults)
    });
    if (!r.ok) throw new Error();
    result.textContent = (await r.json()).configured ? "已配置" : "未配置";
  } catch { result.textContent = "导入失败，请检查凭据文件"; }
  finally { cloudPicker.value = ""; }
});
