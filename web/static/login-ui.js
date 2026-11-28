// 登录页密码可见性切换(v1.6.42):眼睛按钮在 password/text 间切换输入框类型,
// 改密后首次输新密码时尤其需要边输边看。CSP `script-src 'self'` 禁 inline,独立文件。
// v1.9.5:emoji(👁/🙈)→ 按钮内两个内联 SVG 用 hidden 切换 —— 无 emoji 字体的环境渲染成方框。
(function () {
  var input = document.getElementById('password');
  var btn = document.getElementById('pwd-toggle');
  var eye = document.getElementById('pwd-eye');
  var eyeOff = document.getElementById('pwd-eye-off');
  if (!input || !btn || !eye || !eyeOff) return;
  btn.addEventListener('click', function () {
    var show = input.type === 'password';
    input.type = show ? 'text' : 'password';
    // ★ svg 是 SVGElement,没有 HTMLElement 的 .hidden IDL 属性 —— 赋值只会挂 JS expando、
    //   不落 html 属性(playwright 实测图标不切换);用 set/removeAttribute 直操属性,
    //   配合 login.html 的 .pwd-toggle svg[hidden]{display:none}(SVG 不吃 UA 的 [hidden] 规则)。
    if (show) { eye.setAttribute('hidden', ''); eyeOff.removeAttribute('hidden'); }
    else { eyeOff.setAttribute('hidden', ''); eye.removeAttribute('hidden'); }
    btn.setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
    btn.setAttribute('aria-pressed', show ? 'true' : 'false');
    input.focus();
  });
})();
