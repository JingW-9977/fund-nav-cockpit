// 登录页：已登录则自动跳转。拆出 inline 以满足 CSP `script-src 'self'`
fetch('/api/auth/status', { cache: 'no-store' })
  .then(r => r.json())
  .then(data => {
    if (data.logged_in && location.pathname !== '/') {
      window.location.replace('/');
    }
  })
  .catch(() => {});
