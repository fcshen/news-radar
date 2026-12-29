/* 离线兜底：页面与图标缓存，数据始终走网络并保留最后一次可用结果。
   路径全部用相对写法，这样本地 http://127.0.0.1:8000/ 和
   GitHub Pages 的 /<仓库名>/ 子路径下都能用。
   注意：局域网 http://192.168.x.x 属于非安全上下文，浏览器不会注册 SW；
   此时页面照常工作，只是没有离线能力。部署到 https 后自动生效。 */
/* v22：新增搜索、★关注筛选、已读基线、交易时段与 RSS 入口。
   v21：页面导航改为网络优先（3s 超时回落缓存）。
   v20 及以前对 "./" 用缓存优先，手机主屏图标打开时可能长期跑旧版 index.html，
   于是前端的数据线路/缓存绕行修复在手机上根本不生效。 */
const SHELL = "radar-shell-v22";
const ASSETS = ["./", "./setup.html", "./manifest.webmanifest",
                "./assets/icon-144.png", "./assets/icon-192.png",
                "./assets/icon-512.png", "./assets/icon-maskable-512.png",
                "./assets/apple-touch-icon.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(SHELL).then((c) => c.addAll(ASSETS)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== SHELL).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);

  // 数据：网络优先，失败回落到缓存
  if (url.pathname.indexOf("/data/") >= 0) {
    e.respondWith(
      fetch(e.request)
        .then((res) => {
          const copy = res.clone();
          // 缓存键固定成一份：请求 URL 每 30 秒带一个新的 ?t=<秒>，
          // 若按原 URL 存，一天会往 Cache 里塞上万条同一份数据。
          caches.open(SHELL).then((c) => c.put("./data/_last", copy));
          return res;
        })
        .catch(() => caches.open(SHELL).then((c) => c.match("./data/_last")))
    );
    return;
  }

  // 页面导航：网络优先，3 秒拿不到才回落缓存。
  // 保证从桌面图标点开时拿到最新的看板代码，不再被旧 HTML 锁住。
  if (e.request.mode === "navigate") {
    e.respondWith(
      Promise.race([
        fetch(e.request).then((res) => {
          if (res.ok) {
            const copy = res.clone();
            caches.open(SHELL).then((c) => c.put("./", copy));
          }
          return res;
        }).catch(() => caches.match("./")),
        new Promise((_, rej) => setTimeout(() => rej(new Error("nav timeout")), 3000))
      ]).catch(() => caches.match("./"))
    );
    return;
  }

  // 其余：缓存优先，后台更新
  if (e.request.method === "GET") {
    e.respondWith(
      caches.match(e.request).then((hit) => {
        const net = fetch(e.request).then((res) => {
          const copy = res.clone();
          caches.open(SHELL).then((c) => c.put(e.request, copy));
          return res;
        }).catch(() => hit);
        return hit || net;
      })
    );
  }
});
