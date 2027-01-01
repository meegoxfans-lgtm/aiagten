/**
 * 手绘素描线稿图标库（24×24 viewBox 标准线稿路径）+ 「一笔一画」描边动画器。
 *
 * - rough.js 通过 CDN 挂到 window.rough（见 index.html），拿不到 rc 时优雅降级。
 * - 图标名与 viz_prompt.py 指令中的词库、vizScript.ts 的 SKETCH_ICON_NAMES 一一对应。
 * - 描边动画用 stroke-dasharray/dashoffset 让笔画沿路径「生长」，逐条延迟 45ms。
 */
import { SKETCH_ICON_NAMES } from '../lib/vizScript'

const SVG_NS = 'http://www.w3.org/2000/svg'

// 所有图标均基于 24x24 viewBox 设计的极简单线路径，经 rough.js 渲染后呈现自然素描笔触
export const SKETCH_ICON_PATHS: Record<(typeof SKETCH_ICON_NAMES)[number], string> = {
  user: 'M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM4 20c0-3.5 3.6-6 8-6s8 2.5 8 6',
  bot: 'M5 9h14v10H5z M12 4v5 M9 13h.01 M15 13h.01 M9 16h6 M3 13h2 M19 13h2',
  brain: 'M9 4a4 4 0 0 0-4 4c0 1.2.5 2.2 1.3 3A4 4 0 0 0 9 19h2V4H9Zm6 0a4 4 0 0 1 4 4c0 1.2-.5 2.2-1.3 3A4 4 0 0 1 15 19h-2V4h2Z',
  bulb: 'M9 18h6 M10 21h4 M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.3 1 2.1h5c0-.8.4-1.6 1-2.1A6 6 0 0 0 12 3Z',
  laptop: 'M4 5h16v11H4z M2 18h20',
  phone: 'M7 3h10v18H7z M11 18h2',
  mic: 'M12 3a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3ZM6 11a6 6 0 0 0 12 0 M12 17v4 M9 21h6',
  camera: 'M3 8h4l2-2h6l2 2h4v11H3z M12 16a3 3 0 1 0 0-6 3 3 0 0 0 0 6Z',
  glasses: 'M3 12a3.5 3.5 0 1 0 7 0 3.5 3.5 0 1 0-7 0ZM14 12a3.5 3.5 0 1 0 7 0 3.5 3.5 0 1 0-7 0ZM10 12h4',
  server: 'M4 4h16v6H4z M4 14h16v6H4z M7 7h.01 M7 17h.01 M11 7h6 M11 17h6',
  db: 'M12 4c4.4 0 8 1.3 8 3s-3.6 3-8 3-8-1.3-8-3 3.6-3 8-3ZM4 7v5c0 1.7 3.6 3 8 3s8-1.3 8-3V7 M4 12v5c0 1.7 3.6 3 8 3s8-1.3 8-3v-5',
  cloud: 'M6.5 18h11a4.5 4.5 0 0 0 .8-8.9A6 6 0 0 0 6.8 8 4 4 0 0 0 6.5 18Z',
  queue: 'M3 6h18v4H3z M3 14h18v4H3z M7 8h4 M7 16h6',
  doc: 'M6 3h9l4 4v14H6z M14 3v5h5 M9 12h6 M9 16h6',
  shield: 'M12 3l7 3v6c0 4.5-3 7.8-7 9-4-1.2-7-4.5-7-9V6l7-3Z',
  lock: 'M6 11h12v10H6z M8 11V7a4 4 0 0 1 8 0v4 M12 15v2',
  key: 'M8 15a4 4 0 1 0 0-8 4 4 0 0 0 0 8ZM12 11h9 M18 11v3 M21 11v2',
  gear: 'M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6ZM12 2v3 M12 19v3 M4.9 4.9l2.1 2.1 M17 17l2.1 2.1 M2 12h3 M19 12h3 M4.9 19.1L7 17 M17 7l2.1-2.1',
  search: 'M11 18a7 7 0 1 0 0-14 7 7 0 0 0 0 14ZM16.5 16.5L21 21',
  rocket: 'M12 3c4 2 6 6 6 10l-4 4H10l-4-4c0-4 2-8 6-10ZM9 17l-2 4 M15 17l2 4 M12 11a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3Z',
  warning: 'M12 3L2 20h20L12 3ZM12 9v5 M12 17h.01',
  check: 'M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18ZM8 12l3 3 5-6',
}

/**
 * 在指定坐标用 rough.js 渲染手绘素描图标，并附带「一笔一画」描边生长动画。
 *
 * @param rc    rough.js 的 RoughSVG 实例（CDN 提供，缺失时传 null 会优雅降级）
 * @param iconName 图标名（须在 SKETCH_ICON_PATHS 内）
 * @param x/y    图标左上角画布坐标
 * @param size   边长（px），按 24×24 viewBox 等比缩放
 * @param strokeColor 笔触颜色
 * @param animate 是否播放描边生长动画
 * @returns 包装 <g>（含图标），词库外名称或 rc 缺失时返回 null
 */
export function drawSketchIcon(
  rc: any,
  iconName: string,
  x: number,
  y: number,
  size: number,
  strokeColor: string,
  animate = true,
): SVGGElement | null {
  const pathData = (SKETCH_ICON_PATHS as Record<string, string>)[iconName]
  if (!pathData) return null

  const wrapper = document.createElementNS(SVG_NS, 'g')
  const scale = size / 24
  wrapper.setAttribute('transform', `translate(${x}, ${y}) scale(${scale})`)

  let roughNode: SVGElement | SVGGElement | null = null
  if (rc) {
    try {
      roughNode = rc.path(pathData, {
        stroke: strokeColor,
        strokeWidth: 1.8 / scale,
        roughness: 1.35, // 保持恰到好处的手绘抖动感
        bowing: 1.2,
        seed: hashSeed(iconName),
      })
    } catch {
      roughNode = null // 坏路径不拖垮整块白板
    }
  }
  if (!roughNode) {
    // rough.js 不可用时的降级：原生 path 画同样线稿（少了手绘质感，形状仍在）
    roughNode = document.createElementNS(SVG_NS, 'path')
    roughNode.setAttribute('d', pathData)
    roughNode.setAttribute('fill', 'none')
    roughNode.setAttribute('stroke', strokeColor)
    roughNode.setAttribute('stroke-width', String(1.8 / scale))
    roughNode.setAttribute('stroke-linecap', 'round')
    roughNode.setAttribute('stroke-linejoin', 'round')
  }
  wrapper.appendChild(roughNode)

  if (animate) {
    // rough.js 的 path() 可能直接返回 <path>，也可能包一层 <g>；两种都收集起来逐条描
    const paths = (roughNode.tagName === 'path'
      ? [roughNode]
      : Array.from(roughNode.querySelectorAll('path'))
    ).filter((p): p is SVGPathElement => p instanceof SVGPathElement)
    paths.forEach((p, idx) => {
      let len: number
      try {
        len = p.getTotalLength()
      } catch {
        return // 拿不到长度就不播动画，保留静态线稿
      }
      if (!len || !isFinite(len)) return
      p.style.strokeDasharray = `${len}`
      p.style.strokeDashoffset = `${len}`
      p.animate(
        [{ strokeDashoffset: len }, { strokeDashoffset: 0 }],
        {
          duration: 420,
          delay: idx * 45,
          easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
          fill: 'forwards',
        },
      )
    })
  }

  return wrapper
}

function hashSeed(s: string): number {
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) % 100000
  return h
}
