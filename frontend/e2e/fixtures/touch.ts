import { expect, type Locator } from '@playwright/test'

/**
 * 触控热区最小尺寸断言(v1.6.30):收敛 touch-targets.spec / market-index.spec 里
 * boundingBox() + toBeGreaterThanOrEqual 的重复样板。
 *
 * opts 里只对「显式提供了的」维度做断言 —— 只传 h 就只断高,只传 w 就只断宽,
 * 两者都传才高+宽都断。刻意不补缺省维度:各调用点原本断哪几维就保持哪几维,
 * 避免给「宽度本就不达标、但原测试没查」的控件凭空加一条会挂的断言。
 *
 * 用法:移动视口下定位到目标控件、确保其已渲染后调用;label 用于失败时定位是哪个控件。
 *
 * v1.7.10:加半像素容差 —— boundingBox() 返回亚像素浮点,正好达标的 34px 元素经浏览器
 * 亚像素布局舍入会报 33.99996…,裸 `>=` 误判(flaky)。真正不达标的控件都差整数像素
 * (如 30 vs 34),0.5px 容差绝不放过真问题,只吸收亚像素舍入噪声。
 */
const SUBPIXEL_TOLERANCE_PX = 0.5

export async function expectMinTouchTarget(
  locator: Locator,
  opts: { w?: number; h?: number; label?: string },
) {
  const { w, h, label = '触控控件' } = opts
  const box = await locator.boundingBox()
  expect(box, `${label} 应有 boundingBox(元素未渲染或不可见)`).not.toBeNull()
  if (w !== undefined) {
    expect(box!.width, `${label} 宽(实际 ${box!.width}×${box!.height})`).toBeGreaterThanOrEqual(w - SUBPIXEL_TOLERANCE_PX)
  }
  if (h !== undefined) {
    expect(box!.height, `${label} 高(实际 ${box!.width}×${box!.height})`).toBeGreaterThanOrEqual(h - SUBPIXEL_TOLERANCE_PX)
  }
}
