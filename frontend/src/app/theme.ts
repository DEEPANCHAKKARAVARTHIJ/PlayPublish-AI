import { useCallback, useEffect, useState } from 'react'

export type ThemePreference = 'system' | 'light' | 'dark'
const KEY = 'playpublish-theme'

export function readTheme(): ThemePreference {
  try {
    const value = window.localStorage.getItem(KEY)
    return value === 'light' || value === 'dark' ? value : 'system'
  } catch {
    return 'system'
  }
}

export function applyTheme(preference: ThemePreference): void {
  const root = document.documentElement
  if (preference === 'system') root.removeAttribute('data-theme')
  else root.setAttribute('data-theme', preference)
}

/** Theme preference persisted per browser; "system" follows prefers-color-scheme. */
const EVENT = 'playpublish-theme-change'

export function useTheme(): [ThemePreference, (value: ThemePreference) => void] {
  const [preference, setPreference] = useState<ThemePreference>(readTheme)
  useEffect(() => { applyTheme(preference) }, [preference])
  useEffect(() => {
    // Keep every theme control (top bar, Settings) in sync within the page.
    const sync = (event: Event) => setPreference((event as CustomEvent<ThemePreference>).detail)
    window.addEventListener(EVENT, sync)
    return () => window.removeEventListener(EVENT, sync)
  }, [])
  const update = useCallback((value: ThemePreference) => {
    try {
      if (value === 'system') window.localStorage.removeItem(KEY)
      else window.localStorage.setItem(KEY, value)
    } catch {
      // Non-persistent fallback: the choice still applies for this page view.
    }
    setPreference(value)
    window.dispatchEvent(new CustomEvent(EVENT, { detail: value }))
  }, [])
  return [preference, update]
}
