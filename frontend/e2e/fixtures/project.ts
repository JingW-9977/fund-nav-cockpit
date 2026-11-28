import { test } from '@playwright/test'
import type { TestInfo } from '@playwright/test'

// 统一 e2e 端/平台 skip 写法(v1.6.29):替代各 spec 内联 test.skip 样板
//   (test.skip(testInfo.project.name !== 'desktop-chrome', …) / !== 'mobile-chrome' /
//    test.skip(process.platform !== 'linux', …)),收敛成三个语义化 helper,reason 仍可传。
//
// Playwright 的 test 是单例(import 自 @playwright/test),helper 内调 test.skip 会作用于
// 当前正在运行的 test —— 这是官方支持的「在 helper 里条件 skip」模式,等价于内联调用。
//
// 端守门(project.name)需要 testInfo 形参;linuxOnly 判的是 process.platform(进程级,
// 与 testInfo 无关),故不收 testInfo,签名以可读为准。

/** 仅 desktop-chrome project 跑;其余 project skip。 */
export function desktopOnly(testInfo: TestInfo, reason = 'desktop-only') {
  test.skip(testInfo.project.name !== 'desktop-chrome', reason)
}

/** 仅 mobile-chrome project 跑;其余 project skip。 */
export function mobileOnly(testInfo: TestInfo, reason = 'mobile-only') {
  test.skip(testInfo.project.name !== 'mobile-chrome', reason)
}

/** 仅 linux/WSL 平台跑(像素快照基线仅此维护);其余平台 skip。 */
export function linuxOnly(reason = '像素快照基线仅 linux/WSL 维护') {
  test.skip(process.platform !== 'linux', reason)
}
