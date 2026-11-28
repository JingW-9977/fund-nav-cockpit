import type { Locator } from '@playwright/test'

/**
 * 计算元素前景色在「元素自身背景叠到主题 --bg」上的对比度。
 * 这是明确的主题底模型，不渲染祖先玻璃层或背景渐变；调用方只应用在该模型为保守下界的场景。
 * 半透明前景会让 Canvas 的非预乘 RGB 高估对比度，因此直接拒绝。
 */
export async function contrastAgainstThemeBase(locator: Locator): Promise<number> {
  return locator.evaluate((element) => {
    const canvas = document.createElement('canvas')
    canvas.width = 1
    canvas.height = 1
    const context = canvas.getContext('2d')
    if (!context) throw new Error('2D canvas unavailable')
    const pixel = (foreground: string, background?: string): { rgb: number[]; alpha: number } => {
      context.clearRect(0, 0, 1, 1)
      if (background) {
        context.fillStyle = background
        context.fillRect(0, 0, 1, 1)
      }
      context.fillStyle = foreground
      context.fillRect(0, 0, 1, 1)
      const data = context.getImageData(0, 0, 1, 1).data
      return { rgb: Array.from(data.slice(0, 3)), alpha: data[3] / 255 }
    }
    const rootStyle = getComputedStyle(document.documentElement)
    const style = getComputedStyle(element)
    const foreground = pixel(style.color)
    if (foreground.alpha !== 1) throw new Error('contrast helper requires an opaque foreground')
    const background = pixel(style.backgroundColor, rootStyle.getPropertyValue('--bg').trim())
    const luminance = (rgb: number[]): number => {
      const [r, g, b] = rgb.map((channel) => {
        const value = channel / 255
        return value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4
      })
      return 0.2126 * r + 0.7152 * g + 0.0722 * b
    }
    const [foregroundLuminance, backgroundLuminance] = [luminance(foreground.rgb), luminance(background.rgb)]
    return (Math.max(foregroundLuminance, backgroundLuminance) + 0.05)
      / (Math.min(foregroundLuminance, backgroundLuminance) + 0.05)
  })
}
