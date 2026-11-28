/** 中文输入法用回车、方向键和 Esc 选词；部分浏览器在确认候选的最后一次按键只报 229。 */
export function isCompositionKey(event: KeyboardEvent): boolean {
  return event.isComposing || event.keyCode === 229
}
