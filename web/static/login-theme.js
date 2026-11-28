// 登录页主题引导(v1.6.42):与 SPA(frontend/src/theme.ts)同一套约定 ——
// localStorage 'fc-theme' ∈ system/light/dark,无存值默认 dark;system 跟随系统明暗。
// 放 <head> 同步执行,首帧前写定 <html data-theme> 防主题闪烁。
// CSP `script-src 'self'` 禁 inline,故独立文件;ES5 写法保住老 webview。
(function () {
  var pref = null;
  try {
    pref = localStorage.getItem('fc-theme');
  } catch (e) { /* 隐私模式等读不到 localStorage:回落默认 dark */ }
  var theme = 'dark';
  if (pref === 'light') {
    theme = 'light';
  } else if (pref === 'system' && window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {
    theme = 'light';
  }
  document.documentElement.setAttribute('data-theme', theme);
  // 同步移动端状态栏色(meta theme-color 默认深色值)
  var meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', theme === 'light' ? '#eef2f7' : '#0b1120');
})();
