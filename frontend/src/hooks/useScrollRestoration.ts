import { useEffect, useRef } from 'react'
import { useLocation } from 'react-router-dom'

const scrollPositions = new Map<string, number>()

const MAX_SCROLL_ENTRIES = 50
const RESTORE_TIMEOUT_MS = 600
const RESTORE_TOLERANCE_PX = 2

function recordScrollPosition(pathname: string, y: number) {
  scrollPositions.delete(pathname)
  scrollPositions.set(pathname, y)
  if (scrollPositions.size > MAX_SCROLL_ENTRIES) {
    const oldest = scrollPositions.keys().next().value
    if (oldest !== undefined) scrollPositions.delete(oldest)
  }
}

/**
 * Saves and restores window scroll position per route pathname across
 * both history back/forward (POP) and explicit in-app back navigation (PUSH).
 */
export function useScrollRestoration() {
  const { pathname } = useLocation()
  const activePathRef = useRef(pathname)

  // Continuously record scroll position for the active pathname.
  useEffect(() => {
    activePathRef.current = pathname
    let rafId = 0

    const onScroll = () => {
      if (rafId) return
      rafId = window.requestAnimationFrame(() => {
        rafId = 0
        recordScrollPosition(activePathRef.current, window.scrollY)
      })
    }

    window.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      window.removeEventListener('scroll', onScroll)
      if (rafId) window.cancelAnimationFrame(rafId)
    }
  }, [pathname])

  // Restore saved scroll position when pathname changes (or scroll to top on first visit).
  useEffect(() => {
    const targetY = scrollPositions.get(pathname)
    if (targetY === undefined || targetY <= 0) {
      window.scrollTo({ top: 0, left: 0, behavior: 'auto' })
      return
    }

    let cancelled = false
    let rafId = 0
    const deadline = performance.now() + RESTORE_TIMEOUT_MS

    const cancelOnUserInput = () => {
      cancelled = true
      if (rafId) window.cancelAnimationFrame(rafId)
    }

    window.addEventListener('wheel', cancelOnUserInput, { passive: true, once: true })
    window.addEventListener('touchstart', cancelOnUserInput, { passive: true, once: true })
    window.addEventListener('keydown', cancelOnUserInput, { passive: true, once: true })

    const attemptRestore = () => {
      if (cancelled) return
      window.scrollTo({ top: targetY, left: 0, behavior: 'auto' })
      if (Math.abs(window.scrollY - targetY) <= RESTORE_TOLERANCE_PX) {
        return
      }
      if (performance.now() < deadline) {
        rafId = window.requestAnimationFrame(attemptRestore)
      }
    }

    rafId = window.requestAnimationFrame(attemptRestore)

    return () => {
      cancelled = true
      if (rafId) window.cancelAnimationFrame(rafId)
      window.removeEventListener('wheel', cancelOnUserInput)
      window.removeEventListener('touchstart', cancelOnUserInput)
      window.removeEventListener('keydown', cancelOnUserInput)
    }
  }, [pathname])
}
