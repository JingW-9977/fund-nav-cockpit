// 登录页:从 ?error=... 读后端 redirect 带的失败原因并显示;?reason=... 按白名单显示
// 操作语境提示(绿,如改密后回跳);429 限速文案含「请等待 N 秒」时做动态倒计时并
// 暂禁提交按钮,数到 0 自动恢复(v1.6.42)。拆出 inline 以满足 CSP `script-src 'self'`。
(function () {
  const params = new URLSearchParams(window.location.search);
  const err = params.get('error');
  const reason = params.get('reason');

  // reason 白名单 → 固定文案,不回显参数原文(杜绝注入面,未知值静默忽略)
  const REASONS = { password_changed: '密码已修改,请用新密码重新登录。' };
  if (reason && Object.prototype.hasOwnProperty.call(REASONS, reason)) {
    const note = document.getElementById('notice');
    if (note) {
      note.textContent = REASONS[reason];
      note.style.display = 'block';
    }
  }

  if (err) {
    const box = document.getElementById('error');
    if (box) {
      // textContent 而非 innerHTML,避免 ?error=<script>...</script> 注入
      box.textContent = err;
      box.style.display = 'block';
      // 「请等待 N 秒」(后端 429 限速文案)→ 逐秒倒计时;期间禁提交防无效重试
      const m = err.match(/等待\s*(\d+)\s*秒/);
      if (m) {
        let left = parseInt(m[1], 10);
        const btn = document.querySelector('.submit-btn');
        if (btn) btn.disabled = true;
        const timer = setInterval(() => {
          left -= 1;
          if (left > 0) {
            box.textContent = err.replace(/等待\s*\d+\s*秒/, '等待 ' + left + ' 秒');
          } else {
            clearInterval(timer);
            box.textContent = '现在可以重试了';
            if (btn) btn.disabled = false;
          }
        }, 1000);
      }
    }
  }

  // 清掉 URL 上的 error/reason 参数,刷新/分享时不带
  if ((err || reason) && window.history?.replaceState) {
    window.history.replaceState(null, '', window.location.pathname);
  }
})();
