// 「新版本可用」判定(v1.6.42):App 挂载后记住首个有效 /healthz 版本作为本页锚点,
// 之后周期 + 标签页回焦再探;两者都有效且不同 → 服务端已部署新版,顶栏下提示刷新。
// 'unknown'/空串视为无效(prod 无 .git 且 FC_VERSION 未配时后端报 unknown,不据此提示,
// 否则 FC_VERSION 漏配会变成永远横亘的假横幅)。
export function shouldPromptUpdate(initial: string, latest: string): boolean {
  if (!initial || !latest) return false
  if (initial === 'unknown' || latest === 'unknown') return false
  return initial !== latest
}
